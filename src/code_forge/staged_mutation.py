# SPDX-License-Identifier: Apache-2.0
"""Measure the commit candidate without running tests in the author's checkout."""

import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import BaselineResolutionError
from .gate_check import GateNotFound, load_trusted_gate_config
from .git import git_diff, repository_root, resolve_git_ref, write_tree
from .mutation import _is_test_path, _mutation_outcome
from .mutation_dispatch import adapter_for_path
from .mutation_findings import (
    apply_mutation_ledger_dispositions,
    decode_mutation_survivor_details,
    is_mutation_survivor,
    mutation_review_context,
)


class StagedMutationError(ValueError):
    """A staged measurement cannot authorize this commit."""


class StagedGitUnavailable(StagedMutationError):
    """The git executable required for staged measurement is unavailable."""


@dataclass(frozen=True)
class StagedMeasurement:
    base: str
    tree: str
    root: Path
    measured: bool
    skip_reason: str = ""

    def check_current(self) -> None:
        if resolve_git_ref("HEAD", self.root) != self.base or write_tree(self.root) != self.tree:
            raise StagedMutationError("HEAD or the index changed during staged mutation; retry")


def _git(root: Path, *args: str) -> bytes:
    from .git import git_subprocess_env

    result = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        check=False,
        timeout=60,
        env=git_subprocess_env(),
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise StagedMutationError(f"git {args[0]} failed: {detail}")
    return result.stdout


def _snapshot(root: Path, tree: str, dest: Path) -> None:
    # Checkout filters and archive attributes can change or omit the reviewed bytes.
    records = _git(root, "ls-tree", "-rz", "--full-tree", tree).split(b"\0")[:-1]
    entries = []
    for record in records:
        metadata, name = record.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        parts = os.fsdecode(name).split("/")
        if any(part.lower() in {"", ".", "..", ".git"} or "\\" in part for part in parts):
            raise StagedMutationError(f"unsupported staged tree entry: {os.fsdecode(name)!r}")
        path = dest.joinpath(*parts)
        if mode == b"160000" and kind == b"commit":
            # The superproject records a commit, not the submodule's file bytes.
            path.mkdir(parents=True, exist_ok=True)
            continue
        if kind != b"blob" or mode not in (b"100644", b"100755", b"120000"):
            raise StagedMutationError(f"unsupported staged tree entry: {os.fsdecode(name)!r}")
        entries.append((mode, oid, path))
    links = []
    with tempfile.TemporaryFile(dir=dest.parent) as blobs:
        from .git import git_subprocess_env

        result = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=root,
            input=b"".join(o + b"\n" for _, o, _ in entries),
            stdout=blobs,
            stderr=subprocess.PIPE,
            check=False,
            timeout=60,
            env=git_subprocess_env(),
        )
        if result.returncode != 0:
            raise StagedMutationError("could not read staged blobs")
        blobs.seek(0)
        for mode, oid, path in entries:
            header = blobs.readline(256).split()
            if len(header) != 3 or header[:2] != [oid, b"blob"] or not header[2].isdigit():
                raise StagedMutationError("could not verify staged blob identity")
            size = int(header[2])
            path.parent.mkdir(parents=True, exist_ok=True)
            if mode == b"120000":
                if size > 4096:
                    raise StagedMutationError(f"unsupported link target: {path.relative_to(dest)!s}")
                links.append((path, os.fsdecode(blobs.read(size))))
            else:
                with path.open("xb") as handle:
                    while size:
                        chunk = blobs.read(min(size, 65536))
                        if not chunk:
                            raise StagedMutationError("truncated staged blob")
                        handle.write(chunk)
                        size -= len(chunk)
                if mode == b"100755":
                    path.chmod(0o755)
            if blobs.read(1) != b"\n":
                raise StagedMutationError("truncated staged blob record")
        if blobs.read(1):
            raise StagedMutationError("unexpected extra staged blob data")
    # No file writes follow links, and all link chains must stay inside the snapshot.
    for path, target in links:
        if Path(target).is_absolute():
            raise StagedMutationError(f"absolute staged link: {path.relative_to(dest)!s}")
        path.symlink_to(target)
    for path, _ in links:
        if not path.resolve().is_relative_to(dest):
            raise StagedMutationError(f"staged link leaves the snapshot: {path.relative_to(dest)!s}")


