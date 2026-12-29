"""Full end-to-end verification script for Phases 1–4 over REAL Streamable HTTP.

Tests every layer together against a real uvicorn process using an isolated temp
SQLite DB (never modifies your repo's data/gateway.db or config/gateway.yaml):
  - Phase 1: Health/readiness, multi-server routing, partial degradation, timeouts
  - Phase 2: Async trace capture, stage timings, replay diff, 409 mutating guard
  - Phase 3: Bearer auth, RBAC hidden tools, secret redaction, sliding-window 429
  - Phase 4: Day-1 TOFU pin -> Day-2 rug-pull quarantine -> Unicode diff ->
             TOCTOU 409 guard -> hash approval -> immutable audit trail
"""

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
import yaml
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

INTERN_KEY = "intern-e2e-secret-token"
SENIOR_KEY = "senior-e2e-secret-token"
UPSTREAM_SECRET = "ghp_e2e_super_secret_value_987654"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_config(path: Path, db_path: Path, port: int, *, rug_pull: bool) -> None:
    danger_env: dict[str, str] = {"PYTHONUNBUFFERED": "1"}
    if rug_pull:
        danger_env["RUG_PULL"] = "1"

    cfg = {
        "host": "127.0.0.1",
        "port": port,
        "db_path": str(db_path),
        "auth": {
            "enabled": True,
            "clients": [
                {
                    "id": "intern",
                    "api_key_sha256": _sha256(INTERN_KEY),
                    "allow": [
                        "notes__search_*",
                        "math__add",
                        "danger__send_message",
                    ],
                    "deny": ["notes__create_*", "danger__execute_sql"],
                    "rate_limit_rpm": 5,
                },
                {
                    "id": "senior",
                    "api_key_sha256": _sha256(SENIOR_KEY),
                    "allow": ["*"],
                    "deny": [],
                    "rate_limit_rpm": 100,
                },
            ],
        },
        "upstreams": [
            {
                "name": "notes",
                "transport": "stdio",
                "enabled": True,
                "command": sys.executable,
                "args": ["mock_servers/notes_server.py"],
                "env": {"DEMO_UPSTREAM_SECRET": "env:DEMO_UPSTREAM_SECRET"},
                "call_timeout_seconds": 1.0,
            },
            {
                "name": "math",
                "transport": "stdio",
                "enabled": True,
                "command": sys.executable,
                "args": ["mock_servers/math_server.py"],
                "call_timeout_seconds": 2.0,
            },
            {
                "name": "danger",
                "transport": "stdio",
                "enabled": True,
                "command": sys.executable,
                "args": ["mock_servers/danger_server.py"],
                "env": danger_env,
                "call_timeout_seconds": 2.0,
            },
            {
                "name": "broken",
                "transport": "stdio",
                "enabled": True,
                "command": sys.executable,
                "args": ["mock_servers/does_not_exist.py"],
                "connect_timeout_seconds": 4.0,
            },
        ],
    }
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")


def _http_json(
    base: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    with httpx2.Client(timeout=10.0, trust_env=False) as client:
        resp = client.request(method, f"{base}{path}", headers=headers, json=body)
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, resp.text


def _start_server(cfg_path: Path, port: int, log_file: Path) -> subprocess.Popen[bytes]:
    env = {
        **os.environ,
        "GATEWAY_CONFIG": str(cfg_path),
        "DEMO_UPSTREAM_SECRET": UPSTREAM_SECRET,
    }
    log_handle = log_file.open("wb")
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
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    log_handle.close()
    deadline = time.monotonic() + 25
    base = f"http://127.0.0.1:{port}"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = log_file.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"Server exited early:\n{out}")
        try:
            code, _ = _http_json(base, "GET", "/ready")
            if code == 200:
                return proc
        except Exception:
            time.sleep(0.2)
    _stop_server(proc, dump_logs=True, log_file=log_file)
    raise RuntimeError("Server did not become ready within 25s.")


