"""Access control for LOKI's loopback HTTP interface.

LOKI binds to 127.0.0.1 by default, but "loopback only" is not the same as
"private": any web page the user visits can issue requests to localhost, and
DNS rebinding can make a remote origin look local.  This module implements the
policy the server enforces:

* **Bearer token** — when an engine publishes a token, every data-bearing route
  requires ``Authorization: Bearer <token>`` (or ``?token=`` for browser APIs
  that cannot set headers: ``EventSource``, WebSocket upgrade).
  Comparison is constant-time.
* **Origin** — cross-site requests are refused.  A request carrying an
  ``Origin`` header must be a loopback origin (or explicitly allow-listed).
* **Host** — with a token configured the ``Host`` header must also be loopback,
  which defeats DNS-rebinding style attacks.
* **CORS** — the ``Access-Control-Allow-Origin`` value is echoed for allowed
  origins only; LOKI never answers with ``*``.

Public (token-free) routes are limited to liveness information and the static
application shell; they reveal no user data and cannot mutate state.
"""

from __future__ import annotations

import ipaddress
import urllib.parse
from typing import Iterable, Mapping, Optional

PUBLIC_API_PATHS = frozenset(
    {
        "/api/health",
        "/api/boot",
    }
)

LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"})


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _strip_port(value: str) -> str:
    value = value.strip()
    if value.startswith("["):  # [::1]:8765
        end = value.find("]")
        return value[1:end] if end > 0 else value.strip("[]")
    if value.count(":") == 1:
        return value.split(":", 1)[0]
    return value


def is_loopback_host(value: Optional[str]) -> bool:
    """True when ``value`` is a loopback hostname or literal address."""
    if not value:
        return False
    host = _strip_port(str(value))
    if not host:
        return False
    host = host.lower()
    if host in LOOPBACK_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.endswith(".localhost")


def origin_host(origin: Optional[str]) -> Optional[str]:
    """Extract the host from an ``Origin`` header value."""
    if not origin:
        return None
    origin = origin.strip()
    if origin in {"null", "file://", "file:///"}:
        return None
    parsed = urllib.parse.urlparse(origin if "//" in origin else f"//{origin}")
    try:
        return parsed.hostname
    except ValueError:  # pragma: no cover - malformed header
        return None


def origin_allowed(
    origin: Optional[str],
    allowlist: Iterable[str] = (),
) -> bool:
    """Cross-site protection: only loopback origins (or explicit entries) pass."""
    if not origin:
        return True  # non-browser client (CLI, desktop, curl)
    if origin.strip() in set(allowlist):
        return True
    host = origin_host(origin)
    return bool(host and is_loopback_host(host))


def host_allowed(host_header: Optional[str], allowlist: Iterable[str] = ()) -> bool:
    """Reject rebinding-style requests whose ``Host`` is not local."""
    if not host_header:
        return True
    if str(host_header).strip() in set(allowlist):
        return True
    return is_loopback_host(host_header)


def extract_token(headers: Mapping[str, str], query: Mapping[str, list]) -> str:
    """Read the bearer token from the header, falling back to ``?token=``."""
    authorization = headers.get("Authorization") or headers.get("authorization") or ""
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    header_token = headers.get("X-Loki-Token") or headers.get("x-loki-token") or ""
    if header_token:
        return str(header_token).strip()
    values = query.get("token") or []
    return str(values[0]).strip() if values else ""


def requires_token(path: str) -> bool:
    """Which routes need a token when the engine is running with one."""
    if path.startswith("/api"):
        return path not in PUBLIC_API_PATHS
    if path.startswith("/ws"):
        return True
    return False


def cors_origin(origin: Optional[str], allowlist: Iterable[str] = ()) -> Optional[str]:
    """The value to echo for ``Access-Control-Allow-Origin`` (never ``*``)."""
    if origin and origin_allowed(origin, allowlist):
        return origin
    return None


__all__ = [
    "PUBLIC_API_PATHS",
    "is_loopback_host",
    "origin_host",
    "origin_allowed",
    "host_allowed",
    "extract_token",
    "requires_token",
    "cors_origin",
]