def measure_index(
    cwd: Path,
    *,
    config_root: Path | None = None,
    timeout: int | None = None,
) -> StagedMeasurement:
    """Require complete native evidence for applicable staged Python changes."""
    from .mutation import run_mutation
    from .mutation_config import (
        DEFAULT_MUTATION_TIMEOUT,
        mutation_baseline_timeout,
        mutation_test_command,
        validate_mutation_timeout,
    )

    try:
        root = repository_root(cwd).resolve()
        base = resolve_git_ref("HEAD", root)
        tree = write_tree(root)
        if tree is None:
            raise StagedMutationError("cannot freeze the Git index")
        names = _git(
            root,
            "diff-tree",
            "-r",
            "--no-renames",
            "--name-only",
            "-z",
            "--diff-filter=ACMT",
            base,
            tree,
            "--",
        )
        python = [
            name
            for raw in names.split(b"\0")
            if raw
            if adapter_for_path(name := os.fsdecode(raw)) == "python-mutmut"
        ]
        subject = StagedMeasurement(base, tree, root, False, "no staged Python changes")
        if not python:
            subject.check_current()
            return subject
        # Only baseline or explicitly external policy can authorize exclusions.
        try:
            config = load_trusted_gate_config(
                config_root=config_root or root,
                source_root=root,
                base_sha=base,
                allow_untracked=False,
            )["test"]
        except GateNotFound:
            # A default test-only diff needs no project command. With a trusted
            # config present its include globs can opt those files back in.
            if all(_is_test_path(name, cwd=root) for name in python):
                subject.check_current()
                return StagedMeasurement(base, tree, root, False, "only test paths changed")
            raise
        except ValueError as exc:
            # A trusted gate.yaml that exists but cannot authorize a measurement
            # (no test section, an invalid document, a refused config root) is a
            # configuration error, not a crash: report it as a staged measurement
            # refusal so the caller's exit-code contract still holds.
            raise StagedMutationError(str(exc)) from exc
        command = mutation_test_command(config)
        skip = config.get("mutation_skip_globs")
        include = config.get("mutation_include_globs")
        selected = [name for name in python if not _is_test_path(name, skip, include, root)]
        if not selected:
            subject.check_current()
            reason = (
                "only test paths changed"
                if skip is None and include is None
                else "all staged Python files excluded by trusted policy"
            )
            return StagedMeasurement(base, tree, root, False, reason)
        timeout = (
            config.get("mutation_timeout_seconds", DEFAULT_MUTATION_TIMEOUT)
            if timeout is None
            else timeout
        )
        validate_mutation_timeout(timeout)
        diff = git_diff(base, tree, [], root)
        context = mutation_review_context(source_root=root, base_sha=base, head_sha=base, git_diff=diff)
        with tempfile.TemporaryDirectory(prefix="forge-staged-") as temp:
            parent = Path(temp).resolve()
            if parent.is_relative_to(root):
                raise StagedMutationError("temporary directory must be outside the reviewed checkout")
            dest = parent / "project"
            dest.mkdir()
            _snapshot(root, tree, dest)
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            env["GIT_CEILING_DIRECTORIES"] = str(parent)
            memory_mb = config.get("mutation_memory_limit_mb")
            evidence = {}
            findings, infra = run_mutation(
                selected,
                command,
                cwd=dest,
                timeout=timeout,
                baseline_timeout=mutation_baseline_timeout(config),
                also_copy=config.get("also_copy"),
                max_children=config.get("mutation_max_children"),
                memory_limit_bytes=memory_mb * 1024**2 if memory_mb is not None else None,
                mutation_skip_globs=skip,
                mutation_include_globs=include,
                _evidence=evidence,
                _subprocess_env=env,
            )
        subject.check_current()
        outcome = _mutation_outcome(findings, infra, evidence, review_context=context)
        decoded = decode_mutation_survivor_details(
            outcome,
            review_context=context,
            include_timeout_diagnostics=True,
        )
        if decoded is None or evidence.get("baseline_passed") is not True:
            message = outcome["message"] or "no valid completed mutation measurement"
            if (
                outcome["status"] == "done"
                and outcome["completed_measurement"] is True
                and outcome["inventory"] == {}
            ):
                message = "no mutant inventory was produced; staged mutation is not verified"
            raise StagedMutationError(message)
        if any(not is_mutation_survivor(finding) for finding in decoded):
            raise StagedMutationError("staged mutation did not settle all mutants")
        apply_mutation_ledger_dispositions(
            decoded,
            source_root=root,
            base_sha=base,
            head_sha=base,
            git_diff=diff,
            eligible_measurement=True,
        )
        survivors = [finding.description for finding in decoded if is_mutation_survivor(finding)]
        if survivors:
            raise StagedMutationError(f"{len(survivors)} surviving mutant(s): {survivors[0]}")
        return StagedMeasurement(base, tree, root, True)
    except StagedMutationError:
        raise
    except FileNotFoundError as exc:
        if exc.filename == "git":
            raise StagedGitUnavailable("git not found") from exc
        raise StagedMutationError(str(exc)) from exc
    except (
        BaselineResolutionError,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        raise StagedMutationError(str(exc)) from exc
