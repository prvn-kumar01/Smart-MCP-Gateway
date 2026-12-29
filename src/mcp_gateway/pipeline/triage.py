"""Optional risk-triage layer invoked only when policy returns ``escalate``.

Design philosophy:
- Zero hard LLM dependency: gateway runs 100% deterministically without Ollama/API keys.
- Safe default fallback upgrades ambiguous ``escalate`` decisions to
  ``require_approval`` with a concise blast-radius summary.
- Plug in LangGraph + BYOK (Ollama / Gemini Flash / Groq) later via ``RiskTriager``.
"""

from __future__ import annotations

import importlib.util
from typing import Any, Protocol

from pydantic import BaseModel

from mcp_gateway.domain.models import PolicyAction, PolicyDecision, RiskLevel


class TriageResult(BaseModel):
    """Recommendation produced for an ambiguous escalated tool call."""

    recommended_action: PolicyAction
    risk_level: RiskLevel
    summary: str
    engine: str


class RiskTriager(Protocol):
    """Protocol for deterministic or LangGraph-backed risk triage."""

    async def triage(
        self,
        *,
        full_tool_name: str,
        arguments: dict[str, Any],
        decision: PolicyDecision,
    ) -> TriageResult: ...


class FallbackRiskTriager:
    """Zero-dependency fail-safe triager (always escalates ambiguous calls to HITL)."""

    async def triage(
        self,
        *,
        full_tool_name: str,
        arguments: dict[str, Any],
        decision: PolicyDecision,
    ) -> TriageResult:
        arg_keys = ", ".join(sorted(arguments.keys())) or "none"
        has_langgraph = importlib.util.find_spec("langgraph") is not None
        engine = "langgraph-ready-fallback" if has_langgraph else "heuristic-fallback"
        return TriageResult(
            recommended_action="require_approval",
            risk_level=decision.risk_level if decision.risk_level != "low" else "high",
            summary=(
                f"Escalated call '{full_tool_name}' (args: {arg_keys}) "
                f"for human review: {decision.reason}"
            ),
            engine=engine,
        )
