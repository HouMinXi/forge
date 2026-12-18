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
import importlib.metadata
import json
import os
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .gate_check import config_root_is_outside_review
from .git import resolve_git_ref, write_tree
from .mutation import is_native_mutation_runner
from .mutation_dispatch import adapter_for_path
from .mutation_engines.isolate import SandboxSpec, Supervisor
from .mutation_findings import mutation_review_context

_EXCLUDED_RUNTIME_FILES = {
    ".code-forge/state.json",
    ".code-forge/state.json.lock",
    ".code-forge/ledger.jsonl",
    ".code-forge/ledger.jsonl.lock",
    ".code-forge/forge.lock",
    ".code-forge/code-forge.lock",
    ".code-forge/mutation-owner.lock",
    ".code-forge/local_assertion_report.json",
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
            proc = subprocess.run(
                ["git", "ls-files", "-z", *kinds, "--exclude-standard"],
                cwd=source_root,
                capture_output=True,
                check=False,
                timeout=30,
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


def hash_worktree_closure(
    source_root: Path,
    extra_paths: list[str] | None = None,
) -> tuple[str, int] | None:
    """Hash tracked and untracked files, including Git-ignored test inputs.

    Returns ``None`` (fail-closed) if the closure cannot be completely enumerated
    and read, including symlinks, other non-regular entries, unreadable files, or
    git enumeration failures.
    """
    rel_paths = enumerate_worktree_closure_paths(source_root, extra_paths)
    if rel_paths is None:
        return None

    records: list[list[object]] = []
    for rel_posix in rel_paths:
        full = source_root / rel_posix
        try:
            st = os.lstat(full)
        except FileNotFoundError:
            records.append(["missing", rel_posix])
            continue
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            # A link's text is not a binding of what a test reads.
            return None
        if stat.S_ISREG(st.st_mode):
            try:
                data = full.read_bytes()
            except OSError:
                return None
            records.append(
                [
                    "file",
                    rel_posix,
                    int(st.st_mode & 0o7777),
                    len(data),
                    hashlib.sha256(data).hexdigest(),
                ]
            )
        else:
            # Fail-closed on sockets, FIFOs, device nodes, or unexpected directories.
            return None

    digest = hashlib.sha256(
        json.dumps(records, separators=(",", ":"), sort_keys=False).encode("utf-8")
    ).hexdigest()
    return digest, len(records)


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


def capture_runtime_env_binding(
    *,
    python_executable: str | Path | None = None,
    venv_dir: Path | None = None,
    key_packages: tuple[str, ...] = ("pytest", "mutmut", "pyyaml"),
) -> dict[str, Any] | None:
    """Bind host interpreter (/usr), venv metadata, and key dependency versions.

    Returns ``None`` (fail-closed) whenever any required runtime signal cannot
    be read or verified.
    """
    try:
        exe = Path(python_executable if python_executable is not None else sys.executable)
        exe_real = exe.resolve(strict=True)
        exe_stat = os.stat(exe_real)
        exe_sha = _sha256_file(exe_real)
        if exe_sha is None:
            return None

        resolved_venv = Path(venv_dir if venv_dir is not None else sys.prefix).resolve(strict=True)
        pyvenv_cfg = resolved_venv / "pyvenv.cfg"
        pyvenv_sha = _sha256_file(pyvenv_cfg) if pyvenv_cfg.exists() else None
        if resolved_venv != Path(sys.base_prefix).resolve() and pyvenv_sha is None:
            return None

        dist_records = sorted(
            {
                (
                    (dist.metadata.get("Name") or "").lower(),
                    str(dist.version or ""),
                )
                for dist in importlib.metadata.distributions()
                if dist.metadata.get("Name")
            }
        )
        if not dist_records:
            return None

        key_pkg_map: dict[str, str] = {}
        for pkg in key_packages:
            try:
                ver = importlib.metadata.version(pkg)
            except importlib.metadata.PackageNotFoundError:
                return None
            key_pkg_map[pkg] = ver

        os_rel = Path("/usr/lib/os-release")
        os_rel_sha = _sha256_file(os_rel) if os_rel.is_file() else None

        payload = {
            "python_executable": str(exe),
            "python_realpath": str(exe_real),
            "python_size": int(exe_stat.st_size),
            "python_sha256": exe_sha,
            "python_version": sys.version,
            "prefix": str(resolved_venv),
            "base_prefix": str(Path(sys.base_prefix).resolve()),
            "pyvenv_cfg_sha256": pyvenv_sha,
            "os_release_sha256": os_rel_sha,
            "key_packages": key_pkg_map,
            "distributions_sha256": hashlib.sha256(
                json.dumps(dist_records, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "distribution_count": len(dist_records),
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return {"digest": digest, "details": payload}
    except Exception:  # noqa: BLE001 - fail-closed on any runtime probe error
        return None


def _validate_rel_parts(rel_posix: str) -> list[str]:
    parts = rel_posix.split("/")
    if any(part.lower() in {"", ".", "..", ".git"} or "\\" in part for part in parts):
        raise ValueError(f"unsupported working tree entry: {rel_posix!r}")
    return parts


def materialize_working_subset(
    source_root: Path,
    admitted_rel_paths: list[str],
    dest: Path,
) -> dict[str, str]:
    """Materialize admitted WORKING-tree bytes into ``dest`` (1:1 with hashed set).

    Preserves working-tree bytes, uses exclusive ``"xb"`` writes, preserves
    executable bit (``0o755``), and rejects absolute/escaping symlinks or
    unsupported entry types.
    """
    source_root = source_root.resolve()
    dest = dest.resolve()
    file_hashes: dict[str, str] = {}
    links: list[tuple[Path, str]] = []

    for rel in sorted(set(admitted_rel_paths)):
        parts = _validate_rel_parts(rel)
        src = source_root.joinpath(*parts)
        dst = dest.joinpath(*parts)
        try:
            st = os.lstat(src)
        except FileNotFoundError:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(src)
            if len(target.encode("utf-8", "surrogateescape")) > 4096:
                raise ValueError(f"unsupported link target: {rel}")
            links.append((dst, target))
            file_hashes[rel] = "symlink:" + hashlib.sha256(target.encode("utf-8")).hexdigest()
        elif stat.S_ISREG(st.st_mode):
            raw = src.read_bytes()
            with dst.open("xb") as handle:
                handle.write(raw)
            mode_tag = "100755" if (st.st_mode & 0o111) else "100644"
            if mode_tag == "100755":
                dst.chmod(0o755)
            file_hashes[rel] = f"{mode_tag}:{hashlib.sha256(raw).hexdigest()}"
        else:
            raise ValueError(f"unsupported working tree entry type: {rel}")

    for path, target in links:
        if Path(target).is_absolute():
            raise ValueError(f"absolute working link: {path.relative_to(dest)!s}")
        path.symlink_to(target)
    for path, _ in links:
        if not path.resolve().is_relative_to(dest):
            raise ValueError(f"working link leaves the snapshot: {path.relative_to(dest)!s}")
    return file_hashes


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

    try:
        head_oid = resolve_git_ref("HEAD", source_root)
        index_tree_oid = write_tree(source_root)
        if not head_oid or not index_tree_oid:
            return None
        gate_cfg = sm._load_trusted_gate_config()
        test_section = gate_cfg["test"]
        skip_globs, include_globs = sm._trusted_mutation_globs(test_section)
    except Exception:  # noqa: BLE001
        return None

    also_copy = test_section.get("also_copy")
    if also_copy is not None and not isinstance(also_copy, list):
        return None
    admitted_paths = enumerate_worktree_closure_paths(source_root, also_copy)
    if admitted_paths is None:
        return None
    closure = hash_worktree_closure(source_root, also_copy)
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

    runtime_binding = capture_runtime_env_binding()
    if runtime_binding is None:
        return None

    components = {
        "runner_and_adapters": runner_comp,
        "git_head_and_index": git_comp,
        "selected_diff_and_review_context": diff_comp,
        "effective_trusted_test_config": cfg_comp,
        "worktree_and_test_files_closure": worktree_digest,
        "runtime_env_and_deps": runtime_binding["digest"],
    }
    full_digest = hashlib.sha256(
        json.dumps(components, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        "snapshot_digest": full_digest,
        "components": components,
        "closure_file_count": file_count,
        "admitted_paths": admitted_paths,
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
