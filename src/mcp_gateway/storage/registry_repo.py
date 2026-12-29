"""SQLite repository for pinned tool schemas and immutable drift audit events."""

from __future__ import annotations

import json
from typing import Any, cast

from mcp_gateway.domain.models import (
    SchemaEventRecord,
    SchemaEventType,
    SchemaStatus,
    ToolSchemaRecord,
)
from mcp_gateway.storage.db import Database


def _row_to_schema(row: Any) -> ToolSchemaRecord:
    return ToolSchemaRecord(
        tool_name=str(row["tool_name"]),
        server_name=str(row["server_name"]),
        raw_tool_name=str(row["raw_tool_name"]),
        canonical_hash=str(row["canonical_hash"]),
        pinned_hash=str(row["pinned_hash"]),
        status=cast(SchemaStatus, str(row["status"])),
        schema_snapshot=json.loads(str(row["schema_json"])),
        pinned_snapshot=json.loads(str(row["pinned_json"])),
        diff_lines=json.loads(str(row["diff_json"])),
        suspicious_unicode=json.loads(str(row["unicode_json"])),
        first_seen_at=str(row["first_seen_at"]),
        last_seen_at=str(row["last_seen_at"]),
        approved_at=str(row["approved_at"]) if row["approved_at"] else None,
        approved_by=str(row["approved_by"]) if row["approved_by"] else None,
    )


class SchemaRegistryRepository:
    """Persists tool schema snapshots, pin state, and append-only audit events."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get_tool(self, tool_name: str) -> ToolSchemaRecord | None:
        cursor = await self._db.conn.execute(
            "SELECT * FROM tool_schemas WHERE tool_name = ?",
            (tool_name,),
        )
        row = await cursor.fetchone()
        return _row_to_schema(row) if row is not None else None

    async def list_tools(
        self,
        *,
        status: SchemaStatus | None = None,
        server_name: str | None = None,
    ) -> list[ToolSchemaRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if server_name is not None:
            clauses.append("server_name = ?")
            params.append(server_name)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = await self._db.conn.execute(
            f"SELECT * FROM tool_schemas {where_sql} ORDER BY tool_name ASC",
            params,
        )
        rows = await cursor.fetchall()
        return [_row_to_schema(row) for row in rows]

    async def get_quarantined_names(self) -> set[str]:
        cursor = await self._db.conn.execute(
            "SELECT tool_name FROM tool_schemas WHERE status = 'quarantined'"
        )
        rows = await cursor.fetchall()
        return {str(row["tool_name"]) for row in rows}

    async def upsert_tool(self, record: ToolSchemaRecord) -> None:
        await self._db.conn.execute(
            """
            INSERT INTO tool_schemas (
                tool_name, server_name, raw_tool_name, canonical_hash, pinned_hash,
                status, schema_json, pinned_json, diff_json, unicode_json,
                first_seen_at, last_seen_at, approved_at, approved_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tool_name) DO UPDATE SET
                canonical_hash = excluded.canonical_hash,
                pinned_hash    = excluded.pinned_hash,
                status         = excluded.status,
                schema_json    = excluded.schema_json,
                pinned_json    = excluded.pinned_json,
                diff_json      = excluded.diff_json,
                unicode_json   = excluded.unicode_json,
                last_seen_at   = excluded.last_seen_at,
                approved_at    = excluded.approved_at,
                approved_by    = excluded.approved_by
            """,
            (
                record.tool_name,
                record.server_name,
                record.raw_tool_name,
                record.canonical_hash,
                record.pinned_hash,
                record.status,
                json.dumps(record.schema_snapshot, ensure_ascii=False),
                json.dumps(record.pinned_snapshot, ensure_ascii=False),
                json.dumps(record.diff_lines, ensure_ascii=False),
                json.dumps(record.suspicious_unicode, ensure_ascii=False),
                record.first_seen_at,
                record.last_seen_at,
                record.approved_at,
                record.approved_by,
            ),
        )
        await self._db.conn.commit()

    async def insert_event(
        self,
        *,
        tool_name: str,
        event_type: SchemaEventType,
        old_hash: str | None,
        new_hash: str,
        diff_lines: list[str],
        actor: str,
        created_at: str,
    ) -> None:
        await self._db.conn.execute(
            """
            INSERT INTO schema_events (
                tool_name, event_type, old_hash, new_hash, diff_json, actor, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tool_name,
                event_type,
                old_hash,
                new_hash,
                json.dumps(diff_lines, ensure_ascii=False),
                actor,
                created_at,
            ),
        )
        await self._db.conn.commit()

    async def list_events(
        self,
        tool_name: str,
        *,
        limit: int = 50,
    ) -> list[SchemaEventRecord]:
        cursor = await self._db.conn.execute(
            """
            SELECT * FROM schema_events
            WHERE tool_name = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (tool_name, limit),
        )
        rows = await cursor.fetchall()
        return [
            SchemaEventRecord(
                id=int(row["id"]),
                tool_name=str(row["tool_name"]),
                event_type=cast(SchemaEventType, str(row["event_type"])),
                old_hash=str(row["old_hash"]) if row["old_hash"] else None,
                new_hash=str(row["new_hash"]),
                diff_lines=json.loads(str(row["diff_json"])),
                actor=str(row["actor"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]
