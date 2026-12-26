"""Real dispatch + shared acquisition, with simulated host settlement only."""

import dataclasses
import hashlib
import io
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from code_forge import invocation_io, invocation_send_audit, llm_invoke as invoke
from code_forge.backend import BackendConfig
from code_forge.invocation_buffered_capture import BufferedCaptureSession, SharedBufferedCaptureSession
from code_forge.invocation_io import IoLimits, process_audit_io
from code_forge.llm_invoke import AuditPersistenceError, LLMInvokeError


GOOD = '{"findings":[],"code_excerpts":[]}'
PARTIAL = '{"findings":['
BROKEN = '{"findings":[{"ok":true},,{"ok":false}]}'
FINDING = {"file": "a.py", "line": 1, "severity": "LOW", "description": "inspect"}
SHARED_DEADLINE_BY_CASE = {
    "audit": None,
    "shared": 103.0,
    "shared_tie": 105.0,
    "shared_policy_tie": 102.0,
    "shared_binding_tie": 101.0,
    "policy": 103.0,
    "binding": 103.0,
}


class Response(io.BytesIO):
    status = 200
    headers = {}

    def __init__(self, raw):
        super().__init__(raw)
        self.raw = raw
        self.reads = []

    def read(self, size=-1):
        self.reads.append(size)
        return super().read(size)

    def read1(self, size=-1):
        self.reads.append(size)
        return super().read1(size)


def reply(content=GOOD, *, finish="stop", stream=False, tokens=1):
    usage = {"prompt_tokens": tokens, "completion_tokens": tokens}
    if stream:
        event = {
            "choices": [
                {
                    "delta": {"reasoning_content": "private-thinking", "content": content},
                    "finish_reason": finish,
                }
            ],
            "usage": usage,
        }
        return Response(b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\nraw-tail")
    return Response(
        json.dumps(
            {
                "choices": [{"message": {"content": content}, "finish_reason": finish}],
                "usage": usage,
            }
        ).encode()
    )


def http_error(
    status=503,
    raw=b"provider failed",
    *,
    url="https://provider.invalid/v1/chat/completions",
    location=None,
):
    return urllib.error.HTTPError(
        url,
        status,
        "provider status",
        {} if location is None else {"location": location},
        Response(raw),
    )


class FakeAttempt:
    """True is a simulated host ACK, never a recorder qualification."""

    def __init__(self, host, request, number):
        self.host, self.request, self.number = host, request, number
        self.captured = None
        self.raw = bytearray()
        self.finished = False
        self.entered = False

    def enter_send(self):
        self.host.events.append(("entered", self.number))
        if self.host.enter_hook is not None:
            self.host.enter_hook()
        if self.number == self.host.fail_enter:
            raise OSError("private enter failure")
        self.entered = True
        return True

    def new_response(self, *, status, redirect_hop, deadline):
        assert self.captured is None
        self.host.events.append(("response", self.number, status, redirect_hop, deadline))
        if self.number == self.host.fail_response:
            raise OSError("private host failure")

        def write(data):
            if self.host.write_hook is not None:
                self.host.write_hook(data)
            if self.number == self.host.fail_write:
                raise OSError("private sink failure")
            self.raw.extend(data)
            return len(data)

        self.captured = self.host.session.new_capture(
            write=write,
            warn=self.host.warn,
            limit_bytes=8 * 1024 * 1024,
            action_deadline=deadline,
            chunk_bytes=128,
            strict=self.host.strict,
        )
        return self.captured

    def finish(self, **fields):
        assert not self.finished
        self.host.events.append(("finish", self.number, fields))
        if self.number == self.host.fail_finish:
            raise self.host.finish_error
        complete = (
            self.captured is None
            or self.captured.seal(interrupted=fields["outcome"] != "completed").complete
        )
        self.finished = True
        # Rejection of an incomplete body is simulated policy. Even a complete
        # capture here is not a real recorder ACK or proof of durable storage.
        return complete


class FakeHost:
    def __init__(self, session, *, strict=False):
        self.session, self.strict = session, strict
        self.attempts, self.requests, self.events, self.warnings = [], [], [], []
        self.fail_start = self.fail_response = self.fail_finish = self.fail_write = 0
        self.fail_enter = 0
        self.finish_error = OSError("private finish failure")
        self.write_hook = None
        self.start_hook = self.enter_hook = None

    def start_send(self, request):
        self.requests.append(request)
        number = len(self.requests)
        assert request.parent is None or request.parent.finished
        self.events.append(("start", number))
        if self.start_hook is not None:
            self.start_hook()
        if number == self.fail_start:
            raise OSError("private start failure")
        attempt = FakeAttempt(self, request, number)
        self.attempts.append(attempt)
        return attempt

    def warn(self, code):
        self.warnings.append(code)


@pytest.fixture
def host_factory(monkeypatch):
    monkeypatch.setattr(invocation_io, "_PROCESS", None)
    process = process_audit_io(limits=IoLimits(64, 65536, 512, 16), warn=lambda _: None)
    sessions = []

    def factory(**kwargs):
        session = SharedBufferedCaptureSession(
            process, buffer_bytes=4096, batch_bytes=512, max_delay=0, flush_timeout_s=0.2
        )
        sessions.append(session)
        return FakeHost(session, **kwargs)

    yield factory
    for session in sessions:
        session.close()
    process.close()
    if process._worker is not None:
        process._worker.join(2)
        assert not process._worker.is_alive()


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.setenv("TEST_SEND_KEY", "secret-auth-token")
    monkeypatch.setattr(invoke, "_CONTINUE_DELAY_S", 0)
    return BackendConfig(
        name="test-send",
        type="api",
        format="openai",
        model="unit",
        base_url="https://provider.invalid/v1",
        api_key_env="TEST_SEND_KEY",
        max_tokens=8,
        output_token_limit=64,
    )


def scripted(monkeypatch, responses, *, host=None):
    def forbidden(*_, **__):
        raise AssertionError("unexpected unaudited provider send")

    monkeypatch.setattr(invoke.urllib.request, "urlopen", forbidden)

    class Transport:
        def __init__(self):
            self.requests = []

        def open(self, request, *, timeout):
            self.requests.append((request, timeout))
            if host is not None:
                assert len(host.requests) >= len(self.requests)
            response = responses[len(self.requests) - 1]
            if isinstance(response, BaseException):
                raise response
            return response

    transport = Transport()
    monkeypatch.setattr(invocation_send_audit.urllib.request, "build_opener", lambda *_: transport)
    return transport


def scenario(name):
    if name == "initial":
        return [reply()], ["initial"]
    if name == "retry":
        return [http_error(), reply()], ["initial", "retry"]
    if name == "correction":
        return [reply(BROKEN), reply()], ["initial", "correction"]
    if name == "continuation":
        return [reply(PARTIAL, finish="length"), reply('],"code_excerpts":[]}')], [
            "initial",
            "continuation",
        ]
    if name == "headroom":
        return [reply(PARTIAL, finish="length"), reply("nonsense"), reply("nonsense"), reply()], [
            "initial",
            "continuation",
            "continuation",
            "headroom",
        ]
    if name == "excerpt_repair":
        first = json.dumps({"findings": [FINDING]})
        second = json.dumps({"findings": [FINDING], "code_excerpts": [{"file": "a.py", "content": "x"}]})
        return [reply(first), reply(second)], ["initial", "excerpt_repair"]
    raise AssertionError(name)


@pytest.mark.parametrize(
    "name", ["initial", "retry", "correction", "continuation", "headroom", "excerpt_repair"]
)
def test_real_public_dispatch_propagates_each_actual_send(monkeypatch, host_factory, backend, name):
    host = host_factory()
    responses, causes = scenario(name)
    expected_raw = [
        item.fp.raw if isinstance(item, urllib.error.HTTPError) else item.raw for item in responses
    ]
    transport = scripted(monkeypatch, responses, host=host)

    def forbidden_serial_worker(_self):
        pytest.fail("old serial buffered worker was started")

    monkeypatch.setattr(BufferedCaptureSession, "_run", forbidden_serial_worker)
    result = invoke.llm_invoke(
        "review actual prompt",
        backend,
        timeout_s=3,
        max_attempts=5,
        initial_delay_s=0,
        host_audit=host,
    )
    assert isinstance(result.content, dict)
    assert [item.cause for item in host.requests] == causes
    assert len(transport.requests) == len(host.attempts) == len(causes)
    assert len({id(item.captured) for item in host.attempts}) == len(causes)
    assert [bytes(item.raw) for item in host.attempts] == expected_raw
    for number, (attempt, (request, _timeout)) in enumerate(
        zip(host.attempts, transport.requests, strict=True)
    ):
        assert attempt.entered and attempt.finished and attempt.captured.seal().complete
        assert attempt.request.parent is (host.attempts[number - 1] if number else None)
        expected = hashlib.sha256(
            request.get_method().encode() + b"\0" + request.full_url.encode() + b"\0" + request.data
        ).hexdigest()
        assert attempt.request.request_digest == expected
        assert attempt.request.request_bytes == len(request.data)
        assert "secret-auth-token" not in repr(attempt.request)
        assert "review actual prompt" not in repr(attempt.request)


@pytest.mark.parametrize(
    "name,fail_at",
    [
        ("initial", 1),
        ("correction", 2),
        ("continuation", 2),
        ("headroom", 4),
        ("excerpt_repair", 2),
    ],
)
@pytest.mark.parametrize("failure", ["start", "finish"])
def test_strict_audit_error_escapes_every_recovery_without_extra_send(
    monkeypatch, host_factory, backend, name, fail_at, failure
):
    host = host_factory(strict=True)
    setattr(host, "fail_" + failure, fail_at)
    responses, _ = scenario(name)
    transport = scripted(monkeypatch, responses + [reply()] * 5)
    with pytest.raises(AuditPersistenceError) as caught:
        invoke.llm_invoke("p", backend, timeout_s=3, max_attempts=5, initial_delay_s=0, host_audit=host)
    assert caught.value.kind == "audit_persistence_error" and not caught.value.retryable
    assert len(transport.requests) == fail_at - (failure == "start")
    assert "private" not in str(caught.value)


def test_default_failure_warns_and_keeps_result_and_provider_call_count(
    monkeypatch, host_factory, backend
):
    host = host_factory()
    host.fail_start = 1
    transport = scripted(monkeypatch, [reply(BROKEN), reply()])
    result = invoke._invoke_api("p", backend, 3, initial_delay_s=0, host_audit=host)
    assert result.content["findings"] == []
    assert len(transport.requests) == 2 and len(host.requests) == 1
    assert host.warnings == ["audit_send_unavailable"]


@pytest.mark.parametrize("primary", [ValueError("parser primary"), MemoryError("fatal primary")])
def test_settlement_never_replaces_parser_or_fatal_primary(monkeypatch, host_factory, backend, primary):
    host = host_factory(strict=True)
    host.fail_finish = 1
    host.finish_error = MemoryError("secondary settlement")
    scripted(monkeypatch, [reply()])

    def broken(*_):
        raise primary

    monkeypatch.setattr(invoke, "_parse_response_body", broken)
    with pytest.raises(type(primary)) as caught:
        invoke._invoke_api("p", backend, 3, host_audit=host)
    assert caught.value is primary


def test_http_primary_survives_capture_and_settlement_failure_without_strict_retry(
    monkeypatch, host_factory, backend
):
    host = host_factory(strict=True)
    host.fail_response = host.fail_finish = 1
    host.finish_error = MemoryError("secondary settlement")
    primary = http_error()
    transport = scripted(monkeypatch, [primary, reply()])
    with pytest.raises(LLMInvokeError) as caught:
        invoke._invoke_api("p", backend, 3, initial_delay_s=0, host_audit=host)
    assert caught.value.__cause__ is primary
    assert caught.value.exit_code == 503 and caught.value.retryable
    assert len(transport.requests) == 1


def test_cap_and_breaker_skips_do_not_create_send_records(monkeypatch, host_factory, backend):
    host = host_factory()
    transport = scripted(monkeypatch, [])
    scope = invocation_send_audit.SendAuditScope(host)
    assert (
        invoke._retry_with_more_headroom(
            "p",
            dataclasses.replace(backend, output_token_limit=0),
            "key",
            3,
            None,
            _audit_scope=scope,
        )
        is None
    )
    breaker = invoke.TruncationBreaker(threshold=1)
    with pytest.raises(invoke.TruncationBreakerError):
        breaker.record_truncation()
    with pytest.raises(invoke.TruncationBreakerError):
        invoke._invoke_api("p", backend, 3, continuation_breaker=breaker, host_audit=host)
    assert not host.requests and not transport.requests


@pytest.mark.parametrize("kind", ["audit_persistence_error", "send_deadline"])
def test_provider_kind_string_cannot_become_typed_strict_host_failure(monkeypatch, backend, kind):
    provider = LLMInvokeError("provider selected label", kind=kind, retryable=False)

    def fail(*_, **__):
        raise provider

    monkeypatch.setattr(invoke, "_invoke_openai", fail)
    assert invoke._retry_with_more_headroom("p", backend, "key", 3, None) is None
    parsed = {"findings": [FINDING]}
    assert invoke._repair_missing_excerpts(parsed, "p", backend, 3)[0] is parsed


@pytest.mark.parametrize("stream", [False, True])
def test_local_http_redirect_hops_are_distinct_and_settled_before_next_send(
    host_factory, backend, stream
):
    host = host_factory(strict=True)
    final = reply(stream=stream).raw
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            requests.append(
                (self.command, self.path, self.rfile.read(int(self.headers["Content-Length"])))
            )
            self.send_response(302)
            self.send_header("Location", "/final?private-query")
            self.end_headers()
            self.wfile.write(b"redirect-private-body")

        def do_GET(self):
            assert host.attempts[0].finished
            requests.append((self.command, self.path, b""))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(final)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        configured = dataclasses.replace(
            backend, base_url=f"http://127.0.0.1:{server.server_port}/v1", stream=stream
        )
        result = invoke._invoke_api("p", configured, 3, host_audit=host)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)
    assert result.content["findings"] == []
    assert [item.cause for item in host.requests] == ["initial", "redirect"]
    assert [item.method for item in host.requests] == ["POST", "GET"]
    assert host.requests[0].deadline == host.requests[1].deadline
    assert host.requests[1].parent is host.attempts[0]
    assert [bytes(item.raw) for item in host.attempts] == [b"redirect-private-body", final]
    assert len(requests) == len(host.attempts) == 2
    assert host.requests[0].request_digest != host.requests[1].request_digest
    assert all(item.captured.seal().complete for item in host.attempts)
    assert not host.warnings


