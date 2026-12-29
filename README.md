# Smart MCP Gateway, Dynamic Tool Router & Debugger

> **"Kong API Gateway + Postman, built specifically for MCP."**

A local-first Meta-MCP proxy server and real-time React dashboard sitting between any AI client (Cursor, Claude Desktop, Windsurf, VS Code, LangGraph/CrewAI) and multiple upstream MCP servers.

---

## Key Capabilities

- **Multi-Server Proxy & Fault Isolation (`mcp_layer/`):** Connects stdio and Streamable HTTP upstreams with dedicated owner `asyncio.Task` lifecycles, `server__tool` namespacing (128-char validated), cursor pagination, per-call timeouts, and partial degradation (`/health` reports `degraded`, `/ready` stays `200`).
- **Dynamic Tool Router & Eval Harness (`pipeline/router.py`, `evals.py`):** Offline SQLite FTS5 (`bm25()` + Porter stemming) + pluggable local embeddings (`FastEmbed` `bge-small-en-v1.5`) fused with Reciprocal Rank Fusion (RRF). Supports **Meta-Tool mode** (`gateway__discover_tools` / `gateway__invoke_tool`) and filtered `tools/list` via `?routing_query=...` or `X-Tool-Query`.
- **Auth, RBAC, Rate Limiting & Secret Isolation (`pipeline/auth.py`):** SHA-256 hashed API keys with constant-time `hmac.compare_digest`, deny-by-default glob RBAC (explicit `deny` beats `allow`), sliding-window RPM limiter, `env:VAR` secret resolution, and recursive `[REDACTED]` scrubbing.
- **Schema Hasher & Rug-Pull Detection (`pipeline/hasher.py`):** Canonical JSON SHA-256 TOFU pinning, invisible Unicode/bidi detection (`U+200B`, `U+202E`...), fail-closed quarantine (both hidden from LLM `tools/list` and blocked on `tools/call`), TOCTOU `expected_hash` re-approval, and immutable `schema_events` audit trail.
- **Deterministic Security Firewall & Response Guard (`pipeline/policy.py`, `response_guard.py`):** Zero-LLM fast-path guards for SQL (comment-stripped lexer + automatic `sqlglot` AST upgrade), filesystem traversal / sensitive files (`.env`, `.ssh`, `*.pem`), SSRF (`169.254.169.254`, `::1`, `::ffff:127.0.0.1`, decimal/hex IPs), and shell commands; outbound secret/PII redaction + Unicode-normalized indirect prompt-injection warning banners.
- **Durable HITL Approval Gate (`pipeline/hitl.py`, `triage.py`):** Atomic SQL state transitions (`pending -> approved | denied | expired | cancelled`) preventing double-approval races, fail-closed timeout, `asyncio.shield` client-disconnect cancellation, startup crash recovery, HMAC-SHA256 webhooks, and optional risk-triage protocol (`FallbackRiskTriager` / LangGraph-ready).
- **Trace Inspector, 1-Click Replay & Live React Dashboard (`api/`, `dashboard/`):** Non-blocking bounded `asyncio.Queue` batch writer into SQLite WAL, stage-timing waterfalls, editable JSON replay with unified diff + `409` mutating safety guard, WebSocket event bus with slow-client isolation, and a Vite + React 19 + TypeScript UI.

---

## Measured Router Benchmark (60 Tools / 30 Queries, BM25)

| Metric | `top_k=3` | `top_k=5` |
|---|---|---|
| **Recall@k** | **`1.00`** (30/30) | **`1.00`** (30/30) |
| **Precision@k** | **`0.3333`** | **`0.2000`** |
| **MRR** | **`1.00`** | **`1.00`** |
| **Avg / p95 Latency** | **`0.690 ms / 0.938 ms`** | **`0.631 ms / 0.731 ms`** |
| **Avg Prompt Tokens** | **`3,744 → 189`** | **`3,744 → 314`** |
| **Token Savings** | **`94.95%`** | **`91.61%`** |

Reproduce anytime:

```powershell
uv run mcp-gateway eval --strategy bm25 --top-k 5
```

---

## Quickstart (Local Dev)

```powershell
# 1. Verify runtime, SQLite FTS5, config & optional packages
uv run mcp-gateway doctor

# 2. (Recommended for live dashboard WebSocket streaming)
uv add websockets

# 3. Start gateway backend (http://127.0.0.1:8000, Swagger at /docs)
uv run mcp-gateway up

# 4. In another terminal, start the React dashboard (http://localhost:5173)
cd dashboard
npm install
npm run dev
```

### Use As Middleware In Any Software

- **Cursor / Windsurf / VS Code (HTTP):** `uv run mcp-gateway up` → point client at `http://127.0.0.1:8000/mcp`
- **Claude Desktop (`stdio` drop-in):** `uv run mcp-gateway stdio --config config/gateway.yaml`
- **Embedded Python SDK (FastAPI / LangGraph / CrewAI):** `async with SmartMCPGateway.from_config("config/gateway.yaml") as gw:`
- **Full step-by-step guide for all clients & languages:** [docs/INTEGRATION.md](docs/INTEGRATION.md)

### Generate All Client Snippets (HTTP, VS Code, Claude Desktop, Python)

```powershell
uv run mcp-gateway init
```

### Optional Upgrades

```powershell
uv add websockets       # Live WebSocket streaming in uvicorn (/ws/events)
uv add sqlglot          # Full SQL AST parser upgrade in PolicyEngine
uv add fastembed numpy  # Offline ONNX neural embeddings (hybrid RRF routing)
```

---

## Docker Compose

```powershell
docker compose up --build
```

- Gateway API & MCP endpoint: `http://127.0.0.1:8000`
- React Dashboard (Nginx + proxy): `http://127.0.0.1:5173`

---

## Control-Plane REST & WebSocket API

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/`, `/health`, `/ready` | Service index, per-upstream status, readiness probe |
| `POST` | `/mcp` | Single Streamable HTTP MCP endpoint |
| `GET` | `/api/traces`, `/api/traces/{id}` | Filtered/paginated traces & stage waterfall |
| `POST` | `/api/traces/{id}/replay` | Replay with edited JSON args, diff & `409` mutating guard |
| `GET` | `/api/tools`, `/api/tools/{name}/diff` | Schema registry, Unicode warnings & audit events |
| `POST` | `/api/tools/resync` | Re-fetch upstream tool schemas & re-index router |
| `POST` | `/api/tools/search` | RBAC- & quarantine-filtered router playground |
| `POST` | `/api/tools/{name}/approve-hash` | TOCTOU-checked re-pin (`expected_hash`) |
| `GET` | `/api/approvals`, `/api/approvals/{id}` | HITL approval queue & history |
| `POST` | `/api/approvals/{id}/approve`, `/deny` | Atomic race-safe decision endpoints |
| `POST`/`GET` | `/api/evals/run`, `/api/evals/runs` | Run & review router benchmarks |
| `WS` | `/ws/events` | Real-time dashboard stream (`?token=<api_key>` if auth on) |

---

## Verification

```powershell
uv run ruff check .
uv run mypy src
uv run pytest -v
uv run python scripts/test_e2e_all.py
npm --prefix dashboard run build
```
