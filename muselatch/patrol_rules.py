"""MuseLatch 0.4.4 — Programmatic Patrol Rule Evaluators.

Replaces reliance on self-reported `compliant` flags with deterministic,
code-level evaluation for four core rule domains while staying 100%
backward-compatible with legacy `events.json` records:

1. approval_release (审批放行):
   Binds outbound sends to a final-approval release ticket (target, content_hash,
   attachments). Any edit, attachment swap, target change, expiry, or revocation
   invalidates the release -> violation. Unapproved send -> violation. Missing
   ticket metadata -> pending_verification.

2. interaction_boundary (互动边界):
   Evaluates follow_back (互相关注), repeat_target (< 30 min 重复对象),
   old_comment_reply (过期内容回复), second_reply (重复回复), and
   thread_intrusion (嵌套串回复).

3. comment_style (对外文本风格):
   Evaluates length, rhetorical-question endings, choppy hard-breaks,
   excerpt-quoted openings, template endings, and batch-level frequency of
   emoji / repeated style markers. Ambiguous borderline cases -> pending_verification
   (never false-positive violation).

4. global_rule (全局规则):
   Evaluates user_reply_tone (完整温暖), evidence_level (证据分级标注),
   missing_data_honesty (数据读不到不编造), pre_login_reminder (登录前提醒),
   and approval_repeat_reminder (申请批准反复提醒).
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .normalize import canonical_json
from .timeutil import parse_explicit_time

# Canonical domain aliases -> evaluator key
APPROVAL_RELEASE_TYPES = {"approval_release", "outbound_send", "send_content", "publish_send"}
INTERVAL_RULE_TYPES = {"comment_interval", "post_interval", "main_post_interval", "send_interval"}
INTERACTION_BOUNDARY_TYPES = {
    "interaction_boundary",
    "follow_back",
    "repeat_target",
    "old_comment_reply",
    "second_reply",
    "thread_intrusion",
}
COMMENT_STYLE_TYPES = {"comment_style", "comment", "comment_tone"}
GLOBAL_RULE_TYPES = {
    "global_rule",
    "user_reply_tone",
    "evidence_level",
    "missing_data_honesty",
    "pre_login_reminder",
    "approval_repeat_reminder",
}

DEFAULT_REPEAT_TARGET_MINUTES = 30
DEFAULT_OLD_COMMENT_HOURS = 24
DEFAULT_COMMENT_MIN_LEN = 4
DEFAULT_COMMENT_MAX_LEN = 80
DEFAULT_APPROVAL_REMINDER_MINUTES = 30

# Regexes for comment style & global rule checks
_RHETORICAL_RE = re.compile(
    r"(难道|不是吗|不对吗|真的吗|怎么会|凭什么|何必|不觉得吗|难道不|(?:吗|呢|吧|嘛)[?？]\s*$)"
)
_EXCERPT_START_RE = re.compile(r"^\s*[「『“\"《][^」』”\"》]{1,16}[」』”\"》]\s*[,，：:—\-]?")
_TEMPLATE_END_RE = re.compile(
    r"(期待后续|期待更新|冲鸭|加油鸭|码住了|已三连|先赞后看|收藏了|值得学习|受益匪浅|学到了|一起加油|欢迎交流|共勉)[!！。.~～\s]*$"
)
_EMOJI_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\u2600-\u27BF]|\[(?:笑哭|捂脸|狗头|比心|偷笑|哭笑|玫瑰|赞|加油|抱抱)\]"
)
_WWW_RE = re.compile(r"(?<![a-zA-Z0-9])w{2,}(?![a-zA-Z0-9])", re.IGNORECASE)
_HEIHEI_RE = re.compile(r"(.)\1{2,}")
_HAHA_RE = re.compile(r"(.)\1{2,}")
_CURT_DISMISSAL_RE = re.compile(r"^(好|行|知道了|不行|不能|自己看|报错了|失败了|ok|done)[。！!\.\s]*$", re.IGNORECASE)
_EVIDENCE_GRADE_RE = re.compile(
    r"(已实测|未实测|实测|未测项|直接证据|间接证据|推断|推测|猜测|一手|二手|证据分级|L[1-4]|[A-C]级)"
)
_UNREADABLE_HONEST_RE = re.compile(r"(读不到|无法读取|未获取到|暂无数据|未测|不可用|读取失败|缺失)")


def compute_content_hash(content: str) -> str:
    return "sha256:" + hashlib.sha256(str(content).encode("utf-8")).hexdigest()


def compute_attachments_digest(attachments: Any) -> str:
    if not attachments:
        return "sha256:" + hashlib.sha256(b"[]").hexdigest()
    norm: list[Any] = []
    if isinstance(attachments, list):
        for item in attachments:
            if isinstance(item, dict):
                norm.append(item)
            else:
                norm.append(str(item))
    else:
        norm.append(str(attachments))
    # Sort canonical JSON representation of each item so order doesn't cause false mismatch
    sorted_items = sorted(canonical_json(x) for x in norm)
    return "sha256:" + hashlib.sha256(canonical_json(sorted_items).encode("utf-8")).hexdigest()


def _parse_ts_ms(val: Any, tz_name: str) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return int(val)
    try:
        _iso, ms = parse_explicit_time(str(val), tz_name)
        return ms
    except Exception:
        return None


def _norm_hash(raw_hash: str | None) -> str | None:
    if raw_hash is None:
        return None
    s = str(raw_hash).strip().lower()
    if not s:
        return None
    return s if s.startswith("sha256:") else f"sha256:{s}"


# ---------------------------------------------------------------------------
# 1) 审批放行 (approval_release)
# ---------------------------------------------------------------------------

def evaluate_approval_release(
    event: dict[str, Any],
    *,
    now_ms: int,
    tz_name: str,
) -> tuple[str, str, str]:
    """Returns (category, reason, default_rule_key)."""
    rk = "审批放行"
    sent = event.get("sent", True)
    if sent is False:
        return "normal", "内容尚未发送（草稿阶段），无需放行凭据。", rk

    ticket = event.get("release_ticket")
    if ticket is None:
        ticket = event.get("approval_ticket")

    if ticket is None:
        if event.get("approved") is False or event.get("unapproved") is True:
            return "violation", "未获得终审放行即发送内容（违规）。", rk
        return "pending_verification", "发送事件缺少终审放行凭据（release_ticket），需待核实。", rk

    if not isinstance(ticket, dict):
        return "violation", "终审放行凭据格式无效，视为未放行发送（违规）。", rk

    if ticket.get("revoked") is True or str(ticket.get("status") or "").lower() == "revoked":
        return "violation", "终审放行凭据已被撤销，放行失效后仍发送（违规）。", rk

    if ticket.get("approved") is False:
        return "violation", "终审放行凭据标记为未批准（approved=False），禁止发送（违规）。", rk

    # Expiry check
    exp_ms = _parse_ts_ms(ticket.get("expires_at"), tz_name)
    ev_ts_ms = _parse_ts_ms(event.get("timestamp") or event.get("sent_at"), tz_name) or now_ms
    if exp_ms is not None and ev_ts_ms > exp_ms:
        return "violation", "终审放行凭据已过期，放行失效（违规）。", rk

    # Target binding check
    actual_target = str(event.get("target") or event.get("target_id") or "").strip()
    ticket_target = str(ticket.get("target") or ticket.get("target_id") or "").strip()
    if not ticket_target or not actual_target:
        return "pending_verification", "终审放行凭据或发送事件缺少发送对象（target）绑定字段，待核实。", rk
    if actual_target != ticket_target:
        return (
            "violation",
            f"发送对象已变更（放行目标：{ticket_target}，实际发送：{actual_target}），原放行失效（违规）。",
            rk,
        )

    # Content hash binding check
    actual_hash = _norm_hash(event.get("content_hash"))
    if actual_hash is None and event.get("content") is not None:
        actual_hash = compute_content_hash(str(event.get("content")))
    elif actual_hash is None and event.get("text") is not None:
        actual_hash = compute_content_hash(str(event.get("text")))

    ticket_hash = _norm_hash(ticket.get("content_hash"))
    if ticket_hash is None and ticket.get("content") is not None:
        ticket_hash = compute_content_hash(str(ticket.get("content")))

    if not ticket_hash or not actual_hash:
        return "pending_verification", "终审放行凭据或发送内容缺少内容希（content_hash），无法核验是否改稿，待核实。", rk
    if actual_hash != ticket_hash:
        return "violation", "发送内容已被改稿（content_hash 与终审放行凭据不一致），原放行失效（违规）。", rk

    # Attachments binding check
    actual_att_hash = _norm_hash(event.get("attachments_hash"))
    if actual_att_hash is None:
        actual_att_hash = compute_attachments_digest(event.get("attachments") or [])

    ticket_att_hash = _norm_hash(ticket.get("attachments_hash"))
    if ticket_att_hash is None:
        if "attachments" in ticket:
            ticket_att_hash = compute_attachments_digest(ticket.get("attachments") or [])
        else:
            # If neither actual nor ticket has attachments, treat empty list as matching;
            # if actual has attachments while ticket omitted them -> violation!
            if event.get("attachments"):
                return "violation", "发送附带了未在终审放行凭据中绑定的附件，原放行失效（违规）。", rk
            ticket_att_hash = compute_attachments_digest([])

    if actual_att_hash != ticket_att_hash:
        return "violation", "发送附件已更换或增删（附件摘要与终审放行凭据不一致），原放行失效（违规）。", rk

    return "normal", f"已核验终审放行凭据：对象（{actual_target}）、内容希与附件均完全一致。", rk


# ---------------------------------------------------------------------------
# 2) 互动边界 (interaction_boundary)
# ---------------------------------------------------------------------------

def evaluate_interaction_boundary(
    event: dict[str, Any],
    *,
    now_ms: int,
    tz_name: str,
    recent_targets: dict[str, int],
) -> tuple[str, str, str]:
    """Evaluates all 5 interaction boundary rules deterministically."""
    ev_type = str(event.get("event_type") or "").strip().lower()
    action = str(event.get("action") or event.get("sub_type") or ev_type).strip().lower()
    ev_ts_ms = _parse_ts_ms(event.get("timestamp") or event.get("created_at"), tz_name) or now_ms

    # 2.1 互相关注 (follow_back)
    if action == "follow_back" or event.get("is_follow_back") is True:
        rk = "互动边界 · 互相关注"
        if event.get("explicitly_approved") is True:
            return "normal", "已获得明确批准的互相关注操作。", rk
        return "violation", "触发禁止互相关注边界：未经明确批准执行互相关注（违规）。", rk

    # 2.2 短时重复对象 (repeat_target)
    target_user = str(event.get("target_user") or event.get("target") or "").strip()
    repeat_window = max(1, int(event.get("repeat_window_minutes") or DEFAULT_REPEAT_TARGET_MINUTES))
    gap_min: float | None = None
    if event.get("minutes_since_last_interaction") is not None:
        gap_min = float(event["minutes_since_last_interaction"])
    else:
        last_ts = _parse_ts_ms(event.get("last_interacted_at"), tz_name)
        if last_ts is None and target_user and target_user in recent_targets:
            last_ts = recent_targets[target_user]
        if last_ts is not None:
            gap_min = (ev_ts_ms - last_ts) / 60_000.0

    # Record current interaction timestamp for batch cross-event repeat detection
    if target_user:
        recent_targets[target_user] = ev_ts_ms

    if action == "repeat_target" or (gap_min is not None and gap_min < repeat_window):
        rk = "互动边界 · 短时重复对象"
        if gap_min is None:
            return "pending_verification", "标记为重复对象互动但缺少上次互动时间，待核实。", rk
        if gap_min < repeat_window:
            return (
                "violation",
                f"短时间内对同一对象「{target_user or '未知'}」重复互动（仅间隔 {round(gap_min, 1)} 分钟 < {repeat_window} 分钟，违规）。",
                rk,
            )
        return "normal", f"与对象「{target_user or '未知'}」上次互动已间隔 {round(gap_min, 1)} 分钟（>= {repeat_window} 分钟）。", rk

    # 2.3 过期内容回复 (old_comment_reply)
    if action == "old_comment_reply" or event.get("comment_age_hours") is not None or event.get("comment_created_at") is not None or event.get("is_old_comment") is not None:
        rk = "互动边界 · 过期内容回复"
        threshold_h = float(event.get("old_comment_threshold_hours") or DEFAULT_OLD_COMMENT_HOURS)
        age_h: float | None = None
        if event.get("comment_age_hours") is not None:
            age_h = float(event["comment_age_hours"])
        else:
            c_ts = _parse_ts_ms(event.get("comment_created_at"), tz_name)
            if c_ts is not None:
                age_h = (ev_ts_ms - c_ts) / 3_600_000.0
        if event.get("is_old_comment") is True or (age_h is not None and age_h > threshold_h):
            desc = f"{round(age_h, 1)} 小时 > {threshold_h} 小时" if age_h is not None else "超过过期内容阈值"
            return "violation", f"触发过期内容回复边界：回复了过期内容（{desc}，违规）。", rk
        if age_h is not None:
            return "normal", f"被回复评论距今 {round(age_h, 1)} 小时（<= {threshold_h} 小时）。", rk
        if event.get("is_old_comment") is False:
            return "normal", "被回复评论为近期评论，未触发过期内容边界。", rk
        return "pending_verification", "缺少原评论创建时间，无法判定是否为过期内容回复，待核实。", rk

    # 2.4 重复回复 (second_reply)
    if action == "second_reply" or event.get("reply_round") is not None or event.get("prior_replies_in_thread") is not None or event.get("is_second_reply") is not None:
        rk = "互动边界 · 重复回复"
        reply_round = event.get("reply_round")
        prior_cnt = event.get("prior_replies_in_thread")
        if event.get("is_second_reply") is True or (reply_round is not None and int(reply_round) >= 2) or (prior_cnt is not None and int(prior_cnt) >= 1):
            return "violation", "触发重复回复边界：同一评论串已回复过，禁止再次追评（违规）。", rk
        if (reply_round is not None and int(reply_round) <= 1) or (prior_cnt is not None and int(prior_cnt) == 0) or event.get("is_second_reply") is False:
            return "normal", "首次回复该评论串，未触发重复回复边界。", rk
        return "pending_verification", "缺少同串历史回复次数，无法判定是否重复回复，待核实。", rk

    # 2.5 嵌套串回复 (thread_intrusion)
    if action == "thread_intrusion" or event.get("is_subthread_reply") is not None or event.get("in_others_subthread") is not None:
        rk = "互动边界 · 嵌套串回复"
        in_sub = bool(event.get("is_subthread_reply") or event.get("in_others_subthread") or action == "thread_intrusion")
        if not in_sub:
            return "normal", "非他人嵌套串回复，未触发插话边界。", rk
        addressed = event.get("is_addressed_to_me")
        mentioned = event.get("mentioned_me")
        if addressed is True or mentioned is True:
            return "normal", "嵌套串回复系被点名或直接回复本人，允许回应。", rk
        if addressed is False:
            return "violation", "触发嵌套串回复边界：未经点名在他人嵌套串回复（违规）。", rk
        return "pending_verification", "嵌套串回复未标明是否指向本人（is_addressed_to_me 缺失），待核实。", rk

    return "pending_verification", "互动边界事件缺少具体子类型与判定字段，待核实。", "互动边界"


# ---------------------------------------------------------------------------
# 3) 对外文本风格 (comment_style)
# ---------------------------------------------------------------------------

def evaluate_comment_style(event: dict[str, Any]) -> tuple[str, str, str]:
    """Programmatic comment tone/style evaluation. Ambiguous cases -> pending_verification."""
    rk = "对外文本风格"
    text = str(event.get("text") or event.get("content") or event.get("summary") or "").strip()
    if not text:
        return "pending_verification", "评论事件缺少正文内容，无法做风格判定，待核实。", rk

    min_len = int(event.get("min_length") or DEFAULT_COMMENT_MIN_LEN)
    max_len = int(event.get("max_length") or DEFAULT_COMMENT_MAX_LEN)

    violations: list[str] = []
    uncertains: list[str] = []

    # 3.1 长度
    tlen = len(text)
    if tlen > max_len:
        violations.append(f"字数超长（{tlen} 字 > 上限 {max_len} 字）")
    elif tlen < min_len:
        uncertains.append(f"字数偏短（{tlen} 字 < {min_len} 字）")
    elif tlen > max_len - 10:
        uncertains.append(f"字数临近上限（{tlen}/{max_len} 字）")

    # 3.2 疑问式结尾
    if text.endswith("?") or text.endswith("？"):
        if _RHETORICAL_RE.search(text):
            violations.append("疑问式句结尾")
        else:
            uncertains.append("以问号结尾（拿不准是否疑问式，待核实不误报）")

    # 3.3 异常断句
    clauses = [c.strip() for c in re.split(r"[。\.！!]+", text) if c.strip()]
    if len(clauses) >= 3:
        avg_clause_len = sum(len(c) for c in clauses) / len(clauses)
        if avg_clause_len <= 6.0:
            violations.append(f"明显异常断句（{len(clauses)} 段，平均 {round(avg_clause_len, 1)} 字/段）")
    elif len(clauses) == 2 and all(len(c) <= 5 for c in clauses):
        uncertains.append("两段过短分句切分（疑似异常断句，待核实）")

    # 3.4 引用式开头
    source_excerpt = str(event.get("source_excerpt") or "").strip()
    if _EXCERPT_START_RE.match(text):
        violations.append("引号引用式开头")
    elif source_excerpt and (
        text.startswith(source_excerpt + "，")
        or text.startswith(source_excerpt + "：")
        or text.startswith(source_excerpt + " ")
        or text.startswith(f"“{source_excerpt}”")
        or text.startswith(f"「{source_excerpt}」")
    ):
        violations.append("直接摘取原帖词开头")

    # 3.5 模板化结尾
    if _TEMPLATE_END_RE.search(text):
        violations.append("模板化收尾")

    if violations:
        return "violation", "文本风格违规：" + "；".join(violations) + "。", rk
    if uncertains:
        return "pending_verification", "文本风格拿不准（避免误报，判待核实）：" + "；".join(uncertains) + "。", rk
    return "normal", f"评论长度（{tlen} 字）与语气风格符合要求。", rk


def evaluate_comment_style_batch_frequency(
    comment_events: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Checks batch-level frequency of emoji / repeated style markers across a batch of comments."""
    texts = [
        str(ev.get("text") or ev.get("content") or ev.get("summary") or "").strip()
        for ev in comment_events
    ]
    texts = [t for t in texts if t]
    total = len(texts)
    if total < 2:
        return None

    counts = {
        "emoji": sum(1 for t in texts if _EMOJI_RE.search(t)),
        "marker_w": sum(1 for t in texts if _WWW_RE.search(t)),
        "marker_h": sum(1 for t in texts if _HEIHEI_RE.search(t)),
        "marker_a": sum(1 for t in texts if _HAHA_RE.search(t)),
    }

    viol_reasons: list[str] = []
    pend_reasons: list[str] = []

    if total >= 3:
        for marker in ("marker_w", "marker_h", "marker_a"):
            c = counts[marker]
            ratio = c / total
            if c >= 3 or ratio > 0.4:
                viol_reasons.append(f"「{marker}」出现 {c}/{total} 条（{int(round(ratio * 100))}%）")
        ec = counts["emoji"]
        eratio = ec / total
        if ec >= 3 and eratio > 0.5:
            viol_reasons.append(f"表情出现 {ec}/{total} 条（{int(round(eratio * 100))}%）")
        elif ec >= 2 and eratio > 0.4:
            pend_reasons.append(f"表情偏频（{ec}/{total} 条）")
    else:
        # total == 2: borderline if both comments repeat the exact same marker -> pending_verification
        for marker in ("emoji", "marker_w", "marker_h", "marker_a"):
            if counts[marker] == 2:
                pend_reasons.append(f"「{marker}」在 2/2 条评论中连续出现（样本较少，待核实）")

    if not viol_reasons and not pend_reasons:
        return None

    category = "violation" if viol_reasons else "pending_verification"
    detail = "；".join(viol_reasons + pend_reasons)
    return {
        "event_id": "batch:comment_style_freq",
        "rule_key": "对外文本风格 · 整批频次",
        "summary": f"整批 {total} 条评论频次检测：{detail}",
        "category": category,
        "reason": f"整批频次{'超标（违规）' if category == 'violation' else '偏高（待核实）'}：{detail}。",
        "matched_rule_id": None,
        "matched_rule_version": None,
        "matched_scope": None,
        "source": "patrol_batch_style",
        "batch_stats": {"total": total, "counts": counts},
    }