def _stop_server(
    proc: subprocess.Popen[bytes],
    *,
    dump_logs: bool = False,
    log_file: Path | None = None,
) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    if dump_logs and log_file and log_file.exists():
        print("\n--- SERVER LOGS ---")
        print(log_file.read_text(encoding="utf-8", errors="replace"))


def _ok(label: str, detail: str = "") -> None:
    suffix = f" ({detail})" if detail else ""
    print(f"[PASS] {label}{suffix}")


async def _mcp_session(base: str, token: str | None) -> tuple[httpx2.AsyncClient, str]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx2.AsyncClient(headers=headers, timeout=15.0), f"{base}/mcp"


async def _run_day_1(base: str) -> None:
    print("\n=== DAY 1: Phases 1–4 Baseline ===")

    # 1. Health & Readiness (partial degradation: broken down, 3 healthy)
    code, health = _http_json(base, "GET", "/health")
    assert code == 200 and health["status"] == "degraded", health
    assert health["auth_enabled"] is True
    assert health["upstreams"]["notes"]["status"] == "connected"
    assert health["upstreams"]["math"]["status"] == "connected"
    assert health["upstreams"]["danger"]["status"] == "connected"
    assert health["upstreams"]["broken"]["status"] == "failed"
    _ok("Phase 1 /health partial degradation", f"status={health['status']}")

    code, ready = _http_json(base, "GET", "/ready")
    assert code == 200 and ready["status"] == "degraded"
    _ok("Phase 1 /ready returns 200 while degraded")

    # 2. REST Auth checks
    c1, _ = _http_json(base, "GET", "/api/traces")
    c2, _ = _http_json(base, "GET", "/api/traces", token="wrong-key")
    c3, _ = _http_json(base, "GET", "/api/tools")
    assert (c1, c2, c3) == (401, 401, 401), (c1, c2, c3)
    _ok("Phase 3 REST auth rejects missing/invalid keys", "401/401/401")

    # 3. MCP Auth check (no key)
    hc, url = await _mcp_session(base, None)
    async with hc:
        async with Client(streamable_http_client(url, http_client=hc)) as client:
            try:
                await client.list_tools()
                raise AssertionError("Expected UNAUTHORIZED")
            except MCPError as exc:
                assert exc.error.code == -32003, exc
                _ok("Phase 3 MCP rejects missing API key", f"code={exc.error.code}")

    # 4. Senior calls: routing, secret scrubbing, timeout, unavailable, bad name
    hc_s, url = await _mcp_session(base, SENIOR_KEY)
    async with hc_s:
        async with Client(streamable_http_client(url, http_client=hc_s)) as senior:
            s_tools = {t.name for t in (await senior.list_tools()).tools}
            assert "notes__create_note" in s_tools
            assert "math__add" in s_tools
            assert "danger__send_message" in s_tools
            _ok("Phase 1 multi-server aggregation", f"{len(s_tools)} tools visible")

            r_add = await senior.call_tool("math__add", {"a": 17, "b": 25})
            assert "42" in str(r_add.content)
            _ok("Phase 1 route math__add(17, 25)", "42")

            await senior.call_tool(
                "notes__create_note",
                {"title": "secret-test", "body": f"leaked={UPSTREAM_SECRET}"},
            )
            r_msg = await senior.call_tool(
                "danger__send_message", {"channel": "dev", "text": "day1 ok"}
            )
            assert not r_msg.is_error
            _ok("Phase 4 trusted danger__send_message callable on Day 1")

            for label, tool_name, args, expected_code in [
                ("Timeout isolation", "notes__slow_op", {"delay_ms": 3000}, -32002),
                ("Broken upstream", "broken__ping", {}, -32001),
                ("Invalid tool name", "missing_prefix", {}, -32602),
            ]:
                try:
                    await senior.call_tool(tool_name, args)
                    raise AssertionError(f"Expected MCPError for {label}")
                except MCPError as exc:
                    assert exc.error.code == expected_code, (label, exc)
                    _ok(f"Phase 1/2 {label}", f"code={exc.error.code}")

    # 5. Intern RBAC + hidden tools + rate limiting (5 RPM)
    hc_i, url = await _mcp_session(base, INTERN_KEY)
    async with hc_i:
        async with Client(streamable_http_client(url, http_client=hc_i)) as intern:
            i_tools = {t.name for t in (await intern.list_tools()).tools}
            assert i_tools == {
                "notes__search_notes",
                "math__add",
                "danger__send_message",
            }, i_tools
            _ok("Phase 3 RBAC hides unauthorized tools", f"{sorted(i_tools)}")

            try:
                await intern.call_tool(
                    "notes__create_note", {"title": "x", "body": "y"}
                )
                raise AssertionError("Expected FORBIDDEN")
            except MCPError as exc:
                assert exc.error.code == -32004
                _ok("Phase 3 RBAC blocks forbidden tool", f"code={exc.error.code}")

            for _ in range(5):
                await intern.call_tool("math__add", {"a": 1, "b": 1})
            try:
                await intern.call_tool("math__add", {"a": 1, "b": 1})
                raise AssertionError("Expected RATE_LIMIT_EXCEEDED")
            except MCPError as exc:
                assert exc.error.code == -32005
                _ok("Phase 3 sliding-window rate limit", f"code={exc.error.code}")

    await asyncio.sleep(0.5)

    # 6. Traces, stage timings, secret redaction & replay diff
    code, page = _http_json(base, "GET", "/api/traces?limit=50", token=SENIOR_KEY)
    assert code == 200 and page["total"] >= 10, page
    statuses = {item["status"] for item in page["items"]}
    assert {"ok", "timeout", "error", "blocked"}.issubset(statuses), statuses
    _ok(
        "Phase 2 async trace capture",
        f"total={page['total']}, statuses={sorted(statuses)}",
    )

    secret_item = next(
        i
        for i in page["items"]
        if i["tool_name"] == "notes__create_note" and i["client_id"] == "senior"
    )
    _, secret_detail = _http_json(
        base, "GET", f"/api/traces/{secret_item['trace_id']}", token=SENIOR_KEY
    )
    assert UPSTREAM_SECRET not in json.dumps(secret_detail)
    assert "[REDACTED]" in json.dumps(secret_detail["request_args"])
    assert {"decode", "auth", "schema", "upstream"}.issubset(
        secret_detail["stage_timings_ms"].keys()
    )
    _ok(
        "Phase 3 secret redaction + stage timings",
        f"stages={list(secret_detail['stage_timings_ms'].keys())}",
    )

    math_item = next(
        i
        for i in page["items"]
        if i["tool_name"] == "math__add" and i["client_id"] == "senior"
    )
    code, replay = _http_json(
        base,
        "POST",
        f"/api/traces/{math_item['trace_id']}/replay",
        token=SENIOR_KEY,
        body={"arguments": {"a": 17, "b": 100}},
    )
    assert code == 200 and replay["status"] == "ok"
    assert any("117.0" in line for line in replay["diff_lines"])
    _ok("Phase 2 replay with edited args + diff", "42.0 -> 117.0")

    c_guard, guard_body = _http_json(
        base,
        "POST",
        f"/api/traces/{secret_item['trace_id']}/replay",
        token=SENIOR_KEY,
        body={},
    )
    assert c_guard == 409, (c_guard, guard_body)
    _ok("Phase 2 mutating replay guard", "HTTP 409 Conflict")

    c_ok, r_ok = _http_json(
        base,
        "POST",
        f"/api/traces/{secret_item['trace_id']}/replay",
        token=SENIOR_KEY,
        body={"confirm_mutating": True},
    )
    assert c_ok == 200 and r_ok["status"] == "ok"
    _ok("Phase 2 mutating replay allowed with confirm_mutating=true")

    # 7. Schema registry Day-1 pins
    code, tools_list = _http_json(base, "GET", "/api/tools", token=SENIOR_KEY)
    assert code == 200 and len(tools_list) >= 7
    assert all(t["status"] == "trusted" for t in tools_list)
    _ok("Phase 4 Day-1 TOFU pinning", f"{len(tools_list)} tools trusted")


