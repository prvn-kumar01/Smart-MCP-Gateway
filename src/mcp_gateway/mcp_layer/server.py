"""Dynamic Meta-MCP server wired through Auth, SchemaGuard, Router & CallPipeline.

Supports two routing modes:
- ``passthrough`` (default): exposes allowed, trusted upstream tools (optionally
  filtered when an HTTP client supplies ``?routing_query=...`` or ``X-Tool-Query``).
- ``meta_tools`` (universal IDE token-saver): exposes only ``gateway__discover_tools``
  and ``gateway__invoke_tool`` (plus optional pinned tools), cutting prompt bloat by
  80–98% even in clients that only call ``tools/list`` once at startup.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from mcp import MCPError, types
from mcp.server import ServerRequestContext
from mcp.server.lowlevel import Server

from mcp_gateway.domain.errors import GatewayError, InvalidToolNameError
from mcp_gateway.domain.models import ClientPrincipal
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.auth import (
    AuthManager,
    current_bearer_token,
    parse_authorization_header,
)
from mcp_gateway.pipeline.hasher import SchemaGuard
from mcp_gateway.pipeline.router import ToolRouter
from mcp_gateway.pipeline.runner import CallPipeline

logger = logging.getLogger(__name__)

DISCOVER_TOOL_NAME = "gateway__discover_tools"
INVOKE_TOOL_NAME = "gateway__invoke_tool"

META_DISCOVER_TOOL = types.Tool(
    name=DISCOVER_TOOL_NAME,
    description=(
        "Search the gateway's full tool catalog and return only the top relevant "
        "tools with their JSON input schemas. Call this first to save tokens."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "What task or capability you need.",
            },
            "top_k": {
                "type": "integer",
                "description": "Maximum tools to return (1-20, default 5).",
                "minimum": 1,
                "maximum": 20,
            },
        },
        "required": ["query"],
    },
)

META_INVOKE_TOOL = types.Tool(
    name=INVOKE_TOOL_NAME,
    description=(
        "Invoke a discovered upstream tool by its namespaced name "
        "('<server>__<tool>') with JSON arguments."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "tool_name": {
                "type": "string",
                "description": "Exact namespaced tool name from discover_tools.",
            },
            "arguments": {
                "type": "object",
                "description": "Arguments matching the target tool's input_schema.",
            },
        },
        "required": ["tool_name"],
    },
)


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


def _extract_routing_query(ctx: ServerRequestContext[Any]) -> str | None:
    req = ctx.request
    if req is None:
        return None
    headers = getattr(req, "headers", None)
    if headers is not None:
        hint = headers.get("x-tool-query")
        if hint and hint.strip():
            return str(hint).strip()
    query_params = getattr(req, "query_params", None)
    if query_params is not None:
        qp = query_params.get("routing_query")
        if qp and qp.strip():
            return str(qp).strip()
    return None


def create_gateway_server(
    upstreams: UpstreamManager,
    pipeline: CallPipeline,
    *,
    auth: AuthManager | None = None,
    schema_guard: SchemaGuard | None = None,
    router: ToolRouter | None = None,
    routing_mode: Literal["passthrough", "meta_tools"] = "passthrough",
    pinned_tools: list[str] | None = None,
) -> Server[Any]:
    """Build a dynamic MCP Server delegating calls through the gateway pipeline."""
    pinned_set = set(pinned_tools or [])

    def _authenticate(ctx: ServerRequestContext[Any]) -> ClientPrincipal | None:
        if auth is None:
            return None
        return auth.authenticate(_extract_token(ctx))

    def _accessible_tools(principal: ClientPrincipal | None) -> list[types.Tool]:
        tools = upstreams.list_namespaced_tools()
        if auth is not None and principal is not None:
            tools = auth.filter_tools(principal, tools)
        if schema_guard is not None:
            tools = schema_guard.filter_trusted(tools)
        return tools

    async def handle_list_tools(
        ctx: ServerRequestContext[Any],
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        del params
        try:
            principal = _authenticate(ctx)
            query_hint = _extract_routing_query(ctx)

            if query_hint and router is not None:
                resp = await router.search(
                    query_hint,
                    principal=principal,
                    auth=auth,
                    schema_guard=schema_guard,
                )
                matched = {hit.tool_name for hit in resp.hits}
                return types.ListToolsResult(
                    tools=[
                        t
                        for t in _accessible_tools(principal)
                        if t.name in matched
                    ]
                )

            if routing_mode == "meta_tools":
                pinned = [
                    t
                    for t in _accessible_tools(principal)
                    if t.name in pinned_set
                ]
                return types.ListToolsResult(
                    tools=[META_DISCOVER_TOOL, META_INVOKE_TOOL, *pinned]
                )

            return types.ListToolsResult(tools=_accessible_tools(principal))
        except GatewayError as exc:
            raise MCPError(
                exc.jsonrpc_code,
                exc.message,
                data={"code": exc.code, **exc.details},
            ) from exc

    async def _handle_discover(
        principal: ClientPrincipal | None,
        args: dict[str, Any],
    ) -> types.CallToolResult:
        if router is None:
            raise InvalidToolNameError("Tool router is not enabled on this gateway.")
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise InvalidToolNameError("'query' must be a non-empty string.")
        raw_k = args.get("top_k")
        top_k = int(raw_k) if isinstance(raw_k, int) and 1 <= raw_k <= 20 else None
        resp = await router.search(
            query,
            top_k=top_k,
            principal=principal,
            auth=auth,
            schema_guard=schema_guard,
        )
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=json.dumps(resp.model_dump(mode="json"), ensure_ascii=False),
                )
            ]
        )

    async def _handle_invoke(
        principal: ClientPrincipal | None,
        args: dict[str, Any],
    ) -> types.CallToolResult:
        target = args.get("tool_name")
        if not isinstance(target, str) or not target.strip():
            raise InvalidToolNameError("'tool_name' must be a non-empty string.")
        if target in {DISCOVER_TOOL_NAME, INVOKE_TOOL_NAME} or target.startswith(
            "gateway__"
        ):
            raise InvalidToolNameError(
                f"Recursive or reserved gateway tool call blocked: {target!r}."
            )
        target_args = args.get("arguments")
        if target_args is None:
            target_args = {}
        if not isinstance(target_args, dict):
            raise InvalidToolNameError("'arguments' must be a JSON object.")
        return await pipeline.execute(target, target_args, principal=principal)

    async def handle_call_tool(
        ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        try:
            principal = _authenticate(ctx)
            if routing_mode == "meta_tools":
                args = params.arguments or {}
                if params.name == DISCOVER_TOOL_NAME:
                    return await _handle_discover(principal, args)
                if params.name == INVOKE_TOOL_NAME:
                    return await _handle_invoke(principal, args)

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
