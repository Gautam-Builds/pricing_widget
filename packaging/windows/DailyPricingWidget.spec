from __future__ import annotations

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

REPO_ROOT = Path(SPECPATH).resolve().parent.parent  # noqa: F821
SPEC_DIR = Path(SPECPATH).resolve()  # noqa: F821

BUILD_CONFIG_FILE = REPO_ROOT / "widget" / "_build_config.py"
ICON_FILE = SPEC_DIR / "app.ico"
VERSION_FILE = SPEC_DIR / "version_info.txt"

if not BUILD_CONFIG_FILE.exists():
    raise SystemExit(
        "Missing widget/_build_config.py. Run packaging/windows/prepare_build.py first."
    )
if not ICON_FILE.exists():
    raise SystemExit(
        "Missing packaging/windows/app.ico. Run packaging/windows/prepare_build.py first."
    )
if not VERSION_FILE.exists():
    raise SystemExit(
        "Missing packaging/windows/version_info.txt. Run packaging/windows/prepare_build.py first."
    )

# Exclude heavy Qt add-ons (pyside6-webengine/pdf), backend-only libs, and test tools.
EXCLUDED_MODULES = [
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel",
    "PySide6.QtWebSockets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtSql",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DAnimation",
    "PySide6.QtBluetooth",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtLocation",
    "PySide6.QtPositioning",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtTest",
    "PySide6.QtUiTools",
    "PySide6.QtNfc",
    "PySide6.QtDBus",
    "backend",
    "fastapi",
    "uvicorn",
    "argon2",
    "jwt",
    "pydantic",
    "dotenv",
    "pytest",
    "_pytest",
    "pytestqt",
    "ruff",
]

_UNUSED_QT_SUBSTRINGS = (
    "qt6webengine",
    "qtwebengine",
    "qt6pdf",
    "qt6quick",
    "qt6qml",
    "qt6multimedia",
    "qt6designer",
    "qt6sql",
    "qt63d",
    "qt6charts",
    "qt6datavisualization",
    "qt6location",
    "qt6positioning",
    "qt6sensors",
    "qt6serialport",
    "qt6nfc",
    "qt6test",
    "qt6help",
    "qt6bluetooth",
    "qt6webchannel",
    "qt6websockets",
)


def _keep_entry(entry: tuple[str, ...]) -> bool:
    name = entry[0].replace("\\", "/").lower()
    return not any(token in name for token in _UNUSED_QT_SUBSTRINGS)


certifi_datas = collect_data_files("certifi")

a = Analysis(  # noqa: F821
    [str(REPO_ROOT / "widget" / "main.py")],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=certifi_datas,
    hiddenimports=[
        "widget._build_config",
        "shared.money",
        "websockets.asyncio.client",
        "win32crypt",
        "pywintypes",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDED_MODULES,
    noarchive=False,
    optimize=0,
)

a.binaries = [entry for entry in a.binaries if _keep_entry(entry)]
a.datas = [entry for entry in a.datas if _keep_entry(entry)]

pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DailyPricingWidget",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_FILE),
    version=str(VERSION_FILE),
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DailyPricingWidget",
)