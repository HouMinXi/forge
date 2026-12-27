# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""State machine core: loop-until-fixpoint orchestration.

Owned by 02-02. Mode-agnostic core; mode (LOCAL / CI) is a constructor
parameter (D3). Mode resolution (TTY / env / flag) is 02-04 + 02-05.

Per-round flow (STATE-08 ordering):
  1. _run_l0_phase: L0 detect -> auto-CONFIRMED StateFindings (GATE-04a)
  2. LOCAL only: _apply_autofix_loop_to(l0_findings) (STATE-03)
  3. _run_l1_phase: L1 candidates -> falsify -> Disposition
  4. Merge by fingerprint (FP-04: L0 wins; DISPO-05 UNCERTAIN sticks)
  5. Update state.round_history; save_state
  6. Convergence check / HOLD check
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import NamedTuple, TYPE_CHECKING

if TYPE_CHECKING:
    from .advisory import AdvisoryFinding, AxisRunner

import logging
from datetime import UTC

from . import _env_flags, mutation_config, progress
from .autofix import AutoFixer, FixOutcome
from .baseline import ResolvedReview
from .claim import derive_claim_type
from .diagnose import diagnose_non_convergence, preserved_credit_note
from .disposition import (
    MAX_FIX_ATTEMPTS_PER_FINGERPRINT,
    Disposition,
)
from .errors import CorruptedStateError
from .falsify import Falsifier
from .flow_contract import DEFAULT_CLEAN_ROUND_THRESHOLD
from .git import INDEX, WORKING
from .hold import check_escalated_frozen
from .ledger import (
    LedgerRow,
    TerminalState,
    finding_suppression_key,
    resolve_ledger_root,
)
from .ledger import (
    append_row as ledger_append,
)
from .lenses import strip_lens_tag
from .llm_invoke import Usage
from .mutation import OTHER_ADAPTER_INFRA as _OTHER_ADAPTER_INFRA
from .mutation import (
    launch_detached_mutation,
    capture_mutation_source_guard,
    mutation_source_guard_matches,
    executable_review_sources,
    is_native_mutation_runner,
    mutation_review_admission_error,
)
from .mutation_findings import (
    apply_mutation_ledger_dispositions,
    decode_mutation_survivor_details,
    is_mutation_survivor,
    mutation_review_context,
)
from .parsers.base import Finding, ToolError
from .state import (
    Mode,
    L1EvidenceGap,
    validate_l1_evidence_gaps,
    ROUND_PHASES,
    State,
    StateFinding,
    Verdict,
    derive_pass_outcomes,
    is_host_round,
    is_receipt_audit,
    FindingDiagnosticKind,
    PassOutcome,
    is_provider_capacity,
    is_mutation_infra_diagnostic,
    is_provider_diagnostic,
    reporting_product_findings,
    load_state,
    product_round_history,
    save_state,
    validate_round_history,
)


# L1 candidate provider type alias.
# Legacy providers return a 4-tuple; explicit host gaps opt into the typed batch.
@dataclass(frozen=True, slots=True)
class ContextBlockedFinding:
    """Host-declared inability to safely submit an already identified finding."""

    finding_id: str
    gap: L1EvidenceGap


class L1EvidenceBatch(NamedTuple):
    """Explicit host evidence gaps travel with the original provider result.

    Top-level ``l1_provider`` contract only. Grouped sub-providers still
    return the legacy 4-tuple in factories, so a nested batch is rejected
    rather than silently unpacked as four fields.
    """

    candidates: list[StateFinding]
    excerpts: list[dict]
    usage: Usage
    duration: float
    gaps: tuple[L1EvidenceGap, ...]
    context_blocked: tuple[ContextBlockedFinding, ...] = ()


L1Provider = Callable[[], tuple[list[StateFinding], list[dict], Usage, float] | L1EvidenceBatch]


@dataclass(frozen=True)
class _AcquisitionFact:
    original: StateFinding
    number: int
    outcome: PassOutcome
    capacity: bool
    emitted: bool


@dataclass(frozen=True)
class _AcquisitionSnapshot:
    producer: object
    cycle: int
    source_hash: str
    facts: tuple[_AcquisitionFact, ...]
    outcomes: tuple[PassOutcome, ...]
    markers: tuple[StateFinding, ...]


@dataclass(frozen=True)
class _RejectionSnapshot:
    producer: object
    token: object
    cycle: int
    source_hash: str
    observations: tuple
    attempts: list


class TimeoutBreaker(Exception):
    """Raised when a run provably cannot converge and should stop early.

    Two triggers, both meaning "more rounds cannot help": the consecutive
    timeout threshold in TimeoutCircuitBreaker, and consecutive rounds where
    an L1 pass did not complete (_check_l1_can_still_converge). The name
    predates the second one; cli.py prints the message verbatim, so what the
    operator reads is the specific reason, not the class name.
    """


class TimeoutCircuitBreaker:
    """Tracks consecutive timeout errors. Trips when threshold is reached."""

    def __init__(self, threshold: int = 5):
        self.threshold = threshold
        self._consecutive = 0

    def record_timeout(self) -> None:
        self._consecutive += 1
        if self._consecutive >= self.threshold:
            raise TimeoutBreaker(
                "backend produced %d consecutive timeouts (>=%d); "
                "review cannot converge. Raise "
                "FORGE_LLM_TIMEOUT_S or switch to a faster backend."
                % (self._consecutive, self.threshold)
            )

    def record_success(self) -> None:
        self._consecutive = 0

    def record_other_error(self) -> None:
        pass

    @property
    def count(self) -> int:
        return self._consecutive


def _default_l0_runner(
    registry: dict,
    files: list[Path],
    *,
    cwd: Path | None = None,
    execution_errors: list[str] | None = None,
) -> tuple[list[StateFinding], list[str]]:
    """Phase 1 Finding -> 02-01 StateFinding adapter.

    R2-1 fix: returns tuple (state_findings, infra_errors).
    R1 B4 fix: interim fingerprint = sha256(tool:file:line:rule_id)[:16].
    R1 H2 fix: ToolError -> infra_errors, NOT promoted to StateFinding.
    R3 LOW1+LOW2+LOW6 fixes: StateFinding.line_range is list[int].

    execution_errors optionally collects fatal execution/parser failures.
    Returned infra_errors also retains nonfatal optional-tool diagnostics.
    """
    from .parsers import parse_output
    from .runner import run_tools, sarif_producer_profile

    file_strs = [str(f) for f in files]
    if execution_errors is None:
        tool_results, _versions, _skipped, l0_infra = run_tools(registry, file_strs, cwd=cwd)
    else:
        tool_results, _versions, _skipped, l0_infra = run_tools(
            registry, file_strs, cwd=cwd, execution_errors=execution_errors
        )
    state_findings: list[StateFinding] = []
    infra_errors: list[str] = list(l0_infra)

    for tool, (stdout, returncode, stderr) in tool_results.items():
        tc = registry[tool]
        items = parse_output(
            stdout,
            tc.output_format,
            tool,
            returncode,
            producer_profile=sarif_producer_profile(tc.command, tc.args, cwd=cwd),
        )
        # Nonzero exit with empty stdout is a tool crash, not a clean
        # run. Every real tool that exits nonzero WITH findings produces
        # non-empty stdout, so this guard cannot eat real findings.
        if not items and returncode != 0 and not stdout.strip():
            items = [
                ToolError(
                    tool_name=tool,
                    exit_code=returncode,
                    stderr=stderr or "",
                    message=(
                        "Tool exited %d with no output -- "
                        "likely a crash or configuration error" % returncode
                    ),
                )
            ]
        for item in items:
            if isinstance(item, ToolError):
                err_msg = f"L0 ToolError tool={tool} msg={item.message}"
                # Attach tool stderr when parser did not capture it
                tool_stderr = item.stderr or stderr
                if tool_stderr:
                    err_msg += f" stderr={tool_stderr.strip()}"
                infra_errors.append(err_msg)
                if execution_errors is not None:
                    execution_errors.append(err_msg)
                continue
            f: Finding = item
            fp_raw = f"{tool}:{f.file}:{f.line}:{f.rule_id}"
            fp = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:16]
            state_findings.append(
                StateFinding(
                    id=fp,
                    fingerprint=fp,
                    source="L0",
                    disposition=Disposition.CONFIRMED,
                    file=f.file,
                    line_range=[f.line, f.end_line],
                    description=f.message,
                    error=None,
                    anchor=None,
                    evidence_files=[],
                )
            )
    return state_findings, infra_errors


def _falsify_worker_limit(falsifier=None) -> int:
    """Configured falsify worker ceiling, without a candidate-count cap.

    Serial (1) when the falsifier's backend is a CLI subprocess:
    llm_invoke keeps the running child in a module-global _active_proc
    for signal cleanup, and two in flight would clobber each other
    (the same reason build_l1_provider runs CLI passes one at a time,
    factories.py:329). API backends carry no such state.

    Otherwise FORGE_FALSIFY_WORKERS, default 4, capped at the speculative
    pipeline's explicit worker ceiling. Non-numeric or <1 values fall back
    to 1 so a typo degrades to the old serial behaviour rather than crashing.
    """
    import os

    from .review_pipeline import MAX_SPECULATIVE_WORKERS

    backend = getattr(falsifier, "_backend", None)
    if backend is None or getattr(backend, "type", "cli") == "cli":
        return 1
    raw = os.environ.get("FORGE_FALSIFY_WORKERS", "")
    try:
        n = int(raw) if raw else 4
    except ValueError:
        n = 1
    return min(MAX_SPECULATIVE_WORKERS, max(1, n))


def _falsify_workers(total: int, falsifier=None) -> int:
    """Pool size for the ordinary falsify loop, capped by candidate count.

    The speculative pipeline has no candidate list yet when it is created,
    so it uses ``_falsify_worker_limit`` directly instead of a sentinel total.
    """
    return max(1, min(_falsify_worker_limit(falsifier), max(total, 1)))


class _FixpointResult(str, Enum):
    """Return type of _fixpoint_reached for LOCAL clean-credit transitions."""

    CLEAN = "CLEAN"
    INCOMPLETE = "INCOMPLETE"
    RESET = "RESET"
    CYCLE_RESTART = "CYCLE_RESTART"


_VALID_TIERS = ("P0", "P1", "P2", "P3")


def _severity_tier(finding: StateFinding) -> str:
    """Return severity tier "P0"/"P1"/"P2"/"P3" for a CONFIRMED StateFinding.

    The reviewer's own severity wins when it is present. That is the
    whole point of asking for it: a P0 remote-execution finding and a P3
    naming nit should not reach the convergence gate as the same thing.

    Falls back to the description prefix, then to a source-based default,
    for findings forge raises itself (L0, MUTANT, INFRA) which carry no
    reviewer opinion.

    History worth keeping: this function used to consult ONLY the
    description prefix. L1 descriptions are formatted "[qodo] <text>", so
    the prefix never matched and every L1 finding silently became P1 --
    which made the P3-only density path below unreachable and turned
    every nit into a RESET.
    """
    sev = finding.severity
    if sev is not None and sev in _VALID_TIERS:
        return sev
    desc = finding.description or ""
    for prefix in ("P0:", "P1:", "P2:", "P3:"):
        if desc.startswith(prefix):
            return prefix[:-1]
    if finding.source in ("L0", "L1"):
        return "P1"
    return "P2"


def mutation_result_verdict(result_data: dict) -> "Verdict | None":
    """What a finished mutation result means.

    A done run with survivors fails. A done run that never proved its
    baseline holds. Anything else is left to the caller.
    """
    if result_data.get("status") != "done":
        return None
    if result_data.get("survivors"):
        return Verdict.FAIL
    if not result_data.get("baseline_passed"):
        return Verdict.UNRELIABLE
    return None


class _ReceiptDiagnosticError(str):
    """Display subtype attached where a round-level receipt error is produced."""

    def __new__(cls, message: str, subtype: str):
        value = super().__new__(cls, message)
        value.receipt_subtype = subtype
        return value


class _ReceiptGateFailure(str):
    """The terminal gate's fresh verification result, with compatible text."""

    def __new__(cls, message: str, verification):
        value = super().__new__(cls, message)
        value.verification = verification
        return value


_FAILURE_EVIDENCE_KEYS = ("publication_error", "cancellation_type", "cleanup_error", "process_failure")
# Present only once mutants were generated or run; a baseline-stage skip has
# none (run_mutation pre-seeds "inventory" as empty, so that one must be empty).
_MUTANT_PHASE_KEYS = ("results_sha256", "metadata_sha256")
_ATTEMPTED_EVIDENCE_GATE_ERROR = "review evidence rejected in current round; see receipts/attempted"
_AUDIT_UNAVAILABLE_GATE_ERROR = "review evidence rejected in current round; audit payload unavailable"
# L-B: the CYCLE_RESTART log line, one per action (fix7 also rewrites it on demotion).
_CYCLE_RESTART_LOG = "tiered-reset: P2/P3-density -- restarting cycle %d"
_CYCLE_PRESERVED_LOG = (
    "tiered-reset: P2/P3-density observed at cycle %d -- schema/coverage only, clean credit preserved"
)


def _guardless_tests_only(diff_paths) -> bool:
    """True only if the captured diff itself is a tests-only change.

    Used when a review cannot carry the source guard: the exemption then has to
    come from the frozen diff, not from a submitted path list, so rename
    sources, deleted product files and Git pathspec expansions are all included.
    A backslash in a POSIX path is a literal filename, not a directory
    separator, and is refused rather than normalized into ``tests/``.
    """
    raw_paths = [str(raw) for raw in (diff_paths or ())]
    if any("\\" in text for text in raw_paths):
        return False
    return _default_tests_only(raw_paths)


def _guardless_docs_scope(diff_paths) -> bool:
    """Lexical half of the document exemption: every diff path is allowlisted."""
    paths = [str(raw) for raw in (diff_paths or ())]
    if not paths:
        return False
    if any("\\" in text for text in paths):
        return False
    for text in paths:
        rel = _normalized_rel(text)
        if rel is None or not _docs_path_allowed(rel):
            return False
    return True


def _clean_mutation_skip_kind(
    findings: list,
    infra: list[str],
    evidence: dict,
    *,
    source_unchanged: bool | None,
    diff_paths=None,
    has_subject_tree: bool = False,
) -> str | None:
    """Classify a native carrier that measured nothing, or return None.

    No mutant ran, so there is no bound measurement to decode; such a carrier
    is a DISMISSED skip, not an invalid measurement. Kinds:

    - ``"baseline-timeout"`` (#120): ``mutation-baseline-timeout`` skips, infra
      lines equal to their descriptions.
    - ``"baseline-failed"`` (#127): ``mutation-flaky`` skips (the baseline ran
      and failed, or its runner could not start), same infra rule.
    - ``"host-busy"`` (#282): ``mutation-host-busy`` skips (the host never
      went idle, so no baseline ran), same infra rule.
    - ``"not-applicable"`` (#127): only ``mutation-no-adapter`` /
      ``mutation-tests-only`` skips and no infra lines at all. These skip
      because the diff has nothing to mutate, not because a measurement was
      taken. ``source_unchanged`` is tri-state here: ``None`` means an
      explicit INDEX or COMMIT baseline, the only reviews that cannot carry
      the WORKING-only source guard, so for this pair the guard cannot
      invalidate the skip. That exemption is limited to a captured diff that
      proves its scope and a frozen subject tree: "no adapter covers this" is
      a claim about product code and still needs a captured guard, because a
      guardless review cannot prove what the reviewed subject contains. A WORKING review supplies ``True`` or
      ``False``, and every other subject -- including an empty or snapshot
      baseline with no git target -- stays ``False`` and fails closed.
      Measured kinds below require a captured guard in every case.

    - ``"other-adapter-only"`` (#133): only a ``mutation-other-adapter`` note
      with exactly its own infra line. Ambiguous (real code in another
      language), so CI still FAILs, with an accurate reason.
    - ``"unavailable"`` / ``"probe-timeout"`` / ``"no-mutants"`` /
      ``"results-timeout"`` (#133): one skip kind, no infra lines; only
      no-mutants may carry results evidence (with an empty inventory) and only
      results-timeout may carry generated-mutant evidence.

    The mixed-language ``mutation-other-adapter`` note (no infra line of its
    own) may accompany any single skip kind that has its own entry below; it
    does not extend the applicability pair. Anything else -- a changed source
    on a measured kind, a measurement that claims completion, mutant-phase
    evidence, survivors, mixed kinds, extra or reordered infra errors, or any
    cleanup / cancellation / process-failure marker -- returns None and still
    fails closed.
    """
    if evidence.get("completed_measurement") is True or not findings:
        return None
    if any(f.id != "MUTATION_SKIPPED" or f.disposition is not Disposition.DISMISSED for f in findings):
        return None
    if any(key in evidence for key in _FAILURE_EVIDENCE_KEYS):
        return None
    # Same default as decode_mutation_survivor_details: run_mutation records
    # cleanup_complete only on a failed teardown, so absent means complete.
    # Requiring an explicit True would make these exemptions unreachable.
    if (
        evidence.get("cancelled", False) is not False
        or evidence.get("cleanup_complete", True) is not True
    ):
        return None
    kinds = {f.fingerprint for f in findings}
    mutant_phase = any(key in evidence for key in _MUTANT_PHASE_KEYS)
    inventory = evidence.get("inventory", {})
    if kinds <= {"mutation-no-adapter", "mutation-tests-only"}:
        if source_unchanged is False:
            # Guard unavailable, invalid, or changed: the skip claims no
            # measurement, but nothing proves it stayed that way.
            return None
        if source_unchanged is None and not (
            has_subject_tree and (_guardless_tests_only(diff_paths) or _guardless_docs_scope(diff_paths))
        ):
            # A review that cannot carry the guard may only excuse a captured
            # diff that proves it holds no product code, or a document-scoped
            # diff whose frozen subject the policy will verify.
            return None
        ok = list(infra) == [] and not mutant_phase and inventory == {}
        return "not-applicable" if ok else None
    if not source_unchanged:
        return None
    if kinds == {"mutation-other-adapter"}:
        # #133: other-language code with a registered but uninvoked adapter.
        ok = list(infra) == [_OTHER_ADAPTER_INFRA] and not mutant_phase and inventory == {}
        return "other-adapter-only" if ok else None
    for fingerprint, (kind, infra_rule, phase) in _SKIP_KINDS.items():
        primary = [f for f in findings if f.fingerprint == fingerprint]
        if not primary or not kinds <= {fingerprint, "mutation-other-adapter"}:
            continue
        expected = [f.description for f in primary] if infra_rule == "descriptions" else []
        if list(infra) != expected:
            return None
        if phase == "none" and (mutant_phase or inventory != {}):
            return None
        if phase == "results" and ("results_sha256" not in evidence or inventory != {}):
            return None
        # "generated": results never arrived. The inventory holds only final
        # statuses (survived/killed/caught by type check/timeout), so any
        # entry is a measurement that must take the strict path (#137 P2).
        if phase == "generated" and ("results_sha256" in evidence or inventory != {}):
            return None
        return kind
    return None


# fingerprint -> (kind, infra rule, allowed mutant-phase evidence). #120/#127/#133.
_SKIP_KINDS = {
    "mutation-baseline-timeout": ("baseline-timeout", "descriptions", "none"),
    "mutation-flaky": ("baseline-failed", "descriptions", "none"),
    "mutation-host-busy": ("host-busy", "descriptions", "none"),
    "mutation-unavailable": ("unavailable", "empty", "none"),
    "mutation-probe-timeout": ("probe-timeout", "empty", "none"),
    "mutation-no-mutants": ("no-mutants", "empty", "results"),
    "mutation-results-timeout": ("results-timeout", "empty", "generated"),
}
_SKIP_KIND_FINGERPRINT = {kind: fp for fp, (kind, _r, _p) in _SKIP_KINDS.items()}
_SKIP_KIND_FINGERPRINT["other-adapter-only"] = "mutation-other-adapter"


# Single switch for the owner's pending docs-only policy (#127/#132): when
# True, a CI diff made only of allowlisted non-executable files is a clean
# (noted) mutation skip; when False it FAILs like any other unmeasured diff.
CI_DOCS_ONLY_MUTATION_SKIP_PASSES = True

# Path-based allowlist (#132 re-review). This layer only decides WHERE a
# docs file may live; WHAT counts as a doc (suffix, exec bit, script
# signature) is delegated to the specified classifier
# mutation_engines/classify.py:classify_path, so there is one definition:
#   * docs/** and evidence/**: anything classify_path exempts (Markdown,
#     plain text, raster images);
#   * top-level README*/LICENSE*/CHANGELOG*/COPYING*/NOTICE*/AUTHORS*:
#     Markdown or plain text per classify_path (no images), or extensionless.
# Always excluded: package source/data (src/**, any dir with __init__.py),
# build/dependency files, agent-instruction and other review-input files,
# symlinked, non-regular or unreadable files.
_DOC_DIRS = frozenset({"docs", "evidence"})
_TOP_LEVEL_DOC_STEMS = ("README", "LICENSE", "LICENCE", "CHANGELOG", "COPYING", "NOTICE", "AUTHORS")
_NEVER_DOC_DIRS = frozenset({"src", ".github", ".cursor", ".code-forge"})
# Lower-cased names read by forge as review input (conventions_resolver) or
# as build/dependency inputs (detect.py, manifest.py).
_NEVER_DOC_NAMES = frozenset(
    {
        "agents.md",
        "claude.md",
        "gemini.md",
        "copilot-instructions.md",
        ".cursorrules",
        ".windsurfrules",
        "cmakelists.txt",
        "pyproject.toml",
        "manifest.in",
        "pipfile",
        "makefile",
        "dockerfile",
        "package.json",
    }
)
_NEVER_DOC_PREFIXES = ("requirements", "constraints", "setup.")


def _normalized_rel(raw: str) -> str | None:
    from pathlib import PurePosixPath

    text = raw.replace("\\", "/")
    while text.startswith("./"):
        text = text.removeprefix("./")
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return None
    return path.as_posix()


def _classified_doc_rule(rel: str, mode: int, content: bytes) -> str | None:
    """classify_path's exempt rule for *rel*, or None if it is uncovered.

    classify_path rejects any name without an extension, but extensionless
    LICENSE/NOTICE/AUTHORS-style top-level files are plain text by
    convention. Only for those (already admitted by the path layer) is the
    name classified as if it were ``<name>.txt``; the exec-bit and script
    signature checks still come from classify_path. classify.py itself is
    not widened.
    """
    from pathlib import PurePosixPath

    from .mutation_engines.classify import CATEGORY_EXEMPT, classify_path

    name = PurePosixPath(rel).name
    probe = rel + ".txt" if "/" not in rel and "." not in name else rel
    try:
        result = classify_path(probe, mode, content)
    except ValueError:
        return None
    return result.rule if result.category == CATEGORY_EXEMPT else None


def _docs_path_allowed(rel: str) -> bool:
    """Lexical allowlist check; no filesystem access."""
    from pathlib import PurePosixPath

    from .mutation_engines.classify import RULE_DOC_MARKDOWN, RULE_DOC_TEXT

    path = PurePosixPath(rel)
    parts = path.parts
    lower = path.name.lower()
    if any(part in _NEVER_DOC_DIRS for part in parts[:-1]) or lower in _NEVER_DOC_NAMES:
        return False
    if lower.startswith(_NEVER_DOC_PREFIXES):
        return False
    rule = _classified_doc_rule(rel, 0o644, b"")
    if len(parts) > 1:
        return parts[0] in _DOC_DIRS and rule is not None
    upper = path.name.upper()
    for stem in _TOP_LEVEL_DOC_STEMS:
        if upper == stem or (upper.startswith(stem) and upper[len(stem)] in ".-_"):
            return rule in (RULE_DOC_MARKDOWN, RULE_DOC_TEXT)
    return False


def _diff_paths(git_diff: str) -> set[str]:
    """Both sides of every file in a unified git diff (catches renames and
    deletions: tool.py -> tool.md is not a docs-only change)."""
    paths: set[str] = set()
    for line in (git_diff or "").splitlines():
        if line.startswith(("rename from ", "rename to ")):
            paths.add(line.split(" ", 2)[2].strip())
        elif line.startswith("diff --git "):
            match = re.match(r"^diff --git a/(\S+) b/(\S+)$", line)
            # Quoted or space-containing headers fail closed.
            paths.update(match.groups() if match else ("<unparsed diff header>",))
    return paths


