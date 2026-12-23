# MuseLatch 0.4.5 空间只读同步协议（`muselatch-sync/0.3.0`）

## 1. 设计边界
- 不假设远端 Muse 空间可直接读取本地 workspace 或 SQLite 文件。
- 所有空间展示数据均由主 Muse 通过 `export_snapshot` / `MuseSpaceAdapter.sync_readonly_snapshot` 导出白名单脱敏 JSON 后经平台 actions 写入只读空间缓存。
- 只读快照明确携带 `read_only: true` 与 `read_only_notice`，绝不可作为执行授权依据。

## 2. 双摘要机制与无变化推送去重（0.2.2）
1. **`snapshot_digest`（完整信封摘要）**：覆盖包含 `export_seq`、`snapshot_at`、`snapshot_at_ms` 在内的完整核心信封，用于接收端防篡改校验（`SNAPSHOT_TAMPERED`）与同 `(ledger_rev, export_seq)` 冲突检测（`SNAPSHOT_CONFLICT`）。
2. **`content_digest`（稳定展示内容摘要）**：仅覆盖展示内容（`projects`, `chats`, `rules`, 去除 `resolved_at` 的 `effective_by_chat`, `pending_proposals`, `history_status`, `conflicts`, `sources_summary`, 去除导出序号与时间戳的 `nero_state`），用于判断前后两次导出是否存在实质展示变化。
3. **去重规则**：
   - 当 `prev_snapshot` 与当前导出满足 `ledger_rev` 相同、`content_digest` 相同、且 `prev_snapshot.sync_meta.possibly_stale` 不为 `true` 时：`export_snapshot` 不递增 `export_seq`，返回 `incremental.mode = "unchanged"`, `incremental.changed = false`；`MuseSpaceAdapter.sync_readonly_snapshot` 跳过 `action_writer` 调用，返回 `status = "noop_unchanged"`, `pushed = false`。
   - **以下情况必须继续推送**：
     - 临时规则跨越生效起点（`effective_at`）或失效时刻（`expires_at`），导致 `rules` / `effective_by_chat` / `stamp` 变化从而改变 `content_digest`。
     - 待核实提议数量或内容摘要变化（即使 `ledger_rev` 未变）。
     - 上次同步失败导致本地缓存标记 `possibly_stale = true`（恢复推送成功后自动清除为 `false`）。

## 3. 防降级与失败保留
- 接收端比较 `(ledger_rev, export_seq)`：任意旧快照均以 `OLD_SNAPSHOT_REJECTED` 拒绝覆盖。
- 推送或写入失败时保留上次完整快照，写入 `sync_meta.possibly_stale = true` 与 `last_error`，并抛出 `SYNC_FAILED`。

## 4. 纯只读 Nero 页面接入（`muse_adapter/nero_readonly.html` + `muse_adapter/nero_adapter.js`）
- 页面通过 `createNeroReadOnlyAdapter(loadSnapshotFn)` 读取快照：
  - `read()` 返回 `nero_state`、脱敏 `pending_proposals`、`conflicts`、`snapshot_at(_ms)`、`export_seq`、`possibly_stale`、`sync_error`。
  - `effective(chatId, expectedStamp)` 校验 `expectedStamp`（不匹配抛 `RELOAD`），过滤未来未生效与已过期规则，透出 `next_transition_ms`。
  - `preview()` / `propose()` / `save()` 一律抛出 `NO_AUTH`。
- 页面动态选择有效初始作用域（首个对话 -> 首个项目 -> `global`），不写死旧作用域；当 `possibly_stale=true` 或本地时钟跨过临时规则边界时显示明确告警/重拉提示；快照缺失或异常时不回退演示假数据。


---

## 0.3.0-rc1 协议升级（`muselatch-sync/0.3.0`）

1. **无变化跳过保留原信封元信息（修复 CLI `SNAPSHOT_CONFLICT`）**：
   - 当 `content_digest` 未变且上一次快照未标记 `possibly_stale` 时，`export_snapshot` 复用 `prev_snapshot` 的 `snapshot_at`、`snapshot_at_ms`、`resolved_at` 与 `snapshot_digest`，确保二次校验不会因时间戳变化误判 `SNAPSHOT_CONFLICT`。
   - CLI `export --out <path>` 自动读取已有 `<path>` 作为 `prev_snapshot`，无变化时返回 `status: "noop_unchanged"` 且 `pushed: false`。
2. **明确区分本地缓存与远端推送（修复只存本地误报 `pushed=true`）**：
   - `MuseSpaceAdapter.sync_readonly_snapshot()` 仅在真实调用 `action_writer` 并成功返回时置 `pushed: true`；
   - 未提供 `action_writer` 仅更新本地缓存时返回：`pushed: false`, `local_cache_updated: true`, `delivery_mode: "local_cache_only"`。
3. **前端原子包读取（修复跨版本混显）**：
   - `nero_adapter.js` 新增 `readBundle(chatId)` 与 `createNeroEditableAdapter(apiBaseUrl)`，单次请求返回同版本快照、有效规则与唯一待决主入口，杜绝 `read()` 与 `effective()` 跨版本拼接。
