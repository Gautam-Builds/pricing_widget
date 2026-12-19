from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, Protocol

logger = logging.getLogger(__name__)

APP_REG_NAME = "DailyPricingWidget"
LINUX_DESKTOP_NAME = "daily-pricing-widget.desktop"

ThemeMode = Literal["system", "light", "dark"]


@dataclass(frozen=True)
class StoredSession:
    access_token: str
    refresh_token: str
    user_id: int
    username: str
    display_name: str
    role: Literal["admin", "viewer"]
    server_url: str


class TokenStore(Protocol):
    def load(self) -> StoredSession | None: ...

    def save(self, session: StoredSession) -> None: ...

    def clear(self) -> None: ...


class AutoStartManager(Protocol):
    def is_enabled(self) -> bool: ...

    def set_enabled(self, enabled: bool) -> None: ...


def _atomic_write_bytes(path: Path, data: bytes, *, file_mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if file_mode is not None and sys.platform != "win32":
        os.chmod(path.parent, 0o700)

    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if file_mode is not None and sys.platform != "win32":
            os.chmod(tmp_path, file_mode)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _parse_session_bytes(raw: bytes) -> StoredSession | None:
    try:
        data = json.loads(raw.decode("utf-8"))
        role = data["role"]
        if role not in ("admin", "viewer"):
            return None
        return StoredSession(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]),
            user_id=int(data["user_id"]),
            username=str(data["username"]),
            display_name=str(data["display_name"]),
            role=role,
            server_url=str(data["server_url"]),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        logger.warning("Ignoring unreadable stored session: %s", exc)
        return None


class LinuxFileTokenStore:
    """Per-user token store using restrictive POSIX permissions (0600 file in 0700 dir)."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> StoredSession | None:
        if not self._path.exists():
            return None
        try:
            return _parse_session_bytes(self._path.read_bytes())
        except OSError as exc:
            logger.warning("Failed to read token file %s: %s", self._path, exc)
            return None

    def save(self, session: StoredSession) -> None:
        payload = json.dumps(asdict(session)).encode("utf-8")
        _atomic_write_bytes(self._path, payload, file_mode=0o600)

    def clear(self) -> None:
        try:
            self._path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to delete token file %s: %s", self._path, exc)


class WindowsDpapiTokenStore:
    """Per-user encrypted token store backed by Windows DPAPI (CurrentUser scope)."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> StoredSession | None:
        if not self._path.exists():
            return None
        try:
            import win32crypt  # type: ignore[import-not-found]

            encrypted = self._path.read_bytes()
            _desc, plain = win32crypt.CryptUnprotectData(encrypted, None, None, None, 0)
            return _parse_session_bytes(plain)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("Failed to decrypt DPAPI token store %s: %s", self._path, exc)
            return None

    def save(self, session: StoredSession) -> None:
        import win32crypt  # type: ignore[import-not-found]

        payload = json.dumps(asdict(session)).encode("utf-8")
        encrypted = win32crypt.CryptProtectData(payload, APP_REG_NAME, None, None, None, 0)
        _atomic_write_bytes(self._path, encrypted)

    def clear(self) -> None:
        try:
            self._path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to delete token file %s: %s", self._path, exc)


def create_token_store(path: Path) -> TokenStore:
    if sys.platform == "win32":
        return WindowsDpapiTokenStore(path)
    return LinuxFileTokenStore(path)


def _format_exec_command(parts: list[str]) -> str:
    quoted: list[str] = []
    for part in parts:
        if any(ch.isspace() or ch in '"\\' for ch in part):
            escaped = part.replace("\\", "\\\\").replace('"', '\\"')
            quoted.append(f'"{escaped}"')
        else:
            quoted.append(part)
    return " ".join(quoted)


def default_autostart_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--minimized"]
    return [sys.executable, "-m", "widget.main", "--minimized"]


class LinuxDesktopAutoStart:
    """XDG autostart `.desktop` entry manager for Linux development."""

    def __init__(
        self,
        command: list[str] | None = None,
        autostart_dir: Path | None = None,
    ) -> None:
        self._command = command or default_autostart_command()
        if autostart_dir is None:
            xdg_config = os.getenv("XDG_CONFIG_HOME")
            base = Path(xdg_config) if xdg_config else (Path.home() / ".config")
            autostart_dir = base / "autostart"
        self._desktop_file = autostart_dir / LINUX_DESKTOP_NAME

    @property
    def desktop_file(self) -> Path:
        return self._desktop_file

    def is_enabled(self) -> bool:
        return self._desktop_file.exists()

    def set_enabled(self, enabled: bool) -> None:
        if not enabled:
            self._desktop_file.unlink(missing_ok=True)
            return
        exec_line = _format_exec_command(self._command)
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Daily Pricing Widget\n"
            "Comment=Centralised daily commodity pricing widget\n"
            f"Exec={exec_line}\n"
            "Terminal=false\n"
            "X-GNOME-Autostart-enabled=true\n"
        )
        _atomic_write_bytes(self._desktop_file, content.encode("utf-8"))


class WindowsRegistryAutoStart:
    """HKCU Run-key auto-start manager (requires no Windows administrator elevation)."""

    RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

    def __init__(self, command: list[str] | None = None) -> None:
        self._command = command or default_autostart_command()

    def is_enabled(self) -> bool:
        import winreg  # type: ignore[import-not-found]

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.RUN_KEY, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, APP_REG_NAME)
                return bool(value)
        except OSError:
            return False

    def set_enabled(self, enabled: bool) -> None:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            self.RUN_KEY,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                winreg.SetValueEx(
                    key,
                    APP_REG_NAME,
                    0,
                    winreg.REG_SZ,
                    _format_exec_command(self._command),
                )
            else:
                try:
                    winreg.DeleteValue(key, APP_REG_NAME)
                except FileNotFoundError:
                    logger.debug("Auto-start registry entry already absent.")


def create_auto_start_manager(command: list[str] | None = None) -> AutoStartManager:
    if sys.platform == "win32":
        return WindowsRegistryAutoStart(command=command)
    return LinuxDesktopAutoStart(command=command)


@dataclass
class WidgetSettings:
    width: int = 340
    height: int = 460
    x: int | None = None
    y: int | None = None
    always_on_top: bool = True
    theme: ThemeMode = "system"
    auto_start: bool = False


class SettingsStore:
    """Atomic JSON store for window geometry and viewer UI preferences."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> WidgetSettings:
        if not self._path.exists():
            return WidgetSettings()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            theme = raw.get("theme", "system")
            if theme not in ("system", "light", "dark"):
                theme = "system"
            return WidgetSettings(
                width=max(280, int(raw.get("width", 340))),
                height=max(260, int(raw.get("height", 460))),
                x=int(raw["x"]) if raw.get("x") is not None else None,
                y=int(raw["y"]) if raw.get("y") is not None else None,
                always_on_top=bool(raw.get("always_on_top", True)),
                theme=theme,
                auto_start=bool(raw.get("auto_start", False)),
            )
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Using default settings after failing to read %s: %s", self._path, exc)
            return WidgetSettings()

    def save(self, settings: WidgetSettings) -> None:
        payload = json.dumps(asdict(settings), indent=2).encode("utf-8")
        _atomic_write_bytes(self._path, payload)