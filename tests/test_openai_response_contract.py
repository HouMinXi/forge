"""Operator-facing and recovery contracts for OpenAI-format responses."""

import json
from unittest.mock import Mock, patch

import pytest

from code_forge.backend import BackendConfig
from code_forge.llm_invoke import LLMInvokeError, _TruncatedResponse, _invoke_openai


def _invoke(payload, *, max_tokens=0):
    backend = BackendConfig(
        name="sample",
        type="api",
        model="test-model",
        format="openai",
        base_url="https://example.test",
        api_key_env="TEST_KEY",
        max_tokens=max_tokens,
    )
    response = Mock()
    response.read.return_value = json.dumps(payload).encode("utf-8")
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    with patch("urllib.request.urlopen", return_value=response):
        return _invoke_openai("prompt", backend, api_key="test-key", timeout_s=10)


def _response(*, finish="length", input_tokens=12, output_tokens=1):
    return {
        "choices": [{"message": {"content": '{"partial":'}, "finish_reason": finish}],
        "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens},
    }


def test_bad_response_is_nonretryable_and_identifies_backend():
    with pytest.raises(LLMInvokeError) as caught:
        _invoke({"choices": []})
    assert type(caught.value) is LLMInvokeError
    assert str(caught.value) == "unexpected response structure from sample backend"
    assert caught.value.retryable is False
    assert isinstance(caught.value.__cause__, IndexError)


def test_abandoned_stream_discards_partial_response_and_can_retry():
    with pytest.raises(LLMInvokeError) as caught:
        _invoke(_response(finish="error"))
    assert type(caught.value) is LLMInvokeError
    assert str(caught.value) == (
        "sample backend stream ended with finish_reason=error; partial response discarded"
    )
    assert caught.value.retryable is True
    assert caught.value.exit_code == 0


def test_length_below_requested_cap_does_not_infer_cause():
    with pytest.raises(_TruncatedResponse) as caught:
        _invoke(_response(), max_tokens=8)
    exc = caught.value
    assert str(exc) == (
        "sample backend response truncated at 1 output tokens "
        "(finish_reason=length, input=12). The configured "
        "output cap is 8. The reply stopped below that cap; "
        "inspect the provider response before changing the output budget."
    )
    assert exc.content == '{"partial":'
    assert exc.usage_data == {"prompt_tokens": 12, "completion_tokens": 1}
    assert exc.resolved_cap == 8
    assert exc.output_limit_reported is False
    assert exc.kind == "truncated"
    assert exc.retryable is False


@pytest.mark.parametrize("output_tokens, cap", [(8, 8), (0, 1)])
def test_length_reports_budget_evidence_only_when_usage_matches_cap(output_tokens, cap):
    with pytest.raises(_TruncatedResponse) as caught:
        _invoke(_response(output_tokens=output_tokens), max_tokens=cap)
    exc = caught.value
    assert f"requested output capacity ({cap} tokens)" in str(exc)
    assert exc.output_limit_reported is (output_tokens == cap)
    if exc.output_limit_reported:
        assert "check the configured output budget" in str(exc).lower()
    else:
        assert "does not establish" in str(exc)
    assert "raise" not in str(exc).lower()
    assert exc.content == '{"partial":'
    assert exc.usage_data == {"prompt_tokens": 12, "completion_tokens": output_tokens}
    assert exc.resolved_cap == cap
    assert exc.kind == "truncated"
    assert exc.retryable is False


def test_length_without_usable_cap_does_not_infer_cause():
    with pytest.raises(_TruncatedResponse) as caught:
        _invoke(_response(output_tokens=3))
    exc = caught.value
    assert str(exc) == (
        "sample backend response truncated (finish_reason=length, "
        "input=12 output=3). Review output truncated: no usable "
        "output cap is configured for this backend. "
        "The reply does not establish the cause."
    )
    assert exc.content == '{"partial":'
    assert exc.usage_data == {"prompt_tokens": 12, "completion_tokens": 3}
    assert exc.resolved_cap == 0
    assert exc.output_limit_reported is False
    assert exc.kind == "truncated"
    assert exc.retryable is False


