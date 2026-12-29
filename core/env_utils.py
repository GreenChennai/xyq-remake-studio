"""Environment & binary discovery helpers for Windows/macOS/Linux."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
RUN_PY_PATH = REPO_ROOT / "run.py"
RUN_PY_CMD = str(RUN_PY_PATH)


def _env_dirs(var_name: str) -> list[Path]:
    raw = os.environ.get(var_name, "").strip()
    if not raw:
        return []
    return [Path(p) for p in raw.split(os.pathsep) if p.strip()]


def _search_candidates(names: list[str], extra_dirs: list[Path]) -> Optional[str]:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for d in extra_dirs:
        if not d.exists():
            continue
        for name in names:
            direct = d / name
            if direct.is_file():
                return str(direct)
            bin_sub = d / "bin" / name
            if bin_sub.is_file():
                return str(bin_sub)
        for name in names:
            for match in d.rglob(name):
                if match.is_file():
                    return str(match)
    return None


@lru_cache(maxsize=1)
def find_ffmpeg() -> Optional[str]:
    explicit = os.environ.get("XYQ_FFMPEG_PATH", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    extra = [
        *_env_dirs("XYQ_FFMPEG_DIR"),
        Path(r"C:\ffmpeg\bin"),
    ]
    return _search_candidates(["ffmpeg.exe", "ffmpeg"], extra)


@lru_cache(maxsize=1)
def find_ffprobe() -> Optional[str]:
    explicit = os.environ.get("XYQ_FFPROBE_PATH", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    extra = [
        *_env_dirs("XYQ_FFMPEG_DIR"),
        Path(r"C:\ffmpeg\bin"),
    ]
    return _search_candidates(["ffprobe.exe", "ffprobe"], extra)


def _resolve_native_pippit_exe(candidate: str | Path) -> str:
    """Prefer native Go .exe over Windows npm .cmd/.ps1 shims to avoid cmd.exe newline truncation."""
    p = Path(candidate)
    if p.suffix.lower() in (".cmd", ".bat", ".ps1"):
        for rel in (
            p.parent / "node_modules" / "@pippit-dev" / "cli" / "bin" / "pippit-tool-cli.exe",
            p.with_suffix(".exe"),
        ):
            if rel.is_file():
                return str(rel)
    return str(p)


@lru_cache(maxsize=8)
def find_pippit_cli(configured_cmd: str = "pippit-tool-cli") -> Optional[str]:
    explicit = os.environ.get("XYQ_PIPPIT_CLI", "").strip()
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return _resolve_native_pippit_exe(p)
        # Treat the env var as a command name/path hint as well.
        configured_cmd = explicit
    appdata = os.environ.get("APPDATA", "")
    userprofile = os.environ.get("USERPROFILE", "")
    extra = [
        *_env_dirs("XYQ_PIPPIT_CLI_DIR"),
    ]
    if appdata:
        extra.insert(0, Path(appdata) / "npm" / "node_modules" / "@pippit-dev" / "cli" / "bin")
        extra.append(Path(appdata) / "npm")
    if userprofile:
        extra.append(Path(userprofile) / ".pippit_tool_cli" / "bin")
        extra.append(Path(userprofile) / ".local" / "bin")
    # Check native .exe BEFORE .cmd/.ps1 shims on Windows
    names = [
        f"{configured_cmd}.exe",
        configured_cmd,
        f"{configured_cmd}.cmd",
        f"{configured_cmd}.ps1",
    ]
    found = _search_candidates(names, extra)
    if found:
        return _resolve_native_pippit_exe(found)
    return None


@lru_cache(maxsize=4)
def find_momentshift_cli(configured_path: str = "") -> Optional[str]:
    """Locate local MomentShift.exe (prefers skill-bundled vendor/momentshift/MomentShift.exe)."""
    for raw in (
        os.environ.get("XYQ_MOMENTSHIFT_CLI", "").strip(),
        (configured_path or "").strip(),
    ):
        if raw:
            p = Path(raw)
            if not p.is_absolute():
                p = REPO_ROOT / p
            if p.is_file():
                return str(p.resolve())
    bundled = REPO_ROOT / "vendor" / "momentshift" / "MomentShift.exe"
    if bundled.is_file():
        return str(bundled.resolve())
    extra = [
        *_env_dirs("XYQ_MOMENTSHIFT_DIR"),
        REPO_ROOT / "vendor" / "momentshift",
    ]
    return _search_candidates(["MomentShift.exe", "momentshift.exe", "momentshift"], extra)


def resolve_momentshift_base_dir(cli_path: str | Path, configured_base_dir: str = "") -> str:
    """Resolve MomentShift --base-dir so MomentShift.exe finds tools/funasr/ and config.json."""
    if configured_base_dir:
        cp = Path(configured_base_dir)
        if not cp.is_absolute():
            cp = REPO_ROOT / cp
        if cp.is_dir():
            return str(cp.resolve())
    p = Path(cli_path).resolve()
    parent = p.parent
    if parent.name.lower() == "dist" and (parent.parent / "tools").exists():
        return str(parent.parent)
    return str(parent)



def probe_media_duration(file_path: str | Path) -> Optional[float]:
    """Return media duration in seconds using ffprobe, or None if unavailable."""
    ffprobe = find_ffprobe()
    if not ffprobe or not Path(file_path).exists():
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return float(proc.stdout.strip())
    except Exception:
        return None
    return None


def probe_media_info(file_path: str | Path) -> Optional[dict]:
    """Probe container & stream details via ffprobe JSON (zero side effects)."""
    ffprobe = find_ffprobe()
    path = Path(file_path)
    if not ffprobe or not path.exists():
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        raw = json.loads(proc.stdout)
    except Exception:
        return None

    streams = raw.get("streams") or []
    fmt = raw.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    def _f(value: object) -> Optional[float]:
        try:
            if value is None or value == "":
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    def _rate(value: object) -> Optional[float]:
        try:
            if not value:
                return None
            rate = float(Fraction(str(value)))
            return round(rate, 3) if rate > 0 else None
        except (ValueError, ZeroDivisionError):
            return None

    def _int_or_none(value: object) -> Optional[int]:
        try:
            return int(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None

    fmt_dur = _f(fmt.get("duration"))
    v_dur = _f(video.get("duration")) if video else None
    a_dur = _f(audio.get("duration")) if audio else None
    try:
        size_bytes = int(fmt.get("size") or path.stat().st_size)
    except (TypeError, ValueError, OSError):
        size_bytes = path.stat().st_size if path.exists() else 0

    return {
        "path": str(path),
        "format": fmt.get("format_name", ""),
        "duration": fmt_dur,
        "size_bytes": size_bytes,
        "has_video": video is not None,
        "video_codec": (video or {}).get("codec_name", ""),
        "width": _int_or_none((video or {}).get("width")),
        "height": _int_or_none((video or {}).get("height")),
        "fps": _rate((video or {}).get("avg_frame_rate")) or _rate((video or {}).get("r_frame_rate")),
        "video_duration": v_dur if v_dur is not None else fmt_dur,
        "has_audio": audio is not None,
        "audio_codec": (audio or {}).get("codec_name", ""),
        "sample_rate": _f((audio or {}).get("sample_rate")),
        "channels": (audio or {}).get("channels"),
        "audio_duration": a_dur if a_dur is not None else (fmt_dur if audio else None),
    }
