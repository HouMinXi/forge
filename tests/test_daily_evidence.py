# SPDX-License-Identifier: Apache-2.0
"""Exercise the opt-in daily command without a project gate or production backend."""

import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from code_forge.source import compute_source_hash
from code_forge.verify import parse_diff_files, run_verify


DIFF = """diff --git a/board.dts b/board.dts
--- a/board.dts
+++ b/board.dts
@@ -1 +1 @@
-/ { value = <1>; };
+/ { value = <2>; };
"""
REQUEST = {
    "kind": "daily-request-v1",
    "repo_key": "1" * 32,
    "attempt_id": "2" * 32,
    "comparison_id": "3" * 64,
    "policy_sha256": "4" * 64,
    "group_digest": "5" * 64,
    "base": "6" * 40,
    "target": "7" * 40,
    "number": 1,
    "backend": "fixture",
    "model": "local-test",
    "files": ["board.dts"],
    "diff": DIFF,
}


@pytest.fixture
def backend(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = payload["messages"][0]["content"]
            server.prompts.append(prompt)
            answer = server.answer(prompt)
            body = json.dumps(
                {
                    "choices": [
                        {"message": {"content": json.dumps(answer)}, "finish_reason": server.finish}
                    ]
                }
            ).encode()
            if payload.get("stream"):
                chunk = {
                    "choices": [
                        {"delta": {"content": json.dumps(answer)}, "finish_reason": server.finish}
                    ]
                }
                body = b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.prompts = []
        server.finish = "stop"
        server.answer = lambda prompt: {
            "findings": [],
            "code_excerpts": [
                {"file": "board.dts", "start_line": 1, "end_line": 1, "content": "/ { value = <2>; };"}
            ],
        }
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            json.dumps(
                {
                    "backends": {
                        "fixture": {
                            "type": "api",
                            "format": "openai",
                            "model": "local-test",
                            "timeout_s": 5,
                            "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                            "api_key_env": "FIXTURE_KEY",
                        }
                    }
                }
            )
        )
        cfg.chmod(0o600)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=3)


def invoke(root, request=REQUEST, *, digest=None):
    path = root / "request.json"
    data = request if isinstance(request, bytes) else json.dumps(request).encode()
    path.write_bytes(data)
    path.chmod(0o600)
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "code_forge",
            "daily-evidence",
            "--request",
            str(path),
            "--request-sha256",
            digest or hashlib.sha256(data).hexdigest(),
            "--output",
            str(root / "out"),
        ],
        cwd=root,
        timeout=30,
        capture_output=True,
        check=False,
        env={
            "PATH": os.defpath,
            "HOME": str(root),
            "FORGE_CONFIG_DIR": str(root),
            "PYTHONPATH": os.pathsep.join(sys.path),
            "FIXTURE_KEY": "synthetic-test-only",
            "NO_PROXY": "*",
            "FORGE_L1_SERIAL": "1",
        },
    )


@pytest.mark.parametrize("skip", [False, True])
def test_each_review_acknowledges_linked_context(tmp_path, backend, skip):
    link = {
        "symbol": "sample",
        "side": "target",
        "left": [1, "board.dts", 1, "/ { value = <2>; };"],
        "right": [2, "driver.c", 9, "int sample = 2;"],
    }
    answer = backend.answer
    backend.answer = lambda prompt: (
        answer(prompt) | {"links": [] if skip and "senior engineer:" in prompt else [1]}
    )
    result = invoke(tmp_path, REQUEST | {"links": [link]})
    assert len(backend.prompts) == 3 and all("int sample = 2;" in p for p in backend.prompts)
    assert (result.returncode == 0) == (not skip)
    assert (tmp_path / "out/report.json").exists() == (not skip)


@pytest.mark.parametrize("piece", [0, 1])
def test_fragment_boundaries_reach_review_and_falsification(tmp_path, backend, piece):
    prefix = (
        "diff --git a/new b/new\nnew file mode 100644\nindex 0000000..1234567\n"
        "--- /dev/null\n+++ b/new\n@@ -0,0 +1,2 @@\n+FIRST = 1\n"
    )
    suffix = "+LAST = 2\n"
    patch = prefix + suffix
    text = (prefix, suffix)[piece]
    first = 1 if piece == 0 else 8
    left = 0 if piece == 0 else len(prefix)
    right = left + len(text)
    part = dict(
        index=2,
        start=left,
        end=right,
        patch_line=first,
        patch_offset=left,
        base_line=0,
        target_line=2 if piece else 0,
        patch_sha256=hashlib.sha256(patch.encode()).hexdigest(),
        patch_bytes=len(patch),
        status="A",
        base_mode="000000",
        target_mode="100644",
        base_oid=None,
        target_oid="1234567" + "1" * 33,
        base_path=None,
        target_path="new",
    )
    request = REQUEST | dict(
        kind="daily-request-v2", parts=[part], files=["new"], diff=text, number=piece + 1
    )

    def answer(prompt):
        if prompt.startswith("You are a code review verifier"):
            return {"verdict": "UNCERTAIN", "reasoning": "The configuration contract is not known."}
        file = "daily-patch/2.patch"
        last = first + len(text.splitlines()) - 1
        findings = []
        if "senior engineer:" in prompt:
            findings.append(
                {
                    "file": file,
                    "line": last,
                    "severity": "P2",
                    "description": "Value out of range",
                    "excerpt": text.splitlines()[-1],
                }
            )
        return {
            "findings": findings,
            "operations": [2],
            "code_excerpts": [
                {"file": file, "start_line": first, "end_line": last, "content": text.splitlines()}
            ],
        }

    backend.answer = answer
    result = invoke(tmp_path, request)
    assert result.returncode == 0 and len(backend.prompts) == 4, result.stderr
    marker = f"daily-patch/2.patch: partial [{left},{right}) of {len(patch)} bytes"
    assert all(marker in p and "not a truncated change" in p for p in backend.prompts)


