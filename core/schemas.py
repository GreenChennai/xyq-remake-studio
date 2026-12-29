"""Data schemas for Tables 1-5 and storyboard state in xyq-remake-studio."""

from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any


def _known_fields(cls: type, data: dict[str, Any]) -> dict[str, Any]:
    """Drop unknown keys so externally edited storyboard.json stays loadable."""
    if not isinstance(data, dict):
        return {}
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in data.items() if k in names}


@dataclass
class CharacterProfile:
    """Table 2: Character mapping and acoustic anchor."""

    role_id: str
    orig_feature: str
    character_card_path: str
    clothing_anchor: str
    fixed_vocal_tag: str
    voice_audio_path: str = ""
    display_name: str = ""
    voice_gen_prompt: str = ""
    voice_sample_text: str = ""


@dataclass
class SceneProfile:
    """Table 3: Scene empty-shot definition and absolute lighting/time anchor."""

    scene_id: str
    name: str
    empty_scene_prompt: str
    lighting_time_anchor: str
    empty_scene_image_path: str = ""


@dataclass
class CharacterPlacement:
    """Per-character spatial placement inside a shot."""

    role_id: str
    depth_layer: str  # 前景 / 中景 / 背景
    horizontal_pos: str  # 左 / 中 / 右 / 居中偏左 等
    body_orientation: str  # 例：面向右侧与角色B呈45度对视
    clothing_color: str  # 高区分度服装颜色
    gaze_target: str  # 正向视线落点（严禁看镜头）
    is_ots_foreground: bool = False


@dataclass
class DialogueLine:
    """Table 4: Verbatim dialogue line with speaker attribution and listener states."""

    shot_id: int
    time_range: str
    speaker_id: str
    evidence: str  # 正脸张嘴 / 音色切换 / 画外音OS
    original_text: str
    pronunciation_fallback: str = "无"
    listeners_state: str = ""


@dataclass
class SpatialCameraState:
    """Table 5: Cross-shot spatial & camera continuity state.

    ``transition_strategy`` values:
      - outgoing handoff (this shot -> next shot):
        clean_keyframe | angle_shift | occlusion_wipe | whip_pan | match_cut |
        dissolve | fade_black | fade_white
      - incoming continuation (previous shot -> this shot): one_take
      - legacy aliases accepted: hidden_cut -> occlusion_wipe,
        washed_tail_frame -> one_take
      - raw_tail_frame is forbidden.
    ``transition_device`` (or legacy ``hidden_cut_device``) describes the visible
    bridge: the occluder + direction for occlusion_wipe, whip direction for
    whip_pan, shared shape/action for match_cut, camera-angle change for
    angle_shift.
    """

    lens_focal: str = "35mm"
    camera_base: str = "continuous steadicam tracking shot"
    axis_180: str = ""
    screen_left_to_right: list[str] = field(default_factory=list)
    start_framing: str = ""
    end_framing: str = ""
    transition_strategy: str = "clean_keyframe"  # canonical name or accepted alias
    hidden_cut_device: str = ""
    transition_device: str = ""
    transition_duration_sec: float = 0.0  # per-boundary xfade override (seconds)


