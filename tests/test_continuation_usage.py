"""Synthetic continuation accounting, not live billing or full wire retention."""

import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import code_forge.llm_invoke as invoke
from code_forge.backend import BackendConfig
from tests._cancellation_fixtures import api_backend, cancel_on_gate


def metadata(inp, out, cached):
    return {
        "prompt_tokens": inp,
        "completion_tokens": out,
        "prompt_tokens_details": {"cached_tokens": cached},
    }


def cut(inp=10, out=5, cached=2):
    return invoke._TruncatedResponse(
        "synthetic cut",
        content='{"verdict":',
        usage_data=metadata(inp, out, cached),
        resolved_cap=100,
        kind="truncated",
        retryable=False,
    )


GOOD = '"DISMISSED","reasoning":"ok"}'


@pytest.fixture
def run(monkeypatch):
    import socket
    import subprocess

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected external I/O")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setenv("CONTINUATION_TEST_KEY", "synthetic-not-secret")
    slept = Mock()
    monkeypatch.setattr(invoke.time, "sleep", slept)

    def execute(responses, *, wider=False, attempts=1):
        backend = api_backend(output_token_limit=200 if wider else 0)
        dispatch = Mock(side_effect=responses)
        monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
        try:
            result = invoke._invoke_api(
                "original prompt",
                backend,
                10,
                expected_keys=frozenset({"verdict", "reasoning"}),
                max_attempts=attempts,
            )
        except invoke.LLMInvokeError as error:
            result = error
        return result, dispatch, slept

    return execute


def counts(usage):
    return usage.input_tokens, usage.output_tokens, usage.cached_input_tokens


@pytest.mark.parametrize("success", [False, True])
def test_failed_continuation_counts_survive_success_or_exhaustion(run, success):
    result, calls, slept = run(
        [
            cut(),
            ("not JSON", metadata(7, 3, 1)),
            (GOOD if success else "still invalid", metadata(11, 4, 2)),
        ]
    )
    assert calls.call_count == 3
    slept.assert_called_once_with(invoke._CONTINUE_DELAY_S)
    assert counts(result.usage) == (28, 12, 5)
    if success:
        assert result.content == {"verdict": "DISMISSED", "reasoning": "ok"}
        assert result.is_truncated
    else:
        assert result.kind == "truncated" and result.retryable is False
        assert "continuation exhausted after 2 attempts" in str(result)
        assert counts(result.observed_usage) == (28, 12, 5)


@pytest.mark.parametrize("failure", ["unknown", "partial", "truncated"])
def test_failed_continuation_metadata_keeps_unknown_fields(run, failure):
    error = (
        invoke.LLMInvokeError("synthetic transport failure", kind="conn")
        if failure == "unknown"
        else invoke.LLMInvokeError(
            "synthetic partial",
            observed_usage=invoke.Usage(
                7, 0, 1, known_fields=frozenset({"input_tokens", "cached_input_tokens"})
            ),
        )
        if failure == "partial"
        else cut(7, None, 1)
    )
    result, calls, _ = run([cut(), error, ("invalid", metadata(11, 4, 2))])
    assert calls.call_count == 3 and result.retryable is False
    assert result.usage is None
    assert counts(result.observed_usage) == (
        21 if failure == "unknown" else 28,
        9,
        4 if failure == "unknown" else 5,
    )
    expected = (
        frozenset() if failure == "unknown" else frozenset({"input_tokens", "cached_input_tokens"})
    )
    assert result.observed_usage.known_fields == expected


def test_known_zero_continuations_stay_known(run):
    result, calls, _ = run(
        [cut(0, 0, 0), ("invalid", metadata(0, 0, 0)), ("invalid", metadata(0, 0, 0))]
    )
    assert calls.call_count == 3
    assert counts(result.usage) == (0, 0, 0)
    assert result.observed_usage.known_fields == frozenset(invoke._USAGE_FIELDS)


