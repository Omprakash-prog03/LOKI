"""Thread safe event bus used by the UI (WebSocket), the startup screen and logs."""

from __future__ import annotations

import fnmatch
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional

from ..logging_setup import get_logger
from ..utils import utc_now_iso

log = get_logger("core.events")


@dataclass
class Event:
    topic: str
    payload: Dict[str, Any] = field(default_factory=dict)
    at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return {"topic": self.topic, "payload": self.payload, "at": self.at}


class EventBus:
    """Publish/subscribe with wildcard topics and a replay buffer."""

    def __init__(self, buffer_size: int = 400) -> None:
        self._subscribers: List[tuple[str, Callable[[Event], None]]] = []
        self._buffer: Deque[Event] = deque(maxlen=max(10, buffer_size))
        self._lock = threading.RLock()
        self._published = 0

    # ------------------------------------------------------------------ #
    def subscribe(self, topic: str, callback: Callable[[Event], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append((topic, callback))

        def unsubscribe() -> None:
            with self._lock:
                for entry in list(self._subscribers):
                    if entry[1] is callback:
                        self._subscribers.remove(entry)

        return unsubscribe

    def publish(self, topic: str, payload: Optional[Dict[str, Any]] = None) -> Event:
        event = Event(topic=topic, payload=payload or {})
        with self._lock:
            self._buffer.append(event)
            self._published += 1
            subscribers = list(self._subscribers)
        for pattern, callback in subscribers:
            if pattern == "*" or pattern == topic or fnmatch.fnmatchcase(topic, pattern):
                try:
                    callback(event)
                except Exception as exc:  # noqa: BLE001 - subscribers are isolated
                    log.debug("Event subscriber failed for %s: %s", topic, exc)
        return event

    # ------------------------------------------------------------------ #
    def recent(self, limit: int = 50, topic: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            events = list(self._buffer)
        if topic:
            events = [
                event
                for event in events
                if event.topic == topic or fnmatch.fnmatchcase(event.topic, topic)
            ]
        return [event.to_dict() for event in events[-limit:]]

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "published": self._published,
                "buffered": len(self._buffer),
                "subscribers": len(self._subscribers),
            }


__all__ = ["EventBus", "Event"]
