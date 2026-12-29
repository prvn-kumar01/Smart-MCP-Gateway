"""Optional OpenTelemetry tracing wrapper (safe no-op when disabled).

Enable spans by setting ``OTEL_ENABLED=1`` in the environment. Uses the standard
``opentelemetry.trace`` API so Jaeger, Grafana Tempo, Langfuse, or LangSmith
OTLP exporters plug in without changing gateway business logic.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


def is_otel_enabled() -> bool:
    return os.getenv("OTEL_ENABLED", "").lower() in {"1", "true", "yes"}


@contextmanager
def trace_tool_call(
    *,
    trace_id: str,
    full_tool_name: str,
    client_id: str,
) -> Iterator[Any]:
    """Emit an OTel span for one MCP tool call when OTEL_ENABLED=1."""
    if not is_otel_enabled():
        yield None
        return

    try:
        from opentelemetry import trace
    except ImportError:
        yield None
        return

    tracer = trace.get_tracer("smart-mcp-gateway")
    with tracer.start_as_current_span(f"mcp.tool.{full_tool_name}") as span:
        span.set_attribute("mcp.trace_id", trace_id)
        span.set_attribute("mcp.tool.name", full_tool_name)
        span.set_attribute("mcp.client.id", client_id)
        yield span
