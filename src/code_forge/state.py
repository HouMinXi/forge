# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""state.json schema + IO.

Schema owned by 02-01. Subsequent sub-plans add fields ADDITIVELY (no rename,
no remove). Bump SCHEMA_VERSION on breaking change.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import warnings
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from ._duration import _failure_duration
from .disposition import DISPOSITION_PROTOCOL_VERSION, Disposition
from .errors import CorruptedStateError, SchemaVersionMismatchError
from .state_preserved import (  # re-exported: preserved-row validation (D-v11-1)
    _MUTATION_INFRA_FP as _MUTATION_INFRA_FP,
    _PRESERVED_III_FP as _PRESERVED_III_FP,
    _RECEIPT_AUDIT_FP as _RECEIPT_AUDIT_FP,
    _recurring_confirmed as _recurring_confirmed,
    _validate_preserved_dispositions as _validate_preserved_dispositions,
)
from .state_rows import (  # re-exported: host round-row shape, defined once
    HOST_ROUND_FIELDS as HOST_ROUND_FIELDS,
    _project_product_row as _project_product_row,
    is_host_round as is_host_round,
    validate_product_row_fingerprints,
)

SCHEMA_VERSION: int = 1
MUTATION_SURVIVOR_COUNTER_VERSION: int = 1
EARNED_WINDOW_VERSION = 1
ROUND_PHASES = ("l0", "rulepack", "l1", "l2", "e2e", "coverage")

# Canonical pass names (shared by receipt.py, outlet_c.py, sarif.py).
_PASS_NAMES = ("qodo", "expert", "adversarial")


@dataclass(frozen=True, slots=True)
class L1EvidenceGap:
    """Host-owned incomplete observation, not a fabricated code finding."""

    pass_name: str
    physical_send_id: str
    response_sha256: str
    slot_index: int | None
    reason: str
    # Optional on historic/unsupported incomplete records. Only a validated
    # explicit context-blocked association may populate it.
    finding_id: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.pass_name) is not str
            or self.pass_name not in _PASS_NAMES
            or type(self.physical_send_id) is not str
            or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", self.physical_send_id) is None
            or type(self.response_sha256) is not str
            or re.fullmatch(r"[0-9a-f]{64}", self.response_sha256) is None
            or (
                self.slot_index is not None
                and (type(self.slot_index) is not int or not 0 <= self.slot_index < 256)
            )
            or type(self.reason) is not str
            or self.reason
            not in (
                "unbound",
                "invalid_slot",
                "incomplete_envelope",
                "required_context_incomplete",
            )
            or (self.reason == "incomplete_envelope") != (self.slot_index is None)
            or (
                self.finding_id is not None
                and (
                    self.reason != "required_context_incomplete"
                    or type(self.finding_id) is not str
                    or not self.finding_id
                    or len(self.finding_id) > 512
                    or any(ord(char) < 32 for char in self.finding_id)
                )
            )
        ):
            raise ValueError("invalid host evidence gap")


def valid_evidence_gap_source(source_hash: object) -> bool:
    """The host gap format requires a genuine source-hash-shaped identity."""
    return type(source_hash) is str and re.fullmatch(r"[0-9a-f]{64}", source_hash) is not None


def validate_l1_evidence_gaps(gaps: tuple[L1EvidenceGap, ...]) -> None:
    if type(gaps) is not tuple or len(gaps) > 256 or any(type(gap) is not L1EvidenceGap for gap in gaps):
        raise ValueError("invalid host evidence gap collection")
    keys = {(g.physical_send_id, g.response_sha256, g.slot_index) for g in gaps}
    if len(keys) != len(gaps):
        raise ValueError("duplicate host evidence gap")
    ids = [gap.finding_id for gap in gaps if gap.finding_id is not None]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate host context-blocked finding identity")


HOST_EVIDENCE_GAPS_ABSENT = object()


@dataclass(frozen=True, slots=True)
class HostEvidenceValidation:
    """Shared result of host evidence gap/marker validation."""

    marker_invalid: bool
    marker_active: bool
    gaps_malformed: bool
    gaps_nonempty: bool
    gaps_missing_source: bool
    marker_missing_source: bool
    gaps_attest_pass: bool
    marker_attest_pass: bool


def validate_host_evidence_record(
    source_hash: object,
    gaps: object,
    marker: object,
    *,
    converged: bool = False,
    verdict: Verdict | None = None,
) -> HostEvidenceValidation:
    """Validate persisted host evidence gaps and completeness marker once.

    `gaps` is the persisted gap collection or HOST_EVIDENCE_GAPS_ABSENT when
    the field is absent. State load/save and raw verify share these rules so
    source identity and PASS-attestation checks cannot drift.
    """
    valid_source = valid_evidence_gap_source(source_hash)
    gaps_present = gaps is not HOST_EVIDENCE_GAPS_ABSENT
    gaps_malformed = gaps_present and type(gaps) not in (list, tuple)
    gaps_nonempty = gaps_present and not gaps_malformed and bool(gaps)
    gaps_requires_source = gaps_malformed or gaps_nonempty
    marker_invalid = type(marker) is not bool
    marker_active = marker_invalid or marker is True
    attest_pass = converged or verdict is Verdict.PASS
    return HostEvidenceValidation(
        marker_invalid=marker_invalid,
        marker_active=marker_active,
        gaps_malformed=gaps_malformed,
        gaps_nonempty=gaps_nonempty,
        gaps_missing_source=gaps_requires_source and not valid_source,
        marker_missing_source=marker_active and not valid_source,
        gaps_attest_pass=gaps_requires_source and attest_pass,
        marker_attest_pass=marker_active and attest_pass,
    )


def _raise_host_evidence_violations(validation: HostEvidenceValidation) -> None:
    if validation.gaps_missing_source:
        raise CorruptedStateError("host evidence gaps lack valid source identity")
    if validation.gaps_attest_pass:
        raise CorruptedStateError("unresolved host evidence cannot attest PASS")
    if validation.marker_invalid:
        raise CorruptedStateError("invalid host evidence record completeness marker")
    if validation.marker_missing_source:
        raise CorruptedStateError("host evidence record lacks valid source identity")
    if validation.marker_attest_pass:
        raise CorruptedStateError("incomplete host evidence record cannot attest PASS")
    if validation.gaps_malformed:
        raise CorruptedStateError("malformed host evidence gaps")


