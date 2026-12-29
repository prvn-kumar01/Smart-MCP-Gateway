"""Gateway configuration models and YAML loader (validated with Pydantic v2)."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from mcp_gateway.mcp_layer.namespacing import validate_server_name

_ENV_PREFIX = "env:"


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class ClientProfileConfig(BaseModel):
    """API client identity, hashed credential, RBAC globs, and rate limit."""

    id: str
    api_key_sha256: str | None = None
    api_key_env: str | None = None
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    rate_limit_rpm: int = Field(default=60, gt=0)

    @model_validator(mode="after")
    def _check_credential_source(self) -> ClientProfileConfig:
        has_hash = bool(self.api_key_sha256)
        has_env = bool(self.api_key_env)
        if has_hash == has_env:
            raise ValueError(
                f"Client {self.id!r} must set exactly one of "
                "'api_key_sha256' or 'api_key_env'."
            )
        if self.api_key_sha256 is not None and len(self.api_key_sha256) != 64:
            raise ValueError(
                f"Client {self.id!r} api_key_sha256 must be a 64-char hex SHA-256."
            )
        return self

    def resolved_key_sha256(self) -> str:
        """Return the SHA-256 hex digest without keeping plaintext keys in YAML."""
        if self.api_key_sha256 is not None:
            return self.api_key_sha256.lower()
        assert self.api_key_env is not None
        raw = os.getenv(self.api_key_env)
        if not raw:
            raise ValueError(
                f"Client {self.id!r} references missing env var {self.api_key_env!r}."
            )
        return _sha256_hex(raw)


class AuthConfig(BaseModel):
    """Authentication and RBAC settings (disabled by default for local dev)."""

    enabled: bool = False
    clients: list[ClientProfileConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_unique_clients(self) -> AuthConfig:
        seen: set[str] = set()
        for client in self.clients:
            if client.id in seen:
                raise ValueError(f"Duplicate client id: {client.id!r}")
            seen.add(client.id)
        return self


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

    def resolve_env_and_secrets(self) -> tuple[dict[str, str] | None, list[str]]:
        """Resolve ``env:VAR_NAME`` refs and return ``(merged_env, secret_values)``.

        Fail fast at startup if a referenced secret env var is missing.
        """
        if not self.env:
            return None, []
        overrides: dict[str, str] = {}
        secrets: list[str] = []
        for key, raw_value in self.env.items():
            if raw_value.startswith(_ENV_PREFIX):
                env_name = raw_value.removeprefix(_ENV_PREFIX)
                secret_value = os.getenv(env_name)
                if not secret_value:
                    raise ValueError(
                        f"Upstream {self.name!r} env {key!r} references missing "
                        f"environment variable {env_name!r}."
                    )
                overrides[key] = secret_value
                secrets.append(secret_value)
            else:
                overrides[key] = raw_value
        return {**os.environ, **overrides}, secrets


class RoutingConfig(BaseModel):
    """Dynamic tool routing settings (Mode A: meta_tools, Mode B: passthrough)."""

    mode: Literal["passthrough", "meta_tools"] = "passthrough"
    strategy: Literal["bm25", "vector", "hybrid"] = "bm25"
    default_top_k: int = Field(default=5, ge=1, le=20)
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    pinned_tools: list[str] = Field(default_factory=list)


class SecurityConfig(BaseModel):
    """Phase 6 deterministic firewall & outbound Response Guard settings."""

    enabled: bool = True
    policy_file: str | None = None
    sql_guard: bool = True
    filesystem_guard: bool = True
    ssrf_guard: bool = True
    shell_guard: bool = True
    allowed_roots: list[str] = Field(default_factory=list)
    redact_secrets: bool = True
    redact_pii: bool = False
    detect_prompt_injection: bool = True
    wrap_untrusted_on_flag: bool = True


class HITLConfig(BaseModel):
    """Phase 7 Human-in-the-Loop approval gate settings."""

    enabled: bool = True
    timeout_seconds: float = Field(default=60.0, gt=0)
    webhook_url: str | None = None
    webhook_secret_env: str | None = None


class GatewayConfig(BaseModel):
    """Root gateway configuration loaded from gateway.yaml."""

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    db_path: str = "data/gateway.db"
    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]
    )
    auth: AuthConfig = Field(default_factory=AuthConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    hitl: HITLConfig = Field(default_factory=HITLConfig)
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
