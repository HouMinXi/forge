# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Tests for cross-repo diff acquisition and context assembly.

Uses real git repos with tmp_path + monkeypatch GIT_CEILING_DIRECTORIES
to prevent test repos from leaking into the parent repo's git state.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from code_forge.cross_repo import (
    build_cross_repo_context,
    derive_source_files,
    get_sibling_diff,
    make_per_repo_cwd,
)
from code_forge.errors import BaselineResolutionError
from code_forge.falsify import MAX_FALSIFY_TIMEOUT_S


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a real git repo with main and feature branches.

    main:    file.py = "x = 1\\n"
    feature: file.py = "x = 2\\n"
    HEAD left on main after setup.
    """
    monkeypatch.setenv(
        "GIT_CEILING_DIRECTORIES",
        str(tmp_path.parent),
        prepend=os.pathsep,
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *cmd: subprocess.run(  # noqa: E731
        list(cmd),
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    run("git", "init", "-b", "main")
    run("git", "config", "user.email", "test@test.com")
    run("git", "config", "user.name", "Test")

    (repo / "file.py").write_text("x = 1\n")
    run("git", "add", "file.py")
    run("git", "commit", "-m", "init")

    run("git", "checkout", "-b", "feature")
    (repo / "file.py").write_text("x = 2\n")
    run("git", "add", "file.py")
    run("git", "commit", "-m", "change")

    run("git", "checkout", "main")
    return repo


# ---------------------------------------------------------------------------
# get_sibling_diff
# ---------------------------------------------------------------------------


def test_get_sibling_diff_happy(git_repo: Path) -> None:
    """Diff between main..feature returns non-empty diff string."""
    diff = get_sibling_diff(git_repo, "main..feature")
    assert diff
    assert "file.py" in diff


def test_get_sibling_diff_no_changes(git_repo: Path) -> None:
    """Same ref both sides produces empty diff."""
    diff = get_sibling_diff(git_repo, "main..main")
    assert diff == ""


def test_get_sibling_diff_invalid_ref(git_repo: Path) -> None:
    """Unknown branch raises BaselineResolutionError (fail-closed)."""
    with pytest.raises(BaselineResolutionError):
        get_sibling_diff(git_repo, "main..nonexistent-branch")


def test_get_sibling_diff_bad_ref_format(git_repo: Path) -> None:
    """Ref without '..' raises ValueError."""
    with pytest.raises(ValueError, match="baseline[.][.]head"):
        get_sibling_diff(git_repo, "main-feature")


def test_get_sibling_diff_empty_baseline(git_repo: Path) -> None:
    """Ref with empty baseline (..head) raises ValueError."""
    with pytest.raises(ValueError, match="baseline[.][.]head"):
        get_sibling_diff(git_repo, "..feature")


def test_get_sibling_diff_empty_head(git_repo: Path) -> None:
    """Ref with empty head (baseline..) raises ValueError."""
    with pytest.raises(ValueError, match="baseline[.][.]head"):
        get_sibling_diff(git_repo, "main..")


# ---------------------------------------------------------------------------
# build_cross_repo_context
# ---------------------------------------------------------------------------


def test_build_cross_repo_context_summary_header() -> None:
    """Output starts with 'Cross-repo review:' summary line."""
    repos = [
        {"label": "primary", "ref": "main..feat", "diff": "diff --git a/f b/f\n"},
    ]
    result = build_cross_repo_context(repos)
    assert result.startswith("Cross-repo review:")


def test_build_cross_repo_context_labeled_blocks() -> None:
    """Each repo section has '## Repo: [label]' heading."""
    repos = [
        {"label": "primary", "ref": "main..feat-a", "diff": "diff --git a/f b/f\n"},
        {"label": "sibling", "ref": "main..feat-b", "diff": "diff --git a/g b/g\n"},
    ]
    result = build_cross_repo_context(repos)
    assert "## Repo: [primary]" in result
    assert "## Repo: [sibling]" in result


def test_build_cross_repo_context_empty_diff() -> None:
    """Empty diff produces '(no changes)' in the block."""
    repos = [
        {"label": "empty-repo", "ref": "main..main", "diff": ""},
    ]
    result = build_cross_repo_context(repos)
    assert "(no changes)" in result


def test_build_cross_repo_context_empty_repos() -> None:
    """Empty repos list returns empty string."""
    assert build_cross_repo_context([]) == ""


# ---------------------------------------------------------------------------
# make_per_repo_cwd
# ---------------------------------------------------------------------------


def test_make_per_repo_cwd_creates_dirs() -> None:
    """Returned path exists with .code-forge/ subdir."""
    cwd = make_per_repo_cwd("test-label")
    try:
        assert cwd.is_dir()
        assert (cwd / ".code-forge").is_dir()
    finally:
        import shutil

        shutil.rmtree(cwd, ignore_errors=True)


def test_make_per_repo_cwd_unique() -> None:
    """Two calls with same label return different paths."""
    cwd1 = make_per_repo_cwd("same")
    cwd2 = make_per_repo_cwd("same")
    try:
        assert cwd1 != cwd2
    finally:
        import shutil

        shutil.rmtree(cwd1, ignore_errors=True)
        shutil.rmtree(cwd2, ignore_errors=True)


def test_make_per_repo_cwd_seeds_gate_config() -> None:
    """When gate_config is provided, gate.yaml is written into .code-forge/."""
    config = {"test": {"command": ["pytest", "-q"]}, "outlet": "subprocess"}
    cwd = make_per_repo_cwd("seeded", gate_config=config)
    try:
        gate_path = cwd / ".code-forge" / "gate.yaml"
        assert gate_path.exists()
        loaded = yaml.safe_load(gate_path.read_text())
        assert loaded["outlet"] == "subprocess"
    finally:
        import shutil

        shutil.rmtree(cwd, ignore_errors=True)


# ---------------------------------------------------------------------------
# derive_source_files
# ---------------------------------------------------------------------------


def test_derive_source_files_absolute(tmp_path: Path) -> None:
    """Returns absolute paths resolved against repo_path."""
    diff_text = (
        "diff --git a/src/main.py b/src/main.py\n"
        "--- a/src/main.py\n"
        "+++ b/src/main.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    files = derive_source_files(tmp_path, diff_text)
    assert len(files) == 1
    assert files[0].is_absolute()
    assert str(files[0]).startswith(str(tmp_path))


def test_derive_source_files_empty_diff() -> None:
    """Empty diff returns empty list (not error)."""
    files = derive_source_files(Path("/tmp"), "")
    assert files == []


# ---------------------------------------------------------------------------
# Cross-validator: gate_check and cross_repo reject the same bad refs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_ref",
    [
        "main-feature",  # no ".."
        "main...feature",  # three dots
        "..feature",  # empty baseline
        "main..",  # empty head
        "-dash..feature",  # baseline starts with dash (option injection)
        "main..-dash",  # head starts with dash
        ".dot..feature",  # baseline starts with dot
        "main; rm -rf..head",  # shell metacharacters in baseline
    ],
)
def test_ref_validation_consistent(
    tmp_path: Path,
    git_repo: Path,
    bad_ref: str,
) -> None:
    """Both validate_siblings() and get_sibling_diff() reject the same refs."""
    from code_forge.gate_check import validate_siblings

    gate_yaml_dir = tmp_path / ".code-forge"
    gate_yaml_dir.mkdir(exist_ok=True)
    siblings = [{"repo": str(git_repo), "ref": bad_ref}]

    with pytest.raises(ValueError):
        validate_siblings(siblings, gate_yaml_dir=gate_yaml_dir)

    with pytest.raises(ValueError):
        get_sibling_diff(git_repo, bad_ref)


# ---------------------------------------------------------------------------
# Thread isolation and orchestrator tests
# ---------------------------------------------------------------------------


def test_thread_isolation() -> None:
    """make_per_repo_cwd() returns distinct paths; writes do not collide."""
    import shutil

    p1 = make_per_repo_cwd("repo")
    p2 = make_per_repo_cwd("repo")
    try:
        assert p1 != p2
        (p1 / ".code-forge" / "mutation-result.json").write_text("A")
        (p2 / ".code-forge" / "mutation-result.json").write_text("B")
        assert (p1 / ".code-forge" / "mutation-result.json").read_text() == "A"
        assert (p2 / ".code-forge" / "mutation-result.json").read_text() == "B"
    finally:
        shutil.rmtree(p1, ignore_errors=True)
        shutil.rmtree(p2, ignore_errors=True)


def test_same_stack_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """validate_siblings() rejects sibling with different language when primary_language set."""
    from code_forge.detect import DetectionResult
    from code_forge.gate_check import validate_siblings

    gate_yaml_dir = tmp_path / ".code-forge"
    gate_yaml_dir.mkdir()
    sibling_dir = tmp_path / "sibling"
    sibling_dir.mkdir()

    monkeypatch.setattr(
        "code_forge.detect.detect_toolchain",
        lambda path: DetectionResult(detected=[], missing=[], language="shell"),
    )
    siblings = [{"repo": str(sibling_dir), "ref": "main..feature"}]
    with pytest.raises(ValueError, match="same-stack"):
        validate_siblings(
            siblings,
            gate_yaml_dir=gate_yaml_dir,
            primary_language="python",
        )


def test_invalid_ref_fail_closed(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_cross_repo() propagates BaselineResolutionError on bad sibling ref."""
    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode

    monkeypatch.setenv(
        "GIT_CEILING_DIRECTORIES",
        str(tmp_path.parent),
        prepend=os.pathsep,
    )
    with pytest.raises(BaselineResolutionError):
        run_cross_repo(
            primary_path=git_repo,
            primary_ref="main..feature",
            primary_label="primary",
            siblings=[
                {
                    "repo": str(git_repo),
                    "ref": "main..nonexistent-xyz",
                    "label": "bad-sib",
                }
            ],
            gate_config={"test": {"command": ["pytest", "-q"]}},
            mode=Mode.LOCAL,
            engine_choice="stub",
            backend=None,
            max_rounds=1,
            max_fix_attempts=1,
            clean_round_threshold=1,
        )


