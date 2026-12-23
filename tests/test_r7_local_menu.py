# SPDX-License-Identifier: Apache-2.0
"""Actual review CLI fixture wire probe; no model, no external graph service."""

import ast
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCOPE = "owned-toy"


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL)


def _commit(repo):
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "commit.gpgsign=false",
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "synthetic",
    )
    return _git(repo, "rev-parse", "HEAD").decode().strip()


def _blob(repo, head, path):
    return _git(repo, "rev-parse", f"{head}:{path}").decode().strip()


def _write(repo, file, data):
    (repo / file).write_text(data, encoding="utf-8")


def _repo(path):
    path.mkdir()
    _git(path, "init", "-q")
    return path


def _graph(repo, head, path, *, extra=()):
    """Generate an extended typed graph independently, from actual frozen ASTs.

    This simplistic fixture producer knows its toy direct imports; it is not
    an implementation/qualification of Forge's production graph adapter.
    """
    tree = _git(repo, "rev-parse", f"{head}^{{tree}}").decode().strip()
    names = _git(repo, "ls-tree", "-r", "--name-only", head).decode().splitlines()
    nodes = []
    edges = []
    for file in sorted(names):
        if not file.endswith(".py"):
            continue
        # Only fixture ordinary Python files participate in AST acquisition.
        mode = _git(repo, "ls-tree", head, "--", file).split()[0]
        if mode not in (b"100644", b"100755"):
            continue
        source = ast.parse(_git(repo, "show", f"{head}:{file}"))
        imports = {
            alias.asname or alias.name: f"{node.module}.py::{alias.name}"
            for node in source.body
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        for f in source.body:
            if isinstance(f, ast.FunctionDef):
                identity = f"{file}::{f.name}"
                nodes.append((identity, file, _blob(repo, head, file), f.lineno, f.end_lineno))
                edges.extend(
                    ("CALLS", identity, imports[call.func.id])
                    for call in ast.walk(f)
                    if isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id in imports
                )
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE metadata(key TEXT,value TEXT);"
            "CREATE TABLE nodes(qualified_name TEXT,file_path TEXT,blob_oid TEXT,line_start INTEGER,line_end INTEGER);"
            "CREATE TABLE edges(kind TEXT,source_qualified TEXT,target_qualified TEXT);"
        )
        db.executemany(
            "INSERT INTO metadata VALUES(?,?)",
            [("git_head_sha", head), ("git_tree_oid", tree), ("repo_scope", SCOPE)],
        )
        db.executemany("INSERT INTO nodes VALUES(?,?,?,?,?)", nodes)
        db.executemany("INSERT INTO edges VALUES(?,?,?)", edges + list(extra))
    return path


def _sql(graph, sql, args=()):
    with sqlite3.connect(graph) as db:
        db.execute(sql, args)


