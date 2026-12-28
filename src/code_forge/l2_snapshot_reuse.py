# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""In-run, opt-in, fail-closed L2 clean-round mutation snapshot reuse (C2-2).

Default behavior is OFF (`StateMachine.l2_clean_round_snapshot_reuse=False`).
When explicitly enabled:
  - Scope is strictly in-run (in-memory only, never persisted across runs).
  - Only complete, zero-infra-error, zero-timeout measurements from rounds that
    settled as CLEAN (`fixpoint == "CLEAN"`, and `clean_credit_action == "earned"`
    for host-attributed rounds or `clean_rounds_after >= 1` for non-host LOCAL
    rounds) are eligible to be cached.
  - Replay decodes the raw mutation carrier through native
    `decode_mutation_survivor_details` and lets `StateMachine` execute live
    `apply_mutation_ledger_dispositions` against the current ledger.
  - On cache miss with reuse enabled, the official L2 execution path
    materializes the admitted working-tree closure into an isolated staging
    directory via `materialize_working_subset`.
  - An unsupported or unreadable snapshot falls back to native measurement.
  - Remains opt-in (default OFF).
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import host_idle
from ._mutation_process import OWNED_COMMAND_TOTAL_GRACE_SECONDS
from .baseline_guard import BASELINE_MAX_RUNS
from .disposition import Disposition
from .gate_check import config_root_is_outside_review
from .git import resolve_git_ref, write_tree
from .mutation import (
    MUTATION_IMPORT_PROBE_TIMEOUT_S,
    MUTATION_RESULTS_TIMEOUT_S,
    is_native_mutation_runner,
)
from .mutation_config import DEFAULT_MUTATION_TIMEOUT, mutation_test_command
from .mutation_dispatch import adapter_for_path
from .mutation_engines.isolate import SandboxSpec, Supervisor
from .mutation_findings import mutation_review_context
from .state import StateFinding

_EXCLUDED_RUNTIME_FILES = {
    ".code-forge/state.json",
    ".code-forge/state.json.lock",
    ".code-forge/ledger.jsonl",
    ".code-forge/ledger.jsonl.lock",
    ".code-forge/forge.lock",
    ".code-forge/code-forge.lock",
    ".code-forge/mutation-owner.lock",
    ".code-forge/local_assertion_report.json",
    ".code-forge/local-assertion-report.json",
}
_EXCLUDED_RUNTIME_DIRS = (
    ".code-forge/receipts/",
    ".code-forge/attempted/",
    ".code-forge/invocations",
    ".code-forge/untracked-gate",
    ".code-forge/mutation-empty-mirror",
    ".code-forge/mutation-empty-config",
    "mutants/",
)


# mutation.py bounds each mutmut import probe and the results read. Each owned
# command can spend up to OWNED_COMMAND_TOTAL_GRACE_SECONDS past its own
# timeout, including the interrupt drain. The final 30 s covers sandbox
# startup and output reading.
_ISOLATED_IMPORT_PROBES = 2
_ISOLATED_STARTUP_READ_GRACE_S = 30.0


def isolated_mutation_timeout_s(
    baseline_timeout: int,
    mutation_timeout: int | None = None,
) -> float:
    """Outer bwrap wall bound covering the configured inner mutation budget.

    The inner run waits for an idle host, runs the baseline guard, probes and
    runs mutmut, and reads its results. Each owned command can also spend up
    to its total grace past its own timeout, including the interrupt drain.
    The isolated environment has no VIRTUAL_ENV, so the baseline guard's
    strip-and-retry path does not add a second set of baseline runs.
    """
    mutation_seconds = DEFAULT_MUTATION_TIMEOUT if mutation_timeout is None else mutation_timeout
    # Baseline runs, two import probes, plus the mutmut run and results commands.
    owned_commands = BASELINE_MAX_RUNS + _ISOLATED_IMPORT_PROBES + 2
    return float(
        BASELINE_MAX_RUNS * baseline_timeout
        + mutation_seconds
        + host_idle.DEFAULT_MAX_WAIT
        + _ISOLATED_IMPORT_PROBES * MUTATION_IMPORT_PROBE_TIMEOUT_S
        + MUTATION_RESULTS_TIMEOUT_S
        + owned_commands * OWNED_COMMAND_TOTAL_GRACE_SECONDS
        + _ISOLATED_STARTUP_READ_GRACE_S
    )


def _is_excluded_runtime_artifact(rel_posix: str) -> bool:
    if rel_posix in _EXCLUDED_RUNTIME_FILES or rel_posix.startswith(_EXCLUDED_RUNTIME_DIRS):
        return True
    parts = rel_posix.split("/")
    return "__pycache__" in parts or ".pytest_cache" in parts or ".ruff_cache" in parts


