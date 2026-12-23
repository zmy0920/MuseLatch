"""Module 3: AI-friendly unified CLI for MuseLatch 0.4.5.

Supports all 18 required subcommands with uniform JSON output and actionable errors:
init, status, project, bind, list, show, propose, preview, apply, pause, restore,
history, rollback, effective, check, audit, export, backup, patrol.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Sequence

from .audit import list_sources, register_source, scan_pollution
from .errors import MuseLatchError
from .patrol import JsonFilePatrolCollector, run_execution_patrol
from .gate import ControlledExecutor, check_execution
from .store import RuleStore
from .sync import apply_snapshot_to_space_cache, export_snapshot
from .timeutil import DEFAULT_TZ_NAME


def _print_output(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"ok": True, "data": data}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({"ok": True, "data": data}, ensure_ascii=False, indent=2))


def _print_error(err: MuseLatchError, as_json: bool) -> None:
    payload = {"ok": False, "error": err.to_dict()}
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="muselatch",
        description="MuseLatch 0.4.5 — 唯一规则库命令行工具（全部命令支持 JSON 输出）",
    )
    p.add_argument("--db", default="muselatch.db", help="SQLite 规则库文件路径（默认 muselatch.db）")
    p.add_argument("--tz", default=DEFAULT_TZ_NAME, help=f"默认时区（默认 {DEFAULT_TZ_NAME}）")
    p.add_argument("--json", dest="as_json", action="store_true", default=True, help="输出标准 JSON（默认开启）")
    p.add_argument(
        "--sim-auth-drill",
        default=None,
        help="仅隔离演练库（db_purpose=drill）使用：需同时设置环境变量 MUSELATCH_ALLOW_SIM_AUTH=1 才启用模拟写入授权",
    )
    p.add_argument("--receipt-json", default=None, help="外部可信入口签发的 Ed25519 批准凭证 JSON 字符串")
    p.add_argument("--receipt-file", default=None, help="外部可信入口签发的 Ed25519 批准凭证 JSON 文件路径")

    sub = p.add_subparsers(dest="command", required=True)

    # 1. init
    sp = sub.add_parser("init", help="初始化唯一规则库并执行迁移（默认普通/正式库 standard）")
    sp.add_argument(
        "--drill",
        action="store_true",
        help="显式将新建库标记为隔离演练库（db_purpose=drill）；已存在的普通库禁止切换为演练库",
    )
    sp.add_argument("--seed", default=None, help="可选：加载虚构测试种子 JSON 文件（仅演练库允许）")
    sp.add_argument("--approver-key-id", default=None, help="绑定外部可信签发公钥 ID（仅存公钥，不存私钥）")
    sp.add_argument("--approver-pubkey", default=None, help="绑定外部可信签发 Ed25519 公钥（Base64URL）")

    # 2. status
    sp = sub.add_parser("status", help="查看规则库版本、用途标记、计数与同步状态")
    sp.add_argument("--at", default=None, help="可选：指定评估时刻（带时区 ISO-8601）")

    # 3. project
    sp = sub.add_parser("project", help="管理项目（add / list）")
    psub = sp.add_subparsers(dest="project_cmd", required=True)
    p_add = psub.add_parser("add", help="新建项目")
    p_add.add_argument("--id", required=True, dest="project_id")
    p_add.add_argument("--name", required=True)
    p_add.add_argument("--description", default="")
    p_add.add_argument("--base-rev", type=int, required=True)
    p_add.add_argument("--request-id", default=None)
    p_add.add_argument("--confirm", action="store_true")
    psub.add_parser("list", help="列出全部项目及所属对话")

    # 4. bind
    sp = sub.add_parser("bind", help="登记对话或调整对话项目归属")
    sp.add_argument("--chat-id", required=True)
    sp.add_argument("--name", default=None, help="首次登记对话时必填")
    sp.add_argument("--project-id", default=None, help="目标项目 ID")
    sp.add_argument("--unassign", action="store_true", help="将对话设为未分配")
    sp.add_argument("--base-rev", type=int, required=True)
    sp.add_argument("--request-id", default=None)
    sp.add_argument("--preview", action="store_true", help="仅预览失效/新增/保留规则")
    sp.add_argument("--confirm", action="store_true")

    # 5. list
    sp = sub.add_parser("list", help="列出规则或待核实提议")
    sp.add_argument("--scope", default=None)
    sp.add_argument("--status", default=None, choices=["active", "paused", "archived"])
    sp.add_argument("--temp-only", action="store_true")
    sp.add_argument("--perm-only", action="store_true")
    sp.add_argument("--search", default=None)
    sp.add_argument("--include-inactive", action="store_true")
    sp.add_argument("--proposals", action="store_true", help="改为列出待核实/待确认提议")
    sp.add_argument("--at", default=None)

    # 6. show
    sp = sub.add_parser("show", help="查看单条规则（含历史版本与影响范围）或单条提议")
    sp.add_argument("--rule-id", default=None)
    sp.add_argument("--proposal-id", default=None)

    # 7. propose
    sp = sub.add_parser("propose", help="提交待核实提议（不直接生效，允许未核实身份暂存）")
    sp.add_argument("--scope", required=True)
    sp.add_argument("--key", required=True, dest="rule_key")
    sp.add_argument("--name", default=None)
    sp.add_argument("--text", required=True, dest="raw_text")
    sp.add_argument("--params", default=None, help="结构化参数 JSON 对象")
    sp.add_argument("--temp", action="store_true")
    sp.add_argument("--locked", action="store_true")
    sp.add_argument("--effective-at", default=None)
    sp.add_argument("--expires-at", default=None)
    sp.add_argument("--source-type", default="chat_proposal")
    sp.add_argument("--source-ref", default="")
    sp.add_argument("--bound-chat-id", default=None)
    sp.add_argument("--needs-verification", action="store_true")
    sp.add_argument("--base-rev", type=int, default=None, help="可选：期望修订号，错版/迟到请求将被 STALE 拒绝")
    sp.add_argument("--request-id", default=None, help="可选：幂等请求 ID")

    # 7b. withdraw
    sp_w = sub.add_parser("withdraw", help="撤回待决提议（不修改已生效规则与 ledger_rev）")
    sp_w.add_argument("--proposal-id", required=True)
    sp_w.add_argument("--reason", default="")

    # 7c. inbox
    sub.add_parser("inbox", help="查看唯一待决主入口（汇总全部作用域的待核/待确认提议）")
    sp_ch = sub.add_parser("challenge", help="生成供外部可信签批入口签名的规范批准挑战 JSON")
    sp_ch.add_argument("--operation", required=True, choices=["apply_proposal", "create_project", "bind_chat", "set_rule_status", "rollback_rule"])
    sp_ch.add_argument("--proposal-id", default=None)
    sp_ch.add_argument("--target-json", default=None)
    sp_ch.add_argument("--base-rev", type=int, default=None)

    # 8. preview
    sp = sub.add_parser("preview", help="预演规则修改并返回差异、影响范围与 preview_hash")
    sp.add_argument("--proposal-id", default=None)
    sp.add_argument("--scope", default=None)
    sp.add_argument("--key", default=None, dest="rule_key")
    sp.add_argument("--name", default=None)
    sp.add_argument("--text", default=None, dest="raw_text")
    sp.add_argument("--params", default=None)
    sp.add_argument("--temp", action="store_true")
    sp.add_argument("--locked", action="store_true")
    sp.add_argument("--effective-at", default=None)
    sp.add_argument("--expires-at", default=None)
    sp.add_argument("--rule-id", default=None)
    sp.add_argument("--replace", action="store_true")
    sp.add_argument("--base-rev", type=int, default=None)

    # 9. apply
    sp = sub.add_parser("apply", help="事务提交已核对的结构化修改并写后回读核验")
    sp.add_argument("--base-rev", type=int, required=True)
    sp.add_argument("--request-id", required=True)
    sp.add_argument("--confirm", action="store_true")
    sp.add_argument("--proposal-id", default=None)
    sp.add_argument("--scope", default=None)
    sp.add_argument("--key", default=None, dest="rule_key")
    sp.add_argument("--name", default=None)
    sp.add_argument("--text", default=None, dest="raw_text")
    sp.add_argument("--params", default=None)
    sp.add_argument("--temp", action="store_true")
    sp.add_argument("--locked", action="store_true")
    sp.add_argument("--effective-at", default=None)
    sp.add_argument("--expires-at", default=None)
    sp.add_argument("--source-type", default="user_direct")
    sp.add_argument("--source-ref", default="")
    sp.add_argument("--rule-id", default=None)
    sp.add_argument("--replace", action="store_true")
    sp.add_argument("--preview-hash", default=None)
    sp.add_argument("--ack-verification", action="store_true")

    # 10. pause
    sp = sub.add_parser("pause", help="暂停或归档一条规则")
    sp.add_argument("--rule-id", required=True)
    sp.add_argument("--archive", action="store_true", help="归档而非仅暂停")
    sp.add_argument("--base-rev", type=int, required=True)
    sp.add_argument("--request-id", required=True)
    sp.add_argument("--confirm", action="store_true")

    # 11. restore
    sp = sub.add_parser("restore", help="恢复已暂停或已归档的规则")
    sp.add_argument("--rule-id", required=True)
    sp.add_argument("--base-rev", type=int, required=True)
    sp.add_argument("--request-id", required=True)
    sp.add_argument("--confirm", action="store_true")

    # 12. history
    sp = sub.add_parser("history", help="查看变更记录")
    sp.add_argument("--rule-id", default=None)
    sp.add_argument("--source-type", default=None)
    sp.add_argument("--limit", type=int, default=50)

    # 13. rollback
    sp = sub.add_parser("rollback", help="按规则版本号或账本修订号回滚（追加新修订）")
    sp.add_argument("--rule-id", required=True)
    sp.add_argument("--to-version", type=int, default=None)
    sp.add_argument("--to-rev", type=int, default=None)
    sp.add_argument("--base-rev", type=int, required=True)
    sp.add_argument("--request-id", required=True)
    sp.add_argument("--confirm", action="store_true")

    # 14. effective
    sp = sub.add_parser("effective", help="查询指定对话当前有效规则与版本凭据 stamp")
    sp.add_argument("--chat-id", required=True)
    sp.add_argument("--at", default=None)

    # 15. check
    sp = sub.add_parser("check", help="执行前凭据复核（可选运行虚构演示动作）")
    sp.add_argument("--chat-id", required=True)
    sp.add_argument("--stamp", required=True)
    sp.add_argument("--action", default="demo_draft_booklist")
    sp.add_argument("--demo-exec", action="store_true", help="复核通过后执行虚构演示动作")
    sp.add_argument("--payload", default=None, help="虚构动作 JSON 参数")
    sp.add_argument("--at", default=None)

    # 16. audit
    sp = sub.add_parser("audit", help="旧规则污染只读扫描与外部来源登记")
    asub = sp.add_subparsers(dest="audit_cmd", required=True)
    a_reg = asub.add_parser("register", help="登记合法外部规则来源")
    a_reg.add_argument("--name", required=True)
    a_reg.add_argument("--path", required=True)
    a_reg.add_argument("--kind", required=True, choices=["markdown", "json", "yaml", "text", "cron_manifest"])
    a_reg.add_argument("--scope-hint", default="global")
    asub.add_parser("sources", help="列出已登记的外部来源")
    a_scan = asub.add_parser("scan", help="只读扫描受限目录与定时任务脱敏清单")
    a_scan.add_argument("--root", required=True)
    a_scan.add_argument("--cron-manifest", default=None)

    # 17. export
    sp = sub.add_parser("export", help="导出只读空间 JSON 快照（兼容 Nero 界面）")
    sp.add_argument("--out", default=None, help="写入目标快照文件路径（带防降级与幂等校验）")
    sp.add_argument("--prev-snapshot", default=None, help="上次快照文件路径，用于增量判断")
    sp.add_argument("--at", default=None)

    # 18. backup
    sp = sub.add_parser("backup", help="SQLite 在线备份、校验与恢复")
    bsub = sp.add_subparsers(dest="backup_cmd", required=True)
    b_create = bsub.add_parser("create", help="创建一致性在线备份")
    b_create.add_argument("--out", required=True)
    b_ver = bsub.add_parser("verify", help="校验备份文件完整性")
    b_ver.add_argument("--file", required=True)
    b_res = bsub.add_parser("restore", help="从备份恢复规则库")
    b_res.add_argument("--from", dest="from_file", required=True)
    b_res.add_argument("--confirm", action="store_true")

    pt = sub.add_parser("patrol", help="Run read-only execution patrol against current ledger version")
    pt.add_argument("--chat", default=None, help="Optional chat_id scope")
    pt.add_argument("--project", default=None, help="Optional project_id scope")
    pt.add_argument("--activity", default="auto", choices=["auto", "executing", "normal", "low", "idle"], help="Activity level for dynamic cadence")
    pt.add_argument("--active-tasks", action="store_true", help="Indicate active running tasks (5-min cadence)")
    pt.add_argument("--events-json", default=None, help="Inline JSON array of execution events")
    pt.add_argument("--events-file", default=None, help="Path to JSON file containing execution events array")
    pt.add_argument("--tasks-json", default=None, help="Inline JSON array of active tasks for stall detection")
    pt.add_argument("--tasks-file", default=None, help="Path to JSON file containing tasks array")
    pt.add_argument("--conversations-json", default=None, help="Inline JSON array of conversation heartbeats (chat_id/last_activity_at/last_report_at/status)")
    pt.add_argument("--conversations-file", default=None, help="Path to JSON file containing conversation heartbeats array")
    pt.add_argument("--receipts-file", default=None, help="Path to JSON file containing batch receipts array")
    pt.add_argument("--execution-records-file", default=None, help="Path to JSON file containing execution records array")
    pt.add_argument("--collector-heartbeats-file", default=None, help="Path to JSON file containing collector heartbeats array")
    pt.add_argument("--stall-timeout-minutes", type=int, default=30, help="Minutes without report before task stall alert (default 30)")
    pt.add_argument("--conversation-timeout-minutes", type=int, default=20, help="Minutes without heartbeat before conversation stall alert (default 20)")
    pt.add_argument("--repeat-reminder-minutes", type=int, default=30, help="Minutes between repeat reminders while user has not replied (default 30)")
    pt.add_argument("--state-file", default=None, help="Optional patrol dedup state file path")
    pt.add_argument("--at", default=None, help="Optional explicit ISO-8601 timestamp")
    pt.add_argument("--disabled", action="store_true", help="Override default-ON patrol to disabled")

    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    sim_label = (
        args.sim_auth_drill
        if (args.sim_auth_drill and os.environ.get("MUSELATCH_ALLOW_SIM_AUTH") == "1")
        else None
    )
    store = RuleStore(args.db, tz_name=args.tz, simulated_auth_label=sim_label)
    as_json = bool(args.as_json)

    approval_receipt = None
    try:
        if args.receipt_file:
            approval_receipt = json.loads(Path(args.receipt_file).read_text(encoding="utf-8"))
        elif args.receipt_json:
            approval_receipt = json.loads(args.receipt_json)
        cmd = args.command
        if cmd == "init":
            res = store.init(
                db_purpose="drill" if args.drill else "standard",
                approver_key_id=args.approver_key_id,
                approver_pubkey=args.approver_pubkey,
            )
            if args.seed:
                res["seed"] = store.seed_from_file(args.seed)
            _print_output(res, as_json)
        elif cmd == "status":
            _print_output(store.status(now=args.at), as_json)
        elif cmd == "project":
            if args.project_cmd == "add":
                req = args.request_id or f"req_{uuid.uuid4().hex[:10]}"
                res = store.create_project(
                    project_id=args.project_id,
                    name=args.name,
                    description=args.description,
                    base_rev=args.base_rev,
                    request_id=req,
                    confirm=args.confirm,
                    approval_receipt=approval_receipt,
                )
                _print_output(res, as_json)
            else:
                _print_output(store.list_projects(), as_json)
        elif cmd == "bind":
            req = args.request_id or f"req_{uuid.uuid4().hex[:10]}"
            res = store.bind_chat(
                chat_id=args.chat_id,
                name=args.name,
                project_id=args.project_id,
                unassign=args.unassign,
                base_rev=args.base_rev,
                request_id=req,
                confirm=args.confirm,
                preview_only=args.preview,
                approval_receipt=approval_receipt,
            )
            _print_output(res, as_json)
        elif cmd == "list":
            if args.proposals:
                _print_output(store.list_proposals(), as_json)
            else:
                is_temp = True if args.temp_only else (False if args.perm_only else None)
                _print_output(
                    store.list_rules(
                        scope=args.scope,
                        status=args.status,
                        is_temp=is_temp,
                        search=args.search,
                        include_inactive=args.include_inactive,
                        now=args.at,
                    ),
                    as_json,
                )
        elif cmd == "show":
            if args.proposal_id:
                _print_output(store.get_proposal(args.proposal_id), as_json)
            elif args.rule_id:
                _print_output(store.show_rule(args.rule_id), as_json)
            else:
                raise MuseLatchError("BAD_TEXT", "请提供 --rule-id 或 --proposal-id。")
        elif cmd == "propose":
            res = store.propose(
                scope=args.scope,
                rule_key=args.rule_key,
                name=args.name,
                raw_text=args.raw_text,
                params=args.params,
                is_temp=args.temp,
                locked=args.locked,
                effective_at=args.effective_at,
                expires_at=args.expires_at,
                source_type=args.source_type,
                source_ref=args.source_ref,
                bound_chat_id=args.bound_chat_id,
                needs_verification=args.needs_verification,
                base_rev=args.base_rev,
                request_id=args.request_id,
            )
            _print_output(res, as_json)
        elif cmd == "withdraw":
            _print_output(
                store.withdraw_proposal(args.proposal_id, reason=args.reason),
                as_json,
            )
        elif cmd == "inbox":
            _print_output(store.pending_inbox(), as_json)
        elif cmd == "challenge":
            if args.operation == "apply_proposal":
                if not args.proposal_id:
                    raise MuseLatchError("BAD_TEXT", "challenge --operation apply_proposal 必须提供 --proposal-id。")
                brev = args.base_rev if args.base_rev is not None else store.status()["ledger_rev"]
                pv = store.preview_put(proposal_id=args.proposal_id, base_rev=brev)
                ch = store.build_approval_challenge(
                    operation="apply_proposal",
                    target_payload={"proposal_id": args.proposal_id, "preview_hash": pv["preview_hash"]},
                )
                ch["preview_hash"] = pv["preview_hash"]
                _print_output(ch, as_json)
            else:
                tp = json.loads(args.target_json) if args.target_json else {}
                _print_output(store.build_approval_challenge(operation=args.operation, target_payload=tp), as_json)
        elif cmd == "preview":
            res = store.preview_put(
                proposal_id=args.proposal_id,
                scope=args.scope,
                rule_key=args.rule_key,
                name=args.name,
                raw_text=args.raw_text,
                params=args.params,
                is_temp=args.temp,
                locked=args.locked,
                effective_at=args.effective_at,
                expires_at=args.expires_at,
                rule_id=args.rule_id,
                replace_existing=args.replace,
                base_rev=args.base_rev,
            )
            _print_output(res, as_json)
        elif cmd == "apply":
            res = store.apply_put(
                base_rev=args.base_rev,
                request_id=args.request_id,
                confirm=args.confirm,
                proposal_id=args.proposal_id,
                scope=args.scope,
                rule_key=args.rule_key,
                name=args.name,
                raw_text=args.raw_text,
                params=args.params,
                is_temp=args.temp,
                locked=args.locked,
                effective_at=args.effective_at,
                expires_at=args.expires_at,
                source_type=args.source_type,
                source_ref=args.source_ref,
                rule_id=args.rule_id,
                replace_existing=args.replace,
                preview_hash=args.preview_hash,
                ack_verification=args.ack_verification,
                approval_receipt=approval_receipt,
            )
            _print_output(res, as_json)
        elif cmd == "pause":
            res = store.set_rule_status(
                rule_id=args.rule_id,
                target_status="archived" if args.archive else "paused",
                base_rev=args.base_rev,
                request_id=args.request_id,
                confirm=args.confirm,
                approval_receipt=approval_receipt,
            )
            _print_output(res, as_json)
        elif cmd == "restore":
            res = store.set_rule_status(
                rule_id=args.rule_id,
                target_status="active",
                base_rev=args.base_rev,
                request_id=args.request_id,
                confirm=args.confirm,
                approval_receipt=approval_receipt,
            )
            _print_output(res, as_json)
        elif cmd == "history":
            _print_output(
                store.history(rule_id=args.rule_id, source_type=args.source_type, limit=args.limit),
                as_json,
            )
        elif cmd == "rollback":
            res = store.rollback_rule(
                rule_id=args.rule_id,
                to_version=args.to_version,
                to_rev=args.to_rev,
                base_rev=args.base_rev,
                request_id=args.request_id,
                confirm=args.confirm,
                approval_receipt=approval_receipt,
            )
            _print_output(res, as_json)
        elif cmd == "effective":
            _print_output(store.effective(args.chat_id, now=args.at), as_json)
        elif cmd == "check":
            if args.demo_exec:
                payload = json.loads(args.payload) if args.payload else {}
                res = ControlledExecutor(store).run_demo_action(
                    chat_id=args.chat_id,
                    stamp=args.stamp,
                    action_name=args.action,
                    payload=payload,
                    now=args.at,
                )
            else:
                res = check_execution(
                    store,
                    chat_id=args.chat_id,
                    stamp=args.stamp,
                    action_name=args.action,
                    now=args.at,
                )
            _print_output(res, as_json)
        elif cmd == "audit":
            if args.audit_cmd == "register":
                _print_output(
                    register_source(
                        store,
                        name=args.name,
                        path=args.path,
                        source_kind=args.kind,
                        scope_hint=args.scope_hint,
                    ),
                    as_json,
                )
            elif args.audit_cmd == "sources":
                _print_output(list_sources(store), as_json)
            else:
                _print_output(
                    scan_pollution(store, root_dir=args.root, cron_manifest=args.cron_manifest),
                    as_json,
                )
        elif cmd == "export":
            prev = None
            prev_path = args.prev_snapshot or (args.out if args.out and Path(args.out).is_file() else None)
            if prev_path:
                pfile = Path(prev_path)
                if pfile.is_file():
                    try:
                        prev = json.loads(pfile.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        prev = None
            snap = export_snapshot(store, prev_snapshot=prev, now=args.at)
            if args.out:
                if snap["incremental"].get("mode") == "unchanged" and prev is not None and not (prev.get("sync_meta") or {}).get("possibly_stale"):
                    sync_res = {
                        "status": "noop_unchanged",
                        "pushed": False,
                        "local_cache_updated": False,
                        "ledger_rev": snap["ledger_rev"],
                        "export_seq": snap["export_seq"],
                        "possibly_stale": False,
                        "cache_path": str(Path(args.out)),
                    }
                else:
                    sync_res = apply_snapshot_to_space_cache(args.out, snap, tz_name=args.tz)
                    sync_res["pushed"] = False
                    sync_res["local_cache_updated"] = True
                _print_output(
                    {
                        "sync": sync_res,
                        "snapshot_meta": {
                            "ledger_rev": snap["ledger_rev"],
                            "export_seq": snap["export_seq"],
                            "generated_at": snap["generated_at"],
                            "snapshot_digest": snap["snapshot_digest"],
                            "content_digest": snap["content_digest"],
                            "incremental": snap["incremental"],
                        },
                    },
                    as_json,
                )
            else:
                _print_output(snap, as_json)
        elif cmd == "backup":
            if args.backup_cmd == "create":
                _print_output(store.backup_create(args.out), as_json)
            elif args.backup_cmd == "verify":
                _print_output(store.backup_verify(args.file), as_json)
            else:
                _print_output(store.backup_restore(args.from_file, confirm=args.confirm), as_json)
        elif cmd == "patrol":
            collectors = []
            events_data = []
            if args.events_file:
                collectors.append(JsonFilePatrolCollector(name="events_file", events_file=args.events_file))
            elif args.events_json:
                events_data = json.loads(args.events_json)
                if not isinstance(events_data, list):
                    raise MuseLatchError("BAD_INPUT", "patrol 事件载荷必须是 JSON 数组。")
            tasks_data = []
            if args.tasks_file:
                collectors.append(JsonFilePatrolCollector(name="tasks_file", tasks_file=args.tasks_file))
            elif args.tasks_json:
                tasks_data = json.loads(args.tasks_json)
                if not isinstance(tasks_data, list):
                    raise MuseLatchError("BAD_INPUT", "patrol 任务载荷必须是 JSON 数组。")
            conversations_data = []
            if args.conversations_file:
                collectors.append(JsonFilePatrolCollector(name="conversations_file", conversations_file=args.conversations_file))
            if args.receipts_file:
                collectors.append(JsonFilePatrolCollector(name="receipts_file", receipts_file=args.receipts_file))
            if args.execution_records_file:
                collectors.append(JsonFilePatrolCollector(name="execution_records_file", execution_records_file=args.execution_records_file))
            if args.collector_heartbeats_file:
                collectors.append(JsonFilePatrolCollector(name="collector_heartbeats_file", collector_heartbeats_file=args.collector_heartbeats_file))
            elif args.conversations_json:
                conversations_data = json.loads(args.conversations_json)
                if not isinstance(conversations_data, list):
                    raise MuseLatchError("BAD_INPUT", "patrol 对话心跳载荷必须是 JSON 数组。")
            res = run_execution_patrol(
                store,
                events=events_data,
                tasks=tasks_data,
                conversations=conversations_data,
                collectors=collectors,
                chat_id=args.chat,
                project_id=args.project,
                activity_level=args.activity,
                has_active_tasks=bool(args.active_tasks),
                stall_timeout_minutes=int(args.stall_timeout_minutes),
                conversation_timeout_minutes=int(args.conversation_timeout_minutes),
                repeat_reminder_minutes=int(args.repeat_reminder_minutes),
                now=args.at,
                state_file=args.state_file,
                enabled=not bool(args.disabled),
            )
            _print_output(res, as_json)
        return 0
    except MuseLatchError as err:
        _print_error(err, as_json)
        return 1
    except Exception as exc:  # pragma: no cover - defensive catch-all
        _print_error(
            MuseLatchError("DB_UNAVAILABLE", f"未预期异常：{exc}"),
            as_json,
        )
        return 1
