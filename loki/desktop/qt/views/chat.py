"""Chat panel: streaming conversation with the active model."""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...state import ChatLine, StatusSnapshot
from ..theme import ACCENT, BORDER, MUTED, RED, SURFACE, SURFACE_ALT, TEXT
from ..widgets import Pill, button


class Bubble(QFrame):
    """One rendered chat message."""

    def __init__(self, role: str, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.role = role
        self.setObjectName("Bubble")
        background = SURFACE_ALT if role == "user" else SURFACE
        border = BORDER if role == "user" else "#1b3a37"
        self.setStyleSheet(
            f"QFrame#Bubble {{ background: {background}; border: 1px solid {border};"
            f" border-radius: 12px; }}"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(6)
        header = QLabel("YOU" if role == "user" else "LOKI")
        header.setStyleSheet(
            f"color: {ACCENT if role == 'assistant' else MUTED}; font-size: 10px;"
            " font-weight: 700; letter-spacing: 2px;"
        )
        self.body = QLabel(text)
        self.body.setWordWrap(True)
        self.body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.body.setStyleSheet(f"color: {TEXT};")
        self.meta = QLabel("")
        self.meta.setStyleSheet(f"color: {MUTED}; font-size: 10px;")
        layout.addWidget(header)
        layout.addWidget(self.body)
        layout.addWidget(self.meta)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)

    def set_text(self, text: str) -> None:
        self.body.setText(text)

    def append_text(self, chunk: str) -> None:
        self.body.setText(self.body.text() + chunk)

    def set_meta(self, text: str) -> None:
        self.meta.setText(text)

    def mark_error(self, message: str, hint: str = "") -> None:
        self.setStyleSheet(
            f"QFrame#Bubble {{ background: #1e1114; border: 1px solid {RED}; border-radius: 12px; }}"
        )
        self.body.setText(message + (f"\n{hint}" if hint else ""))
        self.body.setStyleSheet(f"color: {RED};")


class ChatView(QWidget):
    """Message list + composer.  Streaming goes through the controller."""

    def __init__(self, controller: Any, bridge: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.bridge = bridge
        self._pending: Optional[Bubble] = None
        self._stream = None
        self._conversation_id: Optional[str] = None
        self._busy = False

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("CHAT")
        title.setObjectName("SectionTitle")
        self.model_pill = Pill("no model", "warn")
        self.state_label = QLabel("")
        self.state_label.setObjectName("Muted")
        header.addWidget(title)
        header.addSpacing(10)
        header.addWidget(self.model_pill)
        header.addStretch(1)
        header.addWidget(self.state_label)
        self.new_chat_button = button("New chat", "Ghost")
        self.new_chat_button.clicked.connect(self.new_conversation)
        header.addWidget(self.new_chat_button)
        root.addLayout(header)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.messages_host = QWidget()
        self.messages = QVBoxLayout(self.messages_host)
        self.messages.setContentsMargins(2, 2, 8, 2)
        self.messages.setSpacing(10)
        self.messages.addStretch(1)
        self.scroll.setWidget(self.messages_host)
        root.addWidget(self.scroll, 1)

        composer = QFrame()
        composer.setObjectName("Card")
        composer_layout = QVBoxLayout(composer)
        composer_layout.setContentsMargins(12, 10, 12, 10)
        composer_layout.setSpacing(8)
        self.input = QPlainTextEdit()
        self.input.setPlaceholderText(
            "Ask LOKI anything…  (Enter to send, Shift+Enter for a new line)"
        )
        self.input.setFixedHeight(76)
        composer_layout.addWidget(self.input)
        row = QHBoxLayout()
        self.hint = QLabel("")
        self.hint.setObjectName("Muted")
        self.send_button = button("Send  ⏎", "Primary")
        self.send_button.clicked.connect(self.send)
        self.stop_button = button("Stop", "Danger")
        self.stop_button.clicked.connect(self.stop_stream)
        self.stop_button.setEnabled(False)
        row.addWidget(self.hint, 1)
        row.addWidget(self.stop_button)
        row.addWidget(self.send_button)
        composer_layout.addLayout(row)
        root.addWidget(composer)

        QShortcut(QKeySequence("Return"), self.input, activated=self.send)
        QShortcut(QKeySequence("Shift+Return"), self.input, activated=self._newline)

        self.bridge.chatDelta.connect(self._on_delta)
        self.bridge.chatDone.connect(self._on_done)
        self.bridge.chatError.connect(self._on_error)
        self.bridge.statusChanged.connect(self._on_status)
        self._greet()

    # ------------------------------------------------------------------ #
    def _newline(self) -> None:
        self.input.insertPlainText("\n")

    def _greet(self) -> None:
        bubble = Bubble(
            "assistant",
            "LOKI is ready. Ask a question and the answer streams from the active model "
            "through the engine — no browser involved.",
        )
        self._add(bubble)
        bubble.set_meta("system")

    def _scroll_to_bottom(self) -> None:
        QTimer.singleShot(0, lambda: self.scroll.verticalScrollBar().setValue(self.scroll.verticalScrollBar().maximum()))

    def _add(self, bubble: Bubble) -> None:
        # Insert before the trailing stretch so messages stack from the top.
        self.messages.insertWidget(self.messages.count() - 1, bubble)
        self._scroll_to_bottom()

    # ------------------------------------------------------------------ #
    def send(self) -> None:
        if self._busy:
            return
        text = self.input.toPlainText().strip()
        if not text:
            return
        self.input.clear()
        self._add(Bubble("user", text))
        self._pending = Bubble("assistant", "")
        self._pending.set_meta("thinking…")
        self._add(self._pending)
        self._busy = True
        self.send_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.hint.setText("Waiting for the model…")
        try:
            self._stream = self.controller.send_message(
                text,
                conversation_id=self._conversation_id,
                on_delta=self.bridge.chatDelta.emit,
                on_done=self.bridge.chatDone.emit,
                on_error=self.bridge.chatError.emit,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI
            self._on_error(getattr(exc, "message", str(exc)), getattr(exc, "hint", ""))

    def stop_stream(self) -> None:
        if self._stream is not None:
            self._stream.cancel()
        self.hint.setText("Stopped.")

    # -- bridge slots --------------------------------------------------- #
    def _on_delta(self, chunk: str) -> None:
        if self._pending is not None:
            self._pending.append_text(chunk)
            self._scroll_to_bottom()

    def _on_done(self, line: ChatLine) -> None:
        if self._pending is not None:
            if not self._pending.body.text():
                self._pending.set_text(line.text or "(empty reply)")
            meta = []
            if line.conversation_id:
                self._conversation_id = line.conversation_id
                meta.append(f"conversation {line.conversation_id}")
            if getattr(line, "degraded", False):
                meta.append("degraded")
            self._pending.set_meta(" · ".join(meta))
        self._finish()

    def _on_error(self, message: str, hint: str = "") -> None:
        if self._pending is not None:
            self._pending.mark_error(message, hint)
        self._finish()

    def _finish(self) -> None:
        self._busy = False
        self._stream = None
        self._pending = None
        self.send_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.hint.setText("")

    def _on_status(self, snapshot: StatusSnapshot) -> None:
        if snapshot.model_ready and snapshot.active_model:
            self.model_pill.set_state(f"{snapshot.active_model}", "ok")
            self.state_label.setText(
                f"{snapshot.active_provider or ''} · {snapshot.lifecycle_state}".strip(" ·")
            )
        elif snapshot.connected:
            self.model_pill.set_state("no model", "warn")
            self.state_label.setText(snapshot.system_status)
        else:
            self.model_pill.set_state("engine offline", "bad")
            self.state_label.setText(snapshot.error or "")

    # ------------------------------------------------------------------ #
    def new_conversation(self) -> None:
        self._conversation_id = None
        self._busy = False
        self._pending = None
        while self.messages.count() > 1:
            item = self.messages.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._greet()


__all__ = ["ChatView", "Bubble"]
