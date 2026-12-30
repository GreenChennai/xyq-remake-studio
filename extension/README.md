# 小云雀 Bridge 中继扩展 v3.1

本扩展是 `XYQ-Studio.exe`（纯后端 Go CLI）的唯一前端控制台与浏览器侧执行端，通过本地回环 `127.0.0.1:18765` 的 WebSocket (`/ws`) 与 REST API (`/api/*`) 与 Go 服务通信。

## 安装与启用
1. 在 Edge 或 Chrome 打开扩展管理页，开启「开发人员模式」。
2. 点击「加载解压缩的扩展」，选择本仓库下的 `extension/` 目录。
3. （推荐）在扩展「详细信息」中开启「允许用户脚本 (Allow User Scripts)」，即可启用 Layer B 动态 JS 驱动热注入；即使未开启，Layer A (`scripts/xyq_selectors.json`) 选择器热重载仍完全生效。
4. 启动纯后端服务：`.\dist\XYQ-Studio.exe serve`，将 `workspace/.bridge_token` 填入扩展弹窗保存并重连。
5. 点击弹窗中的**「打开控制台（任务进度与双向设置）」**即可进入完整控制界面（`dashboard.html`）。

## 核心能力
- **完整可视化控制台 (`dashboard.html`)**：
  - **任务与窗口监控**：实时查看所有并发 Agent 独立窗口、粘性 `thread_id`、当前任务、建议拦截次数与后端运行日志，支持一键重置会话或关闭窗口。
  - **双向同步设置中心**：网页端保存后自动写入本地 `config.json`；Agent 执行 `XYQ-Studio.exe config set ...` 修改设置时，控制台通过 `config_sync` 实时刷新同步。
  - **热重载脚本在线编辑**：直接在浏览器内编辑 `scripts/xyq_selectors.json` 与 `scripts/xyq_driver.js` 并一键保存热重载到所有小云雀标签页。
  - **快速任务派发与 DOM 体检**：支持直接下发 Agent 任务或执行 `inspect_dom` 排查页面元素。
- **多 Agent 独立窗口隔离**：每个并发 `agent_id` 自动分配独立浏览器窗口，互不抢焦点、互不串台。
- **Agent 模式纯执行器**：默认 `GLM 5.3`、主动清空技能芯片，仅保留画布与 FFmpeg。
