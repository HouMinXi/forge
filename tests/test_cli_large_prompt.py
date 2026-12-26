# SPDX-License-Identifier: Apache-2.0
"""Issue #108: a CLI prompt larger than Linux MAX_ARG_STRLEN (131072 bytes)
must reach the CLI instead of failing execve with E2BIG."""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

import code_forge.llm_invoke as invoke
from code_forge.backend import BackendConfig

# A fake CLI honouring the documented contract: prompt as the positional
# after -p, or on stdin when no prompt argument is given.
RECORDER = r"""#!{python}
import json, sys
args = sys.argv[1:]
prompt = None
if args and args[0] == "-p" and len(args) > 1 and not args[1].startswith("--"):
    prompt, via = args[1], "argv"
else:
    prompt, via = sys.stdin.read(), "stdin"
with open({out!r}, "w") as f:
    json.dump({{"via": via, "len": len(prompt.encode()), "head": prompt[:20], "tail": prompt[-20:], "argv": args[:1] + [a for a in args[1:] if a.startswith("--")]}}, f)
sys.stdout.write(json.dumps({{"type": "result", "result": json.dumps({{"ok": True}})}}))
"""


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    out = tmp_path / "seen.json"
    path = tmp_path / "fake-cli"
    path.write_text(RECORDER.format(python=sys.executable, out=str(out)))
    path.chmod(0o755)
    monkeypatch.setattr(invoke, "shutil", SimpleNamespace(which=lambda name: str(path)))
    return out


def _backend(command="claude", **kw):
    # which() is patched, so "claude" resolves to the fake recorder; the name
    # is what auto mode uses to decide whether stdin is known to work.
    return BackendConfig(name="cli-test", type="cli", command=command, model="m", **kw)


