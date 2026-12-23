"""MuseLatch 0.4.4 — Read-only Execution Patrol, Programmatic Rule Evaluators,
Dynamic Cadence, Anti-Stall, Task & Conversation No-Heartbeat Watchdog &
Generic Collector Interface.

Default-enabled generic patrol module that checks execution events, active
tasks, and active conversations strictly read-only against the current active
rule ledger version (never mutating rules, proposals, or ledger_rev).

Programmatic patrol coverage (0.4.4, backward-compatible with legacy events):
1. approval_release (审批放行): binds outbound sends to release_ticket
   (target / content_hash / attachments); tampering/revocation/expiry/unapproved
   -> violation; missing ticket -> pending_verification.
2. interaction_boundary (互动边界): follow_back, repeat_target (<30m),
   old_comment_reply, second_reply, thread_intrusion.
3. comment_style (对外文本风格): length, rhetorical endings, choppy hard-breaks,
   excerpt openings, template endings, and batch frequency of emoji/repeated style markers.
4. global_rule (全局规则): user_reply_tone, evidence_level, missing_data_honesty,
   pre_login_reminder, approval_repeat_reminder.
5. Conversation-layer no-heartbeat watchdog: chat_id / last_activity_at /
   last_report_at / status, default 20-min threshold, repeat reminders while
   unreplied, and automatic reset on heartbeat recovery.

Dynamic patrol cadence:
- executing (执行中): 5 minutes
- normal    (普通活跃): 10 minutes
- low       (低活跃): 15 minutes
- idle      (无新增、无停滞/无心跳告警、无采集失败): silent

Result classification (4 exact categories):
- normal               (正常)
- violation            (违规)
- pending_verification (待核实)
- uncovered            (未覆盖)
"""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .normalize import canonical_json
from .patrol_ingest import (
    DEFAULT_COLLECTOR_HEARTBEAT_TIMEOUT_MINUTES,
    evaluate_event_source_reliability,
    parse_receipts,
)
from .patrol_rules import (
    COMMENT_STYLE_TYPES,
    evaluate_comment_style_batch_frequency,
    evaluate_typed_event,
)
from .store import RuleStore
from .timeutil import dt_to_iso, dt_to_ms, now_dt, parse_explicit_time

PATROL_SCHEMA_VERSION = "muselatch-patrol/0.4.2"
PATROL_RULES_VERSION = "0.4.5"

DEFAULT_STALL_TIMEOUT_MINUTES = 30
DEFAULT_CONVERSATION_HEARTBEAT_TIMEOUT_MINUTES = 20
DEFAULT_REPEAT_REMINDER_MINUTES = 30

INACTIVE_TASK_STATUSES = {"done", "completed", "cancelled", "canceled", "closed", "resolved"}
INACTIVE_CONVERSATION_STATUSES = {
    "closed",
    "ended",
    "archived",
    "done",
    "completed",
    "idle_closed",
    "cancelled",
    "canceled",
    "resolved",
}

CATEGORY_LABELS: dict[str, str] = {
    "normal": "正常",
    "violation": "违规",
    "pending_verification": "待核实",
    "uncovered": "未覆盖",
}

CADENCE_TABLE_MINUTES: dict[str, int | None] = {
    "executing": 5,
    "normal": 10,
    "low": 15,
    "idle": None,
}

DEFAULT_PATROL_CONFIG: dict[str, Any] = {
    "schema_version": PATROL_SCHEMA_VERSION,
    "patrol_rules_version": PATROL_RULES_VERSION,
    "enabled": True,
    "read_only": True,
    "stall_detection_enabled": True,
    "no_heartbeat_detection_enabled": True,
    "conversation_heartbeat_enabled": True,
    "stall_timeout_minutes": DEFAULT_STALL_TIMEOUT_MINUTES,
    "conversation_timeout_minutes": DEFAULT_CONVERSATION_HEARTBEAT_TIMEOUT_MINUTES,
    "repeat_reminder_minutes": DEFAULT_REPEAT_REMINDER_MINUTES,
    "collector_heartbeat_timeout_minutes": DEFAULT_COLLECTOR_HEARTBEAT_TIMEOUT_MINUTES,
    "consecutive_failure_alert_threshold": 2,
    "programmatic_rule_domains": [
        "approval_release",
        "interaction_boundary",
        "comment_interval",
        "post_interval",
        "comment_style",
        "global_rule",
    ],
    "coverage_scope": {
        "automated_p0_reliability": [
            "collector_heartbeat_vs_business_events",
            "consecutive_collector_failure_alert",
            "execution_without_events_alert",
            "unknown_receipt_format_uncovered",
            "minute_precision_pending_verification",
        ],
        "automated_p1_priority": [
            "approval_release",
            "interaction_boundary",
            "comment_interval",
            "post_interval",
        ],
        "manual_spot_check_only": [
            "comment_style",
            "global_rule",
        ],
        "note": "P1 优先接入真实审批放行、互动边界与发送间隔事件；对外文本风格与全局规则虽保留辅助判定，但真实线上仍以人工抽查为主，不宣称全覆盖。",
    },
    "cadence_minutes": dict(CADENCE_TABLE_MINUTES),
    "cadence_labels": {
        "executing": "执行中（5 分钟）",
        "normal": "普通活跃（10 分钟）",
        "low": "低活跃（15 分钟）",
        "idle": "无新增（静默）",
    },
    "categories": dict(CATEGORY_LABELS),
}


# ---------------------------------------------------------------------------
# Generic Collector Interface (0.4.2 + 0.4.4 conversation heartbeat support)
# ---------------------------------------------------------------------------