def enumerate_worktree_closure_paths(
    source_root: Path,
    extra_paths: list[str] | None = None,
) -> list[str] | None:
    """Enumerate tracked, untracked, and Git-ignored paths (plus ``also_copy``).

    Returns sorted relative POSIX paths excluding runtime artifacts, or ``None``
    on any git/filesystem error (fail-closed).
    """
    rel_set: set[str] = set()
    try:
        for kinds in (["--cached", "--others"], ["--others", "--ignored"]):
            from .git import git_subprocess_env

            proc = subprocess.run(
                ["git", "ls-files", "-z", *kinds, "--exclude-standard"],
                cwd=source_root,
                capture_output=True,
                check=False,
                timeout=30,
                env=git_subprocess_env(keep_index=True),
            )
            if proc.returncode != 0:
                return None
            rel_set.update(os.fsdecode(raw) for raw in proc.stdout.split(b"\0") if raw)
    except (OSError, subprocess.SubprocessError):
        return None

    for extra in extra_paths or []:
        if not isinstance(extra, str):
            return None
        cleaned = extra.strip().strip("/")
        if not cleaned:
            continue
        candidate = source_root / cleaned
        try:
            if not candidate.exists():
                return None
            if candidate.is_dir():
                for root_str, _dirs, files in os.walk(candidate, followlinks=False):
                    rel_dir = Path(root_str).relative_to(source_root).as_posix()
                    for fname in files:
                        rel_set.add(f"{rel_dir}/{fname}" if rel_dir != "." else fname)
            else:
                rel_set.add(Path(cleaned).as_posix())
        except OSError:
            return None

    return sorted(rel for rel in rel_set if not _is_excluded_runtime_artifact(rel))


