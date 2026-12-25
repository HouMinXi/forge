# SPDX-License-Identifier: Apache-2.0
"""The falsifier sees the diff it is judging.

Phase 59-A2 measured 8/20 agreement on a frozen calibration set and the
probe that followed showed why: RealFalsifier's prompt carried only
File/Lines/Description. Seven of the ten clean-side misses were the judge
confirming a finding that described the upstream FIX as a defect --
"removing .lower() makes registration case-sensitive" is a true sentence,
and a true sentence was all it had.

These tests pin: with diff_text, the prompt carries the annotated hunks
for the finding's file and nothing from other files; without diff_text the
prompt is byte-identical to before (so the calibration A/B is clean).
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from code_forge.disposition import Disposition
from code_forge.falsify_real import RealFalsifier
from code_forge.state import StateFinding

DIFF = """\
diff --git a/sphinx/domains/std.py b/sphinx/domains/std.py
--- a/sphinx/domains/std.py
+++ b/sphinx/domains/std.py
@@ -305,3 +305,3 @@ def make_glossary_term(env, textnodes, index_key, source, lineno, node_id, document):
     term['ids'].append(node_id)
-    std.note_object('term', termtext.lower(), node_id, location=term)
+    std.note_object('term', termtext, node_id, location=term)
     return term
