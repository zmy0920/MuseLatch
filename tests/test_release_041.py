"""MuseLatch 0.4.1 Regression Tests — Anti-Stall Silent-Hang Watchdog & Repeat Reminders."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

from muselatch.cli import main as cli_main
from muselatch.patrol import get_patrol_config, run_execution_patrol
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


class TestRelease041AntiStallPatrol(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "standard_041.db"
        self.state_file = Path(self._tmp.name) / "patrol_state_041.json"
        self.store = RuleStore(self.db_path)
        self.store.init(db_purpose="standard")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_overnight_stall_breaks_silence_and_has_required_fields(self) -> None:
        cfg = get_patrol_config()
        self.assertTrue(cfg["stall_detection_enabled"])
        self.assertEqual(cfg["stall_timeout_minutes"], 30)
        self.assertEqual(cfg["repeat_reminder_minutes"], 30)

        rev_before = self.store.status()["ledger_rev"]
        stalled_task = {
            "task_id": "t-ml040-handoff",
            "title": "0.4.0 包下载后汇报与推进",
            "status": "running",
            "last_report_at": "2026-12-21T00:00:00+08:00",
            "stuck_at": "下载完 0.4.0 zip 后未继续推送或汇报进展",
            "tried": ["已下载 MuseLatch-0.4.0.zip", "校验 SHA-256"],
            "decision_needed": "请维护者拍板是直接推 GitHub 联调，还是先补齐本地测试",
            "user_replied": False,
        }

        # Exact overnight bug scenario: events=[] yet a task stalled for 8 hours (480 min)!
        res = run_execution_patrol(
            self.store,
            events=[],
            tasks=[stalled_task],
            now="2026-12-21T08:00:00+08:00",
            state_file=self.state_file,
        )
        self.assertEqual(self.store.status()["ledger_rev"], rev_before)
        self.assertTrue(res["read_only"])
        self.assertEqual(res["status"], "alert_stalled")
        self.assertFalse(res["silent"])
        self.assertTrue(res["emit_report"])
        self.assertEqual(res["cadence"]["activity_level"], "executing")
        self.assertEqual(res["cadence"]["interval_minutes"], 5)
        self.assertEqual(res["counts"]["pending_verification"], 1)
        self.assertEqual(len(res["stalled_alerts"]), 1)
        self.assertEqual(len(res["reminders_due"]), 1)

        al = res["stalled_alerts"][0]
        self.assertEqual(al["stalled_minutes"], 480)
        self.assertEqual(al["reminder_count"], 1)
        self.assertTrue(al["should_remind_now"])
        self.assertIn("卡在哪：", al["message"])
        self.assertIn("试过什么：", al["message"])
        self.assertIn("要拍板什么：", al["message"])
        self.assertIn("第 1 次提醒", al["message"])
        self.assertIn("下载完 0.4.0 zip", al["message"])

    def test_02_repeat_reminder_cooldown_escalation_and_stop_on_reply(self) -> None:
        task = {
            "task_id": "t-repeat",
            "title": "等待联调确认",
            "status": "blocked",
            "last_report_at": "2026-12-21T08:00:00+08:00",
            "stuck_at": "GitHub Actions 权限待确认",
            "tried": ["检查本地构建脚本"],
            "decision_needed": "请拍板由哪台机器执行推送",
            "user_replied": False,
        }
        # First alert at 08:40 (40 min stalled)
        r1 = run_execution_patrol(
            self.store,
            events=[],
            tasks=[task],
            now="2026-12-21T08:40:00+08:00",
            state_file=self.state_file,
        )
        self.assertEqual(len(r1["reminders_due"]), 1)
        self.assertEqual(r1["stalled_alerts"][0]["reminder_count"], 1)

        # 10 min later (08:50): still stalled alert active, but within 30-min repeat cooldown
        r2 = run_execution_patrol(
            self.store,
            events=[],
            tasks=[task],
            now="2026-12-21T08:50:00+08:00",
            state_file=self.state_file,
        )
        self.assertEqual(len(r2["stalled_alerts"]), 1)
        self.assertEqual(len(r2["reminders_due"]), 0)
        self.assertFalse(r2["stalled_alerts"][0]["should_remind_now"])
        self.assertEqual(r2["stalled_alerts"][0]["reminder_count"], 1)

        # 35 min after first alert (09:15): user STILL has not replied -> reminder #2 fires!
        r3 = run_execution_patrol(
            self.store,
            events=[],
            tasks=[task],
            now="2026-12-21T09:15:00+08:00",
            state_file=self.state_file,
        )
        self.assertEqual(len(r3["reminders_due"]), 1)
        self.assertTrue(r3["stalled_alerts"][0]["should_remind_now"])
        self.assertEqual(r3["stalled_alerts"][0]["reminder_count"], 2)
        self.assertIn("第 2 次提醒", r3["stalled_alerts"][0]["message"])

        # User replies -> alert cleared and patrol goes quiet!
        replied_task = dict(task, user_replied=True)
        r4 = run_execution_patrol(
            self.store,
            events=[],
            tasks=[replied_task],
            now="2026-12-21T09:20:00+08:00",
            state_file=self.state_file,
        )
        self.assertEqual(len(r4["stalled_alerts"]), 0)
        self.assertEqual(len(r4["reminders_due"]), 0)
        self.assertTrue(r4["silent"])
        self.assertEqual(r4["status"], "silent_no_new")

    def test_03_http_and_cli_stall_alert(self) -> None:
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
                    "at": "2026-12-21T10:00:00+08:00",
                    "tasks": [
                        {
                            "task_id": "http-stall-1",
                            "title": "巡查 HTTP 停滞测试",
                            "status": "running",
                            "last_report_at": "2026-12-21T09:00:00+08:00",
                            "stuck_at": "等待接口返回",
                            "tried": "重试一次",
                            "decision_needed": "是否切换备用节点",
                        }
                    ],
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(body["data"]["status"], "alert_stalled")
            self.assertFalse(body["data"]["silent"])
            self.assertEqual(len(body["data"]["stalled_alerts"]), 1)
        finally:
            srv.shutdown()
            srv.server_close()

        rc = cli_main([
            "--db", str(self.db_path),
            "--json",
            "patrol",
            "--at", "2026-12-21T10:00:00+08:00",
            "--tasks-json", json.dumps([{
                "task_id": "cli-stall-1",
                "title": "CLI 停滞任务",
                "status": "running",
                "last_report_at": "2026-12-21T08:00:00+08:00",
                "stuck_at": "停滞在打包步骤",
                "tried": ["重新校验文件"],
                "decision_needed": "确认是否继续发布",
            }], ensure_ascii=False),
        ])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
