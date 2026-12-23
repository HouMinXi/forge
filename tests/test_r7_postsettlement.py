# SPDX-License-Identifier: Apache-2.0
"""Explicit operator-signed-off display grouping; no network or semantic oracle."""

import copy
import hashlib
import json
import subprocess
import sys

import pytest

from code_forge.r7_postsettlement import GroupingError, project


def encode(value):
    return json.dumps(value, sort_keys=True).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def fixture():
    ids = [f"l1-role-numbered-{i * 64}-slice" for i in "abcd"]
    findings = [
        {
            "id": fid,
            "disposition": "CONFIRMED" if n != 3 else "UNCERTAIN",
            "file": "caller.py" if n == 0 else "same.py",
            "line_range": [3, 4],
        }
        for n, fid in enumerate(ids)
    ]
    roles = []
    for i, fid in enumerate(ids):
        physical = f"send-{i}"
        slots = [
            {
                "slot_index": slot,
                "bound": True,
                "original_sha256": str(i) * 64,
                "response_sha256": "f" * 64,
                "native_finding_id": fid,
                "native_work_identity": "abcd"[i] * 64,
            }
            for slot in range(2 if i == 0 else 1)
        ]
        roles.append(
            {"wire_attempt_id": physical, "binding": {"physical_send_id": physical, "slots": slots}}
        )
    roles[0]["binding"]["slots"].append({"slot_index": 2, "bound": False, "original_sha256": "e" * 64})
    receipt = {
        "wire_complete": True,
        "error": None,
        "current_run_credit": False,
        "native_terminal": "FAIL",
        "leg": {"arm": "numbered"},
        "native_state": {"findings": findings, "verdict": "FAIL"},
        "numbered": {"role_requests": roles},
    }
    attestation = {
        "schema": "r7-postsettlement-attestation-v1",
        "receipt_sha256": sha(encode(receipt)),
        "reviewer": "independent operator",
        "members": [],
    }
    for i in range(3):
        attestation["members"].append(
            {
                "finding_id": ids[i],
                "root_identity": "callee check",
                "failure_condition": "negative amount" if i < 2 else "zero amount",
                "repair_obligation": "preserve positive acceptance",
                "proof_sha256": "f" * 64,
            }
        )
    return receipt, attestation


def run(receipt, attestation=None):
    raw = encode(receipt)
    a = encode(attestation) if attestation is not None else None
    return project(raw, sha(raw), attestation_raw=a, attestation_sha256=sha(a) if a else None)


def test_explicit_post_settlement_counts_conserve_slots():
    receipt, attestation = fixture()
    orig = copy.deepcopy(receipt)
    output = run(receipt, attestation)
    assert receipt == orig
    assert output["native_finding_count"] == 4 and output["original_slot_count"] == 6
    assert [len(x["finding_ids"]) for x in output["groups"]] == [2, 1, 1]
    assert output["display_counts"] == {"CONFIRMED": 2, "UNCERTAIN": 1}
    assert output["native_verdict"] == "FAIL" and output["current_run_credit"] is False
    assert len({(s["physical_send_id"], s["slot_index"]) for s in output["slot_refs"]}) == 6
    assert any(not s["bound"] for s in output["slot_refs"])


def test_no_attestation_never_infers_equivalence():
    receipt, _ = fixture()
    assert len(run(receipt)["groups"]) == 4


def test_same_root_conflicting_repair_retains_separate_members():
    receipt, attestation = fixture()
    attestation["members"][1]["repair_obligation"] = "preserve negative rejection"
    assert len(run(receipt, attestation)["groups"]) == 4


def test_unconfirmed_member_rejected():
    receipt, attestation = fixture()
    attestation["members"][1]["finding_id"] = receipt["native_state"]["findings"][3]["id"]
    with pytest.raises(GroupingError, match="unconfirmed"):
        run(receipt, attestation)


def test_stale_attestation_rejected():
    receipt, attestation = fixture()
    receipt["native_state"]["findings"][0]["line_range"] = [5, 6]
    with pytest.raises(GroupingError, match="stale"):
        run(receipt, attestation)


def test_wrong_owner_rejected():
    receipt, _ = fixture()
    receipt["numbered"]["role_requests"][0]["wire_attempt_id"] = "foreign"
    with pytest.raises(GroupingError, match="owner"):
        run(receipt)


