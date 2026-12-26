"""Pure domain models shared across pipeline, storage, and API layers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

TraceStatus = Literal["ok", "error", "timeout", "blocked"]


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string (lexicographically sortable)."""
    return datetime.now(UTC).isoformat()


class TraceRecord(BaseModel):
    """Complete captured record of a single MCP tool call."""

    trace_id: str
    parent_trace_id: str | None = None
    client_id: str = "default"
    server_name: str | None = None
    tool_name: str
    raw_tool_name: str | None = None
    request_args: dict[str, Any] = Field(default_factory=dict)
    response_body: dict[str, Any] | None = None
    error_body: dict[str, Any] | None = None
    status: TraceStatus
    latency_ms: float
    stage_timings_ms: dict[str, float] = Field(default_factory=dict)
    token_estimate: int = 0
    is_replay: bool = False
    created_at: str = Field(default_factory=utc_now_iso)


class TraceSummary(BaseModel):
    """Lightweight trace row for paginated list views."""

    trace_id: str
    parent_trace_id: str | None
    client_id: str
    server_name: str | None
    tool_name: str
    status: TraceStatus
    latency_ms: float
    token_estimate: int
    is_replay: bool
    created_at: str


class TracePage(BaseModel):
    """Paginated response wrapper for trace list queries."""

    items: list[TraceSummary]
    total: int
    limit: int
    offset: int


class ReplayRequest(BaseModel):
    """Request body for replaying a captured tool call."""

    arguments: dict[str, Any] | None = None
    confirm_mutating: bool = False


class ReplayResponse(BaseModel):
    """Result and diff returned after replaying a trace."""

    original_trace_id: str
    replay_trace_id: str
    status: TraceStatus
    latency_ms: float
    original_response: dict[str, Any] | None
    replay_response: dict[str, Any] | None
    replay_error: dict[str, Any] | None
    diff_lines: list[str]


class ClientPrincipal(BaseModel):
    """Authenticated caller identity with tool-level RBAC rules."""

    client_id: str
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    rate_limit_rpm: int = Field(default=60, gt=0)