diff --git a/other/file.py b/other/file.py
--- a/other/file.py
+++ b/other/file.py
@@ -1,2 +1,2 @@
-SECRET_OTHER_FILE_LINE = 1
+SECRET_OTHER_FILE_LINE = 2
"""


def _finding(file="sphinx/domains/std.py", lr=(308, 308)):
    return StateFinding(
        id="x",
        fingerprint="x",
        source="L1",
        disposition=Disposition.CONFIRMED,
        file=file,
        line_range=list(lr),
        description="Removal of '.lower()' makes term registration case-sensitive.",
    )


def _capture(falsifier, finding):
    caught = {}

    def fake(prompt, **kw):
        caught["prompt"] = prompt
        return SimpleNamespace(content={"verdict": "DISMISSED", "reasoning": "r"})

    with patch("code_forge.falsify_real.llm_invoke", fake):
        falsifier.falsify(finding)
    return caught["prompt"]


def test_prompt_carries_annotated_hunks_for_the_findings_file():
    p = _capture(RealFalsifier(backend=None, diff_text=DIFF), _finding())
    assert "termtext.lower()" in p
    assert "[----] -    std.note_object('term', termtext.lower()" in p
    assert "[+ 306] +    std.note_object('term', termtext, node_id" in p


def test_prompt_excludes_other_files_hunks():
    p = _capture(RealFalsifier(backend=None, diff_text=DIFF), _finding())
    assert "SECRET_OTHER_FILE_LINE" not in p


def test_prompt_names_the_other_files_changed_in_the_same_diff():
    # A defect that spans files is invisible when the judge is told only
    # about the anchored file and given no hint that anything else moved.
    # The other files are named, not quoted: their hunks stay out.
    p = _capture(RealFalsifier(backend=None, diff_text=DIFF), _finding())
    assert "other/file.py" in p
    assert "SECRET_OTHER_FILE_LINE" not in p


def test_other_files_are_named_when_the_diff_uses_crlf():
    crlf = DIFF.replace("\n", "\r\n")
    p = _capture(RealFalsifier(backend=None, diff_text=crlf), _finding())
    assert "other/file.py" in p
    assert "SECRET_OTHER_FILE_LINE" not in p


@pytest.mark.parametrize(
    "sibling_git,anchored_git,reverse",
    [(False, True, False), (False, True, True), (False, False, False), (True, True, False)],
    ids=["plain-then-git", "git-then-plain", "all-plain", "all-git"],
)
def test_prompt_names_traditional_sibling_without_projecting_its_hunks(
    sibling_git, anchored_git, reverse
):
    sibling = (
        "diff --git a/value.py b/value.py\n" if sibling_git else ""
    ) + "--- a/value.py\n+++ b/value.py\n@@ -1 +1 @@\n-SIBLING_SENTINEL = 1\n+SIBLING_SENTINEL = 2\n"
    anchored = (
        ("diff --git a/tests/test_case.py b/tests/test_case.py\n" if anchored_git else "")
        + "--- a/tests/test_case.py\n+++ b/tests/test_case.py\n@@ -1 +1 @@\n"
        "-assert read_value() == 1\n+assert read_value() == 2\n"
    )
    packet = anchored + sibling if reverse else sibling + anchored
    prompt = _capture(RealFalsifier(diff_text=packet), _finding(file="tests/test_case.py", lr=(1, 1)))
    assert "\nvalue.py\n" in prompt
    assert "SIBLING_SENTINEL" not in prompt
    assert ("[+   1] +assert read_value() == 2" in prompt) is anchored_git


@pytest.mark.parametrize(
    "metadata,path",
    [
        ("diff --git a/mode.py b/mode.py\nold mode 100644\nnew mode 100755\n", "mode.py"),
        (
            "diff --git a/old.py b/new.py\nsimilarity index 100%\n"
            "rename from old.py\nrename to new.py\n",
            "new.py",
        ),
        (
            "diff --git a/old.py b/copy.py\nsimilarity index 100%\ncopy from old.py\ncopy to copy.py\n",
            "copy.py",
        ),
        (
            "diff --git a/data.bin b/data.bin\nBinary files a/data.bin and b/data.bin differ\n",
            "data.bin",
        ),
    ],
    ids=["mode", "rename", "copy", "binary"],
)
@pytest.mark.parametrize("reverse", [False, True], ids=["metadata-first", "traditional-first"])
def test_prompt_names_traditional_sibling_beside_metadata(metadata, path, reverse):
    plain = "--- a/plain.py\n+++ b/plain.py\n@@ -1 +1 @@\n-SIBLING_SENTINEL = 1\n+SIBLING_SENTINEL = 2\n"
    packet = plain + metadata if reverse else metadata + plain
    prompt = _capture(RealFalsifier(diff_text=packet), _finding(file=path, lr=(1, 1)))
    assert "\nplain.py\n" in prompt
    assert "SIBLING_SENTINEL" not in prompt


def test_prompt_tells_the_judge_which_direction_the_change_went():
    """The rubric line that turns 'the behaviour changed' into a question
    about THIS diff's direction. Without it the judge confirms a correct
    description of a fix."""
    p = _capture(RealFalsifier(backend=None, diff_text=DIFF), _finding())
    assert "[+" in p and "[----]" in p
    assert "removed lines" in p.lower() and "added lines" in p.lower()


def test_prompt_without_diff_is_unchanged():
    """No diff_text: byte-identical to the pre-A4-0 prompt, so the 8/20
    baseline can be re-run against the same code path."""
    before = _capture(RealFalsifier(backend=None), _finding())
    after = _capture(RealFalsifier(backend=None, diff_text=None), _finding())
    assert before == after
    assert "## Diff" not in before


def test_file_absent_from_diff_falls_back_to_no_diff_section():
    p = _capture(RealFalsifier(backend=None, diff_text=DIFF), _finding(file="not/in/diff.py"))
    assert "## Diff" not in p
    assert "SECRET_OTHER_FILE_LINE" not in p


def test_diff_section_is_capped(monkeypatch):
    big = DIFF.replace(
        "+    std.note_object('term', termtext, node_id, location=term)",
        "+    std.note_object('term', termtext, node_id, location=term)  # " + "x" * 20000,
    )
    p = _capture(RealFalsifier(backend=None, diff_text=big), _finding())
    assert len(p) < 12000
    assert "truncated" in p.lower()


def _large_diff(tail="", values=None):
    values = values or ["padding_%d = '%s'" % (n, "x" * 60) for n in range(700)]
    return (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        "@@ -0,0 +1,%d @@\n" % len(values) + "".join("+%s\n" % value for value in values) + tail
    )


def _large_prompt(diff, lr=(600, 600)):
    return _capture(RealFalsifier(diff_text=diff), _finding(file="x.py", lr=lr))


def _payload(prompt):
    from code_forge.falsify_real import _DIFF_SECTION

    return prompt.split(_DIFF_SECTION, 1)[1]


def test_late_line_in_single_added_hunk_keeps_nearby_handler():
    values = ["padding_%d = '%s'" % (n, "x" * 60) for n in range(700)]
    values[598:602] = ["try:", "    LATE_CALL()", "except ValueError:", "    RECOVERY()"]
    prompt = _large_prompt(_large_diff(values=values))
    assert "[+ 600] +    LATE_CALL()" in prompt
    assert "except ValueError:" in prompt and "RECOVERY()" in prompt
    assert "padding_0" not in _payload(prompt)
    assert "omitted" in prompt.lower() and "characters" in prompt.lower()
    assert len(_payload(prompt)) <= 8192


@pytest.mark.parametrize("lr", [(900, 900), (901, 901), (900, 902)])
def test_later_hunk_keeps_context_and_removed_guard(lr):
    tail = (
        "@@ -900,3 +900,3 @@ guard\n context_before\n"
        "-    OLD_GUARD()\n+    LATE_REPLACEMENT()\n context_after\n"
    )
    prompt = _large_prompt(_large_diff(tail), lr)
    assert "[----] -    OLD_GUARD()" in prompt
    assert "[+ 901] +    LATE_REPLACEMENT()" in prompt
    assert "context_before" in prompt and "context_after" in prompt
    assert "@@ -900,3 +900,3 @@ guard" in prompt
    assert "padding_0" not in _payload(prompt)


def test_deletion_only_later_hunk_keeps_removed_lines():
    tail = "@@ -900,2 +899,0 @@\n-OLD_GUARD()\n-OLD_RECOVERY()\n"
    prompt = _large_prompt(_large_diff(tail), (899, 899))
    assert "[----] -OLD_GUARD()" in prompt and "[----] -OLD_RECOVERY()" in prompt


def test_long_removed_block_does_not_displace_cited_post_image_line():
    tail = (
        "@@ -900,501 +900,2 @@\n"
        + "".join("-old_%d = '%s'\n" % (n, "x" * 60) for n in range(500))
        + "+POST_IMAGE_ANCHOR()\n context_after\n"
    )
    prompt = _large_prompt(_large_diff(tail), (900, 900))
    assert "[+ 900] +POST_IMAGE_ANCHOR()" in prompt
    assert "[----] -old_499" in prompt and "context_after" in prompt


def test_source_line_tags_do_not_choose_the_anchor():
    values = ["padding_%d = '%s'" % (n, "x" * 60) for n in range(700)]
    values[0] = "fake = '[+ 600] +FAKE_ANCHOR()'"
    values[599] = "REAL_ANCHOR()"
    prompt = _large_prompt(_large_diff(values=values))
    assert "[+ 600] +REAL_ANCHOR()" in prompt
    assert "FAKE_ANCHOR" not in _payload(prompt)


def test_long_anchor_line_is_clipped_without_displacing_neighbors():
    values = ["padding_%d = '%s'" % (n, "x" * 60) for n in range(700)]
    values[598:602] = ["BEFORE()", "LONG_ANCHOR = '" + "x" * 20000, "except Error:", "AFTER()"]
    prompt = _large_prompt(_large_diff(values=values))
    assert "[+ 600] +LONG_ANCHOR" in prompt
    assert "BEFORE()" in prompt and "except Error:" in prompt and "AFTER()" in prompt
    assert "line truncated" in prompt.lower()
    assert len(_payload(prompt)) <= 8192


@pytest.mark.parametrize("lr", [(), (0, 1), (5, 3), (True, True), ("600", "600"), (9000, 9000)])
def test_invalid_or_unavailable_anchor_uses_explicit_bounded_prefix(lr):
    prompt = _large_prompt(_large_diff(), lr)
    assert "padding_0" in prompt
    assert "anchor unavailable" in prompt.lower()
    assert "omitted" in prompt.lower()
    assert len(_payload(prompt)) <= 8192


def test_missing_anchor_uses_explicit_bounded_prefix():
    from code_forge.falsify_real import _diff_for_file

    selected = _diff_for_file(_large_diff(), "x.py")
    assert "padding_0" in selected and "anchor unavailable" in selected.lower()
    assert len(selected) <= 8192


def test_unparseable_large_diff_falls_back_without_invented_line_numbers():
    bad = _large_diff().replace("@@ -0,0 +1,700 @@", "@@ -0,0 +1,900 @@")
    selected = _payload(_large_prompt(bad))
    assert "anchor unavailable" in selected.lower()
    assert "[+ 600]" not in selected
    assert len(selected) <= 8192


def test_unicode_limit_counts_characters_and_discloses_omission():
    values = ["value_%d = '%s'" % (n, chr(0xE9) * 60) for n in range(700)]
    selected = _payload(_large_prompt(_large_diff(values=values)))
    assert "[+ 600]" in selected
    assert "characters" in selected and "bytes" not in selected
    assert len(selected) <= 8192 and len(selected.encode()) > 8192


def test_small_diff_retains_exact_annotation_with_or_without_anchor():
    from code_forge.diff import annotate_diff_lines, split_diff_for_files
    from code_forge.falsify_real import _diff_for_file

    expected = annotate_diff_lines(split_diff_for_files(DIFF, ["sphinx/domains/std.py"]))
    assert _diff_for_file(DIFF, "sphinx/domains/std.py") == expected
    small = _large_diff(values=["one = 1", "two = 2"])
    assert _payload(_large_prompt(small, (1, 1))) == annotate_diff_lines(small)


def test_cross_hunk_range_explicitly_discloses_incomplete_cited_range():
    tail = "@@ -900 +900 @@\n-OLD()\n+NEW()\n"
    selected = _payload(_large_prompt(_large_diff(tail), (690, 901)))
    assert "[+ 690]" in selected
    assert "cited range and hunks may be incomplete" in selected


@pytest.mark.parametrize("lr", [(700, 700), (9000, 9000)])
def test_large_diff_preserves_no_newline_marker_or_discloses_unavailable_anchor(lr):
    diff = _large_diff() + "\\ No newline at end of file\n"
    selected = _payload(_large_prompt(diff, lr))
    if lr[0] == 700:
        assert "[+ 700]" in selected and "[    ] \\ No newline at end of file" in selected
    else:
        assert "anchor unavailable" in selected


def test_large_crlf_diff_uses_structural_post_image_numbers():
    prompt = _large_prompt(_large_diff().replace("\n", "\r\n"))
    assert "[+ 600] +padding_599" in prompt


def test_large_source_with_unicode_line_separator_keeps_git_line_coordinates():
    values = ["padding_%d = '%s'" % (n, "x" * 60) for n in range(700)]
    values[599] = "left" + chr(0x2028) + "right"
    prompt = _large_prompt(_large_diff(values=values))
    assert "[+ 600] +left" + chr(0x2028) + "right\n" in prompt
    assert "[+ 601] +padding_600" in prompt


def test_large_metadata_only_diff_uses_explicit_prefix():
    diff = "diff --git a/x.py b/x.py\nold mode 100644\nnew mode 100755\n" + "note " * 3000
    selected = _payload(_large_prompt(diff))
    assert "old mode 100644" in selected and "anchor unavailable" in selected
    assert len(selected) <= 8192


def test_large_hunk_header_is_clipped_without_displacing_anchor():
    diff = _large_diff().replace("@@ -0,0 +1,700 @@", "@@ -0,0 +1,700 @@ " + "x" * 20000)
    selected = _payload(_large_prompt(diff))
    assert "[+ 600]" in selected and "line truncated" in selected
    assert len(selected) <= 8192


def test_annotation_exactly_at_cap_is_unchanged():
    from code_forge.diff import annotate_diff_lines

    small = _large_diff(values=["anchor"])
    diff = small.replace("+anchor", "+anchor" + "x" * (8192 - len(annotate_diff_lines(small))))
    selected = _payload(_large_prompt(diff, (1, 1)))
    assert selected == annotate_diff_lines(diff)
    assert len(selected) == 8192


# ---- wiring: every build_falsifier call site passes the diff ------------

_SRC = Path(__file__).resolve().parent.parent / "src" / "code_forge"


def _build_falsifier_calls(path: Path):
    tree = ast.parse(path.read_text())
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
            if name == "build_falsifier":
                out.append({kw.arg for kw in node.keywords})
    return out


def test_every_review_path_passes_diff_text_to_build_falsifier():
    """cli (outlet A), outlet_c (subagent), cross_repo (sibling repos).
    mcp_server's sampling path uses the stub on purpose and is excluded."""
    for rel in ("cli.py", "outlet_c.py", "cross_repo.py"):
        calls = _build_falsifier_calls(_SRC / rel)
        assert calls, rel
        for kws in calls:
            assert "diff_text" in kws, "%s: build_falsifier without diff_text" % rel