class PassOutcome(str, Enum):
    """Per-pass outcome derived from INFRA findings.

    Worst-outcome-wins ordering (most severe first):
      TIMEOUT > ERROR > SCHEMA_FAIL > INCOMPLETE > COMPLETED
    SKIPPED is reserved for future use (pass not attempted).
    """

    COMPLETED = "completed"
    TIMEOUT = "timeout"
    ERROR = "error"
    SCHEMA_FAIL = "schema_fail"
    INCOMPLETE = "incomplete"
    SKIPPED = "skipped"


_SEVERITY: dict[PassOutcome, int] = {
    PassOutcome.TIMEOUT: 0,
    PassOutcome.ERROR: 1,
    PassOutcome.SCHEMA_FAIL: 2,
    PassOutcome.INCOMPLETE: 3,
    PassOutcome.COMPLETED: 4,
}


class Mode(str, Enum):
    """Forge execution mode. Resolved by 02-05, consumed by 02-02."""

    LOCAL = "LOCAL"
    CI = "CI"


class Verdict(str, Enum):
    """Process verdict (terminal). Set by state machine on exit."""

    PASS = "PASS"
    FAIL = "FAIL"
    ESCALATED = "ESCALATED"
    PENDING = "PENDING"
    DELEGATED = "DELEGATED"
    UNRELIABLE = "UNRELIABLE"


class FindingDiagnosticKind(str, Enum):
    """Host-generated diagnostics that do not describe product defects."""

    PROVIDER_CAPACITY = "provider-capacity"
    CAPACITY_INCOMPLETE = "capacity-incomplete"
    # #114: the L2 mutation layer failed for infrastructure reasons. No
    # clean credit for the round, but not a product defect either.
    MUTATION_INFRA = "mutation-infra"


@dataclass
class StateFinding:
    """A single finding entry in state.json findings[].

    Named StateFinding (not Finding) to avoid conflict with Phase 1
    forge.parsers.base.Finding (parser-emitted record, different shape).
    Conversion: state machine in 02-02 maps parsers.base.Finding ->
    StateFinding.
    """

    id: str
    fingerprint: str
    source: Literal[
        "L0",
        "L1",
        "MUTANT",
        "E2E_CHECK",
        "COVERAGE",
        "INFRA",
        "FIXVAL",
        "EXEC",
        "RULEPACK",
        "UNTRUSTED",
    ]
    disposition: Disposition
    file: str
    line_range: list[int]
    description: str
    error: str | None = None
    anchor: dict | None = None
    evidence_files: list[str] | None = None
    is_timeout: bool = False
    # Backend that produced this finding. None for findings forge raises
    # itself (L0, MUTANT, INFRA); the ledger writer turns None into "".
    backend: str | None = None
    # Severity the reviewer assigned, "P0".."P3". None for findings forge
    # raises itself, which have no reviewer opinion to carry.
    #
    # Before this field existed, _severity_tier recovered severity by
    # looking for a "P1:" prefix on the description -- but an L1
    # description is "[qodo] <text>", so no L1 finding ever matched and
    # every one of them fell through to the source-based default. A P0
    # remote-execution finding and a P3 naming nit were indistinguishable
    # to the convergence gate, and the P3-only density path was
    # unreachable.
    severity: str | None = None
    # The finding's own quote. Envelope-level code_excerpts do not count.
    # A CONFIRMED finding with this empty is demoted to UNCERTAIN.
    excerpt: str | None = None
    # Why the falsifier reached its verdict. Empty when no falsifier ran.
    # A dismissed finding without this cannot be audited later.
    falsify_reasoning: str | None = None
    # Issue #46: set when the falsifier returned CONFIRMED but the host
    # could not bind this finding's own excerpt to the reviewed source.
    # Distinct from falsifier infra failure; blocks CI PASS and verify.
    evidence_downgrade: str | None = None
    # Set at trusted acquisition or verified completeness boundaries only.
    diagnostic_kind: FindingDiagnosticKind | None = None
    provider_failure: dict | None = None
    # Additive display-only label set at a receipt/schema/coverage producer.
    receipt_subtype: str | None = None
    # Host evidence for the summary, not part of the legacy provider payload.
    output_limit_reported: bool = False


def is_receipt_audit(finding: StateFinding) -> bool:
    """Identify metadata-only diagnostics, not untrusted product candidates."""
    return (
        finding.id == "RECEIPT_UNTRUSTED"
        and finding.source == "UNTRUSTED"
        and finding.disposition == Disposition.UNCERTAIN
    )


def provider_failure_snapshot(metadata: dict | None) -> dict | None:
    """Copy only acquired fields as plain JSON, excluding nested observations."""
    if type(metadata) is not dict:
        return None

    def scalar(value):
        if value is None or type(value) in (str, int, bool):
            return value
        if type(value) is float and math.isfinite(value):
            return value
        return None

    usage = metadata.get("usage")
    return {
        key: (
            {
                name: scalar(usage.get(name))
                for name in ("input_tokens", "output_tokens", "cached_input_tokens")
            }
            if type(usage) is dict
            else None
        )
        if key == "usage"
        else scalar(metadata.get(key))
        for key in ("kind", "duration_s", "exit_code", "stderr", "usage")
    }


def record_provider_failure(
    finding: StateFinding, error: Exception, *, include_private_details: bool = True
) -> None:
    """Retain actual invocation metadata; only typed truncation is capacity."""
    from .llm_invoke import LLMInvokeError, Usage

    if not isinstance(error, LLMInvokeError):
        return
    finding.is_timeout = error.is_timeout
    kind = error.kind
    if not include_private_details and (
        type(kind) is not str
        or kind
        not in {
            "audit_persistence_error",
            "bad_body",
            "conn",
            "credentials",
            "empty",
            "no_json",
            "protocol",
            "refusal",
            "send_deadline",
            "sse_body",
            "truncated",
        }
    ):
        kind = None
    finding.provider_failure = provider_failure_snapshot(
        {
            "kind": kind,
            "duration_s": _failure_duration(error),
            "exit_code": error.exit_code,
            "stderr": error.stderr if include_private_details else None,
            "usage": None
            if type(error.usage) is not Usage
            else {
                "input_tokens": error.usage.input_tokens,
                "output_tokens": error.usage.output_tokens,
                "cached_input_tokens": error.usage.cached_input_tokens,
            },
        }
    )
    if kind == "truncated":
        finding.diagnostic_kind = FindingDiagnosticKind.PROVIDER_CAPACITY
        finding.output_limit_reported = error.output_limit_reported is True


