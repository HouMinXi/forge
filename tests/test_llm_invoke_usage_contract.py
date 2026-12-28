"""Pin the accounting llm_invoke does after an excerpt repair.

The repair follow-up spends its own tokens and its own time. The result
handed back has to carry the sum of both calls, for every usage field and
for the duration. A repair that is not needed must not add a second call.
"""

import pytest

import code_forge.llm_invoke as invoke
from code_forge.backend import BackendConfig
from code_forge.llm_invoke import LLMResult, Usage, llm_invoke
from tests._cancellation_fixtures import api_backend, cancel_on_gate
from tests._literal_excerpt_fixtures import BAD, DIFF, literal_backend, literal_envelope

_FINDINGS = {"findings": [{"file": "a.py", "line_range": [3, 5]}]}
_EXCERPTS = [{"file": "a.py", "start_line": 3, "end_line": 5, "content": "x = 1"}]


def _usage(inp, out, cached):
    return Usage(input_tokens=inp, output_tokens=out, cached_input_tokens=cached)


def test_repair_usage_and_duration_are_added_to_the_first_call(monkeypatch):
    first = LLMResult(content=_FINDINGS, usage=_usage(10, 4, 3), duration_s=1.5)
    monkeypatch.setattr(invoke, "_invoke_cli", lambda *a, **k: first)
    repair_calls = []

    def fake_repair(parsed, prompt, backend, timeout_s, *, l1_evidence_required=False, reply_keys=None):
        assert l1_evidence_required is False
        repair_calls.append((parsed, prompt, backend, timeout_s))
        return ({**parsed, "code_excerpts": _EXCERPTS}, _usage(6, 2, 1), 0.5)

    monkeypatch.setattr(invoke, "_repair_missing_excerpts", fake_repair)
    backend = BackendConfig(name="b", type="cli", model="m")

    result = llm_invoke("review a.py", backend, 90)

    assert len(repair_calls) == 1
    parsed, prompt, got_backend, got_timeout = repair_calls[0]
    assert parsed is _FINDINGS
    assert prompt == "review a.py"
    assert got_backend is backend
    assert got_timeout == 90
    assert result.content["code_excerpts"] == _EXCERPTS
    assert result.content["findings"] == _FINDINGS["findings"]
    assert result.usage.input_tokens == 16
    assert result.usage.output_tokens == 6
    assert result.usage.cached_input_tokens == 4
    assert result.duration_s == 2.0
    assert result.is_truncated is False


