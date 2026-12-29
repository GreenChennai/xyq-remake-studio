"""Workflow state, first-clip gate, per-shot approval & automatic clip self-check."""

from __future__ import annotations

import html
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .asr_client import compare_transcript_to_expected, transcribe_media
from .assembler import generate_contact_sheet
from .env_utils import RUN_PY_CMD, probe_media_info
from .schemas import ShotSpec, StoryboardProject
from .transitions import build_transition_plan, format_transition_plan


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _parse_ratio(ratio: str) -> float | None:
    parts = re.split(r"[:xX/]", (ratio or "").strip())
    if len(parts) != 2:
        return None
    try:
        num, den = float(parts[0]), float(parts[1])
        if den <= 0:
            return None
        return num / den
    except ValueError:
        return None


class WorkflowState:
    """Persistent workflow state for the first-clip gate & per-shot approval mode."""

    DEFAULTS: dict[str, Any] = {
        "mode": "",  # "" | "full_auto" | "per_shot"
        "first_clip_approved": False,
        "approved_shots": {},  # str(shot_id) -> {"at": iso, "note": str}
        "rejected_feedback": {},  # str(shot_id) -> {"feedback": str, "at": iso, "resolved": bool}
        "self_checks": {},  # str(shot_id) -> auto check result
        "history": [],
    }

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = json.loads(json.dumps(self.DEFAULTS))
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for key, default in self.DEFAULTS.items():
                        if key in loaded and isinstance(loaded[key], type(default)):
                            self.data[key] = loaded[key]
                        elif key in loaded:
                            # Wrong JSON type (e.g. null / list) -> fall back to default.
                            self.data[key] = json.loads(json.dumps(default))
            except (json.JSONDecodeError, OSError):
                try:
                    self.path.replace(self.path.with_suffix(".json.corrupt"))
                except OSError:
                    pass

    @classmethod
    def load(cls, project_dir: str | Path) -> "WorkflowState":
        return cls(Path(project_dir) / "workflow_state.json")

    def save(self) -> None:
        _atomic_write_json(self.path, self.data)

    def _log(self, action: str, **details: Any) -> None:
        self.data.setdefault("history", []).append(
            {"at": _now_iso(), "action": action, **details}
        )

    @property
    def mode(self) -> str:
        return str(self.data.get("mode") or "")

    @property
    def first_clip_approved(self) -> bool:
        return bool(self.data.get("first_clip_approved"))

    @property
    def approved_shots(self) -> dict[str, Any]:
        return self.data.setdefault("approved_shots", {})

    @property
    def rejected_feedback(self) -> dict[str, Any]:
        return self.data.setdefault("rejected_feedback", {})

    def set_mode(self, mode: str) -> None:
        mode = (mode or "").strip()
        if mode not in ("full_auto", "per_shot"):
            raise ValueError("mode must be 'full_auto' or 'per_shot'")
        self.data["mode"] = mode
        self._log("set_mode", mode=mode)

    def is_approved(self, shot_id: int) -> bool:
        return str(shot_id) in self.approved_shots

    def approve(self, shot_id: int, note: str = "") -> None:
        self.approved_shots[str(shot_id)] = {"at": _now_iso(), "note": note or ""}
        if shot_id == 1:
            self.data["first_clip_approved"] = True
        fb = self.rejected_feedback.get(str(shot_id))
        if isinstance(fb, dict):
            fb["resolved"] = True
        self._log("approve", shot_id=shot_id, note=note or "")

    def reject(self, shot_id: int, feedback: str) -> None:
        self.rejected_feedback[str(shot_id)] = {
            "feedback": feedback.strip(),
            "at": _now_iso(),
            "resolved": False,
        }
        self.approved_shots.pop(str(shot_id), None)
        if shot_id == 1:
            self.data["first_clip_approved"] = False
            self.data["mode"] = ""
        self._log("reject", shot_id=shot_id, feedback=feedback.strip())

    def active_feedback(self, shot_id: int) -> str:
        fb = self.rejected_feedback.get(str(shot_id))
        if isinstance(fb, dict) and not fb.get("resolved", False):
            return str(fb.get("feedback") or "").strip()
        return ""

    def record_self_check(self, shot_id: int, result: dict[str, Any]) -> None:
        self.data.setdefault("self_checks", {})[str(shot_id)] = result

    def last_self_check(self, shot_id: int) -> dict[str, Any] | None:
        value = self.data.get("self_checks", {}).get(str(shot_id))
        return value if isinstance(value, dict) else None


