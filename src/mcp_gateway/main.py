"""FastAPI entrypoint mounting the Smart MCP Gateway and REST control plane."""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from mcp_gateway.api.approvals import router as approvals_router
from mcp_gateway.api.evals import router as evals_router
from mcp_gateway.api.tools import router as tools_router
from mcp_gateway.api.traces import router as traces_router
from mcp_gateway.api.ws import EventHub
from mcp_gateway.api.ws import router as ws_router
from mcp_gateway.mcp_layer.server import create_gateway_server
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.auth import AuthManager, SecretScrubber
from mcp_gateway.pipeline.hasher import SchemaGuard
from mcp_gateway.pipeline.hitl import ApprovalManager
from mcp_gateway.pipeline.policy import PolicyEngine, load_policy_rules
from mcp_gateway.pipeline.response_guard import ResponseGuard
from mcp_gateway.pipeline.router import (
    EmbeddingProvider,
    FastEmbedProvider,
    ToolRouter,
)
from mcp_gateway.pipeline.runner import CallPipeline
from mcp_gateway.settings import GatewayConfig, load_config
from mcp_gateway.storage.approvals_repo import ApprovalsRepository
from mcp_gateway.storage.db import Database
from mcp_gateway.storage.registry_repo import SchemaRegistryRepository
from mcp_gateway.storage.router_repo import RouterRepository
from mcp_gateway.storage.traces_repo import TracesRepository

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


def _overall_status(snapshot: dict[str, dict[str, object]]) -> str:
    if not snapshot:
        return "ok"
    connected = sum(1 for item in snapshot.values() if item["status"] == "connected")
    if connected == len(snapshot):
        return "ok"
    if connected > 0:
        return "degraded"
    return "down"


def _maybe_create_embedder(config: GatewayConfig) -> EmbeddingProvider | None:
    if config.routing.strategy not in {"vector", "hybrid"}:
        return None
    if importlib.util.find_spec("fastembed") is None:
        logger.warning(
            "Routing strategy %r configured, but 'fastembed' is not installed; "
            "using SQLite FTS5 BM25 fallback.",
            config.routing.strategy,
        )
        return None
    return FastEmbedProvider(model_name=config.routing.embedding_model)


