"""Small, dependency free helpers: HTTP, processes, ports, retries, formatting.

LOKI deliberately depends only on the Python standard library at runtime.  This
module is the single place where the platform specific plumbing lives so the
provider adapters stay small and readable.
"""

from __future__ import annotations

import errno
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence

from .errors import ProviderUnavailable


# --------------------------------------------------------------------------- #
# time / formatting
# --------------------------------------------------------------------------- #
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat(timespec="seconds")


def monotonic() -> float:
    return time.monotonic()


def human_bytes(num: float | int | None) -> str:
    if num is None:
        return "unknown"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def human_duration(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    seconds = float(seconds)
    if seconds < 60:
        return f"{seconds:.1f}s"
    if seconds < 3600:
        return f"{seconds / 60:.1f}m"
    return f"{seconds / 3600:.1f}h"


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip()).strip("-").lower()
    return slug or "item"


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# --------------------------------------------------------------------------- #
# byte / number parsing
# --------------------------------------------------------------------------- #
_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kmgt]?i?b?)\s*$", re.I)
_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "tib": 1024**4,
}


def parse_size(value: Any) -> Optional[int]:
    """Parse ``"4.7 GB"``, ``"7GiB"``, ``4718592000`` into bytes."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    match = _SIZE_RE.match(text)
    if not match:
        return None
    number, unit = match.groups()
    multiplier = _UNITS.get(unit.lower())
    if multiplier is None:
        return None
    return int(float(number) * multiplier)


def safe_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# HTTP (urllib based, no third party deps)
# --------------------------------------------------------------------------- #
DEFAULT_TIMEOUT = 5.0
_LOOPBACKS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


@dataclass
class HttpResult:
    status: int
    body: bytes
    headers: Dict[str, str]
    url: str
    elapsed: float

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        if not self.body:
            return None
        try:
            return json.loads(self.text)
        except json.JSONDecodeError as exc:  # pragma: no cover - defensive
            raise ProviderUnavailable(
                "Provider returned a non JSON response",
                url=self.url,
                status=self.status,
                snippet=self.text[:200],
            ) from exc


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        # Following redirects on a *local* provider API is pointless and a
        # security smell; report the redirect instead.
        return None


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


_OPENER = _opener()


def http_request(
    url: str,
    method: str = "GET",
    json_body: Any = None,
    data: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    headers: Optional[Dict[str, str]] = None,
    provider: Optional[str] = None,
) -> HttpResult:
    """Perform a single HTTP request.

    Raises :class:`ProviderUnavailable` when the endpoint cannot be reached at
    all (connection refused / timeout / DNS).  Non 2xx responses are returned to
    the caller so adapters can interpret provider specific error payloads.
    """
    body = data
    hdrs = {"Accept": "application/json", "User-Agent": "LOKI/2"}
    if headers:
        hdrs.update(headers)
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=body, headers=hdrs, method=method.upper())
    started = monotonic()
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            payload = response.read()
            elapsed = monotonic() - started
            return HttpResult(
                status=response.status,
                body=payload,
                headers={k.lower(): v for k, v in response.headers.items()},
                url=url,
                elapsed=elapsed,
            )
    except urllib.error.HTTPError as exc:
        payload = b""
        try:
            payload = exc.read()
        except Exception:  # pragma: no cover - stream already closed
            pass
        elapsed = monotonic() - started
        return HttpResult(
            status=exc.code,
            body=payload,
            headers={k.lower(): v for k, v in (exc.headers or {}).items()},
            url=url,
            elapsed=elapsed,
        )
    except urllib.error.URLError as exc:
        raise ProviderUnavailable(
            f"Cannot reach {url}",
            provider=provider,
            reason=str(getattr(exc, "reason", exc)),
        ) from exc
    except (socket.timeout, TimeoutError) as exc:
        raise ProviderUnavailable(
            f"Timed out contacting {url}", provider=provider, timeout=timeout
        ) from exc
    except ConnectionError as exc:  # pragma: no cover - defensive
        raise ProviderUnavailable(
            f"Connection failed for {url}", provider=provider, reason=str(exc)
        ) from exc
    except OSError as exc:  # pragma: no cover - defensive
        raise ProviderUnavailable(
            f"Network error for {url}", provider=provider, reason=str(exc)
        ) from exc


def http_json(url: str, method: str = "GET", json_body: Any = None, **kwargs: Any) -> Any:
    result = http_request(url, method=method, json_body=json_body, **kwargs)
    if result.status >= 400:
        detail = result.text[:400]
        raise ProviderUnavailable(
            f"HTTP {result.status} from {url}",
            url=url,
            status=result.status,
            detail=detail,
            provider=kwargs.get("provider"),
        )
    return result.json()


def iter_ndjson(
    url: str,
    json_body: Any,
    timeout: float = 120.0,
    provider: Optional[str] = None,
) -> Iterator[Dict[str, Any]]:
    """Stream newline delimited JSON (Ollama style streaming)."""
    payload = json.dumps(json_body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/x-ndjson"},
        method="POST",
    )
    try:
        response = _OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:400]
        except Exception:  # pragma: no cover
            pass
        raise ProviderUnavailable(
            f"HTTP {exc.code} from {url}", provider=provider, detail=detail
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ProviderUnavailable(
            f"Cannot stream from {url}", provider=provider, reason=str(exc)
        ) from exc
    try:
        with response:
            for raw in response:
                line = raw.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    continue
    finally:
        try:
            response.close()
        except Exception:  # pragma: no cover
            pass


def iter_sse(
    url: str,
    json_body: Any,
    timeout: float = 120.0,
    headers: Optional[Dict[str, str]] = None,
    provider: Optional[str] = None,
) -> Iterator[Dict[str, Any]]:
    """Stream Server-Sent-Events (OpenAI compatible ``stream: true``)."""
    payload = json.dumps(json_body).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if headers:
        hdrs.update(headers)
    request = urllib.request.Request(url, data=payload, headers=hdrs, method="POST")
    try:
        response = _OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:400]
        except Exception:  # pragma: no cover
            pass
        raise ProviderUnavailable(
            f"HTTP {exc.code} from {url}", provider=provider, detail=detail
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ProviderUnavailable(
            f"Cannot stream from {url}", provider=provider, reason=str(exc)
        ) from exc
    try:
        with response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data in ("", "[DONE]"):
                        if data == "[DONE]":
                            return
                        continue
                    try:
                        yield json.loads(data)
                    except json.JSONDecodeError:
                        continue
    finally:
        try:
            response.close()
        except Exception:  # pragma: no cover
            pass


# --------------------------------------------------------------------------- #
# TCP / port helpers
# --------------------------------------------------------------------------- #
def parse_endpoint(endpoint: str) -> tuple[str, int]:
    """``http://127.0.0.1:11434`` -> ``("127.0.0.1", 11434)``."""
    raw = endpoint.strip()
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urllib.parse.urlparse(raw)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, int(port)


