# xyq-remake-studio 全面重构与迭代方案（Go + Wails v3 + 浏览器插件热加载 + 多 Agent 窗口调度）

> 日期：2026-12-29  
> 目标仓库：`D:\Github\xyq-remake-studio`  
> 参考技术栈：`D:\Github\my-scripts\AXD-Tool-Hub`（Go 1.27 + Wails v3 + `//go:embed` Magpie 风格单屏工作台）

---

## 一、开源轮子与社区资料调研结论

在动工前，针对「本地回环桥接 + Chrome/Edge MV3 扩展 + 动态脚本热加载 + 多窗口 Agent 隔离」四个核心问题，调研了 GitHub 与社区主流实践：

1. **本地回环 WebSocket + Chrome MV3 扩展桥接架构**
   - **`ofershap/real-browser-mcp`**：验证了「本地服务 ↔ `127.0.0.1` WebSocket ↔ Chrome MV3 扩展」直接复用用户已登录真实浏览器会话的可行性，避免 Playwright 独立 Profile 登录态失效、风控与验证码问题。
   - **`phoenixlucky/mcp-chrome-2026`**：采用 Windows 桌面客户端（带托盘与连接诊断面板）+ 本地回环服务 + MV3 扩展形态，本地往返延迟 `< 50ms`，显著优于 CLI 轮询。
   - **`navidshad/remote-browser-mcp` & `agent-sh/agent-chrome-bridge`**：强调双端 Token 鉴权（扩展 WS Token 与本地管理 API 隔离）、状态接口鉴权保护以及通过扩展直接操控多标签/多窗口，而不依赖外部远程调试端口。

2. **Chrome/Edge Manifest V3 脚本热加载机制（2025–2026 最佳实践）**
   - **`Mintminds RequestLite` & `chrome.scripting` / `chrome.userScripts`（Chrome/Edge 120+ / 135+ / 138+）**：
     - MV3 禁止普通 Content Script 使用 `eval()` / `new Function()` 执行远程字符串代码。
     - Chrome 120 起引入官方 `chrome.userScripts` API，Chrome 135 新增 `chrome.userScripts.execute()`，Chrome 138+ 需在扩展详情页开启「允许用户脚本 (Allow User Scripts)」开关（120–137 开启开发者模式即可）。
     - **双层热加载策略（兼顾 100% 零门槛与完整 JS 热更）**：
       - **Layer A（零权限配置热加载，始终生效）**：将小云雀页面全部语义选择器、正则规则、模式/模型映射、技能禁用检查、反问拦截词库、等待超时策略抽离为 `scripts/xyq_selectors.json`；Go 服务提供 `/api/scripts/bundle` 与 `POST /api/scripts/reload`，通过 WebSocket 推送 `scripts.reload` 指令，扩展立即热更新所有已打开小云雀标签页的内存规则，无需刷新页面或重载扩展。
       - **Layer B（完整 JS 驱动热加载）**：`manifest.json` 声明 `"userScripts"` 权限；当检测到 `chrome.userScripts` 可用时，收到 `scripts.reload` 后直接从本地 Go 服务拉取最新 `scripts/xyq_driver.js` 并通过 `chrome.userScripts.register()` / `execute()` 注入页面；若开关未开启，自动降级为 Layer A 规则热加载，并提供 `chrome.runtime.reload()` 一键重载兜底。

3. **小云雀（`www.xiaoyunque.com`）Agent 模式生产实践**
   - 官方 CLI（`pippit-tool-cli`）存在功能缺失、任务状态监测不全、假活静默失败、与网页端最新 Agent 能力脱节等问题，必须**彻底弃用并删除**。
   - 实测网页端 **Agent 模式（默认推理模型 `GLM 5.3`）** 稳定性远高于传统独立模式，且支持在同一会话线程（`thread_id`）内连续完成图片生成、视频生成、音频生成、画布简单处理与 FFmpeg 拼接。

---

## 二、仓库清理与重构范围

### 2.1 彻底删除项
- 官方 CLI / API 封装与旧 Python 后端：`core/xyq_client.py`、`core/job_watchdog.py`、`core/browser_bridge.py`、`core/agent_bridge_runner.py`、`core/*.py`、`run.py`、`tests/*.py`、`scripts/build_bridge_exe.py`、`scripts/xyq_bridge_launcher.py`、`scripts/sync_magpie_skill.py`、`vendor/pippit-cli/`。
- 残留垃圾与备份：`Microsoft/`、`build/`、`dist/XYQ-Bridge-Server.exe`、`dist/config.yaml`、`.pytest_cache/`、`*.bak`、`_probe_xyq.mjs`。

