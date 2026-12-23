# SPDX-License-Identifier: Apache-2.0
"""Explicit G1 real-sem producer on a bounded, immutable Python toy copy.

The ordinary graph provider remains unchanged. This path requires an operator
pinned executable and a loopback-only Linux network namespace, constructs a
fresh private repository from exact Git blobs (not a Git archive or checkout),
and verifies its input inventory again after the external graph tool exits.
Only explicit sem calls edges become fixture nominations.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import selectors
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .r7_local_menu import (
    _BODY_BYTES,
    _MAX_EDGES,
    _MAX_NODES,
    _OID,
    _git,
    _sha,
    FrozenReview,
    GraphNode,
    GraphSnapshot,
    MenuError,
)
from .visible_evidence import VisibilityError, _decode

_MAX_FILES = 48
_MAX_FILE_BYTES = 65536
_MAX_TOTAL_BYTES = 524288
_MAX_TOOL_BYTES = 128 * 1024 * 1024
_DEADLINE_S = 20
_VERSION = b"sem 0.30.1"
_PATH_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")


class SemRefusal(ValueError):
    """A controlled fixture graph cannot be proven."""


def _check_deadline(deadline: float):
    if time.monotonic() >= deadline:
        raise SemRefusal("graph_deadline")


def _loopback_only() -> bool:
    return sys.platform.startswith("linux") and {name for _, name in socket.if_nameindex()} == {"lo"}


def _read_git_files(review: FrozenReview, deadline: float) -> dict[str, dict]:
    entries = _git(review.repo, "ls-tree", "-rz", "--full-tree", review.tree, deadline=deadline)
    parts = entries.split(b"\0")
    if not parts or parts[-1] != b"" or not 1 <= len(parts) - 1 <= _MAX_FILES:
        raise SemRefusal("unsupported_tree_inventory")
    inventory = {}
    total = 0
    for entry in parts[:-1]:
        _check_deadline(deadline)
        try:
            fields, raw_path = entry.split(b"\t", 1)
            mode, kind, oid_bytes = fields.split(b" ")
            oid = oid_bytes.decode("ascii")
            path = raw_path.decode("utf-8", errors="strict")
        except (ValueError, UnicodeError) as exc:
            raise SemRefusal("invalid_tree_entry") from exc
        components = path.split("/")
        if (
            mode not in (b"100644", b"100755")
            or kind != b"blob"
            or not _OID.fullmatch(oid)
            or len(components) > 8
            or any(not _PATH_PART.fullmatch(part) for part in components)
            or not path.endswith(".py")
            or path in inventory
        ):
            raise SemRefusal("unsupported_tree_entry")
        try:
            size = int(_git(review.repo, "cat-file", "-s", oid, deadline=deadline))
        except ValueError as exc:
            raise SemRefusal("unproven_blob") from exc
        if not 0 <= size <= _MAX_FILE_BYTES or total + size > _MAX_TOTAL_BYTES:
            raise SemRefusal("tree_bytes_limit")
        raw = _git(review.repo, "cat-file", "blob", oid, deadline=deadline)
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256", usedforsecurity=False)
        digest.update(f"blob {size}\0".encode())
        digest.update(raw)
        if len(raw) != size or digest.hexdigest() != oid:
            raise SemRefusal("unproven_blob")
        try:
            raw.decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise SemRefusal("unsupported_source_encoding") from exc
        inventory[path] = {
            "blob": oid,
            "mode": mode.decode("ascii"),
            "sha256": _sha(raw),
            "bytes": size,
            "raw": raw,
        }
        total += size
    return inventory


def _write_copy(root: Path, inventory: dict[str, dict], deadline: float):
    for path, item in inventory.items():
        _check_deadline(deadline)
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(item["raw"])
        target.chmod(int(item["mode"], 8) & 0o777)


def _verify_copy(root: Path, inventory: dict[str, dict], deadline: float):
    """Check every actual materialized file and directory; .git is ours."""
    expected_dirs = {
        str(parent) for path in inventory for parent in Path(path).parents if parent != Path(".")
    }
    seen = set()
    seen_dirs = set()
    for current, dirs, files in os.walk(root, followlinks=False):
        _check_deadline(deadline)
        here = Path(current)
        for name in dirs[:]:
            item = here / name
            if here == root and name == ".git":
                if not stat.S_ISDIR(item.lstat().st_mode):
                    raise SemRefusal("copy_inventory_changed")
                dirs.remove(name)
                continue
            key = item.relative_to(root).as_posix()
            if key not in expected_dirs or not stat.S_ISDIR(item.lstat().st_mode):
                raise SemRefusal("copy_inventory_changed")
            seen_dirs.add(key)
        for name in files:
            item = here / name
            key = item.relative_to(root).as_posix()
            expected = inventory.get(key)
            actual = item.lstat()
            if (
                expected is None
                or not stat.S_ISREG(actual.st_mode)
                or stat.S_IMODE(actual.st_mode) != (int(expected["mode"], 8) & 0o777)
                or actual.st_size != expected["bytes"]
            ):
                raise SemRefusal("copy_inventory_changed")
            with os.fdopen(os.open(item, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                raw = stream.read(expected["bytes"] + 1)
            if raw != expected["raw"]:
                raise SemRefusal("copy_content_changed")
            seen.add(key)
    if seen != set(inventory) or seen_dirs != expected_dirs:
        raise SemRefusal("copy_inventory_changed")


def _tool_digest(fd: int, deadline: float) -> str:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or not info.st_mode & 0o111
        or not 0 < info.st_size <= _MAX_TOOL_BYTES
    ):
        raise SemRefusal("unsupported_sem_executable")
    h = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    total = 0
    while True:
        _check_deadline(deadline)
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_TOOL_BYTES:
            raise SemRefusal("unsupported_sem_executable")
        h.update(chunk)
    if total != info.st_size:
        raise SemRefusal("sem_executable_changed")
    return h.hexdigest()


def _tool_run(
    fd: int, path: Path, args: tuple[str, ...], root: Path, env: dict, deadline: float, *, stdin=None
) -> bytes:
    """Execute the already opened digest-pinned executable, not a replaced name."""
    _check_deadline(deadline)
    output = bytearray()
    with subprocess.Popen(
        [str(path), *args],
        executable=f"/proc/self/fd/{fd}",
        pass_fds=(fd,),
        cwd=root,
        env=env,
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as proc:
        completed = False
        try:
            assert proc.stdout is not None
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    _check_deadline(deadline)
                    if not selector.select(timeout=max(0.0, deadline - time.monotonic())):
                        raise SemRefusal("graph_deadline")
                    chunk = os.read(proc.stdout.fileno(), min(65536, _BODY_BYTES + 1 - len(output)))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > _BODY_BYTES:
                        raise SemRefusal("graph_output_limit")
            if proc.wait(timeout=max(0.0, deadline - time.monotonic())):
                raise SemRefusal("sem_execution_failed")
            completed = True
        finally:
            if not completed:
                # The session leader can exit while its descendant keeps
                # stdout open. Reap the owned process group on failure, not
                # only while the immediate child is still running.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
    return bytes(output)


def _typed_graph(
    raw: bytes, inventory: dict[str, dict]
) -> tuple[tuple[GraphNode, ...], tuple[tuple[str, str, str], ...]]:
    result = _decode(raw)
    try:
        entities, edges, stats = result["entities"], result["edges"], result["stats"]
        if (
            type(entities) is not list
            or type(edges) is not list
            or len(entities) > _MAX_NODES
            or len(edges) > _MAX_EDGES
            or type(stats["entityCount"]) is not int
            or type(stats["edgeCount"]) is not int
            or stats["entityCount"] != len(entities)
            or stats["edgeCount"] != len(edges)
        ):
            raise SemRefusal("sem_graph_incomplete")
        nodes = []
        seen = set()
        for entity in entities:
            identity, path = entity["id"], entity["filePath"]
            start, end = entity["startLine"], entity["endLine"]
            if (
                not isinstance(identity, str)
                or not identity
                or len(identity.encode("utf-8")) > 1024
                or identity in seen
                or path not in inventory
                or type(start) is not int
                or type(end) is not int
                or not 1 <= start <= end
                or not isinstance(entity["entityType"], str)
                or not isinstance(entity["name"], str)
            ):
                raise SemRefusal("sem_entity_unproven")
            raw_file = inventory[path]["raw"]
            max_lines = raw_file.count(b"\n") + bool(raw_file and not raw_file.endswith(b"\n"))
            if end > max_lines:
                raise SemRefusal("sem_span_outside_copy")
            seen.add(identity)
            nodes.append(GraphNode(identity, path, inventory[path]["blob"], start, end))
        typed = []
        for edge in edges:
            src, dst, kind = edge["fromEntity"], edge["toEntity"], edge["refType"]
            if src not in seen or dst not in seen or type(kind) is not str:
                raise SemRefusal("sem_edge_unproven")
            # Never infer calls from import/reads/influence/downstream data.
            # Retain other direction tags as unsupported nominations.
            typed.append(("CALLS" if kind == "calls" else "UNSUPPORTED", src, dst))
        return tuple(nodes), tuple(typed)
    except (KeyError, TypeError, UnicodeError) as exc:
        raise SemRefusal("sem_graph_schema") from exc


def _role_specs(review, root, role_mode, fd, binary, env, deadline, provenance, inventory):
    from .baseline import ResolvedReview
    from .cli import _assemble_group_specs, _assemble_post_image
    from .diff import get_changed_files
    from .diff_grouping import (
        KNOWN_CHANGE_TYPES,
        GroupingCoverageError,
        group_diff,
        required_review_files,
        review_groups,
    )

    resolved = ResolvedReview(
        source_files=[Path(name) for name in sorted(review.changed)],
        baseline_content=None,
        git_diff=review.diff,
        mode_hint="git",
        base_sha=review.base,
        head_sha=review.head,
        subject_tree=review.tree,
        repo_root=str(root),
    )
    # All prompt-bearing source reads use exact Git object bytes previously
    # verified by _read_git_files, never paths in the mutable sem copy.
    frozen_sources = {path: row["raw"] for path, row in inventory.items()}
    if role_mode == "single":
        post, conv = _assemble_post_image(
            root, review.diff, conventions_digest="", frozen_sources=frozen_sources
        )
        provenance["role_group_acquisition"] = "native_single"
        return (
            {
                "name": "single",
                "resolved": resolved,
                "post_image": post,
                "conventions_digest": conv,
                "split_context": "",
            },
        )
    # Same real executable, exact patch stdin, same private verified tree.
    # Sem graph entity rows are not semantic diff change rows.
    with tempfile.TemporaryFile() as patch:
        patch.write(review.diff.encode("utf-8"))
        patch.seek(0)
        raw = _tool_run(
            fd, binary, ("diff", "--patch", "--format", "json"), root, env, deadline, stdin=patch
        )
    # The diff subprocess may change its workspace before assembly.
    # Reject a persistent change here, before native source reads. The
    # immutable reads above/below also make a restored (ABA) change harmless.
    _verify_copy(root, inventory, deadline)
    provenance["raw_sem_diff"] = raw.decode("utf-8", errors="strict")
    provenance["sem_diff_sha256"] = _sha(raw)
    try:
        data = _decode(raw)
        changes = data["changes"]
        if type(changes) is not list or not 1 <= len(changes) <= _MAX_NODES:
            raise SemRefusal("sem_diff_incomplete")
        if any(
            type(row) is not dict
            or not isinstance(row.get("filePath"), str)
            or row["filePath"] not in review.changed
            or row.get("changeType") not in KNOWN_CHANGE_TYPES
            or any(not isinstance(row.get(key), str) for key in ("entityName", "entityType"))
            for row in changes
        ):
            raise SemRefusal("sem_diff_schema")
        summary = data["summary"]
        if (
            type(summary) is not dict
            or type(summary.get("total")) is not int
            or summary["total"] != len(changes)
            or type(summary.get("fileCount")) is not int
            or summary["fileCount"] != len({row["filePath"] for row in changes})
            or type(summary.get("binary")) is not int
            or summary["binary"] != 0
            or type(summary.get("orphan")) is not int
            or summary["orphan"] != sum(row["entityType"] == "orphan" for row in changes)
            or any(
                type(summary.get(kind)) is not int
                or summary[kind] != sum(row["changeType"] == kind for row in changes)
                for kind in KNOWN_CHANGE_TYPES
            )
        ):
            raise SemRefusal("sem_diff_incomplete")
        grouping = group_diff(
            changes,
            root,
            changed_files=get_changed_files(review.diff),
            required_files=required_review_files(review.diff),
            frozen_sources=frozen_sources,
        )
        groups, fallback = review_groups(grouping, required_review_files(review.diff))
        if (
            not 1 <= len(groups) <= 8
            or len({group.name for group in groups}) != len(groups)
            or any(group.passes != 3 for group in groups)
        ):
            raise SemRefusal("unsupported_role_group_inventory")
        specs = _assemble_group_specs(
            resolved,
            root,
            groups,
            grouping.cross_group_edges,
            "",
            frozen_sources=frozen_sources,
        )
        if not all(spec["resolved"].git_diff for spec in specs):
            raise SemRefusal("empty_role_group_diff")
    except (KeyError, TypeError, GroupingCoverageError) as exc:
        raise SemRefusal("sem_diff_incomplete") from exc
    provenance["role_group_acquisition"] = "native_grouped"
    provenance["fallback_files"] = fallback
    provenance["review_groups"] = [
        {"name": group.name, "members": group.members, "role": group.role} for group in groups
    ]
    return tuple(specs)


def acquire(
    binary: Path, pinned_sha: str, review: FrozenReview, scope: str, *, role_mode: str | None = None
) -> GraphSnapshot:
    provenance: dict = {
        "scope": scope,
        "head": review.head,
        "tree": review.tree,
        "version": _VERSION.decode(),
        "sem_sha256": pinned_sha,
        "inventory_reverified": False,
        "typed_acquisition": False,
    }
    if not _HASH.fullmatch(pinned_sha) or not binary.is_absolute():
        return GraphSnapshot(None, "invalid_sem_pin", provenance=provenance)
    digest = None
    deadline = time.monotonic() + _DEADLINE_S
    try:
        if not _loopback_only():
            raise SemRefusal("network_namespace_not_loopback_only")
        inventory = _read_git_files(review, deadline)
        provenance["inventory"] = [
            {"path": path, **{k: v for k, v in item.items() if k != "raw"}}
            for path, item in sorted(inventory.items())
        ]
        with tempfile.TemporaryDirectory(prefix="forge-r7-frozen-") as temporary:
            temp = Path(temporary)
            root, home = temp / "tree", temp / "home"
            root.mkdir()
            home.mkdir()
            _write_copy(root, inventory, deadline)
            _git(root, "init", "-q", "--template=", deadline=deadline)
            _verify_copy(root, inventory, deadline)
            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(home),
                "XDG_CACHE_HOME": str(home / "cache"),
                "XDG_CONFIG_HOME": str(home / "config"),
                "TMPDIR": str(temp),
                "LC_ALL": "C",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
            }
            fd = os.open(binary, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if _tool_digest(fd, deadline) != pinned_sha:
                    raise SemRefusal("sem_executable_digest_mismatch")
                if _tool_run(fd, binary, ("--version",), root, env, deadline).strip() != _VERSION:
                    raise SemRefusal("unsupported_sem_version")
                raw = _tool_run(
                    fd, binary, ("graph", "--json", "--file-exts", ".py"), root, env, deadline
                )
                digest = _sha(raw)
                provenance["raw_sem"] = raw.decode("utf-8", errors="strict")
                role_specs = ()
                if role_mode is not None:
                    _verify_copy(root, inventory, deadline)
                    role_specs = _role_specs(
                        review, root, role_mode, fd, binary, env, deadline, provenance, inventory
                    )
                _verify_copy(root, inventory, deadline)
                if _tool_digest(fd, deadline) != pinned_sha:
                    raise SemRefusal("sem_executable_changed")
                provenance["inventory_reverified"] = True
                nodes, edges = _typed_graph(raw, inventory)
                provenance["typed_acquisition"] = True
                return GraphSnapshot(
                    digest, "acquired_real_sem_frozen", nodes, edges, provenance, role_specs
                )
            finally:
                os.close(fd)
    except SemRefusal as exc:
        return GraphSnapshot(digest, str(exc), provenance=provenance)
    except (OSError, subprocess.SubprocessError, MenuError, VisibilityError, UnicodeError):
        return GraphSnapshot(digest, "sem_acquisition_failed", provenance=provenance)
