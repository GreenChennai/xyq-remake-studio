"""Real-time watchdog for Xiaoyunque video generation jobs with adaptive retry / circuit breaker helpers."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .xyq_client import CLIResult

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_FAST_FAIL_KEYWORDS: list[str] = [
    "余额不足",
    "积分不足",
    "审核未通过",
    "违规",
    "敏感",
    "任务失败",
    "生成失败",
    "暂时无法生成",
]

# Errors that must NEVER be retried (would burn credits or repeat moderation blocks).
NON_RETRIABLE_KEYWORDS: tuple[str, ...] = (
    "余额不足",
    "积分不足",
    "insufficient_credits",
    "insufficient credit",
    "insufficient balance",
    "审核未通过",
    "审核拦截",
    "内容违规",
    "违规",
    "敏感",
    "moderation_blocked",
    "moderation",
)

SUCCESS_STATUSES: frozenset[str] = frozenset({"succeeded", "success"})

TERMINAL_FAIL_STATUSES: frozenset[str] = frozenset(
    {"failed", "error", "rejected", "expired"}
)

NON_RETRIABLE_STATUSES: frozenset[str] = frozenset(
    {"insufficient_credits", "moderation_blocked"}
)

CANCELED_STATUSES: frozenset[str] = frozenset({"canceled", "cancelled"})

INPUT_REQUIRED_STATUSES: frozenset[str] = frozenset({"input_required"})

ALL_TERMINAL_STATUSES: frozenset[str] = (
    SUCCESS_STATUSES
    | TERMINAL_FAIL_STATUSES
    | NON_RETRIABLE_STATUSES
    | CANCELED_STATUSES
    | INPUT_REQUIRED_STATUSES
)

# Hidden failure states inside get-thread payloads
SILENT_FAIL_STATUSES: frozenset[str] = frozenset(
    {
        "failed",
        "fail",
        "error",
        "rejected",
        "expired",
        "canceled",
        "cancelled",
        "input_required",
        "insufficient_credits",
        "moderation_blocked",
        "blocked",
        "audit_failed",
        "failed_moderation",
        "moderation_failed",
        "content_blocked",
        "rejected_content",
        "失败",
        "错误",
        "审核未通过",
        "违规",
        "被拒绝",
        "已过期",
        "已取消",
        "余额不足",
        "积分不足",
    }
)

SILENT_STATUS_KEYS: tuple[str, ...] = (
    "status",
    "state",
    "run_status",
    "runStatus",
    "task_status",
    "taskStatus",
    "result_status",
    "resultStatus",
    "stage_status",
    "moderation_status",
    "audit_status",
    "review_status",
)

SILENT_FAIL_TEXT_KEYS: tuple[str, ...] = (
    "fail_reason",
    "failReason",
    "failure_reason",
    "error",
    "error_message",
    "errorMessage",
    "error_msg",
    "err_msg",
    "fail_msg",
    "block_reason",
    "audit_result",
    "moderation_reason",
    "reason",
    "message",
    "msg",
    "status_message",
    "result_msg",
)

SILENT_EXTRA_KEYWORDS: tuple[str, ...] = (
    "审核拦截",
    "内容拦截",
    "内容审核",
    "审核未通过",
    "违规",
    "敏感",
    "不足",
    "moderation",
    "blocked",
    "insufficient",
    "expired",
    "过期",
    "任务失败",
    "生成失败",
    "被拒绝",
    "已取消",
)

_EVENTS_LOCK = threading.Lock()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def has_non_retriable_error(text: str) -> bool:
    low = (text or "").lower()
    return any(k.lower() in low for k in NON_RETRIABLE_KEYWORDS)


def is_non_retriable_error(text: str) -> bool:
    """Public helper: whether an error message must abort retries immediately."""
    return has_non_retriable_error(text)


# ---------------------------------------------------------------------------
# Config / Verdict
# ---------------------------------------------------------------------------


@dataclass
class WatchdogConfig:
    poll_interval_seconds: float = 15.0
    soft_timeout_seconds: float = 360.0
    hard_timeout_seconds: float = 480.0
    thread_crosscheck_interval_seconds: float = 60.0
    max_consecutive_cli_errors: int = 3
    circuit_breaker_consecutive_shots: int = 2
    fast_fail_keywords: list[str] = field(
        default_factory=lambda: list(DEFAULT_FAST_FAIL_KEYWORDS)
    )

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> "WatchdogConfig":
        cfg = config or {}
        vg = cfg.get("video_generation", {}) if isinstance(cfg, dict) else {}
        raw = vg.get("watchdog", {}) if isinstance(vg, dict) else {}
        if not isinstance(raw, dict):
            raw = {}
        keywords = raw.get("fast_fail_keywords")
        if not isinstance(keywords, list) or not keywords:
            keywords = list(DEFAULT_FAST_FAIL_KEYWORDS)
        return cls(
            poll_interval_seconds=float(raw.get("poll_interval_seconds", 15)),
            soft_timeout_seconds=float(raw.get("soft_timeout_seconds", 360)),
            hard_timeout_seconds=float(raw.get("hard_timeout_seconds", 480)),
            thread_crosscheck_interval_seconds=float(
                raw.get("thread_crosscheck_interval_seconds", 60)
            ),
            max_consecutive_cli_errors=max(
                1, int(raw.get("max_consecutive_cli_errors", 3))
            ),
            circuit_breaker_consecutive_shots=max(
                1, int(raw.get("circuit_breaker_consecutive_shots", 2))
            ),
            fast_fail_keywords=[str(k) for k in keywords],
        )


@dataclass
class WatchdogVerdict:
    outcome: str  # succeeded | failed | silent_failed | stalled | cli_error | canceled | input_required
    reason: str = ""
    elapsed_seconds: float = 0.0
    poll_count: int = 0
    last_status: str = ""
    cli_result: CLIResult | None = None
    abandoned_run_id: str | None = None
    retriable: bool = False


# ---------------------------------------------------------------------------
# Atomic status / event helpers
# ---------------------------------------------------------------------------


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(
        path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}"
    )
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def watchdog_status_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / "watchdog_status.json"


def events_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / "events.jsonl"


def read_watchdog_status(state_dir: str | Path) -> dict[str, Any]:
    path = watchdog_status_path(state_dir)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write_watchdog_status(state_dir: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
    _atomic_write_json(watchdog_status_path(state_dir), payload)
    return payload


def update_watchdog_status(state_dir: str | Path, patch: dict[str, Any]) -> dict[str, Any]:
    current = read_watchdog_status(state_dir)
    current.update(patch)
    _atomic_write_json(watchdog_status_path(state_dir), current)
    return current


def append_event(state_dir: str | Path, event: str, **fields: Any) -> dict[str, Any]:
    record: dict[str, Any] = {"ts": utc_now_iso(), "event": event}
    record.update(fields)
    path = events_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False)
    with _EVENTS_LOCK:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
    return record


def read_events(state_dir: str | Path, tail: int | None = None) -> list[dict[str, Any]]:
    path = events_path(state_dir)
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                events.append(item)
    except OSError:
        return []
    if tail is not None and tail >= 0:
        return events[-tail:] if tail > 0 else []
    return events


def reset_circuit_breaker(state_dir: str | Path) -> dict[str, Any]:
    """Clear circuit-breaker flag at the start of a new gen-videos run."""
    return update_watchdog_status(
        state_dir,
        {
            "circuit_breaker_tripped": False,
            "circuit_breaker_consecutive_failures": 0,
            "circuit_breaker_shots": [],
            "circuit_breaker_reason": "",
            "updated_at": utc_now_iso(),
        },
    )


def trip_circuit_breaker(
    state_dir: str | Path,
    *,
    consecutive_failures: int,
    shot_keys: list[str],
    reason: str,
) -> dict[str, Any]:
    """Project-level fuse: record event + status when consecutive shots fail/stall."""
    payload = update_watchdog_status(
        state_dir,
        {
            "state": "circuit_breaker_tripped",
            "circuit_breaker_tripped": True,
            "circuit_breaker_consecutive_failures": consecutive_failures,
            "circuit_breaker_shots": list(shot_keys),
            "circuit_breaker_reason": reason,
            "updated_at": utc_now_iso(),
        },
    )
    append_event(
        state_dir,
        "circuit_breaker_tripped",
        consecutive_failures=consecutive_failures,
        shot_keys=list(shot_keys),
        reason=reason,
    )
    return payload


def mark_stalled_abandoned(
    state_dir: str | Path,
    *,
    shot_key: str,
    thread_id: str,
    run_id: str,
    outcome: str,
    reason: str,
    elapsed_seconds: float,
) -> dict[str, Any]:
    return append_event(
        state_dir,
        "stalled_abandoned",
        shot_key=shot_key,
        thread_id=thread_id,
        run_id=run_id,
        outcome=outcome,
        reason=reason,
        elapsed_seconds=round(elapsed_seconds, 3),
    )


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _collect_fail_text(data: dict[str, Any], res: CLIResult | None) -> str:
    parts: list[str] = []
    for key in (
        "fail_reason",
        "failReason",
        "failure_reason",
        "error",
        "error_message",
        "errorMessage",
        "error_msg",
        "fail_msg",
        "message",
        "msg",
        "reason",
        "block_reason",
        "moderation_reason",
    ):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    if res is not None:
        parts.append(res.stdout or "")
        parts.append(res.stderr or "")
    return "\n".join(parts)


def _find_fast_fail_keyword(text: str, keywords: list[str]) -> str:
    if not text:
        return ""
    low = text.lower()
    for kw in keywords:
        if kw and kw.lower() in low:
            return kw
    return ""


def _evaluate_terminal(
    data: dict[str, Any], res: CLIResult, keywords: list[str]
) -> WatchdogVerdict | None:
    status = str(data.get("status", "") or "").strip().lower()
    fail_text = _collect_fail_text(data, res)

    if status in SUCCESS_STATUSES:
        return WatchdogVerdict(outcome="succeeded", reason="", last_status=status)

    if status in NON_RETRIABLE_STATUSES:
        return WatchdogVerdict(
            outcome="failed",
            reason=f"status={status}",
            last_status=status,
            retriable=False,
        )

    if status in TERMINAL_FAIL_STATUSES:
        detail = str(data.get("fail_reason") or data.get("error") or "").strip()
        reason = f"status={status}" + (f": {detail[:200]}" if detail else "")
        retriable = not has_non_retriable_error(fail_text)
        return WatchdogVerdict(
            outcome="failed",
            reason=reason,
            last_status=status,
            retriable=retriable,
        )

    if status in CANCELED_STATUSES:
        return WatchdogVerdict(
            outcome="canceled",
            reason=f"server_{status}",
            last_status=status,
            retriable=False,
        )

    if status in INPUT_REQUIRED_STATUSES:
        detail = str(data.get("fail_reason") or data.get("message") or "").strip()
        reason = "status=input_required" + (f": {detail[:200]}" if detail else "")
        return WatchdogVerdict(
            outcome="input_required",
            reason=reason,
            last_status=status,
            retriable=False,
        )

    # Fast-fail keyword scan on output / failure fields
    kw = _find_fast_fail_keyword(fail_text, keywords)
    if kw:
        retriable = not has_non_retriable_error(kw)
        return WatchdogVerdict(
            outcome="failed",
            reason=f"fast_fail_keyword:{kw}",
            last_status=status or "unknown",
            retriable=retriable,
        )
    return None


def _match_silent_keyword(text: str, keywords: list[str]) -> str:
    low = text.lower()
    for kw in list(keywords) + list(SILENT_EXTRA_KEYWORDS):
        if kw and kw.lower() in low:
            return kw
    return ""


def _silent_scan_node(
    node: Any, run_id: str | None, keywords: list[str]
) -> str | None:
    if isinstance(node, dict):
        # If this object carries a run_id for another run, skip its whole subtree.
        rid = node.get("run_id")
        if rid is None:
            rid = node.get("runId")
        if run_id and rid is not None and str(rid) != str(run_id):
            return None
        for key in SILENT_STATUS_KEYS:
            val = node.get(key)
            if isinstance(val, str):
                low = val.strip().lower()
                if low in SILENT_FAIL_STATUSES:
                    return f"get_thread:{key}={val.strip()}"
        for key in SILENT_FAIL_TEXT_KEYS:
            val = node.get(key)
            if isinstance(val, str) and val.strip():
                kw = _match_silent_keyword(val, keywords)
                if kw:
                    return f"get_thread:{key} 命中关键词 '{kw}': {val.strip()[:160]}"
        for key in ("is_failed", "failed", "has_error", "is_error"):
            if node.get(key) is True:
                return f"get_thread:{key}=true"
        for val in node.values():
            found = _silent_scan_node(val, run_id, keywords)
            if found:
                return found
        return None
    if isinstance(node, list):
        for item in node:
            found = _silent_scan_node(item, run_id, keywords)
            if found:
                return found
    return None


def _detect_silent_failure(
    data: dict[str, Any] | list[Any] | None,
    run_id: str | None,
    keywords: list[str],
) -> str:
    if not isinstance(data, (dict, list)):
        return ""
    return _silent_scan_node(data, run_id, keywords) or ""


def _detect_crosscheck_success(
    data: dict[str, Any] | list[Any] | None, run_id: str | None
) -> bool:
    if not isinstance(data, (dict, list)):
        return False

    def _walk(node: Any) -> bool:
        if isinstance(node, dict):
            rid = node.get("run_id")
            if rid is None:
                rid = node.get("runId")
            if run_id and rid is not None and str(rid) != str(run_id):
                return False
            for key in SILENT_STATUS_KEYS:
                val = node.get(key)
                if isinstance(val, str) and val.strip().lower() in SUCCESS_STATUSES:
                    return True
            return any(_walk(v) for v in node.values())
        if isinstance(node, list):
            return any(_walk(v) for v in node)
        return False

    return _walk(data)


# ---------------------------------------------------------------------------
# Watchdog
# ---------------------------------------------------------------------------


class JobWatchdog:
    """Three-stage anomaly detector for a cloud video generation run."""

    def __init__(self, config: WatchdogConfig | None = None) -> None:
        self.config = config or WatchdogConfig()
        self.verdict: WatchdogVerdict | None = None

    # -- public API ---------------------------------------------------------

    def watch_run(
        self,
        client: Any,
        thread_id: str,
        run_id: str,
        download_dir: str | Path,
        shot_key: str,
        state_dir: str | Path,
        cancel_event: threading.Event | None = None,
    ) -> WatchdogVerdict:
        state_path = Path(state_dir)
        state_path.mkdir(parents=True, exist_ok=True)
        box: dict[str, Any] = {}
        worker = threading.Thread(
            target=self._monitor,
            args=(
                client,
                thread_id,
                run_id,
                Path(download_dir),
                shot_key,
                state_path,
                cancel_event,
                box,
            ),
            name=f"job-watchdog-{shot_key or run_id}",
            daemon=True,
        )
        worker.start()
        worker.join()
        verdict = box.get("verdict")
        if not isinstance(verdict, WatchdogVerdict):
            verdict = WatchdogVerdict(
                outcome="cli_error",
                reason="watchdog_monitor_no_verdict",
                retriable=True,
                abandoned_run_id=run_id,
            )
        self.verdict = verdict
        return verdict

    # -- client call wrappers ----------------------------------------------

    @staticmethod
    def _call_query_result(
        client: Any, thread_id: str, run_id: str, download_dir: Path
    ) -> CLIResult:
        fn = getattr(client, "query_result", None)
        if not callable(fn):
            fn = getattr(client, "_run", None)
        if not callable(fn):
            return CLIResult(
                ok=False,
                returncode=-1,
                stdout="",
                stderr="client 不支持 query_result / _run",
                data=None,
            )
        try:
            if getattr(client, "query_result", None) is not None:
                return fn(thread_id=thread_id, run_id=run_id, download_dir=str(download_dir))
            return fn(
                [
                    "query-result",
                    "--thread-id",
                    thread_id,
                    "--run-id",
                    run_id,
                    "--download-dir",
                    str(download_dir),
                ]
            )
        except Exception as exc:  # defensive: never kill the monitor thread
            return CLIResult(
                ok=False,
                returncode=-1,
                stdout="",
                stderr=f"query-result 调用异常: {exc}",
                data=None,
            )

    @staticmethod
    def _call_get_thread(client: Any, thread_id: str, run_id: str) -> CLIResult:
        fn = getattr(client, "get_thread", None)
        if not callable(fn):
            return CLIResult(
                ok=False,
                returncode=-1,
                stdout="",
                stderr="client 不支持 get_thread",
                data=None,
            )
        try:
            try:
                return fn(thread_id, run_id=run_id)
            except TypeError:
                return fn(thread_id)
        except Exception as exc:
            return CLIResult(
                ok=False,
                returncode=-1,
                stdout="",
                stderr=f"get-thread 调用异常: {exc}",
                data=None,
            )

    # -- monitor loop -------------------------------------------------------

    def _monitor(
        self,
        client: Any,
        thread_id: str,
        run_id: str,
        download_dir: Path,
        shot_key: str,
        state_dir: Path,
        cancel_event: threading.Event | None,
        box: dict[str, Any],
    ) -> None:
        cfg = self.config
        poll_interval = max(0.01, float(cfg.poll_interval_seconds))
        soft_timeout = max(0.0, float(cfg.soft_timeout_seconds))
        hard_timeout = max(0.001, float(cfg.hard_timeout_seconds))
        crosscheck_interval = float(cfg.thread_crosscheck_interval_seconds)
        max_cli_errors = max(1, int(cfg.max_consecutive_cli_errors))
        keywords = list(cfg.fast_fail_keywords)
        cancel_flag = state_dir / "cancel.flag"

        start = time.monotonic()

        def elapsed() -> float:
            return time.monotonic() - start

        poll_count = 0
        consecutive_cli_errors = 0
        last_status = "unknown"
        last_cli_result: CLIResult | None = None
        next_crosscheck = (
            crosscheck_interval if crosscheck_interval > 0 else float("inf")
        )
        soft_checked = False
        started_at = utc_now_iso()

        def emit(event: str, **fields: Any) -> None:
            append_event(
                state_dir,
                event,
                shot_key=shot_key,
                thread_id=thread_id,
                run_id=run_id,
                **fields,
            )

        def status_payload(**fields: Any) -> dict[str, Any]:
            existing = read_watchdog_status(state_dir)
            payload: dict[str, Any] = {
                "shot_key": shot_key,
                "thread_id": thread_id,
                "run_id": run_id,
                "state": "watching",
                "outcome": None,
                "reason": "",
                "last_status": last_status,
                "elapsed_seconds": round(elapsed(), 3),
                "poll_count": poll_count,
                "consecutive_cli_errors": consecutive_cli_errors,
                "soft_timeout_seconds": soft_timeout,
                "hard_timeout_seconds": hard_timeout,
                "thread_crosscheck_interval_seconds": crosscheck_interval,
                "abandoned_run_id": None,
                "retriable": False,
                "circuit_breaker_tripped": bool(
                    existing.get("circuit_breaker_tripped", False)
                ),
                "started_at": started_at,
                "updated_at": utc_now_iso(),
            }
            for key, value in existing.items():
                if key.startswith("circuit_breaker"):
                    payload.setdefault(key, value)
            payload.update(fields)
            payload["updated_at"] = utc_now_iso()
            write_watchdog_status(state_dir, payload)
            return payload

        def is_canceled() -> bool:
            if cancel_event is not None and cancel_event.is_set():
                return True
            try:
                return cancel_flag.exists()
            except OSError:
                return False

        def finish(verdict: WatchdogVerdict) -> WatchdogVerdict:
            verdict.elapsed_seconds = round(elapsed(), 3)
            verdict.poll_count = poll_count
            if not verdict.last_status:
                verdict.last_status = last_status
            box["verdict"] = verdict
            status_payload(
                state="finished",
                outcome=verdict.outcome,
                reason=verdict.reason,
                last_status=verdict.last_status,
                elapsed_seconds=verdict.elapsed_seconds,
                poll_count=verdict.poll_count,
                consecutive_cli_errors=consecutive_cli_errors,
                abandoned_run_id=verdict.abandoned_run_id,
                retriable=verdict.retriable,
            )
            emit(
                "watch_finished",
                outcome=verdict.outcome,
                reason=verdict.reason,
                elapsed_seconds=verdict.elapsed_seconds,
                poll_count=verdict.poll_count,
                last_status=verdict.last_status,
                abandoned_run_id=verdict.abandoned_run_id,
                retriable=verdict.retriable,
            )
            print(
                f"[WATCHDOG] {shot_key} 结束 outcome={verdict.outcome} "
                f"elapsed={verdict.elapsed_seconds:.1f}s polls={verdict.poll_count} "
                f"status={verdict.last_status} reason={verdict.reason}",
                flush=True,
            )
            return verdict

        def sleep_interruptible(seconds: float) -> bool:
            """Sleep up to *seconds*; return True if external cancel was requested."""
            if seconds <= 0:
                return is_canceled()
            end = time.monotonic() + seconds
            while True:
                if is_canceled():
                    return True
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return False
                chunk = min(0.1, remaining)
                if cancel_event is not None:
                    if cancel_event.wait(chunk):
                        return True
                else:
                    time.sleep(chunk)

        emit(
            "watch_started",
            download_dir=str(download_dir),
            soft_timeout_seconds=soft_timeout,
            hard_timeout_seconds=hard_timeout,
            thread_crosscheck_interval_seconds=crosscheck_interval,
        )
        status_payload(state="watching", last_status=last_status)
        print(
            f"[WATCHDOG] {shot_key} 开始监测 thread={thread_id} run={run_id} "
            f"(poll={poll_interval:g}s soft={soft_timeout:g}s hard={hard_timeout:g}s)",
            flush=True,
        )

        while True:
            # 0) external cancel
            if is_canceled():
                emit("canceled", elapsed_seconds=round(elapsed(), 3), source="external")
                return finish(
                    WatchdogVerdict(
                        outcome="canceled",
                        reason="external_cancel",
                        last_status=last_status,
                        cli_result=last_cli_result,
                        retriable=False,
                    )
                )

            # hard timeout before next poll
            if elapsed() >= hard_timeout:
                emit(
                    "hard_timeout_stalled",
                    elapsed_seconds=round(elapsed(), 3),
                    poll_count=poll_count,
                    last_status=last_status,
                )
                return finish(
                    WatchdogVerdict(
                        outcome="stalled",
                        reason=f"hard_timeout>{hard_timeout:g}s 仍无终态",
                        last_status=last_status,
                        cli_result=last_cli_result,
                        abandoned_run_id=run_id,
                        retriable=True,
                    )
                )

            # 1) poll query-result + terminal / fast-fail detection
            poll_count += 1
            res = self._call_query_result(client, thread_id, run_id, download_dir)
            last_cli_result = res
            data = res.data if isinstance(res.data, dict) else None
            if data is not None:
                status = str(data.get("status", "") or "").strip().lower()
                if status:
                    last_status = status

                verdict = _evaluate_terminal(data, res, keywords)
                if verdict is not None:
                    emit(
                        "terminal_detected",
                        outcome=verdict.outcome,
                        reason=verdict.reason,
                        last_status=verdict.last_status,
                        retriable=verdict.retriable,
                        elapsed_seconds=round(elapsed(), 3),
                    )
                    verdict.cli_result = res
                    if verdict.outcome in ("failed", "canceled", "input_required"):
                        verdict.abandoned_run_id = run_id
                    return finish(verdict)

            # Fast-fail scan on raw output even when data could not be parsed
            if data is None or res.data is None:
                fast_text = f"{res.stdout}\n{res.stderr}".strip()
                kw = _find_fast_fail_keyword(fast_text, keywords)
                if kw:
                    retriable = not has_non_retriable_error(kw)
                    emit(
                        "fast_fail_detected",
                        keyword=kw,
                        retriable=retriable,
                        elapsed_seconds=round(elapsed(), 3),
                    )
                    return finish(
                        WatchdogVerdict(
                            outcome="failed",
                            reason=f"fast_fail_keyword:{kw}",
                            last_status=last_status,
                            cli_result=res,
                            abandoned_run_id=run_id,
                            retriable=retriable,
                        )
                    )

            # 3) consecutive CLI errors
            cli_bad = (not res.ok) or data is None
            if cli_bad:
                consecutive_cli_errors += 1
                emit(
                    "cli_error",
                    consecutive_cli_errors=consecutive_cli_errors,
                    returncode=res.returncode,
                    stderr=(res.stderr or "")[-300:],
                    elapsed_seconds=round(elapsed(), 3),
                )
                print(
                    f"[WATCHDOG] {shot_key} CLI 异常 {consecutive_cli_errors}/{max_cli_errors} "
                    f"returncode={res.returncode}",
                    flush=True,
                )
            else:
                consecutive_cli_errors = 0

            if consecutive_cli_errors >= max_cli_errors:
                return finish(
                    WatchdogVerdict(
                        outcome="cli_error",
                        reason=f"连续 {consecutive_cli_errors} 次 CLI 调用失败或输出无法解析",
                        last_status=last_status,
                        cli_result=res,
                        abandoned_run_id=run_id,
                        retriable=True,
                    )
                )

            # heartbeat
            elapsed_now = elapsed()
            emit(
                "heartbeat",
                poll_count=poll_count,
                elapsed_seconds=round(elapsed_now, 3),
                status=last_status,
                consecutive_cli_errors=consecutive_cli_errors,
            )
            status_payload(
                state="watching",
                last_status=last_status,
                elapsed_seconds=round(elapsed_now, 3),
                poll_count=poll_count,
                consecutive_cli_errors=consecutive_cli_errors,
            )
            print(
                f"[WATCHDOG] {shot_key} 心跳 poll={poll_count} "
                f"elapsed={elapsed_now:.1f}s/{hard_timeout:g}s status={last_status} "
                f"thread={thread_id} run={run_id}",
                flush=True,
            )

            # 2) silent-failure crosscheck (every interval + at soft timeout)
            elapsed_now = elapsed()
            crosscheck_triggers: list[str] = []
            if crosscheck_interval > 0 and elapsed_now >= next_crosscheck:
                crosscheck_triggers.append("interval")
                while next_crosscheck <= elapsed_now:
                    next_crosscheck += crosscheck_interval
            if not soft_checked and elapsed_now >= soft_timeout:
                soft_checked = True
                crosscheck_triggers.append("soft_timeout")
                while next_crosscheck <= elapsed_now and crosscheck_interval > 0:
                    next_crosscheck += crosscheck_interval

            if crosscheck_triggers:
                trigger = "+".join(crosscheck_triggers)
                emit(
                    "crosscheck",
                    trigger=trigger,
                    elapsed_seconds=round(elapsed_now, 3),
                )
                print(
                    f"[WATCHDOG] {shot_key} 假活交叉核验 get-thread trigger={trigger} "
                    f"elapsed={elapsed_now:.1f}s",
                    flush=True,
                )
                tc_res = self._call_get_thread(client, thread_id, run_id)
                tdata = tc_res.data if isinstance(tc_res.data, (dict, list)) else None
                if not tc_res.ok or tdata is None:
                    consecutive_cli_errors += 1
                    emit(
                        "cli_error",
                        source="get_thread",
                        consecutive_cli_errors=consecutive_cli_errors,
                        returncode=tc_res.returncode,
                        stderr=(tc_res.stderr or "")[-300:],
                        elapsed_seconds=round(elapsed(), 3),
                    )
                    if consecutive_cli_errors >= max_cli_errors:
                        return finish(
                            WatchdogVerdict(
                                outcome="cli_error",
                                reason=f"连续 {consecutive_cli_errors} 次 CLI 调用失败或输出无法解析",
                                last_status=last_status,
                                cli_result=tc_res,
                                abandoned_run_id=run_id,
                                retriable=True,
                            )
                        )
                else:
                    silent_reason = _detect_silent_failure(tdata, run_id, keywords)
                    if silent_reason:
                        retriable = not has_non_retriable_error(silent_reason)
                        emit(
                            "silent_failed_detected",
                            reason=silent_reason,
                            trigger=trigger,
                            elapsed_seconds=round(elapsed(), 3),
                            retriable=retriable,
                        )
                        print(
                            f"[WATCHDOG] {shot_key} 假活静默失败提前捕获: {silent_reason}",
                            flush=True,
                        )
                        return finish(
                            WatchdogVerdict(
                                outcome="silent_failed",
                                reason=silent_reason,
                                last_status=last_status,
                                cli_result=tc_res,
                                abandoned_run_id=run_id,
                                retriable=retriable,
                            )
                        )
                    if _detect_crosscheck_success(tdata, run_id):
                        # Thread says succeeded but query-result was stale: fetch result once.
                        final_res = self._call_query_result(
                            client, thread_id, run_id, download_dir
                        )
                        poll_count += 1
                        last_cli_result = final_res
                        fdata = final_res.data if isinstance(final_res.data, dict) else {}
                        fstatus = str(fdata.get("status", "") or "").strip().lower()
                        if fstatus:
                            last_status = fstatus
                        if final_res.ok and fstatus in SUCCESS_STATUSES:
                            emit(
                                "terminal_detected",
                                outcome="succeeded",
                                reason="crosscheck_succeeded",
                                trigger=trigger,
                                elapsed_seconds=round(elapsed(), 3),
                            )
                            return finish(
                                WatchdogVerdict(
                                    outcome="succeeded",
                                    reason="crosscheck_succeeded",
                                    last_status=fstatus,
                                    cli_result=final_res,
                                    retriable=False,
                                )
                            )
                status_payload(
                    state="watching",
                    last_status=last_status,
                    elapsed_seconds=round(elapsed(), 3),
                    poll_count=poll_count,
                    consecutive_cli_errors=consecutive_cli_errors,
                    last_crosscheck_at=utc_now_iso(),
                )

            # hard timeout after all processing
            if elapsed() >= hard_timeout:
                emit(
                    "hard_timeout_stalled",
                    elapsed_seconds=round(elapsed(), 3),
                    poll_count=poll_count,
                    last_status=last_status,
                )
                return finish(
                    WatchdogVerdict(
                        outcome="stalled",
                        reason=f"hard_timeout>{hard_timeout:g}s 仍无终态",
                        last_status=last_status,
                        cli_result=last_cli_result,
                        abandoned_run_id=run_id,
                        retriable=True,
                    )
                )

            # Wait before next poll, never sleeping past hard timeout
            remain_hard = max(0.0, hard_timeout - elapsed())
            sleep_for = min(poll_interval, remain_hard)
            if sleep_for > 0 and sleep_interruptible(sleep_for):
                emit("canceled", elapsed_seconds=round(elapsed(), 3), source="cancel")
                return finish(
                    WatchdogVerdict(
                        outcome="canceled",
                        reason="external_cancel",
                        last_status=last_status,
                        cli_result=last_cli_result,
                        retriable=False,
                    )
                )
