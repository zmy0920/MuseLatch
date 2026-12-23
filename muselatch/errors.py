"""Structured error types with machine-readable codes and next_action guidance."""

from __future__ import annotations

from typing import Any


ERROR_CATALOG: dict[str, tuple[str, str]] = {
    "STALE": (
        "账本版本已变化，当前提交基于过期修订，已拒绝覆盖。",
        "请先执行 status 或 effective 获取最新 rev，核对差异后使用最新 --base-rev 重新提交。",
    ),
    "REVIEW_CHANGED": (
        "预览快照与当前账本状态不一致，已停止提交。",
        "请重新执行 preview 核对变更内容后再调用 apply。",
    ),
    "RELOAD": (
        "当前执行凭据已失效（规则版本、项目归属或临时期限已变化）。",
        "请立即停止原动作，重新执行 effective 获取新凭据并核对有效规则。",
    ),
    "EDIT_EXISTING": (
        "同范围、同规则键且同长短期类型的位置已存在指令，禁止重复新增。",
        "请使用 show 查看原规则 ID，通过修改/替换原规则的方式更新，或先归档旧条目。",
    ),
    "DUPLICATE_TEXT": (
        "同一作用范围内已存在相同原文（含规范化重复）的生效指令。",
        "请核对已有指令并直接编辑原条目，避免在不同键下保存重复规则。",
    ),
    "LOCKED": (
        "该规则键已由全局长期规则锁定，项目层、对话层及临时规则均不得覆盖。",
        "如需调整，请在获得所有者授权后直接修改或解除该全局规则的锁定状态。",
    ),
    "LOCK_PERMANENT_ONLY": (
        "只有长期有效的全局规则才允许锁定。",
        "请去掉临时失效时间，或取消锁定标记后重试。",
    ),
    "GLOBAL_ONLY": (
        "锁定标记仅支持应用于全局层（global）规则。",
        "请将作用范围设为 global，或取消 --locked 参数。",
    ),
    "IDENTITY_CHANGED": (
        "更新已有规则时不可变更作用范围、规则键或长短期类型。",
        "如需变更类型或范围，请暂停/归档原规则后新建一条指令。",
    ),
    "NO_CHANGE": (
        "目标内容与当前状态一致，未产生实质变更。",
        "无需重复提交；若需调整请修改文本、参数或状态后重试。",
    ),
    "BAD_TEXT": (
        "文本为空、超过长度限制或包含非法控制字符。",
        "请提供非空且不含非法控制字符的纯文本原文（规则名<=64字，原文<=6000字）。",
    ),
    "BAD_ID": (
        "标识符格式无效（仅支持字母、数字、下划线与短横线，长度 1-80）。",
        "请更换符合 ^[a-zA-Z0-9_-]{1,80}$ 格式的 ID 后重试。",
    ),
    "BAD_SCOPE": (
        "作用范围格式无效或目标项目/对话归属已失效。",
        "请使用 global、p:<project_id> 或当前有效 epoch 的 c:<chat_id>:<epoch>。",
    ),
    "STALE_SCOPE": (
        "对话已调离原项目归属（epoch 已推进），旧对话专属范围不可再写入或复活。",
        "请重新读取对话当前有效范围，必要时在新归属下显式新建指令。",
    ),
    "BAD_EXPIRY": (
        "临时规则必须指定明确的未来失效时间，且晚于生效时间。",
        "请提供带明确时区的未来 ISO-8601 时间（如 2026-12-21T20:00:00+08:00）。",
    ),
    "AMBIGUOUS_TIME": (
        "时间缺少明确时区或格式无法解析，程序禁止猜测模糊期限。",
        "请使用带时区偏移的 ISO-8601 时间（默认时区 Asia/Shanghai，如 +08:00）。",
    ),
    "NOT_FOUND": (
        "指定的项目、对话、规则、提议或历史版本不存在。",
        "请使用 list、project list 或 history 核实目标 ID。",
    ),
    "EXISTS": (
        "同名或同 ID 的项目或对话已存在。",
        "请改用其他名称/ID，或直接操作已有实体。",
    ),
    "NEED_CONFIRMATION": (
        "正式写入操作必须显式确认。",
        "请先执行 preview 核对差异，再携带 --confirm 执行 apply / pause / restore / rollback。",
    ),
    "REQUEST_REUSED": (
        "同一 request_id 被用于不同内容的写入请求，已拒绝以防重复错写。",
        "重试原请求请保持命令内容完全一致；发起新修改请生成新的 --request-id。",
    ),
    "READBACK_UNKNOWN": (
        "写入后回读核验失败或结果不确定，禁止假成功。",
        "请先执行 history 或 status 按原 request_id 核查实际状态，确认后再决定是否重试。",
    ),
    "DB_UNAVAILABLE": (
        "规则库文件不可读、已损坏或结构异常，受控执行入口已拒绝继续。",
        "请先通过 backup verify 检查数据库，必要时使用 backup restore 恢复最近完整备份。",
    ),
    "EVIDENCE_MISSING": (
        "缺少有效的执行凭据或账本证据，拒绝依赖不确定规则执行动作。",
        "请先调用 effective 获取最新有效规则与 stamp，再调用 check 复核。",
    ),
    "OLD_SNAPSHOT_REJECTED": (
        "传入快照修订号低于当前空间已同步版本，已拒绝回退覆盖。",
        "请保留现有较新快照，或从唯一规则库导出最新修订后重试。",
    ),
    "SYNC_FAILED": (
        "空间快照同步失败，已保留上次完整快照并标注可能过期。",
        "请检查目标路径/权限或快照格式，修复后重新同步。",
    ),
    "UNSAFE_SCAN_ROOT": (
        "扫描目录受限，禁止扫描系统根目录或整个用户主目录。",
        "请指定具体的受限项目/工作目录（如 workspace 子目录）执行只读扫描。",
    ),
    "BAD_PARAMS": (
        "结构化参数必须是合法的 JSON 对象（dict）。",
        "请传入合法 JSON 对象字符串（例如 '{\"max_books\": 8}'）。",
    ),
    "UNVERIFIED_PROPOSAL": (
        "该提议存在未核实的潜在冲突标记，尚未完成人工核验。",
        "请先查看提议详情并确认无语义冲突后，携带 --ack-verification 重新提交。",
    ),
    "BAD_HISTORY": (
        "目标历史版本不存在或不属于该规则。",
        "请执行 history --rule-id <id> 查看可回滚的版本号或修订号。",
    ),
    "AUTH_REQUIRED": (
        "正式写入已关闭：当前缺乏可信外部授权通道，普通确认参数、自报来源或代理转述均不能作为正式写入授权。",
        "请改用 propose 保存为待核提议；若为隔离演练库测试，请显式启用模拟测试授权。",
    ),
    "PREVIEW_REQUIRED": (
        "正式写入必须先执行 preview 核对，并携带对应的 preview_hash。",
        "请先执行 preview 获取差异与 preview_hash，核对无误后再提交 apply。",
    ),
    "SNAPSHOT_CONFLICT": (
        "同一修订号与导出序号下检测到不同内容摘要的快照，已拒绝写入。",
        "请检查导出链路是否存在篡改或并发污染，重新从唯一规则库导出新快照。",
    ),
    "SNAPSHOT_TAMPERED": (
        "传入快照结构不完整或内容摘要校验失败，已拒绝接收。",
        "请保留上次完整快照，重新从唯一规则库导出完整快照后重试。",
    ),
    "BASIS_WRITE_FAILED": (
        "执行依据记录持久化失败，受控执行入口已阻止动作运行。",
        "请检查数据库可写性与磁盘/表触发器状态，恢复后再重新核验执行。",
    ),
        "BAD_STATUS": (
        "当前记录状态不允许执行该操作（例如已生效或已撤回的提议不可再次撤回）。",
        "请先使用 list --proposals 或 show 核实当前状态。",
    ),
    "DB_PURPOSE_MISMATCH": (
        "目标数据库用途不匹配：已有普通库不可直接转换为演练库，模拟授权仅限显式新建的独立演练库。",
        "请在独立临时路径执行 init --drill 创建演练库，勿混用普通库路径。",
    ),
}


class MuseLatchError(Exception):
    """Domain error carrying code, human message, next_action, and details."""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        next_action: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        default_msg, default_next = ERROR_CATALOG.get(
            code,
            ("操作未完成，未产生写入。", "请检查参数并执行 status 确认当前状态。"),
        )
        self.code = code
        self.message = message or default_msg
        self.next_action = next_action or default_next
        self.details = details or {}
        super().__init__(f"[{self.code}] {self.message}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "next_action": self.next_action,
            "details": self.details,
        }