### 2.2 保留与迁移项
- **保留用户资产与配置**：`workspace/`（全部已有短剧项目与 `.bridge_token`）、`vendor/momentshift/`（本地 FunASR CLI）、`config/pronunciation_overrides.json`、`config/xyq_models_pricing.json`。
- **Go 全面重写**：本地桥接服务、多 Agent 窗口调度器、热加载脚本引擎、Agent 纯执行者策略层、本地视频/音频/分镜校验/合片/ASR 流水线、Wails v3 桌面 GUI 与 CLI。

---

## 三、目标架构设计（与 AXD-Tool-Hub 同款 Go 技术栈）

```text
D:\Github\xyq-remake-studio\
├── cmd/xyq-studio/                 # 单二进制入口：Wails v3 桌面 GUI / --web / CLI 子命令
├── internal/
│   ├── buildinfo/                  # 应用名「小云雀创作工作台」与 {YY}.{MMDD}.{HHMM} 版本号
│   ├── config/                     # config.json 持久化（端口、Agent 默认 GLM 5.3、脚本路径、UI 状态）
│   ├── diag/                       # XYQ-* 结构化诊断码与一键复制给 Agent 报告
│   ├── scripts/                    # 热加载脚本管理器（读取 scripts/xyq_selectors.json & xyq_driver.js，计算 SHA-256）
│   ├── agentpolicy/                # Agent 纯执行者策略（GLM 5.3、禁技能、禁思考、允画布/FFmpeg、拒建议自动回复）
│   ├── scheduler/                  # 多 Agent 独立窗口调度器（1 Agent = 1 Window + 1 粘性 Thread，并发隔离）
│   ├── bridge/                     # 127.0.0.1:18765 单端口 HTTP + WebSocket 回环服务（Token 鉴权 + 热重载广播）
│   ├── pipeline/                   # Go 本地处理引擎（项目初始化、分镜红线校验、多音字防错、FFmpeg 抽帧/合片、MomentShift ASR、积分估算、环境体检）
│   ├── service/                    # 统一业务编排层（驱动 GUI / HTTP API / CLI）
│   ├── cli/                        # 完整 CLI 子命令（serve / status / agents / run / reload-scripts / validate / assemble / doctor）
│   └── gui/                        # Wails v3 无边框桌面壳 + //go:embed Magpie 风格浅/深双主题前端
├── extension/                      # 重写的 Chrome/Edge MV3 扩展 v3.0
│   ├── manifest.json               # MV3 + tabs/windows/scripting/userScripts/storage/alarms/notifications
│   ├── background.js               # WS 回环主控、多窗口创建与隔离路由、热重载引擎、媒体下载
│   ├── content_xyq.js              # 语义化小云雀 Agent DOM 驱动（动态消费热加载选择器与策略）
│   ├── popup.html / popup.js       # Magpie 风格紧凑扩展面板（连接状态、窗口列表、脚本版本、热重载、紧急停止）
│   └── README.md
├── scripts/                        # 本地可实时修改并热加载的外部脚本目录
│   ├── xyq_selectors.json          # 语义定位器、Agent 偏好项、技能清理规则、反问拒绝模板
│   └── xyq_driver.js               # 可经 userScripts 热注入的实时页面驱动补丁脚本
├── config/                         # pronunciation_overrides.json / xyq_models_pricing.json
├── docs/                           # REWRITE_PLAN.md / ARCHITECTURE.md
├── build.ps1                       # 自动注入版本号并编译 dist\XYQ-Studio.exe
├── go.mod / go.sum
├── SKILL.md                        # 全新 Agent 技能执行规范（纯浏览器插件 + Go + Agent 模式）
└── README.md
```

---

## 四、核心机制详细设计

