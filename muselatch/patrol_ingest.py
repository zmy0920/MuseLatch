"""MuseLatch 0.4.5 — P0 Event-Source Reliability, Batch Receipt Parsers &
Unknown-Format / Heartbeat-vs-Business Separation Engine.

Implements GPT P0 rulings for execution patrol reliability:
1. Collector Heartbeat vs Business Event Separation:
   A collector having a fresh heartbeat (`alive`) does NOT imply business events
   are complete. Both layers are evaluated and alerted independently.
2. Consecutive Failure & Silent Execution Alerts:
   - >= 2 consecutive collector failures -> immediate P0 alert (`consecutive_collector_failure`).
   - Execution record present with zero (or fewer than expected) matching business
     events -> immediate P0 alert (`execution_without_events`, category=`uncovered`),
     NEVER silent and NEVER marked `normal`.
3. Batch Receipt Parsing & Unknown-Format Preservation:
   - Parses 3 known batch receipt formats deterministically:
     a) `start_end_intervals` (起止时间 + 间隔序列)
     b) `timestamp_list` (发送时间逐条列表)
     c) `slash_time_chain` (斜杠时间链)
   - Unknown formats: NEVER dropped and NEVER guess-parsed. Preserves verbatim
     `raw_text` / `raw_payload`, marks `uncovered`, and raises an immediate P0 alert.
   - Detects timestamp precision (`second` vs `minute`) so minute-truncated
     timestamps (e.g., 示例帖子 1770s vs 1800s) route to `pending_verification`
     instead of false-positive `violation`.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .timeutil import parse_explicit_time

DEFAULT_COLLECTOR_HEARTBEAT_TIMEOUT_MINUTES = 15
DEFAULT_COMMENT_MIN_INTERVAL_SECONDS = 30
DEFAULT_POST_MIN_INTERVAL_SECONDS = 1800

# Patterns for timestamp parsing & precision detection
_FULL_DT_SEC_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:?\d{2}|Z)?)\b")
_FULL_DT_MIN_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2})(?!:\d{2})\b")
_TIME_SEC_RE = re.compile(r"\b(\d{1,2}:\d{2}:\d{2})\b")
_TIME_MIN_RE = re.compile(r"\b(\d{1,2}:\d{2})(?!:\d{2})\b")

# Format 1 text pattern: 起止时间 + 间隔序列
_START_END_INTERVAL_TEXT_RE = re.compile(
    r"(?:起止时间|时间段|时间范围)?\s*[：:]?\s*"
    r"(?P<start>(?:\d{4}-\d{2}-\d{2}[T\s])?\d{1,2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:?\d{2}|Z)?)"
    r"\s*(?:~|～|至|到|-|—)\s*"
    r"(?P<end>(?:\d{4}-\d{2}-\d{2}[T\s])?\d{1,2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:?\d{2}|Z)?)"
    r".*?(?:间隔(?:序列)?|intervals?)\s*[：:=]?\s*(?P<seq>[\d\s,，、sS秒/]+)",
    re.DOTALL,
)

# Format 3 text pattern: 斜杠时间链 (at least 2 slash-separated timestamps)
_SLASH_CHAIN_TOKEN_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[T\s])?\d{1,2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:?\d{2}|Z)?$"
)


def detect_timestamp_precision(ts_str: str) -> str:
    """Returns 'second' if seconds (:SS) are present, else 'minute'."""
    s = str(ts_str or "").strip()
    if re.search(r"\d{1,2}:\d{2}:\d{2}", s):
        return "second"
    return "minute"


def _parse_flexible_ts(
    raw: str,
    *,
    default_date: str | None,
    tz_name: str,
) -> tuple[str, int, str]:
    """Parses full ISO/YYYY-MM-DD HH:MM[:SS] or HH:MM[:SS] (using default_date).

    Returns (iso_str, epoch_ms, precision).
    """
    s = str(raw).strip()
    precision = detect_timestamp_precision(s)
    # Full date present
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        norm = s.replace(" ", "T", 1)
        if precision == "minute" and not re.search(r"[+-]\d{2}:?\d{2}|Z$", norm):
            norm = f"{norm}:00"
        elif precision == "minute":
            norm = re.sub(r"(\d{2}:\d{2})([+-]\d{2}:?\d{2}|Z)$", r"\1:00\2", norm)
        iso, ms = parse_explicit_time(norm, tz_name)
        assert iso is not None and ms is not None
        return iso, ms, precision

    # Time-only HH:MM[:SS]
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
    if not m:
        raise ValueError(f"无法解析时间戳: {raw!r}")
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    date_part = default_date or "2026-12-22"
    dt = datetime.strptime(f"{date_part} {hh:02d}:{mm:02d}:{ss:02d}", "%Y-%m-%d %H:%M:%S")
    dt = dt.replace(tzinfo=ZoneInfo(tz_name))
    iso = dt.isoformat(timespec="seconds")
    ms = int(dt.timestamp() * 1000)
    return iso, ms, precision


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


def _build_interval_events_from_timestamps(
    *,
    timestamps: list[tuple[str, int, str]],
    batch_id: str,
    collector_name: str,
    receipt_format: str,
    event_type: str,
    min_interval_seconds: int,
    rule_key: str,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for idx, (iso, ms, prec) in enumerate(timestamps):
        if idx == 0:
            interval_s = None
            eff_prec = prec
        else:
            prev_iso, prev_ms, prev_prec = timestamps[idx - 1]
            # Handle midnight rollover if time-only rolled past 23:59 -> 00:00
            diff_ms = ms - prev_ms
            if diff_ms < 0 and abs(diff_ms) > 12 * 3600 * 1000:
                diff_ms += 24 * 3600 * 1000
            interval_s = round(diff_ms / 1000.0, 3)
            eff_prec = "minute" if (prec == "minute" or prev_prec == "minute") else "second"

        events.append({
            "event_id": f"{batch_id}:item-{idx + 1}",
            "batch_id": batch_id,
            "execution_id": batch_id,
            "collector": collector_name,
            "receipt_format": receipt_format,
            "event_type": event_type,
            "rule_key": rule_key,
            "batch_index": idx,
            "is_first_in_batch": idx == 0,
            "timestamp": iso,
            "sent_at": iso,
            "interval_seconds": interval_s,
            "min_interval_seconds": min_interval_seconds,
            "time_precision": eff_prec,
            "summary": (
                f"批次 {batch_id} 第 {idx + 1}/{len(timestamps)} 条（首条，发送于 {iso}）"
                if idx == 0
                else f"批次 {batch_id} 第 {idx + 1}/{len(timestamps)} 条（间隔 {interval_s} 秒，精度：{eff_prec}）"
            ),
        })
    return events


def parse_batch_receipt(
    receipt: dict[str, Any] | str,
    *,
    default_date: str | None = None,
    tz_name: str = "Asia/Shanghai",
    default_event_type: str = "comment_interval",
    default_min_interval_seconds: int = DEFAULT_COMMENT_MIN_INTERVAL_SECONDS,
    default_collector: str = "receipt_parser",
) -> dict[str, Any]:
    """Deterministically parses one batch receipt in one of 3 known formats.

    Known formats:
    1. `start_end_intervals`: 起止时间 + 间隔序列
    2. `timestamp_list`: 发送时间逐条列表
    3. `slash_time_chain`: 斜杠时间链

    Unknown formats are NEVER dropped or guess-parsed; returns `ok=False, format='unknown'`
    with verbatim `raw_text` and `raw_payload` preserved.
    """
    if isinstance(receipt, str):
        raw_text = receipt
        raw_payload: Any = receipt
        meta: dict[str, Any] = {}
    elif isinstance(receipt, dict):
        raw_payload = receipt
        raw_text = str(receipt.get("raw_text") or receipt.get("text") or json.dumps(receipt, ensure_ascii=False))
        meta = receipt
    else:
        return {
            "ok": False,
            "format": "unknown",
            "batch_id": "unknown-receipt",
            "collector": default_collector,
            "raw_text": str(receipt),
            "raw_payload": receipt,
            "events": [],
            "reason": "回执既非字典也非文本，无法识别格式，已保留原文并标记未覆盖。",
        }

    batch_id = str(meta.get("batch_id") or meta.get("execution_id") or meta.get("id") or "batch-1").strip()
    collector_name = str(meta.get("collector") or default_collector).strip()
    event_type = str(meta.get("event_type") or default_event_type).strip().lower()
    min_interval = int(
        meta.get("min_interval_seconds")
        or (DEFAULT_POST_MIN_INTERVAL_SECONDS if "post" in event_type else default_min_interval_seconds)
    )
    rule_key = str(meta.get("rule_key") or ("主帖间隔" if "post" in event_type else "评论间隔")).strip()
    base_date = str(meta.get("date") or meta.get("base_date") or default_date or "2026-12-22").strip()
    explicit_fmt = str(meta.get("format") or "").strip().lower()
    explicit_precision = str(meta.get("time_precision") or meta.get("precision") or "").strip().lower() or None

    # --- Format 1 (structured): start_end_intervals ---
    if isinstance(receipt, dict) and (
        explicit_fmt in ("start_end_intervals", "start_end_interval", "起止时间+间隔序列")
        or ("start_time" in receipt and "intervals_seconds" in receipt)
    ):
        start_raw = receipt.get("start_time")
        intervals = receipt.get("intervals_seconds")
        if start_raw and isinstance(intervals, list) and len(intervals) > 0:
            try:
                start_iso, start_ms, start_prec = _parse_flexible_ts(str(start_raw), default_date=base_date, tz_name=tz_name)
                eff_prec = explicit_precision or start_prec
                count = int(receipt.get("count") or (len(intervals) + 1))
                events: list[dict[str, Any]] = []
                cur_ms = start_ms

                # If count == len(intervals) + 1: item 0 is start_time (first in batch), item i has intervals[i-1]
                # If count == len(intervals): every item i has intervals[i]
                if count == len(intervals):
                    for idx, raw_iv in enumerate(intervals):
                        iv_s = float(raw_iv)
                        if idx > 0:
                            cur_ms += int(round(iv_s * 1000))
                        iso = datetime.fromtimestamp(cur_ms / 1000.0, tz=ZoneInfo(tz_name)).isoformat(timespec="seconds")
                        events.append({
                            "event_id": f"{batch_id}:item-{idx + 1}",
                            "batch_id": batch_id,
                            "execution_id": batch_id,
                            "collector": collector_name,
                            "receipt_format": "start_end_intervals",
                            "event_type": event_type,
                            "rule_key": rule_key,
                            "batch_index": idx,
                            "is_first_in_batch": False,
                            "timestamp": iso,
                            "sent_at": iso,
                            "interval_seconds": iv_s,
                            "min_interval_seconds": min_interval,
                            "time_precision": eff_prec,
                            "summary": f"批次 {batch_id} 第 {idx + 1}/{count} 条（间隔 {iv_s} 秒）",
                        })
                else:
                    # Standard N items with N-1 intervals
                    events.append({
                        "event_id": f"{batch_id}:item-1",
                        "batch_id": batch_id,
                        "execution_id": batch_id,
                        "collector": collector_name,
                        "receipt_format": "start_end_intervals",
                        "event_type": event_type,
                        "rule_key": rule_key,
                        "batch_index": 0,
                        "is_first_in_batch": True,
                        "timestamp": start_iso,
                        "sent_at": start_iso,
                        "interval_seconds": None,
                        "min_interval_seconds": min_interval,
                        "time_precision": eff_prec,
                        "summary": f"批次 {batch_id} 第 1/{len(intervals) + 1} 条（首条，发送于 {start_iso}）",
                    })
                    for idx, raw_iv in enumerate(intervals, start=1):
                        iv_s = float(raw_iv)
                        cur_ms += int(round(iv_s * 1000))
                        iso = datetime.fromtimestamp(cur_ms / 1000.0, tz=ZoneInfo(tz_name)).isoformat(timespec="seconds")
                        events.append({
                            "event_id": f"{batch_id}:item-{idx + 1}",
                            "batch_id": batch_id,
                            "execution_id": batch_id,
                            "collector": collector_name,
                            "receipt_format": "start_end_intervals",
                            "event_type": event_type,
                            "rule_key": rule_key,
                            "batch_index": idx,
                            "is_first_in_batch": False,
                            "timestamp": iso,
                            "sent_at": iso,
                            "interval_seconds": iv_s,
                            "min_interval_seconds": min_interval,
                            "time_precision": eff_prec,
                            "summary": f"批次 {batch_id} 第 {idx + 1}/{len(intervals) + 1} 条（间隔 {iv_s} 秒）",
                        })
                return {
                    "ok": True,
                    "format": "start_end_intervals",
                    "batch_id": batch_id,
                    "collector": collector_name,
                    "raw_text": raw_text,
                    "events": events,
                }
            except Exception:
                pass  # Fall through to unknown format without guessing

    # --- Format 2 (structured): timestamp_list ---
    if isinstance(receipt, dict) and (
        explicit_fmt in ("timestamp_list", "sent_time_list", "发送时间逐条列表")
        or isinstance(receipt.get("timestamps"), list)
        or (isinstance(receipt.get("items"), list) and receipt["items"] and isinstance(receipt["items"][0], dict) and ("sent_at" in receipt["items"][0] or "timestamp" in receipt["items"][0]))
    ):
        raw_list = receipt.get("timestamps")
        if raw_list is None and isinstance(receipt.get("items"), list):
            raw_list = [it.get("sent_at") or it.get("timestamp") for it in receipt["items"]]
        if isinstance(raw_list, list) and len(raw_list) > 0:
            try:
                parsed = [_parse_flexible_ts(str(t), default_date=base_date, tz_name=tz_name) for t in raw_list]
                if explicit_precision:
                    parsed = [(iso, ms, explicit_precision) for (iso, ms, _p) in parsed]
                events = _build_interval_events_from_timestamps(
                    timestamps=parsed,
                    batch_id=batch_id,
                    collector_name=collector_name,
                    receipt_format="timestamp_list",
                    event_type=event_type,
                    min_interval_seconds=min_interval,
                    rule_key=rule_key,
                )
                return {
                    "ok": True,
                    "format": "timestamp_list",
                    "batch_id": batch_id,
                    "collector": collector_name,
                    "raw_text": raw_text,
                    "events": events,
                }
            except Exception:
                pass

    # --- Format 3 (structured): slash_time_chain ---
    chain_str: str | None = None
    if isinstance(receipt, dict) and (
        explicit_fmt in ("slash_time_chain", "斜杠时间链") or isinstance(receipt.get("chain"), str)
    ):
        chain_str = str(receipt.get("chain") or receipt.get("raw_text") or "").strip()
    elif isinstance(receipt, str):
        chain_str = receipt.strip()

    # Try text-based parsing ONLY on clear known patterns (never guess!)
    text_candidate = chain_str if chain_str is not None else (
        str(receipt.get("raw_text") or receipt.get("text") or "").strip() if isinstance(receipt, dict) else ""
    )

    if text_candidate:
        # 1) Text Format 1: 起止时间 + 间隔序列
        m1 = _START_END_INTERVAL_TEXT_RE.search(text_candidate)
        if m1:
            nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", m1.group("seq"))]
            if nums:
                try:
                    start_iso, start_ms, start_prec = _parse_flexible_ts(m1.group("start"), default_date=base_date, tz_name=tz_name)
                    eff_prec = explicit_precision or start_prec
                    events = [{
                        "event_id": f"{batch_id}:item-1",
                        "batch_id": batch_id,
                        "execution_id": batch_id,
                        "collector": collector_name,
                        "receipt_format": "start_end_intervals",
                        "event_type": event_type,
                        "rule_key": rule_key,
                        "batch_index": 0,
                        "is_first_in_batch": True,
                        "timestamp": start_iso,
                        "sent_at": start_iso,
                        "interval_seconds": None,
                        "min_interval_seconds": min_interval,
                        "time_precision": eff_prec,
                        "summary": f"批次 {batch_id} 第 1/{len(nums) + 1} 条（首条，发送于 {start_iso}）",
                    }]
                    cur_ms = start_ms
                    for idx, iv_s in enumerate(nums, start=1):
                        cur_ms += int(round(iv_s * 1000))
                        iso = datetime.fromtimestamp(cur_ms / 1000.0, tz=ZoneInfo(tz_name)).isoformat(timespec="seconds")
                        events.append({
                            "event_id": f"{batch_id}:item-{idx + 1}",
                            "batch_id": batch_id,
                            "execution_id": batch_id,
                            "collector": collector_name,
                            "receipt_format": "start_end_intervals",
                            "event_type": event_type,
                            "rule_key": rule_key,
                            "batch_index": idx,
                            "is_first_in_batch": False,
                            "timestamp": iso,
                            "sent_at": iso,
                            "interval_seconds": iv_s,
                            "min_interval_seconds": min_interval,
                            "time_precision": eff_prec,
                            "summary": f"批次 {batch_id} 第 {idx + 1}/{len(nums) + 1} 条（间隔 {iv_s} 秒）",
                        })
                    return {
                        "ok": True,
                        "format": "start_end_intervals",
                        "batch_id": batch_id,
                        "collector": collector_name,
                        "raw_text": raw_text,
                        "events": events,
                    }
                except Exception:
                    pass

        # 2) Text Format 3: 斜杠时间链 ("23:44:00/23:44:35/23:45:10" or with optional prefix)
        slash_body = re.sub(r"^(?:发送时间链|时间链|斜杠时间链)\s*[：:]\s*", "", text_candidate).strip()
        if "/" in slash_body:
            parts = [p.strip() for p in slash_body.split("/") if p.strip()]
            if len(parts) >= 2 and all(_SLASH_CHAIN_TOKEN_RE.match(p) for p in parts):
                try:
                    parsed = [_parse_flexible_ts(p, default_date=base_date, tz_name=tz_name) for p in parts]
                    if explicit_precision:
                        parsed = [(iso, ms, explicit_precision) for (iso, ms, _p) in parsed]
                    events = _build_interval_events_from_timestamps(
                        timestamps=parsed,
                        batch_id=batch_id,
                        collector_name=collector_name,
                        receipt_format="slash_time_chain",
                        event_type=event_type,
                        min_interval_seconds=min_interval,
                        rule_key=rule_key,
                    )
                    return {
                        "ok": True,
                        "format": "slash_time_chain",
                        "batch_id": batch_id,
                        "collector": collector_name,
                        "raw_text": raw_text,
                        "events": events,
                    }
                except Exception:
                    pass

        # 3) Text Format 2: 发送时间逐条列表 (multi-line numbered/bulleted or comma list of pure timestamps)
        lines = [ln.strip() for ln in text_candidate.splitlines() if ln.strip()]
        if len(lines) >= 2:
            cleaned_tokens: list[str] = []
            all_match = True
            for ln in lines:
                tok = re.sub(r"^(?:[-*•]|\d+[.)、])\s*", "", ln).strip()
                if _SLASH_CHAIN_TOKEN_RE.match(tok):
                    cleaned_tokens.append(tok)
                else:
                    all_match = False
                    break
            if all_match and len(cleaned_tokens) >= 2:
                try:
                    parsed = [_parse_flexible_ts(p, default_date=base_date, tz_name=tz_name) for p in cleaned_tokens]
                    if explicit_precision:
                        parsed = [(iso, ms, explicit_precision) for (iso, ms, _p) in parsed]
                    events = _build_interval_events_from_timestamps(
                        timestamps=parsed,
                        batch_id=batch_id,
                        collector_name=collector_name,
                        receipt_format="timestamp_list",
                        event_type=event_type,
                        min_interval_seconds=min_interval,
                        rule_key=rule_key,
                    )
                    return {
                        "ok": True,
                        "format": "timestamp_list",
                        "batch_id": batch_id,
                        "collector": collector_name,
                        "raw_text": raw_text,
                        "events": events,
                    }
                except Exception:
                    pass

    # --- Unknown Format: NEVER drop, NEVER guess-parse! ---
    return {
        "ok": False,
        "format": "unknown",
        "batch_id": batch_id,
        "collector": collector_name,
        "raw_text": raw_text,
        "raw_payload": raw_payload,
        "events": [],
        "reason": f"未知批次回执格式（batch_id={batch_id}），禁止猜测解析与丢弃；已保留原文并标记为未覆盖。",
    }


def parse_receipts(
    receipts: list[dict[str, Any] | str] | None,
    *,
    default_date: str | None = None,
    tz_name: str = "Asia/Shanghai",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parses a list of batch receipts -> (parsed_events, unknown_receipts)."""
    parsed_events: list[dict[str, Any]] = []
    unknown_receipts: list[dict[str, Any]] = []
    for idx, rec in enumerate(receipts or [], start=1):
        res = parse_batch_receipt(rec, default_date=default_date, tz_name=tz_name)
        if res["ok"]:
            parsed_events.extend(res["events"])
        else:
            if res["batch_id"] == "batch-1" and idx > 1:
                res["batch_id"] = f"batch-{idx}"
            unknown_receipts.append(res)
    return parsed_events, unknown_receipts