def test_thread_exception_propagates(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thread-internal exception propagates to caller (not swallowed)."""
    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode

    monkeypatch.setenv(
        "GIT_CEILING_DIRECTORIES",
        str(tmp_path.parent),
        prepend=os.pathsep,
    )

    class _BoomMachine:
        def __init__(self, **kwargs):
            pass

        def run(self):
            raise RuntimeError("boom from thread")

    monkeypatch.setattr("code_forge.machine.StateMachine", _BoomMachine)

    with pytest.raises(RuntimeError, match="boom from thread"):
        run_cross_repo(
            primary_path=git_repo,
            primary_ref="main..feature",
            primary_label="primary",
            siblings=[],
            gate_config={"test": {"command": ["pytest", "-q"]}},
            mode=Mode.LOCAL,
            engine_choice="stub",
            backend=None,
            max_rounds=1,
            max_fix_attempts=1,
            clean_round_threshold=1,
        )


def test_pending_escalates_to_fail(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Primary PENDING is escalated to FAIL in cross-repo mode."""
    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode, Verdict

    monkeypatch.setenv(
        "GIT_CEILING_DIRECTORIES",
        str(tmp_path.parent),
        prepend=os.pathsep,
    )

    class _PendingMachine:
        def __init__(self, **kwargs):
            pass

        def run(self):
            return Verdict.PENDING

    monkeypatch.setattr("code_forge.machine.StateMachine", _PendingMachine)

    messages = []
    result = run_cross_repo(
        primary_path=git_repo,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[],
        gate_config={"test": {"command": ["pytest", "-q"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=1,
        max_fix_attempts=1,
        clean_round_threshold=1,
        output_fn=messages.append,
    )
    assert result == Verdict.FAIL
    assert any("PENDING" in m for m in messages)


def test_validate_base_matches_dispatch(tmp_path: Path) -> None:
    """run_cross_repo uses the same containment base as dispatch-level validation.

    An absolute path outside the project root must be rejected by
    run_cross_repo's own validate_siblings call (narrow base:
    gate_root = primary_path), proving self-authoritative path safety.
    """
    from code_forge.gate_check import validate_siblings

    project = tmp_path / "project"
    project.mkdir()
    code_forge_dir = project / ".code-forge"
    code_forge_dir.mkdir()

    out_of_bounds = "/etc/passwd"
    siblings_abs = [{"repo": out_of_bounds, "ref": "main..feature"}]
    # Narrow base: gate_yaml_dir = .code-forge/, gate_root = project
    with pytest.raises(ValueError, match="traverses outside"):
        validate_siblings(siblings_abs, gate_yaml_dir=code_forge_dir)


def test_run_cross_repo_uses_narrow_base(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_cross_repo passes gate_yaml_dir = primary_path / '.code-forge'
    (narrow base, gate_root = primary_path), not primary_path itself
    (wide base, gate_root = primary_path.parent)."""
    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode

    monkeypatch.setenv(
        "GIT_CEILING_DIRECTORIES",
        str(tmp_path.parent),
        prepend=os.pathsep,
    )

    captured = {}
    real_vs = __import__("code_forge.gate_check", fromlist=["validate_siblings"]).validate_siblings

    def _spy(siblings, gate_yaml_dir, primary_language=None):
        captured["gate_yaml_dir"] = gate_yaml_dir
        return real_vs(siblings, gate_yaml_dir, primary_language)

    monkeypatch.setattr("code_forge.gate_check.validate_siblings", _spy)

    class _PassMachine:
        def __init__(self, **kwargs):
            pass

        def run(self):
            from code_forge.state import Verdict

            return Verdict.PASS

    monkeypatch.setattr("code_forge.machine.StateMachine", _PassMachine)

    run_cross_repo(
        primary_path=git_repo,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[],
        gate_config={"test": {"command": ["pytest", "-q"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=1,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    assert captured["gate_yaml_dir"] == git_repo / ".code-forge"


def test_sibling_crash_is_advisory(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sibling thread crash does not abort the joint review."""
    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode, Verdict

    monkeypatch.setenv(
        "GIT_CEILING_DIRECTORIES",
        str(tmp_path.parent),
        prepend=os.pathsep,
    )

    class _CrashOnSibling:
        """Primary returns PASS; any non-primary raises.

        Determinism: __init__ records the label, run() branches on it.
        Thread scheduling order (which __init__ runs first) does NOT
        affect which run() crashes, because the decision depends solely
        on the label value, not on call sequence.  Coupled to
        run_cross_repo._thread_fn (baseline_spec_repr=label).
        """

        def __init__(self, **kwargs):
            label = kwargs.get("baseline_spec_repr")
            assert label is not None, (
                "StateMachine did not receive baseline_spec_repr; "
                "cross_repo.py contract may have changed"
            )
            self._is_primary = label == "primary"

        def run(self):
            if not self._is_primary:
                raise RuntimeError("sibling boom")
            return Verdict.PASS

    monkeypatch.setattr("code_forge.machine.StateMachine", _CrashOnSibling)

    sib = tmp_path / "sibling"
    sib.mkdir()
    run = lambda *cmd: subprocess.run(  # noqa: E731
        list(cmd),
        cwd=sib,
        check=True,
        capture_output=True,
        text=True,
    )
    run("git", "init", "-b", "main")
    run("git", "config", "user.email", "t@t.com")
    run("git", "config", "user.name", "T")
    (sib / "f.py").write_text("y = 1\n")
    run("git", "add", "f.py")
    run("git", "commit", "-m", "init")
    run("git", "checkout", "-b", "feature")
    (sib / "f.py").write_text("y = 2\n")
    run("git", "add", "f.py")
    run("git", "commit", "-m", "change")
    run("git", "checkout", "main")

    messages = []
    result = run_cross_repo(
        primary_path=git_repo,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sib),
                "ref": "main..feature",
                "label": "sib",
            }
        ],
        gate_config={"test": {"command": ["pytest", "-q"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=1,
        max_fix_attempts=1,
        clean_round_threshold=1,
        output_fn=messages.append,
    )
    assert result == Verdict.PASS
    assert any("crashed" in m for m in messages)


# ---------------------------------------------------------------------------
# CLI dispatch tests
# ---------------------------------------------------------------------------


def test_single_repo_zero_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No-siblings gate.yaml returns falsy siblings from _load_gate_siblings.

    Part A: load_gate_config on a no-siblings config -> siblings absent.
    Part B: _load_gate_siblings returns falsy siblings.
    """
    from code_forge.cli import _load_gate_siblings
    from code_forge.gate_check import load_gate_config

    # Part A: load_gate_config on a no-siblings config -> siblings absent
    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir(parents=True)
    gate_yaml = gate_dir / "gate.yaml"
    gate_yaml.write_text("test:\n  command: [pytest, -q]\n")
    cfg = load_gate_config(gate_yaml)
    assert cfg.get("siblings") is None

    # Part B: drive the REAL dispatch helper with a no-siblings gate.yaml
    # and verify it returns falsy siblings (-> _run falls through to
    # _run_hold_loop, never calls run_cross_repo).
    _gate_raw, _gate_siblings = _load_gate_siblings(gate_yaml)
    assert not _gate_siblings

    # Also verify with a gate.yaml that HAS siblings -> truthy
    gate_yaml.write_text(
        "test:\n  command: [pytest, -q]\nsiblings:\n  - repo: ../sib\n    ref: main..feat\n"
    )
    _raw2, _sibs2 = _load_gate_siblings(gate_yaml)
    assert _sibs2  # non-empty -> dispatch would fire


def test_remote_url_rejected() -> None:
    """validate_siblings rejects remote https:// repo (v1 local-only)."""
    from code_forge.gate_check import validate_siblings

    siblings = [{"repo": "https://github.com/x/y", "ref": "main..feature"}]
    with pytest.raises(ValueError, match="remote"):
        validate_siblings(siblings, gate_yaml_dir=Path("/tmp"))


def test_malformed_gate_yaml_fails_closed(tmp_path: Path) -> None:
    """A malformed or non-mapping gate.yaml raises CliError instead of hiding siblings."""
    from code_forge.cli import _load_gate_siblings
    from code_forge.errors import CliError

    gate_yaml = tmp_path / "gate.yaml"
    # Malformed YAML (unterminated flow sequence that looks like it has siblings)
    gate_yaml.write_text("siblings: [\n")
    with pytest.raises(CliError, match="malformed gate.yaml"):
        _load_gate_siblings(gate_yaml)

    # Non-dict YAML (bare string)
    gate_yaml.write_text("just a bare string")
    with pytest.raises(CliError, match="gate.yaml must be a mapping"):
        _load_gate_siblings(gate_yaml)

    # Missing file -> ({}, None)
    gate_yaml.unlink()
    assert _load_gate_siblings(gate_yaml) == ({}, None)


def test_dispatch_verdict_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """_cross_repo_verdict_or_none handles both sibling and no-sibling paths."""
    from code_forge.cli import _cross_repo_verdict_or_none
    from code_forge.state import Verdict

    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir(parents=True)
    gate_yaml = gate_dir / "gate.yaml"

    # Mock run_cross_repo
    def mock_run_cross_repo(*args, **kwargs):
        return Verdict.PASS

    monkeypatch.setattr("code_forge.cross_repo.run_cross_repo", mock_run_cross_repo)

    from code_forge.baseline import GitRefBaseline

    baseline_spec = GitRefBaseline("main")
    head_spec = GitRefBaseline("feature")

    def mock_warn(msg):
        pass

    # No siblings -> returns None
    gate_yaml.write_text("test:\n  command: [pytest, -q]\n")
    res = _cross_repo_verdict_or_none(
        gate_yaml_path=gate_yaml,
        cwd=tmp_path,
        baseline_spec=baseline_spec,
        head_spec=head_spec,
        mode=None,
        engine_choice=None,
        backend=None,
        max_rounds=1,
        max_fix=1,
        _clean_threshold=1,
        warn=mock_warn,
    )
    assert res is None

    # With siblings -> calls run_cross_repo -> returns Verdict.PASS
    gate_yaml.write_text(
        f"test:\n  command: [pytest, -q]\nsiblings:\n  - repo: {tmp_path}\n    ref: main..feature\n"
    )
    res = _cross_repo_verdict_or_none(
        gate_yaml_path=gate_yaml,
        cwd=tmp_path,
        baseline_spec=baseline_spec,
        head_spec=head_spec,
        mode=None,
        engine_choice=None,
        backend=None,
        max_rounds=1,
        max_fix=1,
        _clean_threshold=1,
        warn=mock_warn,
    )
    assert res == Verdict.PASS


@pytest.mark.parametrize(
    "flags, expected",
    [
        ([], {"falsify_timeout_s": 0, "falsify_idle_timeout_s": 0}),
        (
            ["--falsify-timeout-s", "17", "--falsify-idle-timeout-s", "9"],
            {"falsify_timeout_s": 17, "falsify_idle_timeout_s": 9},
        ),
        (
            ["--falsify-timeout-s", "240", "--falsify-idle-timeout-s", "45"],
            {"falsify_timeout_s": 240, "falsify_idle_timeout_s": 45},
        ),
        (
            ["--falsify-timeout-s", "17"],
            {"falsify_timeout_s": 17, "falsify_idle_timeout_s": 0},
        ),
        (
            ["--falsify-idle-timeout-s", "9"],
            {"falsify_timeout_s": 0, "falsify_idle_timeout_s": 9},
        ),
    ],
    ids=["default", "small", "large", "only-wall", "only-idle"],
)
def test_cli_cross_repo_forwards_falsify_timeouts_to_each_repo(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags,
    expected,
) -> None:
    """CLI flags must reach every cross-repo falsifier; default stays off."""
    run_cli, _, _ = _prepare_cross_repo_timeout_cli(tmp_path, git_repo, monkeypatch)
    cross_kwargs, by_label = run_cli(flags)
    assert cross_kwargs["falsify_timeout_s"] == expected["falsify_timeout_s"]
    assert cross_kwargs["falsify_idle_timeout_s"] == expected["falsify_idle_timeout_s"]
    assert "falsify_options" not in cross_kwargs

    for kwargs, _built, _consumer in by_label.values():
        assert kwargs["falsify_timeout_s"] == expected["falsify_timeout_s"]
        assert kwargs["falsify_idle_timeout_s"] == expected["falsify_idle_timeout_s"]
        assert "falsify_options" not in kwargs


def test_cross_repo_falsify_timeouts_default_when_omitted(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting both timeout arguments keeps defaults off and rejects a packed mapping."""
    from code_forge.state import Verdict

    run_cli, falsifier_calls, real_run_cross_repo = _prepare_cross_repo_timeout_cli(
        tmp_path, git_repo, monkeypatch
    )
    cross_kwargs, _by_label = run_cli([])
    falsifier_calls.clear()
    default_kwargs = {
        key: value
        for key, value in cross_kwargs.items()
        if key not in ("falsify_timeout_s", "falsify_idle_timeout_s")
    }
    assert real_run_cross_repo(**default_kwargs) == Verdict.PASS
    assert len(falsifier_calls) == 2
    for kwargs, _built in falsifier_calls:
        assert kwargs["falsify_timeout_s"] == 0
        assert kwargs["falsify_idle_timeout_s"] == 0

    falsifier_calls.clear()
    with pytest.raises(TypeError, match="falsify_options"):
        real_run_cross_repo(**cross_kwargs, falsify_options={"falsify_timeout_s": 1})
    assert falsifier_calls == []


def test_cross_repo_falsifier_objects_are_wired_by_repository(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Factory results reach each StateMachine by repo identity; primary wraps both."""
    from code_forge.cross_repo import RepositoryFalsifier
    from code_forge.source import compute_source_hash

    run_cli, _, _ = _prepare_cross_repo_timeout_cli(tmp_path, git_repo, monkeypatch)
    _cross_kwargs, by_label = run_cli(["--falsify-timeout-s", "17"])
    primary_kwargs, primary_built, primary_consumer = by_label["primary"]
    sibling_kwargs, sibling_built, sibling_consumer = by_label["sibling"]
    assert primary_built is not sibling_built
    assert isinstance(primary_consumer, RepositoryFalsifier)
    assert primary_consumer.primary is primary_built
    expected = {
        f"primary@{compute_source_hash(git_diff=primary_kwargs['diff_text'])}": primary_built,
        f"sibling@{compute_source_hash(git_diff=sibling_kwargs['diff_text'])}": sibling_built,
    }
    assert primary_consumer.repositories == expected
    assert sibling_consumer is sibling_built


@pytest.mark.parametrize(
    "bad_value",
    [True, False, "17", 17.0, MAX_FALSIFY_TIMEOUT_S + 1, -1],
    ids=["true", "false", "string", "float", "over-max", "negative"],
)
@pytest.mark.parametrize("key", ["falsify_timeout_s", "falsify_idle_timeout_s"])
def test_cross_repo_rejects_invalid_falsify_timeouts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    bad_value,
) -> None:
    """Both timeout arguments reject bools, non-integers and out-of-range values."""
    from code_forge import cross_repo
    from code_forge.state import Mode

    detect_toolchain = MagicMock()
    monkeypatch.setattr("code_forge.detect.detect_toolchain", detect_toolchain)
    with pytest.raises(ValueError, match=key):
        cross_repo.run_cross_repo(
            primary_path=tmp_path,
            primary_ref="main..feature",
            primary_label="primary",
            siblings=[],
            gate_config={},
            mode=Mode.LOCAL,
            engine_choice="stub",
            backend=None,
            max_rounds=1,
            max_fix_attempts=1,
            clean_round_threshold=1,
            **{key: bad_value},
        )
    detect_toolchain.assert_not_called()


def _prepare_cross_repo_timeout_cli(
    tmp_path: Path,
    primary: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Build a real two-repo CLI review and spy on timeout forwarding."""
    from code_forge import cli, cross_repo, factories, trust
    from code_forge.backend import BackendConfig
    from code_forge.state import Verdict

    sibling = _make_repo(
        primary,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(primary)
    gate_data = {
        "test": {"command": ["echo", "ok"]},
        "siblings": [{"repo": str(sibling), "ref": "main..feature", "label": "sibling"}],
    }
    gate = primary / ".code-forge" / "gate.yaml"
    gate.parent.mkdir()
    gate.write_text(yaml.safe_dump(gate_data))
    trust.record_trust(gate, gate_data)
    backend = BackendConfig(
        name="test",
        type="api",
        format="openai",
        base_url="https://example.invalid",
        model="test",
        max_tokens=4096,
        api_key_env="TEST_KEY",
    )
    monkeypatch.setattr("code_forge.backend.resolve_backend", lambda *a, **kw: backend)
    monkeypatch.setattr(cli, "load_registry", lambda *a: {"ruff": {"type": "linter"}})
    monkeypatch.setattr(
        cli,
        "build_l2_runner",
        lambda *, cwd=None: lambda *args, **kwargs: ([], []),
    )
    real_build_falsifier = factories.build_falsifier
    falsifier_calls = []

    def spy_falsifier(*args, **kwargs):
        built = real_build_falsifier(*args, **kwargs)
        falsifier_calls.append((kwargs, built))
        return built

    monkeypatch.setattr(factories, "build_falsifier", spy_falsifier)
    machine_falsifiers = []

    def spy_machine_run(self):
        machine_falsifiers.append((self.baseline_spec_repr, self.falsifier))
        return Verdict.PASS

    monkeypatch.setattr("code_forge.machine.StateMachine.run", spy_machine_run)
    real_run_cross_repo = cross_repo.run_cross_repo
    cross_calls = []

    def spy_run_cross_repo(*args, **kwargs):
        cross_calls.append(kwargs)
        return real_run_cross_repo(*args, **kwargs)

    monkeypatch.setattr(cross_repo, "run_cross_repo", spy_run_cross_repo)

    def run_cli(flags):
        args = cli._build_parser().parse_args(
            [
                "review",
                "--mode",
                "local",
                "--allow-main",
                "--outlet",
                "subprocess",
                "--backend",
                "test",
                "--baseline",
                "main",
                "--head",
                "feature",
                "--falsification-engine",
                "stub",
                *flags,
            ]
        )
        assert (
            cli._run(
                args,
                {"FORGE_PROJECT_DIR": str(primary), "TEST_KEY": "dummy"},
                primary,
            )
            == Verdict.PASS
        )
        assert len(cross_calls) == 1
        assert len(machine_falsifiers) == len(falsifier_calls) == 2
        by_label = {}
        for kwargs, built in falsifier_calls:
            headers = [line for line in kwargs["diff_text"].splitlines() if line.startswith("+++ b/")]
            if headers == ["+++ b/file.py"]:
                label = "primary"
            elif headers == ["+++ b/lib.py"]:
                label = "sibling"
            else:
                raise AssertionError("unexpected repository diff header")
            assert label not in by_label
            by_label[label] = (kwargs, built)
        assert set(by_label) == {"primary", "sibling"}
        machine_by_label = dict(machine_falsifiers)
        assert set(machine_by_label) == {"primary", "sibling"}
        return cross_calls[0], {
            label: (kwargs, built, machine_by_label[label])
            for label, (kwargs, built) in by_label.items()
        }

    return run_cli, falsifier_calls, real_run_cross_repo


# ---------------------------------------------------------------------------
# Integration tests: two-repo cross-repo flow
#
# Mock strategy:
#   Tests that need to control per-repo verdicts (primary PASS / sibling
#   FAIL) replace StateMachine with a mock that identifies itself via the
#   baseline_spec_repr kwarg (run_cross_repo._thread_fn).  This is an intentional
#   coupling to the production contract -- if the kwarg is renamed or
#   removed, the assert in each mock __init__ will surface it as a loud
#   failure.
#
#   Tests that verify receipts or end-to-end PASS run the REAL
#   StateMachine with engine_choice="stub" (no network, no LLM).
#
# Threading:
#   pytest runs test functions sequentially (single thread).  The threads
#   inside run_cross_repo are internal to that call and join before it
#   returns.  No cross-test concurrency exists.
#
# GIT_CEILING_DIRECTORIES:
#   Prepended (via monkeypatch) with tmp_path.parent by _make_repo,
#   consistent with the git_repo fixture above.  Duplicate prepends
#   when _make_repo is called twice with the same base are harmless
#   (git tolerates repeated paths).  monkeypatch restores the original
#   at teardown.
# ---------------------------------------------------------------------------


def _make_repo(
    base: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    filename: str = "main.py",
    content_v1: str = "x = 1\n",
    content_v2: str = "x = 2\n",
) -> Path:
    """Create a real git repo with main + feature branch under base/name.

    GIT_CEILING_DIRECTORIES is prepended with base.parent (same strategy
    as the git_repo fixture) to prevent git from escaping into a real
    repo.  monkeypatch restores the original value at test teardown.
    """
    monkeypatch.setenv(
        "GIT_CEILING_DIRECTORIES",
        str(base.parent),
        prepend=os.pathsep,
    )
    repo = base / name
    repo.mkdir(parents=True, exist_ok=True)
    run = lambda *cmd: subprocess.run(  # noqa: E731
        list(cmd),
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    run("git", "init", "-b", "main")
    run("git", "config", "user.email", "test@test.com")
    run("git", "config", "user.name", "Test")
    (repo / filename).write_text(content_v1)
    run("git", "add", filename)
    run("git", "commit", "-m", "init")
    run("git", "checkout", "-b", "feature")
    (repo / filename).write_text(content_v2)
    run("git", "add", filename)
    run("git", "commit", "-m", "change")
    run("git", "checkout", "main")
    return repo


def test_joint_context_contains_both_diffs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two real repos produce a joint context with both repo headings."""
    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )
    p_diff = get_sibling_diff(primary, "main..feature")
    s_diff = get_sibling_diff(sibling, "main..feature")
    ctx = build_cross_repo_context(
        [
            {"label": "primary", "ref": "main..feature", "diff": p_diff},
            {"label": "sibling", "ref": "main..feature", "diff": s_diff},
        ]
    )
    assert ctx.startswith("Cross-repo review:")
    assert "## Repo: [primary]" in ctx
    assert "## Repo: [sibling]" in ctx
    assert "main.py" in ctx
    assert "lib.py" in ctx


def test_findings_attributed_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-repo diff blocks contain only their own diff text."""
    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )
    p_diff = get_sibling_diff(primary, "main..feature")
    s_diff = get_sibling_diff(sibling, "main..feature")
    ctx = build_cross_repo_context(
        [
            {"label": "primary", "ref": "main..feature", "diff": p_diff},
            {"label": "sibling", "ref": "main..feature", "diff": s_diff},
        ]
    )
    header = ctx.splitlines()[0]
    assert "primary" in header and "sibling" in header
    primary_start = ctx.index("## Repo: [primary]")
    sibling_start = ctx.index("## Repo: [sibling]")
    primary_section = ctx[primary_start:sibling_start]
    sibling_section = ctx[sibling_start:]
    assert "main.py" in primary_section
    assert "lib.py" not in primary_section, "cross-contamination: sibling diff in primary"
    assert "lib.py" in sibling_section
    assert "main.py" not in sibling_section, "cross-contamination: primary diff in sibling"


def test_run_cross_repo_real_primary_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_cross_repo() with real L1 evidence on two real repos returns PASS."""
    from code_forge.cross_repo import run_cross_repo
    from code_forge.falsify import StubFalsifier
    from code_forge.llm_invoke import Usage
    from code_forge.state import Mode, Verdict

    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )
    from code_forge.receipt_scope import repository_scope

    _, manifest = repository_scope(
        {
            "primary": get_sibling_diff(primary, "main..feature"),
            "sibling": get_sibling_diff(sibling, "main..feature"),
        }
    )
    excerpts = [
        {
            "pass_name": p,
            "file": "%s@%s/%s" % (label, manifest[label], filename),
            "start_line": 1,
            "end_line": 1,
            "content": content,
            "rationale": "witnessed",
        }
        for p in ("qodo", "expert", "adversarial")
        for label, filename, content in (("primary", "main.py", "x = 2"), ("sibling", "lib.py", "y = 2"))
    ]
    monkeypatch.setattr(
        "code_forge.factories.build_l1_provider",
        lambda *a, **kw: lambda: ([], excerpts, Usage(), 0.0),
    )
    monkeypatch.setattr(
        "code_forge.factories.build_falsifier",
        lambda *a, **kw: StubFalsifier(),
    )
    result = run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="real",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    assert result == Verdict.PASS


def test_run_cross_repo_primary_determines_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Primary PASS + sibling FAIL yields joint PASS with advisory warning.

    Mock replaces StateMachine: the real stub engine always returns PASS
    for both repos, but this test needs a controlled FAIL from the sibling
    to verify the primary-authoritative merge rule.
    """
    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode, Verdict

    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )

    class _PrimaryPassSiblingFail:
        """Coupled to run_cross_repo._thread_fn (baseline_spec_repr=label)."""

        def __init__(self, **kwargs):
            label = kwargs.get("baseline_spec_repr")
            assert label is not None, (
                "StateMachine did not receive baseline_spec_repr; "
                "cross_repo.py contract may have changed"
            )
            self._is_primary = label == "primary"

        def run(self):
            return Verdict.PASS if self._is_primary else Verdict.FAIL

    monkeypatch.setattr("code_forge.machine.StateMachine", _PrimaryPassSiblingFail)

    messages = []
    result = run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
        output_fn=messages.append,
    )
    assert result == Verdict.PASS
    # run_cross_repo emits a "[cross-repo] WARNING: sibling(s) ...
    # have findings" message when a sibling verdict is FAIL/ESCALATED.
    assert len(messages) > 0, "expected advisory output but got none"
    assert any("[cross-repo] WARNING" in m and "findings" in m for m in messages)


def test_l0_runs_on_each_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Source files handed to StateMachine are non-empty absolute paths for
    both repos, proving per-repo source derivation is correct.

    Mock replaces StateMachine to capture source_files: the stub engine
    with a minimal gate_config has no L0 tool registry, so it cannot
    detect planted defects in this test environment.  The weaker assertion
    on source_files proves L0 inputs are correctly plumbed and would run
    if tools were configured.
    """
    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode, Verdict

    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )

    captured = {}

    class _CaptureSM:
        """Coupled to run_cross_repo._thread_fn (resolved_review, baseline_spec_repr)."""

        def __init__(self, **kwargs):
            label = kwargs.get("baseline_spec_repr")
            assert label is not None, (
                "StateMachine did not receive baseline_spec_repr; "
                "run_cross_repo contract may have changed"
            )
            resolved = kwargs.get("resolved_review")
            assert resolved is not None, (
                "%s: resolved_review was None; run_cross_repo should always construct one" % label
            )
            assert hasattr(resolved, "source_files"), (
                "%s: resolved_review has no source_files attr; "
                "ResolvedReview contract may have changed" % label
            )
            captured[label] = list(resolved.source_files)

        def run(self):
            return Verdict.PASS

    monkeypatch.setattr("code_forge.machine.StateMachine", _CaptureSM)

    run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    assert "primary" in captured
    assert "sibling" in captured
    for label, files in captured.items():
        assert len(files) > 0, "%s got empty source_files" % label
        for f in files:
            assert f.is_absolute(), "%s: %s is not absolute" % (label, f)


def test_deletion_scope_reaches_each_repo_machine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleted semantic scope stays complete; delegated L0 only receives live inputs."""
    from code_forge.cross_repo import run_cross_repo
    from code_forge.machine import StateMachine
    from code_forge.state import Mode, Verdict

    primary = _make_repo(
        tmp_path, monkeypatch, "primary", content_v1="x = 1\ny = 2\n", content_v2="x = 1\n"
    )
    sibling = _make_repo(tmp_path, monkeypatch, "sibling", filename="deleted.py")
    subprocess.run(["git", "checkout", "feature"], cwd=sibling, check=True, capture_output=True)
    (sibling / "deleted.py").unlink()
    subprocess.run(["git", "add", "--all"], cwd=sibling, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--amend", "--no-edit"], cwd=sibling, check=True, capture_output=True
    )
    # Keep project detection valid after deleting the last module. This
    # working-tree marker is outside the reviewed ref range.
    (sibling / "setup.cfg").write_text("[metadata]\nname = sibling\n", encoding="utf-8")
    scopes = {}
    l0_inputs = {}

    class ScopeMachine(StateMachine):
        def run(self):
            """Execute delegated scope through the real L0 phase."""
            assert self._run_l0_phase() == []
            assert self._state.infra_errors == []
            return Verdict.PASS

    def make_machine(**kwargs):
        label = kwargs["baseline_spec_repr"]
        scopes[label] = kwargs["resolved_review"].source_files

        def capture_l0(_registry, files):
            l0_inputs[label] = list(files)
            return [], []

        return ScopeMachine(**kwargs, l0_runner=capture_l0)

    monkeypatch.setattr("code_forge.machine.StateMachine", make_machine)
    result = run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[{"repo": str(sibling), "ref": "main..feature", "label": "sibling"}],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    expected = {"primary": [primary / "main.py"], "sibling": [sibling / "deleted.py"]}
    assert result == Verdict.PASS
    assert scopes == expected
    assert l0_inputs == {"primary": [primary / "main.py"], "sibling": []}
    assert (primary / "main.py").exists()
    assert not (sibling / "deleted.py").exists()


def test_receipt_naming_primary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-repo receipts (primary AND sibling) are label-prefixed in primary .code-forge/.

    Verifies both label prefixes because run_cross_repo copies ALL per-repo
    receipts into the primary's .code-forge/ directory.  Runs with real
    StateMachine with mocked L1 evidence and StubFalsifier.
    """
    from code_forge.cross_repo import run_cross_repo
    from code_forge.falsify import StubFalsifier
    from code_forge.llm_invoke import Usage
    from code_forge.state import Mode, Verdict

    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )
    from code_forge.receipt_scope import repository_scope

    _, manifest = repository_scope(
        {
            "primary": get_sibling_diff(primary, "main..feature"),
            "sibling": get_sibling_diff(sibling, "main..feature"),
        }
    )
    excerpts = [
        {
            "pass_name": p,
            "file": "%s@%s/%s" % (label, manifest[label], filename),
            "start_line": 1,
            "end_line": 1,
            "content": content,
            "rationale": "witnessed",
        }
        for p in ("qodo", "expert", "adversarial")
        for label, filename, content in (("primary", "main.py", "x = 2"), ("sibling", "lib.py", "y = 2"))
    ]
    monkeypatch.setattr(
        "code_forge.factories.build_l1_provider",
        lambda *a, **kw: lambda: ([], excerpts, Usage(), 0.0),
    )
    monkeypatch.setattr(
        "code_forge.factories.build_falsifier",
        lambda *a, **kw: StubFalsifier(),
    )
    result = run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="real",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    assert result == Verdict.PASS
    # Glob pattern matches run_cross_repo receipt-copy convention:
    #   dst = primary_receipts_dest / ("%s-%s" % (label, r.name))
    # where r.name = "receipt-c{N}p{M}.json" (from write_receipts).
    # This coupling is intentional: the test verifies the naming.
    receipts_dir = primary / ".code-forge"
    primary_receipts = sorted(receipts_dir.glob("primary-receipt-c*.json"))
    sibling_receipts = sorted(receipts_dir.glob("sibling-receipt-c*.json"))
    assert len(primary_receipts) > 0, "no primary-labeled receipts found"
    assert len(sibling_receipts) > 0, "no sibling-labeled receipts found"


def test_invalid_sibling_ref_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bad sibling ref raises BaselineResolutionError (fail-closed).

    Uses two separate repos (unlike the unit-level test_invalid_ref_fail_closed
    which reuses a single repo).  The ref passes character-set validation but
    fails at git resolution, proving the fail-closed path through
    run_cross_repo end-to-end.
    """
    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode

    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )
    with pytest.raises(BaselineResolutionError):
        run_cross_repo(
            primary_path=primary,
            primary_ref="main..feature",
            primary_label="primary",
            siblings=[
                {
                    "repo": str(sibling),
                    "ref": "main..no-such-branch",
                    "label": "bad-sib",
                }
            ],
            gate_config={"test": {"command": ["echo", "ok"]}},
            mode=Mode.LOCAL,
            engine_choice="stub",
            backend=None,
            max_rounds=3,
            max_fix_attempts=1,
            clean_round_threshold=1,
        )


def test_primary_receives_joint_diff_as_l1_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Primary thread gets the joint cross-repo diff for L1 review; siblings do not.

    run_cross_repo builds two ResolvedReview objects for the primary: one
    with the per-repo diff (for L0/coverage) and one with the joint context
    (for L1).  Only the primary calls build_l1_provider; siblings use a no-op
    lambda.  This spy verifies that fork is live and passes the right content.

    Spy replaces code_forge.factories.build_l1_provider before run_cross_repo
    is called.  The function-level import inside run_cross_repo picks up the
    spy at call time, so the closure captures it.
    """
    from code_forge.cross_repo import run_cross_repo
    from code_forge.falsify import StubFalsifier
    from code_forge.llm_invoke import Usage
    from code_forge.state import Mode, Verdict

    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )

    from code_forge.receipt_scope import repository_scope

    _, manifest = repository_scope(
        {
            "primary": get_sibling_diff(primary, "main..feature"),
            "sibling": get_sibling_diff(sibling, "main..feature"),
        }
    )
    excerpts = [
        {
            "pass_name": p,
            "file": "%s@%s/%s" % (label, manifest[label], filename),
            "start_line": 1,
            "end_line": 1,
            "content": content,
            "rationale": "witnessed",
        }
        for p in ("qodo", "expert", "adversarial")
        for label, filename, content in (("primary", "main.py", "x = 2"), ("sibling", "lib.py", "y = 2"))
    ]
    spy_calls = []

    def _spy_build_l1_provider(engine_choice_arg, resolved, **kwargs):
        spy_calls.append(resolved.git_diff)
        return lambda: ([], excerpts, Usage(), 0.0)

    monkeypatch.setattr(
        "code_forge.factories.build_l1_provider",
        _spy_build_l1_provider,
    )
    monkeypatch.setattr(
        "code_forge.factories.build_falsifier",
        lambda *a, **kw: StubFalsifier(),
    )

    result = run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="real",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    assert result == Verdict.PASS
    # build_l1_provider must be called exactly once (primary thread only).
    assert len(spy_calls) == 1, (
        "expected build_l1_provider called once (primary only), got %d calls" % len(spy_calls)
    )
    joint_diff = spy_calls[0]
    assert joint_diff is not None, "l1 diff was None; joint context not passed"
    assert joint_diff.startswith("Cross-repo review:"), (
        "l1 diff does not start with joint-context header"
    )
    assert "## Repo: [primary]" in joint_diff
    assert "## Repo: [sibling]" in joint_diff


def test_sibling_escalated_verdict_triggers_advisory_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sibling with an ESCALATED verdict triggers the advisory warning.

    The warning path checks for FAIL and ESCALATED together.  This test
    covers the ESCALATED branch specifically, which is not exercised by
    the existing FAIL variant.
    """
    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode, Verdict

    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )

    class _PrimaryPassSiblingEscalated:
        """Primary returns PASS; sibling returns ESCALATED.

        Coupled to run_cross_repo._thread_fn (baseline_spec_repr=label).
        """

        def __init__(self, **kwargs):
            label = kwargs.get("baseline_spec_repr")
            assert label is not None, (
                "StateMachine did not receive baseline_spec_repr; "
                "run_cross_repo contract may have changed"
            )
            self._is_primary = label == "primary"

        def run(self):
            return Verdict.PASS if self._is_primary else Verdict.ESCALATED

    monkeypatch.setattr(
        "code_forge.machine.StateMachine",
        _PrimaryPassSiblingEscalated,
    )

    messages = []
    result = run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
        output_fn=messages.append,
    )
    assert result == Verdict.PASS
    assert len(messages) > 0, "expected advisory output but got none"
    assert any("[cross-repo] WARNING" in m and "findings" in m for m in messages)


# ---------------------------------------------------------------------------
# Grouped verdict output (format_cross_repo_output)
# ---------------------------------------------------------------------------


def test_grouped_verdict_output() -> None:
    """Findings appear under their repo's section header in declaration order."""
    from code_forge.cross_repo import format_cross_repo_output

    captured = []
    per_repo_findings = {
        "primary": [{"file": "src/a.py", "line": 1, "description": "bug"}],
        "plugin": [{"file": "src/b.py", "line": 2, "description": "issue"}],
    }
    format_cross_repo_output(
        per_repo_findings,
        ["primary", "plugin"],
        output_fn=captured.append,
    )
    assert captured[0] == "=== [primary] ==="
    assert captured[1] == "[primary] src/a.py:1 -- bug"
    assert captured[2] == "=== [plugin] ==="
    assert captured[3] == "[plugin] src/b.py:2 -- issue"


def test_finding_attribution_no_cross_contamination() -> None:
    """A finding prefixed [plugin] appears only under the plugin section."""
    from code_forge.cross_repo import format_cross_repo_output

    captured = []
    per_repo_findings = {
        "primary": [{"file": "src/a.py", "line": 1, "description": "primary-bug"}],
        "plugin": [{"file": "src/b.py", "line": 2, "description": "plugin-issue"}],
    }
    format_cross_repo_output(
        per_repo_findings,
        ["primary", "plugin"],
        output_fn=captured.append,
    )
    plugin_header_idx = captured.index("=== [plugin] ===")
    primary_section = captured[1:plugin_header_idx]
    plugin_section = captured[plugin_header_idx + 1 :]
    assert not any("[plugin]" in line for line in primary_section), (
        "plugin finding leaked into primary section"
    )
    assert any("[plugin] src/b.py" in line for line in plugin_section)


def test_empty_per_repo_findings_graceful() -> None:
    """Empty findings dict emits headers only, no body lines, no exception."""
    from code_forge.cross_repo import format_cross_repo_output

    captured = []
    format_cross_repo_output(
        {},
        ["primary", "sibling"],
        output_fn=captured.append,
    )
    assert "=== [primary] ===" in captured
    assert "=== [sibling] ===" in captured
    assert len(captured) == 2


def test_cross_repo_coverage_l1_active_primary_sibling_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime primary/sibling coverage matrix: primary+real L1=True, sibling=False, stub=False.

    Ensures that StateMachine receives:
      - primary + real L1: coverage_l1_active=True
      - sibling no-op L1: coverage_l1_active=False
      - explicit stub primary: coverage_l1_active=False
    """
    from code_forge.cross_repo import run_cross_repo
    from code_forge.llm_invoke import Usage
    from code_forge.state import Mode, Verdict

    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )

    captured_kwargs: dict[str, dict] = {}

    class _MockStateMachine:
        def __init__(self, *args, **kwargs):
            label = str(kwargs.get("baseline_spec_repr"))
            captured_kwargs[label] = kwargs
            self._state = type(
                "State",
                (),
                {
                    "verdict": Verdict.PASS,
                    "findings": [],
                    "round_history": [],
                    "infra_errors": [],
                },
            )()

        def run(self):
            return Verdict.PASS

    monkeypatch.setattr("code_forge.machine.StateMachine", _MockStateMachine)
    monkeypatch.setattr(
        "code_forge.factories.build_l1_provider",
        lambda *a, **kw: lambda: ([], [], Usage(), 0.0),
    )
    monkeypatch.setattr(
        "code_forge.factories.build_falsifier",
        lambda *a, **kw: None,
    )

    # 1. Real L1 engine choice: primary=True, sibling=False
    captured_kwargs.clear()
    run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="real",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    assert captured_kwargs["primary"]["coverage_l1_active"] is True, (
        "primary + real L1 must have coverage_l1_active=True"
    )
    assert captured_kwargs["sibling"]["coverage_l1_active"] is False, (
        "sibling no-op must have coverage_l1_active=False"
    )

    # 2. Stub engine choice: primary=False, sibling=False
    captured_kwargs.clear()
    run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    assert captured_kwargs["primary"]["coverage_l1_active"] is False, (
        "explicit stub primary must have coverage_l1_active=False"
    )
    assert captured_kwargs["sibling"]["coverage_l1_active"] is False, (
        "sibling stub must have coverage_l1_active=False"
    )


def test_cross_repo_real_l1_primary_retains_receipt_enforcement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Primary with real L1 and empty evidence must fail receipt acceptance; sibling does not.

    A real primary provider must retain receipt enforcement even with a stub
    falsifier (MCP sampling shape). Empty evidence from a real L1 must fail
    with RECEIPT_INVALID (unwitnessed hunk), whereas sibling with no-op L1
    (coverage_l1_active=False) is exempted from hunk witnessing.
    """
    from code_forge.cross_repo import run_cross_repo
    from code_forge.llm_invoke import Usage
    from code_forge.state import Mode, Verdict

    primary = _make_repo(tmp_path, monkeypatch, "primary")
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="y = 1\n",
        content_v2="y = 2\n",
    )

    # Mock build_l1_provider on primary to return an active provider that returns empty evidence
    monkeypatch.setattr(
        "code_forge.factories.build_l1_provider",
        lambda *a, **kw: lambda: ([], [], Usage(), 0.0),
    )
    # Stub falsifier (MCP sampling shape)
    monkeypatch.setattr(
        "code_forge.factories.build_falsifier",
        lambda *a, **kw: None,
    )

    result = run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="real",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    # Primary fails due to receipt acceptance unwitnessed hunk
    assert result == Verdict.FAIL


