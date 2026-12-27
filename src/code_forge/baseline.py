# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""BaselineSpec discriminated union + resolver.

Owned by 02-03. 02-05 CLI parser emits BaselineSpec from string args;
this module dispatches to the right resolution path.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import os
import subprocess
from pathlib import Path
from typing import Optional, Union

from .diff import get_changed_files
from .errors import BaselineResolutionError
from .git import (
    INDEX,
    WORKING,
    tree_of,
    write_tree,
    cached_diff,
    git_diff,
    is_git_repo,
    is_pseudo_ref,
    repository_root,
    resolve_git_ref,
    working_tree_diff,
)
from .snapshot import load_snapshot


@dataclass(frozen=True)
class GitRefBaseline:
    """Baseline = git ref (HEAD, branch, commit sha, WORKING, INDEX)."""

    ref: str


@dataclass(frozen=True)
class SnapshotBaseline:
    """Baseline = stored .code-forge/snapshots/<source-hash>.json."""

    path: Path


@dataclass(frozen=True)
class EmptyBaseline:
    """Baseline = nothing. All current source content is new."""

    pass


BaselineSpec = Union[GitRefBaseline, SnapshotBaseline, EmptyBaseline]


@dataclass(frozen=True)
class ResolvedReview:
    """Concrete review subject + baseline content after resolution.

    Consumed by state machine (02-02) and source_hash (STATE-07).

    `base_sha` and `head_sha` are the resolved commit SHAs of the
    reviewed range in git mode, None otherwise. The state machine
    hook uses them to write per-finding provenance into the outcome
    ledger so downstream phases can re-extract the reviewed diff.
    """

    source_files: list[Path]
    baseline_content: Optional[dict]
    git_diff: Optional[str]
    mode_hint: str  # "git" | "non-git"
    base_sha: Optional[str] = None
    head_sha: Optional[str] = None
    target_kind: Optional[str] = None
    diff_paths: tuple[str, ...] | None = None
    subject_tree: Optional[str] = None
    # Checkout root the diff paths are spelled from; lets a review started in
    # a subdirectory measure them without re-rooting each path.
    repo_root: str | None = None


def resolve_baseline(
    baseline_spec: BaselineSpec,
    head_spec: Optional["GitRefBaseline"],
    paths: list[Path],
    cwd: Path,
    *,
    original_objects: bool = False,
) -> ResolvedReview:
    """Resolve (baseline, head, paths) to concrete review subject.

    original_objects pairs a committed review with immutable source evidence.

    Raises:
        BaselineResolutionError: invalid combination.
    """
    if isinstance(baseline_spec, GitRefBaseline):
        return _resolve_git(baseline_spec, head_spec, paths, cwd, original_objects=original_objects)
    if isinstance(baseline_spec, SnapshotBaseline):
        if head_spec is not None:
            raise BaselineResolutionError(
                "SnapshotBaseline does not accept head_spec "
                "(got: %r); snapshot is its own implicit head" % (head_spec,)
            )
        return _resolve_snapshot(baseline_spec, paths, cwd)
    if isinstance(baseline_spec, EmptyBaseline):
        if head_spec is not None and not is_git_repo(cwd):
            raise BaselineResolutionError(
                "EmptyBaseline + head_spec is only valid in a git repo; cwd=%s" % cwd
            )
        return _resolve_empty(head_spec, paths, cwd)
    raise BaselineResolutionError("unknown baseline spec type: %s" % type(baseline_spec))


