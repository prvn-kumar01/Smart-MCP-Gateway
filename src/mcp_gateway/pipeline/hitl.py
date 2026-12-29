"""Human-in-the-Loop (HITL) approval gate with atomic race protection.

Concurrency & safety invariants:
- Conditional SQL UPDATE (``WHERE id = ? AND status = 'pending'``) ensures two
  concurrent approve/deny clicks cannot both win (loser gets 409 ConflictError).
- Timeout fails CLOSED (marks ``expired`` and raises ``ApprovalTimeoutError``).
- Client disconnect / ``CancelledError`` marks ``cancelled`` so a late Approve
  click can never execute a zombie destructive tool call.
- Optional webhook notification signs payloads with HMAC-SHA256.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2

from mcp_gateway.domain.errors import (
    ApprovalDeniedError,
    ApprovalTimeoutError,
    ConflictError,
)
from mcp_gateway.domain.models import (
    ApprovalRecord,
    ApprovalStatus,
    PolicyDecision,
    utc_now_iso,
)
from mcp_gateway.storage.approvals_repo import ApprovalsRepository

logger = logging.getLogger(__name__)

EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


def sign_webhook_payload(secret: str, body: bytes) -> str:
    """Compute ``sha256=<hex>`` HMAC signature for outbound approval webhooks."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class ApprovalManager:
    """Coordinates paused tool calls awaiting human decisions via REST/CLI/UI."""

    def __init__(
        self,
        repo: ApprovalsRepository,
        *,
        enabled: bool = True,
        timeout_seconds: float = 60.0,
        webhook_url: str | None = None,
        webhook_secret: str | None = None,
        event_callback: EventCallback | None = None,
    ) -> None:
        self._repo = repo
        self.enabled = enabled
        self._timeout = timeout_seconds
        self._webhook_url = webhook_url
        self._webhook_secret = webhook_secret
        self._event_callback = event_callback
        self._waiters: dict[str, asyncio.Future[ApprovalRecord]] = {}

    async def expire_orphaned_pending(self) -> int:
        """Startup crash recovery: expire pending rows from any prior process."""
        count = await self._repo.expire_all_pending(decided_at=utc_now_iso())
        if count:
            logger.warning("Expired %d orphaned pending approval(s) on startup.", count)
        return count

    async def request_approval(
        self,
        *,
        trace_id: str,
        client_id: str,
        full_tool_name: str,
        safe_args: dict[str, Any],
        decision: PolicyDecision,
        triage_summary: str | None = None,
    ) -> ApprovalRecord:
        """Persist a pending approval, notify operators, and wait until decided."""
        approval_id = uuid.uuid4().hex[:16]
        now_dt = datetime.now(UTC)
        expires_dt = now_dt + timedelta(seconds=self._timeout)
        record = ApprovalRecord(
            id=approval_id,
            trace_id=trace_id,
            client_id=client_id,
            tool_name=full_tool_name,
            request_args=safe_args,
            rule_id=decision.rule_id,
            reason=decision.reason,
            risk_level=decision.risk_level,
            triage_summary=triage_summary,
            status="pending",
            created_at=now_dt.isoformat(),
            expires_at=expires_dt.isoformat(),
        )
        await self._repo.create(record)

        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalRecord] = loop.create_future()
        self._waiters[approval_id] = future

        await self._emit_event("approval_requested", record.model_dump(mode="json"))
        asyncio.create_task(
            self._send_webhook(record),
            name=f"approval-webhook-{approval_id}",
        )

        try:
            async with asyncio.timeout(self._timeout):
                resolved = await future
        except TimeoutError as exc:
            await self._repo.transition_from_pending(
                approval_id,
                new_status="expired",
                decided_by="system",
                decision_note=f"Timed out after {self._timeout}s.",
                decided_at=utc_now_iso(),
            )
            expired = await self._repo.get(approval_id)
            if expired is not None:
                await self._emit_event(
                    "approval_resolved", expired.model_dump(mode="json")
                )
            raise ApprovalTimeoutError(
                f"Approval {approval_id!r} expired after {self._timeout}s.",
                approval_id=approval_id,
            ) from exc
        except asyncio.CancelledError:
            await asyncio.shield(
                self._repo.transition_from_pending(
                    approval_id,
                    new_status="cancelled",
                    decided_by="system",
                    decision_note="Waiting client disconnected or cancelled request.",
                    decided_at=utc_now_iso(),
                )
            )
            cancelled = await asyncio.shield(self._repo.get(approval_id))
            if cancelled is not None:
                await asyncio.shield(
                    self._emit_event(
                        "approval_resolved", cancelled.model_dump(mode="json")
                    )
                )
            raise
        finally:
            self._waiters.pop(approval_id, None)

        if resolved.status != "approved":
            note_suffix = (
                f" Note: {resolved.decision_note}" if resolved.decision_note else ""
            )
            raise ApprovalDeniedError(
                f"Approval {approval_id!r} was denied by {resolved.decided_by!r}."
                f"{note_suffix}",
                approval_id=approval_id,
                decided_by=resolved.decided_by,
            )
        return resolved

    async def decide(
        self,
        approval_id: str,
        *,
        approve: bool,
        actor: str = "operator",
        note: str = "",
    ) -> ApprovalRecord:
        """Atomically approve or deny a pending request and wake its waiter."""
        existing = await self._repo.get(approval_id)
        if existing is None:
            raise KeyError(f"Approval {approval_id!r} not found.")

        new_status: ApprovalStatus = "approved" if approve else "denied"
        won = await self._repo.transition_from_pending(
            approval_id,
            new_status=new_status,
            decided_by=actor,
            decision_note=note or None,
            decided_at=utc_now_iso(),
        )
        if not won:
            latest = await self._repo.get(approval_id)
            cur = latest.status if latest is not None else "unknown"
            raise ConflictError(
                f"Approval {approval_id!r} is no longer pending (status={cur})."
            )

        updated = await self._repo.get(approval_id)
        assert updated is not None

        waiter = self._waiters.get(approval_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(updated)

        await self._emit_event("approval_resolved", updated.model_dump(mode="json"))
        return updated

    async def _emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._event_callback is None:
            return
        try:
            await self._event_callback(event_type, payload)
        except Exception:
            logger.exception("Approval event callback failed for %s", event_type)

    async def _send_webhook(self, record: ApprovalRecord) -> None:
        if not self._webhook_url:
            return
        body = json.dumps(
            {"event": "approval_requested", "approval": record.model_dump(mode="json")},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._webhook_secret:
            headers["X-Gateway-Signature"] = sign_webhook_payload(
                self._webhook_secret, body
            )
        try:
            async with httpx2.AsyncClient(timeout=5.0) as client:
                await client.post(self._webhook_url, content=body, headers=headers)
        except Exception as exc:
            logger.warning("Failed sending approval webhook: %s", exc)
