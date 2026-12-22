# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Cross-repo merge review orchestration.

Provides diff acquisition, joint context assembly, and per-repo
isolation utilities.
"""

from __future__ import annotations

import contextlib
import os
import signal
import shutil
import tempfile
import threading
from pathlib import Path

import yaml

from .diff import get_changed_files
from .falsify import validate_falsify_timeout_seconds
from .git import git_diff, resolve_git_ref
from .verify import _load_receipts


class _PerRepoCwdCleanup(contextlib.ExitStack):
    """Keep a pending host error when owned cwd callbacks raise."""

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        except BaseException:  # noqa: BLE001 -- Cleanup failures must not replace an existing body error.
            if exc_type is None:
                raise
            return False


@contextlib.contextmanager
def _defer_worker_signals():
    """Replay cancellation after every owned worker has finished source cleanup."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    signals = (signal.SIGINT, signal.SIGTERM)
    previous = {signum: signal.getsignal(signum) for signum in signals}
    pending = []

    def defer(signum, frame):
        pending.append((signum, frame))

    try:
        for signum in signals:
            signal.signal(signum, defer)
        yield
    finally:
        first_error = None

        def remember(signum, exc):
            nonlocal first_error
            if first_error is None:
                first_error = exc
            else:
                first_error.add_note("Additional signal %s raised %s" % (signum, type(exc).__name__))

        next_pending = 0

        def replay_pending():
            nonlocal next_pending
            while next_pending < len(pending):
                signum, frame = pending[next_pending]
                next_pending += 1
                try:
                    handler = previous[signum]
                    if callable(handler):
                        handler(signum, frame)
                    elif handler != signal.SIG_IGN:
                        raise KeyboardInterrupt
                except BaseException as exc:  # noqa: BLE001 - replay every queued signal handler
                    remember(signum, exc)

        try:
            replay_pending()
        finally:
            for signum, handler in previous.items():
                try:
                    signal.signal(signum, handler)
                except BaseException as exc:  # noqa: BLE001 - finish restoration before propagating cancellation
                    remember(signum, exc)
            replay_pending()
        if first_error is not None:
            raise first_error


def _recovery_parents(source_roots: set[Path]) -> dict[Path, Path]:
    """Keep preservation namespaces outside every participating source root."""
    parents = {}
    for source_root in source_roots:
        parent = source_root.parent
        while any(parent.is_relative_to(root) for root in source_roots):
            if parent.parent == parent:
                raise ValueError("cannot place FIXVAL recovery outside participating source roots")
            parent = parent.parent
        parents[source_root] = parent
    return parents


class RepositoryFalsifier:
    """Route qualified L1 findings without widening any falsifier diff."""

    def __init__(self, primary, repositories, diffs=None, roots=None):
        self.primary = primary
        self.repositories = repositories
        self.diffs = diffs or {}
        self.roots = roots or {}
        self._diff_text = getattr(primary, "_diff_text", None)

    def evidence_scope(self, finding):
        """(owning repo diff, repo-local path, owning repo root or None) for
        binding a finding's own excerpt, or None when the identity is not a
        reviewed repository."""
        identity, _separator, path = finding.file.partition("/")
        if identity not in self.repositories:
            return None
        return self.diffs.get(identity), path, self.roots.get(identity)

    def falsify(self, finding):
        from dataclasses import replace
        from .llm_invoke import FalsifyProtocolError

        identity, separator, path = finding.file.partition("/")
        target = self.repositories.get(identity)
        if target is None:
            if finding.source != "L1":
                return self.primary.falsify(finding)
            raise FalsifyProtocolError("INFRA: unknown finding repository/source identity")
        local = replace(finding, file=path)
        return target.falsify(local)


def get_sibling_diff(repo_path: Path, ref_spec: str) -> str:
    """Acquire unified diff for a sibling repo.

    Args:
        repo_path: resolved absolute path to sibling repo dir.
        ref_spec: "baseline..head" format (e.g. "main..feature-x").

    Returns:
        Unified diff string (empty string if no changes).

    Raises:
        ValueError: if ref_spec format is wrong.
        BaselineResolutionError: if a ref does not exist (from git.py).
            Never caught here -- caller sees it directly (fail-closed).
    """
    if ".." not in ref_spec or "..." in ref_spec:
        raise ValueError("ref_spec must be 'baseline..head', got: %r" % ref_spec)
    baseline_ref, head_ref = ref_spec.split("..", 1)
    if not baseline_ref or not head_ref:
        raise ValueError("ref_spec must be 'baseline..head', got: %r" % ref_spec)
    from .gate_check import _validate_ref_part

    _validate_ref_part("baseline", baseline_ref, "ref_spec")
    _validate_ref_part("head", head_ref, "ref_spec")
    resolve_git_ref(baseline_ref, repo_path)
    resolve_git_ref(head_ref, repo_path)
    return git_diff(baseline_ref, head_ref, [], repo_path)