def _host_diagnostic_shape(finding: StateFinding) -> bool:
    return (
        all(
            type(value) is str
            for value in (finding.id, finding.fingerprint, finding.source, finding.file)
        )
        and finding.source == "INFRA"
        and finding.disposition is Disposition.CONFIRMED
        and type(finding.line_range) is list
        and finding.line_range == [0, 0]
        and all(type(line) is int for line in finding.line_range)
    )


def is_provider_capacity(finding: StateFinding) -> bool:
    """Only a typed diagnostic with the host producer structure qualifies."""
    if (
        type(finding.diagnostic_kind) is not FindingDiagnosticKind
        or finding.diagnostic_kind is not FindingDiagnosticKind.PROVIDER_CAPACITY
        or not _host_diagnostic_shape(finding)
        or type(finding.provider_failure) is not dict
        or type(finding.provider_failure.get("kind")) is not str
        or finding.provider_failure.get("kind") != "truncated"
    ):
        return False
    return any(
        finding.id == f"l1-{name}-{kind}-fail"
        and finding.fingerprint == f"{kind}-fail-{name}"
        and finding.file == file
        for name in _PASS_NAMES
        for kind, file in (("invoke", "<llm-invoke>"), ("spawn", "<spawn>"))
    )


def recorded_l1_truncation_recovery(findings: list[StateFinding]) -> dict[str, str]:
    """Map truncated passes to advice from their host records only."""
    records = {}
    for finding in findings:
        if finding.is_timeout is False and is_provider_capacity(finding):
            # Duplicate records may represent different chunks. An unknown
            # observation must not borrow the positive evidence of a sibling.
            records[finding.id] = (
                records.get(finding.id, True)
                and finding.file == "<llm-invoke>"
                and finding.output_limit_reported is True
            )
    recovery = {}
    for name in _PASS_NAMES:
        evidence = [
            records[key] for kind in ("invoke", "spawn") if (key := f"l1-{name}-{kind}-fail") in records
        ]
        if evidence:
            recovery[name] = "check-output-budget" if all(evidence) else "cause-unknown"
    return recovery


def is_provider_diagnostic(finding: StateFinding) -> bool:
    """Capacity acquisition and its independently validated incomplete proof."""
    return is_provider_capacity(finding) or (
        type(finding.diagnostic_kind) is FindingDiagnosticKind
        and finding.diagnostic_kind is FindingDiagnosticKind.CAPACITY_INCOMPLETE
        and finding.id == "RECEIPT_INVALID"
        and _host_diagnostic_shape(finding)
        and finding.file == "<receipt-evidence>"
        and re.fullmatch(r"receipt-[0-9a-f]{12}", finding.fingerprint) is not None
    )


def is_mutation_infra_diagnostic(finding: StateFinding) -> bool:
    """#114: the host-typed L2 infrastructure error (never a product finding)."""
    return (
        type(finding.diagnostic_kind) is FindingDiagnosticKind
        and finding.diagnostic_kind is FindingDiagnosticKind.MUTATION_INFRA
        and finding.id == "MUTATION_ERROR"
        and finding.fingerprint == "mutation-evidence-error"
        and finding.source == "INFRA"
    )


def reporting_product_findings(findings: list[StateFinding]) -> list[StateFinding]:
    """Shared product projection; raw findings remain available for diagnosis."""
    return [
        f
        for f in findings
        if not is_receipt_audit(f)
        and not is_provider_diagnostic(f)
        and not is_mutation_infra_diagnostic(f)
    ]


def derive_pass_outcomes(
    l1_findings: list[StateFinding],
) -> dict[str, PassOutcome]:
    """Derive per-pass outcomes from INFRA findings.

    Scans for INFRA findings with predictable IDs. Consults
    StateFinding.is_timeout to distinguish TIMEOUT from ERROR
    for invoke-fail findings (factories.py sets is_timeout on
    each finding; the discriminant is already there).

    Empty findings list: returns all COMPLETED. This is correct
    because if _run_l1_phase produced zero findings, all passes
    succeeded (no INFRA markers). If _run_l1_phase crashed,
    machine.py catches the exception and sets verdict to
    ESCALATED before format_summary is ever called.

    Worst-outcome-wins: if multiple INFRA findings exist for
    the same pass (e.g. across chunks), the most severe wins.
    """
    outcomes: dict[str, PassOutcome] = {}
    for f in l1_findings:
        if f.source != "INFRA":
            continue
        for pass_name in _PASS_NAMES:
            candidate: PassOutcome | None = None
            if f.id == f"l1-{pass_name}-spawn-fail":
                candidate = (
                    PassOutcome.TIMEOUT
                    if type(f.provider_failure) is not dict
                    or type(f.provider_failure.get("kind")) is not str
                    or f.is_timeout
                    else PassOutcome.ERROR
                )
            elif f.id == f"l1-{pass_name}-invoke-fail":
                candidate = PassOutcome.TIMEOUT if getattr(f, "is_timeout", False) else PassOutcome.ERROR
            elif f.id == f"l1-{pass_name}-schema-fail":
                candidate = PassOutcome.SCHEMA_FAIL
            elif f.id == f"l1-{pass_name}-incomplete-coverage":
                candidate = PassOutcome.INCOMPLETE
            if candidate is not None:
                existing = outcomes.get(pass_name)
                if existing is None or (_SEVERITY[candidate] < _SEVERITY[existing]):
                    outcomes[pass_name] = candidate
    for pass_name in _PASS_NAMES:
        if pass_name not in outcomes:
            outcomes[pass_name] = PassOutcome.COMPLETED
    return outcomes


