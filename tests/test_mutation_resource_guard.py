# SPDX-License-Identifier: Apache-2.0
"""Resource guards and pytest collection boundaries for the mutmut mirror.

Regression coverage for the OOM-killed review service (2026-09-15): mutmut
>=3.4 defaults --max-children to os.cpu_count(), so on a 16-core host the
per-mutant loop fanned out to 16 concurrent full-suite pytest processes
(6.3G memory peak, systemd Result=oom-kill). These tests pin the cap, the
RLIMIT_AS backstop, the integration-test exclusion, and the detached
launcher's forwarding of both guards.
"""

import ast
import json
import os
import pathlib
import subprocess
import sys
from unittest.mock import patch

import pytest

from code_forge.disposition import Disposition
from code_forge._mutation_workspace import MutationWorkspaceError
from tests.mutation_result_fixture import write_inventory
from code_forge.mutation import (
    _DEFAULT_MAX_CHILDREN_CAP,
    _build_mutmut_config,
    _effective_max_children,
    _exclude_unmirrorable_tests,
    _memory_limit_bytes,
    _mirror_collection_options,
    _nested_pytest_config,
    launch_detached_mutation,
    run_mutation,
)


def _run_calls(mock_run):
    """Return the mutmut 'run' invocation captured by the mocked subprocess."""
    runs = [
        call[0][0]
        for call in mock_run.call_args_list
        if isinstance(call[0][0], list) and len(call[0][0]) >= 2 and call[0][0][1] == "run"
    ]
    assert len(runs) == 1, f"expected exactly one mutmut run call, got {runs!r}"
    return runs[0]


def _run_mutation_guarded(
    tmp_path,
    mock_run,
    *,
    check_mirror=None,
    baseline_cmd=None,
    on_baseline=None,
    expect_errors=False,
    **kwargs,
):
    def execute(argv, **kwargs):
        if on_baseline is not None and argv and argv[0] == "pytest":
            on_baseline()
        if "run" in argv:
            if check_mirror is not None:
                check_mirror(tmp_path / "mutants")
            write_inventory(tmp_path, "src/pkg/mod.py")
        output = "pkg.mod.x_example__mutmut_1: killed" if "results" in argv else ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    mock_run.side_effect = execute
    with (
        patch("code_forge.mutation.shutil.which", return_value="/usr/bin/mutmut"),
        patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
    ):
        findings, errors = run_mutation(
            ["src/pkg/mod.py"], baseline_cmd or ["pytest", "-q"], cwd=tmp_path, **kwargs
        )
    if expect_errors:
        return findings, errors
    assert errors == []
    assert findings == []
    return _run_calls(mock_run)


def test_mirror_accepts_native_pytest_options(tmp_path):
    config = b'[tool.pytest]\ntestpaths = ["tests"]\nparametrize_long_str_id_strategy = "disallow"\n'
    expected = "testpaths = tests\nparametrize_long_str_id_strategy = disallow\n"
    assert _mirror_collection_options(tmp_path, config, ["pytest"]) == expected
    assert (
        _mirror_collection_options(tmp_path, config + b"[tool.pytest.ini_options]\n", ["pytest"])
        == expected
    )


def test_mirror_does_not_copy_shadowed_patterns(tmp_path):
    config = b'[tool.pytest.ini_options]\nnorecursedirs = "tests/archive"\n'
    assert _mirror_collection_options(tmp_path, config, ["python", "-m", "unittest"]) == ""
    (tmp_path / "custom.ini").write_text("[pytest]\nnorecursedirs = custom\n", encoding="utf-8")
    assert (
        _mirror_collection_options(tmp_path, config, ["pytest", "-c", "custom.ini"])
        == "norecursedirs = custom\n"
    )
    assert (
        _mirror_collection_options(tmp_path, config, ["pytest", "--config-file=custom.ini"])
        == "norecursedirs = custom\n"
    )
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(tmp_path, config, ["pytest", "-c", "missing.ini"])
    (tmp_path / "tox.ini").write_text("[pytest]\ntestpaths = other\n", encoding="utf-8")
    assert _mirror_collection_options(tmp_path, config, ["pytest"]) == "norecursedirs = tests/archive\n"
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert _mirror_collection_options(tmp_path, config, ["pytest"]) == ""


def test_mirror_preserves_source_setup_cfg_when_overwritten(tmp_path):
    original = (
        "[tool:pytest]\n"
        "python_files = check_*.py\n"
        "pythonpath = src\n"
        "norecursedirs = tests/archive\n"
        "testpaths = tests\n"
        "markers =\n"
        "    slow: slow tests\n"
        "addopts = --strict-markers\n"
    )
    (tmp_path / "setup.cfg").write_text(original, encoding="utf-8")
    seen = {}

    def check_mirror(mirror):
        seen["live_setup"] = (tmp_path / "setup.cfg").read_text(encoding="utf-8")
        seen["ini"] = (mirror / "pytest.ini").read_text(encoding="utf-8")

    with patch("code_forge.mutation.run_owned_command") as mock_run:
        _run_mutation_guarded(tmp_path, mock_run, check_mirror=check_mirror)
    assert "# managed-by-code-forge-mutation" in seen["live_setup"]
    ini = seen["ini"]
    assert "pythonpath = . src\n" in ini
    assert "python_files = 'check_*.py'\n" in ini
    assert "norecursedirs = tests/archive\n" in ini
    assert "testpaths = tests\n" in ini
    assert "markers = slow: slow tests\n" in ini
    assert "addopts = -p mutation_child_env\n" in ini
    assert "--strict-markers" not in ini
    assert (tmp_path / "setup.cfg").read_text(encoding="utf-8") == original


