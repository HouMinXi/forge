"""Synthetic passive settlement-accounting controls."""

import hashlib
import json
from dataclasses import replace

import pytest

from code_forge.evidence_accounting import (
    RoundObservation,
    SlotObservation,
    audit_replay,
    audit_round,
)
from code_forge.evidence_binding import bind
from code_forge.visible_evidence import VisibleEvidence, VisibleManifest

from code_forge.frozen_source import SourceSpan
from code_forge.numbered_response import CompletionReceipt, ResponseLimits, parse_numbered_response


def span(path):
    return SourceSpan("fixture", "tree", "blob", path, 1, 1, "digest")


def envelope(body_digest, findings, *, root=True):
    payload = {"findings": findings}
    if root:
        payload["code_excerpts"] = []
    body = json.dumps(payload).encode()
    receipt = CompletionReceipt(
        physical_send_id="send-1",
        response_send_id="send-1",
        response_sha256=hashlib.sha256(body).hexdigest(),
        request_body_digest=body_digest,
        http_complete=True,
        choice_index=0,
        expected_choice_index=0,
        finish_reason="stop",
        refused_or_filtered=False,
        tool_call=False,
        streaming=True,
        done_frame=True,
        stop_sequence_configured=False,
        verified_transport=True,
    )
    return parse_numbered_response(body, receipt, ResponseLimits(4096, 8, 10, 10, 64))


def finding(refs, primary="r1:a"):
    return {
        "description": "synthetic claim",
        "severity": "P2",
        "primary_ref": primary,
        "evidence_refs": refs,
    }


def sha(body):
    return hashlib.sha256(body).hexdigest()


def fixture(findings):
    body_digest = "a" * 64
    env = envelope(body_digest, findings)
    manifest = VisibleManifest("r1", body_digest, (VisibleEvidence("r1:a", span("a"), 0, 0),))
    batch = bind(env, manifest)
    record = RoundObservation(
        "round-1",
        env.physical_send_id,
        env.request_body_digest,
        env.response_sha256,
        sha(env.original_root_fields),
        True,
        True,
        0,
        0,
        tuple(SlotObservation(slot.index, sha(slot.original_json), "dismissed") for slot in env.slots),
    )
    return env, batch, record


def test_explicit_zero_with_independent_root_gate():
    env, batch, record = fixture([])
    observed = replace(record, clean_after=1)
    assert audit_round(env, batch, observed).consistent
    no_root = replace(observed, original_root_coverage_passed=False)
    assert not audit_round(env, batch, no_root).consistent


def test_unbound_slot_cannot_disappear_even_with_root_coverage():
    env, batch, record = fixture([finding(["old:x"], "old:x")])
    bad = replace(record, slots=(), clean_after=1)
    result = audit_round(env, batch, bad)
    assert result.unresolved_indices == (0,)
    assert not result.consistent
    assert "original slots missing from settlement receipt" in result.issues
    assert "new clean credit unsupported by recorded evidence" in result.issues


def test_unbound_sibling_and_legitimate_sibling_kept_separate():
    env, batch, record = fixture([finding(["r1:a"]), finding(["bad"], "bad")])
    observed = replace(
        record,
        slots=(record.slots[0], replace(record.slots[1], disposition="uncertain")),
    )
    result = audit_round(env, batch, observed)
    assert result.consistent
    assert result.unresolved_indices == (1,)
    assert not audit_round(env, batch, replace(observed, clean_after=1)).consistent


def test_bad_slot_not_resolved_by_copying_other_digest():
    env, batch, record = fixture([finding(["r1:a"]), finding(["bad"], "bad")])
    copied = replace(record.slots[1], original_sha256=record.slots[0].original_sha256)
    result = audit_round(env, batch, replace(record, slots=(record.slots[0], copied)))
    assert "recorded slot digest mismatch" in result.issues


@pytest.mark.parametrize(
    "field", ["physical_send_id", "request_sha256", "response_sha256", "root_fields_sha256"]
)
def test_mismatch_does_not_gain_credit(field):
    env, batch, record = fixture([])
    wrong = replace(record, **{field: "wrong"}, clean_after=1)
    assert not audit_round(env, batch, wrong).consistent


def test_failed_envelope_not_zero():
    _, _, record = fixture([])
    assert audit_round(None, None, replace(record, incomplete=True)).consistent
    assert not audit_round(None, None, replace(record, clean_after=1)).consistent
    assert not audit_round(None, None, replace(record, clean_after=1, incomplete=True)).consistent


def test_binding_error_requires_incomplete_and_blocks_new_credit():
    env, _, record = fixture([])
    batch = bind(env, VisibleManifest("r1", "b" * 64, ()))
    assert batch.error == "request body digest mismatch"

    complete = audit_round(env, batch, record)
    assert not complete.reported_new_credit
    assert not complete.consistent
    assert "binding error not recorded incomplete" in complete.issues

    incomplete = audit_round(env, batch, replace(record, incomplete=True))
    assert incomplete.consistent

    credit = audit_round(env, batch, replace(record, clean_after=1, incomplete=True))
    assert not credit.consistent
    assert "new clean credit unsupported by recorded evidence" in credit.issues


def test_repeated_replay_does_not_change_credit_or_origin():
    _, _, record = fixture([])
    settled = replace(record, clean_after=1)
    replay = replace(settled, clean_before=1)
    assert audit_replay(settled, replay) == ()
    assert audit_replay(replay, replay) == ()
    assert audit_replay(replay, replace(replay, request_sha256="wrong"))
    assert audit_replay(replay, replace(replay, clean_after=2))


def test_unbound_confirmed_is_always_invalid():
    env, batch, record = fixture([finding(["bad"], "bad")])
    slot = replace(record.slots[0], disposition="confirmed", independent_disposition_verified=True)
    assert not audit_round(env, batch, replace(record, slots=(slot,))).consistent


def test_root_array_missing_is_not_root_coverage():
    _, _, record = fixture([])
    env = envelope(record.request_sha256, [], root=False)
    manifest = VisibleManifest("r1", record.request_sha256, ())
    audit = audit_round(
        env,
        bind(env, manifest),
        replace(
            record,
            response_sha256=env.response_sha256,
            root_fields_sha256=sha(env.original_root_fields),
            clean_after=1,
        ),
    )
    assert "root coverage claimed without explicit root array" in audit.issues
    assert not audit.consistent


def test_native_recurring_confirmed_credit_is_indeterminate_without_basis(tmp_path):
    """Actual LOCAL recurrence, then passive audit of the fixed response."""
    from pathlib import Path
    from code_forge.autofix import StubAutoFixer
    from code_forge.baseline import ResolvedReview
    from code_forge.falsify import StubFalsifier
    from code_forge.llm_invoke import Usage
    from code_forge.machine import StateMachine
    from code_forge.source import compute_source_hash
    from code_forge.state import Disposition, Mode, StateFinding, load_state
    from tests._outside_gate import outside_gate_root

    # Single harmless P3 finding on a diff with 20 additions, below the
    # native recurrence density threshold. No threshold or gate is patched.
    content = "".join(f"const value{i} = {i};\n" for i in range(20))
    (tmp_path / "control.ts").write_text(content)
    diff = (
        "diff --git a/control.ts b/control.ts\n--- /dev/null\n+++ b/control.ts\n"
        "@@ -0,0 +1,20 @@\n" + "".join("+" + line for line in content.splitlines(keepends=True))
    )
    excerpts = [
        {"file": "control.ts", "start_line": 1, "end_line": 20, "content": content, "pass_name": name}
        for name in ("qodo", "expert", "adversarial")
    ]
    candidate = {
        **finding(["r1:a"]),
        "description": "P3: synthetic repeated naming note",
        "severity": "P3",
    }
    body = json.dumps({"findings": [candidate], "code_excerpts": excerpts}).encode()
    receipt = CompletionReceipt(
        "send-1",
        "send-1",
        sha(body),
        "a" * 64,
        True,
        0,
        0,
        "stop",
        False,
        False,
        True,
        True,
        False,
        True,
    )
    parsed = parse_numbered_response(body, receipt, ResponseLimits(8192, 12, 8, 4, 64))
    manifest = VisibleManifest("r1", "a" * 64, (VisibleEvidence("r1:a", span("control.ts"), 0, 0),))
    batch = bind(parsed, manifest)
    assert batch.bindings[0].bound

    class ConfirmFixture(StubFalsifier):
        def falsify(self, finding):
            return Disposition.CONFIRMED

    def provider():
        return (
            [
                StateFinding(
                    id="l1-qodo-synthetic-repeat",
                    fingerprint="synthetic-repeat",
                    source="L1",
                    disposition=Disposition.UNCERTAIN,
                    file="control.ts",
                    line_range=[1, 1],
                    description=candidate["description"],
                    severity="P3",
                    excerpt=content.splitlines(keepends=True)[0],
                )
            ],
            excerpts,
            Usage(),
            0.0,
        )

    machine = StateMachine(
        mode=Mode.LOCAL,
        falsifier=ConfirmFixture(),
        autofixer=StubAutoFixer(),
        revert_fn=lambda finding: None,
        resolved_review=ResolvedReview([Path("control.ts")], None, diff, "git"),
        source_hash=compute_source_hash(git_diff=diff),
        baseline_spec_repr="synthetic repeated advisory",
        cwd=tmp_path,
        test_config_root=outside_gate_root(tmp_path),
        registry={},
        l0_runner=lambda *args: ([], []),
        l1_provider=provider,
        l2_runner=lambda *args, **kwargs: ([], []),
        max_total_rounds=2,
    )
    machine.run()
    state = load_state(tmp_path / ".code-forge/state.json")
    first, second = state.round_history
    assert first["fixpoint"] == "RESET"
    assert second["fixpoint"] == "CLEAN"
    assert second["clean_credit_action"] == "earned"
    assert second["clean_rounds_after"] == first["clean_rounds_after"] + 1
    confirmed = next(f for f in state.findings if f.fingerprint == "synthetic-repeat")
    assert confirmed.disposition is Disposition.CONFIRMED
    observed = RoundObservation(
        "round-2",
        parsed.physical_send_id,
        parsed.request_body_digest,
        parsed.response_sha256,
        sha(parsed.original_root_fields),
        True,
        True,
        first["clean_rounds_after"],
        second["clean_rounds_after"],
        (SlotObservation(0, sha(parsed.slots[0].original_json), confirmed.disposition.value.lower()),),
    )
    result = audit_round(parsed, batch, observed)
    assert not result.issues
    assert result.unresolved_indices == ()
    assert result.indeterminate_indices == (0,)
    assert result.consistency == "indeterminate"


def test_bound_confirmed_uncertainty_does_not_hide_known_contradiction():
    env, batch, record = fixture([finding(["r1:a"]), finding(["old:x"], "old:x")])
    observed = replace(
        record,
        clean_after=1,
        slots=(
            replace(record.slots[0], disposition="confirmed"),
            replace(record.slots[1], disposition="confirmed"),
        ),
    )
    result = audit_round(env, batch, observed)
    assert result.consistency == "inconsistent"
    assert result.indeterminate_indices == (0,)
    assert result.unresolved_indices == (1,)
    assert "unbound slot recorded confirmed" in result.issues


def test_bound_confirmed_credit_with_missing_root_still_contradicted():
    env, batch, record = fixture([finding(["r1:a"])])
    observed = replace(
        record,
        clean_after=1,
        original_root_coverage_passed=False,
        slots=(replace(record.slots[0], disposition="confirmed"),),
    )
    result = audit_round(env, batch, observed)
    assert result.consistency == "inconsistent"
    assert "new clean credit unsupported by recorded evidence" in result.issues
    assert result.indeterminate_indices == (0,)


def test_malformed_root_fields_are_reported_not_raised():
    env, batch, record = fixture([])
    broken = replace(env, original_root_fields=b"{not-json")
    result = audit_round(
        broken,
        batch,
        replace(record, root_fields_sha256=sha(broken.original_root_fields)),
    )
    assert "root coverage input is not valid JSON" in result.issues
    assert result.consistency == "inconsistent"

    non_bytes = replace(env, original_root_fields=None)
    result = audit_round(non_bytes, batch, record)
    assert "root coverage input differs from original fields" in result.issues
    assert "root coverage input is not valid JSON" in result.issues
    assert result.consistency == "inconsistent"


def test_missing_envelope_with_recorded_slots_is_reported():
    _, _, record = fixture([finding(["r1:a"])])
    result = audit_round(None, None, replace(record, incomplete=True))
    assert "recorded slots without decoded envelope" in result.issues
    assert result.consistency == "inconsistent"
