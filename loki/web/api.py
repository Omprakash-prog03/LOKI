"""JSON API for the LOKI interface.

All responses are plain JSON.  Endpoints that can be slow (model loading,
discovery, chat) report honest errors instead of pretending to succeed.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
from http import HTTPStatus
from typing import Any, Callable, Dict, Iterator, List, Optional, Pattern, Tuple

from ..core.resources import resource_snapshot
from ..errors import CapabilityNotSupported, LokiError, ProviderError
from ..logging_setup import get_logger
from ..selection.selector import PROFILE_RULES, selection_preview
from ..utils import human_bytes, utc_now_iso
from ..version import __version__

log = get_logger("web.api")

Route = Tuple[str, Pattern[str], str]


class LokiAPI:
    """Request router for the LOKI HTTP interface."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.routes: List[Route] = []
        self._register_routes()

    # ------------------------------------------------------------------ #
    def _register_routes(self) -> None:
        add = self._route
        add("GET", r"/api/health", "health")
        add("GET", r"/api/boot", "boot")
        add("GET", r"/api/engine", "engine")
        add("POST", r"/api/engine/shutdown", "engine_shutdown")
        add("POST", r"/api/engine/restart-ai", "engine_restart_ai")
        add("GET", r"/api/status", "status")
        add("GET", r"/api/overview", "status")
        add("GET", r"/api/hardware", "hardware")
        add("GET", r"/api/resources", "resources")
        add("GET", r"/api/providers", "providers")
        add("GET", r"/api/providers/(?P<provider>[a-zA-Z0-9_\-]+)", "provider_detail")
        add("POST", r"/api/providers/(?P<provider>[a-zA-Z0-9_\-]+)/start", "provider_start")
        add("POST", r"/api/providers/(?P<provider>[a-zA-Z0-9_\-]+)/stop", "provider_stop")
        add("POST", r"/api/providers/(?P<provider>[a-zA-Z0-9_\-]+)/discover", "provider_discover")
        add("POST", r"/api/providers/(?P<provider>[a-zA-Z0-9_\-]+)/enable", "provider_enable")
        add("GET", r"/api/providers/custom/list", "custom_endpoints")
        add("POST", r"/api/providers/custom", "custom_endpoint_add")
        add("DELETE", r"/api/providers/custom/(?P<endpoint_id>[a-zA-Z0-9_\-]+)", "custom_endpoint_remove")
        add("GET", r"/api/models", "models")
        add("GET", r"/api/models/selection", "selection")
        add("POST", r"/api/models/select", "model_select")
        add("POST", r"/api/models/load", "model_select")
        add("POST", r"/api/models/unload", "model_unload")
        add("GET", r"/api/discovery", "discovery")
        add("POST", r"/api/discovery/refresh", "discovery_refresh")
        add("GET", r"/api/download/recommendations", "download_recommendations")
        add("POST", r"/api/download/plan", "download_plan")
        add("GET", r"/api/downloads", "downloads")
        add("POST", r"/api/download", "download_start")
        add("GET", r"/api/download/(?P<download_id>[a-zA-Z0-9_\-]+)", "download_status")
        add("POST", r"/api/download/(?P<download_id>[a-zA-Z0-9_\-]+)/cancel", "download_cancel")
        add("POST", r"/api/download/(?P<download_id>[a-zA-Z0-9_\-]+)/retry", "download_retry")
        add("DELETE", r"/api/download/(?P<download_id>[a-zA-Z0-9_\-]+)", "download_cleanup")
        add("GET", r"/api/diagnostics", "diagnostics")
        add("POST", r"/api/diagnostics/run", "diagnostics_run")
        add("GET", r"/api/startup/report", "startup_report")
        add("POST", r"/api/startup/run", "startup_run")
        add("GET", r"/api/settings", "settings")
        add("POST", r"/api/settings", "settings_update")
        add("POST", r"/api/cloud/consent", "cloud_consent")
        add("GET", r"/api/conversations", "conversations")
        add("POST", r"/api/conversations", "conversation_create")
        add("GET", r"/api/conversations/(?P<conversation_id>[a-zA-Z0-9_\-]+)", "conversation_detail")
        add("DELETE", r"/api/conversations/(?P<conversation_id>[a-zA-Z0-9_\-]+)", "conversation_delete")
        add("POST", r"/api/chat", "chat")
        add("GET", r"/api/chat/stream", "chat_stream")
        add("GET", r"/api/memory", "memory")
        add("POST", r"/api/memory", "memory_add")
        add("DELETE", r"/api/memory/(?P<memory_id>[a-zA-Z0-9_\-]+)", "memory_delete")
        add("GET", r"/api/notifications", "notifications")
        add("POST", r"/api/notifications/read", "notifications_read")
        add("GET", r"/api/audit", "audit")
        add("GET", r"/api/approvals", "approvals")
        add("POST", r"/api/approvals/(?P<approval_id>[a-zA-Z0-9_\-]+)/approve", "approval_approve")
        add("POST", r"/api/approvals/(?P<approval_id>[a-zA-Z0-9_\-]+)/deny", "approval_deny")
        add("GET", r"/api/tools", "tools")
        add("POST", r"/api/tools/(?P<tool>[a-zA-Z0-9_.\-]+)", "tool_execute")
        add("POST", r"/api/rea", "rea_run")
        add("GET", r"/api/rea/runs", "rea_runs")
        add("POST", r"/api/rea/(?P<run_id>[a-zA-Z0-9_\-]+)/resume", "rea_resume")
        add("GET", r"/api/phone/devices", "phone_devices")
        add("POST", r"/api/phone/pairing", "phone_pairing")
        add("POST", r"/api/phone/pair", "phone_pair")
        add("DELETE", r"/api/phone/devices/(?P<device_id>[a-zA-Z0-9_\-]+)", "phone_revoke")
        add("GET", r"/api/phone/messages", "phone_messages")
        add("GET", r"/api/processes", "processes")
        add("GET", r"/api/events", "events")
        add("POST", r"/api/app/shutdown", "shutdown")

    def _route(self, method: str, pattern: str, handler: str) -> None:
        self.routes.append((method, re.compile("^" + pattern + "$"), handler))

    # ------------------------------------------------------------------ #
    def handle(
        self,
        method: str,
        path: str,
        query: Dict[str, List[str]],
        body: Dict[str, Any],
    ) -> Tuple[str, int, Any]:
        for route_method, pattern, handler_name in self.routes:
            if route_method != method:
                continue
            match = pattern.match(path)
            if not match:
                continue
            handler: Callable[..., Any] = getattr(self, f"h_{handler_name}")
            params = {key: value for key, value in match.groupdict().items()}
            try:
                result = handler(query=query, body=body, params=params)
            except CapabilityNotSupported as exc:
                return ("json", HTTPStatus.CONFLICT, {**exc.to_dict(), "ok": False})
            except ProviderError as exc:
                return ("json", HTTPStatus.BAD_GATEWAY, {**exc.to_dict(), "ok": False})
            except LokiError as exc:
                return ("json", HTTPStatus.BAD_REQUEST, {**exc.to_dict(), "ok": False})
            except ValueError as exc:
                return ("json", HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except PermissionError as exc:
                return ("json", HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
            if isinstance(result, tuple) and result and result[0] == "sse":
                return ("sse", HTTPStatus.OK, result[1])
            return ("json", HTTPStatus.OK, result)
        return ("json", HTTPStatus.NOT_FOUND, {"ok": False, "error": f"No route for {method} {path}"})

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _service(self, name: str) -> Any:
        service = self.app.container.get(name)
        if service is None:
            raise LokiError(f"The {name} service is not running", service=name)
        return service

    @staticmethod
    def _arg(query: Dict[str, List[str]], key: str, default: Any = None) -> Any:
        values = query.get(key)
        return values[0] if values else default

    @staticmethod
    def _int_arg(query: Dict[str, List[str]], key: str, default: int, low: int = 1, high: int = 500) -> int:
        values = query.get(key)
        if not values:
            return default
        try:
            return max(low, min(high, int(values[0])))
        except (TypeError, ValueError):
            return default

    # ------------------------------------------------------------------ #
    # system
    # ------------------------------------------------------------------ #
    def h_health(self, **_: Any) -> Dict[str, Any]:
        return {
            "ok": True,
            "at": utc_now_iso(),
            "status": self.app.startup_report.get("system_status") if self.app.startup_report else "INITIALIZING",
            "version": self.app.status(include_models=False)["app"]["version"],
        }

    def h_engine(self, **_: Any) -> Dict[str, Any]:
        """Engine identity: what the desktop/CLI attach to (never the token)."""
        import os

        boot = self.app.startup.last_tracker.snapshot() if self.app.startup.last_tracker else {}
        report = self.app.startup_report or {}
        server = self.app.server
        return {
            "ok": True,
            "name": "LOKI",
            "pid": os.getpid(),
            "version": __version__,
            "started_at": getattr(self.app, "started_at", None),
            "mode": getattr(self.app, "mode", "engine"),
            "home": str(self.app.paths.root),
            "host": getattr(server, "host", None),
            "port": getattr(server, "port", None),
            "token_required": bool(getattr(self.app, "api_token", "")),
            "initialized": bool(report),
            "initializing": bool(boot and not boot.get("complete")),
            "progress": boot.get("progress", 0.0) if boot else 0.0,
            "system_status": report.get("system_status"),
            "model_ready": bool(report.get("model_ready")),
            "model": (
                self.app.runtime.active.key
                if getattr(self.app, "runtime", None) and self.app.runtime.active
                else None
            ),
        }

    def h_engine_shutdown(self, **_: Any) -> Dict[str, Any]:
        """Ask the engine to stop.  The response is sent before teardown begins."""
        import threading

        def stop_later() -> None:
            import os
            import time

            time.sleep(0.25)
            try:
                self.app.shutdown()
            finally:
                # A detached engine process exits after teardown; an in-process
                # host (tests, embedded use) keeps running without the services.
                if getattr(self.app, "exit_process_on_shutdown", False):
                    os._exit(0)

        threading.Thread(target=stop_later, name="loki-engine-stop", daemon=True).start()
        return {"ok": True, "stopping": True, "pid": __import__("os").getpid()}

    def h_engine_restart_ai(self, **_: Any) -> Dict[str, Any]:
        """Re-run discovery and model initialization without restarting the engine."""
        report = self.app.discover(deep=False, use_cache=False)
        outcome = self.app.initialize_model(report=report)
        self.app.event_bus.publish(
            "engine.restart_ai", {"ok": outcome.ok, "model": outcome.model, "reason": outcome.reason}
        )
        return {
            "ok": outcome.ok,
            "model": outcome.model,
            "provider": outcome.provider,
            "status": outcome.status,
            "reason": outcome.reason,
            "hint": outcome.hint,
            "runtime": self.app.runtime.status() if self.app.runtime else {},
            "resources": self._resources_payload(),
        }

    def h_boot(self, **_: Any) -> Dict[str, Any]:
        """Lightweight boot-progress payload used by the first-launch screen."""
        tracker = self.app.startup.last_tracker
        snapshot = tracker.snapshot() if tracker else {"steps": [], "progress": 0.0, "complete": False}
        report = self.app.startup_report
        return {
            "phase": "ready" if report else ("initializing" if snapshot["progress"] else "starting"),
            "ready": bool(report),
            "progress": snapshot["progress"],
            "steps": snapshot["steps"],
            "system_status": report.get("system_status") if report else None,
            "initialization": self.app.initialization,
            "version": __version__,
        }

    def h_status(self, **_: Any) -> Dict[str, Any]:
        return self.app.status(include_models=True)

    def _resources_payload(self) -> Dict[str, Any]:
        """Live memory/GPU/process numbers.  Never raises: unknown values are None."""
        try:
            runtime = getattr(self.app, "runtime", None)
            extra = []
            if runtime is not None and getattr(runtime, "active", None) is not None:
                pid = getattr(runtime.active, "pid", None)
                if pid:
                    extra.append(int(pid))
            return resource_snapshot(getattr(self.app, "hardware", None), extra_pids=extra)
        except Exception:  # pragma: no cover - monitoring must never break the API
            log.debug("resource sampling failed", exc_info=True)
            return {"pressure": "unknown", "error": "resource sampling failed"}

    def h_resources(self, **_: Any) -> Dict[str, Any]:
        return {"resources": self._resources_payload()}

    def h_hardware(self, **_: Any) -> Dict[str, Any]:
        hardware = self.app.ensure_hardware()
        return {
            "hardware": hardware.to_dict(),
            "budget_gb": round(hardware.inference_budget_bytes() / (1024**3), 2),
            "recommended_profiles": hardware.recommended_profiles(),
        }

    # ------------------------------------------------------------------ #
    # providers
    # ------------------------------------------------------------------ #
    def h_providers(self, **_: Any) -> Dict[str, Any]:
        report = self.app.discovery_engine.last_report if self.app.discovery_engine else None
        return {
            "providers": [status.to_dict() for status in (report.statuses if report else [])],
            "summary": report.summary() if report else None,
            "capabilities": {
                adapter.id: adapter.capabilities().to_dict() for adapter in self.app.providers.all()
            },
        }

    def h_provider_detail(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        adapter = self.app.providers.get(params["provider"])
        if adapter is None:
            raise LokiError("Unknown provider", provider=params["provider"])
        status = adapter.discover(deep=True)
        return {"provider": status.to_dict(), "capabilities": adapter.capabilities().to_dict()}

    def h_provider_start(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        adapter = self.app.providers.get(params["provider"])
        if adapter is None:
            raise LokiError("Unknown provider", provider=params["provider"])
        result = adapter.start_runtime(timeout=120.0)
        status = adapter.discover(deep=False)
        self.app.event_bus.publish("provider.started", {"provider": adapter.id, "result": result})
        return {"ok": True, "result": result, "provider": status.to_dict()}

    def h_provider_stop(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        adapter = self.app.providers.get(params["provider"])
        if adapter is None:
            raise LokiError("Unknown provider", provider=params["provider"])
        result = adapter.stop_runtime()
        status = adapter.discover(deep=False)
        self.app.event_bus.publish("provider.stopped", {"provider": adapter.id, "result": result})
        return {"ok": True, "result": result, "provider": status.to_dict()}

    def h_provider_enable(self, params: Dict[str, str], body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        adapter = self.app.providers.get(params["provider"])
        if adapter is None:
            raise LokiError("Unknown provider", provider=params["provider"])
        enabled = bool(body.get("enabled", True))
        if enabled and adapter.requires_consent and not adapter.consent_granted():
            raise CapabilityNotSupported(
                "Cloud inference requires explicit permission first",
                provider=adapter.id,
                hint="Allow cloud inference in AI SYSTEM settings, then enable the provider.",
            )
        self.app.config.set_provider_settings(adapter.id, {"enabled": enabled})
        self.app.providers.refresh()
        report = self.app.discover(deep=False, use_cache=False)
        status = next(
            (s for s in report.statuses if s.provider == adapter.id), None
        )
        self.app.event_bus.publish(
            "provider.enabled", {"provider": adapter.id, "enabled": enabled}
        )
        return {
            "ok": True,
            "enabled": enabled,
            "provider": status.to_dict() if status else None,
            "providers": [s.to_dict() for s in report.statuses],
        }

    def h_provider_discover(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        adapter = self.app.providers.get(params["provider"])
        if adapter is None:
            raise LokiError("Unknown provider", provider=params["provider"])
        return {"provider": adapter.discover(deep=True).to_dict()}

    def h_custom_endpoints(self, **_: Any) -> Dict[str, Any]:
        return {"endpoints": self.app.config.custom_endpoints()}

    def h_custom_endpoint_add(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        endpoint = str(body.get("endpoint") or "").strip()
        if not endpoint.startswith(("http://", "https://")):
            raise ValueError("endpoint must start with http:// or https://")
        entry = self.app.config.add_custom_endpoint(
            {
                "id": str(body.get("id") or f"custom-{int(time.time())}"),
                "label": str(body.get("label") or "Custom endpoint")[:60],
                "endpoint": endpoint,
                "api_key": body.get("api_key"),
                "supports_tools": bool(body.get("supports_tools", True)),
                "supports_streaming": bool(body.get("supports_streaming", True)),
            }
        )
        self.app.providers.refresh()
        adapter = self.app.providers.get(entry["id"])
        status = adapter.discover(deep=False) if adapter else None
        self.app.event_bus.publish("provider.added", {"endpoint": entry, "reachable": bool(status and status.reachable)})
        return {"ok": True, "endpoint": entry, "status": status.to_dict() if status else None}

    def h_custom_endpoint_remove(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        removed = self.app.config.remove_custom_endpoint(params["endpoint_id"])
        self.app.providers.refresh()
        return {"ok": removed}

    # ------------------------------------------------------------------ #
    # models
    # ------------------------------------------------------------------ #
    def h_models(self, **_: Any) -> Dict[str, Any]:
        report = self.app.discovery_engine.last_report if self.app.discovery_engine else None
        if report is None:
            return {"models": [], "summary": {"total": 0}, "selection": None}
        return {
            "models": [model.to_dict() for model in report.registry.models],
            "summary": report.registry.summary(),
            "selection": self.app.runtime.last_selection.to_dict() if self.app.runtime and self.app.runtime.last_selection else None,
            "profiles": {key: {"label": value["label"], "description": value["description"]} for key, value in PROFILE_RULES.items()},
        }

    def h_selection(self, **_: Any) -> Dict[str, Any]:
        report = self.app.discovery_engine.last_report if self.app.discovery_engine else None
        if report is None:
            raise LokiError("Discovery has not run yet")
        preview = selection_preview(report.registry, report.hardware, self.app.config, report.statuses)
        return {
            "profile": self.app.config.operating_profile,
            "preview": preview,
            "hardware_budget_gb": round(report.hardware.inference_budget_bytes() / (1024**3), 2),
        }

    def h_model_select(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        key = str(body.get("key") or body.get("model") or "").strip()
        if not key:
            raise ValueError("key is required")
        outcome = self.app.runtime.switch_model(key)
        if outcome.ok:
            self.app.event_bus.publish(
                "model.switched",
                {"provider": outcome.provider, "model": outcome.model, "endpoint": outcome.endpoint},
            )
            try:
                self.app.notifications.notify(
                    "success", "Model active", f"{outcome.model} via {outcome.provider}"
                )
            except Exception:  # pragma: no cover
                pass
        return {"ok": outcome.ok, "outcome": outcome.to_dict(), "runtime": self.app.runtime.status()}

    def h_model_unload(self, **_: Any) -> Dict[str, Any]:
        result = self.app.runtime.unload_active()
        return {"ok": bool(result.get("unloaded")), "result": result, "runtime": self.app.runtime.status()}

    # ------------------------------------------------------------------ #
    # discovery / diagnostics
    # ------------------------------------------------------------------ #
    def h_discovery(self, **_: Any) -> Dict[str, Any]:
        report = self.app.discovery_engine.last_report if self.app.discovery_engine else None
        if report is None:
            cached = self.app.config.cached_discovery()
            return {"cached": cached, "report": None}
        return {"report": report.to_dict(), "summary": report.summary()}

    def h_discovery_refresh(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        deep = bool(body.get("deep", True))
        started = time.monotonic()
        report = self.app.discover(deep=deep, use_cache=False)
        payload = {
            "ok": True,
            "summary": report.summary(),
            "providers": [status.to_dict() for status in report.statuses],
            "models": [model.to_dict() for model in report.registry.models],
            "duration_ms": (time.monotonic() - started) * 1000,
        }
        self.app.event_bus.publish("discovery.refreshed", payload["summary"])
        return payload

    # ------------------------------------------------------------------ #
    # model downloads (consent gated)
    # ------------------------------------------------------------------ #
    def _downloads(self) -> Any:
        from ..download.manager import get_manager

        runtime = getattr(self.app, "runtime", None)

        def apply_model(model_id: str) -> Dict[str, Any]:
            if runtime is None:
                return {"ok": False, "reason": "runtime unavailable"}
            report = self.app.discover(deep=False, use_cache=False)
            model = next(
                (m for m in report.registry.models if m.id == model_id or m.id.startswith(model_id)),
                None,
            )
            if model is None and ":" in model_id:
                model = next((m for m in report.registry.models if m.id == model_id.split(":")[0]), None)
            if model is None:
                return {"ok": False, "reason": "the downloaded model is not visible yet"}
            outcome = runtime.switch_model(model.key)
            return {
                "ok": outcome.ok,
                "model": outcome.model,
                "provider": outcome.provider,
                "reason": outcome.reason,
                "hint": outcome.hint,
            }

        manager = get_manager(
            self.app.paths,
            self.app.config,
            ollama_binary=None,
            apply_model=apply_model,
            discover=lambda: self.app.discover(deep=False, use_cache=False),
        )
        return manager

    def h_download_recommendations(self, query: Dict[str, List[str]], **_: Any) -> Dict[str, Any]:
        budget = None
        report = getattr(self.app.discovery_engine, "last_report", None) if getattr(self.app, "discovery_engine", None) else None
        if report is not None:
            budget = report.hardware.inference_budget_bytes()
        return self._downloads().recommendations(budget_bytes=budget)

    def h_download_plan(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        model_id = str(body.get("model_id") or body.get("model") or "").strip()
        if not model_id:
            raise ValueError("model_id is required")
        plan = self._downloads().plan(model_id)
        return {"ok": True, "plan": plan.to_dict(), "consent_required": True}

    def h_downloads(self, **_: Any) -> Dict[str, Any]:
        manager = self._downloads()
        return {"downloads": manager.jobs(), "enabled": manager.enabled}

    def h_download_start(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        from ..download.manager import ConsentRequired, DownloadError

        model_id = str(body.get("model_id") or body.get("model") or "").strip()
        if not model_id:
            raise ValueError("model_id is required")
        consent = bool(body.get("consent") or body.get("confirmed"))
        try:
            job = self._downloads().start(
                model_id,
                consent=consent,
                strategy=body.get("strategy"),
                activate=bool(body.get("activate", True)),
            )
        except ConsentRequired as exc:
            return {
                "ok": False,
                "error": exc.message,
                "consent_required": True,
                "plan": exc.plan,
            }
        except DownloadError as exc:
            return {
                "ok": False,
                "error": exc.message,
                "hint": exc.hint,
                "code": exc.code,
            }
        return {"ok": True, "download": job}

    def h_download_status(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        return {"ok": True, "download": self._downloads().status(params["download_id"])}

    def h_download_cancel(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        return {"ok": True, "result": self._downloads().cancel(params["download_id"])}

    def h_download_retry(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        return {"ok": True, "download": self._downloads().retry(params["download_id"])}

    def h_download_cleanup(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        return {"ok": True, "result": self._downloads().cleanup(params["download_id"])}

    def h_diagnostics(self, **_: Any) -> Dict[str, Any]:
        if self.app.startup_report is None:
            return {"report": None, "status": "INITIALIZING"}
        return {"report": self.app.startup_report}

    def h_diagnostics_run(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        live = bool(body.get("live_inference", False))
        report = self.app.run_diagnostics(live_inference=live)
        return {"ok": True, "report": report}

    def h_startup_report(self, **_: Any) -> Dict[str, Any]:
        return {
            "report": self.app.startup_report,
            "initialization": self.app.initialization,
            "first_run": not self.app.config.get("first_run_completed", False),
        }

    def h_startup_run(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        result = self.app.initialize(
            first_run=bool(body.get("first_run", False)),
            deep=bool(body.get("deep", True)),
            live_inference=bool(body.get("live_inference", True)),
        )
        return {"ok": result["ok"], "result": result}

    # ------------------------------------------------------------------ #
    # settings
    # ------------------------------------------------------------------ #
    def h_settings(self, **_: Any) -> Dict[str, Any]:
        return {
            "settings": self.app.status(include_models=False)["settings"],
            "profiles": {key: {"label": value["label"], "description": value["description"]} for key, value in PROFILE_RULES.items()},
            "config": {
                "operating_profile": self.app.config.operating_profile,
                "security": self.app.config.get("security"),
                "resources": self.app.config.get("resources"),
                "memory": self.app.config.get("memory"),
                "rea": self.app.config.get("rea"),
                "services": self.app.config.get("services"),
                "discovery": self.app.config.get("discovery"),
            },
        }

    def h_settings_update(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        applied: Dict[str, Any] = {}
        profile = body.get("operating_profile")
        if profile:
            applied["operating_profile"] = self.app.config.set_operating_profile(str(profile))
        allowed = {
            "security.guardian_mode": lambda value: str(value) in {"strict", "standard", "permissive"},
            "security.allow_shell": lambda value: isinstance(value, bool),
            "security.require_confirmation_for_tools": lambda value: isinstance(value, bool),
            "security.sandbox_roots": lambda value: isinstance(value, list),
            "resources.load_timeout_seconds": _positive_number,
            "resources.idle_unload_seconds": _positive_number,
            "resources.max_model_size_gb": lambda value: value is None or _positive_number(value),
            "memory.max_context_messages": _positive_number,
            "memory.max_memory_items": _positive_number,
            "memory.embedding_enabled": lambda value: isinstance(value, bool),
            "rea.enabled": lambda value: isinstance(value, bool),
            "rea.max_steps": _positive_number,
            "services.phone_enabled": lambda value: isinstance(value, bool),
            "discovery.extra_model_dirs": lambda value: isinstance(value, list),
            "preferred.pinned": lambda value: isinstance(value, bool),
        }
        for key, validator in allowed.items():
            if "." not in key:
                continue
            group, field = key.split(".", 1)
            source = body.get(group) or {}
            if not isinstance(source, dict) or field not in source:
                continue
            value = source[field]
            if not validator(value):
                raise ValueError(f"Invalid value for {key}: {value!r}")
            self.app.config.set(key, value, save=False)
            applied[key] = value
        if applied:
            self.app.config.save()
            # Provider settings may have changed (model dirs, sandbox roots).
            self.app.providers.refresh()
            self.app.event_bus.publish("settings.updated", {"applied": applied})
        return {
            "ok": True,
            "applied": applied,
            "settings": self.app.status(include_models=False)["settings"],
        }

    def h_cloud_consent(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        allowed = bool(body.get("allowed", False))
        guardian = self._service("guardian")
        guardian.set_cloud_consent(allowed)
        if allowed:
            # Granting consent is the user's explicit decision; turn on the
            # hosted providers that already have a key so the setting has an
            # effect.  Providers without a key stay disabled and say why.
            for adapter in self.app.providers.all():
                if getattr(adapter, "requires_consent", False) and getattr(adapter, "api_key", None):
                    self.app.config.set_provider_settings(adapter.id, {"enabled": True})
        self.app.providers.refresh()
        report = self.app.discover(deep=False, use_cache=False)
        self.app.event_bus.publish("cloud.consent", {"allowed": allowed})
        return {"ok": True, "allowed": allowed, "cloud_enabled": self.app.config.cloud_enabled,
                "providers": [status.to_dict() for status in report.statuses]}

    # ------------------------------------------------------------------ #
    # conversations / chat
    # ------------------------------------------------------------------ #
    def h_conversations(self, query: Dict[str, List[str]], **_: Any) -> Dict[str, Any]:
        conversations = self._service("conversations")
        return {"conversations": conversations.list(limit=self._int_arg(query, "limit", 50))}

    def h_conversation_create(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        conversations = self._service("conversations")
        return {"conversation": conversations.create(title=body.get("title"))}

    def h_conversation_detail(self, params: Dict[str, str], query: Dict[str, List[str]], **_: Any) -> Dict[str, Any]:
        conversations = self._service("conversations")
        conversation = conversations.get(params["conversation_id"])
        if conversation is None:
            raise LokiError("Conversation not found", conversation_id=params["conversation_id"])
        messages = conversations.messages(
            params["conversation_id"], limit=self._int_arg(query, "limit", 200, high=1000)
        )
        return {"conversation": conversation, "messages": [message.to_dict() for message in messages]}

    def h_conversation_delete(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        conversations = self._service("conversations")
        return {"ok": conversations.delete(params["conversation_id"])}

    def h_chat(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        message = str(body.get("message") or "").strip()
        if not message:
            raise ValueError("message is required")
        result = self.app.chat(
            message,
            conversation_id=body.get("conversation_id"),
            use_tools=bool(body.get("use_tools", True)),
        )
        return {"ok": True, **{k: v for k, v in result.items() if k != "user_message"}, "request": {"message": message[:4000]}}

    def h_chat_stream(self, query: Dict[str, List[str]], **_: Any) -> Tuple[str, Iterator[Dict[str, Any]]]:
        message = str(self._arg(query, "message", "")).strip()
        conversation_id = self._arg(query, "conversation_id")
        if not message:
            def error_gen() -> Iterator[Dict[str, Any]]:
                yield {"type": "error", "error": "message is required"}
            return ("sse", error_gen())
        return ("sse", self.app.stream_chat(message, conversation_id=conversation_id))

    # ------------------------------------------------------------------ #
    # memory
    # ------------------------------------------------------------------ #
    def h_memory(self, query: Dict[str, List[str]], **_: Any) -> Dict[str, Any]:
        memory = self._service("memory")
        term = self._arg(query, "query", "")
        limit = self._int_arg(query, "limit", 20, high=100)
        records = memory.recall(term, limit=limit) if term else memory.recent(limit=limit)
        return {"items": [record.to_dict() for record in records], "stats": memory.stats(), "query": term}

    def h_memory_add(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        memory = self._service("memory")
        record = memory.remember(
            content=str(body.get("content") or ""),
            kind=str(body.get("kind") or "fact"),
            importance=float(body.get("importance") or 0.6),
            tags=body.get("tags") or "",
            source="user",
        )
        return {"ok": True, "item": record.to_dict()}

    def h_memory_delete(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        memory = self._service("memory")
        return {"ok": memory.forget(params["memory_id"])}

    # ------------------------------------------------------------------ #
    # notifications / audit / approvals
    # ------------------------------------------------------------------ #
    def h_notifications(self, query: Dict[str, List[str]], **_: Any) -> Dict[str, Any]:
        notifications = self._service("notifications")
        unread_only = str(self._arg(query, "unread", "false")).lower() == "true"
        return {
            "items": notifications.list(limit=self._int_arg(query, "limit", 50), unread_only=unread_only),
            "unread": notifications.unread_count(),
        }

    def h_notifications_read(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        notifications = self._service("notifications")
        if body.get("all"):
            count = notifications.mark_all_read()
        elif body.get("id") is not None:
            count = 1 if notifications.mark_read(int(body["id"])) else 0
        else:
            count = 0
        return {"ok": True, "marked": count, "unread": notifications.unread_count()}

    def h_audit(self, query: Dict[str, List[str]], **_: Any) -> Dict[str, Any]:
        audit = self._service("audit")
        return {
            "entries": audit.recent(limit=self._int_arg(query, "limit", 50)),
            "chain": audit.verify_chain(),
            "stats": audit.stats(),
        }

    def h_approvals(self, **_: Any) -> Dict[str, Any]:
        guardian = self._service("guardian")
        return {"pending": guardian.pending_approvals(), "status": guardian.status()}

    def h_approval_approve(self, params: Dict[str, str], body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        guardian = self._service("guardian")
        request = guardian.approve(params["approval_id"])
        resume_payload = None
        run_id = body.get("rea_run_id")
        if run_id:
            rea = self.app.container.get("rea")
            if rea is not None:
                run = rea.resume(str(run_id), approve=True)
                resume_payload = run.to_dict() if run else None
        return {"ok": True, "approval": request.to_dict(), "rea": resume_payload}

    def h_approval_deny(self, params: Dict[str, str], body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        guardian = self._service("guardian")
        request = guardian.deny(params["approval_id"], reason=str(body.get("reason") or ""))
        return {"ok": True, "approval": request.to_dict()}

    # ------------------------------------------------------------------ #
    # tools / REA
    # ------------------------------------------------------------------ #
    def h_tools(self, **_: Any) -> Dict[str, Any]:
        tools = self._service("tools")
        return {"tools": tools.describe(), "status": tools.status(), "definitions": tools.definitions()}

    def h_tool_execute(self, params: Dict[str, str], body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        tools = self._service("tools")
        arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else body
        approval_id = body.get("approval_id") if isinstance(body.get("approval_id"), str) else None
        result = tools.execute(
            params["tool"],
            arguments or {},
            approved=bool(body.get("approved", False)),
            approval_id=approval_id,
        )
        return {"ok": result.ok, "result": result.to_dict()}

    def h_rea_run(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        rea = self._service("rea")
        goal = str(body.get("goal") or body.get("message") or "").strip()
        if not goal:
            raise ValueError("goal is required")
        run = rea.execute(goal, auto_approve=bool(body.get("auto_approve", False)))
        return {"ok": run.status in {"completed", "awaiting_approval"}, "run": run.to_dict()}

    def h_rea_runs(self, query: Dict[str, List[str]], **_: Any) -> Dict[str, Any]:
        rea = self._service("rea")
        return {"runs": rea.runs(limit=self._int_arg(query, "limit", 20)), "status": rea.status()}

    def h_rea_resume(self, params: Dict[str, str], body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        rea = self._service("rea")
        run = rea.resume(params["run_id"], approve=bool(body.get("approve", True)))
        if run is None:
            raise LokiError("No paused REA run found", run_id=params["run_id"])
        return {"ok": run.status == "completed", "run": run.to_dict()}

    # ------------------------------------------------------------------ #
    # phone
    # ------------------------------------------------------------------ #
    def h_phone_devices(self, **_: Any) -> Dict[str, Any]:
        phone = self._service("phone")
        return {"devices": phone.devices(), "status": phone.status()}

    def h_phone_pairing(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        phone = self._service("phone")
        return {"ok": True, **phone.start_pairing(str(body.get("device_name") or "Phone"))}

    def h_phone_pair(self, body: Dict[str, Any], **_: Any) -> Dict[str, Any]:
        phone = self._service("phone")
        result = phone.pair(
            str(body.get("code") or ""),
            str(body.get("device_name") or "Phone"),
            {"platform": body.get("platform")},
        )
        return {"ok": True, **result}

    def h_phone_revoke(self, params: Dict[str, str], **_: Any) -> Dict[str, Any]:
        phone = self._service("phone")
        return {"ok": phone.revoke(params["device_id"])}

    def h_phone_messages(self, query: Dict[str, List[str]], **_: Any) -> Dict[str, Any]:
        phone = self._service("phone")
        return {"messages": phone.messages(limit=self._int_arg(query, "limit", 50))}

    # ------------------------------------------------------------------ #
    # processes / events / shutdown
    # ------------------------------------------------------------------ #
    def h_processes(self, **_: Any) -> Dict[str, Any]:
        return {"processes": self.app.supervisor.list() if self.app.supervisor else []}

    def h_events(self, query: Dict[str, List[str]], **_: Any) -> Dict[str, Any]:
        return {
            "events": self.app.event_bus.recent(
                limit=self._int_arg(query, "limit", 50, high=400),
                topic=self._arg(query, "topic"),
            ),
            "stats": self.app.event_bus.stats(),
        }

    def h_shutdown(self, **_: Any) -> Dict[str, Any]:
        threading.Thread(target=self.app.shutdown, name="loki-shutdown", daemon=True).start()
        return {"ok": True, "message": "LOKI is shutting down"}


def _positive_number(value: Any) -> bool:
    try:
        return float(value) >= 0
    except (TypeError, ValueError):
        return False


__all__ = ["LokiAPI"]


class EarlyLokiAPI:
    """Minimal API used while LOKI is still initialising.

    It exists so the first-launch screen can show real progress: the interface is
    served before the model and the internal services are ready.
    """

    ALLOWED = {
        ("GET", "/api/health"),
        ("GET", "/api/boot"),
        ("GET", "/api/status"),
        ("GET", "/api/startup/report"),
        ("GET", "/api/events"),
        ("GET", "/api/hardware"),
        ("GET", "/api/resources"),
    }

    def __init__(self, app: Any) -> None:
        self.app = app

    def handle(
        self,
        method: str,
        path: str,
        query: Dict[str, List[str]],
        body: Dict[str, Any],
    ) -> Tuple[str, int, Any]:
        if method == "GET" and path == "/api/health":
            return (
                "json",
                HTTPStatus.OK,
                {"ok": True, "initializing": True, "at": utc_now_iso()},
            )
        if method == "GET" and path == "/api/boot":
            return ("json", HTTPStatus.OK, self._boot())
        if method == "GET" and path in {"/api/status", "/api/startup/report"}:
            return ("json", HTTPStatus.OK, self._status())
        if method == "GET" and path == "/api/resources":
            from ..core.resources import resource_snapshot

            try:
                return ("json", HTTPStatus.OK, {"resources": resource_snapshot(self.app.hardware)})
            except Exception:  # pragma: no cover - monitoring must never break boot
                return ("json", HTTPStatus.OK, {"resources": {"pressure": "unknown"}})
        if method == "GET" and path == "/api/hardware":
            hardware = self.app.hardware
            return (
                "json",
                HTTPStatus.OK,
                {"hardware": hardware.to_dict() if hardware else None},
            )
        if method == "GET" and path == "/api/events":
            return (
                "json",
                HTTPStatus.OK,
                {"events": self.app.event_bus.recent(limit=100), "stats": self.app.event_bus.stats()},
            )
        return (
            "json",
            HTTPStatus.SERVICE_UNAVAILABLE,
            {
                "ok": False,
                "initializing": True,
                "error": "LOKI is still initialising; this endpoint becomes available shortly.",
            },
        )

    def _boot(self) -> Dict[str, Any]:
        tracker = self.app.startup.last_tracker
        snapshot = tracker.snapshot() if tracker else {"steps": [], "progress": 0.0, "complete": False}
        return {
            "phase": "initializing",
            "ready": False,
            "progress": snapshot["progress"],
            "steps": snapshot["steps"],
            "system_status": None,
            "version": __version__,
        }

    def _status(self) -> Dict[str, Any]:
        from ..version import CODENAME, __version__

        tracker = self.app.startup.last_tracker
        snapshot = tracker.snapshot() if tracker else {"steps": [], "progress": 0.0, "complete": False}
        hardware = self.app.hardware
        return {
            "initializing": True,
            "app": {
                "name": "LOKI",
                "version": __version__,
                "codename": CODENAME,
                "started_at": self.app.started_at,
                "home": str(self.app.paths.root),
                "operating_profile": self.app.config.operating_profile,
                "first_run_completed": bool(self.app.config.get("first_run_completed", False)),
            },
            "system_status": "INITIALIZING",
            "startup": {
                "steps": snapshot.get("steps", []),
                "progress": snapshot.get("progress", 0.0),
                "complete": snapshot.get("complete", False),
                "report": self.app.startup_report,
                "initialization": self.app.initialization,
            },
            "hardware_summary": {
                "os": hardware.os_name if hardware else "unknown",
                "cpu": hardware.cpu_model if hardware else "unknown",
                "ram": human_bytes(hardware.total_ram_bytes) if hardware else "unknown",
                "ram_available": human_bytes(hardware.available_ram_bytes) if hardware else "unknown",
                "gpus": [gpu.name for gpu in hardware.gpus] if hardware else [],
                "acceleration": hardware.acceleration if hardware else [],
                "tier": hardware.tier() if hardware else "unknown",
            },
            "interface": {
                "early": True,
                "url": self.app.server.url() if self.app.server else None,
            },
            "events": self.app.event_bus.stats(),
        }