def build_cross_repo_context(
    repos: list[dict],
) -> str:
    """Assemble joint review context string from per-repo diffs.

    Args:
        repos: list of {"label": str, "ref": str, "diff": str} dicts.

    Returns:
        A string with summary header, per-repo stats, and labeled diff
        blocks.  Empty string if repos list is empty.
    """
    if not repos:
        return ""

    # Summary header
    header = "Cross-repo review: " + " + ".join("%s (%s)" % (r["label"], r["ref"]) for r in repos)

    # Per-repo stats and blocks
    stats_lines = []
    blocks = []
    for r in repos:
        label = r["label"]
        ref = r["ref"]
        diff = r["diff"]

        if diff:
            lines = diff.splitlines()
            files_changed = sum(1 for line in lines if line.startswith("diff --git "))
            added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
            removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
            stats_lines.append(
                "%s: %d file%s changed, +%d/-%d"
                % (
                    label,
                    files_changed,
                    "s" if files_changed != 1 else "",
                    added,
                    removed,
                )
            )
            blocks.append("## Repo: [%s] (%s)\n%s\n" % (label, ref, diff))
        else:
            stats_lines.append("%s: no changes" % label)
            blocks.append("## Repo: [%s] (%s)\n(no changes)\n" % (label, ref))

    return header + "\n" + "\n".join(stats_lines) + "\n" + "\n".join(blocks)


def make_per_repo_cwd(
    label: str,
    gate_config: dict | None = None,
) -> Path:
    """Create isolated .code-forge/ work dir for a single StateMachine thread.

    Args:
        label: identifier used in the temp dir prefix.
        gate_config: if provided, written as gate.yaml into the
            .code-forge/ subdir (eliminates TOCTOU on disk re-read).

    Returns:
        Path to the temp dir.  Caller must clean up via
        shutil.rmtree or tempfile.TemporaryDirectory.
    """
    tmp_dir = Path(tempfile.mkdtemp(prefix="forge-cross-%s-" % label))
    code_forge_dir = tmp_dir / ".code-forge"
    code_forge_dir.mkdir()
    if gate_config is not None:
        (code_forge_dir / "gate.yaml").write_text(
            yaml.safe_dump(gate_config, default_flow_style=False), encoding="utf-8"
        )
    return tmp_dir


def derive_source_files(
    repo_path: Path,
    per_repo_diff: str,
) -> list[Path]:
    """Derive changed-file list as lexical absolute paths without following symlinks.

    Args:
        repo_path: absolute path to the repo root.
        per_repo_diff: unified diff text for this repo.

    Returns:
        List of absolute Path objects for each changed file.
        Empty list when per_repo_diff is empty (no changes).
    """
    if not per_repo_diff:
        return []
    rel_files = get_changed_files(per_repo_diff)
    return [Path(os.path.abspath(repo_path / f)) for f in rel_files]


