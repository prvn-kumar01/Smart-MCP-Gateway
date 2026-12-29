# Integrating Smart MCP Gateway as Middleware

Smart MCP Gateway sits between **any AI client or application** and **all your upstream MCP servers** (GitHub, Postgres, Slack, Notion, Filesystem, custom servers), giving every caller unified routing, auth/RBAC, rug-pull detection, policy firewalling, HITL approvals, secret redaction, tracing, and replay.

Pick the integration mode that matches your software:

| Mode | Best For | Transport |
|---|---|---|
| **A. HTTP Gateway Server** | Cursor, Windsurf, VS Code, multi-user teams, Docker, Node.js/Go/Java apps | Streamable HTTP (`POST /mcp`) |
| **B. `stdio` Drop-In Proxy** | Claude Desktop & any stdio-only MCP host | `stdin`/`stdout` (`mcp-gateway stdio`) |
| **C. Embedded Python SDK** | FastAPI, LangGraph, CrewAI, PydanticAI, Python scripts (no extra server!) | In-process (`SmartMCPGateway`) |

---

## Step 0: Configure Upstreams Once

Edit `config/gateway.yaml` (or generate one with `uv run mcp-gateway init`):

```yaml
host: 127.0.0.1
port: 8000
db_path: data/gateway.db

routing:
  mode: meta_tools        # Recommended for IDEs (cuts prompt tokens 80–95%!)
  strategy: bm25          # Use 'hybrid' after installing fastembed + numpy
  default_top_k: 5

upstreams:
  - name: notes
    transport: stdio
    command: "${PYTHON}"
    args: ["mock_servers/notes_server.py"]

  # Example remote Streamable HTTP MCP server:
  # - name: github
  #   transport: http
  #   url: "https://your-mcp-server.example/mcp"
  #   call_timeout_seconds: 15
```

Validate everything before connecting clients:

```powershell
uv run mcp-gateway doctor
```

---

## 1. Cursor / Windsurf (Streamable HTTP)

1. Start the gateway:
   ```powershell
   uv run mcp-gateway up --config config/gateway.yaml
   ```
2. Add to your Cursor/Windsurf MCP config (`~/.cursor/mcp.json` or `.cursor/mcp.json`):
   ```json
   {
     "mcpServers": {
       "smart-mcp-gateway": {
         "url": "http://127.0.0.1:8000/mcp"
       }
     }
   }
   ```
3. If `auth.enabled: true`, include your client API key header:
   ```json
   {
     "mcpServers": {
       "smart-mcp-gateway": {
         "url": "http://127.0.0.1:8000/mcp",
         "headers": {
           "Authorization": "Bearer YOUR_CLIENT_API_KEY"
         }
       }
     }
   }
   ```

---

## 2. VS Code (`.vscode/mcp.json`)

With `uv run mcp-gateway up` running, create `.vscode/mcp.json` in your workspace:

```json
{
  "servers": {
    "smart-mcp-gateway": {
      "type": "http",
      "url": "http://127.0.0.1:8000/mcp"
    }
  }
}
```

---

## 3. Claude Desktop (`stdio` Drop-In Mode)

Claude Desktop launches MCP servers as local subprocesses over `stdio`. No background HTTP server is required!

Print the exact ready-to-paste config using your machine's Python & absolute config path:

```powershell
uv run mcp-gateway init --config config/gateway.yaml
```

Add the printed `claude_desktop_stdio` block to:
- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`

Example:

```json
{
  "mcpServers": {
    "smart-mcp-gateway": {
      "command": "C:\\path\\to\\.venv\\Scripts\\python.exe",
      "args": [
        "-m",
        "mcp_gateway",
        "stdio",
        "--config",
        "C:\\path\\to\\config\\gateway.yaml",
        "--log-file",
        "C:\\path\\to\\data\\stdio.log"
      ],
      "env": {
        "GATEWAY_CLIENT_KEY": "optional-if-auth-enabled"
      }
    }
  }
}
```

> **Note:** In `stdio` mode, `stdout` carries the JSON-RPC wire protocol. Logs are automatically written to `stderr` (or `--log-file`) so framing is never corrupted.

---

## 4. Python Apps / LangGraph / CrewAI (Remote HTTP Middleware)

Keep `uv run mcp-gateway up` running and connect from any Python app using the official MCP client:

```python
import asyncio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


