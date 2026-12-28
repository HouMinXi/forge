# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""STATE-10 factory + AutoFixer + revert_fn tests."""

import inspect
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

import pytest

from code_forge.autofix import (
    AutoFixer,
    FixOutcome,
    NoChangeAutoFixer,
    StubAutoFixer,
)
from code_forge.baseline import ResolvedReview
from code_forge.factories import (
    _NonGitSafeAutoFixer,
    build_autofixer,
    build_falsifier,
    build_revert_fn,
)
from code_forge.falsify import StubFalsifier
from code_forge.state import Disposition, StateFinding


def _make_resolved(mode_hint: str) -> ResolvedReview:
    """Create a minimal ResolvedReview for testing."""
    return ResolvedReview(
        source_files=[Path("a.py")],
        baseline_content=None,
        git_diff="diff --git a/a.py b/a.py" if mode_hint == "git" else None,
        mode_hint=mode_hint,
    )


def _make_finding(fp: str = "fp-test") -> StateFinding:
    """Create a minimal StateFinding for testing."""
    return StateFinding(
        id="f-1",
        fingerprint=fp,
        source="L0",
        disposition=Disposition.CONFIRMED,
        file="a.py",
        line_range=[1, 5],
        description="test finding",
    )


def _close_unrun_coro(future):
    """Close a coroutine that a mocked scheduler never runs.

    The sampling tests stub ``asyncio.run_coroutine_threadsafe`` with a
    pre-built future. The coroutine argument is created by the provider
    but never scheduled, so it must be closed to avoid the
    "coroutine was never awaited" RuntimeWarning at garbage collection.
    The mock returns the exact supplied future; timeout and cancellation
    assertions on it stay untouched.
    """

    def _replacement(coro, loop):
        coro.close()
        return future

    return _replacement


class TestBuildFalsifier:
    """STATE-10 engine factory."""

    def test_auto_returns_real_falsifier(self):
        """SC-7(a): auto + Phase 4 importable -> RealFalsifier."""
        from code_forge.falsify_real import RealFalsifier

        f = build_falsifier("auto")
        assert isinstance(f, RealFalsifier)

    def test_stub_returns_stub(self):
        """SC-7(b): stub -> StubFalsifier always."""
        f = build_falsifier("stub")
        assert isinstance(f, StubFalsifier)

    def test_real_returns_real_falsifier(self):
        """SC-7(c): real + Phase 4 present -> RealFalsifier."""
        from code_forge.falsify_real import RealFalsifier

        f = build_falsifier("real")
        assert isinstance(f, RealFalsifier)

    def test_unknown_engine_raises(self):
        """Unknown engine -> ValueError."""
        with pytest.raises(ValueError, match="unknown engine"):
            build_falsifier("bogus")


class TestBuildL1Provider:
    """L1 provider factory."""

    def test_stub_returns_empty(self):
        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import Usage

        p = build_l1_provider("stub", None)
        findings, _excerpts, usage, duration = p()
        assert findings == []
        assert usage == Usage()
        assert duration == 0.0

    def test_real_returns_callable(self):
        from code_forge.factories import build_l1_provider

        resolved = _make_resolved("git")
        p = build_l1_provider("real", resolved)
        assert callable(p)

    def test_auto_returns_callable(self):
        from code_forge.factories import build_l1_provider

        resolved = _make_resolved("git")
        p = build_l1_provider("auto", resolved)
        assert callable(p)

    def test_stub_never_calls_llm(self):
        from unittest.mock import patch

        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import Usage

        p = build_l1_provider("stub", None)
        with patch("code_forge.llm_invoke.llm_invoke") as mock:
            findings, _excerpts, usage, duration = p()
        assert findings == []
        assert usage == Usage()
        assert duration == 0.0
        mock.assert_not_called()


class TestBuildAutofixer:
    """AutoFixer factory with non-git wrapper."""

    def test_git_mode_returns_plain_stub(self):
        """SC-9(d): git mode -> NoChangeAutoFixer (no wrapper)."""
        resolved = _make_resolved("git")
        af = build_autofixer(resolved)
        assert isinstance(af, NoChangeAutoFixer)
        assert not isinstance(af, _NonGitSafeAutoFixer)

    def test_non_git_mode_returns_wrapper(self):
        """SC-9(h) R3-6: non-git -> _NonGitSafeAutoFixer."""
        resolved = _make_resolved("non-git")
        af = build_autofixer(resolved)
        assert isinstance(af, _NonGitSafeAutoFixer)


class TestNonGitSafeAutoFixer:
    """R2-M1 wrapper behavior."""

    def test_parse_fail_converted_to_no_change(self):
        """SC-44 R3-6: PARSE_FAIL -> NO_CHANGE."""
        inner = StubAutoFixer()
        # StubAutoFixer default is SUCCESS; we need PARSE_FAIL
        inner._default = FixOutcome.PARSE_FAIL
        wrapper = _NonGitSafeAutoFixer(inner)
        finding = _make_finding()
        result = wrapper.fix(finding, "non-git")
        assert result == FixOutcome.NO_CHANGE

    def test_success_passes_through(self):
        """SUCCESS passes through identity."""
        inner = StubAutoFixer()
        inner._default = FixOutcome.SUCCESS
        wrapper = _NonGitSafeAutoFixer(inner)
        finding = _make_finding()
        result = wrapper.fix(finding, "non-git")
        assert result == FixOutcome.SUCCESS

    def test_no_change_passes_through(self):
        """NO_CHANGE passes through identity."""
        inner = StubAutoFixer()
        inner._default = FixOutcome.NO_CHANGE
        wrapper = _NonGitSafeAutoFixer(inner)
        finding = _make_finding()
        result = wrapper.fix(finding, "non-git")
        assert result == FixOutcome.NO_CHANGE

    def test_exception_passes_through(self):
        """EXCEPTION passes through identity."""
        inner = StubAutoFixer()
        inner._default = FixOutcome.EXCEPTION
        wrapper = _NonGitSafeAutoFixer(inner)
        finding = _make_finding()
        result = wrapper.fix(finding, "non-git")
        assert result == FixOutcome.EXCEPTION

    def test_abc_signature_match(self):
        """SC-45 R3-7: fix signature matches AutoFixer ABC."""
        abc_sig = inspect.signature(AutoFixer.fix)
        wrapper_sig = inspect.signature(_NonGitSafeAutoFixer.fix)
        # Compare parameter names and count (annotation string
        # format differs due to __future__ annotations).
        assert list(abc_sig.parameters.keys()) == list(wrapper_sig.parameters.keys())
        # Verify return annotation resolves to same type.
        import typing

        abc_hints = typing.get_type_hints(AutoFixer.fix)
        wrapper_hints = typing.get_type_hints(_NonGitSafeAutoFixer.fix)
        assert abc_hints == wrapper_hints


class TestBuildRevertFn:
    """revert_fn factory dispatch."""

    def test_git_mode_returns_callable(self):
        """SC-8(e): git mode -> callable."""
        resolved = _make_resolved("git")
        fn = build_revert_fn(resolved, Path("/tmp"))
        assert callable(fn)

    def test_non_git_mode_raises_not_implemented(self):
        """SC-26 B1: non-git mode -> raises NotImplementedError."""
        resolved = _make_resolved("non-git")
        fn = build_revert_fn(resolved, Path("/tmp"))
        assert callable(fn)
        finding = _make_finding()
        with pytest.raises(NotImplementedError, match="v2.0"):
            fn(finding)

    def test_unknown_mode_hint_raises(self):
        """SC-8(g): unknown mode_hint -> ValueError."""
        resolved = ResolvedReview(
            source_files=[],
            baseline_content=None,
            git_diff=None,
            mode_hint="unknown",
        )
        with pytest.raises(ValueError, match="unknown mode_hint"):
            build_revert_fn(resolved, Path("/tmp"))

    def test_git_restore_calls_subprocess(self, tmp_path):
        """SC-8(e): git restore invoked with correct args."""
        resolved = _make_resolved("git")
        fn = build_revert_fn(resolved, tmp_path)
        finding = _make_finding()
        with patch("code_forge.factories.subprocess.run") as mock_run:
            fn(finding)
            mock_run.assert_called_once()
            args = mock_run.call_args
            cmd = args[0][0]
            assert cmd == ["git", "restore", "--", "a.py"]
            assert args[1]["cwd"] == str(tmp_path)
            assert args[1]["check"] is True


