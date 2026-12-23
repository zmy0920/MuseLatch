# Changelog — MuseLatch

## 0.4.6 (2026-12-23)
- **多密钥离线审批器（网页版 + Android APK 同步更新）**：钥匙环可存多把钥匙、起名（如一号/二号）、点选切换，顶部醒目显示当前昵称与 key_id；生成新钥匙 key_id 重复直接拒绝、不覆盖已有；导入旧备份加入钥匙环（key_id 相同公钥不同拒绝）；每把钥匙单独导出备份（文件名带 key_id，单钥匙格式兼容旧版）；挑战 key_id 与当前钥匙不一致时红字警告并禁用签发（批量同样拦截），环里有匹配钥匙可一键切换。
- **旧版平滑迁移**：旧单钥匙数据自动迁移为钥匙环第一把（昵称默认「一号」），种子逐字保留，不用重新生成或重新绑定公钥。升级先导出备份确认、覆盖安装、不要卸载（卸载删 App 私有目录钥匙）。
- **Android 审批器源码入仓**（`approver_android/`）：同步 0.4.5 的批量签批、一页闭环、玻璃气泡界面，versionCode 3 / 0.4.6；零联网权限不变。
- **验证**：新增 `tests/test_keyring_046.js` 22 组全过（虚构钥匙：迁移、双钥匙切换、重复拒绝、导入冲突、签错拦截、批量签发验签、无桥网页流程）；核心规则库与巡查同 0.4.5 未改。

## 0.4.5 (2026-12-23)
- **P0 事件源可靠性引擎（新增 `muselatch/patrol_ingest.py`，接入 `patrol.py` / `cli.py` / `muselatch_web.py`）**：
  1. **采集心跳与业务事件分开判定**：新增 `collector_heartbeats` 采集心跳层与 `execution_records` 业务事件层独立评估；采集器心跳新鲜（`heartbeat_alive=True`）绝不掩盖业务事件缺失，分别输出 `collector_heartbeat_alerts` 与 `business_event_alerts`。
  2. **连续两轮采集失败 & 有执行无事件立即告警**：`state_file` 持久化 `consecutive_collector_failures`，同一采集器连续 2 轮失败立即触发 P0 `consecutive_collector_failure` 告警（成功后清零）；有执行记录却缺少对应业务事件立即触发 P0 `execution_without_events` 告警并记入 `未覆盖`，严禁静默或记正常。
  3. **批次回执三格式解析、未知格式原文保留与分钟级精度保护**：
     - 确定性解析三种已知批次回执格式：`start_end_intervals`（起止时间+间隔序列）、`timestamp_list`（发送时间逐条列表）、`slash_time_chain`（斜杠时间链）。
     - 未知回执格式不丢弃、不猜测解析，原样保留 `raw_text`/`raw_payload` 并记为 `未覆盖` 立即触发 P0 `unknown_receipt_format` 告警。
     - `muselatch/patrol_rules.py` 新增 `evaluate_interval_event` 与分钟级精度保护（±60 秒截断不确定区间）：时间精度仅到分钟级且无法确定是否违规（如 示例帖子 1770 秒 vs 1800 秒阈值）归 `待核实`，不误报 `违规`。
- **P1 真实事件覆盖口径如实标注**：`DEFAULT_PATROL_CONFIG["coverage_scope"]` 与巡查输出明确区分 P1 优先自动覆盖（审批放行、互动边界、发送间隔）与暂以人工抽查为主的规则域（对外文本风格、全局规则），不宣称全覆盖。
- **回归验证与测试扩展**：新增 `tests/test_release_045.py`（6 项），复现 23:44 未知回执未覆盖告警、27 条评论（15+12，其中 10 违规 23–28s、12 合规全正常）与审计日志逐条一致、连续两轮采集失败、有执行无事件、示例帖子 分钟级精度归待核实及 CLI/HTTP 集成；零回归批量审批、玻璃气泡界面与对话无心跳（19m/20m/恢复清零）。

