# SPDX-License-Identifier: Apache-2.0
"""Local, immutable source ranges for explicitly selected review evidence."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from array import array
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path


class FrozenSourceError(ValueError):
    """The requested span cannot be proven to belong to the frozen tree."""


_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


@dataclass(frozen=True, slots=True)
class SourceSpan:
    repo_scope: str
    tree_oid: str
    blob_oid: str
    path: str
    start_line: int
    end_line: int
    source_digest: str
    side: str = "postimage"


@dataclass(frozen=True, slots=True)
class FrozenText:
    span: SourceSpan
    raw: bytes
    start_byte: int
    end_byte: int

    @property
    def text(self) -> str:
        return self.raw.decode("utf-8")


@dataclass(slots=True)
class _Blob:
    raw: bytes
    offsets: array

    @property
    def cache_bytes(self) -> int:
        return len(self.raw) + self.offsets.itemsize * len(self.offsets)


class FrozenSource:
    """Read ordinary Git blobs in one explicitly chosen repo and tree.

    Entry lookup is repeated even on a blob cache hit. No worktree reads,
    path normalization, symbolic ref resolution, or network retrieval.
    """

    def __init__(
        self,
        repo: Path,
        repo_scope: str,
        tree_oid: str,
        *,
        blob_limit: int,
        cache_limit: int,
        git_timeout: float,
        isolated_git: bool = False,
    ) -> None:
        if not repo_scope or not _OID.fullmatch(tree_oid):
            raise FrozenSourceError("explicit repository scope and tree object ID required")
        if type(blob_limit) is not int or blob_limit <= 0:
            raise FrozenSourceError("invalid blob limit")
        if type(cache_limit) is not int or cache_limit < 0 or not git_timeout > 0:
            raise FrozenSourceError("invalid cache limit or Git timeout")
        self.repo = repo
        self.repo_scope = repo_scope
        self.tree_oid = tree_oid
        self.blob_limit = blob_limit
        self.cache_limit = cache_limit
        self.git_timeout = git_timeout
        self.isolated_git = isolated_git
        self._cache: OrderedDict[str, _Blob] = OrderedDict()
        self.cache_bytes = 0
        self.git_calls = 0
        self.blob_reads = 0
        if self._git("cat-file", "-t", tree_oid) != b"tree\n":
            raise FrozenSourceError("object is not a tree")

    def _git(self, *args: str) -> bytes:
        # An explicit repository must not be redirected by ambient Git variables.
        if self.isolated_git:
            # The controlled local fixture does not forward backend secrets
            # or interpret inherited Git configuration/credentials.
            env = {
                k: os.environ[k]
                for k in ("PATH", "SYSTEMROOT", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP")
                if k in os.environ
            }
        else:
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_NO_LAZY_FETCH="1",
            GIT_OPTIONAL_LOCKS="0",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0",
            GIT_ALLOW_PROTOCOL="",
            LC_ALL="C",
        )
        self.git_calls += 1
        try:
            result = subprocess.run(
                ["git", "-C", str(self.repo), "--literal-pathspecs", *args],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=self.git_timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FrozenSourceError("local object read failed") from exc
        if result.returncode:
            raise FrozenSourceError("local object read failed")
        return result.stdout

    @staticmethod
    def _path_bytes(path: str) -> bytes:
        if not isinstance(path, str) or any(part in ("", ".", "..") for part in path.split("/")):
            raise FrozenSourceError("exact Git path required")
        if "\x00" in path:
            raise FrozenSourceError("invalid Git path")
        try:
            return path.encode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise FrozenSourceError("path cannot be encoded") from exc

    def _entry(self, path: str) -> str:
        expected = self._path_bytes(path)
        entry = self._git("ls-tree", "-z", self.tree_oid, "--", path)
        try:
            metadata, raw_path = entry[:-1].split(b"\t", 1)
            mode, kind, oid = metadata.split(b" ")
        except ValueError as exc:
            raise FrozenSourceError("missing or ambiguous tree entry") from exc
        if not entry.endswith(b"\0") or raw_path != expected:
            raise FrozenSourceError("entry path does not match")
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise FrozenSourceError("entry is not an ordinary file")
        try:
            value = oid.decode("ascii")
        except UnicodeError as exc:
            raise FrozenSourceError("invalid blob object ID") from exc
        if not _OID.fullmatch(value):
            raise FrozenSourceError("invalid blob object ID")
        return value

    def _blob(self, oid: str) -> _Blob:
        if oid in self._cache:
            self._cache.move_to_end(oid)
            return self._cache[oid]
        try:
            size = int(self._git("cat-file", "-s", oid))
        except ValueError as exc:
            raise FrozenSourceError("invalid blob size") from exc
        if not 0 <= size <= self.blob_limit:
            raise FrozenSourceError("blob exceeds limit")
        raw = self._git("cat-file", "blob", oid)
        self.blob_reads += 1
        if len(raw) != size:
            raise FrozenSourceError("blob size mismatch")
        # Git object hash includes the header and exact bytes.
        algo = "sha1" if len(oid) == 40 else "sha256"
        object_hash = hashlib.new(algo, usedforsecurity=False)
        object_hash.update(f"blob {size}\0".encode())
        object_hash.update(raw)
        if object_hash.hexdigest() != oid:
            raise FrozenSourceError("blob object digest mismatch")
        offsets = array("Q", [0])
        cursor = raw.find(b"\n")
        while cursor != -1:
            offsets.append(cursor + 1)
            cursor = raw.find(b"\n", cursor + 1)
        if offsets[-1] != size:
            offsets.append(size)
        result = _Blob(raw, offsets)
        if result.cache_bytes <= self.cache_limit:
            while self._cache and self.cache_bytes + result.cache_bytes > self.cache_limit:
                _, evicted = self._cache.popitem(last=False)
                self.cache_bytes -= evicted.cache_bytes
            self._cache[oid] = result
            self.cache_bytes += result.cache_bytes
        return result

    def read(
        self, path: str, start_line: int, end_line: int, *, expected_blob: str | None = None
    ) -> FrozenText:
        oid = self._entry(path)
        if expected_blob is not None and oid != expected_blob:
            raise FrozenSourceError("blob does not belong to tree path")
        blob = self._blob(oid)
        if (
            type(start_line) is not int
            or type(end_line) is not int
            or not 1 <= start_line <= end_line < len(blob.offsets)
        ):
            raise FrozenSourceError("line range outside frozen blob")
        lo, hi = blob.offsets[start_line - 1], blob.offsets[end_line]
        raw = blob.raw[lo:hi]
        try:
            raw.decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise FrozenSourceError("span is not UTF-8") from exc
        span = SourceSpan(
            self.repo_scope,
            self.tree_oid,
            oid,
            path,
            start_line,
            end_line,
            hashlib.sha256(raw).hexdigest(),
        )
        return FrozenText(span, raw, lo, hi)

    def recover(self, span: SourceSpan) -> FrozenText:
        if (span.repo_scope, span.tree_oid, span.side) != (self.repo_scope, self.tree_oid, "postimage"):
            raise FrozenSourceError("source scope mismatch")
        result = self.read(span.path, span.start_line, span.end_line, expected_blob=span.blob_oid)
        if result.span != span:
            raise FrozenSourceError("source span digest mismatch")
        return result
