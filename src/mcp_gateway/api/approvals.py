"""Control-plane REST API for listing and resolving HITL approval requests."""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter, HTTPException, Query, Request

from mcp_gateway.api.deps import PrincipalDep
from mcp_gateway.domain.errors import ConflictError
from mcp_gateway.domain.models import (
    ApprovalDecisionRequest,
    ApprovalRecord,
    ApprovalStatus,
)
from mcp_gateway.pipeline.hitl import ApprovalManager
from mcp_gateway.storage.approvals_repo import ApprovalsRepository

router = APIRouter(prefix="/api/approvals", tags=["approvals"])


def _get_repo(request: Request) -> ApprovalsRepository:
    return cast(ApprovalsRepository, request.app.state.approvals_repo)


def _get_hitl(request: Request) -> ApprovalManager:
    return cast(ApprovalManager, request.app.state.hitl)


@router.get("", response_model=list[ApprovalRecord])
async def list_approvals(
    request: Request,
    principal: PrincipalDep,
    status: ApprovalStatus | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[ApprovalRecord]:
    """List HITL approval requests (filter e.g. ?status=pending)."""
    del principal
    return await _get_repo(request).list_approvals(status=status, limit=limit)


@router.get("/{approval_id}", response_model=ApprovalRecord)
async def get_approval(
    request: Request,
    approval_id: str,
    principal: PrincipalDep,
) -> ApprovalRecord:
    del principal
    record = await _get_repo(request).get(approval_id)
    if record is None:
        raise HTTPException(
            status_code=404, detail=f"Approval {approval_id!r} not found."
        )
    return record


async def _resolve(
    request: Request,
    approval_id: str,
    body: ApprovalDecisionRequest,
    principal_id: str,
    *,
    approve: bool,
) -> ApprovalRecord:
    actor = body.actor if body.actor != "operator" else principal_id
    try:
        return await _get_hitl(request).decide(
            approval_id,
            approve=approve,
            actor=actor,
            note=body.note,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=exc.message) from exc


@router.post("/{approval_id}/approve", response_model=ApprovalRecord)
async def approve_request(
    request: Request,
    approval_id: str,
    body: ApprovalDecisionRequest,
    principal: PrincipalDep,
) -> ApprovalRecord:
    """Approve a pending high-risk tool call and unblock its waiting coroutine."""
    return await _resolve(
        request, approval_id, body, principal.client_id, approve=True
    )


@router.post("/{approval_id}/deny", response_model=ApprovalRecord)
async def deny_request(
    request: Request,
    approval_id: str,
    body: ApprovalDecisionRequest,
    principal: PrincipalDep,
) -> ApprovalRecord:
    """Reject a pending high-risk tool call (fails closed)."""
    return await _resolve(
        request, approval_id, body, principal.client_id, approve=False
    )
