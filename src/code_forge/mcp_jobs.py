# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Job lifecycle for MCP budgeted-start pattern.

When a forge review exceeds the inline budget (20s), the subprocess
continues in background and the handler returns a job_id for polling.
This module manages that state.

Migration seam: when the MCP Python SDK ships SEP-2663 Tasks support
(tracked issue #2806, ~2026-07-28), replace _jobs with
enable_tasks() InMemoryTaskStore.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, model_serializer

from code_forge.local_review_report import LOCAL_REPORT_VERSIONS
from code_forge.proc import (
    group_of,
    kill_group_or_child,
    terminate_group_or_child,
)

if TYPE_CHECKING:
    from code_forge.local_review_report import LocalReportCapture
    from code_forge.runtime_identity import ReviewIdentityCapture

log = logging.getLogger(__name__)


# -- verdict mapping (all 8 exit codes) --

_EXIT_TO_VERDICT: dict[int, str] = {
    0: "PASS",
    1: "FAIL",
    2: "CLI_ERROR",
    3: "BUSY",
    4: "ESCALATED",
    5: "DELEGATED",
    6: "TIMEOUT",
    7: "UNRELIABLE",
}


# A job result with no real return code (the child never reported one).
# The number is also what SIGHUP produces (-1), so the verdict, not the number,
# tells the two apart: only a real signal death is labelled SIGNALED(...).
UNKNOWN_EXIT_CODE = -1
UNKNOWN_VERDICT = "UNKNOWN(%d)" % UNKNOWN_EXIT_CODE


def _signal_name(code: int) -> str:
    """Name the signal behind a negative asyncio returncode (``-N`` = signal N)."""
    try:
        return signal.Signals(-code).name
    except ValueError:
        return "signal %d" % -code


def exit_to_verdict(code: int) -> str:
    """Map CLI exit code to human-readable verdict string.

    A negative code is a child killed by a signal, so it is labelled with the
    signal instead of a bare ``UNKNOWN(-9)``.
    """
    if code in _EXIT_TO_VERDICT:
        return _EXIT_TO_VERDICT[code]
    if code < 0:
        return "SIGNALED(%s)" % _signal_name(code)
    return "UNKNOWN(%d)" % code


def signal_exit_note(code: int) -> str | None:
    """One-line explanation for a signal-killed child, else None."""
    if code >= 0:
        return None
    return "code-forge was killed by %s (exit %d) before it produced a report" % (
        _signal_name(code),
        code,
    )


# -- Pydantic models --


class ForgeResult(BaseModel):
    """Terminal result of a forge CLI invocation."""

    verdict: str
    exit_code: int
    findings_count: int | None = None  # None = not counted, never 0 as surrogate
    # Why findings_count is None when the report itself was readable (#221),
    # e.g. a capacity-incomplete review. None when the count is complete.
    findings_count_status: str | None = None
    findings: list[dict] | None = None  # compact finding summaries for MCP
    receipt_audit: list[dict] | None = None  # metadata diagnostics, not product findings
    # Validated optional advisory outcome; None means no validated outcome.
    test_assertion: dict[str, Any] | None = None
    # Presentation only. Omitted on the wire when attribution is unavailable.
    host_attribution: dict[str, int] | None = None
    duration_s: float
    output: str
    # Additive #332 report_classification block (IC-03 include routes).
    # Optional; never rewrites legacy findings_count / findings meanings.
    # Parsed from the same CLI SARIF stdout via the shared reader.
    report_classification: dict[str, Any] | None = None

    # Opt-in reader evidence; absent (not null) on the legacy wire contract.
    report_reader: dict[str, Any] | None = None

    # A usable LOCAL report may itself contain null attribution.
    local_report: dict[str, Any] | None = None
    runtime_identity: dict[str, Any] | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        result = handler(self)
        if self.host_attribution is None:
            result.pop("host_attribution", None)
        if self.report_reader is None:
            result.pop("report_reader", None)
        if self.local_report is None:
            result.pop("local_report", None)
        if self.runtime_identity is None:
            result.pop("runtime_identity", None)
        return result


class ForgeJobRef(BaseModel):
    """Job reference returned to MCP clients for polling."""

    job_id: str
    status: str  # running / completed / failed
    poll_after_seconds: int | None = None  # 10 when running, None when terminal
    result: ForgeResult | None = None


# -- module-level state --

_jobs: dict[str, dict[str, Any]] = {}
_JOB_TTL_SECONDS: float = 3600.0


# -- public API --


def start_job(
    comm_task: asyncio.Task[Any],
    proc: asyncio.subprocess.Process,
    tempfile_path: str | None = None,
    focus_tempfile_path: str | None = None,
    stderr_log_path: str | None = None,
    max_lifetime_s: float | None = None,
    deadline: float | None = None,
    idle_timeout_s: float | None = None,
    report_version: str = "v1",
    local_capture: LocalReportCapture | None = None,
    include_runtime_identity: bool = False,
    identity_capture: ReviewIdentityCapture | None = None,
) -> str:
    """Register a background job. Returns job_id (UUID4).

    comm_task is the inner asyncio.Task wrapping proc.communicate(),
    NOT the cancelled shield wrapper.

    max_lifetime_s: wall-clock cap for the entire job (LLM timeout +
    retry overhead + subprocess grace).  None = unbounded (legacy).
    deadline: Absolute monotonic deadline, overriding the relative cap.
    idle_timeout_s (#165): kill the job only after its stderr log (where
    forge writes its ``[forge]`` progress lines) has not grown for this
    long. A multi-round review can run for hours while making progress, so
    a total cap is applied only when explicitly configured.
    """
    if type(report_version) is not str or report_version not in ({"v1", "v2"} | LOCAL_REPORT_VERSIONS):
        raise ValueError("unsupported report version")
    if local_capture is not None and (
        report_version not in LOCAL_REPORT_VERSIONS or local_capture.version != report_version
    ):
        raise ValueError("LOCAL report capture must match its report version")
    job_id = str(uuid.uuid4())
    _jobs[job_id] = {
        "report_version": report_version,
        "local_capture": local_capture,
        "include_runtime_identity": include_runtime_identity,
        "identity_capture": identity_capture,
        "comm_task": comm_task,
        "proc": proc,
        "wait_task": None,
        "status": "running",
        "result": None,
        "created_at": time.monotonic(),
        "tempfile_path": tempfile_path,
        "focus_tempfile_path": focus_tempfile_path,
        "stderr_log_path": stderr_log_path,
        "max_lifetime_s": max_lifetime_s,
        "deadline": deadline,
        "idle_timeout_s": idle_timeout_s,
    }
    waiter = _wait_for_job(job_id)
    try:
        _jobs[job_id]["wait_task"] = asyncio.create_task(waiter)
    except BaseException:
        waiter.close()
        _jobs.pop(job_id, None)
        raise
    return job_id


def get_job(job_id: str) -> dict[str, Any] | None:
    """Retrieve job state (read-only). TTL eviction handles cleanup.

    Returns None for unknown job_id.
    """
    _evict_stale()
    return _jobs.get(job_id)


def snapshot_tempfile_paths() -> list[str]:
    """Return all tempfile paths from job entries for pre-shutdown cleanup."""
    paths: list[str] = []
    for entry in _jobs.values():
        for key in ("tempfile_path", "focus_tempfile_path", "stderr_log_path"):
            p = entry.get(key)
            if p:
                paths.append(p)
    return paths


async def _terminate_and_reap(
    proc: asyncio.subprocess.Process,
    grace: float = 5.0,
) -> None:
    """SIGTERM -> grace -> SIGKILL -> wait.  Never raises.

    Unified subprocess teardown used by the watchdog, cleanup_all,
    and mcp_server._kill_and_reap call sites.

    Which of the group and the child gets each signal is decided in
    proc.py, because the eval runner has to make the same decision and
    cannot import this module: pydantic above is not a runtime
    dependency. Only the liveness checks and the awaiting stay here --
    returncode reads as a live child on this type and as a constant on
    Popen, so it does not travel.
    """
    if proc.returncode is not None:
        return
    pgid = group_of(proc)
    terminate_group_or_child(proc, pgid)
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
    except asyncio.TimeoutError:
        log.warning(
            "process did not exit after SIGTERM (%.1fs); sending SIGKILL",
            grace,
        )
    except Exception:  # noqa: BLE001 -- failed waits still require the kill/reap fallback
        log.warning(
            "proc.wait after SIGTERM raised; sending SIGKILL",
            exc_info=True,
        )
    if proc.returncode is None:
        kill_group_or_child(proc, pgid)
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except Exception:  # noqa: BLE001 -- teardown records any failed reap
            log.warning("proc reap timed out after SIGKILL")


async def cleanup_all() -> None:
    """Terminate all running subprocesses. Called from lifespan teardown.

    Cancel wait_for_job tasks first to prevent them from racing on
    _jobs entries while we terminate subprocesses and clear state.
    """
    # Phase 1: cancel _wait_for_job watchers so they stop modifying entries.
    wait_tasks = []
    for entry in list(_jobs.values()):
        wt = entry.get("wait_task")
        if wt is not None and not wt.done():
            wt.cancel()
            wait_tasks.append(wt)
    if wait_tasks:
        await asyncio.gather(*wait_tasks, return_exceptions=True)
    # Phase 2: terminate subprocesses (no more watchers racing on entries).
    term_tasks = []
    for entry in list(_jobs.values()):
        proc = entry.get("proc")
        if proc is None or proc.returncode is not None:
            continue
        term_tasks.append(_terminate_and_reap(proc))
    if term_tasks:
        await asyncio.gather(*term_tasks)
    for entry in _jobs.values():
        _close_diagnostic_captures(entry)
    _jobs.clear()


# -- internal helpers --


async def _read_child_identity(entry: dict[str, Any]) -> dict[str, Any]:
    capture = entry.get("identity_capture")
    if capture is not None and (identity := await asyncio.to_thread(capture.read)) is not None:
        return {"review_child_identity": identity}
    return {}


async def _record_job_failure(entry: dict[str, Any], exc: BaseException) -> None:
    """Retain the waiter's failure result and reap-before-cleanup semantics."""
    elapsed = time.monotonic() - entry["created_at"]
    # A comm_task failure must not strand a live child: reap it the
    # same way the timeout branch does, or the orphan keeps holding
    # the worktree lock with no job left on the books.
    proc = entry.get("proc")
    if proc is not None:
        try:
            await _terminate_and_reap(proc)
        except Exception:  # noqa: BLE001 -- retain the original failure diagnostic
            log.warning(
                "reap after job failure raised",
                exc_info=True,
            )
    entry["status"] = "failed"
    entry["result"] = {
        "stdout": "",
        "stderr": str(exc),
        "exit_code": UNKNOWN_EXIT_CODE,
        "verdict": UNKNOWN_VERDICT,
        "duration_s": elapsed,
    }


def _read_stderr_log(log_path: str | None) -> str:
    """Read completed stderr in full, tolerating an unavailable log."""
    if not log_path:
        return ""
    try:
        return Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


_WATCHDOG_POLL_S: float = 5.0


def _log_size(path: str | None) -> int:
    try:
        return os.stat(path).st_size if path else -1
    except OSError:
        return -1


async def _await_with_watchdog(entry: dict[str, Any], cap: float | None):
    """#165: await comm_task; raise asyncio.TimeoutError (after cancelling
    it, like wait_for) when the stderr log stops growing for idle_timeout_s,
    or when the explicit total cap ``cap`` (if any) runs out."""
    task = entry["comm_task"]
    idle = float(entry["idle_timeout_s"])
    path = entry.get("stderr_log_path")
    start = time.monotonic()
    last_size, last_progress = _log_size(path), start
    while True:
        now = time.monotonic()
        waits = [last_progress + idle - now, _WATCHDOG_POLL_S]
        if cap is not None:
            waits.append(start + cap - now)
        done, _ = await asyncio.wait({task}, timeout=max(0.0, min(waits)))
        if done:
            return task.result()
        now = time.monotonic()
        size = _log_size(path)
        if size != last_size:
            last_size, last_progress = size, now
        if cap is not None and now - start >= cap:
            entry["timeout_reason"] = "job exceeded %ds cap" % int(cap)
        elif now - last_progress >= idle:
            entry["timeout_reason"] = "job made no progress for %ds (no new forge output)" % int(idle)
        else:
            continue
        task.cancel()
        raise asyncio.TimeoutError


def _close_diagnostic_captures(entry: dict[str, Any]) -> None:
    for key in ("local_capture", "identity_capture"):
        capture = entry.pop(key, None)
        if capture is not None:
            capture.close()


async def _wait_for_job(job_id: str) -> None:
    """Await the comm_task and update job state on completion.

    When max_lifetime_s is set, wraps the await in asyncio.wait_for.
    On timeout the child is terminated (SIGTERM then SIGKILL) and the
    job transitions to status=failed, verdict=TIMEOUT.
    """
    entry = _jobs.get(job_id)
    if entry is None:
        return
    cap = entry.get("max_lifetime_s")
    elapsed = 0.0
    try:
        deadline = entry.get("deadline")
        if deadline is not None:
            cap = max(0.0, deadline - time.monotonic())
        if entry.get("idle_timeout_s") is not None:
            stdout_bytes, stderr_bytes = await _await_with_watchdog(entry, cap)
        elif cap is not None:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                entry["comm_task"],
                timeout=cap,
            )
        else:
            stdout_bytes, stderr_bytes = await entry["comm_task"]
        elapsed = time.monotonic() - entry["created_at"]
        proc = entry["proc"]
        if proc.returncode is None:
            exit_code, verdict = UNKNOWN_EXIT_CODE, UNKNOWN_VERDICT
        else:
            exit_code = proc.returncode
            verdict = exit_to_verdict(exit_code)
        # stderr is None when redirected to a file (Python 3.14 verified)
        if stderr_bytes is None:
            log_path = entry.get("stderr_log_path")
            if log_path:
                stderr_text = await asyncio.to_thread(_read_stderr_log, log_path)
            else:
                stderr_text = ""
        else:
            stderr_text = stderr_bytes.decode(errors="replace")
        selection = None
        if entry.get("report_version") == "v2":
            from code_forge.report_runtime_v2 import select_report_bytes

            selection = select_report_bytes(stdout_bytes)
        capture = entry.get("local_capture")
        local_report = await asyncio.to_thread(capture.read, verdict) if capture is not None else None
        identity = await _read_child_identity(entry)
        entry["status"] = "completed"
        entry["result"] = {
            "stdout": stdout_bytes.decode(errors="replace"),
            "stderr": stderr_text,
            "exit_code": exit_code,
            "verdict": verdict,
            "duration_s": elapsed,
        }
        if entry.get("report_version") == "v2":
            entry["result"]["report_selection"] = selection
        if local_report is not None:
            entry["result"]["local_report"] = local_report
        entry["result"].update(identity)
    except asyncio.TimeoutError:
        elapsed = time.monotonic() - entry["created_at"]
        proc = entry["proc"]
        # Race: subprocess may have finished between its last check and
        # the timeout.  If returncode is set, the process exited -- treat
        # as a normal completion, not a timeout.  The comm_task was already
        # cancelled by asyncio.wait_for on timeout, so we cannot await it;
        # read stderr from the log file instead.
        if proc.returncode is not None:
            try:
                stderr_tail = await asyncio.to_thread(
                    _read_stderr_tail, {"stderr_log_path": entry.get("stderr_log_path")}
                )
                identity = await _read_child_identity(entry)
            except asyncio.CancelledError as exc:
                await _record_job_failure(entry, exc)
                return
            entry["status"] = "completed"
            entry["result"] = {
                "stdout": "",
                "stderr": ("stdout lost: process exited at timeout boundary\n" + stderr_tail),
                "exit_code": proc.returncode,
                # Exit 0 with the report lost is not a PASS: nothing was read.
                "verdict": ("UNRELIABLE" if proc.returncode == 0 else exit_to_verdict(proc.returncode)),
                "stdout_lost": True,
                "duration_s": elapsed,
                **identity,
            }
            return
        # Read stderr log BEFORE the finally-block unlink
        try:
            stderr_tail = await asyncio.to_thread(
                _read_stderr_tail, {"stderr_log_path": entry.get("stderr_log_path")}
            )
        except asyncio.CancelledError as exc:
            await _record_job_failure(entry, exc)
            return
        await _terminate_and_reap(proc)
        try:
            identity = await _read_child_identity(entry) if proc.returncode is not None else {}
        except asyncio.CancelledError as exc:
            await _record_job_failure(entry, exc)
            return
        # D-state children survive SIGKILL; proc.returncode stays None.
        timeout_reason = entry.get("timeout_reason") or (
            "job exceeded CLI deadline" if deadline is not None else "job exceeded %ds cap" % int(cap)
        )
        entry["status"] = "failed"
        entry["result"] = {
            "stdout": "",
            "stderr": f"{timeout_reason}\n{stderr_tail}",
            "exit_code": proc.returncode if proc.returncode is not None else UNKNOWN_EXIT_CODE,
            "verdict": "TIMEOUT",
            "duration_s": elapsed,
            **identity,
        }
    except BaseException as exc:  # noqa: BLE001 -- cancellation also owns child teardown
        await _record_job_failure(entry, exc)
    finally:
        _close_diagnostic_captures(entry)
        for key in ("tempfile_path", "focus_tempfile_path", "stderr_log_path"):
            p = entry.get(key)
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass
        # TTL counts from completion, not creation: the idle watchdog lets a
        # review run for hours, and its result must stay pollable afterwards.
        entry.setdefault("finished_at", time.monotonic())
        _evict_stale()