@dataclass
class State:
    """state.json schema. v1.

    02-02 additions (additive only, no schema_version bump per D2):
      - baseline_spec_repr: from 02-03 serialize_baseline_spec; recorded so
        HOLD resume can verify which baseline was used (OQ1 fix from 02-03)
      - round_history: per-round snapshots for STATE-05 diagnosis
      - infra_errors: error messages collected during L0/L1/falsify failures
        (drives STATE-05 Category D classification)

    02-04 additions (additive per D2):
      - hold_reason: Optional[str] -- set on HOLD entry; cleared on resume.
        Disambiguates "interrupted mid-run" from "HOLD pending human input".
      - promoted_fingerprints: set[str] -- fingerprints promoted CONFIRMED ->
        UNCERTAIN via DISPO-05. Used by ESCALATED-frozen predicate.
        Serialized as sorted list (JSON has no native set type).
    """

    schema_version: int = SCHEMA_VERSION
    disposition_protocol_version: int = DISPOSITION_PROTOCOL_VERSION
    round: int = 0
    mode: Mode = Mode.LOCAL
    source_hash: str | None = None
    findings: list[StateFinding] = field(default_factory=list)
    # Derived lookup cache (NOT source of truth; SOT = StateFinding.disposition).
    # save_state rebuilds from findings; load_state verifies cache matches.
    dispositions: dict[str, Disposition] = field(default_factory=dict)
    fix_attempts: dict[str, int] = field(default_factory=dict)
    verdict: Verdict = Verdict.PENDING
    converged: bool = False
    # 02-02 additions:
    baseline_spec_repr: str | None = None
    round_history: list[dict] = field(default_factory=list)
    infra_errors: list[str] = field(default_factory=list)
    # 02-04 additions:
    hold_reason: str | None = None
    promoted_fingerprints: set[str] = field(default_factory=set)
    # Mutation survivor round counter (LOCAL mode):
    consecutive_survivor_rounds: int = 0  # LOCAL mode only
    mutation_survivor_counter_version: int = MUTATION_SURVIVOR_COUNTER_VERSION
    survivor_counter_migration: dict[str, Any] | None = None
    _legacy_survivor_state: bytes | None = field(default=None, repr=False, compare=False)
    consecutive_clean_rounds: int = 0  # LOCAL mode only
    earned_clean_window: dict | None = None
    clean_window_migration: dict | None = None
    _earned_window_present: bool = field(default=False, repr=False, compare=False)
    _clean_state_sha256: str | None = field(default=None, repr=False, compare=False)
    # Rounds ending with a pass that did not complete. Persisted for the
    # same reason the two above are: a run that stops before its third
    # round (FAIL on round 1 is the common shape) would otherwise restart
    # this at zero on the next invocation, and the >=3 breaker in
    # _check_l1_can_still_converge could never fire against a backend that
    # fails identically every time.
    rounds_with_failed_pass: int = 0  # LOCAL mode only
    # Rounds where the falsifier could not reach its backend. Persisted
    # for the same reason as the field above.
    rounds_with_falsify_infra: int = 0  # Current failure also blocks CI PASS.
    rounds_with_mutation_infra: int = 0  # #114: consecutive L2 infra rounds; blocks CI PASS.
    # Consecutive rounds with host evidence downgrades (#46); blocks CI PASS.
    rounds_with_evidence_incomplete: int = 0
    # The current round's explicit host-owned gaps, never synthetic findings.
    l1_evidence_gaps: tuple[L1EvidenceGap, ...] = ()
    # A malformed host record may not carry a trustworthy physical identity.
    l1_evidence_record_incomplete: bool = False
    # 08-02 additions: cost tracking fields (CLI-08)
    cost_total_input: int = 0
    cost_total_output: int = 0
    # Tokens served from the provider prompt cache across all rounds.
    cost_total_cached: int = 0
    cost_total_duration: float = 0.0
    cost_passes: int = 0
    cost_per_pass: list[dict] = field(default_factory=list)
    # Phase 52 addition: env_manifest snapshot
    env_manifest: dict[str, Any] | None = None
    # Phase 53a addition: exec_evidence snapshot
    exec_evidence: dict[str, Any] | None = None


def _valid_repository_manifest(value) -> bool:
    return value is None or (
        isinstance(value, dict)
        and bool(value)
        and all(
            isinstance(k, str) and bool(k) and isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
            for k, v in value.items()
        )
    )


def validate_earned_clean_window(window: dict) -> None:
    """Validate additive proof shape without reading receipts or making policy."""
    if not isinstance(window, dict) or set(window) != {
        "version",
        "source_hash",
        "reviewed_repositories",
        "cycles",
    }:
        raise CorruptedStateError("invalid earned clean window object")
    if type(window["version"]) is not int or window["version"] != EARNED_WINDOW_VERSION:
        raise CorruptedStateError("unsupported earned clean window version")
    if not isinstance(window["source_hash"], str) or not window["source_hash"]:
        raise CorruptedStateError("invalid earned clean window source")
    if not _valid_repository_manifest(window["reviewed_repositories"]):
        raise CorruptedStateError("invalid earned clean window repository scope")
    if not isinstance(window["cycles"], list):
        raise CorruptedStateError("invalid earned clean window cycles")
    previous = 0
    for entry in window["cycles"]:
        if not isinstance(entry, dict) or set(entry) != {"cycle", "receipt_sha256"}:
            raise CorruptedStateError("invalid earned cycle entry")
        cycle = entry["cycle"]
        hashes = entry["receipt_sha256"]
        if type(cycle) is not int or cycle <= previous:
            raise CorruptedStateError("earned cycles must be positive, unique and increasing")
        if (
            not isinstance(hashes, dict)
            or set(hashes) != {"1", "2", "3"}
            or not all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for v in hashes.values())
        ):
            raise CorruptedStateError("invalid earned receipt digests")
        previous = cycle


