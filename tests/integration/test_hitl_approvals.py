import asyncio
from pathlib import Path

import pytest
from mcp import types

from mcp_gateway.domain.errors import (
    ApprovalDeniedError,
    ApprovalTimeoutError,
    ConflictError,
)
from mcp_gateway.domain.models import ApprovalRecord, PolicyDecision
from mcp_gateway.mcp_layer.upstream import UpstreamManager
from mcp_gateway.pipeline.hitl import ApprovalManager, sign_webhook_payload
from mcp_gateway.pipeline.policy import PolicyEngine, PolicyRuleConfig
from mcp_gateway.pipeline.runner import CallPipeline
from mcp_gateway.storage.approvals_repo import ApprovalsRepository
from mcp_gateway.storage.db import Database
from mcp_gateway.storage.traces_repo import TracesRepository


class _CountingUpstreams(UpstreamManager):
    def __init__(self) -> None:
        super().__init__([])
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, object] | None = None,
    ) -> types.CallToolResult:
        self.calls.append((server_name, tool_name, arguments or {}))
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="executed")]
        )


def test_hmac_webhook_signature_is_deterministic_and_sensitive() -> None:
    sig1 = sign_webhook_payload("secret", b'{"id":"1"}')
    sig2 = sign_webhook_payload("secret", b'{"id":"1"}')
    sig3 = sign_webhook_payload("wrong", b'{"id":"1"}')
    assert sig1.startswith("sha256=")
    assert sig1 == sig2
    assert sig1 != sig3


async def _wait_for_pending(
    repo: ApprovalsRepository,
) -> ApprovalRecord:
    for _ in range(50):
        pending = await repo.list_approvals(status="pending")
        if pending:
            return pending[0]
        await asyncio.sleep(0.02)
    raise AssertionError("No pending approval appeared in time.")


@pytest.mark.asyncio
async def test_hitl_approve_deny_timeout_race_cancel_and_recovery(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "hitl.db")
    await db.connect()
    traces = TracesRepository(db, flush_interval_seconds=0.05)
    traces.start()
    repo = ApprovalsRepository(db)
    hitl = ApprovalManager(repo, enabled=True, timeout_seconds=5.0)
    upstreams = _CountingUpstreams()
    policy = PolicyEngine(
        rules=[
            PolicyRuleConfig(
                id="escalate-sensitive-note",
                tool_pattern="notes__archive",
                action="escalate",
                risk_level="medium",
                reason="Archive action needs triage.",
            )
        ]
    )
    pipeline = CallPipeline(upstreams, traces, policy_engine=policy, hitl=hitl)

    try:
        # 1. Approve flow unblocks and executes upstream!
        t1 = asyncio.create_task(
            pipeline.execute(
                "danger__execute_sql", {"query": "DELETE FROM users WHERE id = 1"}
            )
        )
        p1 = await _wait_for_pending(repo)
        await hitl.decide(p1.id, approve=True, actor="alice", note="looks safe")
        res1 = await t1
        assert not res1.is_error
        assert len(upstreams.calls) == 1

        # 2. Deny flow blocks upstream execution!
        t2 = asyncio.create_task(
            pipeline.execute(
                "danger__execute_sql", {"query": "DELETE FROM users WHERE id = 2"}
            )
        )
        p2 = await _wait_for_pending(repo)
        await hitl.decide(p2.id, approve=False, actor="bob", note="nope")
        with pytest.raises(ApprovalDeniedError):
            await t2
        assert len(upstreams.calls) == 1

        # 3. Concurrent approve vs deny race -> EXACTLY ONE wins!
        t3 = asyncio.create_task(
            pipeline.execute(
                "danger__execute_sql", {"query": "DELETE FROM users WHERE id = 3"}
            )
        )
        p3 = await _wait_for_pending(repo)
        outcomes = await asyncio.gather(
            hitl.decide(p3.id, approve=True, actor="alice"),
            hitl.decide(p3.id, approve=False, actor="bob"),
            return_exceptions=True,
        )
        conflicts = [o for o in outcomes if isinstance(o, ConflictError)]
        winners = [o for o in outcomes if isinstance(o, ApprovalRecord)]
        assert len(conflicts) == 1
        assert len(winners) == 1
        try:
            await t3
        except ApprovalDeniedError:
            pass

        # 4. Client disconnect cancels pending approval so late approve fails!
        t4 = asyncio.create_task(
            pipeline.execute(
                "danger__execute_sql", {"query": "DELETE FROM users WHERE id = 4"}
            )
        )
        p4 = await _wait_for_pending(repo)
        t4.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t4
        c4 = await repo.get(p4.id)
        assert c4 is not None and c4.status == "cancelled"
        with pytest.raises(ConflictError):
            await hitl.decide(p4.id, approve=True, actor="late-operator")

        # 5. Escalate triage falls back safely into HITL queue!
        t5 = asyncio.create_task(pipeline.execute("notes__archive", {"id": "n1"}))
        p5 = await _wait_for_pending(repo)
        assert p5.triage_summary is not None
        assert "notes__archive" in p5.triage_summary
        await hitl.decide(p5.id, approve=True, actor="alice")
        await t5

        # 6. Timeout fails closed!
        short_hitl = ApprovalManager(repo, enabled=True, timeout_seconds=0.15)
        with pytest.raises(ApprovalTimeoutError) as timeout_exc:
            await short_hitl.request_approval(
                trace_id="tr-timeout",
                client_id="default",
                full_tool_name="danger__execute_sql",
                safe_args={"query": "DELETE FROM x"},
                decision=PolicyDecision(
                    action="require_approval",
                    rule_id="sql-dml-unscoped",
                    reason="No WHERE",
                    risk_level="high",
                ),
            )
        exp = await repo.get(timeout_exc.value.approval_id)
        assert exp is not None and exp.status == "expired"

        # 7. Crash recovery expires orphaned pending rows on startup!
        await repo.create(
            ApprovalRecord(
                id="orphan-1",
                trace_id="tr-orphan",
                client_id="default",
                tool_name="danger__execute_sql",
                request_args={},
                rule_id="sql-dml-unscoped",
                reason="Crash test",
                risk_level="high",
                status="pending",
                expires_at="2099-01-01T00:00:00+00:00",
            )
        )
        expired_count = await hitl.expire_orphaned_pending()
        assert expired_count == 1
        orphan = await repo.get("orphan-1")
        assert orphan is not None and orphan.status == "expired"
    finally:
        await traces.stop()
        await db.close()
