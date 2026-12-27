# SPDX-License-Identifier: Apache-2.0
"""Shared Git helpers ignore inherited repository-selection environment."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from code_forge import git
from tests._git_env import REPOSITORY_ENV, clean_git_env


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=clean_git_env(),
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return result.stdout.strip()


def _init_repo(path: Path, author: str, content: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "--template=")
    _git(path, "config", "user.name", author)
    _git(path, "config", "user.email", f"{author.lower()}@example.invalid")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "base.py").write_text(content, encoding="utf-8")
    _git(path, "add", "base.py")
    _git(path, "commit", "-q", "-m", "base")


def _two_repos(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    for name in REPOSITORY_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    candidate = tmp_path / "candidate"
    _init_repo(candidate, "Fixture", "x = 1\n")
    (candidate / "base.py").write_text("x = 2\n", encoding="utf-8")
    _git(candidate, "add", "base.py")
    _git(candidate, "commit", "-q", "-m", "second")
    (candidate / "base.py").write_text("x = 3\n", encoding="utf-8")
    _git(candidate, "add", "base.py")
    (candidate / "base.py").write_text("x = 4\n", encoding="utf-8")

    foreign = tmp_path / "foreign"
    _init_repo(foreign, "Other", "y = 1\n")
    (foreign / "foreign.py").write_text("z = 9\n", encoding="utf-8")
    _git(foreign, "add", "foreign.py")
    _git(foreign, "commit", "-q", "-m", "foreign")

    monkeypatch.setenv("GIT_DIR", str(foreign / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(foreign))
    return candidate, foreign


def test_tree_of_and_resolve_git_ref_ignore_foreign_repository_env(tmp_path, monkeypatch):
    candidate, foreign = _two_repos(tmp_path, monkeypatch)
    expected_head = _git(candidate, "rev-parse", "HEAD")
    expected_tree = _git(candidate, "rev-parse", "HEAD^{tree}")
    assert expected_head != _git(foreign, "rev-parse", "HEAD")
    assert expected_tree != _git(foreign, "rev-parse", "HEAD^{tree}")

    assert git.resolve_git_ref("HEAD", candidate) == expected_head
    assert git.tree_of("HEAD", candidate) == expected_tree


def test_git_diff_and_cached_diff_ignore_foreign_repository_env(tmp_path, monkeypatch):
    candidate, _ = _two_repos(tmp_path, monkeypatch)

    committed = git.git_diff("HEAD~1", "HEAD", [Path("base.py")], candidate)
    assert "+x = 2" in committed
    assert "foreign.py" not in committed

    staged = git.cached_diff("HEAD", [Path("base.py")], candidate)
    assert "+x = 3" in staged
    assert "foreign.py" not in staged


def test_working_tree_and_run_git_diff_ignore_foreign_repository_env(tmp_path, monkeypatch):
    candidate, _ = _two_repos(tmp_path, monkeypatch)
    monkeypatch.chdir(candidate)

    working = git.working_tree_diff("HEAD", [Path("base.py")], candidate)
    assert "+x = 4" in working
    assert "foreign.py" not in working

    raw = git.run_git_diff("HEAD")
    assert "+x = 4" in raw
    assert "foreign.py" not in raw


def test_is_git_repo_ignores_foreign_repository_env(tmp_path, monkeypatch):
    _, _ = _two_repos(tmp_path, monkeypatch)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert git.is_git_repo(plain) is False


def test_blob_blame_and_repository_root_ignore_foreign_repository_env(tmp_path, monkeypatch):
    candidate, _ = _two_repos(tmp_path, monkeypatch)
    oid = _git(candidate, "rev-parse", "HEAD~1:base.py")
    assert git.read_diff_blob(oid, candidate) == "x = 1\n"

    blame = git.git_blame("base.py", candidate)
    assert blame and blame[1]["author"]

    subdir = candidate / "sub"
    subdir.mkdir()
    assert git.repository_root(subdir) == candidate.resolve()


def test_git_subprocess_env_drops_external_diff_but_keeps_config(monkeypatch):
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "/bin/false")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "test")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'user.name=test'")
    monkeypatch.setenv("GIT_INDEX_FILE", "/tmp/custom-index")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    plain = git._git_subprocess_env()
    assert "GIT_EXTERNAL_DIFF" not in plain
    assert "GIT_INDEX_FILE" not in plain
    assert plain["GIT_CONFIG_GLOBAL"] == os.devnull
    assert plain["GIT_CONFIG_NOSYSTEM"] == "1"
    assert plain["GIT_CONFIG_COUNT"] == "1"
    assert plain["GIT_CONFIG_KEY_0"] == "user.name"
    assert plain["GIT_CONFIG_VALUE_0"] == "test"
    assert plain["GIT_CONFIG_PARAMETERS"] == "'user.name=test'"

    keep_index = git._git_subprocess_env(keep_index=True)
    assert keep_index["GIT_INDEX_FILE"] == "/tmp/custom-index"
    assert "GIT_EXTERNAL_DIFF" not in keep_index


def test_index_preserving_helpers_use_custom_index_file(tmp_path, monkeypatch):
    import shutil

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    custom_index = tmp_path / "custom.index"
    shutil.copyfile(candidate / ".git" / "index", custom_index)

    env = clean_git_env()
    env["GIT_INDEX_FILE"] = str(custom_index)
    (candidate / "base.py").write_text("x = 5\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "base.py"],
        cwd=candidate,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )

    monkeypatch.setenv("GIT_INDEX_FILE", str(custom_index))
    staged = git.cached_diff("HEAD", [Path("base.py")], candidate)
    assert "+x = 5" in staged
    assert "+x = 3" not in staged
    assert "+x = 5" in git.working_tree_diff("HEAD", [Path("base.py")], candidate)
    assert git.is_git_repo(candidate) is True


def test_gate_check_git_out_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge import gate_check

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    result = gate_check._git_out(candidate, "rev-parse", "--git-dir")
    assert result.returncode == 0
    assert result.stdout.strip() == ".git"


def test_baseline_list_tree_paths_preserves_custom_index(tmp_path, monkeypatch):
    import shutil

    from code_forge.baseline import _list_tree_paths

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    custom_index = tmp_path / "custom.index"
    shutil.copyfile(candidate / ".git" / "index", custom_index)
    env = clean_git_env()
    env["GIT_INDEX_FILE"] = str(custom_index)
    (candidate / "extra.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "extra.py"],
        cwd=candidate,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    monkeypatch.setenv("GIT_INDEX_FILE", str(custom_index))
    assert "extra.py" in _list_tree_paths(candidate, ["ls-files", "--full-name", "-z"])


def test_machine_tree_entry_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.machine import _tree_entry

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    entry = _tree_entry(candidate, "HEAD", "base.py")
    assert entry is not None
    assert b"x = 2" in entry[1]


def test_machine_tree_has_path_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.machine import _tree_has_path

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    assert _tree_has_path(candidate, "HEAD", "base.py") is True
    assert _tree_has_path(candidate, "HEAD", "foreign.py") is False


def test_gate_check_git_out_preserves_custom_index(tmp_path, monkeypatch):
    import shutil

    from code_forge import gate_check

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    custom_index = tmp_path / "custom.index"
    shutil.copyfile(candidate / ".git" / "index", custom_index)
    env = clean_git_env()
    env["GIT_INDEX_FILE"] = str(custom_index)
    (candidate / "extra.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "extra.py"],
        cwd=candidate,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    monkeypatch.setenv("GIT_INDEX_FILE", str(custom_index))
    result = gate_check._git_out(candidate, "ls-files", "--full-name")
    assert result.returncode == 0
    assert "extra.py" in result.stdout.splitlines()
