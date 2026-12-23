"""MuseLatch 0.4.0 Regression Tests — Read-Only Execution Patrol & Dynamic Cadence."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

from muselatch.auth import generate_keypair, sign_approval_receipt
from muselatch.cli import main as cli_main
from muselatch.patrol import get_patrol_config, resolve_patrol_cadence, run_execution_patrol
from muselatch.store import RuleStore
from muselatch_web import create_server


def _sign(kp: dict, ch: dict) -> dict:
    return sign_approval_receipt(
        private_seed_b64=kp["private_seed_b64"],
        key_id=kp["key_id"],
        operation=ch["operation"],
        target_payload=ch["target_payload"],
        base_rev=int(ch["base_rev"]),
    )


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


class TestRelease040ExecutionPatrol(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "standard_040.db"
        self.state_file = Path(self._tmp.name) / "patrol_state.json"
        self.store = RuleStore(self.db_path)
        self.store.init(db_purpose="standard")
        priv, pub = generate_keypair()
        self.kp = {"key_id": "yan-patrol-040", "private_seed_b64": priv, "public_key_b64": pub}
        self.store.bind_approver_pubkey(key_id=self.kp["key_id"], pubkey=self.kp["public_key_b64"])

        # Seed 1 active rule and 1 paused rule on standard DB via real Ed25519 receipts
        self.active_rule_id = self._apply_rule("书单格式", "每次推荐不超过 3 本书。")
        self.paused_rule_id = self._apply_rule("申请不回复一直提醒", "重要申请无回复持续提醒。", params={"ui_control": "toggle"})
        ch_pause = self.store.build_approval_challenge(
            operation="set_rule_status",
            target_payload={"rule_id": self.paused_rule_id, "target_status": "paused"},
        )
        self.store.set_rule_status(
            rule_id=self.paused_rule_id,
            target_status="paused",
            base_rev=self.store.status()["ledger_rev"],
            request_id="req-pause-040",
            confirm=True,
            approval_receipt=_sign(self.kp, ch_pause),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _apply_rule(self, rule_key: str, raw_text: str, params: dict | None = None) -> str:
        prop = self.store.propose(
            scope="global",
            rule_key=rule_key,
            raw_text=raw_text,
            params=params,
            source_type="space_proposal",
            source_ref="test_040",
        )
        brev = self.store.status()["ledger_rev"]
        pv = self.store.preview_put(proposal_id=prop["id"], base_rev=brev)
        ch = self.store.build_approval_challenge(
            operation="apply_proposal",
            target_payload={"proposal_id": prop["id"], "preview_hash": pv["preview_hash"]},
        )
        applied = self.store.apply_put(
            proposal_id=prop["id"],
            base_rev=brev,
            request_id=f"req-apply-{prop['id']}",
            confirm=True,
            preview_hash=pv["preview_hash"],
            ack_verification=True,
            approval_receipt=_sign(self.kp, ch),
        )
        return applied.get("id") or applied["after"]["id"]

    def test_01_default_on_and_dynamic_cadence(self) -> None:
        cfg = get_patrol_config()
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["read_only"])
        self.assertEqual(cfg["cadence_minutes"]["executing"], 5)
        self.assertEqual(cfg["cadence_minutes"]["normal"], 10)
        self.assertEqual(cfg["cadence_minutes"]["low"], 15)
        self.assertIsNone(cfg["cadence_minutes"]["idle"])

        c_exec = resolve_patrol_cadence(activity_level="auto", new_events_count=1, has_active_tasks=True)
        self.assertEqual(c_exec["interval_minutes"], 5)
        self.assertFalse(c_exec["silent"])

        c_norm = resolve_patrol_cadence(activity_level="auto", new_events_count=3, has_active_tasks=False)
        self.assertEqual(c_norm["interval_minutes"], 10)
        self.assertFalse(c_norm["silent"])

        c_low = resolve_patrol_cadence(activity_level="auto", new_events_count=1, has_active_tasks=False)
        self.assertEqual(c_low["interval_minutes"], 15)
        self.assertFalse(c_low["silent"])

        c_idle = resolve_patrol_cadence(activity_level="auto", new_events_count=0, has_active_tasks=False)
        self.assertIsNone(c_idle["interval_minutes"])
        self.assertTrue(c_idle["silent"])

    def test_02_four_classifications_read_only_and_silent_dedup(self) -> None:
        rev_before = self.store.status()["ledger_rev"]
        events = [
            {"event_id": "e1", "rule_key": "书单格式", "summary": "推荐了 3 本书", "compliant": True},
            {"event_id": "e2", "rule_key": "书单格式", "summary": "推荐了 5 本书", "compliant": False, "reason": "超过 3 本限制"},
            {"event_id": "e3", "rule_key": "申请不回复一直提醒", "summary": "触发提醒检查", "status": "unknown"},
            {"event_id": "e4", "rule_key": "未登记的新规则键", "summary": "尝试执行未覆盖动作"},
        ]
        res = run_execution_patrol(self.store, events=events, state_file=self.state_file)
        rev_after = self.store.status()["ledger_rev"]
        self.assertEqual(rev_before, rev_after)
        self.assertTrue(res["read_only"])
        self.assertEqual(res["status"], "checked")
        self.assertFalse(res["silent"])
        self.assertTrue(res["emit_report"])
        self.assertEqual(res["counts"], {
            "normal": 1,
            "violation": 1,
            "pending_verification": 1,
            "uncovered": 1,
        })
        labels = {it["event_id"]: it["category_label"] for it in res["items"]}
        self.assertEqual(labels, {
            "e1": "正常",
            "e2": "违规",
            "e3": "待核实",
            "e4": "未覆盖",
        })

        # Second patrol with identical events and no new items -> silent!
        res_silent = run_execution_patrol(self.store, events=events, state_file=self.state_file)
        self.assertEqual(res_silent["status"], "silent_no_new")
        self.assertTrue(res_silent["silent"])
        self.assertFalse(res_silent["emit_report"])
        self.assertEqual(res_silent["cadence"]["activity_level"], "idle")

        # Empty patrol -> silent!
        res_empty = run_execution_patrol(self.store, events=[])
        self.assertTrue(res_empty["silent"])
        self.assertEqual(res_empty["status"], "silent_no_new")

    def test_03_http_api_and_cli_patrol(self) -> None:
        srv = create_server(self.store, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        try:
            st_cfg, cfg = _http_json(f"{base}/api/patrol/config", "GET")
            self.assertEqual(st_cfg, 200)
            self.assertTrue(cfg["data"]["enabled"])
            self.assertTrue(cfg["data"]["read_only"])

            st_run, ran = _http_json(
                f"{base}/api/patrol/run",
                "POST",
                {
                    "activity_level": "executing",
                    "has_active_tasks": True,
                    "events": [
                        {"event_id": "h1", "rule_key": "书单格式", "compliant": True},
                    ],
                },
            )
            self.assertEqual(st_run, 200)
            self.assertEqual(ran["data"]["cadence"]["interval_minutes"], 5)
            self.assertEqual(ran["data"]["counts"]["normal"], 1)
        finally:
            srv.shutdown()
            srv.server_close()

        rc = cli_main([
            "--db", str(self.db_path),
            "--json",
            "patrol",
            "--events-json", json.dumps([{"event_id": "c1", "rule_key": "书单格式", "compliant": False}], ensure_ascii=False),
        ])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