@pytest.mark.parametrize("wider_success", [False, True])
def test_wider_seam_preserves_prior_usage_without_changing_policy(run, wider_success):
    result, calls, _ = run(
        [
            cut(),
            ("invalid", metadata(7, 3, 1)),
            ("invalid", metadata(11, 4, 2)),
            (
                '{"verdict":"DISMISSED","reasoning":"wide"}' if wider_success else "invalid",
                metadata(13, 6, 3),
            ),
        ],
        wider=True,
    )
    assert calls.call_count == 4
    assert calls.call_args_list[-1].args[0] == "original prompt"
    assert calls.call_args_list[-1].args[1].max_tokens == 200
    assert all(call.args[1].max_tokens == 100 for call in calls.call_args_list[:-1])
    if wider_success:
        assert result.content["reasoning"] == "wide"
        assert counts(result.usage) == (41, 18, 8)
    else:
        # The same continuation error now also retains the failed wider attempt.
        assert result.kind == "truncated" and not result.retryable
        assert counts(result.observed_usage) == (41, 18, 8)


@pytest.mark.parametrize(
    ("prior", "wide", "expected", "known"),
    [
        (metadata(0, 0, 0), metadata(0, 0, 0), (0, 0, 0), invoke._USAGE_FIELDS),
        (metadata(10, None, 2), metadata(13, 6, 3), (43, 6, 9), {"input_tokens", "cached_input_tokens"}),
        ({}, metadata(13, 6, 3), (13, 6, 3), set()),
        (metadata(10, 5, 2), {}, (30, 15, 6), set()),
        (metadata(10, 5, None), metadata(13, 6, 3), (43, 21, 3), {"input_tokens", "output_tokens"}),
        (metadata(10, 5, 2), metadata(13, 6, None), (43, 21, 6), {"input_tokens", "output_tokens"}),
    ],
)
def test_wider_success_keeps_unknown_and_zero_contract(run, prior, wide, expected, known):
    initial = cut()
    initial.usage_data = prior
    result, calls, slept = run(
        [
            initial,
            ("invalid", prior),
            ("invalid", prior),
            ('{"verdict":"DISMISSED","reasoning":"wide"}', wide),
        ],
        wider=True,
    )
    assert calls.call_count == 4
    slept.assert_called_once_with(invoke._CONTINUE_DELAY_S)
    assert counts(result.usage) == expected
    assert result.usage.known_fields == frozenset(known)
    assert result.content == {"verdict": "DISMISSED", "reasoning": "wide"}
    assert result.is_truncated
    assert calls.call_args_list[-1].args[0] == "original prompt"
    assert [call.args[1].max_tokens for call in calls.call_args_list] == [100, 100, 100, 200]


def test_cancelled_continuation_is_not_rewritten_as_exhaustion():
    backend = BackendConfig(
        "local-mock",
        "api",
        "mock",
        format="openai",
        base_url="http://127.0.0.1:1",
        max_tokens=10,
        stream=False,
    )
    truncated = invoke._TruncatedResponse(
        "cut",
        "partial {",
        {"prompt_tokens": 1, "completion_tokens": 1},
        False,
    )
    with patch.object(invoke, "_invoke_openai", side_effect=invoke.InvocationCancelledError()):
        with pytest.raises(invoke.InvocationCancelledError):
            invoke._continue_truncated("prompt", backend, "key", 2, truncated, None)


def test_invoke_api_continuation_cancel_counts_ledger_once(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    calls = Mock(side_effect=[cut(1, 1, 0), cancelled])
    monkeypatch.setattr(invoke, "_invoke_openai", calls)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "original prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
        )

    assert caught.value is cancelled
    assert calls.call_count == 2
    assert counts(caught.value.observed_usage) == (1, 1, 0)
    assert counts(caught.value.usage) == (1, 1, 0)
    assert caught.value.duration_s > 0


