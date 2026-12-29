"""Provider registry: builds every adapter and orchestrates discovery."""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..errors import ProviderUnavailable
from ..hardware.detect import HardwareProfile
from ..logging_setup import get_logger
from ..paths import LokiPaths
from .base import ModelInfo, ProviderAdapter, ProviderStatus
from .cloud import CLOUD_ADAPTERS
from .custom import build_custom_adapters
from .llamacpp import LlamaCppAdapter
from .lmstudio import LMStudioAdapter
from .ollama import OllamaAdapter
from .others import JanAdapter, KoboldCppAdapter, LocalAIAdapter

log = get_logger("providers.registry")

BUILTIN_ADAPTERS = (
    OllamaAdapter,
    LMStudioAdapter,
    LlamaCppAdapter,
    LocalAIAdapter,
    KoboldCppAdapter,
    JanAdapter,
    *CLOUD_ADAPTERS,
)


class ProviderRegistry:
    """Owns every provider adapter instance for the running LOKI process."""

    def __init__(
        self,
        config: Any,
        paths: LokiPaths,
        hardware: Optional[HardwareProfile] = None,
        supervisor: Any = None,
    ) -> None:
        self.config = config
        self.paths = paths
        self.hardware = hardware
        self.supervisor = supervisor
        self._adapters: Dict[str, ProviderAdapter] = {}
        self._lock = threading.RLock()
        self._statuses: Dict[str, ProviderStatus] = {}
        self._last_discovery: float = 0.0
        self._build()

    # ------------------------------------------------------------------ #
    def _build(self) -> None:
        with self._lock:
            self._adapters.clear()
            for adapter_cls in BUILTIN_ADAPTERS:
                try:
                    adapter = adapter_cls(
                        config=self.config,
                        paths=self.paths,
                        hardware=self.hardware,
                        supervisor=self.supervisor,
                    )
                except Exception as exc:  # pragma: no cover - construction is defensive
                    log.warning("Could not construct %s adapter: %s", adapter_cls.__name__, exc)
                    continue
                self._adapters[adapter.id] = adapter
            for adapter in build_custom_adapters(
                self.config, self.paths, self.hardware, self.supervisor
            ):
                self._adapters[adapter.id] = adapter

    def refresh(self) -> None:
        """Rebuild adapters, e.g. after the user adds a custom endpoint."""
        self._build()

    # ------------------------------------------------------------------ #
    def get(self, provider_id: str) -> Optional[ProviderAdapter]:
        with self._lock:
            return self._adapters.get(provider_id)

    def require(self, provider_id: str) -> ProviderAdapter:
        adapter = self.get(provider_id)
        if adapter is None:
            from ..errors import ProviderUnavailable as Unavailable

            raise Unavailable("Unknown provider", provider=provider_id, known=self.ids())
        return adapter

    def all(self) -> List[ProviderAdapter]:
        with self._lock:
            return list(self._adapters.values())

    def ids(self) -> List[str]:
        return [adapter.id for adapter in self.all()]

    def enabled_adapters(self) -> List[ProviderAdapter]:
        return [adapter for adapter in self.all() if adapter.enabled]

    # ------------------------------------------------------------------ #
    def discover_all(
        self,
        deep: bool = True,
        only_enabled: bool = True,
        use_cache: bool = False,
        timeout: Optional[float] = None,
    ) -> List[ProviderStatus]:
        """Probe every provider.  One failing provider never blocks the rest."""
        # Disabled providers are still reported (as lightweight, non-probing
        # stubs) so the UI can show them with their enable/consent switches.
        adapters = self.all()
        statuses: List[ProviderStatus] = []
        for adapter in adapters:
            started = time.monotonic()
            if only_enabled and not adapter.enabled:
                # Report disabled providers without touching the network so the
                # UI can offer them (and their consent switches) explicitly.
                if getattr(adapter, "requires_consent", False):
                    if not adapter.consent_granted():
                        reason = (
                            "Cloud inference needs explicit permission: "
                            "enable it in AI SYSTEM → Cloud inference"
                        )
                    elif not getattr(adapter, "api_key", None):
                        reason = (
                            f"No API key configured for {adapter.display_name} "
                            f"({getattr(adapter, 'api_key_env', '') or 'API key'})"
                        )
                    else:
                        reason = "Provider disabled in the LOKI configuration"
                else:
                    reason = "Provider disabled in the LOKI configuration"
                status = ProviderStatus(
                    provider=adapter.id,
                    display_name=adapter.display_name,
                    endpoint=adapter.endpoint,
                    capabilities=adapter.capabilities(),
                    error=reason,
                )
                status.metadata["disabled"] = True
                status.metadata["requires_consent"] = bool(getattr(adapter, "requires_consent", False))
                statuses.append(status)
                continue
            try:
                if use_cache:
                    cached = adapter.cached_status()
                    if cached is not None:
                        statuses.append(cached)
                        continue
                status = adapter.discover(deep=deep)
                status.discovery_ms = (time.monotonic() - started) * 1000
                statuses.append(status)
            except ProviderUnavailable as exc:
                statuses.append(
                    ProviderStatus(
                        provider=adapter.id,
                        display_name=adapter.display_name,
                        endpoint=adapter.endpoint,
                        error=exc.message,
                        discovery_ms=(time.monotonic() - started) * 1000,
                        capabilities=adapter.capabilities(),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - isolation is the point
                log.warning("Discovery failed for %s: %s", adapter.id, exc)
                statuses.append(
                    ProviderStatus(
                        provider=adapter.id,
                        display_name=adapter.display_name,
                        endpoint=adapter.endpoint,
                        error=f"{type(exc).__name__}: {exc}",
                        discovery_ms=(time.monotonic() - started) * 1000,
                        capabilities=adapter.capabilities(),
                    )
                )
        with self._lock:
            for status in statuses:
                self._statuses[status.provider] = status
            self._last_discovery = time.monotonic()
        return sorted(statuses, key=_status_sort_key)

    def cached_statuses(self) -> Dict[str, ProviderStatus]:
        with self._lock:
            return dict(self._statuses)

    @property
    def last_discovery_at(self) -> Optional[float]:
        return self._last_discovery or None

    # ------------------------------------------------------------------ #
    def find_model(self, key: str, statuses: Optional[Iterable[ProviderStatus]] = None) -> Tuple[Optional[ProviderAdapter], Optional[ModelInfo]]:
        """Resolve ``provider::model`` (or a bare model id) to adapter + model."""
        if "::" in key:
            provider_id, model_id = key.split("::", 1)
            adapter = self.get(provider_id)
            if adapter is None:
                return None, None
            for model in adapter.list_models():
                if model.id == model_id:
                    return adapter, model
            return adapter, None
        source = list(statuses) if statuses is not None else self.discover_all(deep=False)
        for status in source:
            for model in status.models:
                if model.id == key:
                    return self.get(status.provider), model
        return None, None

    def snapshot(self, statuses: List[ProviderStatus]) -> Dict[str, Any]:
        from ..utils import utc_now_iso

        return {
            "at": utc_now_iso(),
            "providers": [status.to_dict() for status in statuses],
            "counts": {
                "providers": len(statuses),
                "installed": sum(1 for s in statuses if s.installed),
                "reachable": sum(1 for s in statuses if s.reachable),
                "models": sum(len(s.models) for s in statuses),
            },
        }


def _status_sort_key(status: ProviderStatus) -> tuple:
    return (
        0 if status.reachable and status.models else 1,
        0 if status.reachable else 1,
        0 if status.installed else 1,
        status.provider,
    )


def build_registry(
    config: Any,
    paths: LokiPaths,
    hardware: Optional[HardwareProfile] = None,
    supervisor: Any = None,
) -> ProviderRegistry:
    return ProviderRegistry(config=config, paths=paths, hardware=hardware, supervisor=supervisor)


__all__ = ["ProviderRegistry", "build_registry", "BUILTIN_ADAPTERS"]
