"""End-to-end client test against a live HTTP Smart MCP Gateway."""

import asyncio
import json
import urllib.request

from mcp import Client, MCPError


def fetch_json(url: str) -> object:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def main() -> None:
    print("GET /health ->", fetch_json("http://127.0.0.1:8000/health"))
    print("GET /ready  ->", fetch_json("http://127.0.0.1:8000/ready"))

    async with Client("http://127.0.0.1:8000/mcp") as client:
        tools = await client.list_tools()
        print("Aggregated tools:", [t.name for t in tools.tools])

        r1 = await client.call_tool(
            "notes__create_note", {"title": "phase1", "body": "HTTP proxy works!"}
        )
        print("notes__create_note ->", r1.content)

        r2 = await client.call_tool("math__add", {"a": 100, "b": 234})
        print("math__add ->", r2.content)

        try:
            await client.call_tool("notes__slow_op", {"delay_ms": 5000})
        except MCPError as exc:
            print("Timeout MCPError ->", exc.error.code, exc.error.message)


asyncio.run(main())