def test_factory_threads_diff_text_to_real_falsifier():
    from code_forge.factories import build_falsifier

    f = build_falsifier("real", backend=None, diff_text=DIFF)
    assert f._diff_text == DIFF
    f = build_falsifier("auto", backend=None, diff_text=DIFF)
    assert getattr(f, "_diff_text", None) == DIFF


def test_cross_repo_falsifier_uses_the_threads_own_diff():
    """The first wiring referenced resolved_for_l1, which only the primary
    thread defines; sibling threads raised NameError inside _thread_fn and
    their receipts vanished (test_cross_repo.py caught it). The behavioural
    proof is test_l0_runs_on_each_repo; this pins the shape so the
    primary-only local cannot creep back into the shared call."""
    src = (_SRC / "cross_repo.py").read_text()
    # The call must not depend on the primary-only local.
    import ast

    calls = [
        node
        for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "build_falsifier"
    ]
    assert len(calls) == 1
    value = next(k.value for k in calls[0].keywords if k.arg == "diff_text")
    assert ast.unparse(value) == "e['diff']"
    assert "resolved_for_l1" not in ast.unparse(calls[0])


# ---- review R4: subagent outlet is a production falsifier path too ---------


def test_run_outlet_c_forwards_context_rows_to_build_falsifier(monkeypatch):
    """cli.py's main line gathers RemovedSymbolReaders and hands the rows
    to build_falsifier. Outlet C returns before that gather and built
    its own falsifier without them -- the one production path where the
    A4 readers were silently absent."""
    import code_forge.factories as fac
    import code_forge.outlet_c as oc

    seen = {}

    def fake_build(engine, backend=None, diff_text=None, context_rows=None, **kw):
        seen["rows"] = context_rows
        seen["diff"] = diff_text

        class _F:
            def falsify(self, f):
                return f.disposition

        return _F()

    monkeypatch.setattr(fac, "build_falsifier", fake_build)
    # run_outlet_c imports build_falsifier lazily from .factories
    rows = [object(), object()]
    try:
        oc.run_outlet_c(
            resolved_review=type(
                "R",
                (),
                {
                    "git_diff": "diff --git a/x b/x\n",
                    "source_files": [],
                    "baseline_content": None,
                    "mode_hint": "git",
                },
            )(),
            source_hash="h",
            cwd=".",
            spawn_fn=lambda *a, **k: None,
            clean_round_threshold=1,
            backend=None,
            engine="auto",
            context_rows=rows,
        )
    except Exception:  # noqa: BLE001 -- Only pre-dispatch builder arguments are under test here.
        pass  # the machine may not run to completion on this stub; the
        # assertion is about what reached build_falsifier
    assert seen.get("rows") is rows
    assert seen.get("diff") == "diff --git a/x b/x\n"


