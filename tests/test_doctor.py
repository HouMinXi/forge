# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Tests for code-forge doctor self-check command."""

from __future__ import annotations

import json
import os
import sys
import textwrap
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from code_forge.doctor import (
    _check_backends,
    _check_gate_yaml,
    _check_handshake,
    _check_outlet,
    _check_registries,
    _check_trust,
    _check_workspace,
    run_doctor,
)


# -- _check_workspace --


def test_workspace_pass(tmp_path):
    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_text("test: {}")
    ok, msg, ws = _check_workspace(tmp_path, {})
    assert ok
    assert ws == tmp_path


def test_workspace_env_override(tmp_path):
    ok, msg, ws = _check_workspace(Path("/nonexistent"), {"FORGE_PROJECT_DIR": str(tmp_path)})
    assert ok
    assert ws == tmp_path.resolve()


# -- _check_gate_yaml --


def test_gate_yaml_pass(tmp_path):
    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_text("backends:\n  demo:\n    type: api\n")
    ok, msg, data = _check_gate_yaml(tmp_path)
    assert ok
    assert "demo" in data["backends"]


def test_gate_yaml_not_found(tmp_path):
    ok, msg, data = _check_gate_yaml(tmp_path)
    assert not ok
    assert "not found" in msg
    assert data is None


def test_gate_yaml_empty_file(tmp_path):
    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_text("")
    ok, msg, data = _check_gate_yaml(tmp_path)
    assert ok
    assert data == {}


def test_gate_yaml_non_dict(tmp_path):
    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_text("- item1\n- item2\n")
    ok, msg, data = _check_gate_yaml(tmp_path)
    assert not ok
    assert "mapping" in msg
    assert data is None


def test_gate_yaml_unicode_error(tmp_path):
    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_bytes(b"\x80\x81\x82")
    ok, msg, data = _check_gate_yaml(tmp_path)
    assert not ok
    assert data is None


# -- _check_trust --


def test_trust_granted(tmp_path):
    gate_path = tmp_path / "gate.yaml"
    mock_status = MagicMock()
    mock_status.trusted = True
    with patch("code_forge.trust.trust_status", return_value=mock_status):
        ok, msg = _check_trust(gate_path, {})
    assert ok
    assert msg == "granted"


def test_trust_not_granted(tmp_path):
    gate_path = tmp_path / "gate.yaml"
    mock_status = MagicMock()
    mock_status.trusted = False
    with patch("code_forge.trust.trust_status", return_value=mock_status):
        ok, msg = _check_trust(gate_path, {})
    assert not ok
    assert "not granted" in msg
    assert "code-forge trust" in msg


# -- _check_backends --


def test_backends_user_provenance():
    """T2a: user-only backend shows provenance=user."""
    gate_data = {}
    mock_cfg = MagicMock()
    mock_cfg.name = "my-backend"
    mock_probe = MagicMock()
    mock_probe.ok = True
    with (
        patch("code_forge.user_config.load_user_backends", return_value={"my-backend": {"type": "api"}}),
        patch("code_forge.user_config.merge_backends", return_value={"my-backend": {"type": "api"}}),
        patch("code_forge.backend.load_backend_configs", return_value=[mock_cfg]),
        patch("code_forge.backend.probe_backend", return_value=mock_probe),
    ):
        diag, configs = _check_backends(Path("/ws"), gate_data, {})
    assert len(diag) == 1
    assert diag[0][0] is True
    assert "(user)" in diag[0][1]


def test_backends_no_backends():
    gate_data = {}
    with (
        patch("code_forge.user_config.load_user_backends", return_value={}),
        patch("code_forge.user_config.merge_backends", return_value={}),
        patch("code_forge.backend.load_backend_configs", return_value=[]),
    ):
        diag, configs = _check_backends(Path("/ws"), gate_data, {})
    assert diag[0][0] is False
    assert "no backends" in diag[0][1]


def test_backends_shadowed():
    """Shadowed backend prints SHADOWED AND probes the project version."""
    gate_data = {"backends": {"shared": {"type": "api"}}}
    mock_cfg = MagicMock()
    mock_cfg.name = "shared"
    mock_probe = MagicMock()
    mock_probe.ok = True
    with (
        patch("code_forge.user_config.load_user_backends", return_value={"shared": {"type": "api"}}),
        patch("code_forge.user_config.merge_backends", return_value={"shared": {"type": "api"}}),
        patch("code_forge.backend.load_backend_configs", return_value=[mock_cfg]),
        patch("code_forge.backend.probe_backend", return_value=mock_probe) as mock_pb,
    ):
        diag, configs = _check_backends(Path("/ws"), gate_data, {})
    assert "SHADOWED" in diag[0][1]
    assert diag[0][0] is True
    # Project version is still probed (not skipped)
    mock_pb.assert_called_once()
    assert len(diag) == 2  # SHADOWED + probe result
    assert diag[1][0] is True
    assert "(project)" in diag[1][1]


def test_backends_config_error():
    gate_data = {}
    with patch("code_forge.user_config.load_user_backends", side_effect=Exception("broken")):
        diag, configs = _check_backends(Path("/ws"), gate_data, {})
    assert diag[0][0] is False
    assert "backend config error" in diag[0][1]


def test_backends_cli_error_returns_none_sentinel():
    """CliError (e.g. multiple defaults) returns configs=None, not [].

    configs=None signals "backends exist but are invalid" so run_doctor
    skips the outlet check. configs=[] means "no backends at all" and
    still triggers the outlet check. Confusing the two reintroduces the
    contradictory-diagnosis bug where doctor says both "multiple default
    backends" and "no backend configured" in the same run.
    """
    from code_forge.errors import CliError

    gate_data = {"backends": {"a": {}, "b": {}}}
    with patch(
        "code_forge.backend.load_backend_configs",
        side_effect=CliError("multiple default backends: a, b"),
    ):
        with patch("code_forge.user_config.load_user_backends", return_value={}):
            with patch("code_forge.user_config.merge_backends", return_value={"a": {}, "b": {}}):
                diag, configs = _check_backends(Path("/ws"), gate_data, {})

    assert configs is None, "CliError must return configs=None (not []) to skip outlet check"
    assert diag[0][0] is False
    assert "multiple default" in diag[0][1]


def test_backends_non_cli_error_returns_empty_list():
    """Non-CliError exceptions return configs=[] (genuinely no backends)."""
    gate_data = {"backends": {"a": {}}}
    with patch("code_forge.backend.load_backend_configs", side_effect=RuntimeError("yaml parse failed")):
        with patch("code_forge.user_config.load_user_backends", return_value={}):
            with patch("code_forge.user_config.merge_backends", return_value={"a": {}}):
                diag, configs = _check_backends(Path("/ws"), gate_data, {})

    assert configs == [], "Non-CliError must return configs=[] (not None)"


