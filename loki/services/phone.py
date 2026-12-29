"""Phone communication service.

The companion device pairs with LOKI using a short lived code, receives a bearer
token, and then talks to LOKI over the same WebSocket server the desktop UI uses.
Messages are persisted, authenticated and routed through the same Guardian and
conversation pipeline as the desktop interface.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ..errors import SecurityError
from ..logging_setup import get_logger
from ..utils import utc_now_iso
from .database import Database, new_id

log = get_logger("services.phone")

PAIRING_TTL_SECONDS = 300
TOKEN_PREFIX = "loki-phone-"


@dataclass
class PairingSession:
    code: str
    device_name: str
    created_at: float
    expires_at: float
    used: bool = False


@dataclass
class Device:
    id: str
    name: str
    created_at: str
    last_seen: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at,
            "last_seen": self.last_seen,
            "metadata": self.metadata,
        }


class PhoneCommunicationService:
    """Pairing, authentication and message routing for companion devices."""

    def __init__(
        self,
        database: Database,
        config: Any,
        guardian: Any = None,
        conversations: Any = None,
        notifications: Any = None,
        hub: Any = None,
        message_handler: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        status_provider: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.db = database
        self.config = config
        self.guardian = guardian
        self.conversations = conversations
        self.notifications = notifications
        self.hub = hub
        self.message_handler = message_handler
        self.status_provider = status_provider
        self._lock = threading.RLock()
        self._pairings: Dict[str, PairingSession] = {}
        self._connections: Dict[str, List[str]] = {}  # device_id -> connection ids
        self._received = 0
        self._sent = 0

    # ------------------------------------------------------------------ #
    @property
    def enabled(self) -> bool:
        return bool(self.config.get("services.phone_enabled", True))

    # ------------------------------------------------------------------ #
    # pairing
    # ------------------------------------------------------------------ #
    def start_pairing(self, device_name: str = "Phone") -> Dict[str, Any]:
        if not self.enabled:
            raise SecurityError("Phone communication is disabled in the LOKI configuration")
        code = f"{secrets.randbelow(900000) + 100000:06d}"
        now = time.monotonic()
        session = PairingSession(
            code=code,
            device_name=device_name.strip()[:64] or "Phone",
            created_at=now,
            expires_at=now + PAIRING_TTL_SECONDS,
        )
        with self._lock:
            # Drop expired sessions to keep the table tiny.
            self._pairings = {
                key: value for key, value in self._pairings.items() if value.expires_at > now
            }
            self._pairings[code] = session
        self.config.set("services.phone_pairing_active", True)
        if self.guardian is not None:
            self.guardian._audit(  # noqa: SLF001 - internal audit helper
                "phone.pairing_started",
                actor="user",
                target=device_name,
                outcome="success",
                severity="info",
            )
        return {
            "code": code,
            "device_name": session.device_name,
            "expires_in": PAIRING_TTL_SECONDS,
            "expires_at": utc_now_iso(),
        }

    def pair(self, code: str, device_name: str = "Phone", metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self.enabled:
            raise SecurityError("Phone communication is disabled")
        code = str(code or "").strip()
        now = time.monotonic()
        with self._lock:
            session = self._pairings.get(code)
            if session is None or session.used or session.expires_at < now:
                if self.guardian is not None:
                    self.guardian._audit(  # noqa: SLF001
                        "phone.pair_failed",
                        actor="device",
                        target=device_name,
                        outcome="denied",
                        severity="warning",
                    )
                raise SecurityError("Invalid or expired pairing code")
            session.used = True
        device_id = new_id("dev-")
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        created = utc_now_iso()
        self.db.execute(
            "INSERT INTO devices(id, name, token_hash, created_at, last_seen, metadata) VALUES (?,?,?,?,?,?)",
            (
                device_id,
                device_name.strip()[:64] or session.device_name,
                _hash(token),
                created,
                created,
                json.dumps(metadata or {}, default=str),
            ),
        )
        if self.guardian is not None:
            self.guardian._audit(  # noqa: SLF001
                "phone.paired",
                actor="device",
                target=device_id,
                outcome="success",
                severity="warning",
            )
        if self.notifications is not None:
            self.notifications.notify(
                "success", "Phone paired", f"{device_name} can now talk to LOKI"
            )
        return {
            "device_id": device_id,
            "token": token,
            "name": device_name,
            "paired_at": created,
        }

    def authenticate(self, token: str) -> Device:
        if not token or not str(token).startswith(TOKEN_PREFIX):
            raise SecurityError("Invalid device token")
        row = self.db.query_one("SELECT * FROM devices WHERE token_hash=?", (_hash(str(token)),))
        if row is None:
            raise SecurityError("Unknown device token")
        now = utc_now_iso()
        self.db.execute("UPDATE devices SET last_seen=? WHERE id=?", (now, row["id"]))
        return Device(
            id=row["id"],
            name=row["name"] or "Phone",
            created_at=row["created_at"],
            last_seen=now,
            metadata=_json(row["metadata"]),
        )

    def devices(self) -> List[Dict[str, Any]]:
        rows = self.db.query("SELECT * FROM devices ORDER BY created_at DESC")
        return [
            Device(
                id=row["id"],
                name=row["name"] or "Phone",
                created_at=row["created_at"],
                last_seen=row["last_seen"],
                metadata=_json(row["metadata"]),
            ).to_dict()
            for row in rows
        ]

    def revoke(self, device_id: str) -> bool:
        cursor = self.db.execute("DELETE FROM devices WHERE id=?", (device_id,))
        with self._lock:
            self._connections.pop(device_id, None)
        if self.guardian is not None:
            self.guardian._audit(  # noqa: SLF001
                "phone.revoked",
                actor="user",
                target=device_id,
                outcome="success",
                severity="warning",
            )
        return cursor.rowcount > 0

    # ------------------------------------------------------------------ #
    # connections
    # ------------------------------------------------------------------ #
    def register_connection(self, device: Device, connection_id: str) -> None:
        with self._lock:
            ids = self._connections.setdefault(device.id, [])
            if connection_id not in ids:
                ids.append(connection_id)
        self._note("in", device.name, "connected", {"connection_id": connection_id})

    def unregister_connection(self, device_id: str, connection_id: str) -> None:
        with self._lock:
            ids = self._connections.get(device_id, [])
            if connection_id in ids:
                ids.remove(connection_id)

    def send_to_device(self, device_id: str, payload: Dict[str, Any]) -> bool:
        if self.hub is None:
            return False
        with self._lock:
            connection_ids = list(self._connections.get(device_id, []))
        sent = False
        for connection_id in connection_ids:
            if self.hub.send_to(connection_id, payload):
                sent = True
            else:
                self.unregister_connection(device_id, connection_id)
        if sent:
            self._sent += 1
        return sent

    # ------------------------------------------------------------------ #
    # message handling
    # ------------------------------------------------------------------ #
    def handle_message(self, device: Device, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Route one incoming message from a paired device."""
        kind = str(payload.get("type") or "chat")
        self._received += 1
        if kind == "ping":
            return {"type": "pong", "at": utc_now_iso()}
        if kind == "status":
            status = self.status_provider() if self.status_provider else {}
            return {"type": "status", "status": status, "at": utc_now_iso()}
        if kind == "chat":
            message = str(payload.get("message") or payload.get("text") or "").strip()
            if not message:
                return {"type": "error", "error": "empty message"}
            self._note("in", device.name, message, {"conversation_id": payload.get("conversation_id")})
            if self.message_handler is None:
                return {"type": "error", "error": "LOKI's assistant is not available"}
            try:
                response = self.message_handler(
                    {
                        "message": message,
                        "device": device.to_dict(),
                        "conversation_id": payload.get("conversation_id"),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - return a real error to the device
                log.warning("Phone chat failed: %s", exc)
                return {"type": "error", "error": str(exc)}
            reply_text = str(response.get("reply") or "")
            self._note("out", device.name, reply_text, response.get("metadata") or {})
            return {
                "type": "chat.reply",
                "reply": reply_text,
                "conversation_id": response.get("conversation_id"),
                "model": response.get("model"),
                "at": utc_now_iso(),
            }
        if kind == "history":
            if self.conversations is None:
                return {"type": "error", "error": "conversations unavailable"}
            conversation_id = str(payload.get("conversation_id") or "")
            if not conversation_id:
                return {"type": "error", "error": "conversation_id required"}
            messages = [
                message.to_dict()
                for message in self.conversations.messages(conversation_id, limit=50)
            ]
            return {"type": "history", "conversation_id": conversation_id, "messages": messages}
        return {"type": "error", "error": f"unsupported message type: {kind}"}

    # ------------------------------------------------------------------ #
    def _note(self, direction: str, peer: str, content: str, metadata: Dict[str, Any]) -> None:
        try:
            self.db.execute(
                "INSERT INTO phone_messages(at, direction, peer, content, metadata) VALUES (?,?,?,?,?)",
                (utc_now_iso(), direction, peer, content[:8000], json.dumps(metadata or {}, default=str)),
            )
        except Exception as exc:  # pragma: no cover
            log.debug("Could not persist phone message: %s", exc)

    def messages(self, limit: int = 50) -> List[Dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM phone_messages ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [
            {
                "id": row["id"],
                "at": row["at"],
                "direction": row["direction"],
                "peer": row["peer"],
                "content": row["content"],
                "metadata": _json(row["metadata"]),
            }
            for row in rows
        ]

    def status(self) -> Dict[str, Any]:
        with self._lock:
            connected = sum(len(ids) for ids in self._connections.values())
            paired = len(self._connections)
        return {
            "enabled": self.enabled,
            "paired_devices": len(self.devices()),
            "connected_devices": paired,
            "connections": connected,
            "received": self._received,
            "sent": self._sent,
            "pairing_available": self.enabled and self.hub is not None,
        }


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _json(raw: Any) -> Dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (json.JSONDecodeError, TypeError):  # pragma: no cover
        return {}


__all__ = ["PhoneCommunicationService", "Device", "PAIRING_TTL_SECONDS"]