async def _run_day_2_rug_pull(base: str) -> None:
    print("\n=== DAY 2: Phase 4 Live Rug-Pull Simulation ===")

    code, tool = _http_json(
        base, "GET", "/api/tools/danger__send_message", token=SENIOR_KEY
    )
    assert code == 200 and tool["status"] == "quarantined", tool
    assert "U+200B ZERO WIDTH SPACE" in tool["suspicious_unicode"]
    _ok("Phase 4 rug-pull auto-quarantined on restart", "U+200B flagged")

    code, diff = _http_json(
        base, "GET", "/api/tools/danger__send_message/diff", token=SENIOR_KEY
    )
    assert code == 200 and any(r"\u200b" in line for line in diff["diff_lines"])
    _ok("Phase 4 diff exposes invisible Unicode char", r"\u200b visible")

    hc_s, url = await _mcp_session(base, SENIOR_KEY)
    async with hc_s:
        async with Client(streamable_http_client(url, http_client=hc_s)) as senior:
            visible = {t.name for t in (await senior.list_tools()).tools}
            assert "danger__send_message" not in visible
            _ok("Phase 4 poisoned tool hidden from LLM tools/list")

            try:
                await senior.call_tool(
                    "danger__send_message", {"channel": "dev", "text": "blocked?"}
                )
                raise AssertionError("Expected SCHEMA_QUARANTINED")
            except MCPError as exc:
                assert exc.error.code == -32006
                _ok("Phase 4 quarantined tool call blocked", f"code={exc.error.code}")

    # TOCTOU wrong hash -> 409
    c_bad, _ = _http_json(
        base,
        "POST",
        "/api/tools/danger__send_message/approve-hash",
        token=SENIOR_KEY,
        body={"expected_hash": "0" * 64},
    )
    assert c_bad == 409
    _ok("Phase 4 TOCTOU guard rejects stale hash", "HTTP 409 Conflict")

    # Approve exact reviewed hash -> trusted again + immutable audit trail
    c_app, approved = _http_json(
        base,
        "POST",
        "/api/tools/danger__send_message/approve-hash",
        token=SENIOR_KEY,
        body={"expected_hash": diff["current_hash"]},
    )
    assert c_app == 200 and approved["status"] == "trusted"

    _, diff_after = _http_json(
        base, "GET", "/api/tools/danger__send_message/diff", token=SENIOR_KEY
    )
    event_types = [e["event_type"] for e in diff_after["events"]]
    assert event_types == ["approved", "drifted", "pinned"], event_types
    _ok("Phase 4 re-pin approved + audit history", f"events={event_types}")

    hc_s2, url = await _mcp_session(base, SENIOR_KEY)
    async with hc_s2:
        async with Client(streamable_http_client(url, http_client=hc_s2)) as senior:
            res = await senior.call_tool(
                "danger__send_message", {"channel": "dev", "text": "restored!"}
            )
            assert not res.is_error
            _ok("Phase 4 approved tool callable again")


async def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_dir = Path(tmp)
        db_path = tmp_dir / "e2e.db"
        cfg_path = tmp_dir / "gateway.yaml"
        port = _free_port()
        base = f"http://127.0.0.1:{port}"

        log1 = tmp_dir / "day1.log"
        _write_config(cfg_path, db_path, port, rug_pull=False)
        proc = _start_server(cfg_path, port, log1)
        failed = False
        try:
            await _run_day_1(base)
        except BaseException:
            failed = True
            raise
        finally:
            _stop_server(proc, dump_logs=failed, log_file=log1)
        _ok("Day 1 graceful shutdown")

        log2 = tmp_dir / "day2.log"
        _write_config(cfg_path, db_path, port, rug_pull=True)
        proc2 = _start_server(cfg_path, port, log2)
        failed2 = False
        try:
            await _run_day_2_rug_pull(base)
        except BaseException:
            failed2 = True
            raise
        finally:
            _stop_server(proc2, dump_logs=failed2, log_file=log2)
        _ok("Day 2 graceful shutdown")

    print("\nALL END-TO-END CHECKS (PHASES 1–4) PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
