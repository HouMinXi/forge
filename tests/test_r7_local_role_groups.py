# SPDX-License-Identifier: Apache-2.0
"""Local receiver tests of shared native role/group assembly and scope fences."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from code_forge.backend import BackendConfig
from code_forge.baseline import ResolvedReview
from code_forge.cli import _assemble_group_specs
from code_forge.diff_grouping import Group
from code_forge.factories import assemble_l1_role_prompts
from code_forge.r7_local_menu import _graph_snapshot, _receiver, FrozenReview, MenuError
from code_forge.r7_local_role_groups import observe_roles
from tests.test_r7_local_menu import _commit, _graph, _repo, _write, SCOPE


def _fixture(tmp_path):
    repo = _repo(tmp_path / "repo")
    _write(repo, "alpha.py", "def same():\n    return 11\n")
    _write(repo, "beta.py", "def other():\n    return 22\n")
    for name, module, fn in (("a.py", "alpha", "same"), ("b.py", "beta", "other")):
        _write(repo, name, f"from {module} import {fn}\ndef call():\n    return {fn}()\n")
    base = _commit(repo)
    for name, module, fn in (("a.py", "alpha", "same"), ("b.py", "beta", "other")):
        _write(repo, name, f"from {module} import {fn}\ndef call():\n    return {fn}()+1\n")
    head = _commit(repo)
    review = FrozenReview.read(repo, base, head)
    sqlite = _graph(repo, head, tmp_path / "graph.db")
    snapshot = _graph_snapshot(sqlite, review, SCOPE)
    resolved = ResolvedReview(
        source_files=[Path("a.py"), Path("b.py")],
        baseline_content=None,
        git_diff=review.diff,
        mode_hint="git",
        base_sha=base,
        head_sha=head,
        subject_tree=review.tree,
    )
    specs = _assemble_group_specs(
        resolved,
        repo,
        [Group("one", "engine", ["a.py"], 3), Group("two", "engine", ["b.py"], 3)],
        [],
        "",
    )
    # This deterministic fixture substitutes only graph acquisition/group
    # choice. The real shared assembly, budgeting and wire sender run.
    graph = replace(
        snapshot,
        status="acquired_real_sem_frozen",
        provenance={"role_group_acquisition": "native_grouped"},
        role_specs=tuple(specs),
    )
    return graph, review


def _exercise(graph, review, limit, *, failure=None):
    capture, receipt = [], {}
    server, thread = _receiver(capture)
    backend = BackendConfig(
        name="r7-owned-loopback",
        type="api",
        model="synthetic-fixture",
        format="openai",
        base_url=f"http://127.0.0.1:{server.server_port}",
        stream=False,
        max_tokens=64,
    )
    try:
        if failure:
            with pytest.raises(MenuError, match=failure):
                observe_roles(graph, review, SCOPE, limit, backend, capture, receipt)
        else:
            observe_roles(graph, review, SCOPE, limit, backend, capture, receipt)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    return capture, receipt


def test_native_role_groups_capture_every_prompt_and_scope(tmp_path):
    graph, review = _fixture(tmp_path)
    captured, receipt = _exercise(graph, review, 30000)
    rows = receipt["role_requests"]
    assert len(captured) == len(rows) == 6
    assert receipt["role_group_credit"] is False
    assert len({row["manifest"]["namespace"] for row in rows}) == 6
    for spec in graph.role_specs:
        configs, prompts = assemble_l1_role_prompts(
            spec["resolved"].git_diff,
            post_image=spec["post_image"],
            conventions_digest=spec["conventions_digest"],
            split_context=spec["split_context"],
        )
        selected = [row for row in rows if row["group"] == spec["name"]]
        for (role, _), prompt, row in zip(configs, prompts, selected, strict=True):
            assert row["role"] == role
            raw = captured[row["wire_index"]]
            assert hashlib.sha256(raw).hexdigest() == row["manifest"]["body_digest"]
            content = json.loads(raw)["messages"][0]["content"]
            assert content[0]["text"] == prompt
            assert hashlib.sha256(prompt.encode()).hexdigest() == row["native_prompt_sha256"]
            paths = {json.loads(part["text"])["span"]["path"] for part in content[1:]}
            assert paths == ({"a.py", "alpha.py"} if spec["name"] == "one" else {"b.py", "beta.py"})


def test_role_group_budget_refusal_stages_before_send(tmp_path):
    graph, review = _fixture(tmp_path)
    captured, _ = _exercise(graph, review, 1, failure="base diff exceeds")
    assert captured == []


@pytest.mark.parametrize("fault", ["tree", "path", "diff", "duplicate"])
def test_scope_mismatch_refuses_all_posts(tmp_path, fault):
    graph, review = _fixture(tmp_path)
    specs = list(graph.role_specs)
    spec = specs[1]
    resolved = spec["resolved"]
    if fault == "tree":
        resolved = replace(resolved, subject_tree="a" * 40)
    elif fault == "path":
        resolved = replace(resolved, source_files=[Path("a.py")])
    elif fault == "diff":
        resolved = replace(resolved, git_diff=specs[0]["resolved"].git_diff)
    else:
        specs[1] = {**spec, "name": specs[0]["name"]}
    specs[1] = {**specs[1], "resolved": resolved}
    captured, _ = _exercise(
        replace(graph, role_specs=tuple(specs)),
        review,
        30000,
        failure="scope mismatch" if fault != "duplicate" else "ambiguous",
    )
    assert captured == []


def test_combined_cli_qualification_counts_verified_role_blocks(tmp_path, monkeypatch, capsys):
    from code_forge.r7_local_menu import run_cli

    graph, review = _fixture(tmp_path)
    # Deterministic acquisition fixture only. Native CLI role assembly,
    # final serializer, verifier and actual HTTP receiver are unmodified.
    monkeypatch.setattr("code_forge.r7_local_sem.acquire", lambda *args, **kw: graph)
    argv = [
        "review",
        "--baseline",
        review.base,
        "--head",
        review.head,
        "--r7-local-sem",
        "/synthetic/sem",
        "--r7-sem-sha256",
        "a" * 64,
        "--r7-menu-scope",
        SCOPE,
        "--r7-local-role-groups",
        "grouped",
        "--r7-menu-bytes",
    ]

    def run(cap):
        rc = run_cli([*argv, str(cap)], review.repo)
        return rc, json.loads(capsys.readouterr().out)

    rc, complete = run(30000)
    assert rc == 3
    assert complete["wire_status"] == "verified"
    assert complete["graph_qualification"] == "real_sem_blocks_verified"
    assert complete["visible_graph_block_count"] == 12
    assert complete["role_group_wire_complete"] is True
    assert complete["current_run_credit"] is False
    base_sizes = []
    for row in complete["captured"]:
        body = json.loads(row["body"])
        body["messages"][0]["content"] = body["messages"][0]["content"][:1]
        base_sizes.append(len(json.dumps(body).encode()))
    cap = max(base_sizes)
    rc, clipped = run(cap)
    assert rc == 3
    assert clipped["post_count"] == 6
    assert clipped["wire_status"] == "verified"
    assert clipped["graph_qualification"] == "not_qualified"
    assert clipped["visible_graph_block_count"] == 0
    assert clipped["role_group_acquisition_accepted"] is True
    assert clipped["role_group_wire_complete"] is True
    rc, refused = run(1)
    assert rc == 2
    assert refused["wire_status"] == "not_verified"
    assert refused["graph_qualification"] == "not_qualified"
    assert refused["visible_graph_block_count"] == 0
    assert refused["post_count"] == 0
    assert refused["role_group_acquisition_accepted"] is True
    assert refused["role_group_wire_complete"] is False


def _run_cli_roles(review, cap, capsys, *, sem="/synthetic/sem", pin="a" * 64):
    from code_forge.r7_local_menu import run_cli

    rc = run_cli(
        [
            "review",
            "--baseline",
            review.base,
            "--head",
            review.head,
            "--r7-local-sem",
            str(sem),
            "--r7-sem-sha256",
            pin,
            "--r7-menu-scope",
            SCOPE,
            "--r7-local-role-groups",
            "grouped",
            "--r7-menu-bytes",
            str(cap),
        ],
        review.repo,
    )
    return rc, json.loads(capsys.readouterr().out)


def _assert_refused(rc, receipt, *, post_count=0):
    assert rc == 2
    assert receipt["wire_status"] == "not_verified"
    assert receipt["graph_qualification"] == "not_qualified"
    assert receipt["visible_graph_block_count"] == 0
    assert receipt["current_run_credit"] is False
    assert receipt["full_r7_qualified"] is False
    assert receipt["role_group_wire_complete"] is False
    assert receipt["post_count"] == len(receipt["captured"]) == post_count


@pytest.mark.parametrize("fault", ["persistent", "incomplete", "missing", "aba"])
def test_sem_second_step_frozen_postimage(tmp_path, monkeypatch, capsys, fault):
    import sys
    from code_forge import cli, diff_grouping, r7_local_sem as sem
    from code_forge.diff_grouping import KNOWN_CHANGE_TYPES

    _, review = _fixture(tmp_path)
    pin_binary = Path(sys.executable).resolve()
    pin = hashlib.sha256(pin_binary.read_bytes()).hexdigest()
    monkeypatch.setattr(sem, "_loopback_only", lambda: True)
    calls = []
    graph = {"entities": [], "edges": [], "stats": {"entityCount": 0, "edgeCount": 0}}
    changes = [
        {"filePath": path, "entityName": "call", "entityType": "function", "changeType": "modified"}
        for path in sorted(review.changed)
    ]
    summary = {key: sum(row["changeType"] == key for row in changes) for key in KNOWN_CHANGE_TYPES}
    summary.update(total=len(changes), fileCount=len(changes), binary=0, orphan=0)
    if fault == "incomplete":
        summary["total"] += 1

    def tool_run(fd, path, args, root, env, deadline, *, stdin=None):
        calls.append(args[0])
        if args == ("--version",):
            return b"sem 0.30.1"
        if args[0] == "graph":
            return json.dumps(graph).encode()
        assert args[0] == "diff" and stdin.read() == review.diff.encode()
        if fault == "persistent":
            (root / "a.py").write_bytes(b"def altered():\n    return -999\n")
        if fault == "missing":
            return json.dumps({"changes": changes}).encode()
        return json.dumps({"changes": changes, "summary": summary}).encode()

    monkeypatch.setattr(sem, "_tool_run", tool_run)
    real_assemble = cli._assemble_group_specs
    real_group = diff_grouping.group_diff
    assembled = []
    grouped = []

    def guarded_group(changes, root, **kwargs):
        grouped.append(True)
        assert fault == "aba", "grouping must not read a refused copy"
        clean_kwargs = {k: v for k, v in kwargs.items() if k != "frozen_sources"}
        expected = real_group(changes, root, **clean_kwargs)
        path = root / "a.py"
        old = path.read_bytes()
        # Different syntax/definition and cross-file usage. Demonstrate
        # that reading this version actually changes native def/use.
        path.write_bytes(b"from b import call\ndef altered():\n    return call()\n")
        try:
            from collections import defaultdict

            by_file = defaultdict(list)
            for row in changes:
                by_file[row["filePath"]].append(row)
            old_edges = diff_grouping.build_edges(by_file, review.repo)
            new_edges = diff_grouping.build_edges(by_file, root)
            assert new_edges != old_edges
            assert kwargs["frozen_sources"]["a.py"] == old
            assert (
                diff_grouping.build_edges(by_file, root, frozen_sources=kwargs["frozen_sources"])
                == old_edges
            )
            result = real_group(changes, root, **kwargs)
            assert result == expected
            return result
        finally:
            path.write_bytes(old)

    monkeypatch.setattr(diff_grouping, "group_diff", guarded_group)

    def guarded_assemble(resolved, root, *args, **kwargs):
        assembled.append(True)
        assert fault == "aba", "assembly must not start on refused second step"
        # Simulate a mutation after the interim copy check, restored before
        # final verification. Frozen bytes must remain the only prompt source.
        path = root / "a.py"
        old = path.read_bytes()
        path.write_bytes(b"def altered():\n    return -999\n")
        try:
            return real_assemble(resolved, root, *args, **kwargs)
        finally:
            path.write_bytes(old)

    monkeypatch.setattr(cli, "_assemble_group_specs", guarded_assemble)
    rc, result = _run_cli_roles(review, 30000, capsys, sem=pin_binary, pin=pin)
    assert calls == ["--version", "graph", "diff"]
    if fault != "aba":
        _assert_refused(rc, result)
        assert result["graph_status"] in {
            "copy_inventory_changed",
            "copy_content_changed",
            "sem_diff_incomplete",
        }
        assert not assembled and not grouped
    else:
        assert rc == 3
        assert assembled == grouped == [True]
        assert result["role_group_wire_complete"]
        assert result["post_count"] == len(result["role_requests"])
        assert result["post_count"] >= 3
        assert not any("-999" in item["body"] for item in result["captured"])
        assert any("return same()+1" in item["body"] for item in result["captured"])


@pytest.mark.parametrize("fault", ["later-base", "aggregate", "transport"])
def test_role_group_all_or_nothing_admission_and_partial_wire(tmp_path, monkeypatch, capsys, fault):
    from code_forge import r7_local_role_groups as roles

    graph, review = _fixture(tmp_path)
    specs = list(graph.role_specs)
    if fault == "later-base":
        specs[1] = {**specs[1], "post_image": specs[1]["post_image"] + "x" * 40000}
        cap = 30000
    elif fault == "aggregate":
        specs = [{**spec, "post_image": spec["post_image"] + "x" * 370000} for spec in specs]
        cap = 524288
    else:
        cap = 30000
        actual = roles._invoke_openai_impl
        sent = []

        def interrupted(*args, **kwargs):
            sent.append(True)
            if len(sent) == 2:
                raise OSError("synthetic transport failure")
            return actual(*args, **kwargs)

        monkeypatch.setattr(roles, "_invoke_openai_impl", interrupted)
    monkeypatch.setattr(
        "code_forge.r7_local_sem.acquire",
        lambda *args, **kwargs: replace(graph, role_specs=tuple(specs)),
    )
    rc, receipt = _run_cli_roles(review, cap, capsys)
    _assert_refused(rc, receipt, post_count=1 if fault == "transport" else 0)
    rows = receipt["role_requests"]
    assert receipt["role_group_acquisition_accepted"] is True
    assert receipt["role_group_credit"] is False
    if fault == "later-base":
        assert len(rows) == 3 and {row["group"] for row in rows} == {"one"}
        assert "base diff exceeds" in receipt["error"]
    elif fault == "aggregate":
        assert len(rows) == 5
        assert "aggregate native role/group probe limit" in receipt["error"]
    else:
        assert len(rows) == 6
        assert rows[0]["wire_index"] == 0
        assert rows[0]["manifest"]["body_digest"] == receipt["captured"][0]["body_sha256"]
        assert all(row["wire_index"] is None for row in rows[1:])
        assert "synthetic transport failure" in receipt["error"]