def test_cli_collects_three_raw_replies_but_no_commit_receipt(tmp_path, backend):
    result = invoke(tmp_path)
    assert result.returncode == 0, result.stderr
    assert not result.stdout and not (tmp_path / ".code-forge").exists()
    assert len(backend.prompts) == 3 and all("board.dts" in p for p in backend.prompts)
    path = tmp_path / "out/report.json"
    assert list(path.parent.iterdir()) == [path]
    assert path.stat().st_mode & 0o777 == 0o600
    body = path.read_bytes()
    assert b"synthetic-test-only" not in body
    record = json.loads(body)
    assert record["kind"] == "daily-evidence-v2" and record["falsifications"] == {}
    assert (
        record["request_sha256"] == hashlib.sha256((tmp_path / "request.json").read_bytes()).hexdigest()
    )
    assert record["source_hash"] == compute_source_hash(git_diff=DIFF)
    assert record["findings"] == [] and record["checks"] == 8
    assert set(record["responses"]) == {"qodo", "expert", "adversarial"}
    assert all(json.loads(raw) == backend.answer("") for raw in record["responses"].values())
    receipts = tmp_path / ".code-forge/receipts"
    receipts.mkdir(parents=True)
    for i in range(1, 4):
        (receipts / f"receipt-c1p{i}.json").write_bytes(body)
    verification = run_verify(
        tmp_path,
        record["source_hash"],
        parse_diff_files(DIFF),
        diff_text=DIFF,
        required_cycles=1,
        respect_floor=False,
    )
    assert not verification.passed and "corrupt receipt" in verification.reason


@pytest.mark.parametrize(
    "change",
    [
        {"files": ["other.dts"]},
        {"files": ["../board.dts"]},
        {"target": REQUEST["base"]},
        {"number": True},
        {"model": "other"},
        {"backend": "other"},
        {"command": "ignored"},
        {"diff": DIFF.replace("+1 @@", "+1,3 @@")},
        {"diff": DIFF + DIFF},
        {"diff": DIFF.replace("+1 @@", "+0,0 @@").split("+/")[0]},
    ],
)
def test_invalid_request_does_not_send(tmp_path, backend, change):
    result = invoke(tmp_path, REQUEST | change)
    assert result.returncode == 2 and not backend.prompts
    assert not (tmp_path / "out").exists()


def test_duplicate_request_fields_and_unbound_request(tmp_path, backend):
    raw = json.dumps(REQUEST).encode()
    assert invoke(tmp_path, raw[:-1] + b',"number":1}').returncode == 2
    assert invoke(tmp_path, digest="0" * 64).returncode == 2
    assert not backend.prompts


def _modified(name, index, start, body, *, prefix="", suffix=""):
    patch = prefix + body + suffix
    return dict(
        index=index,
        start=start,
        end=start + len(body.encode()),
        patch_offset=len(prefix.encode()),
        patch_line=1 + prefix.count("\n"),
        patch_bytes=len(patch.encode()),
        patch_sha256=hashlib.sha256(patch.encode()).hexdigest(),
        status="M",
        base_path=name,
        target_path=name,
        base_oid="1" * 40,
        target_oid="2" * 40,
        base_mode="100644",
        target_mode="100644",
        base_line=0,
        target_line=0,
    )


def _header(name):
    return f"diff --git a/{name} b/{name}\nindex 1111111..2222222 100644\n--- a/{name}\n+++ b/{name}\n"


@pytest.fixture
def mixed_group():
    prefix = _header("a") + "@@ -1 +1 @@\n-old\n+new\n"
    first = "@@ -10 +10 @@\n-x\n+y\n"
    middle = _header("board.dts") + DIFF[DIFF.index("@@") :]
    last = _header("z") + "@@ -1 +1 @@\n-previous\n"
    a = _modified("a", 3, 500, first, prefix=prefix) | {"base_line": 10, "target_line": 10}
    b = _modified("board.dts", 4, a["end"], middle)
    z = _modified("z", 5, b["end"], last, suffix="+value\n")
    return REQUEST | dict(
        kind="daily-request-v2",
        parts=[a, b, z],
        files=["a", "board.dts", "z"],
        diff=first + middle + last,
        number=2,
    )


@pytest.mark.parametrize("old,new", [("", ""), ("i/", "w/"), ("a/", "b/")])
def test_partial_patch_preserves_git_prefix_pair(old, new):
    from code_forge.daily_evidence import parse_request

    first = _header("f").replace("a/f", old + "f").replace("b/f", new + "f") + "@@ -1 +1 @@\n-old\n"
    part = _modified("f", 0, 0, first, suffix="+new\n")
    request = REQUEST | dict(kind="daily-request-v2", parts=[part], files=["f"], diff=first)
    assert parse_request(json.dumps(request).encode()) == request
    request["diff"] = first.replace("+++ " + new + "f", "+++ " + new + "g")
    with pytest.raises(ValueError, match="path mismatch"):
        parse_request(json.dumps(request).encode())


def test_partial_patch_rejects_metadata_without_body():
    from code_forge.daily_evidence import parse_request

    head = _header("f")
    part = _modified("f", 0, 0, head, suffix="@@ -1 +1 @@\n-a\n+b\n")
    request = REQUEST | dict(kind="daily-request-v2", parts=[part], files=["f"], diff=head)
    for text in (head, head.replace("+++ b/f", "+++ b/g")):
        with pytest.raises(ValueError, match="partial patch"):
            parse_request(json.dumps(request | {"diff": text}).encode())

    for invalid in ("@@ -2 +2 @@\n", "-a\nrename from other\n", "\\ No newline at end of file\n", "\n"):
        text = head + "@@ -1 +1 @@\n" + invalid
        part = _modified("f", 0, 0, text, suffix="+b\n")
        with pytest.raises(ValueError, match="partial patch"):
            parse_request(json.dumps(request | {"diff": text, "parts": [part]}).encode())


def test_continuation_validates_all_literal_records():
    from code_forge.daily_evidence import parse_request

    def parse(text):
        prefix = _header("f") + "@@ -1,2 +1,2 @@\n keep\n"
        part = _modified("f", 1, len(prefix), text, prefix=prefix) | {"base_line": 2, "target_line": 2}
        doc = REQUEST | dict(kind="daily-request-v2", parts=[part], files=["f"], diff=text)
        return parse_request(json.dumps(doc).encode())

    # These are two signed source records, not a file header.
    assert parse("--- a/other\n+++ b/other\n")["files"] == ["f"]
    for text in ("index abc..def\n", "-a\nrename from f\n", "@@-2 +2 @@\n", "\\other\n"):
        with pytest.raises(ValueError, match="continuation"):
            parse(text)


