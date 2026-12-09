"""Keep the configured test deadline through the LOCAL mutation path."""

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from code_forge import factories, mutation
from code_forge.autofix import StubAutoFixer
from code_forge.baseline import ResolvedReview
from code_forge.falsify import StubFalsifier
from code_forge.machine import StateMachine
from code_forge.state import Mode
from tests.ci_gate import outside_config_root
from tests.mutation_result_fixture import working_review


def make_machine(tmp_path, command, timeout=None):
    test = {"command": command}
    if timeout is not None:
        test["timeout_seconds"] = timeout
    gate = tmp_path / ".code-forge" / "gate.yaml"
    gate.parent.mkdir(exist_ok=True)
    gate.write_text(yaml.safe_dump({"test": test}))
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "sample.py").write_text("def sample():\n    return 1\n")
    return StateMachine(
        mode=Mode.LOCAL,
        falsifier=StubFalsifier(),
        autofixer=StubAutoFixer(),
        revert_fn=lambda finding: None,
        resolved_review=ResolvedReview(
            source_files=[Path("src/sample.py")],
            baseline_content=None,
            git_diff=None,
            mode_hint="git",
        ),
        source_hash="timeout-probe",
        baseline_spec_repr="empty",
        cwd=tmp_path,
        test_config_root=outside_config_root(tmp_path),
        registry={},
        l2_runner=factories.build_l2_runner(cwd=tmp_path),
    )


def test_machine_helper_binds_mutation_to_its_repository(tmp_path, monkeypatch):
    caller = tmp_path / "caller"
    project = tmp_path / "project"
    caller.mkdir()
    project.mkdir()
    monkeypatch.chdir(caller)
    monkeypatch.setattr(factories.shutil, "which", lambda command: "/tools/mutmut")
    seen = []

    def record(files, command, *, cwd=None, baseline_timeout=120):
        seen.append((files, command, cwd, baseline_timeout))
        return [], []

    def unexpected_launch(*args, **kwargs):
        pytest.fail("recording control must not launch a subprocess")

    monkeypatch.setattr(factories, "run_mutation", record)
    monkeypatch.setattr(subprocess, "Popen", unexpected_launch)
    command = [sys.executable, "-m", "pytest", "-q"]
    machine = make_machine(project, command, 1)
    assert Path.cwd() == caller
    assert machine.cwd == project
    assert machine._run_l2_phase() == []
    assert seen == [(["src/sample.py"], command, project, 1)]
    assert (project / "src" / "sample.py").read_text() == "def sample():\n    return 1\n"
    assert not (caller / "src").exists()
    assert machine._state.infra_errors == []


@pytest.mark.parametrize("mode", [Mode.LOCAL, Mode.CI])
@pytest.mark.parametrize("configured, expected", [(900, 900), (1, 1), (None, 120)])
def test_deadline_reaches_baseline_subprocess(tmp_path, monkeypatch, configured, expected, mode):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(factories.shutil, "which", lambda command: "/tools/mutmut")
    seen = []

    def baseline(command, **kwargs):
        assert Path(kwargs["cwd"]) == tmp_path
        assert (Path(kwargs["cwd"]) / "src" / "sample.py").is_file()
        seen.append(kwargs["timeout"])
        return subprocess.CompletedProcess(command, 1, "baseline stopped", "")

    machine = make_machine(tmp_path, [sys.executable, "-m", "pytest"], configured)
    machine.mode = mode
    monkeypatch.setattr(mutation, "run_owned_command", baseline)
    findings = machine._run_l2_phase()
    assert seen == [expected]
    assert len(findings) == 1
    assert findings[0].fingerprint == "mutation-flaky"


def test_configured_deadline_stops_a_real_baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(factories.shutil, "which", lambda command: "/tools/mutmut")
    command = [sys.executable, "-c", "import time; time.sleep(2); raise SystemExit(1)"]
    machine = make_machine(tmp_path, command, 1)
    # #208: a native measurement needs a real WORKING review (e89d226).
    machine.resolved_review = working_review(tmp_path, "src/sample.py")
    findings = machine._run_l2_phase()
    assert len(findings) == 1
    assert findings[0].fingerprint == "mutation-baseline-timeout"
    assert machine._state.infra_errors == ["run 1: baseline tests timed out after 1s"]
    assert findings[0].description == machine._state.infra_errors[0]
    assert "flaky" not in findings[0].description


