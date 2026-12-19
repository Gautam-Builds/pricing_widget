from __future__ import annotations

import asyncio

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from widget.api_client import ApiError, AuthRequiredError, NetworkError, PricingApiClient
from widget.config import WidgetConfig
from widget.platform import StoredSession, TokenStore


class _AccountWorker(QThread):
    succeeded = Signal(object, int)  # StoredSession | None, revoked_other_sessions
    failed = Signal(str, bool)  # message, auth_lost

    def __init__(
        self,
        config: WidgetConfig,
        token_store: TokenStore,
        *,
        display_name: str | None,
        password_change: tuple[str, str] | None,
    ) -> None:
        super().__init__()
        self._config = config
        self._token_store = token_store
        self._display_name = display_name
        self._password_change = password_change

    def run(self) -> None:
        try:
            updated, revoked = asyncio.run(self._perform_updates())
        except AuthRequiredError as exc:
            self.failed.emit(exc.message, True)
            return
        except (NetworkError, ApiError) as exc:
            self.failed.emit(exc.message, False)
            return
        self.succeeded.emit(updated, revoked)

    async def _perform_updates(self) -> tuple[StoredSession | None, int]:
        client = PricingApiClient(self._config, self._token_store)
        updated: StoredSession | None = None
        revoked = 0
        try:
            if self._display_name is not None:
                updated = await client.update_display_name(self._display_name)
            if self._password_change is not None:
                cur_pw, new_pw = self._password_change
                res = await client.change_password(cur_pw, new_pw)
                revoked = int(res.get("revoked_other_sessions", 0))
            return updated, revoked
        finally:
            await client.aclose()


class AccountDialog(QDialog):
    """Self-service modal for updating the signed-in user's display name and password."""

    def __init__(
        self,
        config: WidgetConfig,
        token_store: TokenStore,
        session: StoredSession,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._token_store = token_store
        self._session = session
        self._worker: _AccountWorker | None = None
        self.updated_session: StoredSession | None = None
        self.revoked_other_sessions: int = 0
        self.session_lost: bool = False

        self.setWindowTitle("Account Settings — Daily Pricing")
        self.setModal(True)
        self.setFixedWidth(360)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = QLabel(
            f"Signed in as {session.username}. Leave password fields blank to update "
            "only your display name."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #b91c1c; font-size: 11px;")
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)

        form = QFormLayout()
        self.name_input = QLineEdit(session.display_name)
        self.name_input.setMaxLength(100)
        self.name_input.setPlaceholderText("Your display name")

        self.current_pw_input = QLineEdit()
        self.current_pw_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.current_pw_input.setPlaceholderText("Current password")

        self.new_pw_input = QLineEdit()
        self.new_pw_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.new_pw_input.setPlaceholderText("At least 10 characters")

        self.confirm_pw_input = QLineEdit()
        self.confirm_pw_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_pw_input.setPlaceholderText("Re-enter new password")

        form.addRow("Your Name", self.name_input)
        form.addRow("Current Password", self.current_pw_input)
        form.addRow("New Password", self.new_pw_input)
        form.addRow("Confirm Password", self.confirm_pw_input)
        root.addLayout(form)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("Save Changes")
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self._on_submit)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.save_btn)
        root.addLayout(buttons)

    def validate_changes(self) -> tuple[str | None, tuple[str, str] | None] | None:
        cleaned_name = self.name_input.text().strip()
        if not cleaned_name:
            self._show_error("Your name cannot be blank.")
            return None
        name_change = cleaned_name if cleaned_name != self._session.display_name else None

        cur_pw = self.current_pw_input.text()
        new_pw = self.new_pw_input.text()
        conf_pw = self.confirm_pw_input.text()

        password_change: tuple[str, str] | None = None
        if cur_pw or new_pw or conf_pw:
            if not (cur_pw and new_pw and conf_pw):
                self._show_error(
                    "Enter current, new, and confirm passwords to change your password."
                )
                return None
            if len(new_pw) < 10:
                self._show_error("New password must be at least 10 characters.")
                return None
            if new_pw != conf_pw:
                self._show_error("New password and confirmation do not match.")
                return None
            if new_pw == cur_pw:
                self._show_error("New password must differ from current password.")
                return None
            password_change = (cur_pw, new_pw)

        if name_change is None and password_change is None:
            self._show_error("No changes to save.")
            return None

        self.error_label.setVisible(False)
        return name_change, password_change

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(True)

    def _set_busy(self, busy: bool) -> None:
        self.save_btn.setEnabled(not busy)
        self.cancel_btn.setEnabled(not busy)
        self.name_input.setEnabled(not busy)
        self.current_pw_input.setEnabled(not busy)
        self.new_pw_input.setEnabled(not busy)
        self.confirm_pw_input.setEnabled(not busy)
        self.save_btn.setText("Saving…" if busy else "Save Changes")

    def _on_submit(self) -> None:
        validated = self.validate_changes()
        if validated is None:
            return
        name_change, password_change = validated
        self._set_busy(True)

        worker = _AccountWorker(
            self._config,
            self._token_store,
            display_name=name_change,
            password_change=password_change,
        )
        worker.succeeded.connect(self._on_success)
        worker.failed.connect(self._on_failure)
        self._worker = worker
        worker.start()

    def _on_success(self, updated_session: StoredSession | None, revoked: int) -> None:
        self._wait_worker()
        self.updated_session = updated_session or self._token_store.load()
        self.revoked_other_sessions = revoked
        self._set_busy(False)
        self.accept()

    def _on_failure(self, message: str, auth_lost: bool) -> None:
        self._wait_worker()
        latest = self._token_store.load()
        if latest is not None:
            self._session = latest
        if auth_lost:
            self.session_lost = True
        self._set_busy(False)
        self._show_error(message)

    def _wait_worker(self) -> None:
        if self._worker is not None:
            if self._worker.isRunning():
                self._worker.wait(5000)
            self._worker.deleteLater()
            self._worker = None

    def reject(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        super().reject()

    def closeEvent(self, event) -> None:
        self._wait_worker()
        super().closeEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(event)
