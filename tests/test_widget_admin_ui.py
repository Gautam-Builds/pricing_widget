from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PySide6.QtCore import Qt

from widget.cache import CachedCatalog, CachedCategory, CachedItem
from widget.outbox import OfflineOutbox
from widget.platform import SettingsStore
from widget.ui.admin_dialogs import CategoryDialog, ConflictDialog, HistoryDialog, ItemDialog
from widget.ui.pricing_window import PricingWidgetWindow


def _admin_catalog() -> CachedCatalog:
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    yesterday_iso = (datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="seconds")
    return CachedCatalog(
        revision=5,
        last_price_update=now_iso,
        last_synced_at=now_iso,
        categories=[
            CachedCategory(
                id=1,
                name="Type 2",
                sort_order=0,
                version=1,
                updated_at=now_iso,
                items=[
                    CachedItem(
                        id=10,
                        category_id=1,
                        name="Copper Flat",
                        current_price_paise=85050,
                        current_price_formatted="₹850.50",
                        previous_price_paise=84550,
                        sort_order=0,
                        version=2,
                        price_updated_at=now_iso,  # Changed today -> +₹5.00 badge
                        updated_at=now_iso,
                        updated_by=1,
                    ),
                    CachedItem(
                        id=11,
                        category_id=1,
                        name="CTS",
                        current_price_paise=12000,
                        current_price_formatted="₹120.00",
                        previous_price_paise=11500,
                        sort_order=1,
                        version=1,
                        price_updated_at=yesterday_iso,  # Old change -> no today badge
                        updated_at=yesterday_iso,
                        updated_by=1,
                    ),
                ],
            ),
            CachedCategory(
                id=2,
                name="Type 3",
                sort_order=0,  # Equal sort_order tests normalized reorder
                version=1,
                updated_at=now_iso,
                items=[],
            ),
        ],
    )


@pytest.mark.gui
def test_viewer_hides_admin_controls_and_delta_badges(qtbot, tmp_path: Path) -> None:
    window = PricingWidgetWindow(SettingsStore(tmp_path / "settings.json"), role="viewer")
    qtbot.addWidget(window)
    window.set_catalog(_admin_catalog())
    window.show()

    assert window.edit_toggle_btn.isVisible() is False
    assert window.history_header_btn.isVisible() is False
    assert window.admin_footer_bar.isVisible() is False
    assert window.item_rows[0].delta_label is None
    assert window.item_rows[0].price_editor is None
    window.allow_quit = True


@pytest.mark.gui
def test_admin_delta_badges_and_inline_decimal_editing(qtbot, tmp_path: Path) -> None:
    window = PricingWidgetWindow(SettingsStore(tmp_path / "settings.json"), role="admin")
    qtbot.addWidget(window)
    window.set_catalog(_admin_catalog())
    window.show()
    window.activateWindow()
    qtbot.wait(0)

    assert window.edit_toggle_btn.isVisible() is True
    assert window.item_rows[0].delta_label is not None
    assert window.item_rows[0].delta_label.text() == "+₹5.00"
    assert window.item_rows[1].delta_label is None  # Changed 2 days ago

    submitted: list[tuple[int, int, int, int]] = []
    window.price_update_requested.connect(
        lambda iid, cid, _name, paise, ver, _prev: submitted.append((iid, cid, paise, ver))
    )

    window.set_edit_mode(True)
    qtbot.wait(0)
    assert window.admin_footer_bar.isVisible() is True
    ed0 = window.item_rows[0].price_editor
    ed1 = window.item_rows[1].price_editor
    assert ed0 is not None and ed1 is not None

    # Invalid comma-decimal is rejected without emitting update
    ed0.setFocus()
    ed0.setText("845,50")
    qtbot.keyClick(ed0, Qt.Key.Key_Return)
    assert submitted == []
    assert window.inline_error_label.isVisible() is True

    # Esc reverts text and clears error
    qtbot.keyClick(ed0, Qt.Key.Key_Escape)
    assert ed0.text() == "850.50"
    assert window.inline_error_label.isVisible() is False

    # Valid edit + Tab commits ed0 and advances focus to ed1
    ed0.setFocus()
    ed0.setText("860.25")
    qtbot.keyClick(ed0, Qt.Key.Key_Tab)
    assert submitted == [(10, 1, 86025, 2)]
    assert window.focusWidget() is ed1

    # Shift+Tab moves back without submitting unchanged ed1
    qtbot.keyClick(ed1, Qt.Key.Key_Backtab)
    assert len(submitted) == 1
    assert window.focusWidget() is ed0

    # Enter commits updated valid edit
    ed0.setText("862.50")
    qtbot.keyClick(ed0, Qt.Key.Key_Return)
    assert submitted[-1] == (10, 1, 86250, 2)
    window.allow_quit = True


