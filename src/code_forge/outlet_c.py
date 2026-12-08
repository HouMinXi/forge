# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Outlet C (subagent) orchestrator.

Routes subagent review through the same StateMachine that Outlet A uses,
ensuring identical receipt writing and cycle-counting behavior.
Reviewer-provided code_excerpts flow: reviewer JSON -> l1_provider
4-tuple -> machine.py -> receipt.py -> verify.py.
"""

from __future__ import annotations

import logging
import math
import os
import re
from pathlib import Path
from typing import Callable

from .autofix import StubAutoFixer
from .baseline import ResolvedReview
from .disposition import Disposition
from .factories import _L1Call, _snapshot_raw_response
from .falsify import Falsifier
from .llm_invoke import LLMInvokeError, Usage, _sum_usage
from .invocation_review import strict_failure
from .machine import StateMachine
from .reviewer_json import (
    ExcerptEvidenceError,
    MissingExcerptEvidenceError,
    _requires_l1_excerpts,
    require_l1_excerpt_evidence,
    validate_reviewer_json,
    _collect_excerpts,
    _dedup_by_fingerprint,
    _json_to_state_findings,
)
from .state import Mode, StateFinding, Verdict, _PASS_NAMES

log = logging.getLogger(__name__)

_DEFAULT_CHUNK_THRESHOLD_KB = 100


def _read_chunk_threshold_kb() -> int:
    """Read FORGE_DIFF_CHUNK_THRESHOLD_KB from env.

    Returns default (100) if unset. Returns -1 (always-chunk) if
    non-positive. Logs warning and returns default if non-numeric.
    """
    raw = os.environ.get("FORGE_DIFF_CHUNK_THRESHOLD_KB")
    if raw is None:
        return _DEFAULT_CHUNK_THRESHOLD_KB
    try:
        val = int(raw)
        return val
    except ValueError:
        log.warning(
            "non-numeric FORGE_DIFF_CHUNK_THRESHOLD_KB=%r, falling back to default %d",
            raw,
            _DEFAULT_CHUNK_THRESHOLD_KB,
        )
        return _DEFAULT_CHUNK_THRESHOLD_KB


def _split_diff_by_file(diff: str) -> list[str]:
    """Split a unified diff into per-file chunks.

    Uses findall (not split) to preserve the 'diff --git' header in
    each chunk. Falls back to '--- a/' / '+++ b/' pairs for non-git
    diffs. Skips chunks with no hunk headers (binary files, pure
    renames). Returns empty list on parse failure (caller falls
    through to un-chunked path).
    """
    if not diff or not diff.strip():
        return []
    # Primary: git-style diff headers.
    chunks = re.findall(
        r"diff --git .+?(?=diff --git |\Z)",
        diff,
        re.DOTALL,
    )
    if chunks:
        return [c for c in chunks if "@@" in c]
    # Fallback: unified diff without git headers.
    chunks = re.findall(
        r"(?:^|\n)--- .+?\n\+\+\+ .+?(?=(?:\n)--- |\Z)",
        diff,
        re.DOTALL,
    )
    if chunks:
        return [c for c in chunks if "@@" in c]
    return []


class _SpawnedReview(str):
    """Existing reply text with host-only invocation accounting."""

    def __new__(cls, text: str, usage: Usage, duration_s: float):
        reply = super().__new__(cls, text)
        reply.usage = usage
        reply.duration_s = duration_s
        return reply


def _observed_duration(value: object) -> float | None:
    """Only plain, finite elapsed times can enter accounting."""
    if type(value) not in (int, float):
        return None
    try:
        duration = float(value)
    except OverflowError:
        return None
    return duration if math.isfinite(duration) and duration >= 0.0 else None


def _record_pass_usage(
    call: _L1Call | None,
    pass_name: str,
    chunk: int,
    usage: Usage | None,
    duration_s: float | None,
) -> Usage:
    observed = usage if usage is not None else Usage(known_fields=frozenset())
    if call is not None and call.pass_usage is not None:
        known = observed.known_fields
        call.pass_usage.append(
            {
                "pass_name": pass_name,
                "chunk": chunk,
                "input": observed.input_tokens if "input_tokens" in known else None,
                "output": observed.output_tokens if "output_tokens" in known else None,
                "cached": observed.cached_input_tokens if "cached_input_tokens" in known else None,
                "duration_s": duration_s,
                "available": {"input_tokens", "output_tokens", "cached_input_tokens"} <= known,
            }
        )
    return observed


def _run_chunk(
    chunk_diff: str,
    spawn_fn: Callable[[str, str], str],
    pass_names: tuple[str, ...],
    *,
    attempted: list[dict] | None = None,
    rejection_state: _L1Call | None = None,
    chunk: int = 1,
    audit_round=None,
) -> tuple[list[StateFinding], list[dict], Usage, float]:
    """Run all passes on one diff chunk.

    Returns (findings, excerpts, usage, duration). On spawn/schema
    failure for a pass, appends an INFRA finding and continues to
    the next pass (same behavior as the original loop). When the
    caller passes an `attempted` list, schema-failed parseable
    payloads are appended to it as audit artifacts; the excerpts
    list itself only carries accepted evidence. None means the
    caller did not request audit collection.
    """
    findings: list[StateFinding] = []
    all_excerpts: list[dict] = []
    total_usage = Usage()
    total_duration = 0.0
    for pass_name in pass_names:
        raw = ""
        scope = None
        try:
            if audit_round is None:
                raw = spawn_fn(pass_name, chunk_diff)
            else:
                scope = audit_round.chunk_scope(pass_name, chunk, chunk_diff)
                raw = spawn_fn(pass_name, chunk_diff, host_audit=scope)
        except Exception as e:  # noqa: BLE001 - ordinary spawn failure becomes an INFRA finding
            if audit_round is not None and (isinstance(e, MemoryError) or strict_failure(scope, e)):
                raise
            findings.append(
                StateFinding(
                    id="l1-%s-spawn-fail" % pass_name,
                    fingerprint="spawn-fail-%s" % pass_name,
                    source="INFRA",
                    disposition=Disposition.CONFIRMED,
                    file="<spawn>",
                    line_range=[0, 0],
                    description="spawn failed: %s" % e,
                )
            )
            from .state import record_provider_failure

            record_provider_failure(findings[-1], e)
            if rejection_state is not None:
                rejection_state.acquisition_failures.append(findings[-1])
            usage = e.observed_usage if isinstance(e, LLMInvokeError) else None
            duration = _observed_duration(e.duration_s) if isinstance(e, LLMInvokeError) else None
            observed = _record_pass_usage(rejection_state, pass_name, chunk, usage, duration)
            total_usage = _sum_usage(total_usage, observed)
            total_duration += duration if duration is not None else 0.0
            continue
        if isinstance(raw, _SpawnedReview):
            duration = _observed_duration(raw.duration_s)
            usage = raw.usage
            raw = str(raw)  # Keep the old JSON/evidence contract byte-for-byte.
        else:
            duration = None
            usage = None  # Older text-only spawn callbacks have no usage telemetry.
        observed = _record_pass_usage(rejection_state, pass_name, chunk, usage, duration)
        total_usage = _sum_usage(total_usage, observed)
        total_duration += duration if duration is not None else 0.0
        # C3 rule 2a: one received response, counted before validation.
        if rejection_state is not None:
            rejection_state.record_reviewer_response(pass_name)
        original_exact_dict = type(raw) is dict
        raw_snapshot = _snapshot_raw_response(raw)
        try:
            validated = validate_reviewer_json(raw)
            require_l1_excerpt_evidence(validated, chunk_diff)
            findings.extend(
                # Outlet C spawns a subprocess per pass and never holds a
                # BackendConfig, so it names the outlet rather than
                # inventing a model.
                _json_to_state_findings(
                    validated,
                    pass_name,
                    backend="subagent",
                ),
            )
            all_excerpts.extend(_collect_excerpts(validated, pass_name=pass_name))
        except ValueError as e:
            if not isinstance(e, ExcerptEvidenceError):
                findings.append(
                    StateFinding(
                        id=f"l1-{pass_name}-schema-fail",
                        fingerprint=f"schema-fail-{pass_name}",
                        source="INFRA",
                        disposition=Disposition.CONFIRMED,
                        file="<schema-validation>",
                        line_range=[0, 0],
                        description=f"schema validation failed: {e}",
                    )
                )
            from .factories import _assess_raw_response

            raw_data, parsed_dict_seen = _assess_raw_response(raw_snapshot)
            missing_exempt = isinstance(e, MissingExcerptEvidenceError) and not _requires_l1_excerpts(
                chunk_diff
            )
            if (
                attempted is not None
                and rejection_state is not None
                and not missing_exempt
                and raw_data is None
                and (original_exact_dict or parsed_dict_seen)
            ):
                rejection_state.unavailable_rejected_passes.add(pass_name)
            if raw_data is not None:
                if attempted is not None and not missing_exempt:
                    attempted_item = dict(raw_data)
                    attempted_item["pass_name"] = pass_name
                    attempted.append(attempted_item)
                    if rejection_state is not None:
                        rejection_state.record_excerpt_rejection(
                            e, pass_name, attempted_item, diff_text=chunk_diff
                        )
                # Same split as the other two legs: a candidate whose
                # evidence was rejected still survives as audit data
                # rather than vanishing with the excerpt.
                if isinstance(raw_data, dict) and isinstance(raw_data.get("findings"), list):
                    for sf in _json_to_state_findings(
                        raw_data,
                        pass_name,
                        backend="subagent",
                    ):
                        sf.source = "UNTRUSTED"
                        sf.id = f"l1-{pass_name}-untrusted-{sf.fingerprint}"
                        findings.append(sf)
    return (findings, all_excerpts, total_usage, total_duration)


ReviewerSpawnFn = Callable[[str, str], str]


def run_outlet_c(
    resolved_review: ResolvedReview,
    source_hash: str,
    cwd: Path,
    spawn_fn: ReviewerSpawnFn,
    falsifier: "Falsifier | None" = None,
    max_total_rounds: int = 20,
    clean_round_threshold: int = 3,
    registry: "dict | None" = None,
    backend: "object | None" = None,
    advisory_runners: "list | None" = None,
    engine: str = "auto",
    context_rows: "list | None" = None,
    *,
    invocation_audit=None,
    l2_runner: Callable | None = None,
    test_config_root: Path | None = None,
) -> Verdict:
    """Run Outlet C through StateMachine with reviewer excerpt passthrough.

    `context_rows` are the gathered context-source facts (graph triage,
    removed-symbol readers) the main-line falsifier also sees; the
    fallback falsifier built here must not be the one production judge
    that reviews blind."""
    if registry is None:
        registry = {}
    if advisory_runners is None:
        advisory_runners = []
    if falsifier is None:
        from .factories import build_falsifier

        falsifier = build_falsifier(
            engine,
            backend=backend,
            diff_text=resolved_review.git_diff,
            context_rows=context_rows,
        )

    def _l1_body(call, audit_round=None) -> tuple[list[StateFinding], list[dict], Usage, float]:
        diff = resolved_review.git_diff or ""
        threshold_kb = _read_chunk_threshold_kb()
        diff_kb = len(diff.encode("utf-8")) / 1024

        attempted: list[dict] = []
        call.attempted_excerpts = attempted
        call.pass_usage = []

        if threshold_kb > 0 and diff_kb <= threshold_kb:
            # Under threshold: single chunk (original behavior).
            result = _run_chunk(
                diff,
                spawn_fn,
                _PASS_NAMES,
                attempted=attempted,
                rejection_state=call,
                audit_round=audit_round,
            )
            return result

        # Over threshold: chunk by file.
        chunks = _split_diff_by_file(diff)
        if not chunks:
            # Parse failure or binary-only diff: fall through to
            # un-chunked path to avoid silent zero-findings.
            log.warning(
                "chunking parse produced 0 chunks from %.1fKB diff, falling through to un-chunked path",
                diff_kb,
            )
            result = _run_chunk(
                diff,
                spawn_fn,
                _PASS_NAMES,
                attempted=attempted,
                rejection_state=call,
                audit_round=audit_round,
            )
            return result

        all_findings: list[StateFinding] = []
        all_excerpts: list[dict] = []
        total_usage = Usage()
        total_duration = 0.0
        for chunk_index, chunk in enumerate(chunks, start=1):
            c_findings, c_excerpts, c_usage, c_dur = _run_chunk(
                chunk,
                spawn_fn,
                _PASS_NAMES,
                attempted=attempted,
                rejection_state=call,
                audit_round=audit_round,
                chunk=chunk_index,
            )
            all_findings.extend(c_findings)
            all_excerpts.extend(c_excerpts)
            total_usage = _sum_usage(total_usage, c_usage)
            total_duration += c_dur

        # Dedup by fingerprint (shared first-in-wins helper, same fold
        # semantics as every factories.py L1 site).
        deduped = _dedup_by_fingerprint(all_findings)
        return (deduped, all_excerpts, total_usage, total_duration)

    sm = StateMachine(
        mode=Mode.LOCAL,
        falsifier=falsifier,
        autofixer=StubAutoFixer(),
        revert_fn=lambda f: None,
        resolved_review=resolved_review,
        source_hash=source_hash,
        baseline_spec_repr="outlet-c",
        cwd=cwd,
        registry=registry,
        l1_provider=_L1Call(_l1_body, audited_body=_l1_body if invocation_audit is not None else None),
        **({"invocation_audit": invocation_audit} if invocation_audit is not None else {}),
        advisory_runners=advisory_runners,
        test_config_root=test_config_root,
        **({"l2_runner": l2_runner} if l2_runner is not None else {}),
        max_total_rounds=max_total_rounds,
        clean_round_threshold=clean_round_threshold,
    )
    return sm.run()
