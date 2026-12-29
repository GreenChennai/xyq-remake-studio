"""Conservative Chinese polyphone / rare-character homophone guard.

Only used when compiling prompts for the video model; never rewrites the
verbatim dialogue stored in storyboard.json.

Protection layers (conservative strategy):
1. Exempt terms (character names / aliases) and ``exempt_phrases`` are never touched.
2. Neutral-tone structural particles (的/了/着/吗/呢/吧/啊/呀/哇/哪/嘛) are never touched.
3. A digit immediately followed by "只" (e.g. ``24只要``) gets a pause comma: ``24，只要``.
4. Explicit community-verified phrase / rare-character rules, longest match first.
5. Remaining high-risk polyphones: compare pypinyin context reading with the
   single-character default reading; replace only when they differ AND a strictly
   single-reading homophone with the exact same tone exists.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OVERRIDES_PATH = PROJECT_ROOT / "config" / "pronunciation_overrides.json"

# Optional dependencies: degrade silently if unavailable.
try:  # pragma: no cover - availability depends on environment
    from pypinyin import Style as _Style
    from pypinyin import pinyin as _pinyin
except Exception:  # pragma: no cover
    _Style = None  # type: ignore[assignment]
    _pinyin = None  # type: ignore[assignment]

_CC_CEDICT_LOADED = False
if _pinyin is not None:
    try:
        from pypinyin_dict.phrase_pinyin_data import cc_cedict as _cc_cedict

        _cc_cedict.load()
        _CC_CEDICT_LOADED = True
    except Exception:
        pass

# Authoritative standard single-character reading dictionary (通用规范汉字字典 2013, 8105 chars).
# Each entry is either a single reading or a comma-separated list of readings.
_STD_PINYIN_DICT: dict[int, str] | None = None
if _pinyin is not None:
    try:
        from pypinyin_dict.pinyin_data import ktghz2013 as _ktghz2013

        _STD_PINYIN_DICT = dict(_ktghz2013.pinyin_dict)
    except Exception:
        _STD_PINYIN_DICT = None


# ---------------------------------------------------------------------------
# Curated, programmatically verified homophone table
# ---------------------------------------------------------------------------

# pinyin_tone3 -> strictly single-reading common character with the exact same tone.
# Every entry is verified by verify_homophone_table() against ktghz2013.
SINGLE_READING_HOMOPHONES: dict[str, str] = {
    "kuai4": "快",
    "ji4": "计",
    "chai1": "拆",
    "hang2": "航",
    "xiang2": "祥",
    "zhe2": "哲",
    "she2": "蛇",
    "zhe1": "遮",
    "jue2": "决",
    "lou4": "漏",
    "ji3": "己",
    "diao4": "掉",
    "zhong4": "众",
    "chong2": "崇",
    "cha1": "插",
    "lei3": "垒",
    "chang2": "常",
    "huan2": "环",
    "ji1": "机",
    "chu3": "楚",
    "chu4": "触",
    "jiao4": "叫",
    "shu3": "暑",
    "ao4": "傲",
    "che4": "彻",
    "duo2": "夺",
    "ya2": "牙",
    "zi4": "字",
    "chan3": "产",
    "mei4": "媚",
    "jian4": "剑",
    "zhi4": "智",
    "gu4": "固",
    "nan3": "腩",
    "kui1": "亏",
    "liang4": "亮",
    "qiang4": "炝",
    # Alternate readings for layer-2 context disambiguation.
    "chen4": "衬",
    "jiao1": "交",
    "ci1": "疵",
    "la4": "辣",
    "lao4": "涝",
    "shuo4": "硕",
    "tiao2": "条",
    "xie3": "写",
    "zang4": "葬",
    "zhi1": "支",
    "yue4": "越",
    "zhuo2": "卓",
    "zhuan4": "赚",
    "jia4": "架",
    "shuai4": "帅",
    "shen1": "深",
    "tan2": "谈",
    "heng2": "衡",
    "zhao1": "招",
    "cha4": "岔",
}

# High-risk polyphonic characters (common in narration/dialogue, prone to TTS misreading).
HIGH_RISK_POLYPHONES: frozenset[str] = frozenset(
    "折行还重降差教称落数处地长调角给露血乘藏奇切只乐觉着得传假率参弹校"
)

# Neutral-tone structural particles that must never be rewritten.
PROTECTED_PARTICLES: frozenset[str] = frozenset("的了着吗呢吧啊呀哇哪嘛")

_TONE_MARKS: dict[str, str] = {
    "ā": "a1", "á": "a2", "ǎ": "a3", "à": "a4",
    "ē": "e1", "é": "e2", "ě": "e3", "è": "e4",
    "ī": "i1", "í": "i2", "ǐ": "i3", "ì": "i4",
    "ō": "o1", "ó": "o2", "ǒ": "o3", "ò": "o4",
    "ū": "u1", "ú": "u2", "ǔ": "u3", "ù": "u4",
    "ǖ": "v1", "ǘ": "v2", "ǚ": "v3", "ǜ": "v4", "ü": "v",
    "ń": "n2", "ň": "n3", "ǹ": "n4", "ḿ": "m2",
}

_TONE3_RE = re.compile(r"^[a-zü]+[1-5]$")
_DIGIT_ZHI_RE = re.compile(r"(?<=\d)只(?=[要是有能会好在])")


def _mark_to_tone3(raw: str) -> str:
    """Convert a tone-marked pinyin syllable (e.g. ``kuài``) to ``kuai4``."""
    tone = 5
    out: list[str] = []
    for ch in raw.strip():
        mapped = _TONE_MARKS.get(ch)
        if mapped:
            out.append(mapped[:-1])
            tone = int(mapped[-1])
        else:
            out.append(ch)
    return "".join(out) + str(tone)


@dataclass
class PhoneticReplacement:
    index: int
    source: str
    replacement: str
    pinyin: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "source": self.source,
            "replacement": self.replacement,
            "pinyin": self.pinyin,
            "reason": self.reason,
        }


@dataclass
class PhoneticGuardResult:
    original_text: str
    safe_text: str
    replacements: list[PhoneticReplacement] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.replacements)

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_text": self.original_text,
            "safe_text": self.safe_text,
            "replacements": [r.to_dict() for r in self.replacements],
        }


@dataclass
class _Edit:
    start: int
    end: int
    replacement: str
    pinyin: str
    reason: str


# ---------------------------------------------------------------------------
# pypinyin helpers
# ---------------------------------------------------------------------------


def _tone3_list(text: str) -> list[str]:
    """Return per-character TONE3 readings for a text run (Chinese chars only)."""
    if _pinyin is None or not text:
        return []
    return [item[0] if item else "" for item in _pinyin(text, style=_Style.TONE3, neutral_tone_with_five=True)]


@lru_cache(maxsize=4096)
def _default_tone3(ch: str) -> str:
    """Single-character default reading from pypinyin (no phrase context)."""
    if _pinyin is None:
        return ""
    res = _pinyin(ch, style=_Style.TONE3, neutral_tone_with_five=True)
    if res and res[0]:
        return res[0][0]
    return ""


@lru_cache(maxsize=4096)
def _char_readings(ch: str) -> tuple[str, ...]:
    """All standard readings of a character (ktghz2013, fallback pypinyin heteronyms)."""
    if _STD_PINYIN_DICT is not None:
        raw = _STD_PINYIN_DICT.get(ord(ch))
        if raw:
            return tuple(sorted({_mark_to_tone3(x.strip()) for x in raw.split(",") if x.strip()}))
    if _pinyin is None:
        return ()
    try:
        return tuple(sorted(set(_pinyin(ch, style=_Style.TONE3, heteronym=True, neutral_tone_with_five=True)[0])))
    except Exception:
        return ()


def _standard_single_reading(ch: str) -> str | None:
    """Return the unique standard reading if ``ch`` is a strictly single-reading standard char."""
    if _STD_PINYIN_DICT is None:
        return None
    raw = _STD_PINYIN_DICT.get(ord(ch))
    if not raw or "," in raw:
        return None
    return _mark_to_tone3(raw)


def _is_valid_homophone(ch: Any, tone3: str) -> bool:
    if not isinstance(ch, str) or len(ch) != 1:
        return False
    if not ("\u4e00" <= ch <= "\u9fff"):
        return False
    if _STD_PINYIN_DICT is not None:
        return _standard_single_reading(ch) == tone3
    # Degraded mode (pypinyin_dict missing): trust built-in values if tone matches,
    # otherwise require a single pypinyin reading.
    if ch in set(SINGLE_READING_HOMOPHONES.values()):
        return _default_tone3(ch) == tone3
    readings = _char_readings(ch)
    return len(readings) == 1 and readings[0] == tone3


def _context_tone3_per_char(text: str) -> list[str | None]:
    """Compute context-disambiguated TONE3 readings aligned 1:1 with ``text``."""
    result: list[str | None] = [None] * len(text)
    if _pinyin is None:
        return result
    for match in re.finditer(r"[\u4e00-\u9fff]+", text):
        segment = match.group(0)
        readings = _tone3_list(segment)
        for offset, reading in enumerate(readings):
            pos = match.start() + offset
            if pos < len(text):
                result[pos] = reading or None
    return result


# ---------------------------------------------------------------------------
# Overrides loading
# ---------------------------------------------------------------------------


def _resolve_overrides_path(path: str | Path | None) -> Path:
    if path is None:
        return DEFAULT_OVERRIDES_PATH
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    for base in (PROJECT_ROOT, Path.cwd()):
        joined = base / candidate
        if joined.exists():
            return joined
    return PROJECT_ROOT / candidate


def load_overrides(path: str | Path | None = None) -> dict[str, Any]:
    """Load pronunciation override JSON. Missing/broken files degrade to empty rules."""
    resolved = _resolve_overrides_path(path)
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    return {
        "phrase_rules": data.get("phrase_rules") if isinstance(data.get("phrase_rules"), dict) else {},
        "rare_char_rules": data.get("rare_char_rules") if isinstance(data.get("rare_char_rules"), dict) else {},
        "exempt_phrases": data.get("exempt_phrases") if isinstance(data.get("exempt_phrases"), list) else [],
        "custom_homophones": data.get("custom_homophones") if isinstance(data.get("custom_homophones"), dict) else {},
    }


def _unwrap_guard_config(config: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    nested = config.get("phonetic_guard")
    if isinstance(nested, dict):
        return nested
    return config


# ---------------------------------------------------------------------------
# Verification utilities
# ---------------------------------------------------------------------------


def verify_homophone_table(
    table: dict[str, str] | None = None,
    overrides: dict[str, Any] | None = None,
) -> list[str]:
    """Verify every homophone / replacement char is strictly single-reading and tone-exact.

    Returns a list of human-readable problem strings (empty list means all good).
    By default validates the built-in table and ``config/pronunciation_overrides.json``.
    """
    errors: list[str] = []
    if _pinyin is None:
        return ["pypinyin 未安装，无法校验同音字表"]

    target_table = dict(SINGLE_READING_HOMOPHONES if table is None else table)
    for tone_key, ch in target_table.items():
        if not isinstance(tone_key, str) or not _TONE3_RE.match(tone_key):
            errors.append(f"SINGLE_READING_HOMOPHONES 键格式非法: {tone_key!r}")
            continue
        if not isinstance(ch, str) or len(ch) != 1 or not ("\u4e00" <= ch <= "\u9fff"):
            errors.append(f"SINGLE_READING_HOMOPHONES[{tone_key}] 不是单个汉字: {ch!r}")
            continue
        actual = _standard_single_reading(ch)
        if actual is None:
            errors.append(f"SINGLE_READING_HOMOPHONES[{tone_key}] -> {ch} 不是严格单音规范汉字")
        elif actual != tone_key:
            errors.append(f"SINGLE_READING_HOMOPHONES[{tone_key}] -> {ch} 声调不一致（实际 {actual}）")

    data = load_overrides() if overrides is None else overrides
    custom = data.get("custom_homophones") or {}
    if isinstance(custom, dict):
        for tone_key, ch in custom.items():
            if not isinstance(tone_key, str) or not _TONE3_RE.match(tone_key):
                errors.append(f"custom_homophones 键格式非法: {tone_key!r}")
                continue
            actual = _standard_single_reading(ch) if isinstance(ch, str) and len(ch) == 1 else None
            if actual is None:
                errors.append(f"custom_homophones[{tone_key}] -> {ch!r} 不是严格单音规范汉字")
            elif actual != tone_key:
                errors.append(f"custom_homophones[{tone_key}] -> {ch} 声调不一致（实际 {actual}）")

    for section in ("phrase_rules", "rare_char_rules"):
        rules = data.get(section) or {}
        if not isinstance(rules, dict):
            errors.append(f"{section} 必须是字典")
            continue
        for src, dst in rules.items():
            if not isinstance(src, str) or not isinstance(dst, str) or not src or not dst:
                errors.append(f"{section} 存在非法规则: {src!r} -> {dst!r}")
                continue
            if len(src) != len(dst):
                errors.append(f"{section}[{src}] 替换前后字数不一致: {dst}")
                continue
            for ca, cb in zip(src, dst):
                if ca == cb:
                    continue
                dst_reading = _standard_single_reading(cb)
                if dst_reading is None:
                    errors.append(f"{section}[{src}->{dst}] 替换字「{cb}」不是严格单音规范汉字")
                    continue
                src_readings = _char_readings(ca)
                if dst_reading not in src_readings:
                    errors.append(
                        f"{section}[{src}->{dst}] 声调不一致：{ca}({','.join(src_readings)}) -> {cb}({dst_reading})"
                    )

    return errors


# ---------------------------------------------------------------------------
# Core guard
# ---------------------------------------------------------------------------


def guard_dialogue(
    text: str,
    *,
    exempt_terms: list[str] | None = None,
    config: dict[str, Any] | None = None,
) -> PhoneticGuardResult:
    """Return a phonetically-safe copy of ``text`` plus an audit trail.

    The input text is never mutated; all index values in ``replacements`` refer to
    positions in ``original_text``.
    """
    if not text:
        return PhoneticGuardResult(original_text=text or "", safe_text=text or "")

    cfg = _unwrap_guard_config(config)
    overrides = load_overrides(cfg.get("overrides_path"))
    replace_rare = bool(cfg.get("replace_rare_chars", True))

    phrase_rules: dict[str, str] = {
        str(k): str(v)
        for k, v in (overrides.get("phrase_rules") or {}).items()
        if isinstance(k, str) and isinstance(v, str)
    }
    rare_rules: dict[str, str] = {
        str(k): str(v)
        for k, v in (overrides.get("rare_char_rules") or {}).items()
        if isinstance(k, str) and isinstance(v, str)
    }
    exempt_phrases = [str(x) for x in (overrides.get("exempt_phrases") or []) if isinstance(x, str) and x]
    for extra_key in ("exempt_terms", "exempt_phrases"):
        extra = cfg.get(extra_key)
        if isinstance(extra, (list, tuple)):
            exempt_phrases.extend(str(x) for x in extra if isinstance(x, str) and x)
    if exempt_terms:
        exempt_phrases.extend(str(x) for x in exempt_terms if isinstance(x, str) and x)

    homophones: dict[str, str] = dict(SINGLE_READING_HOMOPHONES)
    custom = overrides.get("custom_homophones") or {}
    if isinstance(custom, dict):
        homophones.update({str(k): str(v) for k, v in custom.items()})

    n = len(text)
    protected = [False] * n
    used = [False] * n

    # --- Layer 1 protection: exempt terms / proper nouns ---
    for term in set(exempt_phrases):
        start = 0
        while term:
            pos = text.find(term, start)
            if pos < 0:
                break
            for k in range(pos, min(n, pos + len(term))):
                protected[k] = True
            start = pos + 1

    # --- Layer 2 protection: neutral-tone structural particles ---
    for i, ch in enumerate(text):
        if ch in PROTECTED_PARTICLES:
            protected[i] = True

    edits: list[_Edit] = []

    # --- Digit + 只 pause disambiguation: 24只要 -> 24，只要 ---
    for match in _DIGIT_ZHI_RE.finditer(text):
        idx = match.start()
        if protected[idx] or used[idx]:
            continue
        edits.append(
            _Edit(
                start=idx,
                end=idx + 1,
                replacement="，只",
                pinyin="zhi3",
                reason="digit_zhi_pause: 数字后接“只”插入停顿，避免误读",
            )
        )
        used[idx] = True

    # --- Layer 3: explicit phrase / rare-character rules (longest match first) ---
    rule_list: list[tuple[str, str, str]] = []
    seen_src: set[str] = set()
    for kind, rules in (("phrase_rule", phrase_rules), ("rare_char_rule", rare_rules if replace_rare else {})):
        for src, dst in rules.items():
            if src in seen_src or not src or len(src) != len(dst) or src == dst:
                continue
            seen_src.add(src)
            rule_list.append((src, dst, kind))
    rule_list.sort(key=lambda item: (-len(item[0]), item[0]))

    i = 0
    while i < n:
        if protected[i] or used[i]:
            i += 1
            continue
        matched = False
        for src, dst, kind in rule_list:
            length = len(src)
            if not text.startswith(src, i):
                continue
            end = i + length
            if end > n:
                continue
            if any(protected[k] or used[k] for k in range(i, end)):
                continue
            edits.append(
                _Edit(
                    start=i,
                    end=end,
                    replacement=dst,
                    pinyin=" ".join(_tone3_list(dst)),
                    reason=f"{kind}: {src}→{dst}",
                )
            )
            for k in range(i, end):
                used[k] = True
            i = end
            matched = True
            break
        if not matched:
            i += 1

    # --- Layer 4: pypinyin context disambiguation for remaining high-risk polyphones ---
    if _pinyin is not None:
        context = _context_tone3_per_char(text)
        for i, ch in enumerate(text):
            if protected[i] or used[i] or ch not in HIGH_RISK_POLYPHONES:
                continue
            ctx_py = context[i]
            if not ctx_py:
                continue
            default_py = _default_tone3(ch)
            if not default_py or ctx_py == default_py:
                continue
            candidate = homophones.get(ctx_py)
            if not candidate or candidate == ch:
                continue
            if not _is_valid_homophone(candidate, ctx_py):
                continue
            edits.append(
                _Edit(
                    start=i,
                    end=i + 1,
                    replacement=candidate,
                    pinyin=ctx_py,
                    reason=f"context_polyphone: {ch}({default_py})→{candidate}({ctx_py})",
                )
            )
            used[i] = True

    # --- Apply edits in order ---
    edits.sort(key=lambda e: (e.start, e.end))
    parts: list[str] = []
    replacements: list[PhoneticReplacement] = []
    cursor = 0
    for edit in edits:
        if edit.start < cursor:
            continue  # defensive: never allow overlapping edits
        parts.append(text[cursor:edit.start])
        parts.append(edit.replacement)
        replacements.append(
            PhoneticReplacement(
                index=edit.start,
                source=text[edit.start:edit.end],
                replacement=edit.replacement,
                pinyin=edit.pinyin,
                reason=edit.reason,
            )
        )
        cursor = edit.end
    parts.append(text[cursor:])

    return PhoneticGuardResult(
        original_text=text,
        safe_text="".join(parts),
        replacements=replacements,
    )
