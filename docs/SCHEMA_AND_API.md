# MuseLatch 0.4.5 数据库结构、接口说明与旧库兼容方案

## 1. Schema 版本与持久化用途标记（v3）
- 当前 `SCHEMA_VERSION = 3`（位于 `muselatch/schema.py`）。
- `meta` 表新增持久化键 `db_purpose`：
  - `'standard'`（默认值，最小权限）：普通/正式规则库。禁止模拟写入授权（`enable_simulated_auth_for_tests` / `--sim-auth-drill`）、禁止 `seed_from_file`、禁止未授权 `backup_restore`，但允许 `propose` 暂存待核实提议。
  - `'drill'`：隔离演练库，**仅**可通过新建库时显式调用 `RuleStore.init(db_purpose="drill")` 或 CLI `init --drill` 创建。
  - 已存在的 `'standard'` 库尝试再次执行 `init --drill` 或 `init(db_purpose="drill")` 会被拒绝（错误码 `DB_PURPOSE_MISMATCH`）。

### 1.1 旧版 0.2 / 0.2.1 虚构库兼容方案
- 旧版 0.2 / 0.2.1 创建的 SQLite 库在 `meta` 表中不含 `db_purpose` 键。
- 0.2.2 打开任何未标记 `db_purpose` 的 v1/v2 数据库时，`_get_db_purpose()` 均严格按最小权限默认判定为 `'standard'`；执行迁移 `_apply_v3` 时亦写入 `('db_purpose', 'standard')`。
- 因此旧版未标记库在升级到 0.2.2 后不会意外接受模拟写入授权；若用户需要继续对旧虚构演练数据进行模拟写入演练，请在新路径执行 `init --drill --seed fixtures/seed_data.json` 重建独立演练库，切勿修改旧库 `meta` 强行降级防护。

## 2. 八大核心数据实体
1. `projects`：项目定义（`id`, `name`, `name_norm`, `description`, `status`, `created_at`, `updated_at`）。
2. `chats`：对话与项目归属（`id`, `name`, `name_norm`, `project_id`, `epoch`, `created_at`, `updated_at`）。调项目时 `epoch` 递增，旧对话专属规则退出且调回不复活。
3. `rules`：三级指令与临时规则（含 `id`, `name`, `scope`, `rule_key`, `raw_text`, `params_json`, `is_temp`, `locked`, `source_type`, `source_ref`, `version`, `status`, `effective_at`, `effective_at_ms`, `expires_at`, `expires_at_ms`, `created_at`, `updated_at`）。严格逐字保留 `raw_text`。
4. `rule_versions`：每条规则的完整历史版本快照（支持按 `version` 或 `ledger_rev` 回滚）。
5. `proposals`：待核实/待确认提议（未核实提议不生效；只读快照仅输出脱敏摘要）。
6. `execution_basis`：执行前检查与动作决策留痕（记录真实锁内 `checked_at`、决策 `allowed`/`denied` 及原因码 `OK`/`RELOAD`/`RELOAD_PRE_DELIVERY`）。
7. `change_log`：全局修订账本（单调 `rev`、`request_id` 幂等键、变更前后快照与告警）。
8. `audit_sources`：合法外部规则来源登记表（供只读污染扫描比对）。

## 3. 核心 Python 接口变更（0.2.2）
- `RuleStore(db_path, tz_name="Asia/Shanghai", clock=None, simulated_auth_label=None, busy_timeout_ms=5000)`
- `RuleStore.init(*, db_purpose: str = "standard") -> dict`（返回新增 `db_purpose`）
- `RuleStore.status(now=None) -> dict`（返回新增 `db_purpose`）
- `RuleStore.effective(chat_id, now=None) -> dict`（返回新增 `next_transition_ms`，涵盖未来生效起点与当前失效时刻）
- `gate.check_execution(store, *, chat_id, stamp, action_name, now=None, record_basis=True) -> dict`
  - `now is None` 走实时路径：在 `BEGIN IMMEDIATE` 锁内重新采样时钟并重算有效规则；写锁超时抛出 `DB_UNAVAILABLE`。
  - `now is not None` 走确定性测试固定时刻路径。
