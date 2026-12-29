"""Domain exception hierarchy.

Keeping gateway errors independent from FastAPI/MCP SDK lets every layer
raise clear, typed errors that the edge layer translates into JSON-RPC or HTTP.
"""

from __future__ import annotations


class GatewayError(Exception):
    """Base error for all Smart MCP Gateway failures."""

    code: str = "GATEWAY_ERROR"
    jsonrpc_code: int = -32000

    def __init__(
        self, message: str, *, details: dict[str, object] | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class InvalidToolNameError(GatewayError):
    """Raised when a namespaced or raw tool/server name violates format rules."""

    code = "INVALID_TOOL_NAME"
    jsonrpc_code = -32602  # JSON-RPC Invalid params


class UnknownServerError(GatewayError):
    """Raised when a tool call targets an upstream server that is not registered."""

    code = "UNKNOWN_SERVER"
    jsonrpc_code = -32602


class UpstreamUnavailableError(GatewayError):
    """Raised when an upstream server is disconnected or failed to start."""

    code = "UPSTREAM_UNAVAILABLE"
    jsonrpc_code = -32001


class UpstreamTimeoutError(GatewayError):
    """Raised when an upstream tool call exceeds the configured timeout."""

    code = "UPSTREAM_TIMEOUT"
    jsonrpc_code = -32002


class UnauthorizedError(GatewayError):
    """Raised when a client fails authentication (missing or invalid API key)."""

    code = "UNAUTHORIZED"
    jsonrpc_code = -32003


class ForbiddenError(GatewayError):
    """Raised when an authenticated client lacks permission for a tool."""

    code = "FORBIDDEN"
    jsonrpc_code = -32004


class RateLimitExceededError(GatewayError):
    """Raised when a client exceeds its configured requests-per-minute quota."""

    code = "RATE_LIMIT_EXCEEDED"
    jsonrpc_code = -32005

    def __init__(self, message: str, *, retry_after_ms: int) -> None:
        super().__init__(message, details={"retry_after_ms": retry_after_ms})
        self.retry_after_ms = retry_after_ms


class SchemaQuarantinedError(GatewayError):
    """Raised when a tool's schema drifted from its pinned SHA-256 hash."""

    code = "SCHEMA_QUARANTINED"
    jsonrpc_code = -32006


class ConflictError(GatewayError):
    """Raised on optimistic-concurrency or TOCTOU hash mismatches."""

    code = "CONFLICT"
    jsonrpc_code = -32007


class PolicyDeniedError(GatewayError):
    """Raised when the deterministic security firewall blocks a tool call."""

    code = "POLICY_DENIED"
    jsonrpc_code = -32008

    def __init__(
        self,
        message: str,
        *,
        rule_id: str,
        risk_level: str,
    ) -> None:
        super().__init__(
            message,
            details={"rule_id": rule_id, "risk_level": risk_level},
        )
        self.rule_id = rule_id
        self.risk_level = risk_level


class ApprovalRequiredError(GatewayError):
    """Raised (or paused in HITL) when a policy rule demands human approval."""

    code = "APPROVAL_REQUIRED"
    jsonrpc_code = -32009

    def __init__(
        self,
        message: str,
        *,
        rule_id: str,
        risk_level: str,
    ) -> None:
        super().__init__(
            message,
            details={"rule_id": rule_id, "risk_level": risk_level},
        )
        self.rule_id = rule_id
        self.risk_level = risk_level


class ApprovalDeniedError(GatewayError):
    """Raised when a human operator rejects a paused HITL approval request."""

    code = "APPROVAL_DENIED"
    jsonrpc_code = -32010

    def __init__(
        self,
        message: str,
        *,
        approval_id: str,
        decided_by: str | None = None,
    ) -> None:
        super().__init__(
            message,
            details={"approval_id": approval_id, "decided_by": decided_by},
        )
        self.approval_id = approval_id


class ApprovalTimeoutError(GatewayError):
    """Raised when a pending HITL approval expires without a decision."""

    code = "APPROVAL_TIMEOUT"
    jsonrpc_code = -32011

    def __init__(self, message: str, *, approval_id: str) -> None:
        super().__init__(message, details={"approval_id": approval_id})
        self.approval_id = approval_id