class TestBuildL2Runner:
    """Test 15-16: build_l2_runner factory."""

    def test_mutmut_on_path_returns_run_mutation(self):
        """Test 15: mutmut on PATH -> returns callable that delegates to run_mutation."""
        from unittest.mock import MagicMock, patch

        mock_which = MagicMock(return_value="/usr/bin/mutmut")

        with patch("code_forge.factories.shutil.which", mock_which):
            from code_forge.factories import build_l2_runner

            l2_runner = build_l2_runner()
            assert callable(l2_runner)
            # Verify it's the actual run_mutation function
            from code_forge.mutation import run_mutation

            assert l2_runner is run_mutation

    def test_mutmut_not_on_path_returns_no_op(self):
        """Test 16: mutmut not on PATH -> returns callable that returns MUTATION_SKIPPED."""
        from unittest.mock import MagicMock, patch

        mock_which = MagicMock(return_value=None)

        with patch("code_forge.factories.shutil.which", mock_which):
            from code_forge.factories import build_l2_runner

            l2_runner = build_l2_runner()
            assert callable(l2_runner)

            # Call it and verify it returns MUTATION_SKIPPED
            findings, infra = l2_runner(["test.py"], ["pytest"])
            assert len(findings) == 1
            assert findings[0].id == "MUTATION_SKIPPED"
            assert findings[0].source == "MUTANT"
            assert findings[0].disposition == Disposition.CONFIRMED
            assert "not installed" in findings[0].description
            assert len(infra) == 1
            assert "not found" in infra[0]

    def test_empty_diff_without_mutmut_returns_no_findings(self):
        from code_forge.factories import build_l2_runner

        with patch("code_forge.factories.shutil.which", return_value=None):
            runner = build_l2_runner()

        assert runner([], ["pytest"]) == ([], [])

    @pytest.mark.parametrize(
        "path", ["docs/configuration.md", "assets/data.unknown"], ids=["docs-only", "unmapped"]
    )
    def test_no_adapter_without_mutmut_is_dismissed(self, path):
        from code_forge.factories import build_l2_runner

        with patch("code_forge.factories.shutil.which", return_value=None):
            findings, infra = build_l2_runner()([path], ["pytest"])

        assert len(findings) == 1
        finding = findings[0]
        assert finding.fingerprint == "mutation-no-adapter"
        assert finding.id == "MUTATION_SKIPPED"
        assert finding.source == "MUTANT"
        assert finding.disposition == Disposition.DISMISSED
        assert finding.description == "no registered mutation adapter for this diff"
        assert finding.file == ""
        assert finding.line_range == []
        assert infra == []

    def test_python_and_markdown_without_mutmut_still_require_it(self):
        from code_forge.factories import build_l2_runner

        with patch("code_forge.factories.shutil.which", return_value=None):
            findings, infra = build_l2_runner()(["docs/configuration.md", "src/app.py"], ["pytest"])

        assert len(findings) == 1
        assert findings[0].fingerprint == "mutation-unavailable"
        assert findings[0].disposition == Disposition.CONFIRMED
        assert infra == ["mutmut not found on PATH"]

    def test_typescript_without_mutmut_names_stryker(self):
        """A TypeScript diff must not be reported as a missing mutmut.

        mutmut does not apply. The skip names the adapter that does.
        """
        from unittest.mock import patch

        with patch("code_forge.factories.shutil.which", return_value=None):
            from code_forge.factories import build_l2_runner

            findings, infra = build_l2_runner()(["src/app.ts"], ["pytest"])
        assert len(findings) == 1
        assert findings[0].id == "MUTATION_SKIPPED"
        assert findings[0].fingerprint == "mutation-other-adapter"
        assert findings[0].disposition == Disposition.DISMISSED
        assert "js-stryker" in findings[0].description
        assert "mutmut not installed" not in findings[0].description
        assert "mutation run:" in findings[0].description
        assert "scanned " in findings[0].description
        assert infra == []


class TestBuildE2eChecker:
    """Factory test for build_e2e_checker."""

    def test_returns_callable_with_correct_signature(self):
        """build_e2e_checker() returns a callable (diff_text, repo_root) -> (list, list)."""
        from code_forge.factories import build_e2e_checker

        fn = build_e2e_checker()
        assert callable(fn)
        out = fn("", Path("."))
        assert isinstance(out, tuple)
        assert len(out) == 2
        findings, errors = out
        assert isinstance(findings, list)
        assert isinstance(errors, list)


class TestInfraSourceTagging:
    """F3: error-path findings tagged source=INFRA."""

    def test_factories_invoke_fail_tagged_infra(self):
        """invoke-fail finding has source=INFRA and disposition=CONFIRMED."""
        from unittest.mock import patch as _patch

        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import LLMInvokeError

        resolved = _make_resolved("git")

        with _patch("code_forge.llm_invoke.llm_invoke") as mock_invoke:
            mock_invoke.side_effect = LLMInvokeError("timeout")
            provider = build_l1_provider("real", resolved)
            findings, _excerpts, _usage, _duration = provider()

        infra = [f for f in findings if f.source == "INFRA"]
        assert len(infra) >= 1
        for f in infra:
            assert f.disposition == Disposition.CONFIRMED
            assert "invoke-fail" in f.fingerprint

    def test_factories_schema_fail_tagged_infra(self):
        """schema-fail finding has source=INFRA and disposition=CONFIRMED."""
        from unittest.mock import patch as _patch

        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import LLMResult
        from code_forge.llm_invoke import Usage as LLMUsage

        resolved = _make_resolved("git")

        with _patch("code_forge.llm_invoke.llm_invoke") as mock_invoke:
            mock_invoke.return_value = LLMResult(
                content="not json at all",
                usage=LLMUsage(input_tokens=0, output_tokens=0),
                duration_s=0.0,
            )
            provider = build_l1_provider("real", resolved)
            findings, _excerpts, _usage, _duration = provider()

        infra = [f for f in findings if f.source == "INFRA"]
        assert len(infra) >= 1
        for f in infra:
            assert f.disposition == Disposition.CONFIRMED
            assert "schema-fail" in f.fingerprint

    def test_excerpt_evidence_failure_is_not_confirmed_infra(self):
        """A rejected excerpt must not be reported as a dead backend.

        The response parsed, carried findings, and named a real file; only
        the evidence coordinates failed to check out. Tagging that
        CONFIRMED/INFRA zeroes the consecutive-clean-round counter every
        round the backend makes the same coordinate slip, so a run can never
        reach three clean rounds no matter what the code under review says.
        A dead backend and a reviewer that miscounted lines are different
        failures and must not produce the same finding.
        """
        from unittest.mock import patch as _patch

        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import LLMResult
        from code_forge.llm_invoke import Usage as LLMUsage

        resolved = _make_resolved("git")
        # Declares 70 lines, carries 85: the line-count drift observed on
        # real markdown reviews, not a malformed response. The findings list
        # is non-empty so the downgrade has something to carry -- an empty
        # one would satisfy the INFRA assertion vacuously.
        payload = {
            "findings": [
                {
                    "file": "a.py",
                    "line": 2,
                    "severity": "P2",
                    "description": "candidate worth auditing",
                }
            ],
            "code_excerpts": [
                {
                    "file": "a.py",
                    "start_line": 1,
                    "end_line": 70,
                    "content": "\n".join(["x"] * 85),
                }
            ],
        }

        with _patch("code_forge.llm_invoke.llm_invoke") as mock_invoke:
            mock_invoke.return_value = LLMResult(
                content=json.dumps(payload),
                usage=LLMUsage(input_tokens=0, output_tokens=0),
                duration_s=0.0,
            )
            provider = build_l1_provider("real", resolved)
            findings, _, _, _ = provider()

        confirmed_infra = [
            f for f in findings if f.source == "INFRA" and f.disposition == Disposition.CONFIRMED
        ]
        assert not confirmed_infra, (
            "rejected evidence must not masquerade as an infrastructure "
            "failure: %s" % [f.description for f in confirmed_infra]
        )
        # Without this the assertion above holds vacuously: an implementation
        # that drops every finding would pass just as well as one that
        # downgrades them.
        untrusted = [f for f in findings if f.source == "UNTRUSTED"]
        assert untrusted, "the candidate must survive as audit data, not disappear"

    def test_empty_clean_pass_envelope_is_not_confirmed_infra(self):
        """findings=[] + code_excerpts=[] parsed; it is a zero-cost envelope.

        Tagging that CONFIRMED/INFRA makes a clean-looking empty reply look
        like a dead backend and trips TimeoutBreaker after three rounds.
        """
        from unittest.mock import patch as _patch

        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import LLMResult
        from code_forge.llm_invoke import Usage as LLMUsage

        resolved = _make_resolved("git")
        payload = {"findings": [], "code_excerpts": []}

        with _patch("code_forge.llm_invoke.llm_invoke") as mock_invoke:
            mock_invoke.return_value = LLMResult(
                content=json.dumps(payload),
                usage=LLMUsage(input_tokens=0, output_tokens=0),
                duration_s=0.0,
            )
            provider = build_l1_provider("real", resolved)
            findings, _, _, _ = provider()

        confirmed_infra = [
            f for f in findings if f.source == "INFRA" and f.disposition == Disposition.CONFIRMED
        ]
        assert not confirmed_infra, (
            "empty clean-pass envelope must not masquerade as infrastructure "
            "failure: %s" % [f.description for f in confirmed_infra]
        )

    def test_unparseable_response_still_confirms_infra(self):
        """The downgrade must not reach a response that is not JSON at all.

        Nothing was parsed, so nothing can be audited; that stays a
        CONFIRMED infrastructure failure.
        """
        from unittest.mock import patch as _patch

        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import LLMResult
        from code_forge.llm_invoke import Usage as LLMUsage

        resolved = _make_resolved("git")

        with _patch("code_forge.llm_invoke.llm_invoke") as mock_invoke:
            mock_invoke.return_value = LLMResult(
                content="not json at all",
                usage=LLMUsage(input_tokens=0, output_tokens=0),
                duration_s=0.0,
            )
            provider = build_l1_provider("real", resolved)
            findings, _, _, _ = provider()

        infra = [f for f in findings if f.source == "INFRA"]
        assert len(infra) == 3, "each of the 3 passes must produce one INFRA"
        for f in infra:
            assert f.disposition == Disposition.CONFIRMED
            assert "schema-fail" in f.fingerprint


