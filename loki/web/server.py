"""LOKI web server: static UI, JSON API, Server-Sent Events and WebSocket.

Built on the standard library so LOKI has no mandatory third party dependency.
"""

from __future__ import annotations

import json
import mimetypes
import socket
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..logging_setup import get_logger
from ..services.websocket import OP_TEXT, WebSocketClosed, upgrade_connection
from ..utils import find_free_port
from .api import LokiAPI
from .auth import (
    cors_origin,
    extract_token,
    host_allowed,
    origin_allowed,
    requires_token,
)
from ..instance import tokens_match

log = get_logger("web.server")

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".map": "application/json",
}


class LokiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: Tuple[str, int],
        handler: Any,
        app: Any,
        api_token: Optional[str] = None,
        allowed_origins: Optional[Tuple[str, ...]] = None,
    ) -> None:
        self.app = app
        self.api_token = api_token or ""
        self.allowed_origins = tuple(allowed_origins or ())
        super().__init__(address, handler)

    def handle_error(self, request, client_address) -> None:  # pragma: no cover - noisy sockets
        log.debug("Request handler error for %s", client_address, exc_info=True)


class LokiRequestHandler(BaseHTTPRequestHandler):
    server_version = "LOKI/2"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------ #
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    # ------------------------------------------------------------------ #
    def _cors_headers(self) -> None:
        """Echo the calling origin when it is allowed; never send a wildcard."""
        server = self.server
        origin = self.headers.get("Origin") if self.headers else None
        allowed = cors_origin(origin, getattr(server, "allowed_origins", ()))
        if allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers", "Content-Type, Authorization, X-Loki-Token"
        )

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self' ws: wss:; frame-ancestors *",
        )

    def _deny(self, status: HTTPStatus, message: str) -> None:
        self._send_json(status, {"ok": False, "error": message})

    def _check_access(self, path: str, method: str, query: Dict[str, list]) -> bool:
        """Apply the loopback access policy.  Returns False when already answered."""
        server = self.server
        allowlist = getattr(server, "allowed_origins", ())
        origin = self.headers.get("Origin") if self.headers else None
        if method != "OPTIONS" and not origin_allowed(origin, allowlist):
            log.warning("Blocked cross-origin request from %r to %s", origin, path)
            self._deny(HTTPStatus.FORBIDDEN, "cross-origin requests are not allowed")
            return False
        token = getattr(server, "api_token", "") or ""
        if token and path.startswith("/api") and not host_allowed(
            self.headers.get("Host") if self.headers else None, allowlist
        ):
            self._deny(HTTPStatus.FORBIDDEN, "invalid Host header")
            return False
        if token and requires_token(path):
            provided = extract_token(self.headers, query) if self.headers else ""
            if not tokens_match(token, provided):
                self._deny(
                    HTTPStatus.UNAUTHORIZED,
                    "missing or invalid access token (start the engine through `loki`)",
                )
                return False
        return True

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        api: LokiAPI = self.server.app.api  # type: ignore[attr-defined]

        if not self._check_access(path, method, query):
            return

        if path in ("/ws", "/ws/phone"):
            self._handle_websocket(path, query)
            return

        body: Dict[str, Any] = {}
        if method in {"POST", "PUT", "DELETE"}:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if raw:
                try:
                    parsed_body = json.loads(raw.decode("utf-8", errors="replace"))
                    body = parsed_body if isinstance(parsed_body, dict) else {"value": parsed_body}
                except json.JSONDecodeError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON body"})
                    return

        if path.startswith("/api"):
            try:
                result = api.handle(method, path, query, body)
            except Exception as exc:  # noqa: BLE001 - report, never crash the server
                log.exception("API error for %s %s", method, path)
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": f"{type(exc).__name__}: {exc}"},
                )
                return
            kind = result[0]
            if kind == "sse":
                # LokiAPI returns ("sse", status, generator).
                self._stream_sse(result[2] if len(result) > 2 else result[1])
                return
            status, payload = result[1], result[2]
            self._send_json(status, payload)
            return

        if method == "GET":
            self._serve_static(path)
            return
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"})

    # ------------------------------------------------------------------ #
    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        try:
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors_headers()
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover - client left
            self.close_connection = True

    def _stream_sse(self, generator: Any) -> None:
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self._cors_headers()
            self._security_headers()
            self.end_headers()
            self.close_connection = True
            for event in generator:
                if event is None:
                    continue
                chunk = f"data: {json.dumps(event, default=str)}\n\n"
                self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
        finally:
            try:
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except Exception:  # pragma: no cover
                pass

    # ------------------------------------------------------------------ #
    def _serve_static(self, path: str) -> None:
        app = self.server.app  # type: ignore[attr-defined]
        static_dir = Path(app.paths.static_dir)
        relative = path.lstrip("/") or "index.html"
        if relative in {"", "index", "index.html"}:
            relative = "index.html"
        candidate = (static_dir / relative).resolve()
        try:
            candidate.relative_to(static_dir.resolve())
        except ValueError:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            return
        if not candidate.is_file():
            # Single page app: unknown paths fall back to index.html.
            index = static_dir / "index.html"
            if index.is_file():
                candidate = index
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
        try:
            data = candidate.read_bytes()
        except OSError:  # pragma: no cover
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "cannot read asset"})
            return
        content_type = STATIC_TYPES.get(candidate.suffix.lower()) or mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self._security_headers()
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
            self.close_connection = True

    # ------------------------------------------------------------------ #
    def _handle_websocket(self, path: str, query: Dict[str, list]) -> None:
        app = self.server.app  # type: ignore[attr-defined]
        hub = app.container.get("websocket")
        if hub is None:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "websocket hub unavailable"})
            return
        connection = upgrade_connection(
            self.rfile,
            self.wfile,
            self.connection,
            self.headers,
            address=self.address_string(),
            path=path,
        )
        if connection is None:
            self.close_connection = True
            return
        self.close_connection = True
        phone = app.container.get("phone")
        device = None
        channel = "ui"
        if path == "/ws/phone":
            token = (query.get("token") or [""])[0]
            try:
                device = phone.authenticate(token) if phone is not None else None
            except Exception:
                connection.send_json({"type": "error", "error": "authentication failed"})
                connection.close(4001, "authentication failed")
                return
            if device is None:
                connection.send_json({"type": "error", "error": "phone service disabled"})
                connection.close(4003, "phone service disabled")
                return
            channel = f"phone:{device.id}"
            connection.metadata["device_id"] = device.id
            phone.register_connection(device, connection.id)
        hub.add(connection, channel)
        try:
            connection.send_json(
                {
                    "type": "welcome",
                    "channel": channel,
                    "connection_id": connection.id,
                    "status": app.status(include_models=False).get("system_status"),
                    "recent_events": app.event_bus.recent(limit=10),
                }
            )
        except WebSocketClosed:  # pragma: no cover
            hub.remove(connection)
            return

        def on_message(conn: Any, payload: Dict[str, Any]) -> None:
            kind = str(payload.get("type") or "")
            if kind in {"ping", "keepalive"}:
                conn.send_json({"type": "pong", "at": time.time()})
                return
            if kind == "subscribe":
                conn.metadata["topic"] = payload.get("topic")
                conn.send_json({"type": "subscribed", "topic": conn.metadata["topic"]})
                return
            if channel.startswith("phone:") and device is not None and phone is not None:
                reply = phone.handle_message(device, payload)
                conn.send_json(reply)
                return
            if kind == "chat":
                message = str(payload.get("message") or "").strip()
                if not message:
                    conn.send_json({"type": "error", "error": "empty message"})
                    return
                assistant = app.assistant
                if assistant is None:
                    conn.send_json({"type": "error", "error": "assistant unavailable"})
                    return
                cv = app.container.get("conversations")
                conversation = cv.ensure(payload.get("conversation_id"), title=message[:60]) if cv else {}
                conn.send_json({"type": "chat.started", "conversation_id": conversation.get("id")})
                result = assistant.chat(message, conversation_id=conversation.get("id"))
                conn.send_json({"type": "chat.reply", **result})
                return
            conn.send_json({"type": "error", "error": f"unsupported message type: {kind}"})

        try:
            connection.run(on_message)
        finally:
            hub.remove(connection)
            if device is not None and phone is not None:
                phone.unregister_connection(device.id, connection.id)


