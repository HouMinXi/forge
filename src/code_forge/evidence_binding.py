# SPDX-License-Identifier: Apache-2.0
"""Passive resolution of a received candidate against one verified menu.

This step never confirms a claim, sends a review, or awards credit.
"""

from __future__ import annotations

from dataclasses import dataclass

from .evidence_groups import GroupIndex
from .frozen_source import SourceSpan
from .numbered_response import CandidateSlot, NumberedEnvelope
from .visible_evidence import VisibleManifest


@dataclass(frozen=True, slots=True)
class Binding:
    slot: CandidateSlot
    primary: SourceSpan | None = None
    selected: frozenset[SourceSpan] = frozenset()
    required_context: frozenset[SourceSpan] = frozenset()
    error: str | None = None

    @property
    def bound(self) -> bool:
        return self.error is None and self.primary is not None


@dataclass(frozen=True, slots=True)
class BindingBatch:
    bindings: tuple[Binding, ...]
    error: str | None = None

    @property
    def unresolved(self) -> bool:
        return self.error is not None or any(not item.bound for item in self.bindings)


def bind(
    envelope: NumberedEnvelope,
    manifest: VisibleManifest,
) -> BindingBatch:
    """Resolve references without guessing, preserving unsupported slots.

    The verified manifest carries the frozen required groups. Even an empty
    response retains an envelope-level mismatch rather than appearing clean.
    """

    def failed(reason: str) -> BindingBatch:
        return BindingBatch(tuple(Binding(slot, error=reason) for slot in envelope.slots), reason)

    if envelope.request_body_digest != manifest.body_digest:
        return failed("request body digest mismatch")
    by_ref = {entry.ref: entry.span for entry in manifest.entries}
    if len(by_ref) != len(manifest.entries):
        return failed("ambiguous manifest")
    try:
        groups = GroupIndex(manifest.required_groups)
    except ValueError:
        return failed("invalid required groups")
    visible = frozenset(by_ref.values())
    if any(not members <= visible for members in groups.groups.values()):
        return failed("incomplete group manifest")

    result: list[Binding] = []
    for slot in envelope.slots:
        if slot.error:
            result.append(Binding(slot, error=slot.error))
            continue
        if slot.primary_ref not in by_ref or any(ref not in by_ref for ref in slot.refs):
            result.append(Binding(slot, error="reference not visible in this body"))
            continue
        assert slot.primary_ref is not None
        selected = frozenset(by_ref[ref] for ref in slot.refs)
        closure = groups.close(selected).members
        result.append(Binding(slot, by_ref[slot.primary_ref], selected, closure - selected))
    return BindingBatch(tuple(result))