def test_wider_entry_cancel_keeps_continuation_ledger_once(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    dispatch = Mock(
        side_effect=[cut(1, 1, 0), ("invalid", metadata(3, 2, 0)), ("invalid", metadata(4, 2, 0))]
    )
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    gate_state = cancel_on_gate(monkeypatch, cancelled, 3)
    backend = api_backend(output_token_limit=200)

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "original prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=3,
        )

    assert caught.value is cancelled
    assert dispatch.call_count == 3
    assert gate_state["calls"] == 3
    assert counts(caught.value.observed_usage) == (8, 5, 0)
    assert counts(caught.value.usage) == (8, 5, 0)
    assert caught.value.duration_s > 0


def test_wider_dispatch_cancel_keeps_continuation_ledger_once(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    clock = [200.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])

    dispatch = Mock(
        side_effect=[
            cut(1, 1, 0),
            ("invalid", metadata(3, 2, 0)),
            ("invalid", metadata(4, 2, 0)),
        ]
    )
    wider_calls = 0

    def dispatch_wider(*args, **kwargs):
        nonlocal wider_calls
        wider_calls += 1
        if wider_calls == 4:
            clock[0] += 4.0
            raise cancelled
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(invoke, "_invoke_openai", dispatch_wider)
    backend = api_backend(output_token_limit=200)

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "original prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=3,
        )

    assert caught.value is cancelled
    assert wider_calls == 4
    assert dispatch.call_count == 3
    assert counts(caught.value.observed_usage) == (8, 5, 0)
    assert counts(caught.value.usage) == (8, 5, 0)
    assert caught.value.duration_s == 4.0


def test_continuation_entry_cancel_keeps_initial_reply_usage(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    dispatch = Mock(side_effect=cut(7, 3, 0))
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    cancel_on_gate(monkeypatch, cancelled, 2)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api("prompt", backend, 10, expected_keys=frozenset({"verdict", "reasoning"}))

    assert caught.value is cancelled
    assert dispatch.call_count == 1
    assert counts(caught.value.observed_usage) == (7, 3, 0)
    assert counts(caught.value.usage) == (7, 3, 0)
    assert caught.value.duration_s > 0


def test_json_correction_gate_cancel_keeps_current_reply_usage(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    dispatch = Mock(return_value=('{"broken":,}', metadata(7, 3, 1)))
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    cancel_on_gate(monkeypatch, cancelled, 2)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "prompt", backend, 10, expected_keys=frozenset({"verdict", "reasoning"}), max_attempts=2
        )

    assert caught.value is cancelled
    assert dispatch.call_count == 1
    assert counts(caught.value.observed_usage) == (7, 3, 1)
    assert counts(caught.value.usage) == (7, 3, 1)
    assert caught.value.duration_s > 0


@pytest.mark.parametrize("cancel_at", ["retry_gate", "retry_sleep"])
def test_retry_cancellation_keeps_failed_reply_usage(run, monkeypatch, cancel_at):
    cancelled = invoke.InvocationCancelledError()
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    dispatch = Mock(return_value=(None, metadata(10, 5, 0)))
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    original_gate = invoke._check_invocation_send_gate
    gate_calls = 0

    def gate():
        nonlocal gate_calls
        gate_calls += 1
        if gate_calls == 1:
            original_gate()
            clock[0] += 3.0
            return
        if cancel_at == "retry_gate" and gate_calls == 2:
            raise cancelled
        original_gate()

    def sleep_or_cancel(_delay_s):
        clock[0] += 2.0
        if cancel_at == "retry_sleep":
            raise cancelled

    monkeypatch.setattr(invoke, "_check_invocation_send_gate", gate)
    monkeypatch.setattr(invoke, "_sleep_with_invocation_send_gate", sleep_or_cancel)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=3,
            initial_delay_s=0.01,
        )

    assert caught.value is cancelled
    assert dispatch.call_count == 1
    assert counts(caught.value.observed_usage) == (10, 5, 0)
    assert counts(caught.value.usage) == (10, 5, 0)
    assert caught.value.duration_s == (5.0 if cancel_at == "retry_sleep" else 3.0)


