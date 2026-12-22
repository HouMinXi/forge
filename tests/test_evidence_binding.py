"""Binding of synthetic, preselected spans only."""

import hashlib
import json
from dataclasses import replace

from code_forge.evidence_binding import bind
from code_forge.frozen_source import SourceSpan
from code_forge.numbered_response import CompletionReceipt, ResponseLimits, parse_numbered_response
from code_forge.visible_evidence import VisibleEvidence, VisibleManifest


def span(path):
    return SourceSpan("fixture", "tree", "blob", path, 1, 1, "digest")


def envelope(body_digest, findings):
    body = json.dumps({"findings": findings, "code_excerpts": []}).encode()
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


def test_canonical_aliases_and_complete_dependency():
    a, b, c = map(span, ("a", "b", "c"))
    manifest = VisibleManifest(
        "r1",
        "a" * 64,
        tuple(
            VisibleEvidence(ref, value, 0, i)
            for i, (ref, value) in enumerate([("r1:a", a), ("r1:alias", a), ("r1:b", b), ("r1:c", c)])
        ),
    )
    response = envelope(manifest.body_digest, [finding(["r1:a", "r1:alias", "r1:a"])])
    manifest = replace(manifest, required_groups=(("g1", frozenset({a, b})), ("g2", frozenset({b, c}))))
    binding = bind(response, manifest).bindings[0]
    assert binding.bound
    assert binding.primary == a
    assert binding.selected == {a}
    assert binding.required_context == {b, c}
    assert binding.slot.refs == ("r1:a", "r1:alias", "r1:a")


def test_wrong_ref_preserves_original_sibling_and_request_digest():
    a = span("a")
    manifest = VisibleManifest("r1", "a" * 64, (VisibleEvidence("r1:a", a, 0, 0),))
    response = envelope(
        manifest.body_digest,
        [finding(["r1:a", "old:extra"]), finding(["r1:a"]), finding(["missing"], "missing")],
    )
    batch = bind(response, manifest)
    assert batch.unresolved
    results = batch.bindings
    assert [item.bound for item in results] == [False, True, False]
    assert [item.slot.index for item in results] == [0, 1, 2]
    changed = replace(manifest, body_digest="b" * 64)
    assert all(not item.bound for item in bind(response, changed).bindings)


def test_incomplete_group_cannot_bind():
    a, b = span("a"), span("b")
    manifest = VisibleManifest("r1", "a" * 64, (VisibleEvidence("r1:a", a, 0, 0),))
    response = envelope(manifest.body_digest, [finding(["r1:a"])])
    manifest = replace(manifest, required_groups=(("g1", frozenset({a, b})),))
    result = bind(response, manifest)
    assert result.unresolved and len(result.bindings) == 1 and not result.bindings[0].bound


def test_empty_response_still_carries_envelope_level_mismatch():
    response = envelope("a" * 64, [])
    manifest = VisibleManifest("r1", "b" * 64, ())
    result = bind(response, manifest)
    assert result.bindings == () and result.unresolved
    assert result.error == "request body digest mismatch"