async def main() -> None:
    headers = {"Authorization": "Bearer YOUR_CLIENT_API_KEY"}  # omit if auth=false
    async with httpx2.AsyncClient(headers=headers, timeout=30.0) as hc:
        async with Client(
            streamable_http_client("http://127.0.0.1:8000/mcp", http_client=hc)
        ) as mcp:
            # In meta_tools mode, discover first to save tokens:
            discovered = await mcp.call_tool(
                "gateway__discover_tools",
                {"query": "create a note", "top_k": 3},
            )
            print(discovered.content)

            # Then invoke through the full firewall/HITL/trace pipeline:
            res = await mcp.call_tool(
                "gateway__invoke_tool",
                {"tool_name": "notes__create_note", "arguments": {"title": "a", "body": "b"}},
            )
            print(res.content)


asyncio.run(main())
```

---

## 5. Python Apps (Embedded In-Process Middleware — No Separate Server!)

Import `SmartMCPGateway` directly inside your FastAPI service, agent loop, or CLI:

```python
import asyncio
from mcp_gateway import SmartMCPGateway


async def main() -> None:
    async with SmartMCPGateway.from_config("config/gateway.yaml") as gw:
        # 1. Discover top relevant tools (RBAC + quarantine filtered)
        search = await gw.discover("add numbers", top_k=3)
        print("Matched:", [h.tool_name for h in search.hits])

        # 2. Execute through auth -> hash -> policy -> HITL -> upstream -> guard -> trace
        res = await gw.call_tool("math__add", {"a": 19, "b": 23})
        print("Result:", res.content)


asyncio.run(main())
```

Pass `api_key="..."` to `list_tools()`, `discover()`, and `call_tool()` when `auth.enabled: true`.

---

## 6. Mounting Inside an Existing FastAPI Application

Expose the full gateway under your existing backend service:

```python
from fastapi import FastAPI
from mcp_gateway.main import create_app
from mcp_gateway.settings import load_config

parent = FastAPI(title="My App")
gateway_app = create_app(load_config("config/gateway.yaml"))

parent.mount("/gateway", gateway_app)
```

> **Note:** Mount-level lifespan propagation in FastAPI/Starlette requires either running the gateway as its own sidecar container (recommended — see `docker-compose.yml`) or composing `lifespan` contexts explicitly.

---

## 7. Node.js / TypeScript / Go / Any Other Language

Any language that speaks HTTP can call `POST http://127.0.0.1:8000/mcp` (JSON-RPC 2.0) and the REST control-plane API (`/api/traces`, `/api/tools`, `/api/approvals`, `/api/evals`):

```bash
curl -X POST http://127.0.0.1:8000/api/tools/search \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer YOUR_CLIENT_API_KEY" \
  -d '{"query": "create a note", "top_k": 5}'
```

---

## 8. Production Middleware Checklist

1. **Enable Auth & RBAC:** Copy `config/gateway.auth.example.yaml`, store **only SHA-256 hashes** (`api_key_sha256`) or `api_key_env` references — never plaintext keys.
2. **Isolate Upstream Secrets:** Use `env:MY_SECRET_VAR` inside upstream `env:` blocks; clients never see upstream tokens and trace logs scrub them as `[REDACTED]`.
3. **Add Declarative Rules:** Point `security.policy_file` at a copy of `config/policies.example.yaml` and set `security.allowed_roots` for filesystem tools.
4. **Install Recommended Upgrades:**
   ```powershell
   uv add websockets       # Live dashboard WebSocket stream (/ws/events)
   uv add sqlglot          # Full SQL AST parser inside PolicyEngine
   uv add fastembed numpy  # Offline neural embeddings for hybrid RRF routing
   ```
5. **Turn On Observability:** Set `OTEL_ENABLED=1` and attach an OTLP exporter to send spans to Jaeger, Tempo, Langfuse, or LangSmith.
6. **Deploy With Docker Compose:** Run `docker compose up --build` (non-root container + persistent SQLite volume + Nginx WebSocket proxy).
