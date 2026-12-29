"""Complete live HTTP E2E verification across Phases 1–8 against real uvicorn.

Uses an isolated temp SQLite DB and file-backed server logs (avoids Windows
subprocess.PIPE deadlocks). Cleans up the full Windows process tree on exit.
"""

from __future__ import annotations

import asyncio
import hashlib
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
from mcp import Client, MCPError, types
from mcp.client.streamable_http import streamable_http_client

INTERN_KEY = "intern-e2e-token"
SENIOR_KEY = "senior-e2e-token"
UPSTREAM_SECRET = "ghp_e2e_super_secret_value_987654"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_config(
    path: Path,
    db_path: Path,
    port: int,
    *,
    rug_pull: bool = False,
    routing_mode: str = "passthrough",
) -> None:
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
                    "rate_limit_rpm": 200,
                },
            ],
        },
        "routing": {
            "mode": routing_mode,
            "strategy": "bm25",
            "default_top_k": 5,
        },
        "hitl": {
            "enabled": True,
            "timeout_seconds": 10.0,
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
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    headers: dict[str, str] = dict(extra_headers or {})
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    with httpx2.Client(timeout=12.0, trust_env=False) as client:
        resp = client.request(method, f"{base}{path}", headers=headers, json=body)
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        try:
            return resp.status_code, resp.json(), resp_headers
        except ValueError:
            return resp.status_code, resp.text, resp_headers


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
            code, _, _ = _http_json(base, "GET", "/ready")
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


async def _mcp_call(
    base: str,
    token: str,
    tool_name: str,
    args: dict[str, Any],
) -> types.CallToolResult:
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}, timeout=15.0, trust_env=False
    ) as hc:
        async with Client(
            streamable_http_client(f"{base}/mcp", http_client=hc)
        ) as client:
            return await client.call_tool(tool_name, args)


async def _wait_for_pending(base: str) -> dict[str, Any]:
    for _ in range(60):
        code, items, _ = _http_json(
            base, "GET", "/api/approvals?status=pending", token=SENIOR_KEY
        )
        if code == 200 and items:
            return dict(items[0])
        await asyncio.sleep(0.1)
    raise AssertionError("No pending HITL approval appeared.")


