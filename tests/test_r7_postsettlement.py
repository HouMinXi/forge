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
    result = run(receipt)
    assert len(result["groups"]) == 4
    assert result["role_inventory_status"] == "unknown"
    assert result["review_slot_wire_status"] == "unknown"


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
            "actual_body_sha256": sha(f"body-{i}".encode()),
            "response_sha256": sha(f"response-{i}".encode()),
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
                "finding_id": fid,
                "work_identity": row["work_identity"],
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
    receipt["physical_scopes"].extend(
        {"attempt_id": role["wire_attempt_id"], "purpose": "review", "outcome": "completed"}
        for role in receipt["numbered"]["role_requests"]
    )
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
    summary = run(receipt)["candidate_receipts"]["candidates"][0]
    assert not summary["producer_wire_evidence_valid"]
    assert summary["wire_owner_status"] == "not_claimed"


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


def test_candidate_wire_reciprocal_swap_rejected():
    receipt = candidate_fixture()
    a, b = receipt["numbered"]["candidate_adjudication"][:2]
    for key in ("attempt_id", "actual_body_sha256", "response_sha256", "artifact_id"):
        a[key], b[key] = b[key], a[key]
    _seal_candidate(a)
    _seal_candidate(b)
    with pytest.raises(GroupingError, match="falsifier owner mismatch"):
        run(receipt)


@pytest.mark.parametrize("missing", ["finding_id", "work_identity", "both"])
def test_legacy_candidate_wire_owner_unknown(missing):
    receipt = candidate_fixture()
    scope = receipt["physical_scopes"][0]
    for key in ("finding_id", "work_identity"):
        if missing in (key, "both"):
            del scope[key]
    result = run(receipt)
    summary = result["candidate_receipts"]
    assert summary["status"] == "unknown"
    assert summary["candidates"][0]["wire_owner_status"] == "unknown"
    assert summary["candidates"][1]["wire_owner_status"] == "consistent_claims_only"
    assert result["original_slot_count"] == 6
    assert result["current_run_credit"] is False


@pytest.mark.parametrize("field", ["finding_id", "work_identity"])
def test_candidate_wire_owner_mismatch_rejected(field):
    receipt = candidate_fixture()
    scope = receipt["physical_scopes"][0]
    scope[field] = receipt["physical_scopes"][1][field]
    with pytest.raises(GroupingError, match="falsifier owner mismatch"):
        run(receipt)


def test_empty_role_inventory_refused_by_cli(tmp_path):
    receipt, _ = fixture()
    receipt["numbered"]["role_requests"] = []
    with pytest.raises(GroupingError, match="missing numbered role requests"):
        run(receipt)
    raw = encode(receipt)
    target = tmp_path / "receipt.json"
    target.write_bytes(raw)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "code_forge.r7_postsettlement",
            str(target),
            "--receipt-sha256",
            sha(raw),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2 and not result.stdout


def test_explicit_empty_slots_with_completed_role_allowed():
    receipt, _ = fixture()
    role = receipt["numbered"]["role_requests"][0]
    role["binding"]["slots"] = []
    receipt["numbered"]["role_requests"] = [role]
    receipt["native_state"]["findings"] = []
    receipt["physical_scopes"] = [
        {"attempt_id": role["wire_attempt_id"], "purpose": "review", "outcome": "completed"}
    ]
    result = run(receipt)
    assert result["original_slot_count"] == 0
    assert result["role_inventory_status"] == "consistent_claims_only"
    assert result["groups"] == []
    assert result["current_run_credit"] is False


@pytest.mark.parametrize(
    "fault", ["omitted_role", "duplicate_empty_role", "wrong_scope", "incomplete_scope"]
)
def test_numbered_role_inventory_against_review_scopes(fault):
    receipt = candidate_fixture()
    del receipt["numbered"]["candidate_adjudication"]
    roles = receipt["numbered"]["role_requests"]
    if fault == "omitted_role":
        roles.pop()
    elif fault == "duplicate_empty_role":
        roles[0]["binding"]["slots"] = []
        roles.append(copy.deepcopy(roles[0]))
    else:
        scope = receipt["physical_scopes"][-1]
        if fault == "wrong_scope":
            scope["attempt_id"] = "different-review"
        else:
            scope["outcome"] = "failed"
    with pytest.raises(GroupingError, match="role inventory"):
        run(receipt)


