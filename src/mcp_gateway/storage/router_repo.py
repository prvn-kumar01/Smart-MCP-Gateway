"""SQLite repository for FTS5 tool search, embedding cache, and eval history."""

from __future__ import annotations

import json
import struct
from typing import Any, cast

from mcp_gateway.domain.models import EvalFailure, EvalRunRecord, RoutingStrategy
from mcp_gateway.storage.db import Database


def pack_vector(vec: list[float]) -> bytes:
    """Pack float32 vector compactly into a SQLite BLOB (4 bytes per dimension)."""
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes) -> list[float]:
    """Unpack a float32 BLOB back into a list of floats."""
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


class RouterRepository:
    """Persists FTS5 BM25 documents, cached embedding BLOBs, and eval runs."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def replace_fts_index(self, docs: list[tuple[str, str]]) -> None:
        """Atomically rebuild the FTS5 index from ``(tool_name, content)`` pairs."""
        await self._db.conn.execute("DELETE FROM tool_fts")
        if docs:
            await self._db.conn.executemany(
                "INSERT INTO tool_fts (tool_name, content) VALUES (?, ?)",
                docs,
            )
        await self._db.conn.commit()

    async def search_bm25(self, fts_query: str, *, limit: int) -> list[str]:
        """Return matching tool names ordered best-first (most negative bm25)."""
        if not fts_query:
            return []
        cursor = await self._db.conn.execute(
            """
            SELECT tool_name
            FROM tool_fts
            WHERE tool_fts MATCH ?
            ORDER BY bm25(tool_fts) ASC
            LIMIT ?
            """,
            (fts_query, limit),
        )
        rows = await cursor.fetchall()
        return [str(row["tool_name"]) for row in rows]

    async def get_embedding(
        self,
        tool_name: str,
        *,
        schema_hash: str,
        model_name: str,
    ) -> list[float] | None:
        cursor = await self._db.conn.execute(
            """
            SELECT vector_blob FROM tool_embeddings
            WHERE tool_name = ? AND schema_hash = ? AND model_name = ?
            """,
            (tool_name, schema_hash, model_name),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return unpack_vector(bytes(row["vector_blob"]))

    async def upsert_embedding(
        self,
        *,
        tool_name: str,
        schema_hash: str,
        model_name: str,
        vector: list[float],
        updated_at: str,
    ) -> None:
        await self._db.conn.execute(
            """
            INSERT INTO tool_embeddings (
                tool_name, schema_hash, model_name, dim, vector_blob, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(tool_name) DO UPDATE SET
                schema_hash = excluded.schema_hash,
                model_name  = excluded.model_name,
                dim         = excluded.dim,
                vector_blob = excluded.vector_blob,
                updated_at  = excluded.updated_at
            """,
            (
                tool_name,
                schema_hash,
                model_name,
                len(vector),
                pack_vector(vector),
                updated_at,
            ),
        )
        await self._db.conn.commit()

    async def save_eval_run(self, run: EvalRunRecord) -> EvalRunRecord:
        cursor = await self._db.conn.execute(
            """
            INSERT INTO eval_runs (
                strategy, k, query_count, catalog_size,
                recall_at_k, precision_at_k, mrr,
                avg_latency_ms, p95_latency_ms,
                avg_full_tokens, avg_routed_tokens, token_savings_pct,
                failures_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.strategy,
                run.k,
                run.query_count,
                run.catalog_size,
                run.recall_at_k,
                run.precision_at_k,
                run.mrr,
                run.avg_latency_ms,
                run.p95_latency_ms,
                run.avg_full_tokens,
                run.avg_routed_tokens,
                run.token_savings_pct,
                json.dumps(
                    [f.model_dump(mode="json") for f in run.failures],
                    ensure_ascii=False,
                ),
                run.created_at,
            ),
        )
        await self._db.conn.commit()
        return run.model_copy(update={"id": cursor.lastrowid})

    async def list_eval_runs(self, *, limit: int = 20) -> list[EvalRunRecord]:
        cursor = await self._db.conn.execute(
            "SELECT * FROM eval_runs ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        results: list[EvalRunRecord] = []
        for row in rows:
            raw_failures: list[dict[str, Any]] = json.loads(str(row["failures_json"]))
            results.append(
                EvalRunRecord(
                    id=int(row["id"]),
                    strategy=cast(RoutingStrategy, str(row["strategy"])),
                    k=int(row["k"]),
                    query_count=int(row["query_count"]),
                    catalog_size=int(row["catalog_size"]),
                    recall_at_k=float(row["recall_at_k"]),
                    precision_at_k=float(row["precision_at_k"]),
                    mrr=float(row["mrr"]),
                    avg_latency_ms=float(row["avg_latency_ms"]),
                    p95_latency_ms=float(row["p95_latency_ms"]),
                    avg_full_tokens=int(row["avg_full_tokens"]),
                    avg_routed_tokens=int(row["avg_routed_tokens"]),
                    token_savings_pct=float(row["token_savings_pct"]),
                    failures=[EvalFailure.model_validate(f) for f in raw_failures],
                    created_at=str(row["created_at"]),
                )
            )
        return results
