# SPDX-License-Identifier: Apache-2.0
"""Fixed-cohort accounting for independently classified offline records.

This neither selects cases nor classifies their contents. Missing and
indeterminate outcomes remain visible, never silently dropped.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class RecordedOutcome:
    unit: str
    completion: Literal["complete", "incomplete", "unknown"]
    location: Literal["yes", "no", "unknown"]
    review: Literal["accepted", "rejected", "not_reviewed", "unknown"]
    outcome: Literal["accepted", "rejected", "unknown"]
    observed_tokens: int | None
    usage_complete: bool

    def __post_init__(self) -> None:
        if not self.unit:
            raise ValueError("empty unit")
        if (
            self.completion not in ("complete", "incomplete", "unknown")
            or self.location not in ("yes", "no", "unknown")
            or self.review not in ("accepted", "rejected", "not_reviewed", "unknown")
            or self.outcome not in ("accepted", "rejected", "unknown")
        ):
            raise ValueError("unknown classification")
        if self.outcome == "accepted" and (
            self.completion != "complete" or self.location != "yes" or self.review != "accepted"
        ):
            raise ValueError("accepted outcome lacks completed stage records")
        if self.observed_tokens is not None and (
            type(self.observed_tokens) is not int or self.observed_tokens < 0
        ):
            raise ValueError("invalid observed usage")
        if type(self.usage_complete) is not bool or (
            self.usage_complete and self.observed_tokens is None
        ):
            raise ValueError("complete usage requires an observed amount")


@dataclass(frozen=True, slots=True)
class CohortSummary:
    total: int
    missing: int
    complete: int
    located: int
    location_unknown: int
    reviewed: int
    review_accepted: int
    outcome_accepted: int
    outcome_unknown: int
    observed_tokens: int
    unknown_usage_units: int


def summarize(frozen_units: tuple[str, ...], records: tuple[RecordedOutcome, ...]) -> CohortSummary:
    """Use exactly the supplied immutable unit list as overall denominator."""
    units = set(frozen_units)
    if not units or "" in units or len(units) != len(frozen_units):
        raise ValueError("cohort must be nonempty and unique")
    by_unit = {record.unit: record for record in records}
    if len(by_unit) != len(records) or not set(by_unit) <= units:
        raise ValueError("duplicate or unexpected unit")
    missing = len(units) - len(records)
    return CohortSummary(
        total=len(units),
        missing=missing,
        complete=sum(record.completion == "complete" for record in records),
        located=sum(record.location == "yes" for record in records),
        location_unknown=missing + sum(record.location == "unknown" for record in records),
        reviewed=sum(record.review in ("accepted", "rejected") for record in records),
        review_accepted=sum(record.review == "accepted" for record in records),
        outcome_accepted=sum(record.outcome == "accepted" for record in records),
        outcome_unknown=missing + sum(record.outcome == "unknown" for record in records),
        observed_tokens=sum(
            record.observed_tokens for record in records if record.observed_tokens is not None
        ),
        unknown_usage_units=missing + sum(not record.usage_complete for record in records),
    )
