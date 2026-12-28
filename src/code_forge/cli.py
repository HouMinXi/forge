# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Forge CLI entry point.

Subcommands: review (default), gate-check, mutation-check, e2e-check,
install-hooks, install-skill, verify, detect, resolve-outlet, init.
Bare invocation (no subcommand) routes to review for backward compatibility.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Optional

from . import __version__
from .assertion_outcome import (
    AssertionKind,
    AssertionOutcome,
    AssertionStage,
    AssertionStatus,
)
from .runner import capture_tool_version
from .sarif import build_sarif_log, format_classification_line, format_summary

if TYPE_CHECKING:
    from .backend import BackendConfig
    from .registry import ToolConfig
from .baseline import (
    EmptyBaseline,
    GitRefBaseline,
    SnapshotBaseline,
    resolve_baseline,
    serialize_baseline_spec,
)
from .env_resolver import (
    resolve_falsification_engine,
    resolve_max_fix_attempts,
    resolve_max_total_rounds,
)
from .errors import BaselineResolutionError, CliError, ConventionsConfigError, CoverageConfigError
from .evidence_receipt_audit import DEFAULT_TIMEOUT_MS
from .exit_codes import (
    EXIT_BUSY,
    EXIT_CLI_ERROR,
    EXIT_FAIL,
    EXIT_PASS,
    EXIT_TIMEOUT,
    EXIT_UNRELIABLE,
    verdict_to_exit,
)
from .factories import (
    build_autofixer,
    build_falsifier,
    build_l1_provider,
    build_l2_runner,
    build_e2e_checker,
    build_revert_fn,
)
from .falsify import MAX_FALSIFY_TIMEOUT_S, validate_falsify_timeout_seconds
from .git import git_subprocess_env, is_git_repo, machine_diff_command
from .hold import HoldAborted, run_hold_ui
from .local_assertion_report import (
    clear_local_assertion_report,
    emit_assertion_metrics,
    emit_local_assertion_report,
    format_assertion_summary,
)
from .lock import ForgeLock, ForgeLockBusy
from .machine import StateMachine, TimeoutBreaker
from .mode_resolver import resolve_mode
from .mutation_findings import is_mutation_diagnostic, is_mutation_survivor
from .registry import load_registry
from .review_recovery import L1_CHECKLIST_VERDICTS, L1_RECOVERY_FRESH_REVIEW, L1_RECOVERY_SUPPLEMENT
from .source import compute_source_hash
from .state import Mode, Verdict, load_state as _load_state

log = logging.getLogger(__name__)

MAX_HOLD_CYCLES = 10


def _load_advisories(path: Path) -> list:
    """Load advisory-findings.json if it exists, else empty list."""
    if not path.is_file():
        return []
    try:
        from .advisory import AdvisoryFinding

        data = json.loads(path.read_text(encoding="utf-8"))
        return [AdvisoryFinding(**d) for d in data]
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return []


_INFRA_LINES_MAX = 5
_INFRA_LINE_CHARS = 300
# Files above this are read only up to the cap before windowing; the windows
# themselves stay small. Raised from 50 KiB so a hunk deep inside a long file
# (machine.py is ~280 KiB) still reaches the reviewer as plain source text.
_POST_IMAGE_READ_CAP = 2 * 1024 * 1024


def _infra_state_identity(state_path: Path) -> tuple[int, int, int, int, int]:
    """Snapshot ordinary file identity/content changes, excluding read atime."""
    stat = state_path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _format_infra_lines(final_state: Any, state_path: Path | None = None) -> str:
    """Stderr lines naming why a non-PASS run failed, from ``infra_errors``.

    ``state.infra_errors`` holds the reason for failures that produce no
    finding (no trusted gate, mutation not measured, a crashed runner). It
    was only readable in state.json, so the SARIF and the one-line summary
    showed a bare FAIL with zero findings. PASS stays quiet: its notes are
    advisory. Messages are single-line and bounded. Any truncation adds a
    bounded locator for the loaded state's ``infra_errors`` field, when its
    existing path can be displayed safely and in full.
    """
    if final_state.verdict == Verdict.PASS or not final_state.infra_errors:
        return ""
    errors = [" ".join(str(e).split()) for e in final_state.infra_errors]
    errors = [e for e in errors if e]
    lines = [
        "code-forge: infra: "
        + (e if len(e) <= _INFRA_LINE_CHARS else e[: _INFRA_LINE_CHARS - 3] + "...")
        for e in errors[:_INFRA_LINES_MAX]
    ]
    extra = max(0, len(errors) - _INFRA_LINES_MAX)
    if extra or any(len(e) > _INFRA_LINE_CHARS for e in errors[:_INFRA_LINES_MAX]):
        reason = f"{extra} more" if extra else "truncated"
        locator = "state_path unavailable; field=infra_errors"
        if state_path is not None:
            try:
                resolved = state_path.resolve(strict=True)
                if resolved.is_file():
                    # JSON quoting is reversible and keeps controls, bidi and
                    # other non-ASCII path characters out of terminal output.
                    quoted = json.dumps(str(resolved), ensure_ascii=True)
                    locator = f"state_path={quoted}; field=infra_errors"
            except (OSError, ValueError, RuntimeError):
                # A path can disappear after the emitter reloaded the state.
                # Never invent a default path or print a partial locator.
                pass
        detail = f"({reason}; {locator})"
        if len(detail) > _INFRA_LINE_CHARS:
            detail = f"({reason}; state_path too long to display; field=infra_errors)"
        lines.append("code-forge: infra: " + detail)
    return "\n".join(lines) + "\n" if lines else ""


def _report_v2_downgrade_notice(stderr: str, reason: str, limit: int) -> str:
    """Append bounded public metadata without changing the completed v1 prefix."""
    reasons = {
        "baseline-unusable",
        "snapshot-rejected",
        "baseline-mismatch",
        "projection-failed",
        "v2-global-fallback",
        "v2-preparation-failed",
        "v2-content-mismatch",
        "v2-budget-refused",
        "v2-substrate-mismatch",
        "v2-unavailable",
    }
    label = reason if type(reason) is str and reason in reasons else "v2-unavailable"
    notice = "code-forge: report-v2 unavailable; using unchanged v1 report [%s]\n" % label
    try:
        if len(stderr.encode("utf-8")) + len(notice.encode("utf-8")) <= limit:
            return stderr + notice
    except UnicodeEncodeError:
        pass
    return stderr


def _host_attributed_counts(state: Any, host_attribution: Any) -> dict[str, int] | None:
    """Summarize live, uniquely matched attribution without exposing captures."""
    if state is None or not isinstance(host_attribution, dict):
        return None
    from .host_attributed_view import host_attributed_report

    report = host_attributed_report(
        state,
        captured=list(host_attribution.get("captured") or []),
        booked=list(host_attribution.get("booked") or []),
    )
    return {
        "version": 1,
        "remainingProductPathCount": report["product_count"],
        "attributedInterruptCount": len(report["interrupts"]),
        "attributedReceiptBlockCount": len(report["receipt_blocks"]),
    }


def _load_report_state(state_path: Path, host_attribution: Any) -> tuple[Any, bool]:
    """Reuse the canonical read; attribute only the snapshot this run wrote."""
    expected = host_attribution.get("state_sha256") if isinstance(host_attribution, dict) else None
    if not isinstance(expected, str):
        return _load_state(state_path), False
    from .state import load_state_snapshot

    return load_state_snapshot(state_path, expected_sha256=expected)


def _analysis_paths(raw_paths, resolved, cwd):
    """Keep a trailing slash that Path() stripped before baseline resolution.

    The slash is the only signal that the user named a directory. Compare the
    paths the way baseline resolution spells them, from the checkout root, so
    ./pkg/a.py/ and an absolute path keep the slash too.
    """
    spelled = [str(p) for p in resolved.source_files]
    root = Path(resolved.repo_root)
    wanted = set()
    for raw in raw_paths or []:
        text = str(raw)
        if not text.endswith("/"):
            continue
        absolute = text if os.path.isabs(text) else os.path.join(cwd, text)
        parent, leaf = os.path.split(os.path.normpath(absolute))
        try:
            wanted.add(os.path.relpath(os.path.join(os.path.realpath(parent), leaf), root))
        except (OSError, ValueError):
            continue
    return [p + "/" if p in wanted else p for p in spelled]


def _start_change_analysis(args, resolved, backend, context_text, graph_error, cwd):
    from .change_analysis import AnalysisError, analyse_changes

    try:
        return analyse_changes(
            Path(resolved.repo_root),
            resolved.base_sha,
            resolved.head_sha,
            repository=args.change_analysis,
            backend=backend,
            paths=_analysis_paths(args.paths, resolved, cwd) if args.paths else None,
            context_text=context_text,
            graph_error=graph_error,
        )
    except AnalysisError as exc:
        print(
            "code-forge: change-analysis unavailable: %s; inspect analysis inputs and retry" % exc,
            file=sys.stderr,
        )
        return None


def _emit_host_attributed_view(host_attribution, state_path: Path, *, as_json: bool = False) -> None:
    """Print an optional live view without modifying the review report."""
    counts = None
    if isinstance(host_attribution, dict):
        try:
            state, matches = _load_report_state(state_path, host_attribution)
        except Exception:  # noqa: BLE001 -- The optional LOCAL snapshot read is non-gating.
            if not as_json:
                raise
        else:
            if matches:
                counts = _host_attributed_counts(state, host_attribution)
    if as_json:
        print(
            "code-forge: host-attribution-json " + json.dumps({"hostAttribution": counts}),
            file=sys.stderr,
        )
        return
    if counts is None:
        return
    print(
        "code-forge: host-attributed product=%d interrupts=%d receipt-blocks=%d"
        % (
            counts["remainingProductPathCount"],
            counts["attributedInterruptCount"],
            counts["attributedReceiptBlockCount"],
        ),
        file=sys.stderr,
    )


def _local_review_report_counts(
    state_path: Path, verdict: Verdict, host_attribution: Any
) -> dict[str, int] | None:
    if not isinstance(host_attribution, dict):
        return None
    try:
        state, matches = _load_report_state(state_path, host_attribution)
        if matches and state is not None and state.mode is Mode.LOCAL and state.verdict is verdict:
            return _host_attributed_counts(state, host_attribution)
    except Exception:  # noqa: BLE001 -- An optional attribution read cannot gate a review.
        return None
    return None


def _local_terminal_summary(
    state_path: Path, verdict: Verdict, digest: str | None, host_attribution: Any, receipt_snapshot=None
) -> dict | None:
    """Classify only the saved state of this terminal invocation."""
    from .host_attributed_view import ci_summary_counts
    from .state import load_state_snapshot

    if digest is None or verdict is Verdict.PENDING:
        return None
    try:
        state, matches = load_state_snapshot(state_path, expected_sha256=digest)
        if not matches or state is None or state.mode is not Mode.LOCAL or state.verdict is not verdict:
            return None
        current = host_attribution if isinstance(host_attribution, dict) else None
        summary = ci_summary_counts(
            state,
            captured=list(current.get("captured") or []) if current is not None else None,
            booked=list(current.get("booked") or []) if current is not None else [],
        )
        _add_rerun_checklist(summary, state, receipt_snapshot)
        return summary
    except Exception:  # noqa: BLE001 -- Optional presentation cannot change the verdict.
        return None


def _add_rerun_checklist(summary: dict, state, receipt_snapshot) -> None:
    if state.verdict in L1_CHECKLIST_VERDICTS and receipt_snapshot is not None:
        if checklist := receipt_snapshot.checklist(state):
            summary["l1RerunChecklist"] = checklist


def _emit_review_summary(
    mode: Mode, summary: dict, *, l1_supplement_origin_issued: bool = False
) -> None:
    interrupts = summary["attributedReviewInterruptions"]
    completeness = ""
    if summary.get("recordedReviewCompletion") == "incomplete":
        completeness = " review-incomplete"
        if passes := summary["truncatedL1Passes"]:
            completeness += " truncated-passes=" + ",".join(passes)
            if recovery := summary.get("truncationRecovery"):
                completeness += " truncation-recovery=" + ",".join(
                    f"{name}:{action}" for name, action in recovery.items()
                )
                if "check-output-budget" in recovery.values():
                    completeness += "; reported output limit: check output budget and reasoning settings"
                if "cause-unknown" in recovery.values():
                    completeness += (
                        "; cause unknown: inspect the provider response before changing limits"
                    )
    if checklist := summary.get("l1RerunChecklist"):
        retained = ",".join(checklist["retainedPasses"]) or "none"
        missing = ",".join(f"{name}:{status}" for name, status in checklist["missingPasses"].items())
        unknown = ",".join(checklist["unknownPasses"]) or "none"
        completeness += (
            f" l1-cycle={checklist['cycle']} retained-receipts={retained} "
            f"missing-results={missing} unverified-passes={unknown} selective-rerun=not-authorized"
        )
        if mode is Mode.LOCAL:
            if l1_supplement_origin_issued:
                completeness += (
                    "; the original adjudication cannot be resumed. To fetch an unadjudicated "
                    "candidate only, replace --prepare-l1-supplement with --supplement-l1 ORIGIN "
                    "(use the origin shown above) and keep the other review options"
                )
            else:
                completeness += (
                    "; no single-pass supplement was authorized for this run; "
                    "start a fresh review for a new verdict"
                )
    print(
        f"code-forge: {mode.value} review summary "
        f"confirmed-code={summary['confirmedCodeFindingRecords']} "
        f"interruptions={interrupts if interrupts is not None else 'unknown'} "
        f"independent-evidence-blockers={summary['independentEvidenceBlockerRecords']} "
        f"interruption-only-receipts={summary['interruptionOnlyReceiptRecords']} "
        f"unclassified={summary['unclassifiedRecords']}{completeness}",
        file=sys.stderr,
    )


def _emit_review_report_file(
    path: Path,
    lock_path: Path,
    version: str,
    mode: Mode,
    verdict: Verdict,
    counts: dict[str, int] | None,
    summary: dict | None = None,
) -> None:
    from .local_review_report import publish_review_report_file

    try:
        # The lock file itself is absent here. Do not let the report become
        # stale-lock content that the next review would reclaim.
        if path.resolve() == lock_path.resolve():
            raise FileExistsError("reserved review lock destination")
        publish_review_report_file(path, version, mode, verdict, counts, summary=summary)
    except (OSError, RuntimeError):
        print(
            f"code-forge: {mode.value} JSON report not published; review result unchanged",
            file=sys.stderr,
        )


def _emit_ci_output(
    state_path: Path,
    registry: dict[str, "ToolConfig"],
    post_emit_hook: Optional[Callable[[], None]] = None,
    backend_name: Optional[str] = None,
    backend_model: Optional[str] = None,
    manifest: Optional[Any] = None,
    *,
    assertion_outcome: AssertionOutcome | None = None,
    report_version: str = "v1",
    host_attribution: Any = None,
    show_host_attribution_summary: bool = False,
    detached_for: Verdict | None = None,
    with_summary: bool = False,
    summary_state_sha256: str | None = None,
    summary_receipt_snapshot=None,
    change_analysis_session=None,
) -> tuple[dict[str, int] | None, dict | None] | None:
    """Emit SARIF to stdout and summary to stderr in CI mode.

    Re-loads state from disk for canonical view (catches any save_state
    divergence). Re-captures tool_versions to avoid constructor-time
    snapshot staleness.

    When backend_name is provided (api backends), the SARIF output
    includes a tokenCost property bag in runs[0].properties.

    Included ordinary single-repository CI (§7 / IC-03): after the legacy
    SARIF + summary are prepared, the IC-01 presentation helpers attach an
    additive ``report_classification`` property and a §5 classification
    line is printed on stderr after the legacy summary (and any budget
    qualifier). Deferred routes never call this function for classification.

    If load_state returns None -> silent return (no log warning).
    SARIF is best-effort output, NOT canonical artifact; state.json is
    canonical. Silent return matches "skip SARIF when state absent" semantics.
    A requested sidecar detaches from this same reload, independently of
    SARIF admission and its property budget. The tuple distinguishes
    null attribution from no report.
    """
    if report_version not in ("v1", "v2"):
        raise ValueError("unsupported report version")
    from .receipt_provenance import receipt_finding_provenance
    from .report_presentation import (
        add_change_analysis,
        add_host_attribution_counts,
        prepare_legacy_report,
        prepare_report_views,
    )
    from .report_projection import classify_report_records

    # Capture the source without changing load_state's caller-path semantics.
    # If resolution fails or the source later changes, do not claim a verified
    # locator. These checks detect ordinary changes, not arbitrary race/ABA.
    loaded_path = None
    loaded_identity = None
    try:
        resolved = state_path.resolve(strict=True)
        loaded_identity = _infra_state_identity(resolved)
        loaded_path = resolved
    except (OSError, ValueError, RuntimeError):
        pass
    authority = host_attribution if report_version == "v1" else None
    if (
        authority is None
        and (with_summary or change_analysis_session is not None)
        and summary_state_sha256 is not None
    ):
        authority = {"state_sha256": summary_state_sha256}
    final_state, snapshot_matches = _load_report_state(state_path, authority)
    attribution_matches = snapshot_matches and authority is host_attribution
    recorded_completion_matches = snapshot_matches and (
        summary_state_sha256 is None or authority.get("state_sha256") == summary_state_sha256
    )
    if final_state is None:
        return None
    tool_versions = {name: capture_tool_version(tc.command, tc.args) for name, tc in registry.items()}
    advisories = _load_advisories(state_path.parent / "advisory-findings.json")
    analysis = None
    if change_analysis_session is not None:
        from .change_analysis import AnalysisError

        try:
            if not recorded_completion_matches or summary_state_sha256 is None:
                raise AnalysisError("review state does not match this invocation")
            analysis = change_analysis_session.finalize(final_state)
        except AnalysisError as exc:
            print(
                "code-forge: change-analysis unavailable: %s; inspect analysis inputs and retry" % exc,
                file=sys.stderr,
            )
    log_dict = build_sarif_log(
        final_state,
        tool_versions,
        forge_version=__version__,
        backend_name=backend_name,
        backend_model=backend_model,
        advisories=advisories or None,
        manifest=manifest,
        assertion_outcome=assertion_outcome,
        **({"change_analysis": analysis} if analysis is not None else {}),
    )
    if analysis is not None:
        # Size the native report first. An empty property bag would change its bytes.
        run = log_dict["runs"][0]
        analysis = run["properties"].pop("change_analysis")
        if not run["properties"]:
            del run["properties"]
    legacy_summary = format_summary(
        final_state,
        advisory_count=len(advisories),
        manifest=manifest,
        assertion_outcome=assertion_outcome,
    )
    # Match presentation serializer domain (allow_nan=False) so the substrate
    # accepts the same document the pure helpers will extend.
    legacy_stdout = json.dumps(log_dict, ensure_ascii=False, allow_nan=False)
    # Both reports retain the unfiltered state for legacy fields and results.
    # Attach the v1 companion property after preparing the existing report,
    # so it cannot make the existing classification lose its report budget.
    substrate = prepare_legacy_report(log_dict, stdout=legacy_stdout, stderr=legacy_summary)
    projection = classify_report_records(final_state) if substrate.sarif_document is not None else None
    prepared = prepare_report_views(substrate, projection)
    detach = (
        detached_for is not None
        and report_version == "v1"
        and final_state.mode is Mode.CI
        and final_state.verdict is detached_for
    )
    detached_counts = None
    if report_version == "v1":
        stdout = prepared.stdout
        published_counts = None
        if attribution_matches and (detach or substrate.sarif_document is not None):
            counts = _host_attributed_counts(final_state, host_attribution)
            if detach:
                detached_counts = counts
            if counts is not None and substrate.sarif_document is not None:
                stdout = add_host_attribution_counts(stdout, counts)
                if stdout != prepared.stdout:
                    published_counts = counts
        if analysis is not None:
            extended = add_change_analysis(stdout, analysis)
            if extended == stdout:
                print(
                    "code-forge: change-analysis unavailable: cannot extend the v1 report; "
                    "check the native report and retry with fewer paths",
                    file=sys.stderr,
                )
            stdout = extended
        print(stdout, file=sys.stdout)
        # Order: legacy summary (+ optional budget qualifier in prepared.stderr)
        # then §5 classification line. print() adds the trailing newline.
        if prepared.stderr:
            if prepared.stderr.endswith("\n"):
                sys.stderr.write(prepared.stderr)
            else:
                print(prepared.stderr, file=sys.stderr)
        print(
            format_classification_line(prepared.report_classification),
            file=sys.stderr,
        )
        if (
            projection is not None
            and projection.classification_complete
            and prepared.report_classification.availability == "available"
        ):
            # Pair the report's provider label with the receipt's display provenance.
            findings = final_state.findings
            for kind, label in (
                ("PROVIDER_PROTOCOL", "protocol failures"),
                ("PROVIDER_TRANSPORT", "transport failures"),
                ("PROVIDER_AUTH", "authentication failures"),
                ("PROVIDER_EMPTY", "responses with no usable review content"),
            ):
                failures = sum(
                    1
                    for record in projection.product
                    if record.host_failure_kind == kind
                    and receipt_finding_provenance(findings[record.index])["channel"] == "execution"
                )
                if failures:
                    print(
                        f"code-forge: review service {label}={failures} [included in findings]",
                        file=sys.stderr,
                    )
    if loaded_path is not None:
        try:
            if (
                state_path.resolve(strict=True) != loaded_path
                or _infra_state_identity(loaded_path) != loaded_identity
            ):
                loaded_path = None
        except (OSError, ValueError, RuntimeError):
            loaded_path = None
    infra_lines = _format_infra_lines(final_state, state_path=loaded_path)
    if report_version == "v1":
        if infra_lines:
            sys.stderr.write(infra_lines)
        # Keep every legacy stderr line in its original order. Only describe
        # the companion if that same count was actually published on stdout.
        if show_host_attribution_summary:
            if published_counts is None:
                print("code-forge: host-attribution unavailable", file=sys.stderr)
            else:
                print(
                    "code-forge: host-attribution remaining-product-path=%d "
                    "interrupts=%d receipt-blocks=%d"
                    % (
                        published_counts["remainingProductPathCount"],
                        published_counts["attributedInterruptCount"],
                        published_counts["attributedReceiptBlockCount"],
                    ),
                    file=sys.stderr,
                )
    else:
        from .report_baseline_v2 import RenderingInputs
        from .report_preparation_v2 import FinalText
        from .report_runtime_v2 import prepare_production_report, PREPARATION_LIMITS

        summary = prepared.stderr
        if summary and not summary.endswith("\n"):
            summary += "\n"
        baseline = FinalText(
            prepared.stdout + "\n",
            summary + format_classification_line(prepared.report_classification) + "\n" + infra_lines,
        )
        context = RenderingInputs(
            forge_version=__version__,
            tool_versions=tool_versions,
            advisories=tuple(advisories),
            backend_name=backend_name,
            backend_model=backend_model,
            manifest=manifest,
            assertion_outcome=assertion_outcome,
            resolved_locator=str(loaded_path) if loaded_path is not None else None,
        )
        selected = prepare_production_report(final_state, context, baseline)
        final_stderr = selected.text.stderr
        if selected.writer_reason != "v2-prepared":
            final_stderr = _report_v2_downgrade_notice(
                final_stderr, selected.writer_reason, PREPARATION_LIMITS.candidate_stderr_bytes
            )
        sys.stdout.write(selected.text.stdout)
        sys.stderr.write(final_stderr)
    if post_emit_hook is not None:
        post_emit_hook()
    if not detach:
        return None
    summary_counts = None
    if with_summary:
        from .host_attributed_view import ci_summary_counts

        current = host_attribution if attribution_matches else {}
        summary_counts = ci_summary_counts(
            final_state,
            captured=list(current.get("captured") or []) if attribution_matches else None,
            booked=list(current.get("booked") or []),
            include_recorded_completion=recorded_completion_matches,
        )
        if (
            summary_state_sha256 is not None
            and recorded_completion_matches
            and final_state.mode is Mode.CI
            and final_state.verdict is detached_for
        ):
            _add_rerun_checklist(summary_counts, final_state, summary_receipt_snapshot)
        _emit_review_summary(Mode.CI, summary_counts)
    return detached_counts, summary_counts


def _load_gate_backends(gate_yaml_path: Path) -> tuple[list, dict]:
    """Load backend configs from gate.yaml.

    Returns (backend_configs, gate_data) where gate_data is the full
    parsed YAML dict (empty dict if file absent/invalid/untrusted).

    Trust guard: refuses to return backend configs for untrusted
    repos. When gate.yaml exists but its backends block hash does not match
    the stored trust record in ~/.config/code-forge/trusted.json, returns
    ([], {}) and prints a warning to stderr. The user must run
    ``code-forge trust`` to explicitly authorize the backends.

    Raises:
        CliError: gate.yaml exists but is corrupt or has invalid backend config.
    """
    import yaml as _y
    from .backend import load_backend_configs

    try:
        with open(gate_yaml_path, "r", encoding="utf-8") as _f:
            gd = _y.safe_load(_f)
    except FileNotFoundError:
        return ([], {})
    except _y.YAMLError as exc:
        raise CliError(
            "gate.yaml parse error: %s" % exc,
            remediation="Check gate.yaml syntax. Run 'code-forge init --force' to regenerate.",
        ) from exc

    if gd is None or not isinstance(gd, dict):
        return ([], {})

    # Trust guard: check trust before loading backends.
    from .trust import is_trusted

    if not is_trusted(gate_yaml_path, gd):
        print(
            "Untrusted repo backends ignored. Run 'code-forge trust' to enable.",
            file=sys.stderr,
        )
        return ([], {})

    return (load_backend_configs(gd), gd)


def _merge_user_into(
    cfgs: list["BackendConfig"],
    gate_data: dict[str, Any],
) -> list["BackendConfig"]:
    """Append user-level backends to project configs (project wins by name).

    Uses the shared merge_backends() from user_config for merge semantics
    (same implementation as MCP server lifespan).  User backends bypass the
    project trust gate -- they are trusted implicitly like env vars.

    Returns the extended cfgs list (may be the same object).
    """
    from .user_config import load_user_backends, merge_backends
    from .backend import load_backend_configs

    user_raw = load_user_backends()
    if not user_raw:
        return cfgs
    project_raw = gate_data.get("backends", {})
    if not isinstance(project_raw, dict):
        project_raw = {}
    merged_raw = merge_backends(project_raw, user_raw)
    # Identify user-only entries (names not in project)
    user_only = {k: v for k, v in merged_raw.items() if k not in project_raw}
    if not user_only:
        return cfgs
    try:
        extra = load_backend_configs({"backends": user_only})
    except (CliError, TypeError, ValueError, AttributeError) as exc:
        log.warning("User backend config error, using project only: %s", exc)
        return cfgs
    cfgs.extend(extra)
    return cfgs


def probe_backend_with_fallback(
    backend: "BackendConfig",
    cfgs: list["BackendConfig"],
    project_names: set[str],
    env: Mapping[str, str] | None = None,
):
    """Probe the resolved backend, falling back to project backends.

    A user-level backend (from XDG config) that fails its probe must not
    take the whole review down: the probe walks the project backends and
    returns the first reachable one. When the resolved backend IS a
    project backend, its failure stands -- falling back would silently
    swap a deliberately configured backend for a sibling.
    """
    from .backend import probe_backend

    result = probe_backend(backend, env=env)
    if result.ok:
        return result
    if backend.name in project_names:
        return result
    for cfg in cfgs:
        if cfg.name in project_names:
            r2 = probe_backend(cfg, env=env)
            if r2.ok:
                log.warning(
                    "User backend %r unreachable, falling back to project backend %r",
                    backend.name,
                    cfg.name,
                )
                return r2
    return result


def resolve_backend_with_fallback(
    backend: "BackendConfig",
    cfgs: list["BackendConfig"],
    project_names: set[str],
    env: Mapping[str, str] | None = None,
) -> "BackendConfig":
    """Resolve the backend the review must actually use.

    probe_backend_with_fallback only reports reachability; the review
    path needs the backend object itself, or the probe would pass on a
    fallback while the review still called the unreachable user backend.
    """
    from .backend import probe_backend

    if backend.name in project_names:
        return backend
    result = probe_backend(backend, env=env)
    if result.ok:
        return backend
    for cfg in cfgs:
        if cfg.name in project_names:
            if probe_backend(cfg, env=env).ok:
                log.warning(
                    "User backend %r unreachable, falling back to project backend %r",
                    backend.name,
                    cfg.name,
                )
                return cfg
    return backend


def _project_backend_names(gate_data: dict[str, Any]) -> set[str]:
    """The set of project backend names from gate.yaml's backends block.

    A non-dict backends block names no backends: set() over a list would
    treat list elements as names and misroute the fallback.
    """
    raw = gate_data.get("backends", {}) or {}
    if isinstance(raw, dict):
        return set(raw)
    return set()


def _load_canary_config(args: argparse.Namespace, gate_data: dict) -> dict | None:
    """Extract canary opt-in config from CLI flags or gate_data.

    Uses the gate_data dict already loaded and trust-checked by
    _load_gate_backends -- never re-reads gate.yaml from disk.

    Returns a config dict with keys (enabled, n, threshold_ratio) when
    opted in, or None when the canary check is not requested.
    """
    if getattr(args, "canary", False):
        return {"enabled": True, "n": 5, "threshold_ratio": 0.6}
    canary_section = gate_data.get("canary")
    if isinstance(canary_section, dict) and canary_section.get("enabled") is True:
        return {
            "enabled": True,
            "n": canary_section.get("n", 5),
            "threshold_ratio": canary_section.get("threshold_ratio", 0.6),
        }
    return None


def _resolve_falsify_timeout_options(args, env: Mapping[str, str]) -> dict:
    def _resolve_timeout(cli_val: int | None, env_key: str, flag_name: str) -> int:
        option = flag_name if cli_val is not None else env_key
        try:
            value = cli_val if cli_val is not None else int((env.get(env_key) or "").strip() or "0", 10)
            return validate_falsify_timeout_seconds(value, option)
        except ValueError as exc:
            raise CliError(
                f"{option} must be an integer between 0 and {MAX_FALSIFY_TIMEOUT_S} seconds"
            ) from exc

    return {
        "falsify_timeout_s": _resolve_timeout(
            getattr(args, "falsify_timeout_s", None),
            "FORGE_FALSIFY_TIMEOUT_S",
            "--falsify-timeout-s",
        ),
        "falsify_idle_timeout_s": _resolve_timeout(
            getattr(args, "falsify_idle_timeout_s", None),
            "FORGE_FALSIFY_IDLE_TIMEOUT_S",
            "--falsify-idle-timeout-s",
        ),
    }