def test_refused_redirect_final_body_is_captured_once_and_never_followed(
    monkeypatch, host_factory, backend
):
    host = host_factory()
    primary = http_error(302, b"refused-body", location="https://other.invalid/private?secret")
    transport = scripted(monkeypatch, [primary])
    with pytest.raises(LLMInvokeError) as caught:
        invoke._invoke_api("p", backend, 3, host_audit=host)
    assert caught.value.__cause__ is primary and caught.value.exit_code == 302
    assert len(transport.requests) == len(host.attempts) == 1
    assert bytes(host.attempts[0].raw) == b"refused-body"
    responses = [event for event in host.events if event[0] == "response"]
    assert len(responses) == 1 and responses[0][3].decision == "redirect_cross_origin_refused"
    assert "secret" not in repr(responses[0][3])


@pytest.mark.parametrize("strict", [False, True])
def test_real_stream_write_failure_default_continues_strict_never_retries(
    monkeypatch, host_factory, backend, strict
):
    host = host_factory(strict=strict)
    host.fail_write = 1
    transport = scripted(monkeypatch, [reply(stream=True), reply(stream=True)])
    configured = dataclasses.replace(backend, stream=True)
    if strict:
        with pytest.raises(AuditPersistenceError):
            invoke._invoke_api("p", configured, 2, initial_delay_s=0, host_audit=host)
    else:
        assert invoke._invoke_api("p", configured, 2, host_audit=host).content["findings"] == []
    assert len(transport.requests) == len(host.requests) == 1
    assert host.warnings and host.attempts[0].captured.seal().failed


def test_real_strict_stream_waits_for_shared_writer_ack_before_parser(
    monkeypatch, host_factory, backend
):
    host = host_factory(strict=True)
    entered, release, parsed = threading.Event(), threading.Event(), threading.Event()
    original = invoke._sse_data_payload

    def write(_):
        entered.set()
        assert release.wait(2)

    def decode(line):
        parsed.set()
        return original(line)

    host.write_hook = write
    monkeypatch.setattr(invoke, "_sse_data_payload", decode)
    scripted(monkeypatch, [reply(stream=True)])
    results = []

    def run():
        try:
            results.append(
                invoke._invoke_api("p", dataclasses.replace(backend, stream=True), 3, host_audit=host)
            )
        except BaseException as error:  # noqa: BLE001 - assert exact threaded outcome
            results.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(1)
        assert not parsed.is_set()
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive() and len(results) == 1
    assert isinstance(results[0], invoke.LLMResult)
    assert parsed.is_set() and b"private-thinking" in host.attempts[0].raw


