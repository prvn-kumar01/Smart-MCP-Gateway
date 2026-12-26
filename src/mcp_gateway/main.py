"""FastAPI entrypoint mounting the Smart MCP Gateway over Streamable HTTP."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from mcp_gateway.mcp_layer.server import create_gateway_server
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.settings import GatewayConfig, load_config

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
    """Create and wire the FastAPI app and MCP Streamable HTTP sub-app."""
    if config is None:
        cfg_path = os.getenv("GATEWAY_CONFIG", "config/gateway.yaml")
        config = load_config(cfg_path)

    upstreams = UpstreamManager(config.upstreams)
    mcp_server = create_gateway_server(upstreams)

    # IMPORTANT: build the ASGI sub-app before lifespan starts so
    # mcp_server.session_manager is initialized.
    mcp_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        host=config.host,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info("Starting Smart MCP Gateway...")
        async with mcp_server.session_manager.run():
            await upstreams.start()
            try:
                yield
            finally:
                logger.info("Shutting down Smart MCP Gateway...")
                await upstreams.stop()

    app = FastAPI(
        title="Smart MCP Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.upstreams = upstreams

    @app.get("/health")
    async def health() -> dict[str, object]:
        snapshot = upstreams.health_snapshot()
        return {
            "status": _overall_status(snapshot),
            "upstreams": snapshot,
        }

    @app.get("/ready")
    async def ready() -> JSONResponse:
        snapshot = upstreams.health_snapshot()
        status = _overall_status(snapshot)
        code = 200 if status in {"ok", "degraded"} else 503
        return JSONResponse(status_code=code, content={"status": status})

    # Mount at "/" LAST so /health and /ready match first, and POST /mcp matches
    # directly with NO trailing-slash 307 redirect.
    app.mount("/", mcp_app)
    return app


app = create_app()