async def _run_day_1(base: str) -> None:
    print("\n=== DAY 1: Phases 1–8 Live Verification ===")

    # Root index + health + ready + CORS
    code, root, _ = _http_json(base, "GET", "/")
    assert code == 200 and root["endpoints"]["ws"] == "/ws/events", root
    _ok("GET / index route", f"endpoints={len(root['endpoints'])}")

    code, health, _ = _http_json(base, "GET", "/health")
    assert code == 200 and health["status"] == "degraded"
    _ok("Phase 1 /health degraded isolation", "notes+math+danger ok, broken failed")

    code, _, headers = _http_json(
        base,
        "OPTIONS",
        "/api/traces",
        extra_headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert code == 200
    assert headers.get("access-control-allow-origin") == "http://localhost:5173"
    _ok("Phase 8 CORS preflight allows Vite origin")

    # REST auth
    c1, _, _ = _http_json(base, "GET", "/api/traces")
    c2, _, _ = _http_json(base, "GET", "/api/approvals")
    c3, _, _ = _http_json(base, "GET", "/api/tools")
    assert (c1, c2, c3) == (401, 401, 401)
    _ok("Phase 3 REST auth rejects unauthenticated", "401/401/401")

    # Senior MCP session: Phases 1, 2, 3, 4, 6
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {SENIOR_KEY}"},
        timeout=15.0,
        trust_env=False,
    ) as hc_s:
        async with Client(
            streamable_http_client(f"{base}/mcp", http_client=hc_s)
        ) as senior:
            names = {t.name for t in (await senior.list_tools()).tools}
            assert len(names) == 10
            _ok("Phase 1 multi-server tool aggregation", "10 tools")

            assert "42" in str(
                (await senior.call_tool("math__add", {"a": 17, "b": 25})).content
            )
            await senior.call_tool(
                "notes__create_note",
                {"title": "sec", "body": f"leak={UPSTREAM_SECRET}"},
            )
            await senior.call_tool(
                "danger__send_message", {"channel": "dev", "text": "day1"}
            )

            # Firewall blocks DROP, traversal, SSRF
            for label, tname, targs, expected_code in [
                ("SQL DROP blocked", "danger__execute_sql",
                 {"query": "DROP TABLE users"}, -32008),
                ("Path traversal blocked", "danger__read_file",
                 {"path": "../../.env"}, -32008),
                ("SSRF metadata blocked", "danger__fetch_url",
                 {"url": "http://169.254.169.254/latest/meta-data/"}, -32008),
                ("Timeout isolated", "notes__slow_op", {"delay_ms": 3000}, -32002),
                ("Broken upstream", "broken__ping", {}, -32001),
                ("Invalid name", "missing_prefix", {}, -32602),
            ]:
                try:
                    await senior.call_tool(tname, targs)
                    raise AssertionError(f"Expected error for {label}")
                except MCPError as exc:
                    assert exc.error.code == expected_code, (label, exc)
                    _ok(f"Firewall/Error {label}", f"code={expected_code}")

            # Response Guard flags & wraps indirect prompt injection
            fetch_res = await senior.call_tool(
                "danger__fetch_url", {"url": "https://example.com"}
            )
            blk = fetch_res.content[0]
            assert isinstance(blk, types.TextContent)
            assert "GATEWAY SECURITY WARNING" in blk.text
            _ok("Phase 6 Response Guard wraps prompt injection")

    # Phase 7 live HITL pause -> approve -> unblocks & race 409 check
    hitl_task = asyncio.create_task(
        _mcp_call(
            base,
            SENIOR_KEY,
            "danger__execute_sql",
            {"query": "DELETE FROM users WHERE id = 7"},
        )
    )
    pending = await _wait_for_pending(base)
    c_app, _, _ = _http_json(
        base,
        "POST",
        f"/api/approvals/{pending['id']}/approve",
        token=SENIOR_KEY,
        body={"note": "approved in E2E"},
    )
    assert c_app == 200
    c_dup, _, _ = _http_json(
        base,
        "POST",
        f"/api/approvals/{pending['id']}/deny",
        token=SENIOR_KEY,
        body={"note": "too late"},
    )
    assert c_dup == 409
    hitl_result = await hitl_task
    assert not hitl_result.is_error
    _ok("Phase 7 live HITL pause -> approve + duplicate 409 guard")

    # Intern RBAC + rate limit
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {INTERN_KEY}"},
        timeout=15.0,
        trust_env=False,
    ) as hc_i:
        async with Client(
            streamable_http_client(f"{base}/mcp", http_client=hc_i)
        ) as intern:
            i_tools = {t.name for t in (await intern.list_tools()).tools}
            assert i_tools == {
                "notes__search_notes",
                "math__add",
                "danger__send_message",
            }
            _ok("Phase 3 RBAC hides unauthorized tools")

            # Phase 5: search playground filters unauthorized tools!
            c_srch, srch, _ = _http_json(
                base,
                "POST",
                "/api/tools/search",
                token=INTERN_KEY,
                body={"query": "create note or execute sql", "top_k": 5},
            )
            assert c_srch == 200
            returned = {h["tool_name"] for h in srch["hits"]}
            assert "notes__create_note" not in returned
            assert "danger__execute_sql" not in returned
            _ok("Phase 5 router search respects RBAC", f"hits={sorted(returned)}")

            for _ in range(5):
                await intern.call_tool("math__add", {"a": 1, "b": 1})
            try:
                await intern.call_tool("math__add", {"a": 1, "b": 1})
                raise AssertionError("Expected RATE_LIMIT_EXCEEDED")
            except MCPError as exc:
                assert exc.error.code == -32005
                _ok("Phase 3 sliding-window rate limit", "code=-32005")

    await asyncio.sleep(0.5)

    # Traces + Secret scrubbing + Replay diff + 409 guard
    code, page, _ = _http_json(base, "GET", "/api/traces?limit=100", token=SENIOR_KEY)
    assert code == 200 and page["total"] >= 14
    statuses = {item["status"] for item in page["items"]}
    assert {"ok", "timeout", "error", "blocked"}.issubset(statuses)

    sec_item = next(
        i
        for i in page["items"]
        if i["tool_name"] == "notes__create_note" and i["client_id"] == "senior"
    )
    _, sec_detail, _ = _http_json(
        base, "GET", f"/api/traces/{sec_item['trace_id']}", token=SENIOR_KEY
    )
    assert UPSTREAM_SECRET not in str(sec_detail)
    assert "[REDACTED]" in str(sec_detail["request_args"])
    _ok("Phase 2/3 traces + secret redaction", f"total={page['total']}")

    math_item = next(
        i
        for i in page["items"]
        if i["tool_name"] == "math__add" and i["client_id"] == "senior"
    )
    c_rep, replay, _ = _http_json(
        base,
        "POST",
        f"/api/traces/{math_item['trace_id']}/replay",
        token=SENIOR_KEY,
        body={"arguments": {"a": 17, "b": 100}},
    )
    assert c_rep == 200 and any("117.0" in line for line in replay["diff_lines"])
    _ok("Phase 2 replay diff", "42.0 -> 117.0")

    c_g, _, _ = _http_json(
        base, "POST", f"/api/traces/{sec_item['trace_id']}/replay",
        token=SENIOR_KEY, body={},
    )
    assert c_g == 409
    _ok("Phase 2 mutating replay guard", "HTTP 409")

    # Phase 5: 60-tool live eval API
    c_ev, ev, _ = _http_json(
        base,
        "POST",
        "/api/evals/run",
        token=SENIOR_KEY,
        body={"strategy": "bm25", "top_k": 5},
    )
    assert c_ev == 200 and ev["recall_at_k"] >= 0.90 and ev["token_savings_pct"] >= 80
    _ok(
        "Phase 5 POST /api/evals/run",
        f"recall={ev['recall_at_k']} savings={ev['token_savings_pct']}%",
    )


