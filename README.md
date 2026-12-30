# xyq-remake-studio

基于 **Go 纯后端 CLI 回环服务 + Chrome/Edge MV3 可视化控制台扩展（v3.1）** 打造的**小云雀（`www.xiaoyunque.com`）Agent 模式短剧复刻、多 Agent 独立窗口调度与尾帧色差对齐工具集**。

> **架构声明（v3.1）**：
> - 本项目已**彻底弃用并删除**小云雀官方 API/CLI 及旧 Python 技术栈；
> - `XYQ-Studio.exe` 为**纯后端无界面 CLI 程序**（无 Wails 桌面窗口），挂起后作为 `127.0.0.1:18765` 本地回环服务与浏览器扩展联络执行任务；
> - 全部可视化设置、多 Agent 窗口与任务进程监控、实时日志与热重载脚本编辑均集中在**浏览器扩展控制台 (`dashboard.html`)**，并与 `XYQ-Studio.exe config get/set` 实现实时双向同步。

## 核心特性

- **纯后端 Go CLI (`XYQ-Studio.exe`)**：
  - 零桌面 GUI 依赖、启动快、内存占用极低。无参运行或执行 `XYQ-Studio.exe serve` 即可挂起本地回环 WebSocket/HTTP 服务。
  - 所有子命令（`run`、`config`、`color-match`、`status`、`agents`、`reload-scripts`、`dispatch`、`stop`/`resume`、`assemble`）直接面向主控 Agent 与自动化脚本。
- **浏览器扩展控制台 + 双向实时配置同步**：
  - 点击扩展图标中的「打开控制台」即可进入完整工作台，查看多 Agent 独立窗口、粘性会话 `thread_id`、实时运行日志、在线编辑 `scripts/` 脚本并修改全部配置。
  - **双向同步**：Agent 通过 `XYQ-Studio.exe config set --agent-model ...` 修改配置时，Go 后端写入 `config.json` 并经 WebSocket `config_sync` 实时推送刷新到扩展页面；人类在扩展设置页点击「保存并同步」也会即时写入 `config.json` 并对后续 CLI 任务生效。
- **多 Agent 并发独立窗口隔离 + 单任务粘性会话**：
  - 不同 `agent_id` 自动分配独立浏览器窗口（`chrome.windows.create({ focused: false })`）与专属互斥锁，互不干扰。
  - 同一 `agent_id` 自动绑定并续接 `thread_id`，单任务的生图/生视频/生音频/拼接全流程在同一窗口同一会话内完成。
- **小云雀 Agent 纯执行者铁律（默认 `GLM 5.3`）**：
  - 统一走小云雀 **Agent 模式**，默认推理模型 `GLM 5.3`，禁止思考与使用技能（Skills），仅允许使用「画布」与「FFmpeg」，并自动拒绝小云雀 Agent 提出的任何修改建议。
- **洗图尾帧无缝调色引擎 (`XYQ-Studio.exe color-match`)**：
  - 针对「上一段提取尾帧（`--ref`）与洗图重绘后的下一镜关键帧（`--src`）存在配色断层」问题，内置纯 Go 零依赖的 `hm-mkl-hm`（直方图匹配 + Monge-Kantorovich 线性色彩迁移 + 直方图匹配，参考 `hahnec/color-matcher`）、`mkl`、`oklab`、`reinhard` 四种算法，结合 `artboard` 风格的 `--strength` 柔和融合与 `--preserve-luma` 明度保护，自动输出调色前后 CIELAB ΔE 色差收敛报告。

## 快速开始

### 1. 构建与挂起纯后端服务

```powershell
# 编译纯后端 CLI 可执行文件（自动注入版本号）
powershell -ExecutionPolicy Bypass -File build.ps1

# 挂起纯后端回环服务（127.0.0.1:18765）
.\dist\XYQ-Studio.exe serve
```

### 2. 安装浏览器扩展并打开控制台

