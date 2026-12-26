"""Tiny math mock MCP server (second upstream for multi-server routing tests)."""

from __future__ import annotations

import logging
import sys

from mcp.server.mcpserver import MCPServer

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="[math-mock] %(levelname)s: %(message)s",
)

mcp = MCPServer("math-mock")


@mcp.tool()
def add(a: float, b: float) -> float:
    """Add two numbers."""
    return a + b


@mcp.tool()
def divide(a: float, b: float) -> float:
    """Divide a by b (raises ValueError on division by zero)."""
    if b == 0:
        raise ValueError("Cannot divide by zero")
    return a / b


if __name__ == "__main__":
    mcp.run(transport="stdio")
