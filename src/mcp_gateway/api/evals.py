"""Control-plane REST API for dynamic router benchmarks & history."""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter, Query, Request

from mcp_gateway.api.deps import PrincipalDep
from mcp_gateway.domain.models import EvalRunRecord, EvalRunRequest
from mcp_gateway.pipeline.evals import evaluate_router
from mcp_gateway.pipeline.router import EmbeddingProvider
from mcp_gateway.storage.router_repo import RouterRepository

router = APIRouter(prefix="/api/evals", tags=["evals"])


def _get_router_repo(request: Request) -> RouterRepository:
    return cast(RouterRepository, request.app.state.router_repo)


def _get_embedder(request: Request) -> EmbeddingProvider | None:
    return cast(EmbeddingProvider | None, request.app.state.embedder)


@router.post("/run", response_model=EvalRunRecord)
async def run_eval(
    request: Request,
    body: EvalRunRequest,
    principal: PrincipalDep,
) -> EvalRunRecord:
    """Run the labeled router benchmark and persist the scorecard."""
    del principal
    result = await evaluate_router(
        strategy=body.strategy,
        top_k=body.top_k,
        embedder=_get_embedder(request),
    )
    return await _get_router_repo(request).save_eval_run(result)


@router.get("/runs", response_model=list[EvalRunRecord])
async def list_eval_runs(
    request: Request,
    principal: PrincipalDep,
    limit: int = Query(default=20, ge=1, le=100),
) -> list[EvalRunRecord]:
    """List past router evaluation scorecards (newest first)."""
    del principal
    return await _get_router_repo(request).list_eval_runs(limit=limit)