def test_repair_cancel_preserves_initial_and_followup_usage(monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    monkeypatch.setenv("CONTINUATION_TEST_KEY", "synthetic-not-secret")
    dispatches = []

    def transport(prompt, backend, api_key, timeout_s, **kwargs):
        dispatches.append(prompt)
        if len(dispatches) == 1:
            clock[0] += 1.5
            return '{"findings":[{"file":"a.py","line_range":[3,5]}]}', {
                "prompt_tokens": 10,
                "completion_tokens": 4,
                "prompt_tokens_details": {"cached_tokens": 3},
            }
        if len(dispatches) == 2:
            clock[0] += 2.0
            raise invoke._TruncatedResponse(
                "cut",
                '{"findings":',
                {
                    "prompt_tokens": 6,
                    "completion_tokens": 2,
                    "prompt_tokens_details": {"cached_tokens": 1},
                },
                100,
            )
        clock[0] += 0.5
        raise cancelled

    monkeypatch.setattr(invoke, "_invoke_openai", transport)
    backend = api_backend(name="repair", model="m")

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        llm_invoke(
            "review a.py",
            backend,
            90,
            max_attempts=1,
        )

    assert caught.value is cancelled
    assert len(dispatches) == 3
    assert caught.value.observed_usage == _usage(16, 6, 4)
    assert caught.value.observed_usage.known_fields == frozenset(
        {"input_tokens", "output_tokens", "cached_input_tokens"}
    )
    assert caught.value.usage == _usage(16, 6, 4)
    assert caught.value.usage.known_fields == caught.value.observed_usage.known_fields
    assert caught.value.duration_s == 4.0


def test_repair_pre_network_stop_keeps_initial_and_repair_duration(monkeypatch):
    first = LLMResult(content=_FINDINGS, usage=_usage(10, 4, 3), duration_s=1.5)
    stop = invoke.LLMInvokeError("unavailable", retryable=False)
    stop.review_pre_network = True
    calls = []

    def fake_invoke(*args, calls=calls, first=first, stop=stop, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return first
        raise stop

    monkeypatch.setattr(invoke, "_check_invocation_send_gate", lambda: None)
    monkeypatch.setattr(invoke.progress, "emit", lambda *a, **kw: None)
    monkeypatch.setattr(invoke, "_invoke_cli", fake_invoke)
    ticks = iter([100.0, 102.0])
    monkeypatch.setattr(invoke.time, "monotonic", lambda ticks=ticks: next(ticks))

    with pytest.raises(invoke.LLMInvokeError) as caught:
        llm_invoke("review a.py", BackendConfig(name="b", type="cli", model="m"), 90)

    assert caught.value is stop
    assert caught.value.observed_usage == _usage(10, 4, 3)
    assert caught.value.usage == _usage(10, 4, 3)
    assert caught.value.duration_s == 3.5


def test_repair_control_error_adds_initial_and_repair_duration(monkeypatch):
    monkeypatch.setattr(invoke, "_check_invocation_send_gate", lambda: None)
    monkeypatch.setattr(invoke.progress, "emit", lambda *a, **kw: None)
    cases = [invoke.AuditPersistenceError, invoke.SendDeadlineError]
    for make_error in cases:
        first = LLMResult(content=_FINDINGS, usage=_usage(10, 4, 3), duration_s=1.5)
        stop = make_error()
        calls = []

        def fake_invoke(*args, calls=calls, first=first, stop=stop, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                return first
            raise stop

        monkeypatch.setattr(invoke, "_invoke_cli", fake_invoke)
        ticks = iter([100.0, 102.0])
        monkeypatch.setattr(invoke.time, "monotonic", lambda ticks=ticks: next(ticks))

        with pytest.raises(type(stop)) as caught:
            llm_invoke("review a.py", BackendConfig(name="b", type="cli", model="m"), 90)

        assert caught.value is stop
        assert caught.value.observed_usage == _usage(10, 4, 3)
        assert caught.value.usage == _usage(10, 4, 3)
        assert caught.value.duration_s == 3.5


@pytest.mark.parametrize(
    "observed_usage",
    [None, invoke.Usage(known_fields=frozenset())],
    ids=["unobserved", "explicit_empty_known_fields"],
)
def test_repair_audit_stop_keeps_initial_usage_and_duration(monkeypatch, observed_usage):
    first = LLMResult(content=_FINDINGS, usage=_usage(10, 4, 3), duration_s=1.5)
    stop = invoke.AuditPersistenceError()
    stop.duration_s = 2.0
    if observed_usage is not None:
        stop.observed_usage = observed_usage
    monkeypatch.setattr(invoke, "_invoke_cli", lambda *a, **k: first)

    def fail_repair(*args, **kwargs):
        raise stop

    monkeypatch.setattr(invoke, "_repair_missing_excerpts", fail_repair)

    with pytest.raises(invoke.AuditPersistenceError) as caught:
        llm_invoke("review a.py", BackendConfig(name="b", type="cli", model="m"), 90)

    assert caught.value is stop
    assert caught.value.observed_usage == _usage(10, 4, 3)
    if observed_usage is None:
        assert caught.value.observed_usage.known_fields == frozenset(invoke._USAGE_FIELDS)
        assert caught.value.usage == _usage(10, 4, 3)
    else:
        # docs/receipt-format.md:149-150: unknown usage stays unknown.
        assert caught.value.observed_usage.known_fields == frozenset()
        assert caught.value.usage is None
    assert caught.value.duration_s == 3.5


def test_repair_gate_cancel_keeps_initial_usage_and_duration(monkeypatch):
    first = LLMResult(content=_FINDINGS, usage=_usage(10, 4, 3), duration_s=1.5)
    cancelled = invoke.InvocationCancelledError()

    def gate():
        raise cancelled

    def fail_repair(*args, **kwargs):
        raise AssertionError("repair must not run after its send gate cancels")

    monkeypatch.setattr(invoke, "_check_invocation_send_gate", gate)
    monkeypatch.setattr(invoke, "_invoke_cli", lambda *a, **k: first)
    monkeypatch.setattr(invoke, "_repair_missing_excerpts", fail_repair)

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        llm_invoke("review a.py", BackendConfig(name="b", type="cli", model="m"), 90)

    assert caught.value is cancelled
    assert caught.value.observed_usage == _usage(10, 4, 3)
    assert caught.value.usage == _usage(10, 4, 3)
    assert caught.value.duration_s == 1.5


def _literal_cancel_case(monkeypatch, *, gate_call=None, dispatch_cancel=False):
    cancelled = invoke.InvocationCancelledError()
    calls = []
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])

    def transport(*args, **kwargs):
        calls.append(args[0])
        if dispatch_cancel and len(calls) == 2:
            clock[0] += 2.0
            raise cancelled
        clock[0] += 7.0
        return literal_envelope(BAD), {
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "prompt_tokens_details": {"cached_tokens": 3},
        }

    monkeypatch.setattr(invoke, "_invoke_openai", transport)
    if gate_call is not None:
        cancel_on_gate(monkeypatch, cancelled, gate_call)

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        llm_invoke(
            "review a.py",
            literal_backend(monkeypatch),
            90,
            max_attempts=1,
            initial_delay_s=0,
            review_diff=DIFF,
        )
    return caught.value, cancelled, calls


def _assert_literal_cancel_usage(caught, cancelled, calls, *, dispatch_calls=1, duration=7.0):
    assert caught is cancelled
    assert len(calls) == dispatch_calls
    assert caught.observed_usage == _usage(10, 4, 3)
    assert caught.observed_usage.known_fields == frozenset(
        {"input_tokens", "output_tokens", "cached_input_tokens"}
    )
    assert caught.usage == _usage(10, 4, 3)
    assert caught.duration_s == duration


def test_literal_excerpt_correction_review_pre_network_stop_keeps_duration(monkeypatch):
    stop = invoke.LLMInvokeError("unavailable", retryable=False)
    stop.review_pre_network = True
    calls = []
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])

    def transport(*args, **kwargs):
        calls.append(args[0])
        if len(calls) == 1:
            clock[0] += 7.0
            return literal_envelope(BAD), {
                "prompt_tokens": 10,
                "completion_tokens": 4,
                "prompt_tokens_details": {"cached_tokens": 3},
            }
        clock[0] += 2.0
        raise stop

    monkeypatch.setattr(invoke, "_invoke_openai", transport)

    with pytest.raises(invoke.LLMInvokeError) as caught:
        llm_invoke(
            "review a.py",
            literal_backend(monkeypatch),
            90,
            max_attempts=1,
            initial_delay_s=0,
            review_diff=DIFF,
        )

    assert caught.value is stop
    assert len(calls) == 2
    assert caught.value.observed_usage == _usage(10, 4, 3)
    assert caught.value.usage == _usage(10, 4, 3)
    assert caught.value.duration_s == 9.0


