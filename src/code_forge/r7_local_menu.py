# SPDX-License-Identifier: Apache-2.0
"""Experimental G1 producer and native local wire probe.

The explicitly supplied graph is a *nomination* source for a controlled
fixture, not evidence of semantic correctness or proof of graph generation.
Its extended SQLite format binds commit/tree/scope and every node's blob.
Ordinary graph.db/sem without that provenance is intentionally not admitted.
No configured provider is consulted; the only destination is an owned local
receiver with a fixed response. Nothing here grants review credit.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import selectors
import sqlite3
import stat
import subprocess
import threading
import time
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .backend import BackendConfig
from .diff import parse_diff_hunks
from .evidence_groups import GroupIndex
from .frozen_source import FrozenSource, FrozenSourceError, FrozenText, SourceSpan
from .llm_invoke import LLMInvokeError, _explicit_local_openai_payload, _invoke_openai_impl
from .visible_evidence import (
    LocalEvidenceInput,
    RegisteredEvidence,
    VisibilityError,
    _canonical,
    _decode,
    verify_body,
)

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_GRAPH_BYTES = 2_097_152
_BODY_BYTES = 524_288
_MAX_NODES = 128
_MAX_EDGES = 256
_READ_TIMEOUT = 10

# One frozen group member before materialization. Unknown endpoints get a
# disjoint sentinel, so failure propagates through known shared members.
_Key = tuple[str, str, int, int] | tuple[str]
_Group = tuple[str, tuple[_Key, ...]]


class MenuError(ValueError):
    """The experimental local probe cannot be safely constructed."""


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _git(repo: Path, *args: str, deadline: float | None = None) -> bytes:
    env = {
        k: v
        for k in ("PATH", "SYSTEMROOT", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP")
        if (v := os.environ.get(k)) is not None
    }
    env.update(
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
    )
    env["GIT_TERMINAL_PROMPT"] = "0"
    data = bytearray()
    local_deadline = time.monotonic() + _READ_TIMEOUT
    deadline = min(local_deadline, deadline) if deadline is not None else local_deadline
    try:
        with subprocess.Popen(
            ["git", "-C", str(repo), "--literal-pathspecs", *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as proc:
            try:
                with selectors.DefaultSelector() as selector:
                    assert proc.stdout is not None
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        if not selector.select(timeout=max(0.0, deadline - time.monotonic())):
                            raise MenuError("frozen Git acquisition timed out")
                        chunk = os.read(proc.stdout.fileno(), min(65536, _BODY_BYTES + 1 - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                        if len(data) > _BODY_BYTES:
                            raise MenuError("frozen Git acquisition exceeds local limit")
                        if time.monotonic() >= deadline:
                            raise MenuError("frozen Git acquisition timed out")
                if proc.wait(timeout=max(0.0, deadline - time.monotonic())):
                    raise MenuError("frozen Git acquisition failed")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MenuError("frozen Git acquisition failed") from exc
    return bytes(data)


@dataclass(frozen=True)
class FrozenReview:
    repo: Path
    base: str
    head: str
    tree: str
    diff: str
    changed: frozenset[str]

    @classmethod
    def read(cls, cwd: Path, base: str, head: str) -> FrozenReview:
        if not _OID.fullmatch(base) or not _OID.fullmatch(head):
            raise MenuError("two exact immutable commit IDs are required")
        repo = Path(_git(cwd, "rev-parse", "--show-toplevel").decode("utf-8").rstrip("\n"))
        if any(_git(repo, "cat-file", "-t", oid) != b"commit\n" for oid in (base, head)):
            raise MenuError("two immutable commit objects are required")
        tree = _git(repo, "rev-parse", "--verify", head + "^{tree}").decode("ascii").strip()
        if not _OID.fullmatch(tree):
            raise MenuError("a frozen post-image tree is required")
        flags = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--full-index")
        diff = _git(repo, *flags, base, head, "--").decode("utf-8", errors="strict")
        changed = frozenset(
            path.decode("utf-8", errors="strict")
            for path in _git(repo, *flags, "--name-only", "-z", base, head, "--").split(b"\0")
            if path
        )
        if not diff or not changed:
            raise MenuError("a nonempty frozen diff is required")
        return cls(repo, base, head, tree, diff, changed)


@dataclass(frozen=True)
class GraphNode:
    identity: str
    path: str
    blob: str
    start: int
    end: int

    @property
    def key(self) -> _Key:
        return (self.path, self.blob, self.start, self.end)


@dataclass(frozen=True)
class GraphSnapshot:
    digest: str | None
    status: str
    nodes: tuple[GraphNode, ...] = ()
    edges: tuple[tuple[str, str, str], ...] = ()
    provenance: dict | None = None
    role_specs: tuple[dict, ...] = ()


def _graph_snapshot(path: Path, review: FrozenReview, scope: str) -> GraphSnapshot:
    """Acquire typed rows in one bounded in-memory SQLite snapshot.

    No URI-controlled open, SQL from input, untrusted functions or WAL
    sidecars; the explicit SQLite file is a self-contained fixture.
    """
    digest = None
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_NONBLOCK"):
        return GraphSnapshot(None, "unsupported_safe_graph_read")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return GraphSnapshot(None, "not_regular")
            raw = stream.read(_GRAPH_BYTES + 1)
        if len(raw) > _GRAPH_BYTES:
            return GraphSnapshot(None, "graph_limit")
        digest = _sha(raw)
        if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal", "-shm")):
            return GraphSnapshot(digest, "graph_not_self_contained")
        with closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(raw)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            tables = db.execute(
                "SELECT name,type,sql FROM sqlite_master WHERE name IN ('metadata','nodes','edges')"
            ).fetchall()
            if len(tables) != 3 or any(
                row[1] != "table" or type(row[2]) is not str or "VIRTUAL" in row[2].upper()
                for row in tables
            ):
                return GraphSnapshot(digest, "graph_schema")
            meta = db.execute(
                "SELECT key,value FROM metadata WHERE key IN ('git_head_sha','git_tree_oid','repo_scope') LIMIT 4"
            ).fetchall()
            if len(meta) != 3 or len(dict(meta)) != 3:
                return GraphSnapshot(digest, "missing_snapshot_identity")
            if dict(meta) != {
                "git_head_sha": review.head,
                "git_tree_oid": review.tree,
                "repo_scope": scope,
            }:
                return GraphSnapshot(digest, "stale_snapshot")
            node_rows = db.execute(
                "SELECT qualified_name,file_path,blob_oid,line_start,line_end FROM nodes LIMIT ?",
                (_MAX_NODES + 1,),
            ).fetchall()
            edge_rows = db.execute(
                "SELECT kind,source_qualified,target_qualified FROM edges LIMIT ?",
                (_MAX_EDGES + 1,),
            ).fetchall()
        if len(node_rows) > _MAX_NODES or len(edge_rows) > _MAX_EDGES:
            return GraphSnapshot(digest, "graph_limit")
        nodes = []
        for identity, file, blob, start, end in node_rows:
            if (
                not all(
                    type(v) is str and v and len(v.encode("utf-8")) <= 1024
                    for v in (identity, file, blob)
                )
                or not _OID.fullmatch(blob)
                or type(start) is not int
                or type(end) is not int
                or not 1 <= start <= end
            ):
                return GraphSnapshot(digest, "invalid_node")
            nodes.append(GraphNode(identity, file, blob, start, end))
        if any(
            type(v) is not str or not v or len(v.encode("utf-8")) > 1024
            for row in edge_rows
            for v in row
        ):
            return GraphSnapshot(digest, "invalid_edge")
        return GraphSnapshot(digest, "acquired_fixture_graph", tuple(nodes), tuple(edge_rows))
    except (OSError, sqlite3.Error, ValueError, TypeError, UnicodeError):
        return GraphSnapshot(digest, "graph_unavailable_or_malformed")


@dataclass
class Nomination:
    aliases: dict[str, FrozenText]
    groups: tuple[_Group, ...]
    relations: list[dict]
    omitted: list[dict]
    initial_deleted: set[_Key]


def nominate(graph: GraphSnapshot, review: FrozenReview, scope: str) -> Nomination:
    by_id: dict[str, GraphNode] = {}
    counts = Counter(n.identity for n in graph.nodes)
    for node in graph.nodes:
        if counts[node.identity] == 1:
            by_id[node.identity] = node
    hunks, _ = parse_diff_hunks(review.diff)
    changed_ids = {
        node.identity
        for node in graph.nodes
        if node.path in review.changed
        and any(
            node.start <= line <= node.end
            for hunk in hunks.get(node.path, ())
            for line in hunk["added_lines"]
        )
    }
    aliases = {}
    groups = []
    relations = []
    omitted = []
    requested = set()
    missing = set()

    def key(identity: str) -> _Key:
        return by_id[identity].key if identity in by_id else (identity,)

    for edge_kind, src, dst in sorted(set(graph.edges)):
        if src not in changed_ids and dst not in changed_ids:
            continue
        # CALLS is directional, never recovered from a downstream count.
        # Required pair semantics are a conservative *fixture policy*. An
        # optional NEIGHBOR never acquires that dependency by association.
        if edge_kind not in ("CALLS", "NEIGHBOR"):
            omitted.append({"edge": [src, dst], "reason": "unsupported_direction"})
            continue
        if edge_kind == "NEIGHBOR":
            if src not in changed_ids:
                continue
            requested.add(dst)
            relations.append({"from": src, "to": dst, "type": "ordinary_neighbor"})
            continue
        requested.update((src, dst))
        members = tuple(sorted({key(src), key(dst)}))
        group_key = "call-" + str(len(groups) + 1)
        groups.append((group_key, members))
        relations.append({"from": src, "to": dst, "type": "caller_to_callee", "group": group_key})
    if requested:
        source = FrozenSource(
            review.repo,
            scope,
            review.tree,
            blob_limit=65536,
            cache_limit=262144,
            git_timeout=5,
            isolated_git=True,
        )
        for identity in sorted(requested):
            node = by_id.get(identity)
            if node is None:
                missing.add(key(identity))
                omitted.append({"node": identity, "reason": "unknown_or_ambiguous_entity"})
                continue
            try:
                aliases[identity] = source.read(node.path, node.start, node.end, expected_blob=node.blob)
            except FrozenSourceError:
                missing.add(node.key)
                omitted.append({"node": identity, "reason": "unproven_frozen_span"})
    return Nomination(aliases, tuple(groups), relations, omitted, missing)


def _key(source: FrozenText) -> _Key:
    span = source.span
    return (span.path, span.blob_oid, span.start_line, span.end_line)


@dataclass(frozen=True)
class Prepared:
    prompt: LocalEvidenceInput
    payload: bytes
    trace: dict


def _final_local_payload(prompt: LocalEvidenceInput, backend: BackendConfig) -> bytes:
    """Final rendered pretransport body, independently rechecked by native send."""
    return _explicit_local_openai_payload(prompt, backend)


def _prepare(
    review: FrozenReview,
    selection: Nomination,
    limit: int,
    backend: BackendConfig,
    *,
    role_prompt: str | None = None,
) -> Prepared:
    index = GroupIndex(selection.groups)
    rejected = index.close(selection.initial_deleted)
    selected = {_key(item) for item in selection.aliases.values()} - rejected.members
    initial_ns = uuid.uuid4().hex
    spans: dict[_Key, SourceSpan] = {_key(item): item.span for item in selection.aliases.values()}
    base_text = (
        role_prompt
        if role_prompt is not None
        else "Synthetic local G1 wire probe only. No review verdict.\n" + review.diff
    )

    def render(keys: set[_Key], namespace: str) -> LocalEvidenceInput:
        registrations = []
        texts = [base_text]
        for identity in sorted(selection.aliases):
            source = selection.aliases[identity]
            if _key(source) not in keys:
                continue
            ref = f"{namespace}:{len(registrations) + 1:04d}"
            entry = RegisteredEvidence(ref, source, 0, len(texts), "user")
            registrations.append(entry)
            texts.append(_canonical(entry.expected_block()))
        groups = tuple(
            (name, frozenset(spans[k] for k in members))
            for name, members in index.groups.items()
            if members <= keys
        )
        return LocalEvidenceInput(namespace, tuple(texts), tuple(registrations), limit, groups)

    def measure(keys: set[_Key]) -> int:
        return len(_explicit_local_openai_payload(render(keys, initial_ns), backend))

    if measure(set()) > limit:
        raise MenuError("base diff exceeds request byte budget")
    accepted: set[_Key] = set()
    budget_deleted: set[_Key] = set()
    remaining = set(selected)
    # Admit connected required-pair components before independent neighbors.
    required = remaining & set(index.memberships)
    for member in sorted(required):
        if member not in remaining:
            continue
        component = set(index.close([member]).members)
        remaining -= component
        if not component <= selected:
            raise MenuError("materialization closure inconsistent")
        if measure(accepted | component) <= limit:
            accepted |= component
        else:
            budget_deleted |= component
    for member in sorted(remaining):
        if measure(accepted | {member}) <= limit:
            accepted.add(member)
        else:
            budget_deleted.add(member)
    closure = index.close(selection.initial_deleted | budget_deleted)
    if accepted & closure.members:
        raise MenuError("budget closure inconsistent")
    namespace = uuid.uuid4().hex if closure.members else initial_ns
    rendered = render(accepted, namespace)
    payload = _final_local_payload(rendered, backend)
    pretransport_namespace = rendered.namespace
    pretransport_refs = [entry.ref for entry in rendered.registrations]
    pretransport_digest = _sha(payload)
    late_seeds = set()

    try:
        manifest = rendered.verify(payload)
    except VisibilityError:
        # A malformed outer envelope or a changed non-evidence message
        # cannot be made trustworthy by searching for apparent text.
        body = _decode(payload)
        try:
            message = body["messages"][0]
            content = message["content"]
            if (
                type(body) is not dict
                or type(body["messages"]) is not list
                or len(body["messages"]) != 1
                or message["role"] != "user"
                or type(content) is not list
                or content[0] != rendered.content()[0]
            ):
                raise MenuError("final local envelope or base diff changed")
        except (KeyError, IndexError, TypeError):
            raise MenuError("final local envelope or base diff changed") from None
        expected_content = rendered.content()
        if len(content) < len(expected_content) and content != expected_content[: len(content)]:
            # A middle deletion shifts structure coordinates. We cannot
            # certify the later blocks at their old registered positions;
            # unlike a clean prefix truncation, do not guess a repair.
            raise MenuError("final evidence coordinates shifted") from None
        for entry in rendered.registrations:
            try:
                verify_body(payload, namespace, (entry,), body_limit=limit)
            except VisibilityError:
                # An overall body overrun is not a per-block visibility fact.
                if len(payload) > limit:
                    raise MenuError("final body exceeded measured budget") from None
                late_seeds.add(_key(entry.source))
        if not late_seeds:
            raise MenuError("final envelope differs without attributable evidence loss") from None
        closure = index.close(selection.initial_deleted | budget_deleted | late_seeds)
        accepted -= closure.members
        rendered = render(accepted, uuid.uuid4().hex)
        payload = _final_local_payload(rendered, backend)
        # Exactly one re-render after final visibility loss; no more rounds.
        manifest = rendered.verify(payload)

    trace = {
        "frozen_groups": [[name, list(members)] for name, members in selection.groups],
        "initial_missing": sorted(selection.initial_deleted),
        "budget_deleted": sorted(budget_deleted),
        "late_missing": sorted(late_seeds),
        "pretransport_namespace": pretransport_namespace,
        "pretransport_refs": pretransport_refs,
        "pretransport_body_digest": pretransport_digest,
        "deleted": sorted(closure.members),
        "excluded_groups": sorted(closure.group_keys),
        "manifest": {
            "namespace": manifest.namespace,
            "frozen_tree": review.tree,
            "body_digest": manifest.body_digest,
            "entries": [asdict(entry) for entry in manifest.entries],
            "selected_groups": [
                [
                    name,
                    [
                        asdict(s)
                        for s in sorted(members, key=lambda s: (s.path, s.start_line, s.end_line))
                    ],
                ]
                for name, members in manifest.required_groups
            ],
        },
    }
    return Prepared(replace(rendered, expected_body_digest=_sha(payload)), payload, trace)


def _receiver(captured: list[bytes]) -> tuple[ThreadingHTTPServer, threading.Thread]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers.get("Content-Length", "-1"))
            if self.path != "/chat/completions" or not 0 <= size <= _BODY_BYTES:
                self.send_error(400)
                return
            captured.append(self.rfile.read(size))
            response = b'{"choices":[{"index":0,"message":{"content":"synthetic only"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def run_cli(argv: list[str], cwd: Path) -> int:
    # Parse the strictly limited experiment again: normal review options
    # and credentials must never silently affect this local-only route.
    parser = argparse.ArgumentParser(prog="code-forge review (G1 local menu)", allow_abbrev=False)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--head", required=True)
    graph_options = parser.add_mutually_exclusive_group(required=True)
    graph_options.add_argument("--r7-local-menu", type=Path)
    graph_options.add_argument("--r7-local-sem", type=Path)
    parser.add_argument("--r7-sem-sha256")
    parser.add_argument("--r7-local-role-groups", choices=("single", "grouped"))
    parser.add_argument("--r7-menu-bytes", type=int, required=True)
    parser.add_argument("--r7-menu-scope", required=True)
    args = parser.parse_args(argv[1:])
    receipt = {
        "kind": "r7_g1_local_wire_probe",
        "current_run_credit": False,
        "full_r7_qualified": False,
        "status": "incomplete",
        "wire_status": "not_verified",
        "graph_qualification": "not_qualified",
        "visible_graph_block_count": 0,
        "post_count": 0,
        "body_limit": args.r7_menu_bytes,
    }
    captured: list[bytes] = []
    try:
        if not 1 <= args.r7_menu_bytes <= _BODY_BYTES or not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,128}", args.r7_menu_scope
        ):
            raise MenuError("invalid explicit probe budget or scope")
        review = FrozenReview.read(cwd, args.baseline, args.head)
        if args.r7_local_role_groups is not None and args.r7_local_sem is None:
            raise MenuError("native role/group probe requires explicit pinned real sem")
        if args.r7_local_sem is not None:
            if args.r7_sem_sha256 is None:
                raise MenuError("explicit sem executable SHA-256 pin required")
            from .r7_local_sem import acquire

            graph = acquire(
                args.r7_local_sem,
                args.r7_sem_sha256,
                review,
                args.r7_menu_scope,
                role_mode=args.r7_local_role_groups,
            )
        else:
            if args.r7_sem_sha256 is not None:
                raise MenuError("sem SHA-256 pin requires the explicit sem lane")
            graph = _graph_snapshot(args.r7_local_menu, review, args.r7_menu_scope)
        if graph.provenance is not None:
            receipt["graph_provenance"] = graph.provenance
        selection = nominate(graph, review, args.r7_menu_scope)
        receipt.update(
            base=review.base,
            head=review.head,
            tree=review.tree,
            scope=args.r7_menu_scope,
            diff_sha256=_sha(review.diff.encode()),
            graph_sha256=graph.digest,
            graph_status=graph.status,
            graph_relations=selection.relations,
            omitted=selection.omitted,
        )
        server, thread = _receiver(captured)
        try:
            backend = BackendConfig(
                name="r7-owned-loopback",
                type="api",
                model="synthetic-fixture",
                format="openai",
                base_url=f"http://127.0.0.1:{server.server_port}",
                stream=False,
                max_tokens=64,
            )
            if args.r7_local_role_groups is None:
                prepared = _prepare(review, selection, args.r7_menu_bytes, backend)
                receipt.update(prepared.trace)
                _invoke_openai_impl(prepared.prompt, backend, "synthetic-not-a-secret", 5)
                if captured != [prepared.payload]:
                    raise MenuError("independent receiver bytes do not match final verified body")
                count = len(prepared.trace["manifest"]["entries"])
            else:
                from .r7_local_role_groups import observe_roles

                observe_roles(
                    graph, review, args.r7_menu_scope, args.r7_menu_bytes, backend, captured, receipt
                )
                # observe_roles only returns after every staged role/group
                # body is received and independently verified.
                count = sum(len(row["manifest"]["entries"]) for row in receipt["role_requests"])
            receipt["status"] = "local_wire_observed"
            receipt["wire_status"] = "verified"
            # Admission alone does not prove any graph source survived the
            # budget/visibility checks or was sent to the owned receiver.
            receipt["visible_graph_block_count"] = count
            if count:
                if graph.status == "acquired_real_sem_frozen":
                    receipt["graph_qualification"] = "real_sem_blocks_verified"
                elif graph.status == "acquired_fixture_graph":
                    receipt["graph_qualification"] = "fixture_blocks_verified"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    except (MenuError, FrozenSourceError, VisibilityError, LLMInvokeError, OSError, UnicodeError) as exc:
        receipt["error"] = str(exc)
    receipt["post_count"] = len(captured)
    receipt["captured"] = [
        {
            "body_sha256": _sha(body),
            "body": body.decode("utf-8", errors="replace"),
            "body_bytes": len(body),
        }
        for body in captured
    ]
    print(json.dumps(receipt, ensure_ascii=True, sort_keys=True))
    # PENDING even on successful wire observation: this branch never
    # advances the normal review machine or synthesizes a clean round.
    return 3 if receipt["status"] == "local_wire_observed" else 2
