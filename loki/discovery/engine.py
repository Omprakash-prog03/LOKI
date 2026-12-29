"""AI Runtime Discovery Engine.

Composes three independent evidence sources:

1. Provider APIs (authoritative: what the engine says about itself).
2. Process inspection (corroboration: is a runtime actually running?).
3. Filesystem metadata (what weights exist on disk).

The engine produces a :class:`DiscoveryReport` and never raises because one
provider misbehaves.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional

from ..hardware.detect import HardwareProfile, detect_hardware
from ..logging_setup import get_logger
from ..providers.base import ProviderStatus
from ..utils import utc_now_iso
from .processes import ProcessInfo, listening_ports, runtime_process_evidence
from .registry import ModelRegistry

if TYPE_CHECKING:  # pragma: no cover
    from ..providers.registry import ProviderRegistry

log = get_logger("discovery.engine")


@dataclass
class DiscoveryReport:
    hardware: HardwareProfile
    statuses: List[ProviderStatus]
    registry: ModelRegistry
    process_evidence: Dict[str, List[ProcessInfo]] = field(default_factory=dict)
    ports: List[int] = field(default_factory=list)
    started_at: str = field(default_factory=utc_now_iso)
    duration_ms: float = 0.0
    cached: bool = False
    errors: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def models(self):
        return self.registry.models

    def provider(self, provider_id: str) -> Optional[ProviderStatus]:
        for status in self.statuses:
            if status.provider == provider_id:
                return status
        return None

    def usable_providers(self) -> List[ProviderStatus]:
        return [status for status in self.statuses if status.usable]

    def summary(self) -> Dict[str, Any]:
        return {
            "providers_total": len(self.statuses),
            "providers_installed": sum(1 for s in self.statuses if s.installed),
            "providers_running": sum(1 for s in self.statuses if s.reachable),
            "providers_usable": len(self.usable_providers()),
            "models_total": len(self.registry.models),
            "models_usable": len(self.registry.usable()),
            "hardware_tier": self.hardware.tier(),
            "duration_ms": round(self.duration_ms, 2),
            "cached": self.cached,
            "errors": list(self.errors),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "started_at": self.started_at,
            "duration_ms": round(self.duration_ms, 2),
            "cached": self.cached,
            "summary": self.summary(),
            "hardware": self.hardware.to_dict(),
            "providers": [status.to_dict() for status in self.statuses],
            "models": [model.to_dict() for model in self.registry.models],
            "model_summary": self.registry.summary(),
            "processes": {
                provider: [proc.to_dict() for proc in procs]
                for provider, procs in self.process_evidence.items()
            },
            "listening_ports": list(self.ports),
            "errors": list(self.errors),
        }


class DiscoveryEngine:
    """Runs full discovery and normalises the result."""

    def __init__(
        self,
        registry: "ProviderRegistry",
        hardware: Optional[HardwareProfile] = None,
        config: Any = None,
    ) -> None:
        self.providers = registry
        self.config = config or registry.config
        self.hardware = hardware
        self.last_report: Optional[DiscoveryReport] = None

    def run(
        self,
        deep: bool = True,
        use_cache: bool = False,
        refresh_hardware: bool = True,
        only_enabled: bool = True,
    ) -> DiscoveryReport:
        started = time.monotonic()
        hardware = self.hardware
        if hardware is None or refresh_hardware:
            hardware = detect_hardware(force=False)
            self.hardware = hardware
            self.providers.hardware = hardware
        errors: List[Dict[str, Any]] = []

        process_evidence: Dict[str, List[ProcessInfo]] = {}
        try:
            process_evidence = runtime_process_evidence()
        except Exception as exc:  # pragma: no cover - inspection is defensive
            errors.append({"stage": "process_inspection", "error": str(exc)})

        ports: List[int] = []
        try:
            ports = sorted(listening_ports())
        except Exception as exc:  # pragma: no cover
            errors.append({"stage": "port_inspection", "error": str(exc)})

        statuses = self.providers.discover_all(
            deep=deep, only_enabled=only_enabled, use_cache=use_cache
        )

        # Attach process evidence to the provider status for observability.
        for status in statuses:
            procs = process_evidence.get(status.provider) or []
            if procs:
                status.metadata.setdefault(
                    "processes", [proc.to_dict() for proc in procs[:4]]
                )
            if status.error:
                errors.append(
                    {
                        "stage": "provider_discovery",
                        "provider": status.provider,
                        "error": status.error,
                    }
                )

        registry = ModelRegistry(hardware=hardware).rebuild(statuses, hardware)
        duration = (time.monotonic() - started) * 1000
        report = DiscoveryReport(
            hardware=hardware,
            statuses=statuses,
            registry=registry,
            process_evidence=process_evidence,
            ports=ports,
            duration_ms=duration,
            cached=use_cache,
            errors=errors,
        )
        self.last_report = report
        try:
            self.config.cache_discovery(report.to_dict())
        except Exception as exc:  # pragma: no cover - cache is best effort
            log.debug("could not cache discovery: %s", exc)
        log.info(
            "Discovery finished in %.0f ms: %d provider(s), %d model(s), tier=%s",
            duration,
            len(statuses),
            len(registry.models),
            hardware.tier(),
        )
        return report

    def cached_report(self) -> Optional[DiscoveryReport]:
        """Offline snapshot from the last successful discovery (UI bootstrap)."""
        entry = self.config.cached_discovery()
        if not entry:
            return None
        snapshot = entry.get("snapshot") or {}
        return DiscoveryReport(
            hardware=self.hardware or detect_hardware(force=False),
            statuses=[],
            registry=ModelRegistry(hardware=self.hardware),
            duration_ms=float(snapshot.get("duration_ms") or 0.0),
            cached=True,
            started_at=str(snapshot.get("started_at") or entry.get("at") or utc_now_iso()),
        )


__all__ = ["DiscoveryEngine", "DiscoveryReport"]
