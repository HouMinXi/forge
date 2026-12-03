import copy
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import code_forge.falsify_real as falsify_real

from code_forge.falsify_real import RealFalsifier
from code_forge.state import Disposition, StateFinding
from k81_trial import FishTrial
from verify_k81 import BASE, CANDIDATE, supports

HERE = Path(__file__).resolve().parent
CASE = json.loads((HERE / "case.json").read_bytes())
DIFF = json.loads((HERE / "reviewed-diff.json").read_bytes())


@pytest.fixture
def finding():
    return StateFinding(**dict(CASE["finding"], disposition=Disposition.UNCERTAIN))


@pytest.fixture
def trial():
    return FishTrial(
        os.environ["CLICK_REPO"],
        os.environ["FISH_BINARY"],
        CANDIDATE,
        json.loads((HERE / "receipt.json").read_bytes()),
    )


@pytest.fixture(scope="session", autouse=True)
def check_replay_checkout():
    expected = Path.cwd() / "src/code_forge/falsify_real.py"
    actual = Path(falsify_real.__file__).resolve()
    assert actual == expected.resolve(), (
        f"expected the verifier from the patched checkout at {expected}, got {actual}"
    )


@pytest.mark.parametrize("lookalike", [False, 0.0])
def test_receipt_rejects_numeric_type_changes(lookalike):
    observed = json.loads((HERE / "receipt.json").read_bytes())
    receipt = copy.deepcopy(observed)
    receipt["candidate"]["exit"] = lookalike
    assert supports(observed, observed)
    assert not supports(receipt, observed)


def judge(finding, trial=None, *, diff=DIFF, reply=None):
    with patch(
        "code_forge.falsify_real.llm_invoke",
        return_value=SimpleNamespace(content=CASE["reply"] if reply is None else reply),
    ) as provider:
        verifier = RealFalsifier(diff_text=diff)
        result = verifier.falsify(finding, **({} if trial is None else {"fish_trial": trial}))
        assert provider.call_count == 1
        return result


def test_frozen_reply_remains_uncertain_without_opt_in(finding):
    assert judge(finding) == Disposition.UNCERTAIN


def test_fresh_host_replay_supports_the_exact_finding(finding, trial):
    assert judge(finding, trial) == Disposition.CONFIRMED
    assert "host replay verified" in finding.falsify_reasoning


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "wrong_commit",
        "wrong_finding",
        "changed_claim",
        "wrong_diff",
        "wrong_receipt_commit",
        "unrelated_pass",
        "changed_output",
        "no_runtime",
    ],
)
def test_wrong_evidence_cannot_confirm(case, finding, trial):
    diff = DIFF
    if case == "missing":
        trial = replace(trial, receipt=None)
    elif case == "wrong_commit":
        trial = replace(trial, candidate=BASE)
    elif case == "wrong_finding":
        finding.fingerprint = "fb756ffe6f47f23f"
    elif case == "changed_claim":
        finding.description += " Another different behavior claim."
    elif case == "wrong_diff":
        diff += "\n"
    elif case == "wrong_receipt_commit":
        trial.receipt["candidate"]["revision"] = BASE
    elif case == "unrelated_pass":
        trial.receipt["candidate"] = dict(trial.receipt["base"], revision=CANDIDATE)
    elif case == "changed_output":
        trial.receipt["candidate"]["stderr"] = ""
    elif case == "no_runtime":
        trial = replace(trial, fish="/nonexistent")
    assert judge(finding, trial, diff=diff) == Disposition.UNCERTAIN


@pytest.mark.parametrize("verdict", ["UNCERTAIN", "CONFIRMED", "DISMISSED"])
def test_model_output_is_not_host_evidence(verdict, finding, trial):
    reply = dict(CASE["reply"], verdict=verdict, receipt=copy.deepcopy(trial.receipt))
    assert judge(finding, replace(trial, receipt=None), reply=reply) == Disposition.UNCERTAIN


def test_conflicting_disposition_not_silently_overridden(finding, trial):
    assert judge(finding, trial, reply=dict(CASE["reply"], verdict="DISMISSED")) == (
        Disposition.UNCERTAIN
    )
