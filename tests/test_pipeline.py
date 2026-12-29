"""Zero-credit end-to-end automated tests for xyq-remake-studio."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.assembler import assemble_master_video, generate_contact_sheet
from core.env_utils import find_ffmpeg, probe_media_duration
from core.keyframe_manager import build_keyframe_review_html, export_host_agent_image_tasks
from core.prompt_compiler import compile_first_frame_prompt, compile_video_prompt
from core.schemas import (
    CharacterPlacement,
    CharacterProfile,
    DialogueLine,
    SceneProfile,
    ShotSpec,
    SpatialCameraState,
    StoryboardProject,
    load_config,
)
from core.validator import validate_project


def _make_valid_project(orig_duration: float = 12.0) -> StoryboardProject:
    return StoryboardProject(
        project_name="unit_test_demo",
        style_mode="写实电影实拍质感（自然肤质、拒绝 AI 过度磨皮塑料感）",
        ref_video_path="input/ref.mp4",
        orig_duration_sec=orig_duration,
        ratio="9:16",
        characters=[
            CharacterProfile(
                role_id="角色A",
                orig_feature="黑西装男老板",
                character_card_path="input/characters/role_a.png",
                clothing_anchor="炭黑西装白衬衫",
                voice_audio_path="input/voices/role_a.wav",
                fixed_vocal_tag="30岁低沉青年男声，略带磁性，中速清晰",
            ),
            CharacterProfile(
                role_id="角色B",
                orig_feature="浅蓝衬衫男下属",
                character_card_path="input/characters/role_b.png",
                clothing_anchor="浅蓝衬衫深灰长裤",
                voice_audio_path="input/voices/role_b.wav",
                fixed_vocal_tag="26岁清亮男声，语调干脆",
            ),
            CharacterProfile(
                role_id="角色C",
                orig_feature="米白套装女助理",
                character_card_path="input/characters/role_c.png",
                clothing_anchor="米白西装套装",
                voice_audio_path="",
                fixed_vocal_tag="25岁温和女声，咬字清楚",
            ),
        ],
        scenes=[
            SceneProfile(
                scene_id="场景1",
                name="高管办公室",
                empty_scene_prompt="暖色调实木办公桌、皮质座椅、落地窗、绿植与文件夹层次分明",
                lighting_time_anchor="恒定室内暖黄主光，窗外固定傍晚黄昏晚霞，全片严禁昼夜切换与色温漂移",
            )
        ],
        shots=[
            ShotSpec(
                shot_id=1,
                scene_id="场景1",
                orig_time_range="00.00s-06.00s",
                shot_size="中景",
                camera_move="缓慢推进",
                action_description="角色A放下文件夹抬眼看向角色B开口质问",
                duration_sec=7,
                characters=[
                    CharacterPlacement(
                        role_id="角色A",
                        depth_layer="中景",
                        horizontal_pos="居中偏左",
                        body_orientation="坐在红木桌后面向右侧角色B",
                        clothing_color="炭黑西装白衬衫",
                        gaze_target="目光紧盯画面右侧角色B的眼睛",
                    ),
                    CharacterPlacement(
                        role_id="角色B",
                        depth_layer="中景",
                        horizontal_pos="右侧",
                        body_orientation="站在桌前左侧45度面向角色A",
                        clothing_color="浅蓝衬衫深灰长裤",
                        gaze_target="低头看向桌面合同文件",
                    ),
                ],
                dialogues=[
                    DialogueLine(
                        shot_id=1,
                        time_range="0-6s",
                        speaker_id="角色A",
                        evidence="正脸张嘴",
                        original_text="这份方案里的核心报价为什么比昨天高出整整两成，你现在给我解释清楚。",
                        pronunciation_fallback="无",
                        listeners_state="右侧角色B保持闭嘴低头倾听并微微点头",
                    )
                ],
                spatial_state=SpatialCameraState(
                    lens_focal="35mm",
                    camera_base="continuous steadicam tracking shot",
                    axis_180="角色A在screen-left，角色B在screen-right",
                    screen_left_to_right=["角色A", "角色B"],
                    start_framing="中景双人桌前对峙",
                    end_framing="微推至角色A中近景",
                    transition_strategy="clean_keyframe",
                ),
                is_final_shot=False,
            ),
            ShotSpec(
                shot_id=2,
                scene_id="场景1",
                orig_time_range="06.00s-12.00s",
                shot_size="中景",
                camera_move="轻微横移",
                action_description="角色B抬头诚恳解释，角色A与角色C在一旁静听并收尾",
                duration_sec=8,
                characters=[
                    CharacterPlacement(
                        role_id="角色A",
                        depth_layer="前景",
                        horizontal_pos="左侧",
                        body_orientation="背身过肩虚化面向右侧",
                        clothing_color="炭黑西装白衬衫",
                        gaze_target="目光落在画面右侧角色B脸上",
                        is_ots_foreground=True,
                    ),
                    CharacterPlacement(
                        role_id="角色B",
                        depth_layer="中景",
                        horizontal_pos="居中偏右",
                        body_orientation="面向左侧角色A摊手解释",
                        clothing_color="浅蓝衬衫深灰长裤",
                        gaze_target="直视画面左侧角色A的眼睛",
                    ),
                    CharacterPlacement(
                        role_id="角色C",
                        depth_layer="背景",
                        horizontal_pos="最右侧",
                        body_orientation="站在书柜旁面向桌前",
                        clothing_color="米白西装套装",
                        gaze_target="视线看向画面中央的合同",
                    ),
                ],
                dialogues=[
                    DialogueLine(
                        shot_id=2,
                        time_range="0-6.5s",
                        speaker_id="角色B",
                        evidence="正脸张嘴",
                        original_text="因为客户临时要求把交付周期压缩一半，我们不得不加派两组人手通宵赶工。",
                        pronunciation_fallback="无",
                        listeners_state="左侧角色A与右侧角色C全程保持闭嘴倾听",
                    )
                ],
                spatial_state=SpatialCameraState(
                    lens_focal="35mm",
                    camera_base="continuous steadicam tracking shot",
                    axis_180="保持角色A在screen-left，角色B在screen-right不跨轴",
                    screen_left_to_right=["角色A", "角色B", "角色C"],
                    start_framing="承接上镜过肩中景",
                    end_framing="角色B说完后微顿收尾",
                    transition_strategy="clean_keyframe",
                ),
                is_final_shot=True,
            ),
        ],
    )


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(ROOT / "config.yaml")

    def test_valid_storyboard_passes_with_tail_cushion(self) -> None:
        # 12s orig -> target 13.2-14.4s; total here is 15s (within soft tail cushion -> WARNING, still PASS!)
        proj = _make_valid_project(orig_duration=12.0)
        for s in proj.shots:
            compile_first_frame_prompt(proj, s, sanitize=False)
            compile_video_prompt(proj, s, sanitize=False)
        report = validate_project(proj, self.config, check_files=False)
        self.assertTrue(report.passed, report.format_text())
        codes = {i.code for i in report.warnings}
        self.assertIn("TOTAL_DURATION_CUSHION", codes)

    def test_inflated_duration_blocked(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[0].duration_sec = 14  # way over formula + inflated total
        proj.shots[1].duration_sec = 14
        report = validate_project(proj, self.config, check_files=False)
        codes = {i.code for i in report.errors}
        self.assertIn("TOTAL_DURATION_INFLATED", codes)
        self.assertIn("SHOT_DURATION_OVER_ALLOCATED", codes)
        self.assertIn("MISSING_TIME_BEATS", codes)

    def test_3plus_closeup_and_vague_plural_and_gaze_blocked(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        shot2 = proj.shots[1]
        shot2.shot_size = "大特写"
        shot2.characters[1].gaze_target = ""
        shot2.compiled_first_frame_prompt = "大特写，同事们站在办公室里，portrait looking at camera"
        report = validate_project(proj, self.config, check_files=False)
        codes = {i.code for i in report.errors}
        self.assertIn("CLOSEUP_WITH_3PLUS_CHARS", codes)
        self.assertIn("MISSING_GAZE_TARGET", codes)
        self.assertIn("VAGUE_PLURAL", codes)
        self.assertIn("CAMERA_LOOK_TRIGGER", codes)

    def test_raw_tail_frame_blocked(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[1].spatial_state.transition_strategy = "raw_tail_frame"
        report = validate_project(proj, self.config, check_files=False)
        codes = {i.code for i in report.errors}
        self.assertIn("RAW_TAIL_FRAME_FORBIDDEN", codes)

    def test_moderation_opt_in_only(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[0].action_description = "桌上有一抹血红印记，气氛诡异"
        raw_p = compile_first_frame_prompt(proj, proj.shots[0], sanitize=False)
        self.assertIn("血红", raw_p)
        self.assertIn("诡异", raw_p)

        san_p = compile_first_frame_prompt(proj, proj.shots[0], sanitize=True)
        self.assertNotIn("血红", san_p)
        self.assertIn("暗红色", san_p)
        self.assertIn("神秘奇特", san_p)

    def test_host_agent_export_and_html_gallery(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "demo"
            prompts_dir = export_host_agent_image_tasks(proj, pdir, self.config, sanitize=False)
            self.assertTrue((prompts_dir / "scene_场景1.md").exists())
            self.assertTrue((prompts_dir / "shot_01.md").exists())
            self.assertTrue((prompts_dir / "shot_02.md").exists())
            html_path = build_keyframe_review_html(proj, pdir)
            self.assertTrue(html_path.exists())
            self.assertIn("闸门 2", html_path.read_text(encoding="utf-8"))

    def test_ffmpeg_contact_sheet_and_untrimmed_assembly(self) -> None:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self.skipTest("FFmpeg not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            c1 = tdir / "shot_01.mp4"
            c2 = tdir / "shot_02.mp4"
            for clip, dur, color in [(c1, 2.0, "blue"), (c2, 2.5, "green")]:
                subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={color}:s=320x240:d={dur}",
                        "-f",
                        "lavfi",
                        "-i",
                        f"sine=frequency=440:duration={dur}",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-shortest",
                        str(clip),
                    ],
                    capture_output=True,
                    check=True,
                )
            sheet = generate_contact_sheet(c1, tdir / "sheet.jpg")
            self.assertIsNotNone(sheet)
            self.assertTrue(sheet.exists())

            master = assemble_master_video([c1, c2], tdir / "final.mp4", normalize_lufs=-16.0)
            self.assertTrue(master.exists())
            total_dur = probe_media_duration(master)
            self.assertIsNotNone(total_dur)
            # Full natural duration preserved (~4.5s), never hard-trimmed
            self.assertGreaterEqual(total_dur, 4.3)

    def test_voice_prompts_and_bind_assets(self) -> None:
        from core.voice_manager import bind_voice_assets, export_voice_prompts

        proj = _make_valid_project(orig_duration=12.0)
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "demo_voice"
            md_path = export_voice_prompts(proj, pdir)
            self.assertTrue(md_path.exists())
            content = md_path.read_text(encoding="utf-8")
            self.assertIn("角色A", content)
            self.assertIn("小云雀网页端声音生成提示词", content)

            voices_dir = pdir / "input" / "voices"
            (voices_dir / "角色A.mp3").write_bytes(b"fake-mp3-data")
            (voices_dir / "角色B_母带.wav").write_bytes(b"fake-wav-data")

            summary = bind_voice_assets(proj, pdir)
            bound_roles = {item["role_id"] for item in summary["bound"]}
            self.assertEqual(bound_roles, {"角色A", "角色B"})
            self.assertEqual(summary["missing"], ["角色C"])
            self.assertTrue(proj.get_character("角色A").voice_audio_path.endswith("角色A.mp3"))
            self.assertTrue(proj.get_character("角色B").voice_audio_path.endswith("角色B_母带.wav"))

    def test_native_exe_resolution_and_safe_cmd_arg_order(self) -> None:
        from core.env_utils import _resolve_native_pippit_exe
        from core.xyq_client import XYQClient

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cmd_shim = root / "pippit-tool-cli.CMD"
            cmd_shim.write_text("@echo off\n", encoding="utf-8")
            native_exe = root / "node_modules" / "@pippit-dev" / "cli" / "bin" / "pippit-tool-cli.exe"
            native_exe.parent.mkdir(parents=True, exist_ok=True)
            native_exe.write_bytes(b"MZ")
            resolved = _resolve_native_pippit_exe(cmd_shim)
            self.assertEqual(Path(resolved), native_exe)

            client = XYQClient(self.config, dry_run=True)
            client.cli_path = str(cmd_shim)
            res = client.submit_video(
                prompt="第一行\n第二行",
                first_frame_image="shot_01.png",
                character_images=["char_a.png"],
                audio_files=["a.wav"],
                duration=10,
                ratio="16:9",
                model="seedance2.0_fast_vision",
            )
            cmd = res.command or []
            # --image and --audio MUST appear BEFORE --prompt, and .cmd prompt MUST be single-line
            self.assertLess(cmd.index("--image"), cmd.index("--prompt"))
            self.assertLess(cmd.index("--audio"), cmd.index("--prompt"))
            prompt_val = cmd[cmd.index("--prompt") + 1]
            self.assertNotIn("\n", prompt_val)

    def test_quoted_dialogue_vague_plural_allowed_while_visual_blocked(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[0].dialogues[0].original_text = "我看大家这一年都挺辛苦的，准备组织大家出去旅游。"
        proj.shots[0].compiled_first_frame_prompt = compile_first_frame_prompt(proj, proj.shots[0])
        proj.shots[0].compiled_video_prompt = compile_video_prompt(proj, proj.shots[0])
        self.assertIn("图片1", proj.shots[0].compiled_video_prompt)
        report = validate_project(proj, self.config, check_files=False)
        codes = {i.code for i in report.errors}
        self.assertNotIn("VAGUE_PLURAL", codes)

        # Unquoted visual description containing 大家 MUST still be blocked
        proj.shots[0].compiled_video_prompt += "\n画面中大家围坐在桌子旁。"
        report2 = validate_project(proj, self.config, check_files=False)
        self.assertIn("VAGUE_PLURAL", {i.code for i in report2.errors})

    def test_ffmpeg_xfade_and_selective_direct_cut_assembly(self) -> None:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self.skipTest("FFmpeg not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            clips = []
            for idx, color in enumerate(["blue", "green", "red"], start=1):
                p = tdir / f"shot_{idx:02d}.mp4"
                subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={color}:s=320x240:d=2.0",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:duration=2.05",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        str(p),
                    ],
                    capture_output=True,
                    check=True,
                )
                clips.append(p)
            master = assemble_master_video(
                clips,
                tdir / "final_xfade.mp4",
                normalize_lufs=-16.0,
                xfade_duration=0.4,
                no_xfade_after={2},
            )
            self.assertTrue(master.exists())
            dur = probe_media_duration(master)
            self.assertIsNotNone(dur)
            # 3 clips * ~2.0s - 1 xfade of 0.4s (shot 2->3 is direct cut) ~= 5.6s
            self.assertGreaterEqual(dur, 5.2)
            self.assertLessEqual(dur, 5.9)

    # ------------------------------------------------------------------
    # Transition strategy system
    # ------------------------------------------------------------------
    def _make_five_shot_project(self) -> StoryboardProject:
        proj = _make_valid_project(orig_duration=40.0)
        base = copy.deepcopy(proj.shots[0])
        shots = []
        for sid in range(1, 6):
            s = copy.deepcopy(base)
            s.shot_id = sid
            s.scene_id = "场景1"
            s.duration_sec = 6
            s.is_final_shot = sid == 5
            s.dialogues[0].shot_id = sid
            s.dialogues = [copy.deepcopy(s.dialogues[0])] if sid == 1 else []
            s.time_beats = []
            s.spatial_state.transition_strategy = "clean_keyframe"
            s.spatial_state.transition_device = ""
            s.spatial_state.hidden_cut_device = ""
            s.spatial_state.transition_duration_sec = 0.0
            s.washed_tail_image_path = ""
            shots.append(s)
        proj.shots = shots
        return proj

    def test_transition_aliases_and_plan(self) -> None:
        from core.transitions import (
            build_transition_plan,
            canonical_transition,
            resolve_boundary,
        )

        self.assertEqual(canonical_transition("hidden_cut"), "occlusion_wipe")
        self.assertEqual(canonical_transition("washed_tail_frame"), "one_take")
        self.assertEqual(canonical_transition("raw_tail_frame"), "raw_tail_frame")

        proj = self._make_five_shot_project()
        # 1->2: occlusion wipe (outgoing on shot 1)
        proj.shots[0].spatial_state.transition_strategy = "hidden_cut"
        proj.shots[0].spatial_state.hidden_cut_device = "角色B转身，衣角自左向右快速扫过镜头并完全遮满画面"
        # 2->3: clean keyframe
        # 3->4: dissolve
        proj.shots[2].spatial_state.transition_strategy = "dissolve"
        # 4->5: one_take (incoming on shot 5)
        proj.shots[4].spatial_state.transition_strategy = "washed_tail_frame"
        proj.shots[4].spatial_state.transition_device = "同场无缝尾帧续接"

        b = resolve_boundary(proj.shots[0], proj.shots[1], self.config)
        self.assertEqual(b["strategy"], "occlusion_wipe")
        self.assertEqual(b["kind"], "cut")
        b2 = resolve_boundary(proj.shots[3], proj.shots[4], self.config)
        self.assertEqual(b2["strategy"], "one_take")
        self.assertEqual(b2["source"], "incoming")
        self.assertEqual(b2["kind"], "cut")

        plan = build_transition_plan(proj, self.config)
        self.assertEqual([p["strategy"] for p in plan], ["occlusion_wipe", "clean_keyframe", "dissolve", "one_take"])
        self.assertEqual([p["kind"] for p in plan], ["cut", "cut", "xfade", "cut"])
        self.assertEqual(plan[2]["xfade_name"], "fade")
        self.assertAlmostEqual(plan[2]["duration"], 0.4)

        # Legacy global --xfade softens clean_keyframe/angle_shift but NEVER direct-only strategies.
        plan2 = build_transition_plan(proj, self.config, global_xfade=0.4)
        self.assertEqual([p["kind"] for p in plan2], ["cut", "xfade", "xfade", "cut"])
        plan3 = build_transition_plan(proj, self.config, global_xfade=0.4, no_xfade_after={2})
        self.assertEqual(plan3[1]["kind"], "cut")
        self.assertTrue(plan3[1]["overridden"])

    def test_compiler_injects_transition_clauses_and_passes_validation(self) -> None:
        from core.transitions import build_transition_plan
        from core.workflow import format_transition_plan_lines

        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[0].spatial_state.transition_strategy = "occlusion_wipe"
        proj.shots[0].spatial_state.transition_device = "角色B转身，衣角自左向右快速扫过镜头并完全遮满画面"
        for s in proj.shots:
            compile_first_frame_prompt(proj, s, sanitize=False)
            compile_video_prompt(proj, s, sanitize=False, config=self.config)
        self.assertIn("结尾衔接", proj.shots[0].compiled_video_prompt)
        self.assertIn("完全遮满", proj.shots[0].compiled_video_prompt)
        self.assertIn("开头衔接", proj.shots[1].compiled_video_prompt)
        self.assertIn("衣角", proj.shots[1].compiled_video_prompt)
        report = validate_project(proj, self.config, check_files=False)
        self.assertTrue(report.passed, report.format_text())
        lines = format_transition_plan_lines(proj, self.config)
        self.assertEqual(len(lines), 1)
        self.assertIn("遮挡", lines[0])

        # one_take incoming continuation
        proj2 = _make_valid_project(orig_duration=12.0)
        proj2.shots[1].spatial_state.transition_strategy = "one_take"
        proj2.shots[1].spatial_state.transition_device = "同场景尾帧续接"
        for s in proj2.shots:
            compile_first_frame_prompt(proj2, s, sanitize=False)
            compile_video_prompt(proj2, s, sanitize=False, config=self.config)
        self.assertIn("结尾锁定", proj2.shots[0].compiled_video_prompt)
        self.assertIn("一镜到底续接", proj2.shots[1].compiled_video_prompt)
        self.assertIn("尾帧低幅度高清洗图重绘", proj2.shots[1].compiled_first_frame_prompt)
        report2 = validate_project(proj2, self.config, check_files=False)
        self.assertTrue(report2.passed, report2.format_text())

        # angle_shift same-scene perspective change
        proj3 = _make_valid_project(orig_duration=12.0)
        proj3.shots[0].spatial_state.transition_strategy = "angle_shift"
        proj3.shots[0].spatial_state.transition_device = "从正打中景切到过肩反打，机位抬高15°"
        for s in proj3.shots:
            compile_first_frame_prompt(proj3, s, sanitize=False)
            compile_video_prompt(proj3, s, sanitize=False, config=self.config)
        self.assertIn("同场景换视角首帧", proj3.shots[1].compiled_first_frame_prompt)
        self.assertIn("开头衔接（同场景换视角）", proj3.shots[1].compiled_video_prompt)
        self.assertIn("结尾衔接（同场景换视角）", proj3.shots[0].compiled_video_prompt)
        report3 = validate_project(proj3, self.config, check_files=False)
        self.assertTrue(report3.passed, report3.format_text())

    def test_transition_validator_rules(self) -> None:
        # Missing occlusion device
        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[0].spatial_state.transition_strategy = "occlusion_wipe"
        proj.shots[0].spatial_state.transition_device = ""
        proj.shots[0].spatial_state.hidden_cut_device = ""
        report = validate_project(proj, self.config, check_files=False)
        self.assertIn("MISSING_TRANSITION_DEVICE", {i.code for i in report.errors})

        # one_take on first shot
        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[0].spatial_state.transition_strategy = "one_take"
        report = validate_project(proj, self.config, check_files=False)
        self.assertIn("ONETAKE_ON_FIRST_SHOT", {i.code for i in report.errors})

        # one_take across different scenes
        proj = _make_valid_project(orig_duration=12.0)
        proj.scenes.append(
            SceneProfile(
                scene_id="场景2",
                name="走廊",
                empty_scene_prompt="空走廊",
                lighting_time_anchor="同一室内暖黄光，严禁昼夜切换",
            )
        )
        proj.shots[1].scene_id = "场景2"
        proj.shots[1].spatial_state.transition_strategy = "washed_tail_frame"
        report = validate_project(proj, self.config, check_files=False)
        self.assertIn("ONETAKE_SCENE_MISMATCH", {i.code for i in report.errors})

        # angle_shift must keep same scene in next shot
        proj = _make_valid_project(orig_duration=12.0)
        proj.scenes.append(
            SceneProfile(
                scene_id="场景2",
                name="走廊",
                empty_scene_prompt="空走廊",
                lighting_time_anchor="同一室内暖黄光，严禁昼夜切换",
            )
        )
        proj.shots[0].spatial_state.transition_strategy = "angle_shift"
        proj.shots[0].spatial_state.transition_device = "正打切反打"
        proj.shots[1].scene_id = "场景2"
        report = validate_project(proj, self.config, check_files=False)
        self.assertIn("ANGLE_SHIFT_SCENE_MISMATCH", {i.code for i in report.errors})

        # Unknown strategy
        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[0].spatial_state.transition_strategy = "fancy_unknown_cut"
        report = validate_project(proj, self.config, check_files=False)
        self.assertIn("UNKNOWN_TRANSITION_STRATEGY", {i.code for i in report.errors})

        # washed tail pointing at raw tail frame forbidden
        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[1].spatial_state.transition_strategy = "one_take"
        proj.shots[1].washed_tail_image_path = "keyframes/raw_tails/shot_01_raw_tail.png"
        report = validate_project(proj, self.config, check_files=False)
        self.assertIn("RAW_TAIL_FRAME_FORBIDDEN", {i.code for i in report.errors})

    # ------------------------------------------------------------------
    # Asset prep & handoff
    # ------------------------------------------------------------------
    def test_prepare_exports_character_cards_and_handoff(self) -> None:
        from core.keyframe_manager import collect_asset_status, write_asset_handoff

        proj = _make_valid_project(orig_duration=12.0)
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "prep_demo"
            prompts_dir = export_host_agent_image_tasks(proj, pdir, self.config)
            char_md = prompts_dir / "char_角色A.md"
            self.assertTrue(char_md.exists(), "missing character card prompt export")
            content = char_md.read_text(encoding="utf-8")
            self.assertIn("角色A", content)
            self.assertIn("炭黑", content)  # clothing anchor present

            status = collect_asset_status(proj, pdir)
            self.assertFalse(status["all_ready"])
            self.assertEqual(len(status["missing"]["character_cards"]), 3)
            self.assertEqual(len(status["missing"]["scene_images"]), 1)
            self.assertEqual(len(status["missing"]["first_frames"]), 2)

            handoff = write_asset_handoff(proj, pdir, self.config, status=status)
            text = handoff.read_text(encoding="utf-8")
            for needle in ("小云雀", "即梦", "保存到", "需上传的素材", "角色A", "场景空镜图", "先提供给 AI 的素材清单"):
                self.assertIn(needle, text)

            # Create dummy assets under the temp project dir -> all ready
            for ch in proj.characters:
                path = pdir / "input" / "characters" / f"{ch.role_id}.png"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"img")
                ch.character_card_path = str(path)
            for sc in proj.scenes:
                p = pdir / "keyframes" / "scenes" / f"{sc.scene_id}.png"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"img")
                sc.empty_scene_image_path = str(p)
            for shot in proj.shots:
                p = pdir / "keyframes" / "shots" / f"shot_{shot.shot_id:02d}.png"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"img")
                shot.first_frame_image_path = str(p)
            status2 = collect_asset_status(proj, pdir)
            self.assertTrue(status2["all_ready"], status2["missing"])
            handoff2 = write_asset_handoff(proj, pdir, self.config, status=status2)
            self.assertIn("所有生成类素材均已就绪", handoff2.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Workflow state / auto self-check / clip review
    # ------------------------------------------------------------------
    def test_workflow_state_transitions(self) -> None:
        from core.workflow import WorkflowState

        with tempfile.TemporaryDirectory() as tmp:
            state = WorkflowState(Path(tmp) / "workflow_state.json")
            self.assertEqual(state.mode, "")
            state.set_mode("per_shot")
            state.approve(1, "首镜OK")
            self.assertTrue(state.first_clip_approved)
            self.assertTrue(state.is_approved(1))
            state.reject(2, "角色B表情太夸张")
            self.assertEqual(state.active_feedback(2), "角色B表情太夸张")
            state.approve(2, "改好了")
            self.assertEqual(state.active_feedback(2), "")
            state.reject(1, "首镜重做")
            self.assertFalse(state.first_clip_approved)
            self.assertEqual(state.mode, "")
            self.assertTrue(state.is_approved(2))  # rejecting shot1 does not wipe others' approval
            state.save()
            # reload persistence
            state2 = WorkflowState.load(tmp)
            self.assertEqual(state2.active_feedback(1), "首镜重做")

    def test_auto_check_pass_and_review_html(self) -> None:
        from core.workflow import auto_check_clip, build_clip_review_html

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self.skipTest("FFmpeg not installed")
        proj = _make_valid_project(orig_duration=12.0)
        shot = copy.deepcopy(proj.shots[0])
        shot.duration_sec = 2
        shot.dialogues = []  # silent clip is acceptable
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "clip_demo"
            clips = pdir / "clips"
            clips.mkdir(parents=True, exist_ok=True)
            clip = clips / "shot_01.mp4"
            subprocess.run(
                [
                    ffmpeg, "-y",
                    "-f", "lavfi", "-i", "color=c=blue:s=180x320:r=24:d=2.0",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(clip),
                ],
                capture_output=True,
                check=True,
            )
            result = auto_check_clip(proj, shot, clip)
            fails = [c for c in result["checks"] if c["status"] == "FAIL"]
            self.assertTrue(result["ok"], f"unexpected FAIL: {fails}")
            html_path = build_clip_review_html(proj, pdir, shot, result, {}, self.config, mode="")
            self.assertTrue(html_path.exists())
            doc = html_path.read_text(encoding="utf-8")
            self.assertIn("首镜谨慎闸门", doc)
            self.assertIn("自动自检", doc)
            self.assertIn("shot_01.mp4", doc)
            self.assertIn("人工 / 宿主 Agent 逐项核对清单", doc)

            # A wrong aspect-ratio clip must be flagged FAIL
            bad = clips / "bad.mp4"
            subprocess.run(
                [
                    ffmpeg, "-y",
                    "-f", "lavfi", "-i", "color=c=red:s=320x240:r=24:d=2.0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(bad),
                ],
                capture_output=True,
                check=True,
            )
            bad_result = auto_check_clip(proj, shot, bad)
            self.assertFalse(bad_result["ok"])
            self.assertTrue(any(c["name"] == "画面比例" and c["status"] == "FAIL" for c in bad_result["checks"]))

    # ------------------------------------------------------------------
    # Assembly: per-boundary plan + silent clips
    # ------------------------------------------------------------------
    def test_ffmpeg_assembly_with_transition_plan_and_silent_clip(self) -> None:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self.skipTest("FFmpeg not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            clips = []
            for idx, (color, with_audio) in enumerate(
                [("blue", True), ("green", True), ("red", False), ("yellow", True)], start=1
            ):
                p = tdir / f"shot_{idx:02d}.mp4"
                cmd = [
                    ffmpeg, "-y",
                    "-f", "lavfi", "-i", f"color=c={color}:s=180x320:r=24:d=1.5",
                ]
                if with_audio:
                    cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1.5"]
                cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
                if with_audio:
                    cmd += ["-c:a", "aac", "-shortest"]
                else:
                    cmd += ["-an"]
                cmd.append(str(p))
                subprocess.run(cmd, capture_output=True, check=True)
                clips.append(p)

            plan = [
                {"boundary_index": 0, "kind": "xfade", "xfade_name": "fade", "duration": 0.3},
                {"boundary_index": 1, "kind": "cut", "xfade_name": "", "duration": 0.0},
                {"boundary_index": 2, "kind": "xfade", "xfade_name": "fadeblack", "duration": 0.3},
            ]
            out = assemble_master_video(
                clips, tdir / "final_plan.mp4", normalize_lufs=None, transition_plan=plan
            )
            self.assertTrue(out.exists())
            dur = probe_media_duration(out)
            self.assertIsNotNone(dur)
            # 4 clips * ~1.49s - 0.3 - 0.3 ~= 5.36s
            self.assertGreater(dur, 4.8)
            self.assertLess(dur, 5.9)

            # Old global xfade on cuts too (legacy test with --xfade)
            legacy = assemble_master_video(
                clips[:2], tdir / "legacy_xfade.mp4", normalize_lufs=None, xfade_duration=0.3
            )
            self.assertTrue(legacy.exists())

    # ------------------------------------------------------------------
    # CLI gate: blocked / paused without hitting network
    # ------------------------------------------------------------------
    def test_cli_first_clip_gate_blocked_and_paused_paths(self) -> None:
        proj_name = f"_ut_gate_{uuid.uuid4().hex[:8]}"
        pdir = ROOT / "workspace" / proj_name
        try:
            proj = _make_valid_project(orig_duration=12.0)
            proj.project_name = proj_name
            sb_path = pdir / "analysis" / "storyboard.json"
            sb_path.parent.mkdir(parents=True, exist_ok=True)
            # First-frame files must exist for check_files validation in non-dry-run gate paths.
            for shot in proj.shots:
                p = pdir / "keyframes" / "shots" / f"shot_{shot.shot_id:02d}.png"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"img")
                shot.first_frame_image_path = str(p)
            for ch in proj.characters:
                p = pdir / "input" / "characters" / f"{ch.role_id}.png"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"img")
                ch.character_card_path = str(p)
            for sc in proj.scenes:
                p = pdir / "keyframes" / "scenes" / f"{sc.scene_id}.png"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"img")
                sc.empty_scene_image_path = str(p)
            proj.save(sb_path)

            def run_cli(*args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, str(ROOT / "run.py"), *args],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                )

            # 1) shot 2 blocked before first-clip gate approval
            res = run_cli("gen-videos", proj_name, "--shot", "2")
            self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
            self.assertIn("首镜谨慎闸门", res.stderr)

            # 2) approve-clip shot 1 without --mode asks for user mode choice
            (pdir / "clips").mkdir(parents=True, exist_ok=True)
            (pdir / "clips" / "shot_01.mp4").write_bytes(b"fake")
            res = run_cli("approve-clip", proj_name, "--shot", "1")
            self.assertEqual(res.returncode, 1)
            self.assertIn("NEED_USER_CHOICE", res.stdout)

            # 3) rejecting shot 1 records feedback + resets state & job status
            res = run_cli("reject-clip", proj_name, "--shot", "1", "--feedback", "角色A表情太僵")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            state = json.loads((pdir / "workflow_state.json").read_text(encoding="utf-8"))
            self.assertIn("角色A表情太僵", state["rejected_feedback"]["1"]["feedback"])

            # 4) gate not approved but shot_01 succeeded -> paused with review page, no network
            jobs = {
                "shot_01": {
                    "status": "succeeded",
                    "output_path": str(pdir / "clips" / "shot_01.mp4"),
                    "model": self.config["video_generation"]["model"],
                }
            }
            (pdir / "clips" / "jobs_state.json").write_text(
                json.dumps(jobs, ensure_ascii=False), encoding="utf-8"
            )
            res = run_cli("gen-videos", proj_name)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("PAUSED · 首镜谨慎闸门", res.stdout)
            self.assertIn("approve-clip", res.stdout)

            # 5) approve with --force (fake clip fails auto-check) records mode
            res = run_cli("approve-clip", proj_name, "--shot", "1", "--mode", "per_shot", "--force")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            state = json.loads((pdir / "workflow_state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["mode"], "per_shot")
            self.assertTrue(state["first_clip_approved"])
            self.assertIn("1", state["approved_shots"])
            jobs_after = json.loads((pdir / "clips" / "jobs_state.json").read_text(encoding="utf-8"))
            self.assertEqual(jobs_after["shot_01"]["status"], "succeeded")

            # 6) per_shot next gen should pause on shot 2 (missing clip) -> would submit network,
            #    so only test that --shot 2 now passes gate check but stops at validation/network? Skip.
        finally:
            shutil.rmtree(pdir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Pre-production Task Brief (开工前任务简报)
    # ------------------------------------------------------------------
    def test_render_task_brief_markdown_includes_image_previews_and_splicing(self) -> None:
        from core.analyzer import render_task_brief_markdown

        proj = _make_valid_project(orig_duration=12.0)
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "brief_demo"
            card_path = pdir / "input" / "characters" / "角色A.jpeg"
            card_path.parent.mkdir(parents=True, exist_ok=True)
            card_path.write_bytes(b"fake-jpg")
            proj.characters[0].character_card_path = str(card_path)
            proj.characters[0].voice_anchor_mode = "audio_file"
            proj.shots[0].spatial_state.transition_strategy = "cut_scene"
            proj.shots[1].spatial_state.transition_strategy = "one_take"

            md = render_task_brief_markdown(
                proj,
                self.config,
                base_dir=pdir / "analysis",
                video_model="Seedance 2.0 Fast VIP",
                credit_budget="500 积分以内",
                cover_title="深夜便利店的秘密",
            )
            self.assertIn("开工前任务简报", md)
            self.assertIn("Seedance 2.0 Fast VIP", md)
            self.assertIn("500 积分以内", md)
            self.assertIn("![", md)  # Markdown image preview for character card
            self.assertIn("使用上一镜头的尾帧洗图", md)
            self.assertIn("MomentShift", md)
            self.assertIn("/artboard", md)
            self.assertIn("深夜便利店的秘密", md)

    # ------------------------------------------------------------------
    # Clean Two-Part Missing Assets Pack & Return-Folder Harvesting
    # ------------------------------------------------------------------
    def test_missing_assets_pack_and_collect_handoff_outputs(self) -> None:
        from core.keyframe_manager import (
            collect_asset_status,
            collect_handoff_outputs,
            write_missing_assets_pack,
        )

        proj = _make_valid_project(orig_duration=12.0)
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "pack_demo"
            # Provide 角色A card already so it should be copied into 参考素材/ when shots need it
            card_a = pdir / "input" / "characters" / "角色A.png"
            card_a.parent.mkdir(parents=True, exist_ok=True)
            card_a.write_bytes(b"card-a-bytes")
            proj.characters[0].character_card_path = str(card_a)
            # Mark 角色A as needing an audio voice anchor that does not exist yet
            proj.characters[0].voice_audio_path = ""

            pack = write_missing_assets_pack(proj, pdir, self.config)
            prompt_md = Path(pack["prompt_md"])
            refs_dir = Path(pack["refs_dir"])
            return_dir = Path(pack["return_dir"])

            self.assertTrue(prompt_md.is_file())
            self.assertTrue(refs_dir.is_dir())
            self.assertTrue(return_dir.is_dir())

            # Existing 角色A card must be copied into 参考素材/ for easy drag-and-drop
            copied_files = [p.name for p in refs_dir.iterdir() if p.is_file()]
            self.assertTrue(any("角色A" in n for n in copied_files), f"copied={copied_files}")

            # Prompt file must have both Part 1 (platform Agent master prompt) and Part 2 (individual prompts)
            md_text = prompt_md.read_text(encoding="utf-8")
            self.assertIn("第一部分", md_text)
            self.assertIn("第二部分", md_text)
            self.assertIn("角色锚定音效", md_text)
            self.assertIn("角色B", md_text)
            self.assertIn("场景空镜", md_text)

            # Simulate user dropping generated outputs into 生成结果回填/
            (return_dir / "角色B.png").write_bytes(b"gen-char-b")
            (return_dir / "角色A.wav").write_bytes(b"gen-voice-a")
            (return_dir / "场景1.png").write_bytes(b"gen-scene-1")
            (return_dir / "shot_01.png").write_bytes(b"gen-shot-1")

            harvest = collect_handoff_outputs(proj, pdir)
            self.assertGreaterEqual(len(harvest["imported"]), 4, harvest)
            self.assertEqual(harvest["unmatched"], [])
            self.assertTrue((pdir / "input" / "characters" / "role_b.png").is_file())
            self.assertTrue((pdir / "input" / "voices" / "角色A.wav").is_file())
            self.assertTrue((pdir / "keyframes" / "scenes" / "场景1.png").is_file())
            self.assertTrue((pdir / "keyframes" / "shots" / "shot_01.png").is_file())

            status_after = collect_asset_status(proj, pdir)
            self.assertNotIn("角色A", [m["role_id"] for m in status_after["missing"]["voices"]])
            self.assertEqual(len(status_after["missing"]["scene_images"]), 0)

    # ------------------------------------------------------------------
    # MomentShift ASR Integration
    # ------------------------------------------------------------------
    def test_asr_compare_transcript_to_expected(self) -> None:
        from core.asr_client import MOMENTSHIFT_ASR_MODELS, compare_transcript_to_expected

        self.assertTrue(any(m["id"] == "paraformer-large" for m in MOMENTSHIFT_ASR_MODELS))

        # Exact/near match -> PASS
        res_pass = compare_transcript_to_expected("别动，把箱子放下！", ["别动，把箱子放下。"])
        self.assertEqual(res_pass["status"], "PASS")
        self.assertGreaterEqual(res_pass["similarity"], 0.9)

        # Silent expected + silent recognized -> PASS
        res_silent = compare_transcript_to_expected("", [])
        self.assertEqual(res_silent["status"], "PASS")

        # Silent expected + unexpected speech -> WARN
        res_unexp = compare_transcript_to_expected("多出来一句旁白", [])
        self.assertEqual(res_unexp["status"], "WARN")

        # Expected speech + empty recognized -> FAIL
        res_empty = compare_transcript_to_expected("", ["你到底是谁？"])
        self.assertEqual(res_empty["status"], "FAIL")

        # Repetition suspect -> WARN or FAIL (never PASS)
        res_rep = compare_transcript_to_expected(
            "你到底是谁你到底是谁你到底是谁",
            ["你到底是谁？"],
        )
        self.assertIn(res_rep["status"], ("WARN", "FAIL"))

    # ------------------------------------------------------------------
    # Step 5: Dual-Aspect Movie Poster Covers + /artboard Handoff
    # ------------------------------------------------------------------
    def test_cover_manager_exports_zero_text_dual_prompts_and_artboard_spec(self) -> None:
        from core.cover_manager import compile_cover_bg_prompts, export_cover_package

        proj = _make_valid_project(orig_duration=12.0)
        compiled = compile_cover_bg_prompts(
            proj,
            title="雨夜反转",
            subtitle="一分钟悬疑短剧",
            story_hook="两人在走廊对峙，隐藏的真相即将揭晓",
        )
        p34 = compiled["cover_3x4"]["prompt"]
        p43 = compiled["cover_4x3"]["prompt"]

        self.assertEqual(compiled["cover_3x4"]["size"], "1080x1440")
        self.assertEqual(compiled["cover_4x3"]["size"], "1440x1080")
        self.assertIn("严禁", p34)
        self.assertIn("NO text", p34)
        self.assertIn("/artboard", p34)
        self.assertIn("严禁", p43)
        self.assertIn("NO text", p43)

        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "cover_demo"
            prompts_md, spec_json = export_cover_package(
                proj, pdir, self.config, title="雨夜反转", subtitle="一分钟悬疑短剧"
            )
            self.assertTrue(prompts_md.is_file())
            self.assertTrue(spec_json.is_file())
            spec = json.loads(spec_json.read_text(encoding="utf-8"))
            self.assertEqual(spec["title"], "雨夜反转")
            self.assertEqual(spec["cover_3x4"]["ratio"], "3:4")
            self.assertEqual(spec["cover_4x3"]["ratio"], "4:3")


    # ------------------------------------------------------------------
    # Regression tests for review fixes
    # ------------------------------------------------------------------
    def test_audio_anchor_index_only_counts_existing_files(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        shot = proj.shots[0]
        shot.dialogues.append(
            DialogueLine(
                shot_id=1,
                time_range="5-6s",
                speaker_id="角色B",
                evidence="正脸张嘴",
                original_text="嗯",
                pronunciation_fallback="无",
                listeners_state="角色A保持闭嘴倾听",
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            voice_b = Path(tmp) / "role_b.wav"
            voice_b.write_bytes(b"fake-wav")
            # 角色A path ("input/voices/role_a.wav") does not exist on disk.
            proj.get_character("角色A").voice_audio_path = str(Path(tmp) / "missing_a.wav")
            proj.get_character("角色B").voice_audio_path = str(voice_b)
            prompt = compile_video_prompt(proj, shot, config=self.config)
        self.assertIn("角色B音色严格参考音频1", prompt)
        self.assertIn("角色A 固定声学特征", prompt)
        self.assertNotIn("音频2", prompt)

    def test_collect_handoff_updates_one_take_washed_tail_extension(self) -> None:
        from core.keyframe_manager import collect_handoff_outputs

        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[1].spatial_state.transition_strategy = "one_take"
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "handoff_ext_demo"
            return_dir = pdir / "handoff" / "待补素材包" / "生成结果回填"
            return_dir.mkdir(parents=True, exist_ok=True)
            (return_dir / "shot_02.jpg").write_bytes(b"jpg-data")
            res = collect_handoff_outputs(proj, pdir)
            self.assertEqual(len(res["imported"]), 1)
            shot2 = proj.shots[1]
            self.assertTrue(shot2.first_frame_image_path.endswith(".jpg"))
            self.assertEqual(
                Path(shot2.washed_tail_image_path), Path(shot2.first_frame_image_path)
            )

    def test_validator_sanitized_lighting_anchor_not_false_positive(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        proj.scenes[0].lighting_time_anchor = "恒定室内暖黄主光，窗外血红晚霞，全片严禁昼夜切换"
        for s in proj.shots:
            compile_first_frame_prompt(proj, s, sanitize=True)
            compile_video_prompt(proj, s, sanitize=True, config=self.config)
        report_ok = validate_project(proj, self.config, check_files=False, sanitize=True)
        self.assertNotIn("LIGHTING_ANCHOR_DRIFT", {i.code for i in report_ok.errors})
        report_bad = validate_project(proj, self.config, check_files=False, sanitize=False)
        self.assertIn("LIGHTING_ANCHOR_DRIFT", {i.code for i in report_bad.errors})

    def test_schema_atomic_save_and_unknown_fields_tolerated(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        with tempfile.TemporaryDirectory() as tmp:
            sb = Path(tmp) / "storyboard.json"
            data = proj.to_dict()
            data["characters"][0]["agent_note"] = "外部备注"
            data["shots"][0]["extra_field"] = {"foo": 1}
            sb.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            loaded = StoryboardProject.load(sb)
            self.assertEqual(loaded.shots[0].shot_id, 1)
            loaded.save(sb)
            self.assertFalse(sb.with_suffix(".json.tmp").exists())
            self.assertEqual(json.loads(sb.read_text(encoding="utf-8"))["project_name"], "unit_test_demo")

    def test_asr_parse_json_payload_handles_bom_and_non_dict(self) -> None:
        from core.asr_client import _parse_json_payload

        self.assertEqual(_parse_json_payload('\ufeff{"ok": true}'), {"ok": True})
        self.assertEqual(_parse_json_payload("[1, 2, 3]"), {})
        self.assertEqual(_parse_json_payload('log line\n{"a": 1}'), {"a": 1})

    def test_voice_bind_substring_boundary_avoids_wrong_role(self) -> None:
        from core.voice_manager import bind_voice_assets

        proj = _make_valid_project(orig_duration=12.0)
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "voice_boundary"
            voices_dir = pdir / "input" / "voices"
            voices_dir.mkdir(parents=True, exist_ok=True)
            (voices_dir / "角色AB_母带.wav").write_bytes(b"other-role")
            summary = bind_voice_assets(proj, pdir)
            self.assertIn("角色A", summary["missing"])
            self.assertFalse(
                proj.get_character("角色A").voice_audio_path.endswith("角色AB_母带.wav")
            )

            (voices_dir / "角色A_母带.wav").write_bytes(b"role-a")
            summary2 = bind_voice_assets(proj, pdir)
            self.assertNotIn("角色A", summary2["missing"])
            self.assertTrue(proj.get_character("角色A").voice_audio_path.endswith("角色A_母带.wav"))

    def test_validator_duplicate_shot_id_and_mouth_synonyms(self) -> None:
        proj = _make_valid_project(orig_duration=12.0)
        proj.shots[1].shot_id = 1
        report = validate_project(proj, self.config, check_files=False)
        self.assertIn("DUPLICATE_SHOT_ID", {i.code for i in report.errors})

        proj2 = _make_valid_project(orig_duration=12.0)
        proj2.shots[1].dialogues[0].listeners_state = "左侧角色A与右侧角色C全程保持沉默倾听"
        proj2.shots[1].dialogues.append(
            DialogueLine(
                shot_id=2,
                time_range="7-8s",
                speaker_id="角色A",
                evidence="画外音OS",
                original_text="好的",
                listeners_state="角色B与角色C保持沉默倾听",
            )
        )
        for s in proj2.shots:
            compile_first_frame_prompt(proj2, s, sanitize=False)
            compile_video_prompt(proj2, s, sanitize=False, config=self.config)
        report2 = validate_project(proj2, self.config, check_files=False)
        self.assertNotIn("MISSING_MUTUAL_EXCLUSION_MOUTH", {i.code for i in report2.errors})


if __name__ == "__main__":
    unittest.main()
