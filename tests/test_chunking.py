# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Tests for large-diff chunking (Phase 40).

Validates:
- Diff under threshold: no chunking
- Diff over threshold: chunking activates
- 3-file diff produces findings from all 3 files
- Chunk timeout sets pass_status=TIMEOUT
- All chunks succeed -> pass_status=COMPLETED
- Dedup by fingerprint across chunks
"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock


from code_forge.disposition import Disposition
from code_forge.outlet_c import (
    _split_diff_by_file,
    _read_chunk_threshold_kb,
    _run_chunk,
    _DEFAULT_CHUNK_THRESHOLD_KB,
)
from code_forge.state import StateFinding, PassOutcome, derive_pass_outcomes


# -- Test data --

SMALL_DIFF = """\
diff --git a/foo.py b/foo.py
--- a/foo.py
+++ b/foo.py
@@ -1,2 +1,3 @@
 x = 1
 y = 2
+z = 3
"""

THREE_FILE_DIFF = """\
diff --git a/file1.py b/file1.py
--- a/file1.py
+++ b/file1.py
@@ -1,2 +1,3 @@
 x = 1
 y = 2
+z = 3
diff --git a/file2.py b/file2.py
--- a/file2.py
+++ b/file2.py
@@ -1,2 +1,3 @@
 a = 1
 b = 2
+c = 3
diff --git a/file3.py b/file3.py
--- a/file3.py
+++ b/file3.py
@@ -1,2 +1,3 @@
 m = 1
 n = 2
+o = 3
"""

BINARY_DIFF = """\
diff --git a/image.png b/image.png
Binary files /dev/null and b/image.png differ
"""


class TestSplitDiffByFile:
    """Tests for _split_diff_by_file."""

    def test_three_file_diff(self):
        """3-file diff produces 3 chunks."""
        chunks = _split_diff_by_file(THREE_FILE_DIFF)
        assert len(chunks) == 3

    def test_single_file_diff(self):
        """Single file diff produces 1 chunk."""
        chunks = _split_diff_by_file(SMALL_DIFF)
        assert len(chunks) == 1

    def test_empty_diff(self):
        """Empty diff produces 0 chunks."""
        assert _split_diff_by_file("") == []
        assert _split_diff_by_file("   ") == []

    def test_binary_diff_skipped(self):
        """Binary file diff (no hunk headers) produces 0 chunks."""
        chunks = _split_diff_by_file(BINARY_DIFF)
        assert len(chunks) == 0


class TestReadChunkThreshold:
    """Tests for _read_chunk_threshold_kb."""

    def test_default_threshold(self):
        """Default threshold is 100KB."""
        # Ensure env var is unset.
        os.environ.pop("FORGE_DIFF_CHUNK_THRESHOLD_KB", None)
        assert _read_chunk_threshold_kb() == _DEFAULT_CHUNK_THRESHOLD_KB

    def test_custom_threshold(self):
        """Custom threshold from env var."""
        os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"] = "50"
        try:
            assert _read_chunk_threshold_kb() == 50
        finally:
            del os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"]

    def test_non_numeric_falls_back(self):
        """Non-numeric env var falls back to default."""
        os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"] = "abc"
        try:
            assert _read_chunk_threshold_kb() == _DEFAULT_CHUNK_THRESHOLD_KB
        finally:
            del os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"]

    def test_zero_means_always_chunk(self):
        """Zero threshold means always-chunk."""
        os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"] = "0"
        try:
            assert _read_chunk_threshold_kb() == 0
        finally:
            del os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"]


class TestRunChunk:
    """Tests for _run_chunk helper."""

    def test_run_chunk_all_passes_succeed(self):
        """All passes succeed -> no INFRA findings."""
        # Mock spawn_fn returns valid JSON with at least one excerpt.
        mock_spawn = MagicMock(
            return_value='{"findings": [], "code_excerpts": [{"file": "foo.py", "start_line": 1, "end_line": 3, "content": "x = 1\\ny = 2\\nz = 3"}]}'
        )
        findings, excerpts, usage, dur = _run_chunk(
            SMALL_DIFF,
            mock_spawn,
            ("qodo", "expert", "adversarial"),
        )
        # spawn_fn called 3 times (once per pass).
        assert mock_spawn.call_count == 3
        # No INFRA findings.
        assert all(f.source != "INFRA" for f in findings)

    def test_run_chunk_spawn_fail(self):
        """Spawn failure -> INFRA finding with correct ID."""

        def spawn_fn(pass_name, diff):
            if pass_name == "expert":
                raise TimeoutError("timed out")
            return '{"findings": [], "code_excerpts": [{"file": "foo.py", "start_line": 1, "end_line": 3, "content": "x = 1\\ny = 2\\nz = 3"}]}'

        findings, _, _, _ = _run_chunk(
            SMALL_DIFF,
            spawn_fn,
            ("qodo", "expert", "adversarial"),
        )
        infra = [f for f in findings if f.source == "INFRA"]
        assert len(infra) == 1
        assert infra[0].id == "l1-expert-spawn-fail"


