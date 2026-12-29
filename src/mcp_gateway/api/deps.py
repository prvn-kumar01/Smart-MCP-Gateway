"""Shared FastAPI dependencies for control-plane REST routers."""

from __future__ import annotations

from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request

from mcp_gateway.domain.errors import UnauthorizedError
from mcp_gateway.domain.models import ClientPrincipal
from mcp_gateway.pipeline.auth import AuthManager, parse_authorization_header


def require_principal(request: Request) -> ClientPrincipal:
    """Authenticate control-plane HTTP requests when auth is enabled."""
    auth = cast(AuthManager, request.app.state.auth)
    token = parse_authorization_header(
        request.headers.get("authorization"),
        request.headers.get("x-api-key"),
    )
    try:
        return auth.authenticate(token)
    except UnauthorizedError as exc:
        raise HTTPException(status_code=401, detail=exc.message) from exc


PrincipalDep = Annotated[ClientPrincipal, Depends(require_principal)]
