from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Literal

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QGuiApplication, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QVBoxLayout,
    QWidget,
)

from shared.money import format_inr, format_inr_diff, parse_inr_to_paise
from widget.cache import (
    CachedCatalog,
    CachedCategory,
    CachedItem,
    format_local_timestamp,
    format_plain_decimal,
    is_changed_today,
)
from widget.outbox import OutboxEntry, OutboxSnapshot
from widget.platform import SettingsStore, ThemeMode, WidgetSettings
from widget.sync_client import ConnectionState, StateUpdate
from widget.ui.admin_dialogs import CategoryDialog, ItemDialog, confirm_delete
from widget.ui.theme import STATE_COLORS, build_stylesheet

logger = logging.getLogger(__name__)

UserRole = Literal["admin", "viewer"]

_STATE_LABELS: dict[ConnectionState, str] = {
    ConnectionState.LIVE: "Live",
    ConnectionState.SYNCING: "Syncing",
    ConnectionState.OFFLINE: "Offline",
}


class PriceLineEdit(QLineEdit):
    """Inline 2-decimal INR editor supporting Enter, Tab/Shift+Tab, and Esc."""

    price_submitted = Signal(int, int, int)  # item_id, new_price_paise, expected_version
    validation_failed = Signal(str)
    navigate_requested = Signal(object, int)  # self, direction (+1 / -1)

    def __init__(
        self,
        item: CachedItem,
        *,
        display_paise: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.item = item
        self.display_paise = display_paise
        self._baseline_text = format_plain_decimal(display_paise)
        self.setObjectName("InlinePriceInput")
        self.setFixedWidth(92)
        self.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.setText(self._baseline_text)
        self.setToolTip(
            "Enter to save · Tab / Shift+Tab to move · Esc to cancel"
        )
        self.textEdited.connect(lambda _t: self._set_invalid(False))

    def _set_invalid(self, invalid: bool, message: str = "") -> None:
        self.setProperty("invalid", invalid)
        self.style().unpolish(self)
        self.style().polish(self)
        if message:
            self.setToolTip(message)
        else:
            self.setToolTip("Enter to save · Tab / Shift+Tab to move · Esc to cancel")

    def is_dirty(self) -> bool:
        return self.text().strip() != self._baseline_text

    def commit_if_valid(self, *, only_if_dirty: bool = False) -> bool:
        if only_if_dirty and not self.is_dirty():
            return True
        try:
            new_paise = parse_inr_to_paise(self.text())
        except (ValueError, TypeError) as exc:
            self._set_invalid(True, str(exc))
            self.validation_failed.emit(str(exc))
            return False

        self._set_invalid(False)
        formatted_plain = format_plain_decimal(new_paise)
        self.setText(formatted_plain)
        if new_paise != self.display_paise:
            self.display_paise = new_paise
            self._baseline_text = formatted_plain
            self.price_submitted.emit(self.item.id, new_paise, self.item.version)
        else:
            self._baseline_text = formatted_plain
        return True

    def revert(self) -> None:
        self._set_invalid(False)
        self.setText(self._baseline_text)
        self.validation_failed.emit("")
        self.clearFocus()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        QTimer.singleShot(0, self.selectAll)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.commit_if_valid(only_if_dirty=False):
                self.clearFocus()
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            self.revert()
            event.accept()
            return
        if key == Qt.Key.Key_Tab:
            if self.commit_if_valid(only_if_dirty=True):
                self.navigate_requested.emit(self, 1)
            event.accept()
            return
        if key == Qt.Key.Key_Backtab:
            if self.commit_if_valid(only_if_dirty=True):
                self.navigate_requested.emit(self, -1)
            event.accept()
            return
        super().keyPressEvent(event)

    def event(self, ev: QEvent) -> bool:
        if (ev.type() == QEvent.Type.KeyPress and isinstance(ev, QKeyEvent) and ev.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)):
                self.keyPressEvent(ev)
                return True
        return super().event(ev)


