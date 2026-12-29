"""ASR word-timestamp driven adaptive 1.1x duration engine for xyq-remake-studio."""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .asr_client import transcribe_with_word_timestamps
from .env_utils import REPO_ROOT

DEAD_AIR_RATIO_THRESHOLD = 0.25


@dataclass
class ShotTimingAnalysis:
    """Per-shot timing breakdown derived from ASR utterances and original shot range."""

    shot_id: int
    orig_start_sec: float
    orig_end_sec: float
    orig_shot_dur: float
    current_duration_sec: float
    speech_start_sec: float = 0.0
    speech_end_sec: float = 0.0
    speech_span_sec: float = 0.0
    speech_active_dur_sec: float = 0.0
    internal_pause_sec: float = 0.0
    leading_silence_sec: float = 0.0
    trailing_silence_sec: float = 0.0
    effective_orig_dur_sec: float = 0.0
    recommended_duration_sec: int = 0
    recommended_time_beats: list[str] = field(default_factory=list)
    trailing_dead_air_sec: float = 0.0
    trailing_dead_air_ratio: float = 0.0
    dead_air_risk: bool = False
    utterance_count: int = 0
    text: str = ""
    multiplier: float = 1.1


@dataclass
class ProjectTimingReport:
    """Full-project timing calibration report."""

    multiplier: float = 1.1
    shots: list[ShotTimingAnalysis] = field(default_factory=list)
    total_orig_sec: float = 0.0
    total_current_sec: int = 0
    total_recommended_sec: int = 0
    dead_air_risk_shots: list[int] = field(default_factory=list)
    asr_engine: str = ""
    utterance_count: int = 0
    applied: bool = False
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_time_range(text: str) -> tuple[float, float] | None:
    """Parse orig_time_range like ``00.00s-06.07s`` / ``0:00-0:06`` / ``0:06.5-1:02.3``."""
    raw = (text or "").strip()
    if not raw:
        return None
    parts = [
        p.strip()
        for p in re.split(r"\s*(?:-|–|—|~|～|至|到)\s*", raw)
        if p.strip()
    ]
    if len(parts) != 2:
        return None

    def _parse_ts(token: str) -> float:
        t = token.strip().lower()
        t = re.sub(r"(seconds?|sec|s|秒)$", "", t).strip()
        if ":" in t:
            pieces = t.split(":")
            total = 0.0
            for piece in pieces:
                total = total * 60.0 + float(piece)
            return total
        return float(t)

    try:
        start = _parse_ts(parts[0])
        end = _parse_ts(parts[1])
    except (TypeError, ValueError):
        return None
    if end <= start:
        return None
    return (start, end)


def _normalize_range(raw: Any, idx: int) -> tuple[int, float, float, float]:
    if isinstance(raw, dict):
        sid = int(raw.get("shot_id", idx + 1))
        start = raw.get("orig_start_sec", raw.get("orig_start", raw.get("start_sec", raw.get("start"))))
        end = raw.get("orig_end_sec", raw.get("orig_end", raw.get("end_sec", raw.get("end"))))
        cur = raw.get("current_duration_sec", raw.get("duration_sec", raw.get("current_duration", 0)))
    elif isinstance(raw, (tuple, list)):
        sid = int(raw[0])
        start = raw[1]
        end = raw[2]
        cur = raw[3] if len(raw) > 3 else 0
    else:
        sid = int(getattr(raw, "shot_id", idx + 1))
        start = getattr(raw, "orig_start_sec", getattr(raw, "start_sec", None))
        end = getattr(raw, "orig_end_sec", getattr(raw, "end_sec", None))
        cur = getattr(raw, "current_duration_sec", getattr(raw, "duration_sec", 0))
    if start is None or end is None:
        raise ValueError(f"shot_ranges[{idx}] 缺少起止时间")
    return sid, float(start), float(end), float(cur or 0)


