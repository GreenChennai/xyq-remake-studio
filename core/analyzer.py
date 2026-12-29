"""Reference video breakdown & Stage-1 analysis helper (strictly analysis-only)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from .env_utils import find_ffmpeg, probe_media_duration
from .schemas import (
    CharacterPlacement,
    CharacterProfile,
    DialogueLine,
    SceneProfile,
    ShotSpec,
    SpatialCameraState,
    StoryboardProject,
)
from .timing_engine import ProjectTimingReport
from .transitions import (
    STRATEGY_LABELS,
    build_transition_plan,
    transition_plan_markdown_rows,
)


def detect_scene_cuts(
    video_path: str | Path,
    threshold: float = 0.30,
) -> list[float]:
    """Use FFmpeg scene-change filter to detect candidate cut timestamps in seconds."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg or not Path(video_path).exists():
        return [0.0]

    cmd = [
        ffmpeg,
        "-i",
        str(video_path),
        "-filter:v",
        f"select='gt(scene,{threshold})',showinfo",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    cuts = [0.0]
    for match in re.finditer(r"pts_time:([0-9]+\.?[0-9]*)", proc.stderr):
        ts = round(float(match.group(1)), 2)
        if ts - cuts[-1] >= 1.5:
            cuts.append(ts)
    return cuts


def extract_analysis_frames(
    video_path: str | Path,
    cuts: list[float],
    out_dir: str | Path,
) -> list[str]:
    """Extract low-res reference keyframes strictly for Agent visual analysis (NEVER for I2V)."""
    ffmpeg = find_ffmpeg()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    # Write a clear safety marker file
    (out / "_DO_NOT_FEED_TO_GENERATION.txt").write_text(
        "本目录帧图仅用于拉片分析构图、人数、运镜和台词，严禁作为生图或生视频输入。\n",
        encoding="utf-8",
    )
    if not ffmpeg or not Path(video_path).exists():
        return []

    saved: list[str] = []
    for idx, ts in enumerate(cuts, start=1):
        target = out / f"ref_cut_{idx:02d}_{ts:.2f}s.jpg"
        cmd = [
            ffmpeg,
            "-y",
            "-ss",
            f"{ts:.2f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "4",
            str(target),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
        if proc.returncode == 0 and target.exists():
            saved.append(str(target))
    return saved


def create_starter_storyboard(
    *,
    project_name: str,
    ref_video_path: str | Path,
    characters_dir: str | Path,
    voices_dir: str | Path,
    style_mode: str,
    ratio: str,
    cuts: list[float],
    orig_duration: float,
    timing_report: ProjectTimingReport | None = None,
) -> StoryboardProject:
    """Create a structured Stage-1 storyboard skeleton from detected cuts and input assets."""
    char_dir = Path(characters_dir)
    voice_dir = Path(voices_dir)

    char_files = sorted(
        p
        for p in char_dir.glob("*")
        if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
    ) if char_dir.exists() else []
    voice_files = {
        p.stem: str(p)
        for p in voice_dir.glob("*")
        if p.is_file() and p.suffix.lower() in {".wav", ".mp3"}
    } if voice_dir.exists() else {}

    characters: list[CharacterProfile] = []
    for idx, cf in enumerate(char_files):
        suffix = chr(65 + idx) if idx < 26 else str(idx + 1)
        role_id = f"角色{suffix}"
        characters.append(
            CharacterProfile(
                role_id=role_id,
                display_name=cf.stem,
                orig_feature=f"[请填写原片对应人物特征 - {cf.stem}]",
                character_card_path=str(cf),
                clothing_anchor="[请填写高区分度服装颜色与款式]",
                voice_audio_path=voice_files.get(cf.stem, ""),
                fixed_vocal_tag="[请填写年龄感+音域+音色质感，全片锁死]",
            )
        )

    if not characters:
        characters.append(
            CharacterProfile(
                role_id="角色A",
                display_name="主角A",
                orig_feature="[请填写原片主角特征]",
                character_card_path="input/characters/char_a.png",
                clothing_anchor="炭黑西装白衬衫",
                voice_audio_path="",
                fixed_vocal_tag="30岁低沉青年男声，略带磁性，中速清晰",
            )
        )

    scenes = [
        SceneProfile(
            scene_id="场景1",
            name="[请填写场景名称]",
            empty_scene_prompt="[请根据剧情与人物阶层填写高精度空镜构图、前中后景道具]",
            lighting_time_anchor="[请锁死唯一绝对光照与时间锚点，严禁昼夜切换与色温漂移]",
        )
    ]

    # Build shot skeletons from cut boundaries
    boundaries = [*cuts, round(orig_duration, 2)]
    timing_by_id = (
        {t.shot_id: t for t in timing_report.shots}
        if timing_report is not None
        else {}
    )
    shots: list[ShotSpec] = []
    for idx in range(len(boundaries) - 1):
        start_t = boundaries[idx]
        end_t = boundaries[idx + 1]
        timing = timing_by_id.get(idx + 1)
        if timing is not None:
            seg_len = int(timing.recommended_duration_sec)
            beats = list(timing.recommended_time_beats)
            asr_span = round(float(timing.speech_span_sec), 3)
            asr_rec = int(timing.recommended_duration_sec)
        else:
            seg_len = max(4, min(15, round((end_t - start_t) * 1.15)))
            beats = []
            asr_span = 0.0
            asr_rec = 0
        is_last = idx == len(boundaries) - 2
        shots.append(
            ShotSpec(
                shot_id=idx + 1,
                scene_id="场景1",
                orig_time_range=f"{start_t:05.2f}s-{end_t:05.2f}s",
                shot_size="中景",
                camera_move="[请填写100%复刻原片的运镜方式]",
                action_description="[请填写原片对应动作与情绪节奏]",
                duration_sec=seg_len,
                time_beats=beats,
                asr_speech_span_sec=asr_span,
                asr_recommended_sec=asr_rec,
                characters=[
                    CharacterPlacement(
                        role_id=characters[0].role_id,
                        depth_layer="中景",
                        horizontal_pos="居中偏左",
                        body_orientation="侧身45度面向右侧对手",
                        clothing_color=characters[0].clothing_anchor,
                        gaze_target="看向画面右侧对手的眼睛",
                    )
                ],
                dialogues=[
                    DialogueLine(
                        shot_id=idx + 1,
                        time_range=f"0-{seg_len}s",
                        speaker_id=characters[0].role_id,
                        evidence="正脸张嘴",
                        original_text="[请100%还原原片台词，零删改]",
                        pronunciation_fallback="无",
                        listeners_state="其余同框角色保持闭嘴倾听",
                    )
                ],
                spatial_state=SpatialCameraState(
                    lens_focal="35mm",
                    camera_base="continuous steadicam tracking shot",
                    axis_180="[请标注180度轴线与左右站位]",
                    screen_left_to_right=[characters[0].role_id],
                    start_framing="[请填写起幅构图]",
                    end_framing="[请填写落幅构图]",
                    transition_strategy="clean_keyframe",
                ),
                is_final_shot=is_last,
            )
        )

    return StoryboardProject(
        project_name=project_name,
        style_mode=style_mode,
        ref_video_path=str(ref_video_path),
        orig_duration_sec=orig_duration,
        ratio=ratio,
        characters=characters,
        scenes=scenes,
        shots=shots,
    )


def render_stage1_review_markdown(
    project: StoryboardProject,
    config: dict[str, Any],
) -> str:
    """Render Stage-1 human-readable Markdown with Tables 1-5 and credit budget."""
    tcfg = config.get("timing", {})
    cps = float(tcfg.get("chars_per_second", 4.2))
    buf = float(tcfg.get("breathing_buffer_seconds", 0.8))
    min_sec = int(tcfg.get("min_shot_seconds", 4))
    total_sec = sum(s.duration_sec for s in project.shots)
    t_orig = project.orig_duration_sec
    pg = config.get("pricing", {})
    rate = float(pg.get("default_credits_per_second", 20) or 20)
    model_name = config.get("video_generation", {}).get("model", "Seedance_2.5")
    est_credits_25 = int(round(total_sec * rate))
    plan = build_transition_plan(project, config)

    lines = [
        f"# 阶段一：拉片与全局资产锁定表 — {project.project_name}",
        "",
        f"- **风格模式**：{project.style_mode}",
        f"- **画面比例**：{project.ratio}",
        f"- **原片时长**：{t_orig:.1f}s ｜ **建议总时长区间**：{t_orig * 1.1:.1f}s – {t_orig * 1.2:.1f}s（收尾宽松上限 {max(t_orig * 1.30, t_orig * 1.2 + 4.0):.1f}s，合片不硬切）",
        f"- **当前设定总时长**：{total_sec}s ｜ **预估小云雀 {model_name} 积分**：约 {est_credits_25} 积分（按 {rate:g} 积分/秒估算；具体以 `pippit-tool-cli model describe` 与 `get-credit-balance` 实测为准）",
        "",
        "## 表 1：时长预算表",
        "| 分镜序号 | 原片时间段 | 台词字数 | 公式时长(s) | 设定时长(s) | 累计时长(s) |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    cum = 0
    for s in project.shots:
        cum += s.duration_sec
        f_sec = s.compute_formula_duration(cps, buf, min_sec)
        lines.append(
            f"| 镜头 {s.shot_id} | {s.orig_time_range} | {s.total_dialogue_chars} | {f_sec} | {s.duration_sec} | {cum} |"
        )

    lines.extend(
        [
            "",
            "## 表 2：全片人物映射与声学锚点表",
            "| 角色代号 | 原片人物特征 | 人物卡与服装锚点 | 参考音频母带 | 固定声学标签 |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for c in project.characters:
        lines.append(
            f"| {c.role_id} | {c.orig_feature} | {c.character_card_path} / {c.clothing_anchor} | {c.voice_audio_path or '无'} | {c.fixed_vocal_tag} |"
        )

    lines.extend(
        [
            "",
            "## 表 3：场景与绝对光影锚点表",
            "| 场景编号 | 场景名称 | 高精度空镜描述 | 绝对光照与时间锚点 |",
            "| :--- | :--- | :--- | :--- |",
        ]
    )
    for sc in project.scenes:
        lines.append(
            f"| {sc.scene_id} | {sc.name} | {sc.empty_scene_prompt} | {sc.lighting_time_anchor} |"
        )

    lines.extend(
        [
            "",
            "## 表 4：逐句台词与说话人核验表",
            "| 所属镜头 | 时间段 | 说话人 | 判定依据 | 原片台词 | 发音兜底 | 其余角色状态 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for s in project.shots:
        for d in s.dialogues:
            lines.append(
                f"| 镜头 {s.shot_id} | {d.time_range} | {d.speaker_id} | {d.evidence} | {d.original_text} | {d.pronunciation_fallback} | {d.listeners_state} |"
            )

    lines.extend(
        [
            "",
            "## 表 5：空间与机位连续性状态表",
            "| 所属镜头 | 焦段与基调 | 180°轴线与左右站位 | 起幅构图 | 落幅构图 | 衔接策略 | 衔接装置/遮挡物 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for s in project.shots:
        sp = s.spatial_state
        lr = " / ".join(sp.screen_left_to_right)
        dev = sp.transition_device or sp.hidden_cut_device or "—"
        label = STRATEGY_LABELS.get(sp.transition_strategy, sp.transition_strategy)
        lines.append(
            f"| 镜头 {s.shot_id} | {sp.lens_focal} / {sp.camera_base} | {sp.axis_180} ({lr}) | {sp.start_framing} | {sp.end_framing} | {sp.transition_strategy}（{label}） | {dev} |"
        )

    lines.extend(["", "## 表 6：镜间转场设计与合片计划（自动生成）", ""])
    if plan:
        lines.extend(transition_plan_markdown_rows(plan))
        lines.extend(
            [
                "",
                "> 合片规则：`occlusion_wipe`（遮挡）/ `whip_pan`（甩镜）/ `match_cut`（匹配剪辑）/ `one_take`（一镜到底尾帧续接）/ `angle_shift`（同场景换视角）在合片时**自动保持硬切**，绝不叠加叠化；"
                "只有 `dissolve` / `fade_black` / `fade_white` 会启用对应的 xfade + 音频交叉淡化。",
            ]
        )
    else:
        lines.append("（当前仅 1 个镜头，无镜间转场）")

    return "\n".join(lines) + "\n"


def _md_image_ref(path_str: str, base_dir: Path) -> str:
    """Format a Markdown-friendly image reference for previewing character cards directly in Markdown."""
    if not path_str:
        return ""
    p = Path(path_str)
    try:
        target = p.resolve().relative_to(base_dir.resolve()).as_posix()
    except Exception:
        if p.exists():
            return p.resolve().as_uri()
        target = str(p).replace("\\", "/")
    # Paths containing spaces/parentheses break Markdown image syntax unless wrapped in <...>.
    if any(ch in target for ch in " ()<>"):
        return f"<{target}>"
    return target


def _splicing_mode_label(shot: ShotSpec, index: int) -> str:
    st = (shot.spatial_state.transition_strategy or "clean_keyframe").strip()
    if index == 0:
        return "生成首帧（开篇独立高清首帧）"
    mapping = {
        "one_take": "使用上一镜头的尾帧洗图（低幅度高清洗图重绘，严禁原始尾帧直连）",
        "washed_tail_frame": "使用上一镜头的尾帧洗图（低幅度高清洗图重绘，严禁原始尾帧直连）",
        "angle_shift": "同场景换视角生成全新首帧（硬切）",
        "occlusion_wipe": "前景遮挡快速切换 + 新首帧（硬切）",
        "hidden_cut": "前景遮挡快速切换 + 新首帧（硬切）",
        "whip_pan": "快速甩镜 + 新首帧（硬切）",
        "match_cut": "形状/动作匹配剪辑 + 新首帧（硬切）",
        "dissolve": "柔化叠化过渡（xfade=fade）",
        "fade_black": "黑场淡入淡出过渡（xfade=fadeblack）",
        "fade_white": "闪白过渡（xfade=fadewhite）",
    }
    return mapping.get(st, "生成全新静态首帧（干净硬切）")


def render_task_brief_markdown(
    project: StoryboardProject,
    config: dict[str, Any],
    *,
    base_dir: Path | None = None,
    video_model: str = "",
    resolution: str = "",
    credit_budget: str = "",
    estimated_duration: str = "",
    cover_title: str = "",
    notes: str = "",
) -> str:
    """
    Render the mandatory Pre-Production Task Brief (开工前任务简报) with Markdown
    character-card image previews, per-shot splicing plan, model/budget lock & guardrails.
    """
    vcfg = config.get("video_generation", {})
    model_name = video_model or str(vcfg.get("model", "Seedance_2.5"))
    res_name = resolution or str(vcfg.get("resolution", "720p"))
    rate = float(config.get("pricing", {}).get("default_credits_per_second", 20) or 20)
    total_sec = sum(s.duration_sec for s in project.shots)
    t_orig = project.orig_duration_sec
    est_dur_text = (
        estimated_duration
        or f"约 {total_sec}s（建议区间 {t_orig * 1.1:.1f}s – {t_orig * 1.2:.1f}s，末镜保留 +1–2s 尾音缓冲）"
    )
    est_credits = int(round(total_sec * rate))
    budget_text = (
        credit_budget
        or f"预估约 {est_credits} 积分（按 {rate:g} 积分/秒估算；动工前请先 `model describe` 与 `get-credit-balance` 核实真实单价与余额）"
    )
    ref_base = base_dir or Path(".")

    lines: list[str] = [
        f"# 开工前任务简报（请用户确认后再动工）— {project.project_name}",
        "",
        "> 本简报用于在正式消耗积分、批量生图/生视频前与用户对齐全部关键参数、人物关系与成本边界，避免盲目开干造成人物错乱或积分耗尽。",
        "",
        "## 一、核心任务参数",
        "",
        f"- **参考视频**：`{project.ref_video_path or '（待补充）'}`",
        f"- **画面风格**：{project.style_mode}",
        f"- **画幅比例**：`{project.ratio}`",
        f"- **视频模型与分辨率**：`{model_name}` / `{res_name}`",
        f"- **参考视频时长**：{t_orig:.1f}s",
        f"- **预计成片时长**：{est_dur_text}",
        f"- **积分预算**：{budget_text}",
        f"- **首镜谨慎闸门与审批模式**：首镜生成后强制暂停自检与人工审片，通过后再由用户选择 `per_shot`（逐镜审片，推荐）或 `full_auto`（全流程自动）",
        f"- **审核脱敏**：{'已开启（用户显式要求）' if config.get('moderation', {}).get('moderation_sanitize') else '关闭（默认不改写原台词/画面词）'}",
        f"- **本地语音识别（MomentShift FunASR）**：默认模型 `{config.get('asr', {}).get('default_model', 'paraformer-large')}`，用于原片台词反解与生成片段台词一致性复核",
        f"- **成片双封面制作（`/artboard`）**：合片后由 Agent 生成 4:3 + 3:4 无字电影海报底图，再调用 `/artboard` 排版双封面"
        + (f"（暂定主标题：《{cover_title}》）" if cover_title else "（标题可成片后确认）"),
        "",
        "## 二、人物卡映射与预览",
        "",
    ]

    if not project.characters:
        lines.append("- （尚未登记人物卡，请在动工前补充每位角色的人物卡路径、原片对应关系与锚定声音方式）")
    else:
        for ch in project.characters:
            name = ch.display_name or ch.role_id
            voice_desc = (
                f"已绑定音频 `{ch.voice_audio_path}`"
                if ch.voice_audio_path
                else "锚定声音待确认（使用同名音频文件 / 小云雀生成 5–7s 干声 / 仅靠声学标签）"
            )
            lines.append(
                f"- **{name}**（`{ch.role_id}`，对应原片：{ch.orig_feature or '待补充'}；{voice_desc}）：`{ch.character_card_path or '待生成'}`"
            )
            lines.append(
                f"  - 服装锚点：{ch.clothing_anchor or '待补充'} ｜ 固定声学标签：{ch.fixed_vocal_tag or '待补充'}"
            )
            if ch.character_card_path:
                img_ref = _md_image_ref(ch.character_card_path, ref_base)
                lines.append(f"  - ![{name}]({img_ref})")
            lines.append("")

    lines.extend(["## 三、各个片段的拼接方式", ""])
    if not project.shots:
        lines.append("- （待完成参考视频拉片后逐片段列明）")
    else:
        for idx, shot in enumerate(project.shots):
            dev = shot.spatial_state.transition_device or shot.spatial_state.hidden_cut_device
            dev_str = f"（衔接装置：{dev}）" if dev else ""
            lines.append(
                f"- **片段 {shot.shot_id}**（{shot.duration_sec}s，场景 `{shot.scene_id}`）："
                f"{_splicing_mode_label(shot, idx)}{dev_str}"
            )

    lines.extend(
        [
            "",
            "## 四、缺失素材处理与防翻车确认项",
            "",
            "- **缺失素材生成策略**：宿主 Agent 有生图能力时优先本地直出；若无生图能力或遇 429，自动打包到 `handoff/待补素材包/`（含两段式纯净提示词 + 随附复制好的 `参考素材/` + `生成结果回填/`），绝不静默调用云端生图扣积分。",
            "- **角色关系与红线**：禁止人物看镜头、禁止垫片（V2V）、禁止原始尾帧直连、禁止 BGM/原声/字幕；多人镜头严格锁定人头数与左右站位。",
        ]
    )
    if notes.strip():
        lines.append(f"- **补充备注**：{notes.strip()}")
    lines.extend(["", "**请确认以上任务简报信息无误，回复「确认开工」后开始执行！**", ""])
    return "\n".join(lines)


def run_analysis(
    project_dir: str | Path,
    ref_video_path: str | Path,
    style_mode: str,
    ratio: str,
    config: dict[str, Any],
) -> tuple[StoryboardProject, Path]:
    pdir = Path(project_dir)
    analysis_dir = pdir / "analysis"
    analysis_dir.mkdir(parents=True, exist_ok=True)

    orig_dur = probe_media_duration(ref_video_path) or 15.0
    cuts = detect_scene_cuts(ref_video_path)
    frames = extract_analysis_frames(ref_video_path, cuts, analysis_dir / "ref_frames")

    meta = {
        "ref_video_path": str(ref_video_path),
        "orig_duration_sec": orig_dur,
        "detected_cuts": cuts,
        "extracted_analysis_frames": frames,
    }
    (analysis_dir / "probe_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    sb_path = analysis_dir / "storyboard.json"
    if sb_path.exists():
        project = StoryboardProject.load(sb_path)
    else:
        project = create_starter_storyboard(
            project_name=pdir.name,
            ref_video_path=ref_video_path,
            characters_dir=pdir / "input" / "characters",
            voices_dir=pdir / "input" / "voices",
            style_mode=style_mode,
            ratio=ratio,
            cuts=cuts,
            orig_duration=orig_dur,
        )
        project.save(sb_path)

    md = render_stage1_review_markdown(project, config)
    (analysis_dir / "storyboard_review.md").write_text(md, encoding="utf-8")
    return project, sb_path
