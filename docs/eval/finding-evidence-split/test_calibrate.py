import pytest

from calibrate import Example, Fixture, PAGES_BUG, assess, calibrate, pages_base, pages_bug


@pytest.mark.parametrize(
    ("case", "root", "example", "scope"),
    [
        ("S1", "reproduced", "matched", "not_claimed"),
        ("S2", "reproduced", "contradicted", "not_claimed"),
        ("S3", "reproduced", "matched", "contradicted"),
        ("S4", "not_demonstrated", "contradicted", "not_claimed"),
        ("P1", "reproduced", "matched", "not_claimed"),
        ("P2", "reproduced", "contradicted", "not_claimed"),
        ("P3", "reproduced", "matched", "contradicted"),
        ("P4", "not_demonstrated", "contradicted", "not_claimed"),
    ],
)
def test_fixed_pair(case, root, example, scope):
    observation = calibrate()[case]
    assert (observation["regression"], observation["cited_example"], observation["scope"]) == (
        root,
        example,
        scope,
    )


def test_correct_witness_does_not_validate_wrong_original_example():
    row = calibrate()["P2"]
    assert row["forge_verdict"] == "UNCERTAIN"
    assert row["regression_witness"] == {"input": 6, "expected": 2, "actual": 1}
    assert row["verified_example"] is None


def test_confirmed_does_not_validate_scope():
    row = calibrate()["P3"]
    assert row["forge_verdict"] == "CONFIRMED"
    assert row["scope_counterexample"] == {"input": 10, "expected": 2, "actual": 2}


def test_finite_examples_do_not_prove_all():
    fixture = Fixture(pages_base, pages_bug, (1, 6, 11))
    row = assess(fixture, example=None, claims_all=True, forge_verdict="CONFIRMED")
    assert row["regression"] == "reproduced"
    assert row["scope"] == "unproven"
    assert row["scope_counterexample"] is None


def test_no_execution_is_not_verification():
    fixture = Fixture(pages_base, pages_bug, ())
    row = assess(fixture, example=Example(6, 2, 1), claims_all=True, forge_verdict="CONFIRMED")
    assert row["regression"] == "not_demonstrated"
    assert row["cited_example"] == "unavailable"
    assert row["verified_example"] is None
    assert row["scope"] == "unproven"


def test_types_are_not_coerced():
    row = assess(PAGES_BUG, example=Example(6, 2, True), claims_all=False, forge_verdict="CONFIRMED")
    assert row["cited_example"] == "contradicted"


def test_an_unchanged_example_is_not_a_regression_witness():
    row = assess(PAGES_BUG, example=Example(10, 2, 2), claims_all=False, forge_verdict="CONFIRMED")
    assert row["regression_witness"]["input"] == 6
    assert row["verified_example"]["input"] == 10
