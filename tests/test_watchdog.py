"""100% mocked tests for core/job_watchdog.py, XYQClient watchdog hooks and run.py integration.

No real network call or cloud video generation is ever issued: every XYQClient
is replaced by an in-memory fake.
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import run as run_module
from core.job_watchdog import (
    JobWatchdog,
    WatchdogConfig,
    WatchdogVerdict,
    append_event,
    mark_stalled_abandoned,
    read_events,
    read_watchdog_status,
    reset_circuit_breaker,
    trip_circuit_breaker,
)
from core.schemas import load_config
from core.xyq_client import CLIResult, XYQClient


def _load_pipeline_helpers():
    path = ROOT / "tests" / "test_pipeline.py"
    spec = importlib.util.spec_from_file_location("_test_pipeline_helpers", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cli_result(
    status: str | None = None,
    *,
    ok: bool = True,
    data: dict | None = None,
    stdout: str | None = None,
    stderr: str = "",
    returncode: int | None = None,
) -> CLIResult:
    if data is None and status is not None:
        data = {"status": status}
    if stdout is None:
        stdout = json.dumps(data, ensure_ascii=False) if data is not None else ""
    if returncode is None:
        returncode = 0 if ok else 1
    return CLIResult(
        ok=ok,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        data=data,
    )


class FakeClient:
    """In-memory XYQClient replacement. Zero network, zero credits."""

    def __init__(
        self,
        *,
        query_responses: list[CLIResult] | None = None,
        thread_responses: list[CLIResult] | None = None,
        query_handler=None,
        thread_handler=None,
    ) -> None:
        self.query_responses = list(query_responses or [])
        self.thread_responses = list(thread_responses or [])
        self.query_handler = query_handler
        self.thread_handler = thread_handler
        self.query_calls: list[tuple[str, str, str]] = []
        self.thread_calls: list[tuple[str, str | None]] = []

    def query_result(
        self, *, thread_id: str, run_id: str, download_dir: str, timeout: int = 180
    ) -> CLIResult:
        self.query_calls.append((thread_id, run_id, str(download_dir)))
        if self.query_handler is not None:
            return self.query_handler(thread_id, run_id, download_dir)
        if not self.query_responses:
            return _cli_result("running")
        if len(self.query_responses) == 1:
            return self.query_responses[0]
        return self.query_responses.pop(0)

    def get_thread(self, thread_id: str, run_id: str | None = None) -> CLIResult:
        self.thread_calls.append((thread_id, run_id))
        if self.thread_handler is not None:
            return self.thread_handler(thread_id, run_id)
        if not self.thread_responses:
            return _cli_result(data={"run_id": run_id, "status": "running"})
        if len(self.thread_responses) == 1:
            return self.thread_responses[0]
        return self.thread_responses.pop(0)


def _fast_cfg(**overrides) -> WatchdogConfig:
    base = dict(
        poll_interval_seconds=0.01,
        soft_timeout_seconds=1.0,
        hard_timeout_seconds=1.0,
        thread_crosscheck_interval_seconds=0.05,
        max_consecutive_cli_errors=3,
        circuit_breaker_consecutive_shots=2,
    )
    base.update(overrides)
    return WatchdogConfig(**base)


class WatchdogConfigTests(unittest.TestCase):
    def test_config_yaml_loads_watchdog_defaults(self) -> None:
        cfg = load_config(ROOT / "config.yaml")
        vg = cfg["video_generation"]
        self.assertEqual(vg["poll_timeout_seconds"], 480)
        wd = vg["watchdog"]
        self.assertEqual(wd["poll_interval_seconds"], 15)
        self.assertEqual(wd["soft_timeout_seconds"], 360)
        self.assertEqual(wd["hard_timeout_seconds"], 480)
        self.assertEqual(wd["thread_crosscheck_interval_seconds"], 60)
        self.assertEqual(wd["max_consecutive_cli_errors"], 3)
        self.assertEqual(wd["circuit_breaker_consecutive_shots"], 2)
        for keyword in ("余额不足", "积分不足", "审核未通过", "违规", "敏感", "任务失败", "生成失败", "暂时无法生成"):
            self.assertIn(keyword, wd["fast_fail_keywords"])

        parsed = WatchdogConfig.from_config(cfg)
        self.assertEqual(parsed.poll_interval_seconds, 15)
        self.assertEqual(parsed.soft_timeout_seconds, 360)
        self.assertEqual(parsed.hard_timeout_seconds, 480)
        self.assertEqual(parsed.thread_crosscheck_interval_seconds, 60)
        self.assertEqual(parsed.max_consecutive_cli_errors, 3)
        self.assertEqual(parsed.circuit_breaker_consecutive_shots, 2)
        self.assertIn("余额不足", parsed.fast_fail_keywords)

    def test_from_config_defaults_when_section_missing(self) -> None:
        parsed = WatchdogConfig.from_config({"video_generation": {}})
        self.assertEqual(parsed.poll_interval_seconds, 15)
        self.assertEqual(parsed.soft_timeout_seconds, 360)
        self.assertEqual(parsed.hard_timeout_seconds, 480)
        self.assertEqual(parsed.thread_crosscheck_interval_seconds, 60)
        self.assertEqual(parsed.max_consecutive_cli_errors, 3)
        self.assertEqual(parsed.circuit_breaker_consecutive_shots, 2)
        self.assertIn("审核未通过", parsed.fast_fail_keywords)


class JobWatchdogUnitTests(unittest.TestCase):
    def test_normal_success_and_status_events_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "clips"
            client = FakeClient(
                query_responses=[
                    _cli_result("running"),
                    _cli_result("running"),
                    _cli_result(
                        "succeeded",
                        data={"status": "succeeded", "completed": True, "videos": [{"output_path": "x.mp4"}]},
                    ),
                ]
            )
            wd = JobWatchdog(_fast_cfg(hard_timeout_seconds=2.0))
            buf = io.StringIO()
            with redirect_stdout(buf):
                verdict = wd.watch_run(
                    client=client,
                    thread_id="thread-1",
                    run_id="run-1",
                    download_dir=Path(tmp) / "dl",
                    shot_key="shot_01",
                    state_dir=state_dir,
                )

            self.assertIsInstance(verdict, WatchdogVerdict)
            self.assertEqual(verdict.outcome, "succeeded")
            self.assertEqual(verdict.last_status, "succeeded")
            self.assertEqual(verdict.poll_count, 3)
            self.assertFalse(verdict.retriable)
            self.assertIsNone(verdict.abandoned_run_id)
            self.assertIsNotNone(verdict.cli_result)
            self.assertEqual(verdict.cli_result.data["status"], "succeeded")
            self.assertIn("[WATCHDOG]", buf.getvalue())
            self.assertEqual(len(client.query_calls), 3)

            status_path = state_dir / "watchdog_status.json"
            events_path = state_dir / "events.jsonl"
            self.assertTrue(status_path.is_file())
            self.assertTrue(events_path.is_file())
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["state"], "finished")
            self.assertEqual(status["outcome"], "succeeded")
            self.assertEqual(status["shot_key"], "shot_01")
            self.assertEqual(status["thread_id"], "thread-1")
            self.assertEqual(status["run_id"], "run-1")
            self.assertEqual(status["poll_count"], 3)
            names = [e["event"] for e in read_events(state_dir)]
            self.assertIn("watch_started", names)
            self.assertIn("heartbeat", names)
            self.assertIn("terminal_detected", names)
            self.assertIn("watch_finished", names)

    def test_silent_failure_caught_early_by_get_thread(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "clips"
            # query-result keeps saying running (fake-alive), but get-thread reveals failure early.
            client = FakeClient(
                query_handler=lambda *_: _cli_result("running"),
                thread_handler=lambda thread_id, run_id: _cli_result(
                    data={
                        "run_id": run_id,
                        "status": "failed",
                        "reason": "内部错误",
                    }
                ),
            )
            wd = JobWatchdog(
                _fast_cfg(
                    poll_interval_seconds=0.01,
                    thread_crosscheck_interval_seconds=0.03,
                    soft_timeout_seconds=1.0,
                    hard_timeout_seconds=3.0,
                )
            )
            verdict = wd.watch_run(
                client=client,
                thread_id="thread-2",
                run_id="run-2",
                download_dir=Path(tmp) / "dl",
                shot_key="shot_02",
                state_dir=state_dir,
            )

            self.assertEqual(verdict.outcome, "silent_failed")
            self.assertIn("get_thread:status=failed", verdict.reason)
            self.assertTrue(verdict.retriable)
            self.assertEqual(verdict.abandoned_run_id, "run-2")
            # Captured long before the 3s hard timeout
            self.assertLess(verdict.elapsed_seconds, 1.5)
            self.assertTrue(client.thread_calls)
            self.assertEqual(client.thread_calls[0], ("thread-2", "run-2"))
            events = read_events(state_dir)
            self.assertTrue(any(e["event"] == "silent_failed_detected" for e in events))

    def test_silent_failure_moderation_blocked_not_retriable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "clips"
            client = FakeClient(
                query_handler=lambda *_: _cli_result("running"),
                thread_handler=lambda thread_id, run_id: _cli_result(
                    data={"run_id": run_id, "status": "moderation_blocked", "reason": "审核未通过"}
                ),
            )
            wd = JobWatchdog(
                _fast_cfg(
                    thread_crosscheck_interval_seconds=0.02,
                    soft_timeout_seconds=0.5,
                    hard_timeout_seconds=2.0,
                )
            )
            verdict = wd.watch_run(
                client=client,
                thread_id="thread-m",
                run_id="run-m",
                download_dir=Path(tmp) / "dl",
                shot_key="shot_03",
                state_dir=state_dir,
            )
            self.assertEqual(verdict.outcome, "silent_failed")
            self.assertFalse(verdict.retriable)
            self.assertIn("moderation_blocked", verdict.reason)

    def test_hard_timeout_stalled_with_soft_crosscheck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "clips"
            # Interval crosscheck disabled (huge), so only soft_timeout forces get-thread.
            client = FakeClient(
                query_handler=lambda *_: _cli_result("running"),
                thread_handler=lambda thread_id, run_id: _cli_result(
                    data={"run_id": run_id, "status": "running"}
                ),
            )
            wd = JobWatchdog(
                _fast_cfg(
                    poll_interval_seconds=0.01,
                    thread_crosscheck_interval_seconds=1000.0,
                    soft_timeout_seconds=0.03,
                    hard_timeout_seconds=0.12,
                )
            )
            verdict = wd.watch_run(
                client=client,
                thread_id="thread-3",
                run_id="run-3",
                download_dir=Path(tmp) / "dl",
                shot_key="shot_04",
                state_dir=state_dir,
            )

            self.assertEqual(verdict.outcome, "stalled")
            self.assertTrue(verdict.retriable)
            self.assertEqual(verdict.abandoned_run_id, "run-3")
            self.assertEqual(verdict.last_status, "running")
            self.assertGreaterEqual(verdict.poll_count, 2)
            # soft timeout triggered at least one crosscheck even with interval disabled
            self.assertTrue(client.thread_calls)
            events = read_events(state_dir)
            crosschecks = [e for e in events if e["event"] == "crosscheck"]
            self.assertTrue(crosschecks)
            self.assertTrue(any("soft_timeout" in c.get("trigger", "") for c in crosschecks))
            self.assertTrue(any(e["event"] == "hard_timeout_stalled" for e in events))

            status = read_watchdog_status(state_dir)
            self.assertEqual(status["state"], "finished")
            self.assertEqual(status["outcome"], "stalled")
            self.assertEqual(status["abandoned_run_id"], "run-3")
            self.assertTrue(status["retriable"])

    def test_consecutive_cli_errors_trigger_cli_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "clips"
            bad = _cli_result(ok=False, data=None, stdout="not json", stderr="boom", returncode=1)
            client = FakeClient(query_responses=[bad])
            wd = JobWatchdog(
                _fast_cfg(
                    poll_interval_seconds=0.01,
                    max_consecutive_cli_errors=3,
                    soft_timeout_seconds=5.0,
                    hard_timeout_seconds=5.0,
                )
            )
            verdict = wd.watch_run(
                client=client,
                thread_id="thread-4",
                run_id="run-4",
                download_dir=Path(tmp) / "dl",
                shot_key="shot_05",
                state_dir=state_dir,
            )
            self.assertEqual(verdict.outcome, "cli_error")
            self.assertEqual(verdict.poll_count, 3)
            self.assertTrue(verdict.retriable)
            self.assertEqual(verdict.abandoned_run_id, "run-4")
            events = read_events(state_dir)
            cli_events = [e for e in events if e["event"] == "cli_error"]
            self.assertEqual(len(cli_events), 3)

    def test_fast_fail_keyword_non_retriable_stops_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "clips"
            client = FakeClient(
                query_responses=[
                    _cli_result(
                        "running",
                        data={"status": "running", "fail_reason": "余额不足，请充值"},
                    )
                ]
            )
            wd = JobWatchdog(_fast_cfg(hard_timeout_seconds=5.0, soft_timeout_seconds=5.0))
            verdict = wd.watch_run(
                client=client,
                thread_id="thread-5",
                run_id="run-5",
                download_dir=Path(tmp) / "dl",
                shot_key="shot_06",
                state_dir=state_dir,
            )
            self.assertEqual(verdict.outcome, "failed")
            self.assertFalse(verdict.retriable)
            self.assertIn("余额不足", verdict.reason)
            self.assertEqual(verdict.poll_count, 1)

    def test_fast_fail_keyword_in_raw_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "clips"
            client = FakeClient(
                query_responses=[
                    _cli_result(
                        ok=False,
                        data={"unexpected": True},
                        stdout="...审核未通过...",
                        stderr="",
                    )
                ]
            )
            wd = JobWatchdog(_fast_cfg(hard_timeout_seconds=5.0, soft_timeout_seconds=5.0))
            verdict = wd.watch_run(
                client=client,
                thread_id="thread-6",
                run_id="run-6",
                download_dir=Path(tmp) / "dl",
                shot_key="shot_07",
                state_dir=state_dir,
            )
            self.assertEqual(verdict.outcome, "failed")
            self.assertFalse(verdict.retriable)
            self.assertIn("审核未通过", verdict.reason)
            self.assertEqual(verdict.poll_count, 1)

    def test_external_cancel_via_event_and_flag_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "clips"
            ev = threading.Event()
            ev.set()
            client = FakeClient(query_handler=lambda *_: _cli_result("running"))
            wd = JobWatchdog(_fast_cfg(hard_timeout_seconds=5.0, soft_timeout_seconds=5.0))
            verdict = wd.watch_run(
                client=client,
                thread_id="t",
                run_id="r",
                download_dir=Path(tmp) / "dl",
                shot_key="shot_08",
                state_dir=state_dir,
                cancel_event=ev,
            )
            self.assertEqual(verdict.outcome, "canceled")
            self.assertFalse(verdict.retriable)
            self.assertEqual(len(client.query_calls), 0)

            # cancel.flag file variant
            state_dir2 = Path(tmp) / "clips2"
            state_dir2.mkdir(parents=True, exist_ok=True)
            (state_dir2 / "cancel.flag").write_text("1", encoding="utf-8")
            verdict2 = wd.watch_run(
                client=client,
                thread_id="t2",
                run_id="r2",
                download_dir=Path(tmp) / "dl2",
                shot_key="shot_09",
                state_dir=state_dir2,
            )
            self.assertEqual(verdict2.outcome, "canceled")
            self.assertTrue(any(e["event"] == "canceled" for e in read_events(state_dir2)))

    def test_circuit_breaker_helpers_write_status_and_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "clips"
            reset_circuit_breaker(state_dir)
            self.assertFalse(read_watchdog_status(state_dir)["circuit_breaker_tripped"])

            trip_circuit_breaker(
                state_dir,
                consecutive_failures=2,
                shot_keys=["shot_01", "shot_02"],
                reason="连续 2 镜失败/卡死",
            )
            status = read_watchdog_status(state_dir)
            self.assertTrue(status["circuit_breaker_tripped"])
            self.assertEqual(status["circuit_breaker_consecutive_failures"], 2)
            self.assertEqual(status["circuit_breaker_shots"], ["shot_01", "shot_02"])
            self.assertEqual(status["state"], "circuit_breaker_tripped")

            mark_stalled_abandoned(
                state_dir,
                shot_key="shot_01",
                thread_id="t1",
                run_id="r1",
                outcome="stalled",
                reason="hard_timeout",
                elapsed_seconds=480.2,
            )
            events = read_events(state_dir)
            names = [e["event"] for e in events]
            self.assertIn("circuit_breaker_tripped", names)
            self.assertIn("stalled_abandoned", names)
            # events.jsonl is valid JSONL
            for e in events:
                self.assertIn("ts", e)
                self.assertIn("event", e)


class XYQClientWatchdogHookTests(unittest.TestCase):
    def test_get_thread_supports_run_id_and_backward_compatible(self) -> None:
        cfg = load_config(ROOT / "config.yaml")
        client = XYQClient(cfg, dry_run=True)
        res = client.get_thread("thread-9", run_id="run-9")
        cmd = res.data["command"] if isinstance(res.data, dict) else res.command
        self.assertIn("get-thread", cmd)
        self.assertIn("--thread-id", cmd)
        self.assertEqual(cmd[cmd.index("--thread-id") + 1], "thread-9")
        self.assertIn("--run-id", cmd)
        self.assertEqual(cmd[cmd.index("--run-id") + 1], "run-9")

        res_old = client.get_thread("thread-9")
        cmd_old = res_old.data["command"] if isinstance(res_old.data, dict) else res_old.command
        self.assertNotIn("--run-id", cmd_old)

    def test_poll_with_watchdog_returns_verdict(self) -> None:
        cfg = copy.deepcopy(load_config(ROOT / "config.yaml"))
        cfg["video_generation"]["watchdog"] = {
            "poll_interval_seconds": 0.01,
            "soft_timeout_seconds": 1.0,
            "hard_timeout_seconds": 1.0,
            "thread_crosscheck_interval_seconds": 0.2,
            "max_consecutive_cli_errors": 3,
            "circuit_breaker_consecutive_shots": 2,
        }

        class StubClient(XYQClient):
            def __init__(self, config):
                super().__init__(config, dry_run=False)
                self.n = 0

            def query_result(self, *, thread_id, run_id, download_dir, timeout=180):
                self.n += 1
                if self.n < 2:
                    return _cli_result("running")
                return _cli_result("succeeded", data={"status": "succeeded", "videos": [{"output_path": "a.mp4"}]})

            def get_thread(self, thread_id, run_id=None):
                return _cli_result(data={"run_id": run_id, "status": "running"})

        with tempfile.TemporaryDirectory() as tmp:
            client = StubClient(cfg)
            verdict = client.poll_with_watchdog(
                thread_id="t",
                run_id="r",
                download_dir=Path(tmp) / "dl",
                shot_key="shot_01",
                state_dir=Path(tmp),
            )
            self.assertIsInstance(verdict, WatchdogVerdict)
            self.assertEqual(verdict.outcome, "succeeded")
            self.assertEqual(verdict.poll_count, 2)


class RunIntegrationTests(unittest.TestCase):
    """Integration tests driving run.cmd_gen_videos with a fully mocked XYQClient."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.helpers = _load_pipeline_helpers()

    def _prepare_project(self, tmp_root: Path, proj_name: str, config: dict) -> Path:
        proj = self.helpers._make_valid_project(orig_duration=12.0)
        proj.project_name = proj_name
        pdir = tmp_root / "workspace" / proj_name
        sb_path = pdir / "analysis" / "storyboard.json"
        sb_path.parent.mkdir(parents=True, exist_ok=True)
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
        return pdir

    def _config(self, **wd_overrides) -> dict:
        cfg = copy.deepcopy(load_config(ROOT / "config.yaml"))
        cfg["workflow"]["first_clip_gate"] = False
        cfg["workflow"]["default_mode"] = "full_auto"
        cfg["output"]["generate_contact_sheet"] = False
        cfg["video_generation"]["submit_interval_seconds"] = 0
        wd = {
            "poll_interval_seconds": 0.01,
            "soft_timeout_seconds": 0.03,
            "hard_timeout_seconds": 0.08,
            "thread_crosscheck_interval_seconds": 0.02,
            "max_consecutive_cli_errors": 3,
            "circuit_breaker_consecutive_shots": 2,
            "fast_fail_keywords": [
                "余额不足",
                "积分不足",
                "审核未通过",
                "违规",
                "敏感",
                "任务失败",
                "生成失败",
                "暂时无法生成",
            ],
        }
        wd.update(wd_overrides)
        cfg["video_generation"]["watchdog"] = wd
        return cfg

    def _args(self, proj_name: str, **overrides) -> argparse.Namespace:
        ns = argparse.Namespace(
            config=str(ROOT / "config.yaml"),
            command="gen-videos",
            project=proj_name,
            shot=None,
            retry_shot=None,
            model=None,
            resolution=None,
            draft=False,
            promote_draft=False,
            sanitize=False,
            dry_run=False,
        )
        for k, v in overrides.items():
            setattr(ns, k, v)
        return ns

    def test_stalled_triggers_retry_and_succeeds(self) -> None:
        cfg = self._config()
        cfg["video_generation"]["max_retries_per_shot"] = 1
        proj_name = f"_ut_wd_retry_{uuid.uuid4().hex[:8]}"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            pdir = self._prepare_project(tmp_root, proj_name, cfg)

            class RetryClient:
                def __init__(self, config, dry_run=False, rate_state_file=None):
                    self.submit_interval = int(
                        config.get("video_generation", {}).get("submit_interval_seconds", 0)
                    )
                    self.submit_calls: list[dict] = []

                def submit_video(self, **kwargs):
                    idx = len(self.submit_calls) + 1
                    self.submit_calls.append(kwargs)
                    data = {
                        "thread_id": f"thread-{idx}",
                        "run_id": f"run-{idx}",
                        "web_thread_link": "",
                    }
                    return _cli_result(data=data)

                def query_result(self, *, thread_id, run_id, download_dir, timeout=180):
                    # thread-1 never reaches terminal -> watchdog stalled -> retry.
                    if thread_id == "thread-1":
                        return _cli_result("running")
                    out = Path(download_dir) / f"{run_id}.mp4"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(b"fake-video-bytes")
                    return _cli_result(
                        "succeeded",
                        data={
                            "status": "succeeded",
                            "completed": True,
                            "videos": [{"output_path": str(out)}],
                        },
                    )

                def get_thread(self, thread_id, run_id=None):
                    return _cli_result(data={"run_id": run_id, "status": "running"})

            fake = RetryClient(cfg)
            with mock.patch.object(run_module, "ROOT_DIR", tmp_root), mock.patch.object(
                run_module, "XYQClient", return_value=fake
            ):
                rc = run_module.cmd_gen_videos(self._args(proj_name), cfg)

            self.assertEqual(rc, 0, f"rc={rc}")
            self.assertEqual(len(fake.submit_calls), 3)  # shot1: 2 attempts (stall+retry), shot2: 1
            jobs = json.loads((pdir / "clips" / "jobs_state.json").read_text(encoding="utf-8"))
            shot1 = jobs["shot_01"]
            self.assertEqual(shot1["status"], "succeeded")
            self.assertEqual(shot1["attempts"], 2)
            self.assertEqual(len(shot1["abandoned_runs"]), 1)
            ab = shot1["abandoned_runs"][0]
            self.assertEqual(ab["run_id"], "run-1")
            self.assertEqual(ab["outcome"], "stalled")
            self.assertEqual(jobs["shot_02"]["status"], "succeeded")

            events = read_events(pdir / "clips")
            names = [e["event"] for e in events]
            self.assertIn("stalled_abandoned", names)
            self.assertTrue(any(e["event"] == "watch_finished" and e.get("outcome") == "stalled" for e in events))
            status = read_watchdog_status(pdir / "clips")
            self.assertFalse(status["circuit_breaker_tripped"])

    def test_two_consecutive_failed_shots_trip_circuit_breaker(self) -> None:
        cfg = self._config()
        cfg["video_generation"]["max_retries_per_shot"] = 0
        proj_name = f"_ut_wd_breaker_{uuid.uuid4().hex[:8]}"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            pdir = self._prepare_project(tmp_root, proj_name, cfg)

            class AlwaysStalledClient:
                def __init__(self, config, dry_run=False, rate_state_file=None):
                    self.submit_interval = 0
                    self.submit_calls: list[dict] = []

                def submit_video(self, **kwargs):
                    idx = len(self.submit_calls) + 1
                    self.submit_calls.append(kwargs)
                    return _cli_result(data={"thread_id": f"thread-{idx}", "run_id": f"run-{idx}"})

                def query_result(self, *, thread_id, run_id, download_dir, timeout=180):
                    return _cli_result("running")

                def get_thread(self, thread_id, run_id=None):
                    return _cli_result(data={"run_id": run_id, "status": "running"})

            fake = AlwaysStalledClient(cfg)
            with mock.patch.object(run_module, "ROOT_DIR", tmp_root), mock.patch.object(
                run_module, "XYQClient", return_value=fake
            ):
                rc = run_module.cmd_gen_videos(self._args(proj_name), cfg)

            self.assertEqual(rc, 4, f"expected circuit breaker exit code 4, got {rc}")
            self.assertEqual(len(fake.submit_calls), 2)  # stopped right after 2 failed shots
            jobs = json.loads((pdir / "clips" / "jobs_state.json").read_text(encoding="utf-8"))
            for key, rid in (("shot_01", "run-1"), ("shot_02", "run-2")):
                entry = jobs[key]
                self.assertEqual(entry["status"], "stalled_abandoned")
                self.assertTrue(entry["stalled_abandoned"])
                self.assertEqual(entry["abandoned_runs"][0]["run_id"], rid)
                self.assertEqual(entry["abandoned_runs"][0]["outcome"], "stalled")

            events = read_events(pdir / "clips")
            breaker_events = [e for e in events if e["event"] == "circuit_breaker_tripped"]
            self.assertEqual(len(breaker_events), 1)
            self.assertEqual(breaker_events[0]["consecutive_failures"], 2)
            self.assertEqual(breaker_events[0]["shot_keys"], ["shot_01", "shot_02"])
            self.assertEqual(len([e for e in events if e["event"] == "stalled_abandoned"]), 2)

            status = read_watchdog_status(pdir / "clips")
            self.assertTrue(status["circuit_breaker_tripped"])
            self.assertEqual(status["circuit_breaker_consecutive_failures"], 2)
            self.assertEqual(status["state"], "circuit_breaker_tripped")
            self.assertEqual(status["circuit_breaker_shots"], ["shot_01", "shot_02"])

    def test_non_retriable_error_aborts_without_retry(self) -> None:
        cfg = self._config()
        cfg["video_generation"]["max_retries_per_shot"] = 3
        proj_name = f"_ut_wd_abort_{uuid.uuid4().hex[:8]}"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            pdir = self._prepare_project(tmp_root, proj_name, cfg)

            class InsufficientCreditsClient:
                def __init__(self, config, dry_run=False, rate_state_file=None):
                    self.submit_interval = 0
                    self.submit_calls: list[dict] = []

                def submit_video(self, **kwargs):
                    idx = len(self.submit_calls) + 1
                    self.submit_calls.append(kwargs)
                    return _cli_result(data={"thread_id": f"thread-{idx}", "run_id": f"run-{idx}"})

                def query_result(self, *, thread_id, run_id, download_dir, timeout=180):
                    return _cli_result(
                        "failed",
                        data={"status": "failed", "fail_reason": "积分不足，无法继续生成"},
                    )

                def get_thread(self, thread_id, run_id=None):
                    return _cli_result(data={"run_id": run_id, "status": "failed"})

            fake = InsufficientCreditsClient(cfg)
            with mock.patch.object(run_module, "ROOT_DIR", tmp_root), mock.patch.object(
                run_module, "XYQClient", return_value=fake
            ):
                rc = run_module.cmd_gen_videos(self._args(proj_name), cfg)

            self.assertEqual(rc, 5, f"expected non-retriable abort exit code 5, got {rc}")
            self.assertEqual(len(fake.submit_calls), 1)
            jobs = json.loads((pdir / "clips" / "jobs_state.json").read_text(encoding="utf-8"))
            self.assertEqual(jobs["shot_01"]["status"], "failed")
            self.assertIn("积分不足", jobs["shot_01"]["error"])
            self.assertNotIn("shot_02", jobs)  # aborted before submitting shot 2

    def test_cli_error_verdict_retries_until_exhausted(self) -> None:
        cfg = self._config()
        cfg["video_generation"]["max_retries_per_shot"] = 1
        cfg["video_generation"]["watchdog"]["max_consecutive_cli_errors"] = 3
        proj_name = f"_ut_wd_cli_{uuid.uuid4().hex[:8]}"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            pdir = self._prepare_project(tmp_root, proj_name, cfg)

            class CliBrokenClient:
                def __init__(self, config, dry_run=False, rate_state_file=None):
                    self.submit_interval = 0
                    self.submit_calls: list[dict] = []

                def submit_video(self, **kwargs):
                    idx = len(self.submit_calls) + 1
                    self.submit_calls.append(kwargs)
                    return _cli_result(data={"thread_id": f"thread-{idx}", "run_id": f"run-{idx}"})

                def query_result(self, *, thread_id, run_id, download_dir, timeout=180):
                    return _cli_result(
                        ok=False, data=None, stdout="garbage", stderr="cli exploded", returncode=2
                    )

                def get_thread(self, thread_id, run_id=None):
                    return _cli_result(data={"run_id": run_id, "status": "running"})

            fake = CliBrokenClient(cfg)
            with mock.patch.object(run_module, "ROOT_DIR", tmp_root), mock.patch.object(
                run_module, "XYQClient", return_value=fake
            ):
                rc = run_module.cmd_gen_videos(self._args(proj_name), cfg)

            # shot1: 2 attempts (retry after cli_error), shot2: 2 attempts -> circuit breaker trips
            self.assertEqual(rc, 4)
            self.assertEqual(len(fake.submit_calls), 4)
            jobs = json.loads((pdir / "clips" / "jobs_state.json").read_text(encoding="utf-8"))
            for key in ("shot_01", "shot_02"):
                entry = jobs[key]
                self.assertEqual(entry["status"], "stalled_abandoned")
                self.assertEqual(len(entry["abandoned_runs"]), 2)
                self.assertEqual(entry["abandoned_runs"][0]["outcome"], "cli_error")
            status = read_watchdog_status(pdir / "clips")
            self.assertTrue(status["circuit_breaker_tripped"])


