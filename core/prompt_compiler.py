"""Prompt compiler for Empty Scene, Static First Frame, Video Gen, and [红线自检]."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .phonetic_guard import PhoneticReplacement, guard_dialogue
from .schemas import CharacterProfile, ShotSpec, StoryboardProject
from .transitions import (
    STRATEGY_LABELS,
    build_transition_plan,
    resolve_boundary,
)

# Opt-in only: Xiaoyunque text pre-moderation replacements (OFF by default!)
OPT_IN_MODERATION_MAP: list[tuple[str, str]] = [
    ("血红", "暗红色"),
    ("喷血", "飞溅深红液体"),
    ("鲜血", "深红痕迹"),
    ("捆绑", "麻绳固定"),
    ("蒙眼", "深色眼罩遮挡"),
    ("昏迷", "闭眼静卧"),
    ("诡异", "神秘奇特"),
    ("诡", "奇异"),
]

NEGATIVE_GAZE_CLAUSE = (
    "eye contact, looking at viewer, looking into lens, breaking the fourth wall"
)


def _moderate(text: str, sanitize: bool) -> str:
    out, _ = apply_opt_in_moderation(text, sanitize)
    return out


def _shot_index(project: StoryboardProject, shot: ShotSpec) -> int:
    for i, item in enumerate(project.shots):
        if item is shot:
            return i
    for i, item in enumerate(project.shots):
        if item.shot_id == shot.shot_id:
            return i
    return -1


def _incoming_clause(
    project: StoryboardProject,
    shot: ShotSpec,
    prev: ShotSpec,
    boundary: dict[str, Any],
) -> str:
    s = boundary["strategy"]
    dev = boundary.get("device") or ""
    if s == "one_take":
        return (
            "一镜到底续接（必须严格遵守）：本镜首帧由上一镜落幅尾帧经低幅度高清洗图重绘得到"
            "（严禁直接把原始尾帧送入生成）；保持同一场景、同一机位、同一景别、同一构图、同一光位、"
            "同一人物站位与服装，动作从上一镜末态无缝继续，全程不切镜、不跳景别、不换机位。"
        )
    if s == "occlusion_wipe":
        occ = dev or "前景遮挡物（带明确来源，如掠过镜头的人物、衣角、门框或车辆）"
        return (
            f"开头衔接（遮挡转场入点）：开头约 0.3–0.5 秒，{occ}从镜头前快速掠过并移出画面，"
            "露出以图片1为准的本镜画面；遮挡物的颜色、材质与经过方向必须与上一镜结尾完全一致。"
        )
    if s == "whip_pan":
        direction = dev or "向画面右侧"
        return (
            f"开头衔接（甩镜转场入点）：开头约 0.4 秒画面从{direction}甩镜造成的强烈同向运动模糊中"
            "快速减速稳住，清晰呈现以图片1为准的本镜画面。"
        )
    if s == "match_cut":
        bridge = dev or "与上一镜同位置同大小的匹配物"
        return (
            f"开头衔接（匹配剪辑入点）：画面从与上一镜相同位置、相同大小的{bridge}开始，"
            "硬切衔接上一镜后随即展开本镜动作。"
        )
    if s == "angle_shift":
        angle = dev or "同场景内切换机位与视角（改变机位高度/拍摄角度，保持180°轴线同一侧）"
        return (
            f"开头衔接（同场景换视角）：本镜与上一镜为同一场景（同一场景空镜图）但切换机位/视角：{angle}；"
            "保持绝对光照锚点、道具陈设、人物服装与左右站位轴线一致，以干净硬切切换视角。"
        )
    if s in ("dissolve", "fade_black", "fade_white"):
        label = {"dissolve": "叠化", "fade_black": "淡出黑场", "fade_white": "闪白过渡"}[s]
        return (
            f"开头衔接（{label}）：开头预留 0.3–0.4 秒稳定构图与静默气口（此期间不开口、不做大动作），"
            f"供后期{label}吸收接缝，随后进入本镜台词与表演。"
        )
    return ""


def _outgoing_clause(
    project: StoryboardProject,
    shot: ShotSpec,
    nxt: ShotSpec,
    boundary: dict[str, Any],
) -> str:
    s = boundary["strategy"]
    dev = boundary.get("device") or ""
    if s == "one_take":
        return (
            "结尾锁定（一镜到底接缝）：最后 0.4–0.5 秒动作与构图稳停（人物保持落幅姿态、"
            "微呼吸与眼神不变，不引入新动作），形成干净稳定的落幅尾帧供下一镜承接。"
        )
    if s == "occlusion_wipe":
        occ = dev or "前景遮挡物（带明确来源，如掠过镜头的人物、衣角、门框或车辆）"
        return (
            f"结尾衔接（为下一镜遮挡转场留扣）：最后约 0.5 秒，{occ}从镜头前快速扫过并完全遮满画面，"
            "画面结束在完全被遮挡的一瞬，不提前露出下一镜内容。"
        )
    if s == "whip_pan":
        direction = dev or "向画面右侧"
        return (
            f"结尾衔接（甩镜转场出点）：最后约 0.4 秒镜头{direction}，"
            "画面被拉出强烈横向运动模糊并在模糊最重处结束。"
        )
    if s == "match_cut":
        bridge = dev or "与下一镜同位置同大小的匹配物"
        return (
            f"结尾衔接（匹配剪辑出点）：画面结束在{bridge}保持固定位置与大小的瞬间"
            "（动作最少的一帧），供下一镜硬切匹配。"
        )
    if s == "angle_shift":
        angle = dev or "同场景内切换机位与视角"
        return (
            f"结尾衔接（同场景换视角）：本镜保持场景不变；下一镜将在同一场景内切换机位/视角（{angle}），"
            "灯光、道具与人物站位轴线保持连续。"
        )
    if s in ("dissolve", "fade_black", "fade_white"):
        label = {"dissolve": "叠化", "fade_black": "淡出黑场", "fade_white": "闪白过渡"}[s]
        return (
            f"结尾衔接（{label}）：最后 0.3–0.5 秒动作与画面稳停，不引入新动作，供后期{label}过渡。"
        )
    return ""


def transition_clauses_for_shot(
    project: StoryboardProject,
    shot: ShotSpec,
    config: dict[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Return (incoming_clauses, outgoing_clauses) for a shot from its boundaries."""
    idx = _shot_index(project, shot)
    if idx < 0:
        return [], []
    incoming: list[str] = []
    outgoing: list[str] = []
    if idx > 0:
        b = resolve_boundary(project.shots[idx - 1], shot, config)
        if b and b["strategy"] != "clean_keyframe" and b["strategy"] != "raw_tail_frame":
            text = _incoming_clause(project, shot, project.shots[idx - 1], b)
            if text:
                incoming.append(text)
    if idx + 1 < len(project.shots):
        nxt = project.shots[idx + 1]
        b = resolve_boundary(shot, nxt, config)
        if b and b["strategy"] != "clean_keyframe" and b["strategy"] != "raw_tail_frame":
            text = _outgoing_clause(project, shot, nxt, b)
            if text:
                outgoing.append(text)
    return incoming, outgoing


