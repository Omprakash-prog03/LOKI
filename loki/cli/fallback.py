"""Local (in-process) probing used when the engine is not running.

The CLI must work with or without the engine.  When there is no engine we run
the *same* discovery code the engine uses — nothing is reimplemented for the
terminal.
"""

from __future__ import annotations

from typing import Any, Dict, List

from ..config import Config
from ..discovery.engine import DiscoveryEngine
from ..hardware.detect import detect_hardware
from ..paths import LokiPaths
from ..providers.registry import build_registry
from ..runtime.supervisor import ProcessSupervisor
from ..selection.selector import selection_preview


def local_discovery(paths: LokiPaths, deep: bool = True) -> Dict[str, Any]:
    """Run discovery in this process and return plain dictionaries."""
    try:
        config = Config(paths)
        hardware = detect_hardware(force=True)
        supervisor = ProcessSupervisor(paths)
        providers = build_registry(config, paths, hardware, supervisor)
        report = DiscoveryEngine(providers, hardware, config).run(deep=deep, use_cache=False)
    except Exception as exc:  # noqa: BLE001 - the CLI reports instead of crashing
        return {"providers": [], "models": [], "error": f"{type(exc).__name__}: {exc}"}

    provider_rows: List[Dict[str, Any]] = []
    for status in report.statuses:
        row = status.to_dict()
        row.setdefault("provider", status.provider)
        provider_rows.append(row)
    models: List[Dict[str, Any]] = []
    for model in report.registry.models:
        data = model.to_dict()
        data["provider"] = model.provider
        data["name"] = data.get("name") or model.name
        models.append(data)
    try:
        preview = selection_preview(report.registry, hardware, config, report.statuses)
    except Exception:  # noqa: BLE001 - preview is cosmetic
        preview = {}
    return {
        "selection": preview,
        "providers": provider_rows,
        "models": models,
        "hardware": report.hardware.to_dict() if getattr(report, "hardware", None) else None,
        "summary": report.summary() if hasattr(report, "summary") else None,
    }


__all__ = ["local_discovery"]