class WebServer:
    """Owns the HTTP server thread."""

    def __init__(
        self,
        app: Any,
        host: str = "127.0.0.1",
        port: int = 8765,
        api_token: Optional[str] = None,
        allowed_origins: Optional[Tuple[str, ...]] = None,
    ) -> None:
        self.app = app
        self.api_token = api_token or ""
        self.allowed_origins = tuple(allowed_origins or ())
        self.requested_host = host
        self.requested_port = int(port)
        self.host = host
        self.port = int(port)
        self._httpd: Optional[LokiHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self.started_at: Optional[str] = None
        self.api = LokiAPI(app)

    # ------------------------------------------------------------------ #
    def start(self) -> bool:
        if self._running:
            return True
        attempts = [self.requested_port] + [
            find_free_port(self.requested_port + 1, host=self.requested_host) for _ in range(2)
        ]
        last_error: Optional[Exception] = None
        for candidate in dict.fromkeys(attempts):
            try:
                httpd = LokiHTTPServer(
                    (self.requested_host, int(candidate)),
                    LokiRequestHandler,
                    self.app,
                    api_token=self.api_token,
                    allowed_origins=self.allowed_origins,
                )
            except OSError as exc:
                last_error = exc
                log.warning("Could not bind %s:%s (%s)", self.requested_host, candidate, exc)
                continue
            self._httpd = httpd
            self.host = self.requested_host
            # Port 0 means "any free port": report the port actually bound.
            self.port = int(httpd.server_address[1])
            self._thread = threading.Thread(
                target=httpd.serve_forever, kwargs={"poll_interval": 0.25}, name="loki-http", daemon=True
            )
            self._thread.start()
            self._running = True
            self.started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
            log.info("LOKI interface listening on http://%s:%s", self.host, self.port)
            try:
                self.app.config.set(
                    "server.last_bound_port", self.port, save=False
                )
            except Exception:  # pragma: no cover
                pass
            return True
        log.error("Could not start the LOKI web server: %s", last_error)
        self._running = False
        return False

    def stop(self) -> Dict[str, Any]:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception as exc:  # pragma: no cover
                log.warning("Error stopping the HTTP server: %s", exc)
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._httpd = None
        self._thread = None
        self._running = False
        return {"stopped": True, "host": self.host, "port": self.port}

    def shutdown(self) -> Dict[str, Any]:  # container service contract
        return self.stop()

    def status(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "host": self.host,
            "port": self.port,
            "url": f"http://{self.host}:{self.port}",
            "started_at": self.started_at,
            "token_required": bool(self.api_token),
        }

    def url(self, browser_host: str = "127.0.0.1") -> str:
        return f"http://{browser_host}:{self.port}"


__all__ = ["WebServer", "LokiRequestHandler", "LokiHTTPServer"]
