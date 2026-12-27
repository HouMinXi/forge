# SPDX-License-Identifier: Apache-2.0
"""The commit gate must measure the staged source and tests, not the checkout."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from code_forge import cli, mutation
from code_forge.disposition import Disposition
from code_forge.exit_codes import EXIT_CLI_ERROR, EXIT_FAIL, EXIT_PASS
from code_forge.git import git_diff, write_tree
from code_forge.install_hooks import generate_hook_content
from code_forge.receipt import write_receipts
from code_forge.source import compute_source_hash
from code_forge.state import StateFinding

STAGED_SOURCE = b"def add_one(x):\n    return x + 7\n"
STAGED_TEST = b"from calc import add_one\n\n\ndef test_step():\n    assert add_one(2) == 9\n"
WEAK_TEST = b"from calc import add_one\n\n\ndef test_step():\n    assert isinstance(add_one(2), int)\n"
UNSTAGED_TEST = b"raise AssertionError('unstaged test executed')\n"
MUTANT = "calc.x_add_one__mutmut_1"


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, timeout=10).stdout


@pytest.fixture
def staged(tmp_path, monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("GIT_") or name == "FORGE_TEST_CONFIG_ROOT":
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q", "--template=")
    git(root, "config", "user.name", "Owned fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    for name in ("src", "tests", ".code-forge"):
        (root / name).mkdir()
    (root / "src/calc.py").write_bytes(b"def add_one(x):\n    return x + 1\n")
    (root / "tests/test_calc.py").write_bytes(b"def test_baseline():\n    assert True\n")
    (root / ".gitattributes").write_text("tests/test_calc.py export-ignore\n")
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["src"]\n')
    gate = root / ".code-forge/gate.yaml"
    gate.write_text(yaml.safe_dump({"test": {"command": ["python3", "-m", "pytest", "-q"]}}))
    git(root, "add", "--", "src", "tests", ".code-forge/gate.yaml", ".gitattributes", "pyproject.toml")
    git(root, "commit", "-qm", "Owned fixture baseline")
    (root / "src/calc.py").write_bytes(STAGED_SOURCE)
    (root / "tests/test_calc.py").write_bytes(STAGED_TEST)
    git(root, "add", "--", "src", "tests")
    (root / "src/calc.py").write_bytes(b"def add_one(x):\n    return x + 99\n")
    (root / "tests/test_calc.py").write_bytes(UNSTAGED_TEST)
    (root / "src/unstaged.py").write_bytes(b"raise AssertionError('unstaged import')\n")
    monkeypatch.chdir(root)
    return root


def invoke_staged(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["code-forge", "mutation-check", "--head", "INDEX"])
    return cli.main()


def measured(evidence, status="killed"):
    evidence.update(baseline_passed=True, completed_measurement=True, inventory={MUTANT: status})


def test_runs_from_staged_blobs_and_uses_the_baseline_policy(staged, tmp_path, monkeypatch):
    index = staged / ".git/index"
    alternate = tmp_path / "author-index"
    alternate.write_bytes(index.read_bytes())
    monkeypatch.setenv("GIT_INDEX_FILE", str(alternate))
    (staged / ".code-forge/gate.yaml").write_text(
        'test:\n  command: ["false"]\n  mutation_skip_globs: ["*.py"]\n'
    )
    git(staged, "add", "--", ".code-forge/gate.yaml")
    original = alternate.read_bytes()
    seen = []

    def run(diff_files, baseline_cmd, *, cwd, _evidence, **kwargs):
        seen.append(cwd)
        assert cwd != staged and not cwd.is_relative_to(staged)
        assert diff_files == ["src/calc.py"]
        assert baseline_cmd == ["python3", "-m", "pytest", "-q"]
        assert (cwd / "src/calc.py").read_bytes() == STAGED_SOURCE
        assert (cwd / "tests/test_calc.py").read_bytes() == STAGED_TEST
        assert not (cwd / "src/unstaged.py").exists()
        assert not (cwd / ".git").exists()
        assert "GIT_INDEX_FILE" not in kwargs["_subprocess_env"]
        measured(_evidence)
        return [], []

    monkeypatch.setattr(mutation, "run_mutation", run)
    assert invoke_staged(monkeypatch) == EXIT_PASS
    assert len(seen) == 1 and not seen[0].exists()
    assert alternate.read_bytes() == original
    assert git(staged, "show", ":src/calc.py") == STAGED_SOURCE
    assert (staged / "tests/test_calc.py").read_bytes() == UNSTAGED_TEST


def test_staged_index_uses_the_diff_scoped_command_and_baseline_timeout(staged, tmp_path, monkeypatch):
    policy = tmp_path / "policy"
    (policy / ".code-forge").mkdir(parents=True)
    (policy / ".code-forge/gate.yaml").write_text(
        'test:\n  command: ["false"]\n'
        "  timeout_seconds: 2400\n"
        '  mutation_command: ["python3", "-m", "pytest", "tests/test_calc.py", "-q"]\n'
        "  mutation_baseline_timeout_seconds: 600\n"
    )
    monkeypatch.setenv("FORGE_TEST_CONFIG_ROOT", str(policy))
    seen = []

    def run(diff_files, baseline_cmd, *, cwd, _evidence, **kwargs):
        seen.append((baseline_cmd, kwargs["baseline_timeout"]))
        assert diff_files == ["src/calc.py"]
        assert (cwd / "src/calc.py").read_bytes() == STAGED_SOURCE
        measured(_evidence)
        return [], []

    monkeypatch.setattr(mutation, "run_mutation", run)
    assert invoke_staged(monkeypatch) == EXIT_PASS
    assert seen == [(["python3", "-m", "pytest", "tests/test_calc.py", "-q"], 600)]


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        pytest.param(
            '  mutation_command: ["python3", "-m", "pytest", "tests/test_calc.py", "-q"]\n',
            (["python3", "-m", "pytest", "tests/test_calc.py", "-q"], 2400),
            id="command-only",
        ),
        pytest.param(
            "  mutation_baseline_timeout_seconds: 600\n",
            (["python3", "-m", "pytest", "-q"], 600),
            id="timeout-only",
        ),
    ],
)
def test_staged_index_mutation_command_and_timeout_have_independent_defaults(
    staged, tmp_path, monkeypatch, extra, expected
):
    policy = tmp_path / "policy"
    (policy / ".code-forge").mkdir(parents=True)
    (policy / ".code-forge/gate.yaml").write_text(
        'test:\n  command: ["python3", "-m", "pytest", "-q"]\n  timeout_seconds: 2400\n' + extra
    )
    monkeypatch.setenv("FORGE_TEST_CONFIG_ROOT", str(policy))
    seen = []

    def run(diff_files, baseline_cmd, *, cwd, _evidence, **kwargs):
        seen.append((baseline_cmd, kwargs["baseline_timeout"]))
        measured(_evidence)
        return [], []

    monkeypatch.setattr(mutation, "run_mutation", run)
    assert invoke_staged(monkeypatch) == EXIT_PASS
    assert seen == [expected]


@pytest.mark.parametrize("already_committed", [False, True])
def test_submodule_contents_are_not_read_from_the_checkout(staged, monkeypatch, already_committed):
    head = git(staged, "rev-parse", "HEAD").decode().strip()
    git(staged, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor/lib")
    if already_committed:
        git(staged, "commit", "-qm", "Record the submodule fixture")
        git(staged, "add", "--", "src/calc.py")
    vendor = staged / "vendor/lib"
    vendor.mkdir(parents=True)
    (vendor / "unstaged.py").write_bytes(UNSTAGED_TEST)
    index_before = git(staged, "ls-files", "--stage", "-z")
    seen = []

    def run(diff_files, baseline_cmd, *, cwd, _evidence, **kwargs):
        seen.append(cwd)
        assert (cwd / "vendor/lib").is_dir()
        assert list((cwd / "vendor/lib").iterdir()) == []
        assert (cwd / "src/calc.py").read_bytes() == git(staged, "show", ":src/calc.py")
        measured(_evidence)
        return [], []

    monkeypatch.setattr(mutation, "run_mutation", run)
    assert invoke_staged(monkeypatch) == EXIT_PASS
    assert len(seen) == 1
    assert git(staged, "ls-files", "--stage", "-z") == index_before
    assert (vendor / "unstaged.py").read_bytes() == UNSTAGED_TEST


@pytest.mark.parametrize("selection", ["non-python", "tests-only", "policy"])
def test_skipped_measurement_reports_why(staged, monkeypatch, capsys, tmp_path, selection):
    from code_forge.staged_mutation import StagedMeasurement

    monkeypatch.setattr(
        mutation, "run_mutation", lambda *_a, **_kw: pytest.fail("no source selected for mutation")
    )
    if selection == "non-python":
        git(staged, "reset", "-q", "HEAD", "--", "src/calc.py", "tests/test_calc.py")
        (staged / "src/entry.sh").write_text("#!/bin/sh\nexit 0\n")
        git(staged, "add", "--", "src/entry.sh")
        reason = "no staged Python changes"
    elif selection == "tests-only":
        git(staged, "reset", "-q", "HEAD", "--", "src/calc.py")
        reason = "only test paths changed"
    else:
        policy = tmp_path / "policy"
        (policy / ".code-forge").mkdir(parents=True)
        (policy / ".code-forge/gate.yaml").write_text(
            'test:\n  command: ["false"]\n  mutation_skip_globs: ["*.py", "src/**", "tests/**"]\n'
        )
        monkeypatch.setenv("FORGE_TEST_CONFIG_ROOT", str(policy))
        reason = "all staged Python files excluded by trusted policy"
    checked = []
    original = StagedMeasurement.check_current

    def check(subject):
        checked.append(subject.tree)
        original(subject)

    monkeypatch.setattr(StagedMeasurement, "check_current", check)
    assert invoke_staged(monkeypatch) == EXIT_PASS
    assert checked
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.strip() == f"code-forge: staged mutation not required: {reason}"


def test_empty_inventory_is_identified_and_still_rejected(staged, monkeypatch, capsys):
    def run(*args, _evidence, **kwargs):
        _evidence.update(baseline_passed=True, completed_measurement=True, inventory={})
        return [], []

    monkeypatch.setattr(mutation, "run_mutation", run)
    assert invoke_staged(monkeypatch) == EXIT_FAIL
    output = capsys.readouterr()
    assert output.out == ""
    assert "no mutant inventory was produced" in output.err
    assert "staged mutation completed" not in output.err


@pytest.mark.parametrize(
    "result", ["empty", "no-inventory", "unfinished", "survivor", "timeout", "engine-error"]
)
def test_selected_python_requires_a_valid_clean_measurement(staged, monkeypatch, result):
    def run(*args, _evidence, **kwargs):
        if result == "survivor":
            measured(_evidence, "survived")
            return [
                StateFinding(
                    id="mutant-" + MUTANT,
                    fingerprint=MUTANT,
                    source="MUTANT",
                    disposition=Disposition.CONFIRMED,
                    file="src/calc.py",
                    line_range=[2, 2],
                    description="The staged test did not catch the mutant",
                )
            ], []
        if result == "timeout":
            measured(_evidence, "timeout")
        if result == "no-inventory":
            _evidence.update(baseline_passed=True, completed_measurement=True, inventory={})
        if result == "unfinished":
            _evidence.update(
                baseline_passed=True, completed_measurement=False, inventory={MUTANT: "killed"}
            )
        return [], ["engine did not start"] if result == "engine-error" else []

    monkeypatch.setattr(mutation, "run_mutation", run)
    assert invoke_staged(monkeypatch) == EXIT_FAIL


def test_index_changed_by_another_process_cannot_pass(staged, monkeypatch):
    def run(*args, _evidence, **kwargs):
        git(staged, "add", "--", "src/calc.py")
        measured(_evidence)
        return [], []

    monkeypatch.setattr(mutation, "run_mutation", run)
    assert invoke_staged(monkeypatch) == EXIT_FAIL


def _track_git(monkeypatch):
    popen = subprocess.Popen
    attempts = []

    def track_git(command, *args, **kwargs):
        if Path(command[0]).name in {"git", "git.exe"}:
            attempts.append(command[1:])
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", track_git)
    return attempts


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(("mutation-check", "--head", "INDEX"), id="mutation-index"),
        pytest.param(("mutation-check", "--head", "WORKING"), id="mutation-working"),
        pytest.param(("verify", "--head", "INDEX"), id="verify-index"),
        pytest.param(("verify", "--head", "WORKING"), id="verify-working"),
    ],
)
def test_missing_git_is_a_cli_error_for_index_working_and_verify(
    staged, tmp_path, monkeypatch, capsys, argv
):
    """A missing git binary is an invocation error, not a failed measurement."""
    empty = tmp_path / "no-git"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    working = argv == ("mutation-check", "--head", "WORKING")
    if working:
        attempts = _track_git(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["code-forge", *argv])
    assert cli.main() == EXIT_CLI_ERROR
    output = capsys.readouterr()
    assert output.out == ""
    assert "git" in output.err.lower()
    if working:
        assert attempts == [["rev-parse", "HEAD"]]
        assert output.err.splitlines() == ["code-forge: mutation-check: git not found"]


def test_diff_file_measurement_never_reads_head(staged, monkeypatch, tmp_path, capsys):
    patch = tmp_path / "change.patch"
    patch.write_bytes(git(staged, "diff", "HEAD", "--", "src/calc.py"))
    attempts = _track_git(monkeypatch)
    measured_paths = []

    def record_measurement(*, diff_files, **kwargs):
        measured_paths.extend(diff_files)
        return [], []

    monkeypatch.setattr(mutation, "run_mutation", record_measurement)
    monkeypatch.setattr(sys, "argv", ["code-forge", "mutation-check", "--diff", str(patch)])
    assert cli.main() == EXIT_PASS
    assert "mutation-check: PASS" in capsys.readouterr().err
    assert measured_paths == ["src/calc.py"]
    assert attempts == []


def test_non_git_oserror_during_index_measurement_is_still_fail(staged, tmp_path, monkeypatch, capsys):
    """An OSError other than a missing git binary stays a measurement failure."""
    bin_dir = tmp_path / "blocked-git"
    bin_dir.mkdir()
    blocked = bin_dir / "git"
    blocked.write_bytes(b"")
    blocked.chmod(0o600)
    monkeypatch.setenv("PATH", str(bin_dir))

    assert invoke_staged(monkeypatch) == EXIT_FAIL
    output = capsys.readouterr()
    assert output.out == ""
    assert "staged mutation completed" not in output.err


def test_non_git_file_not_found_error_is_still_a_measurement_failure(staged, monkeypatch):
    from code_forge import staged_mutation
    from code_forge.staged_mutation import (
        StagedGitUnavailable,
        StagedMutationError,
        measure_index,
    )

    def missing_other_file(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "not-git")

    monkeypatch.setattr(staged_mutation, "resolve_git_ref", missing_other_file)
    with pytest.raises(StagedMutationError) as caught:
        measure_index(staged, config_root=None, timeout=60)
    assert not isinstance(caught.value, StagedGitUnavailable)
    assert invoke_staged(monkeypatch) == EXIT_FAIL


def test_index_measurement_failure_with_git_available_is_still_fail(
    staged, tmp_path, monkeypatch, capsys
):
    """A real INDEX failure with git present stays exit 1."""
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    assert invoke_staged(monkeypatch) == EXIT_FAIL
    output = capsys.readouterr()
    assert output.out == ""
    assert "staged mutation completed" not in output.err


@pytest.mark.parametrize("declared", [False, True])
def test_generated_hook_blocks_when_staged_mutation_has_no_proof(
    staged, monkeypatch, tmp_path, declared
):
    calls = tmp_path / "calls"
    calls.write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "code-forge"
    wrapper.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n'
        'case "$1" in mutation-check) exit 2 ;; review) exit 5 ;; *) exit 0 ;; esac\n'
    )
    wrapper.chmod(0o700)
    hook = tmp_path / "hook"
    hook.write_text(generate_hook_content(shlex.quote(str(wrapper)) + " gate-check", None))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("FORGE_ALLOW_NO_BACKEND", "1")
    if declared:
        monkeypatch.setenv("FORGE_COMMIT_CLASS", "docs")
    else:
        monkeypatch.delenv("FORGE_COMMIT_CLASS", raising=False)
    result = subprocess.run(["/bin/sh", str(hook)], cwd=staged, capture_output=True, timeout=15)
    assert "mutation-check --head INDEX" in calls.read_text().splitlines()
    assert result.returncode != 0


def test_chained_hook_cannot_change_the_candidate_after_measurement(staged, tmp_path, monkeypatch):
    base = git(staged, "rev-parse", "HEAD")
    wrapper = tmp_path / "code-forge"
    wrapper.write_text("#!/bin/sh\nexit 0\n")
    wrapper.chmod(0o700)
    chain = tmp_path / "format-and-stage"
    chain.write_text("#!/bin/sh\ngit add -- src/calc.py\n")
    chain.chmod(0o700)
    hooks = staged / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "pre-commit"
    hook.write_text(generate_hook_content(shlex.quote(str(wrapper)) + " gate-check", chain))
    hook.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.delenv("FORGE_COMMIT_CLASS", raising=False)

    commit = subprocess.run(
        ["git", "commit", "-m", "Change the calculator"],
        cwd=staged,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert git(staged, "show", ":src/calc.py") == (staged / "src/calc.py").read_bytes()
    assert commit.returncode != 0, commit.stderr
    assert "index changed" in commit.stderr
    assert git(staged, "rev-parse", "HEAD") == base


def _require_working_mutmut():
    """Skip when mutmut cannot actually collect, not just when it is absent.

    mutmut 3.8 reads item._nodeid, which pytest 9.2 renamed to nodeid, so
    collect_stats dies with "failed to collect stats" even though the
    mutmut script is on PATH. A skip here keeps that known environment
    incompatibility from being reported as a defect in this hook.
    """
    if shutil.which("mutmut") is None:
        pytest.skip("mutmut not installed")
    _mutmut_collects()


def _mutmut_collects():
    """Return True when mutmut can collect tests in a throwaway project."""
    probe_dir = tempfile.mkdtemp(prefix="mutmut-probe-")
    try:
        root = Path(probe_dir)
        (root / "src").mkdir()
        (root / "tests").mkdir()
        (root / "src/calc.py").write_text("def add_one(x):\n    return x + 7\n")
        (root / "tests/test_calc.py").write_text(
            "from calc import add_one\n\n\ndef test_step():\n    assert add_one(2) == 9\n"
        )
        (root / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\npythonpath = ["src"]\n'
            '[tool.mutmut]\npaths_to_mutate = ["src/calc.py"]\n'
        )
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        run = subprocess.run(
            [sys.executable, "-m", "mutmut", "run"],
            cwd=probe_dir,
            capture_output=True,
            text=True,
            timeout=300,
            env=env,
        )
        if run.returncode == 0:
            return True
        pytest.skip(
            "mutmut cannot collect tests in this environment: %s"
            % (run.stderr.strip() or run.stdout.strip())[:300]
        )
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


@pytest.mark.parametrize("result", ["killed", "survived", "failed-baseline", "missing-receipts"])
def test_installed_commit_hook_uses_staged_receipts_and_native_mutation(staged, tmp_path, result):
    _require_working_mutmut()
    base = git(staged, "rev-parse", "HEAD").decode().strip()
    test = staged / "tests/test_calc.py"
    staged_test = {
        "survived": WEAK_TEST,
        "failed-baseline": STAGED_TEST.replace(b"== 9", b"== 8"),
    }.get(result, STAGED_TEST)
    if staged_test != STAGED_TEST:
        test.write_bytes(staged_test)
        git(staged, "add", "--", "tests/test_calc.py")
        test.write_bytes(STAGED_TEST.replace(b"== 9", b"== 101"))
    else:
        test.write_bytes(WEAK_TEST)

    excerpts = [
        {"file": name, "start_line": 1, "end_line": content.count(b"\n"), "content": content.decode()}
        for name, content in (("src/calc.py", STAGED_SOURCE), ("tests/test_calc.py", staged_test))
    ]
    if result != "missing-receipts":
        tree = write_tree(staged)
        assert tree is not None
        diff = git_diff(base, tree, [], staged)
        reviewer_excerpts = [
            dict(excerpt, pass_name=name)
            for name in ("qodo", "expert", "adversarial")
            for excerpt in excerpts
        ]
        for cycle in range(3):
            write_receipts(
                staged / ".code-forge/receipts",
                cycle,
                [],
                compute_source_hash(git_diff=diff),
                [],
                staged,
                diff_text=diff,
                reviewer_excerpts=reviewer_excerpts,
                manifest="declared",
            )

    bin_dir = tmp_path / "bin"
    config = tmp_path / "config"
    bin_dir.mkdir()
    config.mkdir()
    launcher = bin_dir / "code-forge"
    launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m code_forge "$@"\n')
    launcher.chmod(0o700)
    backend = bin_dir / "claude"
    response = json.dumps({"findings": [], "code_excerpts": excerpts})
    backend.write_text(f"#!/bin/sh\ncat > /dev/null\nprintf '%s\\n' {shlex.quote(response)}\n")
    backend.chmod(0o700)
    (config / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "backends": {
                    "fixture": {
                        "type": "cli",
                        "command": "claude",
                        "model": "fixture",
                        "default": True,
                    }
                }
            }
        )
    )
    (staged / ".code-forge/tools.yaml").write_text(
        yaml.safe_dump(
            {
                "tools": {
                    "ruff": {
                        "command": "ruff check --output-format=sarif",
                        "file_patterns": ["*.py"],
                        "output_format": "sarif",
                    }
                }
            }
        )
    )
    env = {
        "PATH": os.pathsep.join((str(bin_dir), str(Path(sys.executable).parent), os.defpath)),
        "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1]),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "FORGE_CONFIG_DIR": str(config),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }
    install = subprocess.run(
        [launcher, "install-hooks"], cwd=staged, env=env, capture_output=True, text=True, timeout=20
    )
    assert install.returncode == 0, install.stderr
    commit = subprocess.run(
        ["git", "commit", "-m", "Change the calculator"],
        cwd=staged,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    if result == "killed":
        assert commit.returncode == 0, commit.stderr
        assert "staged mutation completed" in commit.stderr
        assert git(staged, "show", "HEAD:src/calc.py") == STAGED_SOURCE
        assert git(staged, "show", "HEAD:tests/test_calc.py") == STAGED_TEST
    else:
        assert commit.returncode != 0, commit.stderr
        expected = {
            "survived": "surviving mutant(s)",
            "failed-baseline": "baseline failed",
            "missing-receipts": "missing receipts:",
        }[result]
        assert expected in commit.stderr, commit.stderr
        if result == "failed-baseline":
            assert "code-forge: mutation-check:" in commit.stderr
            assert "staged mutation completed" not in commit.stderr
        assert git(staged, "rev-parse", "HEAD").decode().strip() == base
    assert test.read_bytes() != git(staged, "show", ":tests/test_calc.py")
    assert (staged / "src/calc.py").read_bytes() != STAGED_SOURCE


def test_trusted_gate_without_a_test_section_is_a_refusal_not_a_crash(staged, monkeypatch):
    """A trusted gate.yaml with no test section must not leak a raw ValueError."""
    from code_forge.staged_mutation import StagedMutationError, measure_index

    (staged / ".code-forge/gate.yaml").write_text(yaml.safe_dump({"outlet": "subprocess"}))
    git(staged, "add", "-f", "--", ".code-forge/gate.yaml")
    git(staged, "commit", "-qm", "gate without test section")
    (staged / "src/calc.py").write_text("def add_one(x):\n    return x + 2\n")
    git(staged, "add", "--", "src/calc.py")
    monkeypatch.chdir(staged)

    with pytest.raises(StagedMutationError, match="test"):
        measure_index(staged, config_root=None, timeout=60)


def test_trusted_gate_test_section_without_a_command_is_a_refusal(staged, monkeypatch):
    """A test section that omits command must be reported, not raise KeyError."""
    from code_forge.staged_mutation import StagedMutationError, measure_index

    (staged / ".code-forge/gate.yaml").write_text(yaml.safe_dump({"test": {"timeout_seconds": 30}}))
    git(staged, "add", "-f", "--", ".code-forge/gate.yaml")
    git(staged, "commit", "-qm", "gate test section without command")
    (staged / "src/calc.py").write_text("def add_one(x):\n    return x + 3\n")
    git(staged, "add", "--", "src/calc.py")
    monkeypatch.chdir(staged)

    with pytest.raises(StagedMutationError):
        measure_index(staged, config_root=None, timeout=60)


def test_staged_newline_config_sink_error_is_a_refusal(staged, monkeypatch):
    from code_forge.mutation import _build_mutmut_config
    from code_forge.staged_mutation import StagedMutationError, measure_index

    (staged / ".code-forge/gate.yaml").write_text(
        yaml.safe_dump({"test": {"command": ["pytest", "a\nb"]}})
    )
    git(staged, "add", "-f", "--", ".code-forge/gate.yaml")
    git(staged, "commit", "-qm", "gate with newline command")
    (staged / "src/calc.py").write_text("def add_one(x):\n    return x + 4\n")
    git(staged, "add", "--", "src/calc.py")
    monkeypatch.chdir(staged)

    def run_with_real_sink(diff_files, baseline_cmd, **kwargs):
        _build_mutmut_config(diff_files, baseline_cmd, kwargs.get("also_copy"))
        raise AssertionError("newline reached past config sink")

    monkeypatch.setattr("code_forge.mutation.run_mutation", run_with_real_sink)
    with pytest.raises(StagedMutationError, match="must not contain newline characters"):
        measure_index(staged, config_root=None, timeout=60)