## 0.4.4 (2026-12-22)
- **程序化巡查判定层（不再仅靠事件自报 `compliant` 字段，向后兼容旧 `events.json`/`tasks.json`）**：
  - 新增 `muselatch/patrol_rules.py`，为四大规则域提供确定性程序化判定（覆盖事件自报 `compliant=True` 的漏报）：
    1. **审批放行（`approval_release`）**：发送内容必须绑定 `release_ticket`（`target` / `content_hash` / `attachments` 摘要）；改稿、换附件、换目标、过期、撤销或未放行发送均判 `违规`，缺少凭据判 `待核实`。
    2. **互动边界（`interaction_boundary`）**：逐项程序化判定互相关注（`follow_back`）、短时重复对象（`repeat_target`，含单条与批内跨事件检测）、过期内容回复（`old_comment_reply`）、重复回复（`second_reply`）、嵌套串回复（`thread_intrusion`）。
    3. **对外文本风格（`comment_style`）**：判定字数长度、疑问式结尾、异常断句、引用式开头、模板化结尾，并新增整批频次检测（`emoji` / `marker_w` / `marker_h` / `marker_a`）；拿不准的边界句（如普通疑问句、样本仅 2 条）判 `待核实` 不误报。
    4. **全局规则（`global_rule`）**：覆盖对用户说话完整温暖（`user_reply_tone`）、证据分级标注（`evidence_level`）、数据读不到不编造（`missing_data_honesty`）、登录前提醒（`pre_login_reminder`）、申请批准反复提醒（`approval_repeat_reminder`）。
- **对话层无心跳停滞告警（默认 20 分钟阈值）**：
  - `muselatch/patrol.py` 新增 `evaluate_stalled_conversations(...)`、`collect_all_with_collectors(...)`，并扩展 `JsonFilePatrolCollector(..., conversations_file=...)` 采集对话层心跳（`chat_id` / `last_activity_at` / `last_report_at` / `status`）。
  - 无心跳满默认 `20` 分钟触发 `alert_type="conversation_no_heartbeat"` 告警，打破静默并收紧为 `5` 分钟紧盯，用户未回复持续反复提醒；收到新心跳或会话关闭后自动清零提醒计数与状态（`reminded_conversations` / `first_observed_conversations` 持久化在 `state_file`）。
  - CLI `patrol` 新增 `--conversations-file` / `--conversations-json` / `--conversation-timeout-minutes`（默认 `20`）；HTTP `POST /api/patrol/run` 同步支持 `conversations` 与 `conversation_timeout_minutes`。
- **回归测试扩展**：新增 `tests/test_release_044.py`（6 项），含 19 分钟不告警、20 分钟告警与反复提醒、心跳恢复清零及 CLI/HTTP 端到端实测；全部既有 0.4.3 批量审批、签批器一页闭环、390px/渐出/悬停修复与旧巡查测试零回归。

## 0.4.3 (2026-12-22)
- **多提议批量审批（单回执原子应用 · `base_rev` 一次推进）**：
  - `muselatch/store.py` 新增 `build_batch_proposal_challenge` 与 `apply_proposals_batch`（`operation="apply_proposals_batch"`）：一个挑战码携带多条待决提议的 `proposal_id`、`preview_hash`、`scope`、`rule_key` 与逐字原文 `raw_text`；一张 Ed25519 批准凭证在单事务（`BEGIN IMMEDIATE`）内原子应用所有已勾选提议，仅推进 `base_rev` 一次，并完成 SQLite 写后回读校验。
  - `muselatch_web.py`：`POST /api/challenge` 支持 `apply_proposals_batch`，新增 `POST /api/apply/batch`（直接凭回执内置已签名 `selected_proposal_ids` 过滤执行；未勾选的提议保持待决不受影响，篡改重塞会触发 `AUTH_REQUIRED` 拒写）。
  - 修复批量新增多条规则时 `_plan_put` 生成相同 `r_XXXXXX` 导致 `UNIQUE constraint failed: rules.id` 的问题，改为事务内自动分配唯一递增规则 ID。