def auto_check_clip(
    project: StoryboardProject,
    shot: ShotSpec,
    clip_path: str | Path,
    expected_ratio: str | None = None,
    *,
    run_asr: bool = False,
    asr_config: dict[str, Any] | None = None,
    asr_model: str | None = None,
) -> dict[str, Any]:
    """Deterministic automatic self-check right after a clip is downloaded."""
    path = Path(clip_path)
    checks: list[dict[str, str]] = []
    ratio = expected_ratio or project.ratio or ""

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    if not path.is_file():
        add("文件已下载", "FAIL", f"未找到片段文件: {path}")
        return {
            "ok": False,
            "checked_at": _now_iso(),
            "clip": str(path),
            "info": {},
            "checks": checks,
        }
    size = path.stat().st_size
    add("文件已下载", "PASS" if size > 0 else "FAIL", f"{path.name}，{size / 1024:.1f} KB")

    info = probe_media_info(path)
    if not info:
        add("ffprobe 可解析", "FAIL", "ffprobe 无法解析该文件或未安装 FFprobe")
        return {
            "ok": False,
            "checked_at": _now_iso(),
            "clip": str(path),
            "info": {},
            "checks": checks,
        }

    add(
        "包含视频流",
        "PASS" if info.get("has_video") else "FAIL",
        f"codec={info.get('video_codec') or '未知'}",
    )
    width, height = info.get("width"), info.get("height")
    expected = _parse_ratio(ratio)
    if width and height:
        actual = width / height
        if expected and abs(actual - expected) > 0.035:
            add(
                "画面比例",
                "FAIL",
                f"实际 {width}x{height} ({actual:.3f})，期望 {ratio} ({expected:.3f})",
            )
        else:
            add("画面比例", "PASS", f"{width}x{height} ≈ {ratio}")
    else:
        add("画面比例", "FAIL", "无法读取分辨率")

    fps = info.get("fps")
    add(
        "帧率",
        "PASS" if fps else "WARN",
        f"{fps} fps" if fps else "未能读取帧率",
    )

    v_dur = info.get("video_duration") or info.get("duration")
    target_dur = float(shot.duration_sec or 0)
    if v_dur is not None and target_dur > 0:
        delta = abs(v_dur - target_dur)
        if delta <= 0.75:
            add("时长与设定一致", "PASS", f"实际 {v_dur:.2f}s，设定 {target_dur}s（差 {delta:.2f}s）")
        elif delta <= max(1.5, 0.25 * target_dur):
            add("时长与设定一致", "WARN", f"实际 {v_dur:.2f}s，设定 {target_dur}s（差 {delta:.2f}s，偏长/偏短请核对）")
        else:
            add("时长与设定一致", "FAIL", f"实际 {v_dur:.2f}s，设定 {target_dur}s（差 {delta:.2f}s）")
    else:
        add("时长与设定一致", "WARN", "无法读取时长或未设置设定时长")

    has_audio = bool(info.get("has_audio"))
    if shot.dialogues:
        add("音频轨与台词", "PASS" if has_audio else "FAIL", "含台词镜必须带音频轨" if has_audio else "本镜有台词但片段无音频轨")
    else:
        add("音频轨与台词", "PASS", "本镜无台词" + ("（带音频轨）" if has_audio else "（无音频轨，合片自动补静音）"))

    a_dur = info.get("audio_duration") if has_audio else None
    if v_dur is not None and a_dur is not None:
        drift = abs(v_dur - a_dur)
        if drift <= 0.15:
            add("音画时长差", "PASS", f"Δ={drift * 1000:.0f}ms")
        else:
            add("音画时长差", "WARN", f"Δ={drift * 1000:.0f}ms（>150ms，合片将按较短流对齐；如影响台词请重抽）")

    asr_result: dict[str, Any] | None = None
    if run_asr and has_audio:
        asr_out = path.parent / "asr" / f"{path.stem}_transcript.txt"
        asr_raw = transcribe_media(
            path,
            asr_out,
            config=asr_config,
            model=asr_model,
            formats=["txt", "srt", "json"],
        )
        if asr_raw.get("ok"):
            expected_lines = [d.original_text for d in shot.dialogues if d.original_text]
            cmp_res = compare_transcript_to_expected(asr_raw.get("text", ""), expected_lines)
            asr_result = {
                "ok": True,
                "model": asr_raw.get("model", ""),
                "text": asr_raw.get("text", ""),
                "output_paths": asr_raw.get("output_paths", []),
                "comparison": cmp_res,
            }
            add("ASR 台词一致性核验（MomentShift）", cmp_res["status"], cmp_res["detail"])
        else:
            asr_result = {"ok": False, "error": asr_raw.get("error", "ASR 执行失败")}
            add("ASR 台词一致性核验（MomentShift）", "WARN", f"未能完成语音识别：{asr_result['error']}")

    ok = not any(c["status"] == "FAIL" for c in checks)
    return {
        "ok": ok,
        "checked_at": _now_iso(),
        "clip": str(path),
        "info": {
            "duration": v_dur,
            "audio_duration": a_dur,
            "width": width,
            "height": height,
            "fps": fps,
            "has_audio": has_audio,
            "size_bytes": info.get("size_bytes"),
        },
        "asr": asr_result,
        "checks": checks,
    }