def test_cancellation_preserves_partial_known_fields(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    partial = {"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 2}}
    dispatch = Mock(return_value=(None, partial))
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    cancel_on_gate(monkeypatch, cancelled, 2)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=3,
            initial_delay_s=0.01,
        )

    assert caught.value is cancelled
    assert dispatch.call_count == 1
    assert caught.value.observed_usage.known_fields == frozenset({"input_tokens", "cached_input_tokens"})
    assert caught.value.observed_usage.input_tokens == 10
    assert caught.value.observed_usage.cached_input_tokens == 2
    assert caught.value.usage is None


def test_final_generic_failure_settles_elapsed_duration(run, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])

    def fail(*args, **kwargs):
        clock[0] += 3.0
        raise invoke.LLMInvokeError("unavailable", retryable=False)

    monkeypatch.setattr(invoke, "_invoke_openai", fail)

    with pytest.raises(invoke.LLMInvokeError) as caught:
        invoke._invoke_api(
            "prompt",
            api_backend(),
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=1,
        )

    assert caught.value.duration_s == 3.0
    assert caught.value._duration_observed is True


def test_correction_dispatch_cancel_keeps_initial_syntax_usage(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    calls = 0

    def dispatch_impl(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            clock[0] += 4.0
            return '{"unfinished":,}', metadata(7, 3, 1)
        clock[0] += 2.0
        raise cancelled

    dispatch = Mock(side_effect=dispatch_impl)
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=3,
        )

    assert caught.value is cancelled
    assert dispatch.call_count == 2
    assert counts(caught.value.observed_usage) == (7, 3, 1)
    assert counts(caught.value.usage) == (7, 3, 1)
    assert caught.value.duration_s == 6.0


def test_provider_dispatch_cancel_keeps_prior_retry_usage(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])

    def cancel_dispatch(*args, **kwargs):
        if not hasattr(cancel_dispatch, "calls"):
            cancel_dispatch.calls = 0
        cancel_dispatch.calls += 1
        if cancel_dispatch.calls == 1:
            return None, metadata(10, 5, 0)
        clock[0] += 4.0
        raise cancelled

    dispatch = Mock(side_effect=cancel_dispatch)
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=3,
            initial_delay_s=0.01,
        )

    assert caught.value is cancelled
    assert dispatch.call_count == 2
    assert counts(caught.value.observed_usage) == (10, 5, 0)
    assert counts(caught.value.usage) == (10, 5, 0)
    assert caught.value.duration_s == 4.0


def test_retry_loop_entry_cancel_keeps_prior_usage(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])

    def dispatch_impl(*args, **kwargs):
        clock[0] += 3.0
        return None, metadata(10, 5, 0)

    dispatch = Mock(side_effect=dispatch_impl)
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    cancel_on_gate(monkeypatch, cancelled, 3)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=3,
            initial_delay_s=0.01,
        )

    assert caught.value is cancelled
    assert dispatch.call_count == 1
    assert counts(caught.value.observed_usage) == (10, 5, 0)
    assert counts(caught.value.usage) == (10, 5, 0)
    assert caught.value.duration_s == 3.0


def test_correction_retry_loop_entry_cancel_keeps_initial_usage_once(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])

    def dispatch_impl(*args, **kwargs):
        clock[0] += 4.0
        return '{"unfinished":,}', metadata(7, 3, 1)

    dispatch = Mock(side_effect=dispatch_impl)
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    cancel_on_gate(monkeypatch, cancelled, 3)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=3,
        )

    assert caught.value is cancelled
    assert dispatch.call_count == 1
    assert counts(caught.value.observed_usage) == (7, 3, 1)
    assert counts(caught.value.usage) == (7, 3, 1)
    assert caught.value.duration_s == 4.0