def _open_worktree_root(root: Path) -> int:
    return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _read_worktree_file_at(root_fd: int, parts: list[str]) -> tuple[int, bytes] | None:
    """Read from a pinned root, opening each child directory without following links."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = root_fd
    try:
        try:
            for part in parts[:-1]:
                successor = os.open(part, flags, dir_fd=fd)
                if fd != root_fd:
                    os.close(fd)
                fd = successor
            file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            return None
        with os.fdopen(file_fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o7000:
                raise ValueError("unsupported working tree entry")
            data = handle.read()
            if _file_generation(os.fstat(handle.fileno())) != _file_generation(info):
                raise ValueError("working tree file changed while reading")
        return stat.S_IMODE(info.st_mode), data
    finally:
        if fd != root_fd:
            os.close(fd)


def _read_worktree_file(root: Path, rel: str) -> tuple[int, bytes] | None:
    """Read one admitted file without following symlinks."""
    parts = _validate_rel_parts(rel)
    fd = _open_worktree_root(root)
    try:
        return _read_worktree_file_at(fd, parts)
    finally:
        os.close(fd)


def _worktree_manifest_digest(root: Path, rel_paths: list[str]) -> tuple[str, int] | None:
    """Canonical digest shared by the live closure and its materialized copy."""
    paths = sorted(set(rel_paths))
    records = []
    if paths:
        try:
            root_fd = _open_worktree_root(root)
            try:
                root_generation = _file_generation(os.fstat(root_fd))
                for rel in paths:
                    entry = _read_worktree_file_at(root_fd, _validate_rel_parts(rel))
                    if entry is None:
                        records.append(("missing", rel))
                    else:
                        mode, data = entry
                        records.append(("file", rel, mode, len(data), hashlib.sha256(data).hexdigest()))
                # A renamed/replaced root must not authorize reuse of the tree
                # kept alive by our descriptor. Atime alone is not a change.
                if _file_generation(root.lstat()) != root_generation:
                    return None
            finally:
                os.close(root_fd)
        except (OSError, ValueError):
            return None
    serialized = json.dumps(records, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode()).hexdigest(), len(records)


def hash_worktree_closure(
    source_root: Path,
    extra_paths: list[str] | None = None,
) -> tuple[str, int] | None:
    """Hash tracked, untracked and ignored inputs; refuse ambiguous entries."""
    paths = enumerate_worktree_closure_paths(source_root, extra_paths)
    return _worktree_manifest_digest(source_root, paths) if paths is not None else None


def _materialized_parent_dirs(admitted: set[str]) -> set[str]:
    """Collect ancestor names once per distinct prefix of validated POSIX paths."""
    if os.name != "posix":
        return {p.as_posix() for rel in admitted for p in Path(rel).parents}
    parents = {"."} if admitted else set()
    for rel in admitted:
        # Validate before deriving lexical parents; the byte digest independently
        # repeats admission when it opens the files.
        _validate_rel_parts(rel)
        parent = rel.rpartition("/")[0]
        while parent and parent not in parents:
            parents.add(parent)
            parent = parent.rpartition("/")[0]
    return parents


def materialized_worktree_digest(dest: Path, admitted_paths: list[str]) -> str | None:
    """Re-read the tree that will be mounted and refuse unexpected entries."""
    admitted = set(admitted_paths)
    try:
        parents = _materialized_parent_dirs(admitted)
        pending = [(os.fspath(dest), "")]
        while pending:
            directory, prefix = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    rel = prefix + entry.name
                    # Keep a fresh lstat for each entry; directory-entry type
                    # hints alone are not a substitute for this check.
                    if stat.S_ISDIR(os.lstat(entry.path).st_mode):
                        if rel not in parents:
                            return None
                        pending.append((entry.path, rel + "/"))
                    elif rel not in admitted:
                        return None
        result = _worktree_manifest_digest(dest, admitted_paths)
        return result[0] if result is not None else None
    except (OSError, ValueError):
        return None


_MOUNTPOINT_SKELETON = (
    "dev",
    "proc",
    "tmp",
    "workspace",
    "usr",
    "lib",
    "lib64",
    "bin",
    "sbin",
    "opt/venv",
)
_DEFAULT_ENV_ALLOWLIST: tuple[tuple[str, str], ...] = (
    ("PATH", "/opt/venv/bin:/usr/bin:/bin"),
    ("HOME", "/tmp"),  # noqa: S108 - sandbox-internal mount
    ("TMPDIR", "/tmp"),  # noqa: S108 - sandbox-internal mount
    ("PYTHONPYCACHEPREFIX", "/tmp/pycache"),  # noqa: S108 - sandbox-internal mount
    ("PYTHONDONTWRITEBYTECODE", "1"),
    ("LC_ALL", "C.UTF-8"),
    ("LANG", "C.UTF-8"),
    ("PYTHONPATH", "/workspace:/workspace/src"),
)


def _sha256_file(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _isolated_launcher(command: list[str]) -> Path | None:
    if not command or not isinstance(command[0], str):
        return None
    exe = command[0]
    if not Path(exe).is_absolute():
        if "/" in exe or chr(92) in exe:
            return None
        exe = shutil.which(exe) or ""
    if not exe:
        return None
    launcher = Path(exe)
    if not launcher.is_file() or launcher.parent.name != "bin":
        return None
    return launcher


def isolated_target_venv(command: list[str]) -> Path | None:
    """Find the exact prefix the isolated launcher will mount."""
    launcher = _isolated_launcher(command)
    return launcher.parent.resolve().parent if launcher is not None else None


_SYSTEM_RUNTIME_PATHS = ("/usr", "/lib", "/lib64", "/bin", "/sbin")
_MAX_SYSTEM_RUNTIME_ENTRIES = 1_000_000
_MAX_SYSTEM_RUNTIME_BYTES = 48 * 1024**3


def _system_runtime_binds(*, review_root: Path | None = None) -> tuple[tuple[str, str], ...]:
    """Admit only an operator-supplied system tree, never the live host /usr."""
    value = os.environ.get("FORGE_L2_SYSTEM_RUNTIME_ROOT")
    if not value or not Path(value).is_absolute():
        return ()
    try:
        root = Path(value).resolve(strict=True)
        protected = [Path.home().resolve(), Path("/"), *(Path(p) for p in _SYSTEM_RUNTIME_PATHS)]
        if root in protected or (
            review_root is not None
            and (root.is_relative_to(review_root) or review_root.is_relative_to(root))
        ):
            return ()
        binds = []
        for inner in _SYSTEM_RUNTIME_PATHS:
            source = root / inner.lstrip("/")
            if source.is_dir():
                real = source.resolve(strict=True)
                if not real.is_relative_to(root):
                    return ()
                binds.append((str(real), inner))
        return tuple(binds) if any(dst == "/usr" for _, dst in binds) else ()
    except (OSError, RuntimeError):
        return ()


def _file_generation(st: os.stat_result) -> tuple[int, ...]:
    # Access time changes because we read the file. It is not input content.
    return (
        st.st_dev,
        st.st_ino,
        st.st_mode,
        st.st_uid,
        st.st_gid,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
    )


def _fingerprint_system_runtime(binds: tuple[tuple[str, str], ...]) -> str | None:
    """Hash the complete image of the system mounts visible to L2 commands.

    The same bind plan is used by the launcher. Hash link text instead of
    following system links on the host: their targets are resolved inside the
    sandbox and can only reach an admitted mount or sandbox-local data.
    """
    if not binds:
        return None
    digest = hashlib.sha256()
    entries = size = 0
    try:
        # Collapse merged-/usr aliases without losing their mount destinations.
        mounts = [(str(Path(host).resolve(strict=True)), inner) for host, inner in binds]
        digest.update(json.dumps(mounts, ensure_ascii=True).encode())
        roots: list[Path] = []
        for root in sorted({Path(host) for host, _ in mounts}, key=lambda p: (len(p.parts), p)):
            if not any(root.is_relative_to(parent) for parent in roots):
                roots.append(root)

        encode_record = json.JSONEncoder(ensure_ascii=True, separators=(",", ":")).encode

        def add(*value: Any) -> None:
            digest.update(encode_record(value).encode())
            digest.update(b"\n")

        def walk(path: str, relative: str) -> None:
            nonlocal entries, size
            before = os.lstat(path)
            generation = _file_generation(before)
            entries += 1
            if entries > _MAX_SYSTEM_RUNTIME_ENTRIES:
                raise ValueError("system runtime exceeds file limit")
            if stat.S_ISDIR(before.st_mode):
                add(relative, before.st_mode, before.st_uid, before.st_gid)
                with os.scandir(path) as entries_iter:
                    names = sorted(entry.name for entry in entries_iter)
                for name in names:
                    walk(os.path.join(path, name), relative + "/" + name)
            elif stat.S_ISREG(before.st_mode):
                size += before.st_size
                if size > _MAX_SYSTEM_RUNTIME_BYTES:
                    raise ValueError("system runtime exceeds size limit")
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as handle:
                    if _file_generation(os.fstat(handle.fileno())) != generation:
                        raise ValueError("system runtime changed while opening a file")
                    contents = hashlib.file_digest(handle, "sha256").hexdigest()
                    if _file_generation(os.fstat(handle.fileno())) != generation:
                        raise ValueError("system runtime changed while reading a file")
                add(relative, before.st_mode, before.st_uid, before.st_gid, before.st_mtime_ns, contents)
            elif stat.S_ISLNK(before.st_mode):
                add(relative, before.st_mode, before.st_uid, before.st_gid, os.readlink(path))
            else:
                raise ValueError("unsupported system runtime entry")
            if _file_generation(os.lstat(path)) != generation:
                raise ValueError("system runtime changed while capturing an entry")

        for root in roots:
            walk(str(root), str(root))
        return digest.hexdigest()
    except (OSError, ValueError, RuntimeError):
        return None


def _runtime_tree_digest(roots: tuple[Path, ...]) -> str | None:
    """Bind file bytes, paths, modes and link identities of mounted Python inputs."""
    digest = hashlib.sha256()
    for root in roots:
        root_text = str(root)
        pending = [(root, ".")]
        while pending:
            path, rel = pending.pop()
            before = path.lstat()
            mode = before.st_mode
            if stat.S_ISDIR(mode):
                # Keep the original Path sort order and lstat/open behavior.
                # Carry the relative name instead of rebuilding it at each node.
                prefix = "" if rel == "." else rel + os.sep
                pending.extend(
                    (child, prefix + child.name) for child in sorted(path.iterdir(), reverse=True)
                )
                content = ""
            elif stat.S_ISREG(mode):
                content = _sha256_file(path)
                after = path.lstat()
                if content is None or any(
                    getattr(before, key) != getattr(after, key)
                    for key in ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
                ):
                    return None
            elif stat.S_ISLNK(mode):
                target = path.resolve(strict=True)
                if not any(target.is_relative_to(r) for r in roots):
                    return None
                # The target is encountered in its own mounted tree.
                content = (os.readlink(path), str(target))
            else:
                return None
            identity = (root_text, rel, mode, before.st_uid, before.st_gid, content)
            if stat.S_ISREG(mode):
                identity += (before.st_mtime_ns,)
            digest.update(json.dumps(identity, ensure_ascii=True).encode())
            digest.update(b"\n")
    return digest.hexdigest()


def capture_runtime_env_binding(
    *, target_venv_dir: Path, forge_venv_dir: Path, forge_src_dir: Path
) -> dict[str, Any] | None:
    """Bind the mounted Python environments and Forge implementation by content.

    The system mounts are bound separately; this section covers Python
    executables or data accessible via the sandbox's system mounts.
    """
    try:
        base = Path(sys.base_prefix).resolve(strict=True)
        roots = {
            target_venv_dir.resolve(strict=True),
            forge_venv_dir.resolve(strict=True),
            forge_src_dir.resolve(strict=True),
        }
        for prefix in (target_venv_dir, forge_venv_dir):
            resolved = prefix.resolve(strict=True)
            if resolved == base:
                if base.is_relative_to("/usr"):
                    # Do not mistake the system prefix for an isolated venv.
                    return None
                continue
            lines = (resolved / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
            if not any(
                key.strip().lower() == "include-system-site-packages"
                and value.strip().lower() == "false"
                for line in lines
                for key, sep, value in (line.partition("="),)
                if sep
            ):
                return None
        if base.is_relative_to("/usr"):
            # The system interpreter's stdlib and executable are outside the
            # venv. Include its actual Python tree and launcher.
            import sysconfig

            roots.add(Path(sysconfig.get_path("stdlib")).resolve(strict=True))
            roots.add(Path(sys._base_executable).resolve(strict=True))
        else:
            for name in ("bin", "lib", "lib64"):
                directory = base / name
                if directory.is_dir():
                    roots.add(directory.resolve(strict=True))
        digest = _runtime_tree_digest(tuple(sorted(roots)))
        return {"digest": digest} if digest is not None else None
    except (OSError, ValueError, RuntimeError):
        return None


def _validate_rel_parts(rel_posix: str) -> list[str]:
    if rel_posix in {".forge_l2_iso_in.json", ".forge_l2_iso_out.json"}:
        raise ValueError("working tree contains an isolated runner protocol path")
    parts = rel_posix.split("/")
    if any(part.lower() in {"", ".", "..", ".git"} or "\\" in part for part in parts):
        raise ValueError(f"unsupported working tree entry: {rel_posix!r}")
    return parts


def materialize_working_subset(
    source_root: Path,
    admitted_rel_paths: list[str],
    dest: Path,
) -> int:
    """Copy admitted files, preserving permissions and refusing symbolic links."""
    count = 0
    parent_paths: dict[str, Path] = {}
    for rel in sorted(set(admitted_rel_paths)):
        entry = _read_worktree_file(source_root, rel)
        if entry is None:
            continue
        mode, data = entry
        parts = _validate_rel_parts(rel)
        if os.name == "posix":
            # Reuse only the lexical Path object, not any filesystem observation.
            prefix = rel.rpartition("/")[0]
            parent = parent_paths.get(prefix)
            if parent is None:
                parent = dest.joinpath(*parts[:-1])
                parent_paths[prefix] = parent
            # Keep the fresh per-file mkdir/is_dir checks and exclusive open.
            parent.mkdir(parents=True, exist_ok=True)
            target = os.path.join(os.fspath(parent), parts[-1])
            stream = io.open(target, "xb")
        else:
            dst = dest.joinpath(*parts)
            dst.parent.mkdir(parents=True, exist_ok=True)
            stream = dst.open("xb")
        with stream as handle:
            handle.write(data)
            os.fchmod(handle.fileno(), mode)
        count += 1
    return count


def prepare_empty_root(root: Path) -> Path:
    """Create the empty mountpoint skeleton required by Supervisor._bwrap_argv()."""
    for rel in _MOUNTPOINT_SKELETON:
        (root / rel).mkdir(parents=True, exist_ok=True)
    return root


def build_isolated_bwrap_argv(
    *,
    run_id: str,
    empty_root: Path,
    workspace_host: Path,
    venv_dir: Path,
    command: tuple[str, ...],
    env_allowlist: tuple[tuple[str, str], ...] = _DEFAULT_ENV_ALLOWLIST,
    memory_mb: int = 1024,
    pids: int = 128,
    workspace_mb: int = 256,
) -> list[str]:
    """Reuse Supervisor._bwrap_argv() for empty-root isolated execution."""
    extra_ro_binds = (
        ("/usr", "/usr"),
        ("/lib", "/lib"),
        ("/lib64", "/lib64"),
        ("/bin", "/bin"),
        ("/sbin", "/sbin"),
        (str(venv_dir.resolve()), "/opt/venv"),
    )
    spec = SandboxSpec(
        run_id=run_id,
        command=command,
        cwd="/workspace",
        memory_mb=memory_mb,
        pids=pids,
        workspace_mb=workspace_mb,
        env=env_allowlist,
        workspace_host=str(workspace_host.resolve()),
        runtime_root=str(empty_root.resolve()),
        extra_ro_binds=extra_ro_binds,
    )
    return Supervisor(spec, cgroup_root="/nonexistent-cgroup-not-used")._bwrap_argv()


def capture_l2_snapshot_binding(sm: Any) -> dict[str, Any] | None:
    """Capture the full fail-closed input closure binding for in-run L2 reuse.

    Returns ``None`` if any required input cannot be completely verified.
    """
    try:
        source_root = Path(sm._source_root()).resolve()
    except Exception:  # noqa: BLE001
        return None
    if not is_native_mutation_runner(sm.l2_runner, source_root=source_root):
        return None
    if getattr(sm.resolved_review, "target_kind", None) != "WORKING":
        return None

    diff_files = [str(f) for f in sm._executable_source_files()]
    if not diff_files or not any(adapter_for_path(f) for f in diff_files):
        return None

    review_ctx = mutation_review_context(
        source_root=source_root,
        base_sha=sm.resolved_review.base_sha,
        head_sha=sm.resolved_review.head_sha,
        git_diff=sm.resolved_review.git_diff,
    )
    if review_ctx is None:
        return None

    system_binds = _system_runtime_binds(review_root=source_root)
    if not system_binds:
        return None

    try:
        head_oid = resolve_git_ref("HEAD", source_root)
        index_tree_oid = write_tree(source_root)
        if not head_oid or not index_tree_oid:
            return None
        gate_cfg = sm._load_trusted_gate_config()
        test_section = gate_cfg["test"]
        if not isinstance(test_section, dict):
            return None
        skip_globs, include_globs = sm._trusted_mutation_globs(test_section)
    except Exception:  # noqa: BLE001
        return None

    also_copy = test_section.get("also_copy")
    if also_copy is not None and not isinstance(also_copy, list):
        return None
    admitted_paths = enumerate_worktree_closure_paths(source_root, also_copy)
    if admitted_paths is None:
        return None
    closure = _worktree_manifest_digest(source_root, admitted_paths)
    if closure is None:
        return None
    worktree_digest, file_count = closure

    runner_comp = hashlib.sha256(
        json.dumps(
            {
                "is_native_runner": True,
                "source_root": str(source_root),
                "diff_files": diff_files,
                "adapters": {f: adapter_for_path(f) for f in diff_files},
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    git_comp = hashlib.sha256(
        json.dumps(
            {
                "head_oid": head_oid,
                "index_tree_oid": index_tree_oid,
                "base_sha": sm.resolved_review.base_sha,
                "head_sha": sm.resolved_review.head_sha,
                "target_kind": sm.resolved_review.target_kind,
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    diff_comp = hashlib.sha256(
        json.dumps(
            {
                "review_context": review_ctx,
                "source_files": [p.as_posix() for p in sm.resolved_review.source_files],
                "diff_paths": list(sm.resolved_review.diff_paths or ()),
                "git_diff_sha256": hashlib.sha256(
                    (sm.resolved_review.git_diff or "").encode("utf-8")
                ).hexdigest(),
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    try:
        cfg_root = Path(sm._test_config_root()).resolve()
        outside_review = config_root_is_outside_review(cfg_root, source_root)
    except Exception:  # noqa: BLE001
        return None

    cfg_comp = hashlib.sha256(
        json.dumps(
            {
                "test_config_root": str(cfg_root),
                "outside_review": outside_review,
                "test_section": test_section,
                "skip_globs": list(skip_globs) if skip_globs is not None else None,
                "include_globs": list(include_globs) if include_globs is not None else None,
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    try:
        command = mutation_test_command(test_section)
    except ValueError:
        return None
    if not isinstance(command, list) or not (target_venv := isolated_target_venv(command)):
        return None
    runtime_binding = capture_runtime_env_binding(
        target_venv_dir=target_venv,
        forge_venv_dir=Path(sys.prefix),
        forge_src_dir=Path(__file__).resolve().parent.parent,
    )
    if runtime_binding is None:
        return None

    system_binding = _fingerprint_system_runtime(system_binds)
    if system_binding is None:
        return None

    components = {
        "runner_and_adapters": runner_comp,
        "git_head_and_index": git_comp,
        "selected_diff_and_review_context": diff_comp,
        "effective_trusted_test_config": cfg_comp,
        "worktree_and_test_files_closure": worktree_digest,
        "runtime_env_and_deps": runtime_binding["digest"],
        "system_runtime_mounts": system_binding,
    }
    full_digest = hashlib.sha256(json.dumps(components, sort_keys=True).encode("utf-8")).hexdigest()
    return {
        "snapshot_digest": full_digest,
        "components": components,
        "closure_file_count": file_count,
        "admitted_paths": admitted_paths,
        "system_runtime_binds": system_binds,
        "head_oid": head_oid,
        "index_tree_oid": index_tree_oid,
    }


@dataclass
class InRunL2SnapshotCache:
    """In-memory single-run cache for clean-round raw mutation carriers."""

    origin_round: int
    snapshot_digest: str
    components: dict[str, str]
    carrier: dict[str, Any]

    def clone_carrier(self) -> dict[str, Any]:
        return copy.deepcopy(self.carrier)


_INNER_MUTATION_SCRIPT = r"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, "/opt/forge_src")

in_path = Path(sys.argv[1])
out_path = Path(sys.argv[2])
payload = json.loads(in_path.read_text(encoding="utf-8"))

from code_forge.mutation import _resolve_mutmut_invocation, _result_records, run_mutation

ws_path = Path("/workspace")
baseline_cmd = list(payload["baseline_cmd"])
evidence = {}
kwargs = dict(payload.get("kwargs") or {})
kwargs["cwd"] = ws_path
kwargs["_evidence"] = evidence

audit = {
    "inner_cwd": os.getcwd(),
    "workspace_resolved": str(ws_path.resolve()),
    "baseline_cmd_rewritten": list(baseline_cmd),
    "results_cmd": None,
    "results_cwd": None,
    "results_rc": None,
    "results_sha256": None,
    "results_records": None,
    "results_parse_warnings": [],
    "mutants_dir_existed_at_results": False,
}

# Wrap _result_records in-process so we capture the exact mutmut results --all true
# output produced inside /workspace BEFORE _workspace.cleanup() deletes mutants/.
import code_forge.mutation as _mut_mod
_orig_result_records = _mut_mod._result_records

def _audited_result_records(stdout):
    records, warnings = _orig_result_records(stdout)
    audit["results_cwd"] = os.getcwd()
    audit["mutants_dir_existed_at_results"] = (ws_path / "mutants").is_dir()
    audit["results_sha256"] = hashlib.sha256(stdout.encode("utf-8")).hexdigest()
    audit["results_records"] = dict(records)
    audit["results_parse_warnings"] = list(warnings)
    audit["results_rc"] = 0
    return records, warnings

_mut_mod._result_records = _audited_result_records
try:
    inv = _resolve_mutmut_invocation(baseline_cmd, cwd=str(ws_path), env=dict(os.environ))
    if inv is not None:
        audit["results_cmd"] = list(inv) + ["results", "--all", "true"]
    findings, infra = run_mutation(
        payload["diff_files"],
        baseline_cmd,
        **kwargs,
    )
finally:
    _mut_mod._result_records = _orig_result_records

out_path.write_text(
    json.dumps({
        "schema": 1,
        "findings": [{
            "id": f.id,
            "fingerprint": f.fingerprint,
            "source": f.source,
            "disposition": f.disposition.value,
            "file": f.file,
            "line_range": f.line_range,
            "description": f.description,
        } for f in findings],
        "infra": list(infra),
        "evidence": evidence,
        "audit": audit,
    }, allow_nan=False),
    encoding="utf-8",
)
"""

