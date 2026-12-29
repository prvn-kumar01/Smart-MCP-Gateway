"""Offline router evaluation harness computing Recall@k, Precision@k, MRR & savings.

Runs against an isolated in-memory SQLite FTS5 database so benchmarking never touches
or pollutes the gateway's live tool catalog.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from mcp import types

from mcp_gateway.domain.models import EvalFailure, EvalRunRecord, RoutingStrategy
from mcp_gateway.pipeline.router import EmbeddingProvider, ToolRouter
from mcp_gateway.storage.db import Database
from mcp_gateway.storage.router_repo import RouterRepository

DEFAULT_CORPUS_PATH = Path("mock_servers/eval_corpus.json")


def _percentile_95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
    return round(ordered[idx], 3)


def load_eval_corpus(
    corpus_path: str | Path = DEFAULT_CORPUS_PATH,
) -> tuple[list[types.Tool], list[tuple[str, list[str]]]]:
    """Load synthetic tool catalog and labeled (query, expected_tools) cases."""
    raw: dict[str, Any] = json.loads(Path(corpus_path).read_text(encoding="utf-8"))
    tools = [
        types.Tool(
            name=str(item["name"]),
            description=str(item.get("description", "")),
            input_schema=dict(item.get("input_schema", {"type": "object"})),
        )
        for item in raw["tools"]
    ]
    cases = [
        (str(item["query"]), [str(name) for name in item["expected"]])
        for item in raw["queries"]
    ]
    return tools, cases


async def evaluate_router(
    *,
    strategy: RoutingStrategy = "bm25",
    top_k: int = 5,
    corpus_path: str | Path = DEFAULT_CORPUS_PATH,
    embedder: EmbeddingProvider | None = None,
) -> EvalRunRecord:
    """Benchmark the router on the labeled corpus and return a full scorecard."""
    tools, cases = load_eval_corpus(corpus_path)

    eval_db = Database(":memory:")
    await eval_db.connect()
    try:
        repo = RouterRepository(eval_db)
        router = ToolRouter(
            repo,
            default_strategy=strategy,
            default_top_k=top_k,
            embedder=embedder,
        )
        await router.index_tools(tools)

        recalls: list[float] = []
        precisions: list[float] = []
        recip_ranks: list[float] = []
        latencies: list[float] = []
        full_tokens_list: list[int] = []
        routed_tokens_list: list[int] = []
        failures: list[EvalFailure] = []
        effective_strategy: RoutingStrategy = strategy

        for query, expected in cases:
            resp = await router.search(query, top_k=top_k, strategy=strategy)
            effective_strategy = resp.strategy
            predicted = [hit.tool_name for hit in resp.hits]
            expected_set = set(expected)

            hit_count = sum(1 for name in predicted if name in expected_set)
            recall = hit_count / len(expected_set) if expected_set else 0.0
            precision = hit_count / len(predicted) if predicted else 0.0

            rr = 0.0
            for rank, name in enumerate(predicted, start=1):
                if name in expected_set:
                    rr = 1.0 / rank
                    break

            recalls.append(recall)
            precisions.append(precision)
            recip_ranks.append(rr)
            latencies.append(resp.latency_ms)
            full_tokens_list.append(resp.tokens_full_catalog)
            routed_tokens_list.append(resp.tokens_returned)

            if recall < 1.0:
                failures.append(
                    EvalFailure(query=query, expected=expected, predicted=predicted)
                )

        n = len(cases) or 1
        avg_full = round(sum(full_tokens_list) / n)
        avg_routed = round(sum(routed_tokens_list) / n)
        savings_pct = (
            round(((avg_full - avg_routed) / avg_full) * 100.0, 2)
            if avg_full > 0
            else 0.0
        )

        return EvalRunRecord(
            strategy=effective_strategy,
            k=top_k,
            query_count=len(cases),
            catalog_size=len(tools),
            recall_at_k=round(sum(recalls) / n, 4),
            precision_at_k=round(sum(precisions) / n, 4),
            mrr=round(sum(recip_ranks) / n, 4),
            avg_latency_ms=round(sum(latencies) / n, 3),
            p95_latency_ms=_percentile_95(latencies),
            avg_full_tokens=avg_full,
            avg_routed_tokens=avg_routed,
            token_savings_pct=savings_pct,
            failures=failures,
        )
    finally:
        await eval_db.close()
