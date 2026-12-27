# SPDX-License-Identifier: Apache-2.0
"""Validate host-registered evidence blocks in a supplied serialized JSON body.

No transport, rendering, graph selection or repository search happens here.
The caller must use these exact verified bytes if a supported transport is used.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any

from .evidence_groups import GroupIndex
from .frozen_source import FrozenText, SourceSpan
from .numbered_response import _reject_constant, _unique_object


class VisibilityError(ValueError):
    """The supplied body does not prove the registered evidence is visible."""


@dataclass(frozen=True, slots=True)
class RegisteredEvidence:
    ref: str
    source: FrozenText
    message_index: int
    content_index: int
    role: str

    def expected_block(self) -> dict[str, Any]:
        return {
            "kind": "forge.evidence.v1",
            "ref": self.ref,
            "span": asdict(self.source.span),
            "source_text": self.source.text,
        }


@dataclass(frozen=True, slots=True)
class VisibleEvidence:
    ref: str
    span: SourceSpan
    message_index: int
    content_index: int


@dataclass(frozen=True, slots=True)
class VisibleManifest:
    namespace: str
    body_digest: str
    entries: tuple[VisibleEvidence, ...]
    required_groups: tuple[tuple[str, frozenset[SourceSpan]], ...] = ()


@dataclass(frozen=True, slots=True)
class LocalEvidenceInput:
    """Explicit pre-rendered blocks for a controlled local transport check.

    This is not a graph selector or review provider. It carries only caller-
    supplied frozen registrations; ordinary review prompts do not use it.
    """

    namespace: str
    texts: tuple[str, ...]
    registrations: tuple[RegisteredEvidence, ...]
    body_limit: int
    required_groups: tuple[tuple[str, frozenset[SourceSpan]], ...] = ()
    expected_body_digest: str | None = None

    def content(self) -> list[dict[str, str]]:
        if (
            type(self.texts) is not tuple
            or not self.texts
            or any(type(text) is not str for text in self.texts)
        ):
            raise VisibilityError("invalid explicit evidence content")
        return [{"type": "text", "text": text} for text in self.texts]

    def verify(self, payload: bytes) -> VisibleManifest:
        # A local explicit caller knows the complete text sequence, including
        # labels and non-evidence instructions. Keep it intact at the boundary.
        manifest, decoded = _verify_body_root(
            payload,
            self.namespace,
            self.registrations,
            body_limit=self.body_limit,
            required_groups=self.required_groups,
        )
        if self.expected_body_digest is not None and manifest.body_digest != self.expected_body_digest:
            raise VisibilityError("final local body differs from prepared body")
        if decoded.get("messages") != [{"role": "user", "content": self.content()}]:
            raise VisibilityError("explicit local content differs")
        return manifest


# ---------------------------------------------------------------------------
# Local fixture construction layer.
#
# LocalEvidenceInput and LocalReviewContext are explicit test-fixture helpers,
# not part of ordinary review prompt rendering. They stay in this module
# because llm_invoke and r7_local_menu import LocalEvidenceInput from here;
# moving them to a separate module requires updating those imports together.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LocalReviewContext:
    """Manually named evidence for one controlled, local review fixture.

    Source ranges and groups are supplied by the fixture, never discovered.
    The caller must explicitly supply the entire declared dependency closure.
    """

    finding_id: str
    namespace: str
    primary_ref: str
    active: tuple[tuple[str, FrozenText], ...]
    required_context: tuple[tuple[str, FrozenText], ...]
    groups: tuple[tuple[str, frozenset[SourceSpan]], ...]
    body_limit: int

    def prepare(
        self, prompt: str, *, finding_id: str, file: str, line_range: list[int], excerpt: str | None
    ) -> LocalEvidenceInput:
        if self.finding_id != finding_id or not self.active:
            raise VisibilityError("explicit local context belongs to another finding")
        sources = self.active + self.required_context
        by_ref = dict(sources)
        if len(by_ref) != len(sources) or self.primary_ref not in dict(self.active):
            raise VisibilityError("invalid explicit local context references")
        primary = by_ref[self.primary_ref]
        source_identity = (primary.span.repo_scope, primary.span.tree_oid, "postimage")
        if any(
            (source.span.repo_scope, source.span.tree_oid, source.span.side) != source_identity
            for _, source in sources
        ):
            raise VisibilityError("mixed explicit local source identities")
        if (
            primary.span.path != file
            or line_range != [primary.span.start_line, primary.span.end_line]
            or excerpt != primary.text
        ):
            raise VisibilityError("explicit local primary evidence differs")
        active = frozenset(source.span for _, source in self.active)
        context = frozenset(source.span for _, source in self.required_context)
        if active & context:
            raise VisibilityError("explicit local context overlaps active evidence")
        try:
            index = GroupIndex(self.groups)
            closure = index.close(active)
        except ValueError as exc:
            raise VisibilityError("invalid explicit local context groups") from exc
        if context != closure.members - active:
            raise VisibilityError("explicit local required context incomplete or unexpected")
        texts = [prompt, "Active evidence (explicit local fixture)"]
        registrations = []
        for collection, label in (
            (self.active, None),
            (self.required_context, "Host required context (not active references)"),
        ):
            if label is not None:
                texts.append(label)
            for ref, source in collection:
                registration = RegisteredEvidence(ref, source, 0, len(texts), "user")
                registrations.append(registration)
                texts.append(_canonical(registration.expected_block()))
        return LocalEvidenceInput(
            self.namespace,
            tuple(texts),
            tuple(registrations),
            self.body_limit,
            tuple((key, index.groups[key]) for key in sorted(closure.group_keys)),
        )


def _decode(value: bytes | str) -> Any:
    try:
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="strict")
        return json.loads(value, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise VisibilityError("invalid strict JSON") from exc


def _canonical(value: Any) -> str:
    try:
        return json.dumps(
            value, ensure_ascii=True, sort_keys=True, allow_nan=False, separators=(",", ":")
        )
    except (ValueError, TypeError, RecursionError) as exc:
        raise VisibilityError("invalid evidence object") from exc


def _verify_body_root(
    body: bytes,
    namespace: str,
    registrations: tuple[RegisteredEvidence, ...],
    *,
    body_limit: int,
    required_groups: tuple[tuple[str, frozenset[SourceSpan]], ...] = (),
) -> tuple[VisibleManifest, Any]:
    """Validate registered positions and return the manifest plus decoded root."""
    if not namespace or type(body_limit) is not int or body_limit <= 0 or len(body) > body_limit:
        raise VisibilityError("invalid namespace or body limit")
    root = _decode(body)
    if not isinstance(root, dict) or not isinstance(root.get("messages"), list):
        raise VisibilityError("unsupported request structure")
    messages = root["messages"]
    seen_positions: set[tuple[int, int]] = set()
    seen_refs: set[str] = set()
    result: list[VisibleEvidence] = []
    for entry in registrations:
        i, j = entry.message_index, entry.content_index
        if type(i) is not int or type(j) is not int or i < 0 or j < 0:
            raise VisibilityError("invalid registered index")
        if (i, j) in seen_positions or entry.ref in seen_refs:
            raise VisibilityError("duplicate registration")
        if not entry.ref.startswith(namespace + ":") or entry.ref == namespace + ":":
            raise VisibilityError("wrong reference namespace")
        seen_positions.add((i, j))
        seen_refs.add(entry.ref)
        try:
            message = messages[i]
            if not isinstance(message, dict) or message.get("role") != entry.role:
                raise VisibilityError("registered role mismatch")
            content = message.get("content")
            if not isinstance(content, list):
                raise VisibilityError("unsupported content structure")
            block = content[j]
            if not isinstance(block, dict) or block.get("type") != "text":
                raise VisibilityError("registered block type mismatch")
            wire_text = block.get("text")
            if not isinstance(wire_text, str):
                raise VisibilityError("registered block text missing")
        except IndexError as exc:
            raise VisibilityError("registered block absent") from exc
        decoded = _decode(wire_text)
        if _canonical(decoded) != _canonical(entry.expected_block()):
            raise VisibilityError("registered evidence differs")
        if hashlib.sha256(entry.source.raw).hexdigest() != entry.source.span.source_digest:
            raise VisibilityError("source digest mismatch")
        result.append(VisibleEvidence(entry.ref, entry.source.span, i, j))
    try:
        index = GroupIndex(required_groups)
    except ValueError as exc:
        raise VisibilityError("invalid required groups") from exc
    visible = frozenset(entry.span for entry in result)
    if any(not members <= visible for members in index.groups.values()):
        raise VisibilityError("incomplete group manifest")
    manifest = VisibleManifest(
        namespace,
        hashlib.sha256(body).hexdigest(),
        tuple(result),
        tuple(sorted(index.groups.items())),
    )
    return manifest, root


def verify_body(
    body: bytes,
    namespace: str,
    registrations: tuple[RegisteredEvidence, ...],
    *,
    body_limit: int,
    required_groups: tuple[tuple[str, frozenset[SourceSpan]], ...] = (),
) -> VisibleManifest:
    """Only validate positions registered by the host, never search body text."""
    return _verify_body_root(
        body,
        namespace,
        registrations,
        body_limit=body_limit,
        required_groups=required_groups,
    )[0]