- **离线签批器单页简洁化与视觉重做**（`offline_approver/MuseLatch-Offline-Approver.html`）：
  - 单页完成「粘挑战码 → 逐条核对原文可勾选 → 出批准码 → 复制」，提供「全选 / 全不选」与实时已选计数；任一条取消勾选后自动按剩余条目重算 `target_hash` 并签发，不影响其余条目。
  - 生成/导入/备份密钥区域改为可收起 `<details id="key-drawer">`，顶部保留密钥就绪状态胶囊，保留全部 Android 桥接 DOM ID 与导出/导入备份功能。
  - 统一采用浅色流光玻璃质感（`backdrop-filter: blur(22px) saturate(165%)`）、5 枚悬浮环境气泡、`fadeInUp`/`fadeInSoft` 渐进渐出动效（支持 `prefers-reduced-motion: reduce`）与手机端响应式布局（`<= 640px`）。
- **复审加固与主界面闭环**：补齐主界面「待决主入口」一键批量生成挑战码与 `/api/apply/batch` 适配层方法（`nero_adapter.js` + `nero_app.html`），修复巡查停滞告警内卡遗留深色背景；加固 `selected_proposal_ids` 类型校验与 `/api/apply/batch` 非法 ID 整批拒写；离线签批器新增直接粘贴自动解析与渐出动效；`tests/test_release_043.py` 扩展至 4 项显式覆盖过期/错版/重放/签名不符整批拒绝。
- **真机验收 3 处界面问题修复**：
  - 修复主界面手机 390px 横向溢出：`@media (max-width:860px)` 下 `main` 改为 `grid-template-columns:minmax(0,1fr)`，对 `#main-panel`/`.panel`/`.toolbar`/`.tabs`/卡片与表单容器统一加 `min-width:0;max-width:100%`，避免 `.tabs` 撑宽主列至 `505px`。
  - 接通 `fadeOutSoft`（`.fade-out`）运行时触发：主界面 `selectTab` 切页与离线签批器 `btn-clear-ch` / 清空输入框时动态添加 `.fade-out` 并在动画结束后移除/隐藏，同时防快速连续点击竞态。
  - 修复选中标签悬停白底白字：`button:hover` 排除 `:not(.active):not(.primary):not(.danger-btn)`，并显式声明 `.tab-btn.active:hover:not(:disabled)` 与 `.nav-item.active:hover:not(:disabled)` 保持渐变底白字。
  - 新增 `tests/test_nero_ui_043_fixes.js`（3 项断言，实测 390px CSS 规则、悬停排除规则及切页/清空时 `.fade-out` 实际挂载与卸载）。
- **回归测试扩展**：新增 `tests/test_release_043.py`（4 项，含 JS 签批器跨语言批量签发→Python HTTP 执行）与 `tests/test_offline_approver_043.js`（4 项断言）。

## 0.4.2 (2026-12-21)
- **无心跳告警（从首次观察计时避免误报）**：
  - 活跃任务缺少 `last_report_at` / `started_at` 时，首次观察仅写入 `first_observed_tasks`（`state_file` 持久化）且不报警；满 `stall_timeout_minutes`（默认 `30` 分钟）仍无心跳才触发 `alert_type="no_heartbeat"` 告警，打破静默并收紧为 `5` 分钟紧盯。收到心跳、用户回复或任务完结后自动清除计时与提醒状态。
