"""Authentication, deny-by-default RBAC, sliding-window rate limiting & scrubbing.

Security notes:
- High-entropy random API keys are hashed with SHA-256 (fast lookup, never stored
  in plaintext). User *passwords* would require a slow KDF like Argon2id instead.
- All comparisons use ``hmac.compare_digest`` across digests to avoid timing leaks.
- RBAC is deny-by-default and explicit ``deny`` patterns ALWAYS override ``allow``.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import time
from collections import deque
from collections.abc import Callable
from contextvars import ContextVar
from fnmatch import fnmatchcase
from typing import Any

from mcp import types

from mcp_gateway.domain.errors import (
    ForbiddenError,
    RateLimitExceededError,
    UnauthorizedError,
)
from mcp_gateway.domain.models import ClientPrincipal
from mcp_gateway.settings import AuthConfig

current_bearer_token: ContextVar[str | None] = ContextVar(
    "current_bearer_token", default=None
)

_DEFAULT_PRINCIPAL = ClientPrincipal(
    client_id="default",
    allow=["*"],
    deny=[],
    rate_limit_rpm=600,
)


def hash_api_key(raw_key: str) -> str:
    """Return lowercase SHA-256 hex digest for an API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def parse_authorization_header(
    authorization: str | None,
    x_api_key: str | None = None,
) -> str | None:
    """Extract raw API key from ``Authorization: Bearer <key>`` or ``X-API-Key``."""
    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    return None


class SecretScrubber:
    """Replaces resolved upstream secret values with '[REDACTED]' before logging."""

    def __init__(self, secrets: list[str] | None = None, *, min_len: int = 6) -> None:
        unique = {s for s in (secrets or []) if len(s) >= min_len}
        # Replace longer secrets first so partial substrings never leave fragments.
        self._secrets: list[str] = sorted(unique, key=len, reverse=True)

    def scrub_text(self, text: str) -> str:
        result = text
        for secret in self._secrets:
            if secret in result:
                result = result.replace(secret, "[REDACTED]")
        return result

    def scrub_value(self, value: Any) -> Any:
        if not self._secrets:
            return value
        if isinstance(value, str):
            return self.scrub_text(value)
        if isinstance(value, dict):
            return {k: self.scrub_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.scrub_value(item) for item in value]
        return value


class SlidingWindowRateLimiter:
    """Per-client sliding 60-second window limiter with an injectable clock."""

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = window_seconds
        self._clock = clock
        self._buckets: dict[str, deque[float]] = {}

    def check_and_consume(self, client_id: str, limit_rpm: int) -> None:
        """Record one request or raise RateLimitExceededError with retry_after_ms."""
        now = self._clock()
        cutoff = now - self._window
        bucket = self._buckets.setdefault(client_id, deque())

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= limit_rpm:
            oldest = bucket[0]
            retry_after_s = max(0.0, self._window - (now - oldest))
            retry_after_ms = max(1, math.ceil(retry_after_s * 1000))
            raise RateLimitExceededError(
                f"Client {client_id!r} exceeded rate limit ({limit_rpm} req/min).",
                retry_after_ms=retry_after_ms,
            )

        bucket.append(now)


class AuthManager:
    """Handles authentication, tool-level RBAC, and per-client rate limiting."""

    def __init__(
        self,
        config: AuthConfig,
        *,
        rate_limiter: SlidingWindowRateLimiter | None = None,
    ) -> None:
        self.enabled = config.enabled
        self._rate_limiter = rate_limiter or SlidingWindowRateLimiter()
        self._clients: list[tuple[str, ClientPrincipal]] = []
        if config.enabled:
            for profile in config.clients:
                digest = profile.resolved_key_sha256()
                principal = ClientPrincipal(
                    client_id=profile.id,
                    allow=profile.allow,
                    deny=profile.deny,
                    rate_limit_rpm=profile.rate_limit_rpm,
                )
                self._clients.append((digest, principal))

    def authenticate(self, raw_token: str | None) -> ClientPrincipal:
        """Verify token using constant-time comparison across all client digests."""
        if not self.enabled:
            return _DEFAULT_PRINCIPAL
        if not raw_token:
            raise UnauthorizedError("Missing API key (use Authorization: Bearer ...).")

        presented_digest = hash_api_key(raw_token)
        matched: ClientPrincipal | None = None
        for stored_digest, principal in self._clients:
            if hmac.compare_digest(presented_digest, stored_digest):
                matched = principal

        if matched is None:
            raise UnauthorizedError("Invalid API key.")
        return matched

    @staticmethod
    def is_tool_allowed(principal: ClientPrincipal, full_tool_name: str) -> bool:
        """Return True iff tool matches ``allow`` AND matches NO ``deny`` pattern."""
        for pattern in principal.deny:
            if fnmatchcase(full_tool_name, pattern):
                return False
        for pattern in principal.allow:
            if fnmatchcase(full_tool_name, pattern):
                return True
        return False

    def authorize(self, principal: ClientPrincipal, full_tool_name: str) -> None:
        """Enforce deny-by-default tool RBAC."""
        if not self.enabled:
            return
        if not self.is_tool_allowed(principal, full_tool_name):
            raise ForbiddenError(
                f"Client {principal.client_id!r} is not allowed to call "
                f"{full_tool_name!r}."
            )

    def filter_tools(
        self,
        principal: ClientPrincipal,
        tools: list[types.Tool],
    ) -> list[types.Tool]:
        """Hide unauthorized tools from tools/list to prevent reconnaissance."""
        if not self.enabled:
            return tools
        return [t for t in tools if self.is_tool_allowed(principal, t.name)]

    def check_rate_limit(self, principal: ClientPrincipal) -> None:
        """Enforce per-client RPM quota when auth is enabled."""
        if not self.enabled:
            return
        self._rate_limiter.check_and_consume(
            principal.client_id, principal.rate_limit_rpm
        )
