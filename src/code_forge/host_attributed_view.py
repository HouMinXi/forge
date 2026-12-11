# SPDX-License-Identifier: Apache-2.0
"""Separate product view that drops only records this run can still name.

The default v1 report counts every record reporting_product_findings keeps.
This view never changes that count. It drops a record from its own count
only when the caller hands it the capture made while handling the failure,
and that capture points at exactly one persisted finding. After a
reload, two findings that share an id and a fingerprint cannot be told
apart, so neither is dropped.
"""

from .disposition import Disposition
from .state import (
    StateFinding,
    Verdict,
    recorded_l1_truncation_recovery,
    reporting_product_findings,
)

_INTERRUPT_FILES = {"<llm-invoke>"}
_RECEIPT_FILE = "<receipt-evidence>"


# Scoped to the three responses exercised through the provider transport.
_HTTP_INTERRUPTS = frozenset({401, 429, 503})


def captured_interrupt_matches(capture: dict, status: str) -> bool:
    """Match a current host capture to the observed pass completion status."""
    if type(capture) is not dict or type(capture.get("kind")) is not str:
        return False
    if status == "timeout":
        return capture["kind"] == "" and capture.get("is_timeout") is True
    if status != "error":
        return False
    if capture["kind"] == "no_json":
        return True
    code = capture.get("http_status")
    return (
        capture["kind"] == ""
        and capture.get("is_timeout") is False
        and type(code) is int
        and code in _HTTP_INTERRUPTS
    )


def _interrupt_shape(finding: StateFinding) -> bool:
    return (
        type(finding.id) is str
        and finding.id.startswith("l1-")
        and finding.id.endswith("-invoke-fail")
        and type(finding.fingerprint) is str
        and finding.fingerprint.startswith("invoke-fail-")
        and finding.file in _INTERRUPT_FILES
        and finding.line_range == [0, 0]
        and finding.source == "INFRA"
        and finding.disposition is Disposition.CONFIRMED
    )


def _receipt_shape(finding: StateFinding) -> bool:
    return (
        finding.id == "RECEIPT_INVALID"
        and type(finding.fingerprint) is str
        and finding.fingerprint.startswith("receipt-")
        and len(finding.fingerprint) == len("receipt-") + 12
        and finding.file == _RECEIPT_FILE
        and finding.line_range == [0, 0]
        and finding.source == "INFRA"
        and finding.disposition is Disposition.CONFIRMED
    )


def _names_this_finding(capture: dict, finding: StateFinding) -> bool:
    """True when a capture recorded at handling time matches one finding.

    The id and fingerprint repeat across rounds, so the match also requires
    the description and timeout flag taken from the finding while the
    exception was still in hand. A capture that omits them matches nothing.
    """
    if capture.get("id") != finding.id or capture.get("fingerprint") != finding.fingerprint:
        return False
    if "description" not in capture or "is_timeout" not in capture:
        return False
    return (
        capture.get("description") == finding.description
        and capture.get("is_timeout") is finding.is_timeout
    )


def _captured_indices(findings: list[StateFinding], captured: list[dict]) -> set[int]:
    """Indices of findings a capture names uniquely.

    A capture that fits more than one finding names none of them: the report
    cannot tell which record this round handled, and it does not guess from
    list order or drop both.
    """
    chosen: set[int] = set()
    for capture in captured:
        if not (
            captured_interrupt_matches(capture, "error")
            or captured_interrupt_matches(capture, "timeout")
        ):
            continue
        hits = [
            index
            for index, finding in enumerate(findings)
            if _interrupt_shape(finding) and _names_this_finding(capture, finding)
        ]
        if len(hits) == 1:
            fingerprint = findings[hits[0]].fingerprint
            shared = any(
                index != hits[0] and finding.fingerprint == fingerprint
                for index, finding in enumerate(findings)
            )
            if not shared:
                chosen.add(hits[0])
    return chosen


def _booked_indices(findings: list[StateFinding], booked: list[dict]) -> set[int]:
    """Indices of receipt records this round appended, not ones it skipped.

    The receipt gate refuses to append when the fingerprint already exists,
    so a matching fingerprint can belong to an older record. Only a booking
    that carries the description of the record it appended, and that fits
    exactly one finding, counts.
    """
    chosen: set[int] = set()
    for booking in booked:
        if type(booking) is not dict or type(booking.get("fingerprint")) is not str:
            continue
        if "description" not in booking:
            continue
        hits = [
            index
            for index, finding in enumerate(findings)
            if _receipt_shape(finding)
            and finding.fingerprint == booking["fingerprint"]
            and finding.description == booking["description"]
        ]
        if len(hits) == 1:
            fingerprint = findings[hits[0]].fingerprint
            shared = any(
                index != hits[0] and finding.fingerprint == fingerprint
                for index, finding in enumerate(findings)
            )
            if not shared:
                chosen.add(hits[0])
    return chosen


