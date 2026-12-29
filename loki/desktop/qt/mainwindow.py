"""The LOKI application window: nav rail, stacked panels, header, tray policy."""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from loki.version import CODENAME, __version__
from ..state import BootSnapshot, StatusSnapshot
from .icons import app_icon
from .views import ActivityView, AiSystemView, ChatView, DiagnosticsView, MemoryView, SettingsView
from .widgets import BootPanel, Pill, button

NAV_ITEMS = [
    ("chat", "CHAT"),
    ("ai", "AI SYSTEM"),
    ("memory", "MEMORY"),
    ("diagnostics", "DIAGNOSTICS"),
    ("activity", "ACTIVITY"),
    ("settings", "SETTINGS"),
]


class MainWindow(QMainWindow):
    """Native window hosting the panels; owns nothing but presentation state."""

    minimizedToTray = Signal()

    def __init__(self, controller: Any, bridge: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.bridge = bridge
        self._force_quit = False
        self._boot_timer = QTimer(self)
        self._boot_timer.setInterval(700)
        self._boot_timer.timeout.connect(self._poll_boot)

        self.setWindowTitle(f"LOKI {__version__} — {CODENAME}")
        self.setWindowIcon(app_icon())
        geometry = controller.window
        self.resize(max(880, geometry.width), max(560, geometry.height))
        if geometry.x is not None and geometry.y is not None:
            self.move(int(geometry.x), int(geometry.y))
        if geometry.maximized:
            self.setWindowState(Qt.WindowMaximized)

        root = QWidget()
        root.setObjectName("Root")
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.addWidget(self._build_sidebar())
        root_layout.addWidget(self._build_content(), 1)
        self.setCentralWidget(root)

        self.setStatusBar(QStatusBar())
        self.status_engine = QLabel("engine: starting…")
        self.status_model = QLabel("model: —")
        self.status_memory = QLabel("")
        for widget in (self.status_engine, self.status_model, self.status_memory):
            widget.setObjectName("Muted")
            self.statusBar().addPermanentWidget(widget)
        self.statusBar().showMessage("LOKI is starting", 4000)

        self.bridge.statusChanged.connect(self.apply_status)
        self.bridge.bootChanged.connect(self._on_boot)
        self.bridge.chatError.connect(lambda message, hint: self.statusBar().showMessage(message, 6000))

    # ------------------------------------------------------------------ #
    # construction
    # ------------------------------------------------------------------ #
    def _build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(214)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(16, 20, 16, 16)
        layout.setSpacing(6)

        brand = QLabel("LOKI")
        brand.setObjectName("Brand")
        accent = QLabel("UNIVERSAL")
        accent.setObjectName("BrandAccent")
        tagline = QLabel("local · private · yours")
        tagline.setObjectName("Tagline")
        layout.addWidget(brand)
        layout.addWidget(accent)
        layout.addWidget(tagline)
        layout.addSpacing(18)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        for index, (key, label) in enumerate(NAV_ITEMS):
            nav = QPushButton(label)
            nav.setObjectName("NavButton")
            nav.setCheckable(True)
            nav.setCursor(Qt.PointingHandCursor)
            nav.clicked.connect(lambda _=False, i=index: self.set_panel(i))
            self.nav_group.addButton(nav, index)
            layout.addWidget(nav)
            if index == 0:
                nav.setChecked(True)

        layout.addStretch(1)
        self.sidebar_status = Pill("starting", "warn")
        self.sidebar_status.setFixedHeight(24)
        layout.addWidget(self.sidebar_status)
        version = QLabel(f"v{__version__}")
        version.setObjectName("Mono")
        layout.addWidget(version)
        return sidebar

    def _build_content(self) -> QWidget:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        header = QFrame()
        header.setFixedHeight(52)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(20, 8, 16, 8)
        header_layout.setSpacing(10)
        self.header_model = QLabel("no model active")
        self.header_model.setObjectName("Value")
        self.header_model.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.header_status = Pill("connecting", "warn")
        header_layout.addWidget(self.header_model)
        header_layout.addWidget(self.header_status)
        self.restart_ai_button = button("Restart AI", "Primary")
        self.restart_ai_button.clicked.connect(self._restart_ai)
        header_layout.addWidget(self.restart_ai_button)
        self.hide_button = button("⤓", "IconButton", "Minimize to tray")
        self.hide_button.clicked.connect(self.hide_to_tray)
        header_layout.addWidget(self.hide_button)
        header.setStyleSheet("QFrame { border-bottom: 1px solid #1d2a36; }")
        layout.addWidget(header)

        self.stack = QStackedWidget()
        self.chat_view = ChatView(self.controller, self.bridge)
        self.ai_view = AiSystemView(self.controller, self.bridge)
        self.memory_view = MemoryView(self.controller, self.bridge)
        self.diagnostics_view = DiagnosticsView(self.controller, self.bridge)
        self.activity_view = ActivityView(self.controller, self.bridge)
        self.settings_view = SettingsView(self.controller, self.bridge)
        for view in (
            self.chat_view,
            self.ai_view,
            self.memory_view,
            self.diagnostics_view,
            self.activity_view,
            self.settings_view,
        ):
            self.stack.addWidget(view)
        layout.addWidget(self.stack, 1)

        # Boot overlay: real progress from /api/boot, dismissed when ready.
        self.boot_overlay = QFrame()
        self.boot_overlay.setObjectName("Card")
        overlay_layout = QVBoxLayout(self.boot_overlay)
        overlay_layout.setContentsMargins(26, 22, 26, 22)
        overlay_layout.setSpacing(14)
        self.boot_panel = BootPanel()
        overlay_layout.addWidget(self.boot_panel, 1)
        actions = QHBoxLayout()
        self.boot_continue = button("Continue without a model", "Ghost")
        self.boot_continue.clicked.connect(self.dismiss_boot)
        self.boot_retry = button("Retry", "Primary")
        self.boot_retry.clicked.connect(self._retry_boot)
        actions.addWidget(self.boot_continue)
        actions.addStretch(1)
        actions.addWidget(self.boot_retry)
        overlay_layout.addLayout(actions)
        self.boot_overlay.setStyleSheet(
            "QFrame#Card { background: #0b1219; border: 1px solid #1d2a36; border-radius: 16px; }"
        )
        self.boot_overlay.setParent(content)
        self.boot_overlay.setVisible(False)
        self._content = content
        self._boot_finished = False
        return content

    # ------------------------------------------------------------------ #
    # navigation
    # ------------------------------------------------------------------ #
    def set_panel(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        button = self.nav_group.button(index)
        if button is not None and not button.isChecked():
            button.setChecked(True)
        if index == 2:
            self.memory_view.refresh()
        elif index == 4:
            self.activity_view.refresh()
        elif index == 3:
            self.diagnostics_view.load()

    def panel_index(self) -> int:
        return self.stack.currentIndex()

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        overlay = getattr(self, "boot_overlay", None)
        if overlay is not None and overlay.parent() is getattr(self, "_content", None):
            overlay.setGeometry(self.stack.geometry())

    # ------------------------------------------------------------------ #
    # boot
    # ------------------------------------------------------------------ #
    def show_boot(self) -> None:
        self.boot_overlay.setVisible(True)
        self.boot_overlay.raise_()
        self._boot_timer.start()

    def dismiss_boot(self, snapshot: Optional[StatusSnapshot] = None) -> None:
        self._boot_timer.stop()
        if self.boot_overlay.isVisible():
            self.boot_overlay.setVisible(False)
            snapshot = snapshot or self.controller.refresh()
            if snapshot.model_ready:
                self.statusBar().showMessage(
                    f"Engine ready · {snapshot.active_model} via {snapshot.active_provider}", 8000
                )
            else:
                self.statusBar().showMessage(
                    snapshot.hint
                    or "Engine ready · no usable AI model yet — open AI SYSTEM to download one",
                    15000,
                )

    def _retry_boot(self) -> None:
        self.boot_panel.detail.setText("Restarting the AI runtime…")
        self.boot_retry.setEnabled(False)
        result = self.controller.restart_ai()
        self.boot_retry.setEnabled(True)
        if not result.get("ok"):
            self.boot_panel.detail.setText(
                f"{result.get('error') or result.get('reason') or 'Restart failed'} — "
                f"{result.get('hint') or ''}"
            )

    def _poll_boot(self) -> None:
        boot = self.controller.boot_progress()
        self._on_boot(boot)
        if boot.ready:
            self.dismiss_boot()

    def _on_boot(self, boot: BootSnapshot) -> None:
        self.boot_panel.apply(boot)
        self._boot_finished = bool(boot.ready)
        self.boot_retry.setVisible(not boot.ready)
        self.boot_continue.setVisible(not boot.ready)
        if boot.ready:
            QTimer.singleShot(600, self.dismiss_boot)
        elif boot.phase == "offline":
            self.boot_panel.detail.setText(
                "The LOKI engine is not answering. Retry, or open Settings to restart it."
            )

    # ------------------------------------------------------------------ #
    # status
    # ------------------------------------------------------------------ #
    def apply_status(self, snapshot: StatusSnapshot) -> None:
        if snapshot.connected:
            self.header_model.setText(
                f"{snapshot.active_model or 'no model'} · {snapshot.active_provider or ''}".strip(" ·")
                if snapshot.active_model
                else "No AI model active"
            )
            self.header_status.set_state(snapshot.system_status or "ready")
            self.sidebar_status.set_state(snapshot.system_status or "ready")
            self.status_engine.setText(
                f"engine: pid {snapshot.pid or '—'} · {snapshot.uptime} · v{snapshot.app_version or '?'}"
            )
            self.status_model.setText(f"model: {snapshot.active_model or '—'} ({snapshot.lifecycle_state})")
            self.status_memory.setText(f"RAM {snapshot.ram_text}")
        else:
            self.header_model.setText("Engine offline")
            self.header_status.set_state("engine offline", "bad")
            self.sidebar_status.set_state("offline", "bad")
            self.status_engine.setText("engine: offline")
            self.status_model.setText("model: —")
            self.status_memory.setText("")
            if snapshot.error:
                self.statusBar().showMessage(snapshot.error, 8000)
        if snapshot.model_ready:
            self.dismiss_boot(snapshot)

    def _restart_ai(self) -> None:
        self.restart_ai_button.setEnabled(False)
        self.restart_ai_button.setText("Restarting…")
        try:
            result = self.controller.restart_ai()
        finally:
            self.restart_ai_button.setEnabled(True)
            self.restart_ai_button.setText("Restart AI")
        if result.get("ok"):
            self.statusBar().showMessage(f"Model active: {result.get('model')}", 6000)
        else:
            self.statusBar().showMessage(
                f"Restart failed: {result.get('error') or result.get('reason') or ''}", 10000
            )

    # ------------------------------------------------------------------ #
    # window behaviour
    # ------------------------------------------------------------------ #
    def hide_to_tray(self) -> None:
        self.hide()
        self.minimizedToTray.emit()

    def force_quit(self) -> None:
        self._force_quit = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt API
        if self._force_quit:
            self._persist_geometry()
            event.accept()
            return
        behaviour = self.controller.request_close()
        self._persist_geometry()
        if behaviour == "tray":
            event.ignore()
            self.hide()
            self.minimizedToTray.emit()
            return
        event.accept()

    def moveEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().moveEvent(event)

    def _persist_geometry(self) -> None:
        maximized = self.isMaximized()
        if maximized:
            geometry = self.normalGeometry()
        else:
            geometry = self.geometry()
        self.controller.save_window_state(
            width=geometry.width(),
            height=geometry.height(),
            x=geometry.x(),
            y=geometry.y(),
            maximized=maximized,
        )


__all__ = ["MainWindow", "NAV_ITEMS"]