def run_cross_repo(
    *,
    primary_path: Path,
    primary_ref: str,
    primary_label: str,
    siblings: list[dict],
    gate_config: dict,
    mode,
    engine_choice: str,
    backend,
    max_rounds: int,
    max_fix_attempts: int,
    clean_round_threshold: int,
    output_fn=print,
    focus_spec: str = "",
    scope_ticket_directory: Path | None = None,
    diagnostic_ticket_directory: Path | None = None,
    falsify_timeout_s: int = 0,
    falsify_idle_timeout_s: int = 0,
    _diagnostic_completion=None,
):
    """Orchestrate cross-repo parallel review.

    Acquires diffs for primary + all siblings, assembles joint context,
    launches one StateMachine thread per repo (with per-repo ephemeral
    cwd), collects verdicts, and merges them per the primary-authoritative
    rule.  Per-repo tmp cwds are cleaned up on exit.

    Canonical source locks cover diff capture, live-source LOCAL transactions,
    thread completion and receipt collection. Per-repo temporary cwds isolate
    review state while source transactions remain serialized.
    output_fn also receives immediate advisories from the primary worker thread.
    falsify_timeout_s and falsify_idle_timeout_s bound each repo's falsifier
    wall-clock and idle timeouts in seconds; 0 keeps the falsifier default.

    Returns the joint Verdict (primary-authoritative).
    """
    validate_falsify_timeout_seconds(falsify_timeout_s, "falsify_timeout_s")
    validate_falsify_timeout_seconds(falsify_idle_timeout_s, "falsify_idle_timeout_s")
    from .autofix import NoChangeAutoFixer
    from .baseline import ResolvedReview
    from .factories import build_falsifier, build_l1_provider
    from .llm_invoke import Usage
    from .source import compute_source_hash
    from .state import Verdict
    from uuid import uuid4

    execution_id = str(uuid4())
    if _diagnostic_completion is not None:
        from ._diagnostic_completion import DiagnosticCompletion

        if type(_diagnostic_completion) is not DiagnosticCompletion:
            raise ValueError("invalid private diagnostic completion")
        _diagnostic_completion.claim(execution_id)

    # -- Step 1: validate siblings (before any git access) --
    from .detect import detect_toolchain
    from .gate_check import validate_siblings

    primary_lang = detect_toolchain(primary_path).language
    # Narrow base: primary_path / ".code-forge" gives
    # gate_root = primary_path -- same containment boundary as
    # the dispatch caller and load_gate_config.  Makes
    # run_cross_repo self-authoritative for path safety.
    validate_siblings(
        siblings,
        gate_yaml_dir=primary_path / ".code-forge",
        primary_language=primary_lang,
    )

    from .lock import ForgeLock

    primary_path = primary_path.resolve()
    source_roots = {primary_path, *(Path(sib["repo"]).resolve() for sib in siblings)}
    with contextlib.ExitStack() as source_locks:
        for source_root in sorted(source_roots, key=str):
            source_locks.enter_context(ForgeLock(source_root / ".code-forge" / "code-forge.lock"))
        recovery_parents = _recovery_parents(source_roots)
        # -- Step 2: acquire diffs (fail-closed on bad ref) --
        repo_entries = []
        primary_diff = get_sibling_diff(primary_path, primary_ref)
        repo_entries.append(
            {
                "label": primary_label,
                "repo_path": primary_path,
                "ref": primary_ref,
                "diff": primary_diff,
            }
        )
        for sib in siblings:
            sib_path = Path(sib["repo"]).resolve()
            sib_ref = sib["ref"]
            sib_label = sib.get("label") or os.path.basename(sib["repo"].rstrip("/"))
            sib_diff = get_sibling_diff(sib_path, sib_ref)
            repo_entries.append(
                {
                    "label": sib_label,
                    "repo_path": sib_path,
                    "ref": sib_ref,
                    "diff": sib_diff,
                }
            )

        # -- Step 3: assemble joint context --
        from .receipt_scope import repository_scope

        labels = [e["label"] for e in repo_entries]
        paths = [e["repo_path"].resolve() for e in repo_entries]
        if len(set(labels)) != len(labels) or len(set(paths)) != len(paths):
            raise ValueError("INFRA: ambiguous reviewed repository identity")
        reviewed_repositories = {e["label"]: e["diff"] for e in repo_entries}
        _, repository_manifest = repository_scope(reviewed_repositories)
        joint_diff = build_cross_repo_context(
            [
                {
                    "label": e["label"],
                    "ref": e["ref"],
                    "diff": repository_scope({e["label"]: e["diff"]})[0],
                }
                for e in repo_entries
            ]
        ) + (
            "Cross-repo evidence: use exact qualified file paths in the diff "
            "in BOTH findings and code_excerpts. Each path pins repository and "
            "reviewed source version. Never strip the label@hash/ prefix.\n"
        )

        # -- Step 3b: load contract spec for primary repo --
        _contract_spec = ""
        _contracts_yaml = primary_path / ".code-forge" / "contracts.yaml"
        if _contracts_yaml.is_file():
            from .contract_loader import load_contract_digest

            _contract_spec = load_contract_digest(
                _contracts_yaml,
                primary_path,
                backend=backend,
            )

        # -- Step 4: build per-repo cwds (cleanup via ExitStack) --
        # -- Step 5: launch threads --
        # -- Step 6-9: collect, merge, return --
        results: dict[str, Verdict] = {}
        errors: dict[str, BaseException] = {}
        per_repo_findings: dict[str, list[dict]] = {}

        # Reuse one falsifier per repository across the joint and local paths.
        repo_falsifiers = {
            e["label"]: build_falsifier(
                engine_choice,
                diff_text=e["diff"],
                backend=backend,
                falsify_timeout_s=falsify_timeout_s,
                falsify_idle_timeout_s=falsify_idle_timeout_s,
            )
            for e in repo_entries
        }
        with _PerRepoCwdCleanup() as stack:
            thread_args = []
            for entry in repo_entries:
                label = entry["label"]
                is_primary = label == primary_label
                cwd = make_per_repo_cwd(
                    label,
                    gate_config=gate_config if is_primary else None,
                )
                stack.callback(shutil.rmtree, cwd, True)
                thread_args.append(
                    (
                        label,
                        entry["repo_path"],
                        entry["diff"],
                        cwd,
                        is_primary,
                    )
                )

            completed = {entry["label"]: threading.Event() for entry in repo_entries}

            def _thread_fn(label, repo_path, diff_text, per_cwd, is_primary):
                diagnostic_capture = None

                def diagnostic_output(message):
                    output_fn("[cross-repo] %s: ADVISORY: %s" % (label, message))

                def diagnostic_notice(message):
                    try:
                        diagnostic_output(message)
                    except Exception:  # noqa: BLE001, S110 -- Diagnostic setup/host notices are non-gating.
                        pass

                try:
                    source_files = derive_source_files(repo_path, diff_text)

                    # StateMachine gets per-repo raw diff (not joint context)
                    resolved_for_sm = ResolvedReview(
                        source_files=source_files,
                        baseline_content=None,
                        git_diff=diff_text,
                        mode_hint="git",
                    )
                    source_hash = compute_source_hash(git_diff=diff_text)

                    if is_primary:
                        # L1 sees the joint cross-repo context
                        resolved_for_l1 = ResolvedReview(
                            source_files=source_files,
                            baseline_content=None,
                            git_diff=joint_diff,
                            mode_hint="git",
                        )
                        from .machine import TimeoutCircuitBreaker

                        breaker = TimeoutCircuitBreaker(threshold=5)

                        l1_provider = build_l1_provider(
                            engine_choice,
                            resolved_for_l1,
                            backend=backend,
                            breaker=breaker,
                            contract_spec=_contract_spec,
                            reviewed_repositories=reviewed_repositories,
                            focus_spec=focus_spec,
                        )
                        from .cross_repo_impact import CrossRepoImpactRunner
                        from ._cross_repo_diagnostics import DiagnosticCapture, PERSISTENCE_WARNING
                        from .daemon_state import DaemonStateRunner
                        from .graph_triage import GraphTriageRunner
                        from .legacy import LegacyRunner
                        from .runtime import RuntimeRunner
                        from .rulepack import RulepackRunner
                        from .taint import TaintRunner

                        try:
                            diagnostic_capture = DiagnosticCapture(
                                execution_id=execution_id,
                                source_hash=source_hash,
                                diff_text=diff_text,
                                repo_root=repo_path,
                                excluded_roots=(args[3] for args in thread_args),
                                **(
                                    {"ticket_directory": scope_ticket_directory}
                                    if scope_ticket_directory is not None
                                    else {}
                                ),
                                **(
                                    {"diagnostic_ticket_directory": diagnostic_ticket_directory}
                                    if diagnostic_ticket_directory is not None
                                    else {}
                                ),
                            )
                        except Exception:  # noqa: BLE001 -- Keep native review/output if diagnostic setup is unavailable.
                            diagnostic_notice(PERSISTENCE_WARNING)

                        advisory_runners = [
                            TaintRunner(),
                            RuntimeRunner(backend=backend),
                            GraphTriageRunner(),
                            DaemonStateRunner(backend=backend),
                            LegacyRunner(),
                            RulepackRunner(),
                            CrossRepoImpactRunner(
                                output_fn=diagnostic_output,
                                _diagnostics=diagnostic_capture,
                            ),
                        ]
                    else:
                        # Siblings: no L1 cost, no advisory runners
                        l1_provider = lambda: ([], [], Usage(), 0.0)  # noqa: E731
                        advisory_runners = []

                    # Only the primary runs L1; siblings have no coverage obligation.
                    coverage_l1_active = bool(
                        is_primary and any(e["diff"] for e in repo_entries) and engine_choice != "stub"
                    )

                    # Each falsifier judges its own repository, not the joint L1 diff.
                    falsifier = repo_falsifiers[label]

                    if is_primary:
                        falsifier = RepositoryFalsifier(
                            falsifier,
                            {
                                "%s@%s" % (e["label"], repository_manifest[e["label"]]): repo_falsifiers[
                                    e["label"]
                                ]
                                for e in repo_entries
                            },
                            {
                                "%s@%s" % (e["label"], repository_manifest[e["label"]]): e["diff"]
                                for e in repo_entries
                            },
                            {
                                "%s@%s" % (e["label"], repository_manifest[e["label"]]): Path(
                                    e["repo_path"]
                                )
                                for e in repo_entries
                            },
                        )

                    from .machine import StateMachine

                    sm = StateMachine(
                        mode=mode,
                        falsifier=falsifier,
                        autofixer=NoChangeAutoFixer(),
                        revert_fn=lambda f: None,
                        resolved_review=resolved_for_sm,
                        source_hash=source_hash,
                        baseline_spec_repr=label,
                        cwd=per_cwd,
                        source_root=repo_path,
                        recovery_parent=recovery_parents[repo_path],
                        registry={},
                        l1_provider=l1_provider,
                        advisory_runners=advisory_runners,
                        max_total_rounds=max_rounds,
                        max_fix_attempts=max_fix_attempts,
                        clean_round_threshold=clean_round_threshold,
                        coverage_l1_active=coverage_l1_active,
                        reviewed_repositories=(reviewed_repositories if is_primary else None),
                    )
                    verdict = sm.run()
                    if diagnostic_capture is not None:
                        try:
                            not_run = diagnostic_capture.complete_not_run()
                            if not_run is not None:
                                for message in diagnostic_capture.present(not_run):
                                    diagnostic_notice(message)
                                if diagnostic_capture.delivery_status == "read":
                                    diagnostic_capture.delivery_status = "delivered"
                        except Exception:  # noqa: BLE001 -- No new diagnostic failure may become a worker/gate failure.
                            for message in diagnostic_capture.warning():
                                diagnostic_notice(message)
                    if (
                        is_primary
                        and scope_ticket_directory is not None
                        and (
                            diagnostic_capture is None
                            or diagnostic_capture.scope_ticket_status == "no_receipt"
                        )
                    ):
                        diagnostic_notice("scope-ticket: no receipt was issued")
                    if (
                        is_primary
                        and diagnostic_ticket_directory is not None
                        and _diagnostic_completion is None
                    ):
                        if diagnostic_capture is None:
                            diagnostic_notice(
                                "diagnostic-ticket: unavailable; no saved-ticket guarantee"
                            )
                        elif not diagnostic_capture.diagnostic_ticket_outcomes:
                            diagnostic_notice("diagnostic-ticket: no receipt was issued")
                        else:
                            for ticket in diagnostic_capture.diagnostic_ticket_outcomes.values():
                                if ticket is None:
                                    diagnostic_notice(
                                        "diagnostic-ticket: unavailable; no saved-ticket guarantee"
                                    )
                                else:
                                    diagnostic_notice(
                                        "diagnostic-ticket: exported "
                                        + ticket.name
                                        + "; one historical observation, not complete review history"
                                    )
                    results[label] = verdict
                except (Exception, KeyboardInterrupt, SystemExit) as exc:  # noqa: BLE001 -- Transport worker failures to the joining caller, including process control.
                    errors[label] = exc
                finally:
                    capture_cleanup_failed = False
                    try:
                        if diagnostic_capture is not None:
                            diagnostic_capture.close()
                    except Exception:  # noqa: BLE001 -- Context cleanup is diagnostic-only.
                        capture_cleanup_failed = True
                    except (KeyboardInterrupt, SystemExit) as cleanup:
                        capture_cleanup_failed = True
                        errors.setdefault(label, cleanup)
                    finally:
                        if diagnostic_capture is not None:
                            diagnostic_capture._active = False
                        try:
                            if is_primary and _diagnostic_completion is not None:
                                _diagnostic_completion.seal(
                                    diagnostic_capture,
                                    worker_completed=label not in errors,
                                    cleanup_failed=capture_cleanup_failed,
                                    completion_event=completed[label],
                                )
                        except Exception:  # noqa: BLE001, S110 -- Handoff failure cannot change the gate.
                            pass
                        except (KeyboardInterrupt, SystemExit) as handoff_error:
                            errors.setdefault(label, handoff_error)
                        finally:
                            completed[label].set()

            threads = [
                threading.Thread(
                    target=_thread_fn,
                    args=args,
                    daemon=True,
                )
                for args in thread_args
            ]
            with _defer_worker_signals():
                started = []
                try:
                    for thread, args in zip(threads, thread_args, strict=True):
                        thread.start()
                        started.append((thread, completed[args[0]]))
                finally:
                    for thread, finished in started:
                        finished.wait()
                        thread.join()

            # -- Step 6: fail-closed on PRIMARY error; sibling errors are advisory --
            if primary_label in errors:
                raise errors[primary_label]
            # Process control from a sibling is not an advisory failure. All
            # workers have finished cleanup before the caller receives it.
            for entry in repo_entries:
                exc = errors.get(entry["label"])
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise exc
            for label, exc in errors.items():
                # Sibling crash -> treat as FAIL verdict with warning, not
                # a hard abort.  Sibling failures are advisory (primary
                # is authoritative for the joint verdict).
                results[label] = Verdict.FAIL
                output_fn("[cross-repo] WARNING: sibling %r crashed: %s" % (label, exc))

            # -- Step 7: verdict merge + PENDING guard --
            primary_verdict = results[primary_label]
            if primary_verdict == Verdict.PENDING:
                output_fn(
                    "[cross-repo] primary returned PENDING (HOLD); "
                    "cross-repo does not support interactive HOLD "
                    "-- treating as FAIL"
                )
                primary_verdict = Verdict.FAIL

            sibling_fails = [
                label
                for label, v in results.items()
                if label != primary_label and v in (Verdict.FAIL, Verdict.ESCALATED)
            ]
            if sibling_fails:
                output_fn(
                    "[cross-repo] WARNING: sibling(s) %s have findings "
                    "-- see per-repo receipts" % sibling_fails
                )

            # -- Step 8: collect per-repo receipts --
            primary_receipts_dest = primary_path / ".code-forge"
            primary_receipts_dest.mkdir(parents=True, exist_ok=True)
            for label, _repo_path, _diff, per_cwd, _is_primary in thread_args:
                receipts_dir = per_cwd / ".code-forge" / "receipts"
                if not receipts_dir.is_dir():
                    per_repo_findings[label] = []
                    continue
                all_receipts = _load_receipts(receipts_dir)
                findings = []
                for r in all_receipts:
                    findings.extend(r.get("findings", []))
                per_repo_findings[label] = findings
                for r in receipts_dir.glob("receipt-*.json"):
                    dst = primary_receipts_dest / ("%s-%s" % (label, r.name))
                    shutil.copy2(r, dst)

        # -- Step 9: grouped output (after receipts are fully collected) --
        ordered_labels = [primary_label] + [
            s.get("label") or os.path.basename(s["repo"].rstrip("/")) for s in siblings
        ]
        scoped_labels = {
            "%s@%s" % (label, version): label for label, version in repository_manifest.items()
        }
        grouped_findings = {label: [] for label in ordered_labels}
        for origin, findings in per_repo_findings.items():
            for finding in findings:
                identity = finding["file"].partition("/")[0]
                label = scoped_labels.get(identity, origin)
                grouped_findings[label].append(finding)
        format_cross_repo_output(grouped_findings, ordered_labels, output_fn)

        # -- Step 10: return joint verdict --
        return primary_verdict


def format_cross_repo_output(
    per_repo_findings: dict,
    ordered_labels: list,
    output_fn=print,
) -> None:
    """Emit grouped verdict output: findings under their repo's section header.

    Each label in ordered_labels gets a === [label] === header.  Findings
    from per_repo_findings[label] appear under that header in
    [label] file:line -- description format.  A label with no findings
    still gets its header (no body lines, no exception).
    """
    for label in ordered_labels:
        output_fn("=== [%s] ===" % label)
        for finding in per_repo_findings.get(label, []):
            file_ref = finding.get("file", "?")
            line_ref = finding.get("line", 0)
            desc = finding.get("description", "")
            output_fn("[%s] %s:%s -- %s" % (label, file_ref, line_ref, desc))