# -- _check_outlet --


def test_outlet_subprocess(tmp_path):
    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_text("outlet: subprocess\n")
    with patch("code_forge.outlet_resolver.resolve_outlet", return_value="subprocess"):
        ok, msg = _check_outlet(tmp_path, {"outlet": "subprocess"}, {}, [])
    assert ok
    assert msg == "subprocess"


def test_outlet_sampling_fails(tmp_path):
    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_text("outlet: sampling\n")
    ok, msg = _check_outlet(tmp_path, {"outlet": "sampling"}, {}, [])
    assert not ok
    assert "sampling" in msg


# -- _check_handshake --


def test_handshake_import_error():
    """T2b: mcp not installed."""
    with patch("code_forge.doctor.asyncio.run", side_effect=ImportError("no mcp")):
        ok, msg = _check_handshake()
    assert not ok
    assert "mcp not installed" in msg


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("inherited", [None, "", "1"])
@pytest.mark.parametrize("installed", [False, True])
def test_handshake_propagates_only_active_bytecode_policy(monkeypatch, active, inherited, installed):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from mcp.client import session, stdio

    command = "/fixture/code-forge-mcp" if installed else None
    monkeypatch.setattr("code_forge.doctor.shutil.which", lambda name: command)
    monkeypatch.setenv("PYTHONPATH", "/must-not-forward")
    monkeypatch.setenv("FORGE_DIAGNOSTIC_SECRET", "fixture-only")
    if inherited is None:
        monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    else:
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", inherited)
    observed = []

    @asynccontextmanager
    async def transport(params):
        observed.append(params)
        yield object(), object()

    class Session:
        def __init__(self, read, write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def initialize(self):
            return SimpleNamespace(serverInfo=SimpleNamespace(name="fixture-server"))

    monkeypatch.setattr(stdio, "stdio_client", transport)
    monkeypatch.setattr(session, "ClientSession", Session)
    with patch.object(sys, "dont_write_bytecode", active):
        assert _check_handshake() == (True, "fixture-server")
    assert len(observed) == 1
    params = observed[0]
    assert params.command == (command or sys.executable)
    assert params.args == ([] if installed else ["-m", "code_forge.mcp_server"])
    assert params.env == ({"PYTHONDONTWRITEBYTECODE": "1"} if active else None)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fixture")
@pytest.mark.parametrize("active", [False, True])
def test_handshake_bytecode_policy_reaches_real_stdio_child(tmp_path, monkeypatch, active):
    # Import before changing runtime policy; use a real stderr file below so
    # capture/import ordering cannot short-circuit the child before it starts.
    from mcp.client import stdio

    child = tmp_path / "code-forge-mcp"
    (tmp_path / "cache_probe.py").write_text("VALUE = 1\n", encoding="utf-8")
    child.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "import cache_probe\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    if request.get('method') == 'initialize':\n"
        "        assert 'FORGE_DIAGNOSTIC_SECRET' not in os.environ\n"
        "        assert 'PYTHONPATH' not in os.environ\n"
        "        result = {'protocolVersion': request['params']['protocolVersion'],\n"
        "                  'capabilities': {}, 'serverInfo': {\n"
        "                  'name': 'bytecode-off' if sys.dont_write_bytecode else 'bytecode-on',\n"
        "                  'version': '1'}}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )
    child.chmod(0o700)
    monkeypatch.setattr("code_forge.doctor.shutil.which", lambda name: str(child))
    monkeypatch.setenv("PYTHONPATH", "/must-not-forward")
    monkeypatch.setenv("FORGE_DIAGNOSTIC_SECRET", "fixture-only")
    # Deliberately disagree with the runtime flag: forwarding the environment
    # value instead of the active policy must fail either case.
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "" if active else "1")
    actual_transport = stdio.stdio_client
    with (tmp_path / "server.stderr").open("w") as stderr:
        monkeypatch.setattr(
            stdio, "stdio_client", lambda params: actual_transport(params, errlog=stderr)
        )
        with patch.object(sys, "dont_write_bytecode", active):
            result = _check_handshake()
    assert result == (True, "bytecode-off" if active else "bytecode-on")
    caches = list(tmp_path.glob("__pycache__/cache_probe.*.pyc"))
    assert bool(caches) is (not active)


# -- _check_registries --


def test_registries_found_and_absent(tmp_path):
    """T2c: forge in one registry, absent in another."""
    claude_json = tmp_path / ".claude.json"
    claude_json.write_text(json.dumps({"mcpServers": {"forge": {"command": "code-forge-mcp"}}}))
    cursor_dir = tmp_path / ".cursor"
    cursor_dir.mkdir()
    (cursor_dir / "mcp.json").write_text(
        json.dumps({"mcpServers": {"other-tool": {"command": "other"}}})
    )

    from code_forge.doctor import RegistryEntry

    test_map = [
        RegistryEntry(
            name="Claude Code",
            paths=[str(claude_json)],
            key="mcpServers",
        ),
        RegistryEntry(
            name="Cursor",
            paths=[str(cursor_dir / "mcp.json")],
            key="mcpServers",
        ),
    ]
    with patch("code_forge.doctor.REGISTRY_MAP", test_map):
        results = _check_registries(tmp_path)
    result_dict = dict(results)
    assert result_dict["Claude Code"] == "PRESENT"
    assert result_dict["Cursor"] == "ABSENT"


def test_registries_command_field_match(tmp_path):
    """Registry detects forge via command field, not just name."""
    config = tmp_path / "settings.json"
    config.write_text(json.dumps({"mcpServers": {"my-review": {"command": "code-forge-mcp"}}}))
    from code_forge.doctor import RegistryEntry

    test_map = [
        RegistryEntry(name="Test", paths=[str(config)], key="mcpServers"),
    ]
    with patch("code_forge.doctor.REGISTRY_MAP", test_map):
        results = _check_registries(tmp_path)
    assert results[0][1] == "PRESENT"


# -- T2d: no key material in output --