# -- Helpers for coverage guard tests --

_TWO_FILE_DIFF = (
    "diff --git a/src/a.py b/src/a.py\n"
    "--- a/src/a.py\n"
    "+++ b/src/a.py\n"
    "@@ -1,3 +1,4 @@\n"
    " line1\n"
    "+added\n"
    " line2\n"
    "diff --git a/src/b.py b/src/b.py\n"
    "--- a/src/b.py\n"
    "+++ b/src/b.py\n"
    "@@ -5,3 +5,4 @@\n"
    " line5\n"
    "+added2\n"
    " line6\n"
)

_ONE_FILE_DIFF = (
    "diff --git a/src/a.py b/src/a.py\n"
    "--- a/src/a.py\n"
    "+++ b/src/a.py\n"
    "@@ -1,3 +1,4 @@\n"
    " line1\n"
    "+added\n"
    " line2\n"
)


def _stub_llm_response(findings_json, excerpts_json):
    """Build a mock llm_invoke return value from JSON dicts."""
    import json

    from code_forge.llm_invoke import LLMResult
    from code_forge.llm_invoke import Usage as LLMUsage

    content = json.dumps(
        {
            "findings": findings_json,
            "code_excerpts": excerpts_json,
        }
    )
    return LLMResult(
        content=content,
        usage=LLMUsage(input_tokens=10, output_tokens=10),
        duration_s=0.1,
    )


def _make_resolved_with_diff(diff_text):
    """Create a ResolvedReview with a specific diff_text."""
    return ResolvedReview(
        source_files=[Path("src/a.py"), Path("src/b.py")],
        baseline_content=None,
        git_diff=diff_text,
        mode_hint="git",
    )


class TestCoverageGuard:
    """Coverage guard: detect truncated clean passes."""

    def test_incomplete_coverage_produces_infra_finding(self):
        """(a) Excerpts cover 1 of 2 files -> INFRA finding."""
        from code_forge.factories import build_l1_provider

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        resp = _stub_llm_response(
            findings_json=[],
            excerpts_json=[
                {
                    "file": "src/a.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "line1\nadded\nline2\nline4",
                },
            ],
        )

        with patch("code_forge.llm_invoke.llm_invoke", return_value=resp):
            provider = build_l1_provider("real", resolved)
            findings, _excerpts, _usage, _duration = provider()

        infra = [f for f in findings if "incomplete-coverage" in f.id]
        assert len(infra) >= 1
        assert infra[0].source == "INFRA"
        assert infra[0].disposition == Disposition.CONFIRMED
        assert "src/b.py" in infra[0].description

    def test_full_coverage_no_infra_finding(self):
        """(b) Excerpts cover all files -> no INFRA finding."""
        from code_forge.factories import build_l1_provider

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        resp = _stub_llm_response(
            findings_json=[],
            excerpts_json=[
                {
                    "file": "src/a.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "line1\nadded\nline2\nline4",
                },
                {
                    "file": "src/b.py",
                    "start_line": 5,
                    "end_line": 8,
                    "content": "line5\nadded2\nline6\nline8",
                },
            ],
        )

        with patch("code_forge.llm_invoke.llm_invoke", return_value=resp):
            provider = build_l1_provider("real", resolved)
            findings, _excerpts, _usage, _duration = provider()

        infra = [f for f in findings if "incomplete-coverage" in f.id]
        assert len(infra) == 0

    def test_guard_skips_when_findings_present(self):
        """(c) findings > 0 -> guard does not fire, even with partial coverage."""
        from code_forge.factories import build_l1_provider

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        resp = _stub_llm_response(
            findings_json=[
                {"file": "src/a.py", "line": 2, "severity": "P1", "description": "bug"},
            ],
            excerpts_json=[
                {
                    "file": "src/a.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "line1\nadded\nline2\nline4",
                },
            ],
        )

        with patch("code_forge.llm_invoke.llm_invoke", return_value=resp):
            provider = build_l1_provider("real", resolved)
            findings, _excerpts, _usage, _duration = provider()

        infra = [f for f in findings if "incomplete-coverage" in f.id]
        assert len(infra) == 0

    def test_excerpt_suffix_match_for_absolute_paths(self):
        """(d) Excerpt uses absolute path, basename ambiguous -> suffix match."""
        from code_forge.factories import build_l1_provider

        # Two changed files share basename "a.py" in different dirs,
        # so basename fallback is ambiguous (2 matches). The excerpts
        # use absolute paths that are suffixes of the changed paths.
        # Only suffix match resolves this correctly.
        diff = (
            "diff --git a/src/a.py b/src/a.py\n"
            "--- a/src/a.py\n"
            "+++ b/src/a.py\n"
            "@@ -1,3 +1,4 @@\n"
            " line1\n"
            "+added\n"
            " line2\n"
            "diff --git a/lib/a.py b/lib/a.py\n"
            "--- a/lib/a.py\n"
            "+++ b/lib/a.py\n"
            "@@ -1,3 +1,4 @@\n"
            " x\n"
            "+y\n"
            " z\n"
        )
        resolved = _make_resolved_with_diff(diff)
        resp = _stub_llm_response(
            findings_json=[],
            excerpts_json=[
                {
                    "file": "/home/user/repo/src/a.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "line1\nadded\nline2\nline4",
                },
                {
                    "file": "/home/user/repo/lib/a.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "x\ny\nz\nw",
                },
            ],
        )

        with patch("code_forge.llm_invoke.llm_invoke", return_value=resp):
            provider = build_l1_provider("real", resolved)
            findings, _excerpts, _usage, _duration = provider()

        infra = [f for f in findings if "incomplete-coverage" in f.id]
        assert len(infra) == 0

    def test_basename_fallback_for_bare_filenames(self):
        """(e) Excerpt in different dir, same basename -> basename fallback."""
        from code_forge.factories import build_l1_provider

        # Changed file is "a/foo.py", excerpt says "b/foo.py".
        # Exact match fails, suffix match fails (neither is a suffix
        # of the other), but basename fallback matches ("foo.py" ==
        # "foo.py" and only one such match exists -> unambiguous).
        diff = (
            "diff --git a/a/foo.py b/a/foo.py\n"
            "--- a/a/foo.py\n"
            "+++ b/a/foo.py\n"
            "@@ -1,3 +1,4 @@\n"
            " line1\n"
            "+added\n"
            " line2\n"
        )
        resolved = _make_resolved_with_diff(diff)
        resp = _stub_llm_response(
            findings_json=[],
            excerpts_json=[
                {
                    "file": "b/foo.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "line1\nadded\nline2\nline4",
                },
            ],
        )

        with patch("code_forge.llm_invoke.llm_invoke", return_value=resp):
            provider = build_l1_provider("real", resolved)
            findings, _excerpts, _usage, _duration = provider()

        infra = [f for f in findings if "incomplete-coverage" in f.id]
        assert len(infra) == 0

    def test_deleted_file_not_in_changed_set(self):
        """(f) Regression: parse_diff_files excludes /dev/null by construction."""
        from code_forge.verify import parse_diff_files

        diff_with_delete = (
            "diff --git a/src/a.py b/src/a.py\n"
            "--- a/src/a.py\n"
            "+++ b/src/a.py\n"
            "@@ -1,3 +1,4 @@\n"
            " line1\n"
            "+added\n"
            " line2\n"
            "diff --git a/src/deleted.py b/src/deleted.py\n"
            "--- a/src/deleted.py\n"
            "+++ /dev/null\n"
            "@@ -1,5 +0,0 @@\n"
            "-removed1\n"
            "-removed2\n"
        )
        result = parse_diff_files(diff_with_delete)
        assert "src/a.py" in result
        assert "/dev/null" not in result
        assert "src/deleted.py" not in result

    def test_bug_injection_guard_removed(self):
        """(g) Monkeypatch proves the guard is the mechanism."""
        from code_forge.factories import build_l1_provider

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        resp = _stub_llm_response(
            findings_json=[],
            excerpts_json=[
                {
                    "file": "src/a.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "line1\nadded\nline2\nline4",
                },
            ],
        )

        # Guard active: INFRA finding produced
        with patch("code_forge.llm_invoke.llm_invoke", return_value=resp):
            provider = build_l1_provider("real", resolved)
            findings, _, _, _ = provider()
        infra = [f for f in findings if "incomplete-coverage" in f.id]
        assert len(infra) >= 1, "guard must produce INFRA finding"

        # Guard bypassed: monkeypatch parse_diff_files to return empty
        # (no changed files -> guard has nothing to check -> no INFRA)
        with (
            patch("code_forge.llm_invoke.llm_invoke", return_value=resp),
            patch(
                "code_forge.verify.parse_diff_files",
                return_value={},
            ),
        ):
            provider2 = build_l1_provider("real", resolved)
            findings2, _, _, _ = provider2()
        infra2 = [f for f in findings2 if "incomplete-coverage" in f.id]
        assert len(infra2) == 0, "with guard bypassed, no INFRA finding expected"


