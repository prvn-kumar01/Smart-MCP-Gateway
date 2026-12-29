"""Async batched trace writer + paginated query repository."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, cast

from mcp_gateway.domain.models import (
    TracePage,
    TraceRecord,
    TraceStatus,
    TraceSummary,
)
from mcp_gateway.storage.db import Database

logger = logging.getLogger(__name__)

_INSERT_SQL = """
INSERT INTO traces (
    trace_id,
    parent_trace_id,
    client_id,
    server_name,
    tool_name,
    raw_tool_name,
    request_json,
    response_json,
    error_json,
    status,
    latency_ms,
    stage_timings_json,
    policy_json,
    guard_json,
    token_estimate,
    is_replay,
    created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _to_row_tuple(record: TraceRecord) -> tuple[object, ...]:
    return (
        record.trace_id,
        record.parent_trace_id,
        record.client_id,
        record.server_name,
        record.tool_name,
        record.raw_tool_name,
        json.dumps(record.request_args, ensure_ascii=False),
        (
            json.dumps(record.response_body, ensure_ascii=False)
            if record.response_body is not None
            else None
        ),
        (
            json.dumps(record.error_body, ensure_ascii=False)
            if record.error_body is not None
            else None
        ),
        record.status,
        record.latency_ms,
        json.dumps(record.stage_timings_ms, ensure_ascii=False),
        (
            json.dumps(record.policy_decision, ensure_ascii=False)
            if record.policy_decision is not None
            else None
        ),
        (
            json.dumps(record.guard_findings, ensure_ascii=False)
            if record.guard_findings is not None
            else None
        ),
        record.token_estimate,
        1 if record.is_replay else 0,
        record.created_at,
    )


class TracesRepository:
    """Buffers trace writes via a bounded asyncio.Queue and serves read queries."""

    def __init__(
        self,
        db: Database,
        *,
        max_queue_size: int = 10_000,
        batch_size: int = 50,
        flush_interval_seconds: float = 0.25,
    ) -> None:
        self._db = db
        self._queue: asyncio.Queue[TraceRecord] = asyncio.Queue(
            maxsize=max_queue_size
        )
        self._batch_size = batch_size
        self._flush_interval = flush_interval_seconds
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.dropped_count: int = 0

    def start(self) -> None:
        """Start the background batch writer task."""
        if self._task is not None:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self._writer_loop(), name="trace-batch-writer"
        )

    def enqueue(self, record: TraceRecord) -> bool:
        """Non-blocking enqueue so logging never stalls live tool calls."""
        try:
            self._queue.put_nowait(record)
            return True
        except asyncio.QueueFull:
            self.dropped_count += 1
            if self.dropped_count == 1 or self.dropped_count % 100 == 0:
                logger.warning(
                    "Trace queue full; dropped %d trace(s) so far.",
                    self.dropped_count,
                )
            return False

    async def flush(self) -> None:
        """Force-write everything currently buffered in memory."""
        batch = self._drain_nowait(limit=None)
        if batch:
            await self._write_batch(batch)

    async def stop(self) -> None:
        """Stop the writer task and flush all remaining traces before returning."""
        self._stop_event.set()
        if self._task is not None:
            await self._task
            self._task = None
        await self.flush()

    async def _writer_loop(self) -> None:
        while not self._stop_event.is_set() or not self._queue.empty():
            batch = await self._collect_batch()
            if batch:
                await self._write_batch(batch)

    async def _collect_batch(self) -> list[TraceRecord]:
        batch = self._drain_nowait(limit=self._batch_size)
        if batch:
            return batch

        try:
            async with asyncio.timeout(self._flush_interval):
                first = await self._queue.get()
        except TimeoutError:
            return []

        batch.append(first)
        batch.extend(self._drain_nowait(limit=self._batch_size - 1))
        return batch

    def _drain_nowait(self, *, limit: int | None) -> list[TraceRecord]:
        items: list[TraceRecord] = []
        while limit is None or len(items) < limit:
            try:
                items.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return items

    async def _write_batch(self, batch: list[TraceRecord]) -> None:
        try:
            await self._db.conn.executemany(
                _INSERT_SQL, [_to_row_tuple(item) for item in batch]
            )
            await self._db.conn.commit()
        except Exception:
            logger.exception("Failed to persist batch of %d traces", len(batch))
            await self._db.conn.rollback()
        finally:
            for _ in batch:
                self._queue.task_done()

    async def insert_now(self, record: TraceRecord) -> None:
        """Write a single trace immediately (used by synchronous replay endpoints)."""
        await self._db.conn.execute(_INSERT_SQL, _to_row_tuple(record))
        await self._db.conn.commit()

    async def get_trace(self, trace_id: str) -> TraceRecord | None:
        """Fetch one full trace record by trace_id."""
        cursor = await self._db.conn.execute(
            "SELECT * FROM traces WHERE trace_id = ?",
            (trace_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None

        return TraceRecord(
            trace_id=str(row["trace_id"]),
            parent_trace_id=(
                str(row["parent_trace_id"]) if row["parent_trace_id"] else None
            ),
            client_id=str(row["client_id"]),
            server_name=str(row["server_name"]) if row["server_name"] else None,
            tool_name=str(row["tool_name"]),
            raw_tool_name=(
                str(row["raw_tool_name"]) if row["raw_tool_name"] else None
            ),
            request_args=json.loads(str(row["request_json"])),
            response_body=(
                json.loads(str(row["response_json"]))
                if row["response_json"] is not None
                else None
            ),
            error_body=(
                json.loads(str(row["error_json"]))
                if row["error_json"] is not None
                else None
            ),
            status=cast(TraceStatus, str(row["status"])),
            latency_ms=float(row["latency_ms"]),
            stage_timings_ms=json.loads(str(row["stage_timings_json"])),
            policy_decision=(
                json.loads(str(row["policy_json"]))
                if row["policy_json"] is not None
                else None
            ),
            guard_findings=(
                json.loads(str(row["guard_json"]))
                if row["guard_json"] is not None
                else None
            ),
            token_estimate=int(row["token_estimate"]),
            is_replay=bool(row["is_replay"]),
            created_at=str(row["created_at"]),
        )

    async def list_traces(
        self,
        *,
        server_name: str | None = None,
        tool_name: str | None = None,
        status: TraceStatus | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> TracePage:
        """Return filtered, paginated trace summaries (newest first)."""
        clauses: list[str] = []
        params: list[Any] = []

        if server_name:
            clauses.append("server_name = ?")
            params.append(server_name)
        if tool_name:
            clauses.append("tool_name = ?")
            params.append(tool_name)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if search:
            like = f"%{search}%"
            clauses.append("(tool_name LIKE ? OR request_json LIKE ?)")
            params.extend([like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        count_cursor = await self._db.conn.execute(
            f"SELECT COUNT(*) AS cnt FROM traces {where_sql}",
            params,
        )
        count_row = await count_cursor.fetchone()
        total = int(count_row["cnt"]) if count_row is not None else 0

        list_cursor = await self._db.conn.execute(
            f"""
            SELECT trace_id, parent_trace_id, client_id, server_name, tool_name,
                   status, latency_ms, token_estimate, is_replay, created_at
            FROM traces
            {where_sql}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )
        rows = await list_cursor.fetchall()
        items = [
            TraceSummary(
                trace_id=str(row["trace_id"]),
                parent_trace_id=(
                    str(row["parent_trace_id"]) if row["parent_trace_id"] else None
                ),
                client_id=str(row["client_id"]),
                server_name=str(row["server_name"]) if row["server_name"] else None,
                tool_name=str(row["tool_name"]),
                status=cast(TraceStatus, str(row["status"])),
                latency_ms=float(row["latency_ms"]),
                token_estimate=int(row["token_estimate"]),
                is_replay=bool(row["is_replay"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]
        return TracePage(items=items, total=total, limit=limit, offset=offset)
