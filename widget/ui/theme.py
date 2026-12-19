from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from widget.platform import ThemeMode
from widget.sync_client import ConnectionState

STATE_COLORS: dict[ConnectionState, str] = {
    ConnectionState.LIVE: "#16a34a",
    ConnectionState.SYNCING: "#2563eb",
    ConnectionState.OFFLINE: "#dc2626",
}


def resolve_dark_mode(mode: ThemeMode) -> bool:
    if mode == "dark":
        return True
    if mode == "light":
        return False
    app = QApplication.instance()
    if app is None:
        return False
    return app.palette().window().color().lightness() < 128


def build_stylesheet(mode: ThemeMode) -> str:
    dark = resolve_dark_mode(mode)
    if dark:
        bg = "#14181f"
        surface = "#1b212b"
        hover = "#242c38"
        border = "#2d3748"
        text = "#f1f5f9"
        muted = "#94a3b8"
        heading = "#7dd3fc"
        stale_bg = "#3b1d1d"
        stale_fg = "#fecaca"
        stale_border = "#7f1d1d"
        pending_bg = "#3b2e13"
        pending_fg = "#fcd34d"
        pending_border = "#854d0e"
        input_bg = "#0f172a"
    else:
        bg = "#f8fafc"
        surface = "#ffffff"
        hover = "#f1f5f9"
        border = "#e2e8f0"
        text = "#0f172a"
        muted = "#64748b"
        heading = "#334155"
        stale_bg = "#fef2f2"
        stale_fg = "#991b1b"
        stale_border = "#fecaca"
        pending_bg = "#fffbeb"
        pending_fg = "#92400e"
        pending_border = "#fde68a"
        input_bg = "#f8fafc"

    return f"""
    QWidget#RootCard {{
        background-color: {bg};
        border: 1px solid {border};
        border-radius: 10px;
    }}
    QLabel {{
        color: {text};
        background: transparent;
    }}
    QLabel#TitleLabel {{
        font-size: 13px;
        font-weight: 700;
        color: {text};
    }}
    QLabel#StatusPill {{
        font-size: 11px;
        font-weight: 600;
        padding: 2px 8px;
        border-radius: 9px;
        background-color: {surface};
        border: 1px solid {border};
    }}
    QFrame#HeaderBar, QFrame#FooterBar {{
        background-color: {surface};
        border: none;
    }}
    QFrame#HeaderBar {{
        border-top-left-radius: 10px;
        border-top-right-radius: 10px;
        border-bottom: 1px solid {border};
    }}
    QFrame#FooterBar {{
        border-bottom-left-radius: 10px;
        border-bottom-right-radius: 10px;
        border-top: 1px solid {border};
    }}
    QFrame#StaleBanner {{
        background-color: {stale_bg};
        border: 1px solid {stale_border};
        border-radius: 6px;
    }}
    QLabel#StaleText {{
        color: {stale_fg};
        font-size: 11px;
        font-weight: 500;
    }}
    QPushButton#HeaderBtn {{
        background: transparent;
        border: none;
        border-radius: 5px;
        color: {muted};
        font-size: 13px;
        padding: 2px 6px;
        min-width: 24px;
        min-height: 22px;
    }}
    QPushButton#HeaderBtn:hover {{
        background-color: {hover};
        color: {text};
    }}
    QPushButton#HeaderBtn:checked {{
        color: #2563eb;
        background-color: {hover};
    }}
    QScrollArea#RatesScroll, QWidget#RatesContainer {{
        background: transparent;
        border: none;
    }}
    QLabel#CategoryHeading {{
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 0.6px;
        color: {heading};
        padding-top: 8px;
        padding-bottom: 2px;
    }}
    QFrame#ItemRow {{
        background-color: {surface};
        border: 1px solid {border};
        border-radius: 6px;
    }}
    QFrame#ItemRow:hover {{
        background-color: {hover};
    }}
    QLabel#ItemName {{
        font-size: 12px;
        color: {text};
    }}
    QLabel#ItemPrice {{
        font-family: "Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Liberation Mono", monospace;
        font-size: 13px;
        font-weight: 700;
        color: {text};
    }}
    QLabel#CopiedBadge {{
        font-size: 10px;
        font-weight: 700;
        color: #16a34a;
    }}
    QLabel#EmptyLabel, QLabel#FooterText {{
        font-size: 10px;
        color: {muted};
    }}

    QFrame#PendingBanner {{
        background-color: {pending_bg};
        border: 1px solid {pending_border};
        border-radius: 6px;
    }}
    QLabel#PendingText {{
        color: {pending_fg};
        font-size: 11px;
        font-weight: 500;
    }}
    QPushButton#SmallActionBtn {{
        background-color: {surface};
        border: 1px solid {border};
        border-radius: 5px;
        color: {text};
        font-size: 11px;
        padding: 3px 8px;
    }}
    QPushButton#SmallActionBtn:hover {{
        background-color: {hover};
    }}
    QPushButton#MiniIconBtn {{
        background: transparent;
        border: none;
        border-radius: 4px;
        color: {muted};
        font-size: 11px;
        padding: 1px 4px;
        min-width: 18px;
        min-height: 18px;
    }}
    QPushButton#MiniIconBtn:hover {{
        background-color: {hover};
        color: {text};
    }}
    QFrame#ItemRow[changed="up"] {{
        border-left: 3px solid #16a34a;
    }}
    QFrame#ItemRow[changed="down"] {{
        border-left: 3px solid #dc2626;
    }}
    QLabel#DeltaUp {{
        font-size: 10px;
        font-weight: 700;
        color: #16a34a;
    }}
    QLabel#DeltaDown {{
        font-size: 10px;
        font-weight: 700;
        color: #dc2626;
    }}
    QLabel#PendingBadge {{
        font-size: 10px;
        font-weight: 700;
        color: {pending_fg};
        background-color: {pending_bg};
        border: 1px solid {pending_border};
        border-radius: 4px;
        padding: 0px 4px;
    }}
    QLineEdit#InlinePriceInput {{
        background-color: {input_bg};
        border: 1px solid {border};
        border-radius: 4px;
        color: {text};
        font-family: "Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Liberation Mono", monospace;
        font-size: 12px;
        font-weight: 700;
        padding: 2px 5px;
    }}
    QLineEdit#InlinePriceInput:focus {{
        border: 1px solid #2563eb;
    }}
    QLineEdit#InlinePriceInput[invalid="true"] {{
        border: 1px solid #dc2626;
    }}
    QFrame#AdminFooterBar {{
        background-color: {surface};
        border-top: 1px solid {border};
    }}

    """


def build_status_icon(state: ConnectionState) -> QIcon:
    """Draw a crisp 32x32 badge icon mirroring the live connection state."""
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    # Dark slate tile with INR glyph
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#1e293b"))
    painter.drawRoundedRect(2, 2, 28, 28, 7, 7)

    painter.setPen(QColor("#f8fafc"))
    font = painter.font()
    font.setBold(True)
    font.setPointSize(13)
    painter.setFont(font)
    painter.drawText(2, 2, 28, 28, Qt.AlignmentFlag.AlignCenter, "₹")

    # Corner status dot
    painter.setPen(QColor("#0f172a"))
    painter.setBrush(QColor(STATE_COLORS[state]))
    painter.drawEllipse(19, 19, 11, 11)
    painter.end()
    return QIcon(pixmap)