class TestInvokeFailureHandling:
    """LLM invoke failure creates INFRA finding and feeds breaker."""

    def test_invoke_failure_creates_infra(self):
        """LLMInvokeError produces one INFRA finding per failed pass."""
        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import LLMInvokeError

        resolved = _make_resolved("git")

        call_count = [0]

        def _side_effect(*a, **kw):
            call_count[0] += 1
            raise LLMInvokeError("auth failed", retryable=False)

        with patch("code_forge.llm_invoke.llm_invoke", side_effect=_side_effect):
            provider = build_l1_provider("real", resolved)
            findings, _, _, _ = provider()

        infra = [f for f in findings if f.source == "INFRA"]
        assert len(infra) == 3, "each of 3 passes should produce INFRA"
        assert call_count[0] == 3

    def test_retry_config_forwarded_to_llm_invoke(self):
        """max_attempts and initial_delay_s forwarded to llm_invoke."""
        from code_forge.factories import build_l1_provider

        resolved = _make_resolved("git")
        good_resp = _stub_llm_response(
            findings_json=[],
            excerpts_json=[
                {
                    "file": "a.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "line1\nadded\nline2\nline4",
                },
            ],
        )

        with patch("code_forge.llm_invoke.llm_invoke", return_value=good_resp) as mock:
            provider = build_l1_provider(
                "real",
                resolved,
                max_attempts=3,
                initial_delay_s=1.0,
            )
            provider()

        # Each of the 3 passes should forward the retry config
        for call in mock.call_args_list:
            assert call.kwargs.get("max_attempts") == 3
            assert call.kwargs.get("initial_delay_s") == 1.0

    def test_default_retry_config_uses_defaults(self):
        """build_l1_provider with no retry kwargs uses defaults."""
        from code_forge.factories import build_l1_provider

        resolved = _make_resolved("git")
        good_resp = _stub_llm_response(
            findings_json=[],
            excerpts_json=[
                {
                    "file": "a.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "line1\nadded\nline2\nline4",
                },
            ],
        )

        with patch("code_forge.llm_invoke.llm_invoke", return_value=good_resp) as mock:
            provider = build_l1_provider("real", resolved)
            provider()

        for call in mock.call_args_list:
            assert call.kwargs.get("max_attempts") == 5
            assert call.kwargs.get("initial_delay_s") == 2.0

    def test_retry_timeout_forwarded_to_llm_invoke(self):
        from code_forge.factories import build_l1_provider

        resolved = _make_resolved("git")
        good_resp = _stub_llm_response(
            findings_json=[],
            excerpts_json=[
                {
                    "file": "a.py",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "line1\nadded\nline2\nline4",
                },
            ],
        )

        with patch("code_forge.llm_invoke.llm_invoke", return_value=good_resp) as mock:
            provider = build_l1_provider(
                "real",
                resolved,
                retry_timeout=True,
            )
            provider()

        for call in mock.call_args_list:
            assert call.kwargs.get("retry_timeout") is True


