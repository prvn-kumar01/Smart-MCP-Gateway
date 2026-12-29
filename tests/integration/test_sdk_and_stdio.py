"""Integration tests for embedded SmartMCPGateway SDK and stdio drop-in mode."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest
import yaml
from mcp import Client, StdioServerParameters

from mcp_gateway import SmartMCPGateway
from mcp_gateway.domain.errors import ForbiddenError, PolicyDeniedError
from mcp_gateway.settings import (
    AuthConfig,
    ClientProfileConfig,
    GatewayConfig,
    RoutingConfig,
    UpstreamServerConfig,
)


@pytest.mark.asyncio
async def test_embedded_sdk_runs_full_middleware_stack(tmp_path: Path) -> None:
    cfg = GatewayConfig(
        db_path=str(tmp_path / "sdk.db"),
        auth=AuthConfig(
            enabled=True,
            clients=[
                ClientProfileConfig(
                    id="app-reader",
                    api_key_sha256=hashlib.sha256(b"sdk-key").hexdigest(),
                    allow=["math__add", "danger__execute_sql"],
                )
            ],
        ),
        routing=RoutingConfig(mode="meta_tools", strategy="bm25", default_top_k=3),
        upstreams=[
            UpstreamServerConfig(
                name="math",
                transport="stdio",
                command=sys.executable,
                args=["mock_servers/math_server.py"],
            ),
            UpstreamServerConfig(
                name="danger",
                transport="stdio",
                command=sys.executable,
                args=["mock_servers/danger_server.py"],
            ),
        ],
    )

    async with SmartMCPGateway(cfg) as gw:
        # Discovery respects RBAC.
        hits = await gw.discover("add two numbers", api_key="sdk-key")
        assert hits.hits[0].tool_name == "math__add"

        # Allowed tool executes cleanly.
        res = await gw.call_tool("math__add", {"a": 20, "b": 22}, api_key="sdk-key")
        assert "42" in str(res.content)

        # RBAC blocks unauthorized tool.
        with pytest.raises(ForbiddenError):
            await gw.call_tool(
                "danger__send_message",
                {"channel": "dev", "text": "nope"},
                api_key="sdk-key",
            )

        # Policy firewall still blocks DROP TABLE inside embedded SDK!
        with pytest.raises(PolicyDeniedError):
            await gw.call_tool(
                "danger__execute_sql",
                {"query": "DROP TABLE users"},
                api_key="sdk-key",
            )

        # In-process MCP Client also works cleanly against gw.mcp_server!
        tools = await gw.list_tools(api_key="sdk-key")
        assert {t.name for t in tools} == {"math__add", "danger__execute_sql"}


@pytest.mark.asyncio
async def test_stdio_drop_in_mode_serves_real_mcp_client(tmp_path: Path) -> None:
    cfg_path = tmp_path / "stdio_gateway.yaml"
    log_path = tmp_path / "stdio.log"
    cfg = {
        "db_path": str(tmp_path / "stdio.db"),
        "routing": {"mode": "passthrough", "strategy": "bm25"},
        "upstreams": [
            {
                "name": "math",
                "transport": "stdio",
                "command": sys.executable,
                "args": ["mock_servers/math_server.py"],
            }
        ],
    }
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "mcp_gateway",
            "stdio",
            "--config",
            str(cfg_path),
            "--log-file",
            str(log_path),
        ],
    )
    async with Client(params) as client:
        listed = await client.list_tools()
        assert "math__add" in {t.name for t in listed.tools}
        res = await client.call_tool("math__add", {"a": 11, "b": 31})
        assert "42" in str(res.content)