def test_mirror_rejects_symlink_and_out_of_root_configs(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "outside.ini"
    outside.write_text("[pytest]\nnorecursedirs = outside\n", encoding="utf-8")
    (root / "pytest.ini").symlink_to(outside)
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(root, b"", ["pytest"])
    (root / "pytest.ini").unlink()
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(root, b"", ["pytest", "-c", "../outside.ini"])
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(root, b"", ["pytest", "-c", str(outside)])
    (root / "link.ini").symlink_to(outside)
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(root, b"", ["pytest", "-c", "link.ini"])
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(root, b"", ["pytest", "-c", "missing.ini"])
    (root / "custom.txt").write_text("[pytest]\n", encoding="utf-8")
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(root, b"", ["pytest", "-c", "custom.txt"])
    (root / "sub").mkdir()
    (root / "sub" / "nested.ini").write_text("[pytest]\n", encoding="utf-8")
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(root, b"", ["pytest", "-c", "sub/nested.ini"])
    (root / "custom.ini").write_text("[pytest]\n", encoding="utf-8")
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(root, b"", ["pytest", "-c", "sub/../custom.ini"])


def test_mirror_rejects_unsafe_addopts_and_escaping_paths(tmp_path):
    with pytest.raises(MutationWorkspaceError) as error:
        _mirror_collection_options(tmp_path, b'[tool.pytest]\naddopts = ["private-input"]', ["pytest"])
    assert "private-input" not in str(error.value)
    for settings in (
        b'addopts = "--ignore=tests/slow.py"',
        b'addopts = "-p evil"',
        b'addopts = "tests/only.py"',
        b'pythonpath = ["../outside"]',
        b'norecursedirs = ["../outside"]',
        b'asyncio_mode = "bogus"',
        b'asyncio_default_fixture_loop_scope = "bogus"',
        b'markers = ["# comment"]',
    ):
        with pytest.raises(MutationWorkspaceError):
            _mirror_collection_options(tmp_path, b"[tool.pytest.ini_options]\n" + settings, ["pytest"])


def test_mirror_preserves_plugin_path_and_rejects_split_records(tmp_path):
    config = b'[tool.pytest.ini_options]\nmarkers = ["example: pythonpath = src"]\n'
    (tmp_path / "pyproject.toml").write_bytes(config)

    def check(mirror):
        assert "\npythonpath = .\n" in (mirror / "pytest.ini").read_text(encoding="utf-8")

    with patch("code_forge.mutation.run_owned_command") as mock_run:
        _run_mutation_guarded(tmp_path, mock_run, check_mirror=check)
    for name in ("markers", "python_files", "testpaths"):
        raw = f'[tool.pytest]\n{name} = ["foo\\u2028bar"]\n'.encode()
        with pytest.raises(MutationWorkspaceError):
            _mirror_collection_options(tmp_path, raw, ["pytest"])


def test_mirror_uses_snapshot_for_explicit_config(tmp_path):
    for name in ("setup.cfg", "pyproject.toml"):
        with (
            patch("code_forge.mutation.shutil.which", return_value="/usr/bin/mutmut"),
            patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
            patch("code_forge.mutation.run_owned_command") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            _, errors = run_mutation(["src/pkg/mod.py"], ["pytest", "-c", name], cwd=tmp_path)
        assert any("missing explicit pytest configuration" in err for err in errors)
        assert all("run" not in call.args[0] for call in run.call_args_list)
        with patch("code_forge.mutation.run_owned_command") as run:
            path = tmp_path / name
            path.touch()
            _run_mutation_guarded(tmp_path, run, baseline_cmd=["pytest", "-c", name])
            assert path.read_bytes() == b""
            path.unlink()
    (tmp_path / "setup.cfg").write_text("[tool:pytest]\ntestpaths = replacement\n")
    options = _mirror_collection_options(
        tmp_path, b"", ["pytest", "-c", "setup.cfg"], setup_cfg=b"[tool:pytest]\ntestpaths = tests\n"
    )
    assert options == "testpaths = tests\n"
    with patch.dict(sys.modules, {"iniconfig": None}), pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(tmp_path, b"", ["pytest"])


def test_mirror_respects_config_precedence(tmp_path):
    (tmp_path / "setup.cfg").write_text("[tool:pytest]\nnorecursedirs = setup\n", encoding="utf-8")
    assert _mirror_collection_options(tmp_path, b"", ["pytest"]) == "norecursedirs = setup\n"
    (tmp_path / "tox.ini").write_text("[pytest]\nnorecursedirs = tox\n", encoding="utf-8")
    assert _mirror_collection_options(tmp_path, b"", ["pytest"]) == "norecursedirs = tox\n"
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nnorecursedirs = ["pyproject"]\n', encoding="utf-8"
    )
    assert _mirror_collection_options(tmp_path, None, ["pytest"]) == "norecursedirs = pyproject\n"
    (tmp_path / "pytest.ini").write_text("[pytest]\nnorecursedirs = ini\n", encoding="utf-8")
    assert _mirror_collection_options(tmp_path, None, ["pytest"]) == "norecursedirs = ini\n"
    (tmp_path / "pytest.toml").write_text('[pytest]\nnorecursedirs = ["toml"]\n', encoding="utf-8")
    assert _mirror_collection_options(tmp_path, None, ["pytest"]) == "norecursedirs = toml\n"
    (tmp_path / "pytest.toml").unlink()
    (tmp_path / "pytest.ini").unlink()
    (tmp_path / ".pytest.ini").write_text("[pytest]\nnorecursedirs = dotini\n", encoding="utf-8")
    assert _mirror_collection_options(tmp_path, None, ["pytest"]) == "norecursedirs = dotini\n"
    (tmp_path / ".pytest.toml").write_text('[pytest]\nnorecursedirs = ["dottoml"]\n', encoding="utf-8")
    assert _mirror_collection_options(tmp_path, None, ["pytest"]) == "norecursedirs = dottoml\n"
    (tmp_path / "custom.toml").write_text('[pytest]\nnorecursedirs = ["customtoml"]\n', encoding="utf-8")
    assert (
        _mirror_collection_options(tmp_path, None, ["pytest", "-c", "custom.toml"])
        == "norecursedirs = customtoml\n"
    )
    for name in (
        "pytest.ini",
        ".pytest.ini",
        "pytest.toml",
        ".pytest.toml",
        "tox.ini",
        "pyproject.toml",
    ):
        (tmp_path / name).unlink(missing_ok=True)
    (tmp_path / "setup.cfg").write_text("[pytest]\nnorecursedirs = bad\n", encoding="utf-8")
    with pytest.raises(MutationWorkspaceError):
        _mirror_collection_options(tmp_path, b"", ["pytest"])


def test_mirror_strips_explicit_config_from_mutmut_selection(tmp_path):
    (tmp_path / "custom.ini").write_text("[pytest]\nnorecursedirs = custom\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nnorecursedirs = ["pyproject"]\n', encoding="utf-8"
    )
    seen = {}

    def check_mirror(mirror):
        seen["ini"] = (mirror / "pytest.ini").read_text(encoding="utf-8")
        seen["mutmut_cfg"] = (tmp_path / "setup.cfg").read_text(encoding="utf-8")

    with patch("code_forge.mutation.run_owned_command") as mock_run:
        _run_mutation_guarded(
            tmp_path,
            mock_run,
            check_mirror=check_mirror,
            baseline_cmd=["pytest", "-q", "-c", "custom.ini"],
        )
    assert "norecursedirs = custom\n" in seen["ini"]
    assert "pyproject" not in seen["ini"]
    assert "custom.ini" not in seen["mutmut_cfg"]
    assert "\n    -c\n" not in seen["mutmut_cfg"]


def test_mirror_supports_safe_collection_options(tmp_path):
    config = (
        b"[tool.pytest.ini_options]\n"
        b'python_files = ["check_*.py"]\n'
        b'python_classes = ["Check*"]\n'
        b'python_functions = ["check_*"]\n'
        b'pythonpath = ["src"]\n'
        b'markers = ["slow: slow tests", "api(level): api tests"]\n'
        b'asyncio_mode = "auto"\n'
        b'asyncio_default_fixture_loop_scope = "function"\n'
        b'addopts = "-q --strict-markers"\n'
    )
    options = _mirror_collection_options(tmp_path, config, ["pytest"])
    assert "python_files = 'check_*.py'\n" in options
    assert "python_classes = 'Check*'\n" in options
    assert "python_functions = 'check_*'\n" in options
    assert "pythonpath = . src\n" in options
    assert "markers = slow: slow tests\n    api(level): api tests\n" in options
    assert "asyncio_mode = auto\n" in options
    assert "asyncio_default_fixture_loop_scope = function\n" in options
    assert "addopts" not in options
    assert "--strict-markers" not in options
    fixture_scope = _mirror_collection_options(
        tmp_path,
        b'[tool.pytest]\nasyncio_default_fixture_loop_scope = "fixture-scope"\n',
        ["pytest"],
    )
    assert "asyncio_default_fixture_loop_scope = fixture-scope\n" in fixture_scope


def test_mirror_collects_custom_python_patterns(tmp_path):
    project = tmp_path / "pyproject.toml"
    project.write_text(
        "[tool.pytest.ini_options]\n"
        'python_files = ["check_*.py"]\n'
        'python_classes = ["Check*"]\n'
        'python_functions = ["check_*"]\n'
        'markers = ["slow: slow tests", "api(level): api tests"]\n'
        'testpaths = ["tests"]\n',
        encoding="utf-8",
    )

    def collect(mirror):
        tests = mirror / "tests"
        tests.mkdir()
        (tests / "check_demo.py").write_text(
            "import pytest\n"
            "@pytest.mark.slow\n"
            "class CheckThing:\n"
            "    def check_works(self): pass\n"
            "def check_other(): pass\n"
            "def test_ignored(): pass\n",
            encoding="utf-8",
        )
        import iniconfig

        parsed = iniconfig.IniConfig(str(mirror / "pytest.ini")).sections["pytest"]
        assert parsed["markers"].splitlines() == ["slow: slow tests", "api(level): api tests"]
        result = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "--collect-only", "-q"],
            cwd=mirror,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
            env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
        )
        assert [line for line in result.stdout.splitlines() if "::" in line] == [
            "tests/check_demo.py::CheckThing::check_works",
            "tests/check_demo.py::check_other",
        ]

    with patch("code_forge.mutation.run_owned_command") as mock_run:
        _run_mutation_guarded(tmp_path, mock_run, check_mirror=collect)