def test_mixed_group_spans_two_file_boundaries(mixed_group):
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import review_input

    review = review_input(parse_request(json.dumps(mixed_group).encode()))
    assert review.files == ["daily-patch/3.patch", "board.dts", "daily-patch/5.patch"]
    assert review.patches[review.files[0]][1] == ["@@ -10 +10 @@", "-x", "+y"]
    assert review.patches[review.files[-1]][1][-1] == "-previous"
    quotes = [
        dict(file="daily-patch/3.patch", start_line=9, end_line=10, content=["-x", "+y"]),
        dict(
            file="daily-patch/5.patch",
            start_line=1,
            end_line=6,
            content=_header("z").splitlines() + ["@@ -1 +1 @@", "-previous"],
        ),
    ]
    review.check_operations(dict(operations=[3, 5], code_excerpts=quotes))
    with pytest.raises(ValueError, match="reordered"):
        review.check_operations(dict(operations=[5, 3], code_excerpts=quotes))


@pytest.mark.parametrize(
    "fault", ["duplicate", "order", "gap", "middle", "unfinished", "cursor", "path"]
)
def test_mixed_group_rejects_inconsistent_parts(mixed_group, fault):
    from code_forge.daily_evidence import parse_request

    a, b, z = mixed_group["parts"]
    if fault == "duplicate":
        b["index"] = 3
    elif fault == "order":
        b["index"] = 2
    elif fault == "gap":
        b["start"] += 1
    elif fault == "middle":
        b.update(patch_offset=20, patch_bytes=b["patch_bytes"] + 20, patch_line=3)
    elif fault == "unfinished":
        a["patch_bytes"] += 1
    elif fault == "cursor":
        a["target_line"] += 1
    else:
        mixed_group["files"][-1] = z["base_path"] = z["target_path"] = "other"
    with pytest.raises(ValueError, match="patch part|continuation|path mismatch"):
        parse_request(json.dumps(mixed_group).encode())


@pytest.mark.parametrize(
    "metadata",
    ["old mode 100644\nnew mode 100755", "new file mode 120000", "index 1111111..2222222 160000"],
)
def test_ordinary_patch_rejects_unsupported_file_types(metadata):
    from code_forge.daily_evidence import parse_request

    diff = DIFF.replace("--- a/", metadata + "\n--- a/")
    with pytest.raises(ValueError, match="unsupported"):
        parse_request(json.dumps(REQUEST | {"diff": diff}).encode())


def test_binary_notice_cannot_be_a_partial_text_patch():
    from code_forge.daily_evidence import parse_request

    first = "diff --git a/f b/f\nindex 1111111..2222222 100644\nBinary files a/f and b/f differ\n"
    part = _modified("f", 0, 0, first, suffix="payload\n")
    request = REQUEST | dict(kind="daily-request-v2", parts=[part], files=["f"], diff=first)
    with pytest.raises(ValueError, match="unsupported"):
        parse_request(json.dumps(request).encode())


def test_zero_context_removal_in_mixed_patch_requires_deleted_line():
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import review_input

    patch = _header("f") + "@@ -1 +1 @@\n-old\n+new\n@@ -15 +14,0 @@\n-deleted\n"
    request = REQUEST | dict(
        kind="daily-request-v2", parts=[_modified("f", 1, 0, patch)], files=["f"], diff=patch
    )
    review = review_input(parse_request(json.dumps(request).encode()))
    assert review.files == ["daily-patch/1.patch"]
    quote = dict(file="daily-patch/1.patch", start_line=1, end_line=9, content=patch.splitlines())
    review.check_operations(dict(operations=[1], code_excerpts=[quote]))
    quote.update(end_line=8, content=patch.splitlines()[:-1])
    with pytest.raises(ValueError, match="fragment witness"):
        review.check_operations(dict(operations=[1], code_excerpts=[quote]))


def test_patch_document_context_lists_absolute_literal_lines():
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import review_input

    patch = _header("f") + "@@ -1 +1 @@\n-old\n+new\n@@ -15 +14,0 @@\n-deleted\n"
    request = REQUEST | dict(
        kind="daily-request-v2", parts=[_modified("f", 1, 0, patch)], files=["f"], diff=patch
    )
    review = review_input(parse_request(json.dumps(request).encode()))
    lines = patch.removesuffix("\n").split("\n")
    for number, line in enumerate(lines, 1):
        assert f"{number}\t{line}" in review.context
    assert "Required witnesses:" in review.context
    assert "daily-patch/1.patch header: lines 1-4, quote all lines" in review.context
    assert (
        "daily-patch/1.patch hunk 1: lines 6-7, quote at least one + line and one - line"
        in review.context
    )
    assert "daily-patch/1.patch hunk 2: lines 9-9, quote at least one - line" in review.context
    quote = dict(file="daily-patch/1.patch", start_line=1, end_line=len(lines), content=lines)
    review.check_operations(dict(operations=[1], code_excerpts=[quote]))
    quote["content"] = ["+" + line for line in lines]
    with pytest.raises(ValueError, match="literal patch quote"):
        review.check_operations(dict(operations=[1], code_excerpts=[quote]))


def test_patch_excerpt_normalization_accepts_synthetic_prefix_and_relative_lines():
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import normalize_patch_excerpts, review_input

    patch = _header("f") + "@@ -1 +1 @@\n-old\n+new\n@@ -15 +14,0 @@\n-deleted\n"
    request = REQUEST | dict(
        kind="daily-request-v2", parts=[_modified("f", 1, 0, patch)], files=["f"], diff=patch
    )
    review = review_input(parse_request(json.dumps(request).encode()))
    lines = patch.removesuffix("\n").split("\n")
    reply = dict(
        operations=[1],
        code_excerpts=[
            dict(
                file="daily-patch/1.patch",
                start_line=1,
                end_line=len(lines),
                content=["+" + line for line in lines],
            )
        ],
    )
    normalize_patch_excerpts(reply, review.patches)
    review.check_operations(reply)
    assert reply["code_excerpts"][0]["content"] == lines