- **通用采集器接口（采集失败显示未覆盖，禁止静默）**：
  - 新增 `BasePatrolCollector`、`JsonFilePatrolCollector`、`CallablePatrolCollector`、`collect_with_collectors`。
  - 任意采集器抛出异常或返回 `ok=False` 时，记录 `collector_errors` 并写入 `未覆盖`（`uncovered`）巡查条目，强制打破静默（`silent=False`, `emit_report=True`, `status="alert_collector_error"`），动态频率收紧至 `5` 分钟。
  - CLI `patrol --events-file/--tasks-file` 改为通过 `JsonFilePatrolCollector` 执行；`POST /api/patrol/run` 支持 `collector_errors`；前端「执行巡查」页新增 `collector-errors-box` 告警区并区分 `无心跳（首次观察后 X 分钟）` 标签。
- **版本文档对齐 `0.4.x`**：同步更新 `README.md`、`tests/TEST_RESULTS.txt`、`muselatch/__init__.py`、`muselatch/cli.py` 与 `muselatch_web.py` 标题说明至 `0.4.2`。
- **界面视觉重做（毛玻璃质感 · 悬浮气泡 · 渐进渐出动画 · 手机可用）**：
  - 重做 `muse_adapter/nero_app.html` 全套视觉样式，修复 `0.3.1`/`0.4.0` 遗留的深色文字/未定义变量混入浅灰背景问题。
  - 采用浅色流光背景与磨砂玻璃卡片（`backdrop-filter: blur(22px) saturate(165%)` + 柔光高光描边），新增 5 枚 GPU 加速悬浮环境气泡（`.ambient-bubbles`）与 `fadeInUp` / `fadeInSoft` 渐进渐出动效（支持 `prefers-reduced-motion: reduce`）。
  - 同步重做「基础快捷开关」与「执行巡查」面板（浅色玻璃 4 卡汇总、告警卡片与采集错误卡片），并优化手机端响应式布局（`<= 860px` 横向可滚动胶囊导航、2×2 巡查统计网格、可折叠动效抽屉），保留全部 DOM ID / `data-*` 与 JS 交互契约。
- **回归测试扩展**：新增 `tests/test_release_042.py`（3 项）与 `tests/test_nero_ui_042.js`（4 项断言）。

## 0.4.1 (2026-12-21)
- **巡查防停滞主动告警（修复“停了一夜没汇报、巡查静默没拦住”）**：
  - `muselatch/patrol.py` 新增停滞任务检测器（`stall_detection_enabled=True` 默认开启，默认超时 `30` 分钟无汇报判定停滞）。
  - **打破静默不变量**：只要存在停滞任务，即使 `events=[]` 也禁止进入 `silent_no_new`，强制输出 `status="alert_stalled"` 并收紧动态频率为执行中 `5` 分钟。
  - **结构化通知与未回复反复提醒**：主动告警固定包含 **卡在哪**（`stuck_at`）、**试过什么**（`tried`）、**要拍板什么**（`decision_needed`）及可直接发送的中文提醒正文；用户未回复（`user_replied=False`）时按 `repeat_reminder_minutes`（默认 `30` 分钟）反复提醒并递增 `reminder_count`，用户回复或任务完结后自动清除。
  - 停滞任务同步计入 `待核实`（`pending_verification`）分类，保持四分类汇总完整且严格只读（零账本写入）。
- **CLI / HTTP / 前端同步升级**：
  - CLI `patrol` 新增 `--tasks-json` / `--tasks-file` / `--stall-timeout-minutes` / `--repeat-reminder-minutes`。
  - HTTP `POST /api/patrol/run` 支持传入 `tasks` 与超时/反复提醒参数。
  - 前端「执行巡查」标签页新增红色 `stalled-alerts-box` 主动告警卡片，展示停滞时长、第 N 次提醒、卡在哪、试过什么、要拍板什么。
- **回归测试扩展**：新增 `tests/test_release_041.py`（3 项）与 `tests/test_nero_ui_041.js`（6 项断言）。

