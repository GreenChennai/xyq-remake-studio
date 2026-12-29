"""Local MomentShift (FunASR / OneAsr) CLI wrapper for reference breakdown & clip dialogue QA."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .env_utils import (
    REPO_ROOT,
    find_ffmpeg,
    find_momentshift_cli,
    probe_media_duration,
    resolve_momentshift_base_dir,
)

# Curated catalog mirror from MomentShift internal/asr/catalog.go
MOMENTSHIFT_ASR_MODELS: list[dict[str, str]] = [
    {
        "id": "paraformer-large",
        "family": "FunASR",
        "size": "238 MB",
        "scene": "中文短剧首选：纯 CPU 极速、支持热词，反解/质检默认推荐",
    },
    {
        "id": "sensevoice-small",
        "family": "FunASR",
        "size": "241 MB",
        "scene": "中/粤/英/日/韩 5 语 + 自动标点 + 情绪与事件标注（纯 CPU）",
    },
    {
        "id": "paraformer-large-fp32",
        "family": "FunASR",
        "size": "884 MB",
        "scene": "中文全精度版本，精度高于 INT8，适合易混同音字精细复核（需 ≥4GB 内存）",
    },
    {
        "id": "cohere-transcribe-2.0-nano",
        "family": "Cohere",
        "size": "915 MB",
        "scene": "14 语种 + 10ms 原生词级时间戳，适合直接出精细 SRT/VTT 时间轴",
    },
    {
        "id": "qwen3-asr-0.6b",
        "family": "Qwen3-ASR",
        "size": "1.64 GB",
        "scene": "30 语种（含粤语/方言）+ 热词增强",
    },
    {
        "id": "qwen3-asr-1.7b",
        "family": "Qwen3-ASR",
        "size": "4.19 GB",
        "scene": "GPU 旗舰（需 CUDA ≥6GB 显存），中文与粤语准确率极高",
    },
    {
        "id": "whisper-large-v3-turbo",
        "family": "Whisper",
        "size": "809 MB",
        "scene": "99 语种通用模型（推荐 NVIDIA CUDA）",
    },
]

_PUNCT_RE = re.compile(r"[\s，。！？、；：“”‘’（）()【】\[\]《》—…,.!?;:'\"·~`@#$%^&*_+=<>|/\\-]+")


def _normalize_zh_text(text: str) -> str:
    return _PUNCT_RE.sub("", (text or "").strip().lower())


def _parse_json_payload(stdout: str) -> dict[str, Any]:
    raw = (stdout or "").lstrip("\ufeff").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        # MomentShift may emit multiple lines if warnings appear; grab last JSON object
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(raw[start : end + 1])
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}
    return {}


def list_asr_models(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Query MomentShift CLI for available and locally installed ASR models."""
    acfg = (config or {}).get("asr", {})
    cli = find_momentshift_cli(acfg.get("momentshift_path", ""))
    if not cli:
        return {
            "ok": False,
            "error": "未找到 MomentShift.exe，请确认 vendor/momentshift/MomentShift.exe 存在或设置 XYQ_MOMENTSHIFT_CLI。",
            "models": [],
        }
    base_dir = resolve_momentshift_base_dir(cli, acfg.get("base_dir", ""))
    cmd = [cli, "--base-dir", base_dir, "models", "--type", "asr", "--json"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {
            "ok": False,
            "cli": cli,
            "base_dir": base_dir,
            "command": cmd,
            "error": f"无法查询 MomentShift 模型列表: {exc}",
            "stderr": "",
        }
    data = _parse_json_payload(proc.stdout)
    return {
        "ok": proc.returncode == 0,
        "cli": cli,
        "base_dir": base_dir,
        "command": cmd,
        "returncode": proc.returncode,
        "data": data,
        "stderr": proc.stderr.strip(),
    }


def transcribe_media(
    media_path: str | Path,
    output_base: str | Path,
    *,
    config: dict[str, Any] | None = None,
    model: str | None = None,
    formats: list[str] | None = None,
    lang: str | None = None,
    hotwords: str | None = None,
    vad_refine: bool | None = None,
    structured: bool | None = None,
    punc: bool | None = None,
    emotion: bool | None = None,
    segment_sec: int | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    """Run MomentShift CLI `asr` on an audio/video file and return parsed transcript + outputs."""
    src = Path(media_path)
    if not src.is_file():
        return {"ok": False, "error": f"音视频文件不存在: {src}", "text": "", "segments": []}

    acfg = (config or {}).get("asr", {})
    cli = find_momentshift_cli(acfg.get("momentshift_path", ""))
    if not cli:
        return {
            "ok": False,
            "error": "未找到 MomentShift.exe（默认路径 vendor/momentshift/MomentShift.exe），请检查安装或设置 XYQ_MOMENTSHIFT_CLI。",
            "text": "",
            "segments": [],
        }

    base_dir = resolve_momentshift_base_dir(cli, acfg.get("base_dir", ""))
    use_model = (model or acfg.get("default_model") or "paraformer-large").strip()
    use_formats = formats or acfg.get("formats") or ["txt", "srt", "json"]
    if isinstance(use_formats, str):
        use_formats = [x.strip() for x in use_formats.split(",") if x.strip()]
    use_lang = (lang or acfg.get("lang") or "auto").strip()
    use_vad = bool(acfg.get("vad_refine", True) if vad_refine is None else vad_refine)
    use_structured = bool(acfg.get("structured", False) if structured is None else structured)
    use_punc = bool(acfg.get("punc", True) if punc is None else punc)
    use_emotion = bool(acfg.get("emotion", False) if emotion is None else emotion)
    use_seg_sec = int(acfg.get("segment_sec", 180) if segment_sec is None else segment_sec)
    use_hotwords = (hotwords if hotwords is not None else acfg.get("hotwords", "")) or ""

    out_path = Path(output_base)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not out_path.suffix:
        out_path = out_path.with_suffix(f".{use_formats[0]}")

    cmd = [
        cli,
        "--base-dir",
        base_dir,
        "asr",
        "--model",
        use_model,
        "--lang",
        use_lang,
        "--formats",
        ",".join(use_formats),
        "--segment-sec",
        str(use_seg_sec),
        "-o",
        str(out_path),
    ]
    if use_vad:
        cmd.append("--vad-refine")
    if use_structured:
        cmd.append("--structured")
    if use_punc:
        cmd.append("--punc")
    if use_emotion:
        cmd.append("--emotion")
    if use_hotwords.strip():
        cmd.extend(["--hotwords", use_hotwords.strip()])
    cmd.extend(["--json", str(src)])

    run_env = os.environ.copy()
    ffmpeg_bin = find_ffmpeg()
    if ffmpeg_bin:
        ff_dir = str(Path(ffmpeg_bin).parent)
        cur_path = run_env.get("PATH", "")
        if ff_dir.lower() not in cur_path.lower():
            run_env["PATH"] = f"{ff_dir}{os.pathsep}{cur_path}" if cur_path else ff_dir

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=run_env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": f"MomentShift ASR 执行超时（>{timeout}s）",
            "command": cmd,
            "text": "",
            "segments": [],
        }
    except OSError as exc:
        return {
            "ok": False,
            "error": f"无法启动 MomentShift.exe: {exc}",
            "command": cmd,
            "text": "",
            "segments": [],
        }

    payload = _parse_json_payload(proc.stdout)
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    results = data.get("results", []) if isinstance(data, dict) else []
    item = results[0] if results and isinstance(results[0], dict) else {}

    output_paths: list[str] = list(item.get("output_paths") or [])
    text: str = str(item.get("text") or "").strip()
    segments: list[dict[str, Any]] = []

    # Read exported .json if available to retrieve timestamped segments
    json_candidate = out_path.with_suffix(".json")
    for p_str in output_paths:
        if p_str.lower().endswith(".json") and Path(p_str).is_file():
            json_candidate = Path(p_str)
            break
    if json_candidate.is_file():
        try:
            jdata = json.loads(json_candidate.read_text(encoding="utf-8"))
            if not text:
                text = str(jdata.get("text") or "").strip()
            if isinstance(jdata.get("segments"), list):
                segments = jdata["segments"]
        except (OSError, json.JSONDecodeError):
            pass

    if not text:
        txt_candidate = out_path.with_suffix(".txt")
        if txt_candidate.is_file():
            text = txt_candidate.read_text(encoding="utf-8", errors="replace").strip()

    ok = proc.returncode == 0 and bool(item.get("ok", True))
    err_msg = ""
    if not ok:
        err_msg = (
            str(item.get("error") or "")
            or str(payload.get("error", {}).get("message", "") if isinstance(payload.get("error"), dict) else "")
            or proc.stderr.strip()
            or proc.stdout.strip()
            or f"MomentShift ASR 退出码 {proc.returncode}"
        )

    return {
        "ok": ok,
        "cli": cli,
        "base_dir": base_dir,
        "model": use_model,
        "command": cmd,
        "text": text,
        "segments": segments,
        "output_paths": output_paths,
        "duration_ms": item.get("duration_ms"),
        "error": err_msg,
    }


def _resolve_sherpa_onnx_offline(config: dict[str, Any] | None = None) -> tuple[str | None, Path]:
    """Locate the bundled sherpa-onnx-offline binary and its MomentShift base dir."""
    acfg = (config or {}).get("asr", {}) or {}
    base_raw = str(acfg.get("base_dir") or "vendor/momentshift").strip()
    base = Path(base_raw)
    if not base.is_absolute():
        base = REPO_ROOT / base
    explicit = os.environ.get("XYQ_SHERPA_ONNX_EXE", "").strip() or str(
        acfg.get("sherpa_onnx_exe") or acfg.get("sherpa_onnx_path") or ""
    ).strip()
    if explicit:
        ep = Path(explicit)
        if not ep.is_absolute():
            ep = REPO_ROOT / ep
        return (str(ep.resolve()) if ep.is_file() else None), base

    candidates = [
        base / "tools" / "sherpa-onnx-offline" / "sherpa-onnx-offline.exe",
        REPO_ROOT / "vendor" / "momentshift" / "tools" / "sherpa-onnx-offline" / "sherpa-onnx-offline.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand.resolve()), base
    return None, base


def _resolve_sherpa_paraformer_model(base: Path, model: str) -> tuple[Path | None, Path | None]:
    """Resolve paraformer ONNX + tokens.txt for sherpa-onnx-offline."""
    name = (model or "paraformer-large").strip()
    if "paraformer" not in name.lower():
        return None, None
    mdir = base / "tools" / "funasr" / name
    tokens = mdir / "tokens.txt"
    onnx_candidates = [
        mdir / "model_quant.onnx",
        mdir / "model.onnx",
        mdir / "model.int8.onnx",
    ]
    onnx = next((p for p in onnx_candidates if p.is_file()), None)
    if onnx is None or not tokens.is_file():
        return None, None
    return onnx.resolve(), tokens.resolve()


def build_word_timestamps_from_sherpa(
    payload: dict[str, Any],
    *,
    audio_duration_sec: float = 0.0,
    pause_threshold_sec: float = 0.45,
) -> dict[str, Any]:
    """Build per-token timing and pause-clustered utterances from sherpa-onnx JSON output."""
    raw_tokens = payload.get("tokens") if isinstance(payload, dict) else None
    raw_ts = payload.get("timestamps") if isinstance(payload, dict) else None
    tokens_in = list(raw_tokens) if isinstance(raw_tokens, (list, tuple)) else []
    ts_in = list(raw_ts) if isinstance(raw_ts, (list, tuple)) else []
    count = min(len(tokens_in), len(ts_in))

    tokens: list[dict[str, Any]] = []
    for i in range(count):
        try:
            start = float(ts_in[i])
        except (TypeError, ValueError):
            continue
        tok = str(tokens_in[i]).strip()
        if not tok:
            continue
        if i + 1 < count:
            try:
                nxt = float(ts_in[i + 1])
            except (TypeError, ValueError):
                nxt = start + 0.25
            # 其余字持续到下一字起始，但封顶 +0.25s；下一字异常不递增时按 0.25s 处理。
            dur = nxt - start
            if dur <= 0:
                dur = 0.25
            end = start + min(dur, 0.25)
        else:
            # 末字默认持续 0.22s。
            end = start + 0.22
        tokens.append(
            {
                "token": tok,
                "start_sec": round(start, 3),
                "end_sec": round(end, 3),
            }
        )

    # Cluster tokens into utterances whenever the inter-token pause reaches threshold.
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    threshold = max(0.0, float(pause_threshold_sec))
    for item in tokens:
        if current:
            gap = item["start_sec"] - current[-1]["end_sec"]
            if gap + 1e-9 >= threshold:
                groups.append(current)
                current = []
        current.append(item)
    if current:
        groups.append(current)

    utterances: list[dict[str, Any]] = []
    for group in groups:
        start_sec = float(group[0]["start_sec"])
        end_sec = float(group[-1]["end_sec"])
        text = "".join(str(t["token"]) for t in group)
        char_count = sum(1 for ch in text if not ch.isspace())
        utterances.append(
            {
                "start_sec": round(start_sec, 3),
                "end_sec": round(end_sec, 3),
                "duration_sec": round(max(0.0, end_sec - start_sec), 3),
                "gap_after_sec": 0.0,
                "text": text,
                "char_count": char_count,
            }
        )
    for idx, utt in enumerate(utterances):
        if idx + 1 < len(utterances):
            gap = float(utterances[idx + 1]["start_sec"]) - float(utt["end_sec"])
        elif audio_duration_sec > 0:
            gap = float(audio_duration_sec) - float(utt["end_sec"])
        else:
            gap = 0.0
        utt["gap_after_sec"] = round(max(0.0, gap), 3)

    full_text = str(payload.get("text") or "").strip() if isinstance(payload, dict) else ""
    if not full_text:
        full_text = "".join(str(t["token"]) for t in tokens)
    return {"tokens": tokens, "utterances": utterances, "full_text": full_text}


def _fallback_transcribe_from_segments(
    src: Path,
    *,
    config: dict[str, Any] | None,
    model: str,
    timeout: int,
) -> dict[str, Any]:
    """Graceful fallback: use MomentShift segment-level timestamps when sherpa-onnx is unavailable."""
    with tempfile.TemporaryDirectory(prefix="xyq_asr_fallback_") as tmp:
        out_base = Path(tmp) / f"{src.stem}_transcript.txt"
        res = transcribe_media(src, out_base, config=config, model=model, timeout=timeout)

    utterances: list[dict[str, Any]] = []
    tokens: list[dict[str, Any]] = []

    def _num(seg: dict[str, Any], *keys: str) -> float | None:
        for key in keys:
            if seg.get(key) is None:
                continue
            try:
                val = float(seg[key])
            except (TypeError, ValueError):
                continue
            if key.endswith("_ms") or key.endswith("Ms"):
                val /= 1000.0
            return val
        return None

    for seg in res.get("segments") or []:
        if not isinstance(seg, dict):
            continue
        st = _num(seg, "start_sec", "start", "start_time", "begin", "start_ms")
        en = _num(seg, "end_sec", "end", "end_time", "stop", "end_ms")
        text = str(seg.get("text") or seg.get("sentence") or "").strip()
        if st is None:
            continue
        if en is None or en <= st:
            en = st + max(0.2, 0.2 * max(1, len(text)))
        utterances.append(
            {
                "start_sec": round(st, 3),
                "end_sec": round(en, 3),
                "duration_sec": round(max(0.0, en - st), 3),
                "gap_after_sec": 0.0,
                "text": text,
                "char_count": sum(1 for ch in text if not ch.isspace()),
            }
        )
        chars = [ch for ch in text if not ch.isspace()]
        if chars:
            step = (en - st) / len(chars)
            for i, ch in enumerate(chars):
                cs = st + i * step
                ce = cs + min(step, 0.25)
                tokens.append(
                    {"token": ch, "start_sec": round(cs, 3), "end_sec": round(ce, 3)}
                )

    utterances.sort(key=lambda u: u["start_sec"])
    audio_dur = probe_media_duration(src) or 0.0
    for idx, utt in enumerate(utterances):
        if idx + 1 < len(utterances):
            gap = float(utterances[idx + 1]["start_sec"]) - float(utt["end_sec"])
        elif audio_dur > 0:
            gap = float(audio_dur) - float(utt["end_sec"])
        else:
            gap = 0.0
        utt["gap_after_sec"] = round(max(0.0, gap), 3)

    full_text = str(res.get("text") or "").strip()
    if not full_text:
        full_text = "".join(u["text"] for u in utterances)
    return {
        "ok": bool(res.get("ok")),
        "engine": "momentshift-segments",
        "model": model,
        "media_path": str(src),
        "full_text": full_text,
        "tokens": tokens,
        "utterances": utterances,
        "audio_duration_sec": round(float(audio_dur), 3),
        "pause_threshold_sec": None,
        "command": res.get("command", []),
        "error": str(res.get("error") or ""),
        "fallback": True,
    }


def transcribe_with_word_timestamps(
    media_path: str | Path,
    *,
    config: dict[str, Any] | None = None,
    model: str = "paraformer-large",
    pause_threshold_sec: float = 0.45,
    timeout: int = 180,
) -> dict[str, Any]:
    """Transcribe media with local FunASR/sherpa-onnx word timestamps, then cluster into utterances."""
    src = Path(media_path)
    if not src.is_file():
        return {
            "ok": False,
            "engine": "sherpa-onnx-offline",
            "model": model,
            "media_path": str(src),
            "full_text": "",
            "tokens": [],
            "utterances": [],
            "audio_duration_sec": 0.0,
            "error": f"音视频文件不存在: {src}",
        }

    exe, base_dir = _resolve_sherpa_onnx_offline(config)
    model_onnx: Path | None = None
    tokens_txt: Path | None = None
    if exe:
        model_onnx, tokens_txt = _resolve_sherpa_paraformer_model(base_dir, model)
    if not exe or model_onnx is None or tokens_txt is None:
        fb = _fallback_transcribe_from_segments(src, config=config, model=model, timeout=timeout)
        if not exe:
            fb["fallback_reason"] = "sherpa-onnx-offline.exe 不存在，已回退 MomentShift 段落级时间戳"
        elif "paraformer" not in (model or "").lower():
            fb["fallback_reason"] = f"模型 {model} 非 paraformer，已回退 MomentShift 段落级时间戳"
        else:
            fb["fallback_reason"] = f"未找到 {model} 的 paraformer ONNX/tokens.txt，已回退 MomentShift 段落级时间戳"
        return fb

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return {
            "ok": False,
            "engine": "sherpa-onnx-offline",
            "model": model,
            "media_path": str(src),
            "full_text": "",
            "tokens": [],
            "utterances": [],
            "audio_duration_sec": 0.0,
            "error": "未找到 ffmpeg，无法转换 16kHz 单声道 WAV。",
        }

    with tempfile.TemporaryDirectory(prefix="xyq_asr_wav_") as tmp:
        wav_path = str(Path(tmp) / f"{src.stem}_16k.wav")
        conv_cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(src),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-sample_fmt",
            "s16",
            wav_path,
        ]
        try:
            conv = subprocess.run(
                conv_cmd,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                "ok": False,
                "engine": "sherpa-onnx-offline",
                "model": model,
                "media_path": str(src),
                "full_text": "",
                "tokens": [],
                "utterances": [],
                "audio_duration_sec": 0.0,
                "error": f"FFmpeg 转换 16kHz WAV 失败: {exc}",
            }
        if conv.returncode != 0 or not Path(wav_path).is_file():
            conv_err = conv.stderr.decode("utf-8", "replace") if isinstance(conv.stderr, bytes) else str(conv.stderr or "")
            return {
                "ok": False,
                "engine": "sherpa-onnx-offline",
                "model": model,
                "media_path": str(src),
                "full_text": "",
                "tokens": [],
                "utterances": [],
                "audio_duration_sec": 0.0,
                "error": f"FFmpeg 转换 16kHz WAV 失败（退出码 {conv.returncode}）: {conv_err.strip()[-300:]}",
            }

        cmd = [
            exe,
            f"--paraformer={model_onnx}",
            f"--tokens={tokens_txt}",
            wav_path,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout,
                cwd=str(Path(exe).parent),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "engine": "sherpa-onnx-offline",
                "model": model,
                "media_path": str(src),
                "full_text": "",
                "tokens": [],
                "utterances": [],
                "audio_duration_sec": 0.0,
                "command": cmd,
                "error": f"sherpa-onnx-offline 执行超时（>{timeout}s）",
            }
        except OSError as exc:
            return {
                "ok": False,
                "engine": "sherpa-onnx-offline",
                "model": model,
                "media_path": str(src),
                "full_text": "",
                "tokens": [],
                "utterances": [],
                "audio_duration_sec": 0.0,
                "command": cmd,
                "error": f"无法启动 sherpa-onnx-offline.exe: {exc}",
            }

    stdout = proc.stdout.decode("utf-8", "replace") if isinstance(proc.stdout, bytes) else str(proc.stdout or "")
    stderr = proc.stderr.decode("utf-8", "replace") if isinstance(proc.stderr, bytes) else str(proc.stderr or "")
    audio_dur = probe_media_duration(src) or 0.0
    if proc.returncode != 0:
        return {
            "ok": False,
            "engine": "sherpa-onnx-offline",
            "model": model,
            "media_path": str(src),
            "full_text": "",
            "tokens": [],
            "utterances": [],
            "audio_duration_sec": round(float(audio_dur), 3),
            "command": cmd,
            "stdout": stdout.strip()[-500:],
            "stderr": stderr.strip()[-500:],
            "error": f"sherpa-onnx-offline 退出码 {proc.returncode}: {stderr.strip()[-300:]}",
        }
    payload = _parse_json_payload(stdout)
    if not payload:
        return {
            "ok": False,
            "engine": "sherpa-onnx-offline",
            "model": model,
            "media_path": str(src),
            "full_text": "",
            "tokens": [],
            "utterances": [],
            "audio_duration_sec": round(float(audio_dur), 3),
            "command": cmd,
            "stdout": stdout.strip()[-500:],
            "stderr": stderr.strip()[-500:],
            "error": "sherpa-onnx-offline 未输出合法 JSON 结果",
        }

    parsed = build_word_timestamps_from_sherpa(
        payload,
        audio_duration_sec=audio_dur,
        pause_threshold_sec=pause_threshold_sec,
    )
    return {
        "ok": True,
        "engine": "sherpa-onnx-offline",
        "model": model,
        "media_path": str(src),
        "full_text": parsed["full_text"],
        "tokens": parsed["tokens"],
        "utterances": parsed["utterances"],
        "audio_duration_sec": round(float(audio_dur), 3),
        "pause_threshold_sec": pause_threshold_sec,
        "command": cmd,
        "error": "",
    }


def compare_transcript_to_expected(
    recognized_text: str,
    expected_lines: list[str],
) -> dict[str, Any]:
    """Compare ASR recognized text against expected Table-4 verbatim dialogue lines."""
    expected_joined = "".join(line.strip() for line in expected_lines if line and line.strip())
    norm_exp = _normalize_zh_text(expected_joined)
    norm_rec = _normalize_zh_text(recognized_text)

    if not norm_exp:
        if not norm_rec:
            return {
                "status": "PASS",
                "similarity": 1.0,
                "expected": "",
                "recognized": recognized_text.strip(),
                "detail": "本镜无台词，ASR 未检出多余人声/旁白。",
            }
        return {
            "status": "WARN",
            "similarity": 0.0,
            "expected": "",
            "recognized": recognized_text.strip(),
            "detail": f"本镜设定无台词，但 ASR 检出语音：「{recognized_text.strip()[:80]}」，请核查是否出现多余旁白。",
        }

    if not norm_rec:
        return {
            "status": "FAIL",
            "similarity": 0.0,
            "expected": expected_joined,
            "recognized": "",
            "detail": f"预期台词共 {len(norm_exp)} 字，但 ASR 未识别出任何有效人声（可能静音、吞字或音频异常）。",
        }

    ratio = SequenceMatcher(None, norm_exp, norm_rec).ratio()
    len_ratio = len(norm_rec) / max(1, len(norm_exp))

    repetition_suspect = len_ratio >= 1.35
    truncation_suspect = len_ratio <= 0.65

    if ratio >= 0.80 and not repetition_suspect and not truncation_suspect:
        status = "PASS"
        verdict = f"台词吻合度 {ratio:.0%}（预期 {len(norm_exp)} 字 / 识别 {len(norm_rec)} 字）"
    elif ratio >= 0.55:
        status = "WARN"
        flags = []
        if repetition_suspect:
            flags.append("疑似复读/多字")
        if truncation_suspect:
            flags.append("疑似吞字/截断")
        hint = f"（{'、'.join(flags)}）" if flags else "（存在同音字或局部偏差，建议人工复听）"
        verdict = f"台词吻合度 {ratio:.0%}（预期 {len(norm_exp)} 字 / 识别 {len(norm_rec)} 字）{hint}"
    else:
        status = "FAIL"
        verdict = (
            f"台词严重偏离：吻合度仅 {ratio:.0%}（预期 {len(norm_exp)} 字 / 识别 {len(norm_rec)} 字），"
            "疑似错词、漏句、复读或说话人串台，建议 reject-clip 重抽。"
        )

    return {
        "status": status,
        "similarity": round(ratio, 3),
        "expected": expected_joined,
        "recognized": recognized_text.strip(),
        "detail": verdict,
    }