def test_patch_excerpt_normalization_handles_partial_relative_lines_and_repeats():
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import normalize_patch_excerpts, review_input

    prefix = _header("f") + "@@ -1 +1 @@\n-old\n+new\n"
    body = " }\n+a\n+b\n+c\n+d\n+e\n+f\n }\n"
    request = REQUEST | dict(
        kind="daily-request-v2",
        parts=[
            _modified("f", 1, len(prefix.encode()), body, prefix=prefix)
            | {"base_line": 10, "target_line": 10}
        ],
        files=["f"],
        diff=body,
    )
    review = review_input(parse_request(json.dumps(request).encode()))
    part, lines = review.patches["daily-patch/1.patch"]
    assert part["patch_line"] == 8 and len(lines) == 8
    assert "daily-patch/1.patch hunk 1: lines 8-15, quote at least one + line" in review.context
    reply = dict(
        operations=[1],
        code_excerpts=[
            dict(file="daily-patch/1.patch", start_line=1, end_line=8, content=lines),
            dict(file="daily-patch/1.patch", start_line=8, end_line=8, content=[" }"]),
        ],
    )
    normalize_patch_excerpts(reply, review.patches)
    assert reply["code_excerpts"][0]["start_line"] == 8
    assert reply["code_excerpts"][0]["end_line"] == 15
    assert reply["code_excerpts"][1]["start_line"] == 8
    review.check_operations(reply)


def test_patch_excerpt_normalization_rejects_wrong_content_and_bad_types():
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import normalize_patch_excerpts, review_input

    patch = _header("f") + "@@ -1 +1 @@\n-old\n+new\n@@ -15 +14,0 @@\n-deleted\n"
    request = REQUEST | dict(
        kind="daily-request-v2", parts=[_modified("f", 1, 0, patch)], files=["f"], diff=patch
    )
    review = review_input(parse_request(json.dumps(request).encode()))
    lines = patch.removesuffix("\n").split("\n")
    wrong = ["+" + line for line in lines]
    wrong[1] = "+index changed"
    reply = dict(
        operations=[1],
        code_excerpts=[
            dict(file="daily-patch/1.patch", start_line=1, end_line=len(lines), content=wrong)
        ],
    )
    normalize_patch_excerpts(reply, review.patches)
    assert reply["code_excerpts"][0]["content"] == wrong
    with pytest.raises(ValueError, match="literal patch quote"):
        review.check_operations(reply)
    normalize_patch_excerpts(
        dict(code_excerpts=[dict(file=[], start_line=1, end_line=1, content=["x"])]), review.patches
    )


def test_patch_excerpt_normalization_preserves_string_content_and_other_files():
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import normalize_patch_excerpts, review_input

    patch = _header("f") + "@@ -1 +1 @@\n-old\n+new\n@@ -15 +14,0 @@\n-deleted\n"
    request = REQUEST | dict(
        kind="daily-request-v2", parts=[_modified("f", 1, 0, patch)], files=["f"], diff=patch
    )
    review = review_input(parse_request(json.dumps(request).encode()))
    lines = patch.removesuffix("\n").split("\n")
    content = "\n".join("+" + line for line in lines) + "\n"
    reply = dict(
        operations=[1],
        code_excerpts=[
            dict(file="daily-patch/1.patch", start_line=1, end_line=len(lines), content=content),
            dict(file="board.dts", start_line=1, end_line=1, content=["+" + line for line in lines[:1]]),
        ],
    )
    normalize_patch_excerpts(reply, review.patches)
    assert reply["code_excerpts"][0]["content"] == "\n".join(lines) + "\n"
    assert reply["code_excerpts"][1]["content"] == ["+" + lines[0]]
    review.check_operations(dict(operations=[1], code_excerpts=[reply["code_excerpts"][0]]))


def test_patch_excerpt_normalization_runs_after_alias_and_hoist_validation():
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import normalize_patch_excerpts, review_input
    from code_forge.reviewer_json import validate_reviewer_json

    patch = _header("f") + "@@ -1 +1 @@\n-old\n+new\n@@ -15 +14,0 @@\n-deleted\n"
    request = REQUEST | dict(
        kind="daily-request-v2", parts=[_modified("f", 1, 0, patch)], files=["f"], diff=patch
    )
    review = review_input(parse_request(json.dumps(request).encode()))
    lines = patch.removesuffix("\n").split("\n")
    reply = dict(
        findings=[],
        code_excerpts=[
            dict(
                file="daily-patch/1.patch",
                line_start=1,
                line_end=len(lines),
                code=["+" + line for line in lines],
            )
        ],
    )
    data = validate_reviewer_json(reply, frozen_diff=review.diff)
    normalize_patch_excerpts(data, review.patches)
    review.check_operations(dict(operations=[1], code_excerpts=data["code_excerpts"]))
    nested = dict(
        findings=[
            dict(
                file="daily-patch/1.patch",
                line=1,
                severity="P3",
                description="nested",
                code_excerpts=reply["code_excerpts"],
            )
        ]
    )
    hoisted = validate_reviewer_json(nested, frozen_diff=review.diff)
    assert "code_excerpts" not in hoisted["findings"][0]
    normalize_patch_excerpts(hoisted, review.patches)
    review.check_operations(dict(operations=[1], code_excerpts=hoisted["code_excerpts"]))


def test_patch_finding_excerpt_normalization_keeps_literal_plus_and_maps_relative_line():
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import normalize_patch_excerpts, review_input

    prefix = _header("f") + "@@ -1 +1 @@\n-old\n+new\n"
    body = " }\n+a\n+b\n"
    request = REQUEST | dict(
        kind="daily-request-v2",
        parts=[
            _modified("f", 1, len(prefix.encode()), body, prefix=prefix)
            | {"base_line": 10, "target_line": 10}
        ],
        files=["f"],
        diff=body,
    )
    review = review_input(parse_request(json.dumps(request).encode()))
    reply = dict(
        findings=[
            dict(file="daily-patch/1.patch", line=9, severity="P3", description="literal", excerpt="+a"),
            dict(
                file="daily-patch/1.patch", line=2, severity="P3", description="relative", excerpt="++a"
            ),
        ]
    )
    normalize_patch_excerpts(reply, review.patches)
    assert reply["findings"][0]["line"] == 9 and reply["findings"][0]["excerpt"] == "+a"
    assert reply["findings"][1]["line"] == 9 and reply["findings"][1]["excerpt"] == "+a"