def test_no_key_leakage(tmp_path, capsys):
    """T2d: dummy key in api_key_file -> grep output -> zero hits."""
    secret = "sk-SUPERSECRET-1234567890"
    ws = tmp_path / "project"
    gate_dir = ws / ".code-forge"
    gate_dir.mkdir(parents=True)
    key_file = tmp_path / "key.txt"
    key_file.write_text(secret)
    os.chmod(key_file, 0o600)
    (gate_dir / "gate.yaml").write_text(
        textwrap.dedent(
            """\
        backends:
          test-backend:
            type: api
            model: test
            format: openai
            base_url: https://api.example.com/v1
            api_key_file: %s
    """
            % key_file
        )
    )

    with (
        patch("code_forge.doctor._check_handshake", return_value=(True, "code-forge-mcp")),
        patch("code_forge.doctor._check_registries", return_value=[]),
        patch("code_forge.trust.trust_status") as mt,
    ):
        mt.return_value = MagicMock(trusted=True)
        run_doctor(cwd=ws, env={})

    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


# -- T2e: real-path smoke tests --


def test_smoke_all_green(tmp_path, capsys):
    """T2e(a): trusted + subprocess + one api backend -> exit 0."""
    ws = tmp_path / "project"
    gate_dir = ws / ".code-forge"
    gate_dir.mkdir(parents=True)
    (gate_dir / "gate.yaml").write_text(
        textwrap.dedent("""\
        backends:
          demo:
            type: api
            model: test-model
            format: openai
            base_url: https://api.example.com/v1
            api_key_env: DEMO_API_KEY
        outlet: subprocess
    """)
    )
    (gate_dir / "tools.yaml").write_text(
        textwrap.dedent("""\
        tools:
          pyver:
            command: python3
            output_format: grep_line
            file_patterns: ["*.py"]
    """)
    )
    env = {"DEMO_API_KEY": "dummy-key-for-probe"}

    with (
        patch("code_forge.doctor._check_handshake", return_value=(True, "code-forge-mcp")),
        patch("code_forge.doctor._check_registries", return_value=[("Claude Code", "PRESENT")]),
        patch("code_forge.doctor._audit_python_deps", return_value=[(True, "pytest: 8.0.0")]),
        patch("code_forge.trust.trust_status") as mt,
    ):
        mt.return_value = MagicMock(trusted=True)
        rc = run_doctor(cwd=ws, env=env)

    assert rc == 0
    out = capsys.readouterr().out
    assert "FAIL" not in out
    assert "SKIP" not in out
    assert "tool-audit:" in out


def test_smoke_no_backends(tmp_path, capsys):
    """T2e(b): no backends -> exit 1, backends FAIL."""
    ws = tmp_path / "project"
    gate_dir = ws / ".code-forge"
    gate_dir.mkdir(parents=True)
    (gate_dir / "gate.yaml").write_text("test:\n  section: true\n")

    with (
        patch("code_forge.doctor._check_handshake", return_value=(True, "code-forge-mcp")),
        patch("code_forge.doctor._check_registries", return_value=[]),
        patch("code_forge.trust.trust_status") as mt,
    ):
        mt.return_value = MagicMock(trusted=True)
        rc = run_doctor(cwd=ws, env={})

    assert rc == 1
    out = capsys.readouterr().out
    assert "no backends configured" in out
    assert "FAIL" in out


# -- _check_hook_drift --


@pytest.fixture
def fixed_hook_invocation(monkeypatch):
    """Generator checks must not depend on a one-second host liveness probe."""
    from code_forge import install_hooks as hooks

    monkeypatch.setattr(
        hooks,
        "_resolve_forge_invocation",
        lambda: hooks._ForgeInvocationResolution("/fixture/code-forge gate-check", "primary_ok", ""),
    )


def _init_repo(path: Path) -> None:
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    gate_dir = path / ".code-forge"
    gate_dir.mkdir(exist_ok=True)
    (gate_dir / "gate.yaml").write_text(
        textwrap.dedent("""\
        test:
          command: [pytest, -q]
          timeout_seconds: 900
    """)
    )


def _install(path: Path) -> Path:
    import io

    from code_forge.install_hooks import run_install_hooks

    rc = run_install_hooks(args=None, env={}, cwd=path, stdout=io.StringIO(), stderr=io.StringIO())
    assert rc == 0
    return path / ".git" / "hooks"


def _by_hook(results):
    return dict((msg.split(":")[0], ok) for ok, msg in results)


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_drift_current_is_silent(tmp_path):
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    _install(tmp_path)
    results = _check_hook_drift(tmp_path)
    assert [ok for ok, _ in results] == [True, True]
    assert all("current" in msg for _, msg in results)


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_drift_stale_pre_commit_fails(tmp_path):
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    hooks = _install(tmp_path)
    hook = hooks / "pre-commit"
    # The e605b26 regression verbatim: verify's real reason swallowed and
    # replaced by a generic line.
    text = hook.read_text()
    current = '    VERIFY_OUT=$(/fixture/code-forge verify --head INDEX 2>&1) || {\n        echo "$VERIFY_OUT" >&2\n'
    assert text.count(current) == 1
    hook.write_text(
        text.replace(
            current,
            "    code-forge verify --quiet 2>/dev/null || {\n"
            '        echo "code-forge: receipt verification failed." >&2\n',
        )
    )

    drift = _check_hook_drift(tmp_path)
    results = _by_hook(drift)
    assert results["pre-commit"] is False
    message = next(msg for ok, msg in drift if ok is False)
    assert "differs from generated -- run code-forge install-hooks" in message
    assert "drops chained calls" not in message
    # Only the changed hook is reported: a check that flags everything has
    # no negatives, so it can never report a false one.
    assert results["commit-msg"] is True


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_drift_stale_commit_msg_fails(tmp_path):
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    hooks = _install(tmp_path)
    hook = hooks / "commit-msg"
    hook.write_text(hook.read_text().replace("head -5", "head -3"))

    results = _by_hook(_check_hook_drift(tmp_path))
    assert results["commit-msg"] is False
    assert results["pre-commit"] is True


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_drift_missing_hook_skips(tmp_path):
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    hooks = _install(tmp_path)
    (hooks / "pre-commit").unlink()
    results = _by_hook(_check_hook_drift(tmp_path))
    assert results["pre-commit"] is None
    assert results["commit-msg"] is True


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_drift_foreign_hook_skips(tmp_path):
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    hooks = _install(tmp_path)
    (hooks / "pre-commit").write_text("#!/bin/sh\n# a hook forge did not write\n")
    results = _by_hook(_check_hook_drift(tmp_path))
    assert results["pre-commit"] is None


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_drift_chained_hook_is_current(tmp_path):
    """A hook chaining a backup is current, not drift."""
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    hooks_dir = tmp_path / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for name in ("pre-commit", "commit-msg"):
        hook = hooks_dir / name
        hook.write_text("#!/bin/sh\necho existing\n")
        hook.chmod(0o755)
    _install(tmp_path)
    assert (hooks_dir / "pre-commit.code-forge-backup").exists()
    results = _check_hook_drift(tmp_path)
    assert [ok for ok, _ in results] == [True, True]


