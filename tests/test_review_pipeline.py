# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: F811 - imported pytest fixture is intentionally shared by name
"""Native grouped L1 -> protected early raw verdict -> ordinary adjudicator."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
import re
import threading
import time

import pytest

from code_forge import factories, llm_invoke as invoke
from code_forge.baseline import ResolvedReview
from code_forge.falsify_real import RealFalsifier
from code_forge.review_send_admission import (
    ReviewProtection,
    ReviewSendLimits,
    capture_admission,
    review_send_admission,
)
from tests.test_grouped_api_concurrency import _c_file_diff
from tests.test_review_send_admission import server, wait_for  # noqa: F401
from tests.test_runtime_machine import _make_sm

VERDICT = {"verdict": "DISMISSED", "reasoning": "fixed fixture verdict"}


def _limits(*, early=True, sends=16, review_sends=12, spec=3, review_bytes=800_000):
    return ReviewSendLimits(
        max_inflight=6,
        max_sends=sends,
        max_output_tokens=128 * sends,
        max_request_bytes=1_000_000,
        deadline_s=20,
        max_speculative_sends=spec if early else 0,
        review_protection=ReviewProtection(review_sends, 128 * review_sends, review_bytes),
        speculative_pipeline=early,
    )


def _workspace(root, backend, *, duplicate=False, max_attempts=1):
    root.mkdir(exist_ok=True)
    files = ["alpha.c", "beta.c", "gamma.c", "delta.c"]
    if duplicate:
        files[1] = files[0]
    lines = {f: (f"int {f.split('.')[0]}(int x) {{", "    return x + 1; }") for f in files}
    diffs = {f: _c_file_diff(f, *lines[f]) for f in lines}
    for f, ls in lines.items():
        (root / f).write_text("\n".join(ls) + "\n")
    specs = [
        {
            "name": f"g{i}",
            "resolved": ResolvedReview([Path(f)], None, diffs[f], "git"),
            "post_image": "\n".join(lines[f]),
            "split_context": f"pipeline-fixture:g{i}",
        }
        for i, f in enumerate(files)
    ]
    sm = _make_sm(root, git_diff="".join(diffs.values()))
    sm.l1_provider = factories.build_grouped_l1_provider(
        "auto", specs, backend=backend, max_attempts=max_attempts, initial_delay_s=0
    )
    sm.falsifier = RealFalsifier(backend=backend, diff_text="".join(diffs.values()))
    return sm, files, lines


def _is_falsify(prompt):
    return prompt.startswith("You are a code review verifier.")


def _group(prompt):
    return int(re.search(r"pipeline-fixture:g([0-3])", prompt).group(1))


def _response(prompt, files, lines, *, tail_clean=False, dense=False):
    i = _group(prompt)
    f = files[i]
    findings = []
    if "structural code reviewer" in prompt and not (tail_clean and i == 3):
        findings = [
            {
                "file": f,
                "line": 2,
                "severity": "P2",
                "description": "synthetic fixture",
                "excerpt": lines[f][1],
            }
        ]
    if dense and findings:
        findings.append(
            {
                "file": f,
                "line": 1,
                "severity": "P2",
                "description": "second synthetic fixture",
                "excerpt": lines[f][0],
            }
        )
    return {
        "findings": findings,
        "code_excerpts": [{"file": f, "start_line": 1, "end_line": 2, "content": "\n".join(lines[f])}],
    }


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("mode", ["dismissed", "confirmed", "protocol"])
def test_native_pipeline_finishes_prefix_while_last_group_is_live_and_preserves_order(
    server,
    tmp_path,
    duplicate,
    mode,  # noqa: F811
):  # noqa: F811
    def arm(early):
        first_f = threading.Event()
        tail_returned = threading.Event()
        early_at_wire = []

        def respond(prompt, _):
            if _is_falsify(prompt):
                early_at_wire.append(not tail_returned.is_set())
                first_f.set()
                if mode == "confirmed":
                    return 200, {"verdict": "CONFIRMED", "reasoning": "fixture control flow"}
                if mode == "protocol" and "File: alpha.c" in prompt:
                    return 200, {"verdict": "FIXED", "reasoning": "invalid verdict fixture"}
                return 200, VERDICT
            if _group(prompt) == 3:
                if early:
                    assert first_f.wait(5), "no early request before tail release"
                tail_returned.set()
            return 200, _response(prompt, files, lines)

        with server(respond) as (be, wire), review_send_admission(_limits(early=early)) as ctl:
            sm, files, lines = _workspace(tmp_path / str(early), be, duplicate=duplicate)
            findings, excerpts = sm._run_l1_phase()
            snap = ctl.snapshot()
            assert snap["entered_by_lane"] == {"review": 12, "falsify": 3 if duplicate else 4}
            assert snap["active"] == 0 and snap["reserved"] == snap["settled"] == len(wire)
            assert snap["peak_active"] <= 6
            assert 1 <= snap["speculative_reserved"] <= 3 if early else snap["speculative_reserved"] == 0
            assert any(early_at_wire) is early
            assert snap["speculative_entered"] <= snap["speculative_reserved"]
            assert (snap["speculative_entered"] > 0) is early
            return (
                Counter(wire),
                [asdict(f) for f in findings],
                excerpts,
                sm._state.infra_errors,
                [f.id for f in sm._falsify_protocol_findings],
                [f.id for f in sm._falsify_failed_findings],
                (sm._round_input_tokens, sm._round_output_tokens, sm._round_cached_tokens),
            )

    assert arm(False) == arm(True)


def test_protection_defers_untouched_candidate_without_replay(server, tmp_path):  # noqa: F811
    def respond(prompt, _):
        if _is_falsify(prompt):
            return 200, VERDICT
        if _group(prompt) == 3:
            wait_for(lambda: ctl.snapshot()["deferred_before_reservation"] > 0)
        return 200, _response(prompt, files, lines)

    with server(respond) as (be, wire), review_send_admission(_limits(review_bytes=999_999)) as ctl:
        sm, files, lines = _workspace(tmp_path, be)
        findings, _ = sm._run_l1_phase()
        assert len(findings) == 4
        snap = ctl.snapshot()
        assert snap["entered_by_lane"] == {"review": 12, "falsify": 4}
        assert snap["speculative_reserved"] == 0
        assert snap["deferred_before_reservation"] >= 1
        assert all(not _is_falsify(x[0]) for x in wire[:12])


def test_early_retry_waits_for_barrier_without_replaying_logical_call(server, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(invoke, "_retry_delay_s", lambda *_: 0)
    first = threading.Event()
    f_calls = []

    def respond(prompt, _):
        if _is_falsify(prompt):
            f_calls.append(prompt)
            if len(f_calls) == 1:
                first.set()
                return 503, {"error": "retry fixture"}
            return 200, VERDICT
        if _group(prompt) == 3:
            assert first.wait(5)
            wait_for(lambda: ctl.snapshot()["waiting_by_lane"]["falsify"] > 0)
        return 200, _response(prompt, files, lines)

    with server(respond) as (be, wire), review_send_admission(_limits(sends=17, spec=1)) as ctl:
        sm, files, lines = _workspace(tmp_path, be)
        findings, _ = sm._run_l1_phase()
        assert len(findings) == 4
        snap = ctl.snapshot()
        assert snap["speculative_reserved"] == 1
        assert snap["entered_by_lane"] == {"review": 12, "falsify": 5}
        assert snap["reserved"] == snap["settled"] == len(wire) == 17
        assert sorted(Counter(f_calls).values()) == [1, 1, 1, 2]


def test_review_retry_consumes_its_protected_partition_after_early_sends(server, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(invoke, "_retry_delay_s", lambda *_: 0)
    first = threading.Event()
    qodo_retries = []

    def respond(prompt, _):
        if _is_falsify(prompt):
            first.set()
            return 200, VERDICT
        if _group(prompt) == 3:
            assert first.wait(5)
            if "structural code reviewer" in prompt:
                qodo_retries.append(prompt)
                if len(qodo_retries) == 1:
                    return 503, {"error": "retry fixture"}
        return 200, _response(prompt, files, lines, tail_clean=True)

    with server(respond) as (be, wire), review_send_admission(_limits(sends=16, review_sends=13)) as ctl:
        sm, files, lines = _workspace(tmp_path, be, max_attempts=2)
        findings, _ = sm._run_l1_phase()
        assert len(findings) == 3
        snap = ctl.snapshot()
        assert snap["entered_by_lane"] == {"review": 13, "falsify": 3}
        assert 1 <= snap["speculative_reserved"] <= 3
        assert snap["reserved"] == snap["settled"] == len(wire) == 16
        assert len(qodo_retries) == 2 and qodo_retries[0] == qodo_retries[1]


@pytest.mark.parametrize("out_of_order", [False, True])
def test_fatal_group_never_publishes_early_verdict_or_dispatches_after_observation(
    server,
    tmp_path,
    monkeypatch,
    out_of_order,  # noqa: F811
):  # noqa: F811
    first = threading.Event()
    fatal_seen = threading.Event()
    fatal = RuntimeError("fixture fatal acquisition")
    native = factories.build_l1_provider

    def wrap(*args, **kwargs):
        result = native(*args, **kwargs)
        if kwargs.get("split_context") == "pipeline-fixture:g3":
            body = result._body

            def fail(call):
                body(call)
                raise fatal

            result._body = fail
        return result

    monkeypatch.setattr(factories, "build_l1_provider", wrap)

    def respond(prompt, _):
        if _is_falsify(prompt):
            first.set()
            return 200, VERDICT
        i = _group(prompt)
        if out_of_order and i == 2:
            assert fatal_seen.wait(5)
        if not out_of_order and i == 3:
            assert first.wait(5)
        return 200, _response(prompt, files, lines)

    with server(respond) as (be, wire), review_send_admission(_limits()) as ctl:
        native_abort = ctl.abort_speculation

        def abort():
            native_abort()
            fatal_seen.set()

        monkeypatch.setattr(ctl, "abort_speculation", abort)
        sm, files, lines = _workspace(tmp_path, be)
        with pytest.raises(RuntimeError) as exc:
            sm._run_l1_phase()
        assert exc.value is fatal and fatal_seen.is_set()
        wait_for(
            lambda: ctl.snapshot()["active"] == 0 and not any(ctl.snapshot()["waiting_by_lane"].values())
        )
        snap = ctl.snapshot()
        assert snap["cancelled"] and snap["speculation_aborted"]
        assert snap["post_cancel_entries"] == snap["post_speculation_abort_entries"] == 0
        assert snap["entered_by_lane"]["review"] == 12
        assert snap["reserved"] == snap["settled"]
        if out_of_order:
            assert snap["entered_by_lane"]["falsify"] == 0
        else:
            assert 1 <= snap["entered_by_lane"]["falsify"] <= 3
        assert not sm._state.findings
        assert not sm._falsify_failed_findings and not sm._falsify_protocol_findings


def test_speculation_requires_explicit_protection_and_initial_floor(server, tmp_path):  # noqa: F811
    with pytest.raises(ValueError, match="require explicit review protection"):
        ReviewSendLimits(6, 16, 2048, 1_000_000, 20, max_speculative_sends=1, speculative_pipeline=True)
    with (
        server(lambda *_: (200, {"findings": [], "code_excerpts": []})) as (be, wire),
        review_send_admission(_limits(review_sends=11)) as ctl,
    ):
        sm, _, _ = _workspace(tmp_path, be)
        with pytest.raises(ValueError, match="cannot cover initial grouped passes"):
            sm._run_l1_phase()
        assert not wire and ctl.snapshot()["reserved"] == 0


def test_dense_prefix_refills_spare_slots_before_tail_completes(server, tmp_path):  # noqa: F811
    f_calls = []

    def respond(prompt, _):
        if _is_falsify(prompt):
            f_calls.append(prompt)
            return 200, VERDICT
        if _group(prompt) == 3:
            wait_for(lambda: len(f_calls) >= 6)
        return 200, _response(prompt, files, lines, dense=True)

    with server(respond) as (be, wire), review_send_admission(_limits(sends=20, spec=6)) as ctl:
        sm, files, lines = _workspace(tmp_path, be)
        findings, _ = sm._run_l1_phase()
        assert len(findings) == 8
        snap = ctl.snapshot()
        assert snap["speculative_reserved"] == snap["speculative_entered"] == 6
        assert snap["entered_by_lane"] == {"review": 12, "falsify": 8}
        assert snap["peak_active"] <= 6
        assert snap["reserved"] == snap["settled"] == len(wire) == 20
        assert len(set(f_calls)) == 8


def test_changed_falsifier_binding_fails_closed_without_replaying_raw_request(server, tmp_path):  # noqa: F811
    first = threading.Event()

    def respond(prompt, _):
        if _is_falsify(prompt):
            first.set()
            return 200, VERDICT
        if _group(prompt) == 3:
            assert first.wait(5)
            sm.falsifier._diff_text = "changed after speculative request"
        return 200, _response(prompt, files, lines)

    with server(respond) as (be, wire), review_send_admission(_limits()) as ctl:
        sm, files, lines = _workspace(tmp_path, be)
        with pytest.raises(RuntimeError, match="configuration changed"):
            sm._run_l1_phase()
        wait_for(lambda: ctl.snapshot()["active"] == 0)
        assert 1 <= ctl.snapshot()["entered_by_lane"]["falsify"] <= 3
        assert ctl.snapshot()["post_cancel_entries"] == 0
        assert ctl.snapshot()["speculation_aborted"]
        assert ctl.snapshot()["post_speculation_abort_entries"] == 0
        assert not sm._state.findings
        assert not sm._falsify_failed_findings and not sm._falsify_protocol_findings


@pytest.mark.parametrize("spec", [1, 3])
def test_deferred_prefix_keeps_first_post_barrier_budget(server, tmp_path, monkeypatch, spec):  # noqa: F811
    monkeypatch.setenv("FORGE_FALSIFY_WORKERS", "1")

    def arm(early):
        f_calls = []

        def respond(prompt, _):
            if _is_falsify(prompt):
                f_calls.append(prompt)
                return 200, VERDICT
            if early and _group(prompt) == 3:
                wait_for(lambda: ctl.snapshot()["deferred_before_reservation"] > 0)
            return 200, _response(prompt, files, lines)

        with (
            server(respond) as (be, wire),
            review_send_admission(
                _limits(early=early, sends=13, spec=spec, review_bytes=999_999)
            ) as ctl,
        ):
            sm, files, lines = _workspace(tmp_path / str(early), be)
            findings, excerpts = sm._run_l1_phase()
            snap = ctl.snapshot()
            assert snap["entered_by_lane"] == {"review": 12, "falsify": 1}
            assert snap["reserved"] == snap["settled"] == len(wire) == 13
            assert snap["speculative_reserved"] == 0
            assert len(f_calls) == 1 and "File: alpha.c\n" in f_calls[0]
            if early:
                assert snap["deferred_before_reservation"] > 0
            return (
                Counter(wire),
                [asdict(f) for f in findings],
                excerpts,
                sm._state.infra_errors,
                [f.id for f in sm._falsify_failed_findings],
            )

    assert arm(False) == arm(True)


def test_unreserved_early_attempt_crossing_barrier_is_deferred(server, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FORGE_FALSIFY_WORKERS", "1")
    attempted = threading.Event()
    barrier = threading.Event()
    f_calls = []

    def respond(prompt, _):
        if _is_falsify(prompt):
            f_calls.append(prompt)
            return 200, VERDICT
        if _group(prompt) == 3:
            assert attempted.wait(5)
        return 200, _response(prompt, files, lines)

    with server(respond) as (be, wire), review_send_admission(_limits(sends=13, spec=1)) as ctl:
        reserve = ctl.reserve
        finish = ctl.finish_review

        def slow_initial_reserve(lane, request, deadline, gate, task=None):
            if lane == "falsify" and task is not None and task.reserved == 0:
                attempted.set()
                assert barrier.wait(5)
            return reserve(lane, request, deadline, gate, task)

        def open_barrier():
            finish()
            barrier.set()

        monkeypatch.setattr(ctl, "reserve", slow_initial_reserve)
        monkeypatch.setattr(ctl, "finish_review", open_barrier)
        sm, files, lines = _workspace(tmp_path, be)
        findings, _ = sm._run_l1_phase()
        snap = ctl.snapshot()
        assert attempted.is_set() and barrier.is_set()
        assert snap["deferred_before_reservation"] == 1
        assert snap["speculative_reserved"] == 0
        assert snap["reserved"] == snap["settled"] == len(wire) == 13
        assert len(f_calls) == 1 and "File: alpha.c\n" in f_calls[0]
        assert findings[0].disposition.value == "DISMISSED"


def test_early_retry_can_expire_waiting_for_barrier_without_deadline_reset(
    server, tmp_path, monkeypatch
):  # noqa: F811
    monkeypatch.setenv("FORGE_FALSIFY_WORKERS", "1")
    monkeypatch.setattr(invoke, "_retry_delay_s", lambda *_: 0)

    def arm(early):
        first = threading.Event()
        tail_returned = threading.Event()
        f_calls = []

        def respond(prompt, _):
            if _is_falsify(prompt):
                f_calls.append(prompt)
                if len(f_calls) == 1:
                    first.set()
                    return 503, {"error": "retry fixture"}
                assert tail_returned.is_set()
                return 200, VERDICT
            group = _group(prompt)
            if group == 3 and "structural code reviewer" in prompt:
                if early:
                    assert first.wait(5)
                    wait_for(lambda: ctl.snapshot()["waiting_by_lane"]["falsify"] > 0)
                    # The actual retry leaves the admission wait at its own
                    # deadline, while the tail expressly remains unfinished.
                    wait_for(lambda: ctl.snapshot()["waiting_by_lane"]["falsify"] == 0)
                    assert len(f_calls) == 1
                else:
                    assert not first.wait(1.1)
                tail_returned.set()
            response = _response(prompt, files, lines)
            if group:
                response["findings"] = []
            return 200, response

        with (
            server(respond) as (be, wire),
            review_send_admission(_limits(early=early, sends=14, spec=1)) as ctl,
        ):
            sm, files, lines = _workspace(tmp_path / str(early), be)
            sm.falsifier = RealFalsifier(
                backend=be,
                diff_text=sm.falsifier._diff_text,
                falsify_timeout_s=1,
            )
            findings, _ = sm._run_l1_phase()
            entered_before_cancel = ctl.snapshot()["entered"]
            ctl.cancel()
            snap = ctl.snapshot()
            assert len(findings) == 1 and tail_returned.is_set()
            assert snap["entered_by_lane"] == {"review": 12, "falsify": 1 if early else 2}
            assert snap["reserved"] == snap["settled"] == len(wire)
            assert snap["entered"] == entered_before_cancel
            assert snap["post_cancel_entries"] == 0
            if early:
                assert len(f_calls) == 1
                assert findings[0].disposition.value == "UNCERTAIN"
                assert "timed out" in findings[0].error
                assert sm._falsify_failed_findings == findings
                assert any("timed out" in x for x in sm._state.infra_errors)
            else:
                assert len(f_calls) == 2 and f_calls[0] == f_calls[1]
                assert findings[0].disposition.value == "DISMISSED"
                assert not sm._falsify_failed_findings and not sm._state.infra_errors
            return f_calls[0]

    assert arm(False) == arm(True)


@pytest.mark.parametrize("stage", ["reserve", "before_open"])
def test_unreserved_early_deadline_returns_to_ordered_barrier_queue(
    server, tmp_path, monkeypatch, stage
):  # noqa: F811
    monkeypatch.setenv("FORGE_FALSIFY_WORKERS", "1")
    original_open = invoke._open_url

    def arm(early):
        attempted = threading.Event()
        barrier = threading.Event()
        expired = threading.Event()
        f_calls = []

        def respond(prompt, _):
            if _is_falsify(prompt):
                f_calls.append(prompt)
                return 200, VERDICT
            if early and _group(prompt) == 3:
                assert attempted.wait(5)
            return 200, _response(prompt, files, lines)

        with (
            server(respond) as (be, wire),
            review_send_admission(_limits(early=early, sends=13, spec=1)) as ctl,
        ):
            reserve = ctl.reserve
            finish = ctl.finish_review

            def cross_deadline(deadline, task):
                attempted.set()
                assert barrier.wait(5)
                # Expire the real invocation deadline, not the round deadline.
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining + 0.025)
                assert deadline < time.monotonic() < ctl.deadline
                assert task.reserved == 0 and not f_calls
                snap = ctl.snapshot()
                assert snap["reserved_by_lane"]["falsify"] == 0
                assert snap["entered_by_lane"]["falsify"] == 0
                expired.set()

            def slow_reserve(lane, request, deadline, gate, task=None):
                if early and stage == "reserve" and task is not None and task.reserved == 0:
                    cross_deadline(deadline, task)
                return reserve(lane, request, deadline, gate, task)

            def slow_open(request, timeout_s):
                binding = capture_admission()
                if (
                    early
                    and stage == "before_open"
                    and binding.task is not None
                    and binding.task.reserved == 0
                ):
                    cross_deadline(invoke._INVOKE_SHARED_DEADLINE.get(), binding.task)
                return original_open(request, timeout_s)

            def open_barrier():
                finish()
                barrier.set()

            with monkeypatch.context() as mp:
                mp.setattr(ctl, "reserve", slow_reserve)
                mp.setattr(ctl, "finish_review", open_barrier)
                mp.setattr(invoke, "_open_url", slow_open)
                sm, files, lines = _workspace(tmp_path / str(early), be)
                sm.falsifier = RealFalsifier(
                    backend=be, diff_text=sm.falsifier._diff_text, falsify_timeout_s=1
                )
                findings, excerpts = sm._run_l1_phase()
            snap = ctl.snapshot()
            assert expired.is_set() is early
            assert snap["speculative_reserved"] == snap["speculative_entered"] == 0
            assert snap["entered_by_lane"] == {"review": 12, "falsify": 1}
            assert snap["reserved"] == snap["settled"] == len(wire) == 13
            assert len(f_calls) == 1 and "File: alpha.c\n" in f_calls[0]
            assert findings[0].disposition.value == "DISMISSED"
            assert findings[0].error is None
            if early:
                assert snap["deferred_before_reservation"] == 1
            else:
                assert snap["deferred_before_reservation"] == 0
            return (
                Counter(wire),
                [asdict(f) for f in findings],
                excerpts,
                sm._state.infra_errors,
                [f.id for f in sm._falsify_failed_findings],
            )

    assert arm(False) == arm(True)


def test_zero_reservation_deadline_is_not_replayed_after_round_expiry(server, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FORGE_FALSIFY_WORKERS", "1")
    original_open = invoke._open_url
    original_falsify = RealFalsifier.falsify
    calls = []

    def respond(prompt, _):
        assert not _is_falsify(prompt), "an expired round must not send falsification"
        group = _group(prompt)
        if group == 3 and "structural code reviewer" in prompt:
            wait_for(lambda: ctl.snapshot()["deferred_before_reservation"] == 1)
        response = _response(prompt, files, lines)
        if group:
            response["findings"] = []
        return 200, response

    def expire_local_before_open(request, timeout_s):
        binding = capture_admission()
        if binding.task is not None:
            remaining = invoke._INVOKE_SHARED_DEADLINE.get() - time.monotonic()
            if remaining > 0:
                time.sleep(remaining + 0.025)
            assert time.monotonic() < ctl.deadline and binding.task.reserved == 0
        return original_open(request, timeout_s)

    def track_falsify(self, *args, **kwargs):
        calls.append(capture_admission().task is not None)
        return original_falsify(self, *args, **kwargs)

    with server(respond) as (be, wire), review_send_admission(_limits(sends=13, spec=1)) as ctl:
        finish = ctl.finish_review

        def expire_round_at_barrier():
            finish()
            # Deterministically cross the round deadline after the genuine
            # local timeout has been classified, just before re-enqueue.
            ctl.deadline = time.monotonic() - 1

        monkeypatch.setattr(ctl, "finish_review", expire_round_at_barrier)
        monkeypatch.setattr(invoke, "_open_url", expire_local_before_open)
        monkeypatch.setattr(RealFalsifier, "falsify", track_falsify)
        sm, files, lines = _workspace(tmp_path, be)
        sm.falsifier = RealFalsifier(backend=be, diff_text=sm.falsifier._diff_text, falsify_timeout_s=1)
        findings, _ = sm._run_l1_phase()
        assert calls == [True]
        assert len(findings) == 1 and findings[0].disposition.value == "UNCERTAIN"
        assert "timed out" in findings[0].error
        assert sm._falsify_failed_findings == findings
        snap = ctl.snapshot()
        assert snap["deferred_before_reservation"] == 1
        assert snap["entered_by_lane"] == {"review": 12, "falsify": 0}
        assert snap["reserved"] == snap["settled"] == len(wire) == 12


def test_native_group_wrapper_without_plain_prefix_identity_keeps_barrier(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline

    f_calls = []

    def respond(prompt, _):
        if _is_falsify(prompt):
            f_calls.append(prompt)
            return 200, VERDICT
        return 200, _response(prompt, files, lines)

    with server(respond) as (be, wire), review_send_admission(_limits()) as ctl:
        sm, files, lines = _workspace(tmp_path, be)
        provider = sm.l1_provider
        original = provider._body
        assert make_pipeline(provider, sm.falsifier, 1, None) is not None

        def wrapper(call):
            return original(call)

        provider._body = wrapper
        assert provider._ordered_group_backend is be
        assert provider.ordered_group_backend is be
        assert make_pipeline(provider, sm.falsifier, 1, None) is None
        findings, _ = sm._run_l1_phase()
        snap = ctl.snapshot()
        assert len(findings) == len(f_calls) == 4
        assert snap["speculative_reserved"] == 0
        assert snap["entered_by_lane"] == {"review": 12, "falsify": 4}
        assert snap["reserved"] == snap["settled"] == len(wire)
        assert all(not _is_falsify(r[0]) for r in wire[:12])


def test_explicit_context_falsifier_cannot_inherit_plain_prefix_admission(server, tmp_path, monkeypatch):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        # A future explicit local-context extension must not be reconstructed
        # as an ordinary raw falsifier while its context is non-empty.
        monkeypatch.setattr(sm.falsifier, "_local_fixture_context", object(), raising=False)
        assert make_pipeline(sm.l1_provider, sm.falsifier, 1, None) is None
        with pytest.raises(RuntimeError, match="configuration changed"):
            pipeline._check_configuration()
        assert not wire


def test_daily_falsification_does_not_speculate(server, tmp_path, monkeypatch):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        for field, value in (("_strict_single_reply", True), ("_patch_boundaries", {"a": "part"})):
            with monkeypatch.context() as scoped:
                scoped.setattr(sm.falsifier, field, value, raising=False)
                assert make_pipeline(sm.l1_provider, sm.falsifier, 1, None) is None
                with pytest.raises(RuntimeError, match="configuration changed"):
                    pipeline._check_configuration()
        assert not wire


def _finding(key="blocked", *, source="L1"):
    from code_forge.disposition import Disposition
    from code_forge.state import StateFinding

    return StateFinding(
        id=f"l1-qodo-{key}",
        fingerprint=key,
        source=source,
        disposition=Disposition.UNCERTAIN,
        file="alpha.c",
        line_range=[2, 2],
        description=f"synthetic {key}",
        excerpt="    return x + 1; }",
    )


def test_backend_params_headers_and_provider_body_changes_fail_closed(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        backend = replace(be, params={"gateway": "one"}, headers={"X-Fixture": "one"})
        sm, _, _ = _workspace(tmp_path, backend)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        pipeline.start_groups(1)
        pipeline._check_configuration()
        sm.falsifier._backend.params["gateway"] = "two"
        with pytest.raises(RuntimeError, match="configuration changed"):
            pipeline._check_configuration()
        sm.falsifier._backend.params["gateway"] = "one"
        sm.falsifier._backend.headers["X-Fixture"] = "two"
        with pytest.raises(RuntimeError, match="configuration changed"):
            pipeline._check_configuration()
        sm.falsifier._backend.headers["X-Fixture"] = "one"
        provider = sm.l1_provider
        original = provider._body

        def wrapper(call):
            return original(call)

        provider._body = wrapper
        with pytest.raises(RuntimeError, match="provider body changed"):
            pipeline._check_configuration()
        with pytest.raises(RuntimeError, match="provider body changed"):
            pipeline.prepare([], context_blocked_ids=frozenset())
        with pytest.raises(RuntimeError, match="provider body changed"):
            pipeline.fold_group(1, [])
        assert not wire
        pipeline.close(aborted=True)


def test_pipeline_context_blocked_candidates_are_not_submitted_or_replayed(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        blocked = _finding("blocked")
        pipeline.start_groups(1)
        pipeline.fold_group(1, [blocked], context_blocked_ids={blocked.id})
        assert not pipeline._jobs
        assert pipeline.prepare([blocked], context_blocked_ids={blocked.id}) is False
        assert not pipeline._jobs and not wire
        pipeline.close(aborted=False)


def _configuration_less_falsifier(**overrides):
    from types import SimpleNamespace

    from code_forge.backend import BackendConfig

    observer = lambda observation: observation  # noqa: E731
    values = dict(
        _backend=BackendConfig(
            name="fixture",
            type="api",
            model="fixture",
            format="openai",
            base_url="http://127.0.0.1:1",
            stream=False,
            max_tokens=64,
            params={"gateway": "one"},
            headers={"X-Fixture": "one"},
        ),
        _diff_text="one",
        _context_rows=[{"source": "a"}],
        _falsify_timeout_s=3,
        _falsify_idle_timeout_s=4,
        _observer=observer,
        _local_fixture_context=None,
        _strict_single_reply=True,
        _patch_boundaries={"control.ts": "review scope"},
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_configuration_less_falsifier_snapshot_tracks_all_fields():
    from code_forge.review_pipeline import SpeculativePipeline

    fake = _configuration_less_falsifier()
    before = SpeculativePipeline._configuration(fake)
    mutations = {
        "_backend": replace(fake._backend, model="other"),
        "_diff_text": "two",
        "_context_rows": [{"source": "b"}],
        "_falsify_timeout_s": 5,
        "_falsify_idle_timeout_s": 6,
        "_observer": lambda observation: observation,
        "_strict_single_reply": False,
        "_patch_boundaries": {"control.ts": "other"},
    }
    for name, value in mutations.items():
        original = getattr(fake, name)
        setattr(fake, name, value)
        assert SpeculativePipeline._configuration(fake) != before, name
        setattr(fake, name, original)

    fake2 = _configuration_less_falsifier(
        _local_fixture_context=object(),
        _strict_single_reply=False,
        _patch_boundaries=None,
    )
    before2 = SpeculativePipeline._configuration(fake2)
    fake2._local_fixture_context = object()
    assert SpeculativePipeline._configuration(fake2) != before2
    clone2 = SpeculativePipeline._clone_falsifier(fake2)
    assert clone2.configuration()["local_fixture_context"] is fake2._local_fixture_context

    clone = SpeculativePipeline._clone_falsifier(fake)
    conf = clone.configuration()
    assert conf["diff_text"] == "one"
    assert conf["falsify_timeout_s"] == 3
    assert conf["falsify_idle_timeout_s"] == 4
    assert conf["context_rows"] == ({"source": "a"},)
    assert conf["observer"] is fake._observer
    assert conf["local_fixture_context"] is None
    assert conf["strict_single_reply"] is True
    assert conf["patch_boundaries"] == {"control.ts": "review scope"}
    assert conf["backend"] is not fake._backend
    assert conf["backend"].params == {"gateway": "one"}
    assert conf["backend"].headers == {"X-Fixture": "one"}
    assert clone._context_rows is not fake._context_rows
    assert clone._patch_boundaries is not fake._patch_boundaries
    fake._context_rows[0]["source"] = "changed"
    fake._patch_boundaries["control.ts"] = "changed"
    fake._backend.params["gateway"] = "changed"
    fake._backend.headers["X-Fixture"] = "changed"
    assert clone.configuration()["context_rows"] == ({"source": "a"},)
    assert clone.configuration()["patch_boundaries"] == {"control.ts": "review scope"}
    assert clone.configuration()["backend"].params == {"gateway": "one"}
    assert clone.configuration()["backend"].headers == {"X-Fixture": "one"}

    with review_send_admission(_limits()) as ctl:
        pipeline = SpeculativePipeline(ctl, fake, 1, None)
        fake._diff_text = "changed"
        with pytest.raises(RuntimeError, match="configuration changed"):
            pipeline._check_configuration()


def test_pipeline_blocked_before_reservation_is_refused_at_reserve():
    import json
    import urllib.request

    from code_forge.review_pipeline import SpeculativePipeline
    from code_forge.review_send_admission import (
        physical_send_scope,
        reserve_physical_send,
    )

    body = json.dumps({"model": "x", "messages": [], "max_tokens": 1}).encode()

    def request():
        return urllib.request.Request(
            "http://127.0.0.1:1/v1/chat/completions",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

    with review_send_admission(_limits()) as ctl:
        started = threading.Event()
        allow = threading.Event()

        class Falsifier:
            def clone(self):
                return self

            def configuration(self):
                return {
                    "backend": None,
                    "diff_text": "",
                    "context_rows": (),
                    "falsify_timeout_s": 0,
                    "falsify_idle_timeout_s": 0,
                    "observer": None,
                    "local_fixture_context": None,
                    "strict_single_reply": False,
                    "patch_boundaries": {},
                }

            def falsify(self, finding):
                @physical_send_scope
                def send():
                    started.set()
                    assert allow.wait(5)
                    grant = reserve_physical_send(request(), time.monotonic() + 10)
                    grant.close()
                    return "sent"

                return send()

        pipeline = SpeculativePipeline(ctl, Falsifier(), 1, None)
        pipeline.start_groups(1)
        finding = _finding("race")
        pipeline._pending = [finding]
        pipeline._replenish()
        wait_for(started.is_set)
        job = pipeline._jobs[id(finding)]
        pipeline.fold_group(1, [], context_blocked_ids={finding.id})
        allow.set()
        with pytest.raises(RuntimeError, match="context-blocked candidate cannot be sent"):
            job.future.result(timeout=5)
        snap = ctl.snapshot()
        assert snap["reserved"] == 0
        assert snap["entered"] == 0
        pipeline.close(aborted=True)


def test_pipeline_blocked_check_does_not_deadlock_with_controller_lock_order():
    import json
    import urllib.request

    from code_forge.review_pipeline import SpeculativePipeline
    from code_forge.review_send_admission import (
        physical_send_scope,
        reserve_physical_send,
    )

    body = json.dumps({"model": "x", "messages": [], "max_tokens": 1}).encode()

    def request():
        return urllib.request.Request(
            "http://127.0.0.1:1/v1/chat/completions",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

    with review_send_admission(_limits()) as ctl:
        dummy = object()
        with ctl._condition:
            ctl._waiting["falsify"].append(dummy)
        started = threading.Event()
        allow = threading.Event()

        class Falsifier:
            def clone(self):
                return self

            def configuration(self):
                return {
                    "backend": None,
                    "diff_text": "",
                    "context_rows": (),
                    "falsify_timeout_s": 0,
                    "falsify_idle_timeout_s": 0,
                    "observer": None,
                    "local_fixture_context": None,
                    "strict_single_reply": False,
                    "patch_boundaries": {},
                }

            def falsify(self, finding):
                @physical_send_scope
                def send():
                    started.set()
                    assert allow.wait(5)
                    grant = reserve_physical_send(request(), time.monotonic() + 10)
                    grant.close()
                    return "sent"

                return send()

        pipeline = SpeculativePipeline(ctl, Falsifier(), 1, None)
        pipeline.start_groups(1)
        finding = _finding("deadlock")
        pipeline._pending = [finding]
        pipeline._replenish()
        wait_for(started.is_set)
        job = pipeline._jobs[id(finding)]
        job.task.reserved = 1
        allow.set()
        wait_for(lambda: ctl.snapshot()["waiting_by_lane"]["falsify"] == 2)
        pipeline._context_blocked_ids = frozenset({finding.id})

        finished = threading.Event()
        outcome = []

        def coordinator():
            with pipeline._lock:
                with ctl._condition:
                    ctl._waiting["falsify"].remove(dummy)
                    ctl._condition.notify_all()
                time.sleep(0.05)
                ctl.set_review_remaining(3)
            finished.set()

        thread = threading.Thread(target=coordinator, daemon=True)
        thread.start()
        assert finished.wait(5), "blocked check deadlocked with controller lock order"
        thread.join(timeout=5)
        with pytest.raises(RuntimeError, match="context-blocked candidate cannot be sent"):
            job.future.result(timeout=5)
        outcome.append(ctl.snapshot())
        assert outcome[0]["reserved"] == 0
        assert outcome[0]["entered"] == 0
        pipeline.close(aborted=True)


def test_pipeline_blocked_pending_candidate_is_filtered_before_replenish(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 2, None)
        assert pipeline is not None
        first = _finding("first")
        second = _finding("second")
        submitted = []
        pipeline.start_groups(1)
        pipeline._pending = [first, second]
        pipeline._context_blocked_ids = frozenset({second.id})
        pipeline._submit = lambda finding, *, early: submitted.append(finding.id)
        pipeline._replenish()
        assert submitted == [first.id]
        assert not wire
        pipeline.close(aborted=True)


def test_pipeline_worker_refuses_context_blocked_job_before_send(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        blocked = _finding("blocked-worker")
        calls = []
        pipeline._raw_falsifier.falsify = lambda finding: calls.append(finding.id)
        pipeline.start_groups(1)
        pipeline._context_blocked_ids = frozenset({blocked.id})
        job = pipeline._submit(blocked, early=True)
        with pytest.raises(RuntimeError, match="context-blocked candidate cannot be sent"):
            job.future.result(timeout=5)
        assert calls == []
        assert not wire
        pipeline.close(aborted=True)


def test_pipeline_blocked_deferred_attempt_is_not_resent(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline
    from code_forge.review_send_admission import mark_review_speculation_deferred

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        blocked = _finding("blocked")

        def deferred(_finding):
            raise mark_review_speculation_deferred(
                invoke.LLMInvokeError("fixture deferred", retryable=False)
            )

        pipeline._raw_falsifier.falsify = deferred
        pipeline.start_groups(2)
        pipeline.fold_group(1, [blocked])
        job = pipeline._jobs[id(blocked)]
        with pytest.raises(invoke.LLMInvokeError):
            job.future.result(timeout=5)
        assert job.task is not None and job.task.reserved == 0
        assert pipeline.prepare([blocked], context_blocked_ids={blocked.id}) is True
        assert pipeline._jobs[id(blocked)] is job
        assert not wire
        pipeline.close(aborted=False)


def test_pipeline_blocked_candidate_with_reserved_send_fails_closed(server, tmp_path):  # noqa: F811
    from code_forge.disposition import Disposition
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        blocked = _finding("blocked")
        pipeline._raw_falsifier.falsify = lambda _finding: Disposition.DISMISSED
        pipeline.start_groups(2)
        pipeline.fold_group(1, [blocked])
        job = pipeline._jobs[id(blocked)]
        job.future.result(timeout=5)
        assert job.task is not None
        job.task.reserved = 1
        with pytest.raises(RuntimeError, match="context-blocked candidate already reserved"):
            pipeline.prepare([blocked], context_blocked_ids={blocked.id})
        assert not wire
        pipeline.close(aborted=True)


@pytest.mark.parametrize("fatal_type", [MemoryError, KeyboardInterrupt])
def test_early_worker_fatal_exception_fences_speculation(server, tmp_path, monkeypatch, fatal_type):  # noqa: F811
    fatal = fatal_type("fixture worker fatal")
    started = threading.Event()
    original_falsify = RealFalsifier.falsify

    def fatal_falsify(self, finding, *, host_audit=None):
        binding = capture_admission()
        if binding is not None and binding.task is not None:
            started.set()
            raise fatal
        return original_falsify(self, finding, host_audit=host_audit)

    monkeypatch.setattr(RealFalsifier, "falsify", fatal_falsify)

    def respond(prompt, _):
        if _is_falsify(prompt):
            return 200, VERDICT
        if _group(prompt) == 3:
            assert started.wait(5)
            wait_for(lambda: ctl.snapshot()["speculation_aborted"])
        return 200, _response(prompt, files, lines)

    with server(respond) as (be, wire), review_send_admission(_limits()) as ctl:
        sm, files, lines = _workspace(tmp_path, be)
        with pytest.raises(fatal_type) as exc:
            sm._run_l1_phase()
        assert exc.value is fatal
        wait_for(
            lambda: ctl.snapshot()["active"] == 0 and not any(ctl.snapshot()["waiting_by_lane"].values())
        )
        snap = ctl.snapshot()
        assert snap["cancelled"] and snap["speculation_aborted"]
        assert snap["post_cancel_entries"] == snap["post_speculation_abort_entries"] == 0
        assert snap["entered_by_lane"] == {"review": 12, "falsify": 0}
        assert snap["reserved"] == snap["settled"] == len(wire) == 12


def test_pipeline_close_aborted_cancels_controller(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()) as ctl:
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        pipeline.close(aborted=True)
        assert pipeline._closed is True
        assert ctl.snapshot()["cancelled"] is True
        assert not wire


def test_finish_acquisition_and_prepare_are_idempotent(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        pipeline.finish_acquisition()
        pipeline.finish_acquisition()
        assert pipeline.prepare([]) is False
        assert pipeline.prepare([]) is False
        error = RuntimeError("refill fixture")
        pipeline._refill_failure = error
        for _ in range(2):
            with pytest.raises(RuntimeError) as exc:
                pipeline.finish_acquisition()
            assert exc.value is error
        assert not wire
        pipeline.close(aborted=False)


def test_speculative_pipeline_rejects_invalid_worker_counts(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import SpeculativePipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()) as ctl:
        sm, _, _ = _workspace(tmp_path, be)
        for workers in (0, -1, True, 1.5, 10**9):
            with pytest.raises(ValueError, match="positive bounded integer"):
                SpeculativePipeline(ctl, sm.falsifier, workers, sm.l1_provider)
        pipeline = SpeculativePipeline(ctl, sm.falsifier, 1, sm.l1_provider)
        pipeline.close(aborted=True)
        assert not wire


def test_l1_passes_per_group_constant_drives_group_accounting(server, tmp_path):  # noqa: F811
    from code_forge.review_pipeline import L1_PASSES_PER_GROUP, make_pipeline
    from code_forge.state import _PASS_NAMES

    assert L1_PASSES_PER_GROUP == len(_PASS_NAMES) == 3
    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()) as ctl:
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        pipeline.start_groups(2)
        assert ctl._review_remaining == 2 * L1_PASSES_PER_GROUP
        pipeline.close(aborted=True)
        assert not wire


def test_l1_call_ordered_group_capability_properties(server, tmp_path):  # noqa: F811
    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        provider = sm.l1_provider
        assert provider.ordered_group_backend is be
        assert provider.ordered_group_plain_prefix_body is provider._body
        assert provider._ordered_group_backend is be
        assert provider._ordered_group_plain_prefix_body is provider._body
        with pytest.raises(AttributeError):
            provider.ordered_group_backend = None
        assert not wire


def test_make_pipeline_rejects_ineligible_inputs(tmp_path):
    from code_forge.backend import BackendConfig
    from code_forge.review_pipeline import make_pipeline

    be = BackendConfig(
        "fixture",
        "api",
        "model",
        format="openai",
        base_url="http://127.0.0.1:9/v1",
        api_key_env="FIXTURE_KEY",
        max_tokens=128,
    )
    with review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        provider, falsifier = sm.l1_provider, sm.falsifier
        assert make_pipeline(lambda: None, falsifier, 1, None) is None
        assert make_pipeline(provider, object(), 1, None) is None
        assert make_pipeline(provider, falsifier, 1, object()) is None
        assert (
            make_pipeline(
                provider, RealFalsifier(backend=be, diff_text="", observer=lambda *_: None), 1, None
            )
            is None
        )
        assert (
            make_pipeline(
                provider,
                RealFalsifier(backend=be, diff_text="", local_fixture_context=object()),
                1,
                None,
            )
            is None
        )
        assert (
            make_pipeline(
                provider,
                RealFalsifier(backend=be, diff_text="", strict_single_reply=True),
                1,
                None,
            )
            is None
        )
        assert (
            make_pipeline(
                provider,
                RealFalsifier(backend=be, diff_text="", patch_boundaries={"alpha.c": "part"}),
                1,
                None,
            )
            is None
        )
        assert make_pipeline(provider, RealFalsifier(backend=None, diff_text=""), 1, None) is None
        assert (
            make_pipeline(
                provider,
                RealFalsifier(backend=BackendConfig("cli", "cli", "model"), diff_text=""),
                1,
                None,
            )
            is None
        )
        assert (
            make_pipeline(
                provider,
                RealFalsifier(backend=replace(be, format="anthropic"), diff_text=""),
                1,
                None,
            )
            is None
        )
        original_backend = provider._ordered_group_backend
        for review_backend in (
            None,
            BackendConfig("cli", "cli", "model"),
            replace(be, format="anthropic"),
        ):
            provider._ordered_group_backend = review_backend
            assert make_pipeline(provider, falsifier, 1, None) is None
        provider._ordered_group_backend = original_backend
        original_body = provider._body

        def wrapper(call):
            return original_body(call)

        provider._body = wrapper
        assert make_pipeline(provider, falsifier, 1, None) is None
        provider._body = original_body
        assert make_pipeline(provider, falsifier, 1, None) is not None
    assert make_pipeline(provider, falsifier, 1, None) is None
    with review_send_admission(_limits(early=False)):
        assert make_pipeline(provider, falsifier, 1, None) is None


@pytest.mark.parametrize("fatal_type", [KeyboardInterrupt, SystemExit])
def test_group_base_exception_fences_and_cleans_up(server, tmp_path, monkeypatch, fatal_type):  # noqa: F811
    first = threading.Event()
    fatal = fatal_type("fixture group fatal")
    native = factories.build_l1_provider

    def wrap(*args, **kwargs):
        result = native(*args, **kwargs)
        if kwargs.get("split_context") == "pipeline-fixture:g3":
            body = result._body

            def fail(call):
                body(call)
                raise fatal

            result._body = fail
        return result

    monkeypatch.setattr(factories, "build_l1_provider", wrap)

    def respond(prompt, _):
        if _is_falsify(prompt):
            first.set()
            return 200, VERDICT
        if _group(prompt) == 3:
            assert first.wait(5)
        return 200, _response(prompt, files, lines)

    with server(respond) as (be, wire), review_send_admission(_limits()) as ctl:
        sm, files, lines = _workspace(tmp_path, be)
        with pytest.raises(fatal_type) as exc:
            sm._run_l1_phase()
        assert exc.value is fatal
        wait_for(
            lambda: ctl.snapshot()["active"] == 0 and not any(ctl.snapshot()["waiting_by_lane"].values())
        )
        snap = ctl.snapshot()
        assert snap["cancelled"] and snap["speculation_aborted"]
        assert snap["post_cancel_entries"] == snap["post_speculation_abort_entries"] == 0
        assert snap["reserved"] == snap["settled"] == len(wire)
        assert snap["entered_by_lane"]["review"] == 12
        assert not sm._falsify_failed_findings and not sm._falsify_protocol_findings


def test_pipeline_invariants_and_identity_failures(server, tmp_path):  # noqa: F811
    from code_forge.disposition import Disposition
    from code_forge.review_pipeline import make_pipeline

    with server(lambda *_: (200, VERDICT)) as (be, wire), review_send_admission(_limits()):
        sm, _, _ = _workspace(tmp_path, be)
        pipeline = make_pipeline(sm.l1_provider, sm.falsifier, 1, None)
        assert pipeline is not None
        pipeline.start_groups(2)
        with pytest.raises(RuntimeError, match="already started"):
            pipeline.start_groups(2)
        with pytest.raises(RuntimeError, match="non-prefix"):
            pipeline.fold_group(2, [])
        with pytest.raises(RuntimeError, match="non-prefix"):
            pipeline.fold_group(0, [])
        finding = _finding("one")
        pipeline._raw_falsifier.falsify = lambda _finding: Disposition.DISMISSED
        pipeline.fold_group(1, [finding])
        job = pipeline._jobs[id(finding)]
        job.future.result(timeout=5)
        finding.description = "changed after speculative request"
        with pytest.raises(RuntimeError, match="identity changed before barrier"):
            pipeline.prepare([finding])
        with pytest.raises(RuntimeError, match="identity changed before consumption"):
            pipeline.verdict(finding)
        pipeline.close(aborted=False)
        with pytest.raises(RuntimeError, match="pipeline is closed"):
            pipeline._submit(_finding("closed"), early=False)
        assert not wire