@pytest.mark.gui
def test_admin_delete_confirmation_and_normalized_reorder(qtbot, tmp_path: Path) -> None:
    confirm_messages: list[str] = []
    answer = {"yes": False}

    def fake_confirm(_parent, _title: str, msg: str) -> bool:
        confirm_messages.append(msg)
        return answer["yes"]

    window = PricingWidgetWindow(
        SettingsStore(tmp_path / "settings.json"),
        role="admin",
        confirmer=fake_confirm,
    )
    qtbot.addWidget(window)
    catalog = _admin_catalog()
    window.set_catalog(catalog)
    window.set_edit_mode(True)

    deleted_cats: list[int] = []
    cat_updates: list[tuple[int, int | None]] = []
    window.delete_category_requested.connect(lambda cid, _ver, _lbl: deleted_cats.append(cid))
    window.update_category_requested.connect(
        lambda cid, _ver, _lbl, _name, order: cat_updates.append((cid, order))
    )

    # Declined confirmation does not emit delete
    window.confirm_and_delete_category(catalog.categories[0])
    assert "2 subheadings" in confirm_messages[0]
    assert deleted_cats == []

    # Accepted confirmation emits delete
    answer["yes"] = True
    window.confirm_and_delete_category(catalog.categories[0])
    assert deleted_cats == [1]

    # Moving Type 3 up from equal sort_order=0 updates both categories cleanly
    window._reorder_category(catalog.categories[1], -1)
    assert cat_updates == [(1, 1)]

    window.allow_quit = True


@pytest.mark.gui
def test_outbox_banner_pending_badge_and_dialogs(qtbot, tmp_path: Path) -> None:
    outbox = OfflineOutbox(tmp_path / "outbox.db")
    entry = outbox.enqueue_price_update(
        item_id=10,
        category_id=1,
        item_name="Copper Flat",
        price_paise=87000,
        expected_version=2,
        previous_price_paise=85050,
    )
    conflicted = outbox.mark_conflict(
        entry.id,
        code="version_conflict",
        message="Updated by another session",
        server_current={
            "id": 10,
            "current_price_paise": 86500,
            "version": 3,
            "price_updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        },
    )
    assert conflicted is not None

    window = PricingWidgetWindow(SettingsStore(tmp_path / "settings.json"), role="admin")
    qtbot.addWidget(window)
    window.set_catalog(_admin_catalog())
    window.set_outbox_snapshot(outbox.snapshot())
    window.show()

    assert window.outbox_banner.isVisible() is True
    assert "1 conflict" in window.outbox_label.text()
    assert window.review_btn.isVisible() is True
    assert window.item_rows[0].pending_badge is not None
    assert window.item_rows[0].pending_badge.text() == "Conflict"

    # Conflict dialog signals
    conflict_dlg = ConflictDialog(conflicted)
    qtbot.addWidget(conflict_dlg)
    assert "₹870.00" in conflict_dlg.mine_label.text()
    assert conflict_dlg.server_label is not None and "₹865.00" in conflict_dlg.server_label.text()
    applied: list[int] = []
    conflict_dlg.apply_mine_chosen.connect(applied.append)
    assert conflict_dlg.apply_btn is not None
    qtbot.mouseClick(conflict_dlg.apply_btn, Qt.MouseButton.LeftButton)
    assert applied == [conflicted.id]

    # Category & Item dialog validation
    cat_dlg = CategoryDialog(title="Add")
    qtbot.addWidget(cat_dlg)
    assert cat_dlg.value() is None
    cat_dlg.name_input.setText("Type 4")
    assert cat_dlg.value() == "Type 4"

    item_dlg = ItemDialog(_admin_catalog().categories, title="Add Item", selected_category_id=1)
    qtbot.addWidget(item_dlg)
    item_dlg.name_input.setText("Copper Rod")
    item_dlg.price_input.setText("910,25")
    assert item_dlg.values() is None
    item_dlg.price_input.setText("910.25")
    assert item_dlg.values() == (1, "Copper Rod", 91025)

    # History dialog renders table rows and formatting
    hist_dlg = HistoryDialog()
    qtbot.addWidget(hist_dlg)
    hist_dlg.set_categories(_admin_catalog().categories)
    hist_dlg.set_history(
        {
            "total": 1,
            "limit": 100,
            "offset": 0,
            "entries": [
                {
                    "id": 1,
                    "item_id": 10,
                    "category_name": "Type 2",
                    "item_name": "Copper Flat",
                    "previous_price_paise": 84550,
                    "previous_price_formatted": "₹845.50",
                    "new_price_paise": 85050,
                    "new_price_formatted": "₹850.50",
                    "diff_paise": 500,
                    "changed_by_user_id": 1,
                    "changed_by_name": "Administrator",
                    "changed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "revision": 5,
                }
            ],
        }
    )
    assert hist_dlg.table.rowCount() == 1
    assert hist_dlg.table.item(0, 3).text() == "₹850.50"
    assert hist_dlg.table.item(0, 4).text() == "+₹5.00"
    window.allow_quit = True


@pytest.mark.gui
def test_anonymous_viewer_shows_unlock_and_swaps_to_named_editor(qtbot, tmp_path: Path) -> None:
    window = PricingWidgetWindow(SettingsStore(tmp_path / "settings.json"), role="viewer")
    qtbot.addWidget(window)
    window.set_catalog(_admin_catalog())
    window.show()

    assert window.unlock_edit_btn.isVisible() is True
    assert window.edit_toggle_btn.isVisible() is False

    login_signals: list[bool] = []
    lock_signals: list[bool] = []
    window.edit_login_requested.connect(lambda: login_signals.append(True))
    window.lock_editing_requested.connect(lambda: lock_signals.append(True))

    qtbot.mouseClick(window.unlock_edit_btn, Qt.MouseButton.LeftButton)
    assert login_signals == [True]

    window.set_role("admin", "Rohan Mehta")
    window.set_edit_mode(True)
    assert window.unlock_edit_btn.isVisible() is False
    assert window.edit_toggle_btn.isVisible() is True
    assert window.editor_label.text() == "Editing as Rohan Mehta"

    qtbot.mouseClick(window.lock_btn, Qt.MouseButton.LeftButton)
    assert lock_signals == [True]
    window.allow_quit = True