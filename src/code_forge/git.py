# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Git subprocess wrapper with diff-spec validation.

This module is THE single owner of git subprocess calls (diff, blame)
in the codebase. All other modules call these functions -- they do not
call git directly. Addresses Consensus #1 (git diff execution unowned).

02-03 additions: repo detection, ref validation, pseudo-ref resolution.
Existing Phase 1 API unchanged. New surface (B1 + H2 fixes):
  - is_git_repo(cwd)             -> bool                   (B1)
  - resolve_git_ref(ref, cwd)    -> str (resolved sha)     (B1)
  - is_pseudo_ref(name)          -> bool
  - working_tree_diff(...)       -> str                    (H2)
  - cached_diff(...)             -> str
  - git_diff(baseline, head, ...) -> str
"""

import os
import re
import shutil
import stat
import subprocess
import warnings
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType

from .mutation_dispatch import _BY_SUFFIX as _DISPATCH_BY_SUFFIX

# Safe known flags that are allowed despite starting with --
_SAFE_FLAGS = frozenset({"--staged", "--cached"})
_UNKNOWN_BLAME = MappingProxyType({"author": "unknown", "subject": "", "date": ""})
_BLOB_TEXT_ENCODING = "utf-8"
_MACHINE_DIFF_OPTIONS = (
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--no-relative",
    "--binary",
)


def machine_diff_command(target: str = "HEAD", *, binary: bool = True) -> list[str]:
    """Return the `git diff` argv whose output does not depend on user config.

    The same options the review diff uses, so a caller that hashes or parses
    `git diff <target>` agrees with it under diff.noprefix, diff.mnemonicPrefix,
    color.ui=always, diff.external and textconv settings.

    ``binary`` keeps ``--binary`` so the diff text, and therefore its hash,
    matches the review path. Callers that only hand the text to a model or a
    text heuristic pass ``binary=False``: a binary patch is base85 noise that
    inflates the prompt several times over.
    """
    options = [opt for opt in _MACHINE_DIFF_OPTIONS if binary or opt != "--binary"]
    return ["git", "diff", *options, target]


# Allowlist regex for diff-spec values.
# Permits: branch names (feature/foo), tags (v1.2.3), commit hashes
# (abc123), HEAD references (HEAD, HEAD~1, HEAD^), remote refs
# (origin/main), commit ranges (abc..def, HEAD~3..HEAD), and the @
# character (for refs like HEAD@).
#
# Round 7 R7-L5 (DeepSeek): ^ and - placement inside the character
# class is fragile. Both are now explicitly escaped (\^, \-) so
# reordering the class will not silently change semantics.
#
# Curly braces ({}) are NOT permitted -- users should use explicit
# ref names instead of @{u} / @{upstream} syntax.
_DIFF_SPEC_RE = re.compile(r"^[A-Za-z0-9_./~@\^\-]+(?:\.\.[A-Za-z0-9_./~@\^\-]+)?$")


def validate_diff_spec(diff_spec: str) -> str:
    """Validate diff_spec against flag injection.

    Returns sanitized spec unchanged.

    Raises:
        ValueError: on empty string, unsafe flags, or characters
            outside the allowlist.
    """
    if not diff_spec:
        raise ValueError("diff_spec must not be empty")

    # Allow safe known flags
    if diff_spec in _SAFE_FLAGS:
        return diff_spec

    # Reject other leading dashes (flag injection)
    if diff_spec.startswith("-"):
        raise ValueError(f"Invalid diff_spec: '{diff_spec}' looks like a flag")

    # Allowlist check -- reject everything not matching
    if not _DIFF_SPEC_RE.match(diff_spec):
        raise ValueError(f"Invalid diff_spec: '{diff_spec}' contains disallowed characters")

    return diff_spec


def run_git_diff(
    diff_spec: str = "HEAD",
    extra_args: list[str] | None = None,
) -> str:
    """Execute git diff and return raw diff text.

    Validates diff_spec before use. Default: git diff -U0 --no-ext-diff
    --no-textconv HEAD (working tree vs HEAD). The fixed safety options follow
    extra_args so callers cannot re-enable external diff drivers or textconv.

    Supports: HEAD, --staged, commit..commit, commit ranges.

    Note (Round 3 item 12): extra_args exists for future extensibility
    (e.g. --name-only). Currently unused by any caller in Phase 1.

    Git diff exit code semantics (CRITICAL):
        Exit 0: no differences (return stdout, typically empty)
        Exit 1: differences found (NORMAL -- return stdout with diff)
        Exit 128+: fatal git error (raise RuntimeError with stderr)

    This addresses Mimo F-03: git diff returns 1 when differences
    exist, NOT an error condition.

    Raises:
        RuntimeError: if git is not found or git returns exit 128+
        ValueError: if diff_spec is invalid (from validate_diff_spec)
    """
    diff_spec = validate_diff_spec(diff_spec)

    if shutil.which("git") is None:
        raise RuntimeError("git not found")

    extra = list(extra_args or [])
    if any(
        arg == "-" or not arg.startswith("-") or arg == "--" or arg in {"--ext-diff", "--textconv"}
        for arg in extra
    ):
        raise ValueError("unsupported git diff extra_args")
    cmd = ["git", "diff", "-U0", *extra, "--no-ext-diff", "--no-textconv", diff_spec]

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=git_subprocess_env(keep_index=True),
    )

    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr or f"git diff failed (exit {result.returncode})")

    return result.stdout


# --- 02-03 additions: pseudo-refs, repo detection, ref validation ---

WORKING = "WORKING"
INDEX = "INDEX"
PSEUDO_REFS = {WORKING, INDEX}


def is_pseudo_ref(name: str) -> bool:
    """Check whether name is a forge pseudo-ref (WORKING or INDEX)."""
    return name in PSEUDO_REFS


def is_git_repo(cwd: Path) -> bool:
    """B1 fix: check whether cwd is inside a git repo.

    Uses `git rev-parse --git-dir` (non-zero outside a repo).
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=git_subprocess_env(),
        )
        return result.returncode == 0
    except (FileNotFoundError, OSError):
        return False