@pytest.mark.parametrize("runner", ["missing", "default"])
def test_noop_runners_accept_configured_deadline(tmp_path, monkeypatch, runner):
    monkeypatch.setattr(factories.shutil, "which", lambda command: None)
    machine = make_machine(tmp_path, [sys.executable, "-m", "pytest"], 900)
    if runner == "default":
        machine.l2_runner = StateMachine.__dataclass_fields__["l2_runner"].default
    findings = machine._run_l2_phase()
    expected_errors = ["mutmut not found on PATH"] if runner == "missing" else []
    assert machine._state.infra_errors == expected_errors
    expected = ["mutation-unavailable"] if runner == "missing" else []
    assert [finding.fingerprint for finding in findings] == expected


@pytest.mark.parametrize("configured, expected", [(900, 900), (None, 120)])
def test_ci_deadline_reaches_detached_child(
    tmp_path, monkeypatch, configured, expected, run_detached_payload
):
    monkeypatch.setattr(factories.shutil, "which", lambda command: "/tools/mutmut")
    machine = make_machine(tmp_path, [sys.executable, "-m", "pytest"], configured)
    machine.mode = Mode.CI
    monkeypatch.setattr(StateMachine, "_execute_round", lambda self, round_index: None)
    captured = []
    real_popen = subprocess.Popen

    class Child:
        pid = 99999999

    def launch(args, **kwargs):
        if kwargs.get("start_new_session"):
            captured.append(args)
            return Child()
        return real_popen(args, **kwargs)

    monkeypatch.setattr(mutation.subprocess, "Popen", launch)
    machine._run_ci()
    assert len(captured) == 1
    seen = []

    def run_child(
        diff_files,
        baseline_cmd,
        *,
        cwd,
        baseline_timeout=120,
        timeout=600,
        also_copy=None,
        max_children=None,
        memory_limit_bytes=None,
        mutation_skip_globs=None,
        mutation_include_globs=None,
        _evidence=None,
        _native_exec_declaration=None,
        _native_exec_launcher=None,
    ):
        assert _native_exec_declaration is None
        assert _native_exec_launcher == "legacy-detached"
        seen.append(baseline_timeout)
        return [], []

    monkeypatch.setattr(mutation, "run_mutation", run_child)
    run_detached_payload(captured[0][2])
    assert seen == [expected]


@pytest.mark.parametrize("mode", [Mode.LOCAL, Mode.CI])
def test_env_retry_keeps_configured_deadline(tmp_path, monkeypatch, mode):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(factories.shutil, "which", lambda command: "/tools/mutmut")
    monkeypatch.setenv("VIRTUAL_ENV", "/missing/test-venv")
    machine = make_machine(tmp_path, [sys.executable, "-m", "pytest"], 900)
    machine.mode = mode
    seen = []

    def baseline(command, **kwargs):
        assert Path(kwargs["cwd"]) == tmp_path
        assert (Path(kwargs["cwd"]) / "src" / "sample.py").is_file()
        seen.append((kwargs["timeout"], "VIRTUAL_ENV" in kwargs["env"]))
        if len(seen) == 1:
            raise FileNotFoundError("test runner absent")
        return subprocess.CompletedProcess(command, 1, "baseline stopped", "")

    monkeypatch.setattr(mutation, "run_owned_command", baseline)
    findings = machine._run_l2_phase()
    assert seen == [(900, True), (900, False)]
    assert findings[0].fingerprint == "mutation-flaky"


@pytest.mark.parametrize("configured", ["60", None, 0, -1, 1.5])
def test_invalid_deadline_never_reaches_runner(tmp_path, configured):
    machine = make_machine(tmp_path, [sys.executable, "-m", "pytest"], 900)
    gate = tmp_path / ".code-forge" / "gate.yaml"
    data = yaml.safe_load(gate.read_text())
    data["test"]["timeout_seconds"] = configured
    gate.write_text(yaml.safe_dump(data))
    outside_config_root(tmp_path)  # refresh the CI copy
    calls = []

    def runner(*args, **kwargs):
        calls.append((args, kwargs))
        return [], []

    machine.l2_runner = runner
    assert machine._run_l2_phase() == []
    assert calls == []
    assert len(machine._state.infra_errors) == 1
    assert "test.timeout_seconds" in machine._state.infra_errors[0]