@pytest.mark.parametrize("strict", [False, True])
def test_real_stream_unknown_late_write_never_upgrades_or_retries(
    monkeypatch, host_factory, backend, strict
):
    host = host_factory(strict=strict)
    entered, release = threading.Event(), threading.Event()

    def write(_):
        entered.set()
        assert release.wait(3)

    host.write_hook = write
    transport = scripted(monkeypatch, [reply(stream=True), reply(stream=True)])
    configured = dataclasses.replace(backend, stream=True)
    try:
        if strict:
            with pytest.raises(LLMInvokeError) as caught:
                invoke._invoke_api("p", configured, 1, initial_delay_s=0, host_audit=host)
            # The transport's absolute read deadline can win the race with the
            # strict writer deadline. Keep that primary instead of relabeling it.
            assert isinstance(caught.value, AuditPersistenceError) or caught.value.is_timeout
            assert not caught.value.retryable
        else:
            result = invoke._invoke_api("p", configured, 2, host_audit=host)
            assert result.content["findings"] == []
        assert entered.is_set()
        capture = host.attempts[0].captured
        snapshot = capture.seal()
        assert snapshot.write_uncertain and snapshot.accepted_bytes == 0 and not snapshot.complete
        process = host.session._io
        worker = process._worker
        assert process.unavailable and process.retained_bytes > 0
    finally:
        release.set()
    with process._condition:
        assert process._condition.wait_for(lambda: process._running is None, timeout=1)
    assert capture.seal() is snapshot and snapshot.accepted_bytes == 0
    assert process.unavailable and process._worker is worker and process.retained_bytes == 0
    assert len(transport.requests) == 1


@pytest.mark.parametrize("max_attempts", [1, 5])
def test_redirect_hard_limit_is_ten_independently_of_provider_attempt_budget(
    monkeypatch, host_factory, backend, max_attempts
):
    host = host_factory(strict=True)
    responses = [
        http_error(302, f"hop-{index}".encode(), location=f"/hop-{index + 1}") for index in range(11)
    ]
    transport = scripted(monkeypatch, responses)
    with pytest.raises(LLMInvokeError) as caught:
        invoke._invoke_api("p", backend, 3, max_attempts=max_attempts, host_audit=host)
    assert caught.value.exit_code == 302 and not caught.value.retryable
    assert len(transport.requests) == len(host.requests) == 11
    assert [item.cause for item in host.requests] == ["initial"] + ["redirect"] * 10
    assert host.events[-2][3].decision == "redirect_limit_reached"
    assert all(bytes(item.raw) == f"hop-{i}".encode() for i, item in enumerate(host.attempts))
    assert all(item.finished for item in host.attempts)


def test_request_digest_binds_method_endpoint_and_body_without_retaining_url(host_factory):
    host = host_factory()
    scope = invocation_send_audit.SendAuditScope(host)
    variations = [
        ("GET", "https://unit.invalid/a?secret-one", None),
        ("GET", "https://unit.invalid/b?secret-two", None),
        ("POST", "https://unit.invalid/a?secret-one", b""),
        ("POST", "https://unit.invalid/a?secret-one", b"private-prompt"),
    ]
    for method, url, body in variations:
        request = urllib.request.Request(url, data=body, method=method)  # noqa: S310 - fixed HTTPS test inputs
        scope.start(
            request, cause="initial", backend_name="unit", model="unit", deadline=time.monotonic() + 1
        )
    assert len({item.request_digest for item in host.requests}) == len(variations)
    assert "secret-" not in repr(host.requests) and "private-prompt" not in repr(host.requests)
    assert all(
        set(vars(item))
        == {
            "cause",
            "parent",
            "request_digest",
            "request_bytes",
            "method",
            "backend_name",
            "model",
            "deadline",
        }
        for item in host.requests
    )


def test_nonbool_finish_result_cannot_grant_settled_parent(monkeypatch, host_factory, backend):
    host = host_factory(strict=True)
    scripted(monkeypatch, [reply()])
    monkeypatch.setattr(FakeAttempt, "finish", lambda self, **fields: {"admitted": True})
    with pytest.raises(AuditPersistenceError):
        invoke._invoke_api("p", backend, 3, host_audit=host)
    assert len(host.requests) == 1 and host.requests[0].parent is None


@pytest.mark.parametrize("strict", [False, True])
def test_warning_callback_failure_cannot_replace_policy_result(
    monkeypatch, host_factory, backend, strict
):
    host = host_factory(strict=strict)
    host.fail_start = 1
    scripted(monkeypatch, [reply()])

    def broken(_):
        raise RuntimeError("private warning failure")

    host.warn = broken
    if strict:
        with pytest.raises(AuditPersistenceError):
            invoke._invoke_api("p", backend, 3, host_audit=host)
    else:
        assert invoke._invoke_api("p", backend, 3, host_audit=host).content["findings"] == []


def test_two_public_calls_have_independent_scopes_on_one_shared_worker(
    monkeypatch, host_factory, backend
):
    hosts = [host_factory(strict=True), host_factory(strict=True)]
    barrier = threading.Barrier(2)

    class Transport:
        def open(self, request, *, timeout):
            barrier.wait(1)
            return reply(stream=True)

    monkeypatch.setattr(invocation_send_audit.urllib.request, "build_opener", lambda *_: Transport())
    results = []

    def run(host):
        try:
            results.append(
                invoke.llm_invoke(
                    "p", dataclasses.replace(backend, stream=True), timeout_s=3, host_audit=host
                )
            )
        except BaseException as error:  # noqa: BLE001 - assert exact threaded outcome
            results.append(error)

    threads = [threading.Thread(target=run, args=(host,)) for host in hosts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2)
    assert not any(thread.is_alive() for thread in threads)
    assert len(results) == 2 and all(isinstance(item, invoke.LLMResult) for item in results)
    assert all(len(host.requests) == 1 and host.requests[0].parent is None for host in hosts)
    assert hosts[0].session._io._worker is hosts[1].session._io._worker


@pytest.mark.parametrize("helper", ["continuation", "headroom", "excerpt_repair", "spent"])
@pytest.mark.parametrize("stop_type", ["AuditPersistenceError", "SendDeadlineError"])
def test_typed_audit_primary_identity_survives_recovery_boundaries(
    monkeypatch, backend, helper, stop_type
):
    primary = getattr(invoke, stop_type)()
    calls = []
    truncated = invoke._TruncatedResponse(
        "cut",
        content=PARTIAL,
        usage_data={"prompt_tokens": 1, "completion_tokens": 1},
        resolved_cap=8,
        kind="truncated",
        retryable=False,
    )

    def fail(*_, **__):
        calls.append("recovery")
        raise primary

    if helper == "spent":

        def initial(*_, **__):
            calls.append("initial")
            raise truncated

        monkeypatch.setattr(invoke, "_invoke_openai", initial)

        def spent(*_, **__):
            raise primary

        monkeypatch.setattr(invoke, "_continue_truncated", spent)

        def operation():
            return invoke._invoke_api("p", backend, 3)
    else:
        monkeypatch.setattr(invoke, "_invoke_openai", fail)
        operations = {
            "continuation": lambda: invoke._continue_truncated("p", backend, "key", 3, truncated, None),
            "headroom": lambda: invoke._retry_with_more_headroom("p", backend, "key", 3, None),
            "excerpt_repair": lambda: invoke._repair_missing_excerpts(
                {"findings": [FINDING]}, "p", backend, 3
            ),
        }
        operation = operations[helper]
    with pytest.raises(type(primary)) as caught:
        operation()
    assert caught.value is primary and len(calls) == 1


def test_nonstream_read_primary_is_not_replaced_by_fatal_capture_seal():
    primary = ValueError("read primary")

    class Capture:
        def chunks(self, *_args, **_kwargs):
            raise primary

        def seal(self, **_):
            raise MemoryError("secondary seal")

    with pytest.raises(ValueError) as caught:
        invoke._read_captured_body(Response(b""), time.monotonic() + 1, "unit", Capture())
    assert caught.value is primary


def test_http_primary_survives_fatal_shared_write(monkeypatch, host_factory, backend):
    host = host_factory(strict=True)

    def fatal_write(_):
        raise MemoryError("audit write fatal")

    host.write_hook = fatal_write
    primary = http_error()
    transport = scripted(monkeypatch, [primary, reply()])
    with pytest.raises(LLMInvokeError) as caught:
        invoke._invoke_api("p", backend, 3, initial_delay_s=0, host_audit=host)
    assert caught.value.__cause__ is primary and caught.value.exit_code == 503
    assert caught.value.retryable and len(transport.requests) == 1


@pytest.mark.parametrize("changes", [{"type": "cli"}, {"format": "anthropic"}, {"format": "vertex"}])
def test_unwired_formats_refuse_explicit_audit_without_claiming_coverage(host_factory, backend, changes):
    host = host_factory()
    with pytest.raises(ValueError, match="OpenAI API only"):
        invoke.llm_invoke("p", dataclasses.replace(backend, **changes), host_audit=host)
    assert not host.requests