def test_correction_gate_cancel_after_retry_keeps_usage_once(run, monkeypatch):
    cancelled = invoke.InvocationCancelledError()
    dispatch = Mock(
        side_effect=[
            (None, metadata(10, 5, 0)),
            ('{"broken":,}', metadata(7, 3, 1)),
        ]
    )
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    cancel_on_gate(monkeypatch, cancelled, 4)
    backend = api_backend()

    with pytest.raises(invoke.InvocationCancelledError) as caught:
        invoke._invoke_api(
            "prompt",
            backend,
            10,
            expected_keys=frozenset({"verdict", "reasoning"}),
            max_attempts=3,
            initial_delay_s=0.01,
        )

    assert caught.value is cancelled
    assert dispatch.call_count == 2
    assert counts(caught.value.observed_usage) == (17, 8, 1)
    assert counts(caught.value.usage) == (17, 8, 1)


def test_noncorrectable_json_retry_counts_each_reply_once(run, monkeypatch):
    first = metadata(7, 3, 1)
    second = metadata(11, 4, 2)
    corrected = '{"verdict":"DISMISSED","reasoning":"ok"}'
    calls = Mock(side_effect=[("plain reply", first), (corrected, second)])
    monkeypatch.setattr(invoke, "_invoke_openai", calls)
    backend = api_backend()

    result = invoke._invoke_api(
        "prompt",
        backend,
        10,
        expected_keys=frozenset({"verdict", "reasoning"}),
        max_attempts=2,
    )

    assert calls.call_count == 2
    assert counts(result.usage) == (18, 7, 3)
    assert result.usage.known_fields == frozenset(invoke._USAGE_FIELDS)


def test_json_correction_truncation_does_not_enter_wider_or_double_count(run):
    broken = '{"verdict":"DISMISSED",,"reasoning":"broken"}'
    result, calls, slept = run([(broken, metadata(7, 3, 1)), cut()], wider=True, attempts=2)
    assert calls.call_count == 2
    slept.assert_not_called()
    assert isinstance(result, invoke._TruncatedResponse)
    assert not result.retryable
    assert counts(result.observed_usage) == (17, 8, 3)
    assert all(call.args[1].max_tokens == 100 for call in calls.call_args_list)


@pytest.mark.parametrize(
    "failure",
    ["invalid", "nonstring", "envelope", "error", "truncated", "partial", "unknown", "cached_unknown"],
)
def test_wider_failure_retains_usage_and_original_exhaustion(run, monkeypatch, failure):
    original = invoke._exhaustion_error
    exhausted = []

    def capture(*args, **kwargs):
        error = original(*args, **kwargs)
        exhausted.append(error)
        return error

    monkeypatch.setattr(invoke, "_exhaustion_error", capture)
    responses = {
        "invalid": ("invalid", metadata(13, 6, 3)),
        "nonstring": (None, metadata(13, 6, 3)),
        "envelope": ('{"unrelated": true}', metadata(13, 6, 3)),
        "error": invoke.LLMInvokeError("synthetic", observed_usage=invoke.Usage(13, 6, 3)),
        "truncated": cut(13, 6, 3),
        "partial": ("invalid", metadata(13, None, 3)),
        "unknown": invoke.LLMInvokeError("synthetic unknown"),
        "cached_unknown": ("invalid", metadata(13, 6, None)),
    }
    result, calls, slept = run(
        [cut(), ("invalid", metadata(7, 3, 1)), ("invalid", metadata(11, 4, 2)), responses[failure]],
        wider=True,
    )
    assert result is exhausted[0]
    assert result.kind == "truncated" and not result.retryable
    assert "continuation exhausted after 2 attempts" in str(result)
    assert result.__cause__ is None
    assert calls.call_count == 4
    assert calls.call_args_list[-1].args[0] == "original prompt"
    assert [c.args[1].max_tokens for c in calls.call_args_list] == [100, 100, 100, 200]
    slept.assert_called_once_with(invoke._CONTINUE_DELAY_S)
    expected = (
        (28, 12, 5)
        if failure == "unknown"
        else (
            (41, 12, 8)
            if failure == "partial"
            else ((41, 18, 5) if failure == "cached_unknown" else (41, 18, 8))
        )
    )
    known = (
        set()
        if failure == "unknown"
        else (
            {"input_tokens", "cached_input_tokens"}
            if failure == "partial"
            else (
                {"input_tokens", "output_tokens"}
                if failure == "cached_unknown"
                else set(invoke._USAGE_FIELDS)
            )
        )
    )
    assert counts(result.observed_usage) == expected
    assert result.observed_usage.known_fields == frozenset(known)
    if failure in {"partial", "unknown"}:
        assert result.usage is None
    else:
        assert result.usage is result.observed_usage


