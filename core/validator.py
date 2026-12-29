"""Deterministic 10-point hard validator for xyq-remake-studio."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .env_utils import probe_media_duration
from .prompt_compiler import apply_opt_in_moderation
from .schemas import ShotSpec, StoryboardProject
from .transitions import (
    CANONICAL_STRATEGIES,
    VALID_TRANSITION_STRATEGIES,
    canonical_transition,
)


def _prev_clip_path_for(washed_tail: str, prev_sid: int) -> Path | None:
    """Infer workspace/<project>/clips/shot_XX.mp4 from a washed-tail image path safely."""
    try:
        parents = Path(washed_tail).parents
        if len(parents) < 3:
            return None
        return parents[2] / "clips" / f"shot_{prev_sid:02d}.mp4"
    except (IndexError, OSError):
        return None

# Vague plural nouns forbidden in first-frame prompts (Pain Point 8)
VAGUE_PLURALS = [
    "众人",
    "同事们",
    "几个人",
    "旁边几个人",
    "路人们",
    "大家",
    "一群人",
    "几个同事",
    "several people",
    "crowd of colleagues",
]

# Close-up keywords forbidden when headcount >= 3 (Pain Point 8)
CLOSEUP_TERMS = [
    "大特写",
    "特写",
    "extreme close-up",
    "close-up",
    "closeup",
    "ecu",
]

# Camera-look trigger words forbidden unless allow_look_at_camera=True (Pain Point 10)
CAMERA_LOOK_BLACKLIST = [
    "portrait",
    "facing camera",
    "looking at camera",
    "looking into lens",
    "looking at viewer",
    "direct eye contact",
    "直视镜头",
    "看着镜头",
    "对视镜头",
    "看向镜头",
    "盯着镜头",
]

# Six-No Taboo leakage keywords (Pain Point 1 & 9.5)
TABOO_LEAK_TERMS = [
    "背景音乐",
    "配乐",
    "bgm",
    "屏幕字幕",
    "花字",
    "原片音频",
    "原声克隆",
]

# High-risk Chinese homophone / sibilant / polyphone reminders (Pain Point 4)
POLYPHONE_HINTS = ["行", "重", "长", "着", "乐", "差", "调", "传", "露", "血", "给", "和"]


@dataclass
class ValidationIssue:
    level: str  # "ERROR" | "WARNING"
    code: str
    shot_id: int | None
    message: str


@dataclass
class ValidationReport:
    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "ERROR"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "WARNING"]

    @property
    def passed(self) -> bool:
        return len(self.errors) == 0

    def add_error(self, code: str, message: str, shot_id: int | None = None) -> None:
        self.issues.append(ValidationIssue("ERROR", code, shot_id, message))

    def add_warning(self, code: str, message: str, shot_id: int | None = None) -> None:
        self.issues.append(ValidationIssue("WARNING", code, shot_id, message))

    def format_text(self) -> str:
        lines = [
            f"校验结果: {'PASS' if self.passed else 'FAIL'} "
            f"(Errors: {len(self.errors)}, Warnings: {len(self.warnings)})"
        ]
        for item in self.issues:
            prefix = f"[Shot {item.shot_id}] " if item.shot_id is not None else "[Global] "
            lines.append(f"- [{item.level}][{item.code}] {prefix}{item.message}")
        return "\n".join(lines)


def _contains_any(text: str, terms: list[str]) -> list[str]:
    lower = text.lower()
    hits = []
    for t in terms:
        if t.lower() in lower:
            hits.append(t)
    return hits


def _strip_negation_context(text: str) -> str:
    """Remove explicit '六无禁忌/严禁.../无...' prohibition clauses before checking taboo leaks."""
    cleaned = re.sub(r"六无禁忌[:：][^\n]*", "", text)
    cleaned = re.sub(r"(严禁|禁止|不得|不要|无)[^，。；\n]{0,60}", "", cleaned)
    cleaned = re.sub(r"负向提示词[:：].*", "", cleaned, flags=re.IGNORECASE)
    return cleaned


def validate_project(
    project: StoryboardProject,
    config: dict[str, Any],
    check_files: bool = False,
    sanitize: bool = False,
) -> ValidationReport:
    """Run all 10+1 deterministic red-line checks across the storyboard."""
    report = ValidationReport()
    timing_cfg = config.get("timing", {})
    cps = float(timing_cfg.get("chars_per_second", 4.2))
    buf = float(timing_cfg.get("breathing_buffer_seconds", 0.8))
    min_sec = int(timing_cfg.get("min_shot_seconds", 4))
    max_sec = int(timing_cfg.get("max_shot_seconds", 15))
    beat_thresh = int(timing_cfg.get("beat_split_threshold_seconds", 8))
    ratio_min = float(timing_cfg.get("total_ratio_target_min", 1.1))
    ratio_max = float(timing_cfg.get("total_ratio_target_max", 1.2))
    ratio_soft_max = float(timing_cfg.get("total_ratio_soft_max", 1.30))
    final_cushion = float(timing_cfg.get("final_shot_tail_cushion_seconds", 2.0))
    asr_multiplier = float(timing_cfg.get("asr_duration_multiplier", 1.1))
    max_dead_air_ratio = float(timing_cfg.get("max_trailing_dead_air_ratio", 0.25))
    max_one_take = int(config.get("transitions", {}).get("max_consecutive_one_take", 2))

    if not project.shots:
        report.add_error("EMPTY_STORYBOARD", "分镜表为空，至少需要 1 个镜头。")
        return report

    # Shot IDs must be positive and unique (used for file names & job state keys).
    seen_ids: set[int] = set()
    for shot in project.shots:
        if shot.shot_id < 1:
            report.add_error("INVALID_SHOT_ID", f"分镜序号必须 ≥1，当前为 {shot.shot_id}。", shot.shot_id)
        if shot.shot_id in seen_ids:
            report.add_error(
                "DUPLICATE_SHOT_ID",
                f"分镜序号 {shot.shot_id} 重复，会导致片段/状态文件互相覆盖。",
                shot.shot_id,
            )
        seen_ids.add(shot.shot_id)

    # Table 2 & Table 3 completeness
    if not project.characters:
        report.add_error("NO_CHARACTERS", "表 2（人物映射与声学锚点表）为空。")
    for ch in project.characters:
        if not ch.fixed_vocal_tag.strip():
            report.add_error(
                "MISSING_VOCAL_TAG",
                f"角色 {ch.role_id} 缺少固定声学标签（防跨段变声）。",
            )
        if not ch.clothing_anchor.strip():
            report.add_error(
                "MISSING_CLOTHING_ANCHOR",
                f"角色 {ch.role_id} 缺少高区分度服装锚点。",
            )
        if check_files and ch.voice_audio_path:
            if not Path(ch.voice_audio_path).is_file():
                report.add_warning(
                    "VOICE_AUDIO_MISSING",
                    f"角色 {ch.role_id} 登记的参考音频不存在：{ch.voice_audio_path}（生视频时将不会上传该音频）。",
                )
            else:
                dur = probe_media_duration(ch.voice_audio_path)
                if dur is not None and not (5.0 <= dur <= 15.5):
                    report.add_warning(
                        "VOICE_AUDIO_DURATION",
                        f"角色 {ch.role_id} 参考音频时长为 {dur:.1f}s，建议控制在 5-15s。",
                    )
        if check_files and ch.character_card_path and not Path(ch.character_card_path).is_file():
            report.add_warning(
                "MISSING_CHARACTER_CARD",
                f"角色 {ch.role_id} 的人物卡文件不存在：{ch.character_card_path}",
            )

    if not project.scenes:
        report.add_error("NO_SCENES", "表 3（场景与绝对光影锚点表）为空。")
    for sc in project.scenes:
        if not sc.lighting_time_anchor.strip():
            report.add_error(
                "MISSING_LIGHTING_ANCHOR",
                f"场景 {sc.scene_id} 缺少绝对光照与时间锚点（防昼夜轮转）。",
            )
        if check_files and sc.empty_scene_image_path and not Path(sc.empty_scene_image_path).is_file():
            report.add_warning(
                "MISSING_SCENE_IMAGE",
                f"场景 {sc.scene_id} 的空镜图文件不存在：{sc.empty_scene_image_path}",
            )

    # Global total duration check (flexible tail buffer so ending dialogue is never cut)
    total_sec = sum(s.duration_sec for s in project.shots)
    t_orig = project.orig_duration_sec
    target_min = t_orig * ratio_min
    target_max = t_orig * ratio_max
    soft_max = max(t_orig * ratio_soft_max, target_max + final_cushion + 2.0)

    if total_sec < t_orig * 0.9:
        report.add_warning(
            "TOTAL_DURATION_SHORT",
            f"成片总时长 {total_sec}s 明显短于原片 {t_orig:.1f}s（建议参考区间 {target_min:.1f}-{target_max:.1f}s）。",
        )
    elif total_sec > soft_max:
        report.add_error(
            "TOTAL_DURATION_INFLATED",
            f"成片总时长 {total_sec}s 严重超标（原片 {t_orig:.1f}s，建议区间 {target_min:.1f}-{target_max:.1f}s，含收尾宽松上限 {soft_max:.1f}s），极易导致角色复读或发呆。",
        )
    elif total_sec > target_max:
        report.add_warning(
            "TOTAL_DURATION_CUSHION",
            f"成片总时长 {total_sec}s 略高于 1.2x 目标({target_max:.1f}s)，但在收尾宽松容差({soft_max:.1f}s)内，可保留末尾自然气口与收尾镜头。",
        )

    # Per-shot checks
    consecutive_one_take = 0
    for idx, shot in enumerate(project.shots):
        is_last = shot.is_final_shot or (idx == len(project.shots) - 1)
        _validate_single_shot(
            project=project,
            shot=shot,
            is_last=is_last,
            cps=cps,
            buf=buf,
            min_sec=min_sec,
            max_sec=max_sec,
            beat_thresh=beat_thresh,
            final_cushion=final_cushion,
            asr_multiplier=asr_multiplier,
            max_dead_air_ratio=max_dead_air_ratio,
            check_files=check_files,
            sanitize=sanitize,
            report=report,
        )
        _validate_transition(
            project=project,
            idx=idx,
            report=report,
            config=config,
            check_files=check_files,
        )

        # Hidden-cut recommendation: only when too many consecutive one_take handoffs stack up.
        if canonical_transition(shot.spatial_state.transition_strategy) == "one_take":
            consecutive_one_take += 1
        else:
            consecutive_one_take = 0
        if consecutive_one_take > max_one_take:
            report.add_warning(
                "HIDDEN_CUT_RECOMMENDED",
                f"同场景已连续超过 {max_one_take} 段一镜到底尾帧续接，建议在合适情绪点插入遮挡/甩镜切换（occlusion_wipe / whip_pan）或同场景换视角（angle_shift）切入全新高清首帧，避免画质衰减。",
                shot_id=shot.shot_id,
            )

    return report


def _validate_transition(
    *,
    project: StoryboardProject,
    idx: int,
    report: ValidationReport,
    config: dict[str, Any],
    check_files: bool,
) -> None:
    """Validate transition strategy semantics and boundary readiness."""
    shot = project.shots[idx]
    sid = shot.shot_id
    state = shot.spatial_state
    raw = (state.transition_strategy or "clean_keyframe").strip()
    canon = canonical_transition(raw)
    is_last = idx == len(project.shots) - 1
    next_shot = project.shots[idx + 1] if not is_last else None
    prev_shot = project.shots[idx - 1] if idx > 0 else None
    device = (state.transition_device or state.hidden_cut_device or "").strip()

    if raw.lower() == "raw_tail_frame" or canon == "raw_tail_frame":
        # Existing per-shot check already reports RAW_TAIL_FRAME_FORBIDDEN.
        return
    if canon not in VALID_TRANSITION_STRATEGIES:
        report.add_error(
            "UNKNOWN_TRANSITION_STRATEGY",
            f"未知衔接策略「{raw}」。允许值：{', '.join(CANONICAL_STRATEGIES)}（兼容旧别名 hidden_cut / washed_tail_frame）。",
            sid,
        )
        return

    if canon == "one_take":
        if prev_shot is None:
            report.add_error(
                "ONETAKE_ON_FIRST_SHOT",
                "第 1 镜不可能承接上一镜尾帧，不能使用 one_take / washed_tail_frame。",
                sid,
            )
        elif prev_shot.scene_id != shot.scene_id:
            report.add_error(
                "ONETAKE_SCENE_MISMATCH",
                f"一镜到底续接要求同一场景，但上一镜为 {prev_shot.scene_id}、本镜为 {shot.scene_id}；跨场景请改用 occlusion_wipe / whip_pan / clean_keyframe。",
                sid,
            )
        washed = (shot.washed_tail_image_path or "").strip()
        if washed and "raw_tail" in washed.lower():
            report.add_error(
                "RAW_TAIL_FRAME_FORBIDDEN",
                "one_take 续接首帧路径指向 raw_tails 原始尾帧，严禁直接使用；必须先经宿主 Agent 低幅度洗图重绘后保存到 keyframes/shots/。",
                sid,
            )
        elif not washed:
            report.add_warning(
                "ONETAKE_WASHED_TAIL_UNSET",
                "one_take 续接未登记 washed_tail_image_path（建议由 prepare 自动设为本镜首帧路径，并确保其来自上一镜尾帧低幅度洗图重绘）。",
                sid,
            )
        elif check_files and not Path(washed).exists():
            # one_take 首帧由上一镜成片尾帧洗图派生：上一镜成片尚未生成时属正常"待派生"状态，
            # 不能反过来阻断前序镜头的提交；只有上一镜成片已存在却仍缺首帧时才判为错误。
            prev_clip = _prev_clip_path_for(washed, prev_shot.shot_id)
            if prev_clip is not None and prev_clip.exists():
                report.add_error(
                    "MISSING_WASHED_TAIL_IMAGE",
                    f"one_take 续接首帧（洗图重绘尾帧）不存在：{washed}",
                    sid,
                )
            else:
                report.add_warning(
                    "ONETAKE_WASHED_TAIL_PENDING",
                    f"one_take 续接首帧待派生（上一镜 shot_{prev_shot.shot_id:02d} 成片生成后由尾帧洗图得到）：{washed}",
                    sid,
                )
        return

    # Outgoing handoff strategies on the last shot are meaningless.
    if is_last and canon in {
        "occlusion_wipe",
        "whip_pan",
        "match_cut",
        "angle_shift",
        "dissolve",
        "fade_black",
        "fade_white",
    }:
        report.add_warning(
            "TRANSITION_ON_LAST_SHOT",
            f"末镜设置了出镜衔接策略 {canon}，没有下一镜可承接，合片时将被忽略。",
            sid,
        )
        return

    if canon == "occlusion_wipe":
        if not device:
            report.add_error(
                "MISSING_TRANSITION_DEVICE",
                "occlusion_wipe / hidden_cut 必须填写 transition_device（兼容 hidden_cut_device）：写明遮挡物是什么、从哪侧入、从哪侧出，例如「角色B转身，衣角自左向右快速扫过镜头并完全遮满画面」。",
                sid,
            )
        elif not any(
            k in device
            for k in ("遮", "挡", "盖", "扫过", "掠过", "划过", "糊", "全黑", "满屏", "前景", "衣料", "门", "墙", "柱", "车")
        ):
            report.add_warning(
                "OCCLUSION_DEVICE_UNCLEAR",
                "遮挡转场装置未描述具体遮挡效果，建议写清「物体+方向+完全遮满画面」。",
                sid,
            )
    elif canon == "whip_pan":
        if not device:
            report.add_error(
                "MISSING_TRANSITION_DEVICE",
                "whip_pan 必须填写 transition_device：写明甩镜方向（左/右/上/下）与运动模糊效果。",
                sid,
            )
        elif not any(k in device for k in ("左", "右", "上", "下", "横", "竖")) or not any(
            k in device for k in ("甩", "模糊", "摇")
        ):
            report.add_warning(
                "WHIP_PAN_DEVICE_UNCLEAR",
                "甩镜装置建议写清方向与可见效果，如「镜头突然快速向右横摇，画面拉出强烈横向运动模糊」。",
                sid,
            )
    elif canon == "match_cut":
        if not device:
            report.add_error(
                "MISSING_TRANSITION_DEVICE",
                "match_cut 必须填写 transition_device：写明两镜共享的形状/动作/位置（如「圆形表盘，位于画面正中，占画面宽度一半」）。",
                sid,
            )
    elif canon == "angle_shift":
        if not device:
            report.add_warning(
                "ANGLE_SHIFT_DEVICE_MISSING",
                "angle_shift 建议填写 transition_device，写明同场景内的机位/视角变化（如「从正打中景切到过肩反打，机位抬高15°」）。",
                sid,
            )
        if next_shot is not None and next_shot.scene_id != shot.scene_id:
            report.add_error(
                "ANGLE_SHIFT_SCENE_MISMATCH",
                f"angle_shift 要求下一镜保持同一场景，但本镜为 {shot.scene_id}、下一镜为 {next_shot.scene_id}；跨场景请改用 clean_keyframe。",
                sid,
            )
    elif canon in {"dissolve", "fade_black", "fade_white"}:
        if next_shot is not None:
            for d in next_shot.dialogues:
                tr = (d.time_range or "").strip().lower().lstrip()
                if tr.startswith("0-") or tr.startswith("0s") or tr.startswith("00"):
                    report.add_warning(
                        "DIALOGUE_ON_SOFT_TRANSITION",
                        f"本镜后使用 {canon}（叠化/淡入淡出），但下一镜台词时间段从 {d.time_range} 起；建议下一镜开头预留 0.3–0.4s 静默气口或改用硬切，避免吞字/重叠。",
                        sid,
                    )
                    break


def _validate_single_shot(
    *,
    project: StoryboardProject,
    shot: ShotSpec,
    is_last: bool,
    cps: float,
    buf: float,
    min_sec: int,
    max_sec: int,
    beat_thresh: int,
    final_cushion: float,
    check_files: bool,
    report: ValidationReport,
    sanitize: bool = False,
    asr_multiplier: float = 1.1,
    max_dead_air_ratio: float = 0.25,
) -> None:
    sid = shot.shot_id

    # 1. Per-shot duration formula & >8s beats (Pain Point 2)
    formula_sec = shot.compute_formula_duration(cps, buf, min_sec)
    allowed_over = 2 + (int(final_cushion) if is_last else 0)
    if shot.duration_sec > max_sec:
        report.add_error(
            "SHOT_DURATION_EXCEEDS_MAX",
            f"单段设定时长 {shot.duration_sec}s 超过上限 {max_sec}s。",
            sid,
        )
    if shot.total_dialogue_chars > 0:
        if shot.duration_sec > formula_sec + allowed_over:
            report.add_error(
                "SHOT_DURATION_OVER_ALLOCATED",
                f"本段台词 {shot.total_dialogue_chars} 字，公式时长 {formula_sec}s，但设定为 {shot.duration_sec}s（超出允许余量 +{allowed_over}s），极易触发复读或发呆。",
                sid,
            )
        elif shot.duration_sec < formula_sec - 1:
            report.add_warning(
                "SHOT_DURATION_TIGHT",
                f"本段台词 {shot.total_dialogue_chars} 字，公式时长 {formula_sec}s，设定 {shot.duration_sec}s 可能偏紧导致末尾吞字。",
                sid,
            )
    if shot.duration_sec > beat_thresh and not shot.time_beats:
        report.add_error(
            "MISSING_TIME_BEATS",
            f"本段时长 {shot.duration_sec}s > {beat_thresh}s，必须提供分时段节拍（如 0-3s / 3-6s / 6-{shot.duration_sec}s）。",
            sid,
        )

    # 1b. ASR trailing dead-air guard: prevents AI from padding/improvisation after speech ends.
    if shot.asr_speech_span_sec > 0:
        dead_air_sec = shot.duration_sec - shot.asr_speech_span_sec * asr_multiplier
        dead_air_ratio = dead_air_sec / max(shot.duration_sec, 1)
        if dead_air_ratio > max_dead_air_ratio:
            suggested = max(min_sec, min(max_sec, math.ceil(shot.asr_speech_span_sec * asr_multiplier)))
            report.add_warning(
                "TRAILING_DEAD_AIR_RISK",
                f"实测发声跨度 {shot.asr_speech_span_sec:.2f}s，按 {asr_multiplier:g}x 仅需约 {shot.asr_speech_span_sec * asr_multiplier:.1f}s；"
                f"当前设定 {shot.duration_sec}s 预估尾端空白 {dead_air_sec:.2f}s，占比 {dead_air_ratio:.0%}（超过 {max_dead_air_ratio:.0%}），"
                f"台词结束后 AI 易加戏发呆，建议收紧至约 {suggested}s 或补写明确收尾动作节拍。",
                sid,
            )

    # 2. Scene & lighting anchor (Pain Point 3)
    scene = project.get_scene(shot.scene_id)
    if not scene:
        report.add_error("UNKNOWN_SCENE", f"引用的场景 {shot.scene_id} 未在表 3 中定义。", sid)
    elif shot.compiled_first_frame_prompt:
        anchor = scene.lighting_time_anchor
        anchor_moderated, _ = apply_opt_in_moderation(anchor, sanitize)
        if (
            anchor not in shot.compiled_first_frame_prompt
            and anchor_moderated not in shot.compiled_first_frame_prompt
        ):
            report.add_error(
                "LIGHTING_ANCHOR_DRIFT",
                "首帧图提示词未逐字包含表 3 的绝对光照与时间锚点。",
                sid,
            )

    # 3. Headcount, framing & spatial placement (Pain Point 8)
    headcount = len(shot.characters)
    if headcount >= 3:
        cu_hits = _contains_any(shot.shot_size, CLOSEUP_TERMS)
        if cu_hits:
            report.add_error(
                "CLOSEUP_WITH_3PLUS_CHARS",
                f"本段共 {headcount} 人同框，严禁使用特写/大特写（当前景别：{shot.shot_size}），请改为中景或全景。",
                sid,
            )

    for cp in shot.characters:
        if not project.get_character(cp.role_id):
            report.add_error("UNKNOWN_ROLE", f"角色 {cp.role_id} 未在表 2 中定义。", sid)
        if not (cp.depth_layer.strip() and cp.horizontal_pos.strip() and cp.clothing_color.strip()):
            report.add_error(
                "INCOMPLETE_PLACEMENT",
                f"角色 {cp.role_id} 缺少前景/中景/背景、左中右坐标或服装颜色。",
                sid,
            )
        # Positive gaze target (Pain Point 10)
        if not shot.allow_look_at_camera and not cp.gaze_target.strip():
            report.add_error(
                "MISSING_GAZE_TARGET",
                f"角色 {cp.role_id} 缺少正向视线落点（如“看向右侧对手”），禁止留空或仅写否定句。",
                sid,
            )

    # 4. Multi-speaker dialogue attribution & mutual exclusion (Pain Point 7 & 4)
    speakers = {d.speaker_id for d in shot.dialogues}
    for d in shot.dialogues:
        if not project.get_character(d.speaker_id):
            report.add_error("UNKNOWN_SPEAKER", f"台词说话人 {d.speaker_id} 未在表 2 中定义。", sid)
        if not d.evidence.strip():
            report.add_error("MISSING_SPEAKER_EVIDENCE", "表 4 台词缺少视觉/听觉判定依据。", sid)
        if headcount > 1 and not d.listeners_state.strip():
            report.add_error(
                "MISSING_LISTENERS_STATE",
                f"多人镜头中台词「{d.original_text[:10]}...」未标明同框其余角色的闭嘴/倾听状态。",
                sid,
            )
        if d.pronunciation_fallback in ("", "无"):
            hint_hits = [ch for ch in POLYPHONE_HINTS if ch in d.original_text]
            if hint_hits:
                report.add_warning(
                    "POLYPHONE_CHECK",
                    f"台词含常见多音/易混字 {''.join(sorted(set(hint_hits)))}，请确认是否需要发音兜底改写。",
                    sid,
                )

    if len(speakers) >= 2:
        report.add_warning(
            "MULTI_SPEAKER_SHOT",
            f"本段包含 {len(speakers)} 位说话人（{', '.join(sorted(speakers))}），建议优先按“换人即切镜”拆分；若必须同框，请确保时间轴写死张嘴/闭嘴互斥状态。",
            sid,
        )
        if shot.compiled_video_prompt:
            mouth_terms = ("闭嘴", "闭口", "不出声", "保持沉默", "静默", "不语", "噤声", "不作声", "没有出声", "不开口")
            if not any(term in shot.compiled_video_prompt for term in mouth_terms):
                report.add_error(
                    "MISSING_MUTUAL_EXCLUSION_MOUTH",
                    "多人轮流发言镜头的视频提示词未明确写出非说话人“闭嘴”互斥状态。",
                    sid,
                )

    # 5. Prompt lexical checks (Vague plurals, Camera-look blacklist, Taboos)
    for label, prompt_text in [
        ("首帧提示词", shot.compiled_first_frame_prompt),
        ("视频提示词", shot.compiled_video_prompt),
    ]:
        if not prompt_text:
            continue
        vague_target = (
            re.sub(r"「[^」]*」", "", prompt_text)
            if label == "视频提示词"
            else prompt_text
        )
        vague = _contains_any(vague_target, VAGUE_PLURALS)
        if vague:
            report.add_error(
                "VAGUE_PLURAL",
                f"{label}包含模糊复数词 {vague}，易导致场景少人或路人乱入。",
                sid,
            )
        if not shot.allow_look_at_camera:
            stripped = _strip_negation_context(prompt_text)
            look_hits = _contains_any(stripped, CAMERA_LOOK_BLACKLIST)
            if look_hits:
                report.add_error(
                    "CAMERA_LOOK_TRIGGER",
                    f"{label}包含诱发人物看镜头的词汇 {look_hits}。",
                    sid,
                )
        stripped_taboo = _strip_negation_context(prompt_text)
        taboo_hits = _contains_any(stripped_taboo, TABOO_LEAK_TERMS)
        if taboo_hits:
            report.add_error(
                "SIX_NO_TABOO_LEAK",
                f"{label}疑似触发六无禁忌（正向提及 {taboo_hits}）。",
                sid,
            )

    # 6. Raw tail frame prohibition (Pain Point 9.5)
    if canonical_transition(shot.spatial_state.transition_strategy) == "raw_tail_frame":
        report.add_error(
            "RAW_TAIL_FRAME_FORBIDDEN",
            "严禁直接将上一段原始尾帧作为下一段首帧（3段后严重包浆），请改用 clean_keyframe、washed_tail_frame 或 hidden_cut。",
            sid,
        )

    # 7. File existence checks when preparing video generation
    if check_files:
        if not shot.first_frame_image_path or not Path(shot.first_frame_image_path).exists():
            # one_take 续接镜的首帧即上一镜尾帧洗图派生：上一镜成片尚未生成时属正常"待派生"状态
            prev_pending = False
            if canonical_transition(shot.spatial_state.transition_strategy) == "one_take":
                idx = next((i for i, s in enumerate(project.shots) if s.shot_id == sid), 0)
                if idx > 0:
                    prev_sid = project.shots[idx - 1].shot_id
                    washed = (shot.washed_tail_image_path or "").strip()
                    if washed:
                        prev_clip = _prev_clip_path_for(washed, prev_sid)
                        prev_pending = prev_clip is None or not prev_clip.exists()
            if prev_pending:
                report.add_warning(
                    "FIRST_FRAME_PENDING_ONETAKE",
                    f"本镜首帧待上一镜成片后洗图派生：{shot.first_frame_image_path or '(未设置)'}。",
                    sid,
                )
            else:
                report.add_error(
                    "MISSING_FIRST_FRAME_IMAGE",
                    f"缺少本段审核通过的静态首帧图：{shot.first_frame_image_path or '(未设置)'}。",
                    sid,
                )
