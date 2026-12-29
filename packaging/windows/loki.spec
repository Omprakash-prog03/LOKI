# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build for LOKI on Windows.

Produces a *one-folder* distribution containing two executables:

    LOKI.exe     native Qt window (windowed, no console)
    loki.exe     terminal client (console) — this is what goes on PATH

Why one-folder: LOKI's engine is started as a separate process that imports the
same package (`python -m loki engine`).  A one-file build would unpack itself to
a temporary directory per launch, so the engine and the window would run from
different copies.  One-folder keeps a single install tree that the engine, the
CLI and the desktop all share.

No model weights are bundled: the installer and this build ship code only.
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).resolve().parents[2]  # noqa: F821 - provided by PyInstaller
ENTRY_DESKTOP = str(ROOT / "packaging" / "windows" / "entry_desktop.py")
ENTRY_CLI = str(ROOT / "packaging" / "windows" / "entry_cli.py")
ICON = str(ROOT / "loki" / "assets" / "loki.ico")

datas = [
    (str(ROOT / "loki" / "web" / "static"), "loki/web/static"),
    (str(ROOT / "loki" / "assets"), "loki/assets"),
]
# Qt plugins (platforms, styles, image formats) ship as data files.
datas += collect_data_files("PySide6", includes=["plugins/**", "translations/**"])

hiddenimports = [
    "loki.desktop",
    "loki.desktop.main",
    "loki.desktop.controller",
    "loki.desktop.state",
    "loki.desktop.qt",
    "loki.desktop.qt.app",
    "loki.desktop.qt.mainwindow",
    "loki.desktop.qt.tray",
    "loki.desktop.qt.views",
    "loki.cli.main",
    "loki.cli.engine_commands",
    "loki.cli.fallback",
    "loki.cli.pathenv",
    "loki.cli.uninstall",
    "loki.daemon",
    "loki.client",
    "loki.instance",
    "loki.download",
    "loki.web.api",
    "loki.web.auth",
    "loki.web.server",
]

excludes = ["tkinter", "test", "unittest", "pydoc_data", "PySide6.QtWebEngineCore", "PySide6.QtQuick"]

block_cipher = None

a_desktop = Analysis(
    [ENTRY_DESKTOP],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes,
    cipher=block_cipher,
    noarchive=False,
)
a_cli = Analysis(
    [ENTRY_CLI],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=[name for name in hiddenimports if name.startswith("loki.")],
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes + ["PySide6"],
    cipher=block_cipher,
    noarchive=False,
)

# Share the pure-Python package between both executables instead of shipping it twice.
MERGE((a_desktop, "LOKI", "LOKI"), (a_cli, "loki", "loki"))

pyz_desktop = PYZ(a_desktop.pure, a_desktop.zipped_data, cipher=block_cipher)
pyz_cli = PYZ(a_cli.pure, a_cli.zipped_data, cipher=block_cipher)

exe_desktop = EXE(
    pyz_desktop,
    a_desktop.scripts,
    [],
    exclude_binaries=True,
    name="LOKI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=ICON,
    version=str(ROOT / "packaging" / "windows" / "version_desktop.txt"),
)

exe_cli = EXE(
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="loki",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=ICON,
    version=str(ROOT / "packaging" / "windows" / "version_cli.txt"),
)

coll = COLLECT(
    exe_desktop,
    a_desktop.binaries,
    a_desktop.zipfiles,
    a_desktop.datas,
    exe_cli,
    a_cli.binaries,
    a_cli.zipfiles,
    a_cli.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="LOKI",
)
