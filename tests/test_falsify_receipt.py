# SPDX-License-Identifier: Apache-2.0
"""Tests for execution-receipt gating of falsifier verdicts.

Fixture case is the real one from ashare-lab R21 (2026-09-02): a finding
claiming numpy registers np.bool_ in the numbers ABCs was stamped
CONFIRMED after 4287 seconds. One line refutes it, on two numpy versions:

    >>> isinstance(numpy.bool_(True), numbers.Real)
    False

The gate does not decide whether the claim is true -- it cannot. It
decides whether anyone checked, and routes unchecked library claims to a
human instead of letting them carry the pipeline's highest confidence.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from code_forge.disposition import Disposition
from code_forge.falsify_real import RealFalsifier
from code_forge.falsify_receipt import (
    asserts_library_behaviour,
    check_receipt,
    has_execution_receipt,
)
from code_forge.state import StateFinding

# The verbatim claim from R21.
NUMPY_CLAIM = (
    "numpy>=1.20 registers np.bool_ in the numbers ABCs, so the existing "
    "isinstance check against numbers.Real will silently accept boolean "
    "arrays and the version guard will not catch it"
)

DIFF_CLAIM = (
    "the early return at line 812 leaves the lock held when the payload "
    "is empty, so a later caller on this path blocks forever"
)


CLICK_TRANSLATION_CLAIM = (
    "[expert] In format_help_text, when self.deprecated is set but the help text is empty, "
    "the deprecated label is used unconditionally as the text without being wrapped in _() "
    "for translation. Previously the label path went through the same f-string; now the "
    "empty-text branch emits `label` raw. If _format_deprecated_label does not perform its "
    "own gettext lookup, non-empty help gets a translatable string while empty help emits an "
    "untranslated label, an i18n inconsistency introduced by this ternary. Verify "
    "_format_deprecated_label localizes internally or wrap it here as well."
)


def _finding(description: str) -> StateFinding:
    f = StateFinding.__new__(StateFinding)
    f.file = "analyze_matrix.py"
    f.line_range = [280, 280]
    f.description = description
    f.fingerprint = "9e33a4c4a23e0d7b"
    return f


class TestClaimClassification:
    def test_library_behaviour_claim_is_recognised(self):
        assert asserts_library_behaviour(NUMPY_CLAIM) is not None

    def test_claim_about_the_diff_is_not(self):
        """The common case must stay cheap to pass.

        Demanding receipts for logic claims would downgrade nearly every
        finding and make the gate useless.
        """
        assert asserts_library_behaviour(DIFF_CLAIM) is None

    def test_naming_a_library_is_not_a_behavioural_claim(self):
        """Mentioning numpy is not the same as asserting how it behaves."""
        assert (
            asserts_library_behaviour("we call numpy.asarray here without checking the dtype first")
            is None
        )

    @pytest.mark.parametrize(
        "desc",
        [
            "isinstance(x, numbers.Real) is True for numpy scalars",
            "since python 3.11 asyncio.timeout replaces wait_for",
            "pandas returns a copy rather than a view in this path",
            "the requests API guarantees the connection is released",
        ],
    )
    def test_other_behavioural_shapes(self, desc):
        assert asserts_library_behaviour(desc) is not None

    @pytest.mark.parametrize(
        "desc",
        [
            "aiohttp deprecates the sync client",
            "httpx raises ReadTimeout rather than ConnectTimeout",
            "boto3 deprecates the resource interface in v2",
            "requests.Session returns a new connection pool each call",
            "numpy.bool_ subclasses int rather than bool",
            "pandas coerces the dtype to object here",
        ],
    )
    def test_libraries_outside_any_allowlist(self, desc):
        """Round 9 caught the first version relying on 17 hardcoded names.

        An allowlist cannot cover libraries written after it. The subject
        now has to LOOK like an external module reference instead.
        """
        assert asserts_library_behaviour(desc) is not None

    @pytest.mark.parametrize(
        "desc",
        [
            "the early return at line 812 leaves the lock held",
            "this function returns None on the error path",
            "_record raises TypeError when result is None",
            "the loop returns early when the list is empty",
            "_severity_tier returns P1 for unprefixed findings",
        ],
    )
    def test_claims_about_the_diff_stay_out(self, desc):
        """The widened pattern must not swallow ordinary logic claims.

        These use the same verbs. If they matched, most findings would
        need receipts, everything would land UNCERTAIN, and the gate
        would be worse than not having it.
        """
        assert asserts_library_behaviour(desc) is None

    def test_case_is_the_signal_for_a_class_name(self):
        """Capitalisation distinguishes a class name from a plain word.

        "redis returns Cached" names a type; "redis returns cached" is
        prose. Compiling these patterns with IGNORECASE collapses the
        two, and then any bare word after the verb reads as a class.
        """
        assert asserts_library_behaviour("redis returns Cached") is not None
        assert asserts_library_behaviour("redis returns cached") is None

    def test_empty_description(self):
        assert asserts_library_behaviour("") is None


class TestReceiptPresence:
    def test_both_halves_required(self):
        assert has_execution_receipt({"receipt": {"command": "python -c '...'", "output": "False"}})

    def test_command_without_output_is_not_a_receipt(self):
        """Knowing how to phrase a command is not evidence of running it."""
        assert not has_execution_receipt({"receipt": {"command": "python -c '...'", "output": ""}})

    def test_output_without_command_cannot_be_reproduced(self):
        assert not has_execution_receipt({"receipt": {"command": "", "output": "False"}})

    def test_missing_and_malformed(self):
        assert not has_execution_receipt({})
        assert not has_execution_receipt({"receipt": "ran it, was false"})
        assert not has_execution_receipt(None)


class TestDowngrade:
    def test_library_claim_without_receipt_downgrades(self):
        check = check_receipt(NUMPY_CLAIM, {"verdict": "CONFIRMED"})
        assert check.should_downgrade

    def test_library_claim_with_receipt_stands(self):
        check = check_receipt(
            NUMPY_CLAIM,
            {
                "verdict": "CONFIRMED",
                "receipt": {
                    "command": "python -c 'import numpy,numbers; "
                    "print(isinstance(numpy.bool_(True), numbers.Real))'",
                    "output": "False",
                },
            },
        )
        assert not check.should_downgrade

    def test_diff_claim_never_needs_one(self):
        check = check_receipt(DIFF_CLAIM, {"verdict": "CONFIRMED"})
        assert not check.should_downgrade
        assert not check.needs_receipt


class TestFalsifierIntegration:
    """Drive RealFalsifier itself -- the gate must be in the product path.

    A test that only exercises check_receipt proves the classifier works
    while nothing calls it.
    """

    def _run(self, response: dict, description: str) -> Disposition:
        class _Result:
            content = response

        with patch("code_forge.falsify_real.llm_invoke", return_value=_Result()):
            return RealFalsifier().falsify(_finding(description))

    def test_the_r21_case_no_longer_reaches_confirmed(self):
        """The measured failure: CONFIRMED on an unverified numpy claim."""
        got = self._run({"verdict": "CONFIRMED", "reasoning": "checked"}, NUMPY_CLAIM)
        assert got == Disposition.UNCERTAIN

    def test_the_r21_case_with_model_authored_receipt_stays_uncertain(self):
        got = self._run(
            {
                "verdict": "CONFIRMED",
                "reasoning": "verified",
                "receipt": {"command": "python -c '...'", "output": "False"},
            },
            NUMPY_CLAIM,
        )
        assert got == Disposition.UNCERTAIN

    def test_unverified_dismissal_is_downgraded_too(self):
        """An unverified DISMISSED buries a real defect.

        That is the worse direction to be wrong in, so the gate is not
        limited to CONFIRMED.
        """
        got = self._run({"verdict": "DISMISSED", "reasoning": "not real"}, NUMPY_CLAIM)
        assert got == Disposition.UNCERTAIN

    def test_click_label_dismissal_does_not_need_a_library_receipt(self):
        # Click #3509: the old and new code interpolate the same helper result.
        # The original finding says "the deprecated label", not that a library
        # deprecates something. The host must not turn this dismissal uncertain.
        response = {
            "verdict": "DISMISSED",
            "reasoning": "Both versions use the same label helper; the diff did not remove label translation.",
        }
        assert self._run(response, CLICK_TRANSLATION_CLAIM) is Disposition.DISMISSED

    def test_label_rendering_prose_does_not_need_a_library_receipt(self):
        for description in (
            "renders deprecated labels",
            "The view renders deprecated labels with a leading space",
            "The new branch displays deprecated labels without extra indentation",
            "The formatter emits deprecated labels unchanged",
            "The command prints deprecated labels",
            "The reporter writes deprecated labels",
        ):
            for verdict in ("CONFIRMED", "DISMISSED"):
                response = {"verdict": verdict, "reasoning": "The diff shows the label formatting."}
                assert self._run(response, description) is Disposition(verdict), description

    def test_external_deprecation_claim_still_needs_host_evidence(self):
        for description in (
            "aiohttp deprecates the sync client",
            "aiohttp no longer deprecates the sync client",
            "boto3 has deprecated the resource interface",
            "pandas.DataFrame.append is deprecated",
            "render is deprecated",
            "`pandas.DataFrame.append` is deprecated",
            "``pandas.DataFrame.append`` is deprecated",
            "`boto3` has deprecated the resource interface",
            "The view renders deprecated labels. `pandas.DataFrame.append` is deprecated.",
        ):
            for verdict in ("CONFIRMED", "DISMISSED"):
                response = {
                    "verdict": verdict,
                    "reasoning": "checked",
                    "receipt": {"command": "not executed", "output": "model only"},
                }
                assert self._run(response, description) is Disposition.UNCERTAIN, description

    def test_external_passive_deprecation_still_needs_host_evidence(self):
        for subject in (
            "pandas.DataFrame.append",
            "`pandas.DataFrame.append`",
            "pandas.DataFrame.append()",
            "`pandas.DataFrame.append()`",
            "`pandas.DataFrame.append`()",
            "``pandas.DataFrame.append(other)``",
        ):
            for predicate in (
                "is deprecated",
                "will be deprecated",
                "has been deprecated",
                "will have been deprecated",
                "may soon be deprecated",
            ):
                description = f"{subject} {predicate}"
                for verdict in ("CONFIRMED", "DISMISSED"):
                    response = {"verdict": verdict, "reasoning": "reviewed source"}
                    assert self._run(response, description) is Disposition.UNCERTAIN, description

    def test_ordinary_findings_are_untouched(self):
        got = self._run({"verdict": "CONFIRMED", "reasoning": "real"}, DIFF_CLAIM)
        assert got == Disposition.CONFIRMED

    def test_uncertain_stays_uncertain(self):
        got = self._run({"verdict": "UNCERTAIN", "reasoning": "unclear"}, NUMPY_CLAIM)
        assert got == Disposition.UNCERTAIN


@pytest.mark.parametrize("verdict", ["CONFIRMED", "DISMISSED"])
@pytest.mark.parametrize(
    "receipt",
    [
        None,
        {},
        [],
        "executed by host",
        {"command": "never executed"},
        {"output": "invented result"},
        {"command": " ", "output": " "},
        {"command": "never executed", "output": "invented result"},
        {"command": "never executed", "output": "invented result", "source": "host"},
        {
            "command": "never executed",
            "output": "invented result",
            "channel": "trusted-execution",
            "source": "host",
        },
    ],
)
def test_model_receipt_shape_cannot_authorize_library_verdict(verdict, receipt):
    # A verifier can introduce the unverified premise itself, even when the
    # original finding only described a local symptom. Both locations cross
    # the same model/host trust boundary, with or without a receipt-shaped field.
    for description, reasoning in (
        (NUMPY_CLAIM, "verified at https://numpy.org/doc/stable/"),
        ("The new conversion produces an incorrect result.", NUMPY_CLAIM),
        (NUMPY_CLAIM, NUMPY_CLAIM),
    ):
        finding = _finding(description)
        response = {"verdict": verdict, "reasoning": reasoning, "receipt": receipt}
        with patch("code_forge.falsify_real.llm_invoke") as invoke:
            invoke.return_value.content = response
            got = RealFalsifier().falsify(finding)
        assert got == Disposition.UNCERTAIN
        assert "host-verified evidence" in finding.falsify_reasoning
        assert "https://numpy.org" not in finding.falsify_reasoning
        assert finding.description == description
        assert response["reasoning"] == reasoning


@pytest.mark.parametrize("verdict", ["CONFIRMED", "DISMISSED", "UNCERTAIN"])
def test_receipt_provenance_guard_leaves_internal_logic_unchanged(verdict):
    for reasoning in ("local code reasoning", "we call numpy.asarray here", "", None, {}, 0):
        finding = _finding(DIFF_CLAIM)
        response = {
            "verdict": verdict,
            "reasoning": reasoning,
            "receipt": {"command": "never executed", "output": "invented result", "source": "host"},
        }
        with patch("code_forge.falsify_real.llm_invoke") as invoke:
            invoke.return_value.content = response
            assert RealFalsifier().falsify(finding) == Disposition(verdict)
        assert finding.falsify_reasoning == (reasoning if isinstance(reasoning, str) else None)


def test_library_claim_uncertain_reason_is_not_rewritten():
    for description, reasoning in (
        (NUMPY_CLAIM, "needs investigation"),
        ("The new conversion produces an incorrect result.", NUMPY_CLAIM),
    ):
        finding = _finding(description)
        with patch("code_forge.falsify_real.llm_invoke") as invoke:
            invoke.return_value.content = {"verdict": "UNCERTAIN", "reasoning": reasoning}
            assert RealFalsifier().falsify(finding) == Disposition.UNCERTAIN
        assert finding.falsify_reasoning == reasoning


@pytest.mark.parametrize(
    ("claim", "expected"),
    [
        pytest.param(
            "The overlap check evaluates 2 <= 2 and returns True for touching intervals.",
            "CONFIRMED",
            id="numeric-comparison",
        ),
        pytest.param(
            "The old expression could return True where the new one returns False.",
            "DISMISSED",
            id="boolean-comparison",
        ),
    ],
)
def test_local_comparison_does_not_require_library_evidence(claim, expected):
    assert asserts_library_behaviour(claim) is None
    for description, reasoning in ((claim, DIFF_CLAIM), (DIFF_CLAIM, claim)):
        finding = _finding(description)
        with patch("code_forge.falsify_real.llm_invoke") as invoke:
            invoke.return_value.content = {"verdict": expected, "reasoning": reasoning}
            assert RealFalsifier().falsify(finding) == Disposition(expected)


def test_library_boolean_and_version_claims_still_require_host_evidence():
    for claim in (
        "numpy>=1.20 registers np.bool_ in the numbers ABCs",
        "requests.Session returns False for the invalid response",
        "pandas returns False when given an empty mask",
        "pandas (v2) returns False for an empty mask.",
        "pandas (2.1) returns False",
        "`pandas` (version 2.0.1) returns False",
        "`pandas (v2.1rc1)` returns False",
        "pandas, when given an empty mask, returns False",
        "`pandas` returns False",
        "pandas on this input returns False",
        "httpx typically returns None on this path",
        "redis returns Cached",
        "httpx raises ReadTimeout",
        "isinstance(x, numbers.Real) is False for numpy scalars",
        "The expression returns False, but pandas returns a view.",
    ):
        assert asserts_library_behaviour(claim) is not None, claim
        for verdict in ("CONFIRMED", "DISMISSED"):
            for description, reasoning in ((claim, DIFF_CLAIM), (DIFF_CLAIM, claim)):
                finding = _finding(description)
                with patch("code_forge.falsify_real.llm_invoke") as invoke:
                    invoke.return_value.content = {
                        "verdict": verdict,
                        "reasoning": reasoning,
                        "receipt": {"command": "not run", "output": "not verified"},
                    }
                    assert RealFalsifier().falsify(finding) is Disposition.UNCERTAIN, claim


class TestLocalHookRegistration:
    @pytest.mark.parametrize(
        "local",
        [
            "The file registers a top-level after() hook.",
            "No leak: the file registers a top-level \x60after()\x60 hook at lines 9-13.",
            "No leak: this file registers an after() hook.",
            "The test module registers a cleanup handler.",
        ],
        ids=["sentence_start", "code_span", "this_file", "test_module"],
    )
    def test_local_registration_does_not_request_library_evidence(self, local):
        assert asserts_library_behaviour(local) is None

    @pytest.mark.parametrize(
        "claim, subject_prefix",
        [
            ("numpy registers np.bool_ in the numbers ABCs.", "numpy registers"),
            (
                "pytest_cov in the file registers a top-level cleanup() hook.",
                "pytest_cov in the file registers",
            ),
            (
                "Here the file registers a top-level after() hook, "
                "and numpy registers np.bool_ in the numbers ABCs.",
                "numpy registers",
            ),
            (
                "Here the file registers a top-level after() hook, "
                "and pytest_cov in the file registers a top-level atexit() hook.",
                "pytest_cov in the file registers",
            ),
            (
                "pytest_cov imports the file and registers an after() hook.",
                "pytest_cov imports the file and registers",
            ),
        ],
        ids=["bare_external", "in_file", "mixed_numpy", "mixed_pytest_cov", "imports_file"],
    )
    def test_external_registration_matches_its_own_subject(self, claim, subject_prefix):
        matched = asserts_library_behaviour(claim)
        assert matched is not None and matched.startswith(subject_prefix)

    @pytest.mark.parametrize("verdict", ["CONFIRMED", "DISMISSED"])
    def test_l2_only_downgrades_when_external_clause_is_present(self, monkeypatch, verdict):
        from types import SimpleNamespace

        local = "Here the file registers a top-level after() hook"
        external = ", and pytest_cov in the file registers a top-level atexit() hook"
        finding = _finding(DIFF_CLAIM)
        for explanation, expected in (
            (local + ".", Disposition(verdict)),
            (local + external + ".", Disposition.UNCERTAIN),
        ):
            with monkeypatch.context() as m:
                m.setattr(
                    "code_forge.falsify_real.llm_invoke",
                    lambda *_args, explanation=explanation, **_kwargs: SimpleNamespace(
                        content={"verdict": verdict, "reasoning": explanation}
                    ),
                )
                assert RealFalsifier().falsify(finding) == expected


class TestLocalHookRegistrationTarget:
    @pytest.mark.parametrize(
        "tail",
        [
            " with pytest_cov's global registry",
            " through a shared registry",
            ", via pytest_cov",
            " (through pytest_cov)",
            " at lines 9-13 with pytest_cov's global registry",
        ],
        ids=[
            "external_target",
            "ambiguous_target",
            "comma_target",
            "parenthetical_target",
            "cited_external_target",
        ],
    )
    def test_same_verb_with_unverified_target_still_needs_evidence(self, tail):
        local = "No leak: the file registers a cleanup handler"
        assert asserts_library_behaviour(local + ".") is None
        matched = asserts_library_behaviour(local + tail + ".")
        assert matched is not None and matched.endswith("registers")

    @pytest.mark.parametrize("verdict", ["CONFIRMED", "DISMISSED"])
    def test_l2_keeps_paired_local_verdict_but_not_external_target(self, verdict):
        local = "No leak: the file registers a cleanup handler"
        finding = _finding(DIFF_CLAIM)
        for description, expected in (
            (local + ".", Disposition(verdict)),
            (local + " with pytest_cov's global registry.", Disposition.UNCERTAIN),
        ):
            with patch("code_forge.falsify_real.llm_invoke") as invoke:
                invoke.return_value.content = {"verdict": verdict, "reasoning": description}
                assert RealFalsifier().falsify(finding) == expected

    def test_local_cleanup_body_is_not_an_open_ended_qualifier(self):
        # The same frozen diff and finding are used for both explanations.
        # Neither wording proves that the qualified registration is local.
        diff_text = (
            "diff --git a/example.ts b/example.ts\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/example.ts\n"
            "@@ -0,0 +1,6 @@\n"
            "+import fs from 'node:fs';\n"
            "+import { after } from 'node:test';\n"
            "+const directories: string[] = [];\n"
            "+after(() => {\n"
            "+  for (const dir of directories) fs.rmSync(dir, { recursive: true, force: true });\n"
            "+});\n"
        )
        finding = _finding(DIFF_CLAIM)
        finding.file = "example.ts"
        finding.line_range = [4, 4]
        local = "The file registers a top-level after() hook at lines 4-6"
        assert asserts_library_behaviour(local + ".") is None
        details = " that iterates every directory pushed by tmpFile and "
        actions = ("removes it with", "deletes it using")
        prompts, decisions = [], []
        for action in actions:
            explanation = local + details + action + " fs.rmSync(dir, { recursive: true, force: true })."
            with patch("code_forge.falsify_real.llm_invoke") as invoke:
                invoke.return_value.content = {"verdict": "DISMISSED", "reasoning": explanation}
                decisions.append(RealFalsifier(diff_text=diff_text).falsify(finding))
                prompts.append(invoke.call_args.args[0])
        assert decisions == [Disposition.UNCERTAIN, Disposition.UNCERTAIN]
        assert prompts[0] == prompts[1] and "for (const dir of directories)" in prompts[0]
        assert (
            asserts_library_behaviour(
                "The file registers an after() hook that runs through a shared registry."
            )
            is not None
        )