@pytest.mark.parametrize("omitted", [False, True])
def test_group_plan_detects_joint_omission(omitted):
    receipt, _ = fixture()
    roles = receipt["numbered"]["role_requests"][:3]
    receipt["numbered"]["role_requests"] = roles
    receipt["native_state"]["findings"] = receipt["native_state"]["findings"][:3]
    receipt["role_groups"] = [{"name": "g0", "diff_sha256": "d" * 64}]
    receipt["physical_scopes"] = []
    for row, role in zip(roles, ("qodo", "expert", "adversarial"), strict=True):
        row.update(group="g0", group_diff_sha256="d" * 64, role=role)
        receipt["physical_scopes"].append(
            {
                "attempt_id": row["wire_attempt_id"],
                "purpose": "review",
                "outcome": "completed",
                "role": role,
                "group_diff_sha256": "d" * 64,
            }
        )
    if omitted:
        roles.pop()
        receipt["physical_scopes"].pop()
        with pytest.raises(GroupingError, match="group plan"):
            run(receipt)
    else:
        assert run(receipt)["role_inventory_status"] == "consistent_claims_only"


def test_legacy_reciprocal_wire_swap_is_not_certified():
    receipt = candidate_fixture()
    a, b = receipt["numbered"]["candidate_adjudication"][:2]
    for scope in receipt["physical_scopes"][:2]:
        del scope["finding_id"]
        del scope["work_identity"]
    for key in ("attempt_id", "actual_body_sha256", "response_sha256", "artifact_id"):
        a[key], b[key] = b[key], a[key]
    _seal_candidate(a)
    _seal_candidate(b)
    summary = run(receipt)["candidate_receipts"]
    assert summary["status"] == "unknown"
    assert [row["wire_owner_status"] for row in summary["candidates"]] == [
        "unknown",
        "unknown",
        "consistent_claims_only",
        "consistent_claims_only",
    ]


def review_wire_fixture():
    receipt = candidate_fixture()
    # HTTP envelope bytes and inner numbered JSON are different hash domains.
    for index, role in enumerate(receipt["numbered"]["role_requests"]):
        attempt = role["wire_attempt_id"]
        binding = role["binding"]
        body = sha(f"review-body-{index}".encode())
        outer = sha(f"outer-http-{index}".encode())
        inner = sha(f"inner-numbered-{index}".encode())
        binding["request_body_sha256"] = body
        for slot in binding["slots"]:
            slot["response_sha256"] = inner
        role.update(actual_body_sha256=body, actual_response_sha256=outer)
        receipt["entered_requests"].append({"attempt_id": attempt, "request_sha256": body})
        receipt["adopted_wire_responses"].append(
            {
                "attempt_id": attempt,
                "request_sha256": body,
                "response_sha256": outer,
                "inner_response_sha256": inner,
                "settled_valid_terminal": True,
            }
        )
        candidate = receipt["numbered"]["candidate_adjudication"][index]
        for slot in candidate["slots"]:
            slot.update(request_body_sha256=body, response_sha256=inner)
        _seal_candidate(candidate)
    return receipt


def test_review_slot_wire_binding_matches_distinct_hash_domains():
    receipt = review_wire_fixture()
    result = run(receipt)
    assert result["review_slot_wire_status"] == "consistent_claims_only"
    assert result["role_inventory_status"] == "consistent_claims_only"
    assert result["candidate_receipts"]["status"] == "consistent_claims_only"
    assert result["original_slot_count"] == 6
    assert result["current_run_credit"] is False


@pytest.mark.parametrize("fault", ["inner", "request", "outer", "terminal", "duplicate", "unbound"])
def test_review_slot_wire_conflict_refused(fault):
    receipt = review_wire_fixture()
    role = receipt["numbered"]["role_requests"][0]
    binding = role["binding"]
    candidate = receipt["numbered"]["candidate_adjudication"][0]
    adopted = receipt["adopted_wire_responses"][4]
    if fault == "inner":
        # Keep the candidate and original slot list mutually consistent.
        for slot in binding["slots"]:
            slot["response_sha256"] = "a" * 64
        for slot in candidate["slots"]:
            slot["response_sha256"] = "a" * 64
        _seal_candidate(candidate)
    elif fault == "request":
        binding["request_body_sha256"] = "b" * 64
        for slot in candidate["slots"]:
            slot["request_body_sha256"] = "b" * 64
        _seal_candidate(candidate)
    elif fault == "outer":
        role["actual_response_sha256"] = "c" * 64
    elif fault == "terminal":
        adopted["settled_valid_terminal"] = False
    elif fault == "duplicate":
        receipt["adopted_wire_responses"].append(copy.deepcopy(adopted))
    else:
        binding["slots"][-1]["response_sha256"] = "d" * 64
    with pytest.raises(GroupingError, match="review wire"):
        run(receipt)


@pytest.mark.parametrize("missing", ["inner", "entered", "adopted"])
def test_review_slot_wire_legacy_unknown(missing):
    receipt = review_wire_fixture()
    if missing == "inner":
        del receipt["adopted_wire_responses"][4]["inner_response_sha256"]
    elif missing == "entered":
        receipt["entered_requests"].pop(4)
    else:
        receipt["adopted_wire_responses"].pop(4)
    result = run(receipt)
    assert result["review_slot_wire_status"] == "unknown"
    assert result["review_slot_wire_roles"][0]["status"] == "unknown"
    assert result["review_slot_wire_roles"][1]["status"] == "consistent_claims_only"
    assert result["role_inventory_status"] == "consistent_claims_only"
    assert result["original_slot_count"] == 6


@pytest.mark.parametrize("field", ["response_sha256", "request_body_sha256"])
def test_review_slot_digest_format_refused(field):
    receipt, _ = fixture()
    binding = receipt["numbered"]["role_requests"][0]["binding"]
    target = binding if field == "request_body_sha256" else binding["slots"][0]
    target[field] = "not-a-digest"
    with pytest.raises(GroupingError, match="review wire"):
        run(receipt)


@pytest.mark.parametrize("field", ["leg", "slot_id", "finding_id", "disposition", "group"])
def test_project_malformed_inputs_grouping_error(field):
    receipt, _ = fixture()
    if field == "leg":
        receipt["leg"] = []
    elif field == "slot_id":
        receipt["numbered"]["role_requests"][0]["binding"]["slots"][0]["native_finding_id"] = []
    elif field == "finding_id":
        del receipt["native_state"]["findings"][0]["id"]
    elif field == "disposition":
        receipt["native_state"]["findings"][0]["disposition"] = []
    else:
        receipt["role_groups"] = [{"name": "g0", "diff_sha256": "d" * 64}]
        roles = receipt["numbered"]["role_requests"][:3]
        receipt["numbered"]["role_requests"] = roles
        for role, name in zip(roles, ("qodo", "expert", "adversarial"), strict=True):
            role.update(group=[], group_diff_sha256="d" * 64, role=name)
    with pytest.raises(GroupingError):
        run(receipt)


@pytest.mark.parametrize("literal", [b"1e309", b"-1e309", b"NaN", b"Infinity"])
def test_cli_rejects_nonfinite_numeric_value(literal, tmp_path):
    receipt, _ = fixture()
    receipt["native_state"]["findings"][0]["source"] = "INFRA"
    receipt["native_state"]["findings"][0]["file"] = "overflow-marker"
    # No slot should bind the diagnostic.
    receipt["numbered"]["role_requests"][0]["binding"]["slots"] = []
    raw = encode(receipt).replace(b'"overflow-marker"', literal)
    target = tmp_path / "receipt.json"
    target.write_bytes(raw)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "code_forge.r7_postsettlement",
            str(target),
            "--receipt-sha256",
            sha(raw),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2 and not result.stdout
    with pytest.raises(GroupingError):
        project(raw, sha(raw))


@pytest.mark.parametrize("missing", ["adopted", "entered", "inner"])
def test_review_wire_partial_information_cannot_mask_mismatch(missing):
    receipt = review_wire_fixture()
    if missing == "adopted":
        receipt["adopted_wire_responses"].pop(4)
        receipt["entered_requests"][4]["request_sha256"] = "a" * 64
    elif missing == "entered":
        receipt["entered_requests"].pop(4)
        receipt["adopted_wire_responses"][4]["request_sha256"] = "b" * 64
    else:
        del receipt["adopted_wire_responses"][4]["inner_response_sha256"]
        receipt["adopted_wire_responses"][4]["response_sha256"] = "c" * 64
    with pytest.raises(GroupingError, match="review wire"):
        run(receipt)


@pytest.mark.parametrize("kind", ["candidate", "attestation"])
def test_unhashable_member_id_is_grouping_error(kind):
    if kind == "candidate":
        receipt = candidate_fixture()
        row = receipt["numbered"]["candidate_adjudication"][0]
        row["finding_id"] = []
        _seal_candidate(row)
        with pytest.raises(GroupingError):
            run(receipt)
    else:
        receipt, attestation = fixture()
        attestation["members"][0]["finding_id"] = {}
        with pytest.raises(GroupingError):
            run(receipt, attestation)


def test_review_wire_empty_slots_without_response_binding_is_unknown():
    receipt = review_wire_fixture()
    del receipt["numbered"]["candidate_adjudication"]
    binding = receipt["numbered"]["role_requests"][0]["binding"]
    binding["slots"] = []
    assert run(receipt)["review_slot_wire_roles"][0]["status"] == "unknown"
    binding["response_sha256"] = receipt["adopted_wire_responses"][4]["inner_response_sha256"]
    result = run(receipt)
    assert result["review_slot_wire_roles"][0]["status"] == "consistent_claims_only"
    assert result["current_run_credit"] is False


def test_finite_json_numbers_still_allowed():
    receipt, _ = fixture()
    receipt["ignored_extension"] = 1.25e200
    assert run(receipt)["original_slot_count"] == 6
