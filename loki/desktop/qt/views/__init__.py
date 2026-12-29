"""Panels of the LOKI desktop window.

Each panel is a pure presentation layer over
:class:`loki.desktop.controller.DesktopController`; no panel contains business
logic that the CLI or the engine does not also have.
"""

from .activity import ActivityView
from .ai_system import AiSystemView
from .chat import ChatView
from .diagnostics import DiagnosticsView
from .memory import MemoryView
from .settings import SettingsView

__all__ = [
    "ChatView",
    "AiSystemView",
    "MemoryView",
    "DiagnosticsView",
    "ActivityView",
    "SettingsView",
]