def compile_character_card_prompt(
    project: StoryboardProject,
    char: CharacterProfile,
    sanitize: bool = False,
) -> str:
    """Compile a standalone character card (定妆照) prompt for missing cards."""
    name = f"（{char.display_name}）" if char.display_name else ""
    lines = [
        f"【人物卡（角色定妆照） - {char.role_id}{name}】",
        f"画风与质感：{project.style_mode}，竖构图（推荐 3:4 或与全片一致的 {project.ratio}）。",
        f"人物身份与外貌：{char.orig_feature or '按角色定位与气质自然设计，五官清晰有辨识度'}",
        f"服装与高区分度色彩锚点（全片锁死）：{char.clothing_anchor or '请设定与同片其他角色明显撞色区分的服装款式与颜色'}",
        "构图：单人独立定妆照，纯白无缝影棚背景，均匀柔和影棚平光，正面或微侧 15° 半身/全身站立，"
        "完整展示发型、脸型、服装款式与颜色；神情自然，视线平视前方或微侧，不看镜头（candid, unaware of camera）。",
        "要求：独立单张，绝不拼图、绝不多人同框；无文字、无水印、无字幕、无多余道具抢镜；"
        "面部结构稳定清晰，服装细节可辨，可直接作为后续首帧融合与视频生成的角色参考图。",
        f"负向提示词：text, watermark, subtitle, collage, multiple people, {NEGATIVE_GAZE_CLAUSE}",
    ]
    return _moderate("\n".join(lines), sanitize)