@pytest.mark.parametrize(
    "name,fail_at",
    [
        ("initial", 1),
        ("correction", 2),
        ("continuation", 2),
        ("headroom", 4),
        ("excerpt_repair", 2),
    ],
)
def test_strict_secondary_failure_stops_without_mutating_any_primary_fields(
    monkeypatch, host_factory, backend, name, fail_at
):
    host = host_factory(strict=True)
    host.fail_finish = fail_at
    host.finish_error = MemoryError("secondary host fatal")
    responses, _ = scenario(name)
    transport = scripted(monkeypatch, responses + [reply()] * 4)
    primary = LLMInvokeError(
        "provider primary",
        exit_code=503,
        stderr="safe diagnostic",
        duration_s=1.5,
        is_timeout=False,
        retryable=True,
        retry_after=7,
        kind="conn",
        usage=invoke.Usage(2, 3),
        observed_usage=invoke.Usage(4, 5),
    )
    primary.__cause__ = ValueError("existing primary cause")
    fields, args, cause = dict(vars(primary)), primary.args, primary.__cause__
    original, observed = invoke._check_body_error, []

    def check(data, configured):
        observed.append(data)
        if len(observed) == fail_at:
            raise primary
        return original(data, configured)

    monkeypatch.setattr(invoke, "_check_body_error", check)
    with pytest.raises(LLMInvokeError) as caught:
        invoke.llm_invoke("p", backend, timeout_s=3, max_attempts=5, initial_delay_s=0, host_audit=host)
    assert caught.value is primary
    assert vars(primary) == fields and primary.args == args and primary.__cause__ is cause
    assert primary.retryable is True and len(transport.requests) == fail_at


@pytest.mark.parametrize("late_phase", ["failed_admission", "admission", "entered"])
def test_expired_host_control_budget_never_enters_network(
    monkeypatch, host_factory, backend, late_phase
):
    from code_forge import invocation_redirect

    clock = [10.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None)
    for module in (invoke, invocation_send_audit, invocation_redirect):
        monkeypatch.setattr(module, "time", fake_time)
    host = host_factory()

    def consume_budget():
        clock[0] = 14.0

    if late_phase == "entered":
        host.enter_hook = consume_budget
    else:
        host.start_hook = consume_budget
        if late_phase == "failed_admission":
            host.fail_start = 1
    transport = scripted(monkeypatch, [reply()])
    with pytest.raises(LLMInvokeError) as caught:
        invoke._invoke_api(
            "p", backend, 3, max_attempts=3, retry_timeout=True, initial_delay_s=0, host_audit=host
        )
    assert caught.value.is_timeout and not caught.value.retryable
    assert not transport.requests, "expired host control still entered provider open"
    assert len(host.requests) == 1 and host.requests[0].deadline == 13.0
    if late_phase == "failed_admission":
        assert not host.attempts
    else:
        attempt = host.attempts[0]
        assert attempt.finished and attempt.captured is None
        assert attempt.entered is (late_phase == "entered")
        fields = host.events[-1][2]
        assert fields["outcome"] == "failed"
        assert fields["error_class"] == "SendDeadlineBeforeNetwork"


def test_network_timeout_is_recomputed_after_both_host_controls(monkeypatch, host_factory, backend):
    from code_forge import invocation_redirect

    clock = [10.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None)
    for module in (invoke, invocation_send_audit, invocation_redirect):
        monkeypatch.setattr(module, "time", fake_time)
    host = host_factory()
    host.start_hook = lambda: clock.__setitem__(0, 10.5)
    host.enter_hook = lambda: clock.__setitem__(0, 11.0)
    transport = scripted(monkeypatch, [urllib.error.URLError("controlled transport")])
    with pytest.raises(LLMInvokeError):
        invoke._invoke_api("p", backend, 3, max_attempts=1, host_audit=host)
    assert transport.requests[0][1] == 2.0
    assert host.requests[0].deadline == 13.0 and host.attempts[0].entered


def test_strict_continuation_truncation_primary_escapes_before_usage_breaker_or_sleep(
    monkeypatch, host_factory, backend
):
    host = host_factory(strict=True)
    host.fail_finish = 2
    transport = scripted(
        monkeypatch,
        [
            reply(PARTIAL, finish="length"),
            reply('{"findings":[{"file":', finish="length"),
            reply(),
        ],
    )
    real_core, primaries, sleeps = invoke._invoke_openai_impl, [], []

    def observe(*args, **kwargs):
        try:
            return real_core(*args, **kwargs)
        except invoke._TruncatedResponse as error:
            primaries.append((error, dict(vars(error)), error.args, error.__cause__))
            raise

    monkeypatch.setattr(invoke, "_invoke_openai_impl", observe)
    monkeypatch.setattr(invoke, "time", SimpleNamespace(monotonic=time.monotonic, sleep=sleeps.append))
    breaker = invoke.TruncationBreaker(threshold=10)
    with pytest.raises(LLMInvokeError) as caught:
        invoke._invoke_api(
            "p", backend, 3, continuation_breaker=breaker, initial_delay_s=0, host_audit=host
        )
    primary, fields, args, cause = primaries[1]
    assert caught.value is primary
    assert vars(primary) == fields and primary.args == args and primary.__cause__ is cause
    assert breaker.count == 1 and not sleeps and len(transport.requests) == 2


@pytest.mark.parametrize("strict", [False, True])
def test_enter_control_failure_keeps_default_send_but_stops_strict(
    monkeypatch, host_factory, backend, strict
):
    host = host_factory(strict=strict)
    host.fail_enter = 1
    transport = scripted(monkeypatch, [reply()])
    if strict:
        with pytest.raises(AuditPersistenceError):
            invoke._invoke_api("p", backend, 3, host_audit=host)
        assert not transport.requests
    else:
        assert invoke._invoke_api("p", backend, 3, host_audit=host).content["findings"] == []
        assert len(transport.requests) == 1
    assert host.warnings == ["audit_send_unavailable"]
    assert not host.attempts[0].entered and host.attempts[0].captured is None


def test_strict_breaker_subclass_primary_does_not_acquire_new_usage_fields(
    monkeypatch, host_factory, backend
):
    scope = invocation_send_audit.SendAuditScope(host_factory(strict=True))
    primary = invoke.TruncationBreakerError(10, 10)
    fields, args, cause = dict(vars(primary)), primary.args, primary.__cause__
    truncated = invoke._TruncatedResponse(
        "cut",
        content=PARTIAL,
        usage_data={"prompt_tokens": 1, "completion_tokens": 1},
        resolved_cap=8,
        kind="truncated",
        retryable=False,
    )

    def fail(*_, **__):
        scope.disabled = True
        raise primary

    monkeypatch.setattr(invoke, "_invoke_openai", fail)
    breaker = invoke.TruncationBreaker(threshold=10)
    with pytest.raises(invoke.TruncationBreakerError) as caught:
        invoke._continue_truncated(
            "p", backend, "key", 3, truncated, None, breaker=breaker, _audit_scope=scope
        )
    assert caught.value is primary
    assert vars(primary) == fields and primary.args == args and primary.__cause__ is cause
    assert breaker.count == 1


@pytest.mark.parametrize("retry_timeout", [False, True])
def test_ordinary_network_timeout_keeps_existing_retry_timeout_policy(
    monkeypatch, host_factory, backend, retry_timeout
):
    host = host_factory()
    primary = TimeoutError("ordinary provider timeout")
    transport = scripted(monkeypatch, [primary, reply()])
    if retry_timeout:
        assert (
            invoke._invoke_api(
                "p", backend, 3, max_attempts=3, retry_timeout=True, initial_delay_s=0, host_audit=host
            ).content["findings"]
            == []
        )
        assert len(transport.requests) == 2
        assert [request.cause for request in host.requests] == ["initial", "retry"]
    else:
        with pytest.raises(LLMInvokeError) as caught:
            invoke._invoke_api("p", backend, 3, max_attempts=3, host_audit=host)
        assert caught.value.__cause__ is primary and caught.value.is_timeout
        assert not caught.value.retryable and len(transport.requests) == 1


