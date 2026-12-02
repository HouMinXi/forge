"""Controlled-input preparation for explicitly declared legacy native runs."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from code_forge.mutation_engines import isolate

PROOF_CLASS = "legacy-controlled-1.0"
EVIDENCE_MOUNT = "/native-evidence"
_SOURCE_LIMIT = 1024 * 1024


class ControlledInputError(ValueError):
    """The declared legacy input cannot be admitted."""


def _source_bytes(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ControlledInputError(
            "legacy-controlled-source-unavailable: declared test is not a regular file"
        )
    with path.open("rb") as stream:
        data = stream.read(_SOURCE_LIMIT + 1)
    if len(data) > _SOURCE_LIMIT:
        raise ControlledInputError(
            "legacy-controlled-source-unavailable: declared test exceeds the input limit"
        )
    return data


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
    """Freeze one declared test and an empty cache before the phase starts."""
    from code_forge._mutation_native_compat import declared_assertion_target

    target = declared_assertion_target(declaration)
    if not isinstance(target, dict):
        raise ControlledInputError("legacy-controlled-declaration: exactly one target test is required")  # noqa: TRY004 - declaration refusal
    test_source = target["test_source"]
    original = Path(repo_root) / test_source
    data = _source_bytes(original)
    if hashlib.sha256(data).hexdigest() != target["test_sha256"]:
        raise ControlledInputError("legacy-controlled-source-mismatch: declared test bytes differ")
    host_root = evidence_dir.parent / ("controlled-" + phase)
    input_root = host_root / "input"
    cache = host_root / "cache"
    if host_root.exists():
        raise ControlledInputError("legacy-controlled-reuse: phase input directory already exists")
    copied = input_root / test_source
    copied.parent.mkdir(parents=True, mode=0o700)
    cache.mkdir(parents=True, mode=0o700)
    copied.write_bytes(data)
    if any(cache.iterdir()):
        raise ControlledInputError("legacy-controlled-cache: cache is not empty")
    payload_env = controlled_environment(run_env)
    binding = {
        "proof_class": PROOF_CLASS,
        "source_root": "/input",
        "test_source": test_source,
        "test_sha256": target["test_sha256"],
        "input_destination": "/input",
        "cache_path": "/cache",
        "cache_destination": "/cache",
        "pytest_argv": ["-p", "no:cacheprovider", "--rootdir=/input", "/input/" + target["nodeid"]],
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
    alias_prefix = Path(os.readlink(python)).parents[1] if python.is_symlink() else real_prefix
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
