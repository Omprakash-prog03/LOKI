"""OS aware filesystem locations for LOKI.

Nothing in LOKI may hardcode a home directory layout: Windows, macOS and Linux
all use different conventions.  ``LOKI_HOME`` overrides everything, which is
what the test-suite and the portable build use.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


def _env_path(name: str) -> Path | None:
    raw = os.environ.get(name)
    if raw:
        try:
            return Path(raw).expanduser()
        except OSError:  # pragma: no cover - defensive
            return None
    return None


def os_family() -> str:
    """Return ``windows``, ``macos`` or ``linux`` (or ``other``)."""
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return "other"


def home() -> Path:
    return Path.home()


@dataclass(frozen=True)
class LokiPaths:
    """All directories LOKI writes to."""

    root: Path

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def log_dir(self) -> Path:
        return self.root / "logs"

    @property
    def run_dir(self) -> Path:
        return self.root / "run"

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def config_file(self) -> Path:
        return self.config_dir / "loki.json"

    @property
    def database_file(self) -> Path:
        return self.data_dir / "loki.db"

    @property
    def endpoint_file(self) -> Path:
        """Where a running engine publishes its loopback port and access token."""
        return self.run_dir / "endpoint.json"

    @property
    def engine_lock_file(self) -> Path:
        return self.run_dir / "engine.lock"

    @property
    def engine_log_file(self) -> Path:
        return self.log_dir / "engine.log"

    @property
    def desktop_state_file(self) -> Path:
        return self.config_dir / "desktop.json"

    @property
    def models_dir(self) -> Path:
        """Where LOKI stores weights it downloaded itself (llama.cpp GGUFs)."""
        return self.data_dir / "models"

    @property
    def downloads_dir(self) -> Path:
        return self.data_dir / "downloads"

    @property
    def supervisor_file(self) -> Path:
        return self.run_dir / "processes.json"

    @property
    def pid_file(self) -> Path:
        return self.run_dir / "loki.pid"

    @property
    def audit_log(self) -> Path:
        return self.log_dir / "audit.log"

    @property
    def main_log(self) -> Path:
        return self.log_dir / "loki.log"

    @property
    def runtime_log_dir(self) -> Path:
        return self.log_dir / "runtimes"

    @property
    def static_dir(self) -> Path:
        return Path(__file__).resolve().parent / "web" / "static"

    def all_dirs(self) -> list[Path]:
        return [
            self.root,
            self.config_dir,
            self.data_dir,
            self.log_dir,
            self.run_dir,
            self.cache_dir,
            self.runtime_log_dir,
        ]

    def ensure(self) -> "LokiPaths":
        for directory in self.all_dirs():
            directory.mkdir(parents=True, exist_ok=True)
        return self

    def as_dict(self) -> dict:
        return {
            "root": str(self.root),
            "config": str(self.config_file),
            "database": str(self.database_file),
            "logs": str(self.log_dir),
        }


def _default_root() -> Path:
    override = _env_path("LOKI_HOME")
    if override is not None:
        return override

    family = os_family()
    if family == "windows":
        base = _env_path("LOCALAPPDATA") or (home() / "AppData" / "Local")
        return base / "LOKI"
    if family == "macos":
        return home() / "Library" / "Application Support" / "LOKI"
    xdg = _env_path("XDG_DATA_HOME")
    if xdg is not None:
        return xdg / "loki"
    return home() / ".local" / "share" / "loki"


def loki_paths(root: str | os.PathLike[str] | None = None) -> LokiPaths:
    """Resolve (and create) the LOKI directory tree."""
    resolved = Path(root).expanduser() if root else _default_root()
    return LokiPaths(root=resolved).ensure()


__all__ = ["LokiPaths", "loki_paths", "os_family", "home"]
