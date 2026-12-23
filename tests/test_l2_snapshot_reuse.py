"""Unit tests for opt-in, in-run, fail-closed L2 clean-round snapshot reuse (C2-2)."""

from __future__ import annotations

import importlib.metadata
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import code_forge
from code_forge.autofix import StubAutoFixer
from code_forge.baseline import GitRefBaseline, resolve_baseline, serialize_baseline_spec
from code_forge.baseline_guard import BASELINE_MAX_RUNS
from code_forge.falsify import StubFalsifier
from code_forge.l2_snapshot_reuse import (
    InRunL2SnapshotCache,
    capture_l2_snapshot_binding,
    enumerate_worktree_closure_paths,
    hash_worktree_closure,
    isolated_mutation_timeout_s,
)
from code_forge.machine import StateMachine
from code_forge.mutation import run_mutation
from code_forge.mutation_config import DEFAULT_MUTATION_TIMEOUT
from code_forge.source import compute_source_hash
from code_forge.state import Mode


@pytest.fixture(scope="module")
def bound_system_root(tmp_path_factory):
    """Build a small system tree for the real bwrap tests, not a fake digest."""
    root = tmp_path_factory.mktemp("forge-l2-system-runtime")
    copied = set()

    def copy_file(source: Path, name: Path | None = None) -> None:
        dest = root / (name or source).relative_to("/")
        if dest in copied:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        copied.add(dest)

    def copy_libraries(executable: Path) -> None:
        proc = subprocess.run(["ldd", str(executable)], check=False, capture_output=True, text=True)
        for line in proc.stdout.splitlines():
            dep = line.split("=>", 1)[-1].strip().split()
            if dep and dep[0].startswith("/") and Path(dep[0]).is_file():
                library = Path(dep[0])
                # Non-system Python runtime is mounted at its original prefix.
                if library.parts[1] in {"usr", "lib", "lib64", "bin", "sbin"}:
                    copy_file(library)

    git = Path(shutil.which("git") or "/usr/bin/git")
    copy_file(git, Path("/usr/bin/git"))
    copy_libraries(git)
    shell = Path("/bin/sh")
    copy_file(shell)
    copy_libraries(shell)
    base = Path(sys.base_prefix).resolve()
    python = Path(sys._base_executable).resolve()
    copy_libraries(python)
    major, minor = sys.version_info[:2]
    python_dir = f"python{major}.{minor}"
    if base.is_relative_to("/usr"):
        import sysconfig

        stdlib = Path(sysconfig.get_path("stdlib")).resolve()
        target = root / stdlib.relative_to("/")
        shutil.copytree(stdlib, target, symlinks=False)
        copy_file(python)
        for child in (base / "bin").glob("python*"):
            if child.is_symlink() and child.resolve() == python:
                copy_file(child)
    for start in (base / "lib" / python_dir, Path(sys.prefix) / "lib" / python_dir):
        for library in start.rglob("*.so"):
            copy_libraries(library)
    return root


@pytest.fixture
def enable_bound_system_runtime(monkeypatch, bound_system_root):
    monkeypatch.setenv("FORGE_L2_SYSTEM_RUNTIME_ROOT", str(bound_system_root))
    return bound_system_root


def _init_repo(tmp_path: Path, *, gate_cfg: dict | None = None) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    cfg_dir = tmp_path / "cfg"
    repo.mkdir(parents=True, exist_ok=True)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (repo / ".gitignore").write_text(".code-forge/*\n!.code-forge/gate.yaml\n", encoding="utf-8")
    pkg = repo / "src" / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    to_add = [".gitignore", "src/pkg/__init__.py", "src/pkg/calc.py"]
    if gate_cfg is not None:
        gp = repo / ".code-forge" / "gate.yaml"
        gp.parent.mkdir(parents=True, exist_ok=True)
        gp.write_text(yaml.safe_dump(gate_cfg, sort_keys=True), encoding="utf-8")
        to_add.append(".code-forge/gate.yaml")
    env = dict(
        os.environ,
        GIT_AUTHOR_DATE="2026-12-18T00:00:00Z",
        GIT_COMMITTER_DATE="2026-12-18T00:00:00Z",
    )
    subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, env=env, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=repo, env=env, check=True
    )
    subprocess.run(["git", "add", *to_add], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=env, check=True)
    (pkg / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8"
    )
    return repo, cfg_dir


def _make_sm(repo: Path, *, enable_reuse: bool = False, l2_runner=None) -> StateMachine:
    base_spec = GitRefBaseline("HEAD")
    head_spec = GitRefBaseline("WORKING")
    resolved = resolve_baseline(base_spec, head_spec, [Path("src/pkg/calc.py")], repo)
    src_hash = compute_source_hash(git_diff=resolved.git_diff)
    return StateMachine(
        mode=Mode.LOCAL,
        falsifier=StubFalsifier(),
        autofixer=StubAutoFixer(),
        revert_fn=lambda _f: None,
        resolved_review=resolved,
        source_hash=src_hash,
        baseline_spec_repr=serialize_baseline_spec(base_spec),
        cwd=repo,
        registry={},
        l0_runner=lambda _r, _f: ([], []),
        l2_runner=l2_runner if l2_runner is not None else run_mutation,
        e2e_runner=lambda _d, _r: ([], []),
        l2_clean_round_snapshot_reuse=enable_reuse,
    )


def test_default_is_off(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path)
    sm = _make_sm(repo)
    assert sm.l2_clean_round_snapshot_reuse is False
    assert sm._l2_snapshot_cache is None


def test_hash_worktree_closure_fails_closed_non_git(tmp_path: Path) -> None:
    non_git = tmp_path / "plain"
    non_git.mkdir()
    assert hash_worktree_closure(non_git) is None


def test_hash_worktree_closure_fails_closed_missing_also_copy(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path)
    assert hash_worktree_closure(repo, ["does_not_exist/"]) is None


def test_hash_worktree_closure_fails_closed_fifo(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path)
    fifo = repo / "src" / "pkg" / "pipe.sock"
    os.mkfifo(fifo)
    subprocess.run(["git", "add", "-f", "src/pkg/pipe.sock"], cwd=repo, check=False)
    # Force inclusion via extra_paths even if git skips special files
    assert hash_worktree_closure(repo, ["src/pkg/pipe.sock"]) is None


def test_capture_binding_fails_closed_non_native_runner(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path, gate_cfg={"test": {"command": ["pytest", "-q"]}})
    sm = _make_sm(repo, enable_reuse=True, l2_runner=lambda *a, **kw: ([], []))
    assert capture_l2_snapshot_binding(sm) is None


def test_capture_binding_fails_closed_non_working_target(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path, gate_cfg={"test": {"command": ["pytest", "-q"]}})
    sm = _make_sm(repo, enable_reuse=True)
    sm.resolved_review = type(sm.resolved_review)(
        **{**sm.resolved_review.__dict__, "target_kind": "COMMIT"}
    )
    assert capture_l2_snapshot_binding(sm) is None


def test_capture_binding_fails_closed_missing_also_copy(tmp_path: Path) -> None:
    repo, _ = _init_repo(
        tmp_path,
        gate_cfg={"test": {"command": ["pytest", "-q"], "also_copy": ["missing_dir/"]}},
    )
    sm = _make_sm(repo, enable_reuse=True)
    with patch.object(
        sm,
        "_load_trusted_gate_config",
        return_value={"test": {"command": ["pytest", "-q"], "also_copy": ["missing_dir/"]}},
    ):
        assert capture_l2_snapshot_binding(sm) is None


def test_capture_binding_probes_venv_with_mutation_command(tmp_path: Path) -> None:
    mutation_cmd = ["python3", "-m", "venv", "/mutation-target"]
    repo, _ = _init_repo(
        tmp_path,
        gate_cfg={
            "test": {
                "command": ["python3", "-m", "venv", "/full-test-target"],
                "mutation_command": mutation_cmd,
            }
        },
    )
    sm = _make_sm(repo, enable_reuse=True)
    seen = []
    with (
        patch("code_forge.l2_snapshot_reuse._system_runtime_binds", return_value=["/usr"]),
        patch("code_forge.l2_snapshot_reuse._worktree_manifest_digest", return_value=("digest", 1)),
        patch(
            "code_forge.l2_snapshot_reuse.isolated_target_venv",
            side_effect=lambda command: seen.append(command) or None,
        ),
    ):
        assert capture_l2_snapshot_binding(sm) is None
    assert seen == [mutation_cmd]


def test_capture_binding_digest_binds_mutation_command(tmp_path: Path) -> None:
    repo, _ = _init_repo(
        tmp_path,
        gate_cfg={"test": {"command": ["python3", "-m", "pytest"]}},
    )
    sm = _make_sm(repo, enable_reuse=True)
    configs = [
        {
            "test": {
                "command": ["python3", "-m", "pytest"],
                "mutation_command": ["python3", "-m", "pytest", "test_a.py"],
            }
        },
        {
            "test": {
                "command": ["python3", "-m", "pytest"],
                "mutation_command": ["python3", "-m", "pytest", "test_b.py"],
            }
        },
    ]
    with (
        patch.object(sm, "_load_trusted_gate_config", side_effect=configs),
        patch("code_forge.l2_snapshot_reuse._system_runtime_binds", return_value=["/usr"]),
        patch("code_forge.l2_snapshot_reuse._worktree_manifest_digest", return_value=("digest", 1)),
        patch("code_forge.l2_snapshot_reuse.isolated_target_venv", return_value=str(tmp_path)),
        patch(
            "code_forge.l2_snapshot_reuse.capture_runtime_env_binding",
            return_value={"digest": "runtime"},
        ),
        patch("code_forge.l2_snapshot_reuse._fingerprint_system_runtime", return_value="system"),
    ):
        first = capture_l2_snapshot_binding(sm)
        second = capture_l2_snapshot_binding(sm)
    assert first is not None and second is not None
    assert (
        first["components"]["effective_trusted_test_config"]
        != second["components"]["effective_trusted_test_config"]
    )
    assert first["snapshot_digest"] != second["snapshot_digest"]


@pytest.mark.parametrize("section", [{}, []], ids=["empty", "non-mapping"])
def test_capture_binding_without_any_command_fails_closed(tmp_path: Path, section) -> None:
    repo, _ = _init_repo(tmp_path, gate_cfg={"test": {"command": ["pytest", "-q"]}})
    sm = _make_sm(repo, enable_reuse=True)
    with (
        patch.object(sm, "_load_trusted_gate_config", return_value={"test": section}),
        patch.object(sm, "_trusted_mutation_globs", return_value=(None, None)),
        patch("code_forge.l2_snapshot_reuse._system_runtime_binds", return_value=["/usr"]),
        patch("code_forge.l2_snapshot_reuse._worktree_manifest_digest", return_value=("digest", 1)),
    ):
        assert capture_l2_snapshot_binding(sm) is None


