from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from backend.app.schemas import ChangeEventOut

logger = logging.getLogger(__name__)


def sanitize_event_payload(payload: dict[str, object], role: str) -> dict[str, object]:
    """Strip previous-price diff metadata for viewer clients."""
    if role == "admin":
        return dict(payload)
    return {
        key: value
        for key, value in payload.items()
        if key not in ("previous_price_paise", "previous_price_formatted")
    }


@dataclass(eq=False)
class WebSocketClient:
    websocket: WebSocket
    session_id: str | None
    user_id: int | None
    role: str


class ConnectionManager:
    """In-memory broadcast hub (single-worker FastAPI process)."""

    def __init__(self) -> None:
        self._clients: set[WebSocketClient] = set()
        self._lock = asyncio.Lock()

    async def register(self, client: WebSocketClient) -> None:
        async with self._lock:
            self._clients.add(client)

    async def unregister(self, client: WebSocketClient) -> None:
        async with self._lock:
            self._clients.discard(client)

    async def active_count(self) -> int:
        async with self._lock:
            return len(self._clients)

    async def broadcast_event(self, event: ChangeEventOut) -> None:
        async with self._lock:
            snapshot = list(self._clients)

        dead: list[WebSocketClient] = []
        for client in snapshot:
            message = {
                "type": "event",
                "event": {
                    "revision": event.revision,
                    "event_type": event.event_type,
                    "entity_type": event.entity_type,
                    "entity_id": event.entity_id,
                    "payload": sanitize_event_payload(event.payload, client.role),
                    "created_at": event.created_at,
                },
            }
            try:
                await client.websocket.send_json(message)
            except (WebSocketDisconnect, RuntimeError, OSError) as exc:
                logger.debug(
                    "Dropping disconnected WebSocket client (session=%s): %s",
                    client.session_id or "anonymous",
                    exc,
                )
                dead.append(client)

        if dead:
            async with self._lock:
                for client in dead:
                    self._clients.discard(client)

    async def disconnect_session(self, session_id: str) -> int:
        if not session_id:
            return 0
        async with self._lock:
            targets = [c for c in self._clients if c.session_id == session_id]
            for target in targets:
                self._clients.discard(target)

        for target in targets:
            try:
                await target.websocket.close(code=4401, reason="Session revoked")
            except (WebSocketDisconnect, RuntimeError, OSError) as exc:
                logger.debug(
                    "WebSocket close failed during revoke (session=%s): %s",
                    target.session_id,
                    exc,
                )
        return len(targets)