def test_wider_failed_zero_is_known(run):
    result, calls, _ = run([cut(0, 0, 0)] + [("invalid", metadata(0, 0, 0))] * 3, wider=True)
    assert calls.call_count == 4
    assert counts(result.usage) == (0, 0, 0)
    assert result.usage.known_fields == frozenset(invoke._USAGE_FIELDS)


@pytest.mark.parametrize("mode", ["guard", "success", "breaker"])
def test_wider_callback_excludes_skip_success_and_breaker(monkeypatch, run, mode):
    # The run fixture installs network/process tripwires; helper dispatch is mocked too.
    backend = api_backend(output_token_limit=0 if mode == "guard" else 200)
    observe = Mock()
    breaker = invoke.TruncationBreakerError(1, 1)
    dispatch = (
        Mock(side_effect=breaker)
        if mode == "breaker"
        else Mock(return_value=('{"verdict":"DISMISSED","reasoning":"ok"}', metadata(13, 6, 3)))
    )
    monkeypatch.setattr(invoke, "_invoke_openai", dispatch)
    if mode == "breaker":
        with pytest.raises(invoke.TruncationBreakerError) as caught:
            invoke._retry_with_more_headroom(
                "p",
                backend,
                "synthetic",
                10,
                frozenset({"verdict", "reasoning"}),
                on_failure_usage=observe,
            )
        assert caught.value is breaker
    else:
        result = invoke._retry_with_more_headroom(
            "p", backend, "synthetic", 10, frozenset({"verdict", "reasoning"}), on_failure_usage=observe
        )
        assert (result is None) == (mode == "guard")
    assert dispatch.call_count == (0 if mode == "guard" else 1)
    observe.assert_not_called()


def test_syntax_correction_truncation_exits_before_continuation_control_paths(run):
    """After JSON syntax correction, a truncated reply never reaches continuation.

    initial_syntax_usage is only set together with correction_active, and the
    correction-active exit raises before the _TruncatedResponse continuation
    branch. So the continuation/wider control handlers that sum
    initial_syntax_usage cannot be reached from that state; the nearest
    reachable path is the correction-active truncation itself, which must
    still aggregate the syntax reply and the truncated reply exactly once.
    """
    result, calls, slept = run(
        [
            ('{"unfinished":,}', metadata(7, 3, 1)),
            cut(11, 4, 2),
            ("invalid", metadata(13, 6, 3)),
        ],
        wider=True,
        attempts=3,
    )

    assert calls.call_count == 2
    slept.assert_not_called()
    assert isinstance(result, invoke._TruncatedResponse)
    assert result.retryable is False
    assert counts(result.observed_usage) == (18, 7, 3)
    assert result.observed_usage.known_fields == frozenset(invoke._USAGE_FIELDS)
    assert counts(result.usage) == (18, 7, 3)
    assert all(call.args[1].max_tokens == 100 for call in calls.call_args_list)


class _DeadlineAuditHost:
    strict = False

    def start_send(self, request):
        raise AssertionError("admission deadline must stop before a host send")

    def warn(self, code):
        pass


def _admitted_limits():
    from code_forge.review_send_admission import ReviewSendLimits

    return ReviewSendLimits(
        max_inflight=1,
        max_sends=4,
        max_output_tokens=1000,
        max_request_bytes=100_000,
        deadline_s=15,
    )


def _audited_admission_backend():
    return BackendConfig(
        name="audited-admission",
        type="api",
        model="synthetic",
        format="openai",
        base_url="https://provider.invalid/v1",
        api_key_env="CONTINUATION_TEST_KEY",
        max_tokens=100,
        output_token_limit=0,
    )


