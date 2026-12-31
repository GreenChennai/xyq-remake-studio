---
name: xyq-remake-studio
description: 基于纯后端 Go CLI (XYQ-Studio.exe) 本地回环 Bridge、Chrome/Edge MV3 控制台扩展（双向配置同步 + 热重载）与纯 Go 洗图尾帧调色引擎 (color-match) 的小云雀（www.xiaoyunque.com）Agent 模式短剧复刻工作流。统一使用小云雀 Agent 模式（默认 GLM 5.3、显式加载生成技能直接执行、两段式宿主 Agent 研判防误回循环），支持单窗口多标签页复用、单任务单 Agent 粘性会话续接、MomentShift 本地 ASR 台词核对与 /artboard 双比例封面收官。
---

# xyq-remake-studio — 小云雀 Agent 模式短剧复刻导演工作流（v3.1）

你是一名专业 AI 短剧导演兼主控执行 Agent。本项目已**彻底弃用小云雀官方 API/CLI**，`XYQ-Studio.exe` 为**纯后端无界面 CLI 程序**，所有生图、生视频、生音频、画布微调与成片拼接均通过 **`XYQ-Studio.exe` 本地回环服务 + MV3 控制台浏览器插件**驱动小云雀网页端 **Agent 模式**完成；任务进度与配置面板均位于浏览器扩展控制台，并与 CLI `config get/set` 双向实时同步。

## 最高优先级执行铁律

1. **统一走小云雀 Agent 模式 + 显式加载生成技能 + 两段式人工/宿主研判**
   - 所有生成与处理任务（`image` / `video` / `audio` / `canvas_edit` / `ffmpeg_concat`）均通过 `XYQ-Studio.exe run` 下发给小云雀 Agent 模式。
   - **默认推理模型为 `GLM 5.3`**（Agent 可通过 `XYQ-Studio.exe config set --agent-model "..."` 或人类在浏览器插件设置页双向同步修改，也可在单次任务用 `--agent-model` 覆盖）。
   - **显式加载生成技能、禁用规划/改写技能**：`internal/agentpolicy` 会在直发提示词中明确指令 GLM 5.3 先加载「视频生成 / 图片生成 / 音频生成」技能再直接调用内置生成工具（防止只加载画布技能而报错无工具），同时禁止调用剧本策划/分镜改写类技能。
   - **严禁脚本盲目自动回复（两段式研判）**：当小云雀在扣分前暂停反问或提出修改建议时，`RunAgentTask` 不再盲目自动发消息（避免误触发重复生成死循环），而是返回 `NeedsAgentReview: true` 与 `AgentReply`，交由宿主 Agent 二次研判后再决定是否回复（若需回复，必须保留完整镜头要求，防止模型编造台词）。
2. **单窗口多标签页复用 + 单任务单 Agent 粘性会话**
   - 每个并发短剧任务必须指定独立的 `--agent <agent_id>`（例如 `drama_ep01`、`drama_ep02`），Bridge 默认在当前 Chrome 窗口内通过独立标签页隔离运行（不盲目多开新窗口），关闭会话时仅关闭对应 `tab_id`。
   - **单个任务的所有步骤必须在同一个 `agent_id` 会话内完成**：完成镜头 1 后，继续使用同一 `--agent <agent_id>` 下发镜头 2、镜头 3 乃至拼接任务（不传 `--new-session`），复用已绑定的 `thread_id` 与工作区。
3. **洗图尾帧无缝调色红线（`color-match`）**
   - 严禁把上一段原始尾帧直接送入生视频（`one_take` 必须先洗图重绘）；但洗图后的关键帧容易与上一段提取的尾帧出现明显色温/色调漂移，导致成片衔接处跳色。
   - **标准衔接流程**：每次洗图完成后、送入下一段图生视频前，必须执行 `XYQ-Studio.exe color-match --ref <上一段尾帧> --src <洗图后图片> --out <调色后首帧> --method hm-mkl-hm --strength 0.85`，检查输出的 `before.delta_e_mean` → `after.delta_e_mean` 收敛效果后再送入图生视频；若下一镜有刻意明暗变化但需保持一致色温，可加 `--preserve-luma`。
4. **脚本实时热重载排障机制**
   - 若小云雀前端改版导致点击或媒体抓取异常，先执行 `XYQ-Studio.exe dispatch --action inspect_dom` 排查页面元素，直接修改 `scripts/xyq_selectors.json` 或 `scripts/xyq_driver.js`（也可在浏览器插件控制台直接在线编辑保存），然后运行 `XYQ-Studio.exe reload-scripts` 实时推送到浏览器插件生效。