def test_patch_no_newline_marker_witness_and_leading_fragment_hunk():
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import review_input

    prefix = _header("f") + "@@ -1 +1 @@\n-old\n+new\n"
    marker = "\\ No newline at end of file\n"
    request = REQUEST | dict(
        kind="daily-request-v2",
        parts=[
            _modified("f", 1, len(prefix.encode()), marker, prefix=prefix)
            | {"base_line": 10, "target_line": 10}
        ],
        files=["f"],
        diff=marker,
    )
    review = review_input(parse_request(json.dumps(request).encode()))
    assert (
        "daily-patch/1.patch hunk 1: lines 8-8, quote at least the no-newline marker" in review.context
    )
    review.check_operations(
        dict(
            operations=[1],
            code_excerpts=[
                dict(
                    file="daily-patch/1.patch",
                    start_line=8,
                    end_line=8,
                    content=marker.splitlines(),
                )
            ],
        )
    )
    body = " context\n@@ -20 +20 @@\n-old\n+new\n"
    request = REQUEST | dict(
        kind="daily-request-v2",
        parts=[
            _modified("f", 1, len(prefix.encode()), body, prefix=prefix)
            | {"base_line": 10, "target_line": 10}
        ],
        files=["f"],
        diff=body,
    )
    context = review_input(parse_request(json.dumps(request).encode())).context
    assert "daily-patch/1.patch hunk 1: lines 8-8, quote at least one context line" in context
    assert "daily-patch/1.patch hunk 2: lines 10-11, quote at least one + line and one - line" in context


def test_patch_context_degradation_intermediate_levels(monkeypatch):
    from code_forge import daily_patch
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import review_input

    patch = _header("f") + "@@ -1 +1 @@\n-old\n+new\n@@ -15 +14,0 @@\n-deleted\n"
    request = REQUEST | dict(
        kind="daily-request-v2", parts=[_modified("f", 1, 0, patch)], files=["f"], diff=patch
    )
    full = review_input(parse_request(json.dumps(request).encode())).context
    monkeypatch.setattr(daily_patch, "_MAX_CONTEXT_BYTES", len(full.encode()) - 1)
    no_literal = review_input(parse_request(json.dumps(request).encode())).context
    assert "literal listing is omitted for size" in no_literal
    assert "Exact literal lines:" not in no_literal and "Required witnesses:" in no_literal
    monkeypatch.setattr(daily_patch, "_MAX_CONTEXT_BYTES", len(no_literal.encode()) - 1)
    no_witnesses = review_input(parse_request(json.dumps(request).encode())).context
    assert "Required witnesses:" not in no_witnesses and "Documents:" in no_witnesses


def test_patch_context_degrades_to_bounded_fallback(monkeypatch):
    from code_forge import daily_patch
    from code_forge.daily_evidence import parse_request
    from code_forge.daily_patch import review_input

    patch = _header("f") + "@@ -1 +1 @@\n-old\n+new\n@@ -15 +14,0 @@\n-deleted\n"
    request = REQUEST | dict(
        kind="daily-request-v2", parts=[_modified("f", 1, 0, patch)], files=["f"], diff=patch
    )
    full = review_input(parse_request(json.dumps(request).encode())).context
    assert "Exact literal lines:" in full and "Required witnesses:" in full
    monkeypatch.setattr(daily_patch, "_MAX_CONTEXT_BYTES", 1)
    fallback = review_input(parse_request(json.dumps(request).encode())).context
    assert "literal listing is omitted for size" in fallback
    assert "Exact literal lines:" not in fallback
    assert "Required witnesses:" not in fallback
    assert "Documents:" not in fallback


@pytest.mark.parametrize("stream", [True, False, "false", 1])
def test_stream_setting_is_an_explicit_boolean(tmp_path, backend, stream):
    config = tmp_path / "config.yaml"
    entry = json.loads(config.read_bytes())
    entry["backends"]["fixture"]["stream"] = stream
    config.write_text(json.dumps(entry))
    result = invoke(tmp_path)
    if type(stream) is bool:
        assert result.returncode == 0 and len(backend.prompts) == 3, result.stderr
    else:
        assert result.returncode == 2 and not backend.prompts


@pytest.mark.parametrize("defect", ["duplicate", "override", "public", "link"])
def test_config_must_be_private_and_unambiguous(tmp_path, backend, defect):
    config = tmp_path / "config.yaml"
    if defect == "duplicate":
        config.write_bytes(config.read_bytes().replace(b'"model":', b'"model":"old","model":'))
    elif defect == "override":
        config.write_bytes(
            config.read_bytes().replace(b'"model":', b'"openai_post_attempt_limit":3,"model":')
        )
    elif defect == "public":
        config.chmod(0o644)
    else:
        config.rename(tmp_path / "actual")
        config.symlink_to("actual")
    assert invoke(tmp_path).returncode == 2
    assert not backend.prompts


def test_untrusted_off_by_one_excerpt_is_not_credit(tmp_path, backend):
    request = REQUEST | {"diff": DIFF.replace("-1 +1", "-12 +12")}
    good = backend.answer

    def answer(prompt):
        reply = good(prompt)
        n = 13 if "senior engineer:" in prompt else 12
        reply["code_excerpts"][0].update(start_line=n, end_line=n)
        return reply

    backend.answer = answer
    assert invoke(tmp_path, request).returncode == 7
    assert len(backend.prompts) == 3


def test_one_incomplete_quote_is_not_hidden_by_other_roles(tmp_path, backend):
    request = REQUEST | {"diff": DIFF.split("@@")[0] + "@@ -1 +1,3 @@\n-before\n+one\n+two\n+three\n"}

    def answer(prompt):
        quote = "two\nthree" if "senior engineer:" in prompt else "one\ntwo\nthree"
        return {
            "findings": [],
            "code_excerpts": [{"file": "board.dts", "start_line": 1, "end_line": 3, "content": quote}],
        }

    backend.answer = answer
    result = invoke(tmp_path, request)
    assert result.returncode == 7, result.stderr
    assert len(backend.prompts) == 3 and not (tmp_path / "out/report.json").exists()