@dataclass
class ShotSpec:
    """Single shot specification combining Tables 1, 4, 5 and generation prompts."""

    shot_id: int
    scene_id: str
    orig_time_range: str
    shot_size: str  # 特写 / 近景 / 中景 / 全景 / 过肩镜头OTS
    camera_move: str
    action_description: str
    duration_sec: int
    characters: list[CharacterPlacement] = field(default_factory=list)
    dialogues: list[DialogueLine] = field(default_factory=list)
    time_beats: list[str] = field(default_factory=list)  # Required when duration_sec > 8
    spatial_state: SpatialCameraState = field(default_factory=SpatialCameraState)
    emotion_note: str = ""
    allow_look_at_camera: bool = False
    is_final_shot: bool = False
    first_frame_image_path: str = ""
    washed_tail_image_path: str = ""
    compiled_first_frame_prompt: str = ""
    compiled_video_prompt: str = ""
    self_check_block: str = ""
    asr_speech_span_sec: float = 0.0
    asr_recommended_sec: int = 0
    status: str = "pending"  # pending | frame_ready | frame_approved | video_done | approved

    @property
    def total_dialogue_chars(self) -> int:
        punct = set(" ，。！？、；：“”‘’（）()【】[]《》—…,.!?;:'\"-\n\t ")
        return sum(
            1
            for d in self.dialogues
            for ch in d.original_text
            if ch not in punct
        )

    def compute_formula_duration(
        self,
        chars_per_sec: float = 4.2,
        buffer_sec: float = 0.8,
        min_sec: int = 4,
    ) -> int:
        if self.total_dialogue_chars == 0:
            return max(min_sec, self.duration_sec or min_sec)
        raw = math.ceil(self.total_dialogue_chars / chars_per_sec + buffer_sec)
        return max(min_sec, raw)


@dataclass
class StoryboardProject:
    """Full Stage-1 locked storyboard & global asset state."""

    project_name: str
    style_mode: str  # "2D 韩漫精致风格" | "写实电影实拍质感（自然肤质、拒绝 AI 过度磨皮塑料感）"
    ref_video_path: str
    orig_duration_sec: float
    ratio: str = "9:16"
    characters: list[CharacterProfile] = field(default_factory=list)
    scenes: list[SceneProfile] = field(default_factory=list)
    shots: list[ShotSpec] = field(default_factory=list)
    stage1_approved: bool = False
    stage2_approved: bool = False

    def get_character(self, role_id: str) -> CharacterProfile | None:
        for c in self.characters:
            if c.role_id == role_id:
                return c
        return None

    def get_scene(self, scene_id: str) -> SceneProfile | None:
        for s in self.scenes:
            if s.scene_id == scene_id:
                return s
        return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, p)
        return p

    @classmethod
    def load(cls, path: str | Path) -> "StoryboardProject":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        characters = [
            CharacterProfile(**_known_fields(CharacterProfile, c))
            for c in data.get("characters", [])
        ]
        scenes = [
            SceneProfile(**_known_fields(SceneProfile, s))
            for s in data.get("scenes", [])
        ]
        shots: list[ShotSpec] = []
        for raw in data.get("shots", []):
            chars = [
                CharacterPlacement(**_known_fields(CharacterPlacement, cp))
                for cp in raw.get("characters", [])
            ]
            dlgs = [
                DialogueLine(**_known_fields(DialogueLine, dl))
                for dl in raw.get("dialogues", [])
            ]
            sp = SpatialCameraState(
                **_known_fields(SpatialCameraState, raw.get("spatial_state", {}))
            )
            shot_data = _known_fields(
                ShotSpec,
                {
                    k: v
                    for k, v in raw.items()
                    if k not in ("characters", "dialogues", "spatial_state")
                },
            )
            shots.append(
                ShotSpec(
                    **shot_data,
                    characters=chars,
                    dialogues=dlgs,
                    spatial_state=sp,
                )
            )
        return cls(
            project_name=data["project_name"],
            style_mode=data["style_mode"],
            ref_video_path=data.get("ref_video_path", ""),
            orig_duration_sec=float(data["orig_duration_sec"]),
            ratio=data.get("ratio", "9:16"),
            characters=characters,
            scenes=scenes,
            shots=shots,
            stage1_approved=bool(data.get("stage1_approved", False)),
            stage2_approved=bool(data.get("stage2_approved", False)),
        )


def load_config(config_path: str | Path) -> dict[str, Any]:
    """Load config.yaml (JSON-compatible YAML or PyYAML if installed)."""
    text = Path(config_path).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            import yaml  # type: ignore

            return yaml.safe_load(text) or {}
        except ImportError as exc:
            raise RuntimeError(
                "config.yaml is not JSON-formatted and PyYAML is not installed."
            ) from exc
