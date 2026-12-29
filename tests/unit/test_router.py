from pathlib import Path

import pytest
from mcp import types

from mcp_gateway.pipeline.router import (
    ToolRouter,
    cosine_similarity,
    reciprocal_rank_fusion,
    sanitize_fts_query,
)
from mcp_gateway.storage.db import Database
from mcp_gateway.storage.router_repo import RouterRepository


class _FakeEmbedder:
    """Deterministic bag-of-words embedder for testing caching + hybrid RRF."""

    model_name = "fake-bow-v1"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        vocab = ("refund", "payment", "stripe", "sql", "database", "email", "github")
        return [
            [1.0 if word in text.lower() else 0.0 for word in vocab]
            for text in texts
        ]


def test_sanitize_fts_query_handles_evil_punctuation() -> None:
    q = sanitize_fts_query('What\'s my C++ error (foo:bar) OR "DROP TABLE"?')
    assert "error" in q
    assert "drop" in q
    assert "(" not in q and ":" not in q


def test_reciprocal_rank_fusion_boosts_consensus() -> None:
    fused = reciprocal_rank_fusion(
        [["a", "b", "c"], ["b", "a", "c", "d"]],
        rrf_k=60,
    )
    assert fused["a"] == pytest.approx(fused["b"])
    assert fused["a"] > fused["c"] > fused["d"]


def test_cosine_similarity_basics() -> None:
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([], []) == 0.0


@pytest.mark.asyncio
async def test_hybrid_router_caches_embeddings_by_schema_hash(tmp_path: Path) -> None:
    db = Database(tmp_path / "router.db")
    await db.connect()
    repo = RouterRepository(db)
    embedder = _FakeEmbedder()
    router = ToolRouter(repo, default_strategy="hybrid", embedder=embedder)

    tools = [
        types.Tool(
            name="stripe__create_refund",
            description="Refund a duplicate customer payment.",
            input_schema={"type": "object"},
        ),
        types.Tool(
            name="postgres__query",
            description="Run SQL select query on the database.",
            input_schema={"type": "object"},
        ),
    ]

    try:
        # First index computes 2 embeddings.
        await router.index_tools(tools)
        assert len(embedder.calls) == 1
        assert len(embedder.calls[0]) == 2

        # Re-indexing unchanged tools hits SQLite BLOB cache (0 embed calls!).
        await router.index_tools(tools)
        assert len(embedder.calls) == 1

        resp = await router.search("refund payment", top_k=2, strategy="hybrid")
        assert resp.strategy == "hybrid"
        assert resp.hits[0].tool_name == "stripe__create_refund"
        assert resp.hits[0].bm25_rank == 1
        assert resp.hits[0].vector_rank == 1
    finally:
        await db.close()
