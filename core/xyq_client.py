"""Xiaoyunque official CLI (pippit-tool-cli) wrapper with 65s rate-limit queue & idempotency."""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .env_utils import find_pippit_cli


@dataclass
class CLIResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    data: dict[str, Any] | list[Any] | None = None
    command: list[str] | None = None


class XYQClient:
    """Deterministic wrapper around official Pippit/Xiaoyunque pippit-tool-cli."""

    def __init__(
        self,
        config: dict[str, Any],
        dry_run: bool = False,
        rate_state_file: str | Path | None = None,
    ) -> None:
        vcfg = config.get("video_generation", {})
        self.cli_name = vcfg.get("cli_command", "pippit-tool-cli")
        self.cli_path = find_pippit_cli(self.cli_name)
        self.submit_interval = int(vcfg.get("submit_interval_seconds", 65))
        self.max_retries = int(vcfg.get("max_retries_per_shot", 2))
        self.poll_interval = int(vcfg.get("poll_interval_seconds", 15))
        self.poll_timeout = int(vcfg.get("poll_timeout_seconds", 480))
        self.config = config
        self.dry_run = dry_run
        self._last_submit_ts: float = 0.0
        self.rate_state_file = Path(rate_state_file) if rate_state_file else None

    def _read_rate_ts(self) -> float:
        if not self.rate_state_file:
            return 0.0
        try:
            return float(self.rate_state_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0.0

    def _write_rate_ts(self, ts: float) -> None:
        if not self.rate_state_file:
            return
        try:
            self.rate_state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.rate_state_file.with_suffix(self.rate_state_file.suffix + ".tmp")
            tmp.write_text(f"{ts:.3f}", encoding="utf-8")
            os.replace(tmp, self.rate_state_file)
        except OSError:
            pass

    def _mark_submitted(self) -> None:
        self._last_submit_ts = time.time()
        self._write_rate_ts(self._last_submit_ts)

    def ensure_available(self) -> str:
        if self.dry_run:
            return self.cli_path or self.cli_name
        if not self.cli_path:
            raise RuntimeError(
                "未找到 pippit-tool-cli。请先运行: npx @pippit-dev/cli@latest install && pippit-tool-cli login"
            )
        return self.cli_path

    def _run(self, args: list[str], timeout: int = 180) -> CLIResult:
        exe = self.ensure_available()
        cmd = [exe, *args]
        if self.dry_run:
            return CLIResult(
                ok=True,
                returncode=0,
                stdout=json.dumps({"dry_run": True, "command": cmd}, ensure_ascii=False),
                stderr="",
                data={"dry_run": True, "command": cmd},
                command=cmd,
            )
        run_cmd = cmd
        if exe and Path(exe).suffix.lower() in (".cmd", ".bat"):
            comspec = os.environ.get("COMSPEC") or "cmd.exe"
            run_cmd = [comspec, "/d", "/c", exe, *args]
        try:
            proc = subprocess.run(
                run_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else ""
            return CLIResult(
                ok=False,
                returncode=-1,
                stdout=out,
                stderr=f"CLI 调用超时（>{timeout}s）: {cmd[:3]}",
                data=None,
                command=cmd,
            )
        except OSError as exc:
            return CLIResult(
                ok=False,
                returncode=-1,
                stdout="",
                stderr=f"CLI 启动失败: {exc}",
                data=None,
                command=cmd,
            )
        parsed = self._try_parse_json(proc.stdout)
        return CLIResult(
            ok=proc.returncode == 0,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            data=parsed,
            command=cmd,
        )

    @staticmethod
    def _try_parse_json(text: str) -> dict[str, Any] | list[Any] | None:
        text = text.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # Try last JSON line if CLI prints logs before JSON
            for line in reversed(text.splitlines()):
                line = line.strip()
                if line.startswith("{") or line.startswith("["):
                    try:
                        return json.loads(line)
                    except json.JSONDecodeError:
                        continue
            return None

    def _respect_rate_limit(self) -> None:
        if self.dry_run:
            return
        last = max(self._last_submit_ts, self._read_rate_ts())
        if last <= 0:
            return
        elapsed = time.time() - last
        wait = self.submit_interval - elapsed
        if wait > 0:
            print(f"[XYQ RateLimit] 等待 {wait:.1f}s 以避免 ret=16010 限频...")
            time.sleep(wait)

    def status(self) -> CLIResult:
        return self._run(["status"])

    def get_credit_balance(self) -> CLIResult:
        return self._run(["get-credit-balance"])

    def list_models(self, media_type: str = "video") -> CLIResult:
        args = ["model", "list"]
        if media_type == "image":
            args.extend(["--type", "image"])
        return self._run(args)

    def describe_model(self, model_key: str) -> CLIResult:
        return self._run(["model", "describe", model_key])

    def get_thread(self, thread_id: str, run_id: str | None = None) -> CLIResult:
        args = ["get-thread", "--thread-id", thread_id]
        if run_id:
            args.extend(["--run-id", str(run_id)])
        return self._run(args)

    def list_thread_files(self, thread_id: str) -> CLIResult:
        return self._run(["list-thread-file", "--thread-id", thread_id])

    def _safe_prompt(self, prompt: str) -> str:
        """Flatten newlines only if ever forced to invoke a Windows .cmd/.bat shim."""
        if self.cli_path and Path(self.cli_path).suffix.lower() in (".cmd", ".bat"):
            return " ".join(line.strip() for line in prompt.splitlines() if line.strip())
        return prompt

    def generate_image(
        self,
        *,
        prompt: str,
        model: str,
        ratio_enum: int,
        ref_images: list[str] | None = None,
        count: int = 1,
    ) -> CLIResult:
        """Fallback image generation via Xiaoyunque CLI (ONLY after user confirms fallback)."""
        self._respect_rate_limit()
        args = [
            "generate-image",
            "--model",
            model,
            "--ratio",
            str(ratio_enum),
            "--generate-image-count",
            str(count),
        ]
        for img in ref_images or []:
            args.extend(["--image", str(img)])
        args.extend(["--prompt", self._safe_prompt(prompt)])
        res = self._run(args, timeout=180)
        self._mark_submitted()
        return res

    def submit_video(
        self,
        *,
        prompt: str,
        first_frame_image: str,
        character_images: list[str],
        audio_files: list[str],
        duration: int,
        ratio: str,
        model: str,
        resolution: str = "720p",
        use_draft: bool = False,
        draft_task_id: Optional[str] = None,
    ) -> CLIResult:
        """Submit I2V + character reference + audio reference job (strictly NO ref video)."""
        self._respect_rate_limit()
        args = [
            "generate-video",
            "--model",
            model,
            "--ratio",
            ratio,
            "--resolution",
            resolution,
            "--duration",
            str(duration),
        ]
        if draft_task_id:
            args.extend(["--draft-task-id", draft_task_id])
        else:
            if use_draft:
                args.append("--draft")
            # Always put static first-frame image first, then character cards (deduped), BEFORE --prompt
            seen: set[str] = set()
            ordered_imgs = [first_frame_image, *character_images]
            for img in ordered_imgs:
                if img and img not in seen:
                    seen.add(img)
                    args.extend(["--image", str(img)])
            # Reference mode only (never combine --audio with --generate-type 1 first-last-frame mode)
            max_audio = 10 if "2.6" in model else 3
            for aud in audio_files[:max_audio]:
                if aud:
                    args.extend(["--audio", str(aud)])
            args.extend(["--prompt", self._safe_prompt(prompt)])

        res = self._run(args, timeout=240)
        self._mark_submitted()
        return res

    def query_result(
        self,
        *,
        thread_id: str,
        run_id: str,
        download_dir: str | Path,
        timeout: int = 180,
    ) -> CLIResult:
        Path(download_dir).mkdir(parents=True, exist_ok=True)
        return self._run(
            [
                "query-result",
                "--thread-id",
                thread_id,
                "--run-id",
                run_id,
                "--download-dir",
                str(download_dir),
            ],
            timeout=timeout,
        )

    def poll_with_watchdog(
        self,
        *,
        thread_id: str,
        run_id: str,
        download_dir: str | Path,
        shot_key: str = "",
        state_dir: str | Path | None = None,
        cancel_event: Any = None,
        watchdog_config: Any = None,
    ):
        """Convenience wrapper: run JobWatchdog against this client and return WatchdogVerdict."""
        from .job_watchdog import JobWatchdog, WatchdogConfig, WatchdogVerdict

        st_dir = Path(state_dir) if state_dir else Path(download_dir).parent
        wcfg = (
            watchdog_config
            if watchdog_config is not None
            else WatchdogConfig.from_config(getattr(self, "config", {}) or {})
        )
        if self.dry_run:
            res = self.query_result(
                thread_id=thread_id, run_id=run_id, download_dir=download_dir
            )
            return WatchdogVerdict(
                outcome="succeeded",
                reason="dry_run",
                last_status="dry_run",
                cli_result=res,
                poll_count=1,
                retriable=False,
            )
        watchdog = JobWatchdog(wcfg)
        return watchdog.watch_run(
            client=self,
            thread_id=thread_id,
            run_id=run_id,
            download_dir=download_dir,
            shot_key=shot_key,
            state_dir=st_dir,
            cancel_event=cancel_event,
        )

    def poll_and_download(
        self,
        *,
        thread_id: str,
        run_id: str,
        download_dir: str | Path,
    ) -> CLIResult:
        Path(download_dir).mkdir(parents=True, exist_ok=True)
        if self.dry_run:
            return self.query_result(
                thread_id=thread_id, run_id=run_id, download_dir=download_dir
            )

        deadline = time.time() + self.poll_timeout
        while time.time() < deadline:
            res = self.query_result(
                thread_id=thread_id,
                run_id=run_id,
                download_dir=download_dir,
                timeout=180,
            )
            data = res.data if isinstance(res.data, dict) else {}
            status = str(data.get("status", "unknown")).lower()
            completed = bool(data.get("completed", False))
            if completed or status in ("succeeded", "failed", "canceled", "input_required"):
                return res
            time.sleep(self.poll_interval)

        return CLIResult(
            ok=False,
            returncode=-1,
            stdout="",
            stderr=f"轮询超时（>{self.poll_timeout}s），请稍后手动 query-result --thread-id {thread_id} --run-id {run_id}",
            data={"status": "timeout", "completed": False},
        )


class JobStateStore:
    """Idempotent, crash-safe job state store preventing duplicate credit deductions."""

    def __init__(self, state_file: str | Path) -> None:
        self.path = Path(state_file)
        self.state: dict[str, Any] = {}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.state = loaded
            except (json.JSONDecodeError, OSError):
                try:
                    self.path.replace(self.path.with_suffix(".json.corrupt"))
                except OSError:
                    pass
                self.state = {}

    def get(self, shot_key: str) -> dict[str, Any]:
        return self.state.get(shot_key, {})

    def set(self, shot_key: str, entry: dict[str, Any]) -> None:
        self.state[shot_key] = entry
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self.state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)
