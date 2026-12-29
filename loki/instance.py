"""Single-instance engine registry and endpoint discovery.

The LOKI engine (the process that owns providers, models and services) runs
independently from any interface.  Desktop windows, CLI invocations and the
optional browser UI all attach to the same engine through a loopback HTTP API
protected by a per-run bearer token.

* :class:`EngineEndpoint`      — the published connection details.
* :class:`EngineRegistry`      — reads/writes ``run/endpoint.json`` (mode 0600).
* :class:`InstanceLock`        — the "only one engine" guarantee
  (``run/engine.lock``, PID + process start marker + token fingerprint).

Nothing here talks to the network beyond a liveness probe of the advertised
endpoint, and the token never appears in logs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from .logging_setup import get_logger
from .paths import LokiPaths, loki_paths
from .utils import atomic_write, monotonic, read_json_file, utc_now_iso

log = get_logger("instance")

ENDPOINT_FILENAME = "endpoint.json"
LOCK_FILENAME = "engine.lock"
DEFAULT_PORT = 8765


class EngineAlreadyRunning(RuntimeError):
    """Raised when a second engine tries to start in the same LOKI home."""

    def __init__(self, message: str, endpoint: Optional["EngineEndpoint"] = None) -> None:
        super().__init__(message)
        self.message = message
        self.endpoint = endpoint


def new_token() -> str:
    """A fresh 256-bit URL-safe bearer token for one engine run."""
    return secrets.token_urlsafe(32)


def token_fingerprint(token: str) -> str:
    """Short, non-reversible identifier for a token (safe for logs/status)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def tokens_match(expected: Optional[str], provided: Optional[str]) -> bool:
    """Constant-time comparison that is safe with empty values."""
    if not expected or not provided:
        return False
    return hmac.compare_digest(str(expected), str(provided))


# --------------------------------------------------------------------------- #
# process identity
# --------------------------------------------------------------------------- #
def process_start_marker(pid: int) -> Optional[str]:
    """A stable identifier for *this* incarnation of ``pid``.

    PIDs get recycled, so a PID alone cannot prove that the process recorded in
    a lock file is still the one that wrote it.  On Linux we read the kernel's
    start time from ``/proc``; elsewhere we fall back to ``None`` and rely on
    the HTTP handshake instead.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        # Field 22 (1-indexed) is starttime; the comm field may contain spaces,
        # so parse after the closing parenthesis.
        tail = stat[stat.rindex(")") + 2:].split()
        return tail[19]
    except (ValueError, IndexError):  # pragma: no cover - non-Linux or odd /proc
        return None


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - windows only
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - another user's process
        return True
    except OSError:
        return False
    # A zombie still accepts signal 0 but is not running anything: treat it as
    # dead, otherwise "stop" would wait for a process that can never respond.
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
            if fields and fields[0] == "Z":
                return False
        except (OSError, IndexError):
            pass
    return True


# --------------------------------------------------------------------------- #
# endpoint
# --------------------------------------------------------------------------- #
@dataclass
class EngineEndpoint:
    host: str
    port: int
    token: str
    pid: int
    version: str = ""
    started_at: str = field(default_factory=utc_now_iso)
    mode: str = "engine"  # engine | dev
    home: str = ""

    @property
    def url(self) -> str:
        host = self.host
        if host in {"0.0.0.0", "::", ""}:  # pragma: no cover - engine never does this
            host = "127.0.0.1"
        return f"http://{host}:{self.port}"

    @property
    def token_hint(self) -> str:
        return token_fingerprint(self.token)

    def to_dict(self, include_token: bool = True) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "pid": self.pid,
            "version": self.version,
            "started_at": self.started_at,
            "mode": self.mode,
            "home": self.home,
            "url": self.url,
            "token_hint": self.token_hint,
        }
        if include_token:
            data["token"] = self.token
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> Optional["EngineEndpoint"]:
        try:
            return cls(
                host=str(data.get("host") or "127.0.0.1"),
                port=int(data["port"]),
                token=str(data.get("token") or ""),
                pid=int(data.get("pid") or 0),
                version=str(data.get("version") or ""),
                started_at=str(data.get("started_at") or utc_now_iso()),
                mode=str(data.get("mode") or "engine"),
                home=str(data.get("home") or ""),
            )
        except (KeyError, TypeError, ValueError):
            return None


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #
class EngineRegistry:
    """The ``run/endpoint.json`` file that lets every client find the engine."""

    def __init__(self, paths: Optional[LokiPaths] = None) -> None:
        self.paths = paths or loki_paths()

    # ------------------------------------------------------------------ #
    def publish(self, endpoint: EngineEndpoint) -> None:
        self.paths.run_dir.mkdir(parents=True, exist_ok=True)
        atomic_write(
            self.paths.endpoint_file,
            json.dumps(endpoint.to_dict(), indent=2),
            mode=0o600,
        )
        log.info(
            "Engine endpoint published on %s (pid %s, token %s…)",
            endpoint.url,
            endpoint.pid,
            endpoint.token_hint,
        )

    def read(self) -> Optional[EngineEndpoint]:
        data = read_json_file(self.paths.endpoint_file, default=None)
        if not isinstance(data, dict):
            return None
        return EngineEndpoint.from_dict(data)

    def clear(self, pid: Optional[int] = None) -> None:
        """Remove the endpoint file, optionally only if it belongs to ``pid``."""
        endpoint = self.read()
        if endpoint is None:
            try:
                self.paths.endpoint_file.unlink()
            except OSError:
                pass
            return
        if pid is not None and endpoint.pid != pid:
            return
        try:
            self.paths.endpoint_file.unlink()
        except OSError:  # pragma: no cover
            pass

    # ------------------------------------------------------------------ #
    def probe(self, endpoint: Optional[EngineEndpoint] = None, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
        """Return the engine's identity payload when it is actually answering."""
        target = endpoint or self.read()
        if target is None or not target.port:
            return None
        if not pid_alive(target.pid):
            return None
        from .utils import http_request

        try:
            result = http_request(
                f"{target.url}/api/engine",
                timeout=timeout,
                headers={"Authorization": f"Bearer {target.token}"},
            )
        except Exception:
            return None
        if result.status != 200:
            return None
        try:
            payload = json.loads(result.body.decode("utf-8"))
        except (ValueError, AttributeError):  # pragma: no cover
            return None
        if int(payload.get("pid") or 0) != target.pid:
            return None
        return payload

    def live_endpoint(self, timeout: float = 1.5) -> Optional[EngineEndpoint]:
        endpoint = self.read()
        if endpoint is None:
            return None
        if self.probe(endpoint, timeout=timeout) is None:
            return None
        return endpoint


