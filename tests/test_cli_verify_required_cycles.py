# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""CLI tests for the verify subcommand's --required-cycles flag.

The floor itself lives in run_verify and is tested there. What the CLI
owes is narrower: reject a value that is not a cycle count at all, hand
the rest through untouched, and tell a user who asked for less than the
repo demands that they are not getting it.

Patching targets are `code_forge.verify.*` rather than
`code_forge.cli.*` because the verify branch imports those names into
local scope on each call, so rebinding them on the cli module would have
no effect.
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from code_forge.cli import _build_parser, main
from code_forge.errors import UnreadableGateError
from code_forge.exit_codes import EXIT_CLI_ERROR, EXIT_FAIL, EXIT_PASS
from code_forge.receipt import write_receipts
from code_forge.source import compute_source_hash
from code_forge.verify import VerifyResult


def _run_verify_cli(monkeypatch, argv, gate_floor):
    """Invoke `code-forge verify [argv]` with git-diff and verify mocked out.

    gate_floor is what read_required_cycles returns, or an exception
    instance to raise. Returns (exit_code, run_verify_mock).
    """
    fake_diff = MagicMock(returncode=0, stdout="", stderr="")
    fake_result = VerifyResult(True, "ok", 3, 3)
    if isinstance(gate_floor, Exception):
        floor_patch = patch(
            "code_forge.verify.read_required_cycles",
            side_effect=gate_floor,
        )
    else:
        floor_patch = patch(
            "code_forge.verify.read_required_cycles",
            return_value=gate_floor,
        )
    with (
        patch("subprocess.run", return_value=fake_diff),
        floor_patch,
        patch(
            "code_forge.verify.run_verify",
            return_value=fake_result,
        ) as mock_run_verify,
    ):
        monkeypatch.setattr(sys, "argv", ["code-forge", "verify"] + argv)
        exit_code = main()
    return exit_code, mock_run_verify