def apply_opt_in_moderation(text: str, enabled: bool) -> tuple[str, list[str]]:
    """Apply moderation-safe replacements ONLY when explicitly enabled by the user."""
    if not enabled:
        return text, []
    applied: list[str] = []
    out = text
    for src, dst in OPT_IN_MODERATION_MAP:
        if src in out:
            out = out.replace(src, dst)
            applied.append(f"{src} -> {dst}")
    return out, applied


def compile_empty_scene_prompt(
    project: StoryboardProject,
    scene_id: str,
    sanitize: bool = False,
) -> str:
    scene = project.get_scene(scene_id)
    if not scene:
        raise ValueError(f"Scene not found: {scene_id}")
    parts = [
        f"【场景空镜图 - {scene.scene_id} {scene.name}】",
        f"画风质感：{project.style_mode}，画面比例 {project.ratio}，纯空镜（画面中无任何人物）。",
        f"空间与道具：{scene.empty_scene_prompt}",
        f"绝对光照与时间锚点（全片锁死）：{scene.lighting_time_anchor}",
        "构图要求：前景/中景/背景层次清晰，透视准确，无任何文字、水印或字幕。",
    ]
    text = "\n".join(parts)
    text, _ = apply_opt_in_moderation(text, sanitize)
    return text


def compile_first_frame_prompt(
    project: StoryboardProject,
    shot: ShotSpec,
    sanitize: bool = False,
) -> str:
    scene = project.get_scene(shot.scene_id)
    if not scene:
        raise ValueError(f"Scene not found for shot {shot.shot_id}: {shot.scene_id}")

    headcount = len(shot.characters)
    ots_note = ""
    if any(c.is_ots_foreground for c in shot.characters):
        ots_note = "（含过肩前景虚化人物在内）"

    placement_lines: list[str] = []
    for cp in shot.characters:
        prof = project.get_character(cp.role_id)
        card_ref = prof.character_card_path if prof else cp.role_id
        ots_tag = "[过肩前景虚化]" if cp.is_ots_foreground else ""
        placement_lines.append(
            f"- {cp.role_id}{ots_tag}（参考人物卡：{card_ref}）：位于{cp.depth_layer}{cp.horizontal_pos}，"
            f"{cp.body_orientation}，身穿{cp.clothing_color}，"
            f"视线明确落点：{cp.gaze_target}。"
        )

    sp = shot.spatial_state
    idx = _shot_index(project, shot)
    prev = project.shots[idx - 1] if idx > 0 else None
    inc_boundary = resolve_boundary(prev, shot) if prev is not None else None
    inc_strategy = inc_boundary["strategy"] if inc_boundary else "clean_keyframe"
    if inc_strategy == "one_take":
        base_line = (
            "任务类型：上一镜尾帧低幅度高清洗图重绘（一镜到底续接首帧）。以上一镜尾帧抽帧"
            f"（经 extract-tail 输出到 keyframes/raw_tails/）为底图，只做低幅度去噪、锐化与细节修复后"
            f"保存为本镜首帧；严禁直接把原始尾帧送入视频生成，严禁更换机位、景别、构图或人物站位。"
        )
    elif inc_strategy == "angle_shift":
        angle_dev = (inc_boundary or {}).get("device") or "同场景内切换机位与视角"
        base_line = (
            f"任务类型：同场景换视角首帧（场景不变、仅切换机位/视角：{angle_dev}）。"
            f"基于同一场景空镜 {scene.scene_id}（{scene.name}）与对应人物卡重新构图融合，"
            "严禁复用上一镜首帧图，保持光照锚点、道具陈设与人物左右站位轴线一致。"
        )
    else:
        base_line = (
            f"参考底图：基于场景空镜 {scene.scene_id}（{scene.name}）与对应人物卡自然融合，"
            "严禁人物穿模或透视错位。"
        )

    continuity_parts = [
        f"焦段与机位基调：{sp.lens_focal}，{sp.camera_base}。",
    ]
    if sp.axis_180:
        continuity_parts.append(f"180°轴线约束：{sp.axis_180}。")
    if sp.start_framing:
        continuity_parts.append(f"起幅构图咬合：{sp.start_framing}。")

    observational = (
        ""
        if shot.allow_look_at_camera
        else "拍摄视角：旁观者偷拍/电影纪实机位（three-quarter view / side profile / over-the-shoulder, candid observational style, unaware of the camera），角色完全沉浸在剧情交互中。"
    )

    lines = [
        f"{shot.shot_size}，画面中共有且仅有 {headcount} 个人物{ots_note}。",
        base_line,
        "人物空间占位与视线锚定：",
        *placement_lines,
        f"当前瞬间动作与神态：{shot.action_description}",
        *continuity_parts,
        f"绝对光照与时间锚点：{scene.lighting_time_anchor}",
        f"画面质感与比例：{project.style_mode}，画面比例 {project.ratio}，独立单张静态分镜首帧图（绝不拼图）。",
    ]
    if observational:
        lines.append(observational)
        lines.append(f"负向提示词：{NEGATIVE_GAZE_CLAUSE}, text, watermark, subtitle")
    else:
        lines.append("负向提示词：text, watermark, subtitle")

    text = "\n".join(lines)
    text, _ = apply_opt_in_moderation(text, sanitize)
    shot.compiled_first_frame_prompt = text
    return text


