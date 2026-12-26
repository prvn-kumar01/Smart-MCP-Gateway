"""Central tool-call execution pipeline.

Every tool call (live MCP traffic AND REST replays) flows through CallPipeline
so auth, RBAC, rate limiting, scrubbing, tracing, and error handling stay unified.
"""

from __future__ import annotations

import difflib
import json
import re
import time
import uuid
from typing import Any

from mcp import types

from mcp_gateway.domain.errors import (
    ForbiddenError,
    GatewayError,
    RateLimitExceededError,
    UnauthorizedError,
    UpstreamTimeoutError,
)
from mcp_gateway.domain.models import ClientPrincipal, TraceRecord, TraceStatus
from mcp_gateway.mcp_layer.namespacing import decode_tool_name
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.auth import AuthManager, SecretScrubber
from mcp_gateway.storage.traces_repo import TracesRepository

_MUTATING_WORDS_RE = re.compile(
    r"(^|[_.-])(create|update|delete|drop|remove|write|edit|patch|put|post|"
    r"send|push|merge|execute|exec|run|truncate|alter|insert|charge|refund)($|[_.-])",
    re.IGNORECASE,
)


def estimate_tokens(payload: object) -> int:
    """Fast local heuristic (~4 chars/token) for JSON payload size tracking."""
    serialized = json.dumps(payload, ensure_ascii=False, default=str)
    if not serialized:
        return 0
    return max(1, len(serialized) // 4)


def is_mutating_tool_name(tool_name: str) -> bool:
    """Heuristic safety check flagging tools that may cause side effects."""
    return bool(_MUTATING_WORDS_RE.search(tool_name))


def compute_json_diff(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> list[str]:
    """Return unified diff lines between two JSON objects (canonical key order)."""
    before_text = json.dumps(before, indent=2, sort_keys=True, ensure_ascii=False)
    after_text = json.dumps(after, indent=2, sort_keys=True, ensure_ascii=False)
    if before_text == after_text:
        return []
    return list(
        difflib.unified_diff(
            before_text.splitlines(),
            after_text.splitlines(),
            fromfile="original",
            tofile="replay",
            lineterm="",
        )
    )


class CallPipeline:
    """Executes one tool call across gateway stages and persists its TraceRecord."""

    def __init__(
        self,
        upstreams: UpstreamManager,
        traces: TracesRepository,
        *,
        auth: AuthManager | None = None,
        scrubber: SecretScrubber | None = None,
    ) -> None:
        self._upstreams = upstreams
        self._traces = traces
        self._auth = auth
        self._scrubber = scrubber or SecretScrubber()

    async def execute(
        self,
        full_tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        principal: ClientPrincipal | None = None,
        client_id: str = "default",
        trace_id: str | None = None,
        parent_trace_id: str | None = None,
        is_replay: bool = False,
        persist_sync: bool = False,
    ) -> types.CallToolResult:
        """Run a tool call and ALWAYS record a trace (ok, error, timeout, blocked)."""
        tid = trace_id or uuid.uuid4().hex[:16]
        args = arguments or {}
        effective_client_id = principal.client_id if principal else client_id
        started_total = time.perf_counter()
        stage_timings: dict[str, float] = {}

        server_name: str | None = None
        raw_tool_name: str | None = None
        response_body: dict[str, Any] | None = None
        error_body: dict[str, Any] | None = None
        status: TraceStatus = "error"

        try:
            t_decode = time.perf_counter()
            server_name, raw_tool_name = decode_tool_name(full_tool_name)
            stage_timings["decode"] = round((time.perf_counter() - t_decode) * 1000, 3)

            if self._auth is not None and principal is not None:
                t_auth = time.perf_counter()
                self._auth.authorize(principal, full_tool_name)
                self._auth.check_rate_limit(principal)
                stage_timings["auth"] = round((time.perf_counter() - t_auth) * 1000, 3)

            t_up = time.perf_counter()
            result = await self._upstreams.call_tool(server_name, raw_tool_name, args)
            stage_timings["upstream"] = round((time.perf_counter() - t_up) * 1000, 3)

            response_body = result.model_dump(mode="json")
            if result.is_error:
                status = "error"
                error_body = {"code": "TOOL_ERROR", "content": response_body}
            else:
                status = "ok"
            return result
        except (UnauthorizedError, ForbiddenError, RateLimitExceededError) as exc:
            status = "blocked"
            error_body = {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
            raise
        except UpstreamTimeoutError as exc:
            status = "timeout"
            error_body = {"code": exc.code, "message": exc.message}
            raise
        except GatewayError as exc:
            status = "error"
            error_body = {"code": exc.code, "message": exc.message}
            raise
        except Exception as exc:
            status = "error"
            error_body = {"code": "INTERNAL_ERROR", "type": type(exc).__name__}
            raise
        finally:
            total_ms = round((time.perf_counter() - started_total) * 1000, 3)
            safe_args = self._scrubber.scrub_value(args)
            safe_response = self._scrubber.scrub_value(response_body)
            safe_error = self._scrubber.scrub_value(error_body)
            record = TraceRecord(
                trace_id=tid,
                parent_trace_id=parent_trace_id,
                client_id=effective_client_id,
                server_name=server_name,
                tool_name=full_tool_name,
                raw_tool_name=raw_tool_name,
                request_args=safe_args,
                response_body=safe_response,
                error_body=safe_error,
                status=status,
                latency_ms=total_ms,
                stage_timings_ms=stage_timings,
                token_estimate=(
                    estimate_tokens(safe_args) + estimate_tokens(safe_response)
                ),
                is_replay=is_replay,
            )
            if persist_sync:
                await self._traces.insert_now(record)
            else:
                self._traces.enqueue(record)
