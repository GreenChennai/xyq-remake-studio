# xyq-remake-studio

基于小云雀官方 CLI（[`Pippit-dev/cli`](https://github.com/Pippit-dev/cli) / `pippit-tool-cli`）打造的本地 AI 短片复刻流水线，覆盖**参考视频拉片、台词识别、分镜硬校验、素材准备、首镜闸门审批、分段转场合片与双封面导出**全流程。

## 核心特性

- **开工简报与分镜校验**：拉片生成 `analysis/task_brief.md` 确认需求与预算；内置 `core/validator.py` 拦截时长超限、节拍缺失、视角/光照漂移、多角色口型冲突等常见翻车点。
- **官方协议直连与容错**：封装 `pippit-tool-cli`，支持原生 `.exe` 自动探测、跨进程限频队列、`jobs_state.json` 断点续传与失败重试。
- **首镜闸门与逐镜审批**：首镜生成后自动输出 12 帧接触表与审片页，支持人工通过后切换 `per_shot` / `full_auto` 模式，或记录反馈定向重抽。
- **分段转场合片**：支持硬切、视角切换、遮挡转场、甩镜、匹配剪辑、一镜到底、叠化与淡入淡出，按边界策略自动调用 FFmpeg 合片。
- **本地 ASR 接入（可选）**：支持接入 [MomentShift](https://github.com/GreenChennai/MomentShift) CLI（FunASR / Qwen3-ASR 等模型），用于参考视频台词反解与生成片段口播一致性复核。
- **缺失素材交接包 & 浏览器 Bridge**：宿主无生图能力时自动打包 `handoff/待补素材包/`；附带 `extension/`（Chrome MV3 插件）与本地 `127.0.0.1` Token 鉴权 Bridge 中继。

## 环境准备

1. **Python 3.10+** 与 **FFmpeg / FFprobe**（加入系统 `PATH`，或通过 `XYQ_FFMPEG_DIR` 指定目录）。
2. **小云雀 CLI**：安装 `@pippit-dev/cli` 并完成登录（可通过 `XYQ_PIPPIT_CLI` 指定路径）。
3. **MomentShift CLI（可选，用于本地 ASR）**：将可执行文件放入 `vendor/momentshift/MomentShift.exe`，或设置环境变量 `XYQ_MOMENTSHIFT_CLI`。

```bash
# 检查运行环境
python run.py doctor
```

## 快速开始

```bash
# 1. 初始化项目、拉片并生成开工简报
python run.py init demo --ref-video /path/to/ref.mp4
python run.py analyze demo --ratio 9:16 --asr
python run.py brief demo --model "Seedance 2.0 Fast VIP" --budget "上限 500 积分"

# 2. 编辑 workspace/demo/analysis/storyboard.json 后执行校验
python run.py validate demo

# 3. 素材准备（缺失素材自动导出到 handoff/待补素材包/，回填后回收）
python run.py prepare demo
python run.py collect-handoff demo
python run.py validate demo --check-files

# 4. 首镜闸门生成与审片
python run.py gen-videos demo --dry-run
python run.py gen-videos demo --shot 1
python run.py review-clip demo --shot 1 --asr
python run.py approve-clip demo --shot 1 --mode per_shot   # 或 --mode full_auto

# 5. 生成剩余镜头并按转场计划合片
python run.py gen-videos demo
python run.py assemble demo

# 6. 导出 3:4 / 4:3 宣发双封面规格（可联动 /artboard 排版）
python run.py covers demo --title "短片标题" --hook "核心看点"
```

## 目录结构

```text
xyq-remake-studio/
├── run.py                  # CLI 主入口
├── config.yaml             # 模型、时序、转场、ASR 与 Bridge 默认配置
├── SKILL.md                # AI Agent 技能执行规范
├── config/                 # 多音字/生僻字读音防错与模型计价参考
├── core/                   # 拉片、校验、提示词编译、转场、合片、ASR 与 Bridge 核心模块
├── extension/              # Chrome MV3 浏览器 Bridge 插件（127.0.0.1 Token 鉴权）
├── scripts/                # 本地 Bridge 启动器与技能同步脚本
└── tests/                  # 单元测试（pytest）
```

> 说明：`vendor/`（本地 ASR 模型与第三方参考仓库）和 `workspace/`（具体项目素材、视频与 `.bridge_token`）均在 `.gitignore` 中排除，不会随仓库提交。

## 测试

```bash
pytest
```
