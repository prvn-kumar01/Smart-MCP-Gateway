"""Upstream MCP connection manager.

Responsibilities:
- Connect to each enabled upstream server (stdio subprocess or Streamable HTTP).
- Keep each upstream inside its own dedicated owner asyncio.Task so anyio cancel
  scopes are always entered AND exited in the same task.
- Isolate failures: if one upstream fails to start, others keep working.
- Cache each upstream's tool list and expose namespaced ``server__tool`` entries.
- Enforce per-call timeouts and translate SDK transport errors into domain errors.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Literal

from mcp import Client, ConnectionClosedError, StdioServerParameters, types

from mcp_gateway.domain.errors import (
    UnknownServerError,
    UpstreamTimeoutError,
    UpstreamUnavailableError,
)
from mcp_gateway.mcp_layer.namespacing import encode_tool_name
from mcp_gateway.settings import UpstreamServerConfig

logger = logging.getLogger(__name__)

UpstreamStatus = Literal["connected", "failed", "disconnected"]


@dataclass
class _UpstreamEntry:
    config: UpstreamServerConfig
    status: UpstreamStatus = "disconnected"
    error: str | None = None
    client: Client | None = None
    tools: list[types.Tool] = field(default_factory=list)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None


class UpstreamManager:
    """Manages the lifecycle and routing calls for all configured MCP upstreams."""

    def __init__(self, configs: list[UpstreamServerConfig]) -> None:
        self._entries: dict[str, _UpstreamEntry] = {
            cfg.name: _UpstreamEntry(config=cfg) for cfg in configs if cfg.enabled
        }
        self._resolved_envs: dict[str, dict[str, str] | None] = {}
        self.resolved_secrets: list[str] = []
        for name, entry in self._entries.items():
            merged_env, secrets = entry.config.resolve_env_and_secrets()
            self._resolved_envs[name] = merged_env
            self.resolved_secrets.extend(secrets)

    async def start(self) -> None:
        """Connect to every enabled upstream independently (partial degradation)."""
        for name in list(self._entries):
            await self._start_one(name)

    async def _start_one(self, name: str) -> None:
        entry = self._entries[name]
        entry.ready.clear()
        entry.stop_event.clear()
        entry.task = asyncio.create_task(
            self._run_owner(name), name=f"mcp-upstream-{name}"
        )
        await entry.ready.wait()
        if entry.status != "connected" and entry.task is not None:
            await self._await_task_safely(entry.task, name)
            entry.task = None

    async def _run_owner(self, name: str) -> None:
        """Own one upstream's Client session from enter to exit in a single task."""
        entry = self._entries[name]
        cfg = entry.config
        target = self._build_target(cfg, self._resolved_envs.get(name))
        client = Client(target)

        try:
            async with AsyncExitStack() as stack:
                try:
                    async with asyncio.timeout(cfg.connect_timeout_seconds):
                        await stack.enter_async_context(client)
                        tools = await self._fetch_all_tools(client)
                except Exception as exc:
                    entry.client = None
                    entry.tools = []
                    entry.status = "failed"
                    entry.error = f"{type(exc).__name__}: {exc}"
                    logger.warning("Upstream %r failed to start: %s", name, entry.error)
                    return

                entry.client = client
                entry.tools = tools
                entry.status = "connected"
                entry.error = None
                logger.info("Upstream %r connected (%d tools)", name, len(tools))
                entry.ready.set()

                await entry.stop_event.wait()
        except Exception as exc:
            logger.warning("Error closing upstream %r: %s", name, exc)
        finally:
            entry.client = None
            if entry.status == "connected":
                entry.status = "disconnected"
            entry.ready.set()

    @staticmethod
    def _build_target(
        cfg: UpstreamServerConfig,
        resolved_env: dict[str, str] | None,
    ) -> StdioServerParameters | str:
        if cfg.transport == "stdio":
            return StdioServerParameters(
                command=cfg.resolved_command(),
                args=cfg.args,
                env=resolved_env,
                cwd=cfg.cwd,
            )
        assert cfg.url is not None
        return cfg.url

    async def _fetch_all_tools(self, client: Client) -> list[types.Tool]:
        """Fetch all tool pages using cursor-based pagination."""
        collected: list[types.Tool] = []
        cursor: str | None = None

        while True:
            page = await client.list_tools(cursor=cursor, cache_mode="bypass")
            collected.extend(page.tools)
            if not page.next_cursor:
                break
            cursor = page.next_cursor

        return collected

    def list_namespaced_tools(self) -> list[types.Tool]:
        """Return aggregated tools prefixed with each server's namespace."""
        result: list[types.Tool] = []
        for server_name, entry in self._entries.items():
            if entry.status != "connected":
                continue
            for tool in entry.tools:
                full_name = encode_tool_name(server_name, tool.name)
                result.append(tool.model_copy(update={"name": full_name}))
        return result

    async def refresh_tools(self) -> list[types.Tool]:
        """Re-fetch live tools/list from all connected upstreams for drift checks."""
        for name, entry in self._entries.items():
            if entry.status != "connected" or entry.client is None:
                continue
            try:
                async with asyncio.timeout(entry.config.connect_timeout_seconds):
                    entry.tools = await self._fetch_all_tools(entry.client)
            except Exception as exc:
                logger.warning("Failed to refresh tools for %r: %s", name, exc)
        return self.list_namespaced_tools()

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> types.CallToolResult:
        """Forward a tool call to the target upstream with timeout protection."""
        entry = self._entries.get(server_name)
        if entry is None:
            raise UnknownServerError(f"Unknown upstream server: {server_name!r}")
        if entry.status != "connected" or entry.client is None:
            raise UpstreamUnavailableError(
                f"Upstream server {server_name!r} is {entry.status}."
                + (f" Last error: {entry.error}" if entry.error else "")
            )

        try:
            async with asyncio.timeout(entry.config.call_timeout_seconds):
                return await entry.client.call_tool(tool_name, arguments or {})
        except TimeoutError as exc:
            raise UpstreamTimeoutError(
                f"Tool '{server_name}__{tool_name}' timed out after "
                f"{entry.config.call_timeout_seconds}s."
            ) from exc
        except ConnectionClosedError as exc:
            entry.status = "disconnected"
            entry.error = str(exc)
            raise UpstreamUnavailableError(
                f"Upstream server {server_name!r} closed connection."
            ) from exc

    def health_snapshot(self) -> dict[str, dict[str, object]]:
        """Summarize per-upstream status for health checks and debugging."""
        return {
            name: {
                "status": entry.status,
                "transport": entry.config.transport,
                "tool_count": len(entry.tools),
                "error": entry.error,
            }
            for name, entry in self._entries.items()
        }

    async def stop(self) -> None:
        """Signal every owner task to exit cleanly in its own task context."""
        for name, entry in self._entries.items():
            entry.stop_event.set()
            if entry.task is not None:
                await self._await_task_safely(entry.task, name)
                entry.task = None

    @staticmethod
    async def _await_task_safely(task: asyncio.Task[None], name: str) -> None:
        try:
            await task
        except Exception as exc:
            logger.warning("Upstream task %r ended with error: %s", name, exc)
