"""Conversation manager: persistence, context assembly and search."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..logging_setup import get_logger
from ..utils import utc_now_iso
from .database import Database, new_id

log = get_logger("services.conversations")


def estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 characters per token)."""
    if not text:
        return 0
    return max(1, len(text) // 4)


@dataclass
class Message:
    id: str
    conversation_id: str
    role: str
    content: str
    created_at: str
    tokens: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at,
            "tokens": self.tokens,
            "metadata": self.metadata,
        }

    def as_model_message(self) -> Dict[str, str]:
        return {"role": self.role, "content": self.content}


class ConversationManager:
    """Stores conversations and builds bounded context for the model."""

    def __init__(self, database: Database, config: Any) -> None:
        self.db = database
        self.config = config
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    def create(self, title: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        conversation_id = new_id("conv-")
        now = utc_now_iso()
        title = (title or "New conversation").strip()[:200]
        with self._lock:
            self.db.execute(
                "INSERT INTO conversations(id, title, created_at, updated_at, archived, metadata) VALUES (?,?,?,?,0,?)",
                (conversation_id, title, now, now, json.dumps(metadata or {})),
            )
        return self.get(conversation_id) or {}

    def ensure(self, conversation_id: Optional[str], title: Optional[str] = None) -> Dict[str, Any]:
        if conversation_id:
            existing = self.get(conversation_id)
            if existing:
                return existing
        return self.create(title=title)

    def get(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.query_one("SELECT * FROM conversations WHERE id=?", (conversation_id,))
        if row is None:
            return None
        return {
            "id": row["id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "archived": bool(row["archived"]),
            "metadata": _json(row["metadata"]),
            "message_count": int(
                self.db.scalar(
                    "SELECT COUNT(*) FROM messages WHERE conversation_id=?", (conversation_id,), 0
                )
                or 0
            ),
        }

    def list(self, limit: int = 50, include_archived: bool = False) -> List[Dict[str, Any]]:
        sql = "SELECT id FROM conversations"
        if not include_archived:
            sql += " WHERE archived=0"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        rows = self.db.query(sql, (limit,))
        conversations = []
        for row in rows:
            entry = self.get(row["id"])
            if entry:
                conversations.append(entry)
        return conversations

    def rename(self, conversation_id: str, title: str) -> Optional[Dict[str, Any]]:
        self.db.execute(
            "UPDATE conversations SET title=?, updated_at=? WHERE id=?",
            (title.strip()[:200], utc_now_iso(), conversation_id),
        )
        return self.get(conversation_id)

    def archive(self, conversation_id: str, archived: bool = True) -> bool:
        cursor = self.db.execute(
            "UPDATE conversations SET archived=?, updated_at=? WHERE id=?",
            (1 if archived else 0, utc_now_iso(), conversation_id),
        )
        return cursor.rowcount > 0

    def delete(self, conversation_id: str) -> bool:
        cursor = self.db.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))
        return cursor.rowcount > 0

    # ------------------------------------------------------------------ #
    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
        tokens: Optional[int] = None,
    ) -> Message:
        if role not in {"user", "assistant", "system", "tool"}:
            raise ValueError(f"Unsupported role: {role}")
        message = Message(
            id=new_id("msg-"),
            conversation_id=conversation_id,
            role=role,
            content=content,
            created_at=utc_now_iso(),
            tokens=tokens if tokens is not None else estimate_tokens(content),
            metadata=metadata or {},
        )
        with self._lock:
            self.db.execute(
                "INSERT INTO messages(id, conversation_id, role, content, tokens, created_at, metadata) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    message.id,
                    message.conversation_id,
                    message.role,
                    message.content,
                    message.tokens,
                    message.created_at,
                    json.dumps(message.metadata, default=str),
                ),
            )
            self.db.execute(
                "UPDATE conversations SET updated_at=? WHERE id=?",
                (message.created_at, conversation_id),
            )
            # Name the conversation after the first user message.
            first = self.db.query_one(
                "SELECT COUNT(*) AS count FROM messages WHERE conversation_id=?", (conversation_id,)
            )
            if first and int(first["count"]) == 1 and role == "user":
                self.db.execute(
                    "UPDATE conversations SET title=? WHERE id=? AND (title IS NULL OR title='New conversation')",
                    (content.strip().splitlines()[0][:80] or "New conversation", conversation_id),
                )
        return message

    def messages(self, conversation_id: str, limit: int = 100) -> List[Message]:
        rows = self.db.query(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at ASC, rowid ASC LIMIT ?",
            (conversation_id, limit),
        )
        return [
            Message(
                id=row["id"],
                conversation_id=row["conversation_id"],
                role=row["role"],
                content=row["content"],
                created_at=row["created_at"],
                tokens=int(row["tokens"] or 0),
                metadata=_json(row["metadata"]),
            )
            for row in rows
        ]

    # ------------------------------------------------------------------ #
    def history_for_model(
        self,
        conversation_id: str,
        system_prompt: str = "",
        memory_context: str = "",
        max_messages: Optional[int] = None,
        max_chars: Optional[int] = None,
    ) -> List[Dict[str, str]]:
        """Assemble a bounded message list: system + memory + recent turns."""
        max_messages = int(max_messages or self.config.get("memory.max_context_messages", 24))
        max_chars = int(max_chars or 24000)
        history = self.messages(conversation_id, limit=max_messages * 3)
        selected: List[Message] = []
        used = 0
        for message in reversed(history):
            cost = len(message.content)
            if selected and (used + cost > max_chars):
                break
            selected.append(message)
            used += cost
            if len(selected) >= max_messages:
                break
        selected.reverse()
        prompt = [part for part in (system_prompt.strip(), memory_context.strip()) if part]
        messages: List[Dict[str, str]] = []
        if prompt:
            messages.append({"role": "system", "content": "\n\n".join(prompt)})
        # Skip legacy system rows: the system prompt is authoritative.
        messages.extend(
            message.as_model_message() for message in selected if message.role != "system"
        )
        return messages

    # ------------------------------------------------------------------ #
    def search(self, query: str, limit: int = 20) -> List[Dict[str, Any]]:
        query = (query or "").strip()
        if not query:
            return []
        if self.db.fts_available:
            from .memory import _fts_query

            fts_query = _fts_query(query)
            if fts_query:
                try:
                    rows = self.db.query(
                        "SELECT m.* FROM messages_fts f JOIN messages m ON m.rowid=f.rowid "
                        "WHERE messages_fts MATCH ? ORDER BY rank LIMIT ?",
                        (fts_query, limit),
                    )
                    return [_message_dict(row) for row in rows]
                except Exception:  # noqa: BLE001 - fall back to LIKE
                    pass
        rows = self.db.query(
            "SELECT * FROM messages WHERE content LIKE ? ORDER BY created_at DESC LIMIT ?",
            (f"%{query}%", limit),
        )
        return [_message_dict(row) for row in rows]

    def stats(self) -> Dict[str, Any]:
        conversations = int(self.db.scalar("SELECT COUNT(*) FROM conversations", default=0) or 0)
        messages = int(self.db.scalar("SELECT COUNT(*) FROM messages", default=0) or 0)
        tokens = int(self.db.scalar("SELECT COALESCE(SUM(tokens),0) FROM messages", default=0) or 0)
        return {"conversations": conversations, "messages": messages, "tokens": tokens}


def _json(raw: Any) -> Dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (json.JSONDecodeError, TypeError):  # pragma: no cover
        return {}


def _message_dict(row: Any) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "role": row["role"],
        "content": row["content"],
        "created_at": row["created_at"],
        "tokens": int(row["tokens"] or 0),
    }


__all__ = ["ConversationManager", "Message", "estimate_tokens"]
