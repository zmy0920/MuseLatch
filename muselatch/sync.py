"""Module 5: Whitelisted read-only space snapshot export, monotonic ordering & anti-downgrade guard.

Does NOT assume the remote space can directly read local workspace files.
Generates strictly whitelisted, desensitized read-only JSON snapshots compatible
with Nero UI, backed by a single consistent SQLite transaction and a persisted
monotonic export_seq counter.

0.2.2 Updates:
- Samples real-time clock AFTER acquiring BEGIN IMMEDIATE so lock-wait delays
  never stamp stale timestamps onto exported snapshots.
- Computes a stable `content_digest` over display content (excluding volatile
  export_seq / snapshot_at / generated_at / resolved_at) alongside full-envelope
  `snapshot_digest`, allowing unchanged ledger syncs to deduplicate pushes cleanly.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .errors import MuseLatchError
from .normalize import canonical_json
from .store import RuleStore
from .timeutil import DEFAULT_TZ_NAME, dt_to_iso, now_dt

SYNC_PROTOCOL_VERSION = "muselatch-sync/0.3.0"
READ_ONLY_NOTICE = "只读展示快照，仅用于空间展示，不可作为执行授权依据。"


def _sanitize_display_rule(r: dict[str, Any], now_ms: int) -> dict[str, Any]:
    """Strict display whitelist for approved ledger rules (never includes source_ref)."""
    is_future = r["effective_at_ms"] is not None and r["effective_at_ms"] > now_ms
    is_expired = r["expires_at_ms"] is not None and r["expires_at_ms"] <= now_ms
    return {
        "id": r["id"],
        "name": r["name"],
        "scope": r["scope"],
        "rule_key": r["rule_key"],
        "key": r["rule_key"],
        "raw_text": r["raw_text"],
        "text": r["raw_text"],
        "is_temp": bool(r["is_temp"]),
        "locked": bool(r["locked"]),
        "source_type": r["source_type"],
        "version": r["version"],
        "status": r["status"],
        "effective_at": r["effective_at"],
        "effective_at_ms": r["effective_at_ms"],
        "expires_at": r["expires_at"],
        "expires_at_ms": r["expires_at_ms"],
        "until": r["expires_at_ms"],
        "enabled": (r["status"] == "active" and not is_future and not is_expired),
        "pending_activation": is_future,
        "ui_control": ("toggle" if isinstance(r.get("params"), dict) and r["params"].get("ui_control") == "toggle" else None),
        "updated_at": r["updated_at"],
    }


def _sanitize_pending_proposal(p: dict[str, Any]) -> dict[str, Any]:
    """Strict display whitelist for unverified proposals: NEVER exposes raw_text, params, or source_ref."""
    return {
        "id": p["id"],
        "target_scope": p["target_scope"],
        "rule_key": p["rule_key"],
        "is_temp": bool(p["is_temp"]),
        "locked": bool(p["locked"]),
        "source_type": p["source_type"],
        "status": p["status"],
        "conflict_flags": list(p["conflict_flags"]),
        "created_at": p["created_at"],
        "redacted": True,
    }


def _sanitize_history_event(e: dict[str, Any]) -> dict[str, Any]:
    """Strict display whitelist for change_log entries: strips private source_ref, raw commands, and unverified text."""
    after = e.get("after") or {}
    before = e.get("before") or {}
    safe_after: dict[str, Any] = {}
    for k in ("id", "name", "scope", "rule_key", "version", "status", "is_temp", "locked", "project_id", "epoch"):
        if k in after:
            safe_after[k] = after[k]
    if "rule_key" in after:
        safe_after["key"] = after["rule_key"]

    safe_before: dict[str, Any] | None = None
    if before:
        safe_before = {}
        for k in ("id", "name", "scope", "rule_key", "version", "status", "is_temp", "locked", "project_id", "epoch"):
            if k in before:
                safe_before[k] = before[k]
        if "rule_key" in before:
            safe_before["key"] = before["rule_key"]

    return {
        "rev": e["rev"],
        "at": e["created_at_ms"],
        "channel": "chat" if e["source_type"] == "chat_proposal" else "space",
        "boundChat": e["bound_chat_id"],
        "type": e["op_type"],
        "source_type": e["source_type"],
        "before": safe_before,
        "after": safe_after,
        "warnings": list(e.get("warnings") or []),
    }


def _build_nero_compat_state(
    *,
    ledger_rev: int,
    export_seq: int,
    now_iso: str,
    now_ms: int,
    projects: list[dict[str, Any]],
    chats: list[dict[str, Any]],
    rules: list[dict[str, Any]],
    history: list[dict[str, Any]],
) -> dict[str, Any]:
    """Maps whitelisted MuseLatch 0.2.2 records to SpaceKit 0.1 / Nero UI read-only schema."""
    return {
        "schema": 1,
        "rev": ledger_rev,
        "export_seq": export_seq,
        "snapshot_at": now_iso,
        "snapshot_at_ms": now_ms,
        "read_only": True,
        "read_only_notice": READ_ONLY_NOTICE,
        "projects": [{"id": p["id"], "name": p["name"]} for p in projects],
        "chats": [
            {
                "id": c["id"],
                "name": c["name"],
                "project": c["project_id"],
                "epoch": c["epoch"],
            }
            for c in chats
        ],
        "rules": [
            {
                "id": r["id"],
                "scope": r["scope"],
                "key": r["rule_key"],
                "text": r["raw_text"],
                "effective_at": r["effective_at_ms"],
                "until": r["expires_at_ms"],
                "locked": bool(r["locked"]),
                "enabled": (
                    r["status"] == "active"
                    and (r["effective_at_ms"] is None or r["effective_at_ms"] <= now_ms)
                    and (r["expires_at_ms"] is None or r["expires_at_ms"] > now_ms)
                ),
                "pending_activation": bool(
                    r["effective_at_ms"] is not None and r["effective_at_ms"] > now_ms
                ),
                "status": r["status"],
                "ui_control": ("toggle" if isinstance(r.get("params"), dict) and r["params"].get("ui_control") == "toggle" else None),
                "version": r["version"],
            }
            for r in rules
        ],
        "history": [_sanitize_history_event(e) for e in sorted(history, key=lambda x: x["rev"])],
    }


def _compute_snapshot_digest(core_body: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(core_body).encode("utf-8")).hexdigest()


def _extract_content_body(snapshot_or_core: dict[str, Any]) -> dict[str, Any]:
    """Extracts deterministic display content excluding volatile export_seq and timestamps."""
    eff_clean: dict[str, Any] = {}
    for cid, entry in (snapshot_or_core.get("effective_by_chat") or {}).items():
        eff_clean[cid] = {k: v for k, v in entry.items() if k != "resolved_at"}

    nero_raw = snapshot_or_core.get("nero_state") or {}
    nero_clean = {
        k: v
        for k, v in nero_raw.items()
        if k not in ("export_seq", "snapshot_at", "snapshot_at_ms")
    }

    return {
        "protocol_version": snapshot_or_core["protocol_version"],
        "read_only": snapshot_or_core["read_only"],
        "read_only_notice": snapshot_or_core["read_only_notice"],
        "schema_version": snapshot_or_core["schema_version"],
        "ledger_rev": snapshot_or_core["ledger_rev"],
        "projects": snapshot_or_core["projects"],
        "chats": snapshot_or_core["chats"],
        "rules": snapshot_or_core["rules"],
        "effective_by_chat": eff_clean,
        "pending_proposals": snapshot_or_core["pending_proposals"],
        "history_status": snapshot_or_core["history_status"],
        "conflicts": snapshot_or_core["conflicts"],
        "sources_summary": snapshot_or_core["sources_summary"],
        "nero_state": nero_clean,
    }


def _compute_content_digest(snapshot_or_core: dict[str, Any]) -> str:
    return hashlib.sha256(
        canonical_json(_extract_content_body(snapshot_or_core)).encode("utf-8")
    ).hexdigest()


def _extract_core_body(snapshot: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "protocol_version",
        "read_only",
        "read_only_notice",
        "schema_version",
        "ledger_rev",
        "export_seq",
        "snapshot_at",
        "snapshot_at_ms",
        "projects",
        "chats",
        "rules",
        "effective_by_chat",
        "pending_proposals",
        "history_status",
        "conflicts",
        "sources_summary",
        "nero_state",
    )
    return {k: snapshot[k] for k in keys}


def export_snapshot(
    store: RuleStore,
    *,
    prev_snapshot: dict[str, Any] | None = None,
    now: str | int | datetime | None = None,
) -> dict[str, Any]:
    """Exports a whitelisted read-only JSON snapshot in ONE consistent SQLite transaction.

    - Samples `now` AFTER acquiring BEGIN IMMEDIATE so lock waits do not stamp stale times.
    - Computes both `snapshot_digest` (full envelope) and `content_digest` (display content only).
    - When `prev_snapshot` has identical `content_digest` and `ledger_rev` and is not
      marked `possibly_stale`, avoids bumping `export_seq` and returns `changed=False`.
    """
    prev_rev: int | None = None
    prev_seq: int | None = None
    prev_content_digest: str | None = None
    prev_possibly_stale = False
    if prev_snapshot is not None:
        prev_rev = int(prev_snapshot.get("ledger_rev", -1))
        prev_seq = int(prev_snapshot.get("export_seq", -1))
        prev_possibly_stale = bool((prev_snapshot.get("sync_meta") or {}).get("possibly_stale"))
        if prev_snapshot.get("content_digest"):
            prev_content_digest = str(prev_snapshot["content_digest"])
        else:
            try:
                prev_content_digest = _compute_content_digest(prev_snapshot)
            except KeyError:
                prev_content_digest = None

    with store._write_tx() as conn:
        # Sample timestamp AFTER acquiring BEGIN IMMEDIATE write lock.
        now_iso, now_ms = store._now(now)

        ledger_rev = store._get_rev(conn)
        schema_ver = int(
            conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        )
        seq_row = conn.execute("SELECT value FROM meta WHERE key='export_seq'").fetchone()
        current_seq = int(seq_row[0]) if seq_row else 0

        if prev_snapshot is not None and prev_rev is not None and prev_seq is not None:
            if ledger_rev < prev_rev or (ledger_rev == prev_rev and current_seq < prev_seq):
                raise MuseLatchError(
                    "OLD_SNAPSHOT_REJECTED",
                    f"当前导出版本 (rev={ledger_rev}, seq={current_seq}) 低于已有快照 (rev={prev_rev}, seq={prev_seq})。",
                    details={
                        "incoming_rev": ledger_rev,
                        "incoming_seq": current_seq,
                        "existing_rev": prev_rev,
                        "existing_seq": prev_seq,
                    },
                )

        projects = [
            {"id": r["id"], "name": r["name"], "status": r["status"]}
            for r in conn.execute("SELECT id, name, status FROM projects ORDER BY id").fetchall()
        ]
        chats = [
            {"id": r["id"], "name": r["name"], "project_id": r["project_id"], "epoch": r["epoch"]}
            for r in conn.execute("SELECT id, name, project_id, epoch FROM chats ORDER BY id").fetchall()
        ]
        raw_rules = [
            store._row_to_rule(r)
            for r in conn.execute("SELECT * FROM rules ORDER BY id").fetchall()
        ]
        raw_proposals = [
            store._row_to_proposal(r)
            for r in conn.execute(
                "SELECT * FROM proposals WHERE status IN ('pending', 'needs_verification') ORDER BY created_at DESC"
            ).fetchall()
        ]
        raw_history = [
            store._row_to_change(r)
            for r in conn.execute("SELECT * FROM change_log ORDER BY rev DESC LIMIT 200").fetchall()
        ]

        # Compute effective_by_chat inside the EXACT same transaction & post-lock timestamp.
        effective_by_chat: dict[str, Any] = {}
        conflicts: list[dict[str, Any]] = []
        for c in chats:
            eff = store._resolve_in_conn(conn, c["id"], now_ms)
            effective_by_chat[c["id"]] = {
                "chat_id": eff["chat_id"],
                "project_id": eff["project_id"],
                "epoch": eff["epoch"],
                "ledger_rev": eff["ledger_rev"],
                "resolved_at": now_iso,
                "next_expiry_ms": eff["next_expiry_ms"],
                "next_transition_ms": eff.get("next_transition_ms"),
                "stamp": eff["stamp"],
                "rules": [_sanitize_display_rule(r, now_ms) for r in eff["rules"]],
                "shadowed": eff["shadowed"],
            }
            for sh in eff["shadowed"]:
                conflicts.append(
                    {
                        "type": sh["reason"],
                        "chat_id": c["id"],
                        "shadowed_rule_id": sh["id"],
                        "winning_rule_id": sh["by"],
                    }
                )

        display_rules = [_sanitize_display_rule(r, now_ms) for r in raw_rules]
        display_proposals = [_sanitize_pending_proposal(p) for p in raw_proposals]
        for p in display_proposals:
            if p["conflict_flags"]:
                conflicts.append(
                    {
                        "type": "proposal_needs_verification",
                        "proposal_id": p["id"],
                        "target_scope": p["target_scope"],
                        "flags": p["conflict_flags"],
                    }
                )

        sources_summary: dict[str, int] = {}
        for r in raw_rules:
            st = r["source_type"]
            sources_summary[st] = sources_summary.get(st, 0) + 1

        # Build content preview first to decide whether display content changed.
        tentative_core = {
            "protocol_version": SYNC_PROTOCOL_VERSION,
            "read_only": True,
            "read_only_notice": READ_ONLY_NOTICE,
            "schema_version": schema_ver,
            "ledger_rev": ledger_rev,
            "export_seq": current_seq,
            "snapshot_at": now_iso,
            "snapshot_at_ms": now_ms,
            "projects": projects,
            "chats": chats,
            "rules": display_rules,
            "effective_by_chat": effective_by_chat,
            "pending_proposals": display_proposals,
            "history_status": {
                "total_revisions": ledger_rev,
                "included_count": len(raw_history),
                "latest_rev": raw_history[0]["rev"] if raw_history else 0,
                "latest_at": raw_history[0]["created_at"] if raw_history else None,
            },
            "conflicts": conflicts,
            "sources_summary": sources_summary,
            "nero_state": _build_nero_compat_state(
                ledger_rev=ledger_rev,
                export_seq=current_seq,
                now_iso=now_iso,
                now_ms=now_ms,
                projects=projects,
                chats=chats,
                rules=raw_rules,
                history=raw_history,
            ),
        }
        content_digest = _compute_content_digest(tentative_core)

        unchanged_skip = (
            prev_snapshot is not None
            and prev_rev == ledger_rev
            and prev_content_digest is not None
            and content_digest == prev_content_digest
            and not prev_possibly_stale
        )

        if unchanged_skip:
            export_seq = prev_seq if (prev_seq is not None and prev_seq >= current_seq) else current_seq
        else:
            export_seq = max(current_seq, prev_seq or 0) + 1
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('export_seq', ?)",
                (str(export_seq),),
            )

    if unchanged_skip and prev_snapshot is not None:
        # Preserve prev_snapshot's exact envelope timestamps & digest so unchanged
        # CLI/cache re-applies never collide with SNAPSHOT_CONFLICT on same (rev, seq).
        eff_reused = {}
        prev_eff_map = prev_snapshot.get("effective_by_chat") or {}
        for cid, entry in tentative_core["effective_by_chat"].items():
            prev_res_at = (prev_eff_map.get(cid) or {}).get("resolved_at") or prev_snapshot.get("snapshot_at", now_iso)
            eff_reused[cid] = {**entry, "resolved_at": prev_res_at}
        kept_at = prev_snapshot.get("snapshot_at", now_iso)
        kept_ms = prev_snapshot.get("snapshot_at_ms", now_ms)
        core_body = {
            **tentative_core,
            "export_seq": export_seq,
            "snapshot_at": kept_at,
            "snapshot_at_ms": kept_ms,
            "effective_by_chat": eff_reused,
            "nero_state": {
                **tentative_core["nero_state"],
                "export_seq": export_seq,
                "snapshot_at": kept_at,
                "snapshot_at_ms": kept_ms,
            },
        }
        now_iso = kept_at
        now_ms = kept_ms
    else:
        core_body = {
            **tentative_core,
            "export_seq": export_seq,
            "nero_state": {
                **tentative_core["nero_state"],
                "export_seq": export_seq,
            },
        }
    digest = _compute_snapshot_digest(core_body)

    incremental: dict[str, Any] = {"mode": "full", "content_changed": True, "changed": True}
    if prev_snapshot is not None and prev_rev is not None and prev_seq is not None:
        if unchanged_skip:
            incremental = {
                "mode": "unchanged",
                "prev_rev": prev_rev,
                "prev_seq": prev_seq,
                "delta_revs": 0,
                "content_changed": False,
                "changed": False,
                "reason": "content_digest_unchanged",
            }
        else:
            content_changed = (content_digest != prev_content_digest) or (ledger_rev != prev_rev)
            mode = "recovery" if (prev_possibly_stale and not content_changed) else "incremental"
            incremental = {
                "mode": mode,
                "prev_rev": prev_rev,
                "prev_seq": prev_seq,
                "delta_revs": ledger_rev - prev_rev,
                "content_changed": content_changed,
                "changed": True,
                "reason": "recovery_from_stale" if mode == "recovery" else "content_changed",
            }

    return {
        **core_body,
        "generated_at": now_iso,
        "generated_at_ms": now_ms,
        "snapshot_digest": digest,
        "content_digest": content_digest,
        "incremental": incremental,
    }


def verify_snapshot_integrity(incoming: Any) -> tuple[int, int, str]:
    """Validates snapshot structure and recomputes snapshot_digest (and content_digest if present)."""
    if not isinstance(incoming, dict):
        raise MuseLatchError("SNAPSHOT_TAMPERED", "传入快照不是合法 JSON 对象。")
    required = (
        "protocol_version",
        "read_only",
        "read_only_notice",
        "schema_version",
        "ledger_rev",
        "export_seq",
        "snapshot_at",
        "snapshot_at_ms",
        "projects",
        "chats",
        "rules",
        "effective_by_chat",
        "pending_proposals",
        "history_status",
        "conflicts",
        "sources_summary",
        "nero_state",
        "snapshot_digest",
    )
    missing = [k for k in required if k not in incoming]
    if missing:
        raise MuseLatchError(
            "SNAPSHOT_TAMPERED",
            f"传入快照缺少必需字段：{', '.join(missing)}",
            details={"missing_fields": missing},
        )
    expected_digest = _compute_snapshot_digest(_extract_core_body(incoming))
    if incoming["snapshot_digest"] != expected_digest:
        raise MuseLatchError(
            "SNAPSHOT_TAMPERED",
            "快照内容摘要校验失败（可能被篡改或截断），已拒绝接收。",
            details={"expected_digest": expected_digest, "provided_digest": incoming["snapshot_digest"]},
        )
    return int(incoming["ledger_rev"]), int(incoming["export_seq"]), str(incoming["snapshot_digest"])


def apply_snapshot_to_space_cache(
    cache_path: str | Path,
    incoming: dict[str, Any],
    *,
    simulate_failure: bool = False,
    tz_name: str = DEFAULT_TZ_NAME,
) -> dict[str, Any]:
    """Safely updates a read-only space cache file with digest verification, monotonic ordering & failure retention."""
    target = Path(cache_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    now_iso = dt_to_iso(now_dt(tz_name), tz_name)

    existing: dict[str, Any] | None = None
    if target.is_file():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None

    def _mark_failed(reason: str) -> None:
        if existing is not None:
            preserved = {
                **existing,
                "sync_meta": {
                    **(existing.get("sync_meta") or {}),
                    "possibly_stale": True,
                    "last_attempt_at": now_iso,
                    "last_error": reason,
                },
            }
            target.write_text(
                json.dumps(preserved, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    if simulate_failure:
        _mark_failed("模拟同步写入失败")
        raise MuseLatchError(
            "SYNC_FAILED",
            "同步目标写入失败，已保留上次完整快照并标明可能过期。",
            details={
                "preserved_rev": existing.get("ledger_rev") if existing else None,
                "preserved_seq": existing.get("export_seq") if existing else None,
            },
        )

    try:
        in_rev, in_seq, in_digest = verify_snapshot_integrity(incoming)
    except MuseLatchError as exc:
        _mark_failed(exc.message)
        raise

    if existing is not None:
        ex_rev = int(existing.get("ledger_rev", -1))
        ex_seq = int(existing.get("export_seq", -1))
        ex_digest = existing.get("snapshot_digest")

        if in_rev < ex_rev or (in_rev == ex_rev and in_seq < ex_seq):
            raise MuseLatchError(
                "OLD_SNAPSHOT_REJECTED",
                f"拒绝用旧快照 (rev={in_rev}, seq={in_seq}) 覆盖当前空间快照 (rev={ex_rev}, seq={ex_seq})。",
                details={
                    "incoming_rev": in_rev,
                    "incoming_seq": in_seq,
                    "existing_rev": ex_rev,
                    "existing_seq": ex_seq,
                },
            )
        if in_rev == ex_rev and in_seq == ex_seq:
            if in_digest != ex_digest:
                raise MuseLatchError(
                    "SNAPSHOT_CONFLICT",
                    f"同版本快照 (rev={in_rev}, seq={in_seq}) 内容摘要不一致，拒绝覆盖。",
                    details={"incoming_digest": in_digest, "existing_digest": ex_digest},
                )
            if (existing.get("sync_meta") or {}).get("possibly_stale"):
                refreshed = {
                    **existing,
                    "sync_meta": {
                        "synced_at": now_iso,
                        "possibly_stale": False,
                        "last_error": None,
                    },
                }
                tmp = target.with_suffix(target.suffix + ".tmp")
                tmp.write_text(json.dumps(refreshed, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(target)
            return {
                "status": "noop_idempotent",
                "ledger_rev": in_rev,
                "export_seq": in_seq,
                "possibly_stale": False,
                "cache_path": str(target),
            }

    stored = {
        **incoming,
        "sync_meta": {
            "synced_at": now_iso,
            "possibly_stale": False,
            "last_error": None,
        },
    }
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
    return {
        "status": "updated",
        "ledger_rev": in_rev,
        "export_seq": in_seq,
        "possibly_stale": False,
        "cache_path": str(target),
    }
