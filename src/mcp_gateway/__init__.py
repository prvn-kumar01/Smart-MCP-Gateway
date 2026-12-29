"""Smart MCP Gateway public package exports."""

from mcp_gateway.cli import main
from mcp_gateway.sdk import SmartMCPGateway

__all__ = ["SmartMCPGateway", "main"]
