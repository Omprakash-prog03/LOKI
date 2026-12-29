"""Activity panel: events, notifications, audit trail, supervised processes, approvals."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...state import StatusSnapshot
from ..widgets import Pill, button


class ActivityView(QWidget):
    def __init__(self, controller: Any, bridge: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.bridge = bridge
        self._approvals: List[Dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("ACTIVITY")
        title.setObjectName("SectionTitle")
        self.alert_pill = Pill("0 alerts", "dim")
        header.addWidget(title)
        header.addSpacing(10)
        header.addWidget(self.alert_pill)
        header.addStretch(1)
        self.refresh_button = button("Refresh", "Primary")
        self.refresh_button.clicked.connect(self.refresh)
        header.addWidget(self.refresh_button)
        root.addLayout(header)

        self.tabs = QTabWidget()
        self.events_table = self._table(["At", "Topic", "Detail"])
        self.notifications_table = self._table(["At", "Level", "Title", "Body"])
        self.audit_table = self._table(["At", "Actor", "Action", "Outcome"])
        self.processes_table = self._table(["Name", "PID", "Alive", "Healthy", "Restarts"])
        self.approvals_host = QWidget()
        self.approvals_layout = QVBoxLayout(self.approvals_host)
        self.approvals_layout.setContentsMargins(8, 8, 8, 8)
        self.approvals_layout.setSpacing(8)

        self.tabs.addTab(self.events_table, "Events")
        self.tabs.addTab(self.notifications_table, "Notifications")
        self.tabs.addTab(self.audit_table, "Audit trail")
        self.tabs.addTab(self.processes_table, "Processes")
        self.tabs.addTab(self.approvals_host, "Approvals")
        root.addWidget(self.tabs, 1)

        self.bridge.statusChanged.connect(self._on_status)

    # ------------------------------------------------------------------ #
    @staticmethod
    def _table(headers: List[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        return table

    @staticmethod
    def _fill(table: QTableWidget, rows: List[List[str]]) -> None:
        table.setRowCount(len(rows))
        for r, values in enumerate(rows):
            for c, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
                table.setItem(r, c, item)

    # ------------------------------------------------------------------ #
    def refresh(self) -> None:
        payload = self.controller.activity()
        self._fill(
            self.events_table,
            [
                [
                    str(e.get("at") or "")[11:19],
                    str(e.get("topic") or ""),
                    str(e.get("payload") or "")[:180],
                ]
                for e in reversed(payload.get("events") or [])
            ],
        )
        self._fill(
            self.notifications_table,
            [
                [
                    str(n.get("at") or "")[11:19],
                    str(n.get("level") or ""),
                    str(n.get("title") or ""),
                    str(n.get("body") or "")[:180],
                ]
                for n in payload.get("notifications") or []
            ],
        )
        self._fill(
            self.audit_table,
            [
                [
                    str(a.get("at") or "")[11:19],
                    str(a.get("actor") or ""),
                    str(a.get("action") or ""),
                    str(a.get("outcome") or ""),
                ]
                for a in reversed(payload.get("audit") or [])
            ],
        )
        self._fill(
            self.processes_table,
            [
                [
                    str(p.get("display_name") or p.get("name") or ""),
                    str(p.get("pid") or ""),
                    "yes" if p.get("alive") else "no",
                    "?" if p.get("healthy") is None else ("yes" if p.get("healthy") else "no"),
                    str(p.get("restarts") or 0),
                ]
                for p in payload.get("processes") or []
            ],
        )
        self._approvals = self.controller.approvals()
        self.alert_pill.set_state(
            f"{len(self._approvals)} pending", "warn" if self._approvals else "dim"
        )
        self._render_approvals()

    def _render_approvals(self) -> None:
        while self.approvals_layout.count():
            item = self.approvals_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        if not self._approvals:
            label = QLabel("No pending approvals. Side-effecting tools ask here before acting.")
            label.setObjectName("Muted")
            label.setWordWrap(True)
            self.approvals_layout.addWidget(label)
            self.approvals_layout.addStretch(1)
            return
        for approval in self._approvals:
            row = QWidget()
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            label = QLabel(
                f"<b>{approval.get('tool') or approval.get('action')}</b><br>"
                f"{approval.get('reason') or approval.get('summary') or ''}"
            )
            label.setWordWrap(True)
            approve = button("Approve", "Primary")
            deny = button("Deny", "Danger")
            approve.clicked.connect(lambda _=False, a=approval: self._resolve(a, True))
            deny.clicked.connect(lambda _=False, a=approval: self._resolve(a, False))
            layout.addWidget(label, 1)
            layout.addWidget(deny)
            layout.addWidget(approve)
            self.approvals_layout.addWidget(row)
        self.approvals_layout.addStretch(1)

    def _resolve(self, approval: Dict[str, Any], approve: bool) -> None:
        approval_id = approval.get("id")
        if not approval_id:
            return
        result = self.controller.resolve_approval(str(approval_id), approve)
        if result.get("error"):
            QMessageBox.warning(self, "Approval failed", str(result["error"]))
        self.refresh()

    def _on_status(self, snapshot: StatusSnapshot) -> None:
        if not self.events_table.rowCount() and snapshot.connected:
            self.refresh()


__all__ = ["ActivityView"]