class TestRequiredCyclesFlagParsing:
    def test_real_index_receipt_is_not_rejected_for_unstaged_edits(self, tmp_path, monkeypatch):
        import subprocess

        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True, timeout=10
            )

        for name in tuple(os.environ):
            if name.startswith("GIT_"):
                monkeypatch.delenv(name)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.chdir(tmp_path)
        git("init", "-q", "--template=")
        git("config", "user.name", "Owned fixture")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "commit.gpgsign", "false")
        (tmp_path / "control.ts").write_text("const context = 1;\nconst end = 3;\n")
        git("add", "control.ts")
        git("commit", "-qm", "fixture baseline")
        content = "const context = 1;\nconst value = 2;\nconst end = 3;\n"
        (tmp_path / "control.ts").write_text(content)
        git("add", "control.ts")
        (tmp_path / ".code-forge").mkdir()
        (tmp_path / ".code-forge/gate.yaml").write_text("verify:\n  required_cycles: 1\n")
        diff = git(
            "diff",
            "--cached",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--no-relative",
            "--binary",
            "HEAD",
        ).stdout
        for cycle in range(1, 4):
            write_receipts(
                tmp_path / ".code-forge/receipts",
                cycle - 1,
                [],
                compute_source_hash(git_diff=diff),
                [],
                tmp_path,
                diff_text=diff,
                reviewer_excerpts=[
                    {
                        "file": "control.ts",
                        "start_line": 1,
                        "end_line": 3,
                        "content": content,
                        "pass_name": "qodo",
                    },
                    {
                        "file": "control.ts",
                        "start_line": 1,
                        "end_line": 3,
                        "content": content,
                        "pass_name": "expert",
                    },
                    {
                        "file": "control.ts",
                        "start_line": 1,
                        "end_line": 3,
                        "content": content,
                        "pass_name": "adversarial",
                    },
                ],
                manifest="declared",
            )
        (tmp_path / "control.ts").write_text("const context = 1;\nconst unstaged = 4;\nconst end = 3;\n")
        monkeypatch.setattr(sys, "argv", ["code-forge", "verify", "--head", "INDEX"])
        with patch("code_forge.git.cached_diff", side_effect=AssertionError("index frozen")):
            assert main() == EXIT_PASS

        # Exercise the installed-style CLI subprocess, not only a direct
        # function call. Keep the same staged input and intact receipts.
        import json
        from pathlib import Path

        from code_forge.state import L1EvidenceGap, State, Verdict, save_state

        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

        def cli_verify():
            return subprocess.run(
                [sys.executable, "-B", "-m", "code_forge.cli", "verify", "--head", "INDEX"],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )

        completed = cli_verify()
        assert completed.returncode == EXIT_PASS, completed.stdout + completed.stderr
        state_path = tmp_path / ".code-forge/state.json"
        gap = L1EvidenceGap("qodo", "synthetic-cli", "9" * 64, 0, "unbound")
        save_state(
            State(
                source_hash=compute_source_hash(git_diff=diff),
                verdict=Verdict.FAIL,
                l1_evidence_gaps=(gap,),
            ),
            state_path,
        )
        blocked = cli_verify()
        assert blocked.returncode == EXIT_FAIL
        assert "unresolved host evidence gaps" in blocked.stdout
        data = json.loads(state_path.read_text())
        data["source_hash"] = None
        state_path.write_text(json.dumps(data))
        blocked = cli_verify()
        assert blocked.returncode == EXIT_FAIL
        assert "host evidence gaps lack valid source identity" in blocked.stdout

    def test_head_index_reports_diff_failure(self, tmp_path, monkeypatch, capsys):
        import subprocess

        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, timeout=10)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["code-forge", "verify", "--head", "INDEX"])
        with patch("code_forge.verify.run_verify") as verify:
            assert main() == EXIT_FAIL
        verify.assert_not_called()
        result = capsys.readouterr()
        assert result.out == ""
        assert result.err.startswith("verify: FAIL -- git diff failed:")
        assert "git diff --cached HEAD failed" in result.err

    def test_head_index_fallback_hashes_staged_diff(self, monkeypatch):
        """Use the staged fallback if Git cannot freeze the index tree."""
        staged = "staged diff\n"
        fake = SimpleNamespace(returncode=0, stdout=staged, stderr="")
        expected = compute_source_hash(git_diff=staged)
        monkeypatch.setattr(sys, "argv", ["code-forge", "verify", "--head", "INDEX"])
        with (
            patch("code_forge.git.write_tree", return_value=None),
            patch("subprocess.run", return_value=fake) as diff,
            patch(
                "code_forge.verify.run_verify",
                return_value=VerifyResult(False, "controlled failure", 0, 1),
            ) as verify,
        ):
            assert main() == EXIT_FAIL
        assert "--cached" in diff.call_args.args[0]
        assert "HEAD" in diff.call_args.args[0]
        assert verify.call_args.args[1] == expected
        assert verify.call_args.kwargs["diff_text"] == staged

    def test_flag_parses_to_int(self):
        parser = _build_parser()
        args = parser.parse_args(["verify", "--required-cycles", "5"])
        assert args.subcommand == "verify"
        assert args.required_cycles == 5

    def test_flag_omitted_defaults_to_none(self):
        parser = _build_parser()
        args = parser.parse_args(["verify"])
        assert args.required_cycles is None

    def test_help_says_the_flag_can_only_tighten(self):
        """A flag that raises what you asked for has to say it does that."""
        parser = _build_parser()
        action = [a for a in parser._actions if getattr(a, "dest", None) == "subcommand"][0]
        help_text = action.choices["verify"].format_help()
        assert "only tighten" in help_text, help_text