@pytest.mark.usefixtures("fixed_hook_invocation")
@pytest.mark.parametrize("name", ["pre-commit", "commit-msg"])
@pytest.mark.parametrize("broken", ["missing-backup", "nonexecutable-backup", "unreferenced-backup"])
def test_hook_drift_rejects_broken_backup_chain(tmp_path, capsys, name, broken):
    from code_forge.doctor import _check_hook_drift
    from code_forge.install_hooks import run_install_hooks

    _init_repo(tmp_path)
    hooks_dir = tmp_path / ".git" / "hooks"
    hooks_dir.mkdir(exist_ok=True)
    hook = hooks_dir / name
    backup = hooks_dir / f"{name}.code-forge-backup"
    custom = b"#!/bin/sh\nexit 0\n"
    if broken != "unreferenced-backup":
        hook.write_bytes(custom)
        hook.chmod(0o755)
    _install(tmp_path)
    assert [ok for ok, _ in _check_hook_drift(tmp_path)] == [True, True]

    if broken == "missing-backup":
        backup.unlink()
    elif broken == "nonexecutable-backup":
        backup.chmod(0o644)
    else:
        backup.write_bytes(custom)
        backup.chmod(0o755)

    def snapshot():
        return {path.name: (path.read_bytes(), path.stat().st_mode) for path in hooks_dir.iterdir()}

    before = snapshot()
    drift = _check_hook_drift(tmp_path)
    assert _by_hook(drift) == {
        "pre-commit": name != "pre-commit",
        "commit-msg": name != "commit-msg",
    }
    message = next(msg for ok, msg in drift if ok is False)
    assert snapshot() == before
    if broken == "nonexecutable-backup":
        diagnostic = f"{backup.name} is not executable"
        assert diagnostic in message
        assert run_install_hooks(cwd=tmp_path) != 0
        assert diagnostic in capsys.readouterr().err
        assert snapshot() == before
    else:
        assert "cannot verify the existing backup chain" in message
    assert "inspect the hook and backup before reinstalling" in message


@pytest.mark.usefixtures("fixed_hook_invocation")
@pytest.mark.parametrize("name", ["pre-commit", "commit-msg"])
def test_hook_drift_rejects_nonexecutable_forge_hook(tmp_path, name):
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    hooks = _install(tmp_path)
    assert _by_hook(_check_hook_drift(tmp_path)) == {"pre-commit": True, "commit-msg": True}
    (hooks / name).chmod(0o644)

    def snapshot():
        return {path.name: (path.read_bytes(), path.stat().st_mode) for path in hooks.iterdir()}

    before = snapshot()
    results = _check_hook_drift(tmp_path)
    assert _by_hook(results) == {"pre-commit": name != "pre-commit", "commit-msg": name != "commit-msg"}
    assert (
        False,
        f"{name}: installed Forge hook is not executable; run code-forge install-hooks",
    ) in results
    assert snapshot() == before

    _install(tmp_path)
    assert os.access(hooks / name, os.X_OK)
    assert all(ok is True for ok, _ in _check_hook_drift(tmp_path))


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_drift_non_git_is_silent(tmp_path):
    from code_forge.doctor import _check_hook_drift

    gate_dir = tmp_path / ".code-forge"
    gate_dir.mkdir()
    (gate_dir / "gate.yaml").write_text("test:\n  section: true\n")
    assert _check_hook_drift(tmp_path) == []


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_drift_ungeneratable_gate_fails(tmp_path):
    """A forge hook is installed but gate.yaml can no longer produce one."""
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    _install(tmp_path)
    (tmp_path / ".code-forge" / "gate.yaml").write_text("backends: {}\n")
    results = _check_hook_drift(tmp_path)
    assert any(ok is False and "cannot regenerate" in msg for ok, msg in results)
    # The multi-line gate.yaml error must not shred the diagnostic table.
    assert all("\n" not in msg for _, msg in results)


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_doctor_reports_hook_drift(tmp_path, capsys):
    """run_doctor surfaces a stale hook as a FAIL row and exit 1."""
    _init_repo(tmp_path)
    hooks = _install(tmp_path)
    hook = hooks / "pre-commit"
    text = hook.read_text()
    gate = "\n/fixture/code-forge gate-check "
    assert text.count(gate) == 1
    hook.write_text(text.replace(gate, "\n# drifted" + gate))
    (tmp_path / ".code-forge" / "gate.yaml").write_text(
        textwrap.dedent("""\
        test:
          command: [pytest, -q]
          timeout_seconds: 900
        backends:
          demo:
            type: api
            model: test-model
            format: openai
            base_url: https://api.example.com/v1
            api_key_env: DEMO_API_KEY
        outlet: subprocess
    """)
    )
    with (
        patch("code_forge.doctor._check_handshake", return_value=(True, "code-forge-mcp")),
        patch("code_forge.doctor._check_registries", return_value=[]),
        patch("code_forge.trust.trust_status") as mt,
    ):
        mt.return_value = MagicMock(trusted=True)
        rc = run_doctor(cwd=tmp_path, env={"DEMO_API_KEY": "k"})
    out = capsys.readouterr().out
    assert "hooks:" in out
    assert "run code-forge install-hooks" in out
    assert rc == 1


class TestUserConfigLine:
    """Doctor reports the user-level config location every run.

    The line is informational only: never a FAIL row, never touches
    the exit code. Tests patch code_forge.user_config.user_config_path
    (NOT load_user_backends -- the conftest autouse fixture patches
    that, and patching it here would be silently neutered).
    """

    def _run(self, tmp_path, capsys):
        from code_forge.doctor import run_doctor

        rc = run_doctor(tmp_path, {})
        out = capsys.readouterr().out
        return rc, out

    def test_present_path_printed(self, tmp_path, capsys):
        cfg = tmp_path / "config.yaml"
        cfg.write_text("backends: {}\n")
        with patch("code_forge.user_config.user_config_path", return_value=cfg):
            rc, out = self._run(tmp_path, capsys)
        assert str(cfg) in out

    def test_absent_path_prints_would_be_location(self, tmp_path, capsys):
        would_be = tmp_path / "xdg" / "code-forge" / "config.yaml"
        with (
            patch("code_forge.user_config.user_config_path", return_value=None),
            patch("code_forge.user_config.user_config_dir", return_value=would_be.parent),
        ):
            rc, out = self._run(tmp_path, capsys)
        assert str(would_be) in out
        assert "shared backends" in out

    def test_line_never_affects_exit_code(self, tmp_path, capsys):
        cfg = tmp_path / "config.yaml"
        cfg.write_text("backends: {}\n")
        with patch("code_forge.user_config.user_config_path", return_value=cfg):
            rc, _ = self._run(tmp_path, capsys)
        # An empty tmp workspace is a FAIL workspace; the user-config
        # line must not add to that. The assertion that matters: the
        # line is not itself a FAIL -- checked via the present-path
        # run's rc equaling the absent-path run's rc on the same ws.
        with (
            patch("code_forge.user_config.user_config_path", return_value=None),
            patch("code_forge.user_config.user_config_dir", return_value=tmp_path / "code-forge"),
        ):
            rc2, _ = self._run(tmp_path, capsys)
        assert rc == rc2

    def test_default_run_does_not_crash(self, tmp_path, capsys):
        # No patching of user_config at all: host may have a config or
        # not; either branch must render without raising.
        rc, out = self._run(tmp_path, capsys)
        assert "user config:" in out


