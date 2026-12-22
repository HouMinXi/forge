"""Generic fixed-cohort accounting, synthetic units only."""

from dataclasses import replace

import pytest

from code_forge.evidence_cohort import RecordedOutcome, summarize


GOOD = RecordedOutcome("a", "complete", "yes", "accepted", "accepted", 12, True)
UNKNOWN = RecordedOutcome("b", "incomplete", "yes", "not_reviewed", "unknown", None, False)


def test_unknown_and_missing_remain_in_denominator():
    summary = summarize(("a", "b", "c"), (GOOD, UNKNOWN))
    assert summary.total == 3
    assert summary.complete == 1
    assert summary.located == 2
    assert summary.reviewed == summary.review_accepted == 1
    assert summary.outcome_accepted == 1
    assert summary.outcome_unknown == 2
    assert summary.missing == 1
    assert summary.observed_tokens == 12
    assert summary.unknown_usage_units == 2


def test_conditioning_cannot_increase_overall_count():
    rejected = RecordedOutcome("b", "complete", "yes", "rejected", "rejected", 4, True)
    complete = summarize(("a", "b"), (GOOD, rejected))
    incomplete = summarize(("a", "b"), (GOOD, UNKNOWN))
    assert complete.total == incomplete.total == 2
    assert complete.outcome_accepted == incomplete.outcome_accepted == 1
    assert complete.reviewed == 2 and incomplete.reviewed == 1


@pytest.mark.parametrize(
    "units,records",
    [
        (("a", "a"), (GOOD,)),
        (("a",), (GOOD, GOOD)),
        (("a",), (GOOD, UNKNOWN)),
        ((), ()),
    ],
)
def test_duplicate_unexpected_or_empty_cohort(units, records):
    with pytest.raises(ValueError):
        summarize(units, records)


@pytest.mark.parametrize(
    "changes",
    [
        {"completion": "incomplete"},
        {"location": "unknown"},
        {"review": "not_reviewed"},
        {"observed_tokens": -1},
        {"observed_tokens": True},
    ],
)
def test_inconsistent_accepted_or_usage(changes):
    with pytest.raises(ValueError):
        replace(GOOD, **changes)


def test_zero_usage_separate_from_unknown():
    summary = summarize(("a", "b"), (replace(GOOD, observed_tokens=0), UNKNOWN))
    assert summary.observed_tokens == 0 and summary.unknown_usage_units == 1


def test_four_unit_control_and_reduced_review_subgroup():
    rejected = RecordedOutcome("b", "complete", "yes", "rejected", "rejected", 1, True)
    budget = replace(UNKNOWN, unit="c", completion="complete")
    absent = RecordedOutcome("d", "complete", "no", "not_reviewed", "rejected", 1, True)
    units = ("a", "b", "c", "d")
    baseline = summarize(units, (GOOD, rejected, budget, absent))
    comparison = summarize(units, (GOOD, UNKNOWN, budget, absent))
    assert (baseline.located, baseline.total) == (3, 4)
    assert (baseline.review_accepted, baseline.reviewed) == (1, 2)
    assert (comparison.review_accepted, comparison.reviewed) == (1, 1)
    assert baseline.outcome_accepted == comparison.outcome_accepted == 1
    assert baseline.total == comparison.total == 4
    assert comparison.outcome_unknown == 2

    missing = RecordedOutcome("e", "incomplete", "unknown", "unknown", "unknown", None, False)
    expanded = summarize((*units, "e"), (GOOD, rejected, budget, absent, missing))
    assert expanded.total == 5 and expanded.outcome_unknown == 2


def test_partial_observed_usage_is_not_complete():
    partial = replace(UNKNOWN, observed_tokens=7)
    result = summarize(("a", "b"), (GOOD, partial))
    assert result.observed_tokens == 19
    assert result.unknown_usage_units == 1
    with pytest.raises(ValueError, match="complete usage"):
        replace(UNKNOWN, usage_complete=True)
