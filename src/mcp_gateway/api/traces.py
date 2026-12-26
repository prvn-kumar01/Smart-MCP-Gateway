"""Control-plane REST API for inspecting and replaying MCP tool call traces."""

from __future__ import annotations

import uuid
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from mcp_gateway.domain.errors import GatewayError, UnauthorizedError
from mcp_gateway.domain.models import (
    ClientPrincipal,
    ReplayRequest,
    ReplayResponse,
    TracePage,
    TraceRecord,
    TraceStatus,
)
from mcp_gateway.pipeline.auth import AuthManager, parse_authorization_header
from mcp_gateway.pipeline.runner import (
    CallPipeline,
    compute_json_diff,
    is_mutating_tool_name,
)
from mcp_gateway.storage.traces_repo import TracesRepository

router = APIRouter(prefix="/api/traces", tags=["traces"])


def _get_traces(request: Request) -> TracesRepository:
    return cast(TracesRepository, request.app.state.traces)


def _get_pipeline(request: Request) -> CallPipeline:
    return cast(CallPipeline, request.app.state.pipeline)


def _require_principal(request: Request) -> ClientPrincipal:
    auth = cast(AuthManager, request.app.state.auth)
    token = parse_authorization_header(
        request.headers.get("authorization"),
        request.headers.get("x-api-key"),
    )
    try:
        return auth.authenticate(token)
    except UnauthorizedError as exc:
        raise HTTPException(status_code=401, detail=exc.message) from exc


PrincipalDep = Annotated[ClientPrincipal, Depends(_require_principal)]


@router.get("", response_model=TracePage)
async def list_traces(
    request: Request,
    principal: PrincipalDep,
    server_name: str | None = None,
    tool_name: str | None = None,
    status: TraceStatus | None = None,
    search: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> TracePage:
    """List captured traces with optional filters and pagination."""
    del principal
    repo = _get_traces(request)
    return await repo.list_traces(
        server_name=server_name,
        tool_name=tool_name,
        status=status,
        search=search,
        limit=limit,
        offset=offset,
    )


@router.get("/{trace_id}", response_model=TraceRecord)
async def get_trace(
    request: Request,
    trace_id: str,
    principal: PrincipalDep,
) -> TraceRecord:
    """Return full payload, error details, and stage timings for one trace."""
    del principal
    repo = _get_traces(request)
    record = await repo.get_trace(trace_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Trace {trace_id!r} not found.")
    return record


@router.post("/{trace_id}/replay", response_model=ReplayResponse)
async def replay_trace(
    request: Request,
    trace_id: str,
    body: ReplayRequest,
    principal: PrincipalDep,
) -> ReplayResponse:
    """Replay a captured tool call (with optional arg edits) and return a JSON diff."""
    repo = _get_traces(request)
    pipeline = _get_pipeline(request)

    original = await repo.get_trace(trace_id)
    if original is None:
        raise HTTPException(status_code=404, detail=f"Trace {trace_id!r} not found.")

    if is_mutating_tool_name(original.tool_name) and not body.confirm_mutating:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Tool {original.tool_name!r} may modify state. "
                "Pass confirm_mutating=true to replay."
            ),
        )

    replay_args = (
        body.arguments if body.arguments is not None else original.request_args
    )
    replay_trace_id = uuid.uuid4().hex[:16]

    try:
        await pipeline.execute(
            original.tool_name,
            replay_args,
            principal=principal,
            trace_id=replay_trace_id,
            parent_trace_id=original.trace_id,
            is_replay=True,
            persist_sync=True,
        )
    except GatewayError:
        # Trace is already saved by CallPipeline.finally; return structured diff below.
        pass

    replayed = await repo.get_trace(replay_trace_id)
    assert replayed is not None

    return ReplayResponse(
        original_trace_id=original.trace_id,
        replay_trace_id=replayed.trace_id,
        status=replayed.status,
        latency_ms=replayed.latency_ms,
        original_response=original.response_body,
        replay_response=replayed.response_body,
        replay_error=replayed.error_body,
        diff_lines=compute_json_diff(original.response_body, replayed.response_body),
    )