# ---------------------------------------------------------------------------
# P0 #1 & #2: Event-Source Reliability Evaluator
# ---------------------------------------------------------------------------

def evaluate_event_source_reliability(
    *,
    now_ms: int,
    tz_name: str,
    collector_heartbeats: list[dict[str, Any]] | None = None,
    execution_records: list[dict[str, Any]] | None = None,
    all_events: list[dict[str, Any]] | None = None,
    unknown_receipts: list[dict[str, Any]] | None = None,
    collector_errors: list[dict[str, Any]] | None = None,
    succeeded_collectors: list[str] | None = None,
    prior_consecutive_failures: dict[str, int] | None = None,
    collector_heartbeat_timeout_minutes: int = DEFAULT_COLLECTOR_HEARTBEAT_TIMEOUT_MINUTES,
) -> dict[str, Any]:
    """Evaluates P0 event-source reliability across 4 orthogonal checks:

    1. Collector heartbeat health (separate from business events)
    2. Consecutive collector failures (>= 2 rounds -> immediate P0 alert)
    3. Execution records without corresponding business events (silent source / format drift)
    4. Unknown receipt formats (verbatim preservation + uncovered + P0 alert)
    """
    hb_timeout_min = max(1, int(collector_heartbeat_timeout_minutes))
    events_list = list(all_events or [])
    consec_state: dict[str, int] = {
        str(k): int(v) for k, v in (prior_consecutive_failures or {}).items()
    }

    collector_heartbeat_status: list[dict[str, Any]] = []
    collector_heartbeat_alerts: list[dict[str, Any]] = []
    business_event_alerts: list[dict[str, Any]] = []
    reliability_alerts: list[dict[str, Any]] = []
    uncovered_items: list[dict[str, Any]] = []

    # 1) Consecutive collector failures tracking (P0 #2)
    failed_names: set[str] = set()
    for ce in collector_errors or []:
        cname = str(ce.get("collector") or "unnamed_collector")
        failed_names.add(cname)
        consec_state[cname] = consec_state.get(cname, 0) + 1
        streak = consec_state[cname]
        if streak >= 2:
            al = {
                "alert_type": "consecutive_collector_failure",
                "layer": "collector_reliability",
                "severity": "P0",
                "collector": cname,
                "consecutive_failures": streak,
                "error": str(ce.get("error") or "采集失败"),
                "should_remind_now": True,
                "message": f"【P0 连续采集失败告警】采集器「{cname}」已连续 {streak} 轮采集失败（最近错误：{ce.get('error') or '未知'}），请立即排查事件源。",
            }
            reliability_alerts.append(al)
            uncovered_items.append({
                "event_id": f"p0:consec_fail:{cname}",
                "rule_key": f"事件源可靠性 · 连续采集失败({cname})",
                "summary": f"采集器「{cname}」连续 {streak} 轮采集失败",
                "category": "uncovered",
                "reason": al["message"],
                "matched_rule_id": None,
                "matched_rule_version": None,
                "matched_scope": None,
                "source": "reliability_p0",
                "alert_type": "consecutive_collector_failure",
            })

    for sname in succeeded_collectors or []:
        if sname not in failed_names:
            consec_state[str(sname)] = 0

    # 2) Collector heartbeat layer — strictly separated from business events (P0 #1)
    for hb in collector_heartbeats or []:
        if not isinstance(hb, dict):
            continue
        cname = str(hb.get("collector") or hb.get("name") or "unnamed_collector").strip()
        hb_ms = _parse_ts_ms(hb.get("last_heartbeat_at") or hb.get("heartbeat_at"), tz_name)
        hb_status_raw = str(hb.get("status") or "ok").strip().lower()
        per_timeout = max(1, int(hb.get("heartbeat_timeout_minutes") or hb_timeout_min))

        if hb_ms is None:
            hb_alive = False
            age_min = None
            hb_state_label = "missing_heartbeat"
        else:
            age_min = max(0, int((now_ms - hb_ms) // 60_000))
            hb_alive = (age_min < per_timeout) and (hb_status_raw not in ("down", "dead", "error", "failed"))
            hb_state_label = "fresh" if hb_alive else "stale"

        # Count matching business events for this collector independently
        matching_evs = [
            ev for ev in events_list
            if str(ev.get("collector") or "").strip() == cname
        ]
        biz_count = len(matching_evs)
        if hb.get("business_event_count") is not None and biz_count == 0:
            biz_count = int(hb["business_event_count"])

        collector_heartbeat_status.append({
            "collector": cname,
            "heartbeat_alive": hb_alive,
            "heartbeat_status": hb_state_label,
            "heartbeat_age_minutes": age_min,
            "business_event_count": biz_count,
            "last_business_event_at": hb.get("last_business_event_at"),
        })

        if not hb_alive:
            al = {
                "alert_type": "collector_heartbeat_stale",
                "layer": "collector_heartbeat",
                "severity": "P0",
                "collector": cname,
                "heartbeat_age_minutes": age_min,
                "timeout_minutes": per_timeout,
                "should_remind_now": True,
                "message": (
                    f"【P0 采集器心跳异常】采集器「{cname}」心跳缺失或已超时"
                    f"（{f'{age_min} 分钟 >= {per_timeout} 分钟' if age_min is not None else '无心跳时间戳'}）。"
                ),
            }
            collector_heartbeat_alerts.append(al)
            reliability_alerts.append(al)
            uncovered_items.append({
                "event_id": f"p0:hb_stale:{cname}",
                "rule_key": f"采集器心跳 · {cname}",
                "summary": f"采集器「{cname}」心跳异常（{hb_state_label}）",
                "category": "uncovered",
                "reason": al["message"],
                "matched_rule_id": None,
                "matched_rule_version": None,
                "matched_scope": None,
                "source": "reliability_p0",
                "alert_type": "collector_heartbeat_stale",
            })

    # 3) Business event layer: Execution records without corresponding business events (P0 #1 & #2)
    for idx, ex in enumerate(execution_records or [], start=1):
        if not isinstance(ex, dict):
            continue
        exec_id = str(ex.get("execution_id") or ex.get("batch_id") or ex.get("id") or f"exec-{idx}").strip()
        cname = str(ex.get("collector") or "").strip()
        ev_type = str(ex.get("event_type") or "").strip().lower()
        expected_min = int(ex.get("expected_event_count") if ex.get("expected_event_count") is not None else 1)
        summary = str(ex.get("summary") or exec_id).strip()

        matched: list[dict[str, Any]] = []
        for ev in events_list:
            ev_exec_id = str(ev.get("execution_id") or ev.get("batch_id") or "").strip()
            if ev_exec_id and ev_exec_id == exec_id:
                matched.append(ev)
                continue
            if not ev_exec_id:
                col_ok = (not cname) or (str(ev.get("collector") or "").strip() == cname)
                type_ok = (not ev_type) or (str(ev.get("event_type") or "").strip().lower() == ev_type)
                if col_ok and type_ok:
                    matched.append(ev)

        if len(matched) < expected_min:
            hb_info = next((h for h in collector_heartbeat_status if h["collector"] == cname), None)
            hb_note = (
                "（注意：采集器心跳虽新鲜，但业务事件缺失，已独立告警）"
                if (hb_info and hb_info["heartbeat_alive"])
                else ""
            )
            al = {
                "alert_type": "execution_without_events",
                "layer": "business_events",
                "severity": "P0",
                "execution_id": exec_id,
                "collector": cname or None,
                "expected_event_count": expected_min,
                "actual_event_count": len(matched),
                "collector_heartbeat_alive": hb_info["heartbeat_alive"] if hb_info else None,
                "should_remind_now": True,
                "message": (
                    f"【P0 有执行无业务事件告警】执行记录「{summary}」（{exec_id}）预期至少 {expected_min} 条业务事件，"
                    f"实际仅采集到 {len(matched)} 条，疑似事件源静默或回执格式变更漏采{hb_note}。"
                ),
            }
            business_event_alerts.append(al)
            reliability_alerts.append(al)
            uncovered_items.append({
                "event_id": f"p0:exec_no_events:{exec_id}",
                "rule_key": "事件源可靠性 · 有执行无事件",
                "summary": f"「{summary}」实采 {len(matched)}/{expected_min} 条业务事件",
                "category": "uncovered",
                "reason": al["message"],
                "matched_rule_id": None,
                "matched_rule_version": None,
                "matched_scope": None,
                "source": "reliability_p0",
                "alert_type": "execution_without_events",
            })

    # 4) Unknown receipt formats (P0 #3) — preserve verbatim raw_text, mark uncovered, alert immediately
    for idx, urec in enumerate(unknown_receipts or [], start=1):
        bid = str(urec.get("batch_id") or f"unknown-{idx}")
        raw_text = str(urec.get("raw_text") or "")
        al = {
            "alert_type": "unknown_receipt_format",
            "layer": "business_events",
            "severity": "P0",
            "batch_id": bid,
            "collector": urec.get("collector"),
            "raw_text": raw_text,
            "raw_payload": urec.get("raw_payload"),
            "should_remind_now": True,
            "message": f"【P0 未知回执格式告警】批次「{bid}」回执格式无法识别，已保留原文并标记未覆盖，禁止静默或猜测解析。",
        }
        business_event_alerts.append(al)
        reliability_alerts.append(al)
        uncovered_items.append({
            "event_id": f"p0:unknown_receipt:{bid}",
            "rule_key": "事件源可靠性 · 未知回执格式",
            "summary": f"批次「{bid}」回执格式未知（已保留原文）",
            "category": "uncovered",
            "reason": str(urec.get("reason") or al["message"]),
            "raw_text": raw_text,
            "matched_rule_id": None,
            "matched_rule_version": None,
            "matched_scope": None,
            "source": "reliability_p0",
            "alert_type": "unknown_receipt_format",
        })

    return {
        "collector_heartbeat_status": collector_heartbeat_status,
        "collector_heartbeat_alerts": collector_heartbeat_alerts,
        "business_event_alerts": business_event_alerts,
        "reliability_alerts": reliability_alerts,
        "uncovered_items": uncovered_items,
        "consecutive_collector_failures": consec_state,
    }