def test_dispatch_subagent_does_not_reference_an_undefined_args():
    """R4 added a context gather to _dispatch_subagent that read
    `args`, a name the function never received. pyflakes catches it;
    so does calling the function with outlet='subagent'."""
    import subprocess
    import sys

    r = subprocess.run(
        [sys.executable, "-m", "pyflakes", "src/code_forge/cli.py"], capture_output=True, text=True
    )
    assert "undefined name 'args'" not in r.stdout, r.stdout


def test_repeated_falsifier_names_reuse_preserves_file_specific_hunks():
    from code_forge import diff

    findings = [
        _finding("sphinx/domains/std.py"),
        _finding("other/file.py", (1, 1)),
        _finding("absent.py", (1, 1)),
    ]
    expected = [_capture(RealFalsifier(diff_text=DIFF), f) for f in findings]
    falsifier = RealFalsifier(diff_text=DIFF)

    with patch.object(diff, "changed_files_in_order", wraps=diff.changed_files_in_order) as names:
        actual = [_capture(falsifier, f) for f in findings]
        assert names.call_count == 1
    assert actual == expected
    assert "SECRET_OTHER_FILE_LINE" not in actual[0]
    assert "SECRET_OTHER_FILE_LINE" in actual[1]
    assert "## Diff" not in actual[2]


