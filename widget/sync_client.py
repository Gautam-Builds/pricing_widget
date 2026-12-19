from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal, Protocol

from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from widget.api_client import (
    ApiError,
    AuthRequiredError,
    ConflictError,
    NetworkError,
    PricingApiClient,
)
from widget.cache import CachedCatalog, LocalPriceCache, utc_now_iso
from widget.config import WidgetConfig
from widget.outbox import OfflineOutbox, OutboxEntry, OutboxSnapshot

logger = logging.getLogger(__name__)


class ConnectionState(str, Enum):
    LIVE = "live"
    SYNCING = "syncing"
    OFFLINE = "offline"


TransportMode = Literal["ws", "polling", "none"]


@dataclass(frozen=True)
class StateUpdate:
    state: ConnectionState
    transport: TransportMode
    detail: str


class WebSocketLike(Protocol):
    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


class _WsProtocolError(Exception):
    pass


class _WsAuthRejected(Exception):
    pass


def _close_code(exc: ConnectionClosed) -> int | None:
    return exc.rcvd.code if exc.rcvd is not None else None


def _default_ws_connector(url: str) -> Any:
    return ws_connect(url, open_timeout=10, ping_interval=None, close_timeout=3)


class SyncController:
    """Keeps local cache synced via WebSocket, REST fallback, and optional Admin outbox."""

    def __init__(
        self,
        config: WidgetConfig,
        api: PricingApiClient,
        cache: LocalPriceCache,
        *,
        outbox: OfflineOutbox | None = None,
        on_state: Callable[[StateUpdate], None] | None = None,
        on_catalog: Callable[[CachedCatalog], None] | None = None,
        on_auth_required: Callable[[str], None] | None = None,
        on_outbox_changed: Callable[[OutboxSnapshot], None] | None = None,
        on_conflict: Callable[[OutboxEntry], None] | None = None,
        on_mutation_error: Callable[[OutboxEntry], None] | None = None,
        ws_connector: Callable[[str], Any] | None = None,
        jitter_fn: Callable[[float], float] | None = None,
        allow_anonymous_fallback: bool = True
    ) -> None:
        self._config = config
        self._api = api
        self._cache = cache
        self._outbox = outbox
        self._on_state = on_state
        self._on_catalog = on_catalog
        self._on_auth_required = on_auth_required
        self._on_outbox_changed = on_outbox_changed
        self._on_conflict = on_conflict
        self._on_mutation_error = on_mutation_error
        self._ws_connector = ws_connector or _default_ws_connector
        self._jitter_fn = jitter_fn or (lambda delay: delay * random.uniform(0.8, 1.2))
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._post_refresh_4401s = 0

        self._allow_anonymous_fallback = allow_anonymous_fallback
        self._reconnect_requested = False
        self._force_snapshot = False

    def _emit_state(self, state: ConnectionState, transport: TransportMode, detail: str) -> None:
        if self._on_state is not None:
            self._on_state(StateUpdate(state=state, transport=transport, detail=detail))

    def _emit_catalog(self, catalog: CachedCatalog | None = None) -> None:
        if self._on_catalog is not None:
            self._on_catalog(catalog or self._cache.load_catalog())

    def _emit_auth_required(self, reason: str) -> None:
        if self._on_auth_required is not None:
            self._on_auth_required(reason)

    def _emit_outbox(self) -> None:
        if self._outbox is not None and self._on_outbox_changed is not None:
            self._on_outbox_changed(self._outbox.snapshot())

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def trigger_sync(self) -> None:
        self._wake_event.set()

    def reconnect(self, *, refresh_snapshot: bool = False) -> None:
        self._reconnect_requested = True
        if refresh_snapshot:
            self._force_snapshot = True
        self._wake_event.set()

    async def _sleep_interruptible(self, seconds: float) -> None:
        if self._wake_event.is_set() and not self._stop_event.is_set():
            self._wake_event.clear()
            return
        self._wake_event.clear()
        if self._stop_event.is_set():
            return
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=max(0.0, seconds))
        except TimeoutError:
            return

    def _backoff_delay(self, attempt: int) -> float:
        raw = min(
            self._config.reconnect_max_seconds,
            self._config.reconnect_initial_seconds * (2 ** max(0, attempt)),
        )
        return float(self._jitter_fn(raw))

    async def _dispatch_outbox_entry(self, entry: OutboxEntry) -> dict[str, Any]:
        payload = entry.payload
        op = entry.op_type
        if op == "price_updated":
            return await self._api.update_item_price(
                int(payload["item_id"]),
                price_paise=int(payload["price_paise"]),
                expected_version=int(payload["expected_version"]),
                mutation_id=entry.mutation_id,
            )
        if op == "category_created":
            return await self._api.create_category(
                name=str(payload["name"]),
                sort_order=int(payload.get("sort_order", 0)),
                mutation_id=entry.mutation_id,
            )
        if op == "category_updated":
            return await self._api.update_category(
                int(payload["category_id"]),
                expected_version=int(payload["expected_version"]),
                name=payload.get("name"),
                sort_order=payload.get("sort_order"),
                mutation_id=entry.mutation_id,
            )
        if op == "category_deleted":
            return await self._api.delete_category(
                int(payload["category_id"]),
                expected_version=int(payload["expected_version"]),
                mutation_id=entry.mutation_id,
            )
        if op == "item_created":
            return await self._api.create_item(
                category_id=int(payload["category_id"]),
                name=str(payload["name"]),
                price_paise=int(payload["price_paise"]),
                sort_order=int(payload.get("sort_order", 0)),
                mutation_id=entry.mutation_id,
            )
        if op == "item_updated":
            return await self._api.update_item(
                int(payload["item_id"]),
                expected_version=int(payload["expected_version"]),
                name=payload.get("name"),
                category_id=payload.get("category_id"),
                sort_order=payload.get("sort_order"),
                mutation_id=entry.mutation_id,
            )
        if op == "item_deleted":
            return await self._api.delete_item(
                int(payload["item_id"]),
                expected_version=int(payload["expected_version"]),
                mutation_id=entry.mutation_id,
            )
        raise ApiError(f"Unsupported queued operation: {op}", code="unsupported_op")

    def _extract_new_version(self, result: dict[str, Any]) -> int | None:
        item = result.get("item")
        if isinstance(item, dict) and "version" in item:
            return int(item["version"])
        category = result.get("category")
        if isinstance(category, dict) and "version" in category:
            return int(category["version"])
        return None

    async def drain_outbox(self) -> int:
        """Send all unblocked pending mutations in FIFO order. Returns committed count."""
        if self._outbox is None:
            return 0
        session = self._api.current_session()
        if session is None or session.role != "admin":
            return 0

        committed = 0
        while not self._stop_event.is_set():
            entry = self._outbox.next_drainable()
            if entry is None:
                break

            self._outbox.mark_attempt(entry.id)
            try:
                result = await self._dispatch_outbox_entry(entry)
            except AuthRequiredError:
                raise
            except NetworkError:
                self._emit_outbox()
                raise
            except ConflictError as exc:
                if exc.code == "version_conflict" and exc.current is not None:
                    marked = self._outbox.mark_conflict(
                        entry.id,
                        code=exc.code,
                        message=exc.message,
                        server_current=exc.current,
                    )
                    self._emit_outbox()
                    if marked is not None and self._on_conflict is not None:
                        self._on_conflict(marked)
                else:
                    marked = self._outbox.mark_error(
                        entry.id,
                        code=exc.code,
                        message=exc.message,
                    )
                    self._emit_outbox()
                    if marked is not None and self._on_mutation_error is not None:
                        self._on_mutation_error(marked)
                continue
            except ApiError as exc:
                marked = self._outbox.mark_error(
                    entry.id,
                    code=exc.code,
                    message=exc.message,
                )
                self._emit_outbox()
                if marked is not None and self._on_mutation_error is not None:
                    self._on_mutation_error(marked)
                continue

            new_version = self._extract_new_version(result)
            self._outbox.mark_succeeded(entry.id, new_version=new_version)
            committed += 1

            event = result.get("event")
            if isinstance(event, dict) and not result.get("replayed", False):
                applied = self._cache.apply_events([event], last_synced_at=utc_now_iso())
                if not applied:
                    snapshot = await self._api.fetch_catalog()
                    self._emit_catalog(
                        self._cache.replace_snapshot(snapshot, last_synced_at=utc_now_iso())
                    )
                else:
                    self._emit_catalog()
            else:
                self._emit_catalog(await self.sync_once())

            self._emit_outbox()

        return committed

    async def sync_once(self) -> CachedCatalog:
        """Fetch either delta changes or a full snapshot to align local cache with server."""
        local_rev = self._cache.current_revision()
        if local_rev == 0 or self._force_snapshot:
            snapshot = await self._api.fetch_catalog()
            self._force_snapshot = False
            return self._cache.replace_snapshot(snapshot, last_synced_at=utc_now_iso())

        delta = await self._api.fetch_changes(since=local_rev)
        server_rev = int(delta["current_revision"])
        if server_rev < local_rev:
            snapshot = await self._api.fetch_catalog()
            return self._cache.replace_snapshot(snapshot, last_synced_at=utc_now_iso())

        events = list(delta.get("events", []))
        now = utc_now_iso()
        if not events:
            self._cache.mark_synced(now)
            return self._cache.load_catalog()

        applied = self._cache.apply_events(
            events,
            last_price_update=delta.get("last_price_update"),
            last_synced_at=now,
        )
        if not applied:
            snapshot = await self._api.fetch_catalog()
            return self._cache.replace_snapshot(snapshot, last_synced_at=utc_now_iso())
        return self._cache.load_catalog()

    async def _run_ws_session(self) -> None:
        session = self._api.current_session()
        async with self._ws_connector(self._config.ws_url) as ws:
            if session is not None:
                await ws.send(json.dumps({"type": "auth", "token": session.access_token}))
            else:
                await ws.send(json.dumps({"type": "subscribe"}))
            raw_welcome = await asyncio.wait_for(
                ws.recv(),
                timeout=self._config.ws_auth_timeout_seconds,
            )
            welcome = json.loads(raw_welcome)
            if not isinstance(welcome, dict) or welcome.get("type") != "connected":
                raise _WsProtocolError("Unexpected WebSocket handshake reply.")

            self._post_refresh_4401s = 0
            server_rev = int(welcome.get("revision", 0))
            local_rev = self._cache.current_revision()
            if server_rev != local_rev:
                self._emit_state(ConnectionState.SYNCING, "ws", "Catching up latest prices…")
                if server_rev < local_rev:
                    snapshot = await self._api.fetch_catalog()
                    self._emit_catalog(
                        self._cache.replace_snapshot(snapshot, last_synced_at=utc_now_iso())
                    )
                else:
                    self._emit_catalog(await self.sync_once())
            else:
                self._cache.mark_synced(utc_now_iso())
                self._emit_catalog()

            if self._outbox is not None and self._outbox.next_drainable() is not None:
                self._emit_state(ConnectionState.SYNCING, "ws", "Uploading pending updates…")
                await self.drain_outbox()

            self._emit_state(ConnectionState.LIVE, "ws", "Live (real-time)")

            pong_event = asyncio.Event()
            heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws, pong_event))
            stop_watcher = asyncio.create_task(self._stop_close_watcher(ws))
            recv_task: asyncio.Task[str | bytes] | None = None
            wake_task: asyncio.Task[bool] | None = None
            try:
                while not self._stop_event.is_set():
                    if recv_task is None:
                        recv_task = asyncio.create_task(ws.recv())
                    if wake_task is None:
                        wake_task = asyncio.create_task(self._wake_event.wait())

                    done, _pending = await asyncio.wait(
                        {recv_task, wake_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    if wake_task in done:
                        self._wake_event.clear()
                        wake_task = None
                        if self._stop_event.is_set() or self._reconnect_requested:
                            break
                        self._emit_state(ConnectionState.SYNCING, "ws", "Syncing latest prices…")
                        await self.drain_outbox()
                        self._emit_catalog(await self.sync_once())
                        self._emit_state(ConnectionState.LIVE, "ws", "Live (real-time)")

                    if recv_task in done:
                        raw_msg = recv_task.result()
                        recv_task = None
                        await self._handle_ws_message(raw_msg, pong_event)
            finally:
                for task in (heartbeat_task, stop_watcher, recv_task, wake_task):
                    if task is not None:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, ConnectionClosed, OSError):
                            await task

    async def _stop_close_watcher(self, ws: WebSocketLike) -> None:
        await self._stop_event.wait()
        with contextlib.suppress(OSError, RuntimeError, WebSocketException):
            await ws.close()

    async def _heartbeat_loop(self, ws: WebSocketLike, pong_event: asyncio.Event) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(self._config.heartbeat_interval_seconds)
            if self._stop_event.is_set():
                return
            pong_event.clear()
            await ws.send(json.dumps({"type": "ping"}))
            try:
                await asyncio.wait_for(
                    pong_event.wait(),
                    timeout=self._config.pong_timeout_seconds,
                )
            except TimeoutError:
                logger.warning("WebSocket heartbeat timed out; reconnecting.")
                await ws.close()
                return

    async def _handle_ws_message(self, raw_msg: str | bytes, pong_event: asyncio.Event) -> None:
        msg = json.loads(raw_msg)
        if not isinstance(msg, dict):
            return
        msg_type = msg.get("type")

        if msg_type == "pong":
            pong_event.set()
            server_rev = int(msg.get("revision", self._cache.current_revision()))
            if server_rev != self._cache.current_revision():
                self._emit_catalog(await self.sync_once())
            else:
                self._cache.mark_synced(utc_now_iso())
                self._emit_catalog()
            return

        if msg_type == "event":
            event = msg.get("event")
            if not isinstance(event, dict):
                return
            applied = self._cache.apply_events([event], last_synced_at=utc_now_iso())
            if not applied:
                snapshot = await self._api.fetch_catalog()
                self._emit_catalog(
                    self._cache.replace_snapshot(snapshot, last_synced_at=utc_now_iso())
                )
            else:
                self._emit_catalog()
            return

        if msg_type == "error":
            logger.warning("WebSocket server error: %s", msg.get("message", "unknown"))

    async def run(self) -> None:
        """Main sync loop: instant cache paint, outbox drain, WS live updates, REST fallback."""
        self._emit_catalog()
        self._emit_outbox()
        attempt = 0

        while not self._stop_event.is_set():
            self._reconnect_requested = False
            self._emit_state(ConnectionState.SYNCING, "none", "Connecting to pricing server…")
            rest_failed_exc: NetworkError | ApiError | None = None
            try:
                try:
                    await self.drain_outbox()
                    self._emit_catalog(await self.sync_once())
                except (NetworkError, ApiError) as exc:
                    if not isinstance(exc, AuthRequiredError):
                        rest_failed_exc = exc
                    raise
                await self._run_ws_session()
                attempt = 0
                if self._stop_event.is_set():
                    return
                if self._reconnect_requested:
                    self._reconnect_requested = False
                    continue
                raise _WsProtocolError("WebSocket disconnected unexpectedly.")

            except AuthRequiredError as exc:
                self._emit_auth_required(exc.message)
                if self._allow_anonymous_fallback and self._api.current_session() is None:
                    attempt = 0
                    self._reconnect_requested = False
                    self._force_snapshot = True
                    continue
                self._emit_state(ConnectionState.OFFLINE, "none", "Sign-in required")
                return

            except ConnectionClosed as exc:
                code = _close_code(exc)
                if code == 4401:
                    if await self._handle_ws_auth_rejected():
                        attempt = 0
                        continue
                    return
                logger.info("WebSocket closed (code=%s); falling back to polling.", code)

            except (
                OSError,
                TimeoutError,
                WebSocketException,
                _WsProtocolError,
                _WsAuthRejected,
                ValueError,
                NetworkError,
                ApiError,
            ) as exc:
                logger.info("Sync transport interrupted (%s); checking REST fallback.", exc)

            if self._stop_event.is_set():
                return

            if rest_failed_exc is not None:
                logger.debug("Initial REST sync failed: %s", rest_failed_exc)
                self._emit_state(
                    ConnectionState.OFFLINE,
                    "none",
                    "Offline — server unreachable",
                )
                wait_s = self._backoff_delay(attempt)
            else:
                try:
                    await self.drain_outbox()
                    self._emit_catalog(await self.sync_once())
                    self._emit_state(
                        ConnectionState.LIVE,
                        "polling",
                        "Connected (polling fallback)",
                    )
                    wait_s = min(self._config.poll_interval_seconds, self._backoff_delay(attempt))
                except AuthRequiredError as exc:
                    self._emit_auth_required(exc.message)
                    if self._allow_anonymous_fallback and self._api.current_session() is None:
                        attempt = 0
                        self._reconnect_requested = False
                        self._force_snapshot = True
                        continue
                    self._emit_state(ConnectionState.OFFLINE, "none", "Sign-in required")
                    return
                except (NetworkError, ApiError) as exc:
                    logger.debug("REST fallback failed: %s", exc)
                    self._emit_state(
                        ConnectionState.OFFLINE,
                        "none",
                        "Offline — server unreachable",
                    )
                    wait_s = self._backoff_delay(attempt)

            attempt = min(attempt + 1, 8)
            await self._sleep_interruptible(wait_s)

    async def _handle_ws_auth_rejected(self) -> bool:
        if self._post_refresh_4401s >= 1:
            if self._allow_anonymous_fallback and self._api.current_session() is None:
                self._emit_auth_required("Session expired or revoked. Editing has been locked.")
                self._post_refresh_4401s = 0
                self._force_snapshot = True
                return True
            self._emit_state(ConnectionState.OFFLINE, "none", "Sign-in required")
            self._emit_auth_required("Session expired or revoked. Please sign in again.")
            return False

        self._post_refresh_4401s += 1
        session = self._api.current_session()
        if session is None:
            self._post_refresh_4401s = 0
            return True
        try:
            await self._api.refresh(failed_access_token=session.access_token)
            return True
        except AuthRequiredError as exc:
            self._emit_auth_required(exc.message)
            if self._allow_anonymous_fallback and self._api.current_session() is None:
                self._post_refresh_4401s = 0
                self._force_snapshot = True
                return True
            self._emit_state(ConnectionState.OFFLINE, "none", "Sign-in required")
            return False
        except (NetworkError, ApiError):
            self._emit_state(
                ConnectionState.OFFLINE,
                "none",
                "Offline — unable to refresh session",
            )
            await self._sleep_interruptible(self._backoff_delay(0))
            return True