"""Record whether one exact source line runs during a pytest selection.

The record answers a narrow question: in this process, while running these
nodes, did the named line execute, and how many times per node. It is an
observation, not a receipt and not an attestation.

A recorded hit proves the line ran. No recorded hit does not prove it did
not: another process, another selection, a skipped or interrupted run, or a
line reached only off the traced path all produce the same empty record.

The counter refuses when a trace was already installed, and it checks again
when the call returns. The end check only sees the trace that is current
then, so a swap that was undone before the call returns still slips past it.
A swap that goes through sys.settrace does not: the counter wraps that
function for the whole call, and the wrapper records the swap even when the
original trace is put back afterwards. A count of zero does not mean the
line did not run.

A swap made on another thread is caught only when it goes through
sys.settrace. That function is process-wide, so the counter wraps it for
the duration of the call and any thread's call is visible. A swap that
calls the C API directly, PyEval_SetTrace, changes only that thread's own
trace pointer and never passes through sys.settrace, so the wrapper does
not see it. The pointer lives on the thread state, and no public API reads
another thread's. PyEval_SetTraceAllThreads, added in 3.12, writes the
same trace into every thread; it does not report what was there, so it can
only overwrite the swap, not reveal it. Reading the pointer means depending
on CPython's internal thread-state layout, which moves between versions,
and this tool does not do that. A line run under such a swap can still be
counted as zero.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from pathlib import Path

import pytest

SCHEMA = "forge-r3-target-hits-v1"
MAX_RECORD_BYTES = 64 * 1024

# sys.settrace is one function for the whole process. Wrapping it is how a
# swap made on another thread becomes visible, and only one wrapper can be in
# place at a time.
_SETTRACE_LOCK = threading.Lock()


class TargetError(Exception):
    """The target or the record location does not meet the profile."""


def _resolve_target(root: Path, file_arg: str, line: int) -> tuple[Path, int]:
    if line < 1:
        raise TargetError("target line must be a positive integer")
    candidate = Path(file_arg)
    target = (root / candidate if not candidate.is_absolute() else candidate).resolve()
    root = root.resolve()
    if target != root and root not in target.parents:
        raise TargetError("target file must live under the given root")
    if not target.is_file():
        raise TargetError("target file does not exist")
    with open(target, "rb") as handle:
        total = sum(1 for _ in handle)
    if line > total:
        raise TargetError("target line is past the end of the file")
    return target, line


def _outside_output(root: Path, output: Path) -> Path:
    root = root.resolve()
    path = output if output.is_absolute() else (Path.cwd() / output)
    path = path.resolve()
    if path == root or root in path.parents:
        raise TargetError("record must be written outside the checkout")
    return path


class LineHits:
    """Count executions of one file line, per node, across threads.

    A thread keeps the trace function it started with. Each call allocates a
    fresh token and the trace carries that token, so a callback from an earlier
    call cannot count again when the same node runs a second time. Events
    arriving after their own call has finished are dropped.
    """

    def __init__(self, target: Path, line: int) -> None:
        self.target = str(target)
        self.line = line
        self.lock = threading.Lock()
        self.counts: dict[str, int] = {}
        self.active: object | None = None

    def _count(self, nodeid: str, token: object) -> None:
        with self.lock:
            if self.active is not token:
                return
            self.counts[nodeid] = self.counts.get(nodeid, 0) + 1

    def _line_scope(self, nodeid: str, token: object):
        def trace(frame, event, arg):
            if event == "line" and frame.f_lineno == self.line:
                self._count(nodeid, token)
            return trace

        return trace

    def _file_scope(self, nodeid: str, token: object):
        line_scope = self._line_scope(nodeid, token)

        def trace(frame, event, arg):
            if frame.f_code.co_filename == self.target:
                return line_scope
            return None

        return trace

    def begin(self, nodeid: str) -> object:
        if sys.gettrace() is not None or threading.gettrace() is not None:
            # Replacing a tracer that is already installed would count under
            # someone else's trace and then clear it on the way out.
            raise TargetError("another trace function is installed")
        token = object()
        with self.lock:
            self.active = token
            self.counts.setdefault(nodeid, 0)
        scope = self._file_scope(nodeid, token)
        self._installed = scope
        self._arm_settrace()
        threading.settrace(scope)
        sys.settrace(scope)
        return token

    def _arm_settrace(self) -> None:
        """Wrap the process-wide settrace so a swap on any thread is visible."""
        _SETTRACE_LOCK.acquire()
        real = sys.settrace
        self._real_settrace = real
        # A list so the closure and end() share one flag. A bool would be
        # copied into the closure and end() could not switch it off. It is
        # per wrapper: the next begin() builds a new one, so a wrapper kept
        # from an earlier call cannot be switched back on.
        live = [True]

        def watching(trace, real=real, live=live):
            # Only while this call is running. None counts: our own cleanup
            # runs after the wrapper is gone, so a None seen here came from
            # the code under observation.
            if live[0] and trace is not self._installed:
                self.displaced = True
            return real(trace)

        self._watching = watching
        self._watching_live = live
        sys.settrace = watching

    def _disarm_settrace(self) -> None:
        real = getattr(self, "_real_settrace", None)
        if real is None:
            return
        # Only take the setter back if it is still ours. Something that
        # replaced the setter itself keeps its replacement.
        if sys.settrace is getattr(self, "_watching", None):
            sys.settrace = real
        _SETTRACE_LOCK.release()

    def _release(self) -> None:
        real = getattr(self, "_real_settrace", None)
        self._disarm_settrace()
        installed = getattr(self, "_installed", None)
        if installed is not None and sys.gettrace() is installed:
            # Clear through the setter captured at the start, not whatever is
            # installed now. A replacement that raises would otherwise escape
            # before the refusal is recorded.
            (real or sys.settrace)(None)
        if installed is not None and threading.gettrace() is installed:
            threading.settrace(None)
        self._real_settrace = None

    def end(self, token: object) -> None:
        # Stop the wrapper before reading the trace, so its own bookkeeping
        # cannot mark the call it is finishing.
        live = getattr(self, "_watching_live", None)
        if live is not None:
            live[0] = False
        installed = getattr(self, "_installed", None)
        if installed is not None and (
            sys.gettrace() is not installed or threading.gettrace() is not installed
        ):
            # The trace was swapped out while the call ran, so the count covers
            # only the stretch before the swap. Drop it rather than report it.
            self.displaced = True
        if sys.settrace is not getattr(self, "_watching", None):
            # The setter itself was replaced. Swaps made through the new setter
            # never reached the wrapper, so the observation is incomplete.
            self.displaced = True
        self._release()
        with self.lock:
            if self.active is token:
                self.active = None

    def close(self) -> None:
        self._release()
        with self.lock:
            self.active = None


class Collector:
    """pytest plugin that brackets each node's call phase with the counter."""

    def __init__(self, hits: LineHits) -> None:
        self.hits = hits
        self.collected: list[str] = []
        self.exit_status: int | None = None
        self.refused: str | None = None

    def pytest_collection_finish(self, session) -> None:
        self.collected = [item.nodeid for item in session.items]

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(self, item):
        try:
            token = self.hits.begin(item.nodeid)
        except TargetError as exc:
            self.refused = str(exc)
            raise
        try:
            return (yield)
        finally:
            self.hits.end(token)
            if getattr(self.hits, "displaced", False):
                self.refused = "the trace function changed during the call"

    def pytest_sessionfinish(self, session, exitstatus) -> None:
        self.hits.close()
        self.exit_status = int(exitstatus)


