from __future__ import annotations

import copy
import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from muse_adapter.bridge import MuseSpaceAdapter
from muselatch import cli, gate, sync
from muselatch.errors import MuseLatchError
from muselatch.store import RuleStore

ROOT_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = ROOT_DIR / "fixtures"


def _run_cli(args: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(args)
    return code, json.loads(buf.getvalue().strip())


class Recheck021RegressionTests(unittest.TestCase):
    """RECHECK 01-06 完整回归测试（虚构数据，不删减任何断言）。"""

    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="muselatch_recheck_"))
        self.db_path = self.tmpdir / "ledger.db"
        self.store = RuleStore(self.db_path)
        self.store.init(db_purpose="drill")
        self.store.seed_from_file(FIXTURES_DIR / "seed_data.json")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # RECHECK 01: 转述/未知来源/普通确认参数不得直接正式写入；全写操作统一门禁
    def test_recheck_01_relay_and_plain_confirm_cannot_write_officially(self) -> None:
        rev_before = self.store.status()["ledger_rev"]

        # 1) CLI 正式模式下，代理转述 chat_proposal + 普通 --confirm 必须被拒绝
        code, out = _run_cli([
            "--db", str(self.db_path),
            "apply",
            "--base-rev", str(rev_before),
            "--request-id", "recheck01_cli_relay",
            "--scope", "p:books",
            "--key", "图片尺寸",
            "--text", "封面图固定为 800x600 虚构尺寸。",
            "--source-type", "chat_proposal",
            "--confirm",
        ])
        self.assertNotEqual(code, 0)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "AUTH_REQUIRED")
        self.assertEqual(self.store.status()["ledger_rev"], rev_before)
        eff = self.store.effective("a")
        self.assertNotIn("图片尺寸", {r["rule_key"] for r in eff["rules"]})

        # 2) 正式默认模式下，新建项目、换绑、停用、恢复、回滚、备份恢复均须被拒绝
        with self.assertRaises(MuseLatchError) as cm_p:
            self.store.create_project(
                project_id="unauth_proj",
                name="未授权项目",
                base_rev=rev_before,
                request_id="recheck01_proj",
                confirm=True,
            )
        self.assertEqual(cm_p.exception.code, "AUTH_REQUIRED")

        with self.assertRaises(MuseLatchError) as cm_b:
            self.store.bind_chat(
                chat_id="a",
                project_id="trip",
                base_rev=rev_before,
                request_id="recheck01_bind",
                confirm=True,
            )
        self.assertEqual(cm_b.exception.code, "AUTH_REQUIRED")

        first_rule = self.store.list_rules(scope="p:books")[0]
        with self.assertRaises(MuseLatchError) as cm_s:
            self.store.set_rule_status(
                rule_id=first_rule["id"],
                target_status="paused",
                base_rev=rev_before,
                request_id="recheck01_pause",
                confirm=True,
            )
        self.assertEqual(cm_s.exception.code, "AUTH_REQUIRED")

        with self.assertRaises(MuseLatchError) as cm_rb:
            self.store.rollback_rule(
                rule_id=first_rule["id"],
                to_version=1,
                base_rev=rev_before,
                request_id="recheck01_rb",
                confirm=True,
            )
        self.assertEqual(cm_rb.exception.code, "AUTH_REQUIRED")

        bak = self.tmpdir / "recheck01_bak.db"
        self.store.backup_create(bak)
        with self.assertRaises(MuseLatchError) as cm_br:
            self.store.backup_restore(bak, confirm=True)
        self.assertEqual(cm_br.exception.code, "AUTH_REQUIRED")

        # 3) 即使开启演练授权，chat_proposal 不经 propose 直接 apply 也必须拒绝
        drill = RuleStore(self.db_path)
        drill.enable_simulated_auth_for_tests("drill_recheck_01")
        with self.assertRaises(MuseLatchError) as cm_relay:
            drill.apply_put(
                base_rev=rev_before,
                request_id="recheck01_direct_relay",
                confirm=True,
                preview_hash="dummy",
                scope="p:books",
                rule_key="图片尺寸",
                raw_text="代理转述直写应拒绝。",
                source_type="chat_proposal",
            )
        self.assertEqual(cm_relay.exception.code, "AUTH_REQUIRED")

        # 4) 未授权状态下 propose 仍可安全暂存待核提议（不改 ledger_rev）
        staged = self.store.propose(
            scope="p:books",
            rule_key="图片尺寸",
            raw_text="封面图固定为 800x600 虚构尺寸。",
            source_type="chat_proposal",
            source_ref="chat:a#99",
            needs_verification=True,
        )
        self.assertEqual(staged["status"], "needs_verification")
        self.assertEqual(self.store.status()["ledger_rev"], rev_before)

    # RECHECK 02: 预览强制绑定全部影响决定的字段，单字段改动及同请求换内容均拒绝
    def test_recheck_02_preview_hash_binds_all_decision_fields(self) -> None:
        t_now = "2031-01-01T09:00:00+08:00"
        t_start = "2031-01-01T10:00:00+08:00"
        t_start_alt = "2031-01-01T11:00:00+08:00"
        t_end = "2031-01-01T12:00:00+08:00"
        t_end_alt = "2031-01-01T13:00:00+08:00"

        drill_store = RuleStore(self.db_path)
        drill_store.enable_simulated_auth_for_tests("drill_recheck_02")
        rev = drill_store.status(now=t_now)["ledger_rev"]

        # 缺少 preview_hash 提交必须被拒绝
        with self.assertRaises(MuseLatchError) as cm_missing:
            drill_store.apply_put(
                base_rev=rev,
                request_id="rc02_no_preview",
                confirm=True,
                scope="p:books",
                rule_key="封面颜色",
                name="临时封面色",
                raw_text="10 点至 12 点封面用浅灰。",
                params={"color": "light_gray"},
                is_temp=True,
                effective_at=t_start,
                expires_at=t_end,
                source_type="user_direct",
                source_ref="FICT_A",
                now=t_now,
            )
        self.assertEqual(cm_missing.exception.code, "PREVIEW_REQUIRED")

        base_kwargs = dict(
            scope="p:books",
            rule_key="封面颜色",
            name="临时封面色",
            raw_text="10 点至 12 点封面用浅灰。",
            params={"color": "light_gray"},
            is_temp=True,
            locked=False,
            effective_at=t_start,
            expires_at=t_end,
            source_type="user_direct",
            source_ref="FICT_A",
            now=t_now,
        )
        pv = drill_store.preview_put(base_rev=rev, **base_kwargs)
        pv_hash = pv["preview_hash"]

        # 逐项单独修改每一个影响决定的字段，全部必须因 REVIEW_CHANGED 被拒
        mutations = [
            ("effective_at", {"effective_at": t_start_alt}),
            ("expires_at", {"expires_at": t_end_alt}),
            ("source_ref", {"source_ref": "FICT_B"}),
            ("name", {"name": "临时封面色_改名"}),
            ("source_type", {"source_type": "system_seed"}),
            ("raw_text", {"raw_text": "10 点至 12 点封面用深蓝。"}),
            ("params", {"params": {"color": "navy"}}),
            ("scope", {"scope": "p:trip"}),
            ("rule_key", {"rule_key": "封面配色"}),
        ]
        for idx, (label, patch) in enumerate(mutations, start=1):
            mutated = {**base_kwargs, **patch}
            with self.assertRaises(MuseLatchError, msg=f"单字段修改 {label} 应被拒绝") as cm:
                drill_store.apply_put(
                    base_rev=rev,
                    request_id=f"rc02_mut_{idx}_{label}",
                    confirm=True,
                    preview_hash=pv_hash,
                    **mutated,
                )
            self.assertEqual(cm.exception.code, "REVIEW_CHANGED", f"字段 {label} 期望 REVIEW_CHANGED")

        # 单独测试 locked 字段绑定（全局长期规则）
        pv_lock = drill_store.preview_put(
            base_rev=rev,
            scope="global",
            rule_key="全局锁定测试",
            name="锁定测试",
            raw_text="测试锁定字段绑定。",
            locked=False,
            now=t_now,
        )
        with self.assertRaises(MuseLatchError) as cm_lock:
            drill_store.apply_put(
                base_rev=rev,
                request_id="rc02_mut_locked",
                confirm=True,
                preview_hash=pv_lock["preview_hash"],
                scope="global",
                rule_key="全局锁定测试",
                name="锁定测试",
                raw_text="测试锁定字段绑定。",
                locked=True,
                now=t_now,
            )
        self.assertEqual(cm_lock.exception.code, "REVIEW_CHANGED")

        # 正常携带匹配 preview_hash 提交成功
        ok = drill_store.apply_put(
            base_rev=rev,
            request_id="rc02_valid_apply",
            confirm=True,
            preview_hash=pv_hash,
            **base_kwargs,
        )
        self.assertEqual(ok["rev"], rev + 1)

        # 相同 request_id 仅修改 source_ref 也必须被 REQUEST_REUSED 拒绝
        with self.assertRaises(MuseLatchError) as cm_reuse:
            drill_store.apply_put(
                base_rev=rev,
                request_id="rc02_valid_apply",
                confirm=True,
                preview_hash=pv_hash,
                **{**base_kwargs, "source_ref": "FICT_B"},
            )
        self.assertEqual(cm_reuse.exception.code, "REQUEST_REUSED")

    # RECHECK 03: 展示快照默认按白名单脱敏，严禁泄露未核私有内容与内部定位
    def test_recheck_03_snapshot_excludes_private_and_unverified_content(self) -> None:
        adapter = MuseSpaceAdapter(self.store)
        adapter.stage_unverified_chat_proposal(
            chat_id="a",
            target="project",
            rule_key="私密待核规则",
            raw_text="包含 FICT_PRIVATE_NOTE 的未核正文，不得出现在展示快照中。",
            params={"secret_tag": "FICT_PRIVATE_PARAM"},
            source_ref="FICT_PRIVATE_REF",
        )
        snap = sync.export_snapshot(self.store)
        serialized = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("FICT_PRIVATE_NOTE", serialized)
        self.assertNotIn("FICT_PRIVATE_REF", serialized)
        self.assertNotIn("FICT_PRIVATE_PARAM", serialized)
        self.assertNotIn("seed_data.json", serialized)
        self.assertTrue(snap["pending_proposals"][0]["redacted"])

    # RECHECK 04: 同修订迟到快照拒绝；篡改/冲突拒绝；失败保底后重试清除过时标记
    def test_recheck_04_same_rev_late_snapshot_rejected_and_retry_clears_stale(self) -> None:
        t0 = "2031-01-01T09:00:00+08:00"
        t_start = "2031-01-01T10:00:00+08:00"
        t_active = "2031-01-01T11:00:00+08:00"
        t_expired = "2031-01-01T12:00:00+08:00"

        drill_store = RuleStore(self.db_path)
        drill_store.enable_simulated_auth_for_tests("drill_recheck_04")

        rev = drill_store.status(now=t0)["ledger_rev"]
        pv = drill_store.preview_put(
            base_rev=rev,
            scope="p:books",
            rule_key="书单格式",
            name="午间临时格式",
            raw_text="10-12点仅列书名。",
            is_temp=True,
            effective_at=t_start,
            expires_at=t_expired,
            now=t0,
        )
        drill_store.apply_put(
            base_rev=rev,
            request_id="rc04_temp",
            confirm=True,
            preview_hash=pv["preview_hash"],
            scope="p:books",
            rule_key="书单格式",
            name="午间临时格式",
            raw_text="10-12点仅列书名。",
            is_temp=True,
            effective_at=t_start,
            expires_at=t_expired,
            now=t0,
        )

        # 同一 ledger_rev 下分别在 11:00（临时生效）和 12:00（临时已过期）导出
        snap_11 = sync.export_snapshot(drill_store, now=t_active)
        snap_12 = sync.export_snapshot(drill_store, now=t_expired)
        self.assertEqual(snap_11["ledger_rev"], snap_12["ledger_rev"])
        self.assertLess(snap_11["export_seq"], snap_12["export_seq"])

        cache_path = self.tmpdir / "space_cache_04.json"
        sync.apply_snapshot_to_space_cache(cache_path, snap_12)

        # 迟到的 11:00 快照必须被拒绝
        with self.assertRaises(MuseLatchError) as cm_late:
            sync.apply_snapshot_to_space_cache(cache_path, snap_11)
        self.assertEqual(cm_late.exception.code, "OLD_SNAPSHOT_REJECTED")

        # 篡改快照内容必须被 SNAPSHOT_TAMPERED 拒绝
        tampered = copy.deepcopy(snap_12)
        tampered["projects"] = []
        with self.assertRaises(MuseLatchError) as cm_tamp:
            sync.apply_snapshot_to_space_cache(cache_path, tampered)
        self.assertEqual(cm_tamp.exception.code, "SNAPSHOT_TAMPERED")

        # 相同 (ledger_rev, export_seq) 但不同摘要（重算合法摘要模拟冲突）必须被 SNAPSHOT_CONFLICT 拒绝
        conflict_snap = copy.deepcopy(snap_12)
        conflict_snap["conflicts"] = [{"type": "synthetic_conflict"}]
        conflict_snap["snapshot_digest"] = sync._compute_snapshot_digest(sync._extract_core_body(conflict_snap))
        with self.assertRaises(MuseLatchError) as cm_conf:
            sync.apply_snapshot_to_space_cache(cache_path, conflict_snap)
        self.assertEqual(cm_conf.exception.code, "SNAPSHOT_CONFLICT")

        # 模拟写入失败保留 12:00 快照并标为可能过期；再次写入更新快照后解除过期标记
        snap_13 = sync.export_snapshot(drill_store, now="2031-01-01T12:05:00+08:00")
        with self.assertRaises(MuseLatchError):
            sync.apply_snapshot_to_space_cache(cache_path, snap_13, simulate_failure=True)
        cached_fail = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertTrue(cached_fail["sync_meta"]["possibly_stale"])

        retry_res = sync.apply_snapshot_to_space_cache(cache_path, snap_13)
        self.assertEqual(retry_res["status"], "updated")
        self.assertFalse(retry_res["possibly_stale"])
        cached_ok = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertFalse(cached_ok["sync_meta"]["possibly_stale"])

    # RECHECK 05: 跨过完整临时窗口后旧执行凭据不得复活；换项目调回也不得复活
    def test_recheck_05_stamp_cannot_resurrect_after_temp_window(self) -> None:
        t0 = "2031-01-01T09:00:00+08:00"
        t_start = "2031-01-01T11:00:00+08:00"
        t_end = "2031-01-01T12:00:00+08:00"
        t_after = "2031-01-01T12:05:00+08:00"

        drill_store = RuleStore(self.db_path)
        drill_store.enable_simulated_auth_for_tests("drill_recheck_05")

        rev = drill_store.status(now=t0)["ledger_rev"]
        pv = drill_store.preview_put(
            base_rev=rev,
            scope="p:books",
            rule_key="封面颜色",
            name="临时封面色",
            raw_text="11点至12点使用浅灰。",
            is_temp=True,
            effective_at=t_start,
            expires_at=t_end,
            now=t0,
        )
        drill_store.apply_put(
            base_rev=rev,
            request_id="rc05_temp",
            confirm=True,
            preview_hash=pv["preview_hash"],
            scope="p:books",
            rule_key="封面颜色",
            name="临时封面色",
            raw_text="11点至12点使用浅灰。",
            is_temp=True,
            effective_at=t_start,
            expires_at=t_end,
            now=t0,
        )

        # 09:00 取得旧凭据（中途不做任何写入或读取）
        stamp_09 = drill_store.effective("a", now=t0)["stamp"]

        # 11:00（起点）旧凭据失效
        with self.assertRaises(MuseLatchError) as cm1:
            gate.check_execution(drill_store, chat_id="a", stamp=stamp_09, action_name="demo_format_summary", now=t_start)
        self.assertEqual(cm1.exception.code, "RELOAD")

        # 12:00（终点，跨过完整窗口，长期规则恢复原样）旧凭据仍必须失效
        stamp_12 = drill_store.effective("a", now=t_end)["stamp"]
        self.assertNotEqual(stamp_09, stamp_12)
        with self.assertRaises(MuseLatchError) as cm2:
            gate.check_execution(drill_store, chat_id="a", stamp=stamp_09, action_name="demo_format_summary", now=t_end)
        self.assertEqual(cm2.exception.code, "RELOAD")

        # 12:05（窗口之后）旧凭据同样失效
        with self.assertRaises(MuseLatchError) as cm3:
            gate.check_execution(drill_store, chat_id="a", stamp=stamp_09, action_name="demo_format_summary", now=t_after)
        self.assertEqual(cm3.exception.code, "RELOAD")

        # 换项目后调回原项目，12:00 凭据也不能复活
        rev2 = drill_store.status(now=t_after)["ledger_rev"]
        drill_store.bind_chat(chat_id="a", project_id="trip", base_rev=rev2, request_id="rc05_m1", confirm=True, now=t_after)
        rev3 = drill_store.status(now=t_after)["ledger_rev"]
        drill_store.bind_chat(chat_id="a", project_id="books", base_rev=rev3, request_id="rc05_m2", confirm=True, now=t_after)
        with self.assertRaises(MuseLatchError) as cm4:
            gate.check_execution(drill_store, chat_id="a", stamp=stamp_12, action_name="demo_format_summary", now=t_after)
        self.assertEqual(cm4.exception.code, "RELOAD")

    # RECHECK 06: execution_basis 写入失败必须阻止演示动作运行（调用次数为 0），且拒绝理由仍可返回
    def test_recheck_06_basis_log_failure_blocks_demo_action(self) -> None:
        eff = self.store.effective("a")
        stamp = eff["stamp"]

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            CREATE TRIGGER block_basis_insert
            BEFORE INSERT ON execution_basis
            BEGIN
                SELECT RAISE(ABORT, 'simulated_basis_write_failure');
            END;
            """
        )
        conn.commit()
        conn.close()

        executor = gate.ControlledExecutor(self.store)
        call_count = 0

        def _spy_action(payload, verified):
            nonlocal call_count
            call_count += 1
            return {"ran": True}

        with mock.patch.dict(gate.DEMO_ACTIONS, {"demo_format_summary": _spy_action}):
            with self.assertRaises(MuseLatchError) as cm:
                executor.run_demo_action(
                    chat_id="a",
                    stamp=stamp,
                    action_name="demo_format_summary",
                    payload={"text": "虚构摘要测试"},
                )
        self.assertEqual(cm.exception.code, "BASIS_WRITE_FAILED")
        self.assertEqual(call_count, 0, "执行依据写入失败时，演示动作调用次数必须为 0")

        # 拒绝理由写不进库时，仍须向调用方返回原始 RELOAD 拒绝理由
        with self.assertRaises(MuseLatchError) as cm_deny:
            gate.check_execution(
                self.store,
                chat_id="a",
                stamp="stale_stamp_xyz",
                action_name="demo_format_summary",
            )
        self.assertEqual(cm_deny.exception.code, "RELOAD")
        self.assertIn("basis_persist_error", cm_deny.exception.details)


if __name__ == "__main__":
    unittest.main()
