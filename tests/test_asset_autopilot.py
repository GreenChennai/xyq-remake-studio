"""测试 core/asset_autopilot.py：图片/音频/视频质检、缺失素材扫描、自动撰写提示词与自动补全重试。"""

from __future__ import annotations

import base64
import io
import json
import math
import shutil
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw

from core.asset_autopilot import (
    autopilot_fill_missing,
    inspect_asset_quality,
    inspect_audio_quality,
    inspect_image_quality,
    scan_missing_assets,
)


def _make_rich_png(path: Path, size: tuple[int, int] = (640, 360)) -> bytes:
    img = Image.new("RGB", size, (30, 50, 90))
    draw = ImageDraw.Draw(img)
    for i in range(0, size[0], 32):
        draw.rectangle([i, 0, i + 16, size[1]], fill=(220, (i * 3) % 255, 80))
    draw.ellipse([80, 40, 260, 220], fill=(250, 120, 40), outline=(255, 255, 255), width=4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def _make_solid_png(path: Path, color=(0, 0, 0), size: tuple[int, int] = (512, 512)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def _make_wav(path: Path, *, duration_s: float = 1.5, amplitude: int = 12000, sample_rate: int = 16000) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_s * sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_frames):
            val = int(amplitude * math.sin(2 * math.pi * 440.0 * i / sample_rate)) if amplitude > 0 else 0
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))
    raw = buf.getvalue()
    path.write_bytes(raw)
    return raw


class FakeBridgeClient:
    """模拟 BridgeClient：第 1 次生图返回黑屏坏图，第 2 次返回正常图，验证自动质检+重试。"""

    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir
        self.calls: list[tuple[str, dict]] = []
        self.img_call_count = 0
        self.bad_png = _make_solid_png(tmp_dir / "_bad.png", (0, 0, 0))
        self.good_png = _make_rich_png(tmp_dir / "_good.png", (640, 360))
        self.good_wav = _make_wav(tmp_dir / "_good.wav", duration_s=1.5, amplitude=15000)

    def get_credits(self):
        return {"ok": True, "result": {"credits": 7000}}

    def dispatch(self, action: str, payload: dict):
        self.calls.append((action, payload))
        if action == "generate_image":
            self.img_call_count += 1
            raw = self.bad_png if self.img_call_count == 1 else self.good_png
            return {
                "ok": True,
                "result": {
                    "assets": [
                        {
                            "base64": base64.b64encode(raw).decode("ascii"),
                            "mime_type": "image/png",
                            "filename": f"gen_{self.img_call_count}.png",
                        }
                    ]
                },
            }
        if action == "generate_audio":
            return {
                "ok": True,
                "result": {
                    "assets": [
                        {
                            "base64": base64.b64encode(self.good_wav).decode("ascii"),
                            "mime_type": "audio/wav",
                            "filename": "voice.wav",
                        }
                    ]
                },
            }
        return {"ok": False, "error": "unsupported"}


class AssetAutopilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="xyq_autopilot_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_inspect_image_quality_pass_and_fail_cases(self) -> None:
        good = self.tmp / "good.png"
        _make_rich_png(good, (640, 360))
        res_good = inspect_image_quality(good, expected_ratio="16:9")
        self.assertTrue(res_good["ok"], res_good)
        self.assertEqual(res_good["width"], 640)

        black = self.tmp / "black.png"
        _make_solid_png(black, (0, 0, 0), (512, 512))
        res_black = inspect_image_quality(black)
        self.assertFalse(res_black["ok"])
        self.assertTrue(any("纯色" in i or "黑屏" in i for i in res_black["issues"]))

        ratio_bad = inspect_image_quality(good, expected_ratio="9:16")
        self.assertFalse(ratio_bad["ok"])
        self.assertTrue(any("比例" in i for i in ratio_bad["issues"]))

    def test_inspect_audio_quality_tone_vs_silence(self) -> None:
        good_wav = self.tmp / "tone.wav"
        _make_wav(good_wav, duration_s=1.2, amplitude=12000)
        r_good = inspect_audio_quality(good_wav)
        self.assertTrue(r_good["ok"], r_good)

        silent_wav = self.tmp / "silent.wav"
        _make_wav(silent_wav, duration_s=1.2, amplitude=0)
        r_silent = inspect_audio_quality(silent_wav)
        # 如果本机装了 ffmpeg，应检出全程静音
        if r_silent.get("max_volume_db") is not None:
            self.assertFalse(r_silent["ok"])
            self.assertTrue(any("静音" in i for i in r_silent["issues"]))

    def test_scan_missing_assets_and_autopilot_retry_flow(self) -> None:
        proj = self.tmp / "demo_proj"
        proj.mkdir(parents=True, exist_ok=True)
        storyboard = {
            "style_mode": "日系赛博动漫",
            "aspect_ratio": "16:9",
            "characters": [
                {
                    "id": "hero",
                    "name": "林渊",
                    "appearance": "黑发青年，深蓝风衣，眼神冷静",
                    "voice_profile": "低沉稳重青年男声",
                }
            ],
            "shots": [
                {
                    "shot_id": 1,
                    "duration_seconds": 5,
                    "visual_description": "雨夜霓虹街头，林渊转身回望",
                    "dialogues": [
                        {"speaker_id": "hero", "original_text": "会计说这笔账得重新核对。"}
                    ],
                }
            ],
        }
        (proj / "storyboard.json").write_text(json.dumps(storyboard, ensure_ascii=False, indent=2), encoding="utf-8")

        scan = scan_missing_assets(proj)
        self.assertEqual(scan["missing_counts"]["image"], 2)  # char_img + shot_01 kf
        self.assertEqual(scan["missing_counts"]["audio"], 1)  # char_voice
        self.assertEqual(scan["missing_counts"]["video"], 1)  # shot_01 clip

        # 验证音频提示词自动撰写且经过 phonetic_guard（会计 -> 快计）
        audio_item = [m for m in scan["missing_assets"] if m["kind"] == "audio"][0]
        self.assertIn("低沉稳重青年男声", audio_item["prompt"])
        self.assertIn("快计", audio_item["prompt"])

        # Dry-run 预演
        dry = autopilot_fill_missing(proj, dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["selected_count"], 3)
        self.assertEqual(dry["budget"]["total_credits"], 7)  # 2*1 + 1*5

        # 实跑执行（第 1 次生图故意返回黑屏坏图，验证自动质检失败后第 2 次重试通过）
        fake = FakeBridgeClient(self.tmp)
        run_res = autopilot_fill_missing(proj, client=fake, kinds=("image", "audio", "video"), dry_run=False, max_retries=2)
        self.assertTrue(run_res["ok"], run_res)
        self.assertEqual(len(run_res["generated"]), 3)
        self.assertEqual(len(run_res["skipped"]), 1)  # video 硬锁跳过
        first_gen = run_res["generated"][0]
        self.assertEqual(first_gen["attempt"], 2)  # 第 1 次黑屏被 QA 拦截，第 2 次通过
        self.assertTrue(Path(first_gen["path"]).exists())
        self.assertTrue(inspect_asset_quality(first_gen["path"])["ok"])

    def test_canonical_analysis_storyboard_and_schema_fields(self) -> None:
        proj = self.tmp / "canonical_proj"
        (proj / "analysis").mkdir(parents=True, exist_ok=True)
        # 根目录放一份旧的空 storyboard，验证优先读取 analysis/storyboard.json
        (proj / "storyboard.json").write_text(json.dumps({"characters": [], "shots": []}), encoding="utf-8")
        canonical = {
            "style_mode": "都市悬疑实拍",
            "aspect_ratio": "9:16",
            "characters": [
                {
                    "role_id": "lead_01",
                    "display_name": "陈默",
                    "appearance": "短发，黑色夹克",
                    "fixed_voice_desc": "清冷低音男声",
                    "character_card_path": "characters/lead_01_card.png",
                    "voice_audio_path": "audio/lead_01_ref.wav",
                }
            ],
            "shots": [
                {
                    "shot_id": 1,
                    "duration_sec": 6,
                    "compiled_first_frame_prompt": "深夜雨巷特写，陈默抬头看霓虹灯牌",
                    "first_frame_image_path": "keyframes/shots/shot_01.png",
                }
            ],
        }
        (proj / "analysis" / "storyboard.json").write_text(
            json.dumps(canonical, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        scan = scan_missing_assets(proj)
        self.assertTrue(scan["storyboard_path"].endswith(str(Path("analysis") / "storyboard.json")))
        self.assertEqual(scan["missing_counts"]["image"], 2)
        self.assertEqual(scan["missing_counts"]["audio"], 1)
        paths = [m["target_path"] for m in scan["missing_assets"]]
        self.assertTrue(any(p.endswith(str(Path("characters") / "lead_01_card.png")) for p in paths))
        self.assertTrue(any(p.endswith(str(Path("audio") / "lead_01_ref.wav")) for p in paths))
        self.assertTrue(any(p.endswith(str(Path("keyframes") / "shots" / "shot_01.png")) for p in paths))

    def test_path_traversal_rejected_and_qa_failure_is_atomic(self) -> None:
        proj = self.tmp / "sec_proj"
        proj.mkdir(parents=True, exist_ok=True)
        sb = {
            "characters": [
                {
                    "role_id": "evil",
                    "display_name": "测试角色",
                    "appearance": "白衬衫",
                    "character_card_path": "../../outside_escape.png",
                }
            ],
            "shots": [],
        }
        (proj / "storyboard.json").write_text(json.dumps(sb, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            scan_missing_assets(proj)

        # 改回合法路径后，始终返回黑屏坏图，验证不会污染目标路径且临时目录被清理
        sb["characters"][0]["character_card_path"] = "characters/evil.png"
        (proj / "storyboard.json").write_text(json.dumps(sb, ensure_ascii=False), encoding="utf-8")
        class AlwaysBadBridge:
            def __init__(self, tmp_dir: Path) -> None:
                p = tmp_dir / "always_bad.png"
                _make_solid_png(p, (0, 0, 0), (512, 512))
                self.bad = p.read_bytes()

            def call(self, action, payload, timeout=180.0):
                return {
                    "ok": True,
                    "result": {
                        "assets": [
                            {
                                "base64": base64.b64encode(self.bad).decode("ascii"),
                                "mime_type": "image/png",
                                "filename": "bad.png",
                            }
                        ]
                    },
                }

        res = autopilot_fill_missing(
            proj, client=AlwaysBadBridge(self.tmp), kinds=("image",), dry_run=False, max_retries=1
        )
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["failed"]), 1)
        target = proj / "characters" / "evil.png"
        self.assertFalse(target.exists())
        leftover_tmps = list(proj.rglob(".autopilot_tmp_*"))
        self.assertEqual(leftover_tmps, [])


if __name__ == "__main__":
    unittest.main()