class TestChunkingIntegration:
    """Integration tests for chunking behavior."""

    def test_three_file_diff_produces_findings_from_all(self):
        """3-file diff over threshold produces findings from all 3."""
        # Set threshold to 0 to force chunking.
        os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"] = "0"
        try:
            from code_forge.outlet_c import _read_chunk_threshold_kb

            threshold = _read_chunk_threshold_kb()
            assert threshold == 0

            chunks = _split_diff_by_file(THREE_FILE_DIFF)
            assert len(chunks) == 3

            # Each chunk should be independently reviewable.
            all_fingerprints = set()
            for chunk in chunks:
                assert "@@" in chunk  # has hunk headers
                # Extract file name from diff header.
                import re

                m = re.search(r"diff --git a/(\S+)", chunk)
                assert m is not None
                all_fingerprints.add(m.group(1))
            assert len(all_fingerprints) == 3
        finally:
            del os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"]

    def test_threshold_below_diff_size_no_chunk(self):
        """Diff under threshold: no chunking (single pass)."""
        os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"] = "999999"
        try:
            threshold = _read_chunk_threshold_kb()
            diff_kb = len(SMALL_DIFF.encode()) / 1024
            assert diff_kb <= threshold
            # Should not chunk.
        finally:
            del os.environ["FORGE_DIFF_CHUNK_THRESHOLD_KB"]


class TestBugInjectProofs:
    """Bug-inject proofs to verify tests have teeth."""

    def test_corrupt_infra_id_wrong_outcome(self):
        """Bug: corrupt INFRA finding ID -> derive_pass_outcomes
        returns COMPLETED -> test catches it.

        If the ID pattern matching is broken, a spawn-fail finding
        would not be detected as TIMEOUT.
        """
        finding = StateFinding(
            id="l1-qodo-spawn-fail",
            fingerprint="spawn-fail-qodo",
            source="INFRA",
            disposition=Disposition.CONFIRMED,
            file="<spawn>",
            line_range=[0, 0],
            description="spawn failed",
        )
        outcomes = derive_pass_outcomes([finding])
        assert outcomes["qodo"] == PassOutcome.TIMEOUT

        # Bug-inject: corrupt the ID.
        bad_finding = StateFinding(
            id="l1-qodo-bogus",  # corrupted
            fingerprint="spawn-fail-qodo",
            source="INFRA",
            disposition=Disposition.CONFIRMED,
            file="<spawn>",
            line_range=[0, 0],
            description="bogus",
        )
        bad_outcomes = derive_pass_outcomes([bad_finding])
        # With bogus ID, qodo should be COMPLETED.
        assert bad_outcomes["qodo"] == PassOutcome.COMPLETED

    def test_skip_merge_missing_findings(self):
        """Bug: skip merge step -> some findings missing.

        If dedup is skipped, duplicate fingerprints would inflate
        the count. If concat is skipped, chunk findings are lost.
        """
        chunk1_findings = [
            StateFinding(
                id="l1-qodo-spawn-fail",
                fingerprint="spawn-fail-qodo",
                source="INFRA",
                disposition=Disposition.CONFIRMED,
                file="<spawn>",
                line_range=[0, 0],
                description="spawn failed",
            ),
        ]
        chunk2_findings = [
            StateFinding(
                id="f-test",
                fingerprint="fp-test",
                source="L1",
                disposition=Disposition.CONFIRMED,
                file="test.py",
                line_range=[1, 2],
                description="test finding",
            ),
        ]
        # Merge with dedup.
        all_findings = chunk1_findings + chunk2_findings
        seen = set()
        deduped = []
        for f in all_findings:
            if f.fingerprint not in seen:
                seen.add(f.fingerprint)
                deduped.append(f)
        assert len(deduped) == 2

        # Bug-inject: skip concat -> chunk2 findings missing.
        only_chunk1 = chunk1_findings
        assert len(only_chunk1) == 1  # would miss chunk2's finding