class WatchStatusCliTests(unittest.TestCase):
    def test_watch_status_cli_text_json_and_tail(self) -> None:
        proj_name = f"_ut_wd_status_{uuid.uuid4().hex[:8]}"
        pdir = ROOT / "workspace" / proj_name
        clips = pdir / "clips"
        try:
            clips.mkdir(parents=True, exist_ok=True)
            status = {
                "shot_key": "shot_03",
                "thread_id": "thread-x",
                "run_id": "run-x",
                "state": "finished",
                "outcome": "stalled",
                "reason": "hard_timeout>480s 仍无终态",
                "last_status": "running",
                "elapsed_seconds": 480.5,
                "poll_count": 32,
                "consecutive_cli_errors": 0,
                "soft_timeout_seconds": 360,
                "hard_timeout_seconds": 480,
                "abandoned_run_id": "run-x",
                "retriable": True,
                "circuit_breaker_tripped": False,
            }
            (clips / "watchdog_status.json").write_text(
                json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            append_event(clips, "watch_started", shot_key="shot_03", thread_id="thread-x", run_id="run-x")
            append_event(clips, "heartbeat", shot_key="shot_03", poll_count=1)
            append_event(clips, "hard_timeout_stalled", shot_key="shot_03", elapsed_seconds=480.5)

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

            res = run_cli("watch-status", proj_name)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("看门狗实时状态", res.stdout)
            self.assertIn("shot_03", res.stdout)
            self.assertIn("stalled", res.stdout)
            self.assertIn("hard_timeout_stalled", res.stdout)
            self.assertIn("run-x", res.stdout)

            res_json = run_cli("watch-status", proj_name, "--json", "--tail", "2")
            self.assertEqual(res_json.returncode, 0, res_json.stdout + res_json.stderr)
            payload = json.loads(res_json.stdout)
            self.assertEqual(payload["status"]["outcome"], "stalled")
            self.assertEqual(len(payload["events"]), 2)
            self.assertEqual(payload["events"][-1]["event"], "hard_timeout_stalled")

            res_missing = run_cli("watch-status", f"{proj_name}_missing_{uuid.uuid4().hex[:6]}")
            self.assertNotEqual(res_missing.returncode, 0)
        finally:
            shutil.rmtree(pdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