class TestDoctorLive:
    """--live: opt-in real completions, additive rows, exit pipeline.

    The live helper is patched at code_forge.backend (doctor imports
    it function-locally, so the source module is the patch target).
    """

    def _workspace(self, tmp_path, backend_type="api"):
        ws = tmp_path / "project"
        gate_dir = ws / ".code-forge"
        gate_dir.mkdir(parents=True)
        if backend_type == "api":
            (gate_dir / "gate.yaml").write_text(
                textwrap.dedent("""\
                backends:
                  demo:
                    type: api
                    model: test-model
                    format: openai
                    base_url: https://api.example.com/v1
                    api_key_env: DEMO_API_KEY
                outlet: subprocess
            """)
            )
        else:
            (gate_dir / "gate.yaml").write_text(
                textwrap.dedent("""\
                backends:
                  local:
                    type: cli
                    model: claude-sonnet-4-6
                outlet: subprocess
            """)
            )
        (gate_dir / "tools.yaml").write_text(
            textwrap.dedent("""\
            tools:
              pyver:
                command: python3
                output_format: grep_line
                file_patterns: ["*.py"]
        """)
        )
        return ws

    def _green_ctx(self):
        return [
            patch("code_forge.doctor._check_handshake", return_value=(True, "code-forge-mcp")),
            patch("code_forge.doctor._check_registries", return_value=[("Claude Code", "PRESENT")]),
            patch("code_forge.trust.trust_status", return_value=MagicMock(trusted=True)),
        ]

    def test_default_path_never_calls_live_helper(self, tmp_path, capsys):
        ws = self._workspace(tmp_path)
        with ExitStack() as stack, patch("code_forge.backend.probe_backend_live") as live:
            for ctx in self._green_ctx():
                stack.enter_context(ctx)
            rc = run_doctor(cwd=ws, env={"DEMO_API_KEY": "k"})
        live.assert_not_called()
        assert rc == 0
        assert "live:" not in capsys.readouterr().out

    def test_live_on_success_row(self, tmp_path, capsys):
        from code_forge.backend import LiveProbeResult

        ws = self._workspace(tmp_path)
        with (
            ExitStack() as stack,
            patch(
                "code_forge.backend.probe_backend_live", return_value=LiveProbeResult(ok=True)
            ) as live,
        ):
            for ctx in self._green_ctx():
                stack.enter_context(ctx)
            rc = run_doctor(cwd=ws, env={"DEMO_API_KEY": "k"}, live=True)
        live.assert_called_once()
        assert rc == 0
        out = capsys.readouterr().out
        assert "live: ok" in out
        # offline row still present alongside
        assert "demo (project)" in out

    def test_live_on_failure_fails_exit(self, tmp_path, capsys):
        from code_forge.backend import LiveProbeResult

        ws = self._workspace(tmp_path)
        fail = LiveProbeResult(
            ok=False,
            error_class="http-error",
            detail="code-forge: demo backend: HTTP error (404)",
            suggestion="Inspect the body excerpt",
        )
        with ExitStack() as stack, patch("code_forge.backend.probe_backend_live", return_value=fail):
            for ctx in self._green_ctx():
                stack.enter_context(ctx)
            rc = run_doctor(cwd=ws, env={"DEMO_API_KEY": "k"}, live=True)
        assert rc == 1
        out = capsys.readouterr().out
        assert "http-error" in out
        assert "FAIL" in out

    @pytest.mark.parametrize(
        "error_class",
        [
            "timeout",
            "credential-rejected",
            "connection-refused",
            "SSE-mixed",
            "JSON-malformed",
            "truncated-output",
            "http-error",
            "unclassified",
        ],
    )
    def test_all_eight_classes_render(self, tmp_path, capsys, error_class):
        from code_forge.backend import LiveProbeResult
        from code_forge.doctor import _check_backends

        gate_data = {
            "backends": {
                "demo": {
                    "type": "api",
                    "model": "m",
                    "format": "openai",
                    "base_url": "https://api.example.com/v1",
                    "api_key_env": "DEMO_API_KEY",
                }
            }
        }
        result = LiveProbeResult(
            ok=False,
            error_class=error_class,
            detail="something failed",
            suggestion="do the thing",
        )
        with (
            patch("code_forge.backend.probe_backend", return_value=MagicMock(ok=True)),
            patch("code_forge.backend.probe_backend_live", return_value=result),
        ):
            diag, _ = _check_backends(Path("/ws"), gate_data, {}, live=True)
        live_rows = [m for ok, m in diag if "live:" in m]
        assert len(live_rows) == 1
        assert error_class in live_rows[0]
        assert "do the thing" in live_rows[0]
        assert any(ok is False for ok, _ in diag)

    def test_cli_backend_skips_live_helper(self, tmp_path, capsys):
        ws = self._workspace(tmp_path, backend_type="cli")
        with ExitStack() as stack, patch("code_forge.backend.probe_backend_live") as live:
            for ctx in self._green_ctx():
                stack.enter_context(ctx)
            _rc = run_doctor(cwd=ws, env={}, live=True)
        live.assert_not_called()
        out = capsys.readouterr().out
        assert "skipped" in out
        assert "no live probe applies" in out


class TestDoctorLiveCliDispatch:
    """main()-level: the --live flag must reach run_doctor."""

    def test_doctor_live_flag_reaches_run_doctor(self, monkeypatch):
        from code_forge import cli as cli_mod

        calls = {}

        def fake_run_doctor(cwd, env, live=False):
            calls["live"] = live
            return 0

        monkeypatch.setattr("code_forge.doctor.run_doctor", fake_run_doctor)
        monkeypatch.setattr(sys, "argv", ["code-forge", "doctor", "--live"])
        cli_mod.main()

        assert calls.get("live") is True