def _build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser with subcommands.

    Subcommands:
      - review: existing pipeline (all flags preserved)
      - gate-check: test-based commit gate
      - mutation-check: mutation testing gate
      - e2e-check: cross-component coverage heuristic
      - install-hooks: hook installer
      - install-skill: install bundled skill
      - verify: validate review receipts
      - detect: auto-detect toolchain, write tools.yaml
      - resolve-outlet: resolve review outlet (subprocess/inline/subagent)
      - lenses: print the review-lens text for one pass (host-driven outlets)
      - init: generate a gate.yaml template in .code-forge/

    Backward compat: bare `forge` (no subcommand) defaults to `review`
    in main() for existing workflows.

    --help includes an Exit Codes section in the epilog.
    """
    parser = argparse.ArgumentParser(
        prog="code-forge",
        description="3-state quality gate for code review",
        epilog=(
            "Exit codes:\n"
            "  0  PASS\n"
            "  1  FAIL\n"
            "  2  CLI_ERROR (invalid args, missing config, "
            "parse error)\n"
            "  3  BUSY (lock held) or PENDING (manual continuation required)\n"
            "  4  ESCALATED (non-convergence or human-frozen)\n"
            "  5  DELEGATED (review delegated to session)\n"
            "  6  TIMEOUT (backend timeout circuit breaker)\n"
            "  7  UNRELIABLE (canary miss on inline outlet)\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # --version on root parser so `forge --version` works
    parser.add_argument(
        "--version",
        action="version",
        version="code-forge %s" % __version__,
    )

    # Subparsers: dest='subcommand' to capture which was invoked
    # required=False (Python 3.7+ default) for backward compat
    subparsers = parser.add_subparsers(
        dest="subcommand",
        help="subcommand to execute",
    )

    # --- REVIEW subcommand: existing pipeline ---
    review_parser = subparsers.add_parser(
        "review",
        help="run the full review pipeline (default)",
        description="3-state quality gate for code review",
        epilog=(
            "Exit codes:\n"
            "  0  PASS\n"
            "  1  FAIL\n"
            "  2  CLI_ERROR (invalid args, missing config, "
            "parse error)\n"
            "  3  BUSY (lock held) or PENDING (manual continuation required)\n"
            "  4  ESCALATED (non-convergence or human-frozen)\n"
            "  5  DELEGATED (review delegated to session)\n"
            "  6  TIMEOUT (backend timeout circuit breaker)\n"
            "  7  UNRELIABLE (canary miss on inline outlet)\n"
            "\n"
            "CI v1 summary counts are not unique code defect counts. The legacy confirmed count\n"
            "can include infrastructure records absent from SARIF results.\n"
            "Host-attributed counts are separate when available. Use the verdict and exit code for gating.\n"
            "\n"
            "Cycle count adapts to diff size: <50 lines = 2 cycles,\n"
            "50-199 = 3 (default), >=200 = 4. Override with\n"
            "FORGE_CLEAN_ROUND_THRESHOLD=N.\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    review_parser.add_argument(
        "--r7-local-menu",
        type=Path,
        help="experimental frozen graph menu, own local receiver only; never a review verdict",
    )
    review_parser.add_argument(
        "--r7-local-sem",
        type=Path,
        help="experimental pinned sem graph on a bounded frozen Python-only copy",
    )
    review_parser.add_argument(
        "--r7-local-role-groups",
        choices=("single", "grouped"),
        help="controlled local-only native role/group assembly, never a review verdict",
    )
    review_parser.add_argument("--r7-sem-sha256")
    review_parser.add_argument("--r7-menu-bytes", type=int)
    review_parser.add_argument("--r7-menu-scope")
    daily = subparsers.add_parser(
        "daily-evidence", help="Collect private daily evidence, never a commit verdict"
    )
    daily.add_argument("--request", required=True, type=Path)
    daily.add_argument("--request-sha256", required=True)
    daily.add_argument("--output", required=True, type=Path)
    supplement_group = review_parser.add_mutually_exclusive_group()
    supplement_group.add_argument(
        "--prepare-l1-supplement",
        action="store_true",
        help="opt in to recording one missing LOCAL OpenAI pass for a later explicit supplement",
    )
    supplement_group.add_argument(
        "--supplement-l1",
        metavar="ORIGIN",
        help="send at most one POST for an eligible local origin; does not run or pass a review",
    )
    review_parser.add_argument(
        "--scope-ticket-dir",
        type=Path,
        default=None,
        help="Export historical scope tickets for cross-repo review to an existing private directory; caller owns retention and trust",
    )
    history_parser = subparsers.add_parser(
        "scope-history",
        help="Inspect historical counts using an explicitly trusted caller-saved ticket",
    )
    history_parser.add_argument(
        "--ticket",
        type=Path,
        required=True,
        help="Trusted caller-owned ticket (contains private paths/identities; no same-UID tamper protection)",
    )
    review_parser.add_argument(
        "--diagnostic-ticket-dir",
        type=Path,
        default=None,
        help="Export historical diagnostic tickets for cross-repo review to an existing private directory; caller owns retention and trust",
    )
    history_parser = subparsers.add_parser(
        "diagnostic-history",
        help="Inspect historical v1 state using an explicitly trusted caller-saved ticket",
    )
    history_parser.add_argument(
        "--ticket",
        type=Path,
        required=True,
        help="Trusted caller-owned ticket (contains private paths/identities; no same-UID tamper protection)",
    )
    review_parser.add_argument(
        "--mode",
        choices=["local", "ci"],
        default=None,
        help="execution mode (default: local if TTY, ci otherwise)",
    )
    review_parser.add_argument(
        "--report-version",
        choices=["v1", "v2", "local-v1", "local-summary-v1", "ci-v1", "ci-summary-v1"],
        help="report presentation version (omit for the ordinary CI text summary; "
        "v1: legacy; v2: ordinary single-repository CI subprocess only; "
        "local-v1 / local-summary-v1 / ci-v1 / ci-summary-v1: ordinary LOCAL / CI subprocess JSON file)",
    )
    review_parser.add_argument(
        "--change-analysis",
        metavar="REPOSITORY",
        help="attach version-bound behavior analysis to explicit --report-version v1 CI output",
    )
    review_parser.add_argument(
        "--json-report-file",
        type=Path,
        help="new destination for an explicit LOCAL or CI JSON report",
    )
    review_parser.add_argument(
        "--host-attributed",
        action="store_true",
        help="also print live host-attributed counts to stderr",
    )
    review_parser.add_argument(
        "--local-attribution-json",
        action="store_true",
        help="emit one prefixed JSON attribution line on stderr for ordinary LOCAL subprocess reviews",
    )
    review_parser.add_argument(
        "--falsification-engine",
        choices=["auto", "stub", "real"],
        default=None,
        help="falsification engine (default: auto)",
    )
    review_parser.add_argument(
        "--falsify-timeout-s",
        type=int,
        default=None,
        help=(
            "opt-in shared monotonic timeout budget in seconds across a RealFalsifier call's "
            "post-DNS socket sends, retries, backoff sleeps, and reads "
            f"(range: 0–{MAX_FALSIFY_TIMEOUT_S}; default: 0 = inherit backend per-send timeout; "
            "unsupported on Vertex)"
        ),
    )
    review_parser.add_argument(
        "--falsify-idle-timeout-s",
        type=int,
        default=None,
        help=(
            "opt-in socket idle read timeout in seconds for RealFalsifier calls "
            f"(range: 0–{MAX_FALSIFY_TIMEOUT_S}; default: 0 = inherit 900s)"
        ),
    )
    review_parser.add_argument(
        "--sandbox",
        action="store_true",
        help="enable sandbox for autofixer (not yet implemented; currently a no-op + warning)",
    )
    review_parser.add_argument(
        "--baseline",
        default=None,
        help="baseline ref "
        "(HEAD/INDEX/<sha>/empty/<snapshot-path>; "
        "empty reviews whole file in any repo)",
    )
    review_parser.add_argument(
        "--head",
        default=None,
        help="head ref (git only: WORKING/INDEX/<sha>; ignored non-git)",
    )
    review_parser.add_argument(
        "--registry",
        default=".code-forge/tools.yaml",
        help="path to tools.yaml (default: .code-forge/tools.yaml)",
    )
    review_parser.add_argument(
        "--max-total-rounds",
        type=int,
        default=None,
        help="LOCAL mode round bound (default 20 or FORGE_MAX_TOTAL_ROUNDS)",
    )
    review_parser.add_argument(
        "--max-fix-attempts",
        type=int,
        default=None,
        help="per-fingerprint fix budget (default 3 or FORGE_MAX_FIX_ATTEMPTS_PER_FINGERPRINT)",
    )
    review_parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress tool-skipped, version, and deprecation messages",
    )
    review_parser.add_argument(
        "--outlet",
        choices=["subprocess", "cli", "inline", "subagent"],
        default=None,
        help="review outlet (default: auto-detect via backend reachability)",
    )
    review_parser.add_argument(
        "--committed",
        action="store_true",
        help="review the last commit (maps to --baseline HEAD~1 --head HEAD)",
    )
    review_parser.add_argument(
        "--canary",
        action="store_true",
        help="enable canary laziness check for inline outlet (opt-in)",
    )
    review_parser.add_argument(
        "--audit-strict",
        action="store_true",
        help="require complete private raw audit for inline canary OpenAI API review "
        "(other outlets/backends are not yet supported)",
    )
    review_parser.add_argument(
        "--exec-falsify",
        action="store_true",
        help="run the declared test command during review "
        "(Phase 53a EXEC-FALSIFY; tier-gated to DECLARED "
        "manifests; budget from gate.yaml exec_falsify."
        "timeout_seconds, default 120s)",
    )
    review_parser.add_argument(
        "--allow-unsnapshotted-context",
        action="store_true",
        dest="allow_unsnapshotted_context",
        help="use context sources (graph triage, MCP facts) whose index "
        "was built at a commit other than the review head. Off by "
        "default: stale facts read as authoritative.",
    )
    review_parser.add_argument(
        "--contract",
        default=None,
        metavar="FILE",
        help="path to per-change intent contract (use - for stdin); "
        "state invariants-to-verify and residual risks, "
        "NOT 'this code is correct'",
    )
    review_parser.add_argument(
        "--focus",
        default=None,
        metavar="FILE",
        help="path to review focus areas (use - for stdin); areas to prioritize during review",
    )

    # Backend selection flags
    review_parser.add_argument(
        "--backend",
        default=None,
        metavar="NAME",
        help="named backend from gate.yaml backends block "
        "(mutually exclusive with inline backend flags)",
    )
    backend_inline = review_parser.add_argument_group(
        "inline backend flags",
        "Define a transient backend without gate.yaml "
        "(all 4 required together; mutually exclusive with --backend)",
    )
    backend_inline.add_argument(
        "--backend-url",
        default=None,
        metavar="URL",
        help="base URL for inline backend (e.g. https://api.deepseek.com/v1)",
    )
    backend_inline.add_argument(
        "--backend-format",
        default=None,
        choices=["openai", "anthropic", "vertex"],
        help="API format for inline backend",
    )
    backend_inline.add_argument(
        "--backend-key-env",
        default=None,
        metavar="VAR_NAME",
        help="env var name holding the API key for inline backend",
    )
    backend_inline.add_argument(
        "--backend-model",
        default=None,
        metavar="MODEL_NAME",
        help="model name for inline backend",
    )

    review_parser.add_argument(
        "--whole-file",
        nargs="+",
        metavar="PATH",
        help="review specific file(s) in full without baseline comparison; "
        "paths must be relative and resolve under the repo root",
    )
    review_parser.add_argument(
        "--no-color",
        action="store_true",
        default=False,
        help="suppress ANSI color codes in output",
    )
    review_parser.add_argument(
        "--test-config-root",
        default=None,
        metavar="DIR",
        help=(
            "directory holding .code-forge/gate.yaml for test.* and mutation globs, outside "
            "the reviewed checkout (env FORGE_TEST_CONFIG_ROOT); e.g. a CI secret written there"
        ),
    )
    review_parser.add_argument(
        "--l2-clean-round-snapshot-reuse",
        action="store_true",
        default=False,
        help=(
            "opt in to clean-round L2 mutation snapshot reuse within one run "
            "(default off; only use with tests that have no unbound external inputs)"
        ),
    )
    review_parser.add_argument(
        "--allow-main",
        action="store_true",
        default=False,
        help="allow review in main worktree (bypass worktree guard)",
    )
    review_parser.add_argument(
        "paths",
        nargs="*",
        help="files/dirs to review; git mode filters diff, non-git lists files",
    )

    # --- GATE-CHECK subcommand: test-based commit gate ---
    gate_parser = subparsers.add_parser(
        "gate-check",
        help="run test gate for pre-commit hook",
        description="Test-based commit gate (blocks on new failures)",
    )
    gate_parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress warning messages",
    )
    gate_parser.add_argument(
        "--no-color",
        action="store_true",
        default=False,
        help="suppress ANSI color codes in output",
    )
    gate_parser.add_argument(
        "--baseline",
        type=str,
        default=None,
        help="baseline ref for delta comparison",
    )
    gate_parser.add_argument(
        "--backend",
        default=None,
        metavar="NAME",
        help="named backend from gate.yaml backends block",
    )

    # --- MUTATION-CHECK subcommand: mutation testing gate ---
    mutation_parser = subparsers.add_parser(
        "mutation-check",
        help="run mutation testing gate",
        description=(
            "Mutation testing gate: runs mutmut on diff-scoped files "
            "and reports surviving mutants. "
            "Exit codes: 0=PASS, 1=FAIL, 2=CLI_ERROR. INDEX fails when a required measurement is missing or incomplete."
        ),
    )
    mutation_parser.add_argument(
        "--diff",
        default=None,
        help="path to unified diff file (default: uncommitted changes)",
    )
    mutation_parser.add_argument(
        "--head",
        choices=("INDEX", "WORKING"),
        default="WORKING",
        help="measure an isolated staged snapshot (INDEX) or the working tree (WORKING)",
    )
    mutation_parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="mutmut run timeout in seconds (default: gate.yaml test.mutation_timeout_seconds or 600)",
    )
    mutation_parser.add_argument(
        "--paths",
        default=None,
        help="glob pattern to restrict mutation to matching files",
    )

    # --- E2E-CHECK subcommand: cross-component coverage heuristic ---
    e2e_parser = subparsers.add_parser(
        "e2e-check",
        help="run cross-component e2e coverage heuristic",
        description=(
            "E2E coverage heuristic: detects cross-component signature "
            "changes and checks for e2e artifacts. "
            "Exit codes: 0=PASS (no findings or skip), 1=FAIL (P2 findings), "
            "2=CLI_ERROR."
        ),
    )
    e2e_parser.add_argument(
        "--diff",
        default=None,
        help="path to unified diff file (default: uncommitted changes)",
    )
    e2e_parser.add_argument(
        "--repo-root",
        default=None,
        help="repository root path (default: current directory)",
    )

    # --- INSTALL-HOOKS subcommand: hook installer ---
    hooks_parser = subparsers.add_parser(
        "install-hooks",
        help="install code-forge pre-commit hook",
        description="Write .git/hooks/pre-commit with forge gate-check",
    )
    hooks_parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress informational messages",
    )

    # --- INSTALL-SKILL subcommand: copy bundled skills into agent dir ---
    skill_parser = subparsers.add_parser(
        "install-skill",
        help="copy bundled review skills into an agent skill directory",
        description=(
            "Copy bundled skills into a target agent skill directory. "
            "Target conventions (subject to change): "
            "claude=~/.claude/skills/, "
            "vscode=<cwd>/.claude/skills/, "
            "universal=<cwd>/.agents/skills/. "
            "Use --dest to override. "
            "Exit codes: 0=success, 2=CLI_ERROR."
        ),
    )
    skill_parser.add_argument(
        "--target",
        choices=["claude", "vscode", "universal"],
        default="claude",
        help=(
            "agent target: claude (~/.claude/skills/), "
            "vscode (<cwd>/.claude/skills/), "
            "universal (<cwd>/.agents/skills/) "
            "(default: claude)"
        ),
    )
    skill_parser.add_argument(
        "--dest",
        default=None,
        metavar="DIR",
        help="override --target with an explicit destination directory",
    )
    skill_parser.add_argument(
        "--skill",
        default=None,
        metavar="NAME",
        help="install one named skill (default: all bundled skills)",
    )
    skill_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing skill directories",
    )
    skill_parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress informational messages",
    )

    # --- VERIFY subcommand: validate review receipts ---
    verify_parser = subparsers.add_parser(
        "verify",
        help="validate review receipts",
        description=(
            "Validates review receipts: completeness (3 receipts per cycle "
            "over the required consecutive cycles, cycle/pass matrix), diff "
            "hash, anchor reality, timestamp monotonicity, excerpt verbatim "
            "match, coverage >=60%, Jaccard overlap <0.8. "
            "Exit codes: 0=PASS, 1=FAIL, 2=CLI_ERROR."
        ),
    )
    verify_parser.add_argument(
        "--quiet",
        action="store_true",
        help="exit code only, no output",
    )
    verify_parser.add_argument(
        "--head",
        choices=("INDEX", "WORKING"),
        default="WORKING",
        help="verify staged changes (INDEX) or the checkout against HEAD (WORKING)",
    )
    verify_parser.add_argument(
        "--six-lens",
        action="store_true",
        help=(
            "verify the per-worktree six-lens credential instead of review "
            "receipts; requires --head INDEX and cannot be combined with "
            "--required-cycles"
        ),
    )
    verify_parser.add_argument(
        "--required-cycles",
        type=int,
        default=None,
        metavar="N",
        help=(
            "raise the number of consecutive clean cycles demanded. This "
            "can only tighten the repo's own policy: a value below "
            "verify.required_cycles in gate.yaml is raised to it. Omit to "
            "use gate.yaml alone, which falls back to 3 when unset"
        ),
    )

    # --- DETECT subcommand: toolchain auto-detection ---
    detect_parser = subparsers.add_parser(
        "detect",
        help="detect project toolchain and generate tools.yaml",
        description=(
            "Auto-detect project toolchain. Generates .code-forge/tools.yaml from detected tools."
        ),
    )
    detect_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing tools.yaml",
    )

    # --- RESOLVE-OUTLET subcommand: outlet selection ---
    subparsers.add_parser(
        "resolve-outlet",
        help="resolve outlet selection (subprocess, inline, or subagent)",
        description=(
            "Resolve which review outlet to use. "
            "Outputs subprocess, inline, or subagent to stdout. "
            "Exits 1 with a diagnostic if the configured review "
            "backend is unreachable and no explicit override is set."
        ),
    )
    # --- LENSES subcommand: review-lens text for host-driven outlets ---
    lenses_parser = subparsers.add_parser(
        "lenses",
        help="print the review-lens text for one pass when review_lenses is on",
        description=(
            "Print the review-lens block plus the pass's lens selection "
            "line to stdout when gate.yaml review_lenses is true and "
            "trusted. Prints nothing otherwise. Read-only."
        ),
    )
    lenses_parser.add_argument(
        "--pass",
        dest="lens_pass",
        required=True,
        choices=("qodo", "expert", "adversarial"),
        help="review pass the text is for",
    )
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Run self-check on workspace, backends, trust, and MCP. "
        "Exit 0 = all green, 1 = any FAIL or SKIP.",
    )
    doctor_parser.add_argument(
        "--live",
        action="store_true",
        help="also perform one real chat completion per api backend "
        "(60s budget each, no retries); requires network",
    )

    # --- INIT subcommand: generate gate.yaml template ---
    init_parser = subparsers.add_parser(
        "init",
        help="generate a gate.yaml template in .code-forge/",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing gate.yaml and gate.schema.json",
    )

    # --- SETUP-MCP subcommand: one-command MCP onboarding ---
    setup_mcp_parser = subparsers.add_parser(
        "setup-mcp",
        help="configure forge for MCP review (writes config + trusts)",
    )
    setup_mcp_parser.add_argument(
        "--backend",
        action="append",
        dest="backends",
        default=[],
        help="backend preset name (repeatable; auto-detects if omitted)",
    )
    setup_mcp_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing config files",
    )
    setup_mcp_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would be written without writing",
    )

    # --- SMOKE-RUN subcommand: execute a command and write a smoke receipt ---
    smoke_run_parser = subparsers.add_parser(
        "smoke-run",
        help="run a smoke test and record a receipt",
        description=(
            "Execute a command, capture transcript + exit code, and write "
            "a smoke receipt keyed by diff content-hash. "
            "When no receipt exists for the current diff, the RUNTIME axis "
            "reports UNVERIFIED. Silence never reads as verified. "
            "Exit codes: passthrough from the executed command."
        ),
    )
    smoke_run_parser.add_argument(
        "--surface",
        default="default",
        help="runtime surface name (default: default)",
    )
    smoke_run_parser.add_argument(
        "--target",
        default="HEAD",
        help="git diff target for diff-hash keying (default: HEAD)",
    )
    smoke_run_parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="timeout in seconds (default: 300)",
    )
    smoke_run_parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="command to execute (may be preceded by -- separator)",
    )

    # --- TRUST subcommand: manage trust for repo-supplied backends ---
    trust_parser = subparsers.add_parser(
        "trust",
        help="manage trust for repo-supplied backends",
    )
    trust_group = trust_parser.add_mutually_exclusive_group()
    trust_group.add_argument(
        "--status",
        action="store_true",
        help="show trust state for current repo",
    )
    trust_group.add_argument(
        "--revoke",
        action="store_true",
        help="revoke trust for current repo",
    )

    candidate_parser = subparsers.add_parser(
        "candidate-replay",
        help="experiment: validate compact candidate replies offline (never a review verdict)",
    )
    candidate_parser.add_argument("--diff", required=True, type=Path)
    candidate_parser.add_argument("--diff-sha256", required=True)
    candidate_parser.add_argument("--reply", required=True, action="append", type=Path)

    evidence_audit_parser = subparsers.add_parser(
        "evidence-receipt-audit",
        help="inspect a recorded offline evidence packet (never grants review credit)",
    )
    evidence_audit_parser.add_argument("--packet", required=True, type=Path)
    evidence_audit_parser.add_argument(
        "--timeout-ms",
        type=int,
        default=DEFAULT_TIMEOUT_MS,
        help="maximum offline inspection time in milliseconds",
    )
    evidence_audit_parser.add_argument("--source-repo", type=Path)
    evidence_audit_parser.add_argument("--source-tree")
    evidence_audit_parser.add_argument("--source-scope")

    # --- EVAL subcommand: false-green rate evaluation ---
    eval_parser = subparsers.add_parser(
        "eval",
        help="evaluate false-green rate on bug corpus",
    )
    eval_parser.add_argument(
        "--corpus",
        required=True,
        type=Path,
        help="path to corpus.yaml manifest",
    )
    eval_parser.add_argument(
        "--backend",
        required=True,
        help="backend name to evaluate",
    )
    eval_parser.add_argument(
        "--runs",
        type=int,
        default=None,
        help="override run count per entry (must be >= 1)",
    )
    eval_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="path for JSON results file",
    )
    eval_parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="max concurrent entries (default 1 = serial)",
    )
    eval_parser.add_argument(
        "--resume-log",
        type=Path,
        default=None,
        help="JSONL ledger; entries already recorded there are skipped, "
        "so a killed run restarts where it stopped",
    )
    eval_parser.add_argument(
        "--fresh",
        action="store_true",
        help="ignore --resume-log contents and re-run every entry",
    )
    eval_parser.add_argument(
        "--arm-depth",
        type=int,
        default=1,
        help="depth coordinate recorded in the resume ledger",
    )
    eval_parser.add_argument(
        "--arm-engine",
        default="real",
        help="falsification engine coordinate recorded in the ledger",
    )

    # --- LEDGER subcommand: view or rule on outcome ledger rows ---
    ledger_parser = subparsers.add_parser(
        "ledger",
        help="view or rule on outcome ledger rows",
    )
    ledger_subs = ledger_parser.add_subparsers(dest="ledger_command")

    # ledger mark <fingerprint> <terminal_state> [--evidence "..."] [--new]
    #   [--file "..."] [--line N] [--axis-claim "..."]
    mark_parser = ledger_subs.add_parser(
        "mark",
        help="append a manual ruling for a fingerprint",
    )
    mark_parser.add_argument(
        "fingerprint",
        help="finding fingerprint to rule on",
    )
    mark_parser.add_argument(
        "terminal_state",
        help="terminal state to record (FIXED, DISPROVED, DUPLICATE, ESCAPED)",
    )
    mark_parser.add_argument(
        "--evidence",
        default="manual",
        help="evidence_class for the row (default: manual)",
    )
    mark_parser.add_argument(
        "--new",
        dest="is_new",
        action="store_true",
        help="allow unknown fingerprint (for escapes from outside runs)",
    )
    mark_parser.add_argument(
        "--base-sha",
        default=None,
        help="base SHA for escape rows; defaults to current HEAD",
    )
    mark_parser.add_argument(
        "--head-sha",
        default=None,
        help="head SHA for escape rows; defaults to current HEAD (must be provided together with --base-sha for non-HEAD base)",
    )
    mark_parser.add_argument(
        "--file",
        default=None,
        help="repo-relative path where it happened; required with --new "
        "(a --new row has no prior run to inherit a location from)",
    )
    mark_parser.add_argument(
        "--line",
        type=int,
        default=None,
        help="1-based line number where it happened; required with --new",
    )
    mark_parser.add_argument(
        "--axis-claim",
        default=None,
        help="what the missed bug actually was, in the human's own words; required with --new",
    )

    # ledger adjudicate <fingerprint> <terminal_state> [--evidence "..."]
    #   [--base-sha S --head-sha S]
    adjudicate_parser = ledger_subs.add_parser(
        "adjudicate",
        help="upgrade an UNADJUDICATED row to a terminal state with metadata inheritance",
    )
    adjudicate_parser.add_argument(
        "fingerprint",
        help="finding fingerprint to adjudicate",
    )
    adjudicate_parser.add_argument(
        "terminal_state",
        help="terminal state to record (FIXED, DISPROVED, DUPLICATE, ESCAPED)",
    )
    adjudicate_parser.add_argument(
        "--evidence",
        default="manual",
        help="evidence_class for the row (default: manual)",
    )
    adjudicate_parser.add_argument(
        "--base-sha",
        default=None,
        help="optional override for base SHA (must pair with --head-sha)",
    )
    adjudicate_parser.add_argument(
        "--head-sha",
        default=None,
        help="optional override for head SHA (must pair with --base-sha)",
    )
    adjudicate_parser.add_argument(
        "--suppression-key",
        default=None,
        help="exact suppression key of the claim to adjudicate when a fingerprint has multiple claims",
    )

    # ledger list [--json] [--fingerprint FP] [--unadjudicated]
    list_parser = ledger_subs.add_parser(
        "list",
        help="list outcome ledger rows",
    )
    list_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit JSON instead of TSV",
    )
    list_parser.add_argument(
        "--fingerprint",
        default=None,
        help="filter to one fingerprint",
    )
    list_parser.add_argument(
        "--unadjudicated",
        dest="unadjudicated_only",
        action="store_true",
        help="filter to specific claim scopes whose latest state is UNADJUDICATED "
        "(per fingerprint and suppression key)",
    )

    # ledger export-eval [--out DIR] [--repo-root DIR] [--force]
    export_parser = ledger_subs.add_parser(
        "export-eval",
        help="export adjudicated terminal-state rows as an eval corpus directory",
    )
    export_parser.add_argument(
        "--out",
        dest="out_dir",
        default=None,
        help="output directory (default: .code-forge/eval-export under the resolved ledger root)",
    )
    export_parser.add_argument(
        "--repo-root",
        dest="repo_root",
        default=None,
        help="override row.repo_root when resolving base/head SHAs",
    )
    export_parser.add_argument(
        "--force",
        dest="force",
        action="store_true",
        help="allow writing into a non-empty dir not produced by export-eval",
    )

    return parser


def _make_subagent_spawn(
    backend,
    conv_digest: str,
    post_image: str,
    contract_spec: str = "",
    focus_spec: str = "",
    manifest_spec: str = "",
    review_lenses: bool = False,
):
    """Factory for subagent spawn_fn. Module-level for testability.

    Returns a spawn_fn(pass_name, diff_text) -> str that calls llm_invoke
    per pass with a fresh context (no shared session). The prompt contains
    only the diff, post-image content, conventions digest, contract spec,
    manifest spec, and pass role -- no implementer session context.

    Args:
        backend: BackendConfig for llm_invoke. None is not accepted:
            llm_invoke raises LLMInvokeError rather than falling
            through to an implicit default backend.
        conv_digest: conventions digest string, may be "".
        post_image: post-image content of changed files, may be "".
        contract_spec: cross-repo contract reference, may be "".
        focus_spec: review focus string, may be "".
        manifest_spec: rendered environment manifest block, may be "".
        review_lenses: trusted switch; when True the lens block follows the
            JSON contract and the pass's selection line ends the prompt.
    """
    _PASS_ROLES = {
        "qodo": "structural code reviewer: correctness and logic errors",
        "expert": "senior engineer: SOLID, architecture, security",
        "adversarial": "adversarial QE: assume bugs exist",
    }

    def _spawn(pass_name: str, diff_text: str) -> str:
        from .lenses import LENS_BLOCK, PASS_LENSES, selection_line
        from .llm_invoke import llm_invoke
        from .reviewer_json import REVIEW_JSON_CONTRACT, REVIEW_REPLY_KEYS, _requires_l1_excerpts

        role = _PASS_ROLES.get(pass_name, "code reviewer")
        prompt = "You are a " + role + ". Review this diff.\n" + REVIEW_JSON_CONTRACT
        # A pass name outside the three known passes has no lens assignment,
        # so it gets no lens bytes rather than a KeyError.
        lens_pass = review_lenses and pass_name in PASS_LENSES
        if lens_pass:
            prompt += LENS_BLOCK
        if manifest_spec:
            prompt += "\n" + manifest_spec.strip() + "\n"
        if post_image:
            prompt += (
                "\n## Post-Image (current file content)\n"
                "Lines in these blocks may be prefixed with `N: ` (windowed "
                "files). That prefix is an annotation, not source: strip it and "
                "copy the remaining text exactly, preserving every leading "
                "space and tab.\n" + post_image + "\n"
            )
        if conv_digest:
            prompt += "\n## Conventions Digest\n" + conv_digest + "\n"
        if contract_spec:
            prompt += "\n## Design Intent\n" + contract_spec + "\n"
        if focus_spec:
            prompt += (
                "\n## Review Focus\n"
                + focus_spec
                + "\nPrioritize findings in these areas; in your response, "
                + "state whether each area was checked.\n"
            )
        from .diff import annotated_diff_prompt_block

        prompt += annotated_diff_prompt_block(diff_text)
        if lens_pass:
            prompt += selection_line(pass_name)
        result = llm_invoke(
            prompt,
            backend=backend,
            l1_evidence_required=_requires_l1_excerpts(diff_text),
            reply_keys=REVIEW_REPLY_KEYS,
        )
        from .outlet_c import _SpawnedReview

        content = result.content
        text = json.dumps(content) if isinstance(content, dict) else str(content)
        return _SpawnedReview(text, result.usage, result.duration_s)

    return _spawn


def _window_file_text(
    text: str,
    hunks: list[dict],
    context_lines: int,
) -> tuple[str, bool]:
    """Keep the lines around each hunk, drop the rest.

    Returns (windowed_text, was_windowed). Regions within context_lines of
    each other merge, so a file changed throughout comes back whole rather
    than as a run of one-line gaps. Line numbers are prefixed because the
    result is no longer contiguous and the reviewer cannot count its way to
    a line that isn't there.
    """
    # A negative context is a caller bug, not a request for a bigger file:
    # left alone it inverts every region (lo > hi) and the whole text goes
    # out under a plain header, the opposite of what narrowing is for.
    context_lines = max(0, context_lines)
    lines = text.splitlines()
    if not hunks:
        return text, False

    # Sorted because the merge below only looks at the previous region.
    # git emits hunks ascending, so this changes nothing today; it is what
    # keeps the merge from silently emitting a line twice if that ever
    # stops being true.
    wanted: list[tuple[int, int]] = []
    for h in sorted(hunks, key=lambda x: x["start"]):
        lo = max(1, h["start"] - context_lines)
        hi = min(len(lines), h["end"] + context_lines)
        if lo > hi:
            # The hunk lies entirely past the end of the text in hand --
            # reachable when the caller truncated the file (the 50KB cap)
            # but the diff still references lines beyond the cut. Keeping
            # the region would emit a bare omission marker with no code
            # under a header that promises "around the changes".
            continue
        if wanted and lo <= wanted[-1][1] + 1:
            wanted[-1] = (wanted[-1][0], max(wanted[-1][1], hi))
        else:
            wanted.append((lo, hi))
    if not wanted:
        # Every hunk was out of range; windowing would drop the whole
        # file. Send it whole instead -- truncated but present beats an
        # empty block the reviewer misreads as a one-line change.
        return text, False

    kept = sum(hi - lo + 1 for lo, hi in wanted)
    if kept >= len(lines):
        return text, False

    out: list[str] = []
    prev_hi = 0
    for lo, hi in wanted:
        if lo > prev_hi + 1:
            out.append("... [%d lines omitted]" % (lo - prev_hi - 1))
        out.extend("%d: %s" % (n, lines[n - 1]) for n in range(lo, hi + 1))
        prev_hi = hi
    if prev_hi < len(lines):
        out.append("... [%d lines omitted]" % (len(lines) - prev_hi))
    return "\n".join(out), True


def _estimate_l1_prompt_tokens(
    diff_text: str,
    post_image: str,
    conventions_digest: str,
    graph_impact_context: str,
    contract_spec: str,
    manifest_spec: str,
    focus_spec: str,
    context_sources_text: str = "",
    *,
    lens_text: str = "",
) -> int:
    """Rough input-token estimate for one assembled L1 prompt.

    chars // 4, over exactly the blocks build_l1_provider puts into the
    shared body. Deliberately crude: it only has to answer "will this call
    truncate", so it aims conservative, not exact.
    """
    from .reviewer_json import REVIEW_JSON_CONTRACT

    total = (
        len(diff_text)
        + len(post_image)
        + len(conventions_digest)
        + len(graph_impact_context)
        + len(contract_spec)
        + len(manifest_spec)
        + len(focus_spec)
        + len(REVIEW_JSON_CONTRACT)
        + len(context_sources_text)
        + len(lens_text)
    )
    return total // 4


def _split_context_for_group(group_name: str, cross_group_edges: list) -> str:
    """One group's view of the contracts the split hid from it.

    Each cross-group edge touching this group becomes one line naming the
    symbols on the contract and which group holds the other half. A few
    hundred tokens against the tens of thousands a full neighbour group
    would cost.
    """
    lines = []
    for e in cross_group_edges:
        if e["from_group"] != group_name and e["to_group"] != group_name:
            continue
        symbols = ", ".join(e["symbols"][:8])
        lines.append(
            "- %s (%s) uses %s from %s (%s)"
            % (e["from"], e["from_group"], symbols, e["to"], e["to_group"])
        )
    if not lines:
        return ""
    return (
        "This diff was split into review groups. Contracts crossing this "
        "group's boundary -- the other half is reviewed separately:\n" + "\n".join(lines)
    )


def _assemble_group_specs(
    resolved, cwd, groups, cross_edges, conventions_digest, *, frozen_sources=None
) -> list[dict]:
    """Native grouped diff partition and per-group prompt context construction."""
    from .diff import split_diff_for_groups

    import dataclasses as _dc

    _specs = []
    _group_diffs = split_diff_for_groups(resolved.git_diff or "", (_g.members for _g in groups))
    for _g, _gdiff in zip(groups, _group_diffs, strict=True):
        # Reuse the outer conventions snapshot for this review run
        # (including ""); mid-run worktree edits do not trigger
        # per-group conventions rescans.
        _pi_g, _conv_g = _assemble_post_image(
            cwd,
            _gdiff,
            conventions_digest=conventions_digest,
            **({} if frozen_sources is None else {"frozen_sources": frozen_sources}),
        )
        _specs.append(
            {
                "name": _g.name,
                "resolved": _dc.replace(
                    resolved,
                    git_diff=_gdiff,
                    source_files=[Path(m) for m in _g.members],
                ),
                "post_image": _pi_g,
                "conventions_digest": _conv_g,
                "split_context": _split_context_for_group(
                    _g.name,
                    cross_edges,
                ),
            }
        )
    return _specs


def _assemble_post_image(
    cwd: Path,
    diff_text: str,
    context_lines: int = 40,
    *,
    conventions_digest: str | None = None,
    frozen_sources: Mapping[str, bytes] | None = None,
) -> tuple[str, str]:
    """Build post-image content and conventions digest for reviewer context.

    Shared by both Outlet C (subagent) and Outlet A (subprocess) paths.
    Returns (post_image, conventions_digest). When conventions_digest is
    supplied (including ""), reuse that snapshot without rescanning cwd.

    Only the neighbourhood of each hunk is included. Sending whole files
    dominates the prompt -- on a seven-file change it measured 87% of the
    input, most of it code the diff never touched -- and it grows with file
    size rather than with the size of the change. What the reviewer needs
    is the surroundings of the lines it is judging.

    This is prompt context only. Verify rebuilds the post-image from the
    diff itself (`_extract_post_image_lines`) and never reads this, so
    narrowing here cannot weaken excerpt checking.

    context_lines=0 keeps only the hunk lines. A file with no hunks in the
    diff is returned whole, since there is nothing to window around.
    Metadata-only changes use the existing destination file. Git-deleted
    entries are excluded even if local contents remain on disk. Missing
    positive paths and binary contents are skipped by the reader below.
    The explicit frozen experiment may supply previously verified blob bytes;
    then the reader must not consult mutable files, even for missing paths.
    """
    from .diff import get_changed_files, get_removed_files, parse_diff_hunks

    changed_files = get_changed_files(diff_text or "")
    removed_files = set(get_removed_files(diff_text or ""))
    hunk_map, _exempt = parse_diff_hunks(diff_text or "")
    cap = _POST_IMAGE_READ_CAP
    parts: list[str] = []
    for cf in changed_files:
        if cf in removed_files:
            continue
        fp = cwd / cf
        try:
            if frozen_sources is not None:
                raw = frozen_sources.get(cf)
                if raw is None:
                    continue
                truncated = len(raw) > cap
                raw = raw[:cap]
            else:
                truncated = fp.stat().st_size > cap
                if truncated:
                    with open(fp, "rb") as fh:
                        raw = fh.read(cap)
                else:
                    raw = fp.read_bytes()
            if b"\x00" in raw[:1024]:
                continue
            if truncated:
                # Cut at the last newline, not mid-line: a partial final
                # line would make splitlines() report one giant first
                # line, every diff hunk would fall past it, and the
                # post-image would go out as a truncated fragment under
                # a plain header -- the reviewer sees half a line and no
                # sign that anything was cut.
                nl = raw.rfind(b"\n")
                if nl != -1:
                    raw = raw[:nl]
            text = raw.decode("utf-8", errors="replace")
            text, windowed = _window_file_text(
                text,
                hunk_map.get(cf, []),
                context_lines,
            )
            # Appended after windowing, not before: a marker inside the
            # text would get a line number of its own and read as code.
            if truncated:
                text += "\n... [truncated at %dKB]" % (cap // 1024)
            label = "%s (around the changes)" % cf if windowed else cf
            parts.append("## File: %s\n```\n%s\n```" % (label, text))
        except (OSError, IOError):
            pass
    if conventions_digest is None:
        from .conventions import get_digest

        try:
            conventions_digest = get_digest(cwd)
        except ConventionsConfigError as exc:
            raise CliError(str(exc)) from exc
    return "\n\n".join(parts), conventions_digest


def _run_test_assertion_review(
    diff_text: str,
    backend: Optional[BackendConfig] = None,
    *,
    on_outcome: Optional[Callable[[str], None]] = None,
    on_result: Optional[Callable[[AssertionOutcome], None]] = None,
) -> list:
    """Return advisory findings, optionally reporting the check's outcome.

    Fresh llm_invoke, never the impl/test author. Runs after the main review.
    Returns advisory findings without resetting the cycle counter.

    Advisory-only: findings are printed to stderr but NOT recorded in
    the receipt system. This is intentionally advisory-only -- the
    test-assertion gate is structurally separate from the 3-cycle
    static review. It provides an independent signal for the human
    backstop to act on, not a machine-verified gate. Rationale:
    recording advisory findings in receipts would contaminate the cycle
    counter.
    """
    from .llm_invoke import LLMInvokeError, llm_invoke
    from .reviewer_json import REVIEW_REPLY_KEYS, validate_reviewer_json, _json_to_state_findings
    from .diff import get_changed_files

    findings: list = []
    stage = AssertionStage.PREPARATION
    try:
        changed = get_changed_files(diff_text)
        # Match test paths and filenames without treating contest.py as a test.
        test_files = [
            f
            for f in changed
            if "/tests/" in f
            or f.startswith("tests/")
            or "test_" in f.split("/")[-1]
            or "_test." in f.split("/")[-1]
        ]
        if not test_files:
            outcome = AssertionOutcome(
                AssertionStatus.NOT_APPLICABLE,
                0,
                AssertionStage.ELIGIBILITY,
                AssertionKind.NO_TEST_FILES,
            )
        else:
            from .diff import annotated_diff_prompt_block

            prompt = (
                "You are a test-assertion reviewer. Review this diff for test quality.\n"
                "Check: assertion completeness, edge case coverage, mock accuracy, "
                "assertion specificity.\n"
                'Return JSON: {"findings": [{"file": "...", "line": N, '
                '"severity": "P0"|"P1"|"P2"|"P3", '
                '"description": "..."}], '
                '"code_excerpts": [{"file": "...", "start_line": N, '
                '"end_line": M, "content": "..."}]}\n'
                "Each diff hunk MUST have at least one code_excerpt.\n"
                + annotated_diff_prompt_block(diff_text)
            )
            stage = AssertionStage.INVOCATION
            result = llm_invoke(prompt, backend=backend, reply_keys=REVIEW_REPLY_KEYS)
            stage = AssertionStage.VALIDATION
            validated = validate_reviewer_json(result.content)
            stage = AssertionStage.CONVERSION
            findings = _json_to_state_findings(
                validated,
                "test-assertion",
                backend=backend.name if backend else None,
            )
            outcome = AssertionOutcome(
                AssertionStatus.COMPLETED_FINDINGS if findings else AssertionStatus.COMPLETED_EMPTY,
                len(findings),
            )
    # Let memory exhaustion abort the review rather than degrade it; an empty
    # finding list is indistinguishable from a genuinely clean assertion review.
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - degradation path, review fails open
        timed_out = stage is AssertionStage.INVOCATION and (
            isinstance(exc, TimeoutError) or (isinstance(exc, LLMInvokeError) and exc.is_timeout)
        )
        findings = []
        outcome = AssertionOutcome(
            AssertionStatus.FAILED,
            None,
            stage,
            AssertionKind.TIMEOUT if timed_out else AssertionKind.ERROR,
        )
    # Notification errors belong to the caller, not the model's failure path.
    if on_outcome is not None:
        on_outcome(outcome.legacy_outcome())
    if on_result is not None:
        on_result(outcome)
    return findings


def _run_test_assertion_phase(
    diff_text: str,
    backend: Optional[BackendConfig] = None,
) -> AssertionOutcome | None:
    """Show the full post-review phase, including advisory output."""
    from . import progress

    started = time.monotonic()
    progress.emit("test-assertion phase start")
    outcome = "aborted"
    findings: list = []
    results: list[AssertionOutcome] = []
    legacy_results: list[str] = []
    result: AssertionOutcome | None = None
    interrupted = False
    try:
        findings = _run_test_assertion_review(
            diff_text,
            backend,
            on_outcome=legacy_results.append,
            on_result=results.append,
        )
        for finding in findings:
            sys.stderr.write("[test-assertion] %s\n" % finding.description)
        if len(results) == 1 and type(results[0]) is AssertionOutcome:
            candidate = results[0]
            try:
                metadata = AssertionOutcome.to_metadata(candidate)
            except (TypeError, ValueError, AttributeError):
                metadata = None
            if metadata is not None:
                count = metadata["finding_count"]
                if count == len(findings) or (count is None and not findings):
                    result = candidate
        if result is None:
            result = AssertionOutcome(
                AssertionStatus.FAILED,
                None,
                AssertionStage.REPORTING,
                AssertionKind.INCONSISTENT_OUTCOME,
            )
        outcome = AssertionOutcome.legacy_outcome(result)
    except (KeyboardInterrupt, asyncio.CancelledError, MemoryError):
        interrupted = True
        # Human-readable only: do not reload state or publish a completed
        # review while unwinding. Keep this literal bounded even on OOM.
        try:
            sys.stderr.write("code-forge: test_assertion=interrupted stage=reporting kind=interrupted\n")
            sys.stderr.flush()
        except BaseException:  # noqa: BLE001, S110 -- Preserve the entering fatal exception.
            pass
        raise
    finally:
        if not interrupted:
            diagnostic = ""
            if result is not None and result.stage is not None:
                diagnostic = " stage=%s kind=%s" % (result.stage.value, result.kind.value)
            elapsed_s = time.monotonic() - started
            progress.emit(
                "test-assertion phase %s: findings=%d elapsed=%.1fs%s"
                % (outcome, len(findings), elapsed_s, diagnostic)
            )
            if result is not None:
                emit_assertion_metrics(result, elapsed_s=elapsed_s)
    return result


def _skip_test_assertion_phase(kind: AssertionKind) -> AssertionOutcome:
    outcome = AssertionOutcome(AssertionStatus.SKIPPED, None, AssertionStage.ELIGIBILITY, kind)
    emit_assertion_metrics(outcome)
    return outcome


def _handle_smoke_run(args, cwd: Path) -> int:
    """Handle ``code-forge smoke-run`` subcommand.

    Executes the user-supplied command, captures stdout+stderr, writes a
    smoke receipt keyed by the current diff content-hash. Exits with the
    command's exit code (passthrough).

    Surface name sanitization: any character outside [a-zA-Z0-9_-] is
    replaced with a dash (T-20-06: no path-traversal in receipt filename).

    Args:
        args: parsed argparse namespace with .surface, .target, .command.
        cwd: current working directory.

    Returns:
        int: the command's exit code (or 2 on usage error).
    """
    import datetime
    import re
    import shlex
    from .runtime import write_smoke_receipt

    # Strip leading "--" separator if present (argparse REMAINDER convention)
    cmd_args = list(args.command or [])
    if cmd_args and cmd_args[0] == "--":
        cmd_args = cmd_args[1:]

    if not cmd_args:
        print(
            "code-forge smoke-run: error: no command specified\n"
            "Usage: code-forge smoke-run [--surface NAME] [--target REF] -- CMD [ARGS...]",
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR

    # Sanitize surface name: replace non-[a-zA-Z0-9_-] with dash (T-20-05/F5).
    raw_surface = args.surface or "default"
    surface = re.sub(r"[^a-zA-Z0-9_\-]", "-", raw_surface)

    # Compute repo root via git rev-parse
    try:
        _gr = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            check=False,
            env=git_subprocess_env(),
        )
        if _gr.returncode == 0:
            repo_root = Path(_gr.stdout.strip())
        else:
            repo_root = cwd
    except OSError:
        repo_root = cwd

    # Compute current diff for hash keying
    target = getattr(args, "target", "HEAD") or "HEAD"
    try:
        _diff = subprocess.run(
            machine_diff_command(target),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=repo_root,
            check=False,
            env=git_subprocess_env(keep_index=True),
        )
        diff_text = _diff.stdout if _diff.returncode == 0 else ""
    except OSError:
        diff_text = ""

    receipts_dir = repo_root / ".code-forge" / "smoke-receipts"

    # Execute the user command (shell=False; user owns the command -- T-20-06)
    smoke_timeout = getattr(args, "timeout", 300) or 300
    try:
        _result = subprocess.run(
            cmd_args,
            capture_output=True,
            text=False,
            cwd=cwd,
            timeout=smoke_timeout,
        )
    except subprocess.TimeoutExpired:
        print(
            "code-forge smoke-run: command timed out after %d seconds" % smoke_timeout,
            file=sys.stderr,
        )
        return EXIT_TIMEOUT
    except FileNotFoundError:
        print(
            "code-forge smoke-run: command not found: %s" % cmd_args[0],
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR
    except (OSError, ValueError) as exc:
        print(
            "code-forge smoke-run: error running command: %s" % exc,
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR

    exit_code = _result.returncode
    transcript = _result.stdout + _result.stderr
    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cmd_str = " ".join(shlex.quote(a) for a in cmd_args)

    try:
        receipt_path = write_smoke_receipt(
            receipts_dir=receipts_dir,
            diff_text=diff_text,
            surface=surface,
            command=cmd_str,
            exit_code=exit_code,
            transcript=transcript,
            timestamp=timestamp,
        )
        status = "VERIFIED" if exit_code == 0 else "FAILED"
        print(
            "smoke-run: %s [surface=%s] -> %s" % (status, surface, receipt_path),
            file=sys.stderr,
        )
    except OSError as exc:
        print(
            "code-forge smoke-run: warning: could not write receipt: %s" % exc,
            file=sys.stderr,
        )

    return exit_code


def _arm_env_overrides(args) -> dict:
    """Settings this eval arm imposes on the reviews it runs.

    Two jobs. It carries the arm's knobs to the pool workers by value,
    because forkserver children snapshot the environment when the server
    starts and would otherwise all run at whichever arm went first. And it
    declares those knobs in FORGE_ARM_REQUIRES, so the runner refuses to
    spend a review whose environment lost one rather than producing a
    plausible run at forge's defaults.

    Only knobs the arm actually varies are declared. The falsification
    engine and round cap come from the environment the operator set for the
    whole arm, so they are claimed only when present -- claiming an unset
    knob would fail every ordinary eval run.
    """
    overrides = {
        "FORGE_CLEAN_ROUND_THRESHOLD": str(args.arm_depth),
    }
    claimed = ["FORGE_CLEAN_ROUND_THRESHOLD"]
    for knob in ("FORGE_FALSIFICATION_ENGINE", "FORGE_MAX_TOTAL_ROUNDS"):
        value = os.environ.get(knob, "").strip()
        if value:
            overrides[knob] = value
            claimed.append(knob)
    overrides["FORGE_ARM_REQUIRES"] = ",".join(claimed)
    return overrides


def _run_eval(args) -> int:
    """Handle ``code-forge eval`` subcommand.

    Loads the corpus manifest, replays each entry through the pipeline,
    computes summary, prints table to stderr, optionally writes JSON.

    Returns EXIT_PASS (0) on success, EXIT_CLI_ERROR (2) on bad args or
    missing/malformed corpus. Does NOT raise CliError (non-review
    subcommand convention, matches gate-check/mutation-check).
    """
    # Validate --runs (must be >= 1 if provided)
    if args.runs is not None and args.runs < 1:
        print("--runs must be >= 1", file=sys.stderr)
        return EXIT_CLI_ERROR

    # Validate --jobs (must be >= 1).  Mirrors the --runs check above:
    # guard on identity first so a caller that never set the attribute
    # (or set it to a sentinel) does not reach the comparison.
    jobs = getattr(args, "jobs", None)
    if not isinstance(jobs, int):
        jobs = 1
    if jobs < 1:
        print("--jobs must be >= 1", file=sys.stderr)
        return EXIT_CLI_ERROR

    arm_depth = getattr(args, "arm_depth", 1)
    if not isinstance(arm_depth, int):
        arm_depth = 1
    if arm_depth < 1:
        print("--arm-depth must be >= 1", file=sys.stderr)
        return EXIT_CLI_ERROR

    # --fresh only means anything against a ledger. Silently doing
    # nothing lets a user believe they cleared state that was never
    # there; three review passes flagged this independently. Checked
    # here with the other argument validation rather than after the
    # corpus loads, because a contradictory pair of flags should fail
    # before any work starts.
    #
    # `is True` rather than truthiness: argparse store_true gives a real
    # bool, and a test double's auto-attribute is truthy but carries no
    # intent. Same identity-before-value shape as the guards above.
    _resume_log = getattr(args, "resume_log", None)
    if not isinstance(_resume_log, Path) and (getattr(args, "fresh", False) is True):
        print(
            "--fresh has no effect without --resume-log (there is no ledger to discard)",
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR

    # Lazy imports (cli.py convention)
    from .eval.corpus import load_corpus
    from .eval.runner import replay_entry
    from .eval.scorer import EvalResult, compute_summary, format_table, write_json_report

    # Load backend config through the trust guard (same path as review).
    # Do NOT read gate.yaml raw here; that bypasses the trust check (SEC-02).
    # _run_eval must not raise CliError (non-review convention); catch it here.
    _gate_path = Path.cwd() / ".code-forge" / "gate.yaml"
    try:
        _eval_cfgs, _eval_gd = _load_gate_backends(_gate_path)
        _eval_cfgs = _merge_user_into(_eval_cfgs, _eval_gd)
    except CliError as _exc:
        print(
            "Warning: could not load gate.yaml backend config: %s" % _exc,
            file=sys.stderr,
        )
        _eval_cfgs = []
        _eval_gd = {}
    # Hand the harness the backend's ORIGINAL yaml entry, not asdict of the
    # parsed dataclass. asdict emits all 26 fields including defaults and
    # internal names (env_set, env_unset), and the loader rejects both those
    # names and any field that does not apply to the backend's type -- so
    # the harness would write a gate.yaml that forge itself refuses to read,
    # leaving the child with no backend and the entry scored as a reviewer
    # that found nothing. The source entry already parsed once, by
    # definition.
    _backend_config = None
    from .user_config import load_user_backends as _load_user_raw

    for _source in (_eval_gd.get("backends", {}), _load_user_raw() or {}):
        _entry = _source.get(args.backend) if isinstance(_source, dict) else None
        if isinstance(_entry, dict):
            _backend_config = dict(_entry)
            break

    # Fail here rather than let the harness substitute its placeholder
    # backend (localhost:0). A typo in --backend would otherwise run the
    # whole corpus against a port nothing listens on, and the operator
    # would be told the reviewer connected to nothing -- not that the
    # backend they named does not exist (R2-F2, R3-F5).
    if _backend_config is None:
        print(
            "unknown backend: %s. Not present in %s or in the user config." % (args.backend, _gate_path),
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR

    # Load corpus
    try:
        entries = load_corpus(args.corpus)
    except FileNotFoundError:
        print(
            "corpus not found: %s" % args.corpus,
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR
    except ValueError as exc:
        print("corpus error: %s" % exc, file=sys.stderr)
        return EXIT_CLI_ERROR

    # Replay entries (serial or parallel depending on --jobs)
    corpus_dir = args.corpus.parent

    # Resume: drop entries this arm already recorded, and append each
    # outcome as it lands so a kill costs one entry rather than the run.
    # Type-guard rather than identity-guard: a caller that hands us an
    # object with every attribute (a test double, say) would otherwise
    # satisfy "is not None" and take the ledger path with a value that
    # is not a path. Same shape as the --jobs check above.
    resume_log = getattr(args, "resume_log", None)
    if not isinstance(resume_log, Path):
        resume_log = None
    arm_engine = getattr(args, "arm_engine", "real")
    if not isinstance(arm_engine, str):
        arm_engine = "real"

    from .eval.ledger_jsonl import (
        ResumeKey,
        append_record,
        load_state,
        make_record,
    )

    def _ledger_key(entry):
        return ResumeKey(
            entry_id=entry.name,
            depth=arm_depth,
            engine=arm_engine,
            backend=args.backend,
        )

    if resume_log is not None:
        if getattr(args, "fresh", False):
            # unlink(missing_ok=True) rather than exists()-then-unlink:
            # the two-step form races a concurrent writer and raises
            # FileNotFoundError if anything removes the file in between.
            resume_log.unlink(missing_ok=True)
        else:
            try:
                done, torn = load_state(resume_log)
            except ValueError as exc:
                print("Resume ledger unusable: %s" % exc, file=sys.stderr)
                return EXIT_CLI_ERROR
            if torn:
                print(
                    "Resume ledger had a torn trailing line; that entry will be re-run.",
                    file=sys.stderr,
                )
            before = len(entries)
            entries = [e for e in entries if _ledger_key(e) not in done]
            if before != len(entries):
                print(
                    "Resuming: %d of %d entries already recorded." % (before - len(entries), before),
                    file=sys.stderr,
                )

    def _record(entry, result, wall_s=0.0, error=None):
        """Append one outcome to the ledger, if resuming is enabled."""
        if resume_log is None:
            return
        if error is not None:
            append_record(
                resume_log,
                make_record(
                    _ledger_key(entry),
                    "SKIPPED",
                    wall_s=wall_s,
                    skipped_reason=str(error)[:400],
                ),
            )
            return
        if result is None:
            # The success path needs a result. Current call sites pass
            # error= when result is None; this makes the invariant loud
            # instead of crashing on None.actual_verdict later.
            raise TypeError(
                "_record needs a result when error is None (entry %s)" % getattr(entry, "name", entry)
            )
        append_record(
            resume_log,
            make_record(
                _ledger_key(entry),
                result.actual_verdict,
                runs=result.runs,
                caught=result.caught_count,
                wall_s=wall_s,
                skipped_reason=result.skipped_reason or "",
                # 58-4 compares arms on findings rather than verdicts: a capped
                # arm exits ESCALATED where a gated one may exit PASS, so a
                # verdict comparison would measure the cap. None when the entry
                # carried no finding-level expectations to score against.
                findings=(
                    (result.finding_hits, result.finding_misses, result.finding_fps)
                    if result.finding_runs
                    else None
                ),
            ),
        )

    if jobs > 1:
        from .eval.pool import run_pool

        # Phase 58 runs three depth arms concurrently for ~30 hours, so a
        # progress line has to say which arm it belongs to and roughly how
        # much of that arm is left. Without the label, three interleaved
        # streams of "[7/150]" on one terminal are unreadable; without the
        # estimate, a wedged pool looks exactly like a slow one until the
        # per-entry timeout fires hours later.
        #
        # The label reuses the arm coordinates already recorded in the
        # ledger, so a progress line and a ledger row name the same arm.
        _run_label = "d%s/%s" % (args.arm_depth, args.arm_engine)
        _t_start = time.monotonic()

        def _progress(done, total, name, wall_s, pool_entry=None):
            elapsed = time.monotonic() - _t_start
            # Mean over completed entries, not this entry's wall time: entry
            # cost varies several-fold, so the last one is a poor predictor.
            remaining = ""
            if done:
                eta_s = (elapsed / done) * (total - done)
                remaining = "  ~%.1fh left" % (eta_s / 3600.0)
            print(
                "  [%s] [%d/%d] %s (%.1fs)%s" % (_run_label, done, total, name, wall_s, remaining),
                file=sys.stderr,
            )
            # Record here rather than after run_pool returns. run_pool only
            # returns once every entry is finished, so a ledger written from
            # its result list is empty for the whole run: a 150-entry arm
            # killed at entry 149 resumed from zero. Measured on the first
            # 58-3 launch -- three entries complete, ledger file not even
            # created. The resume machinery from 58-2 is only as useful as
            # the point at which rows reach disk.
            if pool_entry is None:
                return
            if pool_entry.hung:
                _record(
                    pool_entry.entry,
                    None,
                    wall_s,
                    error=pool_entry.error or "hung",
                )
            elif pool_entry.error:
                _record(pool_entry.entry, None, wall_s, error=pool_entry.error)
            elif pool_entry.result is not None:
                _record(pool_entry.entry, pool_entry.result, wall_s)

        pool_results = run_pool(
            entries,
            corpus_dir=corpus_dir,
            backend_name=args.backend,
            runs=args.runs,
            backend_config=_backend_config,
            jobs=jobs,
            progress_cb=_progress,
            # Passed rather than inherited: forkserver children snapshot the
            # environment when the server starts, so setting this here in the
            # parent reaches the first arm's workers and no later arm's.
            env_overrides=_arm_env_overrides(args),
        )
        results = []
        # The ledger is written from _progress as each entry lands, so this
        # loop only builds the in-memory result list for the report.
        for pe in pool_results:
            if pe.hung:
                # Hung entry: record as SKIPPED so it counts in the
                # report but does not distort verdicts.
                results.append(
                    EvalResult(
                        entry=pe.entry,
                        actual_verdict="SKIPPED",
                        runs=0,
                        caught_count=0,
                        skipped_reason=pe.error or "hung",
                    )
                )
            elif pe.error:
                results.append(
                    EvalResult(
                        entry=pe.entry,
                        actual_verdict="SKIPPED",
                        runs=0,
                        caught_count=0,
                        skipped_reason=pe.error,
                    )
                )
            else:
                results.append(pe.result)
    else:
        results = []
        for entry in entries:
            _t0 = time.monotonic()
            try:
                result = replay_entry(
                    entry,
                    corpus_dir=corpus_dir,
                    backend_name=args.backend,
                    runs=args.runs,
                    backend_config=_backend_config,
                )
            except MemoryError:
                raise
            except Exception as exc:  # noqa: BLE001 - degradation path, named
                # Pool path records a consistent raise as SKIPPED so
                # resume's retry cap can stop it. Serial used to crash
                # before _record, so a resume restarted the same entry
                # forever. Same contract now: record, continue.
                #
                # One reason string, used for both the in-memory result
                # and the ledger row: two str(exc) calls on the same
                # exception agree today, but a caller reading the report
                # and the ledger side by side should not have to assume
                # that. Truncated once, at the same width _record uses.
                wall_s = time.monotonic() - _t0
                reason = str(exc)[:400]
                result = EvalResult(
                    entry=entry,
                    actual_verdict="SKIPPED",
                    runs=0,
                    caught_count=0,
                    skipped_reason=reason,
                )
                results.append(result)
                _record(entry, None, wall_s, error=reason)
                continue
            results.append(result)
            _record(entry, result, time.monotonic() - _t0)

    # Compute summary + output
    summary = compute_summary(results)
    print(format_table(summary), file=sys.stderr)

    if args.output is not None:
        write_json_report(summary, args.output)

    return EXIT_PASS


def _run_trust(args, cwd: Path) -> int:
    """Handle ``code-forge trust`` subcommand.

    Bare trust: mark current repo's gate.yaml as trusted.
    --status: show trust state for current repo.
    --revoke: remove the repo entry from trusted.json.
    """
    import yaml as _y
    from .trust import (
        find_dangerous_fields,
        lens_trust_state,
        record_trust,
        record_trust_contracts,
        revoke_trust,
        revoke_trust_contracts,
        stored_lens_hash,
        trust_status,
        trust_status_contracts,
    )
    from .workspace import resolve_workspace

    # Same resolution doctor and the MCP server use: an ancestor
    # gate.yaml owns the workspace, so trust issued from a
    # subdirectory must reach it instead of erroring on a cwd join.
    workspace = resolve_workspace(cwd, os.environ)
    gate_yaml_path = workspace / ".code-forge" / "gate.yaml"
    cwd_abs = cwd.resolve()
    # Mutating paths announce the climb; --status stays silent.
    off_root_warning = None
    if workspace != cwd_abs:
        off_root_warning = (
            "Warning: cwd %s is not the workspace root %s; "
            "the gate.yaml there is the mutation target" % (cwd_abs, workspace)
        )
    try:
        with open(gate_yaml_path, "r", encoding="utf-8") as _f:
            gd = _y.safe_load(_f)
    except FileNotFoundError:
        print(
            "gate.yaml not found at %s" % gate_yaml_path,
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR
    except _y.YAMLError as exc:
        print(
            "gate.yaml parse error: %s" % exc,
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR

    if gd is None or not isinstance(gd, dict):
        print(
            "gate.yaml is empty or invalid",
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR

    contracts_yaml_path = workspace / ".code-forge" / "contracts.yaml"

    if args.status:
        s = trust_status(gate_yaml_path, gd)
        print("Trusted: %s" % s.trusted, file=sys.stderr)
        print(
            "Stored hash: %s" % (s.stored_hash or "(none)"),
            file=sys.stderr,
        )
        print("Current hash: %s" % s.current_hash, file=sys.stderr)
        print("Path: %s" % s.gate_yaml_path, file=sys.stderr)
        # Lens lines appear only once lenses are in play (the key is in
        # gate.yaml or a lens hash was stored), so the output for a gate.yaml
        # that never mentions lenses is the same as before lenses existed.
        lens_hash = stored_lens_hash(gate_yaml_path)
        if "review_lenses" in gd or lens_hash:
            print(
                "Lens hash: %s" % (lens_hash or "(none)"),
                file=sys.stderr,
            )
            print(
                "Review lenses: %s" % lens_trust_state(gate_yaml_path, gd),
                file=sys.stderr,
            )
        if contracts_yaml_path.is_file():
            from .contract_loader import resolve_contract_specs

            resolved_specs = resolve_contract_specs(
                contracts_yaml_path,
                workspace,
            )
            trust_contents = [(abs_path, content) for _, _, abs_path, content, _ in resolved_specs]
            cs = trust_status_contracts(
                contracts_yaml_path,
                trust_contents,
            )
            print(
                "Contracts trusted: %s" % cs.trusted,
                file=sys.stderr,
            )
            print(
                "Contracts hash: %s" % (cs.stored_hash or "(none)"),
                file=sys.stderr,
            )
        return EXIT_PASS

    if args.revoke:
        if off_root_warning:
            print(off_root_warning, file=sys.stderr)
        # Announce the target before the store changes so a revoke
        # issued from a subdirectory is auditable.
        print(
            "Revoking trust at %s" % gate_yaml_path,
            file=sys.stderr,
        )
        revoke_trust(gate_yaml_path)
        print(
            "Trust revoked for %s" % gate_yaml_path,
            file=sys.stderr,
        )
        if contracts_yaml_path.is_file():
            revoke_trust_contracts(contracts_yaml_path)
            print(
                "Contracts trust revoked for %s" % contracts_yaml_path,
                file=sys.stderr,
            )
        return EXIT_PASS

    from .kernel_context import validate_kernel_context

    try:
        kernel_cfg = validate_kernel_context(gd.get("kernel_context", {}))
    except ValueError as exc:
        print(f"code-forge: error: {exc}", file=sys.stderr)
        return EXIT_CLI_ERROR

    # Guard: trust must authorize at least one configured purpose.
    backends_raw = gd.get("backends")
    has_backends = backends_raw and not (
        isinstance(backends_raw, dict) and all(v is None for v in backends_raw.values())
    )
    has_focus = isinstance(gd.get("review_focus"), str) and gd["review_focus"].strip()
    has_lenses = gd.get("review_lenses") is True
    if not has_backends and not has_focus and not has_lenses and "kernel_context" not in gd:
        print(
            "No backends or review_focus configured in this gate.yaml. Configure at least one.",
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR

    # Bare trust: display dangerous fields, then record trust.
    dangers = find_dangerous_fields(gd)
    if dangers:
        print("Sensitive fields (review before trusting):", file=sys.stderr)
        for bname, fname, fvalue in dangers:
            print(
                "  %s.%s = %s" % (bname, fname, fvalue),
                file=sys.stderr,
            )
    if off_root_warning:
        print(off_root_warning, file=sys.stderr)
    # Announce the target before the store changes so a trust issued
    # from a subdirectory is auditable.
    print("Trusting %s" % gate_yaml_path, file=sys.stderr)
    record_trust(gate_yaml_path, gd)
    if has_lenses:
        print(
            "review_lenses: true changes the baseline review prompts for this repo.",
            file=sys.stderr,
        )
    if "kernel_context" in gd:
        from .trust import record_kernel_context_trust

        print(
            f"Kernel context: enabled={kernel_cfg.enabled} defconfig={kernel_cfg.defconfig} "
            f"workspace={workspace.resolve()}",
            file=sys.stderr,
        )
        record_kernel_context_trust(gate_yaml_path, workspace, kernel_cfg)
    print("Trusted: %s" % gate_yaml_path, file=sys.stderr)
    if contracts_yaml_path.is_file():
        from .contract_loader import resolve_contract_specs

        resolved_specs = resolve_contract_specs(
            contracts_yaml_path,
            workspace,
        )
        trust_contents = [(abs_path, content) for _, _, abs_path, content, _ in resolved_specs]
        record_trust_contracts(contracts_yaml_path, trust_contents)
        print(
            "Contracts trusted: %s" % contracts_yaml_path,
            file=sys.stderr,
        )
    return EXIT_PASS


def _run_ledger(args, cwd: Path) -> int:
    """Handle ``code-forge ledger {mark,adjudicate,list}`` subcommand.

    Returns EXIT_PASS (0) on success, EXIT_CLI_ERROR (2) on validation
    failure or I/O error. Non-review subcommand convention (no CliError).
    """
    from datetime import datetime, timezone
    from .ledger import (
        LedgerRow,
        TerminalState,
        append_row,
        iter_rows,
        resolve_ledger_root,
    )

    if not args.ledger_command:
        print(
            "code-forge ledger: subcommand required (mark | adjudicate | list)",
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR

    _INVALID_KEY = object()

    def _claim_scopes(rows):
        """Latest valid row per (fingerprint, claim key); unkeyed ESCAPED clears prior keys."""
        scopes = {}
        for row in rows:
            key = row.suppression_key if type(row.suppression_key) is str else _INVALID_KEY
            fp_scopes = scopes.setdefault(row.fingerprint, {})
            fp_scopes[key] = row
            if key == "" and row.terminal_state == TerminalState.ESCAPED:
                for prior in [k for k in fp_scopes if type(k) is str and k]:
                    del fp_scopes[prior]
        return scopes

    ledger_root = resolve_ledger_root(cwd)

    if args.ledger_command == "mark":
        # Validate terminal_state
        try:
            state = TerminalState(args.terminal_state.upper())
        except ValueError:
            valid = ", ".join(s.value for s in TerminalState if s != TerminalState.UNADJUDICATED)
            print(
                "code-forge ledger mark: terminal_state must be one of: %s" % valid,
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        if state == TerminalState.UNADJUDICATED:
            print(
                "code-forge ledger mark: terminal_state must be one of: FIXED, DISPROVED, DUPLICATE, ESCAPED",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        # --new is reserved for DUPLICATE / ESCAPED (escapes from outside
        # a run). FIXED / DISPROVED must originate from the state machine
        # via _write_ledger_rows, not from a manual mark.
        if args.is_new and state not in (TerminalState.DUPLICATE, TerminalState.ESCAPED):
            print(
                "code-forge ledger mark: --new is reserved for "
                "DUPLICATE / ESCAPED (escapes from outside runs); "
                "FIXED / DISPROVED must originate from a real review",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        # If not --new, fingerprint must already exist in ledger
        if not args.is_new:
            existing = {r.fingerprint for r in iter_rows(ledger_root)}
            if args.fingerprint not in existing:
                print(
                    "code-forge ledger mark: fingerprint %r not in ledger "
                    "(pass --new for escapes)" % args.fingerprint,
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR

        # --file and --line travel together: a half-specified location
        # is worse than none (same shape as the base-sha/head-sha pair
        # below).
        if (args.file is None) != (args.line is None):
            print(
                "code-forge ledger mark: --file and --line must be provided together (or both omitted)",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        # A --new row (DUPLICATE/ESCAPED) has no prior ledger entry to
        # inherit a location or claim from, so this is the one point
        # where omitting them loses the data permanently. A re-ruling
        # on an existing fingerprint already has that data on an
        # earlier row, so it stays optional there.
        #
        # Reconciling with machine.py's _write_ledger_rows, which
        # returns 0 rows rather than write a placeholder SHA (the "no
        # placeholder/empty values" invariant in its docstring): that
        # guards against fabricating a fact that isn't true, a commit
        # relationship that never happened. A re-ruling below that
        # omits --file/--line/--axis-claim still writes file=""/
        # line=0/axis_claim="manual", but fabricates nothing new: the
        # ledger is append-only and `ledger list` prints every row, so
        # the real location and claim already live on the row that
        # first created this fingerprint (always real now, either
        # through this --new path or through machine.py's own
        # f.file/derive_claim_type). A re-ruling row's payload is the
        # state transition, not the location, so it has nothing real
        # of its own to add there.
        if args.is_new:
            missing = [
                flag
                for flag, val in (
                    ("--file", args.file),
                    ("--line", args.line),
                    ("--axis-claim", args.axis_claim),
                )
                if val is None
            ]
            if missing:
                print(
                    "code-forge ledger mark: %s required with --new (an "
                    "escape/duplicate row has no prior run to inherit a "
                    "location or claim from)" % ", ".join(missing),
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR

        if args.line is not None and args.line <= 0:
            print(
                "code-forge ledger mark: --line must be a positive integer, got: %d" % args.line,
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        if args.axis_claim is not None and not args.axis_claim.strip():
            print(
                "code-forge ledger mark: --axis-claim must not be empty",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        # --file must resolve inside the repo (same traversal guard as
        # --whole-file, applied to a single path here).
        file_value = ""
        if args.file is not None:
            file_arg = Path(args.file)
            if file_arg.is_absolute():
                print(
                    "code-forge ledger mark: --file must be relative, got: %s" % args.file,
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR
            resolved = (cwd / file_arg).resolve()
            try:
                rel = resolved.relative_to(cwd.resolve())
            except ValueError:
                print(
                    "code-forge ledger mark: --file escapes repo root: %s" % args.file,
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR
            if str(rel) == ".":
                print(
                    "code-forge ledger mark: --file must not be empty",
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR
            file_value = rel.as_posix()

        # Resolve SHAs: both explicit OR neither (defaults to HEAD/HEAD).
        # Asymmetric --head-sha without --base-sha is rejected to keep
        # Phase 44 diff extraction meaningful (empty base..head diff).
        if (args.base_sha is None) != (args.head_sha is None):
            print(
                "code-forge ledger mark: --base-sha and --head-sha must "
                "be provided together (or both omitted to default to "
                "current HEAD)",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        if args.base_sha is not None and args.head_sha is not None:
            base_sha = args.base_sha
            head_sha = args.head_sha
        else:
            try:
                head_sha = _git_head(cwd)
                base_sha = head_sha
            except Exception:  # noqa: BLE001
                print(
                    "code-forge ledger mark: could not resolve git SHAs; "
                    "pass --base-sha and --head-sha explicitly",
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR

        # Validate SHA format (40-hex).
        for name, val in (("base-sha", base_sha), ("head-sha", head_sha)):
            if len(val) != 40 or not all(c in "0123456789abcdefABCDEF" for c in val):
                print(
                    "code-forge ledger mark: %s %r is not a valid 40-hex git SHA" % (name, val),
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR

        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        append_row(
            ledger_root,
            LedgerRow(
                fingerprint=args.fingerprint,
                repo_root=str(ledger_root.resolve()),
                base_sha=base_sha,
                head_sha=head_sha,
                file=file_value,
                line=args.line if args.line is not None else 0,
                axis_claim=args.axis_claim if args.axis_claim is not None else "manual",
                pass_provenance="manual",
                terminal_state=state,
                evidence_class=args.evidence,
                ts=ts,
            ),
        )
        print(
            "ledger: marked %s as %s" % (args.fingerprint, state.value),
            file=sys.stderr,
        )
        return EXIT_PASS

    if args.ledger_command == "adjudicate":
        # Validate terminal_state
        try:
            state = TerminalState(args.terminal_state.upper())
        except ValueError:
            print(
                "code-forge ledger adjudicate: terminal_state must be one of: FIXED, DISPROVED, DUPLICATE, ESCAPED",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        if state == TerminalState.UNADJUDICATED:
            print(
                "code-forge ledger adjudicate: terminal_state must be one of: FIXED, DISPROVED, DUPLICATE, ESCAPED",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        def _adjudicate_error(message):
            print("code-forge ledger adjudicate: %s" % message, file=sys.stderr)
            return EXIT_CLI_ERROR

        rows = [r for r in iter_rows(ledger_root) if r.fingerprint == args.fingerprint]
        if not rows:
            return _adjudicate_error("fingerprint %r not in ledger" % args.fingerprint)

        scopes = _claim_scopes(rows)
        fp_scopes = scopes[args.fingerprint]
        exact_keys = [key for key in fp_scopes if type(key) is str and key]
        has_unkeyed = "" in fp_scopes
        selected_key = args.suppression_key
        if _INVALID_KEY in fp_scopes:
            return _adjudicate_error("%r has a non-string suppression_key row" % args.fingerprint)
        if selected_key is not None:
            if not selected_key:
                return _adjudicate_error("--suppression-key must be a nonempty exact key")
            if selected_key not in fp_scopes:
                if any(r.suppression_key == selected_key for r in rows):
                    return _adjudicate_error(
                        "suppression key %r for %r invalidated by unkeyed ESCAPED"
                        % (selected_key, args.fingerprint)
                    )
                return _adjudicate_error("suppression key %r not in ledger" % selected_key)
            latest_row = fp_scopes[selected_key]
        elif exact_keys and (has_unkeyed or len(exact_keys) > 1):
            note = " (unkeyed legacy claim cannot be selected safely)" if has_unkeyed else ""
            return _adjudicate_error(
                "%r has multiple claim scopes; pass --suppression-key from `ledger list --json`%s"
                % (args.fingerprint, note)
            )
        elif exact_keys:
            latest_row = fp_scopes[exact_keys[0]]
        else:
            latest_row = fp_scopes[""]

        if latest_row.terminal_state != TerminalState.UNADJUDICATED:
            print(
                "code-forge ledger adjudicate: latest state for %r is %s (already terminal)"
                % (args.fingerprint, latest_row.terminal_state.value),
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        if (args.base_sha is None) != (args.head_sha is None):
            print(
                "code-forge ledger adjudicate: --base-sha and --head-sha must "
                "be provided together (or both omitted to inherit from source row)",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

        if args.base_sha is not None and args.head_sha is not None:
            base_sha = args.base_sha
            head_sha = args.head_sha
            for name, val in (("base-sha", base_sha), ("head-sha", head_sha)):
                if len(val) != 40 or not all(c in "0123456789abcdefABCDEF" for c in val):
                    print(
                        "code-forge ledger adjudicate: %s %r is not a valid 40-hex "
                        "git SHA" % (name, val),
                        file=sys.stderr,
                    )
                    return EXIT_CLI_ERROR
        else:
            base_sha = latest_row.base_sha
            head_sha = latest_row.head_sha

        same_review = (base_sha, head_sha) == (latest_row.base_sha, latest_row.head_sha)
        if latest_row.suppression_key and not same_review and (len(exact_keys) > 1 or has_unkeyed):
            return _adjudicate_error("cannot change review SHAs for keyed claim with siblings")

        file_value = latest_row.file
        line_value = latest_row.line
        axis_claim_value = latest_row.axis_claim
        repo_root_value = latest_row.repo_root or str(ledger_root.resolve())
        version_sensitive_value = latest_row.version_sensitive
        evidence_value = args.evidence

        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        append_row(
            ledger_root,
            LedgerRow(
                fingerprint=args.fingerprint,
                repo_root=repo_root_value,
                base_sha=base_sha,
                head_sha=head_sha,
                file=file_value,
                line=line_value,
                axis_claim=axis_claim_value,
                pass_provenance="adjudicated",
                terminal_state=state,
                evidence_class=evidence_value,
                ts=ts,
                version_sensitive=version_sensitive_value,
                backend=latest_row.backend,
                ctx_graph_triage=latest_row.ctx_graph_triage,
                ctx_contract=latest_row.ctx_contract,
                ctx_whole_file=latest_row.ctx_whole_file,
                ctx_canary=latest_row.ctx_canary,
                suppression_key=latest_row.suppression_key if same_review else "",
            ),
        )
        print(
            "ledger: adjudicated %s as %s (file=%s line=%d axis_claim=%s base_sha=%s head_sha=%s)"
            % (
                args.fingerprint,
                state.value,
                file_value,
                line_value,
                axis_claim_value,
                base_sha,
                head_sha,
            ),
            file=sys.stderr,
        )
        return EXIT_PASS

    if args.ledger_command == "list":
        rows = list(iter_rows(ledger_root))
        if args.fingerprint:
            rows = [r for r in rows if r.fingerprint == args.fingerprint]
        if getattr(args, "unadjudicated_only", False):
            scopes = _claim_scopes(rows)
            rows = [
                row
                for fp_scopes in scopes.values()
                for key, row in fp_scopes.items()
                if type(key) is str and row.terminal_state == TerminalState.UNADJUDICATED
            ]

        if args.as_json:
            payload = [
                {
                    **r.__dict__,
                    "terminal_state": r.terminal_state.value,
                }
                for r in rows
            ]
            print(json.dumps(payload, indent=2))
        else:
            print("ts\tfingerprint\tterminal_state\tevidence_class\tfile:line\tpass_provenance")
            for r in rows:
                print(
                    "%s\t%s\t%s\t%s\t%s:%d\t%s"
                    % (
                        r.ts,
                        r.fingerprint,
                        r.terminal_state.value,
                        r.evidence_class,
                        r.file,
                        r.line,
                        r.pass_provenance,
                    )
                )
        return EXIT_PASS

    if args.ledger_command == "export-eval":
        from .eval.export import ExportError, export_eval

        out_dir = (
            Path(args.out_dir)
            if args.out_dir is not None
            else ledger_root / ".code-forge" / "eval-export"
        )
        repo_root_override = Path(args.repo_root).resolve() if args.repo_root else None
        if repo_root_override is not None:
            try:
                probe = subprocess.run(
                    ["git", "rev-parse", "--git-dir"],
                    cwd=str(repo_root_override),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    check=False,
                    env=git_subprocess_env(),
                )
            except (OSError, subprocess.TimeoutExpired):
                probe = None
            if probe is None or probe.returncode != 0:
                print(
                    "code-forge ledger export-eval: --repo-root is not a "
                    "git repository: %s" % args.repo_root,
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR
        try:
            summary = export_eval(
                ledger_root,
                out_dir,
                repo_root_override=repo_root_override,
                force=args.force,
            )
        except ExportError as exc:
            print("code-forge ledger export-eval: %s" % exc, file=sys.stderr)
            return EXIT_CLI_ERROR
        except OSError as exc:
            # Disk-full, read-only fs, permission denied mid-write: the
            # CLI surface reports a clean error, not a traceback.
            print(
                "code-forge ledger export-eval: export failed: %s" % exc,
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR
        print(
            "export-eval: %d emitted, %d unadjudicated, %d stale-sha, "
            "%d duplicate-excluded, %d empty-diff, %d dedup-collapsed "
            "(%d rows read)"
            % (
                summary.emitted,
                summary.unadjudicated_skipped,
                summary.stale_sha_skipped,
                summary.duplicate_excluded,
                summary.empty_diff_skipped,
                summary.dedup_collapsed,
                summary.total_rows_read,
            )
        )
        if summary.unadjudicated_skipped:
            print(
                "export-eval: %d UNADJUDICATED rows were not exported; "
                "run 'code-forge ledger adjudicate' to rule on them" % summary.unadjudicated_skipped,
                file=sys.stderr,
            )
        return EXIT_PASS

    print(
        "code-forge ledger: unknown subcommand %r" % args.ledger_command,
        file=sys.stderr,
    )
    return EXIT_CLI_ERROR


def _git_head(cwd: Path) -> str:
    """Return HEAD sha (raises on failure)."""
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=git_subprocess_env(),
    )
    if result.returncode != 0:
        raise RuntimeError("git rev-parse HEAD failed: %s" % result.stderr)
    return result.stdout.strip()


def _review_terminal_exit(exit_code: int, verdict: Optional[Verdict] = None) -> int:
    """Emit a terminal marker after the review command's synchronous work."""
    from . import progress

    if verdict is None:
        progress.emit("command done: exit=%d" % exit_code)
    else:
        progress.emit("command done: verdict=%s exit=%d" % (verdict.value, exit_code))
    return exit_code


