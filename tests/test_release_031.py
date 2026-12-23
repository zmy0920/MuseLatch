"""MuseLatch 0.3.1 Regression Tests — Quick Toggle Rules & Whitelist Export."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

from muselatch.auth import generate_keypair, sign_approval_receipt
from muselatch.store import RuleStore
from muselatch.sync import export_snapshot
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


class TestRelease031QuickToggles(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "standard_031.db"
        self.store = RuleStore(self.db_path)
        self.store.init(db_purpose="standard")
        priv, pub = generate_keypair()
        self.kp = {"key_id": "yan-test-031", "private_seed_b64": priv, "public_key_b64": pub}
        self.store.bind_approver_pubkey(key_id=self.kp["key_id"], pubkey=self.kp["public_key_b64"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_toggle_rule_whitelist_export_and_no_param_leak(self) -> None:
        prop = self.store.propose(
            scope="global",
            rule_key="申请不回复一直提醒",
            raw_text="当发起重要申请且对方未回复时，持续按周期提醒跟进。",
            params={"ui_control": "toggle", "internal_secret": "must-never-leak"},
            source_type="space_proposal",
            source_ref="web_ui_031",
        )
        brev = self.store.status()["ledger_rev"]
        pv = self.store.preview_put(proposal_id=prop["id"], base_rev=brev)
        ch = self.store.build_approval_challenge(
            operation="apply_proposal",
            target_payload={"proposal_id": prop["id"], "preview_hash": pv["preview_hash"]},
        )
        rcpt = _sign(self.kp, ch)
        self.store.apply_put(
            proposal_id=prop["id"],
            base_rev=brev,
            request_id="req-apply-toggle-1",
            confirm=True,
            preview_hash=pv["preview_hash"],
            ack_verification=True,
            approval_receipt=rcpt,
        )

        # Also add a normal non-toggle rule
        prop2 = self.store.propose(
            scope="global",
            rule_key="书单格式",
            raw_text="每次推荐不超过 3 本书。",
            params={"limit": 3},
            source_type="space_proposal",
            source_ref="web_ui_031",
        )
        brev2 = self.store.status()["ledger_rev"]
        pv2 = self.store.preview_put(proposal_id=prop2["id"], base_rev=brev2)
        ch2 = self.store.build_approval_challenge(
            operation="apply_proposal",
            target_payload={"proposal_id": prop2["id"], "preview_hash": pv2["preview_hash"]},
        )
        rcpt2 = _sign(self.kp, ch2)
        self.store.apply_put(
            proposal_id=prop2["id"],
            base_rev=brev2,
            request_id="req-apply-normal-1",
            confirm=True,
            preview_hash=pv2["preview_hash"],
            ack_verification=True,
            approval_receipt=rcpt2,
        )

        snap = export_snapshot(self.store)
        snap_text = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("must-never-leak", snap_text)

        rules_by_key = {r["key"]: r for r in snap["rules"]}
        self.assertEqual(rules_by_key["申请不回复一直提醒"]["ui_control"], "toggle")
        self.assertIsNone(rules_by_key["书单格式"]["ui_control"])

        nero_by_key = {r["key"]: r for r in snap["nero_state"]["rules"]}
        self.assertEqual(nero_by_key["申请不回复一直提醒"]["ui_control"], "toggle")
        self.assertEqual(nero_by_key["申请不回复一直提醒"]["status"], "active")
        self.assertIsNone(nero_by_key["书单格式"]["ui_control"])

    def test_02_http_toggle_pause_replay_and_restore_standard_db(self) -> None:
        # Stage and apply a toggle rule first
        prop = self.store.propose(
            scope="global",
            rule_key="申请不回复一直提醒",
            raw_text="申请未获回复时每 4 小时提醒一次。",
            params={"ui_control": "toggle"},
            source_type="space_proposal",
            source_ref="web_ui_031",
        )
        brev = self.store.status()["ledger_rev"]
        pv = self.store.preview_put(proposal_id=prop["id"], base_rev=brev)
        ch = self.store.build_approval_challenge(
            operation="apply_proposal",
            target_payload={"proposal_id": prop["id"], "preview_hash": pv["preview_hash"]},
        )
        rcpt = _sign(self.kp, ch)
        applied = self.store.apply_put(
            proposal_id=prop["id"],
            base_rev=brev,
            request_id="req-toggle-setup",
            confirm=True,
            preview_hash=pv["preview_hash"],
            ack_verification=True,
            approval_receipt=rcpt,
        )
        rule_id = applied.get("id") or applied["after"]["id"]

        srv = create_server(self.store, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # 1. Pause without receipt -> AUTH_REQUIRED + set_rule_status challenge
            st1, body1 = _http_json(f"{base}/api/pause", "POST", {"rule_id": rule_id})
            self.assertEqual(st1, 403)
            self.assertEqual(body1["error"]["code"], "AUTH_REQUIRED")
            challenge_pause = body1["approval_challenge"]
            self.assertEqual(challenge_pause["operation"], "set_rule_status")
            self.assertEqual(challenge_pause["target_payload"]["target_status"], "paused")

            # 2. Sign challenge and execute pause
            rcpt_pause = _sign(self.kp, challenge_pause)
            st2, body2 = _http_json(
                f"{base}/api/pause",
                "POST",
                {
                    "rule_id": rule_id,
                    "base_rev": challenge_pause["base_rev"],
                    "approval_receipt": rcpt_pause,
                },
            )
            self.assertEqual(st2, 200)
            self.assertTrue(body2["ok"])

            # 3. Bundle still exposes paused toggle rule with ui_control="toggle" & status="paused"
            st_b, bundle = _http_json(f"{base}/api/bundle", "GET")
            self.assertEqual(st_b, 200)
            matched = [r for r in bundle["data"]["nero_state"]["rules"] if r["id"] == rule_id]
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0]["status"], "paused")
            self.assertFalse(matched[0]["enabled"])
            self.assertEqual(matched[0]["ui_control"], "toggle")

            # 4. Replay pause receipt -> rejected
            st_rep, body_rep = _http_json(
                f"{base}/api/pause",
                "POST",
                {
                    "rule_id": rule_id,
                    "base_rev": body2["data"]["rev"],
                    "approval_receipt": rcpt_pause,
                },
            )
            self.assertIn(st_rep, (403, 409))
            self.assertIn(body_rep["error"]["code"], ("APPROVAL_REPLAY", "APPROVAL_REV_MISMATCH", "STALE"))

            # 5. Restore (turn toggle back ON) with fresh receipt
            st3, body3 = _http_json(f"{base}/api/restore", "POST", {"rule_id": rule_id})
            self.assertEqual(st3, 403)
            ch_restore = body3["approval_challenge"]
            self.assertEqual(ch_restore["target_payload"]["target_status"], "active")
            rcpt_restore = _sign(self.kp, ch_restore)
            st4, body4 = _http_json(
                f"{base}/api/restore",
                "POST",
                {
                    "rule_id": rule_id,
                    "base_rev": ch_restore["base_rev"],
                    "approval_receipt": rcpt_restore,
                },
            )
            self.assertEqual(st4, 200)
            self.assertTrue(body4["ok"])

            st_b2, bundle2 = _http_json(f"{base}/api/bundle", "GET")
            self.assertEqual(st_b2, 200)
            matched2 = [r for r in bundle2["data"]["nero_state"]["rules"] if r["id"] == rule_id]
            self.assertEqual(matched2[0]["status"], "active")
            self.assertTrue(matched2[0]["enabled"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
