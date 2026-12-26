from pathlib import Path

import pytest

from mcp_gateway.domain.models import TraceRecord, TraceStatus
from mcp_gateway.storage.db import Database
from mcp_gateway.storage.traces_repo import TracesRepository


@pytest.mark.asyncio
async def test_batch_writer_persists_50_concurrent_traces(tmp_path: Path) -> None:
    db_file = tmp_path / "gateway.db"
    db = Database(db_file)
    await db.connect()
    # Second connect must be idempotent (migrations already applied).
    await db.close()
    await db.connect()

    repo = TracesRepository(db, batch_size=10, flush_interval_seconds=0.05)
    repo.start()
    try:
        for i in range(50):
            status: TraceStatus = "timeout" if i % 10 == 0 else "ok"
            accepted = repo.enqueue(
                TraceRecord(
                    trace_id=f"tr-{i:03d}",
                    server_name="notes" if i % 2 == 0 else "math",
                    tool_name="notes__create_note" if i % 2 == 0 else "math__add",
                    request_args={"idx": i},
                    response_body={"ok": True} if status == "ok" else None,
                    status=status,
                    latency_ms=float(i),
                    stage_timings_ms={"decode": 0.1, "upstream": float(i)},
                )
            )
            assert accepted is True
    finally:
        await repo.stop()

    all_page = await repo.list_traces(limit=100, offset=0)
    assert all_page.total == 50
    assert len(all_page.items) == 50
    assert repo.dropped_count == 0

    timeouts = await repo.list_traces(status="timeout")
    assert timeouts.total == 5

    detail = await repo.get_trace("tr-000")
    assert detail is not None
    assert detail.request_args == {"idx": 0}
    assert detail.status == "timeout"

    await db.close()


@pytest.mark.asyncio
async def test_bounded_queue_drops_instead_of_blocking(tmp_path: Path) -> None:
    db = Database(tmp_path / "small.db")
    await db.connect()
    # Do NOT start background writer so queue fills deterministically.
    repo = TracesRepository(db, max_queue_size=2)

    assert repo.enqueue(
        TraceRecord(trace_id="1", tool_name="a__b", status="ok", latency_ms=1.0)
    )
    assert repo.enqueue(
        TraceRecord(trace_id="2", tool_name="a__b", status="ok", latency_ms=1.0)
    )
    assert not repo.enqueue(
        TraceRecord(trace_id="3", tool_name="a__b", status="ok", latency_ms=1.0)
    )
    assert repo.dropped_count == 1
    await db.close()
