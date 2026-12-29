"""The LOKI engine process.

The engine owns everything expensive and stateful: providers, discovery, the
active model, supervised runtimes, the database, memory, tools, REA and the
diagnostics engine.  Interfaces (the desktop application, the CLI, the optional
browser UI) are *clients* that attach to it over a loopback HTTP API protected
by a per-run bearer token.

Lifecycle guarantees implemented here:

* **One engine per data directory.**  :class:`loki.instance.InstanceLock` is an
  exclusive, PID- and start-time-stamped lock file, so a second `loki start`
  attaches to the running engine instead of spawning a duplicate.
* **Crash-safe publication.**  The endpoint file is written atomically and only
  after the HTTP server is actually listening; a stale file never points at a
  dead port (clients verify with ``/api/engine``).
* **Graceful shutdown.**  SIGTERM/SIGINT run the same orderly teardown as
  ``POST /api/engine/shutdown``: stop serving, close WebSockets, unload the
  model, stop supervised runtimes, close the database, release the lock and
  delete the endpoint file.
* **Recovery.**  The engine keeps serving when a provider or model fails; the
  runtime manager owns retries and reports real errors to clients.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Config, get_config
from .instance import (
    DEFAULT_PORT,
    EngineAlreadyRunning,
    EngineEndpoint,
    EngineRegistry,
    InstanceLock,
    new_token,
    pid_alive,
    wait_for_endpoint,
)
from .logging_setup import configure_logging, get_logger
from .paths import LokiPaths, loki_paths
from .utils import human_duration, monotonic, utc_now_iso
from .version import __version__

log = get_logger("daemon")

DEFAULT_START_TIMEOUT = 60.0


class EngineError(RuntimeError):
    """Engine-level failure with an actionable message."""

    def __init__(self, message: str, hint: str = "", code: int = 1) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code


@dataclass
class EngineStatus:
    running: bool
    endpoint: Optional[EngineEndpoint] = None
    payload: Optional[Dict[str, Any]] = None
    pid: Optional[int] = None
    hint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "running": self.running,
            "pid": self.pid,
            "hint": self.hint,
            "endpoint": self.endpoint.to_dict(include_token=False) if self.endpoint else None,
        }
        if self.payload:
            data["engine"] = self.payload
        return data


# --------------------------------------------------------------------------- #
# in-process daemon (used by tests, `loki engine`, and the desktop bootstrap)
# --------------------------------------------------------------------------- #
class EngineDaemon:
    """Hosts one :class:`~loki.core.app.LokiApplication` as a service."""

    def __init__(
        self,
        paths: Optional[LokiPaths] = None,
        config: Optional[Config] = None,
        host: str = "127.0.0.1",
        port: int = 0,
        token: Optional[str] = None,
        log_level: str = "INFO",
        mode: str = "engine",
        initialize: bool = True,
        serve_web_ui: bool = True,
        exit_process_on_shutdown: bool = True,
    ) -> None:
        self.paths = paths or loki_paths()
        self.config = config or get_config(self.paths)
        self.host = host or "127.0.0.1"
        self.requested_port = int(port)
        self.token = token or new_token()
        self.log_level = log_level
        self.mode = mode
        self.initialize_engine = initialize
        self.serve_web_ui = serve_web_ui
        # A detached engine exits its process after shutdown; an embedded or
        # test-hosted daemon must stay alive.
        self.exit_process_on_shutdown = exit_process_on_shutdown

        self.lock = InstanceLock(self.paths)
        self.registry = EngineRegistry(self.paths)
        self.app: Any = None
        self.endpoint: Optional[EngineEndpoint] = None
        self._stopping = threading.Event()
        self._init_thread: Optional[threading.Thread] = None
        self._init_result: Optional[Dict[str, Any]] = None
        self._init_error: Optional[str] = None
        self._started_monotonic = 0.0

    # ------------------------------------------------------------------ #
    @property
    def url(self) -> str:
        return self.endpoint.url if self.endpoint else ""

    @property
    def initialized(self) -> bool:
        return self._init_result is not None

    def start(self, initialize_now: bool = True, timeout: float = DEFAULT_START_TIMEOUT) -> Dict[str, Any]:
        """Become the engine: lock, serve, publish, then initialise."""
        started = monotonic()
        try:
            self.lock.acquire(self.token, extra={"port": self.requested_port, "mode": self.mode})
        except EngineAlreadyRunning as exc:
            endpoint = exc.endpoint or self.registry.live_endpoint()
            raise EngineError(
                str(exc),
                hint=(
                    f"LOKI is already running at {endpoint.url}. Use `loki status` or "
                    "`loki restart` instead of starting a second engine."
                    if endpoint
                    else "Use `loki restart` to replace the running engine."
                ),
                code=3,
            ) from exc

        from .core.app import LokiApplication
        from .web.api import LokiAPI
        from .web.server import WebServer

        configure_logging(self.paths, self.log_level)
        self._started_monotonic = time.monotonic()
        app = LokiApplication(
            paths=self.paths,
            config=self.config,
            host=self.host,
            port=self.requested_port,
            api_token=self.token,
        )
        app.enable_interface = bool(self.serve_web_ui)
        app.exit_process_on_shutdown = self.exit_process_on_shutdown
        app.mode = self.mode
        self.app = app

        if not self.serve_web_ui:
            # Headless engine: still expose the API (clients need it).
            app.enable_interface = True

        app.api = LokiAPI(app)
        server = WebServer(
            app,
            host=self.host,
            port=self.requested_port,
            api_token=self.token,
            allowed_origins=app.allowed_origins,
        )
        if not server.start():
            self.lock.release()
            raise EngineError(
                "Could not bind the LOKI interface",
                hint=f"Another program is using port {self.requested_port}. Try `loki start --port 0`.",
            )
        app.server = server
        app.host, app.port = server.host, server.port

        self.endpoint = EngineEndpoint(
            host=server.host if server.host not in {"0.0.0.0", "::"} else "127.0.0.1",
            port=server.port,
            token=self.token,
            pid=os.getpid(),
            version=__version__,
            mode=self.mode,
            home=str(self.paths.root),
        )
        self.registry.publish(self.endpoint)
        self._install_signal_handlers()
        log.info(
            "Engine ready on %s (pid %s, %.0f ms)",
            self.url,
            os.getpid(),
            (monotonic() - started) * 1000,
        )

        if initialize_now and self.initialize_engine:
            self.initialize_in_background()
        return self.status()

    # ------------------------------------------------------------------ #
    def initialize_in_background(self) -> None:
        if self._init_thread is not None and self._init_thread.is_alive():
            return

        def run() -> None:
            try:
                assert self.app is not None
                self._init_result = self.app.initialize(
                    first_run=None, deep=None, live_inference=True
                )
                log.info(
                    "Engine initialization finished: %s",
                    (self._init_result or {}).get("system_status"),
                )
            except Exception as exc:  # noqa: BLE001 - the engine must stay up
                self._init_error = f"{type(exc).__name__}: {exc}"
                log.exception("Engine initialization failed")
            finally:
                if self.app is not None:
                    try:
                        self.app.start_services()
                    except Exception:  # pragma: no cover - services are defensive
                        log.exception("Service startup failed")

        self._init_thread = threading.Thread(target=run, name="loki-init", daemon=True)
        self._init_thread.start()

    # ------------------------------------------------------------------ #
    def status(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": True,
            "pid": os.getpid(),
            "version": __version__,
            "started_at": self.endpoint.started_at if self.endpoint else None,
            "uptime_s": round(time.monotonic() - self._started_monotonic, 1),
            "host": self.endpoint.host if self.endpoint else self.host,
            "port": self.endpoint.port if self.endpoint else self.requested_port,
            "mode": self.mode,
            "home": str(self.paths.root),
            "initialized": self.initialized,
            "initializing": bool(self._init_thread and self._init_thread.is_alive()),
            "initialization_error": self._init_error,
            "system_status": (self._init_result or {}).get("system_status"),
            "model_ready": bool((self._init_result or {}).get("model_ready")),
            "token_required": True,
        }
        if self.app is not None:
            try:
                payload["model"] = (self.app.runtime.active.key if getattr(self.app, "runtime", None) and self.app.runtime.active else None)
            except Exception:  # pragma: no cover
                payload["model"] = None
        return payload

    # ------------------------------------------------------------------ #
    def run_forever(self, initialize_now: bool = True) -> int:
        """Block until stopped (used by ``python -m loki engine``)."""
        if self.app is None:
            self.start(initialize_now=initialize_now)
        log.info("LOKI engine running (ctrl-c to stop)")
        try:
            while not self._stopping.wait(0.5):
                pass
        except KeyboardInterrupt:  # pragma: no cover - interactive
            pass
        finally:
            self.stop()
        return 0

    def request_stop(self) -> None:
        self._stopping.set()

    def stop(self, timeout: float = 15.0) -> Dict[str, Any]:
        report: Dict[str, Any] = {"at": utc_now_iso(), "pid": os.getpid()}
        if self.app is not None:
            try:
                report["app"] = self.app.shutdown()
            except Exception as exc:  # pragma: no cover - teardown is defensive
                report["app"] = {"error": str(exc)}
        self._stopping.set()
        if self._init_thread is not None:
            self._init_thread.join(timeout=timeout)
        self.registry.clear(pid=os.getpid())
        self.lock.release()
        self.endpoint = None
        log.info("Engine stopped")
        return report

    # ------------------------------------------------------------------ #
    def _install_signal_handlers(self) -> None:
        def handler(signum: int, frame: Any) -> None:  # pragma: no cover - signals
            log.info("Engine received signal %s; stopping", signum)
            self.request_stop()

        for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):  # not the main thread / unsupported
                pass


# --------------------------------------------------------------------------- #
# discovery helpers used by clients
# --------------------------------------------------------------------------- #
def engine_status(paths: Optional[LokiPaths] = None) -> EngineStatus:
    """Report whether an engine is running for this home directory."""
    registry = EngineRegistry(paths)
    endpoint = registry.read()
    if endpoint is None:
        return EngineStatus(running=False, hint="No engine has been started for this LOKI home")
    payload = registry.probe(endpoint)
    if payload is None:
        alive = pid_alive(endpoint.pid)
        return EngineStatus(
            running=False,
            endpoint=endpoint,
            pid=endpoint.pid,
            hint=(
                "The recorded engine process exists but is not answering; run `loki restart`"
                if alive
                else "The engine is not running (stale endpoint file); run `loki start`"
            ),
        )
    return EngineStatus(running=True, endpoint=endpoint, payload=payload, pid=endpoint.pid)


def _detached_popen(command: List[str], log_path: Path, env: Dict[str, str]) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log_path, "ab", buffering=0)
    kwargs: Dict[str, Any] = {
        "stdout": handle,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
        "env": env,
        "cwd": str(Path.cwd()),
    }
    if os.name == "nt":  # pragma: no cover - windows only
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(command, **kwargs)

    def _reap() -> None:
        # The engine is detached and outlives us; reaping it here keeps the
        # parent free of zombies if it stays alive longer than the engine.
        try:
            process.wait()
        except Exception:  # pragma: no cover - best effort
            pass

    threading.Thread(target=_reap, name="loki-engine-reaper", daemon=True).start()
    return process


def engine_command(port: int = 0, host: str = "127.0.0.1", token: Optional[str] = None) -> List[str]:
    """The argv used to launch a detached engine (also used by the installer)."""
    command = [
        sys.executable,
        "-m",
        "loki",
        "engine",
        "--host",
        host,
        "--port",
        str(int(port)),
    ]
    if token:
        command += ["--token", token]
    return command


def start_engine(
    paths: Optional[LokiPaths] = None,
    port: int = 0,
    host: str = "127.0.0.1",
    timeout: float = DEFAULT_START_TIMEOUT,
    wait: bool = True,
) -> EngineEndpoint:
    """Start the engine as a detached background process (idempotent)."""
    paths = paths or loki_paths()
    registry = EngineRegistry(paths)
    existing = registry.live_endpoint()
    if existing is not None:
        log.debug("Engine already running on %s", existing.url)
        return existing

    previous = registry.read()
    token = new_token()
    env = dict(os.environ)
    env["LOKI_HOME"] = str(paths.root)
    env.setdefault("LOKI_LOG_LEVEL", env.get("LOKI_LOG_LEVEL", "INFO"))
    # Pass the token through the environment so it never appears in the process
    # list (`ps`/Task Manager show command lines; environment is per-process).
    env["LOKI_ENGINE_TOKEN"] = token
    command = [
        sys.executable,
        "-m",
        "loki",
        "engine",
        "--host",
        host,
        "--port",
        str(int(port)),
    ]
    process = _detached_popen(command, paths.engine_log_file, env)
    if not wait:
        return EngineEndpoint(host=host, port=int(port), token=token, pid=process.pid, version=__version__)

    endpoint = wait_for_endpoint(paths, timeout=timeout, must_change_from=previous)
    if endpoint is None:
        tail = _tail_log(paths.engine_log_file)
        raise EngineError(
            "The LOKI engine did not start in time",
            hint=(
                "Check the engine log for details: "
                f"{paths.engine_log_file}"
                + (f"\nLast lines:\n{tail}" if tail else "")
            ),
        )
    return endpoint


def stop_engine(paths: Optional[LokiPaths] = None, timeout: float = 20.0) -> Dict[str, Any]:
    """Ask the engine to shut down gracefully, then verify it actually did."""
    paths = paths or loki_paths()
    registry = EngineRegistry(paths)
    endpoint = registry.read()
    if endpoint is None:
        return {"stopped": False, "reason": "no engine is running"}
    from .utils import http_request

    payload: Dict[str, Any] = {"stopped": False, "pid": endpoint.pid}
    try:
        result = http_request(
            f"{endpoint.url}/api/engine/shutdown",
            method="POST",
            timeout=10.0,
            headers={"Authorization": f"Bearer {endpoint.token}"},
        )
        payload["request_status"] = result.status
    except Exception as exc:  # noqa: BLE001 - engine may die mid-request
        payload["request_error"] = f"{type(exc).__name__}: {exc}"

    deadline = monotonic() + max(1.0, timeout)
    while monotonic() < deadline:
        if not pid_alive(endpoint.pid):
            # The process is gone: the endpoint file is stale regardless of
            # whether the engine managed to remove it before exiting.
            registry.clear(pid=endpoint.pid)
            payload.update({"stopped": True, "reason": "graceful shutdown"})
            return payload
        time.sleep(0.1)

    # Still alive: it is our own engine (PID + endpoint identity verified), so a
    # targeted SIGTERM is legitimate.  Never touch anything else.
    if pid_alive(endpoint.pid):
        try:
            os.kill(endpoint.pid, signal.SIGTERM)
        except OSError as exc:  # pragma: no cover
            payload["signal_error"] = str(exc)
        deadline = monotonic() + 10.0
        while monotonic() < deadline:
            if not pid_alive(endpoint.pid):
                registry.clear(pid=endpoint.pid)
                payload.update({"stopped": True, "reason": "terminated after timeout"})
                return payload
            time.sleep(0.1)
        payload.update({"stopped": False, "reason": "engine did not exit", "hint": "Close LOKI manually or reboot."})
        return payload
    registry.clear(pid=endpoint.pid)
    payload.update({"stopped": True, "reason": "already exited"})
    return payload


def restart_engine(
    paths: Optional[LokiPaths] = None, port: int = 0, timeout: float = DEFAULT_START_TIMEOUT
) -> EngineEndpoint:
    stop_result = stop_engine(paths)
    if not stop_result.get("stopped") and stop_result.get("reason") != "no engine is running":
        raise EngineError(
            "Could not stop the running engine",
            hint=str(stop_result.get("reason") or ""),
        )
    return start_engine(paths, port=port, timeout=timeout)


def _tail_log(path: Path, limit: int = 2000) -> str:
    try:
        data = path.read_bytes()[-limit:]
        return data.decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def describe(status: EngineStatus) -> str:
    """Human summary used by the CLI (no tokens, no secrets)."""
    if not status.running:
        return status.hint or "engine stopped"
    payload = status.payload or {}
    uptime = human_duration(payload.get("uptime_s") or 0)
    return (
        f"engine pid {payload.get('pid')} · up {uptime} · "
        f"{payload.get('system_status') or 'INITIALIZING'} · "
        f"model {payload.get('model') or 'none'}"
    )


__all__ = [
    "EngineDaemon",
    "EngineError",
    "EngineStatus",
    "engine_status",
    "start_engine",
    "stop_engine",
    "restart_engine",
    "engine_command",
    "describe",
    "DEFAULT_START_TIMEOUT",
]
