from __future__ import annotations

from datetime import UTC, datetime, time
from typing import Any

from PySide6.QtCore import QDate, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from shared.money import format_inr, format_inr_diff, parse_inr_to_paise
from widget.cache import CachedCategory, format_local_timestamp, format_plain_decimal
from widget.outbox import OutboxEntry

_HISTORY_PAGE_SIZE = 100


def confirm_delete(parent: QWidget | None, title: str, message: str) -> bool:
    """Confirm destructive category or item deletion while noting history preservation."""
    reply = QMessageBox.question(
        parent,
        title,
        message,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return reply == QMessageBox.StandardButton.Yes


class CategoryDialog(QDialog):
    """Add or rename a Level-1 main heading."""

    def __init__(
        self,
        *,
        title: str,
        initial_name: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setFixedWidth(300)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        form = QFormLayout()
        self.name_input = QLineEdit(initial_name)
        self.name_input.setPlaceholderText("e.g. Type 4")
        self.name_input.setMaxLength(100)
        form.addRow("Main Heading", self.name_input)
        root.addLayout(form)

        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #b91c1c; font-size: 11px;")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("Save")
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self._on_accept)
        btns.addWidget(cancel_btn)
        btns.addWidget(self.save_btn)
        root.addLayout(btns)

    def value(self) -> str | None:
        cleaned = self.name_input.text().strip()
        if not cleaned:
            self.error_label.setText("Enter a main heading name.")
            self.error_label.setVisible(True)
            return None
        return cleaned

    def _on_accept(self) -> None:
        if self.value() is not None:
            self.accept()


class ItemDialog(QDialog):
    """Add or edit/move a Level-2 subheading with strict 2-decimal INR validation."""

    def __init__(
        self,
        categories: list[CachedCategory],
        *,
        title: str,
        selected_category_id: int,
        initial_name: str = "",
        initial_price_paise: int | None = None,
        show_price_field: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._show_price_field = show_price_field
        self.setWindowTitle(title)
        self.setModal(True)
        self.setFixedWidth(320)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        form = QFormLayout()
        self.category_combo = QComboBox()
        selected_idx = 0
        for idx, cat in enumerate(categories):
            self.category_combo.addItem(cat.name, cat.id)
            if cat.id == selected_category_id:
                selected_idx = idx
        self.category_combo.setCurrentIndex(selected_idx)
        form.addRow("Main Heading", self.category_combo)

        self.name_input = QLineEdit(initial_name)
        self.name_input.setPlaceholderText("e.g. Copper Rod")
        self.name_input.setMaxLength(120)
        form.addRow("Subheading", self.name_input)

        self.price_input = QLineEdit(
            format_plain_decimal(initial_price_paise) if initial_price_paise is not None else ""
        )
        self.price_input.setPlaceholderText("e.g. 845.50")
        if show_price_field:
            form.addRow("Price (₹)", self.price_input)
        root.addLayout(form)

        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #b91c1c; font-size: 11px;")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("Save")
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self._on_accept)
        btns.addWidget(cancel_btn)
        btns.addWidget(self.save_btn)
        root.addLayout(btns)

    def values(self) -> tuple[int, str, int | None] | None:
        cat_id = self.category_combo.currentData()
        if cat_id is None:
            self._show_error("Select a main heading.")
            return None
        name = self.name_input.text().strip()
        if not name:
            self._show_error("Enter a subheading name.")
            return None

        price_paise: int | None = None
        if self._show_price_field:
            try:
                price_paise = parse_inr_to_paise(self.price_input.text())
            except (ValueError, TypeError) as exc:
                self._show_error(str(exc))
                return None

        return int(cat_id), name, price_paise

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(True)

    def _on_accept(self) -> None:
        if self.values() is not None:
            self.accept()


class HistoryDialog(QDialog):
    """Pop-out price-change history browser with filters and pagination."""

    query_requested = Signal(dict)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Price Change History")
        self.resize(740, 440)
        self._categories: list[CachedCategory] = []
        self._offset = 0
        self._total = 0

        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Filter bar
        filters = QHBoxLayout()
        self.category_combo = QComboBox()
        self.category_combo.currentIndexChanged.connect(self._on_category_changed)
        self.item_combo = QComboBox()

        self.from_check = QCheckBox("From")
        self.from_date = QDateEdit(QDate.currentDate().addDays(-7))
        self.from_date.setCalendarPopup(True)
        self.from_date.setEnabled(False)
        self.from_check.toggled.connect(self.from_date.setEnabled)

        self.to_check = QCheckBox("To")
        self.to_date = QDateEdit(QDate.currentDate())
        self.to_date.setCalendarPopup(True)
        self.to_date.setEnabled(False)
        self.to_check.toggled.connect(self.to_date.setEnabled)

        self.apply_btn = QPushButton("Apply")
        self.apply_btn.clicked.connect(self._reset_and_query)

        filters.addWidget(QLabel("Heading:"))
        filters.addWidget(self.category_combo, 1)
        filters.addWidget(QLabel("Item:"))
        filters.addWidget(self.item_combo, 1)
        filters.addWidget(self.from_check)
        filters.addWidget(self.from_date)
        filters.addWidget(self.to_check)
        filters.addWidget(self.to_date)
        filters.addWidget(self.apply_btn)
        root.addLayout(filters)

        self.status_label = QLabel("Loading history…")
        self.status_label.setStyleSheet("font-size: 11px; color: #64748b;")
        root.addWidget(self.status_label)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["Heading", "Item", "Previous", "New", "Diff", "Updated At", "By"]
        )
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self.table, 1)

        # Pagination bar
        pager = QHBoxLayout()
        self.page_label = QLabel("0 entries")
        self.prev_btn = QPushButton("Previous")
        self.prev_btn.clicked.connect(self._prev_page)
        self.next_btn = QPushButton("Next")
        self.next_btn.clicked.connect(self._next_page)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        pager.addWidget(self.page_label, 1)
        pager.addWidget(self.prev_btn)
        pager.addWidget(self.next_btn)
        pager.addWidget(close_btn)
        root.addLayout(pager)

    def set_categories(self, categories: list[CachedCategory]) -> None:
        current_cat = self.category_combo.currentData()
        self._categories = categories
        self.category_combo.blockSignals(True)
        self.category_combo.clear()
        self.category_combo.addItem("All Headings", None)
        restore_idx = 0
        for idx, cat in enumerate(categories, start=1):
            self.category_combo.addItem(cat.name, cat.id)
            if cat.id == current_cat:
                restore_idx = idx
        self.category_combo.setCurrentIndex(restore_idx)
        self.category_combo.blockSignals(False)
        self._rebuild_item_combo()

    def _on_category_changed(self) -> None:
        self._rebuild_item_combo()

    def _rebuild_item_combo(self) -> None:
        selected_cat_id = self.category_combo.currentData()
        current_item_id = self.item_combo.currentData()
        self.item_combo.clear()
        self.item_combo.addItem("All Items", None)
        restore_idx = 0
        idx = 1
        for cat in self._categories:
            if selected_cat_id is not None and cat.id != selected_cat_id:
                continue
            for item in cat.items:
                label = item.name if selected_cat_id is not None else f"{cat.name} / {item.name}"
                self.item_combo.addItem(label, item.id)
                if item.id == current_item_id:
                    restore_idx = idx
                idx += 1
        self.item_combo.setCurrentIndex(restore_idx)

    def build_query_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {
            "category_id": self.category_combo.currentData(),
            "item_id": self.item_combo.currentData(),
            "since": None,
            "until": None,
            "limit": _HISTORY_PAGE_SIZE,
            "offset": self._offset,
        }
        if self.from_check.isChecked():
            qd = self.from_date.date()
            start_local = datetime.combine(
                qd.toPython(), time(0, 0, 0)
            ).astimezone()
            params["since"] = start_local.astimezone(UTC).isoformat(timespec="seconds")
        if self.to_check.isChecked():
            qd = self.to_date.date()
            end_local = datetime.combine(
                qd.toPython(), time(23, 59, 59)
            ).astimezone()
            params["until"] = end_local.astimezone(UTC).isoformat(timespec="seconds")
        return params

    def trigger_refresh(self) -> None:
        self.status_label.setStyleSheet("font-size: 11px; color: #64748b;")
        self.status_label.setText("Loading history…")
        self.query_requested.emit(self.build_query_params())

    def _reset_and_query(self) -> None:
        self._offset = 0
        self.trigger_refresh()

    def _prev_page(self) -> None:
        self._offset = max(0, self._offset - _HISTORY_PAGE_SIZE)
        self.trigger_refresh()

    def _next_page(self) -> None:
        if self._offset + _HISTORY_PAGE_SIZE < self._total:
            self._offset += _HISTORY_PAGE_SIZE
            self.trigger_refresh()

    def set_history(self, data: dict[str, Any]) -> None:
        entries = list(data.get("entries", []))
        self._total = int(data.get("total", len(entries)))
        self._offset = int(data.get("offset", 0))
        limit = int(data.get("limit", _HISTORY_PAGE_SIZE))

        self.table.setRowCount(len(entries))
        for row_idx, entry in enumerate(entries):
            prev_text = entry.get("previous_price_formatted") or "Initial"
            new_text = str(entry.get("new_price_formatted", "—"))
            diff_raw = entry.get("diff_paise")
            diff_text = format_inr_diff(int(diff_raw)) if diff_raw is not None else "—"

            cells = [
                QTableWidgetItem(str(entry.get("category_name", ""))),
                QTableWidgetItem(str(entry.get("item_name", ""))),
                QTableWidgetItem(prev_text),
                QTableWidgetItem(new_text),
                QTableWidgetItem(diff_text),
                QTableWidgetItem(format_local_timestamp(entry.get("changed_at"))),
                QTableWidgetItem(str(entry.get("changed_by_name", ""))),
            ]
            for col in (2, 3, 4):
                cells[col].setTextAlignment(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
            if diff_raw is not None:
                if int(diff_raw) > 0:
                    cells[4].setForeground(QColor("#16a34a"))
                elif int(diff_raw) < 0:
                    cells[4].setForeground(QColor("#dc2626"))
            for col_idx, cell in enumerate(cells):
                self.table.setItem(row_idx, col_idx, cell)

        if self._total == 0:
            self.page_label.setText("No matching entries")
            self.status_label.setText("No price changes matched the selected filters.")
        else:
            start = self._offset + 1
            end = min(self._total, self._offset + len(entries))
            self.page_label.setText(f"Showing {start}–{end} of {self._total}")
            self.status_label.setText("Price history loaded.")

        self.prev_btn.setEnabled(self._offset > 0)
        self.next_btn.setEnabled(self._offset + limit < self._total)

    def set_error(self, message: str) -> None:
        self.status_label.setStyleSheet("font-size: 11px; color: #b91c1c;")
        self.status_label.setText(f"Could not load history: {message}")


class ConflictDialog(QDialog):
    """Side-by-side resolution prompt for HTTP 409 conflicts and failed queued edits."""

    keep_server_chosen = Signal(int)
    apply_mine_chosen = Signal(int)
    discard_chosen = Signal(int)

    def __init__(self, entry: OutboxEntry, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.entry = entry
        is_version_conflict = (
            entry.status == "conflict"
            and entry.conflict_code == "version_conflict"
            and entry.server_current is not None
            and "version" in entry.server_current
        )
        self.setWindowTitle(
            "Resolve Update Conflict" if is_version_conflict else "Queued Update Failed"
        )
        self.setModal(True)
        self.setFixedWidth(400)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        header = QLabel(
            f"<b>{entry.label}</b> — {entry.conflict_message or 'Update needs review.'}"
        )
        header.setWordWrap(True)
        root.addWidget(header)

        form = QFormLayout()
        mine_text = self._describe_mine(entry)
        self.mine_label = QLabel(mine_text)
        self.mine_label.setWordWrap(True)
        form.addRow("Your queued edit:", self.mine_label)

        if entry.server_current is not None:
            server_text = self._describe_server(entry.server_current)
            self.server_label = QLabel(server_text)
            self.server_label.setWordWrap(True)
            form.addRow("Latest on server:", self.server_label)
        else:
            self.server_label = None
        root.addLayout(form)

        btns = QHBoxLayout()
        btns.addStretch(1)
        self.later_btn = QPushButton("Decide Later")
        self.later_btn.clicked.connect(self.reject)
        btns.addWidget(self.later_btn)

        if is_version_conflict:
            self.keep_btn = QPushButton("Keep Server")
            self.keep_btn.clicked.connect(self._on_keep_server)
            self.apply_btn = QPushButton("Apply Mine")
            self.apply_btn.setDefault(True)
            self.apply_btn.clicked.connect(self._on_apply_mine)
            self.discard_btn = None
            btns.addWidget(self.keep_btn)
            btns.addWidget(self.apply_btn)
        else:
            self.keep_btn = None
            self.apply_btn = None
            self.discard_btn = QPushButton("Discard Edit")
            self.discard_btn.setDefault(True)
            self.discard_btn.clicked.connect(self._on_discard)
            btns.addWidget(self.discard_btn)
        root.addLayout(btns)

    def _describe_mine(self, entry: OutboxEntry) -> str:
        p = entry.payload
        if entry.op_type == "price_updated":
            return format_inr(int(p["price_paise"]))
        if entry.op_type == "item_created":
            return f"Add '{p['name']}' at {format_inr(int(p['price_paise']))}"
        if entry.op_type == "category_created":
            return f"Add heading '{p['name']}'"
        if entry.op_type in ("category_deleted", "item_deleted"):
            return f"Delete '{entry.label}'"
        if entry.op_type == "category_updated":
            return f"Update heading '{p.get('name', entry.label)}'"
        if entry.op_type == "item_updated":
            return f"Update item '{p.get('name', entry.label)}'"
        return entry.op_type

    def _describe_server(self, current: dict[str, Any]) -> str:
        ts = format_local_timestamp(current.get("price_updated_at") or current.get("updated_at"))
        if "current_price_paise" in current:
            return f"{format_inr(int(current['current_price_paise']))} (updated {ts})"
        return f"{current.get('name', '')} (updated {ts})"

    def _on_keep_server(self) -> None:
        self.keep_server_chosen.emit(self.entry.id)
        self.accept()

    def _on_apply_mine(self) -> None:
        self.apply_mine_chosen.emit(self.entry.id)
        self.accept()

    def _on_discard(self) -> None:
        self.discard_chosen.emit(self.entry.id)
        self.accept()