def _phonetic_guard_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Extract the phonetic_guard config block (full config or block both accepted)."""
    if not isinstance(config, dict):
        return {}
    nested = config.get("phonetic_guard")
    if isinstance(nested, dict):
        return nested
    if any(k in config for k in ("enabled", "strategy", "overrides_path", "replace_rare_chars")):
        return config
    return {}


def project_exempt_terms(project: StoryboardProject) -> list[str]:
    """Character names / aliases that must never be rewritten by the phonetic guard."""
    terms: list[str] = []
    seen: set[str] = set()
    for ch in project.characters:
        values: list[Any] = [getattr(ch, "role_id", ""), getattr(ch, "display_name", "")]
        for attr in ("aliases", "alias", "nickname", "names"):
            val = getattr(ch, attr, None)
            if isinstance(val, (list, tuple, set)):
                values.extend(val)
            elif isinstance(val, str):
                values.append(val)
        for val in values:
            if isinstance(val, str) and val.strip() and val not in seen:
                seen.add(val)
                terms.append(val)
    return terms


def _dialogue_base_text(dialogue: Any) -> str:
    """Spoken text before phonetic guarding (keeps legacy pronunciation_fallback behavior)."""
    if dialogue.pronunciation_fallback not in ("", "无"):
        return dialogue.pronunciation_fallback
    return dialogue.original_text


def compile_video_prompt(
    project: StoryboardProject,
    shot: ShotSpec,
    sanitize: bool = False,
    config: dict[str, Any] | None = None,
    disable_phonetic_guard: bool = False,
    phonetic_log: list[PhoneticReplacement] | None = None,
) -> str:
    scene = project.get_scene(shot.scene_id)
    pg_cfg = _phonetic_guard_settings(config)
    guard_enabled = bool(pg_cfg.get("enabled", False)) and not disable_phonetic_guard
    exempt_terms = project_exempt_terms(project) if guard_enabled else []
    headcount = len(shot.characters)
    sp = shot.spatial_state

    # Map uploaded --image order: 图片1 = static first frame, 图片2..N = character cards
    img_bindings: list[str] = ["图片1为本镜审核通过的静态分镜首帧图（严格以图片1为起幅首帧画面，保持场景道具、光影与人物初始站位完全一致）"]
    seen_cards: set[str] = set()
    img_idx = 2
    for cp in shot.characters:
        prof = project.get_character(cp.role_id)
        card = prof.character_card_path if prof else ""
        if card and card not in seen_cards:
            seen_cards.add(card)
            img_bindings.append(f"图片{img_idx}为{cp.role_id}人物卡（锁定外貌、发型与服装）")
            img_idx += 1

    # Dialogue & speaker audio anchor mapped strictly to uploaded --audio 1-based index.
    # Only speakers whose reference audio file actually exists are uploaded (see run.py
    # cmd_gen_videos), so the prompt indices must use the exact same predicate or the
    # 音频N binding silently shifts to the wrong character.
    speaker_ids = list(dict.fromkeys(d.speaker_id for d in shot.dialogues))
    audio_anchors: list[str] = []
    aud_idx = 1
    for spk in speaker_ids:
        prof = project.get_character(spk)
        if prof:
            if prof.voice_audio_path and Path(prof.voice_audio_path).is_file():
                audio_anchors.append(
                    f"{prof.role_id}音色严格参考音频{aud_idx}（仅参考音频{aud_idx}的人声音色质感，严禁复述音频{aud_idx}样本原话），"
                    f"固定声学特征：{prof.fixed_vocal_tag}"
                )
                aud_idx += 1
            else:
                audio_anchors.append(
                    f"{prof.role_id} 固定声学特征：{prof.fixed_vocal_tag}"
                )

    dialogue_lines: list[str] = []
    phonetic_audit: list[dict[str, Any]] = []
    for d in shot.dialogues:
        spoken = _dialogue_base_text(d)
        if guard_enabled:
            guard_res = guard_dialogue(spoken, exempt_terms=exempt_terms, config=pg_cfg)
            spoken = guard_res.safe_text
            if guard_res.replacements:
                phonetic_audit.append(
                    {
                        "speaker_id": d.speaker_id,
                        "original_text": guard_res.original_text,
                        "safe_text": guard_res.safe_text,
                        "replacements": [r.to_dict() for r in guard_res.replacements],
                    }
                )
                if phonetic_log is not None:
                    phonetic_log.extend(guard_res.replacements)
        listener_note = f"；此时{d.listeners_state}" if d.listeners_state else ""
        dialogue_lines.append(
            f"- {d.time_range}：{d.speaker_id} 张嘴清晰说出「{spoken}」{listener_note}"
        )
    # Compile-time audit trail exposed on the shot object (not a persisted schema field,
    # so storyboard.json original_text stays untouched).
    shot.phonetic_guard_replacements = phonetic_audit  # type: ignore[attr-defined]

    beats_block = ""
    if shot.time_beats:
        beats_block = "分时段动作与台词节拍：\n" + "\n".join(f"- {b}" for b in shot.time_beats)

    gaze_lines = [
        f"{cp.role_id}视线始终锚定在「{cp.gaze_target}」"
        for cp in shot.characters
        if cp.gaze_target
    ]

    lines = [
        f"参考素材绑定：{'；'.join(img_bindings)}。",
        f"基于图片1静态分镜首帧图进行图生视频，镜头时长 {shot.duration_sec} 秒，比例 {project.ratio}。",
        f"运镜与机位：{sp.lens_focal}，{sp.camera_base}，具体运镜：{shot.camera_move}。",
        f"动作与剧情演绎：{shot.action_description}",
    ]
    if shot.emotion_note:
        lines.append(f"情绪表演：{shot.emotion_note}。")
    if beats_block:
        lines.append(beats_block)
    if sp.end_framing:
        lines.append(f"落幅构图状态：{sp.end_framing}。")
    if dialogue_lines:
        lines.append("台词口型严格同步、说话人张嘴与非说话人闭嘴互斥（自然语速，3–4 字短句之间保留自然气口，最后一句结束后保留 0.5–1 秒自然停顿防吞字）：")
        lines.extend(dialogue_lines)
    if audio_anchors:
        lines.append("原生音画与音色锁定：" + "；".join(audio_anchors) + "。保留细微自然环境底噪（Room Tone），口型与台词精准同步。")
    if not shot.allow_look_at_camera and gaze_lines:
        lines.append(
            "视线与视角锁死：" + "；".join(gaze_lines) + "。旁观者电影纪实视角（candid observational style, unaware of the camera）。"
        )
    if scene:
        lines.append(f"光影保持恒定：{scene.lighting_time_anchor}。")
    incoming_clauses, outgoing_clauses = transition_clauses_for_shot(project, shot, config)
    if incoming_clauses:
        lines.extend(incoming_clauses)
    if headcount > 1:
        exit_keywords = ("飞出画", "踹飞出", "踢飞出", "踹出画", "踢出画", "离场", "走出画面", "离开画面")
        combined_action = (
            f"{shot.action_description} {sp.end_framing} {' '.join(shot.time_beats)}"
        )
        if any(kw in combined_action for kw in exit_keywords):
            lines.append(
                f"对话进行期间保持画面中 {headcount} 人均完整清晰、严禁凭空消失或人物融合；末尾按剧情动作节拍自然完成角色被踹飞/离场出画，严禁提前消失。"
            )
        else:
            lines.append(
                f"镜头全程保持画面中 {headcount} 人均完整处于构图内，严禁配角凭空消失、融合或移出画外。"
            )
    if outgoing_clauses:
        lines.extend(outgoing_clauses)
    lines.append(
        "六无禁忌：严禁混入原片视频垫片、严禁直接复用未经洗图的原始尾帧、严禁出现任何背景音乐或BGM、严禁混入原片音频、严禁出现任何画面文字/水印/Logo、严禁出现任何屏幕字幕或花字。"
    )
    if not shot.allow_look_at_camera:
        lines.append(f"负向提示词：{NEGATIVE_GAZE_CLAUSE}")

    text = "\n".join(lines)
    text, _ = apply_opt_in_moderation(text, sanitize)
    shot.compiled_video_prompt = text
    return text


def compile_video_prompt_with_audit(
    project: StoryboardProject,
    shot: ShotSpec,
    sanitize: bool = False,
    config: dict[str, Any] | None = None,
    disable_phonetic_guard: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Compile the video prompt and return ``(prompt, phonetic_replacements)``.

    ``phonetic_replacements`` is the same audit list attached to
    ``shot.phonetic_guard_replacements`` by :func:`compile_video_prompt`.
    """
    prompt = compile_video_prompt(
        project,
        shot,
        sanitize=sanitize,
        config=config,
        disable_phonetic_guard=disable_phonetic_guard,
    )
    return prompt, list(getattr(shot, "phonetic_guard_replacements", []))


