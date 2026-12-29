"""Startup self-diagnostics.

Every check returns a real result measured at runtime.  Nothing here reports a
hardcoded success: if the database fails its integrity check, or inference does
not respond, the report says so.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..logging_setup import get_logger
from ..utils import human_bytes, utc_now_iso
from ..version import __version__

log = get_logger("services.diagnostics")

PASSED = "PASSED"
FAILED = "FAILED"
WARNING = "WARN"
SKIPPED = "SKIP"


@dataclass
class CheckResult:
    name: str
    status: str
    detail: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0
    required: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "data": self.data,
            "duration_ms": round(self.duration_ms, 2),
            "required": self.required,
        }


class StartupDiagnostics:
    """Runs the startup checklist and produces the LOKI initialization report."""

    def __init__(self, components: Dict[str, Any]) -> None:
        self.components = components

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _get(self, name: str, default: Any = None) -> Any:
        return self.components.get(name, default)

    def _check(self, name: str, func: Callable[[], tuple], required: bool = False) -> CheckResult:
        started = time.monotonic()
        try:
            status, detail, data = func()
        except Exception as exc:  # noqa: BLE001 - a check must never crash the report
            status, detail, data = FAILED, f"{type(exc).__name__}: {exc}", {}
        return CheckResult(
            name=name,
            status=status,
            detail=detail,
            data=data or {},
            duration_ms=(time.monotonic() - started) * 1000,
            required=required,
        )

    # ------------------------------------------------------------------ #
    # individual checks
    # ------------------------------------------------------------------ #
    def check_application(self) -> tuple:
        config = self._get("config")
        paths = self._get("paths")
        return (
            PASSED,
            f"LOKI {__version__}",
            {
                "version": __version__,
                "home": str(paths.root) if paths else None,
                "first_run_completed": bool(config.get("first_run_completed")) if config else None,
                "operating_profile": config.operating_profile if config else None,
                "python": self._get("python_version"),
            },
        )

    def check_hardware(self) -> tuple:
        hardware = self._get("hardware")
        if hardware is None:
            return FAILED, "hardware profile unavailable", {}
        data = hardware.to_dict()
        return (
            PASSED,
            f"{hardware.os_name} · {hardware.cpu_threads} threads · "
            f"{human_bytes(hardware.total_ram_bytes)} RAM · {len(hardware.gpus)} GPU",
            {
                "tier": hardware.tier(),
                "acceleration": hardware.acceleration,
                "inference_budget": human_bytes(hardware.inference_budget_bytes()),
                "profile": data,
            },
        )

    def check_discovery(self) -> tuple:
        report = self._get("discovery")
        if report is None:
            return WARNING, "discovery has not run yet", {}
        summary = report.summary()
        if summary["providers_running"] == 0 and summary["providers_installed"] == 0:
            return WARNING, "no AI runtime detected on this computer", summary
        status = PASSED if summary["providers_running"] else WARNING
        return (
            status,
            f"{summary['providers_running']} running, {summary['providers_installed']} installed, "
            f"{summary['models_total']} model(s)",
            summary,
        )

    def check_runtime(self) -> tuple:
        runtime = self._get("runtime")
        if runtime is None:
            return FAILED, "runtime manager unavailable", {}, 
        status = runtime.status()
        active = status.get("active")
        if not active:
            return (
                WARNING,
                "no active AI runtime (LOKI runs without an AI backend)",
                {"supervised": status.get("supervised_processes", [])},
            )
        provider = self._get("providers")
        adapter = provider.get(active["provider"]) if provider else None
        healthy = False
        detail = "provider unavailable"
        if adapter is not None:
            try:
                report = adapter.health()
                healthy = report.healthy
                detail = report.detail
            except Exception as exc:  # noqa: BLE001
                detail = str(exc)
        supervised = [
            entry
            for entry in status.get("supervised_processes", [])
            if entry.get("name") == active["provider"]
        ]
        return (
            PASSED if healthy else FAILED,
            f"{active['provider']} at {active.get('endpoint')} ({detail})",
            {
                "endpoint": active.get("endpoint"),
                "managed_by_loki": bool(supervised),
                "supervised": supervised,
            },
        )

    def check_active_model(self) -> tuple:
        runtime = self._get("runtime")
        if runtime is None:
            return FAILED, "runtime manager unavailable", {}
        status = runtime.status()
        active = status.get("active")
        if not active:
            return SKIPPED, "no active model", {}
        return (
            PASSED,
            f"{active['model']} via {active['provider']}",
            {
                "key": active.get("key"),
                "in_use": status.get("in_use"),
                "since": active.get("started_at"),
            },
        )

    def check_model_initialization(self) -> tuple:
        runtime = self._get("runtime")
        if runtime is None:
            return FAILED, "runtime manager unavailable", {}
        lifecycle = runtime.lifecycle
        if lifecycle is None:
            return SKIPPED, "no model initialisation attempted", {}
        state = lifecycle.state
        events = [event.state for event in lifecycle.events]
        if state == "ACTIVE":
            return PASSED, f"lifecycle reached ACTIVE in {len(events)} steps", {
                "states": events,
                "events": [event.to_dict() for event in lifecycle.events],
            }
        return WARNING, f"lifecycle ended in {state}", {"states": events}

    def check_inference(self, live: bool = True, timeout: float = 45.0) -> tuple:
        runtime = self._get("runtime")
        if runtime is None:
            return FAILED, "runtime manager unavailable", {}
        if not runtime.is_ready:
            return SKIPPED, "no active model to test", {}
        if not live:
            return SKIPPED, "live inference test disabled", {}
        adapter = runtime.active_adapter
        model = runtime.active
        if adapter is None or model is None:  # pragma: no cover - guarded above
            return SKIPPED, "no active model", {}
        test = adapter.test_inference(model.model_id, timeout=timeout)
        if test.passed:
            return (
                PASSED,
                f"model replied in {test.latency_ms:.0f} ms",
                test.to_dict(),
            )
        return FAILED, test.error or "inference test failed", test.to_dict()

    def check_database(self) -> tuple:
        database = self._get("database")
        if database is None:
            return FAILED, "database service unavailable", {}
        integrity = database.integrity_check()
        stats = database.stats()
        if integrity.get("ok"):
            return (
                PASSED,
                f"{integrity.get('integrity')} · schema v{integrity.get('schema_version')} · "
                f"FTS5 {'on' if integrity.get('fts5') else 'off'}",
                {**integrity, "stats": stats},
            )
        return FAILED, f"integrity check failed: {integrity.get('integrity')}", integrity

    def check_memory(self) -> tuple:
        memory = self._get("memory")
        if memory is None:
            return FAILED, "memory engine unavailable", {}
        stats = memory.stats()
        try:
            results = memory.recall("LOKI startup diagnostic", limit=1)
            probe_detail = f"{len(results)} recall hit(s)"
        except Exception as exc:  # noqa: BLE001
            return FAILED, f"memory recall failed: {exc}", stats
        return PASSED, f"{stats['items']} item(s) · {probe_detail}", stats

    def check_guardian(self) -> tuple:
        guardian = self._get("guardian")
        if guardian is None:
            return FAILED, "guardian unavailable", {}
        status = guardian.status()
        return (
            PASSED,
            f"mode={status['mode']} · cloud={'allowed' if status['cloud_allowed'] else 'blocked'}",
            status,
        )

    def check_audit(self) -> tuple:
        audit = self._get("audit")
        if audit is None:
            return FAILED, "audit logger unavailable", {}
        chain = audit.verify_chain()
        stats = audit.stats()
        if not chain.get("ok"):
            return FAILED, f"audit chain broken at entry {chain.get('broken_at_id')}", {**chain, **stats}
        return (
            PASSED,
            f"{stats['entries']} entries · chain verified ({chain['checked']})",
            {**stats, "chain": chain},
        )

    def check_rea(self) -> tuple:
        rea = self._get("rea")
        if rea is None:
            return SKIPPED, "REA engine unavailable", {}
        status = rea.status()
        if not status.get("enabled"):
            return SKIPPED, "REA disabled in configuration", status
        return PASSED, "REA ready", status

    def check_background(self) -> tuple:
        background = self._get("background")
        if background is None:
            return SKIPPED, "background manager unavailable", {}
        status = background.status()
        if not status.get("running"):
            return WARNING, "background services not running", status
        return PASSED, f"{status['job_count']} job(s) scheduled", status

    def check_communication(self) -> tuple:
        hub = self._get("websocket")
        phone = self._get("phone")
        server = self._get("server")
        details: Dict[str, Any] = {}
        if server is not None:
            details["server"] = server.status()
        if hub is not None:
            details["websocket"] = hub.stats()
        if phone is not None:
            details["phone"] = phone.status()
        if server is None:
            return SKIPPED, "web server not started yet", details
        server_status = details.get("server", {})
        if server_status.get("disabled"):
            return SKIPPED, "web interface disabled (headless mode)", details
        if not server_status.get("running"):
            return WARNING, "communication server not running", details
        connections = details.get("websocket", {}).get("connections", 0)
        paired = details.get("phone", {}).get("paired_devices", 0)
        return (
            PASSED,
            f"listening on {server_status.get('host')}:{server_status.get('port')} · "
            f"{connections} live connection(s) · {paired} paired device(s)",
            details,
        )

    def check_interface(self) -> tuple:
        paths = self._get("paths")
        if paths is None:
            return SKIPPED, "paths unavailable", {}
        static = Path(paths.static_dir)
        required = ["index.html", "app.js", "styles.css"]
        missing = [name for name in required if not (static / name).exists()]
        if missing:
            return FAILED, f"missing UI assets: {', '.join(missing)}", {"static_dir": str(static)}
        return PASSED, "UI assets present", {"static_dir": str(static), "files": required}

    # ------------------------------------------------------------------ #
    def run(self, live_inference: bool = True) -> Dict[str, Any]:
        started = time.monotonic()
        checks = [
            self._check("Application", self.check_application, required=True),
            self._check("Hardware Detection", self.check_hardware, required=True),
            self._check("Provider Discovery", self.check_discovery),
            self._check("AI Runtime", self.check_runtime),
            self._check("Active Model", self.check_active_model),
            self._check("Model Initialization", self.check_model_initialization),
            self._check("Inference Test", lambda: self.check_inference(live=live_inference)),
            self._check("Database", self.check_database, required=True),
            self._check("Memory System", self.check_memory),
            self._check("Guardian", self.check_guardian, required=True),
            self._check("Audit Log", self.check_audit),
            self._check("REA", self.check_rea),
            self._check("Background Services", self.check_background),
            self._check("Communication Service", self.check_communication),
            self._check("Interface", self.check_interface),
        ]
        required_failed = [check.name for check in checks if check.required and check.status == FAILED]
        model_ready = self._get("runtime") is not None and self._get("runtime").is_ready
        failures = [check.name for check in checks if check.status == FAILED]

        if required_failed:
            system_status = "OFFLINE"
        elif model_ready and not failures:
            system_status = "OPERATIONAL"
        elif failures:
            system_status = "DEGRADED"
        else:
            system_status = "DEGRADED" if not model_ready else "OPERATIONAL"

        report = {
            "at": utc_now_iso(),
            "version": __version__,
            "system_status": system_status,
            "model_ready": model_ready,
            "duration_ms": (time.monotonic() - started) * 1000,
            "checks": [check.to_dict() for check in checks],
            "required_failed": required_failed,
            "failures": failures,
            "provider": (self._get("runtime").active.provider if model_ready else None),
            "model": (self._get("runtime").active.model_id if model_ready else None),
        }
        report["text"] = render_report(report)
        log.info("Startup diagnostics: %s (%d checks)", system_status, len(checks))
        return report


def render_report(report: Dict[str, Any]) -> str:
    """Human readable report in the LOKI startup format."""
    lines = ["LOKI INITIALIZATION REPORT", "=" * 26]
    label_map = {
        "Application": "Application",
        "Hardware Detection": "Hardware Detection",
        "Provider Discovery": "Provider Discovery",
        "AI Runtime": "AI Runtime",
        "Active Model": "Active Model",
        "Model Initialization": "Model Initialization",
        "Inference Test": "Inference Test",
        "Database": "Database",
        "Memory System": "Memory System",
        "Guardian": "Guardian",
        "Audit Log": "Audit Log",
        "REA": "REA",
        "Background Services": "Background Services",
        "Communication Service": "Communication Service",
        "Interface": "UI",
    }
    for check in report.get("checks", []):
        label = label_map.get(check["name"], check["name"])
        status = check["status"]
        if check["name"] == "Active Model" and status == PASSED:
            status = "READY"
        elif check["name"] == "Database" and status == PASSED:
            status = "READY"
        elif check["name"] == "Memory System" and status == PASSED:
            status = "READY"
        elif check["name"] == "Guardian" and status == PASSED:
            status = "ACTIVE"
        elif check["name"] == "AI Runtime" and status == PASSED:
            status = "READY"
        elif check["name"] == "REA" and status == PASSED:
            status = "READY"
        elif check["name"] == "Communication Service" and status == PASSED:
            status = "READY"
        detail = f"  ({check['detail']})" if check.get("detail") and status not in (PASSED, "READY") else ""
        lines.append(f"{label + ':':<26}{status}{detail}")
    lines.append("")
    lines.append(f"SYSTEM STATUS: {report.get('system_status', 'UNKNOWN')}")
    if report.get("failures"):
        lines.append(f"ATTENTION: {', '.join(report['failures'])}")
    return "\n".join(lines)


__all__ = [
    "StartupDiagnostics",
    "CheckResult",
    "render_report",
    "PASSED",
    "FAILED",
    "WARNING",
    "SKIPPED",
]