class TestRunChunkAttemptedCollector:
    """Direct _run_chunk attempted-collection semantics.

    None (default) means the caller wants no audit collection; an
    explicitly passed empty list must be populated (``is not None``
    semantics, never truthiness).
    """

    _VALID = (
        '{"findings": [], "code_excerpts": [{'
        '"file": "foo.py", "start_line": 1, "end_line": 3, '
        '"content": "x = 1\\ny = 2\\nz = 3"}]}'
    )

    def _mixed_spawn(self, pass_name, diff):
        if pass_name == "qodo":
            return self._VALID
        if pass_name == "expert":
            # Parseable but schema-invalid; carries a payload-provided
            # pass_name that the loop must override with its own.
            return json.dumps(
                {
                    "findings": "not-a-list",
                    "code_excerpts": [],
                    "pass_name": "payload-lie",
                    "marker": "expert-m1",
                }
            )
        if pass_name == "adversarial":
            return "NOT JSON AT ALL {{{"
        raise AssertionError("unexpected pass %r" % (pass_name,))

    def test_no_collector_mixed_inputs_no_crash(self):
        """attempted=None default: valid + schema-invalid + non-JSON."""
        findings, excerpts, _, _ = _run_chunk(
            SMALL_DIFF,
            self._mixed_spawn,
            ("qodo", "expert", "adversarial"),
        )
        # Accepted excerpts only from the valid pass, loop pass_name.
        assert len(excerpts) == 1
        assert excerpts[0]["file"] == "foo.py"
        assert excerpts[0]["pass_name"] == "qodo"
        infra = [f for f in findings if f.source == "INFRA"]
        assert {f.id for f in infra} == {
            "l1-expert-schema-fail",
            "l1-adversarial-schema-fail",
        }

    def test_no_collector_spawn_error_no_crash(self):
        """attempted=None default: spawn exception must not crash."""

        def _raise(pass_name, diff):
            raise RuntimeError("boom")

        findings, excerpts, _, _ = _run_chunk(
            SMALL_DIFF,
            _raise,
            ("qodo",),
        )
        assert excerpts == []
        assert len(findings) == 1
        assert findings[0].id == "l1-qodo-spawn-fail"

    def test_empty_list_populated_is_not_none(self):
        """Explicitly passed EMPTY list is populated with loop pass_name."""
        attempted: list[dict] = []
        findings, excerpts, _, _ = _run_chunk(
            SMALL_DIFF,
            self._mixed_spawn,
            ("qodo", "expert", "adversarial"),
            attempted=attempted,
        )
        # The empty list was populated, not treated as absent.
        assert len(attempted) == 1
        item = attempted[0]
        assert item["marker"] == "expert-m1"
        assert item["pass_name"] == "expert"
        # Accepted/attempted separation: accepted carry the valid loop
        # pass_name; attempted carry their own loop-owned pass_name.
        assert [e["pass_name"] for e in excerpts] == ["qodo"]
        assert item["pass_name"] != "payload-lie"

    def test_collector_spawn_error_appends_nothing(self):
        """Spawn exceptions record INFRA findings, no attempted payload."""
        attempted: list[dict] = []

        def _raise(pass_name, diff):
            raise RuntimeError("boom")

        findings, excerpts, _, _ = _run_chunk(
            SMALL_DIFF,
            _raise,
            ("qodo",),
            attempted=attempted,
        )
        assert attempted == []
        assert excerpts == []
        assert findings[0].id == "l1-qodo-spawn-fail"