def test_falsifier_names_reuse_is_instance_and_exact_diff_identity_bound():
    from code_forge import diff

    same_value = "".join((DIFF[:1], DIFF[1:]))
    assert same_value == DIFF and same_value is not DIFF
    changed = DIFF.replace("other/file.py", "different/file.py")
    falsifier = RealFalsifier(diff_text=DIFF)
    with patch.object(diff, "changed_files_in_order", wraps=diff.changed_files_in_order) as names:
        original = _capture(falsifier, _finding())
        assert names.call_count == 1
        falsifier._diff_text = same_value
        assert _capture(falsifier, _finding()) == original
        assert names.call_count == 2
        falsifier._diff_text = changed
        assert "different/file.py" in _capture(falsifier, _finding())
        assert names.call_count == 3
        falsifier._diff_text = DIFF
        assert _capture(falsifier, _finding()) == original
        assert names.call_count == 3
        assert _capture(RealFalsifier(diff_text=DIFF), _finding()) == original
        assert names.call_count == 4


def test_falsifier_names_reuse_preserves_malformed_and_metadata_path_contracts():
    from code_forge import diff

    # A traditional sibling belongs in the ordered names but not in the
    # Git-frame hunk projection. Repeat the anchored Git frame as well.
    mixed = (
        "--- a/plain.py\n+++ b/plain.py\n@@ -1 +1 @@\n-old\n+new\n"
        "diff --git a/mode.py b/mode.py\nold mode 100644\nnew mode 100755\n" + DIFF + DIFF
    )
    malformed = mixed.replace("@@ -305,3 +305,3 @@", "@@ -305,30 +305,3 @@")
    for packet in (mixed, malformed, mixed.replace("\n", "\r\n")):
        findings = [_finding("plain.py"), _finding("mode.py"), _finding()]
        expected = [_capture(RealFalsifier(diff_text=packet), f) for f in findings]
        falsifier = RealFalsifier(diff_text=packet)
        with patch.object(diff, "changed_files_in_order", wraps=diff.changed_files_in_order) as names:
            assert [_capture(falsifier, f) for f in findings] == expected
            assert names.call_count == 1


def test_falsifier_names_reuse_is_synchronized_across_workers():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from code_forge import diff

    findings = [_finding("sphinx/domains/std.py"), _finding("other/file.py", (1, 1))] * 4
    expected = [_capture(RealFalsifier(diff_text=DIFF), f) for f in findings]
    falsifier = RealFalsifier(diff_text=DIFF)
    barrier = threading.Barrier(len(findings))
    actual = {}
    call_count = 0
    real_names = diff.changed_files_in_order
    lock = threading.Lock()

    def counted_names(packet):
        nonlocal call_count
        with lock:
            call_count += 1
        return real_names(packet)

    def fake(prompt, **kw):
        with lock:
            actual[threading.get_ident()] = prompt
        return SimpleNamespace(content={"verdict": "DISMISSED", "reasoning": "r"})

    def invoke(finding):
        barrier.wait(timeout=5)
        assert falsifier.falsify(finding) is Disposition.DISMISSED
        return actual[threading.get_ident()]

    with (
        patch.object(diff, "changed_files_in_order", side_effect=counted_names),
        patch("code_forge.falsify_real.llm_invoke", side_effect=fake),
        ThreadPoolExecutor(max_workers=len(findings)) as pool,
    ):
        assert list(pool.map(invoke, findings)) == expected
    assert call_count == 1


def test_falsifier_names_reuse_keeps_failed_parse_unstored():
    from code_forge import diff

    falsifier = RealFalsifier(diff_text=DIFF)
    original = diff.changed_files_in_order
    with patch.object(diff, "changed_files_in_order", side_effect=RuntimeError("parse interrupted")):
        with pytest.raises(RuntimeError, match="parse interrupted"):
            _capture(falsifier, _finding())
    with patch.object(diff, "changed_files_in_order", wraps=original) as names:
        prompt = _capture(falsifier, _finding())
        assert _capture(falsifier, _finding()) == prompt
        assert names.call_count == 1