_MAX_ISOLATED_OUTPUT_BYTES = 16 * 1024 * 1024
_MUTATION_FINDING_TEXT_FIELDS = ("id", "fingerprint", "source", "disposition", "file", "description")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError("duplicate isolated output field")
        obj[key] = val
    return obj


def _reject_json_constant(value: str) -> Any:
    raise ValueError("unsupported isolated output constant")


def _read_isolated_output(path: Path) -> dict[str, Any]:
    # Workspace files belong to the sandbox. Never follow links or block
    # opening a FIFO, even after the subprocess has exited successfully.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_ISOLATED_OUTPUT_BYTES:
            raise ValueError("unsupported isolated output file")
        data = fh.read(_MAX_ISOLATED_OUTPUT_BYTES + 1)
    if len(data) > _MAX_ISOLATED_OUTPUT_BYTES:
        raise ValueError("oversized isolated output")
    raw = json.loads(
        data.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_json_constant
    )
    if (
        type(raw) is not dict
        or raw.keys() != {"schema", "findings", "infra", "evidence", "audit"}
        or type(raw["schema"]) is not int
        or raw["schema"] != 1
        or type(raw["evidence"]) is not dict
        or type(raw["audit"]) is not dict
    ):
        raise ValueError("invalid isolated output envelope")
    return raw