class TestTheCliHandsTheValueThrough:
    """The CLI does not decide the floor; it passes what it was given."""

    def test_flag_reaches_run_verify_unchanged(self, monkeypatch):
        exit_code, mock_run_verify = _run_verify_cli(
            monkeypatch,
            ["--required-cycles", "5"],
            gate_floor=3,
        )
        assert exit_code == EXIT_PASS
        _, kwargs = mock_run_verify.call_args
        assert kwargs["required_cycles"] == 5

    def test_a_value_below_the_floor_still_reaches_run_verify(
        self,
        monkeypatch,
    ):
        """The CLI must not pre-empt the floor by nulling the argument.

        Swallowing it here would leave run_verify unable to tell "no
        preference" from "asked for less", and the floor would depend on
        which caller you came through.
        """
        exit_code, mock_run_verify = _run_verify_cli(
            monkeypatch,
            ["--required-cycles", "1"],
            gate_floor=3,
        )
        assert exit_code == EXIT_PASS
        _, kwargs = mock_run_verify.call_args
        assert kwargs["required_cycles"] == 1

    def test_flag_omitted_passes_none(self, monkeypatch):
        exit_code, mock_run_verify = _run_verify_cli(
            monkeypatch,
            [],
            gate_floor=3,
        )
        assert exit_code == EXIT_PASS
        _, kwargs = mock_run_verify.call_args
        assert kwargs["required_cycles"] is None


class TestTheUserHearsAboutARaisedFloor:
    def test_asking_below_the_floor_warns(self, monkeypatch, capsys):
        _run_verify_cli(
            monkeypatch,
            ["--required-cycles", "1"],
            gate_floor=3,
        )
        err = capsys.readouterr().err
        assert "--required-cycles 1 is below the required 3" in err, err

    def test_quiet_suppresses_the_warning(self, monkeypatch, capsys):
        """--quiet is "exit code only, no output"; the hint must not leak.

        A pre-commit hook that runs verify --quiet is only reading the
        exit code, so a stderr line here would both break the contract
        and leak the repo's policy floor into CI logs.
        """
        _run_verify_cli(
            monkeypatch,
            ["--quiet", "--required-cycles", "1"],
            gate_floor=3,
        )
        err = capsys.readouterr().err
        assert err == "", err

    def test_quiet_still_passes_the_value_through(self, monkeypatch):
        """Quiet only silences output; it does not drop the argument."""
        exit_code, mock_run_verify = _run_verify_cli(
            monkeypatch,
            ["--quiet", "--required-cycles", "1"],
            gate_floor=3,
        )
        assert exit_code == EXIT_PASS
        _, kwargs = mock_run_verify.call_args
        assert kwargs["required_cycles"] == 1

    def test_asking_above_the_floor_is_silent(self, monkeypatch, capsys):
        _run_verify_cli(
            monkeypatch,
            ["--required-cycles", "5"],
            gate_floor=3,
        )
        err = capsys.readouterr().err
        assert "below the" not in err, err

    def test_omitting_the_flag_is_silent(self, monkeypatch, capsys):
        _run_verify_cli(monkeypatch, [], gate_floor=3)
        err = capsys.readouterr().err
        assert "below the" not in err, err

    def test_an_unreadable_gate_does_not_crash_the_warning_path(
        self,
        monkeypatch,
    ):
        """run_verify reports the unreadable gate; the warning just steps aside."""
        exit_code, mock_run_verify = _run_verify_cli(
            monkeypatch,
            ["--required-cycles", "1"],
            gate_floor=UnreadableGateError("boom"),
        )
        assert exit_code == EXIT_PASS
        _, kwargs = mock_run_verify.call_args
        assert kwargs["required_cycles"] == 1


class TestValuesThatAreNotACycleCount:
    def test_zero_is_rejected_before_run_verify(self, monkeypatch):
        exit_code, mock_run_verify = _run_verify_cli(
            monkeypatch,
            ["--required-cycles", "0"],
            gate_floor=3,
        )
        assert exit_code == EXIT_CLI_ERROR
        mock_run_verify.assert_not_called()

    def test_negative_is_rejected(self, monkeypatch):
        exit_code, mock_run_verify = _run_verify_cli(
            monkeypatch,
            ["--required-cycles", "-1"],
            gate_floor=3,
        )
        assert exit_code == EXIT_CLI_ERROR
        mock_run_verify.assert_not_called()