def test_audited_continuation_admission_deadline_keeps_initial_usage(monkeypatch):
    from code_forge.invocation_send_audit import SendAuditScope
    from code_forge.review_send_admission import review_send_admission

    monkeypatch.setenv("CONTINUATION_TEST_KEY", "synthetic-not-secret")
    backend = _audited_admission_backend()
    original_impl = invoke._invoke_openai_impl
    prompts = []

    def expire_after_initial(prompt, backend, api_key, timeout_s, **kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            controller.deadline = time.monotonic() - 1
            # Let open_with_redirects enter transport, then expire before
            # _SendOpener.open's own pre-network deadline check.
            monkeypatch.setattr(
                "code_forge.invocation_redirect.time",
                SimpleNamespace(monotonic=lambda: controller.deadline - 0.001),
            )
            raise invoke._TruncatedResponse(
                "synthetic cut",
                '{"verdict":',
                metadata(13, 19, 0),
                100,
                kind="truncated",
                retryable=False,
            )
        return original_impl(prompt, backend, api_key, timeout_s, **kwargs)

    monkeypatch.setattr(invoke, "_invoke_openai_impl", expire_after_initial)
    scope = SendAuditScope(_DeadlineAuditHost())
    with review_send_admission(_admitted_limits()) as controller:
        with pytest.raises(invoke.SendDeadlineError) as caught:
            invoke._invoke_api(
                "original prompt",
                backend,
                10,
                expected_keys=frozenset({"verdict", "reasoning"}),
                max_attempts=1,
                _audit_scope=scope,
            )

    assert len(prompts) == 2
    assert caught.value.review_pre_network is True
    assert counts(caught.value.observed_usage) == (13, 19, 0)
    assert counts(caught.value.usage) == (13, 19, 0)


def test_audited_repair_admission_deadline_keeps_initial_usage(monkeypatch):
    from code_forge.review_send_admission import review_send_admission

    monkeypatch.setenv("CONTINUATION_TEST_KEY", "synthetic-not-secret")
    backend = _audited_admission_backend()
    original_impl = invoke._invoke_openai_impl
    prompts = []

    def expire_after_initial(prompt, backend, api_key, timeout_s, **kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            controller.deadline = time.monotonic() - 1
            monkeypatch.setattr(
                "code_forge.invocation_redirect.time",
                SimpleNamespace(monotonic=lambda: controller.deadline - 0.001),
            )
            return (
                '{"findings":[{"file":"a.py","line_range":[3,5]}]}',
                metadata(10, 4, 3),
            )
        return original_impl(prompt, backend, api_key, timeout_s, **kwargs)

    monkeypatch.setattr(invoke, "_invoke_openai_impl", expire_after_initial)
    with review_send_admission(_admitted_limits()) as controller:
        with pytest.raises(invoke.SendDeadlineError) as caught:
            invoke.llm_invoke(
                "review a.py",
                backend,
                90,
                max_attempts=1,
                host_audit=_DeadlineAuditHost(),
            )

    assert len(prompts) == 2
    assert caught.value.review_pre_network is True
    assert counts(caught.value.observed_usage) == (10, 4, 3)
    assert counts(caught.value.usage) == (10, 4, 3)


def test_send_gate_cancel_marks_review_pre_network_only_under_admission():
    from code_forge.review_send_admission import review_send_admission

    gate = invoke._InvocationSendGate()
    gate.cancel()
    token = invoke._ACTIVE_INVOCATION_SEND_GATE.set(gate)
    try:
        with pytest.raises(invoke.InvocationCancelledError) as outside:
            invoke._check_invocation_send_gate()
        assert outside.value.review_pre_network is False
        with review_send_admission(_admitted_limits()):
            with pytest.raises(invoke.InvocationCancelledError) as inside:
                invoke._check_invocation_send_gate()
            assert inside.value.review_pre_network is True
    finally:
        invoke._ACTIVE_INVOCATION_SEND_GATE.reset(token)
