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
    policy_decision: dict[str, Any] | None = None
    guard_findings: dict[str, Any] | None = None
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


SchemaStatus = Literal["trusted", "quarantined"]
SchemaEventType = Literal["pinned", "drifted", "approved", "restored"]


class ToolSchemaRecord(BaseModel):
    """Pinned and current schema state for one namespaced tool."""

    tool_name: str
    server_name: str
    raw_tool_name: str
    canonical_hash: str
    pinned_hash: str
    status: SchemaStatus
    schema_snapshot: dict[str, Any]
    pinned_snapshot: dict[str, Any]
    diff_lines: list[str] = Field(default_factory=list)
    suspicious_unicode: list[str] = Field(default_factory=list)
    first_seen_at: str
    last_seen_at: str
    approved_at: str | None = None
    approved_by: str | None = None


class SchemaEventRecord(BaseModel):
    """Immutable audit record of a tool schema lifecycle event."""

    id: int
    tool_name: str
    event_type: SchemaEventType
    old_hash: str | None = None
    new_hash: str
    diff_lines: list[str] = Field(default_factory=list)
    actor: str
    created_at: str


class ToolDiffResponse(BaseModel):
    """Detailed drift inspection payload for operators."""

    tool_name: str
    status: SchemaStatus
    pinned_hash: str
    current_hash: str
    diff_lines: list[str]
    suspicious_unicode: list[str]
    events: list[SchemaEventRecord]


class ApproveHashRequest(BaseModel):
    """Operator approval payload requiring the exact reviewed hash (TOCTOU guard)."""

    expected_hash: str = Field(min_length=64, max_length=64)
    actor: str = "operator"


class SchemaSyncSummary(BaseModel):
    """Counts returned after syncing upstream tool definitions."""

    pinned: int = 0
    unchanged: int = 0
    quarantined: int = 0
    restored: int = 0
    drifted_tools: list[str] = Field(default_factory=list)


RoutingStrategy = Literal["bm25", "vector", "hybrid"]


class ToolSearchHit(BaseModel):
    """One ranked tool returned by the dynamic router."""

    tool_name: str
    description: str
    score: float
    bm25_rank: int | None = None
    vector_rank: int | None = None
    input_schema: dict[str, Any] = Field(default_factory=dict)


class ToolSearchRequest(BaseModel):
    """Interactive tool-discovery request payload."""

    query: str = Field(min_length=1)
    top_k: int = Field(default=5, ge=1, le=20)
    strategy: RoutingStrategy | None = None


class ToolSearchResponse(BaseModel):
    """Ranked discovery hits with token-savings telemetry."""

    query: str
    strategy: RoutingStrategy
    latency_ms: float
    tokens_full_catalog: int
    tokens_returned: int
    token_savings_pct: float
    hits: list[ToolSearchHit]


class EvalFailure(BaseModel):
    """Single query where the router missed at least one expected tool in top-k."""

    query: str
    expected: list[str]
    predicted: list[str]


class EvalRunRequest(BaseModel):
    """Configuration for running an offline router benchmark."""

    strategy: RoutingStrategy = "bm25"
    top_k: int = Field(default=5, ge=1, le=20)


class EvalRunRecord(BaseModel):
    """Persisted benchmark scorecard for one router evaluation run."""

    id: int | None = None
    strategy: RoutingStrategy
    k: int
    query_count: int
    catalog_size: int
    recall_at_k: float
    precision_at_k: float
    mrr: float
    avg_latency_ms: float
    p95_latency_ms: float
    avg_full_tokens: int
    avg_routed_tokens: int
    token_savings_pct: float
    failures: list[EvalFailure] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)


PolicyAction = Literal["allow", "deny", "require_approval", "escalate"]
RiskLevel = Literal["low", "medium", "high", "critical"]


class PolicyDecision(BaseModel):
    """Deterministic decision returned by the Phase 6 Policy Firewall."""

    action: PolicyAction = "allow"
    rule_id: str = "default-allow"
    reason: str = "No restrictive policy rule matched."
    risk_level: RiskLevel = "low"


class ResponseGuardFindings(BaseModel):
    """Outbound secret/PII redaction and prompt-injection scan telemetry."""

    redacted_secrets: list[str] = Field(default_factory=list)
    redacted_pii: list[str] = Field(default_factory=list)
    injection_flags: list[str] = Field(default_factory=list)
    wrapped_untrusted: bool = False


ApprovalStatus = Literal["pending", "approved", "denied", "expired", "cancelled"]


class ApprovalRecord(BaseModel):
    """Durable HITL approval request persisted in SQLite."""

    id: str
    trace_id: str
    client_id: str
    tool_name: str
    request_args: dict[str, Any] = Field(default_factory=dict)
    rule_id: str
    reason: str
    risk_level: RiskLevel
    triage_summary: str | None = None
    status: ApprovalStatus = "pending"
    decided_by: str | None = None
    decision_note: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    expires_at: str
    decided_at: str | None = None


class ApprovalDecisionRequest(BaseModel):
    """Body passed when an operator approves or denies a pending action."""

    actor: str = "operator"
    note: str = ""
