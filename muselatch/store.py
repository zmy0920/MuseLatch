"""Core SQLite single-source-of-truth store for MuseLatch 0.2.

Implements:
- Module 1: 8 core entities in one SQLite database (projects, chats, rules,
  rule_versions, proposals, execution_basis, change_log, audit_sources).
- Module 2: Full rule lifecycle (create/update/pause/restore/archive/rollback),
  deterministic precedence, explicit timezone handling, dedupe & conflict detection.
- Module 7: WAL + BEGIN IMMEDIATE transactions, optimistic rev concurrency guard,
  request_id idempotency, post-commit readback verification, online backup/restore.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from .auth import compute_operation_hash, verify_approval_receipt_structure, RECEIPT_FORMAT
from .errors import MuseLatchError
from .normalize import (
    canonical_json,
    chat_scope,
    normalize_key,
    normalize_text_for_dedupe,
    validate_id,
    validate_params,
    validate_verbatim_text,
)
from .schema import SCHEMA_VERSION, run_migrations
from .timeutil import DEFAULT_TZ_NAME, dt_to_iso, dt_to_ms, now_dt, parse_explicit_time

_CONSTRAINT_HINTS_RE = re.compile(r"(?:\d+|只|最多|至少|不要|禁止|必须|改为|不超过|不少于)")


def _compute_diff(before_text: str | None, after_text: str | None) -> list[str]:
    if before_text is None and after_text is None:
        return []
    a = [] if before_text is None else before_text.splitlines()
    b = [] if after_text is None else after_text.splitlines()
    return list(difflib.unified_diff(a, b, fromfile="before", tofile="after", lineterm=""))


def _hash_preview(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:16]


class RuleStore:
    """Transactional single-ledger SQLite store."""

    def __init__(
        self,
        db_path: str | Path,
        tz_name: str = DEFAULT_TZ_NAME,
        clock: Callable[[], datetime | int] | None = None,
        simulated_auth_label: str | None = None,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self.db_path = Path(db_path)
        self.tz_name = tz_name
        self._clock = clock
        self._simulated_auth_label: str | None = simulated_auth_label
        self.busy_timeout_ms = max(0, int(busy_timeout_ms))

    def enable_simulated_auth_for_tests(self, drill_label: str) -> None:
        """Explicitly enables simulated write authorization for isolated drill/test DBs only."""
        if not drill_label or not drill_label.strip():
            raise MuseLatchError("AUTH_REQUIRED", "模拟测试授权必须提供非空的演练标识。")
        self._simulated_auth_label = drill_label.strip()

    def disable_simulated_auth(self) -> None:
        self._simulated_auth_label = None

    def _get_db_purpose(self, conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT value FROM meta WHERE key = 'db_purpose'").fetchone()
        if row is None:
            return "standard"
        val = str(row[0]).strip().lower()
        return "drill" if val == "drill" else "standard"

    def _get_approver_meta(self, conn: sqlite3.Connection) -> tuple[str | None, str | None]:
        krow = conn.execute("SELECT value FROM meta WHERE key = 'trusted_approver_key_id'").fetchone()
        prow = conn.execute("SELECT value FROM meta WHERE key = 'trusted_approver_pubkey'").fetchone()
        kid = str(krow[0]).strip() if (krow and krow[0]) else None
        pub = str(prow[0]).strip() if (prow and prow[0]) else None
        return (kid or None), (pub or None)

    def bind_approver_pubkey(self, *, key_id: str, pubkey: str) -> dict[str, Any]:
        """First-time-only graphical/API binding of external Ed25519 approver public key.

        Once pinned, refuses silent overwrite (AUTH_REQUIRED) to prevent key substitution.
        """
        kid = (key_id or "").strip()
        pub = (pubkey or "").strip()
        if not kid or not pub:
            raise MuseLatchError("BAD_TEXT", "必须提供非空的外部签发公钥 ID（key_id）与 Ed25519 公钥（pubkey）。")
        # Validate base64url 32-byte public key format
        import base64
        try:
            raw = base64.urlsafe_b64decode(pub.encode("ascii"))
            if len(raw) != 32:
                raise ValueError("len != 32")
        except Exception as exc:
            raise MuseLatchError("BAD_TEXT", f"Ed25519 公钥格式无效（必须为 32 字节 Base64URL）：{exc}") from exc
        with self._write_tx() as conn:
            ex_kid, ex_pub = self._get_approver_meta(conn)
            if ex_kid and ex_pub:
                if ex_kid == kid and ex_pub == pub:
                    return {
                        "configured": True,
                        "key_id": ex_kid,
                        "pubkey": ex_pub,
                        "already_bound": True,
                    }
                raise MuseLatchError(
                    "AUTH_REQUIRED",
                    f"当前规则库已锁定绑定外部公钥（key_id={ex_kid}），禁止覆盖替换。",
                    details={"existing_key_id": ex_kid},
                )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('trusted_approver_key_id', ?)",
                (kid,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('trusted_approver_pubkey', ?)",
                (pub,),
            )
        # Independent readback check
        info = self.get_approver_info()
        if not info["configured"] or info["key_id"] != kid or info["pubkey"] != pub:
            raise MuseLatchError("DB_UNAVAILABLE", "外部公钥写入后回读校验不一致。")
        return {**info, "already_bound": False, "readback_verified": True}

    def get_approver_info(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            kid, pub = self._get_approver_meta(conn)
            purpose = self._get_db_purpose(conn)
        return {
            "configured": bool(kid and pub),
            "key_id": kid,
            "pubkey": pub,
            "db_purpose": purpose,
            "auth_mode": "ed25519_external_receipt" if (kid and pub) else "formal_locked_no_pubkey",
        }

    def build_approval_challenge(
        self,
        *,
        operation: str,
        target_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Builds a canonical approval challenge for an external trusted entry point to sign."""
        with self._read_conn() as conn:
            cur_rev = self._get_rev(conn)
            kid, pub = self._get_approver_meta(conn)
            purpose = self._get_db_purpose(conn)
        return {
            "format": RECEIPT_FORMAT,
            "operation": str(operation),
            "target_payload": target_payload,
            "target_hash": compute_operation_hash(operation, target_payload),
            "base_rev": cur_rev,
            "key_id": kid,
            "approver_configured": bool(kid and pub),
            "db_purpose": purpose,
        }

    def _verify_and_consume_receipt(
        self,
        conn: sqlite3.Connection,
        *,
        operation: str,
        target_payload: dict[str, Any],
        base_rev: int,
        approval_receipt: dict[str, Any],
        now_iso: str,
        now_ms: int,
    ) -> dict[str, Any]:
        kid, pub = self._get_approver_meta(conn)
        if not kid or not pub:
            raise MuseLatchError(
                "AUTH_REQUIRED",
                f"当前规则库尚未登记外部可信签发公钥（操作：{operation}），拒绝正式写入。请在初始化时通过 --approver-key-id 与 --approver-pubkey 绑定可信入口公钥。",
                details={"operation": operation, "mode": "no_trusted_approver_pubkey"},
            )
        verified = verify_approval_receipt_structure(
            approval_receipt,
            expected_key_id=kid,
            trusted_public_key_b64=pub,
            expected_operation=operation,
            expected_target_payload=target_payload,
            expected_base_rev=base_rev,
            now_ms=now_ms,
        )
        dup = conn.execute(
            "SELECT receipt_id FROM consumed_receipts WHERE receipt_id = ?",
            (verified["receipt_id"],),
        ).fetchone()
        if dup is not None:
            raise MuseLatchError(
                "AUTH_REQUIRED",
                f"外部批准凭证 {verified['receipt_id']} 已被使用，禁止重放。",
                details={"receipt_id": verified["receipt_id"], "operation": operation},
            )
        conn.execute(
            """
            INSERT INTO consumed_receipts (receipt_id, key_id, operation, target_hash, approver_channel, consumed_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                verified["receipt_id"],
                verified["key_id"],
                verified["operation"],
                verified["target_hash"],
                verified["approver_channel"],
                now_iso,
            ),
        )
        return verified

    def _require_write_auth(
        self,
        op_name: str,
        *,
        source_type: str | None = None,
        proposal_id: str | None = None,
        approval_receipt: dict[str, Any] | None = None,
    ) -> str:
        if approval_receipt is not None:
            return "external_receipt"
        if not self._simulated_auth_label:
            raise MuseLatchError(
                "AUTH_REQUIRED",
                f"正式写入已关闭（操作：{op_name}）：必须提供外部可信入口签发的 Ed25519 批准凭证；普通确认参数、自报身份或代理转述均不得直接写入正式库。",
                details={"operation": op_name, "mode": "formal_locked"},
            )
        # Persisted DB purpose check: simulated auth is ONLY allowed on explicitly marked drill DBs.
        with self._read_conn() as conn:
            purpose = self._get_db_purpose(conn)
        if purpose != "drill":
            raise MuseLatchError(
                "DB_PURPOSE_MISMATCH",
                f"模拟写入授权仅允许用于显式初始化为演练库（db_purpose=drill）的隔离库；当前库用途为 {purpose!r}，已拒绝操作 {op_name}。",
                details={
                    "operation": op_name,
                    "db_purpose": purpose,
                    "db_path": str(self.db_path),
                },
            )
        if op_name == "apply_put" and proposal_id is None:
            if source_type not in {"user_direct", "system_seed", "restore"}:
                raise MuseLatchError(
                    "AUTH_REQUIRED",
                    f"来源类别 {source_type!r} 不允许直接 apply，必须先通过 propose 存为待核提议并经核准。",
                    details={"operation": op_name, "source_type": source_type},
                )
        return "simulated_drill"

    def _now(self, override: str | int | datetime | None = None) -> tuple[str, int]:
        if override is not None:
            if isinstance(override, datetime):
                return dt_to_iso(override, self.tz_name), dt_to_ms(override)
            iso, ms = parse_explicit_time(override, self.tz_name)
            assert iso is not None and ms is not None
            return iso, ms
        if self._clock is not None:
            val = self._clock()
            if isinstance(val, datetime):
                return dt_to_iso(val, self.tz_name), dt_to_ms(val)
            iso, ms = parse_explicit_time(val, self.tz_name)
            assert iso is not None and ms is not None
            return iso, ms
        dt = now_dt(self.tz_name)
        return dt_to_iso(dt, self.tz_name), dt_to_ms(dt)

    def _connect(self, require_exists: bool = True) -> sqlite3.Connection:
        if require_exists and not self.db_path.is_file():
            raise MuseLatchError(
                "DB_UNAVAILABLE",
                f"规则库文件不存在：{self.db_path}",
                "请先执行 init 初始化规则库，或检查 --db 路径是否正确。",
            )
        try:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=max(0.05, self.busy_timeout_ms / 1000.0),
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            if require_exists:
                chk = conn.execute("PRAGMA quick_check(1)").fetchone()
                if not chk or chk[0] != "ok":
                    conn.close()
                    raise MuseLatchError("DB_UNAVAILABLE", "SQLite 完整性校验失败。")
                tbl = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
                if tbl is None:
                    conn.close()
                    raise MuseLatchError("DB_UNAVAILABLE", "数据库缺少核心元数据表。")
            return conn
        except MuseLatchError:
            raise
        except sqlite3.Error as exc:
            raise MuseLatchError(
                "DB_UNAVAILABLE",
                f"无法打开或读取规则库：{exc}",
            ) from exc

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect(require_exists=True)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect(require_exists=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            if isinstance(exc, MuseLatchError):
                raise
            if isinstance(exc, sqlite3.OperationalError) and (
                "locked" in str(exc).lower() or "busy" in str(exc).lower()
            ):
                raise MuseLatchError(
                    "STALE",
                    "并发写入锁超时，请刷新修订号后重试。",
                    details={"reason": "lock_timeout", "sqlite_error": str(exc)},
                ) from exc
            if isinstance(exc, sqlite3.Error):
                raise MuseLatchError("DB_UNAVAILABLE", f"数据库写入异常：{exc}") from exc
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Init & Status
    # ------------------------------------------------------------------
    def init(
        self,
        *,
        db_purpose: str = "standard",
        approver_key_id: str | None = None,
        approver_pubkey: str | None = None,
    ) -> dict[str, Any]:
        if db_purpose not in ("standard", "drill"):
            raise MuseLatchError(
                "DB_PURPOSE_MISMATCH",
                f"无效的数据库用途标记：{db_purpose!r}（仅支持 'standard' 或 'drill'）。",
            )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect(require_exists=False)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            existed = (
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
                is not None
            )
            ver = run_migrations(conn, self.tz_name)
            current_purpose = self._get_db_purpose(conn)
            if existed:
                if db_purpose == "drill" and current_purpose != "drill":
                    raise MuseLatchError(
                        "DB_PURPOSE_MISMATCH",
                        "已存在的普通/正式库禁止直接切换为演练库（drill）；请使用独立文件路径新建演练库。",
                        details={
                            "db_path": str(self.db_path),
                            "existing_purpose": current_purpose,
                            "requested_purpose": db_purpose,
                        },
                    )
            else:
                if db_purpose == "drill":
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES ('db_purpose', 'drill')"
                    )
                    conn.execute("COMMIT")
                    current_purpose = "drill"
            if approver_key_id or approver_pubkey:
                if not (approver_key_id and approver_pubkey):
                    raise MuseLatchError("BAD_TEXT", "必须同时提供 approver_key_id 与 approver_pubkey。")
                ex_kid, ex_pub = self._get_approver_meta(conn)
                if ex_kid and ex_pub and (ex_kid != approver_key_id.strip() or ex_pub != approver_pubkey.strip()):
                    raise MuseLatchError(
                        "AUTH_REQUIRED",
                        "当前数据库已绑定外部可信签发公钥，禁止通过 init 覆盖替换。",
                    )
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('trusted_approver_key_id', ?)",
                    (approver_key_id.strip(),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('trusted_approver_pubkey', ?)",
                    (approver_pubkey.strip(),),
                )
                conn.execute("COMMIT")
            kid, pub = self._get_approver_meta(conn)
            rev = self._get_rev(conn)
            return {
                "db_path": str(self.db_path),
                "schema_version": ver,
                "ledger_rev": rev,
                "default_tz": self.tz_name,
                "db_purpose": current_purpose,
                "approver_configured": bool(kid and pub),
                "approver_key_id": kid,
            }
        except MuseLatchError:
            raise
        except sqlite3.Error as exc:
            raise MuseLatchError("DB_UNAVAILABLE", f"初始化数据库失败：{exc}") from exc
        finally:
            conn.close()

    def _get_rev(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value FROM meta WHERE key = 'ledger_rev'").fetchone()
        if not row:
            raise MuseLatchError("DB_UNAVAILABLE", "账本元数据缺少 ledger_rev。")
        return int(row[0])

    def _set_rev(self, conn: sqlite3.Connection, rev: int) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('ledger_rev', ?)",
            (str(rev),),
        )

    def status(self, now: str | int | datetime | None = None) -> dict[str, Any]:
        now_iso, now_ms = self._now(now)
        with self._read_conn() as conn:
            rev = self._get_rev(conn)
            meta_rows = {
                r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta").fetchall()
            }
            projects_cnt = conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
            chats_cnt = conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            rules = [self._row_to_rule(r) for r in conn.execute("SELECT * FROM rules").fetchall()]
            chats = [dict(r) for r in conn.execute("SELECT * FROM chats").fetchall()]
            active_rules = [r for r in rules if self._is_rule_active(r, chats, now_ms)]
            temp_active = [r for r in active_rules if r["is_temp"]]
            pending_cnt = conn.execute(
                "SELECT COUNT(*) FROM proposals WHERE status IN ('pending', 'needs_verification')"
            ).fetchone()[0]
            history_cnt = conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
            return {
                "db_path": str(self.db_path),
                "schema_version": int(meta_rows.get("schema_version", SCHEMA_VERSION)),
                "ledger_rev": rev,
                "db_purpose": self._get_db_purpose(conn),
                "approver_configured": bool(meta_rows.get("trusted_approver_key_id") and meta_rows.get("trusted_approver_pubkey")),
                "approver_key_id": meta_rows.get("trusted_approver_key_id"),
                "default_tz": meta_rows.get("default_tz", self.tz_name),
                "checked_at": now_iso,
                "counts": {
                    "projects": projects_cnt,
                    "chats": chats_cnt,
                    "rules_total": len(rules),
                    "rules_active": len(active_rules),
                    "rules_temp_active": len(temp_active),
                    "proposals_open": pending_cnt,
                    "history": history_cnt,
                },
                "last_sync": {
                    "rev": int(meta_rows["last_sync_rev"]) if "last_sync_rev" in meta_rows else None,
                    "at": meta_rows.get("last_sync_at"),
                    "status": meta_rows.get("last_sync_status", "never"),
                    "error": meta_rows.get("last_sync_error"),
                },
            }

    # ------------------------------------------------------------------
    # Row helpers & internal checks
    # ------------------------------------------------------------------
    def _row_to_rule(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["params"] = json.loads(d.pop("params_json") or "{}")
        d["is_temp"] = bool(d["is_temp"])
        d["locked"] = bool(d["locked"])
        return d

    def _row_to_proposal(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["params"] = json.loads(d.pop("params_json") or "{}")
        d["is_temp"] = bool(d["is_temp"])
        d["locked"] = bool(d["locked"])
        d["conflict_flags"] = json.loads(d.pop("conflict_flags_json") or "[]")
        d["warnings"] = json.loads(d.pop("warnings_json") or "[]")
        return d

    def _row_to_change(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["command"] = json.loads(d.pop("command_json"))
        d["before"] = json.loads(d.pop("before_json")) if d["before_json"] else None
        d["after"] = json.loads(d.pop("after_json"))
        d["warnings"] = json.loads(d.pop("warnings_json") or "[]")
        return d

    def _valid_scope(self, conn: sqlite3.Connection, scope: str) -> None:
        if scope == "global":
            return
        if scope.startswith("p:"):
            pid = scope[2:]
            row = conn.execute("SELECT id FROM projects WHERE id = ?", (pid,)).fetchone()
            if row is not None:
                return
            raise MuseLatchError("BAD_SCOPE", f"项目作用域 {scope} 不存在。")
        if scope.startswith("c:"):
            parts = scope.split(":")
            if len(parts) == 3 and parts[2].isdigit():
                cid, ep = parts[1], int(parts[2])
                row = conn.execute("SELECT id, epoch FROM chats WHERE id = ?", (cid,)).fetchone()
                if row is not None:
                    if row["epoch"] == ep:
                        return
                    raise MuseLatchError(
                        "STALE_SCOPE",
                        f"对话 {cid} 当前 epoch 为 {row['epoch']}，旧范围 {scope} 已失效。",
                    )
        raise MuseLatchError("BAD_SCOPE", f"无效的作用范围：{scope}")

    def _is_rule_active(
        self,
        rule: dict[str, Any],
        chats: list[dict[str, Any]],
        now_ms: int,
    ) -> bool:
        if rule["status"] != "active":
            return False
        if rule["effective_at_ms"] is not None and now_ms < rule["effective_at_ms"]:
            return False
        if rule["expires_at_ms"] is not None and now_ms >= rule["expires_at_ms"]:
            return False
        if rule["scope"].startswith("c:"):
            if not any(chat_scope(c["id"], c["epoch"]) == rule["scope"] for c in chats):
                return False
        return True

    def _affected_chats(self, conn: sqlite3.Connection, scope: str) -> list[dict[str, Any]]:
        if scope == "global":
            rows = conn.execute("SELECT id, name, project_id, epoch FROM chats ORDER BY id").fetchall()
            return [dict(r) for r in rows]
        if scope.startswith("p:"):
            pid = scope[2:]
            rows = conn.execute(
                "SELECT id, name, project_id, epoch FROM chats WHERE project_id = ? ORDER BY id",
                (pid,),
            ).fetchall()
            return [dict(r) for r in rows]
        if scope.startswith("c:"):
            parts = scope.split(":")
            if len(parts) == 3 and parts[2].isdigit():
                rows = conn.execute(
                    "SELECT id, name, project_id, epoch FROM chats WHERE id = ? AND epoch = ?",
                    (parts[1], int(parts[2])),
                ).fetchall()
                return [dict(r) for r in rows]
        return []

    def _check_idempotency(
        self,
        conn: sqlite3.Connection,
        request_id: str,
        command: dict[str, Any],
        original_text: str,
    ) -> dict[str, Any] | None:
        validate_id(request_id, "request_id")
        row = conn.execute(
            "SELECT * FROM change_log WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        existing = self._row_to_change(row)
        if (
            canonical_json(existing["command"]) == canonical_json(command)
            and existing["original_text"] == original_text
        ):
            after = existing["after"]
            return {
                "rev": existing["rev"],
                "id": after.get("id"),
                "replay": True,
                "after": after,
                "warnings": existing["warnings"],
            }
        raise MuseLatchError(
            "REQUEST_REUSED",
            f"request_id「{request_id}」已被不同内容使用。",
            details={"request_id": request_id, "existing_rev": existing["rev"]},
        )

    def _verify_readback(
        self,
        rev: int,
        request_id: str,
        expected_after: dict[str, Any],
    ) -> None:
        """Mandatory post-commit readback verification in a fresh read connection."""
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM change_log WHERE rev = ?", (rev,)).fetchone()
            if row is None:
                raise MuseLatchError("READBACK_UNKNOWN", f"提交后未读回修订 #{rev}。")
            rec = self._row_to_change(row)
            if rec["request_id"] != request_id or canonical_json(rec["after"]) != canonical_json(
                expected_after
            ):
                raise MuseLatchError(
                    "READBACK_UNKNOWN",
                    f"修订 #{rev} 回读内容与预期不一致。",
                )

    def _record_change(
        self,
        conn: sqlite3.Connection,
        *,
        rev: int,
        request_id: str,
        op_type: str,
        actor_channel: str,
        source_type: str,
        source_ref: str,
        bound_chat_id: str | None,
        original_text: str,
        command: dict[str, Any],
        before: dict[str, Any] | None,
        after: dict[str, Any],
        warnings: list[dict[str, Any]],
        now_iso: str,
        now_ms: int,
    ) -> None:
        self._set_rev(conn, rev)
        conn.execute(
            """
            INSERT INTO change_log (
                rev, request_id, op_type, actor_channel, source_type, source_ref,
                bound_chat_id, original_text, command_json, before_json, after_json,
                warnings_json, created_at, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rev,
                request_id,
                op_type,
                actor_channel,
                source_type,
                source_ref,
                bound_chat_id,
                original_text,
                canonical_json(command),
                canonical_json(before) if before is not None else None,
                canonical_json(after),
                canonical_json(warnings),
                now_iso,
                now_ms,
            ),
        )

    def _record_rule_version(
        self,
        conn: sqlite3.Connection,
        rule: dict[str, Any],
        ledger_rev: int,
        change_type: str,
        now_iso: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO rule_versions (rule_id, version, ledger_rev, change_type, snapshot_json, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                rule["id"],
                rule["version"],
                ledger_rev,
                change_type,
                canonical_json(rule),
                now_iso,
            ),
        )

    # ------------------------------------------------------------------
    # Projects & Chats (Bind / Move)
    # ------------------------------------------------------------------
    def create_project(
        self,
        *,
        project_id: str,
        name: str,
        base_rev: int,
        request_id: str,
        description: str = "",
        source_type: str = "user_direct",
        source_ref: str = "",
        confirm: bool = True,
        approval_receipt: dict[str, Any] | None = None,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        auth_mode = self._require_write_auth("create_project", source_type=source_type, approval_receipt=approval_receipt)
        if not confirm:
            raise MuseLatchError("NEED_CONFIRMATION")
        validate_id(project_id, "project_id")
        validate_verbatim_text(name, max_len=64, field="name")
        name_clean = name.strip()
        name_norm = normalize_key(name_clean)
        now_iso, now_ms = self._now(now)
        cmd = {
            "type": "project",
            "base_rev": base_rev,
            "project_id": project_id,
            "name": name_clean,
            "description": description,
        }
        with self._write_tx() as conn:
            replay = self._check_idempotency(conn, request_id, cmd, name_clean)
            if replay is not None:
                return replay
            cur_rev = self._get_rev(conn)
            if cur_rev != base_rev:
                raise MuseLatchError(
                    "STALE", details={"expected_rev": base_rev, "actual_rev": cur_rev}
                )
            if auth_mode == "external_receipt":
                assert approval_receipt is not None
                self._verify_and_consume_receipt(
                    conn,
                    operation="create_project",
                    target_payload={"project_id": project_id, "name": name_clean, "description": description},
                    base_rev=cur_rev,
                    approval_receipt=approval_receipt,
                    now_iso=now_iso,
                    now_ms=now_ms,
                )
            dup = conn.execute(
                "SELECT id FROM projects WHERE id = ? OR name_norm = ?",
                (project_id, name_norm),
            ).fetchone()
            if dup is not None:
                raise MuseLatchError("EXISTS", f"项目 ID 或名称已存在：{project_id} / {name_clean}")
            after = {
                "id": project_id,
                "name": name_clean,
                "description": description,
                "status": "active",
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            conn.execute(
                """
                INSERT INTO projects (id, name, name_norm, description, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'active', ?, ?)
                """,
                (project_id, name_clean, name_norm, description, now_iso, now_iso),
            )
            new_rev = cur_rev + 1
            self._record_change(
                conn,
                rev=new_rev,
                request_id=request_id,
                op_type="project",
                actor_channel="cli",
                source_type=source_type,
                source_ref=source_ref,
                bound_chat_id=None,
                original_text=name_clean,
                command=cmd,
                before=None,
                after=after,
                warnings=[],
                now_iso=now_iso,
                now_ms=now_ms,
            )
        self._verify_readback(new_rev, request_id, after)
        return {"rev": new_rev, "id": project_id, "replay": False, "after": after, "warnings": []}

    def list_projects(self) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT id, name, description, status, created_at, updated_at FROM projects ORDER BY id"
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                chats = conn.execute(
                    "SELECT id, name, epoch FROM chats WHERE project_id = ? ORDER BY id",
                    (d["id"],),
                ).fetchall()
                d["chats"] = [dict(c) for c in chats]
                out.append(d)
            return out

    def list_chats(self) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT id, name, project_id, epoch, created_at, updated_at FROM chats ORDER BY id"
            ).fetchall()
            return [dict(r) for r in rows]

    def bind_chat(
        self,
        *,
        chat_id: str,
        name: str | None = None,
        project_id: str | None = None,
        unassign: bool = False,
        base_rev: int,
        request_id: str,
        source_type: str = "user_direct",
        source_ref: str = "",
        confirm: bool = True,
        preview_only: bool = False,
        approval_receipt: dict[str, Any] | None = None,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        """Registers a new chat and/or binds/moves an existing chat to a project.

        Moving a chat increments its epoch so previous chat-local rules stop applying
        and will NEVER resurrect even if moved back to the original project.
        """
        validate_id(chat_id, "chat_id")
        auth_mode = "preview"
        if not preview_only:
            auth_mode = self._require_write_auth("bind_chat", source_type=source_type, approval_receipt=approval_receipt)
        if not preview_only and not confirm:
            raise MuseLatchError("NEED_CONFIRMATION")
        if project_id is not None and unassign:
            raise MuseLatchError("BAD_SCOPE", "不能同时指定 --project-id 和 --unassign。")
        target_project = None if unassign else project_id
        now_iso, now_ms = self._now(now)

        def _plan(conn: sqlite3.Connection) -> tuple[str, dict[str, Any] | None, dict[str, Any], list[dict[str, Any]]]:
            cur_rev = self._get_rev(conn)
            if cur_rev != base_rev:
                raise MuseLatchError(
                    "STALE", details={"expected_rev": base_rev, "actual_rev": cur_rev}
                )
            if not preview_only and auth_mode == "external_receipt":
                assert approval_receipt is not None
                self._verify_and_consume_receipt(
                    conn,
                    operation="bind_chat",
                    target_payload={
                        "chat_id": chat_id,
                        "name": name,
                        "project_id": target_project,
                        "unassign": bool(unassign),
                    },
                    base_rev=cur_rev,
                    approval_receipt=approval_receipt,
                    now_iso=now_iso,
                    now_ms=now_ms,
                )
            if target_project is not None:
                p = conn.execute("SELECT id FROM projects WHERE id = ?", (target_project,)).fetchone()
                if p is None:
                    raise MuseLatchError("NOT_FOUND", f"目标项目不存在：{target_project}")
            existing = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
            if existing is None:
                if not name:
                    raise MuseLatchError("BAD_TEXT", "首次登记对话时必须提供 --name。")
                validate_verbatim_text(name, max_len=64, field="name")
                cname = name.strip()
                cnorm = normalize_key(cname)
                dup = conn.execute("SELECT id FROM chats WHERE name_norm = ?", (cnorm,)).fetchone()
                if dup is not None:
                    raise MuseLatchError("EXISTS", f"对话名称已存在：{cname}")
                after = {
                    "id": chat_id,
                    "name": cname,
                    "project_id": target_project,
                    "epoch": 1,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
                return "chat_register", None, after, []
            before = {
                "id": existing["id"],
                "name": existing["name"],
                "project_id": existing["project_id"],
                "epoch": existing["epoch"],
                "created_at": existing["created_at"],
                "updated_at": existing["updated_at"],
            }
            if before["project_id"] == target_project:
                raise MuseLatchError("NO_CHANGE", "对话已归属于该目标项目。")
            old_eff = self._resolve_in_conn(conn, chat_id, now_ms)
            after = {
                **before,
                "project_id": target_project,
                "epoch": before["epoch"] + 1,
                "updated_at": now_iso,
            }
            new_eff = self._resolve_in_conn(
                conn,
                chat_id,
                now_ms,
                override_chat={"id": chat_id, "project_id": target_project, "epoch": after["epoch"]},
            )
            old_ids = {r["id"] for r in old_eff["rules"]}
            new_ids = {r["id"] for r in new_eff["rules"]}
            dropped = [r for r in old_eff["rules"] if r["id"] not in new_ids]
            added = [r for r in new_eff["rules"] if r["id"] not in old_ids]
            kept = [r for r in new_eff["rules"] if r["id"] in old_ids]
            warnings = [
                {
                    "code": "MOVE",
                    "message": "调整项目归属将推进 epoch，旧对话专属规则将退出生效且调回后不会自动复活。",
                    "dropped": [{"id": r["id"], "key": r["rule_key"], "scope": r["scope"]} for r in dropped],
                    "added": [{"id": r["id"], "key": r["rule_key"], "scope": r["scope"]} for r in added],
                    "kept": [{"id": r["id"], "key": r["rule_key"], "scope": r["scope"]} for r in kept],
                }
            ]
            return "move", before, after, warnings

        if preview_only:
            with self._read_conn() as conn:
                op, before, after, warnings = _plan(conn)
                return {
                    "op_type": op,
                    "base_rev": base_rev,
                    "before": before,
                    "after": after,
                    "warnings": warnings,
                }

        cmd = {
            "type": "bind",
            "base_rev": base_rev,
            "chat_id": chat_id,
            "name": name.strip() if name else None,
            "project_id": target_project,
        }
        orig = f"bind:{chat_id}->{target_project}"
        with self._write_tx() as conn:
            replay = self._check_idempotency(conn, request_id, cmd, orig)
            if replay is not None:
                return replay
            op, before, after, warnings = _plan(conn)
            if op == "chat_register":
                conn.execute(
                    """
                    INSERT INTO chats (id, name, name_norm, project_id, epoch, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        after["id"],
                        after["name"],
                        normalize_key(after["name"]),
                        after["project_id"],
                        now_iso,
                        now_iso,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE chats SET project_id = ?, epoch = ?, updated_at = ? WHERE id = ?",
                    (after["project_id"], after["epoch"], now_iso, chat_id),
                )
            new_rev = base_rev + 1
            self._record_change(
                conn,
                rev=new_rev,
                request_id=request_id,
                op_type=op,
                actor_channel="cli",
                source_type=source_type,
                source_ref=source_ref,
                bound_chat_id=chat_id,
                original_text=orig,
                command=cmd,
                before=before,
                after=after,
                warnings=warnings,
                now_iso=now_iso,
                now_ms=now_ms,
            )
        self._verify_readback(new_rev, request_id, after)
        return {"rev": new_rev, "id": chat_id, "replay": False, "after": after, "warnings": warnings}

    # ------------------------------------------------------------------
    # Rule Conflict & Candidate Planning
    # ------------------------------------------------------------------
    def _detect_warnings_and_conflicts(
        self,
        conn: sqlite3.Connection,
        *,
        scope: str,
        rule_key: str,
        raw_text: str,
        is_temp: bool,
        locked: bool,
        rule_id: str | None,
        now_ms: int,
        strict_dedupe: bool = True,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Checks global locks, duplicate texts, cross-scope overlaps, and potential semantic conflicts."""
        rules = [self._row_to_rule(r) for r in conn.execute("SELECT * FROM rules").fetchall()]
        chats = [dict(r) for r in conn.execute("SELECT * FROM chats").fetchall()]
        warnings: list[dict[str, Any]] = []
        conflict_flags: list[dict[str, Any]] = []

        # 1. Global lock check: locked permanent global rule blocks lower scopes and temp rules
        global_lock = next(
            (
                r
                for r in rules
                if r["scope"] == "global"
                and not r["is_temp"]
                and r["rule_key"] == rule_key
                and r["locked"]
                and self._is_rule_active(r, chats, now_ms)
            ),
            None,
        )
        if global_lock is not None:
            if not (scope == "global" and not is_temp and global_lock["id"] == rule_id):
                if strict_dedupe:
                    raise MuseLatchError(
                        "LOCKED",
                        f"规则键「{rule_key}」已被全局规则 {global_lock['id']} 锁定。",
                        details={"locked_by": global_lock["id"]},
                    )
                conflict_flags.append(
                    {
                        "code": "LOCKED",
                        "rule_id": global_lock["id"],
                        "message": f"与锁定全局规则 {global_lock['id']} 冲突，无法覆盖。",
                    }
                )

        # 2. Exact & normalized duplicate text in same scope under different key
        norm_new = normalize_text_for_dedupe(raw_text)
        for r in rules:
            if r["id"] == rule_id or r["scope"] != scope or not self._is_rule_active(r, chats, now_ms):
                continue
            if r["rule_key"] != rule_key and normalize_text_for_dedupe(r["raw_text"]) == norm_new:
                if strict_dedupe:
                    raise MuseLatchError(
                        "DUPLICATE_TEXT",
                        f"同范围下已有内容相同的规则「{r['rule_key']}」（{r['id']}）。",
                        details={"duplicate_rule_id": r["id"], "duplicate_key": r["rule_key"]},
                    )
                conflict_flags.append(
                    {
                        "code": "DUPLICATE_TEXT",
                        "rule_id": r["id"],
                        "message": f"与同范围规则 {r['id']}（{r['rule_key']}）原文重复。",
                    }
                )

        # 3. Scope overlap with same rule_key
        for r in rules:
            if r["id"] == rule_id or r["rule_key"] != rule_key or not self._is_rule_active(r, chats, now_ms):
                continue
            overlaps = (
                r["scope"] == scope
                or r["scope"] == "global"
                or scope == "global"
                or any(
                    r["scope"] in self._chat_scopes(c) and scope in self._chat_scopes(c)
                    for c in chats
                )
            )
            if overlaps:
                warnings.append(
                    {
                        "code": "OVERLAP",
                        "rule_id": r["id"],
                        "scope": r["scope"],
                        "is_temp": r["is_temp"],
                        "locked": r["locked"],
                        "message": f"与「{r['scope']}」的同名规则 {r['id']} 存在作用范围重叠。",
                    }
                )

        # 4. Potential semantic conflict heuristic (cannot be reliably auto-resolved -> flag only)
        if _CONSTRAINT_HINTS_RE.search(raw_text):
            new_tokens = set(re.findall(r"[\u4e00-\u9fff]{2,}|[a-zA-Z]{3,}", raw_text.lower()))
            for r in rules:
                if r["id"] == rule_id or r["scope"] != scope or r["rule_key"] == rule_key:
                    continue
                if not self._is_rule_active(r, chats, now_ms):
                    continue
                if not _CONSTRAINT_HINTS_RE.search(r["raw_text"]):
                    continue
                old_tokens = set(re.findall(r"[\u4e00-\u9fff]{2,}|[a-zA-Z]{3,}", r["raw_text"].lower()))
                shared = new_tokens & old_tokens
                if shared:
                    conflict_flags.append(
                        {
                            "code": "POTENTIAL_SEMANTIC_CONFLICT",
                            "rule_id": r["id"],
                            "rule_key": r["rule_key"],
                            "shared_terms": sorted(shared)[:5],
                            "message": (
                                f"与同范围规则「{r['rule_key']}」（{r['id']}）可能存在语义/数值冲突，"
                                "程序不自动改写或猜测意图，请人工核实。"
                            ),
                        }
                    )

        return warnings, conflict_flags

    def _plan_put(
        self,
        conn: sqlite3.Connection,
        *,
        scope: str,
        rule_key: str,
        name: str | None,
        raw_text: str,
        params: Any,
        is_temp: bool,
        locked: bool,
        effective_at: str | int | None,
        expires_at: str | int | None,
        source_type: str,
        source_ref: str,
        rule_id: str | None,
        replace_existing: bool,
        base_rev: int,
        now_iso: str,
        now_ms: int,
    ) -> tuple[dict[str, Any] | None, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        cur_rev = self._get_rev(conn)
        if cur_rev != base_rev:
            raise MuseLatchError("STALE", details={"expected_rev": base_rev, "actual_rev": cur_rev})

        self._valid_scope(conn, scope)
        norm_key = normalize_key(rule_key)
        display_name = validate_verbatim_text(name or rule_key, max_len=64, field="name").strip()
        verbatim = validate_verbatim_text(raw_text, max_len=6000, field="raw_text")
        params_dict = validate_params(params)

        eff_iso, eff_ms = parse_explicit_time(effective_at, self.tz_name)
        exp_iso, exp_ms = parse_explicit_time(expires_at, self.tz_name)

        if is_temp:
            if exp_ms is None or exp_ms <= now_ms:
                raise MuseLatchError("BAD_EXPIRY")
            if eff_ms is not None and exp_ms <= eff_ms:
                raise MuseLatchError("BAD_EXPIRY", "失效时间必须晚于生效时间。")
        else:
            if exp_ms is not None:
                is_temp = True
                if exp_ms <= now_ms:
                    raise MuseLatchError("BAD_EXPIRY")

        if locked and scope != "global":
            raise MuseLatchError("GLOBAL_ONLY")
        if locked and is_temp:
            raise MuseLatchError("LOCK_PERMANENT_ONLY")

        before: dict[str, Any] | None = None
        if rule_id is not None:
            row = conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()
            if row is None:
                raise MuseLatchError("NOT_FOUND", f"规则不存在：{rule_id}")
            before = self._row_to_rule(row)
            if (
                before["scope"] != scope
                or before["rule_key"] != norm_key
                or before["is_temp"] != is_temp
            ):
                raise MuseLatchError("IDENTITY_CHANGED")

        slot_row = conn.execute(
            "SELECT * FROM rules WHERE scope = ? AND rule_key = ? AND is_temp = ?",
            (scope, norm_key, 1 if is_temp else 0),
        ).fetchone()
        if slot_row is not None:
            slot_rule = self._row_to_rule(slot_row)
            if before is None:
                if replace_existing:
                    before = slot_rule
                    rule_id = slot_rule["id"]
                else:
                    raise MuseLatchError(
                        "EDIT_EXISTING",
                        f"位置 ({scope}, {norm_key}, {'临时' if is_temp else '长期'}) 已存在规则 {slot_rule['id']}。",
                        details={"existing_rule_id": slot_rule["id"]},
                    )
            elif slot_rule["id"] != before["id"]:
                raise MuseLatchError("EDIT_EXISTING", details={"existing_rule_id": slot_rule["id"]})

        warnings, conflict_flags = self._detect_warnings_and_conflicts(
            conn,
            scope=scope,
            rule_key=norm_key,
            raw_text=verbatim,
            is_temp=is_temp,
            locked=locked,
            rule_id=before["id"] if before else None,
            now_ms=now_ms,
            strict_dedupe=True,
        )

        next_id = before["id"] if before else f"r_{cur_rev + 1:06d}"
        next_ver = (before["version"] + 1) if before else 1
        after = {
            "id": next_id,
            "name": display_name,
            "scope": scope,
            "rule_key": norm_key,
            "raw_text": verbatim,
            "params": params_dict,
            "is_temp": is_temp,
            "locked": locked,
            "source_type": source_type,
            "source_ref": source_ref,
            "version": next_ver,
            "status": "active",
            "effective_at": eff_iso,
            "effective_at_ms": eff_ms,
            "expires_at": exp_iso,
            "expires_at_ms": exp_ms,
            "created_at": before["created_at"] if before else now_iso,
            "updated_at": now_iso,
        }
        if before is not None:
            cmp_before = {k: v for k, v in before.items() if k not in ("version", "updated_at")}
            cmp_after = {k: v for k, v in after.items() if k not in ("version", "updated_at")}
            if canonical_json(cmp_before) == canonical_json(cmp_after):
                raise MuseLatchError("NO_CHANGE")
        return before, after, warnings, conflict_flags

    # ------------------------------------------------------------------
    # Proposals (Unverified staging; NEVER active until applied)
    # ------------------------------------------------------------------
    def _verify_proposal_readback(self, proposal_id: str, expected_status: str, expected_text: str | None = None) -> dict[str, Any]:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            if row is None:
                raise MuseLatchError("READBACK_UNKNOWN", f"提议 {proposal_id} 写入后未读回。")
            rec = self._row_to_proposal(row)
            if rec["status"] != expected_status:
                raise MuseLatchError("READBACK_UNKNOWN", f"提议 {proposal_id} 回读状态不匹配。")
            if expected_text is not None and rec["raw_text"] != expected_text:
                raise MuseLatchError("READBACK_UNKNOWN", f"提议 {proposal_id} 回读原文不一致。")
            return rec

    def propose(
        self,
        *,
        scope: str,
        rule_key: str,
        raw_text: str,
        name: str | None = None,
        params: Any = None,
        is_temp: bool = False,
        locked: bool = False,
        effective_at: str | int | None = None,
        expires_at: str | int | None = None,
        source_type: str = "chat_proposal",
        source_ref: str = "",
        bound_chat_id: str | None = None,
        needs_verification: bool = False,
        base_rev: int | None = None,
        request_id: str | None = None,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        """Stores a pending/needs_verification proposal without modifying active rules.

        Supports dual-entry submissions (space_proposal / chat_proposal) against the same
        rule, optional optimistic base_rev check (rejecting stale/late submissions with STALE),
        request_id idempotency, and mandatory post-commit SQLite readback verification.
        """
        now_iso, now_ms = self._now(now)
        norm_key = normalize_key(rule_key)
        display_name = validate_verbatim_text(name or rule_key, max_len=64, field="name").strip()
        verbatim = validate_verbatim_text(raw_text, max_len=6000, field="raw_text")
        params_dict = validate_params(params)
        eff_iso, eff_ms = parse_explicit_time(effective_at, self.tz_name)
        exp_iso, exp_ms = parse_explicit_time(expires_at, self.tz_name)
        if request_id is not None:
            validate_id(request_id, "request_id")
        if exp_ms is not None:
            is_temp = True
        if is_temp and (exp_ms is None or exp_ms <= now_ms):
            raise MuseLatchError("BAD_EXPIRY")
        if locked and scope != "global":
            raise MuseLatchError("GLOBAL_ONLY")
        if locked and is_temp:
            raise MuseLatchError("LOCK_PERMANENT_ONLY")

        with self._write_tx() as conn:
            self._valid_scope(conn, scope)
            cur_rev = self._get_rev(conn)

            # Idempotency check if request_id is supplied
            if request_id is not None:
                prev_row = conn.execute(
                    "SELECT * FROM proposals WHERE request_id = ?", (request_id,)
                ).fetchone()
                if prev_row is not None:
                    existing = self._row_to_proposal(prev_row)
                    if (
                        existing["target_scope"] == scope
                        and existing["rule_key"] == norm_key
                        and existing["raw_text"] == verbatim
                        and existing["is_temp"] == is_temp
                        and existing["expires_at_ms"] == exp_ms
                    ):
                        return {
                            **existing,
                            "replay": True,
                            "readback_verified": True,
                            "formal_status": "pending_external_auth",
                        }
                    raise MuseLatchError(
                        "REQUEST_REUSED",
                        f"提议 request_id「{request_id}」已被不同内容使用。",
                        details={"request_id": request_id, "existing_proposal_id": existing["id"]},
                    )

            # Reject stale/late proposal submissions when caller specifies expected base_rev
            if base_rev is not None and int(base_rev) != cur_rev:
                raise MuseLatchError(
                    "STALE",
                    f"提议基于旧修订 #{base_rev}，当前账本修订为 #{cur_rev}，已拒绝迟到提交。",
                    details={"expected_rev": int(base_rev), "actual_rev": cur_rev},
                )

            slot = conn.execute(
                "SELECT id FROM rules WHERE scope = ? AND rule_key = ? AND is_temp = ?",
                (scope, norm_key, 1 if is_temp else 0),
            ).fetchone()
            target_rule_id = slot["id"] if slot else None
            warnings, conflict_flags = self._detect_warnings_and_conflicts(
                conn,
                scope=scope,
                rule_key=norm_key,
                raw_text=verbatim,
                is_temp=is_temp,
                locked=locked,
                rule_id=target_rule_id,
                now_ms=now_ms,
                strict_dedupe=False,
            )

            # Check concurrent open proposals targeting the same (scope, rule_key)
            peer_rows = conn.execute(
                """
                SELECT id, source_type FROM proposals
                WHERE target_scope = ? AND rule_key = ? AND status IN ('pending', 'needs_verification')
                """,
                (scope, norm_key),
            ).fetchall()
            if peer_rows:
                warnings.append(
                    {
                        "code": "CONCURRENT_PROPOSAL",
                        "existing_proposal_ids": [r["id"] for r in peer_rows],
                        "existing_sources": [r["source_type"] for r in peer_rows],
                        "message": "同一规则已有其他待决提议，已共同汇总至唯一待决主入口，请核对后再决定采用或撤回。",
                    }
                )

            status = (
                "needs_verification"
                if (needs_verification or len(conflict_flags) > 0)
                else "pending"
            )
            pid = f"prop_{uuid.uuid4().hex[:10]}"
            conn.execute(
                """
                INSERT INTO proposals (
                    id, target_scope, rule_id, name, rule_key, raw_text, params_json,
                    is_temp, locked, effective_at, effective_at_ms, expires_at, expires_at_ms,
                    source_type, source_ref, bound_chat_id, base_rev, request_id, status,
                    withdraw_reason, conflict_flags_json, warnings_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    scope,
                    target_rule_id,
                    display_name,
                    norm_key,
                    verbatim,
                    canonical_json(params_dict),
                    1 if is_temp else 0,
                    1 if locked else 0,
                    eff_iso,
                    eff_ms,
                    exp_iso,
                    exp_ms,
                    source_type,
                    source_ref,
                    bound_chat_id,
                    cur_rev,
                    request_id,
                    status,
                    "",
                    canonical_json(conflict_flags),
                    canonical_json(warnings),
                    now_iso,
                    now_iso,
                ),
            )
        verified = self._verify_proposal_readback(pid, status, verbatim)
        return {
            **verified,
            "replay": False,
            "readback_verified": True,
            "formal_status": "pending_external_auth",
        }

    def withdraw_proposal(
        self,
        proposal_id: str,
        *,
        reason: str = "",
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        """Withdraws a pending or needs_verification proposal without mutating active rules."""
        now_iso, _now_ms = self._now(now)
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            if row is None:
                raise MuseLatchError("NOT_FOUND", f"提议不存在：{proposal_id}")
            existing = self._row_to_proposal(row)
            if existing["status"] not in ("pending", "needs_verification"):
                raise MuseLatchError(
                    "BAD_STATUS",
                    f"提议 {proposal_id} 当前状态为 {existing['status']!r}，无法撤回。",
                    details={"proposal_id": proposal_id, "current_status": existing["status"]},
                )
            conn.execute(
                "UPDATE proposals SET status = 'withdrawn', withdraw_reason = ?, updated_at = ? WHERE id = ?",
                (str(reason or "").strip()[:240], now_iso, proposal_id),
            )
        verified = self._verify_proposal_readback(proposal_id, "withdrawn")
        return {**verified, "readback_verified": True}

    def pending_inbox(self) -> list[dict[str, Any]]:
        """Single primary inbox aggregating all open proposals across all scopes."""
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM proposals
                WHERE status IN ('pending', 'needs_verification')
                ORDER BY created_at DESC, id DESC
                """
            ).fetchall()
            items = [self._row_to_proposal(r) for r in rows]
        counts: dict[tuple[str, str], int] = {}
        for it in items:
            k = (it["target_scope"], it["rule_key"])
            counts[k] = counts.get(k, 0) + 1
        out = []
        for it in items:
            st = it["source_type"]
            channel = "space" if st == "space_proposal" else ("chat" if st == "chat_proposal" else "direct")
            out.append(
                {
                    **it,
                    "entry_channel": channel,
                    "concurrent_count": counts[(it["target_scope"], it["rule_key"])],
                    "can_withdraw": True,
                    "formal_status": "pending_external_auth",
                }
            )
        return out

    def list_proposals(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM proposals WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM proposals ORDER BY created_at DESC").fetchall()
            return [self._row_to_proposal(r) for r in rows]

    def get_proposal(self, proposal_id: str) -> dict[str, Any]:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            if row is None:
                raise MuseLatchError("NOT_FOUND", f"提议不存在：{proposal_id}")
            return self._row_to_proposal(row)

    # ------------------------------------------------------------------
    # Preview & Apply
    # ------------------------------------------------------------------
    def preview_put(
        self,
        *,
        proposal_id: str | None = None,
        scope: str | None = None,
        rule_key: str | None = None,
        name: str | None = None,
        raw_text: str | None = None,
        params: Any = None,
        is_temp: bool = False,
        locked: bool = False,
        effective_at: str | int | None = None,
        expires_at: str | int | None = None,
        source_type: str = "user_direct",
        source_ref: str = "",
        rule_id: str | None = None,
        replace_existing: bool = False,
        base_rev: int | None = None,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        now_iso, now_ms = self._now(now)
        with self._read_conn() as conn:
            if proposal_id is not None:
                prow = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
                if prow is None:
                    raise MuseLatchError("NOT_FOUND", f"提议不存在：{proposal_id}")
                prop = self._row_to_proposal(prow)
                scope = prop["target_scope"]
                rule_key = prop["rule_key"]
                name = prop["name"]
                raw_text = prop["raw_text"]
                params = prop["params"]
                is_temp = prop["is_temp"]
                locked = prop["locked"]
                effective_at = prop["effective_at"]
                expires_at = prop["expires_at"]
                source_type = prop["source_type"]
                source_ref = prop["source_ref"]
                rule_id = prop["rule_id"]
                replace_existing = True
                if base_rev is None:
                    base_rev = prop["base_rev"]
            if base_rev is None:
                base_rev = self._get_rev(conn)
            if not scope or not rule_key or raw_text is None:
                raise MuseLatchError("BAD_TEXT", "preview 必须提供 scope、rule_key 与 raw_text（或 proposal_id）。")
            before, after, warnings, conflict_flags = self._plan_put(
                conn,
                scope=scope,
                rule_key=rule_key,
                name=name,
                raw_text=raw_text,
                params=params,
                is_temp=is_temp,
                locked=locked,
                effective_at=effective_at,
                expires_at=expires_at,
                source_type=source_type,
                source_ref=source_ref,
                rule_id=rule_id,
                replace_existing=replace_existing,
                base_rev=base_rev,
                now_iso=now_iso,
                now_ms=now_ms,
            )
            affected = self._affected_chats(conn, scope)
            diff = _compute_diff(before["raw_text"] if before else None, after["raw_text"])
            chat_epoch = int(after["scope"].split(":")[2]) if after["scope"].startswith("c:") else None
            stable_payload = {
                "base_rev": base_rev,
                "proposal_id": proposal_id,
                "requested_rule_id": rule_id,
                "replace_existing": bool(replace_existing),
                "before_id": before["id"] if before else None,
                "before_ver": before["version"] if before else 0,
                "after_scope": after["scope"],
                "chat_epoch": chat_epoch,
                "after_key": after["rule_key"],
                "after_name": after["name"],
                "after_text": after["raw_text"],
                "after_params": after["params"],
                "after_is_temp": bool(after["is_temp"]),
                "after_locked": bool(after["locked"]),
                "after_effective_at": after["effective_at"],
                "after_effective_at_ms": after["effective_at_ms"],
                "after_expires_at": after["expires_at"],
                "after_expires_at_ms": after["expires_at_ms"],
                "after_source_type": after["source_type"],
                "after_source_ref": after["source_ref"],
            }
            return {
                "base_rev": base_rev,
                "before": before,
                "after": after,
                "diff": diff,
                "warnings": warnings,
                "conflict_flags": conflict_flags,
                "affected_chats": affected,
                "preview_hash": _hash_preview(stable_payload),
            }

    def apply_put(
        self,
        *,
        base_rev: int,
        request_id: str,
        confirm: bool,
        proposal_id: str | None = None,
        scope: str | None = None,
        rule_key: str | None = None,
        name: str | None = None,
        raw_text: str | None = None,
        params: Any = None,
        is_temp: bool = False,
        locked: bool = False,
        effective_at: str | int | None = None,
        expires_at: str | int | None = None,
        source_type: str = "user_direct",
        source_ref: str = "",
        rule_id: str | None = None,
        replace_existing: bool = False,
        preview_hash: str | None = None,
        ack_verification: bool = False,
        approval_receipt: dict[str, Any] | None = None,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        auth_mode = self._require_write_auth(
            "apply_put",
            source_type=source_type,
            proposal_id=proposal_id,
            approval_receipt=approval_receipt,
        )
        if not confirm:
            raise MuseLatchError("NEED_CONFIRMATION")
        if not preview_hash or not isinstance(preview_hash, str) or not preview_hash.strip():
            raise MuseLatchError("PREVIEW_REQUIRED")
        now_iso, now_ms = self._now(now)
        with self._write_tx() as conn:
            bound_chat_id = None
            prop = None
            if proposal_id is not None:
                prow = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
                if prow is None:
                    raise MuseLatchError("NOT_FOUND", f"提议不存在：{proposal_id}")
                prop = self._row_to_proposal(prow)
                if prop["status"] == "needs_verification" and not ack_verification:
                    raise MuseLatchError(
                        "UNVERIFIED_PROPOSAL",
                        details={"proposal_id": proposal_id, "conflict_flags": prop["conflict_flags"]},
                    )
                scope = prop["target_scope"]
                rule_key = prop["rule_key"]
                name = prop["name"]
                raw_text = prop["raw_text"]
                params = prop["params"]
                is_temp = prop["is_temp"]
                locked = prop["locked"]
                effective_at = prop["effective_at"]
                expires_at = prop["expires_at"]
                source_type = prop["source_type"]
                source_ref = prop["source_ref"]
                rule_id = prop["rule_id"]
                bound_chat_id = prop["bound_chat_id"]
                replace_existing = True

            if not scope or not rule_key or raw_text is None:
                raise MuseLatchError("BAD_TEXT", "apply 必须提供 scope、rule_key 与 raw_text（或 proposal_id）。")

            cmd = {
                "type": "put",
                "base_rev": base_rev,
                "proposal_id": proposal_id,
                "scope": scope,
                "rule_key": normalize_key(rule_key),
                "name": (name or rule_key).strip(),
                "raw_text": raw_text,
                "params": validate_params(params),
                "is_temp": bool(is_temp or expires_at is not None),
                "locked": bool(locked),
                "effective_at": effective_at,
                "expires_at": expires_at,
                "source_type": source_type,
                "source_ref": source_ref,
                "rule_id": rule_id,
                "replace_existing": bool(replace_existing),
            }
            replay = self._check_idempotency(conn, request_id, cmd, raw_text)
            if replay is not None:
                return replay

            before, after, warnings, conflict_flags = self._plan_put(
                conn,
                scope=scope,
                rule_key=rule_key,
                name=name,
                raw_text=raw_text,
                params=params,
                is_temp=is_temp,
                locked=locked,
                effective_at=effective_at,
                expires_at=expires_at,
                source_type=source_type,
                source_ref=source_ref,
                rule_id=rule_id,
                replace_existing=replace_existing,
                base_rev=base_rev,
                now_iso=now_iso,
                now_ms=now_ms,
            )

            if auth_mode == "external_receipt":
                assert approval_receipt is not None
                self._verify_and_consume_receipt(
                    conn,
                    operation="apply_proposal" if proposal_id else "apply_put",
                    target_payload={
                        "proposal_id": proposal_id,
                        "preview_hash": preview_hash,
                    },
                    base_rev=base_rev,
                    approval_receipt=approval_receipt,
                    now_iso=now_iso,
                    now_ms=now_ms,
                )
            chat_epoch = int(after["scope"].split(":")[2]) if after["scope"].startswith("c:") else None
            stable_payload = {
                "base_rev": base_rev,
                "proposal_id": proposal_id,
                "requested_rule_id": rule_id,
                "replace_existing": bool(replace_existing),
                "before_id": before["id"] if before else None,
                "before_ver": before["version"] if before else 0,
                "after_scope": after["scope"],
                "chat_epoch": chat_epoch,
                "after_key": after["rule_key"],
                "after_name": after["name"],
                "after_text": after["raw_text"],
                "after_params": after["params"],
                "after_is_temp": bool(after["is_temp"]),
                "after_locked": bool(after["locked"]),
                "after_effective_at": after["effective_at"],
                "after_effective_at_ms": after["effective_at_ms"],
                "after_expires_at": after["expires_at"],
                "after_expires_at_ms": after["expires_at_ms"],
                "after_source_type": after["source_type"],
                "after_source_ref": after["source_ref"],
            }
            if _hash_preview(stable_payload) != preview_hash:
                raise MuseLatchError("REVIEW_CHANGED")

            if before is None:
                conn.execute(
                    """
                    INSERT INTO rules (
                        id, name, scope, rule_key, raw_text, params_json,
                        is_temp, locked, source_type, source_ref, version, status,
                        effective_at, effective_at_ms, expires_at, expires_at_ms,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        after["id"],
                        after["name"],
                        after["scope"],
                        after["rule_key"],
                        after["raw_text"],
                        canonical_json(after["params"]),
                        1 if after["is_temp"] else 0,
                        1 if after["locked"] else 0,
                        after["source_type"],
                        after["source_ref"],
                        after["version"],
                        after["effective_at"],
                        after["effective_at_ms"],
                        after["expires_at"],
                        after["expires_at_ms"],
                        after["created_at"],
                        after["updated_at"],
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE rules SET
                        name = ?, raw_text = ?, params_json = ?, locked = ?,
                        source_type = ?, source_ref = ?, version = ?, status = 'active',
                        effective_at = ?, effective_at_ms = ?, expires_at = ?, expires_at_ms = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        after["name"],
                        after["raw_text"],
                        canonical_json(after["params"]),
                        1 if after["locked"] else 0,
                        after["source_type"],
                        after["source_ref"],
                        after["version"],
                        after["effective_at"],
                        after["effective_at_ms"],
                        after["expires_at"],
                        after["expires_at_ms"],
                        after["updated_at"],
                        after["id"],
                    ),
                )

            if prop is not None:
                conn.execute(
                    "UPDATE proposals SET status = 'applied', rule_id = ?, updated_at = ? WHERE id = ?",
                    (after["id"], now_iso, proposal_id),
                )

            new_rev = base_rev + 1
            self._record_rule_version(
                conn, after, new_rev, "update" if before else "create", now_iso
            )
            self._record_change(
                conn,
                rev=new_rev,
                request_id=request_id,
                op_type="put",
                actor_channel="proposal" if prop else "cli",
                source_type=source_type,
                source_ref=source_ref,
                bound_chat_id=bound_chat_id,
                original_text=after["raw_text"],
                command=cmd,
                before=before,
                after=after,
                warnings=warnings + conflict_flags,
                now_iso=now_iso,
                now_ms=now_ms,
            )

        self._verify_readback(new_rev, request_id, after)
        return {
            "rev": new_rev,
            "id": after["id"],
            "version": after["version"],
            "replay": False,
            "after": after,
            "warnings": warnings,
        }

    def build_batch_proposal_challenge(
        self,
        *,
        proposal_ids: list[str],
        base_rev: int | None = None,
    ) -> dict[str, Any]:
        """Builds a single canonical approval challenge covering multiple pending proposals."""
        if not isinstance(proposal_ids, list) or not proposal_ids:
            raise MuseLatchError("BAD_TEXT", "批量挑战码至少需要 1 条 proposal_id。")
        seen: set[str] = set()
        ordered_ids: list[str] = []
        for raw_pid in proposal_ids:
            pid = str(raw_pid or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            ordered_ids.append(pid)
        if not ordered_ids:
            raise MuseLatchError("BAD_TEXT", "批量挑战码至少需要 1 条有效的 proposal_id。")

        with self._read_conn() as conn:
            cur_rev = self._get_rev(conn)
            target_rev = cur_rev if base_rev is None else int(base_rev)
            if target_rev != cur_rev:
                raise MuseLatchError(
                    "STALE",
                    f"账本版本已变化：期望 rev={target_rev}，当前 rev={cur_rev}。",
                    details={"expected_base_rev": target_rev, "current_rev": cur_rev},
                )
            items: list[dict[str, Any]] = []
            for pid in ordered_ids:
                prow = conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
                if prow is None:
                    raise MuseLatchError("NOT_FOUND", f"提议不存在：{pid}")
                prop = self._row_to_proposal(prow)
                if prop["status"] not in ("pending", "pending_review", "needs_verification"):
                    raise MuseLatchError(
                        "BAD_TEXT",
                        f"提议 {pid} 当前状态为 {prop['status']}，仅支持对未决提议生成批量挑战码。",
                    )
                pv = self.preview_put(proposal_id=pid, base_rev=target_rev)
                items.append(
                    {
                        "proposal_id": pid,
                        "preview_hash": pv["preview_hash"],
                        "scope": prop["target_scope"],
                        "rule_key": prop["rule_key"],
                        "raw_text": prop["raw_text"],
                    }
                )
        return self.build_approval_challenge(
            operation="apply_proposals_batch",
            target_payload={"items": items},
        )

    def apply_proposals_batch(
        self,
        *,
        base_rev: int,
        request_id: str,
        confirm: bool,
        items: list[dict[str, Any]],
        ack_verification: bool = False,
        approval_receipt: dict[str, Any] | None = None,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically applies multiple proposals under one approval receipt, advancing base_rev once."""
        auth_mode = self._require_write_auth(
            "apply_proposals_batch",
            approval_receipt=approval_receipt,
        )
        if not confirm:
            raise MuseLatchError("NEED_CONFIRMATION")
        if not isinstance(items, list) or not items:
            raise MuseLatchError("BAD_TEXT", "批量签批至少需要 1 条提议。")

        seen: set[str] = set()
        norm_items: list[dict[str, Any]] = []
        for it in items:
            pid = str((it or {}).get("proposal_id") or "").strip()
            pv_hash = str((it or {}).get("preview_hash") or "").strip()
            if not pid:
                raise MuseLatchError("BAD_TEXT", "批量签批项缺少 proposal_id。")
            if pid in seen:
                raise MuseLatchError("BAD_TEXT", f"批量签批包含重复的 proposal_id：{pid}")
            if not pv_hash:
                raise MuseLatchError("PREVIEW_REQUIRED", f"提议 {pid} 缺少 preview_hash。")
            seen.add(pid)
            norm_items.append({"proposal_id": pid, "preview_hash": pv_hash})

        now_iso, now_ms = self._now(now)
        with self._write_tx() as conn:
            cmd = {
                "type": "batch_put",
                "base_rev": int(base_rev),
                "items": norm_items,
            }
            replay = self._check_idempotency(conn, request_id, cmd, "\n".join(x["proposal_id"] for x in norm_items))
            if replay is not None:
                return replay

            cur_rev = self._get_rev(conn)
            if int(base_rev) != cur_rev:
                raise MuseLatchError(
                    "STALE",
                    f"批量签批基准版本已过期：凭证绑定 rev={base_rev}，当前 rev={cur_rev}。",
                    details={"expected_base_rev": int(base_rev), "current_rev": cur_rev},
                )

            planned: list[dict[str, Any]] = []
            canonical_target_items: list[dict[str, Any]] = []
            seen_rule_targets: set[tuple[str, str]] = set()
            for entry in norm_items:
                pid = entry["proposal_id"]
                pv_hash = entry["preview_hash"]
                prow = conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
                if prow is None:
                    raise MuseLatchError("NOT_FOUND", f"提议不存在：{pid}")
                prop = self._row_to_proposal(prow)
                if prop["status"] == "needs_verification" and not ack_verification:
                    raise MuseLatchError(
                        "UNVERIFIED_PROPOSAL",
                        details={"proposal_id": pid, "conflict_flags": prop["conflict_flags"]},
                    )
                if prop["status"] not in ("pending", "pending_review", "needs_verification"):
                    raise MuseLatchError(
                        "BAD_TEXT",
                        f"提议 {pid} 当前状态为 {prop['status']}，不可重复应用。",
                    )
                target_pair = (prop["target_scope"], normalize_key(prop["rule_key"]))
                if target_pair in seen_rule_targets:
                    raise MuseLatchError(
                        "BAD_TEXT",
                        f"批量签批包含同一作用域与规则键的冲突提议：{target_pair[0]} / {target_pair[1]}。",
                    )
                seen_rule_targets.add(target_pair)

                before, after, warnings, conflict_flags = self._plan_put(
                    conn,
                    scope=prop["target_scope"],
                    rule_key=prop["rule_key"],
                    name=prop["name"],
                    raw_text=prop["raw_text"],
                    params=prop["params"],
                    is_temp=prop["is_temp"],
                    locked=prop["locked"],
                    effective_at=prop["effective_at"],
                    expires_at=prop["expires_at"],
                    source_type=prop["source_type"],
                    source_ref=prop["source_ref"],
                    rule_id=prop["rule_id"],
                    replace_existing=True,
                    base_rev=int(base_rev),
                    now_iso=now_iso,
                    now_ms=now_ms,
                )
                chat_epoch = int(after["scope"].split(":")[2]) if after["scope"].startswith("c:") else None
                stable_payload = {
                    "base_rev": int(base_rev),
                    "proposal_id": pid,
                    "requested_rule_id": prop["rule_id"],
                    "replace_existing": True,
                    "before_id": before["id"] if before else None,
                    "before_ver": before["version"] if before else 0,
                    "after_scope": after["scope"],
                    "chat_epoch": chat_epoch,
                    "after_key": after["rule_key"],
                    "after_name": after["name"],
                    "after_text": after["raw_text"],
                    "after_params": after["params"],
                    "after_is_temp": bool(after["is_temp"]),
                    "after_locked": bool(after["locked"]),
                    "after_effective_at": after["effective_at"],
                    "after_effective_at_ms": after["effective_at_ms"],
                    "after_expires_at": after["expires_at"],
                    "after_expires_at_ms": after["expires_at_ms"],
                    "after_source_type": after["source_type"],
                    "after_source_ref": after["source_ref"],
                }
                if _hash_preview(stable_payload) != pv_hash:
                    raise MuseLatchError("REVIEW_CHANGED", f"提议 {pid} 预览内容已变更，已拒绝批量执行。")

                canonical_target_items.append(
                    {
                        "proposal_id": pid,
                        "preview_hash": pv_hash,
                        "scope": prop["target_scope"],
                        "rule_key": prop["rule_key"],
                        "raw_text": prop["raw_text"],
                    }
                )
                planned.append(
                    {
                        "proposal_id": pid,
                        "prop": prop,
                        "before": before,
                        "after": after,
                        "warnings": warnings,
                        "conflict_flags": conflict_flags,
                    }
                )

            if auth_mode == "external_receipt":
                assert approval_receipt is not None
                sel_ids = approval_receipt.get("selected_proposal_ids")
                if sel_ids is not None:
                    if not isinstance(sel_ids, list):
                        raise MuseLatchError(
                            "AUTH_REQUIRED",
                            "外部批量批准凭证的 selected_proposal_ids 格式无效（必须为数组）。",
                        )
                    actual_ids = [x["proposal_id"] for x in canonical_target_items]
                    if [str(x) for x in sel_ids] != actual_ids:
                        raise MuseLatchError(
                            "AUTH_REQUIRED",
                            "外部批量批准凭证的已勾选提议列表与当前执行列表不一致。",
                            details={"receipt_selected_ids": sel_ids, "actual_ids": actual_ids},
                        )
                self._verify_and_consume_receipt(
                    conn,
                    operation="apply_proposals_batch",
                    target_payload={"items": canonical_target_items},
                    base_rev=int(base_rev),
                    approval_receipt=approval_receipt,
                    now_iso=now_iso,
                    now_ms=now_ms,
                )

            new_rev = int(base_rev) + 1
            applied: list[dict[str, Any]] = []
            before_list: list[dict[str, Any] | None] = []
            all_warnings: list[str] = []
            existing_ids = {r[0] for r in conn.execute("SELECT id FROM rules").fetchall()}
            max_num = 0
            for eid in existing_ids:
                if isinstance(eid, str) and eid.startswith("r_") and eid[2:].isdigit():
                    max_num = max(max_num, int(eid[2:]))
            used_batch_ids: set[str] = set(existing_ids)
            for p_item in planned:
                pid = p_item["proposal_id"]
                before = p_item["before"]
                after = p_item["after"]
                warnings = p_item["warnings"]
                conflict_flags = p_item["conflict_flags"]
                if before is None:
                    while after["id"] in used_batch_ids:
                        max_num += 1
                        after["id"] = f"r_{max_num:06d}"
                    used_batch_ids.add(after["id"])
                    conn.execute(
                        """
                        INSERT INTO rules (
                            id, name, scope, rule_key, raw_text, params_json,
                            is_temp, locked, source_type, source_ref, version, status,
                            effective_at, effective_at_ms, expires_at, expires_at_ms,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            after["id"],
                            after["name"],
                            after["scope"],
                            after["rule_key"],
                            after["raw_text"],
                            canonical_json(after["params"]),
                            1 if after["is_temp"] else 0,
                            1 if after["locked"] else 0,
                            after["source_type"],
                            after["source_ref"],
                            after["version"],
                            after["effective_at"],
                            after["effective_at_ms"],
                            after["expires_at"],
                            after["expires_at_ms"],
                            after["created_at"],
                            after["updated_at"],
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE rules SET
                            name = ?, raw_text = ?, params_json = ?, locked = ?,
                            source_type = ?, source_ref = ?, version = ?, status = 'active',
                            effective_at = ?, effective_at_ms = ?, expires_at = ?, expires_at_ms = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            after["name"],
                            after["raw_text"],
                            canonical_json(after["params"]),
                            1 if after["locked"] else 0,
                            after["source_type"],
                            after["source_ref"],
                            after["version"],
                            after["effective_at"],
                            after["effective_at_ms"],
                            after["expires_at"],
                            after["expires_at_ms"],
                            after["updated_at"],
                            after["id"],
                        ),
                    )
                conn.execute(
                    "UPDATE proposals SET status = 'applied', rule_id = ?, updated_at = ? WHERE id = ?",
                    (after["id"], now_iso, pid),
                )
                self._record_rule_version(
                    conn, after, new_rev, "update" if before else "create", now_iso
                )
                before_list.append(before)
                applied.append(
                    {
                        "proposal_id": pid,
                        "id": after["id"],
                        "version": after["version"],
                        "scope": after["scope"],
                        "rule_key": after["rule_key"],
                        "after": after,
                    }
                )
                all_warnings.extend(warnings + conflict_flags)

            summary_after = {
                "batch": True,
                "applied_count": len(applied),
                "proposal_ids": [a["proposal_id"] for a in applied],
                "rule_ids": [a["id"] for a in applied],
                "applied": applied,
            }
            self._record_change(
                conn,
                rev=new_rev,
                request_id=request_id,
                op_type="batch_put",
                actor_channel="proposal",
                source_type="user_direct",
                source_ref="batch_approval",
                bound_chat_id=None,
                original_text="\n---\n".join(a["after"]["raw_text"] for a in applied),
                command=cmd,
                before={"items": before_list},
                after=summary_after,
                warnings=all_warnings,
                now_iso=now_iso,
                now_ms=now_ms,
            )

        # Strict post-commit SQLite readback check
        with self._read_conn() as conn:
            actual_rev = self._get_rev(conn)
            if actual_rev != new_rev:
                raise MuseLatchError("DB_ERROR", f"批量写入回读修订号不一致：期望 {new_rev}，实际 {actual_rev}。")
            for a in applied:
                rrow = conn.execute("SELECT raw_text, version FROM rules WHERE id = ?", (a["id"],)).fetchone()
                if rrow is None or rrow["raw_text"] != a["after"]["raw_text"] or int(rrow["version"]) != int(a["version"]):
                    raise MuseLatchError("DB_ERROR", f"批量写入回读规则不一致：{a['id']}。")

        return {
            "rev": new_rev,
            "base_rev": int(base_rev),
            "applied_count": len(applied),
            "proposal_ids": [a["proposal_id"] for a in applied],
            "rule_ids": [a["id"] for a in applied],
            "applied": applied,
            "replay": False,
            "warnings": all_warnings,
        }

    # ------------------------------------------------------------------
    # Pause / Archive / Restore / Rollback
    # ------------------------------------------------------------------
    def set_rule_status(
        self,
        *,
        rule_id: str,
        target_status: str,
        base_rev: int,
        request_id: str,
        confirm: bool,
        source_type: str = "user_direct",
        source_ref: str = "",
        approval_receipt: dict[str, Any] | None = None,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        auth_mode = self._require_write_auth("set_rule_status", source_type=source_type, approval_receipt=approval_receipt)
        if not confirm:
            raise MuseLatchError("NEED_CONFIRMATION")
        if target_status not in ("active", "paused", "archived"):
            raise MuseLatchError("BAD_TEXT", f"不支持的目标状态：{target_status}")
        now_iso, now_ms = self._now(now)
        cmd = {
            "type": f"status_{target_status}",
            "base_rev": base_rev,
            "rule_id": rule_id,
            "target_status": target_status,
        }
        orig = f"{target_status}:{rule_id}"
        with self._write_tx() as conn:
            replay = self._check_idempotency(conn, request_id, cmd, orig)
            if replay is not None:
                return replay
            cur_rev = self._get_rev(conn)
            if cur_rev != base_rev:
                raise MuseLatchError("STALE", details={"expected_rev": base_rev, "actual_rev": cur_rev})
            if auth_mode == "external_receipt":
                assert approval_receipt is not None
                self._verify_and_consume_receipt(
                    conn,
                    operation="set_rule_status",
                    target_payload={"rule_id": rule_id, "target_status": target_status},
                    base_rev=cur_rev,
                    approval_receipt=approval_receipt,
                    now_iso=now_iso,
                    now_ms=now_ms,
                )
            row = conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()
            if row is None:
                raise MuseLatchError("NOT_FOUND", f"规则不存在：{rule_id}")
            before = self._row_to_rule(row)
            if before["status"] == target_status:
                raise MuseLatchError("NO_CHANGE")
            self._valid_scope(conn, before["scope"])
            if target_status == "active":
                if before["is_temp"] and (before["expires_at_ms"] is None or before["expires_at_ms"] <= now_ms):
                    raise MuseLatchError("BAD_EXPIRY", "临时规则已过期，恢复前需重新指定未来失效时间。")
                self._detect_warnings_and_conflicts(
                    conn,
                    scope=before["scope"],
                    rule_key=before["rule_key"],
                    raw_text=before["raw_text"],
                    is_temp=before["is_temp"],
                    locked=before["locked"],
                    rule_id=before["id"],
                    now_ms=now_ms,
                    strict_dedupe=True,
                )
            after = {
                **before,
                "status": target_status,
                "version": before["version"] + 1,
                "updated_at": now_iso,
            }
            conn.execute(
                "UPDATE rules SET status = ?, version = ?, updated_at = ? WHERE id = ?",
                (target_status, after["version"], now_iso, rule_id),
            )
            new_rev = base_rev + 1
            self._record_rule_version(conn, after, new_rev, target_status, now_iso)
            self._record_change(
                conn,
                rev=new_rev,
                request_id=request_id,
                op_type="restore" if target_status == "active" else target_status,
                actor_channel="cli",
                source_type=source_type,
                source_ref=source_ref,
                bound_chat_id=None,
                original_text=orig,
                command=cmd,
                before=before,
                after=after,
                warnings=[],
                now_iso=now_iso,
                now_ms=now_ms,
            )
        self._verify_readback(new_rev, request_id, after)
        return {"rev": new_rev, "id": rule_id, "version": after["version"], "replay": False, "after": after}

    def rollback_rule(
        self,
        *,
        rule_id: str,
        to_version: int | None = None,
        to_rev: int | None = None,
        base_rev: int,
        request_id: str,
        confirm: bool,
        source_type: str = "restore",
        source_ref: str = "",
        approval_receipt: dict[str, Any] | None = None,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        """Rolls a rule back to a historical version/rev by appending a NEW revision."""
        auth_mode = self._require_write_auth("rollback_rule", source_type=source_type, approval_receipt=approval_receipt)
        if not confirm:
            raise MuseLatchError("NEED_CONFIRMATION")
        if to_version is None and to_rev is None:
            raise MuseLatchError("BAD_HISTORY", "必须指定 --to-version 或 --to-rev。")
        now_iso, now_ms = self._now(now)
        cmd = {
            "type": "rollback",
            "base_rev": base_rev,
            "rule_id": rule_id,
            "to_version": to_version,
            "to_rev": to_rev,
        }
        orig = f"rollback:{rule_id}:v={to_version}:rev={to_rev}"
        with self._write_tx() as conn:
            replay = self._check_idempotency(conn, request_id, cmd, orig)
            if replay is not None:
                return replay
            cur_rev = self._get_rev(conn)
            if cur_rev != base_rev:
                raise MuseLatchError("STALE", details={"expected_rev": base_rev, "actual_rev": cur_rev})
            row = conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()
            if row is None:
                raise MuseLatchError("NOT_FOUND", f"规则不存在：{rule_id}")
            before = self._row_to_rule(row)
            self._valid_scope(conn, before["scope"])
            if auth_mode == "external_receipt":
                assert approval_receipt is not None
                self._verify_and_consume_receipt(
                    conn,
                    operation="rollback_rule",
                    target_payload={"rule_id": rule_id, "to_version": to_version, "to_rev": to_rev},
                    base_rev=cur_rev,
                    approval_receipt=approval_receipt,
                    now_iso=now_iso,
                    now_ms=now_ms,
                )

            if to_version is not None:
                vrow = conn.execute(
                    "SELECT snapshot_json FROM rule_versions WHERE rule_id = ? AND version = ?",
                    (rule_id, to_version),
                ).fetchone()
            else:
                vrow = conn.execute(
                    "SELECT snapshot_json FROM rule_versions WHERE rule_id = ? AND ledger_rev = ?",
                    (rule_id, to_rev),
                ).fetchone()
            if vrow is None:
                raise MuseLatchError("BAD_HISTORY")
            target = json.loads(vrow["snapshot_json"])
            if target["status"] == "active" and target["is_temp"]:
                if target["expires_at_ms"] is None or target["expires_at_ms"] <= now_ms:
                    raise MuseLatchError("BAD_EXPIRY", "目标历史版本是已过期的临时规则，无法直接回滚为生效态。")
            if target["status"] == "active":
                self._detect_warnings_and_conflicts(
                    conn,
                    scope=target["scope"],
                    rule_key=target["rule_key"],
                    raw_text=target["raw_text"],
                    is_temp=target["is_temp"],
                    locked=target["locked"],
                    rule_id=before["id"],
                    now_ms=now_ms,
                    strict_dedupe=True,
                )
            after = {
                **target,
                "version": before["version"] + 1,
                "source_type": source_type,
                "source_ref": source_ref or f"rollback_from_v{target['version']}",
                "updated_at": now_iso,
            }
            conn.execute(
                """
                UPDATE rules SET
                    name = ?, raw_text = ?, params_json = ?, locked = ?,
                    source_type = ?, source_ref = ?, version = ?, status = ?,
                    effective_at = ?, effective_at_ms = ?, expires_at = ?, expires_at_ms = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    after["name"],
                    after["raw_text"],
                    canonical_json(after["params"]),
                    1 if after["locked"] else 0,
                    after["source_type"],
                    after["source_ref"],
                    after["version"],
                    after["status"],
                    after["effective_at"],
                    after["effective_at_ms"],
                    after["expires_at"],
                    after["expires_at_ms"],
                    after["updated_at"],
                    rule_id,
                ),
            )
            new_rev = base_rev + 1
            self._record_rule_version(conn, after, new_rev, "rollback", now_iso)
            self._record_change(
                conn,
                rev=new_rev,
                request_id=request_id,
                op_type="rollback",
                actor_channel="cli",
                source_type=source_type,
                source_ref=after["source_ref"],
                bound_chat_id=None,
                original_text=orig,
                command=cmd,
                before=before,
                after=after,
                warnings=[],
                now_iso=now_iso,
                now_ms=now_ms,
            )
        self._verify_readback(new_rev, request_id, after)
        return {"rev": new_rev, "id": rule_id, "version": after["version"], "replay": False, "after": after}

    # ------------------------------------------------------------------
    # Query: list, show, history, effective
    # ------------------------------------------------------------------
    def list_rules(
        self,
        *,
        scope: str | None = None,
        status: str | None = None,
        is_temp: bool | None = None,
        search: str | None = None,
        include_inactive: bool = False,
        now: str | int | datetime | None = None,
    ) -> list[dict[str, Any]]:
        _iso, now_ms = self._now(now)
        with self._read_conn() as conn:
            rows = [self._row_to_rule(r) for r in conn.execute("SELECT * FROM rules ORDER BY id").fetchall()]
            chats = [dict(r) for r in conn.execute("SELECT * FROM chats").fetchall()]
        out = []
        q = (search or "").strip().lower()
        for r in rows:
            active_now = self._is_rule_active(r, chats, now_ms)
            r["active_now"] = active_now
            if scope and r["scope"] != scope:
                continue
            if status and r["status"] != status:
                continue
            if not include_inactive and not status and not active_now:
                continue
            if is_temp is not None and r["is_temp"] != is_temp:
                continue
            if q and q not in f"{r['name']} {r['rule_key']} {r['raw_text']} {r['scope']}".lower():
                continue
            out.append(r)
        return out

    def show_rule(self, rule_id: str) -> dict[str, Any]:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()
            if row is None:
                raise MuseLatchError("NOT_FOUND", f"规则不存在：{rule_id}")
            rule = self._row_to_rule(row)
            versions = [
                {
                    "version": v["version"],
                    "ledger_rev": v["ledger_rev"],
                    "change_type": v["change_type"],
                    "recorded_at": v["recorded_at"],
                    "snapshot": json.loads(v["snapshot_json"]),
                }
                for v in conn.execute(
                    "SELECT * FROM rule_versions WHERE rule_id = ? ORDER BY version DESC",
                    (rule_id,),
                ).fetchall()
            ]
            affected = self._affected_chats(conn, rule["scope"])
            return {"rule": rule, "versions": versions, "affected_chats": affected}

    def history(
        self,
        *,
        rule_id: str | None = None,
        source_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM change_log ORDER BY rev DESC").fetchall()
        out = []
        for r in rows:
            ev = self._row_to_change(r)
            if rule_id and ev["after"].get("id") != rule_id:
                continue
            if source_type and ev["source_type"] != source_type:
                continue
            out.append(ev)
            if len(out) >= limit:
                break
        return out

    def _chat_scopes(self, chat: dict[str, Any]) -> list[str]:
        scopes = ["global"]
        if chat.get("project_id"):
            scopes.append(f"p:{chat['project_id']}")
        scopes.append(chat_scope(chat["id"], chat["epoch"]))
        return scopes

    def _resolve_in_conn(
        self,
        conn: sqlite3.Connection,
        chat_id: str,
        now_ms: int,
        override_chat: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if override_chat is not None:
            chat = override_chat
            chats = [
                override_chat if r["id"] == chat_id else dict(r)
                for r in conn.execute("SELECT * FROM chats").fetchall()
            ]
        else:
            crow = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
            if crow is None:
                raise MuseLatchError("NOT_FOUND", f"对话不存在：{chat_id}")
            chat = dict(crow)
            chats = [dict(r) for r in conn.execute("SELECT * FROM chats").fetchall()]

        rules = [self._row_to_rule(r) for r in conn.execute("SELECT * FROM rules").fetchall()]
        rev = self._get_rev(conn)

        chosen: dict[str, dict[str, Any]] = {}
        shadowed: list[dict[str, Any]] = []
        for sc in self._chat_scopes(chat):
            for temp_flag in (False, True):
                for r in rules:
                    if r["scope"] != sc or r["is_temp"] != temp_flag:
                        continue
                    if not self._is_rule_active(r, chats, now_ms):
                        continue
                    old = chosen.get(r["rule_key"])
                    if old is not None and old["locked"]:
                        shadowed.append({"id": r["id"], "by": old["id"], "reason": "global_locked"})
                        continue
                    if old is not None:
                        shadowed.append({"id": old["id"], "by": r["id"], "reason": "overridden"})
                    chosen[r["rule_key"]] = r

        eff_rules = sorted(chosen.values(), key=lambda x: x["id"])
        chat_scope_set = set(self._chat_scopes(chat))
        window_phases: list[str] = []
        future_boundaries: list[int] = []
        for r in sorted(rules, key=lambda x: x["id"]):
            if r["scope"] not in chat_scope_set or r["status"] != "active":
                continue
            if r["effective_at_ms"] is None and r["expires_at_ms"] is None:
                continue
            if r["effective_at_ms"] is not None and now_ms < r["effective_at_ms"]:
                phase = "future"
                future_boundaries.append(r["effective_at_ms"])
            elif r["expires_at_ms"] is not None and now_ms >= r["expires_at_ms"]:
                phase = "expired"
            else:
                phase = "active"
                if r["expires_at_ms"] is not None:
                    future_boundaries.append(r["expires_at_ms"])
            window_phases.append(
                f"{r['id']}@{r['version']}:{phase}:{r['effective_at_ms'] or 0}:{r['expires_at_ms'] or 0}"
            )

        expiries = [r["expires_at_ms"] for r in eff_rules if r["expires_at_ms"] is not None]
        next_expiry_ms = min(expiries) if expiries else None
        next_transition_ms = min(future_boundaries) if future_boundaries else None

        stamp_core = {
            "chat_id": chat["id"],
            "project_id": chat["project_id"],
            "epoch": chat["epoch"],
            "ledger_rev": rev,
            "rules": [f"{r['id']}@{r['version']}" for r in eff_rules],
            "next_expiry_ms": next_expiry_ms,
            "next_transition_ms": next_transition_ms,
            "window_phases": window_phases,
        }
        digest = hashlib.sha256(canonical_json(stamp_core).encode("utf-8")).hexdigest()[:12]
        stamp = (
            f"ml2:{chat['id']}:r{rev}:e{chat['epoch']}:"
            f"tr{next_transition_ms or 0}:{digest}"
        )
        return {
            "chat_id": chat["id"],
            "project_id": chat["project_id"],
            "epoch": chat["epoch"],
            "ledger_rev": rev,
            "rules": eff_rules,
            "shadowed": shadowed,
            "next_expiry_ms": next_expiry_ms,
            "next_transition_ms": next_transition_ms,
            "stamp": stamp,
        }

    def effective(
        self,
        chat_id: str,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        now_iso, now_ms = self._now(now)
        with self._read_conn() as conn:
            res = self._resolve_in_conn(conn, chat_id, now_ms)
            res["resolved_at"] = now_iso
            return res

    # ------------------------------------------------------------------
    # Backup & Restore
    # ------------------------------------------------------------------
    def backup_create(self, out_path: str | Path) -> dict[str, Any]:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._read_conn() as src:
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        verified = self.backup_verify(dest)
        return {"backup_path": str(dest), "size_bytes": dest.stat().st_size, **verified}

    def backup_verify(self, backup_path: str | Path) -> dict[str, Any]:
        bp = Path(backup_path)
        if not bp.is_file():
            raise MuseLatchError("DB_UNAVAILABLE", f"备份文件不存在：{bp}")
        try:
            conn = sqlite3.connect(str(bp))
            conn.row_factory = sqlite3.Row
            chk = conn.execute("PRAGMA integrity_check").fetchone()
            if not chk or chk[0] != "ok":
                raise MuseLatchError("DB_UNAVAILABLE", "备份文件完整性校验失败。")
            rev = int(conn.execute("SELECT value FROM meta WHERE key='ledger_rev'").fetchone()[0])
            ver = int(conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
            purpose = self._get_db_purpose(conn)
            conn.close()
            return {
                "integrity": "ok",
                "schema_version": ver,
                "ledger_rev": rev,
                "db_purpose": purpose,
            }
        except MuseLatchError:
            raise
        except sqlite3.Error as exc:
            raise MuseLatchError("DB_UNAVAILABLE", f"备份校验失败：{exc}") from exc

    def backup_restore(self, backup_path: str | Path, confirm: bool = False) -> dict[str, Any]:
        self._require_write_auth("backup_restore")
        if not confirm:
            raise MuseLatchError("NEED_CONFIRMATION", "恢复备份会覆盖当前规则库，必须携带 --confirm。")
        info = self.backup_verify(backup_path)
        backup_purpose = info.get("db_purpose", "standard")
        with self._read_conn() as conn:
            target_purpose = self._get_db_purpose(conn)
        if backup_purpose != target_purpose:
            raise MuseLatchError(
                "DB_PURPOSE_MISMATCH",
                f"禁止跨用途恢复：备份库用途为 {backup_purpose!r}，目标库用途为 {target_purpose!r}。",
                details={
                    "backup_purpose": backup_purpose,
                    "target_purpose": target_purpose,
                    "backup_path": str(backup_path),
                    "db_path": str(self.db_path),
                },
            )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(str(backup_path))
        dst = sqlite3.connect(str(self.db_path))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
            src.close()
        # Clean stale WAL/SHM sidecars if any exist after full backup restore
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.db_path) + suffix)
            if sidecar.exists():
                try:
                    os.remove(sidecar)
                except OSError:
                    pass
        return {"restored_from": str(backup_path), "db_path": str(self.db_path), **info}

    def seed_from_file(self, seed_path: str | Path) -> dict[str, Any]:
        """Loads fictional seed data into a fresh drill DB through normal preview+apply calls."""
        st_init = self.status()
        if st_init.get("db_purpose") != "drill":
            raise MuseLatchError(
                "DB_PURPOSE_MISMATCH",
                "普通/正式库禁止导入虚构演练种子数据；请先使用 init --drill 初始化隔离演练库。",
                details={"db_purpose": st_init.get("db_purpose"), "db_path": str(self.db_path)},
            )
        if st_init["ledger_rev"] != 0 and not self._simulated_auth_label:
            raise MuseLatchError("AUTH_REQUIRED", "非空数据库禁止直接导入种子数据。")
        prev_auth = self._simulated_auth_label
        self._simulated_auth_label = prev_auth or "drill_seed_init"
        try:
            data = json.loads(Path(seed_path).read_text(encoding="utf-8"))
            applied = 0
            for p in data.get("projects", []):
                st = self.status()
                self.create_project(
                    project_id=p["id"],
                    name=p["name"],
                    description=p.get("description", ""),
                    base_rev=st["ledger_rev"],
                    request_id=f"seed_proj_{p['id']}",
                    source_type="system_seed",
                    source_ref="seed_data.json",
                    confirm=True,
                )
                applied += 1
            for c in data.get("chats", []):
                st = self.status()
                self.bind_chat(
                    chat_id=c["id"],
                    name=c["name"],
                    project_id=c.get("project_id"),
                    base_rev=st["ledger_rev"],
                    request_id=f"seed_chat_{c['id']}",
                    source_type="system_seed",
                    source_ref="seed_data.json",
                    confirm=True,
                )
                applied += 1
            for idx, r in enumerate(data.get("rules", []), start=1):
                st = self.status()
                pv = self.preview_put(
                    base_rev=st["ledger_rev"],
                    scope=r["scope"],
                    rule_key=r["rule_key"],
                    name=r.get("name", r["rule_key"]),
                    raw_text=r["raw_text"],
                    params=r.get("params", {}),
                    is_temp=bool(r.get("is_temp", False)),
                    locked=bool(r.get("locked", False)),
                    effective_at=r.get("effective_at"),
                    expires_at=r.get("expires_at"),
                    source_type="system_seed",
                    source_ref="seed_data.json",
                )
                self.apply_put(
                    base_rev=st["ledger_rev"],
                    request_id=f"seed_rule_{idx:03d}",
                    confirm=True,
                    preview_hash=pv["preview_hash"],
                    scope=r["scope"],
                    rule_key=r["rule_key"],
                    name=r.get("name", r["rule_key"]),
                    raw_text=r["raw_text"],
                    params=r.get("params", {}),
                    is_temp=bool(r.get("is_temp", False)),
                    locked=bool(r.get("locked", False)),
                    effective_at=r.get("effective_at"),
                    expires_at=r.get("expires_at"),
                    source_type="system_seed",
                    source_ref="seed_data.json",
                )
                applied += 1
            return {"seeded_operations": applied, "ledger_rev": self.status()["ledger_rev"]}
        finally:
            self._simulated_auth_label = prev_auth
