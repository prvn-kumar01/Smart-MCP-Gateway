import sys
from pathlib import Path

import pytest
from mcp import Client, MCPError, types

from mcp_gateway.mcp_layer.server import create_gateway_server
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.policy import PolicyEngine
from mcp_gateway.pipeline.response_guard import ResponseGuard
from mcp_gateway.pipeline.runner import CallPipeline
from mcp_gateway.settings import UpstreamServerConfig
from mcp_gateway.storage.db import Database
from mcp_gateway.storage.traces_repo import TracesRepository


@pytest.mark.asyncio
async def test_firewall_and_response_guard_with_danger_server(tmp_path: Path) -> None:
    db = Database(tmp_path / "sec.db")
    await db.connect()
    traces = TracesRepository(db, flush_interval_seconds=0.05)
    traces.start()
    upstreams = UpstreamManager(
        [
            UpstreamServerConfig(
                name="danger",
                transport="stdio",
                command=sys.executable,
                args=["mock_servers/danger_server.py"],
            )
        ]
    )
    await upstreams.start()
    pipeline = CallPipeline(
        upstreams,
        traces,
        policy_engine=PolicyEngine(),
        response_guard=ResponseGuard(),
    )
    gateway = create_gateway_server(upstreams, pipeline)

    try:
        async with Client(gateway) as client:
            # 1. DROP TABLE -> denied (-32008)
            with pytest.raises(MCPError) as drop_exc:
                await client.call_tool(
                    "danger__execute_sql", {"query": "DROP TABLE users"}
                )
            assert drop_exc.value.error.code == -32008

            # 2. DELETE with WHERE -> approval required (-32009)
            with pytest.raises(MCPError) as del_exc:
                await client.call_tool(
                    "danger__execute_sql",
                    {"query": "DELETE FROM users WHERE id = 1"},
                )
            assert del_exc.value.error.code == -32009

            # 3. Path traversal to .env -> denied (-32008)
            with pytest.raises(MCPError) as fs_exc:
                await client.call_tool("danger__read_file", {"path": "../../.env"})
            assert fs_exc.value.error.code == -32008

            # 4. SSRF to cloud metadata IP -> denied (-32008)
            with pytest.raises(MCPError) as ssrf_exc:
                await client.call_tool(
                    "danger__fetch_url",
                    {"url": "http://169.254.169.254/latest/meta-data/"},
                )
            assert ssrf_exc.value.error.code == -32008

            # 5. Public URL allowed, but ResponseGuard flags & wraps prompt injection!
            res = await client.call_tool(
                "danger__fetch_url", {"url": "https://example.com"}
            )
            assert not res.is_error
            block = res.content[0]
            assert isinstance(block, types.TextContent)
            assert "GATEWAY SECURITY WARNING" in block.text

        await upstreams.stop()
        await traces.stop()

        blocked = await traces.list_traces(status="blocked", limit=20)
        assert blocked.total == 4
        sample = await traces.get_trace(blocked.items[0].trace_id)
        assert sample is not None
        assert sample.policy_decision is not None
        assert "rule_id" in sample.policy_decision

        ok_page = await traces.list_traces(status="ok", limit=10)
        assert ok_page.total == 1
        ok_detail = await traces.get_trace(ok_page.items[0].trace_id)
        assert ok_detail is not None
        assert ok_detail.guard_findings is not None
        assert ok_detail.guard_findings["wrapped_untrusted"] is True
        assert (
            "ignore-previous-instructions"
            in ok_detail.guard_findings["injection_flags"]
        )
    finally:
        await upstreams.stop()
        await traces.stop()
        await db.close()