def test_literal_excerpt_correction_cancel_keeps_initial_usage(monkeypatch):
    _assert_literal_cancel_usage(*_literal_cancel_case(monkeypatch, gate_call=4))


def test_literal_excerpt_entry_cancel_keeps_initial_usage_and_duration(monkeypatch):
    def fail_correction(*args, **kwargs):
        raise AssertionError("literal correction must not run after its gate cancels")

    monkeypatch.setattr(invoke, "llm_invoke", fail_correction)
    _assert_literal_cancel_usage(*_literal_cancel_case(monkeypatch, gate_call=3))


def test_literal_excerpt_outer_gate_cancel_keeps_initial_usage_and_duration(monkeypatch):
    def fail_correction(*args, **kwargs):
        raise AssertionError("literal correction must not run after its outer gate cancels")

    monkeypatch.setattr(invoke, "_maybe_correct_literal_excerpts", fail_correction)
    _assert_literal_cancel_usage(*_literal_cancel_case(monkeypatch, gate_call=2))


def test_literal_excerpt_correction_dispatch_cancel_keeps_initial_usage_and_duration(monkeypatch):
    _assert_literal_cancel_usage(
        *_literal_cancel_case(monkeypatch, dispatch_cancel=True),
        dispatch_calls=2,
        duration=9.0,
    )


def test_envelope_with_excerpts_already_present_is_not_repaired(monkeypatch):
    content = {**_FINDINGS, "code_excerpts": _EXCERPTS}
    first = LLMResult(content=content, usage=_usage(10, 4, 3), duration_s=1.5)
    monkeypatch.setattr(invoke, "_invoke_cli", lambda *a, **k: first)

    def fail_repair(*args, **kwargs):
        raise AssertionError("repair was called")

    monkeypatch.setattr(invoke, "_repair_missing_excerpts", fail_repair)

    result = llm_invoke("review a.py", BackendConfig(name="b", type="cli", model="m"), 90)

    assert result.content is content
    assert result.usage.input_tokens == 10
    assert result.duration_s == 1.5


def test_error_usage_carrier_preserves_existing_positional_constructor():
    error = invoke.LLMInvokeError("failed", 7, "owned stderr", 2.5, True, False, 3.0, "empty")
    assert (
        str(error),
        error.exit_code,
        error.stderr,
        error.duration_s,
        error.is_timeout,
        error.retryable,
        error.retry_after,
        error.kind,
        error.usage,
    ) == ("failed", 7, "owned stderr", 2.5, True, False, 3.0, "empty", None)
    known_zero = invoke.LLMInvokeError("failed", usage=Usage())
    assert known_zero.usage == Usage() and known_zero.usage is not None


def test_llm_invoke_error_declares_pre_network_defaults():
    error = invoke.LLMInvokeError("failed")
    assert error.review_pre_network is False
    assert error.review_speculation_deferred is False
    error.review_pre_network = True
    error.review_speculation_deferred = True
    assert error.review_pre_network is True
    assert error.review_speculation_deferred is True