class TestParallelL1:
    """Parallel execution: determinism, no-lost-work, failure isolation."""

    _EXCERPTS: ClassVar[list[dict]] = [
        {"file": "src/a.py", "start_line": 1, "end_line": 4, "content": "line1\nadded\nline2\nline4"},
        {"file": "src/b.py", "start_line": 5, "end_line": 8, "content": "line5\nadded2\nline6\nline8"},
    ]

    @staticmethod
    def _api_backend():
        from code_forge.backend import BackendConfig

        return BackendConfig(
            name="test-api", type="api", model="test", format="openai", base_url="http://test"
        )

    def test_cli_backend_stays_serial(self):
        """CLI backend must not enter ThreadPoolExecutor path."""
        from unittest.mock import patch

        from code_forge.backend import BackendConfig
        from code_forge.factories import build_l1_provider

        cli_backend = BackendConfig(
            name="test-cli", type="cli", model="test", format=None, base_url=None
        )

        def mock_invoke(prompt, **kw):
            if "structural code reviewer" in prompt:
                line = 1
            elif "senior engineer" in prompt:
                line = 2
            else:
                line = 3
            return _stub_llm_response(
                [{"file": "src/a.py", "line": line, "severity": "P2", "description": "cli-finding"}],
                self._EXCERPTS,
            )

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        with (
            patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke),
            patch(
                "concurrent.futures.ThreadPoolExecutor",
                side_effect=AssertionError("ThreadPoolExecutor must not be used"),
            ),
        ):
            provider = build_l1_provider("auto", resolved, backend=cli_backend)
            findings, _, _, _ = provider()

        assert len(findings) == 3

    def test_deterministic_fold_order(self):
        """With location-stable fingerprints, each pass at the same
        location produces a distinct fingerprint (keyed by pass_name).
        Dedup only collapses findings from the same pass at the same
        location, not across passes."""
        from unittest.mock import patch

        from code_forge.factories import build_l1_provider

        shared = {"file": "src/a.py", "line": 1, "severity": "P2", "description": "shared issue"}

        def mock_invoke(prompt, **kw):
            if "structural code reviewer" in prompt or "senior engineer" in prompt:
                return _stub_llm_response([shared], self._EXCERPTS)
            return _stub_llm_response(
                [{"file": "src/a.py", "line": 3, "severity": "P3", "description": "unique-adv"}],
                self._EXCERPTS,
            )

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        with patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke):
            provider = build_l1_provider("auto", resolved, backend=self._api_backend())
            findings, _, _, _ = provider()

        # qodo@line1, expert@line1, adversarial@line3 = 3 distinct fps
        assert len(findings) == 3

    def test_no_lost_work(self):
        """Direction 2: all 3 passes' distinct findings present."""
        from unittest.mock import patch

        from code_forge.factories import build_l1_provider

        def mock_invoke(prompt, **kw):
            if "structural code reviewer" in prompt:
                return _stub_llm_response(
                    [{"file": "src/a.py", "line": 1, "severity": "P2", "description": "from-qodo"}],
                    self._EXCERPTS,
                )
            elif "senior engineer" in prompt:
                return _stub_llm_response(
                    [{"file": "src/a.py", "line": 2, "severity": "P1", "description": "from-expert"}],
                    self._EXCERPTS,
                )
            return _stub_llm_response(
                [{"file": "src/a.py", "line": 3, "severity": "P3", "description": "from-adversarial"}],
                self._EXCERPTS,
            )

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        with patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke):
            provider = build_l1_provider("auto", resolved, backend=self._api_backend())
            findings, _, usage, _ = provider()

        assert len(findings) == 3
        descs = {f.description for f in findings}
        assert any("from-qodo" in d for d in descs)
        assert any("from-expert" in d for d in descs)
        assert any("from-adversarial" in d for d in descs)
        assert usage.input_tokens == 30

    def test_api_pass_starts_are_staggered(self):
        """Same-backend L1 passes must not start together.

        Live agnes-cn fired qodo/expert/adversarial at the same timestamp
        and the truncated JSON retry loop stacked on that burst.
        """
        from unittest.mock import patch

        from code_forge.factories import build_l1_provider

        import threading

        events = {}
        event_lock = threading.Lock()

        def record(event):
            with event_lock:
                events.setdefault(threading.get_ident(), []).append(event)

        def mock_sleep(seconds):
            record(("sleep", seconds))

        def mock_invoke(prompt, **kw):
            if "structural code reviewer" in prompt:
                line = 1
            elif "senior engineer" in prompt:
                line = 2
            else:
                line = 3
            record(("invoke", line))
            return _stub_llm_response(
                [{"file": "src/a.py", "line": line, "severity": "P2", "description": "staggered"}],
                self._EXCERPTS,
            )

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        with (
            patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke),
            patch("code_forge.factories.time.sleep", side_effect=mock_sleep),
        ):
            provider = build_l1_provider(
                "auto", resolved, backend=self._api_backend(), pass_stagger_s=10.0
            )
            findings, _, _, _ = provider()

        assert len(findings) == 3
        # Worker arrival order is not a scheduling contract. Each pass must
        # receive its own delay before invocation, even if a worker is reused.
        delays_by_pass = {}
        for thread_events in events.values():
            pending = []
            for kind, value in thread_events:
                if kind == "sleep":
                    pending.append(value)
                else:
                    assert value not in delays_by_pass, "pass invoked more than once"
                    delays_by_pass[value] = tuple(pending)
                    pending.clear()
            assert pending == [], "delay happened after the final invocation"
        assert delays_by_pass == {1: (), 2: (10.0,), 3: (20.0,)}

    def test_failure_isolation_api(self):
        """Direction 3: one pass fails, other two still produce findings."""
        from unittest.mock import MagicMock, patch

        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import LLMInvokeError

        def mock_invoke(prompt, **kw):
            if "senior engineer" in prompt:
                raise LLMInvokeError("expert timeout", is_timeout=True)
            if "structural code reviewer" in prompt:
                return _stub_llm_response(
                    [{"file": "src/a.py", "line": 1, "severity": "P2", "description": "qodo-finding"}],
                    self._EXCERPTS,
                )
            return _stub_llm_response(
                [{"file": "src/a.py", "line": 3, "severity": "P2", "description": "adv-finding"}],
                self._EXCERPTS,
            )

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        breaker = MagicMock()

        with patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke):
            provider = build_l1_provider("auto", resolved, backend=self._api_backend(), breaker=breaker)
            findings, _, _, _ = provider()

        infra = [f for f in findings if f.source == "INFRA"]
        assert len(infra) == 1
        assert "expert" in infra[0].id
        l1 = [f for f in findings if f.source == "L1"]
        assert len(l1) == 2
        breaker.record_timeout.assert_called_once()

    def test_unexpected_exception_isolation_api(self):
        """Non-LLM exception in one pass does not lose other passes."""
        from unittest.mock import MagicMock, patch

        from code_forge.factories import build_l1_provider

        def mock_invoke(prompt, **kw):
            if "senior engineer" in prompt:
                raise RuntimeError("unexpected crash")
            if "structural code reviewer" in prompt:
                return _stub_llm_response(
                    [{"file": "src/a.py", "line": 1, "severity": "P2", "description": "qodo-finding"}],
                    self._EXCERPTS,
                )
            return _stub_llm_response(
                [{"file": "src/a.py", "line": 3, "severity": "P2", "description": "adv-finding"}],
                self._EXCERPTS,
            )

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        breaker = MagicMock()

        with patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke):
            provider = build_l1_provider("auto", resolved, backend=self._api_backend(), breaker=breaker)
            findings, _, _, _ = provider()

        infra = [f for f in findings if f.source == "INFRA"]
        assert len(infra) == 1
        assert "expert" in infra[0].id
        assert "RuntimeError" in infra[0].description
        l1 = [f for f in findings if f.source == "L1"]
        assert len(l1) == 2
        breaker.record_other_error.assert_called_once()

    def test_grouped_concurrent_pass_failure_isolation_api(self):
        """Grouped concurrent pass failures become INFRA without aborting peers."""
        from unittest.mock import MagicMock, patch

        from code_forge.factories import _CONCURRENT_GROUP_DISPATCH, build_l1_provider
        from code_forge.llm_invoke import LLMInvokeError

        def mock_invoke(prompt, **kw):
            if "senior engineer" in prompt:
                raise LLMInvokeError("expert timeout", is_timeout=True)
            if "structural code reviewer" in prompt:
                return _stub_llm_response(
                    [{"file": "src/a.py", "line": 1, "severity": "P2", "description": "qodo-finding"}],
                    self._EXCERPTS,
                )
            return _stub_llm_response(
                [{"file": "src/a.py", "line": 3, "severity": "P2", "description": "adv-finding"}],
                self._EXCERPTS,
            )

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        breaker = MagicMock()
        token = _CONCURRENT_GROUP_DISPATCH.set(True)
        try:
            with patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke):
                provider = build_l1_provider(
                    "auto", resolved, backend=self._api_backend(), breaker=breaker
                )
                findings, _, _, _ = provider()
        finally:
            _CONCURRENT_GROUP_DISPATCH.reset(token)

        infra = [f for f in findings if f.source == "INFRA"]
        assert len(infra) == 1
        assert "expert" in infra[0].id
        l1 = [f for f in findings if f.source == "L1"]
        assert len(l1) == 2
        breaker.record_timeout.assert_called_once()

    def test_grouped_concurrent_base_exception_waits_for_peers(self):
        """A non-Exception pass failure is re-raised only after peers finish."""
        import threading
        import time
        from unittest.mock import MagicMock, patch

        from code_forge.factories import _CONCURRENT_GROUP_DISPATCH, build_l1_provider

        peer_done = threading.Event()

        def mock_invoke(prompt, **kw):
            if "senior engineer" in prompt:
                raise KeyboardInterrupt("stop")
            time.sleep(0.05)
            peer_done.set()
            return _stub_llm_response([], self._EXCERPTS)

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        breaker = MagicMock()
        token = _CONCURRENT_GROUP_DISPATCH.set(True)
        try:
            with patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke):
                provider = build_l1_provider(
                    "auto", resolved, backend=self._api_backend(), breaker=breaker
                )
                with pytest.raises(KeyboardInterrupt):
                    provider()
        finally:
            _CONCURRENT_GROUP_DISPATCH.reset(token)
        assert peer_done.is_set()

    @pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
    def test_grouped_concurrent_thread_start_failure(self, error_type):
        """A pass thread that cannot start is reported without leaking peers."""
        import threading
        from unittest.mock import MagicMock, patch

        from code_forge.factories import _CONCURRENT_GROUP_DISPATCH, build_l1_provider

        def mock_invoke(prompt, **kw):
            return _stub_llm_response([], self._EXCERPTS)

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        breaker = MagicMock()
        original_start = threading.Thread.start
        calls = {"n": 0}

        def start(thread):
            calls["n"] += 1
            if calls["n"] == 2:
                raise error_type("cannot start thread")
            return original_start(thread)

        token = _CONCURRENT_GROUP_DISPATCH.set(True)
        try:
            with (
                patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke),
                patch("code_forge.factories.threading.Thread.start", start),
            ):
                provider = build_l1_provider(
                    "auto", resolved, backend=self._api_backend(), breaker=breaker
                )
                if error_type is KeyboardInterrupt:
                    with pytest.raises(KeyboardInterrupt):
                        provider()
                else:
                    findings, _, _, _ = provider()
        finally:
            _CONCURRENT_GROUP_DISPATCH.reset(token)
        if error_type is RuntimeError:
            infra = [f for f in findings if f.source == "INFRA"]
            assert len(infra) == 1
            assert "RuntimeError" in infra[0].description
            assert calls["n"] == 3
        else:
            assert calls["n"] == 2
        assert not [t for t in threading.enumerate() if t.name.startswith("forge-c1-pass")]

    def test_unexpected_exception_isolation_cli(self):
        """Serial CLI path: one pass crashing leaves the other passes."""
        from unittest.mock import MagicMock, patch

        from code_forge.backend import BackendConfig
        from code_forge.factories import build_l1_provider

        cli_backend = BackendConfig(
            name="test-cli", type="cli", model="test", format=None, base_url=None
        )

        def mock_invoke(prompt, **kw):
            if "senior engineer" in prompt:
                raise RuntimeError("unexpected crash")
            if "structural code reviewer" in prompt:
                line = 1
            else:
                line = 3
            return _stub_llm_response(
                [{"file": "src/a.py", "line": line, "severity": "P2", "description": "cli-finding"}],
                self._EXCERPTS,
            )

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        breaker = MagicMock()

        with patch("code_forge.llm_invoke.llm_invoke", side_effect=mock_invoke):
            provider = build_l1_provider("auto", resolved, backend=cli_backend, breaker=breaker)
            findings, _, _, _ = provider()

        infra = [f for f in findings if f.source == "INFRA"]
        assert len(infra) == 1
        assert "expert" in infra[0].id
        assert "RuntimeError" in infra[0].description
        l1 = [f for f in findings if f.source == "L1"]
        assert len(l1) == 2


def _serial_pass_result():
    """One valid L1 pass response, for tests that count passes rather than read them.

    The per-pass duration and usage come from `_stub_llm_response`; the summed-duration
    assertion in the serial test rests on that shared default, so it is not restated here.
    """
    return _stub_llm_response(
        [],
        [
            {
                "file": "src/a.py",
                "start_line": 1,
                "end_line": 4,
                "content": "line1\nadded\nline2\nline4",
            },
        ],
    )


