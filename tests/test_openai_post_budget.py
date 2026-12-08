"""Explicit POST retry policy tests (no external transport)."""

from dataclasses import replace
from http.client import IncompleteRead
import importlib
from io import BytesIO
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from code_forge.backend import load_backend_configs
from code_forge.errors import CliError

invoke = importlib.import_module("code_forge.llm_invoke")
URL = "http://127.0.0.1:9/v1"


def config(**kwargs):
    return dict(
        type="api", format="openai", model="fixture", base_url=URL, api_key_env="TEST_KEY", **kwargs
    )


def read_config(entry):
    return load_backend_configs({"backends": {"fixture": entry}})[0]


@pytest.mark.parametrize("value", [True, -1, 4, "3"])
def test_invalid_limit(value):
    with pytest.raises(CliError, match="openai_post_attempt_limit"):
        read_config(config(openai_post_attempt_limit=value))


def test_unsupported_configuration():
    entry = config(openai_post_attempt_limit=3)
    entry["format"] = "anthropic"
    with pytest.raises(CliError, match="requires api/openai"):
        read_config(entry)
    with pytest.raises(CliError, match="only valid on api"):
        read_config(dict(type="cli", openai_post_attempt_limit=3))


def test_optional_config_default():
    assert read_config(config()).openai_post_attempt_limit == 0
    assert read_config(config(openai_post_attempt_limit=3)).openai_post_attempt_limit == 3


def test_runtime_rejects_unsupported_transport():
    b = read_config(config(openai_post_attempt_limit=3))
    with pytest.raises(invoke.LLMInvokeError, match="requires api/openai"):
        invoke.llm_invoke("benign fixture", replace(b, format="anthropic"))


@pytest.mark.parametrize("status, expected", [(503, 3), (429, 1), (302, 1), (500, 1)])
def test_explicit_status_policy(monkeypatch, status, expected):
    b = read_config(config(openai_post_attempt_limit=3))
    monkeypatch.setenv("TEST_KEY", "fixture-only")
    seen = []

    def opener(handler):
        from types import SimpleNamespace
        from code_forge.invocation_redirect import _NoRedirect

        assert isinstance(handler, _NoRedirect)

        def fail(req, **kw):
            seen.append(req.data)
            raise HTTPError(req.full_url, status, "offline", {}, BytesIO(b"fixture"))

        return SimpleNamespace(open=fail)

    monkeypatch.setattr(invoke.urllib.request, "build_opener", opener)
    monkeypatch.setattr(invoke.time, "sleep", lambda *_: None)
    with pytest.raises(invoke.LLMInvokeError) as error:
        invoke.llm_invoke("benign fixture", b)
    assert error.value.exit_code == status
    assert len(seen) == expected and len(set(seen)) == 1
    assert invoke._OPENAI_POST_BUDGET.get() is None


@pytest.mark.parametrize("broken_read", [False, True], ids=["short-body", "read-error"])
def test_unaudited_503_body_is_diagnostic_not_a_wire_receipt(monkeypatch, broken_read):
    from types import SimpleNamespace

    b = read_config(config(openai_post_attempt_limit=2))
    monkeypatch.setenv("TEST_KEY", "fixture-only")
    seen = []
    reads = []

    class ShortBody(BytesIO):
        def read(self, size=-1):
            reads.append(size)
            if broken_read:
                raise IncompleteRead(b"short", 95)
            return super().read(size)

    def open_request(req, **_):
        seen.append((req.full_url, req.data))
        if len(seen) == 1:
            # An advertised 100 bytes, with only a five-byte diagnostic prefix.
            raise HTTPError(req.full_url, 503, "offline", {"Content-Length": "100"}, ShortBody(b"short"))
        raise HTTPError(req.full_url, 429, "stop", {}, BytesIO(b"fixture"))

    monkeypatch.setattr(
        invoke.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_request)
    )
    monkeypatch.setattr(invoke.time, "sleep", lambda *_: None)

    if broken_read:
        with pytest.raises(IncompleteRead):
            invoke.llm_invoke("benign fixture", b)
        assert len(seen) == 1
    else:
        with pytest.raises(invoke.LLMInvokeError) as error:
            invoke.llm_invoke("benign fixture", b)
        assert error.value.exit_code == 429
        assert len(seen) == 2 and seen[0] == seen[1]
    assert len(reads) == 1 and reads[0] > 0
    assert invoke._OPENAI_POST_BUDGET.get() is None


def test_guard_rejects_a_changed_repeat_or_unacknowledged_send():
    guard = invoke._OpenAIPostBudget(3)
    req = Request(URL, data=b"fixture", method="POST")  # noqa: S310 - fixed loopback request; not opened
    guard.reserve(req)
    with pytest.raises(invoke.LLMInvokeError, match="refuses"):
        guard.reserve(req)
    guard.retry_503 = True
    with pytest.raises(invoke.LLMInvokeError, match="refuses"):
        guard.reserve(Request(URL, data=b"other", method="POST"))  # noqa: S310 - not opened
    guard.reserve(req)
    guard.retry_503 = True
    guard.reserve(req)
    guard.retry_503 = True
    with pytest.raises(invoke.LLMInvokeError, match="limit reached"):
        guard.reserve(req)
    assert guard.attempts == 3
