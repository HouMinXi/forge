# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""L1 semantic adjudication; no dependency on StateMachine or receipt publication.

The coordinator passes the admitted candidate sequence and explicit diagnostic
sinks. Findings retain object identity; diagnostics are recorded even if a
later exception aborts the batch. This is not a speculative dispatch path.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import threading
import time

from . import progress
from .disposition import Disposition
from .falsify import Falsifier
from .llm_invoke import FalsifyProtocolError, InvalidJSONResponseError, LLMInvokeError, SendDeadlineError
from .state import StateFinding
from .review_send_admission import capture_admission, run_with_admission


@dataclass(frozen=True)
class AdjudicationBatch:
    findings: list[StateFinding]
    infra_failures: list[str]
    evidence_incomplete: list[str]


def adjudicate_candidates(
    candidates: list[StateFinding],
    falsifier: Falsifier,
    *,
    review_diff: str | None,
    cwd: Path,
    workers: int,
    audit_round=None,
    protocol_findings: list[StateFinding],
    failed_findings: list[StateFinding],
    infra_errors: list[str],
    verdict_override=None,
    context_blocked_ids=frozenset(),
) -> AdjudicationBatch:
    """Adjudicate a frozen, ordered admission batch; leave convergence to the caller."""
    l1_findings: list[StateFinding] = []
    falsify_infra_failures: list[str] = []
    evidence_incomplete: list[str] = []
    total = len(candidates)
    # Trusted host settlement may mark required-context gaps before any
    # worker or audit scope is allocated. Freeze the association for workers.
    context_blocked_ids = frozenset(context_blocked_ids)
    # Candidates are independent (one finding in, one verdict out),
    # and each real falsify call is ~60 s of model time, so they run
    # on a small pool. map() keeps input order; the per-candidate
    # bookkeeping is serialised under _lock. FORGE_FALSIFY_WORKERS=1
    # restores the serial loop, and _falsify_workers forces 1 for
    # CLI backends (module-global _active_proc in llm_invoke).
    #
    # Thread-safety preconditions for anything added inside _one:
    # progress.emit holds its own lock (progress.py:66); the
    # falsifier must be reentrant (RealFalsifier holds only the
    # backend config; llm_invoke's API path keeps no shared state);
    # every write to shared diagnostic lists goes under _lock.
    _lock = threading.Lock()
    finding_diff_context = None

    def _one(item):
        nonlocal finding_diff_context
        i, f, audit_scope = item
        if f.id in context_blocked_ids:
            return f
        if f.source in ("INFRA", "UNTRUSTED"):
            # INFRA: an infra failure, not a code defect to falsify.
            # UNTRUSTED candidates still need disposition, but their
            # evidence failed validation and cannot support semantic
            # falsification. Receipt metadata shares this source.
            return f
        progress.emit("falsify %d/%d: %s:%s (%s)" % (i, total, f.file, f.line_range, f.fingerprint))
        t_falsify = time.monotonic()
        try:
            returned = (
                verdict_override(f)
                if verdict_override is not None
                else falsifier.falsify(
                    f, **({"host_audit": audit_scope} if audit_scope is not None else {})
                )
            )
            from .verify import _FindingDiffContext, bound_excerpt_disposition, finding_excerpt_binding

            f.disposition = bound_excerpt_disposition(
                returned,
                getattr(f, "excerpt", None),
            )
            if returned is Disposition.CONFIRMED and f.disposition is Disposition.CONFIRMED:
                diff_text, local_path, root = review_diff, f.file, cwd
                scope = getattr(falsifier, "evidence_scope", None)
                if callable(scope):
                    # Cross-repo: bind "label@rev/path" against the
                    # owning repository's own diff and root, label stripped.
                    owned = scope(f)
                    if owned is not None:
                        diff_text, local_path, owned_root = owned
                        root = owned_root or cwd
                diff_context = None
                if total > 1 and type(diff_text) is str and diff_text is review_diff:
                    with _lock:
                        if finding_diff_context is None:
                            finding_diff_context = _FindingDiffContext(diff_text)
                        diff_context = finding_diff_context
                bound = finding_excerpt_binding(
                    diff_text,
                    local_path,
                    f.line_range[0] if f.line_range else 0,
                    f.excerpt,
                    cwd=root,
                    _diff_context=diff_context,
                )
                if bound is False:
                    f.disposition = Disposition.UNCERTAIN
            if returned is Disposition.CONFIRMED and f.disposition is not Disposition.CONFIRMED:
                # Issue #46: the falsifier DID adjudicate CONFIRMED; the
                # host could not bind finding-owned evidence. That is
                # incomplete evidence, not semantic uncertainty and not
                # falsifier infra. Raw verdict is not promoted; it is
                # recorded so CI cannot PASS and verify refuses.
                f.evidence_downgrade = (
                    "falsifier returned CONFIRMED; host downgraded: "
                    "finding-owned excerpt missing or not bound to "
                    f"{f.file}:{f.line_range}"
                )
                with _lock:
                    evidence_incomplete.append(f.fingerprint)
                    infra_errors.append(
                        f"evidence incomplete on {f.fingerprint}: {f.evidence_downgrade}"
                    )
            progress.emit(
                "falsify %d/%d: done %s (%.1fs)"
                % (i, total, f.disposition, time.monotonic() - t_falsify)
            )
        except (FalsifyProtocolError, InvalidJSONResponseError) as exc:
            if audit_scope is not None:
                from .invocation_review import failure_label, strict_failure

                if strict_failure(audit_scope, exc):
                    raise
                diagnostic = failure_label(exc)
            else:
                diagnostic = exc
            # The backend answered, but not in the contract (non-dict,
            # invalid JSON, no verdict key, unknown verdict). Same infra routing as
            # an outage so the convergence guard sees it, but named
            # separately: a dead backend and a model that stopped
            # following the schema are different problems to fix.
            f.disposition = Disposition.UNCERTAIN
            display_failure = "protocol violation"
            if isinstance(exc, InvalidJSONResponseError) and exc.kind == "no_json":
                display_failure = (
                    "review backend replied, but its result is not valid JSON; review incomplete"
                )
                diagnostic = f"{display_failure}: {diagnostic}"
            f.error = f"falsify() protocol violation: {diagnostic}"
            with _lock:
                falsify_infra_failures.append(f.fingerprint)
                protocol_findings.append(f)
                failed_findings.append(f)
                infra_errors.append(f"falsify protocol violation on {f.fingerprint}: {diagnostic}")
            progress.emit(
                "falsify %d/%d: %s (%.1fs)" % (i, total, display_failure, time.monotonic() - t_falsify)
            )
        except LLMInvokeError as exc:
            if audit_scope is not None:
                from .invocation_review import failure_label, strict_failure

                if strict_failure(audit_scope, exc):
                    raise
                diagnostic = failure_label(exc)
            else:
                diagnostic = exc
            # No usable verdict was acquired. Describe the observed
            # cause without changing failure routing or clean credit.
            if exc.is_timeout:
                failure = "backend timed out"
            elif exc.kind == "conn":
                failure = "backend unavailable"
            elif exc.kind == "truncated":
                failure = "response truncated"
            elif exc.kind in ("empty", "bad_body", "sse_body"):
                failure = "unusable response"
            elif exc.kind == "credentials":
                failure = "credential failure"
            else:
                failure = "invocation failed"
            # Keep persisted failure prefixes and round accounting stable.
            # These are observations about a received provider response,
            # not evidence that the Forge runner or connection failed.
            observed_failure = (
                "review backend reached the output limit without answer text; review incomplete"
                if getattr(exc, "reasoning_runaway", False) is True
                else None
            )
            if observed_failure is not None:
                diagnostic = f"{observed_failure}: {diagnostic}"
            f.disposition = Disposition.UNCERTAIN
            f.error = f"falsify() {failure}: {diagnostic}"
            with _lock:
                falsify_infra_failures.append(f.fingerprint)
                failed_findings.append(f)
                infra_errors.append(f"falsify {failure} on {f.fingerprint}: {diagnostic}")
            display_failure = observed_failure or failure
            if audit_scope is not None and isinstance(exc, SendDeadlineError):
                display_failure = "send deadline expired before this attempt entered network I/O"
            progress.emit(
                "falsify %d/%d: %s (%.1fs)" % (i, total, display_failure, time.monotonic() - t_falsify)
            )
        except RuntimeError as exc:
            if audit_scope is not None:
                from .invocation_review import failure_label, strict_failure

                if strict_failure(audit_scope, exc):
                    raise
                diagnostic = failure_label(exc)
            else:
                diagnostic = exc
            f.disposition = Disposition.UNCERTAIN
            f.error = f"falsify() raised: {diagnostic}"
            with _lock:
                falsify_infra_failures.append(f.fingerprint)
                failed_findings.append(f)
                infra_errors.append(f"falsify exception on {f.fingerprint}: {diagnostic}")
            progress.emit("falsify %d/%d: failed (%.1fs)" % (i, total, time.monotonic() - t_falsify))
        except Exception:
            # Close the event pair before re-raising: whatever
            # escapes falsify must not leave the stream looking
            # like the falsify is still running.
            progress.emit("falsify %d/%d: failed (%.1fs)" % (i, total, time.monotonic() - t_falsify))
            raise
        return f

    audited_falsifier = False
    if audit_round is not None:
        from .falsify_real import RealFalsifier

        audited_falsifier = type(falsifier) is RealFalsifier

    # Freeze every eligible finding's view before workers can start.
    items = [
        (
            i,
            finding,
            audit_round.falsifier_scope()
            if audit_round is not None
            and audited_falsifier
            and finding.source not in ("INFRA", "UNTRUSTED")
            and finding.id not in context_blocked_ids
            else None,
        )
        for i, finding in enumerate(candidates, 1)
    ]
    # A strict daily group cannot publish any findings after a failed verdict.
    # Don't start speculative siblings, even if the CLI inherited a larger pool.
    if getattr(falsifier, "_strict_single_reply", False) is True:
        for item in items:
            l1_findings.append(_one(item))
            if falsify_infra_failures or evidence_incomplete:
                break
    elif workers <= 1 or total <= 1:
        l1_findings.extend(_one(item) for item in items)
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=workers) as pool:
            # map() re-raises the first exception in input order,
            # which preserves the re-raise arm's semantics.
            binding = capture_admission()
            if binding is None:
                l1_findings.extend(pool.map(_one, items))
            else:
                l1_findings.extend(pool.map(lambda item: run_with_admission(binding, _one, item), items))
    if any(scope is not None and scope.strict_failed for _, _, scope in items):
        from .llm_invoke import AuditPersistenceError

        raise AuditPersistenceError() from None
    return AdjudicationBatch(l1_findings, falsify_infra_failures, evidence_incomplete)
