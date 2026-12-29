"""stdio MCP transport runner for Claude Desktop, Cursor, and local CLI hosts.

CRITICAL: In stdio mode, ``stdout`` IS the JSON-RPC wire protocol.
All logging MUST go to ``stderr`` or a log file — never ``print()`` to stdout.
"""

from __future__ import annotations

import logging
import os
import sys

from mcp.server.stdio import stdio_server

from mcp_gateway.pipeline.auth import current_bearer_token
from mcp_gateway.sdk import SmartMCPGateway
from mcp_gateway.settings import GatewayConfig


def configure_stdio_logging(log_file: str | None = None) -> None:
    """Route all logs safely away from stdout so JSON-RPC framing stays intact."""
    root = logging.getLogger()
    root.handlers.clear()
    handler: logging.Handler
    if log_file:
        handler = logging.FileHandler(log_file, encoding="utf-8")
    else:
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    )
    root.addHandler(handler)
    root.setLevel(logging.INFO)


async def run_stdio_gateway(
    config: GatewayConfig,
    *,
    client_key: str | None = None,
    log_file: str | None = None,
) -> None:
    """Start the gateway over stdin/stdout with clean reverse-order shutdown."""
    configure_stdio_logging(log_file)
    effective_key = client_key if client_key is not None else os.getenv(
        "GATEWAY_CLIENT_KEY"
    )
    token_reset = current_bearer_token.set(effective_key)
    try:
        async with SmartMCPGateway(config) as gw:
            async with stdio_server() as (read_stream, write_stream):
                await gw.mcp_server.run(
                    read_stream,
                    write_stream,
                    gw.mcp_server.create_initialization_options(),
                )
    finally:
        current_bearer_token.reset(token_reset)
