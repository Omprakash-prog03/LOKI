"""Settings panel: desktop behaviour, profile, privacy, engine controls, about."""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from ...state import StatusSnapshot
from loki.version import CODENAME, __version__
from ..widgets import Card, KeyValueList, button, muted


class SettingsView(QWidget):
    def __init__(self, controller: Any, bridge: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.bridge = bridge

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(14)

        title = QLabel("SETTINGS")
        title.setObjectName("SectionTitle")
        root.addWidget(title)

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(14)

        desktop_card = Card("DESKTOP")
        self.minimize_to_tray = QCheckBox("Closing the window keeps LOKI in the system tray")
        self.minimize_to_tray.setChecked(bool(controller.window.minimize_to_tray))
        self.minimize_to_tray.toggled.connect(self._tray_toggled)
        desktop_card.add_widget(self.minimize_to_tray)
        desktop_card.add_widget(
            muted(
                "The tray menu offers Open LOKI, Status, Restart AI, Diagnostics and Exit. "
                "Use Exit (or `loki stop`) to shut the engine down."
            )
        )
        self.open_web = button("Open browser interface", "Ghost")
        self.open_web.clicked.connect(self._open_web)
        desktop_card.add_widget(self.open_web)
        grid.addWidget(desktop_card, 0, 0, Qt.AlignTop)

        engine_card = Card("ENGINE")
        self.engine_info = KeyValueList()
        engine_card.add_widget(self.engine_info)
        engine_row = QHBoxLayout()
        self.restart_engine = button("Restart engine")
        self.restart_engine.clicked.connect(self._restart_engine)
        self.stop_engine = button("Stop engine", "Danger")
        self.stop_engine.clicked.connect(self._stop_engine)
        engine_row.addWidget(self.restart_engine)
        engine_row.addWidget(self.stop_engine)
        engine_row.addStretch(1)
        engine_card.add_layout(engine_row)
        grid.addWidget(engine_card, 0, 1, Qt.AlignTop)

        ai_card = Card("AI DEFAULTS")
        profile_row = QHBoxLayout()
        profile_row.addWidget(QLabel("Operating profile"))
        self.profile = QComboBox()
        self.profile.addItems(["lightweight", "balanced", "performance"])
        self.profile.currentTextChanged.connect(self._profile_changed)
        profile_row.addWidget(self.profile)
        profile_row.addStretch(1)
        ai_card.add_layout(profile_row)
        self.cloud = QCheckBox("Allow cloud inference (requires consent + API key)")
        self.cloud.toggled.connect(self._cloud_toggled)
        ai_card.add_widget(self.cloud)
        ai_card.add_widget(
            muted(
                "Cloud is off by default. LOKI never sends prompts to a hosted provider "
                "unless you enable it here and configure a key."
            )
        )
        grid.addWidget(ai_card, 1, 0, Qt.AlignTop)

        about_card = Card("ABOUT")
        about_card.add_widget(QLabel(f"LOKI {__version__} ({CODENAME})"))
        about_card.add_widget(
            muted(
                "Native desktop client over a separate LOKI engine. The engine owns providers, "
                "models and services; this window only renders and controls it."
            )
        )
        self.data_folder = button("Open data folder", "Ghost")
        self.data_folder.clicked.connect(self._open_data)
        about_card.add_widget(self.data_folder)
        grid.addWidget(about_card, 1, 1, Qt.AlignTop)

        root.addLayout(grid)
        root.addStretch(1)
        self.bridge.statusChanged.connect(self._on_status)

    # ------------------------------------------------------------------ #
    def _tray_toggled(self, checked: bool) -> None:
        self.controller.set_minimize_to_tray(checked)

    def _profile_changed(self, profile: str) -> None:
        if profile:
            self.controller.update_settings({"operating_profile": profile})

    def _cloud_toggled(self, checked: bool) -> None:
        result = self.controller.set_cloud_consent(bool(checked))
        if result.get("error"):
            QMessageBox.warning(self, "Cloud consent failed", str(result["error"]))

    def _open_web(self) -> None:
        client = self.controller.client
        if client is None:
            QMessageBox.information(self, "Engine offline", "Start LOKI first (`loki start`).")
            return
        QDesktopServices.openUrl(QUrl(client.endpoint.url + "/"))

    def _open_data(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.controller.paths.root)))

    def _restart_engine(self) -> None:
        self.restart_engine.setEnabled(False)
        try:
            result = self.controller.restart_engine()
        finally:
            self.restart_engine.setEnabled(True)
        if not result.get("ok"):
            QMessageBox.warning(self, "Restart failed", str(result.get("error") or ""))

    def _stop_engine(self) -> None:
        answer = QMessageBox.question(
            self,
            "Stop the LOKI engine?",
            "The desktop window stays open but the assistant, memory and providers go offline "
            "until you start the engine again.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        result = self.controller.stop_engine()
        if not result.get("stopped"):
            QMessageBox.warning(self, "Engine not stopped", str(result.get("reason") or ""))

    # ------------------------------------------------------------------ #
    def _on_status(self, snapshot: StatusSnapshot) -> None:
        rows = [
            ("state", "running" if snapshot.connected else "offline"),
            ("pid", str(snapshot.pid or "—")),
            ("version", snapshot.app_version or "—"),
            ("uptime", snapshot.uptime),
            ("system", snapshot.system_status),
            ("model", snapshot.active_model or "none"),
            ("lifecycle", snapshot.lifecycle_state),
            ("data", str(self.controller.paths.root)),
        ]
        self.engine_info.set_rows(rows)
        if snapshot.profile and self.profile.currentText() != snapshot.profile:
            self.profile.blockSignals(True)
            self.profile.setCurrentText(snapshot.profile)
            self.profile.blockSignals(False)
        cloud_enabled = bool((snapshot.guardian or {}).get("cloud_allowed"))
        if self.cloud.isChecked() != cloud_enabled:
            self.cloud.blockSignals(True)
            self.cloud.setChecked(cloud_enabled)
            self.cloud.blockSignals(False)


__all__ = ["SettingsView"]
