# SPDX-License-Identifier: Apache-2.0
"""The compact replay is deliberately not a successful review."""

import hashlib
import json
import sys

import pytest

from code_forge.cli import main

_PATCH = """diff --git a/widget.py b/widget.py
index 1111111..2222222 100644
--- a/widget.py
+++ b/widget.py
@@ -1 +1 @@
-before()
+after()
"""
_FINDING = {
    "file": "widget.py",
    "line": 1,
    "severity": "P2",
    "trigger": "Widget is used.",
    "consequence": "New behavior is observed.",
    "excerpt": "after()",
}


def _invoke(tmp_path, monkeypatch, replies, *, patch=_PATCH, digest=None):
    raw = patch.encode()
    source = tmp_path / "frozen.diff"
    source.write_bytes(raw)
    args = [
        "code-forge",
        "candidate-replay",
        "--diff",
        str(source),
        "--diff-sha256",
        digest or hashlib.sha256(raw).hexdigest(),
    ]
    for index, data in enumerate(replies):
        path = tmp_path / f"reply-{index}.json"
        path.write_text(json.dumps(data) if isinstance(data, dict) else data, encoding="utf-8")
        args.extend(["--reply", str(path)])
    monkeypatch.setattr(sys, "argv", args)
    return main()


def test_mixed_replies_keep_source_bound_candidate(tmp_path, monkeypatch, capsys):
    assert _invoke(tmp_path, monkeypatch, ['{"findings":[', {"findings": [_FINDING]}]) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["coverage"]["status"] == "unmeasured"
    assert out["coverage"]["hunks_supplied"] == 1
    assert not out["clean_pass"]
    assert out["replies"][0]["status"] == "rejected"
    assert out["replies"][1]["status"] == "source_bound"
    assert out["replies"][1]["candidates"] == [_FINDING]
    assert out["finding_status"] == "pending_semantic_review"


def test_empty_reply_does_not_pass(tmp_path, monkeypatch, capsys):
    assert _invoke(tmp_path, monkeypatch, [{"findings": []}]) == 3
    out = json.loads(capsys.readouterr().out)
    assert not out["clean_pass"] and out["coverage"]["status"] == "unmeasured"
    assert out["replies"][0]["candidates"] == []


@pytest.mark.parametrize(
    "reply",
    [
        '{"findings":[],"findings":[]}',
        '{"findings":[]} tail',
        "[]" * (13 * 1024),
        {"findings": [dict(_FINDING, file="other.py")]},
        {"findings": [dict(_FINDING, line=True)]},
        {"findings": [dict(_FINDING, line=2)]},
        {"findings": [dict(_FINDING, excerpt=" after()")]},
        {"findings": [_FINDING, _FINDING]},
        {"findings": [_FINDING], "coverage": "pass"},
    ],
    ids=[
        "duplicate-key",
        "trailing-text",
        "oversized",
        "wrong-path",
        "boolean-line",
        "wrong-line",
        "wrong-quote",
        "duplicate-finding",
        "model-coverage",
    ],
)
def test_reply_rejections_are_not_clean(tmp_path, monkeypatch, capsys, reply):
    assert _invoke(tmp_path, monkeypatch, [reply]) == 3
    out = json.loads(capsys.readouterr().out)
    assert not out["clean_pass"]
    assert out["replies"] == [{"reply": 1, "status": "rejected", "candidates": []}]


@pytest.mark.parametrize(
    ("patch", "digest"),
    [(_PATCH, "0" * 64), ("not a diff", None), (_PATCH + _PATCH, None)],
    ids=["digest", "not-a-patch", "ambiguous-lines"],
)
def test_unverified_patch_cannot_produce_candidates(tmp_path, monkeypatch, capsys, patch, digest):
    assert _invoke(tmp_path, monkeypatch, [{"findings": [_FINDING]}], patch=patch, digest=digest) == 2
    assert not capsys.readouterr().out


@pytest.mark.parametrize("excerpt", ["after()  ", "", "   "], ids=["trailing-space", "blank", "spaces"])
def test_crlf_source_excerpt_preserves_whitespace(tmp_path, monkeypatch, capsys, excerpt):
    patch = _PATCH.replace("+after()\n", "+" + excerpt + "\r\n")
    finding = dict(_FINDING, excerpt=excerpt)
    assert _invoke(tmp_path, monkeypatch, [{"findings": [finding]}], patch=patch) == 3
    entry = json.loads(capsys.readouterr().out)["replies"][0]
    assert entry["status"] == "source_bound"
    assert entry["candidates"] == [finding]


@pytest.mark.parametrize(
    "patch",
    [
        _PATCH.replace("@@ -1 +1 @@", "@@ -1 +0,0 @@").replace("+after()\n", ""),
        "diff --git a/widget.py b/widget.py\nold mode 100644\nnew mode 100755\n",
    ],
    ids=["deletion", "mode"],
)
def test_valid_diff_without_additions_stays_pending(tmp_path, monkeypatch, capsys, patch):
    replies = [{"findings": []}, {"findings": [_FINDING]}]
    assert _invoke(tmp_path, monkeypatch, replies, patch=patch) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["coverage"]["status"] == "unmeasured"
    assert not out["clean_pass"]
    assert [entry["status"] for entry in out["replies"]] == ["source_bound", "rejected"]