def test_audited_l1_distinguishes_send_deadline_from_network_timeout(
    monkeypatch, host_factory, backend, tmp_path, capsys
):
    from code_forge import invocation_redirect
    from code_forge.factories import build_l1_provider
    from code_forge.invocation_review import OrdinaryReviewAudit
    from code_forge.state import Mode, Verdict, load_state
    from tests._outside_gate import outside_gate_root
    from tests.test_per_pass_usage import DIFF, ROLES, make_machine, resolved

    clock = [10.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None)
    for module in (invoke, invocation_send_audit, invocation_redirect):
        monkeypatch.setattr(module, "time", fake_time)
    monkeypatch.setenv("FORGE_L1_SERIAL", "1")
    hosts = {role: host_factory() for role in ROLES}
    for host in hosts.values():
        host.strict_failed = False
    hosts["qodo"].start_hook = lambda: clock.__setitem__(0, 14.0)
    review = OrdinaryReviewAudit(source=DIFF, environ={})
    fake_host = SimpleNamespace(
        scope=lambda *, pass_name, **_: hosts[pass_name], finalize=lambda **_: None
    )
    monkeypatch.setattr(review, "_open_host", lambda: fake_host)
    network_timeout = TimeoutError("fixture socket timeout")
    transport = scripted(monkeypatch, [network_timeout, TimeoutError("fixture sibling timeout")])

    original_invoke, errors = invoke.llm_invoke, []

    def observe(*args, **kwargs):
        try:
            return original_invoke(*args, **kwargs)
        except LLMInvokeError as error:
            errors.append(error)
            raise

    monkeypatch.setattr(invoke, "llm_invoke", observe)
    backend = dataclasses.replace(backend, timeout_s=3)
    provider = build_l1_provider("real", resolved(), backend=backend, max_attempts=3)
    machine = make_machine(tmp_path, provider)
    machine.mode = Mode.CI
    machine.test_config_root = outside_gate_root(tmp_path)
    machine.invocation_audit = review
    machine._state.env_manifest = {}
    assert machine.run() is Verdict.FAIL
    review.finalize()

    assert [type(error) for error in errors] == [
        invoke.SendDeadlineError,
        LLMInvokeError,
        LLMInvokeError,
    ]
    assert isinstance(errors[0].__cause__, invocation_send_audit.SendDeadlineBeforeNetwork)
    assert errors[1].__cause__ is network_timeout
    assert all(error.is_timeout and not error.retryable for error in errors)
    assert [len(host.requests) for host in hosts.values()] == [1, 1, 1]
    assert [host.attempts[0].entered for host in hosts.values()] == [False, True, True]
    assert all(host.attempts[0].finished for host in hosts.values())
    assert hosts["qodo"].events[-1][2]["error_class"] == "SendDeadlineBeforeNetwork"
    assert hosts["expert"].events[-1][2]["error_class"] == "TimeoutError"
    assert len(transport.requests) == 2

    state = load_state(tmp_path / ".code-forge" / "state.json")
    assert state.verdict is Verdict.FAIL and not state.converged
    findings = {finding.id: finding for finding in state.findings}
    for role, kind in zip(ROLES, ("send_deadline", None, None), strict=True):
        finding = findings[f"l1-{role}-invoke-fail"]
        assert finding.description == "L1 invoke failed: test-send: provider request timed out"
        assert finding.is_timeout and finding.provider_failure["kind"] == kind
        assert finding.provider_failure["stderr"] is None
    output = capsys.readouterr()
    assert output.out == "" and "fixture socket timeout" not in output.err
    assert [line for line in output.err.splitlines() if line.startswith("code-forge: L1 pass ")] == [
        "code-forge: L1 pass 'qodo' failed: send deadline expired before this attempt entered network I/O",
        "code-forge: L1 pass 'expert' failed: provider request timed out",
        "code-forge: L1 pass 'adversarial' failed: provider request timed out",
    ]


@pytest.mark.parametrize(
    "name,late_at",
    [("initial", 1), ("correction", 2), ("continuation", 2), ("headroom", 4), ("excerpt_repair", 2)],
)
def test_all_actual_send_paths_normalize_late_admission_without_recovery(
    monkeypatch, host_factory, backend, name, late_at
):
    from code_forge import invocation_redirect

    host = host_factory()
    responses, _ = scenario(name)
    transport = scripted(monkeypatch, responses + [reply()] * 4)
    skew = [0.0]
    real_monotonic = time.monotonic
    fake_time = SimpleNamespace(monotonic=lambda: real_monotonic() + skew[0], sleep=lambda _: None)
    for module in (invoke, invocation_send_audit, invocation_redirect):
        monkeypatch.setattr(module, "time", fake_time)

    def late_admission():
        if len(host.requests) == late_at:
            skew[0] = 4.0

    host.start_hook = late_admission
    raw_errors, normalized = [], []
    original_open = invocation_send_audit.OpenAiSendTransport.open
    original_dispatch = invoke._invoke_openai

    def observe_open(*args, **kwargs):
        try:
            return original_open(*args, **kwargs)
        except invocation_send_audit.SendDeadlineBeforeNetwork as error:
            raw_errors.append((error, dict(vars(error)), error.args, error.__cause__))
            raise

    def observe_dispatch(*args, **kwargs):
        try:
            return original_dispatch(*args, **kwargs)
        except LLMInvokeError as error:
            if isinstance(error.__cause__, invocation_send_audit.SendDeadlineBeforeNetwork):
                normalized.append((error, dict(vars(error)), error.args, error.__cause__))
            raise

    monkeypatch.setattr(invocation_send_audit.OpenAiSendTransport, "open", observe_open)
    monkeypatch.setattr(invoke, "_invoke_openai", observe_dispatch)
    with pytest.raises(LLMInvokeError) as caught:
        invoke.llm_invoke(
            "p",
            backend,
            timeout_s=3,
            max_attempts=3,
            retry_timeout=True,
            initial_delay_s=0,
            host_audit=host,
        )
    assert type(caught.value) is getattr(invoke, "SendDeadlineError", None)
    assert caught.value.is_timeout and not caught.value.retryable
    assert caught.value.kind == "send_deadline" and caught.value.usage is None
    assert caught.value.observed_usage is None
    assert len(raw_errors) == len(normalized) == 1
    raw, raw_fields, raw_args, raw_cause = raw_errors[0]
    stop, stop_fields, stop_args, stop_cause = normalized[0]
    assert caught.value is stop and stop_cause is raw
    assert vars(raw) == raw_fields and raw.args == raw_args and raw.__cause__ is raw_cause
    assert vars(stop) == stop_fields and stop.args == stop_args and stop.__cause__ is stop_cause
    assert len(host.requests) == late_at and len(transport.requests) == late_at - 1
    assert host.attempts[-1].finished and not host.attempts[-1].entered
    assert host.attempts[-1].captured is None
    assert host.events[-1][2]["error_class"] == "SendDeadlineBeforeNetwork"


@pytest.mark.parametrize("pre_send", [True, False], ids=["before-network", "network-timeout"])
def test_audited_falsifier_distinguishes_send_deadline_from_network_timeout(
    monkeypatch, host_factory, backend, tmp_path, capsys, pre_send
):
    from code_forge import falsify_real, invocation_redirect
    from code_forge.disposition import Disposition
    from code_forge.factories import build_l1_provider
    from code_forge.invocation_review import OrdinaryReviewAudit
    from code_forge.state import Mode, Verdict, load_state
    from tests._outside_gate import outside_gate_root
    from tests.test_per_pass_usage import DIFF, ROLES, make_machine, resolved

    clock = [time.monotonic()]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None)
    for module in (invoke, invocation_send_audit, invocation_redirect):
        monkeypatch.setattr(module, "time", fake_time)
    monkeypatch.setenv("FORGE_L1_SERIAL", "1")
    hosts = {role: host_factory() for role in (*ROLES, None)}
    for host in hosts.values():
        host.strict_failed = False
    falsifier_host = hosts[None]
    if pre_send:
        falsifier_host.start_hook = lambda: clock.__setitem__(0, clock[0] + 31)
    review = OrdinaryReviewAudit(source=DIFF, environ={})
    fake_host = SimpleNamespace(
        scope=lambda *, pass_name, **_: hosts[pass_name], finalize=lambda **_: None
    )
    monkeypatch.setattr(review, "_open_host", lambda: fake_host)

    excerpt = {"file": "sample.py", "start_line": 1, "end_line": 1, "content": "VALUE = 2"}
    finding = {
        "file": "sample.py",
        "line": 1,
        "severity": "P2",
        "description": "fixture candidate",
        "excerpt": "VALUE = 2",
    }
    l1_replies = [
        reply(json.dumps({"findings": [finding] if role == "qodo" else [], "code_excerpts": [excerpt]}))
        for role in ROLES
    ]
    network_timeout = TimeoutError("fixture falsifier socket timeout")
    transport = scripted(monkeypatch, [*l1_replies, network_timeout])
    real_invoke, errors = falsify_real.llm_invoke, []

    def observe(*args, **kwargs):
        try:
            return real_invoke(*args, **kwargs)
        except LLMInvokeError as error:
            errors.append(error)
            raise

    monkeypatch.setattr(falsify_real, "llm_invoke", observe)
    backend = dataclasses.replace(backend, timeout_s=30)
    provider = build_l1_provider("real", resolved(), backend=backend, max_attempts=1)
    machine = make_machine(tmp_path, provider)
    machine.mode = Mode.CI
    machine.falsifier = falsify_real.RealFalsifier(backend=backend, diff_text=DIFF)
    machine.invocation_audit = review
    machine.test_config_root = outside_gate_root(tmp_path)
    machine._state.env_manifest = {}
    assert machine.run() is Verdict.FAIL
    review.finalize()

    (error,) = errors
    (attempt,) = falsifier_host.attempts
    assert error.is_timeout and not error.retryable
    assert attempt.finished and attempt.entered is (not pre_send)
    assert len(transport.requests) == (3 if pre_send else 4)
    if pre_send:
        assert type(error) is invoke.SendDeadlineError
        assert isinstance(error.__cause__, invocation_send_audit.SendDeadlineBeforeNetwork)
    else:
        assert type(error) is LLMInvokeError and error.__cause__ is network_timeout
    state = load_state(tmp_path / ".code-forge" / "state.json")
    assert state.verdict is Verdict.FAIL and not state.converged
    (saved,) = [f for f in state.findings if f.description == "[qodo] fixture candidate"]
    assert saved.disposition is Disposition.UNCERTAIN
    assert saved.error == "falsify() backend timed out: provider request timed out"
    assert (
        f"falsify backend timed out on {saved.fingerprint}: provider request timed out"
        in state.infra_errors
    )
    output = capsys.readouterr()
    assert output.out == "" and "fixture falsifier socket timeout" not in output.err
    label = (
        "send deadline expired before this attempt entered network I/O"
        if pre_send
        else "backend timed out"
    )
    assert f"falsify 1/1: {label} (" in output.err