def create_app(config: GatewayConfig | None = None) -> FastAPI:
    """Create and wire FastAPI control plane + MCP Streamable HTTP sub-app."""
    if config is None:
        cfg_path = os.getenv("GATEWAY_CONFIG", "config/gateway.yaml")
        config = load_config(cfg_path)

    db = Database(config.db_path)
    traces = TracesRepository(db)
    registry = SchemaRegistryRepository(db)
    router_repo = RouterRepository(db)
    approvals_repo = ApprovalsRepository(db)
    events = EventHub()
    webhook_secret = (
        os.getenv(config.hitl.webhook_secret_env)
        if config.hitl.webhook_secret_env
        else None
    )
    hitl = ApprovalManager(
        approvals_repo,
        enabled=config.hitl.enabled,
        timeout_seconds=config.hitl.timeout_seconds,
        webhook_url=config.hitl.webhook_url,
        webhook_secret=webhook_secret,
        event_callback=events.broadcast,
    )
    embedder = _maybe_create_embedder(config)
    tool_router = ToolRouter(
        router_repo,
        default_strategy=config.routing.strategy,
        default_top_k=config.routing.default_top_k,
        embedder=embedder,
    )
    schema_guard = SchemaGuard(registry)
    auth = AuthManager(config.auth)
    sec = config.security
    rules = load_policy_rules(sec.policy_file) if sec.policy_file else []
    policy_engine = PolicyEngine(
        enabled=sec.enabled,
        rules=rules,
        sql_guard=sec.sql_guard,
        filesystem_guard=sec.filesystem_guard,
        ssrf_guard=sec.ssrf_guard,
        shell_guard=sec.shell_guard,
        allowed_roots=sec.allowed_roots,
    )
    response_guard = ResponseGuard(
        enabled=sec.enabled,
        redact_secrets=sec.redact_secrets,
        redact_pii=sec.redact_pii,
        detect_prompt_injection=sec.detect_prompt_injection,
        wrap_untrusted_on_flag=sec.wrap_untrusted_on_flag,
    )
    upstreams = UpstreamManager(config.upstreams)
    scrubber = SecretScrubber(upstreams.resolved_secrets)
    pipeline = CallPipeline(
        upstreams,
        traces,
        auth=auth,
        scrubber=scrubber,
        schema_guard=schema_guard,
        policy_engine=policy_engine,
        response_guard=response_guard,
        hitl=hitl,
        event_callback=events.broadcast,
    )
    mcp_server = create_gateway_server(
        upstreams,
        pipeline,
        auth=auth,
        schema_guard=schema_guard,
        router=tool_router,
        routing_mode=config.routing.mode,
        pinned_tools=config.routing.pinned_tools,
    )

    # IMPORTANT: build the ASGI sub-app before lifespan starts so
    # mcp_server.session_manager is initialized.
    mcp_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        host=config.host,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "Starting Smart MCP Gateway (auth=%s, routing=%s/%s)...",
            auth.enabled,
            config.routing.mode,
            config.routing.strategy,
        )
        await db.connect()
        await hitl.expire_orphaned_pending()
        traces.start()
        try:
            async with mcp_server.session_manager.run():
                await upstreams.start()
                live_tools = upstreams.list_namespaced_tools()
                summary = await schema_guard.sync_tools(live_tools)
                await tool_router.index_tools(live_tools)
                logger.info(
                    "Startup sync: pinned=%d unchanged=%d quarantined=%d indexed=%d",
                    summary.pinned,
                    summary.unchanged,
                    summary.quarantined,
                    len(live_tools),
                )
                try:
                    yield
                finally:
                    # Shut down in EXACT reverse order so every in-flight trace flushes.
                    logger.info("Shutting down Smart MCP Gateway...")
                    await upstreams.stop()
        finally:
            await traces.stop()
            await db.close()

    app = FastAPI(
        title="Smart MCP Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Tool-Query"],
    )
    app.state.db = db
    app.state.traces = traces
    app.state.registry = registry
    app.state.router_repo = router_repo
    app.state.router = tool_router
    app.state.embedder = embedder
    app.state.schema_guard = schema_guard
    app.state.policy_engine = policy_engine
    app.state.response_guard = response_guard
    app.state.approvals_repo = approvals_repo
    app.state.hitl = hitl
    app.state.events = events
    app.state.auth = auth
    app.state.upstreams = upstreams
    app.state.pipeline = pipeline

    @app.get("/")
    async def root() -> dict[str, object]:
        return {
            "service": "Smart MCP Gateway",
            "version": "0.1.0",
            "endpoints": {
                "docs": "/docs",
                "health": "/health",
                "ready": "/ready",
                "mcp": "/mcp",
                "traces": "/api/traces",
                "tools": "/api/tools",
                "approvals": "/api/approvals",
                "evals": "/api/evals/runs",
                "ws": "/ws/events",
            },
        }

    @app.get("/health")
    async def health() -> dict[str, object]:
        snapshot = upstreams.health_snapshot()
        return {
            "status": _overall_status(snapshot),
            "auth_enabled": auth.enabled,
            "routing_mode": config.routing.mode,
            "routing_strategy": config.routing.strategy,
            "upstreams": snapshot,
            "dropped_traces": traces.dropped_count,
        }

    @app.get("/ready")
    async def ready() -> JSONResponse:
        snapshot = upstreams.health_snapshot()
        status = _overall_status(snapshot)
        code = 200 if status in {"ok", "degraded"} else 503
        return JSONResponse(status_code=code, content={"status": status})

    app.include_router(traces_router)
    app.include_router(tools_router)
    app.include_router(evals_router)
    app.include_router(approvals_router)
    app.include_router(ws_router)

    # Mount at "/" LAST so /health, /ready, and /api/* match first, and POST /mcp
    # matches directly with NO trailing-slash 307 redirect.
    app.mount("/", mcp_app)
    return app


app = create_app()