@pytest.mark.parametrize("size", [131_073, 200_000, 1_000_001])
def test_prompt_over_max_arg_strlen_succeeds(fake_cli, size):
    prompt = "H" * 10 + "é" * ((size - 20) // 2) + "T" * 10
    result = invoke._invoke_cli(prompt, _backend(), timeout_s=60)
    assert result.content == {"ok": True}
    seen = json.loads(fake_cli.read_text())
    assert seen["via"] == "stdin"
    assert seen["len"] == len(prompt.encode())
    assert seen["head"] == prompt[:20] and seen["tail"] == prompt[-20:]
    assert seen["argv"] == ["-p", "--model", "--output-format", "--input-format"]


def test_small_prompt_keeps_argv(fake_cli):
    result = invoke._invoke_cli("short prompt", _backend(), timeout_s=60)
    assert result.content == {"ok": True}
    assert json.loads(fake_cli.read_text())["via"] == "argv"


def test_prompt_via_argv_forces_argv_small(fake_cli):
    invoke._invoke_cli("short", _backend(prompt_via="argv"), timeout_s=60)
    assert json.loads(fake_cli.read_text())["via"] == "argv"


def test_prompt_via_stdin_forces_stdin_small(fake_cli):
    invoke._invoke_cli("short", _backend(prompt_via="stdin"), timeout_s=60)
    seen = json.loads(fake_cli.read_text())
    assert seen["via"] == "stdin" and seen["len"] == 5


def test_threshold_boundary(fake_cli):
    invoke._invoke_cli("a" * invoke.CLI_ARGV_PROMPT_LIMIT, _backend(), timeout_s=60)
    assert json.loads(fake_cli.read_text())["via"] == "argv"
    invoke._invoke_cli("a" * (invoke.CLI_ARGV_PROMPT_LIMIT + 1), _backend(), timeout_s=60)
    assert json.loads(fake_cli.read_text())["via"] == "stdin"
    assert invoke.CLI_ARGV_PROMPT_LIMIT < 131072


def test_prompt_via_config():
    from code_forge.backend import load_backend_configs
    from code_forge.errors import CliError

    (cfg,) = load_backend_configs(
        {"backends": {"c": {"type": "cli", "command": "x", "prompt_via": "stdin"}}}
    )
    assert cfg.prompt_via == "stdin"
    (cfg,) = load_backend_configs({"backends": {"c": {"type": "cli", "command": "x"}}})
    assert cfg.prompt_via == "auto"
    with pytest.raises(CliError):
        load_backend_configs({"backends": {"c": {"type": "cli", "command": "x", "prompt_via": "file"}}})


def test_custom_proxy_auto_large_prompt_fails_loudly(fake_cli, monkeypatch):
    calls = []
    monkeypatch.setattr(
        invoke.subprocess, "Popen", lambda *a, **k: calls.append(a) or pytest.fail("spawned")
    )
    with pytest.raises(invoke.LLMInvokeError) as caught:
        invoke._invoke_cli("x" * 200_000, _backend(command="/usr/local/bin/my-proxy"), timeout_s=60)
    assert "prompt_via: stdin" in str(caught.value)
    from code_forge._duration import _failure_duration

    assert _failure_duration(caught.value) is None
    assert calls == []


def test_custom_proxy_opted_into_stdin_gets_prompt_without_input_format(fake_cli):
    prompt = "y" * 200_000
    invoke._invoke_cli(prompt, _backend(command="my-proxy", prompt_via="stdin"), timeout_s=60)
    seen = json.loads(fake_cli.read_text())
    assert seen["via"] == "stdin" and seen["len"] == len(prompt)
    assert seen["argv"] == ["-p", "--model", "--output-format"]


def test_custom_proxy_small_prompt_unchanged(fake_cli):
    invoke._invoke_cli("short", _backend(command="my-proxy"), timeout_s=60)
    assert json.loads(fake_cli.read_text())["via"] == "argv"


def test_windows_threshold(monkeypatch):
    assert invoke._argv_prompt_limit() == invoke.CLI_ARGV_PROMPT_LIMIT
    monkeypatch.setattr(invoke.os, "name", "nt")
    assert invoke._argv_prompt_limit() == invoke.CLI_ARGV_PROMPT_LIMIT_WINDOWS == 16384


def test_windows_mid_size_prompt_uses_stdin_for_claude(fake_cli, monkeypatch):
    monkeypatch.setattr(
        invoke, "_argv_prompt_limit", lambda binary="": invoke.CLI_ARGV_PROMPT_LIMIT_WINDOWS
    )
    invoke._invoke_cli("z" * 20_000, _backend(), timeout_s=60)
    assert json.loads(fake_cli.read_text())["via"] == "stdin"


@pytest.mark.parametrize("value", [["stdin"], {"a": 1}, 3, True])
def test_prompt_via_non_string_is_a_config_error(value):
    from code_forge.backend import load_backend_configs
    from code_forge.errors import CliError

    with pytest.raises(CliError, match="invalid prompt_via"):
        load_backend_configs({"backends": {"c": {"type": "cli", "command": "x", "prompt_via": value}}})


def test_prompt_via_rejected_on_api_backend():
    from code_forge.backend import load_backend_configs
    from code_forge.errors import CliError

    entry = {
        "type": "api",
        "format": "openai",
        "base_url": "https://example.invalid/v1",
        "api_key_env": "K",
        "model": "m",
        "prompt_via": "stdin",
    }
    with pytest.raises(CliError, match="only valid on cli"):
        load_backend_configs({"backends": {"a": entry}})


def test_windows_batch_threshold(monkeypatch):
    monkeypatch.setattr(invoke.os, "name", "nt")
    assert invoke._argv_prompt_limit(r"C:\npm\claude.cmd") == invoke.CLI_ARGV_PROMPT_LIMIT_WINDOWS_BATCH
    assert invoke._argv_prompt_limit(r"C:\tools\proxy.BAT") == invoke.CLI_ARGV_PROMPT_LIMIT_WINDOWS_BATCH
    assert invoke._argv_prompt_limit(r"C:\bin\claude.exe") == invoke.CLI_ARGV_PROMPT_LIMIT_WINDOWS
    assert invoke.CLI_ARGV_PROMPT_LIMIT_WINDOWS_BATCH < 8191


def test_claude_cmd_is_known_stdin_reader(fake_cli):
    prompt = "c" * 200_000
    invoke._invoke_cli(prompt, _backend(command="claude.cmd"), timeout_s=60)
    seen = json.loads(fake_cli.read_text())
    assert seen["via"] == "stdin" and seen["len"] == len(prompt)
    assert "--input-format" in seen["argv"]


def test_prompt_via_null_means_default_like_other_fields():
    # Same as other optional backend fields (e.g. timeout_s: null -> default).
    from code_forge.backend import load_backend_configs

    (cfg,) = load_backend_configs(
        {"backends": {"c": {"type": "cli", "command": "x", "prompt_via": None}}}
    )
    assert cfg.prompt_via == "auto"
    (other,) = load_backend_configs(
        {"backends": {"c": {"type": "cli", "command": "x", "timeout_s": None}}}
    )
    assert other.timeout_s == 0


_PARSED = {"findings": [{"file": "a.py", "line_range": [3, 5]}]}
_EXCERPTS = [{"file": "a.py", "start_line": 3, "end_line": 5, "content": "x = 1"}]


@pytest.mark.parametrize(
    "shared_deadline,timeout_s,expected_timeout",
    [(103.0, 90, 3.0), (200.0, 90, 90), (190.0, 90, 90)],
)
def test_cli_excerpt_repair_clamps_timeout_to_remaining_shared_budget(
    monkeypatch, shared_deadline, timeout_s, expected_timeout
):
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    calls = []
    follow = invoke.LLMResult(
        content={"code_excerpts": _EXCERPTS}, usage=invoke.Usage(4, 2), duration_s=1.5
    )

    def fake_cli(prompt, backend, got_timeout, **kwargs):
        calls.append(got_timeout)
        return follow

    monkeypatch.setattr(invoke, "_invoke_cli", fake_cli)
    token = invoke._INVOKE_SHARED_DEADLINE.set(shared_deadline)
    try:
        repaired, usage, duration = invoke._repair_missing_excerpts(
            _PARSED, "review a.py", _backend(), timeout_s
        )
    finally:
        invoke._INVOKE_SHARED_DEADLINE.reset(token)
    assert calls == [expected_timeout]
    assert repaired["code_excerpts"] == _EXCERPTS
    assert usage == invoke.Usage(4, 2)
    assert duration == 1.5


def test_cli_excerpt_repair_already_expired_shared_budget_raises(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        invoke, "_invoke_cli", lambda *a, **k: pytest.fail("expired shared budget sent a request")
    )
    token = invoke._INVOKE_SHARED_DEADLINE.set(100.0)
    try:
        with pytest.raises(invoke.SendDeadlineError) as caught:
            invoke._repair_missing_excerpts(_PARSED, "review a.py", _backend(), 90)
        assert invoke._IN_EXCERPT_REPAIR.get() is False
    finally:
        invoke._INVOKE_SHARED_DEADLINE.reset(token)
    assert caught.value.duration_s == 0.0
    assert caught.value._forge_deadline_source == "shared"
    assert invoke._is_shared_deadline_error(caught.value)


@pytest.mark.parametrize(
    "shared_deadline,timeout_s,end_clock,expected,strict_disabled",
    [
        (105.0, 90, 106.0, "send_deadline", False),
        (105.0, 90, 106.0, "send_deadline", True),
        (200.0, 90, 106.0, "llm_error", False),
        (105.0, 90, 103.0, "llm_error", False),
        (105.0, 3, 106.0, "llm_error", False),
    ],
)
def test_cli_excerpt_repair_timeout_converts_only_when_shared_binding_expired(
    monkeypatch, shared_deadline, timeout_s, end_clock, expected, strict_disabled
):
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    failure = invoke.LLMInvokeError(
        "LLM subprocess timed out after 5s", is_timeout=True, observed_usage=invoke.Usage(5, 7, 0)
    )

    def fake_cli(prompt, backend, got_timeout, **kwargs):
        assert got_timeout == min(timeout_s, shared_deadline - 100.0)
        clock[0] = end_clock
        raise failure

    monkeypatch.setattr(invoke, "_invoke_cli", fake_cli)
    token = invoke._INVOKE_SHARED_DEADLINE.set(shared_deadline)
    scope = SimpleNamespace(strict=True, disabled=True) if strict_disabled else None
    try:
        if expected == "send_deadline":
            with pytest.raises(invoke.SendDeadlineError) as caught:
                invoke._repair_missing_excerpts(
                    _PARSED,
                    "review a.py",
                    _backend(),
                    timeout_s,
                    **({"_audit_scope": scope} if scope is not None else {}),
                )
            assert caught.value.__cause__ is failure
            assert caught.value.duration_s == end_clock - 100.0
            assert caught.value._forge_deadline_source == "shared"
            assert caught.value.observed_usage == invoke.Usage(5, 7, 0)
        else:
            repaired, usage, duration = invoke._repair_missing_excerpts(
                _PARSED, "review a.py", _backend(), timeout_s
            )
            assert repaired is _PARSED
            assert usage == invoke.Usage(5, 7, 0)
            assert duration == end_clock - 100.0
        assert invoke._IN_EXCERPT_REPAIR.get() is False
    finally:
        invoke._INVOKE_SHARED_DEADLINE.reset(token)


def test_cli_excerpt_repair_non_timeout_failure_after_shared_expiry_stays_llm_error(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    failure = invoke.LLMInvokeError("LLM subprocess exited with code -1", exit_code=-1, retryable=False)

    def fake_cli(prompt, backend, got_timeout, **kwargs):
        assert got_timeout == 5.0
        clock[0] = 106.0
        raise failure

    monkeypatch.setattr(invoke, "_invoke_cli", fake_cli)
    token = invoke._INVOKE_SHARED_DEADLINE.set(105.0)
    try:
        with pytest.raises(invoke.LLMInvokeError) as caught:
            invoke._repair_missing_excerpts(
                _PARSED,
                "review a.py",
                _backend(),
                90,
                _audit_scope=SimpleNamespace(strict=True, disabled=True),
            )
        assert caught.value is failure
        assert type(caught.value) is invoke.LLMInvokeError
        assert not isinstance(caught.value, invoke.SendDeadlineError)
        assert invoke._IN_EXCERPT_REPAIR.get() is False
    finally:
        invoke._INVOKE_SHARED_DEADLINE.reset(token)


@pytest.mark.parametrize("outcome", ["success", "initial_failure", "repair_failure"])
def test_cli_shared_deadline_token_resets_on_success_and_failure(monkeypatch, outcome):
    clock = [100.0]
    monkeypatch.setattr(invoke.time, "monotonic", lambda: clock[0])
    seen = []

    def fake_cli(prompt, backend, timeout_s, **kwargs):
        seen.append((invoke._INVOKE_SHARED_DEADLINE.get(), timeout_s, invoke._IN_EXCERPT_REPAIR.get()))
        if outcome == "initial_failure" or (outcome == "repair_failure" and len(seen) == 2):
            if outcome == "repair_failure":
                clock[0] = 106.0
                raise invoke.LLMInvokeError("controlled timeout", is_timeout=True)
            raise invoke.LLMInvokeError("controlled cli failure", retryable=False)
        if len(seen) == 1:
            return invoke.LLMResult(
                content={"findings": [{"file": "a.py", "line_range": [3, 5]}]},
                usage=invoke.Usage(2, 3, 0),
                duration_s=0.5,
            )
        return invoke.LLMResult(
            content={"code_excerpts": _EXCERPTS}, usage=invoke.Usage(4, 2, 0), duration_s=0.5
        )

    monkeypatch.setattr(invoke, "_invoke_cli", fake_cli)
    backend = _backend()
    if outcome == "success":
        result = invoke.llm_invoke("review a.py", backend, timeout_s=90, shared_deadline_s=5)
        assert result.content["code_excerpts"] == _EXCERPTS
    elif outcome == "initial_failure":
        with pytest.raises(invoke.LLMInvokeError):
            invoke.llm_invoke("review a.py", backend, timeout_s=90, shared_deadline_s=5)
    else:
        with pytest.raises(invoke.SendDeadlineError) as caught:
            invoke.llm_invoke("review a.py", backend, timeout_s=90, shared_deadline_s=5)
        assert caught.value.observed_usage == invoke.Usage(2, 3, 0)
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None
    assert seen and all(deadline == 105.0 for deadline, _, _ in seen)
    assert all(timeout == 5 for _, timeout, _ in seen)
    if outcome == "initial_failure":
        assert len(seen) == 1
        assert [repair for _, _, repair in seen] == [False]
    else:
        assert len(seen) == 2
        assert [repair for _, _, repair in seen] == [False, True]


@pytest.mark.parametrize("shared_deadline_s,expected_timeout", [(0.25, 0.25), (200, 90)])
def test_cli_initial_timeout_is_min_of_timeout_and_shared_deadline(
    monkeypatch, shared_deadline_s, expected_timeout
):
    seen = []

    def fake_cli(prompt, backend, timeout_s, **kwargs):
        seen.append(timeout_s)
        return invoke.LLMResult(content={"ok": True}, usage=invoke.Usage(1, 2, 0), duration_s=0.5)

    monkeypatch.setattr(invoke, "_invoke_cli", fake_cli)
    result = invoke.llm_invoke(
        "review a.py", _backend(), timeout_s=90, shared_deadline_s=shared_deadline_s
    )
    assert seen == [expected_timeout]
    assert result.content == {"ok": True}
    assert invoke._INVOKE_SHARED_DEADLINE.get() is None


def test_cli_timeout_diagnostic_formats_fractional_timeout(fake_cli, monkeypatch):
    killed = []

    def communicate(*args, **kwargs):
        raise subprocess.TimeoutExpired(["fake-cli"], 0.5)

    proc = SimpleNamespace(communicate=communicate, returncode=-1)
    monkeypatch.setattr(
        invoke,
        "subprocess",
        SimpleNamespace(
            Popen=lambda *a, **k: proc,
            PIPE=subprocess.PIPE,
            DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )
    monkeypatch.setattr(invoke, "_kill_tree", killed.append)
    with pytest.raises(invoke.LLMInvokeError) as caught:
        invoke._invoke_cli("prompt", _backend(), timeout_s=0.5)
    assert str(caught.value) == "LLM subprocess timed out after 0.5s"
    assert caught.value.is_timeout and killed == [proc]