def test_run_l2_phase_fail_closed_falls_back_when_binding_none(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path, gate_cfg={"test": {"command": ["pytest", "-q"]}})
    calls: list[int] = []

    def _fake_native(diff_files, baseline_cmd, **kwargs):
        calls.append(1)
        ev = kwargs.get("_evidence")
        if isinstance(ev, dict):
            ev.update({"completed_measurement": True, "baseline_passed": True, "inventory": {}})
        return ([], [])

    sm = _make_sm(repo, enable_reuse=True, l2_runner=_fake_native)
    # Seed a prior CLEAN round and cached entry
    sm._state.consecutive_clean_rounds = 1
    sm._state.round_history = [{"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}]
    sm._l2_snapshot_cache = InRunL2SnapshotCache(
        origin_round=0,
        snapshot_digest="deadbeef",
        components={},
        carrier={"status": "done"},
    )
    with (
        patch("code_forge.machine.is_native_mutation_runner", return_value=True),
        patch("code_forge.l2_snapshot_reuse.capture_l2_snapshot_binding", return_value=None),
        patch.object(
            sm, "_load_trusted_gate_config", return_value={"test": {"command": ["pytest", "-q"]}}
        ),
    ):
        sm._run_l2_phase()

    assert len(calls) == 1
    assert sm._l2_snapshot_cache is None
    assert sm._l2_infra_error is None


def test_run_l2_phase_fail_closed_falls_back_when_decode_fails_on_hit(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path, gate_cfg={"test": {"command": ["pytest", "-q"]}})
    calls: list[int] = []

    def _fake_native(diff_files, baseline_cmd, **kwargs):
        calls.append(1)
        ev = kwargs.get("_evidence")
        if isinstance(ev, dict):
            ev.update({"completed_measurement": True, "baseline_passed": True, "inventory": {}})
        return ([], [])

    sm = _make_sm(repo, enable_reuse=True, l2_runner=_fake_native)
    sm._state.consecutive_clean_rounds = 1
    sm._state.round_history = [{"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}]
    sm._l2_snapshot_cache = InRunL2SnapshotCache(
        origin_round=0,
        snapshot_digest="match-digest",
        components={"worktree_and_test_files_closure": "x"},
        carrier={"status": "done"},
    )
    fake_binding = {
        "snapshot_digest": "match-digest",
        "components": {"worktree_and_test_files_closure": "x"},
        "closure_file_count": 1,
    }
    with (
        patch("code_forge.machine.is_native_mutation_runner", return_value=True),
        patch("code_forge.l2_snapshot_reuse.capture_l2_snapshot_binding", return_value=fake_binding),
        patch("code_forge.machine.mutation_source_guard_matches", return_value=True),
        patch("code_forge.machine.decode_mutation_survivor_details", side_effect=[None, []]),
        patch.object(
            sm, "_load_trusted_gate_config", return_value={"test": {"command": ["pytest", "-q"]}}
        ),
    ):
        sm._run_l2_phase()

    # Decode returned None on the cache-hit attempt -> cleared cache and fell back to real runner.
    assert len(calls) == 1


def test_hash_worktree_closure_binds_ignored_test_input(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path)
    with (repo / ".gitignore").open("a", encoding="utf-8") as fp:
        fp.write("fixture.txt\n")
    ignored = repo / "fixture.txt"
    ignored.write_text("1", encoding="utf-8")
    before = hash_worktree_closure(repo)
    ignored.write_text("2", encoding="utf-8")
    after = hash_worktree_closure(repo)
    assert before is not None and after is not None and before != after


def test_hash_worktree_closure_refuses_unbound_symlink(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path)
    elsewhere = tmp_path / "external.txt"
    elsewhere.write_text("1", encoding="utf-8")
    (repo / "fixture.txt").symlink_to(elsewhere)
    assert hash_worktree_closure(repo) is None


def test_l2_snapshot_cache_is_cleared_at_next_run(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path)
    sm = _make_sm(repo, enable_reuse=True)
    sm._l2_snapshot_cache = object()
    sm._reset_run_state()
    assert sm._l2_snapshot_cache is None


def test_isolated_exit0_but_inventory_results_mismatch_marks_receipt_invalid_and_skips_cache(
    tmp_path: Path,
) -> None:
    """Cheap stub exits 0, but returned inventory disagrees with `mutmut results --all true`.

    Must observe:
      - native_receipt_valid == False
      - cache_written == False
      - _l2_snapshot_cache is None
      - Next round misses cache (cache_hit == False, isolated_attempted == True twice).
    """
    from functools import partial

    from code_forge.l2_snapshot_reuse import verify_isolated_results_parity

    repo, _ = _init_repo(tmp_path, gate_cfg={"test": {"command": ["pytest", "-q"]}})
    host_calls: list[int] = []

    def _host_spy(*_a, **_kw):
        host_calls.append(1)
        return ([], [])

    # Use standard factory-shaped partial(run_mutation, cwd=repo)
    factory_runner = partial(run_mutation, cwd=repo)
    sm = _make_sm(repo, enable_reuse=True, l2_runner=factory_runner)

    iso_calls: list[dict] = []

    def _stub_bwrap_exit0_mismatch(**kwargs):
        ws = kwargs["workspace_host"]
        empty = kwargs["empty_root"]
        # Directories must exist during execution and remain alive until validation completes
        assert ws.is_dir() and empty.is_dir()
        inv = {"pkg.calc.x_add__mutmut_1": "killed"}
        bad_audit = {
            "inner_cwd": "/workspace",
            "results_cwd": "/workspace",
            "mutants_dir_existed_at_results": True,
            "results_rc": 0,
            "results_sha256": "aaa111",
            # Mismatch: results says survived while inventory says killed
            "results_records": {"pkg.calc.x_add__mutmut_1": "survived"},
            "results_parse_warnings": [],
        }
        ev_payload = {
            "completed_measurement": True,
            "baseline_passed": True,
            "inventory": inv,
            "results_sha256": "aaa111",
        }
        parity_ok, parity_err = verify_isolated_results_parity(ev_payload, bad_audit)
        assert parity_ok is False
        assert parity_err == "results_records_mismatch_inventory"
        if isinstance(kwargs.get("evidence_out"), dict):
            kwargs["evidence_out"].update(ev_payload)
        iso_calls.append({"ws": ws, "empty": empty})
        return (
            [],
            [],
            {
                "isolated": True,
                "isolated_proc_ok": True,
                "isolated_ok": True,
                "bwrap_rc": 0,
                "child_cleanup_confirmed": True,
                "results_parity_ok": parity_ok,
                "results_parity_error": parity_err,
                "audit": bad_audit,
            },
        )

    fake_binding = {
        "snapshot_digest": "digest-stub-mismatch-01",
        "components": {"worktree_and_test_files_closure": hash_worktree_closure(repo)[0]},
        "admitted_paths": enumerate_worktree_closure_paths(repo),
    }
    with (
        patch("code_forge.l2_snapshot_reuse.capture_l2_snapshot_binding", return_value=fake_binding),
        patch(
            "code_forge.l2_snapshot_reuse.run_mutation_isolated_bwrap",
            side_effect=_stub_bwrap_exit0_mismatch,
        ),
        patch.object(
            sm,
            "_load_trusted_gate_config",
            return_value={"test": {"command": ["/usr/bin/python3", "-m", "pytest", "-q"]}},
        ),
    ):
        # Round 0
        sm._run_l2_phase()
        assert len(iso_calls) == 1
        assert len(host_calls) == 0
        assert sm._l2_snapshot_cache is None
        ev0 = sm._l2_snapshot_events[-1]
        assert ev0["cache_hit"] is False
        assert ev0["isolated_attempted"] is True
        assert ev0["isolated_proc_ok"] is True
        assert ev0["results_parity_ok"] is False
        assert ev0["native_receipt_valid"] is False
        assert ev0["cache_written"] is False
        assert ev0["dirs_alive_at_validation"] is True
        assert ev0["dirs_removed_after_validation"] is True
        assert not iso_calls[0]["ws"].exists()
        assert not iso_calls[0]["empty"].exists()

        # Simulate Round 0 settling CLEAN so Round 1 checks cache eligibility
        sm._state.consecutive_clean_rounds = 1
        sm._state.round_history = [{"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}]
        # Clear mutation infra latch if set by invalid measurement so pre_l2_clean lets Round 1 attempt reuse
        sm._state.rounds_with_mutation_infra = 0

        # Round 1: must NOT hit cache
        sm._run_l2_phase()
        assert len(iso_calls) == 2
        ev1 = sm._l2_snapshot_events[-1]
        assert ev1["cache_hit"] is False
        assert ev1["cache_written"] is False
        assert sm._l2_snapshot_cache is None


def test_isolated_failure_waits_for_child_exit_falls_back_to_host_and_next_round_misses_cache(
    tmp_path: Path,
) -> None:
    """When isolated execution fails AFTER starting:
    1. Host fallback runs ONLY after isolated process & children confirm exit.
    2. Even when host fallback succeeds with valid native carrier, cache_written == False.
    3. Next round misses cache (cache_hit == False).
    """
    gate_cfg = {
        "test": {
            "command": ["/usr/bin/python3", "-m", "pytest", "-q"],
            "timeout_seconds": 61,
            "mutation_timeout_seconds": 901,
        }
    }
    repo, _ = _init_repo(tmp_path, gate_cfg=gate_cfg)
    timeline: list[str] = []
    host_calls = 0
    host_invalid = False
    materialize_failed = False
    iso_calls: list[dict] = []

    def _fake_host_native(diff_files, baseline_cmd, **kwargs):
        nonlocal host_calls
        if not materialize_failed:
            assert timeline and timeline[-1] == "isolated_children_exited"
        timeline.append("host_fallback_ran")
        host_calls += 1
        if host_invalid:
            return ([], ["host failed"])
        ev = kwargs.get("_evidence")
        if isinstance(ev, dict):
            ev.update(
                {
                    "completed_measurement": True,
                    "baseline_passed": True,
                    "inventory": {"pkg.calc.x_add__mutmut_1": "killed"},
                }
            )
        return ([], [])

    def _failing_bwrap(**kwargs):
        timeline.append("isolated_started")
        timeline.append("isolated_children_exited")
        iso_calls.append(
            {
                "timeout_s": kwargs.get("timeout_s"),
                "mutation_kwargs": dict(kwargs.get("mutation_kwargs") or {}),
            }
        )
        return (
            [],
            ["bwrap isolated mutation failed (rc=1): simulated failure"],
            {
                "isolated": True,
                "isolated_proc_ok": False,
                "isolated_ok": False,
                "bwrap_rc": 1,
                "child_cleanup_confirmed": True,
                "results_parity_ok": False,
            },
        )

    sm = _make_sm(repo, enable_reuse=True, l2_runner=_fake_host_native)
    fake_binding = {
        "snapshot_digest": "digest-fallback-nocache-01",
        "components": {"worktree_and_test_files_closure": hash_worktree_closure(repo)[0]},
        "admitted_paths": enumerate_worktree_closure_paths(repo),
    }
    with (
        patch("code_forge.machine.is_native_mutation_runner", return_value=True),
        patch("code_forge.l2_snapshot_reuse.capture_l2_snapshot_binding", return_value=fake_binding),
        patch("code_forge.l2_snapshot_reuse.run_mutation_isolated_bwrap", side_effect=_failing_bwrap),
        patch.object(
            sm,
            "_load_trusted_gate_config",
            return_value=gate_cfg,
        ),
    ):
        # Round 0: isolated fails -> child exit confirmed -> host runs and succeeds -> NO cache written
        sm._run_l2_phase()
        assert host_calls == 1
        assert timeline == ["isolated_started", "isolated_children_exited", "host_fallback_ran"]
        ev0 = sm._l2_snapshot_events[-1]
        assert ev0["isolated_attempted"] is True
        assert ev0["child_cleanup_confirmed"] is True
        assert ev0["fallback_to_host"] is True
        assert ev0["native_receipt_valid"] is True
        assert ev0["cache_written"] is False
        assert sm._l2_snapshot_cache is None
        assert sm._l2_infra_error is None

        # Round 1 after CLEAN settle: must NOT hit cache; runs again
        sm._state.consecutive_clean_rounds = 1
        sm._state.round_history = [{"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}]
        sm._run_l2_phase()
        assert host_calls == 2
        ev1 = sm._l2_snapshot_events[-1]
        assert ev1["cache_hit"] is False
        assert ev1["cache_written"] is False
        assert sm._l2_snapshot_cache is None
        assert sm._l2_infra_error is None

        # Same isolated failure, but host fallback also returns invalid evidence.
        host_invalid = True
        sm._run_l2_phase()
        assert host_calls == 3
        assert timeline[-3:] == [
            "isolated_started",
            "isolated_children_exited",
            "host_fallback_ran",
        ]
        ev2 = sm._l2_snapshot_events[-1]
        assert ev2["isolated_attempted"] is True
        assert ev2["child_cleanup_confirmed"] is True
        assert ev2["fallback_to_host"] is True
        assert ev2["native_receipt_valid"] is False
        assert ev2["cache_hit"] is False
        assert ev2["cache_written"] is False
        assert sm._l2_snapshot_cache is None
        assert sm._mutation_bound_failure is True
        assert sm._mutation_measurement_eligible is False
        assert sm._l2_infra_error is not None
        assert "host failed" in sm._l2_infra_error

        expected_isolated_timeout = isolated_mutation_timeout_s(61, 901)
        # 7 owned commands each reserve 90 s normal wait grace plus 60 s
        # interrupt drain; the final 30 s covers sandbox startup and output reading.
        assert expected_isolated_timeout == (1800 + 3 * 61 + 901 + 2 * 30 + 10 + 7 * (90 + 60) + 30)
        assert len(iso_calls) == 3
        for call in iso_calls:
            assert call["timeout_s"] == expected_isolated_timeout
            assert call["mutation_kwargs"]["baseline_timeout"] == 61
            assert call["mutation_kwargs"]["timeout"] == 901
        assert isolated_mutation_timeout_s(120, None) == isolated_mutation_timeout_s(
            120, DEFAULT_MUTATION_TIMEOUT
        )
        assert isolated_mutation_timeout_s(61, 902) - expected_isolated_timeout == 1
        assert isolated_mutation_timeout_s(62, 901) - expected_isolated_timeout == BASELINE_MAX_RUNS

        # Materialization failure falls back to host without attempting isolation.
        materialize_failed = True
        timeline_before = len(timeline)
        with patch(
            "code_forge.l2_snapshot_reuse.materialize_working_subset",
            side_effect=OSError("materialize failed"),
        ):
            sm._run_l2_phase()
        assert host_calls == 4
        assert len(iso_calls) == 3
        assert timeline[timeline_before:] == ["host_fallback_ran"]
        ev3 = sm._l2_snapshot_events[-1]
        assert ev3["isolated_attempted"] is False
        assert ev3["fallback_to_host"] is True
        assert ev3["native_receipt_valid"] is False
        assert ev3["cache_hit"] is False
        assert ev3["cache_written"] is False
        assert sm._l2_snapshot_cache is None
        assert sm._mutation_bound_failure is True
        assert sm._mutation_measurement_eligible is False
        assert sm._l2_infra_error is not None
        assert "host failed" in sm._l2_infra_error


def test_isolated_failure_refuses_host_fallback_if_children_not_exited(tmp_path: Path) -> None:
    """If isolated process cannot confirm child cleanup, host fallback MUST NOT execute."""
    repo, _ = _init_repo(tmp_path, gate_cfg={"test": {"command": ["pytest", "-q"]}})
    host_calls = 0

    def _fake_host_native(*_a, **_kw):
        nonlocal host_calls
        host_calls += 1
        return ([], [])

    def _unreaped_bwrap(**_kwargs):
        return (
            [],
            ["bwrap isolated mutation timed out"],
            {
                "isolated": True,
                "isolated_proc_ok": False,
                "isolated_ok": False,
                "bwrap_rc": -9,
                "child_cleanup_confirmed": False,
                "results_parity_ok": False,
            },
        )

    sm = _make_sm(repo, enable_reuse=True, l2_runner=_fake_host_native)
    fake_binding = {
        "snapshot_digest": "digest-unreaped-01",
        "components": {"worktree_and_test_files_closure": hash_worktree_closure(repo)[0]},
        "admitted_paths": enumerate_worktree_closure_paths(repo),
    }
    with (
        patch("code_forge.machine.is_native_mutation_runner", return_value=True),
        patch("code_forge.l2_snapshot_reuse.capture_l2_snapshot_binding", return_value=fake_binding),
        patch("code_forge.l2_snapshot_reuse.run_mutation_isolated_bwrap", side_effect=_unreaped_bwrap),
        patch.object(
            sm,
            "_load_trusted_gate_config",
            return_value={"test": {"command": ["/usr/bin/python3", "-m", "pytest", "-q"]}},
        ),
    ):
        sm._run_l2_phase()
        assert host_calls == 0
        ev0 = sm._l2_snapshot_events[-1]
        assert ev0["child_cleanup_confirmed"] is False
        assert ev0["fallback_to_host"] is False
        assert ev0["cache_written"] is False
        assert sm._l2_snapshot_cache is None
        assert sm._mutation_bound_failure is True
        assert sm._l2_infra_error is not None
        assert "did not confirm exit" in sm._l2_infra_error


def test_real_bwrap_subprocess_exit0_mismatch_and_timeout_process_group_cleanup(
    tmp_path: Path,
    enable_bound_system_runtime,
) -> None:
    """Exercise real `run_mutation_isolated_bwrap` over actual bwrap:
    1) Subprocess exits 0 inside bwrap but tampers with `results_records` ->
       `verify_isolated_results_parity` fails -> `StateMachine` sets
       `native_receipt_valid=False`, `cache_written=False`, and Round 1 misses cache.
    2) Subprocess spawns a sleeping child inside bwrap and exceeds `timeout_s` ->
       `_terminate_isolated_process_group` kills & reaps both parent and child
       (`child_cleanup_confirmed=True`) before returning.
    """
    from functools import partial

    from code_forge.l2_snapshot_reuse import (
        prepare_empty_root,
        run_mutation_isolated_bwrap,
    )

    target_venv = forge_venv = Path(sys.prefix)
    forge_src = Path(code_forge.__file__).resolve().parents[1]
    python = sys.executable
    expected_versions = {pkg: importlib.metadata.version(pkg) for pkg in ("pytest", "mutmut")}

    # Part A: Real bwrap exits 0 with mismatched audit vs inventory
    tampered_inner = """
import json, subprocess, sys
from pathlib import Path

sys.path.insert(0, "/opt/forge_src")
import code_forge

assert Path(code_forge.__file__).resolve().is_relative_to("/opt/forge_src/code_forge")
out_path = Path(sys.argv[2])
target_cmd = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["baseline_cmd"]
dependency_probe = '''
import importlib, importlib.metadata, json, sys
from pathlib import Path

prefix = Path(sys.prefix)
assert prefix == Path(sys.argv[1]), (prefix, sys.argv[1])
versions = {}
for name in ("pytest", "mutmut"):
    module = importlib.import_module(name)
    assert Path(module.__file__).resolve().is_relative_to(prefix), module.__file__
    versions[name] = importlib.metadata.version(name)
print(json.dumps(versions))
'''
forge_deps = json.loads(subprocess.check_output(
    [sys.executable, "-c", dependency_probe, "/opt/forge_venv"], text=True, encoding="utf-8"
))
target_deps = json.loads(subprocess.check_output(
    [target_cmd[0], "-c", dependency_probe, "/opt/venv"], text=True, encoding="utf-8"
))
out_path.write_text(json.dumps({
    "schema": 1,
    "findings": [],
    "infra": [],
    "evidence": {
        "completed_measurement": True,
        "baseline_passed": True,
        "inventory": {"pkg.calc.x_add__mutmut_1": "killed"},
        "results_sha256": "deadbeef",
    },
    "audit": {
        "inner_cwd": "/workspace",
        "results_cwd": "/workspace",
        "mutants_dir_existed_at_results": True,
        "results_rc": 0,
        "results_sha256": "deadbeef",
        "results_records": {"pkg.calc.x_add__mutmut_1": "survived"},
        "results_parse_warnings": [],
        "forge_dependency_versions": forge_deps,
        "target_dependency_versions": target_deps,
    },
}), encoding="utf-8")
"""
    repo, _ = _init_repo(
        tmp_path,
        gate_cfg={"test": {"command": [python, "-m", "pytest", "-q"]}},
    )
    sm = _make_sm(repo, enable_reuse=True, l2_runner=partial(run_mutation, cwd=repo))
    with (
        patch("code_forge.l2_snapshot_reuse._INNER_MUTATION_SCRIPT", tampered_inner),
        patch.object(
            sm,
            "_load_trusted_gate_config",
            return_value={"test": {"command": [python, "-m", "pytest", "-q"]}},
        ),
    ):
        sm._run_l2_phase()
        ev0 = sm._l2_snapshot_events[-1]
        assert ev0["isolated_attempted"] is True
        assert ev0["isolated_proc_ok"] is True, {
            key: (sm._l2_last_materialization or {}).get(key)
            for key in ("bwrap_rc", "failure_reason", "stderr_tail")
        }
        audit = sm._l2_last_materialization["audit"]
        assert audit["forge_dependency_versions"] == expected_versions
        assert audit["target_dependency_versions"] == expected_versions
        assert ev0["results_parity_ok"] is False
        assert ev0["native_receipt_valid"] is False
        assert ev0["cache_written"] is False
        assert ev0["dirs_alive_at_validation"] is True
        assert ev0["dirs_removed_after_validation"] is True
        assert sm._l2_snapshot_cache is None

        sm._state.consecutive_clean_rounds = 1
        sm._state.round_history = [{"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}]
        sm._state.rounds_with_mutation_infra = 0
        sm._run_l2_phase()
        ev1 = sm._l2_snapshot_events[-1]
        assert ev1["cache_hit"] is False
        assert ev1["isolated_attempted"] is True
        assert ev1["cache_written"] is False

    # Successful process and matching inventory are necessary but cannot
    # transfer authority to an unsupported finding shape.
    invalid_finding = tampered_inner.replace(
        '"pkg.calc.x_add__mutmut_1": "survived"', '"pkg.calc.x_add__mutmut_1": "killed"'
    ).replace('"findings": []', '"findings": [{"__dc__": "not-an-allowed-type", "fields": {}}]')
    fresh_sm = _make_sm(repo, enable_reuse=True, l2_runner=partial(run_mutation, cwd=repo))
    with (
        patch("code_forge.l2_snapshot_reuse._INNER_MUTATION_SCRIPT", invalid_finding),
        patch.object(
            fresh_sm,
            "_load_trusted_gate_config",
            return_value={"test": {"command": [python, "-m", "pytest", "-q"]}},
        ),
    ):
        assert not [f for f in fresh_sm._run_l2_phase() if f.source == "MUTANT"]
        meta = fresh_sm._l2_last_materialization
        assert meta["bwrap_rc"] == 0
        assert meta["results_parity_ok"] is True
        assert meta["output_schema_valid"] is False
        assert fresh_sm._l2_snapshot_events[-1]["fallback_to_host"] is False
        assert fresh_sm._l2_snapshot_events[-1]["cache_written"] is False
        assert fresh_sm._l2_snapshot_cache is None

    # Part B: Real bwrap spawns a background child and hangs past timeout_s
    hanging_inner = """
import subprocess, time
child = subprocess.Popen(["/opt/forge_venv/bin/python", "-c", "import time; time.sleep(60)"])
time.sleep(60)
"""
    er = prepare_empty_root(tmp_path / "hang_root")
    ws = tmp_path / "hang_ws"
    ws.mkdir()
    with patch("code_forge.l2_snapshot_reuse._INNER_MUTATION_SCRIPT", hanging_inner):
        findings, infra, meta = run_mutation_isolated_bwrap(
            run_id="test-hang-cleanup",
            empty_root=er,
            workspace_host=ws,
            target_venv_dir=target_venv,
            forge_venv_dir=forge_venv,
            forge_src_dir=forge_src,
            diff_files=["src/pkg/calc.py"],
            baseline_cmd=[python, "-m", "pytest", "-q"],
            mutation_kwargs={},
            timeout_s=0.6,
        )
    assert findings == []
    assert meta["timed_out"] is True
    assert meta["isolated_ok"] is False
    assert meta["child_cleanup_confirmed"] is True


def test_dynamic_ledger_change_between_r0_and_r1_re_evaluates_dispositions_on_cache_hit(
    tmp_path: Path,
    enable_bound_system_runtime,
) -> None:
    """When `.code-forge/ledger.jsonl` changes between Round 0 and Round 1:
    1) `.code-forge/ledger.jsonl` is excluded from `worktree_and_test_files_closure`, so
       Round 1 still hits the Round 0 isolated snapshot cache (`cache_hit == True`, zero
       extra isolated/host mutation calls).
    2) Round 1 replays the raw carrier through `decode_mutation_survivor_details` and
       `StateMachine` executes live `apply_mutation_ledger_dispositions` against the updated
       ledger: Round 0 sees the survivor as `DISMISSED` (from initial `DISPROVED` ledger row),
       then appending a newer `CONFIRMED` ledger row before Round 1 causes Round 1 to rule
       the exact same cached survivor `CONFIRMED` without re-running mutmut.
    """
    from functools import partial

    from code_forge.ledger import (
        LedgerRow,
        TerminalState,
        append_row,
        finding_suppression_key,
    )
    from code_forge.mutation_findings import apply_mutation_ledger_dispositions
    from code_forge.state import Disposition, StateFinding

    py_cmd = sys.executable

    repo, _ = _init_repo(
        tmp_path,
        gate_cfg={"test": {"command": [py_cmd, "-m", "pytest", "-q"]}},
    )
    sm = _make_sm(repo, enable_reuse=True, l2_runner=partial(run_mutation, cwd=repo))
    mutant_name = "pkg.calc.x_add__mutmut_1"
    mutant_fp = f"mutant:{mutant_name}"
    mutant_desc = f"mutant survived: {mutant_name}"

    supp_key = finding_suppression_key(
        base_sha=sm.resolved_review.base_sha,
        head_sha=sm.resolved_review.head_sha,
        git_diff=sm.resolved_review.git_diff,
        file="src/pkg/calc.py",
        line=0,
        source="MUTANT",
        description=mutant_desc,
    )
    # Seed initial DISPROVED ledger ruling before Round 0
    append_row(
        repo,
        LedgerRow(
            fingerprint=mutant_fp,
            repo_root=str(repo.resolve()),
            base_sha=sm.resolved_review.base_sha or "",
            head_sha=sm.resolved_review.head_sha or "",
            file="src/pkg/calc.py",
            line=0,
            axis_claim="mutation",
            pass_provenance="MUTANT",
            terminal_state=TerminalState.DISPROVED,
            evidence_class="r0_disproved",
            ts="2026-12-18T00:00:00Z",
            version_sensitive=True,
            backend="",
            suppression_key=supp_key,
        ),
    )

    bwrap_calls = 0

    def _stub_valid_isolated_bwrap(**kwargs):
        nonlocal bwrap_calls
        bwrap_calls += 1
        inv = {mutant_name: "survived"}
        ev_payload = {
            "completed_measurement": True,
            "baseline_passed": True,
            "inventory": inv,
            "results_sha256": "sha-ok-01",
        }
        audit_payload = {
            "inner_cwd": "/workspace",
            "results_cwd": "/workspace",
            "mutants_dir_existed_at_results": True,
            "results_rc": 0,
            "results_sha256": "sha-ok-01",
            "results_records": dict(inv),
            "results_parse_warnings": [],
        }
        if isinstance(kwargs.get("evidence_out"), dict):
            kwargs["evidence_out"].update(ev_payload)
        finding = StateFinding(
            id=f"mutant-{mutant_name}",
            fingerprint=mutant_fp,
            source="MUTANT",
            disposition=Disposition.CONFIRMED,
            file="src/pkg/calc.py",
            line_range=[0, 0],
            description=mutant_desc,
        )
        return (
            [finding],
            [],
            {
                "isolated": True,
                "isolated_proc_ok": True,
                "isolated_ok": True,
                "bwrap_rc": 0,
                "child_cleanup_confirmed": True,
                "results_parity_ok": True,
                "results_parity_error": None,
                "audit": audit_payload,
            },
        )

    with patch(
        "code_forge.l2_snapshot_reuse.run_mutation_isolated_bwrap",
        side_effect=_stub_valid_isolated_bwrap,
    ):
        # Round 0: isolated miss -> writes cache; live ledger disposition rules DISMISSED
        r0_findings = sm._run_l2_phase()
        assert bwrap_calls == 1
        ev0 = sm._l2_snapshot_events[-1]
        assert ev0["cache_hit"] is False
        assert ev0["native_receipt_valid"] is True
        assert ev0["cache_written"] is True
        apply_mutation_ledger_dispositions(
            r0_findings,
            source_root=repo,
            base_sha=sm.resolved_review.base_sha,
            head_sha=sm.resolved_review.head_sha,
            git_diff=sm.resolved_review.git_diff,
            eligible_measurement=sm._mutation_measurement_eligible,
        )
        assert [f.disposition for f in r0_findings] == [Disposition.DISMISSED]

        # Settle Round 0 as CLEAN
        sm._state.consecutive_clean_rounds = 1
        sm._state.round_history = [{"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}]

        # Dynamically update `.code-forge/ledger.jsonl` between Round 0 and Round 1 to CONFIRMED
        append_row(
            repo,
            LedgerRow(
                fingerprint=mutant_fp,
                repo_root=str(repo.resolve()),
                base_sha=sm.resolved_review.base_sha or "",
                head_sha=sm.resolved_review.head_sha or "",
                file="src/pkg/calc.py",
                line=0,
                axis_claim="mutation",
                pass_provenance="MUTANT",
                terminal_state=TerminalState.ESCAPED,
                evidence_class="r1_reopened_confirmed",
                ts="2026-12-18T00:01:00Z",
                version_sensitive=True,
                backend="",
                suppression_key=supp_key,
            ),
        )

        # Round 1: MUST hit snapshot cache (zero new bwrap calls), yet live ledger re-adjudication
        # flips disposition from DISMISSED -> CONFIRMED!
        r1_findings = sm._run_l2_phase()
        assert bwrap_calls == 1
        ev1 = sm._l2_snapshot_events[-1]
        assert ev1["cache_hit"] is True
        assert ev1["isolated_attempted"] is False
        assert ev1["native_receipt_valid"] is True
        apply_mutation_ledger_dispositions(
            r1_findings,
            source_root=repo,
            base_sha=sm.resolved_review.base_sha,
            head_sha=sm.resolved_review.head_sha,
            git_diff=sm.resolved_review.git_diff,
            eligible_measurement=sm._mutation_measurement_eligible,
        )
        assert [f.disposition for f in r1_findings] == [Disposition.CONFIRMED]


def _init_real_mutmut_repo(
    tmp_path: Path,
    *,
    calc_body: str = "def add(a: int, b: int) -> int:\n    return a + b\n",
    test_body: str = "from pkg.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
    pyproject_extra: str = "",
) -> tuple[Path, Path]:
    """Create a real git repo + external `test_config_root` ready for real isolated bwrap + mutmut."""
    repo = tmp_path / "repo"
    ext_cfg = tmp_path / "ext_cfg"
    (repo / "src" / "pkg").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (ext_cfg / ".code-forge").mkdir(parents=True, exist_ok=True)

    (repo / ".gitignore").write_text(".code-forge/*\n!.code-forge/gate.yaml\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\n[tool.pytest.ini_options]\npythonpath = ["src"]\n'
        + pyproject_extra,
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "calc.py").write_text(calc_body, encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(test_body, encoding="utf-8")
    (repo / ".code-forge").mkdir(parents=True, exist_ok=True)
    (repo / ".code-forge" / "gate.yaml").write_text(
        f'test:\n  command: ["{sys.executable}", "-m", "pytest", "tests/", "-q"]\n  timeout_seconds: 60\n',
        encoding="utf-8",
    )
    (ext_cfg / ".code-forge" / "gate.yaml").write_text(
        f'test:\n  command: ["{sys.executable}", "-m", "pytest", "tests/", "-q"]\n'
        "  timeout_seconds: 60\n  mutation_timeout_seconds: 60\n",
        encoding="utf-8",
    )

    git_env = dict(
        os.environ,
        GIT_AUTHOR_DATE="2026-12-18T00:00:00Z",
        GIT_COMMITTER_DATE="2026-12-18T00:00:00Z",
    )
    subprocess.run(["git", "init", "-q"], cwd=repo, env=git_env, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, env=git_env, check=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo, env=git_env, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=git_env, check=True)

    # Working-tree reviewed diff on src/pkg/calc.py ONLY (tests/ sits outside reviewed path)
    (repo / "src" / "pkg" / "calc.py").write_text(calc_body + "# reviewed-diff\n", encoding="utf-8")
    return repo, ext_cfg


def _make_real_isolated_sm(repo: Path, ext_cfg: Path) -> StateMachine:
    from functools import partial

    base_spec = GitRefBaseline("HEAD")
    head_spec = GitRefBaseline("WORKING")
    resolved = resolve_baseline(base_spec, head_spec, [Path("src/pkg/calc.py")], repo)
    src_hash = compute_source_hash(git_diff=resolved.git_diff)
    return StateMachine(
        mode=Mode.LOCAL,
        falsifier=StubFalsifier(),
        autofixer=StubAutoFixer(),
        revert_fn=lambda _f: None,
        resolved_review=resolved,
        source_hash=src_hash,
        baseline_spec_repr=serialize_baseline_spec(base_spec),
        cwd=repo,
        test_config_root=ext_cfg,
        registry={},
        l0_runner=lambda _r, _f: ([], []),
        l2_runner=partial(run_mutation, cwd=repo),
        e2e_runner=lambda _d, _r: ([], []),
        l2_clean_round_snapshot_reuse=True,
    )


def test_real_native_invalidation_tracked_and_untracked_test_file_1byte_change(
    tmp_path: Path,
    enable_bound_system_runtime,
) -> None:
    """Gate 1: 1-byte edit to (a) tracked test file and (b) untracked test file outside review path.

    Both files sit outside `resolved_review.source_files` (`src/pkg/calc.py`).
    Each 1-byte edit MUST invalidate the prior clean-round snapshot cache (`cache_hit == False`) AND
    genuinely re-execute isolated native `mutmut` inside bwrap (`iso_invocations` increments, with
    fresh `audit.results_records` produced inside `/workspace`).
    """
    import code_forge.l2_snapshot_reuse as l2_mod

    repo, ext_cfg = _init_real_mutmut_repo(tmp_path)
    untracked_test = repo / "tests" / "test_untracked_extra.py"
    untracked_test.write_text(
        "from pkg.calc import add\n\ndef test_extra():\n    assert add(1, 1) == 2\n",
        encoding="utf-8",
    )
    tracked_test = repo / "tests" / "test_calc.py"

    sm = _make_real_isolated_sm(repo, ext_cfg)
    iso_invocations: list[dict] = []
    orig_iso = l2_mod.run_mutation_isolated_bwrap

    def _spy_real_iso(**kwargs):
        findings, infra, meta = orig_iso(**kwargs)
        iso_invocations.append(
            {
                "bwrap_rc": meta.get("bwrap_rc"),
                "isolated_ok": meta.get("isolated_ok"),
                "results_parity_ok": meta.get("results_parity_ok"),
                "results_records": dict((meta.get("audit") or {}).get("results_records") or {}),
            }
        )
        return findings, infra, meta

    with patch.object(l2_mod, "run_mutation_isolated_bwrap", side_effect=_spy_real_iso):
        # Round 0: uncached real isolated native mutmut run -> populates cache
        sm._run_l2_phase()
        assert len(iso_invocations) == 1
        assert iso_invocations[0]["bwrap_rc"] == 0
        assert iso_invocations[0]["results_parity_ok"] is True
        assert bool(iso_invocations[0]["results_records"])
        ev0 = sm._l2_snapshot_events[-1]
        assert ev0["cache_hit"] is False
        assert ev0["cache_written"] is True
        assert isinstance(sm._l2_snapshot_cache, InRunL2SnapshotCache)
        digest_r0 = sm._l2_snapshot_cache.snapshot_digest

        sm._state.consecutive_clean_rounds = 1
        sm._state.round_history = [{"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}]

        # (1a) Replace exactly 1 byte in TRACKED test file outside reviewed path (same byte length)
        raw_tracked = tracked_test.read_bytes()
        assert raw_tracked.endswith(b"\n")
        tracked_test.write_bytes(raw_tracked[:-1] + b" ")
        assert len(tracked_test.read_bytes()) == len(raw_tracked)
        assert tracked_test.read_bytes() != raw_tracked

        # Round 1: MUST miss cache AND genuinely re-run native mutation inside bwrap
        sm._run_l2_phase()
        assert len(iso_invocations) == 2
        assert iso_invocations[1]["bwrap_rc"] == 0
        assert iso_invocations[1]["results_parity_ok"] is True
        assert bool(iso_invocations[1]["results_records"])
        ev1 = sm._l2_snapshot_events[-1]
        assert ev1["cache_hit"] is False
        assert ev1["isolated_attempted"] is True
        assert ev1["isolated_ok"] is True
        assert ev1["native_receipt_valid"] is True
        assert ev1["cache_written"] is True
        assert isinstance(sm._l2_snapshot_cache, InRunL2SnapshotCache)
        digest_r1 = sm._l2_snapshot_cache.snapshot_digest
        assert digest_r1 != digest_r0

        sm._state.consecutive_clean_rounds = 2
        sm._state.round_history.append(
            {"round": 1, "fixpoint": "CLEAN", "clean_credit_action": "earned"}
        )

        # (1b) Replace exactly 1 byte in UNTRACKED test file outside reviewed path (same byte length)
        raw_untracked = untracked_test.read_bytes()
        assert raw_untracked.endswith(b"\n")
        untracked_test.write_bytes(raw_untracked[:-1] + b" ")
        assert len(untracked_test.read_bytes()) == len(raw_untracked)
        assert untracked_test.read_bytes() != raw_untracked

        # Round 2: MUST miss cache AND genuinely re-run native mutation a 3rd time
        sm._run_l2_phase()
        assert len(iso_invocations) == 3
        assert iso_invocations[2]["bwrap_rc"] == 0
        assert iso_invocations[2]["results_parity_ok"] is True
        assert bool(iso_invocations[2]["results_records"])
        ev2 = sm._l2_snapshot_events[-1]
        assert ev2["cache_hit"] is False
        assert ev2["isolated_attempted"] is True
        assert ev2["isolated_ok"] is True
        assert ev2["native_receipt_valid"] is True
        assert ev2["cache_written"] is True
        assert isinstance(sm._l2_snapshot_cache, InRunL2SnapshotCache)
        assert sm._l2_snapshot_cache.snapshot_digest not in {digest_r0, digest_r1}


def test_real_native_invalidation_external_trusted_gate_config_change(
    tmp_path: Path,
    enable_bound_system_runtime,
) -> None:
    """Gate 2: Change in external effective trusted `test_config_root/.code-forge/gate.yaml`
    (with zero changes to the repository worktree, index, or HEAD) MUST invalidate cache on
    Round 1 (`cache_hit == False`) AND genuinely re-run native mutation with the updated config.
    """
    import sys

    import code_forge.l2_snapshot_reuse as l2_mod

    repo, ext_cfg = _init_real_mutmut_repo(tmp_path)
    ext_gate = ext_cfg / ".code-forge" / "gate.yaml"
    sm = _make_real_isolated_sm(repo, ext_cfg)

    iso_calls: list[dict] = []
    orig_iso = l2_mod.run_mutation_isolated_bwrap

    def _spy_real_iso(**kwargs):
        findings, infra, meta = orig_iso(**kwargs)
        iso_calls.append(
            {
                "timeout_s": kwargs.get("timeout_s"),
                "mutation_kwargs": dict(kwargs.get("mutation_kwargs") or {}),
                "baseline_cmd": list(kwargs.get("baseline_cmd") or []),
                "bwrap_rc": meta.get("bwrap_rc"),
                "results_parity_ok": meta.get("results_parity_ok"),
                "results_records": dict((meta.get("audit") or {}).get("results_records") or {}),
            }
        )
        return findings, infra, meta

    worktree_before = hash_worktree_closure(repo)
    assert worktree_before is not None

    with patch.object(l2_mod, "run_mutation_isolated_bwrap", side_effect=_spy_real_iso):
        sm._run_l2_phase()
        assert len(iso_calls) == 1
        assert iso_calls[0]["bwrap_rc"] == 0
        assert iso_calls[0]["results_parity_ok"] is True
        assert bool(iso_calls[0]["results_records"])
        assert iso_calls[0]["mutation_kwargs"].get("baseline_timeout") == 60
        assert iso_calls[0]["timeout_s"] == isolated_mutation_timeout_s(60, 60)
        assert iso_calls[0]["timeout_s"] > 360
        ev0 = sm._l2_snapshot_events[-1]
        assert ev0["cache_hit"] is False
        assert ev0["cache_written"] is True
        assert isinstance(sm._l2_snapshot_cache, InRunL2SnapshotCache)
        r0_cfg_comp = sm._l2_snapshot_cache.components["effective_trusted_test_config"]
        r0_wt_comp = sm._l2_snapshot_cache.components["worktree_and_test_files_closure"]

        sm._state.consecutive_clean_rounds = 1
        sm._state.round_history = [{"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}]

        # Modify ONLY the external effective trusted config outside the repo
        ext_gate.write_text(
            f'test:\n  command: ["{sys.executable}", "-m", "pytest", "tests/", "-q"]\n'
            "  timeout_seconds: 75\n  mutation_timeout_seconds: 60\n"
            '  mutation_skip_globs: ["tests/**", "**/conftest.py"]\n',
            encoding="utf-8",
        )
        assert hash_worktree_closure(repo) == worktree_before

        # Round 1: MUST invalidate cache and genuinely re-execute native mutation with new config
        sm._run_l2_phase()
        assert len(iso_calls) == 2
        assert iso_calls[1]["bwrap_rc"] == 0
        assert iso_calls[1]["results_parity_ok"] is True
        assert bool(iso_calls[1]["results_records"])
        assert iso_calls[1]["mutation_kwargs"].get("baseline_timeout") == 75
        assert iso_calls[1]["timeout_s"] == isolated_mutation_timeout_s(75, 60)
        assert iso_calls[1]["timeout_s"] > iso_calls[0]["timeout_s"]
        assert iso_calls[1]["mutation_kwargs"].get("mutation_skip_globs") == [
            "tests/**",
            "**/conftest.py",
        ]
        ev1 = sm._l2_snapshot_events[-1]
        assert ev1["cache_hit"] is False
        assert ev1["isolated_attempted"] is True
        assert ev1["isolated_ok"] is True
        assert ev1["native_receipt_valid"] is True
        assert ev1["cache_written"] is True
        assert isinstance(sm._l2_snapshot_cache, InRunL2SnapshotCache)
        assert sm._l2_snapshot_cache.components["worktree_and_test_files_closure"] == r0_wt_comp
        assert sm._l2_snapshot_cache.components["effective_trusted_test_config"] != r0_cfg_comp


def test_real_native_mutant_timeout_carrier_never_cached_and_reruns_next_round(
    tmp_path: Path,
    enable_bound_system_runtime,
) -> None:
    """Gate 3: Real per-mutant `timeout` inside native `mutmut` carrier (NOT bwrap process timeout).

    Mutmut's `i += 1` -> `i -= 1` mutant enters a tight CPU infinite loop and is terminated by
    mutmut's own per-mutant `SIGXCPU` timer with status `"timeout"`, while `mutmut run`,
    `mutmut results --all true`, and `bwrap` all finish cleanly with `rc == 0` and
    `results_parity_ok == True`.

    Must observe:
      - Round 0 carrier genuinely contains `"timeout"` in `results_records`,
        `isolated_ok == True`, `native_receipt_valid == True`, AND `mutation-timeout-*` diagnostic.
      - Round 0 carrier is NEVER written into cache (`cache_written == False`,
        `sm._l2_snapshot_cache is None`).
      - Round 1 (identical inputs, Round 0 settled CLEAN) misses cache (`cache_hit == False`)
        AND genuinely re-runs native isolated `mutmut` (`len(iso_runs) == 2`).
    """
    import code_forge.l2_snapshot_reuse as l2_mod

    calc_loop_code = (
        "def countdown(n: int) -> int:\n    i = 0\n    while i < n:\n        i += 1\n    return i\n"
    )
    test_loop_code = (
        "from pkg.calc import countdown\n\ndef test_countdown():\n    assert countdown(3) == 3\n"
    )
    mutmut_fast_timeout = "\n[tool.mutmut]\ntimeout_multiplier = 0.05\ntimeout_constant = 0.05\n"
    repo, ext_cfg = _init_real_mutmut_repo(
        tmp_path,
        calc_body=calc_loop_code,
        test_body=test_loop_code,
        pyproject_extra=mutmut_fast_timeout,
    )
    sm = _make_real_isolated_sm(repo, ext_cfg)

    iso_runs: list[dict] = []
    orig_iso = l2_mod.run_mutation_isolated_bwrap

    def _spy_real_iso(**kwargs):
        findings, infra, meta = orig_iso(**kwargs)
        iso_runs.append(
            {
                "bwrap_rc": meta.get("bwrap_rc"),
                "timed_out": meta.get("timed_out"),
                "isolated_ok": meta.get("isolated_ok"),
                "results_parity_ok": meta.get("results_parity_ok"),
                "results_records": dict((meta.get("audit") or {}).get("results_records") or {}),
                "finding_ids": [f.id for f in findings],
            }
        )
        return findings, infra, meta

    snap_before_r0 = capture_l2_snapshot_binding(sm)
    assert snap_before_r0 is not None

    with (
        patch.object(l2_mod, "run_mutation_isolated_bwrap", side_effect=_spy_real_iso),
        patch.object(
            l2_mod, "capture_l2_snapshot_binding", wraps=capture_l2_snapshot_binding
        ) as capture,
    ):
        r0_findings = sm._run_l2_phase()
        assert capture.call_count == 1
        assert len(iso_runs) == 1
        assert iso_runs[0]["bwrap_rc"] == 0
        assert iso_runs[0]["timed_out"] is False
        assert iso_runs[0]["isolated_ok"] is True
        assert iso_runs[0]["results_parity_ok"] is True
        assert "timeout" in set(iso_runs[0]["results_records"].values())
        assert any(f.id.startswith("mutation-timeout-") for f in r0_findings)

        ev0 = sm._l2_snapshot_events[-1]
        assert ev0["cache_hit"] is False
        assert ev0["isolated_attempted"] is True
        assert ev0["isolated_ok"] is True
        assert ev0["results_parity_ok"] is True
        assert ev0["native_receipt_valid"] is True
        assert ev0["cache_written"] is False
        assert sm._l2_snapshot_cache is None

        snap_before_r1 = capture_l2_snapshot_binding(sm)
        assert snap_before_r1 is not None
        assert snap_before_r1["snapshot_digest"] == snap_before_r0["snapshot_digest"]
        sm._state.consecutive_clean_rounds = 1
        sm._state.round_history = [{"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}]

        r1_findings = sm._run_l2_phase()
        # The explicit fixture-level captures above are outside this spy.
        assert capture.call_count == 2
        assert len(iso_runs) == 2
        assert iso_runs[1]["bwrap_rc"] == 0
        assert iso_runs[1]["timed_out"] is False
        assert iso_runs[1]["isolated_ok"] is True
        assert iso_runs[1]["results_parity_ok"] is True
        assert "timeout" in set(iso_runs[1]["results_records"].values())
        assert any(f.id.startswith("mutation-timeout-") for f in r1_findings)

        ev1 = sm._l2_snapshot_events[-1]
        assert ev1["cache_hit"] is False
        assert ev1["isolated_attempted"] is True
        assert ev1["cache_written"] is False
        assert sm._l2_snapshot_cache is None


def test_real_native_runtime_dependency_bytes_invalidate_without_version_change(
    tmp_path: Path, enable_bound_system_runtime, monkeypatch
) -> None:
    import sysconfig

    import code_forge.l2_snapshot_reuse as l2_mod

    repo, ext_cfg = _init_real_mutmut_repo(tmp_path)
    system = tmp_path / "candidate-system"
    shutil.copytree(enable_bound_system_runtime, system)
    monkeypatch.setenv("FORGE_L2_SYSTEM_RUNTIME_ROOT", str(system))
    system_data = system / "usr/share/forge-bound-system-data"
    system_data.parent.mkdir(parents=True)
    system_data.write_bytes(b"first")
    prefix = Path(sys.prefix).resolve()
    target = tmp_path / "isolated-target"
    shutil.copytree(prefix, target, symlinks=True)
    # CI's setup-python prefix is not itself a venv. Make its copy an
    # explicitly closed environment without depending on a workstation path.
    cfg = target / "pyvenv.cfg"
    if not cfg.exists():
        cfg.write_text(
            f"home = {Path(sys._base_executable).parent}\ninclude-system-site-packages = false\n",
            encoding="utf-8",
        )
    target_site = target / Path(sysconfig.get_path("purelib")).resolve().relative_to(prefix)
    dependency = target_site / "forge_l2_fixture_dep.py"
    dependency.write_text('MARKER = "old"\n', encoding="utf-8")
    test_path = repo / "tests" / "test_calc.py"
    test_path.write_text(
        test_path.read_text(encoding="utf-8")
        + "\nfrom pathlib import Path\nimport forge_l2_fixture_dep\ndef test_runtime_dep():\n"
        + '    assert forge_l2_fixture_dep.MARKER in {"old", "new"}\n'
        + '    assert Path("/usr/share/forge-bound-system-data").read_bytes() in {b"first", b"other"}\n',
        encoding="utf-8",
    )
    gate = ext_cfg / ".code-forge" / "gate.yaml"
    gate.write_text(
        f'test:\n  command: ["{target / "bin/python"}", "-m", "pytest", "tests/", "-q"]\n'
        "  timeout_seconds: 60\n  mutation_timeout_seconds: 60\n",
        encoding="utf-8",
    )
    sm = _make_real_isolated_sm(repo, ext_cfg)
    prior_round = {"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}
    original = l2_mod.run_mutation_isolated_bwrap
    with patch.object(l2_mod, "run_mutation_isolated_bwrap", wraps=original) as isolated:
        before = capture_l2_snapshot_binding(sm)
        assert before is not None
        sm._run_l2_phase()
        assert sm._l2_snapshot_events[-1]["cache_written"] is True
        assert sm._l2_last_materialization["materialized_input_verified"] is True
        sm._state.consecutive_clean_rounds = 1
        sm._state.round_history = [prior_round]
        sm._run_l2_phase()
        assert sm._l2_snapshot_events[-1]["cache_hit"] is True
        assert isolated.call_count == 1

        dependency.write_text('MARKER = "new"\n', encoding="utf-8")
        after = capture_l2_snapshot_binding(sm)
        assert after is not None
        assert {
            key for key in after["components"] if before["components"][key] != after["components"][key]
        } == {"runtime_env_and_deps"}
        sm._run_l2_phase()
        assert sm._l2_snapshot_events[-1]["cache_hit"] is False
        assert sm._l2_snapshot_events[-1]["cache_written"] is True
        assert isolated.call_count == 2

        original_stat = system_data.stat()
        system_data.write_bytes(b"other")
        os.utime(system_data, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        rebound = capture_l2_snapshot_binding(sm)
        assert rebound is not None
        assert {
            key
            for key in rebound["components"]
            if after["components"][key] != rebound["components"][key]
        } == {"system_runtime_mounts"}
        sm._run_l2_phase()
        assert sm._l2_snapshot_events[-1]["cache_hit"] is False
        assert sm._l2_snapshot_events[-1]["cache_written"] is True
        assert isolated.call_count == 3


def test_system_runtime_binding_fails_closed_and_checks_actual_bytes(tmp_path, monkeypatch):
    from code_forge.l2_snapshot_reuse import _fingerprint_system_runtime, _system_runtime_binds

    monkeypatch.delenv("FORGE_L2_SYSTEM_RUNTIME_ROOT", raising=False)
    assert _fingerprint_system_runtime(_system_runtime_binds()) is None
    root = tmp_path / "system"
    usr = root / "usr"
    usr.mkdir(parents=True)
    data = usr / "system-tool-data"
    data.write_bytes(b"first")
    monkeypatch.setenv("FORGE_L2_SYSTEM_RUNTIME_ROOT", str(root))
    before = _fingerprint_system_runtime(_system_runtime_binds())
    assert before is not None
    assert _fingerprint_system_runtime(_system_runtime_binds()) == before
    original_stat = data.stat()
    data.write_bytes(b"other")
    os.utime(data, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    changed = _fingerprint_system_runtime(_system_runtime_binds())
    assert changed is not None and changed != before
    os.mkfifo(usr / "not_a_regular_input")
    assert _fingerprint_system_runtime(_system_runtime_binds()) is None


def test_worktree_aba_rejects_wrong_materialization_before_measurement(
    tmp_path: Path, enable_bound_system_runtime
) -> None:
    import code_forge.l2_snapshot_reuse as l2

    repo, ext_cfg = _init_real_mutmut_repo(tmp_path)
    sm = _make_real_isolated_sm(repo, ext_cfg)
    # Change a test outside the reviewed source, leaving the normal mutation
    # source guard unchanged at every observation.
    fixture = repo / "tests" / "test_calc.py"
    initial = fixture.read_bytes()
    alternate = initial.replace(b"== 5", b"== 6")
    assert alternate != initial
    before = capture_l2_snapshot_binding(sm)
    assert before is not None
    original_copy = l2.materialize_working_subset
    copied = []

    def copy_between_changes(source, paths, dest):
        fixture.write_bytes(alternate)
        try:
            count = original_copy(source, paths, dest)
            copied.append((dest / fixture.relative_to(repo)).read_bytes())
            return count
        finally:
            fixture.write_bytes(initial)

    with (
        patch.object(l2, "materialize_working_subset", side_effect=copy_between_changes),
        patch.object(l2, "run_mutation_isolated_bwrap") as spawn,
    ):
        assert sm._run_l2_phase() == []
        spawn.assert_not_called()

    assert copied == [alternate]
    assert capture_l2_snapshot_binding(sm) == before
    assert sm._l2_last_materialization["materialized_input_verified"] is False
    event = sm._l2_snapshot_events[-1]
    assert not event["isolated_attempted"]
    assert not event["fallback_to_host"]
    assert not event["native_receipt_valid"]
    assert not event["cache_written"]
    assert event["dirs_removed_after_validation"] is True
    assert sm._l2_snapshot_cache is None
    assert sm._mutation_bound_failure is True
    assert sm._l2_infra_error is not None
    assert "materialized working tree does not match" in sm._l2_infra_error
    assert any("materialized working tree does not match" in msg for msg in sm._state.infra_errors)


def test_local_parity_mismatch_yields_incomplete_zero_credit_no_cache_no_pass(
    tmp_path: Path,
) -> None:
    import copy
    from code_forge import factories, llm_invoke
    from code_forge.backend import BackendConfig
    from code_forge.state import Verdict

    gate = {"test": {"command": ["/usr/bin/python3", "-m", "pytest", "-q"]}}
    repo, _ = _init_repo(tmp_path, gate_cfg=gate)
    sm = _make_sm(repo, enable_reuse=True)
    sm.clean_round_threshold = 3
    sm.max_total_rounds = 1
    reply = {
        "findings": [],
        "code_excerpts": [
            {
                "file": "src/pkg/calc.py",
                "start_line": 1,
                "end_line": 2,
                "content": (repo / "src/pkg/calc.py").read_text(encoding="utf-8").rstrip(),
            }
        ],
    }

    def fake_invoke(*args, **kwargs):
        return llm_invoke.LLMResult(content=copy.deepcopy(reply), usage=llm_invoke.Usage(10, 10))

    binding = {
        "snapshot_digest": "fixture",
        "components": {"worktree_and_test_files_closure": hash_worktree_closure(repo)[0]},
        "admitted_paths": enumerate_worktree_closure_paths(repo),
    }
    meta = {
        "isolated": True,
        "isolated_ok": True,
        "bwrap_rc": 0,
        "child_cleanup_confirmed": True,
        "results_parity_ok": False,
    }
    with (
        patch.object(llm_invoke, "llm_invoke", side_effect=fake_invoke) as invoke,
        patch("code_forge.l2_snapshot_reuse.capture_l2_snapshot_binding", return_value=binding),
        patch(
            "code_forge.l2_snapshot_reuse.run_mutation_isolated_bwrap",
            return_value=([], ["bwrap isolated mutation output failed results parity"], meta),
        ) as iso,
        patch.object(sm, "_load_trusted_gate_config", return_value=gate),
    ):
        sm.l1_provider = factories.build_l1_provider(
            "real",
            sm.resolved_review,
            backend=BackendConfig("probe", "api", "probe-model", format="openai"),
            max_attempts=1,
        )
        result = sm.run()
    passes = ("qodo", "expert", "adversarial")
    assert invoke.call_count == len(passes)
    assert sm.l1_provider.reviewer_responses == dict.fromkeys(passes, 1)
    assert not sm.l1_provider.acquisition_failures
    assert sm._excerpts_last_round == [dict(reply["code_excerpts"][0], pass_name=p) for p in passes]
    iso.assert_called_once()
    assert result is not Verdict.PASS and sm._state.verdict is not Verdict.PASS
    assert sm._state.consecutive_clean_rounds == 0
    assert sm._l2_infra_error is not None and sm._l2_snapshot_cache is None
    row = sm._state.round_history[-1]
    assert row["fixpoint"] == "INCOMPLETE" and row["clean_rounds_after"] == 0
    assert row["clean_credit_action"] != "earned"
    event = sm._l2_snapshot_events[-1]
    assert event["results_parity_ok"] is False
    assert event["native_receipt_valid"] is False
    assert event["cache_written"] is False


def test_worktree_materialization_checks_modes_missing_entries_and_extras(tmp_path: Path) -> None:
    from code_forge.l2_snapshot_reuse import materialize_working_subset, materialized_worktree_digest

    repo, _ = _init_repo(tmp_path)
    source = repo / "src/pkg/calc.py"
    source.chmod(0o750)
    # The absent tracked file must be recorded as absent, not silently dropped
    # from the comparable path set.
    (repo / "src/pkg/__init__.py").unlink()
    paths = enumerate_worktree_closure_paths(repo)
    bound = hash_worktree_closure(repo)
    assert paths is not None and bound is not None
    dest = tmp_path / "copy"
    dest.mkdir()
    materialize_working_subset(repo, paths, dest)
    assert materialized_worktree_digest(dest, paths) == bound[0]
    copy = dest / "src/pkg/calc.py"
    assert (copy.stat().st_mode & 0o777) == 0o750
    copy.chmod(0o755)
    assert materialized_worktree_digest(dest, paths) != bound[0]
    copy.chmod(0o750)
    (dest / "src/pkg/__init__.py").write_bytes(b"")
    assert materialized_worktree_digest(dest, paths) != bound[0]
    (dest / "src/pkg/__init__.py").unlink()
    (dest / "unexpected-test-input").write_bytes(b"x")
    assert materialized_worktree_digest(dest, paths) is None
    (repo / ".forge_l2_iso_out.json").write_bytes(b"")
    assert hash_worktree_closure(repo) is None


def test_worktree_manifest_reuses_root_without_reusing_child_directory_opens(tmp_path, monkeypatch):
    from code_forge import l2_snapshot_reuse as reuse

    source = tmp_path / "nested"
    source.mkdir()
    a = source / "a"
    a.write_bytes(b"first")
    a.chmod(0o751)
    (source / "b").write_bytes(b"second")
    paths = ["nested/a", "nested/b", "nested/missing"]

    copied = tmp_path / "copy"
    copied.mkdir()
    assert reuse.materialize_working_subset(tmp_path, paths, copied) == 2
    copy_digest = reuse.materialized_worktree_digest(copied, paths)
    counts = {"root": 0, "nested": 0}
    native_open = os.open

    def count_worktree_opens(path, *args, **kwargs):
        if path == tmp_path:
            counts["root"] += 1
        elif path == "nested":
            counts["nested"] += 1
        return native_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", count_worktree_opens)
    assert copy_digest is not None
    assert reuse._worktree_manifest_digest(tmp_path, paths) == (copy_digest, 3)
    assert counts == {"root": 1, "nested": 3}


def test_worktree_manifest_rejects_rebound_root(tmp_path, monkeypatch):
    from code_forge import l2_snapshot_reuse as reuse

    root = tmp_path / "repo"
    root.mkdir()
    (root / "fixture").write_bytes(b"old")
    native_read = reuse._read_worktree_file_at

    def read_then_rebind(fd, parts):
        result = native_read(fd, parts)
        root.rename(tmp_path / "old")
        root.mkdir()
        (root / "fixture").write_bytes(b"new")
        assert result is not None and result[1] == b"old"
        return result

    monkeypatch.setattr(reuse, "_read_worktree_file_at", read_then_rebind)
    assert reuse._worktree_manifest_digest(root, ["fixture"]) is None
    assert (root / "fixture").read_bytes() == b"new"


def test_worktree_manifest_preserves_parent_admission_and_byte_reads(tmp_path, monkeypatch):
    from code_forge import l2_snapshot_reuse as reuse

    directory = tmp_path / "actual"
    directory.mkdir()
    (directory / "nested").mkdir()
    path = directory / "nested" / "leaf"
    path.write_bytes(b"ABCD")
    original = path.stat()
    rel = "actual/nested/leaf"
    before = reuse._worktree_manifest_digest(tmp_path, [rel])
    assert before is not None
    path.write_bytes(b"BBCD")
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    after = reuse._worktree_manifest_digest(tmp_path, [rel])
    assert after is not None and after != before

    (tmp_path / "parent-link").symlink_to(directory, target_is_directory=True)
    for link in ("parent-link/nested/leaf", "parent-link/missing"):
        assert reuse._worktree_manifest_digest(tmp_path, [link]) is None

    native_open = os.open

    def deny_read_of_first_parent(name, flags, *args, **kwargs):
        if name == "actual" and flags & os.O_DIRECTORY:
            raise PermissionError("the existing walker must open each parent for reading")
        return native_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_read_of_first_parent)
    assert reuse._worktree_manifest_digest(tmp_path, [rel]) is None


def test_materialized_inventory_refuses_unexpected_empty_directory_and_special_entries(tmp_path):
    from code_forge import l2_snapshot_reuse as reuse

    root = tmp_path / "copy"
    root.mkdir()
    (root / "input").write_bytes(b"actual input")
    paths = ["input", "nested/missing"]
    expected = reuse.materialized_worktree_digest(root, paths)
    assert expected is not None
    # An empty directory is admitted only when it is an ancestor of an admitted
    # path. The walk still inspects every entry, even if the files hash equally.
    (root / "nested").mkdir()
    assert reuse.materialized_worktree_digest(root, paths) == expected
    unexpected = root / "nested" / "extra"
    unexpected.mkdir()
    assert reuse.materialized_worktree_digest(root, paths) is None
    unexpected.rmdir()

    link = root / "nested" / "missing"
    link.symlink_to(root / "input")
    assert reuse.materialized_worktree_digest(root, paths) is None
    link.unlink()
    os.mkfifo(link)
    assert reuse.materialized_worktree_digest(root, paths) is None
    link.unlink()
    assert reuse.materialized_worktree_digest(root, paths) == expected


def test_materialized_inventory_requires_fresh_lstat_before_hashing(tmp_path, monkeypatch):
    from code_forge import l2_snapshot_reuse as reuse

    root = tmp_path / "copy"
    root.mkdir()
    (root / "input").write_bytes(b"actual input")
    paths = ["input"]
    assert reuse.materialized_worktree_digest(root, paths) is not None
    original_lstat = os.lstat
    checked = []

    def deny_entry_lstat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(root / "input"):
            checked.append(path)
            raise PermissionError("inventory entry cannot be inspected")
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", deny_entry_lstat)
    with patch.object(reuse, "_worktree_manifest_digest") as measure:
        assert reuse.materialized_worktree_digest(root, paths) is None
    assert len(checked) == 1
    measure.assert_not_called()


def test_materialized_parent_prefixes_match_pathlib_for_canonical_paths():
    from code_forge import l2_snapshot_reuse as reuse

    for paths in (
        set(),
        {"flat"},
        {"a/b", "a/c", "a/d/e", "a/with space/line\nfeed", "other/quote'"},
        {"a/" + os.fsdecode(b"raw-\xff"), "a/nested/file", "a/nested/absent"},
    ):
        expected = {parent.as_posix() for rel in paths for parent in Path(rel).parents}
        assert reuse._materialized_parent_dirs(paths) == expected


def test_materialized_parent_prefixes_refuse_invalid_paths_and_preserve_missing_ancestors(tmp_path):
    from code_forge import l2_snapshot_reuse as reuse

    root = tmp_path / "copy"
    root.mkdir()
    (root / "input").write_bytes(b"evidence")
    paths = ["input", "nested/deep/missing"]
    expected = reuse.materialized_worktree_digest(root, paths)
    assert expected is not None
    (root / "nested" / "deep").mkdir(parents=True)
    assert reuse.materialized_worktree_digest(root, paths) == expected
    extra = root / "nested" / "unadmitted"
    extra.mkdir()
    assert reuse.materialized_worktree_digest(root, paths) is None
    extra.rmdir()
    invalid = [
        "/abs",
        "nested/../input",
        "nested/./file",
        "nested//file",
        "nested/.GIT/file",
        "nested/with\\backslash",
        "nested/",
        ".forge_l2_iso_in.json",
        ".forge_l2_iso_out.json",
    ]
    for path in invalid:
        assert reuse.materialized_worktree_digest(root, [*paths, path]) is None
    assert reuse.materialized_worktree_digest(root, paths) == expected


@pytest.mark.parametrize(
    ("kind", "capture_count", "writes_cache"),
    [
        ("timeout", 1, False),
        ("skipped", 1, False),
        ("eligible", 2, True),
        ("changed", 2, False),
        ("post-binding-missing", 2, False),
        ("timeout-changed", 1, False),
        ("timeout-post-binding-missing", 1, False),
    ],
    ids=[
        "timeout",
        "skipped",
        "eligible",
        "changed",
        "post-binding-missing",
        "timeout-changed",
        "timeout-post-binding-missing",
    ],
)
def test_post_capture_only_when_cache_can_be_written(
    tmp_path: Path, enable_bound_system_runtime, monkeypatch, kind, capture_count, writes_cache
):
    """Real binding and settlement with a deterministic isolated producer receipt."""
    from code_forge import l2_snapshot_reuse as reuse
    from code_forge.state import Disposition, StateFinding

    repo, ext_cfg = _init_real_mutmut_repo(tmp_path)
    sm = _make_real_isolated_sm(repo, ext_cfg)
    native_id = "pkg.calc.x_add__mutmut_1"
    calls = []
    is_timeout = kind.startswith("timeout")
    combined_negative = kind in {"timeout-changed", "timeout-post-binding-missing"}
    # Fixture-level captures use the imported original function and do not
    # contribute to the phase-owned capture spy below.
    initial = capture_l2_snapshot_binding(sm) if combined_negative else None
    if combined_negative:
        assert initial is not None

    def isolated(**kwargs):
        inventory = {native_id: "timeout" if is_timeout else "killed"}
        evidence = {
            "completed_measurement": True,
            "baseline_passed": True,
            "inventory": inventory,
            "results_sha256": "a" * 64,
        }
        audit = {
            "inner_cwd": "/workspace",
            "results_cwd": "/workspace",
            "mutants_dir_existed_at_results": True,
            "results_rc": 0,
            "results_sha256": evidence["results_sha256"],
            "results_records": dict(inventory),
            "results_parse_warnings": [],
        }
        assert reuse.verify_isolated_results_parity(evidence, audit) == (True, None)
        kwargs["evidence_out"].update(evidence)
        paths = (kwargs["workspace_host"], kwargs["empty_root"])
        assert all(path.is_dir() for path in paths)
        calls.append(paths)
        findings = []
        if kind == "skipped":
            findings.append(
                StateFinding(
                    id="MUTATION_SKIPPED",
                    fingerprint="fixture-skip",
                    source="MUTANT",
                    disposition=Disposition.DISMISSED,
                    file="",
                    line_range=[],
                    description="one optional mutation was skipped",
                )
            )
        if len(calls) == 1:
            if kind in {"changed", "timeout-changed"}:
                fixture = repo / "tests/test_calc.py"
                fixture.write_bytes(fixture.read_bytes() + b"\n# changed during measurement\n")
            if kind in {"post-binding-missing", "timeout-post-binding-missing"}:
                monkeypatch.delenv("FORGE_L2_SYSTEM_RUNTIME_ROOT")
        return (
            findings,
            [],
            {
                "isolated": True,
                "isolated_proc_ok": True,
                "isolated_ok": True,
                "bwrap_rc": 0,
                "child_cleanup_confirmed": True,
                "results_parity_ok": True,
                "output_schema_valid": True,
                "audit": audit,
            },
        )

    with (
        patch.object(reuse, "run_mutation_isolated_bwrap", side_effect=isolated),
        patch.object(reuse, "capture_l2_snapshot_binding", wraps=capture_l2_snapshot_binding) as capture,
    ):
        findings = sm._run_l2_phase()
        assert len(calls) == 1
        event = sm._l2_snapshot_events[-1]
        assert event["isolated_attempted"] and event["native_receipt_valid"]
        assert event["results_parity_ok"] and event["child_cleanup_confirmed"]
        assert not event["fallback_to_host"] and not event["cache_hit"]
        assert event["dirs_removed_after_validation"]
        assert all(not path.exists() for path in calls[0])
        assert sm._mutation_measurement_eligible
        assert event["cache_written"] is writes_cache
        assert (sm._l2_snapshot_cache is not None) is writes_cache
        assert capture.call_count == capture_count
        if is_timeout:
            assert [f.id for f in findings] == ["mutation-timeout-" + native_id]
            assert findings[0].disposition is Disposition.DISMISSED
        elif kind == "skipped":
            assert [f.id for f in findings] == ["MUTATION_SKIPPED"]
        if kind == "timeout-changed":
            after = capture_l2_snapshot_binding(sm)
            assert after is not None
            assert after["snapshot_digest"] != initial["snapshot_digest"]
        elif kind == "timeout-post-binding-missing":
            assert capture_l2_snapshot_binding(sm) is None
            # Restore the same runtime before the next round. Its inability
            # to hit is then due to the missing cache, not missing binding.
            monkeypatch.setenv("FORGE_L2_SYSTEM_RUNTIME_ROOT", str(enable_bound_system_runtime))
            restored = capture_l2_snapshot_binding(sm)
            assert restored is not None
            assert restored["snapshot_digest"] == initial["snapshot_digest"]
        assert capture.call_count == capture_count
        if kind == "eligible" or is_timeout:
            sm._state.consecutive_clean_rounds = 1
            sm._state.round_history = [
                {"round": 0, "fixpoint": "CLEAN", "clean_credit_action": "earned"}
            ]
            second = sm._run_l2_phase()
            event = sm._l2_snapshot_events[-1]
            assert event["cache_hit"] is writes_cache
            assert event["native_receipt_valid"]
            assert event["isolated_attempted"] is not writes_cache
            assert not event["fallback_to_host"]
            assert len(calls) == (1 if writes_cache else 2)
            assert capture.call_count == capture_count + 1
            assert [f.id for f in second] == [f.id for f in findings]
            if is_timeout:
                assert not event["cache_written"]
                assert sm._l2_snapshot_cache is None
                assert event["dirs_removed_after_validation"]
                assert all(not path.exists() for path in calls[-1])
                assert [f.fingerprint for f in second] == [f.fingerprint for f in findings]
                assert second[0].disposition is Disposition.DISMISSED


def test_runtime_tree_digest_preserves_ordered_relative_records_and_link_identity(tmp_path):
    import hashlib
    import json

    from code_forge import l2_snapshot_reuse as reuse

    root = tmp_path / "runtime"
    root.mkdir()
    other = tmp_path / "standalone"
    other.write_bytes(b"target bytes")
    (root / "a").mkdir()
    (root / "a" / "unicode-\N{LATIN SMALL LETTER E WITH ACUTE}").write_bytes(b"payload")
    (root / "a" / "symlink").symlink_to(other)
    (root / "z").write_bytes(b"last")
    # Independent expected record stream in the existing Path DFS order:
    # root, directory a, its lexical children, z, then the second root.
    entries = [
        (root, ".", root, ""),
        (root, "a", root / "a", ""),
        (root, os.path.join("a", "symlink"), root / "a" / "symlink", (str(other), str(other))),
        (
            root,
            os.path.join("a", "unicode-\N{LATIN SMALL LETTER E WITH ACUTE}"),
            root / "a" / "unicode-\N{LATIN SMALL LETTER E WITH ACUTE}",
            hashlib.sha256(b"payload").hexdigest(),
        ),
        (root, "z", root / "z", hashlib.sha256(b"last").hexdigest()),
        (other, ".", other, hashlib.sha256(b"target bytes").hexdigest()),
    ]
    expected = hashlib.sha256()
    for owner, relative, path, content in entries:
        info = path.lstat()
        record = (str(owner), relative, info.st_mode, info.st_uid, info.st_gid, content)
        if path in {root / "z", root / "a" / "unicode-\N{LATIN SMALL LETTER E WITH ACUTE}", other}:
            record += (info.st_mtime_ns,)
        expected.update(json.dumps(record, ensure_ascii=True).encode() + b"\n")
    assert reuse._runtime_tree_digest((root, other)) == expected.hexdigest()
    # A symlink into a previously admitted second root is accepted; the same
    # link is refused when that root is no longer part of the bind plan.
    assert reuse._runtime_tree_digest((root,)) is None


def test_runtime_tree_digest_still_rechecks_file_after_read(tmp_path, monkeypatch):
    from code_forge import l2_snapshot_reuse as reuse

    path = tmp_path / "dependency"
    path.write_bytes(b"ABCD")
    original = reuse._sha256_file
    original_stat = path.stat()
    assert reuse._runtime_tree_digest((path,)) is not None

    def change_after_hash(target):
        result = original(target)
        assert target == path and result is not None
        path.write_bytes(b"WXYZ")
        os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        return result

    monkeypatch.setattr(reuse, "_sha256_file", change_after_hash)
    assert reuse._runtime_tree_digest((path,)) is None
    assert path.read_bytes() == b"WXYZ"


def test_system_runtime_fingerprint_canonical_order_aliases_and_link_text(tmp_path):
    import hashlib
    import json

    from code_forge import l2_snapshot_reuse as reuse

    root = tmp_path / "usr"
    root.mkdir()
    child = root / "bin"
    child.mkdir()
    executable = child / "x"
    executable.write_bytes(b"program")
    link = child / "alias"
    link.symlink_to("x")
    (root / "empty").mkdir()
    # Both exact mount destinations remain represented, but the nested mount
    # does not duplicate the underlying tree's records.
    binds = ((str(root), "/usr"), (str(child), "/bin"))
    expected = hashlib.sha256(json.dumps(list(binds), ensure_ascii=True).encode())
    for path, tail in [
        (root, ()),
        (child, ()),
        (link, ("x",)),
        (executable, (executable.stat().st_mtime_ns, hashlib.sha256(b"program").hexdigest())),
        (root / "empty", ()),
    ]:
        info = path.lstat()
        row = (str(path), info.st_mode, info.st_uid, info.st_gid, *tail)
        expected.update(json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode() + b"\n")
    assert reuse._fingerprint_system_runtime(binds) == expected.hexdigest()


def test_system_runtime_fingerprint_rejects_mutation_during_actual_read(tmp_path, monkeypatch):
    import hashlib

    from code_forge import l2_snapshot_reuse as reuse

    root = tmp_path / "usr"
    root.mkdir()
    path = root / "dep"
    path.write_bytes(b"ABCD")
    original_stat = path.stat()
    baseline = reuse._fingerprint_system_runtime(((str(root), "/usr"),))
    assert baseline is not None
    original = hashlib.file_digest

    def hash_then_change(handle, digest):
        result = original(handle, digest)
        path.write_bytes(b"WXYZ")
        os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        return result

    monkeypatch.setattr(hashlib, "file_digest", hash_then_change)
    assert reuse._fingerprint_system_runtime(((str(root), "/usr"),)) is None
    assert path.read_bytes() == b"WXYZ"


def test_materialize_reuses_lexical_parent_with_identical_bytes_and_exclusive_open(tmp_path):
    from code_forge import l2_snapshot_reuse as reuse

    source = tmp_path / "source"
    dest = tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    (source / "nested").mkdir()
    (source / "flat").write_bytes(b"flat")
    odd = "raw-" + os.fsdecode(b"\xff") + "\nquote'"
    (source / "nested" / odd).write_bytes(b"odd bytes")
    (source / "nested" / "other").write_bytes(b"other")
    (source / "nested" / "other").chmod(0o751)
    paths = ["flat", f"nested/{odd}", "nested/other", "nested/missing"]
    expected = reuse._worktree_manifest_digest(source, paths)
    assert expected is not None
    assert reuse.materialize_working_subset(source, paths, dest) == 3
    assert reuse.materialized_worktree_digest(dest, paths) == expected[0]
    assert (dest / "nested" / "other").stat().st_mode & 0o777 == 0o751
    assert (dest / "nested" / odd).read_bytes() == b"odd bytes"
    (dest / "flat").write_bytes(b"do not overwrite")
    with pytest.raises(FileExistsError):
        reuse.materialize_working_subset(source, ["flat"], dest)
    assert (dest / "flat").read_bytes() == b"do not overwrite"


def test_materialize_rechecks_destination_parent_after_earlier_copy(tmp_path, monkeypatch):
    from code_forge import l2_snapshot_reuse as reuse

    source = tmp_path / "source"
    dest = tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    (source / "nested").mkdir()
    (source / "nested" / "first").write_bytes(b"first")
    (source / "nested" / "second").write_bytes(b"second")
    paths = ["nested/first", "nested/second"]
    expected = reuse._worktree_manifest_digest(source, paths)
    assert expected is not None
    original = reuse._read_worktree_file

    def remove_destination_parent(root, rel):
        if rel == "nested/second":
            assert (dest / "nested" / "first").read_bytes() == b"first"
            (dest / "nested" / "first").unlink()
            (dest / "nested").rmdir()
        return original(root, rel)

    monkeypatch.setattr(reuse, "_read_worktree_file", remove_destination_parent)
    assert reuse.materialize_working_subset(source, paths, dest) == 2
    # The second per-file mkdir must see the removed parent and create it
    # again. The final actual-byte digest still detects the lost first copy.
    assert (dest / "nested" / "second").read_bytes() == b"second"
    assert not (dest / "nested" / "first").exists()
    assert reuse.materialized_worktree_digest(dest, paths) != expected[0]


def test_materialize_refuses_source_leaf_and_parent_symlinks(tmp_path):
    from code_forge import l2_snapshot_reuse as reuse

    source = tmp_path / "source"
    dest = tmp_path / "dest"
    outside = tmp_path / "outside"
    source.mkdir()
    dest.mkdir()
    outside.mkdir()
    (outside / "file").write_bytes(b"not admitted")
    (source / "leaf").symlink_to(outside / "file")
    (source / "linked_parent").symlink_to(outside, target_is_directory=True)
    for rel in ("leaf", "linked_parent/file"):
        with pytest.raises(OSError):
            reuse.materialize_working_subset(source, [rel], dest)
        assert not list(dest.iterdir())
    assert (outside / "file").read_bytes() == b"not admitted"