def test_cross_repo_unreviewed_file_without_l0_or_l1_fails_with_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without active L1 or matching L0, unreviewed files must fail with COVERAGE diagnostic.

    Demonstrates that unreviewed files cannot falsely pass when L1 is inactive.
    With coverage_exempt_patterns=['*'], this falsely passes.
    On the corrected path, run_cross_repo returns FAIL and reports a COVERAGE diagnostic.
    """
    from code_forge.cross_repo import run_cross_repo
    from code_forge.machine import StateMachine
    from code_forge.state import Mode, Verdict

    primary = _make_repo(
        tmp_path,
        monkeypatch,
        "primary",
        filename="unreviewed.py",
        content_v1="a = 1\n",
        content_v2="a = 2\n",
    )
    sibling = _make_repo(
        tmp_path,
        monkeypatch,
        "sibling",
        filename="lib.py",
        content_v1="b = 1\n",
        content_v2="b = 2\n",
    )

    captured_sm = {}
    orig_init = StateMachine.__init__

    def _spy_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        captured_sm[kwargs.get("baseline_spec_repr")] = self

    monkeypatch.setattr(StateMachine, "__init__", _spy_init)

    messages = []
    result = run_cross_repo(
        primary_path=primary,
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[
            {
                "repo": str(sibling),
                "ref": "main..feature",
                "label": "sibling",
            }
        ],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
        output_fn=messages.append,
    )
    assert result == Verdict.FAIL
    assert any("primary returned PENDING (HOLD)" in m for m in messages)
    primary_sm = captured_sm["primary"]
    coverage_findings = [f for f in primary_sm._state.findings if f.source == "COVERAGE"]
    assert len(coverage_findings) > 0, "Expected COVERAGE finding on unreviewed primary file"
    assert any("no review layer examined this file" in f.description for f in coverage_findings)


@pytest.mark.parametrize("snapshot", ["staged", "committed"])
def test_derive_source_files_preserves_removed_symlink_identity(tmp_path, snapshot):
    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgSign=false",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-C",
                str(tmp_path),
                *args,
            ],
            text=True,
            timeout=10,
        )

    git("init", "-q", "-b", "main")
    (tmp_path / "live.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "alias.py").symlink_to("live.py")
    git("add", "--all")
    git("commit", "-q", "-m", "base")
    git("rm", "--cached", "alias.py")
    (tmp_path / "live.py").write_text("value = 2\n", encoding="utf-8")
    git("add", "live.py")
    refs = ["--cached"]
    if snapshot == "committed":
        git("commit", "-q", "-m", "remove alias")
        refs = ["HEAD^", "HEAD"]
    diff = git("diff", *refs)
    files = derive_source_files(tmp_path, diff)
    assert files == [tmp_path / "alias.py", tmp_path / "live.py"]
    assert (tmp_path / "alias.py").is_symlink()


def test_delegated_retained_alias_keeps_semantic_identity_and_live_l0(tmp_path, monkeypatch):
    from code_forge.cross_repo import run_cross_repo
    from code_forge.disposition import Disposition
    from code_forge.machine import StateMachine
    from code_forge.state import Mode, StateFinding, Verdict

    repos = {}
    for label in ["primary", "sibling"]:
        repo = tmp_path / label
        repo.mkdir()
        repos[label] = repo

        def git(*args, repo=repo):
            return subprocess.check_output(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "commit.gpgSign=false",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "-C",
                    str(repo),
                    *args,
                ],
                text=True,
                timeout=10,
            )

        git("init", "-q", "-b", "main")
        (repo / "live.py").write_text("value = 1\n", encoding="utf-8")
        (repo / "alias.py").symlink_to("live.py")
        git("add", "--all")
        git("commit", "-q", "-m", "base")
        git("checkout", "-q", "-b", "feature")
        git("rm", "--cached", "alias.py")
        (repo / "live.py").write_text("value = 2\n", encoding="utf-8")
        git("add", "live.py")
        git("commit", "-q", "-m", "change")
    observed = {}

    class ScopeMachine(StateMachine):
        def run(self):
            label = self.baseline_spec_repr
            live = repos[label] / "live.py"
            findings = self._run_l0_phase()
            observed[label] = {
                "semantic": self._source_files(),
                "executable": self._executable_source_files(),
                "root": self._source_root(),
                "state_root": self.cwd,
                "findings": [f.file for f in findings],
                "preexisting": self._preexisting_buf,
            }
            assert self._state.infra_errors == []
            assert [f.file for f in findings] == [str(live)]
            return Verdict.PASS

    def make_machine(**kwargs):
        live = repos[kwargs["baseline_spec_repr"]] / "live.py"

        def l0(_registry, files):
            assert files == [live]
            return [
                StateFinding(
                    id="live",
                    fingerprint="live",
                    source="L0",
                    disposition=Disposition.CONFIRMED,
                    file=str(live),
                    line_range=[1, 1],
                    description="live control",
                )
            ], []

        return ScopeMachine(**kwargs, l0_runner=l0)

    monkeypatch.setattr("code_forge.machine.StateMachine", make_machine)
    result = run_cross_repo(
        primary_path=repos["primary"],
        primary_ref="main..feature",
        primary_label="primary",
        siblings=[{"repo": str(repos["sibling"]), "ref": "main..feature", "label": "sibling"}],
        gate_config={"test": {"command": ["echo", "ok"]}},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=3,
        max_fix_attempts=1,
        clean_round_threshold=1,
    )
    assert result == Verdict.PASS
    for label, repo in repos.items():
        assert observed[label]["semantic"] == [repo / "alias.py", repo / "live.py"]
        assert observed[label]["executable"] == [repo / "live.py"]
        assert observed[label]["root"] == repo
        assert observed[label]["state_root"] != repo
        assert not observed[label]["state_root"].exists()
        assert observed[label]["preexisting"] == []
        assert (repo / "alias.py").is_symlink()


@pytest.mark.parametrize("locked", ["primary", "sibling"])
def test_cross_repo_live_source_lock_blocks_diff_capture(tmp_path, monkeypatch, locked):
    from code_forge.cross_repo import run_cross_repo
    from code_forge.lock import ForgeLock, ForgeLockBusy
    from code_forge.state import Mode

    primary = tmp_path / "primary"
    sibling = primary / "sibling"
    sibling.mkdir(parents=True)
    (primary / "main.py").write_text("pass\n")
    (sibling / "main.py").write_text("pass\n")
    lock_path = {"primary": primary, "sibling": sibling}[locked] / ".code-forge/code-forge.lock"
    captured = []

    def capture(*args):
        captured.append(args)
        raise AssertionError("diff capture ran despite an owned live source lock")

    monkeypatch.setattr("code_forge.cross_repo.get_sibling_diff", capture)
    with ForgeLock(lock_path):
        identity = lock_path.read_bytes()
        with pytest.raises(ForgeLockBusy) as busy:
            run_cross_repo(
                primary_path=primary,
                primary_ref="HEAD..INDEX",
                primary_label="primary",
                siblings=[{"repo": str(sibling), "ref": "HEAD..INDEX", "label": "sibling"}],
                gate_config={},
                mode=Mode.LOCAL,
                engine_choice="stub",
                backend=None,
                max_rounds=1,
                max_fix_attempts=1,
                clean_round_threshold=1,
            )
        assert busy.value.path == lock_path
        assert lock_path.read_bytes() == identity
        assert not captured
    assert not lock_path.exists()
    assert not (primary / ".code-forge/code-forge.lock").exists()
    assert not (sibling / ".code-forge/code-forge.lock").exists()


@pytest.mark.parametrize("arriving_signal", ["int", "term"])
def test_deferred_signals_replay_queue_before_restoring_raising_handlers(monkeypatch, arriving_signal):
    import json
    import signal

    from code_forge.cross_repo import _defer_worker_signals

    signals = (signal.SIGINT, signal.SIGTERM)
    arriving = signal.SIGINT if arriving_signal == "int" else signal.SIGTERM
    previous = {signum: signal.getsignal(signum) for signum in signals}
    native_signal = signal.signal
    pid = os.getpid()
    process = Path("/proc/self/stat").read_text()
    start = process[process.rfind(") ") + 2 :].split()[19]
    calls = []
    deliveries = []
    cleanup_complete = False
    final_delivery = False

    def callback(signum, frame):
        assert cleanup_complete
        calls.append(signum)
        raise KeyboardInterrupt("owned cancellation delivery")

    def deliver(signum):
        deliveries.append({"pid": pid, "start": start, "signal": int(signum)})
        os.kill(pid, signum)

    def restore_and_cancel(signum, handler):
        nonlocal final_delivery
        result = native_signal(signum, handler)
        if signum == signal.SIGINT and handler is callback and not final_delivery:
            final_delivery = True
            deliver(arriving)
        return result

    try:
        for signum in signals:
            native_signal(signum, callback)
        monkeypatch.setattr(signal, "signal", restore_and_cancel)
        with pytest.raises(KeyboardInterrupt) as cancelled:
            with _defer_worker_signals():
                for signum in signals:
                    deliver(signum)
                assert not calls
                cleanup_complete = True
        restored = [signal.getsignal(signum) is callback for signum in signals]
        print(
            json.dumps(
                {"owned_native_signals": deliveries, "callbacks": calls, "handlers_restored": restored}
            )
        )
        assert calls == [signal.SIGINT, signal.SIGTERM, arriving]
        assert all(restored)
        assert len(cancelled.value.__notes__) == 2
    finally:
        for signum, handler in previous.items():
            native_signal(signum, handler)


@pytest.mark.parametrize("nested", [False, True])
def test_recovery_parent_selection_excludes_every_participating_root(tmp_path, nested):
    from code_forge.cross_repo import _recovery_parents

    primary = (tmp_path / "primary").resolve()
    sibling = primary / "sibling" if nested else (tmp_path / "sibling").resolve()
    inner = sibling / "inner"
    roots = {primary, sibling, inner}
    parents = _recovery_parents(roots)
    assert parents == {root: tmp_path for root in roots}
    assert all(not parent.is_relative_to(root) for parent in parents.values() for root in roots)


def test_recovery_parent_selection_refuses_impossible_filesystem_root():
    from code_forge.cross_repo import _recovery_parents

    with pytest.raises(ValueError, match="outside participating source roots"):
        _recovery_parents({Path("/")})


@pytest.mark.parametrize("identity", ["label", "path"])
def test_cross_repo_refuses_ambiguous_repository_identity(tmp_path, monkeypatch, identity):
    from unittest.mock import Mock

    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode, Verdict

    primary = tmp_path / "app"
    sibling = primary / "sibling"
    sibling.mkdir(parents=True)
    for root in (primary, sibling):
        (root / "main.py").write_text("pass\n")
    sibling_path = primary if identity == "path" else sibling
    sibling_label = "app" if identity == "label" else "sibling"
    machine = Mock()
    machine.return_value.run.return_value = Verdict.PASS

    monkeypatch.setattr("code_forge.cross_repo.get_sibling_diff", lambda *args: "")
    monkeypatch.setattr("code_forge.machine.StateMachine", machine)
    with pytest.raises(ValueError, match="ambiguous reviewed repository identity"):
        run_cross_repo(
            primary_path=primary,
            primary_ref="HEAD..INDEX",
            primary_label="app",
            siblings=[{"repo": str(sibling_path), "ref": "HEAD..INDEX", "label": sibling_label}],
            gate_config={},
            mode=Mode.LOCAL,
            engine_choice="stub",
            backend=None,
            max_rounds=1,
            max_fix_attempts=1,
            clean_round_threshold=1,
            output_fn=lambda *args: None,
        )
    assert not machine.called
    assert all(not (root / ".code-forge/code-forge.lock").exists() for root in (primary, sibling))


def test_cross_repo_contract_and_qualified_findings_keep_repository_identity(tmp_path, monkeypatch):
    from code_forge.cross_repo import run_cross_repo
    from code_forge.receipt_scope import repository_scope
    from code_forge.state import Mode, Verdict

    primary = tmp_path / "app"
    sibling = primary / "sibling"
    sibling.mkdir(parents=True)
    for root in (primary, sibling):
        (root / "main.py").write_text("pass\n")
    contracts = primary / ".code-forge/contracts.yaml"
    contracts.parent.mkdir()
    contracts.write_text("contracts: []\n")
    backend = object()
    loaded = []
    provider_specs = []
    grouped = []
    _, manifest = repository_scope({"app": "", "sibling": ""})
    sibling_finding = {
        "file": "sibling@%s/main.py" % manifest["sibling"],
        "line": 1,
        "description": "sibling evidence from the primary receipt",
    }

    def load(path, root, **kwargs):
        assert (root / ".code-forge/code-forge.lock").read_text().strip() == str(os.getpid())
        loaded.append((path, root, kwargs["backend"]))
        return "BOUND CONTRACT"

    def provider(*args, **kwargs):
        provider_specs.append(kwargs["contract_spec"])
        return lambda: None

    def per_cwd(label, **kwargs):
        cwd = tmp_path / (label + "-state")
        (cwd / ".code-forge/receipts").mkdir(parents=True)
        return cwd

    class PassMachine:
        def __init__(self, **kwargs):
            self.root = kwargs["source_root"]

        def run(self):
            assert (self.root / ".code-forge/code-forge.lock").read_text().strip() == str(os.getpid())
            return Verdict.PASS

    def receipts(path):
        return [{"findings": [sibling_finding]}] if path.parent.parent.name == "app-state" else []

    def output(findings, labels, output_fn):
        grouped.append((findings, labels))

    monkeypatch.setattr("code_forge.cross_repo.get_sibling_diff", lambda *args: "")
    monkeypatch.setattr("code_forge.cross_repo.make_per_repo_cwd", per_cwd)
    monkeypatch.setattr("code_forge.contract_loader.load_contract_digest", load)
    monkeypatch.setattr("code_forge.factories.build_l1_provider", provider)
    monkeypatch.setattr("code_forge.machine.StateMachine", PassMachine)
    monkeypatch.setattr("code_forge.cross_repo._load_receipts", receipts)
    monkeypatch.setattr("code_forge.cross_repo.format_cross_repo_output", output)
    result = run_cross_repo(
        primary_path=primary,
        primary_ref="HEAD..INDEX",
        primary_label="app",
        siblings=[{"repo": str(sibling), "ref": "HEAD..INDEX", "label": "sibling"}],
        gate_config={},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=backend,
        max_rounds=1,
        max_fix_attempts=1,
        clean_round_threshold=1,
        output_fn=lambda *args: None,
    )
    assert result == Verdict.PASS
    assert loaded == [(contracts, primary, backend)]
    assert provider_specs == ["BOUND CONTRACT"]
    assert grouped == [({"app": [], "sibling": [sibling_finding]}, ["app", "sibling"])]
    assert all(not (root / ".code-forge/code-forge.lock").exists() for root in (primary, sibling))


def test_cross_repo_source_locks_cover_capture_threads_and_receipts(tmp_path, monkeypatch):
    from code_forge.cross_repo import run_cross_repo
    from code_forge.lock import ForgeLock
    from code_forge.state import Mode, Verdict

    primary = tmp_path / "primary"
    sibling = primary / "sibling"
    sibling.mkdir(parents=True)
    (primary / "main.py").write_text("pass\n")
    (sibling / "main.py").write_text("pass\n")
    roots = [primary.resolve(), sibling.resolve()]
    acquired = []
    checkpoints = []
    native_enter = ForgeLock.__enter__

    def enter(lock):
        result = native_enter(lock)
        acquired.append(lock.path.parent.parent)
        return result

    def check(phase):
        assert all(
            (root / ".code-forge/code-forge.lock").read_text().strip() == str(os.getpid())
            for root in roots
        )
        checkpoints.append(phase)

    def capture(*args):
        check("capture")
        return ""

    class PassMachine:
        def __init__(self, **kwargs):
            assert kwargs["source_root"] in roots

        def run(self):
            check("machine")
            return Verdict.PASS

    def load(*args):
        check("receipts")
        return []

    def output(*args):
        check("output")

    def per_cwd(label, **kwargs):
        cwd = tmp_path / (label + "-state")
        (cwd / ".code-forge/receipts").mkdir(parents=True)
        return cwd

    monkeypatch.setattr(ForgeLock, "__enter__", enter)
    monkeypatch.setattr("code_forge.cross_repo.get_sibling_diff", capture)
    monkeypatch.setattr("code_forge.cross_repo.make_per_repo_cwd", per_cwd)
    monkeypatch.setattr("code_forge.cross_repo._load_receipts", load)
    monkeypatch.setattr("code_forge.machine.StateMachine", PassMachine)
    verdict = run_cross_repo(
        primary_path=primary / ".",
        primary_ref="HEAD..INDEX",
        primary_label="primary",
        siblings=[{"repo": str(sibling), "ref": "HEAD..INDEX", "label": "sibling"}],
        gate_config={},
        mode=Mode.LOCAL,
        engine_choice="stub",
        backend=None,
        max_rounds=1,
        max_fix_attempts=1,
        clean_round_threshold=1,
        output_fn=output,
    )
    assert verdict == Verdict.PASS
    assert acquired == sorted(roots, key=str)
    assert (
        checkpoints.count("capture")
        == checkpoints.count("machine")
        == checkpoints.count("receipts")
        == 2
    )
    assert "output" in checkpoints
    assert all(not (root / ".code-forge/code-forge.lock").exists() for root in roots)


def test_cross_repo_partial_start_joins_owned_workers_before_unlock(tmp_path, monkeypatch):
    import threading

    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode, Verdict

    primary = tmp_path / "primary"
    sibling = primary / "sibling"
    sibling.mkdir(parents=True)
    for root in (primary, sibling):
        (root / "main.py").write_text("pass\n")
    release = threading.Event()
    joined = []
    workers = []
    native_start = threading.Thread.start
    native_join = threading.Thread.join

    class PassMachine:
        def __init__(self, **kwargs):
            pass

        def run(self):
            assert release.wait(2)
            assert (primary / ".code-forge/code-forge.lock").is_file()
            assert (sibling / ".code-forge/code-forge.lock").is_file()
            return Verdict.PASS

    def start(thread):
        if workers:
            release.set()
            raise RuntimeError("second owned worker could not start")
        native_start(thread)
        workers.append(thread)

    def join(thread):
        assert (primary / ".code-forge/code-forge.lock").is_file()
        assert (sibling / ".code-forge/code-forge.lock").is_file()
        native_join(thread)
        joined.append(thread)

    monkeypatch.setattr("code_forge.cross_repo.get_sibling_diff", lambda *args: "")
    monkeypatch.setattr("code_forge.machine.StateMachine", PassMachine)
    monkeypatch.setattr(threading.Thread, "start", start)
    monkeypatch.setattr(threading.Thread, "join", join)
    with pytest.raises(RuntimeError, match="second owned worker"):
        run_cross_repo(
            primary_path=primary,
            primary_ref="HEAD..INDEX",
            primary_label="primary",
            siblings=[{"repo": str(sibling), "ref": "HEAD..INDEX", "label": "sibling"}],
            gate_config={},
            mode=Mode.LOCAL,
            engine_choice="stub",
            backend=None,
            max_rounds=1,
            max_fix_attempts=1,
            clean_round_threshold=1,
        )
    assert joined == workers and len(workers) == 1
    assert not workers[0].is_alive()
    assert all(not (root / ".code-forge/code-forge.lock").exists() for root in (primary, sibling))


@pytest.mark.parametrize("previous", ["ignored", "callable", "default"])
def test_deferred_worker_signals_preserve_each_previous_handler(tmp_path, previous):
    import signal

    from code_forge.cross_repo import _defer_worker_signals

    signals = (signal.SIGINT, signal.SIGTERM)
    original = {signum: signal.getsignal(signum) for signum in signals}
    calls = []
    cleanup = False

    def callback(signum, frame):
        assert cleanup
        calls.append((signum, frame))
        raise KeyboardInterrupt("queued owned cancellation")

    handler = {"ignored": signal.SIG_IGN, "callable": callback, "default": signal.SIG_DFL}[previous]
    try:
        for signum in signals:
            signal.signal(signum, handler)
        if previous == "ignored":
            with _defer_worker_signals():
                for signum in signals:
                    signal.getsignal(signum)(signum, None)
                cleanup = True
        else:
            with pytest.raises(KeyboardInterrupt) as cancelled:
                with _defer_worker_signals():
                    for signum in signals:
                        signal.getsignal(signum)(signum, None)
                    assert not calls
                    cleanup = True
            assert len(cancelled.value.__notes__) == 1
        if previous == "callable":
            assert calls == [(signal.SIGINT, None), (signal.SIGTERM, None)]
        assert all(signal.getsignal(signum) == handler for signum in signals)
    finally:
        for signum, old in original.items():
            signal.signal(signum, old)


def test_deferred_worker_signals_leave_nonmain_handlers_unchanged():
    import signal
    import threading

    from code_forge.cross_repo import _defer_worker_signals

    before = [signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)]
    observed = []

    def worker():
        with _defer_worker_signals():
            observed.append([signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)])

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert observed == [before]
    assert [signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)] == before


def test_cross_repo_waits_for_completion_even_if_join_returns_early(tmp_path, monkeypatch):
    import threading

    from code_forge.cross_repo import run_cross_repo
    from code_forge.state import Mode, Verdict

    primary = tmp_path / "primary"
    primary.mkdir()
    (primary / "main.py").write_text("pass\n")
    markers = []
    native_event = threading.Event
    native_join = threading.Thread.join
    workers = []
    release = native_event()

    class Completion(native_event):
        def __init__(self):
            super().__init__()
            markers.append(self)

        def wait(self, timeout=None):
            if self is markers[0]:
                release.set()
            result = super().wait(2)
            assert result, "owned worker completion marker was not published"
            return result

    class PassMachine:
        def __init__(self, **kwargs):
            pass

        def run(self):
            assert release.wait(2)
            assert (primary / ".code-forge/code-forge.lock").is_file()
            return Verdict.PASS

    def inaccurate_join(thread):
        workers.append(thread)
        assert markers[0].is_set()

    monkeypatch.setattr(threading, "Event", Completion)
    monkeypatch.setattr(threading.Thread, "join", inaccurate_join)
    monkeypatch.setattr("code_forge.cross_repo.get_sibling_diff", lambda *args: "")
    monkeypatch.setattr("code_forge.machine.StateMachine", PassMachine)
    try:
        verdict = run_cross_repo(
            primary_path=primary,
            primary_ref="HEAD..INDEX",
            primary_label="primary",
            siblings=[],
            gate_config={},
            mode=Mode.LOCAL,
            engine_choice="stub",
            backend=None,
            max_rounds=1,
            max_fix_attempts=1,
            clean_round_threshold=1,
            output_fn=lambda *args: None,
        )
    finally:
        release.set()
        for worker in workers:
            native_join(worker)
    assert verdict == Verdict.PASS
    assert markers[0].is_set() and len(workers) == 1
    assert not workers[0].is_alive()
    assert not (primary / ".code-forge/code-forge.lock").exists()
