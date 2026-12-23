"""MuseLatch 0.2.2 Regression Tests covering all 4 required fixes:

1. Temp rule expiry / activation during SQLite BEGIN IMMEDIATE write-lock wait,
   pre-delivery boundary cancellation, lock timeout (DB_UNAVAILABLE), basis write failure,
   and real dual-connection lock-wait timing verification.
2. Persistent db_purpose ('standard' vs 'drill') isolation: plain DB, blank plain DB,
   legacy unmarked v1/v2 DB, wrong-path DB, backup_restore, seed_from_file, and propose.
3. (Covered jointly by tests/test_nero_ui_readonly.js + tests/test_nero_adapter.js.)
4. Unchanged snapshot push deduplication via content_digest while still pushing on
   temp boundary crossing, pending proposal change, and possibly_stale recovery.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from muse_adapter.bridge import MuseSpaceAdapter
from muselatch import cli, gate, sync
from muselatch.errors import MuseLatchError
from muselatch.store import RuleStore
from muselatch.timeutil import dt_to_iso, dt_to_ms

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"
TZ_SH = timezone(timedelta(hours=8))


class Recheck022RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="muselatch_022_"))
        self.db_path = self.tmpdir / "drill.db"
        self.store = RuleStore(self.db_path)
        self.store.init(db_purpose="drill")
        self.store.seed_from_file(FIXTURES_DIR / "seed_data.json")
        self.store.enable_simulated_auth_for_tests("drill_022")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Fix #1: Temp rule expiry/activation during SQLite write-lock wait
    # ------------------------------------------------------------------
    def _add_temp_rule(
        self,
        *,
        key: str,
        text: str,
        effective_at: str | None,
        expires_at: str,
        req_id: str,
        now: str | datetime | None = None,
    ) -> dict:
        rev = self.store.status(now=now)["ledger_rev"]
        pv = self.store.preview_put(
            base_rev=rev,
            scope="p:books",
            rule_key=key,
            raw_text=text,
            params={"max_books": 3},
            is_temp=True,
            effective_at=effective_at,
            expires_at=expires_at,
            now=now,
        )
        return self.store.apply_put(
            base_rev=rev,
            request_id=req_id,
            confirm=True,
            preview_hash=pv["preview_hash"],
            scope="p:books",
            rule_key=key,
            raw_text=text,
            params={"max_books": 3},
            is_temp=True,
            effective_at=effective_at,
            expires_at=expires_at,
            now=now,
        )

    def test_01_lock_wait_crossing_expiry_deterministic(self) -> None:
        t0 = datetime(2031, 6, 1, 10, 0, 0, tzinfo=TZ_SH)
        t_exp = datetime(2031, 6, 1, 10, 0, 5, tzinfo=TZ_SH)
        t_after = datetime(2031, 6, 1, 10, 0, 6, tzinfo=TZ_SH)

        self._add_temp_rule(
            key="书单长度",
            text="本次临时只推荐 3 本书。",
            effective_at=None,
            expires_at=dt_to_iso(t_exp),
            req_id="r022_exp_01",
            now=t0,
        )

        # Sequence of clock reads during check_execution(now=None):
        # 1st call: initial read (before lock) -> t0 (before expiry)
        # 2nd call: inside BEGIN IMMEDIATE lock -> t_after (after expiry!)
        times = iter([t0, t_after, t_after])
        rt_store = RuleStore(self.db_path, clock=lambda: next(times))
        stamp_before = self.store.effective("a", now=t0)["stamp"]

        demo_calls = []
        orig_fn = gate.DEMO_ACTIONS["demo_draft_booklist"]

        def spy(payload, eff):
            demo_calls.append((payload, eff))
            return orig_fn(payload, eff)

        with mock.patch.dict(gate.DEMO_ACTIONS, {"demo_draft_booklist": spy}):
            with self.assertRaises(MuseLatchError) as cm:
                gate.ControlledExecutor(rt_store).run_demo_action(
                    chat_id="a",
                    stamp=stamp_before,
                    action_name="demo_draft_booklist",
                    now=None,
                )

        self.assertEqual(cm.exception.code, "RELOAD")
        self.assertEqual(len(demo_calls), 0, "跨过过期边界后演示动作必须 0 次调用")
        self.assertEqual(cm.exception.details["decision_at"], dt_to_iso(t_after))

        # Verify execution_basis recorded the actual in-lock decision timestamp
        with self.store._read_conn() as conn:
            row = conn.execute(
                "SELECT decision, reason_code, checked_at FROM execution_basis ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row["decision"], "denied")
        self.assertEqual(row["reason_code"], "RELOAD")
        self.assertEqual(row["checked_at"], dt_to_iso(t_after))

    def test_02_lock_wait_crossing_activation_deterministic(self) -> None:
        t0 = datetime(2031, 6, 1, 10, 0, 0, tzinfo=TZ_SH)
        t_start = datetime(2031, 6, 1, 10, 0, 5, tzinfo=TZ_SH)
        t_end = datetime(2031, 6, 1, 10, 5, 0, tzinfo=TZ_SH)
        t_after_start = datetime(2031, 6, 1, 10, 0, 6, tzinfo=TZ_SH)

        self._add_temp_rule(
            key="书单长度",
            text="10:00:05 起临时生效的 3 本书规则。",
            effective_at=dt_to_iso(t_start),
            expires_at=dt_to_iso(t_end),
            req_id="r022_act_01",
            now=t0,
        )

        stamp_before = self.store.effective("a", now=t0)["stamp"]
        times = iter([t0, t_after_start, t_after_start])
        rt_store = RuleStore(self.db_path, clock=lambda: next(times))

        demo_calls = []
        orig_fn = gate.DEMO_ACTIONS["demo_draft_booklist"]
        with mock.patch.dict(
            gate.DEMO_ACTIONS, {"demo_draft_booklist": lambda p, e: (demo_calls.append(1), orig_fn(p, e))[1]}
        ):
            with self.assertRaises(MuseLatchError) as cm:
                gate.ControlledExecutor(rt_store).run_demo_action(
                    chat_id="a",
                    stamp=stamp_before,
                    action_name="demo_draft_booklist",
                    now=None,
                )

        self.assertEqual(cm.exception.code, "RELOAD")
        self.assertEqual(len(demo_calls), 0, "跨过生效起点后演示动作必须 0 次调用")

    def test_03_lock_wait_not_crossing_passes(self) -> None:
        t0 = datetime(2031, 6, 1, 10, 0, 0, tzinfo=TZ_SH)
        t_mid = datetime(2031, 6, 1, 10, 0, 2, tzinfo=TZ_SH)
        t_exp = datetime(2031, 6, 1, 10, 0, 10, tzinfo=TZ_SH)

        self._add_temp_rule(
            key="书单长度",
            text="临时 3 本书规则。",
            effective_at=None,
            expires_at=dt_to_iso(t_exp),
            req_id="r022_pass_01",
            now=t0,
        )

        stamp_before = self.store.effective("a", now=t0)["stamp"]
        times = iter([t0, t_mid, t_mid])
        rt_store = RuleStore(self.db_path, clock=lambda: next(times))

        res = gate.ControlledExecutor(rt_store).run_demo_action(
            chat_id="a",
            stamp=stamp_before,
            action_name="demo_draft_booklist",
            now=None,
        )
        self.assertTrue(res["verification"]["allowed"])
        self.assertEqual(res["verification"]["checked_at"], dt_to_iso(t_mid))
        self.assertEqual(res["execution"]["applied_max_books"], 3)

    def test_04_lock_timeout_returns_db_unavailable_zero_demo_calls(self) -> None:
        stamp = self.store.effective("a")["stamp"]
        short_store = RuleStore(self.db_path, busy_timeout_ms=120)

        holder = sqlite3.connect(str(self.db_path), isolation_level=None)
        demo_calls = []
        try:
            holder.execute("BEGIN IMMEDIATE")
            orig_fn = gate.DEMO_ACTIONS["demo_draft_booklist"]
            with mock.patch.dict(
                gate.DEMO_ACTIONS, {"demo_draft_booklist": lambda p, e: (demo_calls.append(1), orig_fn(p, e))[1]}
            ):
                with self.assertRaises(MuseLatchError) as cm:
                    gate.ControlledExecutor(short_store).run_demo_action(
                        chat_id="a",
                        stamp=stamp,
                        action_name="demo_draft_booklist",
                        now=None,
                    )
            self.assertEqual(cm.exception.code, "DB_UNAVAILABLE")
            self.assertEqual(len(demo_calls), 0)
        finally:
            try:
                holder.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            holder.close()

    def test_05_pre_delivery_boundary_crossing_cancels_demo(self) -> None:
        t0 = datetime(2031, 6, 1, 10, 0, 0, tzinfo=TZ_SH)
        t_exp = datetime(2031, 6, 1, 10, 0, 5, tzinfo=TZ_SH)
        t_after = datetime(2031, 6, 1, 10, 0, 6, tzinfo=TZ_SH)

        self._add_temp_rule(
            key="书单长度",
            text="投递前过期取消测试。",
            effective_at=None,
            expires_at=dt_to_iso(t_exp),
            req_id="r022_predeliv_01",
            now=t0,
        )
        stamp_before = self.store.effective("a", now=t0)["stamp"]

        # Clock is t0 during initial read and in-lock check, then jumps to t_after right before delivery!
        state = {"now": t0}
        rt_store = RuleStore(self.db_path, clock=lambda: state["now"])
        demo_calls = []
        orig_fn = gate.DEMO_ACTIONS["demo_draft_booklist"]

        def advance_before_deliver(_verified):
            state["now"] = t_after

        with mock.patch.dict(
            gate.DEMO_ACTIONS, {"demo_draft_booklist": lambda p, e: (demo_calls.append(1), orig_fn(p, e))[1]}
        ):
            with self.assertRaises(MuseLatchError) as cm:
                gate.ControlledExecutor(rt_store).run_demo_action(
                    chat_id="a",
                    stamp=stamp_before,
                    action_name="demo_draft_booklist",
                    now=None,
                    _before_deliver_hook=advance_before_deliver,
                )

        self.assertEqual(cm.exception.code, "RELOAD")
        self.assertTrue(cm.exception.details.get("cancelled_before_delivery"))
        self.assertEqual(len(demo_calls), 0)
        with self.store._read_conn() as conn:
            row = conn.execute(
                "SELECT decision, reason_code FROM execution_basis ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row["decision"], "denied")
        self.assertEqual(row["reason_code"], "RELOAD_PRE_DELIVERY")

    def test_06_basis_write_failure_blocks_demo_realtime(self) -> None:
        stamp = self.store.effective("a")["stamp"]
        demo_calls = []
        orig_fn = gate.DEMO_ACTIONS["demo_draft_booklist"]
        with mock.patch.object(
            gate, "_insert_basis_row", side_effect=sqlite3.OperationalError("simulated disk full")
        ):
            with mock.patch.dict(
                gate.DEMO_ACTIONS, {"demo_draft_booklist": lambda p, e: (demo_calls.append(1), orig_fn(p, e))[1]}
            ):
                with self.assertRaises(MuseLatchError) as cm:
                    gate.ControlledExecutor(self.store).run_demo_action(
                        chat_id="a",
                        stamp=stamp,
                        action_name="demo_draft_booklist",
                        now=None,
                    )
        self.assertEqual(cm.exception.code, "BASIS_WRITE_FAILED")
        self.assertEqual(len(demo_calls), 0)

    def test_07_real_dual_connection_begin_immediate_lock_wait(self) -> None:
        """Real dual-connection SQLite BEGIN IMMEDIATE lock-wait test across actual expiry."""
        now_real = datetime.now(TZ_SH)
        exp_dt = now_real.replace(microsecond=0) + timedelta(seconds=2)
        exp_ms = dt_to_ms(exp_dt)

        self._add_temp_rule(
            key="书单长度",
            text="真实写锁等待跨过期测试（3 本）。",
            effective_at=None,
            expires_at=dt_to_iso(exp_dt),
            req_id="r022_real_lock_01",
            now=now_real,
        )

        # Acquire stamp BEFORE expiry
        eff_before = self.store.effective("a", now=None)
        stamp_before = eff_before["stamp"]
        self.assertTrue(any(r["is_temp"] for r in eff_before["rules"]))

        # Another connection holds BEGIN IMMEDIATE across the expiry boundary (+220ms past expiry)
        lock_acquired = threading.Event()

        def hold_lock() -> None:
            holder = sqlite3.connect(str(self.db_path), isolation_level=None)
            holder.execute("BEGIN IMMEDIATE")
            lock_acquired.set()
            while int(time.time() * 1000) < exp_ms + 220:
                time.sleep(0.02)
            holder.execute("COMMIT")
            holder.close()

        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        self.assertTrue(lock_acquired.wait(timeout=2.0))

        demo_calls = []
        orig_fn = gate.DEMO_ACTIONS["demo_draft_booklist"]
        start_offset_ms = int(time.time() * 1000) - exp_ms

        with mock.patch.dict(
            gate.DEMO_ACTIONS, {"demo_draft_booklist": lambda p, e: (demo_calls.append(1), orig_fn(p, e))[1]}
        ):
            with self.assertRaises(MuseLatchError) as cm:
                gate.ControlledExecutor(self.store).run_demo_action(
                    chat_id="a",
                    stamp=stamp_before,
                    action_name="demo_draft_booklist",
                    now=None,
                )
        return_offset_ms = int(time.time() * 1000) - exp_ms
        t.join(timeout=2.0)

        self.assertLess(start_offset_ms, 0, f"调用起点应在过期前，实际 offset={start_offset_ms}ms")
        self.assertGreaterEqual(return_offset_ms, 0, f"返回时刻应在过期后，实际 offset={return_offset_ms}ms")
        self.assertEqual(cm.exception.code, "RELOAD")
        self.assertEqual(len(demo_calls), 0, "真实写锁等待跨过期后演示动作必须 0 次调用")
        print(f"[REAL_LOCK_WAIT_022] offset_ms=[{start_offset_ms}, {return_offset_ms}] code={cm.exception.code} demo_calls={len(demo_calls)}")

        # Also verify export_snapshot samples time AFTER acquiring write lock
        now_real2 = datetime.now(TZ_SH)
        exp2 = now_real2.replace(microsecond=0) + timedelta(seconds=2)
        exp2_ms = dt_to_ms(exp2)
        self._add_temp_rule(
            key="引用格式",
            text="快照锁等待跨过期测试。",
            effective_at=None,
            expires_at=dt_to_iso(exp2),
            req_id="r022_sync_lock_01",
            now=now_real2,
        )
        lock2 = threading.Event()

        def hold_lock2() -> None:
            h2 = sqlite3.connect(str(self.db_path), isolation_level=None)
            h2.execute("BEGIN IMMEDIATE")
            lock2.set()
            while int(time.time() * 1000) < exp2_ms + 150:
                time.sleep(0.02)
            h2.execute("COMMIT")
            h2.close()

        t2 = threading.Thread(target=hold_lock2, daemon=True)
        t2.start()
        self.assertTrue(lock2.wait(timeout=2.0))
        snap = sync.export_snapshot(self.store, now=None)
        t2.join(timeout=2.0)
        self.assertGreaterEqual(snap["snapshot_at_ms"], exp2_ms)
        self.assertFalse(
            any(r["rule_key"] == "引用格式" for r in snap["effective_by_chat"]["a"]["rules"]),
            "导出快照等待写锁跨过期后不得包含已过期临时规则",
        )

    # ------------------------------------------------------------------
    # Fix #2: Persistent db_purpose ('standard' vs 'drill') isolation
    # ------------------------------------------------------------------
    def test_08_plain_and_blank_plain_db_reject_sim_auth(self) -> None:
        plain_db = self.tmpdir / "plain_standard.db"
        plain = RuleStore(plain_db)
        init_res = plain.init()  # default must be 'standard'
        self.assertEqual(init_res["db_purpose"], "standard")
        self.assertEqual(plain.status()["db_purpose"], "standard")

        # Even if caller turns on simulated auth, plain/blank DB MUST reject all write ops!
        plain.enable_simulated_auth_for_tests("attacker_drill_label")
        with self.assertRaises(MuseLatchError) as cm_proj:
            plain.create_project(
                project_id="p_bad",
                name="误入正式库",
                base_rev=0,
                request_id="plain_p1",
                confirm=True,
            )
        self.assertEqual(cm_proj.exception.code, "DB_PURPOSE_MISMATCH")

        with self.assertRaises(MuseLatchError) as cm_seed:
            plain.seed_from_file(FIXTURES_DIR / "seed_data.json")
        self.assertEqual(cm_seed.exception.code, "DB_PURPOSE_MISMATCH")

        bak = self.tmpdir / "drill_bak.db"
        self.store.backup_create(bak)
        with self.assertRaises(MuseLatchError) as cm_restore:
            plain.backup_restore(bak, confirm=True)
        self.assertEqual(cm_restore.exception.code, "DB_PURPOSE_MISMATCH")

        # Cannot convert existing standard DB into drill DB via init(db_purpose="drill")
        with self.assertRaises(MuseLatchError) as cm_conv:
            plain.init(db_purpose="drill")
        self.assertEqual(cm_conv.exception.code, "DB_PURPOSE_MISMATCH")

        # Ledger rev must remain 0
        self.assertEqual(plain.status()["ledger_rev"], 0)

    def test_09_legacy_unmarked_db_defaults_to_standard(self) -> None:
        legacy_db = self.tmpdir / "legacy_v2.db"
        # Copy drill DB and strip db_purpose from meta to simulate unmarked 0.2/0.2.1 DB
        shutil.copy2(self.db_path, legacy_db)
        conn = sqlite3.connect(str(legacy_db))
        conn.execute("DELETE FROM meta WHERE key = 'db_purpose'")
        conn.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
        conn.commit()
        conn.close()

        legacy = RuleStore(legacy_db)
        # Even before re-running init(), unmarked DB defaults to 'standard'
        self.assertEqual(legacy.status()["db_purpose"], "standard")
        legacy.enable_simulated_auth_for_tests("legacy_sim")
        rev = legacy.status()["ledger_rev"]
        with self.assertRaises(MuseLatchError) as cm:
            legacy.create_project(
                project_id="p_leg",
                name="旧库误写",
                base_rev=rev,
                request_id="leg_p1",
                confirm=True,
            )
        self.assertEqual(cm.exception.code, "DB_PURPOSE_MISMATCH")

        # Migrating via init() sets db_purpose='standard' and rejects init(db_purpose='drill')
        mig = legacy.init()
        self.assertGreaterEqual(mig["schema_version"], 3)
        self.assertEqual(mig["db_purpose"], "standard")
        with self.assertRaises(MuseLatchError) as cm2:
            legacy.init(db_purpose="drill")
        self.assertEqual(cm2.exception.code, "DB_PURPOSE_MISMATCH")

    def test_10_propose_allowed_on_standard_db_and_cli_drill_guard(self) -> None:
        plain_db = self.tmpdir / "cli_plain.db"
        prev_env = os.environ.get("MUSELATCH_ALLOW_SIM_AUTH")
        os.environ["MUSELATCH_ALLOW_SIM_AUTH"] = "1"
        try:
            # CLI default init -> standard
            self.assertEqual(cli.main(["--db", str(plain_db), "init"]), 0)
            plain = RuleStore(plain_db)
            self.assertEqual(plain.status()["db_purpose"], "standard")

            # propose MUST work on standard DB
            prop = plain.propose(
                scope="global",
                rule_key="测试提议",
                raw_text="普通库允许暂存待核实提议。",
                source_type="chat_proposal",
            )
            self.assertIn(prop["status"], ("pending", "needs_verification"))
            self.assertEqual(plain.status()["ledger_rev"], 0)

            # CLI --sim-auth-drill on plain DB MUST fail (wrong-path / standard DB protection)
            code = cli.main(
                [
                    "--db", str(plain_db),
                    "--sim-auth-drill", "cli_bad",
                    "project", "add",
                    "--id", "x1", "--name", "不应成功",
                    "--base-rev", "0", "--request-id", "cli_bad_1", "--confirm",
                ]
            )
            self.assertEqual(code, 1)
            self.assertEqual(plain.status()["ledger_rev"], 0)

            # CLI init --drill creates a valid drill DB
            drill_db = self.tmpdir / "cli_drill.db"
            self.assertEqual(cli.main(["--db", str(drill_db), "init", "--drill"]), 0)
            self.assertEqual(RuleStore(drill_db).status()["db_purpose"], "drill")
            code_ok = cli.main(
                [
                    "--db", str(drill_db),
                    "--sim-auth-drill", "cli_ok",
                    "project", "add",
                    "--id", "x1", "--name", "演练项目",
                    "--base-rev", "0", "--request-id", "cli_ok_1", "--confirm",
                ]
            )
            self.assertEqual(code_ok, 0)
        finally:
            if prev_env is None:
                os.environ.pop("MUSELATCH_ALLOW_SIM_AUTH", None)
            else:
                os.environ["MUSELATCH_ALLOW_SIM_AUTH"] = prev_env

    # ------------------------------------------------------------------
    # Fix #4: Deduplicate unchanged snapshot pushes via content_digest
    # ------------------------------------------------------------------
    def test_11_unchanged_ledger_double_sync_skips_second_push(self) -> None:
        cache_path = self.tmpdir / "space_cache.json"
        adapter = MuseSpaceAdapter(self.store, cache_path=cache_path)
        pushed_payloads: list[dict] = []

        r1 = adapter.sync_readonly_snapshot(
            action_writer=lambda snap: pushed_payloads.append(snap),
            now="2031-07-01T10:00:00+08:00",
        )
        self.assertEqual(r1["status"], "updated")
        self.assertTrue(r1["pushed"])
        self.assertEqual(len(pushed_payloads), 1)

        # Second sync later with unchanged ledger -> MUST NOT call action_writer!
        r2 = adapter.sync_readonly_snapshot(
            action_writer=lambda snap: pushed_payloads.append(snap),
            now="2031-07-01T10:05:00+08:00",
        )
        self.assertEqual(r2["status"], "noop_unchanged")
        self.assertFalse(r2["pushed"])
        self.assertEqual(len(pushed_payloads), 1, "账本未变化时不得重复调用 action_writer")
        self.assertEqual(r2["export_seq"], r1["export_seq"])
        self.assertEqual(r2["content_digest"], r1["content_digest"])

    def test_12_temp_boundary_proposal_and_stale_recovery_trigger_push(self) -> None:
        t0 = "2031-08-01T10:00:00+08:00"
        t_exp = "2031-08-01T11:00:00+08:00"
        t_after = "2031-08-01T11:01:00+08:00"

        self._add_temp_rule(
            key="书单长度",
            text="11:00 到期的临时规则。",
            effective_at=None,
            expires_at=t_exp,
            req_id="r022_sync_tmp_01",
            now=t0,
        )

        cache_path = self.tmpdir / "space_cache2.json"
        adapter = MuseSpaceAdapter(self.store, cache_path=cache_path)
        calls: list[dict] = []

        # 1) Initial sync at 10:00
        res1 = adapter.sync_readonly_snapshot(action_writer=calls.append, now=t0)
        self.assertTrue(res1["pushed"])
        self.assertEqual(len(calls), 1)

        # 2) Same ledger_rev, but crossed temp rule expiry at 11:01 -> MUST push!
        res2 = adapter.sync_readonly_snapshot(action_writer=calls.append, now=t_after)
        self.assertTrue(res2["pushed"])
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(res2["content_digest"], res1["content_digest"])

        # 3) Pending proposal added (same ledger_rev) -> MUST push!
        self.store.propose(
            scope="p:books",
            rule_key="推荐语气",
            raw_text="新增待核实提议应触发快照同步。",
            source_type="chat_proposal",
            now="2031-08-01T11:02:00+08:00",
        )
        res3 = adapter.sync_readonly_snapshot(
            action_writer=calls.append, now="2031-08-01T11:03:00+08:00"
        )
        self.assertTrue(res3["pushed"])
        self.assertEqual(len(calls), 3)

        # 4) Failed push preserves cache marked possibly_stale=True
        self.store.propose(
            scope="p:books",
            rule_key="第二个提议",
            raw_text="触发一次失败同步。",
            source_type="chat_proposal",
            now="2031-08-01T11:04:00+08:00",
        )

        def fail_writer(_snap):
            raise RuntimeError("simulated network down")

        with self.assertRaises(MuseLatchError) as cm_fail:
            adapter.sync_readonly_snapshot(action_writer=fail_writer, now="2031-08-01T11:05:00+08:00")
        self.assertEqual(cm_fail.exception.code, "SYNC_FAILED")
        cached_failed = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertTrue(cached_failed["sync_meta"]["possibly_stale"])

        # 5) Recovery sync succeeds and clears possibly_stale=False
        res4 = adapter.sync_readonly_snapshot(
            action_writer=calls.append, now="2031-08-01T11:06:00+08:00"
        )
        self.assertTrue(res4["pushed"])
        self.assertFalse(res4["possibly_stale"])
        cached_ok = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertFalse(cached_ok["sync_meta"]["possibly_stale"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
