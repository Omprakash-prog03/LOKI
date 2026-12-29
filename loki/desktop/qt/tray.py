"""System tray icon: Open LOKI, Status, Restart AI, Diagnostics, Exit."""

from __future__ import annotations

import threading
from typing import Any, Dict, Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from ...logging_setup import get_logger
from ..state import StatusSnapshot
from .icons import app_icon

log = get_logger("desktop.tray")


class LokiTray(QObject):
    """Thin wrapper around ``QSystemTrayIcon``.

    The menu entries mirror :meth:`DesktopController.tray_actions`, so the
    behaviour is testable without a real tray (which many CI machines lack).
    """

    triggered = Signal(str)

    def __init__(
        self,
        controller: Any,
        window: Any,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.window = window
        self._actions: Dict[str, QAction] = {}
        self._tray: Optional[QSystemTrayIcon] = None
        self._menu = QMenu()

        for action in controller.tray_actions():
            entry = QAction(action["label"], self._menu)
            entry.triggered.connect(lambda _=False, key=action["id"]: self.activate(key))
            self._actions[action["id"]] = entry
            self._menu.addAction(entry)

        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = QSystemTrayIcon(app_icon(), self)
            self._tray.setToolTip("LOKI")
            self._tray.setContextMenu(self._menu)
            self._tray.activated.connect(self._on_activated)
            self._tray.show()
        else:  # pragma: no cover - headless CI / no tray in the session
            log.info("No system tray in this session; the window and taskbar remain available")

        controller.add_listener(self._on_controller_event)
        window.minimizedToTray.connect(self._on_minimized)

    # ------------------------------------------------------------------ #
    @property
    def available(self) -> bool:
        return self._tray is not None

    def actions(self) -> Dict[str, str]:
        return {key: action.text() for key, action in self._actions.items()}

    def _on_activated(self, reason: Any) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.activate("open")

    def _on_minimized(self) -> None:
        self.notify("LOKI is still running", "Use the tray icon to open the window again.")

    # ------------------------------------------------------------------ #
    def activate(self, action: str) -> Dict[str, Any]:
        """Run a tray action (also called by tests and by the window)."""
        self.triggered.emit(action)
        if action == "open":
            self.show_window()
            result = self.controller.tray_action(action)
            return result
        if action == "exit":
            self._quit()
            return {"ok": True, "action": "exit", "quit": True}
        if action == "restart_ai":
            self.notify("Restarting AI", "Discovery, model load and inference test are running…")
            threading.Thread(target=self._restart_ai_async, name="loki-tray-restart", daemon=True).start()
            return {"ok": True, "action": action, "started": True}
        if action == "diagnostics":
            self.show_window()
            result = self.controller.tray_action(action)
            window = self.window
            if hasattr(window, "set_panel"):
                window.set_panel(3)
            return result
        if action == "status":
            result = self.controller.tray_action(action)
            snapshot: StatusSnapshot = self.controller.snapshot
            self.notify(
                f"LOKI {snapshot.system_status}",
                f"{snapshot.header_status} · engine {snapshot.pid or '—'} · {snapshot.uptime}",
            )
            return result
        return {"ok": False, "error": f"unknown tray action '{action}'"}

    def _restart_ai_async(self) -> None:
        result = self.controller.restart_ai()
        if result.get("ok"):
            self.notify("LOKI AI restarted", f"Active model: {result.get('model')} via {result.get('provider')}")
        else:
            reason = result.get("error") or result.get("reason") or "unknown error"
            self.notify("LOKI could not restart the AI", str(reason))

    def _quit(self) -> None:
        window = self.window
        if hasattr(window, "force_quit"):
            window.force_quit()
        self.hide()

    # ------------------------------------------------------------------ #
    def show_window(self) -> None:
        window = self.window
        window.show()
        try:
            from PySide6.QtCore import Qt

            window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
        except Exception:  # pragma: no cover - older Qt builds
            log.debug("could not clear the minimised window state", exc_info=True)
        window.raise_()
        window.activateWindow()

    def notify(self, title: str, body: str = "") -> None:
        if self._tray is not None:
            try:
                self._tray.showMessage(title, body, app_icon(), 5000)
                return
            except Exception:  # pragma: no cover - platform quirks
                log.debug("tray notification failed", exc_info=True)
        window = self.window
        if hasattr(window, "statusBar"):
            window.statusBar().showMessage(f"{title} — {body}", 6000)

    def _on_controller_event(self, event: str, payload: Any) -> None:
        if self._tray is None:
            return
        if event == "status":
            snapshot: StatusSnapshot = payload
            if snapshot.connected and snapshot.active_model:
                self._tray.setToolTip(f"LOKI · {snapshot.active_model} ({snapshot.lifecycle_state})")
            elif snapshot.connected:
                self._tray.setToolTip(f"LOKI · {snapshot.system_status}")
            else:
                self._tray.setToolTip("LOKI · engine offline")

    def hide(self) -> None:
        if self._tray is not None:
            self._tray.hide()


__all__ = ["LokiTray"]