@pytest.fixture
def hook_version_transport(monkeypatch):
    """Use real installer/doctor paths; control only external --version transport."""
    import subprocess
    from code_forge import install_hooks as hooks

    primary = "/fixture bin/it's/code-forge"
    real_run, real_access, real_which = subprocess.run, os.access, hooks.shutil.which
    calls, outcomes = [], []

    def run(argv, *args, **kwargs):
        if argv == [primary, "--version"]:
            calls.append(argv)
            assert kwargs["timeout"] == 1
            outcome = outcomes.pop(0)
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(argv, 1)
            if outcome == "oserror":
                raise OSError("fixture error")
            if outcome == "subprocess":
                raise subprocess.SubprocessError("fixture failure")
            return subprocess.CompletedProcess(
                argv,
                7 if outcome == "exit" else 0,
                "wrong" if outcome == "invalid" else "code-forge fixture\n",
                "",
            )
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(hooks.subprocess, "run", run)
    monkeypatch.setattr(
        hooks.shutil,
        "which",
        lambda name, *a, **kw: primary if name == "code-forge" else real_which(name, *a, **kw),
    )
    monkeypatch.setattr(
        hooks.os, "access", lambda path, mode: True if path == primary else real_access(path, mode)
    )
    return outcomes, calls


@pytest.mark.parametrize("chained", [False, True])
@pytest.mark.parametrize(
    "install_probe,doctor_probe,expected_kind",
    [
        ("success", "timeout", "cannot verify invocation"),
        ("timeout", "success", "equivalence is unverified"),
        ("success", "success", "current"),
        ("timeout", "timeout", "cannot verify invocation"),
        ("success", "oserror", "cannot verify invocation"),
        ("success", "subprocess", "cannot verify invocation"),
        ("success", "exit", "cannot verify invocation"),
        ("success", "invalid", "cannot verify invocation"),
    ],
)
def test_hook_invocation_probe_directions(
    tmp_path, hook_version_transport, chained, install_probe, doctor_probe, expected_kind
):
    from code_forge.doctor import _check_hook_drift

    outcomes, calls = hook_version_transport
    outcomes.extend([install_probe, doctor_probe])
    _init_repo(tmp_path)
    if chained:
        for name in ("pre-commit", "commit-msg"):
            hook = tmp_path / ".git" / "hooks" / name
            hook.write_text("#!/bin/sh\necho existing\n")
            hook.chmod(0o755)
    _install(tmp_path)
    results = _check_hook_drift(tmp_path)
    assert [ok for ok, _ in results] == [expected_kind == "current", True]
    assert expected_kind in results[0][1]
    assert "differs from generated" not in results[0][1]
    assert "run code-forge install-hooks" not in results[0][1]
    assert len(calls) == 2
    assert not outcomes


@pytest.mark.usefixtures("fixed_hook_invocation")
@pytest.mark.parametrize("mode", ["missing", "foreign", "non_git"])
def test_commit_msg_does_not_resolve_invocation(tmp_path, monkeypatch, mode):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    if mode != "non_git":
        _init_repo(tmp_path)
        hook = _install(tmp_path) / "pre-commit"
        if mode == "missing":
            hook.unlink()
        else:
            hook.write_text("#!/bin/sh\n# foreign\n")
    resolver = MagicMock(side_effect=AssertionError("unexpected invocation resolution"))
    monkeypatch.setattr(hooks, "_resolve_forge_invocation", resolver)
    results = _check_hook_drift(tmp_path)
    if mode == "non_git":
        assert results == []
    else:
        assert [ok for ok, _ in results] == [None, True]
    resolver.assert_not_called()


@pytest.mark.usefixtures("fixed_hook_invocation")
@pytest.mark.parametrize("error", [ValueError("bad config"), RuntimeError("unexpected config")])
def test_hook_configuration_error_retains_early_return(tmp_path, monkeypatch, error):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    _install(tmp_path)
    monkeypatch.setattr(hooks, "_collect_hook_config", MagicMock(side_effect=error))
    resolver = MagicMock(side_effect=AssertionError("resolver ran before config"))
    monkeypatch.setattr(hooks, "_resolve_forge_invocation", resolver)
    assert _check_hook_drift(tmp_path) == [(False, "cannot regenerate: " + str(error))]
    resolver.assert_not_called()


@pytest.mark.usefixtures("fixed_hook_invocation")
@pytest.mark.parametrize(
    "change",
    [
        "review",
        "gate",
        "shell",
        "arbitrary",
        "historical",
        "mixed",
        "stale",
        "config",
        "chain",
    ],
)
def test_hook_alternate_classification_never_accepts_tampering(tmp_path, monkeypatch, change):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    path = _install(tmp_path) / "pre-commit"
    text = path.read_text()
    old = "/fixture/code-forge"
    gate = "\n" + old + " gate-check "
    if change == "review":
        text = text.replace("_FORGE=" + old, "_FORGE=/arbitrary/command")
    elif change == "gate":
        assert text.count(gate) == 1
        text = text.replace(gate, "\n/arbitrary/command gate-check ")
    elif change == "shell":
        text += "\n/arbitrary/command; echo injected\n"
    elif change in ("arbitrary", "historical"):
        text = text.replace(old, "/unrecognized/" + change)
    elif change == "mixed":
        assert text.count(gate) == 1
        text = text.replace(gate, "\n/fixture/python -m code_forge gate-check ")
    elif change == "stale":
        text = text.replace("VERIFY_OUT=", "STALE_OUT=")
    elif change == "chain":
        config = hooks._collect_hook_config(tmp_path)
        text = hooks.generate_hook_content(
            old + " gate-check",
            path.parent / "arbitrary-backup",
            presubmit_entries=config.presubmit_entries,
            non_ascii_mode=config.non_ascii_mode,
            planning_leak_guard=config.planning_leak_guard,
        )
    else:
        gate = tmp_path / ".code-forge" / "gate.yaml"
        gate.write_text(gate.read_text() + "non_ascii: strict\n")
    if change != "config":
        assert text != path.read_text()
    path.write_text(text)
    monkeypatch.setattr(
        hooks, "_interpreter_invocation", lambda: "/fixture/python -m code_forge gate-check"
    )
    calls = _guard_hook_processes(monkeypatch)
    results = _check_hook_drift(tmp_path)
    assert results[0][0] is False
    assert "differs from generated" in results[0][1]
    assert calls, "the guard must observe the real Git process boundary"


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_unavailable_invocation_still_checks_commit_msg(tmp_path, monkeypatch):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    _install(tmp_path)
    monkeypatch.setattr(
        hooks,
        "_resolve_forge_invocation",
        lambda: hooks._ForgeInvocationResolution(None, "no_usable_invocation", "unavailable"),
    )
    results = _check_hook_drift(tmp_path)
    assert [ok for ok, _ in results] == [False, True]
    assert "cannot verify invocation" in results[0][1]


