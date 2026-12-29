"""LOKI desktop application (native Qt shell over the headless engine).

``loki.desktop.controller`` and ``loki.desktop.state`` contain all of the
behaviour and are Qt-free; ``loki.desktop.qt`` is the thin PySide6 presentation
layer.  This keeps the desktop logic testable on headless machines.
"""

from .controller import ChatStream, DesktopController, WindowState
from .state import BootSnapshot, ChatLine, StatusSnapshot

__all__ = [
    "DesktopController",
    "ChatStream",
    "WindowState",
    "BootSnapshot",
    "ChatLine",
    "StatusSnapshot",
]
