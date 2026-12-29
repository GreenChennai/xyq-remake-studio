"""Tests for the conservative Chinese polyphone / rare-character phonetic guard (Module 4)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.phonetic_guard import (
    HIGH_RISK_POLYPHONES,
    SINGLE_READING_HOMOPHONES,
    guard_dialogue,
    load_overrides,
    verify_homophone_table,
)
from core.prompt_compiler import (
    compile_video_prompt,
    compile_video_prompt_with_audit,
)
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


def _make_project(
    dialogue_text: str = "王总，您公司还招会计吗？",
    fallback: str = "无",
) -> StoryboardProject:
    return StoryboardProject(
        project_name="phonetic_unit_demo",
        style_mode="写实电影实拍质感（自然肤质、拒绝 AI 过度磨皮塑料感）",
        ref_video_path="input/ref.mp4",
        orig_duration_sec=6.0,
        ratio="9:16",
        characters=[
            CharacterProfile(
                role_id="角色A",
                display_name="张姐",
                orig_feature="黑西装女老板",
                character_card_path="input/characters/role_a.png",
                clothing_anchor="炭黑西装白衬衫",
                fixed_vocal_tag="30岁低沉女声",
            ),
            CharacterProfile(
                role_id="角色B",
                display_name="王总",
                orig_feature="浅蓝衬衫男老板",
                character_card_path="input/characters/role_b.png",
                clothing_anchor="浅蓝衬衫",
                fixed_vocal_tag="35岁清亮男声",
            ),
        ],
        scenes=[
            SceneProfile(
                scene_id="场景1",
                name="办公室",
                empty_scene_prompt="旧办公桌与账本凭证",
                lighting_time_anchor="恒定室内暖黄主光",
            )
        ],
        shots=[
            ShotSpec(
                shot_id=1,
                scene_id="场景1",
                orig_time_range="0-6s",
                shot_size="中景",
                camera_move="固定镜头",
                action_description="角色A坐在办公桌后打电话",
                duration_sec=6,
                characters=[
                    CharacterPlacement(
                        role_id="角色A",
                        depth_layer="中景",
                        horizontal_pos="居中",
                        body_orientation="面向镜头偏左",
                        clothing_color="炭黑西装",
                        gaze_target="看向画面左侧",
                    )
                ],
                dialogues=[
                    DialogueLine(
                        shot_id=1,
                        time_range="0-4s",
                        speaker_id="角色A",
                        evidence="正脸张嘴",
                        original_text=dialogue_text,
                        pronunciation_fallback=fallback,
                        listeners_state="",
                    )
                ],
                spatial_state=SpatialCameraState(),
            )
        ],
    )


class PhoneticGuardTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # Homophone table & override self-validation
    # ------------------------------------------------------------------
    def test_verify_homophone_table_builtin_and_overrides(self) -> None:
        errors = verify_homophone_table()
        self.assertEqual(errors, [], "\n".join(errors))
        # Built-in table is non-trivially populated.
        self.assertGreaterEqual(len(SINGLE_READING_HOMOPHONES), 40)
        # Table must cover common alternate polyphone readings.
        self.assertEqual(SINGLE_READING_HOMOPHONES["hang2"], "航")
        self.assertEqual(SINGLE_READING_HOMOPHONES["kuai4"], "快")

        overrides = load_overrides()
        self.assertTrue(overrides["phrase_rules"])
        self.assertTrue(overrides["rare_char_rules"])
        self.assertIn("一行", overrides["phrase_rules"])
        self.assertIn("一行人", overrides["exempt_phrases"])

        # Deliberately broken tables must be rejected by the verifier.
        bad_tone = verify_homophone_table(table={"kuai3": "快"}, overrides={})
        self.assertTrue(bad_tone)
        poly_char = verify_homophone_table(table={"hang2": "行"}, overrides={})
        self.assertTrue(poly_char)
        wrong_tone = verify_homophone_table(table={"hang2": "银"}, overrides={})
        self.assertTrue(wrong_tone)

    def test_verify_rejects_bad_override_rule(self) -> None:
        bad = {
            "phrase_rules": {"忖度": "寸夺"},  # cǔn vs cùn: tone mismatch
            "rare_char_rules": {"僭越": "见越"},  # 见 is polyphonic
            "exempt_phrases": [],
            "custom_homophones": {"hang2": "银"},
        }
        errors = verify_homophone_table(overrides=bad)
        self.assertGreaterEqual(len(errors), 3)

    # ------------------------------------------------------------------
    # Community-verified phrase rules
    # ------------------------------------------------------------------
    def test_community_polyphone_phrases(self) -> None:
        cases = [
            ("会计", "快计"),
            ("出差", "出拆"),
            ("银行", "银航"),
            ("投降", "投祥"),
            ("打折", "打哲"),
            ("角色", "决色"),
            ("回调", "回掉"),
            ("权重", "权众"),
            ("残差", "残插"),
            ("露面", "漏面"),
            ("处理", "楚理"),
            ("校对", "叫对"),
        ]
        for src, expected in cases:
            with self.subTest(src=src):
                res = guard_dialogue(src)
                self.assertEqual(res.safe_text, expected)
                self.assertTrue(res.replacements)
                self.assertEqual(res.original_text, src)
                self.assertEqual(res.replacements[0].source, src)
                self.assertEqual(res.replacements[0].replacement, expected)
                self.assertTrue(res.replacements[0].pinyin)
                self.assertTrue(res.replacements[0].reason)

        # Typical sentence context.
        res = guard_dialogue("你们财务不是请假，就是出差，我还以为你们没财务呢。")
        self.assertIn("出拆", res.safe_text)
        self.assertIn("请架", res.safe_text)
        self.assertNotIn("出差", res.safe_text)
        self.assertEqual(res.original_text, "你们财务不是请假，就是出差，我还以为你们没财务呢。")
        reasons = " | ".join(r.reason for r in res.replacements)
        self.assertIn("phrase_rule", reasons)

    def test_longest_match_prefers_full_phrase(self) -> None:
        res = guard_dialogue("还信用卡")
        self.assertEqual(res.safe_text, "环信用卡")
        self.assertEqual(len(res.replacements), 1)

    def test_rare_char_rules_and_toggle(self) -> None:
        cases = [
            ("掣肘", "彻肘"),
            ("睚眦", "牙字"),
            ("谄媚", "产媚"),
            ("僭越", "剑越"),
            ("桎梏", "智固"),
            ("赧然", "腩然"),
            ("岿然", "亏然"),
            ("踉跄", "亮炝"),
        ]
        for src, expected in cases:
            with self.subTest(src=src):
                self.assertEqual(guard_dialogue(src).safe_text, expected)

        res = guard_dialogue("掣肘", config={"replace_rare_chars": False})
        self.assertEqual(res.safe_text, "掣肘")
        self.assertEqual(res.replacements, [])

    # ------------------------------------------------------------------
    # Conservative protections
    # ------------------------------------------------------------------
    def test_exempt_phrases_protected(self) -> None:
        for phrase in ["行为", "行动", "行驶", "执行", "进行", "一行人", "行人", "不行", "行不行", "还有", "还是", "地方", "目的", "觉得", "不得", "得到"]:
            with self.subTest(phrase=phrase):
                res = guard_dialogue(phrase)
                self.assertEqual(res.safe_text, phrase)
                self.assertEqual(res.replacements, [])

        # Exemption protects only its own span; other phrases still get guarded.
        res = guard_dialogue("执行归还")
        self.assertTrue(res.safe_text.startswith("执行"))
        self.assertIn("归环", res.safe_text)

        # 一行人 must not be partially rewritten by the 一行 rule.
        res2 = guard_dialogue("一行人")
        self.assertEqual(res2.safe_text, "一行人")

    def test_character_name_exempt_terms_protected(self) -> None:
        text = "角色A的会计来了"
        without_guard = guard_dialogue(text)
        self.assertEqual(without_guard.safe_text, "决色A的快计来了")

        res = guard_dialogue(text, exempt_terms=["角色A"])
        self.assertEqual(res.safe_text, "角色A的快计来了")
        self.assertTrue(all(r.source == "会计" for r in res.replacements))

    def test_structural_particles_never_modified(self) -> None:
        text = "他看着我们的吗呢吧啊呀哇哪嘛"
        res = guard_dialogue(text)
        self.assertEqual(res.safe_text, text)
        self.assertEqual(res.replacements, [])
        # High-risk 着 in a sentence must remain untouched while 会计 is replaced.
        res2 = guard_dialogue("他看着会计")
        self.assertEqual(res2.safe_text, "他看着快计")

    def test_digit_followed_by_zhi_gets_pause(self) -> None:
        res = guard_dialogue("24只要")
        self.assertEqual(res.safe_text, "24，只要")
        self.assertEqual(len(res.replacements), 1)
        self.assertEqual(res.replacements[0].source, "只")
        self.assertEqual(res.replacements[0].replacement, "，只")
        self.assertEqual(res.replacements[0].index, 2)

        # Measure-word usage is left untouched.
        self.assertEqual(guard_dialogue("3只猫").safe_text, "3只猫")

    def test_layer2_context_polyphone_replacement(self) -> None:
        res = guard_dialogue("请假")
        self.assertEqual(res.safe_text, "请架")
        self.assertEqual(res.replacements[0].pinyin, "jia4")
        self.assertIn("context_polyphone", res.replacements[0].reason)

        res2 = guard_dialogue("音乐")
        self.assertEqual(res2.safe_text, "音越")
        self.assertEqual(res2.replacements[0].replacement, "越")

        # Default-reading usage must not be touched even if char is high-risk.
        self.assertEqual(guard_dialogue("重要").safe_text, "重要")

    def test_custom_homophones_extension(self) -> None:
        # Default built-in picks 航 for hang2.
        self.assertEqual(guard_dialogue("排行").safe_text, "排航")
        with tempfile.TemporaryDirectory() as tmp:
            override_path = Path(tmp) / "custom_overrides.json"
            override_path.write_text(
                json.dumps(
                    {
                        "phrase_rules": {},
                        "rare_char_rules": {},
                        "exempt_phrases": [],
                        "custom_homophones": {"hang2": "杭"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            res = guard_dialogue(
                "排行",
                config={"enabled": True, "overrides_path": str(override_path), "replace_rare_chars": True},
            )
            self.assertEqual(res.safe_text, "排杭")
            self.assertEqual(res.replacements[0].replacement, "杭")

    def test_high_risk_polyphone_set_contains_required_chars(self) -> None:
        required = set("折行还重降差教称落数处地长调角给露血乘藏奇切只乐觉着得传假率参弹校")
        self.assertTrue(required.issubset(HIGH_RISK_POLYPHONES))

    # ------------------------------------------------------------------
    # prompt_compiler integration
    # ------------------------------------------------------------------
    def test_compile_video_prompt_guard_and_disable_flag(self) -> None:
        config = load_config(ROOT / "config.yaml")
        self.assertTrue(config["phonetic_guard"]["enabled"])
        self.assertEqual(config["phonetic_guard"]["strategy"], "conservative")

        proj = _make_project("王总，您公司还招会计吗？")
        shot = proj.shots[0]
        prompt, audit = compile_video_prompt_with_audit(proj, shot, config=config)
        self.assertIn("快计", prompt)
        self.assertNotIn("还招会计吗？", prompt)
        self.assertEqual(shot.dialogues[0].original_text, "王总，您公司还招会计吗？")
        self.assertTrue(audit)
        self.assertEqual(audit[0]["safe_text"], "王总，您公司还招快计吗？")

        prompt_disabled = compile_video_prompt(
            proj, shot, config=config, disable_phonetic_guard=True
        )
        self.assertIn("还招会计吗？", prompt_disabled)
        self.assertNotIn("快计", prompt_disabled)

        # Default when config has no phonetic_guard block -> no replacement (backward compatible).
        proj2 = _make_project("会计")
        prompt_plain = compile_video_prompt(proj2, proj2.shots[0])
        self.assertIn("会计", prompt_plain)
        self.assertNotIn("快计", prompt_plain)

    def test_compile_prompt_protects_character_names_and_keeps_fallback(self) -> None:
        config = load_config(ROOT / "config.yaml")
        proj = _make_project("角色A说会计来了", fallback="无")
        prompt = compile_video_prompt(proj, proj.shots[0], config=config)
        self.assertIn("角色A说快计来了", prompt)
        self.assertNotIn("决色A", prompt)

        # Existing pronunciation_fallback (number expansion) continues to be honored.
        proj2 = _make_project("王总80万，先结40万行不行？", fallback="王总八十万，先结四十万行不行？")
        prompt2 = compile_video_prompt(proj2, proj2.shots[0], config=config)
        self.assertIn("王总八十万，先结四十万行不行？", prompt2)
        self.assertEqual(
            proj2.shots[0].dialogues[0].original_text, "王总80万，先结40万行不行？"
        )

        # Guard also applies on top of a pronunciation_fallback that still has polyphones.
        proj3 = _make_project("原句", fallback="出差")
        prompt3 = compile_video_prompt(proj3, proj3.shots[0], config=config)
        self.assertIn("出拆", prompt3)

    def test_cli_no_phonetic_replace_flags_exist(self) -> None:
        from run import build_parser

        parser = build_parser()
        for command in ("validate", "prepare", "gen-videos"):
            args = parser.parse_args([command, "demo", "--no-phonetic-replace"])
            self.assertTrue(args.no_phonetic_replace)

    # ------------------------------------------------------------------
    # Read-only CLI check against the real workspace project
    # ------------------------------------------------------------------
    def test_phonetic_check_workspace_video2_read_only(self) -> None:
        project_name = "20261225_video2"
        pdir = ROOT / "workspace" / project_name
        sb_path = pdir / "analysis" / "storyboard.json"
        if not sb_path.exists():
            self.skipTest(f"workspace project missing: {sb_path}")

        def _snapshot() -> dict[str, str]:
            snap: dict[str, str] = {}
            for p in sorted(pdir.rglob("*")):
                if p.is_file():
                    snap[str(p.relative_to(pdir))] = hashlib.sha256(p.read_bytes()).hexdigest()
            return snap

        before = _snapshot()
        proc = subprocess.run(
            [sys.executable, str(ROOT / "run.py"), "phonetic-check", project_name, "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        after = _snapshot()
        self.assertEqual(before, after, "phonetic-check must not modify workspace files")

        items = payload["items"]
        self.assertEqual(payload["checked_lines"], len(items))
        self.assertGreater(payload["checked_lines"], 0)
        joined_safe = "\n".join(x["safe_text"] for x in items)
        joined_orig = "\n".join(x["original_text"] for x in items)
        self.assertIn("快计", joined_safe)
        self.assertIn("出拆", joined_safe)
        self.assertIn("会计", joined_orig)
        self.assertIn("出差", joined_orig)
        self.assertIn("请假", joined_orig)
        # Original text must remain verbatim in the report.
        self.assertTrue(all(x["original_text"] != x["safe_text"] for x in items if x["changed"]))
        reasons = [r["reason"] for x in items for r in x["replacements"]]
        self.assertTrue(any("会计→快计" in r for r in reasons))
        self.assertTrue(any("出差→出拆" in r for r in reasons))

    def test_phonetic_check_text_cli(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "run.py"), "phonetic-check", "--text", "会计出差", "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(payload["items"][0]["safe_text"], "快计出拆")
        self.assertEqual(payload["items"][0]["original_text"], "会计出差")

        # Human-readable output also works.
        proc2 = subprocess.run(
            [sys.executable, str(ROOT / "run.py"), "phonetic-check", "--text", "银行"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn("银航", proc2.stdout)
        self.assertIn("原文", proc2.stdout)
        self.assertIn("替换", proc2.stdout)


if __name__ == "__main__":
    unittest.main()