def test_hook_no_primary_fallback_is_current(tmp_path, monkeypatch):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    real_which = hooks.shutil.which
    monkeypatch.setattr(
        hooks.shutil,
        "which",
        lambda name, *a, **kw: None if name == "code-forge" else real_which(name, *a, **kw),
    )
    _init_repo(tmp_path)
    _install(tmp_path)
    assert [ok for ok, _ in _check_hook_drift(tmp_path)] == [True, True]


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_primary_current_never_checks_alternate(tmp_path, monkeypatch):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    _install(tmp_path)
    alternate = MagicMock(side_effect=AssertionError("unused fallback was inspected"))
    monkeypatch.setattr(hooks, "_interpreter_invocation", alternate)
    assert [ok for ok, _ in _check_hook_drift(tmp_path)] == [True, True]
    alternate.assert_not_called()


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_doctor_preserves_configuration_resolution_order(tmp_path, monkeypatch):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    _install(tmp_path)
    events = []
    real_config, real_is_file = hooks.load_gate_config, Path.is_file
    resolution = hooks._resolve_forge_invocation()

    def config(path):
        events.append("config")
        return real_config(path)

    def is_file(path):
        if path == tmp_path / "src" / "code_forge" / "__init__.py":
            events.append("planning")
        return real_is_file(path)

    def resolve():
        events.append("resolution")
        return resolution

    monkeypatch.setattr(hooks, "load_gate_config", config)
    monkeypatch.setattr(Path, "is_file", is_file)
    monkeypatch.setattr(hooks, "_resolve_forge_invocation", resolve)
    assert [ok for ok, _ in _check_hook_drift(tmp_path)] == [True, True]
    assert events == ["config", "planning", "resolution"]


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_resolver_exception_does_not_mask_commit_msg_drift(tmp_path, monkeypatch):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    commit_msg = _install(tmp_path) / "commit-msg"
    commit_msg.write_text(commit_msg.read_text().replace("head -5", "head -3"))
    monkeypatch.setattr(
        hooks, "_resolve_forge_invocation", MagicMock(side_effect=ValueError("unexpected"))
    )
    results = _check_hook_drift(tmp_path)
    assert [ok for ok, _ in results] == [False, False]
    assert "cannot verify invocation" in results[0][1]
    assert "differs from generated" in results[1][1]


def _guard_hook_processes(monkeypatch):
    """Guard Popen, including subprocess.run captured in default arguments."""
    import subprocess

    real_popen = subprocess.Popen
    calls = []
    allowed = {
        ("git", "rev-parse", "--git-path", "hooks"),
        ("git", "rev-parse", "--show-toplevel"),
    }

    def guarded(argv, *args, **kwargs):
        if not isinstance(argv, (list, tuple)) or tuple(argv) not in allowed:
            pytest.fail("unexpected hook-check process: %r" % (argv,))
        if args or kwargs.get("shell") or kwargs.get("executable") is not None:
            pytest.fail("hook-check process changed execution mode")
        calls.append(tuple(argv))
        return real_popen(argv, **kwargs)

    def no_shell(*args, **kwargs):
        pytest.fail("doctor attempted shell execution")

    monkeypatch.setattr(subprocess, "Popen", guarded)
    monkeypatch.setattr(os, "system", no_shell)
    monkeypatch.setattr(os, "popen", no_shell)
    return calls


@pytest.mark.parametrize("status", ["future_status", "primary_timeout"])
@pytest.mark.parametrize("stale_commit_msg", [False, True])
def test_hook_uncertain_exact_fallback_is_not_current(tmp_path, monkeypatch, status, stale_commit_msg):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    invocation = "/fixture/python -m code_forge gate-check"
    monkeypatch.setattr(
        hooks,
        "_resolve_forge_invocation",
        lambda: hooks._ForgeInvocationResolution(invocation, "fallback_no_primary", ""),
    )
    _init_repo(tmp_path)
    directory = _install(tmp_path)
    if stale_commit_msg:
        path = directory / "commit-msg"
        original = path.read_text()
        changed = original.replace("head -5", "head -3")
        assert changed != original
        path.write_text(changed)
    monkeypatch.setattr(
        hooks,
        "_resolve_forge_invocation",
        lambda: hooks._ForgeInvocationResolution(invocation, status, "unverified"),
    )
    calls = _guard_hook_processes(monkeypatch)
    results = _check_hook_drift(tmp_path)
    assert results[0][0] is False
    assert "cannot verify invocation" in results[0][1]
    assert "current" not in results[0][1]
    assert "differs from generated" not in results[0][1]
    assert results[1][0] is (not stale_commit_msg)
    assert ("differs from generated" if stale_commit_msg else "current") in results[1][1]
    assert calls


@pytest.mark.parametrize("probe", ["timeout", "oserror", "subprocess", "exit", "invalid"])
@pytest.mark.parametrize("stale_commit_msg", [False, True])
def test_hook_probe_failure_preserves_commit_msg_result(
    tmp_path, monkeypatch, hook_version_transport, probe, stale_commit_msg
):
    from code_forge.doctor import _check_hook_drift

    outcomes, calls = hook_version_transport
    outcomes.extend(["success", probe])
    _init_repo(tmp_path)
    directory = _install(tmp_path)
    if stale_commit_msg:
        path = directory / "commit-msg"
        original = path.read_text()
        changed = original.replace("head -5", "head -3")
        assert changed != original
        path.write_text(changed)
    processes = _guard_hook_processes(monkeypatch)
    results = _check_hook_drift(tmp_path)
    assert [ok for ok, _ in results] == [False, not stale_commit_msg]
    assert "cannot verify invocation" in results[0][1]
    assert ("differs from generated" if stale_commit_msg else "current") in results[1][1]
    assert len(calls) == 2
    assert not outcomes
    assert processes


@pytest.mark.parametrize("change", ["shell", "review"])
def test_hook_tampering_with_uncertain_probe_stays_unverified(
    tmp_path, monkeypatch, hook_version_transport, change
):
    from code_forge.doctor import _check_hook_drift

    outcomes, calls = hook_version_transport
    outcomes.extend(["success", "timeout"])
    _init_repo(tmp_path)
    path = _install(tmp_path) / "pre-commit"
    original = path.read_text()
    changed = (
        original + "\n/arbitrary/command; echo injected\n"
        if change == "shell"
        else original.replace('"$_FORGE" review', '"/arbitrary/command" review')
    )
    assert changed != original
    path.write_text(changed)
    processes = _guard_hook_processes(monkeypatch)
    results = _check_hook_drift(tmp_path)
    assert [ok for ok, _ in results] == [False, True]
    assert "cannot verify invocation" in results[0][1]
    assert "current" not in results[0][1]
    assert "differs from generated" not in results[0][1]
    assert len(calls) == 2 and not outcomes
    assert processes


