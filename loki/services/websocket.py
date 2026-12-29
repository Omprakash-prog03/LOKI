"""Minimal, dependency free RFC 6455 WebSocket server implementation.

LOKI ships without third party packages, so the WebSocket layer required by the
live UI and the phone companion is implemented here: handshake, framing,
fragmentation, ping/pong keepalive and clean close.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ..logging_setup import get_logger
from ..utils import utc_now_iso

log = get_logger("services.websocket")

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_MESSAGE_BYTES = 8 * 1024 * 1024


class WebSocketError(Exception):
    """Protocol level failure."""


class WebSocketClosed(WebSocketError):
    """The peer closed the connection (or it broke)."""


def accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


@dataclass
class Frame:
    opcode: int
    payload: bytes

    @property
    def text(self) -> str:
        return self.payload.decode("utf-8", errors="replace")


@dataclass
class WebSocketConnection:
    """One upgraded HTTP connection."""

    rfile: Any
    wfile: Any
    sock: socket.socket
    address: str = ""
    path: str = "/"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    closed: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)
    connected_at: str = field(default_factory=utc_now_iso)
    messages_received: int = 0
    messages_sent: int = 0

    def __post_init__(self) -> None:
        self._send_lock = threading.Lock()
        self._fragment_opcode: Optional[int] = None
        self._fragments: List[bytes] = []

    # ------------------------------------------------------------------ #
    # low level IO
    # ------------------------------------------------------------------ #
    def _recv_exact(self, count: int, timeout: Optional[float] = None) -> Optional[bytes]:
        if count == 0:
            return b""
        previous = None
        try:
            previous = self.sock.gettimeout()
        except OSError:  # pragma: no cover
            previous = None
        try:
            if timeout is not None:
                self.sock.settimeout(timeout)
            else:
                self.sock.settimeout(None)
            data = self.rfile.read(count)
        except (socket.timeout, TimeoutError):
            return None
        except (OSError, ValueError) as exc:
            raise WebSocketClosed(f"socket error: {exc}") from exc
        finally:
            try:
                if previous is not None:
                    self.sock.settimeout(previous)
            except OSError:  # pragma: no cover
                pass
        if not data or len(data) < count:
            raise WebSocketClosed("peer closed the connection")
        return data

    def _send_frame(self, opcode: int, payload: bytes = b"") -> None:
        if self.closed:
            raise WebSocketClosed("connection is closed")
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        length = len(payload)
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", length))
        try:
            with self._send_lock:
                self.wfile.write(bytes(header) + payload)
                self.wfile.flush()
            self.messages_sent += 1
        except (OSError, ValueError) as exc:
            self.closed = True
            raise WebSocketClosed(f"send failed: {exc}") from exc

    # ------------------------------------------------------------------ #
    # public API
    # ------------------------------------------------------------------ #
    def send_text(self, text: str) -> None:
        self._send_frame(OP_TEXT, text.encode("utf-8"))

    def send_json(self, payload: Dict[str, Any]) -> None:
        self.send_text(json.dumps(payload, default=str))

    def send_bytes(self, data: bytes) -> None:
        self._send_frame(OP_BINARY, data)

    def ping(self) -> None:
        self._send_frame(OP_PING, b"loki")

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
        try:
            self._send_frame(OP_CLOSE, payload)
        except WebSocketClosed:
            pass
        self.closed = True
        try:
            self.sock.close()
        except OSError:  # pragma: no cover
            pass

    def receive(self, timeout: Optional[float] = None) -> Optional[Frame]:
        """Read one complete data frame; ``None`` on read timeout."""
        while True:
            header = self._recv_exact(2, timeout)
            if header is None:
                return None
            first, second = header[0], header[1]
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if not masked:
                self.close(1002, "client frames must be masked")
                raise WebSocketError("unmasked client frame")
            if length == 126:
                extended = self._recv_exact(2, timeout)
                if extended is None:
                    return None
                length = struct.unpack("!H", extended)[0]
            elif length == 127:
                extended = self._recv_exact(8, timeout)
                if extended is None:
                    return None
                length = struct.unpack("!Q", extended)[0]
            if length > MAX_FRAME_BYTES:
                self.close(1009, "frame too large")
                raise WebSocketError("frame too large")
            mask = self._recv_exact(4, timeout)
            if mask is None:
                return None
            payload = self._recv_exact(length, timeout) if length else b""
            if payload is None:
                return None
            decoded = _apply_mask(payload, mask)

            if opcode == OP_PING:
                self._send_frame(OP_PONG, decoded)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                code = struct.unpack("!H", decoded[:2])[0] if len(decoded) >= 2 else 1000
                reason = decoded[2:].decode("utf-8", errors="replace")
                log.debug("WebSocket %s closed by peer (%s %s)", self.id, code, reason)
                try:
                    self.close(code, reason)
                except Exception:  # pragma: no cover
                    pass
                raise WebSocketClosed("peer closed")
            if opcode in (OP_TEXT, OP_BINARY):
                if not fin:
                    self._fragment_opcode = opcode
                    self._fragments = [decoded]
                    continue
                self.messages_received += 1
                return Frame(opcode=opcode, payload=decoded)
            if opcode == OP_CONT:
                if self._fragment_opcode is None:
                    self.close(1002, "unexpected continuation frame")
                    raise WebSocketError("unexpected continuation")
                self._fragments.append(decoded)
                total = sum(len(part) for part in self._fragments)
                if total > MAX_MESSAGE_BYTES:
                    self.close(1009, "message too large")
                    raise WebSocketError("message too large")
                if fin:
                    payload = b"".join(self._fragments)
                    opcode = self._fragment_opcode
                    self._fragment_opcode = None
                    self._fragments = []
                    self.messages_received += 1
                    return Frame(opcode=opcode, payload=payload)
                continue
            self.close(1002, f"unsupported opcode {opcode}")
            raise WebSocketError(f"unsupported opcode {opcode}")

    def run(self, on_message: Callable[["WebSocketConnection", Dict[str, Any]], None]) -> None:
        """Serve a connection until it closes.  Blocks the calling thread."""
        try:
            while not self.closed:
                try:
                    frame = self.receive(timeout=1.0)
                except WebSocketClosed:
                    break
                if frame is None:
                    continue
                if frame.opcode != OP_TEXT:
                    continue
                try:
                    payload = json.loads(frame.text)
                except json.JSONDecodeError:
                    self.send_json({"type": "error", "error": "invalid JSON"})
                    continue
                if not isinstance(payload, dict):
                    self.send_json({"type": "error", "error": "expected a JSON object"})
                    continue
                try:
                    on_message(self, payload)
                except WebSocketClosed:
                    break
                except Exception as exc:  # noqa: BLE001 - one bad message must not kill the stream
                    log.warning("WebSocket handler error: %s", exc)
                    try:
                        self.send_json({"type": "error", "error": str(exc)})
                    except WebSocketClosed:
                        break
        finally:
            self.closed = True
            try:
                self.sock.close()
            except OSError:  # pragma: no cover
                pass

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "address": self.address,
            "path": self.path,
            "connected_at": self.connected_at,
            "metadata": self.metadata,
            "messages_sent": self.messages_sent,
            "messages_received": self.messages_received,
            "closed": self.closed,
        }


def _apply_mask(payload: bytes, mask: bytes) -> bytes:
    if not payload:
        return b""
    key = mask * (len(payload) // 4 + 1)
    return bytes(byte ^ key[index] for index, byte in enumerate(payload))


# --------------------------------------------------------------------------- #
class WebSocketHub:
    """Tracks live connections and broadcasts events to them."""

    def __init__(self) -> None:
        self._connections: Dict[str, WebSocketConnection] = {}
        self._lock = threading.RLock()

    def add(self, connection: WebSocketConnection, channel: str = "default") -> None:
        connection.metadata.setdefault("channel", channel)
        with self._lock:
            self._connections[connection.id] = connection
        log.debug("WebSocket %s connected (%s)", connection.id, channel)

    def remove(self, connection: WebSocketConnection) -> None:
        with self._lock:
            self._connections.pop(connection.id, None)
        log.debug("WebSocket %s disconnected", connection.id)

    def connections(self, channel: Optional[str] = None) -> List[WebSocketConnection]:
        with self._lock:
            items = list(self._connections.values())
        if channel is None:
            return items
        return [conn for conn in items if conn.metadata.get("channel") == channel]

    def broadcast(self, payload: Dict[str, Any], channel: Optional[str] = None) -> int:
        sent = 0
        for connection in self.connections(channel):
            if connection.closed:
                self.remove(connection)
                continue
            try:
                connection.send_json(payload)
                sent += 1
            except (WebSocketClosed, OSError):
                self.remove(connection)
        return sent

    def send_to(self, connection_id: str, payload: Dict[str, Any]) -> bool:
        with self._lock:
            connection = self._connections.get(connection_id)
        if connection is None or connection.closed:
            return False
        try:
            connection.send_json(payload)
            return True
        except (WebSocketClosed, OSError):
            self.remove(connection)
            return False

    def close_all(self) -> None:
        for connection in self.connections():
            try:
                connection.close(1001, "server shutting down")
            except Exception:  # pragma: no cover
                pass
        with self._lock:
            self._connections.clear()

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            items = list(self._connections.values())
        return {
            "connections": len(items),
            "channels": sorted({str(conn.metadata.get("channel")) for conn in items}),
            "details": [conn.to_dict() for conn in items[:20]],
        }


def upgrade_connection(
    rfile: Any,
    wfile: Any,
    sock: socket.socket,
    headers: Any,
    address: str = "",
    path: str = "/",
) -> Optional[WebSocketConnection]:
    """Complete the server side of the WebSocket handshake."""
    key = headers.get("Sec-WebSocket-Key")
    version = headers.get("Sec-WebSocket-Version")
    upgrade = (headers.get("Upgrade") or "").lower()
    if upgrade != "websocket" or not key:
        wfile.write(
            b"HTTP/1.1 400 Bad Request\r\nContent-Type: text/plain\r\nContent-Length: 22\r\n\r\nWebSocket key required"
        )
        wfile.flush()
        return None
    if version and version != "13":
        wfile.write(
            b"HTTP/1.1 426 Upgrade Required\r\nSec-WebSocket-Version: 13\r\nContent-Length: 0\r\n\r\n"
        )
        wfile.flush()
        return None
    accept = accept_key(str(key).strip())
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
    )
    try:
        wfile.write(response.encode("ascii"))
        wfile.flush()
    except OSError:  # pragma: no cover
        return None
    return WebSocketConnection(rfile=rfile, wfile=wfile, sock=sock, address=address, path=path)


__all__ = [
    "WebSocketConnection",
    "WebSocketHub",
    "WebSocketClosed",
    "WebSocketError",
    "Frame",
    "upgrade_connection",
    "accept_key",
]