def main() -> int:
    """Entry point. Returns exit code (int).

    setuptools entry-point shim calls sys.exit(main()).

    Subcommand routing:
      - review: existing pipeline (_run)
      - gate-check: gate_check.run_gate_check()
      - mutation-check: _run_mutation_check()
      - e2e-check: _run_e2e_check_cmd()
      - install-hooks: install_hooks.run_install_hooks()
      - None (bare forge): default to review for backward compat

    Backward compat for `forge a.py b.py`:
      If sys.argv doesn't start with a known subcommand, prepend 'review'
      to route positional args to the review subparser.
    """
    # Windows pipes are not UTF-16-safe (console handles are via PEP 528;
    # pipes are not).  Backslashreplace prevents CJK/emoji in findings
    # from crashing redirected output.  Guarded: sys.stdout can be None
    # (pythonw) or a non-TextIOWrapper object (embedded hosts, capture
    # fixtures) that has no reconfigure.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass
    parser = _build_parser()

    # Backward compat: detect if first arg is a known subcommand
    # If not, prepend 'review' to sys.argv for argparse
    known_subcommands = {
        "review",
        "daily-evidence",
        "scope-history",
        "diagnostic-history",
        "candidate-replay",
        "evidence-receipt-audit",
        "gate-check",
        "mutation-check",
        "e2e-check",
        "install-hooks",
        "install-skill",
        "verify",
        "detect",
        "resolve-outlet",
        "lenses",
        "init",
        "trust",
        "eval",
        "smoke-run",
        "setup-mcp",
        "ledger",
        "doctor",
    }
    argv = sys.argv[1:]  # skip program name

    # Filter out --version and --help which are on root parser
    non_flag_args = [a for a in argv if not a.startswith("-")]

    if non_flag_args and non_flag_args[0] not in known_subcommands:
        # First non-flag arg is not a subcommand, so prepend 'review'
        argv = ["review"] + argv

    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if e.code is not None else EXIT_CLI_ERROR

    # Backward compat: bare `forge` (no subcommand) defaults to review
    if args.subcommand is None:
        args.subcommand = "review"

    if args.subcommand == "daily-evidence":
        from .daily_evidence import run

        return run(args.request, args.request_sha256, args.output)

    if args.subcommand == "candidate-replay":
        from .candidate_replay import run

        return run(args.diff, args.diff_sha256, args.reply)

    if args.subcommand == "evidence-receipt-audit":
        from .evidence_receipt_audit import LocalSnapshot, run

        supplied = (args.source_repo, args.source_tree, args.source_scope)
        if any(value is not None for value in supplied):
            if any(value is None for value in supplied):
                print("code-forge: all explicit snapshot arguments are required", file=sys.stderr)
                return EXIT_CLI_ERROR
            snapshot = LocalSnapshot(*supplied)
        else:
            snapshot = None
        return run(args.packet, timeout_ms=args.timeout_ms, snapshot=snapshot)

    # Historical inspection never executes a review or grants current-run credit.
    if args.subcommand == "scope-history":
        try:
            from dataclasses import asdict
            from ._scope_history import read_ticket

            snapshot = read_ticket(args.ticket)
        except Exception:  # noqa: BLE001 -- Never print ticket paths or arbitrary reader exception text.
            print("code-forge: historical scope unavailable", file=sys.stderr)
            return EXIT_CLI_ERROR
        print(
            json.dumps(
                {
                    "kind": "historical-query-scope",
                    "current_run_credit": False,
                    "snapshot": asdict(snapshot),
                },
                sort_keys=True,
            )
        )
        return EXIT_PASS

    if args.subcommand == "diagnostic-history":
        try:
            from dataclasses import asdict
            from ._diagnostic_history import read_ticket

            snapshot = read_ticket(args.ticket)
        except Exception:  # noqa: BLE001 -- Never print ticket paths or arbitrary reader exception text.
            print("code-forge: historical diagnostic unavailable", file=sys.stderr)
            return EXIT_CLI_ERROR
        print(
            json.dumps(
                {
                    "kind": "historical-advisory-diagnostic",
                    "current_run_credit": False,
                    "analysis_state": snapshot.analysis_state,
                    "diagnostics": [asdict(item) for item in snapshot.diagnostics],
                },
                sort_keys=True,
            )
        )
        return EXIT_PASS

    # Route to subcommand handler
    if args.subcommand == "review":
        # This explicit experimental lane is deliberately dispatched before
        # normal backend/config/credential resolution. It cannot earn credit.
        if any(
            getattr(args, key, None) is not None
            for key in (
                "r7_local_menu",
                "r7_local_sem",
                "r7_local_role_groups",
                "r7_sem_sha256",
                "r7_menu_bytes",
                "r7_menu_scope",
            )
        ):
            from .r7_local_menu import run_cli

            return run_cli(argv, Path.cwd())

        from .llm_invoke import AuditPersistenceError, LLMInvokeError
        from .invocation_review import ReviewAuditDiagnostics

        audit_diagnostics = ReviewAuditDiagnostics()
        try:
            verdict = _run(args, env=os.environ, cwd=Path.cwd(), audit_diagnostics=audit_diagnostics)
        except CliError as exc:
            if audit_diagnostics.contains(exc):
                print("code-forge: audited review invocation failed", file=sys.stderr)
                return _review_terminal_exit(EXIT_CLI_ERROR)
            print("code-forge: error: %s" % exc, file=sys.stderr)
            if exc.remediation:
                print("Hint: %s" % exc.remediation, file=sys.stderr)
            return _review_terminal_exit(EXIT_CLI_ERROR)
        except AuditPersistenceError:
            # Its cause is private diagnostic data, not CLI output.
            print("code-forge: invocation audit incomplete; strict review blocked", file=sys.stderr)
            return _review_terminal_exit(EXIT_FAIL)
        except ForgeLockBusy as exc:
            if audit_diagnostics.contains(exc):
                print("code-forge: audited review invocation failed", file=sys.stderr)
                return _review_terminal_exit(EXIT_BUSY)
            print("code-forge: %s" % exc, file=sys.stderr)
            return _review_terminal_exit(EXIT_BUSY)
        except TimeoutBreaker as exc:
            if audit_diagnostics.contains(exc):
                print("code-forge: audited review invocation failed", file=sys.stderr)
                return _review_terminal_exit(EXIT_TIMEOUT)
            print("code-forge: %s" % exc, file=sys.stderr)
            return _review_terminal_exit(EXIT_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            if audit_diagnostics.contains(exc):
                print("code-forge: audited review invocation failed", file=sys.stderr)
                return _review_terminal_exit(
                    EXIT_CLI_ERROR if isinstance(exc, LLMInvokeError) else EXIT_FAIL
                )
            import traceback

            print("code-forge: unexpected error: %s" % exc, file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return _review_terminal_exit(EXIT_FAIL)
        except SystemExit as exc:
            if audit_diagnostics.contains(exc):
                print("code-forge: internal error in audited review invocation", file=sys.stderr)
                return _review_terminal_exit(EXIT_CLI_ERROR)
            # A SystemExit escaping the pipeline is a forge internal bug,
            # not a legitimate review outcome: it exits silently with
            # its own code (1 reads like FAIL) and leaves no receipts.
            # Convert it to a visible internal error with the traceback
            # showing the raise site.
            import traceback

            print(
                "code-forge: internal error: SystemExit(%s) escaped "
                "the review pipeline" % (exc.code if exc.code is not None else 0,),
                file=sys.stderr,
            )
            traceback.print_exc(file=sys.stderr)
            return _review_terminal_exit(EXIT_CLI_ERROR)
        except KeyboardInterrupt:
            print("code-forge: interrupted", file=sys.stderr)
            # Exit with the conventional SIGINT code (130) without an
            # interpreter traceback; a bare re-raise would print one.
            _review_terminal_exit(130)
            raise SystemExit(130) from None
        except BaseException as exc:  # noqa: BLE001 - only private terminal rendering changes
            if audit_diagnostics.contains(exc):
                print("code-forge: audited review invocation interrupted", file=sys.stderr)
                return _review_terminal_exit(EXIT_FAIL)
            raise

        if getattr(args, "supplement_l1", None) is not None:
            from .l1_supplement import SupplementResult

            if not isinstance(verdict, SupplementResult):
                verdict = SupplementResult("refused")
            print(json.dumps(verdict.document(), ensure_ascii=True))
            return verdict.exit_code

        # B2: PENDING guard before verdict_to_exit.
        if verdict == Verdict.PENDING:
            return _review_terminal_exit(EXIT_BUSY, verdict)
        return _review_terminal_exit(verdict_to_exit(verdict), verdict)

    elif args.subcommand == "gate-check":
        from .gate_check import run_gate_check

        return run_gate_check(
            args=args, env=os.environ, cwd=Path.cwd(), stdout=sys.stdout, stderr=sys.stderr
        )

    elif args.subcommand == "mutation-check":
        try:
            if args.head == "INDEX":
                if args.diff is not None or args.paths is not None:
                    print(
                        "code-forge: mutation-check: INDEX requires the entire staged diff",
                        file=sys.stderr,
                    )
                    return EXIT_CLI_ERROR
                from .staged_mutation import StagedGitUnavailable, StagedMutationError, measure_index

                try:
                    cwd = Path.cwd()
                    config_root = _test_config_root(args, os.environ, cwd)
                except CliError as exc:
                    print(f"code-forge: mutation-check: {exc}", file=sys.stderr)
                    return EXIT_CLI_ERROR
                try:
                    result = measure_index(
                        cwd,
                        config_root=config_root,
                        timeout=args.timeout,
                    )
                except StagedMutationError as exc:
                    print(f"code-forge: mutation-check: {exc}", file=sys.stderr)
                    return EXIT_CLI_ERROR if isinstance(exc, StagedGitUnavailable) else EXIT_FAIL
                if result.measured:
                    print("code-forge: staged mutation completed", file=sys.stderr)
                else:
                    print(
                        f"code-forge: staged mutation not required: {result.skip_reason}",
                        file=sys.stderr,
                    )
                return EXIT_PASS
            return _run_mutation_check(args, cwd=Path.cwd())
        except KeyboardInterrupt:
            print("code-forge: interrupted", file=sys.stderr)
            raise SystemExit(130) from None

    elif args.subcommand == "e2e-check":
        return _run_e2e_check_cmd(args, cwd=Path.cwd())

    elif args.subcommand == "install-hooks":
        from .install_hooks import run_install_hooks

        return run_install_hooks(
            args=args, env=os.environ, cwd=Path.cwd(), stdout=sys.stdout, stderr=sys.stderr
        )

    elif args.subcommand == "install-skill":
        return _run_install_skill(args, cwd=Path.cwd())

    elif args.subcommand == "verify":
        from .source import compute_source_hash
        from .errors import UnreadableGateError
        from .verify import run_verify, parse_diff_files, read_required_cycles
        import subprocess

        cwd = Path.cwd()
        if getattr(args, "six_lens", False):
            if args.head != "INDEX":
                if not args.quiet:
                    print(
                        "code-forge: verify --six-lens requires --head INDEX",
                        file=sys.stderr,
                    )
                return EXIT_CLI_ERROR
            if getattr(args, "required_cycles", None) is not None:
                if not args.quiet:
                    print(
                        "code-forge: verify --six-lens does not accept --required-cycles",
                        file=sys.stderr,
                    )
                return EXIT_CLI_ERROR
            from .six_lens import verify_six_lens

            result = verify_six_lens(cwd)
            if not args.quiet:
                print("verify: %s -- %s" % ("PASS" if result.passed else "FAIL", result.reason))
            return EXIT_PASS if result.passed else EXIT_FAIL
        try:
            if args.head == "INDEX":
                from .git import cached_diff, git_diff, tree_of, write_tree

                tree = write_tree(cwd)
                base = tree_of("HEAD", cwd) if tree is not None else None
                if tree is not None and base is not None:
                    diff_text = git_diff(base, tree, [], cwd)
                else:
                    diff_text = cached_diff("HEAD", [], cwd)
            else:
                diff_result = subprocess.run(
                    machine_diff_command(),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=cwd,
                    env=git_subprocess_env(keep_index=True),
                )
                if diff_result.returncode != 0:
                    raise BaselineResolutionError(diff_result.stderr.strip())
                diff_text = diff_result.stdout
        except FileNotFoundError:
            print(
                "code-forge: verify: git not found on PATH",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR
        except BaselineResolutionError as exc:
            print("verify: FAIL -- git diff failed: %s" % exc, file=sys.stderr)
            return EXIT_FAIL
        diff_sha = compute_source_hash(git_diff=diff_text)
        diff_f = parse_diff_files(diff_text)
        req = getattr(args, "required_cycles", None)
        if req is not None and req < 1:
            print(
                "code-forge: verify: --required-cycles must be at least 1",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR
        # run_verify owns the floor; this read is only so a user who asked
        # for less than the repo demands hears about it instead of
        # watching a number they did not choose come back in the failure.
        # Reading gate.yaml twice cannot weaken the gate, because the read
        # that decides is the one inside run_verify. The warning is quiet
        # when --quiet is set: that flag's contract is "exit code only, no
        # output", so even a hint at why the gate tightened would break it.
        if req is not None and not args.quiet:
            try:
                floor = read_required_cycles(cwd)
            except UnreadableGateError:
                floor = None
            if floor is not None and req < floor:
                print(
                    "code-forge: verify: --required-cycles %d is below the "
                    "required %d; using %d" % (req, floor, floor),
                    file=sys.stderr,
                )
        vr = run_verify(cwd, diff_sha, diff_f, diff_text=diff_text, required_cycles=req)
        if not args.quiet:
            print("verify: %s -- %s" % ("PASS" if vr.passed else "FAIL", vr.reason))
        return EXIT_PASS if vr.passed else EXIT_FAIL

    elif args.subcommand == "detect":
        return _run_detect(args, cwd=Path.cwd())

    elif args.subcommand == "resolve-outlet":
        return _run_resolve_outlet(env=os.environ, cwd=Path.cwd())

    elif args.subcommand == "lenses":
        return _run_lenses(args, cwd=Path.cwd())

    elif args.subcommand == "doctor":
        from .doctor import run_doctor

        return run_doctor(cwd=Path.cwd(), env=os.environ, live=getattr(args, "live", False))

    elif args.subcommand == "trust":
        return _run_trust(args, cwd=Path.cwd())

    elif args.subcommand == "eval":
        return _run_eval(args)

    elif args.subcommand == "ledger":
        return _run_ledger(args, cwd=Path.cwd())

    elif args.subcommand == "smoke-run":
        return _handle_smoke_run(args, cwd=Path.cwd())

    elif args.subcommand == "init":
        from importlib.resources import files as _pkg_files
        from .init_template import GATE_YAML_TEMPLATE

        gate_dir = Path.cwd() / ".code-forge"
        try:
            gate_dir.mkdir(parents=True, exist_ok=True)
        except (FileExistsError, NotADirectoryError) as exc:
            raise CliError(
                ".code-forge exists but is not a directory",
                remediation="Remove the file: rm %s" % gate_dir,
            ) from exc
        gate_path = gate_dir / "gate.yaml"
        if gate_path.exists() and not args.force:
            print(
                "gate.yaml already exists at %s" % gate_path,
                file=sys.stderr,
            )
            print("Use --force to overwrite.", file=sys.stderr)
            return EXIT_CLI_ERROR
        gate_path.write_text(GATE_YAML_TEMPLATE, encoding="utf-8")
        print("Created %s" % gate_path, file=sys.stderr)
        schema_path = gate_dir / "gate.schema.json"
        if not schema_path.exists() or args.force:
            schema_text = (
                _pkg_files("code_forge").joinpath("gate.schema.json").read_text(encoding="utf-8")
            )
            schema_path.write_text(schema_text, encoding="utf-8")
            print("Created %s" % schema_path, file=sys.stderr)
        template_path = gate_dir / "contract-template.md"
        if not template_path.exists() or args.force:
            from .init_template import CONTRACT_TEMPLATE_MD

            template_path.write_text(CONTRACT_TEMPLATE_MD, encoding="utf-8")
            print("Created %s" % template_path, file=sys.stderr)
        print(
            "Next: add a backend under 'backends:' in gate.yaml "
            "(examples inside), then run 'code-forge trust'. "
            "Review refuses to run until a backend is configured.",
            file=sys.stderr,
        )
        return EXIT_PASS

    elif args.subcommand == "setup-mcp":
        from .setup_mcp import run_setup_mcp

        return run_setup_mcp(
            cwd=Path.cwd(),
            backend_names=args.backends,
            force=args.force,
            dry_run=args.dry_run,
        )

    else:
        print("code-forge: unknown subcommand: %s" % args.subcommand, file=sys.stderr)
        return EXIT_CLI_ERROR


def _load_gate_siblings(gate_yaml_path: Path) -> tuple:
    """Load siblings section from gate.yaml for cross-repo dispatch.

    Returns (gate_raw_dict, siblings_list_or_None).  A missing or empty
    gate.yaml yields no siblings.  Malformed yaml or a non-mapping gate.yaml
    fails CLOSED (CliError): for inline backends this is the ONLY gate.yaml
    parse, so silently dropping a bad file could hide intended siblings and
    run single-repo without the user knowing (fail-closed by design).
    """
    import yaml as _y

    try:
        text = gate_yaml_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    try:
        raw = _y.safe_load(text)
    except _y.YAMLError as exc:
        raise CliError(
            "malformed gate.yaml at %s: %s" % (gate_yaml_path, exc),
            remediation="Validate YAML syntax. Run 'code-forge init --force' to regenerate.",
        ) from exc
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        raise CliError("gate.yaml must be a mapping, got %s" % type(raw).__name__)
    return raw, raw.get("siblings")


def _cross_repo_verdict_or_none(
    *,
    gate_yaml_path: Path,
    cwd: Path,
    baseline_spec,
    head_spec,
    mode,
    engine_choice,
    backend,
    max_rounds: Optional[int],
    max_fix: Optional[int],
    _clean_threshold: int,
    warn: Callable,
    focus_spec: str = "",
    scope_ticket_directory: Path | None = None,
    diagnostic_ticket_directory: Path | None = None,
    falsify_timeout_s: int = 0,
    falsify_idle_timeout_s: int = 0,
) -> Optional[Verdict]:
    """Decide and execute cross-repo dispatch, or return None to fall through."""
    _gate_raw, _gate_siblings = _load_gate_siblings(gate_yaml_path)
    if _gate_siblings is not None and not _gate_siblings:
        warn("gate.yaml has empty siblings: [] section; falling through to single-repo review")
    if _gate_siblings:
        from .baseline import GitRefBaseline
        from .cross_repo import run_cross_repo
        from .gate_check import validate_siblings

        if not isinstance(baseline_spec, GitRefBaseline):
            raise CliError(
                "cross-repo review requires a git ref baseline, got %s" % type(baseline_spec).__name__
            )
        if isinstance(head_spec, GitRefBaseline) and head_spec.ref in ("WORKING", "INDEX"):
            raise CliError(
                "cross-repo review requires committed refs, not %s" % head_spec.ref,
                remediation="Commit your changes first, or use --committed to review the last commit.",
            )
        validate_siblings(
            _gate_siblings,
            gate_yaml_dir=gate_yaml_path.parent,
        )
        # Build primary_ref from raw git ref variables (baseline_spec.ref
        # and head_spec.ref), not baseline_repr which is the serialized
        # form ("git:HEAD") unusable as a ref range.
        _head_ref = head_spec.ref if head_spec is not None else "HEAD"
        _primary_ref = "%s..%s" % (baseline_spec.ref, _head_ref)
        # Private live-owner handoff; historical files never supply this context.
        completion = None
        if diagnostic_ticket_directory is not None:
            from ._diagnostic_completion import DiagnosticCompletion

            completion = DiagnosticCompletion()
        try:
            _cross_verdict = run_cross_repo(
                primary_path=cwd,
                primary_ref=_primary_ref,
                primary_label="primary",
                siblings=_gate_siblings,
                gate_config=_gate_raw if isinstance(_gate_raw, dict) else {},
                mode=mode,
                engine_choice=engine_choice,
                backend=backend,
                max_rounds=max_rounds,
                max_fix_attempts=max_fix,
                clean_round_threshold=_clean_threshold,
                focus_spec=focus_spec,
                falsify_timeout_s=falsify_timeout_s,
                falsify_idle_timeout_s=falsify_idle_timeout_s,
                **({"_diagnostic_completion": completion} if completion is not None else {}),
                **(
                    {"scope_ticket_directory": scope_ticket_directory}
                    if scope_ticket_directory is not None
                    else {}
                ),
                **(
                    {"diagnostic_ticket_directory": diagnostic_ticket_directory}
                    if diagnostic_ticket_directory is not None
                    else {}
                ),
            )
        finally:
            if completion is not None:
                primary = sys.exception()
                try:
                    for notice in completion.notices():
                        print("[cross-repo] primary: ADVISORY: " + notice)
                except Exception:  # noqa: BLE001, S110 -- Diagnostic delivery is non-gating.
                    pass
                except BaseException:
                    if primary is None:
                        raise
        return _cross_verdict
    return None


def _load_contract_file(path_str: str, warn_fn=None) -> str:
    """Read and validate a per-change intent contract file.

    Performs file reading and all guards (empty, whitespace-only, binary,
    oversize, encoding). Does NOT summarize -- backend is not available at
    call time. Returns raw content string.

    Args:
        path_str: File path or "-" for stdin.
        warn_fn: Optional callable for warnings (receives a string).

    Raises:
        CliError: On empty path, missing file, permission error, encoding
            error, empty/whitespace-only content, binary content, or
            oversized content.
    """
    if not path_str:
        raise CliError(
            "contract path is empty",
            remediation="Pass a file path or pipe content via stdin.",
        )

    if path_str == "-":
        try:
            raw = sys.stdin.buffer.read(65537)
        except (OSError, ValueError) as exc:
            raise CliError("contract: cannot read from stdin") from exc
        if len(raw) > 65536:
            raise CliError("contract from stdin exceeds 64KB limit")
        if b"\x00" in raw:
            raise CliError("contract from stdin appears to be binary")
        try:
            content = raw.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise CliError("contract from stdin is not valid UTF-8") from exc
    else:
        try:
            content = Path(path_str).read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise CliError("contract file not found: %s" % path_str) from exc
        except PermissionError as exc:
            raise CliError("contract file not readable: %s" % path_str) from exc
        except OSError as exc:
            raise CliError("contract file error: %s" % exc) from exc
        except ValueError as exc:
            raise CliError("contract file is not valid UTF-8: %s" % path_str) from exc

    if not content.strip():
        raise CliError("contract file is empty: %s" % path_str)
    if "\x00" in content:
        raise CliError("contract file appears to be binary: %s" % path_str)
    if len(content.encode("utf-8")) > 65536:
        raise CliError("contract file exceeds 64KB limit: %s" % path_str)
    return content


_CONFIRMATION_BIAS_DIRECTIVE = (
    "\n\nNOTE: The contract above states invariants to verify and "
    "residual risks. It is NOT a proof of correctness. Assume "
    "violations exist and look for them."
)

_DO_NOT_FLAG_PREAMBLE = (
    "\n\nThe following SPECIFIC patterns are author-asserted "
    "intentional in THIS change; do not raise them as findings. "
    "This exemption is limited to the exact patterns listed and "
    "extends to nothing else:"
)


def _split_do_not_flag(content: str, warn_fn=None) -> tuple:
    """Split a '## Do NOT Flag' section from contract content.

    Returns (body_without_section, do_not_flag_text). If the heading
    is absent, do_not_flag_text is "".

    Accepts fuzzy heading matches: any markdown heading containing
    "do not flag" (case-insensitive) is recognized. Warns when the
    heading is not the canonical ``## Do NOT Flag``.
    """
    lines = content.split("\n")
    start = None
    matched_level = 0
    for i, line in enumerate(lines):
        # CommonMark: heading may have 0-3 leading spaces (not tabs).
        if line.startswith("\t"):
            continue
        leading = len(line) - len(line.lstrip(" "))
        if leading > 3:
            continue
        stripped = line.strip().lower()
        if stripped.startswith("#"):
            after_hashes = stripped.lstrip("#")
            if after_hashes and after_hashes[0] == " " and "do not flag" in stripped:
                if stripped != "## do not flag" and warn_fn:
                    warn_fn(
                        "contract: recognized '%s' as do-not-flag "
                        "section; canonical heading is "
                        "'## Do NOT Flag'" % line.strip()
                    )
                start = i
                matched_level = len(stripped) - len(stripped.lstrip("#"))
                break
    if start is None:
        return content, ""
    end = len(lines)
    for j in range(start + 1, len(lines)):
        raw_line = lines[j]
        # CommonMark: heading may have 0-3 leading spaces.
        leading = len(raw_line) - len(raw_line.lstrip(" "))
        if leading > 3:
            continue
        candidate = raw_line.strip()
        if candidate.startswith("#"):
            after_hashes = candidate.lstrip("#")
            if after_hashes and after_hashes[0] == " ":
                end_level = len(candidate) - len(after_hashes)
                if end_level <= matched_level:
                    end = j
                    break
    section_lines = lines[start + 1 : end]
    do_not_flag = "\n".join(section_lines).strip()
    remaining = lines[:start] + lines[end:]
    return "\n".join(remaining).strip(), do_not_flag


def _safe_load_contract_digest(
    contracts_yaml: Path,
    cwd: Path,
    backend=None,
) -> str:
    """Load contracts.yaml digest with defense-in-depth error handling.

    load_contract_digest has its own internal error handling, but bugs
    before its first try (or truly unexpected failures) can escape.
    This wrapper catches those, logs to stderr, and returns "" so the
    caller proceeds without contract context rather than aborting.
    """
    try:
        # Import inside the try on purpose: a module-level failure in
        # contract_loader (syntax error, circular import on first load)
        # must degrade to an empty digest, not abort the review.
        from . import contract_loader

        return contract_loader.load_contract_digest(contracts_yaml, cwd, backend=backend)
    # Let memory exhaustion abort the review rather than degrade it; a
    # PASS reached without contract context is worse than a hard failure.
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - degradation path, named
        sys.stderr.write("code-forge: contracts.yaml load failed: %s\n" % exc)
        return ""


def _merge_contract_spec(
    yaml_digest: str,
    file_content: str,
    backend=None,
    warn_fn=None,
) -> str:
    """Merge contracts.yaml digest with --contract file content."""
    merged, _ = _prepare_contract_spec(yaml_digest, file_content, backend, warn_fn)
    return merged


def _prepare_contract_spec(
    yaml_digest: str,
    file_content: str,
    backend=None,
    warn_fn=None,
) -> tuple[str, tuple[str, str]]:
    """Render the contract and return the resolved --contract body and exemptions.

    Optionally summarizes large file content (>4KB bytes) when backend
    is available. The summarization threshold applies to the contract
    body AFTER stripping the '## Do NOT Flag' section, so exempted
    idioms are never fed to the summarizer. Appends the confirmation-
    bias directive, then any scoped exemptions so that the directive
    governs invariants-to-verify while the exemption block follows it
    (not undercut by it).

    Args:
        yaml_digest: Digest from contracts.yaml (may be "").
        file_content: Raw content from --contract file (may be "").
        backend: BackendConfig for summarization (None = skip).
        warn_fn: Optional callable for warnings.

    Returns:
        The merged spec and the two resolved --contract components.
    """
    effective_content = ""
    do_not_flag = ""
    merged = ""
    if yaml_digest:
        merged = yaml_digest
    if file_content:
        effective_content, do_not_flag = _split_do_not_flag(file_content, warn_fn=warn_fn)
        if len(effective_content.encode("utf-8")) > 4096 and backend is not None:
            try:
                from .llm_invoke import llm_invoke

                result = llm_invoke(
                    "Summarize the following contract to its key "
                    "invariants and residual risks:\n" + effective_content,
                    backend=backend,
                )
                summary = str(result.content)
                if not summary.strip():
                    if warn_fn:
                        warn_fn("contract: summarization returned empty, injecting raw content")
                else:
                    effective_content = summary
            except MemoryError:
                raise
            except Exception:  # noqa: BLE001 - degradation path, raw content kept
                if warn_fn:
                    warn_fn("contract: summarization failed, injecting raw content")
        elif len(effective_content.encode("utf-8")) > 4096 and backend is None and warn_fn:
            warn_fn(
                "contract: content exceeds 4KB but no backend available "
                "for summarization; injecting raw content"
            )
        merged = (merged + "\n\n" if merged else "") + effective_content
    if merged:
        merged += _CONFIRMATION_BIAS_DIRECTIVE
    if do_not_flag:
        merged += _DO_NOT_FLAG_PREAMBLE + "\n" + do_not_flag
    return merged, (effective_content, do_not_flag)


# -- Focus merge + trust-gated gate.yaml read -------------------------------


def _merge_focus_spec(yaml_focus: str, file_content: str, warn_fn=None) -> str:
    """Merge gate.yaml review_focus with --focus file content.

    Joins yaml_focus then file_content with blank-line separator.
    No summarization, no 'Do NOT Flag' split, no confirmation-bias.
    Warns once if merged exceeds 8192 bytes but passes through untruncated.
    """
    merged = yaml_focus
    if file_content:
        merged = (merged + "\n\n" if merged else "") + file_content
    if merged and len(merged.encode("utf-8")) > 8192:
        if warn_fn:
            warn_fn(
                "review_focus content is %d bytes (>8192); passing through "
                "untruncated." % len(merged.encode("utf-8"))
            )
    return merged


def _load_gate_yaml_raw(gate_yaml_path: Path) -> dict:
    """Best-effort parse of gate.yaml with NO trust gating.

    Returns the parsed dict, or {} if absent / empty / not a dict.
    Mirrors _load_gate_backends's parse prefix so both readers agree
    on syntax errors.
    """
    import yaml as _y

    try:
        with open(gate_yaml_path, "r", encoding="utf-8") as _f:
            gd = _y.safe_load(_f)
    except FileNotFoundError:
        return {}
    except _y.YAMLError as exc:
        raise CliError(
            "gate.yaml parse error: %s" % exc,
            remediation="Check gate.yaml syntax. Run 'code-forge init --force' to regenerate.",
        ) from exc
    return gd if isinstance(gd, dict) else {}


def _load_trusted_yaml_focus(gate_yaml_path: Path, warn_fn) -> str:
    """Return the trusted review_focus string from gate.yaml, or "".

    Reads gate.yaml with NO backend-trust gating, then authorizes
    review_focus ONLY through is_trusted_focus -- so focus trust is
    independent of backend trust.
    """
    from .trust import is_trusted_focus

    focus_gd = _load_gate_yaml_raw(gate_yaml_path)
    raw = focus_gd.get("review_focus", "")
    if isinstance(raw, str):
        if not raw.strip():
            return ""
        if is_trusted_focus(gate_yaml_path, focus_gd):
            return raw
        warn_fn("gate.yaml review_focus ignored: not trusted. Run 'code-forge trust'.")
        return ""
    if raw is not None:
        warn_fn(
            "gate.yaml review_focus ignored: not a string (got %s). "
            "Use a YAML string value." % type(raw).__name__
        )
    return ""


def _load_trusted_review_lenses(gate_yaml_path: Path, warn_fn) -> bool:
    """Return True only for a trusted ``review_lenses: true`` in gate.yaml.

    Reads gate.yaml with NO backend-trust gating and authorizes the switch
    only through its own lens_hash, so lens trust is independent of backend
    and focus trust. Only the boolean True enables lenses; any other value is
    ignored (with a warning when it is present but not a bool).
    """
    from .trust import is_trusted_lenses

    lens_gd = _load_gate_yaml_raw(gate_yaml_path)
    raw = lens_gd.get("review_lenses")
    if raw is None:
        return False
    if not isinstance(raw, bool):
        warn_fn(
            "gate.yaml review_lenses ignored: not a bool (got %s). "
            "Use true or false." % type(raw).__name__
        )
        return False
    if raw is True and is_trusted_lenses(gate_yaml_path, lens_gd):
        return True
    if raw is True:
        warn_fn("gate.yaml review_lenses ignored: not trusted. Run 'code-forge trust'.")
    return False


def _load_focus_file(path_str: str, warn_fn=None) -> str:
    """Load focus content from file path or stdin ('-')."""
    if path_str == "-":
        import sys

        content = sys.stdin.read()
    else:
        p = Path(path_str)
        if not p.exists():
            raise CliError(
                "Focus file not found: %s" % path_str,
                remediation="Check the path and try again.",
            )
        try:
            content = p.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise CliError(
                "Focus file is not valid UTF-8: %s" % path_str,
                remediation="Provide a text file.",
            ) from exc
    if len(content.encode("utf-8")) > 8192:
        if warn_fn:
            warn_fn(
                "Focus file is %d bytes (>8192); passing through "
                "untruncated." % len(content.encode("utf-8"))
            )
    return content


def _dispatch_cross_repo(
    gate_yaml_path,
    cwd,
    baseline_spec,
    head_spec,
    mode,
    engine_choice,
    backend,
    max_rounds,
    max_fix,
    _clean_threshold,
    warn,
    focus_spec="",
    scope_ticket_directory=None,
    diagnostic_ticket_directory=None,
    falsify_timeout_s=0,
    falsify_idle_timeout_s=0,
) -> "Verdict | None":
    """Cross-repo dispatch. Returns Verdict if siblings exist, None otherwise."""
    _cv = _cross_repo_verdict_or_none(
        gate_yaml_path=gate_yaml_path,
        cwd=cwd,
        baseline_spec=baseline_spec,
        head_spec=head_spec,
        mode=mode,
        engine_choice=engine_choice,
        backend=backend,
        max_rounds=max_rounds,
        max_fix=max_fix,
        _clean_threshold=_clean_threshold,
        warn=warn,
        focus_spec=focus_spec,
        falsify_timeout_s=falsify_timeout_s,
        falsify_idle_timeout_s=falsify_idle_timeout_s,
        **(
            {"scope_ticket_directory": scope_ticket_directory}
            if scope_ticket_directory is not None
            else {}
        ),
        **(
            {"diagnostic_ticket_directory": diagnostic_ticket_directory}
            if diagnostic_ticket_directory is not None
            else {}
        ),
    )
    if scope_ticket_directory is not None and _cv is None:
        raise CliError("--scope-ticket-dir requires cross-repository review")
    if diagnostic_ticket_directory is not None and _cv is None:
        raise CliError("--diagnostic-ticket-dir requires cross-repository review")
    return _cv


class _InlineAuditUnsupported(CliError):
    """Explicit strict selection is outside this consumer's supported scope."""


class _InlineCanaryAudit:
    """Lazy audit lifecycle for the supported inline OpenAI canary sends only."""

    def __init__(self, backend, *, source, strict, environ):
        self._source = source
        self._strict, self._environ = strict, environ
        self._host = None
        self._warned = False
        self._supported = (
            getattr(backend, "type", None) == "api" and getattr(backend, "format", None) == "openai"
        )
        if strict and not self._supported:
            raise _InlineAuditUnsupported(
                "--audit-strict currently requires an inline canary OpenAI API backend"
            )

    @staticmethod
    def _identity(source):
        import hashlib
        from uuid import uuid4

        from .invocation_audit import InvocationContext

        context = InvocationContext(
            str(uuid4()),
            compute_source_hash(git_diff=source) if source is not None else None,
            str(uuid4()) if source is not None else None,
            None,
            None,
            None,
            None,
            "review",
            None,
        )
        if source is None:
            return context, None
        encoded = source.encode("utf-8")
        manifest = dict(
            schema_version=1,
            run_id=context.run_id,
            snapshot_id=context.snapshot_id,
            mode="diff",
            legacy_source_hash=context.source_hash,
            exact_diff_sha256=hashlib.sha256(encoded).hexdigest(),
            diff_bytes=len(encoded),
            files=[],
            repositories=[],
        )
        return context, manifest

    def scope(self, purpose):
        if not self._supported:
            if not self._warned:
                self._warned = True
                print(
                    "code-forge: invocation audit unavailable for this backend; recording is incomplete",
                    file=sys.stderr,
                )
            return {}
        if self._host is None:
            from .invocation_host import HostAuditSession

            context, manifest = self._identity(self._source)
            self._host = HostAuditSession.from_user_state(
                context=context,
                manifest=manifest,
                strict=self._strict,
                environ=self._environ,
            )
        return {"host_audit": self._host.scope(purpose=purpose)}

    def bind_review_source(self, source):
        if source == self._source:
            return
        self._source = source
        if self._host is None or self._host.failed:
            return
        context, manifest = self._identity(source)
        if self._host.safe_summary().admitted_sends:
            self._host.advance_source(
                context,
                manifest=manifest,
                deadline=time.monotonic() + self._host.limits.control_timeout_s,
            )
        else:
            # Templates and failures before the send boundary need no old epoch.
            self._host.bind_source(context, manifest=manifest)

    def finalize(self, primary, *, outcome="completed"):
        if self._host is not None:
            self._host.finalize(
                outcome=outcome if primary is None else "failed",
                primary=primary,
                maintain=False,
            )


def _dispatch_inline_canary(
    outlet,
    args,
    env,
    cfgs,
    gate_data,
    cwd,
) -> "Verdict | None":
    """Inline/sampling outlet dispatch.

    Returns Verdict for inline outlet (canary verdict or DELEGATED).
    Raises CliError for sampling outlet.
    Returns None for other outlets (caller continues to subprocess path).
    """
    strict_audit = getattr(args, "audit_strict", False)
    if strict_audit and outlet != "inline":
        raise CliError("--audit-strict currently supports only the inline canary outlet")
    if outlet == "sampling":
        raise CliError(
            "sampling outlet was removed: the Model Context Protocol "
            "deprecated Sampling on 2026-07-28. Configure an API backend "
            "in gate.yaml, or set FORGE_OUTLET=inline."
        )
    if outlet != "inline":
        return None
    canary_config = _load_canary_config(args, gate_data)
    if strict_audit and canary_config is None:
        raise CliError("--audit-strict currently requires inline canary review")
    if canary_config is not None:
        from .llm_invoke import AuditPersistenceError

        audit, primary, outcome = None, None, "completed"
        try:
            from .canary_gen import run_inline_canary
            from .backend import resolve_backend
            from .llm_invoke import llm_invoke as _llm_invoke
            from .llm_invoke import loads_reply_json

            import subprocess as _sp

            _diff_result = _sp.run(
                machine_diff_command("HEAD", binary=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(cwd),
                env=git_subprocess_env(keep_index=True),
            )
            diff_text = _diff_result.stdout if _diff_result.returncode == 0 else ""

            try:
                backend = resolve_backend(
                    env,
                    configs=cfgs,
                    cli_value=getattr(args, "backend", None),
                )
            except MemoryError:
                raise
            except Exception:  # noqa: BLE001 - degradation path, backend optional
                backend = None

            audit = _InlineCanaryAudit(
                backend,
                source=diff_text if _diff_result.returncode == 0 else None,
                strict=strict_audit,
                environ=env,
            )
            n_canaries = canary_config.get("n", 5)

            def _canary_provider(diff_text_arg: str) -> list:
                if backend is None:
                    return []

                prompt = (
                    "You are a code mutation expert. Given this Python diff, "
                    "generate %d subtle semantic mutations. Each mutation must "
                    "introduce a real bug (off-by-one, None deref, resource "
                    "leak, etc.) that requires non-local reasoning to detect. "
                    "Do NOT include comments explaining the bug.\n"
                    "Each snippet MUST be <= 5 lines. "
                    '"line" is the 1-based line number of the bug WITHIN '
                    "the 'code' snippet (not a file line number).\n"
                    'Return JSON: {"mutations": [{"file": "...", '
                    '"line": N, "original": "<unmodified code snippet>", '
                    '"code": "<mutated code snippet>", '
                    '"description": "..."}]}\n\n'
                    "Diff:\n" + diff_text_arg
                ) % n_canaries
                try:
                    result = _llm_invoke(prompt, backend=backend, **audit.scope("canary_generation"))
                    content = result.content
                    if isinstance(content, dict):
                        return content.get("mutations", [])
                    parsed = loads_reply_json(str(content))
                    return parsed.get("mutations", [])
                except MemoryError:
                    raise
                except AuditPersistenceError:
                    raise
                except Exception:  # noqa: BLE001 - safe inline diagnostic; falls back to templates
                    sys.stderr.write("code-forge: canary generation failed; falling back to templates\n")
                    return []

            def _review_provider(prompt: str) -> str:
                if backend is None:
                    raise RuntimeError("no backend available for canary review")
                import json as _json

                from .canary_gen import CANARY_REVIEW_REPLY_KEYS

                result = _llm_invoke(
                    prompt,
                    backend=backend,
                    reply_keys=CANARY_REVIEW_REPLY_KEYS,
                    **audit.scope("canary_review"),
                )
                return (
                    _json.dumps(result.content)
                    if isinstance(result.content, dict)
                    else str(result.content)
                )

            def _report_review_error():
                sys.stderr.write("code-forge: canary review failed; falling back to DELEGATED\n")

            def _source_lookup(filepath: str):
                import os

                cwd_real = os.path.realpath(str(cwd))
                full = os.path.realpath(os.path.join(cwd_real, filepath))
                if not full.startswith(cwd_real + os.sep) and full != cwd_real:
                    return None
                if not os.path.isfile(full):
                    return None
                with open(full, encoding="utf-8", errors="replace") as f:
                    return f.readlines()

            verdict, real_findings = run_inline_canary(
                diff_text=diff_text,
                n=canary_config.get("n", 5),
                threshold_ratio=canary_config.get("threshold_ratio", 0.6),
                canary_provider=_canary_provider,
                review_provider=_review_provider,
                source_lookup=_source_lookup,
                source_callback=audit.bind_review_source,
                dispatch_error_reporter=_report_review_error,
                safe_diagnostics=True,
            )
            if real_findings:
                sys.stderr.write("code-forge: canary-verified findings:\n")
                for f in real_findings:
                    sys.stderr.write(
                        "  %s:%s [%s] %s\n"
                        % (
                            f.get("file", "?"),
                            f.get("line", "?"),
                            f.get("severity", "?"),
                            f.get("description", "?"),
                        )
                    )
            return verdict
        except (MemoryError, AuditPersistenceError, _InlineAuditUnsupported) as exc:
            primary = exc
            raise
        except Exception:  # noqa: BLE001 - safe inline diagnostic; degradation path
            # A swallowed fallback error is not an active exception. In strict
            # mode it must not suppress a subsequent finalization refusal.
            outcome = "failed"
            sys.stderr.write("code-forge: canary check failed; falling back to DELEGATED\n")
        except BaseException as exc:
            primary = exc
            raise
        finally:
            if audit is not None:
                audit.finalize(primary, outcome=outcome)
    # Honesty floor: inline does not run the StateMachine gate.
    # Declare DELEGATED so callers can distinguish from a real PASS.
    sys.stderr.write("code-forge: DELEGATED -- review delegated to session + external R1; exit 5\n")
    return Verdict.DELEGATED


def _dispatch_subagent(
    outlet,
    warn,
    _contract_file_content,
    backend,
    resolved,
    source_hash,
    registry,
    engine_choice,
    _clean_threshold,
    cwd,
    yaml_focus="",
    _focus_file_content="",
    allow_unsnapshotted_context: bool = False,
    review_lenses: bool = False,
    *,
    mode: Mode | None = None,
    test_config_root: Path | None = None,
    falsify_options: dict | None = None,
) -> "Verdict | None":
    """Subagent outlet dispatch. Returns Verdict if outlet=='subagent',
    None otherwise (caller continues to subprocess path)."""
    if outlet != "subagent":
        return None
    from .outlet_c import run_outlet_c
    from .taint import TaintRunner
    from .runtime import RuntimeRunner
    from .legacy import LegacyRunner
    from .graph_triage import GraphTriageRunner
    from .daemon_state import DaemonStateRunner
    from .rulepack import RulepackRunner

    _post_image, _conv_digest = _assemble_post_image(cwd, resolved.git_diff or "")
    _contracts_yaml_c = cwd / ".code-forge" / "contracts.yaml"
    _yaml_digest_c = ""
    if _contracts_yaml_c.is_file():
        _yaml_digest_c = _safe_load_contract_digest(
            _contracts_yaml_c,
            cwd,
            backend=backend,
        )
    _contract_spec_c = _merge_contract_spec(
        _yaml_digest_c,
        _contract_file_content,
        backend=backend,
        warn_fn=warn,
    )
    _focus_spec_c = _merge_focus_spec(yaml_focus, _focus_file_content, warn)
    from .manifest import extract_manifest

    _manifest_c = extract_manifest(cwd)
    _manifest_spec_c = _manifest_c.to_prompt_block()
    _subagent_spawn = _make_subagent_spawn(
        backend,
        _conv_digest,
        _post_image,
        contract_spec=_contract_spec_c,
        focus_spec=_focus_spec_c,
        manifest_spec=_manifest_spec_c,
        review_lenses=review_lenses,
    )
    _c_taint = TaintRunner()
    _c_runtime = RuntimeRunner(backend=backend)
    _c_graph = GraphTriageRunner()
    # Do NOT set _c_graph._cached_findings here.
    # The pre-fetched graph findings variable is defined later in _run,
    # after this block's early return -- it is not in scope here.
    # GraphTriageRunner fetches fresh findings on its advisory pass.
    _c_daemon = DaemonStateRunner(backend=backend)
    _c_legacy = LegacyRunner()
    _c_rulepack = RulepackRunner()
    # The main line gathers context sources after this early return;
    # give the subagent outlet's falsifier the same reader facts.
    _c_context_rows: list = []
    try:
        from .context_sources import RemovedSymbolReaders, gather
        from .diff import get_changed_files

        _c_ctx = gather(
            [RemovedSymbolReaders(cwd)],
            get_changed_files(resolved.git_diff or ""),
            resolved.git_diff or "",
            head_sha=getattr(resolved, "head_sha", None),
            allow_unsnapshotted=allow_unsnapshotted_context,
            on_error=lambda name, msg: warn("context source %s failed: %s" % (name, msg)),
        )
        _c_context_rows = list(_c_ctx.rows)
    except Exception as exc:  # noqa: BLE001 - advisory path, named
        warn("context sources unavailable: %s: %s" % (type(exc).__name__, exc))
    # Outlet C runs in LOCAL; do not apply its mutation trust rules to
    # CI, INDEX, COMMIT, or an empty diff.
    l2_options = {}
    if mode is Mode.LOCAL and getattr(resolved, "target_kind", None) == "WORKING" and resolved.git_diff:
        l2_options = {
            "l2_runner": _l2_runner_for(resolved, cwd),
            "test_config_root": test_config_root,
        }
    verdict = run_outlet_c(
        resolved_review=resolved,
        source_hash=source_hash,
        cwd=cwd,
        spawn_fn=_subagent_spawn,
        clean_round_threshold=_clean_threshold,
        registry=registry,
        backend=backend,
        engine=engine_choice,
        context_rows=_c_context_rows,
        falsify_options=falsify_options,
        **l2_options,
        advisory_runners=[
            _c_taint,
            _c_runtime,
            _c_graph,
            _c_daemon,
            _c_legacy,
            _c_rulepack,
        ],
    )
    # Advisory findings stay outside the receipt gate.
    if resolved.git_diff:
        assertion_outcome = _run_test_assertion_phase(resolved.git_diff, backend)
    else:
        assertion_outcome = _skip_test_assertion_phase(AssertionKind.NO_GIT_DIFF)
    if assertion_outcome is not None:
        metadata = AssertionOutcome.to_metadata(assertion_outcome)
        print(format_assertion_summary(metadata), file=sys.stderr)
    return verdict


def _check_backend_credentials(
    backend: BackendConfig,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    """Fast-fail if the backend's credentials are missing/unresolvable.

    Runs before the review state machine.  Raises CliError on failure.
    Delegates to the shared credential_error rule in backend.py.
    """
    if env is None:
        env = os.environ
    # CLI backends authenticate via claude auth, not API keys.
    if backend.type == "cli":
        return
    from .backend import credential_error

    err = credential_error(backend, env)
    if err is not None:
        raise CliError(err)


def _repo_display_name(cwd: Path) -> str:
    """Basename of the git top-level, falling back to the cwd name.

    The banner must name the repository, not the directory the user
    happens to be in: a review launched from a subdirectory would
    otherwise print the subdirectory's name.
    """
    top = ""
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            check=False,
            timeout=5,
            env=git_subprocess_env(),
        ).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        # OSError covers a missing git binary (FileNotFoundError is an
        # OSError, not a SubprocessError); the banner must survive a
        # git-less machine and fall back to the directory name.
        pass
    name = Path(top).name if top else ""
    name = name if name else cwd.name
    # The name lands on a stderr line: strip control characters so a
    # hostile directory name cannot corrupt the terminal or forge log
    # lines (same policy as the timeout env value in the banner).
    return "".join(c for c in name if c.isprintable())


def _banner_timeout_note(backend, env_raw: str | None) -> str:
    """Suffix for the banner timeout, explaining env involvement only.

    effective_invoke_timeout_s prefers backend.timeout_s over the env
    variable, so FORGE_LLM_TIMEOUT_S can be silently ignored. The
    banner says so in the two cases where the env var matters: it
    determined the value (from FORGE_LLM_TIMEOUT_S), or it was set
    but overridden by the backend (ignored). When the env var is
    absent or invalid there is nothing env-related to explain, so the
    suffix is empty and the plain value stands on its own.
    """
    if env_raw is None:
        return ""
    env_raw = env_raw.strip()
    if not env_raw:
        # An empty or whitespace-only value falls back to the default
        # in the resolver (int() fails); the banner must not claim an
        # override the resolution chain did not honor.
        return ""
    try:
        env_value = int(env_raw)
    except ValueError:
        return ""
    if env_value <= 0:
        # Mirror the resolver: only a positive integer is honored.
        return ""
    # Strip control characters: the value is embedded in a stderr line,
    # and an env var can carry ANSI escapes that would corrupt the
    # terminal or forge log lines.
    clean_raw = "".join(c for c in env_raw if c.isprintable())
    backend_wins = backend is not None and (backend.timeout_s or 0) > 0
    if backend_wins:
        return " (FORGE_LLM_TIMEOUT_S=%s ignored: backend timeout wins)" % clean_raw
    return " (from FORGE_LLM_TIMEOUT_S)"


def _startup_banner_line(
    repo_name: str,
    sha: str,
    diff_count: int | None,
    mode: str,
    backend_name: str,
    timeout_s: int | None,
    timeout_note: str = "",
    exec_falsify: bool = False,
    exec_falsify_timeout: int = 120,
) -> str:
    """One stderr line stating what review is about to run.

    Prints repo@sha, diff size, mode, backend, and the effective LLM
    timeout. timeout_note is the suffix produced by
    _banner_timeout_note: it names FORGE_LLM_TIMEOUT_S only when the
    resolution chain actually honored (or provably ignored) it.
    """
    # Backend names come from config, not the CLI author: strip control
    # characters like the other embedded values. Same policy for sha:
    # it is normally git-resolved hex, but it flows from a user-facing
    # --head argument and the banner never embeds unsanitized input.
    sha = "".join(c for c in sha if c.isprintable())
    if sha:
        target = "%s @ %s" % (repo_name, sha)
    else:
        target = repo_name
    if diff_count is None:
        diff_str = "n/a"
    else:
        diff_str = "%d file%s" % (diff_count, "" if diff_count == 1 else "s")
    if timeout_s is not None:
        timeout_str = "%ds%s" % (timeout_s, timeout_note)
    else:
        timeout_str = "n/a"
    # Backend names come from config, not the CLI author: strip control
    # characters like the other embedded values.
    backend_name = "".join(c for c in backend_name if c.isprintable())
    line = "code-forge: reviewing %s (diff: %s); mode: %s; backend: %s; LLM timeout: %s" % (
        target,
        diff_str,
        mode,
        backend_name,
        timeout_str,
    )
    if exec_falsify:
        line += "; exec-falsify: on (budget %ds)" % exec_falsify_timeout
    return line


def _review_root(resolved, cwd: Path) -> Path:
    """Checkout root the reviewed paths are spelled from."""
    return Path(resolved.repo_root) if resolved.repo_root else cwd


def _l2_runner_for(resolved, cwd: Path):
    """Mutation runner bound to the root the reviewed paths use."""
    from .baseline import INDEX

    if resolved.target_kind == INDEX and os.environ.get("FORGE_INDEX_NON_NATIVE_L2") == "1":
        from .mutation import skip_index_review_mutation

        return skip_index_review_mutation
    return build_l2_runner(cwd=_review_root(resolved, cwd))


def _test_config_root(args, env, cwd: Path) -> Path | None:
    """--test-config-root / FORGE_TEST_CONFIG_ROOT (#140): an explicit gate
    config outside the reviewed checkout, so CI need not track gate.yaml."""
    raw = getattr(args, "test_config_root", None)
    if not isinstance(raw, str):
        raw = None  # absent on programmatic callers' namespaces
    raw = raw or env.get("FORGE_TEST_CONFIG_ROOT") or None
    if raw is None:
        return None
    from .gate_check import config_root_is_outside_review

    root = Path(raw).expanduser()
    if not root.is_absolute():
        root = cwd / root
    if not (root / ".code-forge" / "gate.yaml").is_file():
        raise CliError(f"--test-config-root {root}: no .code-forge/gate.yaml there")
    if not config_root_is_outside_review(os.path.realpath(root), os.path.realpath(cwd)):
        raise CliError(
            f"--test-config-root {root} must be outside the reviewed checkout {cwd}; "
            "a config inside it can be edited by the change under review"
        )
    return root


def _run(args, env, cwd: Path, *, audit_diagnostics=None) -> Verdict:
    """Main pipeline body. Returns Verdict."""
    from .invocation_review import ReviewAuditDiagnostics

    # Only the CLI parser's omitted selector opts into the CI text summary.
    # An explicit v1 keeps the legacy presentation (including MCP's v1 pin).
    requested_report = getattr(args, "report_version", "v1")
    analysis_requested = getattr(args, "change_analysis", None) is not None
    if analysis_requested:
        from .change_analysis import AnalysisError, schema_validator

        if (
            requested_report != "v1"
            or resolve_mode(args.mode, env, sys.stdout.isatty()) != Mode.CI
            or getattr(args, "whole_file", None)
            or getattr(args, "canary", False)
            or getattr(args, "outlet", None) not in (None, "subprocess", "cli")
            or getattr(args, "scope_ticket_dir", None) is not None
            or getattr(args, "diagnostic_ticket_dir", None) is not None
        ):
            raise CliError(
                "--change-analysis requires explicit --report-version v1 and ordinary CI subprocess review"
            )
        try:
            schema_validator()
        except AnalysisError as exc:
            raise CliError(str(exc)) from exc
    report_version = "v1" if requested_report is None else requested_report
    if report_version not in ("v1", "v2", "local-v1", "local-summary-v1", "ci-v1", "ci-summary-v1"):
        raise CliError("unsupported report version")
    report_file = getattr(args, "json_report_file", None)
    if (report_version in ("local-v1", "local-summary-v1", "ci-v1", "ci-summary-v1")) != isinstance(
        report_file, Path
    ):
        raise CliError(
            "--report-version local-v1, local-summary-v1, ci-v1 or ci-summary-v1 and --json-report-file must be used together"
        )
    if report_version in ("local-v1", "local-summary-v1") and (
        resolve_mode(args.mode, env, sys.stdout.isatty()) != Mode.LOCAL
        or getattr(args, "whole_file", None)
        or getattr(args, "canary", False)
        or getattr(args, "outlet", None) not in (None, "subprocess", "cli")
        or getattr(args, "scope_ticket_dir", None) is not None
        or getattr(args, "diagnostic_ticket_dir", None) is not None
    ):
        raise CliError(
            f"--report-version {report_version} requires ordinary single-repository LOCAL subprocess review"
        )
    if report_version in ("v2", "ci-v1", "ci-summary-v1") and (
        resolve_mode(args.mode, env, sys.stdout.isatty()) != Mode.CI
        or getattr(args, "whole_file", None)
        or getattr(args, "canary", False)
        or getattr(args, "outlet", None) not in (None, "subprocess", "cli")
        or getattr(args, "scope_ticket_dir", None) is not None
        or getattr(args, "diagnostic_ticket_dir", None) is not None
    ):
        raise CliError(
            f"--report-version {report_version} requires ordinary single-repository CI subprocess review"
        )

    if audit_diagnostics is None:
        audit_diagnostics = ReviewAuditDiagnostics()
    audit_diagnostics.clear()
    _wall_t0 = time.monotonic()
    scope_ticket_directory = getattr(args, "scope_ticket_dir", None)
    if scope_ticket_directory is not None:
        try:
            from ._scope_history import validate_ticket_directory

            validate_ticket_directory(scope_ticket_directory)
        except Exception as exc:  # noqa: BLE001 -- Bounded CLI error, never private ticket paths.
            raise CliError(
                "scope ticket directory must be an existing canonical private directory"
            ) from exc
    diagnostic_ticket_directory = getattr(args, "diagnostic_ticket_dir", None)
    if diagnostic_ticket_directory is not None:
        try:
            from ._diagnostic_history import validate_ticket_directory

            validate_ticket_directory(diagnostic_ticket_directory)
        except Exception as exc:  # noqa: BLE001 -- Bounded CLI error, never private ticket paths.
            raise CliError(
                "diagnostic ticket directory must be an existing canonical private directory"
            ) from exc
    warn = (
        (lambda msg: None)
        if args.quiet
        else (lambda msg: print("code-forge: %s" % msg, file=sys.stderr))
    )

    # Worktree validation (BOTH-03): only if in git repo
    if is_git_repo(cwd):
        allow_main = (
            getattr(args, "allow_main", False)
            or env.get("FORGE_ALLOW_MAIN") == "1"
            or env.get("FORGE_SKIP_WORKTREE_CHECK") == "1"
        )
        if not allow_main:
            try:
                result_work_tree = subprocess.run(
                    ["git", "rev-parse", "--is-inside-work-tree"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=cwd,
                    check=False,
                    env=git_subprocess_env(),
                )
                result_git_dir = subprocess.run(
                    ["git", "rev-parse", "--git-dir"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=cwd,
                    check=False,
                    env=git_subprocess_env(),
                )
                result_common_dir = subprocess.run(
                    ["git", "rev-parse", "--git-common-dir"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=cwd,
                    check=False,
                    env=git_subprocess_env(),
                )

                if result_work_tree.returncode == 0:
                    git_dir = result_git_dir.stdout.strip()
                    common_dir = result_common_dir.stdout.strip()

                    # If git-dir and git-common-dir are the same, not a worktree
                    if git_dir == common_dir:
                        raise CliError(
                            "code-forge review must run inside a linked git "
                            "worktree, not the main tree. Create one:\n"
                            "  git worktree add .worktrees/work <branch>\n"
                            "If reviewing in a fork/clone or with uncommitted "
                            "changes, use --allow-main / FORGE_ALLOW_MAIN=1."
                        )
            except subprocess.SubprocessError as exc:
                raise CliError("git worktree check failed: %s" % exc) from exc

    # Validate mutual exclusion BEFORE outlet resolution
    # (prevents --backend from triggering reachability_fn probe)
    inline_flags = [
        getattr(args, "backend_url", None),
        getattr(args, "backend_format", None),
        getattr(args, "backend_key_env", None),
        getattr(args, "backend_model", None),
    ]
    has_inline = any(f is not None for f in inline_flags)
    has_backend_name = getattr(args, "backend", None) is not None
    if has_backend_name and has_inline:
        raise CliError("--backend and inline flags are mutually exclusive")
    if has_inline and not all(f is not None for f in inline_flags):
        raise CliError("inline backend requires all 4 flags: --backend-url/format/key-env/model")

    # Step 0: Outlet resolution (GA1 bridge)
    from .outlet_resolver import resolve_outlet

    gate_yaml_path = cwd / ".code-forge" / "gate.yaml"

    # Load gate backends once through the trust guard; reuse cfgs for outlet
    # resolution, reachability probe, AND backend resolution.  Never re-read
    # gate.yaml raw for BACKEND consumption; the review_focus read below is
    # gated separately by is_trusted_focus, independent of backend trust.
    cfgs, gate_data = _load_gate_backends(gate_yaml_path)
    supplement_id = getattr(args, "supplement_l1", None)
    prepare_supplement = getattr(args, "prepare_l1_supplement", False)
    supplement_enabled = supplement_id is not None or prepare_supplement
    if supplement_enabled:
        from .l1_supplement import TOKEN_RE

        _, extra_siblings = _load_gate_siblings(gate_yaml_path)
        if (
            not hasattr(os, "getuid")
            or not has_backend_name
            or cwd.resolve() != cwd
            or resolve_mode(args.mode, env, sys.stdout.isatty()) is not Mode.LOCAL
            or getattr(args, "outlet", None) != "subprocess"
            or extra_siblings
            or scope_ticket_directory is not None
            or diagnostic_ticket_directory is not None
            or getattr(args, "whole_file", None)
            or getattr(args, "sandbox", False)
            or _load_canary_config(args, gate_data) is not None
            or (supplement_id is not None and (not TOKEN_RE.fullmatch(supplement_id) or report_file))
        ):
            raise CliError(
                "L1 supplement requires ordinary POSIX LOCAL review with an explicit OpenAI backend and --outlet subprocess"
            )
    if analysis_requested or report_version in (
        "v2",
        "local-v1",
        "local-summary-v1",
        "ci-v1",
        "ci-summary-v1",
    ):
        # Cross-repository dispatch reads siblings independently of backend trust.
        _, report_siblings = _load_gate_siblings(gate_yaml_path)
        if (
            report_siblings
            or _load_canary_config(args, gate_data) is not None
            or (
                isinstance(gate_data.get("kernel_context"), dict)
                and gate_data["kernel_context"].get("enabled")
            )
        ):
            raise CliError(
                ("--change-analysis" if analysis_requested else f"--report-version {report_version}")
                + " does not support cross-repository, canary or kernel review"
            )
    if scope_ticket_directory is not None and not gate_data.get("siblings"):
        raise CliError("--scope-ticket-dir requires cross-repository review")
    if diagnostic_ticket_directory is not None and not gate_data.get("siblings"):
        raise CliError("--diagnostic-ticket-dir requires cross-repository review")
    cfgs = _merge_user_into(cfgs, gate_data)
    # Validate and extract retry config from gate.yaml.
    # _load_gate_backends returns the full YAML dict; load_gate_config
    # (which calls validate_retry_config) is only used by other callers,
    # so we validate here on the actual review path.
    from .gate_check import validate_retry_config
    from .user_config import load_user_retry, merge_retry

    retry_cfg = merge_retry(gate_data.get("retry", {}), load_user_retry())
    validate_retry_config(retry_cfg)

    from .kernel_context import KernelContextSource, validate_kernel_context
    from .trust import is_trusted_kernel_context
    from .workspace import resolve_workspace

    try:
        kernel_cfg = validate_kernel_context(gate_data.get("kernel_context", {}))
    except ValueError as exc:
        raise CliError(str(exc)) from exc
    if supplement_enabled and kernel_cfg.enabled:
        raise CliError("L1 supplement does not support kernel context")
    kernel_root = resolve_workspace(cwd, env)
    kernel_empty_siblings = False
    if kernel_cfg.enabled:
        siblings = gate_data.get("siblings")
        if siblings is not None and not isinstance(siblings, list):
            raise CliError("siblings: must be a list")
        if siblings:
            raise CliError("kernel-context: siblings are not supported while kernel_context is enabled")
        kernel_empty_siblings = siblings == []
        if not is_trusted_kernel_context(gate_yaml_path, kernel_root, kernel_cfg):
            raise CliError("kernel-context: file access is not authorized; run code-forge trust")

    # Early contract file read: validate before backend resolution.
    _contract_file_content = ""
    if getattr(args, "contract", None) is not None:
        _contract_file_content = _load_contract_file(
            args.contract,
            warn_fn=warn,
        )

    # Early focus file read: validate before backend resolution.
    _focus_file_content = ""
    if getattr(args, "focus", None) is not None:
        _focus_file_content = _load_focus_file(
            args.focus,
            warn_fn=warn,
        )

    # Load trusted yaml focus (independent of backend trust).
    yaml_focus = ""
    if gate_yaml_path.is_file():
        yaml_focus = _load_trusted_yaml_focus(gate_yaml_path, warn)

    # Review lenses: effective only for a trusted boolean true (its own
    # lens_hash). Every outlet below receives this one value.
    review_lenses = _load_trusted_review_lenses(gate_yaml_path, warn)

    # has_explicit_backend is True when the user passed --backend <name>
    # or assembled an inline backend via --backend-url/format/key-env/model.
    _backend_arg = getattr(args, "backend", None)
    has_explicit_backend = has_inline or (_backend_arg is not None)

    def _reachability():
        from .backend import resolve_backend, probe_backend

        backend = resolve_backend(
            env,
            configs=cfgs,
            cli_value=_backend_arg,
        )
        if _backend_arg is not None or env.get("FORGE_BACKEND"):
            return probe_backend(backend, env=env)
        return probe_backend_with_fallback(
            backend,
            cfgs,
            project_names=_project_backend_names(gate_data),
            env=env,
        )

    outlet = resolve_outlet(
        env,
        gate_yaml_path if gate_yaml_path.exists() else None,
        cli_value=getattr(args, "outlet", None),
        configs=cfgs,
        has_explicit_backend=has_explicit_backend,
        reachability_fn=_reachability,
    )
    if analysis_requested and outlet != "subprocess":
        raise CliError("--change-analysis requires subprocess review")
    if (
        report_version in ("v2", "local-v1", "local-summary-v1", "ci-v1", "ci-summary-v1")
        and outlet != "subprocess"
    ):
        raise CliError(f"--report-version {report_version} requires subprocess review")
    if scope_ticket_directory is not None and (outlet != "subprocess" or kernel_cfg.enabled):
        raise CliError("--scope-ticket-dir supports only subprocess cross-repository review")
    if diagnostic_ticket_directory is not None and (outlet != "subprocess" or kernel_cfg.enabled):
        raise CliError("--diagnostic-ticket-dir supports only subprocess cross-repository review")
    if outlet == "inline" or (kernel_cfg.enabled and outlet != "subprocess"):
        assertion_outcome = _skip_test_assertion_phase(AssertionKind.UNSUPPORTED_OUTLET)
        print(format_assertion_summary(AssertionOutcome.to_metadata(assertion_outcome)), file=sys.stderr)
    if kernel_cfg.enabled and outlet != "subprocess":
        raise CliError(
            f"kernel-context: outlet {outlet} is not supported; only the CLI subprocess review path is supported"
        )
    _inline_v = _dispatch_inline_canary(outlet, args, env, cfgs, gate_data, cwd)
    if _inline_v is not None:
        return _inline_v

    # Step 6: backend resolution (moved above subagent dispatch so backend
    # is available to the C-leg spawn_fn closure -- M-R2-07).
    # has_inline is defined at line ~645, confirmed in scope here.
    from .backend import (
        BackendConfig,
        caching_gateway_without_bypass,
        resolve_backend,
    )
    from .llm_invoke import LLMInvokeError

    if has_inline:
        # All 4 inline flags: construct transient BackendConfig, skip gate.yaml
        backend = BackendConfig(
            name="inline",
            type="api",
            format=args.backend_format,
            base_url=args.backend_url,
            api_key_env=args.backend_key_env,
            model=args.backend_model,
            max_tokens=16384,
        )
    else:
        # Use cfgs from _load_gate_backends above -- trust-guarded, never
        # re-read gate.yaml raw here.  A raw load_backend_configs(gate_data)
        # call at this point would bypass the trust check (SEC-02).
        try:
            backend = resolve_backend(
                env,
                configs=cfgs,
                cli_value=getattr(args, "backend", None),
            )
            # An explicitly selected backend (--backend or
            # FORGE_BACKEND) is the user's deliberate choice; fallback
            # only rescues the default resolution.
            if getattr(args, "backend", None) is None and not env.get("FORGE_BACKEND"):
                backend = resolve_backend_with_fallback(
                    backend,
                    cfgs,
                    project_names=_project_backend_names(gate_data),
                    env=env,
                )
        except CliError:
            raise

    # outlet == "subprocess" (Outlet A): fall through to review pipeline
    if supplement_enabled and (
        outlet != "subprocess"
        or backend.type != "api"
        or backend.format != "openai"
        or not backend.api_key_env
        or backend.api_key_file
    ):
        raise CliError("L1 supplement requires a named OpenAI API backend using api_key_env")
    if supplement_enabled and (
        type(backend.openai_post_attempt_limit) is not int
        or not 1 <= backend.openai_post_attempt_limit <= 3
    ):
        raise CliError(
            "L1 supplement requires openai_post_attempt_limit=1, 2, or 3 to disable redirects"
        )

    # Fast-fail: verify the selected backend's credentials are available
    # before entering the review state machine.  Without this, each of
    # the 3 passes independently discovers the missing key, producing 3
    # identical INFRA findings instead of one clear error at startup.
    _check_backend_credentials(backend, env=env)
    _cache_warn = caching_gateway_without_bypass(backend)
    if _cache_warn:
        warn(_cache_warn)

    state_dir = cwd / ".code-forge"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / "state.json"
    lock_path = state_dir / "code-forge.lock"

    # Step 1: mode
    mode = resolve_mode(args.mode, env, sys.stdout.isatty())

    # Step 2: registry (with auto-detect fallback)
    is_default_registry = args.registry == ".code-forge/tools.yaml"

    def _safe_load_registry(path):
        """Load registry, translating ValueError to CliError."""
        try:
            return load_registry(path)
        except ValueError as exc:
            raise CliError(
                "registry load failed: %s" % exc,
                remediation="Verify the path exists. Omit --registry to use the default (.code-forge/tools.yaml).",
            ) from exc

    try:
        registry = _safe_load_registry(args.registry)
    except FileNotFoundError as exc:
        if supplement_id is not None:
            raise CliError("L1 supplement requires an existing tools registry") from None
        if is_default_registry:
            from .detect import detect_and_init

            detect_and_init(cwd, quiet=True)
            registry = _safe_load_registry(args.registry)
        else:
            raise CliError(
                "registry load failed: %s not found" % args.registry,
                remediation="Verify the path exists. Omit --registry to use the default (.code-forge/tools.yaml).",
            ) from exc

    if registry == {} and is_default_registry:
        if supplement_id is not None:
            raise CliError("L1 supplement requires a nonempty tools registry")
        from .detect import detect_and_init

        detect_and_init(cwd, quiet=True)
        registry = _safe_load_registry(args.registry)

    # Step 3: env overrides
    max_rounds = resolve_max_total_rounds(args.max_total_rounds, env)
    max_fix = resolve_max_fix_attempts(args.max_fix_attempts, env)
    engine_choice = resolve_falsification_engine(args.falsification_engine, env)
    falsify_timeout_opts = _resolve_falsify_timeout_options(args, env)

    # Step 4: baseline / head (H4: two-phase paths resolution)
    baseline_spec, head_spec = _build_baseline_specs(args, cwd, warn=warn)
    initial_paths = _paths(args, cwd, resolved=None)
    try:
        resolved = resolve_baseline(
            baseline_spec,
            head_spec,
            initial_paths,
            cwd,
            **({"original_objects": True} if analysis_requested else {}),
        )
    except BaselineResolutionError as exc:
        raise CliError(
            "baseline resolution failed: %s" % exc,
            remediation="Check that the ref exists: git rev-parse <ref>. Omit --baseline to skip delta.",
        ) from exc
    if supplement_id is not None and resolved.target_kind == "WORKING" and not resolved.git_diff:
        from .l1_supplement import SupplementResult

        return SupplementResult("refused")
    if supplement_enabled and (resolved.target_kind != "WORKING" or not resolved.git_diff):
        raise CliError("L1 supplement requires a nonempty working-tree git diff")
    # Late-phase paths: extract from diff if user passed none.
    if not initial_paths:
        effective_paths = _paths(args, cwd, resolved=resolved)
        if effective_paths:
            resolved = replace(resolved, source_files=effective_paths)

    if analysis_requested and (
        resolved.target_kind != "COMMIT" or not resolved.base_sha or not resolved.head_sha
    ):
        raise CliError("--change-analysis requires two immutable Git commits")

    # The reviewed paths are spelled from the checkout root, so the mutation
    # runner must be bound there too: bound to a subdirectory it would mutate
    # nothing (and the evidence carrier would report an error).
    # Empty-diff guard: nothing to review, tell the user explicitly.
    if not resolved.git_diff and not resolved.source_files:
        print("code-forge: no changes to review", file=sys.stderr)
        if scope_ticket_directory is not None:
            print("code-forge: scope-ticket: no receipt was issued", file=sys.stderr)
        if diagnostic_ticket_directory is not None:
            print("code-forge: diagnostic-ticket: no receipt was issued", file=sys.stderr)
        return Verdict.PASS

    test_config_root = _test_config_root(args, env, cwd)
    if outlet == "subprocess" and resolved.target_kind in {"INDEX", "COMMIT"}:
        from .mutation import mutation_review_admission_error

        admission_error = mutation_review_admission_error(
            target_kind=resolved.target_kind,
            git_diff=resolved.git_diff,
            source_files=resolved.source_files,
            source_root=_review_root(resolved, cwd),
            config_root=test_config_root or cwd,
            runner=_l2_runner_for(resolved, cwd),
            ci_detached=mode == Mode.CI,
            base_sha=resolved.base_sha,
            allow_untracked=mode != Mode.CI,
        )
        if admission_error:
            raise CliError(admission_error)

    # Step 5: source identity (B3: keyword args on mode_hint)
    if resolved.mode_hint == "git":
        source_hash = compute_source_hash(git_diff=resolved.git_diff or "")
    else:
        source_hash = compute_source_hash(files=resolved.source_files)
    baseline_repr = serialize_baseline_spec(baseline_spec)

    # Compute diff-size tier threshold
    from .diff import count_diff_lines, tier_threshold

    _line_count = count_diff_lines(resolved.git_diff or "")
    _whole_file = bool(getattr(args, "whole_file", None))
    _env_threshold = None
    try:
        _env_raw = os.environ.get("FORGE_CLEAN_ROUND_THRESHOLD")
        if _env_raw is not None:
            _env_threshold = int(_env_raw)
    except (ValueError, TypeError):
        pass
    _clean_threshold = tier_threshold(_line_count, _whole_file, _env_threshold)

    # Outlet C (subagent): dispatch via run_outlet_c with llm_invoke-based
    # spawn_fn. Backend is resolved above. resolved/source_hash
    # are now in scope at this point in the flow.
    _subagent_v = _dispatch_subagent(
        outlet,
        warn,
        _contract_file_content,
        backend,
        resolved,
        source_hash,
        registry,
        engine_choice,
        _clean_threshold,
        cwd,
        yaml_focus=yaml_focus,
        _focus_file_content=_focus_file_content,
        allow_unsnapshotted_context=bool(getattr(args, "allow_unsnapshotted_context", False)),
        review_lenses=review_lenses,
        mode=mode,
        test_config_root=test_config_root,
        falsify_options=falsify_timeout_opts,
    )
    if _subagent_v is not None:
        return _subagent_v

    # M6: non-git snapshot auto-detection.
    if (
        resolved.mode_hint == "non-git"
        and args.baseline is None
        and isinstance(baseline_spec, EmptyBaseline)
    ):
        from .snapshot import find_existing_snapshot

        snap_path = find_existing_snapshot(source_hash, cwd)
        if snap_path is not None:
            baseline_spec = SnapshotBaseline(path=snap_path)
            try:
                resolved = resolve_baseline(
                    baseline_spec,
                    head_spec,
                    resolved.source_files,
                    cwd,
                )
            except BaselineResolutionError as exc:
                raise CliError("snapshot baseline resolution failed: %s" % exc) from exc
            baseline_repr = serialize_baseline_spec(baseline_spec)

    # Step 6 (backend) already resolved above for both outlet paths.

    if args.sandbox:
        warn("warning: --sandbox is not yet implemented; ignored in current version")

    _post_image_a, _conv_digest_a = _assemble_post_image(cwd, resolved.git_diff or "")

    _contracts_yaml_a = cwd / ".code-forge" / "contracts.yaml"
    _yaml_digest_a = ""
    if _contracts_yaml_a.is_file():
        _yaml_digest_a = _safe_load_contract_digest(
            _contracts_yaml_a,
            cwd,
            backend=backend,
        )
    # Without L1 over a diff, only matching L0 tools provide file coverage.
    coverage_l1_active = engine_choice != "stub" and bool(resolved.git_diff)
    local_contract_sha256 = None
    if (
        mode == Mode.LOCAL
        and outlet == "subprocess"
        and resolved.target_kind == "WORKING"
        and coverage_l1_active
    ):
        _contract_spec_a, contract_parts = _prepare_contract_spec(
            _yaml_digest_a, _contract_file_content, backend=backend, warn_fn=warn
        )
        # The empty pair identifies a review that had no effective --contract input.
        local_contract_sha256 = hashlib.sha256(
            json.dumps(contract_parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    else:
        _contract_spec_a = _merge_contract_spec(
            _yaml_digest_a, _contract_file_content, backend=backend, warn_fn=warn
        )

    # Pre-loop context sources (Phase 59-B1/B2): blast radius from graph
    # triage today, MCP fact servers next. gather() runs each source in
    # its own try/except and records failures by name; the old inline
    # block turned every exception into an empty table. The rendered
    # table is byte-identical to what that block produced
    # (tests/test_l1_prompt_byte_identity.py holds the pre-change
    # digests), and findings_cache seeds each hold-cycle's runner as
    # before so sem/graph.db is still queried once per review.
    from .context_sources import (
        GitHistorySource,
        GraphTriageSource,
        KnowledgeSource,
        RemovedSymbolReaders,
        gather,
        knowledge_client,
        knowledge_enabled,
        render_blast_radius,
        render_context_sources,
    )
    from .diff import get_changed_files

    _graph_impact_context = ""
    _context_sources_text = ""
    _pre_graph_findings: list = []
    # #150: context switches (graph_triage.*, knowledge.enabled) come from
    # the trusted gate (outside config root or review baseline), never the
    # reviewed tree; no trusted gate means the built-in defaults.
    from .gate_check import trusted_gate_data_or_error

    _trusted_ctx_gate = trusted_gate_data_or_error(
        config_root=test_config_root or cwd,
        source_root=cwd,
        base_sha=resolved.base_sha,
        allow_untracked=mode != Mode.CI,
    )
    _graph_source = GraphTriageSource(cwd, gate_config=_trusted_ctx_gate)
    _context_rows: list = []
    _kernel_source = KernelContextSource(kernel_root, kernel_cfg) if kernel_cfg.enabled else None
    _sources = [_graph_source, RemovedSymbolReaders(cwd), GitHistorySource(cwd)]
    if knowledge_enabled(cwd, gate_data=_trusted_ctx_gate):
        if supplement_enabled:
            raise CliError("L1 supplement does not support remote knowledge context")
        _sources.append(KnowledgeSource(client=knowledge_client, enabled=True))
    if _kernel_source is not None:
        _sources.append(_kernel_source)
    _kernel_failed = False
    _graph_problem = None
    _non_kernel_text = ""

    def _context_error(name, msg):
        nonlocal _kernel_failed, _graph_problem
        if name == _graph_source.name:
            _graph_problem = "graph_triage failed"
        if name == "kernel_context":
            _kernel_failed = True
            warn("kernel-context: reason=unavailable")
        else:
            warn(f"context source {name} failed: {msg}")

    # gather() isolates each source; the two calls outside it
    # (get_changed_files on the diff, the renderers) are pure functions
    # of already-validated input, but a surprise there must degrade to
    # "no context" with a warning, as the old block did, not abort the
    # review. Context is advisory; the review is not.
    try:
        _ctx = gather(
            _sources,
            get_changed_files(resolved.git_diff or ""),
            resolved.git_diff or "",
            head_sha=getattr(resolved, "head_sha", None),
            allow_unsnapshotted=bool(getattr(args, "allow_unsnapshotted_context", False)),
            on_error=_context_error,
        )
        for _skipped in _ctx.skipped:
            warn("context source skipped (stale snapshot): %s" % _skipped)
        _graph_impact_context = render_blast_radius([r for r in _ctx.rows if r.source == "graph_triage"])
        from .context_sources import GatherResult
        from .kernel_context import unavailable_text

        _non_kernel_text = render_context_sources(
            GatherResult(rows=[r for r in _ctx.rows if r.source != "kernel"])
        )
        _kernel_text = ""
        if _kernel_source is not None:
            _kernel_text = (
                unavailable_text(kernel_root) if _kernel_failed else _kernel_source.rendered_text
            )
            for message in _kernel_source.warnings:
                warn(message)
        _context_sources_text = "\n\n".join(s for s in (_non_kernel_text, _kernel_text) if s)
        if _graph_source.name in _ctx.skipped_sources or _graph_source.name in _ctx.refused_sources:
            _graph_problem = "graph_triage stale or refused"
            _pre_graph_findings = []
        else:
            _pre_graph_findings = (
                list(_graph_source.findings_cache) if _graph_source.findings_cache is not None else None
            )
        _context_rows = list(_ctx.rows)
    except Exception as exc:  # noqa: BLE001 - advisory path, named
        _graph_problem = "context acquisition failed"
        warn("context sources unavailable: " + type(exc).__name__)
        _graph_impact_context = ""
        _context_sources_text = ""
        if kernel_cfg.enabled:
            from .kernel_context import unavailable_text

            warn("kernel-context: reason=unavailable")
            _context_sources_text = "\n\n".join(
                s for s in (_non_kernel_text, unavailable_text(kernel_root)) if s
            )
        _pre_graph_findings = []
        _context_rows = []

    analysis_session = None
    if analysis_requested:
        analysis_session = _start_change_analysis(
            args, resolved, backend, _context_sources_text, _graph_problem, cwd
        )
    _change_analysis_text = analysis_session.review_text() if analysis_session is not None else ""

    falsifier = build_falsifier(
        engine_choice,
        backend=backend,
        diff_text=resolved.git_diff,
        context_rows=[r for r in _context_rows if r.source != "kernel"],
        **falsify_timeout_opts,
    )
    autofixer = build_autofixer(resolved)
    revert_fn = build_revert_fn(resolved, cwd)

    from .machine import TimeoutCircuitBreaker

    breaker = TimeoutCircuitBreaker(threshold=5)
    from .llm_invoke import TruncationBreaker

    truncation_breaker = TruncationBreaker(threshold=5)

    from .manifest import extract_manifest

    _manifest_a = extract_manifest(cwd)
    _manifest_spec_a = _manifest_a.to_prompt_block()

    from .diff_grouping import (
        GroupingCoverageError,
        GroupingResult,
        group_diff,
        max_prompt_tokens_from_gate_config,
        required_review_files,
        review_groups,
        thresholds_from_gate_config,
    )

    _group_budget = max_prompt_tokens_from_gate_config(gate_data)
    if review_lenses:
        from .lenses import estimate_lens_text

        _lens_text = estimate_lens_text()
    else:
        _lens_text = ""
    _l1_est_tokens = _estimate_l1_prompt_tokens(
        resolved.git_diff or "",
        _post_image_a,
        _conv_digest_a,
        _graph_impact_context,
        _contract_spec_a,
        _manifest_spec_a,
        "",
        _context_sources_text if kernel_cfg.enabled else "",
        lens_text=_lens_text,
    )
    if supplement_enabled and (engine_choice == "stub" or _l1_est_tokens > _group_budget):
        raise CliError("L1 supplement requires the real ungrouped L1 review path")
    if _change_analysis_text:
        _l1_est_tokens += (len(_change_analysis_text) + 31) // 4
    if _l1_est_tokens <= _group_budget:
        l1_provider = build_l1_provider(
            engine_choice,
            resolved,
            backend=backend,
            conventions_digest=_conv_digest_a,
            post_image=_post_image_a,
            graph_impact_context=_graph_impact_context,
            context_sources_text=_context_sources_text,
            contract_spec=_contract_spec_a,
            manifest_spec=_manifest_spec_a,
            breaker=breaker,
            continuation_breaker=truncation_breaker,
            max_attempts=retry_cfg.get("max_attempts", 5),
            initial_delay_s=retry_cfg.get("initial_delay_s", 2.0),
            retry_timeout=bool(retry_cfg.get("retry_timeout", False)),
            pass_stagger_s=float(retry_cfg.get("l1_pass_stagger_s", 0.0) or 0.0),
            review_lenses=review_lenses,
            change_analysis_text=_change_analysis_text,
        )
    else:
        from .graph_triage import _run_sem

        _sem_outcome = _run_sem(resolved.git_diff or "", cwd)
        _changes = _sem_outcome.entities if _sem_outcome.completed else []
        _grouping_reason = (
            "sem returned no entities"
            if _sem_outcome.completed
            else "semantic acquisition %s: %s" % (_sem_outcome.status, _sem_outcome.diagnostic)
        )
        # Hunks the receipt verifier requires a witness for need review passes,
        # whatever role their file has.
        _required_files = required_review_files(resolved.git_diff or "")
        try:
            _grouping = group_diff(
                _changes,
                cwd,
                *thresholds_from_gate_config(gate_data),
                changed_files=get_changed_files(resolved.git_diff or ""),
                required_files=_required_files,
            )
        except GroupingCoverageError as exc:
            _grouping = GroupingResult()
            if _changes:
                _grouping_reason = "semantic coverage incomplete: %s" % exc
        _review_groups, _fallback_files = review_groups(_grouping, _required_files)
        if _fallback_files:
            warn(
                "grouping: %d required file(s) were in no reviewed group; reviewing each on its own: %s"
                % (len(_fallback_files), ", ".join(_fallback_files))
            )
        if not _review_groups:
            # sem produced nothing usable -- degrade to the single-diff
            # path loudly rather than reviewing nothing.
            warn(
                "grouping: estimated %d tokens over budget %d but %s; "
                "falling back to single-pass review (truncation risk stands)"
                % (
                    _l1_est_tokens,
                    _group_budget,
                    _grouping_reason,
                )
            )
            l1_provider = build_l1_provider(
                engine_choice,
                resolved,
                backend=backend,
                conventions_digest=_conv_digest_a,
                post_image=_post_image_a,
                graph_impact_context=_graph_impact_context,
                context_sources_text=_context_sources_text,
                contract_spec=_contract_spec_a,
                manifest_spec=_manifest_spec_a,
                breaker=breaker,
                continuation_breaker=truncation_breaker,
                max_attempts=retry_cfg.get("max_attempts", 5),
                initial_delay_s=retry_cfg.get("initial_delay_s", 2.0),
                retry_timeout=bool(retry_cfg.get("retry_timeout", False)),
                pass_stagger_s=float(retry_cfg.get("l1_pass_stagger_s", 0.0) or 0.0),
                review_lenses=review_lenses,
                change_analysis_text=_change_analysis_text,
            )
        else:
            _specs = _assemble_group_specs(
                resolved, cwd, _review_groups, _grouping.cross_group_edges, _conv_digest_a
            )
            print(
                "grouping: %d files -> %d review groups "
                "(est %d tok > budget %d)"
                % (
                    len({m for g in _review_groups for m in g.members}),
                    len(_review_groups),
                    _l1_est_tokens,
                    _group_budget,
                ),
                file=sys.stderr,
            )
            from .factories import build_grouped_l1_provider

            l1_provider = build_grouped_l1_provider(
                engine_choice,
                _specs,
                backend=backend,
                graph_impact_context=_graph_impact_context,
                context_sources_text=_context_sources_text,
                contract_spec=_contract_spec_a,
                manifest_spec=_manifest_spec_a,
                breaker=breaker,
                continuation_breaker=truncation_breaker,
                max_attempts=retry_cfg.get("max_attempts", 5),
                initial_delay_s=retry_cfg.get("initial_delay_s", 2.0),
                retry_timeout=bool(retry_cfg.get("retry_timeout", False)),
                pass_stagger_s=float(retry_cfg.get("l1_pass_stagger_s", 0.0) or 0.0),
                review_lenses=review_lenses,
                change_analysis_text=_change_analysis_text,
            )

    if supplement_id is not None:
        from .l1_supplement import Supplement, SupplementResult

        try:
            with ForgeLock(lock_path):
                l1_provider.supplement = Supplement(
                    cwd,
                    supplement_id,
                    resolved.git_diff,
                    read_current_diff=lambda: (
                        resolve_baseline(baseline_spec, head_spec, initial_paths, cwd).git_diff
                    ),
                )
                return l1_provider()
        except Exception:  # noqa: BLE001 - no raw diagnostic data from private origins
            return SupplementResult("refused")
    supplement_basis = [] if prepare_supplement else None
    if prepare_supplement:
        from .l1_supplement import OriginCapture

        l1_provider.supplement_origin = OriginCapture()

    from .factories import _L1Call
    from .invocation_review import OrdinaryReviewAudit

    ordinary_audit = None
    if (
        outlet == "subprocess"
        and backend is not None
        and backend.type == "api"
        and backend.format == "openai"
        and type(l1_provider) is _L1Call
        and l1_provider.supports_invocation_audit
        and type(resolved.git_diff) is str
        and resolved.git_diff
    ):
        ordinary_audit = OrdinaryReviewAudit(
            source=resolved.git_diff,
            environ=env,
            diagnostics=audit_diagnostics,
        )
        ordinary_audit.report_partial_coverage()
    else:
        print(
            "code-forge: invocation audit unavailable for this review path; recording is incomplete",
            file=sys.stderr,
        )

    from .coverage import load_coverage_exempt_patterns

    try:
        coverage_exempt = load_coverage_exempt_patterns(cwd)
    except CoverageConfigError as exc:
        raise CliError(str(exc)) from exc

    # Enabled requests keep the early single-repository configuration snapshot.
    if kernel_cfg.enabled:
        if scope_ticket_directory is not None:
            raise CliError("--scope-ticket-dir requires cross-repository review")
        if diagnostic_ticket_directory is not None:
            raise CliError("--diagnostic-ticket-dir requires cross-repository review")
        if kernel_empty_siblings:
            warn("gate.yaml has empty siblings: [] section; falling through to single-repo review")
    else:
        _cv = _dispatch_cross_repo(
            gate_yaml_path,
            cwd,
            baseline_spec,
            head_spec,
            mode,
            engine_choice,
            backend,
            max_rounds,
            max_fix,
            _clean_threshold,
            warn,
            focus_spec=(
                yaml_focus + ("\n\n" if yaml_focus and _focus_file_content else "") + _focus_file_content
            ),
            **falsify_timeout_opts,
            **(
                {"scope_ticket_directory": scope_ticket_directory}
                if scope_ticket_directory is not None
                else {}
            ),
            **(
                {"diagnostic_ticket_directory": diagnostic_ticket_directory}
                if diagnostic_ticket_directory is not None
                else {}
            ),
        )
        if _cv is not None:
            return _cv

    # Startup banner: state the review target and effective timeout
    # before the first LLM call (or lock wait) so a wrong cwd or a
    # surprise timeout budget is visible immediately. Every input is
    # defensive: the banner is diagnostics and must never become a
    # crash surface of its own.
    _banner_timeout = None
    if backend is not None:
        try:
            from .llm_invoke import effective_invoke_timeout_s

            _banner_timeout = effective_invoke_timeout_s(backend, None)
        except Exception:  # noqa: BLE001, S110 - banner must never abort the run
            pass
    # The resolved review carries the target head sha (git mode), so
    # the banner labels the actual review target -- --head <sha>,
    # WORKING, or INDEX included -- instead of unconditionally HEAD.
    # No extra git call; the only probe is _repo_display_name's
    # toplevel lookup.
    _banner_sha = str(resolved.head_sha)[:8] if resolved.head_sha else ""
    _banner_diff_count = None
    if resolved.git_diff:
        try:
            from .verify import parse_diff_files

            _banner_diff_count = len(parse_diff_files(resolved.git_diff))
        except Exception:  # noqa: BLE001, S110 - banner must never abort the run
            pass
    # Phase 53a EXEC-FALSIFY: resolve flag + gate.yaml budget.
    _exec_falsify = bool(getattr(args, "exec_falsify", False))
    _exec_falsify_timeout = 120
    _exec_falsify_command = None
    if _exec_falsify:
        from .gate_check import validate_exec_falsify_config

        _exec_section = gate_data.get("exec_falsify")
        if _exec_section is None:
            # CLI flag without a gate.yaml block: default budget.
            pass
        else:
            validate_exec_falsify_config(_exec_section)
            _exec_falsify_timeout = int(_exec_section.get("timeout_seconds", 120))
        _test_section = gate_data.get("test")
        if isinstance(_test_section, dict) and "command" in _test_section:
            _exec_falsify_command = _test_section.get("command")
    print(
        _startup_banner_line(
            repo_name=_repo_display_name(cwd),
            sha=_banner_sha,
            diff_count=_banner_diff_count,
            mode=mode.value.lower(),
            backend_name=backend.name if backend is not None else "none",
            timeout_s=_banner_timeout,
            timeout_note=_banner_timeout_note(backend, env.get("FORGE_LLM_TIMEOUT_S")),
            exec_falsify=_exec_falsify,
            exec_falsify_timeout=_exec_falsify_timeout,
        ),
        file=sys.stderr,
    )

    # Step 7: lock + run. One audit lifecycle spans all rounds/HOLD cycles.
    primary = None
    report_payload = None
    local_summary: list[dict] | None = None
    l1_supplement_origin_issued = False
    ci_summary_state: list[str] | None = None
    ci_summary_receipts = []
    try:
        with ForgeLock(lock_path):
            # Cross-repository and inline dispatches return above. Explicit views
            # and non-ordinary routes retain their existing presentation.
            default_summary = (
                requested_report is None
                and outlet == "subprocess"
                and not _whole_file
                and _load_canary_config(args, gate_data) is None
                and not kernel_cfg.enabled
                and scope_ticket_directory is None
                and diagnostic_ticket_directory is None
                and not getattr(args, "host_attributed", False)
            )
            local_summary = (
                []
                if mode is Mode.LOCAL
                and (
                    report_version == "local-summary-v1"
                    or (default_summary and not getattr(args, "local_attribution_json", False))
                )
                else None
            )
            if mode == Mode.CI and (
                default_summary or report_version == "ci-summary-v1" or analysis_session is not None
            ):
                ci_summary_state = []
            if mode == Mode.LOCAL:
                clear_local_assertion_report(state_path)
            verdict = _run_hold_loop(
                test_config_root=test_config_root,
                l2_clean_round_snapshot_reuse=bool(
                    getattr(args, "l2_clean_round_snapshot_reuse", False)
                ),
                mode=mode,
                falsifier=falsifier,
                autofixer=autofixer,
                revert_fn=revert_fn,
                l1_provider=l1_provider,
                resolved=resolved,
                source_hash=source_hash,
                baseline_repr=baseline_repr,
                cwd=cwd,
                registry=registry,
                max_rounds=max_rounds,
                max_fix_attempts=max_fix,
                state_path=state_path,
                exec_falsify=_exec_falsify,
                exec_falsify_timeout=_exec_falsify_timeout,
                exec_falsify_command=_exec_falsify_command,
                coverage_l1_active=coverage_l1_active,
                coverage_exempt_patterns=coverage_exempt,
                clean_round_threshold=_clean_threshold,
                backend=backend,
                pre_graph_findings=_pre_graph_findings,
                allow_unsnapshotted_context=bool(getattr(args, "allow_unsnapshotted_context", False)),
                wall_t0=_wall_t0,
                ctx_graph_triage=bool(_graph_impact_context),
                ctx_contract=bool(_contract_spec_a),
                ctx_whole_file=bool(_whole_file),
                ctx_canary=_load_canary_config(args, gate_data) is not None,
                local_contract_sha256=local_contract_sha256,
                **({"local_summary": local_summary} if local_summary is not None else {}),
                **(
                    {"ci_summary_state": ci_summary_state, "ci_summary_receipts": ci_summary_receipts}
                    if ci_summary_state is not None
                    else {}
                ),
                **({"invocation_audit": ordinary_audit} if ordinary_audit is not None else {}),
                **({"supplement_basis": supplement_basis} if supplement_basis is not None else {}),
            )
            if supplement_basis:
                digest, snapshot, origin_state = supplement_basis[-1]
                try:
                    origin_id = l1_provider.supplement_origin.seal(
                        cwd, resolved.git_diff, digest, snapshot, snapshot.receipt_digests, origin_state
                    )
                    if origin_id:
                        print(f"code-forge: L1 supplement origin: {origin_id}", file=sys.stderr)
                        l1_supplement_origin_issued = True
                except Exception:  # noqa: BLE001, S110 - optional recording cannot alter review verdict
                    pass
            # Keep advice and the final state reload in the same review lock.
            assertion_outcome = (
                _run_test_assertion_phase(resolved.git_diff, backend)
                if resolved.git_diff
                else _skip_test_assertion_phase(AssertionKind.NO_GIT_DIFF)
            )
            # SARIF emission in CI mode, inside lock scope.
            host_attribution = getattr(l1_provider, "last_host_attribution", None)
            explicit_host_view = getattr(args, "host_attributed", False)
            if explicit_host_view:
                _emit_host_attributed_view(host_attribution, state_path)
            if mode == Mode.CI:
                report_payload = _emit_ci_output(
                    state_path,
                    registry,
                    backend_name=(backend.name if backend.type == "api" else None),
                    backend_model=(backend.model if backend.type == "api" else None),
                    manifest=_manifest_a,
                    assertion_outcome=assertion_outcome,
                    **({"report_version": "v2"} if report_version == "v2" else {}),
                    show_host_attribution_summary=report_version != "v2" and not explicit_host_view,
                    **(
                        {
                            "detached_for": verdict,
                            "with_summary": default_summary or report_version == "ci-summary-v1",
                        }
                        if verdict is not Verdict.PENDING
                        and (default_summary or report_version in ("ci-v1", "ci-summary-v1"))
                        else {}
                    ),
                    **({"host_attribution": host_attribution} if host_attribution is not None else {}),
                    **(
                        {"summary_state_sha256": ci_summary_state[-1]}
                        if ci_summary_state
                        and (verdict != Verdict.PENDING or analysis_session is not None)
                        else {}
                    ),
                    **(
                        {"summary_receipt_snapshot": ci_summary_receipts[-1]}
                        if ci_summary_receipts
                        else {}
                    ),
                    **(
                        {"change_analysis_session": analysis_session}
                        if analysis_session is not None
                        else {}
                    ),
                )
            elif mode == Mode.LOCAL:
                emit_local_assertion_report(state_path, assertion_outcome)
                if getattr(args, "local_attribution_json", False):
                    _emit_host_attributed_view(host_attribution, state_path, as_json=True)
                if report_version in ("local-v1", "local-summary-v1") and verdict is not Verdict.PENDING:
                    # Detach counts before another review can replace state.
                    # Publication still waits for successful audit finalization.
                    summary = local_summary[0] if local_summary else None
                    from .local_review_report import LOCAL_NEXT_ACTION_CAPTURE_ENV

                    if (
                        report_version == "local-summary-v1"
                        and summary
                        and "l1RerunChecklist" in summary
                        and report_file is not None
                        and env.get(LOCAL_NEXT_ACTION_CAPTURE_ENV) == str(report_file)
                    ):
                        summary = {
                            **summary,
                            "l1NextAction": (
                                L1_RECOVERY_SUPPLEMENT
                                if l1_supplement_origin_issued
                                else L1_RECOVERY_FRESH_REVIEW
                            ),
                        }
                    report_payload = (
                        _local_review_report_counts(state_path, verdict, host_attribution),
                        summary,
                    )
    except BaseException as exc:  # noqa: BLE001 - retain original primary during cleanup
        primary = exc
        if isinstance(exc, LLMInvokeError) and not audit_diagnostics.contains(exc):
            # Preserve the legacy no-audit public wrapper.
            raise CliError("backend %s: %s" % (backend.name, exc)) from exc
        raise
    finally:
        if ordinary_audit is not None:
            ordinary_audit.finalize(primary)

    if (
        report_version in ("local-v1", "local-summary-v1", "ci-v1", "ci-summary-v1")
        and report_payload is not None
    ):
        counts, summary = report_payload
        _emit_review_report_file(report_file, lock_path, report_version, mode, verdict, counts, summary)
    if local_summary and report_version != "local-summary-v1":
        try:
            _emit_review_summary(
                Mode.LOCAL, local_summary[0], l1_supplement_origin_issued=l1_supplement_origin_issued
            )
        except OSError:
            # A failed optional write cannot replace the completed review result.
            pass
    return verdict


def _run_hold_loop(
    *,
    test_config_root=None,
    l2_clean_round_snapshot_reuse=False,
    mode,
    falsifier,
    autofixer,
    revert_fn,
    l1_provider,
    resolved,
    source_hash,
    baseline_repr,
    cwd,
    registry,
    max_rounds,
    max_fix_attempts,
    state_path,
    coverage_l1_active=True,
    coverage_exempt_patterns=None,
    clean_round_threshold=3,
    backend=None,
    pre_graph_findings=None,
    allow_unsnapshotted_context=False,
    input_fn=input,
    output_fn=print,
    wall_t0=None,
    exec_falsify=False,
    exec_falsify_timeout=120,
    exec_falsify_command=None,
    ctx_graph_triage=False,
    ctx_contract=False,
    ctx_whole_file=False,
    ctx_canary=False,
    local_contract_sha256=None,
    invocation_audit=None,
    local_summary: list[dict] | None = None,
    ci_summary_state: list[str] | None = None,
    ci_summary_receipts: list | None = None,
    supplement_basis: list | None = None,
) -> Verdict:
    """HOLD-resume loop. Bounded by MAX_HOLD_CYCLES."""
    for _cycle in range(MAX_HOLD_CYCLES):
        # Fresh runners per cycle to prevent cross-cycle state
        # accumulation (infra_errors, source_files).
        from .taint import TaintRunner
        from .runtime import RuntimeRunner
        from .legacy import LegacyRunner
        from .context_sources import GraphTriageSource
        from .daemon_state import DaemonStateRunner
        from .rulepack import RulepackRunner

        _taint_runner = TaintRunner()
        _runtime_runner = RuntimeRunner(backend=backend)
        from .gate_check import trusted_gate_data_or_error

        _trusted_ctx_gate = trusted_gate_data_or_error(  # #150
            config_root=test_config_root or cwd,
            source_root=cwd,
            base_sha=resolved.base_sha,
            allow_untracked=mode != Mode.CI,
        )
        _graph_triage_runner = GraphTriageSource(cwd, gate_config=_trusted_ctx_gate).advisory_runner(
            getattr(resolved, "head_sha", None), allow_unsnapshotted_context
        )
        _graph_triage_runner._cached_findings = pre_graph_findings
        _daemon_state_runner = DaemonStateRunner(backend=backend)
        _legacy_runner = LegacyRunner()
        _rulepack_runner = RulepackRunner()
        sm = StateMachine(
            mode=mode,
            falsifier=falsifier,
            autofixer=autofixer,
            revert_fn=revert_fn,
            l1_provider=l1_provider,
            resolved_review=resolved,
            source_hash=source_hash,
            baseline_spec_repr=baseline_repr,
            cwd=cwd,
            test_config_root=test_config_root,
            l2_clean_round_snapshot_reuse=bool(l2_clean_round_snapshot_reuse),
            registry=registry,
            max_total_rounds=max_rounds,
            max_fix_attempts=max_fix_attempts,
            coverage_l1_active=coverage_l1_active,
            coverage_exempt_patterns=coverage_exempt_patterns or [],
            clean_round_threshold=clean_round_threshold,
            # Without this the state machine falls back to its no-op
            # default, whose ([], []) is byte-identical to a mutation run
            # that found no survivors -- the CLI reported a gate it never
            # ran. build_l2_runner degrades to MUTATION_SKIPPED when mutmut
            # is absent, so this costs nothing where it cannot measure.
            l2_runner=_l2_runner_for(resolved, cwd),
            e2e_runner=build_e2e_checker(),
            advisory_runners=[
                _taint_runner,
                _runtime_runner,
                _graph_triage_runner,
                _daemon_state_runner,
                _legacy_runner,
                _rulepack_runner,
            ],
            exec_falsify=exec_falsify,
            exec_falsify_timeout=exec_falsify_timeout,
            exec_falsify_command=exec_falsify_command,
            ctx_graph_triage=ctx_graph_triage,
            ctx_contract=ctx_contract,
            ctx_whole_file=ctx_whole_file,
            ctx_canary=ctx_canary,
            local_contract_sha256=local_contract_sha256,
            **(
                {"capture_report_state": True}
                if local_summary is not None
                or ci_summary_state is not None
                or supplement_basis is not None
                else {}
            ),
            **({"invocation_audit": invocation_audit} if invocation_audit is not None else {}),
        )
        verdict = sm.run()
        if l1_provider is not None:
            attribution = getattr(sm, "host_attribution", None)
            digest = getattr(sm, "host_attribution_state_sha256", None)
            l1_provider.last_host_attribution = (
                {**attribution, "state_sha256": digest} if attribution and digest else None
            )
        # CLI-08 B6: load final state from disk for cost fields.
        # PENDING is not exempt: a CI run that ended PENDING with
        # UNCERTAIN findings still spent tokens, and the cost line
        # is the only place they are reported.
        from .state import load_state as _load_cost_state

        final_state = _load_cost_state(state_path)
        if final_state is not None and final_state.cost_passes > 0:
            total_tokens = final_state.cost_total_input + final_state.cost_total_output
            if total_tokens > 0:
                token_str = "%d tokens (%d in + %d out" % (
                    total_tokens,
                    final_state.cost_total_input,
                    final_state.cost_total_output,
                )
                # A caching backend reports input as the uncached delta,
                # so the cached count rides along when present -- without
                # it a fully cached run prints a deceptively small total.
                if final_state.cost_total_cached > 0:
                    token_str += ", %d cached" % (final_state.cost_total_cached,)
                token_str += ")"
            else:
                token_str = "tokens: N/A (cli backend)"
            cost_line = "code-forge: cost: %s, %d passes, %.1fs" % (
                token_str,
                final_state.cost_passes,
                final_state.cost_total_duration,
            )
            if wall_t0 is not None:
                cost_line += " (wall: %.1fs)" % (time.monotonic() - wall_t0)
            print(cost_line, file=sys.stderr)
        # CI may end PENDING. Bind its findings to the same write as a terminal verdict.
        if ci_summary_state is not None and (
            digest := getattr(sm, "host_attribution_state_sha256", None)
        ):
            ci_summary_state.append(digest)
            if verdict != Verdict.PENDING and ci_summary_receipts is not None:
                ci_summary_receipts.append(getattr(sm, "report_l1_receipts", None))
        if verdict != Verdict.PENDING:
            if supplement_basis is not None and verdict in L1_CHECKLIST_VERDICTS:
                snapshot = sm.report_l1_receipts
                digest = sm.host_attribution_state_sha256
                if final_state is not None and final_state.verdict is verdict and snapshot and digest:
                    supplement_basis.append((digest, snapshot, final_state))
            if local_summary is not None:
                summary = _local_terminal_summary(
                    state_path,
                    verdict,
                    sm.host_attribution_state_sha256,
                    sm.host_attribution,
                    getattr(sm, "report_l1_receipts", None),
                )
                if summary is not None:
                    local_summary.append(summary)
            return verdict
        # M3: load state from disk (public API, not sm._state).
        from .state import load_state

        loaded = load_state(state_path)
        if loaded is None:
            return Verdict.ESCALATED
        if mode == Mode.CI:
            # GATE-01b: CI never enters HOLD -- there is no human at
            # the keyboard to answer it. Return PENDING so the caller
            # sees the UNCERTAIN findings in state.json instead of
            # hanging on a prompt that never gets input.
            return Verdict.PENDING
        try:
            run_hold_ui(
                loaded,
                state_path,
                input_fn=input_fn,
                output_fn=output_fn,
            )
        except HoldAborted as exc:
            print(
                "code-forge: %s; state preserved at %s" % (exc, state_path),
                file=sys.stderr,
            )
            return Verdict.PENDING

    # MAX_HOLD_CYCLES exhausted.
    from .state import State, load_state, save_state

    final = load_state(state_path)
    if final is None:
        # fallback if state.json deleted mid-run.
        final = State(
            mode=mode,
            source_hash=source_hash,
            baseline_spec_repr=baseline_repr,
        )
    final.infra_errors.append(
        "MAX_HOLD_CYCLES=%d exhausted; human re-entered HOLD too many times" % MAX_HOLD_CYCLES
    )
    final.verdict = Verdict.ESCALATED
    final.converged = False
    save_state(final, state_path)
    return Verdict.ESCALATED


def _run_mutation_check(args, cwd: Path) -> int:
    """Synchronous wrapper for mutation-check subcommand.

    Reads diff-scoped files from git, calls run_mutation(), translates
    findings to exit code.

    Exit codes:
      0  PASS (no survivors)
      1  FAIL (survivors found)
      2  CLI_ERROR (git or invocation error)
    """
    from .mutation import (
        run_mutation,
        _mutation_outcome,
        capture_mutation_source_guard,
        mutation_source_guard_matches,
    )
    from .mutation_findings import (
        apply_mutation_ledger_dispositions,
        decode_mutation_survivor_details,
        mutation_review_context,
    )

    review_head = None
    source_guard = None

    # Resolve diff source.
    if args.diff is not None:
        diff_path = Path(args.diff)
        if not diff_path.exists():
            print(
                "code-forge: mutation-check: diff file not found: %s" % args.diff,
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR
        try:
            diff_text = diff_path.read_text(encoding="utf-8")
        except OSError as exc:
            print(
                "code-forge: mutation-check: cannot read diff: %s" % exc,
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR
    else:
        # Uncommitted changes via git diff.
        from .git import _MACHINE_DIFF_OPTIONS

        try:
            try:
                review_head = _git_head(cwd)
            except (OSError, RuntimeError) as exc:
                # A missing executable rules out the diff, too. Other HEAD
                # failures only prevent ledger decisions from being applied.
                if isinstance(exc, FileNotFoundError):
                    raise
            result = subprocess.run(
                ["git", "diff", *_MACHINE_DIFF_OPTIONS, "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                cwd=str(cwd),
                env=git_subprocess_env(keep_index=True),
            )
            if result.returncode != 0:
                print(
                    "code-forge: mutation-check: git diff failed: %s" % result.stderr.strip(),
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR
            diff_text = result.stdout
        except FileNotFoundError:
            print(
                "code-forge: mutation-check: git not found",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

    from .diff import get_changed_files, get_removed_files

    # Semantic deletions have no reviewed post-image even if local bytes remain.
    removed_files = set(get_removed_files(diff_text))
    diff_files = [path for path in get_changed_files(diff_text) if path not in removed_files]

    # Apply --paths glob filter if requested.
    if getattr(args, "paths", None):
        from fnmatch import fnmatch as _fnmatch

        glob_pat = args.paths
        diff_files = [f for f in diff_files if _fnmatch(f, glob_pat)]

    if args.diff is None:
        source_guard = capture_mutation_source_guard(
            source_root=cwd,
            target_kind="WORKING",
            base_sha=review_head,
            head_sha=review_head,
            git_diff=diff_text,
            paths=tuple(diff_files),
            diff_paths=(),
            selection="TRACKED_WORKING",
        )

    from .gate_check import load_gate_config

    test_config = {}
    config_path = cwd / ".code-forge" / "gate.yaml"
    try:
        test_config = load_gate_config(config_path, validate_hook_keys=False)["test"]
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        print(f"code-forge: mutation-check: {exc}", file=sys.stderr)
        return EXIT_CLI_ERROR

    from .mutation_config import (
        DEFAULT_MUTATION_TIMEOUT,
        mutation_baseline_timeout,
        mutation_test_command,
        validate_mutation_timeout,
    )

    timeout = (
        args.timeout
        if args.timeout is not None
        else test_config.get("mutation_timeout_seconds", DEFAULT_MUTATION_TIMEOUT)
    )
    try:
        validate_mutation_timeout(timeout, "--timeout")
    except ValueError as exc:
        print(f"code-forge: mutation-check: {exc}", file=sys.stderr)
        return EXIT_CLI_ERROR

    if "mutation_command" not in test_config and "command" not in test_config:
        test_config["command"] = ["pytest", "--tb=no", "-q"]
    try:
        baseline_cmd = mutation_test_command(test_config)
        baseline_timeout = mutation_baseline_timeout(test_config)
    except ValueError as exc:
        print(f"code-forge: mutation-check: {exc}", file=sys.stderr)
        return EXIT_CLI_ERROR
    memory_mb = test_config.get("mutation_memory_limit_mb")
    evidence = {}
    try:
        findings, infra_errors = run_mutation(
            diff_files=diff_files,
            baseline_cmd=baseline_cmd,
            timeout=timeout,
            cwd=cwd,
            baseline_timeout=baseline_timeout,
            also_copy=test_config.get("also_copy"),
            max_children=test_config.get("mutation_max_children"),
            memory_limit_bytes=memory_mb * 1024**2 if memory_mb is not None else None,
            mutation_skip_globs=test_config.get("mutation_skip_globs"),
            mutation_include_globs=test_config.get("mutation_include_globs"),
            _evidence=evidence,
        )
    except ValueError as exc:
        print(f"code-forge: mutation-check: {exc}", file=sys.stderr)
        return EXIT_CLI_ERROR
    if "baseline_env_retry" in evidence:
        from .baseline_guard import env_retry_note

        print(
            "code-forge: mutation-check: NOTE: %s" % env_retry_note(evidence["baseline_env_retry"]),
            file=sys.stderr,
        )
    same_head = False
    if review_head is not None:
        try:
            same_head = _git_head(cwd) == review_head
        except (OSError, RuntimeError):
            # Keep the measured survivors if HEAD can no longer be verified.
            pass
    same_source = mutation_source_guard_matches(source_guard, source_root=cwd)
    if args.diff is None and not same_source:
        print(
            "code-forge: mutation-check: source changed or review capture unavailable; "
            "native ruling refused",
            file=sys.stderr,
        )

    skipped = [f for f in findings if f.id == "MUTATION_SKIPPED"]
    quiet = {"mutation-tests-only", "mutation-no-adapter"}
    for item in skipped:
        print("code-forge: mutation-check: SKIP: %s" % item.description, file=sys.stderr)
    quiet_skip = bool(skipped) and all(item.fingerprint in quiet for item in skipped)
    echoed = {item.description for item in skipped}
    errors = [err for err in infra_errors if not (quiet_skip and err in echoed)]
    for err in errors:
        print("code-forge: mutation-check: %s" % err, file=sys.stderr)
    if errors:
        return EXIT_CLI_ERROR

    tool_errors = [f for f in findings if f.id == "MUTATION_ERROR"]
    if tool_errors:
        for error in tool_errors:
            print(f"code-forge: mutation-check: {error.description}", file=sys.stderr)
        return EXIT_UNRELIABLE

    if any(f.fingerprint not in quiet for f in skipped):
        return EXIT_CLI_ERROR

    diagnostics = [f for f in findings if f.id != "MUTATION_SKIPPED" and is_mutation_diagnostic(f)]
    if diagnostics:
        for diagnostic in diagnostics:
            print(
                "code-forge: mutation-check: unresolved mutation result: %s" % diagnostic.description,
                file=sys.stderr,
            )
        return EXIT_CLI_ERROR

    context = (
        mutation_review_context(
            source_root=cwd,
            base_sha=review_head,
            head_sha=review_head,
            git_diff=diff_text,
        )
        if same_head and same_source
        else None
    )
    decoded = (
        decode_mutation_survivor_details(
            _mutation_outcome(findings, infra_errors, evidence, review_context=context),
            review_context=context,
            include_timeout_diagnostics=True,
        )
        if context is not None
        else None
    )
    if decoded is not None:
        for finding in decoded:
            if finding.id.startswith("mutation-timeout-"):
                print("code-forge: mutation-check: " + finding.description, file=sys.stderr)
    notes = apply_mutation_ledger_dispositions(
        findings,
        source_root=cwd,
        base_sha=review_head,
        head_sha=review_head,
        git_diff=diff_text,
        eligible_measurement=decoded is not None,
    )
    for note in notes:
        print("code-forge: mutation-check: %s" % note, file=sys.stderr)
    survivors = [f for f in findings if is_mutation_survivor(f)]
    if survivors:
        print(
            "code-forge: mutation-check: %d survivor(s) found" % len(survivors),
            file=sys.stderr,
        )
        for s in survivors:
            print(
                "  %s" % s.description,
                file=sys.stderr,
            )
        return EXIT_FAIL

    if not skipped:
        print("code-forge: mutation-check: PASS", file=sys.stderr)
    return EXIT_PASS


def _run_e2e_check_cmd(args, cwd: Path) -> int:
    """Synchronous wrapper for e2e-check subcommand.

    Reads diff text, calls run_e2e_check(), translates findings to exit code.

    Exit codes:
      0  PASS (no UNCERTAIN findings or no diff)
      1  FAIL (UNCERTAIN findings present -- P2 equivalent)
      2  CLI_ERROR (diff read error)
    """
    from .e2e_check import run_e2e_check
    from .disposition import Disposition

    repo_root = Path(args.repo_root) if args.repo_root else cwd

    # Resolve diff source.
    if args.diff is not None:
        diff_path = Path(args.diff)
        if not diff_path.exists():
            print(
                "code-forge: e2e-check: diff file not found: %s" % args.diff,
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR
        try:
            diff_text = diff_path.read_text(encoding="utf-8")
        except OSError as exc:
            print(
                "code-forge: e2e-check: cannot read diff: %s" % exc,
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR
    else:
        import subprocess

        try:
            result = subprocess.run(
                machine_diff_command("HEAD", binary=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                cwd=str(cwd),
                env=git_subprocess_env(keep_index=True),
            )
            if result.returncode != 0:
                print(
                    "code-forge: e2e-check: git diff failed: %s" % result.stderr.strip(),
                    file=sys.stderr,
                )
                return EXIT_CLI_ERROR
            diff_text = result.stdout
        except FileNotFoundError:
            print(
                "code-forge: e2e-check: git not found",
                file=sys.stderr,
            )
            return EXIT_CLI_ERROR

    if not diff_text or not diff_text.strip():
        print("code-forge: e2e-check: no diff -- SKIP", file=sys.stderr)
        return EXIT_PASS

    findings, infra_errors = run_e2e_check(
        diff_text=diff_text,
        repo_root=repo_root,
    )

    for err in infra_errors:
        print("code-forge: e2e-check: %s" % err, file=sys.stderr)

    # UNCERTAIN findings are the P2-equivalent gate failures.
    uncertain = [f for f in findings if f.disposition == Disposition.UNCERTAIN]
    if uncertain:
        print(
            "code-forge: e2e-check: %d finding(s)" % len(uncertain),
            file=sys.stderr,
        )
        for f in uncertain:
            print("  %s" % f.description, file=sys.stderr)
        return EXIT_FAIL

    # Advisory (DISMISSED) findings from E2E_CHECK Layer 1: surface them
    # so the user knows the heuristic fired.  Exit code stays 0 --
    # advisories never block.
    advisories = [
        f for f in findings if f.disposition == Disposition.DISMISSED and f.source == "E2E_CHECK"
    ]
    for f in advisories:
        print(
            "code-forge: e2e-check: ADVISORY (non-blocking): %s" % f.description,
            file=sys.stderr,
        )

    if advisories:
        print(
            "code-forge: e2e-check: PASS (%d %s)"
            % (len(advisories), "advisory" if len(advisories) == 1 else "advisories"),
            file=sys.stderr,
        )
    else:
        print("code-forge: e2e-check: PASS", file=sys.stderr)
    return EXIT_PASS


def _resolve_whole_file_specs(args, cwd: Path):
    """Resolve --whole-file paths into (baseline, head, paths) tuple.

    Returns None when --whole-file is not set so callers can fall through
    to their normal logic.

    When set, validates all paths are relative and under cwd, enforces
    mutual-exclusion with --committed/--baseline/--head, and
    returns a 3-tuple: (EmptyBaseline(), head_spec, [Path, ...]).
    """
    whole_file = getattr(args, "whole_file", None)
    if whole_file is None:
        return None
    in_git = is_git_repo(cwd)
    # Mutual-exclusion: --whole-file conflicts with mode-selection flags
    if getattr(args, "committed", False):
        raise CliError("--whole-file cannot be combined with --committed")
    if args.baseline is not None:
        raise CliError("--whole-file cannot be combined with --baseline")
    if args.head is not None:
        raise CliError("--whole-file cannot be combined with --head")
    if getattr(args, "paths", None):
        raise CliError("--whole-file cannot be combined with positional paths")
    # Path validation: all entries must be relative and under cwd
    cwd_resolved = cwd.resolve()
    for p in whole_file:
        pp = Path(p)
        if pp.is_absolute():
            raise CliError("--whole-file: path must be relative, got: %s" % p)
        resolved_p = (cwd / pp).resolve()
        try:
            resolved_p.relative_to(cwd_resolved)
        except ValueError as exc:
            raise CliError("--whole-file: path escapes repo root: %s" % p) from exc
    head_spec = GitRefBaseline("WORKING") if in_git else None
    return EmptyBaseline(), head_spec, [Path(p) for p in whole_file]


def _build_baseline_specs(
    args,
    cwd: Path,
    warn=None,
) -> tuple:
    """Parse --baseline + --head into BaselineSpec union members."""
    in_git = is_git_repo(cwd)

    # Handle --whole-file via shared resolver; keep 2-tuple return for callers
    wf_result = _resolve_whole_file_specs(args, cwd)
    if wf_result is not None:
        baseline, head, _ = wf_result
        return baseline, head

    # Check --committed conflicts first
    if args.committed:
        if args.baseline is not None:
            raise CliError("--committed cannot be combined with --baseline")
        if args.head is not None:
            raise CliError("--committed cannot be combined with --head")
    # Apply --committed mapping
    if args.committed:
        baseline = GitRefBaseline("HEAD~1")
        head = GitRefBaseline("HEAD")
        return baseline, head

    if args.baseline is None:
        baseline = GitRefBaseline("HEAD") if in_git else EmptyBaseline()
    elif args.baseline == "empty":
        baseline = EmptyBaseline()
    elif args.baseline.startswith(".code-forge/snapshots/") or (
        args.baseline.endswith(".json") and "snapshots" in args.baseline
    ):
        baseline = SnapshotBaseline(path=Path(args.baseline))
    else:
        baseline = GitRefBaseline(args.baseline)

    if args.head is None:
        head = GitRefBaseline("WORKING") if in_git else None
    else:
        head = GitRefBaseline(args.head)
    return baseline, head


def _paths(args, cwd: Path, resolved=None) -> list:
    """H4: derive paths from explicit args OR git_diff extraction."""
    wf_result = _resolve_whole_file_specs(args, cwd)
    if wf_result is not None:
        _, _, paths_list = wf_result
        return paths_list
    if args.paths:
        return [Path(p) for p in args.paths]
    if resolved is None:
        return []
    if resolved.mode_hint == "git" and resolved.git_diff:
        from .diff import get_changed_files

        return [Path(p) for p in get_changed_files(resolved.git_diff)]
    if resolved.mode_hint == "non-git":
        raise CliError(
            "non-git mode requires explicit paths argument(s); no files would be reviewed otherwise"
        )
    return []


def _run_install_skill(args, cwd: Path) -> int:
    """Install bundled review skills into an agent skill directory.

    Target directory conventions (subject to change as agent ecosystems evolve):
      claude    -> ~/.claude/skills/
      vscode    -> <cwd>/.claude/skills/
      universal -> <cwd>/.agents/skills/
      --dest D  -> D/

    Returns 0 on success, 2 on CLI_ERROR.
    """
    import shutil
    from importlib.resources import files as _pkg_files

    quiet = args.quiet

    def _info(msg: str) -> None:
        if not quiet:
            print("code-forge: install-skill: %s" % msg)

    def _warn(msg: str) -> None:
        print("code-forge: install-skill: %s" % msg, file=sys.stderr)

    # Resolve destination directory
    if args.dest is not None:
        dest_root = Path(args.dest)
    elif args.target == "claude":
        dest_root = Path.home() / ".claude" / "skills"
    elif args.target == "vscode":
        dest_root = cwd / ".claude" / "skills"
    elif args.target == "universal":
        dest_root = cwd / ".agents" / "skills"
    else:
        _warn("unknown target: %s" % args.target)
        return EXIT_CLI_ERROR

    # Locate bundled skills via importlib.resources
    try:
        src_root = _pkg_files("code_forge") / "skills"
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - packaging fault, exits with error
        _warn("cannot locate bundled skills: %s" % exc)
        return EXIT_CLI_ERROR

    # Build list of skill names to install
    if args.skill is not None:
        # Reject names that contain path separators (path traversal guard)
        if "/" in args.skill or "\\" in args.skill or args.skill in (".", ".."):
            _warn("invalid skill name: %s" % args.skill)
            return EXIT_CLI_ERROR
        skill_src = src_root / args.skill

        def _show_available() -> None:
            try:
                avail = sorted(e.name for e in src_root.iterdir() if e.is_dir())
            except MemoryError:
                raise
            except Exception:  # noqa: BLE001 - advisory listing only
                avail = []
            if avail:
                _warn("available skills: %s" % ", ".join(avail))

        # Validate the named skill exists in the bundle
        try:
            # Access __iter__ or check the traversable exists
            skill_files = list(skill_src.iterdir())
            if not skill_files:
                _warn("skill not found in bundle: %s" % args.skill)
                _show_available()
                return EXIT_CLI_ERROR
        except (FileNotFoundError, NotADirectoryError, TypeError):
            _warn("skill not found in bundle: %s" % args.skill)
            _show_available()
            return EXIT_CLI_ERROR
        skill_names = [args.skill]
    else:
        try:
            skill_names = sorted(entry.name for entry in src_root.iterdir() if entry.is_dir())
        except MemoryError:
            raise
        except Exception as exc:  # noqa: BLE001 - packaging fault, exits with error
            _warn("cannot list bundled skills: %s" % exc)
            return EXIT_CLI_ERROR
        if not skill_names:
            _warn("no bundled skills found")
            return EXIT_CLI_ERROR

    # Create destination root if needed
    try:
        dest_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _warn("cannot create destination directory %s: %s" % (dest_root, exc))
        return EXIT_CLI_ERROR

    # Copy each skill
    for name in skill_names:
        skill_src_dir = src_root / name
        skill_dest_dir = dest_root / name

        if skill_dest_dir.exists() and not args.force:
            _warn("SKIP %s (exists; use --force to overwrite)" % name)
            continue

        # If force and dest exists, remove it first
        if skill_dest_dir.exists() and args.force:
            try:
                shutil.rmtree(str(skill_dest_dir))
            except OSError as exc:
                _warn("cannot remove existing %s: %s" % (skill_dest_dir, exc))
                return EXIT_CLI_ERROR

        # Copy from importlib.resources traversable to filesystem
        # importlib.resources Traversable does not support shutil.copytree
        # directly; walk the traversable tree manually.
        try:
            _copy_traversable_tree(skill_src_dir, skill_dest_dir)
        except OSError as exc:
            _warn("failed to copy %s: %s" % (name, exc))
            return EXIT_CLI_ERROR

        _info("INSTALLED %s -> %s" % (name, skill_dest_dir))

    return EXIT_PASS


def _copy_traversable_tree(src, dest: Path) -> None:
    """Recursively copy an importlib.resources Traversable tree to dest.

    dest is created by this function. Caller must ensure it does not exist.
    """
    dest.mkdir(parents=True, exist_ok=True)
    for entry in src.iterdir():
        child_dest = dest / entry.name
        if entry.is_dir():
            _copy_traversable_tree(entry, child_dest)
        else:
            child_dest.write_bytes(entry.read_bytes())


def _run_detect(args, cwd: Path) -> int:
    """Run toolchain detection and generate tools.yaml.

    Lazy-imports detect_and_init to avoid circular imports and
    keep startup fast for other subcommands.

    Returns:
        EXIT_PASS on success, EXIT_CLI_ERROR on detection failure.
    """
    from .detect import detect_and_init

    try:
        detect_and_init(cwd, force=args.force)
    except CliError as exc:
        print(
            "code-forge: detect: %s" % exc,
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR
    return EXIT_PASS


def _run_lenses(args, cwd: Path) -> int:
    """Print the lens text for ``args.lens_pass`` when the switch is effective.

    Read-only: gate.yaml is read from ``cwd/.code-forge`` (no workspace
    climb) and trust is checked through ``_load_trusted_review_lenses``,
    which never writes trusted.json. Stdout carries only the lens bytes;
    warnings go to stderr. Off, untrusted and non-bool all exit 0 with
    empty stdout; an unparseable gate.yaml exits non-zero.
    """
    from .lenses import LENS_BLOCK, selection_line

    gate_yaml_path = cwd / ".code-forge" / "gate.yaml"

    def _warn(msg: str) -> None:
        print("code-forge: lenses: %s" % msg, file=sys.stderr)

    try:
        enabled = _load_trusted_review_lenses(gate_yaml_path, _warn)
    except CliError as exc:
        print("code-forge: lenses: %s" % exc, file=sys.stderr)
        return EXIT_CLI_ERROR
    except (OSError, UnicodeDecodeError) as exc:
        print("code-forge: lenses: cannot read gate.yaml: %s" % exc, file=sys.stderr)
        return EXIT_CLI_ERROR
    if enabled:
        sys.stdout.write(LENS_BLOCK + selection_line(args.lens_pass))
        sys.stdout.flush()
    return EXIT_PASS


def _run_resolve_outlet(env, cwd: Path) -> int:
    """Resolve and print the active review outlet.

    Returns:
        EXIT_PASS on success.
        EXIT_FAIL on backend-unreachable (runtime condition).
        EXIT_CLI_ERROR on config/validation error (ValueError).
    """
    from .outlet_resolver import resolve_outlet

    gate_yaml_path = cwd / ".code-forge" / "gate.yaml"
    cfgs, _ro_gd = _load_gate_backends(gate_yaml_path)
    cfgs = _merge_user_into(cfgs, _ro_gd)

    def _reachability():
        from .backend import resolve_backend, probe_backend

        backend = resolve_backend(env, configs=cfgs, cli_value=None)
        return probe_backend(backend, env=env)

    try:
        outlet = resolve_outlet(
            env,
            gate_yaml_path if gate_yaml_path.exists() else None,
            cli_value=None,
            configs=cfgs,
            reachability_fn=_reachability,
        )
        print(outlet)
        return EXIT_PASS
    except CliError as exc:
        print(
            "code-forge: resolve-outlet: %s" % exc,
            file=sys.stderr,
        )
        return EXIT_FAIL
    except ValueError as exc:
        print(
            "code-forge: resolve-outlet: %s" % exc,
            file=sys.stderr,
        )
        return EXIT_CLI_ERROR


if __name__ == "__main__":
    sys.exit(main())
