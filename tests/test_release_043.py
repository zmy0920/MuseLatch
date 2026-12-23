from __future__ import annotations

import json
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from muselatch.auth import generate_keypair, sign_approval_receipt
from muselatch.errors import MuseLatchError
from muselatch.store import RuleStore
from muselatch_web import make_handler


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_post_json(url: str, body: dict) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return int(err.code), json.loads(err.read().decode("utf-8"))


class TestRelease043BatchApproval(unittest.TestCase):
    def _setup_store_with_3_proposals(self, tmp_dir: str) -> tuple[RuleStore, str, str, str, list[str]]:
        db_path = Path(tmp_dir) / "batch_043.db"
        priv, pub = generate_keypair()
        key_id = "yan-batch-key-01"
        store = RuleStore(str(db_path))
        store.init(approver_key_id=key_id, approver_pubkey=pub)
        ids = []
        for idx, (rk, txt) in enumerate(
            [
                ("回答风格", "回答保持简洁直接，不铺垫。"),
                ("书单格式", "每本书简介不超过 60 字。"),
                ("提醒规则", "申请不回复时每 30 分钟提醒一次。"),
            ],
            start=1,
        ):
            res = store.propose(
                scope="global",
                rule_key=rk,
                name=rk,
                raw_text=txt,
                source_type="user_direct",
                source_ref=f"batch-test-{idx}",
                request_id=f"req-prop-{idx}",
            )
            ids.append(res.get("proposal_id") or res["id"])
        return store, priv, pub, key_id, ids

    def _assert_zero_partial_apply(self, store: RuleStore, expected_rev: int = 0, expected_pending: int = 3) -> None:
        self.assertEqual(store.status()["ledger_rev"], expected_rev)
        self.assertEqual(len(store.list_rules(status="active")), 0)
        self.assertEqual(len(store.pending_inbox()), expected_pending)

    def test_01_batch_challenge_and_single_receipt_advances_rev_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, priv, _pub, key_id, pids = self._setup_store_with_3_proposals(td)
            base_rev = store.status()["ledger_rev"]
            self.assertEqual(base_rev, 0)

            ch = store.build_batch_proposal_challenge(proposal_ids=pids, base_rev=base_rev)
            self.assertEqual(ch["operation"], "apply_proposals_batch")
            self.assertEqual(ch["base_rev"], base_rev)
            items = ch["target_payload"]["items"]
            self.assertEqual(len(items), 3)
            self.assertEqual(items[0]["raw_text"], "回答保持简洁直接，不铺垫。")
            self.assertEqual(items[2]["raw_text"], "申请不回复时每 30 分钟提醒一次。")

            rcpt = sign_approval_receipt(
                private_seed_b64=priv,
                key_id=key_id,
                operation="apply_proposals_batch",
                target_payload={"items": items},
                base_rev=base_rev,
                ttl_seconds=300,
            )
            res = store.apply_proposals_batch(
                base_rev=base_rev,
                request_id="req-batch-all-3",
                confirm=True,
                items=[{"proposal_id": x["proposal_id"], "preview_hash": x["preview_hash"]} for x in items],
                approval_receipt=rcpt,
            )
            self.assertEqual(res["applied_count"], 3)
            self.assertEqual(res["rev"], base_rev + 1)
            self.assertEqual(store.status()["ledger_rev"], base_rev + 1)
            self.assertEqual(len(store.pending_inbox()), 0)
            self.assertEqual(len(store.list_rules(status="active")), 3)

    def test_02_partial_selection_uncheck_one_does_not_affect_others(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, priv, _pub, key_id, pids = self._setup_store_with_3_proposals(td)
            base_rev = store.status()["ledger_rev"]
            ch = store.build_batch_proposal_challenge(proposal_ids=pids, base_rev=base_rev)
            all_items = ch["target_payload"]["items"]
            kept = [all_items[0], all_items[2]]
            dropped_pid = all_items[1]["proposal_id"]

            rcpt = sign_approval_receipt(
                private_seed_b64=priv,
                key_id=key_id,
                operation="apply_proposals_batch",
                target_payload={"items": kept},
                base_rev=base_rev,
                ttl_seconds=300,
            )

            # Sneaking dropped item back in must fail hash check with zero partial apply
            with self.assertRaises(MuseLatchError) as ctx:
                store.apply_proposals_batch(
                    base_rev=base_rev,
                    request_id="req-batch-tamper",
                    confirm=True,
                    items=[{"proposal_id": x["proposal_id"], "preview_hash": x["preview_hash"]} for x in all_items],
                    approval_receipt=rcpt,
                )
            self.assertEqual(ctx.exception.code, "AUTH_REQUIRED")
            self._assert_zero_partial_apply(store, expected_rev=0, expected_pending=3)

            # Applying only kept 2 succeeds cleanly
            res = store.apply_proposals_batch(
                base_rev=base_rev,
                request_id="req-batch-2",
                confirm=True,
                items=[{"proposal_id": x["proposal_id"], "preview_hash": x["preview_hash"]} for x in kept],
                approval_receipt=rcpt,
            )
            self.assertEqual(res["applied_count"], 2)
            self.assertEqual(res["rev"], base_rev + 1)
            inbox = store.pending_inbox()
            self.assertEqual(len(inbox), 1)
            self.assertEqual(inbox[0]["id"], dropped_pid)

    def test_03_reject_expired_stale_replay_and_bad_signature_atomically(self) -> None:
        """All 4 security failure modes must reject the entire batch with zero partial apply."""
        with tempfile.TemporaryDirectory() as td:
            store, priv, _pub, key_id, pids = self._setup_store_with_3_proposals(td)
            base_rev = store.status()["ledger_rev"]
            ch = store.build_batch_proposal_challenge(proposal_ids=pids, base_rev=base_rev)
            items = ch["target_payload"]["items"]
            req_items = [{"proposal_id": x["proposal_id"], "preview_hash": x["preview_hash"]} for x in items]

            # (1) Expired receipt -> AUTH_REQUIRED, zero partial apply
            expired_rcpt = sign_approval_receipt(
                private_seed_b64=priv,
                key_id=key_id,
                operation="apply_proposals_batch",
                target_payload={"items": items},
                base_rev=base_rev,
                ttl_seconds=60,
                now_override="2026-12-22T09:00:00+08:00",
            )
            with self.assertRaises(MuseLatchError) as ctx_exp:
                store.apply_proposals_batch(
                    base_rev=base_rev,
                    request_id="req-batch-expired",
                    confirm=True,
                    items=req_items,
                    approval_receipt=expired_rcpt,
                    now="2026-12-22T09:05:00+08:00",
                )
            self.assertEqual(ctx_exp.exception.code, "AUTH_REQUIRED")
            self._assert_zero_partial_apply(store, expected_rev=0, expected_pending=3)

            # (2) Wrong base_rev (错版) -> STALE, zero partial apply
            wrong_rev_rcpt = sign_approval_receipt(
                private_seed_b64=priv,
                key_id=key_id,
                operation="apply_proposals_batch",
                target_payload={"items": items},
                base_rev=99,
                ttl_seconds=300,
            )
            with self.assertRaises(MuseLatchError) as ctx_rev:
                store.apply_proposals_batch(
                    base_rev=base_rev,
                    request_id="req-batch-wrong-rev",
                    confirm=True,
                    items=req_items,
                    approval_receipt=wrong_rev_rcpt,
                )
            self.assertEqual(ctx_rev.exception.code, "STALE")
            self._assert_zero_partial_apply(store, expected_rev=0, expected_pending=3)

            # (3) Bad signature / wrong signing key (签名不符) -> AUTH_REQUIRED, zero partial apply
            other_priv, _other_pub = generate_keypair()
            wrong_sig_rcpt = sign_approval_receipt(
                private_seed_b64=other_priv,
                key_id=key_id,
                operation="apply_proposals_batch",
                target_payload={"items": items},
                base_rev=base_rev,
                ttl_seconds=300,
            )
            with self.assertRaises(MuseLatchError) as ctx_sig:
                store.apply_proposals_batch(
                    base_rev=base_rev,
                    request_id="req-batch-bad-sig",
                    confirm=True,
                    items=req_items,
                    approval_receipt=wrong_sig_rcpt,
                )
            self.assertEqual(ctx_sig.exception.code, "AUTH_REQUIRED")
            self._assert_zero_partial_apply(store, expected_rev=0, expected_pending=3)

            # (4) Replay of an already-consumed receipt_id on current base_rev -> AUTH_REQUIRED, zero partial apply
            # First consume a receipt_id via a valid create_project at rev 0 -> rev 1
            reused_rcpt_id = "rcpt_reused_fixed_043"
            proj_rcpt = sign_approval_receipt(
                private_seed_b64=priv,
                key_id=key_id,
                operation="create_project",
                target_payload={"project_id": "p_replay", "name": "重放测试", "description": ""},
                base_rev=0,
                ttl_seconds=300,
                receipt_id=reused_rcpt_id,
            )
            store.create_project(
                project_id="p_replay",
                name="重放测试",
                description="",
                base_rev=0,
                request_id="req-proj-consume",
                confirm=True,
                approval_receipt=proj_rcpt,
            )
            self.assertEqual(store.status()["ledger_rev"], 1)

            # Now sign a batch receipt at rev=1 reusing the ALREADY-CONSUMED receipt_id
            ch_rev1 = store.build_batch_proposal_challenge(proposal_ids=pids, base_rev=1)
            items_rev1 = ch_rev1["target_payload"]["items"]
            req_items_rev1 = [{"proposal_id": x["proposal_id"], "preview_hash": x["preview_hash"]} for x in items_rev1]
            replayed_rcpt = sign_approval_receipt(
                private_seed_b64=priv,
                key_id=key_id,
                operation="apply_proposals_batch",
                target_payload={"items": items_rev1},
                base_rev=1,
                ttl_seconds=300,
                receipt_id=reused_rcpt_id,
            )
            with self.assertRaises(MuseLatchError) as ctx_rep:
                store.apply_proposals_batch(
                    base_rev=1,
                    request_id="req-batch-replay-id",
                    confirm=True,
                    items=req_items_rev1,
                    approval_receipt=replayed_rcpt,
                )
            self.assertEqual(ctx_rep.exception.code, "AUTH_REQUIRED")
            self.assertIn("重放", ctx_rep.exception.message)
            self._assert_zero_partial_apply(store, expected_rev=1, expected_pending=3)

    def test_04_http_batch_challenge_and_cross_language_js_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, priv, _pub, key_id, pids = self._setup_store_with_3_proposals(td)
            port = _free_port()
            server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(store))
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base_url = f"http://127.0.0.1:{port}"
                st1, ch_resp = _http_post_json(
                    f"{base_url}/api/challenge",
                    {"operation": "apply_proposals_batch", "proposal_ids": pids},
                )
                self.assertEqual(st1, 200)
                self.assertTrue(ch_resp["ok"])
                ch = ch_resp["data"]

                # Sign with actual JS offline approver HTML, unchecking middle item
                approver_html = Path(__file__).resolve().parent.parent / "offline_approver" / "MuseLatch-Offline-Approver.html"
                kept_ids = [pids[0], pids[2]]
                js_script = """
                const fs = require("fs"), vm = require("vm"), crypto = require("crypto");
                const html = fs.readFileSync(process.argv[1], "utf8");
                const m = html.match(/<script id="offline-approver-script">([\\s\\S]*?)<\\/script>/);
                const ch = JSON.parse(process.argv[2]);
                const priv = process.argv[3];
                const keyId = process.argv[4];
                const keptIds = JSON.parse(process.argv[5]);
                const sb = {
                  globalThis: null, window: null, MUSELATCH_OFFLINE_APPROVER_NO_DOM: true,
                  crypto: { getRandomValues: (a) => { a.set(crypto.randomBytes(a.length)); return a; } },
                  TextEncoder, TextDecoder, Uint8Array, BigInt, Date, JSON, Object, Array, String, Number, Boolean, Math, Error, Set,
                  btoa: (s) => Buffer.from(s, "binary").toString("base64"),
                  atob: (s) => Buffer.from(s, "base64").toString("binary"),
                  console,
                };
                sb.globalThis = sb; sb.window = sb;
                vm.createContext(sb);
                vm.runInContext(m[1], sb);
                const rcpt = sb.MuseLatchOfflineApprover.signChallenge({
                  challenge: ch,
                  privateSeedB64: priv,
                  keyId,
                  selectedProposalIds: keptIds,
                  ttlSeconds: 300,
                });
                process.stdout.write(JSON.stringify(rcpt));
                """
                proc = subprocess.run(
                    ["node", "-e", js_script, str(approver_html), json.dumps(ch, ensure_ascii=False), priv, key_id, json.dumps(kept_ids)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                rcpt = json.loads(proc.stdout)
                self.assertEqual(rcpt["selected_proposal_ids"], kept_ids)

                # Tampered signature over HTTP must return 403 and apply 0 items
                bad_rcpt = dict(rcpt, signature="A" * 86)
                st_bad, bad_resp = _http_post_json(
                    f"{base_url}/api/apply/batch",
                    {"approval_receipt": bad_rcpt},
                )
                self.assertEqual(st_bad, 403)
                self.assertFalse(bad_resp["ok"])
                self._assert_zero_partial_apply(store, expected_rev=0, expected_pending=3)

                # Valid JS receipt over HTTP applies 2 items and advances rev once (0 -> 1)
                st2, apply_resp = _http_post_json(
                    f"{base_url}/api/apply/batch",
                    {"approval_receipt": rcpt},
                )
                self.assertEqual(st2, 200)
                self.assertTrue(apply_resp["ok"])
                self.assertEqual(apply_resp["data"]["applied_count"], 2)
                self.assertEqual(apply_resp["data"]["rev"], 1)
                self.assertEqual([x["id"] for x in store.pending_inbox()], [pids[1]])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
