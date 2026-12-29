"""LOKI application controller.

Wires the whole system together: configuration → logging → database → audit →
Guardian → providers → discovery → runtime → memory → tools → REA → assistant →
background services → web/WebSocket interface.  Startup is orchestrated by
:class:`loki.core.startup.StartupOrchestrator`; everything here is real work, no
simulation.
"""

from __future__ import annotations

import os
import platform
import signal
import threading
import time
from typing import Any, Dict, Iterator, List, Optional

from ..config import Config, get_config
from ..discovery.engine import DiscoveryEngine, DiscoveryReport
from ..errors import LokiError
from ..hardware.detect import HardwareProfile, detect_hardware
from ..logging_setup import configure_logging, get_logger
from ..paths import LokiPaths, loki_paths
from ..providers.registry import build_registry
from ..runtime.manager import InitializationOutcome, RuntimeManager
from ..runtime.supervisor import ProcessSupervisor
from .assistant import AssistantService
from ..services.audit import AuditLogger
from ..services.background import BackgroundServiceManager
from ..services.container import ServiceContainer
from ..services.conversations import ConversationManager
from ..services.database import Database
from ..services.diagnostics import StartupDiagnostics
from ..services.guardian import Guardian
from ..services.memory import MemoryEngine
from ..services.notifications import NotificationService
from ..services.phone import PhoneCommunicationService
from ..services.rea import ReaEngine
from ..services.tools import ToolRegistry
from ..services.websocket import WebSocketHub
from ..utils import human_bytes, utc_now_iso
from ..version import CODENAME, __version__
from .events import EventBus
from .startup import StartupOrchestrator

log = get_logger("core.app")