def host_attributed_report(
    state,
    *,
    captured: list[dict],
    booked: list[dict],
    attributable: bool = True,
) -> dict:
    """Product count and SARIF results for one explicit view.

    ``captured`` holds the records taken when this round caught an
    interruption. ``booked`` holds the receipt records this round appended.
    ``attributable`` is false when a booked receipt failure mixes the
    interruption with an independent evidence problem and the two cannot be
    separated; the whole record then keeps its product classification.
    """
    findings = list(state.findings)
    excluded = _captured_indices(findings, captured)
    # A booking that names itself impure shares its cycle with another
    # product finding. Its receipt stays even though the interruption leaves.
    pure_booked = [booking for booking in booked if booking.get("pure", True)]
    if attributable:
        excluded |= _booked_indices(findings, pure_booked)
    product_path = {id(finding) for finding in reporting_product_findings(findings)}
    product = [
        finding
        for index, finding in enumerate(findings)
        if index not in excluded and id(finding) in product_path
    ]
    interrupts = [
        findings[index].fingerprint for index in sorted(excluded) if _interrupt_shape(findings[index])
    ]
    blocks = [
        findings[index].fingerprint for index in sorted(excluded) if _receipt_shape(findings[index])
    ]
    # The verdict is the one the run already reached. This view never
    # reclassifies it; the caller passes the run's verdict in.
    verdict = state.verdict.value if isinstance(state.verdict, Verdict) else str(state.verdict)
    summary = "code-forge: %s findings=%d confirmed=%d" % (
        verdict,
        len(product),
        sum(1 for finding in product if finding.disposition is Disposition.CONFIRMED),
    )
    return {
        "product_count": len(product),
        "interrupts": interrupts,
        "receipt_blocks": blocks,
        "summary": summary,
        "results": [{"fingerprint": finding.fingerprint, "file": finding.file} for finding in product],
        "excluded_indices": sorted(excluded),
        "kept_fingerprints": [finding.fingerprint for finding in product],
    }


def ci_summary_counts(
    state, *, captured: list[dict] | None, booked: list[dict], include_recorded_completion: bool = True
) -> dict:
    """Count active records, not unique defects or policy decisions."""
    findings = list(state.findings)
    interruptions = _captured_indices(findings, captured) if captured is not None else set()
    related = _booked_indices(findings, [item for item in booked if item.get("pure") is True])
    independent = _booked_indices(
        findings, [item for item in booked if item.get("independent_evidence") is True]
    )
    code = blockers = unclassified = 0
    for i, finding in enumerate(findings):
        if finding.disposition not in (Disposition.CONFIRMED, Disposition.UNCERTAIN):
            continue
        if i in interruptions:
            continue
        if i in independent:
            blockers += 1
            continue
        if i in related:
            continue
        if _receipt_shape(finding) and finding.receipt_subtype in (
            "RECEIPT_SCHEMA",
            "RECEIPT_COVERAGE",
            "RECEIPT_EVIDENCE",
        ):
            blockers += 1
        elif (
            finding.source in ("L0", "L1", "RULEPACK")
            and finding.disposition is Disposition.CONFIRMED
            and finding.error is None
            and finding.evidence_downgrade is None
            and finding.diagnostic_kind is None
            and type(finding.file) is str
            and bool(finding.file)
            and not finding.file.startswith("<")
            and type(finding.line_range) is list
            and len(finding.line_range) == 2
            and all(type(line) is int for line in finding.line_range)
            and 0 < finding.line_range[0] <= finding.line_range[1]
            and (finding.source != "L1" or bool(finding.excerpt))
        ):
            code += 1
        else:
            unclassified += 1
    recovery = recorded_l1_truncation_recovery(findings) if include_recorded_completion else {}
    return {
        "confirmedCodeFindingRecords": code,
        "attributedReviewInterruptions": len(interruptions) if captured is not None else None,
        "independentEvidenceBlockerRecords": blockers,
        "interruptionOnlyReceiptRecords": len(related - independent),
        "unclassifiedRecords": unclassified,
        # This is positive evidence of incomplete passes, not proof of
        # completeness when absent. Do not reinterpret the older counters.
        **(
            {"recordedReviewCompletion": "incomplete", "truncatedL1Passes": list(recovery)}
            if include_recorded_completion and (interruptions or recovery)
            else {}
        ),
        **({"truncationRecovery": recovery} if recovery else {}),
    }


def has_independent_receipt_evidence(rows, captured, *, cycle, diff_hash, pass_numbers) -> bool:
    """Require an exact acquisition row for each matched interruption before counting extras."""
    import json

    from .verify import _basis_kind

    if type(rows) is not tuple or type(captured) is not tuple:
        return False
    matched = set(pass_numbers)
    if len(captured) != len(matched) or not matched:
        return False
    for row in captured:
        if (
            type(row) is not tuple
            or len(row) != 4
            or row[0] != cycle
            or type(row[1]) is not int
            or row[1] not in matched
            or row[2] != diff_hash
            or type(row[3]) is not str
            or rows.count(row) != 1
        ):
            return False
        matched.remove(row[1])
    for row in rows:
        if type(row) is not tuple or len(row) != 4 or row in captured:
            continue
        row_cycle, number, row_diff_hash, body = row
        if (
            row_cycle != cycle
            or type(number) is not int
            or row_diff_hash != diff_hash
            or type(body) is not str
        ):
            continue
        try:
            finding = json.loads(body)
        except (ValueError, RecursionError):
            continue
        if (
            type(finding) is dict
            and type(finding.get("file")) is str
            and type(finding.get("description")) is str
            and _basis_kind(finding) not in {None, "verified"}
            and (number not in pass_numbers or finding.get("channel") == "product")
        ):
            return True
    return False
