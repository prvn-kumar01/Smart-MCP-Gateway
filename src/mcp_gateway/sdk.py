"""Embeddable Python middleware SDK for Smart MCP Gateway.

Lets any Python application (FastAPI, LangGraph, CrewAI, PydanticAI, CLI tools)
embed the full gateway pipeline in-process with zero boilerplate:

    from mcp_gateway import SmartMCPGateway

    async with SmartMCPGateway.from_config("config/gateway.yaml") as gw:
        hits = await gw.discover("add two numbers", top_k=3)
        result = await gw.call_tool("math__add", {"a": 2, "b": 3})
"""

from __future__ import annotations

import importlib.util
import logging
import os
from pathlib import Path
from types import TracebackType
from typing import Any

from mcp import types

from mcp_gateway.api.ws import EventHub
from mcp_gateway.domain.models import ClientPrincipal, ToolSearchResponse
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

logger = logging.getLogger(__name__)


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


class SmartMCPGateway:
    """Single-object async middleware wrapping all gateway layers."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config
        self.db = Database(config.db_path)
        self.traces = TracesRepository(self.db)
        self.registry = SchemaRegistryRepository(self.db)
        self.router_repo = RouterRepository(self.db)
        self.approvals_repo = ApprovalsRepository(self.db)
        self.events = EventHub()
        self.embedder = _maybe_create_embedder(config)
        self.router = ToolRouter(
            self.router_repo,
            default_strategy=config.routing.strategy,
            default_top_k=config.routing.default_top_k,
            embedder=self.embedder,
        )
        self.schema_guard = SchemaGuard(self.registry)
        self.auth = AuthManager(config.auth)

        sec = config.security
        rules = load_policy_rules(sec.policy_file) if sec.policy_file else []
        self.policy_engine = PolicyEngine(
            enabled=sec.enabled,
            rules=rules,
            sql_guard=sec.sql_guard,
            filesystem_guard=sec.filesystem_guard,
            ssrf_guard=sec.ssrf_guard,
            shell_guard=sec.shell_guard,
            allowed_roots=sec.allowed_roots,
        )
        self.response_guard = ResponseGuard(
            enabled=sec.enabled,
            redact_secrets=sec.redact_secrets,
            redact_pii=sec.redact_pii,
            detect_prompt_injection=sec.detect_prompt_injection,
            wrap_untrusted_on_flag=sec.wrap_untrusted_on_flag,
        )

        webhook_secret = (
            os.getenv(config.hitl.webhook_secret_env)
            if config.hitl.webhook_secret_env
            else None
        )
        self.hitl = ApprovalManager(
            self.approvals_repo,
            enabled=config.hitl.enabled,
            timeout_seconds=config.hitl.timeout_seconds,
            webhook_url=config.hitl.webhook_url,
            webhook_secret=webhook_secret,
            event_callback=self.events.broadcast,
        )
        self.upstreams = UpstreamManager(config.upstreams)
        self.scrubber = SecretScrubber(self.upstreams.resolved_secrets)
        self.pipeline = CallPipeline(
            self.upstreams,
            self.traces,
            auth=self.auth,
            scrubber=self.scrubber,
            schema_guard=self.schema_guard,
            policy_engine=self.policy_engine,
            response_guard=self.response_guard,
            hitl=self.hitl,
            event_callback=self.events.broadcast,
        )
        self.mcp_server = create_gateway_server(
            self.upstreams,
            self.pipeline,
            auth=self.auth,
            schema_guard=self.schema_guard,
            router=self.router,
            routing_mode=config.routing.mode,
            pinned_tools=config.routing.pinned_tools,
        )
        self._started = False

    @classmethod
    def from_config(cls, path: str | Path = "config/gateway.yaml") -> SmartMCPGateway:
        """Load gateway configuration from YAML and construct the middleware."""
        return cls(load_config(path))

    async def start(self) -> None:
        """Connect SQLite, start trace writer, connect upstreams, pin & index tools."""
        if self._started:
            return
        await self.db.connect()
        await self.hitl.expire_orphaned_pending()
        self.traces.start()
        try:
            await self.upstreams.start()
            live_tools = self.upstreams.list_namespaced_tools()
            await self.schema_guard.sync_tools(live_tools)
            await self.router.index_tools(live_tools)
            self._started = True
        except Exception:
            await self.upstreams.stop()
            await self.traces.stop()
            await self.db.close()
            raise

    async def stop(self) -> None:
        """Gracefully shut down in reverse order so all buffered traces flush."""
        if not self._started:
            return
        try:
            await self.upstreams.stop()
        finally:
            await self.traces.stop()
            await self.db.close()
            self._started = False

    async def __aenter__(self) -> SmartMCPGateway:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        del exc_type, exc_val, exc_tb
        await self.stop()

    def _resolve_principal(self, api_key: str | None) -> ClientPrincipal | None:
        if not self.auth.enabled:
            return None
        return self.auth.authenticate(api_key)

    async def list_tools(
        self,
        *,
        api_key: str | None = None,
        query: str | None = None,
        top_k: int | None = None,
    ) -> list[types.Tool]:
        """Return allowed, trusted tools (optionally filtered by routing query)."""
        principal = self._resolve_principal(api_key)
        tools = self.upstreams.list_namespaced_tools()
        if principal is not None:
            tools = self.auth.filter_tools(principal, tools)
        tools = self.schema_guard.filter_trusted(tools)
        if not query:
            return tools
        resp = await self.router.search(
            query,
            top_k=top_k,
            principal=principal,
            auth=self.auth,
            schema_guard=self.schema_guard,
        )
        wanted = {hit.tool_name for hit in resp.hits}
        return [t for t in tools if t.name in wanted]

    async def discover(
        self,
        query: str,
        *,
        top_k: int | None = None,
        api_key: str | None = None,
    ) -> ToolSearchResponse:
        """Run dynamic semantic/BM25 tool discovery respecting RBAC & quarantine."""
        principal = self._resolve_principal(api_key)
        return await self.router.search(
            query,
            top_k=top_k,
            principal=principal,
            auth=self.auth,
            schema_guard=self.schema_guard,
        )

    async def call_tool(
        self,
        full_tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        api_key: str | None = None,
    ) -> types.CallToolResult:
        """Execute a tool call through the entire auth/hash/policy/HITL/guard stack."""
        principal = self._resolve_principal(api_key)
        return await self.pipeline.execute(
            full_tool_name,
            arguments,
            principal=principal,
        )