def _list_tree_paths(root: Path, args: list[str], *, original_objects: bool = False) -> set[str]:
    from .git import _git_subprocess_env

    try:
        result = subprocess.run(
            ["git", *(["--no-replace-objects"] if original_objects else []), "-C", str(root), *args],
            capture_output=True,
            timeout=120,
            env=_git_subprocess_env(keep_index=True),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BaselineResolutionError(
            "could not list %s (cwd=%s): %s" % (" ".join(args), root, exc)
        ) from exc
    if result.returncode != 0:
        raise BaselineResolutionError(
            "could not list %s (cwd=%s): %s"
            % (
                " ".join(args),
                root,
                result.stderr.decode("utf-8", "replace").strip(),
            )
        )
    return {name for name in result.stdout.decode("utf-8", "surrogateescape").split("\0") if name}


def _refuse_phantom_paths(
    diff: str,
    root: Path,
    trees: tuple[str, ...],
    *,
    include_live: bool = True,
    original_objects: bool = False,
) -> None:
    """Every path the diff names must exist in one of the trees or the worktree.

    A parsed path that exists nowhere is an artefact of decoding, not an edit:
    content carrying a bare CR can move a diff header onto its own line and
    add a file the tree never held. Measuring it would inflate the scope.

    ``include_live`` is off when the subject was frozen: the diff describes
    that tree, so the index as it stands now is a different version and must
    not vouch for a path the diff invented.
    """
    changed = get_changed_files(diff)
    if not changed:
        # A diff that parses to nothing is judged by the review itself, which
        # refuses an unparseable diff before any measurement runs; raising here
        # as well would report the same failure twice with a less precise
        # reason (an unmerged index, for instance, has no file frames).
        return
    # Listings are scoped to their working directory, so query the root.
    anchor = toplevel(root)
    known: set[str] = set()
    for tree in trees:
        known |= _list_tree_paths(
            anchor,
            ["ls-tree", "-r", "--name-only", "--full-name", "-z", tree],
            original_objects=original_objects,
        )
    if include_live:
        known |= _list_tree_paths(anchor, ["ls-files", "--full-name", "-z"])
        known |= _list_tree_paths(
            anchor, ["ls-files", "--others", "--exclude-standard", "--full-name", "-z"]
        )

    # Names git escapes or that are not UTF-8 cannot be matched against the
    # listing reliably; they are left alone rather than refused.
    unknown = sorted(
        {
            path
            for path in changed
            if path not in known and path.isprintable() and path.isascii() and "\\" not in path
        }
    )
    if unknown:
        raise BaselineResolutionError(
            "the diff names paths that exist in neither the baseline nor the "
            "working tree: %s" % (unknown[:3],)
        )


def _review_paths_from_root(paths: list[Path], anchor: Path, cwd: Path) -> list[Path]:
    """Spell the requested paths from the checkout root.

    The diff, the mutation runner and the machine all join from the root, so a
    path typed relative to the caller's directory has to be re-spelled here;
    otherwise a review selects one file and measures another. Only the caller's
    directory is resolved: the reviewed entry itself is joined lexically, so a
    symlinked file stays the entry under review.
    """
    base = os.path.realpath(cwd)
    root = os.path.realpath(anchor)
    spelled: list[Path] = []
    for entry in paths:
        raw = str(entry)
        if os.path.isabs(raw):
            # The directory part is resolved so a path typed through a symlink
            # comes back inside the checkout; the leaf stays lexical.
            parent, leaf = os.path.split(os.path.normpath(raw))
            absolute = os.path.join(os.path.realpath(parent), leaf)
        else:
            absolute = os.path.join(base, raw)
        try:
            spelled.append(Path(os.path.relpath(os.path.normpath(absolute), root)))
        except (OSError, ValueError):
            spelled.append(entry)
    return spelled


def _resolve_git(
    baseline_spec: GitRefBaseline,
    head_spec: Optional[GitRefBaseline],
    paths: list[Path],
    cwd: Path,
    *,
    original_objects: bool = False,
) -> ResolvedReview:
    """B3 resolution -- git mode.

    1. Reject if cwd is not in a git repo.
    2. Reject pseudo-ref as baseline (WORKING/INDEX are head-only).
    3. Validate baseline ref via resolve_git_ref.
    4. Default head = GitRefBaseline(WORKING) if head_spec is None.
    5. Dispatch by head ref kind.
    6. Return ResolvedReview with diff, mode_hint="git".
    """
    if not is_git_repo(cwd):
        raise BaselineResolutionError("GitRefBaseline used outside git repo (cwd=%s)" % cwd)
    if is_pseudo_ref(baseline_spec.ref):
        raise BaselineResolutionError(
            "baseline cannot be a pseudo-ref (%s); pseudo-refs are head-only" % baseline_spec.ref
        )
    head = head_spec if head_spec is not None else GitRefBaseline(WORKING)
    if original_objects and is_pseudo_ref(head.ref):
        raise BaselineResolutionError("original-object review requires two immutable Git commits")
    object_options = {"original_objects": True} if original_objects else {}
    base_sha = resolve_git_ref(baseline_spec.ref, cwd, **object_options)
    subject_tree = None
    if head.ref == WORKING:
        diff = working_tree_diff(base_sha, paths, cwd)
        head_sha = resolve_git_ref("HEAD", cwd)
    elif head.ref == INDEX:
        # Freeze the index first, then diff that exact tree: a diff taken from
        # the live index and a tree taken afterwards can describe two different
        # subjects.
        subject_tree = write_tree(cwd)
        diff = (
            git_diff(base_sha, subject_tree, paths, cwd)
            if subject_tree is not None
            else cached_diff(base_sha, paths, cwd)
        )
        head_sha = resolve_git_ref("HEAD", cwd)
    else:
        head_sha = resolve_git_ref(head.ref, cwd, **object_options)
        diff = git_diff(base_sha, head_sha, paths, cwd, **object_options)
    anchor = toplevel(cwd)
    if subject_tree is not None:
        _refuse_phantom_paths(diff, cwd, (base_sha, subject_tree), include_live=False)
    else:
        _refuse_phantom_paths(diff, cwd, (base_sha, head_sha), **object_options)
    repo_root = str(anchor)
    source_files = _review_paths_from_root(paths, anchor, cwd)

    target_kind = head.ref if head.ref in (WORKING, INDEX) else "COMMIT"
    if target_kind == "COMMIT":
        subject_tree = tree_of(head_sha, cwd, **object_options)
    return ResolvedReview(
        source_files=source_files,
        baseline_content=None,
        git_diff=diff,
        mode_hint="git",
        base_sha=base_sha,
        head_sha=head_sha,
        target_kind=target_kind,
        diff_paths=tuple(str(path) for path in source_files),
        subject_tree=subject_tree,
        repo_root=repo_root,
    )


def _resolve_snapshot(
    baseline_spec: SnapshotBaseline,
    paths: list[Path],
    cwd: Path,
) -> ResolvedReview:
    """B3 resolution -- stored snapshot.

    1. load_snapshot(path); returns None on missing file (BASELINE-03).
    2. If None: fall back to EmptyBaseline resolution silently.
    3. Else: pack snapshot dict into baseline_content.
    """
    snap = load_snapshot(baseline_spec.path)
    if snap is None:
        return _resolve_empty(None, paths, cwd)
    return ResolvedReview(
        source_files=paths,
        baseline_content={"snapshot": asdict(snap)},
        git_diff=None,
        mode_hint="non-git",
    )


def _resolve_empty(
    head_spec: Optional[GitRefBaseline],
    paths: list[Path],
    cwd: Path,
) -> ResolvedReview:
    """B3 resolution -- empty baseline (all source is new).

    1. mode_hint = "git" if cwd is in a git repo else "non-git".
    2. If git repo AND head_spec provided: diff from empty tree to head
       (git empty tree sha 4b825dc642cb6eb9a060e54bf8d69288fbee4904).
    3. Otherwise: no diff.
    """
    if is_git_repo(cwd) and head_spec is not None:
        # Git's universal empty-tree sha (constant, not computed)
        empty_tree_sha = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
        subject_tree = None
        if head_spec.ref == WORKING:
            diff = working_tree_diff(empty_tree_sha, paths, cwd)
            head_sha = resolve_git_ref("HEAD", cwd)
        elif head_spec.ref == INDEX:
            subject_tree = write_tree(cwd)
            diff = (
                git_diff(empty_tree_sha, subject_tree, paths, cwd)
                if subject_tree is not None
                else cached_diff(empty_tree_sha, paths, cwd)
            )
            head_sha = resolve_git_ref("HEAD", cwd)
        else:
            head_sha = resolve_git_ref(head_spec.ref, cwd)
            diff = git_diff(empty_tree_sha, head_sha, paths, cwd)
        target_kind = head_spec.ref if head_spec.ref in (WORKING, INDEX) else "COMMIT"
        if target_kind == "COMMIT":
            subject_tree = tree_of(head_sha, cwd)
        anchor = toplevel(cwd)
        if subject_tree is not None:
            _refuse_phantom_paths(diff, cwd, (empty_tree_sha, subject_tree), include_live=False)
        else:
            _refuse_phantom_paths(diff, cwd, (empty_tree_sha, head_sha))
        repo_root = str(anchor)
        source_files = _review_paths_from_root(paths, anchor, cwd)
        return ResolvedReview(
            source_files=source_files,
            baseline_content=None,
            git_diff=diff,
            mode_hint="git",
            base_sha=empty_tree_sha,
            head_sha=head_sha,
            target_kind=target_kind,
            diff_paths=tuple(str(path) for path in source_files),
            subject_tree=subject_tree,
            repo_root=repo_root,
        )
    mode = "git" if is_git_repo(cwd) else "non-git"
    return ResolvedReview(
        source_files=paths,
        baseline_content=None,
        git_diff=None,
        mode_hint=mode,
    )


def serialize_baseline_spec(spec: BaselineSpec) -> str:
    """OQ1 fix: produce single-line repr for state.json.

    Formats:
      GitRefBaseline(ref="HEAD")        -> "git:HEAD"
      SnapshotBaseline(path=...)        -> "snapshot:<posix-path>"
      EmptyBaseline()                   -> "empty"
    """
    if isinstance(spec, GitRefBaseline):
        return "git:%s" % spec.ref
    if isinstance(spec, SnapshotBaseline):
        return "snapshot:%s" % spec.path.as_posix()
    if isinstance(spec, EmptyBaseline):
        return "empty"
    raise BaselineResolutionError("cannot serialize unknown spec type: %s" % type(spec))


def toplevel(root: Path) -> Path:
    """Repository root for a working directory inside it."""
    return repository_root(root)
