"""Unit tests for opt-in, in-run, fail-closed L2 clean-round snapshot reuse (C2-2)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import yaml

from code_forge.autofix import StubAutoFixer
from code_forge.baseline import GitRefBaseline, resolve_baseline, serialize_baseline_spec
from code_forge.falsify import StubFalsifier
from code_forge.l2_snapshot_reuse import (
    InRunL2SnapshotCache,
    capture_l2_snapshot_binding,
    hash_worktree_closure,
)
from code_forge.machine import StateMachine
from code_forge.mutation import run_mutation
from code_forge.source import compute_source_hash
from code_forge.state import Mode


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
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "add", *to_add], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=env, check=True)
    (pkg / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8")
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
    sm.resolved_review = type(sm.resolved_review)(**{**sm.resolved_review.__dict__, "target_kind": "COMMIT"})
    assert capture_l2_snapshot_binding(sm) is None


def test_capture_binding_fails_closed_missing_also_copy(tmp_path: Path) -> None:
    repo, _ = _init_repo(
        tmp_path,
        gate_cfg={"test": {"command": ["pytest", "-q"], "also_copy": ["missing_dir/"]}},
    )
    sm = _make_sm(repo, enable_reuse=True)
    with patch.object(sm, "_load_trusted_gate_config", return_value={"test": {"command": ["pytest", "-q"], "also_copy": ["missing_dir/"]}}):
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
        patch.object(sm, "_load_trusted_gate_config", return_value={"test": {"command": ["pytest", "-q"]}}),
    ):
        sm._run_l2_phase()

    assert len(calls) == 1
    assert sm._l2_snapshot_cache is None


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
        patch.object(sm, "_load_trusted_gate_config", return_value={"test": {"command": ["pytest", "-q"]}}),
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
