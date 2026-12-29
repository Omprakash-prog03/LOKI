"""Qt application bootstrap: QApplication, theme, controller, window, tray."""

from __future__ import annotations

import sys
import threading
from typing import List, Optional

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from ...logging_setup import get_logger
from ...version import __version__
from ..controller import DesktopController
from .bridge import EngineBridge
from .icons import app_icon
from .mainwindow import MainWindow
from .theme import STYLESHEET
from .tray import LokiTray

log = get_logger("desktop.app")


def default_font_family() -> str:
    """The platform's UI font (Segoe UI on Windows, the system font elsewhere)."""
    if sys.platform == "win32":
        return "Segoe UI"
    if sys.platform == "darwin":
        return "SF Pro Text"
    return "Inter"


def create_application(argv: Optional[List[str]] = None) -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(list(argv or sys.argv[:1]))
    app.setApplicationName("LOKI")
    app.setApplicationDisplayName("LOKI")
    app.setOrganizationName("LOKI")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)  # closing to the tray must not quit
    font = QFont(default_font_family())
    font.setPointSize(10)
    app.setFont(font)
    app.setStyleSheet(STYLESHEET)
    return app


class DesktopShell:
    """Owns the objects the application keeps alive and wires them together."""

    def __init__(self, controller: Optional[DesktopController] = None, argv: Optional[List[str]] = None) -> None:
        self.qt_app = create_application(argv)
        self.controller = controller or DesktopController()
        self.bridge = EngineBridge(self.controller)
        self.window = MainWindow(self.controller, self.bridge)
        self.tray = LokiTray(self.controller, self.window)
        self._boot_thread: Optional[threading.Thread] = None
        self._quitting = False

    # ------------------------------------------------------------------ #
    def start(self, show: bool = True, wait_for_engine: bool = True) -> None:
        """Show the window and bring the engine up in the background."""
        if show:
            self.window.show()
        self.window.show_boot()
        self.controller.start_polling(interval=1.2)
        if wait_for_engine:
            self._boot_thread = threading.Thread(
                target=self._bootstrap_engine, name="loki-desktop-boot", daemon=True
            )
            self._boot_thread.start()

    def _bootstrap_engine(self) -> None:
        try:
            snapshot = self.controller.ensure_engine()
            if not snapshot.connected:
                self.controller.refresh()
                return
            boot = self.controller.wait_until_ready(timeout=180)
            self.controller.refresh()
            if boot.ready:
                log.info("Desktop attached to a ready engine")
        except Exception:  # noqa: BLE001 - reported through the boot panel
            log.exception("Desktop bootstrap failed")

    # ------------------------------------------------------------------ #
    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        try:
            self.controller.shutdown()
        finally:
            self.tray.hide()
            self.qt_app.quit()

    def run(self) -> int:
        self.qt_app.aboutToQuit.connect(self._on_about_to_quit)
        # Give the window a moment to paint before the engine work begins.
        QTimer.singleShot(120, lambda: self.start(show=True, wait_for_engine=True))
        return int(self.qt_app.exec())

    def _on_about_to_quit(self) -> None:
        if not self._quitting:
            self._quitting = True
            try:
                self.controller.shutdown()
            except Exception:  # pragma: no cover
                log.debug("controller shutdown failed", exc_info=True)


def run_desktop(
    controller: Optional[DesktopController] = None,
    argv: Optional[List[str]] = None,
    show: bool = True,
) -> int:
    """Launch the desktop application and block until it exits."""
    shell = DesktopShell(controller=controller, argv=argv)
    if not show:  # pragma: no cover - used by smoke tests
        shell.start(show=False, wait_for_engine=False)
        return 0
    return shell.run()


__all__ = ["DesktopShell", "run_desktop", "create_application"]
