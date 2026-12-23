# SPDX-License-Identifier: Apache-2.0
"""Deterministic checks of frozen materialization and typed sem graph admission."""

import json
import os
import sys
import time
from pathlib import Path

import pytest

from code_forge.r7_local_menu import FrozenReview
from code_forge.r7_local_sem import (
    _read_git_files,
    _typed_graph,
    _tool_run,
    _verify_copy,
    _write_copy,
    acquire,
    SemRefusal,
)
from tests.test_r7_local_menu import _commit, _repo, _write


def _fixture(tmp_path):
    repo = _repo(tmp_path / "repo")
    _write(repo, "entry.py", "def call():\n    return 1\n")
    base = _commit(repo)
    _write(repo, "entry.py", "def call():\n    return 2\n")
    _write(repo, "callee.py", "def target():\n    return 3\n")
    head = _commit(repo)
    return FrozenReview.read(repo, base, head)


def _deadline():
    return time.monotonic() + 10


def _graph():
    return {
        "entities": [
            {
                "id": "entry.py::function::call",
                "name": "call",
                "filePath": "entry.py",
                "entityType": "function",
                "startLine": 1,
                "endLine": 2,
            },
            {
                "id": "callee.py::function::target",
                "name": "target",
                "filePath": "callee.py",
                "entityType": "function",
                "startLine": 1,
                "endLine": 2,
            },
        ],
        "edges": [
            {
                "fromEntity": "entry.py::function::call",
                "toEntity": "callee.py::function::target",
                "refType": "calls",
            }
        ],
        "stats": {"entityCount": 2, "edgeCount": 1},
    }


def test_frozen_git_copy_uses_bytes_not_worktree(tmp_path):
    frozen = _fixture(tmp_path)
    _write(frozen.repo, "entry.py", "mutated dirty worktree")
    inv = _read_git_files(frozen, _deadline())
    assert inv["entry.py"]["raw"] == b"def call():\n    return 2\n"
    root = tmp_path / "copy"
    root.mkdir()
    _write_copy(root, inv, _deadline())
    _verify_copy(root, inv, _deadline())
    assert (root / "entry.py").read_bytes() == inv["entry.py"]["raw"]


@pytest.mark.parametrize("change", ["content", "extra", "missing", "mode", "link"])
def test_copy_change_is_rejected(tmp_path, change):
    inv = _read_git_files(_fixture(tmp_path), _deadline())
    root = tmp_path / "copy"
    root.mkdir()
    _write_copy(root, inv, _deadline())
    source = root / "entry.py"
    if change == "content":
        source.write_bytes(source.read_bytes().replace(b"2", b"9"))
    elif change == "extra":
        (root / "extra.py").touch()
    elif change == "missing":
        source.unlink()
    elif change == "mode":
        source.chmod(0o755)
    else:
        source.unlink()
        source.symlink_to(root / "callee.py")
    with pytest.raises(SemRefusal, match="copy_(content|inventory)_changed"):
        _verify_copy(root, inv, _deadline())


def test_tree_refuses_non_python_and_symlink(tmp_path):
    frozen = _fixture(tmp_path)
    (frozen.repo / "README").touch()
    head = _commit(frozen.repo)
    with pytest.raises(SemRefusal, match="unsupported_tree_entry"):
        _read_git_files(FrozenReview.read(frozen.repo, frozen.base, head), _deadline())
    (frozen.repo / "README").unlink()
    (frozen.repo / "alias.py").symlink_to("entry.py")
    head = _commit(frozen.repo)
    with pytest.raises(SemRefusal, match="unsupported_tree_entry"):
        _read_git_files(FrozenReview.read(frozen.repo, frozen.base, head), _deadline())


def test_real_graph_contract_only_explicit_calls(tmp_path):
    inv = _read_git_files(_fixture(tmp_path), _deadline())
    graph = _graph()
    nodes, edges = _typed_graph(json.dumps(graph).encode(), inv)
    assert nodes[1].blob == inv["callee.py"]["blob"]
    assert edges == (("CALLS", nodes[0].identity, nodes[1].identity),)
    graph["edges"][0]["refType"] = "imports"
    assert _typed_graph(json.dumps(graph).encode(), inv)[1][0][0] == "UNSUPPORTED"


@pytest.mark.parametrize("fault", ["span", "missing", "unknown_path", "count", "duplicate"])
def test_unproven_graph_fails_closed(tmp_path, fault):
    inv = _read_git_files(_fixture(tmp_path), _deadline())
    graph = _graph()
    if fault == "span":
        graph["entities"][0]["endLine"] = 100
    elif fault == "missing":
        graph["edges"][0]["toEntity"] = "missing"
    elif fault == "unknown_path":
        graph["entities"][0]["filePath"] = "missing.py"
    elif fault == "count":
        graph["stats"]["edgeCount"] = 2
    else:
        graph["entities"][1]["id"] = graph["entities"][0]["id"]
    with pytest.raises(SemRefusal):
        _typed_graph(json.dumps(graph).encode(), inv)


def test_explicit_local_sem_refuses_unisolated_network(tmp_path, monkeypatch):
    frozen = _fixture(tmp_path)
    monkeypatch.setattr("code_forge.r7_local_sem._loopback_only", lambda: False)
    outcome = acquire(tmp_path / "nonexistent", "a" * 64, frozen, "toy")
    assert outcome.status == "network_namespace_not_loopback_only"
    assert outcome.nodes == ()
    assert outcome.provenance["typed_acquisition"] is False


def test_tool_timeout_kills_group_after_leader_exits(tmp_path):
    """A fork retaining stdout must not outlive a timed-out graph acquisition."""
    if not sys.platform.startswith("linux"):
        # The real-sem lane explicitly refuses these platforms.
        from code_forge.r7_local_sem import _loopback_only

        assert not _loopback_only()
        return
    marker = tmp_path / "late-write"
    pid_file = tmp_path / "pid"
    executable = Path(sys.executable).resolve()
    program = f"""
import os,time,pathlib
child=os.fork()
if child:
    os._exit(0)
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
time.sleep(1.4)
pathlib.Path({str(marker)!r}).touch()
"""
    fd = os.open(executable, os.O_RDONLY)
    try:
        with pytest.raises(SemRefusal, match="graph_deadline"):
            _tool_run(fd, executable, ("-c", program), tmp_path, {}, time.monotonic() + 0.9)
        assert pid_file.exists()
        time.sleep(0.7)
        assert not marker.exists()
    finally:
        os.close(fd)
