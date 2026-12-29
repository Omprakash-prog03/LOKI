"""Notification service: durable, subscribable user facing events."""

from __future__ import annotations

import json
import threading
from typing import Any, Callable, Dict, List, Optional

from ..logging_setup import get_logger
from ..utils import utc_now_iso
from .database import Database

log = get_logger("services.notifications")

LEVELS = ("info", "success", "warning", "error", "critical")


class NotificationService:
    """Stores notifications and fans them out to live subscribers (WebSocket)."""

    def __init__(self, database: Database) -> None:
        self.db = database
        self._lock = threading.RLock()
        self._subscribers: List[Callable[[Dict[str, Any]], None]] = []
        self._count = 0

    # ------------------------------------------------------------------ #
    def notify(
        self,
        level: str,
        title: str,
        body: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        level = level if level in LEVELS else "info"
        at = utc_now_iso()
        with self._lock:
            cursor = self.db.execute(
                "INSERT INTO notifications(at, level, title, body, read, metadata) VALUES (?,?,?,?,0,?)",
                (at, level, title[:200], body[:4000], json.dumps(metadata or {}, default=str)),
            )
            notification = {
                "id": cursor.lastrowid,
                "at": at,
                "level": level,
                "title": title,
                "body": body,
                "read": False,
                "metadata": metadata or {},
            }
            self._count += 1
            subscribers = list(self._subscribers)
        for subscriber in subscribers:
            try:
                subscriber(notification)
            except Exception:  # pragma: no cover - subscribers are isolated
                continue
        return notification

    # ------------------------------------------------------------------ #
    def subscribe(self, callback: Callable[[Dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    # ------------------------------------------------------------------ #
    def list(self, limit: int = 50, unread_only: bool = False) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM notifications"
        if unread_only:
            sql += " WHERE read=0"
        sql += " ORDER BY id DESC LIMIT ?"
        rows = self.db.query(sql, (limit,))
        return [
            {
                "id": row["id"],
                "at": row["at"],
                "level": row["level"],
                "title": row["title"],
                "body": row["body"],
                "read": bool(row["read"]),
                "metadata": _json(row["metadata"]),
            }
            for row in rows
        ]

    def mark_read(self, notification_id: int) -> bool:
        cursor = self.db.execute("UPDATE notifications SET read=1 WHERE id=?", (notification_id,))
        return cursor.rowcount > 0

    def mark_all_read(self) -> int:
        cursor = self.db.execute("UPDATE notifications SET read=1 WHERE read=0")
        return cursor.rowcount

    def clear(self) -> int:
        cursor = self.db.execute("DELETE FROM notifications")
        return cursor.rowcount

    def unread_count(self) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM notifications WHERE read=0", default=0) or 0)

    def cleanup(self, keep: int = 500) -> int:
        total = int(self.db.scalar("SELECT COUNT(*) FROM notifications", default=0) or 0)
        if total <= keep:
            return 0
        cursor = self.db.execute(
            "DELETE FROM notifications WHERE id IN "
            "(SELECT id FROM notifications ORDER BY id ASC LIMIT ?)",
            (total - keep,),
        )
        return cursor.rowcount

    def stats(self) -> Dict[str, Any]:
        return {
            "total": int(self.db.scalar("SELECT COUNT(*) FROM notifications", default=0) or 0),
            "unread": self.unread_count(),
            "emitted": self._count,
            "subscribers": len(self._subscribers),
        }


def _json(raw: Any) -> Dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (json.JSONDecodeError, TypeError):  # pragma: no cover
        return {}


__all__ = ["NotificationService", "LEVELS"]
