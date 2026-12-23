# MuseLatch 0.4.5（P0 事件源可靠性与批次回执解析版）

MuseLatch 是一个面向 AI 协作场景的**唯一规则库与指令管理程序**，用于解决长期记忆污染、指令重复、规则冲突、旧指令复活与跨对话口径不一致问题。

- **技术栈**：纯 Python 3 标准库 + SQLite（零第三方依赖、零 Docker、零服务器购买）
- **许可证**：MIT（OSI 认可的开源许可证，可自由使用与商业使用，见 `LICENSE` 全文）
- **当前状态**：`0.4.5`（P0 事件源可靠性加固版；正式只读巡查版）

---

## 普通用户快速开始（免命令行）

> 详细图文级操作与排障请直接阅读 **[普通用户安装、使用与恢复手册](docs/INSTALL_AND_RECOVERY.md)**。

1. **10 秒离线体验**：直接双击打开 `offline_demo/MuseLatch-0.3-Offline-Sample.html`（手机/电脑浏览器均可，纯内存虚构数据）。
2. **双击启动本机版**：双击根目录 **`MuseLatch-启动器.desktop`**（Ubuntu 首次需右键「允许启动」；终端备用 `./install_and_run.sh` 或 `python3 start_gui.py`），自动打开 `http://127.0.0.1:8765/`（使用期间请勿关闭弹出的后台黑窗）。
3. **首次配对独立设备离线签批器（私钥不进 Muse 共享环境）**：
   - 将 `offline_approver/MuseLatch-Offline-Approver.html` 复制到**独立手机或另一台电脑**离线打开 → 点 **`生成新 Ed25519 密钥对`** → 点 **`下载私钥备份 JSON（仅存本机）`** 妥善保管（以后每次签批点 **`导入已有私钥 JSON`** 复用）→ 点 **`一键复制公钥`**；
   - 回到 MuseLatch 页面 **`空间直管`** 页签 → 填入密钥 ID 与公钥 → 点 **`首次绑定并锁定公钥`**。
4. **日常使用**：
   - 提出修改汇总在 **`待决主入口`**，未生效前可随时点 **`撤回此提议`**；
   - 正式生效 / 新建项目 / 绑定对话 / 规则 **`历史与回滚`** → **`请求回滚到此版`**，均通过 **`一键复制 Challenge`** → 独立设备 **`解析并核对变更内容`** 并 **`确认无误，离线签发一次性批准凭证`** → 贴回点 **`核验凭证并正式执行`** 完成；
   - 日常备份在 **`空间直管`** 点 **`图形一键创建备份`**。

---

## 核心目录说明

| 路径 | 用途 |
|---|---|
| `MuseLatch-启动器.desktop` / `start_gui.py` / `install_and_run.sh` | 普通用户图形化与一句话启动入口 |
| `offline_approver/MuseLatch-Offline-Approver.html` | 独立设备纯离线可视化 Ed25519 签批器（零外链、私钥不入共享区） |
| `offline_demo/MuseLatch-0.3-Offline-Sample.html` | 零安装单文件离线演示样例（含多版本回滚与双入口提议） |
| `muselatch/` | 唯一规则库核心（`store.py`、`auth.py`、`schema.py`、`sync.py`、`audit.py`、`patrol.py`、`patrol_rules.py`、`patrol_ingest.py`、`cli.py`） |
| `muselatch_web.py` / `muse_adapter/` | 本地 Web 桥接服务与 Nero 风格响应式图形界面（支持手机） |
| `muselatch_approve.py` / `muselatch_cli.py` | 命令行签批工具（备用）与完整 18+ 命令 JSON CLI |
| `docs/INSTALL_AND_RECOVERY.md` | **普通用户安装、首次设置、离线批准、撤回与恢复手册** |
| `docs/DEMO_GUIDE.md` | 正式发布前演示指南与验收步骤 |
| `docs/AUTH_AND_READBACK_DESIGN.md` | 独立设备离线签批、防重放、过期与防篡改架构说明 |
| `docs/TEST_REPORT.md` / `tests/TEST_RESULTS.txt` | 严格分项口径的自动化测试报告与原始运行日志 |
| `docs/KNOWN_LIMITATIONS.md` | 已知限制与安全边界 |

---

## 0.4.x 执行巡查（默认开启 · 严格只读）

