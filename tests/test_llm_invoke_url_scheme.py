"""Tests for the URL scheme guard and exception chaining in llm_invoke.

The scheme guard fails closed when a configured endpoint URL is not
http/https: a tampered base_url would otherwise turn the LLM call into a
local file read or an unexpected protocol dial. The chaining pins keep
diagnostic causality attached to raised errors.
"""

import os
from unittest.mock import Mock, patch

import pytest

from code_forge.llm_invoke import (
    BackendConfig,
    LLMInvokeError,
    _invoke_anthropic,
    _invoke_api,
    _invoke_openai,
    _invoke_openai_impl,
    _invoke_vertex,
    _is_explicit_local_url,
    _require_http_scheme,
    llm_invoke,
)


def _api_backend(base_url="https://example.com", fmt="openai"):
    return BackendConfig(
        name="test",
        type="api",
        model="model",
        format=fmt,
        base_url=base_url,
        api_key_env="TEST_KEY",
    )


class TestRequireHttpScheme:
    def test_accepts_http_and_https(self):
        _require_http_scheme("http://localhost:8080/v1")
        _require_http_scheme("https://api.example.com")

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "ftp://example.com/x",
            "gopher://example.com",
            "//example.com/no-scheme",
            "",
        ],
    )
    def test_rejects_non_http_schemes_fail_closed(self, url):
        with pytest.raises(LLMInvokeError, match="scheme") as excinfo:
            _require_http_scheme(url)
        assert excinfo.value.retryable is False


class TestSchemeGuardAtInvokeSites:
    def test_openai_rejects_file_scheme_before_network(self):
        backend = _api_backend(base_url="file:///etc")
        with (
            patch.dict(os.environ, {"TEST_KEY": "sk-test"}),
            patch("code_forge.llm_invoke.urllib.request.urlopen") as m_open,
        ):
            with pytest.raises(LLMInvokeError, match="scheme"):
                _invoke_openai("prompt", backend, "sk-test", 30)
        m_open.assert_not_called()

    def test_anthropic_rejects_file_scheme_before_network(self):
        backend = _api_backend(base_url="file:///etc", fmt="anthropic")
        with patch("code_forge.llm_invoke.urllib.request.urlopen") as m_open:
            with pytest.raises(LLMInvokeError, match="scheme"):
                _invoke_anthropic("prompt", backend, "sk-test", 30)
        m_open.assert_not_called()

    def test_vertex_guard_runs_on_final_url(self):
        backend = BackendConfig(
            name="test",
            type="api",
            model="m",
            format="vertex",
            base_url="https://example.com",
            api_key_env="TEST_KEY",
            project_id="p",
            region="global",
        )
        fake_creds = Mock(token="t")
        import google.auth

        with (
            patch.object(google.auth, "default", return_value=(fake_creds, None)),
            patch("code_forge.llm_invoke._build_vertex_url", return_value="file:///etc/shadow"),
            patch("code_forge.llm_invoke.urllib.request.urlopen") as m_open,
        ):
            with pytest.raises(LLMInvokeError, match="scheme"):
                _invoke_vertex("prompt", backend, 30)
        m_open.assert_not_called()


class TestExceptionChaining:
    def test_budget_exhaustion_suppresses_misleading_chain(self):
        """The spent-budget error must not chain to the last cut-off reply:
        its message already names every attempt and reason (raise-from-None).
        """
        from code_forge.llm_invoke import _TruncatedResponse

        def _truncated():
            return _TruncatedResponse(
                "backend response truncated (finish_reason=length)",
                content='{"partial": ',
                usage_data={"prompt_tokens": 5, "completion_tokens": 5},
                resolved_cap=1024,
            )

        backend = _api_backend()
        side_effect = [
            _truncated(),
            ("plain prose, no json", {"prompt_tokens": 1, "completion_tokens": 1}),
            ("still no json", {"prompt_tokens": 1, "completion_tokens": 1}),
            _truncated(),
        ]
        with (
            patch.dict(os.environ, {"TEST_KEY": "sk-test"}),
            patch("code_forge.llm_invoke._invoke_openai", side_effect=side_effect),
            patch("time.sleep"),
        ):
            with pytest.raises(LLMInvokeError, match="exhausted") as excinfo:
                llm_invoke("p", backend=backend, max_attempts=5)
        assert excinfo.value.__suppress_context__ is True


class TestExplicitLocalUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/v1/chat/completions",
            "http://127.0.0.1:8080/v1/chat/completions",
        ],
    )
    def test_accepts_loopback_http(self, url):
        assert _is_explicit_local_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8080/v1\n",
            "http://127.0.0.1:8080/v1\x00",
            "http://127.0.0.1:8080/v1\x7f",
            "http://127.0.0.1\\@evil.example/v1",
            "http://127.0.0.1 :8080/v1",
            "http://127.0.0.1:8080/v1?x=1",
            "http://127.0.0.1:8080/v1#frag",
            "http://user@127.0.0.1:8080/v1",
            "http://127.0.0.1.evil.example/v1",
            "https://127.0.0.1/v1",
            "http://[::1]/v1",
            "http://[::1/v1",
        ],
    )
    def test_rejects_ambiguous_or_nonlocal(self, url):
        assert _is_explicit_local_url(url) is False


def test_invoke_openai_prompt_annotation_accepts_local_evidence_input():
    from typing import get_args, get_type_hints

    import code_forge.llm_invoke as invoke
    from code_forge.visible_evidence import LocalEvidenceInput

    hints = get_type_hints(
        invoke._invoke_openai,
        globalns={**vars(invoke), "LocalEvidenceInput": LocalEvidenceInput},
    )
    assert set(get_args(hints["prompt"])) == {str, LocalEvidenceInput}


def test_admission_rejects_non_openai_sibling_entries():
    from code_forge.review_send_admission import ReviewSendLimits, review_send_admission

    limits = ReviewSendLimits(
        max_inflight=1,
        max_sends=1,
        max_output_tokens=100,
        max_request_bytes=1000,
        deadline_s=5,
    )
    anthropic = _api_backend(fmt="anthropic")
    vertex = BackendConfig(
        name="test",
        type="api",
        model="m",
        format="vertex",
        base_url="https://example.com",
        api_key_env="TEST_KEY",
        project_id="p",
        region="global",
    )
    with review_send_admission(limits):
        for call in (
            lambda: _invoke_api("prompt", anthropic, 10),
            lambda: _invoke_anthropic("prompt", anthropic, "sk-test", 10),
            lambda: _invoke_vertex("prompt", vertex, 10),
            lambda: _invoke_openai_impl("prompt", anthropic, "sk-test", 10),
            lambda: _invoke_openai("prompt", anthropic, "sk-test", 10),
        ):
            with pytest.raises(LLMInvokeError, match="requires OpenAI API") as caught:
                call()
            assert caught.value.kind == "send_budget"
            assert caught.value.retryable is False
