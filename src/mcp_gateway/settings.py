"""Gateway configuration models and YAML loader (validated with Pydantic v2)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from mcp_gateway.mcp_layer.namespacing import validate_server_name


class UpstreamServerConfig(BaseModel):
    """Configuration for a single upstream MCP server."""

    name: str
    transport: Literal["stdio", "http"] = "stdio"
    enabled: bool = True

    # Used when transport == "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None

    # Used when transport == "http" (Streamable HTTP)
    url: str | None = None

    # Per-server safety limits
    connect_timeout_seconds: float = Field(default=10.0, gt=0)
    call_timeout_seconds: float = Field(default=10.0, gt=0)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        validate_server_name(value)
        return value

    @model_validator(mode="after")
    def _check_transport_fields(self) -> UpstreamServerConfig:
        if self.transport == "stdio" and not self.command:
            raise ValueError(
                f"Server {self.name!r} uses stdio but 'command' is missing."
            )
        if self.transport == "http" and not self.url:
            raise ValueError(f"Server {self.name!r} uses http but 'url' is missing.")
        return self

    def resolved_command(self) -> str:
        """Expand '${PYTHON}' to the current interpreter (keeps YAML portable)."""
        assert self.command is not None
        if self.command == "${PYTHON}":
            return sys.executable
        return self.command

    def resolved_env(self) -> dict[str, str] | None:
        """Return merged env dict only when overrides are provided."""
        if not self.env:
            return None
        return {**os.environ, **self.env}


class GatewayConfig(BaseModel):
    """Root gateway configuration loaded from gateway.yaml."""

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    upstreams: list[UpstreamServerConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_unique_names(self) -> GatewayConfig:
        seen: set[str] = set()
        for server in self.upstreams:
            if server.name in seen:
                raise ValueError(f"Duplicate upstream server name: {server.name!r}")
            seen.add(server.name)
        return self


def load_config(path: str | Path) -> GatewayConfig:
    """Read and validate a YAML gateway configuration file."""
    config_path = Path(path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    return GatewayConfig.model_validate(raw)