def test_duplicate_slot_rejected():
    receipt, _ = fixture()
    slots = receipt["numbered"]["role_requests"][0]["binding"]["slots"]
    slots.append(slots[0])
    with pytest.raises(GroupingError, match="repeated response slot"):
        run(receipt)


def test_incomplete_receipt_rejected():
    receipt, _ = fixture()
    receipt["wire_complete"] = False
    with pytest.raises(GroupingError, match="completed"):
        run(receipt)


def test_cli_uses_exact_pinned_inputs(tmp_path):
    receipt, attestation = fixture()
    raw = encode(receipt)
    a = encode(attestation)
    (tmp_path / "receipt.json").write_bytes(raw)
    (tmp_path / "attestation.json").write_bytes(a)
    cmd = [
        sys.executable,
        "-m",
        "code_forge.r7_postsettlement",
        str(tmp_path / "receipt.json"),
        "--receipt-sha256",
        sha(raw),
        "--attestation",
        str(tmp_path / "attestation.json"),
        "--attestation-sha256",
        sha(a),
    ]
    result = subprocess.run(cmd, capture_output=True, check=True)
    assert json.loads(result.stdout) == run(receipt, attestation)
    (tmp_path / "attestation.json").write_bytes(a + b" ")
    result = subprocess.run(cmd, capture_output=True, check=False)
    assert result.returncode == 2 and not result.stdout


def _add_infra(receipt):
    findings = receipt["native_state"]["findings"]
    for n, index in enumerate((1, 4)):
        findings.insert(
            index,
            {
                "source": "INFRA",
                "id": "RECEIPT_INVALID",
                "file": "<receipt-evidence>",
                "fingerprint": f"receipt-invalid-{n}",
                "disposition": "CONFIRMED",
            },
        )


def test_repeated_infra_confirmed_preserved_as_diagnostics_not_defects():
    receipt, _ = fixture()
    orig = run(receipt)
    _add_infra(receipt)
    output = run(receipt)
    assert output["display_counts"] == orig["display_counts"]
    assert output["native_finding_count"] == 6
    assert output["native_candidate_count"] == 4
    assert output["native_diagnostic_count"] == 2
    assert [r["native_index"] for r in output["diagnostics"]] == [1, 4]
    assert [r["occurrence"] for r in output["diagnostics"]] == [0, 1]
    assert [r["fingerprint"] for r in output["diagnostics"]] == [
        "receipt-invalid-0",
        "receipt-invalid-1",
    ]
    assert len({r["native_record_sha256"] for r in output["diagnostics"]}) == 2
    assert sorted(i for group in output["groups"] for i in group["native_indices"]) == [0, 2, 3, 5]
    assert output["slot_refs"] == orig["slot_refs"]
    assert output["native_terminal"] == orig["native_terminal"]
    assert output["native_verdict"] == orig["native_verdict"]
    assert output["current_run_credit"] is False


def test_infra_cannot_be_attested_as_defect():
    receipt, attestation = fixture()
    _add_infra(receipt)
    attestation["receipt_sha256"] = sha(encode(receipt))
    attestation["members"][0]["finding_id"] = "RECEIPT_INVALID"
    with pytest.raises(GroupingError, match="unbound"):
        run(receipt, attestation)


def test_infra_receipts_missing_binding_fail_closed():
    receipt, _ = fixture()
    _add_infra(receipt)
    del receipt["numbered"]["role_requests"][1]["binding"]
    with pytest.raises(GroupingError, match="missing numbered binding"):
        run(receipt)


def test_repeated_native_candidate_id_still_rejected():
    receipt, _ = fixture()
    receipt["native_state"]["findings"].append(receipt["native_state"]["findings"][0])
    with pytest.raises(GroupingError, match="duplicate/invalid native finding"):
        run(receipt)