def _decode_isolated_findings(rows: Any) -> list[StateFinding]:
    if type(rows) is not list or len(rows) > 100_000:
        raise ValueError("invalid isolated findings list")
    result = []
    for row in rows:
        if (
            type(row) is not dict
            or row.keys() != {*_MUTATION_FINDING_TEXT_FIELDS, "line_range"}
            or any(
                type(row[k]) is not str or len(row[k]) > 65_536 for k in _MUTATION_FINDING_TEXT_FIELDS
            )
            or row["source"] not in ("MUTANT", "INFRA")
            or row["file"] != ""
            or row["disposition"] not in ("CONFIRMED", "DISMISSED")
            or type(row["line_range"]) is not list
            or len(row["line_range"]) not in (0, 2)
            or any(type(n) is not int or n < 0 for n in row["line_range"])
        ):
            raise ValueError("invalid isolated finding")
        result.append(StateFinding(**{**row, "disposition": Disposition(row["disposition"])}))
    return result


def verify_isolated_results_parity(
    evidence: dict[str, Any],
    audit: dict[str, Any] | None,
) -> tuple[bool, str | None]:
    """Independently cross-check ``mutmut results --all true`` records & sha256 against native inventory."""
    if not isinstance(audit, dict):
        return False, "missing_isolated_audit"
    if audit.get("inner_cwd") != "/workspace" or audit.get("results_cwd") != "/workspace":
        return False, "results_cwd_not_workspace"
    if audit.get("mutants_dir_existed_at_results") is not True:
        return False, "mutants_dir_missing_at_results"
    if audit.get("results_rc") != 0:
        return False, "results_rc_nonzero"
    if audit.get("results_parse_warnings"):
        return False, "results_parse_warnings_present"
    inv = evidence.get("inventory")
    rec = audit.get("results_records")
    if not isinstance(inv, dict) or not inv or not isinstance(rec, dict):
        return False, "empty_or_invalid_inventory_or_results"
    if rec != inv:
        return False, "results_records_mismatch_inventory"
    ev_sha = evidence.get("results_sha256")
    au_sha = audit.get("results_sha256")
    if not isinstance(ev_sha, str) or not ev_sha or ev_sha != au_sha:
        return False, "results_sha256_mismatch"
    return True, None