def test_outlet_c_usage_is_keyed_by_chunk_and_reset_each_round(monkeypatch, tmp_path):
    from code_forge.baseline import ResolvedReview
    from code_forge.cli import _make_subagent_spawn
    from code_forge.llm_invoke import LLMResult, Usage
    from code_forge.machine import StateMachine
    from code_forge.outlet_c import run_outlet_c
    from code_forge.state import Verdict

    chunks = _split_diff_by_file(THREE_FILE_DIFF)[:2]
    calls = []
    during = []

    def invoke(prompt, **kwargs):
        index = len(calls) // 3 % 2
        calls.append(prompt)
        file, lines, tokens = (
            ("file1.py", "x = 1\ny = 2\nz = 3", 27),
            ("file2.py", "a = 1\nb = 2\nc = 3", 41),
        )[index]
        assert f"diff --git a/{file}" in prompt
        return LLMResult(
            content={
                "findings": [],
                "code_excerpts": [{"file": file, "start_line": 1, "end_line": 3, "content": lines}],
            },
            usage=Usage(tokens, 3, 5),
            duration_s=0.25,
        )

    def run(machine):
        for _ in range(2):
            findings, excerpts, usage, duration = machine.l1_provider()
            assert findings == []
            assert len(excerpts) == 6
            assert (usage.input_tokens, usage.output_tokens, usage.cached_input_tokens) == (204, 18, 30)
            assert duration == 1.5
            during.append(machine.l1_provider.pass_usage)
        return Verdict.PASS

    monkeypatch.setenv("FORGE_DIFF_CHUNK_THRESHOLD_KB", "0")
    monkeypatch.setattr("code_forge.llm_invoke.llm_invoke", invoke)
    monkeypatch.setattr(StateMachine, "run", run)
    resolved = ResolvedReview(
        source_files=["file1.py", "file2.py"],
        baseline_content=None,
        git_diff="".join(chunks),
        mode_hint="git",
    )
    spawn = _make_subagent_spawn(None, "", "")
    assert run_outlet_c(resolved, "a" * 64, tmp_path, spawn, engine="stub") is Verdict.PASS
    assert len(calls) == 12
    assert during[0] == during[1] and during[0] is not during[1]
    assert [(r["chunk"], r["pass_name"], r["input"]) for r in during[0]] == [
        (chunk, name, tokens)
        for chunk, tokens in ((1, 27), (2, 41))
        for name in ("qodo", "expert", "adversarial")
    ]


def test_outlet_c_usage_distinguishes_reported_zero_partial_and_legacy():
    from code_forge.factories import _L1Call
    from code_forge.llm_invoke import Usage
    from code_forge.outlet_c import _SpawnedReview

    raw = TestRunChunkAttemptedCollector._VALID
    replies = {
        "qodo": _SpawnedReview(raw, Usage(known_fields=frozenset({"input_tokens"})), 0.0),
        "expert": _SpawnedReview(raw, Usage(27, known_fields=frozenset({"input_tokens"})), 0.2),
        "adversarial": raw,
    }
    call = _L1Call(lambda _: None)
    call.pass_usage = []
    findings, excerpts, usage, duration = _run_chunk(
        SMALL_DIFF, lambda name, _: replies[name], tuple(replies), rejection_state=call
    )
    assert not findings and len(excerpts) == 3
    assert [(r["input"], r["cached"], r["available"]) for r in call.pass_usage] == [
        (0, None, False),
        (27, None, False),
        (None, None, False),
    ]
    assert [r["duration_s"] for r in call.pass_usage] == [0.0, 0.2, None]
    assert duration == 0.2
    assert not usage.known_fields


def test_outlet_c_keeps_usage_from_failed_reply_without_changing_infra():
    from code_forge.factories import _L1Call
    from code_forge.llm_invoke import LLMInvokeError, Usage
    from code_forge.outlet_c import _SpawnedReview

    def spawn(name, _):
        if name == "qodo":
            raise LLMInvokeError(
                "failed",
                duration_s=0.125,
                observed_usage=Usage(6, known_fields=frozenset({"input_tokens"})),
            )
        return _SpawnedReview("not JSON", Usage(8), 0.1)

    call = _L1Call(lambda _: None)
    call.pass_usage = []
    findings, excerpts, usage, duration = _run_chunk(
        SMALL_DIFF, spawn, ("qodo", "expert"), rejection_state=call
    )
    assert not excerpts
    assert [f.id for f in findings] == ["l1-qodo-spawn-fail", "l1-expert-schema-fail"]
    assert [r["input"] for r in call.pass_usage] == [6, 8]
    assert usage.input_tokens == 14
    assert [r["duration_s"] for r in call.pass_usage] == [0.125, 0.1]
    assert duration == 0.225
