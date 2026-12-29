import json
import sys
from pathlib import Path

import pytest
from mcp import Client, MCPError

from mcp_gateway.mcp_layer.server import (
    DISCOVER_TOOL_NAME,
    INVOKE_TOOL_NAME,
    create_gateway_server,
)
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.auth import (
    AuthManager,
    current_bearer_token,
    hash_api_key,
)
from mcp_gateway.pipeline.evals import evaluate_router
from mcp_gateway.pipeline.hasher import SchemaGuard
from mcp_gateway.pipeline.router import ToolRouter
from mcp_gateway.pipeline.runner import CallPipeline
from mcp_gateway.settings import (
    AuthConfig,
    ClientProfileConfig,
    UpstreamServerConfig,
)
from mcp_gateway.storage.db import Database
from mcp_gateway.storage.registry_repo import SchemaRegistryRepository
from mcp_gateway.storage.router_repo import RouterRepository
from mcp_gateway.storage.traces_repo import TracesRepository


@pytest.mark.asyncio
async def test_meta_tool_mode_filters_rbac_and_quarantine_and_blocks_recursion(
    tmp_path: Path,
) -> None:
    auth = AuthManager(
        AuthConfig(
            enabled=True,
            clients=[
                ClientProfileConfig(
                    id="intern",
                    api_key_sha256=hash_api_key("intern-key"),
                    allow=["notes__search_*", "math__add"],
                    deny=[],
                    rate_limit_rpm=50,
                )
            ],
        )
    )
    configs = [
        UpstreamServerConfig(
            name="notes",
            transport="stdio",
            command=sys.executable,
            args=["mock_servers/notes_server.py"],
        ),
        UpstreamServerConfig(
            name="math",
            transport="stdio",
            command=sys.executable,
            args=["mock_servers/math_server.py"],
        ),
    ]

    db = Database(tmp_path / "meta.db")
    await db.connect()
    traces = TracesRepository(db, flush_interval_seconds=0.05)
    traces.start()
    registry = SchemaRegistryRepository(db)
    guard = SchemaGuard(registry)
    router_repo = RouterRepository(db)
    tool_router = ToolRouter(router_repo, default_strategy="bm25", default_top_k=5)
    upstreams = UpstreamManager(configs)
    await upstreams.start()
    live_tools = upstreams.list_namespaced_tools()
    await guard.sync_tools(live_tools)
    await tool_router.index_tools(live_tools)

    pipeline = CallPipeline(upstreams, traces, auth=auth, schema_guard=guard)
    gateway = create_gateway_server(
        upstreams,
        pipeline,
        auth=auth,
        schema_guard=guard,
        router=tool_router,
        routing_mode="meta_tools",
    )

    try:
        token_var = current_bearer_token.set("intern-key")
        try:
            async with Client(gateway) as client:
                # Meta-Tool mode exposes ONLY 2 tools regardless of catalog size!
                listed = [t.name for t in (await client.list_tools()).tools]
                assert listed == [DISCOVER_TOOL_NAME, INVOKE_TOOL_NAME]

                # Discover MUST hide unauthorized notes__create_note!
                disc = await client.call_tool(
                    DISCOVER_TOOL_NAME, {"query": "create or search notes"}
                )
                first_block = disc.content[0]
                assert hasattr(first_block, "text")
                payload = json.loads(first_block.text)
                hit_names = [h["tool_name"] for h in payload["hits"]]
                assert "notes__search_notes" in hit_names
                assert "notes__create_note" not in hit_names

                # Invoke routes through the FULL pipeline (auth + trace + upstream)!
                inv = await client.call_tool(
                    INVOKE_TOOL_NAME,
                    {"tool_name": "math__add", "arguments": {"a": 7, "b": 8}},
                )
                assert "15" in str(inv.content)

                # Invoking unauthorized tool through invoke_tool MUST still be blocked!
                with pytest.raises(MCPError) as forbidden:
                    await client.call_tool(
                        INVOKE_TOOL_NAME,
                        {
                            "tool_name": "notes__create_note",
                            "arguments": {"title": "no", "body": "no"},
                        },
                    )
                assert forbidden.value.error.code == -32004

                # Recursive gateway call MUST be rejected!
                with pytest.raises(MCPError) as recursive:
                    await client.call_tool(
                        INVOKE_TOOL_NAME,
                        {"tool_name": INVOKE_TOOL_NAME, "arguments": {}},
                    )
                assert recursive.value.error.code == -32602
        finally:
            current_bearer_token.reset(token_var)

        await upstreams.stop()
        await traces.stop()
        assert (await traces.list_traces(status="ok")).total == 1
        assert (await traces.list_traces(status="blocked")).total == 1
    finally:
        await upstreams.stop()
        await traces.stop()
        await db.close()


@pytest.mark.asyncio
async def test_bm25_eval_corpus_achieves_strong_recall_and_token_savings() -> None:
    report = await evaluate_router(strategy="bm25", top_k=5)
    assert report.catalog_size == 60
    assert report.query_count == 30
    assert report.recall_at_k >= 0.90, report.failures
    assert report.mrr >= 0.80, report.failures
    assert report.token_savings_pct >= 80.0
