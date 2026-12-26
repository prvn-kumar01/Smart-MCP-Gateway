import sys
from pathlib import Path

import pytest
from mcp import Client, MCPError

from mcp_gateway.mcp_layer.server import create_gateway_server
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.runner import CallPipeline
from mcp_gateway.settings import UpstreamServerConfig
from mcp_gateway.storage.db import Database
from mcp_gateway.storage.traces_repo import TracesRepository


@pytest.mark.asyncio
async def test_gateway_aggregates_routes_and_records_traces(tmp_path: Path) -> None:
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

    db = Database(tmp_path / "gw.db")
    await db.connect()
    traces = TracesRepository(db, batch_size=10, flush_interval_seconds=0.05)
    traces.start()
    upstreams = UpstreamManager(configs)
    await upstreams.start()
    pipeline = CallPipeline(upstreams, traces)
    try:
        health = upstreams.health_snapshot()
        assert health["notes"]["status"] == "connected"
        assert health["math"]["status"] == "connected"
        assert health["broken"]["status"] == "failed"

        gateway = create_gateway_server(upstreams, pipeline)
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

        await upstreams.stop()
        await traces.stop()
        page = await traces.list_traces(limit=50)
        assert page.total == 6
        assert (await traces.list_traces(status="ok")).total == 2
        assert (await traces.list_traces(status="timeout")).total == 1
        assert (await traces.list_traces(status="error")).total == 3
    finally:
        await upstreams.stop()
        await traces.stop()
        await db.close()
