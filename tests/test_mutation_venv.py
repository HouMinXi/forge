"""Tests for baseline-interpreter mutmut resolution and diff-scoped config.

Regression coverage for the gxwiki failure mode: forge invoked a bare
PATH mutmut whose interpreter lacked the project dependencies, so every
review collected a CONFIRMED 'mutmut run failed (exit 1)' infra finding.
The mutmut subprocess must run under the SAME interpreter that owns the
baseline test command, and mutations must be scoped to the diff while
the whole source tree is mirrored for importability.
"""

import inspect
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from code_forge.disposition import Disposition
from code_forge.mutation import (
    _baseline_test_selection,
    _build_mutmut_config,
    _is_test_path,
    _resolve_mutmut_invocation,
    _source_roots,
    run_mutation,
)


class TestSourceRoots:
    """Pure derivation of mirror roots from diff-scoped python files."""

    def test_src_layout_file_maps_to_top_dir(self):
        assert _source_roots(["src/pkg/mod.py"]) == ["src"]

    def test_flat_layout_file_maps_to_itself(self):
        assert _source_roots(["module.py"]) == ["module.py"]

    def test_windows_backslash_maps_to_top_dir(self):
        assert _source_roots([r"src\\pkg\\mod.py"]) == ["src"]

    def test_test_files_excluded(self):
        assert _source_roots(["tests/test_mod.py", "src/pkg/mod.py"]) == ["src"]

    def test_only_test_files_returns_empty(self):
        assert _source_roots(["tests/test_mod.py"]) == []

    def test_multiple_source_dirs_deduped_sorted(self):
        roots = _source_roots(["src/b.py", "lib/c.py", "src/a.py"])
        assert roots == ["lib", "src"]


class TestBuildMutmutConfig:
    """The generated setup.cfg mirrors the tree but mutates only the diff."""

    def test_config_scopes_mutation_to_diff_files(self):
        from configparser import ConfigParser

        cfg = _build_mutmut_config(["src/pkg/mod.py"], ["pytest", "tests/test_mod.py", "-q"])
        assert "source_paths=src" in cfg
        assert "only_mutate=src/pkg/mod.py" in cfg
        parser = ConfigParser()
        parser.read_string(cfg)
        raw = parser.get("mutmut", "pytest_add_cli_args_test_selection")
        assert [x for x in raw.split("\n") if x] == [
            "tests/test_mod.py",
            "-q",
            "-m",
            "not integration and not source_scan",
        ]

    def test_config_multiple_diff_files(self):
        cfg = _build_mutmut_config(["src/a.py", "src/b.py"], ["pytest", "tests/", "-q"])
        from configparser import ConfigParser

        parser = ConfigParser()
        parser.read_string(cfg)
        assert parser.get("mutmut", "only_mutate").splitlines() == [
            "src/a.py",
            "src/b.py",
        ]

    def test_config_excludes_test_files_from_only_mutate(self):
        """Mutating the test suite poisons stats collection.

        Observed on the SSE review: only_mutate listed
        tests/test_llm_invoke.py, mutmut rewrote header names in the
        assertion, and pytest -x aborted before any production mutant
        ran. Mirror roots already skip tests/; only_mutate must too.
        """
        from configparser import ConfigParser

        cfg = _build_mutmut_config(
            [
                "src/code_forge/llm_invoke.py",
                "tests/test_llm_invoke.py",
                r"tests\\test_win.py",
            ],
            ["pytest", "tests/test_llm_invoke.py", "-q"],
        )
        parser = ConfigParser()
        parser.read_string(cfg)
        mutated = parser.get("mutmut", "only_mutate").splitlines()
        assert mutated == ["src/code_forge/llm_invoke.py"]
        assert "tests/test_llm_invoke.py" not in mutated
        assert r"tests\\test_win.py" not in mutated

    def test_config_excludes_absolute_test_paths_from_only_mutate(self):
        """Review source_files can be absolute Paths stringified.

        startswith('tests/') misses /repo/tests/foo.py, so mutmut
        still rewrites the test suite.
        """
        from configparser import ConfigParser

        cfg = _build_mutmut_config(
            [
                "/repo/src/code_forge/llm_invoke.py",
                "/repo/tests/test_llm_invoke.py",
            ],
            ["pytest", "tests/test_llm_invoke.py", "-q"],
        )
        parser = ConfigParser()
        parser.read_string(cfg)
        mutated = parser.get("mutmut", "only_mutate").splitlines()
        assert mutated == ["/repo/src/code_forge/llm_invoke.py"]
        assert not any("tests/" in p for p in mutated)

    def test_config_refuses_empty_only_mutate(self):
        """A bare only_mutate= is not 'mutate nothing'.

        mutmut may treat an empty value as 'mutate everything under
        source_paths'. The helper must refuse that shape so the
        tests-only skip in run_mutation stays the only no-op path.
        """
        import pytest

        with pytest.raises(ValueError, match="no production files"):
            _build_mutmut_config(
                ["tests/test_mod.py", r"tests\\test_win.py"],
                ["pytest", "tests/", "-q"],
            )

    def test_config_flat_layout(self):
        cfg = _build_mutmut_config(["module.py"], ["pytest"])
        assert "source_paths=module.py" in cfg
        assert "only_mutate=module.py" in cfg

    def test_config_drops_blank_also_copy_entries(self):
        from configparser import ConfigParser

        cfg = _build_mutmut_config(
            ["src/pkg/mod.py"],
            ["pytest", "tests/"],
            also_copy=["docs/", "  ", "", "deploy/"],
        )
        parser = ConfigParser()
        parser.read_string(cfg)
        raw = parser.get("mutmut", "also_copy")
        assert raw.split("\n") == ["docs/", "deploy/"]

    def test_config_includes_also_copy_when_given(self):
        from configparser import ConfigParser

        cfg = _build_mutmut_config(
            ["src/pkg/mod.py"], ["pytest", "tests/"], also_copy=["docs/", "deploy/"]
        )
        parser = ConfigParser()
        parser.read_string(cfg)
        raw = parser.get("mutmut", "also_copy")
        # Empty "also_copy=" plus indented continuations parses, but
        # leaves a leading newline. First path belongs on the key line.
        assert not raw.startswith("\n")
        assert [x for x in raw.split("\n") if x] == ["docs/", "deploy/"]

    def test_config_skips_empty_also_copy_entries(self):
        from configparser import ConfigParser

        cfg = _build_mutmut_config(["src/pkg/mod.py"], ["pytest", "tests/"], also_copy=["", "docs/", ""])
        parser = ConfigParser()
        parser.read_string(cfg)
        raw = parser.get("mutmut", "also_copy")
        assert not raw.startswith("\n")
        assert [x for x in raw.split("\n") if x] == ["docs/"]

    def test_config_strips_interpreter_prefix_from_selection(self):
        # [python3, -m, pytest, tests/]: only "tests/" is a pytest
        # argument; "-m pytest" leaking into selection would be
        # parsed as a marker expression.
        cfg = _build_mutmut_config(["src/add.py"], ["python3", "-m", "pytest", "tests/"])
        selection = cfg.split("test_selection=")[1]
        assert selection.startswith("tests/")
        # The interpreter prefix "-m pytest" must not leak into the
        # selection; the only "-m" allowed is the trailing marker
        # exclusion the resource guard appends.
        from configparser import ConfigParser

        parser = ConfigParser()
        parser.read_string(cfg)
        raw = parser.get("mutmut", "pytest_add_cli_args_test_selection")
        assert [x for x in raw.split("\n") if x] == [
            "tests/",
            "-m",
            "not integration and not source_scan",
        ]