def _normalize_utterance(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        start = raw.get("start_sec", raw.get("start", raw.get("begin")))
        end = raw.get("end_sec", raw.get("end", raw.get("stop")))
        text = str(raw.get("text") or "").strip()
    else:
        start = getattr(raw, "start_sec", None)
        end = getattr(raw, "end_sec", None)
        text = str(getattr(raw, "text", "") or "").strip()
    if start is None or end is None:
        return None
    try:
        st = float(start)
        en = float(end)
    except (TypeError, ValueError):
        return None
    if en < st:
        st, en = en, st
    return {"start_sec": st, "end_sec": en, "text": text}


def _build_time_beats(
    *,
    shot_utterances: list[dict[str, Any]],
    speech_start: float,
    speech_end: float,
    lead_pad: float,
    trail_pad: float,
    recommended_duration_sec: int,
    multiplier: float,
    orig_shot_dur: float,
    max_silent_shot_sec: float,
) -> list[str]:
    if not shot_utterances:
        rec = int(recommended_duration_sec)
        return [
            f"0-{rec}s：纯动作/空镜表演（原片 {orig_shot_dur:.1f}s 无台词，单镜建议上限 {max_silent_shot_sec:g}s）"
        ]

    eff_base = speech_start - lead_pad
    scale = multiplier

    def _rel(t: float) -> float:
        return max(0.0, (float(t) - eff_base) * scale)

    beats: list[str] = []
    cursor = 0.0
    if lead_pad > 0.05:
        lead_end = round(lead_pad * scale, 2)
        if lead_end > cursor + 0.02:
            beats.append(f"{cursor:.1f}-{lead_end:.1f}s：起幅静默/动作进入")
            cursor = lead_end
    elif _rel(speech_start) > 0.05:
        s0 = round(_rel(speech_start), 2)
        beats.append(f"0.0-{s0:.1f}s：起幅静默")
        cursor = s0

    for i, utt in enumerate(shot_utterances):
        us = max(cursor, round(_rel(utt["start_sec"]), 2))
        ue = max(us + 0.05, round(_rel(utt["end_sec"]), 2))
        label = utt["text"] or f"台词片段 {i + 1}"
        beats.append(f"{us:.1f}-{ue:.1f}s：台词「{label}」")
        cursor = ue
        if i + 1 < len(shot_utterances):
            gap_start = max(cursor, round(_rel(utt["end_sec"]), 2))
            gap_end = round(_rel(shot_utterances[i + 1]["start_sec"]), 2)
            if gap_end - gap_start > 0.02:
                beats.append(f"{gap_start:.1f}-{gap_end:.1f}s：句间停顿气口")
                cursor = gap_end

    trail_end = round(_rel(speech_end + trail_pad), 2)
    if trail_end - cursor > 0.02:
        beats.append(f"{cursor:.1f}-{trail_end:.1f}s：尾端收势/落幅垫音")
        cursor = trail_end

    rec = int(recommended_duration_sec)
    if rec - cursor > 0.05:
        beats.append(f"{cursor:.1f}-{rec:.1f}s：尾端缓冲收稳")
    return beats


def analyze_shot_timings(
    utterances: list[dict[str, Any]],
    shot_ranges: list[Any],
    *,
    multiplier: float = 1.1,
    min_sec: int = 4,
    max_sec: int = 15,
    max_leading_pad: float = 0.4,
    max_trailing_pad: float = 0.8,
    max_silent_shot_sec: float = 6,
) -> list[ShotTimingAnalysis]:
    """Assign utterances to shots by midpoint and compute 1.1x adaptive durations."""
    norm_utts: list[dict[str, Any]] = []
    for raw in utterances or []:
        u = _normalize_utterance(raw)
        if u is not None:
            norm_utts.append(u)
    norm_utts.sort(key=lambda u: (u["start_sec"], u["end_sec"]))

    ranges: list[tuple[int, float, float, float]] = []
    for idx, raw in enumerate(shot_ranges or []):
        sid, st, en, cur = _normalize_range(raw, idx)
        if en <= st:
            en = st
        ranges.append((sid, st, en, cur))

    assigned: list[list[dict[str, Any]]] = [[] for _ in ranges]
    for utt in norm_utts:
        mid = (utt["start_sec"] + utt["end_sec"]) / 2.0
        chosen: int | None = None
        for i, (_sid, st, en, _cur) in enumerate(ranges):
            if st <= mid < en:
                chosen = i
                break
        if chosen is None:
            for i, (_sid, st, en, _cur) in enumerate(ranges):
                if st - 1e-6 <= mid <= en + 1e-6:
                    chosen = i
        if chosen is not None:
            assigned[chosen].append(utt)

    results: list[ShotTimingAnalysis] = []
    for i, (sid, orig_start, orig_end, current_dur) in enumerate(ranges):
        shot_utts = sorted(assigned[i], key=lambda u: u["start_sec"])
        orig_dur = max(0.0, orig_end - orig_start)
        lead_pad = max(0.0, float(max_leading_pad))
        trail_pad = max(0.0, float(max_trailing_pad))

        if shot_utts:
            speech_start = min(u["start_sec"] for u in shot_utts)
            speech_end = max(u["end_sec"] for u in shot_utts)
            speech_span = max(0.0, speech_end - speech_start)
            speech_active = sum(max(0.0, u["end_sec"] - u["start_sec"]) for u in shot_utts)
            internal_pause = max(0.0, speech_span - speech_active)
            leading_silence = max(0.0, speech_start - orig_start)
            trailing_silence = max(0.0, orig_end - speech_end)
            effective = (
                speech_span
                + min(leading_silence, lead_pad)
                + min(trailing_silence, trail_pad)
            )
            expected_content = speech_span * multiplier
        else:
            speech_start = 0.0
            speech_end = 0.0
            speech_span = 0.0
            speech_active = 0.0
            internal_pause = 0.0
            leading_silence = 0.0
            trailing_silence = 0.0
            effective = min(orig_dur, float(max_silent_shot_sec))
            expected_content = effective * multiplier

        recommended = int(
            max(
                int(min_sec),
                min(int(max_sec), math.ceil(effective * multiplier)),
            )
        )
        beats = _build_time_beats(
            shot_utterances=shot_utts,
            speech_start=speech_start,
            speech_end=speech_end,
            lead_pad=min(leading_silence, lead_pad) if shot_utts else 0.0,
            trail_pad=min(trailing_silence, trail_pad) if shot_utts else 0.0,
            recommended_duration_sec=recommended,
            multiplier=multiplier,
            orig_shot_dur=orig_dur,
            max_silent_shot_sec=max_silent_shot_sec,
        )

        cur_d = float(current_dur or 0.0)
        dead_air = max(0.0, cur_d - expected_content)
        dead_ratio = (dead_air / max(cur_d, 1.0)) if cur_d > 0 else 0.0
        risk = bool(dead_ratio > DEAD_AIR_RATIO_THRESHOLD)

        results.append(
            ShotTimingAnalysis(
                shot_id=sid,
                orig_start_sec=round(orig_start, 3),
                orig_end_sec=round(orig_end, 3),
                orig_shot_dur=round(orig_dur, 3),
                current_duration_sec=cur_d,
                speech_start_sec=round(speech_start, 3),
                speech_end_sec=round(speech_end, 3),
                speech_span_sec=round(speech_span, 3),
                speech_active_dur_sec=round(speech_active, 3),
                internal_pause_sec=round(internal_pause, 3),
                leading_silence_sec=round(leading_silence, 3),
                trailing_silence_sec=round(trailing_silence, 3),
                effective_orig_dur_sec=round(effective, 3),
                recommended_duration_sec=recommended,
                recommended_time_beats=beats,
                trailing_dead_air_sec=round(dead_air, 3),
                trailing_dead_air_ratio=round(dead_ratio, 4),
                dead_air_risk=risk,
                utterance_count=len(shot_utts),
                text="".join(u["text"] for u in shot_utts),
                multiplier=multiplier,
            )
        )
    return results


def _extract_utterances(asr_data: Any) -> tuple[list[Any], str]:
    if asr_data is None:
        return [], ""
    if isinstance(asr_data, dict):
        utts = asr_data.get("utterances")
        return (list(utts) if isinstance(utts, list) else []), str(asr_data.get("engine") or "")
    if isinstance(asr_data, (list, tuple)):
        return list(asr_data), ""
    return [], ""


def _resolve_project_ref(project: Any) -> Path | None:
    raw = str(getattr(project, "ref_video_path", "") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return p if p.is_file() else None
    candidates = [
        Path.cwd() / p,
        REPO_ROOT / "workspace" / str(getattr(project, "project_name", "")) / p,
        REPO_ROOT / p,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def calibrate_project_timing(
    project: Any,
    *,
    config: dict[str, Any] | None = None,
    multiplier: float = 1.1,
    asr_data: dict[str, Any] | list[Any] | None = None,
    apply: bool = False,
    overwrite_beats: bool = False,
) -> ProjectTimingReport:
    """Analyze all shots in a StoryboardProject and optionally apply recommended timings."""
    cfg = config or {}
    tcfg = cfg.get("timing", {}) or {}
    min_sec = int(tcfg.get("min_shot_seconds", 4))
    max_sec = int(tcfg.get("max_shot_seconds", 15))
    max_leading_pad = float(tcfg.get("max_leading_pad_seconds", 0.4))
    max_trailing_pad = float(tcfg.get("max_trailing_pad_seconds", 0.8))
    max_silent_shot_sec = float(tcfg.get("max_silent_shot_seconds", 6))

    warnings: list[str] = []
    utterances, engine = _extract_utterances(asr_data)
    if asr_data is None:
        ref = _resolve_project_ref(project)
        if ref is not None:
            acfg = cfg.get("asr", {}) or {}
            pause = float(tcfg.get("asr_pause_threshold_seconds", 0.45))
            res = transcribe_with_word_timestamps(
                ref,
                config=cfg,
                model=str(acfg.get("default_model", "paraformer-large")),
                pause_threshold_sec=pause,
            )
            if res.get("ok"):
                utterances = list(res.get("utterances") or [])
                engine = str(res.get("engine") or "")
            else:
                engine = "asr-failed"
                warnings.append(f"ASR 逐字时间戳识别失败: {res.get('error')}")

    shot_ranges: list[dict[str, Any]] = []
    shots_by_id: dict[int, Any] = {}
    for shot in getattr(project, "shots", []) or []:
        shots_by_id[shot.shot_id] = shot
        parsed = parse_time_range(getattr(shot, "orig_time_range", ""))
        if parsed is None:
            warnings.append(
                f"镜头 {shot.shot_id} 的 orig_time_range 无法解析: {getattr(shot, 'orig_time_range', '')!r}，已跳过"
            )
            continue
        st, en = parsed
        shot_ranges.append(
            {
                "shot_id": shot.shot_id,
                "orig_start_sec": st,
                "orig_end_sec": en,
                "current_duration_sec": shot.duration_sec,
            }
        )

    analyses = analyze_shot_timings(
        utterances,
        shot_ranges,
        multiplier=multiplier,
        min_sec=min_sec,
        max_sec=max_sec,
        max_leading_pad=max_leading_pad,
        max_trailing_pad=max_trailing_pad,
        max_silent_shot_sec=max_silent_shot_sec,
    )

    if apply:
        for anal in analyses:
            shot = shots_by_id.get(anal.shot_id)
            if shot is None:
                continue
            shot.duration_sec = int(anal.recommended_duration_sec)
            shot.asr_speech_span_sec = round(float(anal.speech_span_sec), 3)
            shot.asr_recommended_sec = int(anal.recommended_duration_sec)
            if overwrite_beats or not shot.time_beats:
                shot.time_beats = list(anal.recommended_time_beats)

    report = ProjectTimingReport(
        multiplier=multiplier,
        shots=analyses,
        total_orig_sec=round(sum(a.orig_shot_dur for a in analyses), 3),
        total_current_sec=int(round(sum(a.current_duration_sec for a in analyses))),
        total_recommended_sec=sum(a.recommended_duration_sec for a in analyses),
        dead_air_risk_shots=[a.shot_id for a in analyses if a.dead_air_risk],
        asr_engine=engine,
        utterance_count=len(utterances),
        applied=bool(apply),
        warnings=warnings,
    )
    return report