def validate_round_history(history: list[dict], round_index: int | None = None) -> None:
    """Validate immutable attempt IDs and modern host observations."""
    if not isinstance(history, list):
        raise CorruptedStateError("invalid round history container")
    previous = -1
    for position, row in enumerate(history):
        if not isinstance(row, dict):
            raise CorruptedStateError("invalid round history row")
        index = row.get("round")
        if type(index) is not int or index < 0 or index <= previous:
            raise CorruptedStateError("round history IDs must be nonnegative, unique and increasing")
        previous = index
        if not is_host_round(row):
            continue
        if not HOST_ROUND_FIELDS.issubset(row):
            raise CorruptedStateError("incomplete host round authority")
        try:
            validate_product_row_fingerprints(row)
        except (ValueError, TypeError) as exc:
            raise CorruptedStateError(str(exc)) from exc
        if "local_contract_sha256" in row:
            contract_sha256 = row["local_contract_sha256"]
            if not isinstance(contract_sha256, str) or not re.fullmatch(
                r"[0-9a-f]{64}", contract_sha256
            ):
                raise CorruptedStateError("invalid LOCAL contract digest")
        action = row["clean_credit_action"]
        if action not in (
            "pending",
            "earned",
            "interrupted",
            "reset",
            "unavailable",
            "evidence_rejected",
            "preserved",
        ):
            raise CorruptedStateError("invalid host clean credit action")
        if action == "evidence_rejected":
            rejections = row.get("evidence_rejections")
            if not isinstance(rejections, list) or not rejections:
                raise CorruptedStateError("invalid evidence rejection list")
            identities = set()
            for rejection in rejections:
                if not isinstance(rejection, dict) or set(rejection) != {
                    "pass_name",
                    "attempt_index",
                    "artifact_sha256",
                }:
                    raise CorruptedStateError("invalid evidence rejection identity")
                name = rejection["pass_name"]
                index = rejection["attempt_index"]
                digest = rejection["artifact_sha256"]
                if (
                    name not in _PASS_NAMES
                    or type(index) is not int
                    or index < 0
                    or not isinstance(digest, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)
                ):
                    raise CorruptedStateError("invalid evidence rejection identity")
                identity = (name, index)
                if identity in identities:
                    raise CorruptedStateError("duplicate evidence rejection identity")
                identities.add(identity)
        elif "evidence_rejections" in row:
            raise CorruptedStateError("evidence rejection authority has incompatible action")
        if "preserve_basis" in row and action != "preserved":
            raise CorruptedStateError("preserve basis has incompatible action")
        protocol_failures = row.get("falsify_protocol_failures", [])
        if (
            not isinstance(protocol_failures, list)
            or any(not isinstance(fp, str) or not fp for fp in protocol_failures)
            or len(protocol_failures) != len(set(protocol_failures))
        ):
            raise CorruptedStateError("invalid falsifier protocol failure identity")
        phases = row["phase_status"]
        if (
            not isinstance(phases, dict)
            or set(phases) != set(ROUND_PHASES)
            or not all(value in ("not_run", "returned", "failed") for value in phases.values())
        ):
            raise CorruptedStateError("invalid host phase status")
        if action == "unavailable" and phases["l1"] != "returned" and "fixpoint" in row:
            raise CorruptedStateError("unavailable host round has fixpoint without L1 observation")
        # #114: written only as True, only when this round's L2 returned, and an
        # L2 error turns CLEAN into INCOMPLETE, so it never sits beside CLEAN.
        l2_infra = "l2_infra_error" in row
        if l2_infra and (
            row["l2_infra_error"] is not True
            or phases["l2"] != "returned"
            or row.get("fixpoint") not in ("INCOMPLETE", "RESET", "CYCLE_RESTART")
        ):
            raise CorruptedStateError("invalid L2 infrastructure observation")
        if (
            not isinstance(row["source_hash"], str)
            or not row["source_hash"]
            or not (_valid_repository_manifest(row["reviewed_repositories"]))
        ):
            raise CorruptedStateError("invalid host round source/scope")
        if type(row["reset_observed"]) is not bool or (
            type(row.get("clean_rounds_after")) is not int or row["clean_rounds_after"] < 0
        ):
            raise CorruptedStateError("invalid host reset/count")
        failures = row["acquisition_failures"]
        if not isinstance(failures, list):
            raise CorruptedStateError("invalid acquisition failure list")
        for failure in failures:
            if not isinstance(failure, dict) or set(failure) != {
                "id",
                "fingerprint",
                "pass_name",
                "outcome",
            }:
                raise CorruptedStateError("invalid acquisition failure identity")
            name = failure["pass_name"]
            if name not in _PASS_NAMES or failure["outcome"] not in ("error", "timeout"):
                raise CorruptedStateError("invalid acquisition failure outcome")
            kind = "spawn" if failure["id"] == f"l1-{name}-spawn-fail" else "invoke"
            if failure["id"] != f"l1-{name}-{kind}-fail" or (
                failure["fingerprint"] != f"{kind}-fail-{name}"
            ):
                raise CorruptedStateError("invalid acquisition producer marker")
        observed = any(value == "returned" for value in phases.values())
        if action == "pending" and (
            any(value != "not_run" for value in phases.values())
            or failures
            or protocol_failures
            or row["reset_observed"]
            or "fixpoint" in row
        ):
            raise CorruptedStateError("pending host round contains finalized observations")
        if "dispositions" in row:
            disps = row["dispositions"]
            if (
                not observed
                or action == "pending"
                or not isinstance(disps, dict)
                or not all(
                    isinstance(k, str) and isinstance(v, str) and v in {d.value for d in Disposition}
                    for k, v in disps.items()
                )
            ):
                raise CorruptedStateError("invalid observed product snapshot")
        if protocol_failures and (
            phases["l1"] != "returned"
            or action not in ("interrupted", "reset")
            or not isinstance(row.get("l1_fingerprints"), list)
            or any(fp not in row["l1_fingerprints"] for fp in protocol_failures)
            or "dispositions" not in row
            or any(fp not in row["dispositions"] for fp in protocol_failures)
        ):
            raise CorruptedStateError("falsifier protocol failure lacks L1 observation")
        if action in ("earned", "evidence_rejected") and (
            not all(value == "returned" for value in phases.values())
            or failures
            or row["reset_observed"]
            or row.get("fixpoint") != "CLEAN"
        ):
            raise CorruptedStateError(f"{action} host round lacks CLEAN observation")
        # An L2 infrastructure error alone turns CLEAN into INCOMPLETE (#114):
        # the round earns nothing and keeps the window, like a protocol stop.
        if action == "interrupted" and (
            phases["l1"] != "returned"
            or row["reset_observed"]
            or not (
                (failures and not protocol_failures and row.get("fixpoint") == "CLEAN")
                or (protocol_failures and row.get("fixpoint") == "INCOMPLETE")
                or (l2_infra and row.get("fixpoint") == "INCOMPLETE")
            )
        ):
            raise CorruptedStateError("interrupted host round lacks nonreset acquisition observation")
        # An unavailable round may be INCOMPLETE only through its L2 error: it
        # could not prove its evidence (failed attempt, refused receipt gate,
        # survivor breaker), and the L2 error may not keep it.
        if row.get("fixpoint") == "INCOMPLETE" and not (
            action == "interrupted" or (action == "unavailable" and l2_infra)
        ):
            raise CorruptedStateError("incomplete host round lacks a protocol or L2 cause")
        if action == "reset" and (
            not row["reset_observed"]
            or row["clean_rounds_after"] != 0
            or row.get("fixpoint") not in ("RESET", "CYCLE_RESTART")
        ):
            raise CorruptedStateError("reset host round lacks reset observation")
        # Phase 6: schema_fail / incomplete-coverage may observe fixpoint RESET
        # while the credit side skips the wipe and keeps the prior earned
        # window (preserved). Only a fully returned round can carry it.
        if action == "preserved" and (
            not row["reset_observed"]
            or failures
            or protocol_failures
            or row.get("fixpoint") not in ("RESET", "CYCLE_RESTART")
            or not all(value == "returned" for value in phases.values())
        ):
            raise CorruptedStateError("preserved host round lacks schema/coverage reset observation")
        if (
            action in ("earned", "interrupted", "reset", "evidence_rejected", "preserved")
            and "dispositions" not in row
        ):
            raise CorruptedStateError("finalized host round lacks product snapshot")
        if "untrusted_fingerprints" in row:
            untrusted = row["untrusted_fingerprints"]
            if (
                not isinstance(untrusted, list)
                or any(not isinstance(fp, str) or not fp for fp in untrusted)
                or len(untrusted) != len(set(untrusted))
                or (untrusted and not isinstance(row.get("dispositions"), dict))
                or any(
                    fp not in row["dispositions"]
                    and (
                        not isinstance(row.get("l1_fingerprints"), list)
                        or fp not in row["l1_fingerprints"]
                    )
                    for fp in untrusted
                )
            ):
                raise CorruptedStateError("invalid UNTRUSTED fingerprint snapshot")
        if action == "preserved":
            _validate_preserved_dispositions(row, history[:position])
    if round_index is not None and (
        type(round_index) is not int
        or round_index < 0
        or (history and round_index != previous)
        or (not history and round_index != 0)
    ):
        raise CorruptedStateError("stored round disagrees with attempt history")


