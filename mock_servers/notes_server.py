import asyncio
import logging
import sys

from mcp.server.mcpserver import MCPServer

# CRITICAL RULE: stdio MCP mode mein stdout JSON-RPC wire hai.
# Logs hamesha stderr par jaane chahiye — kabhi print() mat karna!
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="[notes-mock] %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)

mcp = MCPServer("notes-mock")

NOTES: dict[str, str] = {}


@mcp.tool()
def create_note(title: str, body: str) -> str:
    """Create or overwrite a note by title."""
    NOTES[title] = body
    logger.info("Created note: %s", title)
    return f"Saved note '{title}' ({len(body)} chars)"


@mcp.tool()
def search_notes(query: str) -> list[dict[str, str]]:
    """Search notes whose title or body contains query (case-insensitive)."""
    q = query.lower()
    return [
        {"title": k, "body": v}
        for k, v in NOTES.items()
        if q in k.lower() or q in v.lower()
    ]


@mcp.tool()
async def slow_op(delay_ms: int = 2000) -> str:
    """Sleep for delay_ms milliseconds (used to test gateway timeouts)."""
    await asyncio.sleep(delay_ms / 1000)
    return f"Finished after {delay_ms}ms"


@mcp.tool()
def fail_op(message: str = "boom") -> str:
    """Always raise an error (used to test error propagation)."""
    raise RuntimeError(message)


if __name__ == "__main__":
    mcp.run(transport="stdio")