class TestBaselineTestSelection:
    """Interpreter flags must not leak into pytest_add_cli_args_test_selection."""

    def test_direct_pytest_keeps_args(self):
        assert _baseline_test_selection(["pytest", "tests/", "-q"]) == ["tests/", "-q"]

    def test_venv_pytest_keeps_args(self):
        assert _baseline_test_selection(["/proj/.venv/bin/pytest", "tests/"]) == ["tests/"]

    def test_python_dash_m_pytest_strips_prefix(self):
        assert _baseline_test_selection(["python3", "-m", "pytest", "tests/"]) == ["tests/"]

    def test_non_pytest_runner_returns_empty(self):
        # Fallback used to return baseline_cmd[1:], leaking "-m unittest"
        # into mutmut's pytest_add_cli_args_test_selection.
        assert _baseline_test_selection(["python", "-m", "unittest"]) == []

    def test_empty_command_returns_empty(self):
        assert _baseline_test_selection([]) == []

    def test_windows_pytest_exe_keeps_args(self):
        assert _baseline_test_selection([r"C:\\proj\\.venv\\Scripts\\pytest.exe", "tests/", "-q"]) == [
            "tests/",
            "-q",
        ]

    def test_windows_forward_slash_pytest_exe_keeps_args(self):
        assert _baseline_test_selection(["C:/proj/.venv/Scripts/pytest.exe", "tests/"]) == ["tests/"]


