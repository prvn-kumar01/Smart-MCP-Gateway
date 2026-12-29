import pytest

from mcp_gateway.api.ws import EventHub


@pytest.mark.asyncio
async def test_event_hub_fanout_and_slow_client_isolation() -> None:
    hub = EventHub(max_queue_per_client=2)
    fast = hub.subscribe()
    slow = hub.subscribe()
    assert hub.subscriber_count == 2

    await hub.broadcast("trace_completed", {"trace_id": "1"})
    await hub.broadcast("trace_completed", {"trace_id": "2"})
    # Fast drains immediately; slow leaves its bounded queue full.
    assert (await fast.get())["data"]["trace_id"] == "1"
    assert (await fast.get())["data"]["trace_id"] == "2"

    # Third event drops ONLY for slow client; fast client still receives it!
    await hub.broadcast("approval_requested", {"id": "ap-1"})
    assert hub.dropped_events == 1
    assert (await fast.get())["type"] == "approval_requested"

    hub.unsubscribe(fast)
    hub.unsubscribe(slow)
    assert hub.subscriber_count == 0
