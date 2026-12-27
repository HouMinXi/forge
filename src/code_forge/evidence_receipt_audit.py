# SPDX-License-Identifier: Apache-2.0
"""Inspect a supplied offline evidence packet. Never a review or credit grant.

The input is a record, not a trusted transport journal. Optional explicit
local snapshot checks authenticate only the declared source ranges against
the caller-specified tree. No discovery, request sending, or round updates.
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import signal
import stat
import tempfile
import time
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .evidence_accounting import RoundObservation, SlotObservation, audit_round
from .evidence_binding import bind
from .frozen_source import FrozenSource, FrozenText, SourceSpan
from .numbered_response import (
    CompletionReceipt,
    ResponseContractError,
    ResponseLimits,
    _check_depth,
    _reject_constant,
    _unique_object,
    parse_numbered_response,
)
from .visible_evidence import RegisteredEvidence, verify_body

MAX_PACKET = 2 * 1024 * 1024
MAX_REGISTRATIONS = 256
LIMITS = ResponseLimits(512 * 1024, 32, 256, 32, 256)

_RECORD_SCHEMAS: dict[type, dict[str, type | None]] = {
    SourceSpan: {
        "repo_scope": str,
        "tree_oid": str,
        "blob_oid": str,
        "path": str,
        "start_line": int,
        "end_line": int,
        "source_digest": str,
        "side": str,
    },
    CompletionReceipt: {
        "physical_send_id": str,
        "response_send_id": str,
        "response_sha256": str,
        "request_body_digest": str,
        "http_complete": bool,
        "choice_index": int,
        "expected_choice_index": int,
        "finish_reason": str,
        "refused_or_filtered": bool,
        "tool_call": bool,
        "streaming": bool,
        "done_frame": bool,
        "stop_sequence_configured": bool,
        "verified_transport": bool,
    },
    SlotObservation: {
        "index": int,
        "original_sha256": str,
        "disposition": str,
        "independent_disposition_verified": bool,
    },
    RoundObservation: {
        "round_id": str,
        "physical_send_id": str,
        "request_sha256": str,
        "response_sha256": str,
        "root_fields_sha256": str,
        "original_root_coverage_passed": bool,
        "other_native_gates_passed": bool,
        "clean_before": int,
        "clean_after": int,
        "slots": None,
        "incomplete": bool,
    },
}


def _object(value: Any, keys: set[str]) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise ValueError("incorrect object fields")
    return value


def _typed_record(cls, value: Any, *, overrides=None):
    """Validate flat records against the explicit packet field schema."""
    schema = _RECORD_SCHEMAS.get(cls)
    if schema is None:
        raise ValueError("unsupported record type")
    data = _object(value, set(schema))
    overrides = {} if overrides is None else overrides
    if not set(overrides) <= set(schema):
        raise ValueError("unsupported record override")
    for name, typ in schema.items():
        if name in overrides:
            continue
        if typ is None:
            raise ValueError("unsupported record field")
        if type(data[name]) is not typ:
            raise ValueError("incorrect record field type")
    return cls(**(data | overrides))


def _array(value: Any, limit: int) -> list[Any]:
    if type(value) is not list or len(value) > limit:
        raise ValueError("invalid or oversized array")
    return value


def _text(value: Any) -> str:
    if type(value) is not str:
        raise ValueError("expected string")
    return value


@dataclass(frozen=True, slots=True)
class LocalSnapshot:
    repo: Path
    tree: str
    scope: str


def inspect_packet(data: bytes, *, snapshot: LocalSnapshot | None = None) -> dict[str, Any]:
    if len(data) > MAX_PACKET:
        raise ValueError("packet too large")
    text = data.decode("utf-8", errors="strict")
    _check_depth(text, 64)
    packet = _object(
        json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant),
        {
            "schema",
            "namespace",
            "request_body",
            "response_body",
            "registrations",
            "groups",
            "completion",
            "observation",
        },
    )
    if packet["schema"] != "forge.offline-evidence-record.v1":
        raise ValueError("unsupported schema")
    request = _text(packet["request_body"]).encode()
    response = _text(packet["response_body"]).encode()
    _check_depth(request.decode(), 64)
    namespace = _text(packet["namespace"])
    # The packet cannot nominate a repository or trusted tree. Snapshot
    # selection is exclusively an explicit local caller argument.
    reader = (
        FrozenSource(
            snapshot.repo,
            snapshot.scope,
            snapshot.tree,
            blob_limit=MAX_PACKET,
            cache_limit=4 * MAX_PACKET,
            git_timeout=2,
        )
        if snapshot is not None
        else None
    )
    registrations = []
    by_ref: dict[str, SourceSpan] = {}
    for value in _array(packet["registrations"], MAX_REGISTRATIONS):
        item = _object(value, {"ref", "span", "source_text", "message_index", "content_index", "role"})
        span = _typed_record(SourceSpan, item["span"])
        raw = _text(item["source_text"]).encode()
        ref = _text(item["ref"])
        if ref in by_ref or span.start_line < 1 or span.end_line < span.start_line:
            raise ValueError("invalid recorded span or duplicate reference")
        source = FrozenText(span, raw, 0, len(raw))
        if reader is not None:
            source = reader.recover(span)
            if source.raw != raw:
                raise ValueError("recorded raw bytes differ from explicit frozen source")
        by_ref[ref] = span
        registrations.append(
            RegisteredEvidence(
                ref,
                source,
                item["message_index"],
                item["content_index"],
                _text(item["role"]),
            )
        )
    groups = []
    for value in _array(packet["groups"], MAX_REGISTRATIONS):
        group = _object(value, {"key", "refs"})
        refs = _array(group["refs"], MAX_REGISTRATIONS)
        groups.append((_text(group["key"]), frozenset(by_ref[_text(ref)] for ref in refs)))
    manifest = verify_body(
        request,
        namespace,
        tuple(registrations),
        body_limit=MAX_PACKET,
        required_groups=tuple(groups),
    )
    completion = _typed_record(CompletionReceipt, packet["completion"])
    record_data = packet["observation"]
    if type(record_data) is not dict:
        raise ValueError("invalid observation")
    slots = []
    for value in _array(record_data.get("slots"), LIMITS.candidate_count):
        slot = _object(
            value, {"index", "original_sha256", "disposition", "independent_disposition_verified"}
        )
        slots.append(
            _typed_record(SlotObservation, slot, overrides={"disposition": _text(slot["disposition"])})
        )
    observed = _typed_record(RoundObservation, record_data, overrides={"slots": tuple(slots)})
    protocol_complete = True
    try:
        envelope = parse_numbered_response(response, completion, LIMITS)
    except ResponseContractError:
        protocol_complete = False
        envelope = None
    batch = bind(envelope, manifest) if envelope is not None else None
    result = audit_round(envelope, batch, observed)
    origin_issues = []
    response_digest = hashlib.sha256(response).hexdigest()
    if (
        completion.request_body_digest != manifest.body_digest
        or observed.request_sha256 != manifest.body_digest
        or completion.response_sha256 != response_digest
        or observed.response_sha256 != response_digest
        or not completion.physical_send_id
        or completion.physical_send_id != completion.response_send_id
        or observed.physical_send_id != completion.physical_send_id
    ):
        origin_issues.append("recorded origin mismatch")
    audit = asdict(result)
    audit["issues"] = tuple(dict.fromkeys((*result.issues, *origin_issues)))
    consistency = "inconsistent" if origin_issues else result.consistency
    return {
        "kind": "offline-evidence-record-audit",
        "current_run_credit": False,
        "source_identity_authenticated": reader is not None and bool(registrations),
        "source_verification": (
            "explicit_local_tree_verified"
            if reader is not None and registrations
            else "empty_registration"
            if reader is not None
            else "not_requested"
        ),
        "transport_authenticated": False,
        "semantic_review_performed": False,
        "protocol_complete_as_recorded": protocol_complete,
        "record_consistent": None if consistency == "indeterminate" else consistency == "consistent",
        "record_consistency": consistency,
        "audit": audit,
    }


DEFAULT_TIMEOUT_MS = 10_000
MAX_TIMEOUT_MS = 60_000
MAX_RESULT = 256 * 1024


def _read_packet(packet: Path) -> bytes:
    # Open nonblocking and check the opened descriptor, not a stale pathname
    # check. The worker is the only process that reads the supplied file.
    fd = os.open(packet, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("regular record file required")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            return stream.read(MAX_PACKET + 1)
    finally:
        if fd >= 0:
            os.close(fd)


def _inspect_worker(packet: Path, output, snapshot: LocalSnapshot | None) -> None:
    """Single-use local worker. No external communication or review state."""
    try:
        # Own process group so the supervisor also stops local Git children.
        os.setsid()
        data = _read_packet(packet)
        result = inspect_packet(data) if snapshot is None else inspect_packet(data, snapshot=snapshot)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return
    encoded = json.dumps(result, sort_keys=True).encode()
    if len(encoded) <= MAX_RESULT:
        output.write(encoded)
        output.flush()


def _stop_worker(worker) -> None:
    try:
        # Never signal a reaped PID: once join() has collected the worker, the
        # number can be reused by an unrelated process group. While the worker
        # is alive (or still an unreaped zombie), its group id cannot be reused.
        if worker.pid is None or not worker.is_alive():
            return
        if os.getpgid(worker.pid) == worker.pid:
            os.killpg(worker.pid, signal.SIGKILL)
        else:
            worker.kill()
    except (ProcessLookupError, PermissionError):
        pass


def _timeout_result(*, started: float, timeout_ms: int, worker_reaped: bool) -> str:
    return json.dumps(
        {
            "kind": "offline-evidence-record-audit",
            "current_run_credit": False,
            "record_consistent": None,
            "record_consistency": "indeterminate",
            "processing_complete": False,
            "processing_timeout": True,
            "worker_reaped": worker_reaped,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "timeout_ms": timeout_ms,
        },
        sort_keys=True,
    )


def run(
    packet: Path,
    *,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    snapshot: LocalSnapshot | None = None,
) -> int:
    """Supervise the offline inspection, including reading and parsing.

    The POSIX fork worker inherits the already selected package and never
    imports a different installation. No unconstrained in-process fallback.
    """
    if (
        type(timeout_ms) is not int
        or not 1 <= timeout_ms <= MAX_TIMEOUT_MS
        or "fork" not in multiprocessing.get_all_start_methods()
    ):
        print("code-forge: offline audit deadline unavailable or invalid", file=sys.stderr)
        return 2
    started = time.monotonic()
    deadline = started + timeout_ms / 1000.0
    # Use a temporary regular file rather than a pipe whose writer could block
    # before the supervisor can join. Only bounded worker output is read.
    try:
        output_file = tempfile.TemporaryFile(mode="w+b")
    except OSError:
        print("code-forge: offline audit temporary result unavailable", file=sys.stderr)
        return 2
    with output_file as output:
        worker = multiprocessing.get_context("fork").Process(
            target=_inspect_worker, args=(packet, output, snapshot), daemon=True
        )
        try:
            worker.start()
        except (OSError, RuntimeError, AssertionError):
            print("code-forge: offline audit worker not started", file=sys.stderr)
            return 2
        try:
            worker.join(max(0.0, deadline - time.monotonic()))
            if worker.is_alive() or time.monotonic() >= deadline:
                _stop_worker(worker)
                worker.join(1.0)
                print(
                    _timeout_result(
                        started=started,
                        timeout_ms=timeout_ms,
                        worker_reaped=not worker.is_alive(),
                    )
                )
                return 6
            if worker.exitcode != 0:
                print("code-forge: offline evidence worker failed", file=sys.stderr)
                return 2
            output.seek(0)
            raw = output.read(MAX_RESULT + 1)
            if not raw or len(raw) > MAX_RESULT:
                print("code-forge: offline evidence packet invalid", file=sys.stderr)
                return 2
            result = json.loads(raw)
            if time.monotonic() >= deadline:
                print(
                    _timeout_result(
                        started=started,
                        timeout_ms=timeout_ms,
                        worker_reaped=True,
                    )
                )
                return 6
            print(json.dumps(result, sort_keys=True))
            # Neither consistent nor indeterminate records confer review
            # credit; only contradicted records take the mismatch exit.
            return 1 if result["record_consistent"] is False else 3
        finally:
            _stop_worker(worker)
            if worker.is_alive():
                worker.join(1.0)
            if not worker.is_alive():
                worker.close()