class LokiApplication:
    """The running LOKI instance."""

    def __init__(
        self,
        paths: Optional[LokiPaths] = None,
        config: Optional[Config] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        open_browser: Optional[bool] = None,
        api_token: Optional[str] = None,
        allowed_origins: Optional[List[str]] = None,
    ) -> None:
        self.paths = (paths or loki_paths()).ensure()
        self.config = config or get_config(self.paths)
        self.logger = configure_logging(self.paths)
        self.event_bus = EventBus()
        self.container = ServiceContainer(self.event_bus)
        self.started_at = utc_now_iso()
        self._started_monotonic = time.monotonic()
        self.host = host or str(self.config.get("server.host", "127.0.0.1"))
        self.port = int(port if port is not None else self.config.get("server.port", 8765))
        self.open_browser = (
            bool(open_browser)
            if open_browser is not None
            else bool(self.config.get("server.open_browser", True))
        )

        # Core objects (created in bootstrap()).
        self.hardware: Optional[HardwareProfile] = None
        self.supervisor: Optional[ProcessSupervisor] = None
        self.providers: Any = None
        self.discovery_engine: Optional[DiscoveryEngine] = None
        self.runtime: Optional[RuntimeManager] = None
        self.server: Any = None

        self.hub = WebSocketHub()
        self.api: Any = None
        self.startup = StartupOrchestrator(self)
        self.startup_report: Optional[Dict[str, Any]] = None
        self.initialization: Optional[Dict[str, Any]] = None
        self.services_started = False
        self.enable_interface = True
        # When set, every data-bearing API route requires this bearer token.
        # The engine daemon always sets it; `loki run` on a dev machine may not.
        self.api_token: str = api_token or ""
        # Set by the engine daemon: after a graceful shutdown the process exits.
        self.exit_process_on_shutdown: bool = False
        self.mode: str = "app"
        self.allowed_origins: List[str] = list(allowed_origins or [])
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False
        self._event_forwarder_installed = False

        self.bootstrap_core()
        self.build_container()

    # ------------------------------------------------------------------ #
    # bootstrap
    # ------------------------------------------------------------------ #
    def bootstrap_core(self) -> None:
        """Create the objects needed by discovery and the runtime manager."""
        log.info("Booting LOKI %s (%s) — home=%s", __version__, CODENAME, self.paths.root)
        self.hardware = self.ensure_hardware(force=False)
        self.supervisor = ProcessSupervisor(self.paths)
        self.providers = build_registry(
            config=self.config,
            paths=self.paths,
            hardware=self.hardware,
            supervisor=self.supervisor,
        )
        self.discovery_engine = DiscoveryEngine(self.providers, self.hardware, self.config)
        self.runtime = RuntimeManager(
            config=self.config,
            paths=self.paths,
            providers=self.providers,
            discovery=self.discovery_engine,
            supervisor=self.supervisor,
            hardware=self.hardware,
            event_bus=self.event_bus,
        )
        self._install_event_forwarder()
        self._write_pid_file()

    def ensure_hardware(self, force: bool = False) -> HardwareProfile:
        if self.hardware is not None and not force:
            return self.hardware
        if not force:
            cached = self.config.cached_hardware()
            if cached is not None:
                try:
                    age = _age_seconds(cached.get("at"))
                    if age is not None and age < 6 * 3600:
                        # Cheap refresh of volatile numbers; keep the cached layout.
                        profile = detect_hardware(force=False)
                        self.hardware = profile
                        return profile
                except Exception:  # noqa: BLE001 - cache is advisory
                    pass
        profile = detect_hardware(force=force)
        self.hardware = profile
        if self.runtime is not None:
            self.runtime.hardware = profile
            self.runtime.resources.hardware = profile
        if self.providers is not None:
            self.providers.hardware = profile
        try:
            self.config.cache_hardware(profile.to_dict())
        except Exception as exc:  # pragma: no cover
            log.debug("Could not cache the hardware profile: %s", exc)
        return profile

    # ------------------------------------------------------------------ #
    # container wiring
    # ------------------------------------------------------------------ #
    def build_container(self) -> None:
        register = self.container.register

        def database_factory(_container: ServiceContainer) -> Database:
            return Database(self.paths)

        def database_health(db: Database) -> bool:
            return bool(db.integrity_check().get("ok"))

        register("database", database_factory, description="SQLite store with FTS5", health=database_health)

        def audit_factory(container: ServiceContainer) -> AuditLogger:
            return AuditLogger(container.require("database"), self.paths)

        register("audit", audit_factory, depends_on=("database",), description="hash chained audit log")

        def guardian_factory(container: ServiceContainer) -> Guardian:
            return Guardian(self.config, self.paths, audit=container.require("audit"))

        register("guardian", guardian_factory, depends_on=("audit",), description="security policy engine")

        def notifications_factory(container: ServiceContainer) -> NotificationService:
            return NotificationService(container.require("database"))

        register("notifications", notifications_factory, depends_on=("database",))

        def memory_factory(container: ServiceContainer) -> MemoryEngine:
            return MemoryEngine(
                container.require("database"), self.config, embedder=self._embed_via_runtime
            )

        register("memory", memory_factory, depends_on=("database",), description="memory engine")

        def conversations_factory(container: ServiceContainer) -> ConversationManager:
            return ConversationManager(container.require("database"), self.config)

        register("conversations", conversations_factory, depends_on=("database",))

        def tools_factory(container: ServiceContainer) -> ToolRegistry:
            return ToolRegistry(
                config=self.config,
                guardian=container.require("guardian"),
                memory=container.require("memory"),
                runtime=self.runtime,
                conversations=container.require("conversations"),
                hardware=self.hardware,
                paths=self.paths,
                notifications=container.require("notifications"),
                audit=container.require("audit"),
            )

        register(
            "tools",
            tools_factory,
            depends_on=("guardian", "memory", "conversations", "notifications"),
            description="tool registry",
        )

        def rea_factory(container: ServiceContainer) -> ReaEngine:
            return ReaEngine(
                database=container.require("database"),
                tools=container.require("tools"),
                config=self.config,
                audit=container.require("audit"),
                runtime=self.runtime,
                notifications=container.require("notifications"),
            )

        register("rea", rea_factory, depends_on=("tools", "audit"), description="reasoning & execution agent")

        def assistant_factory(container: ServiceContainer) -> AssistantService:
            return AssistantService(
                config=self.config,
                conversations=container.require("conversations"),
                memory=container.require("memory"),
                tools=container.require("tools"),
                runtime=self.runtime,
                rea=container.require("rea"),
                guardian=container.require("guardian"),
                audit=container.require("audit"),
                notifications=container.require("notifications"),
                hardware=self.hardware,
            )

        register(
            "assistant",
            assistant_factory,
            depends_on=("conversations", "memory", "tools", "rea"),
            description="conversation pipeline",
        )

        def websocket_factory(_container: ServiceContainer) -> WebSocketHub:
            return self.hub

        register("websocket", websocket_factory, description="WebSocket hub")

        def phone_factory(container: ServiceContainer) -> PhoneCommunicationService:
            def handle(payload: Dict[str, Any]) -> Dict[str, Any]:
                assistant = container.get("assistant")
                if assistant is None:
                    raise LokiError("Assistant service is not available")
                return assistant.handle_phone_message(payload)

            return PhoneCommunicationService(
                database=container.require("database"),
                config=self.config,
                guardian=container.require("guardian"),
                conversations=container.require("conversations"),
                notifications=container.require("notifications"),
                hub=container.require("websocket"),
                message_handler=handle,
                status_provider=lambda: self.status(include_models=False),
            )

        register(
            "phone",
            phone_factory,
            depends_on=("database", "guardian", "conversations", "notifications", "websocket"),
            description="phone companion service",
            required=False,
        )

        def background_factory(container: ServiceContainer) -> BackgroundServiceManager:
            manager = BackgroundServiceManager(self.event_bus, tick=1.0)
            monitor_interval = float(self.config.get("services.monitor_interval_seconds", 30) or 30)
            manager.register(
                "runtime-monitor",
                self._job_runtime_monitor,
                interval=monitor_interval,
                run_immediately=True,
            )
            manager.register(
                "memory-maintenance", self._job_memory_maintenance, interval=600
            )
            manager.register(
                "discovery-refresh", self._job_discovery_refresh, interval=900
            )
            manager.register(
                "notification-cleanup", self._job_notification_cleanup, interval=3600
            )
            manager.start()
            return manager

        register(
            "background",
            background_factory,
            depends_on=("database",),
            description="background jobs",
            required=False,
        )

        def server_factory(container: ServiceContainer) -> Any:
            from ..web.api import LokiAPI
            from ..web.server import WebServer

            if not self.enable_interface:
                return _DisabledInterface()
            self.api = LokiAPI(self)
            existing = self.server
            if existing is not None and existing.status().get("running"):
                # The interface was started early so the first-launch screen could
                # show real progress; it now serves the full API.
                log.info("Promoting the early interface on port %s to the full API", existing.port)
                self.host, self.port = existing.host, existing.port
                self.event_bus.publish("interface.ready", {"url": existing.url(), "early": True})
                return existing
            server = WebServer(
                self,
                host=self.host,
                port=self.port,
                api_token=self.api_token,
                allowed_origins=self.allowed_origins,
            )
            server.start()
            self.server = server
            self.host = server.host
            self.port = server.port
            self.event_bus.publish("interface.ready", {"url": server.url(), "early": False})
            return server

        register(
            "server",
            server_factory,
            depends_on=("assistant", "phone", "websocket", "notifications"),
            description="HTTP + WebSocket interface",
        )

    # ------------------------------------------------------------------ #
    # discovery / model initialization
    # ------------------------------------------------------------------ #
    def discover(self, deep: bool = True, use_cache: bool = False) -> DiscoveryReport:
        assert self.discovery_engine is not None
        self.providers.hardware = self.hardware
        report = self.discovery_engine.run(deep=deep, use_cache=use_cache)
        if self.runtime is not None:
            self.runtime.hardware = report.hardware
            self.runtime.resources.hardware = report.hardware
        return report

    def initialize_model(
        self, report: Optional[DiscoveryReport] = None, progress: Any = None
    ) -> InitializationOutcome:
        assert self.runtime is not None
        return self.runtime.initialize(discovery=report, progress=progress, deep=False)

    # ------------------------------------------------------------------ #
    # services / interface
    # ------------------------------------------------------------------ #
    def start_services(self) -> Dict[str, Any]:
        if self.services_started:
            return {
                "ok": True,
                "already_started": True,
                "services": self.container.status(),
                "health": self.container.health_check(),
            }
        result = self.container.start()
        self.services_started = True
        self._install_realtime_bridge()
        return result

    def _install_event_forwarder(self) -> None:
        """Forward every bus event to connected interfaces (installed early)."""
        if self._event_forwarder_installed:
            return

        def forward(event: Any) -> None:
            try:
                self.hub.broadcast(
                    {
                        "type": "event",
                        "topic": event.topic,
                        "payload": event.payload,
                        "at": event.at,
                    }
                )
            except Exception:  # pragma: no cover - never break the bus
                pass

        self.event_bus.subscribe("*", forward)
        self._event_forwarder_installed = True

    def _install_realtime_bridge(self) -> None:
        self._install_event_forwarder()
        notifications = self.container.get("notifications")
        if notifications is not None:
            notifications.subscribe(
                lambda notification: self.hub.broadcast(
                    {"type": "notification", "notification": notification}
                )
            )
            log.info("Realtime bridge installed (events + notifications → WebSocket)")

    # ------------------------------------------------------------------ #
    # early interface (first-launch progress screen)
    # ------------------------------------------------------------------ #
    def start_early_interface(self) -> bool:
        """Serve the UI before initialisation so progress can be watched live."""
        from ..web.api import EarlyLokiAPI
        from ..web.server import WebServer

        if self.server is not None and self.server.status().get("running"):
            return True
        self.api = EarlyLokiAPI(self)
        server = WebServer(
            self,
            host=self.host,
            port=self.port,
            api_token=self.api_token,
            allowed_origins=self.allowed_origins,
        )
        if not server.start():
            self.api = None
            return False
        self.server = server
        self.host = server.host
        self.port = server.port
        self.event_bus.publish(
            "interface.early",
            {"url": server.url(), "host": server.host, "port": server.port},
        )
        return True

    # ------------------------------------------------------------------ #
    # background jobs
    # ------------------------------------------------------------------ #
    def _job_runtime_monitor(self) -> None:
        if self.runtime is None:
            return
        result = self.runtime.monitor()
        self.event_bus.publish(
            "runtime.monitor",
            {
                "active": result.get("active"),
                "supervised": len(result.get("supervisor") or []),
                "pressure": (result.get("resources") or {}).get("pressure"),
                "recovery": bool(result.get("recovery")),
            },
        )

    def _job_memory_maintenance(self) -> None:
        memory = self.container.get("memory")
        if memory is None:
            return
        stats = memory.maintenance()
        self.event_bus.publish("memory.maintenance", {"pruned": stats.get("pruned"), "stats": stats.get("stats")})

    def _job_discovery_refresh(self) -> None:
        if self.runtime is None:
            return
        if self.runtime.is_ready:
            return  # no need to re-scan while a model is happily serving
        self.discover(deep=False, use_cache=False)

    def _job_notification_cleanup(self) -> None:
        notifications = self.container.get("notifications")
        if notifications is not None:
            notifications.cleanup()

    # ------------------------------------------------------------------ #
    def _embed_via_runtime(self, texts: List[str]) -> List[List[float]]:
        if self.runtime is None or not self.runtime.is_ready:
            return []
        try:
            return self.runtime.embed(texts)
        except Exception as exc:  # noqa: BLE001 - embeddings are optional
            log.debug("Embedding request failed: %s", exc)
            return []

    # ------------------------------------------------------------------ #
    # diagnostics
    # ------------------------------------------------------------------ #
    def components(self) -> Dict[str, Any]:
        return {
            "config": self.config,
            "paths": self.paths,
            "hardware": self.hardware,
            "providers": self.providers,
            "discovery": self.discovery_engine.last_report if self.discovery_engine else None,
            "runtime": self.runtime,
            "supervisor": self.supervisor,
            "database": self.container.get("database"),
            "audit": self.container.get("audit"),
            "guardian": self.container.get("guardian"),
            "memory": self.container.get("memory"),
            "conversations": self.container.get("conversations"),
            "tools": self.container.get("tools"),
            "rea": self.container.get("rea"),
            "notifications": self.container.get("notifications"),
            "background": self.container.get("background"),
            "websocket": self.container.get("websocket"),
            "phone": self.container.get("phone"),
            "assistant": self.container.get("assistant"),
            "server": self.container.get("server"),
            "python_version": platform.python_version(),
        }

    def run_diagnostics(self, live_inference: bool = True) -> Dict[str, Any]:
        diagnostics = StartupDiagnostics(self.components())
        report = diagnostics.run(live_inference=live_inference)
        self.startup_report = report
        self.event_bus.publish(
            "diagnostics.complete",
            {"system_status": report["system_status"], "failures": report["failures"]},
        )
        return report

    # ------------------------------------------------------------------ #
    # assistant access
    # ------------------------------------------------------------------ #
    @property
    def assistant(self) -> Optional[AssistantService]:
        return self.container.get("assistant")

    def _svc(self, name: str) -> Any:
        return self.container.get(name)

    @property
    def database(self) -> Any:
        return self._svc("database")

    @property
    def audit(self) -> Any:
        return self._svc("audit")

    @property
    def guardian(self) -> Any:
        return self._svc("guardian")

    @property
    def memory(self) -> Any:
        return self._svc("memory")

    @property
    def conversations(self) -> Any:
        return self._svc("conversations")

    @property
    def tools(self) -> Any:
        return self._svc("tools")

    @property
    def rea(self) -> Any:
        return self._svc("rea")

    @property
    def notifications(self) -> Any:
        return self._svc("notifications")

    @property
    def background(self) -> Any:
        return self._svc("background")

    @property
    def websocket_hub(self) -> Any:
        return self._svc("websocket")

    @property
    def phone(self) -> Any:
        return self._svc("phone")

    def chat(self, message: str, conversation_id: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        assistant = self.assistant
        if assistant is None:
            raise LokiError("The assistant service is not running")
        return assistant.chat(message, conversation_id=conversation_id, **kwargs)

    def stream_chat(self, message: str, conversation_id: Optional[str] = None) -> Iterator[Dict[str, Any]]:
        assistant = self.assistant
        if assistant is None:
            yield {"type": "error", "error": "The assistant service is not running"}
            return
        yield from assistant.stream_chat(message, conversation_id=conversation_id)

    # ------------------------------------------------------------------ #
    # status
    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    # runtime convenience (single surface for CLI, API and tests)
    # ------------------------------------------------------------------ #
    def embed(self, texts: List[str]) -> List[List[float]]:
        return self._embed_via_runtime(texts)

    def monitor_runtime(self) -> Dict[str, Any]:
        if self.runtime is None:
            return {"active": None, "recovery": None}
        try:
            return self.runtime.monitor()
        except Exception as exc:  # noqa: BLE001 - monitoring is best effort
            log.debug("Runtime monitor failed: %s", exc)
            return {"active": None, "error": str(exc)}

    def switch_model(self, key_or_model: str, persist: bool = True) -> Dict[str, Any]:
        if self.runtime is None:
            raise LokiError("The AI runtime is not initialised")
        outcome = self.runtime.switch_model(key_or_model, persist=persist)
        self.initialization = outcome.to_dict()
        self.event_bus.publish("runtime.switched", self.initialization)
        return self.initialization

    def retry_initialization(self, deep: bool = True, live_inference: bool = True) -> Dict[str, Any]:
        """User-triggered retry from the UI (e.g. after installing a model)."""
        self.startup_report = None
        return self.initialize(first_run=False, deep=deep, live_inference=live_inference)

    def _resource_snapshot(self, runtime_status: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Live memory/GPU/process numbers.  Never raises; unknown values are None."""
        try:
            from .resources import resource_snapshot

            extra: List[int] = []
            active = (runtime_status or {}).get("active") or {}
            for key in ("pid", "runtime_pid", "child_pid"):
                value = active.get(key)
                if isinstance(value, int) and value > 0:
                    extra.append(value)
            return resource_snapshot(self.hardware, extra_pids=extra)
        except Exception:  # pragma: no cover - monitoring must never break status
            log.debug("resource sampling failed", exc_info=True)
            return {"pressure": "unknown"}

    def status(self, include_models: bool = True) -> Dict[str, Any]:
        runtime_status = self.runtime.status() if self.runtime else {}
        discovery_report = self.discovery_engine.last_report if self.discovery_engine else None
        report = self.startup_report
        uptime = time.monotonic() - self._started_monotonic
        payload: Dict[str, Any] = {
            "app": {
                "name": "LOKI",
                "version": __version__,
                "codename": CODENAME,
                "started_at": self.started_at,
                "uptime_seconds": round(uptime, 1),
                "pid": os.getpid(),
                "token_required": bool(self.api_token),
                "home": str(self.paths.root),
                "first_run_completed": bool(self.config.get("first_run_completed", False)),
                "operating_profile": self.config.operating_profile,
                "python": platform.python_version(),
                "platform": f"{platform.system()} {platform.release()}",
            },
            "system_status": report.get("system_status") if report else ("OPERATIONAL" if runtime_status.get("ready") else "INITIALIZING"),
            "startup": {
                "report": report,
                "steps": (self.startup.last_tracker.snapshot()["steps"] if self.startup.last_tracker else []),
                "progress": (self.startup.last_tracker.overall() if self.startup.last_tracker else 0.0),
                "initialization": self.initialization,
            },
            "runtime": runtime_status,
            "resources": self._resource_snapshot(runtime_status),
            "hardware": self.hardware.to_dict() if self.hardware else None,
            "hardware_summary": {
                "os": self.hardware.os_name if self.hardware else "unknown",
                "cpu": self.hardware.cpu_model if self.hardware else "unknown",
                "ram": human_bytes(self.hardware.total_ram_bytes) if self.hardware else "unknown",
                "ram_available": human_bytes(self.hardware.available_ram_bytes) if self.hardware else "unknown",
                "gpus": [gpu.name for gpu in self.hardware.gpus] if self.hardware else [],
                "acceleration": self.hardware.acceleration if self.hardware else [],
                "tier": self.hardware.tier() if self.hardware else "unknown",
            },
            "discovery": {
                "summary": discovery_report.summary() if discovery_report else None,
                "at": discovery_report.started_at if discovery_report else None,
                "providers": [status.to_dict() for status in (discovery_report.statuses if discovery_report else [])],
            },
            "processes": self.supervisor.list() if self.supervisor else [],
            "services": self.container.status(),
            "notifications": {
                "unread": self._safe(lambda: self.container.require("notifications").unread_count(), 0),
                "recent": self._safe(
                    lambda: self.container.require("notifications").list(limit=10), []
                ),
            },
            "settings": {
                "operating_profile": self.config.operating_profile,
                "preferred": {
                    "provider": self.config.get("preferred.provider"),
                    "model": self.config.get("preferred.model"),
                    "endpoint": self.config.get("preferred.endpoint"),
                    "pinned": self.config.get("preferred.pinned"),
                },
                "cloud_enabled": self.config.cloud_enabled,
                "guardian_mode": self.config.get("security.guardian_mode"),
                "custom_endpoints": self.config.custom_endpoints(),
                "server": {"host": self.host, "port": self.port},
                "resources": self.config.get("resources"),
            },
            "guardian": self._safe(lambda: self.container.require("guardian").status(), {}),
            "memory": self._safe(lambda: self.container.require("memory").stats(), {}),
            "conversations": self._safe(lambda: self.container.require("conversations").stats(), {}),
            "rea": self._safe(lambda: self.container.require("rea").status(), {}),
            "assistant": self._safe(lambda: self.container.require("assistant").status(), {}),
            "phone": self._safe(lambda: self.container.require("phone").status(), {}),
            "websocket": self._safe(lambda: self.container.require("websocket").stats(), {}),
            "events": self.event_bus.stats(),
        }
        if include_models and discovery_report is not None:
            payload["models"] = {
                "summary": discovery_report.registry.summary(),
                "items": [model.to_dict() for model in discovery_report.registry.models],
                "selection": runtime_status.get("selection"),
            }
        return payload

    @staticmethod
    def _safe(func: Any, default: Any) -> Any:
        try:
            return func()
        except Exception:  # noqa: BLE001 - status must never raise
            return default

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def _write_pid_file(self) -> None:
        try:
            self.paths.pid_file.write_text(
                f"{os.getpid()}\n{self.started_at}\n", encoding="utf-8"
            )
        except OSError:  # pragma: no cover
            pass

    def initialize(
        self,
        first_run: Optional[bool] = None,
        deep: Optional[bool] = None,
        live_inference: bool = True,
        progress: Any = None,
    ) -> Dict[str, Any]:
        result = self.startup.run(
            first_run=first_run, deep=deep, live_inference=live_inference, progress=progress
        )
        self.initialization = result.get("initialization")
        return result

    def shutdown(self) -> Dict[str, Any]:
        with self._shutdown_lock:
            if self._shutdown_done:
                return {"already_stopped": True}
            self._shutdown_done = True
        log.info("Shutting LOKI down")
        report: Dict[str, Any] = {"at": utc_now_iso()}
        try:
            self.event_bus.publish("loki.shutdown", {})
        except Exception:  # pragma: no cover
            pass
        server = self.container.get("server") or self.server
        if server is not None:
            try:
                report["server"] = server.stop()
            except Exception as exc:  # noqa: BLE001
                report["server"] = {"error": str(exc)}
        hub = self.container.get("websocket")
        if hub is not None:
            try:
                hub.close_all()
            except Exception:  # pragma: no cover
                pass
        if self.runtime is not None:
            try:
                report["runtime"] = self.runtime.shutdown()
            except Exception as exc:  # noqa: BLE001
                report["runtime"] = {"error": str(exc)}
        try:
            report["services"] = self.container.stop()
        except Exception as exc:  # noqa: BLE001
            report["services"] = {"error": str(exc)}
        database = self.container.get("database")
        if database is not None:
            try:
                database.close()
            except Exception:  # pragma: no cover
                pass
        try:
            self.config.save()
        except Exception as exc:  # pragma: no cover
            report["config"] = {"error": str(exc)}
        try:
            if self.paths.pid_file.exists():
                self.paths.pid_file.unlink()
        except OSError:  # pragma: no cover
            pass
        self.services_started = False
        log.info("LOKI stopped")
        return report


class _DisabledInterface:
    """Stand-in service used by the headless CLI (``loki chat``/diagnostics)."""

    def status(self) -> Dict[str, Any]:
        return {"running": False, "disabled": True, "host": None, "port": None}

    def stop(self) -> Dict[str, Any]:
        return {"stopped": True, "disabled": True}

    def shutdown(self) -> Dict[str, Any]:
        return self.stop()

    def url(self, browser_host: str = "127.0.0.1") -> Optional[str]:
        return None

    def start(self) -> bool:
        return False


def _age_seconds(timestamp: Any) -> Optional[float]:
    if not timestamp:
        return None
    try:
        from datetime import datetime, timezone

        parsed = datetime.fromisoformat(str(timestamp))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - parsed).total_seconds()
    except (TypeError, ValueError):  # pragma: no cover
        return None


def run_application(
    paths: Optional[LokiPaths] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    open_browser: Optional[bool] = None,
    first_run: Optional[bool] = None,
    deep: Optional[bool] = None,
    block: bool = True,
    serve: bool = True,
) -> LokiApplication:
    """Create and initialise a LOKI application (used by the CLI)."""
    app = LokiApplication(paths=paths, host=host, port=port, open_browser=open_browser)
    if serve:
        app.start_early_interface()
        if app.open_browser:
            _open_browser(app.server.url("127.0.0.1") if app.server else None)
    app.initialize(first_run=first_run, deep=deep)

    def _signal_handler(signum: int, frame: Any) -> None:  # pragma: no cover - signals
        log.info("Received signal %s; shutting down", signum)
        threading.Thread(target=app.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGINT, _signal_handler)
        signal.signal(signal.SIGTERM, _signal_handler)
    except (ValueError, OSError):  # pragma: no cover - not the main thread
        pass

    if block:
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:  # pragma: no cover
            pass
        finally:
            app.shutdown()
    return app


def _open_browser(url: Optional[str]) -> None:
    if not url:
        return
    try:
        import webbrowser

        webbrowser.open(url)
    except Exception:  # pragma: no cover - headless systems
        log.debug("Could not open the browser")


__all__ = ["LokiApplication", "run_application"]