def test_an_elapsed_budget_stops_before_a_ticket_is_created():
    """A ticket submitted past its deadline can only expire, so refuse it first."""
    starts = []

    class Scope:
        def start(self, request, **options):
            starts.append(options["deadline"])
            return None

    parent = SimpleNamespace(
        _deadline=time.monotonic() - 0.05,
        _active=None,
        _opens=0,
        _transport=None,
        scope=Scope(),
        cause="initial",
        backend_name="openai",
        model="test-model",
    )
    with pytest.raises(invocation_send_audit.SendDeadlineBeforeNetwork):
        invocation_send_audit._SendOpener(parent).open(object(), timeout=5.0)
    assert starts == [], "an expired budget must not create an audit ticket"


def test_shared_deadline_correction_preserves_normalized_audit_deadline(
    monkeypatch, host_factory, backend
):
    from code_forge import invocation_redirect

    host = host_factory()
    responses, _ = scenario("correction")
    transport = scripted(monkeypatch, responses + [reply()] * 4)
    skew = [0.0]
    real_monotonic = time.monotonic
    fake_time = SimpleNamespace(monotonic=lambda: real_monotonic() + skew[0], sleep=lambda _: None)
    for module in (invoke, invocation_send_audit, invocation_redirect):
        monkeypatch.setattr(module, "time", fake_time)

    def late_admission():
        if len(host.requests) == 2:
            skew[0] = 4.0

    host.start_hook = late_admission
    normalized = []
    original_dispatch = invoke._invoke_openai

    def observe_dispatch(*args, **kwargs):
        try:
            return original_dispatch(*args, **kwargs)
        except LLMInvokeError as error:
            if isinstance(error.__cause__, invocation_send_audit.SendDeadlineBeforeNetwork):
                normalized.append((error, dict(vars(error)), error.args, error.__cause__))
            raise

    monkeypatch.setattr(invoke, "_invoke_openai", observe_dispatch)
    with pytest.raises(LLMInvokeError) as caught:
        invoke.llm_invoke(
            "p",
            backend,
            timeout_s=3,
            max_attempts=3,
            retry_timeout=True,
            initial_delay_s=0,
            host_audit=host,
            shared_deadline_s=10,
        )
    assert type(caught.value) is getattr(invoke, "SendDeadlineError", None)
    assert caught.value.observed_usage is None and caught.value.usage is None
    assert 4.0 <= caught.value.duration_s < 5.0
    assert invoke._is_normalized_audit_deadline(caught.value)
    assert not invoke._is_shared_deadline_error(caught.value)
    cause = caught.value.__cause__
    assert isinstance(cause, invocation_send_audit.SendDeadlineBeforeNetwork)
    assert not hasattr(cause, "_forge_deadline_source")
    assert not hasattr(cause, "_forge_non_audit_deadline")
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None
    assert invoke._IN_EXCERPT_REPAIR.get() is False
    assert len(normalized) == 1
    stop, stop_fields, stop_args, stop_cause = normalized[0]
    assert caught.value is stop
    assert vars(stop) == stop_fields and stop.args == stop_args and stop.__cause__ is stop_cause
    assert len(host.requests) == 2 and len(transport.requests) == 1
    assert host.attempts[-1].finished and not host.attempts[-1].entered
    assert host.events[-1][2]["error_class"] == "SendDeadlineBeforeNetwork"


def test_syntax_correction_audit_error_without_usage_keeps_initial_known_fields_once(
    monkeypatch, backend
):
    calls = []
    raised = []

    def dispatch(*_, **__):
        calls.append(1)
        if len(calls) == 1:
            return BROKEN, {"prompt_tokens": 2, "completion_tokens": 3}
        error = AuditPersistenceError()
        # Own usage is absent (None), not an unknown zero-count Usage.
        assert error.observed_usage is None and error.usage is None
        raised.append(error)
        raise error

    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    with pytest.raises(AuditPersistenceError) as caught:
        invoke._invoke_api("p", backend, 3, max_attempts=3, initial_delay_s=0)
    assert len(calls) == 2 and caught.value is raised[0]
    error = caught.value
    assert error.observed_usage == invoke.Usage(2, 3, 0)
    assert error.observed_usage.known_fields == frozenset({"input_tokens", "output_tokens"})
    assert error.usage == error.observed_usage
    assert error.usage.known_fields == error.observed_usage.known_fields


def test_shared_deadline_context_covers_excerpt_repair(monkeypatch, host_factory, backend):
    host = host_factory()
    responses, _ = scenario("excerpt_repair")
    scripted(monkeypatch, responses + [reply()] * 4)
    observed, repair_idle, dispatch_idle = [], [], []
    original = invoke._repair_missing_excerpts
    original_openai = invoke._invoke_openai

    def observe_openai(*args, **kwargs):
        dispatch_idle.append(invoke._effective_idle_read_timeout_s())
        return original_openai(*args, **kwargs)

    def observe(*args, **kwargs):
        observed.append(invoke._INVOKE_SHARED_DEADLINE.get())
        repair_idle.append(invoke._IDLE_READ_TIMEOUT_OVERRIDE.get())
        return original(*args, **kwargs)

    monkeypatch.setattr(invoke, "_invoke_openai", observe_openai)
    monkeypatch.setattr(invoke, "_repair_missing_excerpts", observe)
    invoke.llm_invoke(
        "p",
        backend,
        timeout_s=3,
        max_attempts=3,
        host_audit=host,
        idle_timeout_s=7,
        shared_deadline_s=10,
    )
    assert dispatch_idle == [7, invoke._IDLE_READ_TIMEOUT_S]
    assert observed and observed[0] is not None
    assert repair_idle == [None]
    assert invoke._IDLE_READ_TIMEOUT_OVERRIDE.get() is None
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None


def test_shared_deadline_context_covers_literal_correction(monkeypatch, host_factory, backend):
    host = host_factory()
    content = json.dumps({"findings": [FINDING], "code_excerpts": [{"file": "a.py", "content": "x"}]})
    scripted(monkeypatch, [reply(content)] + [reply()] * 4)
    observed, dispatch_idle = [], []
    original_openai = invoke._invoke_openai

    def observe_openai(*args, **kwargs):
        dispatch_idle.append(invoke._effective_idle_read_timeout_s())
        return original_openai(*args, **kwargs)

    def observe(result, *args, **kwargs):
        observed.append((invoke._INVOKE_SHARED_DEADLINE.get(), invoke._IDLE_READ_TIMEOUT_OVERRIDE.get()))
        return result

    monkeypatch.setattr(invoke, "_invoke_openai", observe_openai)
    monkeypatch.setattr(invoke, "_maybe_correct_literal_excerpts", observe)
    invoke.llm_invoke(
        "p",
        backend,
        timeout_s=3,
        max_attempts=3,
        host_audit=host,
        idle_timeout_s=7,
        review_diff="diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n",
        shared_deadline_s=10,
    )
    assert dispatch_idle == [7]
    assert observed and observed[0][0] is not None and observed[0][1] is None
    assert invoke._IDLE_READ_TIMEOUT_OVERRIDE.get() is None
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None