class TestDurationWallClock:
    """38.1-6: parallel paths report wall-clock, not sum of durations."""

    def test_parallel_duration_is_wall_clock(self):
        """ThreadPoolExecutor path: duration is wall-clock, not sum."""
        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import LLMResult
        from code_forge.llm_invoke import Usage as LLMUsage

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        backend = SimpleNamespace(type="api", name="test")

        good_resp = LLMResult(
            content=_stub_llm_response(
                [],
                [
                    {
                        "file": "src/a.py",
                        "start_line": 1,
                        "end_line": 4,
                        "content": "line1\nadded\nline2\nline4",
                    },
                ],
            ).content,
            usage=LLMUsage(input_tokens=10, output_tokens=10),
            duration_s=0.1,
        )

        # Mock time.monotonic: two calls per parallel path
        # (_t0 and _parallel_wall). Returns 100.0 then 100.05,
        # so _parallel_wall = 0.05.
        clock = iter([100.0, 100.05])
        with (
            patch("code_forge.llm_invoke.llm_invoke", return_value=good_resp),
            patch("code_forge.factories.time.monotonic", side_effect=clock),
            patch("code_forge.factories.progress.emit"),
        ):
            provider = build_l1_provider("real", resolved, backend=backend)
            _, _, _, duration = provider()

        # Wall-clock override: 0.05s, NOT 0.3s (sum of 3x0.1s).
        assert duration == pytest.approx(0.05, abs=0.001), (
            f"parallel duration should be wall-clock; got {duration:.3f}"
        )

    def test_serial_duration_is_sum(self):
        """CLI backend (serial): duration is sum of individual passes."""
        import time as _time

        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import LLMResult
        from code_forge.llm_invoke import Usage as LLMUsage

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        backend = SimpleNamespace(type="cli", name="cli")

        def _slow_invoke(*a, **kw):
            _time.sleep(0.1)
            return LLMResult(
                content=_stub_llm_response(
                    [],
                    [
                        {
                            "file": "src/a.py",
                            "start_line": 1,
                            "end_line": 4,
                            "content": "line1\nadded\nline2\nline4",
                        },
                    ],
                ).content,
                usage=LLMUsage(input_tokens=10, output_tokens=10),
                duration_s=0.1,
            )

        with patch("code_forge.llm_invoke.llm_invoke", side_effect=_slow_invoke):
            provider = build_l1_provider("real", resolved, backend=backend)
            _, _, _, duration = provider()

        # 3 passes * 0.1s = ~0.3s sum
        assert duration > 0.28, f"serial duration should be sum; got {duration:.3f}"

    def test_serial_switch_parse_is_opt_in(self, monkeypatch):
        """Only explicit truthy spellings switch the passes to serial."""
        from code_forge.factories import _serial_passes_requested

        for value in ("1", "true", "TRUE", " yes ", "On\n"):
            monkeypatch.setenv("FORGE_L1_SERIAL", value)
            assert _serial_passes_requested() is True, value
        for value in ("", "0", "2", "no", "garbage", "  "):
            monkeypatch.setenv("FORGE_L1_SERIAL", value)
            assert _serial_passes_requested() is False, value
        monkeypatch.delenv("FORGE_L1_SERIAL")
        assert _serial_passes_requested() is False

    def test_api_backend_asked_for_serial_passes_keeps_its_duration(self, monkeypatch):
        """An API backend told to run one pass at a time keeps every pass on the
        calling thread, and reports their sum rather than the parallel wall."""
        import threading

        from code_forge.factories import build_l1_provider

        monkeypatch.setenv("FORGE_L1_SERIAL", "1")
        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        backend = SimpleNamespace(type="api", name="api")
        # Which thread runs the pass is the dispatch decision itself: a pool
        # hands them to workers, a serial loop keeps them here. That holds for
        # any pass duration, any stagger and any load, so nothing here has to
        # guess from elapsed time.
        caller = threading.get_ident()
        threads = []
        guard = threading.Lock()

        def _invoke(*a, **kw):
            with guard:
                threads.append(threading.get_ident())
            return _serial_pass_result()

        with patch("code_forge.llm_invoke.llm_invoke", side_effect=_invoke):
            provider = build_l1_provider("real", resolved, backend=backend)
            _, _, _, duration = provider()

        assert set(threads) == {caller}, f"passes left the calling thread: {sorted(set(threads))}"
        assert duration > 0.28, f"serial duration should be the sum; got {duration:.3f}"

    def test_serial_passes_never_pay_the_stagger(self, monkeypatch):
        """Serial dispatch has nothing to stagger, so it must not sleep at all."""
        import time as _time

        from code_forge.factories import build_l1_provider

        monkeypatch.setenv("FORGE_L1_SERIAL", "1")
        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        backend = SimpleNamespace(type="api", name="api")
        slept = []

        calls = []

        def _invoke(*a, **kw):
            calls.append(1)
            return _serial_pass_result()

        # Replace the module's clock rather than the global one, so only the
        # dispatch's own sleeps are recorded.
        fake_time = SimpleNamespace(sleep=slept.append, monotonic=_time.monotonic)
        with patch("code_forge.factories.time", fake_time):
            with patch("code_forge.llm_invoke.llm_invoke", side_effect=_invoke):
                provider = build_l1_provider("real", resolved, backend=backend, pass_stagger_s=10.0)
                provider()

        assert len(calls) == 3, f"expected three passes, ran {len(calls)}"
        assert slept == [], f"serial passes slept before starting: {slept}"

    def test_failed_pass_duration_counted(self):
        """LLMInvokeError duration_s is accumulated (serial path)."""
        from code_forge.factories import build_l1_provider
        from code_forge.llm_invoke import (
            LLMInvokeError,
            LLMResult,
        )
        from code_forge.llm_invoke import (
            Usage as LLMUsage,
        )

        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        backend = SimpleNamespace(type="cli", name="cli")

        call_count = [0]

        def _first_fails(*a, **kw):
            call_count[0] += 1
            if call_count[0] == 1:
                raise LLMInvokeError(
                    "timeout",
                    is_timeout=True,
                    retryable=False,
                    duration_s=0.15,
                )
            return LLMResult(
                content=_stub_llm_response(
                    [],
                    [
                        {
                            "file": "src/a.py",
                            "start_line": 1,
                            "end_line": 4,
                            "content": "line1\nadded\nline2\nline4",
                        },
                    ],
                ).content,
                usage=LLMUsage(input_tokens=10, output_tokens=10),
                duration_s=0.1,
            )

        with patch("code_forge.llm_invoke.llm_invoke", side_effect=_first_fails):
            provider = build_l1_provider("real", resolved, backend=backend)
            _, _, _, duration = provider()

        # Failed pass contributes 0.15s, successful passes 0.1s each
        # (2 passes). Total = 0.15 + 0.1 + 0.1 = 0.35s.
        # Without the accumulation line, total = 0.2s (only successes).
        assert duration >= 0.30, f"failed pass duration should be counted; got {duration:.3f}"


class TestPassTokenLine:
    """The per-pass progress line must carry the cached count.

    A caching backend reports input_tokens as the uncached delta only;
    without the cached count on the line, a full cache hit (input ~30)
    reads as a near-empty prompt in the log.
    """

    def test_cached_present_when_positive(self):
        from code_forge.factories import _pass_token_line
        from code_forge.llm_invoke import Usage

        line = _pass_token_line("mimo-pro", "qodo", Usage(31, 16, 6720))
        assert line == "[mimo-pro:qodo] 31 in / 16 out tokens (6720 cached)\n"

    def test_cached_absent_when_zero(self):
        from code_forge.factories import _pass_token_line
        from code_forge.llm_invoke import Usage

        line = _pass_token_line("deepseek", "expert", Usage(16974, 8605, 0))
        assert line == "[deepseek:expert] 16974 in / 8605 out tokens\n"


ROLE_NAMES = (
    "structural code reviewer: correctness and logic errors",
    "senior engineer: SOLID, architecture, security",
    "adversarial QE: assume bugs exist",
)


