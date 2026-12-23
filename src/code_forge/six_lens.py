# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Per-worktree six-lens credential verification.

The credential is an unsigned local attestation that six independent review
contexts produced distinct passing reports for one exact HEAD commit and one
exact staged tree. It is not a signature or an authentication mechanism.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import NamedTuple

from .git import git_output, write_tree

CREDENTIAL_FILENAME = "code-forge-six-lens.json"
MAX_CREDENTIAL_BYTES = 8 * 1024 * 1024
LENS_IDS = ("L1", "L2", "L3", "L4", "L5", "L6")
_SEVERITIES = ("P0", "P1", "P2", "P3")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")


class SixLensResult(NamedTuple):
    passed: bool
    reason: str


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(token: str):
    raise ValueError("illegal JSON number: %s" % token)


def _check_unicode(value: object) -> None:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("invalid Unicode surrogate in JSON string") from exc
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_unicode(key)
            _check_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _check_unicode(item)


def _load_strict_json(raw: bytes) -> object:
    """Parse the six-lens credential with its own strict boundary rules."""
    try:
        text = raw.decode("utf-8")
        data = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
        _check_unicode(data)
        return data
    except RecursionError as exc:
        raise ValueError("JSON nesting too deep") from exc


def _read_credential(path: Path) -> tuple[bytes | None, str]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, "six-lens credential missing: %s" % path
    except OSError as exc:
        return None, "six-lens credential unreadable: %s" % exc
    if stat.S_ISLNK(info.st_mode):
        return None, "six-lens credential must not be a symbolic link"
    if not stat.S_ISREG(info.st_mode):
        return None, "six-lens credential must be a regular file"
    if info.st_nlink != 1:
        return None, "six-lens credential must not be a hard link"
    if info.st_size > MAX_CREDENTIAL_BYTES:
        return None, "six-lens credential exceeds %d bytes" % MAX_CREDENTIAL_BYTES

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return None, "six-lens credential unreadable: %s" % exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            return None, "six-lens credential must be a regular file"
        if opened.st_nlink != 1:
            return None, "six-lens credential must not be a hard link"
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            return None, "six-lens credential changed while opening"
        if opened.st_size > MAX_CREDENTIAL_BYTES:
            return None, "six-lens credential exceeds %d bytes" % MAX_CREDENTIAL_BYTES
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_CREDENTIAL_BYTES + 1)
    except OSError as exc:
        return None, "six-lens credential unreadable: %s" % exc
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_CREDENTIAL_BYTES:
        return None, "six-lens credential exceeds %d bytes" % MAX_CREDENTIAL_BYTES
    return raw, ""


def _validate_lens(lens_id: str, lens: object) -> str:
    if not isinstance(lens, dict):
        return "%s must be an object" % lens_id
    expected = {"reviewer", "verdict", "open", "report", "sha256"}
    if set(lens) != expected:
        return "%s must contain exactly reviewer, verdict, open, report, sha256" % lens_id

    reviewer = lens["reviewer"]
    if not isinstance(reviewer, str) or not reviewer.strip():
        return "%s reviewer must be a non-empty string" % lens_id
    if lens["verdict"] != "pass":
        return "%s verdict must be pass" % lens_id

    open_counts = lens["open"]
    if not isinstance(open_counts, dict) or set(open_counts) != set(_SEVERITIES):
        return "%s open must contain exactly P0, P1, P2, P3" % lens_id
    for severity in _SEVERITIES:
        count = open_counts[severity]
        if type(count) is not int or count < 0:
            return "%s open.%s must be a non-negative integer" % (lens_id, severity)
        if count != 0:
            return "%s has open %s findings" % (lens_id, severity)

    report = lens["report"]
    if not isinstance(report, str) or not report.strip():
        return "%s report must be a non-empty string" % lens_id
    digest = lens["sha256"]
    if not isinstance(digest, str) or not _SHA256_RE.match(digest):
        return "%s sha256 must be lowercase hex sha256" % lens_id
    actual = hashlib.sha256(report.encode("utf-8")).hexdigest()
    if digest != actual:
        return "%s sha256 does not match report" % lens_id
    return ""


def verify_six_lens(cwd: Path) -> SixLensResult:
    """Verify the fixed per-worktree six-lens credential for HEAD and index."""
    cwd = Path(cwd)
    git_dir_text = git_output(cwd, "rev-parse", "--absolute-git-dir")
    if git_dir_text is None:
        return SixLensResult(False, "not a git repository")
    git_dir = Path(git_dir_text)

    raw, error = _read_credential(git_dir / CREDENTIAL_FILENAME)
    if raw is None:
        return SixLensResult(False, error)
    try:
        data = _load_strict_json(raw)
    except ValueError as exc:
        return SixLensResult(False, "six-lens credential is not strict JSON: %s" % exc)

    if not isinstance(data, dict):
        return SixLensResult(False, "six-lens credential must be a JSON object")
    expected_keys = {"version", "base", "tree", "lenses"}
    if set(data) != expected_keys:
        return SixLensResult(False, "six-lens credential must contain version, base, tree, lenses")
    version = data["version"]
    if type(version) is not int or version != 1:
        return SixLensResult(False, "six-lens credential version must be integer 1")

    base = data["base"]
    if not isinstance(base, str) or not _FULL_SHA_RE.match(base):
        return SixLensResult(False, "six-lens credential base is not a full commit hash")
    tree = data["tree"]
    if not isinstance(tree, str) or not _FULL_SHA_RE.match(tree):
        return SixLensResult(False, "six-lens credential tree is not a full tree hash")

    head = git_output(cwd, "rev-parse", "--verify", "HEAD^{commit}")
    if head is None:
        return SixLensResult(False, "no HEAD baseline commit to verify against")
    if base != head:
        return SixLensResult(False, "six-lens credential base does not match HEAD")
    try:
        staged_tree = write_tree(cwd)
    except OSError as exc:
        return SixLensResult(False, "staged tree unavailable: %s" % exc)
    if staged_tree is None:
        return SixLensResult(False, "staged tree unavailable (unmerged index or no index)")
    if tree != staged_tree:
        return SixLensResult(False, "six-lens credential tree does not match staged tree")

    lenses = data["lenses"]
    if not isinstance(lenses, dict) or set(lenses) != set(LENS_IDS):
        return SixLensResult(False, "six-lens credential lenses must contain exactly L1 to L6")

    reviewers: set[str] = set()
    reports: set[str] = set()
    for lens_id in LENS_IDS:
        lens = lenses[lens_id]
        error = _validate_lens(lens_id, lens)
        if error:
            return SixLensResult(False, error)
        if lens["reviewer"].strip() in reviewers:
            return SixLensResult(False, "%s reviewer duplicates another lens" % lens_id)
        reviewers.add(lens["reviewer"].strip())
        if lens["report"].strip() in reports:
            return SixLensResult(False, "%s report duplicates another lens" % lens_id)
        reports.add(lens["report"].strip())

    return SixLensResult(
        True,
        "six-lens credential verified for HEAD %s and staged tree %s" % (head[:12], staged_tree[:12]),
    )