def resolve_git_ref(ref: str, cwd: Path, *, original_objects: bool = False) -> str:
    """B1 fix: validate that a git ref exists; return its resolved sha.

    Raises:
        BaselineResolutionError: ref does not exist.
    """
    from .errors import BaselineResolutionError

    result = subprocess.run(
        [
            "git",
            *(["--no-replace-objects"] if original_objects else []),
            "rev-parse",
            "--verify",
            ref + "^{commit}",
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=git_subprocess_env(),
    )
    if result.returncode != 0:
        raise BaselineResolutionError(
            f"git ref {ref!r} does not resolve in {cwd}: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def write_tree(cwd: Path) -> str | None:
    """Tree object for the current index, or None when it is not fully merged.

    ``git write-tree`` refreshes the index cache-tree extension, so it runs
    against a private copy of the index: a review must never rewrite the file
    the user is working with.
    """
    import shutil
    import tempfile

    resolved = subprocess.run(
        ["git", "rev-parse", "--git-path", "index"],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=git_subprocess_env(keep_index=True),
    )
    if resolved.returncode != 0:
        return None
    index = Path(resolved.stdout.strip())
    if not index.is_absolute():
        index = cwd / index
    if not index.is_file():
        return None
    with tempfile.TemporaryDirectory(prefix="forge-index-") as tmp:
        copy = Path(tmp) / "index"
        try:
            shutil.copyfile(index, copy)
        except OSError:
            return None
        env = git_subprocess_env()
        env["GIT_INDEX_FILE"] = str(copy)
        # A split index keeps its shared base in the real object directory, and
        # write-tree may replace and expire that base: the user's index would
        # then point at a deleted file. Make the private copy a plain index and
        # keep split support off for the duration of the capture.
        subprocess.run(
            ["git", "-c", "core.splitIndex=false", "update-index", "--no-split-index"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=env,
        )
        result = subprocess.run(
            ["git", "-c", "core.splitIndex=false", "write-tree"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=env,
        )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def tree_of(ref: str, cwd: Path, *, original_objects: bool = False) -> str | None:
    """Tree object a commit expression points at, or None."""
    result = subprocess.run(
        [
            "git",
            *(["--no-replace-objects"] if original_objects else []),
            "rev-parse",
            "--verify",
            ref + "^{tree}",
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=git_subprocess_env(),
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


# The gate's own dispatch table decides which files a mutation engine will
# run on; content it cannot measure is refused rather than dropped.
_MUTABLE_SOURCE_SUFFIXES = tuple(sorted(f".{name}" for name in _DISPATCH_BY_SUFFIX))


def _refuse_non_regular_untracked(path: Path, rel_path: str) -> bool:
    """Refuse an entry that cannot be rendered; say whether its bytes are readable.

    Opening a FIFO to sniff its first bytes blocks until a writer appears, and
    a device node can never be rendered as a diff. Both are unmeasurable, so
    the review stops instead of hanging or reviewing a smaller scope.

    A symlink is written by git as a 120000 entry that carries its target text,
    so its target is never opened: reading it would measure a file outside the
    checkout and could refuse a link git renders fine. Only a plain regular
    file returns True, which is what allows the binary sniff.
    """
    from .errors import BaselineResolutionError

    try:
        mode = os.lstat(path).st_mode
    except OSError as exc:
        raise BaselineResolutionError(f"could not stat untracked entry {rel_path!r}: {exc}") from exc
    if stat.S_ISLNK(mode):
        try:
            target = os.stat(path).st_mode
        except OSError:
            # A dangling link is written by git as a 120000 entry; there is
            # nothing to read, so let the diff carry it.
            return False
        if stat.S_ISREG(target):
            return False
        raise BaselineResolutionError(
            f"untracked entry {rel_path!r} is not a regular file (mode {stat.S_IFMT(target):#o})"
        )
    if not stat.S_ISREG(mode):
        raise BaselineResolutionError(
            f"untracked entry {rel_path!r} is not a regular file (mode {stat.S_IFMT(mode):#o})"
        )
    return True


_GIT_REPOSITORY_ENV = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_SHALLOW_FILE",
}


_GIT_COMMAND_ENV = {"GIT_EXTERNAL_DIFF"}


def git_subprocess_env(*, keep_index: bool = False) -> dict[str, str]:
    """Drop repository-selection and external-diff command Git environment.

    Git configuration variables (including GIT_CONFIG_*) are preserved by
    contract so callers can pin configuration; only repository selection and
    GIT_EXTERNAL_DIFF are removed.
    """
    return {
        key: value
        for key, value in os.environ.items()
        if key not in _GIT_REPOSITORY_ENV
        and key not in _GIT_COMMAND_ENV
        and (keep_index or key != "GIT_INDEX_FILE")
    }


def git_output(cwd: Path, *args: str) -> str | None:
    """Return one bounded Git stdout value without inherited repository state."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            check=False,
            timeout=10,
            env=git_subprocess_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    if not raw:
        return None
    return os.fsdecode(raw)


def repository_root(repo_root: Path) -> Path:
    """Toplevel of the checkout holding ``repo_root``; falls back to it."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            timeout=60,
            env=git_subprocess_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return repo_root
    if result.returncode != 0:
        return repo_root
    name = result.stdout.decode("utf-8", "surrogateescape").removesuffix("\n")
    return Path(name) if name else repo_root


def _is_likely_binary(path: Path) -> bool:
    """H2 fix: heuristic binary detection via null-byte in first 8KB.

    Matches git's own diff-detection behavior (loosely). Used to skip
    binary untracked files in working_tree_diff.
    """
    try:
        with open(path, "rb") as f:
            chunk = f.read(8192)
        return b"\0" in chunk
    except OSError:
        return False


def git_diff(
    baseline_ref: str,
    head_ref: str,
    paths: list[Path],
    repo_root: Path,
    *,
    original_objects: bool = False,
) -> str:
    """Standard `git diff <baseline_ref> <head_ref> -- <paths>`.

    Exit code semantics (R3-1 fix; matches Phase 1 run_git_diff per
    Mimo F-03 in src/forge/git.py:80-86):
      0 = no differences (return empty stdout)
      1 = differences found (NORMAL -- return stdout with diff)
      2+ = real git error (raise BaselineResolutionError)
    """
    from .errors import BaselineResolutionError

    cmd = [
        "git",
        *(["--no-replace-objects"] if original_objects else []),
        "diff",
        *_MACHINE_DIFF_OPTIONS,
        baseline_ref,
        head_ref,
        "--",
    ] + [str(p) for p in paths]
    result = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=git_subprocess_env(keep_index=True),
    )
    if result.returncode not in (0, 1):
        raise BaselineResolutionError(
            f"git diff {baseline_ref}..{head_ref} failed (exit {int(result.returncode)}): {result.stderr.strip()}"
        )
    return result.stdout


def read_diff_blob(oid: object, cwd: Path) -> str | None:
    """Read a bounded immutable text blob; never resolve a file from disk."""
    if not isinstance(oid, str):
        return None
    if re.fullmatch(r"[0-9a-f]{7,64}", oid) is None or oid == "0" * len(oid):
        return None
    cmd = ["git", "--no-replace-objects", "cat-file"]
    try:
        size = subprocess.run(
            [*cmd, "-s", oid],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=5,
            env=git_subprocess_env(),
        )
        if size.returncode or not 0 <= int(size.stdout) <= 2_000_000:
            return None
        blob = subprocess.run(
            [*cmd, "blob", oid],
            cwd=cwd,
            capture_output=True,
            check=False,
            timeout=5,
            env=git_subprocess_env(),
        )
        if blob.returncode or b"\x00" in blob.stdout:
            return None
        return blob.stdout.decode(_BLOB_TEXT_ENCODING)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def cached_diff(
    baseline_ref: str,
    paths: list[Path],
    repo_root: Path,
) -> str:
    """`git diff --cached <baseline_ref> -- <paths>` (staged vs baseline).

    Exit code semantics (R3-1 fix): accept 0/1, raise on 2+.
    """
    from .errors import BaselineResolutionError

    cmd = [
        "git",
        "diff",
        *_MACHINE_DIFF_OPTIONS,
        "--cached",
        baseline_ref,
        "--",
    ] + [str(p) for p in paths]
    result = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=git_subprocess_env(keep_index=True),
    )
    if result.returncode not in (0, 1):
        raise BaselineResolutionError(
            f"git diff --cached {baseline_ref} failed (exit {int(result.returncode)}): {result.stderr.strip()}"
        )
    return result.stdout


def working_tree_diff(
    baseline_ref: str,
    paths: list[Path],
    repo_root: Path,
) -> str:
    """Diff baseline..working_tree, including non-binary untracked files.

    Tracked diff: `git diff <baseline_ref> -- <paths>`.
    Untracked: enumerate via `git ls-files --others --exclude-standard`,
    synthesize as full-add via `git diff --no-index /dev/null <file>`.
    H2 fix: binary untracked files are SKIPPED with warnings.warn. Untracked
    entries that are directories on disk (nested repositories, directory
    symlinks) are skipped the same way: `--no-index` cannot diff them against
    /dev/null. A regular untracked entry whose diff comes back empty is refused
    rather than dropped from scope, and so is a `.py` carrying NUL bytes: it
    cannot be mutated, and skipping it would leave an empty diff.

    Exit code handling (R2-1 + R3-1): all git diff calls accept exit 0/1,
    raise BaselineResolutionError on exit 2+. Follows Phase 1 run_git_diff
    convention (Mimo F-03).
    """
    from .errors import BaselineResolutionError

    # Tracked diff (R3-1: must NOT use check=True)
    tracked_cmd = [
        "git",
        "diff",
        *_MACHINE_DIFF_OPTIONS,
        baseline_ref,
        "--",
    ] + [str(p) for p in paths]
    tracked_result = subprocess.run(
        tracked_cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=git_subprocess_env(keep_index=True),
    )
    if tracked_result.returncode not in (0, 1):
        raise BaselineResolutionError(
            f"git diff {baseline_ref} (tracked, working_tree_diff) failed (exit {int(tracked_result.returncode)}): {tracked_result.stderr.strip()}"
        )
    tracked = tracked_result.stdout

    # Untracked files (ls-files has no exit-1-normal semantics). The listing is
    # widened to the whole checkout when no paths were given, because the
    # tracked diff is repo-wide too: a review started in a subdirectory must
    # not lose the untracked files above it.
    anchor = repository_root(repo_root)
    scope = [str(p) for p in paths] or [":/"]
    ls_cmd = [
        "git",
        "ls-files",
        "-z",
        "--others",
        "--exclude-standard",
        "--full-name",
        "--",
        *scope,
    ]
    # Decode as bytes: universal-newline decoding would turn a CR inside a
    # file name into a newline and hand git a path that does not exist.
    listing = subprocess.run(
        ls_cmd,
        cwd=repo_root,
        capture_output=True,
        check=True,
        env=git_subprocess_env(keep_index=True),
    ).stdout
    untracked_paths = [name for name in listing.decode("utf-8", "surrogateescape").split("\0") if name]

    untracked_diffs: list[str] = []
    skipped_binary: list[str] = []
    skipped_directories: list[str] = []
    for rel_path in sorted(untracked_paths):
        full = anchor / rel_path
        if full.is_dir():
            # A nested repository or a directory symlink: git reports the
            # directory, and --no-index cannot diff one against /dev/null.
            skipped_directories.append(rel_path)
            continue
        readable = _refuse_non_regular_untracked(full, rel_path)
        if readable and _is_likely_binary(full):
            if full.suffix.lower() in _MUTABLE_SOURCE_SUFFIXES:
                # A source file carrying NUL bytes cannot be mutated and was
                # previously dropped, leaving an empty diff that reads as
                # "no changes to review".
                raise BaselineResolutionError(
                    f"untracked source file {rel_path!r} is binary; a review cannot measure it"
                )
            skipped_binary.append(rel_path)
            continue
        # R2-1: git diff --no-index exit codes:
        #   0 = files identical (impossible vs /dev/null with content)
        #   1 = files differ (THE expected case)
        #   2+ = real error
        cmd = [
            "git",
            "diff",
            *_MACHINE_DIFF_OPTIONS,
            "--no-index",
            "--",
            "/dev/null",
            rel_path,
        ]
        result = subprocess.run(
            cmd,
            cwd=anchor,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=git_subprocess_env(keep_index=True),
        )
        if result.returncode not in (0, 1):
            raise BaselineResolutionError(
                f"git diff --no-index failed for untracked file {rel_path} (exit {int(result.returncode)}): {result.stderr.strip()}"
            )
        if not result.stdout:
            # Silence here means the file cannot be represented in the diff;
            # dropping it would review a smaller scope than the tree holds.
            raise BaselineResolutionError(
                f"git diff --no-index produced no output for untracked file {rel_path!r}"
            )
        untracked_diffs.append(result.stdout)

    if skipped_directories:
        warnings.warn(
            f"forge: skipped {len(skipped_directories)} untracked director"
            f"{'y' if len(skipped_directories) == 1 else 'ies'} from working-tree diff: "
            f"{skipped_directories[:3]}{'...' if len(skipped_directories) > 3 else ''}",
            stacklevel=2,
        )

    if skipped_binary:
        warnings.warn(
            f"forge: skipped {len(skipped_binary)} binary untracked file(s) from working-tree diff: {skipped_binary[:3]}{'...' if len(skipped_binary) > 3 else ''}",
            stacklevel=2,
        )

    sections = [section for section in [tracked, *untracked_diffs] if section]
    joined = ""
    for section in sections:
        if joined and not joined.endswith("\n"):
            joined += "\n"
        joined += section
    return joined


# Hex characters for SHA validation (not isalnum -- rejects G-Z)
_HEX_CHARS = frozenset("0123456789abcdef")


def git_blame(file_path: str, repo_root: Path) -> dict[int, dict]:
    """Parse git blame --porcelain output for file_path.

    Returns {line_number: {"author": str, "sha": str, "date": str, "subject": str}}.
    line_number is the final file line number (1-indexed).
    Returns {} if git blame fails (file absent, binary, untracked, etc.).

    Advisory axis: return {} instead of raising -- failures must degrade
    gracefully, not crash the review pipeline.
    """
    # Advisory axis: return {} instead of raising (unlike other git.py
    # functions that raise RuntimeError on missing git)
    if shutil.which("git") is None:
        return {}

    try:
        result = subprocess.run(
            ["git", "blame", "--porcelain", "--", file_path],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
            env=git_subprocess_env(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return {}

    if result.returncode != 0:
        return {}

    if not result.stdout:
        return {}

    blame_map: dict[int, dict] = {}
    # Cache: sha -> {author, subject} -- populated on first occurrence
    sha_cache: dict[str, dict] = {}

    current_sha: str = ""
    current_final_line: int = 0
    current_block_author: str | None = None
    current_block_subject: str = ""
    current_block_date: str = ""
    skip_block = False

    for raw_line in result.stdout.splitlines():
        # 1. Tab prefix check FIRST: content line (blamed source code).
        #    Must be checked before SHA header -- a source line could
        #    contain a 40-hex string that would be falsely identified.
        if raw_line.startswith("\t"):
            if skip_block is False:
                cached = sha_cache.get(current_sha)
                entry = dict(_UNKNOWN_BLAME) if cached is None else cached
                blame_map[current_final_line] = {
                    "sha": current_sha,
                    "author": entry["author"],
                    "subject": entry["subject"],
                    "date": entry["date"],
                }
            continue

        # 2. Guard: skip empty lines
        parts = raw_line.split()
        if not parts:
            continue

        # 3. SHA header: 40 hex chars + orig-line + final-line [+ count]
        #    boundary/previous lines are non-hex, safely skipped
        if len(parts) >= 3 and len(parts[0]) == 40 and all(c in _HEX_CHARS for c in parts[0].lower()):
            try:
                current_final_line = int(parts[2])
            except ValueError:
                skip_block = True
                continue
            skip_block = False
            current_sha = parts[0]
            current_block_author = None
            current_block_subject = ""
            current_block_date = ""
            continue

        if skip_block is True:
            continue

        # Per-commit metadata (only update on FIRST occurrence of SHA)
        if raw_line.startswith("author ") and current_sha not in sha_cache:
            current_block_author = raw_line[7:]
        elif raw_line.startswith("summary ") and current_sha not in sha_cache:
            current_block_subject = raw_line[8:]
        elif raw_line.startswith("committer-time ") and current_sha not in sha_cache:
            try:
                ts = int(raw_line[len("committer-time ") :])
                current_block_date = datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")
            except (ValueError, OSError, OverflowError):
                pass
        elif (
            raw_line.startswith("filename ")
            and current_block_author is not None
            and current_sha not in sha_cache
        ):
            sha_cache[current_sha] = {
                "author": current_block_author,
                "subject": current_block_subject,
                "date": current_block_date,
            }

    return blame_map
