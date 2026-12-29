"""Keyframe manager: Host-Agent-First image handoff, asset prep handoff, Gate-2 HTML gallery & washed-tail extraction."""

from __future__ import annotations

import html
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .env_utils import RUN_PY_CMD, find_ffmpeg
from .voice_manager import AUDIO_EXTS, _default_sample_text, _default_voice_prompt
from .prompt_compiler import (
    build_self_check_block,
    compile_character_card_prompt,
    compile_empty_scene_prompt,
    compile_first_frame_prompt,
    compile_video_prompt,
)
from .schemas import StoryboardProject
from .transitions import (
    STRATEGY_LABELS,
    build_transition_plan,
    canonical_transition,
    device_of,
    format_transition_plan,
)


def _safe_filename(value: str) -> str:
    cleaned = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in value.strip())
    return cleaned or "item"


def ensure_asset_paths(project: StoryboardProject, project_dir: str | Path) -> None:
    """Fill deterministic default asset paths for every character / scene / shot."""
    pdir = Path(project_dir)
    for sc in project.scenes:
        if not sc.empty_scene_image_path:
            sc.empty_scene_image_path = str(
                pdir / "keyframes" / "scenes" / f"{_safe_filename(sc.scene_id)}.png"
            )
    for ch in project.characters:
        if not ch.character_card_path:
            ch.character_card_path = str(
                pdir / "input" / "characters" / f"{_safe_filename(ch.role_id)}.png"
            )
    for shot in project.shots:
        if not shot.first_frame_image_path:
            shot.first_frame_image_path = str(
                pdir / "keyframes" / "shots" / f"shot_{shot.shot_id:02d}.png"
            )
        if canonical_transition(shot.spatial_state.transition_strategy) == "one_take":
            if not shot.washed_tail_image_path:
                shot.washed_tail_image_path = shot.first_frame_image_path


def _file_ready(path_str: str) -> bool:
    return bool(path_str) and Path(path_str).is_file()


def collect_asset_status(
    project: StoryboardProject,
    project_dir: str | Path,
) -> dict[str, Any]:
    """Inspect every pre-generation asset on disk and report what is missing."""
    pdir = Path(project_dir)
    ensure_asset_paths(project, pdir)

    characters: list[dict[str, Any]] = []
    missing_cards: list[dict[str, Any]] = []
    missing_voices: list[dict[str, Any]] = []
    speaking_roles = {d.speaker_id for s in project.shots for d in s.dialogues if d.speaker_id}
    for ch in project.characters:
        card_ready = _file_ready(ch.character_card_path)
        voice_ready = _file_ready(ch.voice_audio_path)
        characters.append(
            {
                "role_id": ch.role_id,
                "display_name": ch.display_name,
                "card_path": ch.character_card_path,
                "card_ready": card_ready,
                "voice_path": ch.voice_audio_path,
                "voice_ready": voice_ready,
                "is_speaker": ch.role_id in speaking_roles,
            }
        )
        if not card_ready:
            missing_cards.append(
                {"role_id": ch.role_id, "target_path": ch.character_card_path}
            )
        if ch.role_id in speaking_roles and not voice_ready:
            missing_voices.append(
                {
                    "role_id": ch.role_id,
                    "target_path": str(pdir / "input" / "voices" / f"{_safe_filename(ch.role_id)}.mp3"),
                }
            )

    scenes: list[dict[str, Any]] = []
    missing_scenes: list[dict[str, Any]] = []
    for sc in project.scenes:
        ready = _file_ready(sc.empty_scene_image_path)
        scenes.append(
            {
                "scene_id": sc.scene_id,
                "name": sc.name,
                "image_path": sc.empty_scene_image_path,
                "ready": ready,
            }
        )
        if not ready:
            missing_scenes.append(
                {"scene_id": sc.scene_id, "target_path": sc.empty_scene_image_path}
            )

    shots: list[dict[str, Any]] = []
    missing_frames: list[dict[str, Any]] = []
    for idx, shot in enumerate(project.shots):
        ready = _file_ready(shot.first_frame_image_path)
        canon = canonical_transition(shot.spatial_state.transition_strategy)
        prev_shot = project.shots[idx - 1] if idx > 0 else None
        shots.append(
            {
                "shot_id": shot.shot_id,
                "first_frame_path": shot.first_frame_image_path,
                "ready": ready,
                "strategy": canon,
                "washed_tail_path": shot.washed_tail_image_path,
                "needs_prev_tail": canon == "one_take" and prev_shot is not None,
                "prev_shot_id": prev_shot.shot_id if prev_shot else None,
            }
        )
        if not ready:
            missing_frames.append(
                {
                    "shot_id": shot.shot_id,
                    "target_path": shot.first_frame_image_path,
                    "strategy": canon,
                    "prev_shot_id": prev_shot.shot_id if prev_shot else None,
                }
            )

    total = len(characters) + len(scenes) + len(shots)
    missing_total = len(missing_cards) + len(missing_scenes) + len(missing_frames)
    return {
        "characters": characters,
        "scenes": scenes,
        "shots": shots,
        "missing": {
            "character_cards": missing_cards,
            "scene_images": missing_scenes,
            "first_frames": missing_frames,
            "voices": missing_voices,
        },
        "counts": {
            "total_generation_assets": total,
            "ready": total - missing_total,
            "missing": missing_total,
            "missing_voices": len(missing_voices),
        },
        "all_ready": missing_total == 0,
        "voices_optional": True,
        "prompts_dir": str(pdir / "keyframes" / "prompts"),
        "voice_prompts_md": str(pdir / "input" / "voices" / "voice_prompts.md"),
    }


