"""Module 4: Pre-execution credential verification & controlled demo executor.

IMPORTANT BOUNDARY:
This module enforces pre-execution checks ONLY for actions routed through
check_execution() / ControlledExecutor. It CANNOT intercept platform tool calls
that bypass this entry point. Only fictional demo actions are included here.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Callable

from .errors import MuseLatchError
from .normalize import canonical_json
from .store import RuleStore

BYPASS_DISCLAIMER = (
    "安全边界提示：受控执行入口仅能校验经过本入口调用的动作，"
    "无法拦截绕开该入口的平台原生工具调用。"
)


def _insert_basis_row(
    conn: sqlite3.Connection,
    *,
    chat_id: str,
    project_id: str | None,
    epoch: int,
    ledger_rev: int,
    stamp: str,
    action_name: str,
    decision: str,
    reason_code: str,
    effective_rules: list[dict[str, Any]],
    checked_at: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO execution_basis (
            chat_id, project_id, epoch, ledger_rev, stamp,
            action_name, decision, reason_code, effective_rules_json, checked_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            chat_id,
            project_id,
            epoch,
            ledger_rev,
            stamp,
            action_name,
            decision,
            reason_code,
            canonical_json(
                [
                    {
                        "id": r["id"],
                        "scope": r["scope"],
                        "rule_key": r["rule_key"],
                        "version": r["version"],
                        "is_temp": r["is_temp"],
                        "effective_at": r["effective_at"],
                        "expires_at": r["expires_at"],
                    }
                    for r in effective_rules
                ]
            ),
            checked_at,
        ),
    )
    if cur.lastrowid is None:
        raise MuseLatchError("BASIS_WRITE_FAILED", "执行依据写入未返回有效记录 ID。")
    return int(cur.lastrowid)


def check_execution(
    store: RuleStore,
    *,
    chat_id: str,
    stamp: str | None,
    action_name: str,
    now: str | int | datetime | None = None,
    record_basis: bool = True,
) -> dict[str, Any]:
    """Verifies that a version credential (stamp) is still valid before an action.

    0.2.2 Real-Time Lock-Wait Hardening:
    - Separates fixed test-injected `now` from the real-time path (`now is None`).
    - In the real-time path, time is re-sampled AFTER acquiring the SQLite
      BEGIN IMMEDIATE write lock, effective rules are re-resolved at that
      in-lock decision timestamp, and execution_basis records the actual
      in-lock decision timestamp.
    - If a temp rule expires or activates while waiting for the write lock,
      the old stamp is immediately rejected with RELOAD.
    - If acquiring the write lock times out, raises DB_UNAVAILABLE and blocks
      the action.
    """
    if not stamp or not isinstance(stamp, str) or not stamp.strip():
        raise MuseLatchError(
            "EVIDENCE_MISSING",
            "缺少执行凭据 stamp，受控执行入口拒绝继续。",
        )

    is_realtime = now is None
    init_iso, init_ms = store._now(now)

    # Initial read to verify DB availability and baseline state.
    initial = store.effective(chat_id, now=init_ms)

    if not record_basis:
        if initial["stamp"] != stamp:
            raise MuseLatchError(
                "RELOAD",
                "执行凭据已过期或与最新有效规则/归属不匹配，已阻止动作执行。",
                details={
                    "provided_stamp": stamp,
                    "current_stamp": initial["stamp"],
                    "current_rev": initial["ledger_rev"],
                    "current_epoch": initial["epoch"],
                    "current_project_id": initial["project_id"],
                    "checked_at": init_iso,
                    "checked_at_ms": init_ms,
                    "disclaimer": BYPASS_DISCLAIMER,
                },
            )
        return {
            "allowed": True,
            "basis_id": None,
            "action_name": action_name,
            "chat_id": chat_id,
            "project_id": initial["project_id"],
            "epoch": initial["epoch"],
            "ledger_rev": initial["ledger_rev"],
            "stamp": initial["stamp"],
            "checked_at": init_iso,
            "checked_at_ms": init_ms,
            "next_expiry_ms": initial.get("next_expiry_ms"),
            "next_transition_ms": initial.get("next_transition_ms"),
            "effective_rule_count": len(initial["rules"]),
            "rules": initial["rules"],
            "disclaimer": BYPASS_DISCLAIMER,
        }

    # Atomic verification + persistence inside one BEGIN IMMEDIATE transaction.
    denied_details: dict[str, Any] | None = None
    basis_id: int | None = None
    current: dict[str, Any] = initial
    decision_iso: str = init_iso
    decision_ms: int = init_ms

    try:
        with store._write_tx() as conn:
            # CRITICAL (0.2.2): On the real-time path, re-sample clock AFTER acquiring
            # the BEGIN IMMEDIATE write lock so lock-wait delays cannot smuggle an
            # expired or newly-activated temporary rule past the gate.
            if is_realtime:
                decision_iso, decision_ms = store._now(None)
            else:
                decision_iso, decision_ms = init_iso, init_ms

            current = store._resolve_in_conn(conn, chat_id, decision_ms)
            current["resolved_at"] = decision_iso

            if current["ledger_rev"] != initial["ledger_rev"] or current["stamp"] != stamp:
                denied_details = {
                    "provided_stamp": stamp,
                    "current_stamp": current["stamp"],
                    "current_rev": current["ledger_rev"],
                    "initial_rev": initial["ledger_rev"],
                    "current_epoch": current["epoch"],
                    "current_project_id": current["project_id"],
                    "initial_at": init_iso,
                    "initial_at_ms": init_ms,
                    "decision_at": decision_iso,
                    "decision_at_ms": decision_ms,
                    "disclaimer": BYPASS_DISCLAIMER,
                }
                try:
                    _insert_basis_row(
                        conn,
                        chat_id=chat_id,
                        project_id=current["project_id"],
                        epoch=current["epoch"],
                        ledger_rev=current["ledger_rev"],
                        stamp=stamp,
                        action_name=action_name,
                        decision="denied",
                        reason_code="RELOAD",
                        effective_rules=current["rules"],
                        checked_at=decision_iso,
                    )
                except (sqlite3.Error, MuseLatchError) as log_exc:
                    denied_details["basis_persist_error"] = str(log_exc)
            else:
                try:
                    basis_id = _insert_basis_row(
                        conn,
                        chat_id=chat_id,
                        project_id=current["project_id"],
                        epoch=current["epoch"],
                        ledger_rev=current["ledger_rev"],
                        stamp=stamp,
                        action_name=action_name,
                        decision="allowed",
                        reason_code="OK",
                        effective_rules=current["rules"],
                        checked_at=decision_iso,
                    )
                except sqlite3.Error as exc:
                    raise MuseLatchError(
                        "BASIS_WRITE_FAILED",
                        f"执行依据写入失败，已阻止受控动作运行：{exc}",
                        details={"chat_id": chat_id, "action_name": action_name},
                    ) from exc
    except MuseLatchError as exc:
        if denied_details is not None:
            raise MuseLatchError(
                "RELOAD",
                "执行凭据已过期、时间边界已跨越或规则版本发生变化，已阻止动作执行。",
                details=denied_details,
            ) from exc
        if exc.code == "STALE" and (exc.details or {}).get("reason") == "lock_timeout":
            raise MuseLatchError(
                "DB_UNAVAILABLE",
                "受控执行入口等待数据库写锁超时，无法在当前时刻核实有效规则，已阻止动作执行。",
                "请稍后重新查询 effective 并重试，切勿在数据库锁超时状态下继续执行动作。",
                details={"chat_id": chat_id, "action_name": action_name, **(exc.details or {})},
            ) from exc
        raise
    except sqlite3.Error as exc:
        if denied_details is not None:
            denied_details["basis_persist_error"] = str(exc)
            raise MuseLatchError(
                "RELOAD",
                "执行凭据已过期、时间边界已跨越或规则版本发生变化，已阻止动作执行。",
                details=denied_details,
            ) from exc
        raise MuseLatchError(
            "BASIS_WRITE_FAILED",
            f"执行依据写入失败，已阻止受控动作运行：{exc}",
            details={"chat_id": chat_id, "action_name": action_name},
        ) from exc

    if denied_details is not None:
        raise MuseLatchError(
            "RELOAD",
            "执行凭据已过期、时间边界已跨越或规则版本发生变化，已阻止动作执行。",
            details=denied_details,
        )

    if basis_id is None:
        raise MuseLatchError(
            "BASIS_WRITE_FAILED",
            "未能确认执行依据持久化成功，受控执行入口拒绝继续。",
        )

    return {
        "allowed": True,
        "basis_id": basis_id,
        "action_name": action_name,
        "chat_id": chat_id,
        "project_id": current["project_id"],
        "epoch": current["epoch"],
        "ledger_rev": current["ledger_rev"],
        "stamp": current["stamp"],
        "checked_at": decision_iso,
        "checked_at_ms": decision_ms,
        "next_expiry_ms": current.get("next_expiry_ms"),
        "next_transition_ms": current.get("next_transition_ms"),
        "effective_rule_count": len(current["rules"]),
        "rules": current["rules"],
        "disclaimer": BYPASS_DISCLAIMER,
    }


def _demo_draft_booklist(payload: dict[str, Any], effective: dict[str, Any]) -> dict[str, Any]:
    """Fictional demo action: drafts a mock booklist summary using active rules."""
    rule_map = {r["rule_key"]: r for r in effective["rules"]}
    length_rule = rule_map.get("书单长度")
    max_books = (length_rule["params"].get("max_books") if length_rule else None) or 5
    topic = payload.get("topic", "自然与科学")
    return {
        "demo_only": True,
        "action": "demo_draft_booklist",
        "topic": topic,
        "applied_max_books": max_books,
        "applied_rules": [f"{r['rule_key']} (v{r['version']})" for r in effective["rules"]],
        "note": "仅虚构动作演示，未执行任何真实发帖、评论或外部账号操作。",
    }


def _demo_format_summary(payload: dict[str, Any], effective: dict[str, Any]) -> dict[str, Any]:
    """Fictional demo action: formats a mock summary according to active rules."""
    return {
        "demo_only": True,
        "action": "demo_format_summary",
        "title": payload.get("title", "演示摘要"),
        "applied_rules": [f"{r['rule_key']} (v{r['version']})" for r in effective["rules"]],
        "note": "仅虚构动作演示，未执行任何真实外部动作。",
    }


DEMO_ACTIONS: dict[str, Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]] = {
    "demo_draft_booklist": _demo_draft_booklist,
    "demo_format_summary": _demo_format_summary,
}


class ControlledExecutor:
    """Generic pre-execution gated runner (strictly fictional demo actions only)."""

    def __init__(self, store: RuleStore) -> None:
        self.store = store

    def run_demo_action(
        self,
        *,
        chat_id: str,
        stamp: str | None,
        action_name: str,
        payload: dict[str, Any] | None = None,
        now: str | int | datetime | None = None,
        _before_deliver_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        if action_name not in DEMO_ACTIONS:
            raise MuseLatchError(
                "NOT_FOUND",
                f"仅支持虚构演示动作：{', '.join(sorted(DEMO_ACTIONS.keys()))}",
                "请勿接入生产动作；测试请使用 demo_draft_booklist 或 demo_format_summary。",
            )
        verified = check_execution(
            self.store,
            chat_id=chat_id,
            stamp=stamp,
            action_name=action_name,
            now=now,
            record_basis=True,
        )

        if _before_deliver_hook is not None:
            _before_deliver_hook(verified)

        # Pre-delivery real-time boundary guard: if a temporary rule's activation
        # or expiry boundary was crossed between lock release and action delivery,
        # cancel delivery, log a denied cancellation record, and raise RELOAD.
        if now is None:
            next_tr = verified.get("next_transition_ms")
            if next_tr is not None:
                deliver_iso, deliver_ms = self.store._now(None)
                if deliver_ms >= next_tr:
                    cancel_details: dict[str, Any] = {
                        "provided_stamp": stamp,
                        "verified_basis_id": verified.get("basis_id"),
                        "next_transition_ms": next_tr,
                        "deliver_check_at": deliver_iso,
                        "deliver_check_at_ms": deliver_ms,
                        "cancelled_before_delivery": True,
                        "disclaimer": BYPASS_DISCLAIMER,
                    }
                    try:
                        with self.store._write_tx() as conn:
                            fresh = self.store._resolve_in_conn(conn, chat_id, deliver_ms)
                            cancel_details["current_stamp"] = fresh["stamp"]
                            _insert_basis_row(
                                conn,
                                chat_id=chat_id,
                                project_id=fresh["project_id"],
                                epoch=fresh["epoch"],
                                ledger_rev=fresh["ledger_rev"],
                                stamp=stamp or "",
                                action_name=action_name,
                                decision="denied",
                                reason_code="RELOAD_PRE_DELIVERY",
                                effective_rules=fresh["rules"],
                                checked_at=deliver_iso,
                            )
                    except (MuseLatchError, sqlite3.Error) as exc:
                        cancel_details["cancel_log_error"] = str(exc)
                    raise MuseLatchError(
                        "RELOAD",
                        "动作投递前检测到临时规则时间边界已跨越，已取消本次动作执行。",
                        details=cancel_details,
                    )

        result = DEMO_ACTIONS[action_name](payload or {}, verified)
        return {
            "verification": verified,
            "execution": result,
            "disclaimer": BYPASS_DISCLAIMER,
        }