def normalize_endpoint(endpoint: str) -> str:
    raw = endpoint.strip().rstrip("/")
    if "://" not in raw:
        raw = "http://" + raw
    return raw


def is_loopback(host_or_url: str) -> bool:
    try:
        host, _ = parse_endpoint(host_or_url)
    except Exception:  # pragma: no cover - defensive
        return False
    return host in _LOOPBACKS


def is_port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def find_free_port(preferred: int, host: str = "127.0.0.1", attempts: int = 40) -> int:
    for offset in range(attempts):
        candidate = preferred + offset
        if not is_port_open(host, candidate):
            return candidate
    # Let the OS pick for us.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def wait_for_port(host: str, port: int, timeout: float = 30.0, interval: float = 0.2) -> bool:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if is_port_open(host, port, timeout=0.4):
            return True
        time.sleep(interval)
    return False


def wait_for_http(
    url: str,
    timeout: float = 30.0,
    interval: float = 0.25,
    accept_status: Sequence[int] = (200,),
    provider: Optional[str] = None,
) -> bool:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            result = http_request(url, timeout=min(3.0, max(0.5, deadline - monotonic())))
            if result.status in accept_status:
                return True
        except ProviderUnavailable:
            pass
        time.sleep(interval)
    return False


# --------------------------------------------------------------------------- #
# subprocess helpers (never shell=True, always timed)
# --------------------------------------------------------------------------- #
@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    command: List[str]
    elapsed: float
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "returncode": self.returncode,
            "stdout": self.stdout[-4000:],
            "stderr": self.stderr[-4000:],
            "command": self.command,
            "elapsed": round(self.elapsed, 3),
            "timed_out": self.timed_out,
        }


