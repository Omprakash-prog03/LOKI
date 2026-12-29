"""Persistent, migration aware LOKI configuration.

The configuration file is the memory of the first successful startup: it stores
the preferred provider/model, the operating profile, cached discovery results
and every user preference.  It is written atomically and never loses unknown
keys, so a downgrade cannot destroy a user's settings.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from typing import Any, Callable, Dict, Optional

from .errors import ConfigError
from .paths import LokiPaths, loki_paths
from .utils import (
    atomic_write,
    deep_get,
    deep_set,
    normalize_endpoint,
    read_json_file,
    utc_now_iso,
)
from .version import BUILD_SCHEMA, __version__

PROFILES = ("lightweight", "balanced", "performance")
GUARDIAN_MODES = ("strict", "standard", "permissive")

DEFAULTS: Dict[str, Any] = {
    "schema_version": BUILD_SCHEMA,
    "app_version": __version__,
    "created_at": None,
    "updated_at": None,
    "first_run_completed": False,
    "onboarding": {
        "completed": False,
        "completed_at": None,
        "last_startup_report": None,
    },
    "operating_profile": "balanced",
    "preferred": {
        "provider": None,
        "model": None,
        "endpoint": None,
        "pinned": False,
    },
    "cloud": {
        "enabled": False,
        "consented_at": None,
        "endpoints": [],
    },
    "providers": {
        "ollama": {
            "enabled": True,
            "endpoint": "http://127.0.0.1:11434",
            "autostart": True,
            "binary": None,
        },
        "lmstudio": {
            "enabled": True,
            "endpoint": "http://127.0.0.1:1234",
            "autostart": True,
            "binary": None,
        },
        "llamacpp": {
            "enabled": True,
            "endpoint": "http://127.0.0.1:8080",
            "autostart": True,
            "binary": None,
            "model_dirs": [],
        },
        "localai": {
            "enabled": True,
            "endpoint": "http://127.0.0.1:8080",
            "autostart": False,
            "binary": None,
        },
        "koboldcpp": {
            "enabled": True,
            "endpoint": "http://127.0.0.1:5001",
            "autostart": False,
            "binary": None,
        },
        "jan": {
            "enabled": True,
            "endpoint": "http://127.0.0.1:1337",
            "autostart": False,
            "binary": None,
        },
        # Hosted providers: disabled by default and inert until the user grants
        # explicit cloud consent (see ``cloud.enabled``).
        "openai": {
            "enabled": False,
            "endpoint": "https://api.openai.com/v1",
            "api_key": None,
            "autostart": False,
        },
        "groq": {
            "enabled": False,
            "endpoint": "https://api.groq.com/openai/v1",
            "api_key": None,
            "autostart": False,
        },
        "together": {
            "enabled": False,
            "endpoint": "https://api.together.xyz/v1",
            "api_key": None,
            "autostart": False,
        },
        "openrouter": {
            "enabled": False,
            "endpoint": "https://openrouter.ai/api/v1",
            "api_key": None,
            "autostart": False,
        },
    },
    "custom_endpoints": [],
    "server": {
        "host": "127.0.0.1",
        "port": 8765,
        "open_browser": True,
    },
    "engine": {
        # Loopback only.  0 means "let the OS pick" (the endpoint file records it).
        "host": "127.0.0.1",
        "port": 0,
        "require_token": True,
        "autostart": True,
        "start_timeout_seconds": 60,
        "idle_shutdown_minutes": 0,
    },
    "desktop": {
        "minimize_to_tray": True,
        "start_minimized": False,
        "close_confirmation": True,
        "launch_desktop_for_bare_loki": True,
        "window": {
            "width": 1280,
            "height": 820,
            "x": None,
            "y": None,
            "maximized": False,
        },
    },
    "downloads": {
        "enabled": True,
        "require_consent": True,
        # Hosts LOKI may fetch from.  Extending this list is a deliberate,
        # visible configuration change, never something the application does on
        # its own.
        "allowed_hosts": [
            "huggingface.co",
            "cdn-lfs.huggingface.co",
            "cas-bridge.xethub.hf.co",
            "registry.ollama.ai",
            "ollama.com",
        ],
        "max_bytes": 40 * 1024**3,
        "concurrency": 1,
    },
    "security": {
        "guardian_mode": "standard",
        "allow_cloud": False,
        "allow_shell": False,
        "sandbox_roots": [],
        "require_confirmation_for_tools": True,
    },
    "resources": {
        "max_model_size_gb": None,
        "load_timeout_seconds": 240,
        "inference_test_timeout_seconds": 180,
        "idle_unload_seconds": 1800,
        "min_free_memory_gb": 0.75,
        "safety_margin": 0.85,
    },
    "discovery": {
        "scan_model_dirs": True,
        "extra_model_dirs": [],
        "cache_ttl_seconds": 900,
        "extra_probe_ports": [],
    },
    "memory": {
        "max_context_messages": 24,
        "max_memory_items": 5000,
        "embedding_enabled": True,
    },
    "rea": {
        "enabled": True,
        "max_steps": 8,
        "require_approval_for_writes": True,
    },
    "services": {
        "phone_enabled": True,
        "websocket_enabled": True,
        "background_enabled": True,
        "phone_pairing_code": None,
    },
    "hardware_cache": None,
    "discovery_cache": None,
    "startup_history": [],
}


class Config:
    """Thread safe JSON configuration store."""

    def __init__(self, paths: Optional[LokiPaths] = None, data: Optional[Dict[str, Any]] = None):
        self.paths = paths or loki_paths()
        self._lock = threading.RLock()
        self._listeners: list[Callable[[Dict[str, Any]], None]] = []
        self._migrated = False
        if data is None:
            data = self._load()
        self.data = data
        self.save()

    # ------------------------------------------------------------------ #
    # loading / migrations
    # ------------------------------------------------------------------ #
    def _load(self) -> Dict[str, Any]:
        raw = read_json_file(self.paths.config_file, default=None)
        merged = copy.deepcopy(DEFAULTS)
        if raw is None:
            merged["created_at"] = utc_now_iso()
            merged["updated_at"] = merged["created_at"]
            return merged
        if not isinstance(raw, dict):
            raise ConfigError("Configuration file is not a JSON object", path=str(self.paths.config_file))
        before = raw.get("schema_version", 0)
        if before != BUILD_SCHEMA:
            raw = self._migrate(raw, int(before or 0))
            self._migrated = True
        _deep_merge(merged, raw)
        merged["schema_version"] = BUILD_SCHEMA
        merged["app_version"] = __version__
        merged.setdefault("created_at", utc_now_iso())
        return merged

    def _migrate(self, raw: Dict[str, Any], from_schema: int) -> Dict[str, Any]:
        """Forward-only migrations.  Unknown keys are preserved."""
        migrated = copy.deepcopy(raw)
        if from_schema < 1:
            migrated.setdefault("operating_profile", "balanced")
            migrated.setdefault("preferred", {})
        if from_schema < 2:
            # v2 introduced the universal provider layer.
            providers = migrated.setdefault("providers", {})
            for name, defaults in DEFAULTS["providers"].items():
                entry = providers.setdefault(name, {})
                for key, value in defaults.items():
                    entry.setdefault(key, value)
            security = migrated.setdefault("security", {})
            security.setdefault("guardian_mode", "standard")
            migrated.setdefault("cloud", {"enabled": False, "consented_at": None, "endpoints": []})
        migrated["schema_version"] = BUILD_SCHEMA
        return migrated

    @property
    def migrated(self) -> bool:
        return self._migrated

    # ------------------------------------------------------------------ #
    # persistence
    # ------------------------------------------------------------------ #
    def save(self) -> None:
        with self._lock:
            self.data["updated_at"] = utc_now_iso()
            payload = json.dumps(self.data, indent=2, sort_keys=True)
            atomic_write(self.paths.config_file, payload, mode=0o600)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.data)

    # ------------------------------------------------------------------ #
    # accessors
    # ------------------------------------------------------------------ #
    def get(self, dotted: str, default: Any = None) -> Any:
        with self._lock:
            return deep_get(self.data, dotted, default)

    def set(self, dotted: str, value: Any, save: bool = True) -> None:
        with self._lock:
            deep_set(self.data, dotted, value)
            if save:
                self.save()
        if save:
            self._notify()

    def update(self, values: Dict[str, Any], save: bool = True) -> None:
        """Apply a nested patch (dotted keys or nested dict)."""
        with self._lock:
            for key, value in values.items():
                if "." in key:
                    deep_set(self.data, key, value)
                elif isinstance(value, dict) and isinstance(self.data.get(key), dict):
                    _deep_merge(self.data[key], value)
                else:
                    self.data[key] = value
            if save:
                self.save()
        if save:
            self._notify()

    def on_change(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            self._listeners.append(callback)

    def _notify(self) -> None:
        with self._lock:
            listeners = list(self._listeners)
            snapshot = copy.deepcopy(self.data)
        for listener in listeners:
            try:
                listener(snapshot)
            except Exception:  # pragma: no cover - listeners must not break config
                continue

    # ------------------------------------------------------------------ #
    # domain helpers
    # ------------------------------------------------------------------ #
    @property
    def operating_profile(self) -> str:
        profile = str(self.get("operating_profile", "balanced")).lower()
        return profile if profile in PROFILES else "balanced"

    def set_operating_profile(self, profile: str) -> str:
        normalized = str(profile).lower()
        if normalized not in PROFILES:
            raise ConfigError("Unknown operating profile", profile=profile, allowed=list(PROFILES))
        self.set("operating_profile", normalized)
        return normalized

    @property
    def preferred_model(self) -> tuple[Optional[str], Optional[str], Optional[str]]:
        return (
            self.get("preferred.provider"),
            self.get("preferred.model"),
            self.get("preferred.endpoint"),
        )

    def set_preferred(self, provider: Optional[str], model: Optional[str], endpoint: Optional[str] = None, pinned: bool = False) -> None:
        self.update(
            {
                "preferred.provider": provider,
                "preferred.model": model,
                "preferred.endpoint": normalize_endpoint(endpoint) if endpoint else None,
                "preferred.pinned": bool(pinned),
            }
        )

    def provider_settings(self, provider_id: str) -> Dict[str, Any]:
        settings = self.get(f"providers.{provider_id}", {}) or {}
        merged = copy.deepcopy(DEFAULTS["providers"].get(provider_id, {}))
        merged.update(settings)
        return merged

    def set_provider_settings(self, provider_id: str, values: Dict[str, Any]) -> Dict[str, Any]:
        current = self.provider_settings(provider_id)
        current.update(values)
        self.set(f"providers.{provider_id}", current)
        return current

    def custom_endpoints(self) -> list[Dict[str, Any]]:
        endpoints = self.get("custom_endpoints", [])
        return endpoints if isinstance(endpoints, list) else []

    def add_custom_endpoint(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        normalized = dict(entry)
        normalized["endpoint"] = normalize_endpoint(str(entry.get("endpoint", "")))
        normalized.setdefault("id", f"custom-{len(self.custom_endpoints()) + 1}")
        normalized.setdefault("enabled", True)
        endpoints = self.custom_endpoints()
        endpoints = [item for item in endpoints if item.get("id") != normalized["id"]]
        endpoints.append(normalized)
        self.set("custom_endpoints", endpoints)
        return normalized

    def remove_custom_endpoint(self, endpoint_id: str) -> bool:
        endpoints = self.custom_endpoints()
        remaining = [item for item in endpoints if item.get("id") != endpoint_id]
        if len(remaining) == len(endpoints):
            return False
        self.set("custom_endpoints", remaining)
        return True

    # cloud consent ----------------------------------------------------- #
    @property
    def cloud_enabled(self) -> bool:
        return bool(self.get("cloud.enabled", False)) and bool(
            self.get("security.allow_cloud", False)
        )

    def grant_cloud_consent(self) -> None:
        self.update(
            {
                "cloud.enabled": True,
                "cloud.consented_at": utc_now_iso(),
                "security.allow_cloud": True,
            }
        )
        self.audit_hint("cloud_consent_granted")

    def revoke_cloud_consent(self) -> None:
        self.update(
            {
                "cloud.enabled": False,
                "security.allow_cloud": False,
            }
        )

    def audit_hint(self, event: str) -> None:
        """Record a security relevant event in the config history."""
        history = self.get("startup_history", [])
        if not isinstance(history, list):
            history = []
        history.append({"event": event, "at": utc_now_iso()})
        self.set("startup_history", history[-100:])

    # hardware / discovery caches -------------------------------------- #
    def cache_hardware(self, profile: Dict[str, Any]) -> None:
        self.set("hardware_cache", {"at": utc_now_iso(), "profile": profile})

    def cached_hardware(self) -> Optional[Dict[str, Any]]:
        entry = self.get("hardware_cache")
        if isinstance(entry, dict) and isinstance(entry.get("profile"), dict):
            return entry
        return None

    def cache_discovery(self, snapshot: Dict[str, Any]) -> None:
        self.set("discovery_cache", {"at": utc_now_iso(), "snapshot": snapshot})

    def cached_discovery(self) -> Optional[Dict[str, Any]]:
        entry = self.get("discovery_cache")
        if isinstance(entry, dict) and isinstance(entry.get("snapshot"), dict):
            return entry
        return None

    def record_startup(self, report: Dict[str, Any]) -> None:
        history = self.get("startup_history", [])
        if not isinstance(history, list):
            history = []
        history.append(
            {
                "at": utc_now_iso(),
                "status": report.get("system_status"),
                "provider": report.get("provider"),
                "model": report.get("model"),
            }
        )
        self.set("startup_history", history[-50:])
        self.set("onboarding.last_startup_report", report)
        if report.get("system_status") in {"OPERATIONAL", "DEGRADED"}:
            self.set("first_run_completed", True)
            self.set("onboarding.completed", True)
            if not self.get("onboarding.completed_at"):
                self.set("onboarding.completed_at", utc_now_iso())

    def reset_preferred(self) -> None:
        """Used by controlled recovery: keeps everything else intact."""
        self.update({"preferred.provider": None, "preferred.model": None, "preferred.endpoint": None, "preferred.pinned": False})


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


_GLOBAL: Optional[Config] = None
_GLOBAL_LOCK = threading.Lock()


def get_config(paths: Optional[LokiPaths] = None, reload: bool = False) -> Config:
    global _GLOBAL
    with _GLOBAL_LOCK:
        if _GLOBAL is None or reload:
            _GLOBAL = Config(paths=paths)
        return _GLOBAL


def reset_config_singleton() -> None:
    """Test helper: drop the process wide configuration handle."""
    global _GLOBAL
    with _GLOBAL_LOCK:
        _GLOBAL = None


__all__ = ["Config", "DEFAULTS", "PROFILES", "GUARDIAN_MODES", "get_config", "reset_config_singleton"]
