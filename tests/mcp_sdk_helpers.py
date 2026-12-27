# SPDX-License-Identifier: Apache-2.0
"""Test projection across the SDK's native Python field spellings."""

from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version

try:
    MCP_V2 = version("mcp").split(".", 1)[0] == "2"
except PackageNotFoundError:
    MCP_V2 = False


FieldNames = {
    "structuredContent": "structured_content",
    "isError": "is_error",
    "readOnlyHint": "read_only_hint",
    "destructiveHint": "destructive_hint",
    "idempotentHint": "idempotent_hint",
    "inputSchema": "input_schema",
    "outputSchema": "output_schema",
}


def wire_field(value, name):
    return getattr(value, FieldNames[name] if MCP_V2 else name)


def rpc_message(value):
    from mcp.types import JSONRPCMessage

    return value if MCP_V2 else JSONRPCMessage(value)


def rpc_root(value):
    return value if MCP_V2 else value.root


def parse_rpc(raw):
    from mcp.types import JSONRPCMessage
    from pydantic import TypeAdapter

    return (
        TypeAdapter(JSONRPCMessage).validate_json(raw)
        if MCP_V2
        else JSONRPCMessage.model_validate_json(raw)
    )


async def manager_call(server, name, arguments):
    if MCP_V2:
        return await server._tool_manager.call_tool(name, arguments, None)
    return await server._tool_manager.call_tool(name, arguments)


def client_timeout(seconds):
    from datetime import timedelta

    return seconds if MCP_V2 else timedelta(seconds=seconds)


@asynccontextmanager
async def connected_session(server, seconds):
    if not MCP_V2:
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(
            server, read_timeout_seconds=client_timeout(seconds)
        ) as session:
            yield session
        return
    import anyio
    from mcp import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    from code_forge.mcp_server import _TimeoutReceiveStream

    low = server._lowlevel_server
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as group:
            group.start_soon(
                low.run,
                _TimeoutReceiveStream(*server_streams),
                server_streams[1],
                low.create_initialization_options(),
            )
            async with ClientSession(
                *client_streams, read_timeout_seconds=client_timeout(seconds)
            ) as session:
                await session.initialize()
                yield session
            await client_streams[1].aclose()