def _read_stderr_tail(entry: dict[str, Any], max_bytes: int = 2048) -> str:
    """Read the last max_bytes of the stderr log file.  Never raises."""
    log_path = entry.get("stderr_log_path")
    if not log_path:
        return ""
    try:
        size = os.path.getsize(log_path)
        with open(log_path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            data = fh.read(max_bytes)
        return data.decode(errors="replace")
    except OSError:
        return ""


def _evict_stale() -> None:
    """Remove terminal entries past TTL; unlink their tempfiles.

    The TTL is measured from ``finished_at`` (set when the job reaches a
    terminal state), falling back to ``created_at`` for entries without it.
    Running entries are left untouched.  Forced-death owners are:
      - the job watchdog (_wait_for_job timeout path)
      - cleanup_all() at server shutdown
    """
    now = time.monotonic()
    to_remove: list[str] = []
    for jid, entry in _jobs.items():
        age = now - entry.get("finished_at", entry["created_at"])
        if age <= _JOB_TTL_SECONDS:
            continue
        if entry["status"] in ("completed", "failed"):
            to_remove.append(jid)
    for jid in to_remove:
        entry = _jobs.pop(jid, None)
        if entry is None:
            continue
        for key in ("tempfile_path", "focus_tempfile_path", "stderr_log_path"):
            p = entry.get(key)
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass
