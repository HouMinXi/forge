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