def product_round_history(history: list[dict], *, before_round: int | None = None) -> list[dict]:
    """Project finalized observed product snapshots without hiding host attempts."""
    if any(isinstance(row, dict) and is_host_round(row) for row in history):
        validate_round_history(history)
    projected = []
    for row in history:
        if before_round is not None and row.get("round", -1) >= before_round:
            continue
        try:
            row = _project_product_row(row)
        except (ValueError, TypeError) as exc:
            raise CorruptedStateError("invalid round history row") from exc
        if row is not None:
            projected.append(row)
    return projected


def earned_history_cycles(state: State, source_hash: str, manifest: dict | None) -> list[int]:
    """Reconstruct CLEAN/reset transitions; unfinished reservations earn no credit."""
    validate_round_history(state.round_history, state.round)
    earned = []
    prior_contract_sha256 = None
    for row in state.round_history:
        host_round = is_host_round(row)
        if host_round:
            if row["source_hash"] != source_hash:
                continue
            if row["reviewed_repositories"] != manifest:
                raise CorruptedStateError("host round repository scope mismatch")
        # Contract identity limits the clean window without changing the product
        # observations the round recorded. Older or unbound callers omit it.
        contract_sha256 = row.get("local_contract_sha256")
        if contract_sha256 != prior_contract_sha256:
            earned.clear()
            prior_contract_sha256 = contract_sha256
        if host_round:
            action = row["clean_credit_action"]
            if action == "earned":
                earned.append(row["round"] + 1)
            elif action == "reset":
                earned.clear()
            elif action not in ("interrupted", "pending", "evidence_rejected", "preserved") and earned:
                if action == "unavailable" and all(
                    value == "not_run" for value in row["phase_status"].values()
                ):
                    raise CorruptedStateError(
                        "unfinished host execution cannot prove absence of reset observations"
                    )
                raise CorruptedStateError("unavailable host attempt cannot prove inherited credit")
        else:
            fixpoint = row.get("fixpoint")
            if fixpoint == "CLEAN":
                earned.append(row["round"] + 1)
            elif fixpoint in ("RESET", "CYCLE_RESTART"):
                earned.clear()
            else:
                raise CorruptedStateError("legacy round lacks an explicit CLEAN/reset transition")
        if (
            row.get("clean_rounds_after") != len(earned)
            or type(row.get("clean_rounds_after")) is not int
        ):
            raise CorruptedStateError("clean count disagrees with round history")
    if type(state.consecutive_clean_rounds) is not int or state.consecutive_clean_rounds != len(earned):
        raise CorruptedStateError("clean count lacks complete history provenance")
    return earned


def _finding_from_dict(d: dict) -> StateFinding:
    """Reconstruct StateFinding from JSON dict with enum conversion."""
    return StateFinding(
        id=d["id"],
        fingerprint=d["fingerprint"],
        source=d["source"],
        disposition=Disposition(d["disposition"]),
        file=d["file"],
        line_range=list(d["line_range"]),
        description=d["description"],
        error=d.get("error"),
        anchor=d.get("anchor"),
        evidence_files=d.get("evidence_files"),
        is_timeout=d.get("is_timeout", False),
        backend=d.get("backend"),
        # .get keeps state.json files written before this field existed
        # loadable; they simply carry no reviewer severity, which is the
        # same position they were in when they were written.
        severity=d.get("severity"),
        excerpt=d.get("excerpt"),
        falsify_reasoning=d.get("falsify_reasoning"),
        evidence_downgrade=d.get("evidence_downgrade"),
        diagnostic_kind=(
            None if d.get("diagnostic_kind") is None else FindingDiagnosticKind(d["diagnostic_kind"])
        ),
        provider_failure=d.get("provider_failure"),
        receipt_subtype=d.get("receipt_subtype"),
        output_limit_reported=d.get("output_limit_reported") is True,
    )


def load_state(path: Path) -> State | None:
    """Load state.json. Returns None if file does not exist.

    Raises:
        CorruptedStateError: JSON parse failure, missing/invalid fields,
            invalid enum values, or cache mismatch.
        SchemaVersionMismatchError: schema_version != SCHEMA_VERSION.
    """
    return load_state_snapshot(path)[0]