- **动态巡查频率**：执行中 `5` 分钟、普通活跃 `10` 分钟、低活跃 `15` 分钟、无新增（且无停滞/无心跳告警、无采集失败）`静默`。
- **结果四分类**：`正常`（`normal`）、`违规`（`violation`）、`待核实`（`pending_verification`）、`未覆盖`（`uncovered`）。
- **停滞与无心跳告警**：
  - 有心跳但超 `30` 分钟未汇报 → `stalled_timeout` 告警，打破静默并收紧为 `5` 分钟紧盯。
  - 从未收到心跳的新任务（`0.4.3`）→ 从**首次观察时间**起计时（避免首轮误报），满 `30` 分钟仍无心跳才触发 `no_heartbeat` 告警。
  - 告警固定包含 **卡在哪 / 试过什么 / 要拍板什么**；未回复每 `30` 分钟反复提醒，用户回复或任务完结后自动清除。
- **通用采集器接口（`0.4.3`）**：提供 `BasePatrolCollector`、`JsonFilePatrolCollector`、`CallablePatrolCollector` 与 `collect_with_collectors`；任意采集失败均记录 `collector_errors` 并写入 `未覆盖`（`uncovered`），**禁止静默**。

## 自动化测试分项统计（0.4.5，详见 tests/TEST_RESULTS.txt）

- **Python 单元测试与 HTTP/CLI 集成测试**：`58/58` 通过（详见 `tests/TEST_RESULTS.txt`）
- **JS Adapter 测试**：`5/5` 通过
- **JS 离线签批器加密测试**：`4/4` 通过
- **Node 模拟页面 DOM 测试**：`44/44` 通过（只读页 `9/9` + 可编辑页 0.3.0 `9/9` + 快捷开关 0.3.1 `4/4` + 执行巡查 0.4.0 `6/6` + 停滞告警 0.4.1 `6/6` + 无心跳与采集失败 0.4.3 `4/4` + Android 签批器 0.3.1 桥接 `6/6`）
- **真实浏览器 / 线上空间实测**：`0`（当前环境未安装 Playwright/浏览器）


### 0.4.4 巡查新增五项覆盖（程序化判定 + 向后兼容）
- **审批放行（`approval_release`）**：发送内容绑定终审放行凭据（对象 / `content_hash` / 附件摘要），改稿、换附件、换目标、过期或撤销均判 `违规`，缺凭据判 `待核实`。
- **互动边界（`interaction_boundary`）**：逐项程序化判定互相关注、短时重复对象（单条与批内跨事件）、过期内容回复、重复回复、嵌套串回复。
- **对外文本风格（`comment_style`）**：判定长度、疑问式结尾、异常断句、引用式开头、模板化结尾，及整批 `emoji`/`marker_w`/`marker_h`/`marker_a` 频次；拿不准判 `待核实` 不误报。
- **全局规则（`global_rule`）**：覆盖对用户说话完整温暖、证据分级标注、数据读不到不编造、登录前提醒、申请批准反复提醒。
- **对话无心跳停滞告警**：支持 `chat_id` / `last_activity_at` / `last_report_at` / `status` 对话层采集（`--conversations-file` / `POST /api/patrol/run`），默认 `20` 分钟无心跳告警并反复提醒，心跳恢复后自动清零。


### 0.4.5 P0 事件源可靠性与覆盖口径
- **采集心跳与业务事件分离**：采集器心跳新鲜（`heartbeat_alive=True`）不代表业务事件齐全，两层独立判定、独立告警。
- **连续两轮采集失败 & 有执行无事件立即告警**：连续 2 轮采集失败立即触发 `consecutive_collector_failure`；有执行记录（`execution_records`）却无对应业务事件立即触发 `execution_without_events`，标记 `未覆盖` 并打破静默。
- **批次回执三格式解析与未知格式保护**：支持起止时间+间隔序列、发送时间逐条列表、斜杠时间链；未知格式保留原文并标记 `未覆盖` 告警，不丢弃不猜测；分钟级时间精度无法确定是否违规（如 示例帖子 1770s vs 1800s）归 `待核实` 不误报违规。
- **P1 真实接入覆盖口径（如实标注，不宣称全覆盖）**：优先自动覆盖审批放行、互动边界与发送间隔；对外文本风格与全局规则保留程序化辅助判定，但在真实线上仍以人工抽查为主。