def run_command(
    command: Sequence[str],
    timeout: float = 10.0,
    cwd: Optional[str | os.PathLike[str]] = None,
    env: Optional[Dict[str, str]] = None,
    input_text: Optional[str] = None,
) -> CommandResult:
    """Run a command without a shell.  Missing binaries are reported, not raised."""
    cmd = [str(part) for part in command]
    started = monotonic()
    merged_env = dict(os.environ)
    if env:
        merged_env.update({k: v for k, v in env.items() if v is not None})
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(cwd) if cwd else None,
            env=merged_env,
            input=input_text,
            check=False,
        )
        return CommandResult(
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
            command=cmd,
            elapsed=monotonic() - started,
        )
    except FileNotFoundError:
        return CommandResult(
            returncode=127,
            stdout="",
            stderr=f"Executable not found: {cmd[0]}",
            command=cmd,
            elapsed=monotonic() - started,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            returncode=124,
            stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
            stderr="command timed out",
            command=cmd,
            elapsed=monotonic() - started,
            timed_out=True,
        )
    except OSError as exc:
        return CommandResult(
            returncode=126,
            stdout="",
            stderr=f"OS error: {exc}",
            command=cmd,
            elapsed=monotonic() - started,
        )


# --------------------------------------------------------------------------- #
# binary lookup
# --------------------------------------------------------------------------- #
def which(binary: str, extra_dirs: Iterable[os.PathLike[str] | str] = ()) -> Optional[str]:
    found = shutil.which(binary)
    if found:
        return found
    suffixes = [""]
    if platform.system().lower().startswith("win"):
        suffixes = [".exe", ".cmd", ".bat", ""]
    for directory in extra_dirs:
        base = Path(directory)
        for suffix in suffixes:
            candidate = base / f"{binary}{suffix}"
            try:
                if candidate.is_file() and os.access(candidate, os.X_OK if os.name != "nt" else os.F_OK):
                    return str(candidate)
            except OSError:  # pragma: no cover - permission denied on stat
                continue
    return None


def is_executable_file(path: str | os.PathLike[str]) -> bool:
    try:
        probe = Path(path)
        return probe.is_file() and (os.name == "nt" or os.access(probe, os.X_OK))
    except OSError:  # pragma: no cover
        return False


# --------------------------------------------------------------------------- #
# retries
# --------------------------------------------------------------------------- #
def retry_call(
    func: Callable[[], Any],
    attempts: int = 3,
    delay: float = 0.5,
    backoff: float = 2.0,
    exceptions: tuple[type[BaseException], ...] = (Exception,),
    on_error: Optional[Callable[[int, BaseException], None]] = None,
) -> Any:
    """Call ``func`` with bounded exponential backoff.  Re-raises last error."""
    wait = delay
    last: Optional[BaseException] = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return func()
        except exceptions as exc:  # noqa: PERF203
            last = exc
            if on_error:
                on_error(attempt, exc)
            if attempt >= attempts:
                break
            time.sleep(wait)
            wait *= backoff
    assert last is not None
    raise last


class RateLimiter:
    """Simple thread safe rate limiter for background health checks."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._last = 0.0

    def allow(self) -> bool:
        with self._lock:
            now = monotonic()
            if now - self._last >= self.min_interval:
                self._last = now
                return True
            return False

    def force(self) -> None:
        with self._lock:
            self._last = 0.0


def atomic_write(path: str | os.PathLike[str], content: str, mode: int | None = None) -> None:
    """Write a file atomically so a crash can never truncate configuration."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:  # pragma: no cover - some filesystems
            pass
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:  # pragma: no cover
            pass
    os.replace(tmp, target)


def read_json_file(path: str | os.PathLike[str], default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, OSError):
        return default


def deep_get(data: Dict[str, Any], dotted: str, default: Any = None) -> Any:
    node: Any = data
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def deep_set(data: Dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    node = data
    for part in parts[:-1]:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[parts[-1]] = value


def thread_name(prefix: str) -> str:
    return f"{prefix}-{int(time.time() * 1000) % 100000}"


def is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "y", "enabled"}
    return False


def first_non_empty(*values: Any) -> Any:
    for value in values:
        if value not in (None, "", [], {}):
            return value
    return None


def truncate(text: str, limit: int = 400) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def errno_name(code: int) -> str:
    try:
        return errno.errorcode.get(code, str(code))
    except Exception:  # pragma: no cover
        return str(code)


__all__ = [
    "utc_now",
    "utc_now_iso",
    "monotonic",
    "human_bytes",
    "human_duration",
    "slugify",
    "clamp",
    "parse_size",
    "safe_int",
    "HttpResult",
    "http_request",
    "http_json",
    "iter_ndjson",
    "iter_sse",
    "parse_endpoint",
    "normalize_endpoint",
    "is_loopback",
    "is_port_open",
    "find_free_port",
    "wait_for_port",
    "wait_for_http",
    "CommandResult",
    "run_command",
    "which",
    "is_executable_file",
    "retry_call",
    "RateLimiter",
    "atomic_write",
    "read_json_file",
    "deep_get",
    "deep_set",
    "thread_name",
    "is_truthy",
    "first_non_empty",
    "truncate",
    "errno_name",
]