def export_host_agent_image_tasks(
    project: StoryboardProject,
    project_dir: str | Path,
    config: dict[str, Any],
    sanitize: bool = False,
    disable_phonetic_guard: bool = False,
) -> Path:
    """
    Export exact image generation instructions for the host Agent (e.g. Gemini native image tool).
    Never silently calls Xiaoyunque/Jimeng image API; if host Agent has no image capability,
    the workflow explicitly asks the user whether to fall back.
    """
    pdir = Path(project_dir)
    ensure_asset_paths(project, pdir)
    kf_dir = pdir / "keyframes"
    prompts_dir = kf_dir / "prompts"
    scenes_dir = kf_dir / "scenes"
    shots_dir = kf_dir / "shots"
    raw_tails_dir = kf_dir / "raw_tails"
    for d in (prompts_dir, scenes_dir, shots_dir, raw_tails_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 0. Character cards (补齐缺失人物卡 or 重绘更稳定的定妆照)
    for ch in project.characters:
        prompt_text = compile_character_card_prompt(project, ch, sanitize=sanitize)
        exists = _file_ready(ch.character_card_path)
        state = "已存在（可跳过；如需重绘请保持同一风格打光与服装锚点）" if exists else "缺失，必须生成"
        md = (
            f"# 宿主 Agent 生图任务：人物卡 {ch.role_id}"
            + (f"（{ch.display_name}）" if ch.display_name else "")
            + "\n\n"
            f"- **当前状态**：{state}\n"
            f"- **优先执行者**：宿主 Agent 自带生图能力（例如 Gemini 原生生图）；若宿主无生图能力，交给《handoff/素材准备任务单.md》转给小云雀/即梦。\n"
            f"- **保存目标路径**：`{ch.character_card_path}`\n"
            f"- **服装/色彩锚点**：{ch.clothing_anchor or '（未填写，请先在表 2 补全高区分度服装颜色）'}\n"
            f"- **要求**：独立单张，绝不拼图；纯白影棚背景；与本片风格模式一致（{project.style_mode}）。\n\n"
            f"## 提示词\n\n```\n{prompt_text}\n```\n"
        )
        (prompts_dir / f"char_{_safe_filename(ch.role_id)}.md").write_text(md, encoding="utf-8")

    # 1. Empty scene prompts
    for sc in project.scenes:
        target_img = sc.empty_scene_image_path
        prompt_text = compile_empty_scene_prompt(project, sc.scene_id, sanitize=sanitize)
        exists = _file_ready(target_img)
        md = (
            f"# 宿主 Agent 生图任务：空景图 {sc.scene_id}（{sc.name}）\n\n"
            f"- **当前状态**：{'已存在（可跳过）' if exists else '缺失，必须生成'}\n"
            f"- **优先执行者**：宿主 Agent 自带生图能力（例如 Gemini 原生生图）；若宿主无生图能力，请先询问用户是否改用小云雀/即梦。\n"
            f"- **保存目标路径**：`{target_img}`\n"
            f"- **要求**：独立单张生成，绝不拼图；画面中不得出现任何人物。\n\n"
            f"## 提示词\n\n```\n{prompt_text}\n```\n"
        )
        (prompts_dir / f"scene_{_safe_filename(sc.scene_id)}.md").write_text(md, encoding="utf-8")

    # 2. Per-shot static first-frame & video prompts + [红线自检]
    transition_plan = build_transition_plan(project, config)
    for idx, shot in enumerate(project.shots):
        target_shot_img = shot.first_frame_image_path
        prev_shot = project.shots[idx - 1] if idx > 0 else None
        next_shot = project.shots[idx + 1] if idx + 1 < len(project.shots) else None
        ff_prompt = compile_first_frame_prompt(project, shot, sanitize=sanitize)
        vid_prompt = compile_video_prompt(
            project,
            shot,
            sanitize=sanitize,
            config=config,
            disable_phonetic_guard=disable_phonetic_guard,
        )
        check_block = build_self_check_block(
            project,
            shot,
            config,
            plan=transition_plan,
            disable_phonetic_guard=disable_phonetic_guard,
        )
        exists = _file_ready(target_shot_img)
        is_one_take = canonical_transition(shot.spatial_state.transition_strategy) == "one_take" and prev_shot is not None
        is_angle_in = (
            prev_shot is not None
            and canonical_transition(prev_shot.spatial_state.transition_strategy) == "angle_shift"
        )

        scene = project.get_scene(shot.scene_id)
        ref_imgs: list[str] = []
        if is_one_take and prev_shot is not None:
            raw_tail = kf_dir / "raw_tails" / f"shot_{prev_shot.shot_id:02d}_raw_tail.png"
            ref_imgs.append(f"上一镜尾帧抽帧底图（必须先 extract-tail 后再低幅度洗图）：`{raw_tail}`")
        elif scene and scene.empty_scene_image_path:
            ref_imgs.append(f"场景空镜图: `{scene.empty_scene_image_path}`")
        for cp in shot.characters:
            prof = project.get_character(cp.role_id)
            if prof and prof.character_card_path:
                ref_imgs.append(f"{cp.role_id} 人物卡: `{prof.character_card_path}`")

        if is_one_take and prev_shot is not None:
            task_title = f"宿主 Agent 生图任务：镜头 {shot.shot_id:02d} 首帧（一镜到底尾帧洗图续接）"
            task_note = (
                f"- **任务类型**：上一镜（镜头 {prev_shot.shot_id:02d}）尾帧低幅度高清洗图重绘（非重新拼图生成）。\n"
                f"- **前置命令**：先运行 `python {RUN_PY_CMD} extract-tail <project> --shot {prev_shot.shot_id:02d}`，"
                f"输出位于 `keyframes/raw_tails/shot_{prev_shot.shot_id:02d}_raw_tail.png`（原始尾帧仅可用于洗图，严禁直接送入小云雀生视频）。\n"
            )
        elif is_angle_in and prev_shot is not None:
            task_title = f"宿主 Agent 生图任务：镜头 {shot.shot_id:02d} 静态分镜首帧图（同场景换视角）"
            task_note = (
                f"- **任务类型**：同场景换视角首帧（沿用同一场景空镜图 `{scene.empty_scene_image_path if scene else ''}`，"
                f"不换场景、只换机位/视角：{device_of(prev_shot) or '同场景内切换机位'}；严禁复用上一镜首帧图）。\n"
            )
        else:
            task_title = f"宿主 Agent 生图任务：镜头 {shot.shot_id:02d} 静态分镜首帧图"
            task_note = ""

        plan = transition_plan
        incoming = next((p for p in plan if p["to_shot"] == shot.shot_id), None)
        outgoing = next((p for p in plan if p["from_shot"] == shot.shot_id), None)
        trans_notes = []
        if incoming:
            trans_notes.append(
                f"入镜衔接：{STRATEGY_LABELS.get(incoming['strategy'], incoming['strategy'])}（{incoming['strategy']}）"
                + (f"｜装置：{incoming['device']}" if incoming.get("device") else "")
            )
        if outgoing:
            trans_notes.append(
                f"出镜衔接：{STRATEGY_LABELS.get(outgoing['strategy'], outgoing['strategy'])}（{outgoing['strategy']}）"
                + (f"｜装置：{outgoing['device']}" if outgoing.get("device") else "")
            )
        trans_md = "\n".join(f"  - {t}" for t in trans_notes) or "  - 无（首/末镜或全部干净直切）"

        md = (
            f"# {task_title}\n\n"
            f"- **当前状态**：{'已存在（可跳过；如审片不通过请按修改意见重生成）' if exists else '缺失，必须生成'}\n"
            + task_note
            + "- **优先执行者**：宿主 Agent 自带生图/融图能力（如 Gemini）；若不可用，先询问用户是否改用小云雀/即梦。\n"
            + "- **允许输入素材**：\n"
            + "\n".join(f"  - {r}" for r in ref_imgs)
            + f"\n- **保存目标路径**：`{target_shot_img}`\n"
            + "- **衔接设计**：\n"
            + trans_md
            + "\n- **严禁事项**：严禁拼图、严禁喂入参考视频画面或上一段原始尾帧（one_take 洗图除外，且洗图后的首帧才可送入生视频）。\n\n"
            + f"## 静态分镜首帧图提示词\n\n```\n{ff_prompt}\n```\n\n"
            + f"## 对应视频生成提示词（审核通过后送入小云雀）\n\n```\n{vid_prompt}\n```\n\n"
            + f"## 红线自检\n\n```\n{check_block}\n```\n"
        )
        (prompts_dir / f"shot_{shot.shot_id:02d}.md").write_text(md, encoding="utf-8")

    return prompts_dir


def write_asset_handoff(
    project: StoryboardProject,
    project_dir: str | Path,
    config: dict[str, Any],
    status: dict[str, Any] | None = None,
    sanitize: bool = False,
) -> Path:
    """
    Write a self-contained handoff Markdown for external AI agents (Xiaoyunque / Jimeng / etc.)
    when the host Agent cannot generate missing images itself. Includes: status table, per-item
    prompts with exact filenames, what materials the user must upload, and next steps.
    """
    pdir = Path(project_dir)
    ensure_asset_paths(project, pdir)
    out_dir = pdir / "handoff"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "素材准备任务单.md"
    status = status or collect_asset_status(project, pdir)
    prompts_dir = pdir / "keyframes" / "prompts"

    missing = status["missing"]
    missing_cards = {m["role_id"]: m for m in missing["character_cards"]}
    missing_scenes = {m["scene_id"]: m for m in missing["scene_images"]}
    missing_frames = {m["shot_id"]: m for m in missing["first_frames"]}
    missing_voices = {m["role_id"]: m for m in missing["voices"]}
    has_missing = bool(missing_cards or missing_scenes or missing_frames)

    lines: list[str] = [
        f"# 素材准备任务单 — {project.project_name}",
        "",
        f"- 风格模式：{project.style_mode}",
        f"- 画面比例：{project.ratio}",
        f"- 生成任务统计：共 {status['counts']['total_generation_assets']} 项（人物卡/场景空镜图/首帧图），"
        f"已就绪 {status['counts']['ready']} 项，缺失 {status['counts']['missing']} 项；"
        f"可选参考音频缺失 {status['counts']['missing_voices']} 个角色。",
        "",
        "## 一、执行规则（宿主 Agent 优先，零积分优先）",
        "",
        f"1. **若当前宿主 Agent 具备生图/融图能力**（如 Gemini 原生生图）：直接按 `keyframes/prompts/` 下对应任务文件逐张生成缺失项并保存到指定路径，无需询问用户；单次参考图不超过 3 张（≥3 人同框请分步融图），并发 ≤3 路；全部生成后重跑 `python {RUN_PY_CMD} prepare <project>` 与 `validate --check-files`。",
        "2. **若宿主 Agent 没有生图能力 / 生图配额耗尽（429）/ 调用失败**：把本文件交给用户，由用户转给 **小云雀 Agent / 即梦** 等外部 AI 完成；按下面「A. 逐项生成任务单」逐项复制提示词、上传「B. 需提供素材」列出的文件、把结果按「保存文件名」保存到对应目录即可，全程不消耗小云雀视频积分。",
        "3. 所有图片必须**独立单张生成，严禁拼图/多宫格**；严禁把参考视频画面或上一段原始尾帧直接用于生成（一镜到底尾帧洗图除外，且必须先洗图再送入生视频）。",
        "",
        "## 二、资产状态总览",
        "",
        "| 类型 | 编号 | 目标路径 | 状态 | 备注 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for ch in status["characters"]:
        lines.append(
            f"| 人物卡 | {ch['role_id']}{(' / '+ch['display_name']) if ch['display_name'] else ''} | `{ch['card_path']}` | {'✅ 已就绪' if ch['card_ready'] else '❌ 待生成'} | 纯白影棚定妆照，高区分度服装锚点 |"
        )
    for sc in status["scenes"]:
        lines.append(
            f"| 场景空镜图 | {sc['scene_id']} {sc['name']} | `{sc['image_path']}` | {'✅ 已就绪' if sc['ready'] else '❌ 待生成'} | 纯空镜，画面中无人物 |"
        )
    for sh in status["shots"]:
        note = STRATEGY_LABELS.get(sh["strategy"], sh["strategy"])
        if sh["needs_prev_tail"]:
            note += f"；承自镜头 {sh['prev_shot_id']}（需先 extract-tail 并洗图）"
        lines.append(
            f"| 静态首帧图 | 镜头 {sh['shot_id']:02d} | `{sh['first_frame_path']}` | {'✅ 已就绪' if sh['ready'] else '❌ 待生成'} | {note} |"
        )
    for r in status["characters"]:
        if r["is_speaker"]:
            lines.append(
                f"| 参考音频（可选） | {r['role_id']} | `{r['voice_path'] or '（未绑定）'}` | {'✅ 已就绪' if r['voice_ready'] else '⏳ 可选未准备'} | 5–7s 干净人声母带；见 voice_prompts.md |"
            )

    lines.extend(["", "## 三、A. 逐项生成任务单（可复制给 小云雀 / 即梦 Agent）", ""])
    if not has_missing:
        lines.append("✅ 所有生成类素材均已就绪，无需再生成图片。请直接进入 `validate --check-files` 与首镜试生成。")
    else:
        lines.append("> 将本节整段复制给外部 AI Agent，同时上传「四、B」中列出的对应参考素材；每项单独生成一张、按「保存文件名」命名并保存。")
        lines.append("")
        task_no = 0
        # Character cards
        for ch in project.characters:
            if ch.role_id not in missing_cards:
                continue
            task_no += 1
            prompt = compile_character_card_prompt(project, ch, sanitize=sanitize)
            lines.extend(
                [
                    f"### 任务 {task_no}｜人物卡：{ch.role_id}" + (f"（{ch.display_name}）" if ch.display_name else ""),
                    f"- **保存到**：`{missing_cards[ch.role_id]['target_path']}`（保存文件名：`{Path(missing_cards[ch.role_id]['target_path']).name}`）",
                    f"- **需提供的素材**：无（纯文生图；如已有同角色参考图请上传，风格参考：{project.style_mode}）",
                    "- **生成要求**：独立单张、纯白影棚底、单人定妆照、高区分度服装颜色、不拼图、无文字无水印。",
                    "- **提示词（直接复制）**：",
                    "```text",
                    prompt,
                    "```",
                    "",
                ]
            )
        # Scene images
        for sc in project.scenes:
            if sc.scene_id not in missing_scenes:
                continue
            task_no += 1
            prompt = compile_empty_scene_prompt(project, sc.scene_id, sanitize=sanitize)
            lines.extend(
                [
                    f"### 任务 {task_no}｜场景空镜图：{sc.scene_id}（{sc.name}）",
                    f"- **保存到**：`{missing_scenes[sc.scene_id]['target_path']}`（保存文件名：`{Path(missing_scenes[sc.scene_id]['target_path']).name}`）",
                    f"- **需提供的素材**：无（纯文生图；画面比例 {project.ratio}；风格：{project.style_mode}）",
                    "- **生成要求**：独立单张、纯空镜（画面中不得有人）、锁死光照锚点、不拼图、无文字无水印。",
                    "- **提示词（直接复制）**：",
                    "```text",
                    prompt,
                    "```",
                    "",
                ]
            )
        # First frames
        for idx, shot in enumerate(project.shots):
            if shot.shot_id not in missing_frames:
                continue
            task_no += 1
            prompt = compile_first_frame_prompt(project, shot, sanitize=sanitize)
            refs: list[str] = []
            scene = project.get_scene(shot.scene_id)
            if scene and scene.empty_scene_image_path:
                refs.append(f"场景空镜图 `{Path(scene.empty_scene_image_path).name}`（路径 `{scene.empty_scene_image_path}`）")
            for cp in shot.characters:
                prof = project.get_character(cp.role_id)
                if prof and prof.character_card_path:
                    refs.append(f"{cp.role_id} 人物卡 `{Path(prof.character_card_path).name}`（路径 `{prof.character_card_path}`）")
            prev_shot = project.shots[idx - 1] if idx > 0 else None
            is_one_take = canonical_transition(shot.spatial_state.transition_strategy) == "one_take" and prev_shot is not None
            if is_one_take:
                refs.insert(
                    0,
                    f"上一镜（镜头 {prev_shot.shot_id:02d}）原始尾帧抽帧 `shot_{prev_shot.shot_id:02d}_raw_tail.png`"
                    f"（先运行 `python {RUN_PY_CMD} extract-tail {project.project_name} --shot {prev_shot.shot_id:02d}` 取得；只用于低幅度洗图重绘，不可直接送入生视频）",
                )
            lines.extend(
                [
                    f"### 任务 {task_no}｜静态分镜首帧图：镜头 {shot.shot_id:02d}{'（一镜到底尾帧洗图续接）' if is_one_take else ''}",
                    f"- **保存到**：`{missing_frames[shot.shot_id]['target_path']}`（保存文件名：`{Path(missing_frames[shot.shot_id]['target_path']).name}`）",
                    "- **需上传的素材**：",
                    *[f"  - {r}" for r in refs],
                    f"- **生成要求**：独立单张、画面中恰好 {len(shot.characters)} 人、无人看镜头、不拼图、无文字无水印；"
                    + ("**一镜到底洗图**：保持上一镜尾帧的机位/景别/构图/人物站位与光影，只做低幅度去噪、锐化与细节修复，不换机位不换景别。" if is_one_take else "按提示词逐项融合，严禁人物穿模或透视错位。"),
                    "- **提示词（直接复制）**：",
                    "```text",
                    prompt,
                    "```",
                    "",
                ]
            )

    lines.extend(["", "## 四、B. 你需要先提供给 AI 的素材清单（用户操作指引）", ""])
    lines.append(
        "请把以下文件与对应任务提示词一起交给 AI（小云雀 Agent / 即梦等）；如果某类按钮/入口不同，按同一逻辑上传即可："
    )
    lines.append("")
    lines.append("### 1. 人物卡（生成首帧/人物卡时使用）")
    if status["characters"]:
        for ch in status["characters"]:
            p = Path(ch["card_path"])
            lines.append(
                f"- **{ch['role_id']}**：{'✅ 已有 `'+str(p)+'`' if ch['card_ready'] else '❌ 缺失（先生成的目标：`'+str(p)+'`）'}"
            )
    else:
        lines.append("- 当前分镜尚未登记角色，请先在 `analysis/storyboard.json` 表 2 补齐角色与人物卡路径。")
    lines.extend(["", "### 2. 场景空镜图（生成首帧时作为场景底图）"])
    if status["scenes"]:
        for sc in status["scenes"]:
            lines.append(
                f"- **{sc['scene_id']} {sc['name']}**：{'✅ 已有 `'+str(sc['image_path'])+'`' if sc['ready'] else '❌ 缺失（目标：`'+str(sc['image_path'])+'`）'}"
            )
    else:
        lines.append("- 当前分镜尚未登记场景，请先在表 3 补齐场景与空镜图路径。")
    lines.extend(
        [
            "",
            "### 3. 一镜到底尾帧（仅当某镜衔接策略为 `one_take` / `washed_tail_frame`）",
            f"- 先运行 `python {RUN_PY_CMD} extract-tail <project> --shot <上一镜序号>`，抽取上一镜尾帧到 `keyframes/raw_tails/`；",
            "- 把该原始尾帧 + 角色人物卡一起上传给 AI，并复制对应「尾帧洗图续接」任务的提示词，要求只做低幅度高清洗图重绘。",
            "",
            "### 4. 参考音频母带（可选，若需要全片角色音色锁定）",
            f"- 打开 `{status['voice_prompts_md']}`，其中已有每个角色的 5–7 秒声音生成提示词与试音文本；",
            f"- 在小云雀网页端/Agent 上传对应人物卡并逐角色生成声音，按角色代号命名为 `.mp3/.wav` 后放入 `workspace/<project>/input/voices/`，运行 `python {RUN_PY_CMD} bind-voices <project>`；",
            "- 若本条片子不准备参考音频，可直接跳过（仅靠固定声学标签约束）。",
            "",
            "## 五、C. 回填与下一步",
            "",
            "1. 把 AI 生成的结果按上表「保存到」路径保存（文件名保持一致）；",
            f"2. 重跑：`python {RUN_PY_CMD} prepare <project>`",
            f"3. 校验素材与红线：`python {RUN_PY_CMD} validate <project> --check-files`",
            f"4. 审核首帧画廊：`python {RUN_PY_CMD} review-frames <project>`",
            f"5. 通过后先生成首镜（会暂停等待自检与用户审核）：`python {RUN_PY_CMD} gen-videos <project> --shot 1 --dry-run` → 去掉 `--dry-run` 正式提交。",
            "",
        ]
    )
    out_path.write_text("\n".join(lines), encoding="utf-8")
    write_missing_assets_pack(project, pdir, config, status=status, sanitize=sanitize)
    return out_path


_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")


def _copy_ref_into_pack(src_path: str | Path, refs_dir: Path) -> str | None:
    """Copy an existing reference file into handoff/待补素材包/参考素材/ and return its basename."""
    if not src_path:
        return None
    src = Path(src_path)
    if not src.is_file():
        return None
    refs_dir.mkdir(parents=True, exist_ok=True)
    dst = refs_dir / src.name
    try:
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            shutil.copy2(src, dst)
    except OSError:
        return None
    return dst.name


def write_missing_assets_pack(
    project: StoryboardProject,
    project_dir: str | Path,
    config: dict[str, Any],
    status: dict[str, Any] | None = None,
    sanitize: bool = False,
) -> dict[str, Any]:
    """
    Build a clean, self-contained missing-assets package folder:
      workspace/<project>/handoff/待补素材包/
        ├── 待补素材提示词.md      # 纯净两段式提示词（1: 平台 Agent 一键全自动总提示词；2: 逐个单独素材提示词）
        ├── 参考素材/              # 自动复制本批次生成所需的全部现有参考图/尾帧
        └── 生成结果回填/          # 用户把外部 Agent 生成的结果直接丢进来，供主 Agent 自动回收归位
    """
    pdir = Path(project_dir)
    ensure_asset_paths(project, pdir)
    status = status or collect_asset_status(project, pdir)

    pack_dir = pdir / "handoff" / "待补素材包"
    refs_dir = pack_dir / "参考素材"
    return_dir = pack_dir / "生成结果回填"
    pack_dir.mkdir(parents=True, exist_ok=True)
    refs_dir.mkdir(parents=True, exist_ok=True)
    return_dir.mkdir(parents=True, exist_ok=True)

    missing = status["missing"]
    missing_cards = {m["role_id"]: m for m in missing["character_cards"]}
    missing_voices = {m["role_id"]: m for m in missing["voices"]}
    missing_scenes = {m["scene_id"]: m for m in missing["scene_images"]}
    missing_frames = {m["shot_id"]: m for m in missing["first_frames"]}

    copied_refs: dict[str, str] = {}  # filename -> role/desc
    tasks: list[dict[str, Any]] = []

    # 1. Missing character cards
    for ch in project.characters:
        if ch.role_id not in missing_cards:
            continue
        target = Path(missing_cards[ch.role_id]["target_path"])
        prompt = compile_character_card_prompt(project, ch, sanitize=sanitize)
        tasks.append(
            {
                "category": "人物卡",
                "title": f"{ch.role_id}" + (f"（{ch.display_name}）" if ch.display_name else ""),
                "output_name": target.name,
                "target_path": str(target),
                "refs": [],
                "ratio": "3:4",
                "prompt": prompt,
            }
        )

    # 2. Missing character voice anchors (speakers without bound audio)
    for ch in project.characters:
        if ch.role_id not in missing_voices:
            continue
        ref_names: list[str] = []
        copied = _copy_ref_into_pack(ch.character_card_path, refs_dir)
        if copied:
            ref_names.append(copied)
            copied_refs[copied] = f"{ch.role_id} 人物卡"
        voice_prompt = ch.voice_gen_prompt.strip() or _default_voice_prompt(ch)
        sample_text = ch.voice_sample_text.strip() or _default_sample_text(project, ch.role_id)
        full_voice_prompt = (
            f"【声线设定】{voice_prompt}\n"
            f"【试音台词（5–7秒干净干声，无BGM、无混响）】{sample_text}"
        )
        tasks.append(
            {
                "category": "角色锚定音效",
                "title": f"{ch.role_id}" + (f"（{ch.display_name}）" if ch.display_name else ""),
                "output_name": f"{_safe_filename(ch.role_id)}.mp3",
                "target_path": str(pdir / "input" / "voices" / f"{_safe_filename(ch.role_id)}.mp3"),
                "refs": ref_names,
                "ratio": "5-7秒音频",
                "prompt": full_voice_prompt,
            }
        )

    # 3. Missing empty scene images
    for sc in project.scenes:
        if sc.scene_id not in missing_scenes:
            continue
        target = Path(missing_scenes[sc.scene_id]["target_path"])
        prompt = compile_empty_scene_prompt(project, sc.scene_id, sanitize=sanitize)
        tasks.append(
            {
                "category": "场景空镜图",
                "title": f"{sc.scene_id}（{sc.name}）",
                "output_name": target.name,
                "target_path": str(target),
                "refs": [],
                "ratio": project.ratio,
                "prompt": prompt,
            }
        )

    # 4. Missing static first frames / one_take washed tail frames
    for idx, shot in enumerate(project.shots):
        if shot.shot_id not in missing_frames:
            continue
        target = Path(missing_frames[shot.shot_id]["target_path"])
        prompt = compile_first_frame_prompt(project, shot, sanitize=sanitize)
        ref_names = []
        prev_shot = project.shots[idx - 1] if idx > 0 else None
        is_one_take = (
            canonical_transition(shot.spatial_state.transition_strategy) == "one_take"
            and prev_shot is not None
        )
        if is_one_take and prev_shot is not None:
            raw_tail = pdir / "keyframes" / "raw_tails" / f"shot_{prev_shot.shot_id:02d}_raw_tail.png"
            copied_tail = _copy_ref_into_pack(raw_tail, refs_dir)
            if copied_tail:
                ref_names.append(copied_tail)
                copied_refs[copied_tail] = f"镜头 {prev_shot.shot_id:02d} 原始尾帧（仅用于低幅度洗图）"
            else:
                ref_names.append(f"shot_{prev_shot.shot_id:02d}_raw_tail.png（需先抽尾帧）")
        scene = project.get_scene(shot.scene_id)
        if scene and scene.empty_scene_image_path:
            copied_sc = _copy_ref_into_pack(scene.empty_scene_image_path, refs_dir)
            if copied_sc:
                ref_names.append(copied_sc)
                copied_refs[copied_sc] = f"{scene.scene_id} 场景空镜图"
            else:
                ref_names.append(f"{Path(scene.empty_scene_image_path).name}（待先生成场景空镜）")
        for cp in shot.characters:
            prof = project.get_character(cp.role_id)
            if prof and prof.character_card_path:
                copied_ch = _copy_ref_into_pack(prof.character_card_path, refs_dir)
                if copied_ch:
                    ref_names.append(copied_ch)
                    copied_refs[copied_ch] = f"{cp.role_id} 人物卡"
                else:
                    ref_names.append(f"{Path(prof.character_card_path).name}（待先生成人物卡）")
        tasks.append(
            {
                "category": "静态首帧图",
                "title": f"镜头 {shot.shot_id:02d}" + ("（尾帧洗图续接）" if is_one_take else ""),
                "output_name": target.name,
                "target_path": str(target),
                "refs": ref_names,
                "ratio": project.ratio,
                "prompt": prompt,
            }
        )

    prompt_md = pack_dir / "待补素材提示词.md"
    if not tasks:
        prompt_md.write_text(
            f"# 待补素材提示词 — {project.project_name}\n\n所有人物卡、角色锚定音效、场景空镜图与静态首帧图均已就绪，无需外部补图。\n",
            encoding="utf-8",
        )
    else:
        # Part 1: Clean, copy-ready master prompt for Xiaoyunque / Jimeng Agent
        agent_lines = [
            f"请帮我全自动批量生成短片《{project.project_name}》缺失的 {len(tasks)} 项素材。",
            f"全局画风：{project.style_mode}；视频主画幅：{project.ratio}。",
            "硬性要求：",
            "1. 每一张图片必须独立单张生成，严禁拼图或多宫格；严禁出现任何文字、字母、水印或字幕。",
            "2. 人物卡采用纯白影棚底、自然肤质、高区分度服装；场景空镜图画面中严禁出现人物；首帧图严格锁死人数、左右站位与正向视线（严禁看镜头）。",
            "3. 角色锚定音效按每角色单独生成 5–7 秒干净近场人声干声（无 BGM、无混响、勿合并为一条音频）。",
            "4. 请严格按以下序号依次生成，并在输出时标注对应目标文件名，方便我直接下载回填。",
        ]
        if copied_refs:
            agent_lines.append("")
            agent_lines.append("本次随附上传的参考素材文件（位于同目录《参考素材/》文件夹）：")
            for fname, desc in copied_refs.items():
                agent_lines.append(f"- {fname}：{desc}")
        agent_lines.append("")
        agent_lines.append("请依次执行以下全部生成任务：")
        for i, t in enumerate(tasks, start=1):
            ref_str = "、".join(t["refs"]) if t["refs"] else "无（纯文生）"
            agent_lines.append(
                f"\n【任务 {i}/{len(tasks)} · {t['category']}】{t['title']}\n"
                f"- 输出文件名：{t['output_name']}（规格：{t['ratio']}）\n"
                f"- 引用参考素材：{ref_str}\n"
                f"- 生成提示词：{t['prompt']}"
            )

        md_lines = [
            f"# 待补素材提示词 — {project.project_name}",
            "",
            "## 第一部分：一键全自动总提示词（直接复制给小云雀 / 即梦 Agent）",
            "",
            "```text",
            *agent_lines,
            "```",
            "",
            "## 第二部分：单个素材独立提示词（按需单独复制）",
            "",
        ]
        for i, t in enumerate(tasks, start=1):
            ref_str = "、".join(f"`{r}`" for r in t["refs"]) if t["refs"] else "无"
            md_lines.extend(
                [
                    f"### {i}. [{t['category']}] {t['title']} → `{t['output_name']}`",
                    f"- 规格：`{t['ratio']}` ｜ 参考素材：{ref_str}",
                    "```text",
                    t["prompt"],
                    "```",
                    "",
                ]
            )
        prompt_md.write_text("\n".join(md_lines), encoding="utf-8")

    # Write concise drop-in guide inside 生成结果回填/
    drop_lines = [
        f"将外部 Agent（小云雀/即梦）生成的素材按以下文件名直接放入本文件夹，然后让主 Agent 运行：",
        f"  python {RUN_PY_CMD} collect-handoff {project.project_name}",
        "主 Agent 会自动把素材归位到对应工作区目录。",
        "",
        "本次待回填文件名清单：",
        *[f"- {t['output_name']}  （{t['category']} · {t['title']}）" for t in tasks],
    ]
    (return_dir / "回填说明.txt").write_text("\n".join(drop_lines) + "\n", encoding="utf-8")

    return {
        "pack_dir": str(pack_dir),
        "prompt_md": str(prompt_md),
        "refs_dir": str(refs_dir),
        "return_dir": str(return_dir),
        "copied_refs": list(copied_refs.keys()),
        "task_count": len(tasks),
    }


def _norm_stem(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", name.strip().lower())


def collect_handoff_outputs(
    project: StoryboardProject,
    project_dir: str | Path,
) -> dict[str, Any]:
    """
    Auto-import user-dropped assets from workspace/<project>/handoff/待补素材包/生成结果回填/
    into canonical workspace directories (input/characters, input/voices, keyframes/scenes, keyframes/shots).
    """
    pdir = Path(project_dir)
    ensure_asset_paths(project, pdir)
    return_dir = pdir / "handoff" / "待补素材包" / "生成结果回填"
    if not return_dir.is_dir():
        return {"imported": [], "unmatched": [], "return_dir": str(return_dir)}

    def _abs_dst(raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (pdir / p)

    # Build lookup maps from normalized stem -> target destination path
    img_targets: dict[str, tuple[str, Path]] = {}
    voice_targets: dict[str, tuple[str, Path, str]] = {}

    for ch in project.characters:
        dst = _abs_dst(ch.character_card_path)
        for key in (dst.stem, ch.role_id, ch.display_name):
            if key:
                img_targets[_norm_stem(key)] = (f"人物卡:{ch.role_id}", dst)
                voice_targets[_norm_stem(key)] = (
                    f"参考音频:{ch.role_id}",
                    pdir / "input" / "voices" / f"{_safe_filename(ch.role_id)}",
                    ch.role_id,
                )
    for sc in project.scenes:
        dst = _abs_dst(sc.empty_scene_image_path)
        for key in (dst.stem, sc.scene_id, sc.name):
            if key:
                img_targets[_norm_stem(key)] = (f"场景空镜:{sc.scene_id}", dst)
    for shot in project.shots:
        dst = _abs_dst(shot.first_frame_image_path)
        for key in (dst.stem, f"shot_{shot.shot_id:02d}", f"shot{shot.shot_id}", f"镜头{shot.shot_id}"):
            img_targets[_norm_stem(key)] = (f"首帧图:shot_{shot.shot_id:02d}", dst)

    imported: list[dict[str, str]] = []
    unmatched: list[str] = []

    for src in sorted(return_dir.iterdir()):
        if not src.is_file() or src.name == "回填说明.txt":
            continue
        ext = src.suffix.lower()
        stem_key = _norm_stem(src.stem)
        if ext in _IMAGE_EXTS:
            hit = img_targets.get(stem_key)
            if hit:
                label, dst = hit
                dst.parent.mkdir(parents=True, exist_ok=True)
                final_dst = dst if dst.suffix.lower() == ext else dst.with_suffix(ext)
                shutil.copy2(src, final_dst)
                # Update storyboard reference if extension changed (e.g. .jpg vs .png)
                if final_dst != dst:
                    for ch in project.characters:
                        if _abs_dst(ch.character_card_path) == dst:
                            ch.character_card_path = str(final_dst)
                    for sc in project.scenes:
                        if _abs_dst(sc.empty_scene_image_path) == dst:
                            sc.empty_scene_image_path = str(final_dst)
                    for shot in project.shots:
                        if _abs_dst(shot.first_frame_image_path) == dst:
                            shot.first_frame_image_path = str(final_dst)
                        if shot.washed_tail_image_path and _abs_dst(shot.washed_tail_image_path) == dst:
                            shot.washed_tail_image_path = str(final_dst)
                imported.append({"file": src.name, "label": label, "target": str(final_dst)})
            else:
                unmatched.append(src.name)
        elif ext in AUDIO_EXTS:
            hit = voice_targets.get(stem_key)
            if hit:
                label, base_dst, role_id = hit
                final_dst = base_dst.with_suffix(ext)
                final_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, final_dst)
                for ch in project.characters:
                    if ch.role_id == role_id:
                        ch.voice_audio_path = str(final_dst)
                imported.append({"file": src.name, "label": label, "target": str(final_dst)})
            else:
                unmatched.append(src.name)
        else:
            unmatched.append(src.name)

    return {"imported": imported, "unmatched": unmatched, "return_dir": str(return_dir)}


def extract_raw_tail_for_wash(
    clip_path: str | Path,
    out_raw_path: str | Path,
) -> Path:
    """
    Extract raw tail frame strictly into keyframes/raw_tails/ for Host Agent low-denoise wash.
    NEVER pass this raw file directly to video generation!
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法抽取尾帧进行洗图重绘。")
    if not Path(clip_path).is_file():
        raise RuntimeError(f"尚未生成该镜片段，无法抽取尾帧: {clip_path}")
    out = Path(out_raw_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-y",
        "-sseof",
        "-0.15",
        "-i",
        str(clip_path),
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(out),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size <= 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace")[-500:]
        raise RuntimeError(f"FFmpeg 抽尾帧失败: {err}")
    return out


def build_keyframe_review_html(
    project: StoryboardProject,
    project_dir: str | Path,
    config: dict[str, Any] | None = None,
) -> Path:
    """Generate Gate-2 visual HTML gallery to review all empty scenes & static first frames."""
    pdir = Path(project_dir)
    kf_dir = pdir / "keyframes"
    kf_dir.mkdir(parents=True, exist_ok=True)
    ensure_asset_paths(project, pdir)
    html_path = kf_dir / "review.html"
    plan = build_transition_plan(project, config) if config is not None else []

    def _img_html(img_path: Path | None, alt: str, missing_text: str) -> str:
        exists = bool(img_path and img_path.is_file())
        if not exists:
            return f'<div class="missing">{html.escape(missing_text)}</div>'
        try:
            rel = img_path.resolve().relative_to(kf_dir.resolve()).as_posix()
        except ValueError:
            rel = img_path.resolve().as_uri()
        return f'<img src="{html.escape(rel)}" alt="{html.escape(alt)}" />'

    cards: list[str] = []
    for shot in project.shots:
        img_p = Path(shot.first_frame_image_path) if shot.first_frame_image_path else None
        exists = bool(img_p and img_p.is_file())
        img_tag = _img_html(img_p, f"Shot {shot.shot_id}", "待宿主 Agent 生成首帧图")
        gazes = "；".join(
            f"{c.role_id}→{c.gaze_target}" for c in shot.characters if c.gaze_target
        )
        incoming = next((p for p in plan if p["to_shot"] == shot.shot_id), None)
        outgoing = next((p for p in plan if p["from_shot"] == shot.shot_id), None)
        trans_bits = []
        if incoming:
            trans_bits.append(f"入镜: {incoming['strategy']}" + (f"({incoming['device']})" if incoming.get("device") else ""))
        if outgoing:
            trans_bits.append(f"出镜: {outgoing['strategy']}" + (f"({outgoing['device']})" if outgoing.get("device") else ""))
        status_cls = "ok" if exists else "pending"
        cards.append(
            f"""
            <article class="card {status_cls}">
              <div class="thumb">{img_tag}</div>
              <div class="meta">
                <h3>镜头 {shot.shot_id:02d} · {html.escape(shot.shot_size)} · {shot.duration_sec}s</h3>
                <p><strong>场景：</strong>{html.escape(shot.scene_id)} ｜ <strong>人数：</strong>{len(shot.characters)} 人</p>
                <p><strong>视线锚点：</strong>{html.escape(gazes or '未填')}</p>
                <p><strong>衔接策略：</strong>{html.escape(shot.spatial_state.transition_strategy)}</p>
                <p><strong>转场计划：</strong>{html.escape(' ｜ '.join(trans_bits) or '硬切/无特殊衔接')}</p>
                <details><summary>查看首帧与视频提示词</summary>
                  <pre>{html.escape(shot.compiled_first_frame_prompt)}</pre>
                  <pre>{html.escape(shot.compiled_video_prompt)}</pre>
                </details>
              </div>
            </article>
            """
        )

    plan_html = ""
    if config is not None:
        plan_rows = "".join(
            f"<li>{html.escape(line)}</li>" for line in format_transition_plan(plan)
        )
        if plan_rows:
            plan_html = f'<section class="plan"><h2>转场与合片计划</h2><ul>{plan_rows}</ul></section>'

    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>闸门 2 · 首帧画廊审核 - {html.escape(project.project_name)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #0f1115; color: #eaecef; margin: 24px; }}
  h1 {{ margin-bottom: 6px; }}
  .sub {{ color: #9aa4b2; margin-bottom: 20px; }}
  .plan {{ background:#181c23; border:1px solid #2a313d; border-radius:12px; padding:14px 18px; margin-bottom:20px; }}
  .plan ul {{ margin:8px 0 0; padding-left:20px; line-height:1.7; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 18px; }}
  .card {{ background: #181c23; border: 1px solid #2a313d; border-radius: 12px; overflow: hidden; }}
  .card.ok {{ border-color: #2f7d4d; }}
  .thumb {{ background: #0b0d11; min-height: 220px; display: flex; align-items: center; justify-content: center; }}
  .thumb img {{ width: 100%; height: auto; display: block; }}
  .missing {{ color: #e2a03f; font-size: 14px; padding: 24px; }}
  .meta {{ padding: 14px; font-size: 13px; line-height: 1.5; }}
  .meta h3 {{ margin: 0 0 8px 0; font-size: 15px; }}
  pre {{ white-space: pre-wrap; background: #0f1115; padding: 10px; border-radius: 6px; font-size: 12px; max-height: 260px; overflow: auto; }}
</style>
</head>
<body>
  <h1>闸门 2：静态分镜首帧审核画廊 — {html.escape(project.project_name)}</h1>
  <p class="sub">风格：{html.escape(project.style_mode)} ｜ 比例：{html.escape(project.ratio)} ｜ 总镜数：{len(project.shots)} ｜ 确认所有首帧无透视穿模、无少人、无看镜头，并核对下方转场计划后再进入小云雀生视频。</p>
  {plan_html}
  <section class="grid">
    {''.join(cards)}
  </section>
</body>
</html>
"""
    html_path.write_text(doc, encoding="utf-8")
    return html_path
