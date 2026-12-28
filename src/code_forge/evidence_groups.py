# SPDX-License-Identifier: Apache-2.0
"""Closure over explicitly preselected evidence groups, without graph retrieval."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from types import MappingProxyType
from typing import Generic, Hashable, Iterable, TypeVar

T = TypeVar("T", bound=Hashable)


@dataclass(frozen=True, slots=True)
class Closure(Generic[T]):
    members: frozenset[T]
    group_keys: frozenset[str]
    incidences_visited: int


class GroupIndex(Generic[T]):
    """One frozen menu's declared dependency groups.

    The same closure primitive serves deletion and required-context expansion.
    Callers supply canonical identities (not presentation IDs). A new menu
    requires a new index; nothing is cached across menus.
    """

    def __init__(self, groups: Iterable[tuple[str, Iterable[T]]]) -> None:
        by_key: dict[str, frozenset[T]] = {}
        by_member: dict[T, set[str]] = defaultdict(set)
        for key, identities in groups:
            members = frozenset(identities)
            if not key or key in by_key or not members:
                raise ValueError("group keys must be nonempty and unique; groups nonempty")
            by_key[key] = members
            for identity in members:
                by_member[identity].add(key)
        self.groups = MappingProxyType(by_key)
        self.memberships = MappingProxyType(
            {identity: frozenset(keys) for identity, keys in by_member.items()}
        )

    def close(self, seeds: Iterable[T], *, excluded_groups: Iterable[str] = ()) -> Closure[T]:
        """Expand seeds through declared groups.

        ``excluded_groups`` explicitly seeds every member of each named group
        before closure. It is a public library API for callers that must
        include an excluded group's full membership; no production caller
        passes it today, and tests exercise the contract directly.
        """
        members = set(seeds)
        for key in excluded_groups:
            if key not in self.groups:
                raise ValueError("excluded group not in frozen menu")
            members.update(self.groups[key])
        pending = deque(members)
        expanded: set[str] = set()
        visits = 0
        while pending:
            identity = pending.popleft()
            for key in self.memberships.get(identity, ()):
                visits += 1
                if key in expanded:
                    continue
                expanded.add(key)
                for member in self.groups[key]:
                    visits += 1
                    if member not in members:
                        members.add(member)
                        pending.append(member)
        return Closure(frozenset(members), frozenset(expanded), visits)
