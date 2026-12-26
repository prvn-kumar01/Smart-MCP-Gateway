# scripts/test_notes.py
import asyncio
import sys

from mcp import Client, StdioServerParameters


async def main() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["mock_servers/notes_server.py"],
    )
    async with Client(params) as client:
        tools = await client.list_tools()
        print("Tools:", [t.name for t in tools.tools])

        res1 = await client.call_tool(
            "create_note", {"title": "mcp", "body": "gateway test"}
        )
        print("create_note:", res1.content)

        res2 = await client.call_tool("search_notes", {"query": "gateway"})
        print("search_notes:", res2.content)

        res3 = await client.call_tool("fail_op", {"message": "test crash"})
        print("fail_op:", res3.is_error, res3.content)


asyncio.run(main())