def test_cannot_omit_a_deletion_hunk_on_one_pass(tmp_path, backend):
    request = REQUEST | {"diff": DIFF + "@@ -8,2 +8 @@\n context\n-deleted\n"}
    good = backend.answer

    def answer(prompt):
        reply = good(prompt)
        if "senior engineer:" not in prompt:
            reply["code_excerpts"].append(
                {"file": "board.dts", "start_line": 8, "end_line": 8, "content": "context"}
            )
        return reply

    backend.answer = answer
    result = invoke(tmp_path, request)
    assert result.returncode == 7, result.stderr
    assert len(backend.prompts) == 3 and not (tmp_path / "out/report.json").exists()
    assert all('"board.dts":[[1,1],[8,8]]' in prompt for prompt in backend.prompts)


@pytest.mark.parametrize("side", ["both", "removed", "added"])
def test_mixed_fragment_requires_both_sides(tmp_path, backend, side):
    text = "-old\n+new\n"
    prefix = (
        "diff --git a/file b/file\nindex 1111111..2222222 100644\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n"
    )
    item = dict(
        index=1,
        start=len(prefix),
        end=len(prefix + text),
        patch_line=6,
        patch_offset=len(prefix),
        base_line=1,
        target_line=1,
        patch_sha256=hashlib.sha256((prefix + text).encode()).hexdigest(),
        patch_bytes=len(prefix + text),
        status="M",
        base_mode="100644",
        target_mode="100644",
        base_oid="1" * 40,
        target_oid="2" * 40,
        base_path="file",
        target_path="file",
    )

    def answer(prompt):
        items = [
            {"file": "daily-patch/1.patch", "start_line": n, "end_line": n, "content": line}
            for n, line in enumerate(text.splitlines(), 6)
        ]
        if "senior engineer:" in prompt and side != "both":
            items = [items[0 if side == "removed" else 1]]
        return {"findings": [], "operations": [1], "code_excerpts": items}

    backend.answer = answer
    result = invoke(
        tmp_path,
        REQUEST | dict(kind="daily-request-v2", parts=[item], files=["file"], diff=text, number=2),
    )
    assert len(backend.prompts) == 3 and result.returncode == (0 if side == "both" else 7), result.stderr


def test_no_clobber_or_redirection(tmp_path, backend):
    protected = tmp_path / "original"
    protected.mkdir(mode=0o700)
    report = protected / "report.json"
    report.write_bytes(b"previous")
    (tmp_path / "out").symlink_to(protected, target_is_directory=True)
    assert invoke(tmp_path).returncode == 2
    assert report.read_bytes() == b"previous" and not backend.prompts


@pytest.mark.parametrize("fault", ["none", "missing", "wrong", "partial", "duplicate"])
def test_rename_requires_three_literal_operation_witnesses(tmp_path, backend, fault):
    patch = "diff --git a/old b/new\nsimilarity index 100%\nrename from old\nrename to new\n"
    item = dict(
        index=3,
        start=0,
        end=len(patch),
        patch_line=1,
        patch_offset=0,
        base_line=0,
        target_line=0,
        patch_sha256=hashlib.sha256(patch.encode()).hexdigest(),
        patch_bytes=len(patch),
        status="R100",
        base_mode="100644",
        target_mode="100644",
        base_oid="1" * 40,
        target_oid="1" * 40,
        base_path="old",
        target_path="new",
    )
    request = REQUEST | dict(kind="daily-request-v2", parts=[item], files=["new"], diff=patch)

    def answer(prompt):
        quote = {
            "file": "daily-patch/3.patch",
            "start_line": 1,
            "end_line": 4,
            "content": patch.rstrip(),
        }
        ops = [3]
        if "senior engineer:" in prompt:
            if fault == "missing":
                ops.clear()
            elif fault == "wrong":
                ops = [4]
            elif fault == "duplicate":
                ops.append(3)
            elif fault == "partial":
                quote.update(end_line=3, content=patch.rsplit("rename to", 1)[0].rstrip())
        return {"findings": [], "code_excerpts": [quote], "operations": ops}

    backend.answer = answer
    result = invoke(tmp_path, request)
    assert result.returncode == (0 if fault == "none" else 7), result.stderr
    assert len(backend.prompts) == 3 and all(
        "rename from old" in p and "operations" in p for p in backend.prompts
    )
    assert (tmp_path / "out/report.json").exists() == (fault == "none")


@pytest.mark.parametrize(
    "fault", ["bad-object", "wrong-mode", "wrong-type", "wrong-offset", "wrong-hash"]
)
def test_empty_file_metadata_must_match_git(fault):
    from code_forge.daily_evidence import parse_request

    patch = "diff --git a/empty b/empty\nnew file mode 100644\nindex 0000000..e69de29\n"
    item = dict(
        index=0,
        start=0,
        end=len(patch),
        patch_line=1,
        patch_offset=0,
        base_line=0,
        target_line=0,
        patch_sha256=hashlib.sha256(patch.encode()).hexdigest(),
        patch_bytes=len(patch),
        status="A",
        base_mode="000000",
        target_mode="100644",
        base_oid=None,
        target_oid="e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",
        base_path=None,
        target_path="empty",
    )
    request = REQUEST | dict(kind="daily-request-v2", parts=[item], files=["empty"], diff=patch)
    assert parse_request(json.dumps(request).encode()) == request
    item.update(
        {
            "bad-object": {"target_oid": "e" * 40},
            "wrong-mode": {"target_mode": "100755"},
            "wrong-type": {"index": False},
            "wrong-offset": {"patch_offset": 1},
            "wrong-hash": {"patch_sha256": "0" * 64},
        }[fault]
    )
    with pytest.raises(ValueError):
        parse_request(json.dumps(request).encode())


