"""Real-time WebSocket pub/sub hub with slow-client isolation.

Production patterns:
- Each connected dashboard gets its own bounded ``asyncio.Queue`` so a frozen tab
  drops only its own events and NEVER blocks live MCP routing or other operators.
- Browsers cannot set custom Authorization headers on ``new WebSocket(...)``, so
  auth accepts ``?token=<api_key>`` on handshake and rejects unauthorized clients
  with WebSocket close code ``1008`` (Policy Violation).
- Sends periodic ``{"type": "ping"}`` heartbeats so dropped connections clean up.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, cast

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from mcp_gateway.domain.errors import UnauthorizedError
from mcp_gateway.domain.models import utc_now_iso
from mcp_gateway.pipeline.auth import AuthManager

logger = logging.getLogger(__name__)

router = APIRouter(tags=["events"])


class EventHub:
    """In-memory pub/sub fan-out bus for dashboard live updates."""

    def __init__(self, *, max_queue_per_client: int = 256) -> None:
        self._max_queue = max_queue_per_client
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.dropped_events: int = 0

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=self._max_queue
        )
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        """Non-blocking fan-out to every active WebSocket subscriber."""
        if not self._subscribers:
            return
        message: dict[str, Any] = {
            "type": event_type,
            "timestamp": utc_now_iso(),
            "data": payload,
        }
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                # Slow-client isolation: drop for this tab only, never block others.
                self.dropped_events += 1


@router.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    """Stream gateway events (traces, approvals, schema drift) in real time."""
    auth = cast(AuthManager, websocket.app.state.auth)
    hub = cast(EventHub, websocket.app.state.events)

    token = websocket.query_params.get("token")
    try:
        principal = auth.authenticate(token)
    except UnauthorizedError:
        await websocket.close(code=1008, reason="Unauthorized")
        return

    await websocket.accept()
    queue = hub.subscribe()
    logger.info(
        "Dashboard WS connected (client=%s, active=%d)",
        principal.client_id,
        hub.subscriber_count,
    )

    try:
        await websocket.send_text(
            json.dumps(
                {
                    "type": "connected",
                    "timestamp": utc_now_iso(),
                    "data": {"client_id": principal.client_id},
                }
            )
        )
        while True:
            try:
                async with asyncio.timeout(20.0):
                    event = await queue.get()
                await websocket.send_text(json.dumps(event, ensure_ascii=False))
            except TimeoutError:
                await websocket.send_text(
                    json.dumps({"type": "ping", "timestamp": utc_now_iso()})
                )
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.unsubscribe(queue)
        logger.info("Dashboard WS disconnected (active=%d)", hub.subscriber_count)
