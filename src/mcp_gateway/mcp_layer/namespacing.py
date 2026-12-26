"""Tool namespacing helpers (server__tool).

When multiple MCP servers connect to one gateway, two servers can expose the
same tool name (e.g. github:search vs. notes:search). Prefixing with
``<server>__<tool>`` avoids collisions and makes routing deterministic.
"""

from __future__ import annotations

import re

from mcp_gateway.domain.errors import InvalidToolNameError

SEPARATOR = "__"
MAX_FULL_NAME_LENGTH = 128

_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")


def validate_server_name(server_name: str) -> None:
    """Validate an upstream server alias used as the namespace prefix."""
    if (
        not server_name
        or SEPARATOR in server_name
        or not _SERVER_NAME_RE.match(server_name)
    ):
        raise InvalidToolNameError(
            f"Invalid server name {server_name!r}. "
            "Use alphanumeric chars, single '-' or '_', without '__'."
        )


def encode_tool_name(server_name: str, tool_name: str) -> str:
    """Combine server alias and upstream tool name into ``server__tool``."""
    validate_server_name(server_name)
    if not tool_name or not _TOOL_NAME_RE.match(tool_name):
        raise InvalidToolNameError(
            f"Invalid tool name {tool_name!r} for server {server_name!r}."
        )

    full_name = f"{server_name}{SEPARATOR}{tool_name}"
    if len(full_name) > MAX_FULL_NAME_LENGTH:
        raise InvalidToolNameError(
            f"Namespaced tool name {full_name!r} exceeds "
            f"{MAX_FULL_NAME_LENGTH} characters."
        )
    return full_name


def decode_tool_name(full_name: str) -> tuple[str, str]:
    """Split ``server__tool`` into ``(server_name, tool_name)``.

    Uses ``split(SEPARATOR, 1)`` so upstream tool names that themselves contain
    ``__`` (e.g. ``github__repo__list``) still decode cleanly.
    """
    if not full_name or SEPARATOR not in full_name:
        raise InvalidToolNameError(
            f"Tool name {full_name!r} must use '<server>{SEPARATOR}<tool>' format."
        )
    if len(full_name) > MAX_FULL_NAME_LENGTH:
        raise InvalidToolNameError(
            f"Namespaced tool name {full_name!r} exceeds "
            f"{MAX_FULL_NAME_LENGTH} characters."
        )

    server_name, tool_name = full_name.split(SEPARATOR, 1)
    validate_server_name(server_name)
    if not tool_name or not _TOOL_NAME_RE.match(tool_name):
        raise InvalidToolNameError(
            f"Invalid upstream tool name {tool_name!r} in {full_name!r}."
        )
    return server_name, tool_name
