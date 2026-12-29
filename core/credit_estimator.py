"""小云雀模型目录与积分消耗预估器 (Credit Estimator v2.0).

功能：
1. 加载 ``config/xyq_models_pricing.json``（实测自 www.xiaoyunque.com 的图片、视频、音频及 Agent 模型目录）。
2. 支持将浏览器扩展 ``discover_models_and_pricing`` 的实时探测结果回写并更新价格表。
3. 模糊匹配模型名称 / ID / 别名，自动选出最便宜的模型（如 1 积分生图模型 ``Seedream 4.0 美感版``）。
4. 计算单次图片、视频（按秒 + 分辨率系数）、音频的积分花费，以及完整项目（分镜/多素材）的总预算、余额对比与省积分建议。
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PRICING_PATH = PROJECT_ROOT / "config" / "xyq_models_pricing.json"

_KIND_TO_KEY = {
    "image": "image_models",
    "video": "video_models",
    "audio": "audio_models",
    "agent": "agent_modes",
}


def _norm(text: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(text or "").strip().lower())


def load_pricing_catalog(path: str | Path | None = None) -> dict[str, Any]:
    """读取模型与积分价格表 JSON。"""
    p = Path(path) if path else DEFAULT_PRICING_PATH
    if not p.exists():
        raise FileNotFoundError(f"模型价格表不存在: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"模型价格表格式错误（应为 JSON 对象）: {p}")
    return data


def save_pricing_catalog(catalog: dict[str, Any], path: str | Path | None = None) -> Path:
    """持久化模型价格表 JSON。"""
    p = Path(path) if path else DEFAULT_PRICING_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


class CreditEstimator:
    """小云雀积分预估与模型目录查询器。"""

    def __init__(self, catalog: dict[str, Any] | None = None, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_PRICING_PATH
        self.catalog: dict[str, Any] = catalog if catalog is not None else load_pricing_catalog(self.path)

    @classmethod
    def from_file(cls, path: str | Path | None = None) -> "CreditEstimator":
        return cls(catalog=None, path=path)

    def reload(self) -> dict[str, Any]:
        self.catalog = load_pricing_catalog(self.path)
        return self.catalog

    # ------------------------------------------------------------------
    # 模型查询
    # ------------------------------------------------------------------

    def list_models(
        self,
        kind: str | None = None,
        *,
        cheapest_first: bool = True,
        verified_only: bool = False,
    ) -> list[dict[str, Any]]:
        """列出可用模型。kind 可选 image / video / audio / agent / None(全部)。"""
        kinds = [kind] if kind else ["image", "video", "audio", "agent"]
        out: list[dict[str, Any]] = []
        for k in kinds:
            key = _KIND_TO_KEY.get(k)
            if not key:
                raise ValueError(f"不支持的模型类别: {k}（可选: image, video, audio, agent）")
            items = self.catalog.get(key) or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                if verified_only and k != "agent" and not item.get("verified_live", False):
                    continue
                entry = dict(item)
                entry["kind"] = k
                out.append(entry)

        if cheapest_first:
            def _sort_key(m: dict[str, Any]) -> tuple[int, float, str]:
                k = m.get("kind", "")
                order = {"image": 0, "video": 1, "audio": 2, "agent": 3}.get(k, 9)
                if k == "image":
                    cost = float(m.get("credits_per_image", 9999))
                elif k == "video":
                    cost = float(m.get("credits_per_second", 9999))
                elif k == "audio":
                    cost = float(m.get("credits_per_generation", 9999))
                else:
                    cost = 0.0
                return (order, cost, str(m.get("name", "")))

            out.sort(key=_sort_key)
        return out

    def find_model(self, query: str, kind: str | None = None) -> dict[str, Any] | None:
        """按 ID / 名称 / 别名 / 模糊子串查找模型。"""
        q = _norm(query)
        if not q:
            return None
        models = self.list_models(kind=kind, cheapest_first=False)

        # 1. Exact ID or name
        for m in models:
            if _norm(m.get("id", "")) == q or _norm(m.get("name", "")) == q:
                return m
        # 2. Exact alias
        for m in models:
            for alias in m.get("aliases") or []:
                if _norm(alias) == q:
                    return m
        # 3. Substring match (prefer shortest name / highest overlap)
        candidates: list[tuple[int, dict[str, Any]]] = []
        for m in models:
            haystacks = [m.get("id", ""), m.get("name", ""), *(m.get("aliases") or [])]
            for h in haystacks:
                nh = _norm(h)
                if not nh:
                    continue
                if q in nh or nh in q:
                    diff = abs(len(nh) - len(q))
                    candidates.append((diff, m))
                    break
        if candidates:
            candidates.sort(key=lambda item: item[0])
            return candidates[0][1]
        return None

    def get_cheapest_model(self, kind: str = "image", *, verified_only: bool = True) -> dict[str, Any]:
        """返回指定类别中积分最便宜的模型。"""
        models = self.list_models(kind=kind, cheapest_first=True, verified_only=verified_only)
        if not models and verified_only:
            models = self.list_models(kind=kind, cheapest_first=True, verified_only=False)
        if not models:
            raise ValueError(f"未找到类别为 {kind} 的可用模型")
        return models[0]

    # ------------------------------------------------------------------
    # 积分估算
    # ------------------------------------------------------------------

    def _resolution_multiplier(self, kind: str, resolution: str | None, default_resolution: str | None) -> float:
        if not resolution:
            return 1.0
        res_u = str(resolution).strip().upper()
        def_u = str(default_resolution or "").strip().upper()
        if res_u == def_u:
            return 1.0
        mult_map = (self.catalog.get("resolution_multipliers") or {}).get(kind) or {}
        target_m = float(mult_map.get(res_u, 1.0))
        base_m = float(mult_map.get(def_u, 1.0)) if def_u else 1.0
        if base_m <= 0:
            return target_m
        return round(target_m / base_m, 4)

    def estimate_image_cost(
        self,
        model: str | None = None,
        *,
        count: int = 1,
        resolution: str | None = None,
    ) -> dict[str, Any]:
        """估算图片生成积分消耗。未指定 model 时默认选用最便宜的 1 积分模型。"""
        if count < 0:
            raise ValueError("count 不能为负数")
        m = self.find_model(model, kind="image") if model else self.get_cheapest_model("image")
        if m is None:
            raise ValueError(f"未找到图片模型: {model}")

        base_unit = float(m.get("credits_per_image", 1))
        def_res = str(m.get("default_resolution", "2K"))
        eff_res = str(resolution or def_res).upper()
        mult = self._resolution_multiplier("image", eff_res, def_res)
        unit_cost = int(math.ceil(base_unit * mult))
        total_credits = unit_cost * int(count)

        return {
            "kind": "image",
            "model_id": m.get("id"),
            "model_name": m.get("name"),
            "verified_live": bool(m.get("verified_live", False)),
            "resolution": eff_res,
            "default_resolution": def_res,
            "resolution_multiplier": mult,
            "count": int(count),
            "credits_per_image": unit_cost,
            "total_credits": total_credits,
            "note": f"{m.get('name')} ({eff_res}) × {count} 张 ≈ {total_credits} 积分",
        }

    def estimate_video_cost(
        self,
        model: str | None = None,
        *,
        duration_seconds: float = 10.0,
        resolution: str | None = None,
        count: int = 1,
    ) -> dict[str, Any]:
        """估算视频生成积分消耗（按秒 × 分辨率倍率 × 条数）。"""
        if duration_seconds <= 0:
            raise ValueError("duration_seconds 必须大于 0")
        if count < 0:
            raise ValueError("count 不能为负数")
        m = self.find_model(model, kind="video") if model else self.get_cheapest_model("video")
        if m is None:
            raise ValueError(f"未找到视频模型: {model}")

        base_per_sec = float(m.get("credits_per_second", 10.0))
        def_res = str(m.get("default_resolution", "720P"))
        eff_res = str(resolution or def_res).upper()
        mult = self._resolution_multiplier("video", eff_res, def_res)
        eff_per_sec = round(base_per_sec * mult, 2)
        per_clip = int(math.ceil(eff_per_sec * float(duration_seconds)))
        total_credits = per_clip * int(count)

        return {
            "kind": "video",
            "model_id": m.get("id"),
            "model_name": m.get("name"),
            "verified_live": bool(m.get("verified_live", False)),
            "resolution": eff_res,
            "default_resolution": def_res,
            "resolution_multiplier": mult,
            "duration_seconds": float(duration_seconds),
            "count": int(count),
            "credits_per_second": eff_per_sec,
            "credits_per_clip": per_clip,
            "total_credits": total_credits,
            "reference_sample": m.get("reference_sample", ""),
            "note": (
                f"{m.get('name')} ({eff_res}, {duration_seconds:.1f}s) × {count} 段 "
                f"≈ {total_credits} 积分（约 {eff_per_sec} 积分/秒）"
            ),
        }

    def estimate_audio_cost(
        self,
        model: str | None = None,
        *,
        count: int = 1,
    ) -> dict[str, Any]:
        """估算音频生成积分消耗。"""
        if count < 0:
            raise ValueError("count 不能为负数")
        m = self.find_model(model, kind="audio") if model else self.get_cheapest_model("audio")
        if m is None:
            raise ValueError(f"未找到音频模型: {model}")

        unit = int(math.ceil(float(m.get("credits_per_generation", 5))))
        total_credits = unit * int(count)
        return {
            "kind": "audio",
            "model_id": m.get("id"),
            "model_name": m.get("name"),
            "verified_live": bool(m.get("verified_live", False)),
            "count": int(count),
            "credits_per_generation": unit,
            "total_credits": total_credits,
            "note": f"{m.get('name')} × {count} 次 ≈ {total_credits} 积分",
        }

    def estimate_project_plan(
        self,
        items: list[dict[str, Any]],
        *,
        current_balance: int | None = None,
    ) -> dict[str, Any]:
        """对一组多模态任务估算总积分，并与当前余额及最省钱方案对比。

        每项格式示例：
        - ``{"kind": "image", "model": "Seedream 4.0 美感版", "count": 4, "resolution": "2K", "label": "人物卡"}``
        - ``{"kind": "video", "model": "Seedance 2.0 Fast VIP", "duration_seconds": 8, "count": 6, "resolution": "720P"}``
        - ``{"kind": "audio", "count": 2, "label": "角色音色"}``
        """
        breakdown: list[dict[str, Any]] = []
        total_credits = 0
        cheapest_total = 0

        for idx, item in enumerate(items):
            kind = str(item.get("kind", "image")).strip().lower()
            label = str(item.get("label") or f"任务#{idx + 1}")
            count = int(item.get("count", 1))
            model = item.get("model")
            res = item.get("resolution")

            if kind == "image":
                est = self.estimate_image_cost(model, count=count, resolution=res)
                cheap = self.estimate_image_cost(None, count=count, resolution=None)
            elif kind == "video":
                dur = float(item.get("duration_seconds", item.get("duration", 10.0)))
                est = self.estimate_video_cost(model, duration_seconds=dur, resolution=res, count=count)
                cheap = self.estimate_video_cost(None, duration_seconds=dur, resolution=None, count=count)
            elif kind == "audio":
                est = self.estimate_audio_cost(model, count=count)
                cheap = self.estimate_audio_cost(None, count=count)
            else:
                raise ValueError(f"不支持的估算任务类型: {kind}")

            est["label"] = label
            breakdown.append(est)
            total_credits += int(est["total_credits"])
            cheapest_total += int(cheap["total_credits"])

        sufficient = None if current_balance is None else (current_balance >= total_credits)
        remaining = None if current_balance is None else (current_balance - total_credits)
        savings = max(0, total_credits - cheapest_total)

        return {
            "total_credits": total_credits,
            "cheapest_alternative_credits": cheapest_total,
            "potential_savings": savings,
            "current_balance": current_balance,
            "balance_sufficient": sufficient,
            "remaining_balance": remaining,
            "item_count": len(breakdown),
            "items": breakdown,
        }

    # ------------------------------------------------------------------
    # 与浏览器实时探测结果同步
    # ------------------------------------------------------------------

    def sync_from_discovery(
        self,
        discovery_result: dict[str, Any],
        *,
        save: bool = True,
    ) -> dict[str, Any]:
        """将 ``discover_models_and_pricing`` 返回的实时模型价格合并回目录。

        同时兼容真实内容脚本返回结构（``mode_details: {"图片生成": {"probed_models": [...]}}``
        + ``modes: [...]``）以及旧字典结构（``modes: {"image": {"probed_models": [...]}}``）。
        """
        updated_image = 0
        updated_video = 0
        updated_audio = 0
        added_models: list[str] = []

        res = discovery_result.get("result") if isinstance(discovery_result.get("result"), dict) else discovery_result
        if not isinstance(res, dict):
            res = {}

        mode_details = res.get("mode_details")
        probed_modes = mode_details if isinstance(mode_details, dict) else (res.get("modes") if isinstance(res.get("modes"), dict) else {})

        # 处理图片模型探测
        img_mode = probed_modes.get("图片生成") or probed_modes.get("image") or {}
        img_probed = (img_mode.get("probed_models") or img_mode.get("models") or []) if isinstance(img_mode, dict) else []
        for entry in img_probed:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("model") or "").strip()
            credits = entry.get("estimated_credits")
            if credits is None:
                credits = entry.get("credits")
            if not name or credits is None:
                continue
            try:
                credits_val = int(round(float(credits)))
            except (TypeError, ValueError):
                continue
            existing = self.find_model(name, kind="image")
            if existing is not None:
                for orig in self.catalog.get("image_models") or []:
                    if orig.get("id") == existing.get("id"):
                        orig["credits_per_image"] = credits_val
                        orig["verified_live"] = True
                        updated_image += 1
                        break
            else:
                new_id = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "-", name.lower()).strip("-") or f"img-{len(self.catalog.get('image_models', [])) + 1}"
                self.catalog.setdefault("image_models", []).append(
                    {
                        "id": new_id,
                        "name": name,
                        "aliases": [],
                        "credits_per_image": credits_val,
                        "default_resolution": "2K",
                        "supported_ratios": ["16:9", "9:16", "4:3", "3:4"],
                        "supported_resolutions": ["2K", "4K"],
                        "tags": ["discovered"],
                        "description": "浏览器实时探测发现的图片模型",
                        "verified_live": True,
                    }
                )
                added_models.append(name)

        # 处理视频模型探测（默认页面 10 秒样本 -> 除以 duration 得到每秒积分）
        vid_mode = probed_modes.get("视频生成") or probed_modes.get("video") or {}
        vid_probed = (vid_mode.get("probed_models") or vid_mode.get("models") or []) if isinstance(vid_mode, dict) else []
        for entry in vid_probed:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("model") or "").strip()
            credits = entry.get("estimated_credits")
            if credits is None:
                credits = entry.get("credits")
            if not name or credits is None:
                continue
            try:
                credits_num = float(credits)
            except (TypeError, ValueError):
                continue
            dur_s = float(entry.get("duration_seconds") or 10.0)
            if dur_s <= 0:
                dur_s = 10.0
            per_sec = round(credits_num / dur_s, 2)
            existing = self.find_model(name, kind="video")
            if existing is not None:
                for orig in self.catalog.get("video_models") or []:
                    if orig.get("id") == existing.get("id"):
                        orig["credits_per_second"] = per_sec
                        orig["reference_sample"] = f"{int(dur_s)}秒 = {int(round(credits_num))} 积分"
                        orig["verified_live"] = True
                        updated_video += 1
                        break
            else:
                new_id = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "-", name.lower()).strip("-") or f"vid-{len(self.catalog.get('video_models', [])) + 1}"
                self.catalog.setdefault("video_models", []).append(
                    {
                        "id": new_id,
                        "name": name,
                        "aliases": [],
                        "credits_per_second": per_sec,
                        "reference_sample": f"{int(dur_s)}秒 = {int(round(credits_num))} 积分",
                        "default_resolution": "720P",
                        "supported_resolutions": ["480P", "720P", "1080P"],
                        "supported_modes": ["参考生成", "首尾帧"],
                        "tags": ["discovered"],
                        "description": "浏览器实时探测发现的视频模型",
                        "verified_live": True,
                    }
                )
                added_models.append(name)

        # 处理音频模型探测
        aud_mode = probed_modes.get("音频生成") or probed_modes.get("audio") or {}
        aud_probed = (aud_mode.get("probed_models") or aud_mode.get("models") or []) if isinstance(aud_mode, dict) else []
        for entry in aud_probed:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("model") or "").strip()
            credits = entry.get("estimated_credits")
            if credits is None:
                credits = entry.get("credits")
            if not name or credits is None:
                continue
            try:
                credits_val = int(round(float(credits)))
            except (TypeError, ValueError):
                continue
            existing = self.find_model(name, kind="audio")
            if existing is not None:
                for orig in self.catalog.get("audio_models") or []:
                    if orig.get("id") == existing.get("id"):
                        orig["credits_per_generation"] = credits_val
                        orig["verified_live"] = True
                        updated_audio += 1
                        break

        self.catalog["synced_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        saved_path = str(save_pricing_catalog(self.catalog, self.path)) if save else None
        return {
            "updated_image_models": updated_image,
            "updated_video_models": updated_video,
            "updated_audio_models": updated_audio,
            "added_models": added_models,
            "synced_at": self.catalog["synced_at"],
            "saved_path": saved_path,
        }

    # ------------------------------------------------------------------
    # 文本格式化输出
    # ------------------------------------------------------------------

    def format_pricing_table(self, kind: str | None = None) -> str:
        """格式化输出模型与积分价格表，便于 CLI / Agent 阅读。"""
        lines: list[str] = [
            f"=== 小云雀模型与积分价格表（同步时间: {self.catalog.get('synced_at', '-')}）==="
        ]
        kinds = [kind] if kind else ["image", "video", "audio", "agent"]
        for k in kinds:
            models = self.list_models(kind=k, cheapest_first=True)
            if not models:
                continue
            if k == "image":
                lines.append(f"\n[图片模型 ({len(models)} 个，按最便宜排序)]")
                for m in models:
                    mark = "实测" if m.get("verified_live") else "估算"
                    lines.append(
                        f"  - {m['name']} | {m.get('credits_per_image')} 积分/张 "
                        f"({m.get('default_resolution', '2K')}, {mark}) | {m.get('description', '')}"
                    )
            elif k == "video":
                lines.append(f"\n[视频模型 ({len(models)} 个，按每秒积分排序)]")
                for m in models:
                    mark = "实测" if m.get("verified_live") else "估算"
                    lines.append(
                        f"  - {m['name']} | {m.get('credits_per_second')} 积分/秒 "
                        f"({m.get('default_resolution', '720P')}, {mark}) | {m.get('reference_sample', '')}"
                    )
            elif k == "audio":
                lines.append(f"\n[音频模型 ({len(models)} 个)]")
                for m in models:
                    lines.append(
                        f"  - {m['name']} | ~{m.get('credits_per_generation')} 积分/次 | "
                        f"模式: {', '.join(m.get('supported_modes') or [])}"
                    )
            elif k == "agent":
                lines.append(f"\n[Agent / 创作模式 ({len(models)} 个)]")
                for m in models:
                    lines.append(f"  - {m['name']} | {m.get('description', '')}")
        return "\n".join(lines)
