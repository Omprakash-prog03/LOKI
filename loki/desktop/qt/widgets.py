"""Small reusable widgets for the LOKI desktop shell."""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..state import BootSnapshot
from .theme import RED, pill_style, status_kind


def set_object_name(widget: QWidget, name: str) -> QWidget:
    widget.setObjectName(name)
    return widget


class Pill(QLabel):
    """A coloured status chip."""

    def __init__(self, text: str = "", kind: str = "dim", parent: Optional[QWidget] = None) -> None:
        super().__init__(text.upper(), parent)
        self.setObjectName("Pill")
        self.setAlignment(Qt.AlignCenter)
        self.set_state(text, kind)

    def set_state(self, text: str, kind: Optional[str] = None) -> None:
        self.setText((text or "").upper())
        kind = kind or status_kind(text)
        self.setStyleSheet(pill_style(kind))


class SectionTitle(QLabel):
    def __init__(self, text: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("SectionTitle")


class Card(QFrame):
    """A bordered surface with an optional title row and body layout."""

    def __init__(self, title: str = "", parent: Optional[QWidget] = None, accent: bool = False) -> None:
        super().__init__(parent)
        self.setObjectName("CardAccent" if accent else "Card")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)
        self.header = QHBoxLayout()
        self.header.setSpacing(8)
        self.title_label = SectionTitle(title) if title else None
        if self.title_label is not None:
            self.header.addWidget(self.title_label)
        self.header.addStretch(1)
        outer.addLayout(self.header)
        self.body = QVBoxLayout()
        self.body.setSpacing(8)
        outer.addLayout(self.body)

    def add_header_widget(self, widget: QWidget) -> None:
        self.header.addWidget(widget)

    def add_widget(self, widget: QWidget) -> None:
        self.body.addWidget(widget)

    def add_layout(self, layout: Any) -> None:
        self.body.addLayout(layout)

    def clear_body(self) -> None:
        while self.body.count():
            item = self.body.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()


class StatTile(QWidget):
    """Label + value pair used in the AI SYSTEM overview."""

    def __init__(self, label: str, value: str = "—", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.caption = QLabel(label.upper())
        self.caption.setObjectName("Muted")
        font = self.caption.font()
        font.setPointSizeF(max(7.5, font.pointSizeF() - 1.5))
        font.setLetterSpacing(QFont.AbsoluteSpacing, 1.2)
        self.caption.setFont(font)
        self.value = QLabel(value)
        self.value.setObjectName("Value")
        self.value.setWordWrap(True)
        layout.addWidget(self.caption)
        layout.addWidget(self.value)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)

    def set_value(self, value: str) -> None:
        self.value.setText(value or "—")


class KeyValueList(QWidget):
    """A vertical list of ``key: value`` rows that can be refreshed cheaply."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._layout = QGridLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setHorizontalSpacing(14)
        self._layout.setVerticalSpacing(6)
        self._rows: Dict[str, QLabel] = {}
        self._row_index = 0

    def set_rows(self, rows: Iterable[tuple[str, str]]) -> None:
        rows = list(rows)
        keys = [key for key, _ in rows]
        # Rebuild only when the set of keys changes; otherwise update in place.
        if keys != list(self._rows.keys()):
            while self._layout.count():
                item = self._layout.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
            self._rows.clear()
            for index, (key, _value) in enumerate(rows):
                caption = QLabel(key)
                caption.setObjectName("Muted")
                value = QLabel("—")
                value.setWordWrap(True)
                value.setTextInteractionFlags(Qt.TextSelectableByMouse)
                self._layout.addWidget(caption, index, 0)
                self._layout.addWidget(value, index, 1)
                self._rows[key] = value
            self._layout.setColumnStretch(1, 1)
        for key, value in rows:
            self._rows[key].setText(value or "—")


class StepList(QWidget):
    """Renders the engine's real startup steps (never an animation)."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._labels: Dict[str, QLabel] = {}
        self._pills: Dict[str, Pill] = {}
        self._container = QWidget()
        self._container_layout = QVBoxLayout(self._container)
        self._container_layout.setContentsMargins(0, 0, 0, 0)
        self._container_layout.setSpacing(6)
        self._container_layout.addStretch(1)
        self._layout.addWidget(self._container, 1)

    def update_steps(self, steps: Iterable[Dict[str, Any]]) -> None:
        steps = list(steps)
        keys = [str(step.get("key") or step.get("label") or i) for i, step in enumerate(steps)]
        if keys != list(self._labels.keys()):
            while self._container_layout.count():
                item = self._container_layout.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
            self._labels.clear()
            self._pills.clear()
            self._container_layout.addStretch(1)  # the clear loop also removed the previous one
            insert_at = 0
            for key, step in zip(keys, steps):
                row = QWidget()
                row_layout = QHBoxLayout(row)
                row_layout.setContentsMargins(0, 0, 0, 0)
                row_layout.setSpacing(10)
                label = QLabel(str(step.get("label") or step.get("key") or key))
                label.setWordWrap(True)
                label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
                pill = Pill("pending", "dim")
                pill.setFixedWidth(96)
                pill.setFixedHeight(24)
                row_layout.addWidget(label, 1)
                row_layout.addWidget(pill, 0, Qt.AlignTop)
                self._container_layout.insertWidget(insert_at, row)
                insert_at += 1
                self._labels[key] = label
                self._pills[key] = pill
        for key, step in zip(keys, steps):
            status = str(step.get("status") or "pending")
            self._pills[key].set_state(status, status_kind(status))
            label = self._labels[key]
            text = str(step.get("label") or step.get("key") or key)
            detail = str(step.get("detail") or "")
            if status == "failed":
                detail = str(step.get("error") or detail)
            elif status in {"done", "skipped"} and not detail:
                detail = ""
            label.setText(f"{text} — {detail}" if detail else text)
            label.setStyleSheet("" if status != "failed" else f"color: {RED};")


class BootPanel(QWidget):
    """Real initialization progress, driven by ``/api/boot``."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self.headline = QLabel("Starting LOKI…")
        self.headline.setObjectName("SectionTitle")
        self.detail = QLabel("Looking for the engine…")
        self.detail.setObjectName("Muted")
        self.detail.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.steps = StepList()

        layout.addWidget(self.headline)
        layout.addWidget(self.detail)
        layout.addWidget(self.progress)
        layout.addWidget(self.steps, 1)

    def apply(self, boot: BootSnapshot) -> None:
        percent = int(round(max(0.0, min(1.0, boot.progress)) * 100))
        self.progress.setValue(percent)
        self.headline.setText(
            "LOKI is ready" if boot.ready else f"Initializing LOKI · {percent}%"
        )
        self.detail.setText(boot.summary())
        if boot.steps:
            self.steps.update_steps(boot.steps)


def separator() -> QFrame:
    line = QFrame()
    line.setObjectName("Separator")
    line.setFrameShape(QFrame.HLine)
    line.setFixedHeight(1)
    return line


def button(text: str, role: str = "", tooltip: str = "") -> QPushButton:
    widget = QPushButton(text)
    if role:
        widget.setObjectName(role)
    if tooltip:
        widget.setToolTip(tooltip)
    widget.setCursor(Qt.PointingHandCursor)
    return widget


def muted(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("Muted")
    label.setWordWrap(True)
    return label


__all__ = [
    "Pill",
    "SectionTitle",
    "Card",
    "StatTile",
    "KeyValueList",
    "StepList",
    "BootPanel",
    "separator",
    "button",
    "muted",
    "set_object_name",
    "MUTED",
]
