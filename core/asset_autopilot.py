"""素材自动质检 + 缺失素材自动补全引擎 (Asset QA & Autopilot v2.0).

功能：
1. 图片 / 音频 / 视频三类素材的自动化质量检测（分辨率、比例、黑屏/纯色坏帧、静音/无音轨、损坏文件）。
2. 扫描项目工作区（storyboard.json 及 input/clips 目录），自动识别缺失的角色图、首帧图、角色参考音频及分镜视频，并自动撰写补全提示词（音频台词自动经 ``core.phonetic_guard`` 防口误处理）。
3. 联动 ``BridgeClient`` 与 ``CreditEstimator``，估算积分并自动补全缺失图片/音频素材，落盘后自动质检并在不通过时自动重试（默认严格遵守视频生成硬锁）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from core.credit_estimator import CreditEstimator

try:  # pragma: no cover
    from PIL import Image, ImageStat
except Exception:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageStat = None  # type: ignore[assignment]

try:  # pragma: no cover
    from core.phonetic_guard import guard_dialogue
except Exception:  # pragma: no cover
    guard_dialogue = None  # type: ignore[assignment]


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".opus"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi"}


def _parse_ratio(ratio_str: str | None) -> float | None:
    if not ratio_str:
        return None
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*[:/xX]\s*(\d+(?:\.\d+)?)\s*$", str(ratio_str))
    if not m:
        return None
    w, h = float(m.group(1)), float(m.group(2))
    if h <= 0:
        return None
    return w / h


def _run_ffprobe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None, "ffprobe 未安装，跳过底层流探测"
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except Exception as exc:
        return None, f"ffprobe 执行失败: {exc}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return None, f"ffprobe 解析失败（文件可能损坏）: {err[:240]}"
    try:
        return json.loads(proc.stdout or "{}"), None
    except json.JSONDecodeError as exc:
        return None, f"ffprobe 输出 JSON 解析失败: {exc}"


def _detect_audio_volume(path: Path) -> tuple[float | None, float | None, str | None]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None, None, "ffmpeg 未安装，跳过音量/静音检测"
    null_sink = "NUL" if os.name == "nt" else "/dev/null"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-i",
        str(path),
        "-af",
        "volumedetect",
        "-f",
        "null",
        null_sink,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except Exception as exc:
        return None, None, f"ffmpeg volumedetect 执行失败: {exc}"

    stderr = proc.stderr or ""
    mean_m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", stderr)
    max_m = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", stderr)
    mean_db = float(mean_m.group(1)) if mean_m else None
    max_db = float(max_m.group(1)) if max_m else None
    return mean_db, max_db, None


# ---------------------------------------------------------------------------
# 1. 素材质量自动检测 (Image / Audio / Video)
# ---------------------------------------------------------------------------


def inspect_image_quality(
    path: str | Path,
    *,
    min_width: int = 256,
    min_height: int = 256,
    expected_ratio: str | None = None,
    ratio_tolerance: float = 0.25,
    min_stddev: float = 3.0,
) -> dict[str, Any]:
    """检测图片文件是否损坏、分辨率过低、纯色/黑屏/白屏或比例偏差过大。"""
    p = Path(path)
    issues: list[str] = []
    warnings: list[str] = []
    report: dict[str, Any] = {
        "ok": False,
        "kind": "image",
        "path": str(p),
        "exists": p.exists(),
        "file_size_bytes": 0,
        "width": 0,
        "height": 0,
        "aspect_ratio": None,
        "format": None,
        "mean_brightness": None,
        "stddev_max": None,
        "issues": issues,
        "warnings": warnings,
    }
    if not p.exists() or not p.is_file():
        issues.append("文件不存在")
        return report

    size = p.stat().st_size
    report["file_size_bytes"] = size
    if size < 1024:
        issues.append(f"图片文件过小 ({size} bytes)，疑似下载不完整或空文件")

    if Image is None or ImageStat is None:
        warnings.append("Pillow 未安装，仅完成文件大小检查")
        report["ok"] = len(issues) == 0
        return report

    try:
        with Image.open(p) as im:
            im.verify()
        with Image.open(p) as im:
            report["format"] = im.format
            w, h = im.size
            report["width"] = w
            report["height"] = h
            report["aspect_ratio"] = round(w / h, 4) if h > 0 else None
            if w < min_width or h < min_height:
                issues.append(f"分辨率过低 ({w}x{h})，低于最低要求 {min_width}x{min_height}")

            exp = _parse_ratio(expected_ratio)
            if exp is not None and h > 0:
                actual = w / h
                rel_diff = abs(actual - exp) / exp
                if rel_diff > ratio_tolerance:
                    issues.append(
                        f"画面比例偏差过大: 实际 {w}:{h} ({actual:.2f}) vs 期望 {expected_ratio} ({exp:.2f})"
                    )

            rgb = im.convert("RGB")
            # 缩放到最大 256 边长加速统计
            rgb.thumbnail((256, 256))
            stat = ImageStat.Stat(rgb)
            mean_val = sum(stat.mean) / 3.0
            std_max = max(stat.stddev)
            report["mean_brightness"] = round(mean_val, 2)
            report["stddev_max"] = round(std_max, 2)

            if std_max < min_stddev:
                issues.append(
                    f"画面疑似纯色/黑屏/白屏坏图（色彩标准差 max_stddev={std_max:.2f} < {min_stddev}）"
                )
            elif mean_val < 5.0 and std_max < 10.0:
                issues.append(f"画面整体过暗疑似黑屏（mean={mean_val:.1f}, stddev={std_max:.1f}）")
            elif mean_val > 250.0 and std_max < 10.0:
                issues.append(f"画面整体过曝疑似白屏（mean={mean_val:.1f}, stddev={std_max:.1f}）")
    except Exception as exc:
        issues.append(f"图片解码失败（文件可能损坏）: {exc}")

    report["ok"] = len(issues) == 0
    return report


def inspect_audio_quality(
    path: str | Path,
    *,
    min_duration: float = 0.5,
    max_duration: float = 600.0,
    silence_threshold_db: float = -55.0,
) -> dict[str, Any]:
    """检测音频文件是否损坏、无音轨、时长异常或全程静音。"""
    p = Path(path)
    issues: list[str] = []
    warnings: list[str] = []
    report: dict[str, Any] = {
        "ok": False,
        "kind": "audio",
        "path": str(p),
        "exists": p.exists(),
        "file_size_bytes": 0,
        "duration_seconds": None,
        "codec": None,
        "sample_rate": None,
        "channels": None,
        "mean_volume_db": None,
        "max_volume_db": None,
        "issues": issues,
        "warnings": warnings,
    }
    if not p.exists() or not p.is_file():
        issues.append("文件不存在")
        return report

    size = p.stat().st_size
    report["file_size_bytes"] = size
    if size < 512:
        issues.append(f"音频文件过小 ({size} bytes)，疑似空文件")

    probe, err = _run_ffprobe(p)
    if probe is None:
        if err and "未安装" in err:
            warnings.append(err)
        elif err:
            issues.append(err)
    else:
        streams = [s for s in (probe.get("streams") or []) if s.get("codec_type") == "audio"]
        if not streams:
            issues.append("未检测到有效音频轨")
        else:
            s0 = streams[0]
            report["codec"] = s0.get("codec_name")
            report["sample_rate"] = int(s0["sample_rate"]) if str(s0.get("sample_rate", "")).isdigit() else s0.get("sample_rate")
            report["channels"] = s0.get("channels")
            dur_raw = s0.get("duration") or (probe.get("format") or {}).get("duration")
            if dur_raw is not None:
                try:
                    dur = float(dur_raw)
                    report["duration_seconds"] = round(dur, 3)
                    if dur < min_duration:
                        issues.append(f"音频时长过短 ({dur:.2f}s < {min_duration}s)")
                    elif dur > max_duration:
                        warnings.append(f"音频时长偏长 ({dur:.1f}s > {max_duration}s)")
                except (TypeError, ValueError):
                    warnings.append(f"无法解析音频时长: {dur_raw}")

        mean_db, max_db, vol_err = _detect_audio_volume(p)
        if vol_err:
            warnings.append(vol_err)
        else:
            report["mean_volume_db"] = mean_db
            report["max_volume_db"] = max_db
            if max_db is not None and max_db < silence_threshold_db:
                issues.append(
                    f"音频疑似全程静音（max_volume={max_db:.1f} dB < {silence_threshold_db:.1f} dB）"
                )

    report["ok"] = len(issues) == 0
    return report


def inspect_video_quality(
    path: str | Path,
    *,
    min_duration: float = 0.5,
    min_width: int = 320,
    min_height: int = 240,
    require_audio: bool = False,
) -> dict[str, Any]:
    """检测视频文件是否损坏、无视频流、分辨率/时长异常或缺失音轨。"""
    p = Path(path)
    issues: list[str] = []
    warnings: list[str] = []
    report: dict[str, Any] = {
        "ok": False,
        "kind": "video",
        "path": str(p),
        "exists": p.exists(),
        "file_size_bytes": 0,
        "duration_seconds": None,
        "width": 0,
        "height": 0,
        "fps": None,
        "video_codec": None,
        "has_audio": False,
        "audio_codec": None,
        "issues": issues,
        "warnings": warnings,
    }
    if not p.exists() or not p.is_file():
        issues.append("文件不存在")
        return report

    size = p.stat().st_size
    report["file_size_bytes"] = size
    if size < 4096:
        issues.append(f"视频文件过小 ({size} bytes)，疑似空文件或下载中断")

    probe, err = _run_ffprobe(p)
    if probe is None:
        if err and "未安装" in err:
            warnings.append(err)
        elif err:
            issues.append(err)
    else:
        streams = probe.get("streams") or []
        v_streams = [s for s in streams if s.get("codec_type") == "video"]
        a_streams = [s for s in streams if s.get("codec_type") == "audio"]
        if not v_streams:
            issues.append("未检测到有效视频轨")
        else:
            v0 = v_streams[0]
            w = int(v0.get("width") or 0)
            h = int(v0.get("height") or 0)
            report["width"] = w
            report["height"] = h
            report["video_codec"] = v0.get("codec_name")
            if w < min_width or h < min_height:
                issues.append(f"视频分辨率过低 ({w}x{h})，低于 {min_width}x{min_height}")
            fps_str = str(v0.get("r_frame_rate") or v0.get("avg_frame_rate") or "")
            if "/" in fps_str:
                try:
                    num, den = fps_str.split("/", 1)
                    if float(den) > 0:
                        report["fps"] = round(float(num) / float(den), 2)
                except ValueError:
                    pass
            dur_raw = v0.get("duration") or (probe.get("format") or {}).get("duration")
            if dur_raw is not None:
                try:
                    dur = float(dur_raw)
                    report["duration_seconds"] = round(dur, 3)
                    if dur < min_duration:
                        issues.append(f"视频时长过短 ({dur:.2f}s < {min_duration}s)")
                except (TypeError, ValueError):
                    warnings.append(f"无法解析视频时长: {dur_raw}")

        report["has_audio"] = bool(a_streams)
        if a_streams:
            report["audio_codec"] = a_streams[0].get("codec_name")
        elif require_audio:
            issues.append("视频缺少音轨（require_audio=True）")
        else:
            warnings.append("视频无音轨")

    report["ok"] = len(issues) == 0
    return report


def inspect_asset_quality(path: str | Path, **kwargs: Any) -> dict[str, Any]:
    """按文件扩展名自动分发图片/音频/视频质量检测。"""
    p = Path(path)
    ext = p.suffix.lower()
    if ext in IMAGE_EXTS:
        return inspect_image_quality(p, **kwargs)
    if ext in AUDIO_EXTS:
        return inspect_audio_quality(p, **kwargs)
    if ext in VIDEO_EXTS:
        return inspect_video_quality(p, **kwargs)
    return {
        "ok": False,
        "kind": "unknown",
        "path": str(p),
        "exists": p.exists(),
        "issues": [f"不支持的素材扩展名: {ext or '(无)'}"],
        "warnings": [],
    }


# ---------------------------------------------------------------------------
# 2. 缺失素材扫描与提示词自动撰写
# ---------------------------------------------------------------------------


def _draft_voice_prompt(char: dict[str, Any], sample_dialogue: str) -> tuple[str, str]:
    """为缺失的音色/参考音频撰写小云雀 Seed Audio 1.5 提示词，并做防口误处理。"""
    name = str(char.get("name") or char.get("id") or "角色").strip()
    voice_desc = str(
        char.get("voice_profile")
        or char.get("voice_style")
        or char.get("description")
        or char.get("appearance")
        or "自然清晰、情绪饱满的中文人声"
    ).strip()

    safe_line = sample_dialogue.strip() or f"你好，我是{name}，请听我把这件事讲清楚。"
    if guard_dialogue is not None:
        try:
            res = guard_dialogue(safe_line, exempt_terms=[name])
            safe_line = res.safe_text
        except Exception:
            pass

    prompt = (
        f"高质量单人干声对白，无背景音乐、无环境杂音，录音棚近讲清晰人声。"
        f"音色特征：{voice_desc}。"
        f"朗读台词：「{safe_line}」"
    )
    return prompt, safe_line


def _draft_image_prompt(
    *,
    subject_desc: str,
    style: str = "",
    ratio: str = "16:9",
    role: str = "keyframe",
) -> str:
    prefix = "角色定妆参考图，人物主体清晰、正面半身、光线均匀、无文字水印。" if role == "character" else "电影感分镜首帧画面，构图清晰、光影自然、无字幕无水印。"
    parts = [prefix]
    if style:
        parts.append(f"画风：{style}。")
    parts.append(subject_desc.strip())
    parts.append(f"画面比例 {ratio}。")
    return " ".join(p for p in parts if p)


def _resolve_asset_path(project_dir: Path, raw_path: str | None) -> Path | None:
    """将 storyboard 中的相对路径安全解析到项目工作区内，禁止绝对路径或 `..` 路径穿越。"""
    if not raw_path:
        return None
    raw = Path(str(raw_path).strip())
    if raw.is_absolute():
        raise ValueError(f"安全拦截：不允许 storyboard 使用项目外绝对路径: {raw_path}")
    root_resolved = project_dir.resolve()
    candidate = (root_resolved / raw).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"安全拦截：路径穿越超出项目工作区: {raw_path}") from exc
    return candidate


def _locate_storyboard(project_dir: Path) -> Path:
    """优先查找标准路径 `analysis/storyboard.json`，兼容根目录 `storyboard.json`。"""
    canonical = project_dir / "analysis" / "storyboard.json"
    if canonical.exists():
        return canonical
    legacy = project_dir / "storyboard.json"
    if legacy.exists():
        return legacy
    raise FileNotFoundError(
        f"未找到项目分镜文件: {canonical}（或 {legacy}）"
    )


def scan_missing_assets(
    workspace_dir: str | Path,
    *,
    check_existing_qa: bool = True,
) -> dict[str, Any]:
    """扫描项目工作区的 storyboard.json，找出缺失或质检不通过的图片/音频/视频素材，并自动撰写补全提示词。"""
    pdir = Path(workspace_dir).resolve()
    sb_path = _locate_storyboard(pdir)

    sb = json.loads(sb_path.read_text(encoding="utf-8"))
    style = str(sb.get("style_mode") or sb.get("style") or "").strip()
    ratio = str(sb.get("aspect_ratio") or "16:9").strip()
    characters = sb.get("characters") or []
    shots = sb.get("shots") or []

    # 收集每个角色的第一句台词作为试音文本
    char_dialogues: dict[str, str] = {}
    for shot in shots:
        for d in shot.get("dialogues") or []:
            spk = str(d.get("speaker_id") or d.get("speaker") or d.get("role_id") or "").strip()
            txt = str(d.get("original_text") or d.get("text") or "").strip()
            if spk and txt and spk not in char_dialogues:
                char_dialogues[spk] = txt

    missing: list[dict[str, Any]] = []
    qa_failures: list[dict[str, Any]] = []
    checked_ok = 0

    # 1) 角色定妆图 + 角色参考音频（兼容 core/schemas.py 规范字段与简化字段）
    for idx, ch in enumerate(characters):
        if not isinstance(ch, dict):
            continue
        cid = str(ch.get("role_id") or ch.get("id") or ch.get("character_id") or f"char_{idx + 1:02d}")
        cname = str(ch.get("display_name") or ch.get("name") or cid)

        # 角色图（规范字段: character_card_path）
        img_raw = ch.get("character_card_path") or ch.get("reference_image") or ch.get("image_path")
        img_path = _resolve_asset_path(pdir, img_raw) or (pdir / "input" / "characters" / f"{cid}.png")
        char_desc = str(
            ch.get("orig_feature")
            or ch.get("clothing_anchor")
            or ch.get("appearance")
            or ch.get("visual_prompt")
            or ch.get("description")
            or cname
        )
        if not img_path.exists():
            missing.append(
                {
                    "kind": "image",
                    "role": "character",
                    "id": f"char_img_{cid}",
                    "label": f"角色定妆图: {cname}",
                    "target_path": str(img_path),
                    "aspect_ratio": ratio,
                    "prompt": _draft_image_prompt(subject_desc=char_desc, style=style, ratio=ratio, role="character"),
                    "reason": "文件缺失",
                }
            )
        elif check_existing_qa:
            qa = inspect_image_quality(img_path)
            if not qa["ok"]:
                qa_failures.append({"id": f"char_img_{cid}", "label": f"角色定妆图: {cname}", "qa": qa})
                missing.append(
                    {
                        "kind": "image",
                        "role": "character",
                        "id": f"char_img_{cid}",
                        "label": f"角色定妆图(质检不合格重生成): {cname}",
                        "target_path": str(img_path),
                        "aspect_ratio": ratio,
                        "prompt": _draft_image_prompt(subject_desc=char_desc, style=style, ratio=ratio, role="character"),
                        "reason": "; ".join(qa["issues"]),
                    }
                )
            else:
                checked_ok += 1

        # 角色参考音频（规范字段: voice_audio_path / fixed_voice_desc）
        voice_raw = ch.get("voice_audio_path") or ch.get("voice_ref_audio") or ch.get("voice_path") or ch.get("audio_path")
        voice_path = _resolve_asset_path(pdir, voice_raw) or (pdir / "input" / "voices" / f"{cid}.wav")
        sample_line = char_dialogues.get(cid) or char_dialogues.get(cname) or ""
        ch_for_voice = dict(ch)
        if not ch_for_voice.get("voice_profile") and ch.get("fixed_voice_desc"):
            ch_for_voice["voice_profile"] = ch.get("fixed_voice_desc")
        if not ch_for_voice.get("name"):
            ch_for_voice["name"] = cname
        if not voice_path.exists():
            v_prompt, safe_line = _draft_voice_prompt(ch_for_voice, sample_line)
            missing.append(
                {
                    "kind": "audio",
                    "role": "voice_ref",
                    "id": f"char_voice_{cid}",
                    "label": f"角色参考音色: {cname}",
                    "target_path": str(voice_path),
                    "prompt": v_prompt,
                    "safe_dialogue": safe_line,
                    "reason": "文件缺失",
                }
            )
        elif check_existing_qa:
            qa = inspect_audio_quality(voice_path)
            if not qa["ok"]:
                qa_failures.append({"id": f"char_voice_{cid}", "label": f"角色参考音色: {cname}", "qa": qa})
                v_prompt, safe_line = _draft_voice_prompt(ch_for_voice, sample_line)
                missing.append(
                    {
                        "kind": "audio",
                        "role": "voice_ref",
                        "id": f"char_voice_{cid}",
                        "label": f"角色参考音色(质检不合格重生成): {cname}",
                        "target_path": str(voice_path),
                        "prompt": v_prompt,
                        "safe_dialogue": safe_line,
                        "reason": "; ".join(qa["issues"]),
                    }
                )
            else:
                checked_ok += 1

    # 2) 分镜首帧图 + 分镜视频（规范路径: keyframes/shots/shot_XX.png，规范字段: first_frame_image_path）
    for idx, shot in enumerate(shots):
        if not isinstance(shot, dict):
            continue
        sid = int(shot.get("shot_id") or (idx + 1))
        kf_raw = shot.get("first_frame_image_path") or shot.get("keyframe_image") or shot.get("first_frame_image")
        kf_path = _resolve_asset_path(pdir, kf_raw) or (pdir / "keyframes" / "shots" / f"shot_{sid:02d}.png")
        visual_desc = str(
            shot.get("compiled_first_frame_prompt")
            or shot.get("keyframe_prompt")
            or shot.get("action_description")
            or shot.get("visual_description")
            or shot.get("scene_description")
            or shot.get("action")
            or f"第 {sid} 镜画面"
        )
        if not kf_path.exists():
            missing.append(
                {
                    "kind": "image",
                    "role": "keyframe",
                    "id": f"shot_kf_{sid:02d}",
                    "label": f"镜头 {sid:02d} 首帧图",
                    "target_path": str(kf_path),
                    "aspect_ratio": ratio,
                    "prompt": _draft_image_prompt(subject_desc=visual_desc, style=style, ratio=ratio, role="keyframe"),
                    "reason": "文件缺失",
                }
            )
        elif check_existing_qa:
            qa = inspect_image_quality(kf_path, expected_ratio=ratio)
            if not qa["ok"]:
                qa_failures.append({"id": f"shot_kf_{sid:02d}", "label": f"镜头 {sid:02d} 首帧图", "qa": qa})
                missing.append(
                    {
                        "kind": "image",
                        "role": "keyframe",
                        "id": f"shot_kf_{sid:02d}",
                        "label": f"镜头 {sid:02d} 首帧图(质检不合格重生成)",
                        "target_path": str(kf_path),
                        "aspect_ratio": ratio,
                        "prompt": _draft_image_prompt(subject_desc=visual_desc, style=style, ratio=ratio, role="keyframe"),
                        "reason": "; ".join(qa["issues"]),
                    }
                )
            else:
                checked_ok += 1

        # 分镜视频片段（只扫描记录并做 QA / 积分估算，默认不经由浏览器自动生视频）
        clip_path = pdir / "clips" / f"shot_{sid:02d}.mp4"
        dur = float(shot.get("duration_sec") or shot.get("duration_seconds") or shot.get("duration") or 5.0)
        if not clip_path.exists():
            missing.append(
                {
                    "kind": "video",
                    "role": "shot_clip",
                    "id": f"shot_clip_{sid:02d}",
                    "label": f"镜头 {sid:02d} 视频片段",
                    "target_path": str(clip_path),
                    "duration_seconds": dur,
                    "prompt": str(shot.get("compiled_prompt") or visual_desc),
                    "blocked_by_safety_lock": True,
                    "reason": "文件缺失（视频生成受硬锁保护，仅做清单与积分预估）",
                }
            )
        elif check_existing_qa:
            qa = inspect_video_quality(clip_path)
            if not qa["ok"]:
                qa_failures.append({"id": f"shot_clip_{sid:02d}", "label": f"镜头 {sid:02d} 视频片段", "qa": qa})
            else:
                checked_ok += 1

    counts = {
        "image": sum(1 for m in missing if m["kind"] == "image"),
        "audio": sum(1 for m in missing if m["kind"] == "audio"),
        "video": sum(1 for m in missing if m["kind"] == "video"),
    }
    return {
        "workspace_dir": str(pdir),
        "storyboard_path": str(sb_path),
        "checked_ok_count": checked_ok,
        "qa_failure_count": len(qa_failures),
        "qa_failures": qa_failures,
        "missing_counts": counts,
        "missing_assets": missing,
    }


# ---------------------------------------------------------------------------
# 3. 缺失素材自动补全 + 落盘质检 + 失败重试
# ---------------------------------------------------------------------------


def autopilot_fill_missing(
    workspace_dir: str | Path,
    *,
    client: Any = None,
    estimator: CreditEstimator | None = None,
    kinds: tuple[str, ...] = ("image", "audio"),
    image_model: str | None = None,
    dry_run: bool = True,
    max_retries: int = 2,
    check_existing_qa: bool = True,
    limit: int | None = None,
) -> dict[str, Any]:
    """自动扫描缺失素材、预估积分，并在非 dry-run 时驱动 Bridge 生成、落盘与自动质检。"""
    est = estimator or CreditEstimator.from_file()
    scan = scan_missing_assets(workspace_dir, check_existing_qa=check_existing_qa)

    allowed_kinds = {k.lower() for k in kinds}
    targets = [m for m in scan["missing_assets"] if m["kind"] in allowed_kinds]
    if limit is not None and limit > 0:
        targets = targets[:limit]

    # 构造积分预算项（未指定 image_model 时自动选最便宜 1 积分模型）
    chosen_image_model = image_model or est.get_cheapest_model("image")["name"]
    plan_items: list[dict[str, Any]] = []
    for item in targets:
        if item["kind"] == "image":
            plan_items.append({"kind": "image", "model": chosen_image_model, "count": 1, "label": item["label"]})
        elif item["kind"] == "audio":
            plan_items.append({"kind": "audio", "count": 1, "label": item["label"]})
        elif item["kind"] == "video":
            plan_items.append(
                {
                    "kind": "video",
                    "duration_seconds": float(item.get("duration_seconds", 5.0)),
                    "count": 1,
                    "label": item["label"],
                }
            )

    current_balance: int | None = None
    if client is not None and hasattr(client, "get_credits"):
        try:
            cr = client.get_credits()
            if isinstance(cr, dict) and cr.get("ok"):
                bal = (cr.get("result") or {}).get("credits")
                if isinstance(bal, (int, float)):
                    current_balance = int(bal)
        except Exception:
            pass

    budget = est.estimate_project_plan(plan_items, current_balance=current_balance)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "image_model": chosen_image_model,
            "scan": scan,
            "selected_count": len(targets),
            "targets": targets,
            "budget": budget,
            "generated": [],
            "failed": [],
            "skipped": [],
        }

    if client is None:
        raise ValueError("执行自动补全（dry_run=False）需要传入已连接的 BridgeClient 实例")

    from core.browser_bridge import save_bridge_assets

    generated: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for item in targets:
        kind = item["kind"]
        if kind == "video":
            skipped.append({**item, "skip_reason": "视频生成受硬锁保护，已跳过"})
            continue

        target_path = Path(item["target_path"])
        target_path.parent.mkdir(parents=True, exist_ok=True)
        last_err = ""
        last_qa: dict[str, Any] | None = None
        succeeded = False

        for attempt in range(1, max(1, int(max_retries)) + 1):
            attempt_dir = target_path.parent / f".autopilot_tmp_{item['id']}_a{attempt}"
            try:
                if kind == "image":
                    payload = {
                        "prompt": item["prompt"],
                        "task_type": "image",
                        "model": chosen_image_model,
                        "ratio": item.get("aspect_ratio") or "16:9",
                    }
                    resp = client.dispatch("generate_image", payload)
                elif kind == "audio":
                    payload = {
                        "prompt": item["prompt"],
                        "task_type": "audio",
                    }
                    resp = client.dispatch("generate_audio", payload)
                else:
                    last_err = f"不支持的补全类型: {kind}"
                    break

                if not isinstance(resp, dict) or not resp.get("ok"):
                    last_err = f"{resp.get('error', 'dispatch_failed')}: {resp.get('message', '')}" if isinstance(resp, dict) else str(resp)
                    continue

                result = resp.get("result") or {}
                assets = result.get("assets") or []
                urls = result.get("images") or result.get("audios") or result.get("urls") or []
                if not assets and urls:
                    dl = client.dispatch("download_assets", {"urls": urls})
                    if isinstance(dl, dict) and dl.get("ok"):
                        assets = (dl.get("result") or {}).get("assets") or []

                saveable = [a for a in assets if isinstance(a, dict) and (a.get("base64") or a.get("data"))]
                if not saveable:
                    last_err = "生成成功但未获取到可落盘的素材数据"
                    continue

                attempt_dir.mkdir(parents=True, exist_ok=True)
                saved_info = save_bridge_assets(saveable, attempt_dir)
                saved_list = [Path(p) for p in (saved_info.get("saved") or [])]
                if not saved_list:
                    last_err = "落盘失败（可能为重复素材或空数据）"
                    continue

                # 从多张返回中择优（按文件大小/分辨率最大，避免误选缩略图）
                saved_list.sort(key=lambda p: p.stat().st_size if p.exists() else 0, reverse=True)
                best_file = saved_list[0]

                qa = inspect_asset_quality(best_file)
                last_qa = qa
                if qa.get("ok"):
                    # 若目标扩展名与生成格式不一致，尽量保持目标路径（图片可用 Pillow 转格式）
                    final_path = target_path
                    if kind == "image" and best_file.suffix.lower() != target_path.suffix.lower() and Image is not None:
                        try:
                            with Image.open(best_file) as im:
                                im.save(final_path)
                        except Exception:
                            final_path = target_path.with_suffix(best_file.suffix)
                            os.replace(str(best_file), str(final_path))
                    else:
                        if best_file.suffix.lower() != target_path.suffix.lower():
                            final_path = target_path.with_suffix(best_file.suffix)
                        os.replace(str(best_file), str(final_path))

                    generated.append(
                        {
                            "id": item["id"],
                            "kind": kind,
                            "label": item["label"],
                            "path": str(final_path),
                            "attempt": attempt,
                            "qa": qa,
                        }
                    )
                    succeeded = True
                    break
                last_err = f"素材质检未通过: {'; '.join(qa.get('issues') or [])}"
            except Exception as exc:
                last_err = f"补全执行异常: {exc}"
            finally:
                if attempt_dir.exists():
                    shutil.rmtree(attempt_dir, ignore_errors=True)

        if not succeeded:
            failed.append(
                {
                    "id": item["id"],
                    "kind": kind,
                    "label": item["label"],
                    "target_path": str(target_path),
                    "error": last_err,
                    "last_qa": last_qa,
                }
            )

    return {
        "ok": len(failed) == 0,
        "dry_run": False,
        "image_model": chosen_image_model,
        "selected_count": len(targets),
        "budget": budget,
        "generated": generated,
        "failed": failed,
        "skipped": skipped,
    }
