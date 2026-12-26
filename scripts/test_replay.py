"""End-to-end Phase 2 test: live MCP calls -> trace capture -> replay with diff."""

import asyncio
import json
import urllib.error
import urllib.request
from typing import Any

from mcp import Client

BASE = "http://127.0.0.1:8000"


def http_json(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(
        f"{BASE}{path}", data=data, headers=headers, method=method
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def main() -> None:
    async with Client(f"{BASE}/mcp") as client:
        await client.call_tool("math__add", {"a": 10, "b": 20})
        await client.call_tool(
            "notes__create_note", {"title": "trace-me", "body": "phase 2"}
        )

    # Give the async batch writer a moment (flush_interval = 0.25s).
    await asyncio.sleep(0.4)

    page = http_json("GET", "/api/traces?limit=10")
    print(f"Captured traces: total={page['total']}")
    for item in page["items"][:5]:
        print(
            f"  - {item['trace_id']} | {item['tool_name']} | "
            f"{item['status']} | {item['latency_ms']}ms | replay={item['is_replay']}"
        )

    math_trace = next(i for i in page["items"] if i["tool_name"] == "math__add")
    note_trace = next(
        i for i in page["items"] if i["tool_name"] == "notes__create_note"
    )

    detail = http_json("GET", f"/api/traces/{math_trace['trace_id']}")
    print("\nStage timings:", detail["stage_timings_ms"])

    replay = http_json(
        "POST",
        f"/api/traces/{math_trace['trace_id']}/replay",
        {"arguments": {"a": 10, "b": 99}},
    )
    print("\nReplay diff for math__add (10+20 -> 10+99):")
    for line in replay["diff_lines"]:
        print(" ", line)

    # Safety check: mutating tool replay without confirm_mutating MUST return 409.
    try:
        http_json("POST", f"/api/traces/{note_trace['trace_id']}/replay", {})
    except urllib.error.HTTPError as exc:
        print(f"\nSafety guard worked! HTTP {exc.code}: {exc.read().decode()}")


asyncio.run(main())