class TestSharedPromptPrefix:
    """The three passes must share a byte-identical leading prefix.

    Each pass differs from its siblings by one role sentence out of a prompt
    that is otherwise identical -- measured at 99.98 percent shared bytes on a
    real 14-file diff. Backends cache on a common leading prefix, so putting
    the role sentence first breaks the cache at character zero and every pass
    pays full price for the same tokens.

    These tests pin the ordering property, not the wording: they read the
    prompts the provider actually builds and compare them to each other.
    """

    @staticmethod
    def _captured_prompts(resolved, **kwargs):
        """Run the provider against a stubbed backend, return the prompts."""
        from code_forge.factories import build_l1_provider

        seen = []

        def _capture(prompt, *a, **kw):
            seen.append(prompt)
            return _stub_llm_response(findings_json=[], excerpts_json=[])

        with patch("code_forge.llm_invoke.llm_invoke", side_effect=_capture):
            provider = build_l1_provider("real", resolved, **kwargs)
            provider()
        return seen

    @pytest.mark.parametrize("review_lenses", [False, True])
    def test_passes_share_a_leading_prefix(self, review_lenses):
        """The common prefix must cover nearly the whole prompt."""
        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        prompts = self._captured_prompts(
            resolved,
            post_image="## src/a.py\nline1\nadded\nline2\n" * 40,
            conventions_digest="snake_case for functions\n" * 10,
            review_lenses=review_lenses,
        )
        assert len(prompts) == 3

        common = os.path.commonprefix(prompts)
        shortest = min(len(p) for p in prompts)
        # The role sentences are the only intended difference, so the shared
        # prefix should be nearly everything. A prefix under half the prompt
        # means something non-shared was emitted early.
        assert len(common) > shortest * 0.9, (
            "shared prefix is %d chars of a %d char prompt; the passes are "
            "diverging early and no backend can cache across them" % (len(common), shortest)
        )

    @pytest.mark.parametrize("review_lenses", [False, True])
    def test_role_sentence_is_not_at_the_start(self, review_lenses):
        """Nothing pass-specific may be emitted before the shared body."""
        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        prompts = self._captured_prompts(resolved, review_lenses=review_lenses)

        common = os.path.commonprefix(prompts)
        # The role NAMES are what differ; each must fall past the shared
        # prefix. ("You are a " itself is common to all three and may sit
        # inside the prefix -- only the role that follows it is per-pass.)
        for prompt, role in zip(prompts, ROLE_NAMES, strict=True):
            assert role not in common, f"role {role!r} appears in the shared prefix"
            assert role in prompt[len(common) :], f"role {role!r} is not in this pass's divergent tail"
        tails = [p[len(common) :] for p in prompts]
        assert all(t.strip() for t in tails), "a pass has an empty tail"
        assert len(set(tails)) == 3, "the three tails are not distinct"

    @pytest.mark.parametrize("review_lenses", [False, True])
    def test_diff_body_is_inside_the_shared_prefix(self, review_lenses):
        """The expensive part -- the diff -- must be shared, not repeated late."""
        resolved = _make_resolved_with_diff(_TWO_FILE_DIFF)
        prompts = self._captured_prompts(resolved, review_lenses=review_lenses)

        common = os.path.commonprefix(prompts)
        assert "src/a.py" in common, (
            "the diff body falls outside the shared prefix, so each pass re-sends it uncached"
        )
        if review_lenses:
            from code_forge.lenses import LENS_BLOCK

            assert LENS_BLOCK in common, "the lens block must sit in the shared prefix"


class TestSplitContextInPrompt:
    """build_l1_provider carries a split-context block for grouped review."""

    def test_split_context_lands_in_shared_body(self):
        from code_forge.factories import build_l1_provider

        seen = []

        def _capture(prompt, *a, **kw):
            seen.append(prompt)
            return _stub_llm_response(
                findings_json=[],
                excerpts_json=[
                    {
                        "file": "src/a.py",
                        "start_line": 1,
                        "end_line": 4,
                        "content": "line1\nadded\nline2\nline4",
                    },
                ],
            )

        resolved = _make_resolved_with_diff(_ONE_FILE_DIFF)
        with patch("code_forge.llm_invoke.llm_invoke", side_effect=_capture):
            build_l1_provider(
                "real",
                resolved,
                split_context="cli.py (integration) uses RulepackRunner",
            )()
        assert seen
        for prompt in seen:
            assert "## Split Review Context" in prompt
            assert "cli.py (integration) uses RulepackRunner" in prompt

    def test_empty_split_context_adds_nothing(self):
        from code_forge.factories import build_l1_provider

        seen = []

        def _capture(prompt, *a, **kw):
            seen.append(prompt)
            return _stub_llm_response(
                findings_json=[],
                excerpts_json=[
                    {
                        "file": "src/a.py",
                        "start_line": 1,
                        "end_line": 4,
                        "content": "line1\nadded\nline2\nline4",
                    },
                ],
            )

        resolved = _make_resolved_with_diff(_ONE_FILE_DIFF)
        with patch("code_forge.llm_invoke.llm_invoke", side_effect=_capture):
            build_l1_provider("real", resolved)()
        assert seen
        for prompt in seen:
            assert "## Split Review Context" not in prompt


class TestGroupedL1Provider:
    """The composite provider fans one review out over group providers.

    machine.py must not change: the composite returns one merged result, so
    cycle semantics are untouched. Groups run sequentially -- CLI backends
    share a module-global _active_proc and parallel groups would corrupt it.
    """

    @staticmethod
    def _spec(name, diff_text, split_context=""):
        return {
            "name": name,
            "resolved": _make_resolved_with_diff(diff_text),
            "post_image": "",
            "conventions_digest": "",
            "split_context": split_context,
        }

    def _run(self, specs, reply_per_call):
        from code_forge.factories import build_grouped_l1_provider

        prompts = []

        def _capture(prompt, *a, **kw):
            prompts.append(prompt)
            return reply_per_call(len(prompts) - 1)

        with patch("code_forge.llm_invoke.llm_invoke", side_effect=_capture):
            provider = build_grouped_l1_provider("real", specs)
            result = provider()
        return result, prompts

    _B_ONLY_DIFF = (
        "diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n@@ -1 +1,2 @@\n keep\n+new\n"
    )

    def test_each_group_gets_three_passes_with_its_own_diff(self):
        def reply(i):
            return _stub_llm_response(
                findings_json=[
                    {
                        "file": "src/a.py",
                        "line": 2,
                        "description": "finding-%d" % i,
                        "severity": "P3",
                    }
                ],
                excerpts_json=[],
            )

        specs = [
            self._spec("engine:a.py", _ONE_FILE_DIFF, "ctx-A"),
            self._spec("covered:b.py", self._B_ONLY_DIFF, "ctx-B"),
        ]
        (findings, _ex, _usage, _dur), prompts = self._run(specs, reply)
        assert len(prompts) == 6, "2 groups x 3 passes"
        a_prompts = [p for p in prompts[:3]]
        b_prompts = [p for p in prompts[3:]]
        assert all("ctx-A" in p and "ctx-B" not in p for p in a_prompts)
        assert all("ctx-B" in p and "ctx-A" not in p for p in b_prompts)
        # group A's diff section never leaks into group B's prompt
        assert all("src/a.py" in p for p in a_prompts)
        assert all("src/a.py" not in p for p in b_prompts)
        assert len(findings) == 3  # dedup across groups, one per pass

    def test_identical_finding_across_groups_dedupes(self):
        same = [
            {
                "file": "src/a.py",
                "line": 2,
                "description": "same defect seen twice",
                "severity": "P2",
            }
        ]

        def reply(i):
            return _stub_llm_response(findings_json=same, excerpts_json=[])

        specs = [
            self._spec("g1", _ONE_FILE_DIFF),
            self._spec("g2", _ONE_FILE_DIFF),
        ]
        (findings, _ex, _u, _d), _ = self._run(specs, reply)
        # With location-stable fps, each pass at the same location gets
        # its own fp. Across 2 groups, same pass/location dedupes, so
        # 3 matches (one per pass) survive.
        matches = [f for f in findings if "same defect seen twice" in f.description]
        assert len(matches) == 3, "one per pass after cross-group dedup"

    def test_usage_sums_across_groups(self):
        def reply(i):
            return _stub_llm_response(
                findings_json=[
                    {
                        "file": "src/a.py",
                        "line": 2,
                        "description": "f%d" % i,
                        "severity": "P3",
                    }
                ],
                excerpts_json=[],
            )

        specs = [self._spec("g1", _ONE_FILE_DIFF), self._spec("g2", _TWO_FILE_DIFF)]
        (_f, _e, usage, _d), _ = self._run(specs, reply)
        # _stub_llm_response returns Usage(10, 10) per call, 6 calls total
        assert usage.input_tokens == 60
        assert usage.output_tokens == 60


# ---------------------------------------------------------------------------
# C3 v3 (fix4): per-pass reviewer response count on _L1Call (rule 2a/2g).
# ---------------------------------------------------------------------------

_C3_DIFF = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1,2 +1,3 @@\n line1\n+added\n line2\n"
_C3_EXCERPTS = [{"file": "src/a.py", "start_line": 1, "end_line": 3, "content": "line1\nadded\nline2"}]


def _c3_role(prompt):
    if "senior engineer" in prompt:
        return "expert"
    if "adversarial QE" in prompt:
        return "adversarial"
    return "qodo"


def _c3_provider_call(replies):
    """Real build_l1_provider; only llm_invoke is faked, dispatched by role."""
    from code_forge.factories import build_l1_provider

    def invoke(prompt, *a, **kw):
        reply = replies[_c3_role(prompt)]
        if isinstance(reply, Exception):
            raise reply
        return reply

    with patch("code_forge.llm_invoke.llm_invoke", side_effect=invoke):
        provider = build_l1_provider("real", _make_resolved_with_diff(_C3_DIFF), max_attempts=1)
        findings = provider()[0]
    return provider, findings


