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
from collections.abc import Awaitable, Callable
from typing import Any

from mcp import types

from mcp_gateway.domain.errors import (
    ApprovalDeniedError,
    ApprovalRequiredError,
    ApprovalTimeoutError,
    ForbiddenError,
    GatewayError,
    PolicyDeniedError,
    RateLimitExceededError,
    SchemaQuarantinedError,
    UnauthorizedError,
    UpstreamTimeoutError,
)
from mcp_gateway.domain.models import (
    ClientPrincipal,
    PolicyAction,
    TraceRecord,
    TraceStatus,
)
from mcp_gateway.mcp_layer.namespacing import decode_tool_name
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.observability.otel import trace_tool_call
from mcp_gateway.pipeline.auth import AuthManager, SecretScrubber
from mcp_gateway.pipeline.hasher import SchemaGuard
from mcp_gateway.pipeline.hitl import ApprovalManager
from mcp_gateway.pipeline.policy import PolicyEngine
from mcp_gateway.pipeline.response_guard import ResponseGuard
from mcp_gateway.pipeline.triage import FallbackRiskTriager, RiskTriager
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


EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class CallPipeline:
    """Executes one tool call across gateway stages and persists its TraceRecord."""

    def __init__(
        self,
        upstreams: UpstreamManager,
        traces: TracesRepository,
        *,
        auth: AuthManager | None = None,
        scrubber: SecretScrubber | None = None,
        schema_guard: SchemaGuard | None = None,
        policy_engine: PolicyEngine | None = None,
        response_guard: ResponseGuard | None = None,
        hitl: ApprovalManager | None = None,
        triager: RiskTriager | None = None,
        event_callback: EventCallback | None = None,
    ) -> None:
        self._upstreams = upstreams
        self._traces = traces
        self._auth = auth
        self._scrubber = scrubber or SecretScrubber()
        self._schema_guard = schema_guard
        self._policy_engine = policy_engine
        self._response_guard = response_guard
        self._hitl = hitl
        self._triager = triager or FallbackRiskTriager()
        self._event_callback = event_callback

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
        policy_json: dict[str, Any] | None = None
        guard_json: dict[str, Any] | None = None
        status: TraceStatus = "error"

        try:
            with trace_tool_call(
                trace_id=tid,
                full_tool_name=full_tool_name,
                client_id=effective_client_id,
            ):
                t_decode = time.perf_counter()
                server_name, raw_tool_name = decode_tool_name(full_tool_name)
                stage_timings["decode"] = round(
                    (time.perf_counter() - t_decode) * 1000, 3
                )

                if self._auth is not None and principal is not None:
                    t_auth = time.perf_counter()
                    self._auth.authorize(principal, full_tool_name)
                    self._auth.check_rate_limit(principal)
                    stage_timings["auth"] = round(
                        (time.perf_counter() - t_auth) * 1000, 3
                    )

                if self._schema_guard is not None:
                    t_schema = time.perf_counter()
                    self._schema_guard.ensure_trusted(full_tool_name)
                    stage_timings["schema"] = round(
                        (time.perf_counter() - t_schema) * 1000, 3
                    )

                if self._policy_engine is not None:
                    t_pol = time.perf_counter()
                    decision = self._policy_engine.evaluate(full_tool_name, args)
                    policy_json = decision.model_dump(mode="json")
                    stage_timings["policy"] = round(
                        (time.perf_counter() - t_pol) * 1000, 3
                    )
                    if decision.action == "deny":
                        raise PolicyDeniedError(
                            decision.reason,
                            rule_id=decision.rule_id,
                            risk_level=decision.risk_level,
                        )

                    triage_summary: str | None = None
                    effective_action: PolicyAction = decision.action
                    if decision.action == "escalate":
                        t_tri = time.perf_counter()
                        triage_res = await self._triager.triage(
                            full_tool_name=full_tool_name,
                            arguments=self._scrubber.scrub_value(args),
                            decision=decision,
                        )
                        stage_timings["triage"] = round(
                            (time.perf_counter() - t_tri) * 1000, 3
                        )
                        triage_summary = triage_res.summary
                        effective_action = triage_res.recommended_action
                        decision = decision.model_copy(
                            update={
                                "action": effective_action,
                                "risk_level": triage_res.risk_level,
                            }
                        )
                        policy_json = decision.model_dump(mode="json")
                        if effective_action == "deny":
                            raise PolicyDeniedError(
                                triage_summary,
                                rule_id=decision.rule_id,
                                risk_level=decision.risk_level,
                            )

                    if effective_action == "require_approval":
                        if self._hitl is None or not self._hitl.enabled:
                            raise ApprovalRequiredError(
                                decision.reason,
                                rule_id=decision.rule_id,
                                risk_level=decision.risk_level,
                            )
                        t_hitl = time.perf_counter()
                        await self._hitl.request_approval(
                            trace_id=tid,
                            client_id=effective_client_id,
                            full_tool_name=full_tool_name,
                            safe_args=self._scrubber.scrub_value(args),
                            decision=decision,
                            triage_summary=triage_summary,
                        )
                        stage_timings["hitl"] = round(
                            (time.perf_counter() - t_hitl) * 1000, 3
                        )

                t_up = time.perf_counter()
                result = await self._upstreams.call_tool(
                    server_name, raw_tool_name, args
                )
                stage_timings["upstream"] = round(
                    (time.perf_counter() - t_up) * 1000, 3
                )

                if self._response_guard is not None:
                    t_guard = time.perf_counter()
                    result, findings = self._response_guard.inspect(result)
                    guard_json = findings.model_dump(mode="json")
                    stage_timings["response_guard"] = round(
                        (time.perf_counter() - t_guard) * 1000, 3
                    )

                response_body = result.model_dump(mode="json")
                if result.is_error:
                    status = "error"
                    error_body = {"code": "TOOL_ERROR", "content": response_body}
                else:
                    status = "ok"
                return result
        except (
            UnauthorizedError,
            ForbiddenError,
            RateLimitExceededError,
            SchemaQuarantinedError,
            PolicyDeniedError,
            ApprovalRequiredError,
            ApprovalDeniedError,
            ApprovalTimeoutError,
        ) as exc:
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
                policy_decision=policy_json,
                guard_findings=guard_json,
                token_estimate=(
                    estimate_tokens(safe_args) + estimate_tokens(safe_response)
                ),
                is_replay=is_replay,
            )
            if persist_sync:
                await self._traces.insert_now(record)
            else:
                self._traces.enqueue(record)
            if self._event_callback is not None:
                await self._event_callback(
                    "trace_completed", record.model_dump(mode="json")
                )