## 0.4.0 (2026-12-21)
- **执行巡查（默认开启 · 只读对照）**：
  - 新增 `muselatch/patrol.py` 通用执行巡查模块，默认开启（`enabled=True`），严格只读对照当前指令库版本（`ledger_rev`），绝不修改规则、提议或账本修订号。
  - 支持动态巡查频率：执行中 `5` 分钟、普通活跃 `10` 分钟、低活跃 `15` 分钟、无新增 `静默`（跳过冗余报告输出，支持基于事件摘要与状态文件的去重静默）。
  - 结果严格划分为 4 类：`正常`（`normal`）、`违规`（`violation`）、`待核实`（`pending_verification`）、`未覆盖`（`uncovered`）。
- **CLI / HTTP / 前端全链路接入**：
  - CLI 新增 `patrol` 子命令；本地 Web 服务新增 `GET /api/patrol/config` 与 `POST /api/patrol/run`，并在 `/api/bundle` 返回 `patrol_config`。
  - 前端新增「执行巡查」标签页，展示默认开启状态、4 档动态频率、当前核对的 `ledger_rev`、4 类统计卡片与只读巡查明细列表。
- **回归测试扩展**：新增 `tests/test_release_040.py`（3 项）与 `tests/test_nero_ui_040.js`（6 项断言）。

## 0.3.1 (2026-12-21)
- **指令库基础快捷开关（零表结构破坏）**：
  - 支持 `params.ui_control = "toggle"` 标记开/关型基础规则（如「申请不回复一直提醒」），`sync.py` 严格白名单导出 `ui_control`（仅透出 `"toggle"`，绝不泄露其他私有参数）。
  - 「有效规则」顶部新增「基础快捷开关」区块，暂停态的开关规则仍保持可见以便随时一键重新开启；点击开关无需重写文本提议，正式库下直接生成 `set_rule_status` 批准挑战，经独立设备离线签批凭证核验后生效；只读快照模式下开关保持禁用。
  - 图形化提议草稿区新增「设为开/关型基础规则」勾选框，普通用户免命令行即可创建开关型规则。
- **同步离线签批器 0.3.1**：与 Android 离线签批器 APK 0.3.1 同步（默认自建备份文件夹 `内部存储/Documents/MuseLatchKeys/`、App 内路径展示与一键复制、系统文件管理器打开目录、App 内备份文件清单及一键导入）。
- **回归测试扩展**：新增 `tests/test_release_031.py`（2 项）、`tests/test_nero_ui_031.js`（4 项）、`tests/test_approver_android_031.js`（6 项）。

## 0.3.0-rc3（正式发布前候选版，ML03-FINAL）

- **独立设备离线可视化签批器（零服务器、私钥不进 Muse 共享环境）**：
  - 新增 `offline_approver/MuseLatch-Offline-Approver.html` 单文件纯离线页面（纯 JS SHA-512/SHA-256 + RFC 8032 Ed25519，零 CDN、零网络请求），支持独立手机/电脑生成密钥、导出私钥备份、可视化解析并核对 Challenge `target_hash`、签发一次性短时效批准凭证（Approval Receipt）。
  - 跨语言实测验证：JS 离线签批器签发的含中文规则凭证与 Python `muselatch/auth.py` 100% 字节级互通。
- **普通用户全图形化闭环（免命令行）**：
  - 新增桌面启动器 `MuseLatch-启动器.desktop` 与 `start_gui.py`（自动初始化 `~/.muselatch/muselatch.db` 并拉起浏览器）。
  - 「空间直管」新增**首次图形化绑定外部签发公钥**卡片（绑定后自动隐藏且禁止静默覆盖）、**一键复制待签核 Challenge**、**图形化回滚恢复旧版**（详情页点击回滚自动生成 `rollback_rule` Challenge 并凭 Receipt 生效）及**图形化一键一致性备份**（`/api/backup/create`、`/api/backup/verify`）。
  - 重建 `offline_demo/MuseLatch-0.3-Offline-Sample.html` 并新增演示指南 `docs/DEMO_GUIDE.md`。
