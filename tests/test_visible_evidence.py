"""Capture-shape validation, with synthetic evidence only."""

import hashlib
import json
from dataclasses import replace

import pytest

from code_forge.frozen_source import FrozenText, SourceSpan
from code_forge.visible_evidence import RegisteredEvidence, VisibilityError, verify_body


def registration():
    raw = b'  "tab"\t\r\nlast {"ref":"wrong"}'
    span = SourceSpan("fixture", "tree", "blob", "example.txt", 1, 2, hashlib.sha256(raw).hexdigest())
    return RegisteredEvidence("r1:a", FrozenText(span, raw, 0, len(raw)), 0, 1, "user")


def body_with(entry, *, mutate=None):
    value = entry.expected_block()
    if mutate:
        mutate(value)
    return json.dumps(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": json.dumps(entry.expected_block())},
                        {"type": "text", "text": json.dumps(value)},
                    ],
                }
            ]
        }
    ).encode()


def check(body, entry):
    return verify_body(body, "r1", (entry,), body_limit=8192)


def test_decode_not_raw_substring():
    entry = registration()
    body = body_with(entry)
    assert entry.source.raw not in body
    manifest = check(body, entry)
    assert manifest.body_digest == hashlib.sha256(body).hexdigest()
    assert manifest.entries[0].span == entry.source.span
    assert len(manifest.entries) == 1  # coincidental duplicate at other position does not register


def test_duplicate_text_elsewhere_is_not_visibility():
    entry = registration()
    body = json.loads(body_with(entry))
    body["messages"][0]["content"].pop()
    with pytest.raises(VisibilityError, match="absent"):
        check(json.dumps(body).encode(), entry)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda block: block.update(ref="r1:b"),
        lambda block: block.update(source_text="other"),
        lambda block: block["span"].update(start_line=True),
    ],
)
def test_mutated_block_rejected(mutate):
    entry = registration()
    with pytest.raises(VisibilityError, match="differs"):
        check(body_with(entry, mutate=mutate), entry)


def test_duplicate_key_rejected():
    entry = registration()
    root = json.loads(body_with(entry))
    root["messages"][0]["content"][1]["text"] = (
        json.dumps(entry.expected_block())[:-1] + ',"ref":"r1:a"}'
    )
    with pytest.raises(VisibilityError, match="strict JSON"):
        check(json.dumps(root).encode(), entry)


def test_flattened_messages_do_not_qualify():
    entry = registration()
    body = json.loads(body_with(entry))
    body["messages"][0]["content"] = json.dumps(entry.expected_block())
    with pytest.raises(VisibilityError, match="unsupported"):
        check(json.dumps(body).encode(), entry)


def test_duplicates_and_stale_ref_rejected():
    entry = registration()
    body = body_with(entry)
    with pytest.raises(VisibilityError, match="duplicate"):
        verify_body(body, "r1", (entry, entry), body_limit=8192)
    with pytest.raises(VisibilityError, match="namespace"):
        check(body, replace(entry, ref="old:a"))
