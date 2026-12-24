# SPDX-License-Identifier: Apache-2.0
"""Explicit, read-only presentation grouping of completed numbered pilot receipts.

No model inference, state mutation, credit, or automatic semantic equivalence.
The operator supplies a separately reviewed, digest-pinned attestation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

_MAX_BYTES = 32 * 1024 * 1024


class GroupingError(ValueError):
    """Malformed or inconsistent presentation inputs."""


def _require(condition, message):
    if not condition:
        raise GroupingError(message)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 4096


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate object key")
        result[key] = value
    return result


def _bad_constant(_value):
    raise GroupingError("non-finite JSON value")


def _decode(raw):
    _require(len(raw) <= _MAX_BYTES, "input exceeds byte limit")
    value = json.loads(raw, object_pairs_hook=_unique, parse_constant=_bad_constant)
    _require(type(value) is dict, "input must be object")
    return value


def _objects(value):
    _require(type(value) is list and all(type(x) is dict for x in value), "invalid object list")
    return value


def _candidate_receipt_summary(receipt, by_id, linked, original_bindings):
    """Check optional producer claims against the same externally verified receipt.

    This is consistency checking, not proof of actual transmission or semantics.
    """
    if "candidate_adjudication" not in receipt["numbered"]:
        return {"status": "unknown", "candidates": []}
    summaries = []
    status = "consistent_claims_only"
    seen = set()
    attempts = set()
    for row in _objects(receipt["numbered"]["candidate_adjudication"]):
        digest = row.get("receipt_sha256")
        unsigned = {k: v for k, v in row.items() if k != "receipt_sha256"}
        _require(
            _digest(digest)
            and _sha(
                json.dumps(unsigned, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
            )
            == digest,
            "candidate receipt digest mismatch",
        )
        fid = row.get("finding_id")
        _require(fid in linked and fid not in seen, "unknown or repeated candidate receipt")
        seen.add(fid)
        slots = _objects(row.get("slots"))
        expected = original_bindings[fid]
        _require(
            slots == expected
            and all(ref["native_work_identity"] == row.get("work_identity") for ref in linked[fid])
            and row.get("native_disposition") == by_id[fid]["disposition"],
            "candidate receipt slot or disposition mismatch",
        )
        _require(
            row.get("semantic_repair_proven") is False
            and row.get("base_span_read_proven") is False
            and type(row.get("wire_evidence_valid")) is bool,
            "unsupported candidate proof claim",
        )
        owner_status = "not_claimed"
        if row["wire_evidence_valid"]:
            attempt = row.get("attempt_id")
            body = row.get("actual_body_sha256")
            response = row.get("response_sha256")
            artifact = row.get("artifact_id")
            _require(
                _text(attempt) and _text(artifact) and _digest(body) and _digest(response),
                "invalid candidate receipt wire identity",
            )
            _require(attempt not in attempts, "repeated candidate falsifier attempt")
            attempts.add(attempt)
            request = [
                x for x in _objects(receipt.get("entered_requests")) if x.get("attempt_id") == attempt
            ]
            adopted = [
                x
                for x in _objects(receipt.get("adopted_wire_responses"))
                if x.get("attempt_id") == attempt
            ]
            scopes = [
                x for x in _objects(receipt.get("physical_scopes")) if x.get("attempt_id") == attempt
            ]
            _require(
                len(request) == len(adopted) == len(scopes) == 1
                and request[0].get("request_sha256") == body
                and adopted[0].get("request_sha256") == body
                and adopted[0].get("response_sha256") == response
                and adopted[0].get("artifact_id") == artifact
                and adopted[0].get("settled_valid_terminal") is True
                and scopes[0].get("purpose") == "falsify"
                and scopes[0].get("outcome") == "completed"
                and any(
                    r.get("artifact_id") == artifact
                    and r.get("sha256") == response
                    and r.get("partial") is False
                    for r in _objects(scopes[0].get("raw_refs"))
                ),
                "candidate receipt wire records mismatch",
            )
            # The attempt's own scope must identify the work, not merely
            # corroborate a digest supplied by the candidate being checked.
            scope = scopes[0]
            owner_fields = ("finding_id", "work_identity")
            for field in owner_fields:
                if field in scope:
                    _require(scope[field] == row[field], "falsifier owner mismatch")
            if all(field in scope for field in owner_fields):
                owner_status = "consistent_claims_only"
            else:
                # Older producers do not export the owner. A unique attempt
                # and consistent body/response hashes cannot fill that gap.
                owner_status = "unknown"
                status = "unknown"
        summaries.append(
            {
                "finding_id": fid,
                "receipt_sha256": digest,
                "producer_wire_evidence_valid": row["wire_evidence_valid"],
                "wire_owner_status": owner_status,
            }
        )
    _require(seen == set(linked), "incomplete candidate receipt list")
    return {"status": status, "candidates": summaries}


def project(
    receipt_raw: bytes,
    receipt_sha256: str,
    *,
    attestation_raw: bytes | None = None,
    attestation_sha256: str | None = None,
) -> dict:
    """Project groups, pinned to exact receipt and optional operator attestation.

    Attestation digests authenticate bytes, not the reviewer's judgment or identity.
    Only individually confirmed, bound native findings can share a display group.
    The original receipt is the authoritative record; every original slot and
    native finding has a reference in this projection.
    """
    _require(_digest(receipt_sha256) and _sha(receipt_raw) == receipt_sha256, "receipt digest mismatch")
    receipt = _decode(receipt_raw)
    _require(
        receipt.get("wire_complete") is True
        and receipt.get("error") is None
        and receipt.get("current_run_credit") is False
        and receipt.get("native_terminal")
        in ("PASS", "FAIL", "PENDING", "ESCALATED", "DELEGATED", "UNRELIABLE"),
        "receipt is not a completed no-credit pilot",
    )
    _require(receipt["leg"]["arm"] == "numbered", "requires numbered pilot")
    state = receipt["native_state"]
    findings = _objects(state["findings"])
    by_id = {}
    occurrence_by_id = {}
    diagnostics = []
    diagnostic_ids = set()
    diagnostic_occurrences = Counter()
    for native_index, finding in enumerate(findings):
        fid = finding["id"]
        _require(_text(fid), "invalid native finding ID")
        if finding.get("source") == "INFRA":
            _require(fid not in by_id, "diagnostic and candidate ID collision")
            diagnostic_ids.add(fid)
            occurrence = diagnostic_occurrences[fid]
            diagnostic_occurrences[fid] += 1
            diagnostics.append(
                {
                    "native_index": native_index,
                    "id": fid,
                    "occurrence": occurrence,
                    "source": "INFRA",
                    "file": finding.get("file"),
                    "fingerprint": finding.get("fingerprint"),
                    "disposition": finding["disposition"],
                    "native_record_sha256": _sha(
                        json.dumps(
                            finding,
                            ensure_ascii=True,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode()
                    ),
                }
            )
            continue
        _require(fid not in by_id and fid not in diagnostic_ids, "duplicate/invalid native finding")
        by_id[fid] = finding
        occurrence_by_id[fid] = native_index
    refs = []
    ref_keys = set()
    linked = {}
    original_bindings = {}
    roles = _objects(receipt["numbered"]["role_requests"])
    _require(roles, "missing numbered role requests")
    role_attempts = {}
    for role in roles:
        binding = role.get("binding")
        # A rejected/incomplete envelope cannot disappear in a grouping projection.
        _require(type(binding) is dict, "missing numbered binding")
        _require(
            binding.get("physical_send_id") == role.get("wire_attempt_id")
            and _text(binding.get("physical_send_id")),
            "binding owner mismatch",
        )
        attempt_id = binding["physical_send_id"]
        _require(attempt_id not in role_attempts, "duplicate role inventory owner")
        role_attempts[attempt_id] = role
        for slot in _objects(binding["slots"]):
            key = (binding["physical_send_id"], slot["slot_index"])
            _require(
                type(key[1]) is int
                and key[1] >= 0
                and key not in ref_keys
                and _digest(slot.get("original_sha256")),
                "invalid or repeated response slot",
            )
            ref_keys.add(key)
            ref = {
                "physical_send_id": key[0],
                "slot_index": key[1],
                "original_sha256": slot["original_sha256"],
                "response_sha256": slot.get("response_sha256"),
                "bound": slot.get("bound"),
                "native_finding_id": slot.get("native_finding_id"),
                "native_work_identity": slot.get("native_work_identity"),
            }
            refs.append(ref)
            if ref["bound"] is True:
                fid = ref["native_finding_id"]
                _require(
                    fid in by_id
                    and _digest(ref["native_work_identity"])
                    and ("-numbered-" + ref["native_work_identity"]) in fid,
                    "bound slot missing matching native finding",
                )
                ref["native_disposition"] = by_id[fid]["disposition"]
                linked.setdefault(fid, []).append(ref)
                original_bindings.setdefault(fid, []).append(
                    {
                        "physical_send_id": key[0],
                        "request_body_sha256": binding.get("request_body_sha256"),
                        "response_sha256": ref["response_sha256"],
                        "slot_index": key[1],
                        "original_sha256": ref["original_sha256"],
                    }
                )
            else:
                _require(
                    ref["bound"] is False and ref["native_finding_id"] is None,
                    "unbound slot unexpectedly linked",
                )
                ref["native_disposition"] = None
    role_inventory_status = "unknown"
    if "physical_scopes" in receipt:
        # The physical audit inventory is independent of the numbered
        # binding list. Compare all review attempts, including empty replies.
        review_attempts = set()
        for scope in _objects(receipt["physical_scopes"]):
            if scope.get("purpose") != "review":
                continue
            attempt_id = scope.get("attempt_id")
            _require(
                _text(attempt_id)
                and attempt_id not in review_attempts
                and scope.get("outcome") == "completed",
                "invalid review scope in role inventory",
            )
            review_attempts.add(attempt_id)
            if attempt_id in role_attempts:
                for field in ("role", "group_diff_sha256"):
                    if field in scope:
                        _require(
                            scope[field] == role_attempts[attempt_id].get(field),
                            "review scope role inventory mismatch",
                        )
        _require(set(role_attempts) == review_attempts, "role inventory does not match review scopes")
        role_inventory_status = "consistent_claims_only"
    if "role_groups" in receipt:
        # Grouped pilot exports also contain the original group plan.
        expected_roles = set()
        group_names = set()
        for group in _objects(receipt["role_groups"]):
            name, digest = group.get("name"), group.get("diff_sha256")
            _require(
                _text(name) and name not in group_names and _digest(digest),
                "invalid planned role inventory",
            )
            group_names.add(name)
            expected_roles.update((name, digest, role) for role in ("qodo", "expert", "adversarial"))
        actual_roles = [
            (role.get("group"), role.get("group_diff_sha256"), role.get("role")) for role in roles
        ]
        _require(
            len(actual_roles) == len(expected_roles) and set(actual_roles) == expected_roles,
            "role inventory does not match group plan",
        )
    candidate_receipts = _candidate_receipt_summary(receipt, by_id, linked, original_bindings)
    assignments = {}
    if attestation_raw is not None or attestation_sha256 is not None:
        _require(
            attestation_raw is not None
            and _digest(attestation_sha256)
            and _sha(attestation_raw) == attestation_sha256,
            "attestation digest mismatch",
        )
        attestation = _decode(attestation_raw)
        _require(
            set(attestation) == {"schema", "receipt_sha256", "reviewer", "members"}
            and attestation["schema"] == "r7-postsettlement-attestation-v1"
            and attestation["receipt_sha256"] == receipt_sha256
            and _text(attestation["reviewer"]),
            "invalid or stale attestation",
        )
        for row in _objects(attestation["members"]):
            _require(
                set(row)
                == {
                    "finding_id",
                    "root_identity",
                    "failure_condition",
                    "repair_obligation",
                    "proof_sha256",
                }
                and all(
                    _text(row[k]) for k in ("root_identity", "failure_condition", "repair_obligation")
                )
                and _digest(row["proof_sha256"]),
                "invalid explicit equivalence member",
            )
            fid = row["finding_id"]
            _require(
                fid in linked and fid not in assignments and by_id[fid]["disposition"] == "CONFIRMED",
                "unknown, repeated, unbound or unconfirmed member",
            )
            assignments[fid] = row
    groups = {}
    for fid, finding in by_id.items():
        member = assignments.get(fid)
        key = (
            ("single", fid)
            if member is None
            else (
                "operator",
                member["root_identity"],
                member["failure_condition"],
                member["repair_obligation"],
            )
        )
        group = groups.setdefault(
            key,
            {
                "finding_ids": [],
                "native_indices": [],
                "disposition": finding["disposition"],
                "operator_equivalence": list(key[1:]) if member else None,
                "proof_sha256_by_member": {},
            },
        )
        group["finding_ids"].append(fid)
        group["native_indices"].append(occurrence_by_id[fid])
        if member:
            group["proof_sha256_by_member"][fid] = member["proof_sha256"]
    counts = Counter(group["disposition"] for group in groups.values())
    return {
        "schema": "r7-postsettlement-presentation-v1",
        "receipt_sha256": receipt_sha256,
        "attestation_sha256": attestation_sha256,
        "original_slot_count": len(refs),
        "role_inventory_status": role_inventory_status,
        "native_finding_count": len(findings),
        "groups": list(groups.values()),
        "native_candidate_count": len(by_id),
        "native_diagnostic_count": len(diagnostics),
        "diagnostics": diagnostics,
        "slot_refs": refs,
        "display_counts": dict(counts),
        "native_terminal": receipt["native_terminal"],
        "native_verdict": state["verdict"],
        "current_run_credit": False,
        "candidate_receipts": candidate_receipts,
        "scope": "operator-attested display only; not independently verified semantic truth or credit",
    }


def _read(path):
    with Path(path).open("rb") as src:
        return src.read(_MAX_BYTES + 1)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt")
    parser.add_argument("--receipt-sha256", required=True)
    parser.add_argument("--attestation")
    parser.add_argument("--attestation-sha256")
    args = parser.parse_args(argv)
    try:
        result = project(
            _read(args.receipt),
            args.receipt_sha256,
            attestation_raw=_read(args.attestation) if args.attestation else None,
            attestation_sha256=args.attestation_sha256,
        )
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        parser.exit(2, f"invalid grouping input: {type(exc).__name__}\n")
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