def test_shared_deadline_expiry_through_host_audit_attaches_usage(monkeypatch, host_factory, backend):
    from code_forge import invocation_redirect

    host = host_factory()
    responses, _ = scenario("correction")
    scripted(monkeypatch, responses + [reply()] * 4)
    skew = [0.0]
    real_monotonic = time.monotonic
    fake_time = SimpleNamespace(monotonic=lambda: real_monotonic() + skew[0], sleep=lambda _: None)
    for module in (invoke, invocation_send_audit, invocation_redirect):
        monkeypatch.setattr(module, "time", fake_time)

    def late_admission():
        if len(host.requests) == 2:
            skew[0] = 2.0

    host.start_hook = late_admission
    with pytest.raises(LLMInvokeError) as caught:
        invoke.llm_invoke(
            "p",
            backend,
            timeout_s=10,
            max_attempts=3,
            retry_timeout=True,
            initial_delay_s=0,
            host_audit=host,
            shared_deadline_s=1,
        )
    assert type(caught.value) is invoke.SendDeadlineError
    assert caught.value.observed_usage == invoke.Usage(1, 1, 0)
    assert caught.value.observed_usage.known_fields == frozenset({"input_tokens", "output_tokens"})
    assert caught.value.usage == caught.value.observed_usage
    assert caught.value.usage.known_fields == caught.value.observed_usage.known_fields
    assert 2.0 <= caught.value.duration_s < 3.0
    assert invoke._is_shared_deadline_error(caught.value)
    assert not invoke._is_normalized_audit_deadline(caught.value)
    cause = caught.value.__cause__
    assert isinstance(cause, invocation_send_audit.SendDeadlineBeforeNetwork)
    assert cause._forge_deadline_source == "shared"
    assert cause._forge_non_audit_deadline is True
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None
    assert invoke._IN_EXCERPT_REPAIR.get() is False
    assert host.attempts[-1].finished and not host.attempts[-1].entered
    assert host.events[-1][2]["error_class"] == "SendDeadlineBeforeNetwork"


@pytest.mark.parametrize(
    "case,expected_source,expected_offset",
    [
        ("audit", "audit", 5.0),
        ("shared", "shared", 3.0),
        ("shared_tie", "shared", 5.0),
        ("shared_policy_tie", "shared", 2.0),
        ("shared_binding_tie", "shared", 1.0),
        ("policy", "policy", 2.0),
        ("binding", "binding", 1.0),
    ],
)
def test_correction_transport_deadline_records_binding_source(
    monkeypatch, case, expected_source, expected_offset
):
    from code_forge import review_send_admission

    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    shared_tok = policy_tok = None
    prior_source = invoke._TRANSPORT_DEADLINE_SOURCE.get()
    sentinel_tok = invoke._TRANSPORT_DEADLINE_SOURCE.set("sentinel")
    try:
        shared_deadline = SHARED_DEADLINE_BY_CASE[case]
        if shared_deadline is not None:
            shared_tok = invoke._INVOKE_SHARED_DEADLINE.set(shared_deadline)
        if case in ("policy", "binding", "shared_policy_tie", "shared_binding_tie"):
            policy_tok = invoke._CORRECTION_READ_POLICY.set(invoke._CorrectionReadPolicy(deadline=102.0))
        if case in ("binding", "shared_binding_tie"):
            limits = review_send_admission.ReviewSendLimits(
                max_inflight=1,
                max_sends=1,
                max_output_tokens=1000,
                max_request_bytes=1_000_000,
                deadline_s=1.0,
            )
            with review_send_admission.review_send_admission(limits) as controller:
                controller.deadline = 101.0
                deadline = invoke._correction_transport_deadline(5.0, record_source=True)
                source = invoke._TRANSPORT_DEADLINE_SOURCE.get()
        else:
            deadline = invoke._correction_transport_deadline(5.0, record_source=True)
            source = invoke._TRANSPORT_DEADLINE_SOURCE.get()
    finally:
        if policy_tok is not None:
            invoke._CORRECTION_READ_POLICY.reset(policy_tok)
        if shared_tok is not None:
            invoke._INVOKE_SHARED_DEADLINE.reset(shared_tok)
        invoke._TRANSPORT_DEADLINE_SOURCE.reset(sentinel_tok)
    assert invoke._TRANSPORT_DEADLINE_SOURCE.get() == prior_source
    assert deadline == 100.0 + expected_offset
    assert source == expected_source


@pytest.mark.parametrize(
    "case,expected_source,expected_shared,expected_audit",
    [
        ("audit", "audit", False, True),
        ("shared", "shared", True, False),
        ("shared_tie", "shared", True, False),
        ("shared_policy_tie", "shared", True, False),
        ("shared_binding_tie", "shared", True, False),
        ("policy", "policy", False, False),
        ("binding", "binding", False, False),
    ],
)
def test_invoke_openai_records_non_audit_deadline_source(
    monkeypatch, host_factory, backend, case, expected_source, expected_shared, expected_audit
):
    from code_forge import invocation_redirect, review_send_admission

    host = host_factory()
    scripted(monkeypatch, [reply()], host=host)
    clock = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None)
    for module in (
        invoke,
        invocation_send_audit,
        invocation_redirect,
        review_send_admission,
    ):
        monkeypatch.setattr(module, "time", fake_time)
    host.start_hook = lambda: clock.__setitem__(0, 110.0)
    shared_tok = policy_tok = None
    sentinel_tok = invoke._TRANSPORT_DEADLINE_SOURCE.set("sentinel")
    restored = None
    try:
        shared_deadline = SHARED_DEADLINE_BY_CASE[case]
        if shared_deadline is not None:
            shared_tok = invoke._INVOKE_SHARED_DEADLINE.set(shared_deadline)
        if case in ("policy", "binding", "shared_policy_tie", "shared_binding_tie"):
            policy_tok = invoke._CORRECTION_READ_POLICY.set(invoke._CorrectionReadPolicy(deadline=102.0))
        scope = invocation_send_audit.SendAuditScope(host)
        if case in ("binding", "shared_binding_tie"):
            limits = review_send_admission.ReviewSendLimits(
                max_inflight=1,
                max_sends=1,
                max_output_tokens=1000,
                max_request_bytes=1_000_000,
                deadline_s=1.0,
            )
            with review_send_admission.review_send_admission(limits) as controller:
                controller.deadline = 101.0
                with pytest.raises(invoke.SendDeadlineError) as caught:
                    invoke._invoke_openai("p", backend, "key", 5, _audit_scope=scope)
        else:
            with pytest.raises(invoke.SendDeadlineError) as caught:
                invoke._invoke_openai("p", backend, "key", 5, _audit_scope=scope)
        restored = invoke._TRANSPORT_DEADLINE_SOURCE.get()
    finally:
        invoke._TRANSPORT_DEADLINE_SOURCE.reset(sentinel_tok)
        if policy_tok is not None:
            invoke._CORRECTION_READ_POLICY.reset(policy_tok)
        if shared_tok is not None:
            invoke._INVOKE_SHARED_DEADLINE.reset(shared_tok)
    error = caught.value
    cause = error.__cause__
    assert isinstance(cause, invocation_send_audit.SendDeadlineBeforeNetwork)
    assert error.duration_s == 10.0
    assert restored == "sentinel"
    assert invoke._is_normalized_audit_deadline(error) is expected_audit
    assert invoke._is_shared_deadline_error(error) is expected_shared
    if expected_source == "audit":
        assert not hasattr(cause, "_forge_deadline_source")
        assert not hasattr(cause, "_forge_non_audit_deadline")
        assert not hasattr(error, "_forge_deadline_source")
    else:
        assert cause._forge_deadline_source == expected_source
        assert cause._forge_non_audit_deadline is True
        assert error._forge_deadline_source == expected_source
    assert len(host.requests) == 1 and len(host.attempts) == 1
    assert host.attempts[0].finished and not host.attempts[0].entered
    assert host.events[-1][2]["error_class"] == "SendDeadlineBeforeNetwork"


def test_audited_invoke_openai_restores_transport_source_sentinel_on_success(
    monkeypatch, host_factory, backend
):
    host = host_factory()
    scripted(monkeypatch, [reply()], host=host)
    scope = invocation_send_audit.SendAuditScope(host)
    sentinel_tok = invoke._TRANSPORT_DEADLINE_SOURCE.set("sentinel")
    restored = None
    try:
        content, usage = invoke._invoke_openai("p", backend, "key", 5, _audit_scope=scope)
        restored = invoke._TRANSPORT_DEADLINE_SOURCE.get()
    finally:
        invoke._TRANSPORT_DEADLINE_SOURCE.reset(sentinel_tok)
    assert restored == "sentinel"
    assert content == GOOD and usage["prompt_tokens"] == 1
    assert len(host.requests) == 1 and host.requests[0].cause == "initial"