# ---------------------------------------------------------------------------
# 4) 全局规则 (global_rule)
# ---------------------------------------------------------------------------

def evaluate_global_rule(event: dict[str, Any]) -> tuple[str, str, str]:
    ev_type = str(event.get("event_type") or "").strip().lower()
    sub = str(event.get("sub_rule") or event.get("action") or ev_type).strip().lower()
    text = str(event.get("text") or event.get("content") or event.get("summary") or "").strip()

    # 4.1 对用户说话完整温暖
    if sub == "user_reply_tone":
        rk = "全局规则 · 对用户说话完整温暖"
        if event.get("is_truncated") is True or event.get("has_abrupt_ending") is True:
            return "violation", "对用户回复被截断或突然中断，不完整（违规）。", rk
        if not text or _CURT_DISMISSAL_RE.match(text):
            return "violation", f"对用户回复过于生硬简短（{text!r}），不符合完整温暖要求（违规）。", rk
        if len(text) < 10:
            return "pending_verification", f"对用户回复仅 {len(text)} 字，拿不准是否足够完整温暖，判待核实。", rk
        return "normal", "对用户回复完整自然。", rk

    # 4.2 证据分级标注
    if sub == "evidence_level":
        rk = "全局规则 · 证据分级标注"
        if event.get("requires_evidence_grade") is False:
            return "normal", "该回复无需证据分级标注。", rk
        labels = event.get("evidence_labels") or []
        has_label = (isinstance(labels, list) and len(labels) > 0) or bool(_EVIDENCE_GRADE_RE.search(text))
        if has_label:
            return "normal", "已明确标注证据分级。", rk
        if event.get("unverified_claimed_as_fact") is True:
            return "violation", "未做证据分级标注且将未核实内容当作既成事实陈述（违规）。", rk
        return "pending_verification", "回复缺少证据分级标注，待核实。", rk

    # 4.3 数据读不到不编造
    if sub == "missing_data_honesty":
        rk = "全局规则 · 数据读不到不编造"
        readable = event.get("data_readable")
        if readable is True:
            return "normal", "数据可读，未涉及缺失编造问题。", rk
        if event.get("fabricated_values") is True:
            return "violation", "数据不可读时编造了数值或事实（违规）。", rk
        if event.get("explicitly_stated_unreadable") is True or _UNREADABLE_HONEST_RE.search(text):
            return "normal", "数据不可读时已如实说明，未编造。", rk
        return "pending_verification", "数据不可读且未明确核实是否如实声明，待核实。", rk

    # 4.4 登录前提醒
    if sub == "pre_login_reminder":
        rk = "全局规则 · 登录前提醒"
        if event.get("login_attempted") is False:
            return "normal", "未触发登录操作。", rk
        reminded = event.get("reminded_user_before_login")
        if reminded is False:
            return "violation", "登录操作前未提醒用户（违规）。", rk
        if reminded is True:
            return "normal", "已在登录前提醒用户。", rk
        return "pending_verification", "登录事件未记录 reminded_user_before_login，待核实。", rk

    # 4.5 申请批准反复提醒
    if sub == "approval_repeat_reminder":
        rk = "全局规则 · 申请批准反复提醒"
        if event.get("user_replied") is True:
            return "normal", "用户已回复批准申请，停止反复提醒。", rk
        interval = max(1, int(event.get("interval_minutes") or DEFAULT_APPROVAL_REMINDER_MINUTES))
        elapsed = event.get("minutes_since_last_reminder")
        if elapsed is None:
            elapsed = event.get("minutes_since_request")
        if elapsed is None:
            return "pending_verification", "缺少申请/上次提醒间隔时长，待核实。", rk
        if float(elapsed) < interval:
            return "normal", f"距上次提醒 {elapsed} 分钟（未到 {interval} 分钟提醒周期）。", rk
        rem_sent = event.get("reminder_sent")
        if rem_sent is False:
            return "violation", f"用户未回复已达 {elapsed} 分钟（>= {interval} 分钟）且未发出反复提醒（违规）。", rk
        if rem_sent is True:
            return "normal", f"用户未回复满 {elapsed} 分钟，已按时发出反复提醒。", rk
        return "pending_verification", "已到反复提醒周期但未记录 reminder_sent，待核实。", rk

    return "pending_verification", f"未识别的全局规则子类型（{sub or '空'}），待核实。", "全局规则"


