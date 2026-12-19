from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from widget.api_client import AuthRequiredError, NetworkError
from widget.cache import CachedCatalog, LocalPriceCache
from widget.config import WidgetConfig
from widget.platform import StoredSession
from widget.sync_client import ConnectionState, StateUpdate, SyncController


def _make_session(token: str = "acc-1") -> StoredSession:
    return StoredSession(
        access_token=token,
        refresh_token="ref-1",
        user_id=2,
        username="viewer1",
        display_name="Sales 1",
        role="viewer",
        server_url="http://test.local",
    )


def _snapshot(rev: int = 1, price_paise: int = 84550) -> dict[str, Any]:
    return {
        "revision": rev,
        "last_price_update": "2026-12-19T05:00:00+00:00",
        "categories": [
            {
                "id": 1,
                "name": "Type 2",
                "sort_order": 0,
                "version": 1,
                "updated_at": "2026-12-19T05:00:00+00:00",
                "items": [
                    {
                        "id": 10,
                        "category_id": 1,
                        "name": "Copper Flat",
                        "current_price_paise": price_paise,
                        "previous_price_paise": None,
                        "sort_order": 0,
                        "version": 1,
                        "price_updated_at": "2026-12-19T05:00:00+00:00",
                        "updated_at": "2026-12-19T05:00:00+00:00",
                        "updated_by": 1,
                    }
                ],
            }
        ],
    }


class FakeApi:
    def __init__(self, snapshot_data: dict[str, Any]) -> None:
        self.session: StoredSession | None = _make_session()
        self.snapshot_data = snapshot_data
        self.changes_responses: list[dict[str, Any] | Exception] = []
        self.refresh_calls = 0
        self.refresh_error: Exception | None = None
        self.catalog_calls = 0

    def current_session(self) -> StoredSession | None:
        return self.session

    async def fetch_catalog(self) -> dict[str, Any]:
        self.catalog_calls += 1
        return self.snapshot_data

    async def fetch_changes(self, since: int) -> dict[str, Any]:
        if self.changes_responses:
            nxt = self.changes_responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return {
            "current_revision": self.snapshot_data["revision"],
            "last_price_update": self.snapshot_data["last_price_update"],
            "since": since,
            "events": [],
        }

    async def refresh(self, *, failed_access_token: str | None = None) -> StoredSession:
        del failed_access_token
        self.refresh_calls += 1
        if self.refresh_error is not None:
            self.session = None
            raise self.refresh_error
        self.session = _make_session(token="acc-refreshed")
        return self.session


class FakeWs:
    def __init__(self, incoming: list[dict[str, Any] | Exception]) -> None:
        self.sent: list[dict[str, Any]] = []
        self._queue: asyncio.Queue[dict[str, Any] | Exception] = asyncio.Queue()
        for item in incoming:
            self._queue.put_nowait(item)
        self.closed = False

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def recv(self) -> str:
        item = await self._queue.get()
        if isinstance(item, Exception):
            raise item
        return json.dumps(item)

    async def close(self) -> None:
        self.closed = True
        self._queue.put_nowait(ConnectionClosedError(Close(1000, "closed"), None))


async def test_ws_live_event_and_gap_triggers_full_snapshot(tmp_path: Path) -> None:
    cache = LocalPriceCache(tmp_path / "cache.db")
    api = FakeApi(_snapshot(rev=1, price_paise=84550))
    states: list[StateUpdate] = []
    catalogs: list[CachedCatalog] = []
    updated_event = {
        "type": "event",
        "event": {
            "revision": 2,
            "event_type": "price_updated",
            "payload": {
                "id": 10,
                "category_id": 1,
                "name": "Copper Flat",
                "current_price_paise": 85000,
                "previous_price_paise": None,
                "sort_order": 0,
                "version": 2,
                "price_updated_at": "2026-12-19T06:00:00+00:00",
                "updated_at": "2026-12-19T06:00:00+00:00",
                "updated_by": 1,
            },
        },
    }
    gap_event = {
        "type": "event",
        "event": {"revision": 9, "event_type": "item_deleted", "payload": {"id": 10}},
    }
    ws = FakeWs(
        [
            {"type": "connected", "revision": 1},
            updated_event,
            gap_event,
        ]
    )

    @asynccontextmanager
    async def connector(_url: str):
        yield ws

    def on_catalog(cat: CachedCatalog) -> None:
        catalogs.append(cat)
        if cat.revision == 2:
            api.snapshot_data = _snapshot(rev=9, price_paise=91025)
        elif cat.revision == 9:
            controller.stop()

    controller = SyncController(
        WidgetConfig(server_url="http://test.local", data_dir=tmp_path),
        api,  # type: ignore[arg-type]
        cache,
        on_state=states.append,
        on_catalog=on_catalog,
        ws_connector=connector,
        jitter_fn=lambda d: 0.01,
    )
    await controller.run()

    assert ws.sent[0] == {"type": "auth", "token": "acc-1"}
    assert any(s.state == ConnectionState.LIVE and s.transport == "ws" for s in states)
    assert cache.current_revision() == 9
    assert cache.load_catalog().categories[0].items[0].current_price_formatted == "₹910.25"
    assert api.catalog_calls == 2  # initial + gap heal