def load_state_snapshot(path: Path, *, expected_sha256: str | None = None) -> tuple[State | None, bool]:
    """Load state and check the exact bytes decoded, from the same read."""
    if not path.exists():
        return None, False
    original = path.read_bytes()
    try:
        data = json.loads(original.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as e:
        raise CorruptedStateError(f"cannot parse {path}: {e}") from e
    if not isinstance(data, dict):
        raise CorruptedStateError(f"state root is not an object (path={path})")

    sv = data.get("schema_version")
    if sv != SCHEMA_VERSION:
        raise SchemaVersionMismatchError(
            f"state.json schema_version={sv}, forge expects {SCHEMA_VERSION}; "
            "remove .code-forge/state.json to start fresh"
        )

    if data.get("source_hash") is not None and not isinstance(data["source_hash"], str):
        raise CorruptedStateError(f"invalid source identity in {path}")

    raw_findings = data.get("findings", [])
    raw_dispositions = data.get("dispositions", {})
    if not isinstance(raw_findings, list) or not all(isinstance(f, dict) for f in raw_findings):
        raise CorruptedStateError(f"invalid findings list in {path}")
    if not isinstance(raw_dispositions, dict):
        raise CorruptedStateError(f"invalid dispositions map in {path}")
    try:
        findings = [_finding_from_dict(f) for f in raw_findings]
        dispositions = {k: Disposition(v) for k, v in raw_dispositions.items()}
        expected = {f.id: f.disposition for f in findings}
    except (KeyError, ValueError, TypeError, AttributeError) as e:
        raise CorruptedStateError(f"invalid finding or disposition in {path}: {e}") from e

    if dispositions != expected:
        raise CorruptedStateError(f"dispositions cache out of sync with findings (path={path})")

    raw_fix_attempts = data.get("fix_attempts", {})
    if not isinstance(raw_fix_attempts, dict):
        raise CorruptedStateError(f"invalid fix_attempts map in {path}")
    try:
        state = State(
            schema_version=data["schema_version"],
            disposition_protocol_version=data["disposition_protocol_version"],
            round=data["round"],
            mode=Mode(data["mode"]),
            source_hash=data.get("source_hash"),
            findings=findings,
            dispositions=dispositions,
            fix_attempts=dict(raw_fix_attempts),
            verdict=Verdict(data["verdict"]),
            converged=bool(data["converged"]),
        )
    except (KeyError, ValueError, TypeError) as e:
        raise CorruptedStateError(f"missing or invalid field in {path}: {e}") from e

    # 02-02 additions: backward-compat defaults for pre-02-02 state.json
    # (R1 B1 silent-loss guard). Pre-02-02 files lack these keys; the
    # loader returns a State with defaults rather than KeyError.
    state.baseline_spec_repr = data.get("baseline_spec_repr")
    state.round_history = data.get("round_history", [])
    if not isinstance(state.round_history, list) or not all(
        isinstance(row, dict) for row in state.round_history
    ):
        raise CorruptedStateError(f"invalid round history in {path}")
    state.infra_errors = data.get("infra_errors", [])
    if not isinstance(state.infra_errors, list):
        raise CorruptedStateError(f"invalid infra_errors list in {path}")

    # 02-04 additions: backward-compat defaults for pre-02-04 state.json.
    state.hold_reason = data.get("hold_reason")
    raw_promoted = data.get("promoted_fingerprints", [])
    if not isinstance(raw_promoted, list):
        raise CorruptedStateError(f"invalid promoted_fingerprints list in {path}")
    try:
        state.promoted_fingerprints = set(raw_promoted)
    except TypeError as e:
        raise CorruptedStateError(f"invalid promoted_fingerprints list in {path}") from e

    # 02-02 additions: backward-compat defaults for pre-02-02 state.json.
    counter = data.get("consecutive_survivor_rounds", 0)
    if type(counter) is not int or counter < 0:
        raise CorruptedStateError(f"invalid mutation survivor counter in {path}")
    version = data.get("mutation_survivor_counter_version")
    if "mutation_survivor_counter_version" in data and (
        type(version) is not int or version != MUTATION_SURVIVOR_COUNTER_VERSION
    ):
        raise CorruptedStateError(f"unsupported mutation survivor counter version in {path}")
    state.survivor_counter_migration = data.get("survivor_counter_migration")
    if version == MUTATION_SURVIVOR_COUNTER_VERSION:
        state.consecutive_survivor_rounds = counter
    elif counter:
        state.survivor_counter_migration = {
            "previous_count": counter,
            "reason": "legacy counter lacks surviving-mutant accounting provenance",
            "source_sha256": hashlib.sha256(original).hexdigest(),
        }
        state._legacy_survivor_state = original
    state.consecutive_clean_rounds = data.get("consecutive_clean_rounds", 0)
    state._earned_window_present = "earned_clean_window" in data
    state.earned_clean_window = data.get("earned_clean_window")
    state.clean_window_migration = data.get("clean_window_migration")
    state._clean_state_sha256 = hashlib.sha256(original).hexdigest()
    if state._earned_window_present:
        validate_earned_clean_window(state.earned_clean_window)
    if state._earned_window_present or any(
        isinstance(row, dict) and is_host_round(row) for row in state.round_history
    ):
        validate_round_history(state.round_history, state.round)
    if any(
        row.get("clean_credit_action") == "preserved" and "preserve_basis" not in row
        for row in state.round_history
    ):
        warnings.warn(
            "legacy preserved rounds lack preserve_basis; accepted with legacy checks",
            UserWarning,
            stacklevel=2,
        )
    state.rounds_with_failed_pass = data.get("rounds_with_failed_pass", 0)
    state.rounds_with_falsify_infra = data.get("rounds_with_falsify_infra", 0)
    state.rounds_with_mutation_infra = data.get("rounds_with_mutation_infra", 0)
    state.rounds_with_evidence_incomplete = data.get("rounds_with_evidence_incomplete", 0)
    if "l1_evidence_gaps" in data:
        try:
            rows = data["l1_evidence_gaps"]
            if type(rows) is not list or len(rows) > 256:
                raise ValueError("invalid persisted gap list")
            state.l1_evidence_gaps = tuple(L1EvidenceGap(**item) for item in rows)
            validate_l1_evidence_gaps(state.l1_evidence_gaps)
        except (TypeError, ValueError) as exc:
            raise CorruptedStateError("invalid persisted host evidence gaps") from exc

    marker = data.get("l1_evidence_record_incomplete", False)
    _raise_host_evidence_violations(
        validate_host_evidence_record(
            state.source_hash,
            state.l1_evidence_gaps,
            marker,
            converged=state.converged,
            verdict=state.verdict,
        )
    )
    state.l1_evidence_record_incomplete = marker

    # 08-02 additions: backward-compat defaults for pre-08-02 state.json.
    cost_data = data.get("cost", {})
    if not isinstance(cost_data, dict):
        raise CorruptedStateError(f"invalid cost map in {path}")
    state.cost_total_input = cost_data.get("total_input_tokens", 0)
    state.cost_total_output = cost_data.get("total_output_tokens", 0)
    state.cost_total_cached = cost_data.get("total_cached_tokens", 0)
    state.cost_total_duration = cost_data.get("total_duration_s", 0.0)
    state.cost_passes = cost_data.get("passes", 0)
    state.cost_per_pass = cost_data.get("per_pass", [])

    # Phase 52 additions: env_manifest snapshot
    state.env_manifest = data.get("env_manifest")

    # Phase 53a additions: exec_evidence snapshot
    state.exec_evidence = data.get("exec_evidence")

    matches = expected_sha256 is not None and hashlib.sha256(original).hexdigest() == expected_sha256
    return state, matches


def _finding_to_dict(f: StateFinding) -> dict:
    """Serialize StateFinding to JSON-safe dict."""
    d = {
        "id": f.id,
        "fingerprint": f.fingerprint,
        "source": f.source,
        "disposition": f.disposition.value,
        "file": f.file,
        "line_range": list(f.line_range),
        "description": f.description,
        "error": f.error,
        "anchor": f.anchor,
        "evidence_files": f.evidence_files,
        "is_timeout": f.is_timeout,
        "backend": f.backend,
        "severity": f.severity,
        "excerpt": f.excerpt,
        "falsify_reasoning": f.falsify_reasoning,
        "evidence_downgrade": f.evidence_downgrade,
        "diagnostic_kind": None if f.diagnostic_kind is None else f.diagnostic_kind.value,
        "provider_failure": f.provider_failure,
        "receipt_subtype": f.receipt_subtype,
        **({"output_limit_reported": True} if f.output_limit_reported is True else {}),
    }
    return d


def _archive_legacy_survivor_state(state: State, path: Path) -> None:
    """Preserve a reset legacy count before its state file is replaced."""
    original = state._legacy_survivor_state
    if original is None:
        return
    digest = hashlib.sha256(original).hexdigest()
    archive = path.with_name(f"{path.name}.legacy-survivors-{digest}.json")
    try:
        fd = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if not hasattr(os, "O_NOFOLLOW"):
            raise OSError(
                "cannot verify an existing legacy state archive without no-follow support"
            ) from None
        fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as preserved:
            if not stat.S_ISREG(os.fstat(preserved.fileno()).st_mode):
                raise CorruptedStateError(
                    f"legacy state archive is not a regular file: {archive}"
                ) from None
            if preserved.read() != original:
                raise CorruptedStateError(f"legacy state archive content differs: {archive}") from None
    else:
        with os.fdopen(fd, "wb") as preserved:
            preserved.write(original)
    state._legacy_survivor_state = None


def save_state(state: State, path: Path, *, capture_sha256: bool = False) -> str | None:
    """Atomic write of state.json. Rebuilds dispositions cache first.

    If requested, return the digest of the exact bytes published, but only
    after the atomic replacement succeeds.

    02-04 rewrite: no asdict on State. asdict cannot handle the set-typed
    promoted_fingerprints field. All fields serialized explicitly.
    """
    state.dispositions = {f.id: f.disposition for f in state.findings}
    data = {
        "schema_version": state.schema_version,
        "disposition_protocol_version": state.disposition_protocol_version,
        "round": state.round,
        "mode": state.mode.value,
        "source_hash": state.source_hash,
        "findings": [_finding_to_dict(f) for f in state.findings],
        "dispositions": {k: v.value for k, v in state.dispositions.items()},
        "fix_attempts": dict(state.fix_attempts),
        "verdict": state.verdict.value,
        "converged": state.converged,
        "baseline_spec_repr": state.baseline_spec_repr,
        "round_history": list(state.round_history),
        "infra_errors": list(state.infra_errors),
        "hold_reason": state.hold_reason,
        "promoted_fingerprints": sorted(state.promoted_fingerprints),
        "consecutive_survivor_rounds": state.consecutive_survivor_rounds,
        "mutation_survivor_counter_version": state.mutation_survivor_counter_version,
        "survivor_counter_migration": state.survivor_counter_migration,
        "consecutive_clean_rounds": state.consecutive_clean_rounds,
        "rounds_with_failed_pass": state.rounds_with_failed_pass,
        "rounds_with_falsify_infra": state.rounds_with_falsify_infra,
        "rounds_with_mutation_infra": state.rounds_with_mutation_infra,
        "rounds_with_evidence_incomplete": state.rounds_with_evidence_incomplete,
        "cost": {
            "total_input_tokens": state.cost_total_input,
            "total_output_tokens": state.cost_total_output,
            "total_cached_tokens": state.cost_total_cached,
            "total_duration_s": state.cost_total_duration,
            "passes": state.cost_passes,
            "per_pass": state.cost_per_pass,
        },
        "env_manifest": state.env_manifest,
        "exec_evidence": state.exec_evidence,
    }
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    validate_l1_evidence_gaps(state.l1_evidence_gaps)
    marker = state.l1_evidence_record_incomplete
    _raise_host_evidence_violations(
        validate_host_evidence_record(
            state.source_hash,
            state.l1_evidence_gaps,
            marker,
            converged=state.converged,
            verdict=state.verdict,
        )
    )
    if state.l1_evidence_gaps:
        records = []
        for gap in state.l1_evidence_gaps:
            record = asdict(gap)
            if gap.finding_id is None:
                record.pop("finding_id")
            records.append(record)
        data["l1_evidence_gaps"] = records
    if marker:
        data["l1_evidence_record_incomplete"] = True
    if state.earned_clean_window is not None or state._earned_window_present:
        data["earned_clean_window"] = state.earned_clean_window
    if state.clean_window_migration is not None:
        data["clean_window_migration"] = state.clean_window_migration
    _archive_legacy_survivor_state(state, path)
    tmp = path.with_suffix(".tmp")
    text = json.dumps(data, indent=2)
    if capture_sha256:
        # Match write_text's default platform newline handling.
        payload = text.replace("\n", os.linesep).encode("utf-8")
        tmp.write_bytes(payload)
        tmp.replace(path)
        return hashlib.sha256(payload).hexdigest()
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return None
