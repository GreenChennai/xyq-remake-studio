# XYQ-Remake-Studio 实战踩坑与固化规范

> 更新时间：2026-12-31

## 1. 浏览器单窗口标签页复用（禁止多开窗口）
- **问题**：`extension/background.js` 的 `open_agent_window` 原先直接调用 `chrome.windows.create`，导致每次新建会话/任务都会弹出新的 Chrome 窗口，且关闭旧会话时容易误关整个窗口或遗留一堆空白/历史窗口。
- **已落实修复**：
  - `extension/background.js`：`open_agent_window` 默认在已有小云雀/当前焦点普通浏览器窗口内通过 `chrome.tabs.create({ windowId })` 开新标签页，仅当没有任何普通窗口或显式 `force_new_window: true` 时才新建窗口。
  - `extension/background.js`：`close_window` 优先按 `tab_id` 关闭单个标签页，避免关闭共享浏览器窗口。
  - `internal/service/service.go`：`EnsureAgentWindow` 在 `forceNewWindow` 时先关闭旧 `tab_id` 再在原 `window_id` 内开新标签页。
- **注意**：修改 `extension/background.js` 后需在 Chrome 扩展管理页点击一次「重新加载 / 刷新」生效。

## 2. 禁止脚本盲发自动回复（两段式 Agent 审核）
- **问题**：脚本在检测到疑似停顿或空白气泡时自动发送 `按原指令直接执行即可...`，导致视频已生成完毕或页面尚在思考时被误触发重复生成无关视频。
- **已落实修复**：
  - `internal/service/service.go`：`RunAgentTask` 永不自动调用 `reply_agent`；疑似未扣积分停顿时返回 `NeedsAgentReview: true` 与 `AgentReply`，交由主控 Agent 二次判断后再决定是否回复。
  - `internal/agentpolicy/policy.go` & `extension/content_xyq.js`：移除易误判词（如“语速偏快”），补全“技能学习/读取文件/思考中/大约还需”等进行中状态与完成态过滤，并排除自己发出的指令气泡。
  - `config.json`：`auto_reject_suggestions` 设为 `false`。

## 3. GLM 5.3 跳过「视频生成」技能与跟帖串词陷阱
- **问题**：直出提示词包含“不要调用剧本策划/分镜改写等技能”时，小云雀 GLM 5.3 Agent 偶发只加载「画布技能」而跳过「视频生成」技能，回复“本轮会话没有可用的视频生成工具”；若此时只发一句简短跟帖催促生成而不重申原剧本，模型会遗忘原台词，转而受声线样本主题词影响发生严重串词并擅自加 BGM/叠化切镜。
- **已落实修复**：
  - `internal/agentpolicy/policy.go`：`CompileExecutorPrompt` 在直出头部显式要求 `请先加载「视频生成」技能，再直接调用内置视频生成工具`（图片/音频同理），确保首轮即触发正确技能并锁定完整台词。

## 4. 参考素材挂载校验、积分误读与 SVG 点击异常
- **已落实修复**：
  - `extension/content_xyq.js`：向上遍历 composer DOM 精准定位 `input[type='file'][multiple]`，强制 `verified: true` 校验全部图片/音频挂载完成后才允许提交。
  - `extension/content_xyq.js`：`extractCredits()` 跳过“本轮消耗/扣除/花费”文本，避免把单次消耗误读为剩余积分。
  - `extension/content_xyq.js`：`safeClick` 兼容 SVG/非 `HTMLElement` 节点，避免在已有会话页复用时抛出 `el.click is not a function`。

## 5. 本地 FFmpeg 自动发现与强制视听抽检
- **已落实修复**：
  - `internal/pipeline/pipeline.go`：`AssembleClips` 在 `%PATH%` 找不到 `ffmpeg` 时自动探测本机常用路径（如 `D:\Github\SDKLib\ffmpeg\...\bin\ffmpeg.exe` 与 `D:\Github\MomentShift\tools\ffmpeg\ffmpeg.exe`）。
  - **验收红线**：每个生成片段都必须实际**观看画面 + 试听人声与台词**，绝不可仅凭文件大小、时长或响度数据判定通过。
