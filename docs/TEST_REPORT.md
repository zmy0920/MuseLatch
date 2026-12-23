# MuseLatch 0.4.5 自动化测试报告

> **严格分项口径说明**：本报告严格区分 Python 接口/集成测试、JS 适配层单元测试、JS 离线签批器单元测试、Node 仿真页面测试、真实浏览器测试与在线空间实测，不将不同维度的用例混算为一个含糊总数。

---

## 1. 分项测试统计汇总

| 测试类别 | 测试文件 | 通过数 / 总数 | 说明 |
|---|---|---:|---|
| **Python 接口与集成测试** | `tests/test_muselatch.py` (18)<br>`tests/test_recheck_021.py` (6)<br>`tests/test_recheck_022.py` (12)<br>`tests/test_release_030.py` (11) | **47 / 47** | 覆盖 0.2 核心、0.2.1/0.2.2 回归、0.3 双入口提议/撤回/回滚、正式库 Ed25519 四场景实测与 JS→Python 跨语言签批 |
| **JS 适配层单元测试** | `tests/test_nero_adapter.js` | **5 / 5** | 覆盖只读/可编辑快照解析、错版与过期保护 |
| **JS 离线签批器单元测试** | `tests/test_offline_approver.js` | **4 / 4** | 覆盖纯 JS Ed25519 密钥生成/推导、Challenge 防篡改希校验、签发与防篡改验签 |
| **Node 仿真页面测试** | `tests/test_nero_ui_readonly.js` (9)<br>`tests/test_nero_ui_030.js` (9) | **18 / 18** | 覆盖只读页与 0.3 可编辑页（草稿隔离、双入口汇总、撤回、首次图形化公钥绑定、图形化回滚 Challenge/Receipt、一键备份） |
| **真实浏览器测试** | — | **0（未执行）** | 沙盒未安装 Chromium / Playwright，真实手机与桌面浏览器渲染由隔离实机验收覆盖 |
| **在线空间实测** | — | **0（严格隔离）** | 按纪律严禁触碰真实 Muse 空间、个人账号与生产数据 |

---

## 2. ML03-FINAL 重点新增验收项实测记录

1. **独立测试密钥 + 虚构正式库（`db_purpose=standard`，零模拟授权）四场景全覆盖**（`test_release_030.py::test_10_standard_db_full_four_scenarios_no_sim_auth`）：
   - **首次图形化绑定公钥**：`POST /api/approver/bind` 首次成功并回读确认；二次尝试覆盖返回 HTTP `403 AUTH_REQUIRED`。
   - **批准生效**：项目新建、规则 v1→v2 生效、图形化回滚恢复 v1 原文（`POST /api/rollback` 先返回 `403 AUTH_REQUIRED` + `rollback_rule` Challenge，携签名凭证后返回 `200 OK` 并回读确认恢复 v1 原文）。
   - **重放拒绝**：即使 `base_rev` 与签名均合法，复用已消费的 `receipt_id` 被 `consumed_receipts` 拦截返回 `403 AUTH_REQUIRED`（含重放提示）。
   - **过期拒绝**：历史时间签发的已过期 Ed25519 凭证被拦截返回 `403 AUTH_REQUIRED`（含过期提示）。
   - **改后旧批失效**：在 rev 2 签发提议 A 的凭证后，提议 B 先行生效推进账本到 rev 3；再用旧凭证提交提议 A（无论声明 rev 2 还是 rev 3）均被 `STALE` / `AUTH_REQUIRED` 拒绝。
   - **图形化一键备份与校验**：`POST /api/backup/create` 与 `POST /api/backup/verify` 返回 `200 OK` 且账本版本号一致。
2. **跨语言端到端签批实测**（`test_release_030.py::test_11_cross_language_js_offline_approver_to_python_standard_db`）：
   - 在 Node 中加载 `offline_approver/MuseLatch-Offline-Approver.html` 的纯离线 JS 核心，生成独立 Ed25519 密钥对；
   - 将公钥绑定到 Python 正式库（`standard`），生成包含中文规则原文的 Python Challenge；
   - 由 JS 离线签批器签发 Receipt JSON，回传 Python 正式库核验落库并回读验证原文逐字一致。
3. **图形化全流程页面仿真测试**（`test_nero_ui_030.js` 第 9 项 + `test_offline_approver.js` 4 项）：
   - 覆盖首次公钥绑定卡片自动显隐、图形化回滚触发 Challenge 并凭 Receipt 执行、图形化一键备份、以及离线签批器防篡改校验。

完整原始命令输出见 `tests/TEST_RESULTS.txt`。