class ItemRowWidget(QFrame):
    """Level-2 item row supporting Viewer click-to-copy and integrated Admin inline editing."""

    copied = Signal(str)
    price_edit_submitted = Signal(object, int, int)  # CachedItem, new_paise, expected_version
    edit_error = Signal(str)
    edit_item_requested = Signal(object)
    delete_item_requested = Signal(object)
    move_item_requested = Signal(object, int)  # CachedItem, delta (-1 / +1)

    def __init__(
        self,
        item: CachedItem,
        *,
        is_admin: bool = False,
        edit_mode: bool = False,
        pending_entry: OutboxEntry | None = None,
        can_move_up: bool = False,
        can_move_down: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.item = item
        self._is_admin = is_admin
        self._edit_mode = is_admin and edit_mode
        self.pending_entry = pending_entry
        self.setObjectName("ItemRow")

        self.price_editor: PriceLineEdit | None = None
        self.delta_label: QLabel | None = None
        self.pending_badge: QLabel | None = None

        display_paise = (
            int(pending_entry.payload["price_paise"])
            if pending_entry is not None and "price_paise" in pending_entry.payload
            else item.current_price_paise
        )
        display_formatted = format_inr(display_paise)

        # Admin-only changed-today delta metadata
        diff_paise: int | None = None
        if (
            is_admin
            and pending_entry is None
            and item.previous_price_paise is not None
            and item.previous_price_paise != item.current_price_paise
            and is_changed_today(item.price_updated_at)
        ):
            diff_paise = item.current_price_paise - item.previous_price_paise
            self.setProperty("changed", "up" if diff_paise > 0 else "down")

        if not self._edit_mode:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(
                f"Click to copy {display_formatted} "
                f"(right-click for plain number {format_plain_decimal(display_paise)})"
            )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 5, 8 if self._edit_mode else 10, 5)
        layout.setSpacing(6)

        self.name_label = QLabel(item.name)
        self.name_label.setObjectName("ItemName")

        self.copied_label = QLabel("Copied ✓")
        self.copied_label.setObjectName("CopiedBadge")
        self.copied_label.setVisible(False)

        layout.addWidget(self.name_label, 1)

        if pending_entry is not None and is_admin:
            badge_text = "Conflict" if pending_entry.status == "conflict" else (
                "Error" if pending_entry.status == "error" else "Pending"
            )
            self.pending_badge = QLabel(badge_text)
            self.pending_badge.setObjectName("PendingBadge")
            layout.addWidget(self.pending_badge, 0)
        elif diff_paise is not None:
            self.delta_label = QLabel(format_inr_diff(diff_paise))
            self.delta_label.setObjectName("DeltaUp" if diff_paise > 0 else "DeltaDown")
            prev_fmt = format_inr(item.previous_price_paise or 0)
            ts = format_local_timestamp(item.price_updated_at)
            self.delta_label.setToolTip(f"Previous: {prev_fmt} (updated {ts})")
            layout.addWidget(self.delta_label, 0)

        layout.addWidget(self.copied_label, 0)

        self.price_label = QLabel(display_formatted)
        self.price_label.setObjectName("ItemPrice")
        self.price_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        if self._edit_mode:
            self.price_label.setVisible(False)
            self.price_editor = PriceLineEdit(item, display_paise=display_paise, parent=self)
            self.price_editor.price_submitted.connect(self._on_price_submitted)
            self.price_editor.validation_failed.connect(self.edit_error.emit)
            layout.addWidget(self.price_editor, 0)

            self.more_btn = QPushButton("⋯")
            self.more_btn.setObjectName("MiniIconBtn")
            self.more_btn.setToolTip("Item actions")
            self.more_btn.clicked.connect(
                lambda: self._open_item_menu(can_move_up, can_move_down)
            )
            layout.addWidget(self.more_btn, 0)
        else:
            layout.addWidget(self.price_label, 0)

        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.timeout.connect(lambda: self.copied_label.setVisible(False))

    def _on_price_submitted(self, _item_id: int, new_paise: int, expected_version: int) -> None:
        self.price_edit_submitted.emit(self.item, new_paise, expected_version)

    def _open_item_menu(self, can_move_up: bool, can_move_down: bool) -> None:
        menu = QMenu(self)
        edit_act = QAction("Rename / Move…", menu)
        edit_act.triggered.connect(lambda: self.edit_item_requested.emit(self.item))
        up_act = QAction("Move Up", menu)
        up_act.setEnabled(can_move_up)
        up_act.triggered.connect(lambda: self.move_item_requested.emit(self.item, -1))
        down_act = QAction("Move Down", menu)
        down_act.setEnabled(can_move_down)
        down_act.triggered.connect(lambda: self.move_item_requested.emit(self.item, 1))
        del_act = QAction("Delete…", menu)
        del_act.triggered.connect(lambda: self.delete_item_requested.emit(self.item))
        menu.addAction(edit_act)
        menu.addAction(up_act)
        menu.addAction(down_act)
        menu.addSeparator()
        menu.addAction(del_act)
        menu.exec(self.more_btn.mapToGlobal(self.more_btn.rect().bottomLeft()))

    def copy_formatted(self) -> None:
        self._copy_text(self.price_label.text())

    def copy_plain(self) -> None:
        paise = (
            int(self.pending_entry.payload["price_paise"])
            if self.pending_entry is not None and "price_paise" in self.pending_entry.payload
            else self.item.current_price_paise
        )
        self._copy_text(format_plain_decimal(paise))

    def _copy_text(self, text: str) -> None:
        QApplication.clipboard().setText(text)
        self.copied_label.setVisible(True)
        self._flash_timer.start(1200)
        self.copied.emit(text)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if (
            not self._edit_mode
            and event.button() == Qt.MouseButton.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self.copy_formatted()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        menu = QMenu(self)
        copy_fmt = QAction(f"Copy formatted ({self.price_label.text()})", menu)
        copy_fmt.triggered.connect(self.copy_formatted)
        paise = (
            int(self.pending_entry.payload["price_paise"])
            if self.pending_entry is not None and "price_paise" in self.pending_entry.payload
            else self.item.current_price_paise
        )
        plain = format_plain_decimal(paise)
        copy_num = QAction(f"Copy plain number ({plain})", menu)
        copy_num.triggered.connect(self.copy_plain)
        menu.addAction(copy_fmt)
        menu.addAction(copy_num)
        menu.exec(event.globalPos())


class PricingWidgetWindow(QWidget):
    """Compact, resizable, always-on-top desktop widget with optional integrated Admin Mode."""

    always_on_top_changed = Signal(bool)
    theme_changed = Signal(str)

    # Admin action signals wired to SyncBridge in widget/main.py
    price_update_requested = Signal(int, int, str, int, int, object)
    create_category_requested = Signal(str, int)
    update_category_requested = Signal(int, int, str, object, object)
    delete_category_requested = Signal(int, int, str)
    create_item_requested = Signal(int, str, int, int)
    update_item_requested = Signal(int, int, int, str, object, object, object)
    delete_item_requested = Signal(int, int, int, str)
    history_requested = Signal()
    review_outbox_requested = Signal()
    edit_login_requested = Signal()
    lock_editing_requested = Signal()

    def __init__(
        self,
        settings_store: SettingsStore,
        *,
        role: UserRole = "viewer",
        confirmer: Callable[[QWidget | None, str, str], bool] | None = None,
        parent: QWidget | None = None,
        editor_name: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings_store = settings_store
        self._settings: WidgetSettings = settings_store.load()
        self._role: UserRole = role
        self._edit_mode = False
        self._confirmer = confirmer or confirm_delete
        self._drag_offset: QPoint | None = None
        self._last_state = ConnectionState.SYNCING
        self._last_synced_at: str | None = None
        self._catalog: CachedCatalog = CachedCatalog(0, None, None, [])
        self._outbox_snapshot = OutboxSnapshot(entries=[])
        self._inline_error_text = ""
        self.allow_quit = False
        self.hide_to_tray_enabled = True
        self.item_rows: list[ItemRowWidget] = []
        self._price_editors: list[PriceLineEdit] = []
        self._editor_name = editor_name if role == "admin" else None

        self.setWindowTitle("Daily Rates")
        self.setMinimumSize(280, 260)
        self.resize(self._settings.width, self._settings.height)
        if self._settings.x is not None and self._settings.y is not None:
            self.move(self._settings.x, self._settings.y)

        flags = Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint
        if self._settings.always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._build_ui()
        self._update_role_controls()
        self.apply_theme(self._settings.theme, persist=False)
        self.set_connection_state(
            StateUpdate(state=ConnectionState.SYNCING, transport="none", detail="Starting up…")
        )

    @property
    def is_admin(self) -> bool:
        return self._role == "admin"

    def set_role(self, role: UserRole, editor_name: str | None = None) -> None:
        self._role = role
        self._editor_name = editor_name if role == "admin" else None
        if role != "admin":
            self._edit_mode = False
        self._update_role_controls()
        self._render_catalog()

    def set_edit_mode(self, enabled: bool) -> None:
        target = bool(enabled and self.is_admin)
        self._edit_mode = target
        self._inline_error_text = ""
        if self.edit_toggle_btn.isChecked() != target:
            self.edit_toggle_btn.blockSignals(True)
            self.edit_toggle_btn.setChecked(target)
            self.edit_toggle_btn.blockSignals(False)
        self.admin_footer_bar.setVisible(target)
        self._render_catalog()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.root_card = QWidget()
        self.root_card.setObjectName("RootCard")
        outer.addWidget(self.root_card)

        card_layout = QVBoxLayout(self.root_card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        # Header bar (draggable)
        self.header_bar = QFrame()
        self.header_bar.setObjectName("HeaderBar")
        header_layout = QHBoxLayout(self.header_bar)
        header_layout.setContentsMargins(12, 8, 8, 8)
        header_layout.setSpacing(5)

        self.title_label = QLabel("Daily Rates")
        self.title_label.setObjectName("TitleLabel")

        self.status_pill = QLabel("● Syncing")
        self.status_pill.setObjectName("StatusPill")

        self.edit_toggle_btn = QPushButton("✎")
        self.edit_toggle_btn.setObjectName("HeaderBtn")
        self.edit_toggle_btn.setCheckable(True)
        self.edit_toggle_btn.setToolTip("Toggle Admin Edit Mode")
        self.edit_toggle_btn.toggled.connect(self.set_edit_mode)

        self.unlock_edit_btn = QPushButton("🔒")
        self.unlock_edit_btn.setObjectName("HeaderBtn")
        self.unlock_edit_btn.setToolTip("Sign in to edit prices")
        self.unlock_edit_btn.clicked.connect(self.edit_login_requested.emit)

        self.history_header_btn = QPushButton("◷")
        self.history_header_btn.setObjectName("HeaderBtn")
        self.history_header_btn.setToolTip("View price change history")
        self.history_header_btn.clicked.connect(self.history_requested.emit)

        self.pin_btn = QPushButton("📌")
        self.pin_btn.setObjectName("HeaderBtn")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(self._settings.always_on_top)
        self.pin_btn.setToolTip("Keep always on top")
        self.pin_btn.toggled.connect(self._on_pin_toggled)

        self.min_btn = QPushButton("—")
        self.min_btn.setObjectName("HeaderBtn")
        self.min_btn.setToolTip("Minimize")
        self.min_btn.clicked.connect(self.showMinimized)

        self.hide_btn = QPushButton("×")
        self.hide_btn.setObjectName("HeaderBtn")
        self.hide_btn.setToolTip("Hide to system tray")
        self.hide_btn.clicked.connect(self.close)

        header_layout.addWidget(self.title_label)
        header_layout.addStretch(1)
        header_layout.addWidget(self.status_pill)
        header_layout.addWidget(self.unlock_edit_btn)
        header_layout.addWidget(self.edit_toggle_btn)
        header_layout.addWidget(self.history_header_btn)
        header_layout.addWidget(self.pin_btn)
        header_layout.addWidget(self.min_btn)
        header_layout.addWidget(self.hide_btn)
        card_layout.addWidget(self.header_bar)

        # Offline / stale banner
        banner_wrap = QVBoxLayout()
        banner_wrap.setContentsMargins(10, 8, 10, 0)
        banner_wrap.setSpacing(6)

        self.stale_banner = QFrame()
        self.stale_banner.setObjectName("StaleBanner")
        stale_layout = QVBoxLayout(self.stale_banner)
        stale_layout.setContentsMargins(8, 6, 8, 6)
        self.stale_label = QLabel("")
        self.stale_label.setObjectName("StaleText")
        self.stale_label.setWordWrap(True)
        stale_layout.addWidget(self.stale_label)
        self.stale_banner.setVisible(False)
        banner_wrap.addWidget(self.stale_banner)

        # Pending / conflict outbox banner (admin only)
        self.outbox_banner = QFrame()
        self.outbox_banner.setObjectName("PendingBanner")
        outbox_layout = QHBoxLayout(self.outbox_banner)
        outbox_layout.setContentsMargins(8, 5, 6, 5)
        self.outbox_label = QLabel("")
        self.outbox_label.setObjectName("PendingText")
        self.outbox_label.setWordWrap(True)
        self.review_btn = QPushButton("Review")
        self.review_btn.setObjectName("SmallActionBtn")
        self.review_btn.clicked.connect(self.review_outbox_requested.emit)
        self.review_btn.setVisible(False)
        outbox_layout.addWidget(self.outbox_label, 1)
        outbox_layout.addWidget(self.review_btn, 0)
        self.outbox_banner.setVisible(False)
        banner_wrap.addWidget(self.outbox_banner)

        # Inline validation error label (shown only on invalid inline edit)
        self.inline_error_label = QLabel("")
        self.inline_error_label.setStyleSheet("color: #dc2626; font-size: 11px; padding: 0 2px;")
        self.inline_error_label.setWordWrap(True)
        self.inline_error_label.setVisible(False)
        banner_wrap.addWidget(self.inline_error_label)

        card_layout.addLayout(banner_wrap)

        # Scrollable 2-level pricing list
        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("RatesScroll")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.rates_container = QWidget()
        self.rates_container.setObjectName("RatesContainer")
        self.rates_layout = QVBoxLayout(self.rates_container)
        self.rates_layout.setContentsMargins(10, 6, 10, 10)
        self.rates_layout.setSpacing(5)
        self.rates_layout.addStretch(1)

        self.scroll_area.setWidget(self.rates_container)
        card_layout.addWidget(self.scroll_area, 1)

        # Admin bottom toolbar (shown only when edit_mode is active)
        self.admin_footer_bar = QFrame()
        self.admin_footer_bar.setObjectName("AdminFooterBar")
        admin_bar_outer = QVBoxLayout(self.admin_footer_bar)
        admin_bar_outer.setContentsMargins(10, 5, 10, 6)
        admin_bar_outer.setSpacing(4)

        editor_row = QHBoxLayout()
        self.editor_label = QLabel("Editor mode")
        self.editor_label.setObjectName("FooterText")
        self.lock_btn = QPushButton("Lock")
        self.lock_btn.setObjectName("MiniIconBtn")
        self.lock_btn.setToolTip("Lock editing and return to view-only mode")
        self.lock_btn.clicked.connect(self.lock_editing_requested.emit)
        editor_row.addWidget(self.editor_label, 1)
        editor_row.addWidget(self.lock_btn, 0)
        admin_bar_outer.addLayout(editor_row)

        admin_bar_layout = QHBoxLayout()
        admin_bar_layout.setSpacing(6)
        self.add_category_btn = QPushButton("+ Main Heading")
        self.add_category_btn.setObjectName("SmallActionBtn")
        self.add_category_btn.clicked.connect(self.open_add_category_dialog)
        self.history_footer_btn = QPushButton("View History")
        self.history_footer_btn.setObjectName("SmallActionBtn")
        self.history_footer_btn.clicked.connect(self.history_requested.emit)
        admin_bar_layout.addWidget(self.add_category_btn)
        admin_bar_layout.addStretch(1)
        admin_bar_layout.addWidget(self.history_footer_btn)
        admin_bar_outer.addLayout(admin_bar_layout)

        self.admin_footer_bar.setVisible(False)
        card_layout.addWidget(self.admin_footer_bar)

        # Footer bar with timestamps and resize grip
        self.footer_bar = QFrame()
        self.footer_bar.setObjectName("FooterBar")
        footer_layout = QHBoxLayout(self.footer_bar)
        footer_layout.setContentsMargins(10, 5, 4, 5)
        footer_layout.setSpacing(6)

        self.updated_label = QLabel("Updated: —")
        self.updated_label.setObjectName("FooterText")
        self.synced_label = QLabel("Sync: —")
        self.synced_label.setObjectName("FooterText")
        self.synced_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.size_grip = QSizeGrip(self.footer_bar)

        footer_layout.addWidget(self.updated_label, 1)
        footer_layout.addWidget(self.synced_label, 0)
        footer_layout.addWidget(self.size_grip, 0, Qt.AlignmentFlag.AlignBottom)
        card_layout.addWidget(self.footer_bar)

    def _update_role_controls(self) -> None:
        self.unlock_edit_btn.setVisible(not self.is_admin)
        self.edit_toggle_btn.setVisible(self.is_admin)
        self.history_header_btn.setVisible(self.is_admin)
        self.admin_footer_bar.setVisible(self.is_admin and self._edit_mode)
        if self._editor_name:
            self.editor_label.setText(f"Editing as {self._editor_name}")
        else:
            self.editor_label.setText("Editor mode")
        self._refresh_outbox_banner()

    def current_settings(self) -> WidgetSettings:
        return self._settings

    def set_outbox_snapshot(self, snapshot: OutboxSnapshot) -> None:
        self._outbox_snapshot = snapshot
        self._refresh_outbox_banner()
        self._render_catalog()

    def set_catalog(self, catalog: CachedCatalog) -> None:
        self._catalog = catalog
        self._last_synced_at = catalog.last_synced_at
        self.updated_label.setText(f"Updated: {format_local_timestamp(catalog.last_price_update)}")
        self.synced_label.setText(f"Sync: {format_local_timestamp(catalog.last_synced_at)}")
        self._render_catalog()

    def _render_catalog(self) -> None:
        # Preserve focused dirty editor state across live WS updates
        focused_item_id: int | None = None
        focused_text: str | None = None
        focused_dirty = False
        focused_widget = QApplication.focusWidget()
        if isinstance(focused_widget, PriceLineEdit):
            focused_item_id = focused_widget.item.id
            focused_text = focused_widget.text()
            focused_dirty = focused_widget.is_dirty()

        self.item_rows.clear()
        self._price_editors.clear()
        while self.rates_layout.count() > 0:
            entry = self.rates_layout.takeAt(0)
            widget = entry.widget()
            if widget is not None:
                widget.deleteLater()

        categories = self._catalog.categories
        if not categories:
            empty = QLabel("No pricing entries available yet.")
            empty.setObjectName("EmptyLabel")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.rates_layout.addWidget(empty)
            self.rates_layout.addStretch(1)
            self._refresh_stale_banner()
            return

        pending_by_item = self._outbox_snapshot.pending_prices_by_item()

        for cat_idx, category in enumerate(categories):
            header_row = QWidget()
            header_row_layout = QHBoxLayout(header_row)
            header_row_layout.setContentsMargins(2, 6, 0, 1)
            header_row_layout.setSpacing(4)

            heading = QLabel(category.name.upper())
            heading.setObjectName("CategoryHeading")
            header_row_layout.addWidget(heading, 1)

            if self.is_admin and self._edit_mode:
                add_item_btn = QPushButton("+ Item")
                add_item_btn.setObjectName("MiniIconBtn")
                add_item_btn.setToolTip(f"Add subheading under '{category.name}'")
                add_item_btn.clicked.connect(
                    lambda _checked, c=category: self.open_add_item_dialog(c)
                )
                more_cat_btn = QPushButton("⋯")
                more_cat_btn.setObjectName("MiniIconBtn")
                more_cat_btn.setToolTip(f"Actions for '{category.name}'")
                can_up = cat_idx > 0
                can_down = cat_idx < len(categories) - 1
                more_cat_btn.clicked.connect(
                    lambda _checked, b=more_cat_btn, c=category, u=can_up, d=can_down: (
                        self._open_category_menu(b, c, u, d)
                    )
                )
                header_row_layout.addWidget(add_item_btn, 0)
                header_row_layout.addWidget(more_cat_btn, 0)

            self.rates_layout.addWidget(header_row)

            if not category.items:
                none_label = QLabel("No items")
                none_label.setObjectName("EmptyLabel")
                self.rates_layout.addWidget(none_label)
                continue

            for item_idx, item in enumerate(category.items):
                row = ItemRowWidget(
                    item,
                    is_admin=self.is_admin,
                    edit_mode=self._edit_mode,
                    pending_entry=pending_by_item.get(item.id),
                    can_move_up=item_idx > 0,
                    can_move_down=item_idx < len(category.items) - 1,
                )
                row.price_edit_submitted.connect(self._handle_inline_price_submit)
                row.edit_error.connect(self._show_inline_error)
                row.edit_item_requested.connect(self.open_edit_item_dialog)
                row.delete_item_requested.connect(self.confirm_and_delete_item)
                row.move_item_requested.connect(self._reorder_item)

                if row.price_editor is not None:
                    row.price_editor.navigate_requested.connect(self._focus_relative_editor)
                    self._price_editors.append(row.price_editor)
                    if focused_item_id == item.id:
                        editor_ref = row.price_editor
                        if focused_dirty and focused_text is not None:
                            editor_ref.setText(focused_text)
                        QTimer.singleShot(0, editor_ref.setFocus)

                self.rates_layout.addWidget(row)
                self.item_rows.append(row)

        self.rates_layout.addStretch(1)
        self._refresh_stale_banner()

    def _focus_relative_editor(self, current_editor: PriceLineEdit, direction: int) -> None:
        if not self._price_editors:
            return
        try:
            idx = self._price_editors.index(current_editor)
        except ValueError:
            return
        next_idx = idx + direction
        if 0 <= next_idx < len(self._price_editors):
            target = self._price_editors[next_idx]
            target.setFocus()
            self.scroll_area.ensureWidgetVisible(target)

    def _show_inline_error(self, message: str) -> None:
        self._inline_error_text = message
        self.inline_error_label.setText(message)
        self.inline_error_label.setVisible(bool(message))

    def _handle_inline_price_submit(
        self,
        item: CachedItem,
        new_paise: int,
        expected_version: int,
    ) -> None:
        self._show_inline_error("")
        self.price_update_requested.emit(
            item.id,
            item.category_id,
            item.name,
            new_paise,
            expected_version,
            item.current_price_paise,
        )

    def _open_category_menu(
        self,
        anchor: QPushButton,
        category: CachedCategory,
        can_move_up: bool,
        can_move_down: bool,
    ) -> None:
        menu = QMenu(self)
        rename_act = QAction("Rename…", menu)
        rename_act.triggered.connect(lambda: self.open_rename_category_dialog(category))
        up_act = QAction("Move Up", menu)
        up_act.setEnabled(can_move_up)
        up_act.triggered.connect(lambda: self._reorder_category(category, -1))
        down_act = QAction("Move Down", menu)
        down_act.setEnabled(can_move_down)
        down_act.triggered.connect(lambda: self._reorder_category(category, 1))
        del_act = QAction("Delete…", menu)
        del_act.triggered.connect(lambda: self.confirm_and_delete_category(category))
        menu.addAction(rename_act)
        menu.addAction(up_act)
        menu.addAction(down_act)
        menu.addSeparator()
        menu.addAction(del_act)
        menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))

    def open_add_category_dialog(self) -> None:
        dialog = CategoryDialog(title="Add Main Heading", parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            name = dialog.value()
            if name is not None:
                next_order = (
                    max((c.sort_order for c in self._catalog.categories), default=-1) + 1
                )
                self.create_category_requested.emit(name, next_order)

    def open_rename_category_dialog(self, category: CachedCategory) -> None:
        dialog = CategoryDialog(
            title="Rename Main Heading",
            initial_name=category.name,
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            new_name = dialog.value()
            if new_name is not None and new_name != category.name:
                self.update_category_requested.emit(
                    category.id,
                    category.version,
                    new_name,
                    new_name,
                    None,
                )

    def confirm_and_delete_category(self, category: CachedCategory) -> None:
        count = len(category.items)
        if count == 0:
            msg = f"Delete empty main heading '{category.name}'?\n\nPrice history remains preserved."
        else:
            noun = "subheading" if count == 1 else "subheadings"
            msg = (
                f"Delete '{category.name}' and its {count} {noun}?\n\n"
                "Price history remains preserved."
            )
        if self._confirmer(self, "Delete Main Heading", msg):
            self.delete_category_requested.emit(category.id, category.version, category.name)

    def open_add_item_dialog(self, category: CachedCategory) -> None:
        dialog = ItemDialog(
            self._catalog.categories,
            title=f"Add Item under {category.name}",
            selected_category_id=category.id,
            show_price_field=True,
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            vals = dialog.values()
            if vals is not None:
                cat_id, name, price_paise = vals
                assert price_paise is not None
                target_cat = next(
                    (c for c in self._catalog.categories if c.id == cat_id),
                    category,
                )
                next_order = max((i.sort_order for i in target_cat.items), default=-1) + 1
                self.create_item_requested.emit(cat_id, name, price_paise, next_order)

    def open_edit_item_dialog(self, item: CachedItem) -> None:
        dialog = ItemDialog(
            self._catalog.categories,
            title=f"Edit {item.name}",
            selected_category_id=item.category_id,
            initial_name=item.name,
            show_price_field=False,
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            vals = dialog.values()
            if vals is not None:
                new_cat_id, new_name, _ = vals
                name_arg = new_name if new_name != item.name else None
                cat_arg = new_cat_id if new_cat_id != item.category_id else None
                if name_arg is not None or cat_arg is not None:
                    self.update_item_requested.emit(
                        item.id,
                        item.category_id,
                        item.version,
                        new_name,
                        name_arg,
                        cat_arg,
                        None,
                    )

    def confirm_and_delete_item(self, item: CachedItem) -> None:
        cat_name = next(
            (c.name for c in self._catalog.categories if c.id == item.category_id),
            "",
        )
        where = f" from '{cat_name}'" if cat_name else ""
        msg = f"Delete '{item.name}'{where}?\n\nPrice history remains preserved."
        if self._confirmer(self, "Delete Subheading", msg):
            self.delete_item_requested.emit(item.id, item.category_id, item.version, item.name)

    def _reorder_category(self, target: CachedCategory, delta: int) -> None:
        siblings = list(self._catalog.categories)
        idx = next((i for i, c in enumerate(siblings) if c.id == target.id), -1)
        new_idx = idx + delta
        if idx < 0 or not (0 <= new_idx < len(siblings)):
            return
        siblings[idx], siblings[new_idx] = siblings[new_idx], siblings[idx]
        for order, cat in enumerate(siblings):
            if cat.sort_order != order:
                self.update_category_requested.emit(cat.id, cat.version, cat.name, None, order)

    def _reorder_item(self, target: CachedItem, delta: int) -> None:
        parent_cat = next(
            (c for c in self._catalog.categories if c.id == target.category_id),
            None,
        )
        if parent_cat is None:
            return
        siblings = list(parent_cat.items)
        idx = next((i for i, item in enumerate(siblings) if item.id == target.id), -1)
        new_idx = idx + delta
        if idx < 0 or not (0 <= new_idx < len(siblings)):
            return
        siblings[idx], siblings[new_idx] = siblings[new_idx], siblings[idx]
        for order, item in enumerate(siblings):
            if item.sort_order != order:
                self.update_item_requested.emit(
                    item.id,
                    item.category_id,
                    item.version,
                    item.name,
                    None,
                    None,
                    order,
                )

    def set_connection_state(self, update: StateUpdate) -> None:
        self._last_state = update.state
        color = STATE_COLORS[update.state]
        label = _STATE_LABELS[update.state]
        prefix = "●" if update.state == ConnectionState.LIVE else (
            "↻" if update.state == ConnectionState.SYNCING else "○"
        )
        self.status_pill.setText(f"{prefix} {label}")
        self.status_pill.setStyleSheet(f"color: {color};")
        self.status_pill.setToolTip(update.detail)
        self._refresh_stale_banner()

    def _refresh_stale_banner(self) -> None:
        is_offline = self._last_state == ConnectionState.OFFLINE
        if is_offline:
            last_sync = format_local_timestamp(self._last_synced_at)
            text = f"Offline – Last synced {last_sync}. Displayed prices may be outdated."
            if self.is_admin and self._outbox_snapshot.pending_count > 0:
                n = self._outbox_snapshot.pending_count
                noun = "update" if n == 1 else "updates"
                text += f"\n{n} {noun} pending sync."
            self.stale_label.setText(text)
        self.stale_banner.setVisible(is_offline)

    def _refresh_outbox_banner(self) -> None:
        if not self.is_admin:
            self.outbox_banner.setVisible(False)
            return
        snap = self._outbox_snapshot
        parts: list[str] = []
        if snap.conflict_count > 0:
            parts.append(
                f"{snap.conflict_count} conflict"
                + ("s" if snap.conflict_count != 1 else "")
                + " need review"
            )
        if snap.error_count > 0:
            parts.append(
                f"{snap.error_count} failed edit" + ("s" if snap.error_count != 1 else "")
            )
        if snap.pending_count > 0:
            parts.append(
                f"{snap.pending_count} pending sync"
            )
        if not parts:
            self.outbox_banner.setVisible(False)
            return
        self.outbox_label.setText(" · ".join(parts))
        self.review_btn.setVisible(snap.attention_count > 0)
        self.outbox_banner.setVisible(True)

    def _on_pin_toggled(self, enabled: bool) -> None:
        QTimer.singleShot(0, lambda checked=enabled: self.set_always_on_top(checked))

    def set_always_on_top(self, enabled: bool) -> None:
        if self.pin_btn.isChecked() != enabled:
            self.pin_btn.blockSignals(True)
            self.pin_btn.setChecked(enabled)
            self.pin_btn.blockSignals(False)

        platform_name = QGuiApplication.platformName().lower()
        if platform_name.startswith("wayland"):
            tip = "Always-on-top requires X11/XWayland on Linux (use QT_QPA_PLATFORM=xcb)"
            self.pin_btn.setToolTip(tip)
            logger.info("%s", tip)
        else:
            was_visible = self.isVisible()
            was_minimized = self.isMinimized()
            saved_geo = self.geometry()
            already_set = bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint) == enabled

            if not already_set:
                self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
                if was_visible:
                    self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
                    self.setGeometry(saved_geo)
                    if was_minimized:
                        self.showMinimized()
                    else:
                        self.showNormal()
                        self.raise_()
                        self.activateWindow()

        self._settings.always_on_top = enabled
        self._persist_settings()
        self.always_on_top_changed.emit(enabled)

    def apply_theme(self, mode: ThemeMode, *, persist: bool = True) -> None:
        self._settings.theme = mode
        self.setStyleSheet(build_stylesheet(mode))
        if persist:
            self._persist_settings()
            self.theme_changed.emit(mode)

    def _persist_settings(self) -> None:
        self._settings.width = self.width()
        self._settings.height = self.height()
        pos = self.pos()
        self._settings.x = pos.x()
        self._settings.y = pos.y()
        self._settings_store.save(self._settings)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.header_bar.geometry().contains(
            event.position().toPoint()
        ):
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None:
            self._drag_offset = None
            self._persist_settings()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.isVisible():
            self._persist_settings()

    def closeEvent(self, event) -> None:
        self._persist_settings()
        if not self.allow_quit and self.hide_to_tray_enabled:
            self.hide()
            event.ignore()
            return
        event.accept()