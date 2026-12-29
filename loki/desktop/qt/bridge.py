"""Thread-safe bridge between the Qt widgets and the desktop controller.

The controller runs on worker threads (HTTP polling, chat streaming, download
watching).  Qt widgets must only be touched from the GUI thread, so the
controller's callbacks are re-emitted as Qt signals: with the default
``AutoConnection`` Qt queues them onto the GUI thread automatically.
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import QObject, Signal

from ..state import ChatLine, StatusSnapshot  # noqa: F401 - used in Signal() docs


class EngineBridge(QObject):
    statusChanged = Signal(object)      # StatusSnapshot
    bootChanged = Signal(object)        # BootSnapshot
    chatDelta = Signal(str)
    chatDone = Signal(object)           # ChatLine
    chatError = Signal(str, str)        # message, hint
    connectionChanged = Signal(object)  # StatusSnapshot
    aiRestarted = Signal(object)        # dict
    downloadProgress = Signal(object)   # dict
    downloadFinished = Signal(object)   # dict
    notification = Signal(str, str)     # level, message
    engineStopped = Signal(object)      # dict

    def __init__(self, controller: Any, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        controller.add_listener(self._on_event)

    # ------------------------------------------------------------------ #
    def _on_event(self, event: str, payload: Any) -> None:
        if event == "status":
            self.statusChanged.emit(payload)
        elif event == "boot":
            self.bootChanged.emit(payload)
        elif event == "connection":
            self.connectionChanged.emit(payload)
        elif event == "chat.user":
            pass
        elif event == "chat.reply":
            self.chatDone.emit(payload)
        elif event == "ai.restarted":
            self.aiRestarted.emit(payload)
        elif event == "download.progress":
            self.downloadProgress.emit(payload)
        elif event == "download.finished":
            self.downloadFinished.emit(payload)
        elif event == "engine.stopped":
            self.engineStopped.emit(payload)
        elif event in {"model.selected", "diagnostics", "settings", "cloud"}:
            self.notification.emit("info", event.replace(".", " ").replace("_", " "))
        elif event in {"engine.error", "engine.restarted"}:
            self.notification.emit("info" if event == "engine.restarted" else "error", event.replace(".", " "))

    def detach(self) -> None:
        try:
            self.controller.remove_listener(self._on_event)
        except Exception:  # pragma: no cover
            pass

    # ------------------------------------------------------------------ #
    @property
    def snapshot(self) -> StatusSnapshot:
        return self.controller.snapshot


__all__ = ["EngineBridge"]