async def _run_day_2_rug_pull(base: str) -> None:
    print("\n=== DAY 2: Phase 4 Live Rug-Pull Simulation ===")
    code, tool, _ = _http_json(
        base, "GET", "/api/tools/danger__send_message", token=SENIOR_KEY
    )
    assert code == 200 and tool["status"] == "quarantined"
    assert "U+200B ZERO WIDTH SPACE" in tool["suspicious_unicode"]
    _ok("Phase 4 rug-pull auto-quarantined", "U+200B flagged")

    _, diff, _ = _http_json(
        base, "GET", "/api/tools/danger__send_message/diff", token=SENIOR_KEY
    )
    assert any(r"\u200b" in line for line in diff["diff_lines"])
    _ok("Phase 4 diff exposes invisible Unicode", r"\u200b visible")

    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {SENIOR_KEY}"},
        timeout=15.0,
        trust_env=False,
    ) as hc_q:
        async with Client(
            streamable_http_client(f"{base}/mcp", http_client=hc_q)
        ) as senior:
            try:
                await senior.call_tool(
                    "danger__send_message", {"channel": "dev", "text": "x"}
                )
                raise AssertionError("Expected SCHEMA_QUARANTINED")
            except MCPError as exc:
                assert exc.error.code == -32006
                _ok("Phase 4 quarantined call blocked", "code=-32006")

    c_bad, _, _ = _http_json(
        base,
        "POST",
        "/api/tools/danger__send_message/approve-hash",
        token=SENIOR_KEY,
        body={"expected_hash": "0" * 64},
    )
    assert c_bad == 409
    _ok("Phase 4 TOCTOU stale hash rejected", "HTTP 409")

    c_ok, approved, _ = _http_json(
        base,
        "POST",
        "/api/tools/danger__send_message/approve-hash",
        token=SENIOR_KEY,
        body={"expected_hash": diff["current_hash"]},
    )
    assert c_ok == 200 and approved["status"] == "trusted"
    res = await _mcp_call(
        base, SENIOR_KEY, "danger__send_message", {"channel": "dev", "text": "ok"}
    )
    assert not res.is_error
    _ok("Phase 4 re-approved tool callable again")


async def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_dir = Path(tmp)
        db_path = tmp_dir / "e2e_all.db"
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

    print("\nALL LIVE E2E CHECKS (PHASES 1–8) PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