def _record(root: Path, target: Path, line: int, collector: Collector) -> dict:
    hits = collector.hits
    return {
        "schema": SCHEMA,
        "target": {
            "path": str(target.relative_to(root.resolve())),
            "line": line,
        },
        "collected": collector.collected,
        "hits": {node: hits.counts.get(node, 0) for node in collector.collected},
        "pytest_exit": collector.exit_status,
    }


def run(root: Path, target: Path, line: int, output: Path, args: list[str]) -> int:
    if args and args[0] == "--":
        args = args[1:]
    hits = LineHits(target, line)
    collector = Collector(hits)
    cwd = Path.cwd()
    os.chdir(root)
    try:
        status = int(pytest.main([*args, "-p", "no:cacheprovider"], plugins=[collector]))
    finally:
        os.chdir(cwd)
        hits.close()
    if collector.refused is not None:
        raise TargetError(collector.refused)
    data = json.dumps(_record(root, target, line, collector), indent=2, sort_keys=True) + "\n"
    if len(data.encode("utf-8")) > MAX_RECORD_BYTES:
        raise TargetError("record exceeds size limit")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(data, encoding="utf-8")
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--file", required=True)
    parser.add_argument("--line", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        target, line = _resolve_target(args.root, args.file, args.line)
        output = _outside_output(args.root, args.output)
        return run(args.root.resolve(), target, line, output, args.pytest_args)
    except (OSError, TargetError) as exc:
        print(f"target refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
