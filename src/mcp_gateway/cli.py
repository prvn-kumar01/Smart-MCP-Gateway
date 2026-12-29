"""Zero-dependency CLI entrypoint for Smart MCP Gateway (``mcp-gateway``).

Commands:
  mcp-gateway init                  Generate config + client JSON snippets
  mcp-gateway doctor                Verify Python, SQLite FTS5, config & optional deps
  mcp-gateway up                    Start FastAPI HTTP + WebSocket server
  mcp-gateway stdio                 Run gateway over stdio (Claude Desktop / IDEs)
  mcp-gateway eval                  Run the 60-tool / 30-query router benchmark
  mcp-gateway approvals             List pending HITL approvals from a running gateway
  mcp-gateway approve <id>          Approve a pending HITL approval
  mcp-gateway deny <id>             Deny a pending HITL approval
  mcp-gateway diff <tool_name>      Inspect schema drift diff & Unicode warnings
  mcp-gateway approve-hash <t> <h>  Re-pin a drifted tool hash (TOCTOU checked)
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import httpx2
import uvicorn

from mcp_gateway.mcp_layer.stdio_runner import run_stdio_gateway
from mcp_gateway.pipeline.evals import evaluate_router
from mcp_gateway.settings import load_config

_OPTIONAL_PACKAGES = [
    ("websockets", "Real-time dashboard WebSocket streaming"),
    ("sqlglot", "Full SQL AST parsing in PolicyEngine"),
    ("fastembed", "Offline ONNX neural embeddings (bge-small-en-v1.5)"),
    ("numpy", "Vector math acceleration"),
    ("langgraph", "Stateful LLM risk escalation triage"),
    ("opentelemetry", "OpenTelemetry trace export"),
]


def _api_request(
    base_url: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> Any:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with httpx2.Client(timeout=10.0, trust_env=False) as client:
        resp = client.request(
            method, f"{base_url.rstrip('/')}{path}", headers=headers, json=body
        )
        if resp.status_code >= 400:
            raise SystemExit(f"Error HTTP {resp.status_code}: {resp.text}")
        return resp.json()


def _check_sqlite_fts5() -> tuple[bool, str]:
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        conn.close()
        return True, f"SQLite {sqlite3.sqlite_version} (FTS5 enabled)"
    except sqlite3.Error as exc:
        return False, f"SQLite FTS5 unavailable: {exc}"


def _cmd_doctor(args: argparse.Namespace) -> int:
    print("=== Smart MCP Gateway Doctor ===")
    py_ok = sys.version_info >= (3, 11)
    print(f"[{'OK' if py_ok else 'FAIL'}] Python {sys.version.split()[0]}")

    fts_ok, fts_msg = _check_sqlite_fts5()
    print(f"[{'OK' if fts_ok else 'FAIL'}] {fts_msg}")

    cfg_path = Path(args.config)
    cfg_ok = False
    if cfg_path.exists():
        try:
            cfg = load_config(cfg_path)
            cfg_ok = True
            print(
                f"[OK] Config {cfg_path} valid "
                f"(upstreams={len(cfg.upstreams)}, auth={cfg.auth.enabled}, "
                f"routing={cfg.routing.mode}/{cfg.routing.strategy})"
            )
        except Exception as exc:
            print(f"[FAIL] Config {cfg_path} invalid: {exc}")
    else:
        print(f"[WARN] Config {cfg_path} not found (run 'mcp-gateway init').")

    dist_exists = Path("dashboard/dist/index.html").exists()
    build_msg = (
        "present" if dist_exists else "not built (dev: cd dashboard && npm run dev)"
    )
    print(
        f"[{'OK' if dist_exists else 'INFO'}] Dashboard production build: {build_msg}"
    )

    print("\nOptional integrations:")
    for pkg, purpose in _OPTIONAL_PACKAGES:
        present = importlib.util.find_spec(pkg) is not None
        tag = "OK" if present else "OPT"
        print(f"  [{tag}] {pkg:<14} - {purpose}")

    return 0 if (py_ok and fts_ok and (cfg_ok or not cfg_path.exists())) else 1


def build_client_snippets(
    url: str,
    config_path: str = "config/gateway.yaml",
) -> dict[str, Any]:
    """Generate drop-in MCP client JSON configs for HTTP and stdio hosts."""
    abs_config = str(Path(config_path).resolve())
    return {
        "http_cursor_windsurf": {
            "mcpServers": {
                "smart-mcp-gateway": {
                    "url": f"{url.rstrip('/')}/mcp",
                }
            }
        },
        "vscode_mcp_json": {
            "servers": {
                "smart-mcp-gateway": {
                    "type": "http",
                    "url": f"{url.rstrip('/')}/mcp",
                }
            }
        },
        "claude_desktop_stdio": {
            "mcpServers": {
                "smart-mcp-gateway": {
                    "command": sys.executable,
                    "args": ["-m", "mcp_gateway", "stdio", "--config", abs_config],
                }
            }
        },
    }


def _cmd_init(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config)
    if not cfg_path.exists():
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            "host: 127.0.0.1\n"
            "port: 8000\n"
            "db_path: data/gateway.db\n\n"
            "routing:\n"
            "  mode: meta_tools\n"
            "  strategy: bm25\n"
            "  default_top_k: 5\n\n"
            "upstreams:\n"
            "  - name: notes\n"
            "    transport: stdio\n"
            "    command: '${PYTHON}'\n"
            "    args: ['mock_servers/notes_server.py']\n",
            encoding="utf-8",
        )
        print(f"Created starter config at {cfg_path}")
    else:
        print(f"Config already exists at {cfg_path} (leaving untouched).")

    snippets = build_client_snippets(args.url, str(cfg_path))
    print("\n1) Cursor / Windsurf (Streamable HTTP):")
    print(json.dumps(snippets["http_cursor_windsurf"], indent=2))
    print("\n2) VS Code (.vscode/mcp.json):")
    print(json.dumps(snippets["vscode_mcp_json"], indent=2))
    print("\n3) Claude Desktop (stdio drop-in):")
    print(json.dumps(snippets["claude_desktop_stdio"], indent=2))
    print("\n4) Python / LangGraph / FastAPI embedded middleware:")
    print(
        "  async with SmartMCPGateway.from_config("
        f"{str(cfg_path)!r}) as gw:\n"
        "      result = await gw.call_tool('notes__search_notes', {'query': 'hi'})"
    )
    print("\nSee docs/INTEGRATION.md for full setup steps.")
    print("\nNext steps:")
    print("  1. uv run mcp-gateway doctor")
    print("  2. uv run mcp-gateway up     (for HTTP / React dashboard)")
    print("  3. uv run mcp-gateway stdio  (for stdio-only hosts)")
    return 0


def _cmd_stdio(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    asyncio.run(run_stdio_gateway(cfg, log_file=args.log_file))
    return 0


def _cmd_up(args: argparse.Namespace) -> int:
    os.environ["GATEWAY_CONFIG"] = args.config
    uvicorn.run(
        "mcp_gateway.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    report = asyncio.run(evaluate_router(strategy=args.strategy, top_k=args.top_k))
    print(f"Strategy        : {report.strategy} (top_k={report.k})")
    print(
        f"Catalog / Cases : {report.catalog_size} tools / "
        f"{report.query_count} queries"
    )
    print(f"Recall@{report.k}        : {report.recall_at_k:.4f}")
    print(f"Precision@{report.k}     : {report.precision_at_k:.4f}")
    print(f"MRR             : {report.mrr:.4f}")
    print(
        f"Latency avg/p95 : {report.avg_latency_ms:.3f}ms / "
        f"{report.p95_latency_ms:.3f}ms"
    )
    print(
        f"Tokens/turn     : {report.avg_full_tokens} -> {report.avg_routed_tokens} "
        f"({report.token_savings_pct:.2f}% saved)"
    )
    if report.failures:
        print(f"\nFailures ({len(report.failures)}):")
        for fail in report.failures:
            print(f"  - {fail.query!r}: expected={fail.expected} got={fail.predicted}")
    return 0


def _cmd_approvals(args: argparse.Namespace) -> int:
    rows = _api_request(
        args.url, "GET", "/api/approvals?status=pending", token=args.token
    )
    if not rows:
        print("No pending approvals.")
        return 0
    for ap in rows:
        print(
            f"{ap['id']} | {ap['risk_level']:<8} | {ap['tool_name']} | "
            f"rule={ap['rule_id']} | {ap['reason']}"
        )
    return 0


def _cmd_decide(args: argparse.Namespace, *, approve: bool) -> int:
    verb = "approve" if approve else "deny"
    res = _api_request(
        args.url,
        "POST",
        f"/api/approvals/{args.approval_id}/{verb}",
        token=args.token,
        body={"note": args.note},
    )
    print(f"Approval {res['id']} -> {res['status']} (by {res['decided_by']})")
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    diff = _api_request(
        args.url, "GET", f"/api/tools/{args.tool_name}/diff", token=args.token
    )
    print(f"Tool    : {diff['tool_name']} ({diff['status']})")
    print(f"Pinned  : {diff['pinned_hash']}")
    print(f"Current : {diff['current_hash']}")
    if diff["suspicious_unicode"]:
        print(f"UNICODE : {', '.join(diff['suspicious_unicode'])}")
    if diff["diff_lines"]:
        print("\n".join(diff["diff_lines"]))
    else:
        print("No schema drift.")
    return 0


def _cmd_approve_hash(args: argparse.Namespace) -> int:
    res = _api_request(
        args.url,
        "POST",
        f"/api/tools/{args.tool_name}/approve-hash",
        token=args.token,
        body={"expected_hash": args.expected_hash},
    )
    print(
        f"Re-pinned {res['tool_name']} -> {res['status']} "
        f"({res['pinned_hash'][:12]})"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp-gateway",
        description="Smart MCP Gateway, Dynamic Tool Router & Debugger CLI",
    )
    parser.add_argument(
        "--url",
        default=os.getenv("GATEWAY_URL", "http://127.0.0.1:8000"),
        help="Running gateway base URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--token",
        default=os.getenv("GATEWAY_API_KEY"),
        help="Optional Bearer API key (or GATEWAY_API_KEY env var)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create starter config & print client JSON")
    p_init.add_argument("--config", default="config/gateway.yaml")

    p_doc = sub.add_parser("doctor", help="Check runtime, SQLite FTS5 & config")
    p_doc.add_argument("--config", default="config/gateway.yaml")

    p_up = sub.add_parser("up", help="Start HTTP + WebSocket gateway server")
    p_up.add_argument("--config", default="config/gateway.yaml")
    p_up.add_argument("--host", default="127.0.0.1")
    p_up.add_argument("--port", type=int, default=8000)
    p_up.add_argument("--reload", action="store_true")

    p_stdio = sub.add_parser(
        "stdio",
        help="Run gateway over stdin/stdout (Claude Desktop / stdio MCP clients)",
    )
    p_stdio.add_argument("--config", default="config/gateway.yaml")
    p_stdio.add_argument("--log-file", default=None)

    p_eval = sub.add_parser("eval", help="Benchmark the dynamic tool router")
    p_eval.add_argument(
        "--strategy", choices=["bm25", "vector", "hybrid"], default="bm25"
    )
    p_eval.add_argument("--top-k", type=int, default=5)

    sub.add_parser("approvals", help="List pending HITL approval requests")

    p_app = sub.add_parser("approve", help="Approve a pending HITL request")
    p_app.add_argument("approval_id")
    p_app.add_argument("--note", default="")

    p_deny = sub.add_parser("deny", help="Deny a pending HITL request")
    p_deny.add_argument("approval_id")
    p_deny.add_argument("--note", default="")

    p_diff = sub.add_parser("diff", help="Inspect schema drift diff for a tool")
    p_diff.add_argument("tool_name")

    p_ah = sub.add_parser("approve-hash", help="Re-pin a tool's reviewed SHA-256 hash")
    p_ah.add_argument("tool_name")
    p_ah.add_argument("expected_hash")

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command

    if cmd == "init":
        raise SystemExit(_cmd_init(args))
    if cmd == "doctor":
        raise SystemExit(_cmd_doctor(args))
    if cmd == "up":
        raise SystemExit(_cmd_up(args))
    if cmd == "stdio":
        raise SystemExit(_cmd_stdio(args))
    if cmd == "eval":
        raise SystemExit(_cmd_eval(args))
    if cmd == "approvals":
        raise SystemExit(_cmd_approvals(args))
    if cmd == "approve":
        raise SystemExit(_cmd_decide(args, approve=True))
    if cmd == "deny":
        raise SystemExit(_cmd_decide(args, approve=False))
    if cmd == "diff":
        raise SystemExit(_cmd_diff(args))
    if cmd == "approve-hash":
        raise SystemExit(_cmd_approve_hash(args))
    parser.error(f"Unknown command: {cmd}")
