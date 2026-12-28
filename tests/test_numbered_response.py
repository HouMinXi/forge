"""Offline synthetic tests: no repository review or external model requests."""

import hashlib
import json
from dataclasses import replace

import pytest

from code_forge.numbered_response import (
    CompletionReceipt,
    ResponseContractError,
    ResponseLimits,
    parse_numbered_response,
)

LIMITS = ResponseLimits(4096, 8, 4, 3, 32)


def receipt(body: bytes) -> CompletionReceipt:
    return CompletionReceipt(
        physical_send_id="send-1",
        response_send_id="send-1",
        response_sha256=hashlib.sha256(body).hexdigest(),
        request_body_digest="0" * 64,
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


def parse(body: bytes):
    return parse_numbered_response(body, receipt(body), LIMITS)


def finding(**changes):
    return {
        "evidence_refs": ["e1"],
        "primary_ref": "e1",
        "description": "example claim",
        "severity": "P2",
        **changes,
    }


@pytest.mark.parametrize(
    "body", [b"{}", b'{"findings":null}', b'{"findings":{}}', b'{"findings":0}', b"[]"]
)
def test_missing_or_nonarray_never_zero(body):
    with pytest.raises(ResponseContractError, match="explicit findings"):
        parse(body)


def test_explicit_zero_is_shape_only_and_root_preserved():
    body = b'{"findings":[],"code_excerpts":[]}'
    output = parse(body)
    assert output.body == body
    assert output.explicit_zero_candidates
    assert json.loads(output.original_root_fields) == {"code_excerpts": []}


@pytest.mark.parametrize(
    "change",
    [
        {"finish_reason": "length"},
        {"finish_reason": "content_filter"},
        {"finish_reason": ""},
        {"finish_reason": "tool_calls"},
        {"refused_or_filtered": True},
        {"tool_call": True},
        {"done_frame": False},
        {"http_complete": False},
        {"verified_transport": False},
        {"stop_sequence_configured": True},
        {"response_send_id": "other"},
        {"response_sha256": "wrong"},
        {"choice_index": 1},
    ],
)
def test_closed_json_does_not_override_transport(change):
    body = b'{"findings":[]}'
    with pytest.raises(ResponseContractError):
        parse_numbered_response(body, replace(receipt(body), **change), LIMITS)


@pytest.mark.parametrize(
    "body",
    [
        b'{"findings":[],"findings":[]}',
        b'{"findings":[],"code_excerpts":[],"code_excerpts":[]}',
        b'{"findings":[{"primary_ref":"a","primary_ref":"b"}]}',
        b'{"findings":[]} tail',
        b'{"findings":[],"other":NaN}',
        b'{"findings":[],"other":"\xff"}',
        b'```json\n{"findings":[]}\n```',
    ],
)
def test_strict_envelope(body):
    with pytest.raises(ResponseContractError):
        parse(body)


@pytest.mark.parametrize(
    "updates",
    [
        {"evidence_refs": None},
        {"evidence_refs": ["e1", False]},
        {"evidence_refs": ["e1"] * 4},
        {"evidence_refs": ["a" * 33]},
        {"primary_ref": 1},
        {"primary_ref": "other"},
        {"description": ""},
        {"severity": []},
    ],
)
def test_invalid_slot_does_not_swallow_sibling(updates):
    body = json.dumps({"findings": [finding(**updates), finding()], "code_excerpts": []}).encode()
    output = parse(body)
    assert not output.explicit_zero_candidates
    assert output.invalid_slots == (0,)
    assert output.slots[1].shape_valid
    assert output.slots[1].refs == ("e1",)
    assert json.loads(output.slots[0].original_json) == finding(**updates)
    assert json.loads(output.original_root_fields) == {"code_excerpts": []}


def test_raw_ref_count_counts_duplicates_before_dedup():
    body = json.dumps({"findings": [finding(evidence_refs=["e1"] * 3)]}).encode()
    assert parse(body).slots[0].refs == ("e1",) * 3


def test_slot_does_not_duplicate_envelope_response_digest():
    body = json.dumps({"findings": [finding()]}).encode()
    output = parse(body)
    assert output.response_sha256 == hashlib.sha256(body).hexdigest()
    assert not hasattr(output.slots[0], "response_sha256")


def test_bounded_shape():
    with pytest.raises(ResponseContractError, match="raw candidate count"):
        parse(json.dumps({"findings": [finding()] * 5}).encode())
    with pytest.raises(ResponseContractError, match="nesting"):
        parse(b'{"findings":[],"other":' + b"[" * 8 + b"0" + b"]" * 8 + b"}")
    body = b'{"findings":[]}'
    with pytest.raises(ResponseContractError, match="body limit"):
        parse_numbered_response(body, receipt(body), replace(LIMITS, body_bytes=len(body) - 1))
    assert parse_numbered_response(
        body, receipt(body), replace(LIMITS, body_bytes=len(body))
    ).explicit_zero_candidates


def test_brackets_in_string_do_not_count_nesting():
    body = json.dumps({"findings": [finding(description='[{ " ]} \\ "')]}).encode()
    assert parse(body).slots[0].shape_valid


@pytest.mark.parametrize(
    "change",
    [
        {"http_complete": 1},
        {"refused_or_filtered": 0},
        {"tool_call": 0},
        {"streaming": "false"},
        {"done_frame": "false"},
        {"stop_sequence_configured": 0},
        {"verified_transport": "false"},
        {"physical_send_id": 1, "response_send_id": 1},
        {"request_body_digest": None},
        {"expected_choice_index": False},
        {"choice_index": -1, "expected_choice_index": -1},
    ],
)
def test_malformed_host_completion_facts_are_refused(change):
    body = b'{"findings":[]}'
    with pytest.raises(ResponseContractError):
        parse_numbered_response(body, replace(receipt(body), **change), LIMITS)
