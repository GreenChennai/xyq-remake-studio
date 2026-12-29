#!/usr/bin/env python3
"""xyq-remake-studio: Reference-video replication pipeline for Xiaoyunque (pippit-tool-cli)."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.analyzer import render_stage1_review_markdown, render_task_brief_markdown, run_analysis
from core.asr_client import (
    MOMENTSHIFT_ASR_MODELS,
    compare_transcript_to_expected,
    list_asr_models,
    transcribe_media,
    transcribe_with_word_timestamps,
)
from core.assembler import assemble_master_video, generate_contact_sheet
from core.asset_autopilot import (
    autopilot_fill_missing,
    inspect_asset_quality,
    scan_missing_assets,
)
from core.browser_bridge import (
    BrowserBridgeServer,
    BridgeClient,
    encode_files_for_upload,
    get_or_create_token,
    resolve_bridge_config,
    rotate_token,
    save_bridge_assets,
)
from core.credit_estimator import CreditEstimator
from core.cover_manager import export_cover_package
from core.env_utils import (
    find_ffmpeg,
    find_ffprobe,
    find_momentshift_cli,
    find_pippit_cli,
    resolve_momentshift_base_dir,
)
from core.job_watchdog import (
    JobWatchdog,
    WatchdogConfig,
    has_non_retriable_error,
    is_non_retriable_error,
    mark_stalled_abandoned,
    read_events,
    read_watchdog_status,
    reset_circuit_breaker,
    trip_circuit_breaker,
    utc_now_iso,
)
from core.keyframe_manager import (
    build_keyframe_review_html,
    collect_asset_status,
    collect_handoff_outputs,
    ensure_asset_paths,
    export_host_agent_image_tasks,
    extract_raw_tail_for_wash,
    write_asset_handoff,
)
from core.prompt_compiler import (
    build_self_check_block,
    compile_first_frame_prompt,
    compile_video_prompt,
    project_exempt_terms,
)
from core.phonetic_guard import guard_dialogue, verify_homophone_table  # noqa: F401
from core.schemas import ShotSpec, StoryboardProject, load_config
from core.transitions import (
    STRATEGY_LABELS,
    build_transition_plan,
    format_transition_plan,
)
from core.validator import validate_project
from core.timing_engine import calibrate_project_timing
from core.voice_manager import bind_voice_assets, export_voice_prompts
from core.workflow import (
    WorkflowState,
    auto_check_clip,
    build_clip_review_html,
    format_auto_check,
)
from core.xyq_client import JobStateStore, XYQClient


def _workspace_dir(project_name: str) -> Path:
    return ROOT_DIR / "workspace" / project_name


def _get_shot(project: StoryboardProject, shot_id: int) -> ShotSpec | None:
    for shot in project.shots:
        if shot.shot_id == shot_id:
            return shot
    return None


def _compile_project_prompts(
    project: StoryboardProject,
    config: dict[str, Any],
    sanitize: bool = False,
    disable_phonetic_guard: bool = False,
) -> None:
    """Recompile all prompts from the latest storyboard fields (no stale prompts)."""
    plan = build_transition_plan(project, config)
    for shot in project.shots:
        compile_first_frame_prompt(project, shot, sanitize=sanitize)
        compile_video_prompt(
            project,
            shot,
            sanitize=sanitize,
            config=config,
            disable_phonetic_guard=disable_phonetic_guard,
        )
        build_self_check_block(
            project,
            shot,
            config,
            plan=plan,
            disable_phonetic_guard=disable_phonetic_guard,
        )


def _gate_enabled(config: dict[str, Any]) -> bool:
    return bool(config.get("workflow", {}).get("first_clip_gate", True))


def _load_project(pdir: Path) -> tuple[StoryboardProject, Path]:
    sb_path = pdir / "analysis" / "storyboard.json"
    if not sb_path.exists():
        raise FileNotFoundError(f"未找到分镜文件: {sb_path}")
    return StoryboardProject.load(sb_path), sb_path


def cmd_doctor(args: argparse.Namespace, config: dict[str, Any]) -> int:
    print("=== xyq-remake-studio 环境自检 ===")
    print(f"Python     : {sys.executable} ({sys.version.split()[0]})")
    print(f"FFmpeg     : {find_ffmpeg() or 'NOT FOUND'}")
    print(f"FFprobe    : {find_ffprobe() or 'NOT FOUND'}")
    cli_path = find_pippit_cli(config.get("video_generation", {}).get("cli_command", "pippit-tool-cli"))
    print(f"XYQ CLI    : {cli_path or 'NOT FOUND (请运行 npx @pippit-dev/cli@latest install)'}")
    ms_cfg = config.get("asr", {})
    ms_path = find_momentshift_cli(ms_cfg.get("momentshift_path", ""))
    if ms_path:
        ms_base = resolve_momentshift_base_dir(ms_path, ms_cfg.get("base_dir", ""))
        print(f"MomentShift: {ms_path} (base-dir: {ms_base})")
    else:
        print("MomentShift: NOT FOUND (默认 vendor/momentshift/MomentShift.exe，或设置 XYQ_MOMENTSHIFT_CLI)")

    if cli_path and not args.offline:
        client = XYQClient(config, dry_run=False)
        st = client.status()
        print(f"登录状态: {st.stdout.strip() or st.stderr.strip()}")
        bal = client.get_credit_balance()
        print(f"积分余额: {bal.stdout.strip() or bal.stderr.strip()}")
    return 0


def cmd_init(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    for sub in (
        "input/characters",
        "input/voices",
        "analysis",
        "keyframes/scenes",
        "keyframes/shots",
        "keyframes/prompts",
        "keyframes/raw_tails",
        "clips",
        "output",
        "handoff",
    ):
        (pdir / sub).mkdir(parents=True, exist_ok=True)
    if args.ref_video:
        src = Path(args.ref_video)
        if not src.exists():
            print(f"[ERROR] 参考视频不存在: {src}", file=sys.stderr)
            return 1
        dst = pdir / "input" / f"ref{src.suffix.lower() or '.mp4'}"
        shutil.copy2(src, dst)
        print(f"已复制参考视频到: {dst}")
    print(f"项目目录已初始化: {pdir}")
    print("请将人物卡放入 input/characters/（每人一张独立图片），可选参考音频(5-15s)放入 input/voices/。")
    return 0


def cmd_analyze(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    ref_candidates = sorted((pdir / "input").glob("ref.*"))
    if args.ref_video:
        ref_path = Path(args.ref_video)
    elif ref_candidates:
        ref_path = ref_candidates[0]
    else:
        print("[ERROR] 未找到参考视频，请传入 --ref-video 或放入 input/ref.mp4", file=sys.stderr)
        return 1

    style_mode = args.style or "写实电影实拍质感（自然肤质、拒绝 AI 过度磨皮塑料感）"
    ratio = args.ratio or config.get("video_generation", {}).get("ratio", "9:16")
    project, sb_path = run_analysis(pdir, ref_path, style_mode, ratio, config)
    brief_path = pdir / "analysis" / "task_brief.md"
    brief_path.write_text(
        render_task_brief_markdown(project, config, base_dir=brief_path.parent),
        encoding="utf-8",
    )
    print(f"拉片分析完成（原片时长 {project.orig_duration_sec:.1f}s，切出 {len(project.shots)} 个分镜骨架）")
    print(f"- 分镜 JSON: {sb_path}")
    print(f"- 开工任务简报: {brief_path}")
    print(f"- 闸门 1 审核表: {pdir / 'analysis' / 'storyboard_review.md'}")
    if getattr(args, "asr", False):
        asr_out = pdir / "analysis" / "asr" / "ref_transcript.txt"
        res = transcribe_media(
            ref_path,
            asr_out,
            config=config,
            model=getattr(args, "asr_model", None),
        )
        if res.get("ok"):
            print(f"- MomentShift ASR 识别完成（模型 {res.get('model')}）: {res.get('output_paths')}")
        else:
            print(f"[ASR WARN] MomentShift 语音识别失败: {res.get('error')}")
    print("请由外部 Agent 补全表 1-5 内容并输出开工任务简报给用户确认无误后，运行: python run.py validate", args.project)
    return 0


def cmd_validate(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, sb_path = _load_project(pdir)

    # Opt-in moderation sanitization ONLY when explicitly requested
    sanitize = bool(args.sanitize or config.get("moderation", {}).get("moderation_sanitize", False))
    ensure_asset_paths(project, pdir)
    voice_summary = bind_voice_assets(project, pdir)
    voice_md = export_voice_prompts(project, pdir)
    no_phonetic = bool(getattr(args, "no_phonetic_replace", False))
    prompts_dir = export_host_agent_image_tasks(
        project, pdir, config, sanitize=sanitize, disable_phonetic_guard=no_phonetic
    )
    project.save(sb_path)

    md = render_stage1_review_markdown(project, config)
    (pdir / "analysis" / "storyboard_review.md").write_text(md, encoding="utf-8")

    report = validate_project(project, config, check_files=args.check_files, sanitize=sanitize)
    print(report.format_text())
    plan = build_transition_plan(project, config)
    if plan:
        print("\n=== 转场与合片计划 ===")
        for line in format_transition_plan(plan):
            print(f"- {line}")
    print(f"\n宿主 Agent 生图任务包已导出至: {prompts_dir}")
    print(f"角色声音母带指引已导出至: {voice_md}（已绑定 {len(voice_summary['bound'])}/{len(project.characters)} 个角色）")
    for w in voice_summary["warnings"]:
        print(f"[VOICE WARN] {w}")
    print(f"审核脱敏状态: {'已开启（用户显式要求）' if sanitize else '关闭（默认）'}")
    return 0 if report.passed else 2


def cmd_prepare(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, sb_path = _load_project(pdir)
    sanitize = bool(getattr(args, "sanitize", False) or config.get("moderation", {}).get("moderation_sanitize", False))

    ensure_asset_paths(project, pdir)
    collected = collect_handoff_outputs(project, pdir)
    if collected["imported"]:
        print(f"[AUTO-COLLECT] 已从 handoff/待补素材包/生成结果回填/ 自动回收 {len(collected['imported'])} 项素材：")
        for item in collected["imported"]:
            print(f"  - {item['file']} -> {item['target']} ({item['label']})")
    if collected.get("unmatched"):
        print(f"[未匹配文件名，请检查命名] {collected['unmatched']}")
    bind_voice_assets(project, pdir)
    export_voice_prompts(project, pdir)
    no_phonetic = bool(getattr(args, "no_phonetic_replace", False))
    prompts_dir = export_host_agent_image_tasks(
        project, pdir, config, sanitize=sanitize, disable_phonetic_guard=no_phonetic
    )
    project.save(sb_path)

    status = collect_asset_status(project, pdir)
    handoff = write_asset_handoff(project, pdir, config, status=status, sanitize=sanitize)
    html_path = build_keyframe_review_html(project, pdir, config)

    c = status["counts"]
    print(f"=== 素材准备清点 — {project.project_name} ===")
    print(f"生成类素材：{c['ready']}/{c['total_generation_assets']} 已就绪（缺失 {c['missing']} 项）")
    print(f"- 人物卡：{sum(1 for x in status['characters'] if x['card_ready'])}/{len(status['characters'])} ｜ "
          f"场景空镜图：{sum(1 for x in status['scenes'] if x['ready'])}/{len(status['scenes'])} ｜ "
          f"静态首帧图：{sum(1 for x in status['shots'] if x['ready'])}/{len(status['shots'])}")
    if status["characters"]:
        miss = [x["role_id"] for x in status["characters"] if not x["card_ready"]]
        print(f"- 缺失人物卡：{', '.join(miss) if miss else '无'}")
    if status["scenes"]:
        miss = [x["scene_id"] for x in status["scenes"] if not x["ready"]]
        print(f"- 缺失场景空镜图：{', '.join(miss) if miss else '无'}")
    if status["shots"]:
        miss = [f"shot_{x['shot_id']:02d}" for x in status["shots"] if not x["ready"]]
        print(f"- 缺失首帧图：{', '.join(miss) if miss else '无'}")
    if status["missing"]["voices"]:
        miss_v = [x["role_id"] for x in status["missing"]["voices"]]
        print(f"- 可选参考音频未准备：{', '.join(miss_v)}（如本条片子不需要参考音频可跳过）")
    pack_dir = pdir / "handoff" / "待补素材包"
    print(f"- 生图提示词目录：{prompts_dir}")
    print(f"- 审核画廊：{html_path}")
    print(f"- 外部 AI 独立打包目录（两段式纯净提示词 + 已复制参考素材 + 回填目录）：{pack_dir}")
    print(f"- 兼容总览任务单：{handoff}")

    if status["all_ready"]:
        print("\n[READY] 所有生成类素材均已就绪。下一步: python run.py validate <project> --check-files → review-frames → gen-videos (首镜会强制暂停审片)")
    else:
        print("\n[下一步 · 宿主 Agent 优先]")
        print("1) 若你（宿主 Agent）有生图/融图能力：直接按 keyframes/prompts/ 下对应任务文件（char_*.md / scene_*.md / shot_*.md）逐张生成缺失项并保存到目标路径，不要询问用户；")
        print("   注意单次参考图 ≤3 张（≥3 人同框分步融图）、并发 ≤3 路；生成完重跑 `prepare` 即可看到 READY。")
        print(f"2) 若宿主无生图能力 / 配额耗尽(429) / 缺少锚定音效：立即停止云端扣费生图，直接把独立目录 `{pack_dir}` 交给用户：")
        print("   - 打开 `待补素材提示词.md`（第一部分为平台 Agent 一键全自动总提示词，第二部分为单个素材独立提示词）；")
        print("   - 同目录 `参考素材/` 已自动汇总复制好所需参考图，直接打包上传给小云雀 / 即梦 Agent；")
        print(f"   - 生成结果直接丢进 `生成结果回填/`，运行 `python run.py collect-handoff {args.project}` 或重跑 `prepare` 即可自动归位。")
    return 0


def cmd_collect_handoff(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, sb_path = _load_project(pdir)
    res = collect_handoff_outputs(project, pdir)
    bind_voice_assets(project, pdir)
    project.save(sb_path)
    print(f"=== 回填素材回收结果（来源：{res['return_dir']}）===")
    for item in res["imported"]:
        print(f"[OK] {item['file']} -> {item['target']} ({item['label']})")
    if not res["imported"]:
        print("未发现可归位的新文件。")
    if res["unmatched"]:
        print(f"[未匹配文件名，请检查命名] {res['unmatched']}")
    return 0


def cmd_brief(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, _ = _load_project(pdir)
    ensure_asset_paths(project, pdir)
    out_path = pdir / "analysis" / "task_brief.md"
    md = render_task_brief_markdown(
        project,
        config,
        base_dir=out_path.parent,
        video_model=getattr(args, "model", "") or "",
        resolution=getattr(args, "resolution", "") or "",
        credit_budget=getattr(args, "budget", "") or "",
        estimated_duration=getattr(args, "est_duration", "") or "",
        cover_title=getattr(args, "cover_title", "") or "",
        notes=getattr(args, "notes", "") or "",
    )
    out_path.write_text(md, encoding="utf-8")
    print(f"开工前任务简报已生成（含人物卡 Markdown 图片预览）: {out_path}")
    return 0


def cmd_asr(args: argparse.Namespace, config: dict[str, Any]) -> int:
    if getattr(args, "list_models", False):
        res = list_asr_models(config)
        print("=== MomentShift 本地 ASR 模型目录 ===")
        for m in MOMENTSHIFT_ASR_MODELS:
            print(f"- {m['id']:28s} ({m['family']}, {m['size']})：{m['scene']}")
        if res.get("ok"):
            print(f"\nMomentShift CLI 就绪: {res['cli']} (base-dir: {res['base_dir']})")
        else:
            print(f"\n[WARN] {res.get('error') or res.get('stderr')}")
        return 0

    pdir = _workspace_dir(args.project)
    shot_obj: ShotSpec | None = None
    if args.file:
        media_path = Path(args.file)
        out_base = pdir / "analysis" / "asr" / f"{media_path.stem}_transcript.txt"
    elif args.shot is not None:
        project, _ = _load_project(pdir)
        shot_obj = _get_shot(project, args.shot)
        media_path = pdir / "clips" / f"shot_{args.shot:02d}.mp4"
        out_base = pdir / "clips" / "asr" / f"shot_{args.shot:02d}_transcript.txt"
    else:
        ref_candidates = sorted((pdir / "input").glob("ref.*"))
        if not ref_candidates:
            print("[ERROR] 未找到参考视频，请传入 --file <路径> 或 --shot <镜号>", file=sys.stderr)
            return 1
        media_path = ref_candidates[0]
        out_base = pdir / "analysis" / "asr" / "ref_transcript.txt"

    fmts = [x.strip() for x in (args.formats or "").split(",") if x.strip()] or None
    res = transcribe_media(
        media_path,
        out_base,
        config=config,
        model=args.model,
        formats=fmts,
        lang=args.lang,
        hotwords=args.hotwords,
        vad_refine=True if args.vad_refine else None,
        structured=True if args.structured else None,
        punc=True if args.punc else None,
        emotion=True if args.emotion else None,
    )
    if not res.get("ok"):
        print(f"[ASR ERROR] {res.get('error')}", file=sys.stderr)
        return 1
    print(f"=== MomentShift ASR 转写完成（模型: {res.get('model')}）===")
    print(f"源文件: {media_path}")
    print(f"输出文件: {res.get('output_paths')}")
    print(f"识别全文:\n{res.get('text') or '（未检出语音）'}")
    if shot_obj is not None:
        expected = [d.original_text for d in shot_obj.dialogues if d.original_text]
        cmp_res = compare_transcript_to_expected(res.get("text", ""), expected)
        print(f"\n[台词核验 · {cmp_res['status']}] {cmp_res['detail']}")
        if cmp_res["expected"]:
            print(f"- 预期台词: {cmp_res['expected']}")
    return 0


def cmd_timing_calibrate(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, sb_path = _load_project(pdir)
    tcfg = config.get("timing", {}) or {}
    raw_mult = getattr(args, "multiplier", None)
    multiplier = float(raw_mult) if raw_mult is not None else float(tcfg.get("asr_duration_multiplier", 1.1))
    pause = float(tcfg.get("asr_pause_threshold_seconds", 0.45))

    ref_path: Path | None = None
    raw_ref = (project.ref_video_path or "").strip()
    if raw_ref:
        rp = Path(raw_ref)
        if rp.is_absolute():
            if rp.is_file():
                ref_path = rp
        else:
            for cand in (pdir / rp, ROOT_DIR / rp):
                if cand.is_file():
                    ref_path = cand
                    break
    if ref_path is None:
        cands = sorted((pdir / "input").glob("ref.*"))
        if cands:
            ref_path = cands[0]

    asr_data: dict[str, Any] | None = None
    if ref_path is not None and ref_path.is_file():
        acfg = config.get("asr", {}) or {}
        res = transcribe_with_word_timestamps(
            ref_path,
            config=config,
            model=str(acfg.get("default_model", "paraformer-large")),
            pause_threshold_sec=pause,
        )
        if res.get("ok"):
            asr_data = res
        else:
            print(f"[ASR WARN] 逐字时间戳识别失败，按无台词时间轴估算: {res.get('error')}", file=sys.stderr)
            asr_data = {"utterances": [], "engine": str(res.get("engine") or "asr-failed")}
    else:
        print("[ASR WARN] 未找到参考视频，按无台词时间轴估算。", file=sys.stderr)

    report = calibrate_project_timing(
        project,
        config=config,
        multiplier=multiplier,
        asr_data=asr_data,
        apply=bool(getattr(args, "apply", False)),
        overwrite_beats=bool(getattr(args, "overwrite_beats", False)),
    )
    if getattr(args, "apply", False):
        project.save(sb_path)

    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0

    print(
        f"=== {report.multiplier:g}x 自适应时长校准 — {project.project_name}"
        f"（ASR: {report.asr_engine or '无'}，句段: {report.utterance_count}） ==="
    )
    print(
        f"镜号 | 原片区间 | 实测发声跨度 | 当前设定 | {report.multiplier:g}x建议时长 | 尾端空白风险"
    )
    print("-----|----------|--------------|----------|--------------|-------------")
    for a in report.shots:
        range_txt = f"{a.orig_start_sec:.2f}-{a.orig_end_sec:.2f}s"
        span_txt = (
            f"{a.speech_span_sec:.2f}s"
            if a.utterance_count > 0
            else f"{a.speech_span_sec:.2f}s(无台词)"
        )
        cur_txt = f"{int(round(a.current_duration_sec))}s"
        rec_txt = f"{a.recommended_duration_sec}s"
        if a.dead_air_risk:
            risk_txt = (
                f"[RISK] 尾端空白 {a.trailing_dead_air_sec:.2f}s "
                f"({a.trailing_dead_air_ratio:.0%})"
            )
        elif a.utterance_count > 0:
            risk_txt = (
                f"正常（空白 {a.trailing_dead_air_sec:.2f}s/{a.trailing_dead_air_ratio:.0%}）"
            )
        else:
            risk_txt = (
                f"无台词（空白 {a.trailing_dead_air_sec:.2f}s/{a.trailing_dead_air_ratio:.0%}）"
            )
        print(f"{a.shot_id} | {range_txt} | {span_txt} | {cur_txt} | {rec_txt} | {risk_txt}")

    print(
        f"\n原片合计 {report.total_orig_sec:.2f}s / 当前设定合计 {report.total_current_sec}s / "
        f"建议合计 {report.total_recommended_sec}s"
    )
    if report.dead_air_risk_shots:
        print(f"[尾端空白风险镜头] {', '.join(str(x) for x in report.dead_air_risk_shots)}")
    for w in report.warnings:
        print(f"[WARN] {w}")
    if getattr(args, "apply", False):
        print(f"已应用建议时长与节拍并写回: {sb_path}")
    else:
        print("当前为预演模式（未修改分镜）；加 --apply 写回分镜，加 --overwrite-beats 覆盖已有节拍。")
    return 0


def cmd_covers(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, _ = _load_project(pdir)
    ensure_asset_paths(project, pdir)
    md_path, spec_path = export_cover_package(
        project,
        pdir,
        config,
        title=args.title or "",
        subtitle=args.subtitle or "",
        story_hook=args.hook or "",
        mood=args.mood or "",
    )
    print(f"=== Step 5 · 宣发双封面制作单已导出（4:3 + 3:4）===")
    print(f"- 制作指引与无字底图提示词: {md_path}")
    print(f"- /artboard 结构化规格: {spec_path}")
    print("下一步：")
    print("  1) 宿主 Agent 先独立生成 3:4 与 4:3 两张无字电影海报底图到 output/covers/raw/（严禁任何文字与拼图）；")
    print("  2) 立即调用本地 /artboard 技能，读取 cover_prompts.md 完成 1080x1440 与 1440x1080 双封面排版并导出到 output/covers/。")
    return 0


def cmd_voice_prompts(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, sb_path = _load_project(pdir)
    ensure_asset_paths(project, pdir)
    out_md = export_voice_prompts(project, pdir)
    project.save(sb_path)
    print(f"小云雀网页端声音生成提示词与试音文本已导出至: {out_md}")
    print(f"请将下载的 5-15s 参考音频按角色代号命名放入: {pdir / 'input' / 'voices'}")
    print(f"放好后运行: python run.py bind-voices {args.project}")
    return 0


def cmd_bind_voices(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, sb_path = _load_project(pdir)
    ensure_asset_paths(project, pdir)
    summary = bind_voice_assets(project, pdir)
    project.save(sb_path)
    print(f"=== 角色参考音频绑定结果（目录: {summary['voices_dir']}）===")
    for item in summary["bound"]:
        dur = f"{item['duration_sec']}s" if item["duration_sec"] is not None else "未知时长"
        print(f"[OK] {item['role_id']} -> {item['path']} ({dur})")
    if summary["missing"]:
        print(f"[待补充] 未找到以下角色的参考音频: {summary['missing']}")
    for w in summary["warnings"]:
        print(f"[WARN] {w}")
    return 0


def cmd_review_frames(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, _sb_path = _load_project(pdir)
    ensure_asset_paths(project, pdir)
    html_path = build_keyframe_review_html(project, pdir, config)
    missing = [
        s.shot_id
        for s in project.shots
        if not s.first_frame_image_path or not Path(s.first_frame_image_path).exists()
    ]
    print(f"闸门 2 首帧审核画廊已生成: {html_path}")
    plan = build_transition_plan(project, config)
    if plan:
        print("=== 转场与合片计划 ===")
        for line in format_transition_plan(plan):
            print(f"- {line}")
    if missing:
        print(f"尚缺以下镜头的静态首帧图: {missing}")
        print("请先运行 prepare 查看素材任务单与外部 AI 转交指引；宿主有生图能力时按 keyframes/prompts/ 直接生成。")
    else:
        print("所有静态首帧图已就绪！人工确认画廊无误后，可运行 gen-videos 进入首镜试生成。")
    return 0


def cmd_extract_tail(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    clip_path = pdir / "clips" / f"shot_{args.shot:02d}.mp4"
    if not clip_path.is_file():
        print(f"[ERROR] 尚未生成该镜片段，无法抽取尾帧: {clip_path}", file=sys.stderr)
        return 1
    out_raw = pdir / "keyframes" / "raw_tails" / f"shot_{args.shot:02d}_raw_tail.png"
    saved = extract_raw_tail_for_wash(clip_path, out_raw)
    print(f"已抽取原始尾帧至: {saved}")
    print("[红线提醒] 严禁将此原始尾帧直接送入小云雀！请先交由宿主 Agent 结合人物卡做低幅度洗图重绘，再保存到下一镜首帧路径。")
    return 0


def cmd_review_clip(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, _ = _load_project(pdir)
    shot = _get_shot(project, args.shot)
    if shot is None:
        print(f"[ERROR] 未找到镜头 {args.shot}", file=sys.stderr)
        return 1
    clip = pdir / "clips" / f"shot_{shot.shot_id:02d}.mp4"
    if not clip.exists():
        print(f"[ERROR] 尚未生成该镜片段: {clip}", file=sys.stderr)
        return 1
    state = WorkflowState.load(pdir)
    result = auto_check_clip(
        project,
        shot,
        clip,
        run_asr=bool(getattr(args, "asr", False)),
        asr_config=config,
        asr_model=getattr(args, "asr_model", None),
    )
    state.record_self_check(shot.shot_id, result)
    store = JobStateStore(pdir / "clips" / "jobs_state.json")
    job_entry = store.get(f"shot_{shot.shot_id:02d}")
    html_path = build_clip_review_html(
        project, pdir, shot, result, job_entry, config, mode=state.mode
    )
    if job_entry:
        job_entry["review_html"] = str(html_path)
        store.set(f"shot_{shot.shot_id:02d}", job_entry)
    state.save()
    print(format_auto_check(result))
    print(f"审片页已生成: {html_path}")
    print("请宿主 Agent 先按审片页逐项自检，再请用户审片确认：")
    print(f"  通过: python run.py approve-clip {args.project} --shot {shot.shot_id}" + (" --mode full_auto|per_shot" if shot.shot_id == 1 else " [--mode full_auto|per_shot]"))
    print(f"  不通过: python run.py reject-clip {args.project} --shot {shot.shot_id} --feedback \"具体修改意见\"")
    return 0 if result.get("ok") else 2


def cmd_approve_clip(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, _ = _load_project(pdir)
    shot = _get_shot(project, args.shot)
    if shot is None:
        print(f"[ERROR] 未找到镜头 {args.shot}", file=sys.stderr)
        return 1
    clip = pdir / "clips" / f"shot_{shot.shot_id:02d}.mp4"
    if not clip.exists():
        print(f"[ERROR] 尚未生成该镜片段，不能审批: {clip}", file=sys.stderr)
        return 1
    state = WorkflowState.load(pdir)
    gate = _gate_enabled(config)

    if shot.shot_id == 1 and gate:
        if not state.first_clip_approved and not args.mode:
            print("[NEED_USER_CHOICE] 首镜已通过审片，请先询问用户选择后续流程后再执行：")
            print(f"  A 全流程自动生成: python run.py approve-clip {args.project} --shot 1 --mode full_auto")
            print(f"  B 逐镜审片(推荐,避免浪费积分): python run.py approve-clip {args.project} --shot 1 --mode per_shot")
            return 1
    if shot.shot_id > 1 and gate and not state.first_clip_approved:
        print("[BLOCKED] 首镜闸门尚未通过，请先 approve-clip --shot 1 --mode full_auto|per_shot", file=sys.stderr)
        return 1

    result = state.last_self_check(shot.shot_id) or auto_check_clip(project, shot, clip)
    if not result.get("ok") and not args.force:
        print("[BLOCKED] 自动自检存在 FAIL 项，不能直接审批通过（确认无误可加 --force 覆盖）：")
        print(format_auto_check(result))
        return 2

    if args.mode:
        state.set_mode(args.mode)
    elif shot.shot_id == 1 and gate and not state.mode:
        print("[ERROR] 缺少 --mode full_auto|per_shot", file=sys.stderr)
        return 1
    elif shot.shot_id == 1 and not state.mode:
        default_mode = str(config.get("workflow", {}).get("default_mode", "") or "full_auto")
        state.set_mode(default_mode if default_mode in ("full_auto", "per_shot") else "full_auto")

    state.approve(shot.shot_id, args.note or "")
    state.save()
    # Clear "rejected" job status so normal skip logic works again.
    store = JobStateStore(pdir / "clips" / "jobs_state.json")
    key = f"shot_{shot.shot_id:02d}"
    entry = store.get(key)
    if entry and entry.get("status") == "rejected":
        entry["status"] = "succeeded"
        store.set(key, entry)
    print(f"[APPROVED] 镜头 {shot.shot_id:02d} 已通过人工审片。当前模式：{state.mode or '未设定'}；已通过镜头：{sorted(int(k) for k in state.approved_shots)}")
    if state.mode == "full_auto":
        print(f"下一步: python run.py gen-videos {args.project}  # 自动跑完剩余未完成镜头")
    else:
        print(f"下一步: python run.py gen-videos {args.project}  # 每次只生成『下一待审镜头』并自动暂停")
    return 0


def cmd_reject_clip(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, _ = _load_project(pdir)
    shot = _get_shot(project, args.shot)
    if shot is None:
        print(f"[ERROR] 未找到镜头 {args.shot}", file=sys.stderr)
        return 1
    clip = pdir / "clips" / f"shot_{shot.shot_id:02d}.mp4"
    if not clip.exists():
        print(f"[ERROR] 尚未生成该镜片段，不能驳回: {clip}", file=sys.stderr)
        return 1
    state = WorkflowState.load(pdir)
    state.reject(shot.shot_id, args.feedback)
    state.save()
    store = JobStateStore(pdir / "clips" / "jobs_state.json")
    key = f"shot_{shot.shot_id:02d}"
    entry = store.get(key)
    if entry:
        entry["status"] = "rejected"
        entry["reject_feedback"] = args.feedback
        store.set(key, entry)
    if shot.shot_id == 1:
        print("[REJECTED] 首镜未通过：已记录修改意见并重置后续模式选择；重抽并再次审片通过后需重新询问用户选择 full_auto / per_shot。")
    else:
        print("[REJECTED] 已记录修改意见，等待重抽。")
    print(f"请重抽：python run.py gen-videos {args.project} --retry-shot {shot.shot_id}")
    print("（重抽时修改意见会自动追加到该镜视频提示词末尾，作为最高优先级修正要求；若属结构性问题，请同时调整 storyboard 字段后重跑 validate。）")
    return 0


def cmd_gen_videos(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, sb_path = _load_project(pdir)
    sanitize = bool(getattr(args, "sanitize", False) or config.get("moderation", {}).get("moderation_sanitize", False))

    # Always recompile prompts from the latest storyboard so stale compiled prompts
    # can never slip past validation and be submitted.
    ensure_asset_paths(project, pdir)
    _compile_project_prompts(
        project,
        config,
        sanitize=sanitize,
        disable_phonetic_guard=bool(getattr(args, "no_phonetic_replace", False)),
    )

    # Hard gate before spending any credits
    report = validate_project(project, config, check_files=not args.dry_run, sanitize=sanitize)
    if not report.passed:
        print("[BLOCKED] 红线校验未通过，已拦截提交（未消耗任何积分）：")
        print(report.format_text())
        return 2
    project.save(sb_path)

    vcfg = config.get("video_generation", {})
    model = args.model or vcfg.get("model", "Seedance_2.5")
    resolution = args.resolution or vcfg.get("resolution", "720p")
    use_draft = bool(args.draft or vcfg.get("use_draft_preview", False))
    max_retries = int(vcfg.get("max_retries_per_shot", 2))

    clips_dir = pdir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    store = JobStateStore(clips_dir / "jobs_state.json")
    state = WorkflowState.load(pdir)
    gate = _gate_enabled(config)
    dry_run = bool(args.dry_run)

    def clip_ready(shot_id: int) -> bool:
        key = f"shot_{shot_id:02d}"
        entry = store.get(key)
        out = entry.get("output_path") or str(clips_dir / f"shot_{shot_id:02d}.mp4")
        return entry.get("status") == "succeeded" and Path(out).exists()

    def clip_file(shot_id: int) -> Path:
        entry = store.get(f"shot_{shot_id:02d}")
        return Path(entry.get("output_path") or (clips_dir / f"shot_{shot_id:02d}.mp4"))

    stop_after_one = False
    if dry_run:
        target_shots = list(project.shots)
        if args.shot is not None:
            target_shots = [s for s in target_shots if s.shot_id == args.shot]
        if args.retry_shot is not None:
            target_shots = [s for s in project.shots if s.shot_id == args.retry_shot]
    else:
        target_shots: list[ShotSpec] = []
        first_shot = project.shots[0]
        if gate and not state.first_clip_approved:
            if args.retry_shot is not None and args.retry_shot != 1:
                print("[BLOCKED] 首镜谨慎闸门未通过：必须先完成镜头 1 的生成、自检与用户审片。", file=sys.stderr)
                return 3
            if args.shot is not None and args.shot != 1:
                print("[BLOCKED] 首镜谨慎闸门未通过：请先运行 gen-videos --shot 1。", file=sys.stderr)
                return 3
            if clip_ready(1) and args.retry_shot != 1:
                shot1 = first_shot
                result = state.last_self_check(1) or auto_check_clip(project, shot1, clip_file(1))
                state.record_self_check(1, result)
                html_path = build_clip_review_html(
                    project, pdir, shot1, result, store.get("shot_01"), config, mode=state.mode
                )
                state.save()
                print(format_auto_check(result))
                print("[PAUSED · 首镜谨慎闸门] 镜头 1 已生成但尚未获得用户确认，已暂停后续生成（未消耗更多积分）。")
                print(f"审片页: {html_path}")
                print("请宿主 Agent 先按审片页逐项自检，再请用户审片确认。通过后请询问用户选择后续流程：")
                print(f"  A 全流程自动: python run.py approve-clip {args.project} --shot 1 --mode full_auto")
                print(f"  B 逐镜审片(推荐): python run.py approve-clip {args.project} --shot 1 --mode per_shot")
                print(f"  不通过: python run.py reject-clip {args.project} --shot 1 --feedback \"修改意见\" → gen-videos --retry-shot 1")
                return 0
            target_shots = [first_shot]
            stop_after_one = True
        else:
            mode = state.mode
            if args.retry_shot is not None:
                target_shots = [s for s in project.shots if s.shot_id == args.retry_shot]
                if not target_shots:
                    print(f"[ERROR] 未找到镜头 {args.retry_shot}", file=sys.stderr)
                    return 1
                stop_after_one = True
            elif args.shot is not None:
                target_shots = [s for s in project.shots if s.shot_id == args.shot]
                if not target_shots:
                    print(f"[ERROR] 未找到镜头 {args.shot}", file=sys.stderr)
                    return 1
                if gate and mode == "per_shot":
                    missing_prev = [
                        s.shot_id
                        for s in project.shots
                        if s.shot_id < args.shot and not state.is_approved(s.shot_id)
                    ]
                    if missing_prev:
                        print(f"[BLOCKED · per_shot] 请先按顺序完成并审批前一镜（未通过：{missing_prev}），再生成镜头 {args.shot}。", file=sys.stderr)
                        return 3
                stop_after_one = True
            else:
                if not mode:
                    default_mode = str(config.get("workflow", {}).get("default_mode", "") or "")
                    if default_mode in ("full_auto", "per_shot"):
                        mode = default_mode
                        state.set_mode(mode)
                        state.save()
                    else:
                        print("[BLOCKED] 尚未选定后续生成模式。请先运行：")
                        print(f"  python run.py approve-clip {args.project} --shot 1 --mode full_auto|per_shot")
                        return 3
                if mode == "full_auto":
                    target_shots = [s for s in project.shots if not clip_ready(s.shot_id)]
                    if not target_shots:
                        print("[DONE] 所有镜头已生成完成。")
                        return 0
                    stop_after_one = False
                else:  # per_shot
                    nxt = next((s for s in project.shots if not state.is_approved(s.shot_id)), None)
                    if nxt is None:
                        print("[DONE] 所有镜头均已通过人工审片。")
                        return 0
                    if clip_ready(nxt.shot_id):
                        result = state.last_self_check(nxt.shot_id) or auto_check_clip(
                            project, nxt, clip_file(nxt.shot_id)
                        )
                        state.record_self_check(nxt.shot_id, result)
                        html_path = build_clip_review_html(
                            project,
                            pdir,
                            nxt,
                            result,
                            store.get(f"shot_{nxt.shot_id:02d}"),
                            config,
                            mode=state.mode,
                        )
                        state.save()
                        print(format_auto_check(result))
                        print(f"[PAUSED · 逐镜审片] 镜头 {nxt.shot_id:02d} 已生成，等待用户审片（后续镜头尚未提交，未消耗积分）。")
                        print(f"审片页: {html_path}")
                        print(f"  通过: python run.py approve-clip {args.project} --shot {nxt.shot_id}")
                        print(f"  不通过: python run.py reject-clip {args.project} --shot {nxt.shot_id} --feedback \"修改意见\"")
                        return 0
                    target_shots = [nxt]
                    stop_after_one = True

    client = XYQClient(config, dry_run=dry_run, rate_state_file=clips_dir / ".last_submit_ts")
    watchdog_cfg = WatchdogConfig.from_config(config)
    watchdog = JobWatchdog(watchdog_cfg)
    state_dir = clips_dir
    if not dry_run:
        reset_circuit_breaker(state_dir)
    consecutive_failed_shots = 0
    failed_shot_keys: list[str] = []
    circuit_tripped = False
    abort_non_retriable = False

    for shot in target_shots:
        key = f"shot_{shot.shot_id:02d}"
        prev = store.get(key)
        prev_clip = Path(prev.get("output_path") or clips_dir / f"{key}.mp4")
        if (
            prev.get("status") == "succeeded"
            and prev_clip.exists()
            and args.retry_shot != shot.shot_id
            and not args.promote_draft
        ):
            print(f"[SKIP] {key} 已生成完成: {prev.get('output_path')}")
            continue

        # Collect character cards & speaker reference audio (NO ref video, NO raw tail frame)
        char_imgs: list[str] = []
        audio_files: list[str] = []
        for cp in shot.characters:
            prof = project.get_character(cp.role_id)
            if prof and prof.character_card_path and Path(prof.character_card_path).exists():
                char_imgs.append(prof.character_card_path)
        for spk in dict.fromkeys(d.speaker_id for d in shot.dialogues):
            prof = project.get_character(spk)
            if prof and prof.voice_audio_path and Path(prof.voice_audio_path).exists():
                audio_files.append(prof.voice_audio_path)

        feedback = state.active_feedback(shot.shot_id)
        prompt_to_send = shot.compiled_video_prompt
        if feedback:
            prompt_to_send = (
                f"{prompt_to_send}\n【本轮返工修改意见（最高优先级，必须逐条修正）】\n"
                + "\n".join(f"- {line.strip()}" for line in feedback.splitlines() if line.strip())
            )

        draft_tid = prev.get("draft_task_id") if args.promote_draft else None
        abandoned_runs: list[dict[str, Any]] = list(prev.get("abandoned_runs") or [])
        shot_failed_ultimate = False
        shot_succeeded_ultimate = False
        attempts = 0
        while attempts <= max_retries:
            attempts += 1
            # Resume an already-submitted (running/timeout) run instead of submitting a
            # brand-new job, which would double-charge credits.
            resumed = (
                not dry_run
                and attempts == 1
                and prev.get("status") in ("running", "timeout")
                and bool(prev.get("thread_id"))
                and bool(prev.get("run_id"))
                and args.retry_shot != shot.shot_id
                and not args.promote_draft
            )
            if resumed:
                thread_id = str(prev.get("thread_id"))
                run_id = str(prev.get("run_id"))
                print(f"[RESUME] {key} 复用已提交任务继续查询（不重复提交、不重复扣积分）: thread={thread_id} run={run_id}")
            else:
                print(f"[SUBMIT] {key} (时长 {shot.duration_sec}s, 模型 {model}, 第 {attempts} 次尝试)...")
                if feedback:
                    print(f"[REVISION] 已附加返工修改意见: {feedback[:120]}")
                sub = client.submit_video(
                    prompt=prompt_to_send,
                    first_frame_image=shot.first_frame_image_path,
                    character_images=char_imgs,
                    audio_files=audio_files,
                    duration=shot.duration_sec,
                    ratio=project.ratio,
                    model=model,
                    resolution=resolution,
                    use_draft=use_draft and not draft_tid,
                    draft_task_id=draft_tid,
                )
                if dry_run:
                    print(f"[DRY-RUN] {sub.stdout}")
                    break

                data = sub.data if isinstance(sub.data, dict) else {}
                thread_id = data.get("thread_id", "")
                run_id = data.get("run_id", "")
                if not sub.ok or not thread_id or not run_id:
                    err_txt = f"{sub.stdout}\n{sub.stderr}"
                    if is_non_retriable_error(err_txt):
                        store.set(
                            key,
                            {
                                "status": "failed",
                                "error": err_txt[-500:],
                                "attempts": attempts,
                                "revision_feedback": feedback,
                                "abandoned_runs": abandoned_runs,
                            },
                        )
                        print(f"[ABORT] {key} 提交命中不可重试错误（余额/积分/审核类），已立即中止: {err_txt[-200:]}")
                        abort_non_retriable = True
                        shot_failed_ultimate = True
                        break
                    if ("暂时无法生成" in err_txt or "16010" in err_txt) and attempts <= max_retries:
                        wait_s = client.submit_interval
                        print(f"[RETRY] {key} 遇平台瞬时失败/限频，等待 {wait_s}s 后重试...")
                        if wait_s > 0:
                            time.sleep(wait_s)
                        continue
                    store.set(
                        key,
                        {
                            "status": "submit_failed",
                            "error": err_txt[-500:],
                            "attempts": attempts,
                            "revision_feedback": feedback,
                            "abandoned_runs": abandoned_runs,
                        },
                    )
                    print(f"[FAIL] {key} 提交失败: {err_txt[-300:]}")
                    shot_failed_ultimate = True
                    break

                store.set(
                    key,
                    {
                        "status": "running",
                        "thread_id": thread_id,
                        "run_id": run_id,
                        "model": model,
                        "attempts": attempts,
                        "web_thread_link": data.get("web_thread_link", ""),
                        "revision_feedback": feedback,
                        "abandoned_runs": abandoned_runs,
                    },
                )

            # Watchdog replaces blind polling: three-stage anomaly detection.
            verdict = watchdog.watch_run(
                client=client,
                thread_id=thread_id,
                run_id=run_id,
                download_dir=clips_dir / key,
                shot_key=key,
                state_dir=state_dir,
            )
            poll = verdict.cli_result
            outcome = verdict.outcome

            if outcome == "succeeded":
                pdata = poll.data if poll and isinstance(poll.data, dict) else {}
                videos = pdata.get("videos", []) if isinstance(pdata.get("videos"), list) else []
                if not videos:
                    store.set(
                        key,
                        {
                            "status": "download_failed",
                            "thread_id": thread_id,
                            "run_id": run_id,
                            "model": model,
                            "error": "服务端返回 succeeded 但 videos 为空",
                            "attempts": attempts,
                            "revision_feedback": feedback,
                            "abandoned_runs": abandoned_runs,
                        },
                    )
                    print(f"[FAIL] {key} 服务端返回 succeeded 但未返回任何视频文件。")
                    shot_failed_ultimate = True
                    break

                first_video = videos[0] if isinstance(videos[0], dict) else {}
                raw_str = str(first_video.get("output_path") or "").strip()
                raw_out = Path(raw_str) if raw_str else None
                final_clip = clips_dir / f"{key}.mp4"
                if raw_out is not None and raw_out.is_file():
                    try:
                        if raw_out.resolve() != final_clip.resolve():
                            shutil.copy2(raw_out, final_clip)
                    except OSError as exc:
                        print(f"[WARN] {key} 复制下载产物失败: {exc}")
                if not final_clip.exists() or final_clip.stat().st_size <= 0:
                    store.set(
                        key,
                        {
                            "status": "download_failed",
                            "thread_id": thread_id,
                            "run_id": run_id,
                            "model": model,
                            "error": f"服务端成功但本地片段缺失或为空: {final_clip}",
                            "attempts": attempts,
                            "revision_feedback": feedback,
                            "abandoned_runs": abandoned_runs,
                        },
                    )
                    print(f"[FAIL] {key} 服务端成功但本地文件缺失/为空，未标记完成。")
                    shot_failed_ultimate = True
                    break
                contact_path = None
                if config.get("output", {}).get("generate_contact_sheet", True):
                    contact_path = generate_contact_sheet(
                        final_clip, clips_dir / f"{key}_contact_12f.jpg"
                    )
                auto = auto_check_clip(project, shot, final_clip)
                state.record_self_check(shot.shot_id, auto)
                state.save()
                store.set(
                    key,
                    {
                        "status": "succeeded",
                        "thread_id": thread_id,
                        "run_id": run_id,
                        "model": model,
                        "draft_task_id": first_video.get("draft_task_id"),
                        "output_path": str(final_clip),
                        "contact_sheet": str(contact_path) if contact_path else "",
                        "attempts": attempts,
                        "revision_feedback": feedback,
                        "abandoned_runs": abandoned_runs,
                        "auto_check": {
                            "ok": auto.get("ok"),
                            "checked_at": auto.get("checked_at"),
                            "checks": auto.get("checks", []),
                        },
                    },
                )
                pass_n = sum(1 for c in auto.get("checks", []) if c["status"] == "PASS")
                warn_n = sum(1 for c in auto.get("checks", []) if c["status"] == "WARN")
                fail_n = sum(1 for c in auto.get("checks", []) if c["status"] == "FAIL")
                print(
                    f"[OK] {key} 已下载: {final_clip} ｜ 自动自检 "
                    f"{'PASS' if auto.get('ok') else 'FAIL'} ({pass_n} PASS / {warn_n} WARN / {fail_n} FAIL)"
                )
                shot_succeeded_ultimate = True
                break

            if outcome == "canceled":
                store.set(
                    key,
                    {
                        "status": "canceled",
                        "thread_id": thread_id,
                        "run_id": run_id,
                        "model": model,
                        "error": verdict.reason,
                        "attempts": attempts,
                        "revision_feedback": feedback,
                        "abandoned_runs": abandoned_runs,
                    },
                )
                print(f"[CANCELED] {key} 看门狗监测已取消: {verdict.reason}")
                break

            if outcome == "input_required":
                store.set(
                    key,
                    {
                        "status": "input_required",
                        "thread_id": thread_id,
                        "run_id": run_id,
                        "model": model,
                        "error": verdict.reason,
                        "attempts": attempts,
                        "revision_feedback": feedback,
                        "abandoned_runs": abandoned_runs,
                    },
                )
                print(f"[FAIL] {key} 任务需要人工输入/处理: {verdict.reason}")
                shot_failed_ultimate = True
                break

            abandon_outcome = outcome in ("silent_failed", "stalled", "cli_error")
            if abandon_outcome:
                abandoned_id = verdict.abandoned_run_id or run_id
                abandoned_runs.append(
                    {
                        "run_id": abandoned_id,
                        "thread_id": thread_id,
                        "outcome": outcome,
                        "reason": verdict.reason,
                        "elapsed_seconds": round(verdict.elapsed_seconds, 3),
                        "poll_count": verdict.poll_count,
                        "last_status": verdict.last_status,
                        "abandoned_at": utc_now_iso(),
                    }
                )
                mark_stalled_abandoned(
                    state_dir,
                    shot_key=key,
                    thread_id=thread_id,
                    run_id=abandoned_id,
                    outcome=outcome,
                    reason=verdict.reason,
                    elapsed_seconds=verdict.elapsed_seconds,
                )
                store.set(
                    key,
                    {
                        "status": "stalled_abandoned",
                        "thread_id": thread_id,
                        "run_id": run_id,
                        "model": model,
                        "error": verdict.reason,
                        "attempts": attempts,
                        "revision_feedback": feedback,
                        "abandoned_runs": abandoned_runs,
                        "stalled_abandoned": True,
                    },
                )
                print(
                    f"[WATCHDOG] {key} 判定 {outcome}: {verdict.reason} "
                    f"（已记录 stalled_abandoned，abandoned_run_id={abandoned_id}）"
                )

            if verdict.retriable and attempts <= max_retries:
                wait_s = max(0, int(client.submit_interval))
                print(
                    f"[RETRY] {key} 看门狗判定 {outcome}（{verdict.reason}），"
                    f"等待 {wait_s}s 后进行第 {attempts + 1} 次尝试..."
                )
                if wait_s > 0:
                    time.sleep(wait_s)
                continue

            if outcome == "failed":
                store.set(
                    key,
                    {
                        "status": "failed",
                        "thread_id": thread_id,
                        "run_id": run_id,
                        "model": model,
                        "error": verdict.reason[-500:],
                        "attempts": attempts,
                        "revision_feedback": feedback,
                        "abandoned_runs": abandoned_runs,
                        "stalled_abandoned": bool(abandoned_runs),
                    },
                )
                print(f"[FAIL] {key} 生成失败（{outcome}）: {verdict.reason[-300:]}")
            elif abandon_outcome:
                print(
                    f"[FAIL] {key} 看门狗重试耗尽，最终状态 stalled_abandoned: {verdict.reason}"
                )
            shot_failed_ultimate = True
            if not verdict.retriable and has_non_retriable_error(verdict.reason):
                print(f"[ABORT] {key} 命中不可重试错误，立即中止后续镜头: {verdict.reason}")
                abort_non_retriable = True
            break

        if abort_non_retriable:
            break

        if not dry_run:
            if shot_failed_ultimate:
                consecutive_failed_shots += 1
                failed_shot_keys.append(key)
                if consecutive_failed_shots >= watchdog_cfg.circuit_breaker_consecutive_shots:
                    cb_reason = (
                        f"连续 {consecutive_failed_shots} 镜失败/卡死: "
                        f"{', '.join(failed_shot_keys)}"
                    )
                    trip_circuit_breaker(
                        state_dir,
                        consecutive_failures=consecutive_failed_shots,
                        shot_keys=list(failed_shot_keys),
                        reason=cb_reason,
                    )
                    print(f"[CIRCUIT BREAKER] {cb_reason} → 已熔断暂停，停止继续消耗积分！")
                    circuit_tripped = True
                    break
            elif shot_succeeded_ultimate:
                consecutive_failed_shots = 0
                failed_shot_keys.clear()

    if circuit_tripped:
        return 4
    if abort_non_retriable:
        return 5

    if not dry_run and stop_after_one and target_shots:
        ts = target_shots[0]
        key = f"shot_{ts.shot_id:02d}"
        if clip_ready(ts.shot_id):
            result = state.last_self_check(ts.shot_id) or auto_check_clip(project, ts, clip_file(ts.shot_id))
            state.record_self_check(ts.shot_id, result)
            job_entry = store.get(key)
            html_path = build_clip_review_html(
                project, pdir, ts, result, job_entry, config, mode=state.mode
            )
            if job_entry:
                job_entry["review_html"] = str(html_path)
                store.set(key, job_entry)
            state.save()
            print(format_auto_check(result))
            print(f"审片页: {html_path}")
            if gate and not state.first_clip_approved and ts.shot_id == 1:
                print("[PAUSED · 首镜谨慎闸门] 镜头 01 已生成并自动自检，已暂停后续生成（未消耗更多积分）。")
                print("请宿主 Agent 先逐项自检，再请用户审片。通过后请询问用户选择后续流程：")
                print(f"  A 全流程自动: python run.py approve-clip {args.project} --shot 1 --mode full_auto → 再运行 gen-videos")
                print(f"  B 逐镜审片(推荐): python run.py approve-clip {args.project} --shot 1 --mode per_shot → 每次 gen-videos 只生成下一镜")
                print(f"  不通过: python run.py reject-clip {args.project} --shot 1 --feedback \"修改意见\" → gen-videos --retry-shot 1")
            elif state.mode == "per_shot":
                print(f"[PAUSED · 逐镜审片] 镜头 {ts.shot_id:02d} 已生成，等待用户审片（后续镜头尚未提交）。")
                print(f"  通过: python run.py approve-clip {args.project} --shot {ts.shot_id}")
                print(f"  不通过: python run.py reject-clip {args.project} --shot {ts.shot_id} --feedback \"修改意见\"")
    return 0


def cmd_watch_status(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    if not pdir.exists():
        print(f"[ERROR] 项目目录不存在: {pdir}", file=sys.stderr)
        return 1
    state_dir = pdir / "clips"
    status = read_watchdog_status(state_dir)
    tail = int(getattr(args, "tail", 20) or 0)
    events = read_events(state_dir, tail=tail)
    if getattr(args, "json", False):
        print(
            json.dumps(
                {"project": args.project, "status": status, "events": events},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(f"=== 看门狗实时状态 — {args.project} ===")
    if not status:
        print("(尚无 watchdog_status.json：尚未运行 gen-videos 或尚未进入看门狗监测)")
    else:
        fields = [
            ("状态", "state"),
            ("镜头", "shot_key"),
            ("结果", "outcome"),
            ("原因", "reason"),
            ("最后状态", "last_status"),
            ("已耗时", "elapsed_seconds"),
            ("心跳次数", "poll_count"),
            ("连续 CLI 异常", "consecutive_cli_errors"),
            ("软超时(s)", "soft_timeout_seconds"),
            ("硬超时(s)", "hard_timeout_seconds"),
            ("放弃的 run", "abandoned_run_id"),
            ("可重试", "retriable"),
            ("熔断触发", "circuit_breaker_tripped"),
            ("thread", "thread_id"),
            ("run", "run_id"),
            ("更新时间", "updated_at"),
        ]
        for label, key in fields:
            if key in status:
                print(f"- {label}: {status.get(key)}")
        if status.get("circuit_breaker_tripped"):
            print(
                f"- 熔断详情: {status.get('circuit_breaker_reason', '')} "
                f"shots={status.get('circuit_breaker_shots', [])}"
            )
    print(f"\n--- 最近 {len(events)} 条事件（tail={tail}）---")
    for ev in events:
        ts = ev.get("ts", "")
        name = ev.get("event", "")
        extras = {k: v for k, v in ev.items() if k not in ("ts", "event")}
        print(f"{ts} {name} {json.dumps(extras, ensure_ascii=False)}")
    return 0


def cmd_assemble(args: argparse.Namespace, config: dict[str, Any]) -> int:
    pdir = _workspace_dir(args.project)
    project, _ = _load_project(pdir)
    clips_dir = pdir / "clips"
    clip_paths = [clips_dir / f"shot_{s.shot_id:02d}.mp4" for s in project.shots]
    missing = [p.name for p in clip_paths if not p.exists()]
    if missing:
        print(f"[ERROR] 缺少以下分镜视频，无法合片: {missing}", file=sys.stderr)
        return 1

    lufs = config.get("output", {}).get("normalize_audio_lufs", -16)
    if args.no_loudnorm:
        lufs = None
    skip_after: set[int] = set()
    if getattr(args, "no_xfade_after", ""):
        for token in str(args.no_xfade_after).split(","):
            token = token.strip()
            if token.isdigit():
                skip_after.add(int(token))

    global_xfade = float(getattr(args, "xfade", 0.0) or 0.0)
    plan = build_transition_plan(
        project,
        config,
        global_xfade=global_xfade,
        global_transition=str(getattr(args, "xfade_transition", "fade") or "fade"),
        no_xfade_after=skip_after,
    )
    print("=== 本次合片转场计划 ===")
    for line in format_transition_plan(plan):
        print(f"- {line}")

    out_file = pdir / "output" / "final.mp4"
    saved = assemble_master_video(
        clip_paths,
        out_file,
        normalize_lufs=lufs,
        xfade_duration=global_xfade,
        xfade_transition=str(getattr(args, "xfade_transition", "fade") or "fade"),
        no_xfade_after=skip_after,
        transition_plan=plan,
    )
    print(f"完整成片素材已合成（统一24fps/48kHz防切点冻结，保留各镜自然尾音）: {saved}")
    print(f"\n[下一步 · Step 5 宣发双封面] 运行 `python run.py covers {args.project} --title \"<短片标题>\"` 导出 3:4 与 4:3 无字底图提示词，并联动本地 /artboard 技能排版出双封面。")
    return 0


def cmd_phonetic_check(args: argparse.Namespace, config: dict[str, Any]) -> int:
    """Read-only phonetic guard check for storyboard dialogues or an arbitrary text."""
    guard_cfg = config.get("phonetic_guard", {}) if isinstance(config, dict) else {}
    items: list[dict[str, Any]] = []
    exempt_terms: list[str] = []

    project_name = getattr(args, "project", "") or ""
    text_arg = getattr(args, "text", None)

    if project_name:
        pdir = _workspace_dir(project_name)
        project, _ = _load_project(pdir)
        exempt_terms = project_exempt_terms(project)
        for shot in project.shots:
            for d in shot.dialogues:
                res = guard_dialogue(d.original_text, exempt_terms=exempt_terms, config=guard_cfg)
                items.append(
                    {
                        "shot_id": shot.shot_id,
                        "speaker_id": d.speaker_id,
                        "original_text": res.original_text,
                        "safe_text": res.safe_text,
                        "changed": res.changed,
                        "replacements": [r.to_dict() for r in res.replacements],
                    }
                )

    if text_arg is not None:
        res = guard_dialogue(text_arg, exempt_terms=exempt_terms, config=guard_cfg)
        items.append(
            {
                "shot_id": None,
                "speaker_id": "",
                "original_text": res.original_text,
                "safe_text": res.safe_text,
                "changed": res.changed,
                "replacements": [r.to_dict() for r in res.replacements],
            }
        )

    if not items:
        print("[ERROR] 请提供项目名称，或使用 --text \"台词文本\"。", file=sys.stderr)
        return 1

    total_replacements = sum(len(x["replacements"]) for x in items)
    changed_items = sum(1 for x in items if x["changed"])

    if getattr(args, "json", False):
        payload = {
            "project": project_name or None,
            "checked_lines": len(items),
            "changed_lines": changed_items,
            "total_replacements": total_replacements,
            "items": items,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print("=== 多音字/生僻字防口误检测（只读，不修改 storyboard.json）===")
    for item in items:
        if item["shot_id"] is not None:
            header = f"[镜头 {item['shot_id']} / {item['speaker_id']}]"
        else:
            header = "[文本检测]"
        print(header)
        print(f"  原文    : {item['original_text']}")
        print(f"  防口误  : {item['safe_text']}")
        if item["replacements"]:
            for rep in item["replacements"]:
                print(
                    f"  替换    : index={rep['index']} 「{rep['source']}」->「{rep['replacement']}」"
                    f" 拼音={rep['pinyin']} 原因={rep['reason']}"
                )
        else:
            print("  替换    : 无")
    print(
        f"\n共检查 {len(items)} 条台词，{changed_items} 条发生替换，合计 {total_replacements} 处替换。"
    )
    return 0


def _bridge_client(config: dict[str, Any], timeout: float = 30.0) -> BridgeClient:
    cfg = resolve_bridge_config(config, ROOT_DIR)
    token = get_or_create_token(cfg["token_file"])
    return BridgeClient(
        host=cfg["host"], port=cfg["port"], token=token, timeout=timeout
    )


def cmd_bridge(args: argparse.Namespace, config: dict[str, Any]) -> int:
    action = getattr(args, "bridge_action", "") or ""
    cfg = resolve_bridge_config(config, ROOT_DIR)
    if action == "serve":
        host = getattr(args, "host", None) or cfg["host"]
        port = args.port if getattr(args, "port", None) is not None else cfg["port"]
        token = get_or_create_token(cfg["token_file"])
        server = BrowserBridgeServer(
            host=host,
            port=port,
            token=token,
            token_path=cfg["token_file"],
            allow_video_generation=cfg["allow_video_generation"],
            max_image_requests_per_session=cfg["max_image_requests_per_session"],
            command_timeout_seconds=cfg["command_timeout_seconds"],
        )
        print("=== 本地小云雀浏览器 Bridge 中继服务 ===")
        print(f"监听地址  : http://{host}:{port} (仅本机回环)")
        print(f"WebSocket : ws://{host}:{port}/ws")
        print(f"配对令牌  : {token}")
        print(f"令牌文件  : {cfg['token_file']}")
        print(
            f"安全策略  : 视频生成={'允许(非默认!)' if cfg['allow_video_generation'] else '彻底禁止'} | "
            f"单会话生图上限={cfg['max_image_requests_per_session']} | "
            f"指令超时={cfg['command_timeout_seconds']:.0f}s"
        )
        print("下一步：Chrome 打开 chrome://extensions 加载 extension/，在弹窗粘贴上面的配对令牌。")
        print("按 Ctrl+C 停止服务。")
        try:
            asyncio.run(server.serve_forever())
        except KeyboardInterrupt:
            print("\n[Bridge] 服务已停止。")
        return 0

    if action == "token":
        if args.rotate:
            token = rotate_token(cfg["token_file"])
            print(token)
            print("# 配对令牌已轮换，旧令牌立即失效，请在插件弹窗中更新")
        else:
            token = get_or_create_token(cfg["token_file"])
            print(token)
        print(f"# 令牌文件: {cfg['token_file']}")
        return 0

    if action == "status":
        client = _bridge_client(config)
        res = client.status()
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            print(f"[ERROR] {res.get('error')}: {res.get('message', '')}")
            return 1
        ext = res.get("extension") or {}
        session = res.get("session") or {}
        print("=== Bridge 状态 ===")
        print(f"服务        : {res.get('service')} v{res.get('version')} @ {client.base_url}")
        print(f"扩展连接    : {'已连接' if res.get('connected') else '未连接'} (clients={res.get('client_count', 0)})")
        if ext:
            print(f"扩展版本    : {ext.get('extension_version') or '-'}")
            print(f"当前标签页  : {ext.get('tab_url') or '-'}")
            print(f"登录状态    : {'已登录' if ext.get('logged_in') else '未登录/未知'}")
        print(f"生图预算    : {session.get('image_requests_used', 0)}/{session.get('max_image_requests_per_session', 0)}")
        print(f"视频生成    : {'允许' if session.get('allow_video_generation') else '彻底禁止'}")
        print(f"紧急停止    : {'已触发' if session.get('emergency_stopped') else '未触发'}")
        tasks = res.get("recent_tasks") or []
        if tasks:
            print(f"最近任务 ({len(tasks)}):")
            for task in tasks[-5:]:
                print(f"  - {task.get('time', '')} {task.get('action') or task.get('kind') or ''} ok={task.get('ok')} err={task.get('error') or '-'}")
        return 0

    if action == "inspect":
        client = _bridge_client(config)
        res = client.dispatch("inspect_dom", {})
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            print(f"[ERROR] {res.get('error')}: {res.get('message', '')}")
            return 1
        r = res.get("result") or {}
        print("=== 小云雀页面 DOM 探测 ===")
        print(f"URL         : {r.get('url', '-')}")
        print(f"标题        : {r.get('title', '-')}")
        print(f"登录状态    : {'已登录' if r.get('logged_in') else '未登录/未知'}")
        print(f"输入框      : {r.get('prompt_input') or '未找到'}")
        print(f"textarea 数 : {r.get('textarea_count', 0)}")
        print(f"byteimg 图片: {r.get('byteimg_image_count', 0)}")
        print(f"关键元素    : {json.dumps(r.get('key_elements', {}), ensure_ascii=False)}")
        buttons = r.get("buttons") or []
        if buttons:
            print(f"按钮/标签   : {', '.join(str(b) for b in buttons[:20])}")
        return 0

    if action == "generate-image":
        ref_paths = args.ref_image or []
        encoded = encode_files_for_upload(ref_paths) if ref_paths else []
        payload: dict[str, Any] = {"prompt": args.prompt, "task_type": "image"}
        if getattr(args, "model", None):
            payload["model"] = args.model
        if getattr(args, "ratio", None):
            payload["ratio"] = args.ratio
        if getattr(args, "resolution", None):
            payload["resolution"] = args.resolution
        if getattr(args, "tab_id", None) is not None:
            payload["tab_id"] = args.tab_id
        if encoded:
            payload["reference_files"] = encoded
        client = _bridge_client(config, timeout=210.0)
        res = client.dispatch("generate_image", payload)
        if not res.get("ok"):
            print(f"[ERROR] {res.get('error')}: {res.get('message', '')}", file=sys.stderr)
            return 1
        result = res.get("result") or {}
        images = result.get("images") or result.get("urls") or []
        assets = result.get("assets") or []
        if not assets and images:
            dl_payload: dict[str, Any] = {"urls": images}
            if getattr(args, "tab_id", None) is not None:
                dl_payload["tab_id"] = args.tab_id
            dl = client.dispatch("download_assets", dl_payload)
            if dl.get("ok"):
                assets = (dl.get("result") or {}).get("assets") or assets

        if args.out_dir:
            out_dir = Path(args.out_dir).expanduser().resolve()
        elif args.project:
            out_dir = _workspace_dir(args.project) / "output" / "bridge_generated"
        else:
            out_dir = ROOT_DIR / "workspace" / "bridge_output"
        out_dir.mkdir(parents=True, exist_ok=True)

        saved_info: dict[str, Any] | None = None
        save_assets = [
            a for a in assets if isinstance(a, dict) and (a.get("base64") or a.get("data"))
        ]
        if save_assets:
            saved_info = save_bridge_assets(save_assets, out_dir)

        print("=== 网页版小云雀生图完成 ===")
        print(f"request_id  : {res.get('request_id')}")
        print(f"耗时        : {res.get('elapsed_ms', 0)} ms")
        if result.get("credits_before") is not None or result.get("credits_after") is not None:
            print(f"积分变化    : {result.get('credits_before')} -> {result.get('credits_after')}")
        print(f"图片数量    : {len(images) or len(assets)}")
        for img in images:
            print(f"  - {img}")
        reply = result.get("agent_reply") or ""
        if reply:
            print(f"Agent 回复  : {str(reply)[:300]}")
        if saved_info:
            print(f"落盘目录    : {saved_info.get('out_dir')}")
            print(f"交付清单    : {saved_info.get('delivery_file')}")
            for p in saved_info.get("saved", []):
                qa_tag = ""
                if getattr(args, "qa", False):
                    qa_res = inspect_asset_quality(p)
                    qa_tag = f" [QA={'PASS' if qa_res.get('ok') else 'FAIL'} {qa_res.get('width')}x{qa_res.get('height')}]"
                print(f"  [saved] {p}{qa_tag}")
            if saved_info.get("skipped_duplicates"):
                print(f"  [dedup] 跳过重复图片 {saved_info['skipped_duplicates']} 张")
        else:
            print("未收到可落盘的 base64 图片数据（可能仅返回了图片 URL）。")
        return 0

    if action == "tabs":
        client = _bridge_client(config)
        if getattr(args, "open_url", None):
            res = client.open_tab(url=args.open_url, active=not bool(getattr(args, "background", False)))
        elif getattr(args, "switch_id", None) is not None:
            res = client.switch_tab(args.switch_id)
        elif getattr(args, "close_id", None) is not None:
            res = client.close_tab(args.close_id)
        elif getattr(args, "reload_id", None) is not None:
            res = client.reload_tab(args.reload_id)
        elif getattr(args, "navigate_url", None):
            res = client.navigate_tab(args.navigate_url, tab_id=getattr(args, "tab_id", None))
        else:
            res = client.list_tabs()
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            print(f"[ERROR] {res.get('error')}: {res.get('message', '')}", file=sys.stderr)
            return 1
        r = res.get("result") or {}
        tabs = r.get("tabs")
        if isinstance(tabs, list):
            print(f"=== 小云雀浏览器标签页 ({len(tabs)}) ===")
            for t in tabs:
                flag = "*" if t.get("active") else " "
                print(f"  {flag} [{t.get('id')}] {t.get('title') or '-'} | {t.get('url') or '-'}")
        else:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0

    if action == "credits":
        client = _bridge_client(config)
        res = client.get_credits(tab_id=getattr(args, "tab_id", None))
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            print(f"[ERROR] {res.get('error')}: {res.get('message', '')}", file=sys.stderr)
            return 1
        r = res.get("result") or {}
        print(f"当前积分余额: {r.get('credits')} (raw={r.get('raw_text') or '-'})")
        return 0

    if action == "progress":
        client = _bridge_client(config)
        if getattr(args, "task_center", False):
            res = client.inspect_task_center(tab_id=getattr(args, "tab_id", None))
        else:
            res = client.get_progress(tab_id=getattr(args, "tab_id", None))
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            print(f"[ERROR] {res.get('error')}: {res.get('message', '')}", file=sys.stderr)
            return 1
        print(json.dumps(res.get("result") or {}, ensure_ascii=False, indent=2))
        return 0

    if action == "discover":
        client = _bridge_client(config, timeout=240.0)
        res = client.discover_models_and_pricing(
            tab_id=getattr(args, "tab_id", None),
            probe_prices=bool(getattr(args, "probe_prices", False)),
        )
        sync_info = None
        if res.get("ok") and getattr(args, "sync", False):
            est = CreditEstimator.from_file()
            sync_info = est.sync_from_discovery(res, save=True)
        if args.json:
            out = {"discovery": res, "sync": sync_info} if sync_info is not None else res
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            print(f"[ERROR] {res.get('error')}: {res.get('message', '')}", file=sys.stderr)
            return 1
        r = res.get("result") or {}
        print("=== 小云雀站点功能与模型探测完成 ===")
        print(f"URL         : {r.get('url', '-')}")
        print(f"当前积分    : {r.get('credits')}")
        mode_details = r.get("mode_details")
        if isinstance(mode_details, dict) and mode_details:
            for mname, mdata in mode_details.items():
                if isinstance(mdata, dict):
                    mlist = mdata.get("probed_models") or mdata.get("models") or []
                    print(f"  - 模式 [{mname}]: 发现 {len(mlist)} 个模型")
        else:
            modes = r.get("modes")
            if isinstance(modes, dict):
                for mname, mdata in modes.items():
                    if isinstance(mdata, dict):
                        mlist = mdata.get("probed_models") or mdata.get("models") or []
                        print(f"  - 模式 [{mname}]: 发现 {len(mlist)} 个模型")
            elif isinstance(modes, list):
                print(f"  - 可用模式: {', '.join(str(x) for x in modes)}")
        if sync_info:
            print(
                f"[SYNC] 已更新价格表: 图片 {sync_info['updated_image_models']} 个，"
                f"视频 {sync_info['updated_video_models']} 个，音频 {sync_info.get('updated_audio_models', 0)} 个，"
                f"新增 {len(sync_info['added_models'])} 个 -> {sync_info['saved_path']}"
            )
        return 0

    if action == "models":
        est = CreditEstimator.from_file()
        kind = getattr(args, "kind", None)
        if getattr(args, "cheapest", False):
            target_kind = kind or "image"
            m = est.get_cheapest_model(target_kind)
            if args.json:
                print(json.dumps(m, ensure_ascii=False, indent=2))
            else:
                print(f"最便宜 {target_kind} 模型: {m.get('name')} | {json.dumps(m, ensure_ascii=False)}")
            return 0
        if args.json:
            print(json.dumps(est.list_models(kind=kind), ensure_ascii=False, indent=2))
            return 0
        print(est.format_pricing_table(kind=kind))
        return 0

    if action == "estimate":
        est = CreditEstimator.from_file()
        kind = getattr(args, "kind", "image")
        balance = getattr(args, "balance", None)
        if balance is None and getattr(args, "live_balance", False):
            try:
                cr = _bridge_client(config, timeout=15.0).get_credits()
                if cr.get("ok"):
                    bal = (cr.get("result") or {}).get("credits")
                    if isinstance(bal, (int, float)):
                        balance = int(bal)
            except Exception:
                pass
        item: dict[str, Any] = {
            "kind": kind,
            "model": getattr(args, "model", None),
            "count": int(getattr(args, "count", 1)),
            "resolution": getattr(args, "resolution", None),
            "label": f"{kind} 生成估算",
        }
        if kind == "video":
            item["duration_seconds"] = float(getattr(args, "duration", 10.0))
        plan = est.estimate_project_plan([item], current_balance=balance)
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0
        it = plan["items"][0]
        print("=== 积分花费预估 ===")
        print(f"方案        : {it.get('note')}")
        print(f"预计消耗    : {plan['total_credits']} 积分")
        print(f"最省钱方案  : {plan['cheapest_alternative_credits']} 积分（可省 {plan['potential_savings']} 积分）")
        if plan["current_balance"] is not None:
            print(
                f"当前余额    : {plan['current_balance']} 积分 -> "
                f"{'充足' if plan['balance_sufficient'] else '余额不足'}（预计剩余 {plan['remaining_balance']}）"
            )
        return 0

    if action == "qa":
        qa = inspect_asset_quality(
            args.path,
            expected_ratio=getattr(args, "expected_ratio", None),
            require_audio=bool(getattr(args, "require_audio", False)),
        )
        if args.json:
            print(json.dumps(qa, ensure_ascii=False, indent=2))
            return 0 if qa.get("ok") else 1
        print(f"=== 素材质检 ({qa.get('kind')}) ===")
        print(f"文件        : {qa.get('path')}")
        print(f"结果        : {'PASS' if qa.get('ok') else 'FAIL'}")
        if qa.get("width"):
            print(f"分辨率      : {qa.get('width')}x{qa.get('height')}")
        if qa.get("duration_seconds") is not None:
            print(f"时长        : {qa.get('duration_seconds')}s")
        if qa.get("max_volume_db") is not None:
            print(f"音量        : mean={qa.get('mean_volume_db')} dB, max={qa.get('max_volume_db')} dB")
        for iss in qa.get("issues") or []:
            print(f"  [ISSUE] {iss}")
        for warn in qa.get("warnings") or []:
            print(f"  [WARN]  {warn}")
        return 0 if qa.get("ok") else 1

    if action == "autopilot":
        pdir = _workspace_dir(args.project)
        kinds = tuple(k.strip() for k in str(getattr(args, "kinds", "image,audio")).split(",") if k.strip())
        dry_run = not bool(getattr(args, "execute", False))
        client = None if dry_run else _bridge_client(config, timeout=240.0)
        res = autopilot_fill_missing(
            pdir,
            client=client,
            kinds=kinds,
            image_model=getattr(args, "model", None),
            dry_run=dry_run,
            max_retries=int(getattr(args, "max_retries", 2)),
            limit=getattr(args, "limit", None),
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        b = res.get("budget") or {}
        print(f"=== 缺失素材自动补全 ({'DRY-RUN 预演' if dry_run else '实跑执行'}) ===")
        print(f"选用生图模型: {res.get('image_model')}")
        print(f"待补素材数  : {res.get('selected_count')} | 预计积分: {b.get('total_credits', 0)}")
        if dry_run:
            for t in res.get("targets") or []:
                print(f"  - [{t['kind']}] {t['label']} -> {t['target_path']}")
                print(f"      提示词: {str(t.get('prompt', ''))[:100]}")
        else:
            print(f"成功生成    : {len(res.get('generated') or [])} | 失败: {len(res.get('failed') or [])} | 跳过: {len(res.get('skipped') or [])}")
            for g in res.get("generated") or []:
                print(f"  [OK]   {g['label']} -> {g['path']} (第 {g['attempt']} 次通过质检)")
            for f in res.get("failed") or []:
                print(f"  [FAIL] {f['label']}: {f['error']}")
        return 0 if res.get("ok") else 1

    if action == "batch":
        tasks_path = Path(args.tasks_file).expanduser().resolve()
        if not tasks_path.exists():
            print(f"[ERROR] 批量任务文件不存在: {tasks_path}", file=sys.stderr)
            return 1
        tasks_data = json.loads(tasks_path.read_text(encoding="utf-8"))
        if not isinstance(tasks_data, list):
            print("[ERROR] 批量任务文件必须为 JSON 数组", file=sys.stderr)
            return 1
        client = _bridge_client(config, timeout=600.0)
        res = client.dispatch_batch(
            tasks_data,
            max_concurrency=int(getattr(args, "concurrency", 2)),
            auto_open_tabs=bool(getattr(args, "auto_open_tabs", False)),
            close_extra_tabs=bool(getattr(args, "close_extra_tabs", False)),
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        print(
            f"=== 多标签并发批量任务完成 ===\n"
            f"总任务: {res.get('total', 0)} | 成功: {res.get('succeeded', 0)} | "
            f"失败: {res.get('failed', 0)} | 并发数: {res.get('concurrency', 0)}"
        )
        return 0 if res.get("ok") else 1

    if action == "pack-exe":
        from scripts.build_bridge_exe import pack_bridge_exe

        res = pack_bridge_exe(
            name=getattr(args, "name", "XYQ-Bridge-Server"),
            dist_dir=getattr(args, "dist_dir", None),
            dry_run=bool(getattr(args, "dry_run", False)),
            onefile=not bool(getattr(args, "onedir", False)),
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if res.get("ok"):
            if res.get("dry_run"):
                print(f"[DRY-RUN] PyInstaller={res.get('pyinstaller_available')} ({res.get('pyinstaller_version', '')})")
                print(f"预计产物: {res.get('expected_output')}")
            else:
                mb = (res.get("size_bytes") or 0) / (1024 * 1024)
                print(f"[OK] EXE 打包完成: {res.get('output_path')} ({mb:.2f} MB)")
            return 0
        print(f"[ERROR] {res.get('error')}: {res.get('message') or res.get('stderr_tail', '')}", file=sys.stderr)
        return 1

    if action == "stop":
        client = _bridge_client(config)
        res = client.stop()
        if res.get("ok"):
            print(
                f"[STOP] 全局紧急停止已触发：通知扩展 {res.get('pushed_to_extensions', 0)} 个，"
                f"取消挂起指令 {res.get('cancelled_pending', 0)} 个"
            )
        else:
            print(f"[ERROR] {res.get('error')}: {res.get('message', '')}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    print(f"[ERROR] 未知 bridge 子命令: {action}", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xyq-remake-studio",
        description="小云雀参考视频复刻工作流（纯首帧+人物卡+10项红线硬门禁+分段转场+首镜谨慎闸门）",
    )
    parser.add_argument("--config", default=str(ROOT_DIR / "config.yaml"), help="配置文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="环境与小云雀 CLI 登录/积分自检")
    p_doc.add_argument("--offline", action="store_true", help="仅检测本机二进制，不联网查状态")

    p_init = sub.add_parser("init", help="初始化新复刻项目目录")
    p_init.add_argument("project", help="项目名称")
    p_init.add_argument("--ref-video", help="参考视频路径")

    p_ana = sub.add_parser("analyze", help="参考视频切镜、开工简报与阶段一拉片骨架生成")
    p_ana.add_argument("project", help="项目名称")
    p_ana.add_argument("--ref-video", help="参考视频路径（可选）")
    p_ana.add_argument("--style", help="项目风格模式")
    p_ana.add_argument("--ratio", help="画面比例，如 9:16 或 16:9")
    p_ana.add_argument("--asr", action="store_true", help="同步调用本地 MomentShift FunASR 识别参考视频台词")
    p_ana.add_argument("--asr-model", help="指定 MomentShift ASR 模型（默认 paraformer-large）")

    p_brief = sub.add_parser("brief", help="生成/更新开工前 Markdown 任务简报（含人物卡图片预览）")
    p_brief.add_argument("project", help="项目名称")
    p_brief.add_argument("--model", help="选定视频模型（如 Seedance 2.0 Fast VIP）")
    p_brief.add_argument("--resolution", help="选定分辨率（如 720p/1080p）")
    p_brief.add_argument("--budget", help="积分预算说明")
    p_brief.add_argument("--est-duration", help="预计成片时长说明")
    p_brief.add_argument("--cover-title", help="暂定双封面主标题")
    p_brief.add_argument("--notes", help="补充要求或人物关系备注")

    p_asr = sub.add_parser("asr", help="调用本地 MomentShift (FunASR/OneAsr) 识别参考视频或生成片段台词")
    p_asr.add_argument("project", nargs="?", default="", help="项目名称（配合 --list-models 时可省略）")
    p_asr.add_argument("--shot", type=int, help="识别指定已生成片段 clips/shot_XX.mp4 并自动与表 4 台词核验")
    p_asr.add_argument("--file", help="指定任意本地音视频文件路径")
    p_asr.add_argument("--model", help="ASR 模型（paraformer-large / sensevoice-small / qwen3-asr-0.6b 等）")
    p_asr.add_argument("--formats", default="txt,srt,json", help="导出格式（默认 txt,srt,json）")
    p_asr.add_argument("--lang", help="语言（auto / zh / en / ja / ko / yue）")
    p_asr.add_argument("--hotwords", help="热词增强（逗号或空格分隔）")
    p_asr.add_argument("--vad-refine", action="store_true", help="开启 FSMN-VAD 静音精修")
    p_asr.add_argument("--structured", action="store_true", help="开启结构化分段")
    p_asr.add_argument("--punc", action="store_true", help="开启 CT-Punc 标点恢复")
    p_asr.add_argument("--emotion", action="store_true", help="开启 SenseVoice 情绪与事件标注")
    p_asr.add_argument("--list-models", action="store_true", help="列出 MomentShift 支持的 ASR 模型清单")

    p_val = sub.add_parser("validate", help="编译提示词并运行红线校验与转场计划生成（闸门1）")
    p_val.add_argument("project", help="项目名称")
    p_val.add_argument("--sanitize", action="store_true", help="显式开启小云雀文本预审脱敏（默认关闭）")
    p_val.add_argument("--check-files", action="store_true", help="同时校验首帧图与音频文件是否存在")
    p_val.add_argument("--no-phonetic-replace", action="store_true", help="关闭多音字/生僻字防口误自动替换（保留台词原字）")

    p_pc = sub.add_parser("phonetic-check", help="只读检测多音字/生僻字防口误替换（支持项目分镜或任意单句）")
    p_pc.add_argument("project", nargs="?", default="", help="项目名称（配合 --text 时可省略）")
    p_pc.add_argument("--text", default=None, help="直接检测任意单句文本")
    p_pc.add_argument("--json", action="store_true", help="以 JSON 输出完整检测结果")

    p_prep = sub.add_parser("prepare", aliases=["prep"], help="素材准备清点：导出人物卡/场景/首帧提示词与独立待补素材包")
    p_prep.add_argument("project", help="项目名称")
    p_prep.add_argument("--sanitize", action="store_true", help="显式开启文本预审脱敏（默认关闭）")
    p_prep.add_argument("--no-phonetic-replace", action="store_true", help="关闭多音字/生僻字防口误自动替换（保留台词原字）")

    p_col = sub.add_parser("collect-handoff", help="将 handoff/待补素材包/生成结果回填/ 中用户放回的素材自动归位")
    p_col.add_argument("project", help="项目名称")

    p_vp = sub.add_parser("voice-prompts", help="导出贴合人物卡的小云雀网页端声音生成提示词与试音文本")
    p_vp.add_argument("project", help="项目名称")

    p_bv = sub.add_parser("bind-voices", help="自动扫描 input/voices/ 绑定角色参考音频母带并校验时长")
    p_bv.add_argument("project", help="项目名称")

    p_rev = sub.add_parser("review-frames", help="生成闸门2静态首帧审核画廊 review.html（含转场计划）")
    p_rev.add_argument("project", help="项目名称")

    p_tail = sub.add_parser("extract-tail", help="抽取尾帧到 raw_tails 供宿主 Agent 洗图重绘")
    p_tail.add_argument("project", help="项目名称")
    p_tail.add_argument("--shot", type=int, required=True, help="分镜序号")

    p_rc = sub.add_parser("review-clip", help="首镜/逐镜审片：生成片段自检报告（可选 MomentShift ASR 台词复核）与审片页")
    p_rc.add_argument("project", help="项目名称")
    p_rc.add_argument("--shot", type=int, default=1, help="分镜序号（默认 1）")
    p_rc.add_argument("--asr", action="store_true", help="调用 MomentShift ASR 核对本镜台词一致性")
    p_rc.add_argument("--asr-model", help="指定 MomentShift ASR 模型（默认 paraformer-large）")

    p_ap = sub.add_parser("approve-clip", help="记录用户审片通过；首镜通过时选定 full_auto / per_shot 模式")
    p_ap.add_argument("project", help="项目名称")
    p_ap.add_argument("--shot", type=int, required=True, help="分镜序号")
    p_ap.add_argument("--mode", choices=["full_auto", "per_shot"], help="首镜通过后询问用户选择：全流程自动 / 逐镜审片")
    p_ap.add_argument("--note", default="", help="审片备注（可选）")
    p_ap.add_argument("--force", action="store_true", help="强制忽略自动自检 FAIL 项（慎用）")

    p_rj = sub.add_parser("reject-clip", help="记录审片不通过意见，重抽时自动追加到视频提示词")
    p_rj.add_argument("project", help="项目名称")
    p_rj.add_argument("--shot", type=int, required=True, help="分镜序号")
    p_rj.add_argument("--feedback", required=True, help="具体修改意见")

    p_gen = sub.add_parser("gen-videos", help="按65s限频队列调用小云雀官方 CLI 批量生视频（含首镜谨慎闸门）")
    p_gen.add_argument("project", help="项目名称")
    p_gen.add_argument("--shot", type=int, help="仅生成指定单镜")
    p_gen.add_argument("--retry-shot", type=int, help="强制重抽指定单镜（含已记录的修改意见）")
    p_gen.add_argument("--model", help="覆盖默认模型（如 Seedance_2.5）")
    p_gen.add_argument("--resolution", help="覆盖默认分辨率（如 720p/1080p）")
    p_gen.add_argument("--draft", action="store_true", help="先出 480p Draft 样片")
    p_gen.add_argument("--promote-draft", action="store_true", help="将已有 draft_task_id 转为 1080p 成片")
    p_gen.add_argument("--sanitize", action="store_true", help="显式开启文本预审脱敏（与 validate 保持一致）")
    p_gen.add_argument("--no-phonetic-replace", action="store_true", help="关闭多音字/生僻字防口误自动替换（保留台词原字）")
    p_gen.add_argument("--dry-run", action="store_true", help="仅打印 CLI 命令，不消耗积分")

    p_ws = sub.add_parser("watch-status", help="实时查看看门狗心跳状态与最近事件")
    p_ws.add_argument("project", help="项目名称")
    p_ws.add_argument("--json", action="store_true", help="以 JSON 输出状态与最近事件")
    p_ws.add_argument("--tail", type=int, default=20, help="显示最近 N 条事件（默认 20）")

    p_tc = sub.add_parser("timing-calibrate", help="基于 FunASR 逐字时间戳校准 1.1x 自适应分镜时长与节拍")
    p_tc.add_argument("project", help="项目名称")
    p_tc.add_argument("--apply", action="store_true", help="将推荐时长/发声跨度/建议时长写回分镜")
    p_tc.add_argument("--multiplier", type=float, default=None, help="时长倍率（默认取 config.yaml，1.1）")
    p_tc.add_argument("--overwrite-beats", action="store_true", help="用 ASR 时间轴生成的节拍覆盖已有 time_beats")
    p_tc.add_argument("--json", action="store_true", help="以 JSON 输出完整校准报告")

    p_asm = sub.add_parser("assemble", help="合成为完整成片素材 output/final.mp4（按分镜转场策略自动直切/叠化）")
    p_asm.add_argument("project", help="项目名称")
    p_asm.add_argument("--no-loudnorm", action="store_true", help="跳过 -16 LUFS 响度统一")
    p_asm.add_argument("--xfade", type=float, default=0.0, help="兼容旧行为：对 clean_keyframe/angle_shift 边界叠加柔和叠化（秒），默认 0；遮挡/甩镜/一镜到底仍强制直切")
    p_asm.add_argument("--xfade-transition", default="fade", help="--xfade 使用的 FFmpeg xfade 转场类型（默认 fade）")
    p_asm.add_argument("--no-xfade-after", default="", help="逗号分隔的镜号，指定这些镜头之后强制直切不做过渡（如 5）")

    p_cov = sub.add_parser("covers", help="Step 5：导出 3:4 与 4:3 无字电影海报底图提示词及 /artboard 排版简报")
    p_cov.add_argument("project", help="项目名称")
    p_cov.add_argument("--title", help="封面主标题（推荐 2-6 字）")
    p_cov.add_argument("--subtitle", help="可选副标题/集数角标")
    p_cov.add_argument("--hook", help="一句话本集故事冲突钩子")
    p_cov.add_argument("--mood", help="色彩与光影氛围描述")

    p_bridge = sub.add_parser("bridge", help="本地 Python Bridge + Chrome MV3 插件中继（网页版小云雀生图）")
    bridge_sub = p_bridge.add_subparsers(dest="bridge_action", required=True)

    pb_serve = bridge_sub.add_parser("serve", help="启动本地 Bridge 中继服务（仅 127.0.0.1）")
    pb_serve.add_argument("--port", type=int, default=None, help="监听端口（默认取 config.yaml，18765）")
    pb_serve.add_argument("--host", default=None, help="监听地址（仅允许本机回环，默认 127.0.0.1）")

    pb_token = bridge_sub.add_parser("token", help="显示或轮换配对令牌")
    pb_token.add_argument("--rotate", action="store_true", help="轮换生成新的 32 位配对令牌")

    pb_status = bridge_sub.add_parser("status", help="查看扩展连接、预算与最近任务状态")
    pb_status.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_inspect = bridge_sub.add_parser("inspect", help="探测当前小云雀网页 DOM 结构")
    pb_inspect.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_gen = bridge_sub.add_parser("generate-image", help="驱动网页版小云雀生成图片并保存到本地")
    pb_gen.add_argument("--prompt", required=True, help="生图提示词")
    pb_gen.add_argument("--model", default=None, help="指定生图模型（如 Seedream 4.0 美感版）")
    pb_gen.add_argument("--ratio", default=None, help="画面比例（如 16:9 / 9:16）")
    pb_gen.add_argument("--resolution", default=None, help="分辨率（如 2K / 4K）")
    pb_gen.add_argument("--tab-id", type=int, default=None, help="指定目标标签页 ID")
    pb_gen.add_argument("--ref-image", action="append", default=[], help="参考图路径（可多次指定，图生图）")
    pb_gen.add_argument("--out-dir", default=None, help="图片落盘目录")
    pb_gen.add_argument("--project", default=None, help="项目名称（落盘到 workspace/<项目>/output/bridge_generated）")
    pb_gen.add_argument("--qa", action="store_true", help="落盘后立即运行图片质量自动检测")

    pb_tabs = bridge_sub.add_parser("tabs", help="列出或操作小云雀浏览器标签页（打开/切换/刷新/关闭/导航）")
    pb_tabs.add_argument("--open", dest="open_url", default=None, help="新开标签页并访问指定 URL")
    pb_tabs.add_argument("--background", action="store_true", help="配合 --open 后台打开标签页")
    pb_tabs.add_argument("--switch", dest="switch_id", type=int, default=None, help="切换到指定标签页 ID")
    pb_tabs.add_argument("--close", dest="close_id", type=int, default=None, help="关闭指定标签页 ID")
    pb_tabs.add_argument("--reload", dest="reload_id", type=int, default=None, help="刷新指定标签页 ID")
    pb_tabs.add_argument("--navigate", dest="navigate_url", default=None, help="在标签页内跳转到指定 URL")
    pb_tabs.add_argument("--tab-id", type=int, default=None, help="配合 --navigate 指定目标标签页 ID")
    pb_tabs.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_credits = bridge_sub.add_parser("credits", help="读取小云雀当前账户实时积分余额")
    pb_credits.add_argument("--tab-id", type=int, default=None, help="指定标签页 ID")
    pb_credits.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_prog = bridge_sub.add_parser("progress", help="查看网页端当前任务生成进度或任务中心状态")
    pb_prog.add_argument("--tab-id", type=int, default=None, help="指定标签页 ID")
    pb_prog.add_argument("--task-center", action="store_true", help="查看任务中心面板列表")
    pb_prog.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_disc = bridge_sub.add_parser("discover", help="只读探测小云雀网页所有模型与实时积分（不点击生成）")
    pb_disc.add_argument("--tab-id", type=int, default=None, help="指定标签页 ID")
    pb_disc.add_argument("--probe-prices", action="store_true", help="逐一点击下拉模型读取精确积分（0 消耗）")
    pb_disc.add_argument("--sync", action="store_true", help="将探测结果同步写回 config/xyq_models_pricing.json")
    pb_disc.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_models = bridge_sub.add_parser("models", help="查看本地已同步的小云雀图片/视频/音频/Agent 模型与积分价格表")
    pb_models.add_argument("--kind", choices=["image", "video", "audio", "agent"], default=None, help="按类别筛选")
    pb_models.add_argument("--cheapest", action="store_true", help="仅显示最便宜的模型")
    pb_models.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_est = bridge_sub.add_parser("estimate", help="预估图片/视频/音频生成的积分花费并与余额对比")
    pb_est.add_argument("--kind", choices=["image", "video", "audio"], default="image", help="任务类型")
    pb_est.add_argument("--model", default=None, help="模型名称或别名（默认取最便宜模型）")
    pb_est.add_argument("--count", type=int, default=1, help="生成数量")
    pb_est.add_argument("--duration", type=float, default=10.0, help="视频时长（秒，仅 kind=video 有效）")
    pb_est.add_argument("--resolution", default=None, help="分辨率（如 2K/4K/720P/1080P）")
    pb_est.add_argument("--balance", type=int, default=None, help="手动指定当前积分余额")
    pb_est.add_argument("--live-balance", action="store_true", help="自动从浏览器插件读取实时积分余额")
    pb_est.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_qa = bridge_sub.add_parser("qa", help="对本地图片/音频/视频素材执行质量检测（分辨率/黑屏/静音/损坏）")
    pb_qa.add_argument("path", help="素材文件路径")
    pb_qa.add_argument("--expected-ratio", default=None, help="期望画面比例（如 16:9）")
    pb_qa.add_argument("--require-audio", action="store_true", help="视频必须包含音轨")
    pb_qa.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_auto = bridge_sub.add_parser("autopilot", help="扫描项目缺失的图片/音频素材，自动撰写提示词、估算积分并补全质检")
    pb_auto.add_argument("project", help="项目名称")
    pb_auto.add_argument("--kinds", default="image,audio", help="逗号分隔的补全类别（默认 image,audio）")
    pb_auto.add_argument("--model", default=None, help="生图模型（默认最便宜 1 积分模型）")
    pb_auto.add_argument("--execute", action="store_true", help="实际驱动浏览器执行补全（不加此参数则仅 dry-run 预演）")
    pb_auto.add_argument("--limit", type=int, default=None, help="最多处理前 N 项")
    pb_auto.add_argument("--max-retries", type=int, default=2, help="单项质检失败最大重试次数")
    pb_auto.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_batch = bridge_sub.add_parser("batch", help="按 JSON 任务清单多标签并发执行网页任务")
    pb_batch.add_argument("--tasks-file", required=True, help="JSON 任务数组文件路径")
    pb_batch.add_argument("--concurrency", type=int, default=2, help="最大并发标签数（默认 2）")
    pb_batch.add_argument("--auto-open-tabs", action="store_true", help="标签页不足时自动新开小云雀标签页")
    pb_batch.add_argument("--close-extra-tabs", action="store_true", help="任务结束后自动关闭额外新开的标签页")
    pb_batch.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_pack = bridge_sub.add_parser("pack-exe", help="用 PyInstaller 将 Bridge 后端打包为独立 XYQ-Bridge-Server.exe")
    pb_pack.add_argument("--name", default="XYQ-Bridge-Server", help="输出文件名")
    pb_pack.add_argument("--dist-dir", default=None, help="输出目录（默认 dist/）")
    pb_pack.add_argument("--dry-run", action="store_true", help="仅检查环境并打印打包命令")
    pb_pack.add_argument("--onedir", action="store_true", help="目录模式（默认单文件 onefile）")
    pb_pack.add_argument("--json", action="store_true", help="以 JSON 输出")

    pb_stop = bridge_sub.add_parser("stop", help="全局紧急停止（广播 STOP 并取消挂起指令）")
    pb_stop.add_argument("--json", action="store_true", help="以 JSON 输出")

    return parser


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        handlers = {
            "doctor": cmd_doctor,
            "init": cmd_init,
            "analyze": cmd_analyze,
            "brief": cmd_brief,
            "asr": cmd_asr,
            "validate": cmd_validate,
            "phonetic-check": cmd_phonetic_check,
            "prepare": cmd_prepare,
            "prep": cmd_prepare,
            "collect-handoff": cmd_collect_handoff,
            "voice-prompts": cmd_voice_prompts,
            "bind-voices": cmd_bind_voices,
            "review-frames": cmd_review_frames,
            "extract-tail": cmd_extract_tail,
            "review-clip": cmd_review_clip,
            "approve-clip": cmd_approve_clip,
            "reject-clip": cmd_reject_clip,
            "gen-videos": cmd_gen_videos,
            "watch-status": cmd_watch_status,
            "timing-calibrate": cmd_timing_calibrate,
            "assemble": cmd_assemble,
            "covers": cmd_covers,
            "bridge": cmd_bridge,
        }
        return handlers[args.command](args, config)
    except (FileNotFoundError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
