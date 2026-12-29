"""Per-boundary transition strategy resolver and assembly plan.

Semantics (documented in SKILL.md):
- Most strategies describe how the shot *exits* into the next shot:
  clean_keyframe | angle_shift | occlusion_wipe | whip_pan | match_cut |
  dissolve | fade_black | fade_white
- ``one_take`` (legacy alias ``washed_tail_frame``) is an *incoming* strategy on
  the continuation shot: it says this shot continues from the previous shot's
  washed tail frame with the same camera/framing.
- ``occlusion_wipe`` accepts the legacy alias ``hidden_cut``.
- ``raw_tail_frame`` is always forbidden.
"""

from __future__ import annotations

from typing import Any, Iterable

# Legacy aliases kept for backwards compatibility with existing storyboards.
TRANSITION_ALIASES: dict[str, str] = {
    "hidden_cut": "occlusion_wipe",
    "washed_tail_frame": "one_take",
    "clean_cut": "clean_keyframe",
    "hard_cut": "clean_keyframe",
}

CANONICAL_STRATEGIES: tuple[str, ...] = (
    "clean_keyframe",
    "angle_shift",
    "occlusion_wipe",
    "whip_pan",
    "match_cut",
    "dissolve",
    "fade_black",
    "fade_white",
    "one_take",
)

VALID_TRANSITION_STRATEGIES: set[str] = set(CANONICAL_STRATEGIES) | {"raw_tail_frame"}

# Transitions that must be an exact hard cut in the final assembly.
DIRECT_CUT_STRATEGIES: set[str] = {
    "clean_keyframe",
    "angle_shift",
    "occlusion_wipe",
    "whip_pan",
    "match_cut",
    "one_take",
}

# Transitions implemented as FFmpeg xfade (+ audio acrossfade).
XFADE_TRANSITIONS: dict[str, str] = {
    "dissolve": "fade",
    "fade_black": "fadeblack",
    "fade_white": "fadewhite",
}

DEFAULT_DURATIONS: dict[str, float] = {
    "dissolve": 0.4,
    "fade_black": 0.5,
    "fade_white": 0.5,
}

STRATEGY_LABELS: dict[str, str] = {
    "clean_keyframe": "干净直切（全新首帧）",
    "angle_shift": "同场景换视角硬切",
    "occlusion_wipe": "前景遮挡快速切换",
    "whip_pan": "甩镜运动模糊切换",
    "match_cut": "匹配剪辑硬切",
    "dissolve": "柔和叠化",
    "fade_black": "淡出黑场",
    "fade_white": "闪白过渡",
    "one_take": "尾帧洗图续接（一镜到底）",
    "raw_tail_frame": "原始尾帧直连（严禁）",
}


def canonical_transition(value: str | None, default: str = "clean_keyframe") -> str:
    """Normalize a storyboard strategy string to its canonical name."""
    raw = (value or "").strip().lower()
    if not raw:
        return default
    if raw == "raw_tail_frame":
        return raw
    return TRANSITION_ALIASES.get(raw, raw)


def device_of(shot: Any) -> str:
    state = getattr(shot, "spatial_state", None)
    if state is None:
        return ""
    return (
        getattr(state, "transition_device", "")
        or getattr(state, "hidden_cut_device", "")
        or ""
    ).strip()


def _strategy_duration(
    strategy: str,
    config: dict[str, Any] | None,
    shot: Any | None = None,
) -> float:
    state = getattr(shot, "spatial_state", None) if shot is not None else None
    per_shot = getattr(state, "transition_duration_sec", 0.0) if state is not None else 0.0
    if per_shot and float(per_shot) > 0:
        return float(per_shot)
    tcfg = (config or {}).get("transitions", {})
    key = f"{strategy}_duration_seconds"
    if key in tcfg:
        try:
            return float(tcfg[key])
        except (TypeError, ValueError):
            pass
    return float(DEFAULT_DURATIONS.get(strategy, 0.0))


