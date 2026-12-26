import sys

import pytest
from mcp import Client, MCPError

from mcp_gateway.mcp_layer.server import create_gateway_server
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.settings import UpstreamServerConfig


@pytest.mark.asyncio
async def test_gateway_aggregates_and_routes_multiple_upstreams() -> None:
    configs = [
        UpstreamServerConfig(
            name="notes",
            transport="stdio",
            command=sys.executable,
            args=["mock_servers/notes_server.py"],
            call_timeout_seconds=1.0,
        ),
        UpstreamServerConfig(
            name="math",
            transport="stdio",
            command=sys.executable,
            args=["mock_servers/math_server.py"],
            call_timeout_seconds=1.0,
        ),
        UpstreamServerConfig(
            name="broken",
            transport="stdio",
            command=sys.executable,
            args=["mock_servers/does_not_exist.py"],
            connect_timeout_seconds=5.0,
        ),
    ]

    upstreams = UpstreamManager(configs)
    await upstreams.start()
    try:
        health = upstreams.health_snapshot()
        assert health["notes"]["status"] == "connected"
        assert health["math"]["status"] == "connected"
        assert health["broken"]["status"] == "failed"

        gateway = create_gateway_server(upstreams)
        async with Client(gateway) as client:
            tools_res = await client.list_tools()
            names = {tool.name for tool in tools_res.tools}
            assert "notes__create_note" in names
            assert "math__add" in names

            note_res = await client.call_tool(
                "notes__create_note", {"title": "p1", "body": "proxy works"}
            )
            assert not note_res.is_error

            add_res = await client.call_tool("math__add", {"a": 19, "b": 23})
            assert not add_res.is_error
            assert "42" in str(add_res.content)

            with pytest.raises(MCPError) as bad_name:
                await client.call_tool("missing_prefix", {})
            assert bad_name.value.error.code == -32602

            with pytest.raises(MCPError) as unknown_srv:
                await client.call_tool("ghost__ping", {})
            assert unknown_srv.value.error.code == -32602

            with pytest.raises(MCPError) as broken_srv:
                await client.call_tool("broken__ping", {})
            assert broken_srv.value.error.code == -32001

            with pytest.raises(MCPError) as timed_out:
                await client.call_tool("notes__slow_op", {"delay_ms": 3000})
            assert timed_out.value.error.code == -32002
    finally:
        await upstreams.stop()