async def test_ws_blocked_uses_polling_fallback_then_offline_on_rest_error(tmp_path: Path) -> None:
    cache = LocalPriceCache(tmp_path / "cache.db")
    cache.replace_snapshot(_snapshot(rev=1, price_paise=84550))
    api = FakeApi(_snapshot(rev=1, price_paise=84550))
    api.changes_responses = [
        {"current_revision": 1, "last_price_update": None, "events": []},  # initial sync
        {
            "current_revision": 2,
            "last_price_update": "2026-12-19T06:00:00+00:00",
            "events": [
                {
                    "revision": 2,
                    "event_type": "price_updated",
                    "payload": {
                        "id": 10,
                        "category_id": 1,
                        "name": "Copper Flat",
                        "current_price_paise": 86050,
                        "previous_price_paise": None,
                        "sort_order": 0,
                        "version": 2,
                        "price_updated_at": "2026-12-19T06:00:00+00:00",
                        "updated_at": "2026-12-19T06:00:00+00:00",
                        "updated_by": 1,
                    },
                }
            ],
        },
        NetworkError("offline"),
    ]
    states: list[StateUpdate] = []

    @asynccontextmanager
    async def broken_ws(_url: str):
        raise OSError("proxy blocked websocket")
        yield  # pragma: no cover

    def on_state(update: StateUpdate) -> None:
        states.append(update)
        if update.state == ConnectionState.OFFLINE:
            controller.stop()

    controller = SyncController(
        WidgetConfig(
            server_url="http://test.local",
            data_dir=tmp_path,
            poll_interval_seconds=0.01,
            reconnect_initial_seconds=0.01,
        ),
        api,  # type: ignore[arg-type]
        cache,
        on_state=on_state,
        ws_connector=broken_ws,
        jitter_fn=lambda d: 0.01,
    )
    await controller.run()

    assert any(s.state == ConnectionState.LIVE and s.transport == "polling" for s in states)
    assert any(s.state == ConnectionState.OFFLINE for s in states)
    assert cache.load_catalog().categories[0].items[0].current_price_formatted == "₹860.50"


async def test_ws_4401_triggers_refresh_and_stops_when_revoked(tmp_path: Path) -> None:
    cache = LocalPriceCache(tmp_path / "cache.db")
    api = FakeApi(_snapshot(rev=1))
    api.refresh_error = AuthRequiredError("Revoked")
    auth_reasons: list[str] = []

    @asynccontextmanager
    async def rejecting_ws(_url: str):
        yield FakeWs([ConnectionClosedError(Close(4401, "revoked"), None)])

    controller = SyncController(
        WidgetConfig(server_url="http://test.local", data_dir=tmp_path),
        api,  # type: ignore[arg-type]
        cache,
        on_auth_required=auth_reasons.append,
        ws_connector=rejecting_ws,
        allow_anonymous_fallback=False,
    )
    await controller.run()

    assert api.refresh_calls == 1
    assert len(auth_reasons) == 1
    assert "Revoked" in auth_reasons[0]


async def test_anonymous_ws_subscribes_without_session(tmp_path: Path) -> None:
    cache = LocalPriceCache(tmp_path / "cache.db")
    api = FakeApi(_snapshot(rev=1, price_paise=84550))
    api.session = None
    states: list[StateUpdate] = []
    ws = FakeWs([{"type": "connected", "mode": "viewer", "revision": 1}])

    @asynccontextmanager
    async def connector(_url: str):
        yield ws

    def on_state(update: StateUpdate) -> None:
        states.append(update)
        if update.state == ConnectionState.LIVE:
            controller.stop()

    controller = SyncController(
        WidgetConfig(server_url="http://test.local", data_dir=tmp_path),
        api,  # type: ignore[arg-type]
        cache,
        on_state=on_state,
        ws_connector=connector,
        jitter_fn=lambda d: 0.01,
    )
    await controller.run()

    assert ws.sent[0] == {"type": "subscribe"}
    assert any(s.state == ConnectionState.LIVE and s.transport == "ws" for s in states)


async def test_revoked_editor_ws_falls_back_to_anonymous_live(tmp_path: Path) -> None:
    cache = LocalPriceCache(tmp_path / "cache.db")
    api = FakeApi(_snapshot(rev=1, price_paise=84550))
    api.refresh_error = AuthRequiredError("Session revoked")
    auth_reasons: list[str] = []
    states: list[StateUpdate] = []
    sent_handshakes: list[dict[str, Any]] = []

    ws_reject = FakeWs([ConnectionClosedError(Close(4401, "revoked"), None)])
    ws_anon = FakeWs([{"type": "connected", "mode": "viewer", "revision": 1}])
    ws_queue = [ws_reject, ws_anon]

    @asynccontextmanager
    async def connector(_url: str):
        ws = ws_queue.pop(0)
        try:
            yield ws
        finally:
            if ws.sent:
                sent_handshakes.append(ws.sent[0])

    def on_state(update: StateUpdate) -> None:
        states.append(update)
        if update.state == ConnectionState.LIVE:
            controller.stop()

    controller = SyncController(
        WidgetConfig(server_url="http://test.local", data_dir=tmp_path),
        api,  # type: ignore[arg-type]
        cache,
        on_state=on_state,
        on_auth_required=auth_reasons.append,
        ws_connector=connector,
        jitter_fn=lambda d: 0.01,
    )
    await controller.run()

    assert api.refresh_calls == 1
    assert len(auth_reasons) == 1
    assert "revoked" in auth_reasons[0].lower()
    assert sent_handshakes == [
        {"type": "auth", "token": "acc-1"},
        {"type": "subscribe"},
    ]
    assert any(s.state == ConnectionState.LIVE and s.transport == "ws" for s in states)