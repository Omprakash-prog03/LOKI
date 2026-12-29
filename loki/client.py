"""Client for the LOKI engine.

Every interface — the desktop application, the CLI, tests — talks to the engine
through this class.  It is intentionally boring: discover the endpoint, attach
the bearer token, speak JSON over loopback HTTP, parse SSE for streaming.

Design rules:

* No business logic here; the engine is the single source of truth.
* Never log or echo the token.
* Fail with :class:`EngineUnavailable` (and a hint) instead of raising
  ``URLError`` from deep inside ``urllib``.
* Refuse to talk to a non-loopback endpoint unless explicitly allowed.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .errors import LokiError
from .instance import EngineEndpoint, EngineRegistry, is_loopback_endpoint
from .logging_setup import get_logger

log = get_logger("client")

DEFAULT_TIMEOUT = 15.0


class EngineUnavailable(LokiError):
    """The engine is not running, not reachable, or not authorised."""

    def __init__(self, message: str, hint: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.status = status


class EngineRequestError(LokiError):
    """The engine answered with an error payload."""

    def __init__(self, message: str, status: int = 0, payload: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.payload = payload or {}


@dataclass
class Response:
    status: int
    payload: Any
    headers: Dict[str, str]

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class EngineClient:
    """A thin, token-aware JSON client for one engine endpoint."""

    def __init__(
        self,
        endpoint: EngineEndpoint,
        timeout: float = DEFAULT_TIMEOUT,
        allow_remote: bool = False,
    ) -> None:
        if not allow_remote and not is_loopback_endpoint(endpoint.host):
            raise EngineUnavailable(
                f"Refusing to talk to a non-loopback engine ({endpoint.host})",
                hint="LOKI only exposes its API on 127.0.0.1 by default.",
            )
        self.endpoint = endpoint
        self.timeout = float(timeout)

    # ------------------------------------------------------------------ #
    # construction
    # ------------------------------------------------------------------ #
    @classmethod
    def from_registry(
        cls, paths: Any = None, timeout: float = DEFAULT_TIMEOUT, probe: bool = True
    ) -> "EngineClient":
        registry = EngineRegistry(paths)
        endpoint = registry.live_endpoint() if probe else registry.read()
        if endpoint is None:
            raise EngineUnavailable(
                "The LOKI engine is not running",
                hint="Start it with `loki start`, or just run `loki`.",
            )
        return cls(endpoint, timeout=timeout)

    @classmethod
    def connect(
        cls,
        paths: Any = None,
        autostart: bool = False,
        timeout: float = 30.0,
        allow_remote: bool = False,
    ) -> "EngineClient":
        """Attach to the running engine, optionally starting one first."""
        try:
            return cls.from_registry(paths)
        except EngineUnavailable:
            if not autostart:
                raise
        from .daemon import start_engine

        endpoint = start_engine(paths, timeout=timeout)
        return cls(endpoint, allow_remote=allow_remote)

    # ------------------------------------------------------------------ #
    # transport
    # ------------------------------------------------------------------ #
    def _url(self, path: str, query: Optional[Dict[str, Any]] = None) -> str:
        if not path.startswith("/"):
            path = "/" + path
        url = f"{self.endpoint.url}{path}"
        if query:
            clean = {k: v for k, v in query.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        return url

    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "LOKI-client"}
        if self.endpoint.token:
            headers["Authorization"] = f"Bearer {self.endpoint.token}"
        return headers

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        query: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Response:
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._url(path, query), data=data, headers=headers, method=method.upper()
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
                return Response(
                    status=response.status,
                    payload=_decode(raw),
                    headers={k.lower(): v for k, v in response.headers.items()},
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            payload = _decode(raw) if raw else {}
            if exc.code == 401:
                raise EngineUnavailable(
                    "The engine rejected the access token",
                    hint="Restart the engine with `loki restart` so a fresh token is issued.",
                    status=401,
                ) from None
            message = ""
            if isinstance(payload, dict):
                message = str(payload.get("error") or payload.get("message") or "")
            raise EngineRequestError(
                message or f"HTTP {exc.code} for {method} {path}", status=exc.code, payload=payload if isinstance(payload, dict) else {}
            ) from None
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            raise EngineUnavailable(
                f"Cannot reach the LOKI engine at {self.endpoint.url}",
                hint=f"{type(exc).__name__}: {exc}. Try `loki start`.",
            ) from None

    def get(self, path: str, query: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None) -> Any:
        return self.request("GET", path, query=query, timeout=timeout).payload

    def post(self, path: str, body: Any = None, query: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None) -> Any:
        return self.request("POST", path, body=body if body is not None else {}, query=query, timeout=timeout).payload

    def delete(self, path: str, query: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None) -> Any:
        return self.request("DELETE", path, query=query, timeout=timeout).payload

    # ------------------------------------------------------------------ #
    # streaming
    # ------------------------------------------------------------------ #
    def stream(
        self,
        path: str,
        query: Optional[Dict[str, Any]] = None,
        timeout: float = 600.0,
        method: str = "GET",
        body: Any = None,
    ) -> Iterator[Dict[str, Any]]:
        """Iterate over Server-Sent Events, skipping the ``[DONE]`` sentinel."""
        data = None
        headers = self._headers()
        headers["Accept"] = "text/event-stream"
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._url(path, query), data=data, headers=headers, method=method.upper()
        )
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            message = ""
            try:
                payload = json.loads(exc.read().decode("utf-8") or "{}")
                message = str(payload.get("error") or payload.get("message") or "")
            except Exception:  # pragma: no cover - malformed error body
                pass
            if exc.code == 401:
                raise EngineUnavailable("The engine rejected the access token", status=401) from None
            raise EngineRequestError(message or f"HTTP {exc.code}", status=exc.code) from None
        except (urllib.error.URLError, OSError) as exc:
            raise EngineUnavailable(f"Streaming failed: {exc}") from None
        with response:
            for raw_line in response:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if chunk == "[DONE]":
                    return
                try:
                    yield json.loads(chunk)
                except json.JSONDecodeError:  # pragma: no cover - defensive
                    continue

    def websocket_url(self, path: str = "/ws") -> str:
        """``ws://`` URL with the token attached (browsers cannot set headers)."""
        base = self.endpoint.url.replace("http://", "ws://").replace("https://", "wss://")
        token = urllib.parse.quote(self.endpoint.token or "")
        return f"{base}{path}?token={token}"

    # ------------------------------------------------------------------ #
    # convenience API (thin: one method per engine route)
    # ------------------------------------------------------------------ #
    def health(self) -> Dict[str, Any]:
        return self.get("/api/health", timeout=5.0)

    def engine_info(self) -> Dict[str, Any]:
        return self.get("/api/engine")

    def boot(self) -> Dict[str, Any]:
        return self.get("/api/boot", timeout=5.0)

    def status(self, include_models: bool = True) -> Dict[str, Any]:
        return self.get("/api/status", {"models": "1" if include_models else "0"})

    def models(self) -> Dict[str, Any]:
        return self.get("/api/models")

    def selection(self) -> Dict[str, Any]:
        return self.get("/api/models/selection")

    def select_model(self, key: str) -> Dict[str, Any]:
        return self.post("/api/models/select", {"key": key}, timeout=600.0)

    def unload_model(self) -> Dict[str, Any]:
        return self.post("/api/models/unload", {}, timeout=120.0)

    def providers(self) -> Dict[str, Any]:
        return self.get("/api/providers")

    def set_provider_enabled(self, provider: str, enabled: bool) -> Dict[str, Any]:
        return self.post(f"/api/providers/{urllib.parse.quote(provider)}/enable", {"enabled": bool(enabled)})

    def start_provider(self, provider: str) -> Dict[str, Any]:
        return self.post(f"/api/providers/{urllib.parse.quote(provider)}/start", {}, timeout=180.0)

    def stop_provider(self, provider: str) -> Dict[str, Any]:
        return self.post(f"/api/providers/{urllib.parse.quote(provider)}/stop", {}, timeout=120.0)

    def provider(self, provider: str) -> Dict[str, Any]:
        """Deep probe of a single provider (its own status + capabilities)."""
        return self.get(f"/api/providers/{urllib.parse.quote(provider)}", timeout=60.0)

    def discover(self, deep: bool = True) -> Dict[str, Any]:
        return self.post("/api/discovery/refresh", {"deep": bool(deep)}, timeout=300.0)

    def hardware(self) -> Dict[str, Any]:
        return self.get("/api/hardware")

    def resources(self) -> Dict[str, Any]:
        """Live memory/GPU/process numbers, or ``{}`` when unavailable."""
        try:
            return self.get("/api/resources").get("resources") or {}
        except (EngineRequestError, EngineUnavailable):
            return {}

    def diagnostics(self) -> Dict[str, Any]:
        return self.get("/api/diagnostics")

    def run_diagnostics(self) -> Dict[str, Any]:
        return self.post("/api/diagnostics/run", {}, timeout=300.0)

    def settings(self) -> Dict[str, Any]:
        return self.get("/api/settings")

    def update_settings(self, values: Dict[str, Any]) -> Dict[str, Any]:
        return self.post("/api/settings", values)

    def cloud_consent(self, allowed: bool) -> Dict[str, Any]:
        return self.post("/api/cloud/consent", {"allowed": bool(allowed)})

    def chat(self, message: str, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"message": message}
        if conversation_id:
            body["conversation_id"] = conversation_id
        return self.post("/api/chat", body, timeout=600.0)

    def chat_stream(self, message: str, conversation_id: Optional[str] = None) -> Iterator[Dict[str, Any]]:
        query: Dict[str, Any] = {"message": message}
        if conversation_id:
            query["conversation_id"] = conversation_id
        return self.stream("/api/chat/stream", query)

    def conversations(self, limit: int = 50) -> Dict[str, Any]:
        return self.get("/api/conversations", {"limit": limit})

    def conversation(self, conversation_id: str, limit: int = 200) -> Dict[str, Any]:
        return self.get(f"/api/conversations/{urllib.parse.quote(conversation_id)}", {"limit": limit})

    def memory(self, query: str = "", limit: int = 50) -> Dict[str, Any]:
        return self.get("/api/memory", {"limit": limit, "query": query or None})

    def remember(self, content: str, tags: Optional[List[str]] = None) -> Dict[str, Any]:
        return self.post("/api/memory", {"content": content, "tags": tags or []})

    def forget(self, memory_id: str) -> Dict[str, Any]:
        return self.delete(f"/api/memory/{urllib.parse.quote(memory_id)}")

    def events(self, limit: int = 100) -> Dict[str, Any]:
        return self.get("/api/events", {"limit": limit})

    def notifications(self, limit: int = 50) -> Dict[str, Any]:
        return self.get("/api/notifications", {"limit": limit})

    def audit(self, limit: int = 100) -> Dict[str, Any]:
        return self.get("/api/audit", {"limit": limit})

    def approvals(self) -> Dict[str, Any]:
        return self.get("/api/approvals")

    def approve(self, approval_id: str, approve: bool = True) -> Dict[str, Any]:
        action = "approve" if approve else "deny"
        return self.post(f"/api/approvals/{urllib.parse.quote(approval_id)}/{action}", {})

    def tools(self) -> Dict[str, Any]:
        return self.get("/api/tools")

    def processes(self) -> Dict[str, Any]:
        return self.get("/api/processes")

    # downloads --------------------------------------------------------- #
    def download_recommendations(self) -> Dict[str, Any]:
        return self.get("/api/download/recommendations")

    def download_plan(self, model_id: str) -> Dict[str, Any]:
        return self.post("/api/download/plan", {"model_id": model_id})

    def start_download(self, model_id: str, consent: bool = False, strategy: Optional[str] = None) -> Dict[str, Any]:
        return self.post(
            "/api/download",
            {"model_id": model_id, "consent": bool(consent), "strategy": strategy},
            timeout=120.0,
        )

    def downloads(self) -> Dict[str, Any]:
        return self.get("/api/downloads")

    def download_status(self, download_id: str) -> Dict[str, Any]:
        return self.get(f"/api/download/{urllib.parse.quote(download_id)}")

    def cancel_download(self, download_id: str) -> Dict[str, Any]:
        return self.post(f"/api/download/{urllib.parse.quote(download_id)}/cancel", {})

    def retry_download(self, download_id: str) -> Dict[str, Any]:
        return self.post(f"/api/download/{urllib.parse.quote(download_id)}/retry", {})

    def cleanup_download(self, download_id: str) -> Dict[str, Any]:
        return self.delete(f"/api/download/{urllib.parse.quote(download_id)}")

    # lifecycle --------------------------------------------------------- #
    def shutdown_engine(self) -> Dict[str, Any]:
        return self.post("/api/engine/shutdown", {}, timeout=10.0)

    def restart_ai(self) -> Dict[str, Any]:
        return self.post("/api/engine/restart-ai", {}, timeout=600.0)


def _decode(raw: bytes) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"raw": raw.decode("utf-8", errors="replace")}


def connect(paths: Any = None, autostart: bool = False, timeout: float = 30.0) -> EngineClient:
    """Module-level shortcut used by the CLI and the desktop bootstrap."""
    return EngineClient.connect(paths=paths, autostart=autostart, timeout=timeout)


def endpoint_file_hint(paths: Any = None) -> str:
    """Where the endpoint lives — useful in error messages."""
    from .paths import loki_paths

    return str((paths or loki_paths()).endpoint_file)


__all__ = [
    "EngineClient",
    "Response",
    "EngineUnavailable",
    "EngineRequestError",
    "connect",
    "endpoint_file_hint",
]