@pytest.mark.parametrize("fault", ["none", "header-only", "wrong-side", "replacement", "bad-object"])
def test_deletion_witness_must_quote_old_content(tmp_path, backend, fault):
    patch = (
        "diff --git a/old b/old\ndeleted file mode 100644\nindex 1234567..0000000\n"
        "--- a/old\n+++ /dev/null\n@@ -1 +0,0 @@\n-old name\n"
    )
    item = dict(
        index=0,
        start=0,
        end=len(patch),
        patch_line=1,
        patch_offset=0,
        base_line=0,
        target_line=0,
        patch_sha256=hashlib.sha256(patch.encode()).hexdigest(),
        patch_bytes=len(patch),
        status="D",
        base_mode="100644",
        target_mode="000000",
        base_oid="1234567" + "1" * 33,
        target_oid=None,
        base_path="old",
        target_path=None,
    )
    if fault == "bad-object":
        item["base_oid"] = "2" * 40

    def answer(prompt):
        lines = patch.splitlines()
        if "senior engineer:" in prompt:
            if fault == "header-only":
                lines = lines[:5]
            elif fault == "wrong-side":
                lines[-1] = "+old name"
            elif fault == "replacement":
                lines[-1] = "-other name"
        return {
            "findings": [],
            "operations": [0],
            "code_excerpts": [
                {
                    "file": "daily-patch/0.patch",
                    "start_line": 1,
                    "end_line": len(lines),
                    "content": lines,
                }
            ],
        }

    backend.answer = answer
    result = invoke(
        tmp_path, REQUEST | dict(kind="daily-request-v2", parts=[item], files=["old"], diff=patch)
    )
    if fault == "bad-object":
        assert result.returncode == 2 and not backend.prompts
    else:
        assert len(backend.prompts) == 3
        assert result.returncode == (0 if fault == "none" else 7), result.stderr


@pytest.mark.parametrize("fault", ["missing", "wrong", "truncated", "outside", "prefix"])
def test_refuses_incomplete_pass_without_repair(tmp_path, backend, fault):
    good = backend.answer

    def answer(prompt):
        reply = good(prompt)
        if "senior engineer:" in prompt:
            if fault == "missing":
                reply["code_excerpts"] = []
            elif fault == "wrong":
                reply["code_excerpts"][0]["content"] = "not the source"
            elif fault == "outside":
                reply["code_excerpts"][0].update(start_line=2, end_line=2)
            elif fault == "prefix":
                reply["code_excerpts"][0]["content"] = "/ { value ="
            else:
                backend.finish = "length"
        else:
            backend.finish = "stop"
        return reply

    backend.answer = answer
    result = invoke(tmp_path)
    assert result.returncode == 7, result.stderr
    assert 1 <= len(backend.prompts) <= 3
    assert len(set(backend.prompts)) == len(backend.prompts)
    assert not list((tmp_path / "out").iterdir())


@pytest.mark.parametrize("fenced", [False, True])
def test_daily_raw_replies_precede_falsification_and_preserve_role_identity(
    tmp_path, monkeypatch, fenced
):
    from code_forge import daily_evidence
    from code_forge.backend import BackendConfig
    from code_forge.daily_evidence import _acquire, verify_report
    from code_forge.llm_invoke import LLMResult

    counts = {"review_input": 0, "links": 0}
    original_review_input = daily_evidence.review_input
    original_link_context = daily_evidence._link_context

    def count_review_input(request):
        counts["review_input"] += 1
        return original_review_input(request)

    def count_link_context(request):
        counts["links"] += 1
        return original_link_context(request)

    monkeypatch.setattr(daily_evidence, "review_input", count_review_input)
    monkeypatch.setattr(daily_evidence, "_link_context", count_link_context)

    quote = "/ { value = <2>; };"
    finding = dict(file="board.dts", line=1, severity="P2", excerpt=quote, description="Above limit")
    calls = []

    def review(prompt, **kwargs):
        # An exact repeat within a role folds. A different claim at that line does not.
        rows = [finding.copy(), finding.copy()]
        expert = "senior engineer:" in prompt
        if expert:
            rows.append(finding | {"description": "Reserved value"})
        data = dict(
            findings=rows,
            code_excerpts=[dict(file="board.dts", start_line=1, end_line=1, content=quote)],
        )
        raw = json.dumps(data)
        if expert and fenced:
            raw = f"```json\n{raw}\n```"
        return LLMResult(data, raw_response=raw)

    def decide(prompt, **kwargs):
        calls.append(prompt)
        reply = {"verdict": "DISMISSED", "reasoning": "The range includes two."}
        return LLMResult(reply, raw_response=json.dumps(reply))

    monkeypatch.setattr("code_forge.llm_invoke.llm_invoke", review)
    monkeypatch.setattr("code_forge.falsify_real.llm_invoke", decide)
    monkeypatch.setenv("FORGE_L1_SERIAL", "1")
    backend = BackendConfig(name="fixture", type="api", model="local-test", format="openai")
    raw = json.dumps(REQUEST).encode()
    prepared = daily_evidence._parse(raw)
    if fenced:
        with pytest.raises(ValueError):
            _acquire(prepared, raw, backend, tmp_path)
        assert not calls
        assert counts == {"review_input": 1, "links": 1}
        return

    doc = _acquire(prepared, raw, backend, tmp_path)
    assert counts == {"review_input": 1, "links": 1}
    rows = doc["findings"]
    assert len(calls) == 4
    assert [r["description"] for r in rows] == [
        "[qodo] Above limit",
        "[expert] Above limit",
        "[expert] Reserved value",
        "[adversarial] Above limit",
    ]
    assert len({r["id"] for r in rows}) == 4
    assert all(r["disposition"] == "DISMISSED" for r in rows)
    before = dict(counts)
    assert verify_report(raw, json.dumps(doc).encode()) == doc
    assert counts == {key: value + 1 for key, value in before.items()}
    for verdict in ("CONFIRMED", "UNCERTAIN", "STYLE"):
        changed = [rows[0] | {"disposition": verdict}, *rows[1:]]
        with pytest.raises(ValueError, match="disposition"):
            verify_report(raw, json.dumps(doc | {"findings": changed}).encode())
    assert doc["kind"] == "daily-evidence-v2"
    replies = doc["falsifications"]
    assert set(replies) == {row["id"] for row in rows}
    assert all(json.loads(text)["verdict"] == "DISMISSED" for text in replies.values())
    # Reapply the host downgrade, not just the verdict field of a model response.
    external = json.dumps({"verdict": "CONFIRMED", "reasoning": "pandas returns a copy"})
    replay = doc | {"falsifications": replies | {rows[0]["id"]: external}}
    with pytest.raises(ValueError, match="disposition"):
        verify_report(raw, json.dumps(replay).encode())
    replay["findings"] = [rows[0] | {"disposition": "UNCERTAIN"}, *rows[1:]]
    before = dict(counts)
    assert verify_report(raw, json.dumps(replay).encode()) == replay
    assert counts == {key: value + 1 for key, value in before.items()}
    assert len(calls) == 4
    for changed_replies in ({}, replies | {"unknown": "{}"}, replies | {rows[0]["id"]: "{}"}):
        with pytest.raises(ValueError, match="falsification"):
            verify_report(raw, json.dumps(doc | {"falsifications": changed_replies}).encode())
    legacy = doc.copy()
    legacy.pop("falsifications")
    legacy["kind"] = "daily-evidence-v1"
    with pytest.raises(ValueError, match="report"):
        verify_report(raw, json.dumps(legacy).encode())
    for broken in (rows[:-1], rows + [rows[0]]):
        with pytest.raises(ValueError, match="finding count"):
            verify_report(raw, json.dumps(doc | {"findings": broken}).encode())
    for change in ({"id": rows[0]["id"]}, {"line_range": [2, 2]}, {"line_range": [True, 1]}):
        broken = [rows[0], rows[1] | change, *rows[2:]]
        with pytest.raises(ValueError, match="finding"):
            verify_report(raw, json.dumps(doc | {"findings": broken}).encode())
    for change in (
        {"checks": 7},
        {"request_sha256": "0" * 64},
        {"source_hash": "0" * 64},
        {"responses": {}},
        {"unexpected": True},
    ):
        with pytest.raises(ValueError):
            verify_report(raw, json.dumps(doc | change).encode())


