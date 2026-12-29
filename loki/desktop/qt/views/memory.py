"""Memory panel: inspect, search, add and forget long-term memories."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from ...state import StatusSnapshot
from ..widgets import Pill, button, muted


class MemoryView(QWidget):
    def __init__(self, controller: Any, bridge: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.bridge = bridge
        self._items: List[Dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("MEMORY")
        title.setObjectName("SectionTitle")
        self.count_pill = Pill("0 items", "dim")
        header.addWidget(title)
        header.addSpacing(10)
        header.addWidget(self.count_pill)
        header.addStretch(1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search memory…")
        self.search.setFixedWidth(280)
        self.search.returnPressed.connect(self.refresh)
        self.refresh_button = button("Search")
        self.refresh_button.clicked.connect(self.refresh)
        header.addWidget(self.search)
        header.addWidget(self.refresh_button)
        root.addLayout(header)

        self.list = QListWidget()
        self.list.setAlternatingRowColors(True)
        self.list.setWordWrap(True)
        root.addWidget(self.list, 1)

        self.forget_button = button("Forget selected", "Danger")
        self.forget_button.clicked.connect(self.forget_selected)
        root.addWidget(self.forget_button, 0, Qt.AlignRight)

        add_row = QHBoxLayout()
        self.add_input = QPlainTextEdit()
        self.add_input.setPlaceholderText("Teach LOKI something worth remembering…")
        self.add_input.setFixedHeight(64)
        self.add_button = button("Remember", "Primary")
        self.add_button.clicked.connect(self.add_memory)
        add_row.addWidget(self.add_input, 1)
        add_row.addWidget(self.add_button)
        root.addLayout(add_row)

        self.hint = muted(
            "Memory is stored in the LOKI database and used by the assistant and REA. "
            "Sensitive values are never written to logs."
        )
        root.addWidget(self.hint)

        self.bridge.statusChanged.connect(self._on_status)

    # ------------------------------------------------------------------ #
    def refresh(self) -> None:
        query = self.search.text().strip()
        self._items = self.controller.memory(query)
        self.list.clear()
        for item in self._items:
            label = str(item.get("content") or "").strip().splitlines()[0][:160]
            tags = ", ".join(item.get("tags") or [])
            stamp = str(item.get("created_at") or "")[:19].replace("T", " ")
            text = f"{label}\n{stamp}{(' · ' + tags) if tags else ''}"
            entry = QListWidgetItem(text)
            entry.setData(Qt.UserRole, item.get("id"))
            self.list.addItem(entry)
        self.count_pill.set_state(f"{len(self._items)} items", "ok" if self._items else "dim")
        self.forget_button.setEnabled(bool(self._items))
        if not self._items:
            placeholder = QListWidgetItem(
                "No memories yet.\nAnything you teach LOKI here is stored in the local database "
                "and offered to the assistant and REA."
                if not query
                else f"No memory matches “{query}”."
            )
            placeholder.setFlags(Qt.NoItemFlags)
            self.list.addItem(placeholder)

    def add_memory(self) -> None:
        content = self.add_input.toPlainText().strip()
        if not content:
            return
        result = self.controller.remember(content)
        if not result.get("ok", True) or result.get("error"):
            QMessageBox.warning(self, "Could not store memory", str(result.get("error") or ""))
            return
        self.add_input.clear()
        self.refresh()

    def forget_selected(self) -> None:
        item = self.list.currentItem()
        if item is None:
            return
        memory_id = item.data(Qt.UserRole)
        if not memory_id:
            return
        answer = QMessageBox.question(
            self,
            "Forget this memory?",
            "The memory is deleted permanently from the LOKI database.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        result = self.controller.forget(str(memory_id))
        if result.get("error"):
            QMessageBox.warning(self, "Could not delete memory", str(result["error"]))
        self.refresh()

    def _on_status(self, snapshot: StatusSnapshot) -> None:
        if not self.list.count() and snapshot.connected:
            self.refresh()


__all__ = ["MemoryView"]
