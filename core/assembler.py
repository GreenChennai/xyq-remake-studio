"""Contact-sheet QA & clean master video assembly (NO hard-trimming, NO Jianying draft)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Optional

from .env_utils import find_ffmpeg, probe_media_duration, probe_media_info


def generate_contact_sheet(
    video_path: str | Path,
    out_image_path: str | Path,
    cols: int = 4,
    rows: int = 3,
    thumb_width: int = 320,
) -> Optional[Path]:
    """Generate a 12-frame (4x3) contact sheet for fast visual / VLM QA."""
    ffmpeg = find_ffmpeg()
    src = Path(video_path)
    if not ffmpeg or not src.exists():
        return None

    dur = probe_media_duration(src) or 6.0
    total_frames = cols * rows
    fps_val = max(0.1, total_frames / max(dur, 1.0))
    out = Path(out_image_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    vf = f"fps={fps_val:.4f},scale={thumb_width}:-1,tile={cols}x{rows}"
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(src),
        "-vf",
        vf,
        "-frames:v",
        "1",
        "-q:v",
        "3",
        str(out),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    if proc.returncode == 0 and out.exists():
        return out
    return None


def _probe_stream_durations(clip_path: Path) -> tuple[Optional[float], Optional[float]]:
    """Return (video_duration, audio_duration) in seconds via ffprobe."""
    info = probe_media_info(clip_path)
    if not info:
        return None, None
    v_dur = info.get("video_duration") if info.get("has_video") else None
    a_dur = info.get("audio_duration") if info.get("has_audio") else None
    return v_dur, a_dur


def _normalize_boundaries(
    n: int,
    transition_plan: Optional[list[dict[str, Any]]],
    xfade_duration: float,
    xfade_transition: str,
    no_xfade_after: Optional[set[int]],
) -> list[dict[str, Any]]:
    """Normalize either an explicit per-boundary plan or legacy global args."""
    skip = no_xfade_after or set()
    if transition_plan is not None:
        by_idx = {
            int(item.get("boundary_index", i)): item
            for i, item in enumerate(transition_plan)
        }
        boundaries: list[dict[str, Any]] = []
        for i in range(n - 1):
            item = by_idx.get(i) or {}
            kind = str(item.get("kind", "cut"))
            duration = float(item.get("duration") or 0.0)
            if kind == "xfade" and duration > 0:
                boundaries.append(
                    {
                        "kind": "xfade",
                        "xfade_name": str(item.get("xfade_name") or "fade"),
                        "duration": duration,
                    }
                )
            else:
                boundaries.append({"kind": "cut", "xfade_name": "", "duration": 0.0})
        return boundaries

    # Legacy path: global xfade on every boundary except no_xfade_after (1-based
    # boundary/shots numbering used by the legacy tests).
    boundaries = []
    for i in range(n - 1):
        if xfade_duration > 0 and (i + 1) not in skip:
            boundaries.append(
                {
                    "kind": "xfade",
                    "xfade_name": xfade_transition or "fade",
                    "duration": float(xfade_duration),
                }
            )
        else:
            boundaries.append({"kind": "cut", "xfade_name": "", "duration": 0.0})
    return boundaries


def assemble_master_video(
    clip_paths: list[Path],
    output_path: str | Path,
    normalize_lufs: Optional[float] = -16.0,
    xfade_duration: float = 0.0,
    xfade_transition: str = "fade",
    no_xfade_after: Optional[set[int]] = None,
    target_fps: int = 24,
    transition_plan: Optional[list[dict[str, Any]]] = None,
) -> Path:
    """
    Assemble verified shot clips into one clean master MP4.
    - Normalizes fps (24fps) & audio (48kHz stereo) and trims per-clip V/A strictly to
      min(video_dur, audio_dur) so Seedance's 38-62ms audio overhang never freezes tail frames.
    - Never hard-trims spoken dialogue.
    - When ``transition_plan`` is provided (built from storyboard transition strategies),
      each boundary is honoured individually: cut strategies stay exact hard cuts, while
      dissolve / fade_black / fade_white become per-boundary xfades (with audio acrossfade).
    - Clips without an audio stream get a synthesized silent stereo track instead of
      failing the filter graph.
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法合片。")

    valid_clips = [p.resolve() for p in clip_paths if p.exists()]
    if not valid_clips:
        raise ValueError("没有找到可合成的分镜视频片段。")

    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    # Probe exact per-clip aligned duration (min of video and audio streams)
    clip_durs: list[float] = []
    has_audio: list[bool] = []
    for clip in valid_clips:
        info = probe_media_info(clip)
        if info is not None and info.get("has_video") is False:
            raise RuntimeError(f"片段缺少视频流: {clip}")
        v_dur = info.get("video_duration") if info else None
        a_exists = bool(info and info.get("has_audio"))
        a_dur = info.get("audio_duration") if a_exists else None
        has_audio.append(bool(a_exists and a_dur))
        if v_dur is not None and a_dur is not None:
            aligned = min(v_dur, a_dur)
        else:
            aligned = v_dur or a_dur or probe_media_duration(clip) or 4.0
        # Trim 20ms safety margin only when audio overhung video, eliminating frozen tail frame
        clip_durs.append(max(0.5, round(aligned - 0.01, 3)))

    n = len(valid_clips)
    boundaries = _normalize_boundaries(
        n,
        transition_plan=transition_plan,
        xfade_duration=xfade_duration,
        xfade_transition=xfade_transition,
        no_xfade_after=no_xfade_after,
    )

    inputs: list[str] = []
    fc: list[str] = []
    for idx, (clip, dur) in enumerate(zip(valid_clips, clip_durs)):
        inputs.extend(["-i", str(clip)])
        fc.append(
            f"[{idx}:v:0]fps={target_fps},setsar=1,format=yuv420p,"
            f"trim=0:{dur:.3f},setpts=PTS-STARTPTS[v{idx}]"
        )
        if has_audio[idx]:
            a_chain = (
                f"[{idx}:a:0]aresample=48000,"
                "aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"atrim=0:{dur:.3f},asetpts=PTS-STARTPTS"
            )
        else:
            a_chain = (
                "anullsrc=r=48000:cl=stereo,"
                "aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"atrim=0:{dur:.3f},asetpts=PTS-STARTPTS"
            )
        if idx == 0:
            a_chain += ",afade=t=in:st=0:d=0.05"
        if idx == n - 1 and dur > 0.4:
            a_chain += f",afade=t=out:st={dur - 0.25:.3f}:d=0.25"
        fc.append(f"{a_chain}[a{idx}]")

    if n == 1:
        v_final, a_final = "v0", "a0"
    else:
        # Walk boundaries sequentially: accumulate xfade chains inside a segment,
        # flush the segment on every hard cut, then concat segments in order.
        cur_v, cur_a = "v0", "a0"
        cum = clip_durs[0]
        seg_v: list[str] = []
        seg_a: list[str] = []
        for i, boundary in enumerate(boundaries):
            if boundary["kind"] == "xfade" and boundary["duration"] > 0:
                tdur = min(
                    float(boundary["duration"]),
                    clip_durs[i] * 0.4,
                    clip_durs[i + 1] * 0.4,
                )
                if tdur <= 0:
                    seg_v.append(cur_v)
                    seg_a.append(cur_a)
                    cur_v, cur_a = f"v{i + 1}", f"a{i + 1}"
                    cum = clip_durs[i + 1]
                    continue
                offset = max(0.05, cum - tdur)
                nv, na = f"vx_{i}", f"ax_{i}"
                xf_name = boundary.get("xfade_name") or "fade"
                fc.append(
                    f"[{cur_v}][v{i + 1}]xfade=transition={xf_name}"
                    f":duration={tdur:.3f}:offset={offset:.3f}[{nv}]"
                )
                fc.append(
                    f"[{cur_a}][a{i + 1}]acrossfade=d={tdur:.3f}:c1=tri:c2=tri[{na}]"
                )
                cur_v, cur_a = nv, na
                cum = offset + clip_durs[i + 1]
            else:
                seg_v.append(cur_v)
                seg_a.append(cur_a)
                cur_v, cur_a = f"v{i + 1}", f"a{i + 1}"
                cum = clip_durs[i + 1]
        seg_v.append(cur_v)
        seg_a.append(cur_a)

        if len(seg_v) == 1:
            v_final, a_final = seg_v[0], seg_a[0]
        else:
            pairs = "".join(f"[{sv}][{sa}]" for sv, sa in zip(seg_v, seg_a))
            fc.append(f"{pairs}concat=n={len(seg_v)}:v=1:a=1[vout][aout]")
            v_final, a_final = "vout", "aout"

    if normalize_lufs is not None:
        fc.append(
            f"[{a_final}]loudnorm=I={normalize_lufs}:TP=-1.5:LRA=11[anorm]"
        )
        audio_map = "[anorm]"
    else:
        audio_map = f"[{a_final}]"

    cmd = [
        ffmpeg,
        "-y",
        *inputs,
        "-filter_complex",
        ";".join(fc),
        "-map",
        f"[{v_final}]",
        "-map",
        audio_map,
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(target_fps),
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-movflags",
        "+faststart",
        str(out),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg 合片失败:\n{proc.stderr[-1500:]}")
    return out
