"""Live end-to-end WebSocket verification against a real uvicorn server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx2
import websockets
import yaml
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

SENIOR_KEY = "ws-senior-token"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_config(cfg_path: Path, db_path: Path, port: int) -> None:
    cfg = {
        "host": "127.0.0.1",
        "port": port,
        "db_path": str(db_path),
        "auth": {
            "enabled": True,
            "clients": [
                {
                    "id": "senior",
                    "api_key_sha256": hashlib.sha256(
                        SENIOR_KEY.encode("utf-8")
                    ).hexdigest(),
                    "allow": ["*"],
                }
            ],
        },
        "hitl": {"enabled": True, "timeout_seconds": 10.0},
        "upstreams": [
            {
                "name": "math",
                "transport": "stdio",
                "command": sys.executable,
                "args": ["mock_servers/math_server.py"],
            },
            {
                "name": "danger",
                "transport": "stdio",
                "command": sys.executable,
                "args": ["mock_servers/danger_server.py"],
            },
        ],
    }
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")


async def _recv_until(
    ws: Any,
    wanted_type: str,
    *,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
        msg: dict[str, Any] = json.loads(raw)
        if msg.get("type") == wanted_type:
            return msg
    raise AssertionError(f"Timed out waiting for WS event {wanted_type!r}")


async def _mcp_call(base: str, tool: str, args: dict[str, Any]) -> None:
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {SENIOR_KEY}"},
        timeout=15.0,
        trust_env=False,
    ) as hc:
        async with Client(
            streamable_http_client(f"{base}/mcp", http_client=hc)
        ) as client:
            await client.call_tool(tool, args)


async def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_dir = Path(tmp)
        port = _free_port()
        cfg_path = tmp_dir / "gateway.yaml"
        log_path = tmp_dir / "ws_srv.log"
        _write_config(cfg_path, tmp_dir / "ws.db", port)

        log_handle = log_path.open("wb")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "mcp_gateway.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            env={**os.environ, "GATEWAY_CONFIG": str(cfg_path)},
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        log_handle.close()

        base = f"http://127.0.0.1:{port}"
        ws_base = f"ws://127.0.0.1:{port}/ws/events"
        try:
            with httpx2.Client(timeout=5.0, trust_env=False) as hc:
                for _ in range(80):
                    try:
                        if hc.get(f"{base}/ready").status_code == 200:
                            break
                    except Exception:
                        await asyncio.sleep(0.2)

            # 1. Missing token MUST be rejected with close code 1008.
            try:
                async with websockets.connect(ws_base):
                    raise AssertionError("Expected unauthorized WS rejection")
            except websockets.exceptions.InvalidStatus as exc:
                status = exc.response.status_code
                print(f"[PASS] WS rejected unauthenticated upgrade (HTTP {status})")
            except websockets.exceptions.ConnectionClosedError as exc:
                assert exc.code == 1008, exc
                print(f"[PASS] WS rejected unauthenticated client (code={exc.code})")

            # 2. Valid token connects and receives live trace + approval events!
            async with websockets.connect(f"{ws_base}?token={SENIOR_KEY}") as ws:
                hello = await _recv_until(ws, "connected")
                assert hello["data"]["client_id"] == "senior"
                print("[PASS] WS connected (client_id=senior)")

                await _mcp_call(base, "math__add", {"a": 5, "b": 7})
                tr = await _recv_until(ws, "trace_completed")
                assert tr["data"]["tool_name"] == "math__add"
                assert tr["data"]["status"] == "ok"
                print("[PASS] WS streamed live trace_completed (math__add)")

                hitl_task = asyncio.create_task(
                    _mcp_call(
                        base,
                        "danger__execute_sql",
                        {"query": "DELETE FROM users WHERE id = 99"},
                    )
                )
                req_ev = await _recv_until(ws, "approval_requested")
                ap_id = req_ev["data"]["id"]
                print(f"[PASS] WS streamed live approval_requested (id={ap_id})")

                with httpx2.Client(timeout=5.0, trust_env=False) as hc:
                    resp = hc.post(
                        f"{base}/api/approvals/{ap_id}/approve",
                        headers={"Authorization": f"Bearer {SENIOR_KEY}"},
                        json={"note": "ws live test"},
                    )
                    assert resp.status_code == 200

                res_ev = await _recv_until(ws, "approval_resolved")
                assert res_ev["data"]["status"] == "approved"
                print("[PASS] WS streamed live approval_resolved (approved)")

                await hitl_task
                tr2 = await _recv_until(ws, "trace_completed")
                assert tr2["data"]["tool_name"] == "danger__execute_sql"
                print("[PASS] WS streamed live trace_completed (danger__execute_sql)")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    print("\nALL LIVE WEBSOCKET CHECKS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