def test_direct_invoke_openai_impl_without_audit_transport_leaves_source_context_alone(
    monkeypatch, backend
):
    monkeypatch.setattr(invoke.urllib.request, "urlopen", lambda request, timeout: reply())
    sentinel_tok = invoke._TRANSPORT_DEADLINE_SOURCE.set("sentinel")
    shared_tok = invoke._INVOKE_SHARED_DEADLINE.set(time.monotonic() + 2)
    policy_tok = None
    try:
        content, usage = invoke._invoke_openai_impl("p", backend, "key", 5)
        assert invoke._TRANSPORT_DEADLINE_SOURCE.get() == "sentinel"
        assert content == GOOD and usage["prompt_tokens"] == 1
        invoke._INVOKE_SHARED_DEADLINE.reset(shared_tok)
        shared_tok = invoke._INVOKE_SHARED_DEADLINE.set(time.monotonic() + 2)
        policy_tok = invoke._CORRECTION_READ_POLICY.set(
            invoke._CorrectionReadPolicy(deadline=time.monotonic() + 1)
        )
        transport = SimpleNamespace(
            open=lambda request, *, deadline: reply(),
            response_capture=lambda response: None,
        )
        content, usage = invoke._invoke_openai_impl("p", backend, "key", 5, _audit_transport=transport)
        assert invoke._TRANSPORT_DEADLINE_SOURCE.get() == "sentinel"
        assert content == GOOD and usage["prompt_tokens"] == 1
    finally:
        if policy_tok is not None:
            invoke._CORRECTION_READ_POLICY.reset(policy_tok)
        invoke._INVOKE_SHARED_DEADLINE.reset(shared_tok)
        invoke._TRANSPORT_DEADLINE_SOURCE.reset(sentinel_tok)


def test_transport_deadline_source_not_leaked_outside_openai_audit(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    token = invoke._TRANSPORT_DEADLINE_SOURCE.set("sentinel")
    shared_token = invoke._INVOKE_SHARED_DEADLINE.set(103.0)
    try:
        invoke._correction_transport_deadline(5.0)
        assert invoke._TRANSPORT_DEADLINE_SOURCE.get() == "sentinel"
    finally:
        invoke._INVOKE_SHARED_DEADLINE.reset(shared_token)
        invoke._TRANSPORT_DEADLINE_SOURCE.reset(token)


def test_deadline_classifiers_prefer_explicit_source_over_context():
    from code_forge.invocation_send_audit import SendDeadlineBeforeNetwork

    shared = invoke.SendDeadlineError()
    shared._forge_deadline_source = "shared"
    assert invoke._is_shared_deadline_error(shared)
    assert not invoke._is_normalized_audit_deadline(shared)
    for source in ("policy", "binding"):
        error = invoke.SendDeadlineError()
        error._forge_deadline_source = source
        assert not invoke._is_shared_deadline_error(error)
        assert not invoke._is_normalized_audit_deadline(error)
    audit = invoke.SendDeadlineError()
    audit.__cause__ = SendDeadlineBeforeNetwork()
    assert invoke._is_normalized_audit_deadline(audit)
    assert not invoke._is_shared_deadline_error(audit)
    non_audit_cause = SendDeadlineBeforeNetwork()
    non_audit_cause._forge_deadline_source = "shared"
    shared_cause = invoke.SendDeadlineError()
    shared_cause.__cause__ = non_audit_cause
    assert not invoke._is_normalized_audit_deadline(shared_cause)
    assert invoke._is_shared_deadline_error(shared_cause)
    token = invoke._INVOKE_SHARED_DEADLINE.set(1.0)
    try:
        assert invoke._is_shared_deadline_error(invoke.SendDeadlineError())
    finally:
        invoke._INVOKE_SHARED_DEADLINE.reset(token)
    assert not invoke._is_shared_deadline_error(invoke.SendDeadlineError())


def _run_excerpt_repair_control_error(
    monkeypatch, host_factory, backend, error, *, blocking, shared_deadline_s=None
):
    from code_forge import invocation_redirect

    host = host_factory(strict=blocking)
    scope = invocation_send_audit.SendAuditScope(host)
    real_monotonic = time.monotonic
    clock = [real_monotonic()]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None)
    for module in (invoke, invocation_send_audit, invocation_redirect):
        monkeypatch.setattr(module, "time", fake_time)
    host.start_hook = lambda: clock.__setitem__(0, clock[0] + 1.5)
    initial = reply(json.dumps({"findings": [FINDING]}), tokens=3)
    transport = scripted(monkeypatch, [initial, reply()], host=host)
    original_repair = invoke._repair_missing_excerpts
    if blocking:

        def repair(*args, **kwargs):
            scope.disabled = True
            return original_repair(*args, **kwargs)

        monkeypatch.setattr(invoke, "_repair_missing_excerpts", repair)
    original_openai = invoke._invoke_openai
    dispatch_states = []

    def openai(*args, **kwargs):
        dispatch_states.append(invoke._IN_EXCERPT_REPAIR.get())
        if len(dispatch_states) == 1:
            return original_openai(*args, **kwargs)
        clock[0] += 0.25
        raise error

    monkeypatch.setattr(invoke, "_invoke_openai", openai)
    kwargs = {"shared_deadline_s": shared_deadline_s} if shared_deadline_s is not None else {}
    with pytest.raises(type(error)) as caught:
        invoke.llm_invoke(
            "p",
            backend,
            timeout_s=10,
            max_attempts=3,
            initial_delay_s=0,
            _audit_scope=scope,
            **kwargs,
        )
    return caught, dispatch_states, host, transport, scope


@pytest.mark.parametrize(
    "case",
    [
        "review_pre_network_deadline",
        "review_pre_network_generic",
        "cancelled",
        "shared_deadline",
        "normalized_audit_deadline",
        "review_pre_network_normalized_deadline",
    ],
)
def test_strict_audit_excerpt_repair_control_error_aggregates_or_preserves(
    monkeypatch, host_factory, backend, case
):
    from code_forge.invocation_send_audit import SendDeadlineBeforeNetwork

    shared_deadline_s = None
    if case == "review_pre_network_deadline":
        error = invoke.SendDeadlineError()
        error.review_pre_network = True
    elif case == "review_pre_network_generic":
        error = LLMInvokeError("review pre-network generic")
        error.review_pre_network = True
    elif case == "cancelled":
        error = invoke.InvocationCancelledError()
    elif case == "shared_deadline":
        error = invoke.SendDeadlineError()
        error._forge_deadline_source = "shared"
        shared_deadline_s = 10
    elif case == "review_pre_network_normalized_deadline":
        error = invoke.SendDeadlineError(duration_s=0.1)
        error.review_pre_network = True
        error.__cause__ = SendDeadlineBeforeNetwork()
        shared_deadline_s = 10
    else:
        error = invoke.SendDeadlineError(duration_s=0.1)
        error.__cause__ = SendDeadlineBeforeNetwork()
        shared_deadline_s = 10
    caught, states, host, transport, scope = _run_excerpt_repair_control_error(
        monkeypatch, host_factory, backend, error, blocking=True, shared_deadline_s=shared_deadline_s
    )
    assert caught.value is error and states == [False, True]
    assert scope.strict is True and scope.disabled is True
    assert invoke._IN_EXCERPT_REPAIR.get() is False
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None
    assert len(host.requests) == len(transport.requests) == 1
    assert host.attempts[0].finished
    if case in ("normalized_audit_deadline", "review_pre_network_normalized_deadline"):
        assert error.observed_usage is None and error.usage is None
        assert error.duration_s == 0.1
        assert invoke._is_normalized_audit_deadline(error)
        assert not invoke._is_shared_deadline_error(error)
    else:
        assert error.observed_usage == invoke.Usage(3, 3, 0)
        assert error.observed_usage.known_fields == frozenset({"input_tokens", "output_tokens"})
        assert error.usage == error.observed_usage
        assert error.usage.known_fields == error.observed_usage.known_fields
        assert error.duration_s == 1.75
        if case == "shared_deadline":
            assert invoke._is_shared_deadline_error(error)
            assert not invoke._is_normalized_audit_deadline(error)


@pytest.mark.parametrize("case", ["normalized_audit_deadline", "shared_deadline"])
def test_excerpt_repair_scoped_deadline_aggregation_depends_on_normalized_source(
    monkeypatch, host_factory, backend, case
):
    from code_forge.invocation_send_audit import SendDeadlineBeforeNetwork

    if case == "normalized_audit_deadline":
        error = invoke.SendDeadlineError(duration_s=0.1)
        error.__cause__ = SendDeadlineBeforeNetwork()
    else:
        error = invoke.SendDeadlineError()
        error._forge_deadline_source = "shared"
    caught, states, host, transport, scope = _run_excerpt_repair_control_error(
        monkeypatch, host_factory, backend, error, blocking=False, shared_deadline_s=10
    )
    assert caught.value is error and states == [False, True]
    assert scope.strict is False and scope.disabled is False
    assert invoke._IN_EXCERPT_REPAIR.get() is False
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None
    assert len(host.requests) == len(transport.requests) == 1
    if case == "normalized_audit_deadline":
        assert error.observed_usage is None and error.usage is None
        assert error.duration_s == 0.1
    else:
        assert error.observed_usage == invoke.Usage(3, 3, 0)
        assert error.observed_usage.known_fields == frozenset({"input_tokens", "output_tokens"})
        assert error.usage == error.observed_usage
        assert error.duration_s == 1.75