def resolve_boundary(
    prev_shot: Any,
    next_shot: Any,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve the effective transition between two adjacent shots.

    ``one_take`` is read from ``next_shot`` (incoming continuation); all other
    non-default strategies are read from ``prev_shot`` (outgoing handoff).
    """
    if prev_shot is None or next_shot is None:
        return None

    next_strategy = canonical_transition(
        getattr(next_shot.spatial_state, "transition_strategy", "")
    )
    prev_strategy = canonical_transition(
        getattr(prev_shot.spatial_state, "transition_strategy", "")
    )

    if next_strategy == "one_take":
        strategy = "one_take"
        source = "incoming"
        device = device_of(next_shot) or device_of(prev_shot)
        owner = next_shot
    elif prev_strategy == "raw_tail_frame" or next_strategy == "raw_tail_frame":
        strategy = "raw_tail_frame"
        source = "outgoing"
        device = device_of(prev_shot)
        owner = prev_shot
    elif prev_strategy in (
        "occlusion_wipe",
        "whip_pan",
        "match_cut",
        "angle_shift",
        "dissolve",
        "fade_black",
        "fade_white",
    ):
        strategy = prev_strategy
        source = "outgoing"
        device = device_of(prev_shot)
        owner = prev_shot
    else:
        strategy = "clean_keyframe"
        source = "outgoing"
        device = ""
        owner = prev_shot

    if strategy == "raw_tail_frame":
        kind = "cut"
        xfade_name = ""
        duration = 0.0
    elif strategy in XFADE_TRANSITIONS:
        kind = "xfade"
        xfade_name = XFADE_TRANSITIONS[strategy]
        duration = _strategy_duration(strategy, config, owner)
    else:
        kind = "cut"
        xfade_name = ""
        duration = 0.0

    return {
        "boundary_index": None,  # filled by build_transition_plan
        "from_shot": getattr(prev_shot, "shot_id", 0),
        "to_shot": getattr(next_shot, "shot_id", 0),
        "strategy": strategy,
        "source": source,
        "device": device,
        "kind": kind,
        "xfade_name": xfade_name,
        "duration": duration,
    }


def build_transition_plan(
    shots_or_project: Any,
    config: dict[str, Any] | None = None,
    global_xfade: float = 0.0,
    global_transition: str = "fade",
    no_xfade_after: Iterable[int] | None = None,
) -> list[dict[str, Any]]:
    """Build a per-boundary assembly plan from storyboard transition strategies.

    - ``dissolve`` / ``fade_black`` / ``fade_white`` always become an xfade.
    - ``occlusion_wipe`` / ``whip_pan`` / ``match_cut`` / ``one_take`` always stay
      an exact hard cut (even if a legacy global --xfade is supplied).
    - ``clean_keyframe`` / ``angle_shift`` stay hard cuts unless the legacy
      ``global_xfade > 0`` option is explicitly passed; then they get a soft fade,
      except boundaries listed in ``no_xfade_after`` (previous shot id).
    """
    shots = getattr(shots_or_project, "shots", shots_or_project) or []
    skip = {int(x) for x in (no_xfade_after or [])}
    plan: list[dict[str, Any]] = []
    for i in range(len(shots) - 1):
        prev_shot, next_shot = shots[i], shots[i + 1]
        b = resolve_boundary(prev_shot, next_shot, config)
        assert b is not None
        b["boundary_index"] = i
        eligible_soft = b["strategy"] in ("clean_keyframe", "angle_shift")
        if prev_shot.shot_id in skip:
            b["kind"] = "cut"
            b["xfade_name"] = ""
            b["duration"] = 0.0
            b["overridden"] = True
        elif (
            global_xfade > 0
            and eligible_soft
            and b["kind"] == "cut"
        ):
            b["kind"] = "xfade"
            b["xfade_name"] = global_transition or "fade"
            b["duration"] = float(global_xfade)
            b["overridden"] = True
        else:
            b["overridden"] = False
        plan.append(b)
    return plan


def format_transition_plan(plan: list[dict[str, Any]]) -> list[str]:
    """Human-readable one-line-per-boundary plan for CLI output."""
    lines: list[str] = []
    for b in plan:
        src = "入镜" if b.get("source") == "incoming" else "出镜"
        label = STRATEGY_LABELS.get(b["strategy"], b["strategy"])
        if b["kind"] == "xfade":
            action = f"xfade={b['xfade_name']} {float(b['duration']):.2f}s"
        else:
            action = "硬切"
        dev = f" ｜ 装置：{b['device']}" if b.get("device") else ""
        lines.append(
            f"镜头 {b['from_shot']:02d} → {b['to_shot']:02d}：{label}（{src}·{b['strategy']}）"
            f" → 合片动作：{action}{dev}"
        )
    return lines


def transition_plan_markdown_rows(plan: list[dict[str, Any]]) -> list[str]:
    rows = [
        "| 边界 | 出镜→入镜 | 策略 | 来源 | 衔接装置/说明 | 合片动作 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for b in plan:
        label = STRATEGY_LABELS.get(b["strategy"], b["strategy"])
        action = (
            f"xfade={b['xfade_name']} {float(b['duration']):.2f}s"
            if b["kind"] == "xfade"
            else "硬切（无叠化）"
        )
        dev = (b.get("device") or "—").replace("|", "\\|")
        rows.append(
            f"| {b['from_shot']:02d}→{b['to_shot']:02d} | 镜头 {b['from_shot']} → 镜头 {b['to_shot']} | "
            f"{label}（`{b['strategy']}`） | {'入镜' if b['source']=='incoming' else '出镜'} | "
            f"{dev} | {action} |"
        )
    return rows
