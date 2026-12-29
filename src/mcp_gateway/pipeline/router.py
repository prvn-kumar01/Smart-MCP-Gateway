"""Dynamic Semantic Tool Router: SQLite FTS5 BM25 + optional embeddings + RRF.

Key backend & IR concepts:
- Identifier tokenization splits ``github__search_code`` into searchable words.
- Safe FTS5 query sanitization prevents user punctuation from throwing syntax errors.
- Dense embeddings run via ``asyncio.to_thread`` so ONNX CPU inference never stalls
  FastAPI's event loop, and vectors are cached in SQLite keyed by ``schema_hash``.
- Reciprocal Rank Fusion (RRF): score = sum(1 / (k + rank)) blends BM25 & vector ranks
  without needing score-scale calibration.
- RBAC & quarantine filtering run on discovery so forbidden/poisoned tool names never
  leak to the caller.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from typing import Protocol

from mcp import types

from mcp_gateway.domain.models import (
    ClientPrincipal,
    RoutingStrategy,
    ToolSearchHit,
    ToolSearchResponse,
    utc_now_iso,
)
from mcp_gateway.pipeline.auth import AuthManager
from mcp_gateway.pipeline.hasher import (
    SchemaGuard,
    extract_tool_snapshot,
    hash_schema,
)
from mcp_gateway.pipeline.runner import estimate_tokens
from mcp_gateway.storage.router_repo import RouterRepository

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-zA-Z0-9]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "is",
        "are",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "and",
        "or",
        "me",
        "my",
        "i",
        "with",
        "by",
        "from",
        "this",
        "that",
        "it",
        "be",
        "as",
        "can",
        "do",
        "please",
    }
)


class EmbeddingProvider(Protocol):
    """Minimal interface for local (FastEmbed/ONNX) or test embedding providers."""

    model_name: str

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


class FastEmbedProvider:
    """Lazy-loaded optional local ONNX embedding provider (fully offline)."""

    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5") -> None:
        self.model_name = model_name
        self._model: object | None = None

    def _load(self) -> object:
        if self._model is None:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name=self.model_name)
        return self._model

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        model = self._load()
        vectors = model.embed(texts)  # type: ignore[attr-defined]
        return [[float(x) for x in vec] for vec in vectors]


def _split_words(text: str) -> str:
    return " ".join(_TOKEN_RE.findall(text))


def build_tool_document(tool: types.Tool) -> str:
    """Build rich searchable text from namespaced name, description & input schema."""
    parts: list[str] = [_split_words(tool.name), tool.description or ""]
    props = tool.input_schema.get("properties")
    if isinstance(props, dict):
        for arg_name, arg_meta in props.items():
            parts.append(_split_words(str(arg_name)))
            if isinstance(arg_meta, dict) and arg_meta.get("description"):
                parts.append(str(arg_meta["description"]))
    return " ".join(p for p in parts if p).strip()


def sanitize_fts_query(raw_query: str) -> str:
    """Convert arbitrary user text into a safe FTS5 prefix-OR MATCH expression."""
    raw_tokens = [t.lower() for t in _TOKEN_RE.findall(raw_query)]
    tokens = [t for t in raw_tokens if t not in _STOPWORDS and len(t) > 1]
    if not tokens:
        tokens = [t for t in raw_tokens if t]
    deduped = list(dict.fromkeys(tokens))[:24]
    return " OR ".join(f'"{tok}"*' for tok in deduped)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Pure-Python cosine similarity (zero numpy needed for small catalogs)."""
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def reciprocal_rank_fusion(
    rank_lists: list[list[str]],
    *,
    rrf_k: int = 60,
) -> dict[str, float]:
    """Blend multiple ranked name lists into unified RRF scores."""
    scores: dict[str, float] = {}
    for ranked in rank_lists:
        for rank, name in enumerate(ranked, start=1):
            scores[name] = scores.get(name, 0.0) + (1.0 / (rrf_k + rank))
    return scores


def estimate_tool_schema_tokens(tools: list[types.Tool]) -> int:
    """Estimate input prompt tokens consumed if all given tools were attached."""
    payload = [
        {
            "name": t.name,
            "description": t.description or "",
            "input_schema": t.input_schema,
        }
        for t in tools
    ]
    return estimate_tokens(payload) if payload else 0


