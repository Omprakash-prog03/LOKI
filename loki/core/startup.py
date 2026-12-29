"""Startup orchestration: the real, observable first-launch experience.

Each UI step corresponds to work that actually happened.  The tracker reports
timings and errors, and the orchestrator never invents progress.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

from ..logging_setup import get_logger
from ..runtime.lifecycle import (
    ACTIVE,
    ERROR as LIFECYCLE_ERROR,
    INFERENCE_TESTING,
    MODEL_LOADING,
    MODEL_READY,
    RUNTIME_READY,
    RUNTIME_STARTING,
    VALIDATING,
)
from ..utils import utc_now_iso
from ..version import __version__

log = get_logger("core.startup")

STEPS: List[Dict[str, Any]] = [
    {"key": "hardware", "label": "Scanning hardware", "weight": 0.07},
    {"key": "discovery", "label": "Discovering AI providers", "weight": 0.18},
    {"key": "models", "label": "Finding installed models", "weight": 0.12},
    {"key": "compatibility", "label": "Checking compatibility", "weight": 0.10},
    {"key": "runtime", "label": "Starting inference service", "weight": 0.13},
    {"key": "model", "label": "Initializing model", "weight": 0.14},
    {"key": "inference", "label": "Testing inference", "weight": 0.10},
    {"key": "services", "label": "Initializing LOKI services", "weight": 0.11},
    {"key": "diagnostics", "label": "Completing diagnostics", "weight": 0.05},
]

_STEP_INDEX = {step["key"]: index for index, step in enumerate(STEPS)}


class ProgressTracker:
    """Tracks the nine startup steps and publishes progress events."""

    def __init__(self, event_bus: Any = None, on_update: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        self.event_bus = event_bus
        self.on_update = on_update
        self.states: Dict[str, Dict[str, Any]] = {
            step["key"]: {
                "key": step["key"],
                "label": step["label"],
                "weight": step["weight"],
                "status": "pending",
                "detail": "",
                "error": None,
                "started_at": None,
                "finished_at": None,
                "duration_ms": None,
            }
            for step in STEPS
        }
        self.current: Optional[str] = None
        self.order: List[str] = [step["key"] for step in STEPS]

    # ------------------------------------------------------------------ #
    def _emit(self, event: str = "startup.progress") -> None:
        payload = self.snapshot()
        if self.event_bus is not None:
            try:
                self.event_bus.publish(event, payload)
            except Exception:  # pragma: no cover
                pass
        if self.on_update is not None:
            try:
                self.on_update(payload)
            except Exception:  # pragma: no cover
                pass

    def start(self, key: str, detail: str = "") -> None:
        state = self.states.get(key)
        if state is None:
            return
        if state["status"] in {"done", "skipped"}:
            return
        state["status"] = "running"
        state["detail"] = detail
        state["started_at"] = utc_now_iso()
        self.current = key
        self._emit("startup.step")

    def update(self, detail: str) -> None:
        if self.current:
            self.states[self.current]["detail"] = detail
            self._emit("startup.step")

    def complete(self, key: str, detail: str = "") -> None:
        state = self.states.get(key)
        if state is None or state["status"] == "done":
            return
        state["status"] = "done"
        if detail:
            state["detail"] = detail
        state["finished_at"] = utc_now_iso()
        if state["started_at"]:
            try:
                import datetime

                started = datetime.datetime.fromisoformat(state["started_at"])
                finished = datetime.datetime.fromisoformat(state["finished_at"])
                state["duration_ms"] = (finished - started).total_seconds() * 1000
            except ValueError:  # pragma: no cover
                state["duration_ms"] = None
        if self.current == key:
            self.current = None
        self._emit("startup.step")

    def fail(self, key: str, error: str) -> None:
        state = self.states.get(key)
        if state is None:
            return
        state["status"] = "failed"
        state["error"] = error
        state["finished_at"] = utc_now_iso()
        if self.current == key:
            self.current = None
        self._emit("startup.step")

    def skip(self, key: str, reason: str) -> None:
        state = self.states.get(key)
        if state is None or state["status"] in {"done", "failed"}:
            return
        state["status"] = "skipped"
        state["detail"] = reason
        state["finished_at"] = utc_now_iso()
        if self.current == key:
            self.current = None
        self._emit("startup.step")

    # ------------------------------------------------------------------ #
    def overall(self) -> float:
        total = sum(state["weight"] for state in self.states.values()) or 1.0
        done = 0.0
        for state in self.states.values():
            if state["status"] in {"done", "skipped"}:
                done += state["weight"]
            elif state["status"] == "running":
                done += state["weight"] * 0.5
        return round(min(1.0, done / total), 4)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "at": utc_now_iso(),
            "progress": self.overall(),
            "current": self.current,
            "steps": [self.states[key] for key in self.order],
            "complete": all(
                state["status"] in {"done", "skipped", "failed"}
                for state in self.states.values()
            ),
        }


class StartupOrchestrator:
    """Drives the complete startup sequence for first and subsequent launches."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.last_tracker: Optional[ProgressTracker] = None

    # ------------------------------------------------------------------ #
    def run(
        self,
        first_run: Optional[bool] = None,
        deep: Optional[bool] = None,
        live_inference: bool = True,
        progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        app = self.app
        started = time.monotonic()
        config = app.config
        first = (not config.get("first_run_completed", False)) if first_run is None else bool(first_run)
        deep = first if deep is None else bool(deep)
        tracker = ProgressTracker(app.event_bus, on_update=progress)
        self.last_tracker = tracker
        log.info(
            "Starting LOKI %s (%s launch, deep discovery=%s)",
            __version__,
            "first" if first else "subsequent",
            deep,
        )

        # 1 -- hardware -----------------------------------------------------
        tracker.start("hardware", "reading CPU, memory and GPU capabilities")
        hardware = app.ensure_hardware(force=first)
        tracker.complete(
            "hardware",
            f"{hardware.os_name} · {hardware.cpu_threads} threads · "
            f"{hardware.available_ram_gb or 0:.1f}/{hardware.total_ram_gb or 0:.1f} GB RAM · "
            f"{len(hardware.gpus)} GPU · tier {hardware.tier()}",
        )

        # 2 -- provider discovery ------------------------------------------
        tracker.start("discovery", "probing installed and running inference engines")
        try:
            report = app.discover(deep=deep, use_cache=not first)
        except Exception as exc:  # noqa: BLE001 - discovery must not stop startup
            log.exception("Discovery failed")
            tracker.fail("discovery", f"{type(exc).__name__}: {exc}")
            report = app.discovery.last_report
        if report is not None:
            summary = report.summary()
            tracker.complete(
                "discovery",
                f"{summary['providers_running']} running / {summary['providers_installed']} installed "
                f"provider(s) in {summary['duration_ms']:.0f} ms",
            )
        else:
            tracker.skip("discovery", "discovery produced no report")

        # 3 -- models -------------------------------------------------------
        tracker.start("models", "reading model catalogues")
        model_count = len(report.registry.models) if report is not None else 0
        usable = len(report.registry.usable()) if report is not None else 0
        tracker.complete(
            "models",
            f"{model_count} model(s) discovered ({usable} usable on this hardware)",
        )

        # 4-7 -- selection, runtime, load, inference ------------------------
        tracker.start("compatibility", "evaluating hardware compatibility and profiles")
        outcome = app.initialize_model(report, progress=self._runtime_progress(tracker))
        initialization = outcome.to_dict()
        if outcome.ok:
            if tracker.states["compatibility"]["status"] != "done":
                tracker.complete("compatibility", outcome.reason)
            for key in ("runtime", "model", "inference"):
                if tracker.states[key]["status"] != "done":
                    tracker.complete(key, self._step_detail(key, outcome))
            app.event_bus.publish(
                "startup.model_ready",
                {
                    "provider": outcome.provider,
                    "model": outcome.model,
                    "endpoint": outcome.endpoint,
                },
            )
        else:
            reason = outcome.reason or "no compatible model available"
            current = tracker.current
            if outcome.status == "no_model":
                if tracker.states["compatibility"]["status"] not in {"done", "failed"}:
                    tracker.fail("compatibility", reason)
                for key in ("runtime", "model", "inference"):
                    tracker.skip(key, "no compatible model to initialize")
            else:
                failed_step = current if current in {"compatibility", "runtime", "model", "inference"} else "model"
                tracker.fail(failed_step, reason)
                for key in ("runtime", "model", "inference"):
                    if tracker.states[key]["status"] == "pending":
                        tracker.skip(key, "initialization failed for every candidate")
            log.warning("Model initialization incomplete: %s", reason)

        # 8 -- internal services -------------------------------------------
        tracker.start("services", "starting database, guardian, memory, tools and interfaces")
        try:
            services = app.start_services()
            summary = app.container.status()
            if services.get("ok"):
                tracker.complete(
                    "services",
                    f"{summary.get('ready', 0)}/{summary.get('total', 0)} service(s) ready",
                )
            else:
                failed = [
                    entry["name"]
                    for entry in summary.get("services", [])
                    if entry.get("status") == "failed"
                ]
                tracker.fail("services", f"services failed: {', '.join(failed) or 'unknown'}")
        except Exception as exc:  # noqa: BLE001
            log.exception("Service startup failed")
            tracker.fail("services", f"{type(exc).__name__}: {exc}")

        # 9 -- diagnostics --------------------------------------------------
        tracker.start("diagnostics", "running the startup diagnostic report")
        report_payload = app.run_diagnostics(live_inference=live_inference)
        tracker.complete("diagnostics", f"system status: {report_payload['system_status']}")
        app.startup_report = report_payload
        app.initialization = initialization

        try:
            config.record_startup(report_payload)
        except Exception as exc:  # pragma: no cover - config write is best effort
            log.warning("Could not record the startup report: %s", exc)

        if report_payload["system_status"] == "OPERATIONAL":
            app.notifications.notify(
                "success",
                "LOKI is operational",
                f"Model: {report_payload.get('model')} via {report_payload.get('provider')}",
            )
        elif report_payload["system_status"] == "DEGRADED":
            app.notifications.notify(
                "warning",
                "LOKI started in degraded mode",
                outcome.reason or "No AI model is active; open AI SYSTEM to finish the setup.",
            )
        else:
            app.notifications.notify(
                "error",
                "LOKI startup needs attention",
                "; ".join(report_payload.get("failures", [])) or "See diagnostics.",
            )

        payload = {
            "ok": bool(outcome.ok) and report_payload["system_status"] != "OFFLINE",
            "first_run": first,
            "services": app.container.status(),
            "system_status": report_payload["system_status"],
            "model_ready": report_payload["model_ready"],
            "initialization": initialization,
            "discovery": report.to_dict() if report is not None else None,
            "diagnostics": report_payload,
            "steps": tracker.snapshot()["steps"],
            "progress": tracker.snapshot()["progress"],
            "duration_ms": (time.monotonic() - started) * 1000,
            "version": __version__,
            "started_at": utc_now_iso(),
        }
        app.event_bus.publish("startup.complete", {
            "ok": payload["ok"],
            "system_status": payload["system_status"],
            "first_run": first,
        })
        log.info(
            "Startup finished in %.0f ms — status=%s model_ready=%s",
            payload["duration_ms"],
            payload["system_status"],
            payload["model_ready"],
        )
        return payload

    # ------------------------------------------------------------------ #
    def _runtime_progress(self, tracker: ProgressTracker) -> Callable[[str, str, float], None]:
        def callback(state: str, detail: str, fraction: float) -> None:
            if state == VALIDATING:
                tracker.start("compatibility", detail)
            elif state == RUNTIME_STARTING:
                tracker.complete("compatibility", "hardware compatibility confirmed")
                tracker.start("runtime", detail)
            elif state == RUNTIME_READY:
                tracker.complete("runtime", "inference service is responding")
            elif state == MODEL_LOADING:
                if tracker.states["runtime"]["status"] == "pending":
                    tracker.start("runtime", detail)
                tracker.complete("runtime", detail)
                tracker.start("model", detail)
            elif state == MODEL_READY:
                tracker.update("model reported ready")
            elif state == INFERENCE_TESTING:
                if tracker.states["model"]["status"] != "done":
                    tracker.complete("model", "model loaded into memory")
                tracker.start("inference", detail)
            elif state == ACTIVE:
                if tracker.states["inference"]["status"] != "done":
                    tracker.complete("inference", detail)
            elif state in {LIFECYCLE_ERROR}:
                key = tracker.current or "model"
                tracker.fail(key, detail)

        return callback

    @staticmethod
    def _step_detail(key: str, outcome: Any) -> str:
        if key == "runtime":
            return f"{outcome.provider} ready at {outcome.endpoint}"
        if key == "model":
            return f"{outcome.model} loaded"
        if key == "inference":
            if outcome.inference and outcome.inference.latency_ms:
                return f"verified in {outcome.inference.latency_ms:.0f} ms"
            return "inference verified"
        return ""


__all__ = ["StartupOrchestrator", "ProgressTracker", "STEPS"]
