"""Dynamic Meta-MCP server wrapping UpstreamManager.

Instead of registering static @mcp.tool() functions, this low-level Server
computes tools/list and routes tools/call dynamically at request time.
"""

from __future__ import annotations

import logging
from typing import Any

from mcp import MCPError, types
from mcp.server import ServerRequestContext
from mcp.server.lowlevel import Server

from mcp_gateway.domain.errors import GatewayError
from mcp_gateway.mcp_layer.namespacing import decode_tool_name
from mcp_gateway.mcp_layer.upstream import UpstreamManager

logger = logging.getLogger(__name__)


def create_gateway_server(upstreams: UpstreamManager) -> Server[Any]:
    """Build a dynamic MCP Server that proxies tool calls to ``upstreams``."""

    async def handle_list_tools(
        ctx: ServerRequestContext[Any],
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        tools = upstreams.list_namespaced_tools()
        return types.ListToolsResult(tools=tools)

    async def handle_call_tool(
        ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        try:
            server_name, tool_name = decode_tool_name(params.name)
            return await upstreams.call_tool(server_name, tool_name, params.arguments)
        except GatewayError as exc:
            logger.warning(
                "Gateway rejected/failed call %r: %s (%s)",
                params.name,
                exc.code,
                exc.message,
            )
            raise MCPError(
                exc.jsonrpc_code,
                exc.message,
                data={"code": exc.code},
            ) from exc
        except Exception as exc:
            logger.exception("Unexpected error handling call %r", params.name)
            raise MCPError(-32603, "Internal gateway error.") from exc

    return Server(
        "smart-mcp-gateway",
        version="0.1.0",
        instructions=(
            "Smart MCP Gateway aggregating multiple upstream MCP servers. "
            "Tool names use '<server>__<tool>' format."
        ),
        on_list_tools=handle_list_tools,
        on_call_tool=handle_call_tool,
    )
