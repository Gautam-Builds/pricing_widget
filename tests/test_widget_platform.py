from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from widget.config import http_to_ws_url
from widget.platform import (
    LinuxDesktopAutoStart,
    LinuxFileTokenStore,
    SettingsStore,
    StoredSession,
    WidgetSettings,
)


def _sample_session() -> StoredSession:
    return StoredSession(
        access_token="acc-token",
        refresh_token="ref-token",
        user_id=2,
        username="viewer1",
        display_name="Sales Viewer 1",
        role="viewer",
        server_url="https://rates.example.com",
    )


def test_http_to_ws_url_conversion() -> None:
    assert http_to_ws_url("http://127.0.0.1:8000") == "ws://127.0.0.1:8000/ws"
    assert http_to_ws_url("https://rates.example.com/") == "wss://rates.example.com/ws"
    assert http_to_ws_url("https://rates.example.com/api") == "wss://rates.example.com/api/ws"
    with pytest.raises(ValueError, match="Unsupported server URL scheme"):
        http_to_ws_url("ftp://example.com")


def test_linux_token_store_roundtrip_permissions_and_corruption(tmp_path: Path) -> None:
    token_path = tmp_path / "secure" / "session.dat"
    store = LinuxFileTokenStore(token_path)
    assert store.load() is None

    session = _sample_session()
    store.save(session)
    assert store.load() == session

    if sys.platform != "win32":
        mode = stat.S_IMODE(token_path.stat().st_mode)
        assert mode == 0o600

    token_path.write_text("{corrupt-json", encoding="utf-8")
    assert store.load() is None

    store.clear()
    assert not token_path.exists()


def test_linux_autostart_creates_and_removes_desktop_entry(tmp_path: Path) -> None:
    manager = LinuxDesktopAutoStart(
        command=["/opt/Pricing Widget/app", "--minimized"],
        autostart_dir=tmp_path / "autostart",
    )
    assert manager.is_enabled() is False

    manager.set_enabled(True)
    assert manager.is_enabled() is True
    content = manager.desktop_file.read_text(encoding="utf-8")
    assert 'Exec="/opt/Pricing Widget/app" --minimized' in content

    manager.set_enabled(False)
    assert manager.is_enabled() is False


def test_settings_store_persists_and_recovers_from_corruption(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    assert store.load() == WidgetSettings()

    custom = WidgetSettings(
        width=400,
        height=520,
        x=120,
        y=80,
        always_on_top=False,
        theme="dark",
        auto_start=True,
    )
    store.save(custom)
    assert store.load() == custom

    path.write_text("bad json", encoding="utf-8")
    assert store.load() == WidgetSettings()