def _terminate_isolated_process_group(proc: Any) -> bool:
    """Ensure the isolated process group and all children have exited before returning."""
    import signal
    import subprocess as _sp

    if proc is None:
        return True
    if proc.poll() is not None:
        return True
    pgid = proc.pid
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            break
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5.0)
            if proc.poll() is not None:
                return True
        except _sp.TimeoutExpired:
            continue
    return proc.poll() is not None


def _python_runtime_binds(
    empty_root: Path, protected_roots: tuple[Path, ...]
) -> tuple[tuple[str, str], ...]:
    """Expose only the running Forge interpreter's non-system bin/lib at their real paths."""
    base = Path(sys.base_prefix).resolve(strict=True)
    base_python = Path(os.path.abspath(sys._base_executable))
    alias = base_python.parent.parent
    if base.is_relative_to("/usr") and alias.is_relative_to("/usr"):
        return ()
    if (
        alias.resolve(strict=True) != base
        or base == Path.home().resolve()
        or not base_python.resolve().is_relative_to(base / "bin")
        or not (base / "lib" / ("python%d.%d" % sys.version_info[:2]) / "os.py").is_file()
    ):
        raise ValueError("unrecognized isolated Python runtime prefix")
    reserved = tuple(Path("/") / p for p in (*_MOUNTPOINT_SKELETON, "opt/forge_venv", "opt/forge_src"))
    for protected in (*reserved, *(p.resolve() for p in protected_roots)):
        if any(
            root.is_relative_to(protected) or protected.is_relative_to(root) for root in (base, alias)
        ):
            raise ValueError("isolated Python runtime overlaps protected paths")
    if alias != base:
        if alias.is_relative_to(base) or base.is_relative_to(alias):
            raise ValueError("isolated Python alias overlaps its target")
        # uv can put the minor-version alias (not the real versioned prefix)
        # in both pyvenv.cfg and the venv interpreter's absolute symlink.
        alias_mount = empty_root / alias.relative_to("/")
        alias_mount.parent.mkdir(parents=True, exist_ok=True)
        alias_mount.symlink_to(base, target_is_directory=True)
    mounts = []
    for name in ("bin", "lib", "lib64"):
        directory = base / name
        if directory.is_dir():
            if not directory.resolve().is_relative_to(base):
                raise ValueError("isolated Python runtime directory escapes its prefix")
            (empty_root / directory.relative_to("/")).mkdir(parents=True, exist_ok=True)
            mounts.append((str(directory), str(directory)))
    return tuple(mounts)


