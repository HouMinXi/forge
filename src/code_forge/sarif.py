# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""LAYER0-07: SARIF 2.1.0 emission for CI mode.

Pure data transformation: State + tool_versions -> SARIF log dict.
Caller (cli.py CI path) handles I/O.
"""

from __future__ import annotations

from typing import Any, Optional

from .basis import derive_basis
from .assertion_outcome import AssertionOutcome
from .disposition import Disposition
from .manifest import EnvManifest, ManifestTier
from .state import (
    State,
    StateFinding,
    Verdict,
    Mode,
    PassOutcome,
    derive_pass_outcomes,
    is_receipt_audit,
    FindingDiagnosticKind,
    is_provider_diagnostic,
    reporting_product_findings,
    _PASS_NAMES,
    _finding_to_dict,
)


SARIF_VERSION = "2.1.0"
SARIF_SCHEMA_URI = "https://json.schemastore.org/sarif-2.1.0.json"


# Disposition -> SARIF level. DISMISSED + FIXED use "note" (lowest severity)
# because they are emitted-but-suppressed per LAYER0-07; the suppressions
# array does the actual non-blocking signaling.
DISPOSITION_TO_LEVEL: dict[Disposition, str] = {
    Disposition.CONFIRMED: "error",
    Disposition.UNCERTAIN: "warning",
    Disposition.DISMISSED: "note",
    Disposition.FIXED: "note",
    Disposition.STYLE: "note",
}


def _suppressions_for(disposition: Disposition) -> Optional[list[dict[str, Any]]]:
    """Return suppressions array or None to omit.

    Disposition -> suppressions array. CONFIRMED + UNCERTAIN have no
    suppressions (raw, blocking-relevant signal). DISMISSED + STYLE carry
    kind=external; FIXED carries kind=inSource per LAYER0-07.
    Explicit dispatch on all 5 known states + ValueError default.
    """
    if disposition in (Disposition.CONFIRMED, Disposition.UNCERTAIN):
        return None
    if disposition in (Disposition.DISMISSED, Disposition.STYLE):
        return [{"kind": "external"}]
    if disposition == Disposition.FIXED:
        return [
            {
                "kind": "inSource",
                "properties": {"fix_commit": None},
            }
        ]
    raise ValueError("unknown Disposition %r; sarif.py mapping table needs update" % disposition)


def build_sarif_log(
    state: State,
    tool_versions: dict[str, str],
    forge_version: str,
    backend_name: Optional[str] = None,
    backend_model: Optional[str] = None,
    advisories: Optional[list] = None,
    manifest: Optional[EnvManifest | dict[str, Any]] = None,
    *,
    assertion_outcome: AssertionOutcome | None = None,
    change_analysis: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build SARIF 2.1.0 log dict.

    When backend_name is provided and at least one review pass ran
    (cost_passes > 0), a tokenCost property bag is attached to the run.

    When advisories is non-empty, an "advisories" key is added to the
    run's properties (not results[], since AdvisoryFinding is a
    different shape from StateFinding).
    CLI backends pass backend_name=None so tokenCost is omitted.

    Raises:
        ValueError: state.verdict is PENDING and mode is LOCAL -- a
            local run enters the interactive HOLD UX instead, so a
            PENDING state reaching the SARIF writer is a caller bug.
            CI never enters HOLD (GATE-01b) but CAN legitimately finish
            PENDING with UNCERTAIN findings: there is no human at the
            keyboard, so the findings land in state.json.
    """
    if state.verdict == Verdict.PENDING and state.mode == Mode.LOCAL:
        raise ValueError(
            "build_sarif_log called with PENDING verdict on a LOCAL "
            "run; HOLD UX should have resolved it. Caller bug."
        )
    if manifest is None and getattr(state, "env_manifest", None) is not None:
        manifest = state.env_manifest
    run = _build_run(state, tool_versions, forge_version, manifest=manifest)
    receipt_audit = [_finding_to_dict(f) for f in state.findings if is_receipt_audit(f)]
    if receipt_audit:
        run.setdefault("properties", {})["receiptAudit"] = receipt_audit
    provider_diagnostics = [_finding_to_dict(f) for f in state.findings if is_provider_diagnostic(f)]
    if provider_diagnostics:
        run.setdefault("properties", {})["providerDiagnostics"] = provider_diagnostics
    if backend_name is not None and state.cost_passes > 0:
        run.setdefault("properties", {})["tokenCost"] = {
            "inputTokens": state.cost_total_input,
            "outputTokens": state.cost_total_output,
            "cachedTokens": state.cost_total_cached,
            # totalTokens deliberately excludes cachedTokens: it tracks
            # what the caller paid prefill for, not the full prompt size.
            "totalTokens": state.cost_total_input + state.cost_total_output,
            "backend": backend_name,
            "model": backend_model or "",
            "passes": state.cost_passes,
            "durationSeconds": round(state.cost_total_duration, 1),
        }
    if advisories:
        run.setdefault("properties", {})["advisories"] = [
            {
                "id": a.id,
                "axis": a.axis,
                "file": a.file,
                "lineRange": a.line_range,
                "description": a.description,
                "attribution": a.attribution,
            }
            for a in advisories
        ]
    if manifest is not None:
        manifest_dict = manifest.to_dict() if isinstance(manifest, EnvManifest) else manifest
        run.setdefault("properties", {})["manifest"] = manifest_dict
    if getattr(state, "exec_evidence", None) is not None:
        run.setdefault("properties", {})["exec_evidence"] = state.exec_evidence
    if assertion_outcome is not None:
        run.setdefault("properties", {})["testAssertion"] = AssertionOutcome.to_metadata(
            assertion_outcome
        )
    if change_analysis is not None:
        run.setdefault("properties", {})["change_analysis"] = change_analysis
    return {
        "$schema": SARIF_SCHEMA_URI,
        "version": SARIF_VERSION,
        "runs": [run],
    }