def test_daily_transport_failure_keeps_the_original_exception(tmp_path, monkeypatch):
    from code_forge.backend import BackendConfig
    from code_forge.daily_evidence import _acquire, _parse

    failure = TimeoutError("fixture timeout")
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise failure

    monkeypatch.setattr("code_forge.llm_invoke.llm_invoke", fail)
    monkeypatch.setenv("FORGE_L1_SERIAL", "1")
    backend = BackendConfig(name="fixture", type="api", model="local-test", format="openai")
    raw = json.dumps(REQUEST).encode()
    with pytest.raises(TimeoutError) as exc:
        _acquire(_parse(raw), raw, backend, tmp_path)
    assert exc.value is failure
    assert len(calls) == 1


@pytest.mark.parametrize(
    "raw",
    [None, "not json", "[]", '{"k":2,"k":1}', '{"n":NaN}', "```json\n{}\n```"],
    ids=["missing", "syntax", "array", "duplicate", "nonfinite", "fence"],
)
def test_serial_daily_stops_at_the_first_invalid_raw_reply(tmp_path, monkeypatch, raw):
    from code_forge.backend import BackendConfig
    from code_forge.daily_evidence import _acquire, _parse
    from code_forge.llm_invoke import LLMResult

    calls = []

    def invalid(*args, **kwargs):
        calls.append(args)
        return LLMResult({"findings": []}, raw_response=raw)

    monkeypatch.setattr("code_forge.llm_invoke.llm_invoke", invalid)
    monkeypatch.setenv("FORGE_L1_SERIAL", "1")
    backend = BackendConfig(name="fixture", type="api", model="local-test", format="openai")
    raw = json.dumps(REQUEST).encode()
    with pytest.raises(ValueError):
        _acquire(_parse(raw), raw, backend, tmp_path)
    assert len(calls) == 1


def test_daily_and_local_fixture_contexts_are_mutually_exclusive():
    from code_forge.falsify_real import RealFalsifier

    with pytest.raises(ValueError, match="local fixture"):
        RealFalsifier(strict_single_reply=True, local_fixture_context=object())
    with pytest.raises(ValueError, match="local fixture"):
        RealFalsifier(patch_boundaries={"a": "part"}, local_fixture_context=object())


@pytest.mark.parametrize("verdict", ["CONFIRMED", "UNKNOWN", "STYLE", "blank", "truncated"])
def test_real_falsifier_is_mandatory_for_a_finding(tmp_path, backend, verdict):
    good = backend.answer

    def answer(prompt):
        if prompt.startswith("You are a code review verifier"):
            if verdict == "blank":
                return {"verdict": "CONFIRMED", "reasoning": " "}
            if verdict == "truncated":
                backend.finish = "length"
                return {"verdict": "CONFIRMED", "reasoning": "partial"}
            return {"verdict": verdict, "reasoning": "The value changed from one to two."}
        reply = good(prompt)
        if "senior engineer:" in prompt:
            reply["findings"] = [
                {
                    "file": "board.dts",
                    "line": 1,
                    "severity": "P1",
                    "description": "The new value exceeds the allowed limit.",
                    "excerpt": "/ { value = <2>; };",
                }
            ]
        return reply

    backend.answer = answer
    result = invoke(tmp_path)
    assert len(backend.prompts) == 4, result.stderr
    assert "board.dts" in backend.prompts[-1] and "<2>" in backend.prompts[-1]
    report = tmp_path / "out/report.json"
    if verdict == "CONFIRMED":
        assert result.returncode == 0, result.stderr
        from code_forge.daily_evidence import verify_report

        doc = json.loads(report.read_bytes())
        assert [f["disposition"] for f in doc["findings"]] == [verdict]
        request = (tmp_path / "request.json").read_bytes()
        doc["findings"][0]["disposition"] = "STYLE"
        with pytest.raises(ValueError, match="disposition"):
            verify_report(request, json.dumps(doc).encode())
        doc["findings"][0]["disposition"] = "FIXED"
        with pytest.raises(ValueError, match="disposition"):
            verify_report(request, json.dumps(doc).encode())
    else:
        assert result.returncode == 7 and not report.exists()
