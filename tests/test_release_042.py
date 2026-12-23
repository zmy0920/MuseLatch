"""MuseLatch 0.4.2 Regression Tests — No-Heartbeat (First-Observed Timer) & Generic Collectors."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

from muselatch.cli import main as cli_main
from muselatch.patrol import (
    CallablePatrolCollector,
    JsonFilePatrolCollector,
    get_patrol_config,
    run_execution_patrol,
)
from muselatch.store import RuleStore
from muselatch_web import create_server


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urlrequest.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urlrequest.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urlerror.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestRelease042PatrolEnhancements(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "standard_042.db"
        self.state_file = Path(self._tmp.name) / "patrol_state_042.json"
        self.store = RuleStore(self.db_path)
        self.store.init(db_purpose="standard")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_no_heartbeat_first_observed_timer_avoids_false_positive(self) -> None:
        cfg = get_patrol_config()
        self.assertTrue(cfg["no_heartbeat_detection_enabled"])
        self.assertEqual(cfg["schema_version"], "muselatch-patrol/0.4.2")

        task_no_hb = {
            "task_id": "t-hb-01",
            "title": "无心跳测试任务",
            "status": "running",
            # No last_report_at, no started_at
        }

        # 1st observation at 08:00 -> MUST record first_observed_at, MUST NOT alert (avoid false positive)
        r1 = run_execution_patrol(
            self.store,
            events=[],
            tasks=[task_no_hb],
            now="2026-12-22T08:00:00+08:00",
            state_file=self.state_file,
        )
        self.assertEqual(len(r1["stalled_alerts"]), 0)
        self.assertTrue(r1["silent"])
        self.assertIn("t-hb-01", r1["first_observed_tasks"])

        # 15 min later (08:15) -> still under 30-min timeout -> MUST NOT alert
        r2 = run_execution_patrol(
            self.store,
            events=[],
            tasks=[task_no_hb],
            now="2026-12-22T08:15:00+08:00",
            state_file=self.state_file,
        )
        self.assertEqual(len(r2["stalled_alerts"]), 0)
        self.assertTrue(r2["silent"])

        # 35 min after first observation (08:35) -> triggers no_heartbeat alert!
        r3 = run_execution_patrol(
            self.store,
            events=[],
            tasks=[task_no_hb],
            now="2026-12-22T08:35:00+08:00",
            state_file=self.state_file,
        )
        self.assertFalse(r3["silent"])
        self.assertTrue(r3["emit_report"])
        self.assertEqual(r3["status"], "alert_stalled")
        self.assertEqual(len(r3["stalled_alerts"]), 1)
        al = r3["stalled_alerts"][0]
        self.assertEqual(al["alert_type"], "no_heartbeat")
        self.assertEqual(al["stalled_minutes"], 35)
        self.assertEqual(al["reminder_count"], 1)
        self.assertIn("从未收到心跳", al["message"])
        self.assertIn("卡在哪：", al["message"])
        self.assertIn("试过什么：", al["message"])
        self.assertIn("要拍板什么：", al["message"])

        # Heartbeat arrives at 08:40 -> clears first_observed_tasks and reminder!
        r4 = run_execution_patrol(
            self.store,
            events=[],
            tasks=[dict(task_no_hb, last_report_at="2026-12-22T08:40:00+08:00")],
            now="2026-12-22T08:40:00+08:00",
            state_file=self.state_file,
        )
        self.assertEqual(len(r4["stalled_alerts"]), 0)
        self.assertNotIn("t-hb-01", r4["first_observed_tasks"])
        self.assertTrue(r4["silent"])

    def test_02_generic_collector_failure_reports_uncovered_never_silent(self) -> None:
        rev_before = self.store.status()["ledger_rev"]

        def broken_fn(**_kwargs):
            raise RuntimeError("连接超时：无法拉取空间日志")

        def soft_fail_fn(**_kwargs):
            return {"ok": False, "error": "权限不足 403"}

        missing_file = Path(self._tmp.name) / "missing_events.json"
        collectors = [
            CallablePatrolCollector("space_logs", broken_fn),
            CallablePatrolCollector("chat_feed", soft_fail_fn),
            JsonFilePatrolCollector(name="local_events", events_file=missing_file),
        ]

        res = run_execution_patrol(
            self.store,
            collectors=collectors,
            now="2026-12-22T09:00:00+08:00",
        )
        self.assertEqual(self.store.status()["ledger_rev"], rev_before)
        self.assertTrue(res["read_only"])
        self.assertFalse(res["silent"])
        self.assertTrue(res["emit_report"])
        self.assertEqual(res["status"], "alert_collector_error")
        self.assertEqual(res["cadence"]["interval_minutes"], 5)
        self.assertEqual(len(res["collector_errors"]), 3)
        self.assertEqual(res["counts"]["uncovered"], 3)
        for it in res["items"]:
            self.assertEqual(it["category"], "uncovered")
            self.assertEqual(it["category_label"], "未覆盖")
            self.assertEqual(it["source"], "collector_failure")

    def test_03_http_and_cli_collector_failure_handling(self) -> None:
        srv = create_server(self.store, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        try:
            st, body = _http_json(
                f"{base}/api/patrol/run",
                "POST",
                {
                    "events": [],
                    "collector_errors": [{"collector": "github_feed", "error": "HTTP 502"}],
                },
            )
            self.assertEqual(st, 200)
            self.assertFalse(body["data"]["silent"])
            self.assertEqual(body["data"]["status"], "alert_collector_error")
            self.assertEqual(body["data"]["counts"]["uncovered"], 1)
        finally:
            srv.shutdown()
            srv.server_close()

        rc = cli_main([
            "--db", str(self.db_path),
            "--json",
            "patrol",
            "--events-file", str(Path(self._tmp.name) / "nonexistent.json"),
        ])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
