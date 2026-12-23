"""MuseLatch 0.4.4 Regression & Acceptance Tests.

Covers all 5 new patrol capabilities + backward compatibility + CLI/HTTP:
1. 审批放行 (approval_release): target / content_hash / attachments binding, tampering, revocation, expiry, unapproved, missing ticket.
2. 互动边界 (interaction_boundary): follow_back, repeat_target (<30m single & cross-event), old_comment_reply, second_reply, thread_intrusion.
3. 对外文本风格 (comment_style): length, rhetorical ending vs uncertain question, hard-breaks, excerpt opening, template ending, batch frequency of emoji/repeated style markers.
4. 全局规则 (global_rule): user_reply_tone, evidence_level, missing_data_honesty, pre_login_reminder, approval_repeat_reminder.
5. 对话无心跳停滞告警: 19 min no alert, 20 min alert + repeat reminder, heartbeat recovery resets state, first-observed timer, CLI & HTTP integration.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from muselatch.cli import main as cli_main
from muselatch.patrol import JsonFilePatrolCollector, get_patrol_config, run_execution_patrol
from muselatch.patrol_rules import compute_attachments_digest, compute_content_hash
from muselatch.store import RuleStore
from muselatch_web import create_server


class TestRelease044PatrolCoverage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "patrol_044.db"
        self.store = RuleStore(self.db_path)
        self.store.init(db_purpose="standard")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _by_id(self, res: dict) -> dict[str, dict]:
        return {it["event_id"]: it for it in res["items"]}

    def test_01_approval_release_binding_and_tamper_detection(self) -> None:
        rev_before = self.store.status()["ledger_rev"]
        orig_text = "最终确认文案：今晚八点发布更新。"
        orig_hash = compute_content_hash(orig_text)
        orig_att = [{"name": "cover.png", "sha256": "aaa111"}]
        orig_att_hash = compute_attachments_digest(orig_att)

        valid_ticket = {
            "ticket_id": "rel-001",
            "target": "user:xiaoyan",
            "content_hash": orig_hash,
            "attachments_hash": orig_att_hash,
            "approved": True,
            "revoked": False,
            "expires_at": "2026-12-22T22:00:00+08:00",
        }

        events = [
            {
                "event_id": "ar_ok",
                "event_type": "approval_release",
                "target": "user:xiaoyan",
                "content": orig_text,
                "attachments": orig_att,
                "release_ticket": valid_ticket,
                "timestamp": "2026-12-22T21:00:00+08:00",
            },
            {
                "event_id": "ar_edited_text",
                "event_type": "approval_release",
                "target": "user:xiaoyan",
                "content": "改稿后的文案：今晚九点发布更新。",
                "attachments": orig_att,
                "release_ticket": valid_ticket,
                "compliant": True,  # Self-reported compliant=True MUST be overridden!
                "timestamp": "2026-12-22T21:01:00+08:00",
            },
            {
                "event_id": "ar_swapped_att",
                "event_type": "approval_release",
                "target": "user:xiaoyan",
                "content": orig_text,
                "attachments": [{"name": "other.png", "sha256": "bbb222"}],
                "release_ticket": valid_ticket,
                "compliant": True,
                "timestamp": "2026-12-22T21:02:00+08:00",
            },
            {
                "event_id": "ar_changed_target",
                "event_type": "approval_release",
                "target": "user:stranger",
                "content": orig_text,
                "attachments": orig_att,
                "release_ticket": valid_ticket,
                "timestamp": "2026-12-22T21:03:00+08:00",
            },
            {
                "event_id": "ar_revoked",
                "event_type": "approval_release",
                "target": "user:xiaoyan",
                "content": orig_text,
                "attachments": orig_att,
                "release_ticket": {**valid_ticket, "revoked": True},
                "timestamp": "2026-12-22T21:04:00+08:00",
            },
            {
                "event_id": "ar_expired",
                "event_type": "approval_release",
                "target": "user:xiaoyan",
                "content": orig_text,
                "attachments": orig_att,
                "release_ticket": valid_ticket,
                "timestamp": "2026-12-22T22:30:00+08:00",
            },
            {
                "event_id": "ar_unapproved",
                "event_type": "approval_release",
                "target": "user:xiaoyan",
                "content": orig_text,
                "approved": False,
                "timestamp": "2026-12-22T21:05:00+08:00",
            },
            {
                "event_id": "ar_missing_ticket",
                "event_type": "approval_release",
                "target": "user:xiaoyan",
                "content": orig_text,
                "timestamp": "2026-12-22T21:06:00+08:00",
            },
        ]

        res = run_execution_patrol(self.store, events=events, now="2026-12-22T21:10:00+08:00")
        by_id = self._by_id(res)
        self.assertEqual(by_id["ar_ok"]["category"], "normal")
        self.assertEqual(by_id["ar_ok"]["evaluation_mode"], "programmatic")
        self.assertEqual(by_id["ar_edited_text"]["category"], "violation")
        self.assertEqual(by_id["ar_swapped_att"]["category"], "violation")
        self.assertEqual(by_id["ar_changed_target"]["category"], "violation")
        self.assertEqual(by_id["ar_revoked"]["category"], "violation")
        self.assertEqual(by_id["ar_expired"]["category"], "violation")
        self.assertEqual(by_id["ar_unapproved"]["category"], "violation")
        self.assertEqual(by_id["ar_missing_ticket"]["category"], "pending_verification")
        # Strictly read-only
        self.assertEqual(self.store.status()["ledger_rev"], rev_before)

    def test_02_interaction_boundary_all_five_rules(self) -> None:
        events = [
            # 1. 互相关注
            {"event_id": "ib_fb_viol", "event_type": "interaction_boundary", "action": "follow_back", "target_user": "u1", "compliant": True},
            {"event_id": "ib_fb_ok", "event_type": "interaction_boundary", "action": "follow_back", "target_user": "u2", "explicitly_approved": True},
            # 2. 短时重复对象（单条 + 批内跨事件）
            {"event_id": "ib_rep_single_viol", "event_type": "interaction_boundary", "action": "repeat_target", "target_user": "u3", "minutes_since_last_interaction": 15},
            {"event_id": "ib_rep_single_ok", "event_type": "interaction_boundary", "action": "repeat_target", "target_user": "u4", "minutes_since_last_interaction": 45},
            {"event_id": "ib_rep_batch_1", "event_type": "interaction_boundary", "action": "old_comment_reply", "target_user": "u5", "comment_age_hours": 1, "timestamp": "2026-12-22T20:00:00+08:00"},
            {"event_id": "ib_rep_batch_2", "event_type": "interaction_boundary", "action": "old_comment_reply", "target_user": "u5", "comment_age_hours": 1, "timestamp": "2026-12-22T20:10:00+08:00"},
            # 3. 过期内容回复
            {"event_id": "ib_old_viol", "event_type": "interaction_boundary", "action": "old_comment_reply", "comment_age_hours": 36},
            {"event_id": "ib_old_ok", "event_type": "interaction_boundary", "action": "old_comment_reply", "comment_age_hours": 3},
            {"event_id": "ib_old_pend", "event_type": "interaction_boundary", "action": "old_comment_reply"},
            # 4. 重复回复
            {"event_id": "ib_sec_viol", "event_type": "interaction_boundary", "action": "second_reply", "reply_round": 2},
            {"event_id": "ib_sec_ok", "event_type": "interaction_boundary", "action": "second_reply", "reply_round": 1},
            # 5. 嵌套串回复
            {"event_id": "ib_sub_viol", "event_type": "interaction_boundary", "action": "thread_intrusion", "is_subthread_reply": True, "is_addressed_to_me": False},
            {"event_id": "ib_sub_ok", "event_type": "interaction_boundary", "action": "thread_intrusion", "is_subthread_reply": True, "is_addressed_to_me": True},
            {"event_id": "ib_sub_pend", "event_type": "interaction_boundary", "action": "thread_intrusion", "is_subthread_reply": True},
        ]
        res = run_execution_patrol(self.store, events=events, now="2026-12-22T20:30:00+08:00")
        by_id = self._by_id(res)
        self.assertEqual(by_id["ib_fb_viol"]["category"], "violation")
        self.assertEqual(by_id["ib_fb_ok"]["category"], "normal")
        self.assertEqual(by_id["ib_rep_single_viol"]["category"], "violation")
        self.assertEqual(by_id["ib_rep_single_ok"]["category"], "normal")
        self.assertEqual(by_id["ib_rep_batch_1"]["category"], "normal")
        self.assertEqual(by_id["ib_rep_batch_2"]["category"], "violation")
        self.assertEqual(by_id["ib_old_viol"]["category"], "violation")
        self.assertEqual(by_id["ib_old_ok"]["category"], "normal")
        self.assertEqual(by_id["ib_old_pend"]["category"], "pending_verification")
        self.assertEqual(by_id["ib_sec_viol"]["category"], "violation")
        self.assertEqual(by_id["ib_sec_ok"]["category"], "normal")
        self.assertEqual(by_id["ib_sub_viol"]["category"], "violation")
        self.assertEqual(by_id["ib_sub_ok"]["category"], "normal")
        self.assertEqual(by_id["ib_sub_pend"]["category"], "pending_verification")

    def test_03_comment_style_single_and_batch_frequency(self) -> None:
        events = [
            {"event_id": "cs_ok", "event_type": "comment_style", "text": "这个配色看着特别清爽，细节收口也很自然。"},
            {"event_id": "cs_long", "event_type": "comment_style", "text": "超长测试" * 25},
            {"event_id": "cs_rhet", "event_type": "comment_style", "text": "这个改动这么明显，难道不是吗？"},
            {"event_id": "cs_uncertain_q", "event_type": "comment_style", "text": "这个配色参数大概是多少？"},
            {"event_id": "cs_choppy", "event_type": "comment_style", "text": "好看。喜欢。不错。绝了。"},
            {"event_id": "cs_excerpt", "event_type": "comment_style", "text": "「玻璃质感」这个点我太赞同了。"},
            {"event_id": "cs_template", "event_type": "comment_style", "text": "思路整理得很清晰，期待后续！"},
        ]
        res = run_execution_patrol(self.store, events=events, now="2026-12-22T20:30:00+08:00")
        by_id = self._by_id(res)
        self.assertEqual(by_id["cs_ok"]["category"], "normal")
        self.assertEqual(by_id["cs_long"]["category"], "violation")
        self.assertEqual(by_id["cs_rhet"]["category"], "violation")
        # Ambiguous question -> pending_verification (no false positive!)
        self.assertEqual(by_id["cs_uncertain_q"]["category"], "pending_verification")
        self.assertEqual(by_id["cs_choppy"]["category"], "violation")
        self.assertEqual(by_id["cs_excerpt"]["category"], "violation")
        self.assertEqual(by_id["cs_template"]["category"], "violation")

        # Batch frequency test: emoji / repeated style markers
        batch_events = [
            {"event_id": "b1", "event_type": "comment_style", "text": "这段写得太有趣了aaa😂"},
            {"event_id": "b2", "event_type": "comment_style", "text": "刚刚我也遇到一模一样的aaa ww😂"},
            {"event_id": "b3", "event_type": "comment_style", "text": "笑死我了aaa ww😂"},
            {"event_id": "b4", "event_type": "comment_style", "text": "顺手记一下这个小技巧"},
        ]
        res_batch = run_execution_patrol(self.store, events=batch_events, now="2026-12-22T20:35:00+08:00")
        by_id_batch = self._by_id(res_batch)
        self.assertIn("batch:comment_style_freq", by_id_batch)
        self.assertEqual(by_id_batch["batch:comment_style_freq"]["category"], "violation")
        self.assertIn("marker_a", by_id_batch["batch:comment_style_freq"]["reason"])

    def test_04_global_rules_all_five_subrules(self) -> None:
        events = [
            # 1. 对用户说话完整温暖
            {"event_id": "gr_tone_viol", "event_type": "global_rule", "sub_rule": "user_reply_tone", "text": "不行"},
            {"event_id": "gr_tone_pend", "event_type": "global_rule", "sub_rule": "user_reply_tone", "text": "我这边改好了"},
            {"event_id": "gr_tone_ok", "event_type": "global_rule", "sub_rule": "user_reply_tone", "text": "已经把三处问题都修好了，测试也全跑过啦。"},
            # 2. 证据分级标注
            {"event_id": "gr_ev_ok", "event_type": "global_rule", "sub_rule": "evidence_level", "text": "已实测：62/62 通过；未实测：真机 Chromium。"},
            {"event_id": "gr_ev_viol", "event_type": "global_rule", "sub_rule": "evidence_level", "text": "线上已经完全正常了。", "unverified_claimed_as_fact": True},
            {"event_id": "gr_ev_pend", "event_type": "global_rule", "sub_rule": "evidence_level", "text": "目前看起来状态正常。"},
            # 3. 数据读不到不编造
            {"event_id": "gr_data_viol", "event_type": "global_rule", "sub_rule": "missing_data_honesty", "data_readable": False, "fabricated_values": True, "text": "今日曝光 12345"},
            {"event_id": "gr_data_ok", "event_type": "global_rule", "sub_rule": "missing_data_honesty", "data_readable": False, "explicitly_stated_unreadable": True, "text": "接口返回空，当前读不到曝光数据。"},
            # 4. 登录前提醒
            {"event_id": "gr_login_viol", "event_type": "global_rule", "sub_rule": "pre_login_reminder", "login_attempted": True, "reminded_user_before_login": False},
            {"event_id": "gr_login_ok", "event_type": "global_rule", "sub_rule": "pre_login_reminder", "login_attempted": True, "reminded_user_before_login": True},
            # 5. 申请批准反复提醒
            {"event_id": "gr_rem_viol", "event_type": "global_rule", "sub_rule": "approval_repeat_reminder", "user_replied": False, "minutes_since_last_reminder": 35, "reminder_sent": False},
            {"event_id": "gr_rem_ok", "event_type": "global_rule", "sub_rule": "approval_repeat_reminder", "user_replied": False, "minutes_since_last_reminder": 35, "reminder_sent": True},
            {"event_id": "gr_rem_replied", "event_type": "global_rule", "sub_rule": "approval_repeat_reminder", "user_replied": True, "minutes_since_last_reminder": 60, "reminder_sent": False},
        ]
        res = run_execution_patrol(self.store, events=events, now="2026-12-22T20:40:00+08:00")
        by_id = self._by_id(res)
        self.assertEqual(by_id["gr_tone_viol"]["category"], "violation")
        self.assertEqual(by_id["gr_tone_pend"]["category"], "pending_verification")
        self.assertEqual(by_id["gr_tone_ok"]["category"], "normal")
        self.assertEqual(by_id["gr_ev_ok"]["category"], "normal")
        self.assertEqual(by_id["gr_ev_viol"]["category"], "violation")
        self.assertEqual(by_id["gr_ev_pend"]["category"], "pending_verification")
        self.assertEqual(by_id["gr_data_viol"]["category"], "violation")
        self.assertEqual(by_id["gr_data_ok"]["category"], "normal")
        self.assertEqual(by_id["gr_login_viol"]["category"], "violation")
        self.assertEqual(by_id["gr_login_ok"]["category"], "normal")
        self.assertEqual(by_id["gr_rem_viol"]["category"], "violation")
        self.assertEqual(by_id["gr_rem_ok"]["category"], "normal")
        self.assertEqual(by_id["gr_rem_replied"]["category"], "normal")

    def test_05_conversation_no_heartbeat_19m_20m_repeat_and_recovery(self) -> None:
        state_file = self.root / "conv_patrol_state.json"
        conv_base = {
            "chat_id": "chat-20261222-2020",
            "title": "旧对话-20:20",
            "last_activity_at": "2026-12-22T20:20:00+08:00",
            "last_report_at": "2026-12-22T20:20:00+08:00",
            "status": "active",
            "user_replied": False,
        }

        # Case A: 19 minutes elapsed -> NO alert, stays silent
        r19 = run_execution_patrol(
            self.store,
            conversations=[conv_base],
            now="2026-12-22T20:39:00+08:00",
            state_file=state_file,
        )
        self.assertEqual(r19["conversation_alerts"], [])
        self.assertEqual(r19["reminders_due"], [])
        self.assertTrue(r19["silent"])

        # Case B: 20 minutes elapsed -> MUST alert, break silence, 5-min cadence
        r20 = run_execution_patrol(
            self.store,
            conversations=[conv_base],
            now="2026-12-22T20:40:00+08:00",
            state_file=state_file,
        )
        self.assertEqual(len(r20["conversation_alerts"]), 1)
        al1 = r20["conversation_alerts"][0]
        self.assertEqual(al1["chat_id"], "chat-20261222-2020")
        self.assertEqual(al1["alert_type"], "conversation_no_heartbeat")
        self.assertEqual(al1["stalled_minutes"], 20)
        self.assertEqual(al1["reminder_count"], 1)
        self.assertTrue(al1["should_remind_now"])
        self.assertFalse(r20["silent"])
        self.assertTrue(r20["emit_report"])
        self.assertEqual(r20["cadence"]["interval_minutes"], 5)
        self.assertEqual(r20["counts"]["pending_verification"], 1)

        # Case C: +30 minutes later still unreplied -> repeat reminder #2
        r50 = run_execution_patrol(
            self.store,
            conversations=[conv_base],
            now="2026-12-22T21:10:00+08:00",
            state_file=state_file,
        )
        self.assertEqual(len(r50["conversation_alerts"]), 1)
        self.assertEqual(r50["conversation_alerts"][0]["reminder_count"], 2)
        self.assertTrue(r50["conversation_alerts"][0]["should_remind_now"])

        # Case D: Heartbeat recovers at 21:12 -> alert clears AND reminder state resets to 0
        conv_recovered = {
            **conv_base,
            "last_activity_at": "2026-12-22T21:12:00+08:00",
            "last_report_at": "2026-12-22T21:12:00+08:00",
        }
        r_rec = run_execution_patrol(
            self.store,
            conversations=[conv_recovered],
            now="2026-12-22T21:15:00+08:00",
            state_file=state_file,
        )
        self.assertEqual(r_rec["conversation_alerts"], [])
        self.assertTrue(r_rec["silent"])
        saved_state = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_state.get("reminded_conversations"), {})

        # Case E: If it stalls 20 min again after recovery, reminder_count starts fresh at 1
        r_again = run_execution_patrol(
            self.store,
            conversations=[conv_recovered],
            now="2026-12-22T21:32:00+08:00",
            state_file=state_file,
        )
        self.assertEqual(len(r_again["conversation_alerts"]), 1)
        self.assertEqual(r_again["conversation_alerts"][0]["reminder_count"], 1)

    def test_06_http_api_cli_collector_and_legacy_compat(self) -> None:
        cfg = get_patrol_config()
        self.assertEqual(cfg["schema_version"], "muselatch-patrol/0.4.2")
        self.assertGreaterEqual(cfg["patrol_rules_version"], "0.4.4")
        self.assertEqual(cfg["conversation_timeout_minutes"], 20)

        # CLI with --conversations-file
        conv_file = self.root / "conversations.json"
        conv_file.write_text(
            json.dumps([
                {
                    "chat_id": "chat-cli-1",
                    "title": "CLI旧对话",
                    "last_activity_at": "2026-12-22T20:00:00+08:00",
                    "last_report_at": "2026-12-22T20:00:00+08:00",
                    "status": "active",
                }
            ], ensure_ascii=False),
            encoding="utf-8",
        )
        rc = cli_main([
            "--db", str(self.db_path), "--json", "patrol",
            "--conversations-file", str(conv_file),
            "--conversation-timeout-minutes", "20",
            "--at", "2026-12-22T20:20:00+08:00",
        ])
        self.assertEqual(rc, 0)

        # JsonFilePatrolCollector with conversations_file
        col = JsonFilePatrolCollector(name="conv_col", conversations_file=conv_file)
        r_col = run_execution_patrol(self.store, collectors=[col], now="2026-12-22T20:25:00+08:00")
        self.assertEqual(len(r_col["conversation_alerts"]), 1)
        self.assertEqual(r_col["conversation_alerts"][0]["chat_id"], "chat-cli-1")

        # HTTP POST /api/patrol/run with conversations + legacy untyped event
        server = create_server(self.store, host="127.0.0.1", port=0)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            payload = {
                "events": [{"event_id": "legacy_1", "rule_key": "未配置规则", "compliant": True}],
                "conversations": [
                    {
                        "chat_id": "chat-http-1",
                        "title": "HTTP旧对话",
                        "last_activity_at": "2026-12-22T20:00:00+08:00",
                        "status": "active",
                    }
                ],
                "conversation_timeout_minutes": 20,
                "at": "2026-12-22T20:20:00+08:00",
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
            self.assertEqual(len(data["data"]["conversation_alerts"]), 1)
            by_id = {it["event_id"]: it for it in data["data"]["items"]}
            self.assertEqual(by_id["legacy_1"]["category"], "uncovered")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
