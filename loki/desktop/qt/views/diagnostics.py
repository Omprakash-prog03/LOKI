"""Diagnostics panel: the engine's real self-checks and startup trace."""

from __future__ import annotations

from typing import Any, Dict, Optional

from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...state import BootSnapshot, StatusSnapshot
from ..widgets import Pill, StepList, button, muted


class DiagnosticsView(QWidget):
    def __init__(self, controller: Any, bridge: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.bridge = bridge

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("DIAGNOSTICS")
        title.setObjectName("SectionTitle")
        self.status_pill = Pill("unknown", "dim")
        header.addWidget(title)
        header.addSpacing(10)
        header.addWidget(self.status_pill)
        header.addStretch(1)
        self.run_button = button("Run diagnostics", "Primary")
        self.run_button.clicked.connect(self.run)
        self.refresh_button = button("Load last report", "Ghost")
        self.refresh_button.clicked.connect(self.load)
        header.addWidget(self.refresh_button)
        header.addWidget(self.run_button)
        root.addLayout(header)

        self.summary = muted("No report yet — run the diagnostics to check every subsystem.")
        root.addWidget(self.summary)

        tabs = QTabWidget()
        self.report_view = QPlainTextEdit()
        self.report_view.setReadOnly(True)
        self.report_view.setPlaceholderText("The engine's report appears here.")
        tabs.addTab(self.report_view, "Report")

        self.checks_host = QWidget()
        self.checks_layout = QVBoxLayout(self.checks_host)
        self.checks_layout.setContentsMargins(8, 8, 8, 8)
        self.checks_layout.setSpacing(6)
        tabs.addTab(self.checks_host, "Checks")

        startup_host = QWidget()
        startup_layout = QVBoxLayout(startup_host)
        startup_layout.setContentsMargins(8, 8, 8, 8)
        self.steps = StepList()
        startup_layout.addWidget(self.steps)
        startup_layout.addStretch(1)
        tabs.addTab(startup_host, "Startup trace")

        root.addWidget(tabs, 1)
        self.bridge.statusChanged.connect(self._on_status)
        self.bridge.bootChanged.connect(self._on_boot)

    # ------------------------------------------------------------------ #
    def load(self) -> None:
        payload = self.controller.diagnostics()
        report = payload.get("report") or {}
        if not report:
            self.report_view.setPlainText(
                "The engine has not produced a report yet.\n"
                "Run `loki diagnostics` or press “Run diagnostics”."
            )
            return
        self.report_view.setPlainText(str(report.get("text") or self._format(report)))
        self._render_checks(report)
        self.status_pill.set_state(str(report.get("system_status") or "unknown"))
        checks = report.get("checks") or []
        passed = sum(1 for c in checks if str(c.get("status")).upper() in {"PASSED", "OK"})
        self.summary.setText(
            f"{passed}/{len(checks)} checks passed · system {report.get('system_status')} · "
            f"model ready: {report.get('model_ready')}"
        )

    def run(self) -> None:
        self.run_button.setEnabled(False)
        self.run_button.setText("Running…")
        try:
            payload = self.controller.run_diagnostics()
            report = payload.get("report") or payload
            self.report_view.setPlainText(str(report.get("text") or self._format(report)))
            self._render_checks(report)
            self.status_pill.set_state(str(report.get("system_status") or "unknown"))
        finally:
            self.run_button.setEnabled(True)
            self.run_button.setText("Run diagnostics")

    # ------------------------------------------------------------------ #
    @staticmethod
    def _format(report: Dict[str, Any]) -> str:
        lines = [f"LOKI DIAGNOSTICS · {report.get('system_status')}", ""]
        for check in report.get("checks") or []:
            lines.append(
                f"[{str(check.get('status')).upper():<7}] {check.get('name')}: {check.get('detail')}"
            )
        return "\n".join(lines)

    def _render_checks(self, report: Dict[str, Any]) -> None:
        while self.checks_layout.count():
            item = self.checks_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for check in report.get("checks") or []:
            row = QWidget()
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            label = QLabel(f"{check.get('name')} — {check.get('detail')}")
            label.setWordWrap(True)
            layout.addWidget(label, 1)
            layout.addWidget(Pill(str(check.get("status") or "?")))
            self.checks_layout.addWidget(row)

    def _on_status(self, snapshot: StatusSnapshot) -> None:
        if snapshot.system_status:
            self.status_pill.set_state(snapshot.system_status)
        if not self.report_view.toPlainText() and snapshot.connected:
            self.load()

    def _on_boot(self, boot: BootSnapshot) -> None:
        if boot.steps:
            self.steps.update_steps(boot.steps)


__all__ = ["DiagnosticsView"]