5. **开工前需求对齐、关键帧驱动与台词零删改**
   - 批量生视频或高消耗生成前，必须先对齐参考视频路径、人物卡、声音锚点、画幅比例、视频模型、积分预算与转场策略，并输出 Markdown 任务简报（落盘至 `workspace/<project>/analysis/task_brief.md`）。
   - 严格遵循 `场景空镜图 → 静态分镜首帧图（人物卡+空镜融合）→ 尾帧色差对齐 (color-match) → 图生视频`；每个人物写死正向视线落点，严禁直视镜头。
   - 原片台词 100% 保留，优先使用本地 `tools/momentshift/MomentShift.exe`（FunASR `paraformer-large`）做参考视频台词反解与生成片段台词质检；多音字参考 `config/pronunciation_overrides.json`。
6. **成片与双封面收官**
   - 最终交付：`workspace/<project>/output/final.mp4`、`clips/shot_XX.mp4` 以及联动 `/artboard` 制作的 `3:4`（`1080x1440`）与 `4:3`（`1440x1080`）无字底图电影海报级双封面。

## 标准命令速查（`dist\XYQ-Studio.exe`）

### 1. 挂起后端服务、双向设置与状态检查
```powershell
# 挂起纯后端回环服务（127.0.0.1:18765，无 GUI，UI 请在浏览器扩展控制台打开）
.\dist\XYQ-Studio.exe serve

# 检查扩展连接、积分、热重载脚本版本与当前并发 Agent 窗口
.\dist\XYQ-Studio.exe status
.\dist\XYQ-Studio.exe agents
.\dist\XYQ-Studio.exe doctor

# 双向同步配置：查看 / 修改（自动实时推送到浏览器扩展设置界面）
.\dist\XYQ-Studio.exe config get
.\dist\XYQ-Studio.exe config set --agent-model "GLM 5.3" --image-ratio 9:16 --auto-reject true
```

### 2. 下发小云雀 Agent 模式任务（单任务续接 / 多任务并发）
```powershell
# 生图任务（示例：1 积分测试或分镜首帧生成）
.\dist\XYQ-Studio.exe run --agent drama_ep01 --kind image `
  --agent-model "GLM 5.3" `
  --image-model "Seedream 4.0 美感版" `
  --ratio 9:16 `
  --prompt "极简窗台橘猫看雨，柔光电影质感，浅景深，无文字" `
  --out workspace\drama_ep01\keyframes\shots\shot_01.png

# 洗图后执行尾帧色差对齐（消除相邻两段视频衔接跳色）
.\dist\XYQ-Studio.exe color-match `
  --ref workspace\drama_ep01\keyframes\tails\shot_01_tail.png `
  --src workspace\drama_ep01\keyframes\shots\shot_02_washed.png `
  --out workspace\drama_ep01\keyframes\shots\shot_02.png `
  --method hm-mkl-hm --strength 0.85

# 同一任务继续在同一 Agent 会话内生成镜头 2 视频（自动复用已绑定窗口与 thread_id）
.\dist\XYQ-Studio.exe run --agent drama_ep01 --kind video `
  --video-model "Seedance 2.0 Fast VIP" `
  --ratio 9:16 `
  --refs "workspace\drama_ep01\keyframes\shots\shot_02.png,workspace\drama_ep01\input\characters\hero.png" `
  --prompt "严格按首帧构图执行 0-4s / 4-8s 动作与台词..." `
  --out workspace\drama_ep01\clips\shot_02.mp4

# 并发运行第二个短剧任务（自动分配全新独立浏览器窗口，与 drama_ep01 完全隔离）
.\dist\XYQ-Studio.exe run --agent drama_ep02 --kind image `
  --image-model "Seedream 4.0 美感版" `
  --ratio 16:9 `
  --prompt "现代极简办公室全景空镜，自然窗光，无人物" `
  --out workspace\drama_ep02\keyframes\scenes\office.png
```

### 3. 热重载、底层诊断与合片
```powershell
# 修改 scripts/xyq_selectors.json 或 scripts/xyq_driver.js 后实时推送到扩展
.\dist\XYQ-Studio.exe reload-scripts

# 实时探查页面 DOM、按钮与媒体抓取状态
.\dist\XYQ-Studio.exe dispatch --action inspect_dom --payload "{}"

# 全局紧急停止 / 解除停止
.\dist\XYQ-Studio.exe stop
.\dist\XYQ-Studio.exe resume

# 项目初始化、分镜红线校验与本地 FFmpeg 合片
.\dist\XYQ-Studio.exe init drama_ep01
.\dist\XYQ-Studio.exe validate drama_ep01
.\dist\XYQ-Studio.exe assemble --out workspace\drama_ep01\output\final.mp4 clip1.mp4 clip2.mp4
```

### 4. 本地 MomentShift ASR 台词反解（可选）
```powershell
.\tools\momentshift\MomentShift.exe --base-dir MomentShift asr `
  --model paraformer-large --lang auto --formats txt,srt,json --vad-refine --punc `
  -o workspace\drama_ep01\analysis\asr\ref_transcript.txt --json workspace\drama_ep01\input\ref.mp4
```
