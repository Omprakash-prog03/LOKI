"""Discovery package: providers, processes, model files and the model registry.

``loki.discovery.engine`` is imported lazily so that low level modules
(``modelfiles``, ``processes``) can be used by provider adapters without
creating an import cycle back through ``loki.providers``.
"""

from __future__ import annotations

from typing import Any

from .modelfiles import ModelFile, default_model_roots, scan_model_files
from .processes import (
    ProcessInfo,
    find_processes,
    listening_ports,
    list_processes,
    owns_process,
    process_alive,
    runtime_process_evidence,
)
from .registry import Compatibility, ModelRegistry

_LAZY = {
    "DiscoveryEngine": (".engine", "DiscoveryEngine"),
    "DiscoveryReport": (".engine", "DiscoveryReport"),
}

__all__ = [
    "DiscoveryEngine",
    "DiscoveryReport",
    "ModelRegistry",
    "Compatibility",
    "ModelFile",
    "scan_model_files",
    "default_model_roots",
    "ProcessInfo",
    "list_processes",
    "find_processes",
    "process_alive",
    "owns_process",
    "listening_ports",
    "runtime_process_evidence",
]


def __getattr__(name: str) -> Any:
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(target[0], __name__)
    value = getattr(module, target[1])
    globals()[name] = value
    return value
