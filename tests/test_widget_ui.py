from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from widget.cache import CachedCatalog, CachedCategory, CachedItem
from widget.config import WidgetConfig
from widget.platform import LinuxFileTokenStore, SettingsStore
from widget.sync_client import ConnectionState, StateUpdate
from widget.ui.login_dialog import LoginDialog
from widget.ui.pricing_window import PricingWidgetWindow


def _sample_catalog() -> CachedCatalog:
    return CachedCatalog(
        revision=2,
        last_price_update="2026-12-19T05:30:00+00:00",
        last_synced_at="2026-12-19T06:00:00+00:00",
        categories=[
            CachedCategory(
                id=1,
                name="Type 2",
                sort_order=0,
                version=1,
                updated_at="2026-12-19T05:00:00+00:00",
                items=[
                    CachedItem(
                        id=10,
                        category_id=1,
                        name="CTS",
                        current_price_paise=12000,
                        current_price_formatted="₹120.00",
                        previous_price_paise=None,
                        sort_order=0,
                        version=1,
                        price_updated_at="2026-12-19T05:30:00+00:00",
                        updated_at="2026-12-19T05:30:00+00:00",
                        updated_by=1,
                    ),
                    CachedItem(
                        id=11,
                        category_id=1,
                        name="Copper Flat",
                        current_price_paise=84550,
                        current_price_formatted="₹845.50",
                        previous_price_paise=None,
                        sort_order=1,
                        version=1,
                        price_updated_at="2026-12-19T05:30:00+00:00",
                        updated_at="2026-12-19T05:30:00+00:00",
                        updated_by=1,
                    ),
                ],
            ),
            CachedCategory(
                id=2,
                name="Type 3",
                sort_order=1,
                version=1,
                updated_at="2026-12-19T05:00:00+00:00",
                items=[
                    CachedItem(
                        id=12,
                        category_id=2,
                        name="CTS",
                        current_price_paise=18000,
                        current_price_formatted="₹180.00",
                        previous_price_paise=None,
                        sort_order=0,
                        version=1,
                        price_updated_at="2026-12-19T05:30:00+00:00",
                        updated_at="2026-12-19T05:30:00+00:00",
                        updated_by=1,
                    ),
                ],
            ),
        ],
    )


@pytest.mark.gui
def test_renders_hierarchy_and_click_to_copy_for_quotations(qtbot, tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json")
    window = PricingWidgetWindow(store)
    qtbot.addWidget(window)
    window.set_catalog(_sample_catalog())
    window.show()

    assert len(window.item_rows) == 3
    copper_row = window.item_rows[1]
    assert copper_row.name_label.text() == "Copper Flat"
    assert copper_row.price_label.text() == "₹845.50"

    qtbot.mouseClick(copper_row, Qt.MouseButton.LeftButton)
    assert QApplication.clipboard().text() == "₹845.50"
    assert copper_row.copied_label.isVisible() is True

    copper_row.copy_plain()
    assert QApplication.clipboard().text() == "845.50"

    assert "Updated:" in window.updated_label.text()
    assert "—" not in window.updated_label.text()
    assert "—" not in window.synced_label.text()
    window.allow_quit = True


@pytest.mark.gui
def test_connection_indicators_and_stale_banner(qtbot, tmp_path: Path) -> None:
    window = PricingWidgetWindow(SettingsStore(tmp_path / "settings.json"))
    qtbot.addWidget(window)
    window.set_catalog(_sample_catalog())
    window.show()

    window.set_connection_state(StateUpdate(ConnectionState.LIVE, "ws", "Live (real-time)"))
    assert "Live" in window.status_pill.text()
    assert window.stale_banner.isVisible() is False

    window.set_connection_state(StateUpdate(ConnectionState.SYNCING, "ws", "Syncing"))
    assert "Syncing" in window.status_pill.text()
    assert window.stale_banner.isVisible() is False

    window.set_connection_state(StateUpdate(ConnectionState.OFFLINE, "none", "Server down"))
    assert "Offline" in window.status_pill.text()
    assert window.stale_banner.isVisible() is True
    assert "may be outdated" in window.stale_label.text()
    window.allow_quit = True


@pytest.mark.gui
def test_always_on_top_toggle_persists_and_close_hides_to_tray(qtbot, tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json")
    window = PricingWidgetWindow(store)
    qtbot.addWidget(window)
    window.show()

    assert bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint) is True

    window.set_always_on_top(False)
    assert bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint) is False
    assert store.load().always_on_top is False

    # Close hides instead of terminating unless allow_quit is True
    window.close()
    assert window.isVisible() is False

    window.allow_quit = True
    window.close()


@pytest.mark.gui
def test_login_dialog_rejects_blank_inputs(qtbot, tmp_path: Path) -> None:
    config = WidgetConfig(server_url="http://127.0.0.1:8000", data_dir=tmp_path)
    dialog = LoginDialog(config, LinuxFileTokenStore(tmp_path / "session.dat"))
    qtbot.addWidget(dialog)

    assert dialog.validate_inputs() is None
    assert dialog.notice_label.isHidden() is False

    dialog.username_input.setText("viewer1")
    dialog.password_input.setText("secret-password")
    assert dialog.validate_inputs() == ("viewer1", "secret-password")

@pytest.mark.gui
def test_clicking_pin_button_keeps_widget_visible(qtbot, tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json")
    window = PricingWidgetWindow(store)
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.pin_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: not bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint),
        timeout=2000,
    )
    assert window.isVisible() is True
    assert store.load().always_on_top is False

    qtbot.mouseClick(window.pin_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint),
        timeout=2000,
    )
    assert window.isVisible() is True
    assert store.load().always_on_top is True
    window.allow_quit = True