from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from PySide6.QtCore import QLockFile
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from widget.api_client import PricingApiClient
from widget.cache import LocalPriceCache
from widget.config import load_widget_config
from widget.outbox import OfflineOutbox, OutboxEntry
from widget.platform import SettingsStore, create_auto_start_manager, create_token_store
from widget.qt_bridge import SyncBridge
from widget.sync_client import StateUpdate
from widget.ui.account_dialog import AccountDialog
from widget.ui.admin_dialogs import ConflictDialog, HistoryDialog
from widget.ui.login_dialog import LoginDialog
from widget.ui.pricing_window import PricingWidgetWindow
from widget.ui.tray import SystemTrayController


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="Daily Pricing Desktop Widget")
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start hidden in the system tray.",
    )
    args = parser.parse_args(argv)

    config = load_widget_config()
    config.data_dir.mkdir(parents=True, exist_ok=True)

    app = QApplication(sys.argv[:1])
    app.setApplicationName("Daily Pricing")
    app.setQuitOnLastWindowClosed(False)

    lock = QLockFile(str(config.lock_path))
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        QMessageBox.information(None, "Daily Pricing", "The pricing widget is already running.")
        return 0

    token_store = create_token_store(config.tokens_path)
    auto_start = create_auto_start_manager()
    settings_store = SettingsStore(config.settings_path)
    cache = LocalPriceCache(config.cache_db_path)
    outbox = OfflineOutbox(config.outbox_db_path)

    session = token_store.load()
    if session is not None and session.role != "admin":
        token_store.clear()
        session = None

    initial_role = session.role if session is not None else "viewer"
    initial_editor_name = session.display_name if session is not None else None
    window = PricingWidgetWindow(
        settings_store,
        role=initial_role,
        editor_name=initial_editor_name,
    )
    window.set_catalog(cache.load_catalog())
    window.set_outbox_snapshot(outbox.snapshot())

    bridge = SyncBridge(config, token_store, cache, outbox=outbox)
    tray = SystemTrayController(
        always_on_top=window.current_settings().always_on_top,
        theme=window.current_settings().theme,
        auto_start=auto_start,
    )
    tray.set_signed_in_editor(initial_editor_name)
    window.hide_to_tray_enabled = tray.available
    app.setQuitOnLastWindowClosed(not tray.available)
    app.aboutToQuit.connect(bridge.stop)

    history_dialog: HistoryDialog | None = None
    active_conflict_dialog = False

    def toggle_window() -> None:
        if window.isVisible() and not window.isMinimized():
            window.hide()
        else:
            window.showNormal()
            window.raise_()
            window.activateWindow()

    def handle_state(update: StateUpdate) -> None:
        window.set_connection_state(update)
        tray.set_state(update.state, update.detail)

    def open_history() -> None:
        nonlocal history_dialog
        if history_dialog is None:
            history_dialog = HistoryDialog(window)
            history_dialog.query_requested.connect(
                lambda params: bridge.request_history(
                    category_id=params["category_id"],
                    item_id=params["item_id"],
                    since=params["since"],
                    until=params["until"],
                    limit=params["limit"],
                    offset=params["offset"],
                )
            )
            bridge.history_loaded.connect(history_dialog.set_history)
            bridge.history_failed.connect(history_dialog.set_error)
        history_dialog.set_categories(cache.load_catalog().categories)
        history_dialog.show()
        history_dialog.raise_()
        history_dialog.activateWindow()
        history_dialog.trigger_refresh()

    def open_conflict_review(entry: OutboxEntry | None = None) -> None:
        nonlocal active_conflict_dialog
        if active_conflict_dialog:
            return
        target = entry or outbox.snapshot().first_needing_attention()
        if target is None:
            return
        active_conflict_dialog = True
        try:
            dialog = ConflictDialog(target, parent=window)
            dialog.keep_server_chosen.connect(bridge.resolve_conflict_keep_server)
            dialog.apply_mine_chosen.connect(bridge.resolve_conflict_apply_mine)
            dialog.discard_chosen.connect(bridge.discard_outbox_entry)
            dialog.exec()
        finally:
            active_conflict_dialog = False

    def open_editor_login(notice: str | None = None) -> None:
        dialog = LoginDialog(config, token_store, notice=notice, parent=window)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.session is not None:
            window.set_role(dialog.session.role, editor_name=dialog.session.display_name)
            window.set_edit_mode(True)
            tray.set_signed_in_editor(dialog.session.display_name)
            window.set_outbox_snapshot(outbox.snapshot())
            bridge.reconnect(refresh_snapshot=True)

    def open_account_settings() -> None:
        current = token_store.load()
        if current is None or current.role != "admin":
            open_editor_login()
            return
        dialog = AccountDialog(config, token_store, current, parent=window)
        result = dialog.exec()
        updated = token_store.load()
        if updated is not None and updated.role == "admin":
            window.set_role(updated.role, editor_name=updated.display_name)
            tray.set_signed_in_editor(updated.display_name)
        elif dialog.session_lost:
            handle_admin_session_lost("Session expired or revoked. Editing has been locked.")
        if result == QDialog.DialogCode.Accepted and dialog.revoked_other_sessions > 0:
            QMessageBox.information(
                window,
                "Password Updated",
                f"Password changed. Signed out {dialog.revoked_other_sessions} other "
                "active session(s).",
            )

    def handle_admin_session_lost(reason: str) -> None:
        window.set_role("viewer")
        tray.set_signed_in_editor(None)
        if window.isVisible():
            QMessageBox.information(window, "Editing Locked", reason)

    def sign_out() -> None:
        snap = outbox.snapshot()
        if snap.total_count > 0:
            reply = QMessageBox.warning(
                window,
                "Unsynced Updates",
                f"There are {snap.total_count} unsynced admin update(s) in the local queue.\n"
                "Locking editing will discard them. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            outbox.clear()

        client = PricingApiClient(config, token_store)

        async def _do_logout() -> None:
            try:
                await client.logout()
            finally:
                await client.aclose()

        asyncio.run(_do_logout())
        window.set_role("viewer")
        window.set_outbox_snapshot(outbox.snapshot())
        tray.set_signed_in_editor(None)
        bridge.reconnect(refresh_snapshot=True)

    def quit_app() -> None:
        bridge.stop()
        tray.hide()
        window.allow_quit = True
        window.close()
        app.quit()

    bridge.state_changed.connect(handle_state)
    bridge.catalog_updated.connect(window.set_catalog)
    bridge.catalog_updated.connect(
        lambda cat: history_dialog.set_categories(cat.categories)
        if history_dialog is not None
        else None
    )
    bridge.outbox_changed.connect(window.set_outbox_snapshot)
    bridge.conflict_detected.connect(open_conflict_review)
    bridge.mutation_error.connect(open_conflict_review)
    bridge.auth_required.connect(handle_admin_session_lost)

    window.price_update_requested.connect(
        lambda item_id, cat_id, name, paise, ver, prev: bridge.enqueue_price_update(
            item_id=item_id,
            category_id=cat_id,
            item_name=name,
            price_paise=paise,
            expected_version=ver,
            previous_price_paise=prev,
        )
    )
    window.create_category_requested.connect(
        lambda name, order: bridge.enqueue_create_category(name=name, sort_order=order)
    )
    window.update_category_requested.connect(
        lambda cid, ver, label, name, order: bridge.enqueue_update_category(
            category_id=cid,
            expected_version=ver,
            label=label,
            name=name,
            sort_order=order,
        )
    )
    window.delete_category_requested.connect(
        lambda cid, ver, label: bridge.enqueue_delete_category(
            category_id=cid,
            expected_version=ver,
            label=label,
        )
    )
    window.create_item_requested.connect(
        lambda cid, name, paise, order: bridge.enqueue_create_item(
            category_id=cid,
            name=name,
            price_paise=paise,
            sort_order=order,
        )
    )
    window.update_item_requested.connect(
        lambda iid, cid, ver, label, name, new_cid, order: bridge.enqueue_update_item(
            item_id=iid,
            category_id=cid,
            expected_version=ver,
            label=label,
            name=name,
            new_category_id=new_cid,
            sort_order=order,
        )
    )
    window.delete_item_requested.connect(
        lambda iid, cid, ver, label: bridge.enqueue_delete_item(
            item_id=iid,
            category_id=cid,
            expected_version=ver,
            label=label,
        )
    )
    window.history_requested.connect(open_history)
    window.review_outbox_requested.connect(lambda: open_conflict_review(None))
    window.edit_login_requested.connect(lambda: open_editor_login())
    window.lock_editing_requested.connect(sign_out)

    window.always_on_top_changed.connect(tray.set_pin_checked)
    tray.toggle_requested.connect(toggle_window)
    tray.sync_requested.connect(bridge.trigger_sync)
    tray.always_on_top_toggled.connect(window.set_always_on_top)
    tray.theme_selected.connect(window.apply_theme)
    tray.sign_in_requested.connect(lambda: open_editor_login())
    tray.account_requested.connect(open_account_settings)
    tray.sign_out_requested.connect(sign_out)
    tray.quit_requested.connect(quit_app)

    tray.show()
    if not (args.minimized and tray.available):
        window.show()

    bridge.start()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())