from __future__ import annotations

import sys

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from widget.platform import AutoStartManager, ThemeMode
from widget.sync_client import ConnectionState
from widget.ui.theme import build_status_icon


class SystemTrayController(QObject):
    """System tray icon and context menu mirroring live connection state."""

    toggle_requested = Signal()
    sync_requested = Signal()
    always_on_top_toggled = Signal(bool)
    auto_start_toggled = Signal(bool)
    theme_selected = Signal(str)
    sign_in_requested = Signal()
    account_requested = Signal()
    sign_out_requested = Signal()
    quit_requested = Signal()

    def __init__(
        self,
        *,
        always_on_top: bool,
        theme: ThemeMode,
        auto_start: AutoStartManager,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._auto_start = auto_start
        self.available = QSystemTrayIcon.isSystemTrayAvailable()
        self.tray = QSystemTrayIcon(build_status_icon(ConnectionState.SYNCING), parent)
        self.tray.setToolTip("Daily Pricing — Starting…")

        menu = QMenu()
        show_action = QAction("Show / Hide", menu)
        show_action.triggered.connect(self.toggle_requested.emit)
        menu.addAction(show_action)

        sync_action = QAction("Sync Now", menu)
        sync_action.triggered.connect(self.sync_requested.emit)
        menu.addAction(sync_action)

        menu.addSeparator()

        self.pin_action = QAction("Always on Top", menu)
        self.pin_action.setCheckable(True)
        self.pin_action.setChecked(always_on_top)
        self.pin_action.toggled.connect(self.always_on_top_toggled.emit)
        menu.addAction(self.pin_action)

        startup_label = "Start with Windows" if sys.platform == "win32" else "Start on Login"
        self.autostart_action = QAction(startup_label, menu)
        self.autostart_action.setCheckable(True)
        self.autostart_action.setChecked(auto_start.is_enabled())
        self.autostart_action.toggled.connect(self._on_autostart_toggled)
        menu.addAction(self.autostart_action)

        theme_menu = menu.addMenu("Theme")
        theme_group = QActionGroup(theme_menu)
        theme_group.setExclusive(True)
        for mode in ("system", "light", "dark"):
            action = QAction(mode.title(), theme_menu)
            action.setCheckable(True)
            action.setChecked(theme == mode)
            action.triggered.connect(lambda _checked, m=mode: self.theme_selected.emit(m))
            theme_group.addAction(action)
            theme_menu.addAction(action)

        menu.addSeparator()

        self.sign_in_action = QAction("Sign In to Edit…", menu)
        self.sign_in_action.triggered.connect(self.sign_in_requested.emit)
        menu.addAction(self.sign_in_action)

        self.account_action = QAction("Account Settings…", menu)
        self.account_action.triggered.connect(self.account_requested.emit)
        menu.addAction(self.account_action)

        self.sign_out_action = QAction("Lock Editing (Sign Out)", menu)
        self.sign_out_action.triggered.connect(self.sign_out_requested.emit)
        menu.addAction(self.sign_out_action)

        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self.quit_requested.emit)
        menu.addAction(quit_action)

        self.set_signed_in_editor(None)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_activated)

    def show(self) -> None:
        if self.available:
            self.tray.show()

    def hide(self) -> None:
        if self.available:
            self.tray.hide()

    def set_signed_in_editor(self, editor_name: str | None) -> None:
        signed_in = bool(editor_name)
        self.sign_in_action.setVisible(not signed_in)
        self.account_action.setVisible(signed_in)
        self.sign_out_action.setVisible(signed_in)
        if editor_name:
            self.sign_out_action.setText(f"Lock Editing ({editor_name})")

    def set_state(self, state: ConnectionState, detail: str) -> None:
        self.tray.setIcon(build_status_icon(state))
        self.tray.setToolTip(f"Daily Pricing — {detail}")

    def set_pin_checked(self, enabled: bool) -> None:
        self.pin_action.blockSignals(True)
        self.pin_action.setChecked(enabled)
        self.pin_action.blockSignals(False)

    def _on_autostart_toggled(self, enabled: bool) -> None:
        self._auto_start.set_enabled(enabled)
        self.auto_start_toggled.emit(enabled)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_requested.emit()