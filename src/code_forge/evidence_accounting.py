# SPDX-License-Identifier: Apache-2.0
"""Read-only audit of recorded review settlement.

The caller supplies observations from an independently recorded run. This
module neither performs review nor decides whether a claim is valid. A clean
audit is not an authorization to award credit.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal

from .evidence_binding import BindingBatch
from .numbered_response import NumberedEnvelope


@dataclass(frozen=True, slots=True)
class SlotObservation:
    index: int
    original_sha256: str
    disposition: Literal["confirmed", "dismissed", "uncertain", "incomplete"]
    # An independently verified existing-rule disposition, if available.
    # A diagnostic string or a sibling's disposition is not such proof.
    independent_disposition_verified: bool = False


@dataclass(frozen=True, slots=True)
class RoundObservation:
    round_id: str
    physical_send_id: str
    request_sha256: str
    response_sha256: str
    root_fields_sha256: str
    original_root_coverage_passed: bool
    other_native_gates_passed: bool
    clean_before: int
    clean_after: int
    slots: tuple[SlotObservation, ...]
    incomplete: bool = False


@dataclass(frozen=True, slots=True)
class AuditResult:
    issues: tuple[str, ...]
    unresolved_indices: tuple[int, ...]
    reported_new_credit: bool
    indeterminate_indices: tuple[int, ...] = ()

    @property
    def consistency(self) -> Literal["consistent", "inconsistent", "indeterminate"]:
        if self.issues:
            return "inconsistent"
        if self.indeterminate_indices:
            return "indeterminate"
        return "consistent"

    @property
    def consistent(self) -> bool:
        return self.consistency == "consistent"


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def audit_round(
    envelope: NumberedEnvelope | None,
    batch: BindingBatch | None,
    observed: RoundObservation,
) -> AuditResult:
    """Check conservation of slots, root provenance and observed credit.

    None represents an unavailable or rejected envelope/binding, not an
    explicit zero-slot response. No origin is reconstructed from a receipt.
    """
    issues: list[str] = []
    unresolved: set[int] = set()
    indeterminate: set[int] = set()
    credit = (
        type(observed.clean_before) is int
        and type(observed.clean_after) is int
        and observed.clean_after > observed.clean_before
    )
    if (
        not observed.round_id
        or type(observed.clean_before) is not int
        or type(observed.clean_after) is not int
        or observed.clean_before < 0
        or observed.clean_after < 0
        or observed.clean_after > observed.clean_before + 1
    ):
        issues.append("invalid recorded round counters")
    incomplete = observed.incomplete
    if envelope is None or batch is None:
        incomplete = True
        if not observed.incomplete:
            issues.append("missing decoded envelope or binding not recorded incomplete")
        if observed.slots:
            issues.append("recorded slots without decoded envelope")
    else:
        if (
            _sha(envelope.body) != envelope.response_sha256
            or observed.physical_send_id != envelope.physical_send_id
            or observed.request_sha256 != envelope.request_body_digest
            or observed.response_sha256 != envelope.response_sha256
        ):
            issues.append("recorded origin mismatch")
            incomplete = True
        try:
            root_fields_digest = _sha(envelope.original_root_fields)
        except TypeError:
            root_fields_digest = None
        if root_fields_digest is None or observed.root_fields_sha256 != root_fields_digest:
            issues.append("root coverage input differs from original fields")
            incomplete = True
        try:
            root = json.loads(envelope.original_root_fields)
        except (ValueError, TypeError):
            issues.append("root coverage input is not valid JSON")
            incomplete = True
        else:
            if observed.original_root_coverage_passed and (
                not isinstance(root, dict) or not isinstance(root.get("code_excerpts"), list)
            ):
                issues.append("root coverage claimed without explicit root array")
                incomplete = True
        expected = {slot.index: slot for slot in envelope.slots}
        bindings = {item.slot.index: item for item in batch.bindings}
        if (
            len(expected) != len(envelope.slots)
            or len(bindings) != len(batch.bindings)
            or set(bindings) != set(expected)
            or any(item.slot != expected[i] for i, item in bindings.items() if i in expected)
        ):
            issues.append("binding does not preserve original slots")
            incomplete = True
        if batch.error is not None:
            if not observed.incomplete:
                issues.append("binding error not recorded incomplete")
            incomplete = True
        seen: set[int] = set()
        for item in observed.slots:
            if item.index in seen:
                issues.append("duplicate recorded slot")
                incomplete = True
                continue
            seen.add(item.index)
            original = expected.get(item.index)
            if original is None:
                issues.append("unexpected recorded slot")
                incomplete = True
                continue
            if item.original_sha256 != _sha(original.original_json):
                issues.append("recorded slot digest mismatch")
                unresolved.add(item.index)
                continue
            binding = bindings.get(item.index)
            if item.disposition not in ("confirmed", "dismissed", "uncertain", "incomplete"):
                issues.append("unknown recorded disposition")
                unresolved.add(item.index)
            elif binding is None or not binding.bound:
                if item.disposition == "confirmed":
                    issues.append("unbound slot recorded confirmed")
                    unresolved.add(item.index)
                elif not (item.disposition == "dismissed" and item.independent_disposition_verified):
                    unresolved.add(item.index)
            elif item.disposition == "confirmed":
                # Native CLEAN can include a previously adjudicated,
                # sub-threshold recurring P3. The packet lacks the native
                # history and density proof; do not infer either legitimacy
                # or contradiction from a bound CONFIRMED alone.
                if credit:
                    indeterminate.add(item.index)
            elif item.disposition != "dismissed":
                unresolved.add(item.index)
        missing = set(expected) - seen
        if missing:
            issues.append("original slots missing from settlement receipt")
            unresolved.update(missing)
    if credit and (
        incomplete
        or unresolved
        or not observed.original_root_coverage_passed
        or not observed.other_native_gates_passed
        or issues
    ):
        issues.append("new clean credit unsupported by recorded evidence")
    return AuditResult(tuple(issues), tuple(sorted(unresolved)), credit, tuple(sorted(indeterminate)))


def audit_replay(previous: RoundObservation, replay: RoundObservation) -> tuple[str, ...]:
    """Check a recorded replay, not execute recovery or change persisted state.

    Public library API for callers that hold two recorded observations of the
    same round. No production path invokes it today; it is retained so replay
    checks can reuse the exact conservation rules without awarding credit.
    """
    issues: list[str] = []
    if (
        previous.round_id != replay.round_id
        or previous.physical_send_id != replay.physical_send_id
        or previous.request_sha256 != replay.request_sha256
        or previous.response_sha256 != replay.response_sha256
        or previous.root_fields_sha256 != replay.root_fields_sha256
        or previous.slots != replay.slots
        or previous.incomplete != replay.incomplete
        or previous.original_root_coverage_passed != replay.original_root_coverage_passed
        or previous.other_native_gates_passed != replay.other_native_gates_passed
    ):
        issues.append("replay changed original recorded settlement")
    if replay.clean_before != previous.clean_after or replay.clean_after != replay.clean_before:
        issues.append("replay changed already-settled clean credit")
    return tuple(issues)