def test_mirror_rejects_invalid_collection_settings(tmp_path):
    for settings in (
        b'testpaths = ["../other"]',
        b'testpaths = ["/srv/external"]',
        b'parametrize_long_str_id_strategy = "typo"',
        b"testpaths = [",
        b'testpaths = "tests"',
        b'testpaths = ["tests"]\n[tool.pytest.ini_options]\nnorecursedirs = ["archive"]',
    ):
        with pytest.raises(MutationWorkspaceError):
            _mirror_collection_options(tmp_path, b"[tool.pytest]\n" + settings, ["pytest"])


def test_mirror_rejects_multiline_pattern_before_launch(tmp_path):
    project = tmp_path / "pyproject.toml"
    original = b'[tool.pytest.ini_options]\nnorecursedirs = ["archive\\naddopts = -x"]\n'
    project.write_bytes(original)
    with (
        patch("code_forge.mutation.shutil.which", return_value="/usr/bin/mutmut"),
        patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
        patch("code_forge.mutation.run_owned_command") as run,
    ):
        run.return_value = subprocess.CompletedProcess([], 0, "", "")
        _, errors = run_mutation(["src/pkg/mod.py"], ["pytest"], cwd=tmp_path)
    assert any("norecursedirs" in error for error in errors)
    assert all("run" not in call.args[0] for call in run.call_args_list)
    assert project.read_bytes() == original


def test_mirror_parses_quoted_patterns_and_empty_override(tmp_path):
    config = b"[tool.pytest.ini_options]\nnorecursedirs = \"'a b' *.tmp\"\n"
    assert _mirror_collection_options(tmp_path, config, ["pytest"]) == "norecursedirs = 'a b' '*.tmp'\n"
    config = b"[tool.pytest.ini_options]\nnorecursedirs = []\n"
    options = _mirror_collection_options(tmp_path, config, ["pytest"])
    assert options == "norecursedirs = \n"
    assert _mirror_collection_options(tmp_path, b"[project]\n", ["pytest"]) == ""
    # Without the explicit override pytest skips build/ by default.
    (tmp_path / "pytest.ini").write_text("[pytest]\n" + options, encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build/test_live.py").write_text("def test_live(): pass\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "--collect-only", "-q"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
    )
    assert "build/test_live.py::test_live" in result.stdout.splitlines()


def test_mirror_keeps_pyproject_collection_boundary(tmp_path):
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[tool.pytest.ini_options]\nnorecursedirs = ["tests/archive", "tests/old cases"]\n'
        'testpaths = ["tests"]\nparametrize_long_str_id_strategy = "legacy"\n'
        'addopts = "--strict-markers"\n',
        encoding="utf-8",
    )

    def collect(mirror):
        (mirror / "test_outside.py").write_text("def test_outside(): pass\n", encoding="utf-8")
        tests = mirror / "tests"
        tests.mkdir()
        for folder in ("archive", "old cases", "live"):
            (tests / folder).mkdir()
            (tests / folder / f"test_{folder.split()[0]}.py").write_text(
                "import pytest\n@pytest.mark.parametrize('value', ['x' * 120])\n"
                "def test_example(value): pass\n",
                encoding="utf-8",
            )
        result = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "--collect-only", "-q"],
            cwd=mirror,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
            env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
        )
        assert [line for line in result.stdout.splitlines() if "::" in line] == [
            "tests/live/test_live.py::test_example[" + "x" * 120 + "]"
        ]
        ini = (mirror / "pytest.ini").read_text(encoding="utf-8")
        assert "--strict-markers" not in ini
        assert "-p mutation_child_env" in ini
        assert "parametrize_long_str_id_strategy = legacy" in ini

    with patch("code_forge.mutation.run_owned_command") as mock_run:
        _run_mutation_guarded(tmp_path, mock_run, check_mirror=collect)


