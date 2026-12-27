# SPDX-License-Identifier: Apache-2.0
"""Resolve SDK settings before constructing the MCP server."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"


def test_server_import_with_warnings_as_errors():
    pytest.importorskip("mcp")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-W",
            "error",
            "-c",
            (
                "import code_forge.mcp_server; "
                "from code_forge.mcp_server import mcp; "
                "Settings = type(mcp.settings); "
                "assert Settings.__pydantic_complete__; "
                'assert Settings.model_fields["lifespan"].annotation is not None'
            ),
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "remove_cwd",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Windows locks the current directory",
            ),
        ),
    ],
)
def test_import_probe_uses_its_source_root(tmp_path, monkeypatch, remove_cwd):
    original_run = subprocess.run
    seen = []

    def record_run(*args, **kwargs):
        seen.append(kwargs.get("cwd"))
        return original_run(*args, **kwargs)

    caller_dir = tmp_path / "caller"
    caller_dir.mkdir()
    monkeypatch.chdir(caller_dir)
    if remove_cwd:
        caller_dir.rmdir()
    monkeypatch.setattr(subprocess, "run", record_run)
    test_server_import_with_warnings_as_errors()
    assert seen == [Path(__file__).resolve().parents[1]]


@pytest.mark.asyncio
async def test_mcp_sdk_stdio_protocols(tmp_path):
    """Native SDK negotiation, stable tool schema and read-only status with no backend."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from tests.mcp_sdk_helpers import MCP_V2, client_timeout, wire_field

    source = SOURCE_ROOT
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "code_forge.mcp_server"],
        cwd=str(tmp_path),
        env={
            "PYTHONPATH": os.pathsep.join(
                [str(source), *[p for p in sys.path if p and "site-packages" in p]]
            ),
            "HOME": str(tmp_path),
        },
    )

    async def check(client):
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert len(tools) == 10
        status = tools["forge_server_status"]
        assert wire_field(status.annotations, "readOnlyHint") is True
        assert wire_field(status, "inputSchema").get("properties", {}) == {}
        result = await client.call_tool("forge_server_status", {})
        assert not wire_field(result, "isError")
        data = wire_field(result, "structuredContent")
        assert data["loaded_digest"] == data["current_digest"]

    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=client_timeout(5)) as client,
    ):
        await client.initialize()
        await check(client)
    if MCP_V2:
        from mcp import Client
        from mcp.shared.exceptions import MCPError

        async with Client(stdio_client(params), mode="2026-07-28", read_timeout_seconds=5) as client:
            assert client.protocol_version == "2026-07-28"
            await check(client)
            with pytest.raises(MCPError, match="finite positive") as refused:
                await client.call_tool("forge_review", {"timeout_s": -1})
            assert refused.value.code == -32602
            await check(client)