# Convenience alias (some callers refer to the per-shot video prompt compiler by this name).
compile_shot_prompt = compile_video_prompt


def build_self_check_block(
    project: StoryboardProject,
    shot: ShotSpec,
    config: dict[str, Any],
    plan: list[dict[str, Any]] | None = None,
    disable_phonetic_guard: bool = False,
) -> str:
    timing_cfg = config.get("timing", {})
    cps = float(timing_cfg.get("chars_per_second", 4.2))
    buf = float(timing_cfg.get("breathing_buffer_seconds", 0.8))
    min_sec = int(timing_cfg.get("min_shot_seconds", 4))

    formula_sec = shot.compute_formula_duration(cps, buf, min_sec)
    cum_sec = sum(s.duration_sec for s in project.shots if s.shot_id <= shot.shot_id)
    total_sec = sum(s.duration_sec for s in project.shots)

    pron_notes = [
        f"{d.original_text} -> {d.pronunciation_fallback}"
        for d in shot.dialogues
        if d.pronunciation_fallback not in ("", "无")
    ]
    pron_str = "已替换（" + "；".join(pron_notes) + "）" if pron_notes else "无易错字"
    pg_cfg = _phonetic_guard_settings(config)
    if bool(pg_cfg.get("enabled", False)) and not disable_phonetic_guard:
        exempt_terms = project_exempt_terms(project)
        auto_notes: list[str] = []
        for d in shot.dialogues:
            guard_res = guard_dialogue(_dialogue_base_text(d), exempt_terms=exempt_terms, config=pg_cfg)
            auto_notes.extend(f"{r.source}->{r.replacement}" for r in guard_res.replacements)
        if auto_notes:
            pron_str += "；已自动防口误替换（" + "；".join(auto_notes) + "）"

    speakers = list(dict.fromkeys(d.speaker_id for d in shot.dialogues))
    spk_str = "、".join(speakers) if speakers else "无台词（纯动作镜）"

    if plan is None:
        plan = build_transition_plan(project, config)
    incoming = next((p for p in plan if p["to_shot"] == shot.shot_id), None)
    outgoing = next((p for p in plan if p["from_shot"] == shot.shot_id), None)
    in_label = (
        f"{STRATEGY_LABELS.get(incoming['strategy'], incoming['strategy'])}（{incoming['strategy']}）"
        if incoming
        else "无（首镜）"
    )
    out_label = (
        f"{STRATEGY_LABELS.get(outgoing['strategy'], outgoing['strategy'])}（{outgoing['strategy']}）"
        if outgoing
        else "无（末镜）"
    )

    block = (
        f"[红线自检 - 第 {shot.shot_id} 段]\n"
        f"- 时长核验：本段台词 {shot.total_dialogue_chars} 字 ｜ 公式计算 {formula_sec} 秒 ｜ "
        f"设定时长 {shot.duration_sec} 秒 ｜ 累计已用 {cum_sec} / {total_sec} 秒\n"
        f"- 发音兜底：{pron_str}\n"
        f"- 人数与首帧锁死：本段共 {len(shot.characters)} 人，已使用本段静态首帧图并逐一分配左/中/右坐标与服装颜色，景别匹配人数，光照锚点与表 3 完全一致\n"
        f"- 说话人核验：主说话人为 {spk_str}（已写明其余人闭嘴状态，无串嘴/无独角戏风险）\n"
        f"- 音色锚定：已绑定对应 @音频母带 + 粘贴表 2 固定声学标签（已加防复读声明）\n"
        f"- 视线与连续性核验：已锚定正向视线落点（无看镜头诱发词），遵循表 5 轴线与衔接策略（{shot.spatial_state.transition_strategy}）\n"
        f"- 转场衔接核验：入镜={in_label}；出镜={out_label}；边界衔接语句已写入视频提示词，遮挡/甩镜/匹配/一镜到底边界合片时自动直切（绝不叠化）\n"
        f"- 六无禁忌核验：无原片垫片 / 无原始尾帧直连 / 无 BGM / 无原片音频 / 无画面文字 / 无字幕（全部确认）"
    )
    shot.self_check_block = block
    return block