@pytest.mark.parametrize(
    ("initial", "command", "drift"),
    [
        ("pytest.ini", ["pytest", "-q"], "pytest.ini"),
        (None, ["pytest", "-q"], "pytest.ini"),
        ("setup.cfg", ["pytest", "-q"], "pytest.ini"),
        ("custom.ini", ["pytest", "-q", "-c", "custom.ini"], "custom.ini"),
        ("custom.ini", ["pytest", "-q", "-c=custom.ini"], "custom.ini"),
        ("pyproject.toml", ["pytest", "-q"], "pyproject.toml"),
    ],
    ids=["content", "created", "precedence", "explicit", "explicit-equals", "pyproject"],
)
def test_mirror_stops_on_pytest_config_drift_after_baseline(tmp_path, initial, command, drift):
    archive = "[pytest]\nnorecursedirs = tests/archive\n"
    live = "[pytest]\nnorecursedirs = tests/live\n"
    if initial == "setup.cfg":
        (tmp_path / initial).write_text(
            "[tool:pytest]\nnorecursedirs = tests/archive\n", encoding="utf-8"
        )
    elif initial == "pyproject.toml":
        (tmp_path / initial).write_text(
            '[tool.pytest.ini_options]\nnorecursedirs = ["tests/archive"]\n', encoding="utf-8"
        )
    elif initial is not None:
        (tmp_path / initial).write_text(archive, encoding="utf-8")

    def change():
        changed = (
            '[tool.pytest.ini_options]\nnorecursedirs = ["tests/live"]\n'
            if drift == "pyproject.toml"
            else live
        )
        (tmp_path / drift).write_text(changed, encoding="utf-8")

    with patch("code_forge.mutation.run_owned_command") as mock_run:
        findings, errors = _run_mutation_guarded(
            tmp_path,
            mock_run,
            baseline_cmd=command,
            on_baseline=change,
            expect_errors=True,
        )
    assert findings
    assert any("pytest configuration changed during baseline" in error for error in errors)
    assert all("run" not in call.args[0] for call in mock_run.call_args_list)
    assert not (tmp_path / "mutants").exists()


def test_mirror_ignores_nested_pytest_configuration(tmp_path):
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\ntestpaths = tests\nnorecursedirs = tests/archive\n", encoding="utf-8"
    )
    nested = tmp_path / "tests" / "nested"
    nested.mkdir(parents=True)
    nested_config = "[pytest]\nnorecursedirs = tests/nested\npython_files = check_*.py\n"
    (nested / "pytest.ini").write_text(nested_config, encoding="utf-8")
    (nested / "test_nested.py").write_text("def test_nested(): pass\n", encoding="utf-8")
    seen = {}

    def check_mirror(mirror):
        seen["ini"] = (mirror / "pytest.ini").read_text(encoding="utf-8")
        target = mirror / "tests" / "nested"
        target.mkdir(parents=True)
        (target / "pytest.ini").write_text(nested_config, encoding="utf-8")
        (target / "test_nested.py").write_text("def test_nested(): pass\n", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "--collect-only", "-q"],
            cwd=mirror,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
            env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
        )
        seen["collected"] = [line for line in result.stdout.splitlines() if "::" in line]

    def rewrite_nested():
        (nested / "pytest.ini").write_text(
            "[pytest]\nnorecursedirs = tests/other\npython_files = other_*.py\n",
            encoding="utf-8",
        )

    with patch("code_forge.mutation.run_owned_command") as mock_run:
        _run_mutation_guarded(tmp_path, mock_run, check_mirror=check_mirror, on_baseline=rewrite_nested)
    assert "tests/archive" in seen["ini"]
    assert "tests/nested" not in seen["ini"]
    assert "check_*.py" not in seen["ini"]
    assert "tests/other" not in seen["ini"]
    assert "other_*.py" not in seen["ini"]
    assert seen["collected"] == ["tests/nested/test_nested.py::test_nested"]


@pytest.fixture
def nested_pytest_project(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\npython_files = test_*.py\n", encoding="utf-8")
    nested = tmp_path / "tests" / "nested"
    nested.mkdir(parents=True)
    (nested / "pytest.ini").write_text("[pytest]\npython_files = check_*.py\n", encoding="utf-8")
    (nested / "test_nested.py").write_text("def test_nested(): pass\n", encoding="utf-8")
    (nested / "check_extra.py").write_text("def test_extra(): pass\n", encoding="utf-8")
    return tmp_path


def test_positional_nested_pytest_config_is_rejected_with_real_collection(
    nested_pytest_project,
):
    tmp_path = nested_pytest_project
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""}

    def collect(*args):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "--collect-only", "-q", *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
            env=env,
        )
        return [line for line in result.stdout.splitlines() if "::" in line]

    cases = [
        (
            ["pytest", "-q", "tests/nested"],
            ("tests/nested",),
            ["check_extra.py::test_extra"],
        ),
        (
            ["pytest", "-q", "-c", "pytest.ini", "tests/nested"],
            ("-c", "pytest.ini", "tests/nested"),
            ["tests/nested/test_nested.py::test_nested"],
        ),
        (
            ["pytest", "-q", "-c=pytest.ini", "tests/nested"],
            ("-c=pytest.ini", "tests/nested"),
            ["tests/nested/test_nested.py::test_nested"],
        ),
    ]
    for command, collect_args, expected in cases:
        assert collect(*collect_args) == expected
        with patch("code_forge.mutation.run_owned_command") as mock_run:
            findings, errors = _run_mutation_guarded(
                tmp_path, mock_run, baseline_cmd=command, expect_errors=True
            )
        assert findings
        assert any(
            "nested pytest configuration would be selected: tests/nested/pytest.ini" in error
            for error in errors
        )
        assert all("run" not in call.args[0] for call in mock_run.call_args_list)
        assert not (tmp_path / "mutants").exists()


def test_nested_pytest_config_accepts_same_file_different_nodes(tmp_path):
    (tmp_path / "test_x.py").write_text("def test_one(): pass\ndef test_two(): pass\n", encoding="utf-8")
    assert (
        _nested_pytest_config(tmp_path, ["pytest", "test_x.py::test_one", "test_x.py::test_two"]) is None
    )