def _seal_candidate(row):
    row.pop("receipt_sha256", None)
    row["receipt_sha256"] = sha(
        json.dumps(row, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    )


def candidate_fixture():
    receipt, _ = fixture()
    receipt["entered_requests"] = []
    receipt["adopted_wire_responses"] = []
    receipt["physical_scopes"] = []
    rows = []
    for i, role in enumerate(receipt["numbered"]["role_requests"]):
        binding = role["binding"]
        binding["request_body_sha256"] = "a" * 64
        refs = [s for s in binding["slots"] if s["bound"]]
        fid = refs[0]["native_finding_id"]
        row = {
            "finding_id": fid,
            "work_identity": refs[0]["native_work_identity"],
            "native_disposition": receipt["native_state"]["findings"][i]["disposition"],
            "wire_evidence_valid": True,
            "semantic_repair_proven": False,
            "base_span_read_proven": False,
            "slots": [
                {
                    "physical_send_id": binding["physical_send_id"],
                    "request_body_sha256": binding["request_body_sha256"],
                    "response_sha256": s["response_sha256"],
                    "slot_index": s["slot_index"],
                    "original_sha256": s["original_sha256"],
                }
                for s in refs
            ],
            "attempt_id": f"falsify-{i}",
            "actual_body_sha256": "b" * 64,
            "response_sha256": "c" * 64,
            "artifact_id": f"artifact-{i}",
        }
        receipt["entered_requests"].append(
            {"attempt_id": row["attempt_id"], "request_sha256": row["actual_body_sha256"]}
        )
        receipt["adopted_wire_responses"].append(
            {
                "attempt_id": row["attempt_id"],
                "request_sha256": row["actual_body_sha256"],
                "response_sha256": row["response_sha256"],
                "artifact_id": row["artifact_id"],
                "settled_valid_terminal": True,
            }
        )
        receipt["physical_scopes"].append(
            {
                "attempt_id": row["attempt_id"],
                "purpose": "falsify",
                "outcome": "completed",
                "raw_refs": [
                    {
                        "artifact_id": row["artifact_id"],
                        "sha256": row["response_sha256"],
                        "partial": False,
                    }
                ],
            }
        )
        _seal_candidate(row)
        rows.append(row)
    receipt["numbered"]["candidate_adjudication"] = rows
    return receipt


def test_candidate_adjudication_optional_consistency_only(tmp_path):
    receipt, _ = fixture()
    assert run(receipt)["candidate_receipts"] == {"status": "unknown", "candidates": []}
    receipt = candidate_fixture()
    projected = run(receipt)
    assert projected["candidate_receipts"]["status"] == "consistent_claims_only"
    assert len(projected["candidate_receipts"]["candidates"]) == 4
    assert projected["current_run_credit"] is False
    assert projected["native_verdict"] == receipt["native_state"]["verdict"]
    raw = encode(receipt)
    target = tmp_path / "candidate.json"
    target.write_bytes(raw)
    cmd = [
        sys.executable,
        "-m",
        "code_forge.r7_postsettlement",
        str(target),
        "--receipt-sha256",
        sha(raw),
    ]
    result = subprocess.run(cmd, capture_output=True, check=True)
    assert json.loads(result.stdout) == projected
    row = receipt["numbered"]["candidate_adjudication"][0]
    row["wire_evidence_valid"] = False
    _seal_candidate(row)
    assert not run(receipt)["candidate_receipts"]["candidates"][0]["producer_wire_evidence_valid"]


@pytest.mark.parametrize(
    "fault",
    ["digest", "slot", "disposition", "body", "response", "partial", "missing", "semantic", "attempt"],
)
def test_candidate_adjudication_inconsistent_refused(fault):
    receipt = candidate_fixture()
    rows = receipt["numbered"]["candidate_adjudication"]
    row = rows[0]
    if fault == "digest":
        row["receipt_sha256"] = "f" * 64
    elif fault == "slot":
        row["slots"][0]["slot_index"] = 999
    elif fault == "disposition":
        row["native_disposition"] = "DISMISSED"
    elif fault == "body":
        row["actual_body_sha256"] = "d" * 64
    elif fault == "response":
        row["response_sha256"] = "d" * 64
    elif fault == "partial":
        receipt["physical_scopes"][0]["raw_refs"][0]["partial"] = True
    elif fault == "missing":
        rows.pop(0)
    elif fault == "attempt":
        for k in ("attempt_id", "actual_body_sha256", "response_sha256", "artifact_id"):
            row[k] = rows[1][k]
    else:
        row["semantic_repair_proven"] = True
    if fault != "digest":
        _seal_candidate(row)
    with pytest.raises(GroupingError):
        run(receipt)
