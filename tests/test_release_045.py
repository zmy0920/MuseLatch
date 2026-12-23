"""MuseLatch 0.4.5 P0 Event-Source Reliability & Receipt Parsing Tests.

Verifies all GPT P0 rulings & regression scenarios:
1. Unknown 23:44 batch receipt format -> preserved verbatim, marked `uncovered` (>0), alerts immediately, never silent.
2. Known formats (`start_end_intervals`, `timestamp_list`, `slash_time_chain`) -> parses 27 comment events (15+12):
   10 violations (23-28s) in 23:44 batch + 12 normal in compliant batch, matching audit log item-for-item.
3. Collector heartbeat vs business events separated: fresh collector heartbeat does NOT hide missing business events;
   execution record without corresponding business events immediately raises P0 `execution_without_events` alert.
4. Consecutive 2-round collector failure immediately raises P0 `consecutive_collector_failure` alert; recovery resets streak.
5. Minute-level precision guard: 示例帖子 1770s / minute-truncated timestamps route to `pending_verification`,
   never false-positive `violation`.
6. P1 coverage scope truthfully marks `comment_style` & `global_rule` as manual spot-check, plus CLI & HTTP integration.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from muselatch.cli import main as cli_main
from muselatch.patrol import CallablePatrolCollector, get_patrol_config, run_execution_patrol
from muselatch.patrol_ingest import parse_batch_receipt
from muselatch.store import RuleStore
from muselatch_web import create_server


class TestRelease045Reliability(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "patrol_045.db"
        self.store = RuleStore(self.db_path)
        self.store.init(db_purpose="standard")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_unknown_2344_receipt_marked_uncovered_and_alerts_never_silent(self) -> None:
        raw_unknown = "【新回执v9】2026-12-22 23:44 外评批量完成：共15条，明细见内部缓存#8821"
        res = run_execution_patrol(
            self.store,
            receipts=[{"batch_id": "batch-2344-unknown", "collector": "x_comment_collector", "raw_text": raw_unknown}],
            now="2026-12-22T23:55:00+08:00",
        )
        # MUST NOT be silent and uncovered MUST NOT be 0
        self.assertFalse(res["silent"])
        self.assertTrue(res["emit_report"])
        self.assertGreaterEqual(res["counts"]["uncovered"], 1)
        self.assertEqual(res["cadence"]["interval_minutes"], 5)

        # Raw text preserved verbatim
        self.assertEqual(len(res["unknown_receipts"]), 1)
        self.assertEqual(res["unknown_receipts"][0]["raw_text"], raw_unknown)

        # P0 alert emitted
        alert_types = [a["alert_type"] for a in res["reliability_alerts"]]
        self.assertIn("unknown_receipt_format", alert_types)
        uncovered_items = [it for it in res["items"] if it["category"] == "uncovered"]
        self.assertTrue(any(it.get("raw_text") == raw_unknown for it in uncovered_items))

    def test_02_known_formats_27_comments_10_violations_and_12_normal(self) -> None:
        # Batch A (23:44 batch, 15 comments): Format 1 (起止时间 + 间隔序列)
        # Item 1 (first, normal) + 4 compliant intervals (35,34,32,31s -> normal)
        # + 10 violating intervals (23-28s -> 10 violations)
        batch_a_intervals = [35, 34, 32, 31, 23, 24, 25, 26, 27, 28, 24, 26, 25, 27]
        self.assertEqual(len(batch_a_intervals), 14)  # 15 items -> 14 intervals
        receipt_a = {
            "batch_id": "batch-2344-15",
            "collector": "x_comment_collector",
            "format": "start_end_intervals",
            "start_time": "2026-12-22T23:44:00+08:00",
            "end_time": "2026-12-22T23:50:27+08:00",
            "intervals_seconds": batch_a_intervals,
        }

        # Batch B (12 compliant comments, all intervals >= 32s): Format 2 (发送时间逐条列表)
        ts_b = [
            "2026-12-22T23:00:00+08:00",
            "2026-12-22T23:00:35+08:00",
            "2026-12-22T23:01:10+08:00",
            "2026-12-22T23:01:45+08:00",
            "2026-12-22T23:02:20+08:00",
            "2026-12-22T23:02:55+08:00",
            "2026-12-22T23:03:30+08:00",
            "2026-12-22T23:04:05+08:00",
            "2026-12-22T23:04:40+08:00",
            "2026-12-22T23:05:15+08:00",
            "2026-12-22T23:05:50+08:00",
            "2026-12-22T23:06:25+08:00",
        ]
        self.assertEqual(len(ts_b), 12)
        receipt_b = {
            "batch_id": "batch-2300-12",
            "collector": "x_comment_collector",
            "format": "timestamp_list",
            "timestamps": ts_b,
        }

        res = run_execution_patrol(
            self.store,
            receipts=[receipt_a, receipt_b],
            now="2026-12-22T23:55:00+08:00",
        )
        self.assertEqual(len(res["items"]), 27)
        self.assertEqual(res["counts"]["violation"], 10)
        self.assertEqual(res["counts"]["normal"], 17)  # 5 from batch A + 12 from batch B
        self.assertEqual(res["counts"]["uncovered"], 0)

        # Verify item-for-item audit alignment
        batch_a_items = [it for it in res["items"] if it["event_id"].startswith("batch-2344-15:")]
        batch_b_items = [it for it in res["items"] if it["event_id"].startswith("batch-2300-12:")]
        self.assertEqual(len(batch_a_items), 15)
        self.assertEqual(len(batch_b_items), 12)
        self.assertTrue(all(it["category"] == "normal" for it in batch_a_items[:5]))
        self.assertTrue(all(it["category"] == "violation" for it in batch_a_items[5:]))
        self.assertTrue(all(it["category"] == "normal" for it in batch_b_items))

        # Verify Format 3 (斜杠时间链) parses identically
        slash_receipt = "23:44:00/23:44:35/23:45:00/23:45:25"
        parsed_slash = parse_batch_receipt(slash_receipt, default_date="2026-12-22")
        self.assertTrue(parsed_slash["ok"])
        self.assertEqual(parsed_slash["format"], "slash_time_chain")
        self.assertEqual(len(parsed_slash["events"]), 4)
        res_slash = run_execution_patrol(self.store, receipts=[slash_receipt], now="2026-12-22T23:50:00+08:00")
        # 35s normal, 25s violation, 25s violation (+ first normal) -> 2 normal, 2 violation
        self.assertEqual(res_slash["counts"]["normal"], 2)
        self.assertEqual(res_slash["counts"]["violation"], 2)

    def test_03_heartbeat_vs_business_events_separated_and_exec_without_events(self) -> None:
        # Scenario A: Collector heartbeat is FRESH (1 min ago), but execution_records shows 23:44 batch ran with 0 events!
        res = run_execution_patrol(
            self.store,
            events=[],
            collector_heartbeats=[
                {
                    "collector": "x_comment_collector",
                    "last_heartbeat_at": "2026-12-22T23:54:00+08:00",
                    "status": "ok",
                    "last_business_event_at": "2026-12-22T23:17:00+08:00",
                }
            ],
            execution_records=[
                {
                    "execution_id": "exec-2344",
                    "collector": "x_comment_collector",
                    "executed_at": "2026-12-22T23:44:00+08:00",
                    "expected_event_count": 15,
                    "event_type": "comment_interval",
                    "summary": "23:44 批 15 条外评",
                }
            ],
            now="2026-12-22T23:55:00+08:00",
        )
        # Heartbeat layer: alive, NO heartbeat alert
        self.assertEqual(len(res["collector_heartbeat_status"]), 1)
        self.assertTrue(res["collector_heartbeat_status"][0]["heartbeat_alive"])
        self.assertEqual(res["collector_heartbeat_alerts"], [])

        # Business event layer: MUST alert immediately, MUST NOT be silent or normal!
        self.assertFalse(res["silent"])
        self.assertTrue(res["emit_report"])
        self.assertEqual(len(res["business_event_alerts"]), 1)
        self.assertEqual(res["business_event_alerts"][0]["alert_type"], "execution_without_events")
        self.assertEqual(res["counts"]["uncovered"], 1)
        self.assertEqual(res["counts"]["normal"], 0)
        self.assertEqual(res["cadence"]["interval_minutes"], 5)

        # Scenario B: Collector heartbeat itself is STALE (20 min > 15 min) -> heartbeat alert fires independently
        res_stale = run_execution_patrol(
            self.store,
            collector_heartbeats=[
                {
                    "collector": "x_comment_collector",
                    "last_heartbeat_at": "2026-12-22T23:35:00+08:00",
                    "status": "ok",
                }
            ],
            now="2026-12-22T23:55:00+08:00",
        )
        self.assertFalse(res_stale["collector_heartbeat_status"][0]["heartbeat_alive"])
        self.assertEqual(len(res_stale["collector_heartbeat_alerts"]), 1)
        self.assertEqual(res_stale["collector_heartbeat_alerts"][0]["alert_type"], "collector_heartbeat_stale")
        self.assertFalse(res_stale["silent"])

    def test_04_consecutive_two_round_collector_failure_alert(self) -> None:
        state_file = self.root / "consec_fail_state.json"
        failing_col = CallablePatrolCollector("x_collector", lambda **_: {"ok": False, "error": "timeout"})
        ok_col = CallablePatrolCollector("x_collector", lambda **_: {"ok": True, "events": [], "tasks": []})

        # Round 1: 1st failure -> uncovered, streak=1, no consecutive_collector_failure yet
        r1 = run_execution_patrol(self.store, collectors=[failing_col], state_file=state_file, now="2026-12-22T23:45:00+08:00")
        self.assertEqual(r1["consecutive_collector_failures"]["x_collector"], 1)
        self.assertNotIn("consecutive_collector_failure", [a["alert_type"] for a in r1["reliability_alerts"]])
        self.assertGreaterEqual(r1["counts"]["uncovered"], 1)

        # Round 2: 2nd consecutive failure -> immediate P0 consecutive_collector_failure alert!
        r2 = run_execution_patrol(self.store, collectors=[failing_col], state_file=state_file, now="2026-12-22T23:50:00+08:00")
        self.assertEqual(r2["consecutive_collector_failures"]["x_collector"], 2)
        self.assertIn("consecutive_collector_failure", [a["alert_type"] for a in r2["reliability_alerts"]])
        self.assertFalse(r2["silent"])
        self.assertEqual(r2["cadence"]["interval_minutes"], 5)

        # Round 3: Collector succeeds -> failure streak resets to 0
        r3 = run_execution_patrol(self.store, collectors=[ok_col], state_file=state_file, now="2026-12-22T23:55:00+08:00")
        self.assertEqual(r3["consecutive_collector_failures"]["x_collector"], 0)
        self.assertEqual(r3["reliability_alerts"], [])

    def test_05_minute_level_precision_pending_verification_ente_photos(self) -> None:
        # 示例帖子 case: 1770s (29m30s) vs 1800s (30m) threshold at minute precision -> pending_verification, NOT violation!
        events = [
            {
                "event_id": "sample_min_1770",
                "event_type": "post_interval",
                "rule_key": "主帖间隔",
                "interval_seconds": 1770,
                "min_interval_seconds": 1800,
                "time_precision": "minute",
            },
            {
                "event_id": "ente_min_1740",
                "event_type": "post_interval",
                "rule_key": "主帖间隔",
                "sent_at": "2026-12-22T23:29+08:00",
                "prev_sent_at": "2026-12-22T23:00+08:00",
                "min_interval_seconds": 1800,
                "time_precision": "minute",
            },
            {
                "event_id": "sample_sec_1770",
                "event_type": "post_interval",
                "rule_key": "主帖间隔",
                "interval_seconds": 1770,
                "min_interval_seconds": 1800,
                "time_precision": "second",
            },
        ]
        res = run_execution_patrol(self.store, events=events, now="2026-12-22T23:55:00+08:00")
        by_id = {it["event_id"]: it for it in res["items"]}
        self.assertEqual(by_id["sample_min_1770"]["category"], "pending_verification")
        self.assertEqual(by_id["ente_min_1740"]["category"], "pending_verification")
        self.assertEqual(by_id["sample_sec_1770"]["category"], "violation")

        # Minute-level slash chain ("23:44/23:45/23:46") on 30s comment threshold -> pending_verification, not violation
        res_min_chain = run_execution_patrol(self.store, receipts=["23:44/23:45/23:46"], now="2026-12-22T23:55:00+08:00")
        self.assertEqual(res_min_chain["counts"]["normal"], 1)  # first item
        self.assertEqual(res_min_chain["counts"]["pending_verification"], 2)
        self.assertEqual(res_min_chain["counts"]["violation"], 0)

    def test_06_p1_coverage_scope_and_http_cli_integration(self) -> None:
        rev_before = self.store.status()["ledger_rev"]
        cfg = get_patrol_config()
        self.assertEqual(cfg["patrol_rules_version"], "0.4.5")
        scope = cfg["coverage_scope"]
        self.assertIn("approval_release", scope["automated_p1_priority"])
        self.assertIn("interaction_boundary", scope["automated_p1_priority"])
        self.assertIn("comment_style", scope["manual_spot_check_only"])
        self.assertIn("global_rule", scope["manual_spot_check_only"])

        # CLI with --receipts-file and --execution-records-file
        rc_file = self.root / "receipts.json"
        rc_file.write_text(json.dumps(["23:44:00/23:44:35/23:45:00"], ensure_ascii=False), encoding="utf-8")
        ex_file = self.root / "execs.json"
        ex_file.write_text(json.dumps([{"execution_id": "exec-missing", "expected_event_count": 3}], ensure_ascii=False), encoding="utf-8")
        rc = cli_main([
            "--db", str(self.db_path), "--json", "patrol",
            "--receipts-file", str(rc_file),
            "--execution-records-file", str(ex_file),
            "--at", "2026-12-22T23:55:00+08:00",
        ])
        self.assertEqual(rc, 0)

        # HTTP POST /api/patrol/run with receipts + execution_records + collector_heartbeats
        server = create_server(self.store, host="127.0.0.1", port=0)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            payload = {
                "receipts": [{"batch_id": "http-unknown", "raw_text": "未知格式回执#1"}],
                "collector_heartbeats": [{"collector": "c1", "last_heartbeat_at": "2026-12-22T23:54:00+08:00", "status": "ok"}],
                "execution_records": [{"execution_id": "http-exec-1", "collector": "c1", "expected_event_count": 5}],
                "at": "2026-12-22T23:55:00+08:00",
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/patrol/run",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            d = data["data"]
            self.assertFalse(d["silent"])
            self.assertEqual(d["counts"]["uncovered"], 2)
            self.assertEqual(len(d["unknown_receipts"]), 1)
            self.assertEqual(len(d["business_event_alerts"]), 2)
        finally:
            server.shutdown()
            server.server_close()

        # Strictly read-only
        self.assertEqual(self.store.status()["ledger_rev"], rev_before)


if __name__ == "__main__":
    unittest.main()