- `gate.ControlledExecutor.run_demo_action(..., now=None) -> dict`
  - 实时路径在调用虚构演示动作前二次校验 `next_transition_ms`；若已跨边界，记录 `RELOAD_PRE_DELIVERY` 并抛出 `RELOAD`（0 次演示动作调用）。
- `sync.export_snapshot(store, *, prev_snapshot=None, now=None) -> dict`
  - 在 `BEGIN IMMEDIATE` 锁内采样快照时刻；输出 `snapshot_digest`（完整信封）与 `content_digest`（展示内容去重摘要）。

## 4. 新增错误码
- `DB_PURPOSE_MISMATCH`：试图在普通/正式库或未标记旧库上启用模拟写入授权、导入演练种子、执行模拟恢复，或试图将已存在的普通库切换为演练库。


---

## 0.3.0-rc1 Schema v4 与接口扩展

### 1. Schema v4 变更（`muselatch/schema.py`）
- `SCHEMA_VERSION = 4`（自动兼容迁移 v1/v2/v3 旧库，保留既有行与 `db_purpose`）。
- `proposals` 表：
  - `status` CHECK 约束扩展支持 `'withdrawn'`（`pending` / `needs_verification` / `applied` / `rejected` / `withdrawn`）。
  - 新增 `withdraw_reason TEXT NOT NULL DEFAULT ''` 与 `request_id TEXT` 字段，并对非空 `request_id` 建立唯一索引 `idx_proposals_request_id`。

### 2. 新增核心方法（`muselatch/store.py`）
- `propose(..., base_rev=None, request_id=None)`：
  - 校验 `base_rev == current_ledger_rev`（否则 `STALE`）；
  - 按 `request_id` 幂等重放（载荷不同则 `REQUEST_REUSED`）；
  - 同规则存在其他未决提议时附加 `CONCURRENT_PROPOSAL` 告警；
  - 事务提交后通过独立只读 SQLite 连接回读核验（`readback_verified: true`, `formal_status: "pending_external_auth"`）。
- `withdraw_proposal(proposal_id, actor="user", reason="")`：
  - 将 `pending` / `needs_verification` 提议置为 `withdrawn` 并记录 `change_log`，不改动生效规则与 `ledger_rev`；非未决提议返回 `BAD_STATUS`。
- `pending_inbox(project_id=None, chat_id=None)`：
  - 汇总全部未决提议至唯一主入口，标注 `entry_channel`（`space` / `chat` / `other`）与同规则 `concurrent_count`。
- `backup_verify(backup_path)` / `backup_restore(backup_path, ...)`：
  - `backup_verify` 返回备份内 `db_purpose`；`backup_restore` 强制要求 `backup_purpose == target_purpose`，否则返回 `DB_PURPOSE_MISMATCH`。

### 3. 本机网页桥接 HTTP API（`muselatch_web.py`，仅 `127.0.0.1`）
| 路由 | 方法 | 用途 |
|---|---|---|
| `/api/bundle?chat_id=...` | `GET` | 单快照原子返回有效规则、作用域元数据与唯一待决主入口（防跨版本混显） |
| `/api/inbox` | `GET` | 返回唯一待决主入口列表 |
| `/api/rule/<rule_id>` | `GET` | 返回规则完整原文、来源、范围、期限与历史版本列表 |
| `/api/status` | `GET` | 返回数据库状态、`db_purpose`、`ledger_rev`、`schema_version` |
| `/api/propose` | `POST` | 提交空间逐字提议（带 `base_rev`、`request_id`、写后回读） |
| `/api/withdraw` | `POST` | 撤回指定待核提议 |
| `/api/rollback` | `POST` | 发起回滚请求（正式库受正式授权门禁保护返回 `AUTH_REQUIRED`） |