def _invoke(repo, base, head, graph, limit=524288, fault=None, extra=(), sem_pin=None):
    params = [
        "review",
        "--baseline",
        base,
        "--head",
        head,
        *(
            ["--r7-local-menu", str(graph)]
            if sem_pin is None
            else ["--r7-local-sem", str(graph), "--r7-sem-sha256", sem_pin]
        ),
        "--r7-menu-scope",
        SCOPE,
        "--r7-menu-bytes",
        str(limit),
        *extra,
    ]
    # No real provider config/credentials. Fault-injected subprocesses run
    # the same CLI and native receiver. Only the specified final seam is
    # perturbed; successful legs use the actual command without injection.
    env = {
        **{key: os.environ[key] for key in ("PATH", "TMPDIR", "HOME") if key in os.environ},
        "XDG_CONFIG_HOME": str(repo / "unconfigured"),
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HTTP_PROXY": "http://127.0.0.1:1",
        "http_proxy": "http://127.0.0.1:1",
        "NO_PROXY": "",
        "no_proxy": "",
    }
    if fault:
        code = f"""
import json,sys
from code_forge import r7_local_menu as g, cli, backend, llm_invoke as native
mode={fault!r}
if mode == "sem_adapter_fixture":
    from code_forge import r7_local_sem as sem
    # Exercise real CLI and acquisition/materialization/typing with a
    # deterministic graph producer, not an installed sem binary.
    sem._loopback_only=lambda: True
    def tool_run(fd, binary, argv, root, env, deadline):
        if argv == ("--version",):
            return b"sem 0.30.1"
        return (root / "graph.py").read_bytes().split(b"\\n", 1)[0][1:]
    sem._tool_run=tool_run
def fail(*args, **kwargs):
    raise AssertionError("backend or credential lookup on local fixture lane")
backend.resolve_backend=cli._check_backend_credentials=fail
original=g._final_local_payload
def mutate(prompt, b):
    raw=original(prompt,b)
    if mode == "duplicate_key":
        return raw[:-1] + b', "messages":[]}}'
    if mode == "bad_utf8":
        return b'\\xff'
    outer=json.loads(raw)
    texts=outer["messages"][0]["content"]
    if mode == "tail_cut":
        if prompt.registrations and prompt.registrations[-1].source.span.path == "e.py":
            texts.pop()
            return json.dumps(outer).encode()
        return raw
    for entry in prompt.registrations:
        if mode == "middle_delete" and entry.source.span.path == "a.py":
            texts.pop(entry.content_index)
            return json.dumps(outer).encode()
        if entry.source.span.path == ("d.py" if mode == "rerender_failure" and not any(e.source.span.path=="a.py" for e in prompt.registrations) else "a.py"):
            old=texts[entry.content_index]
            texts[entry.content_index]={{"type":"text","text":"not a registered evidence block"}}
            if mode == "elsewhere":
                texts.append(old)
            return json.dumps(outer).encode()
    return raw
if mode == "native_drift":
    native_send=g._invoke_openai_impl
    def drift(*a,**kw):
        old=native._correction_request_payload
        def change(body):
            body=dict(body)
            body["temperature"]=0.25
            return old(body)
        native._correction_request_payload=change
        try:return native_send(*a,**kw)
        finally:native._correction_request_payload=old
    g._invoke_openai_impl=drift
elif mode not in ("trap", "sem_adapter_fixture"):
    g._final_local_payload=mutate
sys.argv=["code-forge",*{params!r}]
raise SystemExit(cli.main())
"""
        command = [sys.executable, "-B", "-c", code]
    else:
        command = [sys.executable, "-B", "-m", "code_forge.cli", *params]
    p = subprocess.run(
        command, cwd=repo, env=env, capture_output=True, text=True, timeout=25, check=False
    )
    if extra:
        return p
    assert p.stdout, p.stderr
    receipt = json.loads(p.stdout)
    assert receipt["current_run_credit"] is False and receipt["full_r7_qualified"] is False
    assert not (repo / ".code-forge" / "state.json").exists()
    assert p.returncode == (3 if receipt["status"] == "local_wire_observed" else 2), (p.stderr, receipt)
    if receipt["post_count"]:
        assert receipt["post_count"] == len(receipt["captured"]) == 1
        caught = receipt["captured"][0]
        assert len(caught["body"].encode()) == caught["body_bytes"] <= limit
        assert (
            hashlib.sha256(caught["body"].encode()).hexdigest()
            == caught["body_sha256"]
            == receipt["manifest"]["body_digest"]
        )
    # Independently recover each captured source span from the exact tree
    # entry and object rather than trusting the sender's source_digest.
    oracle = []
    if receipt["post_count"]:
        for block in _blocks(receipt):
            span = block["span"]
            assert span["tree_oid"] == _git(repo, "rev-parse", head + "^{tree}").decode().strip()
            assert span["blob_oid"] == _blob(repo, head, span["path"])
            mode = _git(repo, "ls-tree", head, "--", span["path"]).split()[0]
            assert mode in (b"100644", b"100755")
            raw = _git(repo, "cat-file", "blob", span["blob_oid"])
            lines = raw.split(b"\n")
            expected = b"\n".join(lines[span["start_line"] - 1 : span["end_line"]])
            if span["end_line"] < len(lines):
                expected += b"\n"
            assert expected == block["source_text"].encode("utf-8")
            oracle.append(
                {
                    "path": span["path"],
                    "blob": span["blob_oid"],
                    "byte_sha256": hashlib.sha256(expected).hexdigest(),
                }
            )
    evidence = repo.parent / "probe-receipts"
    evidence.mkdir(exist_ok=True)
    (evidence / f"leg-{len(list(evidence.glob('leg-*.json'))):03d}.json").write_text(
        json.dumps(
            {
                "cli_rc": p.returncode,
                "fault": fault,
                "independent_blob_oracle": oracle,
                "receipt": receipt,
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return receipt


@pytest.fixture
def two_trees(tmp_path):
    repo = _repo(tmp_path / "toy")
    _write(repo, "a.py", "from b import same\ndef caller():\n    return same()\n")
    _write(repo, "b.py", "def same():\n    return 20\n")
    _write(repo, "c.py", "def same():\n    return 30\n")
    _write(repo, "n.py", "def neighbor():\n    return 99\n")
    _write(repo, "NFC.py", "def neighbor():\n    return 99\n")
    (repo / "link.py").symlink_to("b.py")
    (repo / "b.py").chmod(0o755)
    base = _commit(repo)
    _write(repo, "a.py", "from b import same\ndef caller():\n    return same() + 1\n")
    h1 = _commit(repo)
    _write(repo, "a.py", "from c import same\ndef caller():\n    return same() + 2\n")
    h2 = _commit(repo)
    # Worktree deliberately diverged from either frozen post-image.
    _write(repo, "b.py", "def same():\n    return -999\n")
    return repo, base, h1, h2


def _blocks(receipt):
    assert receipt["post_count"] == 1
    content = json.loads(receipt["captured"][0]["body"])["messages"][0]["content"]
    result = []
    for entry in receipt["manifest"]["entries"]:
        assert entry["message_index"] == 0
        value = json.loads(content[entry["content_index"]]["text"])
        assert value["kind"] == "forge.evidence.v1"
        assert value["ref"] == entry["ref"] and value["span"] == entry["span"]
        assert (
            hashlib.sha256(value["source_text"].encode()).hexdigest() == value["span"]["source_digest"]
        )
        result.append(value)
    assert len(content) == len(result) + 1
    return result


def _paths(receipt):
    return {b["span"]["path"] for b in _blocks(receipt)}


def test_actual_cli_two_frozen_trees_select_distinct_qualified_callees(two_trees, tmp_path):
    repo, base, h1, h2 = two_trees
    for head, expected, marker in [(h1, "b.py", "20"), (h2, "c.py", "30")]:
        graph = _graph(repo, head, tmp_path / (head + ".db"))
        receipt = _invoke(repo, base, head, graph, fault="trap")
        assert receipt["graph_status"] == "acquired_fixture_graph"
        assert receipt["wire_status"] == "verified"
        assert receipt["graph_qualification"] == "fixture_blocks_verified"
        assert receipt["visible_graph_block_count"] == 2
        assert _paths(receipt) == {"a.py", expected}
        chosen = next(b for b in _blocks(receipt) if b["span"]["path"] == expected)
        assert chosen["source_text"] == f"def same():\n    return {marker}\n"
        assert chosen["span"]["blob_oid"] == _blob(repo, head, expected)
        assert chosen["span"]["tree_oid"] == _git(repo, "rev-parse", head + "^{tree}").decode().strip()
        assert receipt["graph_relations"] == [
            {
                "from": "a.py::caller",
                "to": f"{expected}::same",
                "type": "caller_to_callee",
                "group": "call-1",
            }
        ]


@pytest.mark.parametrize(
    "bad",
    [
        "stale",
        "wrong_blob",
        "wrong_path",
        "symlink",
        "gitlink",
        "ambiguous",
        "unknown_direction",
        "case_alias",
        "unicode_alias",
        "absent",
        "malformed",
        "missing_snapshot",
        "legacy_nodes",
    ],
)
def test_actual_cli_unproven_graph_retains_only_base_diff(two_trees, tmp_path, bad):
    repo, base, h1, h2 = two_trees
    graph = _graph(repo, h1 if bad != "stale" else h2, tmp_path / "bad.db")
    if bad == "wrong_blob":
        _sql(
            graph,
            "UPDATE nodes SET blob_oid=? WHERE qualified_name='b.py::same'",
            (_blob(repo, h1, "c.py"),),
        )
    elif bad == "wrong_path":
        # Readable blob is not the object at this path.
        _sql(graph, "UPDATE nodes SET file_path='c.py' WHERE qualified_name='b.py::same'")
    elif bad == "symlink":
        _sql(
            graph,
            "UPDATE nodes SET file_path='link.py',blob_oid=? WHERE qualified_name='b.py::same'",
            (_blob(repo, h1, "link.py"),),
        )
    elif bad == "gitlink":
        # Real gitlink entry bound to a commit, not a file.
        _git(repo, "reset", "--hard", h1)
        _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{h1},gitlink")
        _git(
            repo,
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "gitlink",
        )
        h1 = _git(repo, "rev-parse", "HEAD").decode().strip()
        _sql(graph, "UPDATE metadata SET value=? WHERE key='git_head_sha'", (h1,))
        _sql(
            graph,
            "UPDATE metadata SET value=? WHERE key='git_tree_oid'",
            (_git(repo, "rev-parse", h1 + "^{tree}").decode().strip(),),
        )
        _sql(
            graph,
            "UPDATE nodes SET file_path='gitlink',blob_oid=? WHERE qualified_name='b.py::same'",
            (base,),
        )
        _sql(
            graph,
            "UPDATE nodes SET blob_oid=? WHERE qualified_name='b.py::same'",
            (_git(repo, "rev-parse", h1 + ":gitlink").decode().strip(),),
        )
    elif bad == "ambiguous":
        _sql(
            graph,
            "INSERT INTO nodes SELECT qualified_name,file_path,blob_oid,line_start,line_end FROM nodes WHERE qualified_name='b.py::same'",
        )
    elif bad == "unknown_direction":
        _sql(graph, "UPDATE edges SET kind='downstream_count'")
    elif bad == "case_alias":
        _sql(graph, "UPDATE nodes SET file_path='B.py' WHERE qualified_name='b.py::same'")
    elif bad == "unicode_alias":
        _sql(graph, "UPDATE nodes SET file_path='NＦC.py' WHERE qualified_name='b.py::same'")
    elif bad == "absent":
        graph.unlink()
    elif bad == "malformed":
        graph.write_bytes(b"not SQLite")
    elif bad == "missing_snapshot":
        _sql(graph, "DELETE FROM metadata WHERE key='git_tree_oid'")
    elif bad == "legacy_nodes":
        _sql(graph, "ALTER TABLE nodes DROP COLUMN blob_oid")
    receipt = _invoke(repo, base, h1, graph)
    assert _paths(receipt) == set()
    assert receipt["wire_status"] == "verified"
    assert receipt["graph_qualification"] == "not_qualified"
    assert receipt["visible_graph_block_count"] == 0
    content = json.loads(receipt["captured"][0]["body"])["messages"][0]["content"]
    assert "diff --git a/a.py b/a.py" in content[0]["text"]
    assert receipt["omitted"] or receipt["graph_status"] != "acquired_fixture_graph"


def test_actual_cli_exact_budget_required_pair_and_independent_neighbor(two_trees, tmp_path):
    repo, base, h1, _ = two_trees
    graph = _graph(repo, h1, tmp_path / "pair.db")
    pair = _invoke(repo, base, h1, graph)
    size = pair["captured"][0]["body_bytes"]
    assert _paths(pair) == {"a.py", "b.py"}
    _sql(graph, "INSERT INTO edges VALUES('NEIGHBOR','a.py::caller','n.py::neighbor')")
    together = _invoke(repo, base, h1, graph, size)
    assert _paths(together) == {"a.py", "b.py"}
    assert together["captured"][0]["body_bytes"] == size
    assert any(item[0] == "n.py" for item in together["budget_deleted"])
    short = _invoke(repo, base, h1, graph, size - 1)
    assert not (_paths(short) & {"a.py", "b.py"})
    assert short["wire_status"] == "verified"
    assert _paths(short) == {"n.py"}
    assert short["graph_qualification"] == "fixture_blocks_verified"
    assert short["visible_graph_block_count"] == 1
    assert {item[0] for item in short["deleted"]} >= {"a.py", "b.py"}


@pytest.fixture
def overlap(tmp_path):
    repo = _repo(tmp_path / "overlap")
    for name, module, target in [("a", "b", "wrap"), ("b", "c", "leaf"), ("d", "e", "end")]:
        _write(
            repo,
            name + ".py",
            f"from {module} import {target}\ndef {'wrap' if name == 'b' else name}():\n    return {target}()\n",
        )
    _write(repo, "c.py", "def leaf():\n    return 1\n")
    _write(repo, "e.py", "def end():\n    return 2\n")
    base = _commit(repo)
    for name in ("a", "b", "d"):
        p = repo / (name + ".py")
        p.write_text(p.read_text().replace("()\n", "() + 1\n"))
    head = _commit(repo)
    graph = _graph(repo, head, tmp_path / "overlap.db")
    _sql(
        graph,
        "INSERT INTO nodes SELECT 'alias-B',file_path,blob_oid,line_start,line_end FROM nodes WHERE qualified_name='b.py::wrap'",
    )
    _sql(graph, "INSERT INTO edges VALUES('NEIGHBOR','a.py::a','alias-B')")
    return repo, base, head, graph


@pytest.mark.parametrize("fault", ["half_group", "elsewhere"])
def test_actual_cli_final_visibility_loss_rerenders_transitive_closure(overlap, fault):
    repo, base, head, graph = overlap
    normal = _invoke(repo, base, head, graph)
    assert _paths(normal) == {"a.py", "b.py", "c.py", "d.py", "e.py"}
    assert len([b for b in _blocks(normal) if b["span"]["path"] == "b.py"]) == 2
    result = _invoke(repo, base, head, graph, fault=fault)
    assert _paths(result) == {"d.py", "e.py"}
    assert {item[0] for item in result["late_missing"]} == {"a.py"}
    assert {item[0] for item in result["deleted"]} == {"a.py", "b.py", "c.py"}
    assert result["manifest"]["namespace"] != result["pretransport_namespace"]
    assert not (
        {item["ref"] for item in result["manifest"]["entries"]} & set(result["pretransport_refs"])
    )
    assert result["diff_sha256"] == normal["diff_sha256"]
    # Reverse graph insertion order but leave snapshot and exact edges unchanged.
    _sql(graph, "CREATE TABLE copied AS SELECT * FROM edges ORDER BY rowid DESC")
    _sql(graph, "DELETE FROM edges")
    _sql(graph, "INSERT INTO edges SELECT * FROM copied")
    repeated = _invoke(repo, base, head, graph, fault=fault)
    assert _paths(repeated) == {"d.py", "e.py"} and repeated["deleted"] == result["deleted"]


def test_actual_cli_tail_truncation_preserves_other_complete_groups(overlap):
    result = _invoke(*overlap, fault="tail_cut")
    assert _paths(result) == {"a.py", "b.py", "c.py"}
    assert {item[0] for item in result["late_missing"]} == {"e.py"}
    assert {item[0] for item in result["deleted"]} == {"d.py", "e.py"}


@pytest.mark.parametrize(
    "fault", ["rerender_failure", "duplicate_key", "bad_utf8", "native_drift", "middle_delete"]
)
def test_actual_cli_rejects_second_render_or_untrusted_final_body_without_post(overlap, fault):
    result = _invoke(*overlap, fault=fault)
    assert result["status"] == "incomplete"
    assert result["post_count"] == 0 and not result["captured"]
    assert result["error"]


def test_actual_cli_base_diff_budget_fails_closed(two_trees, tmp_path):
    repo, base, h1, _ = two_trees
    graph = _graph(repo, h1, tmp_path / "budget.db")
    receipt = _invoke(repo, base, h1, graph, 1)
    assert receipt["status"] == "incomplete" and receipt["post_count"] == 0
    assert receipt["wire_status"] == "not_verified"
    assert receipt["graph_qualification"] == "not_qualified"
    assert receipt["visible_graph_block_count"] == 0


def test_actual_cli_refuses_normal_provider_options(two_trees, tmp_path):
    repo, base, h1, _ = two_trees
    graph = _graph(repo, h1, tmp_path / "reject.db")
    proc = _invoke(repo, base, h1, graph, extra=("--backend", "not-allowed"))
    assert proc.returncode == 2 and not proc.stdout
    assert "unrecognized arguments" in proc.stderr


@pytest.mark.parametrize("scenario", ["visible", "rejected", "budget", "pure-delete"])
def test_actual_cli_sem_wire_qualification(tmp_path, scenario):
    repo = _repo(tmp_path / "toy-sem")
    _write(
        repo, "entry.py", "from callee import target\ndef call():\n    unused = 1\n    return target()\n"
    )
    _write(repo, "callee.py", "def target():\n    return 3\n")
    graph = {
        "entities": [
            {
                "id": "entry.py::function::call",
                "name": "call",
                "filePath": "entry.py",
                "entityType": "function",
                "startLine": 2,
                "endLine": 3,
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
    _write(repo, "graph.py", "#" + json.dumps(graph) + "\n")
    base = _commit(repo)
    line = "    return target()\n" if scenario == "pure-delete" else "    return target() + 2\n"
    _write(repo, "entry.py", "from callee import target\ndef call():\n" + line)
    head = _commit(repo)
    # The executable hash is real, only the deterministic sem command seam
    # and network predicate are substituted in the subprocess.
    binary = Path(sys.executable).resolve()
    pin = hashlib.sha256(binary.read_bytes()).hexdigest()
    if scenario == "rejected":
        pin = "0" * 64
    options = {"fault": "sem_adapter_fixture", "sem_pin": pin}
    result = _invoke(repo, base, head, binary, **options)
    if scenario == "budget":
        assert _paths(result) == {"entry.py", "callee.py"}
        result = _invoke(repo, base, head, binary, result["captured"][0]["body_bytes"] - 1, **options)
    assert result["wire_status"] == "verified"
    assert result["status"] == "local_wire_observed"
    if scenario == "rejected":
        assert result["graph_status"] == "sem_executable_digest_mismatch"
    else:
        assert result["graph_status"] == "acquired_real_sem_frozen"
        assert result["graph_provenance"]["typed_acquisition"] is True
        assert result["graph_provenance"]["inventory_reverified"] is True
    if scenario == "visible":
        assert result["graph_qualification"] == "real_sem_blocks_verified"
        assert result["visible_graph_block_count"] == 2
        assert _paths(result) == {"entry.py", "callee.py"}
    else:
        assert result["graph_qualification"] == "not_qualified"
        assert result["visible_graph_block_count"] == 0
        assert _paths(result) == set()
        if scenario == "pure-delete":
            from code_forge.r7_local_menu import FrozenReview

            review = FrozenReview.read(repo, base, head)
            assert not any(
                line.startswith("+") and not line.startswith("+++") for line in review.diff.splitlines()
            )
            assert b"def call():" in _git(repo, "show", f"{head}:entry.py")
