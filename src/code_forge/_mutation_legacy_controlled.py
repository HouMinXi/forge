"""Controlled-input preparation for explicitly declared legacy native runs."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from code_forge.mutation_engines import isolate

PROOF_CLASS = "legacy-controlled-1.0"
EVIDENCE_MOUNT = "/native-evidence"


class ControlledInputError(ValueError):
    """The declared legacy input cannot be admitted."""


def _source_bytes(project: Path, name: str, *, role: str, limit: int, remaining: int) -> bytes:
    path = project / name
    try:
        if not path.resolve().is_relative_to(project):
            raise ControlledInputError(
                f"legacy-controlled-source-unavailable: declared {role} is outside the project"
            )
        if path.is_symlink() or not path.is_file():
            raise ControlledInputError(
                f"legacy-controlled-source-unavailable: declared {role} is not a regular file"
            )
        budget = min(limit, remaining)
        # Refuse an already oversized file without opening it; still bound the
        # actual read in case its size changes between the check and the read.
        if path.stat().st_size > budget:
            _refuse_source_size(role, limit=limit, remaining=remaining)
        with path.open("rb") as stream:
            data = stream.read(budget + 1)
        if len(data) > budget:
            _refuse_source_size(role, limit=limit, remaining=remaining)
    except OSError as exc:
        raise ControlledInputError(
            f"legacy-controlled-source-unavailable: could not read declared {role}"
        ) from exc
    return data


def _refuse_source_size(role: str, *, limit: int, remaining: int) -> None:
    if remaining < limit:
        raise ControlledInputError(
            "legacy-controlled-source-limit: declared original and test files exceed the combined limit"
        )
    raise ControlledInputError(
        f"legacy-controlled-source-limit: declared {role} exceeds the per-file limit"
    )


def controlled_environment(run_env: dict) -> dict:
    env = dict(run_env)
    env.pop("FORGE_MUTMUT_NATIVE_EXEC", None)
    env["PYTHONPATH"] = "/opt/forge-src:/workspace/src"
    env["PYTHONPYCACHEPREFIX"] = "/cache"
    env["HOME"] = "/workspace"
    return env


def prepare_controlled_input(
    repo_root: str, run_env: dict, declaration: str, phase: str, *, evidence_dir: Path
) -> dict:
    """Freeze the declared test sources and an empty cache before the phase starts."""
    from code_forge._mutation_native_compat import _LIMITS, validate_native_exec_declaration

    validated = validate_native_exec_declaration(declaration)
    if validated is None:
        raise ControlledInputError("legacy-controlled-declaration: a declaration is required")
    entries = validated["tests"]
    target = next(entry for entry in entries if entry["role"] == "target")
    project = Path(repo_root).resolve()
    remaining = _LIMITS["original_and_test_bytes"]
    original = _source_bytes(
        project,
        target["target_source"],
        role="original",
        limit=_LIMITS["original_bytes"],
        remaining=remaining,
    )
    remaining -= len(original)
    sources: dict[str, bytes] = {}
    for entry in entries:
        filename = entry["test_source"]
        if entry["nodeid"].split("::", 1)[0] != filename:
            raise ControlledInputError(
                "legacy-controlled-node-mismatch: test is not in its declared file"
            )
        if filename not in sources:
            sources[filename] = _source_bytes(
                project,
                filename,
                role="test",
                limit=_LIMITS["test_source_bytes"],
                remaining=remaining,
            )
            remaining -= len(sources[filename])
        if hashlib.sha256(sources[filename]).hexdigest() != entry["test_sha256"]:
            raise ControlledInputError("legacy-controlled-source-mismatch: declared test bytes differ")
    host_root = evidence_dir.parent / ("controlled-" + phase)
    input_root = host_root / "input"
    cache = host_root / "cache"
    if host_root.exists():
        raise ControlledInputError("legacy-controlled-reuse: phase input directory already exists")
    for filename, data in sources.items():
        copied = input_root / filename
        copied.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        copied.write_bytes(data)
    cache.mkdir(parents=True, mode=0o700)
    if any(cache.iterdir()):
        raise ControlledInputError("legacy-controlled-cache: cache is not empty")
    payload_env = controlled_environment(run_env)
    binding = {
        "proof_class": PROOF_CLASS,
        "source_root": "/input",
        "test_source": target["test_source"],
        "test_sha256": target["test_sha256"],
        "input_destination": "/input",
        "cache_path": "/cache",
        "cache_destination": "/cache",
        "pytest_argv": [
            "-p",
            "no:cacheprovider",
            "--rootdir=/input",
            *("/input/" + entry["nodeid"] for entry in entries),
        ],
    }
    return {
        "binding": binding,
        "workspace": str(Path(repo_root).absolute()),
        "input_root": input_root,
        "evidence_dir": evidence_dir,
        "cache": cache,
        "env": payload_env,
        "nodeid": target["nodeid"],
    }


def controlled_argv(argv: list[str], controlled: dict, phase: str) -> list[str]:
    """Use the existing bwrap builder while retaining run_owned_command."""
    forge_src = Path(__file__).resolve().parents[1]
    argv = list(argv)
    python = Path(argv[0])
    if not python.is_absolute():
        python = Path(controlled["workspace"]) / python
    real_prefix = python.resolve().parents[1]
    alias_prefix = (
        Path(os.path.abspath(python.parent / os.readlink(python))).parents[1]
        if python.is_symlink()
        else real_prefix
    )
    ro_binds = [
        (str(controlled["input_root"]), "/input"),
        (str(forge_src), "/opt/forge-src"),
        (str(python.parents[1]), str(python.parents[1])),
        (str(real_prefix), str(real_prefix)),
    ]
    if str(alias_prefix) != str(real_prefix):
        ro_binds.append((str(real_prefix), str(alias_prefix)))
    try:
        relative = Path(argv[0]).absolute().relative_to(controlled["workspace"])
    except ValueError:
        pass
    else:
        argv[0] = "/workspace/" + relative.as_posix()
    if phase == "baseline":
        argv = [
            "/bin/sh",
            "-c",
            "cache=$(mktemp -d /cache/attempt-XXXXXX) || exit 1; "
            'export PYTHONPYCACHEPREFIX="$cache"; exec "$@"',
            "legacy-controlled-baseline",
            *argv,
        ]
    spec = isolate.SandboxSpec(
        run_id="legacy-controlled-%s-%d-%d" % (phase, os.getpid(), os.getppid()),
        command=tuple(argv),
        cwd="/workspace",
        memory_mb=512,
        pids=64,
        workspace_mb=256,
        env=tuple(sorted(controlled["env"].items())),
        workspace_host=controlled["workspace"],
        extra_ro_binds=tuple(ro_binds),
        extra_rw_binds=(
            (str(controlled["cache"]), "/cache"),
            (str(controlled["evidence_dir"]), EVIDENCE_MOUNT),
        ),
    )
    supervisor = isolate.Supervisor(spec, "/sys/fs/cgroup")
    return supervisor._bwrap_argv()
