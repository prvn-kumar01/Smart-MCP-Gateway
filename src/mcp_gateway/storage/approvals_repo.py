"""SQLite repository for HITL approvals with atomic state transitions."""

from __future__ import annotations

import json
from typing import Any, cast

from mcp_gateway.domain.models import ApprovalRecord, ApprovalStatus, RiskLevel
from mcp_gateway.storage.db import Database


def _row_to_approval(row: Any) -> ApprovalRecord:
    return ApprovalRecord(
        id=str(row["id"]),
        trace_id=str(row["trace_id"]),
        client_id=str(row["client_id"]),
        tool_name=str(row["tool_name"]),
        request_args=json.loads(str(row["request_json"])),
        rule_id=str(row["rule_id"]),
        reason=str(row["reason"]),
        risk_level=cast(RiskLevel, str(row["risk_level"])),
        triage_summary=str(row["triage_summary"]) if row["triage_summary"] else None,
        status=cast(ApprovalStatus, str(row["status"])),
        decided_by=str(row["decided_by"]) if row["decided_by"] else None,
        decision_note=str(row["decision_note"]) if row["decision_note"] else None,
        created_at=str(row["created_at"]),
        expires_at=str(row["expires_at"]),
        decided_at=str(row["decided_at"]) if row["decided_at"] else None,
    )


class ApprovalsRepository:
    """Persists approval requests and guarantees race-free state transitions."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(self, record: ApprovalRecord) -> None:
        await self._db.conn.execute(
            """
            INSERT INTO approvals (
                id, trace_id, client_id, tool_name, request_json,
                rule_id, reason, risk_level, triage_summary,
                status, decided_by, decision_note,
                created_at, expires_at, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.id,
                record.trace_id,
                record.client_id,
                record.tool_name,
                json.dumps(record.request_args, ensure_ascii=False),
                record.rule_id,
                record.reason,
                record.risk_level,
                record.triage_summary,
                record.status,
                record.decided_by,
                record.decision_note,
                record.created_at,
                record.expires_at,
                record.decided_at,
            ),
        )
        await self._db.conn.commit()

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        cursor = await self._db.conn.execute(
            "SELECT * FROM approvals WHERE id = ?",
            (approval_id,),
        )
        row = await cursor.fetchone()
        return _row_to_approval(row) if row is not None else None

    async def list_approvals(
        self,
        *,
        status: ApprovalStatus | None = None,
        limit: int = 50,
    ) -> list[ApprovalRecord]:
        if status is not None:
            cursor = await self._db.conn.execute(
                """
                SELECT * FROM approvals
                WHERE status = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (status, limit),
            )
        else:
            cursor = await self._db.conn.execute(
                "SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        rows = await cursor.fetchall()
        return [_row_to_approval(row) for row in rows]

    async def transition_from_pending(
        self,
        approval_id: str,
        *,
        new_status: ApprovalStatus,
        decided_by: str,
        decision_note: str | None,
        decided_at: str,
    ) -> bool:
        """Atomically move ``pending -> new_status``; returns True iff caller won."""
        cursor = await self._db.conn.execute(
            """
            UPDATE approvals
            SET status = ?, decided_by = ?, decision_note = ?, decided_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (new_status, decided_by, decision_note, decided_at, approval_id),
        )
        await self._db.conn.commit()
        return cursor.rowcount == 1

    async def expire_all_pending(self, *, decided_at: str) -> int:
        """Crash recovery: expire any orphaned pending rows left by a prior run."""
        cursor = await self._db.conn.execute(
            """
            UPDATE approvals
            SET status = 'expired',
                decided_by = 'system',
                decision_note = 'Expired during gateway startup recovery.',
                decided_at = ?
            WHERE status = 'pending'
            """,
            (decided_at,),
        )
        await self._db.conn.commit()
        return max(0, cursor.rowcount)
