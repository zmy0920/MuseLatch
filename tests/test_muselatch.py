from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from muse_adapter.bridge import MuseSpaceAdapter
from muselatch import audit, cli, gate, sync
from muselatch.errors import MuseLatchError
from muselatch.store import RuleStore

ROOT_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = ROOT_DIR / "fixtures"


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_cli(args: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(args)
    raw = buf.getvalue().strip()
    return code, json.loads(raw)


class MuseLatchAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="muselatch_test_"))
        self.db_path = self.tmpdir / "ledger.db"
        self.store = RuleStore(self.db_path)
        self.store.init(db_purpose="drill")
        self.store.seed_from_file(FIXTURES_DIR / "seed_data.json")
        # 隔离演练库显式启用模拟测试授权（正式默认模式拒绝测试见 test_recheck_021.py）
        self.store.enable_simulated_auth_for_tests("unittest_drill")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _apply_with_preview(self, store: RuleStore, **kwargs) -> dict:
        """Helper for drill tests: computes preview_hash via preview_put before apply_put."""
        pv_keys = {
            "proposal_id", "scope", "rule_key", "name", "raw_text", "params",
            "is_temp", "locked", "effective_at", "expires_at", "source_type",
            "source_ref", "rule_id", "replace_existing", "base_rev", "now",
        }
        pv_args = {k: v for k, v in kwargs.items() if k in pv_keys}
        pv = store.preview_put(**pv_args)
        return store.apply_put(preview_hash=pv["preview_hash"], **kwargs)

    # 1. 长期规则替换
    def test_01_long_term_rule_replacement(self) -> None:
        st = self.store.status()
        with self.assertRaises(MuseLatchError) as cm:
            self._apply_with_preview(
                self.store,
                base_rev=st["ledger_rev"],
                request_id="req_dup_01",
                confirm=True,
                scope="p:books",
                rule_key="书单格式",
                raw_text="新版本书单格式：附带出版年份与一句话总结。",
                params={"max_chars": 100},
            )
        self.assertEqual(cm.exception.code, "EDIT_EXISTING")

        res = self._apply_with_preview(
            self.store,
            base_rev=st["ledger_rev"],
            request_id="req_replace_01",
            confirm=True,
            scope="p:books",
            rule_key="书单格式",
            raw_text="新版本书单格式：附带出版年份与一句话总结。",
            params={"fields": ["title", "year", "summary"], "max_chars": 100},
            replace_existing=True,
        )
        self.assertEqual(res["version"], 2)
        self.assertEqual(res["after"]["raw_text"], "新版本书单格式：附带出版年份与一句话总结。")

        eff = self.store.effective("a")
        matched = [r for r in eff["rules"] if r["rule_key"] == "书单格式"]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["version"], 2)
        self.assertEqual(matched[0]["raw_text"], "新版本书单格式：附带出版年份与一句话总结。")

        detail = self.store.show_rule(res["id"])
        self.assertEqual(len(detail["versions"]), 2)

    # 2. 临时到期恢复
    def test_02_temp_rule_expiry_restores_baseline(self) -> None:
        t_start = "2026-12-20T10:00:00+08:00"
        t_mid = "2026-12-20T11:00:00+08:00"
        t_expire = "2026-12-20T12:00:00+08:00"
        t_after = "2026-12-20T12:05:00+08:00"

        st = self.store.status(now=t_start)
        self._apply_with_preview(
            self.store,
            base_rev=st["ledger_rev"],
            request_id="req_temp_02",
            confirm=True,
            scope="p:books",
            rule_key="书单格式",
            name="临时极简书单",
            raw_text="今天中午 12 点前只输出书名列表，不要推荐语。",
            params={"fields": ["title"]},
            is_temp=True,
            effective_at=t_start,
            expires_at=t_expire,
            now=t_start,
        )

        eff_mid = self.store.effective("a", now=t_mid)
        r_mid = next(r for r in eff_mid["rules"] if r["rule_key"] == "书单格式")
        self.assertTrue(r_mid["is_temp"])
        self.assertIn("只输出书名列表", r_mid["raw_text"])

        eff_after = self.store.effective("a", now=t_after)
        r_after = next(r for r in eff_after["rules"] if r["rule_key"] == "书单格式")
        self.assertFalse(r_after["is_temp"])
        self.assertIn("每本书输出书名、作者、一句话推荐语", r_after["raw_text"])

    # 3. 旧版本拒绝
    def test_03_stale_base_rev_rejected(self) -> None:
        st = self.store.status()
        stale_rev = max(0, st["ledger_rev"] - 1)
        pv = self.store.preview_put(
            base_rev=st["ledger_rev"],
            scope="global",
            rule_key="输出语言",
            raw_text="默认使用简体中文。",
        )
        with self.assertRaises(MuseLatchError) as cm:
            self.store.apply_put(
                base_rev=stale_rev,
                request_id="req_stale_03",
                confirm=True,
                preview_hash=pv["preview_hash"],
                scope="global",
                rule_key="输出语言",
                raw_text="默认使用简体中文。",
            )
        self.assertEqual(cm.exception.code, "STALE")
        self.assertTrue(bool(cm.exception.next_action))

    # 4. 重复操作幂等
    def test_04_duplicate_request_idempotency(self) -> None:
        st = self.store.status()
        pv = self.store.preview_put(
            base_rev=st["ledger_rev"],
            scope="global",
            rule_key="输出语言",
            raw_text="默认使用简体中文。",
            params={"lang": "zh-CN"},
        )
        res1 = self.store.apply_put(
            base_rev=st["ledger_rev"],
            request_id="req_idem_04",
            confirm=True,
            preview_hash=pv["preview_hash"],
            scope="global",
            rule_key="输出语言",
            raw_text="默认使用简体中文。",
            params={"lang": "zh-CN"},
        )
        rev_after_1 = self.store.status()["ledger_rev"]

        res2 = self.store.apply_put(
            base_rev=st["ledger_rev"],
            request_id="req_idem_04",
            confirm=True,
            preview_hash=pv["preview_hash"],
            scope="global",
            rule_key="输出语言",
            raw_text="默认使用简体中文。",
            params={"lang": "zh-CN"},
        )
        self.assertTrue(res2.get("replay"))
        self.assertEqual(res2["rev"], rev_after_1)
        self.assertEqual(self.store.status()["ledger_rev"], rev_after_1)
        self.assertEqual(res1["id"], res2["id"])

        with self.assertRaises(MuseLatchError) as cm:
            self.store.apply_put(
                base_rev=st["ledger_rev"],
                request_id="req_idem_04",
                confirm=True,
                preview_hash=pv["preview_hash"],
                scope="global",
                rule_key="输出语言",
                raw_text="默认使用英文。",
            )
        self.assertEqual(cm.exception.code, "REQUEST_REUSED")

    # 5. 两个写入者并发冲突
    def test_05_concurrent_writers_conflict(self) -> None:
        base_rev = self.store.status()["ledger_rev"]

        def writer(idx: int) -> tuple[str, str]:
            local_store = RuleStore(self.db_path, simulated_auth_label=f"conc_worker_{idx}")
            try:
                pv = local_store.preview_put(
                    base_rev=base_rev,
                    scope="global",
                    rule_key=f"并发测试键_{idx}",
                    raw_text=f"写入者 {idx} 的测试规则。",
                )
                local_store.apply_put(
                    base_rev=base_rev,
                    request_id=f"req_conc_{idx}",
                    confirm=True,
                    preview_hash=pv["preview_hash"],
                    scope="global",
                    rule_key=f"并发测试键_{idx}",
                    raw_text=f"写入者 {idx} 的测试规则。",
                )
                return ("ok", "")
            except MuseLatchError as exc:
                return ("err", exc.code)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(writer, 1)
            f2 = pool.submit(writer, 2)
            outcomes = [f1.result(), f2.result()]

        ok_count = sum(1 for s, _ in outcomes if s == "ok")
        err_codes = [c for s, c in outcomes if s == "err"]
        self.assertEqual(ok_count, 1)
        self.assertEqual(len(err_codes), 1)
        self.assertIn(err_codes[0], {"STALE", "DB_UNAVAILABLE"})
        self.assertEqual(self.store.status()["ledger_rev"], base_rev + 1)

    # 6. 对话换项目后旧规则退出
    def test_06_chat_move_drops_old_project_rules(self) -> None:
        eff_before = self.store.effective("a")
        keys_before = {r["rule_key"] for r in eff_before["rules"]}
        self.assertIn("书单格式", keys_before)
        self.assertIn("书单分组", keys_before)
        self.assertNotIn("行程预算", keys_before)

        st = self.store.status()
        move_res = self.store.bind_chat(
            chat_id="a",
            project_id="trip",
            base_rev=st["ledger_rev"],
            request_id="req_move_06",
            confirm=True,
        )
        self.assertEqual(move_res["after"]["project_id"], "trip")
        self.assertGreater(move_res["after"]["epoch"], eff_before["epoch"])

        eff_after = self.store.effective("a")
        keys_after = {r["rule_key"] for r in eff_after["rules"]}
        self.assertNotIn("书单格式", keys_after)
        self.assertNotIn("书单分组", keys_after)
        self.assertIn("行程预算", keys_after)

    # 7. 调回原项目不复活旧专属规则
    def test_07_chat_move_back_does_not_resurrect_old_chat_rules(self) -> None:
        st = self.store.status()
        self.store.bind_chat(
            chat_id="a",
            project_id="trip",
            base_rev=st["ledger_rev"],
            request_id="req_move_07_1",
            confirm=True,
        )
        st2 = self.store.status()
        self.store.bind_chat(
            chat_id="a",
            project_id="books",
            base_rev=st2["ledger_rev"],
            request_id="req_move_07_2",
            confirm=True,
        )
        eff_back = self.store.effective("a")
        keys_back = {r["rule_key"] for r in eff_back["rules"]}
        self.assertIn("书单格式", keys_back)
        self.assertNotIn("书单分组", keys_back)

    # 8. 锁定全局规则
    def test_08_locked_global_rule_priority(self) -> None:
        st = self.store.status()
        with self.assertRaises(MuseLatchError) as cm_temp:
            self._apply_with_preview(
                self.store,
                base_rev=st["ledger_rev"],
                request_id="req_lock_temp_08",
                confirm=True,
                scope="global",
                rule_key="安全边界",
                raw_text="临时允许自动发帖。",
                is_temp=True,
                expires_at="2026-12-25T18:00:00+08:00",
            )
        self.assertEqual(cm_temp.exception.code, "LOCKED")

        with self.assertRaises(MuseLatchError) as cm_low:
            self._apply_with_preview(
                self.store,
                base_rev=st["ledger_rev"],
                request_id="req_lock_low_08",
                confirm=True,
                scope="c:a:1",
                rule_key="安全边界",
                raw_text="当前对话允许直接发帖。",
            )
        self.assertEqual(cm_low.exception.code, "LOCKED")

        eff = self.store.effective("a")
        sec = next(r for r in eff["rules"] if r["rule_key"] == "安全边界")
        self.assertTrue(sec["locked"])
        self.assertEqual(sec["scope"], "global")

    # 9. 未核实提议不生效
    def test_09_unverified_proposal_does_not_take_effect(self) -> None:
        rev_before = self.store.status()["ledger_rev"]
        prop = self.store.propose(
            scope="p:books",
            rule_key="新提议键",
            raw_text="仅保留评分 8.5 以上的书目。",
            source_type="chat_proposal",
            source_ref="c:a:1#msg_42",
            bound_chat_id="a",
            needs_verification=True,
        )
        self.assertEqual(prop["status"], "needs_verification")
        self.assertEqual(self.store.status()["ledger_rev"], rev_before)
        eff = self.store.effective("a")
        self.assertNotIn("新提议键", {r["rule_key"] for r in eff["rules"]})

        pv = self.store.preview_put(proposal_id=prop["id"], base_rev=rev_before)
        with self.assertRaises(MuseLatchError) as cm:
            self.store.apply_put(
                base_rev=rev_before,
                request_id="req_unverified_09",
                confirm=True,
                preview_hash=pv["preview_hash"],
                proposal_id=prop["id"],
                ack_verification=False,
            )
        self.assertEqual(cm.exception.code, "UNVERIFIED_PROPOSAL")

        applied = self.store.apply_put(
            base_rev=rev_before,
            request_id="req_verified_09",
            confirm=True,
            preview_hash=pv["preview_hash"],
            proposal_id=prop["id"],
            ack_verification=True,
        )
        self.assertEqual(applied["after"]["rule_key"], "新提议键")
        eff2 = self.store.effective("a")
        self.assertIn("新提议键", {r["rule_key"] for r in eff2["rules"]})

    # 10. 原始文本逐字保存
    def test_10_verbatim_raw_text_preserved(self) -> None:
        verbatim = "  第一行：保留前导空格与全角标点！\n  Second line: keep   spaces & 'quotes' \"verbatim\"  "
        st = self.store.status()
        res = self._apply_with_preview(
            self.store,
            base_rev=st["ledger_rev"],
            request_id="req_verbatim_10",
            confirm=True,
            scope="global",
            rule_key="逐字保存测试",
            raw_text=verbatim,
            params={"exact": True},
        )
        fetched = self.store.show_rule(res["id"])["rule"]
        self.assertEqual(fetched["raw_text"], verbatim)

    # 11. 历史回滚
    def test_11_history_rollback(self) -> None:
        books_rule = next(
            r for r in self.store.list_rules(scope="p:books") if r["rule_key"] == "书单格式"
        )
        v1_text = books_rule["raw_text"]

        st = self.store.status()
        self._apply_with_preview(
            self.store,
            base_rev=st["ledger_rev"],
            request_id="req_rb_v2",
            confirm=True,
            rule_id=books_rule["id"],
            scope="p:books",
            rule_key="书单格式",
            raw_text="第二版：仅输出书名与豆瓣链接。",
            params={"fields": ["title", "url"]},
            replace_existing=True,
        )
        st2 = self.store.status()
        rb = self.store.rollback_rule(
            rule_id=books_rule["id"],
            to_version=1,
            base_rev=st2["ledger_rev"],
            request_id="req_rb_restore_v1",
            confirm=True,
        )
        self.assertEqual(rb["version"], 3)
        self.assertEqual(rb["after"]["raw_text"], v1_text)

    # 12. 数据库异常处理
    def test_12_db_error_and_corrupt_handling(self) -> None:
        bad_db = self.tmpdir / "corrupt.db"
        bad_db.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER_0000")
        bad_store = RuleStore(bad_db)

        with self.assertRaises(MuseLatchError) as cm:
            bad_store.status()
        self.assertEqual(cm.exception.code, "DB_UNAVAILABLE")
        self.assertTrue(bool(cm.exception.next_action))

        executor = gate.ControlledExecutor(bad_store)
        with self.assertRaises(MuseLatchError) as cm_exec:
            executor.run_demo_action(
                chat_id="a",
                stamp="dummy_stamp",
                action_name="demo_draft_booklist",
                payload={"items": ["三体"]},
            )
        self.assertEqual(cm_exec.exception.code, "DB_UNAVAILABLE")

    # 13. 过期执行凭据拒绝
    def test_13_stale_or_expired_execution_credential_rejected(self) -> None:
        t1 = "2026-12-20T10:00:00+08:00"
        t2 = "2026-12-20T11:30:00+08:00"
        t_exp = "2026-12-20T11:00:00+08:00"

        eff1 = self.store.effective("a", now=t1)
        stamp1 = eff1["stamp"]
        executor = gate.ControlledExecutor(self.store)
        ok_res = executor.run_demo_action(
            chat_id="a",
            stamp=stamp1,
            action_name="demo_draft_booklist",
            payload={"items": ["银河帝国", "人类简史"]},
            now=t1,
        )
        self.assertTrue(ok_res["verification"]["allowed"])
        self.assertEqual(ok_res["disclaimer"], gate.BYPASS_DISCLAIMER)

        st = self.store.status(now=t1)
        self._apply_with_preview(
            self.store,
            base_rev=st["ledger_rev"],
            request_id="req_change_13",
            confirm=True,
            scope="p:books",
            rule_key="书单格式",
            raw_text="变更后的书单格式。",
            replace_existing=True,
            now=t1,
        )
        with self.assertRaises(MuseLatchError) as cm_stale:
            executor.run_demo_action(
                chat_id="a",
                stamp=stamp1,
                action_name="demo_draft_booklist",
                payload={"items": ["银河帝国"]},
                now=t1,
            )
        self.assertEqual(cm_stale.exception.code, "RELOAD")

        st2 = self.store.status(now=t1)
        self._apply_with_preview(
            self.store,
            base_rev=st2["ledger_rev"],
            request_id="req_temp_13",
            confirm=True,
            scope="p:books",
            rule_key="书单格式",
            raw_text="11 点前临时只写书名。",
            is_temp=True,
            effective_at=t1,
            expires_at=t_exp,
            now=t1,
        )
        stamp_temp = self.store.effective("a", now=t1)["stamp"]
        with self.assertRaises(MuseLatchError) as cm_exp:
            gate.check_execution(
                self.store,
                chat_id="a",
                stamp=stamp_temp,
                action_name="demo_draft_booklist",
                now=t2,
            )
        self.assertEqual(cm_exp.exception.code, "RELOAD")

        stamp_before_move = self.store.effective("a", now=t2)["stamp"]
        st3 = self.store.status(now=t2)
        self.store.bind_chat(
            chat_id="a",
            project_id="trip",
            base_rev=st3["ledger_rev"],
            request_id="req_move_13",
            confirm=True,
            now=t2,
        )
        with self.assertRaises(MuseLatchError) as cm_move:
            gate.check_execution(
                self.store,
                chat_id="a",
                stamp=stamp_before_move,
                action_name="demo_draft_booklist",
                now=t2,
            )
        self.assertEqual(cm_move.exception.code, "RELOAD")

    # 14. 旧快照拒绝
    def test_14_old_snapshot_rejected_and_failure_retention(self) -> None:
        cache_path = self.tmpdir / "space_cache.json"
        snap1 = sync.export_snapshot(self.store)

        st = self.store.status()
        self._apply_with_preview(
            self.store,
            base_rev=st["ledger_rev"],
            request_id="req_snap_14",
            confirm=True,
            scope="global",
            rule_key="同步测试键",
            raw_text="触发快照版本递增。",
        )
        snap2 = sync.export_snapshot(self.store, prev_snapshot=snap1)
        self.assertTrue(snap2["incremental"]["changed"])
        self.assertGreater(snap2["ledger_rev"], snap1["ledger_rev"])

        res_apply = sync.apply_snapshot_to_space_cache(cache_path, snap2)
        self.assertEqual(res_apply["status"], "updated")

        res_same = sync.apply_snapshot_to_space_cache(cache_path, snap2)
        self.assertEqual(res_same["status"], "noop_idempotent")

        with self.assertRaises(MuseLatchError) as cm_old:
            sync.apply_snapshot_to_space_cache(cache_path, snap1)
        self.assertEqual(cm_old.exception.code, "OLD_SNAPSHOT_REJECTED")

        st2 = self.store.status()
        self._apply_with_preview(
            self.store,
            base_rev=st2["ledger_rev"],
            request_id="req_snap_14_fail",
            confirm=True,
            scope="global",
            rule_key="同步失败保底键",
            raw_text="测试同步失败时保底旧快照。",
        )
        snap3 = sync.export_snapshot(self.store, prev_snapshot=snap2)
        with self.assertRaises(MuseLatchError) as cm_fail:
            sync.apply_snapshot_to_space_cache(cache_path, snap3, simulate_failure=True)
        self.assertEqual(cm_fail.exception.code, "SYNC_FAILED")

        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertTrue(cached["sync_meta"]["possibly_stale"])
        self.assertEqual(cached["ledger_rev"], snap2["ledger_rev"])

        self.assertIn("nero_state", snap2)
        self.assertEqual(snap2["nero_state"]["schema"], 1)
        self.assertIn("rules", snap2["nero_state"])

    # 15. 备份恢复
    def test_15_backup_verify_and_restore(self) -> None:
        backup_file = self.tmpdir / "ledger_backup.db"
        rev_before = self.store.status()["ledger_rev"]

        b_info = self.store.backup_create(backup_file)
        self.assertTrue(Path(b_info["backup_path"]).exists())
        v_info = self.store.backup_verify(backup_file)
        self.assertEqual(v_info["integrity"], "ok")
        self.assertEqual(v_info["ledger_rev"], rev_before)

        self._apply_with_preview(
            self.store,
            base_rev=rev_before,
            request_id="req_after_backup_15",
            confirm=True,
            scope="global",
            rule_key="备份后新增键",
            raw_text="这条规则在恢复后应该消失。",
        )
        self.assertEqual(self.store.status()["ledger_rev"], rev_before + 1)

        with self.assertRaises(MuseLatchError) as cm:
            self.store.backup_restore(backup_file, confirm=False)
        self.assertEqual(cm.exception.code, "NEED_CONFIRMATION")

        r_info = self.store.backup_restore(backup_file, confirm=True)
        self.assertEqual(r_info["integrity"], "ok")
        self.assertEqual(self.store.status()["ledger_rev"], rev_before)
        keys = {r["rule_key"] for r in self.store.list_rules()}
        self.assertNotIn("备份后新增键", keys)

    # 16. 旧规则污染扫描
    def test_16_legacy_rule_pollution_scan(self) -> None:
        ws_copy = self.tmpdir / "workspace_scan"
        shutil.copytree(FIXTURES_DIR / "sample_workspace", ws_copy)
        secret_file = ws_copy / ".env"
        secret_file.write_text("API_KEY=DO_NOT_READ_ME\n书单格式=secret\n", encoding="utf-8")

        hashes_before = {p.name: _file_sha256(p) for p in ws_copy.iterdir() if p.is_file()}

        audit.register_source(
            self.store,
            name="已登记工作区笔记",
            path=ws_copy / "notes.md",
            source_kind="markdown",
            scope_hint="p:books",
        )
        sources = audit.list_sources(self.store)
        self.assertEqual(len(sources), 1)

        report = audit.scan_pollution(
            self.store,
            root_dir=ws_copy,
            cron_manifest=FIXTURES_DIR / "sample_cron_manifest.json",
        )
        self.assertTrue(report["read_only"])
        self.assertGreater(report["total_findings"], 0)
        self.assertGreaterEqual(report["skipped_sensitive_count"], 1)
        self.assertIn("UNREGISTERED_SOURCE", report["summary_by_kind"])

        hashes_after = {p.name: _file_sha256(p) for p in ws_copy.iterdir() if p.is_file()}
        self.assertEqual(hashes_before, hashes_after)

        with self.assertRaises(MuseLatchError) as cm_root:
            audit.scan_pollution(self.store, root_dir="/")
        self.assertEqual(cm_root.exception.code, "UNSAFE_SCAN_ROOT")

    # 17. CLI 全部 18 个子命令冒烟验收（隔离演练库显式启用模拟授权）
    def test_17_cli_all_18_subcommands_smoke(self) -> None:
        cli_db = str(self.tmpdir / "cli_smoke.db")
        db_flag = ["--db", cli_db]
        drill_flag = ["--db", cli_db, "--sim-auth-drill", "cli_smoke"]

        prev_env = os.environ.get("MUSELATCH_ALLOW_SIM_AUTH")
        os.environ["MUSELATCH_ALLOW_SIM_AUTH"] = "1"
        try:
            # 1. init
            code, out = _run_cli(db_flag + ["init", "--drill", "--seed", str(FIXTURES_DIR / "seed_data.json")])
            self.assertEqual(code, 0)
            self.assertTrue(out["ok"])

            # 2. status
            code, st = _run_cli(db_flag + ["status"])
            self.assertEqual(code, 0)
            rev = st["data"]["ledger_rev"]

            # 3. project
            code, p_out = _run_cli(
                drill_flag + ["project", "add", "--id", "notes", "--name", "读书笔记", "--base-rev", str(rev), "--request-id", "cli_p1", "--confirm"]
            )
            self.assertEqual(code, 0)
            rev = p_out["data"]["rev"]

            # 4. bind
            code, b_out = _run_cli(
                drill_flag + ["bind", "--chat-id", "c", "--project-id", "notes", "--base-rev", str(rev), "--request-id", "cli_b1", "--confirm"]
            )
            self.assertEqual(code, 0)
            rev = b_out["data"]["rev"]

            # 5. list
            code, l_out = _run_cli(db_flag + ["list"])
            self.assertEqual(code, 0)
            first_rule_id = l_out["data"][0]["id"]

            # 6. show
            code, sh_out = _run_cli(db_flag + ["show", "--rule-id", first_rule_id])
            self.assertEqual(code, 0)
            self.assertEqual(sh_out["data"]["rule"]["id"], first_rule_id)

            # 7. propose
            code, pr_out = _run_cli(
                db_flag + ["propose", "--scope", "p:notes", "--key", "笔记长度", "--text", "每篇读书笔记控制在 300 字以内。"]
            )
            self.assertEqual(code, 0)
            prop_id = pr_out["data"]["id"]

            # 8. preview
            code, pv_out = _run_cli(db_flag + ["preview", "--proposal-id", prop_id])
            self.assertEqual(code, 0)
            pv_hash = pv_out["data"]["preview_hash"]

            # 9. apply
            code, ap_out = _run_cli(
                drill_flag
                + [
                    "apply",
                    "--proposal-id",
                    prop_id,
                    "--base-rev",
                    str(rev),
                    "--request-id",
                    "cli_ap1",
                    "--preview-hash",
                    pv_hash,
                    "--confirm",
                ]
            )
            self.assertEqual(code, 0)
            created_id = ap_out["data"]["id"]
            rev = ap_out["data"]["rev"]

            # 10. pause
            code, pa_out = _run_cli(
                drill_flag + ["pause", "--rule-id", created_id, "--base-rev", str(rev), "--request-id", "cli_pa1", "--confirm"]
            )
            self.assertEqual(code, 0)
            rev = pa_out["data"]["rev"]

            # 11. restore
            code, rs_out = _run_cli(
                drill_flag + ["restore", "--rule-id", created_id, "--base-rev", str(rev), "--request-id", "cli_rs1", "--confirm"]
            )
            self.assertEqual(code, 0)
            rev = rs_out["data"]["rev"]

            # 12. history
            code, hi_out = _run_cli(db_flag + ["history", "--rule-id", created_id])
            self.assertEqual(code, 0)
            self.assertGreaterEqual(len(hi_out["data"]), 1)

            # 13. rollback
            code, rb_out = _run_cli(
                drill_flag
                + [
                    "rollback",
                    "--rule-id",
                    created_id,
                    "--to-version",
                    "1",
                    "--base-rev",
                    str(rev),
                    "--request-id",
                    "cli_rb1",
                    "--confirm",
                ]
            )
            self.assertEqual(code, 0)

            # 14. effective
            code, ef_out = _run_cli(db_flag + ["effective", "--chat-id", "c"])
            self.assertEqual(code, 0)
            stamp = ef_out["data"]["stamp"]

            # 15. check
            code, ck_out = _run_cli(
                db_flag + ["check", "--chat-id", "c", "--stamp", stamp, "--action", "demo_format_summary", "--demo-exec"]
            )
            self.assertEqual(code, 0)
            self.assertTrue(ck_out["data"]["verification"]["allowed"])

            # 16. audit
            code, au_out = _run_cli(
                db_flag
                + [
                    "audit",
                    "scan",
                    "--root",
                    str(FIXTURES_DIR / "sample_workspace"),
                    "--cron-manifest",
                    str(FIXTURES_DIR / "sample_cron_manifest.json"),
                ]
            )
            self.assertEqual(code, 0)
            self.assertTrue(au_out["data"]["read_only"])

            # 17. export
            snap_out = str(self.tmpdir / "cli_snap.json")
            code, ex_out = _run_cli(db_flag + ["export", "--out", snap_out])
            self.assertEqual(code, 0)
            self.assertTrue(Path(snap_out).exists())

            # 18. backup
            bak_out = str(self.tmpdir / "cli_bak.db")
            code, bk_out = _run_cli(db_flag + ["backup", "create", "--out", bak_out])
            self.assertEqual(code, 0)
            self.assertTrue(Path(bak_out).exists())
        finally:
            if prev_env is None:
                os.environ.pop("MUSELATCH_ALLOW_SIM_AUTH", None)
            else:
                os.environ["MUSELATCH_ALLOW_SIM_AUTH"] = prev_env

    # 18. Muse 空间适配层测试
    def test_18_muse_space_adapter(self) -> None:
        cache_path = self.tmpdir / "adapter_cache.json"
        adapter = MuseSpaceAdapter(self.store, cache_path=cache_path)

        staged = adapter.stage_unverified_chat_proposal(
            chat_id="a",
            target="project",
            rule_key="推荐数量",
            raw_text="每次只推荐 2 本书。",
            params={"count": 2},
            source_ref="muse_chat:a#99",
        )
        self.assertEqual(staged["status"], "needs_verification")

        captured = []
        sync_res = adapter.sync_readonly_snapshot(action_writer=lambda payload: captured.append(payload))
        self.assertEqual(len(captured), 1)
        self.assertEqual(sync_res["status"], "updated")
        self.assertIn("nero_state", captured[0])


if __name__ == "__main__":
    unittest.main()
