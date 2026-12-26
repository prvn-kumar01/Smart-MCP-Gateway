"""FastAPI entrypoint mounting the Smart MCP Gateway and REST control plane."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from mcp_gateway.api.traces import router as traces_router
from mcp_gateway.mcp_layer.server import create_gateway_server
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.auth import AuthManager, SecretScrubber
from mcp_gateway.pipeline.runner import CallPipeline
from mcp_gateway.settings import GatewayConfig, load_config
from mcp_gateway.storage.db import Database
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


def create_app(config: GatewayConfig | None = None) -> FastAPI:
    """Create and wire FastAPI control plane + MCP Streamable HTTP sub-app."""
    if config is None:
        cfg_path = os.getenv("GATEWAY_CONFIG", "config/gateway.yaml")
        config = load_config(cfg_path)

    db = Database(config.db_path)
    traces = TracesRepository(db)
    auth = AuthManager(config.auth)
    upstreams = UpstreamManager(config.upstreams)
    scrubber = SecretScrubber(upstreams.resolved_secrets)
    pipeline = CallPipeline(upstreams, traces, auth=auth, scrubber=scrubber)
    mcp_server = create_gateway_server(upstreams, pipeline, auth=auth)

    # IMPORTANT: build the ASGI sub-app before lifespan starts so
    # mcp_server.session_manager is initialized.
    mcp_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        host=config.host,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info("Starting Smart MCP Gateway (auth=%s)...", auth.enabled)
        await db.connect()
        traces.start()
        try:
            async with mcp_server.session_manager.run():
                await upstreams.start()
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
    app.state.db = db
    app.state.traces = traces
    app.state.auth = auth
    app.state.upstreams = upstreams
    app.state.pipeline = pipeline

    @app.get("/health")
    async def health() -> dict[str, object]:
        snapshot = upstreams.health_snapshot()
        return {
            "status": _overall_status(snapshot),
            "auth_enabled": auth.enabled,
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

    # Mount at "/" LAST so /health, /ready, and /api/* match first, and POST /mcp
    # matches directly with NO trailing-slash 307 redirect.
    app.mount("/", mcp_app)
    return app


app = create_app()