def _check_rows_html(result: dict[str, Any]) -> str:
    rows = []
    for c in result.get("checks", []):
        status = c.get("status", "")
        cls = "pass" if status == "PASS" else ("warn" if status == "WARN" else "fail")
        rows.append(
            f"<tr class='{cls}'><td>{html.escape(str(c.get('name','')))}</td>"
            f"<td>{html.escape(status)}</td><td>{html.escape(str(c.get('detail','')))}</td></tr>"
        )
    return "\n".join(rows)


def build_clip_review_html(
    project: StoryboardProject,
    project_dir: str | Path,
    shot: ShotSpec,
    check_result: dict[str, Any] | None = None,
    jobs_entry: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    mode: str = "",
) -> Path:
    """Build a rich review page (video + 12-frame sheet + auto checks + manual checklist)."""
    pdir = Path(project_dir)
    clips_dir = pdir / "clips"
    clip = clips_dir / f"shot_{shot.shot_id:02d}.mp4"
    contact = clips_dir / f"shot_{shot.shot_id:02d}_contact_12f.jpg"
    if clip.is_file() and not contact.is_file():
        generate_contact_sheet(clip, contact)
    check_result = check_result or auto_check_clip(project, shot, clip)

    plan = build_transition_plan(project, config) if config is not None else []
    incoming = next((p for p in plan if p["to_shot"] == shot.shot_id), None)
    outgoing = next((p for p in plan if p["from_shot"] == shot.shot_id), None)
    trans_lines = []
    if incoming:
        trans_lines.append(f"入镜衔接：{incoming['strategy']} {incoming.get('device') or ''}".strip())
    if outgoing:
        trans_lines.append(f"出镜衔接：{outgoing['strategy']} {outgoing.get('device') or ''}".strip())

    dialogues_html = "".join(
        f"<li>{html.escape(d.time_range)} · {html.escape(d.speaker_id)}：「{html.escape(d.original_text)}」</li>"
        for d in shot.dialogues
    ) or "<li>无台词（纯动作镜）</li>"
    gaze = "；".join(f"{c.role_id}→{c.gaze_target}" for c in shot.characters if c.gaze_target)

    video_html = (
        f'<video class="player" controls preload="metadata" src="{html.escape(clip.name)}"></video>'
        if clip.is_file()
        else '<div class="missing">尚未找到视频片段</div>'
    )
    sheet_html = (
        f'<img class="sheet" src="{html.escape(contact.name)}" alt="12 帧接触表" />'
        if contact.is_file()
        else '<div class="missing">尚未生成 12 帧接触表</div>'
    )
    ok = bool(check_result.get("ok"))
    verdict = "自动自检 PASS" if ok else "自动自检发现 FAIL 项，请先处理"
    verdict_cls = "ok" if ok else "bad"
    job_details = ""
    if jobs_entry:
        bits = [
            f"模型/状态：{jobs_entry.get('model', '—')} / {jobs_entry.get('status', '—')}",
            f"线程：{jobs_entry.get('thread_id', '—')}",
            f"重试次数：{jobs_entry.get('attempts', '—')}",
        ]
        if jobs_entry.get("revision_feedback"):
            bits.append(f"本轮修改意见：{jobs_entry.get('revision_feedback')}")
        job_details = "<p>" + html.escape(" ｜ ".join(bits)) + "</p>"

    next_cmd = (
        f"python {RUN_PY_CMD} approve-clip {project.project_name} --shot {shot.shot_id} "
        + ("--mode full_auto  # 或 --mode per_shot" if shot.shot_id == 1 else "[--mode full_auto|per_shot]")
        + f"\n# 不通过则：python {RUN_PY_CMD} reject-clip {project.project_name} --shot {shot.shot_id} --feedback \"具体修改意见\""
    )

    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>镜头 {shot.shot_id:02d} 审片 · {html.escape(project.project_name)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0f1115; color:#eaecef; margin:24px; }}
  h1 {{ margin:0 0 6px; font-size:20px; }}
  .sub {{ color:#9aa4b2; margin-bottom:16px; }}
  .verdict {{ display:inline-block; padding:4px 10px; border-radius:999px; font-size:13px; margin-bottom:14px; }}
  .verdict.ok {{ background:#123524; color:#7ee2a8; border:1px solid #2f7d4d; }}
  .verdict.bad {{ background:#3a1414; color:#ff9b9b; border:1px solid #8a2d2d; }}
  .layout {{ display:grid; grid-template-columns:minmax(280px, 420px) 1fr; gap:18px; }}
  .card {{ background:#181c23; border:1px solid #2a313d; border-radius:12px; padding:14px; }}
  .player {{ width:100%; border-radius:8px; background:#000; }}
  .sheet {{ width:100%; border-radius:8px; border:1px solid #2a313d; margin-top:12px; }}
  .missing {{ color:#e2a03f; padding:20px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ border-bottom:1px solid #2a313d; padding:6px 8px; text-align:left; vertical-align:top; }}
  tr.pass td:nth-child(2) {{ color:#7ee2a8; }}
  tr.warn td:nth-child(2) {{ color:#e2a03f; }}
  tr.fail td:nth-child(2) {{ color:#ff8a8a; font-weight:600; }}
  ul {{ margin:8px 0 0; padding-left:20px; line-height:1.7; }}
  .cmd {{ white-space:pre-wrap; background:#0f1115; padding:10px; border-radius:8px; font-size:12px; }}
  .checklist label {{ display:block; margin:6px 0; }}
</style>
</head>
<body>
  <h1>镜头 {shot.shot_id:02d} 审片{(' · 首镜谨慎闸门' if shot.shot_id == 1 else ' · 逐镜审片')}</h1>
  <div class="sub">项目：{html.escape(project.project_name)} ｜ 模式：{html.escape(mode or '首镜待确认')} ｜ 比例：{html.escape(project.ratio)} ｜ 设定时长：{shot.duration_sec}s ｜ 景别：{html.escape(shot.shot_size)}</div>
  <div class="verdict {verdict_cls}">{html.escape(verdict)}</div>
  <div class="layout">
    <div class="card">
      {video_html}
      {sheet_html}
      {job_details}
      <p><strong>场景：</strong>{html.escape(shot.scene_id)} ｜ <strong>人数：</strong>{len(shot.characters)} ｜ <strong>运镜：</strong>{html.escape(shot.camera_move)}</p>
      <p><strong>视线锚点：</strong>{html.escape(gaze or '未填')}</p>
      <p><strong>转场设计：</strong>{html.escape(' ｜ '.join(trans_lines) or '硬切/无特殊衔接')}</p>
      <p><strong>动作与表演：</strong>{html.escape(shot.action_description)}</p>
      <p><strong>台词：</strong></p>
      <ul>{dialogues_html}</ul>
      {('<p><strong>MomentShift ASR 识别原文：</strong>' + html.escape(str((check_result.get('asr') or {}).get('text') or '（未检出语音）')) + '</p>') if isinstance(check_result.get('asr'), dict) and check_result['asr'].get('ok') else ''}
    </div>
    <div class="card">
      <h2 style="margin-top:0;font-size:16px;">自动自检结果（{html.escape(str(check_result.get('checked_at','')))}）</h2>
      <table>
        <thead><tr><th>检查项</th><th>结果</th><th>详情</th></tr></thead>
        <tbody>{_check_rows_html(check_result)}</tbody>
      </table>
      <h2 style="font-size:16px;">人工 / 宿主 Agent 逐项核对清单</h2>
      <div class="checklist">
        <label><input type="checkbox" /> 人物身份/人脸/发型与人物卡一致，无换脸、无塑料磨皮异常</label>
        <label><input type="checkbox" /> 服装颜色与表 2 高区分度锚点一致，无串色、无缺件</label>
        <label><input type="checkbox" /> 画面人数与站位（左/中/右）与分镜一致，无少人、无凭空消失/融合</label>
        <label><input type="checkbox" /> 台词逐字可辨、无复读、无吞字、无多余旁白；口型与说话人对应，其余人闭嘴</label>
        <label><input type="checkbox" /> 视线无看镜头诱发；正向视线落点与分镜一致</label>
        <label><input type="checkbox" /> 光影/色温与绝对光照锚点一致，无昼夜漂移、无闪烁</label>
        <label><input type="checkbox" /> 六无禁忌：无原片画面垫片、无原始尾帧直连、无 BGM、无原片音频、无文字/花字、无字幕</label>
        <label><input type="checkbox" /> 落幅构图符合 transition 设计（结尾稳停/遮挡/甩镜/匹配，或同场景换视角），可与下一镜接上</label>
      </div>
      <h2 style="font-size:16px;">下一步（把本页给用户确认）</h2>
      <p>请先由宿主 Agent 按上表逐项自检并修正能修的问题，再请用户审片。用户确认后执行：</p>
      <div class="cmd">{html.escape(next_cmd)}</div>
    </div>
  </div>
</body>
</html>
"""
    out = clips_dir / f"review_shot_{shot.shot_id:02d}.html"
    out.write_text(doc, encoding="utf-8")
    return out


def format_auto_check(result: dict[str, Any]) -> str:
    lines = [
        f"=== 片段自动自检：{'PASS' if result.get('ok') else 'FAIL'}（{result.get('checked_at','')}） ==="
    ]
    for c in result.get("checks", []):
        lines.append(f"[{c.get('status','?')}] {c.get('name','')}：{c.get('detail','')}")
    return "\n".join(lines)


def format_transition_plan_lines(project: StoryboardProject, config: dict[str, Any] | None = None) -> list[str]:
    return format_transition_plan(build_transition_plan(project, config))