def _tree_entry(root, tree: str, rel: str) -> tuple[int, bytes] | None:
    """Mode and bytes of ``rel`` in a frozen tree, or None unless exactly one
    blob matches that literal path."""
    import subprocess
    from pathlib import Path

    from .git import _git_subprocess_env

    root_path = Path(root)
    try:
        out = subprocess.run(
            ["git", "ls-tree", "-z", tree, "--", f":(literal){rel}"],
            cwd=str(root_path),
            capture_output=True,
            timeout=10,
            check=False,
            env=_git_subprocess_env(),
        )
        rows = [row for row in out.stdout.split(b"\0") if row.strip()]
        if out.returncode != 0 or len(rows) != 1:
            return None
        fields, _, path = rows[0].partition(b"\t")
        parts = fields.split()
        if len(parts) != 3 or parts[1] != b"blob" or path.decode("utf-8", "replace") != rel:
            return None
        mode = int(parts[0], 8)
        blob = subprocess.run(
            ["git", "cat-file", "blob", parts[2].decode("ascii")],
            cwd=str(root_path),
            capture_output=True,
            timeout=10,
            check=False,
            env=_git_subprocess_env(),
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if blob.returncode != 0:
        return None
    return mode, blob.stdout


def _tree_has_path(root, tree: str, rel: str) -> bool:
    """True when the frozen tree holds an entry at exactly ``rel``."""
    import subprocess
    from pathlib import Path

    from .git import _git_subprocess_env

    try:
        out = subprocess.run(
            ["git", "ls-tree", "-z", tree, "--", f":(literal){rel}"],
            cwd=str(Path(root)),
            capture_output=True,
            timeout=10,
            check=False,
            env=_git_subprocess_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    if out.returncode != 0:
        # An errored query proves nothing about the path. Report it as present
        # so the caller refuses the exemption instead of assuming absence.
        return True
    return bool([r for r in out.stdout.split(b"\0") if r.strip()])


def _docs_only_files(paths: list[str], root, diff_paths=(), post_image=None, has_path=None) -> bool:
    """True only if every changed path is on the docs allowlist and every
    post-image is a regular, non-executable, readable, non-shebang file.

    ``post_image``/``has_path`` read a frozen review subject (INDEX or COMMIT
    tree). Without them the working tree is the subject, which is only correct
    for a WORKING review.
    """
    if post_image is not None:
        return _frozen_docs_only(diff_paths, post_image, has_path)
    import os
    import stat
    from pathlib import Path

    if not paths:
        return False
    for raw in sorted(diff_paths):
        rel = _normalized_rel(raw)
        if rel is None or not _docs_path_allowed(rel):
            return False
    root_path = Path(root)
    for raw in paths:
        rel = _normalized_rel(raw) if not Path(raw).is_absolute() else None
        if rel is None:
            try:
                rel = _normalized_rel(Path(raw).relative_to(root_path).as_posix())
            except ValueError:
                return False
        if rel is None or not _docs_path_allowed(rel):
            return False
        # Anything importable is package source/data, whatever its suffix.
        parent = root_path / rel
        for ancestor in list(parent.parents)[:-1]:
            if ancestor == root_path or root_path not in ancestor.parents:
                break
            if (ancestor / "__init__.py").exists():
                return False
        full = root_path / rel
        try:
            info = os.lstat(full)
            if not stat.S_ISREG(info.st_mode):
                return False
            with open(full, "rb") as handle:
                content = handle.read()
        except OSError:
            return False
        if _classified_doc_rule(rel, info.st_mode, content) is None:
            return False
    return True


def _frozen_docs_only(diff_paths, post_image, has_path) -> bool:
    """Document applicability read from a frozen tree, never the working copy."""
    import stat
    from pathlib import PurePosixPath

    concretes: list[str] = []
    for raw in sorted(diff_paths or ()):
        rel = _normalized_rel(str(raw))
        if rel is None or not _docs_path_allowed(rel):
            return False
        concretes.append(rel)
    if not concretes:
        return False
    for rel in concretes:
        image = post_image(rel)
        if image is None:
            return False
        mode, content = image
        if not stat.S_ISREG(mode):
            return False
        if _classified_doc_rule(rel, mode, content) is None:
            return False
        parts = PurePosixPath(rel).parts
        for depth in range(1, len(parts)):
            marker = "/".join(parts[:depth]) + "/__init__.py"
            if has_path is not None and has_path(marker):
                return False
    return True


def _symlinked_files(paths: list[str], root) -> list[str]:
    from pathlib import Path

    out = []
    for raw in paths:
        try:
            if (Path(root) / raw).is_symlink():
                out.append(raw)
        except OSError:
            out.append(raw)
    return sorted(out)


def _default_tests_only(paths: list[str]) -> bool:
    """Tests-only by the built-in globs, ignoring any configured skip globs
    (the reviewed tree's gate.yaml is untrusted) and never counting
    conftest.py, whose fixtures change every test (#132 review)."""
    from pathlib import PurePosixPath

    from .mutation import _DEFAULT_MUTATION_SKIP_GLOBS, _glob_to_regex

    patterns = [_glob_to_regex(g) for g in _DEFAULT_MUTATION_SKIP_GLOBS if not g.endswith("conftest.py")]
    if not paths:
        return False
    for raw in paths:
        posix = _normalized_rel(raw)
        if posix is None:
            return False
        if PurePosixPath(posix).name == "conftest.py" or not posix.endswith(".py"):
            return False
        if not any(p.fullmatch(posix) or p.match(posix) for p in patterns):
            return False
    return True


_GUARDLESS_REVIEW_KINDS = (INDEX, "COMMIT")


def _source_guard_state(target_kind: str | None, source_before: bool, source_after: bool) -> bool | None:
    """Tri-state guard verdict for ``_clean_mutation_skip_kind``.

    ``None`` is reserved for the review kinds that cannot carry the
    WORKING-only guard: an explicit INDEX or COMMIT baseline. A WORKING review
    reports whether its guard still matches, and any other subject -- an empty
    or snapshot baseline with no git target -- stays fail-closed.
    """
    if target_kind == WORKING:
        return bool(source_before and source_after)
    if target_kind in _GUARDLESS_REVIEW_KINDS:
        return None
    return False


def _is_clean_baseline_timeout_skip(
    findings: list,
    infra: list[str],
    evidence: dict,
    *,
    source_unchanged: bool,
) -> bool:
    """#120: the runner stopped at a cleanly classified baseline timeout."""
    kind = _clean_mutation_skip_kind(findings, infra, evidence, source_unchanged=source_unchanged)
    return kind == "baseline-timeout"


def _baseline_timeout_reason(findings: list) -> str:
    """CI failure reason for a clean baseline-timeout skip (#120).

    The seconds come from the skip itself (the effective deadline the baseline
    guard used), so a null/absent ``timeout_seconds`` never prints "Nones".
    """
    for finding in findings:
        if finding.fingerprint == "mutation-baseline-timeout":
            match = re.search(r"timed out after (\d+(?:\.\d+)?)s", finding.description)
            if match:
                return "CI: mutation not measured: baseline tests timed out after %ss" % match.group(1)
    return "CI: mutation not measured: baseline tests timed out"


def _baseline_failed_reason(findings: list) -> str:
    """CI failure reason for a clean baseline-failure skip (#127)."""
    for finding in findings:
        if finding.fingerprint == "mutation-flaky":
            detail = re.sub(r"^run \d+: ", "", finding.description).split("; ")[0].strip()
            if detail:
                return "CI: mutation not measured: " + detail[:300]
    return "CI: mutation not measured: baseline failed"


def _workspace_orphan_message(evidence: dict, infra: list[str]) -> str | None:
    """#136: the orphan-container refusal, by structured marker only.

    run_mutation records ``workspace_orphan`` when it catches an
    OrphanMutationContainerError; the message must also be an exact infra
    line. Text inside other infra lines (runner or test output) never counts.
    """
    marker = evidence.get("workspace_orphan")
    if not isinstance(marker, dict):
        return None
    message = marker.get("message")
    if not isinstance(message, str) or message not in infra:
        return None
    return message


def _ci_skip_reason(kind: str, findings: list) -> str:
    if kind == "baseline-timeout":
        return _baseline_timeout_reason(findings)
    if kind == "baseline-failed":
        return _baseline_failed_reason(findings)
    fingerprint = _SKIP_KIND_FINGERPRINT[kind]
    for finding in findings:
        if finding.fingerprint == fingerprint and finding.description.strip():
            detail = finding.description.strip().split("; ")[0][:300]
            if kind == "other-adapter-only":
                detail = "other-language adapters are not invoked by this run: " + detail
            return "CI: mutation not measured: " + detail
    return "CI: mutation not measured: " + kind


def _is_static_index_review(runner) -> bool:
    """True when this review measures no mutation of its own.

    The commit hook's mutation-check owns that evidence for an INDEX
    review, so the CI dispatcher must not launch a detached producer.
    """
    from .mutation import skip_index_review_mutation

    return runner is skip_index_review_mutation


def _gate_ci_reason(exc: BaseException) -> str:
    """CI wording for a missing/untrusted test gate (#160, #178)."""
    reason = getattr(exc, "ci_reason", None)
    if isinstance(reason, str):
        return reason
    return f"mutation not measured -- {exc}"


def _swap_untracked_gate_record(gate: Path, digest: str) -> str | None:
    """#143: record ``digest`` as the last-seen content of the untracked gate
    at ``gate`` (keyed by realpath, in the user's code-forge config dir, which
    no repo can carry) and return the previously recorded digest. Best
    effort: an unreadable or unwritable store records nothing."""
    import json
    import os

    from .trust import _config_dir

    store = _config_dir() / "untracked-gates.json"
    key = os.path.realpath(gate)
    try:
        data = json.loads(store.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    previous = data.get(key) if isinstance(data.get(key), str) else None
    data[key] = digest
    try:
        store.parent.mkdir(parents=True, exist_ok=True)
        tmp = store.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, store)
    except OSError:
        pass
    return previous


# #141: review-time gate.yaml keys read from the trusted gate (baseline /
# outside config root), never from the tree under review.
_REVIEW_GATE_KEYS = (
    "ledger",
    "rulepacks",
    "rulepacks_blocking",
    "rulepack_timeout_seconds",
    "pinned_paths",
    "style_downgrade",
    "graph_triage",
    "knowledge",  # #150: advisory/context switches
)


@dataclass
class StateMachine:
    """Forge state machine. Constructor wires dependencies; .run() executes.

    Parameters:
      mode: Mode.LOCAL or Mode.CI
      falsifier: Falsifier impl (StubFalsifier for tests)
      autofixer: AutoFixer impl (StubAutoFixer for tests)
      revert_fn: Callable[[StateFinding], None] -- invoked on PARSE_FAIL
      resolved_review: from 02-03 resolve_baseline
      source_hash: from 02-03 compute_source_hash
      baseline_spec_repr: from 02-03 serialize_baseline_spec
      cwd: working directory (state.json at cwd/.code-forge/state.json)
      registry: dict[str, ToolConfig] passed to l0_runner
      l0_runner: callable (registry, files) -> (findings, infra_errors)
      l1_provider: callable returning L1 candidates (default: no L1)
      l2_runner: callable (diff_files, baseline_cmd, *, baseline_timeout,
        timeout=DEFAULT_MUTATION_TIMEOUT, also_copy=None, max_children=None, memory_limit_bytes=None)
        -> (findings, infra_errors). Surviving mutants use source MUTANT,
        disposition CONFIRMED and a reserved mutant- ID with a nonempty suffix.
        Other IDs remain findings, not measured surviving mutants.
      e2e_runner: callable (diff_text, repo_root) -> (findings, infra_errors)
      post_round_hook: optional callable for test observability (R1 H6)
      max_total_rounds: STATE-04 LOCAL bound (default 20)
      max_fix_attempts: per-fingerprint budget (default from disposition)
    """

    mode: Mode
    falsifier: Falsifier
    autofixer: AutoFixer
    revert_fn: Callable[[StateFinding], None]
    resolved_review: ResolvedReview
    source_hash: str
    baseline_spec_repr: str
    cwd: Path
    registry: dict
    reviewed_repositories: dict[str, str] | None = None
    l0_runner: Callable = field(default=_default_l0_runner)
    l1_provider: L1Provider = field(default=lambda: ([], [], Usage(), 0.0))
    l2_runner: Callable = field(
        default=lambda diff_files, baseline_cmd, *, baseline_timeout=mutation_config.DEFAULT_TEST_TIMEOUT, timeout=mutation_config.DEFAULT_MUTATION_TIMEOUT, also_copy=None, max_children=None, memory_limit_bytes=None: (
            [],
            [],
        )
    )
    e2e_runner: Callable = field(default=lambda diff_text, repo_root: ([], []))
    coverage_l1_active: bool = True
    coverage_exempt_patterns: list = field(default_factory=list)
    post_round_hook: Callable[[int], None] | None = None
    invocation_audit: object | None = field(default=None, kw_only=True)
    capture_report_state: bool = field(default=False, kw_only=True)
    max_total_rounds: int = 20
    max_fix_attempts: int = MAX_FIX_ATTEMPTS_PER_FINGERPRINT
    clean_round_threshold: int = field(default=DEFAULT_CLEAN_ROUND_THRESHOLD)
    local_contract_sha256: str | None = field(default=None, kw_only=True)
    advisory_runners: list[AxisRunner] = field(default_factory=list)
    # Phase 53a: execution falsification (EXEC-FALSIFY v1)
    exec_falsify: bool = False
    exec_falsify_timeout: int = 120
    exec_falsify_command: list[str] | None = None
    # Auxiliary context this review was given, recorded per ledger row so
    # a later precision figure can separate runs that had graph triage or
    # a contract from runs that had neither. Pipeline-internal only: what
    # the calling agent consulted is invisible here and is not claimed.
    ctx_graph_triage: bool = False
    ctx_contract: bool = False
    ctx_whole_file: bool = False
    ctx_canary: bool = False
    source_root: Path | None = field(default=None, kw_only=True)
    # #140: an explicit gate config root outside the reviewed checkout
    # (--test-config-root / FORGE_TEST_CONFIG_ROOT); None means self.cwd.
    test_config_root: Path | None = field(default=None, kw_only=True)
    recovery_parent: Path | None = field(default=None, kw_only=True)
    # C2-2 opt-in in-run clean-round L2 snapshot reuse (default OFF).
    l2_clean_round_snapshot_reuse: bool = field(default=False, kw_only=True)
    _l2_snapshot_cache: object | None = field(default=None, init=False, repr=False)
    _l2_snapshot_events: list[dict] = field(default_factory=list, init=False, repr=False)
    _state: State = field(default_factory=State, init=False)

    @property
    def active_findings(self) -> list:
        """Non-dismissed findings, excluding metadata-only receipt diagnostics."""
        return [
            f
            for f in reporting_product_findings(self._state.findings)
            if f.disposition != Disposition.DISMISSED
        ]

    @property
    def receipt_audit(self) -> list[StateFinding]:
        """Metadata diagnostics retained separately from actionable findings."""
        return [f for f in self._state.findings if is_receipt_audit(f)]

    def __post_init__(self) -> None:
        """Initialize instance state; per-run state comes from `_reset_run_state`."""
        # Kept for the life of the instance: advisories accumulate across
        # runs, and the mutation source retains the initial review subject
        # across autofix rounds.
        self._advisories: list[AdvisoryFinding] = []
        self._mutation_source_review = None
        self._mutation_source_subject = None
        self._mutation_source_guard = None
        # Receipt cycle windows are also kept across run() calls on the same
        # instance: a reused instance attests (and detects a stale window
        # over) every cycle it wrote, as on main.
        # Cycle numbers of the receipts this instance wrote (round 0 -> cycle
        # 1, etc.), collected so terminal acceptance attests the written
        # window and never a stale one from disk.
        self._written_cycles: list[int] = []
        # The last clean window's cycles: rounds that reached the clean
        # fixpoint. Terminal attestation scopes to these, so an earlier
        # resolved finding cannot poison the clean tail.
        self._clean_window_cycles: list[int] = []
        # P7-1: the State the last run() used, recorded once its state load
        # returned. A later run drops it before loading; a State a caller put
        # in its place, or one no run reached, is kept.
        self._state_of_last_run: State | None = None
        self._reset_run_state()

    def _reset_run_state(self) -> None:
        """Reset the per-run, per-attempt, per-round and L2-phase state below (fix10, CR2F9-L1).

        Called from `__post_init__` and as the first step of every run(). Kept across runs on the
        same instance: the lifetime attributes set in `__post_init__` (advisories, the mutation
        source review/subject/guard, the written and clean receipt cycle windows, and
        `_state_of_last_run`). `_state` is not reset here; `_maybe_load_prior_state` decides it.
        """
        self._l2_snapshot_cache = None
        self._l2_snapshot_events = []
        self._l2_last_materialization = None
        # Current-run execution failure, not inferred from persisted diagnostics.
        # LOCAL credit/receipt policy does not consume this CI-only latch.
        self._l0_failed = False
        # Pre-existing L0 findings waiting for the advisory flush. Every L0
        # phase rebinds it; a run that raised before the flush leaves nothing
        # for the next run.
        self._preexisting_buf: list[AdvisoryFinding] = []
        # CLI-08 H3: per-round cost accumulator.
        self._round_input_tokens: int = 0
        self._round_output_tokens: int = 0
        self._round_cached_tokens: int = 0
        self._round_duration: float = 0.0
        self._round_pass_usage: list[dict] | None = None
        self._written_pass_outcomes: tuple[tuple[int, int, str], ...] = ()
        self.report_l1_receipts = None
        self._last_receipt_write_errors: list[str] = []
        self._excerpts_last_round: list[dict] = []
        self._attempted_last_round: list[dict] = []
        # C3 rule 2a: validated in-memory copy of the producer's per-pass
        # reviewer response count for this round (never persisted).
        self._responses_last_round: dict[str, int] | None = None
        self._raw_observations_last_round: list[dict] = []
        self._correction_observations_last_round: list[dict] = []
        self._pending_raw_responses_last_round: list[dict] = []
        self._unavailable_rejected_passes_last_round: set[str] = set()
        self._unavailable_rejected_causes_last_round: dict[str, str] = {}
        self._host_attempt_round: int | None = None
        self._phase_status = {name: "not_run" for name in ROUND_PHASES}
        self._phase_findings: dict[str, list[StateFinding]] = {}
        # C3: companion fingerprints the preserve predicate excluded; the
        # writer omits them from a `preserved` row's dispositions only.
        self._c3_strip_fps: set[str] = set()
        self._preserve_basis: dict | None = None
        # fix7 (CR3R-L1): what the writer stripped, so a failure later in the
        # same attempt can turn the settled `preserved` row back into a reset.
        self._c3_stripped_dispositions: dict[str, str] = {}
        # fix8 (CR3R2-L1): the round whose `preserved` row this attempt settled.
        # Cleared here at run() entry and before every attempt begins, so a
        # failure within the same run(), before the next attempt begins, is the
        # only one that can demote it; a preserve an earlier attempt or an
        # earlier run() saved is never demoted. W2-10: the mutation-infra
        # breaker also clears it after its save, so its stop keeps the row.
        self._settled_preserve_round: int | None = None
        # TD-P6-C3d: the preserved-credit note this run wrote before an
        # ESCALATED line, so a demotion of that preserve can retract exactly it.
        self._preserved_note_written: str | None = None
        # fix7 (CR2R2-L1): receipt-write errors already logged to infra_errors
        # (directly or as a receipt gate finding). fix8: reset with
        # `_last_receipt_write_errors` when each attempt's L1 starts, so a
        # later attempt (or a second run()) never inherits these bookings.
        self._booked_receipt_write_errors: list[str] = []
        self._acquisition_markers: list[StateFinding] = []
        self._receipts_booked_this_round: list[dict] = []
        self._falsify_protocol_findings: list[StateFinding] = []
        self._falsify_failed_findings: list[StateFinding] = []
        self._hold_confirmed_fingerprints: list[str] = []
        self._acquisition_receipts: tuple[tuple[int, int, str, str], ...] = ()
        self._acquisition_authority: _AcquisitionSnapshot | None = None
        self._rejection_authority: _RejectionSnapshot | None = None
        self._rejected_evidence_entries: tuple[tuple[str, int, str], ...] = ()
        self._rejection_receipt_digests: tuple[tuple[int, str], ...] = ()
        self._rejection_written_outcomes: tuple[tuple[int, int, str], ...] = ()
        self._attempt_snapshot: dict | None = None
        self._attempt_findings: list[StateFinding] | None = None
        self._other_source_state: State | None = None
        self._mutation_bound_failure = False
        # #157: CI refusal of the trusted gate (outside root / untracked);
        # the CI verdict FAILs with this reason instead of using defaults.
        self._trusted_config_refusal: str | None = None
        self._mutation_not_applicable = False
        self._mutation_workspace_blocker: str | None = None
        self._mutation_timeout_objects: set[int] = set()
        self._mutation_timeout_emitted: set[str] = set()
        # #114: this round's L2 infrastructure error (typed, not a product
        # finding). None when the mutation layer worked or cleanly skipped.
        self._l2_infra_error: str | None = None
        # #143: the untracked-gate pin is taken on this run's first gate load.
        self._untracked_gate_pin = None
        self._untracked_gate_pinned = False
        self._trusted_gate_cache = None
        self._mutation_measurement_eligible = False
        # State can be persisted before run() (e.g. a HOLD state update).
        self.host_attribution: dict | None = None
        self.host_attribution_state_sha256: str | None = None

    def _capture_mutation_review_source(self) -> None:
        """Retain the initial subject across autofix rounds; never refresh its guard."""
        review = self.resolved_review
        subject = (
            review.target_kind,
            review.base_sha,
            review.head_sha,
            review.git_diff,
            tuple(str(path) for path in review.source_files),
            review.diff_paths,
        )
        if self._mutation_source_review is review:
            if self._mutation_source_subject != subject:
                self._mutation_source_guard = None
            return
        self._mutation_source_review = review
        self._mutation_source_subject = subject
        self._mutation_source_guard = capture_mutation_source_guard(
            source_root=self._source_root(),
            target_kind=review.target_kind,
            base_sha=review.base_sha,
            head_sha=review.head_sha,
            git_diff=review.git_diff,
            paths=tuple(str(path) for path in review.source_files),
            diff_paths=review.diff_paths,
        )

    def run(self) -> Verdict:
        """Dispatch to LOCAL or CI execution per mode."""
        self.host_attribution = None
        self.host_attribution_state_sha256 = None
        # fix10 (CR2F9-L1): no per-run, per-attempt, per-round or L2-phase state
        # an earlier run() on this instance left is this run's; reset it before
        # any step can fail. This includes the fix9 (CR3R3-L1) clear of
        # `_settled_preserve_round`: a row a previous run() settled is never
        # this run's to demote.
        self._reset_run_state()
        self._note_gate_yaml_edit()
        admission_error = mutation_review_admission_error(
            target_kind=self.resolved_review.target_kind,
            git_diff=self.resolved_review.git_diff,
            source_files=self._source_files(),
            source_root=self._source_root(),
            config_root=self._test_config_root(),
            runner=self.l2_runner,
            ci_detached=self.mode == Mode.CI,
            base_sha=self.resolved_review.base_sha,
            allow_untracked=self.mode is not Mode.CI,
        )
        # #141: resolve the trusted gate once, before the first cycle, so review
        # cycles do no git I/O for ledger / rulepack / suppression switches. Done
        # after the admission check: run() start itself spawns nothing (#143).
        self._trusted_gate_cache = self._resolve_trusted_gate_data()
        progress.reset()
        progress.emit(f"run start: mode={self.mode.value}")
        self._maybe_load_prior_state()
        self._state_of_last_run = self._state
        self._state.mode = self.mode
        self._state.source_hash = self.source_hash
        self._state.baseline_spec_repr = self.baseline_spec_repr
        if admission_error:
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            if admission_error not in self._state.infra_errors:
                self._state.infra_errors.append(admission_error)
            self._persist_state()
            progress.emit(admission_error)
            return Verdict.FAIL
        if self._state.l1_evidence_gaps or self._state.l1_evidence_record_incomplete:
            # The current persisted gap format lacks the original response and
            # manifest needed to resume its settlement. A fresh provider result
            # must not silently replace that evidence or earn recovery credit.
            # CI fresh-start still ignores ordinary prior findings, but an
            # unresolved host evidence gap is carried here and refused in both
            # modes rather than cleared by the next round.
            error = (
                "host evidence gap recovery is unsupported; retain the original "
                "state and receipts before starting a separate review"
            )
            changed = self._state.verdict is not Verdict.FAIL or self._state.converged
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            if error not in self._state.infra_errors:
                self._state.infra_errors.append(error)
                changed = True
            if changed:
                self._persist_state()
            progress.emit(error)
            return Verdict.FAIL
        if self._state.env_manifest is None and self.cwd and self.cwd.exists():
            from .manifest import extract_manifest

            self._state.env_manifest = extract_manifest(self.cwd).to_dict()
        if self.mode == Mode.LOCAL:
            try:
                verdict = self._run_local()
            except BaseException as primary:  # noqa: BLE001 - save observations, then propagate
                self._finish_failed_host_attempt(primary)
                raise
        elif self.mode == Mode.CI:
            try:
                verdict = self._run_ci()
            except BaseException:  # noqa: BLE001 - discard authority, preserve the failure
                self._acquisition_receipts = ()
                self._acquisition_authority = None
                raise
        else:
            raise ValueError(f"unknown mode: {self.mode}")

        # Advisory axes run once after convergence, regardless of verdict
        # . Covers PASS, HOLD/PENDING, ESCALATED.
        try:
            self._run_advisory_axes()
            self._advisories.extend(self._preexisting_buf)
            self._preexisting_buf.clear()
            self._serialize_advisories()
            self._display_advisories()
            progress.emit(
                "review phase done: verdict=%s findings=%d confirmed=%d"
                % (
                    verdict.value,
                    len(reporting_product_findings(self._state.findings)),
                    self._count(Disposition.CONFIRMED),
                )
            )
        except BaseException:  # noqa: BLE001 - discard authority, preserve the failure
            self._acquisition_receipts = ()
            self._acquisition_authority = None
            raise
        return verdict

    def _maybe_load_prior_state(self) -> None:
        """Load .code-forge/state.json if LOCAL mode; skip if CI (STATE-09).

        CI mode never loads state.json findings/dispositions, to avoid
        inheriting human-DISMISSED findings into shared CI runs; only
        unresolved host evidence gap fields are carried so a mode switch
        cannot silently drop them. LOCAL mode loads a file only when its
        source_hash matches this review. A missing or different hash is left
        on disk and the run starts empty (CorruptedStateError still propagates
        per 02-01).

        P7-1 (W2-9 for CI): a run first drops the State the previous run()
        on this instance used, so without a matching file (and always in CI)
        it starts where a new instance would. A State the instance was built
        or seeded with, and one a caller assigned after the previous run, is
        kept.
        """
        state_path = self.cwd / ".code-forge" / "state.json"
        if self._state is self._state_of_last_run:
            self._state = State()
        if self.mode == Mode.CI:
            if state_path.exists():
                logging.getLogger("code_forge").warning(
                    "ignoring prior state.json in CI mode (STATE-09) -- "
                    "each CI run starts fresh and cannot accumulate "
                    "dispositions, so repeated runs on an unchanged diff "
                    "report the same findings; run LOCAL mode for "
                    "iterative multi-round review"
                )
                self._adopt_ci_prior_l1_evidence_gaps(state_path)
            return
        if state_path.exists():
            loaded = load_state(state_path)
            if loaded is not None:
                if not self._prior_state_matches_source(loaded):
                    # state.json is per workspace, not per diff. Two
                    # reviews of different ranges in the same worktree
                    # land on this one file, so carrying findings,
                    # dispositions and the clean-round counter across
                    # would assemble one diff's verdict out of another
                    # diff's evidence. A missing hash on either side
                    # cannot prove the file belongs here.
                    prior, current = self._source_labels(loaded)
                    logging.getLogger("code_forge").warning(
                        "discarding prior state.json: it was written for diff %s, this review is %s",
                        prior,
                        current,
                    )
                    self._other_source_state = loaded
                    return
                self._state = loaded

    def _prior_state_matches_source(self, loaded) -> bool:
        return bool(loaded.source_hash) and loaded.source_hash == self.source_hash

    def _source_labels(self, loaded) -> tuple[str, str]:
        return (
            loaded.source_hash[:12] if loaded.source_hash else "none",
            self.source_hash[:12] if self.source_hash else "none",
        )

    def _adopt_ci_prior_l1_evidence_gaps(self, state_path: Path) -> None:
        """Carry only unresolved host-gap fields across a CI fresh start.

        CI still ignores findings, dispositions and counters in state.json
        (STATE-09). A prior LOCAL run may have left unresolved host evidence
        gaps, though; silently dropping them would let a mode switch lose the
        refusal record. Copy only those fields, and only when the saved state
        belongs to this exact diff, so a different diff's gaps cannot be
        reattached to this review.
        """
        if self._state.l1_evidence_gaps or self._state.l1_evidence_record_incomplete:
            return
        try:
            loaded = load_state(state_path)
        except Exception:  # noqa: BLE001 - CI ignores unreadable or old prior state (STATE-09)
            return
        if loaded is None:
            return
        if not loaded.l1_evidence_gaps and not loaded.l1_evidence_record_incomplete:
            return
        if not self._prior_state_matches_source(loaded):
            prior, current = self._source_labels(loaded)
            logging.getLogger("code_forge").warning(
                "ignoring prior state.json host evidence gaps: it was written for diff %s, this review is %s",
                prior,
                current,
            )
            return
        self._state.l1_evidence_gaps = loaded.l1_evidence_gaps
        self._state.l1_evidence_record_incomplete = loaded.l1_evidence_record_incomplete
        self._state.verdict = Verdict.FAIL
        self._state.converged = False

    def _run_ci(self) -> Verdict:
        """CI: linear round; unresolved evidence cannot authorize PASS.

        Per R1 H5: converged=True on PASS only; FAIL exits early so
        converged=False.
        02-02: Added async mutation result check and launch.

        A prior mutation-result.json is consumed on read once terminal
        (done or error); a "running" marker with a live PID is the only
        case left in place -- a "running" marker whose PID has died, or
        never had one, is also consumed.
        """
        bound_launch_pending = False
        completed_bound_result = False
        self._execute_round(
            round_index=self._continuation_round_index(),
        )

        # Receipt acceptance gate (bound to THIS run's evidence): a round
        # whose in-memory excerpts do not match the frozen diff post-image
        # must not yield a PASS verdict, and a receipt-write failure must
        # persist non-PASS state rather than crash leaving a stale PASS.
        gate_errors = self._receipt_gate_round_errors()
        if gate_errors:
            for err in gate_errors:
                self._record_receipt_gate_failure(err)
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            # CI returns here, before the LOCAL round close, so the captures
            # and receipts booked this round would otherwise be dropped.
            self._record_host_attribution()
            self._persist_state()
            self._write_ci_ledger_rows()
            return Verdict.FAIL
        # Terminal policy: attest exactly this run's receipts with the
        # full verifier (coverage floor, hunk witness, completeness,
        # stale-window). CI attests its one cycle, per approved design.
        gate_errors = self._receipt_gate_terminal_errors()
        if gate_errors:
            for err in gate_errors:
                if type(err) is _ReceiptGateFailure and self._capacity_incomplete(err.verification):
                    self._record_receipt_gate_failure(
                        err, diagnostic_kind=FindingDiagnosticKind.CAPACITY_INCOMPLETE
                    )
                else:
                    self._record_receipt_gate_failure(err)
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            # CI returns here, before the LOCAL round close, so the captures
            # and receipts booked this round would otherwise be dropped.
            self._record_host_attribution()
            self._persist_state()
            self._write_ci_ledger_rows()
            return Verdict.FAIL

        # Check for prior mutation result. A static INDEX review neither
        # consumes nor produces this evidence, so a file left by another
        # review stays untouched instead of being parsed and rejected here.
        result_path = self.cwd / ".code-forge" / "mutation-result.json"
        from .mutation import skip_index_review_mutation

        consumes_mutation_result = self.l2_runner is not skip_index_review_mutation
        if consumes_mutation_result and result_path.exists():
            bound_result = False
            try:

                def unique_object(pairs):
                    value = {}
                    for key, item in pairs:
                        if key in value:
                            raise ValueError("duplicate mutation result field")
                        value[key] = item
                    return value

                def invalid_constant(_value):
                    raise ValueError("non-JSON mutation result constant")

                with open(result_path, "r", encoding="utf-8") as f:
                    result_data = json.load(
                        f,
                        object_pairs_hook=unique_object,
                        parse_constant=invalid_constant,
                    )

                # Explicit legacy compatibility: an absent version and null
                # context remain unbound. Stripping both markers cannot be
                # distinguished from that older format at this endpoint.
                bound_result = isinstance(result_data, dict) and (
                    "survivor_details_version" in result_data
                    or result_data.get("review_context") is not None
                )
                if bound_result and result_data.get("status") != "done":
                    pending = False
                    if result_data.get("status") == "running":
                        from .lock import _pid_alive

                        context = mutation_review_context(
                            source_root=self._source_root(),
                            base_sha=self.resolved_review.base_sha,
                            head_sha=self.resolved_review.head_sha,
                            git_diff=self.resolved_review.git_diff,
                        )
                        valid = (
                            type(result_data.get("survivor_details_version")) is int
                            and result_data["survivor_details_version"] == 1
                            and context is not None
                            and result_data.get("review_context") == context
                            and mutation_source_guard_matches(
                                self._mutation_source_guard, source_root=self._source_root()
                            )
                            and not any(
                                key in result_data
                                for key in (
                                    "publication_error",
                                    "cancellation_type",
                                    "cleanup_error",
                                    "process_failure",
                                )
                            )
                            and result_data.get("cancelled", False) is False
                            and result_data.get("cleanup_complete", True) is True
                            and result_data.get("infra_errors") == []
                            and result_data.get("message", "") == ""
                        )
                        pid, started = result_data.get("pid"), result_data.get("started_at")
                        if valid and type(pid) is int and 0 < pid <= 2**31 - 1:
                            pending = _pid_alive(pid)
                        elif valid and pid is None and type(started) in (int, float):
                            now = time.time()
                            pending = now - 120 <= started <= now
                    # A bound running marker is not a completed measurement.
                    # Persist the non-PASS state even when the PID is live.
                    self._state.verdict = (
                        Verdict.PENDING
                        if pending and not self._mutation_bound_failure and not self._l0_failed
                        else Verdict.FAIL
                    )
                    self._state.converged = False
                    self._state.infra_errors.append(
                        "CI: bound mutation measurement still running"
                        if pending
                        else "CI: invalid or incomplete bound mutation measurement"
                    )
                    if not pending:
                        self._unlink_mutation_result(result_path)
                    self._persist_state()
                    self._write_ci_ledger_rows()
                    return self._state.verdict
                if not isinstance(result_data, dict):
                    self._state.infra_errors.append("CI: mutation-result.json is not a JSON object")
                    self._unlink_mutation_result(result_path)
                    self._state.verdict = Verdict.FAIL
                    self._state.converged = False
                    self._persist_state()
                    self._write_ci_ledger_rows()
                    return Verdict.FAIL
                elif "status" not in result_data:
                    self._state.infra_errors.append("CI: mutation-result.json missing status field")
                    self._unlink_mutation_result(result_path)
                    self._state.verdict = Verdict.FAIL
                    self._state.converged = False
                    self._persist_state()
                    self._write_ci_ledger_rows()
                    return Verdict.FAIL
                else:
                    status = result_data["status"]
                    if status == "done":
                        # Consume the result: a finished run is a
                        # one-shot measurement, and the relaunch below
                        # re-measures on the next review instead of
                        # replaying this verdict forever.
                        self._unlink_mutation_result(result_path)
                        verdict_data = result_data
                        if bound_result:
                            context = mutation_review_context(
                                source_root=self._source_root(),
                                base_sha=self.resolved_review.base_sha,
                                head_sha=self.resolved_review.head_sha,
                                git_diff=self.resolved_review.git_diff,
                            )
                            mutation_findings = decode_mutation_survivor_details(
                                result_data,
                                review_context=context,
                                include_timeout_diagnostics=True,
                            )
                            if not mutation_source_guard_matches(
                                self._mutation_source_guard, source_root=self._source_root()
                            ):
                                mutation_findings = None
                            if mutation_findings is None:
                                self._state.verdict = Verdict.FAIL
                                self._state.converged = False
                                self._state.infra_errors.append(
                                    "CI: invalid bound mutation survivor details"
                                )
                                self._persist_state()
                                self._write_ci_ledger_rows()
                                return Verdict.FAIL
                            prior = {f.fingerprint: f for f in self._state.findings}
                            timeout_conflict = any(
                                f.fingerprint in prior
                                and (
                                    f.id.startswith("mutation-timeout-")
                                    or (
                                        prior[f.fingerprint].source == "MUTANT"
                                        and prior[f.fingerprint].id.startswith("mutation-timeout-")
                                    )
                                )
                                and (
                                    prior[f.fingerprint].id != f.id
                                    or prior[f.fingerprint].source != "MUTANT"
                                    or prior[f.fingerprint].disposition != Disposition.DISMISSED
                                    or f.disposition != Disposition.DISMISSED
                                )
                                for f in mutation_findings
                            )
                            if timeout_conflict:
                                self._state.verdict = Verdict.FAIL
                                self._state.converged = False
                                self._state.infra_errors.append(
                                    "CI: bound mutation timeout identity collision"
                                )
                                self._persist_state()
                                self._write_ci_ledger_rows()
                                return Verdict.FAIL
                            notes = apply_mutation_ledger_dispositions(
                                mutation_findings,
                                source_root=self._source_root(),
                                base_sha=self.resolved_review.base_sha,
                                head_sha=self.resolved_review.head_sha,
                                git_diff=self.resolved_review.git_diff,
                                eligible_measurement=True,
                            )
                            for note in notes:
                                progress.emit(note)
                            unresolved = [f.id for f in mutation_findings if is_mutation_survivor(f)]
                            progress.emit(
                                "mutation: %d unresolved of %d original survivors"
                                % (
                                    len(unresolved),
                                    len(result_data["survivors"]),
                                )
                            )
                            verdict_data = dict(result_data, survivors=unresolved)
                            # Persist the actual current identities even on the
                            # survivor FAIL below. A weaker detached disposition
                            # cannot erase a blocking finding from this round.
                            current: dict[tuple, StateFinding] = {}
                            fp_to_keys: dict[str, list[tuple]] = {}
                            for f in self._state.findings:
                                k = (
                                    ("l1", f.source, f.id, f.description)
                                    if f.source == "L1" and "-slice-" in f.id
                                    else ("fp", f.fingerprint)
                                )
                                current[k] = f
                                fp_to_keys.setdefault(f.fingerprint, []).append(k)
                            for finding in mutation_findings:
                                existing_keys = fp_to_keys.get(finding.fingerprint, [])
                                if not existing_keys or all(
                                    current[k].disposition == Disposition.DISMISSED
                                    for k in existing_keys
                                ):
                                    for old_k in existing_keys:
                                        current.pop(old_k, None)
                                    k = ("fp", finding.fingerprint)
                                    current[k] = finding
                                    fp_to_keys[finding.fingerprint] = [k]
                                if (
                                    finding.id.startswith("mutation-timeout-")
                                    and finding.id not in self._mutation_timeout_emitted
                                ):
                                    progress.emit("mutation: " + finding.description)
                                    self._mutation_timeout_emitted.add(finding.id)
                            self._state.findings = list(current.values())
                            # This invocation accepted complete same-source
                            # result authority. It does not grant direct L2
                            # eligibility or clear any current failure latch.
                            completed_bound_result = True
                        verdict = mutation_result_verdict(verdict_data)
                        survivors = result_data.get("survivors", [])
                        if verdict is Verdict.FAIL:
                            self._state.verdict = Verdict.FAIL
                            self._state.converged = False
                            self._state.infra_errors.append(
                                "CI: mutation survivors found: %d survivors" % len(survivors)
                            )
                            self._persist_state()
                            self._write_ci_ledger_rows()
                            return Verdict.FAIL
                        if verdict is Verdict.UNRELIABLE:
                            # Same one-shot rule as a clean done: the
                            # file is already consumed above, so an
                            # unproven baseline is re-measured by the
                            # relaunch below instead of holding every
                            # later review red. Holding here would poison
                            # the next run with a note this run left,
                            # exactly what the DISMISSED-on-this-run
                            # skip path below exists to avoid.
                            self._state.infra_errors.append(
                                "CI: mutation done without a proven baseline; re-measuring"
                            )
                    elif status == "running":
                        pid = result_data.get("pid")
                        if pid is None or (isinstance(pid, int) and pid <= 0):
                            # Child has not yet written its PID.
                            # If the file is stale (>120s), the child
                            # likely crashed before writing -- unlink and
                            # fall through to re-launch.
                            started = result_data.get("started_at", 0)
                            if not isinstance(started, (int, float)):
                                started = 0
                            if time.time() - started > 120:
                                self._state.infra_errors.append(
                                    "CI: mutation-result.json stale "
                                    "(pid not set after 120s); "
                                    "re-launching"
                                )
                                self._unlink_mutation_result(result_path)
                            else:
                                if self._mutation_bound_failure or self._l0_failed:
                                    self._state.verdict = Verdict.FAIL
                                    self._state.converged = False
                                    self._persist_state()
                                    self._write_ci_ledger_rows()
                                    return Verdict.FAIL
                                return Verdict.PENDING
                        elif pid is not None:
                            from .lock import _pid_alive

                            if _pid_alive(pid):
                                # PID alive, skip new launch
                                self._state.infra_errors.append(
                                    "CI: mutation PID %d still running, skipping new launch" % pid
                                )
                                if self._mutation_bound_failure or self._l0_failed:
                                    self._state.verdict = Verdict.FAIL
                                    self._state.converged = False
                                    self._persist_state()
                                    self._write_ci_ledger_rows()
                                    return Verdict.FAIL
                                return Verdict.PENDING
                            else:
                                # PID dead, treat as error
                                from .disposition import (
                                    Disposition as Disp,
                                )

                                finding = StateFinding(
                                    id="MUTATION_SKIPPED",
                                    fingerprint="mutation-process-died",
                                    source="MUTANT",
                                    disposition=Disp.DISMISSED,
                                    file="",
                                    line_range=[],
                                    description=("CI: mutation process died (PID %d)" % pid),
                                )
                                self._state.findings.append(finding)
                                self._unlink_mutation_result(result_path)
                    elif status == "error":
                        # A crashed mutation run is an infra problem,
                        # not a review result: report it and consume the
                        # file so the verdict stays with the findings,
                        # matching how a dead mutation PID and a LOCAL
                        # l2_runner failure already degrade.
                        error_msg = result_data.get("message", "unknown error")
                        self._state.infra_errors.append(f"CI: mutation error: {error_msg}")
                        self._unlink_mutation_result(result_path)
                    else:
                        self._state.infra_errors.append("CI: mutation-result.json invalid status field")
                        self._unlink_mutation_result(result_path)
                        self._state.verdict = Verdict.FAIL
                        self._state.converged = False
                        self._persist_state()
                        self._write_ci_ledger_rows()
                        return Verdict.FAIL
            except (ValueError, TypeError, KeyError, OSError, RecursionError) as e:
                # Ambiguous bytes are not an explicit legacy result. Failure
                # must not depend on having decoded the version marker first.
                # Leave unreadable bytes in place for diagnosis.
                self._mutation_bound_failure = True
                self._state.infra_errors.append(f"CI: failed to read mutation-result.json: {e}")
                self._state.verdict = Verdict.FAIL
                self._state.converged = False
                self._persist_state()
                self._write_ci_ledger_rows()
                return Verdict.FAIL

        # Launch new async mutation via run_mutation (single invocation point)
        import shutil

        diff_files = [str(f) for f in self._executable_source_files()]
        from .mutation_dispatch import group_by_adapter, other_adapter_note

        grouped = group_by_adapter(diff_files)
        py_files = grouped.get("python-mutmut", [])
        other_adapters = [key for key in grouped if key and key != "python-mutmut"]

        # #131: signals that can only stay FAIL (suppression cannot clear
        # them, unlike a CONFIRMED count). A detached run cannot change the
        # verdict, so do not spend a full baseline + mutation run on it.
        ci_already_failed = (
            self._l0_failed
            or self._mutation_bound_failure
            or bool(self._acquisition_markers)
            or self._state.rounds_with_falsify_infra > 0
            or self._state.rounds_with_evidence_incomplete > 0
        )
        if py_files and shutil.which("mutmut") is not None and ci_already_failed:
            self._state.infra_errors.append(
                "CI: detached mutation not launched: verdict is already FAIL"
            )
        elif py_files and shutil.which("mutmut") is not None and self._mutation_not_applicable:
            # #132 review: a clean tests-only skip must stay clean end to end;
            # the detached producer would only report "nothing to mutate" as
            # an error and turn the next run into a misleading FAIL.
            self._state.infra_errors.append(
                "CI: detached mutation not launched: mutation not applicable to this diff"
            )
        elif py_files and shutil.which("mutmut") is not None and _is_static_index_review(self.l2_runner):
            # A static INDEX review owns no mutation evidence: the commit
            # hook's mutation-check produces it. Launching a detached run
            # here would measure a scope this review never reports on.
            self._state.infra_errors.append("CI: detached mutation not launched: static INDEX review")
        elif py_files and shutil.which("mutmut") is not None:
            mutation_timeout = None
            from .gate_check import (
                UNTRACKED_GATE_NOT_MEASURED,
                BaselineGateInvalid,
                GateNotFound,
                OutsideConfigRootRefused,
                OutsideGateInvalid,
                UntrackedGateRefused,
            )

            try:
                config = self._load_trusted_gate_config()
                baseline_cmd = mutation_config.mutation_test_command(config["test"])
                test_config = config.get("test", {})
                baseline_timeout = mutation_config.mutation_baseline_timeout(test_config)
                also_copy = test_config.get("also_copy")
                # Resource guards for the mutmut tree. mutmut defaults
                # --max-children to os.cpu_count(); on a 16-core host that
                # fanned out to 16 full-suite pytest processes and the OOM
                # killer took the review service (6.3G peak, 2026-09-15).
                # None for either key keeps run_mutation's own defaults.
                mutation_max_children = test_config.get("mutation_max_children")
                mem_mb = test_config.get("mutation_memory_limit_mb")
                mutation_memory_limit = int(mem_mb) * 1024**2 if mem_mb is not None else None
                mutation_skip_globs, mutation_include_globs = self._trusted_mutation_globs(test_config)
                mutation_timeout = test_config.get("mutation_timeout_seconds")
            except UntrackedGateRefused:
                # #160: an untracked in-tree gate is not trusted in CI.
                baseline_cmd = None
                baseline_timeout = mutation_config.DEFAULT_TEST_TIMEOUT
                also_copy = None
                mutation_max_children = None
                mutation_memory_limit = None
                mutation_skip_globs = None
                mutation_include_globs = None
                self._mutation_bound_failure = True
                self._state.infra_errors.append(f"CI: {UNTRACKED_GATE_NOT_MEASURED}")
            except OutsideConfigRootRefused as exc:
                # #157: a refused outside test config root: mutation cannot be
                # measured; CI must FAIL with the reason, not PASS with a skip.
                baseline_cmd = None
                baseline_timeout = mutation_config.DEFAULT_TEST_TIMEOUT
                also_copy = None
                mutation_max_children = None
                mutation_memory_limit = None
                mutation_skip_globs = None
                mutation_include_globs = None
                self._mutation_bound_failure = True
                self._state.infra_errors.append(
                    f"CI: mutation not measured -- trusted test config refused: {exc}"
                )
            except (GateNotFound, OutsideGateInvalid, BaselineGateInvalid) as exc:  # #191/#199
                # User policy: CI with no trusted gate.yaml (none at all, only
                # one added by this change #178, or an outside root's that is
                # missing or invalid) measured nothing: FAIL with the reason.
                baseline_cmd = None
                baseline_timeout = mutation_config.DEFAULT_TEST_TIMEOUT
                also_copy = None
                mutation_max_children = None
                mutation_memory_limit = None
                mutation_skip_globs = None
                mutation_include_globs = None
                self._mutation_bound_failure = True
                self._state.infra_errors.append(f"CI: {_gate_ci_reason(exc)}")
            except FileNotFoundError as exc:
                baseline_cmd = None
                baseline_timeout = mutation_config.DEFAULT_TEST_TIMEOUT
                also_copy = None
                mutation_max_children = None
                mutation_memory_limit = None
                mutation_skip_globs = None
                mutation_include_globs = None
                self._state.infra_errors.append(f"CI: mutation skipped -- gate.yaml not found: {exc}")
            except Exception as exc:  # noqa: BLE001
                baseline_cmd = None
                baseline_timeout = mutation_config.DEFAULT_TEST_TIMEOUT
                also_copy = None
                mutation_max_children = None
                mutation_memory_limit = None
                mutation_skip_globs = None
                mutation_include_globs = None
                # Both sibling skips below say why they skipped. Without
                # this one the gate simply never launches: no finding, no
                # error, and a PASS indistinguishable from a run where
                # mutation actually measured something. A worktree carries
                # its own gitignored gate.yaml, so an incomplete one is the
                # common case rather than a rare misconfiguration.
                self._state.infra_errors.append(
                    "CI: mutation skipped -- gate.yaml lacking "
                    f"test.command or other config error: {exc}"
                )

            if baseline_cmd is not None:
                review_context = None
                try:
                    review_context = mutation_review_context(
                        source_root=self._source_root(),
                        base_sha=self.resolved_review.base_sha,
                        head_sha=self.resolved_review.head_sha,
                        git_diff=self.resolved_review.git_diff,
                    )
                    started = launch_detached_mutation(
                        diff_files,
                        baseline_cmd,
                        self._source_root(),
                        result_path,
                        baseline_timeout,
                        also_copy,
                        max_children=mutation_max_children,
                        memory_limit_bytes=mutation_memory_limit,
                        mutation_skip_globs=mutation_skip_globs,
                        mutation_include_globs=mutation_include_globs,
                        **({"review_context": review_context} if review_context is not None else {}),
                        **({"timeout": mutation_timeout} if mutation_timeout is not None else {}),
                    )
                except Exception as exc:  # noqa: BLE001
                    started = False
                    self._state.infra_errors.append(f"CI: mutation launch error: {exc}")
                if not started:
                    self._state.infra_errors.append("CI: mutation subprocess failed to start")
                if (
                    review_context is not None
                    and not completed_bound_result
                    and getattr(self, "_mutation_measurement_eligible", False) is not True
                ):
                    if started:
                        bound_launch_pending = True
                        progress.emit("mutation: bound measurement launched; completion pending")
                    else:
                        self._mutation_bound_failure = True
        elif not py_files and not other_adapters:
            self._state.findings.append(
                StateFinding(
                    id="MUTATION_SKIPPED",
                    fingerprint="mutation-no-adapter",
                    source="MUTANT",
                    disposition=Disposition.DISMISSED,
                    file="",
                    line_range=[],
                    description="no registered mutation adapter for this diff",
                )
            )
        elif not py_files:
            self._state.findings.append(
                StateFinding(
                    id="MUTATION_SKIPPED",
                    fingerprint="mutation-other-adapter",
                    source="MUTANT",
                    disposition=Disposition.DISMISSED,
                    file="",
                    line_range=[],
                    description=other_adapter_note(diff_files, root=self._source_root()),
                )
            )
        else:
            # py_files is non-empty here (the elif above), so reaching
            # this branch at all already means shutil.which("mutmut")
            # was None in the first condition -- no need to re-check it
            # (and re-checking risks a different answer if PATH changed
            # between the two calls).
            self._state.findings.append(
                StateFinding(
                    id="MUTATION_SKIPPED",
                    fingerprint="mutation-unavailable",
                    source="MUTANT",
                    disposition=Disposition.DISMISSED,
                    file="",
                    line_range=[],
                    description="mutmut not installed (soft dependency)",
                )
            )

        # Proceed with normal L0+L1 verdict determination.
        # D-23: suppress known findings before counting.
        self._suppress_known_findings()

        # Coverage gaps (files no review layer examined) also FAIL CI:
        # a silent PASS over an unreviewed file is a false green.
        confirmed = self._count(Disposition.CONFIRMED)
        coverage_gaps = self._count_coverage_gaps()
        verdict = (
            Verdict.FAIL
            if confirmed > 0
            or self._l0_failed
            or coverage_gaps > 0
            or self._acquisition_markers
            or self._state.rounds_with_falsify_infra > 0
            or self._state.rounds_with_evidence_incomplete > 0
            or self._mutation_bound_failure
            or self._l2_infra_error is not None
            or self._trusted_config_refusal is not None
            else Verdict.PENDING
            if bound_launch_pending
            else Verdict.PASS
        )
        if self._trusted_config_refusal is not None:
            note = f"CI: {self._trusted_config_refusal}"
            if note not in self._state.infra_errors:
                self._state.infra_errors.append(note)
        if coverage_gaps > 0 and confirmed == 0:
            self._state.infra_errors.append(
                "coverage: %d in-scope file(s) had no review layer "
                "(non-git review or no matching linter); see COVERAGE "
                "findings" % coverage_gaps
            )
        self._state.verdict = verdict
        self._state.converged = verdict == Verdict.PASS and not any(
            f.source == "UNTRUSTED" and f.disposition == Disposition.UNCERTAIN
            for f in self.active_findings
        )
        self._persist_state()
        self._write_ci_ledger_rows()
        return verdict

    def _continuation_round_index(self) -> int:
        """The round index CI should start from.

        CI restarts at round 0 on every invocation, which made every
        separate `code-forge review` call overwrite receipt-c1p{1,2,3}
        -- three clean rounds across three invocations were three
        files' worth of evidence. When existing receipts carry the same
        diff_sha256, the tree did not move between them, so this run
        continues the cycle count instead of clobbering: the next cycle
        number after the highest one on disk, whether this diff or
        another one wrote it.

        receipt-c{cycle}p{pass}.json carries no diff identity in its own
        filename -- only the diff_sha256 field inside it does. If a
        changed diff restarted at cycle 0 (as an earlier version of this
        method did), its first round would overwrite whatever diff last
        held that same low cycle number: diff A writes cycles 1-2, diff B
        arrives, restarts at 0, and B's cycle-1 write clobbers A's
        receipt-c1p*.json still sitting on disk. A changed diff instead
        continues from the highest cycle number found on disk for ANY
        diff, so its own cycle numbers can never collide with a file an
        earlier diff already wrote.
        """
        receipts_dir = self.cwd / ".code-forge" / "receipts"
        max_cycle_any_diff = 0
        if self._host_receipt_active():
            for state in (self._state, self._other_source_state):
                if state is None:
                    continue
                validate_round_history(state.round_history, state.round)
                if state.round_history:
                    max_cycle_any_diff = max(max_cycle_any_diff, state.round_history[-1]["round"] + 1)
        if not receipts_dir.is_dir():
            return max_cycle_any_diff
        for f in receipts_dir.glob("receipt-*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (ValueError, OSError, RecursionError):
                # ValueError covers json.JSONDecodeError; matches the
                # same class of receipt-corruption handling in
                # verify.py's _load_receipts, which additionally guards
                # against invalid-UTF-8 (UnicodeDecodeError, a ValueError
                # subclass) and pathologically deep JSON.
                continue
            if not isinstance(data, dict):
                continue
            cycle = data.get("cycle", 0)
            if not isinstance(cycle, int) or isinstance(cycle, bool):
                # bool is an int subclass, so a receipt carrying
                # cycle: true would otherwise count as cycle 1 and
                # silently shift where the next round lands.
                continue
            max_cycle_any_diff = max(max_cycle_any_diff, cycle)
        # The next cycle must sit above everything on disk. Diff A
        # writing cycles 1-2, diff B cycle 3, then A re-run: resuming
        # A's own sequence would collide with B's receipts, since
        # filenames carry no diff identity. The global maximum is the
        # only value whose next cycle collides with nothing.
        return max_cycle_any_diff

    def _host_receipt_active(self) -> bool:
        return self.mode == Mode.LOCAL and self.coverage_l1_active and bool(self._receipt_diff())

    def _product_history(self, *, prior: bool = False) -> list[dict]:
        history = self._state.round_history
        if any(is_host_round(row) for row in history):
            return product_round_history(history, before_round=self._state.round if prior else None)
        projected = product_round_history(history)
        return projected[:-1] if prior else projected

    def _product_findings(self) -> list[StateFinding]:
        markers = {id(finding) for finding in self._acquisition_markers}
        return [finding for finding in self._state.findings if id(finding) not in markers]

    def _capture_acquisition_markers(self, candidates: list[StateFinding]) -> None:
        """Only fresh producer objects with the exact host marker structure qualify."""
        self._acquisition_markers = []
        for finding in candidates:
            if finding.source != "INFRA" or finding.disposition != Disposition.CONFIRMED:
                continue
            for name in ("qodo", "expert", "adversarial"):
                for kind, file in (("invoke", "<llm-invoke>"), ("spawn", "<spawn>")):
                    if (
                        finding.id == f"l1-{name}-{kind}-fail"
                        and finding.fingerprint == f"{kind}-fail-{name}"
                        and finding.file == file
                        and finding.line_range == [0, 0]
                    ):
                        self._acquisition_markers.append(finding)

    def _protocol_failure_fingerprints(self) -> list[str]:
        """Return identities captured by the host's falsifier exception arm."""
        return list(dict.fromkeys(finding.fingerprint for finding in self._falsify_protocol_findings))

    def _confirmed_hold_fingerprints(self) -> list[str]:
        """Find human confirmations made after the latest interrupted attempt."""
        if not self._state.consecutive_clean_rounds or not self._state.round_history:
            return []
        latest = self._state.round_history[-1]
        for latest in reversed(self._state.round_history):
            if not is_host_round(latest) or latest["source_hash"] != self.source_hash:
                return []
            if latest["clean_credit_action"] == "pending":
                # A reserved attempt may be interrupted before observing
                # anything. It cannot erase the preceding HOLD decision.
                continue
            break
        if latest["clean_credit_action"] != "interrupted":
            return []
        observed = latest["dispositions"]
        return list(
            dict.fromkeys(
                finding.fingerprint
                for finding in reporting_product_findings(self._state.findings)
                if observed.get(finding.fingerprint) == Disposition.UNCERTAIN.value
                and finding.disposition == Disposition.CONFIRMED
            )
        )

    def _same_hold_scope(self, row: dict) -> bool:
        window = self._state.earned_clean_window
        scope = window.get("reviewed_repositories") if isinstance(window, dict) else None
        return (
            is_host_round(row)
            and row.get("source_hash") == self.source_hash
            and row.get("reviewed_repositories") == scope
        )

    def _uncertain_hold_slices(self, row: dict | None) -> set[str]:
        """Only these observed claims can receive a human dismissal on the next attempt."""
        if row is None or not self._same_hold_scope(row):
            return set()
        return {
            identity
            for identity, disp in self._slice_snapshot(row).items()
            if disp == Disposition.UNCERTAIN.value
        }

    def _hold_dismissed_slices_for_attempt(self) -> list[str]:
        """Exact sliced claims a HOLD changed from UNCERTAIN to DISMISSED."""
        history = self._product_history()
        eligible = self._uncertain_hold_slices(history[-1] if history else None)
        if not eligible:
            return []
        dismissed = {
            identity
            for finding in reporting_product_findings(self._state.findings)
            if finding.disposition == Disposition.DISMISSED
            and (identity := self._slice_history_identity(finding)) in eligible
        }
        return sorted(dismissed)

    def _validated_hold_dismissed_slices(self) -> dict[str, int]:
        """Map each claim to its latest HOLD dismissal after an UNCERTAIN snapshot."""
        dismissed_at: dict[str, int] = {}
        previous_product: dict | None = None
        for row in self._state.round_history:
            if not is_host_round(row):
                previous_product = row
                continue
            # product_round_history already validated host IDs and snapshots.
            # Pending reservations may carry a decision but have no observations.
            if row["round"] >= self._state.round:
                break
            raw = row.get("hold_dismissed_slices")
            if (
                isinstance(raw, list)
                and raw
                and all(isinstance(identity, str) and identity for identity in raw)
                and len(raw) == len(set(raw))
                and self._same_hold_scope(row)
            ):
                for identity in self._uncertain_hold_slices(previous_product).intersection(raw):
                    dismissed_at[identity] = row["round"]
            if "dispositions" in row:
                previous_product = row
        return dismissed_at

    def _begin_host_attempt(self, round_index: int) -> None:
        self._settled_preserve_round = None
        # #114: an attempt that fails before its L2 starts (which clears it
        # again) must not read an earlier round's error. Above the host-receipt
        # guard, so non-host LOCAL rounds are covered too.
        self._l2_infra_error = None
        if not self._host_receipt_active():
            return
        if any(row["round"] == round_index for row in self._state.round_history):
            raise CorruptedStateError("host attempt ID is already reserved")
        # The restored window identifies the last proved round. Compare its
        # contract before reserving this attempt, leaving product history intact.
        earned_cycles = self._state.earned_clean_window["cycles"]
        if earned_cycles:
            last_earned_round = earned_cycles[-1]["cycle"] - 1
            prior_contract_sha256 = next(
                row.get("local_contract_sha256")
                for row in reversed(self._state.round_history)
                if row["round"] == last_earned_round
            )
            if prior_contract_sha256 != self.local_contract_sha256:
                self._reset_clean_credit(settled_host_row=True)
                progress.emit(
                    "starting a fresh LOCAL clean window for changed or unrecorded --contract input"
                )
        self._attempt_findings = None
        self._host_attempt_round = round_index
        self._state.round = round_index
        self._state.verdict = Verdict.PENDING
        self._state.converged = False
        self._phase_status = {name: "not_run" for name in ROUND_PHASES}
        self._phase_findings = {}
        self._c3_strip_fps = set()
        self._preserve_basis = None
        self._acquisition_markers = []
        self._receipts_booked_this_round = []
        self._falsify_protocol_findings = []
        self._falsify_failed_findings = []
        self._attempt_snapshot = None
        row = {
            "round": round_index,
            "source_hash": self.source_hash,
            "reviewed_repositories": self._state.earned_clean_window["reviewed_repositories"],
            "clean_credit_action": "pending",
            "phase_status": dict(self._phase_status),
            "acquisition_failures": [],
            "reset_observed": False,
            "clean_rounds_after": self._state.consecutive_clean_rounds,
        }
        if self.local_contract_sha256 is not None:
            row["local_contract_sha256"] = self.local_contract_sha256
        hold_dismissed = self._hold_dismissed_slices_for_attempt()
        if hold_dismissed:
            row["hold_dismissed_slices"] = hold_dismissed
        self._state.round_history.append(row)
        self._persist_state()

    def _start_host_execution(self) -> None:
        """Durably distinguish an unused reservation from potentially observed work."""
        if self._host_attempt_round is None:
            return
        row = self._state.round_history[-1]
        if row["round"] != self._host_attempt_round or row["clean_credit_action"] != "pending":
            raise CorruptedStateError("host execution lacks a pending reservation")
        row["clean_credit_action"] = "unavailable"
        self._persist_state()

    def _finish_host_attempt(
        self,
        action: str,
        fixpoint: _FixpointResult | None,
        *,
        evidence_rejections: list[dict] | None = None,
    ) -> None:
        if self._host_attempt_round is None:
            return
        rows = [row for row in self._state.round_history if row["round"] == self._host_attempt_round]
        if len(rows) != 1 or rows[0]["clean_credit_action"] not in ("pending", "unavailable"):
            raise CorruptedStateError("host attempt cannot be finalized twice or by an ambiguous ID")
        row = rows[0]
        if self._attempt_snapshot is not None:
            row.update(self._attempt_snapshot)
        self._c3_stripped_dispositions = (
            {
                fp: row["dispositions"][fp]
                for fp in self._c3_strip_fps
                if fp in row.get("dispositions", {})
            }
            if action == "preserved"
            else {}
        )
        if action == "preserved":
            if self._preserve_basis is None:
                raise CorruptedStateError("preserved host round lacks computed basis")
            row["preserve_basis"] = self._preserve_basis
            # C3 (mechanism C): a preserved row must not seed `ever_seen` with
            # UNTRUSTED companion fingerprints, or a trusted finding first
            # confirmed at the same location next round would skip clause (a).
            for fingerprint in self._c3_strip_fps:
                row.get("dispositions", {}).pop(fingerprint, None)
        self._c3_strip_fps = set()
        outcomes = derive_pass_outcomes(self._acquisition_markers)
        failures = []
        for finding in self._acquisition_markers:
            name = next(name for name in outcomes if finding.id.startswith(f"l1-{name}-"))
            failures.append(
                {
                    "id": finding.id,
                    "fingerprint": finding.fingerprint,
                    "pass_name": name,
                    "outcome": outcomes[name].value,
                }
            )
        if (
            action == "unavailable"
            and self._phase_status["l1"] != "returned"
            and fixpoint == _FixpointResult.CLEAN
        ):
            # Empty pre-L1 findings are not a completed review observation.
            fixpoint = None
        row.update(
            clean_credit_action=action,
            phase_status=dict(self._phase_status),
            acquisition_failures=failures,
            falsify_protocol_failures=(
                self._protocol_failure_fingerprints() if self._phase_status["l1"] == "returned" else []
            ),
            reset_observed=fixpoint in (_FixpointResult.RESET, _FixpointResult.CYCLE_RESTART),
            clean_rounds_after=self._state.consecutive_clean_rounds,
        )
        if self._phase_status["l1"] == "returned":
            slice_failures: set[str] = set()
            unsliced_failures: set[str] = set()
            for finding in self._falsify_protocol_findings:
                identity = self._slice_history_identity(finding)
                if identity is None:
                    unsliced_failures.add(finding.fingerprint)
                else:
                    slice_failures.add(identity)
            if slice_failures:
                row["slice_candidate_protocol_failures"] = sorted(slice_failures)
                # Keep the full list for the legacy proof format, but never
                # infer either list by subtraction: both may share a bucket.
                row["unsliced_falsify_protocol_failures"] = sorted(unsliced_failures)
        if fixpoint is not None:
            row["fixpoint"] = fixpoint.name
        else:
            row.pop("fixpoint", None)
        # #114: the fixpoint turns CLEAN into INCOMPLETE for this round's L2
        # infrastructure error, and the loader needs the cause to accept that
        # INCOMPLETE row (state.validate_round_history).
        if self._l2_infra_observed():
            row["l2_infra_error"] = True
        else:
            row.pop("l2_infra_error", None)
        if evidence_rejections is not None:
            row["evidence_rejections"] = evidence_rejections
        self._host_attempt_round = None
        if action == "preserved":
            self._settled_preserve_round = row["round"]
        if action == "reset":
            self._hold_confirmed_fingerprints = []
        self._record_host_attribution()

    def _record_host_attribution(self) -> None:
        """Keep this round's captures in memory for the report.

        The lists name the records this round handled. They are not persisted:
        a state reloaded from disk has no host_attribution, and the report then
        drops nothing, because it can no longer tell one record from another
        that shares the same id and fingerprint.
        """
        prior = getattr(self, "host_attribution", None)
        prior = prior if isinstance(prior, dict) else {}
        captures = list(prior.get("captured") or [])
        seen = {
            (item.get("id"), item.get("fingerprint"), item.get("description"))
            for item in captures
            if type(item) is dict
        }
        for item in getattr(self.l1_provider, "host_captures", []) or []:
            if type(item) is not dict:
                continue
            key = (item.get("id"), item.get("fingerprint"), item.get("description"))
            if key in seen:
                continue
            seen.add(key)
            captures.append(item)
        booked = list(prior.get("booked") or [])
        booked_seen = {
            (item.get("fingerprint"), item.get("description")) for item in booked if type(item) is dict
        }
        for item in self._receipts_booked_this_round:
            key = (item.get("fingerprint"), item.get("description"))
            if key in booked_seen:
                continue
            booked_seen.add(key)
            booked.append(item)
        if captures or booked:
            self.host_attribution = {"captured": captures, "booked": booked}

    def _reset_clean_credit(self, *, settled_host_row: bool = False) -> None:
        self._state.consecutive_clean_rounds = 0
        self._clean_window_cycles.clear()
        if settled_host_row or self._host_attempt_round is not None:
            self._state.earned_clean_window = {
                "version": 1,
                "source_hash": self.source_hash,
                "reviewed_repositories": self._state.earned_clean_window["reviewed_repositories"],
                "cycles": [],
            }
            self._state._earned_window_present = True

    def _is_schema_or_incomplete_coverage_finding(self, finding: StateFinding) -> bool:
        """Q2=(iii) receipt rows only: L1 schema-fail or incomplete-coverage findings."""
        if finding.source != "INFRA" or finding.disposition != Disposition.CONFIRMED:
            return False
        if finding.line_range != [0, 0]:
            return False
        for name in ("qodo", "expert", "adversarial"):
            if (
                finding.id == f"l1-{name}-schema-fail"
                and finding.fingerprint == f"schema-fail-{name}"
                and finding.file == "<schema-validation>"
            ):
                return True
            if (
                finding.id == f"l1-{name}-incomplete-coverage"
                and finding.fingerprint == f"incomplete-coverage-{name}"
                and finding.file == "<coverage-guard>"
            ):
                return True
        return False

    def _schema_coverage_credit_preserve(self, fixpoint: _FixpointResult | None) -> bool:
        """Credit-side preserve for schema/coverage RESET without rewriting fixpoint rules.

        When fixpoint returns RESET/CYCLE_RESTART only because of Q2=(iii)
        schema-fail / incomplete-coverage findings, skip `_reset_clean_credit`
        and record clean_credit_action=preserved. Mixed product/acquisition/HOLD/
        falsifier-transport causes keep the wipe + reset action.

        Guards, in order: host receipt mode only (non-receipt runs keep the M6
        reset exactly); RESET/CYCLE_RESTART only; every round phase returned
        (a partial or crashed attempt never preserves); no acquisition marker,
        HOLD fingerprint, or falsifier transport failure; at least one (iii)
        finding; and the counterfactual: the unchanged fixpoint, evaluated with
        the (iii) findings removed, would be CLEAN, or INCOMPLETE only through
        this round's L2 infrastructure error (plan Q7 / section 2.2). A
        recurring sub-threshold P3 beside a schema-fail therefore preserves,
        while a new CONFIRMED, a FIXED->CONFIRMED reversion, P0-P2, or a
        semantic UNCERTAIN finding keeps the reset. C3: the counterfactual also
        removes the UNTRUSTED companions of a single parsed schema-fail
        response (`_schema_fail_companions`); their fingerprints are omitted
        from the preserved row's dispositions. A preserved round leaves
        `_hold_confirmed_fingerprints` untouched, which is safe because the HOLD
        guard already requires it to be empty.
        """
        self._c3_strip_fps = set()
        self._preserve_basis = None
        if not self._host_receipt_active():
            return False
        if fixpoint not in (_FixpointResult.RESET, _FixpointResult.CYCLE_RESTART):
            return False
        if any(value != "returned" for value in self._phase_status.values()):
            return False
        if self._acquisition_markers:
            return False
        if self._hold_confirmed_fingerprints:
            return False
        protocol_ids = {id(finding) for finding in self._falsify_protocol_findings}
        if any(id(finding) not in protocol_ids for finding in self._falsify_failed_findings):
            return False
        schema_coverage = self._schema_coverage_findings()
        if not schema_coverage:
            return False
        companions = self._schema_fail_companions(schema_coverage)
        counterfactual = self._fixpoint_without(schema_coverage + companions)
        # An L2 infra error alone only downgrades CLEAN to INCOMPLETE; it is
        # credit-neutral. A pending falsifier protocol observation is not.
        preserve = counterfactual == _FixpointResult.CLEAN or self._l2_only_incomplete(counterfactual)
        if preserve:
            # The existing persisted preserve proof uses the combined
            # fingerprint view. A CLEAN identity-specific counterfactual
            # does not necessarily validate in that view.
            from .state_preserved import _recurring_confirmed

            excluded = {id(f) for f in schema_coverage + companions}
            history = self._product_history(prior=True)
            previous = history[-1].get("dispositions", {}) if history else {}
            if any(
                not _recurring_confirmed(f.fingerprint, history, previous)
                for f in self._product_findings()
                if id(f) not in excluded and f.disposition is Disposition.CONFIRMED
            ):
                return False

            self._c3_strip_fps = {
                finding.fingerprint
                for finding in companions
                if finding.disposition == Disposition.UNCERTAIN
                and [f for f in self._state.findings if f.fingerprint == finding.fingerprint]
                == [finding]
            }
            self._preserve_basis = {
                "version": 1,
                "causes": sorted({f.fingerprint for f in schema_coverage}),
                "companions": sorted(self._c3_strip_fps),
                "counterfactual": counterfactual.name,
                "recurring": {
                    f.fingerprint: _severity_tier(f)
                    for f in self._product_findings()
                    if id(f) not in excluded
                    and not is_mutation_infra_diagnostic(f)
                    and f.disposition == Disposition.CONFIRMED
                },
                # The loader has no reviewed diff line count. Record the
                # unchanged fixpoint's density/distinct-rule result, not a
                # second implementation of its thresholds.
                "density_passed": True,
            }
        return preserve

    def _schema_coverage_findings(self) -> list[StateFinding]:
        """This round's Q2=(iii) findings: L1 schema-fail and incomplete-coverage."""
        return [
            finding
            for finding in self._product_findings()
            if not is_mutation_infra_diagnostic(finding)
            and self._is_schema_or_incomplete_coverage_finding(finding)
        ]

    def _c3_producer(self):
        """The `_L1Call` both C3 seams require, with no scoped repositories, else None."""
        from .factories import _L1Call

        producer = self.l1_provider
        if type(producer) is not _L1Call or self.reviewed_repositories is not None:
            return None
        return producer

    def _single_schema_failed_reply(
        self, name: str, producer, schema_coverage: list[StateFinding], payloads: int
    ) -> bool:
        """`name` holds its schema-fail finding from exactly one response.

        That response left `payloads` attempted (parsed) payloads and no typed
        excerpt rejection. The per-pass seam of `_schema_fail_companions`
        (one payload) and `_unavailable_audit_is_schema_fail` (none).
        """
        if not any(
            finding.id == f"l1-{name}-schema-fail" and finding.fingerprint == f"schema-fail-{name}"
            for finding in schema_coverage
        ):
            return False
        if self._responses_last_round is None or self._responses_last_round.get(name) != 1:
            return False
        attempted = [
            item
            for item in self._attempted_last_round
            if type(item) is dict and item.get("pass_name") == name
        ]
        if len(attempted) != payloads:
            return False
        return not any(rejection.pass_name == name for rejection in producer.excerpt_rejections)

    def _unavailable_audit_is_schema_fail(self) -> bool:
        """W2-8: every audit-unavailable pass is a single schema-failed reply.

        A reply the audit writer cannot encode (an inadmissible dict) leaves
        no payload to keep and no companion to exclude: its schema-fail
        finding is the whole observation, as for a non-JSON reply, so the
        gate error it raises does not by itself wipe a (iii)-only round. The
        verdict stays FAIL. Fail-closed: an empty set, another producer,
        scoped repositories, or any pass that is not one schema-failed reply
        without a payload keeps the M6 wipe.
        """
        passes = self._unavailable_rejected_passes_last_round
        producer = self._c3_producer()
        if not passes or producer is None:
            return False
        schema_coverage = self._schema_coverage_findings()
        return all(
            self._single_schema_failed_reply(name, producer, schema_coverage, payloads=0)
            for name in passes
        )

    def _schema_fail_companions(self, schema_coverage: list[StateFinding]) -> list[StateFinding]:
        """C3 (narrow): UNTRUSTED companions of a single parsed schema-fail response.

        A pass is companion-eligible only when this round holds its schema-fail
        finding, exactly one attempted (parsed) payload for it, no typed
        excerpt rejection, no unavailable payload, an `_L1Call` producer and
        no scoped repositories. Every check is fail-closed: an ineligible
        companion stays in the counterfactual and its UNCERTAIN resets.
        The producer and per-pass checks are shared with
        `_unavailable_audit_is_schema_fail`.
        """
        producer = self._c3_producer()
        if producer is None:
            return []
        eligible = {
            name
            for name in ("qodo", "expert", "adversarial")
            if self._single_schema_failed_reply(name, producer, schema_coverage, payloads=1)
            and name not in self._unavailable_rejected_passes_last_round
        }
        if not eligible:
            return []
        this_round = {id(finding) for finding in self._phase_findings.get("l1", ())}
        return [
            finding
            for finding in self._product_findings()
            if finding.source == "UNTRUSTED"
            and finding.disposition == Disposition.UNCERTAIN
            and not is_receipt_audit(finding)
            and id(finding) in this_round
            and any(finding.id == f"l1-{name}-untrusted-{finding.fingerprint}" for name in eligible)
        ]

    def _capture_reviewer_responses(self) -> None:
        """Snapshot the producer's response count once per round (C3 rule 2a).

        Only an exact dict of `_PASS_NAMES` keys to non-negative exact ints
        is kept; anything else is None, which leaves every pass ineligible.
        """
        from .state import _PASS_NAMES

        responses = getattr(self.l1_provider, "reviewer_responses", None)
        if type(responses) is not dict or not all(
            type(name) is str and name in _PASS_NAMES and type(count) is int and count >= 0
            for name, count in responses.items()
        ):
            self._responses_last_round = None
            return
        self._responses_last_round = dict(responses)

    def _protocol_stop(self) -> bool:
        """A falsifier protocol observation is pending in this host attempt.

        The protocol cause of an INCOMPLETE fixpoint, read by `_fixpoint_reached`,
        `_l2_only_incomplete` and `_interrupts`. Side-effect-free.
        """
        return bool(self._falsify_protocol_findings) and self._host_attempt_round is not None

    def _l2_infra_observed(self) -> bool:
        """This round's L2 returned an infrastructure error (#114).

        The L2 cause of an INCOMPLETE fixpoint, read by `_fixpoint_reached`,
        `_l2_only_incomplete` and the host row writer, so the fixpoint and the
        row's `l2_infra_error` field agree. In a host attempt it also requires
        that L2 returned, as state.validate_round_history does. Side-effect-free.
        """
        if self._l2_infra_error is None:
            return False
        return self._host_attempt_round is None or self._phase_status["l2"] == "returned"

    def _l2_only_incomplete(self, fixpoint: _FixpointResult) -> bool:
        """INCOMPLETE only because of this round's L2 infrastructure error, not a protocol stop."""
        return (
            fixpoint == _FixpointResult.INCOMPLETE
            and self._l2_infra_observed()
            and not self._protocol_stop()
        )

    def _interrupts(self, fixpoint: _FixpointResult) -> bool:
        """Whether a CLEAN or INCOMPLETE round that cannot prove credit keeps the window.

        For a failed attempt, a refused receipt gate and the survivor breaker;
        callers decide RESET and CYCLE_RESTART themselves. A falsifier protocol
        stop or an acquisition failure interrupts. An INCOMPLETE from an L2
        infrastructure error alone does not: an unrelated mutation failure
        must not keep credit the round itself could not prove (#114).
        """
        protocol = fixpoint == _FixpointResult.INCOMPLETE and self._protocol_stop()
        return protocol or bool(self._acquisition_markers)

    def _unproved_round_action(self, fixpoint: _FixpointResult, preserve: bool) -> str:
        """Credit action for a round the receipt gate refused or the survivor breaker stopped."""
        if fixpoint in (_FixpointResult.CLEAN, _FixpointResult.INCOMPLETE):
            return "interrupted" if self._interrupts(fixpoint) else "unavailable"
        return "preserved" if preserve else "reset"

    def _fixpoint_without(self, excluded: list[StateFinding]) -> _FixpointResult:
        """Evaluate the unchanged fixpoint as if `excluded` had not been observed."""
        excluded_ids = {id(finding) for finding in excluded}
        observed = self._state.findings
        self._state.findings = [f for f in observed if id(f) not in excluded_ids]
        try:
            return self._fixpoint_reached()
        finally:
            self._state.findings = observed

    def _finish_failed_host_attempt(self, primary: BaseException) -> None:
        """Retain the original error while recording only phases actually observed."""
        self._acquisition_receipts = ()
        self._acquisition_authority = None
        try:
            if "l1" in self._phase_findings:
                # P6-1: this attempt's receipt-write errors reach the ledger
                # before any early return (the list is current once L1 ran).
                # fix7 (CR2R2-L1): only the ones this attempt has not logged.
                self._state.infra_errors.extend(
                    error
                    for error in self._last_receipt_write_errors
                    if error not in self._booked_receipt_write_errors
                )
            for name in self._phase_findings:
                self._phase_status[name] = "returned"
            if "l1" in self._phase_findings:
                self._capture_acquisition_markers(self._phase_findings["l1"])
            observed = any(value == "returned" for value in self._phase_status.values())
            rows = [
                row
                for row in self._state.round_history
                if is_host_round(row) and row["round"] == self._state.round
            ]
            demoted = bool(
                rows
                and rows[0]["clean_credit_action"] == "preserved"
                and rows[0]["round"] == self._settled_preserve_round
            )
            if demoted:
                self._demote_settled_preserve(rows[0])
            # fix8 (P12): a demotion always reaches the save below, never this return.
            if not rows or (self._host_attempt_round is None and not observed and not demoted):
                return
            row = rows[0]
            if self._host_attempt_round is None or row["clean_credit_action"] not in (
                "pending",
                "unavailable",
            ):
                self._host_attempt_round = None
                self._state.verdict = Verdict.FAIL
                self._state.converged = False
                self._persist_state()
                return
            if (
                not observed
                and row["clean_credit_action"] == "pending"
                and not isinstance(primary, Exception)
            ):
                row["clean_credit_action"] = "pending"
                self._host_attempt_round = None
                self._state.verdict = Verdict.PENDING
                self._state.converged = False
                self._persist_state()
                return
            self._state.consecutive_clean_rounds = row["clean_rounds_after"]
            unfinished_cycle = self._host_attempt_round + 1
            self._clean_window_cycles = [
                cycle for cycle in self._clean_window_cycles if cycle != unfinished_cycle
            ]
            self._state.earned_clean_window["cycles"] = [
                entry
                for entry in self._state.earned_clean_window["cycles"]
                if entry["cycle"] != unfinished_cycle
            ]
            fixpoint = None
            action = "unavailable"
            if observed:
                findings = self._phase_findings
                if self._attempt_findings is None:
                    merged = self._merge_findings(
                        findings.get("l0", []),
                        findings.get("l1", []),
                        findings.get("l2", []),
                        findings.get("e2e", []),
                        findings.get("coverage", []),
                        findings.get("rulepack", []),
                    )
                    self._state.findings = self._apply_dismissed_stickiness(
                        self._apply_promotion_stickiness(merged)
                    )
                else:
                    self._state.findings = self._attempt_findings
                self._append_round_snapshot(
                    self._state.round,
                    findings.get("l0", []),
                    findings.get("l1", []),
                    findings.get("l2", []),
                    findings.get("e2e", []),
                    findings.get("rulepack", []),
                )
                fixpoint = self._fixpoint_reached()
                if fixpoint in (_FixpointResult.RESET, _FixpointResult.CYCLE_RESTART):
                    self._reset_clean_credit()
                    action = "reset"
                elif self._interrupts(fixpoint):
                    action = "interrupted"
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            self._finish_host_attempt(action, fixpoint)
            self._persist_state()
        except BaseException as secondary:  # noqa: BLE001 - never replace the primary failure
            try:
                error = f"host attempt save failed after {type(primary).__name__}: {secondary}"
                self._state.infra_errors.append(error)
                logging.getLogger("code_forge").warning(error)
            except BaseException:  # noqa: BLE001 - reporting must preserve the primary too
                return

    def _demote_settled_preserve(self, row: dict) -> None:
        """fix7 (CR3R-L1): a failed attempt never keeps a preserved row it settled.

        fix8 scope: only the row this attempt settled (`_settled_preserve_round`),
        for any failure after the settle within the same run(), before the next
        attempt begins, except the mutation-infra breaker's stop after its save
        (W2-10), which clears that round first.
        Rows settled by earlier attempts and earned rows are unchanged, as on main.
        An ESCALATED note naming the preserve is retracted (TD-P6-C3d).
        The row becomes the reset the main path records for the same round:
        credit and the earned window are wiped, the C3 companion fingerprints
        the writer omitted return to `dispositions`. HOLD needs no clearing: the
        preserve predicate already required it empty.
        """
        self._retract_preserved_credit_note()
        row["clean_credit_action"] = "reset"
        row.pop("preserve_basis", None)
        if row.get("fixpoint") == "CYCLE_RESTART":
            # L-B: the log names the action the ledger records. This attempt
            # logged "clean credit preserved"; it now records the restart.
            preserved = _CYCLE_PRESERVED_LOG % row["round"]
            errors = self._state.infra_errors
            if preserved in errors:
                at = len(errors) - 1 - errors[::-1].index(preserved)
                errors[at] = _CYCLE_RESTART_LOG % row["round"]
        row.setdefault("dispositions", {}).update(self._c3_stripped_dispositions)
        self._c3_stripped_dispositions = {}
        self._settled_preserve_round = None
        self._reset_clean_credit(settled_host_row=True)
        row["clean_rounds_after"] = self._state.consecutive_clean_rounds

    def _run_local(self) -> Verdict:
        """LOCAL: loop until fixpoint / HOLD / MAX_TOTAL_ROUNDS.

        STATE-01 / STATE-02 / STATE-04 / STATE-05 / GATE-01b.
        ESCALATED-frozen check at top of each iteration (after HOLD
        resume): if check_escalated_frozen() -> Verdict.ESCALATED.
        """
        # LOCAL resumes cycle counting above the highest cycle on disk,
        # same as CI: a reused receipts directory (old cycles from an
        # earlier run) must not make this run's new receipts collide
        # with, or be masked by, the old ones. Round 0 of this run is
        # the continuation cycle.
        active = self._host_receipt_active()
        if active:
            from .verify import _restore_earned_window, parse_diff_files, read_required_cycles

            diff_text = self._receipt_diff()
            restored = _restore_earned_window(
                self._state,
                self.cwd,
                self.source_hash,
                parse_diff_files(diff_text),
                diff_text=diff_text,
                reviewed_repositories=self.reviewed_repositories,
            )
            if not restored.passed:
                self._state.verdict = Verdict.FAIL
                self._state.converged = False
                error = (
                    f"clean proof unavailable: {restored.reason}; restore the original proof "
                    "and retry, or explicitly archive state and all receipts under ForgeLock "
                    "before a fresh ordinary LOCAL review"
                )
                self._state.infra_errors.append(error)
                logging.getLogger("code_forge").warning(error)
                return Verdict.FAIL
            self._clean_window_cycles = [
                entry["cycle"] for entry in self._state.earned_clean_window["cycles"]
            ]
            self._hold_confirmed_fingerprints = self._confirmed_hold_fingerprints()
        start = self._continuation_round_index()
        self._preflight_mutation_workspace()
        for round_index in range(start, start + self.max_total_rounds):
            self._settled_preserve_round = None
            self._begin_host_attempt(round_index)
            if check_escalated_frozen(self._state):
                self._append_round_snapshot(
                    round_index,
                    l0_findings=[],
                    l1_findings=[],
                    l2_findings=[],
                )
                self._state.verdict = Verdict.ESCALATED
                self._state.converged = False
                self._finish_host_attempt("unavailable", None)
                frozen_fps = [
                    f.fingerprint
                    for f in self._state.findings
                    if (
                        f.disposition == Disposition.CONFIRMED
                        and f.fingerprint in self._state.promoted_fingerprints
                    )
                ]
                preview = ",".join(frozen_fps[:3])
                more = "..." if len(frozen_fps) > 3 else ""
                self._state.infra_errors.append(
                    f"ESCALATED frozen (DISPO-05) fingerprints=[{preview}{more}]"
                )
                self._persist_state()
                return Verdict.ESCALATED
            previous_survivor_rounds = self._state.consecutive_survivor_rounds
            self._state.consecutive_survivor_rounds = 0
            self._state.verdict = Verdict.PENDING
            self._state.converged = False
            self._persist_state()
            self._start_host_execution()
            self._execute_round(round_index)
            if self._mutation_workspace_blocker is not None:
                # #136: a deterministic workspace blocker cannot clear by
                # itself; stop with persisted non-PASS rather than loop.
                self._state.verdict = Verdict.FAIL
                self._state.converged = False
                self._persist_state()
                raise TimeoutBreaker(
                    "stopped: mutation workspace needs manual recovery (not an LLM timeout; "
                    "raising FORGE_LLM_TIMEOUT_S will not help): " + self._mutation_workspace_blocker
                )

            _fp = self._fixpoint_reached()
            _preserve_schema_coverage = self._schema_coverage_credit_preserve(_fp)
            # Receipt acceptance gate: invalid evidence for the round just
            # written fails fast with persisted non-PASS state instead of
            # accumulating clean rounds toward a false PASS.
            gate_errors = self._receipt_gate_round_errors()
            if _preserve_schema_coverage:
                tolerated = {_ATTEMPTED_EVIDENCE_GATE_ERROR}
                if self._unavailable_audit_is_schema_fail():
                    tolerated.add(_AUDIT_UNAVAILABLE_GATE_ERROR)
                # Literal/IO damage, or an unavailable audit payload that is
                # not a schema-failed reply, alongside a (iii) finding is not
                # a (iii)-only round: decide the M6 wipe before anything
                # reports preserved credit.
                _preserve_schema_coverage = not any(err not in tolerated for err in gate_errors)
            if _fp == _FixpointResult.CYCLE_RESTART:
                if not _preserve_schema_coverage:
                    self._reset_clean_credit()
                    self._state.infra_errors.append(_CYCLE_RESTART_LOG % round_index)
                else:
                    self._state.infra_errors.append(_CYCLE_PRESERVED_LOG % round_index)
            elif _fp == _FixpointResult.RESET:
                if not _preserve_schema_coverage:
                    self._reset_clean_credit()

            earned_entry = None
            capacity_gate_error = None
            # A round that would be CLEAN but for its L2 error gets the same
            # receipt acceptance: its evidence must not go unchecked (#114).
            if (
                active
                and (_fp == _FixpointResult.CLEAN or self._l2_only_incomplete(_fp))
                and not gate_errors
            ):
                from .verify import _capture_earned_cycle

                earned_entry, captured = _capture_earned_cycle(
                    self.cwd,
                    self.source_hash,
                    parse_diff_files(diff_text),
                    cycle=round_index + 1,
                    diff_text=diff_text,
                    reviewed_repositories=self.reviewed_repositories,
                )
                captured = self._verify_host_completion(captured)
                if not captured.passed:
                    earned_entry = None
                    # Keep the verification on the error. The text stays the
                    # same; the booking reads the structured result, which a
                    # plain string would drop.
                    error = _ReceiptGateFailure(f"receipt acceptance: {captured.reason}", captured)
                    error.receipt_subtype = None
                    gate_errors.append(error)
                    if self._capacity_incomplete(captured):
                        capacity_gate_error = error
            if gate_errors:
                rejected_evidence = self._pure_evidence_rejections(_fp)
                gate_action = (
                    "evidence_rejected"
                    if rejected_evidence
                    else self._unproved_round_action(_fp, _preserve_schema_coverage)
                )
                self._finish_host_attempt(
                    gate_action,
                    _fp,
                    evidence_rejections=rejected_evidence,
                )
                for err in gate_errors:
                    if err == capacity_gate_error:
                        self._record_receipt_gate_failure(
                            err, diagnostic_kind=FindingDiagnosticKind.CAPACITY_INCOMPLETE
                        )
                    else:
                        self._record_receipt_gate_failure(err)
                self._state.verdict = Verdict.FAIL
                self._state.converged = False
                # The receipt gate returns before the normal round close, so the
                # round's captures and booked receipts would otherwise be lost.
                # Record them here too; the report reads them in memory only.
                self._record_host_attribution()
                self._persist_state()
                return Verdict.FAIL

            mutant_survivors = sum(is_mutation_survivor(f) for f in self._state.findings)
            if mutant_survivors > 0:
                self._state.consecutive_survivor_rounds = previous_survivor_rounds + 1
            else:
                self._state.consecutive_survivor_rounds = 0

            if self._state.consecutive_survivor_rounds >= 3:
                self._state.verdict = Verdict.FAIL
                self._state.converged = False
                self._state.infra_errors.append(
                    "mutation: surviving mutants reported in 3 consecutive rounds"
                )
                self._finish_host_attempt(
                    self._unproved_round_action(_fp, _preserve_schema_coverage), _fp
                )
                self._persist_state()
                return Verdict.FAIL

            _threshold = (
                max(self.clean_round_threshold, read_required_cycles(self.cwd))
                if active
                else self.clean_round_threshold
            )

            if _fp == _FixpointResult.CLEAN and not self._acquisition_markers:
                self._state.consecutive_clean_rounds += 1
                # Track the clean window: rounds whose receipts are
                # clean evidence, scoped to the last `threshold` clean
                # rounds for terminal attestation.
                self._clean_window_cycles.append(round_index + 1)
                if active:
                    self._state.earned_clean_window["cycles"].append(earned_entry)
                else:
                    self._clean_window_cycles = self._clean_window_cycles[-_threshold:]

            # Record the fixpoint with the round it belongs to and
            # persist again. _execute_round already persisted before
            # the fixpoint ran, so without this the file always shows
            # the PREVIOUS round's counter and no reason for the move;
            # anyone reading state.json mid-run or after a kill misreads
            # it (observed 2026-09-05: five rounds on disk at clean=0
            # that were CLEAN/RESET/CLEAN/CLEAN/RESET in memory).
            if active:
                if _fp == _FixpointResult.CLEAN:
                    finish_action = "earned"
                elif _fp == _FixpointResult.INCOMPLETE:
                    finish_action = "interrupted"
                elif _preserve_schema_coverage:
                    finish_action = "preserved"
                else:
                    finish_action = "reset"
                self._finish_host_attempt(finish_action, _fp)
            elif self._state.round_history:
                self._state.round_history[-1]["fixpoint"] = _fp.name
                self._state.round_history[-1]["clean_rounds_after"] = (
                    self._state.consecutive_clean_rounds
                )
            self._persist_state()
            self._check_mutation_infra_can_still_converge()

            if _fp == _FixpointResult.CLEAN and self._state.consecutive_clean_rounds >= _threshold:
                self._finalize_local_terminal()
                return self._state.verdict
            if self._should_enter_hold():
                uncertain_count = sum(
                    1 for f in self.active_findings if f.disposition == Disposition.UNCERTAIN
                )
                self._state.hold_reason = (
                    "%d UNCERTAIN finding(s) awaiting human disposition" % uncertain_count
                )
                self._state.verdict = Verdict.PENDING
                self._write_ledger_rows()
                self._persist_state()
                return Verdict.PENDING

            # CLEAN already counts toward the threshold above. Identical
            # empty maps are how a clean review looks; stalling those
            # would abort a 4-cycle threshold on round 2.
            if _fp != _FixpointResult.CLEAN and self._stalled_on_identical_round():
                self._state.verdict = Verdict.ESCALATED
                self._state.converged = False
                self._append_preserved_credit_note()
                self._state.infra_errors.append(self._stall_reason())
                self._persist_state()
                return Verdict.ESCALATED

        # MAX_TOTAL_ROUNDS exhausted -> STATE-05 diagnosis + ESCALATED
        category = diagnose_non_convergence(self._product_history(), self._state.infra_errors)
        self._state.verdict = Verdict.ESCALATED
        self._state.converged = False
        # After the diagnosis, which reads infra_errors.
        self._append_preserved_credit_note()
        self._state.infra_errors.append(f"ESCALATED category={category}")
        self._persist_state()
        return Verdict.ESCALATED

    def _run_l0_phase(self) -> list[StateFinding]:
        """STATE-08 L0 detect phase. Returns L0 StateFindings (CONFIRMED).

        No file mutations here -- L0 detect only; autofix is separate.
        """
        try:
            source_files = self._executable_source_files()
            execution_errors: list[str] = []
            if self.l0_runner is _default_l0_runner:
                l0_findings, l0_infra = self.l0_runner(
                    self.registry,
                    source_files,
                    cwd=self._source_root(),
                    execution_errors=execution_errors,
                )
            else:
                l0_findings, l0_infra = self.l0_runner(self.registry, source_files)
                # Injected runners keep their existing two-value error contract.
                execution_errors.extend(l0_infra)
            if execution_errors:
                self._l0_failed = True
            self._state.infra_errors.extend(l0_infra)
        except Exception as exc:  # noqa: BLE001
            self._l0_failed = True
            self._state.infra_errors.append(f"L0 runner failed: {exc}")
            l0_findings = []

        # Delta filter: separate new (in-diff) from pre-existing L0 findings.
        # Pre-existing findings go to advisories; only new findings enter
        # the fix loop and verdict.  Non-git mode: no filtering.
        self._preexisting_buf = []
        if self.resolved_review.git_diff is not None and l0_findings:
            from .advisory import AdvisoryFinding
            from .delta import lines_intersect
            from .diff import extract_changed_lines

            changed = extract_changed_lines(
                self.resolved_review.git_diff,
                repo_root=self._source_root(),
            )
            delta: list = []
            for f in l0_findings:
                file_lines = changed.get(f.file)
                if file_lines is not None and lines_intersect(f.line_range, file_lines):
                    delta.append(f)
                else:
                    self._preexisting_buf.append(
                        AdvisoryFinding(
                            id=f"pre-existing-{f.fingerprint}",
                            axis="pre-existing-l0",
                            file=f.file,
                            line_range=f.line_range,
                            description=f.description,
                            attribution=f.source,
                        )
                    )
            l0_findings = delta

        # Danger-score: L0 CONFIRMED StateFinding, causes HOLD on dangerous config fields.
        if self.resolved_review.git_diff is None:
            self._state.infra_errors.append("Danger-score requires a diff -- skipping in non-git mode")
        else:
            try:
                from .taint import danger_score_from_diff

                danger_findings = danger_score_from_diff(
                    self.resolved_review.git_diff,
                )
                l0_findings.extend(danger_findings)
            except Exception as exc:  # noqa: BLE001
                self._state.infra_errors.append(f"Danger-score failed: {exc}")
        return l0_findings

    def _run_l1_phase(self) -> tuple[list[StateFinding], list[dict]]:
        from .factories import _L1Call

        audit_round = None
        if (
            self.invocation_audit is not None
            and type(self.l1_provider) is _L1Call
            and self.l1_provider.supports_invocation_audit
        ):
            audit_round = self.invocation_audit.round(self._state.round)
        from .review_send_admission import admission_lane, capture_admission

        binding = capture_admission()
        pipeline = None
        completed = False
        review_started = False
        try:
            if binding is None:
                return self._run_l1_phase_body(audit_round)
            binding.controller.begin_review()
            review_started = True
            from .review_pipeline import make_pipeline, pipeline_context

            pipeline = make_pipeline(
                self.l1_provider,
                self.falsifier,
                _falsify_worker_limit(self.falsifier),
                self.invocation_audit,
            )
            with admission_lane("review"), pipeline_context(pipeline):
                result = self._run_l1_phase_body(audit_round)
            completed = True
            return result
        except BaseException as primary:  # noqa: BLE001 - main-thread escaping identity
            if binding is not None and review_started:
                binding.controller.cancel()
            if audit_round is not None:
                audit_round.note_escape(primary)
            raise
        finally:
            if pipeline is not None:
                pipeline.close(aborted=not completed)

    def _run_l1_phase_body(self, audit_round=None) -> tuple[list[StateFinding], list[dict]]:
        """STATE-08 L1 detect phase. Runs AFTER L0 autofix in LOCAL mode.

        Both modes invoke L1 per LAYER0-07 (SARIF includes L1 candidates).
        LOCAL L1 sees post-fix code; CI L1 sees raw L0 output (no autofix).

        CLI-08: l1_provider returns (candidates, excerpts, usage, duration_s).
        Usage accumulated to _round_input_tokens/_round_output_tokens for
        cost tracking. Cost written to State after full round (H3 fix).
        """
        self._falsify_protocol_findings = []
        self._falsify_failed_findings = []
        operation = self.l1_provider
        if audit_round is not None:

            def operation():
                return self.l1_provider.call_with_audit(audit_round)

        observed = self._observe_phase("l1", operation)
        if isinstance(observed, L1EvidenceBatch):
            l1_candidates, l1_excerpts, usage, duration = observed[:4]
            context_blocked_ids = self._admit_l1_evidence_batch(observed)
        elif type(observed) is tuple and len(observed) == 4:
            l1_candidates, l1_excerpts, usage, duration = observed
            context_blocked_ids = set()
        else:
            raise TypeError("l1_provider must return a 4-tuple or L1EvidenceBatch")
        pass_usage = getattr(self.l1_provider, "pass_usage", None)
        self._round_pass_usage = None if pass_usage is None else [dict(row) for row in pass_usage]
        # Accumulate round-level token usage (H3: applied after round ends)
        self._round_input_tokens += usage.input_tokens
        self._round_output_tokens += usage.output_tokens
        self._round_cached_tokens += usage.cached_input_tokens
        self._round_duration += duration
        from .l1_adjudication import adjudicate_candidates

        from .review_send_admission import admission_lane, capture_admission
        from .review_pipeline import current_pipeline

        binding = capture_admission()
        pipeline = current_pipeline()
        if pipeline is not None:
            if isinstance(observed, L1EvidenceBatch):
                # An evidence-aware producer must never advertise a plain
                # candidate-prefix capability. Fail closed on a violation.
                pipeline.fatal_observed()
                raise RuntimeError("evidence-aware producer cannot use speculative prefix admission")
        if pipeline is not None:
            pipeline.finish_acquisition()
        if binding is not None:
            binding.controller.finish_review()
        use_pipeline = pipeline is not None and pipeline.prepare(
            l1_candidates, context_blocked_ids=context_blocked_ids
        )
        with admission_lane("falsify"):
            batch = adjudicate_candidates(
                l1_candidates,
                self.falsifier,
                review_diff=self.resolved_review.git_diff,
                cwd=self.cwd,
                workers=1 if use_pipeline else _falsify_workers(len(l1_candidates), self.falsifier),
                audit_round=audit_round,
                protocol_findings=self._falsify_protocol_findings,
                failed_findings=self._falsify_failed_findings,
                infra_errors=self._state.infra_errors,
                verdict_override=pipeline.verdict if use_pipeline else None,
                context_blocked_ids=context_blocked_ids,
            )
        self._check_falsify_can_still_converge(batch.infra_failures)
        self._check_evidence_can_still_converge(batch.evidence_incomplete)
        return (batch.findings, l1_excerpts)

    def _reject_l1_context_record(self, observed: L1EvidenceBatch, reason: str) -> None:
        # Preserve the physical gap, never a disputed association.
        self._state.l1_evidence_gaps = tuple(replace(gap, finding_id=None) for gap in observed.gaps)
        self._state.l1_evidence_record_incomplete = True
        self._state.verdict = Verdict.FAIL
        self._state.converged = False
        if reason not in self._state.infra_errors:
            self._state.infra_errors.append(reason)
        self._persist_state()
        raise ValueError(reason)

    def _admit_l1_evidence_batch(self, observed: L1EvidenceBatch) -> set[str]:
        """Validate a top-level evidence batch and publish its state checkpoint.

        ``L1EvidenceBatch`` is the top-level ``l1_provider`` contract only.
        Grouped sub-providers still return the legacy 4-tuple until factories
        adopts the batch shape; a nested batch must not be silently unpacked.
        """
        try:
            validate_l1_evidence_gaps(observed.gaps)
        except ValueError:
            self._state.l1_evidence_record_incomplete = True
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            self._state.infra_errors.append("invalid host evidence gap collection")
            self._persist_state()
            raise
        self._state.l1_evidence_gaps = observed.gaps
        l1_candidates = observed.candidates
        if observed.gaps:
            # Checkpoint proof loss before any further work. Existing
            # valid siblings remain in the ordinary candidate list.
            self._state.converged = False
            self._state.verdict = Verdict.PENDING
        # A missing required context is different from an unbound slot.
        # Keep the original candidate, but never dispatch it for a normal
        # falsification result. Host records must match one candidate and
        # one persisted gap each, so a sibling cannot inherit its status.
        expected_context_gaps = {
            gap for gap in observed.gaps if gap.reason == "required_context_incomplete"
        }
        blocked = observed.context_blocked
        if type(blocked) is not tuple or any(
            type(item) is not ContextBlockedFinding
            or type(item.finding_id) is not str
            or not item.finding_id
            or type(item.gap) is not L1EvidenceGap
            for item in blocked
        ):
            self._reject_l1_context_record(observed, "invalid host required-context record")
        if (
            len(blocked) != len(expected_context_gaps)
            or {item.gap for item in blocked} != expected_context_gaps
        ):
            self._reject_l1_context_record(observed, "unmatched host required-context gap")
        if blocked and (
            type(l1_candidates) is not list
            or any(not isinstance(f, StateFinding) for f in l1_candidates)
        ):
            self._reject_l1_context_record(observed, "invalid host candidate collection")
        context_blocked_ids: set[str] = set()
        associations: dict[L1EvidenceGap, L1EvidenceGap] = {}
        for item in blocked:
            matches = [f for f in l1_candidates if f.id == item.finding_id]
            if (
                item.finding_id in context_blocked_ids
                or item.gap.finding_id not in (None, item.finding_id)
                or len(matches) != 1
                or matches[0].source != "L1"
            ):
                self._reject_l1_context_record(observed, "unmatched host context-blocked candidate")
            try:
                associations[item.gap] = replace(item.gap, finding_id=item.finding_id)
            except ValueError:
                self._reject_l1_context_record(
                    observed, "invalid host context-blocked candidate identity"
                )
            context_blocked_ids.add(item.finding_id)
            matches[0].disposition = Disposition.UNCERTAIN
            matches[0].error = "host required context incomplete; falsifier not invoked"
        if observed.gaps:
            # Publish the complete validated association in the same
            # checkpoint as the gap, before any sibling can be dispatched.
            self._state.l1_evidence_gaps = tuple(associations.get(gap, gap) for gap in observed.gaps)
            validate_l1_evidence_gaps(self._state.l1_evidence_gaps)
            self._persist_state()
        return context_blocked_ids

    def _check_evidence_can_still_converge(self, downgraded: list[str]) -> None:
        """Stop a run whose reviewers keep omitting bound finding evidence.

        Issue #46. Unlike _check_falsify_can_still_converge, the falsifier
        did adjudicate here; the host rejected the finding's own excerpt.
        """
        if not downgraded:
            self._state.rounds_with_evidence_incomplete = 0
            return
        self._state.rounds_with_evidence_incomplete += 1
        self._state.infra_errors.append(
            "round %d: %d falsifier-CONFIRMED finding(s) lack bound finding-owned "
            "evidence: %s" % (self._state.round, len(downgraded), downgraded)
        )
        if self._state.rounds_with_evidence_incomplete >= 3:
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            self._persist_state()
            raise TimeoutBreaker(
                "%d consecutive rounds where the falsifier CONFIRMED finding(s) "
                "but the host could not bind each finding's own excerpt to the "
                "reviewed source (latest: %d finding(s)). These are probable real "
                "defects with incomplete evidence, not falsifier failures. Inspect "
                "the findings' evidence_downgrade and the reviewer's per-finding "
                "excerpt output before retrying."
                % (self._state.rounds_with_evidence_incomplete, len(downgraded))
            )

    def _classify_l2_infra(self, l2_findings: list[StateFinding]) -> None:
        """#114: type this round's L2 infrastructure error and count it.

        MUTATION_ERROR (source INFRA) is the mutation layer failing, not the
        code: it becomes a MUTATION_INFRA diagnostic. A runner exception has
        no finding; _run_l2_phase records it in _l2_infra_error directly.
        """
        for finding in l2_findings:
            if (
                finding.id == "MUTATION_ERROR"
                and finding.fingerprint == "mutation-evidence-error"
                and finding.source == "INFRA"
            ):
                finding.diagnostic_kind = FindingDiagnosticKind.MUTATION_INFRA
                if self._l2_infra_error is None:
                    self._l2_infra_error = finding.description
        if self._l2_infra_error is None:
            self._state.rounds_with_mutation_infra = 0
        else:
            self._state.rounds_with_mutation_infra += 1

    def _check_mutation_infra_can_still_converge(self) -> None:
        """#114: a mutation infra error that persists ends the run.

        Each such round earns nothing, so a broken mutation layer would
        otherwise spin until the round cap. Consecutive rounds, like the
        falsify and evidence breakers; one recovered round clears it.
        """
        if self._state.rounds_with_mutation_infra < 3:
            return
        self._state.verdict = Verdict.FAIL
        self._state.converged = False
        self._persist_state()
        # W2-10: a deliberate stop after this round's final save is not a failed
        # attempt, so a `preserved` row the round settled stands. Cleared after
        # the save: a failed save still demotes it, as any post-settle failure does.
        self._settled_preserve_round = None
        raise TimeoutBreaker(
            "stopped: mutation infrastructure error in %d consecutive rounds "
            "(not a code finding and not an LLM timeout; raising FORGE_LLM_TIMEOUT_S "
            "will not help). Mutation was never measured, so no round could earn "
            "clean credit. Repair the mutation environment and retry. Latest error: %s"
            % (self._state.rounds_with_mutation_infra, self._l2_infra_error)
        )

    def _check_falsify_can_still_converge(self, infra_failures: list[str]) -> None:
        """Stop a run whose falsifier keeps failing to adjudicate.

        Sibling of _check_l1_can_still_converge, for the other half of
        the round. A falsify without a usable verdict leaves the
        finding UNCERTAIN. A protocol failure interrupts clean credit;
        repeated infrastructure failures still cannot earn a round.

        HOLD does not rescue this either: _should_enter_hold requires
        zero unfixed CONFIRMED, so one real finding open alongside N
        infrastructure-blocked UNCERTAINs never holds.

        Consecutive rounds, not cumulative, matching the L1 guard: a
        backend that fails once and recovers is a transient that the
        retry budget inside llm_invoke already absorbs, and stopping on
        that would be worse than the problem.
        """
        if not infra_failures:
            self._state.rounds_with_falsify_infra = 0
            return
        self._state.rounds_with_falsify_infra += 1
        self._state.infra_errors.append(
            "round %d: falsify could not adjudicate %d "
            "finding(s): %s" % (self._state.round, len(infra_failures), infra_failures)
        )
        if self._state.rounds_with_falsify_infra >= 3:
            # Persist bounded non-PASS before raising, for the same reason
            # the L1 guard does: a circuit breaker must not leave a stale
            # verdict on disk, and the round just counted has to survive
            # or the next invocation reloads a state one short.
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            self._persist_state()
            raise TimeoutBreaker(
                "%d consecutive rounds where the falsifier could not adjudicate "
                "findings (latest: %d finding(s) unadjudicated). "
                "Each unadjudicated finding stays UNCERTAIN and cannot earn "
                "clean credit, so this review cannot converge no "
                "matter how many rounds remain. Check the recorded falsify "
                "errors and repair the response contract or backend before retrying."
                % (self._state.rounds_with_falsify_infra, len(infra_failures))
            )

    def _check_l1_can_still_converge(self, l1_findings: list[StateFinding]) -> None:
        """Stop a run that provably cannot reach a clean round.

        A pass that fails leaves a CONFIRMED INFRA finding, which tiers P2 and
        zeroes consecutive_clean_rounds. Repeat that every round and the
        threshold is unreachable, so the run walks all the way to
        max_total_rounds to learn nothing -- on a slow backend, hours of it.

        TimeoutCircuitBreaker cannot see this, for two separate reasons. It
        only counts timeouts (record_other_error is deliberately a no-op, per
        its own tests), and it counts per PASS, so the one pass that did
        succeed calls record_success and zeroes the counter. A round where
        one of three passes worked looks exactly like a healthy round to it.

        Consecutive rounds, not cumulative: a backend that fails once and
        recovers is a transient the retry logic already handles, and stopping
        on that would be worse than the problem.
        """
        from .state import PassOutcome, derive_pass_outcomes

        outcomes = derive_pass_outcomes(l1_findings)
        failed = {
            name: outcome.value for name, outcome in outcomes.items() if outcome != PassOutcome.COMPLETED
        }
        if not failed:
            self._state.rounds_with_failed_pass = 0
            return
        self._state.rounds_with_failed_pass += 1
        self._state.infra_errors.append(
            "round %d: pass(es) did not complete: %s" % (self._state.round, failed)
        )
        if self._state.rounds_with_failed_pass >= 3:
            # Persist bounded non-PASS before raising: a circuit breaker
            # must not leave a stale PASS (or PENDING) state.json behind
            # when it stops the run.
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            self._persist_state()
            raise TimeoutBreaker(
                "%d consecutive rounds had a pass that did not complete "
                "(latest: %s). Missing completed perspectives prevent new "
                "earned clean cycles, so this review cannot converge while "
                "these failures persist. Fix the backend "
                "or switch to another one rather than waiting."
                % (self._state.rounds_with_failed_pass, failed)
            )

    def _trusted_mutation_globs(self, test_config: dict):
        """#134/#140: globs by the same trusted-config rule as every test.* key."""
        from .mutation import trusted_mutation_globs

        if getattr(self, "_untracked_gate_pin", None) is not None:
            # #167: a pinned untracked gate was already read, digest-checked
            # and parsed; use that block rather than reading the file again.
            from .mutation import _valid_globs

            return (
                _valid_globs(test_config.get("mutation_skip_globs")),
                _valid_globs(test_config.get("mutation_include_globs")),
            )
        notes: list[str] = []
        globs = trusted_mutation_globs(
            config_root=self._test_config_root(),
            source_root=self._source_root(),
            base_sha=self.resolved_review.base_sha,
            config_test=test_config,
            notes=notes,
            allow_untracked=self.mode is not Mode.CI,
        )
        self._state.infra_errors.extend(f"L2: {note}" for note in notes)
        return globs

    def _preflight_mutation_workspace(self) -> None:
        """#138: refuse before round 1 when the native mutation workspace
        holds an orphan container, so no LLM passes are spent on a run whose
        every L2 phase would stop on it. Read-only; deletes nothing."""
        if self.l2_runner is None or not is_native_mutation_runner(
            self.l2_runner,
            source_root=self._source_root(),
        ):
            return
        from ._mutation_workspace import find_orphan_container, orphan_container_message
        from .mutation_dispatch import group_by_adapter

        try:
            files = [str(f) for f in self._executable_source_files()]
        except Exception:  # noqa: BLE001 - the L2 phase reports scope errors itself
            return
        if not group_by_adapter(files).get("python-mutmut"):
            return  # the native workspace is only leased for Python work
        path = find_orphan_container(self._source_root())
        if path is None:
            return
        message = orphan_container_message(path)
        self._state.infra_errors.append("L2: mutation not measured: " + message)
        self._state.verdict = Verdict.FAIL
        self._state.converged = False
        self._persist_state()
        raise TimeoutBreaker(
            "stopped before round 1: mutation workspace needs manual recovery (not an LLM "
            "timeout; raising FORGE_LLM_TIMEOUT_S will not help): " + message
        )

    def _test_config_root(self) -> Path:
        return self.test_config_root if self.test_config_root is not None else self.cwd

    def _load_trusted_gate_config(self) -> dict:
        """#140: gate.yaml for test.* (command, timeouts, env, also_copy,
        mutation limits/globs) from an outside config root or the review
        baseline, never from the tree under review. CI never trusts an
        untracked in-tree gate.yaml."""
        from .gate_check import load_trusted_gate_config

        self._note_gate_yaml_edit()
        if not getattr(self, "_untracked_gate_pinned", False):
            self._pin_untracked_gate()
        self._check_untracked_gate_pin()
        pin = getattr(self, "_untracked_gate_pin", None)
        config = load_trusted_gate_config(
            config_root=self._test_config_root(),
            source_root=self._source_root(),
            base_sha=self.resolved_review.base_sha,
            allow_untracked=self.mode is not Mode.CI,
            expected_sha256=pin[1] if pin is not None else None,  # #167: parse the pinned bytes
        )
        self._check_untracked_gate_pin()
        return config

    def _untracked_gate_path(self) -> Path | None:
        """#143: the in-tree .code-forge/gate.yaml when a LOCAL review uses it
        as-is: config root is the reviewed tree, the file exists, and git has
        it neither in the index nor at the review baseline (or no git)."""
        import subprocess

        from .gate_check import config_root_is_outside_review

        if self.mode is Mode.CI or config_root_is_outside_review(
            self._test_config_root(),
            self._source_root(),
        ):
            return None
        root = Path(self._source_root())
        gate = root / ".code-forge" / "gate.yaml"
        if not gate.is_file():
            return None

        from .git import _git_subprocess_env

        def git(*args):
            try:
                return subprocess.run(
                    ["git", *args],
                    cwd=str(root),
                    capture_output=True,
                    timeout=10,
                    check=False,
                    env=_git_subprocess_env(keep_index=True),
                ).returncode
            except (OSError, subprocess.TimeoutExpired):
                return None

        if not any((d / ".git").exists() for d in (root.resolve(), *root.resolve().parents)):
            return gate  # not a git checkout (no subprocess): the file is used as-is
        listed = git("ls-files", "--error-unmatch", "--", ".code-forge/gate.yaml")
        if listed == 0:
            return None  # tracked: baseline copy or refused, never used as-is
        base = self.resolved_review.base_sha
        if base and git("cat-file", "-e", f"{base}:./.code-forge/gate.yaml") == 0:
            return None  # the baseline copy is used
        return gate

    @staticmethod
    def _gate_digest(path: Path) -> str | None:
        import hashlib

        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None

    def _pin_untracked_gate(self) -> None:
        """#143: on the run's first gate load, pin the digest of an untracked in-tree
        gate.yaml (LOCAL), add a visible note that it is in use, and flag it
        when its content differs from the one seen by the previous review of
        this checkout. The file is outside every reviewed diff, so the agent
        under review could edit it without the edit appearing anywhere."""
        from .advisory import AdvisoryFinding

        self._untracked_gate_pin = None
        self._untracked_gate_pinned = True
        gate = self._untracked_gate_path()
        if gate is None:
            return
        digest = self._gate_digest(gate)
        if digest is None:
            return
        self._untracked_gate_pin = (gate, digest)
        previous = _swap_untracked_gate_record(gate, digest)
        changed = previous is not None and previous != digest
        self._advisories.append(
            AdvisoryFinding(
                id="UNTRACKED_GATE_CHANGED" if changed else "UNTRACKED_GATE_IN_USE",
                axis="config",
                file=".code-forge/gate.yaml",
                description=(
                    f"untracked .code-forge/gate.yaml (sha256 {digest[:12]}) supplies test.* for this "
                    "review; it is in no reviewed diff, so check it was not edited by the change "
                    "under review"
                    + (f" -- CHANGED since the previous review (was {previous[:12]})" if changed else "")
                ),
            )
        )

    def _check_untracked_gate_pin(self) -> None:
        """#143: refuse an untracked gate.yaml whose content changed after the
        review started (e.g. by an agent between rounds).

        #166: the pinned state is re-derived on every check, so a gate that
        becomes "untracked, used as-is" only after the first load (created
        mid-review, or unstaged with ``git rm --cached``) is refused too."""
        from .gate_check import UntrustedGateConfigError

        if not getattr(self, "_untracked_gate_pinned", False):
            return
        pin = getattr(self, "_untracked_gate_pin", None)
        current = self._untracked_gate_path()
        if pin is None:
            if current is not None:
                raise UntrustedGateConfigError(
                    "untracked .code-forge/gate.yaml appeared during this review (it was not "
                    "in use when the review started); refusing it"
                )
            return
        gate, digest = pin
        now = self._gate_digest(current) if current is not None else None
        if now != digest:
            raise UntrustedGateConfigError(
                f"untracked .code-forge/gate.yaml changed during this review (sha256 "
                f"{digest[:12]} at start, now {(now or 'unreadable')[:12]}); refusing it"
            )

    def _trusted_gate_data(self) -> dict:
        """Cached result of :meth:`_resolve_trusted_gate_data` (set by run());
        re-raises a cached ValueError so each caller keeps its fail-open path."""
        cached = getattr(self, "_trusted_gate_cache", None)
        if cached is None:
            cached = self._resolve_trusted_gate_data()
        if isinstance(cached, Exception):
            raise cached
        return cached

    def _resolve_trusted_gate_data(self) -> dict | Exception:
        """#141: raw gate.yaml mapping for review-time switches (ledger,
        rulepacks_blocking, pinned_paths, style_downgrade) from the same
        trusted source as test.*. No trusted gate.yaml (none at the
        baseline, a change-added one, a linked/untracked one in CI) means
        built-in defaults, never the reviewed tree's copy. A malformed
        trusted file raises ValueError for the caller's fail-open path."""
        from .gate_check import (
            OutsideConfigRootRefused,
            UntrustedGateConfigError,
            load_trusted_gate_data,
        )

        self._note_gate_yaml_edit()
        try:
            # #143/#167: an untracked in-tree gate is pinned on its first load
            # and parsed from the pinned bytes, exactly like test.*.
            if not getattr(self, "_untracked_gate_pinned", False):
                self._pin_untracked_gate()
            self._check_untracked_gate_pin()
            pin = getattr(self, "_untracked_gate_pin", None)
            data = load_trusted_gate_data(
                config_root=self._test_config_root(),
                source_root=self._source_root(),
                base_sha=self.resolved_review.base_sha,
                allow_untracked=self.mode is not Mode.CI,
                expected_sha256=pin[1] if pin is not None else None,
            )
            self._check_untracked_gate_pin()
        except OutsideConfigRootRefused as exc:
            # #157: the operator's outside root was refused; CI FAILs on it.
            if self.mode is Mode.CI:
                self._note_trusted_config_refusal(f"trusted gate config refused: {exc}")
            return {}
        except (FileNotFoundError, UntrustedGateConfigError):
            return {}
        except (OSError, ValueError) as exc:
            return exc
        return {k: data[k] for k in _REVIEW_GATE_KEYS if k in data}

    def _note_trusted_config_refusal(self, reason: str) -> None:
        """#157: remember the first CI refusal; _run_ci FAILs with it."""
        if getattr(self, "_trusted_config_refusal", None) is None:
            self._trusted_config_refusal = reason

    def _note_gate_yaml_edit(self) -> None:
        """Advisory (once) when the change touches .code-forge/gate.yaml or the
        .code-forge path itself (symlink/submodule swaps included) while the
        config root is the reviewed tree: those edits are not applied."""
        from .advisory import AdvisoryFinding
        from .gate_check import config_root_is_outside_review

        paths = _diff_paths(self.resolved_review.git_diff or "")
        touched = any(p in (".code-forge", ".code-forge/gate.yaml") for p in paths)
        if (
            not touched
            or config_root_is_outside_review(self._test_config_root(), self._source_root())
            or any(a.id == "GATE_YAML_EDIT_NOT_APPLIED" for a in self._advisories)
        ):
            return
        self._advisories.append(
            AdvisoryFinding(
                id="GATE_YAML_EDIT_NOT_APPLIED",
                axis="config",
                file=".code-forge/gate.yaml",
                description=(
                    "test.*, mutation globs, ledger, rulepacks/rulepacks_blocking, pinned_paths and "
                    "style_downgrade from this change's gate.yaml were not applied (they take effect "
                    "once on the review baseline)"
                ),
            )
        )

    def _l2_snapshot_pre_l2_clean(self) -> bool:
        if self.mode is not Mode.LOCAL:
            return False
        if (
            bool(getattr(self, "_l0_failed", False))
            or bool(getattr(self, "_acquisition_markers", ()))
            or bool(getattr(self, "_falsify_failed_findings", ()))
            or bool(getattr(self, "_last_receipt_write_errors", ()))
            or self._state.rounds_with_falsify_infra > 0
            or self._state.rounds_with_evidence_incomplete > 0
            or self._state.rounds_with_mutation_infra > 0
        ):
            return False
        for phase_name in ("l0", "rulepack", "l1"):
            for f in self._phase_findings.get(phase_name) or ():
                if f.disposition in (Disposition.CONFIRMED, Disposition.UNCERTAIN):
                    return False
        return True

    def _l2_snapshot_prior_round_settled_clean(self, origin_round: int) -> bool:
        rh = self._state.round_history
        if not rh or self._state.consecutive_clean_rounds < 1:
            return False
        for row in reversed(rh):
            if isinstance(row, dict) and row.get("round") == origin_round:
                if row.get("fixpoint") != "CLEAN":
                    return False
                if "clean_credit_action" in row:
                    return row.get("clean_credit_action") == "earned"
                return (
                    not self._host_receipt_active()
                    and isinstance(row.get("clean_rounds_after"), int)
                    and row["clean_rounds_after"] >= 1
                )
        return False

    def _run_l2_phase(self) -> list[StateFinding]:
        """L2 mutation phase. Runs after L1.

        Calls l2_runner with diff-scoped files and baseline test command.
        Returns MUTANT findings (survivors or MUTATION_SKIPPED).
        """
        self._mutation_measurement_eligible = False
        self._mutation_bound_failure = False
        self._l2_infra_error = None
        self._mutation_not_applicable = False
        self._mutation_workspace_blocker = None
        self._mutation_timeout_objects = set()
        from .mutation import skip_index_review_mutation

        if self.l2_runner is skip_index_review_mutation:
            # An INDEX review measures nothing itself: the commit hook's
            # mutation-check owns that evidence. Say so instead of silently
            # reporting a clean L2 over an unmeasured scope.
            progress.emit("mutation: static INDEX review does not measure mutations")
            return []
        snap_before = None
        reuse_active = False
        round_idx = int(
            self._host_attempt_round
            if getattr(self, "_host_attempt_round", None) is not None
            else len(self._state.round_history)
        )
        if self.l2_clean_round_snapshot_reuse:
            from .l2_snapshot_reuse import InRunL2SnapshotCache, capture_l2_snapshot_binding

            if self._l2_snapshot_pre_l2_clean():
                reuse_active = True
                cached = self._l2_snapshot_cache
                has_active_cache = isinstance(
                    cached, InRunL2SnapshotCache
                ) and self._l2_snapshot_prior_round_settled_clean(cached.origin_round)
                if cached is not None and not has_active_cache:
                    self._l2_snapshot_cache = None
                    cached = None
                snap_before = capture_l2_snapshot_binding(self)
                if snap_before is None:
                    # Fail-closed: cannot prove complete input binding -> real run.
                    self._l2_snapshot_cache = None
                elif (
                    isinstance(cached, InRunL2SnapshotCache)
                    and snap_before["snapshot_digest"] == cached.snapshot_digest
                ):
                    self._capture_mutation_review_source()
                    source_ok = mutation_source_guard_matches(
                        self._mutation_source_guard, source_root=self._source_root()
                    )
                    context = mutation_review_context(
                        source_root=self._source_root(),
                        base_sha=self.resolved_review.base_sha,
                        head_sha=self.resolved_review.head_sha,
                        git_diff=self.resolved_review.git_diff,
                    )
                    decoded_hit = (
                        decode_mutation_survivor_details(
                            cached.clone_carrier(),
                            review_context=context,
                            include_timeout_diagnostics=True,
                        )
                        if source_ok and context is not None
                        else None
                    )
                    if decoded_hit is not None and not any(
                        f.id.startswith("mutation-timeout-") for f in decoded_hit
                    ):
                        self._l2_last_materialization = {
                            "reused": True,
                            "materialized_file_count": 0,
                            "materialize_ms": 0.0,
                            "snapshot_digest_prefix": snap_before["snapshot_digest"][:16],
                        }
                        self._l2_snapshot_events.append(
                            {
                                "round": round_idx,
                                "reuse_active": True,
                                "cache_hit": True,
                                "isolated_attempted": False,
                                "isolated_ok": False,
                                "results_parity_ok": True,
                                "child_cleanup_confirmed": True,
                                "fallback_to_host": False,
                                "native_receipt_valid": True,
                                "cache_written": False,
                                "dirs_alive_at_validation": False,
                                "dirs_removed_after_validation": True,
                            }
                        )
                        self._mutation_measurement_eligible = True
                        return decoded_hit
                    # Fail-closed fallback on carrier/source re-verification failure.
                    self._l2_snapshot_cache = None
                else:
                    self._l2_snapshot_cache = None
            else:
                self._l2_snapshot_cache = None
        source_before = False
        if self.mode in (Mode.LOCAL, Mode.CI):
            self._capture_mutation_review_source()
            source_before = mutation_source_guard_matches(
                self._mutation_source_guard, source_root=self._source_root()
            )
        diff_files = [str(f) for f in self._executable_source_files()]

        if not diff_files:
            from .diff import get_changed_files

            diff_text = self.resolved_review.git_diff or ""
            if diff_text.strip() and not get_changed_files(diff_text):
                # A diff with content that parses to no file was never measured;
                # passing here would report a clean run over an empty scope.
                message = "the captured diff could not be parsed into files"
                self._mutation_bound_failure = True
                self._l2_infra_error = message + "; mutation was not measured"
                line = "L2: mutation not measured: " + message
                if line not in self._state.infra_errors:
                    self._state.infra_errors.append(line)
            return []

        # A language with a registered adapter needs the baseline command.
        # Unmapped suffixes still skip without a gate.yaml.
        from .factories import _MissingMutmutRunner
        from .mutation_dispatch import adapter_for_path

        from .mutation import run_mutation, _mutation_outcome

        evidence = {}
        native = is_native_mutation_runner(self.l2_runner, source_root=self._source_root())

        needs_baseline = any(adapter_for_path(f) for f in diff_files)
        baseline_cmd: list[str] = []

        if needs_baseline:
            from .gate_check import (
                UNTRACKED_GATE_NOT_MEASURED,
                BaselineGateInvalid,
                GateNotFound,
                OutsideConfigRootRefused,
                OutsideGateInvalid,
                UntrackedGateRefused,
            )

            try:
                config = self._load_trusted_gate_config()
                baseline_cmd = mutation_config.mutation_test_command(config["test"])
                baseline_timeout = mutation_config.mutation_baseline_timeout(config["test"])
                mutation_timeout = config["test"].get("mutation_timeout_seconds")
                also_copy = config["test"].get("also_copy")
                max_children = config["test"].get("mutation_max_children")
                memory_mb = config["test"].get("mutation_memory_limit_mb")
                memory_limit_bytes = memory_mb * 1024**2 if memory_mb is not None else None
                # #134: never the reviewed tree's own globs.
                skip_globs, include_globs = self._trusted_mutation_globs(config["test"])
            except (GateNotFound, OutsideGateInvalid, BaselineGateInvalid) as exc:  # #191/#199
                if self.mode is Mode.CI:
                    self._mutation_bound_failure = True
                    self._state.infra_errors.append(f"CI: {_gate_ci_reason(exc)}")
                else:
                    self._mutation_bound_failure = native
                    self._state.infra_errors.append(
                        f"L2: gate.yaml missing or test.command not configured: {exc}"
                    )
                return []
            except UntrackedGateRefused:
                # #160: only raised in CI (allow_untracked=False).
                self._mutation_bound_failure = True
                self._state.infra_errors.append(f"CI: {UNTRACKED_GATE_NOT_MEASURED}")
                return []
            except OutsideConfigRootRefused as exc:
                # #157: refused, not missing. CI must FAIL (mutation unmeasured).
                self._mutation_bound_failure = native or self.mode is Mode.CI
                self._state.infra_errors.append(
                    f"L2: mutation not measured -- trusted test config refused: {exc}"
                )
                return []
            except Exception as exc:  # noqa: BLE001
                self._mutation_bound_failure = native
                self._state.infra_errors.append(
                    f"L2: gate.yaml missing or test.command not configured: {exc}"
                )
                return []
        else:
            baseline_timeout = mutation_config.DEFAULT_TEST_TIMEOUT
            mutation_timeout = None
            also_copy = None
            max_children = None
            memory_limit_bytes = None
            skip_globs = include_globs = None

        self._l2_last_materialization = None
        _iso_mat_dir: Path | None = None
        _iso_empty_root: Path | None = None
        _use_bwrap_iso = False
        _materialized_input_mismatch = False
        _iso_attempted = False
        _iso_proc_ok = False
        _iso_results_parity_ok = False
        _iso_cleanup_confirmed = True
        _fallback_to_host = False
        _native_receipt_valid = False
        _cache_written = False
        _dirs_alive_at_validation = False
        if reuse_active and snap_before is not None and needs_baseline and native:
            import shutil as _shutil
            import tempfile as _tempfile
            import time as _time
            from .l2_snapshot_reuse import (
                isolated_mutation_timeout_s,
                materialize_working_subset,
                materialized_worktree_digest,
                run_mutation_isolated_bwrap,
            )

            _admitted = snap_before.get("admitted_paths")
            _iso_mat_dir = Path(_tempfile.mkdtemp(prefix="forge_l2_mat_"))
            _iso_empty_root = Path(_tempfile.mkdtemp(prefix="forge_l2_root_"))
            try:
                if not isinstance(_admitted, list) or not _admitted or not baseline_cmd:
                    raise ValueError("admitted_paths or baseline_cmd missing for isolated L2")
                _t_mat = _time.monotonic()
                _materialized_count = materialize_working_subset(
                    self._source_root(),
                    _admitted,
                    _iso_mat_dir,
                )
                actual = materialized_worktree_digest(_iso_mat_dir, _admitted)
                expected = snap_before["components"].get("worktree_and_test_files_closure")
                _materialized_input_mismatch = actual is None or actual != expected
                self._l2_last_materialization = {
                    "reused": False,
                    "materialized_file_count": _materialized_count,
                    "materialized_input_verified": not _materialized_input_mismatch,
                    "materialize_ms": round((_time.monotonic() - _t_mat) * 1000.0, 2),
                    "snapshot_digest_prefix": snap_before["snapshot_digest"][:16],
                }
                # Reuse outer `native` decision (canonical `run_mutation` or
                # factory `partial(run_mutation, cwd=source_root)`).
                _use_bwrap_iso = not _materialized_input_mismatch
                if _materialized_input_mismatch:
                    self._l2_snapshot_cache = None
            except Exception:  # noqa: BLE001 - fail-closed on materialization error
                self._l2_snapshot_cache = None
                _fallback_to_host = True
                self._l2_last_materialization = {
                    "reused": False,
                    "materialized_file_count": 0,
                    "materialize_ms": 0.0,
                    "error": "materialization_failed",
                }
                _shutil.rmtree(_iso_mat_dir, ignore_errors=True)
                _shutil.rmtree(_iso_empty_root, ignore_errors=True)
                _iso_mat_dir = None
                _iso_empty_root = None
        if needs_baseline:
            progress.emit("mutation: running baseline")
        else:
            progress.emit("mutation: checking applicability")
        proof_kwargs = {"_evidence": evidence} if native else {}
        if native:
            proof_kwargs.update(mutation_skip_globs=skip_globs, mutation_include_globs=include_globs)
        if self.l2_runner is run_mutation:
            proof_kwargs["cwd"] = self._source_root()
        try:
            try:
                _call_kwargs = {
                    "baseline_timeout": baseline_timeout,
                    **({"also_copy": also_copy} if also_copy is not None else {}),
                    **({"timeout": mutation_timeout} if mutation_timeout is not None else {}),
                    **({"max_children": max_children} if max_children is not None else {}),
                    **(
                        {"memory_limit_bytes": memory_limit_bytes}
                        if memory_limit_bytes is not None
                        else {}
                    ),
                    **proof_kwargs,
                }
                if _materialized_input_mismatch:
                    l2_findings = []
                    l2_infra = ["L2: materialized working tree does not match the bound input"]
                elif _use_bwrap_iso and _iso_mat_dir is not None and _iso_empty_root is not None:
                    from .l2_snapshot_reuse import isolated_target_venv

                    _iso_attempted = True
                    _target_venv = isolated_target_venv(baseline_cmd)
                    if _target_venv is None:
                        raise ValueError("isolated Python target disappeared")
                    _forge_venv = Path(sys.prefix)
                    _forge_src = Path(__file__).resolve().parent.parent
                    l2_findings, l2_infra, _bwrap_meta = run_mutation_isolated_bwrap(
                        run_id=f"l2-{snap_before['snapshot_digest'][:12]}",
                        empty_root=_iso_empty_root,
                        workspace_host=_iso_mat_dir,
                        target_venv_dir=_target_venv,
                        forge_venv_dir=_forge_venv,
                        forge_src_dir=_forge_src,
                        diff_files=diff_files,
                        baseline_cmd=baseline_cmd,
                        mutation_kwargs=_call_kwargs,
                        evidence_out=evidence,
                        timeout_s=isolated_mutation_timeout_s(baseline_timeout, mutation_timeout),
                        review_root=self._source_root(),
                        expected_system_binds=snap_before.get("system_runtime_binds"),
                    )
                    _iso_cleanup_confirmed = bool(_bwrap_meta.get("child_cleanup_confirmed", False))
                    _iso_proc_ok = bool(_bwrap_meta.get("isolated_ok", False))
                    _iso_results_parity_ok = bool(_bwrap_meta.get("results_parity_ok", False))
                    if _bwrap_meta.get("output_schema_valid") is False:
                        evidence.clear()

                    if self._l2_last_materialization is not None:
                        self._l2_last_materialization.update(_bwrap_meta)
                    if not _iso_proc_ok:
                        # Isolated execution failed to launch/exit cleanly: only fall back to host
                        # AFTER isolated process & child cleanup is confirmed; never cache fallback.
                        self._l2_snapshot_cache = None
                        evidence.clear()
                        if not _iso_cleanup_confirmed:
                            l2_findings = []
                            l2_infra = [
                                "L2: isolated bwrap children did not confirm exit; refusing host fallback"
                            ]
                        else:
                            _fallback_to_host = True
                            l2_findings, l2_infra = self.l2_runner(
                                diff_files,
                                baseline_cmd,
                                **_call_kwargs,
                            )
                else:
                    if reuse_active and snap_before is not None and needs_baseline and native:
                        _fallback_to_host = True
                    l2_findings, l2_infra = self.l2_runner(
                        diff_files,
                        baseline_cmd,
                        **_call_kwargs,
                    )
                self._state.infra_errors.extend(l2_infra)
                source_after = native and mutation_source_guard_matches(
                    self._mutation_source_guard,
                    source_root=self._source_root(),
                )
                decoded = None
                if native:
                    context = mutation_review_context(
                        source_root=self._source_root(),
                        base_sha=self.resolved_review.base_sha,
                        head_sha=self.resolved_review.head_sha,
                        git_diff=self.resolved_review.git_diff,
                    )
                    carrier = _mutation_outcome(l2_findings, l2_infra, evidence, review_context=context)
                    if source_before and source_after:
                        decoded = decode_mutation_survivor_details(
                            carrier,
                            review_context=context,
                            include_timeout_diagnostics=True,
                        )
                    # Process exit 0 is not measurement success: if independent
                    # `mutmut results --all true` parity failed, revoke native receipt validity.
                    if _iso_attempted and _iso_proc_ok and not _iso_results_parity_ok:
                        decoded = None
                    _native_receipt_valid = decoded is not None
                    if _iso_mat_dir is not None and _iso_empty_root is not None:
                        _dirs_alive_at_validation = _iso_mat_dir.is_dir() and _iso_empty_root.is_dir()
                    # Raw producer notes may precede a late cleanup failure. They
                    # grant no diagnostic authority until the whole carrier passes.
                    l2_findings = [
                        f
                        for f in l2_findings
                        if not (f.source == "MUTANT" and f.id.startswith("mutation-timeout-"))
                    ]
                    if decoded is not None:
                        notes = [f for f in decoded if f.id.startswith("mutation-timeout-")]
                        self._mutation_timeout_objects = {id(f) for f in notes}
                        l2_findings.extend(notes)
                        if (
                            reuse_active
                            and snap_before is not None
                            and _iso_attempted
                            and _iso_proc_ok
                            and _iso_results_parity_ok
                            and _iso_cleanup_confirmed
                            and not _fallback_to_host
                        ):
                            from .l2_snapshot_reuse import (
                                InRunL2SnapshotCache,
                                capture_l2_snapshot_binding,
                            )

                            inv_values = set((carrier.get("inventory") or {}).values())
                            snap_after = None
                            # Only a cacheable measurement needs the expensive
                            # post-run input binding. Ineligible results still
                            # retain their native carrier and diagnostics.
                            if (
                                "timeout" not in inv_values
                                and len(self._mutation_timeout_objects) == 0
                                and carrier.get("status") == "done"
                                and carrier.get("completed_measurement") is True
                                and carrier.get("baseline_passed") is True
                                and not l2_infra
                                and carrier.get("infra_errors") == []
                                and carrier.get("skipped") == []
                                and self._l2_infra_error is None
                                and not self._mutation_bound_failure
                            ):
                                snap_after = capture_l2_snapshot_binding(self)
                            if (
                                snap_after is not None
                                and snap_before["snapshot_digest"] == snap_after["snapshot_digest"]
                            ):
                                self._l2_snapshot_cache = InRunL2SnapshotCache(
                                    origin_round=round_idx,
                                    snapshot_digest=snap_after["snapshot_digest"],
                                    components=dict(snap_after["components"]),
                                    carrier=copy.deepcopy(carrier),
                                )
                                _cache_written = True
                            else:
                                self._l2_snapshot_cache = None
                        else:
                            self._l2_snapshot_cache = None
                    else:
                        self._l2_snapshot_cache = None
                        kind = _clean_mutation_skip_kind(
                            l2_findings,
                            l2_infra,
                            evidence,
                            source_unchanged=_source_guard_state(
                                self.resolved_review.target_kind, source_before, source_after
                            ),
                            diff_paths=self._review_diff_paths(),
                            has_subject_tree=self.resolved_review.subject_tree is not None,
                        )
                        if kind is None:
                            self._mutation_bound_failure = True
                            linked = _symlinked_files(diff_files, self._source_root())
                            orphan = _workspace_orphan_message(evidence, l2_infra)
                            if orphan is not None:
                                # #136: name the orphan and its manual recovery; the
                                # local loop stops after this round instead of
                                # tier-resetting until the round cap.
                                self._mutation_workspace_blocker = orphan
                                message = "L2: mutation not measured: " + orphan
                            elif linked:
                                # #132 P3: fail closed, but name the real cause.
                                prefix = "CI" if self.mode == Mode.CI else "L2"
                                message = (
                                    f"{prefix}: mutation not measured: symlinked files are not measured: "
                                    + ", ".join(linked)
                                )
                            else:
                                skips = ",".join(
                                    sorted(
                                        {
                                            str(f.fingerprint)
                                            for f in l2_findings
                                            if f.fingerprint and f.id == "MUTATION_SKIPPED"
                                        }
                                    )
                                )
                                causes = [str(line)[:120] for line in l2_infra[:2]] or [
                                    str(f.description)[:120]
                                    for f in l2_findings[:1]
                                    if getattr(f, "description", "")
                                ]
                                message = (
                                    "L2: invalid bound mutation measurement "
                                    f"(skips={skips or 'none'}; "
                                    f"detail={'; '.join(causes) or 'none'})"
                                )
                            self._state.infra_errors.append(message)
                            # Only a bound snapshot makes this an invalid isolated
                            # measurement, including preparation failures that fall
                            # back to host. Ordinary unbound host runs and policy
                            # skips keep their existing semantics.
                            if snap_before is not None:
                                self._l2_infra_error = message
                        elif kind == "not-applicable":
                            self._apply_not_applicable_policy(l2_findings, diff_files)
                        elif self.mode == Mode.CI:
                            # User policy (#120/#122, #127): CI must not pass without
                            # mutation evidence. Fail, naming the real cause. LOCAL
                            # keeps the DISMISSED skip; "mutation does not apply"
                            # is a clean skip in both modes.
                            self._mutation_bound_failure = True
                            self._state.infra_errors.append(_ci_skip_reason(kind, l2_findings))
                elif self.mode == Mode.CI and type(self.l2_runner) is _MissingMutmutRunner:
                    # A missing mutation engine is not evidence of anything: the
                    # same applicability policy decides, and it needs a frozen
                    # subject for every exemption.
                    self._apply_not_applicable_policy(l2_findings, diff_files)
                elif self.mode == Mode.CI and any(
                    f.id == "MUTATION_SKIPPED"
                    and f.fingerprint
                    in ("mutation-baseline-timeout", "mutation-flaky", "mutation-host-busy")
                    for f in l2_findings
                ):
                    # #124/#127: the CI baseline policy is runner-independent; a
                    # custom/injected runner's baseline skip carries no evidence either.
                    self._mutation_bound_failure = True
                    fingerprints = {f.fingerprint for f in l2_findings}
                    if "mutation-baseline-timeout" in fingerprints:
                        skip_kind = "baseline-timeout"
                    elif "mutation-host-busy" in fingerprints:
                        skip_kind = "host-busy"
                    else:
                        skip_kind = "baseline-failed"
                    self._state.infra_errors.append(_ci_skip_reason(skip_kind, l2_findings))
                self._mutation_measurement_eligible = native and decoded is not None
                if (
                    native
                    and not self._mutation_measurement_eligible
                    and any(is_mutation_survivor(f) for f in l2_findings)
                ):
                    if not source_before or not mutation_source_guard_matches(
                        self._mutation_source_guard, source_root=self._source_root()
                    ):
                        progress.emit(
                            "mutation: source changed or review capture unavailable; native ruling refused"
                        )
            finally:
                # Delete materialized workspace & empty_root ONLY AFTER results reading,
                # child process termination confirmation, AND native receipt validation.
                import shutil as _shutil_cleanup

                _dirs_removed = True
                if _iso_mat_dir is not None:
                    if _iso_cleanup_confirmed:
                        _shutil_cleanup.rmtree(_iso_mat_dir, ignore_errors=True)
                        _dirs_removed = _dirs_removed and not _iso_mat_dir.exists()
                    else:
                        _dirs_removed = False
                if _iso_empty_root is not None:
                    if _iso_cleanup_confirmed:
                        _shutil_cleanup.rmtree(_iso_empty_root, ignore_errors=True)
                        _dirs_removed = _dirs_removed and not _iso_empty_root.exists()
                    else:
                        _dirs_removed = False
                if self.l2_clean_round_snapshot_reuse:
                    if self._l2_last_materialization is not None:
                        self._l2_last_materialization["dirs_alive_at_validation"] = (
                            _dirs_alive_at_validation
                        )
                        self._l2_last_materialization["dirs_removed_after_validation"] = _dirs_removed
                    self._l2_snapshot_events.append(
                        {
                            "round": round_idx,
                            "reuse_active": reuse_active,
                            "cache_hit": False,
                            "isolated_attempted": _iso_attempted,
                            "isolated_ok": _iso_proc_ok and _iso_results_parity_ok,
                            "isolated_proc_ok": _iso_proc_ok,
                            "results_parity_ok": _iso_results_parity_ok,
                            "child_cleanup_confirmed": _iso_cleanup_confirmed,
                            "fallback_to_host": _fallback_to_host,
                            "native_receipt_valid": _native_receipt_valid,
                            "cache_written": _cache_written,
                            "dirs_alive_at_validation": _dirs_alive_at_validation,
                            "dirs_removed_after_validation": _dirs_removed,
                        }
                    )
            return l2_findings
        except Exception as exc:  # noqa: BLE001
            self._mutation_bound_failure = native
            self._l2_infra_error = f"L2 runner failed: {exc}"
            self._state.infra_errors.append(self._l2_infra_error)
            return []

    def _review_diff_paths(self) -> set[str]:
        """Every path on either side of the reviewed diff (renames, deletions)."""
        return _diff_paths(self.resolved_review.git_diff or "")

    def _apply_not_applicable_policy(self, findings: list, diff_files: list[str]) -> None:
        """#127/#132: decide whether a measured-nothing "does not apply" skip
        is clean. Always leaves a visible infra line naming the files."""
        shown = ", ".join(sorted(diff_files)[:10]) + (" ..." if len(diff_files) > 10 else "")
        subject_tree = self.resolved_review.subject_tree
        root = self._source_root()

        def post_image(rel: str):
            return _tree_entry(root, subject_tree, rel) if subject_tree else None

        def has_path(rel: str) -> bool:
            return _tree_has_path(root, subject_tree, rel) if subject_tree else True

        if self.resolved_review.target_kind != WORKING:
            # A guardless review decides from its frozen subject: the captured
            # diff for scope, the pinned tree for document content. A tree that
            # cannot be produced is not an exemption.
            scope_ok = subject_tree is not None and _guardless_tests_only(self._review_diff_paths())
            docs_ok = subject_tree is not None and _docs_only_files(
                diff_files, root, self._review_diff_paths(), post_image=post_image, has_path=has_path
            )
            clean = scope_ok or docs_ok
            why = (
                "diff is tests-only"
                if scope_ok
                else "docs-only diff"
                if docs_ok
                else "no mutation adapter covers"
            )
        elif linked := _symlinked_files(diff_files, self._source_root()):
            clean, why, shown = False, "symlinked files are not measured", ", ".join(linked)
        elif {f.fingerprint for f in findings} == {"mutation-tests-only"}:
            clean = _default_tests_only(diff_files)
            why = (
                "diff is tests-only"
                if clean
                else "configured skip globs or conftest.py leave nothing to mutate"
            )
        else:
            clean = CI_DOCS_ONLY_MUTATION_SKIP_PASSES and _docs_only_files(
                diff_files,
                self._source_root(),
                self._review_diff_paths(),
            )
            why = "docs-only diff" if clean else "no mutation adapter covers"
        if clean or self.mode != Mode.CI:
            self._mutation_not_applicable = clean
            self._state.infra_errors.append(f"L2: mutation not applicable ({why}): {shown}")
            return
        self._mutation_bound_failure = True
        self._state.infra_errors.append(f"CI: mutation not measured: {why}: {shown}")

    def _run_e2e_phase(self) -> list[StateFinding]:
        """E2e coverage phase. Runs after L2.

        Reads diff_text from the resolved review's canonical diff (captured at
        review setup, same scope as L0/L1). Returns E2E_CHECK findings:
        Layer 1 DISMISSED (advisory), Layer 2 UNCERTAIN (enters HOLD for human
        triage). A failing e2e runner degrades to no findings, never crashes
        the round.

        Non-git mode: no diff is available; records a non-fatal infra signal
        and returns no findings.
        """
        diff_text = self.resolved_review.git_diff
        if diff_text is None:
            self._state.infra_errors.append("e2e: no git diff available (non-git review)")
            return []
        try:
            e2e_findings, e2e_infra = self.e2e_runner(diff_text, self.cwd)
            self._state.infra_errors.extend(e2e_infra)
            return e2e_findings
        except Exception as exc:  # noqa: BLE001
            self._state.infra_errors.append(f"e2e runner failed: {exc}")
            return []

    def _run_coverage_phase(self) -> list[StateFinding]:
        """Per-file review coverage gate. Runs after E2E.

        Flags in-scope files that no review layer examined: no eligible
        L0 input/tool match AND L1 inactive (non-git or stub engine). Git
        deletions require semantic coverage even when a tool pattern matches.
        Prevents
        a silent clean PASS over an effectively unreviewed file. A failing
        coverage computation degrades to no findings, never crashes the
        pipeline (mirrors L2/E2E graceful degradation).
        """
        try:
            from .coverage import (
                build_coverage_findings,
                compute_uncovered_files,
            )

            removed_files: list[str] = []
            uncovered = compute_uncovered_files(
                [str(f) for f in self._source_files()],
                self.registry,
                self.coverage_l1_active,
                self.coverage_exempt_patterns,
            )
            if not self.coverage_l1_active:
                l0_files = set(self._executable_source_files())
                removed_files = [str(f) for f in self._source_files() if f not in l0_files]
                # A matching tool cannot cover an entry excluded from its inputs.
                removed_uncovered = compute_uncovered_files(
                    removed_files,
                    {},
                    False,
                    self.coverage_exempt_patterns,
                )
                gaps = set(uncovered) | set(removed_uncovered)
                uncovered = list(dict.fromkeys(str(f) for f in self._source_files() if str(f) in gaps))
            findings = build_coverage_findings(uncovered)
            for finding in findings:
                if finding.file in removed_files:
                    finding.description = (
                        "This Git-deleted entry has no post-image for L0; L1 "
                        "semantic review did not run. Review the diff with a "
                        "semantic engine or explicitly exempt this path in "
                        ".code-forge/coverage.yaml."
                    )
            return findings
        except Exception as exc:  # noqa: BLE001
            self._state.infra_errors.append(f"coverage runner failed: {exc}")
            return []

    def _receipt_diff(self) -> str | None:
        if self.reviewed_repositories is not None:
            from .receipt_scope import repository_scope

            return repository_scope(self.reviewed_repositories)[0]
        return self.resolved_review.git_diff

    def _receipt_gate_round_errors(self) -> list[str]:
        """Round-level gate: is THIS round's evidence even valid?

        Validates what the producer collected this round against the
        frozen diff (wrong literals, misnumbering), plus any receipt-write
        I/O failure. Full policy (coverage floor, hunk witness,
        completeness, stale-window) is enforced by
        _receipt_gate_terminal_errors at the terminal.
        """
        errors: list[str] = list(self._last_receipt_write_errors)
        if self._state.l1_evidence_record_incomplete:
            errors.append(
                _ReceiptDiagnosticError("incomplete host evidence record", "RECEIPT_INVALID_GATE")
            )
        if self._state.l1_evidence_gaps:
            errors.append(
                _ReceiptDiagnosticError("unresolved host evidence gaps", "RECEIPT_INVALID_GATE")
            )
        if self._attempted_last_round:
            errors.append(
                _ReceiptDiagnosticError(_ATTEMPTED_EVIDENCE_GATE_ERROR, "RECEIPT_INVALID_GATE")
            )
        if self._unavailable_rejected_passes_last_round:
            causes = self._unavailable_rejected_causes_last_round
            subtype = (
                "RECEIPT_SCHEMA"
                if causes
                and set(causes) == self._unavailable_rejected_passes_last_round
                and all(cause == "schema" for cause in causes.values())
                else "RECEIPT_INVALID_GATE"
            )
            errors.append(_ReceiptDiagnosticError(_AUDIT_UNAVAILABLE_GATE_ERROR, subtype))
        diff_text = self._receipt_diff()
        excerpts = self._excerpts_last_round
        if diff_text and excerpts:
            from .verify import validate_excerpts_against_diff

            errors.extend(
                _ReceiptDiagnosticError(error, "RECEIPT_EVIDENCE")
                for error in validate_excerpts_against_diff(diff_text, excerpts, cwd=self.cwd)
            )
        return errors

    def _receipt_gate_terminal_errors(self) -> list[str]:
        """Terminal gate: attest exactly this instance's receipts, full policy.

        Pins run_verify to the last clean window this instance wrote (CI:
        its one cycle; LOCAL: the clean rounds that reached the fixpoint;
        the receipt cycle windows span every run() on one instance), so
        older higher cycles on disk can neither vouch for nor mask the
        current evidence. Rejects: coverage below the 60% floor,
        unwitnessed hunks, non-consecutive/incomplete windows, stale
        fresh-cycle mismatch, and hash/anchors mismatches -- using the
        same verifier the CLI uses.
        """
        errors: list[str] = []
        diff_text = self._receipt_diff()
        if self._host_receipt_active():
            from .verify import parse_diff_files, run_verify

            result = run_verify(
                self.cwd,
                self.source_hash,
                parse_diff_files(diff_text),
                diff_text=diff_text,
                required_cycles=self.clean_round_threshold,
                reviewed_repositories=self.reviewed_repositories,
            )
            result = self._verify_host_completion(result)
            return (
                []
                if result.passed
                else [_ReceiptGateFailure(f"receipt acceptance: {result.reason}", result)]
            )
        if not diff_text:
            # Nothing to verify against (non-git / stub reviews).
            return errors
        window = list(self._clean_window_cycles or self._written_cycles)
        if not window:
            # Nothing was written by this instance (writer I/O failure, non-git
            # review). The round gate already surfaced the write failure
            # as an infra finding; there is no receipt evidence to
            # attest, and reporting "no receipts" here would mask it.
            return errors
        # Fresh-window check: the highest cycle on disk must be this
        # instance's latest written cycle. A valid run writing above the
        # pre-existing max always satisfies this; a run whose own window
        # is NOT the freshest (later cycles from another run, or a stale
        # directory) is rejected.
        try:
            from .verify import _load_receipts

            receipts = _load_receipts(self.cwd / ".code-forge" / "receipts")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"receipts unreadable on disk: {exc}")
            return errors
        max_disk = max((r["cycle"] for r in receipts), default=0)
        if max_disk != max(window):
            errors.append(
                "receipt window stale: disk holds cycle %d, this run "
                "wrote up to %d" % (max_disk, max(window))
            )
            return errors
        from .verify import parse_diff_files, run_verify

        # Trusted-setup exemption, never an output-based one: the machine
        # already knows whether L1 genuinely ran (engine != stub AND a
        # git diff exist; computed at cli.py:3889 and forwarded as
        # coverage_l1_active). When L1 did not run there is no evidence
        # to attest and nothing to witness. A REAL L1 provider that
        # returned empty evidence keeps coverage_l1_active=True and goes
        # through run_verify below, which rejects the unwitnessed hunks
        # -- evidence loss is not exempted, stub setup is.
        if not self.coverage_l1_active:
            return errors

        # CI attests its single cycle; LOCAL attests its clean window.
        # respect_floor=False: the machine computed its own run policy;
        # re-raising by the repo floor would break CI on a 3-cycle repo.
        vr = run_verify(
            self.cwd,
            self.source_hash,
            parse_diff_files(diff_text),
            diff_text=diff_text,
            required_cycles=1,
            cycles=window,
            respect_floor=False,
            reviewed_repositories=self.reviewed_repositories,
            require_convergence=self.mode != Mode.CI,
        )
        vr = self._verify_host_completion(vr)
        if not vr.passed:
            errors.append(_ReceiptGateFailure(f"receipt acceptance: {vr.reason}", vr))
        return errors

    def _downgrade_one_line_slips(
        self,
        findings: list[StateFinding],
        excerpts: list[dict],
    ) -> tuple[list[StateFinding], list[dict]]:
        """Record source-proven metadata damage as UNTRUSTED audit data.

        The private name remains for existing callers. Classification uses
        typed evidence, while the original quote and product findings stay.
        """
        diff_text = self._receipt_diff()
        if not diff_text or not excerpts:
            return findings, excerpts
        from .verify import (
            ExcerptStatus,
            _diff_validation_context,
            assess_excerpt_evidence,
        )

        post_image, hunk_map, exempt_files = _diff_validation_context(diff_text, cwd=self.cwd)
        extra: list[StateFinding] = []
        for exc in excerpts:
            assessment = assess_excerpt_evidence(exc, hunk_map, post_image, exempt_files)
            if assessment.status is ExcerptStatus.UNTRUSTED:
                err = assessment.diagnostic or "untrusted excerpt metadata"
                digest = hashlib.sha256(err.encode("utf-8")).hexdigest()[:12]
                fp = f"receipt-{digest}"
                extra.append(
                    StateFinding(
                        id="RECEIPT_UNTRUSTED",
                        fingerprint=fp,
                        source="UNTRUSTED",
                        disposition=Disposition.UNCERTAIN,
                        file=str(exc.get("file") or "<receipt-evidence>"),
                        line_range=[
                            int(exc["start_line"]) if isinstance(exc.get("start_line"), int) else 0,
                            int(exc["end_line"]) if isinstance(exc.get("end_line"), int) else 0,
                        ],
                        description=err,
                    )
                )
        if extra:
            findings = list(findings) + extra
        return findings, excerpts

    def _verify_host_completion(self, result):
        """Compare verified bytes with this round's actual published outcomes."""
        from .verify import VerifyFailureKind, VerifyResult

        if type(result) is not VerifyResult:
            return result
        if (
            not result.passed
            and result.failure_kind is not VerifyFailureKind.INCOMPLETE_PASS
            and not result.unresolved_findings
        ):
            return result
        cycle = self._state.round + 1
        expected = {}
        observed = {}
        valid_statuses = {outcome.value for outcome in PassOutcome}
        for snapshot, target in (
            (self._written_pass_outcomes, expected),
            (result.completion_statuses, observed),
        ):
            malformed = type(snapshot) is not tuple
            seen = set()
            if not malformed:
                for row in snapshot:
                    if not (
                        type(row) is tuple
                        and len(row) == 3
                        and type(row[0]) is int
                        and row[0] > 0
                        and type(row[1]) is int
                        and row[1] in (1, 2, 3)
                        and (
                            (target is observed and row[2] is None)
                            or (type(row[2]) is str and row[2] in valid_statuses)
                        )
                        and (row[0], row[1]) not in seen
                    ):
                        malformed = True
                        break
                    seen.add((row[0], row[1]))
                    if row[0] == cycle:
                        target[row[1]] = row[2]
            if malformed:
                return VerifyResult(
                    False, "current host completion snapshot invalid", 8, min(result.checks_passed, 7)
                )
        acquired = self._current_acquisition()
        if self._acquisition_authority is not None and acquired is None:
            return VerifyResult(
                False, "current host acquisition snapshot invalid", 8, min(result.checks_passed, 7)
            )
        if acquired is not None:
            for number, outcome in enumerate(acquired.outcomes, 1):
                if outcome is not PassOutcome.COMPLETED:
                    expected[number] = outcome.value
        if set(expected) != {1, 2, 3} or set(observed) != {1, 2, 3}:
            if self._acquisition_markers:
                return VerifyResult(
                    False,
                    "current host completion snapshot unavailable",
                    8,
                    min(result.checks_passed, 7),
                )
            return result
        for number in (1, 2, 3):
            if observed[number] == expected[number]:
                continue
            if (
                observed[number] is None
                and expected[number] == "completed"
                and not self._acquisition_markers
            ):
                continue  # public legacy omission without actual host failure
            return VerifyResult(
                False,
                f"receipt completion contradicts actual host outcome: c{cycle}p{number} expected {expected[number]}",
                8,
                min(result.checks_passed, 7),
            )
        return result

    def _capacity_incomplete(self, result) -> bool:
        """Bind verified missing perspectives to fresh host capacity objects."""
        from .verify import VerifyResult

        if (
            type(result) is not VerifyResult
            or result.passed
            or result.failure_kind is not None
            or result.checks_run != 8
            or result.checks_passed not in (6, 7)
            or type(result.incomplete_passes) is not tuple
            or not result.incomplete_passes
            or any(
                type(number) is not int or number not in (1, 2, 3) for number in result.incomplete_passes
            )
        ):
            return False
        acquired = self._current_acquisition()
        if acquired is None or not acquired.facts:
            return False
        if self._verify_host_completion(result) is not result:
            return False
        for snapshot in (self._acquisition_receipts, result.unresolved_findings):
            if (
                type(snapshot) is not tuple
                or not snapshot
                or any(
                    type(row) is not tuple
                    or len(row) != 4
                    or type(row[0]) is not int
                    or row[0] != self._state.round + 1
                    or type(row[1]) is not int
                    or row[1] not in (1, 2, 3)
                    or type(row[2]) is not str
                    or row[2] != self.source_hash
                    or type(row[3]) is not str
                    for row in snapshot
                )
            ):
                return False
        if sorted(self._acquisition_receipts) != sorted(result.unresolved_findings):
            return False
        for number in result.incomplete_passes:
            facts = [fact for fact in acquired.facts if fact.number == number]
            if (
                not facts
                or not any(fact.emitted for fact in facts)
                or acquired.outcomes[number - 1] is not PassOutcome.ERROR
                or not all(fact.capacity and fact.outcome is PassOutcome.ERROR for fact in facts)
            ):
                return False
        return True

    def _capture_evidence_rejections(self, candidates: list[StateFinding]) -> None:
        """Freeze the real invocation before falsification or caller hooks."""
        from .factories import _L1Call

        self._rejection_authority = None
        if type(self.l1_provider) is not _L1Call or candidates:
            return
        producer = self.l1_provider
        self._rejection_authority = _RejectionSnapshot(
            producer,
            producer.excerpt_invocation,
            self._state.round + 1,
            self.source_hash,
            producer.excerpt_rejections,
            producer.attempted_excerpts,
        )

    def _current_evidence_rejections(self) -> _RejectionSnapshot | None:
        from .factories import _ExcerptRejection, _L1Call, _admissible_raw_value
        from .state import _PASS_NAMES

        snapshot = self._rejection_authority
        producer = self.l1_provider
        if (
            type(snapshot) is not _RejectionSnapshot
            or type(producer) is not _L1Call
            or snapshot.producer is not producer
            or snapshot.token is not producer.excerpt_invocation
            or snapshot.cycle != self._state.round + 1
            or snapshot.source_hash != self.source_hash
            or self.reviewed_repositories is not None
            or type(snapshot.observations) is not tuple
            or not snapshot.observations
            or snapshot.observations is not producer.excerpt_rejections
            or type(snapshot.attempts) is not list
            or snapshot.attempts is not producer.attempted_excerpts
            or len(snapshot.attempts) != len(snapshot.observations)
            or producer.acquisition_failures
            or producer.raw_observations
            or producer.unavailable_rejected_passes
        ):
            return None
        diff_text = self._receipt_diff()
        for observation, attempt in zip(snapshot.observations, snapshot.attempts, strict=True):
            if (
                type(observation) is not _ExcerptRejection
                or observation.owner_token is not snapshot.token
                or type(attempt) is not dict
                or observation.original is not attempt
                or observation.pass_name not in _PASS_NAMES
                or attempt.get("pass_name") != observation.pass_name
                or observation.diff_text != diff_text
                or attempt.get("findings") != []
                or not _admissible_raw_value(attempt)
                or json.dumps(attempt, sort_keys=True, separators=(",", ":")) != observation.payload_json
            ):
                return None
        return snapshot

    def _bind_evidence_rejections(self) -> None:
        """Bind typed observations only to the actual successful writer output."""
        from .receipt import _attempted_artifact_path
        from .state import _PASS_NAMES
        from .verify import _validate_evidence_rejection

        snapshot = self._current_evidence_rejections()
        if (
            snapshot is None
            or self._raw_observations_last_round
            or self._unavailable_rejected_passes_last_round
            or len(self._attempted_last_round) != len(snapshot.attempts)
            or any(
                a is not b for a, b in zip(self._attempted_last_round, snapshot.attempts, strict=True)
            )
        ):
            return
        roles = {observation.pass_name for observation in snapshot.observations}
        expected = tuple(
            (snapshot.cycle, number, "incomplete" if role in roles else "completed")
            for number, role in enumerate(_PASS_NAMES, 1)
        )
        if self._written_pass_outcomes != expected:
            return
        directory = self.cwd / ".code-forge" / "receipts"
        try:
            entries = []
            for index, observation in enumerate(snapshot.observations):
                raw = _attempted_artifact_path(
                    directory, snapshot.cycle, observation.pass_name, index
                ).read_bytes()
                audit = json.loads(raw)
                if (
                    json.dumps(audit["payload"], sort_keys=True, separators=(",", ":"))
                    != observation.payload_json
                ):
                    return
                entries.append((observation.pass_name, index, hashlib.sha256(raw).hexdigest()))
            row = self._rejection_row(entries)
            if not _validate_evidence_rejection(
                self.cwd, self.source_hash, self._receipt_diff(), row
            ).passed:
                return
            digests = tuple(
                (
                    number,
                    hashlib.sha256(
                        (directory / f"receipt-c{snapshot.cycle}p{number}.json").read_bytes()
                    ).hexdigest(),
                )
                for number in (1, 2, 3)
            )
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return
        self._rejected_evidence_entries = tuple(entries)
        self._rejection_receipt_digests = digests
        self._rejection_written_outcomes = self._written_pass_outcomes

    def _rejection_row(self, entries) -> dict:
        return {
            "round": self._state.round,
            "source_hash": self.source_hash,
            "reviewed_repositories": self.reviewed_repositories,
            "dispositions": {},
            "evidence_rejections": [
                {"pass_name": role, "attempt_index": index, "artifact_sha256": digest}
                for role, index, digest in entries
            ],
        }

    def _pure_evidence_rejections(self, fixpoint: _FixpointResult) -> list[dict] | None:
        from .verify import _validate_evidence_rejection

        snapshot = self._current_evidence_rejections()
        if (
            self.mode != Mode.LOCAL
            or fixpoint is not _FixpointResult.CLEAN
            or snapshot is None
            or not self._rejected_evidence_entries
            or len(self._rejection_receipt_digests) != 3
            or self._written_pass_outcomes != self._rejection_written_outcomes
            or len(self._attempted_last_round) != len(snapshot.attempts)
            or any(
                a is not b for a, b in zip(self._attempted_last_round, snapshot.attempts, strict=True)
            )
            or self._state.findings
            or self._state.l1_evidence_gaps
            or self._state.l1_evidence_record_incomplete
            or self._acquisition_markers
            or self._falsify_protocol_findings
            or self._falsify_failed_findings
            or self._last_receipt_write_errors
            or self._raw_observations_last_round
            or self._unavailable_rejected_passes_last_round
            or self._attempt_snapshot is None
            or self._attempt_snapshot.get("dispositions") != {}
            or any(value != "returned" for value in self._phase_status.values())
        ):
            return None
        directory = self.cwd / ".code-forge" / "receipts"
        try:
            if any(
                hashlib.sha256(
                    (directory / f"receipt-c{self._state.round + 1}p{number}.json").read_bytes()
                ).hexdigest()
                != digest
                for number, digest in self._rejection_receipt_digests
            ):
                return None
        except OSError:
            return None
        row = self._rejection_row(self._rejected_evidence_entries)
        if not _validate_evidence_rejection(
            self.cwd, self.source_hash, self._receipt_diff(), row
        ).passed:
            return None
        return row["evidence_rejections"]

    def _current_acquisition(self) -> _AcquisitionSnapshot | None:
        """Validate current membership without rereading mutable eligibility."""
        from .factories import _L1Call

        snapshot = self._acquisition_authority
        if (
            type(snapshot) is not _AcquisitionSnapshot
            or type(self.l1_provider) is not _L1Call
            or snapshot.producer is not self.l1_provider
            or type(snapshot.cycle) is not int
            or snapshot.cycle != self._state.round + 1
            or type(snapshot.source_hash) is not str
            or snapshot.source_hash != self.source_hash
            or type(snapshot.facts) is not tuple
            or type(snapshot.outcomes) is not tuple
            or len(snapshot.outcomes) != 3
            or any(type(outcome) is not PassOutcome for outcome in snapshot.outcomes)
            or type(snapshot.markers) is not tuple
        ):
            return None
        if any(
            type(fact) is not _AcquisitionFact
            or type(fact.original) is not StateFinding
            or type(fact.number) is not int
            or fact.number not in (1, 2, 3)
            or type(fact.outcome) is not PassOutcome
            or type(fact.capacity) is not bool
            or type(fact.emitted) is not bool
            for fact in snapshot.facts
        ):
            return None
        originals = self.l1_provider.acquisition_failures
        if (
            type(originals) is not list
            or type(self._acquisition_markers) is not list
            or sorted(map(id, originals)) != sorted(id(fact.original) for fact in snapshot.facts)
            or sorted(map(id, self._acquisition_markers)) != sorted(map(id, snapshot.markers))
        ):
            return None
        return snapshot

    def _capture_acquisition_receipts(self) -> None:
        """Freeze all acquired facts and emitted receipts before downstream mutation."""
        from .basis import derive_basis
        from .receipt_provenance import receipt_finding_provenance
        from .factories import _L1Call
        from .state import _PASS_NAMES

        self._acquisition_receipts = ()
        self._acquisition_authority = None
        if type(self.l1_provider) is not _L1Call:
            return
        originals = self.l1_provider.acquisition_failures
        if type(originals) is not list:
            return
        cycle = self._state.round + 1
        facts = []
        for original in originals:
            number = next(
                (
                    index
                    for index, role in enumerate(_PASS_NAMES, 1)
                    if original.id in (f"l1-{role}-invoke-fail", f"l1-{role}-spawn-fail")
                ),
                0,
            )
            outcomes = derive_pass_outcomes([original])
            facts.append(
                _AcquisitionFact(
                    original,
                    number,
                    outcomes[_PASS_NAMES[number - 1]] if number else PassOutcome.COMPLETED,
                    is_provider_capacity(original),
                    any(original is marker for marker in self._acquisition_markers),
                )
            )
        outcomes = derive_pass_outcomes(originals)
        snapshot = _AcquisitionSnapshot(
            self.l1_provider,
            cycle,
            self.source_hash,
            tuple(facts),
            tuple(outcomes[role] for role in _PASS_NAMES),
            tuple(self._acquisition_markers),
        )
        entries = []
        for finding in self._acquisition_markers:
            if not any(finding is original for original in originals):
                continue
            number = next(
                index
                for index, role in enumerate(_PASS_NAMES, 1)
                if finding.id.startswith(f"l1-{role}-")
            )
            entry = {
                **receipt_finding_provenance(finding),
                "file": finding.file,
                "line": finding.line_range[0] if finding.line_range else 0,
                "description": finding.description,
                "disposition": finding.disposition.value,
                "basis": derive_basis(finding, convergence_rounds=cycle).to_dict(),
            }
            entries.append(
                (
                    cycle,
                    number,
                    self.source_hash,
                    json.dumps(entry, sort_keys=True, separators=(",", ":")),
                )
            )
        self._acquisition_receipts = tuple(entries)
        self._acquisition_authority = snapshot

    def _record_receipt_gate_failure(
        self, error: str, *, diagnostic_kind: FindingDiagnosticKind | None = None
    ) -> None:
        """Persist a deterministic CONFIRMED finding for invalid evidence.

        The receipt gate returns before fixpoint accounting, preserving
        already-earned clean rounds while failing this attempt. Persist the
        diagnostic so state agrees with the returned verdict. Stable message
        hashes deduplicate repeated failures.
        """
        import hashlib

        fp = "receipt-{}".format(hashlib.sha256(error.encode("utf-8")).hexdigest()[:12])
        if any(f.fingerprint == fp for f in self._state.findings):
            return
        # Bind the summary to structured evidence from this round. The
        # legacy view still only excludes a pure single-interruption receipt.
        from .host_attributed_view import captured_interrupt_matches, has_independent_receipt_evidence
        from .state import _PASS_NAMES

        verification = getattr(error, "verification", None)
        incomplete = getattr(verification, "incomplete_passes", ())
        statuses = getattr(verification, "completion_statuses", ())
        captures = getattr(self.l1_provider, "host_captures", []) or []
        unfinished = [
            row
            for row in statuses
            if type(row) is tuple and len(row) == 3 and row[2] not in (None, "completed")
        ]
        cycle = self._state.round + 1

        def uniquely_matched(row):
            row_cycle, number, status = row
            if row_cycle != cycle or not 1 <= number <= len(_PASS_NAMES):
                return False
            wanted = "invoke-fail-%s" % _PASS_NAMES[number - 1]
            return (
                sum(
                    type(capture) is dict
                    and capture.get("fingerprint") == wanted
                    and captured_interrupt_matches(capture, status)
                    for capture in captures
                )
                == 1
            )

        numbers = [row[1] for row in unfinished]
        if (
            type(error) is _ReceiptGateFailure
            and type(incomplete) is tuple
            and unfinished
            and all(type(number) is int for number in (*numbers, *incomplete))
            and len(set(numbers)) == len(numbers)
            and sorted(numbers) == sorted(incomplete)
            and all(uniquely_matched(row) for row in unfinished)
        ):
            rows = getattr(verification, "unresolved_findings", ())
            captured = getattr(self, "_acquisition_receipts", ())
            legacy_eligible = len(numbers) == 1
            pure = False
            if (
                legacy_eligible
                and type(rows) is tuple
                and type(captured) is tuple
                and len(captured) == 1
            ):
                try:
                    pure = sorted(rows) == sorted(captured)
                except TypeError:
                    pass
            independent = not pure and has_independent_receipt_evidence(
                rows, captured, cycle=cycle, diff_hash=self.source_hash, pass_numbers=numbers
            )
            if legacy_eligible or independent:
                self._receipts_booked_this_round.append(
                    {
                        "fingerprint": fp,
                        "description": str(error),
                        "pure": pure,
                        "independent_evidence": independent,
                    }
                )
        self._state.findings.append(
            StateFinding(
                id="RECEIPT_INVALID",
                fingerprint=fp,
                source="INFRA",
                disposition=Disposition.CONFIRMED,
                file="<receipt-evidence>",
                line_range=[0, 0],
                description=str(error),
                diagnostic_kind=diagnostic_kind,
                receipt_subtype=(
                    # An error that sets its own subtype wins. LOCAL wraps the
                    # result only to carry it and pins this to None, matching
                    # the string it used to persist.
                    error.receipt_subtype
                    if type(error) is _ReceiptGateFailure and hasattr(error, "receipt_subtype")
                    else error.verification.receipt_subtype
                    if type(error) is _ReceiptGateFailure
                    else error.receipt_subtype
                    if type(error) is _ReceiptDiagnosticError
                    else None
                ),
            )
        )
        self._state.infra_errors.append(f"receipt: {error}")
        if error in self._last_receipt_write_errors:
            self._booked_receipt_write_errors.append(error)

    def _publish_l1_receipts(
        self,
        round_index: int,
        l1_findings: list[StateFinding],
        l1_excerpts: list[dict],
        *,
        exec_evidence: dict | str | None,
    ) -> None:
        """Publish acquired evidence without advancing the round."""
        from .receipt import write_receipts
        from .verify import parse_diff_files

        diff_text = self._receipt_diff()
        diff_files = parse_diff_files(diff_text) if diff_text else None
        failed_ids = {id(finding) for finding in self._falsify_failed_findings}
        # The writer derives basis from source. Publish a copy of each failed
        # falsification as unverified evidence without changing canonical state.
        receipt_findings = [
            replace(
                finding,
                source="INFRA",
                disposition=Disposition.UNCERTAIN,
                description=f"{finding.description} ({finding.error})",
            )
            if id(finding) in failed_ids
            else finding
            for finding in l1_findings
        ]
        try:
            written = write_receipts(
                receipts_dir=self.cwd / ".code-forge" / "receipts",
                round_index=round_index,
                l1_findings=receipt_findings,
                diff_sha256=self.source_hash,
                source_files=list(self._source_files()),
                cwd=self.cwd,
                diff_files=diff_files,
                diff_text=diff_text,
                reviewer_excerpts=l1_excerpts,
                manifest=self._state.env_manifest,
                exec_evidence=exec_evidence,
                attempted_excerpts=self._attempted_last_round,
                raw_observations=self._raw_observations_last_round,
                correction_observations=self._correction_observations_last_round,
                pending_raw_responses=self._pending_raw_responses_last_round,
                reviewed_repositories=self.reviewed_repositories,
                unavailable_rejected_passes=self._unavailable_rejected_passes_last_round,
                unavailable_rejected_causes=self._unavailable_rejected_causes_last_round,
            )
            self._written_cycles.append(round_index + 1)
            # This boundary precedes post_round_hook. Retain only just-written
            # outcomes, never a prior state/receipt cache or model attributes.
            self._written_pass_outcomes = ()
            try:
                directory = self.cwd / ".code-forge" / "receipts"
                paths = [directory / f"receipt-c{round_index + 1}p{number}.json" for number in (1, 2, 3)]
                if (
                    type(written) is list
                    and len(written) == 3
                    and all(type(path) is type(directory) for path in written)
                    and set(written) == set(paths)
                ):
                    statuses, report_rows = [], []
                    bound_receipts = (
                        {} if getattr(self.l1_provider, "supplement_origin", None) is not None else None
                    )
                    for number, path in enumerate(paths, 1):
                        if bound_receipts is None:
                            receipt = json.loads(path.read_text(encoding="utf-8"))
                        else:
                            raw = path.read_bytes()
                            receipt = json.loads(raw.decode("utf-8"))
                            bound_receipts[str(number)] = hashlib.sha256(raw).hexdigest()
                        if (
                            type(receipt) is not dict
                            or type(receipt.get("pass_status")) is not str
                            or receipt["pass_status"] not in {outcome.value for outcome in PassOutcome}
                        ):
                            raise ValueError("writer completion snapshot invalid")
                        statuses.append((round_index + 1, number, receipt["pass_status"]))
                        if self.capture_report_state:
                            report_rows.append(receipt)
                    self._written_pass_outcomes = tuple(statuses)
                    self._bind_evidence_rejections()
                    if self.capture_report_state:
                        from .review_recovery import capture_l1_receipts

                        self.report_l1_receipts = capture_l1_receipts(
                            round_index + 1, self.source_hash, report_rows
                        )
                        if self.report_l1_receipts is not None and bound_receipts is not None:
                            self.report_l1_receipts = replace(
                                self.report_l1_receipts, receipt_digests=bound_receipts
                            )
            except (ValueError, OSError, RecursionError):
                self._written_pass_outcomes = ()

        except OSError as exc:
            # A receipt-write failure must persist non-PASS state instead
            # of crashing and leaving a stale PASS (or no) state.json.
            self._last_receipt_write_errors = [f"receipt write failed: {exc}"]

    def _execute_round(self, round_index: int) -> None:
        """STATE-08: both modes run L0 + L1 + L2 + E2E each round.

        Difference is autofix scope:
          LOCAL: L0 detect -> L0 autofix loop -> L1 -> L2 -> E2E
          CI:    L0 detect -> L1 -> L2 -> E2E (no autofix loop per STATE-03)
        """
        self.report_l1_receipts = None
        self._written_pass_outcomes = ()
        self._acquisition_markers = []
        self._acquisition_receipts = ()
        self._acquisition_authority = None
        self._rejection_authority = None
        self._rejected_evidence_entries = ()
        self._rejection_receipt_digests = ()
        self._rejection_written_outcomes = ()
        self._state.converged = False
        self._state.round = round_index
        if self._state.l1_evidence_gaps or self._state.l1_evidence_record_incomplete:
            raise RuntimeError("unresolved host evidence gaps cannot be discarded by a new round")
        self._state.l1_evidence_gaps = ()
        self._state.l1_evidence_record_incomplete = False
        self._mutation_timeout_emitted = set()
        if self.mode in (Mode.LOCAL, Mode.CI):
            self._capture_mutation_review_source()
        progress.emit("round %d start" % round_index)
        l0_findings = self._observe_phase("l0", self._run_l0_phase)
        if self.mode == Mode.LOCAL:
            self._apply_autofix_loop_to(l0_findings)
        # Pre-convergence promotion bridge: configured rulepack rules become
        # genuine StateFindings so they block and reset cycle counters.
        rulepack_findings = self._observe_phase("rulepack", self._run_rulepack_blocking_phase)
        self._raw_observations_last_round = []
        self._correction_observations_last_round = []
        self._pending_raw_responses_last_round = []
        self._unavailable_rejected_passes_last_round = set()
        self._unavailable_rejected_causes_last_round = {}
        self._responses_last_round = None
        l1_findings, l1_excerpts = self._run_l1_phase()
        self._raw_observations_last_round = list(
            getattr(self.l1_provider, "raw_observations", None) or []
        )
        self._correction_observations_last_round = list(
            getattr(self.l1_provider, "correction_observations", None) or []
        )
        self._pending_raw_responses_last_round = list(
            getattr(self.l1_provider, "pending_raw_responses", None) or []
        )
        unavailable_passes = getattr(self.l1_provider, "unavailable_rejected_passes", set())
        if type(unavailable_passes) is not set:
            raise ValueError("unavailable rejected passes must be a host-owned set")
        self._unavailable_rejected_passes_last_round = unavailable_passes.copy()
        unavailable_causes = getattr(self.l1_provider, "unavailable_rejected_causes", {})
        if type(unavailable_causes) is not dict:
            raise ValueError("unavailable rejected causes must be a host-owned mapping")
        self._unavailable_rejected_causes_last_round = unavailable_causes.copy()
        # Route explicit host gaps into the existing receipt machinery. Root
        # excerpts and sibling outcomes remain unchanged, but the affected
        # pass cannot be reported completed or attest a clean cycle.
        for gap in self._state.l1_evidence_gaps:
            self._unavailable_rejected_passes_last_round.add(gap.pass_name)
            prior = self._unavailable_rejected_causes_last_round.get(gap.pass_name)
            self._unavailable_rejected_causes_last_round[gap.pass_name] = (
                "mixed" if prior in ("schema", "mixed") else "evidence"
            )
        self._excerpts_last_round = l1_excerpts
        l1_findings, l1_excerpts = self._downgrade_one_line_slips(
            l1_findings,
            l1_excerpts,
        )
        self._excerpts_last_round = l1_excerpts
        if self._host_attempt_round is not None:
            self._phase_findings["l1"] = l1_findings
        self._last_receipt_write_errors = []
        # fix8 (CR2G I4): bookings describe this attempt's L1 errors only.
        self._booked_receipt_write_errors = []
        # Attempted (schema-failed) payloads the producer retained for
        # audit: written by the receipt writer as failure artifacts.
        self._attempted_last_round = list(getattr(self.l1_provider, "attempted_excerpts", None) or [])
        self._capture_reviewer_responses()
        try:
            self._check_l1_can_still_converge(l1_findings)
        except TimeoutBreaker:
            try:
                l1_findings = self._apply_promotion_stickiness(l1_findings)
                l1_findings = self._apply_dismissed_stickiness(l1_findings)
                self._publish_l1_receipts(round_index, l1_findings, l1_excerpts, exec_evidence=None)
            except OSError as exc:
                self._last_receipt_write_errors = [f"receipt write failed: {exc}"]
            if self._last_receipt_write_errors:
                self._state.infra_errors.extend(self._last_receipt_write_errors)
                self._booked_receipt_write_errors.extend(self._last_receipt_write_errors)
                try:
                    self._persist_state()
                except OSError as exc:
                    error = f"receipt diagnostic state save failed: {exc}"
                    self._state.infra_errors.append(error)
                    logging.getLogger("code_forge").warning(error)
            raise
        l2_findings = self._observe_phase("l2", self._run_l2_phase)
        self._classify_l2_infra(l2_findings)
        # A current L2 survivor needs this round's measurement and ruling.
        # Capture object identity before the helper can dismiss it so ordinary
        # carry-forward cannot override a revocation or an unproved successor.
        l2_survivor_objects = (
            {id(f) for f in l2_findings if is_mutation_survivor(f)}
            if self.mode in (Mode.LOCAL, Mode.CI)
            else set()
        )
        if self.mode in (Mode.LOCAL, Mode.CI):
            notes = apply_mutation_ledger_dispositions(
                l2_findings,
                source_root=self._source_root(),
                base_sha=self.resolved_review.base_sha,
                head_sha=self.resolved_review.head_sha,
                git_diff=self.resolved_review.git_diff,
                eligible_measurement=getattr(self, "_mutation_measurement_eligible", False),
            )
            for note in notes:
                progress.emit(note)
        e2e_findings = self._observe_phase("e2e", self._run_e2e_phase)
        coverage_findings = self._observe_phase("coverage", self._run_coverage_phase)
        merged = self._merge_findings(
            l0_findings,
            l1_findings,
            l2_findings,
            e2e_findings,
            coverage_findings,
            rulepack_findings,
        )
        # Terminal timeout diagnostics are observations, not adjudications;
        # stale promotion history cannot turn them into unresolved findings.
        carry_forward = [
            f
            for f in merged
            if id(f) not in l2_survivor_objects and id(f) not in self._mutation_timeout_objects
        ]
        merged_objects = {id(f) for f in merged}
        for finding in l2_findings:
            if id(finding) in self._mutation_timeout_objects:
                if id(finding) not in merged_objects:
                    self._mutation_bound_failure = True
                    self._state.infra_errors.append("L2: mutation timeout identity collision")
                    continue
                progress.emit("mutation: " + finding.description)
                self._mutation_timeout_emitted.add(finding.id)
        self._apply_promotion_stickiness(carry_forward)
        self._apply_dismissed_stickiness(carry_forward)
        if self._host_attempt_round is not None:
            self._attempt_findings = merged
        self._state.findings = merged
        if self.exec_falsify:
            self._run_exec_falsifier()
        # Preserve each surviving L1 candidate's own verdict; only propagate
        # from a surviving twin or higher-priority L0/rulepack override when
        # the candidate object itself was folded out of self._state.findings.
        merged_dispositions = self._dominant_dispositions_by_fp(self._state.findings)
        surviving_ids = {id(f) for f in self._state.findings}
        l1_input_ids = {id(f) for f in l1_findings}
        surviving_l1_by_key = {
            (f.source, f.id, f.description): f.disposition
            for f in self._state.findings
            if id(f) in l1_input_ids
        }
        higher_layer_by_fp = {
            f.fingerprint: f.disposition for f in self._state.findings if id(f) not in l1_input_ids
        }
        for finding in l1_findings:
            if id(finding) in surviving_ids:
                continue
            if not (finding.source == "L1" and "-slice-" in finding.id):
                finding.disposition = merged_dispositions[finding.fingerprint]
                continue
            l1_key = (finding.source, finding.id, finding.description)
            if finding.fingerprint in higher_layer_by_fp:
                finding.disposition = higher_layer_by_fp[finding.fingerprint]
            elif l1_key in surviving_l1_by_key:
                finding.disposition = surviving_l1_by_key[l1_key]
        self._append_round_snapshot(
            round_index,
            l0_findings,
            l1_findings,
            l2_findings,
            e2e_findings,
            rulepack_findings,
        )
        # CLI-08 H3: accumulate cost AFTER full round (L0+L1+L2+E2E done).
        # B7: "pass" = 1-3 within round (qodo/expert/adversarial),
        #     "cycle" = round_index.
        from .state import _PASS_NAMES

        self._state.cost_total_input += self._round_input_tokens
        self._state.cost_total_output += self._round_output_tokens
        self._state.cost_total_cached += self._round_cached_tokens
        self._state.cost_total_duration += self._round_duration
        pass_usage = self._round_pass_usage
        if pass_usage is None:
            pass_usage = [
                {
                    "pass_name": role,
                    "input": None,
                    "output": None,
                    "cached": None,
                    "duration_s": None,
                    "available": False,
                }
                for role in _PASS_NAMES
            ]
        for row in pass_usage:
            self._state.cost_per_pass.append(
                dict(row, **{"pass": _PASS_NAMES.index(row["pass_name"]) + 1, "cycle": round_index})
            )
        self._state.cost_passes = len(self._state.cost_per_pass)
        # Reset round accumulators for next round.
        self._round_input_tokens = 0
        self._round_output_tokens = 0
        self._round_cached_tokens = 0
        self._round_duration = 0.0
        self._round_pass_usage = None
        self._publish_l1_receipts(
            round_index, l1_findings, l1_excerpts, exec_evidence=self._state.exec_evidence
        )
        self._persist_state()
        if self.post_round_hook is not None:
            self.post_round_hook(round_index)

    def _observe_phase(self, name, operation):
        try:
            result = operation()
            if self._host_attempt_round is not None:
                self._phase_findings[name] = result[0] if name == "l1" else result
            if name == "l1":
                self._capture_evidence_rejections(result[0])
                self._capture_acquisition_markers(result[0])
                self._capture_acquisition_receipts()
            if self._host_attempt_round is not None:
                self._phase_status[name] = "returned"
            return result
        except Exception:
            if self._host_attempt_round is not None:
                self._phase_status[name] = "failed"
            raise

    # Finding sources the LOCAL autofix loop never touches: no fix attempt, no promotion.
    _AUTOFIX_SKIPPED_SOURCES = frozenset({"MUTANT", "E2E_CHECK", "FIXVAL", "INFRA"})

    def _apply_autofix_loop_to(self, findings: list[StateFinding]) -> None:
        """LOCAL only: attempt auto-fix on the given finding list.

        STATE-08 parameterized: operates on the provided list (L0 only)
        rather than the merged full list. For each CONFIRMED finding:
          - If fix_attempts >= max_fix_attempts: promote to UNCERTAIN
            (DISPO-05, exactly once per fingerprint)
          - Else: invoke autofixer.fix()
            - SUCCESS -> FIXED
            - PARSE_FAIL -> revert_fn(finding) + fix_attempts++
            - NO_CHANGE -> fix_attempts++ (no revert needed)
            - EXCEPTION -> fix_attempts++ + infra_errors append
        """
        mode_hint = self.resolved_review.mode_hint
        for finding in findings:
            # Coverage-gap and gate-mechanism findings skip autofix:
            # they are not code defects the autofix loop can address.
            if finding.source in self._AUTOFIX_SKIPPED_SOURCES:
                continue
            if finding.disposition != Disposition.CONFIRMED:
                continue
            fp = finding.fingerprint
            attempts = self._state.fix_attempts.get(fp, 0)

            # DISPO-05: promote CONFIRMED -> UNCERTAIN once
            if attempts >= self.max_fix_attempts:
                finding.disposition = Disposition.UNCERTAIN
                self._state.promoted_fingerprints.add(fp)
                continue

            try:
                outcome = self.autofixer.fix(finding, mode_hint)
            except Exception as exc:  # noqa: BLE001
                outcome = FixOutcome.EXCEPTION
                self._state.infra_errors.append(f"autofixer exception on {fp}: {exc}")

            if outcome == FixOutcome.SUCCESS:
                finding.disposition = Disposition.FIXED
            elif outcome == FixOutcome.PARSE_FAIL:
                self.revert_fn(finding)
                self._state.fix_attempts[fp] = attempts + 1
            elif outcome == FixOutcome.NO_CHANGE:
                self._state.fix_attempts[fp] = attempts + 1
            elif outcome == FixOutcome.EXCEPTION:
                self._state.fix_attempts[fp] = attempts + 1
                if "autofixer exception" not in str(self._state.infra_errors[-1:]):
                    self._state.infra_errors.append(f"autofixer EXCEPTION on {fp}")

    def _fixpoint_reached(self) -> _FixpointResult:
        """Severity-tiered fixpoint for LOCAL mode.

        Clauses (a) and (b) are safety nets that fire BEFORE severity tiering:
          (a) Any NEW CONFIRMED finding (fingerprint never dispositioned in
              any earlier round of this review) -> RESET
          (b) Any FIXED->CONFIRMED reversion -> RESET
        Only recurring CONFIRMED findings reach the tier check.
        A protocol-only observation is not an adjudication: its first later
        CONFIRMED result also resets credit, even if the fingerprint was seen.

        After (a)/(b):
          - Semantic UNCERTAIN -> RESET
          - Host-caught non-protocol falsification failure -> RESET
          - Host-caught falsifier protocol failure alone -> INCOMPLETE
          - Zero CONFIRMED -> CLEAN, or INCOMPLETE when this round has a protocol
            stop (`_protocol_stop`) or an L2 infrastructure error (#114); the same
            applies wherever a recurring CONFIRMED tier below would give CLEAN
          - P0 or P1 CONFIRMED -> RESET
          - P2 CONFIRMED (no P0/P1) -> CYCLE_RESTART (resets clean-round counter)
          - Only P3 CONFIRMED -> density check (skipped when no git_diff):
              distinct_per_file > threshold -> CYCLE_RESTART
              distinct_per_diff > threshold -> CYCLE_RESTART
              density > threshold -> CYCLE_RESTART
              else -> CLEAN (P3 below threshold counts as clean)
        """
        from .flow_contract import (
            P3_DENSITY_THRESHOLD,
            P3_DISTINCT_PER_DIFF_THRESHOLD,
            P3_DISTINCT_PER_FILE_THRESHOLD,
        )

        history = self._product_history(prior=True)
        # #114: a typed L2 infra diagnostic is not a product finding. It
        # never resets credit by itself; it only stops this round earning.
        product_findings = [f for f in self._product_findings() if not is_mutation_infra_diagnostic(f)]
        incomplete_l2 = self._l2_infra_observed()
        current_disps = self._dominant_dispositions_by_fp(
            [f for f in product_findings if self._slice_history_identity(f) is None]
        )
        current_slices = self._slice_history_dispositions(product_findings)
        if current_slices:
            slice_history = [self._slice_snapshot(past) for past in history]
            prior_slices = slice_history[-1] if slice_history else {}
            seen_slices = {identity for snapshot in slice_history for identity in snapshot}
            slice_findings: dict[str, list[StateFinding]] | None = None
            bucket_counts: dict[str, int] = {}
            for finding in product_findings:
                bucket_counts[finding.fingerprint] = bucket_counts.get(finding.fingerprint, 0) + 1
            post_image: dict[str, dict[int, str]] | None = None
            for identity, disp in current_slices.items():
                if disp != Disposition.CONFIRMED.value:
                    continue
                # Missing legacy metadata is not proof this exact claim was seen.
                if identity not in seen_slices:
                    if slice_findings is None:
                        slice_findings = {}
                        for finding in product_findings:
                            finding_identity = self._slice_history_identity(finding)
                            if finding_identity is not None:
                                slice_findings.setdefault(finding_identity, []).append(finding)
                    adjacent_lines = self._slice_jitter_adjacent_lines(
                        slice_findings.get(identity, []),
                        bucket_counts,
                        history,
                        slice_history,
                    )
                    if not adjacent_lines:
                        return _FixpointResult.RESET
                    if post_image is None:
                        post_image = self._frozen_post_image()
                    finding = slice_findings[identity][0]
                    if not any(
                        self._excerpt_span_covers(finding, adjacent, post_image)
                        for adjacent in adjacent_lines
                    ):
                        return _FixpointResult.RESET
                elif prior_slices.get(identity) == Disposition.FIXED.value:
                    return _FixpointResult.RESET
                if not any(
                    past.get(identity) == Disposition.CONFIRMED.value for past in slice_history
                ) and any(
                    identity in past.get("slice_candidate_protocol_failures", ())
                    for past in history
                    if isinstance(past.get("slice_candidate_protocol_failures"), list)
                ):
                    return _FixpointResult.RESET

        # The fingerprint summary also contains sliced claims and cannot
        # establish novelty or reversion for the unsliced population.
        # Previous round's dispositions, for clause (b) only (a FIXED
        # that comes back CONFIRMED is a reversion against the round that
        # fixed it). Clause (a) uses ever_seen below, not this.
        unsliced_history = [self._unsliced_snapshot(past) for past in history]
        prior_disps = unsliced_history[-1] if unsliced_history else {}

        # Every fingerprint this review has already dispositioned, in any
        # earlier round. "New" for clause (a) means new to the REVIEW.
        # Measured 2026-09-06 (tests/fixtures/fixpoint/): three L1 passes
        # at non-zero temperature draw a different sample of a large diff
        # every round -- 24 of 28 live fingerprints in a six-round run
        # appeared in exactly one round -- so "absent from the previous
        # round" is true of most findings most of the time and the
        # counter can never leave 0. A finding that was reported before
        # and comes back is recurring, not new; whether it holds the
        # review open is the severity tiers' question below.
        ever_seen: set = set()
        for past, unsliced in zip(history, unsliced_history, strict=True):
            ever_seen.update(set(unsliced) - set(past.get("untrusted_fingerprints", [])))

        # (a) a CONFIRMED fingerprint no earlier round has seen = full reset
        for fp, disp in current_disps.items():
            if disp == Disposition.CONFIRMED and fp not in ever_seen:
                return _FixpointResult.RESET

        # (b) zero FIXED->CONFIRMED reversions
        for fp, disp in current_disps.items():
            if disp == Disposition.CONFIRMED and prior_disps.get(fp) == "FIXED":
                return _FixpointResult.RESET

        # An interrupted protocol response put the fingerprint in history
        # without adjudicating it. The first real confirmation after that
        # interruption must not be treated as a harmless repeat.
        for fp, disp in current_disps.items():
            if disp != Disposition.CONFIRMED:
                continue
            if any(past.get(fp) == Disposition.CONFIRMED.value for past in unsliced_history):
                continue
            if any(fp in self._unsliced_protocol_snapshot(past) for past in history):
                return _FixpointResult.RESET

        if self._hold_confirmed_fingerprints:
            return _FixpointResult.RESET

        confirmed = [f for f in product_findings if f.disposition == Disposition.CONFIRMED]

        # A received but unusable falsifier response cannot adjudicate its
        # candidate or erase earlier clean proof. Other UNCERTAIN findings
        # retain the normal reset policy.
        protocol_ids = {id(finding) for finding in self._falsify_protocol_findings}
        if any(id(finding) not in protocol_ids for finding in self._falsify_failed_findings):
            return _FixpointResult.RESET
        protocol_incomplete = self._protocol_stop()
        # #188: an L2 infra error only downgrades CLEAN to INCOMPLETE; it never
        # exempts an unadjudicated protocol-violation finding from the reset.
        incomplete = protocol_incomplete or incomplete_l2
        for f in product_findings:
            if is_receipt_audit(f):
                continue
            if f.disposition == Disposition.UNCERTAIN:
                if protocol_incomplete and id(f) in protocol_ids:
                    continue
                return _FixpointResult.RESET

        # (c) zero CONFIRMED -> CLEAN
        if not confirmed:
            return _FixpointResult.INCOMPLETE if incomplete else _FixpointResult.CLEAN

        # Severity-tiered check on recurring CONFIRMED findings
        tiers = [_severity_tier(f) for f in confirmed]

        if "P0" in tiers or "P1" in tiers:
            return _FixpointResult.RESET

        if "P2" in tiers:
            return _FixpointResult.CYCLE_RESTART

        # Only P3: apply density thresholds
        p3_findings = confirmed  # all are P3 at this point
        total_p3 = len(p3_findings)

        def _rule_type(f: StateFinding) -> str:
            # A lens tag is attribution only: it must not move the 50-char
            # window or split one rule into two.
            desc = strip_lens_tag(f.description or "")
            if desc.startswith("P3:"):
                return desc[3:].split("(")[0].strip()
            return desc[:50].strip()

        from collections import defaultdict

        by_file: dict = defaultdict(set)
        all_rules: set = set()
        for f in p3_findings:
            rt = _rule_type(f)
            by_file[f.file].add(rt)
            all_rules.add(rt)

        distinct_per_file = max(len(rules) for rules in by_file.values()) if by_file else 0
        distinct_per_diff = len(all_rules)

        if (
            distinct_per_file > P3_DISTINCT_PER_FILE_THRESHOLD
            or distinct_per_diff > P3_DISTINCT_PER_DIFF_THRESHOLD
        ):
            return _FixpointResult.CYCLE_RESTART

        # Density check only when diff is available -- no diff means no meaningful
        # line count, so we skip rather than falling back to a misleading denominator.
        if self.resolved_review.git_diff:
            from .diff import count_diff_lines

            changed_lines = max(1, count_diff_lines(self.resolved_review.git_diff))
            if total_p3 / changed_lines > P3_DENSITY_THRESHOLD:
                return _FixpointResult.CYCLE_RESTART

        return _FixpointResult.INCOMPLETE if incomplete else _FixpointResult.CLEAN

    def _should_enter_hold(self) -> bool:
        """GATE-01b: HOLD when UNCERTAIN > 0 AND unfixed CONFIRMED == 0.

        CI mode never HOLDs.
        """
        if self.mode == Mode.CI:
            return False
        has_uncertain = any(f.disposition == Disposition.UNCERTAIN for f in self.active_findings)
        has_unfixed_confirmed = any(
            f.disposition == Disposition.CONFIRMED
            and not (
                f.diagnostic_kind is FindingDiagnosticKind.CAPACITY_INCOMPLETE
                and is_provider_diagnostic(f)
            )
            # #188: a mutation-infra diagnostic is not a product finding and
            # must not keep UNCERTAIN findings out of HOLD.
            and not is_mutation_infra_diagnostic(f)
            for f in self._state.findings
        )
        return has_uncertain and not has_unfixed_confirmed

    def _stalled_on_identical_round(self) -> bool:
        """True when a non-clean map has been frozen for 3 rounds with nothing left to change it.

        CLEAN and HOLD already leave the loop. Two frozen shapes remain:

        * CONFIRMED plus UNCERTAIN together, which can neither HOLD nor
          converge, and which a response cache makes look like progress.
        * CONFIRMED only. LOCAL's autofix loop runs on L0 findings, so a
          CONFIRMED L0 finding that is not yet promoted (fix budget left, or
          spent and waiting for its promotion round) can still move the map
          and is left alone. CONFIRMED findings from any other layer get no
          autofix and no promotion; repeating the round cannot change them.
          Neither can an L0 fingerprint the autofix loop skipped in every round
          of the frozen window, so it does not hold the stall off, even with
          its budget spent by earlier rounds under a handled source. A
          fingerprint the loop handled in any of those rounds spent budget
          there and still holds the stall off. Production L0 runners emit
          source "L0" only; this keeps the stall aligned with the autofix skip
          set for injected or future L0 producers. Each window row's
          l0_autofix_skipped field is the only proof of a skip. It is computed
          from the raw L0 findings, not from the merged state, which keeps one
          finding per fingerprint. A window row without the field, or with a
          non-list value, proves nothing, so every unpromoted L0 fingerprint
          holds the stall off.

        Three rounds is two confirmations of the freeze.
        """
        history = self._product_history()
        if len(history) < 3:
            return False
        maps = [h.get("dispositions") or {} for h in history[-3:]]
        if not maps[-1] or maps[0] != maps[1] or maps[1] != maps[2]:
            return False

        def _value(item):
            return item.value if isinstance(item, Disposition) else item

        confirmed = (Disposition.CONFIRMED, Disposition.CONFIRMED.value)
        l0_fingerprints = history[-1].get("l0_fingerprints", [])
        l0_confirmed = [fp for fp in l0_fingerprints if maps[-1].get(fp) in confirmed]

        # A fingerprint counts as skipped only when all three window rows list
        # it in l0_autofix_skipped. A round in the window that handled it spent
        # fix budget, so the map can still move. A missing or malformed field
        # proves no skip. history is the projected product history, so the
        # window rows are the rows behind maps: a trailing pending or
        # dispositionless host row is not read.
        window_skips = [h.get("l0_autofix_skipped") for h in history[-3:]]
        skipped = [
            fp
            for fp in l0_fingerprints
            if all(isinstance(row, list) and fp in row for row in window_skips)
        ]

        # An exhausted L0 fix budget is promoted on the next round.
        # Let that pending state transition run before declaring a stall.
        # A skipped fingerprint is never promoted, so it is never pending.
        pending_promotion = any(
            self._state.fix_attempts.get(fp, 0) >= self.max_fix_attempts
            and fp not in self._state.promoted_fingerprints
            and fp not in skipped
            for fp in l0_confirmed
        )
        if pending_promotion:
            return False

        values = [_value(v) for v in maps[-1].values()]
        if Disposition.CONFIRMED.value not in values:
            return False
        if Disposition.UNCERTAIN.value in values:
            return True
        # CONFIRMED only. Past the pending_promotion guard, an unpromoted
        # CONFIRMED L0 finding has fix budget left, unless the autofix loop
        # skipped it: such a finding never uses budget or gets promoted.
        budget_left = any(
            fp not in self._state.promoted_fingerprints and fp not in skipped for fp in l0_confirmed
        )
        return not budget_left

    def _append_preserved_credit_note(self) -> None:
        """TD-P6-C3d: before an ESCALATED line, name the preserved rounds behind it."""
        note = preserved_credit_note(self._state.round_history, self._state.consecutive_clean_rounds)
        if note is not None:
            self._state.infra_errors.append(note)
            self._preserved_note_written = note

    def _retract_preserved_credit_note(self) -> None:
        """Drop the note this run wrote, when the preserve it names is demoted."""
        note, self._preserved_note_written = self._preserved_note_written, None
        errors = self._state.infra_errors
        if note is not None and note in errors:
            del errors[len(errors) - 1 - errors[::-1].index(note)]

    # Longest fingerprint list a stall reason spells out; the rest is counted.
    _STALL_REASON_MAX_FINGERPRINTS = 10

    def _stall_reason(self) -> str:
        """Diagnostic for a stall: names what froze, so the reader need not open state.json."""
        base = "review stalled: identical disposition maps for 3 consecutive rounds"
        history = self._product_history()
        last = (history[-1].get("dispositions") or {}) if history else {}
        values = {fp: (v.value if isinstance(v, Disposition) else v) for fp, v in last.items()}
        if Disposition.UNCERTAIN.value in values.values():
            return base + " (response cache in the path, or genuinely deterministic findings)"
        pinned = sorted(fp for fp, v in values.items() if v == Disposition.CONFIRMED.value)
        shown = pinned[: self._STALL_REASON_MAX_FINGERPRINTS]
        extra = len(pinned) - len(shown)
        listing = ", ".join(shown) + (f" (+{extra} more)" if extra else "")
        return (
            base
            + " (CONFIRMED findings repeated identically, and no L0 autofix budget or "
            + "pending promotion is left to change them): "
            + listing
        )

    def _finalize_local_terminal(self) -> None:
        """R3 LOW5: terminal state writer for LOCAL fixpoint exit.

        FIXVAL gate: runs only on otherwise-GREEN diffs, after
        convergence, before the verdict is written. Hollow tests block
        with FAIL; non-hollow proceed to PASS. Overfit guard runs on
        PASS status (advisory only, never blocking).
        """
        # Receipt acceptance gate: never write terminal PASS while the
        # current run's evidence fails the full verifier policy (coverage
        # floor, hunk witness, completeness, stale-window).
        gate_errors = self._receipt_gate_round_errors()
        gate_errors.extend(self._receipt_gate_terminal_errors())
        if gate_errors or self._acquisition_markers:
            for err in gate_errors:
                self._record_receipt_gate_failure(err)
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            self._write_ledger_rows()
            self._persist_state()
            return

        from .fixval import (
            FixvalCandidate,
            FixvalSkip,
            FixvalStatus,
            classify_fixval_candidate,
            run_fixval,
            run_overfit_guard,
        )

        changed_files = [str(f) for f in self._source_files()]
        executable_files = {str(f) for f in self._executable_source_files()}
        candidate = classify_fixval_candidate(changed_files, executable_files=executable_files)

        if isinstance(candidate, FixvalSkip):
            # Record SKIPPED with reason (never silent)
            skip_finding = StateFinding(
                id="FIXVAL_SKIPPED",
                fingerprint="fixval-skipped",
                source="FIXVAL",
                disposition=Disposition.DISMISSED,
                file="",
                line_range=[],
                description=f"FIXVAL skipped: {candidate.reason}",
            )
            self._state.findings.append(skip_finding)
            # Skip is not a block -- proceed to PASS
            self._state.verdict = Verdict.PASS
            self._state.converged = True
            self._write_ledger_rows()
            self._persist_state()
            return

        # FixvalCandidate: run the gate
        from .gate_check import GateWithoutTestSection

        try:
            config = self._load_trusted_gate_config()
            test_cmd = config["test"]["command"]
            # FIXVAL runs the full test command, not mutation_command, so it
            # keeps the full-test deadline rather than the mutation baseline.
            fixval_baseline_timeout = config["test"].get(
                "timeout_seconds", mutation_config.DEFAULT_TEST_TIMEOUT
            )
        except (FileNotFoundError, GateWithoutTestSection) as exc:
            self._state.infra_errors.append(
                f"FIXVAL: gate.yaml missing or test.command not configured: {exc}"
            )
            # Cannot run FIXVAL without test command -- proceed to PASS
            self._state.verdict = Verdict.PASS
            self._state.converged = True
            self._write_ledger_rows()
            self._persist_state()
            return
        except Exception as exc:  # noqa: BLE001
            self._state.infra_errors.append(f"FIXVAL: gate.yaml configuration invalid: {exc}")
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            self._write_ledger_rows()
            self._persist_state()
            return

        commit_message = self._get_commit_message()
        diff_text = self.resolved_review.git_diff

        preservation = (
            {"recovery_parent": self.recovery_parent} if self.recovery_parent is not None else {}
        )
        result = run_fixval(
            candidate,
            test_cmd,
            self._source_root(),
            commit_message,
            diff_text,
            baseline_timeout=fixval_baseline_timeout,
            **preservation,
        )

        # Extend findings and advisories
        self._state.findings.extend(result.findings)
        self._advisories.extend(result.advisories)

        if result.status == FixvalStatus.BLOCK:
            # Hollow test blocks the pipeline
            # block_message stored in the FIXVAL_HOLLOW finding's error
            for f in result.findings:
                if f.id == "FIXVAL_HOLLOW":
                    f.error = result.block_message
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            self._write_ledger_rows()
            self._persist_state()
            return

        if result.status == FixvalStatus.PASS:
            # Non-hollow: run overfit guard (advisory only)
            overfit_advisories = run_overfit_guard(
                FixvalCandidate(
                    test_files=candidate.test_files,
                    non_test_files=[f for f in candidate.non_test_files if f in executable_files],
                ),
                test_cmd,
                self._source_root(),
                timeout=fixval_baseline_timeout,
            )
            self._advisories.extend(overfit_advisories)

        # PASS / SKIPPED / WAIVED -- proceed to PASS verdict
        self._state.verdict = Verdict.PASS
        self._state.converged = True
        self._write_ledger_rows()
        self._persist_state()

    def _build_ledger_row(
        self,
        fingerprint: str,
        file: str,
        line: int,
        axis_claim: str,
        pass_provenance: str,
        terminal_state: TerminalState,
        evidence_class: str,
        ts: str,
        version_sensitive: bool = False,
        repo_root: str | None = None,
        backend: str | None = None,
        suppression_key: str = "",
    ) -> LedgerRow:
        """Construct a LedgerRow from review state (shared between local and CI writers).

        backend names the model behind this finding; rows forge raises
        itself pass None and record "". The ctx_* flags describe what
        auxiliary context the pipeline fed the review that produced it,
        and are read off the machine rather than passed per row.
        """
        base = self.resolved_review.base_sha
        head = self.resolved_review.head_sha
        resolved_root = repo_root or str(resolve_ledger_root(self._source_root()).resolve())
        return LedgerRow(
            fingerprint=fingerprint,
            repo_root=resolved_root,
            base_sha=base or "",
            head_sha=head or "",
            file=file,
            line=line,
            axis_claim=axis_claim,
            pass_provenance=pass_provenance,
            terminal_state=terminal_state,
            evidence_class=evidence_class,
            ts=ts,
            version_sensitive=version_sensitive,
            backend=backend or "",
            ctx_graph_triage=self.ctx_graph_triage,
            ctx_contract=self.ctx_contract,
            ctx_whole_file=self.ctx_whole_file,
            ctx_canary=self.ctx_canary,
            suppression_key=suppression_key,
        )

    def _finding_suppression_key(self, finding: StateFinding) -> str:
        """Use the captured review and full claim rather than a location alone."""
        return finding_suppression_key(
            base_sha=self.resolved_review.base_sha,
            head_sha=self.resolved_review.head_sha,
            git_diff=self.resolved_review.git_diff,
            file=finding.file,
            line=finding.line_range[0] if finding.line_range else 0,
            source=finding.source,
            description=finding.description,
        )

    def _write_ledger_rows(self) -> int:
        """Append terminal-StateFinding rows to .code-forge/ledger.jsonl (LOCAL mode).

        D-05, D-11, D-20b: Persistence routes to the main repo root via
        `resolve_ledger_root(self._source_root())` so findings survive worktree cleanup.

        One row per finding whose disposition is FIXED or DISMISSED.
        UNCERTAIN and still-open CONFIRMED findings are not terminal
        and yield no row. Returns the number of rows written; non-git
        runs (where SHAs are unavailable) yield 0 to satisfy the
        "no placeholder/empty values" invariant.

        Best-effort dedup: if a (fingerprint, terminal_state, suppression_key)
        tuple is already present, we do not append a duplicate row. A changed
        reviewed diff or claim has a different key. This is a
        TOCTOU window but the worst case is one extra row per
        convergence -- still monotonic non-decreasing, still
        append-only, still auditable.
        """
        base = self.resolved_review.base_sha
        head = self.resolved_review.head_sha
        if base is None or head is None:
            return 0
        from .ledger import iter_rows

        ledger_root = resolve_ledger_root(self._source_root())
        existing = {(r.fingerprint, r.terminal_state, r.suppression_key) for r in iter_rows(ledger_root)}
        from datetime import datetime

        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = 0
        for f in self._state.findings:
            if f.source == "MUTANT" and f.id.startswith("mutation-timeout-"):
                continue  # An observed timeout is not a disproved/killed mutant.
            if f.disposition == Disposition.FIXED:
                state = TerminalState.FIXED
            elif f.disposition == Disposition.DISMISSED:
                state = TerminalState.DISPROVED
            else:
                continue
            key = self._finding_suppression_key(f)
            if (f.fingerprint, state, key) in existing:
                continue
            evidence = (
                "fix_applied" if state == TerminalState.FIXED else (f.error or "falsifier_rejected")
            )
            ct = derive_claim_type(f.source)
            row = self._build_ledger_row(
                fingerprint=f.fingerprint,
                file=f.file,
                line=f.line_range[0] if f.line_range else 0,
                axis_claim=ct.type,
                pass_provenance=f.source,
                terminal_state=state,
                evidence_class=evidence,
                ts=ts,
                version_sensitive=ct.version_sensitive,
                backend=f.backend,
                repo_root=str(ledger_root.resolve()),
                suppression_key=key,
            )
            ledger_append(ledger_root, row)
            existing.add((f.fingerprint, state, key))
            rows += 1
        return rows

    def _write_ci_ledger_rows(self) -> int:
        """Append UNADJUDICATED rows from CI review runs to the main repo ledger.

        D-01: CI review runs record CONFIRMED and style-downgraded findings as
        UNADJUDICATED rows so the self-evolution corpus receives real reviewed
        signal. On zero-finding PASS, a diff-scoped clean row is emitted
        (axis_claim="clean", file="", line=0, fingerprint=sha256("clean:<base>:<head>")[:16]).

        D-05, D-11, D-20b: Persistence routes to the main repo root via
        `resolve_ledger_root(self._source_root())`. The row's `repo_root` field records the
        main repo path so downstream diff extraction survives worktree cleanup.

        D-08: Dedup key is (fingerprint, base_sha, head_sha, suppression_key).
        Re-running the same diff does not re-append duplicate rows.

        D-16: Growth expectations and compaction trigger: append-only growth is
        ~20 CI runs/day (~3600 rows/repo/6mo), millisecond-scale full scans.
        Compaction / rotation is deferred until >10k rows or measured write-latency
        regression.

        D-19: Two-layer kill-switch:
          1. Environment variable CODE_FORGE_DISABLE_LEDGER (truthy).
          2. gate.yaml `ledger.enabled: false`, read via tolerant raw YAML.
        Failure isolation: wrapped in try/except (OSError, yaml.YAMLError,
        UnicodeDecodeError, AttributeError, TypeError). Any read/write failure
        is logged to stderr and appended to infra_errors; review verdict is NEVER
        altered (fail-open default).
        """
        import hashlib
        import os
        import sys
        from datetime import datetime

        import yaml

        from .ledger import iter_rows

        # Layer 1: Environment variable kill-switch
        if _env_flags.requested(os.environ, "CODE_FORGE_DISABLE_LEDGER"):
            return 0

        # Layer 2: gate.yaml kill-switch (tolerant raw YAML load, fail-open on parse error)
        # #141: from the trusted gate (baseline / outside root), not the reviewed tree.
        try:
            gate_data = self._trusted_gate_data()
            ledger_cfg = gate_data.get("ledger")
            if isinstance(ledger_cfg, dict) and ledger_cfg.get("enabled") is False:
                return 0
        except (
            OSError,
            ValueError,
            yaml.YAMLError,
            UnicodeDecodeError,
            AttributeError,
            TypeError,
        ) as exc:
            msg = f"CI: gate.yaml ledger kill-switch read failed (fail-open, ledger enabled): {exc}"
            self._state.infra_errors.append(msg)
            print(msg, file=sys.stderr)

        # Write path: failure-isolated (degrades to warning on write error)
        try:
            base = self.resolved_review.base_sha
            head = self.resolved_review.head_sha
            if base is None or head is None:
                return 0

            ledger_root = resolve_ledger_root(self._source_root())
            existing = {
                (r.fingerprint, r.base_sha, r.head_sha, r.suppression_key)
                for r in iter_rows(ledger_root)
            }
            ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

            # Collect findings in scope: CONFIRMED + style-downgraded findings (CP1 W-5)
            findings_to_write = [
                f
                for f in self._state.findings
                if f.disposition == Disposition.CONFIRMED or f.disposition == Disposition.STYLE
            ]

            rows_written = 0
            if not findings_to_write:
                # Zero-finding PASS: emit a single clean row with diff-scoped fingerprint (D-07)
                if self._state.verdict == Verdict.PASS and not any(
                    f.source == "MUTANT" and f.id.startswith("mutation-timeout-")
                    for f in self._state.findings
                ):
                    clean_fp = hashlib.sha256(f"clean:{base}:{head}".encode()).hexdigest()[:16]
                    if (clean_fp, base, head, "") not in existing:
                        row = self._build_ledger_row(
                            fingerprint=clean_fp,
                            file="",
                            line=0,
                            axis_claim="clean",
                            pass_provenance="CI",
                            terminal_state=TerminalState.UNADJUDICATED,
                            evidence_class="clean_pass",
                            ts=ts,
                            version_sensitive=False,
                            repo_root=str(ledger_root.resolve()),
                        )
                        ledger_append(ledger_root, row)
                        existing.add((clean_fp, base, head, ""))
                        rows_written += 1
                return rows_written

            for f in findings_to_write:
                key = self._finding_suppression_key(f)
                if (f.fingerprint, base, head, key) in existing:
                    continue
                evidence = f.error or f.description or "confirmed_finding"
                ct = derive_claim_type(f.source)
                row = self._build_ledger_row(
                    fingerprint=f.fingerprint,
                    file=f.file,
                    line=f.line_range[0] if f.line_range else 0,
                    axis_claim=ct.type,
                    pass_provenance=f.source,
                    terminal_state=TerminalState.UNADJUDICATED,
                    evidence_class=evidence,
                    ts=ts,
                    version_sensitive=ct.version_sensitive,
                    repo_root=str(ledger_root.resolve()),
                    backend=f.backend,
                    suppression_key=key,
                )
                ledger_append(ledger_root, row)
                existing.add((f.fingerprint, base, head, key))
                rows_written += 1

            return rows_written

        except (OSError, yaml.YAMLError, UnicodeDecodeError, AttributeError, TypeError) as exc:
            msg = f"CI: ledger write failure (degraded to warning): {exc}"
            self._state.infra_errors.append(msg)
            print(msg, file=sys.stderr)
            return 0

    def _suppress_known_findings(self) -> None:
        """Suppress ordinary known/pinned/style findings; native survivors stay blocking.

        D-23: Reads ledger via resolve_ledger_root, loads gate.yaml pinned_paths
        and style_downgrade, then for each CONFIRMED finding:
          - matching claim-bound L1 ruling or legacy non-L1 fingerprint -> DISMISSED
          - file matches pinned_paths glob -> DISMISSED
          - source in style_downgrade.pass_names or description matches keyword -> STYLE
        Fail-open: ledger read failure or missing gate.yaml silently degrades.
        """
        import sys
        from pathlib import PurePath

        import yaml

        from .ledger import (
            ci_suppression_authority,
            resolve_ledger_root,
        )

        # --- Load gate.yaml config (tolerant, fail-open) ---
        pinned_paths: list[str] = []
        style_pass_names: list[str] = []
        style_keywords: list[str] = []
        try:
            gate_data = self._trusted_gate_data()  # #141
            if isinstance(gate_data, dict):
                pp = gate_data.get("pinned_paths", [])
                if isinstance(pp, list):
                    pinned_paths = [str(p) for p in pp if isinstance(p, str)]
                sd = gate_data.get("style_downgrade", {})
                if isinstance(sd, dict):
                    pn = sd.get("pass_names", [])
                    if isinstance(pn, list):
                        style_pass_names = [str(s) for s in pn if isinstance(s, str)]
                    kw = sd.get("keywords", [])
                    if isinstance(kw, list):
                        style_keywords = [str(k) for k in kw if isinstance(k, str)]
        except (
            OSError,
            ValueError,
            yaml.YAMLError,
            UnicodeDecodeError,
            AttributeError,
            TypeError,
        ) as exc:
            msg = f"CI: gate.yaml read for suppression failed (fail-open): {exc}"
            self._state.infra_errors.append(msg)
            print(msg, file=sys.stderr)

        # --- Load terminal rulings from the ledger ---
        known_fps: set[str] = set()
        scoped_rulings: set[tuple[str, str]] = set()
        try:
            ledger_root = resolve_ledger_root(self.cwd)
            known_fps, scoped_rulings = ci_suppression_authority(ledger_root)
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            msg = f"CI: ledger read for suppression failed (fail-open): {exc}"
            self._state.infra_errors.append(msg)
            print(msg, file=sys.stderr)

        # --- Apply suppression to each CONFIRMED finding ---
        for f in self._state.findings:
            if f.disposition != Disposition.CONFIRMED:
                continue

            if is_mutation_survivor(f):
                continue

            # 1. L1 must match the reviewed diff and the exact claim.
            if f.source == "L1":
                key = self._finding_suppression_key(f)
                ledger_matched = bool(key) and (f.fingerprint, key) in scoped_rulings
            else:
                ledger_matched = f.fingerprint in known_fps
            if ledger_matched:
                f.disposition = Disposition.DISMISSED
                authority = "known terminal ruling" if f.source == "L1" else "known terminal fingerprint"
                self._state.infra_errors.append(f"ledger: suppressed {f.fingerprint} ({authority})")
                continue

            # 2. Pinned path
            matched_pin = None
            for pattern in pinned_paths:
                if PurePath(f.file).match(pattern):
                    matched_pin = pattern
                    break
            if matched_pin is not None:
                f.disposition = Disposition.DISMISSED
                self._state.infra_errors.append(
                    f"pinned_paths: suppressed {f.fingerprint} ({matched_pin} matched {f.file})"
                )
                continue

            # 3. Style downgrade
            if style_pass_names and f.source in style_pass_names:
                f.disposition = Disposition.STYLE
                self._state.infra_errors.append(
                    f"style_downgrade: downgraded {f.fingerprint} (pass_name {f.source})"
                )
                continue
            if style_keywords:
                # Attribution tags are not part of the finding text.
                desc_lower = strip_lens_tag(f.description).lower()
                for kw in style_keywords:
                    if kw.lower() in desc_lower:
                        f.disposition = Disposition.STYLE
                        self._state.infra_errors.append(
                            f"style_downgrade: downgraded {f.fingerprint} (keyword {kw})"
                        )
                        break

        # Pinned-path suppression must ALSO cover COVERAGE findings (gemini B-1):
        # they are UNCERTAIN (not CONFIRMED), so the loop above skips them, but
        # _count_coverage_gaps counts source=="COVERAGE" with disposition !=
        # DISMISSED -- a pinned-path COVERAGE finding would otherwise still
        # block. Set those to DISMISSED so a pinned path genuinely stops
        # blocking.
        if pinned_paths:
            for f in self._state.findings:
                if f.source != "COVERAGE" or f.disposition == Disposition.DISMISSED:
                    continue
                for pattern in pinned_paths:
                    if PurePath(f.file).match(pattern):
                        f.disposition = Disposition.DISMISSED
                        self._state.infra_errors.append(
                            f"pinned_paths: suppressed coverage gap {f.fingerprint} ({pattern} matched {f.file})"
                        )
                        break

    def _get_commit_message(self) -> str:
        """Read the current commit message (worktree-safe).

        Uses git rev-parse --git-path COMMIT_EDITMSG to resolve the
        correct path (worktree-safe: .git may be a file, not a dir).
        Falls back to git log -1 --format=%B for post-commit / CI.
        Returns empty string on any failure (with logger.warning).
        """
        import subprocess as _sp

        logger = logging.getLogger("code_forge")
        source_root = self._source_root()

        try:
            result = _sp.run(
                ["git", "rev-parse", "--git-path", "COMMIT_EDITMSG"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                cwd=str(source_root),
            )
            if result.returncode == 0:
                path = Path(result.stdout.strip())
                if not path.is_absolute():
                    path = source_root / path
                if path.exists():
                    return path.read_text(encoding="utf-8").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("FIXVAL: COMMIT_EDITMSG read failed: %s", exc)

        # Fallback: git log -1 for post-commit / CI
        try:
            result = _sp.run(
                ["git", "log", "-1", "--format=%B"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                cwd=str(source_root),
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("FIXVAL: git log fallback failed: %s", exc)

        return ""

    def _run_exec_falsifier(self) -> None:
        """Phase 53a EXEC-FALSIFY: execute the declared test command.

        Runs ExecFalsifier against the reviewed tree (cwd). Evidence is
        asymmetric per EXEC-03:
          - FAIL_BEFORE strengthens the basis of confirmed L1 findings
            (recorded on State.exec_evidence; SARIF/_build_run threads it
            into derive_basis for every finding -- derive_basis itself
            gates L1-CONFIRMED-only).
          - PASS_AFTER is receipt-level ONLY: saved to State.exec_evidence,
            never alters finding dispositions or basis.
          - TIMEOUT/UNAVAILABLE: saved to State.exec_evidence as an
            explicit disclosure that never reads as clean.
        Tier gate (EXEC-02) lives inside ExecFalsifier: non-DECLARED
        manifests return UNAVAILABLE without spawning a subprocess.
        """
        from .exec_falsify import ExecFalsifier

        falsifier = ExecFalsifier(
            manifest=self._state.env_manifest,
            timeout_seconds=self.exec_falsify_timeout,
            command=self.exec_falsify_command,
        )
        evidence = falsifier.run(self.cwd)
        self._state.exec_evidence = evidence.to_dict()
        # EXEC-03 asymmetry: a FAIL_BEFORE execution result is itself a
        # deterministic finding that blocks the verdict. PASS_AFTER is only
        # receipt-level; TIMEOUT/UNAVAILABLE do not create findings.
        if evidence.status.value == "fail_before":
            self._state.findings.append(
                StateFinding(
                    id="exec-falsify-fail_before",
                    fingerprint="exec-falsify-fail_before",
                    source="EXEC",
                    disposition=Disposition.CONFIRMED,
                    file="<exec-falsify>",
                    line_range=[0],
                    description="declared test/build command failed before review verdict: %s"
                    % (evidence.command_argv or evidence.command),
                    evidence_files=[],
                )
            )
        if (
            evidence.status.value == "unavailable"
            and evidence.exit_code is not None
            and evidence.exit_code < 0
        ):
            # A signal-killed check (OOM kill, external SIGKILL) is UNAVAILABLE,
            # not a finding. Name the reason where the CI summary and state.json
            # show infra errors; non-convergence is then diagnosed as category D
            # (infrastructure). TIMEOUT and tier-gate UNAVAILABLE add no infra error.
            note = "exec-falsify: %s (exit_code=%d)" % (evidence.reason, evidence.exit_code)
            if note not in self._state.infra_errors:
                self._state.infra_errors.append(note)
        self._persist_state()
        progress.emit(
            f"exec-falsify: status={evidence.status.value} duration={evidence.duration_s:.1f}s"
        )
        # State.exec_evidence threads through SARIF/receipt basis for any
        # L1-CONFIRMED strengthening; the EXEC finding above carries the
        # verdict-blocking failure independently.

    def _trusted_packs_root(
        self, gate_config: dict, dest: Path, *, blocking: bool = True
    ) -> Path | None:
        """#150: repo-local packs that can block come from the trusted root
        (outside config root or review baseline), copied into ``dest``; the
        reviewed tree's ``.code-forge/packs`` is never used. Built-in packs
        need no copy (and no git). None (with an infra error) when the
        trusted copy cannot be verified."""
        from .gate_check import UntrustedGateConfigError, materialize_trusted_packs
        from .rulepack import discover_packs

        names = gate_config.get("rulepacks", []) or []
        builtin = set(discover_packs(dest, local_root=dest / "none"))
        # #177: a name listed twice is copied once (a second mkdir would
        # refuse every trusted pack and drop all blocking findings).
        local = (
            list(dict.fromkeys(n for n in names if n not in builtin)) if isinstance(names, list) else []
        )
        if not local:
            return dest
        try:
            root, notes = materialize_trusted_packs(
                config_root=self._test_config_root(),
                source_root=self._source_root(),
                base_sha=self.resolved_review.base_sha,
                allow_untracked=self.mode is not Mode.CI,
                names=local,
                dest=dest,
            )
        except (OSError, UntrustedGateConfigError) as exc:
            self._state.infra_errors.append(f"rulepack: trusted packs refused: {exc}")
            if blocking and self.mode is Mode.CI:
                # #157/#189: any refusal (outside root, baseline content such as
                # a symlinked pack, or a git show timeout/failure) leaves
                # rulepacks_blocking unmeasured; CI FAILs with the reason.
                self._note_trusted_config_refusal(f"trusted rule packs refused: {exc}")
            return None
        self._state.infra_errors.extend(notes)
        return root

    def _run_trusted_advisory_rulepack(self, runner, diff_text: str, gate_config: dict) -> list:
        """#150: the advisory rule-pack axis with the pack list from the
        trusted gate and repo-local pack contents copied from the trusted
        root, as the blocking phase does. Advisory: a refused trusted copy
        or an unreadable trusted gate is an infra note and no findings,
        never a CI verdict change."""
        if isinstance(gate_config, Exception):
            self._state.infra_errors.append(f"rulepack: failed to load trusted gate.yaml: {gate_config}")
            return []
        with tempfile.TemporaryDirectory(prefix="forge-trusted-packs-") as packs_dir:
            packs_root = self._trusted_packs_root(gate_config, Path(packs_dir), blocking=False)
            if packs_root is None:
                return []
            kwargs = {"gate_config": gate_config, "packs_root": packs_root}
            if self.source_root is not None:
                kwargs["execution_root"] = self._source_root()
            return runner.run(diff_text, self.cwd, **kwargs)

    def _run_rulepack_blocking_phase(self) -> list[StateFinding]:
        """Pre-convergence bridge for blocking-promoted rulepack rules.

        Rules named in gate.yaml `rulepacks_blocking` are converted from
        advisory RulepackRunner findings into genuine StateFindings with
        source=RULEPACK and disposition=CONFIRMED, causing them to block
        the review verdict and reset the cycle counter.
        """
        from .rulepack import RulepackRunner

        try:
            gate_config = self._trusted_gate_data()  # #141: not the reviewed tree's copy
        except Exception:  # noqa: BLE001 - no config means no rulepack, by design
            return []

        blocking_ids = gate_config.get("rulepacks_blocking", [])
        if not blocking_ids:
            return []

        runner = RulepackRunner()
        runner.source_files = list(self._executable_source_files())
        with tempfile.TemporaryDirectory(prefix="forge-trusted-packs-") as packs_dir:
            packs_root = self._trusted_packs_root(gate_config, Path(packs_dir))
            if packs_root is None:
                return []
            if self.source_root is None:
                advisories = runner.run(
                    self.resolved_review.git_diff or "",
                    self.cwd,
                    gate_config=gate_config,
                    packs_root=packs_root,
                )
            else:
                advisories = runner.run(
                    self.resolved_review.git_diff or "",
                    self.cwd,
                    execution_root=self._source_root(),
                    gate_config=gate_config,
                    packs_root=packs_root,
                )
        self._state.infra_errors.extend(runner.infra_errors)

        findings: list[StateFinding] = []
        for adv in advisories:
            # Advisory id format: rulepack:{pack}:{file}:{line}:{rule_id}
            parts = adv.id.split(":")
            if len(parts) < 3:
                continue
            rule_id = parts[-1]
            if rule_id not in blocking_ids:
                continue
            pack_name = parts[1]
            file = adv.file
            line = adv.line_range[0] if adv.line_range else 0
            desc = adv.description
            fingerprint = "rulepack:{}:{}:{}:{}:{}".format(
                pack_name,
                rule_id,
                file,
                line,
                hashlib.sha256(desc.encode("utf-8")).hexdigest()[:12],
            )
            findings.append(
                StateFinding(
                    id=fingerprint,
                    fingerprint=fingerprint,
                    source="RULEPACK",
                    disposition=Disposition.CONFIRMED,
                    file=file,
                    line_range=list(adv.line_range),
                    description=desc,
                )
            )
        return findings

    def _run_advisory_axes(self) -> None:
        """Post-convergence dispatch point for advisory axes.

        Iterates self.advisory_runners, calls runner.run() on each,
        and extends self._advisories with results. Advisory findings
        are stored in self._advisories (list[AdvisoryFinding]), completely
        separate from self._state.findings (list[StateFinding]).
        """
        diff_text = self.resolved_review.git_diff or ""
        executable_files = self._executable_source_files()
        # Inject source_files for runners that support it (no git dependency).
        for runner in self.advisory_runners:
            if hasattr(runner, "source_files"):
                runner.source_files = list(executable_files)
            if hasattr(runner, "registry"):
                runner.registry = self.registry
            if hasattr(runner, "_runtime_runner"):
                from .runtime import RuntimeRunner as _RuntimeRunner

                for candidate in self.advisory_runners:
                    if isinstance(candidate, _RuntimeRunner):
                        runner._runtime_runner = candidate
                        break
        from .cross_repo_impact import CrossRepoImpactRunner
        from .graph_triage import GraphTriageRunner
        from .rulepack import RulepackRunner

        # #150: advisory axes take gate.yaml keys (graph_triage.*, rulepacks)
        # and repo-local pack contents from the trusted gate, never the
        # reviewed tree. No trusted gate -> built-in defaults ({}).
        # An unreadable/invalid trusted gate is passed on as the error, not
        # {}: defaults could re-enable an axis the operator disabled.
        try:
            trusted_gate = self._trusted_gate_data()
        except Exception as exc:  # noqa: BLE001 - each axis reports it
            trusted_gate = exc

        for runner in self.advisory_runners:
            try:
                if isinstance(runner, GraphTriageRunner) and type(runner).run is GraphTriageRunner.run:
                    findings = runner.run(
                        diff_text,
                        self._source_root(),
                        config_root=self.cwd,
                        gate_config=trusted_gate,
                    )
                elif isinstance(runner, RulepackRunner) and type(runner).run is RulepackRunner.run:
                    findings = self._run_trusted_advisory_rulepack(runner, diff_text, trusted_gate)
                elif isinstance(runner, CrossRepoImpactRunner):
                    # Graph identity belongs to the source repository, not private state storage.
                    findings = runner.run(diff_text, self._source_root())
                else:
                    findings = runner.run(diff_text, self.cwd)
                self._advisories.extend(findings)
            except Exception as exc:  # noqa: BLE001
                self._state.infra_errors.append(
                    f"advisory runner failed: {exc!r}\n{traceback.format_exc()}"
                )
            # Collect infra_errors from runners that track them.
            if hasattr(runner, "infra_errors"):
                self._state.infra_errors.extend(runner.infra_errors)

    def _serialize_advisories(self) -> None:
        """Write advisory findings to advisory-findings.json.

        Separate file from review-state.json. Uses tmp+replace atomic
        pattern matching state.py convention.
        """
        if not self._advisories:
            return
        out_dir = self.cwd / ".code-forge"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / "advisory-findings.json"
        tmp_path = out_path.with_suffix(".tmp")
        data = [asdict(f) for f in self._advisories]
        tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp_path.replace(out_path)

    def _display_smoke_status(self) -> None:
        """Print the RUNTIME smoke status block to stderr.

        Precondition: only called when a RuntimeRunner is in advisory_runners.

        Three cases:
          (a) runtime-smoke-summary finding: display verified/unverified counts.
          (b) runtime-skipped finding: print UNVERIFIED (axis skipped: reason).
          (c) neither: print "smoke: no runtime surfaces detected" fallback.

        Always prints -- silence never reads as verified.
        Called BEFORE the early-return guard in _display_advisories so an
        empty _advisories list does not suppress the smoke status.
        """
        from .runtime import RuntimeRunner as _RuntimeRunner

        # Only print when a RuntimeRunner is present in advisory_runners.
        has_runtime = any(isinstance(r, _RuntimeRunner) for r in self.advisory_runners)
        if not has_runtime:
            return

        print(file=sys.stderr)
        print("--- Smoke Status ---", file=sys.stderr)

        # Case (a): summary finding
        for f in self._advisories:
            if f.id == "runtime-smoke-summary":
                print(f.description, file=sys.stderr)
                return

        # Case (b): skipped finding
        for f in self._advisories:
            if f.id == "runtime-skipped":
                desc = f.description
                prefix = "RUNTIME axis SKIPPED: "
                reason = desc.removeprefix(prefix)
                print(
                    f"smoke: UNVERIFIED (axis skipped: {reason})",
                    file=sys.stderr,
                )
                return

        # Case (c): fallback -- no summary and no skipped finding
        print("smoke: no runtime surfaces detected", file=sys.stderr)

    def _display_advisories(self) -> None:
        """Display advisory findings on stderr after separator.

        Smoke status is always printed first when a RuntimeRunner is
        present, before the early-return guard. The generic advisory loop
        skips runtime-smoke-summary and runtime-skipped findings to avoid
        double-printing.

        Each generic finding formatted as: [AXIS] file:line_range - description
        """
        # smoke status ALWAYS prints when RuntimeRunner is present,
        # even when _advisories is empty (before early-return guard).
        self._display_smoke_status()

        # IDs exclusively displayed by _display_smoke_status -- skip in generic loop.
        _RUNTIME_EXCLUSIVE_IDS = {"runtime-smoke-summary", "runtime-skipped"}

        if not self._advisories:
            return
        print(file=sys.stderr)
        print("--- Advisory ---", file=sys.stderr)
        for f in self._advisories:
            if f.id in _RUNTIME_EXCLUSIVE_IDS:
                continue
            line_str = (
                "%d-%d" % (f.line_range[0], f.line_range[1])
                if len(f.line_range) == 2
                else str(f.line_range)
            )
            print(
                f"[{f.axis}] {f.file}:{line_str} - {f.description}",
                file=sys.stderr,
            )

    @staticmethod
    def _slice_history_identity(finding: StateFinding) -> str | None:
        """Track acquired L1 claims independently of their public ID suffix."""
        if finding.source != "L1":
            return None
        # The reviewer JSON boundary emits l1-{pass}-{fingerprint} for a
        # singleton and may append a slice suffix when siblings coexist.
        # Both carry exact claim evidence; custom legacy IDs keep bucket
        # behavior unless already marked as independently acquired slices.
        acquired_singleton = finding.id.startswith("l1-") and finding.id.endswith(
            f"-{finding.fingerprint}"
        )
        if not acquired_singleton and "-slice-" not in finding.id:
            return None
        claim = (
            finding.fingerprint,
            finding.file,
            finding.line_range,
            finding.description,
            finding.excerpt,
            finding.severity,
        )
        return hashlib.sha256(json.dumps(claim, separators=(",", ":")).encode()).hexdigest()

    @classmethod
    def _slice_history_dispositions(cls, findings: list[StateFinding]) -> dict[str, str]:
        out: dict[str, Disposition] = {}
        for finding in findings:
            identity = cls._slice_history_identity(finding)
            if identity is None:
                continue
            prior = out.get(identity)
            if prior is None or cls._disposition_rank(finding.disposition) > cls._disposition_rank(
                prior
            ):
                out[identity] = finding.disposition
        return {key: value.value for key, value in out.items()}

    def _slice_jitter_adjacent_lines(
        self,
        findings: list[StateFinding],
        bucket_counts: dict[str, int],
        history: list[dict],
        slice_history: list[dict[str, str]],
    ) -> list[int]:
        if len(findings) != 1:
            return []
        finding = findings[0]
        line_range = finding.line_range
        if (
            finding.disposition != Disposition.CONFIRMED
            or finding.source != "L1"
            or not finding.id.startswith("l1-")
            or "-slice-" in finding.id
            or not finding.id.endswith(f"-{finding.fingerprint}")
            or bucket_counts.get(finding.fingerprint) != 1
            or finding.severity != "P3"
            or not isinstance(line_range, list)
            or len(line_range) != 2
            or line_range[0] != line_range[1]
        ):
            return []
        line = line_range[0]
        candidates: dict[str, int] = {}
        for adjacent in (line - 1, line + 1):
            identity = self._slice_history_identity(replace(finding, line_range=[adjacent, adjacent]))
            if identity is not None:
                candidates[identity] = adjacent
        if len(candidates) != 2:
            return []
        fingerprint = finding.fingerprint
        anchor: str | None = None
        far_identity: str | None = None
        for row, slices in zip(reversed(history), reversed(slice_history), strict=True):
            if anchor is not None:
                # Only a same-source prior confirmation on the far side of the
                # anchor would make this a second step in the same direction.
                if (
                    far_identity is not None
                    and (not is_host_round(row) or row.get("source_hash") == self.source_hash)
                    and slices.get(far_identity) == Disposition.CONFIRMED.value
                ):
                    return []
                continue
            if is_host_round(row):
                phase_status = row.get("phase_status")
                acquisition_failures = row.get("acquisition_failures")
                if (
                    row.get("source_hash") != self.source_hash
                    or not isinstance(phase_status, dict)
                    or phase_status.get("l1") != "returned"
                    or row.get("clean_credit_action") in ("unavailable", "evidence_rejected")
                    or not isinstance(acquisition_failures, list)
                    or acquisition_failures
                ):
                    # An unobserved host round is not a missed report: L1 did
                    # not return, or its evidence was unavailable or rejected.
                    return []
            l1 = row.get("l1_fingerprints")
            dispositions = row.get("dispositions")
            fixed = row.get("fixed_fingerprints", [])
            failures = row.get("falsify_protocol_failures", [])
            slice_failures = row.get("slice_candidate_protocol_failures", [])
            if (
                not isinstance(l1, list)
                or not isinstance(dispositions, dict)
                or not isinstance(fixed, list)
                or not isinstance(failures, list)
                or not isinstance(slice_failures, list)
            ):
                return []
            if fingerprint in failures or any(identity in slice_failures for identity in candidates):
                return []
            if not (
                fingerprint in l1
                or fingerprint in dispositions
                or fingerprint in fixed
                or any(identity in slices for identity in candidates)
            ):
                continue
            if l1.count(fingerprint) != 1:
                return []
            # A jittered report can only inherit recurrence from the most
            # recent mention: it must be a singleton confirmed claim on one
            # adjacent line, not a changed declaration, non-confirm, or
            # ambiguous bucket.
            if dispositions.get(fingerprint) != Disposition.CONFIRMED.value:
                return []
            confirmed = [i for i in candidates if slices.get(i) == Disposition.CONFIRMED.value]
            if len(confirmed) != 1:
                return []
            anchor = confirmed[0]
            far_identity = self._slice_history_identity(
                replace(finding, line_range=[2 * candidates[anchor] - line] * 2)
            )
        if anchor is None:
            return []
        return [candidates[anchor]]

    def _frozen_post_image(self) -> dict[str, dict[int, str]]:
        """Frozen hunk post-image from _receipt_diff, qualified for cross-repo paths."""
        diff_text = self._receipt_diff() or ""
        if not diff_text:
            return {}
        from .verify import _diff_validation_context

        post_image, _hunks, _exempt = _diff_validation_context(diff_text)
        return post_image

    @staticmethod
    def _excerpt_span_covers(
        finding: StateFinding,
        adjacent_line: int,
        post_image: dict[str, dict[int, str]],
    ) -> bool:
        """Exact, non-blank, unique multi-line quote covering both lines.

        Stricter than ordinary receipt evidence because jitter credit can
        avoid RESET; trailing spaces match only when the source has them.
        """
        excerpt = finding.excerpt
        if not isinstance(excerpt, str) or not excerpt.strip():
            return False
        quoted = excerpt.removesuffix("\n").split("\n")
        if len(quoted) < 2 or not all(line.strip() for line in quoted):
            return False
        source = post_image.get(finding.file)
        if not source:
            return False
        starts = [
            start
            for start in sorted(source)
            if all(source.get(start + offset) == quoted[offset] for offset in range(len(quoted)))
        ]
        if len(starts) != 1:
            return False
        span_start = starts[0]
        span_end = span_start + len(quoted) - 1
        line = finding.line_range[0]
        return span_start <= line <= span_end and span_start <= adjacent_line <= span_end

    @staticmethod
    def _slice_snapshot(row: dict) -> dict:
        data = row.get("slice_candidate_dispositions")
        if not isinstance(data, dict):
            return {}
        return {key: disp for key, disp in data.items() if isinstance(disp, str)}

    @staticmethod
    def _unsliced_protocol_snapshot(row: dict) -> list[str]:
        combined = row.get("falsify_protocol_failures", [])
        if not isinstance(combined, list):
            # Legacy non-host rows can bypass the host row shape checks.
            raise CorruptedStateError("invalid falsifier protocol failure identity")
        unsliced = row.get("unsliced_falsify_protocol_failures")
        if isinstance(unsliced, list) and all(isinstance(fp, str) and fp in combined for fp in unsliced):
            return unsliced
        # Old mixed rows cannot identify both owners; retain the previous
        # conservative reset when no usable separated record is available.
        return combined

    @staticmethod
    def _unsliced_snapshot(row: dict) -> dict[str, str]:
        summary = row.get("dispositions", {})
        if "unsliced_dispositions" not in row:
            # Earlier draft snapshots identify individual sliced claims but
            # cannot attribute the fingerprint summary to either population.
            return {} if "slice_candidate_dispositions" in row else summary
        data = row["unsliced_dispositions"]
        if not isinstance(data, dict):
            return {}
        # Respect fingerprints removed by the host's history/credit rules.
        return {fp: disp for fp, disp in data.items() if fp in summary and isinstance(disp, str)}

    @staticmethod
    def _disposition_rank(disp: Disposition) -> tuple[int, str]:
        if disp is Disposition.CONFIRMED:
            rank = 5
        elif disp is Disposition.UNCERTAIN:
            rank = 4
        elif disp is Disposition.FIXED:
            rank = 3
        elif disp is Disposition.STYLE:
            rank = 2
        elif disp is Disposition.DISMISSED:
            rank = 1
        else:
            rank = 0
        return (rank, str(disp.value))

    @classmethod
    def _dominant_dispositions_by_fp(cls, findings: list[StateFinding]) -> dict[str, Disposition]:
        """Order-invariant bucket summary when multiple candidates share a fingerprint."""
        out: dict[str, Disposition] = {}
        for f in findings:
            prev = out.get(f.fingerprint)
            if prev is None or cls._disposition_rank(f.disposition) > cls._disposition_rank(prev):
                out[f.fingerprint] = f.disposition
        return out

    def _merge_findings(
        self,
        l0_findings: list[StateFinding],
        l1_findings: list[StateFinding],
        l2_findings: list[StateFinding] | None = None,
        e2e_findings: list[StateFinding] | None = None,
        coverage_findings: list[StateFinding] | None = None,
        rulepack_findings: list[StateFinding] | None = None,
    ) -> list[StateFinding]:
        """Merge L0 + L1 + L2 + E2E + COVERAGE + RULEPACK.

        FP-04: L0/rulepack wins on fingerprint conflict over lower layers,
        while distinct L1 candidate claims sharing a location fingerprint
        coexist under their own candidate identity instead of overwriting
        an adjudicated sibling verdict.
        """
        merged: dict[tuple, StateFinding] = {}
        # coverage + e2e lowest priority: insert first so l2/l1/l0 win.
        for f in coverage_findings or []:
            merged[("fp", f.fingerprint)] = f
        for f in e2e_findings or []:
            merged[("fp", f.fingerprint)] = f
        for f in l2_findings or []:
            merged[("fp", f.fingerprint)] = f
        # An unadjudicated duplicate of the same candidate cannot erase an
        # earlier L1 outcome, while distinct candidate IDs/claims both survive.
        failed_ids = {id(f) for f in self._falsify_failed_findings}
        l1_selected: dict[tuple[str, str, str], StateFinding] = {}
        for f in l1_findings:
            l1_key = (
                (f.source, f.id, f.description)
                if f.source == "L1" and "-slice-" in f.id
                else (f.source, f.fingerprint, "")
            )
            previous = l1_selected.get(l1_key)
            if previous is not None and id(f) in failed_ids and id(previous) not in failed_ids:
                continue
            l1_selected[l1_key] = f
        for f in l1_selected.values():
            merged.pop(("fp", f.fingerprint), None)
        for l1_key, f in l1_selected.items():
            merged[("l1", *l1_key)] = f
        for f in l0_findings:
            for k in [k for k, v in merged.items() if v.fingerprint == f.fingerprint]:
                merged.pop(k, None)
            merged[("fp", f.fingerprint)] = f
        for f in rulepack_findings or []:
            for k in [k for k, v in merged.items() if v.fingerprint == f.fingerprint]:
                merged.pop(k, None)
            merged[("fp", f.fingerprint)] = f
        return list(merged.values())

    def _apply_promotion_stickiness(self, findings: list[StateFinding]) -> list[StateFinding]:
        """DISPO-05: promoted UNCERTAIN sticks against L0 re-detect.

        If a finding was promoted to UNCERTAIN in a prior round
        (fix_attempts >= max and disposition was UNCERTAIN), preserve
        UNCERTAIN even if L0 re-detected it as CONFIRMED this round.
        """
        for f in findings:
            fp = f.fingerprint
            attempts = self._state.fix_attempts.get(fp, 0)
            if attempts >= self.max_fix_attempts:
                # Check prior round for promotion evidence
                prior_was_uncertain = False
                history = (
                    self._product_history(prior=True)
                    if self._host_attempt_round is not None or self._host_receipt_active()
                    else self._product_history()
                )
                if history:
                    identity = self._slice_history_identity(f)
                    if identity is None:
                        prior = self._unsliced_snapshot(history[-1]).get(fp)
                    else:
                        prior = self._slice_snapshot(history[-1]).get(identity)
                    if prior == "UNCERTAIN":
                        prior_was_uncertain = True
                if prior_was_uncertain:
                    f.disposition = Disposition.UNCERTAIN
        return findings

    # Terminal dispositions that stick across rounds when a finding is
    # re-reported at the same location.  FIXED is excluded because a
    # re-reported finding after a fix is a genuine regression.
    # Built from the enum members rather than written as literals: the
    # values stored in round_history are Disposition(...).value, so a
    # rename of either member would silently stop matching if this set
    # carried its own copy of the strings.
    _STICKY_TERMINAL_DISPOSITIONS: frozenset = frozenset(
        {
            Disposition.DISMISSED.value,
            Disposition.STYLE.value,
        }
    )

    def _apply_dismissed_stickiness(self, findings: list[StateFinding]) -> list[StateFinding]:
        """Carry forward DISMISSED/STYLE dispositions from prior rounds.

        Mutates the findings in place and returns the same list, so a
        caller holding a reference sees the updated dispositions. That
        is deliberate -- the state machine works on one set of finding
        objects per round and copying here would leave two versions of
        the same finding alive, with the caller's copy the stale one.
        Named "apply" rather than "with_" for the same reason.

        With location-stable fingerprints, a finding that was DISMISSED
        (human or falsifier) in a prior round and reappears with the same
        fingerprint should retain its terminal disposition rather than
        reverting to UNCERTAIN and resetting the clean-round counter.

        Search backward through the entire round_history, not just the
        most recent snapshot.  A model may skip restating a finding for
        one or more rounds (a "gap round"); only checking [-1] would
        lose the dismissal in that case.

        Semantics: the most recent round_history entry for the same
        fingerprint (legacy) or exact acquired L1 claim wins.  If that
        entry's disposition is terminal (DISMISSED/STYLE), it sticks.
        If a later round explicitly
        re-confirmed the finding (non-terminal disposition), that
        override is respected -- the earlier DISMISSED does not leak
        through a deliberate re-confirmation.
        """
        history = (
            self._product_history(prior=True)
            if self._host_attempt_round is not None or self._host_receipt_active()
            else self._product_history()
        )
        latest_disps: dict[str, str] = {}
        for snapshot in history:
            if "slice_candidate_dispositions" in snapshot and not isinstance(
                snapshot.get("unsliced_dispositions"), dict
            ):
                # The old mixed row reports an observation but cannot say
                # whose disposition it is. Do not reach past it for these
                # fingerprints; other fingerprints still have a normal gap.
                for fp in snapshot.get("dispositions", {}):
                    latest_disps.pop(fp, None)
            latest_disps.update(self._unsliced_snapshot(snapshot))
        latest_slices: dict[str, str] = {}
        dismissed_at = self._validated_hold_dismissed_slices()
        for snapshot in history:
            for identity, disp in self._slice_snapshot(snapshot).items():
                # Apply a HOLD only to a prior observation. The same round's
                # snapshot and later observations override the decision.
                carry_round = dismissed_at.get(identity)
                if carry_round is not None and snapshot["round"] < carry_round:
                    disp = Disposition.DISMISSED.value
                latest_slices[identity] = disp
        # HOLD decisions are persisted after the last review snapshot.
        # Sliced candidates share a bucket with distinct claims and must
        # not leak into the bucket map. An acquired singleton is one exact
        # claim, so its persisted override still reaches the unsliced
        # companion (a salvaged UNTRUSTED candidate) through the bucket key.
        latest_disps.update(
            (f.fingerprint, f.disposition.value)
            for f in self._state.findings
            if self._slice_history_identity(f) is None or "-slice-" not in f.id
        )
        # A current finding can carry a HOLD override only for a claim
        # observed in the last snapshot. A restored pre-upgrade finding
        # has usable content but cannot promote its old bucket ruling
        # to an exact claim ruling just because we can hash it now.
        last_claims = self._slice_snapshot(history[-1]) if history else {}
        hold_slices = {
            identity: disp
            for identity, disp in self._slice_history_dispositions(self._state.findings).items()
            if identity in last_claims
        }
        latest_slices.update(hold_slices)
        for f in findings:
            identity = self._slice_history_identity(f)
            prior = (
                latest_slices.get(identity) if identity is not None else latest_disps.get(f.fingerprint)
            )
            if prior in self._STICKY_TERMINAL_DISPOSITIONS:
                f.disposition = Disposition(prior)
        return findings

    def _l0_autofix_skipped(self, l0_findings: list[StateFinding]) -> list[str]:
        """Sorted L0 fingerprints whose every raw finding has a source autofix skips."""
        handled = {f.fingerprint for f in l0_findings if f.source not in self._AUTOFIX_SKIPPED_SOURCES}
        return sorted({f.fingerprint for f in l0_findings} - handled)

    def _append_round_snapshot(
        self,
        round_index: int,
        l0_findings: list[StateFinding],
        l1_findings: list[StateFinding],
        l2_findings: list[StateFinding] | None = None,
        e2e_findings: list[StateFinding] | None = None,
        rulepack_findings: list[StateFinding] | None = None,
    ) -> None:
        """Append per-round snapshot to round_history for STATE-05."""
        snapshot = {
            "round": round_index,
            "l0_fingerprints": [f.fingerprint for f in l0_findings],
            # #262: L0 fingerprints the autofix loop skips this round. Every raw
            # L0 finding with the fingerprint must have a skipped source; the
            # merged state keeps one finding per fingerprint and cannot tell.
            "l0_autofix_skipped": self._l0_autofix_skipped(l0_findings),
            "l1_fingerprints": [f.fingerprint for f in l1_findings],
            "l2_fingerprints": [f.fingerprint for f in (l2_findings or [])],
            "e2e_fingerprints": [f.fingerprint for f in (e2e_findings or [])],
            "rulepack_fingerprints": [f.fingerprint for f in (rulepack_findings or [])],
            "dispositions": {
                fp: disp.value
                for fp, disp in self._dominant_dispositions_by_fp(self._state.findings).items()
            },
            "fixed_fingerprints": [
                f.fingerprint for f in self._state.findings if f.disposition == Disposition.FIXED
            ],
        }
        slices = self._slice_history_dispositions(self._product_findings())
        if slices:
            snapshot["slice_candidate_dispositions"] = slices
            # The combined fingerprint summary remains for legacy readers.
            # Only this separated view can authorize unsliced inheritance.
            unsliced = [f for f in self._state.findings if self._slice_history_identity(f) is None]
            snapshot["unsliced_dispositions"] = {
                fp: disp.value for fp, disp in self._dominant_dispositions_by_fp(unsliced).items()
            }
        if self._host_attempt_round is not None:
            # A trusted collision must still seed history; source comes from
            # the host's StateFinding, never from reviewer JSON.
            trusted = {f.fingerprint for f in self._state.findings if f.source != "UNTRUSTED"}
            snapshot["untrusted_fingerprints"] = sorted(
                {f.fingerprint for f in self._state.findings if f.source == "UNTRUSTED"} - trusted
            )
            if any(value == "returned" for value in self._phase_status.values()):
                self._attempt_snapshot = snapshot
        else:
            self._state.round_history.append(snapshot)

    def _count(self, disposition: Disposition) -> int:
        """Count findings with a given disposition."""
        return sum(
            1 for f in reporting_product_findings(self._state.findings) if f.disposition == disposition
        )

    def _count_coverage_gaps(self) -> int:
        """Count active COVERAGE findings (per-file review gaps).

        A COVERAGE finding marks an in-scope file that no review layer
        examined. DISMISSED (human-waived) gaps do not count.
        """
        return sum(
            1
            for f in self._state.findings
            if f.source == "COVERAGE" and f.disposition != Disposition.DISMISSED
        )

    def _persist_state(self) -> None:
        """Write state.json to cwd/.code-forge/state.json."""
        state_path = self.cwd / ".code-forge" / "state.json"
        if self._state.verdict in (Verdict.PASS, Verdict.FAIL, Verdict.ESCALATED):
            # #107: a terminal verdict supersedes any earlier HOLD; a stale
            # "awaiting human disposition" next to PASS misleads readers.
            self._state.hold_reason = None
        try:
            self.host_attribution_state_sha256 = None
            if self.host_attribution is None and not self.capture_report_state:
                save_state(self._state, state_path)
            else:
                self.host_attribution_state_sha256 = save_state(
                    self._state, state_path, capture_sha256=True
                )
        except OSError:
            self._state.verdict = Verdict.FAIL
            self._state.converged = False
            raise

    def _unlink_mutation_result(self, result_path: Path) -> None:
        """Remove a mutation-result.json this round has consumed.

        Isolated in its own try/except so a delete failure is reported
        accurately instead of being folded into the caller's broader
        "failed to read" message.
        """
        try:
            result_path.unlink()
        except OSError as e:
            self._state.infra_errors.append(f"CI: failed to remove mutation-result.json: {e}")

    def _source_files(self) -> list[Path]:
        """Return source files from resolved review."""
        return self.resolved_review.source_files

    def _source_root(self) -> Path:
        """Return the source repository separately from private state storage.

        The reviewed paths are spelled from the checkout root, so a review
        started in a subdirectory still measures them there.
        """
        resolved_root = self.resolved_review.repo_root
        if resolved_root:
            return Path(resolved_root)
        return self.source_root if self.source_root is not None else self.cwd

    def _executable_source_files(self) -> list[Path]:
        """Project semantic scope onto entries with a reviewed post-image."""
        return executable_review_sources(
            self._source_files(), self.resolved_review.git_diff, self._source_root()
        )
