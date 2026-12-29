"""Qt-free desktop state: what the window displays, derived from engine payloads.

Keeping this separate from the widgets means the *logic* of the desktop app
(which panel shows what, how progress is computed, when something is an error)
is unit-testable on machines where Qt cannot even load.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..utils import human_bytes, human_duration


def _get(data: Any, *path: str, default: Any = None) -> Any:
    current: Any = data
    for key in path:
        if not isinstance(current, dict):
            return default
        current = current.get(key)
        if current is None:
            return default
    return current


@dataclass
class BootSnapshot:
    """Real initialization progress published by the engine."""

    phase: str = "starting"
    ready: bool = False
    progress: float = 0.0
    steps: List[Dict[str, Any]] = field(default_factory=list)
    system_status: Optional[str] = None
    error: str = ""

    @classmethod
    def from_payload(cls, payload: Optional[Dict[str, Any]]) -> "BootSnapshot":
        if not payload:
            return cls()
        steps = payload.get("steps") or []
        return cls(
            phase=str(payload.get("phase") or "starting"),
            ready=bool(payload.get("ready")),
            progress=float(payload.get("progress") or 0.0),
            steps=[s for s in steps if isinstance(s, dict)],
            system_status=payload.get("system_status"),
            error=str(payload.get("error") or ""),
        )

    @property
    def current_step(self) -> Optional[Dict[str, Any]]:
        for step in self.steps:
            if step.get("status") == "running":
                return step
        for step in self.steps:
            if step.get("status") in {"pending", "queued"}:
                return step
        return self.steps[-1] if self.steps else None

    def summary(self) -> str:
        if self.ready:
            return f"Ready · {self.system_status or 'OPERATIONAL'}"
        step = self.current_step
        if step:
            detail = step.get("detail") or ""
            return f"{step.get('label') or step.get('key')}… {detail}".strip()
        return "Starting the LOKI engine…"


@dataclass
class ChatLine:
    role: str
    text: str
    at: str = ""
    conversation_id: str = ""
    model: str = ""
    error: bool = False
    degraded: bool = False


@dataclass
class StatusSnapshot:
    """Everything the desktop needs for one repaint."""

    connected: bool = False
    engine: Dict[str, Any] = field(default_factory=dict)
    boot: BootSnapshot = field(default_factory=BootSnapshot)
    status: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    hint: str = ""

    # -- derived ------------------------------------------------------- #
    @property
    def system_status(self) -> str:
        return str(_get(self.status, "system_status", default="") or _get(self.engine, "system_status", default="") or "INITIALIZING")

    @property
    def app_version(self) -> str:
        return str(_get(self.status, "app", "version", default="") or _get(self.engine, "version", default=""))

    @property
    def pid(self) -> Optional[int]:
        value = _get(self.engine, "pid") or _get(self.status, "app", "pid")
        try:
            return int(value) if value else None
        except (TypeError, ValueError):
            return None

    @property
    def uptime(self) -> str:
        seconds = _get(self.status, "app", "uptime_seconds") or _get(self.engine, "uptime_s") or 0
        return human_duration(float(seconds))

    @property
    def active_key(self) -> Optional[str]:
        return _get(self.status, "runtime", "active", "key")

    @property
    def active_model(self) -> Optional[str]:
        return _get(self.status, "runtime", "active", "model")

    @property
    def active_provider(self) -> Optional[str]:
        return _get(self.status, "runtime", "active", "provider")

    @property
    def lifecycle_state(self) -> str:
        return str(_get(self.status, "runtime", "lifecycle", "state", default="") or "—")

    @property
    def lifecycle_events(self) -> List[Dict[str, Any]]:
        events = _get(self.status, "runtime", "lifecycle", "events", default=[]) or []
        return [e for e in events if isinstance(e, dict)]

    @property
    def model_ready(self) -> bool:
        return bool(_get(self.status, "runtime", "ready"))

    @property
    def resources(self) -> Dict[str, Any]:
        live = self.status.get("resources") if isinstance(self.status, dict) else None
        if isinstance(live, dict) and live:
            return live
        return _get(self.status, "runtime", "resources", default={}) or {}

    @property
    def ram_text(self) -> str:
        res = self.resources
        used = res.get("ram_used_bytes")
        total = res.get("ram_total_bytes")
        if total is None:
            memory = _get(self.status, "hardware", "memory", default={}) or {}
            total = memory.get("total_bytes")
            available = memory.get("available_bytes")
            used = (total - available) if (total and available is not None) else None
        if total and used is not None:
            return f"{human_bytes(used)} / {human_bytes(total)}"
        if total:
            return human_bytes(total)
        return "—"

    @property
    def vram_text(self) -> str:
        res = self.resources
        total = res.get("vram_total_bytes")
        used = res.get("vram_used_bytes")
        if total:
            return f"{human_bytes(used or 0)} / {human_bytes(total)}"
        return "no GPU"

    @property
    def engine_rss_text(self) -> str:
        rss = _get(self.resources, "engine", "rss_bytes")
        return human_bytes(rss) if rss else "—"

    @property
    def runtime_rss_text(self) -> str:
        rss = self.resources.get("runtime_rss_bytes")
        if not rss:
            return "idle" if not self.model_ready else "—"
        return human_bytes(rss)

    @property
    def resource_lines(self) -> List[str]:
        lines = [f"RAM {self.ram_text}", f"VRAM {self.vram_text}", f"pressure {self.pressure}"]
        if self.resources.get("tier"):
            lines.append(f"tier {self.resources.get('tier')}")
        return lines

    @property
    def pressure(self) -> str:
        return str(self.resources.get("pressure") or "unknown")

    @property
    def guardian(self) -> Dict[str, Any]:
        return _get(self.status, "guardian", default={}) or {}

    @property
    def services(self) -> List[Dict[str, Any]]:
        services = _get(self.status, "services", "services", default=[]) or []
        if isinstance(services, dict):
            services = list(services.values())
        return [s for s in services if isinstance(s, dict)]

    @property
    def services_summary(self) -> str:
        services = self.services
        if not services:
            return "—"
        healthy = sum(1 for s in services if str(s.get("status") or "").lower() in {"ready", "running", "ok", "started"})
        return f"{healthy}/{len(services)} ready"

    @property
    def providers(self) -> List[Dict[str, Any]]:
        return _get(self.status, "discovery", "providers", default=[]) or []

    @property
    def models(self) -> List[Dict[str, Any]]:
        return _get(self.status, "models", "items", default=[]) or []

    @property
    def profile(self) -> str:
        return str(_get(self.status, "app", "operating_profile", default="") or _get(self.status, "settings", "operating_profile", default="") or "balanced")

    @property
    def hardware_lines(self) -> List[str]:
        hw = _get(self.status, "hardware", default={}) or {}
        summary = _get(self.status, "hardware_summary", default={}) or {}
        lines: List[str] = []
        cpu = hw.get("cpu") or {}
        if cpu.get("model"):
            lines.append(f"CPU: {cpu.get('model')} · {cpu.get('threads') or cpu.get('cores') or '?'} threads")
        ram = hw.get("memory") or {}
        total = ram.get("total_bytes") or summary.get("ram_total_bytes")
        if total:
            lines.append(f"RAM: {human_bytes(total)}")
        gpus = hw.get("gpus") or []
        if gpus:
            for gpu in gpus[:2]:
                lines.append(
                    f"GPU: {gpu.get('name')} · {human_bytes(gpu.get('vram_bytes') or gpu.get('memory_bytes') or 0)}"
                )
        else:
            lines.append("GPU: none detected")
        acceleration = hw.get("acceleration") or []
        if acceleration:
            lines.append(f"Acceleration: {', '.join(str(a) for a in acceleration)}")
        budget = summary.get("inference_budget_bytes") or hw.get("inference_budget_bytes")
        if budget:
            lines.append(f"Inference budget: {human_bytes(budget)}")
        return lines

    @property
    def header_status(self) -> str:
        if not self.connected:
            return "ENGINE OFFLINE"
        if not self.model_ready:
            return "NO MODEL ACTIVE"
        return f"{self.active_model} · {self.active_provider}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "system_status": self.system_status,
            "active_model": self.active_model,
            "active_provider": self.active_provider,
            "lifecycle": self.lifecycle_state,
            "model_ready": self.model_ready,
            "error": self.error,
            "hint": self.hint,
        }


def describe_error(error: str, hint: str = "") -> str:
    """One-line, human error text with the actionable part attached."""
    text = (error or "Unknown error").strip()
    if hint:
        return f"{text} — {hint.strip()}"
    return text


__all__ = ["BootSnapshot", "ChatLine", "StatusSnapshot", "describe_error"]