def test_nested_pytest_config_checks_every_ancestor_and_rejects_symlinks(tmp_path):
    nested = tmp_path / "tests" / "nested"
    deep = nested / "deep"
    deep.mkdir(parents=True)
    (nested / "pytest.ini").write_text("[pytest]\npython_files = check_*.py\n", encoding="utf-8")
    (deep / "test_x.py").write_text("def test_one(): pass\n", encoding="utf-8")
    assert (
        _nested_pytest_config(tmp_path, ["pytest", "tests/nested/deep/test_x.py::test_one"])
        == "tests/nested/pytest.ini"
    )
    real = tmp_path / "real"
    real.mkdir()
    (real / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (real / "test_x.py").write_text("def test_one(): pass\n", encoding="utf-8")
    (tmp_path / "tests" / "linked").symlink_to(real, target_is_directory=True)
    linked = _nested_pytest_config(tmp_path, ["pytest", "tests/linked/test_x.py::test_one"])
    assert linked is not None
    assert "linked" not in linked


def test_positional_nested_pytest_config_created_during_baseline_is_rejected(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\npython_files = test_*.py\n", encoding="utf-8")
    nested = tmp_path / "tests" / "nested"
    nested.mkdir(parents=True)
    (nested / "test_nested.py").write_text("def test_nested(): pass\n", encoding="utf-8")

    def create_nested():
        (nested / "pytest.ini").write_text("[pytest]\npython_files = check_*.py\n", encoding="utf-8")

    with patch("code_forge.mutation.run_owned_command") as mock_run:
        findings, errors = _run_mutation_guarded(
            tmp_path,
            mock_run,
            baseline_cmd=["pytest", "-q", "tests/nested"],
            on_baseline=create_nested,
            expect_errors=True,
        )
    assert findings
    assert any(
        "nested pytest configuration would be selected: tests/nested/pytest.ini" in error
        for error in errors
    )
    assert all("run" not in call.args[0] for call in mock_run.call_args_list)
    assert not (tmp_path / "mutants").exists()


def test_run_mutation_caps_max_children_by_default(tmp_path):
    with patch("code_forge.mutation.run_owned_command") as mock_run:
        argv = _run_mutation_guarded(tmp_path, mock_run)
    idx = argv.index("--max-children")
    value = int(argv[idx + 1])
    assert value == min((os.cpu_count() or 4), _DEFAULT_MAX_CHILDREN_CAP)
    assert value <= _DEFAULT_MAX_CHILDREN_CAP


def test_explicit_max_children_wins(tmp_path):
    with patch("code_forge.mutation.run_owned_command") as mock_run:
        argv = _run_mutation_guarded(tmp_path, mock_run, max_children=7)
    assert int(argv[argv.index("--max-children") + 1]) == 7


def test_env_overrides_default_children_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_MUTATION_MAX_CHILDREN", "2")
    assert _effective_max_children(None) == 2
    with patch("code_forge.mutation.run_owned_command") as mock_run:
        argv = _run_mutation_guarded(tmp_path, mock_run)
    assert int(argv[argv.index("--max-children") + 1]) == 2


def test_run_mutation_sets_rlimit_as_backstop(tmp_path):
    limit = 256 * 1024**2
    with patch("code_forge.mutation.run_owned_command") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with (
            patch("code_forge.mutation.shutil.which", return_value="/usr/bin/mutmut"),
            patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
        ):
            run_mutation(
                ["src/pkg/mod.py"],
                ["pytest", "-q"],
                cwd=tmp_path,
                memory_limit_bytes=limit,
            )

    run_call = next(
        call
        for call in mock_run.call_args_list
        if isinstance(call[0][0], list) and call[0][0][1:2] == ["run"]
    )
    assert run_call[1]["memory_limit_bytes"] == limit


def test_memory_limit_param_beats_default():
    assert _memory_limit_bytes(256 * 1024**2) == 256 * 1024**2


def test_memory_limit_env_in_mb(monkeypatch):
    monkeypatch.setenv("FORGE_MUTATION_MEMORY_LIMIT_MB", "128")
    assert _memory_limit_bytes(None) == 128 * 1024**2


def test_effective_children_clamps_minimum():
    assert _effective_max_children(0) == 1
    assert _effective_max_children(-5) == 1


def test_selection_appends_integration_exclusion():
    selection = _exclude_unmirrorable_tests(["-q", "--ignore=tests/test_x.py"])
    assert selection[-2:] == ["-m", "not integration and not source_scan"]


def test_selection_combines_existing_marker_expr():
    selection = _exclude_unmirrorable_tests(["-q", "-m", "slow"])
    assert selection[selection.index("-m") + 1] == ("(slow) and (not integration and not source_scan)")


def test_selection_excludes_source_scanning_tests():
    """Tests that grep the source tree read mutmut's mirror there.

    The mirror holds one rewritten variant per mutation, so a mutated
    string literal reads as the violation such a scan forbids, reported
    at a line number past the end of the real file.
    """
    selection = _exclude_unmirrorable_tests(["-q"])
    marker_expr = selection[selection.index("-m") + 1]
    assert "not source_scan" in marker_expr


def test_build_mutmut_config_excludes_integration(tmp_path):
    (tmp_path / "src").mkdir()
    config = _build_mutmut_config(["src/pkg/mod.py"], ["pytest", "-q"])
    lines = config.splitlines()
    idx = lines.index("pytest_add_cli_args_test_selection=-q")
    assert lines[idx + 1] == "    -m"
    assert lines[idx + 2] == "    not integration and not source_scan"


def test_detached_script_forwards_resource_guards(tmp_path, run_detached_payload):
    captured = {}

    def spawn(args, **kwargs):
        captured["script"] = args[2]
        return type("Child", (), {"pid": 4321, "wait": lambda self, timeout=None: 0})()

    result_path = tmp_path / "result.json"
    with patch("code_forge.mutation.subprocess.Popen", side_effect=spawn):
        assert (
            launch_detached_mutation(
                ["source.py"],
                ["pytest"],
                tmp_path,
                result_path,
                max_children=3,
                memory_limit_bytes=64 * 1024**2,
            )
            is True
        )

    # The payload now serializes survivor details (fingerprint, file, ...),
    # so the stub must be a real finding, not a bare attribute bag.
    from code_forge.state import StateFinding

    finding = StateFinding(
        id="mutant-x",
        fingerprint="mutant:x",
        source="MUTANT",
        disposition=Disposition.CONFIRMED,
        file="source.py",
        line_range=[1, 1],
        description="survived",
    )

    def measured(**kwargs):
        kwargs["_evidence"]["baseline_passed"] = True
        return [finding], []

    with patch("code_forge.mutation.run_mutation", side_effect=measured) as run:
        run_detached_payload(captured["script"])
    _, kwargs = run.call_args
    assert kwargs["max_children"] == 3
    assert kwargs["memory_limit_bytes"] == 64 * 1024**2
    data = json.loads(result_path.read_text())
    assert data["status"] == "done"
    assert data["survivors"] == ["mutant-x"]


@pytest.mark.source_scan
class TestRepoGateConfigIsTracked:
    """This repo's own gate.yaml must ship its mutation-mirror needs.

    The mirror only carries source_paths, so a test that opens a file by
    path needs its directory in also_copy. These entries each came
    from a real mutation-gate failure; keeping them in a gitignored local
    file meant a fresh clone hit the same failures again.
    """

    def _gate_path(self):
        return pathlib.Path(__file__).resolve().parent.parent / ".code-forge" / "gate.yaml"

    def test_gate_yaml_is_committed(self):
        assert self._gate_path().is_file(), "the gate config is part of the repo, not a local artifact"

    def test_also_copy_carries_every_path_loading_directory(self):
        from code_forge.gate_check import load_gate_config

        also_copy = load_gate_config(self._gate_path())["test"]["also_copy"]
        for needed in (
            "scripts/",
            "cli/",
            "fixtures/",
            "docs/",
            "qualification/",
            ".github/workflows/",
            "README.md",
            "README.zh-CN.md",
            "CONTRIBUTING.md",
        ):
            assert needed in also_copy, (
                "%s holds files tests open by path; without it the "
                "mutation gate dies with FileNotFoundError" % needed
            )


def test_review_forwards_skip_globs_from_gate_config():
    """The review path must carry the glob keys, not just the mutation API.

    Every skip/include test below this line drives run_mutation directly,
    so all of them stayed green while machine.py read gate.yaml without
    ever looking up mutation_skip_globs -- the keys parsed, validated
    against the schema, and were dropped one call short of the runner.
    A gate.yaml skip list that silently does nothing is worse than none:
    the run reports PASS over mutants nobody meant to score.
    """
    source = pathlib.Path(__import__("code_forge.machine", fromlist=["x"]).__file__).read_text()
    tree = ast.parse(source)
    ci = next(
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_run_ci"
    )
    launch = next(
        node
        for node in ast.walk(ci)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "launch_detached_mutation"
    )
    forwarded = {keyword.arg: keyword.value for keyword in launch.keywords}
    # #134/#139: the globs come from the trusted source (baseline revision or
    # an outside config), never straight from the reviewed tree's test_config.
    trusted_targets = set()
    for node in ast.walk(ci):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "_trusted_mutation_globs"
        ):
            for target in node.targets:
                if isinstance(target, ast.Tuple):
                    trusted_targets.update(elt.id for elt in target.elts if isinstance(elt, ast.Name))
    for key in ("mutation_skip_globs", "mutation_include_globs"):
        assert key in trusted_targets, f"machine.py never resolves {key} from trusted config"
        assert isinstance(forwarded.get(key), ast.Name) and forwarded[key].id == key, (
            f"{key} is read but not passed to launch_detached_mutation"
        )


def test_address_space_adapter_forwards_to_the_shared_limiter(monkeypatch):
    from code_forge import mutation as mutation_module

    recorded = []
    monkeypatch.setattr(mutation_module, "limit_address_space", recorded.append)
    mutation_module._limit_address_space(1048576)
    assert recorded == [1048576]


@pytest.mark.parametrize(
    ("version", "expected"),
    [("8.4.2", "tests_legacy"), ("9.2.0", "tests_modern")],
    ids=["pytest8", "pytest9"],
)
def test_mutation_mirror_binds_runtime_config_precedence(tmp_path, version, expected):
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests_legacy\n", encoding="utf-8")
    (tmp_path / "pytest.toml").write_text('[pytest]\ntestpaths = ["tests_modern"]\n', encoding="utf-8")
    probes = []

    def execute(argv, **kwargs):
        if "--version" in argv:
            probes.append(kwargs["env"]["PATH"])
            return subprocess.CompletedProcess(argv, 0, f"pytest {version}\n", "")
        if "run" in argv:
            assert f"testpaths = {expected}\n" in (tmp_path / "mutants/pytest.ini").read_text()
            write_inventory(tmp_path, "src/pkg/mod.py")
        output = "pkg.mod.x_example__mutmut_1: killed" if "results" in argv else ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    with (
        patch("code_forge.mutation.shutil.which", return_value="/usr/bin/mutmut"),
        patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
        patch("code_forge.mutation.run_owned_command", side_effect=execute) as run,
    ):
        findings, errors = run_mutation(["src/pkg/mod.py"], ["pytest"], cwd=tmp_path)
    assert findings == errors == []
    _run_calls(run)
    assert len(probes) == 2
    assert probes[0] == probes[1]


@pytest.mark.parametrize(
    ("version_before", "version_after", "dotini"),
    [
        ("pytest 8.4.2\n", "pytest 9.2.0\n", False),
        ("pytest 8.4.2\n", "", False),
        ("pytest 7.0.0\n", "pytest 7.0.0\n", False),
        ("pytest 7.0.0\n", "pytest 7.0.0\n", True),
    ],
    ids=["changed", "unknown", "unsupported", "unsupported-dotini"],
)
def test_mutation_mirror_refuses_unbound_runtime_version(
    tmp_path, version_before, version_after, dotini
):
    if dotini:
        (tmp_path / ".pytest.ini").write_text("[pytest]\ntestpaths = legacy\n", encoding="utf-8")
    else:
        (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = legacy\n", encoding="utf-8")
        (tmp_path / "pytest.toml").write_text('[pytest]\ntestpaths = ["modern"]\n', encoding="utf-8")
    versions = iter((version_before, version_after))

    def execute(argv, **kwargs):
        output = next(versions) if "--version" in argv else ""
        assert "run" not in argv
        return subprocess.CompletedProcess(argv, 0, output, "")

    with patch("code_forge.mutation.run_owned_command", side_effect=execute):
        findings, errors = run_mutation(["src/pkg/mod.py"], ["pytest"], cwd=tmp_path)
    assert findings
    assert any("cannot bind version-dependent configuration" in error for error in errors)
    assert not (tmp_path / "mutants").exists()


def test_mutation_mirror_uses_retry_environment_for_version_probe(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = legacy\n", encoding="utf-8")
    (tmp_path / "pytest.toml").write_text('[pytest]\ntestpaths = ["modern"]\n', encoding="utf-8")
    probes = []
    venv = str(tmp_path / "missing-runner")

    def execute(argv, **kwargs):
        if "--version" in argv:
            inherited = kwargs["env"].get("VIRTUAL_ENV")
            probes.append(inherited)
            version = "9.2.0" if inherited else "8.4.2"
            return subprocess.CompletedProcess(argv, 0, f"pytest {version}\n", "")
        if "run" in argv:
            assert "testpaths = legacy\n" in (tmp_path / "mutants/pytest.ini").read_text()
            assert "VIRTUAL_ENV" not in kwargs["env"]
            write_inventory(tmp_path, "src/pkg/mod.py")
        output = "pkg.mod.x_example__mutmut_1: killed" if "results" in argv else ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    with (
        patch("code_forge.mutation.shutil.which", return_value="/usr/bin/mutmut"),
        patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
        patch("code_forge.mutation.run_owned_command", side_effect=execute) as run,
        patch(
            "code_forge.mutation._run_baseline_guard",
            side_effect=[("needs_strip_retry", [], []), ("passed", [], [])],
        ) as guard,
    ):
        findings, errors = run_mutation(
            ["src/pkg/mod.py"],
            ["pytest"],
            cwd=tmp_path,
            _subprocess_env={**os.environ, "VIRTUAL_ENV": venv, "PATH": venv + "/bin:/usr/bin"},
        )
    assert findings == errors == []
    assert probes == [venv, None, None]
    assert guard.call_args_list[0].args[1]["VIRTUAL_ENV"] == venv
    assert "VIRTUAL_ENV" not in guard.call_args_list[1].args[1]
    _run_calls(run)


@pytest.mark.parametrize(
    "addopts", ["-c alternative.ini", "--config-file=alternative.ini", "-calternative.ini"]
)
def test_mutation_mirror_refuses_environment_config_selector(tmp_path, addopts):
    (tmp_path / "alternative.ini").write_text("[pytest]\ntestpaths = alternative\n", encoding="utf-8")
    with patch("code_forge.mutation.run_owned_command") as run:
        findings, errors = run_mutation(
            ["src/pkg/mod.py"],
            ["pytest"],
            cwd=tmp_path,
            _subprocess_env={**os.environ, "PYTEST_ADDOPTS": addopts},
        )
    assert findings
    assert any("configuration from PYTEST_ADDOPTS is unsupported" in error for error in errors)
    run.assert_not_called()
    assert not (tmp_path / "mutants").exists()


def test_mutation_mirror_detects_drift_in_legacy_selected_config(tmp_path):
    legacy = tmp_path / "pytest.ini"
    legacy.write_text("[pytest]\ntestpaths = legacy\n", encoding="utf-8")
    (tmp_path / "pytest.toml").write_text('[pytest]\ntestpaths = ["modern"]\n', encoding="utf-8")

    def execute(argv, **kwargs):
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, "pytest 8.4.2\n", "")
        if "pytest" in argv:
            legacy.write_text("[pytest]\ntestpaths = changed\n", encoding="utf-8")
        assert "run" not in argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    with (
        patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
        patch("code_forge.mutation.run_owned_command", side_effect=execute),
    ):
        findings, errors = run_mutation(["src/pkg/mod.py"], ["pytest"], cwd=tmp_path)
    assert findings
    assert any("pytest configuration changed during baseline" in error for error in errors)
    assert not (tmp_path / "mutants").exists()


@pytest.mark.parametrize(
    ("modern_name", "legacy_name"),
    [("pytest.toml", "pytest.ini"), (".pytest.toml", "pytest.ini"), ("pyproject.toml", "tox.ini")],
    ids=["toml", "dot-toml", "native-pyproject"],
)
def test_mutation_mirror_matches_real_runtime_collection(tmp_path, modern_name, legacy_name):
    """Exercise the real baseline and mirror collectors with the installed pytest."""
    import shutil
    from pathlib import Path

    (tmp_path / legacy_name).write_text("[pytest]\ntestpaths = tests_legacy\n", encoding="utf-8")
    table = "tool.pytest" if modern_name == "pyproject.toml" else "pytest"
    (tmp_path / modern_name).write_text(f'[{table}]\ntestpaths = ["tests_modern"]\n', encoding="utf-8")
    for name in ("legacy", "modern"):
        directory = tmp_path / f"tests_{name}"
        directory.mkdir()
        (directory / f"test_{name}.py").write_text(f"def test_{name}(): pass\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "def pytest_collection_finish(session):\n"
        '    print("CONFIG_NAME=" + session.config.inipath.name)\n',
        encoding="utf-8",
    )
    # Ensure the subprocess imports the same actual pytest package, including
    # when the compatibility suite is itself run with an older pytest.
    runner = tmp_path / "pytest"
    runner.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(Path(pytest.__file__).parent.parent)!r})\n"
        "import pytest\n"
        "raise SystemExit(pytest.main())\n",
        encoding="utf-8",
    )
    prefix = [sys.executable, "-B", str(runner)]
    args = ["--collect-only", "-p", "no:cacheprovider", "-q", "-s"]
    cmd = [*prefix, *args]
    legs = []

    def collect(result):
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        return (
            [line for line in lines if line.startswith("CONFIG_NAME=")],
            [line for line in lines if "::test_" in line],
        )

    def execute(argv, **kwargs):
        if argv[: len(prefix)] == prefix:
            result = subprocess.run(argv, **kwargs)
            if argv == cmd:
                legs.append(collect(result))
            return result
        if "run" in argv:
            mirror = tmp_path / "mutants"
            for name in ("tests_legacy", "tests_modern"):
                shutil.copytree(tmp_path / name, mirror / name)
            shutil.copyfile(tmp_path / "conftest.py", mirror / "conftest.py")
            mirror_run = subprocess.run(
                cmd,
                cwd=mirror,
                env=kwargs["env"],
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            legs.append(collect(mirror_run))
            write_inventory(tmp_path, "src/pkg/mod.py")
        output = "pkg.mod.x_example__mutmut_1: killed" if "results" in argv else ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    with (
        patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
        patch("code_forge.mutation.run_owned_command", side_effect=execute) as run,
    ):
        findings, errors = run_mutation(
            ["src/pkg/mod.py"],
            cmd,
            cwd=tmp_path,
            _subprocess_env={
                **os.environ,
                "PYTEST_ADDOPTS": "",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
    assert findings == errors == []
    _run_calls(run)
    assert len(legs) == 4
    modern = int(pytest.__version__.split(".", 1)[0]) >= 9
    label = "modern" if modern else "legacy"
    baseline_cfg = modern_name if modern else legacy_name
    nodes = [f"tests_{label}/test_{label}.py::test_{label}"]
    assert legs[:3] == [([f"CONFIG_NAME={baseline_cfg}"], nodes)] * 3
    assert legs[3] == (["CONFIG_NAME=pytest.ini"], nodes)


@pytest.mark.parametrize(
    ("config", "table"),
    [
        ("custom.toml", "pytest"),
        ("custom.toml", "tool.pytest"),
        ("custom.toml", "tool.pytest.ini_options"),
        ("pytest.toml", "pytest"),
        (".pytest.toml", "pytest"),
        ("pyproject.toml", "pytest"),
        ("custom.ini", "pytest"),
    ],
    ids=[
        "arbitrary-pytest",
        "arbitrary-native",
        "arbitrary-ini",
        "dedicated",
        "hidden",
        "pyproject-name",
        "explicit-ini",
    ],
)
def test_explicit_config_real_runtime_collection(tmp_path, config, table):
    """Compare actual -c collector with the generated INI, not a mocked version."""
    import shutil
    from pathlib import Path

    content = f'[{table}]\ntestpaths = ["tests_selected"]\n'
    if config.endswith(".ini"):
        content = "[pytest]\ntestpaths = tests_selected\n"
    (tmp_path / config).write_text(content, encoding="utf-8")
    for name in ("selected", "other"):
        directory = tmp_path / f"tests_{name}"
        directory.mkdir()
        (directory / f"test_{name}.py").write_text(f"def test_{name}(): pass\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "def pytest_collection_finish(session):\n"
        '    print("CONFIG_NAME=" + session.config.inipath.name)\n'
        '    print("ROOT_NAME=" + session.config.rootpath.name)\n'
        '    print("NODES=" + repr([item.nodeid for item in session.items]))\n',
        encoding="utf-8",
    )
    runner = tmp_path / "pytest"
    runner.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(Path(pytest.__file__).parent.parent)!r})\n"
        "import pytest\n"
        "raise SystemExit(pytest.main())\n",
        encoding="utf-8",
    )
    prefix = [sys.executable, "-B", str(runner)]
    args = ["--collect-only", "-p", "no:cacheprovider", "-q", "-s"]
    cmd = [*prefix, "-c", config, *args]
    legs = []

    def collect(result):
        assert result.returncode == 0, result.stderr
        return [
            line
            for line in result.stdout.splitlines()
            if line.startswith(("CONFIG_NAME=", "ROOT_NAME=", "NODES="))
        ]

    def execute(argv, **kwargs):
        if argv[: len(prefix)] == prefix:
            result = subprocess.run(argv, **kwargs)
            if argv == cmd:
                legs.append(collect(result))
            return result
        if "run" in argv:
            mirror = tmp_path / "mutants"
            for name in ("tests_selected", "tests_other"):
                shutil.copytree(tmp_path / name, mirror / name)
            shutil.copyfile(tmp_path / "conftest.py", mirror / "conftest.py")
            assert "-c" not in (tmp_path / "setup.cfg").read_text().split()
            result = subprocess.run(
                [*prefix, *args],
                cwd=mirror,
                env=kwargs["env"],
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            legs.append(collect(result))
            write_inventory(tmp_path, "src/pkg/mod.py")
        output = "pkg.mod.x_example__mutmut_1: killed" if "results" in argv else ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    with (
        patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
        patch("code_forge.mutation.run_owned_command", side_effect=execute) as run,
    ):
        findings, errors = run_mutation(
            ["src/pkg/mod.py"],
            cmd,
            cwd=tmp_path,
            _subprocess_env={
                **os.environ,
                "PYTEST_ADDOPTS": "",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
    assert findings == errors == []
    _run_calls(run)
    assert len(legs) == 4
    version = tuple(int(x) for x in pytest.__version__.split(".")[:2])
    selected = (
        config.endswith(".ini")
        or table == "tool.pytest.ini_options"
        or (table == "tool.pytest" and version >= (9, 0))
        or (config in ("pytest.toml", ".pytest.toml") and version >= (9, 0))
        or (config == "custom.toml" and table == "pytest" and version >= (9, 2))
    )
    nodes = (
        ["tests_selected/test_selected.py::test_selected"]
        if selected
        else [
            "tests_other/test_other.py::test_other",
            "tests_selected/test_selected.py::test_selected",
        ]
    )
    assert legs[:3] == [[f"CONFIG_NAME={config}", f"ROOT_NAME={tmp_path.name}", f"NODES={nodes!r}"]] * 3
    assert legs[3] == ["CONFIG_NAME=pytest.ini", "ROOT_NAME=mutants", f"NODES={nodes!r}"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("9.2.0rc1", "9.2.0rc1"),
        ("9.2.0+vendor", "9.2.0+vendor"),
        ("9.3.0", "9.3.0"),
        ("9.1.1", "9.2.0"),
    ],
    ids=["prerelease", "vendor", "unqualified-minor", "changed-minor"],
)
def test_explicit_custom_toml_refuses_unbound_minor(tmp_path, before, after):
    (tmp_path / "custom.toml").write_text('[pytest]\ntestpaths = ["selected"]\n')
    versions = iter((before, after))

    def execute(argv, **kwargs):
        output = f"pytest {next(versions)}\n" if "--version" in argv else ""
        assert "run" not in argv
        return subprocess.CompletedProcess(argv, 0, output, "")

    with patch("code_forge.mutation.run_owned_command", side_effect=execute):
        findings, errors = run_mutation(
            ["src/pkg/mod.py"], ["pytest", "-c", "custom.toml"], cwd=tmp_path
        )
    assert findings
    assert any("cannot bind" in error for error in errors)
    assert not (tmp_path / "mutants").exists()


def test_explicit_custom_toml_previous_minor_rechecks_bytes(tmp_path):
    path = tmp_path / "custom.toml"
    path.write_text('[pytest]\ntestpaths = ["selected"]\n')

    def execute(argv, **kwargs):
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, "pytest 9.1.1\n", "")
        if "pytest" in argv:
            path.write_text('[pytest]\ntestpaths = ["changed"]\n')
        assert "run" not in argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    with (
        patch("code_forge.mutation._resolve_mutmut_invocation", return_value=["mutmut"]),
        patch("code_forge.mutation.run_owned_command", side_effect=execute),
    ):
        findings, errors = run_mutation(
            ["src/pkg/mod.py"], ["pytest", "-c", "custom.toml"], cwd=tmp_path
        )
    assert findings
    assert any("pytest configuration changed during baseline" in error for error in errors)
    assert not (tmp_path / "mutants").exists()


def test_explicit_custom_toml_mixed_style_version_contract(tmp_path):
    from code_forge.mutation import _pytest_config_variants, _select_pytest_snapshot

    config = tmp_path / "custom.toml"
    config.write_text('[pytest]\ntestpaths = ["new"]\n[tool.pytest]\ntestpaths = ["old"]\n')
    variants = _pytest_config_variants(tmp_path, None, None, ["pytest", "-c", config.name])
    snapshot, legacy, custom_native = _select_pytest_snapshot(variants, "9.1.1", "9.1.1")
    assert snapshot[2] == ("toml", {"testpaths": ["old"]})
    assert not legacy and not custom_native
    with pytest.raises(MutationWorkspaceError, match="cannot use both"):
        _select_pytest_snapshot(variants, "9.2.0", "9.2.0")
