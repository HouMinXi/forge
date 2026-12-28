# SPDX-License-Identifier: Apache-2.0
"""Shared Git helpers ignore inherited repository-selection environment."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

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

    plain = git.git_subprocess_env()
    assert "GIT_EXTERNAL_DIFF" not in plain
    assert "GIT_INDEX_FILE" not in plain
    assert plain["GIT_CONFIG_GLOBAL"] == os.devnull
    assert plain["GIT_CONFIG_NOSYSTEM"] == "1"
    assert plain["GIT_CONFIG_COUNT"] == "1"
    assert plain["GIT_CONFIG_KEY_0"] == "user.name"
    assert plain["GIT_CONFIG_VALUE_0"] == "test"
    assert plain["GIT_CONFIG_PARAMETERS"] == "'user.name=test'"

    keep_index = git.git_subprocess_env(keep_index=True)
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


def test_run_gate_check_staged_diff_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from io import StringIO

    import yaml

    from code_forge.exit_codes import EXIT_FAIL
    from code_forge.gate_check import run_gate_check

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    (candidate / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(candidate, "add", "a.py")
    gate_dir = candidate / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_text(
        yaml.dump(
            {
                "test": {
                    "command": ["python3", "-c", "raise SystemExit(1)"],
                    "source_patterns": ["*.py"],
                }
            }
        ),
        encoding="utf-8",
    )
    stderr = StringIO()
    result = run_gate_check(args=None, env={}, cwd=candidate, stdout=StringIO(), stderr=stderr)
    assert result == EXIT_FAIL
    assert "no source files staged" not in stderr.getvalue()
    assert "git diff --cached failed" not in stderr.getvalue()


def test_untracked_gate_path_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from code_forge.machine import StateMachine
    from code_forge.state import Mode

    candidate, foreign = _two_repos(tmp_path, monkeypatch)
    foreign_gate = foreign / ".code-forge" / "gate.yaml"
    foreign_gate.parent.mkdir()
    foreign_gate.write_text("test:\n  command: [pytest]\n", encoding="utf-8")
    _git(foreign, "add", ".code-forge/gate.yaml")
    _git(foreign, "commit", "-q", "-m", "foreign gate")
    candidate_gate = candidate / ".code-forge" / "gate.yaml"
    candidate_gate.parent.mkdir()
    candidate_gate.write_text("test:\n  command: [pytest]\n", encoding="utf-8")

    machine = object.__new__(StateMachine)
    machine.mode = Mode.LOCAL
    machine._test_config_root = lambda: candidate
    machine._source_root = lambda: candidate
    machine.resolved_review = SimpleNamespace(base_sha=None)
    assert machine._untracked_gate_path() == candidate_gate


def test_baseline_list_tree_paths_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.baseline import _list_tree_paths

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    paths = _list_tree_paths(
        candidate,
        ["ls-tree", "-r", "--name-only", "--full-name", "-z", "HEAD"],
    )
    assert paths == {"base.py"}


def test_baseline_pack_files_ignore_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.gate_check import _baseline_pack_files

    candidate, foreign = _two_repos(tmp_path, monkeypatch)
    for root, text in ((candidate, "candidate"), (foreign, "foreign")):
        pack = root / ".code-forge" / "packs" / "demo"
        pack.mkdir(parents=True)
        (pack / "meta.yaml").write_text(f"name: {text}\n", encoding="utf-8")
        (pack / "rules.yaml").write_text(f"rules: {text}\n", encoding="utf-8")
        _git(root, "add", ".code-forge/packs/demo")
        _git(root, "commit", "-q", "-m", f"{text} pack")
    head = _git(candidate, "rev-parse", "HEAD")
    files = _baseline_pack_files(candidate, head, "demo")
    assert files == {
        "meta.yaml": b"name: candidate\n",
        "rules.yaml": b"rules: candidate\n",
    }


def test_machine_get_commit_message_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.machine import StateMachine

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    machine = object.__new__(StateMachine)
    machine._source_root = lambda: candidate
    message = machine._get_commit_message()
    assert "second" in message
    assert "foreign" not in message


def test_mutation_guards_ignore_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.mutation import _guard_diff, _guard_head

    candidate, foreign = _two_repos(tmp_path, monkeypatch)
    head = _guard_head(candidate)
    assert head == _git(candidate, "rev-parse", "HEAD")
    assert head != _git(foreign, "rev-parse", "HEAD")
    diff = _guard_diff(candidate, head, (), "TRACKED_WORKING")
    assert "base.py" in diff
    assert "foreign.py" not in diff


def test_fixval_is_tracked_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.fixval import _is_tracked

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    assert _is_tracked(str(candidate), "base.py") is True
    assert _is_tracked(str(candidate), "foreign.py") is False


def test_mutation_check_working_diff_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from code_forge import cli, mutation

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    captured = {}

    def fake_run_mutation(**kwargs):
        captured.update(kwargs)
        return [], []

    monkeypatch.setattr(mutation, "run_mutation", fake_run_mutation)
    args = SimpleNamespace(diff=None, paths=None, timeout=None)
    assert cli._run_mutation_check(args, candidate) == 0
    assert "base.py" in captured["diff_files"]
    assert "foreign.py" not in captured["diff_files"]


def test_run_git_diff_ignores_textconv_driver(tmp_path, monkeypatch):
    candidate, _ = _two_repos(tmp_path, monkeypatch)
    monkeypatch.chdir(candidate)
    marker = tmp_path / "textconv-ran"
    script = tmp_path / "textconv.sh"
    script.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat "$1"\n', encoding="utf-8")
    script.chmod(0o755)
    (candidate / ".gitattributes").write_text("base.py diff=evil\n", encoding="utf-8")
    _git(candidate, "config", "diff.evil.textconv", str(script))
    raw = git.run_git_diff("HEAD")
    assert "base.py" in raw
    assert not marker.exists()


def test_run_gate_check_staged_diff_passes_no_ext_diff_options(tmp_path, monkeypatch):
    from io import StringIO

    import yaml

    from code_forge import gate_check
    from code_forge.exit_codes import EXIT_FAIL
    from code_forge.gate_check import run_gate_check

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    (candidate / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(candidate, "add", "a.py")
    gate_dir = candidate / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_text(
        yaml.dump(
            {
                "test": {
                    "command": ["python3", "-c", "raise SystemExit(1)"],
                    "source_patterns": ["*.py"],
                }
            }
        ),
        encoding="utf-8",
    )
    calls = []
    original = gate_check.subprocess.run

    def recording(argv, **kwargs):
        if isinstance(argv, list) and argv[:2] == ["git", "diff"] and "--cached" in argv:
            calls.append(list(argv))
        return original(argv, **kwargs)

    monkeypatch.setattr(gate_check.subprocess, "run", recording)
    stderr = StringIO()
    result = run_gate_check(args=None, env={}, cwd=candidate, stdout=StringIO(), stderr=stderr)
    assert result == EXIT_FAIL
    assert "no source files staged" not in stderr.getvalue()
    assert calls
    assert "--no-ext-diff" in calls[0]
    assert "--no-textconv" in calls[0]


@pytest.mark.parametrize("extra", [["--"], ["--ext-diff"], ["--textconv"], ["base.py"], ["-"]])
def test_run_git_diff_rejects_unsafe_extra_args(extra):
    with pytest.raises(ValueError, match="unsupported git diff extra_args"):
        git.run_git_diff("HEAD", extra)


def test_run_git_diff_ignores_external_diff_driver(tmp_path, monkeypatch):
    candidate, _ = _two_repos(tmp_path, monkeypatch)
    monkeypatch.chdir(candidate)
    marker = tmp_path / "external-diff-ran"
    script = tmp_path / "external-diff.sh"
    script.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 0\n', encoding="utf-8")
    script.chmod(0o755)
    _git(candidate, "config", "diff.external", str(script))
    raw = git.run_git_diff("HEAD")
    assert "base.py" in raw
    assert not marker.exists()


def test_cli_git_head_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge import cli

    candidate, foreign = _two_repos(tmp_path, monkeypatch)
    assert cli._git_head(candidate) == _git(candidate, "rev-parse", "HEAD")
    assert cli._git_head(candidate) != _git(foreign, "rev-parse", "HEAD")


def test_install_hooks_git_queries_ignore_foreign_repository_env(tmp_path, monkeypatch):
    candidate, _ = _two_repos(tmp_path, monkeypatch)
    hooks = candidate / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    from code_forge.install_hooks import check_hooks_path_override, resolve_hooks_dir

    assert resolve_hooks_dir(candidate) == hooks.resolve()
    assert check_hooks_path_override(candidate) is None


def test_context_sources_git_grep_preserves_custom_index(tmp_path, monkeypatch):
    import shutil

    from code_forge.context_sources import RemovedSymbolReaders

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    custom_index = tmp_path / "custom.index"
    shutil.copyfile(candidate / ".git" / "index", custom_index)
    env = clean_git_env()
    env["GIT_INDEX_FILE"] = str(custom_index)
    (candidate / "extra.py").write_text(
        "class Reader:\n    def f(self):\n        return self.marker_name\n",
        encoding="utf-8",
    )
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
    readers = RemovedSymbolReaders(candidate)
    hits = readers._self_reads("extra.py", "marker_name")
    assert hits and "extra.py" in hits[0]


def test_conventions_git_index_generation_preserves_custom_index(tmp_path, monkeypatch):
    from code_forge.conventions_resolver import _git_index_generation

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    custom_index = tmp_path / "custom.index"
    custom_index.write_bytes(b"custom")
    monkeypatch.setenv("GIT_INDEX_FILE", str(custom_index))
    generation = _git_index_generation(candidate)
    assert generation is not None
    assert generation[3] == custom_index.stat().st_mtime_ns


def test_e2e_git_status_preserves_custom_index(tmp_path, monkeypatch):
    from code_forge.e2e_record import _git as record_git
    from code_forge.e2e_evidence import _git as evidence_git

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    custom_index = tmp_path / "custom.index"
    custom_index.write_bytes(b"custom")
    monkeypatch.setenv("GIT_INDEX_FILE", str(custom_index))
    assert record_git(candidate, "status", "--porcelain", "--untracked-files=no") is None
    code, _ = evidence_git(candidate, "status", "--porcelain", "--untracked-files=no")
    assert code != 0


def test_change_analysis_git_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.change_analysis import _git as analysis_git

    candidate, foreign = _two_repos(tmp_path, monkeypatch)
    data, _ = analysis_git(candidate, ["rev-parse", "HEAD"], 200)
    assert data.decode().strip() == _git(candidate, "rev-parse", "HEAD")
    assert data.decode().strip() != _git(foreign, "rev-parse", "HEAD")


def test_factories_git_restore_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from code_forge.factories import _make_git_restore

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    revert = _make_git_restore(candidate)
    revert(SimpleNamespace(file="base.py"))
    assert (candidate / "base.py").read_text(encoding="utf-8") == "x = 3\n"


def test_conventions_passive_git_listing_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.conventions_resolver import _passive_git_listing

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    proc = _passive_git_listing(candidate, "--cached", "-v", "-z", "--", ".")
    assert proc.returncode == 0
    assert b"base.py" in proc.stdout
    assert b"foreign.py" not in proc.stdout


def test_mutation_without_deleted_sources_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from code_forge.mutation import _without_deleted_sources

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    (candidate / "gone.py").write_text("x = 1\n", encoding="utf-8")
    _git(candidate, "add", "gone.py")
    _git(candidate, "commit", "-q", "-m", "gone")
    (candidate / "gone.py").unlink()
    assert _without_deleted_sources(["gone.py"], candidate) == []


def test_smoke_run_diff_ignores_foreign_repository_env(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from code_forge import cli
    from code_forge.source import compute_source_hash

    candidate, foreign = _two_repos(tmp_path, monkeypatch)
    candidate_diff = _git(candidate, "diff", "HEAD")
    args = SimpleNamespace(surface="probe", target="HEAD", command=["true"], timeout=10)
    assert cli._handle_smoke_run(args, candidate) == 0
    receipt = candidate / ".code-forge" / "smoke-receipts" / "smoke-receipt-probe.json"
    assert receipt.exists()
    assert not (foreign / ".code-forge").exists()
    data = json.loads(receipt.read_text(encoding="utf-8"))
    assert data["diff_sha256"] == compute_source_hash(git_diff=candidate_diff)


def test_eval_runner_prepare_git_ignores_custom_index(tmp_path, monkeypatch):
    from code_forge.eval import runner
    from code_forge.eval.corpus import CorpusEntry

    entry = CorpusEntry(
        name="probe",
        diff_file="probe.diff",
        expected_verdict="PASS",
        axis_tags=[],
    )
    diff = tmp_path / "probe.diff"
    diff.write_text(
        "diff --git a/a.py b/a.py\nnew file mode 100644\n--- /dev/null\n+++ b/a.py\n@@ -0,0 +1 @@\n+x = 1\n",
        encoding="utf-8",
    )
    custom_index = tmp_path / "custom.index"
    custom_index.write_bytes(b"not an index")
    monkeypatch.setenv("GIT_INDEX_FILE", str(custom_index))
    captured = {}

    def fake_run_review(cmd, cwd, env, timeout):
        captured["env"] = env
        return 0, ""

    monkeypatch.setattr(runner, "_run_review", fake_run_review)
    monkeypatch.setattr(runner, "_missing_arm_settings", lambda env: [])
    monkeypatch.setattr(runner, "_trust_eval_gate", lambda *args, **kwargs: None)
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    flagged, reason = runner._run_single(entry, diff, str(temp_dir), "fixture")
    assert reason == ""
    assert flagged is False
    assert custom_index.read_bytes() == b"not an index"
    assert "GIT_INDEX_FILE" not in captured["env"]


def test_e2e_check_diff_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from code_forge import cli, e2e_check

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    captured = {}

    def fake_run_e2e_check(diff_text, repo_root):
        captured["diff"] = diff_text
        return [], []

    monkeypatch.setattr(e2e_check, "run_e2e_check", fake_run_e2e_check)
    args = SimpleNamespace(diff=None, repo_root=None)
    assert cli._run_e2e_check_cmd(args, candidate) == 0
    assert "base.py" in captured["diff"]
    assert "foreign.py" not in captured["diff"]


def test_verify_diff_ignores_foreign_repository_env(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from code_forge import cli, verify

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    monkeypatch.chdir(candidate)
    captured = {}

    def fake_run_verify(cwd, diff_sha, diff_f, diff_text=None, required_cycles=None):
        captured["diff"] = diff_text
        return SimpleNamespace(passed=True, reason="ok")

    monkeypatch.setattr(verify, "run_verify", fake_run_verify)
    monkeypatch.setattr(sys, "argv", ["code-forge", "verify", "--head", "WORKING", "--quiet"])
    assert cli.main() == 0
    assert "base.py" in captured["diff"]
    assert "foreign.py" not in captured["diff"]


def test_inline_canary_diff_ignores_foreign_repository_env(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from code_forge import backend as backend_mod
    from code_forge import canary_gen, cli
    from code_forge.state import Verdict

    candidate, _ = _two_repos(tmp_path, monkeypatch)
    captured = {}

    def fake_run_inline_canary(**kwargs):
        captured["diff"] = kwargs["diff_text"]
        return Verdict.DELEGATED, []

    monkeypatch.setattr(backend_mod, "resolve_backend", lambda *args, **kwargs: None)
    monkeypatch.setattr(canary_gen, "run_inline_canary", fake_run_inline_canary)
    args = SimpleNamespace(audit_strict=False, canary=True, backend=None)
    assert cli._dispatch_inline_canary("inline", args, {}, {}, {}, candidate) is Verdict.DELEGATED
    assert "base.py" in captured["diff"]
    assert "foreign.py" not in captured["diff"]