def test_c3v2_provider_counts_every_outcome():
    """T7: accepted, schema-fail dict and non-JSON each count 1; an invoke
    exception that yields no response is absent."""
    from code_forge.llm_invoke import InvalidJSONResponseError, LLMInvokeError, LLMResult
    from code_forge.llm_invoke import Usage as LLMUsage

    schema_dict = LLMResult(
        content=json.dumps({"findings": "not a list", "code_excerpts": _C3_EXCERPTS}),
        usage=LLMUsage(input_tokens=1, output_tokens=1),
        duration_s=0.0,
    )
    non_json = InvalidJSONResponseError(
        "constructed final JSON rejection",
        raw_response="constructed non-JSON response",
        kind="no_json",
        exit_code=0,
        retryable=False,
    )
    provider, findings = _c3_provider_call(
        {
            "qodo": _stub_llm_response([], _C3_EXCERPTS),
            "expert": schema_dict,
            "adversarial": non_json,
        }
    )
    fps = {f.fingerprint for f in findings}
    assert "schema-fail-expert" in fps and "schema-fail-qodo" not in fps
    assert provider.acquisition_failures  # non-JSON still trips m:1815
    assert provider.reviewer_responses == {"qodo": 1, "expert": 1, "adversarial": 1}

    provider, findings = _c3_provider_call(
        {
            "qodo": _stub_llm_response([], _C3_EXCERPTS),
            "expert": _stub_llm_response([], _C3_EXCERPTS),
            "adversarial": LLMInvokeError("constructed timeout", is_timeout=True, retryable=False),
        }
    )
    assert any("invoke-fail" in f.fingerprint for f in findings)
    assert provider.reviewer_responses == {"qodo": 1, "expert": 1}


def test_c3v2_counter_reset_per_invocation():
    """T9: each __call__ starts from None; two calls give 1, not 2."""
    from code_forge.factories import build_l1_provider

    resp = _stub_llm_response([], _C3_EXCERPTS)
    with patch("code_forge.llm_invoke.llm_invoke", return_value=resp):
        provider = build_l1_provider("real", _make_resolved_with_diff(_C3_DIFF), max_attempts=1)
        assert provider.reviewer_responses is None
        provider()
        assert provider.reviewer_responses == {"qodo": 1, "expert": 1, "adversarial": 1}
        provider()
        assert provider.reviewer_responses == {"qodo": 1, "expert": 1, "adversarial": 1}


def test_c3v2_recorder_ignores_unknown_pass_names():
    from code_forge.factories import _L1Call

    call = _L1Call(lambda c: (c.record_reviewer_response("l2"), c.record_reviewer_response("qodo")))
    call()
    assert call.reviewer_responses == {"qodo": 1}
    call = _L1Call(lambda c: c.record_reviewer_response("nope"))
    call()
    assert call.reviewer_responses is None


def test_c3v2_composite_reports_none(monkeypatch):
    """T5: the real build_grouped_l1_provider; each child records through
    record_reviewer_response, and the composite's own count stays None."""
    import code_forge.factories as factories
    from code_forge.factories import _L1Call, build_grouped_l1_provider
    from code_forge.llm_invoke import Usage as LLMUsage

    children = []

    def child_factory(engine, resolved, **kwargs):
        def body(call):
            call.pass_usage = []
            call.attempted_excerpts = [{"findings": "not a list", "pass_name": "expert"}]
            call.record_reviewer_response("expert")
            return ([], [], LLMUsage(), 0.0)

        child = _L1Call(body)
        children.append(child)
        return child

    monkeypatch.setattr(factories, "build_l1_provider", child_factory)
    specs = [
        {
            "name": name,
            "resolved": _make_resolved_with_diff(_C3_DIFF),
            "post_image": "",
            "conventions_digest": "",
            "split_context": "",
        }
        for name in ("g1", "g2")
    ]
    composite = build_grouped_l1_provider("auto", specs)
    assert type(composite) is _L1Call and len(children) == 2
    composite()
    assert [child.reviewer_responses for child in children] == [{"expert": 1}, {"expert": 1}]
    assert composite.reviewer_responses is None
    # G=1: one child counted 1, the composite still reports None.
    children.clear()
    single = build_grouped_l1_provider("auto", specs[:1])
    single()
    assert [child.reviewer_responses for child in children] == [{"expert": 1}]
    assert single.reviewer_responses is None


def test_excerpt_rejection_accessors_are_read_only_views_of_the_invocation():
    """The public accessors return the stored token and tuple by identity, and cannot be set."""
    from code_forge.factories import _L1Call
    from code_forge.reviewer_json import ExcerptEvidenceError

    attempt = {"pass_name": "expert", "findings": [], "code_excerpts": []}
    seen = {}

    def body(call):
        seen["token"] = call.excerpt_invocation
        assert call.excerpt_rejections == ()
        call.record_excerpt_rejection(
            ExcerptEvidenceError("constructed"), "expert", attempt, diff_text="diff"
        )
        call.record_excerpt_rejection(ValueError("untyped"), "expert", attempt, diff_text="diff")
        return ()

    call = _L1Call(body)
    call()
    assert call.excerpt_invocation is seen["token"] is call._excerpt_invocation
    assert call.excerpt_rejections is call._excerpt_rejections
    (rejection,) = call.excerpt_rejections
    assert rejection.owner_token is seen["token"]
    assert rejection.pass_name == "expert" and rejection.original is attempt
    for name in ("excerpt_invocation", "excerpt_rejections"):
        with pytest.raises(AttributeError):
            setattr(call, name, None)
    first = seen["token"]
    call()
    assert call.excerpt_invocation is seen["token"] is not first
    assert call.excerpt_rejections[0].owner_token is seen["token"]


def test_parallel_l1_passes_inherit_contextvars(monkeypatch):
    import contextvars
    import threading

    from code_forge.backend import BackendConfig
    from code_forge.factories import build_l1_provider
    from code_forge.llm_invoke import LLMResult, Usage

    marker = contextvars.ContextVar("forge-l1-context-marker", default=None)
    seen = []
    threads = []

    def fake_llm_invoke(prompt, **kwargs):
        seen.append(marker.get())
        threads.append(threading.current_thread())
        return LLMResult(
            content={"findings": [], "code_excerpts": []},
            usage=Usage(),
            duration_s=0.1,
        )

    monkeypatch.setattr("code_forge.factories._serial_passes_requested", lambda: False)
    monkeypatch.setattr("code_forge.llm_invoke.llm_invoke", fake_llm_invoke)
    backend = BackendConfig(
        name="test-api", type="api", model="test", format="openai", base_url="http://test"
    )
    token = marker.set("propagated")
    try:
        provider = build_l1_provider(
            "auto",
            _make_resolved("git"),
            backend=backend,
            max_attempts=1,
        )
        provider()
    finally:
        marker.reset(token)
    assert len(seen) == 3 and all(value == "propagated" for value in seen)
    assert any(thread is not threading.main_thread() for thread in threads)


def test_parallel_l1_binding_branch_inherits_contextvars(monkeypatch):
    import contextvars
    import threading

    from code_forge.backend import BackendConfig
    from code_forge.factories import build_l1_provider
    from code_forge.llm_invoke import LLMResult, Usage
    from code_forge.review_send_admission import (
        ReviewSendLimits,
        capture_admission,
        review_send_admission,
    )

    marker = contextvars.ContextVar("forge-l1-binding-context-marker", default=None)
    seen = []
    threads = []
    bindings = []

    def fake_llm_invoke(prompt, **kwargs):
        seen.append(marker.get())
        threads.append(threading.current_thread())
        bindings.append(capture_admission())
        return LLMResult(
            content={"findings": [], "code_excerpts": []},
            usage=Usage(),
            duration_s=0.1,
        )

    monkeypatch.setattr("code_forge.factories._serial_passes_requested", lambda: False)
    monkeypatch.setattr("code_forge.llm_invoke.llm_invoke", fake_llm_invoke)
    backend = BackendConfig(
        name="test-api", type="api", model="test", format="openai", base_url="http://test"
    )
    limits = ReviewSendLimits(
        max_inflight=3,
        max_sends=3,
        max_output_tokens=1000,
        max_request_bytes=1000,
        deadline_s=30,
    )
    token = marker.set("propagated")
    try:
        with review_send_admission(limits) as controller:
            provider = build_l1_provider(
                "auto",
                _make_resolved("git"),
                backend=backend,
                max_attempts=1,
            )
            provider()
    finally:
        marker.reset(token)
    assert len(seen) == 3 and all(value == "propagated" for value in seen)
    assert len(threads) == 3 and all(thread is not threading.main_thread() for thread in threads)
    assert all(binding is not None for binding in bindings)
    assert all(binding.controller is controller for binding in bindings)
