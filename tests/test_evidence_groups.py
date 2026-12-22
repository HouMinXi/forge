"""Synthetic dependency closure: no retrieval or live model requests."""

import pytest

from code_forge.evidence_groups import GroupIndex


def test_overlap_pruning_order_invariant_and_unrelated_preserved():
    groups = [("g1", ["A", "B"]), ("g2", ["B", "C"]), ("g3", ["D", "E"])]
    a = GroupIndex(groups).close(["A"])
    b = GroupIndex(reversed(groups)).close(["A"])
    assert a == b
    assert a.members == frozenset("ABC")
    assert a.group_keys == {"g1", "g2"}


def test_excluded_group_seeds_all_members_even_when_not_visible():
    groups = GroupIndex([("g1", ["A", "B"]), ("g2", ["B", "C"])])
    assert groups.close([], excluded_groups=["g1"]).members == frozenset("ABC")


def test_required_context_transitively_complete():
    index = GroupIndex([("g1", ["A", "B"]), ("g2", ["B", "C"]), ("g3", ["D", "E"])])
    assert index.close(["A"]).members == index.close(["B"]).members == frozenset("ABC")
    assert index.close(["ordinary"]).members == {"ordinary"}
    assert index.close(["A", "D"]).members == frozenset("ABCDE")


def test_chain_cycle_linear_incidence_visits():
    n = 1000
    groups = [(str(i), [i, (i + 1) % n]) for i in range(n)]
    result = GroupIndex(groups).close([0, 0, n // 2])
    assert result.members == frozenset(range(n))
    assert len(result.group_keys) == n
    assert result.incidences_visited == n * 4


def test_large_shared_group_and_duplicate_input():
    groups = [(str(i), ["shared", i]) for i in range(200)]
    result = GroupIndex(groups).close(["shared", "shared"])
    assert len(result.members) == 201
    assert result.incidences_visited == 800


@pytest.mark.parametrize("groups", [[("g", [])], [("g", ["A"]), ("g", ["B"])], [("", ["A"])]])
def test_reject_bad_groups(groups):
    with pytest.raises(ValueError):
        GroupIndex(groups)
