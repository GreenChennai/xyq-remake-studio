"""Voice prompt export & local reference-audio binding for Xiaoyunque web voice generation."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .env_utils import RUN_PY_CMD, probe_media_duration
from .schemas import CharacterProfile, StoryboardProject

AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".ogg")


def _normalize_key(text: str) -> str:
    return re.sub(r"[\s_\-]+", "", text.strip().lower())


def probe_audio_duration(audio_path: Path) -> float | None:
    """Return audio duration in seconds via ffprobe, or None if unavailable."""
    return probe_media_duration(audio_path)


def _default_sample_text(project: StoryboardProject, role_id: str) -> str:
    lines: list[str] = []
    char_count = 0
    for shot in project.shots:
        for dlg in shot.dialogues:
            if dlg.speaker_id == role_id and dlg.original_text.strip():
                lines.append(dlg.original_text.strip())
                char_count += len(dlg.original_text.strip())
                if char_count >= 28:
                    return " ".join(lines)
    if lines:
        return " ".join(lines)
    return "今天这件事我必须当面说清楚，大家先冷静下来，按计划一步步把问题解决掉。"


def _default_voice_prompt(char: CharacterProfile) -> str:
    label = char.fixed_vocal_tag.strip() or "自然清晰的人声"
    persona = char.orig_feature.strip() or char.display_name or char.role_id
    return (
        f"贴合人物卡气质（{persona}，着装特征：{char.clothing_anchor or '见人物卡'}），"
        f"声线设定：{label}。"
        "普通话吐字清晰标准、平翘舌分明、呼吸与停顿自然真实，棚录近场干净干声，无背景音乐、无环境杂音、无明显混响。"
    )


def export_voice_prompts(project: StoryboardProject, project_dir: str | Path) -> Path:
    """Export copy-paste Xiaoyunque web voice-generation prompts for all characters."""
    pdir = Path(project_dir)
    voices_dir = pdir / "input" / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    out_md = voices_dir / "voice_prompts.md"

    speaking_roles = {
        d.speaker_id for s in project.shots for d in s.dialogues if d.speaker_id
    }

    lines = [
        f"# 角色参考音频母带生成指引（支持小云雀网页端 / Agent 批量生成） — {project.project_name}",
        "",
        "> 官方 `pippit-tool-cli` 暂未开放独立声音生成命令。请上传对应人物卡，按下方为每个角色独立生成 **5–7 秒干净人声母带（.mp3 / .wav，切勿合并成一条）**：",
        "> - **⚠️ 关键模型时长红线**：`Seedance 2.0 Fast VIP` / `Seedance 2.0 VIP` 单镜多角色参考音频**总时长硬上限为 15.2 秒**（单条 2–15 秒）。双人对话镜头每条母带请控制在 **5–7 秒**（确保任意双人总和 ≤ 14 秒）；若复用已有较长母带，请用 FFmpeg 在自然句间静音处无损裁切工作区副本。",
        "> 1. 打开小云雀在线网页端声音生成或小云雀 Agent，批量上传对应【人物卡】并粘贴本文件或对应角色提示词与试音文本。",
        f"> 2. 下载音频后，按指定文件名保存到 `{voices_dir}`。",
        f"> 3. 全部放好后运行 `python {RUN_PY_CMD} bind-voices {project.project_name}` 自动绑定与双人总时长校验。",
        "",
    ]

    if not project.characters:
        lines.append("（尚未在表 2 中填写角色，请先完成阶段一拉片与角色映射。）")
    else:
        lines.extend(
            [
                "## 人物卡文件名与目标音频对照总表（便于批量上传小云雀 Agent）",
                "",
                "| 角色代号 | 角色定位 | 对应上传人物卡文件名 | 目标输出文件名 | 建议时长 |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for char in project.characters:
            card_name = Path(char.character_card_path).name if char.character_card_path else "（未指定）"
            lines.append(
                f"| {char.role_id} | {char.display_name or char.role_id} | `{card_name}` | `{char.role_id}.mp3` / `.wav` | 5–7 秒 |"
            )
        lines.append("")
        for char in project.characters:
            is_speaker = (not speaking_roles) or (char.role_id in speaking_roles)
            badge = "主说话角色（建议生成）" if is_speaker else "非说话配角（可跳过）"
            voice_prompt = char.voice_gen_prompt.strip() or _default_voice_prompt(char)
            sample_text = char.voice_sample_text.strip() or _default_sample_text(
                project, char.role_id
            )
            suggested_file = voices_dir / f"{char.role_id}.mp3"
            bound_status = (
                f"已绑定：`{char.voice_audio_path}`"
                if char.voice_audio_path and Path(char.voice_audio_path).exists()
                else f"待下载至：`{suggested_file}`（支持 `.mp3` / `.wav`）"
            )
            lines.extend(
                [
                    f"## {char.role_id}" + (f"（{char.display_name}）" if char.display_name else "") + f" — {badge}",
                    "",
                    f"- **对应人物卡**：`{char.character_card_path or '（未指定）'}`",
                    f"- **表 2 固定声学标签**：{char.fixed_vocal_tag or '（待补全）'}",
                    f"- **本地母带状态**：{bound_status}",
                    "",
                    "**小云雀网页端声音生成提示词（直接复制）**：",
                    "```text",
                    voice_prompt,
                    "```",
                    "",
                    "**建议 5–15 秒试音文本（直接复制）**：",
                    "```text",
                    sample_text,
                    "```",
                    "",
                ]
            )

    out_md.write_text("\n".join(lines), encoding="utf-8")
    return out_md


def bind_voice_assets(
    project: StoryboardProject, project_dir: str | Path
) -> dict[str, Any]:
    """Scan input/voices/ and bind matching audio files to CharacterProfile.voice_audio_path."""
    voices_dir = Path(project_dir) / "input" / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    audio_files = sorted(
        p for p in voices_dir.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS
    )

    by_norm: dict[str, Path] = {_normalize_key(p.stem): p for p in audio_files}
    bound: list[dict[str, Any]] = []
    missing: list[str] = []
    warnings: list[str] = []

    for char in project.characters:
        matched: Path | None = None
        if char.voice_audio_path and Path(char.voice_audio_path).exists():
            matched = Path(char.voice_audio_path)
        else:
            candidates = [char.role_id, char.display_name]
            if char.character_card_path:
                candidates.append(Path(char.character_card_path).stem)
            for cand in candidates:
                if not cand:
                    continue
                norm = _normalize_key(cand)
                if norm in by_norm:
                    matched = by_norm[norm]
                    break
            if matched is None:
                # Fallback substring match (e.g. "角色A_母带.wav") with boundary check
                # so "角色A" never binds to "角色AB_母带.wav"; prefer shortest stem.
                role_norm = _normalize_key(char.role_id)
                if role_norm:
                    candidates: list[tuple[int, str, Path]] = []
                    for norm_stem, path in by_norm.items():
                        pos = norm_stem.find(role_norm)
                        if pos < 0:
                            continue
                        tail = norm_stem[pos + len(role_norm) :]
                        # Leading/trailing alnum continuation means a different role id.
                        if pos > 0 and norm_stem[pos - 1].isalnum():
                            continue
                        if tail and tail[0].isascii() and tail[0].isalnum():
                            continue
                        candidates.append((len(norm_stem), norm_stem, path))
                    if candidates:
                        candidates.sort(key=lambda item: (item[0], item[1]))
                        matched = candidates[0][2]

        if matched is not None:
            char.voice_audio_path = str(matched.resolve())
            dur = probe_audio_duration(matched)
            bound.append(
                {
                    "role_id": char.role_id,
                    "path": char.voice_audio_path,
                    "duration_sec": round(dur, 2) if dur is not None else None,
                }
            )
            if dur is not None:
                if dur < 2.0:
                    warnings.append(
                        f"{char.role_id} 参考音频仅 {dur:.1f}s，低于平台最低要求 2s，建议重新生成 5–15s。"
                    )
                elif dur > 30.0:
                    warnings.append(
                        f"{char.role_id} 参考音频长达 {dur:.1f}s，超过 Seedance 2.6 单段 30s 上限，请裁切至 5–15s。"
                    )
                elif dur > 15.0:
                    warnings.append(
                        f"{char.role_id} 参考音频为 {dur:.1f}s（可用，但最佳区间为 5–15s，且多角色总参考音频不能超过 30s）。"
                    )
        else:
            missing.append(char.role_id)

    # Per-shot multi-speaker total audio duration check (Seedance 2.0 Fast VIP cap = 15.2s)
    dur_by_role = {
        item["role_id"]: item["duration_sec"]
        for item in bound
        if item.get("duration_sec") is not None
    }
    for shot in project.shots:
        spks = list(dict.fromkeys(d.speaker_id for d in shot.dialogues if d.speaker_id in dur_by_role))
        if len(spks) >= 2:
            total_dur = sum(dur_by_role[r] for r in spks)
            if total_dur > 15.2:
                warnings.append(
                    f"镜头 {shot.shot_id} 多角色参考音频总时长为 {total_dur:.2f}s（{' + '.join(f'{r}={dur_by_role[r]:.2f}s' for r in spks)}），"
                    "超过 Seedance 2.0 Fast VIP / VIP 的 15.2s 总时长上限！请用 FFmpeg 在句间静音处无损裁切工作区副本至 5–7s。"
                )

    return {
        "voices_dir": str(voices_dir),
        "found_files": [str(p) for p in audio_files],
        "bound": bound,
        "missing": missing,
        "warnings": warnings,
    }