def _build_run(
    state: State,
    tool_versions: dict[str, str],
    forge_version: str,
    manifest: Optional[EnvManifest | dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build SARIF run dict.

    tool.driver.rules is intentionally NOT populated in v2.0.
    Rationale: v2.0 fingerprints are sha256(tool:file:line:rule_id)[:16]
    placeholders (Phase 3 replaces with semantic_hash). Generating rule
    definitions from opaque hashes adds JSON noise without integrator
    value. Integrators that need rule[] can construct from results;
    v2.x adds rules[] when fingerprint generation evolves (Phase 3).
    Documented as known v2.0 limitation in Out of Scope.
    """
    if manifest is not None and isinstance(manifest, EnvManifest):
        manifest_tier = manifest.tier
    elif manifest is not None and isinstance(manifest, dict):
        try:
            manifest_tier = ManifestTier(manifest.get("tier", "declared"))
        except (ValueError, KeyError):
            manifest_tier = ManifestTier.DECLARED
    else:
        manifest_tier = ManifestTier.DECLARED
    rounds = max(1, state.round)
    # Resolve exec_evidence status for finding-level basis threading
    _exec_ev: Optional[str] = None
    if getattr(state, "exec_evidence", None) is not None:
        _exec_ev = state.exec_evidence.get("status") if isinstance(state.exec_evidence, dict) else None
    return {
        "tool": {
            "driver": {
                "name": "code-forge",
                "semanticVersion": _build_semantic_version(forge_version, tool_versions),
                "informationUri": "https://github.com/HouMinXi/code-forge",
            },
        },
        "results": [
            _finding_to_result(
                f,
                convergence_rounds=rounds,
                manifest_tier=manifest_tier,
                exec_evidence=_exec_ev,
            )
            for f in reporting_product_findings(state.findings)
        ],
    }


def _build_semantic_version(
    forge_version: str,
    tool_versions: dict[str, str],
) -> str:
    """LAYER0-07: 'code-forge <version> [<tool>=<ver> ...]' for reproducibility.

    Sorted tool list -> deterministic output for byte-equality testing.

    Tool names MUST be alphanumeric + dash/underscore (matches Phase 1
    registry.py validation regex). Names containing `=` or `]` would
    corrupt the format string -- pre-validated upstream by registry
    loader; this builder trusts the input.
    """
    tools_str = " ".join("%s=%s" % (t, v) for t, v in sorted(tool_versions.items()))
    if tools_str:
        return "code-forge %s [%s]" % (forge_version, tools_str)
    return "code-forge %s []" % forge_version


def _finding_to_result(
    finding: StateFinding,
    convergence_rounds: int = 1,
    manifest_tier: ManifestTier = ManifestTier.DECLARED,
    exec_evidence: Optional[str] = None,
) -> dict[str, Any]:
    """Convert StateFinding -> SARIF result dict."""
    props = _build_properties(
        finding,
        convergence_rounds=convergence_rounds,
        manifest_tier=manifest_tier,
        exec_evidence=exec_evidence,
    )
    level = DISPOSITION_TO_LEVEL[finding.disposition]
    if props.get("env_capped"):
        if level == "error":
            level = "warning"
        elif level == "warning":
            level = "note"
    result: dict[str, Any] = {
        "ruleId": finding.fingerprint,
        "level": level,
        "message": {"text": finding.description},
    }
    result["locations"] = [_build_location(finding)]
    if _is_synthetic_file(finding.file):
        props["syntheticLocation"] = True
    suppressions = _suppressions_for(finding.disposition)
    if suppressions is not None:
        result["suppressions"] = suppressions
    result["properties"] = props
    return result


# GitHub code scanning rejects a whole upload when any result has no location
# ("expected at least one location"). Host diagnostics have no source file, so
# they are anchored to .code-forge/gate.yaml, the config that decides how the
# review runs. CI guarantees it is tracked (gate-check refuses an untracked
# gate.yaml, see _CI_UNTRACKED); a local run may not have the file at all. The
# anchor is therefore synthetic: such results carry
# properties.syntheticLocation = true, and the diagnostic's own kind stays in
# ruleId and message.
_HOST_DIAGNOSTIC_URI = ".code-forge/gate.yaml"


def _is_synthetic_file(file: str) -> bool:
    """True when ``file`` names no repository path.

    Infra findings use an empty file or a sentinel (``<llm-invoke>``,
    ``<receipt-evidence>`` and similar) when there is no code to point at.
    ``<`` and ``>`` are not valid in a URI reference, so any value containing
    one (including a half sentinel such as ``<x`` or ``x>``) is treated the
    same way instead of being published unchanged.

    Trade-off: a real path that contains ``<`` or ``>`` (for example
    ``a>b.py``) is also treated as a sentinel and anchored to gate.yaml.
    ``<`` and ``>`` are not a valid URI reference (RFC 3986), and GitHub code
    scanning may reject the upload. Such file names are rare on Linux, so the
    rule stays this broad.
    """
    return not file.strip() or "<" in file or ">" in file


def _build_location(finding: StateFinding) -> dict[str, Any]:
    """Build SARIF physicalLocation.

    A synthetic file (see ``_is_synthetic_file``) is anchored to
    ``_HOST_DIAGNOSTIC_URI`` with the region pinned to startLine 1 /
    endLine 1: the finding's own line numbers say nothing about that file.

    Otherwise line_range is bounds-checked. Production line_range is always
    a 2-element list (02-02 _default_l0_runner sets [f.line, f.end_line];
    snapshot reload preserves list[int]). line_range values are 1-based (per
    parsers/base.py Finding.line definition). SARIF spec uses 1-based
    (region.startLine >= 1), so start is raised to 1 when it is below 1, and
    end is raised to start when end < start, so a region is never inverted.
    Values already in range pass through unchanged.

    Defensive guard handles malformed state.json (corrupted file, partial
    write, future schema change): empty -> startLine=1 endLine=1;
    single-element -> endLine mirrors startLine; >2 elements -> first
    two used, extras silently ignored (upstream schema drift case).
    """
    if _is_synthetic_file(finding.file):
        return {
            "physicalLocation": {
                "artifactLocation": {"uri": _HOST_DIAGNOSTIC_URI},
                "region": {"startLine": 1, "endLine": 1},
            },
        }
    line_range = finding.line_range
    if not line_range:
        start = end = 1
    elif len(line_range) == 1:
        start = end = line_range[0]
    else:
        start = line_range[0]
        end = line_range[1]
    # COVERAGE findings carry a real file with [0, 0] because they have no
    # source line. SARIF 2.1.0 rejects lines below 1.
    start = max(start, 1)
    end = max(end, start)
    return {
        "physicalLocation": {
            "artifactLocation": {"uri": finding.file},
            "region": {
                "startLine": start,
                "endLine": end,
            },
        },
    }


def _build_properties(
    finding: StateFinding,
    convergence_rounds: int = 1,
    manifest_tier: ManifestTier = ManifestTier.DECLARED,
    exec_evidence: Optional[str] = None,
) -> dict[str, Any]:
    """Optional fields (anchor, evidence_files, error, basis) -> properties dict.

    Absent fields are OMITTED, not emitted as null. Keeps SARIF compact
    for integrators that pretty-print.
    """
    props: dict[str, Any] = {}
    if finding.anchor is not None:
        props["anchor"] = finding.anchor
    if finding.evidence_files is not None:
        props["evidence_files"] = finding.evidence_files
    if finding.error is not None:
        props["error"] = finding.error
    if type(finding.provider_failure) is dict:
        props["provider_failure"] = finding.provider_failure
    props["source"] = finding.source
    basis = derive_basis(
        finding,
        convergence_rounds=convergence_rounds,
        manifest_tier=manifest_tier,
        exec_evidence=exec_evidence,
    )
    props["basis"] = basis.to_dict()
    if basis.not_verified_against_declared_env:
        props["env_capped"] = True
    return props


def _count_pass_outcomes(
    l1_findings: list[StateFinding],
) -> tuple[int, int]:
    """Return (completed, total) by deriving from findings.

    Calls derive_pass_outcomes (same logic as receipt.py).
    Empty findings -> (3,3) all-completed (clean run).
    """
    pass_outcomes = derive_pass_outcomes(l1_findings)
    completed = sum(1 for v in pass_outcomes.values() if v == PassOutcome.COMPLETED)
    return (completed, len(_PASS_NAMES))


def format_summary(
    state: State,
    advisory_count: int = 0,
    manifest: Optional[EnvManifest | ManifestTier | str | dict[str, Any]] = None,
    *,
    assertion_outcome: AssertionOutcome | None = None,
) -> str:
    """One-line stderr summary per LAYER0-07.

    The fixed prefix ends at fixed=N. Optional suffixes include receipt_audit=N,
    style=N, infra=N, advisory=N, passes=N/N, manifest, and exec status.
    Consumers must not anchor a prefix-only expression at the end of the line.

    LOCAL PENDING is rejected (the HOLD UX resolves it; caller guards).
    CI PENDING is legitimate: UNCERTAIN findings with no human at the
    keyboard (GATE-01b).
    """
    if state.verdict == Verdict.PENDING and state.mode == Mode.LOCAL:
        raise ValueError(
            "format_summary called with PENDING verdict on a LOCAL "
            "run; HOLD UX should have resolved it. Caller bug."
        )
    counts = {
        Disposition.CONFIRMED: 0,
        Disposition.UNCERTAIN: 0,
        Disposition.DISMISSED: 0,
        Disposition.FIXED: 0,
        Disposition.STYLE: 0,
    }
    infra = 0
    receipt_audit_count = 0
    for f in state.findings:
        if is_provider_diagnostic(f):
            continue
        if is_receipt_audit(f):
            receipt_audit_count += 1
            continue
        counts[f.disposition] += 1
        if f.source == "INFRA":
            infra += 1
    total = len(reporting_product_findings(state.findings))
    line = "code-forge: %s findings=%d confirmed=%d uncertain=%d dismissed=%d fixed=%d" % (
        state.verdict.value,
        total,
        counts[Disposition.CONFIRMED],
        counts[Disposition.UNCERTAIN],
        counts[Disposition.DISMISSED],
        counts[Disposition.FIXED],
    )
    if receipt_audit_count:
        line += " receipt_audit=%d" % receipt_audit_count
    for kind, label in (
        (FindingDiagnosticKind.PROVIDER_CAPACITY, "provider_capacity"),
        (FindingDiagnosticKind.CAPACITY_INCOMPLETE, "capacity_incomplete"),
    ):
        count = sum(1 for f in state.findings if is_provider_diagnostic(f) and f.diagnostic_kind is kind)
        if count:
            line += f" {label}={count}"
    if counts[Disposition.STYLE]:
        line += " style=%d" % counts[Disposition.STYLE]
    if infra:
        line += " infra=%d" % infra
    if advisory_count:
        line += " advisory=%d" % advisory_count
    completed, total = _count_pass_outcomes(state.findings)
    if completed < total:
        line += " passes=%d/%d" % (completed, total)
    if manifest is None and getattr(state, "env_manifest", None) is not None:
        manifest = state.env_manifest
    if manifest is not None:
        if isinstance(manifest, EnvManifest):
            tier_value = manifest.tier.value
        elif isinstance(manifest, ManifestTier):
            tier_value = manifest.value
        elif isinstance(manifest, dict):
            tier_value = manifest.get("tier", "declared")
        else:
            tier_value = str(manifest)
        line += " [manifest: %s]" % tier_value
    # Phase 53a: exec_evidence status
    exec_ev = getattr(state, "exec_evidence", None)
    if exec_ev is not None and isinstance(exec_ev, dict):
        exec_status = exec_ev.get("status", "")
        if exec_status:
            line += " exec=%s" % exec_status
    if assertion_outcome is not None:
        metadata = AssertionOutcome.to_metadata(assertion_outcome)
        line += " test_assertion=%s" % metadata["status"]
        if "stage" in metadata:
            line += " stage=%s kind=%s" % (metadata["stage"], metadata["kind"])
    return line


def format_classification_line(block: Any) -> str:
    """Assemble the §5 / IC-05 stderr classification line from a wire block.

    ``block`` is a ``ReportClassificationWire`` (or duck-typed equivalent).
    Legacy ``format_summary`` bytes are never rewritten here; callers print
    this line separately after the legacy summary (and any budget qualifier).
    """
    availability = getattr(block, "availability", None)
    if availability != "available":
        reason = getattr(block, "unavailable_reason", None) or "no-report"
        return "code-forge: classification unavailable (%s)" % reason
    p = getattr(block, "product_list_count", None)
    u = getattr(block, "unresolved_candidate_count", None)
    quarantine = getattr(block, "quarantine", None) or ()
    q = len(quarantine)
    if p is None:
        u_s = "unknown" if u is None else str(u)
        return (
            "code-forge: classification product=unknown [not adjudicated] "
            "unresolved=%s quarantine=%d [unverified]" % (u_s, q)
        )
    c = d = f = s = 0
    o = 0
    receipt_diagnostics = 0
    for rec in getattr(block, "product", None) or ():
        fields = getattr(getattr(rec, "record", None), "fields", None) or {}
        disp = fields.get("disposition") if isinstance(fields, dict) else None
        if disp == "CONFIRMED":
            c += 1
        elif disp == "DISMISSED":
            d += 1
        elif disp == "FIXED":
            f += 1
        elif disp == "STYLE":
            s += 1
        if getattr(rec, "associated_diagnostics", None):
            o += 1
        # Explain existing host labels without changing product placement or
        # disposition counts. A reviewer can echo receipt geometry, so a label
        # alone is insufficient: require host origin and no product observation.
        if (
            isinstance(fields, dict)
            and fields.get("source") == "INFRA"
            and disp == "CONFIRMED"
            and not getattr(rec, "associated_diagnostics", None)
            and getattr(rec, "host_failure_kind", None)
            in ("RECEIPT_SCHEMA", "RECEIPT_COVERAGE", "RECEIPT_EVIDENCE", "RECEIPT_INVALID_GATE")
        ):
            receipt_diagnostics += 1
    unresolved = getattr(block, "unresolved_product_candidates", None) or ()
    v = sum(1 for rec in unresolved if getattr(rec, "associated_diagnostics", None))
    u_s = "unknown" if u is None else str(u)
    line = (
        "code-forge: classification product=%s "
        "[not adjudicated: confirmed=%d dismissed=%d fixed=%d style=%d; "
        "with-observations=%d] unresolved=%s [uncertain; with-observations=%d] "
        "quarantine=%d [unverified]" % (p, c, d, f, s, o, u_s, v, q)
    )
    if receipt_diagnostics:
        line += (
            " host-receipt-diagnostics=%d [included in product/confirmed counts; "
            "not source-code findings; still block review]" % receipt_diagnostics
        )
    return line