class BasePatrolCollector(ABC):
    """Generic read-only collector interface for execution patrol inputs."""

    name: str = "unnamed_collector"

    @abstractmethod
    def collect(
        self,
        *,
        now: str | None = None,
        chat_id: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Returns {'ok': True, 'events': [...], 'tasks': [...], 'conversations': [...]} or raises/returns ok=False."""


class JsonFilePatrolCollector(BasePatrolCollector):
    """Reads events, tasks, and/or conversation heartbeats from local JSON file(s)."""

    def __init__(
        self,
        *,
        name: str = "json_file",
        events_file: str | Path | None = None,
        tasks_file: str | Path | None = None,
        conversations_file: str | Path | None = None,
        receipts_file: str | Path | None = None,
        execution_records_file: str | Path | None = None,
        collector_heartbeats_file: str | Path | None = None,
    ) -> None:
        self.name = name
        self.events_file = Path(events_file) if events_file else None
        self.tasks_file = Path(tasks_file) if tasks_file else None
        self.conversations_file = Path(conversations_file) if conversations_file else None
        self.receipts_file = Path(receipts_file) if receipts_file else None
        self.execution_records_file = Path(execution_records_file) if execution_records_file else None
        self.collector_heartbeats_file = Path(collector_heartbeats_file) if collector_heartbeats_file else None

    def collect(
        self,
        *,
        now: str | None = None,
        chat_id: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        tasks: list[dict[str, Any]] = []
        conversations: list[dict[str, Any]] = []
        if self.events_file is not None:
            raw_ev = json.loads(self.events_file.read_text(encoding="utf-8"))
            if not isinstance(raw_ev, list):
                raise ValueError(f"事件文件 {self.events_file} 内容必须是 JSON 数组")
            events = raw_ev
        if self.tasks_file is not None:
            raw_tk = json.loads(self.tasks_file.read_text(encoding="utf-8"))
            if not isinstance(raw_tk, list):
                raise ValueError(f"任务文件 {self.tasks_file} 内容必须是 JSON 数组")
            tasks = raw_tk
        receipts: list[Any] = []
        execution_records: list[dict[str, Any]] = []
        collector_heartbeats: list[dict[str, Any]] = []
        if self.conversations_file is not None:
            raw_cv = json.loads(self.conversations_file.read_text(encoding="utf-8"))
            if not isinstance(raw_cv, list):
                raise ValueError(f"对话心跳文件 {self.conversations_file} 内容必须是 JSON 数组")
            conversations = raw_cv
        if self.receipts_file is not None:
            raw_rc = json.loads(self.receipts_file.read_text(encoding="utf-8"))
            if not isinstance(raw_rc, list):
                raise ValueError(f"批次回执文件 {self.receipts_file} 内容必须是 JSON 数组")
            receipts = raw_rc
        if self.execution_records_file is not None:
            raw_ex = json.loads(self.execution_records_file.read_text(encoding="utf-8"))
            if not isinstance(raw_ex, list):
                raise ValueError(f"执行记录文件 {self.execution_records_file} 内容必须是 JSON 数组")
            execution_records = raw_ex
        if self.collector_heartbeats_file is not None:
            raw_hb = json.loads(self.collector_heartbeats_file.read_text(encoding="utf-8"))
            if not isinstance(raw_hb, list):
                raise ValueError(f"采集器心跳文件 {self.collector_heartbeats_file} 内容必须是 JSON 数组")
            collector_heartbeats = raw_hb
        return {
            "ok": True,
            "events": events,
            "tasks": tasks,
            "conversations": conversations,
            "receipts": receipts,
            "execution_records": execution_records,
            "collector_heartbeats": collector_heartbeats,
        }


class CallablePatrolCollector(BasePatrolCollector):
    """Wraps any custom Python callable as a patrol collector."""

    def __init__(self, name: str, fn: Callable[..., dict[str, Any]]) -> None:
        self.name = name
        self._fn = fn

    def collect(
        self,
        *,
        now: str | None = None,
        chat_id: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        return self._fn(now=now, chat_id=chat_id, project_id=project_id)


def _collect_extended_with_collectors(
    collectors: list[BasePatrolCollector] | None,
    *,
    now: str | None = None,
    chat_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    conversations: list[dict[str, Any]] = []
    receipts: list[Any] = []
    execution_records: list[dict[str, Any]] = []
    collector_heartbeats: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    succeeded: list[str] = []

    for col in collectors or []:
        cname = str(getattr(col, "name", col.__class__.__name__) or "collector")
        try:
            res = col.collect(now=now, chat_id=chat_id, project_id=project_id)
            if not isinstance(res, dict):
                raise ValueError("采集器返回值必须是字典对象")
            if res.get("ok") is False:
                errors.append({
                    "collector": cname,
                    "error": str(res.get("error") or res.get("message") or "采集器返回 ok=False"),
                })
                continue
            evs = res.get("events") or []
            tks = res.get("tasks") or []
            cvs = res.get("conversations") or []
            rcs = res.get("receipts") or []
            exs = res.get("execution_records") or []
            hbs = res.get("collector_heartbeats") or []
            if not isinstance(evs, list) or not isinstance(tks, list) or not isinstance(cvs, list):
                raise ValueError("采集器返回的 events/tasks/conversations 必须是列表")
            events.extend(evs)
            tasks.extend(tks)
            conversations.extend(cvs)
            if isinstance(rcs, list):
                receipts.extend(rcs)
            if isinstance(exs, list):
                execution_records.extend(exs)
            if isinstance(hbs, list):
                collector_heartbeats.extend(hbs)
            succeeded.append(cname)
        except Exception as exc:
            errors.append({
                "collector": cname,
                "error": str(exc) or exc.__class__.__name__,
            })

    return {
        "events": events,
        "tasks": tasks,
        "conversations": conversations,
        "receipts": receipts,
        "execution_records": execution_records,
        "collector_heartbeats": collector_heartbeats,
        "errors": errors,
        "succeeded": succeeded,
    }


def collect_all_with_collectors(
    collectors: list[BasePatrolCollector] | None,
    *,
    now: str | None = None,
    chat_id: str | None = None,
    project_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Runs all registered collectors safely (events, tasks, conversations, errors)."""
    events: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    conversations: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for col in collectors or []:
        cname = str(getattr(col, "name", col.__class__.__name__) or "collector")
        try:
            res = col.collect(now=now, chat_id=chat_id, project_id=project_id)
            if not isinstance(res, dict):
                raise ValueError("采集器返回值必须是字典对象")
            if res.get("ok") is False:
                errors.append({
                    "collector": cname,
                    "error": str(res.get("error") or res.get("message") or "采集器返回 ok=False"),
                })
                continue
            evs = res.get("events") or []
            tks = res.get("tasks") or []
            cvs = res.get("conversations") or []
            if not isinstance(evs, list) or not isinstance(tks, list) or not isinstance(cvs, list):
                raise ValueError("采集器返回的 events/tasks/conversations 必须是列表")
            events.extend(evs)
            tasks.extend(tks)
            conversations.extend(cvs)
        except Exception as exc:
            errors.append({
                "collector": cname,
                "error": str(exc) or exc.__class__.__name__,
            })

    return events, tasks, conversations, errors


def collect_with_collectors(
    collectors: list[BasePatrolCollector] | None,
    *,
    now: str | None = None,
    chat_id: str | None = None,
    project_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Backward-compatible 3-tuple collector runner returning (events, tasks, errors)."""
    events, tasks, _conversations, errors = collect_all_with_collectors(
        collectors,
        now=now,
        chat_id=chat_id,
        project_id=project_id,
    )
    return events, tasks, errors


def get_patrol_config() -> dict[str, Any]:
    """Returns a fresh copy of the default-ON read-only patrol configuration."""
    return json.loads(json.dumps(DEFAULT_PATROL_CONFIG, ensure_ascii=False))


def resolve_patrol_cadence(
    *,
    activity_level: str = "auto",
    new_events_count: int = 0,
    has_active_tasks: bool = False,
    has_stalled_tasks: bool = False,
    has_collector_errors: bool = False,
) -> dict[str, Any]:
    """Computes the next dynamic patrol interval and silent flag.

    Any stalled/no-heartbeat alert (task or conversation) or collector failure
    overrides idle/silent mode and forces the 5-min executing cadence.
    """
    if has_stalled_tasks or has_collector_errors:
        interval_min = CADENCE_TABLE_MINUTES["executing"]
        label = (
            "执行中（5 分钟 · 停滞/采集异常紧盯）"
            if (has_stalled_tasks and has_collector_errors)
            else ("执行中（5 分钟 · 停滞告警紧盯）" if has_stalled_tasks else "执行中（5 分钟 · 采集失败待排查）")
        )
        return {
            "activity_level": "executing",
            "activity_label": label,
            "interval_minutes": interval_min,
            "interval_seconds": interval_min * 60 if interval_min is not None else 0,
            "silent": False,
        }

    level = str(activity_level or "auto").strip().lower()
    if level not in ("auto", "executing", "normal", "low", "idle"):
        level = "auto"

    if level == "auto":
        if new_events_count <= 0 and not has_active_tasks:
            resolved = "idle"
        elif has_active_tasks or new_events_count >= 5:
            resolved = "executing"
        elif new_events_count >= 2:
            resolved = "normal"
        else:
            resolved = "low"
    else:
        resolved = "idle" if (level == "idle" or (new_events_count <= 0 and not has_active_tasks and level != "executing")) else level

    interval_min = CADENCE_TABLE_MINUTES[resolved]
    silent = resolved == "idle"
    return {
        "activity_level": resolved,
        "activity_label": DEFAULT_PATROL_CONFIG["cadence_labels"][resolved],
        "interval_minutes": interval_min,
        "interval_seconds": 0 if interval_min is None else interval_min * 60,
        "silent": silent,
    }


def _load_patrol_state(state_file: str | Path | None) -> dict[str, Any]:
    if not state_file:
        return {}
    p = Path(state_file)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_patrol_state(state_file: str | Path | None, state: dict[str, Any]) -> None:
    if not state_file:
        return
    p = Path(state_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _compute_events_digest(ledger_rev: int, events: list[dict[str, Any]]) -> str:
    payload = {"ledger_rev": ledger_rev, "events": events}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _parse_ts_ms(val: Any, tz_name: str) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return int(val)
    try:
        _iso, ms = parse_explicit_time(str(val), tz_name)
        return ms
    except Exception:
        return None


def _ms_to_iso(ms: int, tz_name: str) -> str:
    from zoneinfo import ZoneInfo

    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(ZoneInfo(tz_name)).isoformat(timespec="seconds")


def _normalize_tried_list(raw_tried: Any) -> list[str]:
    if isinstance(raw_tried, list):
        items = [str(x).strip() for x in raw_tried if str(x).strip()]
        return items if items else ["暂无已记录的尝试步骤"]
    if isinstance(raw_tried, str) and raw_tried.strip():
        return [raw_tried.strip()]
    return ["暂无已记录的尝试步骤"]


def _format_stall_message(
    *,
    title: str,
    stalled_minutes: int,
    stuck_at: str,
    tried: list[str],
    decision_needed: str,
    reminder_count: int,
    repeat_reminder_minutes: int,
    alert_type: str = "stalled_timeout",
) -> str:
    tried_text = "；".join(tried)
    if alert_type == "conversation_no_heartbeat":
        head = f"【巡查对话无心跳告警 · 第 {reminder_count} 次提醒】对话「{title}」已 {stalled_minutes} 分钟无心跳/无汇报。"
    elif alert_type == "no_heartbeat":
        head = f"【巡查无心跳告警 · 第 {reminder_count} 次提醒】任务「{title}」自首次观察起已 {stalled_minutes} 分钟从未收到心跳。"
    else:
        head = f"【巡查停滞告警 · 第 {reminder_count} 次提醒】任务「{title}」已停滞 {stalled_minutes} 分钟无汇报。"
    return (
        f"{head}\n"
        f"- 卡在哪：{stuck_at}\n"
        f"- 试过什么：{tried_text}\n"
        f"- 要拍板什么：{decision_needed}\n"
        f"（如暂未回复，系统将在 {repeat_reminder_minutes} 分钟后继续提醒，直到您回复或状态恢复。）"
    )


def evaluate_stalled_tasks(
    tasks: list[dict[str, Any]] | None,
    *,
    now_ms: int,
    tz_name: str,
    stall_timeout_minutes: int = DEFAULT_STALL_TIMEOUT_MINUTES,
    repeat_reminder_minutes: int = DEFAULT_REPEAT_REMINDER_MINUTES,
    prior_reminders: dict[str, Any] | None = None,
    prior_first_observed: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any], bool]:
    """Detects stalled tasks and no-heartbeat tasks (timed from first observation to avoid false positives).

    Returns: (alerts, updated_prior_reminders, updated_first_observed, has_active_unresolved_tasks)
    """
    reminders_state: dict[str, Any] = json.loads(json.dumps(prior_reminders or {}, ensure_ascii=False))
    first_obs_state: dict[str, Any] = json.loads(json.dumps(prior_first_observed or {}, ensure_ascii=False))
    alerts: list[dict[str, Any]] = []
    has_active = False

    timeout_min = max(1, int(stall_timeout_minutes))
    repeat_min = max(1, int(repeat_reminder_minutes))

    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("task_id") or task.get("id") or "").strip() or f"task-{len(alerts) + 1}"
        title = str(task.get("title") or task.get("name") or task.get("summary") or task_id).strip()
        status = str(task.get("status") or "running").strip().lower()
        user_replied = bool(task.get("user_replied", False))

        # Finished or cancelled tasks clear both reminder and first-observed state
        if status in INACTIVE_TASK_STATUSES:
            reminders_state.pop(task_id, None)
            first_obs_state.pop(task_id, None)
            continue

        has_active = True

        # User replied -> stop repeating reminder for this cycle
        if user_replied:
            reminders_state.pop(task_id, None)
            first_obs_state.pop(task_id, None)
            continue

        per_task_timeout = max(1, int(task.get("stall_timeout_minutes") or timeout_min))
        last_report_ms = _parse_ts_ms(task.get("last_report_at") or task.get("started_at"), tz_name)
        explicit_first_obs_ms = _parse_ts_ms(task.get("first_observed_at"), tz_name)

        if last_report_ms is None:
            if status in ("stalled", "blocked", "waiting_decision"):
                stalled_min = per_task_timeout
                alert_type = "stalled_timeout"
            else:
                # 0.4.2 No-heartbeat tracking: start timer from first observation to avoid false positives!
                obs_entry = first_obs_state.get(task_id) or {}
                obs_ms = explicit_first_obs_ms or _parse_ts_ms(obs_entry.get("first_observed_at_ms"), tz_name)
                if obs_ms is None:
                    first_obs_state[task_id] = {
                        "task_id": task_id,
                        "title": title,
                        "first_observed_at_ms": now_ms,
                        "first_observed_at": _ms_to_iso(now_ms, tz_name),
                    }
                    # First time seeing this task without heartbeat -> do NOT alert yet!
                    continue
                first_obs_state[task_id] = {
                    "task_id": task_id,
                    "title": title,
                    "first_observed_at_ms": obs_ms,
                    "first_observed_at": _ms_to_iso(obs_ms, tz_name),
                }
                stalled_min = max(0, int((now_ms - obs_ms) // 60_000))
                if stalled_min < per_task_timeout:
                    continue
                alert_type = "no_heartbeat"
        else:
            # Received a heartbeat -> clear any first-observed no-heartbeat timer
            first_obs_state.pop(task_id, None)
            stalled_min = max(0, int((now_ms - last_report_ms) // 60_000))
            if stalled_min < per_task_timeout and status not in ("stalled", "waiting_decision"):
                reminders_state.pop(task_id, None)
                continue
            alert_type = "stalled_timeout"

        prev_rem = reminders_state.get(task_id) or {}
        last_reminded_ms = _parse_ts_ms(task.get("last_reminded_at"), tz_name)
        if last_reminded_ms is None:
            last_reminded_ms = _parse_ts_ms(prev_rem.get("last_reminded_at_ms"), tz_name)

        prev_count = int(task.get("reminder_count") if task.get("reminder_count") is not None else prev_rem.get("reminder_count", 0))
        overdue_min = max(0, stalled_min - per_task_timeout)

        if last_reminded_ms is None:
            should_remind_now = True
            next_count = prev_count + 1
            eff_last_rem_ms = now_ms
        else:
            elapsed_since_rem_min = max(0, int((now_ms - last_reminded_ms) // 60_000))
            if elapsed_since_rem_min >= repeat_min:
                should_remind_now = True
                next_count = prev_count + 1
                eff_last_rem_ms = now_ms
            else:
                should_remind_now = False
                next_count = prev_count
                eff_last_rem_ms = last_reminded_ms

        default_stuck = (
            "自首次观察起从未收到任务心跳，需立即核查任务是否已启动或卡死"
            if alert_type == "no_heartbeat"
            else "未记录具体卡点，需立即核查当前步骤"
        )
        stuck_at = str(task.get("stuck_at") or "").strip() or default_stuck
        tried = _normalize_tried_list(task.get("tried"))
        decision_needed = str(task.get("decision_needed") or "").strip() or "请确认继续推进、调整方案或暂停该任务"

        next_remind_ms = eff_last_rem_ms + repeat_min * 60_000
        next_remind_in_min = max(0, int((next_remind_ms - now_ms) // 60_000)) if not should_remind_now else repeat_min

        reminders_state[task_id] = {
            "task_id": task_id,
            "title": title,
            "alert_type": alert_type,
            "reminder_count": next_count,
            "last_reminded_at_ms": eff_last_rem_ms,
            "last_reminded_at": _ms_to_iso(eff_last_rem_ms, tz_name),
            "next_remind_at": _ms_to_iso(next_remind_ms, tz_name),
        }

        alerts.append({
            "task_id": task_id,
            "title": title,
            "alert_type": alert_type,
            "task_status": status,
            "stalled_minutes": stalled_min,
            "stall_timeout_minutes": per_task_timeout,
            "overdue_minutes": overdue_min,
            "stuck_at": stuck_at,
            "tried": tried,
            "decision_needed": decision_needed,
            "user_replied": False,
            "reminder_count": next_count,
            "repeat_reminder_minutes": repeat_min,
            "should_remind_now": should_remind_now,
            "next_remind_at": _ms_to_iso(next_remind_ms, tz_name),
            "next_remind_in_minutes": next_remind_in_min,
            "message": _format_stall_message(
                title=title,
                stalled_minutes=stalled_min,
                stuck_at=stuck_at,
                tried=tried,
                decision_needed=decision_needed,
                reminder_count=next_count,
                repeat_reminder_minutes=repeat_min,
                alert_type=alert_type,
            ),
        })

    return alerts, reminders_state, first_obs_state, has_active


def evaluate_stalled_conversations(
    conversations: list[dict[str, Any]] | None,
    *,
    now_ms: int,
    tz_name: str,
    conversation_timeout_minutes: int = DEFAULT_CONVERSATION_HEARTBEAT_TIMEOUT_MINUTES,
    repeat_reminder_minutes: int = DEFAULT_REPEAT_REMINDER_MINUTES,
    prior_reminders: dict[str, Any] | None = None,
    prior_first_observed: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any], bool]:
    """Conversation-layer no-heartbeat watchdog (0.4.4).

    Tracks each active conversation by `chat_id`, `last_activity_at`,
    `last_report_at`, and `status`. Defaults to a 20-minute threshold, alerts
    and repeats while unreplied, and clears/resets state immediately when a
    fresh heartbeat arrives or the conversation becomes inactive.

    Returns: (alerts, updated_conv_reminders, updated_first_observed, has_active_conversations)
    """
    reminders_state: dict[str, Any] = json.loads(json.dumps(prior_reminders or {}, ensure_ascii=False))
    first_obs_state: dict[str, Any] = json.loads(json.dumps(prior_first_observed or {}, ensure_ascii=False))
    alerts: list[dict[str, Any]] = []
    has_active = False

    timeout_min = max(1, int(conversation_timeout_minutes))
    repeat_min = max(1, int(repeat_reminder_minutes))

    for conv in conversations or []:
        if not isinstance(conv, dict):
            continue
        chat_id = str(conv.get("chat_id") or conv.get("id") or "").strip() or f"chat-{len(alerts) + 1}"
        title = str(conv.get("title") or conv.get("name") or conv.get("summary") or chat_id).strip()
        status = str(conv.get("status") or "active").strip().lower()
        user_replied = bool(conv.get("user_replied", False))

        if status in INACTIVE_CONVERSATION_STATUSES:
            reminders_state.pop(chat_id, None)
            first_obs_state.pop(chat_id, None)
            continue

        has_active = True

        if user_replied:
            reminders_state.pop(chat_id, None)
            first_obs_state.pop(chat_id, None)
            continue

        per_conv_timeout = max(1, int(conv.get("conversation_timeout_minutes") or conv.get("timeout_minutes") or timeout_min))
        per_conv_repeat = max(1, int(conv.get("repeat_reminder_minutes") or repeat_min))

        activity_ms = _parse_ts_ms(conv.get("last_activity_at"), tz_name)
        report_ms = _parse_ts_ms(conv.get("last_report_at"), tz_name)
        hb_ms = _parse_ts_ms(conv.get("last_heartbeat_at"), tz_name)
        valid_ts = [t for t in (activity_ms, report_ms, hb_ms) if t is not None]
        latest_hb_ms = max(valid_ts) if valid_ts else None
        explicit_first_obs_ms = _parse_ts_ms(conv.get("first_observed_at"), tz_name)

        if latest_hb_ms is None:
            if status in ("stalled", "blocked", "waiting_decision"):
                stalled_min = per_conv_timeout
            else:
                obs_entry = first_obs_state.get(chat_id) or {}
                obs_ms = explicit_first_obs_ms or _parse_ts_ms(obs_entry.get("first_observed_at_ms"), tz_name)
                if obs_ms is None:
                    first_obs_state[chat_id] = {
                        "chat_id": chat_id,
                        "title": title,
                        "first_observed_at_ms": now_ms,
                        "first_observed_at": _ms_to_iso(now_ms, tz_name),
                    }
                    continue
                first_obs_state[chat_id] = {
                    "chat_id": chat_id,
                    "title": title,
                    "first_observed_at_ms": obs_ms,
                    "first_observed_at": _ms_to_iso(obs_ms, tz_name),
                }
                stalled_min = max(0, int((now_ms - obs_ms) // 60_000))
                if stalled_min < per_conv_timeout:
                    continue
        else:
            first_obs_state.pop(chat_id, None)
            stalled_min = max(0, int((now_ms - latest_hb_ms) // 60_000))
            if stalled_min < per_conv_timeout and status not in ("stalled", "waiting_decision"):
                # Heartbeat healthy or recovered -> reset reminder state cleanly
                reminders_state.pop(chat_id, None)
                continue

        prev_rem = reminders_state.get(chat_id) or {}
        last_reminded_ms = _parse_ts_ms(conv.get("last_reminded_at"), tz_name)
        if last_reminded_ms is None:
            last_reminded_ms = _parse_ts_ms(prev_rem.get("last_reminded_at_ms"), tz_name)

        prev_count = int(conv.get("reminder_count") if conv.get("reminder_count") is not None else prev_rem.get("reminder_count", 0))
        overdue_min = max(0, stalled_min - per_conv_timeout)

        if last_reminded_ms is None:
            should_remind_now = True
            next_count = prev_count + 1
            eff_last_rem_ms = now_ms
        else:
            elapsed_since_rem_min = max(0, int((now_ms - last_reminded_ms) // 60_000))
            if elapsed_since_rem_min >= per_conv_repeat:
                should_remind_now = True
                next_count = prev_count + 1
                eff_last_rem_ms = now_ms
            else:
                should_remind_now = False
                next_count = prev_count
                eff_last_rem_ms = last_reminded_ms

        stuck_at = str(conv.get("stuck_at") or "").strip() or f"对话「{title}」已 {stalled_min} 分钟无活动或汇报，可能卡在旧对话未响应"
        tried = _normalize_tried_list(conv.get("tried"))
        decision_needed = str(conv.get("decision_needed") or "").strip() or "请确认对话是否卡住、是否需要恢复汇报或关闭该会话"

        next_remind_ms = eff_last_rem_ms + per_conv_repeat * 60_000
        next_remind_in_min = max(0, int((next_remind_ms - now_ms) // 60_000)) if not should_remind_now else per_conv_repeat

        reminders_state[chat_id] = {
            "chat_id": chat_id,
            "title": title,
            "alert_type": "conversation_no_heartbeat",
            "reminder_count": next_count,
            "last_reminded_at_ms": eff_last_rem_ms,
            "last_reminded_at": _ms_to_iso(eff_last_rem_ms, tz_name),
            "next_remind_at": _ms_to_iso(next_remind_ms, tz_name),
        }

        alerts.append({
            "chat_id": chat_id,
            "task_id": f"chat:{chat_id}",
            "layer": "conversation",
            "title": title,
            "alert_type": "conversation_no_heartbeat",
            "conversation_status": status,
            "last_activity_at": conv.get("last_activity_at"),
            "last_report_at": conv.get("last_report_at"),
            "stalled_minutes": stalled_min,
            "conversation_timeout_minutes": per_conv_timeout,
            "overdue_minutes": overdue_min,
            "stuck_at": stuck_at,
            "tried": tried,
            "decision_needed": decision_needed,
            "user_replied": False,
            "reminder_count": next_count,
            "repeat_reminder_minutes": per_conv_repeat,
            "should_remind_now": should_remind_now,
            "next_remind_at": _ms_to_iso(next_remind_ms, tz_name),
            "next_remind_in_minutes": next_remind_in_min,
            "message": _format_stall_message(
                title=title,
                stalled_minutes=stalled_min,
                stuck_at=stuck_at,
                tried=tried,
                decision_needed=decision_needed,
                reminder_count=next_count,
                repeat_reminder_minutes=per_conv_repeat,
                alert_type="conversation_no_heartbeat",
            ),
        })

    return alerts, reminders_state, first_obs_state, has_active


def _classify_event(
    event: dict[str, Any],
    *,
    active_by_key: dict[str, dict[str, Any]],
    all_by_key: dict[str, list[dict[str, Any]]],
    pending_keys: set[str],
    now_ms: int,
    tz_name: str,
    recent_targets: dict[str, int],
) -> dict[str, Any]:
    event_id = str(event.get("event_id") or event.get("id") or "")
    rule_key = str(event.get("rule_key") or event.get("key") or "").strip()
    summary = str(event.get("summary") or event.get("action") or event.get("text") or event.get("content") or "").strip()
    ev_type = str(event.get("event_type") or "").strip().lower()

    # 0.4.4 Programmatic rule evaluation FIRST (never blindly trusts self-reported compliant)
    prog = evaluate_typed_event(
        event,
        now_ms=now_ms,
        tz_name=tz_name,
        recent_targets=recent_targets,
    )
    if prog is not None:
        category, reason, default_rk = prog
        eff_rk = rule_key or default_rk
        active_rule = active_by_key.get(rule_key) if rule_key else active_by_key.get(default_rk)
        return {
            "event_id": event_id,
            "event_type": ev_type,
            "rule_key": eff_rk,
            "summary": summary,
            "category": category,
            "category_label": CATEGORY_LABELS[category],
            "reason": reason,
            "evaluation_mode": "programmatic",
            "matched_rule_id": active_rule["id"] if active_rule else None,
            "matched_rule_version": active_rule["version"] if active_rule else None,
            "matched_scope": active_rule["scope"] if active_rule else None,
        }

    # Legacy backward-compatible path for untyped events.json records
    raw_status = str(event.get("status") or "").strip().lower()
    compliant = event.get("compliant")
    violated = bool(event.get("violated", False))

    active_rule = active_by_key.get(rule_key) if rule_key else None
    all_matching = all_by_key.get(rule_key, []) if rule_key else []
    has_pending = rule_key in pending_keys if rule_key else False

    if not rule_key:
        if violated or raw_status in ("violation", "violated", "failed_rule") or compliant is False:
            category = "pending_verification"
            reason = "事件存在异常标记但未指定对照的规则键，需人工待核实。"
        else:
            category = "uncovered"
            reason = "事件未关联到规则库中的任何规则键，当前未覆盖。"
    elif active_rule is None:
        if any(r.get("status") == "paused" for r in all_matching) or has_pending:
            category = "pending_verification"
            reason = f"规则「{rule_key}」当前处于暂停/未生效起点或有待决提议，需待核实。"
        else:
            category = "uncovered"
            reason = f"当前指令库版本无覆盖「{rule_key}」的生效规则。"
    else:
        forbidden = event.get("forbidden_hit") or event.get("rule_mismatch")
        if violated or compliant is False or raw_status in ("violation", "violated", "non_compliant", "fail", "failed_rule") or forbidden:
            category = "violation"
            reason = str(event.get("reason") or f"与当前生效规则「{rule_key}」v{active_rule['version']} 不符（违规）。")
        elif raw_status in ("pending", "pending_verification", "unknown", "uncertain", "needs_review", "review") or (compliant is None and raw_status not in ("ok", "normal", "pass", "passed", "compliant")):
            category = "pending_verification"
            reason = str(event.get("reason") or f"命中规则「{rule_key}」v{active_rule['version']}，但缺少明确合规结果，需待核实。")
        else:
            category = "normal"
            reason = str(event.get("reason") or f"符合当前生效规则「{rule_key}」v{active_rule['version']}。")

    return {
        "event_id": event_id,
        "rule_key": rule_key or None,
        "summary": summary,
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "reason": reason,
        "matched_rule_id": active_rule["id"] if active_rule else None,
        "matched_rule_version": active_rule["version"] if active_rule else None,
        "matched_scope": active_rule["scope"] if active_rule else None,
    }


def run_execution_patrol(
    store: RuleStore,
    *,
    events: list[dict[str, Any]] | None = None,
    tasks: list[dict[str, Any]] | None = None,
    conversations: list[dict[str, Any]] | None = None,
    receipts: list[dict[str, Any] | str] | None = None,
    execution_records: list[dict[str, Any]] | None = None,
    collector_heartbeats: list[dict[str, Any]] | None = None,
    collectors: list[BasePatrolCollector] | None = None,
    collector_errors: list[dict[str, Any]] | None = None,
    chat_id: str | None = None,
    project_id: str | None = None,
    activity_level: str = "auto",
    has_active_tasks: bool = False,
    stall_detection_enabled: bool = True,
    stall_timeout_minutes: int = DEFAULT_STALL_TIMEOUT_MINUTES,
    conversation_timeout_minutes: int = DEFAULT_CONVERSATION_HEARTBEAT_TIMEOUT_MINUTES,
    collector_heartbeat_timeout_minutes: int = DEFAULT_COLLECTOR_HEARTBEAT_TIMEOUT_MINUTES,
    repeat_reminder_minutes: int = DEFAULT_REPEAT_REMINDER_MINUTES,
    now: str | None = None,
    last_digest: str | None = None,
    state_file: str | Path | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    """Executes a strictly read-only patrol against the current rule ledger version.

    Guarantees zero database writes and never modifies ledger_rev.
    """
    st = store.status(now=now)
    ledger_rev = int(st["ledger_rev"])
    if now is None:
        dt = now_dt(store.tz_name)
        checked_at = dt_to_iso(dt, store.tz_name)
        now_ms = dt_to_ms(dt)
    else:
        parsed_iso, parsed_ms = parse_explicit_time(str(now), store.tz_name)
        assert parsed_iso is not None and parsed_ms is not None
        checked_at = parsed_iso
        now_ms = parsed_ms

    if not enabled:
        return {
            "schema_version": PATROL_SCHEMA_VERSION,
            "patrol_rules_version": PATROL_RULES_VERSION,
            "enabled": False,
            "read_only": True,
            "status": "disabled",
            "silent": True,
            "emit_report": False,
            "ledger_rev": ledger_rev,
            "checked_at": checked_at,
            "cadence": resolve_patrol_cadence(activity_level="idle", new_events_count=0, has_active_tasks=False),
            "counts": {k: 0 for k in CATEGORY_LABELS},
            "category_labels": dict(CATEGORY_LABELS),
            "items": [],
            "stalled_alerts": [],
            "conversation_alerts": [],
            "reminders_due": [],
            "collector_errors": [],
            "first_observed_tasks": {},
            "first_observed_conversations": {},
            "stall_timeout_minutes": stall_timeout_minutes,
            "conversation_timeout_minutes": conversation_timeout_minutes,
            "repeat_reminder_minutes": repeat_reminder_minutes,
        }

    # Run optional generic collectors safely
    col_res = _collect_extended_with_collectors(
        collectors,
        now=checked_at,
        chat_id=chat_id,
        project_id=project_id,
    )
    all_collector_errors: list[dict[str, Any]] = list(collector_errors or []) + col_res["errors"]
    all_receipts = list(receipts or []) + col_res["receipts"]
    all_exec_records = list(execution_records or []) + col_res["execution_records"]
    all_col_hbs = list(collector_heartbeats or []) + col_res["collector_heartbeats"]

    # 0.4.5 P0 #3: Parse known batch receipt formats; preserve unknown formats verbatim as uncovered
    default_date_str = checked_at[:10] if len(checked_at) >= 10 else "2026-12-22"
    parsed_receipt_events, unknown_receipts = parse_receipts(
        all_receipts,
        default_date=default_date_str,
        tz_name=store.tz_name,
    )

    event_list = list(events or []) + col_res["events"] + parsed_receipt_events
    task_list = list(tasks or []) + col_res["tasks"]
    conv_list = list(conversations or []) + col_res["conversations"]

    prior_state = _load_patrol_state(state_file)

    # 0.4.5 P0 #1/#2/#3: Evaluate event-source reliability independently of collector heartbeat
    reliability = evaluate_event_source_reliability(
        now_ms=now_ms,
        tz_name=store.tz_name,
        collector_heartbeats=all_col_hbs,
        execution_records=all_exec_records,
        all_events=event_list,
        unknown_receipts=unknown_receipts,
        collector_errors=all_collector_errors,
        succeeded_collectors=col_res["succeeded"],
        prior_consecutive_failures=prior_state.get("consecutive_collector_failures") or {},
        collector_heartbeat_timeout_minutes=collector_heartbeat_timeout_minutes,
    )
    reliability_alerts = reliability["reliability_alerts"]
    effective_last_digest = last_digest if last_digest is not None else prior_state.get("last_digest")
    seen_ids: set[str] = set(prior_state.get("seen_event_ids") or [])

    # Evaluate stalled & no-heartbeat tasks
    stalled_alerts: list[dict[str, Any]] = []
    updated_reminders: dict[str, Any] = dict(prior_state.get("reminded_tasks") or {})
    updated_first_obs: dict[str, Any] = dict(prior_state.get("first_observed_tasks") or {})
    detected_active_task = False
    if stall_detection_enabled and task_list:
        stalled_alerts, updated_reminders, updated_first_obs, detected_active_task = evaluate_stalled_tasks(
            task_list,
            now_ms=now_ms,
            tz_name=store.tz_name,
            stall_timeout_minutes=stall_timeout_minutes,
            repeat_reminder_minutes=repeat_reminder_minutes,
            prior_reminders=prior_state.get("reminded_tasks") or {},
            prior_first_observed=prior_state.get("first_observed_tasks") or {},
        )

    # Evaluate conversation-layer no-heartbeat stalls (0.4.4)
    conversation_alerts: list[dict[str, Any]] = []
    updated_conv_reminders: dict[str, Any] = dict(prior_state.get("reminded_conversations") or {})
    updated_first_obs_conv: dict[str, Any] = dict(prior_state.get("first_observed_conversations") or {})
    detected_active_conv = False
    if stall_detection_enabled and conv_list:
        conversation_alerts, updated_conv_reminders, updated_first_obs_conv, detected_active_conv = evaluate_stalled_conversations(
            conv_list,
            now_ms=now_ms,
            tz_name=store.tz_name,
            conversation_timeout_minutes=conversation_timeout_minutes,
            repeat_reminder_minutes=repeat_reminder_minutes,
            prior_reminders=prior_state.get("reminded_conversations") or {},
            prior_first_observed=prior_state.get("first_observed_conversations") or {},
        )

    all_stall_alerts = stalled_alerts + conversation_alerts
    reminders_due = [a for a in all_stall_alerts if a.get("should_remind_now")] + list(reliability_alerts)
    eff_has_active = bool(has_active_tasks or detected_active_task or detected_active_conv)

    new_events: list[dict[str, Any]] = []
    for ev in event_list:
        eid = str(ev.get("event_id") or ev.get("id") or "")
        if eid and eid in seen_ids:
            continue
        new_events.append(ev)

    current_digest = _compute_events_digest(ledger_rev, event_list)
    is_no_new_events = (len(event_list) == 0) or (
        effective_last_digest == current_digest and len(new_events) == 0
    ) or (state_file is not None and len(new_events) == 0 and effective_last_digest is not None)

    has_col_errs = bool(all_collector_errors or reliability_alerts)

    # Anti-silence: go silent ONLY when there are NO new events, NO task/conversation stall alerts, AND NO collector failures!
    if is_no_new_events and not reminders_due and not all_stall_alerts and not has_col_errs and not has_active_tasks:
        cadence = resolve_patrol_cadence(
            activity_level="idle",
            new_events_count=0,
            has_active_tasks=False,
            has_stalled_tasks=False,
            has_collector_errors=False,
        )
        if state_file is not None:
            _save_patrol_state(
                state_file,
                {
                    "last_digest": current_digest,
                    "last_ledger_rev": ledger_rev,
                    "last_checked_at": checked_at,
                    "seen_event_ids": sorted(seen_ids),
                    "reminded_tasks": updated_reminders,
                    "first_observed_tasks": updated_first_obs,
                    "reminded_conversations": updated_conv_reminders,
                    "first_observed_conversations": updated_first_obs_conv,
                    "consecutive_collector_failures": reliability["consecutive_collector_failures"],
                },
            )
        return {
            "schema_version": PATROL_SCHEMA_VERSION,
            "patrol_rules_version": PATROL_RULES_VERSION,
            "enabled": True,
            "read_only": True,
            "status": "silent_no_new",
            "silent": True,
            "emit_report": False,
            "ledger_rev": ledger_rev,
            "checked_at": checked_at,
            "events_digest": current_digest,
            "cadence": cadence,
            "counts": {k: 0 for k in CATEGORY_LABELS},
            "category_labels": dict(CATEGORY_LABELS),
            "items": [],
            "stalled_alerts": [],
            "conversation_alerts": [],
            "reminders_due": [],
            "collector_errors": [],
            "reliability_alerts": [],
            "collector_heartbeat_status": reliability["collector_heartbeat_status"],
            "collector_heartbeat_alerts": [],
            "business_event_alerts": [],
            "unknown_receipts": [],
            "consecutive_collector_failures": reliability["consecutive_collector_failures"],
            "coverage_scope": DEFAULT_PATROL_CONFIG["coverage_scope"],
            "first_observed_tasks": updated_first_obs,
            "first_observed_conversations": updated_first_obs_conv,
            "stall_timeout_minutes": stall_timeout_minutes,
            "conversation_timeout_minutes": conversation_timeout_minutes,
            "repeat_reminder_minutes": repeat_reminder_minutes,
        }

    # Read-only fetch of rules & pending proposals from current ledger version
    all_rules = store.list_rules(include_inactive=True)
    active_by_key: dict[str, dict[str, Any]] = {}
    all_by_key: dict[str, list[dict[str, Any]]] = {}

    if chat_id:
        eff = store.resolve(chat_id, now=now)
        for r in eff.get("rules", []):
            active_by_key[r["rule_key"]] = r
    else:
        allowed_scopes = {"global"}
        if project_id:
            allowed_scopes.add(f"p:{project_id}")
        ordered_active = sorted(
            [r for r in all_rules if r.get("status") == "active" and r.get("scope") in allowed_scopes],
            key=lambda r: (0 if r.get("scope") == "global" else 1, 1 if r.get("locked") else 0),
        )
        locked_keys: set[str] = set()
        for r in ordered_active:
            rk = r["rule_key"]
            if r.get("scope") == "global" and r.get("locked"):
                active_by_key[rk] = r
                locked_keys.add(rk)
            elif rk not in locked_keys:
                active_by_key[rk] = r

    for r in all_rules:
        all_by_key.setdefault(r["rule_key"], []).append(r)

    pending_keys: set[str] = {
        str(p.get("rule_key"))
        for p in store.pending_inbox()
        if p.get("rule_key")
    }

    target_events = [] if is_no_new_events else (new_events if (state_file is not None and new_events) else event_list)
    recent_targets: dict[str, int] = {}
    items = [
        _classify_event(
            ev,
            active_by_key=active_by_key,
            all_by_key=all_by_key,
            pending_keys=pending_keys,
            now_ms=now_ms,
            tz_name=store.tz_name,
            recent_targets=recent_targets,
        )
        for ev in target_events
    ]

    # 0.4.4 Batch comment style frequency check across comment_style events
    comment_events = [
        ev for ev in target_events
        if str(ev.get("event_type") or "").strip().lower() in COMMENT_STYLE_TYPES
    ]
    if comment_events:
        batch_item = evaluate_comment_style_batch_frequency(comment_events)
        if batch_item is not None:
            batch_item["category_label"] = CATEGORY_LABELS[batch_item["category"]]
            batch_item["evaluation_mode"] = "programmatic"
            items.append(batch_item)

    # Record stalled & no-heartbeat tasks under "pending_verification" (待核实)
    for al in stalled_alerts:
        label_prefix = "无心跳告警" if al.get("alert_type") == "no_heartbeat" else "任务停滞无汇报监测"
        items.append({
            "event_id": f"stall:{al['task_id']}",
            "rule_key": label_prefix,
            "summary": f"「{al['title']}」已 {al['stalled_minutes']} 分钟（第 {al['reminder_count']} 次提醒）",
            "category": "pending_verification",
            "category_label": CATEGORY_LABELS["pending_verification"],
            "reason": f"卡在哪：{al['stuck_at']}；要拍板什么：{al['decision_needed']}",
            "matched_rule_id": None,
            "matched_rule_version": None,
            "matched_scope": None,
            "source": "stall_detector",
            "alert_type": al.get("alert_type", "stalled_timeout"),
        })

    # Record conversation-layer no-heartbeat stalls under "pending_verification" (待核实)
    for cal in conversation_alerts:
        items.append({
            "event_id": f"conv_stall:{cal['chat_id']}",
            "rule_key": "对话无心跳告警",
            "summary": f"对话「{cal['title']}」已 {cal['stalled_minutes']} 分钟无心跳（第 {cal['reminder_count']} 次提醒）",
            "category": "pending_verification",
            "category_label": CATEGORY_LABELS["pending_verification"],
            "reason": f"卡在哪：{cal['stuck_at']}；要拍板什么：{cal['decision_needed']}",
            "matched_rule_id": None,
            "matched_rule_version": None,
            "matched_scope": None,
            "source": "conversation_heartbeat_detector",
            "alert_type": "conversation_no_heartbeat",
        })

    # 0.4.5 P0 Reliability uncovered items (consecutive failures, hb stale, exec without events, unknown receipt)
    for uit in reliability["uncovered_items"]:
        uit_copy = dict(uit)
        uit_copy["category_label"] = CATEGORY_LABELS[uit_copy["category"]]
        items.append(uit_copy)

    # Record collector failures explicitly under "uncovered" (未覆盖) — NEVER silent!
    for idx, ce in enumerate(all_collector_errors, start=1):
        cname = str(ce.get("collector") or f"collector-{idx}")
        cerr = str(ce.get("error") or "未知采集错误")
        items.append({
            "event_id": f"collector:{cname}",
            "rule_key": f"采集器:{cname}",
            "summary": f"采集器「{cname}」采集失败，该来源当前未覆盖",
            "category": "uncovered",
            "category_label": CATEGORY_LABELS["uncovered"],
            "reason": f"采集失败：{cerr}；按巡查不变量禁止静默，已标记为未覆盖。",
            "matched_rule_id": None,
            "matched_rule_version": None,
            "matched_scope": None,
            "source": "collector_failure",
        })

    counts = {k: 0 for k in CATEGORY_LABELS}
    for it in items:
        counts[it["category"]] += 1

    cadence = resolve_patrol_cadence(
        activity_level=activity_level,
        new_events_count=len(target_events),
        has_active_tasks=eff_has_active,
        has_stalled_tasks=bool(all_stall_alerts),
        has_collector_errors=has_col_errs,
    )

    if state_file is not None:
        all_seen = list(seen_ids | {str(ev.get("event_id") or ev.get("id") or "") for ev in event_list if (ev.get("event_id") or ev.get("id"))})
        _save_patrol_state(
            state_file,
            {
                "last_digest": current_digest,
                "last_ledger_rev": ledger_rev,
                "last_checked_at": checked_at,
                "seen_event_ids": sorted(all_seen),
                "reminded_tasks": updated_reminders,
                "first_observed_tasks": updated_first_obs,
                "reminded_conversations": updated_conv_reminders,
                "first_observed_conversations": updated_first_obs_conv,
                "consecutive_collector_failures": reliability["consecutive_collector_failures"],
            },
        )

    should_emit = bool(reminders_due) or has_col_errs or (not is_no_new_events and not cadence["silent"])
    if is_no_new_events and all_stall_alerts:
        status_code = "alert_stalled"
    elif is_no_new_events and has_col_errs:
        status_code = "alert_collector_error"
    else:
        status_code = "checked"
    is_silent = not should_emit and not all_stall_alerts and not has_col_errs

    return {
        "schema_version": PATROL_SCHEMA_VERSION,
        "patrol_rules_version": PATROL_RULES_VERSION,
        "enabled": True,
        "read_only": True,
        "status": status_code,
        "silent": is_silent,
        "emit_report": should_emit,
        "ledger_rev": ledger_rev,
        "checked_at": checked_at,
        "scope_filter": {"chat_id": chat_id, "project_id": project_id},
        "events_digest": current_digest,
        "cadence": cadence,
        "counts": counts,
        "category_labels": dict(CATEGORY_LABELS),
        "items": items,
        "stalled_alerts": stalled_alerts,
        "conversation_alerts": conversation_alerts,
        "reminders_due": reminders_due,
        "collector_errors": all_collector_errors,
        "reliability_alerts": reliability_alerts,
        "collector_heartbeat_status": reliability["collector_heartbeat_status"],
        "collector_heartbeat_alerts": reliability["collector_heartbeat_alerts"],
        "business_event_alerts": reliability["business_event_alerts"],
        "unknown_receipts": unknown_receipts,
        "consecutive_collector_failures": reliability["consecutive_collector_failures"],
        "coverage_scope": DEFAULT_PATROL_CONFIG["coverage_scope"],
        "first_observed_tasks": updated_first_obs,
        "first_observed_conversations": updated_first_obs_conv,
        "stall_timeout_minutes": stall_timeout_minutes,
        "conversation_timeout_minutes": conversation_timeout_minutes,
        "repeat_reminder_minutes": repeat_reminder_minutes,
    }
