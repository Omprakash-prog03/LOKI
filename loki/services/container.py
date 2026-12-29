"""Dependency aware service container.

Startup order is computed from declared dependencies (Database → Logging →
Guardian → Provider Manager → Model → Memory → Tools → Interface).  A failing
optional service never blocks the rest of LOKI; a failing *required* service
marks its dependents as skipped and is reported in the diagnostics.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ..errors import ServiceError
from ..logging_setup import get_logger
from ..utils import utc_now_iso

log = get_logger("services.container")


@dataclass
class ServiceDefinition:
    name: str
    factory: Callable[["ServiceContainer"], Any]
    depends_on: tuple = ()
    required: bool = True
    description: str = ""
    health: Optional[Callable[[Any], bool]] = None


@dataclass
class ServiceState:
    name: str
    status: str = "pending"  # pending | starting | ready | failed | skipped | stopped
    error: Optional[str] = None
    duration_ms: float = 0.0
    started_at: Optional[str] = None
    instance: Any = None

    def to_dict(self, include_instance: bool = False) -> Dict[str, Any]:
        payload = {
            "name": self.name,
            "status": self.status,
            "error": self.error,
            "duration_ms": round(self.duration_ms, 2),
            "started_at": self.started_at,
        }
        if include_instance:
            payload["instance"] = type(self.instance).__name__ if self.instance is not None else None
        return payload


class ServiceContainer:
    """Registers, orders, starts, health-checks and stops LOKI services."""

    def __init__(self, event_bus: Any = None) -> None:
        self.event_bus = event_bus
        self._definitions: Dict[str, ServiceDefinition] = {}
        self._states: Dict[str, ServiceState] = {}
        self._order: List[str] = []
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    def register(
        self,
        name: str,
        factory: Callable[["ServiceContainer"], Any],
        depends_on: tuple = (),
        required: bool = True,
        description: str = "",
        health: Optional[Callable[[Any], bool]] = None,
    ) -> None:
        with self._lock:
            self._definitions[name] = ServiceDefinition(
                name=name,
                factory=factory,
                depends_on=tuple(depends_on),
                required=required,
                description=description,
                health=health,
            )
            self._states[name] = ServiceState(name=name)

    def has(self, name: str) -> bool:
        return name in self._definitions

    def started(self, name: str) -> bool:
        state = self._states.get(name)
        return bool(state and state.status == "ready")

    def get(self, name: str, default: Any = None) -> Any:
        state = self._states.get(name)
        if state is None or state.status != "ready":
            return default
        return state.instance

    def require(self, name: str) -> Any:
        instance = self.get(name)
        if instance is None:
            raise ServiceError("Required service is not running", service=name)
        return instance

    def state(self, name: str) -> Optional[ServiceState]:
        return self._states.get(name)

    # ------------------------------------------------------------------ #
    def resolve_order(self) -> List[str]:
        """Kahn topological sort with deterministic tie-breaking."""
        with self._lock:
            definitions = dict(self._definitions)
        remaining = {name: set(definition.depends_on) for name, definition in definitions.items()}
        for name, deps in remaining.items():
            unknown = deps - definitions.keys()
            if unknown:
                raise ServiceError(
                    "Service depends on unknown services",
                    service=name,
                    unknown=sorted(unknown),
                )
        order: List[str] = []
        while remaining:
            ready = sorted(name for name, deps in remaining.items() if not deps)
            if not ready:
                raise ServiceError(
                    "Circular service dependency detected", cycle=sorted(remaining)
                )
            for name in ready:
                order.append(name)
                remaining.pop(name)
            for deps in remaining.values():
                deps.difference_update(ready)
        return order

    # ------------------------------------------------------------------ #
    def start(self) -> Dict[str, Any]:
        started = time.monotonic()
        try:
            order = self.resolve_order()
        except ServiceError as exc:
            log.error("Cannot compute service order: %s", exc)
            return {"ok": False, "error": exc.message, "services": self.status()["services"]}
        with self._lock:
            self._order = order
        log.info("Service startup order: %s", " -> ".join(order))
        self._emit("services.order", {"order": order})

        for name in order:
            definition = self._definitions[name]
            state = self._states[name]
            failed_deps = [
                dep
                for dep in definition.depends_on
                if self._states.get(dep) is None or self._states[dep].status in {"failed", "skipped", "stopped"}
            ]
            if failed_deps:
                state.status = "skipped"
                state.error = f"dependency not available: {', '.join(sorted(failed_deps))}"
                log.warning("Skipping service %s (%s)", name, state.error)
                self._emit("services.skipped", {"service": name, "reason": state.error})
                continue
            state.status = "starting"
            state.started_at = utc_now_iso()
            step_started = time.monotonic()
            try:
                instance = definition.factory(self)
                state.instance = instance
                state.status = "ready"
                state.error = None
                log.info("Service %s ready", name)
                self._emit("services.ready", {"service": name})
            except Exception as exc:  # noqa: BLE001 - isolation by design
                state.status = "failed"
                state.error = f"{type(exc).__name__}: {exc}"
                state.instance = None
                log.error("Service %s failed to start: %s", name, state.error)
                self._emit(
                    "services.failed",
                    {"service": name, "error": state.error, "required": definition.required},
                )
            finally:
                state.duration_ms = (time.monotonic() - step_started) * 1000

        healthy = self.health_check()
        required_failed = [
            name
            for name, definition in self._definitions.items()
            if definition.required and self._states[name].status != "ready"
        ]
        return {
            "ok": not required_failed,
            "order": order,
            "duration_ms": (time.monotonic() - started) * 1000,
            "required_failed": required_failed,
            "health": healthy,
            "services": self.status()["services"],
        }

    # ------------------------------------------------------------------ #
    def health_check(self) -> Dict[str, Any]:
        report: Dict[str, Any] = {}
        for name, definition in self._definitions.items():
            state = self._states[name]
            if state.status != "ready":
                report[name] = {"healthy": False, "detail": state.status}
                continue
            if definition.health is None:
                report[name] = {"healthy": True, "detail": "no probe"}
                continue
            try:
                healthy = bool(definition.health(state.instance))
                report[name] = {"healthy": healthy, "detail": "probe ok" if healthy else "probe failed"}
            except Exception as exc:  # noqa: BLE001
                report[name] = {"healthy": False, "detail": f"{type(exc).__name__}: {exc}"}
        return report

    def unhealthy(self) -> List[str]:
        return [name for name, entry in self.health_check().items() if not entry["healthy"]]

    # ------------------------------------------------------------------ #
    def stop(self) -> Dict[str, Any]:
        stopped: List[str] = []
        failed: List[str] = []
        for name in reversed(self._order or list(self._definitions)):
            state = self._states.get(name)
            if state is None or state.instance is None:
                continue
            instance = state.instance
            try:
                shutdown = getattr(instance, "shutdown", None) or getattr(instance, "stop", None)
                if callable(shutdown):
                    shutdown()
                stopped.append(name)
            except Exception as exc:  # noqa: BLE001 - shutdown must continue
                log.warning("Service %s failed to shut down: %s", name, exc)
                failed.append(name)
            finally:
                state.status = "stopped"
                state.instance = None
        return {"stopped": stopped, "failed": failed}

    # ------------------------------------------------------------------ #
    def status(self) -> Dict[str, Any]:
        services = [
            self._states[name].to_dict()
            for name in (self._order or list(self._definitions))
            if name in self._states
        ]
        ready = [entry for entry in services if entry["status"] == "ready"]
        failed = [entry for entry in services if entry["status"] == "failed"]
        return {
            "total": len(services),
            "ready": len(ready),
            "failed": len(failed),
            "skipped": len([entry for entry in services if entry["status"] == "skipped"]),
            "services": services,
            "order": list(self._order),
        }

    # ------------------------------------------------------------------ #
    def _emit(self, kind: str, payload: Dict[str, Any]) -> None:
        if self.event_bus is None:
            return
        try:
            self.event_bus.publish(kind, payload)
        except Exception:  # pragma: no cover
            pass


__all__ = ["ServiceContainer", "ServiceDefinition", "ServiceState"]
