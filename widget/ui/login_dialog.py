from __future__ import annotations

import asyncio
import socket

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


class _LoginWorker(QThread):
    succeeded = Signal(object)  # StoredSession
    failed = Signal(str)

    def __init__(
        self,
        config: WidgetConfig,
        token_store: TokenStore,
        username: str,
        password: str,
        device_label: str,
    ) -> None:
        super().__init__()
        self._config = config
        self._token_store = token_store
        self._username = username
        self._password = password
        self._device_label = device_label

    def run(self) -> None:
        try:
            session = asyncio.run(self._perform_login())
        except (AuthRequiredError, NetworkError, ApiError) as exc:
            self.failed.emit(exc.message)
            return
        self.succeeded.emit(session)

    async def _perform_login(self) -> StoredSession:
        client = PricingApiClient(self._config, self._token_store)
        try:
            session = await client.login(self._username, self._password, self._device_label)
            if session.role != "admin":
                await client.logout()
                raise AuthRequiredError(
                    "This account is view-only. Sign in with an editor account to change prices."
                )
            return session
        finally:
            await client.aclose()


class LoginDialog(QDialog):
    """Simple one-time login dialog for non-technical team members."""

    def __init__(
        self,
        config: WidgetConfig,
        token_store: TokenStore,
        *,
        notice: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._token_store = token_store
        self._worker: _LoginWorker | None = None
        self.session: StoredSession | None = None

        self.setWindowTitle("Sign in to Edit — Daily Pricing")
        self.setModal(True)
        self.setFixedWidth(320)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = QLabel(
            "Viewing prices does not require a login. Sign in with an editor account to "
            "change prices — every update is recorded under your name."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.notice_label = QLabel(notice or "")
        self.notice_label.setWordWrap(True)
        self.notice_label.setStyleSheet("color: #b91c1c; font-size: 11px;")
        self.notice_label.setVisible(bool(notice))
        root.addWidget(self.notice_label)

        form = QFormLayout()
        self.username_input = QLineEdit()
        self.username_input.setPlaceholderText("e.g. rohan")
        self.password_input = QLineEdit()
        self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_input.setPlaceholderText("Password")
        form.addRow("Username", self.username_input)
        form.addRow("Password", self.password_input)
        root.addLayout(form)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        self.submit_btn = QPushButton("Sign In")
        self.submit_btn.setDefault(True)
        self.submit_btn.clicked.connect(self._on_submit)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.submit_btn)
        root.addLayout(buttons)

    def validate_inputs(self) -> tuple[str, str] | None:
        username = self.username_input.text().strip()
        password = self.password_input.text()
        if not username or not password:
            self._show_error("Enter both username and password.")
            return None
        return username, password

    def _show_error(self, message: str) -> None:
        self.notice_label.setText(message)
        self.notice_label.setVisible(True)

    def _set_busy(self, busy: bool) -> None:
        self.submit_btn.setEnabled(not busy)
        self.cancel_btn.setEnabled(not busy)
        self.username_input.setEnabled(not busy)
        self.password_input.setEnabled(not busy)
        self.submit_btn.setText("Signing in…" if busy else "Sign In")

    def _on_submit(self) -> None:
        creds = self.validate_inputs()
        if creds is None:
            return
        username, password = creds
        self.notice_label.setVisible(False)
        self._set_busy(True)

        device_label = socket.gethostname() or "Windows Desktop"
        worker = _LoginWorker(self._config, self._token_store, username, password, device_label)
        worker.succeeded.connect(self._on_success)
        worker.failed.connect(self._on_failure)
        self._worker = worker
        worker.start()

    def _on_success(self, session: StoredSession) -> None:
        self.session = session
        self._set_busy(False)
        self.accept()

    def _on_failure(self, message: str) -> None:
        self._set_busy(False)
        self._show_error(message)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(event)