### 4.1 多 Agent 并发窗口调度（Requirement #6 & #8）
- 每个主 Agent 任务携带唯一 `agent_id`（例如 `drama_anxinde`、`drama_chuangkelong`）。
- **一 Agent 一窗口**：首次调度时，Go `scheduler` 向扩展下发 `open_agent_window`，扩展调用 `chrome.windows.create({ url: HOME_URL, focused: false })` 创建专属浏览器窗口，绑定 `agent_id -> { window_id, tab_id, thread_id }`。
- **一任务一 Agent 粘性会话**：首个片段提交后，小云雀 URL 生成 `thread_id=...`，扩展立即回传并持久化至 `scheduler`。同一 `agent_id` 后续的第 2、3…N 个片段/生图/生音/画布/FFmpeg 拼接任务，**直接在该窗口的同一 Agent 会话线程中继续发送指令**，绝不新开窗口、绝不新开 Agent、绝不刷新丢上下文。
- **并发与串行边界**：不同 `agent_id` 在各自独立窗口中并行执行（互不抢焦点、不串 DOM）；同一 `agent_id` 内部通过 Go 互斥锁严格串行，防止同线程并发输入冲突。

### 4.2 小云雀 Agent 纯执行者约束（Requirement #7 & #9）
- **统一入口**：图片生成、视频生成、音频生成、画布素材处理、FFmpeg 成片拼接全部统一走 **Agent 模式**。
- **默认推理模型 `GLM 5.3`**：新会话启动时自动打开「模型选择与偏好设置 → 推理模型」选中 `GLM 5.3`（支持 `config.json`、GUI 设置页及单次请求 `agent_model` 参数随时修改）。
- **禁用技能 + 禁止思考 + 允许画布/FFmpeg**：
  - 提交前自动检测输入框附近已激活的「技能」标签并清除，禁止触发任何预设技能。
  - 自动注入强约束执行指令头：明确要求小云雀 Agent 仅作纯执行者，不思考改写、不使用技能、仅在明确需要时允许使用「画布」和「FFmpeg」处理素材或拼接成片。
- **自动拒绝建议机制**：当轮询发现小云雀 Agent 暂停并提出修改时长、删改台词、调整方案或反问确认时，自动回复标准拒绝指令并命令其按主 Agent 原参数直接执行。

### 4.3 实时热加载链路（Requirement #3 & #5）
1. 修改 `scripts/xyq_selectors.json` 或 `scripts/xyq_driver.js`。
2. 调用 `POST /api/scripts/reload`（或点击 GUI 顶部「热重载脚本」/ 运行 `XYQ-Studio.exe reload-scripts`）。
3. Go `scripts.Manager` 重新读盘并计算新 `sha256` 版本号，经 WebSocket 向扩展广播 `{ type: "scripts.reload", bundle: { version, selectors, driver_js } }`。
4. 扩展 `background.js` 同步将新 `selectors` 广播至所有小云雀标签页（立即生效），并在 `chrome.userScripts` 可用时热更新注入 `driver_js`，回传更新结果给 Go 服务与 GUI 状态栏。

---

## 五、分阶段实施与验收计划

1. **阶段 1（清理与骨架）**：彻底删除官方 CLI 与 Python 旧代码及残留垃圾，初始化 `go.mod` 与完整目录结构。
2. **阶段 2（Go 核心后端）**：实现 `config`、`diag`、`scripts`、`agentpolicy`、`scheduler`、`bridge`、`pipeline`、`service`、`cli` 及单元测试。
3. **阶段 3（Wails v3 Magpie GUI）**：完整复刻 AXD-Tool-Hub 的 Wails v3 无边框窗口 + Magpie 浅/深主题 UI（桥接总览、多 Agent 窗口监视器、任务派发器、热加载脚本编辑器、系统设置、日志与诊断抽屉）。
4. **阶段 4（MV3 插件 v3.0 + 实时 DOM 研究）**：重写 `extension/` 与 `scripts/`，通过 CUA 在 Edge 重载扩展，实测小云雀全部 GUI 控件（Agent 模式、GLM 5.3、技能栏、上传、发送、会话复用），并修正选择器。
5. **阶段 5（实机端到端验收测试）**：
   - `go test ./...` + `go vet ./...` + `build.ps1` 构建 `dist/XYQ-Studio.exe`。
   - **真实 1 积分生图测试**：通过本地 Go 服务 → 浏览器插件 → 小云雀 Agent 模式（GLM 5.3 + Seedream 4.0 美感版 1 积分/张）完成真实生图并落盘验证。
   - **单 Agent 粘性续聊验证 + 多 Agent 独立窗口隔离验证 + 实时脚本热重载验证**。
6. **阶段 6（代码审查）**：按 `open-code-review-delegate` 技能规范（优先联动 `cc-haha`，若未运行则通过 `ocr delegate` 完整执行）完成全量 Review 并修复所有高危/中危问题。
