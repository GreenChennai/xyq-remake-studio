"""测试 core/credit_estimator.py：模型目录、模糊查找、最便宜模型、积分估算与实时同步。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.credit_estimator import CreditEstimator, DEFAULT_PRICING_PATH


class CreditEstimatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.est = CreditEstimator.from_file(DEFAULT_PRICING_PATH)

    def test_catalog_loads_all_four_kinds(self) -> None:
        self.assertGreaterEqual(len(self.est.list_models("image")), 15)
        self.assertGreaterEqual(len(self.est.list_models("video")), 10)
        self.assertGreaterEqual(len(self.est.list_models("audio")), 1)
        self.assertGreaterEqual(len(self.est.list_models("agent")), 4)

    def test_cheapest_image_model_is_1_credit(self) -> None:
        m = self.est.get_cheapest_model("image")
        self.assertEqual(m["credits_per_image"], 1)
        self.assertTrue(m["verified_live"])

    def test_cheapest_video_model_is_seedance_1_0_fast(self) -> None:
        m = self.est.get_cheapest_model("video")
        self.assertEqual(m["credits_per_second"], 2.0)
        self.assertIn("1.0 Fast", m["name"])

    def test_fuzzy_model_lookup_by_alias_and_substring(self) -> None:
        m1 = self.est.find_model("4.0美感版", kind="image")
        self.assertIsNotNone(m1)
        self.assertEqual(m1["credits_per_image"], 1)

        m2 = self.est.find_model("SD 2.0 Fast VIP", kind="video")
        self.assertIsNotNone(m2)
        self.assertEqual(m2["credits_per_second"], 6.0)

        m3 = self.est.find_model("Seedance 2.5", kind="video")
        self.assertIsNotNone(m3)
        self.assertEqual(m3["credits_per_second"], 20.0)

    def test_estimate_image_cost_with_resolution_scaling(self) -> None:
        e2k = self.est.estimate_image_cost("Seedream 4.0 美感版", count=3, resolution="2K")
        self.assertEqual(e2k["credits_per_image"], 1)
        self.assertEqual(e2k["total_credits"], 3)

        e4k = self.est.estimate_image_cost("Seedream 4.0 美感版", count=3, resolution="4K")
        self.assertEqual(e4k["credits_per_image"], 2)
        self.assertEqual(e4k["total_credits"], 6)

    def test_estimate_video_cost_per_second_and_resolution(self) -> None:
        v720 = self.est.estimate_video_cost("Seedance 2.0 Fast VIP", duration_seconds=10, resolution="720P", count=2)
        self.assertEqual(v720["credits_per_second"], 6.0)
        self.assertEqual(v720["credits_per_clip"], 60)
        self.assertEqual(v720["total_credits"], 120)

        v1080 = self.est.estimate_video_cost("Seedance 2.0 Fast VIP", duration_seconds=10, resolution="1080P", count=1)
        self.assertEqual(v1080["credits_per_second"], 9.0)
        self.assertEqual(v1080["total_credits"], 90)

    def test_estimate_project_plan_and_savings(self) -> None:
        plan = self.est.estimate_project_plan(
            [
                {"kind": "image", "model": "Seedream 5.0 Pro", "count": 4, "label": "人物卡"},
                {"kind": "video", "model": "Seedance 2.5", "duration_seconds": 5, "count": 2, "label": "镜头视频"},
                {"kind": "audio", "count": 2, "label": "角色音色"},
            ],
            current_balance=500,
        )
        # 4*8 + 2*(5*20) + 2*5 = 32 + 200 + 10 = 242
        self.assertEqual(plan["total_credits"], 242)
        # cheapest: 4*1 + 2*(5*2) + 2*5 = 4 + 20 + 10 = 34
        self.assertEqual(plan["cheapest_alternative_credits"], 34)
        self.assertEqual(plan["potential_savings"], 208)
        self.assertTrue(plan["balance_sufficient"])
        self.assertEqual(plan["remaining_balance"], 258)

    def test_sync_from_discovery_updates_and_adds_models(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="xyq_price_sync_"))
        try:
            copy_path = tmp / "pricing.json"
            shutil.copy2(DEFAULT_PRICING_PATH, copy_path)
            est = CreditEstimator.from_file(copy_path)
            discovery = {
                "ok": True,
                "result": {
                    "modes": {
                        "image": {
                            "probed_models": [
                                {"name": "Seedream 4.0 美感版", "estimated_credits": 2},
                                {"name": "Future Image Model X", "estimated_credits": 4},
                            ]
                        },
                        "video": {
                            "probed_models": [
                                {"name": "Seedance 2.0 Mini", "estimated_credits": 50, "duration_seconds": 10},
                            ]
                        },
                    }
                },
            }
            summary = est.sync_from_discovery(discovery, save=True)
            self.assertEqual(summary["updated_image_models"], 1)
            self.assertEqual(summary["updated_video_models"], 1)
            self.assertIn("Future Image Model X", summary["added_models"])

            reloaded = CreditEstimator.from_file(copy_path)
            self.assertEqual(reloaded.find_model("Seedream 4.0 美感版", "image")["credits_per_image"], 2)
            self.assertEqual(reloaded.find_model("Future Image Model X", "image")["credits_per_image"], 4)
            self.assertEqual(reloaded.find_model("Seedance 2.0 Mini", "video")["credits_per_second"], 5.0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_sync_from_real_mode_details_structure(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="xyq_price_sync_md_"))
        try:
            copy_path = tmp / "pricing.json"
            shutil.copy2(DEFAULT_PRICING_PATH, copy_path)
            est = CreditEstimator.from_file(copy_path)
            discovery = {
                "ok": True,
                "result": {
                    "modes": ["图片生成", "视频生成", "音频生成"],
                    "mode_details": {
                        "图片生成": {
                            "probed_models": [
                                {"name": "Seedream 4.0 美感版", "estimated_credits": 1},
                                {"name": "Live New Image Model", "estimated_credits": 3},
                            ]
                        },
                        "视频生成": {
                            "probed_models": [
                                {"name": "Seedance 2.0 Fast VIP", "estimated_credits": 30, "duration_seconds": 5},
                            ]
                        },
                        "音频生成": {
                            "probed_models": [
                                {"name": "Seed Audio 2.0", "estimated_credits": 4},
                            ]
                        },
                    },
                },
            }
            summary = est.sync_from_discovery(discovery, save=True)
            self.assertEqual(summary["updated_image_models"], 1)
            self.assertEqual(summary["updated_video_models"], 1)
            self.assertIn("Live New Image Model", summary["added_models"])
            reloaded = CreditEstimator.from_file(copy_path)
            self.assertEqual(reloaded.find_model("Live New Image Model", "image")["credits_per_image"], 3)
            self.assertEqual(reloaded.find_model("Seed Audio 2.0", "audio")["credits_per_generation"], 4)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_format_pricing_table_contains_key_sections(self) -> None:
        txt = self.est.format_pricing_table()
        self.assertIn("图片模型", txt)
        self.assertIn("视频模型", txt)
        self.assertIn("音频模型", txt)
        self.assertIn("Agent", txt)


if __name__ == "__main__":
    unittest.main()
