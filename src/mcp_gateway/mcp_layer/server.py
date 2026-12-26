"""Dynamic Meta-MCP server wired through AuthManager and CallPipeline."""

from __future__ import annotations

import logging
from typing import Any

from mcp import MCPError, types
from mcp.server import ServerRequestContext
from mcp.server.lowlevel import Server

from mcp_gateway.domain.errors import GatewayError
from mcp_gateway.domain.models import ClientPrincipal
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.auth import (
    AuthManager,
    current_bearer_token,
    parse_authorization_header,
)
from mcp_gateway.pipeline.runner import CallPipeline

logger = logging.getLogger(__name__)


def _extract_token(ctx: ServerRequestContext[Any]) -> str | None:
    req = ctx.request
    if req is not None:
        headers = getattr(req, "headers", None)
        if headers is not None:
            token = parse_authorization_header(
                headers.get("authorization"),
                headers.get("x-api-key"),
            )
            if token is not None:
                return token
    return current_bearer_token.get()


def create_gateway_server(
    upstreams: UpstreamManager,
    pipeline: CallPipeline,
    *,
    auth: AuthManager | None = None,
) -> Server[Any]:
    """Build a dynamic MCP Server delegating tool calls to ``pipeline``."""

    def _authenticate(ctx: ServerRequestContext[Any]) -> ClientPrincipal | None:
        if auth is None:
            return None
        return auth.authenticate(_extract_token(ctx))

    async def handle_list_tools(
        ctx: ServerRequestContext[Any],
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        try:
            principal = _authenticate(ctx)
            tools = upstreams.list_namespaced_tools()
            if auth is not None and principal is not None:
                tools = auth.filter_tools(principal, tools)
            return types.ListToolsResult(tools=tools)
        except GatewayError as exc:
            raise MCPError(
                exc.jsonrpc_code,
                exc.message,
                data={"code": exc.code, **exc.details},
            ) from exc

    async def handle_call_tool(
        ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        try:
            principal = _authenticate(ctx)
            return await pipeline.execute(
                params.name,
                params.arguments,
                principal=principal,
            )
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
                data={"code": exc.code, **exc.details},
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
