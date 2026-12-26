import sys
from pathlib import Path

import pytest
from mcp import Client, MCPError

from mcp_gateway.mcp_layer.server import create_gateway_server
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.auth import (
    AuthManager,
    SecretScrubber,
    current_bearer_token,
    hash_api_key,
)
from mcp_gateway.pipeline.runner import CallPipeline
from mcp_gateway.settings import (
    AuthConfig,
    ClientProfileConfig,
    UpstreamServerConfig,
)
from mcp_gateway.storage.db import Database
from mcp_gateway.storage.traces_repo import TracesRepository


@pytest.mark.asyncio
async def test_auth_rbac_rate_limit_and_blocked_traces(tmp_path: Path) -> None:
    auth = AuthManager(
        AuthConfig(
            enabled=True,
            clients=[
                ClientProfileConfig(
                    id="intern",
                    api_key_sha256=hash_api_key("intern-key"),
                    allow=["notes__search_*", "math__add"],
                    deny=[],
                    rate_limit_rpm=2,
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

    db = Database(tmp_path / "auth.db")
    await db.connect()
    traces = TracesRepository(db, flush_interval_seconds=0.05)
    traces.start()
    upstreams = UpstreamManager(configs)
    await upstreams.start()
    pipeline = CallPipeline(
        upstreams,
        traces,
        auth=auth,
        scrubber=SecretScrubber(["super-secret-value"]),
    )
    gateway = create_gateway_server(upstreams, pipeline, auth=auth)

    try:
        async with Client(gateway) as unauth_client:
            # Missing key -> UNAUTHORIZED (-32003)
            with pytest.raises(MCPError) as unauth:
                await unauth_client.list_tools()
            assert unauth.value.error.code == -32003

        token_var = current_bearer_token.set("intern-key")
        try:
            async with Client(gateway) as client:
                # Discovery hides unauthorized tools!
                visible = {t.name for t in (await client.list_tools()).tools}
                assert visible == {"notes__search_notes", "math__add"}

                # Allowed call #1
                res = await client.call_tool("math__add", {"a": 2, "b": 3})
                assert not res.is_error

                # Forbidden call -> FORBIDDEN (-32004) + logged as blocked
                with pytest.raises(MCPError) as forbidden:
                    await client.call_tool(
                        "notes__create_note",
                        {"title": "nope", "body": "super-secret-value"},
                    )
                assert forbidden.value.error.code == -32004

                # Allowed call #2 (hits 2 RPM limit)
                await client.call_tool("math__add", {"a": 4, "b": 5})

                # Call #3 -> RATE_LIMIT_EXCEEDED (-32005)
                with pytest.raises(MCPError) as limited:
                    await client.call_tool("math__add", {"a": 6, "b": 7})
                assert limited.value.error.code == -32005
        finally:
            current_bearer_token.reset(token_var)

        await upstreams.stop()
        await traces.stop()

        blocked = await traces.list_traces(status="blocked", limit=10)
        assert blocked.total == 2
        for item in blocked.items:
            detail = await traces.get_trace(item.trace_id)
            assert detail is not None
            assert "super-secret-value" not in str(detail.request_args)
    finally:
        await upstreams.stop()
        await traces.stop()
        await db.close()
