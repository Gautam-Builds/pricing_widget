from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

from PySide6.QtCore import QObject, Signal

from widget.api_client import ApiError, AuthRequiredError, NetworkError, PricingApiClient
from widget.cache import LocalPriceCache
from widget.config import WidgetConfig
from widget.outbox import OfflineOutbox, OutboxSnapshot
from widget.platform import TokenStore
from widget.sync_client import SyncController

logger = logging.getLogger(__name__)


class SyncBridge(QObject):
    """Runs SyncController and admin REST calls on one asyncio loop bridged to Qt signals."""

    state_changed = Signal(object)     # StateUpdate
    catalog_updated = Signal(object)   # CachedCatalog
    outbox_changed = Signal(object)    # OutboxSnapshot
    conflict_detected = Signal(object) # OutboxEntry
    mutation_error = Signal(object)    # OutboxEntry
    history_loaded = Signal(object)    # dict (HistoryResponseOut payload)
    history_failed = Signal(str)
    auth_required = Signal(str)

    def __init__(
        self,
        config: WidgetConfig,
        token_store: TokenStore,
        cache: LocalPriceCache,
        *,
        outbox: OfflineOutbox | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._token_store = token_store
        self._cache = cache
        self._outbox = outbox
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._controller: SyncController | None = None
        self._api: PricingApiClient | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run_thread,
            name="pricing-sync-loop",
            daemon=True,
        )
        self._thread.start()

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._async_entry())
        except Exception:
            logger.exception("Background sync loop terminated unexpectedly.")
        finally:
            loop.close()
            self._loop = None

    async def _async_entry(self) -> None:
        api = PricingApiClient(self._config, self._token_store)
        controller = SyncController(
            self._config,
            api,
            self._cache,
            outbox=self._outbox,
            on_state=self.state_changed.emit,
            on_catalog=self.catalog_updated.emit,
            on_auth_required=self.auth_required.emit,
            on_outbox_changed=self.outbox_changed.emit,
            on_conflict=self.conflict_detected.emit,
            on_mutation_error=self.mutation_error.emit,
        )
        self._api = api
        self._controller = controller
        try:
            await controller.run()
        finally:
            await api.aclose()
            self._api = None
            self._controller = None

    def _emit_outbox(self) -> None:
        if self._outbox is not None:
            self.outbox_changed.emit(self._outbox.snapshot())

    def outbox_snapshot(self) -> OutboxSnapshot:
        if self._outbox is None:
            return OutboxSnapshot(entries=[])
        return self._outbox.snapshot()

    def trigger_sync(self) -> None:
        if self._loop is not None and self._controller is not None:
            self._loop.call_soon_threadsafe(self._controller.trigger_sync)

    def reconnect(self, *, refresh_snapshot: bool = False) -> None:
        if self._loop is not None and self._controller is not None:
            controller = self._controller
            self._loop.call_soon_threadsafe(
                lambda: controller.reconnect(refresh_snapshot=refresh_snapshot)
            )

    def enqueue_price_update(
        self,
        *,
        item_id: int,
        category_id: int,
        item_name: str,
        price_paise: int,
        expected_version: int,
        previous_price_paise: int | None,
    ) -> None:
        if self._outbox is None:
            return
        self._outbox.enqueue_price_update(
            item_id=item_id,
            category_id=category_id,
            item_name=item_name,
            price_paise=price_paise,
            expected_version=expected_version,
            previous_price_paise=previous_price_paise,
        )
        self._emit_outbox()
        self.trigger_sync()

    def enqueue_create_category(self, *, name: str, sort_order: int = 0) -> None:
        if self._outbox is None:
            return
        self._outbox.enqueue_operation(
            op_type="category_created",
            entity_type="category",
            entity_id=None,
            category_id=None,
            label=name,
            payload={"name": name, "sort_order": sort_order},
        )
        self._emit_outbox()
        self.trigger_sync()

    def enqueue_update_category(
        self,
        *,
        category_id: int,
        expected_version: int,
        label: str,
        name: str | None = None,
        sort_order: int | None = None,
    ) -> None:
        if self._outbox is None:
            return
        payload: dict[str, Any] = {
            "category_id": category_id,
            "expected_version": expected_version,
        }
        if name is not None:
            payload["name"] = name
        if sort_order is not None:
            payload["sort_order"] = sort_order
        self._outbox.enqueue_operation(
            op_type="category_updated",
            entity_type="category",
            entity_id=category_id,
            category_id=category_id,
            label=label,
            payload=payload,
        )
        self._emit_outbox()
        self.trigger_sync()

    def enqueue_delete_category(
        self,
        *,
        category_id: int,
        expected_version: int,
        label: str,
    ) -> None:
        if self._outbox is None:
            return
        self._outbox.enqueue_operation(
            op_type="category_deleted",
            entity_type="category",
            entity_id=category_id,
            category_id=category_id,
            label=label,
            payload={"category_id": category_id, "expected_version": expected_version},
        )
        self._emit_outbox()
        self.trigger_sync()

    def enqueue_create_item(
        self,
        *,
        category_id: int,
        name: str,
        price_paise: int,
        sort_order: int = 0,
    ) -> None:
        if self._outbox is None:
            return
        self._outbox.enqueue_operation(
            op_type="item_created",
            entity_type="item",
            entity_id=None,
            category_id=category_id,
            label=name,
            payload={
                "category_id": category_id,
                "name": name,
                "price_paise": price_paise,
                "sort_order": sort_order,
            },
        )
        self._emit_outbox()
        self.trigger_sync()

    def enqueue_update_item(
        self,
        *,
        item_id: int,
        category_id: int,
        expected_version: int,
        label: str,
        name: str | None = None,
        new_category_id: int | None = None,
        sort_order: int | None = None,
    ) -> None:
        if self._outbox is None:
            return
        payload: dict[str, Any] = {
            "item_id": item_id,
            "expected_version": expected_version,
        }
        if name is not None:
            payload["name"] = name
        if new_category_id is not None:
            payload["category_id"] = new_category_id
        if sort_order is not None:
            payload["sort_order"] = sort_order
        self._outbox.enqueue_operation(
            op_type="item_updated",
            entity_type="item",
            entity_id=item_id,
            category_id=category_id,
            label=label,
            payload=payload,
        )
        self._emit_outbox()
        self.trigger_sync()

    def enqueue_delete_item(
        self,
        *,
        item_id: int,
        category_id: int,
        expected_version: int,
        label: str,
    ) -> None:
        if self._outbox is None:
            return
        self._outbox.enqueue_operation(
            op_type="item_deleted",
            entity_type="item",
            entity_id=item_id,
            category_id=category_id,
            label=label,
            payload={"item_id": item_id, "expected_version": expected_version},
        )
        self._emit_outbox()
        self.trigger_sync()

    def resolve_conflict_keep_server(self, entry_id: int) -> None:
        if self._outbox is None:
            return
        self._outbox.discard(entry_id)
        self._emit_outbox()
        self.trigger_sync()

    def resolve_conflict_apply_mine(self, entry_id: int) -> None:
        if self._outbox is None:
            return
        self._outbox.resolve_apply_mine(entry_id)
        self._emit_outbox()
        self.trigger_sync()

    def discard_outbox_entry(self, entry_id: int) -> None:
        if self._outbox is None:
            return
        self._outbox.discard(entry_id)
        self._emit_outbox()
        self.trigger_sync()

    def request_history(
        self,
        *,
        category_id: int | None = None,
        item_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> None:
        if self._loop is None or self._api is None:
            self.history_failed.emit("Not connected to pricing server.")
            return

        async def _load() -> None:
            assert self._api is not None
            try:
                data = await self._api.fetch_history(
                    category_id=category_id,
                    item_id=item_id,
                    since=since,
                    until=until,
                    limit=limit,
                    offset=offset,
                )
            except AuthRequiredError as exc:
                self.history_failed.emit(exc.message)
                self.auth_required.emit(exc.message)
                return
            except (NetworkError, ApiError) as exc:
                self.history_failed.emit(exc.message)
                return
            self.history_loaded.emit(data)

        asyncio.run_coroutine_threadsafe(_load(), self._loop)

    def stop(self, timeout: float = 3.0) -> None:
        if self._loop is not None and self._controller is not None:
            self._loop.call_soon_threadsafe(self._controller.stop)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None