- **独立测试密钥 + 虚构正式库四场景实测（零模拟授权）**：
  - 新增 `test_release_030.py::test_10` 与 `test_11`、`tests/test_offline_approver.js`（4 项）及 `tests/test_nero_ui_030.js` 第 9 项，实测覆盖批准生效（含回滚恢复旧版）、重放拒、过期拒、改后旧批失效与跨语言签批。
  - 修复 `muselatch_web.py` 中 `/api/rollback` 携带已签发 `approval_receipt` 时需额外传 `confirm` 导致误报 `NEED_CONFIRMATION` 的问题。


## [0.3.0-rc2] — 2026-12-21

按 `ML03-NEXT` 要求完成三项正式发布前推进，全部沿用 MIT 许可。

### Added & Changed
1. **外部可信入口 Ed25519 批准凭证与 Schema v5 防重放（`muselatch/auth.py`, `muselatch/schema.py`, `muselatch/store.py`, `muselatch/cli.py`, `muselatch_approve.py`）**
   - 实现纯 Python 标准库 RFC 8032 Ed25519 密钥生成、签发与验签，零第三方依赖。
   - `SCHEMA_VERSION` 升级至 `5`，新增 `consumed_receipts` 单次凭证消费表与 `meta.trusted_approver_key_id` / `trusted_approver_pubkey` 公钥绑定（正式库绝不存私钥、绝不接受模拟授权或自报身份）。
   - `create_project`、`bind_chat`、`apply_put`、`set_rule_status`、`rollback_rule` 全面支持外部 `approval_receipt` 原子验签与防重放。
   - 新增独立人类侧签批器 `muselatch_approve.py`（`keygen` / `sign` / `pubkey`）及 CLI `challenge` 子命令、`--receipt-json` / `--receipt-file` 参数。
   - 在 `docs/AUTH_AND_READBACK_DESIGN.md` 明确列出平台具备可信身份与平台不具备可信身份时的两种完整架构。
2. **普通用户一句话安装与空间直管项目/对话/指令（`install_and_run.sh`, `muselatch_web.py`, `muse_adapter/nero_app.html`, `muse_adapter/nero_adapter.js`, `offline_demo/MuseLatch-0.3-Offline-Sample.html`）**
   - 新增 `install_and_run.sh` 一句话安装启动脚本；`muselatch_web.py` 默认 `~/.muselatch/muselatch.db` 自动初始化（免命令行）。
   - `muselatch_web.py` 新增 `/api/project/create`、`/api/chat/bind`、`/api/apply`、`/api/pause`、`/api/restore`、`/api/challenge`，无凭证时返回 `403 AUTH_REQUIRED` 并附带规范 `approval_challenge`。
   - `nero_app.html` 与离线样例新增「空间直管」页签，免命令行直接管理项目、对话归属、待决提议批准挑战与外部凭证粘贴执行。
3. **五类测试独立口径彻底对齐（`docs/TEST_REPORT.md`, `tests/TEST_RESULTS.txt`, `README.md`）**
   - 明确分开计数：Python 接口实测 **45 项**、JS 适配器单测 **5 项**、Node 模拟页面联调 **17 项**、真实浏览器 **0（未执行）**、线上空间 **0（未执行）**，消除 63/75 混算歧义。

---

## [0.3.0-rc1] — 2026-12-21
- 完成 0.3 可编辑双入口、唯一待决主入口、草稿隔离、撤回提议与六项专项修复（跨版本混显、快速切换串项、页面启动与页签点击、只存本地误报推送、CLI 无变化导出冲突、跨用途恢复拦截）。

## [0.2.2] — 2026-12-20
- 写锁等待跨边界防护、演练库持久化隔离、纯只读 Nero 页面与无变化快照去重。

## [0.2.1] — 2026-12-20
- 正式写入默认关闭、预览希全字段绑定、快照白名单脱敏、同 rev 单调 `export_seq`、执行依据失败阻断。

## [0.2.0] — 2026-12-20
- 唯一规则库 8 实体架构、18 个统一 CLI 子命令、执行前凭据校验、只读空间快照与旧规则污染扫描。
