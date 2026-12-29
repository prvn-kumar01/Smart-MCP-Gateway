"""Control-plane REST API for tool schema registry, drift diffs & re-pinning."""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter, HTTPException, Request

from mcp_gateway.api.deps import PrincipalDep
from mcp_gateway.api.ws import EventHub
from mcp_gateway.domain.errors import ConflictError
from mcp_gateway.domain.models import (
    ApproveHashRequest,
    SchemaStatus,
    SchemaSyncSummary,
    ToolDiffResponse,
    ToolSchemaRecord,
    ToolSearchRequest,
    ToolSearchResponse,
)
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.auth import AuthManager
from mcp_gateway.pipeline.hasher import SchemaGuard
from mcp_gateway.pipeline.router import ToolRouter
from mcp_gateway.storage.registry_repo import SchemaRegistryRepository

router = APIRouter(prefix="/api/tools", tags=["tools"])


def _get_registry(request: Request) -> SchemaRegistryRepository:
    return cast(SchemaRegistryRepository, request.app.state.registry)


def _get_guard(request: Request) -> SchemaGuard:
    return cast(SchemaGuard, request.app.state.schema_guard)


def _get_upstreams(request: Request) -> UpstreamManager:
    return cast(UpstreamManager, request.app.state.upstreams)


def _get_router(request: Request) -> ToolRouter:
    return cast(ToolRouter, request.app.state.router)


def _get_auth(request: Request) -> AuthManager:
    return cast(AuthManager, request.app.state.auth)


@router.get("", response_model=list[ToolSchemaRecord])
async def list_tools(
    request: Request,
    principal: PrincipalDep,
    status: SchemaStatus | None = None,
    server_name: str | None = None,
) -> list[ToolSchemaRecord]:
    """List registered tool schemas (including quarantined drifted tools)."""
    del principal
    registry = _get_registry(request)
    return await registry.list_tools(status=status, server_name=server_name)


@router.post("/resync", response_model=SchemaSyncSummary)
async def resync_tools(
    request: Request,
    principal: PrincipalDep,
) -> SchemaSyncSummary:
    """Re-fetch live upstream tool lists, verify hashes, and re-index router."""
    upstreams = _get_upstreams(request)
    guard = _get_guard(request)
    live_tools = await upstreams.refresh_tools()
    summary = await guard.sync_tools(live_tools, actor=principal.client_id)
    await _get_router(request).index_tools(live_tools)
    hub = cast(EventHub, request.app.state.events)
    if summary.drifted_tools:
        await hub.broadcast(
            "schema_drifted",
            {"drifted_tools": summary.drifted_tools},
        )
    return summary


@router.post("/search", response_model=ToolSearchResponse)
async def search_tools(
    request: Request,
    body: ToolSearchRequest,
    principal: PrincipalDep,
) -> ToolSearchResponse:
    """Search allowed, trusted tools using the dynamic router."""
    return await _get_router(request).search(
        body.query,
        top_k=body.top_k,
        strategy=body.strategy,
        principal=principal,
        auth=_get_auth(request),
        schema_guard=_get_guard(request),
    )


@router.get("/{tool_name}", response_model=ToolSchemaRecord)
async def get_tool(
    request: Request,
    tool_name: str,
    principal: PrincipalDep,
) -> ToolSchemaRecord:
    """Inspect one tool's pinned and current schema snapshot."""
    del principal
    record = await _get_registry(request).get_tool(tool_name)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Tool {tool_name!r} not found.")
    return record


@router.get("/{tool_name}/diff", response_model=ToolDiffResponse)
async def get_tool_diff(
    request: Request,
    tool_name: str,
    principal: PrincipalDep,
) -> ToolDiffResponse:
    """Return pinned vs. current schema diff, Unicode warnings, and event history."""
    del principal
    registry = _get_registry(request)
    record = await registry.get_tool(tool_name)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Tool {tool_name!r} not found.")
    events = await registry.list_events(tool_name, limit=50)
    return ToolDiffResponse(
        tool_name=record.tool_name,
        status=record.status,
        pinned_hash=record.pinned_hash,
        current_hash=record.canonical_hash,
        diff_lines=record.diff_lines,
        suspicious_unicode=record.suspicious_unicode,
        events=events,
    )


@router.post("/{tool_name}/approve-hash", response_model=ToolSchemaRecord)
async def approve_tool_hash(
    request: Request,
    tool_name: str,
    body: ApproveHashRequest,
    principal: PrincipalDep,
) -> ToolSchemaRecord:
    """Explicitly re-pin a drifted tool if its hash matches ``expected_hash``."""
    guard = _get_guard(request)
    actor = body.actor if body.actor != "operator" else principal.client_id
    try:
        updated = await guard.approve_hash(
            tool_name,
            expected_hash=body.expected_hash,
            actor=actor,
        )
        hub = cast(EventHub, request.app.state.events)
        await hub.broadcast("schema_approved", {"tool_name": tool_name})
        return updated
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=exc.message) from exc
