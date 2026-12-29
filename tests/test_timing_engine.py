"""Tests for module 3: FunASR/sherpa-onnx word timestamps & 1.1x adaptive timing engine."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import asr_client
from core.analyzer import create_starter_storyboard
from core.asr_client import build_word_timestamps_from_sherpa, transcribe_with_word_timestamps
from core.schemas import (
    CharacterPlacement,
    CharacterProfile,
    SceneProfile,
    ShotSpec,
    StoryboardProject,
    load_config,
)
from core.timing_engine import (
    ProjectTimingReport,
    ShotTimingAnalysis,
    analyze_shot_timings,
    calibrate_project_timing,
    parse_time_range,
)
from core.validator import validate_project

REAL_REF = ROOT / "workspace" / "20261225_video2" / "input" / "ref.mp4"
SHERPA_EXE = ROOT / "vendor" / "momentshift" / "tools" / "sherpa-onnx-offline" / "sherpa-onnx-offline.exe"


def _make_project(durations: list[int], ranges: list[str]) -> StoryboardProject:
    shots = [
        ShotSpec(
            shot_id=i + 1,
            scene_id="场景1",
            orig_time_range=ranges[i],
            shot_size="中景",
            camera_move="固定机位",
            action_description="人物表演",
            duration_sec=durations[i],
            time_beats=[f"0-{durations[i]}s：人物表演"] if durations[i] > 8 else [],
            characters=[
                CharacterPlacement(
                    role_id="角色A",
                    depth_layer="中景",
                    horizontal_pos="居中",
                    body_orientation="侧身45度面向右侧",
                    clothing_color="炭黑西装",
                    gaze_target="看向右侧对手",
                )
            ],
        )
        for i in range(len(durations))
    ]
    return StoryboardProject(
        project_name="timing_unit",
        style_mode="写实电影实拍质感",
        ref_video_path="",
        orig_duration_sec=sum(durations),
        ratio="9:16",
        characters=[
            CharacterProfile(
                role_id="角色A",
                orig_feature="主角",
                character_card_path="input/characters/a.png",
                clothing_anchor="炭黑西装",
                voice_audio_path="",
                fixed_vocal_tag="30岁低沉青年男声",
            )
        ],
        scenes=[
            SceneProfile(
                scene_id="场景1",
                name="办公室",
                empty_scene_prompt="办公室内景",
                lighting_time_anchor="恒定暖光",
            )
        ],
        shots=shots,
    )


class TimingEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config(ROOT / "config.yaml")

    def test_config_has_timing_asr_keys(self) -> None:
        timing = self.config["timing"]
        self.assertEqual(timing["asr_duration_multiplier"], 1.1)
        self.assertEqual(timing["asr_pause_threshold_seconds"], 0.45)
        self.assertEqual(timing["max_trailing_dead_air_ratio"], 0.25)

    def test_build_word_timestamps_clusters_by_pause(self) -> None:
        payload = {
            "text": "你好啊再见",
            "tokens": ["你", "好", "啊", "再", "见"],
            "timestamps": [0.0, 0.2, 0.4, 1.1, 1.3],
        }
        parsed = build_word_timestamps_from_sherpa(
            payload, audio_duration_sec=2.5, pause_threshold_sec=0.45
        )
        tokens = parsed["tokens"]
        self.assertEqual(len(tokens), 5)
        self.assertAlmostEqual(tokens[0]["start_sec"], 0.0)
        self.assertAlmostEqual(tokens[0]["end_sec"], 0.2)
        self.assertAlmostEqual(tokens[1]["end_sec"], 0.4)
        # 0.4 -> 1.1 would be 0.7s, capped at +0.25s
        self.assertAlmostEqual(tokens[2]["end_sec"], 0.65)
        self.assertAlmostEqual(tokens[3]["end_sec"], 1.3)
        # last token default 0.22s
        self.assertAlmostEqual(tokens[4]["end_sec"], 1.52)

        utts = parsed["utterances"]
        self.assertEqual(len(utts), 2)
        self.assertEqual(utts[0]["text"], "你好啊")
        self.assertEqual(utts[0]["char_count"], 3)
        self.assertAlmostEqual(utts[0]["start_sec"], 0.0)
        self.assertAlmostEqual(utts[0]["end_sec"], 0.65)
        self.assertAlmostEqual(utts[0]["duration_sec"], 0.65)
        self.assertAlmostEqual(utts[0]["gap_after_sec"], 0.45)
        self.assertEqual(utts[1]["text"], "再见")
        self.assertEqual(utts[1]["char_count"], 2)
        self.assertAlmostEqual(utts[1]["gap_after_sec"], 0.98)
        self.assertEqual(parsed["full_text"], "你好啊再见")

    def test_missing_sherpa_falls_back_to_segments(self) -> None:
        fake_segments = [{"start": 0.5, "end": 1.5, "text": "你好世界"}]
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "clip.mp4"
            media.write_bytes(b"")
            with mock.patch.object(
                asr_client, "_resolve_sherpa_onnx_offline", return_value=(None, Path(tmp))
            ), mock.patch.object(
                asr_client,
                "transcribe_media",
                return_value={
                    "ok": True,
                    "text": "你好世界",
                    "segments": fake_segments,
                    "command": ["MomentShift.exe", "asr"],
                },
            ):
                res = transcribe_with_word_timestamps(media)
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("fallback"))
        self.assertEqual(res["engine"], "momentshift-segments")
        self.assertEqual(len(res["utterances"]), 1)
        self.assertEqual(res["utterances"][0]["text"], "你好世界")
        self.assertAlmostEqual(res["utterances"][0]["start_sec"], 0.5)
        self.assertAlmostEqual(res["utterances"][0]["end_sec"], 1.5)
        self.assertEqual(len(res["tokens"]), 4)

    def test_shot_mapping_and_adaptive_duration(self) -> None:
        utterances = [
            {"start_sec": 0.5, "end_sec": 1.5, "text": "你好啊"},
            {"start_sec": 5.0, "end_sec": 6.0, "text": "再见"},
        ]
        ranges = [
            {"shot_id": 1, "orig_start_sec": 0.0, "orig_end_sec": 10.0, "current_duration_sec": 8},
            {"shot_id": 2, "orig_start_sec": 10.0, "orig_end_sec": 30.0, "current_duration_sec": 7},
            {"shot_id": 3, "orig_start_sec": 30.0, "orig_end_sec": 33.0, "current_duration_sec": 2},
        ]
        analyses = analyze_shot_timings(
            utterances, ranges, multiplier=1.1, min_sec=4, max_sec=15
        )
        self.assertEqual([a.shot_id for a in analyses], [1, 2, 3])

        a1 = analyses[0]
        self.assertEqual(a1.utterance_count, 2)
        self.assertAlmostEqual(a1.speech_start_sec, 0.5)
        self.assertAlmostEqual(a1.speech_end_sec, 6.0)
        self.assertAlmostEqual(a1.speech_span_sec, 5.5)
        self.assertAlmostEqual(a1.speech_active_dur_sec, 2.0)
        self.assertAlmostEqual(a1.internal_pause_sec, 3.5)
        self.assertAlmostEqual(a1.leading_silence_sec, 0.5)
        self.assertAlmostEqual(a1.trailing_silence_sec, 4.0)
        # 5.5 + min(0.5,0.4) + min(4.0,0.8) = 6.7 -> ceil(6.7*1.1)=8
        self.assertAlmostEqual(a1.effective_orig_dur_sec, 6.7)
        self.assertEqual(a1.recommended_duration_sec, 8)
        # dead air = 8 - 5.5*1.1 = 1.95; ratio 0.24375 <= 0.25
        self.assertAlmostEqual(a1.trailing_dead_air_sec, 1.95)
        self.assertFalse(a1.dead_air_risk)

        # Pure action shot: 20s original capped at 6s effective -> ceil(6.6)=7
        a2 = analyses[1]
        self.assertEqual(a2.utterance_count, 0)
        self.assertAlmostEqual(a2.effective_orig_dur_sec, 6.0)
        self.assertEqual(a2.recommended_duration_sec, 7)
        self.assertFalse(a2.dead_air_risk)

        # Tiny shot clamps up to min_sec=4
        a3 = analyses[2]
        self.assertEqual(a3.recommended_duration_sec, 4)

        # Beats are scaled by multiplier, start at 0s and cover recommended duration.
        beats = a1.recommended_time_beats
        self.assertGreaterEqual(len(beats), 4)
        self.assertTrue(beats[0].startswith("0.0-"))
        self.assertTrue(beats[-1].endswith("8.0s：尾端缓冲收稳"))
        self.assertTrue(any("台词「你好啊」" in b for b in beats))
        self.assertTrue(any("台词「再见」" in b for b in beats))
        self.assertTrue(any("句间停顿气口" in b for b in beats))
        self.assertEqual(len(a2.recommended_time_beats), 1)
        self.assertIn("纯动作", a2.recommended_time_beats[0])

    def test_parse_time_range_formats(self) -> None:
        self.assertEqual(parse_time_range("00.00s-06.07s"), (0.0, 6.07))
        self.assertEqual(parse_time_range("14.90s-22.04s"), (14.9, 22.04))
        self.assertEqual(parse_time_range("0:00-0:06"), (0.0, 6.0))
        self.assertEqual(parse_time_range("0:06-1:02.5"), (6.0, 62.5))
        self.assertIsNone(parse_time_range("无效区间"))
        self.assertIsNone(parse_time_range("6s-3s"))

    def test_trailing_dead_air_triggers_validator_warning(self) -> None:
        proj = _make_project([12], ["00.00s-12.00s"])
        proj.shots[0].asr_speech_span_sec = 4.0
        proj.shots[0].asr_recommended_sec = 5
        report = validate_project(proj, self.config, check_files=False)
        codes = {i.code for i in report.warnings}
        self.assertIn("TRAILING_DEAD_AIR_RISK", codes)
        issue = next(i for i in report.warnings if i.code == "TRAILING_DEAD_AIR_RISK")
        self.assertEqual(issue.shot_id, 1)
        self.assertIn("尾端空白", issue.message)

        benign = _make_project([5], ["00.00s-05.00s"])
        benign.shots[0].asr_speech_span_sec = 4.0
        benign.shots[0].asr_recommended_sec = 5
        report2 = validate_project(benign, self.config, check_files=False)
        self.assertNotIn("TRAILING_DEAD_AIR_RISK", {i.code for i in report2.warnings})

    def test_calibrate_project_timing_and_apply(self) -> None:
        proj = _make_project([5, 5], ["00.00s-06.07s", "0:06-0:12"])
        asr_data = {
            "engine": "sherpa-onnx-offline",
            "utterances": [
                {"start_sec": 0.2, "end_sec": 2.0, "text": "你好呀", "char_count": 3}
            ],
        }
        report = calibrate_project_timing(
            proj,
            config=self.config,
            multiplier=1.1,
            asr_data=asr_data,
            apply=True,
            overwrite_beats=True,
        )
        self.assertIsInstance(report, ProjectTimingReport)
        self.assertTrue(report.applied)
        self.assertEqual(report.asr_engine, "sherpa-onnx-offline")
        self.assertEqual(len(report.shots), 2)
        # shot1: span 1.8 + lead 0.2 + trail 0.8 = 2.8 -> ceil(3.08)=4
        self.assertEqual(proj.shots[0].duration_sec, 4)
        self.assertAlmostEqual(proj.shots[0].asr_speech_span_sec, 1.8)
        self.assertEqual(proj.shots[0].asr_recommended_sec, 4)
        self.assertTrue(proj.shots[0].time_beats)
        self.assertTrue(any("台词「你好呀」" in b for b in proj.shots[0].time_beats))
        # shot2 silent 6s -> ceil(6.6)=7
        self.assertEqual(proj.shots[1].duration_sec, 7)
        self.assertEqual(proj.shots[1].asr_speech_span_sec, 0.0)
        self.assertEqual(proj.shots[1].asr_recommended_sec, 7)
        self.assertTrue(proj.shots[1].time_beats)

    def test_calibrate_preserves_existing_beats_without_overwrite(self) -> None:
        proj = _make_project([5], ["00.00s-06.00s"])
        proj.shots[0].time_beats = ["0-5s：人工节拍"]
        report = calibrate_project_timing(
            proj,
            config=self.config,
            asr_data=[{"start_sec": 0.2, "end_sec": 2.0, "text": "你好"}],
            apply=True,
            overwrite_beats=False,
        )
        self.assertEqual(proj.shots[0].time_beats, ["0-5s：人工节拍"])
        self.assertEqual(proj.shots[0].duration_sec, report.shots[0].recommended_duration_sec)

    def test_create_starter_storyboard_with_timing_report(self) -> None:
        timing = ShotTimingAnalysis(
            shot_id=1,
            orig_start_sec=0.0,
            orig_end_sec=6.0,
            orig_shot_dur=6.0,
            current_duration_sec=6,
            speech_start_sec=0.2,
            speech_end_sec=3.0,
            speech_span_sec=2.8,
            effective_orig_dur_sec=3.8,
            recommended_duration_sec=5,
            recommended_time_beats=["0.0-0.2s：起幅静默", "0.2-3.3s：台词「你好呀」", "3.3-5.0s：尾端缓冲收稳"],
            utterance_count=1,
            text="你好呀",
        )
        report = ProjectTimingReport(multiplier=1.1, shots=[timing])
        with tempfile.TemporaryDirectory() as tmp:
            proj = create_starter_storyboard(
                project_name="timing_demo",
                ref_video_path="input/ref.mp4",
                characters_dir=Path(tmp) / "chars",
                voices_dir=Path(tmp) / "voices",
                style_mode="写实电影实拍质感",
                ratio="9:16",
                cuts=[0.0, 6.0],
                orig_duration=12.0,
                timing_report=report,
            )
        self.assertEqual(len(proj.shots), 2)
        self.assertEqual(proj.shots[0].duration_sec, 5)
        self.assertEqual(proj.shots[0].asr_speech_span_sec, 2.8)
        self.assertEqual(proj.shots[0].asr_recommended_sec, 5)
        self.assertEqual(proj.shots[0].time_beats, timing.recommended_time_beats)
        self.assertEqual(proj.shots[0].dialogues[0].time_range, "0-5s")

    def test_shot_spec_asr_fields_backward_compatible(self) -> None:
        proj = _make_project([5], ["00.00s-05.00s"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "storyboard.json"
            proj.save(path)
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["shots"][0].pop("asr_speech_span_sec", None)
            raw["shots"][0].pop("asr_recommended_sec", None)
            path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
            loaded = StoryboardProject.load(path)
        self.assertEqual(loaded.shots[0].asr_speech_span_sec, 0.0)
        self.assertEqual(loaded.shots[0].asr_recommended_sec, 0)

    def test_timing_calibrate_cli(self) -> None:
        name = f"timing_cli_tmp_{uuid.uuid4().hex[:8]}"
        pdir = ROOT / "workspace" / name
        try:
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "analysis").mkdir(parents=True, exist_ok=True)
            proj = _make_project([5, 6], ["00.00s-10.00s", "10.00s-18.00s"])
            proj.project_name = name
            proj.save(pdir / "analysis" / "storyboard.json")

            tbl = subprocess.run(
                [sys.executable, str(ROOT / "run.py"), "timing-calibrate", name],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(tbl.returncode, 0, tbl.stderr)
            self.assertIn("尾端空白风险", tbl.stdout)
            self.assertIn("2 | 10.00-18.00s", tbl.stdout)

            js = subprocess.run(
                [sys.executable, str(ROOT / "run.py"), "timing-calibrate", name, "--apply", "--json"],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(js.returncode, 0, js.stderr)
            report = json.loads(js.stdout)
            self.assertTrue(report["applied"])
            self.assertEqual(len(report["shots"]), 2)
            # Both shots are silent: 10s->cap6*1.1=6.6 ceil7; 8s->cap6*1.1 ceil7.
            self.assertEqual([s["recommended_duration_sec"] for s in report["shots"]], [7, 7])
            loaded = StoryboardProject.load(pdir / "analysis" / "storyboard.json")
            self.assertEqual([s.duration_sec for s in loaded.shots], [7, 7])
            self.assertEqual([s.asr_recommended_sec for s in loaded.shots], [7, 7])
            self.assertTrue(all(s.time_beats for s in loaded.shots))
        finally:
            shutil.rmtree(pdir, ignore_errors=True)

    @unittest.skipUnless(
        REAL_REF.is_file() and SHERPA_EXE.is_file(),
        "workspace ref.mp4 or sherpa-onnx-offline.exe not present",
    )
    def test_real_funasr_word_timestamps_readonly(self) -> None:
        res = transcribe_with_word_timestamps(
            REAL_REF,
            config=self.config,
            model="paraformer-large",
            pause_threshold_sec=0.45,
            timeout=180,
        )
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(res["engine"], "sherpa-onnx-offline")
        self.assertFalse(res.get("fallback"))
        self.assertGreater(res["audio_duration_sec"], 55.0)
        self.assertLess(res["audio_duration_sec"], 75.0)
        self.assertGreater(len(res["tokens"]), 100)
        self.assertGreater(len(res["utterances"]), 1)
        for tok in res["tokens"][:5]:
            self.assertIn("token", tok)
            self.assertLess(tok["start_sec"], tok["end_sec"])
        last = res["tokens"][-1]
        self.assertAlmostEqual(last["end_sec"] - last["start_sec"], 0.22, places=2)
        self.assertIn("王总", res["full_text"])
        self.assertEqual(res["full_text"], "".join(t["token"] for t in res["tokens"]))


if __name__ == "__main__":
    unittest.main()