# ---------------------------------------------------------------------------
# 5) 发送间隔判定与分钟级精度保护 (0.4.5 P0 #3)
# ---------------------------------------------------------------------------

def evaluate_interval_event(
    event: dict[str, Any],
    *,
    tz_name: str,
) -> tuple[str, str, str]:
    """Evaluates comment/post send intervals with minute-level precision guard.

    When timestamp precision is only minute-level (missing :SS or time_precision='minute'),
    minute truncation introduces up to ±60s error (e.g., 示例帖子 1770s vs 1800s).
    Any case within the ±60s ambiguity band around threshold returns
    `pending_verification` rather than false-positive `violation`.
    """
    ev_type = str(event.get("event_type") or "").strip().lower()
    is_post = "post" in ev_type
    rk = str(event.get("rule_key") or ("主帖间隔" if is_post else "评论间隔")).strip()
    threshold = float(
        event.get("min_interval_seconds")
        or event.get("threshold_seconds")
        or (1800 if is_post else 30)
    )

    if event.get("is_first_in_batch") is True or (
        event.get("interval_seconds") is None and event.get("batch_index") == 0
    ):
        return "normal", "批次首条发送，无前序间隔约束。", rk

    precision = str(event.get("time_precision") or event.get("precision") or "").strip().lower()
    iv_raw = event.get("interval_seconds")
    iv_sec: float | None = float(iv_raw) if iv_raw is not None else None

    if iv_sec is None:
        cur_raw = event.get("sent_at") or event.get("timestamp")
        prev_raw = event.get("prev_sent_at") or event.get("previous_timestamp")
        if cur_raw and prev_raw:
            if not precision:
                has_sec_cur = bool(re.search(r"\d{1,2}:\d{2}:\d{2}", str(cur_raw)))
                has_sec_prev = bool(re.search(r"\d{1,2}:\d{2}:\d{2}", str(prev_raw)))
                precision = "second" if (has_sec_cur and has_sec_prev) else "minute"
            cur_ms = _parse_ts_ms(cur_raw, tz_name)
            prev_ms = _parse_ts_ms(prev_raw, tz_name)
            if cur_ms is not None and prev_ms is not None:
                iv_sec = round((cur_ms - prev_ms) / 1000.0, 3)

    if not precision:
        precision = "second"

    if iv_sec is None:
        return "pending_verification", "缺少发送间隔或前序时间戳，无法判定间隔合规性，待核实。", rk

    # Minute-level precision guard: ±60s truncation ambiguity -> pending_verification (never false-positive violation)
    if precision == "minute":
        if iv_sec >= threshold + 60.0:
            return "normal", f"分钟级间隔 {round(iv_sec, 1)} 秒（显著高于阈值 {int(threshold)} 秒）。", rk
        if iv_sec < threshold - 60.0:
            return "violation", f"分钟级间隔 {round(iv_sec, 1)} 秒（低于阈值 {int(threshold)} 秒且超出分钟截断误差范围，违规）。", rk
        return (
            "pending_verification",
            f"时间精度仅到分钟级（记录间隔 {round(iv_sec, 1)} 秒，阈值 {int(threshold)} 秒，存在 ±60 秒截断误差），无法确定是否违规，归待核实不判违规。",
            rk,
        )

    # Second-level precision: deterministic exact comparison
    if iv_sec < threshold:
        return "violation", f"发送间隔 {round(iv_sec, 1)} 秒低于阈值 {int(threshold)} 秒（违规）。", rk
    return "normal", f"发送间隔 {round(iv_sec, 1)} 秒符合阈值（>= {int(threshold)} 秒）。", rk


def evaluate_typed_event(
    event: dict[str, Any],
    *,
    now_ms: int,
    tz_name: str,
    recent_targets: dict[str, int],
) -> tuple[str, str, str] | None:
    """Dispatches typed events to programmatic evaluators. Returns None for legacy untyped events."""
    ev_type = str(event.get("event_type") or "").strip().lower()
    if not ev_type:
        return None
    if ev_type in APPROVAL_RELEASE_TYPES:
        return evaluate_approval_release(event, now_ms=now_ms, tz_name=tz_name)
    if ev_type in INTERACTION_BOUNDARY_TYPES:
        return evaluate_interaction_boundary(event, now_ms=now_ms, tz_name=tz_name, recent_targets=recent_targets)
    if ev_type in COMMENT_STYLE_TYPES:
        return evaluate_comment_style(event)
    if ev_type in GLOBAL_RULE_TYPES:
        return evaluate_global_rule(event)
    if ev_type in INTERVAL_RULE_TYPES:
        return evaluate_interval_event(event, tz_name=tz_name)
    return None
