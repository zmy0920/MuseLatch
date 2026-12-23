# MuseLatch 0.4.5 — 供 Muse 使用的简明操作手册

## 1. 原则与铁律
1. **默认只读与提议暂存**：普通/正式库（`db_purpose=standard`）默认关闭正式写入。任何来自对话的修改意图，必须先调用 `propose` 暂存为待核实提议，严禁擅自将 AI 推断写入长期规则。
2. **绝不混用演练库与普通库**：隔离演练必须使用独立文件路径并显式执行 `init --drill`；不得对已有普通库传入 `--drill` 或 `--sim-auth-drill`（程序会直接以 `DB_PURPOSE_MISMATCH` 拒绝）。
3. **执行前必查凭据**：调用受控动作前先执行 `effective --chat-id <id>` 获取 `stamp`，再调用 `check --chat-id <id> --stamp <stamp>`；若返回 `RELOAD` 或 `DB_UNAVAILABLE`，必须立即停止并重新读取最新有效规则。
4. **只读空间同步**：通过 `MuseSpaceAdapter.sync_readonly_snapshot` 或 `export --prev-snapshot <cache> --out <cache>` 同步只读快照。账本展示内容未变化且未标记过期时将自动跳过推送（`noop_unchanged`），不浪费平台写入次数。

## 2. 常用命令速查（全部返回标准 JSON）
```bash
# 初始化普通/正式库（默认 standard，只允许读取与 propose）
python3 -B muselatch_cli.py --db ledger.db init

# 初始化隔离演练库（仅限虚构测试/演练）
python3 -B muselatch_cli.py --db /tmp/drill.db init --drill --seed fixtures/seed_data.json

# 查看库状态（含 db_purpose、ledger_rev、规则与提议计数）
python3 -B muselatch_cli.py --db ledger.db status

# 对话暂存待核实提议（普通库允许，不改 ledger_rev）
python3 -B muselatch_cli.py --db ledger.db propose \
  --scope p:books --key 书单长度 --text "每次推荐不超过 4 本书。" --source-type chat_proposal

# 查询指定对话当前有效规则与执行凭据 stamp
python3 -B muselatch_cli.py --db ledger.db effective --chat-id a

# 执行前复核（可选 --demo-exec 运行虚构演示动作）
python3 -B muselatch_cli.py --db ledger.db check --chat-id a --stamp "<stamp>" --action demo_draft_booklist

# 导出并更新只读空间快照（支持增量与无变化去重）
python3 -B muselatch_cli.py --db ledger.db export --prev-snapshot space_cache.json --out space_cache.json

# 只读扫描受限目录旧规则污染（不修改任何源文件）
python3 -B muselatch_cli.py --db ledger.db audit scan --root fixtures/pollution_samples --cron-manifest fixtures/cron_manifest.json
```

## 3. 错误处理与 `next_action`
- `AUTH_REQUIRED`：正式写入已关闭；请改用 `propose` 暂存提议并等待可信外部授权。
- `DB_PURPOSE_MISMATCH`：试图在普通库或未标记旧库上执行模拟写入/演练种子导入；请核对 `--db` 路径并在独立临时路径执行 `init --drill`。
- `RELOAD`：执行凭据过期、临时规则跨越时间边界（含写锁等待或投递前跨边界）或修订号漂移；请重新执行 `effective`。
- `DB_UNAVAILABLE`：数据库损坏、缺失或写锁等待超时；必须停止依赖不确定规则继续执行。
- `OLD_SNAPSHOT_REJECTED` / `SYNC_FAILED`：旧快照被拒或空间写入失败（上次有效快照已保留并标明 `possibly_stale=true`），待网络恢复后重新执行同步即可自动解除告警。


---

## 0.3.0-rc1 增量操作说明（双入口提议、撤回、唯一待决主入口与本机网页桥接）

### 1. 对话入口提交逐字提议（带乐观版本检查与幂等键）
```bash
python3 -B muselatch_cli.py --db /path/to/muselatch.db propose \
  --rule-id <RULE_ID> \
  --base-rev <CURRENT_LEDGER_REV> \
  --request-id "chat-edit-20261221-01" \
  --source-type chat_proposal \
  --source-ref "chat:<chat_id>" \
  --raw-text "新的逐字指令原文"
```
- 若 `--base-rev` 落后于当前 `ledger_rev`，返回 `STALE` 并附带最新版本号，不覆盖现有规则。
- 若存在同规则其他未决提议，返回 `warnings` 包含 `CONCURRENT_PROPOSAL`。
- 返回结构始终包含 `readback_verified: true` 与 `formal_status: "pending_external_auth"`。

### 2. 查看唯一待决主入口（汇总空间与对话全部待核提议）
```bash
python3 -B muselatch_cli.py --db /path/to/muselatch.db inbox
```

### 3. 撤回待核提议（正式库与演练库均可用，不改动 `ledger_rev`）
```bash
python3 -B muselatch_cli.py --db /path/to/muselatch.db withdraw \
  --proposal-id <PROPOSAL_ID> \
  --reason "用户取消本次修改"
```

### 4. 启动本机用户网页入口（仅监听 `127.0.0.1`）
```bash
python3 -B muselatch_web.py --db /path/to/muselatch.db --port 8765
# 0.3 可编辑界面：http://127.0.0.1:8765/
# 0.2.2 只读对照：http://127.0.0.1:8765/readonly
```

### 5. 无变化重复导出与本地缓存语义
- `muselatch_cli.py --db ... export --out /tmp/snap.json` 连续执行时会自动读取已有输出文件作为 `prev`；账本未变化时返回 `status: "noop_unchanged"`、`pushed: false`，不再触发 `SNAPSHOT_CONFLICT`。
- `MuseSpaceAdapter.sync_readonly_snapshot()` 仅在真实调用 `action_writer` 成功时返回 `pushed: true`；若未传入 `action_writer` 仅落本地缓存，返回 `pushed: false, local_cache_updated: true, delivery_mode: "local_cache_only"`。