def test_falsifier_names_reuse_caches_empty_projection_across_workers():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from code_forge import diff

    packet = "nonempty but no diff frames\n"
    assert packet and tuple(diff.changed_files_in_order(packet)) == ()
    expected = _capture(RealFalsifier(), _finding())
    falsifier = RealFalsifier(diff_text=packet)
    barrier = threading.Barrier(8)
    seen = []
    seen_lock = threading.Lock()

    def fake(prompt, **kw):
        with seen_lock:
            seen.append(prompt)
        return SimpleNamespace(content={"verdict": "DISMISSED", "reasoning": "r"})

    def invoke(_):
        barrier.wait(timeout=10)
        return falsifier.falsify(_finding())

    with (
        patch.object(diff, "changed_files_in_order", wraps=diff.changed_files_in_order) as names,
        patch("code_forge.falsify_real.llm_invoke", side_effect=fake),
        ThreadPoolExecutor(max_workers=8) as pool,
    ):
        assert list(pool.map(invoke, range(8))) == [Disposition.DISMISSED] * 8
    assert names.call_count == 1
    assert seen == [expected] * 8
    assert all("## Other files changed" not in prompt for prompt in seen)


def test_falsifier_names_reuse_preserves_quoted_raw_spelling_and_repeated_sections():
    from code_forge import diff

    def frame(a, b, marker):
        return f"diff --git {a} {b}\n--- {a}\n+++ {b}\n@@ -1 +1 @@\n-OLD_{marker}\n+NEW_{marker}\n"

    quoted = frame(r'"a/quoted\040name.py"', r'"b/quoted\040name.py"', "QUOTED")
    raw = frame("a/café.py", "b/café.py", "RAW")
    decomposed = frame("a/cafe\u0301.py", "b/cafe\u0301.py", "DECOMPOSED")
    repeated = frame(r'"a/caf\303\251.py"', r'"b/caf\303\251.py"', "REPEATED")
    packet = quoted + raw + decomposed + repeated + quoted
    paths = ["quoted name.py", "café.py", "cafe\u0301.py"]
    assert diff.changed_files_in_order(packet) == paths
    uncached = RealFalsifier(diff_text=packet)
    uncached._changed_file_context = None
    reused = RealFalsifier(diff_text=packet)
    findings = [_finding(path, (1, 1)) for path in paths] * 2

    with patch.object(diff, "changed_files_in_order", wraps=diff.changed_files_in_order) as names:
        expected = [_capture(uncached, f) for f in findings]
        assert names.call_count == len(findings)
        actual = [_capture(reused, f) for f in findings]
        assert names.call_count == len(findings) + 1
    assert actual == expected

    for finding, prompt in zip(findings, actual, strict=True):
        hunks, siblings = prompt.split("## Other files changed in the same diff\n")
        assert siblings.split("their contents are not shown.\n", 1)[1].splitlines() == [
            path for path in paths if path != finding.file
        ]
        expected_markers = {
            "quoted name.py": ["QUOTED", "QUOTED"],
            "café.py": ["RAW", "REPEATED"],
            "cafe\u0301.py": ["DECOMPOSED"],
        }
        assert [
            line.partition("+NEW_")[2] for line in hunks.splitlines() if "+NEW_" in line
        ] == expected_markers[finding.file]


def test_falsifier_names_reuse_rebuilds_after_first_worker_parse_failure():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from code_forge import diff

    falsifier = RealFalsifier(diff_text=DIFF)
    context = falsifier._changed_file_context
    assert context is not None
    real_lock = context._lock
    parser_entered = threading.Event()
    waiter_at_lock = threading.Event()
    attempts = 0
    successes = 0
    real_parser = diff.changed_files_in_order
    expected = _capture(RealFalsifier(diff_text=DIFF), _finding())
    seen = []
    seen_lock = threading.Lock()

    class ObservedLock:
        def __enter__(self):
            if parser_entered.is_set():
                waiter_at_lock.set()
            return real_lock.__enter__()

        def __exit__(self, *args):
            return real_lock.__exit__(*args)

    context._lock = ObservedLock()

    def parse(packet):
        nonlocal attempts, successes
        attempts += 1
        assert packet is DIFF
        if attempts == 1:
            parser_entered.set()
            assert waiter_at_lock.wait(timeout=10)
            assert context._paths is None
            raise RuntimeError("first concurrent parse interrupted")
        result = real_parser(packet)
        assert context._paths is None
        successes += 1
        return result

    def fake(prompt, **kw):
        with seen_lock:
            seen.append(prompt)
        return SimpleNamespace(content={"verdict": "DISMISSED", "reasoning": "r"})

    with (
        patch.object(diff, "changed_files_in_order", side_effect=parse),
        patch("code_forge.falsify_real.llm_invoke", side_effect=fake),
        ThreadPoolExecutor(max_workers=8) as pool,
    ):
        failed = pool.submit(falsifier.falsify, _finding())
        assert parser_entered.wait(timeout=10)
        waiters = [pool.submit(falsifier.falsify, _finding()) for _ in range(7)]
        with pytest.raises(RuntimeError, match="first concurrent parse interrupted"):
            failed.result(timeout=10)
        assert [f.result(timeout=10) for f in waiters] == [Disposition.DISMISSED] * 7
        assert falsifier.falsify(_finding()) is Disposition.DISMISSED

    assert waiter_at_lock.is_set()
    assert attempts == 2 and successes == 1
    assert context._paths == tuple(real_parser(DIFF))
    assert seen == [expected] * 8


