# SPDX-License-Identifier: Apache-2.0
"""Offline intake for compact review candidates: never a review verdict."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

from unidiff import PatchSet
from unidiff.errors import UnidiffParseError

from .diff import patched_file_path
from .exit_codes import EXIT_CLI_ERROR
from .llm_invoke import loads_reply_json

_DIFF_LIMIT = 2 * 1024 * 1024
_REPLY_LIMIT = 24 * 1024
_BATCH_LIMIT = 16
_REPLAY_PENDING = 3  # This offline subcommand does not return a review verdict.
_FIELDS = {"file", "line", "severity", "trigger", "consequence", "excerpt"}
_SEVERITIES = {"P0", "P1", "P2", "P3"}


@dataclass(frozen=True)
class FrozenPatch:
    digest: str
    added: dict[tuple[str, int], str]
    files_supplied: int
    hunks_supplied: int


def _read_file(path: Path, limit: int) -> bytes:
    if not path.is_file():
        raise ValueError("expected a regular input file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("input exceeds the byte limit")
    return data


def _next_target_end(previous_end: int, start: int, length: int) -> int:
    # Compare zero-based half-open ranges. A Git gap follows its named line.
    begin = start - 1 if length else start
    if begin < previous_end:
        raise ValueError("overlapping or unordered target hunk ranges")
    return begin + length


def _freeze_patch(data: bytes, expected_sha256: str) -> FrozenPatch:
    digest = sha256(data).hexdigest()
    if not re.fullmatch("[0-9a-f]{64}", expected_sha256) or digest != expected_sha256:
        raise ValueError("frozen diff SHA-256 does not match")
    try:
        patch = PatchSet(data.decode("utf-8"))
    except UnidiffParseError as exc:
        raise ValueError("invalid unified diff") from exc
    if not patch:
        raise ValueError("frozen diff has no changed files")
    added: dict[tuple[str, int], str] = {}
    target_ends: dict[str, int] = {}
    for file in patch:
        path = patched_file_path(file)
        if path is None or file.is_removed_file:
            continue
        for hunk in file:
            target_ends[path] = _next_target_end(
                target_ends.get(path, 0), hunk.target_start, hunk.target_length
            )
            for line in hunk:
                if not line.is_added:
                    continue
                key = (path, line.target_line_no)
                if key in added:
                    raise ValueError("ambiguous added source line")
                suffix = "\r\n" if line.value.endswith("\r\n") else "\n"
                added[key] = line.value.removesuffix(suffix)
    return FrozenPatch(digest, added, len(patch), sum(len(file) for file in patch))


def _matches_excerpt(source: str, quote: str) -> bool:
    if source == quote:
        return True
    # Only omitted indentation is tolerated. Preserve the bounded original line
    # in the report, and require exact quotes for blank and whitespace-only lines.
    return (
        len(source) <= 1100
        and bool(quote.strip())
        and source.endswith(quote)
        and source.lstrip(" \t") == quote.lstrip(" \t")
    )


def _admit(data: bytes, patch: FrozenPatch) -> list[dict]:
    obj = loads_reply_json(data.decode("utf-8"))
    if type(obj) is not dict or obj.keys() != {"findings"}:
        raise ValueError("expected a compact findings object")
    findings = obj["findings"]
    if type(findings) is not list or len(findings) > 4:
        raise ValueError("expected at most four findings")
    seen: set[tuple[str, int]] = set()
    for finding in findings:
        if type(finding) is not dict or finding.keys() != _FIELDS or type(finding["line"]) is not int:
            raise ValueError("invalid candidate fields")
        if any(
            type(finding[key]) is not str
            or len(finding[key]) > 1100
            or (key != "excerpt" and not finding[key].strip())
            for key in _FIELDS - {"line"}
        ):
            raise ValueError("invalid candidate text")
        if (
            finding["severity"] not in _SEVERITIES
            or any(c in finding["excerpt"] for c in ("\n", "\r"))
            or any(0xD800 <= ord(c) <= 0xDFFF for key in _FIELDS - {"line"} for c in finding[key])
        ):
            raise ValueError("invalid candidate text")
        key = finding["file"], finding["line"]
        source = patch.added.get(key)
        if key in seen or source is None or not _matches_excerpt(source, finding["excerpt"]):
            raise ValueError("candidate quote does not uniquely bind to added source")
        finding["excerpt"] = source
        seen.add(key)
    return findings


def run(diff: Path, diff_sha256: str, replies: list[Path]) -> int:
    """Read a frozen patch and complete reply bodies, without model or gate I/O."""
    if not 1 <= len(replies) <= _BATCH_LIMIT:
        print("code-forge: candidate-replay requires 1 to 16 replies", file=sys.stderr)
        return EXIT_CLI_ERROR
    try:
        patch = _freeze_patch(_read_file(diff, _DIFF_LIMIT), diff_sha256)
    except (OSError, ValueError, OverflowError):
        print("code-forge: candidate-replay cannot verify the frozen diff", file=sys.stderr)
        return EXIT_CLI_ERROR
    entries = []
    for index, path in enumerate(replies, start=1):
        try:
            data = _read_file(path, _REPLY_LIMIT)
            findings = _admit(data, patch)
        except (OSError, ValueError, OverflowError, RecursionError):
            entries.append({"reply": index, "status": "rejected", "candidates": []})
        else:
            entries.append(
                {
                    "reply": index,
                    "status": "source_bound",
                    "sha256": sha256(data).hexdigest(),
                    "candidates": findings,
                }
            )
    print(
        json.dumps(
            {
                "kind": "compact-candidate-replay-v1",
                "finding_status": "pending_semantic_review",
                "clean_pass": False,
                "coverage": {
                    "status": "unmeasured",
                    "diff_sha256": patch.digest,
                    "files_supplied": patch.files_supplied,
                    "hunks_supplied": patch.hunks_supplied,
                },
                "replies": entries,
            },
            sort_keys=True,
        )
    )
    return _REPLAY_PENDING
