# SPDX-License-Identifier: Apache-2.0
"""Actual local HTTP boundary and shared admission contracts; no live model."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import dataclasses
import json
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
import urllib.request

import pytest

from code_forge import llm_invoke as invoke, factories
from code_forge.backend import BackendConfig
from code_forge.baseline import ResolvedReview
from code_forge.falsify_real import RealFalsifier
from code_forge.review_send_admission import (
    ReviewSendLimits,
    ReviewProtection,
    SpeculativeTask,
    admission_lane,
    capture_admission,
    is_review_pre_network,
    is_review_speculation_deferred,
    mark_review_pre_network,
    mark_review_speculation_deferred,
    review_send_admission,
    run_with_admission,
)
from tests.test_grouped_api_concurrency import _c_file_diff
from tests.test_invocation_send_audit import host_factory  # noqa: F401 - imported pytest fixture
from tests.test_runtime_machine import _make_sm

GOOD = {"findings": [], "code_excerpts": []}


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("FIXTURE_SEND_KEY", "dummy-loopback")

    @contextmanager
    def start(responder):
        records = []
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                body = json.loads(raw)
                prompt = body["messages"][0]["content"]
                with lock:
                    number = len(records) + 1
                    records.append(
                        (prompt, len(raw), body.get("max_tokens") or body.get("max_completion_tokens"))
                    )
                code, content = responder(prompt, number)
                if code == 302:
                    self.send_response(302)
                    self.send_header("Location", "/follow")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if code == 200:
                    if isinstance(content, tuple):
                        text, finish = content
                    else:
                        text, finish = json.dumps(content), "stop"
                    content = {
                        "choices": [{"message": {"content": text}, "finish_reason": finish}],
                        "usage": {"prompt_tokens": 18, "completion_tokens": 12},
                    }
                raw = json.dumps(content).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                with lock:
                    records.append(("GET", 0, 0))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
            worker = threading.Thread(target=httpd.serve_forever, daemon=True)
            worker.start()
            backend = BackendConfig(
                "fixture-send-admission",
                "api",
                "fixture",
                format="openai",
                base_url=f"http://127.0.0.1:{httpd.server_port}/v1",
                api_key_env="FIXTURE_SEND_KEY",
                max_tokens=128,
                output_token_limit=128,
                timeout_s=5,
                stream=False,
            )
            try:
                yield backend, records
            finally:
                httpd.shutdown()
                worker.join()

    return start


def limits(**kwargs):
    values = dict(
        max_inflight=2,
        max_sends=12,
        max_output_tokens=128 * 12,
        max_request_bytes=1_000_000,
        deadline_s=15,
    )
    values.update(kwargs)
    return ReviewSendLimits(**values)


def _post_request(data=b'{"max_tokens":128}', *, method="POST"):
    return urllib.request.Request("http://127.0.0.1:9/v1/chat/completions", data=data, method=method)


def wait_for(condition):
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end, "condition not reached"
        time.sleep(0.005)


def invoke_once(backend, prompt="fixture", **kwargs):
    return invoke.llm_invoke(
        prompt, backend=backend, max_attempts=kwargs.pop("max_attempts", 1), **kwargs
    )


@pytest.mark.parametrize("audited", [False, True])
def test_real_retries_share_nonrefundable_physical_budget(server, host_factory, audited):  # noqa: F811
    def respond(_prompt, n):
        return (503, {"error": "retry"}) if n == 1 else (200, GOOD)

    with server(respond) as (be, wire), review_send_admission(limits(max_sends=2)) as ctl:
        audit = host_factory(strict=True) if audited else None
        result = invoke_once(be, max_attempts=2, initial_delay_s=0.01, host_audit=audit)
        assert result.content == GOOD
        with pytest.raises(invoke.LLMInvokeError) as exc:
            invoke_once(be, "denied", host_audit=audit)
        assert not exc.value.retryable
        assert exc.value.kind == "send_budget"
        assert len(wire) == 2
        snap = ctl.snapshot()
        assert snap["reserved"] == snap["entered"] == snap["settled"] == 2
        assert snap["output_tokens_reserved"] == sum(x[2] for x in wire) == 256
        assert snap["request_bytes_reserved"] == sum(x[1] for x in wire)
        assert snap["active"] == 0
        if audited:
            assert len(audit.requests) == 2
            assert all(a.finished for a in audit.attempts)


@pytest.mark.parametrize("audited", [False, True])
def test_optin_redirect_does_not_hide_extra_wire_send(server, host_factory, audited):  # noqa: F811
    with server(lambda *_: (302, None)) as (be, wire), review_send_admission(limits()) as ctl:
        audit = host_factory(strict=True) if audited else None
        with pytest.raises(invoke.LLMInvokeError):
            invoke_once(be, host_audit=audit)
        assert len(wire) == 1 and wire[0][0] != "GET"
        snap = ctl.snapshot()
        assert snap["entered"] == snap["settled"] == 1
        assert snap["active"] == 0


def test_real_queue_prioritizes_l1_without_preempting_current_send(server):
    entered, release = threading.Event(), threading.Event()

    def respond(prompt, _):
        if prompt == "hold":
            entered.set()
            assert release.wait(5)
        return 200, GOOD

    with (
        server(respond) as (be, wire),
        review_send_admission(
            limits(
                max_inflight=1,
                max_speculative_sends=1,
                review_protection=ReviewProtection(10, 1280, 900_000),
            )
        ) as ctl,
    ):
        ctl.begin_review()
        ctl.finish_review()
        binding = capture_admission()

        def task(prompt, lane):
            def run():
                with admission_lane(lane):
                    return invoke_once(be, prompt)

            return run_with_admission(binding, run)

        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                a = pool.submit(task, "hold", "review")
                assert entered.wait(5)
                f = pool.submit(task, "falsify", "falsify")
                wait_for(lambda: ctl.snapshot()["waiting_by_lane"]["falsify"] == 1)
                r = pool.submit(task, "review", "review")
                wait_for(lambda: ctl.snapshot()["waiting_by_lane"]["review"] == 1)
                assert len(wire) == 1
            finally:
                release.set()
            assert all(x.result(timeout=5).content == GOOD for x in (a, r, f))
        assert [x[0] for x in wire] == ["hold", "review", "falsify"]
        assert ctl.snapshot()["peak_active"] == 1
        assert ctl.snapshot()["speculative_reserved"] == 0


def test_default_speculation_refused_until_full_review_barrier(server):
    with server(lambda *_: (200, GOOD)) as (be, wire), review_send_admission(limits()) as ctl:
        with admission_lane("falsify"), pytest.raises(invoke.LLMInvokeError) as exc:
            invoke_once(be)
        assert exc.value.kind == "send_budget" and not wire
        ctl.finish_review()
        with admission_lane("falsify"):
            assert invoke_once(be).content == GOOD
        assert ctl.snapshot()["speculative_reserved"] == 0


@pytest.mark.parametrize("cancel", [True, False])
def test_queued_request_cancel_or_deadline_never_enters_network(server, cancel):
    entered, release = threading.Event(), threading.Event()

    def respond(prompt, _):
        if prompt == "hold":
            entered.set()
            assert release.wait(5)
        return 200, GOOD

    with server(respond) as (be, wire), review_send_admission(limits(max_inflight=1)) as ctl:
        binding = capture_admission()
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(run_with_admission, binding, lambda: invoke_once(be, "hold"))
            assert entered.wait(5)
            b = pool.submit(
                run_with_admission,
                binding,
                lambda: invoke_once(be, "queued", shared_deadline_s=3 if cancel else 0.25),
            )
            try:
                wait_for(lambda: ctl.snapshot()["waiting_by_lane"]["review"] == 1)
                if cancel:
                    ctl.cancel()
                with pytest.raises(
                    invoke.InvocationCancelledError if cancel else invoke.SendDeadlineError
                ):
                    b.result(timeout=3)
                assert len(wire) == 1
            finally:
                release.set()
            a.result(timeout=5)
        ctl.cancel()
        snap = ctl.snapshot()
        assert snap["reserved"] == snap["entered"] == snap["settled"] == 1
        assert snap["active"] == snap["post_cancel_entries"] == 0


@pytest.mark.parametrize("grouped", [True, False])
def test_state_machine_consumes_one_budget_across_review_and_falsification(
    server, monkeypatch, tmp_path, grouped
):
    monkeypatch.setenv("FORGE_FALSIFY_WORKERS", "4")
    monkeypatch.delenv("FORGE_L1_SERIAL", raising=False)
    files = ["alpha.c", "beta.c"] if grouped else ["alpha.c"]
    lines = {f: (f"int {f.split('.')[0]}(int x) {{", "    return x + 1; }") for f in files}
    diffs = {f: _c_file_diff(f, *lines[f]) for f in files}
    for f in files:
        (tmp_path / f).write_text("\n".join(lines[f]) + "\n")
    specs = [
        {
            "name": f,
            "resolved": ResolvedReview([Path(f)], None, diffs[f], "git"),
            "post_image": "\n".join(lines[f]),
            "split_context": f"admission-fixture:{f}",
        }
        for f in files
    ]

    def respond(prompt, _number):
        if prompt.startswith("You are a code review verifier."):
            return 200, {"verdict": "DISMISSED", "reasoning": "synthetic fixed verdict"}
        f = re.search(r"admission-fixture:(\w+\.c)", prompt).group(1)
        findings = (
            [{"file": f, "line": 2, "severity": "P2", "description": "fixture", "excerpt": lines[f][1]}]
            if "structural code reviewer" in prompt
            else []
        )
        return 200, {
            "findings": findings,
            "code_excerpts": [
                {"file": f, "start_line": 1, "end_line": 2, "content": "\n".join(lines[f])}
            ],
        }

    with server(respond) as (be, wire), review_send_admission(limits(max_sends=4 * len(files))) as ctl:
        sm = _make_sm(tmp_path, git_diff="".join(diffs.values()))
        if grouped:
            sm.l1_provider = factories.build_grouped_l1_provider(
                "auto", specs, backend=be, max_attempts=1
            )
        else:
            spec = specs[0]
            sm.l1_provider = factories.build_l1_provider(
                "auto",
                spec["resolved"],
                backend=be,
                max_attempts=1,
                post_image=spec["post_image"],
                split_context=spec["split_context"],
            )
        sm.falsifier = RealFalsifier(backend=be, diff_text="".join(diffs.values()))
        findings, _ = sm._run_l1_phase()
        assert len(findings) == len(files)
        assert all(f.disposition.value == "DISMISSED" for f in findings)
        assert len(wire) == 4 * len(files)
        assert all(
            not x[0].startswith("You are a code review verifier.") for x in wire[: 3 * len(files)]
        )
        snap = ctl.snapshot()
        assert snap["entered_by_lane"] == {"review": 3 * len(files), "falsify": len(files)}
        assert snap["reserved"] == snap["entered"] == snap["settled"] == len(wire)
        assert snap["peak_active"] <= 2 and snap["active"] == 0
        assert snap["speculative_reserved"] == 0


def test_encoded_cap_and_byte_budget_and_unsupported_backends(server):
    with (
        server(lambda *_: (200, GOOD)) as (be, wire),
        review_send_admission(limits(max_output_tokens=127)) as ctl,
    ):
        with pytest.raises(invoke.LLMInvokeError) as exc:
            invoke_once(be)
        assert exc.value.kind == "send_budget"
        assert ctl.snapshot()["reserved"] == 0 and not wire
        with pytest.raises(invoke.LLMInvokeError, match="requires OpenAI API"):
            invoke_once(dataclasses.replace(be, format="vertex"))
        assert not wire
    with (
        server(lambda *_: (200, GOOD)) as (be, wire),
        review_send_admission(limits(max_request_bytes=20)) as ctl,
    ):
        with pytest.raises(invoke.LLMInvokeError, match="bounded encoded POST required"):
            invoke_once(be)
        assert ctl.snapshot()["reserved"] == 0 and not wire


def test_ambiguous_encoded_output_cap_rejected_before_admission():
    with review_send_admission(limits()) as ctl:
        req = urllib.request.Request(
            "http://127.0.0.1:9", data=b'{"max_tokens":128,"max_completion_tokens":128}'
        )
        with pytest.raises(invoke.LLMInvokeError, match="one explicit positive output cap"):
            ctl.reserve("review", req, time.monotonic() + 1, None)
        assert ctl.snapshot()["reserved"] == 0


@pytest.mark.parametrize("n", [2, True, 1.0])
def test_controlled_openai_rejects_non_single_n_before_send_or_charge(server, n):
    with (
        server(lambda *_: (200, GOOD)) as (be, wire),
        review_send_admission(limits()) as ctl,
    ):
        with pytest.raises(invoke.LLMInvokeError) as exc:
            invoke_once(dataclasses.replace(be, params={"n": n}))
        assert exc.value.kind == "send_budget" and not exc.value.retryable
        assert not wire
        snap = ctl.snapshot()
        assert snap["reserved"] == snap["entered"] == snap["settled"] == 0
        assert snap["request_bytes_reserved"] == snap["output_tokens_reserved"] == 0


@pytest.mark.parametrize("params", [None, {"n": 1}])
def test_controlled_openai_accepts_omitted_n_or_integer_one(server, params):
    with server(lambda *_: (200, GOOD)) as (be, wire), review_send_admission(limits()) as ctl:
        backend = be if params is None else dataclasses.replace(be, params=params)
        assert invoke_once(backend).content == GOOD
        assert len(wire) == 1
        snap = ctl.snapshot()
        assert snap["reserved"] == snap["entered"] == snap["settled"] == 1


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_correction_or_continuation_denied_keeps_complete_known_spend(server, finish):
    broken = '{"verdict": invalid}' if finish == "stop" else '{"findings": ['
    with (
        server(lambda *_: (200, (broken, finish))) as (be, wire),
        review_send_admission(limits(max_sends=1)) as ctl,
    ):
        with pytest.raises(invoke.LLMInvokeError) as exc:
            invoke_once(be, max_attempts=3, initial_delay_s=0)
        assert exc.value.kind == "send_budget" and not exc.value.retryable
        assert exc.value.usage is not None
        assert (exc.value.usage.input_tokens, exc.value.usage.output_tokens) == (18, 12)
        assert ctl.snapshot()["reserved"] == ctl.snapshot()["entered"] == ctl.snapshot()["settled"] == 1
        assert len(wire) == 1


@pytest.mark.parametrize("failure", ["audit-start", "cancel-in-audit-enter"])
def test_reservation_before_host_control_failure_is_not_refunded(server, host_factory, failure):  # noqa: F811
    with server(lambda *_: (200, GOOD)) as (be, wire), review_send_admission(limits(max_sends=1)) as ctl:
        host = host_factory(strict=True)
        if failure == "audit-start":
            host.fail_start = 1
        else:
            host.enter_hook = ctl.cancel
        with pytest.raises(
            invoke.AuditPersistenceError if failure == "audit-start" else invoke.InvocationCancelledError
        ):
            invoke_once(be, host_audit=host)
        assert not wire
        ctl.cancel()
        snap = ctl.snapshot()
        assert snap["reserved"] == snap["settled"] == 1
        assert snap["entered"] == (1 if failure == "cancel-in-audit-enter" else 0)
        assert snap["post_cancel_entries"] == snap["active"] == 0
        if failure == "cancel-in-audit-enter":
            assert host.attempts[0].entered is True
        else:
            assert not host.attempts


def test_non_grant_observer_not_called_after_deadline(server, host_factory, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    from code_forge import invocation_send_audit
    from code_forge.invocation_send_audit import observe_original_send

    calls = []

    def observer(*args):
        calls.append(args)

    monkeypatch.setattr(invocation_send_audit, "time", SimpleNamespace(monotonic=lambda: 1e12))
    with server(lambda *_: (200, GOOD)) as (be, wire):
        backend = dataclasses.replace(be, openai_post_attempt_limit=1)
        host = host_factory(strict=False)
        token = observe_original_send.set(observer)
        try:
            with pytest.raises(invoke.SendDeadlineError):
                invoke_once(backend, host_audit=host)
        finally:
            observe_original_send.reset(token)
        assert not wire
        assert calls == []


def test_non_grant_observer_exception_does_not_enter_audit(server, host_factory):  # noqa: F811
    from code_forge.invocation_send_audit import observe_original_send

    def observer(*args):
        raise RuntimeError("observer failed")

    with server(lambda *_: (200, GOOD)) as (be, wire):
        backend = dataclasses.replace(be, openai_post_attempt_limit=1)
        host = host_factory(strict=True)
        token = observe_original_send.set(observer)
        try:
            with pytest.raises(RuntimeError, match="observer failed"):
                invoke_once(backend, host_audit=host)
        finally:
            observe_original_send.reset(token)
        assert not wire
        assert host.attempts and host.attempts[0].entered is False


def test_grant_observer_called_without_post_budget(server, host_factory):  # noqa: F811
    from code_forge.invocation_send_audit import observe_original_send

    calls = []

    def observer(*args):
        calls.append(args)

    with server(lambda *_: (200, GOOD)) as (be, wire), review_send_admission(limits(max_sends=1)) as ctl:
        backend = dataclasses.replace(be, openai_post_attempt_limit=0)
        host = host_factory(strict=True)
        token = observe_original_send.set(observer)
        try:
            invoke_once(backend, host_audit=host)
        finally:
            observe_original_send.reset(token)
        assert calls
        assert len(wire) == 1
        ctl.cancel()


def test_grant_observer_exception_does_not_enter_audit(server, host_factory):  # noqa: F811
    from code_forge.invocation_send_audit import observe_original_send

    def observer(*args):
        raise RuntimeError("observer failed")

    with server(lambda *_: (200, GOOD)) as (be, wire), review_send_admission(limits(max_sends=1)) as ctl:
        backend = dataclasses.replace(be, openai_post_attempt_limit=1)
        host = host_factory(strict=True)
        token = observe_original_send.set(observer)
        try:
            with pytest.raises(RuntimeError, match="observer failed"):
                invoke_once(backend, host_audit=host)
        finally:
            observe_original_send.reset(token)
        assert not wire
        assert host.attempts and host.attempts[0].entered is False
        ctl.cancel()


def test_non_grant_observer_called_when_audit_disabled_without_budget(server, host_factory):  # noqa: F811
    from code_forge.invocation_send_audit import observe_original_send

    calls = []

    def observer(*args):
        calls.append(args)

    with server(lambda *_: (200, GOOD)) as (be, wire):
        backend = dataclasses.replace(be, openai_post_attempt_limit=0)
        host = host_factory(strict=False)
        host.fail_start = 1
        token = observe_original_send.set(observer)
        try:
            result = invoke_once(backend, host_audit=host)
        finally:
            observe_original_send.reset(token)
        assert result.content == GOOD
        assert calls
        assert len(wire) == 1


def test_grant_best_effort_entered_failure_sends_nothing(server, host_factory):  # noqa: F811
    with server(lambda *_: (200, GOOD)) as (be, wire), review_send_admission(limits(max_sends=1)) as ctl:
        backend = dataclasses.replace(be, openai_post_attempt_limit=1)
        host = host_factory(strict=False)
        host.fail_enter = 1
        with pytest.raises(invoke.AuditPersistenceError):
            invoke_once(backend, host_audit=host)
        assert not wire
        snap = ctl.snapshot()
        assert snap["reserved"] == snap["entered"] == snap["settled"] == 1
        assert snap["post_cancel_entries"] == 0
        assert host.warnings == ["audit_send_unavailable"]
        ctl.cancel()
        assert ctl.snapshot()["active"] == 0


def test_grant_check_open_failure_does_not_enter_audit(server, host_factory, monkeypatch):  # noqa: F811
    from code_forge import review_send_admission as admission

    def fail(_self):
        raise invoke.InvocationCancelledError()

    monkeypatch.setattr(admission._Grant, "check_open", fail)
    with server(lambda *_: (200, GOOD)) as (be, wire), review_send_admission(limits(max_sends=1)) as ctl:
        backend = dataclasses.replace(be, openai_post_attempt_limit=1)
        host = host_factory(strict=True)
        with pytest.raises(invoke.InvocationCancelledError):
            invoke_once(backend, host_audit=host)
        assert not wire
        assert host.attempts and host.attempts[0].entered is False
        ctl.cancel()


def test_non_grant_budget_observer_not_called_when_audit_disabled(server, host_factory):  # noqa: F811
    from code_forge.invocation_send_audit import observe_original_send

    calls = []

    def observer(*args):
        calls.append(args)

    with server(lambda *_: (200, GOOD)) as (be, wire):
        backend = dataclasses.replace(be, openai_post_attempt_limit=1)
        host = host_factory(strict=False)
        host.fail_start = 1
        token = observe_original_send.set(observer)
        try:
            with pytest.raises(invoke.AuditPersistenceError):
                invoke_once(backend, host_audit=host)
        finally:
            observe_original_send.reset(token)
        assert not wire
        assert calls == []


def test_non_grant_observer_receives_redirect_response_without_budget(server, host_factory):  # noqa: F811
    from code_forge.invocation_send_audit import observe_original_send

    causes = []

    def observer(_backend, _request, cause):
        causes.append(cause)

    with server(lambda *_: (302, None)) as (be, wire):
        backend = dataclasses.replace(be, openai_post_attempt_limit=0)
        host = host_factory(strict=False)
        token = observe_original_send.set(observer)
        try:
            with pytest.raises(invoke.LLMInvokeError):
                invoke_once(backend, host_audit=host)
        finally:
            observe_original_send.reset(token)
        assert len(wire) >= 1
        assert "redirect-response" in causes


def test_wider_retry_must_fit_final_encoded_cap(server, monkeypatch):
    monkeypatch.setattr(invoke, "_CONTINUE_DELAY_S", 0)

    def respond(_prompt, n):
        return (200, ('{"findings": [', "length")) if n == 1 else (200, ("unusable", "stop"))

    with (
        server(respond) as (original, wire),
        review_send_admission(limits(max_sends=8, max_output_tokens=128 * 3 + 255)) as ctl,
    ):
        be = dataclasses.replace(original, output_token_limit=512)
        with pytest.raises(invoke.LLMInvokeError) as exc:
            invoke_once(be, max_attempts=5)
        assert exc.value.kind == "send_budget"
        assert [r[2] for r in wire] == [128, 128, 128]
        assert ctl.snapshot()["output_tokens_reserved"] == 384
        assert ctl.snapshot()["reserved"] == ctl.snapshot()["entered"] == ctl.snapshot()["settled"] == 3
        assert exc.value.usage is not None
        assert (exc.value.usage.input_tokens, exc.value.usage.output_tokens) == (54, 36)


def test_excerpt_repair_budget_denial_keeps_first_usage(server):
    missing = {"findings": [{"file": "a.py", "line": 1, "severity": "P2", "description": "fixture"}]}
    with (
        server(lambda *_: (200, missing)) as (be, wire),
        review_send_admission(limits(max_sends=1)) as ctl,
    ):
        with pytest.raises(invoke.LLMInvokeError) as exc:
            invoke_once(be, l1_evidence_required=True)
        assert exc.value.kind == "send_budget"
        assert len(wire) == 1
        assert ctl.snapshot()["entered"] == 1
        assert exc.value.usage is not None
        assert (exc.value.usage.input_tokens, exc.value.usage.output_tokens) == (18, 12)
        assert exc.value.duration_s > 0


def test_existing_group_gate_cancels_waiter_under_shared_admission(server):
    entered, release = threading.Event(), threading.Event()

    def respond(prompt, _):
        if prompt == "hold":
            entered.set()
            assert release.wait(5)
        return 200, GOOD

    with server(respond) as (be, wire), review_send_admission(limits(max_inflight=1)) as ctl:
        binding = capture_admission()
        gate = invoke._InvocationSendGate()

        def grouped_waiter():
            token = invoke._ACTIVE_INVOCATION_SEND_GATE.set(gate)
            try:
                return invoke_once(be, "grouped")
            finally:
                invoke._ACTIVE_INVOCATION_SEND_GATE.reset(token)

        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(run_with_admission, binding, lambda: invoke_once(be, "hold"))
            assert entered.wait(5)
            b = pool.submit(run_with_admission, binding, grouped_waiter)
            try:
                wait_for(lambda: ctl.snapshot()["waiting_by_lane"]["review"] == 1)
                gate.cancel()
                with pytest.raises(invoke.InvocationCancelledError):
                    b.result(timeout=3)
                assert len(wire) == 1
            finally:
                release.set()
            assert a.result(timeout=5).content == GOOD
        assert ctl.snapshot()["reserved"] == ctl.snapshot()["settled"] == 1
        assert gate.snapshot()["admitted_count"] == 0


def test_cumulative_encoded_bytes_are_reserved_not_refunded(server):
    with server(lambda *_: (200, GOOD)) as (be, wire):
        assert invoke_once(be).content == GOOD
        body_bytes = wire[0][1]
        with review_send_admission(limits(max_request_bytes=2 * body_bytes - 1)) as ctl:
            assert invoke_once(be).content == GOOD
            with pytest.raises(invoke.LLMInvokeError, match="reservation budget exhausted"):
                invoke_once(be)
            assert len(wire) == 2  # one control, one admitted request
            assert ctl.snapshot()["request_bytes_reserved"] == body_bytes
            assert ctl.snapshot()["reserved"] == ctl.snapshot()["settled"] == 1


def test_global_deadline_clamps_retry_backoff_without_second_send(server):
    with (
        server(lambda *_: (503, {"error": "retry"})) as (be, wire),
        review_send_admission(limits(deadline_s=0.3)) as ctl,
    ):
        started = time.monotonic()
        with pytest.raises(invoke.SendDeadlineError):
            invoke_once(be, max_attempts=3, initial_delay_s=5)
        assert time.monotonic() - started < 2
        assert len(wire) == 1
        assert ctl.snapshot()["entered"] == ctl.snapshot()["settled"] == 1


def test_final_encoded_request_binding_rechecked_after_audit_observer(server, host_factory):  # noqa: F811
    from code_forge.invocation_send_audit import observe_original_send

    def change_body(_backend, request, _cause):
        body = json.loads(request.data)
        cap_key = "max_tokens" if "max_tokens" in body else "max_completion_tokens"
        body[cap_key] *= 2
        request.data = json.dumps(body).encode()

    with (
        server(lambda *_: (200, GOOD)) as (original, wire),
        review_send_admission(limits(max_output_tokens=128)) as ctl,
    ):
        be = dataclasses.replace(original, openai_post_attempt_limit=1)
        host = host_factory(strict=True)
        token = observe_original_send.set(change_body)
        try:
            with pytest.raises(invoke.LLMInvokeError, match="encoded request changed after reservation"):
                invoke_once(be, host_audit=host)
        finally:
            observe_original_send.reset(token)
        assert not wire
        snap = ctl.snapshot()
        assert snap["output_tokens_reserved"] == 128
        assert snap["reserved"] == snap["settled"] == 1
        assert snap["entered"] == snap["active"] == 0
        assert len(host.requests) == 1 and host.attempts[0].entered is False


def test_initial_deferral_prevents_later_smaller_speculative_reservation(server):
    """A short later task could fit the speculative byte remainder by itself."""
    protected_bytes = 25_000
    max_bytes = 30_000
    long_prompt = "earlier-" + "x" * 8000
    short_prompt = "later-short"
    limits_ = limits(
        max_inflight=3,
        max_sends=5,
        max_output_tokens=128 * 5,
        max_request_bytes=max_bytes,
        max_speculative_sends=3,
        review_protection=ReviewProtection(2, 128 * 2, protected_bytes),
    )
    with server(lambda *_: (200, GOOD)) as (be, wire):
        with review_send_admission(limits_) as ctl:
            ctl.begin_review()
            ctl.set_review_remaining(1)
            with admission_lane("falsify", SpeculativeTask()):
                assert invoke_once(be, short_prompt).content == GOOD
            assert ctl.snapshot()["speculative_reserved"] == 1
            assert wire[0][1] <= max_bytes - protected_bytes
        wire.clear()
        with review_send_admission(limits_) as ctl:
            ctl.begin_review()
            ctl.set_review_remaining(1)
            for prompt in (long_prompt, short_prompt):
                task = SpeculativeTask()
                with admission_lane("falsify", task), pytest.raises(invoke.LLMInvokeError) as exc:
                    invoke_once(be, prompt)
                assert getattr(exc.value, "review_speculation_deferred", False)
                assert task.reserved == 0
            assert not wire and ctl.snapshot()["deferred_before_reservation"] == 2
            ctl.finish_review()
            with admission_lane("falsify"):
                assert invoke_once(be, long_prompt).content == GOOD
                assert invoke_once(be, short_prompt).content == GOOD
            assert [x[0] for x in wire] == [long_prompt, short_prompt]
            assert wire[0][1] > max_bytes - protected_bytes >= wire[1][1]
            assert ctl.snapshot()["speculative_reserved"] == 0


@pytest.mark.parametrize("stop", ["round_deadline", "cancel", "fatal", "reserved"])
def test_unreserved_deadline_classification_never_replays_terminal_controls(server, stop):
    with (
        server(lambda *_: (200, GOOD)) as (be, wire),
        review_send_admission(
            limits(max_speculative_sends=2, review_protection=ReviewProtection(2, 256, 800_000))
        ) as ctl,
    ):
        ctl.begin_review()
        ctl.set_review_remaining(0)
        task = SpeculativeTask()
        if stop == "reserved":
            with admission_lane("falsify", task):
                assert invoke_once(be).content == GOOD
            assert task.reserved == 1
        elif stop == "round_deadline":
            ctl.deadline = time.monotonic() - 1
        elif stop == "cancel":
            ctl.cancel()
        else:
            ctl.abort_speculation()
        request = urllib.request.Request(  # noqa: S310 - fixture constructs loopback request, no egress
            be.base_url + "/chat/completions", data=b'{"max_tokens":128}', method="POST"
        )
        cls = (
            invoke.InvocationCancelledError if stop in ("cancel", "fatal") else invoke.SendDeadlineError
        )
        with pytest.raises(cls) as info:
            ctl.reserve("falsify", request, time.monotonic() - 1, None, task)
        ctl.classify_unreserved_deadline(task, info.value)
        assert not getattr(info.value, "review_speculation_deferred", False)
        # Even a trusted local deadline reported before reserve() cannot
        # override a terminal round or an already charged logical task.
        error = invoke.SendDeadlineError()
        ctl.classify_unreserved_deadline(task, error)
        assert not getattr(error, "review_speculation_deferred", False)
        assert not ctl.can_resubmit_untouched(task)
        snap = ctl.snapshot()
        assert snap["deferred_before_reservation"] == 0
        assert snap["reserved"] == snap["settled"] == len(wire) == int(stop == "reserved")


@pytest.mark.parametrize("stop", ["round_deadline", "cancel", "fatal"])
def test_expired_or_cancelled_round_cannot_resubmit_previously_deferred_task(stop):
    with review_send_admission(
        limits(max_speculative_sends=1, review_protection=ReviewProtection(2, 256, 800_000))
    ) as ctl:
        ctl.begin_review()
        task = SpeculativeTask()
        error = invoke.SendDeadlineError()
        ctl.classify_unreserved_deadline(task, error)
        assert error.review_speculation_deferred and error.is_timeout
        # It cannot be resubmitted before full L1, even while the round is live.
        assert not ctl.can_resubmit_untouched(task)
        ctl.finish_review()
        assert ctl.can_resubmit_untouched(task)
        if stop == "round_deadline":
            ctl.deadline = time.monotonic() - 1
        elif stop == "cancel":
            ctl.cancel()
        else:
            ctl.abort_speculation()
        assert not ctl.can_resubmit_untouched(task)
        assert ctl.snapshot()["reserved"] == ctl.snapshot()["entered"] == 0


def test_context_blocked_candidate_skips_send_and_audit_scope(server, host_factory, tmp_path):  # noqa: F811
    from code_forge.disposition import Disposition
    from code_forge.l1_adjudication import adjudicate_candidates
    from code_forge.state import StateFinding

    scopes = []

    class Round:
        def falsifier_scope(self):
            host = host_factory(strict=True)
            host.strict_failed = False
            scopes.append(host)
            return host

    def candidate(key):
        return StateFinding(
            id=f"l1-qodo-{key}",
            fingerprint=key,
            source="L1",
            disposition=Disposition.UNCERTAIN,
            file="control.py",
            line_range=[2, 2],
            description=f"synthetic {key}",
            excerpt="x = 2\n",
        )

    blocked, sibling = candidate("blocked"), candidate("sibling")
    blocked.error = "host required context incomplete; falsifier not invoked"
    with (
        server(lambda *_: (200, {"verdict": "DISMISSED", "reasoning": "fixture"})) as (be, wire),
        review_send_admission(limits()) as ctl,
    ):
        ctl.begin_review()
        ctl.finish_review()
        failures, protocol, errors = [], [], []
        with admission_lane("falsify"):
            batch = adjudicate_candidates(
                [blocked, sibling],
                RealFalsifier(backend=be, diff_text=""),
                review_diff="",
                cwd=tmp_path,
                workers=2,
                audit_round=Round(),
                protocol_findings=protocol,
                failed_findings=failures,
                infra_errors=errors,
                context_blocked_ids={blocked.id},
            )
        assert batch.findings == [blocked, sibling]
        assert blocked.disposition is Disposition.UNCERTAIN and "not invoked" in blocked.error
        assert sibling.disposition is Disposition.DISMISSED
        assert len(scopes) == len(wire) == 1
        assert len(scopes[0].requests) == 1 and scopes[0].attempts[0].finished
        assert "synthetic sibling" in wire[0][0] and "synthetic blocked" not in wire[0][0]
        assert ctl.snapshot()["entered_by_lane"]["falsify"] == 1
        assert not failures and not protocol and not errors


def test_pre_network_helpers_keep_dynamic_attributes():
    error = invoke.LLMInvokeError("fixture", retryable=False)
    assert not is_review_pre_network(error)
    assert mark_review_pre_network(error) is error
    assert error.review_pre_network is True and is_review_pre_network(error)
    assert not is_review_speculation_deferred(error)
    assert mark_review_speculation_deferred(error) is error
    assert error.review_speculation_deferred is True and is_review_speculation_deferred(error)


@pytest.mark.parametrize("bound", ["sends", "bytes", "tokens"])
def test_protected_l1_partition_rejects_n_plus_one(bound):
    body = b'{"max_tokens":128}'
    if bound == "sends":
        protection = ReviewProtection(1, 256, len(body))
    elif bound == "bytes":
        protection = ReviewProtection(2, 256, len(body))
    else:
        protection = ReviewProtection(2, 128, len(body) * 2)
    with review_send_admission(
        limits(
            max_inflight=3,
            max_sends=4,
            max_output_tokens=512,
            max_request_bytes=1024,
            review_protection=protection,
        )
    ) as ctl:
        ctl.begin_review()
        grant = ctl.reserve("review", _post_request(body), time.monotonic() + 5, None)
        with pytest.raises(invoke.LLMInvokeError, match="protected L1 partition exhausted") as exc:
            ctl.reserve("review", _post_request(body), time.monotonic() + 5, None)
        assert exc.value.kind == "send_budget" and not exc.value.retryable
        assert is_review_pre_network(exc.value)
        grant.close()
        snap = ctl.snapshot()
        assert snap["reserved"] == snap["settled"] == 1
        assert snap["active"] == 0


def test_speculative_send_remainder_is_decisive():
    with review_send_admission(
        limits(
            max_inflight=3,
            max_sends=10,
            max_output_tokens=1280,
            max_request_bytes=100_000,
            max_speculative_sends=1,
            review_protection=ReviewProtection(2, 256, 80_000),
        )
    ) as ctl:
        ctl.begin_review()
        ctl.set_review_remaining(0)
        first = ctl.reserve("falsify", _post_request(), time.monotonic() + 5, None, SpeculativeTask())
        task = SpeculativeTask()
        with pytest.raises(invoke.LLMInvokeError) as exc:
            ctl.reserve("falsify", _post_request(), time.monotonic() + 5, None, task)
        assert is_review_speculation_deferred(exc.value)
        assert task.reserved == 0
        first.close()
        snap = ctl.snapshot()
        assert snap["speculative_reserved"] == 1
        assert snap["deferred_before_reservation"] == 1


def test_speculative_unprotected_send_remainder_is_decisive():
    with review_send_admission(
        limits(
            max_inflight=3,
            max_sends=3,
            max_output_tokens=1280,
            max_request_bytes=100_000,
            max_speculative_sends=3,
            review_protection=ReviewProtection(2, 256, 80_000),
        )
    ) as ctl:
        ctl.begin_review()
        ctl.set_review_remaining(0)
        first = ctl.reserve("falsify", _post_request(), time.monotonic() + 5, None, SpeculativeTask())
        task = SpeculativeTask()
        with pytest.raises(invoke.LLMInvokeError) as exc:
            ctl.reserve("falsify", _post_request(), time.monotonic() + 5, None, task)
        assert is_review_speculation_deferred(exc.value)
        assert task.reserved == 0
        first.close()
        assert ctl.snapshot()["speculative_reserved"] == 1


def test_speculative_output_token_remainder_is_decisive():
    body = b'{"max_tokens":64}'
    with review_send_admission(
        limits(
            max_inflight=3,
            max_sends=10,
            max_output_tokens=192,
            max_request_bytes=100_000,
            max_speculative_sends=3,
            review_protection=ReviewProtection(2, 128, 80_000),
        )
    ) as ctl:
        ctl.begin_review()
        ctl.set_review_remaining(0)
        first = ctl.reserve(
            "falsify", _post_request(body), time.monotonic() + 5, None, SpeculativeTask()
        )
        task = SpeculativeTask()
        with pytest.raises(invoke.LLMInvokeError) as exc:
            ctl.reserve("falsify", _post_request(body), time.monotonic() + 5, None, task)
        assert is_review_speculation_deferred(exc.value)
        assert task.reserved == 0
        first.close()
        snap = ctl.snapshot()
        assert snap["output_tokens_by_lane"]["falsify"] == 64
        assert snap["speculative_reserved"] == 1


def test_taskless_speculative_falsify_is_refused():
    with review_send_admission(
        limits(
            max_speculative_sends=1,
            review_protection=ReviewProtection(2, 256, 800_000),
        )
    ) as ctl:
        ctl.begin_review()
        ctl.set_review_remaining(0)
        with pytest.raises(invoke.LLMInvokeError, match="requires a speculative task") as exc:
            ctl.reserve("falsify", _post_request(), time.monotonic() + 5, None, None)
        assert exc.value.kind == "send_budget" and not exc.value.retryable
        assert is_review_pre_network(exc.value)
        assert ctl.snapshot()["reserved"] == 0


def test_grant_deadline_recheck_precedes_gate_admission(monkeypatch):
    from code_forge import review_send_admission as admission

    clock = [100.0]
    monkeypatch.setattr(admission, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    with review_send_admission(limits(deadline_s=10)) as ctl:
        gate = invoke._InvocationSendGate()
        grant = ctl.reserve("review", _post_request(), 105.0, gate)
        clock[0] = 106.0
        with pytest.raises(invoke.SendDeadlineError):
            grant.enter()
        assert gate.snapshot()["admitted_count"] == 0
        assert ctl.snapshot()["entered"] == 0
        grant.close()


def test_controller_rejects_nested_unknown_and_single_generation():
    with review_send_admission(limits()) as ctl:
        with pytest.raises(ValueError, match="nested review send admission"):
            with review_send_admission(limits()):
                pass
        with pytest.raises(invoke.LLMInvokeError, match="unknown task lane"):
            ctl.reserve("other", _post_request(), time.monotonic() + 5, None)
    with review_send_admission(
        limits(
            max_speculative_sends=1,
            review_protection=ReviewProtection(2, 256, 800_000),
        )
    ) as ctl:
        ctl.begin_review()
        ctl.finish_review()
        with pytest.raises(invoke.LLMInvokeError, match="single-generation"):
            ctl.begin_review()


def test_controller_begin_review_rejects_active_work():
    with review_send_admission(limits(max_inflight=1)) as ctl:
        ctl.begin_review()
        grant = ctl.reserve("review", _post_request(), time.monotonic() + 5, None)
        with pytest.raises(invoke.LLMInvokeError, match="previous review work is still active"):
            ctl.begin_review()
        grant.close()


def test_controller_sleep_or_cancel_budget_exhausted():
    with review_send_admission(limits(max_sends=1)) as ctl:
        grant = ctl.reserve("review", _post_request(), time.monotonic() + 5, None)
        with pytest.raises(invoke.LLMInvokeError, match="reservation budget exhausted"):
            ctl.sleep_or_cancel(0, None)
        grant.close()


def test_controller_cancelled_begin_finish_and_remaining_validation():
    with review_send_admission(limits()) as ctl:
        for value in (-1, True, 1.5):
            with pytest.raises(ValueError, match="invalid remaining L1 task count"):
                ctl.set_review_remaining(value)
        ctl.cancel()
        with pytest.raises(invoke.InvocationCancelledError):
            ctl.begin_review()
        with pytest.raises(invoke.InvocationCancelledError):
            ctl.finish_review()


def test_controller_review_remaining_floor_and_not_available_deferral():
    with review_send_admission(
        limits(
            max_inflight=2,
            max_speculative_sends=2,
            review_protection=ReviewProtection(2, 256, 800_000),
        )
    ) as ctl:
        ctl.begin_review()
        ctl.set_review_remaining(2)
        task = SpeculativeTask()
        with pytest.raises(invoke.LLMInvokeError) as exc:
            ctl.reserve("falsify", _post_request(), time.monotonic() + 5, None, task)
        assert is_review_speculation_deferred(exc.value)
        assert task.reserved == 0
    with review_send_admission(
        limits(
            max_inflight=2,
            max_speculative_sends=2,
            review_protection=ReviewProtection(2, 256, 800_000),
        )
    ) as ctl:
        ctl.begin_review()
        ctl.set_review_remaining(1)
        grant = ctl.reserve("falsify", _post_request(), time.monotonic() + 5, None, SpeculativeTask())
        grant.close()
        assert ctl.snapshot()["speculative_reserved"] == 1
    with review_send_admission(
        limits(
            max_inflight=1,
            max_speculative_sends=1,
            review_protection=ReviewProtection(2, 256, 800_000),
        )
    ) as ctl:
        ctl.begin_review()
        ctl.set_review_remaining(0)
        review_grant = ctl.reserve("review", _post_request(), time.monotonic() + 5, None)
        task = SpeculativeTask()
        with pytest.raises(invoke.LLMInvokeError) as exc:
            ctl.reserve("falsify", _post_request(), time.monotonic() + 5, None, task)
        assert is_review_speculation_deferred(exc.value)
        assert task.reserved == 0
        assert ctl.snapshot()["deferred_before_reservation"] == 1
        review_grant.close()
    with review_send_admission(
        limits(
            max_speculative_sends=1,
            review_protection=ReviewProtection(2, 256, 800_000),
        )
    ) as ctl:
        ctl.begin_review()
        task = SpeculativeTask()
        with pytest.raises(invoke.LLMInvokeError) as exc:
            ctl.reserve("falsify", _post_request(), time.monotonic() + 5, None, task)
        assert is_review_speculation_deferred(exc.value)


def test_review_send_limits_reject_invalid_boundaries():
    for values in ((0, 1, 1), (1, 0, 1), (1, 1, 0), (True, 1, 1), (1.0, 1, 1)):
        with pytest.raises(ValueError, match="positive integer budgets"):
            ReviewProtection(*values)
    for field in ("max_inflight", "max_sends", "max_output_tokens", "max_request_bytes"):
        for value in (0, -1, True, 1.0):
            with pytest.raises(ValueError, match="positive integers"):
                limits(**{field: value})
    for value in (-1, 13, True, 1.5):
        with pytest.raises(ValueError, match="invalid speculative send limit"):
            limits(max_speculative_sends=value)
    for value in (0, -1, float("inf"), float("nan"), True):
        with pytest.raises(ValueError, match="finite and positive"):
            limits(deadline_s=value)
    for protection in (
        ReviewProtection(13, 256, 800_000),
        ReviewProtection(2, 128 * 12 + 1, 800_000),
        ReviewProtection(2, 256, 1_000_001),
        object(),
    ):
        with pytest.raises(ValueError, match="must fit the total budgets"):
            limits(review_protection=protection)
    with pytest.raises(ValueError, match="require explicit review protection"):
        limits(max_speculative_sends=1)
    with pytest.raises(ValueError, match="requires a positive speculative send budget"):
        limits(speculative_pipeline=True)
    with pytest.raises(ValueError, match="speculative_pipeline must be bool"):
        limits(speculative_pipeline=1)


def test_encoded_request_validation_rejects_malformed_bodies():
    with review_send_admission(limits(max_request_bytes=64)) as ctl:
        cases = [
            (_post_request(b'{"max_tokens":128,"max_tokens":128}'), "invalid encoded request"),
            (_post_request(b"[]"), "invalid encoded request"),
            (_post_request(b"{"), "invalid encoded request"),
            (_post_request(b'{"model":"m"}'), "one explicit positive output cap required"),
            (_post_request(b'{"max_tokens":0}'), "one explicit positive output cap required"),
            (_post_request(b'{"max_tokens":-1}'), "one explicit positive output cap required"),
            (_post_request(b'{"max_tokens":true}'), "one explicit positive output cap required"),
            (_post_request(b'{"max_tokens":1.5}'), "one explicit positive output cap required"),
            (
                _post_request(b'{"max_tokens":128,"max_completion_tokens":128}'),
                "one explicit positive output cap required",
            ),
            (_post_request(b'{"max_tokens":128}', method="GET"), "bounded encoded POST required"),
            (_post_request(None), "bounded encoded POST required"),
            (_post_request(b""), "bounded encoded POST required"),
            (
                _post_request(b'{"max_tokens":128,"pad":"' + b"x" * 64 + b'"}'),
                "bounded encoded POST required",
            ),
        ]
        for request, message in cases:
            with pytest.raises(invoke.LLMInvokeError, match=message):
                ctl.reserve("review", request, time.monotonic() + 5, None)
        assert ctl.snapshot()["reserved"] == 0


def test_admission_reuses_backend_outcap_keys():
    from code_forge import backend as backend_module
    from code_forge import review_send_admission as admission

    assert admission.VALID_OUTCAP_KEYS is backend_module.VALID_OUTCAP_KEYS


def test_select_post_opener_uses_transport_or_budget():
    from code_forge.invocation_send_audit import select_post_opener

    class Transport:
        def open(self, request, *, timeout):
            return ("plain", request, timeout)

    class Budget:
        def open(self, transport, request, *, timeout):
            return ("budget", transport, request, timeout)

    transport = Transport()
    request = object()
    assert select_post_opener(transport, None)(request, timeout=3) == ("plain", request, 3)
    budget = Budget()
    assert select_post_opener(transport, budget)(request, timeout=4) == (
        "budget",
        transport,
        request,
        4,
    )


def test_audit_entered_not_increased_when_admission_rejects_before_entry(server, host_factory):  # noqa: F811
    from code_forge.invocation_send_audit import observe_original_send

    with (
        server(lambda *_: (200, GOOD)) as (original, wire),
        review_send_admission(limits(max_output_tokens=128)) as ctl,
    ):
        be = dataclasses.replace(original, openai_post_attempt_limit=1)
        host = host_factory(strict=True)

        def cancel_observer(_backend, _request, _cause):
            ctl.cancel()

        token = observe_original_send.set(cancel_observer)
        try:
            with pytest.raises(invoke.InvocationCancelledError):
                invoke_once(be, host_audit=host)
        finally:
            observe_original_send.reset(token)
        assert not wire
        snap = ctl.snapshot()
        assert snap["reserved"] == snap["settled"] == 1
        assert snap["entered"] == snap["post_cancel_entries"] == snap["active"] == 0
        assert len(host.requests) == 1 and host.attempts[0].entered is False


def test_l1_supplement_refuses_under_active_admission():
    from code_forge.l1_supplement import Supplement

    grant = object.__new__(Supplement)
    grant.row = {"role": "qodo"}
    grant.claimed = False
    with review_send_admission(limits()) as ctl:
        result = grant.invoke({"qodo": "prompt"}, object())
    assert result.status == "refused" and result.pass_name == "qodo"
    assert result.document()["reviewCredit"] is False
    assert ctl.snapshot()["reserved"] == 0
