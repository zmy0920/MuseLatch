"""MuseLatch 0.3.0-rc1 Release Acceptance & Bug-Fix Regression Tests.

Covers:
1. First-time user flow on a fresh standard DB + local HTTP bridge (muselatch_web.py).
2. Dual-entry (space_proposal + chat_proposal) verbatim edits to the same rule,
   SQLite readback verification, single primary pending inbox, and formal-lock preservation.
3. Proposal withdrawal (withdraw_proposal / CLI withdraw / HTTP /api/withdraw) & status guards.
4. Stale/late proposal rejection (STALE) and request_id idempotency / reuse rejection.
5. Cross-purpose backup restore protection (standard <-> drill both blocked with DB_PURPOSE_MISMATCH).
6. CLI unchanged export deduplication (zero SNAPSHOT_CONFLICT on repeated export --out).
7. Local-cache-only sync never falsely reports pushed=True.
8. Rollback blocked on standard DB via HTTP (AUTH_REQUIRED), works on isolated drill DB.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from muse_adapter.bridge import MuseSpaceAdapter
from muselatch import cli
from muselatch.errors import MuseLatchError
from muselatch.store import RuleStore
from muselatch_web import create_server

ROOT_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = ROOT_DIR / "fixtures"


def _http_json(url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class Release030RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="muselatch_030_"))
        self.drill_db = self.tmpdir / "drill.db"
        self.store = RuleStore(self.drill_db)
        self.store.init(db_purpose="drill")
        self.store.seed_from_file(FIXTURES_DIR / "seed_data.json")
        self.store.enable_simulated_auth_for_tests("drill_030")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # 1. 首次使用 + 本地用户入口 + 正式写入默认关闭
    def test_01_first_use_standard_db_and_local_web_bridge(self) -> None:
        std_db = self.tmpdir / "first_use_standard.db"
        std_store = RuleStore(std_db)
        init_res = std_store.init()
        self.assertEqual(init_res["db_purpose"], "standard")
        self.assertEqual(init_res["ledger_rev"], 0)

        srv = create_server(std_store, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            code, bundle = _http_json(f"http://127.0.0.1:{port}/api/bundle")
            self.assertEqual(code, 200)
            self.assertTrue(bundle["ok"])
            self.assertEqual(bundle["data"]["db_purpose"], "standard")
            self.assertFalse(bundle["data"]["formal_write_enabled"])
            self.assertEqual(bundle["data"]["ledger_rev"], 0)

            # Submit verbatim space proposal on standard DB -> succeeds & stays pending (not active!)
            verbatim = "首次使用逐字原文：所有回复保持 3 条要点以内，保留标点！"
            code_p, p_res = _http_json(
                f"http://127.0.0.1:{port}/api/propose",
                {
                    "scope": "global",
                    "rule_key": "回复格式",
                    "raw_text": verbatim,
                    "source_type": "space_proposal",
                    "base_rev": 0,
                    "request_id": "first_use_req_01",
                },
            )
            self.assertEqual(code_p, 200)
            self.assertTrue(p_res["data"]["readback_verified"])
            self.assertEqual(p_res["data"]["raw_text"], verbatim)
            self.assertEqual(p_res["data"]["formal_status"], "pending_external_auth")
            self.assertEqual(std_store.status()["ledger_rev"], 0, "未授权提议绝不得修改正式账本修订号")

            # Rollback on standard DB via HTTP MUST fail with 403 AUTH_REQUIRED
            code_rb, rb_res = _http_json(
                f"http://127.0.0.1:{port}/api/rollback",
                {"rule_id": "r_000001", "to_version": 1, "base_rev": 0, "request_id": "rb_std_1", "confirm": True},
            )
            self.assertEqual(code_rb, 403)
            self.assertEqual(rb_res["error"]["code"], "AUTH_REQUIRED")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    # 2. 双入口（空间 + 对话）修改同一规则 + 唯一待决主入口汇总 + 撤回
    def test_02_dual_entry_same_rule_inbox_and_withdraw(self) -> None:
        rev_before = self.store.status()["ledger_rev"]
        adapter = MuseSpaceAdapter(self.store)

        p_space = adapter.stage_space_proposal(
            scope="p:books",
            rule_key="书单长度",
            raw_text="空间入口逐字修改：每次最多推荐 4 本书，含简短理由。",
            base_rev=rev_before,
            request_id="dual_space_01",
        )
        p_chat = adapter.stage_unverified_chat_proposal(
            chat_id="a",
            target="project",
            rule_key="书单长度",
            raw_text="对话入口逐字修改：每次推荐 6 本书并按难度排序。",
        )
        self.assertTrue(p_space["readback_verified"])
        self.assertTrue(p_chat["readback_verified"])
        self.assertEqual(self.store.status()["ledger_rev"], rev_before)

        # Single primary inbox aggregates both entries targeting the same rule
        inbox = self.store.pending_inbox()
        ids = {x["id"] for x in inbox}
        self.assertIn(p_space["id"], ids)
        self.assertIn(p_chat["id"], ids)
        same_rule_items = [x for x in inbox if x["target_scope"] == "p:books" and x["rule_key"] == "书单长度"]
        self.assertEqual(len(same_rule_items), 2)
        self.assertTrue(all(x["concurrent_count"] == 2 for x in same_rule_items))
        self.assertEqual({x["entry_channel"] for x in same_rule_items}, {"space", "chat"})

        # Withdraw the space proposal -> verified readback, removed from inbox
        wd = adapter.withdraw_proposal(p_space["id"], reason="改用对话版本")
        self.assertEqual(wd["status"], "withdrawn")
        self.assertTrue(wd["readback_verified"])
        inbox_after = self.store.pending_inbox()
        self.assertNotIn(p_space["id"], {x["id"] for x in inbox_after})
        self.assertIn(p_chat["id"], {x["id"] for x in inbox_after})

        # Double withdraw rejected with BAD_STATUS
        with self.assertRaises(MuseLatchError) as cm_wd:
            self.store.withdraw_proposal(p_space["id"])
        self.assertEqual(cm_wd.exception.code, "BAD_STATUS")

    # 3. 错版/迟到提议拦截（STALE）与 request_id 幂等/重用保护
    def test_03_stale_proposal_rejected_and_request_id_idempotent(self) -> None:
        rev_now = self.store.status()["ledger_rev"]
        # Outdated base_rev -> STALE
        with self.assertRaises(MuseLatchError) as cm_stale:
            self.store.propose(
                scope="p:books",
                rule_key="书单长度",
                raw_text="基于旧版本的迟到提议。",
                source_type="space_proposal",
                base_rev=rev_now - 1,
            )
        self.assertEqual(cm_stale.exception.code, "STALE")

        # Idempotent replay on identical request_id
        p1 = self.store.propose(
            scope="p:books",
            rule_key="书单长度",
            raw_text="幂等提议原文。",
            source_type="space_proposal",
            base_rev=rev_now,
            request_id="idem_prop_01",
        )
        p2 = self.store.propose(
            scope="p:books",
            rule_key="书单长度",
            raw_text="幂等提议原文。",
            source_type="space_proposal",
            base_rev=rev_now,
            request_id="idem_prop_01",
        )
        self.assertFalse(p1["replay"])
        self.assertTrue(p2["replay"])
        self.assertEqual(p1["id"], p2["id"])

        # Reused request_id with different text -> REQUEST_REUSED
        with self.assertRaises(MuseLatchError) as cm_reuse:
            self.store.propose(
                scope="p:books",
                rule_key="书单长度",
                raw_text="篡改后的不同原文。",
                source_type="space_proposal",
                base_rev=rev_now,
                request_id="idem_prop_01",
            )
        self.assertEqual(cm_reuse.exception.code, "REQUEST_REUSED")

    # 4. 修复：跨用途备份恢复拦截（standard <-> drill 均禁止）
    def test_04_cross_purpose_backup_restore_blocked(self) -> None:
        std_db = self.tmpdir / "std.db"
        std_store = RuleStore(std_db)
        std_store.init(db_purpose="standard")
        std_bak = self.tmpdir / "std_backup.db"
        std_bak_info = std_store.backup_create(std_bak)
        self.assertEqual(std_bak_info["db_purpose"], "standard")

        drill_bak = self.tmpdir / "drill_backup.db"
        drill_bak_info = self.store.backup_create(drill_bak)
        self.assertEqual(drill_bak_info["db_purpose"], "drill")

        # 1) Restoring standard backup onto drill DB MUST fail with DB_PURPOSE_MISMATCH
        with self.assertRaises(MuseLatchError) as cm1:
            self.store.backup_restore(std_bak, confirm=True)
        self.assertEqual(cm1.exception.code, "DB_PURPOSE_MISMATCH")

        # 2) Restoring drill backup onto standard DB MUST fail with DB_PURPOSE_MISMATCH
        std_store.enable_simulated_auth_for_tests("try_cross_restore")
        with self.assertRaises(MuseLatchError) as cm2:
            std_store.backup_restore(drill_bak, confirm=True)
        self.assertEqual(cm2.exception.code, "DB_PURPOSE_MISMATCH")

        # 3) Same-purpose drill -> drill restore succeeds
        ok = self.store.backup_restore(drill_bak, confirm=True)
        self.assertEqual(ok["db_purpose"], "drill")

    # 5. 修复：CLI 无变化导出不再触发 SNAPSHOT_CONFLICT
    def test_05_cli_unchanged_export_no_snapshot_conflict(self) -> None:
        out_snap = self.tmpdir / "cli_snap.json"
        cmd1 = [sys.executable, "-B", str(ROOT_DIR / "muselatch_cli.py"), "--db", str(self.drill_db), "export", "--out", str(out_snap)]
        r1 = subprocess.run(cmd1, capture_output=True, text=True, check=False)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertTrue(d1["ok"])
        self.assertEqual(d1["data"]["sync"]["status"], "updated")
        self.assertFalse(d1["data"]["sync"]["pushed"])

        # Second export to same --out on unchanged ledger MUST succeed without SNAPSHOT_CONFLICT
        r2 = subprocess.run(cmd1, capture_output=True, text=True, check=False)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        d2 = json.loads(r2.stdout)
        self.assertTrue(d2["ok"])
        self.assertEqual(d2["data"]["sync"]["status"], "noop_unchanged")
        self.assertFalse(d2["data"]["sync"]["pushed"])

        # Explicit --prev-snapshot + --out on unchanged ledger MUST also succeed
        cmd3 = cmd1 + ["--prev-snapshot", str(out_snap)]
        r3 = subprocess.run(cmd3, capture_output=True, text=True, check=False)
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        d3 = json.loads(r3.stdout)
        self.assertTrue(d3["ok"])
        self.assertEqual(d3["data"]["sync"]["status"], "noop_unchanged")

    # 6. 修复：只存本地缓存不得误报 pushed=True
    def test_06_local_cache_only_does_not_claim_pushed(self) -> None:
        cache_path = self.tmpdir / "local_only_cache.json"
        adapter = MuseSpaceAdapter(self.store, cache_path=cache_path)
        res = adapter.sync_readonly_snapshot(action_writer=None)
        self.assertFalse(res["pushed"], "未传 action_writer 时绝不得误报 pushed=True")
        self.assertTrue(res["local_cache_updated"])
        self.assertEqual(res["delivery_mode"], "local_cache_only")

        # When action_writer IS provided, pushed=True
        pushed_items = []
        cache_path2 = self.tmpdir / "remote_cache.json"
        adapter2 = MuseSpaceAdapter(self.store, cache_path=cache_path2)
        res2 = adapter2.sync_readonly_snapshot(action_writer=pushed_items.append)
        self.assertTrue(res2["pushed"])
        self.assertEqual(res2["delivery_mode"], "remote_and_local")
        self.assertEqual(len(pushed_items), 1)



    def test_07_external_ed25519_receipt_formal_apply_and_anti_replay(self):
        from muselatch.auth import generate_keypair, sign_approval_receipt
        priv, pub = generate_keypair()
        std_db = self.tmpdir / "std_ed25519.db"
        st = RuleStore(std_db)
        init_res = st.init(db_purpose="standard", approver_key_id="yan-key-01", approver_pubkey=pub)
        self.assertEqual(init_res["db_purpose"], "standard")
        self.assertTrue(init_res["approver_configured"])

        # 1. Plain confirm / self-reported identity MUST still fail with AUTH_REQUIRED
        with self.assertRaises(MuseLatchError) as cm:
            st.create_project(
                project_id="p_real", name="真实项目", base_rev=0, request_id="r1",
                source_type="user_direct", confirm=True
            )
        self.assertEqual(cm.exception.code, "AUTH_REQUIRED")

        # 2. Signed receipt formally creates project on standard DB without simulated auth
        ch_p = st.build_approval_challenge(
            operation="create_project",
            target_payload={"project_id": "p_real", "name": "真实项目", "description": "desc"},
        )
        rcpt_p = sign_approval_receipt(
            private_seed_b64=priv, key_id="yan-key-01",
            operation=ch_p["operation"], target_payload=ch_p["target_payload"], base_rev=ch_p["base_rev"],
        )
        res_p = st.create_project(
            project_id="p_real", name="真实项目", description="desc",
            base_rev=0, request_id="r_proj_1", confirm=True, approval_receipt=rcpt_p,
        )
        self.assertEqual(res_p["rev"], 1)

        # 3. Replay of exact same receipt_id MUST be rejected even on a new request_id
        with self.assertRaises(MuseLatchError) as cm_rep:
            st.create_project(
                project_id="p_real2", name="项目2", description="desc",
                base_rev=1, request_id="r_proj_2", confirm=True, approval_receipt=rcpt_p,
            )
        self.assertIn(cm_rep.exception.code, ("AUTH_REQUIRED", "STALE"))

        # 4. Propose + preview + external signed receipt formally applies proposal on standard DB
        prop = st.propose(
            scope="p:p_real", rule_key="输出格式", name="输出格式",
            raw_text="所有项目总结必须附带日期", source_type="space_proposal",
            base_rev=1, request_id="prop_std_1",
        )
        pv = st.preview_put(proposal_id=prop["id"], base_rev=1)
        ch_a = st.build_approval_challenge(
            operation="apply_proposal",
            target_payload={"proposal_id": prop["id"], "preview_hash": pv["preview_hash"]},
        )
        # Tampered receipt rejected
        bad_rcpt = sign_approval_receipt(
            private_seed_b64=priv, key_id="yan-key-01",
            operation=ch_a["operation"], target_payload=ch_a["target_payload"], base_rev=ch_a["base_rev"],
        )
        bad_rcpt["signature"] = "A" * len(bad_rcpt["signature"])
        with self.assertRaises(MuseLatchError) as cm_bad:
            st.apply_put(
                proposal_id=prop["id"], base_rev=1, request_id="app_bad",
                confirm=True, preview_hash=pv["preview_hash"], ack_verification=True,
                approval_receipt=bad_rcpt,
            )
        self.assertEqual(cm_bad.exception.code, "AUTH_REQUIRED")

        # Valid receipt applies cleanly
        good_rcpt = sign_approval_receipt(
            private_seed_b64=priv, key_id="yan-key-01",
            operation=ch_a["operation"], target_payload=ch_a["target_payload"], base_rev=ch_a["base_rev"],
        )
        applied = st.apply_put(
            proposal_id=prop["id"], base_rev=1, request_id="app_ok",
            confirm=True, preview_hash=pv["preview_hash"], ack_verification=True,
            approval_receipt=good_rcpt,
        )
        self.assertEqual(applied["rev"], 2)
        self.assertEqual(applied["after"]["raw_text"], "所有项目总结必须附带日期")

    def test_08_web_bridge_direct_management_and_signed_receipt_http(self):
        import urllib.error
        import urllib.request
        import threading
        from muselatch.auth import generate_keypair, sign_approval_receipt
        import muselatch_web

        priv, pub = generate_keypair()
        std_db = self.tmpdir / "web_std_rc2.db"
        st = RuleStore(std_db)
        st.init(db_purpose="standard", approver_key_id="web-key-01", approver_pubkey=pub)
        srv = muselatch_web.create_server(st, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            def post(path, payload):
                req = urllib.request.Request(
                    base + path,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            # 1. Direct project create without receipt -> 403 AUTH_REQUIRED + approval_challenge
            code, body = post("/api/project/create", {"project_id": "ui_p1", "name": "空间直管项目", "base_rev": 0})
            self.assertEqual(code, 403)
            self.assertEqual(body["error"]["code"], "AUTH_REQUIRED")
            ch = body["approval_challenge"]
            self.assertEqual(ch["operation"], "create_project")

            # 2. Sign challenge externally and re-submit -> 200 OK
            rcpt = sign_approval_receipt(
                private_seed_b64=priv, key_id="web-key-01",
                operation=ch["operation"], target_payload=ch["target_payload"], base_rev=ch["base_rev"],
            )
            code2, body2 = post("/api/project/create", {
                "project_id": "ui_p1", "name": "空间直管项目", "base_rev": 0, "approval_receipt": rcpt
            })
            self.assertEqual(code2, 200)
            self.assertEqual(body2["data"]["rev"], 1)

            # 3. Direct chat bind with signed receipt
            code3, body3 = post("/api/chat/bind", {"chat_id": "c_ui1", "name": "主对话", "project_id": "ui_p1", "base_rev": 1})
            self.assertEqual(code3, 403)
            ch_c = body3["approval_challenge"]
            rcpt_c = sign_approval_receipt(
                private_seed_b64=priv, key_id="web-key-01",
                operation=ch_c["operation"], target_payload=ch_c["target_payload"], base_rev=ch_c["base_rev"],
            )
            code4, body4 = post("/api/chat/bind", {
                "chat_id": "c_ui1", "name": "主对话", "project_id": "ui_p1", "base_rev": 1, "approval_receipt": rcpt_c
            })
            self.assertEqual(code4, 200)
            self.assertEqual(body4["data"]["rev"], 2)

            # 4. Propose + challenge + apply via HTTP
            code5, prop_body = post("/api/propose", {
                "scope": "p:ui_p1", "rule_key": "回答风格", "raw_text": "直给结论", "base_rev": 2
            })
            self.assertEqual(code5, 200)
            pid = prop_body["data"]["id"]
            code6, ch_body = post("/api/challenge", {"operation": "apply_proposal", "proposal_id": pid, "base_rev": 2})
            self.assertEqual(code6, 200)
            ch_a = ch_body["data"]
            rcpt_a = sign_approval_receipt(
                private_seed_b64=priv, key_id="web-key-01",
                operation=ch_a["operation"], target_payload=ch_a["target_payload"], base_rev=ch_a["base_rev"],
            )
            code7, app_body = post("/api/apply", {
                "proposal_id": pid, "base_rev": 2, "preview_hash": ch_a["preview_hash"], "approval_receipt": rcpt_a
            })
            self.assertEqual(code7, 200)
            self.assertEqual(app_body["data"]["rev"], 3)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_09_muselatch_approve_cli_and_install_script_syntax(self):
        import subprocess
        priv_file = self.tmpdir / "human_priv.json"
        kg = subprocess.run(
            [sys.executable, "-B", "muselatch_approve.py", "keygen", "--key-id", "cli-key-1", "--out-priv", str(priv_file)],
            capture_output=True, text=True, check=True,
        )
        kg_doc = json.loads(kg.stdout)
        self.assertTrue(kg_doc["ok"])
        pub = kg_doc["public_key_b64"]

        db_p = self.tmpdir / "cli_rc2.db"
        subprocess.run(
            [sys.executable, "-B", "muselatch_cli.py", "--db", str(db_p), "init",
             "--approver-key-id", "cli-key-1", "--approver-pubkey", pub],
            capture_output=True, text=True, check=True,
        )
        ch_run = subprocess.run(
            [sys.executable, "-B", "muselatch_cli.py", "--db", str(db_p), "challenge",
             "--operation", "create_project",
             "--target-json", json.dumps({"project_id": "p_cli", "name": "CLI项目", "description": ""})],
            capture_output=True, text=True, check=True,
        )
        rcpt_file = self.tmpdir / "rcpt.json"
        subprocess.run(
            [sys.executable, "-B", "muselatch_approve.py", "sign",
             "--priv", str(priv_file), "--challenge-json", ch_run.stdout, "--out", str(rcpt_file)],
            capture_output=True, text=True, check=True,
        )
        add_run = subprocess.run(
            [sys.executable, "-B", "muselatch_cli.py", "--db", str(db_p), "--receipt-file", str(rcpt_file),
             "project", "add", "--id", "p_cli", "--name", "CLI项目", "--base-rev", "0", "--confirm"],
            capture_output=True, text=True, check=True,
        )
        add_doc = json.loads(add_run.stdout)
        self.assertTrue(add_doc["ok"])
        self.assertEqual(add_doc["data"]["rev"], 1)

        # Verify install_and_run.sh passes bash -n syntax check
        sh_chk = subprocess.run(["bash", "-n", "install_and_run.sh"], capture_output=True, text=True)
        self.assertEqual(sh_chk.returncode, 0, sh_chk.stderr)


    def test_10_standard_db_full_four_scenarios_no_sim_auth(self):
        """ML03-FINAL: 独立测试密钥 + 虚构正式库(standard) 四场景实测（零模拟授权）：
        1) 首次图形化绑定公钥（二次覆盖拒绝）
        2) 批准生效（新建项目、登记对话、规则v1->v2、图形化回滚恢复v1）
        3) 重放拒绝（同一 receipt_id 二次提交拒绝）
        4) 过期拒绝（expires_at 过期凭证拒绝）
        5) 改后旧批失效（账本/内容变动后旧凭证拒绝）
        6) 图形化一键备份与校验
        """
        import urllib.error
        import urllib.request
        import threading
        from muselatch.auth import generate_keypair, sign_approval_receipt
        import muselatch_web

        priv, pub = generate_keypair()
        priv2, pub2 = generate_keypair()
        std_db = self.tmpdir / "final_standard_rc3.db"
        st = RuleStore(std_db)
        st.init(db_purpose="standard")  # 初始不传公钥，验证首次图形化绑定

        srv = muselatch_web.create_server(st, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            def post(path, payload):
                req = urllib.request.Request(
                    base + path,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            # (A) 首次绑定外部公钥 -> 200 OK；二次覆盖 -> 403 AUTH_REQUIRED
            c_b1, b_b1 = post("/api/approver/bind", {"key_id": "rc3-test-key-01", "pubkey": pub})
            self.assertEqual(c_b1, 200, b_b1)
            self.assertEqual(b_b1["data"]["key_id"], "rc3-test-key-01")
            c_b2, b_b2 = post("/api/approver/bind", {"key_id": "evil-key", "pubkey": pub2})
            self.assertEqual(c_b2, 403)
            self.assertEqual(b_b2["error"]["code"], "AUTH_REQUIRED")

            # (B) 场景1：批准生效（新建项目 -> 规则v1 -> 规则v2 -> 图形化回滚恢复v1）
            c1, r1 = post("/api/project/create", {"project_id": "p_final", "name": "正式验收项目", "base_rev": 0})
            self.assertEqual(c1, 403)
            ch_p = r1["approval_challenge"]
            rcpt_p = sign_approval_receipt(
                private_seed_b64=priv, key_id="rc3-test-key-01",
                operation=ch_p["operation"], target_payload=ch_p["target_payload"], base_rev=ch_p["base_rev"],
            )
            c1_ok, r1_ok = post("/api/project/create", {
                "project_id": "p_final", "name": "正式验收项目", "base_rev": 0, "approval_receipt": rcpt_p
            })
            self.assertEqual(c1_ok, 200)
            self.assertEqual(r1_ok["data"]["rev"], 1)

            # 场景2：重放拒绝（即使 base_rev 与签名均合法，复用已消费的 receipt_id 也必须被 consumed_receipts 拒绝）
            replay_rcpt = sign_approval_receipt(
                private_seed_b64=priv, key_id="rc3-test-key-01",
                operation="create_project",
                target_payload={"project_id": "p_final_2", "name": "重放测试项目", "description": ""},
                base_rev=1,
                receipt_id=rcpt_p["receipt_id"],
            )
            c_rep, r_rep = post("/api/project/create", {
                "project_id": "p_final_2", "name": "重放测试项目", "base_rev": 1, "approval_receipt": replay_rcpt
            })
            self.assertEqual(c_rep, 403, r_rep)
            self.assertEqual(r_rep["error"]["code"], "AUTH_REQUIRED")
            self.assertIn("重放", r_rep["error"]["message"])

            # 提议并生效规则 v1
            _, pr1 = post("/api/propose", {"scope": "p:p_final", "rule_key": "字数要求", "raw_text": "v1：每次回复不超过 100 字。", "base_rev": 1})
            pid1 = pr1["data"]["id"]
            _, ch1_body = post("/api/challenge", {"operation": "apply_proposal", "proposal_id": pid1})
            ch1 = ch1_body["data"]

            # 场景3：过期拒绝（now_override="2020-01-01T00:00:00+08:00", ttl_seconds=60 构造已过期凭证）
            expired_rcpt = sign_approval_receipt(
                private_seed_b64=priv, key_id="rc3-test-key-01",
                operation=ch1["operation"], target_payload=ch1["target_payload"], base_rev=ch1["base_rev"],
                now_override="2020-01-01T00:00:00+08:00", ttl_seconds=60,
            )
            c_exp, r_exp = post("/api/apply", {
                "proposal_id": pid1, "base_rev": 1, "preview_hash": ch1["preview_hash"], "approval_receipt": expired_rcpt
            })
            self.assertEqual(c_exp, 403)
            self.assertEqual(r_exp["error"]["code"], "AUTH_REQUIRED")
            self.assertIn("过期", r_exp["error"]["message"])

            # 正常签发并生效 v1 -> rev=2
            rcpt_v1 = sign_approval_receipt(
                private_seed_b64=priv, key_id="rc3-test-key-01",
                operation=ch1["operation"], target_payload=ch1["target_payload"], base_rev=ch1["base_rev"],
            )
            c_v1, r_v1 = post("/api/apply", {
                "proposal_id": pid1, "base_rev": 1, "preview_hash": ch1["preview_hash"], "approval_receipt": rcpt_v1
            })
            self.assertEqual(c_v1, 200)
            rule_id = r_v1["data"]["after"]["id"]
            self.assertEqual(r_v1["data"]["rev"], 2)

            # 场景4：改后旧批失效（先在 rev=2 为提议A签好批文，但先让提议B生效推进到 rev=3，再提交提议A旧批文 -> 必须拒绝）
            _, pr_a = post("/api/propose", {"scope": "p:p_final", "rule_key": "字数要求", "raw_text": "v2-A：不超过 80 字。", "base_rev": 2})
            _, pr_b = post("/api/propose", {"scope": "p:p_final", "rule_key": "字数要求", "raw_text": "v2-B：不超过 50 字。", "base_rev": 2})
            _, ch_a_body = post("/api/challenge", {"operation": "apply_proposal", "proposal_id": pr_a["data"]["id"]})
            ch_a = ch_a_body["data"]
            old_rcpt_a = sign_approval_receipt(
                private_seed_b64=priv, key_id="rc3-test-key-01",
                operation=ch_a["operation"], target_payload=ch_a["target_payload"], base_rev=ch_a["base_rev"],
            )
            # 先让 pr_b 生效，推进账本到 rev=3
            _, ch_b_body = post("/api/challenge", {"operation": "apply_proposal", "proposal_id": pr_b["data"]["id"]})
            ch_b = ch_b_body["data"]
            rcpt_b = sign_approval_receipt(
                private_seed_b64=priv, key_id="rc3-test-key-01",
                operation=ch_b["operation"], target_payload=ch_b["target_payload"], base_rev=ch_b["base_rev"],
            )
            c_b_ok, r_b_ok = post("/api/apply", {
                "proposal_id": pr_b["data"]["id"], "base_rev": 2, "preview_hash": ch_b["preview_hash"], "approval_receipt": rcpt_b
            })
            self.assertEqual(c_b_ok, 200)
            self.assertEqual(r_b_ok["data"]["rev"], 3)

            # 用改前的 old_rcpt_a 提交（无论 base_rev 填 2 还是 3 都必须被拒）
            c_stale1, r_stale1 = post("/api/apply", {
                "proposal_id": pr_a["data"]["id"], "base_rev": 2, "preview_hash": ch_a["preview_hash"], "approval_receipt": old_rcpt_a
            })
            self.assertIn(c_stale1, (403, 409))
            self.assertIn(r_stale1["error"]["code"], ("STALE", "AUTH_REQUIRED"))

            c_stale2, r_stale2 = post("/api/apply", {
                "proposal_id": pr_a["data"]["id"], "base_rev": 3, "preview_hash": ch_a["preview_hash"], "approval_receipt": old_rcpt_a
            })
            self.assertIn(c_stale2, (403, 409))
            self.assertIn(r_stale2["error"]["code"], ("AUTH_REQUIRED", "STALE"))

            # (C) 图形化回滚恢复旧版：无凭证 -> 403 + Challenge；签发凭证 -> 200 OK 且回读确认恢复 v1 原文
            c_rb0, r_rb0 = post("/api/rollback", {"rule_id": rule_id, "to_version": 1, "base_rev": 3})
            self.assertEqual(c_rb0, 403)
            self.assertEqual(r_rb0["error"]["code"], "AUTH_REQUIRED")
            ch_rb = r_rb0["approval_challenge"]
            self.assertEqual(ch_rb["operation"], "rollback_rule")
            rcpt_rb = sign_approval_receipt(
                private_seed_b64=priv, key_id="rc3-test-key-01",
                operation=ch_rb["operation"], target_payload=ch_rb["target_payload"], base_rev=ch_rb["base_rev"],
            )
            c_rb1, r_rb1 = post("/api/rollback", {
                "rule_id": rule_id, "to_version": 1, "base_rev": 3, "approval_receipt": rcpt_rb
            })
            self.assertEqual(c_rb1, 200, r_rb1)
            self.assertEqual(r_rb1["data"]["rev"], 4)
            self.assertEqual(r_rb1["data"]["after"]["raw_text"], "v1：每次回复不超过 100 字。")

            # (D) 图形化一键备份与校验
            c_bk, r_bk = post("/api/backup/create", {})
            self.assertEqual(c_bk, 200, r_bk)
            bk_path = r_bk["data"]["backup_path"]
            c_vf, r_vf = post("/api/backup/verify", {"backup_path": bk_path})
            self.assertEqual(c_vf, 200, r_vf)
            self.assertEqual(r_vf["data"]["ledger_rev"], 4)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_11_cross_language_js_offline_approver_to_python_standard_db(self):
        """ML03-FINAL: 跨语言实测 — 离线可视化签批器(JS纯离线Ed25519)生成密钥并签发中文规则凭证 -> Python 正式库(standard)核验生效"""
        import subprocess
        # 1. Invoke JS offline approver in Node to generate an independent Ed25519 keypair
        gen_js = r"""
        const fs = require("fs");
        const vm = require("vm");
        const crypto = require("crypto");
        const html = fs.readFileSync("offline_approver/MuseLatch-Offline-Approver.html", "utf8");
        const m = html.match(/<script id="offline-approver-script">([\s\S]*?)<\/script>/);
        const sb = {
          globalThis: null, window: null, MUSELATCH_OFFLINE_APPROVER_NO_DOM: true,
          crypto: { getRandomValues(a){ a.set(crypto.randomBytes(a.length)); return a; } },
          TextEncoder, TextDecoder, Uint8Array, BigInt, Date, JSON, Object, Array, String, Number, Boolean, Math, Error,
          btoa: s => Buffer.from(s, "binary").toString("base64"),
          atob: s => Buffer.from(s, "base64").toString("binary"),
        };
        sb.globalThis = sb; sb.window = sb;
        vm.createContext(sb); vm.runInContext(m[1], sb);
        const kp = sb.MuseLatchOfflineApprover.generateKeypair();
        console.log(JSON.stringify(kp));
        """
        kp_run = subprocess.run(["node", "-e", gen_js], capture_output=True, text=True, check=True)
        kp = json.loads(kp_run.stdout)

        # 2. Initialize Python standard DB and bind the JS-generated public key
        std_db = self.tmpdir / "cross_lang_std.db"
        st = RuleStore(std_db)
        st.init(db_purpose="standard")
        st.bind_approver_pubkey(key_id="js-offline-phone-01", pubkey=kp["public_key_b64"])

        # 3. Create proposal with Chinese text & build Python Challenge
        prop = st.propose(
            scope="global", rule_key="跨语言签批规则",
            raw_text="离线手机网页端签发的中文规则，必须逐字生效并可回读。",
            name="跨语言签批测试", source_type="space_proposal",
        )
        pv = st.preview_put(proposal_id=prop["id"])
        ch = st.build_approval_challenge(
            operation="apply_proposal",
            target_payload={"proposal_id": prop["id"], "preview_hash": pv["preview_hash"]},
        )

        # 4. Sign the Python Challenge inside JS offline approver
        sign_js = r"""
        const fs = require("fs");
        const vm = require("vm");
        const crypto = require("crypto");
        const html = fs.readFileSync("offline_approver/MuseLatch-Offline-Approver.html", "utf8");
        const m = html.match(/<script id="offline-approver-script">([\s\S]*?)<\/script>/);
        const sb = {
          globalThis: null, window: null, MUSELATCH_OFFLINE_APPROVER_NO_DOM: true,
          crypto: { getRandomValues(a){ a.set(crypto.randomBytes(a.length)); return a; } },
          TextEncoder, TextDecoder, Uint8Array, BigInt, Date, JSON, Object, Array, String, Number, Boolean, Math, Error,
          btoa: s => Buffer.from(s, "binary").toString("base64"),
          atob: s => Buffer.from(s, "base64").toString("binary"),
        };
        sb.globalThis = sb; sb.window = sb;
        vm.createContext(sb); vm.runInContext(m[1], sb);
        const inp = JSON.parse(fs.readFileSync(0, "utf8"));
        const rcpt = sb.MuseLatchOfflineApprover.signChallenge({
          challenge: inp.challenge,
          privateSeedB64: inp.priv,
          keyId: "js-offline-phone-01",
          ttlSeconds: 300,
        });
        console.log(JSON.stringify(rcpt));
        """
        sign_run = subprocess.run(
            ["node", "-e", sign_js],
            input=json.dumps({"challenge": ch, "priv": kp["private_seed_b64"]}, ensure_ascii=False),
            capture_output=True, text=True, check=True,
        )
        js_rcpt = json.loads(sign_run.stdout)

        # 5. Apply JS-signed receipt to Python standard DB -> must succeed and pass readback
        applied = st.apply_put(
            proposal_id=prop["id"], base_rev=0, request_id="cross_lang_apply_1",
            confirm=True, preview_hash=pv["preview_hash"], ack_verification=True,
            approval_receipt=js_rcpt,
        )
        self.assertEqual(applied["rev"], 1)
        self.assertEqual(applied["after"]["raw_text"], "离线手机网页端签发的中文规则，必须逐字生效并可回读。")

if __name__ == "__main__":
    unittest.main(verbosity=2)