1. 打开 `edge://extensions` 或 `chrome://extensions`，开启「开发人员模式」，点击「加载解压缩的扩展」，选择仓库内的 `extension/` 目录。
2. 获取配对令牌：`.\dist\XYQ-Studio.exe token`（保存在 `workspace/.bridge_token`）。
3. 点击浏览器工具栏的「小云雀 Bridge 中继」图标，填入主机 `127.0.0.1`、端口 `18765` 与配对令牌保存连接，然后点击**「打开控制台（任务进度与双向设置）」**即可查看全部界面。

### 3. 常用 CLI 指令

```powershell
# 查询连接、积分、热重载脚本与多 Agent 窗口进程
.\dist\XYQ-Studio.exe status
.\dist\XYQ-Studio.exe agents

# 双向同步配置：查看 / 修改（实时推送至浏览器扩展 UI）
.\dist\XYQ-Studio.exe config get
.\dist\XYQ-Studio.exe config set --agent-model "GLM 5.3" --image-ratio 9:16 --video-model "Seedance 2.0 Fast VIP"

# 下发 Agent 模式任务（不同 --agent 自动分配独立窗口，同 --agent 自动续接会话）
.\dist\XYQ-Studio.exe run --agent drama_a --kind image `
  --image-model "Seedream 4.0 美感版" `
  --ratio 9:16 `
  --prompt "一只橘猫坐在极简木质窗台上看雨，柔光电影质感，无文字" `
  --out workspace\demo\shot_01.png

# 洗图尾帧色差对齐（消除相邻两段视频衔接处色调跳变）
.\dist\XYQ-Studio.exe color-match `
  --ref workspace\demo\tail_shot_01.png `
  --src workspace\demo\washed_shot_02.png `
  --out workspace\demo\shot_02_matched.png `
  --method hm-mkl-hm --strength 0.85

# 热重载 scripts/ 选择器与驱动脚本
.\dist\XYQ-Studio.exe reload-scripts

# 紧急停止 / 解除停止 / 环境自检 / 本地 FFmpeg 合片
.\dist\XYQ-Studio.exe stop
.\dist\XYQ-Studio.exe resume
.\dist\XYQ-Studio.exe doctor
.\dist\XYQ-Studio.exe assemble --out workspace\demo\output\final.mp4 clip1.mp4 clip2.mp4
```

## 目录结构

```text
xyq-remake-studio/
├── cmd/xyq-studio/         # 纯后端 CLI 主入口（serve 挂起服务 / CLI 子命令）
├── internal/
│   ├── agentpolicy/        # 纯执行者系统指令封装（GLM 5.3 / 禁技能 / 仅画布+FFmpeg / 自动拒建议）
│   ├── bridge/             # 本地回环 WebSocket 桥接、热重载推送与 config_sync 广播
│   ├── buildinfo/          # 版本号与应用元数据
│   ├── cli/                # CLI 子命令实现（run / config / color-match / dispatch / assemble）
│   ├── colormatch/         # 纯 Go 洗图尾帧调色引擎（hm-mkl-hm / mkl / oklab / reinhard + Lab ΔE）
│   ├── config/             # config.json 与 .bridge_token 持久化
│   ├── diag/               # 结构化诊断日志
│   ├── httpapi/            # 纯后端 127.0.0.1 HTTP API（含扩展 CORS 与 Token 鉴权）
│   ├── pipeline/           # 环境自检、项目初始化、分镜校验与 FFmpeg 合片
│   ├── scheduler/          # 多 Agent 独立窗口池与单任务粘性会话调度器
│   ├── scripts/            # 热重载脚本管理（SHA-256 版本校验）
│   └── service/            # 统一任务编排、配置双向同步与产物自动落盘
├── scripts/
│   ├── xyq_selectors.json  # 可热重载的 DOM 选择器、CDN 匹配与状态正则
│   └── xyq_driver.js       # 可热重载的页面扩展钩子脚本
├── extension/              # Chrome/Edge MV3 扩展（v3.1.0，含完整控制台 dashboard.html）
├── config/                 # 模型计价参考与读音防错表
├── tools/momentshift/      # 本地 MomentShift ASR CLI（可选）
├── SKILL.md                # 主控 AI Agent 技能执行规范
└── build.ps1               # Windows 生产构建脚本
```

## 测试

```powershell
go test -v ./...
```
