# SPDX-License-Identifier: Apache-2.0
"""The compact replay is deliberately not a successful review."""

import hashlib
import json
import sys

import pytest

from code_forge.candidate_replay import _next_target_end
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


@pytest.mark.parametrize(
    ("previous_end", "start", "length", "expected"),
    [(0, 0, 0, 0), (4, 4, 0, 4), (4, 5, 2, 6), (4, 8, 1, 8)],
    ids=["initial-deletion", "deletion-at-boundary", "adjacent", "gap"],
)
def test_ordered_target_hunk_boundary(previous_end, start, length, expected):
    assert _next_target_end(previous_end, start, length) == expected


@pytest.mark.parametrize(("start", "length"), [(3, 2), (1, 1)], ids=["overlap", "out-of-order"])
def test_invalid_target_hunk_boundary(start, length):
    with pytest.raises(ValueError, match="target hunk ranges"):
        _next_target_end(4, start, length)


def test_two_ordered_hunks_bind_their_added_lines(tmp_path, monkeypatch, capsys):
    patch = _PATCH + "@@ -5,2 +5,2 @@\n common()\n-old_tail()\n+new_tail()\n"
    last = dict(_FINDING, line=6, excerpt="new_tail()")
    assert _invoke(tmp_path, monkeypatch, [{"findings": [_FINDING, last]}], patch=patch) == 3
    assert json.loads(capsys.readouterr().out)["replies"][0]["candidates"] == [_FINDING, last]


def test_target_range_rejection_stops_cli_output(tmp_path, monkeypatch, capsys):
    def reject_range(*args):
        raise ValueError("target hunk ranges")

    monkeypatch.setattr("code_forge.candidate_replay._next_target_end", reject_range)
    assert _invoke(tmp_path, monkeypatch, [{"findings": [_FINDING]}]) == 2
    assert not capsys.readouterr().out


@pytest.mark.parametrize(
    "patch",
    [
        _PATCH + "@@ -2 +1,0 @@\n-removed()\n",
        _PATCH.replace(
            "@@ -1 +1 @@\n-before()\n+after()\n",
            "@@ -1 +0,0 @@\n-removed()\n@@ -2 +1 @@\n-before()\n+after()\n",
        ),
    ],
    ids=["deletion-after-added-line", "deletion-before-first-line"],
)
def test_adjacent_deletion_keeps_bound_candidate(tmp_path, monkeypatch, capsys, patch):
    assert _invoke(tmp_path, monkeypatch, [{"findings": [_FINDING]}], patch=patch) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["replies"][0]["candidates"] == [_FINDING]
    assert out["finding_status"] == "pending_semantic_review"
    assert not out["clean_pass"]


@pytest.mark.parametrize(
    ("patch", "line"),
    [
        (_PATCH + "@@ -2,2 +1,2 @@\n after()\n-old_tail()\n+new_tail()\n", 1),
        (_PATCH.replace("@@ -1 +1 @@", "@@ -1 +0 @@"), 0),
    ],
    ids=["added-overlaps-context", "nonempty-target-starts-at-zero"],
)
def test_ambiguous_target_lines_produce_no_report(tmp_path, monkeypatch, capsys, patch, line):
    reply = {"findings": [dict(_FINDING, line=line)]}
    assert _invoke(tmp_path, monkeypatch, [reply], patch=patch) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "cannot verify the frozen diff" in captured.err


@pytest.mark.parametrize(
    ("source", "quote", "accepted"),
    [
        ("      after()  ", "after()  ", True),
        ("    after()", "  after()", True),
        ("\t  after()", "  after()", True),
        ("  after() ", "after()", False),
        ("  after()", "after ()", False),
        ("  after()", "\tafter()", False),
        ("  after()", "    after()", False),
        ("    ", "  ", False),
        ("  " + "x" * 1100, "x" * 1100, False),
    ],
    ids=[
        "missing-indent",
        "partial-indent",
        "missing-tab",
        "missing-trailing-space",
        "changed-body",
        "changed-indent",
        "added-indent",
        "whitespace-only",
        "canonical-too-long",
    ],
)
def test_replay_omitted_indentation(tmp_path, monkeypatch, capsys, source, quote, accepted):
    patch = _PATCH.replace("+after()\n", f"+{source}\n")
    finding = dict(_FINDING, excerpt=quote)
    assert _invoke(tmp_path, monkeypatch, [{"findings": [finding]}], patch=patch) == 3
    report = json.loads(capsys.readouterr().out)
    reply = report["replies"][0]
    reply_bytes = (tmp_path / "reply-0.json").read_bytes()
    assert json.loads(reply_bytes)["findings"] == [finding]
    assert report["clean_pass"] is False
    assert report["coverage"]["status"] == "unmeasured"
    if accepted:
        assert reply["status"] == "source_bound"
        assert reply["sha256"] == hashlib.sha256(reply_bytes).hexdigest()
        assert reply["candidates"] == [dict(finding, excerpt=source)]
    else:
        assert reply == {"reply": 1, "status": "rejected", "candidates": []}
