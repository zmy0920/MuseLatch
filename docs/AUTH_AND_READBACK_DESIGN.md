# MuseLatch 0.4.5 正式授权与回读核验架构说明

## 1. 为什么平台内无法做可信身份隔离

在 Muse 共享运行环境中，所有对话与空间动作均共享同一操作系统用户身份与 workspace 文件系统：
- 平台不提供受密码学保护的调用方身份令牌；
- 若仅靠普通参数（`--confirm`）、自报角色或 AI 代理转述，就无法防止同一环境下的脚本或对话冒用身份改写正式规则库。

因此，MuseLatch 严格禁止在正式库（`db_purpose=standard`）上使用任何模拟授权、自报身份或无验签直写。

---

## 2. 独立设备离线签批 + 密码学批准凭证（零服务器方案）

为解决「平台无原生可信身份」且「不买服务器、私钥不进 Muse 共享环境」的现实约束，0.3.0-rc3 采用 **独立设备离线 Ed25519 签批架构**：

```
[Muse 共享环境：唯一规则库 + 本地 Web 界面]
   1. 仅保存外部签发公钥（首次图形化绑定，绑定后禁止静默覆盖）
   2. 任何正式写入（新建项目 / 登记对话 / 提议生效 / 暂停恢复 / 回滚旧版）
      无合法凭证时一律返回 AUTH_REQUIRED + 规范批准挑战（Canonical Challenge JSON）
         │
         │ (人工复制 Challenge JSON 到独立设备)
         ▼
[独立设备：手机 / 个人电脑上的 offline_approver/MuseLatch-Offline-Approver.html]
   3. 纯离线单文件，零外链、零网络请求；私钥仅存于此独立设备，绝不进入 Muse 环境
   4. 自动重算并校验 target_hash（防篡改），以中文清晰展示操作、base_rev 与目标原文
   5. 用户确认后用纯 JS RFC 8032 Ed25519 签发一次性短时效批准凭证（Approval Receipt JSON）
         │
         │ (人工贴回 Receipt JSON 到 MuseLatch「空间直管」)
         ▼
[Muse 共享环境：唯一规则库 SQLite 事务核验]
   6. 验签：用库内已钉死的公钥校验 Ed25519 签名（纯 Python RFC 8032）
   7. 绑定校验：核对 operation、target_hash、base_rev 与当前账本版本完全一致
   8. 时效校验：核对 expires_at 未过期（默认 Asia/Shanghai）
   9. 防重放：在单一 SQLite 写事务内将 receipt_id 原子写入 consumed_receipts（主键唯一）
  10. 独立回读核验：提交后使用新连接回读核验落库结果，确保与展示状态严格一致
```

---

## 3. 四类安全防线与实测覆盖

| 防线 | 触发条件 | 系统行为 | 对应实测 |
|---|---|---|---|
| **批准生效** | 独立设备签发的合法 Ed25519 凭证 | 验签通过、登记 `consumed_receipts`、事务提交并回读确认 | `test_07`, `test_08`, `test_10`, `test_11` |
| **重放拒绝** | 复用已消费过的 `receipt_id` | 命中 `consumed_receipts` 唯一约束，返回 `AUTH_REQUIRED` 拒绝 | `test_07`, `test_10` |
| **过期拒绝** | `expires_at` 早于当前时间 | 验签阶段直接拦截，返回 `AUTH_REQUIRED`（提示已过期） | `test_10` |
| **改后旧批失效** | 账本版本推进或目标内容被篡改 | `base_rev` 或 `target_hash` 不匹配，返回 `STALE` / `AUTH_REQUIRED` 拒绝 | `test_07`, `test_10`, `test_offline_approver.js` |

---

## 4. 公钥绑定与演练库边界

- **首次绑定锁定**：正式库首次可通过图形界面 `POST /api/approver/bind`（或 `init --approver-pubkey`）绑定外部公钥；一旦绑定成功，再次调用 `/api/approver/bind` 会被 `AUTH_REQUIRED` 直接拒绝，防止恶意替换为攻击者公钥。
- **跨语言一致性**：纯 JS 离线签批器（`offline_approver/MuseLatch-Offline-Approver.html`）与纯 Python 后端（`muselatch/auth.py`）共用一致的 Canonical JSON 序列化与 SHA-256/SHA-512 + RFC 8032 Ed25519 规范，已实测中文规则跨语言签发与核验 100% 互通。
- **演练库严格隔离**：`enable_simulated_auth_for_tests` 仅允许用于显式以 `init --drill` 初始化的临时演练库；正式库（`standard`）及历史无标记库一律拒绝模拟授权，且备份恢复禁止跨用途混用。
