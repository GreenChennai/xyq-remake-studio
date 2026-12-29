"""Step 5: Dual-aspect cinematic cover art prompt compiler & /artboard handoff."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .schemas import StoryboardProject


def _story_summary(project: StoryboardProject, story_hook: str = "") -> str:
    if story_hook.strip():
        return story_hook.strip()
    snippets: list[str] = []
    for shot in project.shots[:4]:
        if shot.action_description and not shot.action_description.startswith("["):
            snippets.append(shot.action_description.strip())
    return "；".join(snippets[:4]) or "本集短片的核心戏剧冲突与情绪高潮瞬间"


def _lead_characters_desc(project: StoryboardProject) -> tuple[str, list[str]]:
    descs: list[str] = []
    paths: list[str] = []
    for ch in project.characters[:3]:
        name = ch.display_name or ch.role_id
        cloth = ch.clothing_anchor or "与人物卡一致服装"
        descs.append(f"{name}（{ch.role_id}，服装：{cloth}）")
        if ch.character_card_path:
            paths.append(ch.character_card_path)
    return ("、".join(descs) if descs else "本集核心主角"), paths


def _key_scene_desc(project: StoryboardProject) -> tuple[str, str]:
    if not project.scenes:
        return "电影感核心剧情场景", ""
    sc = project.scenes[0]
    desc = f"{sc.name}（{sc.lighting_time_anchor or '电影级明暗光影'}）"
    return desc, sc.empty_scene_image_path


def compile_cover_bg_prompts(
    project: StoryboardProject,
    *,
    title: str = "",
    subtitle: str = "",
    story_hook: str = "",
    mood: str = "",
) -> dict[str, Any]:
    """
    Compile pure-visual (ZERO text / ZERO typography) cinematic poster background prompts
    for both 3:4 (vertical) and 4:3 (horizontal) covers. All typography & layout are handled
    by the local /artboard skill.
    """
    story = _story_summary(project, story_hook)
    chars_text, char_paths = _lead_characters_desc(project)
    scene_text, scene_path = _key_scene_desc(project)
    style = project.style_mode or "写实电影实拍质感（35mm胶片剧照质感、自然肤质、拒绝AI过度磨皮塑料感）"
    mood_text = mood.strip() or "强故事张力、电影级明暗对比与统一胶片色彩分级"

    no_text_clause = (
        "【严禁文字铁律】画面中严禁出现任何文字、汉字、英文字母、数字、Logo、水印、字幕条、边框或排版装饰"
        "（Strictly NO text, NO typography, NO letters, NO title, NO watermark, NO border; pure clean key art only）。"
        "全部标题与文字排版将交由本地 /artboard 技能独立完成。"
    )

    prompt_3x4 = (
        "电影海报级竖版纯视觉主视觉底图（3:4 竖构图，1080×1440 比例），用于短片宣发封面纯画面底图。\n"
        f"画面风格：{style}；视觉氛围与色彩设计：{mood_text}。\n"
        f"核心人物（严格锁定参考人物卡五官、发型与服装）：{chars_text}。\n"
        f"核心场景与光影：{scene_text}。\n"
        f"剧情故事感呈现：{story}——通过人物微表情、肢体张力、前景/中景/背景纵深层次与戏剧性侧逆光，让观众一眼读懂本集核心冲突与情绪钩子。\n"
        "构图与留白设计：采用院线电影海报竖版三分/黄金分割构图，人物视觉重心稳落于画面中下部（或中段），"
        "画面顶部预留约 28%–35% 干净、光影柔和渐变的呼吸负空间（供后期 /artboard 叠加电影主标题，严禁杂乱高频纹理或遮挡人脸），"
        "前景与背景形成景深层次与色温冷暖对比。\n"
        f"{no_text_clause}"
    )

    prompt_4x3 = (
        "电影海报级横版纯视觉主视觉底图（4:3 横构图，1440×1080 比例），用于短片宣发封面纯画面底图。\n"
        f"画面风格：{style}；视觉氛围与色彩设计：{mood_text}（必须与 3:4 竖版保持完全一致的色温、调色风格与服装造型）。\n"
        f"核心人物（严格锁定参考人物卡五官、发型与服装）：{chars_text}。\n"
        f"核心场景与光影：{scene_text}。\n"
        f"剧情故事感呈现：{story}——在横向银幕画幅中展开人物关系张力、视线交锋与环境叙事，营造院线电影剧照/横版主海报的高级叙事感。\n"
        "构图与留白设计：采用经典横版电影海报非对称平衡构图，主体人物置入画面右侧或中偏右黄金位（或中下部），"
        "在左侧（或顶部/底部安全区）自然留出约 30% 干净低噪暗部或柔光负空间，方便后期 /artboard 精准排版主标题与副标题，确保标题高对比可读且绝不压脸。\n"
        f"{no_text_clause}"
    )

    ref_assets = [p for p in char_paths if p]
    if scene_path:
        ref_assets.append(scene_path)

    return {
        "title": title or project.project_name,
        "subtitle": subtitle.strip(),
        "story_hook": story,
        "mood": mood_text,
        "reference_assets": ref_assets,
        "cover_3x4": {
            "ratio": "3:4",
            "size": "1080x1440",
            "raw_bg_rel": "output/covers/raw/cover_3x4_bg.png",
            "final_rel": "output/covers/cover_3x4.png",
            "prompt": prompt_3x4,
        },
        "cover_4x3": {
            "ratio": "4:3",
            "size": "1440x1080",
            "raw_bg_rel": "output/covers/raw/cover_4x3_bg.png",
            "final_rel": "output/covers/cover_4x3.png",
            "prompt": prompt_4x3,
        },
    }


def export_cover_package(
    project: StoryboardProject,
    project_dir: str | Path,
    config: dict[str, Any],
    *,
    title: str = "",
    subtitle: str = "",
    story_hook: str = "",
    mood: str = "",
) -> tuple[Path, Path]:
    """
    Export Step-5 dual-cover prompts (3:4 & 4:3 pure-visual key art) and /artboard
    typography/layout brief into workspace/<project>/output/covers/.
    """
    pdir = Path(project_dir)
    covers_dir = pdir / "output" / "covers"
    raw_dir = covers_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    spec = compile_cover_bg_prompts(
        project,
        title=title,
        subtitle=subtitle,
        story_hook=story_hook,
        mood=mood,
    )
    spec["project_name"] = project.project_name
    spec["style_mode"] = project.style_mode
    spec["covers_dir"] = str(covers_dir)
    spec["cover_3x4"]["raw_bg_path"] = str((pdir / spec["cover_3x4"]["raw_bg_rel"]).resolve())
    spec["cover_3x4"]["final_path"] = str((pdir / spec["cover_3x4"]["final_rel"]).resolve())
    spec["cover_4x3"]["raw_bg_path"] = str((pdir / spec["cover_4x3"]["raw_bg_rel"]).resolve())
    spec["cover_4x3"]["final_path"] = str((pdir / spec["cover_4x3"]["final_rel"]).resolve())

    spec_path = covers_dir / "cover_artboard_spec.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        f"# Step 5 · 宣发双封面制作单（Agent 纯视觉底图 + `/artboard` 排版）— {project.project_name}",
        "",
        f"- **封面主标题**：{spec['title']}（建议 2–6 字，简短有力、电影海报级）",
        f"- **副标题/剧情钩子**：{spec['subtitle'] or '（可选，克制留白，不堆叠）'}",
        f"- **本集故事核心**：{spec['story_hook']}",
        f"- **视觉与色彩氛围**：{spec['mood']}",
        f"- **成片双尺寸交付**：`{spec['cover_3x4']['final_path']}`（3:4 竖版 `1080x1440`）与 `{spec['cover_4x3']['final_path']}`（4:3 横版 `1440x1080`）",
        "",
        "## 一、Stage 5A · Agent 生成无字电影海报级双底图（严禁任何文字与拼图）",
        "",
        "> 1. 宿主 Agent 有生图能力时，**分别独立生成**以下 3:4 与 4:3 两张底图（严禁拼成一张图），参考素材直接复用本项目人物卡与核心场景图。",
        "> 2. 若宿主无生图能力或遇 429，可将下方两段纯视觉提示词及参考素材交由小云雀/即梦生成，保存到指定 `raw/` 路径。",
        "> 3. **铁律：两张底图绝对不允许出现任何文字、字母、水印或排版，所有文字和版式统一交给 `/artboard`！**",
        "",
        "### 1. 3:4 竖版无字海报底图",
        f"- **保存路径**：`{spec['cover_3x4']['raw_bg_path']}`",
        "- **提示词**：",
        "```text",
        spec["cover_3x4"]["prompt"],
        "```",
        "",
        "### 2. 4:3 横版无字海报底图",
        f"- **保存路径**：`{spec['cover_4x3']['raw_bg_path']}`",
        "- **提示词**：",
        "```text",
        spec["cover_4x3"]["prompt"],
        "```",
        "",
        "## 二、Stage 5B · 接入本地 `/artboard` 技能完成电影海报级排版",
        "",
        "底图落盘后，立即调用本地 `/artboard` 技能（快轨 `context_engine.py compile --mode fast` → 原生 HTML/CSS/SVG + 本地真实字体 → `quick_render.py --scale 2` 机检导出），分别制作以下两张成品封面：",
        "",
        "| 尺寸版本 | 画布逻辑尺寸 | 底图输入 | 成品输出路径 | 排版要点 |",
        "| :--- | :--- | :--- | :--- | :--- |",
        f"| **3:4 竖版封面** | `1080x1440`（2× 导出） | `{spec['cover_3x4']['raw_bg_path']}` | `{spec['cover_3x4']['final_path']}` | 顶部/底部负空间大标题居中或非对称呼吸排版，标题清晰、观感舒适，绝不遮脸 |",
        f"| **4:3 横版封面** | `1440x1080`（2× 导出） | `{spec['cover_4x3']['raw_bg_path']}` | `{spec['cover_4x3']['final_path']}` | 与 3:4 保持同一字体家族与配色语言，利用左侧/顶部留白安放主标与克制角标 |",
        "",
        "### `/artboard` 排版硬性审美要求",
        "- **电影海报感 + 高吸引力**：主标题清晰醒目，与背景形成明确明暗对比（必要时叠加柔和局部暗角渐变保护文字可读性，但不得盖脏人脸或破坏胶片通透感）。",
        "- **统一视觉语言**：4:3 与 3:4 必须共享同一套本地专业字体、字重层次、配色方案与极简装饰语言（扁平哑光电影字或高级衬线/粗黑，**严禁**廉价 3D 挤出、荧光霓虹发光或廉价贴纸框）。",
        "- **信息克制、观感舒适**：突出一个清晰主标题（2–6 字最佳），副标题/集数信息退居次要层级，拒绝满屏堆字、拒绝伪粗体（`font-synthesis: none`）。",
        "- **机检与目检双通过**：两张封面均需通过 `quick_render.py` 机检（零溢出、零伪粗体、无穿帮）并整图目检确认第一眼够吸睛、标题清晰、观感舒适后交付用户。",
        "",
    ]
    md_path = covers_dir / "cover_prompts.md"
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    return md_path, spec_path
