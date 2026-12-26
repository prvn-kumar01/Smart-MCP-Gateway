import asyncio
import logging
import sys

from mcp_gateway.domain.errors import UpstreamTimeoutError
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.settings import load_config

logging.basicConfig(level=logging.INFO, stream=sys.stderr)


async def main() -> None:
    cfg = load_config("config/gateway.yaml")
    manager = UpstreamManager(cfg.upstreams)

    await manager.start()
    try:
        print("Health:", manager.health_snapshot())
        print("Namespaced tools:", [t.name for t in manager.list_namespaced_tools()])

        res = await manager.call_tool(
            "notes", "create_note", {"title": "hello", "body": "proxy"}
        )
        print("notes__create_note:", res.content)

        # Call slow_op (5s) with call_timeout_seconds=2s -> expect UpstreamTimeoutError!
        try:
            await manager.call_tool("notes", "slow_op", {"delay_ms": 5000})
        except UpstreamTimeoutError as exc:
            print("Timeout caught cleanly:", exc.code, exc.message)

        # Verify server is STILL healthy after a timed-out call
        res2 = await manager.call_tool("notes", "search_notes", {"query": "proxy"})
        print("After timeout, search_notes:", res2.content)
    finally:
        await manager.stop()
        print("After stop:", manager.health_snapshot())


asyncio.run(main())