def test_falsifier_frame_offsets_retain_order_and_raw_identity():
    from code_forge import diff

    def frame(a, b, marker):
        return (
            f"diff --git {a} {b}\n--- {a}\n+++ {b}\n@@ -1,2 +1,2 @@\n"
            f"--- body {marker}\n+++ body {marker}\n context\n"
        )

    quoted = frame(r'"a/space\040name.py"', r'"b/space\040name.py"', "QUOTED")
    raw = frame("a/café.py", "b/café.py", "RAW")
    decomposed = frame("a/cafe\u0301.py", "b/cafe\u0301.py", "DECOMPOSED")
    repeat = frame(r'"a/caf\303\251.py"', r'"b/caf\303\251.py"', "REPEATED")
    meta = "diff --git a/mode.py b/mode.py\nold mode 100644\nnew mode 100755\n"
    plain = "--- a/plain.py\n+++ b/plain.py\n@@ -1 +1 @@\n-old\n+new\n"
    packet = plain + quoted + raw + meta + decomposed + repeat + quoted
    paths = ["space name.py", "café.py", "cafe\u0301.py", "mode.py", "plain.py", "absent.py"]
    for text in (
        packet,
        packet.replace("\n", "\r\n"),
        packet.rstrip("\n"),
        packet.replace("@@ -1,2 +1,2 @@", "@@ -1,20 +1,20 @@", 1),
    ):
        # The original splitter, not the path-name parser, defines membership.
        # In particular a traditional frame has None identity.
        wanted = {path: diff.split_diff_for_files(text, [path]) for path in paths}
        assert not wanted["plain.py"] and not wanted["absent.py"]
        cached = RealFalsifier(diff_text=text)
        context = cached._changed_file_context
        assert context is not None
        uncached = RealFalsifier(diff_text=text)
        uncached._changed_file_context = None
        findings = [_finding(path, (1, 1)) for path in paths] * 2
        expected = [_capture(uncached, f) for f in findings]
        with patch.object(diff, "split_diff_for_files", wraps=diff.split_diff_for_files) as split:
            assert [_capture(cached, f) for f in findings] == expected
            assert split.call_count == 0
        assert {path: context.section_for(text, path) for path in paths} == wanted
        assert context.section_for(text, "absent.py") == ""
        assert context._frame_offsets is not None
        assert all(
            type(spans) is tuple
            and all(type(span) is tuple and all(type(i) is int for i in span) for span in spans)
            for spans in context._frame_offsets.values()
        )
        with pytest.raises(TypeError):
            context._frame_offsets["unexpected"] = ()
    valid = diff.split_diff_for_files(packet, ["café.py"])
    assert valid == raw + repeat and "DECOMPOSED" not in valid


def test_falsifier_frame_offsets_do_not_share_annotations_or_anchor_excerpts():
    from code_forge import diff

    packet = _large_diff() + DIFF
    reused = RealFalsifier(diff_text=packet)
    cold = RealFalsifier(diff_text=packet)
    cold._changed_file_context = None
    findings = [
        _finding("x.py", (50, 50)),
        _finding("x.py", (600, 600)),
        _finding("x.py", (50, 50)),
        _finding("x.py", (9000, 9000)),
    ]
    expected = [_capture(cold, f) for f in findings]
    with patch.object(diff, "annotate_diff_lines", wraps=diff.annotate_diff_lines) as annotate:
        actual = [_capture(reused, f) for f in findings]
        assert annotate.call_count == len(findings)
        assert all(call.args == (_large_diff(),) for call in annotate.call_args_list)
    assert actual == expected
    assert actual[0] == actual[2] and actual[0] != actual[1]
    assert "anchor unavailable" in actual[3]


def test_falsifier_frame_offsets_fall_back_on_different_diff_identity():
    from code_forge import diff

    packet = _large_diff(values=["old_x = 1", "new_x = 1"])
    same_value = ("!" + packet)[1:]
    assert same_value == packet and same_value is not packet
    changed = packet.replace("new_x = 1", "replaced = 2")
    falsifier = RealFalsifier(diff_text=packet)
    finding = _finding("x.py", (2, 2))
    expected = _capture(falsifier, finding)
    context = falsifier._changed_file_context
    assert context is not None and context._frame_offsets is not None
    original_index = context._frame_offsets
    with patch.object(diff, "split_diff_for_files", wraps=diff.split_diff_for_files) as split:
        for current in (same_value, changed):
            falsifier._diff_text = current
            assert context.section_for(current, "x.py") is None
            prompt = _capture(falsifier, finding)
            cold = RealFalsifier(diff_text=current)
            cold._changed_file_context = None
            assert prompt == _capture(cold, finding)
        falsifier._diff_text = packet
        assert _capture(falsifier, finding) == expected
        assert split.call_count == 4
    assert context._frame_offsets is original_index