class TestResolveMutmutInvocation:
    """The interpreter that owns baseline_cmd must own the mutmut subprocess."""

    @patch("code_forge.mutation.run_owned_command")
    def test_venv_baseline_uses_sibling_python(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        cmd = _resolve_mutmut_invocation(["/proj/.venv/bin/pytest", "tests/", "-q"])
        assert cmd == ["/proj/.venv/bin/python", "-m", "mutmut"]
        probe = mock_run.call_args_list[0][0][0]
        assert probe[:2] == ["/proj/.venv/bin/python", "-c"]

    @patch("code_forge.mutation.run_owned_command")
    def test_venv_without_mutmut_returns_none(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="No module named mutmut"
        )
        cmd = _resolve_mutmut_invocation(["/proj/.venv/bin/pytest", "tests/"])
        assert cmd is None

    @patch("code_forge.mutation.run_owned_command")
    def test_venv_probe_timeout_raises(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd=["python", "-c"], timeout=30)
        try:
            _resolve_mutmut_invocation(["/proj/.venv/bin/pytest", "tests/"])
        except subprocess.TimeoutExpired:
            return
        raise AssertionError("probe timeout must not look like mutmut missing")

    @patch("code_forge.mutation.run_owned_command")
    def test_windows_pytest_exe_uses_python_exe(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        cmd = _resolve_mutmut_invocation(["/proj/.venv/Scripts/pytest.exe", "tests/"])
        assert cmd == ["/proj/.venv/Scripts/python.exe", "-m", "mutmut"]

    @patch("code_forge.mutation.run_owned_command")
    def test_trailing_separator_keeps_dirpart(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        cmd = _resolve_mutmut_invocation(["/proj/.venv/bin/", "tests/"])
        assert cmd == ["/proj/.venv/bin/python", "-m", "mutmut"]

    @patch("code_forge.mutation.run_owned_command")
    def test_windows_python3_exe_keeps_python3_exe(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        cmd = _resolve_mutmut_invocation(
            [r"C:\\proj\\.venv\\Scripts\\python3.exe", "-m", "pytest", "tests/"]
        )
        assert cmd == [r"C:\\proj\\.venv\\Scripts\\python3.exe", "-m", "mutmut"]

    @patch("code_forge.mutation.shutil.which", return_value="/usr/bin/mutmut")
    def test_bare_pytest_keeps_path_resolution(self, mock_which):
        cmd = _resolve_mutmut_invocation(["pytest", "tests/"])
        assert cmd == ["mutmut"]

    @patch("code_forge.mutation.shutil.which", return_value=None)
    def test_bare_pytest_without_mutmut_returns_none(self, mock_which):
        assert _resolve_mutmut_invocation(["pytest"]) is None


class TestRunMutationVenvBaseline:
    """End-to-end: venv baseline drives the interpreter, config, and env."""

    @patch("code_forge.mutation.run_owned_command")
    def test_venv_probe_timeout_skips_as_timeout_not_missing(self, mock_run, tmp_path):
        source = tmp_path / "src/pkg/mod.py"
        source.parent.mkdir(parents=True)
        source.write_text("value = 1\n")

        def side_effect(*args, **kwargs):
            cmd = args[0]
            if isinstance(cmd, list) and cmd[1:2] == ["-c"]:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        mock_run.side_effect = side_effect
        findings, _infra = run_mutation(
            ["src/pkg/mod.py"], ["/proj/.venv/bin/pytest", "tests/", "-q"], cwd=tmp_path
        )
        assert len(findings) == 1
        assert findings[0].id == "MUTATION_SKIPPED"
        assert findings[0].fingerprint == "mutation-probe-timeout"
        assert "timed out" in findings[0].description
        assert findings[0].fingerprint != "mutation-unavailable"

    @patch("code_forge.mutation.run_owned_command")
    def test_venv_without_mutmut_skips_dismissed_not_confirmed(self, mock_run, tmp_path):
        source = tmp_path / "src/pkg/mod.py"
        source.parent.mkdir(parents=True)
        source.write_text("value = 1\n")

        def side_effect(*args, **kwargs):
            cmd = args[0]
            if isinstance(cmd, list) and cmd[1:2] == ["-c"]:
                return subprocess.CompletedProcess(
                    args=[], returncode=1, stdout="", stderr="No module named mutmut"
                )
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        mock_run.side_effect = side_effect
        findings, _infra = run_mutation(
            ["src/pkg/mod.py"], ["/proj/.venv/bin/pytest", "tests/", "-q"], cwd=tmp_path
        )
        assert len(findings) == 1
        assert findings[0].id == "MUTATION_SKIPPED"
        assert findings[0].disposition == Disposition.DISMISSED
        assert "baseline" in findings[0].description
        for call in mock_run.call_args_list:
            cmd = call[0][0]
            assert not (isinstance(cmd, list) and "-m" in cmd and "mutmut" in cmd)

    @patch("code_forge.mutation.run_owned_command")
    def test_mutmut_run_inherits_baseline_pythonpath(self, mock_run, tmp_path):
        # mutmut 3.x rewrites sys.path after it has built mutants/;
        # forging PYTHONPATH=mutants/src races a directory that
        # does not yet exist and breaks collection. Pin cwd: this
        # test itself runs from mutants/ during a mutation stats
        # pass, and Path.cwd()/src then contains "mutants/" even
        # though the constructed path is still <repo>/src.
        def side_effect(*args, **kwargs):
            cmd = args[0]
            if isinstance(cmd, list) and "results" in cmd:
                return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        mock_run.side_effect = side_effect
        run_mutation(
            ["src/pkg/mod.py"],
            ["/proj/.venv/bin/pytest", "tests/", "-q"],
            cwd=tmp_path,
        )

        mutmut_calls = [
            c
            for c in mock_run.call_args_list
            if isinstance(c[0][0], list) and c[0][0][1:4] == ["-m", "mutmut", "run"]
        ]
        assert len(mutmut_calls) == 1
        pythonpath = mutmut_calls[0][1]["env"]["PYTHONPATH"]
        posix = pythonpath.replace("\\", "/")
        assert posix == str(tmp_path / "src").replace("\\", "/")
        assert "mutants/" not in posix

    @patch("code_forge.mutation.run_owned_command")
    def test_runner_dir_leads_path(self, mock_run, tmp_path):
        # mutmut runs pytest in its own process and inherits this env.
        # A path-form baseline runner means the project toolchain lives
        # next to it, so that directory has to lead PATH.
        runner = tmp_path / "proj" / ".venv" / "bin" / "pytest"
        runner.parent.mkdir(parents=True)

        def side_effect(*args, **kwargs):
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        mock_run.side_effect = side_effect
        run_mutation(
            ["src/pkg/mod.py"],
            [str(runner), "tests/", "-q"],
            cwd=tmp_path,
        )

        mutmut_calls = [
            c
            for c in mock_run.call_args_list
            if isinstance(c[0][0], list) and c[0][0][1:4] == ["-m", "mutmut", "run"]
        ]
        assert len(mutmut_calls) == 1
        path = mutmut_calls[0][1]["env"]["PATH"]
        assert path.split(os.pathsep)[0] == str(runner.parent)

    @patch("code_forge.mutation.run_owned_command")
    def test_missing_runner_dir_leaves_path_alone(self, mock_run, tmp_path, monkeypatch):
        # A runner whose directory does not exist gives nothing to prepend.
        monkeypatch.setenv("PATH", "/usr/bin")

        def side_effect(*args, **kwargs):
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        mock_run.side_effect = side_effect
        run_mutation(
            ["src/pkg/mod.py"],
            ["/no/such/dir/pytest", "tests/", "-q"],
            cwd=tmp_path,
        )

        mutmut_calls = [
            c
            for c in mock_run.call_args_list
            if isinstance(c[0][0], list) and c[0][0][1:4] == ["-m", "mutmut", "run"]
        ]
        assert mutmut_calls[0][1]["env"]["PATH"] == "/usr/bin"

    def test_tests_only_diff_skips(self):
        findings, infra = run_mutation(["tests/test_cli.py"], ["pytest", "tests/test_cli.py"])
        assert len(findings) == 1
        assert findings[0].id == "MUTATION_SKIPPED"
        assert findings[0].disposition == Disposition.DISMISSED
        assert "tests-only" in findings[0].description
        assert infra == []


class TestTestSelectionSurvivesConfigRoundTrip:
    """mutmut splits the selection on newlines, not spaces.

    A space-joined value arrives as ONE argv token ("-q --ignore=x"),
    which pytest rejects with exit 4 and mutmut turns into
    BadTestExecutionCommandsException -- the whole gate dies before
    measuring a single mutant.
    """

    def test_multi_arg_selection_round_trips_as_separate_tokens(self):
        from configparser import ConfigParser

        from code_forge.mutation import _build_mutmut_config

        cfg = _build_mutmut_config(
            ["src/pkg/mod.py"],
            ["pytest", "-q", "--ignore=tests/test_slow.py"],
        )
        parser = ConfigParser()
        parser.read_string(cfg)
        raw = parser.get("mutmut", "pytest_add_cli_args_test_selection")
        # Read back exactly as mutmut's configuration.py does. The
        # resource guard's marker exclusion rides along as two more
        # tokens.
        assert [x for x in raw.split("\n") if x] == [
            "-q",
            "--ignore=tests/test_slow.py",
            "-m",
            "not integration and not source_scan",
        ]

    def test_single_arg_selection_stays_on_the_key_line(self):
        from configparser import ConfigParser

        from code_forge.mutation import _build_mutmut_config

        cfg = _build_mutmut_config(["src/pkg/mod.py"], ["pytest", "tests/"])
        parser = ConfigParser()
        parser.read_string(cfg)
        raw = parser.get("mutmut", "pytest_add_cli_args_test_selection")
        assert not raw.startswith("\n")
        assert [x for x in raw.split("\n") if x] == [
            "tests/",
            "-m",
            "not integration and not source_scan",
        ]


class TestAlsoCopyConfigValidation:
    """A mistyped also_copy must fail loudly, not silently do nothing."""

    def _cfg(self, tmp_path, also_copy_literal):
        p = tmp_path / "gate.yaml"
        p.write_text(
            f"test:\n  command: [pytest, -q]\n  also_copy: {also_copy_literal}\n",
            encoding="utf-8",
        )
        return p

    def test_non_list_also_copy_is_rejected(self, tmp_path):
        import pytest

        from code_forge.gate_check import load_gate_config

        with pytest.raises(ValueError, match="also_copy"):
            load_gate_config(self._cfg(tmp_path, "scripts/"))

    def test_non_string_entry_is_rejected(self, tmp_path):
        import pytest

        from code_forge.gate_check import load_gate_config

        with pytest.raises(ValueError, match="also_copy"):
            load_gate_config(self._cfg(tmp_path, "[scripts/, 7]"))

    def test_list_of_strings_is_accepted(self, tmp_path):
        from code_forge.gate_check import load_gate_config

        config = load_gate_config(self._cfg(tmp_path, "[scripts/, hooks/]"))
        assert config["test"]["also_copy"] == ["scripts/", "hooks/"]


class TestMutationResourceGuardConfigValidation:
    """The mutmut resource-guard knobs must fail loudly on bad gate.yaml."""

    def _cfg(self, tmp_path, extra):
        p = tmp_path / "gate.yaml"
        p.write_text(
            f"test:\n  command: [pytest, -q]\n  {extra}\n",
            encoding="utf-8",
        )
        return p

    def test_zero_max_children_is_rejected(self, tmp_path):
        import pytest

        from code_forge.gate_check import load_gate_config

        with pytest.raises(ValueError, match="mutation_max_children"):
            load_gate_config(self._cfg(tmp_path, "mutation_max_children: 0"))

    def test_string_memory_limit_is_rejected(self, tmp_path):
        import pytest

        from code_forge.gate_check import load_gate_config

        with pytest.raises(ValueError, match="mutation_memory_limit_mb"):
            load_gate_config(self._cfg(tmp_path, 'mutation_memory_limit_mb: "8GiB"'))

    def test_valid_guards_are_accepted(self, tmp_path):
        from code_forge.gate_check import load_gate_config

        config = load_gate_config(
            self._cfg(
                tmp_path,
                "mutation_max_children: 2\n  mutation_memory_limit_mb: 4096",
            )
        )
        assert config["test"]["mutation_max_children"] == 2
        assert config["test"]["mutation_memory_limit_mb"] == 4096


class TestMutatedImportSurvivesAnEmptyCwd:
    """A trampoline import must not guess source_paths from an empty cwd.

    mutmut injects ``from mutmut.mutation.trampoline import ...`` into
    every mutated file. Importing that module calls Config.get(), which
    walks cwd for setup.cfg / src / lib. A CLI subprocess started from
    a scratch git repo has none of those, so the import raises
    FileNotFoundError before the command runs.

    The helper that plants a marked setup.cfg in the scratch cwd is
    what stops this. Without it the CLI subprocess dies on import.
    """

    def test_empty_cwd_crashes_without_a_planted_cfg(self, tmp_path):
        from mutmut.configuration import _guess_source_paths

        old = os.getcwd()
        os.chdir(tmp_path)
        try:
            try:
                _guess_source_paths()
            except FileNotFoundError as exc:
                assert "source_paths" in str(exc)
            else:
                raise AssertionError("empty cwd must make mutmut guess source_paths and fail")
        finally:
            os.chdir(old)

    def test_planted_cfg_lets_guess_succeed(self, tmp_path):
        from mutmut.configuration import Config, _load_config

        marker = "# managed-by-code-forge-mutation"
        (tmp_path / "setup.cfg").write_text(
            f"{marker}\n[mutmut]\nsource_paths=src\n",
            encoding="utf-8",
        )
        (tmp_path / "src").mkdir()
        old = os.getcwd()
        os.chdir(tmp_path)
        try:
            Config._config = None
            cfg = _load_config()
            assert [str(p) for p in cfg.source_paths] == ["src"]
        finally:
            os.chdir(old)
            Config._config = None


class TestMutationSkipGlobsConfigValidation:
    """Config validation for mutation_skip_globs and mutation_include_globs."""

    def _cfg(self, tmp_path, skip_literal=None, include_literal=None):
        p = tmp_path / "gate.yaml"
        lines = ["test:", "  command: [pytest, -q]"]
        if skip_literal is not None:
            lines.append(f"  mutation_skip_globs: {skip_literal}")
        if include_literal is not None:
            lines.append(f"  mutation_include_globs: {include_literal}")
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    def test_non_list_skip_globs_rejected(self, tmp_path):
        import pytest

        from code_forge.gate_check import load_gate_config

        with pytest.raises(ValueError, match=r"'test\.mutation_skip_globs' must be a list of strings"):
            load_gate_config(self._cfg(tmp_path, skip_literal="tests/**"))

    def test_non_string_skip_globs_rejected(self, tmp_path):
        import pytest

        from code_forge.gate_check import load_gate_config

        with pytest.raises(ValueError, match=r"'test\.mutation_skip_globs' must be a list of strings"):
            load_gate_config(self._cfg(tmp_path, skip_literal="[tests/**, 123]"))

    def test_non_list_include_globs_rejected(self, tmp_path):
        import pytest

        from code_forge.gate_check import load_gate_config

        with pytest.raises(
            ValueError, match=r"'test\.mutation_include_globs' must be a list of strings"
        ):
            load_gate_config(self._cfg(tmp_path, include_literal="framework/**"))

    def test_non_string_include_globs_rejected(self, tmp_path):
        import pytest

        from code_forge.gate_check import load_gate_config

        with pytest.raises(
            ValueError, match=r"'test\.mutation_include_globs' must be a list of strings"
        ):
            load_gate_config(self._cfg(tmp_path, include_literal="[pkg/**, true]"))

    def test_valid_lists_accepted(self, tmp_path):
        from code_forge.gate_check import load_gate_config

        config = load_gate_config(
            self._cfg(
                tmp_path,
                skip_literal='["tests/**", "**/test_*.py"]',
                include_literal='["framework/test/*.py"]',
            )
        )
        assert config["test"]["mutation_skip_globs"] == ["tests/**", "**/test_*.py"]
        assert config["test"]["mutation_include_globs"] == ["framework/test/*.py"]

    def test_empty_lists_accepted(self, tmp_path):
        from code_forge.gate_check import load_gate_config

        config = load_gate_config(self._cfg(tmp_path, skip_literal="[]", include_literal="[]"))
        assert config["test"]["mutation_skip_globs"] == []
        assert config["test"]["mutation_include_globs"] == []


class TestMutationSkipIncludeGlobs:
    """Acceptance tests for mutation skip and include globs."""

    def test_case1_only_tests_path_skipped(self, tmp_path):
        """A tests-only diff still skips with the tests-only message."""
        findings, _infra = run_mutation(
            diff_files=["tests/test_cli.py"],
            baseline_cmd=["pytest", "tests/"],
            cwd=tmp_path,
        )
        assert len(findings) == 1
        assert findings[0].id == "MUTATION_SKIPPED"
        assert "tests-only" in findings[0].description

    def test_case2_default_config_includes_prod_under_test_dir(self, tmp_path):
        """Default skip list keeps a production file whose parent is named test.

        only_mutate includes the production module and excludes the real
        test file; the run must not return the tests-only skip marker.
        """
        prod = "framework/test/select_package.py"
        test = "tests/test_select_package_fs.py"
        diff_files = [prod, test]
        cfg = _build_mutmut_config(
            diff_files,
            ["pytest", "tests/"],
            cwd=tmp_path,
        )
        from configparser import ConfigParser

        parser = ConfigParser()
        parser.read_string(cfg)
        mutated = parser.get("mutmut", "only_mutate").splitlines()
        assert prod in mutated
        assert test not in mutated
        assert parser.get("mutmut", "source_paths").splitlines() == ["framework"]

        # Also verify run_mutation does not return tests-only skip
        with patch("code_forge.mutation._run_baseline_guard") as mock_guard:
            from code_forge.state import StateFinding

            mock_guard.return_value = (
                "skip",
                [
                    StateFinding(
                        id="BASELINE_FAIL",
                        fingerprint="f",
                        source="L0",
                        disposition=Disposition.CONFIRMED,
                        file="",
                        line_range=[],
                        description="baseline guard exit 1",
                    )
                ],
                [],
            )
            findings, _ = run_mutation(diff_files, ["pytest"], cwd=tmp_path)
            assert not any(
                f.id == "MUTATION_SKIPPED" and "tests-only" in f.description for f in findings
            )

    def test_case3_mutation_skip_globs_matches_dir(self, tmp_path):
        """A configured skip glob excludes that directory with no include list."""
        file_path = "framework/test/select_package.py"
        assert _is_test_path(file_path, skip_globs=["framework/test/**"]) is True
        roots = _source_roots(
            [file_path],
            skip_globs=["framework/test/**"],
            cwd=tmp_path,
        )
        assert roots == []

    def test_case4_include_takes_precedence_over_skip(self, tmp_path):
        """A path matching both skip and include still enters only_mutate."""
        file_path = "framework/test/select_package.py"
        assert (
            _is_test_path(
                file_path,
                skip_globs=["framework/test/**"],
                include_globs=[file_path],
                cwd=tmp_path,
            )
            is False
        )
        cfg = _build_mutmut_config(
            [file_path],
            ["pytest", "tests/"],
            skip_globs=["framework/test/**"],
            include_globs=[file_path],
            cwd=tmp_path,
        )
        from configparser import ConfigParser

        parser = ConfigParser()
        parser.read_string(cfg)
        mutated = parser.get("mutmut", "only_mutate").splitlines()
        assert file_path in mutated

    def test_case5_mutation_check_does_not_falsely_pass(self, tmp_path):
        """mutation-check on a production file under a test-named dir must not PASS.

        The old path-component heuristic treated the whole diff as tests-only
        and printed PASS without creating a sandbox.
        """
        import argparse
        import sys
        from io import StringIO

        from code_forge.cli import _run_mutation_check
        from tests.mutation_result_fixture import write_inventory

        diff_content = (
            "diff --git a/framework/test/select_package.py b/framework/test/select_package.py\n"
            "--- a/framework/test/select_package.py\n"
            "+++ b/framework/test/select_package.py\n"
            "@@ -1,1 +1,1 @@\n"
            "-# old\n"
            "+# new\n"
        )
        diff_file = tmp_path / "test.diff"
        diff_file.write_text(diff_content, encoding="utf-8")

        args = argparse.Namespace(
            subcommand="mutation-check",
            diff=str(diff_file),
            timeout=10,
            paths=None,
        )

        with (
            patch("code_forge.mutation._run_baseline_guard") as mock_guard,
            patch("code_forge.mutation._resolve_mutmut_invocation") as mock_inv,
            patch("code_forge.mutation.run_owned_command") as mock_sub,
        ):
            mock_guard.return_value = ("passed", [], [])
            mock_inv.return_value = ["mutmut"]

            def execute(argv, **kwargs):
                if "run" in argv:
                    write_inventory(
                        tmp_path, "framework/test/select_package.py", {"x_example__mutmut_1": "survived"}
                    )
                output = (
                    "framework.test.select_package.x_example__mutmut_1: survived"
                    if "results" in argv
                    else ""
                )
                return subprocess.CompletedProcess(argv, 0, output, "")

            mock_sub.side_effect = execute

            captured_err = StringIO()
            old_stderr = sys.stderr
            try:
                sys.stderr = captured_err
                code = _run_mutation_check(args, cwd=tmp_path)
            finally:
                sys.stderr = old_stderr

            output = captured_err.getvalue()
            # Under the bug, it falsely printed "code-forge: mutation-check: PASS" and returned 0
            # because diff was treated as tests-only before creating a sandbox.
            # Now it must proceed to the sandbox, finding survivors, and fail.
            assert "mutation-check: PASS" not in output
            assert code == 1
            assert "1 survivor(s) found" in output

    def test_default_skip_does_not_treat_test_named_dirs_as_tests_only(self, tmp_path):
        """A production file under a test_* directory is not tests-only.

        Default skip glob **/test_*.py must match a filename, not a path
        substring. fnmatch lets * cross /, so src/test_data/load.py (basename
        load.py) was skipped and mutation-check would PASS without mutating.
        """
        from code_forge.state import StateFinding

        prod_paths = (
            "src/test_data/load.py",
            "pkg/test_helpers/util.py",
        )
        for path in prod_paths:
            assert _is_test_path(path) is False, path
            with patch("code_forge.mutation._run_baseline_guard") as mock_guard:
                mock_guard.return_value = (
                    "skip",
                    [
                        StateFinding(
                            id="BASELINE_FAIL",
                            fingerprint="f",
                            source="L0",
                            disposition=Disposition.CONFIRMED,
                            file="",
                            line_range=[],
                            description="baseline guard exit 1",
                        )
                    ],
                    [],
                )
                findings, _ = run_mutation([path], ["pytest"], cwd=tmp_path)
                mock_guard.assert_called()
                assert not any(
                    f.id == "MUTATION_SKIPPED" and "tests-only" in f.description for f in findings
                ), path

    def test_star_glob_does_not_match_nested_segments(self):
        """A user glob with a single * matches one path segment only."""
        skip = ["lib/test/*.py"]
        assert _is_test_path("lib/test/x.py", skip_globs=skip) is True
        assert _is_test_path("lib/test/nested/x.py", skip_globs=skip) is False

    def test_case6_no_business_strings_in_mutation_py(self):
        """mutation.py must not special-case a business directory as a predicate."""
        from pathlib import Path

        mutation_py = Path(__file__).resolve().parent.parent / "src" / "code_forge" / "mutation.py"
        content = mutation_py.read_text(encoding="utf-8")
        assert "framework/test" not in content
        assert "select_package" not in content

    def test_run_mutation_ignores_reviewed_tree_gate_yaml_skip_globs(self, tmp_path):
        """#134: the reviewed tree's own gate.yaml must not exclude its code."""
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(
            'test:\n  command: [pytest, -q]\n  mutation_skip_globs: ["lib/**"]\n',
            encoding="utf-8",
        )
        with patch("code_forge.mutation._run_baseline_guard") as mock_guard:
            mock_guard.return_value = ("skip", [], ["baseline stub"])
            findings, _infra = run_mutation(
                diff_files=["lib/select.py"],
                baseline_cmd=["pytest", "tests/"],
                cwd=tmp_path,
            )
        assert not any("tests-only" in f.description for f in findings)

    def test_run_mutation_honors_explicit_trusted_skip_globs(self, tmp_path):
        """Callers pass globs from their trusted config explicitly."""
        findings, _infra = run_mutation(
            diff_files=["lib/select.py"],
            baseline_cmd=["pytest", "tests/"],
            cwd=tmp_path,
            mutation_skip_globs=["lib/**"],
        )
        assert len(findings) == 1
        assert findings[0].id == "MUTATION_SKIPPED"
        assert "tests-only" in findings[0].description

    def test_run_mutation_include_overrides_gate_yaml_skip(self, tmp_path):
        """Include globs beat skip globs on the same path (explicit trusted globs, #134)."""
        gate_dir = tmp_path / ".code-forge"
        gate_dir.mkdir()
        (gate_dir / "gate.yaml").write_text(
            "test:\n"
            "  command: [pytest, -q]\n"
            '  mutation_skip_globs: ["lib/test/**"]\n'
            '  mutation_include_globs: ["lib/test/select_package.py"]\n',
            encoding="utf-8",
        )
        with patch("code_forge.mutation._run_baseline_guard") as mock_guard:
            from code_forge.state import StateFinding

            mock_guard.return_value = (
                "skip",
                [
                    StateFinding(
                        id="BASELINE_FAIL",
                        fingerprint="f",
                        source="L0",
                        disposition=Disposition.CONFIRMED,
                        file="",
                        line_range=[],
                        description="baseline guard exit 1",
                    )
                ],
                [],
            )
            findings, _ = run_mutation(
                diff_files=["lib/test/select_package.py"],
                baseline_cmd=["pytest"],
                cwd=tmp_path,
                mutation_skip_globs=["lib/test/**"],
                mutation_include_globs=["lib/test/select_package.py"],
            )
            assert not any(
                f.id == "MUTATION_SKIPPED" and "tests-only" in f.description for f in findings
            )


def test_mutation_check_passes_its_config_globs_explicitly(tmp_path):
    """#134: mutation-check runs on the user's own checkout and passes that
    config's globs explicitly; run_mutation no longer reads gate.yaml."""
    import argparse

    from code_forge.cli import _run_mutation_check

    (tmp_path / ".code-forge").mkdir()
    (tmp_path / ".code-forge/gate.yaml").write_text(
        'test:\n  command: [pytest, -q]\n  mutation_skip_globs: ["lib/**"]\n'
        '  mutation_include_globs: ["lib/keep.py"]\n',
        encoding="utf-8",
    )
    diff = tmp_path / "x.diff"
    diff.write_text(
        "diff --git a/lib/x.py b/lib/x.py\n--- a/lib/x.py\n+++ b/lib/x.py\n@@ -1 +1 @@\n-a\n+b\n",
        encoding="utf-8",
    )
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop after capture")

    args = argparse.Namespace(subcommand="mutation-check", diff=str(diff), timeout=10, paths=None)
    with patch("code_forge.mutation.run_mutation", side_effect=fake):
        try:
            _run_mutation_check(args, cwd=tmp_path)
        except RuntimeError:
            pass
    assert seen["mutation_skip_globs"] == ["lib/**"]
    assert seen["mutation_include_globs"] == ["lib/keep.py"]


def test_mutation_check_uses_the_diff_scoped_command_and_baseline_timeout(tmp_path):
    import argparse

    from code_forge.cli import _run_mutation_check

    (tmp_path / ".code-forge").mkdir()
    (tmp_path / ".code-forge/gate.yaml").write_text(
        "test:\n  command: [python3, -m, pytest, -q]\n"
        "  timeout_seconds: 2400\n"
        "  mutation_command: [python3, -m, pytest, -q, tests/test_six_lens.py]\n"
        "  mutation_baseline_timeout_seconds: 600\n"
        "  mutation_timeout_seconds: 900\n",
        encoding="utf-8",
    )
    diff = tmp_path / "x.diff"
    diff.write_text(
        "diff --git a/lib/x.py b/lib/x.py\n--- a/lib/x.py\n+++ b/lib/x.py\n@@ -1 +1 @@\n-a\n+b\n",
        encoding="utf-8",
    )
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop after capture")

    args = argparse.Namespace(subcommand="mutation-check", diff=str(diff), timeout=None, paths=None)
    with patch("code_forge.mutation.run_mutation", side_effect=fake):
        try:
            _run_mutation_check(args, cwd=tmp_path)
        except RuntimeError:
            pass
    assert seen["baseline_cmd"] == ["python3", "-m", "pytest", "-q", "tests/test_six_lens.py"]
    assert seen["baseline_timeout"] == 600
    assert seen["timeout"] == 900


@pytest.mark.parametrize(
    ("extra", "args_timeout", "expected_cmd", "expected_timeout", "expected_mutation_timeout"),
    [
        (
            "",
            10,
            ["python3", "-m", "pytest", "-q"],
            2400,
            10,
        ),
        (
            "  mutation_command: [python3, -m, pytest, tests/test_six_lens.py]\n",
            10,
            ["python3", "-m", "pytest", "tests/test_six_lens.py"],
            2400,
            10,
        ),
        (
            "  mutation_baseline_timeout_seconds: 600\n",
            10,
            ["python3", "-m", "pytest", "-q"],
            600,
            10,
        ),
    ],
    ids=["defaults", "command-only", "baseline-timeout-only"],
)
def test_mutation_check_command_and_timeout_defaults(
    tmp_path,
    extra,
    args_timeout,
    expected_cmd,
    expected_timeout,
    expected_mutation_timeout,
):
    import argparse

    from code_forge.cli import _run_mutation_check

    (tmp_path / ".code-forge").mkdir()
    (tmp_path / ".code-forge/gate.yaml").write_text(
        "test:\n  command: [python3, -m, pytest, -q]\n  timeout_seconds: 2400\n" + extra,
        encoding="utf-8",
    )
    diff = tmp_path / "x.diff"
    diff.write_text(
        "diff --git a/lib/x.py b/lib/x.py\n--- a/lib/x.py\n+++ b/lib/x.py\n@@ -1 +1 @@\n-a\n+b\n",
        encoding="utf-8",
    )
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop after capture")

    args = argparse.Namespace(
        subcommand="mutation-check", diff=str(diff), timeout=args_timeout, paths=None
    )
    with patch("code_forge.mutation.run_mutation", side_effect=fake):
        try:
            _run_mutation_check(args, cwd=tmp_path)
        except RuntimeError:
            pass
    assert seen["baseline_cmd"] == expected_cmd
    assert seen["baseline_timeout"] == expected_timeout
    assert seen["timeout"] == expected_mutation_timeout


def test_mutmut_config_rejects_newline_values(tmp_path, capsys) -> None:
    import argparse

    from code_forge.cli import EXIT_CLI_ERROR, _run_mutation_check
    from code_forge.mutation import _build_mutmut_config

    for baseline in (["pytest", "a\nb"], ["pytest", "a\rb"]):
        with pytest.raises(
            ValueError, match="^mutmut config values must not contain newline characters$"
        ):
            _build_mutmut_config(["src/app.py"], baseline)
    for files in (["src\npkg/app.py"], ["src/app\nname.py"]):
        with pytest.raises(
            ValueError, match="^mutmut config values must not contain newline characters$"
        ):
            _build_mutmut_config(files, ["pytest"])
    for extra in (["fixtures\nalso_mutate=x"], ["fixtures\ralso_mutate=x"]):
        with pytest.raises(
            ValueError, match="^mutmut config values must not contain newline characters$"
        ):
            _build_mutmut_config(["src/app.py"], ["pytest"], also_copy=extra)

    (tmp_path / ".code-forge").mkdir()
    (tmp_path / ".code-forge/gate.yaml").write_text(
        'test:\n  command: ["pytest", "a\\nb"]\n  timeout_seconds: 2400\n', encoding="utf-8"
    )
    diff = tmp_path / "x.diff"
    diff.write_text(
        "diff --git a/lib/x.py b/lib/x.py\n--- a/lib/x.py\n+++ b/lib/x.py\n@@ -1 +1 @@\n-a\n+b\n",
        encoding="utf-8",
    )

    def call_real_sink(**kwargs):
        _build_mutmut_config(kwargs["diff_files"], kwargs["baseline_cmd"], kwargs["also_copy"])
        raise AssertionError("newline value reached past the config sink")

    args = argparse.Namespace(subcommand="mutation-check", diff=str(diff), timeout=10, paths=None)
    with patch("code_forge.mutation.run_mutation", side_effect=call_real_sink):
        rc = _run_mutation_check(args, cwd=tmp_path)
    assert rc == EXIT_CLI_ERROR
    assert "mutmut config values must not contain newline characters" in capsys.readouterr().err


def test_mutation_and_fixval_default_signatures_use_shared_constants():
    from code_forge import mutation, mutation_config

    assert mutation_config.DEFAULT_MUTATION_TIMEOUT == 600
    assert mutation_config.DEFAULT_TEST_TIMEOUT == 120
    for function in (mutation.run_mutation, mutation.launch_detached_mutation):
        parameters = inspect.signature(function).parameters
        assert parameters["timeout"].default == mutation_config.DEFAULT_MUTATION_TIMEOUT
        assert parameters["baseline_timeout"].default == mutation_config.DEFAULT_TEST_TIMEOUT
    script = (
        "import code_forge.mutation_config as mc; "
        "mc.DEFAULT_MUTATION_TIMEOUT = 7; mc.DEFAULT_TEST_TIMEOUT = 11; "
        "import importlib, code_forge.mutation as m; "
        "importlib.reload(m); import inspect; "
        "p = inspect.signature(m.run_mutation).parameters; "
        "assert p['timeout'].default == 7 and p['baseline_timeout'].default == 11; "
        "q = inspect.signature(m.launch_detached_mutation).parameters; "
        "assert q['timeout'].default == 7 and q['baseline_timeout'].default == 11; "
        "import code_forge.factories as fc; importlib.reload(fc); "
        "f = inspect.signature(fc._MissingMutmutRunner.__call__).parameters; "
        "assert f['timeout'].default == 7 and f['baseline_timeout'].default == 11; "
        "mc.DEFAULT_TEST_TIMEOUT = 13; "
        "import code_forge.fixval as fx, code_forge.baseline_guard as bg; "
        "importlib.reload(bg); importlib.reload(m); importlib.reload(fx); "
        "assert fx._run_baseline_guard is bg._run_baseline_guard; "
        "assert m._run_baseline_guard is bg._run_baseline_guard; "
        "assert inspect.signature(fx.run_fixval).parameters['baseline_timeout'].default == 13; "
        "assert inspect.signature(bg._run_baseline_guard).parameters['timeout'].default == 13"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    subprocess.run([sys.executable, "-c", script], check=True, env=env, timeout=30)
    import ast

    from code_forge import fixval

    assert fixval.DEFAULT_FIXVAL_REVERT_TIMEOUT == 600

    for function in (
        fixval._test_reverted_candidate,
        fixval._reverted_run,
        fixval.run_overfit_guard,
    ):
        assert inspect.signature(function).parameters["timeout"].default == 600

    tree = ast.parse(Path(fixval.__file__).read_text(encoding="utf-8"))
    defaults = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in {
            "_test_reverted_candidate",
            "_reverted_run",
            "run_overfit_guard",
        }:
            positional = (
                list(zip(node.args.args[-len(node.args.defaults) :], node.args.defaults, strict=True))
                if node.args.defaults
                else []
            )
            pairs = positional + list(zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True))
            defaults[node.name] = [
                ast.unparse(value) for arg, value in pairs if arg.arg == "timeout" and value is not None
            ]
    assert defaults == {
        "_test_reverted_candidate": ["DEFAULT_FIXVAL_REVERT_TIMEOUT"],
        "_reverted_run": ["DEFAULT_FIXVAL_REVERT_TIMEOUT"],
        "run_overfit_guard": ["DEFAULT_FIXVAL_REVERT_TIMEOUT"],
    }


def test_mutation_test_command_validates_shape_and_missing_key():
    from code_forge.mutation_config import mutation_test_command

    assert mutation_test_command({"mutation_command": ["python3"]}) == ["python3"]
    assert mutation_test_command({"command": ["pytest"]}) == ["pytest"]
    with pytest.raises(ValueError, match="required"):
        mutation_test_command({})
    for key in ("command", "mutation_command"):
        for value in ([], "pytest", ["pytest", 3], None):
            with pytest.raises(ValueError, match=key):
                mutation_test_command({key: value})


def test_mutation_baseline_timeout_validates_and_uses_shared_default():
    from code_forge import mutation_config

    with patch("code_forge.mutation_config.DEFAULT_TEST_TIMEOUT", 7):
        assert mutation_config.mutation_baseline_timeout({"command": ["pytest"]}) == 7
    assert (
        mutation_config.mutation_baseline_timeout({"command": ["pytest"], "timeout_seconds": 2400})
        == 2400
    )
    assert (
        mutation_config.mutation_baseline_timeout(
            {
                "command": ["pytest"],
                "timeout_seconds": 2400,
                "mutation_baseline_timeout_seconds": 600,
            }
        )
        == 600
    )
    for key in ("timeout_seconds", "mutation_baseline_timeout_seconds"):
        for invalid in (True, False, 0, -1, "bad", 1.5, None):
            with pytest.raises(ValueError, match=key):
                mutation_config.mutation_baseline_timeout({"command": ["pytest"], key: invalid})
