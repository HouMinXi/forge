# SPDX-License-Identifier: Apache-2.0
"""Offline intake for fixture-host-v1 bundles. This never returns a review verdict."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import tempfile
from time import monotonic

from .candidate_replay import _freeze_patch
from .diff import annotated_diff_prompt_block
from .llm_invoke import loads_reply_json

SCHEMA = "forge-offline-candidate-input-v1"
PROFILE = "forge-annotated-myers-u3-v1"
ADAPTER = {"adapter_id": "fixture-host", "adapter_version": "1"}
_LIMIT = 2 * 1024 * 1024
_GIT_METADATA_LIMIT = 4096
_GIT_STDERR_LIMIT = 16 * 1024
_GIT_BLOB_LIMIT = 128 * 1024
_GIT_TIMEOUT = 5
_NAMES = ("subject.patch", "request.json", "prompt.utf8", "reply.utf8", "pass-validation.json")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_OID = re.compile(r"[0-9a-f]{40}")
_PATH = re.compile(r"[A-Za-z0-9_./-]{1,256}")
_ROLE = {
    "qodo": "structural code reviewer: correctness and logic errors",
    "expert": "senior engineer: SOLID, architecture, security",
    "adversarial": "adversarial QE: assume bugs exist",
}


class Unavailable(ValueError):
    """Missing or unsupported capture; not equivalent to no findings."""


def digest(data):
    return {"sha256": sha256(data).hexdigest(), "bytes": len(data)}


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n").encode()


def _strict(raw):
    value = loads_reply_json(raw.decode("utf-8"))
    remaining = [value]
    while remaining:
        item = remaining.pop()
        if type(item) is float and not math.isfinite(item):
            raise ValueError("nonfinite JSON")
        if type(item) is dict:
            remaining.extend(item)
            remaining.extend(item.values())
        elif type(item) is list:
            remaining.extend(item)
        elif type(item) is str and any(0xD800 <= ord(c) <= 0xDFFF for c in item):
            raise ValueError("invalid Unicode")
    return value


def _read(dirfd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > _LIMIT:
            raise ValueError("invalid artifact")
        data = stream.read(_LIMIT + 1)
        after = os.stat(name, dir_fd=dirfd, follow_symlinks=False)

        def key(st):
            return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

        if len(data) != before.st_size or key(os.fstat(fd)) != key(before) or key(after) != key(before):
            raise ValueError("artifact changed while reading")
        return data


def _fields(value, names):
    if type(value) is not dict or set(value) != set(names.split()):
        raise ValueError("invalid object shape")


def _shape_ref(ref, name, data, *, path="path", sha="sha256", size="bytes"):
    if ref[path] != name or type(ref[size]) is not int:
        raise ValueError("invalid reference")
    if digest(data) != {"sha256": ref[sha], "bytes": ref[size]}:
        raise ValueError("artifact mismatch")


def _safe_path(path):
    return (
        type(path) is str
        and _PATH.fullmatch(path)
        and all(part not in ("", ".", "..", ".git") for part in path.split("/"))
    )


def _git(repo, *args, stdout_limit=_GIT_METADATA_LIMIT):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_ALLOW_PROTOCOL="",
        LC_ALL="C",
    )
    deadline = monotonic() + _GIT_TIMEOUT
    command = ["git", "-C", str(repo), *args]
    try:
        with subprocess.Popen(
            command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as process:
            try:
                with selectors.DefaultSelector() as pipes:
                    pipes.register(process.stdout, selectors.EVENT_READ, "stdout")
                    pipes.register(process.stderr, selectors.EVENT_READ, "stderr")
                    stdout = bytearray()
                    stderr_left = _GIT_STDERR_LIMIT
                    while pipes.get_map():
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise Unavailable("git output timed out")
                        for key, _ in pipes.select(remaining):
                            is_stdout = key.data == "stdout"
                            left = stdout_limit - len(stdout) if is_stdout else stderr_left
                            chunk = os.read(key.fd, min(65536, left + 1))
                            if not chunk:
                                pipes.unregister(key.fd)
                            elif len(chunk) > left:
                                raise Unavailable("git output exceeds fixture profile")
                            elif is_stdout:
                                stdout.extend(chunk)
                            else:
                                stderr_left -= len(chunk)
                if process.wait(timeout=max(0, deadline - monotonic())):
                    raise Unavailable("git objects unavailable")
                return bytes(stdout)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unavailable("git objects unavailable") from exc


def _blob(repo, rev, path, *, missing=False):
    row = _git(repo, "ls-tree", "-z", rev, "--", path)
    if not row and missing:
        return None, None, b""
    if not row.endswith(b"\0") or row.count(b"\0") != 1:
        raise Unavailable("path not a single blob")
    meta, name = row[:-1].split(b"\t", 1)
    mode, kind, oid = meta.decode("ascii").split()
    if name.decode("utf-8") != path or mode not in ("100644", "100755") or kind != "blob":
        raise Unavailable("unsupported file type")
    if int(_git(repo, "cat-file", "-s", oid)) > _GIT_BLOB_LIMIT:
        raise Unavailable("blob exceeds fixture profile")
    data = _git(repo, "cat-file", "blob", oid, stdout_limit=_GIT_BLOB_LIMIT)
    if b"\0" in data:
        raise Unavailable("binary source")
    try:
        data.decode("utf-8")
    except UnicodeError as exc:
        raise Unavailable("non-UTF8 source") from exc
    return mode, oid, data


def _lf_lines(text):
    # Keep real terminators. A terminal separator does not start a new line.
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _subject(repo, spec, patch_raw):
    _fields(spec, "repository_id object_format base_commit base_tree head_commit head_tree patch files")
    if spec["object_format"] != "sha1" or spec["repository_id"] != "fixture/evidence-replay":
        raise Unavailable("unsupported repository profile")
    base, head = spec["base_commit"], spec["head_commit"]
    if any(type(rev) is not str or not _OID.fullmatch(rev) for rev in (base, head)):
        raise ValueError("invalid commit")
    ref = spec["patch"]
    _fields(ref, "path sha256 bytes scope_paths render_profile")
    if ref["render_profile"] != PROFILE:
        raise Unavailable("unsupported renderer")
    _shape_ref(ref, "subject.patch", patch_raw)
    paths = ref["scope_paths"]
    if type(paths) is not list or len(paths) != 1 or not _safe_path(paths[0]):
        raise Unavailable("fixture profile requires one scope path")
    path = paths[0]

    objects = (
        _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").decode().rstrip("\n")
    )
    if not Path(objects).is_absolute() or "\n" in objects or "\r" in objects:
        raise ValueError("invalid object directory")
    with tempfile.TemporaryDirectory(prefix="forge-evidence-replay-") as tmp:
        bare = Path(tmp)
        _git(bare, "init", "-q", "--bare", "--template=", "--object-format=sha1")
        (bare / "objects/info/alternates").write_text(objects + "\n", encoding="utf-8")
        for rev, field in ((base, "base_tree"), (head, "head_tree")):
            if _git(bare, "cat-file", "-t", rev) != b"commit\n":
                raise ValueError("expected commit object")
            if _git(bare, "rev-parse", rev + "^{tree}").decode().strip() != spec[field]:
                raise ValueError("tree mismatch")
        bm, bo, _ = _blob(bare, base, path, missing=True)
        hm, ho, data = _blob(bare, head, path)
        row = {
            "path": path,
            "change_kind": "modified" if bm else "added",
            "base_mode": bm,
            "head_mode": hm,
            "base_blob": bo,
            "head_blob": ho,
            "head_sha256": digest(data)["sha256"],
        }
        if spec["files"] != [row]:
            raise ValueError("blob mismatch")
        rebuilt = _git(
            bare,
            "--attr-source=" + head,
            "--literal-pathspecs",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--no-renames",
            "--diff-algorithm=myers",
            "--no-indent-heuristic",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--full-index",
            "-U3",
            base,
            head,
            "--",
            path,
            stdout_limit=_LIMIT,
        )
        if rebuilt != patch_raw:
            raise ValueError("patch mismatch")
    # Split only on LF. A coordinate quote keeps CR, tabs, spaces, and BOM.
    return {path: (ho, _lf_lines(data.decode("utf-8")))}


def _validate(dirfd, repo):
    manifest = _strict(_read(dirfd, "manifest.json"))
    _fields(manifest, "schema_version capture subject request response original_pass host_binding")
    if manifest["schema_version"] != SCHEMA:
        raise Unavailable("unsupported capture schema")
    host_ref = manifest["host_binding"]
    _fields(host_ref, "record_path record_sha256 record_bytes")
    bind_raw = _read(dirfd, "attempt-binding.json")
    _shape_ref(
        host_ref,
        "attempt-binding.json",
        bind_raw,
        path="record_path",
        sha="record_sha256",
        size="record_bytes",
    )
    binding = _strict(bind_raw)
    _fields(binding, "schema_version capture subject_sha256 files")
    capture = manifest["capture"]
    for record in (capture, binding["capture"]):
        if type(record) is not dict:
            raise ValueError("invalid capture identity")
        if "complete" not in record:
            raise Unavailable("completion marker missing")
        if type(record["complete"]) is not bool:
            raise ValueError("invalid completion marker")
    _fields(
        capture,
        "adapter_id adapter_version producer_revision run_id call_id pass_name attempt_index complete",
    )
    if binding["schema_version"] != SCHEMA or any(capture[k] != v for k, v in ADAPTER.items()):
        raise Unavailable("unsupported host adapter")
    if not capture["complete"] or not binding["capture"]["complete"]:
        raise Unavailable("capture not complete")
    if (
        not all(type(capture[k]) is str and _ID.fullmatch(capture[k]) for k in ("run_id", "call_id"))
        or type(capture["producer_revision"]) is not str
        or not _OID.fullmatch(capture["producer_revision"])
        or type(capture["pass_name"]) is not str
        or capture["pass_name"] not in _ROLE
        or type(capture["attempt_index"]) is not int
        or capture["attempt_index"] < 1
    ):
        raise ValueError("invalid host identity")
    subject = manifest["subject"]
    s_hash = digest(json_bytes(subject))["sha256"]
    if json_bytes(binding["capture"]) != json_bytes(capture) or binding["subject_sha256"] != s_hash:
        raise ValueError("host identity mismatch")

    files = {name: _read(dirfd, name) for name in _NAMES}
    if json_bytes(binding["files"]) != json_bytes({name: digest(data) for name, data in files.items()}):
        raise ValueError("host artifact mismatch")
    req, resp, diag = (manifest[k] for k in ("request", "response", "original_pass"))
    _fields(
        req,
        "record_path record_sha256 record_bytes prompt_path prompt_sha256 prompt_bytes subject_patch_sha256",
    )
    _fields(resp, "path sha256 bytes capture_kind")
    _fields(diag, "integrity rejection_code diagnostic_path diagnostic_sha256 diagnostic_bytes")
    for ref, name, path, sha, size in (
        (req, "request.json", "record_path", "record_sha256", "record_bytes"),
        (req, "prompt.utf8", "prompt_path", "prompt_sha256", "prompt_bytes"),
        (resp, "reply.utf8", "path", "sha256", "bytes"),
        (diag, "pass-validation.json", "diagnostic_path", "diagnostic_sha256", "diagnostic_bytes"),
    ):
        _shape_ref(ref, name, files[name], path=path, sha=sha, size=size)
    if resp["capture_kind"] != "complete-model-content-utf8":
        raise Unavailable("unsupported response kind")
    expected_request = {
        "capture": capture,
        "subject_sha256": s_hash,
        "patch": digest(files["subject.patch"]),
        "prompt": digest(files["prompt.utf8"]),
    }
    if json_bytes(_strict(files["request.json"])) != json_bytes(expected_request):
        raise ValueError("request binding mismatch")
    diagnostic = _strict(files["pass-validation.json"])
    _fields(diagnostic, "capture integrity rejection_code")
    expected_diagnostic = {
        "capture": capture,
        "integrity": diag["integrity"],
        "rejection_code": diag["rejection_code"],
    }
    if json_bytes(diagnostic) != json_bytes(expected_diagnostic):
        raise ValueError("diagnostic binding mismatch")
    if req["subject_patch_sha256"] != expected_request["patch"]["sha256"]:
        raise ValueError("patch binding mismatch")

    lines = _subject(repo, subject, files["subject.patch"])
    patch = _freeze_patch(files["subject.patch"], req["subject_patch_sha256"])
    block = annotated_diff_prompt_block(files["subject.patch"].decode("utf-8"))
    tail = "\nYou are a " + _ROLE[capture["pass_name"]] + ". Review this diff.\n"
    actual_prompt = files["prompt.utf8"].decode("utf-8")
    if not actual_prompt.endswith(block + tail):
        raise ValueError("prompt rendering mismatch")
    body = _strict(files["reply.utf8"])
    if type(body) is not dict or type(body.get("findings")) is not list or len(body["findings"]) > 128:
        raise ValueError("invalid response envelope")
    if diag["integrity"] == "complete" and diag["rejection_code"] is None:
        return {"status": "not_applicable", "original_pass": "complete", "candidates": []}
    if (diag["integrity"], diag["rejection_code"]) != ("incomplete", "pass_excerpt_evidence_failed"):
        raise Unavailable("unsupported original pass disposition")
    candidates = [_candidate(f, i, capture, lines, patch.added) for i, f in enumerate(body["findings"])]
    return {"status": "processed", "original_pass": "incomplete", "candidates": candidates}


def _candidate(finding, index, capture, source, added):
    identity = [capture[k] for k in ("run_id", "call_id", "pass_name", "attempt_index")]
    row = {"index": index, "id": digest(json_bytes([SCHEMA, *identity, index]))["sha256"]}
    reason = "invalid_candidate"
    if type(finding) is dict:
        path, line, quote = (finding.get(k) for k in ("file", "line", "excerpt"))
        severity, description = (finding.get(k) for k in ("severity", "description"))
        if (
            _safe_path(path)
            and type(line) is int
            and line >= 1
            and type(quote) is str
            and 0 < len(quote) <= 8192
            and type(severity) is str
            and severity in ("P0", "P1", "P2", "P3")
            and type(description) is str
            and 0 < len(description) <= 8192
            and description.strip()
        ):
            blob, material = source.get(path, (None, []))
            end_line = line - 1 + len(_lf_lines(quote))
            actual = "".join(material[line - 1 : end_line])
            matches = actual == quote or (not quote.endswith("\n") and actual == quote + "\n")
            # First-phase profile accepts exact quotes beginning at the anchor.
            # No shift, fallback, or end-of-line normalization.
            if (path, line) not in added:
                reason = "anchor_not_added"
            elif not matches:
                reason = "quote_mismatch"
            else:
                return row | {
                    "status": "pending_semantic_review",
                    "file": path,
                    "line": line,
                    "end_line": end_line,
                    "head_blob": blob,
                    "quote_sha256": digest(quote.encode("utf-8"))["sha256"],
                    "finding": {"severity": severity, "description": description},
                }
    return row | {"status": "rejected", "reason": reason}


def replay(directory, repository):
    """Return deterministic sidecar data without touching original artifacts."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            result = _validate(fd, repository)
        finally:
            os.close(fd)
    except (FileNotFoundError, Unavailable):
        result = {"status": "unavailable", "reason": "capture_or_profile_unavailable", "candidates": []}
    except (OSError, TypeError, ValueError, KeyError, OverflowError, RecursionError):
        result = {"status": "rejected", "reason": "invalid_capture", "candidates": []}
    return {"schema_version": "forge-offline-candidate-sidecar-v1", "review_credit": False, **result}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("repository", type=Path)
    args = parser.parse_args(argv)
    report = replay(args.bundle, args.repository)
    print(json_bytes(report).decode("ascii"), end="")
    return 3 if report["status"] in ("processed", "not_applicable") else 2


if __name__ == "__main__":
    raise SystemExit(main())
