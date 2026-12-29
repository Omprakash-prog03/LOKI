"""Desktop application controller (no Qt imports).

The controller is the whole brain of the desktop app:

* owns the :class:`~loki.client.EngineClient`,
* polls engine status / boot progress and pushes snapshots to listeners,
* runs chat streaming off the UI thread,
* exposes the tray and window actions,
* persists window geometry and desktop preferences.

Widgets only *render* what the controller publishes and *call* its actions, so
all of this is testable without a display server.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..client import EngineClient, EngineRequestError, EngineUnavailable
from ..config import Config, get_config
from ..logging_setup import get_logger
from ..paths import LokiPaths, loki_paths
from ..utils import atomic_write, read_json_file, utc_now_iso
from .state import BootSnapshot, ChatLine, StatusSnapshot, describe_error

log = get_logger("desktop")

Listener = Callable[[str, Any], None]


class ChatStream:
    """One streaming chat turn, executed on a worker thread."""

    def __init__(
        self,
        client: EngineClient,
        message: str,
        conversation_id: Optional[str] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        on_done: Optional[Callable[[ChatLine], None]] = None,
        on_error: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.message = message
        self.conversation_id = conversation_id
        self.text = ""
        self.error = ""
        self.hint = ""
        self.done = threading.Event()
        self._on_delta = on_delta
        self._on_done = on_done
        self._on_error = on_error
        self._client = client
        self._cancel = threading.Event()
        self._thread = threading.Thread(target=self._run, name="loki-chat", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ #
    def _run(self) -> None:
        try:
            for event in self._client.chat_stream(self.message, self.conversation_id):
                if self._cancel.is_set():
                    break
                kind = event.get("type")
                if kind == "conversation":
                    self.conversation_id = event.get("conversation_id") or self.conversation_id
                elif kind == "delta":
                    chunk = str(event.get("text") or "")
                    if chunk:
                        self.text += chunk
                        if self._on_delta:
                            self._on_delta(chunk)
                elif kind == "done":
                    message = event.get("message") if isinstance(event.get("message"), dict) else {}
                    metadata = message.get("metadata") or {}
                    if event.get("reply") and not self.text:
                        self.text = str(event["reply"])
                    if not self.text and message.get("content"):
                        self.text = str(message["content"])
                    cid = event.get("conversation_id") or message.get("conversation_id")
                    if cid:
                        self.conversation_id = str(cid)
                    if event.get("degraded") or metadata.get("degraded"):
                        self.hint = str(
                            metadata.get("error")
                            or metadata.get("reason")
                            or event.get("error")
                            or event.get("reason")
                            or "degraded"
                        )
                elif kind == "error":
                    self.error = str(event.get("error") or "chat failed")
        except EngineUnavailable as exc:
            self.error, self.hint = exc.message, exc.hint
        except EngineRequestError as exc:
            payload = exc.payload or {}
            self.error = str(payload.get("error") or exc.message)
            self.hint = str(payload.get("hint") or "")
        except Exception as exc:  # noqa: BLE001 - never crash the UI thread pool
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.done.set()
            line = ChatLine(
                role="assistant",
                text=self.text,
                at=utc_now_iso(),
                conversation_id=self.conversation_id or "",
                error=bool(self.error),
                degraded=bool(self.hint),
            )
            if self.error:
                if self._on_error:
                    self._on_error(self.error, self.hint)
            elif self._on_done:
                self._on_done(line)

    # ------------------------------------------------------------------ #
    def cancel(self) -> None:
        self._cancel.set()

    def wait(self, timeout: float = 60.0) -> "ChatStream":
        self.done.wait(timeout)
        return self


@dataclass
class WindowState:
    width: int = 1280
    height: int = 820
    x: Optional[int] = None
    y: Optional[int] = None
    maximized: bool = False
    minimize_to_tray: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "x": self.x,
            "y": self.y,
            "maximized": self.maximized,
            "minimize_to_tray": self.minimize_to_tray,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WindowState":
        def _int(value: Any, default: Optional[int]) -> Optional[int]:
            try:
                return int(value) if value is not None else default
            except (TypeError, ValueError):
                return default

        return cls(
            width=max(880, _int(data.get("width"), 1280) or 1280),
            height=max(560, _int(data.get("height"), 820) or 820),
            x=_int(data.get("x"), None),
            y=_int(data.get("y"), None),
            maximized=bool(data.get("maximized")),
            minimize_to_tray=bool(data.get("minimize_to_tray", True)),
        )


class DesktopController:
    """Connects the desktop UI to a running (or newly started) engine."""

    def __init__(
        self,
        paths: Optional[LokiPaths] = None,
        config: Optional[Config] = None,
        client: Optional[EngineClient] = None,
        autostart: bool = True,
        poll_interval: float = 2.5,
        client_factory: Optional[Callable[[], EngineClient]] = None,
    ) -> None:
        self.paths = paths or loki_paths()
        self.config = config or get_config(self.paths)
        self.autostart = autostart
        self.poll_interval = float(poll_interval)
        self._client = client
        self._client_factory = client_factory or (lambda: EngineClient.connect(self.paths, autostart=self.autostart))
        self.snapshot = StatusSnapshot()
        self._listeners: List[Listener] = []
        self._lock = threading.RLock()
        self._poller: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._last_status_at = 0.0
        self.chat_lines: List[ChatLine] = []
        self.window = self._load_window_state()
        self._download_poll: Dict[str, threading.Thread] = {}

    # ------------------------------------------------------------------ #
    # listeners
    # ------------------------------------------------------------------ #
    def add_listener(self, listener: Listener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def remove_listener(self, listener: Listener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _emit(self, event: str, payload: Any = None) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(event, payload)
            except Exception:  # pragma: no cover - a broken view must not break others
                log.exception("Desktop listener failed for %s", event)

    # ------------------------------------------------------------------ #
    # connection
    # ------------------------------------------------------------------ #
    @property
    def client(self) -> Optional[EngineClient]:
        return self._client

    def connect(self, autostart: Optional[bool] = None) -> StatusSnapshot:
        """Attach to the engine, starting one if configured to."""
        want_start = self.autostart if autostart is None else autostart
        try:
            if self._client is None:
                self._client = (
                    EngineClient.connect(self.paths, autostart=want_start)
                    if want_start
                    else EngineClient.from_registry(self.paths)
                )
            else:
                self._client.engine_info()
            self.snapshot.connected = True
            self.snapshot.error = ""
            self.snapshot.hint = ""
        except EngineUnavailable as exc:
            self._client = None
            self.snapshot.connected = False
            self.snapshot.error = exc.message
            self.snapshot.hint = exc.hint
        self._emit("connection", self.snapshot)
        return self.snapshot

    def ensure_engine(self, wait_for_initialization: bool = False, timeout: float = 120.0) -> StatusSnapshot:
        """Start the engine if needed and optionally wait for initialization."""
        self.connect(autostart=True)
        if wait_for_initialization and self._client is not None:
            self.wait_until_ready(timeout=timeout)
        return self.snapshot

    # ------------------------------------------------------------------ #
    # status / boot
    # ------------------------------------------------------------------ #
    def refresh(self) -> StatusSnapshot:
        snapshot = StatusSnapshot()
        if self._client is None:
            try:
                self._client = EngineClient.from_registry(self.paths)
            except EngineUnavailable as exc:
                snapshot.error, snapshot.hint = exc.message, exc.hint
                self.snapshot = snapshot
                self._emit("status", snapshot)
                return snapshot
        try:
            snapshot.engine = self._client.engine_info()
            snapshot.boot = BootSnapshot.from_payload(self._client.boot())
            snapshot.status = self._client.status()
            snapshot.connected = True
        except EngineUnavailable as exc:
            snapshot.connected = False
            snapshot.error, snapshot.hint = exc.message, exc.hint
            self._client = None
        except EngineRequestError as exc:
            snapshot.connected = True
            snapshot.error, snapshot.hint = exc.message, str((exc.payload or {}).get("hint") or "")
        self._last_status_at = time.time()
        self.snapshot = snapshot
        self._emit("status", snapshot)
        return snapshot

    def boot_progress(self) -> BootSnapshot:
        if self._client is None:
            return BootSnapshot(phase="offline")
        try:
            return BootSnapshot.from_payload(self._client.boot())
        except (EngineUnavailable, EngineRequestError):
            return BootSnapshot(phase="offline")

    def wait_until_ready(self, timeout: float = 120.0, interval: float = 0.25) -> BootSnapshot:
        deadline = time.monotonic() + max(1.0, timeout)
        boot = self.boot_progress()
        while time.monotonic() < deadline:
            boot = self.boot_progress()
            self._emit("boot", boot)
            if boot.ready:
                return boot
            if boot.phase == "offline":
                return boot
            time.sleep(interval)
        return boot

    # ------------------------------------------------------------------ #
    # polling
    # ------------------------------------------------------------------ #
    def start_polling(self, interval: Optional[float] = None) -> None:
        if self._poller is not None and self._poller.is_alive():
            return
        if interval:
            self.poll_interval = float(interval)
        self._stop.clear()

        def loop() -> None:
            while not self._stop.wait(self.poll_interval):
                try:
                    self.refresh()
                except Exception:  # pragma: no cover - polling is best effort
                    log.debug("status poll failed", exc_info=True)

        self._poller = threading.Thread(target=loop, name="loki-desktop-poll", daemon=True)
        self._poller.start()

    def stop_polling(self) -> None:
        self._stop.set()
        if self._poller is not None:
            self._poller.join(timeout=3)
            self._poller = None

    # ------------------------------------------------------------------ #
    # chat
    # ------------------------------------------------------------------ #
    def send_message(
        self,
        message: str,
        conversation_id: Optional[str] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        on_done: Optional[Callable[[ChatLine], None]] = None,
        on_error: Optional[Callable[[str, str], None]] = None,
    ) -> ChatStream:
        if self._client is None:
            self.connect(autostart=self.autostart)
        if self._client is None:
            raise EngineUnavailable(
                self.snapshot.error or "The LOKI engine is not running",
                hint=self.snapshot.hint,
            )
        self.chat_lines.append(ChatLine(role="user", text=message, at=utc_now_iso()))
        self._emit("chat.user", self.chat_lines[-1])
        stream = ChatStream(
            self._client,
            message,
            conversation_id=conversation_id,
            on_delta=on_delta,
            on_done=lambda line: self._finish_chat(line, on_done),
            on_error=on_error,
        )
        return stream

    def _finish_chat(self, line: ChatLine, on_done: Optional[Callable[[ChatLine], None]]) -> None:
        self.chat_lines.append(line)
        self._emit("chat.reply", line)
        if on_done:
            on_done(line)

    # ------------------------------------------------------------------ #
    # actions (shared by the window, the tray and the tests)
    # ------------------------------------------------------------------ #
    def restart_ai(self, wait: bool = False) -> Dict[str, Any]:
        if self._client is None:
            self.connect(autostart=True)
        if self._client is None:
            return {"ok": False, "error": self.snapshot.error or "engine unavailable"}
        try:
            result = self._client.restart_ai()
        except EngineUnavailable as exc:
            return {"ok": False, "error": exc.message, "hint": exc.hint}
        except EngineRequestError as exc:
            return {"ok": False, "error": exc.message}
        result = dict(result or {})
        self._emit("ai.restarted", result)
        if wait:
            self.wait_until_ready()
            self.refresh()
        return result

    def restart_engine(self, timeout: float = 90.0) -> Dict[str, Any]:
        from ..daemon import restart_engine

        try:
            endpoint = restart_engine(self.paths, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - reported to the UI
            self._emit("engine.error", {"error": str(exc)})
            return {"ok": False, "error": str(exc)}
        self._client = EngineClient(endpoint)
        self.connect(autostart=False)
        result = {"ok": True, "endpoint": endpoint.to_dict(include_token=False)}
        self._emit("engine.restarted", result)
        return result

    def stop_engine(self) -> Dict[str, Any]:
        from ..daemon import stop_engine

        result = stop_engine(self.paths)
        self._client = None
        self.snapshot = StatusSnapshot()
        self._emit("engine.stopped", result)
        return result

    def select_model(self, key: str) -> Dict[str, Any]:
        if self._client is None:
            raise EngineUnavailable("The LOKI engine is not running")
        try:
            result = self._client.select_model(key)
        except EngineRequestError as exc:
            return {"ok": False, "error": exc.message, "hint": str((exc.payload or {}).get("hint") or "")}
        self._emit("model.selected", result)
        return result

    def run_diagnostics(self) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            result = self._client.run_diagnostics()
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}
        self._emit("diagnostics", result)
        return result

    def diagnostics(self) -> Dict[str, Any]:
        if self._client is None:
            return {"report": None, "status": "OFFLINE"}
        try:
            return self._client.diagnostics()
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"report": None, "status": "OFFLINE", "error": getattr(exc, "message", str(exc))}

    def discover(self, deep: bool = True) -> Dict[str, Any]:
        if self._client is None:
            raise EngineUnavailable("The LOKI engine is not running")
        result = self._client.discover(deep=deep)
        self._emit("discovery", result)
        return result

    def providers(self) -> List[Dict[str, Any]]:
        if self._client is None:
            return []
        try:
            return list(self._client.providers().get("providers") or [])
        except (EngineUnavailable, EngineRequestError):
            return []

    def probe_provider(self, provider: str) -> Dict[str, Any]:
        """Ask the engine to probe one provider again, then refresh the snapshot."""
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            result = self._client.provider(provider)
        except EngineUnavailable as exc:
            return {"ok": False, "error": exc.message}
        except EngineRequestError as exc:
            return {"ok": False, "error": exc.message}
        self._emit("provider.probed", {"provider": provider, "result": result})
        self.refresh()
        return {"ok": True, "provider": provider, "result": result}

    def set_provider_enabled(self, provider: str, enabled: bool) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            return self._client.set_provider_enabled(provider, enabled)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}

    def memory(self, query: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        if self._client is None:
            return []
        try:
            return list(self._client.memory(query, limit).get("items") or [])
        except (EngineUnavailable, EngineRequestError):
            return []

    def remember(self, content: str) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            return self._client.remember(content)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}

    def forget(self, memory_id: str) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            return self._client.forget(memory_id)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}

    def activity(self) -> Dict[str, Any]:
        if self._client is None:
            return {"events": [], "notifications": [], "audit": [], "processes": []}
        events = notifications = audit = processes = None
        try:
            events = self._client.events(120).get("events")
            notifications = self._client.notifications(50).get("items")
            audit = self._client.audit(80).get("entries")
            processes = self._client.processes().get("processes")
        except (EngineUnavailable, EngineRequestError):
            pass
        return {
            "events": events or [],
            "notifications": notifications or [],
            "audit": audit or [],
            "processes": processes or [],
        }

    def approvals(self) -> List[Dict[str, Any]]:
        if self._client is None:
            return []
        try:
            return list(self._client.approvals().get("pending") or [])
        except (EngineUnavailable, EngineRequestError):
            return []

    def resolve_approval(self, approval_id: str, approve: bool) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            return self._client.approve(approval_id, approve)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}

    def settings(self) -> Dict[str, Any]:
        if self._client is None:
            return {}
        try:
            return self._client.settings()
        except (EngineUnavailable, EngineRequestError):
            return {}

    def update_settings(self, values: Dict[str, Any]) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            result = self._client.update_settings(values)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}
        self._emit("settings", result)
        return result

    def set_cloud_consent(self, allowed: bool) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            result = self._client.cloud_consent(allowed)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}
        self._emit("cloud", result)
        return result

    # downloads --------------------------------------------------------- #
    def download_recommendations(self) -> Dict[str, Any]:
        if self._client is None:
            return {"recommendations": [], "too_large": [], "downloads_enabled": False}
        try:
            return self._client.download_recommendations()
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"recommendations": [], "error": getattr(exc, "message", str(exc))}

    def download_plan(self, model_id: str) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            return self._client.download_plan(model_id)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}

    def start_download(self, model_id: str, consent: bool, on_progress: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
        # Consent is enforced here *and* in the engine: a model is never fetched
        # because a UI bug or a stray signal asked for it.
        if not consent:
            return {
                "ok": False,
                "error": "Downloading a model requires explicit confirmation.",
            }
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            result = self._client.start_download(model_id, consent=consent)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}
        job = (result or {}).get("download") or {}
        job_id = job.get("id")
        if job_id and on_progress:
            self._watch_download(job_id, on_progress)
        self._emit("download.started", result)
        return result

    def _watch_download(self, job_id: str, on_progress: Callable[[Dict[str, Any]], None]) -> None:
        if job_id in self._download_poll:
            return

        def loop() -> None:
            while True:
                try:
                    payload = self._client.download_status(job_id).get("download", {}) if self._client else {}
                except (EngineUnavailable, EngineRequestError):
                    return
                on_progress(payload)
                self._emit("download.progress", payload)
                if payload.get("status") in {"completed", "failed", "cancelled"}:
                    self._download_poll.pop(job_id, None)
                    self._emit("download.finished", payload)
                    return
                time.sleep(0.4)

        thread = threading.Thread(target=loop, name=f"loki-dl-watch-{job_id}", daemon=True)
        self._download_poll[job_id] = thread
        thread.start()

    def cancel_download(self, job_id: str) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            return self._client.cancel_download(job_id)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}

    def cleanup_download(self, job_id: str) -> Dict[str, Any]:
        if self._client is None:
            return {"ok": False, "error": "engine unavailable"}
        try:
            return self._client.cleanup_download(job_id)
        except (EngineUnavailable, EngineRequestError) as exc:
            return {"ok": False, "error": getattr(exc, "message", str(exc))}

    # ------------------------------------------------------------------ #
    # tray / window policy
    # ------------------------------------------------------------------ #
    TRAY_ACTIONS = ("open", "status", "restart_ai", "diagnostics", "exit")

    def tray_actions(self) -> List[Dict[str, str]]:
        return [
            {"id": "open", "label": "Open LOKI"},
            {"id": "status", "label": "Status"},
            {"id": "restart_ai", "label": "Restart AI"},
            {"id": "diagnostics", "label": "Diagnostics"},
            {"id": "exit", "label": "Exit"},
        ]

    def tray_action(self, action: str) -> Dict[str, Any]:
        """Execute a tray action; the Qt layer shows windows, the rest is here."""
        if action == "restart_ai":
            return self.restart_ai()
        if action == "diagnostics":
            result = self.diagnostics()
            report = result.get("report") or {}
            return {
                "ok": True,
                "action": action,
                "system_status": report.get("system_status"),
                "report": report,
            }
        if action in {"open", "status"}:
            self.refresh()
            return {"ok": True, "action": action, "snapshot": self.snapshot.to_dict()}
        if action == "exit":
            return {"ok": True, "action": "exit", "quit": True}
        return {"ok": False, "error": f"unknown tray action '{action}'"}

    def close_behaviour(self) -> str:
        """``tray`` when the window should hide, ``quit`` when it should exit."""
        return "tray" if bool(self.window.minimize_to_tray) else "quit"

    def request_close(self) -> str:
        behaviour = self.close_behaviour()
        self._emit("window.close", {"behaviour": behaviour})
        return behaviour

    def set_minimize_to_tray(self, enabled: bool) -> None:
        self.window.minimize_to_tray = bool(enabled)
        try:
            self.config.set("desktop.minimize_to_tray", bool(enabled))
        except Exception:  # pragma: no cover
            pass
        self.save_window_state()

    # ------------------------------------------------------------------ #
    # geometry persistence
    # ------------------------------------------------------------------ #
    def _load_window_state(self) -> WindowState:
        data = read_json_file(self.paths.desktop_state_file, default=None)
        state = WindowState.from_dict(data) if isinstance(data, dict) else WindowState()
        try:
            state.minimize_to_tray = bool(
                self.config.get("desktop.minimize_to_tray", state.minimize_to_tray)
            )
            window_cfg = self.config.get("desktop.window", {}) or {}
            if window_cfg.get("width"):
                state.width = int(window_cfg["width"])
            if window_cfg.get("height"):
                state.height = int(window_cfg["height"])
            if window_cfg.get("x") is not None:
                state.x = int(window_cfg["x"])
            if window_cfg.get("y") is not None:
                state.y = int(window_cfg["y"])
            state.maximized = bool(window_cfg.get("maximized", state.maximized))
        except Exception:  # pragma: no cover - corrupt config must not block startup
            pass
        return state

    def save_window_state(
        self,
        width: Optional[int] = None,
        height: Optional[int] = None,
        x: Optional[int] = None,
        y: Optional[int] = None,
        maximized: Optional[bool] = None,
    ) -> WindowState:
        state = self.window
        if width is not None:
            state.width = int(width)
        if height is not None:
            state.height = int(height)
        if x is not None:
            state.x = int(x)
        if y is not None:
            state.y = int(y)
        if maximized is not None:
            state.maximized = bool(maximized)
        atomic_write(
            self.paths.desktop_state_file,
            json.dumps(state.to_dict(), indent=2),
            mode=0o600,
        )
        try:
            self.config.set("desktop.window", {
                "width": state.width,
                "height": state.height,
                "x": state.x,
                "y": state.y,
                "maximized": state.maximized,
            }, save=False)
            self.config.save()
        except Exception:  # pragma: no cover
            pass
        return state

    # ------------------------------------------------------------------ #
    def shutdown(self) -> None:
        self.stop_polling()
        self.save_window_state()
        self._emit("shutdown", {})


__all__ = ["DesktopController", "ChatStream", "WindowState"]
