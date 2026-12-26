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