class ToolRouter:
    """Indexes tools in SQLite FTS5 (+ optional embeddings) and routes top-k hits."""

    def __init__(
        self,
        repo: RouterRepository,
        *,
        default_strategy: RoutingStrategy = "bm25",
        default_top_k: int = 5,
        embedder: EmbeddingProvider | None = None,
    ) -> None:
        self._repo = repo
        self.default_strategy = default_strategy
        self.default_top_k = default_top_k
        self._embedder = embedder
        self._tools_by_name: dict[str, types.Tool] = {}
        self._vectors: dict[str, list[float]] = {}

    async def index_tools(self, tools: list[types.Tool]) -> None:
        """Rebuild FTS5 index and incrementally cache any new/changed embeddings."""
        self._tools_by_name = {t.name: t for t in tools}
        docs = [(t.name, build_tool_document(t)) for t in tools]
        await self._repo.replace_fts_index(docs)

        if self._embedder is None:
            self._vectors = {}
            return

        now = utc_now_iso()
        new_vectors: dict[str, list[float]] = {}
        missing_tools: list[tuple[str, str, str]] = []

        for tool, (_, doc_text) in zip(tools, docs, strict=True):
            schema_hash = hash_schema(extract_tool_snapshot(tool))
            cached = await self._repo.get_embedding(
                tool.name,
                schema_hash=schema_hash,
                model_name=self._embedder.model_name,
            )
            if cached is not None:
                new_vectors[tool.name] = cached
            else:
                missing_tools.append((tool.name, schema_hash, doc_text))

        if missing_tools:
            texts = [item[2] for item in missing_tools]
            # Run synchronous ONNX / CPU inference off the event loop!
            computed = await asyncio.to_thread(self._embedder.embed_texts, texts)
            for (name, schema_hash, _), vec in zip(
                missing_tools, computed, strict=True
            ):
                await self._repo.upsert_embedding(
                    tool_name=name,
                    schema_hash=schema_hash,
                    model_name=self._embedder.model_name,
                    vector=vec,
                    updated_at=now,
                )
                new_vectors[name] = vec

        self._vectors = new_vectors

    def _effective_strategy(self, requested: RoutingStrategy | None) -> RoutingStrategy:
        strategy = requested or self.default_strategy
        if strategy in {"vector", "hybrid"} and not self._vectors:
            logger.warning(
                "Strategy %r requested without embeddings; falling back to 'bm25'.",
                strategy,
            )
            return "bm25"
        return strategy

    def _filter_allowed_names(
        self,
        names: list[str],
        *,
        principal: ClientPrincipal | None,
        auth: AuthManager | None,
        schema_guard: SchemaGuard | None,
    ) -> list[str]:
        allowed: list[str] = []
        for name in names:
            if name not in self._tools_by_name:
                continue
            if schema_guard is not None and schema_guard.is_quarantined(name):
                continue
            if (
                auth is not None
                and auth.enabled
                and principal is not None
                and not auth.is_tool_allowed(principal, name)
            ):
                continue
            allowed.append(name)
        return allowed

    async def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
        strategy: RoutingStrategy | None = None,
        principal: ClientPrincipal | None = None,
        auth: AuthManager | None = None,
        schema_guard: SchemaGuard | None = None,
    ) -> ToolSearchResponse:
        """Rank allowed, trusted tools for ``query`` and compute token savings."""
        started = time.perf_counter()
        k = top_k or self.default_top_k
        eff_strategy = self._effective_strategy(strategy)

        all_accessible = [
            self._tools_by_name[n]
            for n in self._filter_allowed_names(
                list(self._tools_by_name.keys()),
                principal=principal,
                auth=auth,
                schema_guard=schema_guard,
            )
        ]
        accessible_set = {t.name for t in all_accessible}
        candidate_limit = max(k * 4, len(accessible_set), 20)

        bm25_ranked: list[str] = []
        if eff_strategy in {"bm25", "hybrid"}:
            fts_q = sanitize_fts_query(query)
            raw_bm25 = await self._repo.search_bm25(fts_q, limit=candidate_limit)
            bm25_ranked = [n for n in raw_bm25 if n in accessible_set]

        vector_ranked: list[str] = []
        if eff_strategy in {"vector", "hybrid"} and self._embedder is not None:
            q_vec = (await asyncio.to_thread(self._embedder.embed_texts, [query]))[0]
            scored = [
                (name, cosine_similarity(q_vec, self._vectors[name]))
                for name in accessible_set
                if name in self._vectors
            ]
            scored.sort(key=lambda item: item[1], reverse=True)
            vector_ranked = [name for name, _ in scored[:candidate_limit]]

        rank_lists: list[list[str]] = []
        if bm25_ranked:
            rank_lists.append(bm25_ranked)
        if vector_ranked:
            rank_lists.append(vector_ranked)

        bm25_pos = {name: i + 1 for i, name in enumerate(bm25_ranked)}
        vec_pos = {name: i + 1 for i, name in enumerate(vector_ranked)}

        if rank_lists:
            fused = reciprocal_rank_fusion(rank_lists)
            ordered_names = sorted(
                fused.keys(),
                key=lambda n: (-fused[n], n),
            )[:k]
        else:
            fused = {}
            ordered_names = []

        hits: list[ToolSearchHit] = []
        hit_tools: list[types.Tool] = []
        for name in ordered_names:
            tool = self._tools_by_name[name]
            hit_tools.append(tool)
            hits.append(
                ToolSearchHit(
                    tool_name=name,
                    description=tool.description or "",
                    score=round(fused[name], 6),
                    bm25_rank=bm25_pos.get(name),
                    vector_rank=vec_pos.get(name),
                    input_schema=tool.input_schema,
                )
            )

        full_tokens = estimate_tool_schema_tokens(all_accessible)
        routed_tokens = estimate_tool_schema_tokens(hit_tools)
        savings_pct = (
            round(((full_tokens - routed_tokens) / full_tokens) * 100.0, 2)
            if full_tokens > 0
            else 0.0
        )
        latency_ms = round((time.perf_counter() - started) * 1000, 3)

        return ToolSearchResponse(
            query=query,
            strategy=eff_strategy,
            latency_ms=latency_ms,
            tokens_full_catalog=full_tokens,
            tokens_returned=routed_tokens,
            token_savings_pct=savings_pct,
            hits=hits,
        )