@pytest.mark.parametrize(
    "output_tokens, cap",
    [
        pytest.param(None, 8, id="missing"),
        pytest.param(True, 1, id="boolean"),
        pytest.param(8.5, 8, id="fractional"),
    ],
)
def test_invalid_completion_usage_does_not_establish_output_limit(output_tokens, cap):
    payload = _response(output_tokens=output_tokens)
    if output_tokens is None:
        del payload["usage"]["completion_tokens"]

    with pytest.raises(_TruncatedResponse) as caught:
        _invoke(payload, max_tokens=cap)

    assert caught.value.kind == "truncated"
    assert caught.value.output_limit_reported is False
    assert "Check the configured output budget" not in str(caught.value)


def test_missing_finish_reason_does_not_invent_a_completion_status():
    payload = _response(finish="stop")
    del payload["choices"][0]["finish_reason"]
    content, usage = _invoke(payload)
    assert content == '{"partial":'
    assert usage == {"prompt_tokens": 12, "completion_tokens": 1}


def test_finished_response_preserves_completion_reason_for_json_recovery():
    content, usage = _invoke(_response(finish="stop"))
    assert content == '{"partial":'
    assert usage == {
        "prompt_tokens": 12,
        "completion_tokens": 1,
        "_forge_finish_reason": "stop",
    }


@pytest.mark.parametrize(
    "initial_finish, continuation_finish",
    [
        pytest.param("length", "length", id="explicit-limit"),
        pytest.param("stop", "stop", id="cut-json"),
        pytest.param("stop", "length", id="limit-only-in-continuation"),
        pytest.param("length", "stop", id="limit-only-in-initial"),
    ],
)
def test_recovery_exhaustion_keeps_only_observed_limit_evidence(
    initial_finish, continuation_finish, monkeypatch
):
    from code_forge.llm_invoke import llm_invoke

    monkeypatch.setenv("TEST_KEY", "synthetic")
    backend = BackendConfig(
        name="sample",
        type="api",
        model="test-model",
        format="openai",
        base_url="https://example.test",
        api_key_env="TEST_KEY",
        max_tokens=8,
    )
    # Use the same partial body and token count at each step. Only the
    # finish reason differs; the exhausted error describes the initial cut.
    responses = []
    for finish in (initial_finish, continuation_finish, continuation_finish):
        response = Mock()
        response.read.return_value = json.dumps(_response(finish=finish, output_tokens=8)).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        responses.append(response)
    with (
        patch("urllib.request.urlopen", side_effect=responses) as transport,
        patch("time.sleep"),
        pytest.raises(LLMInvokeError) as caught,
    ):
        llm_invoke("prompt", backend=backend)
    assert transport.call_count == 3
    exc = caught.value
    assert exc.kind == "truncated"
    assert exc.retryable is False
    assert "continuation exhausted" in str(exc)
    assert exc.output_limit_reported is (initial_finish == "length")
    assert "at provider cap" not in str(exc)


def test_breaker_preserves_current_reply_evidence_but_not_for_unsent_call(monkeypatch):
    from code_forge.llm_invoke import TruncationBreaker, TruncationBreakerError, llm_invoke

    monkeypatch.setenv("TEST_KEY", "synthetic")
    backend = BackendConfig(
        name="sample",
        type="api",
        model="test-model",
        format="openai",
        base_url="https://example.test",
        api_key_env="TEST_KEY",
        max_tokens=8,
    )
    response = Mock()
    response.read.return_value = json.dumps(_response(output_tokens=8)).encode()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    breaker = TruncationBreaker(threshold=1)
    with patch("urllib.request.urlopen", return_value=response) as transport:
        with pytest.raises(TruncationBreakerError) as acquired:
            llm_invoke("first", backend=backend, continuation_breaker=breaker)
        with pytest.raises(TruncationBreakerError) as unsent:
            llm_invoke("second", backend=backend, continuation_breaker=breaker)

    transport.assert_called_once()
    assert acquired.value.output_limit_reported is True
    assert unsent.value.output_limit_reported is False
