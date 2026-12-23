#!/usr/bin/env python3
"""MuseLatch 0.4.5 — Lightweight local user web entrypoint (127.0.0.1 only).

Zero external dependencies (Python stdlib http.server + sqlite3).
Provides a safe local HTTP bridge for muse_adapter/nero_app.html:
- Auto-initializes ~/.muselatch/muselatch.db (standard) when absent — zero CLI setup.
- Atomic single-version readback bundle (/api/bundle) preventing cross-version mixing.
- Full rule detail & version history (/api/rule/<id>).
- Verbatim space proposal submission with SQLite readback (/api/propose).
- Proposal withdrawal with SQLite readback (/api/withdraw).
- Direct UI management of projects (/api/project/create), chats (/api/chat/bind),
  rule status (/api/pause, /api/restore), proposal apply (/api/apply), and rollback
  (/api/rollback) — all governed by cryptographic Ed25519 external approval receipts
  (zero simulated auth or self-reported identity on standard DBs).
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from muselatch import __version__
from muselatch.errors import MuseLatchError
from muselatch.patrol import get_patrol_config, run_execution_patrol
from muselatch.store import RuleStore
from muselatch.sync import export_snapshot
from muselatch.timeutil import DEFAULT_TZ_NAME

ROOT_DIR = Path(__file__).resolve().parent
ADAPTER_DIR = ROOT_DIR / "muse_adapter"
DEFAULT_DB_PATH = str(Path.home() / ".muselatch" / "muselatch.db")


def build_atomic_bundle(store: RuleStore, *, now: str | None = None) -> dict[str, Any]:
    """Builds a single-version consistent bundle for the 0.3 editable UI."""
    snap = export_snapshot(store, now=now)
    inbox = store.pending_inbox()
    st = store.status(now=now)
    approver = store.get_approver_info()
    return {
        "version": __version__,
        "db_purpose": st["db_purpose"],
        "approver": approver,
        "formal_write_enabled": bool(approver["configured"]),
        "ledger_rev": snap["ledger_rev"],
        "export_seq": snap["export_seq"],
        "snapshot_at": snap["snapshot_at"],
        "snapshot_at_ms": snap["snapshot_at_ms"],
        "content_digest": snap["content_digest"],
        "snapshot_digest": snap["snapshot_digest"],
        "read_only_notice": snap["read_only_notice"],
        "nero_state": snap["nero_state"],
        "effective_by_chat": snap["effective_by_chat"],
        "rules": snap["rules"],
        "conflicts": snap["conflicts"],
        "pending_inbox": inbox,
        "pending_proposals_redacted": snap["pending_proposals"],
        "possibly_stale": False,
    }


def _build_proposal_challenge(store: RuleStore, proposal_id: str, base_rev: int) -> dict[str, Any]:
    pv = store.preview_put(proposal_id=proposal_id, base_rev=base_rev)
    ch = store.build_approval_challenge(
        operation="apply_proposal",
        target_payload={"proposal_id": proposal_id, "preview_hash": pv["preview_hash"]},
    )
    ch["preview_hash"] = pv["preview_hash"]
    return ch


def make_handler(store: RuleStore) -> type[BaseHTTPRequestHandler]:
    class MuseLatchHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
            pass

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_file(self, path: Path, content_type: str) -> None:
            if not path.is_file():
                self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "页面文件不存在"}})
                return
            raw = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 1_048_576:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _send_auth_error(self, err: MuseLatchError, challenge: dict[str, Any] | None = None) -> None:
            status = 403 if err.code in ("AUTH_REQUIRED", "DB_PURPOSE_MISMATCH") else (409 if err.code == "STALE" else 400)
            payload: dict[str, Any] = {"ok": False, "error": err.to_dict()}
            if challenge is not None:
                payload["approval_challenge"] = challenge
            self._send_json(status, payload)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path in ("/", "/index.html", "/nero_app.html"):
                    self._send_file(ADAPTER_DIR / "nero_app.html", "text/html; charset=utf-8")
                elif path in ("/readonly", "/nero_readonly.html"):
                    self._send_file(ADAPTER_DIR / "nero_readonly.html", "text/html; charset=utf-8")
                elif path == "/nero_adapter.js":
                    self._send_file(ADAPTER_DIR / "nero_adapter.js", "application/javascript; charset=utf-8")
                elif path == "/api/bundle":
                    at = qs.get("at", [None])[0]
                    self._send_json(200, {"ok": True, "data": build_atomic_bundle(store, now=at)})
                elif path == "/api/inbox":
                    self._send_json(200, {"ok": True, "data": store.pending_inbox()})
                elif path.startswith("/api/rule/"):
                    rid = path[len("/api/rule/"):].strip("/")
                    self._send_json(200, {"ok": True, "data": store.show_rule(rid)})
                elif path == "/api/status":
                    self._send_json(200, {"ok": True, "data": store.status()})
                elif path == "/api/patrol/config":
                    self._send_json(200, {"ok": True, "data": get_patrol_config()})
                else:
                    self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": f"未知路径：{path}"}})
            except MuseLatchError as err:
                self._send_auth_error(err)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": {"code": "DB_UNAVAILABLE", "message": str(exc)}})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            challenge: dict[str, Any] | None = None
            try:
                body = self._read_json_body()
                if path == "/api/propose":
                    res = store.propose(
                        scope=str(body.get("scope", "")),
                        rule_key=str(body.get("rule_key", "")),
                        name=body.get("name"),
                        raw_text=str(body.get("raw_text", "")),
                        params=body.get("params"),
                        is_temp=bool(body.get("is_temp", False)),
                        locked=bool(body.get("locked", False)),
                        effective_at=body.get("effective_at"),
                        expires_at=body.get("expires_at"),
                        source_type=str(body.get("source_type") or "space_proposal"),
                        source_ref=str(body.get("source_ref") or "local_web_ui"),
                        bound_chat_id=body.get("bound_chat_id"),
                        needs_verification=True,
                        base_rev=body.get("base_rev"),
                        request_id=body.get("request_id"),
                    )
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/withdraw":
                    res = store.withdraw_proposal(
                        str(body.get("proposal_id", "")),
                        reason=str(body.get("reason", "")),
                    )
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/challenge":
                    op = str(body.get("operation", ""))
                    if op == "apply_proposal":
                        pid = str(body.get("proposal_id", ""))
                        brev = int(body.get("base_rev", store.status()["ledger_rev"]))
                        ch = _build_proposal_challenge(store, pid, brev)
                    elif op == "apply_proposals_batch":
                        pids = body.get("proposal_ids") or []
                        if not isinstance(pids, list):
                            raise MuseLatchError("BAD_TEXT", "proposal_ids 必须为数组。")
                        brev = int(body.get("base_rev", store.status()["ledger_rev"]))
                        ch = store.build_batch_proposal_challenge(proposal_ids=pids, base_rev=brev)
                    else:
                        ch = store.build_approval_challenge(
                            operation=op,
                            target_payload=dict(body.get("target_payload") or {}),
                        )
                    self._send_json(200, {"ok": True, "data": ch})
                elif path == "/api/project/create":
                    pid = str(body.get("project_id", "")).strip()
                    name = str(body.get("name", "")).strip()
                    desc = str(body.get("description", ""))
                    brev = int(body.get("base_rev", store.status()["ledger_rev"]))
                    req_id = str(body.get("request_id") or f"ui-proj-{secrets.token_hex(6)}")
                    challenge = store.build_approval_challenge(
                        operation="create_project",
                        target_payload={"project_id": pid, "name": name, "description": desc},
                    )
                    res = store.create_project(
                        project_id=pid,
                        name=name,
                        description=desc,
                        base_rev=brev,
                        request_id=req_id,
                        confirm=True,
                        approval_receipt=body.get("approval_receipt"),
                    )
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/chat/bind":
                    cid = str(body.get("chat_id", "")).strip()
                    cname = body.get("name")
                    pid = body.get("project_id")
                    unassign = bool(body.get("unassign", False))
                    target_project = None if unassign else pid
                    brev = int(body.get("base_rev", store.status()["ledger_rev"]))
                    req_id = str(body.get("request_id") or f"ui-chat-{secrets.token_hex(6)}")
                    challenge = store.build_approval_challenge(
                        operation="bind_chat",
                        target_payload={
                            "chat_id": cid,
                            "name": cname,
                            "project_id": target_project,
                            "unassign": unassign,
                        },
                    )
                    res = store.bind_chat(
                        chat_id=cid,
                        name=cname,
                        project_id=pid,
                        unassign=unassign,
                        base_rev=brev,
                        request_id=req_id,
                        confirm=True,
                        approval_receipt=body.get("approval_receipt"),
                    )
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/apply":
                    prop_id = str(body.get("proposal_id", "")).strip()
                    brev = int(body.get("base_rev", store.status()["ledger_rev"]))
                    req_id = str(body.get("request_id") or f"ui-apply-{secrets.token_hex(6)}")
                    pv_hash = body.get("preview_hash")
                    if not pv_hash and prop_id:
                        ch = _build_proposal_challenge(store, prop_id, brev)
                        pv_hash = ch["preview_hash"]
                        challenge = ch
                    else:
                        challenge = store.build_approval_challenge(
                            operation="apply_proposal",
                            target_payload={"proposal_id": prop_id, "preview_hash": pv_hash},
                        )
                    res = store.apply_put(
                        proposal_id=prop_id,
                        base_rev=brev,
                        request_id=req_id,
                        confirm=True,
                        preview_hash=pv_hash,
                        ack_verification=bool(body.get("ack_verification", True)),
                        approval_receipt=body.get("approval_receipt"),
                    )
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/apply/batch":
                    receipt = body.get("approval_receipt")
                    raw_brev = body.get("base_rev")
                    if raw_brev is None and isinstance(receipt, dict) and receipt.get("base_rev") is not None:
                        brev = int(receipt["base_rev"])
                    else:
                        brev = int(raw_brev if raw_brev is not None else store.status()["ledger_rev"])
                    req_id = str(body.get("request_id") or f"ui-batch-{secrets.token_hex(6)}")
                    raw_items = body.get("items")
                    sel_ids = receipt.get("selected_proposal_ids") if isinstance(receipt, dict) else None
                    items_to_apply: list[dict[str, Any]] = []
                    if isinstance(raw_items, list) and raw_items:
                        if isinstance(sel_ids, list) and sel_ids:
                            by_id = {str(it.get("proposal_id")): it for it in raw_items if isinstance(it, dict)}
                            missing = [str(pid) for pid in sel_ids if str(pid) not in by_id]
                            if missing:
                                raise MuseLatchError(
                                    "AUTH_REQUIRED",
                                    "外部批量批准凭证包含不在当前请求中的提议 ID，已整批拒绝。",
                                    details={"missing_ids": missing},
                                )
                            items_to_apply = [by_id[str(pid)] for pid in sel_ids]
                        else:
                            items_to_apply = [it for it in raw_items if isinstance(it, dict)]
                    else:
                        pids = sel_ids if isinstance(sel_ids, list) and sel_ids else (body.get("proposal_ids") or [])
                        if pids:
                            ch_b = store.build_batch_proposal_challenge(proposal_ids=list(pids), base_rev=brev)
                            challenge = ch_b
                            items_to_apply = [
                                {"proposal_id": x["proposal_id"], "preview_hash": x["preview_hash"]}
                                for x in ch_b["target_payload"]["items"]
                            ]
                    res = store.apply_proposals_batch(
                        base_rev=brev,
                        request_id=req_id,
                        confirm=True,
                        items=items_to_apply,
                        ack_verification=bool(body.get("ack_verification", True)),
                        approval_receipt=receipt,
                    )
                    self._send_json(200, {"ok": True, "data": res})
                elif path in ("/api/pause", "/api/restore"):
                    rid = str(body.get("rule_id", "")).strip()
                    target_status = "paused" if path == "/api/pause" else "active"
                    brev = int(body.get("base_rev", store.status()["ledger_rev"]))
                    req_id = str(body.get("request_id") or f"ui-st-{secrets.token_hex(6)}")
                    challenge = store.build_approval_challenge(
                        operation="set_rule_status",
                        target_payload={"rule_id": rid, "target_status": target_status},
                    )
                    res = store.set_rule_status(
                        rule_id=rid,
                        target_status=target_status,
                        base_rev=brev,
                        request_id=req_id,
                        confirm=True,
                        approval_receipt=body.get("approval_receipt"),
                    )
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/rollback":
                    rid = str(body.get("rule_id", "")).strip()
                    to_ver = body.get("to_version")
                    to_rev = body.get("to_rev")
                    brev = int(body.get("base_rev", -1))
                    req_id = str(body.get("request_id") or f"ui-rb-{secrets.token_hex(6)}")
                    challenge = store.build_approval_challenge(
                        operation="rollback_rule",
                        target_payload={"rule_id": rid, "to_version": to_ver, "to_rev": to_rev},
                    )
                    res = store.rollback_rule(
                        rule_id=rid,
                        to_version=to_ver,
                        to_rev=to_rev,
                        base_rev=brev,
                        request_id=req_id,
                        confirm=bool(body.get("confirm", body.get("approval_receipt") is not None)),
                        approval_receipt=body.get("approval_receipt"),
                    )
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/approver/bind":
                    res = store.bind_approver_pubkey(
                        key_id=str(body.get("key_id", "")),
                        pubkey=str(body.get("pubkey", "")),
                    )
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/backup/create":
                    from datetime import datetime
                    backup_dir = Path(store.db_path).parent / "backups"
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    out_file = backup_dir / f"muselatch_backup_{ts}.db"
                    res = store.backup_create(out_file)
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/backup/verify":
                    in_path = str(body.get("backup_path", "")).strip()
                    res = store.backup_verify(in_path)
                    self._send_json(200, {"ok": True, "data": res})
                elif path == "/api/patrol/run":
                    events = body.get("events")
                    if events is None:
                        events = []
                    if not isinstance(events, list):
                        raise MuseLatchError("BAD_INPUT", "events 必须是 JSON 数组。")
                    tasks = body.get("tasks")
                    if tasks is None:
                        tasks = []
                    if not isinstance(tasks, list):
                        raise MuseLatchError("BAD_INPUT", "tasks 必须是 JSON 数组。")
                    conversations = body.get("conversations")
                    if conversations is None:
                        conversations = []
                    if not isinstance(conversations, list):
                        raise MuseLatchError("BAD_INPUT", "conversations 必须是 JSON 数组。")
                    receipts = body.get("receipts") or []
                    if not isinstance(receipts, list):
                        raise MuseLatchError("BAD_INPUT", "receipts 必须是 JSON 数组。")
                    execution_records = body.get("execution_records") or []
                    if not isinstance(execution_records, list):
                        raise MuseLatchError("BAD_INPUT", "execution_records 必须是 JSON 数组。")
                    collector_heartbeats = body.get("collector_heartbeats") or []
                    if not isinstance(collector_heartbeats, list):
                        raise MuseLatchError("BAD_INPUT", "collector_heartbeats 必须是 JSON 数组。")
                    collector_errors = body.get("collector_errors")
                    if collector_errors is None:
                        collector_errors = []
                    if not isinstance(collector_errors, list):
                        raise MuseLatchError("BAD_INPUT", "collector_errors 必须是 JSON 数组。")
                    res = run_execution_patrol(
                        store,
                        events=events,
                        tasks=tasks,
                        conversations=conversations,
                        receipts=receipts,
                        execution_records=execution_records,
                        collector_heartbeats=collector_heartbeats,
                        collector_errors=collector_errors,
                        chat_id=body.get("chat_id") or None,
                        project_id=body.get("project_id") or None,
                        activity_level=str(body.get("activity_level") or "auto"),
                        has_active_tasks=bool(body.get("has_active_tasks", False)),
                        stall_timeout_minutes=int(body.get("stall_timeout_minutes", 30)),
                        conversation_timeout_minutes=int(body.get("conversation_timeout_minutes", 20)),
                        repeat_reminder_minutes=int(body.get("repeat_reminder_minutes", 30)),
                        now=body.get("at") or None,
                        last_digest=body.get("last_digest"),
                        enabled=bool(body.get("enabled", True)),
                    )
                    self._send_json(200, {"ok": True, "data": res})
                else:
                    self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": f"未知接口：{path}"}})
            except MuseLatchError as err:
                self._send_auth_error(err, challenge if err.code == "AUTH_REQUIRED" else None)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": {"code": "DB_UNAVAILABLE", "message": str(exc)}})

    return MuseLatchHandler


def create_server(store: RuleStore, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("安全约束：本地用户入口仅允许绑定 127.0.0.1 / localhost。")
    return ThreadingHTTPServer((host, port), make_handler(store))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="MuseLatch 0.4.5 本地用户界面入口（仅监听 127.0.0.1，免命令行自动初始化）")
    p.add_argument("--db", default=DEFAULT_DB_PATH, help=f"SQLite 规则库文件路径（默认 {DEFAULT_DB_PATH}）")
    p.add_argument("--tz", default=DEFAULT_TZ_NAME, help="默认时区")
    p.add_argument("--host", default="127.0.0.1", help="监听地址（仅允许 127.0.0.1 / localhost）")
    p.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p.add_argument("--open-browser", action="store_true", help="启动后自动打开本机默认浏览器")
    p.add_argument("--approver-key-id", default=None, help="可选：首次初始化时绑定的外部可信签发公钥 ID")
    p.add_argument("--approver-pubkey", default=None, help="可选：首次初始化时绑定的外部可信签发 Ed25519 公钥")
    args = p.parse_args(argv)

    db_path = Path(args.db).expanduser()
    store = RuleStore(db_path, tz_name=args.tz)
    if not db_path.is_file():
        store.init(
            db_purpose="standard",
            approver_key_id=args.approver_key_id,
            approver_pubkey=args.approver_pubkey,
        )
    srv = create_server(store, host=args.host, port=args.port)
    actual_port = srv.server_address[1]
    st = store.status()
    print(f"MuseLatch {__version__} 本地入口已启动：http://{args.host}:{actual_port}/", flush=True)
    print(
        f"当前规则库：{db_path}（用途：{st['db_purpose']}，可信签发公钥："
        f"{'已绑定 ' + str(st['approver_key_id']) if st.get('approver_configured') else '未配置（正式写入保持待核）'}）",
        flush=True,
    )
    if args.open_browser:
        import threading, webbrowser
        url = f"http://{args.host}:{actual_port}/"
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