def test_falsifier_frame_offsets_publish_empty_once_across_workers():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from code_forge import diff

    packet = "nonempty with no Git frames\n"
    falsifier = RealFalsifier(diff_text=packet)
    expected = _capture(RealFalsifier(), _finding())
    barrier = threading.Barrier(8)
    seen = []
    lock = threading.Lock()

    def fake(prompt, **kw):
        with lock:
            seen.append(prompt)
        return SimpleNamespace(content={"verdict": "DISMISSED", "reasoning": "r"})

    def invoke(_):
        barrier.wait(timeout=10)
        return falsifier.falsify(_finding())

    with (
        patch.object(diff, "iter_diff_sections", wraps=diff.iter_diff_sections) as frames,
        patch.object(diff, "split_diff_for_files", wraps=diff.split_diff_for_files) as split,
        patch("code_forge.falsify_real.llm_invoke", side_effect=fake),
        ThreadPoolExecutor(max_workers=8) as pool,
    ):
        assert list(pool.map(invoke, range(8))) == [Disposition.DISMISSED] * 8
        assert frames.call_count == 1  # Names' own empty-parse fallback never enters the iterator.
        assert split.call_count == 0
    assert seen == [expected] * 8


def test_falsifier_frame_offsets_rebuild_after_contended_partial_parse():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from code_forge import diff

    packet = _large_diff(values=["one = 1", "two = 2"]) + DIFF.split("diff --git a/other/file.py")[0]
    falsifier = RealFalsifier(diff_text=packet)
    context = falsifier._changed_file_context
    assert context is not None
    real_lock = context._lock
    first_frame = threading.Event()
    waiter_at_lock = threading.Event()
    real_iterator = diff.iter_diff_sections
    attempts = successes = 0
    cold = RealFalsifier(diff_text=packet)
    cold._changed_file_context = None
    expected = _capture(cold, _finding("x.py", (2, 2)))
    seen = []
    lock = threading.Lock()

    class ObservedLock:
        def __enter__(self):
            if first_frame.is_set():
                waiter_at_lock.set()
            return real_lock.__enter__()

        def __exit__(self, *args):
            return real_lock.__exit__(*args)

    context._lock = ObservedLock()

    def frames(text):
        nonlocal attempts, successes
        building = context._frame_offsets is None
        if building:
            attempts += 1
        for i, entry in enumerate(real_iterator(text)):
            yield entry
            if building and attempts == 1 and i == 0:
                first_frame.set()
                assert waiter_at_lock.wait(timeout=10)
                assert context._frame_offsets is None
                raise RuntimeError("partial frame scan interrupted")
        if building:
            successes += 1

    def fake(prompt, **kw):
        with lock:
            seen.append(prompt)
        return SimpleNamespace(content={"verdict": "DISMISSED", "reasoning": "r"})

    with (
        patch.object(diff, "iter_diff_sections", side_effect=frames),
        patch("code_forge.falsify_real.llm_invoke", side_effect=fake),
        ThreadPoolExecutor(max_workers=8) as pool,
    ):
        failed = pool.submit(falsifier.falsify, _finding("x.py", (2, 2)))
        assert first_frame.wait(timeout=10)
        waiters = [pool.submit(falsifier.falsify, _finding("x.py", (2, 2))) for _ in range(7)]
        with pytest.raises(RuntimeError, match="partial frame scan interrupted"):
            failed.result(timeout=10)
        assert [f.result(timeout=10) for f in waiters] == [Disposition.DISMISSED] * 7
        assert falsifier.falsify(_finding("x.py", (2, 2))) is Disposition.DISMISSED
    assert attempts == 2 and successes == 1 and waiter_at_lock.is_set()
    assert seen == [expected] * 8
    assert context._frame_offsets is not None and len(context._frame_offsets) == 2


def test_falsifier_frame_offsets_decline_nonverbatim_iterator_output():
    from code_forge import diff
    from code_forge.falsify_real import _ChangedFileContext, _diff_for_file

    packet = _large_diff(values=["one = 1", "two = 2"])
    expected = _diff_for_file(packet, "x.py")
    context = _ChangedFileContext(packet)
    real_iterator = diff.iter_diff_sections
    attempts = 0

    def frames(text):
        nonlocal attempts
        attempts += 1
        for member, frame in real_iterator(text):
            if attempts == 1:
                yield member, "!" + frame[1:]
            else:
                yield member, frame

    with (
        patch.object(diff, "iter_diff_sections", side_effect=frames),
        patch.object(diff, "split_diff_for_files", wraps=diff.split_diff_for_files) as split,
    ):
        assert _diff_for_file(packet, "x.py", _context=context) == expected
        assert context._frame_offsets is None and split.call_count == 1
        assert _diff_for_file(packet, "x.py", _context=context) == expected
        assert context._frame_offsets is not None and split.call_count == 1
    assert attempts == 3
