# 小云雀 Bridge 中继 Chrome MV3 扩展

本扩展配合本地 Python Bridge (`core/browser_bridge.py` + `python run.py bridge serve`) 使用，复用你本机已登录的 Chrome 会话，驱动网页版小云雀 (`www.xiaoyunque.com`) 的图片生成能力。

## 3 步加载

1. 在 Chrome 地址栏打开 `chrome://extensions`，打开右上角「开发者模式」。
2. 点击「加载已解压的扩展程序」，选择本项目下的 `extension/` 目录。
3. 先在终端运行 `python run.py bridge token` 获取 32 位配对令牌（复制输出的令牌），然后点击浏览器工具栏中的「小云雀 Bridge 中继」图标，在弹窗中粘贴配对令牌并点击「保存并重连」。

> 注意：弹窗中的端口默认是 `18765`，需与 `python run.py bridge serve` 启动的端口一致。请确认已打开并登录 `https://www.xiaoyunque.com/home` 标签页。

## 使用前确认

- 终端已启动 `python run.py bridge serve`（默认仅监听 `127.0.0.1:18765`）。
- 弹窗顶部状态显示「已连接」，当前标签页为小云雀页面。
- 如需确认页面结构，可运行 `python run.py bridge inspect`。

## 安全红线（多重硬锁）

- **彻底禁止视频生成**：Python Bridge、`background.js` 与 `content_xyq.js` 均硬拦截任何视频指令（`generate_video` / `submit_video` / `task_type=video` / 点击「视频偏好 / 生成视频」），返回错误码 `VIDEO_GENERATION_BLOCKED`。
- **单会话生图预算**：默认最多 10 次生图请求（可在 `config.yaml` 的 `browser_bridge.max_image_requests_per_session` 调整），超限返回 `IMAGE_BUDGET_EXCEEDED`。
- **仅本机回环 + 令牌鉴权**：Bridge 只监听 `127.0.0.1`，所有 WebSocket 与 HTTP 控制请求都必须携带配对令牌（`workspace/.bridge_token`）。
- **全局紧急停止**：点击弹窗红色「紧急停止 (STOP)」按钮，或终端运行 `python run.py bridge stop`，会广播 `emergency_stop`、取消挂起指令并锁定后续调度。