@pytest.mark.parametrize(
    "install_probe,doctor_probe,kind,expected_rc",
    [
        ("success", "success", "current", 0),
        ("success", "timeout", "cannot verify invocation", 1),
        ("timeout", "success", "equivalence is unverified", 1),
        ("timeout", "timeout", "cannot verify invocation", 1),
    ],
)
def test_run_doctor_invocation_status_and_exit(
    tmp_path,
    monkeypatch,
    capsys,
    hook_version_transport,
    install_probe,
    doctor_probe,
    kind,
    expected_rc,
):
    from code_forge import doctor

    outcomes, calls = hook_version_transport
    outcomes.extend([install_probe, doctor_probe])
    _init_repo(tmp_path)
    _install(tmp_path)
    # Isolate unrelated checks, preserving the public orchestrator and hook path.
    monkeypatch.setattr(doctor, "_check_workspace", lambda *a: (True, "fixture", tmp_path))
    monkeypatch.setattr(
        doctor, "_check_gate_yaml", lambda *a: (True, "fixture", {"outlet": "subprocess"})
    )
    monkeypatch.setattr(doctor, "_check_trust", lambda *a: (True, "fixture"))
    monkeypatch.setattr(doctor, "_check_backends", lambda *a, **kw: ([], []))
    monkeypatch.setattr(doctor, "_check_outlet", lambda *a: (True, "fixture"))
    monkeypatch.setattr(doctor, "_audit_tools", lambda *a: [])
    monkeypatch.setattr(doctor, "_audit_python_deps", lambda: [])
    monkeypatch.setattr(doctor, "_check_handshake", lambda: (True, "fixture"))
    monkeypatch.setattr(doctor, "_check_registries", lambda *a: [])
    processes = _guard_hook_processes(monkeypatch)
    rc = doctor.run_doctor(cwd=tmp_path, env={})
    out = capsys.readouterr().out
    pre_commit = next(line for line in out.splitlines() if "hooks:" in line and "pre-commit:" in line)
    commit_msg = next(line for line in out.splitlines() if "hooks:" in line and "commit-msg:" in line)
    assert rc == expected_rc
    assert kind in pre_commit
    assert pre_commit.rstrip().endswith("FAIL" if expected_rc else "PASS")
    assert commit_msg.rstrip().endswith("PASS")
    assert "differs from generated" not in pre_commit
    assert "run code-forge install-hooks" not in pre_commit
    assert len(calls) == 2 and not outcomes
    assert processes


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_unavailable_invocation_preserves_stale_commit_msg(tmp_path, monkeypatch):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    path = _install(tmp_path) / "commit-msg"
    original = path.read_text()
    changed = original.replace("head -5", "head -3")
    assert changed != original
    path.write_text(changed)
    monkeypatch.setattr(
        hooks,
        "_resolve_forge_invocation",
        lambda: hooks._ForgeInvocationResolution(None, "no_usable_invocation", "unavailable"),
    )
    results = _check_hook_drift(tmp_path)
    assert len(results) == 2
    assert results[0][0] is False and "cannot verify invocation" in results[0][1]
    assert results[1][0] is False and "commit-msg: differs from generated" in results[1][1]


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_resolver_exception_detail_is_bounded(tmp_path, monkeypatch):
    from code_forge import install_hooks as hooks
    from code_forge.doctor import _check_hook_drift

    _init_repo(tmp_path)
    _install(tmp_path)
    monkeypatch.setattr(
        hooks,
        "_resolve_forge_invocation",
        MagicMock(side_effect=ValueError("unexpected\n" + "x" * 1000)),
    )
    results = _check_hook_drift(tmp_path)
    prefix = "pre-commit: cannot verify invocation: "
    assert results[0][0] is False
    assert results[0][1].startswith(prefix)
    assert len(results[0][1][len(prefix) :]) == 240
    assert results[0][1].endswith("...")
    assert "\n" not in results[0][1]
    assert results[1][0] is True


@pytest.mark.usefixtures("fixed_hook_invocation")
def test_hook_alternate_resolution_error_is_not_current(tmp_path, monkeypatch, capsys):
    from code_forge import doctor
    from code_forge import install_hooks as hooks

    _init_repo(tmp_path)
    _install(tmp_path)
    monkeypatch.setattr(
        hooks,
        "_resolve_forge_invocation",
        lambda: hooks._ForgeInvocationResolution("/other/code-forge gate-check", "primary_ok", ""),
    )
    alternate = MagicMock(side_effect=ValueError("identity\n" + "x" * 1000))
    monkeypatch.setattr(hooks, "_interpreter_invocation", alternate)
    monkeypatch.setattr(doctor, "_check_workspace", lambda *a: (True, "fixture", tmp_path))
    monkeypatch.setattr(
        doctor, "_check_gate_yaml", lambda *a: (True, "fixture", {"outlet": "subprocess"})
    )
    monkeypatch.setattr(doctor, "_check_trust", lambda *a: (True, "fixture"))
    monkeypatch.setattr(doctor, "_check_backends", lambda *a, **kw: ([], []))
    monkeypatch.setattr(doctor, "_check_outlet", lambda *a: (True, "fixture"))
    monkeypatch.setattr(doctor, "_audit_tools", lambda *a: [])
    monkeypatch.setattr(doctor, "_audit_python_deps", lambda: [])
    monkeypatch.setattr(doctor, "_check_handshake", lambda: (True, "fixture"))
    monkeypatch.setattr(doctor, "_check_registries", lambda *a: [])
    processes = _guard_hook_processes(monkeypatch)
    rc = doctor.run_doctor(cwd=tmp_path, env={})
    out = capsys.readouterr().out
    assert rc == 1
    pre_commit = next(line for line in out.splitlines() if "hooks:" in line and "pre-commit:" in line)
    commit_msg = next(line for line in out.splitlines() if "hooks:" in line and "commit-msg:" in line)
    detail = "identity " + "x" * 228 + "..."
    assert len(detail) == 240
    assert "pre-commit: cannot verify invocation: " + detail in pre_commit
    assert pre_commit.rstrip().endswith("FAIL")
    assert "commit-msg: current" in commit_msg and commit_msg.rstrip().endswith("PASS")
    alternate.assert_called_once_with()
    assert processes
