# SPDX-License-Identifier: Apache-2.0
"""Real 127.0.0.1 loopback verification for opt-in RealFalsifier timeouts ONLY:
- `falsify_timeout_s`: shared monotonic timeout budget across post-DNS socket sends,
  retries, backoff sleeps, continuations, and plain/audited reads within one `falsify()`
  call (note: synchronous OS DNS resolution via getaddrinfo is not preempted by socket timeouts).
- `falsify_idle_timeout_s`: socket idle read timeout on both plain and audited SSE/body streams.

Zero real model calls. Defaults off (0). No continuation/token/reasoning knobs touched.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import dataclasses
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

import pytest

import code_forge.llm_invoke as invoke
from code_forge.backend import BackendConfig
from code_forge.cli import _build_parser, _resolve_falsify_timeout_options
from code_forge.disposition import Disposition
from code_forge.errors import CliError
from code_forge.factories import build_falsifier
from code_forge.falsify_real import FalsificationObservation, RealFalsifier
from code_forge.invocation_send_audit import SendRequest
from code_forge.invocation_stream import WireCapture
from code_forge.state import StateFinding


def _loopback_base(port: int) -> str:
    return ":".join(("http", f"//127.0.0.1:{port}/v1"))


def _finding(fp: str = "fp-c23-timeouts") -> StateFinding:
    return StateFinding(
        id=fp,
        fingerprint=fp,
        source="L1",
        disposition=Disposition.CONFIRMED,
        file="src/pkg/worker.py",
        line_range=[12, 18],
        description="mutex left locked on early exception return",
    )


def _api_backend(port: int, **overrides) -> BackendConfig:
    base = {
        "name": "loopback-c23-timeouts",
        "type": "api",
        "model": "fixture-timeout-model",
        "format": "openai",
        "base_url": _loopback_base(port),
        "api_key_env": "LOCAL_C23_TIMEOUT_KEY",
        "max_tokens": 131072,
        "output_token_limit": 131072,
        "reasoning_effort": "high",
        "timeout_s": 2400,
    }
    base.update(overrides)
    return BackendConfig(**base)


def test_default_off_is_equivalent_to_baseline_over_loopback(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    wire_bodies: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            wire_bodies.append(json.loads(raw))
            payload = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": '{"verdict": "DISMISSED", "reasoning": "lock released in finally"}'
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 18, "completion_tokens": 12},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            shared_be = _api_backend(port)
            before = dataclasses.asdict(shared_be)
            falsifier = build_falsifier("real", backend=shared_be)
            assert isinstance(falsifier, RealFalsifier)
            assert falsifier._effective_backend() is shared_be
            verdict = falsifier.falsify(_finding())
        finally:
            srv.shutdown()

    assert verdict == Disposition.DISMISSED
    assert dataclasses.asdict(shared_be) == before
    assert len(wire_bodies) == 1
    assert wire_bodies[0]["max_tokens"] == 131072
    assert wire_bodies[0]["reasoning_effort"] == "high"
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None
    assert invoke._effective_idle_read_timeout_s() == 900


def test_1s_shared_budget_exhausts_during_retry_backoff_without_second_send(monkeypatch):
    """1-second budget case: attempt 1 spends ~0.35s and returns retryable 503;
    default ~2.0s retry backoff exceeds the remaining ~0.65s budget, so the call
    terminates at ~1.0s during backoff without issuing a 2nd network request,
    and when attempt 1 recorded usage in the ledger, exception attributes preserve it.
    """
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    monkeypatch.setattr(invoke.random, "uniform", lambda _a, _b: 0.0)
    sends = [0]

    class RunawayThenBackoffHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            sends[0] += 1
            time.sleep(0.35)
            # Retryable reasoning_runaway response that records usage (24 in, 512 out, 512 reasoning) into ledger
            payload = json.dumps(
                {
                    "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                    "usage": {
                        "prompt_tokens": 24,
                        "completion_tokens": 512,
                        "completion_tokens_details": {"reasoning_tokens": 512},
                    },
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    target = _finding("fp-1s-backoff-ledger")
    observed: list[FalsificationObservation] = []
    with ThreadingHTTPServer(("127.0.0.1", 0), RunawayThenBackoffHandler) as srv:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            shared_be = _api_backend(port, timeout_s=2400)
            frozen = dataclasses.asdict(shared_be)
            falsifier = RealFalsifier(
                backend=shared_be,
                observer=observed.append,
                falsify_timeout_s=1,
            )
            t0 = time.monotonic()
            with pytest.raises(invoke.SendDeadlineError) as caught:
                falsifier.falsify(target)
            elapsed = time.monotonic() - t0
        finally:
            srv.shutdown()

    err = caught.value
    assert sends[0] == 1
    assert 0.85 <= elapsed < 1.55, f"Expected ~1.0s backoff cutoff, got {elapsed:.3f}s"
    assert err.is_timeout is True
    assert err.retryable is False
    assert err.kind == "send_deadline"
    assert err.observed_usage is not None
    assert (err.observed_usage.input_tokens, err.observed_usage.output_tokens) == (24, 512)
    assert {"input_tokens", "output_tokens"} <= err.observed_usage.known_fields
    assert err.usage == err.observed_usage
    assert observed == []
    assert target.disposition == Disposition.CONFIRMED
    assert target.falsify_reasoning is None
    assert dataclasses.asdict(shared_be) == frozen


def test_shared_deadline_clamps_long_retry_after_header_sleep(monkeypatch):
    """When attempt 1 returns 503 with Retry-After: 12 under `falsify_timeout_s=1`,
    the retry backoff sleep is bounded by the 1.0s shared budget.
    """
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    sends = [0]

    class LongRetryAfterHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            sends[0] += 1
            err = b'{"error": "rate_limited"}'
            self.send_response(503)
            self.send_header("Retry-After", "12")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), LongRetryAfterHandler) as srv:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            shared_be = _api_backend(port, timeout_s=2400)
            falsifier = RealFalsifier(backend=shared_be, falsify_timeout_s=1)
            t0 = time.monotonic()
            with pytest.raises(invoke.SendDeadlineError) as caught:
                falsifier.falsify(_finding())
            elapsed = time.monotonic() - t0
        finally:
            srv.shutdown()

    assert caught.value.is_timeout is True
    assert caught.value.retryable is False
    assert sends[0] == 1
    assert 0.85 <= elapsed < 1.60


def test_second_request_receives_only_remaining_shared_budget_and_preserves_ledger_usage(
    monkeypatch,
):
    """Deterministic 2nd-request loopback case with fixed zero jitter:
    - `falsify_timeout_s=3` (total shared budget = 3.0s, while `shared_be.timeout_s=2400`).
    - Attempt 1 spends ~0.35s and returns a retryable `reasoning_runaway` with usage (31 in, 640 out, 640 reasoning).
    - Pinned backoff (`random.uniform -> 0.0`) sleeps deterministically for 2.00s (elapsed ~2.35s).
    - Attempt 2 DEFINITELY reaches the server, receives ONLY the remaining ~0.65s socket/read budget
      (recorded directly at urlopen entry AND verified by ~3.0s total elapsed when attempt 2 stalls 2.0s),
      and the raised timeout exception preserves `is_timeout=True`, `retryable=False`, and attempt 1's ledger usage.
    """
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    monkeypatch.setattr(invoke.random, "uniform", lambda _a, _b: 0.0)

    attempt_arrival_offsets: list[float] = []
    installed_urlopen_timeouts: list[float] = []
    real_urlopen = invoke.urllib.request.urlopen

    def tracking_urlopen(req, timeout=None, *args, **kwargs):
        if isinstance(timeout, (int, float)):
            installed_urlopen_timeouts.append(float(timeout))
        return real_urlopen(req, *args, timeout=timeout, **kwargs)

    monkeypatch.setattr(invoke.urllib.request, "urlopen", tracking_urlopen)
    release_attempt2 = threading.Event()
    t0_holder: list[float] = []

    class TwoAttemptSharedBudgetHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            attempt_arrival_offsets.append(time.monotonic() - t0_holder[0])
            if len(attempt_arrival_offsets) == 1:
                time.sleep(0.35)
                payload = json.dumps(
                    {
                        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                        "usage": {
                            "prompt_tokens": 31,
                            "completion_tokens": 640,
                            "completion_tokens_details": {"reasoning_tokens": 640},
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            # Attempt 2 stalls for up to 2.2s (would succeed if given a fresh 3.0s budget!)
            release_attempt2.wait(timeout=2.20)
            ok = json.dumps(
                {
                    "choices": [
                        {
                            "message": {"content": '{"verdict": "DISMISSED", "reasoning": "too late"}'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 31, "completion_tokens": 12},
                }
            ).encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(ok)))
                self.end_headers()
                self.wfile.write(ok)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    target = _finding("fp-2nd-req-remaining-budget")
    observed: list[FalsificationObservation] = []
    with ThreadingHTTPServer(("127.0.0.1", 0), TwoAttemptSharedBudgetHandler) as srv:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            shared_be = _api_backend(port, timeout_s=2400)
            frozen = dataclasses.asdict(shared_be)
            falsifier = RealFalsifier(
                backend=shared_be,
                observer=observed.append,
                falsify_timeout_s=3,
            )
            t0 = time.monotonic()
            t0_holder.append(t0)
            with pytest.raises(invoke.LLMInvokeError) as caught:
                falsifier.falsify(target)
            elapsed = time.monotonic() - t0
        finally:
            release_attempt2.set()
            srv.shutdown()

    err = caught.value
    # 1) Proof that attempt 2 definitely entered network after ~0.35s + 2.00s = ~2.35s
    assert len(attempt_arrival_offsets) == 2
    assert len(installed_urlopen_timeouts) == 2
    assert 2.80 <= installed_urlopen_timeouts[0] <= 3.0
    # 2) Proof that attempt 2 ONLY received the remaining ~0.65s budget (NOT a fresh 3.0s or 2400s!)
    assert 0.25 <= installed_urlopen_timeouts[1] <= 0.90, (
        f"Attempt 2 must receive only remaining shared budget, got {installed_urlopen_timeouts[1]:.3f}s"
    )
    assert 2.85 <= elapsed < 3.65, f"Whole falsify() shared 3s budget violated: {elapsed:.3f}s"
    # 3) Exception attributes & ledger-accounted usage preservation without fabricating a verdict
    assert err.is_timeout is True
    assert err.retryable is False
    assert err.observed_usage is not None
    assert (err.observed_usage.input_tokens, err.observed_usage.output_tokens) == (31, 640)
    assert {"input_tokens", "output_tokens"} <= err.observed_usage.known_fields
    assert err.usage == err.observed_usage
    assert observed == []
    assert target.disposition == Disposition.CONFIRMED
    assert target.falsify_reasoning is None
    assert dataclasses.asdict(shared_be) == frozen
    assert shared_be.timeout_s == 2400
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None


@pytest.mark.parametrize("with_host_audit", [False, True])
def test_plain_and_audited_sse_streams_both_enforce_idle_timeout_over_loopback(
    monkeypatch, with_host_audit
):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    release_server = threading.Event()
    sse_head = (
        "data: "
        + json.dumps({"choices": [{"delta": {"content": '{"verdict": '}, "finish_reason": None}]})
        + "\n\n"
    ).encode("utf-8")

    class HangingSseHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                self.wfile.write(sse_head)
                self.wfile.flush()
                release_server.wait(timeout=3.0)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    settled_outcomes: list[tuple[str, str | None]] = []

    class LoopbackHostAudit:
        strict = True

        def start_send(self, request: SendRequest):
            class _Attempt:
                def enter_send(self) -> bool:
                    return True

                def new_response(self, *, status, redirect_hop, deadline):
                    return WireCapture(
                        write=len,
                        warn=lambda _c: None,
                        limit_bytes=1048576,
                    )

                def finish(self, *, outcome, error_class, duration_s, usage) -> bool:
                    settled_outcomes.append((outcome, error_class))
                    return True

            return _Attempt()

        def warn(self, code: str) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), HangingSseHandler) as srv:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            shared_be = _api_backend(port, stream=True, timeout_s=2400)
            falsifier = RealFalsifier(backend=shared_be, falsify_idle_timeout_s=1)
            audit_obj = LoopbackHostAudit() if with_host_audit else None
            t0 = time.monotonic()
            with pytest.raises(invoke.LLMInvokeError) as caught:
                falsifier.falsify(_finding(), host_audit=audit_obj)
            elapsed = time.monotonic() - t0
        finally:
            release_server.set()
            srv.shutdown()

    assert caught.value.is_timeout is True
    assert 0.85 <= elapsed < 1.80, (
        f"Idle timeout failed on with_host_audit={with_host_audit}: {elapsed:.3f}s"
    )
    if with_host_audit:
        assert len(settled_outcomes) == 1
        assert settled_outcomes[0][0] != "ok"


def test_concurrent_workers_have_zero_contextvar_leakage_over_loopback(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    done_ev = (
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {"content": '{"verdict": "DISMISSED", "reasoning": "checked"}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 8},
            }
        )
        + "\n\ndata: [DONE]\n\n"
    ).encode("utf-8")

    class DelayedValidSseHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                self.wfile.write(b": keepalive-open\n\n")
                self.wfile.flush()
                time.sleep(1.35)
                self.wfile.write(done_ev)
                self.wfile.flush()
            except OSError:
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), DelayedValidSseHandler) as srv:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            shared_be = _api_backend(port, stream=True, timeout_s=2400)

            def _run_worker(idx: int) -> str:
                if idx % 2 == 0:
                    f_fast = RealFalsifier(backend=shared_be, falsify_idle_timeout_s=1)
                    try:
                        f_fast.falsify(_finding(f"fp-fast-{idx}"))
                        return "unexpected_ok"
                    except invoke.LLMInvokeError as exc:
                        return "timeout" if exc.is_timeout else "other_err"
                f_default = RealFalsifier(backend=shared_be)
                disp = f_default.falsify(_finding(f"fp-def-{idx}"))
                return disp.value

            with ThreadPoolExecutor(max_workers=4) as pool:
                outcomes = list(pool.map(_run_worker, range(4)))
        finally:
            srv.shutdown()

    assert outcomes == ["timeout", "DISMISSED", "timeout", "DISMISSED"]
    assert invoke._IDLE_READ_TIMEOUT_OVERRIDE.get() is None
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None


def test_timeout_never_fabricates_disposition_from_partial_verdict_bytes(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    release_server = threading.Event()
    tempting_partial = (
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {"content": '{"verdict": "DISMISSED", "reasoning": "almost complete"'},
                        "finish_reason": None,
                    }
                ]
            }
        )
        + "\n\n"
    ).encode("utf-8")

    class PartialVerdictHangHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                self.wfile.write(tempting_partial)
                self.wfile.flush()
                release_server.wait(timeout=3.0)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    observed: list[FalsificationObservation] = []
    target_finding = _finding("fp-no-fake-verdict")

    with ThreadingHTTPServer(("127.0.0.1", 0), PartialVerdictHangHandler) as srv:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            shared_be = _api_backend(port, stream=True, timeout_s=2400)
            falsifier = RealFalsifier(
                backend=shared_be,
                observer=observed.append,
                falsify_timeout_s=2,
                falsify_idle_timeout_s=1,
            )
            with pytest.raises(invoke.LLMInvokeError) as caught:
                falsifier.falsify(target_finding)
        finally:
            release_server.set()
            srv.shutdown()

    assert caught.value.is_timeout is True
    assert observed == []
    assert target_finding.disposition == Disposition.CONFIRMED
    assert target_finding.falsify_reasoning is None


def test_cli_and_env_only_expose_two_timeout_knobs_defaulting_to_off():
    parser = _build_parser()
    default_args = parser.parse_args(["review"])
    assert _resolve_falsify_timeout_options(default_args, {}) == {
        "falsify_timeout_s": 0,
        "falsify_idle_timeout_s": 0,
    }

    explicit_args = parser.parse_args(
        ["review", "--falsify-timeout-s", "180", "--falsify-idle-timeout-s", "60"]
    )
    assert _resolve_falsify_timeout_options(explicit_args, {}) == {
        "falsify_timeout_s": 180,
        "falsify_idle_timeout_s": 60,
    }
    assert _resolve_falsify_timeout_options(
        default_args,
        {"FORGE_FALSIFY_TIMEOUT_S": "240", "FORGE_FALSIFY_IDLE_TIMEOUT_S": "45"},
    ) == {
        "falsify_timeout_s": 240,
        "falsify_idle_timeout_s": 45,
    }

    with pytest.raises(CliError):
        _resolve_falsify_timeout_options(default_args, {"FORGE_FALSIFY_TIMEOUT_S": "-5"})
    with pytest.raises(SystemExit):
        parser.parse_args(["review", "--falsify-no-continuation"])
    with pytest.raises(SystemExit):
        parser.parse_args(["review", "--falsify-safety-ceiling", "4096"])


@pytest.mark.parametrize(
    "flag, env_key, field",
    [
        ("--falsify-timeout-s", "FORGE_FALSIFY_TIMEOUT_S", "falsify_timeout_s"),
        ("--falsify-idle-timeout-s", "FORGE_FALSIFY_IDLE_TIMEOUT_S", "falsify_idle_timeout_s"),
    ],
    ids=["shared", "idle"],
)
def test_timeout_options_reject_out_of_range_at_each_entry_point(flag, env_key, field):
    parser = _build_parser()
    review = parser.parse_args(["review"])
    message = "integer between 0 and 86400 seconds"
    for invalid in (-1, 86_401, 10**309):
        with pytest.raises(CliError, match=message):
            _resolve_falsify_timeout_options(parser.parse_args(["review", flag, str(invalid)]), {})
        with pytest.raises(CliError, match=message):
            _resolve_falsify_timeout_options(review, {env_key: str(invalid)})
        with pytest.raises(ValueError, match=message):
            RealFalsifier(**{field: invalid})

    for valid in (0, 86_400):
        args = parser.parse_args(["review", flag, str(valid)])
        assert _resolve_falsify_timeout_options(args, {env_key: "180"})[field] == valid
        assert _resolve_falsify_timeout_options(review, {env_key: str(valid)})[field] == valid
        assert getattr(RealFalsifier(**{field: valid}), "_" + field) == valid


def test_continuation_deadline_preserves_recorded_usage(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    monkeypatch.setattr(invoke, "_CONTINUE_DELAY_S", 5)
    sends = []

    class TruncationHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            sends.append(1)
            body = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": '{"ver',
                            },
                            "finish_reason": "length",
                        }
                    ],
                    "usage": {"prompt_tokens": 13, "completion_tokens": 19},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), TruncationHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            falsifier = RealFalsifier(backend=_api_backend(server.server_port), falsify_timeout_s=1)
            with pytest.raises(invoke.SendDeadlineError) as caught:
                falsifier.falsify(_finding())
        finally:
            server.shutdown()
            thread.join()

    assert len(sends) == 2
    assert caught.value.usage == caught.value.observed_usage
    assert (caught.value.usage.input_tokens, caught.value.usage.output_tokens) == (26, 38)
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None


@pytest.mark.parametrize("shared_deadline", [False, True])
def test_json_correction_timeout_accounts_for_initial_usage_once(monkeypatch, shared_deadline):
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    prompts = []

    def fake_openai(prompt, *args, **kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            return '{"verdict": invalid}', {
                "prompt_tokens": 23,
                "completion_tokens": 7,
                "_forge_finish_reason": "stop",
            }
        if shared_deadline:
            assert invoke._INVOKE_SHARED_DEADLINE.get() is not None
            raise invoke.SendDeadlineError()
        raise invoke.LLMInvokeError("read timed out", is_timeout=True)

    monkeypatch.setattr(invoke, "_invoke_openai", fake_openai)
    # Keep the test focused on the terminal settlement after correction is selected.
    monkeypatch.setattr(invoke, "_json_correction_prompt", lambda *args: "corrected prompt")
    error_type = invoke.SendDeadlineError if shared_deadline else invoke.LLMInvokeError

    with pytest.raises(error_type) as caught:
        RealFalsifier(backend=_api_backend(1), falsify_timeout_s=1 if shared_deadline else 0).falsify(
            _finding()
        )

    assert prompts[1:] == ["corrected prompt"]
    assert caught.value.is_timeout and not caught.value.retryable
    observed = caught.value.observed_usage
    assert observed is not None
    assert (observed.input_tokens, observed.output_tokens) == (23, 7)
    if shared_deadline:
        assert caught.value.usage == observed
        assert {"input_tokens", "output_tokens"} <= observed.known_fields
    else:
        assert caught.value.usage is None  # The dispatched correction might have cost tokens.


def test_vertex_shared_timeout_rejected_before_api_or_auth(monkeypatch):
    backend = _api_backend(1, format="vertex")
    calls = []

    def fake_api(prompt, backend, *args, **kwargs):
        calls.append(backend.format)
        return invoke.LLMResult(
            content={"verdict": "DISMISSED", "reasoning": "fixture"},
            usage=None,
            duration_s=0,
        )

    monkeypatch.setattr(invoke, "_invoke_api", fake_api)
    with pytest.raises(invoke.LLMInvokeError, match="not supported for Vertex") as caught:
        RealFalsifier(backend=backend, falsify_timeout_s=1).falsify(_finding())
    assert not caught.value.retryable and not caught.value.is_timeout
    assert calls == []
    assert RealFalsifier(backend=backend).falsify(_finding()) == Disposition.DISMISSED
    assert calls == ["vertex"]


def test_json_correction_loopback_read_timeout_keeps_only_observed_usage(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("LOCAL_C23_TIMEOUT_KEY", "dummy-key")
    prompts = []
    correction_headers_sent = threading.Event()
    release_response = threading.Event()

    class CorrectionsHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompts.append(request["messages"][0]["content"])
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if len(prompts) == 1:
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {"content": '{"verdict": invalid}'},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 23, "completion_tokens": 7},
                    }
                ).encode()
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_header("Content-Length", "20")
            self.end_headers()
            self.wfile.flush()
            correction_headers_sent.set()
            release_response.wait(timeout=10)

        def log_message(self, *args):
            pass

    observations = []
    finding = _finding()
    with ThreadingHTTPServer(("127.0.0.1", 0), CorrectionsHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            falsifier = RealFalsifier(
                backend=_api_backend(server.server_port),
                observer=observations.append,
                falsify_timeout_s=2,
            )
            with pytest.raises(invoke.LLMInvokeError) as caught:
                falsifier.falsify(finding)
        finally:
            release_response.set()
            server.shutdown()
            thread.join()

    assert len(prompts) == 2
    assert prompts[1].startswith(prompts[0] + "\n\nYour previous response ")
    assert correction_headers_sent.is_set()
    error = caught.value
    assert error.is_timeout and not error.retryable
    assert not isinstance(error, invoke.SendDeadlineError)
    assert error.observed_usage is not None
    assert (error.observed_usage.input_tokens, error.observed_usage.output_tokens) == (23, 7)
    assert error.usage is None
    assert observations == []
    assert finding.disposition == Disposition.CONFIRMED