def run_mutation_isolated_bwrap(
    *,
    run_id: str,
    empty_root: Path,
    workspace_host: Path,
    target_venv_dir: Path,
    forge_venv_dir: Path,
    forge_src_dir: Path,
    diff_files: list[str],
    baseline_cmd: list[str],
    mutation_kwargs: dict[str, Any],
    evidence_out: dict[str, Any] | None = None,
    timeout_s: float = 360.0,
    review_root: Path | None = None,
    expected_system_binds: tuple[tuple[str, str], ...] | None = None,
) -> tuple[list[Any], list[str], dict[str, Any]]:
    """Run ``code_forge.mutation.run_mutation`` inside an isolated ``bwrap`` sandbox.

    Guarantees:
    - Launches in a dedicated host process group (`start_new_session=True`) alongside
      bwrap `--die-with-parent --unshare-pid`.
    - Waits for the isolated process and all sandboxed children to terminate before
      returning (`child_cleanup_confirmed`), even on timeout or error.
    - Reads output and verifies `mutmut results --all true` parity against `inventory`
      before returning (`results_parity_ok`).
    """
    import json as _json
    import subprocess as _sp
    import time as _time

    prepare_empty_root(empty_root)
    for rel in ("opt/venv", "opt/forge_venv", "opt/forge_src"):
        (empty_root / rel).mkdir(parents=True, exist_ok=True)

    # A venv may point to a hosted Python outside /usr. Do not derive a
    # same-path mount from project-controlled test commands or pyvenv.cfg.
    protected_roots = (workspace_host, forge_src_dir, empty_root)
    if review_root is not None:
        protected_roots += (review_root,)
    try:
        runtime_binds = _python_runtime_binds(empty_root, protected_roots)
    except (OSError, ValueError):
        return (
            [],
            ["bwrap isolated mutation: unsupported Python runtime layout"],
            {
                "isolated_ok": False,
                "child_cleanup_confirmed": True,
                "failure_reason": "unsupported_python_runtime",
            },
        )

    system_binds = _system_runtime_binds(review_root=review_root)
    if not system_binds or (expected_system_binds is not None and system_binds != expected_system_binds):
        return (
            [],
            ["bwrap isolated mutation: unbound system runtime"],
            {
                "isolated_ok": False,
                "child_cleanup_confirmed": True,
                "failure_reason": "unbound_system_runtime",
            },
        )

    target_venv_resolved = target_venv_dir.resolve()
    rewritten_cmd = list(baseline_cmd)
    launcher = _isolated_launcher(rewritten_cmd)
    if launcher is None or launcher.parent.resolve().parent != target_venv_resolved:
        return (
            [],
            ["bwrap isolated mutation: unsupported baseline launcher"],
            {
                "isolated_ok": False,
                "child_cleanup_confirmed": True,
                "failure_reason": "unsupported_baseline_launcher",
            },
        )
    rewritten_cmd[0] = str(Path("/opt/venv/bin") / launcher.name)

    in_file = workspace_host / ".forge_l2_iso_in.json"
    out_file = workspace_host / ".forge_l2_iso_out.json"
    clean_kwargs = {k: v for k, v in mutation_kwargs.items() if k not in ("cwd", "_evidence")}
    in_file.write_text(
        _json.dumps(
            {
                "diff_files": list(diff_files),
                "baseline_cmd": rewritten_cmd,
                "kwargs": clean_kwargs,
            }
        ),
        encoding="utf-8",
    )

    inner_cmd = (
        "/opt/forge_venv/bin/python",
        "-c",
        _INNER_MUTATION_SCRIPT,
        "/workspace/.forge_l2_iso_in.json",
        "/workspace/.forge_l2_iso_out.json",
    )
    extra_ro_binds = (
        *system_binds,
        *runtime_binds,
        (str(target_venv_resolved), "/opt/venv"),
        (str(forge_venv_dir.resolve()), "/opt/forge_venv"),
        (str(forge_src_dir.resolve()), "/opt/forge_src"),
    )
    env_allowlist = (
        ("HOME", "/tmp"),  # noqa: S108 - sandbox-internal mount
        ("TMPDIR", "/tmp"),  # noqa: S108 - sandbox-internal mount
        ("PYTHONDONTWRITEBYTECODE", "1"),
        ("PATH", "/opt/venv/bin:/opt/forge_venv/bin:/usr/bin:/bin"),
    )
    spec = SandboxSpec(
        run_id=run_id,
        command=inner_cmd,
        cwd="/workspace",
        memory_mb=2048,
        pids=256,
        workspace_mb=512,
        env=env_allowlist,
        workspace_host=str(workspace_host.resolve()),
        runtime_root=str(empty_root.resolve()),
        extra_ro_binds=extra_ro_binds,
    )
    bwrap_argv = Supervisor(spec, cgroup_root="/nonexistent-cgroup-not-used")._bwrap_argv()
    t0 = _time.monotonic()
    proc = None
    stdout_str = ""
    stderr_str = ""
    launch_err: str | None = None
    timed_out = False
    try:
        proc = _sp.Popen(
            bwrap_argv,
            stdin=_sp.DEVNULL,
            stdout=_sp.PIPE,
            stderr=_sp.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        try:
            stdout_str, stderr_str = proc.communicate(timeout=timeout_s)
        except _sp.TimeoutExpired:
            timed_out = True
            _terminate_isolated_process_group(proc)
            if proc.stdout:
                stdout_str = proc.stdout.read() or ""
            if proc.stderr:
                stderr_str = proc.stderr.read() or ""
    except (OSError, _sp.SubprocessError) as exc:
        launch_err = f"{type(exc).__name__}: {exc}"
    finally:
        cleanup_confirmed = _terminate_isolated_process_group(proc)

    bwrap_ms = round((_time.monotonic() - t0) * 1000.0, 2)
    rc = proc.returncode if proc is not None else -1
    meta: dict[str, Any] = {
        "isolated": True,
        "isolated_ok": False,
        "child_cleanup_confirmed": cleanup_confirmed,
        "timed_out": timed_out,
        "launch_error": launch_err,
        "bwrap_rc": rc,
        "bwrap_wall_ms": bwrap_ms,
        "bwrap_argv": bwrap_argv[:-2] + ["<python-c-inner>"],
        "unshare_net": "--unshare-net" in bwrap_argv,
        "stderr_tail": (stderr_str or "").strip()[-600:],
        "stdout_tail": (stdout_str or "").strip()[-300:],
    }
    if launch_err is not None or timed_out or not cleanup_confirmed or rc != 0:
        reason = launch_err or ("timeout" if timed_out else f"rc={rc}")
        meta["failure_reason"] = reason
        return [], [f"bwrap isolated mutation failed ({reason}): {meta['stderr_tail']}"], meta

    meta["isolated_proc_ok"] = True
    # Invalid result data is not a launch failure. Do not re-execute the
    # reviewed code on the host in response to a rejected sandbox receipt.
    meta["isolated_ok"] = True
    try:
        raw = _read_isolated_output(out_file)
        raw_ev = raw["evidence"]
        raw_audit = raw["audit"]
        parity_ok, parity_reason = verify_isolated_results_parity(raw_ev, raw_audit)
        meta["audit"] = raw_audit
        meta["results_parity_ok"] = parity_ok
        meta["results_parity_error"] = parity_reason
        if not parity_ok:
            return [], ["bwrap isolated mutation output failed results parity"], meta
        infra = raw["infra"]
        if type(infra) is not list or any(type(msg) is not str or len(msg) > 65_536 for msg in infra):
            raise ValueError("invalid isolated infrastructure messages")
        findings = _decode_isolated_findings(raw["findings"])
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        meta["failure_reason"] = f"output_decode_error:{type(exc).__name__}"
        meta["output_schema_valid"] = False
        return [], ["bwrap isolated mutation output rejected"], meta

    meta["output_schema_valid"] = True
    if isinstance(evidence_out, dict):
        evidence_out.update(raw_ev)
    return findings, infra, meta
