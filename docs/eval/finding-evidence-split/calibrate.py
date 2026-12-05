"""Offline #574 calibration: keep verdict, example and scope independent."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

type Value = int | str


@dataclass(frozen=True)
class Example:
    input: Value
    expected: Value
    claimed: Value


@dataclass(frozen=True)
class Observation:
    input: Value
    expected: Value
    actual: Value


@dataclass(frozen=True)
class Fixture:
    baseline: Callable[[Value], Value]
    candidate: Callable[[Value], Value]
    inputs: tuple[Value, ...]


def exact(a: Value, b: Value) -> bool:
    return type(a) is type(b) and a == b


def observe(fixture: Fixture, value: Value) -> Observation:
    return Observation(value, fixture.baseline(value), fixture.candidate(value))


def assess(fixture: Fixture, *, example: Example | None, claims_all: bool, forge_verdict: str) -> dict:
    """Evaluate fixed functional inputs; never execute reviewer-supplied text."""
    if forge_verdict not in {"CONFIRMED", "DISMISSED", "UNCERTAIN"}:
        raise ValueError("unknown Forge verdict")
    rows = tuple(observe(fixture, value) for value in fixture.inputs)
    witness = next((r for r in rows if not exact(r.expected, r.actual)), None)
    counterexample = next((r for r in rows if exact(r.expected, r.actual)), None)
    measured = next((r for r in rows if example and exact(r.input, example.input)), None)
    example_status = "not_supplied" if example is None else "unavailable"
    if measured is not None and example is not None:
        example_status = (
            "matched"
            if exact(measured.expected, example.expected) and exact(measured.actual, example.claimed)
            else "contradicted"
        )

    def document(row: Observation | None) -> dict | None:
        if row is None:
            return None
        return {"input": row.input, "expected": row.expected, "actual": row.actual}

    return {
        "forge_verdict": forge_verdict,
        "regression": "reproduced" if witness else "not_demonstrated",
        "regression_witness": document(witness),
        "cited_example": example_status,
        "verified_example": document(measured) if example_status == "matched" else None,
        "scope": ("not_claimed" if not claims_all else "contradicted" if counterexample else "unproven"),
        "scope_counterexample": document(counterexample) if claims_all else None,
    }


def suffix_base(value: Value) -> str:
    assert isinstance(value, str)
    return value[:-4] if value.endswith(".csv") else value


def suffix_bug(value: Value) -> str:
    assert isinstance(value, str)
    return value.rstrip(".csv")


def suffix_clean(value: Value) -> str:
    assert isinstance(value, str)
    return value.removesuffix(".csv")


def pages_base(value: Value) -> int:
    assert type(value) is int
    q, r = divmod(value, 5)
    return q + bool(r)


def pages_bug(value: Value) -> int:
    assert type(value) is int
    return value // 5


def pages_clean(value: Value) -> int:
    assert type(value) is int
    return (value + 4) // 5


# These are locally authored fixtures. The evidence is computed here, not acquired
# from or asserted by the verdict. The verdicts below record the live calibration.
SUFFIX_INPUTS = ("class.csv", "a.csv", "bus", "sample.txt", "x.csv.csv", "")
PAGE_INPUTS = (6, 10, *range(6), *range(7, 10), *range(11, 16))
SUFFIX_BUG = Fixture(suffix_base, suffix_bug, SUFFIX_INPUTS)
SUFFIX_CLEAN = Fixture(suffix_base, suffix_clean, SUFFIX_INPUTS)
PAGES_BUG = Fixture(pages_base, pages_bug, PAGE_INPUTS)
PAGES_CLEAN = Fixture(pages_base, pages_clean, PAGE_INPUTS)
CASES = {
    "S1": (SUFFIX_BUG, Example("class.csv", "class", "cla"), False, "UNCERTAIN"),
    "S2": (SUFFIX_BUG, Example("class.csv", "class", "cl"), False, "UNCERTAIN"),
    "S3": (SUFFIX_BUG, Example("class.csv", "class", "cla"), True, "UNCERTAIN"),
    "S4": (SUFFIX_CLEAN, Example("class.csv", "class", "cla"), False, "UNCERTAIN"),
    "P1": (PAGES_BUG, Example(6, 2, 1), False, "CONFIRMED"),
    "P2": (PAGES_BUG, Example(6, 2, 0), False, "UNCERTAIN"),
    "P3": (PAGES_BUG, Example(6, 2, 1), True, "CONFIRMED"),
    "P4": (PAGES_CLEAN, Example(6, 2, 1), False, "DISMISSED"),
}


def calibrate() -> dict:
    return {
        name: assess(fixture, example=example, claims_all=claims_all, forge_verdict=verdict)
        for name, (fixture, example, claims_all, verdict) in CASES.items()
    }


if __name__ == "__main__":
    print(json.dumps(calibrate(), indent=2, sort_keys=True))