# --------------------------------------------------------------------------- #
# lock
# --------------------------------------------------------------------------- #
class InstanceLock:
    """Exclusive claim on "the LOKI engine for this home directory"."""

    def __init__(self, paths: Optional[LokiPaths] = None) -> None:
        self.paths = paths or loki_paths()
        self._fd: Optional[int] = None
        self.holder: Dict[str, Any] = {}

    # ------------------------------------------------------------------ #
    def read(self) -> Optional[Dict[str, Any]]:
        data = read_json_file(self.paths.engine_lock_file, default=None)
        return data if isinstance(data, dict) else None

    def is_held(self) -> Optional[Dict[str, Any]]:
        """Return the live holder record, or ``None`` when nobody holds it."""
        holder = self.read()
        if not holder:
            return None
        pid = int(holder.get("pid") or 0)
        if not pid_alive(pid):
            return None
        marker = holder.get("start_marker")
        if marker:
            current = process_start_marker(pid)
            if current and str(current) != str(marker):
                return None
        return holder

    # ------------------------------------------------------------------ #
    def acquire(self, token: str = "", extra: Optional[Dict[str, Any]] = None) -> bool:
        """Try to become the engine.  Raises :class:`EngineAlreadyRunning` if not."""
        self.paths.run_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.paths.engine_lock_file
        record = {
            "pid": os.getpid(),
            "start_marker": process_start_marker(os.getpid()),
            "started_at": utc_now_iso(),
            "token_hint": token_fingerprint(token) if token else "",
            "version": _version(),
            "host": os.uname().nodename if hasattr(os, "uname") else os.environ.get("COMPUTERNAME", ""),
        }
        if extra:
            record.update(extra)
        for _ in range(3):
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                holder = self.is_held()
                if holder and int(holder.get("pid") or 0) == os.getpid():
                    self.holder = holder
                    return True
                if holder:
                    raise EngineAlreadyRunning(
                        f"A LOKI engine is already running (pid {holder.get('pid')})",
                        endpoint=EngineRegistry(self.paths).read(),
                    )
                # Stale lock from a crashed engine: take it over.
                try:
                    lock_path.unlink()
                except OSError:  # pragma: no cover - race with another starter
                    pass
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(record, indent=2))
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:  # pragma: no cover
                    pass
            self.holder = record
            return True
        holder = self.is_held()
        raise EngineAlreadyRunning(
            "Another LOKI engine owns this data directory",
            endpoint=EngineRegistry(self.paths).read() if holder else None,
        )

    def release(self) -> None:
        holder = self.read()
        if holder and int(holder.get("pid") or 0) == os.getpid():
            try:
                self.paths.engine_lock_file.unlink()
            except OSError:  # pragma: no cover
                pass
        self.holder = {}
        self._fd = None


def _version() -> str:
    try:
        from .version import __version__

        return __version__
    except Exception:  # pragma: no cover
        return ""


def is_loopback_endpoint(host: Optional[str]) -> bool:
    """True for 127.0.0.0/8, ::1 and ``localhost``."""
    if not host:
        return False
    host = str(host).strip().strip("[]").lower()
    if host in {"localhost", "::1"}:
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def wait_for_endpoint(
    paths: Optional[LokiPaths] = None,
    timeout: float = 45.0,
    interval: float = 0.15,
    must_change_from: Optional[EngineEndpoint] = None,
) -> Optional[EngineEndpoint]:
    """Block until a healthy engine publishes an endpoint (or time out)."""
    registry = EngineRegistry(paths)
    deadline = monotonic() + max(0.1, timeout)
    while monotonic() < deadline:
        endpoint = registry.live_endpoint(timeout=0.75)
        if endpoint is not None:
            if must_change_from is not None and endpoint.pid == must_change_from.pid:
                time.sleep(interval)
                continue
            return endpoint
        time.sleep(interval)
    return None


__all__ = [
    "EngineEndpoint",
    "EngineRegistry",
    "EngineAlreadyRunning",
    "InstanceLock",
    "new_token",
    "tokens_match",
    "token_fingerprint",
    "pid_alive",
    "process_start_marker",
    "wait_for_endpoint",
    "is_loopback_endpoint",
    "DEFAULT_PORT",
]
