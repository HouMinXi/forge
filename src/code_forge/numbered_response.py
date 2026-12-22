# SPDX-License-Identifier: Apache-2.0
"""Offline shape validation for a numbered review response.

This module does not send requests, determine source visibility, or award review
credit. Its transport receipt must come from an independently verified sender.
The caller must retain unresolved slots in native settlement.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any


_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class ResponseContractError(ValueError):
    """The response cannot be admitted as a complete numbered envelope."""


@dataclass(frozen=True, slots=True)
class ResponseLimits:
    body_bytes: int
    json_depth: int
    candidate_count: int
    refs_per_candidate: int
    ref_bytes: int

    def __post_init__(self) -> None:
        for value in (
            self.body_bytes,
            self.json_depth,
            self.candidate_count,
            self.refs_per_candidate,
            self.ref_bytes,
        ):
            if type(value) is not int or value <= 0:
                raise ResponseContractError("limits must be positive integers")


@dataclass(frozen=True, slots=True)
class CompletionReceipt:
    """Facts established by the host, not fields nominated by the model."""

    physical_send_id: str
    response_send_id: str
    response_sha256: str
    request_body_digest: str
    http_complete: bool
    choice_index: int
    expected_choice_index: int
    finish_reason: str
    refused_or_filtered: bool
    tool_call: bool
    streaming: bool
    done_frame: bool
    stop_sequence_configured: bool
    verified_transport: bool

    def check(self, body_digest: str) -> None:
        # A recorded host fact must retain its declared type. A truthy
        # string or integer cannot establish transport completion.
        flags = (
            self.http_complete,
            self.refused_or_filtered,
            self.tool_call,
            self.streaming,
            self.done_frame,
            self.stop_sequence_configured,
            self.verified_transport,
        )
        if any(type(flag) is not bool for flag in flags):
            raise ResponseContractError("invalid host completion flag")
        if any(
            type(value) is not str
            for value in (
                self.physical_send_id,
                self.response_send_id,
                self.response_sha256,
                self.request_body_digest,
                self.finish_reason,
            )
        ):
            raise ResponseContractError("invalid host completion identity")
        if (
            not self.physical_send_id
            or self.physical_send_id != self.response_send_id
            or self.response_sha256 != body_digest
            or not _SHA256.fullmatch(self.request_body_digest)
        ):
            raise ResponseContractError("response origin not established")
        if not self.verified_transport or not self.http_complete:
            raise ResponseContractError("incomplete or unverified transport")
        if (
            type(self.choice_index) is not int
            or type(self.expected_choice_index) is not int
            or self.choice_index < 0
            or self.choice_index != self.expected_choice_index
        ):
            raise ResponseContractError("unexpected choice")
        if (
            self.finish_reason != "stop"
            or self.refused_or_filtered
            or self.tool_call
            or self.stop_sequence_configured
            or (self.streaming and not self.done_frame)
        ):
            raise ResponseContractError("response did not complete normally")


@dataclass(frozen=True, slots=True)
class CandidateSlot:
    index: int
    response_sha256: str
    original_json: bytes
    refs: tuple[str, ...] = ()
    primary_ref: str | None = None
    error: str | None = None

    @property
    def shape_valid(self) -> bool:
        return self.error is None


@dataclass(frozen=True, slots=True)
class NumberedEnvelope:
    body: bytes
    response_sha256: str
    slots: tuple[CandidateSlot, ...]
    original_root_fields: bytes
    physical_send_id: str
    request_body_digest: str

    @property
    def explicit_zero_candidates(self) -> bool:
        """Shape only, not root-level coverage or clean-round credit."""
        return not self.slots

    @property
    def invalid_slots(self) -> tuple[int, ...]:
        return tuple(slot.index for slot in self.slots if not slot.shape_valid)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ResponseContractError("duplicate object key")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise ResponseContractError(f"nonstandard JSON constant: {value}")


def _check_depth(text: str, maximum: int) -> None:
    """Bound nesting before invoking the standard JSON parser.

    Syntax itself is checked by the parser. Brackets in strings do not count.
    """
    depth = 0
    in_string = escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
            if depth > maximum:
                raise ResponseContractError("JSON nesting limit exceeded")
        elif char in "}]":
            depth -= 1


def _encode_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()


def _reference_string(value: Any, limit: int) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        return len(value.encode("utf-8")) <= limit
    except UnicodeEncodeError:
        return False


def _parse_slot(item: Any, index: int, digest: str, limits: ResponseLimits) -> CandidateSlot:
    original = _encode_json(item)
    if not isinstance(item, dict):
        return CandidateSlot(index, digest, original, error="candidate must be an object")
    refs = item.get("evidence_refs")
    primary = item.get("primary_ref")
    if not isinstance(refs, list) or not refs:
        return CandidateSlot(index, digest, original, error="evidence_refs must be a nonempty array")
    if len(refs) > limits.refs_per_candidate:
        return CandidateSlot(index, digest, original, error="raw reference count exceeded")
    if not all(_reference_string(ref, limits.ref_bytes) for ref in refs):
        return CandidateSlot(index, digest, original, error="invalid evidence reference")
    if not _reference_string(primary, limits.ref_bytes) or primary not in refs:
        return CandidateSlot(index, digest, original, error="invalid primary reference")
    if not isinstance(item.get("description"), str) or not item["description"].strip():
        return CandidateSlot(index, digest, original, error="invalid description")
    if item.get("severity") not in ("P0", "P1", "P2", "P3"):
        return CandidateSlot(index, digest, original, error="invalid severity")
    return CandidateSlot(index, digest, original, tuple(refs), primary)


def parse_numbered_response(
    body: bytes, receipt: CompletionReceipt, limits: ResponseLimits
) -> NumberedEnvelope:
    """Validate one already-collected response, retaining every original slot.

    The transport collector enforces the same byte limit during receipt. A
    runtime supervisor still has to enforce the entire processing deadline;
    this synchronous primitive alone is not that supervisor.
    """
    if len(body) > limits.body_bytes:
        raise ResponseContractError("model body limit exceeded")
    digest = hashlib.sha256(body).hexdigest()
    receipt.check(digest)
    try:
        text = body.decode("utf-8", errors="strict")
        _check_depth(text, limits.json_depth)
        data = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except ResponseContractError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ResponseContractError("invalid numbered JSON") from exc
    if not isinstance(data, dict) or "findings" not in data or not isinstance(data["findings"], list):
        raise ResponseContractError("explicit findings array required")
    findings = data["findings"]
    if len(findings) > limits.candidate_count:
        raise ResponseContractError("raw candidate count exceeded")
    try:
        slots = tuple(_parse_slot(item, index, digest, limits) for index, item in enumerate(findings))
        root = _encode_json({key: value for key, value in data.items() if key != "findings"})
    except ValueError as exc:
        raise ResponseContractError("invalid JSON value") from exc
    return NumberedEnvelope(
        body, digest, slots, root, receipt.physical_send_id, receipt.request_body_digest
    )
