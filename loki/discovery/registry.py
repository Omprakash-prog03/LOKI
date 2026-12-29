"""Normalised model registry.

Merges the model lists reported by every provider into one de-duplicated view,
annotates each model with its hardware compatibility and exposes lookup helpers
used by the selector, the runtime manager and the UI.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional

from ..hardware.detect import HardwareProfile
from ..modelmeta import estimate_memory_requirement, quant_bits
from ..providers.base import ModelInfo, ProviderStatus, canonical_model_name, dedupe_models
from ..utils import utc_now_iso

GiB = 1024**3


@dataclass
class Compatibility:
    compatible: bool
    reason: str = ""
    required_bytes: Optional[int] = None
    available_bytes: Optional[int] = None
    utilization: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "compatible": self.compatible,
            "reason": self.reason,
            "required_bytes": self.required_bytes,
            "available_bytes": self.available_bytes,
            "utilization": round(self.utilization, 3) if self.utilization is not None else None,
        }


class ModelRegistry:
    """De-duplicated, hardware aware view over every discovered model."""

    def __init__(self, hardware: Optional[HardwareProfile] = None) -> None:
        self.hardware = hardware
        self._models: List[ModelInfo] = []
        self._by_key: Dict[str, ModelInfo] = {}
        self._statuses: List[ProviderStatus] = []
        self.updated_at: str = utc_now_iso()
        self.provider_errors: Dict[str, str] = {}

    # ------------------------------------------------------------------ #
    def rebuild(self, statuses: Iterable[ProviderStatus], hardware: Optional[HardwareProfile] = None) -> "ModelRegistry":
        if hardware is not None:
            self.hardware = hardware
        self._statuses = list(statuses)
        collected: List[ModelInfo] = []
        self.provider_errors = {}
        for status in self._statuses:
            if status.error and not status.models and not status.metadata.get("disabled"):
                self.provider_errors[status.provider] = status.error
            collected.extend(status.models)
        self._models = dedupe_models(collected)
        self._by_key = {model.key: model for model in self._models}
        for model in self._models:
            self._annotate(model)
        self.updated_at = utc_now_iso()
        return self

    def _annotate(self, model: ModelInfo) -> None:
        if not model.memory_required_bytes:
            model.memory_required_bytes = estimate_memory_requirement(
                model.parameter_count, model.quantization, model.context_window, model.size_bytes
            )
        if not model.parameter_size and model.parameter_count:
            model.parameter_size = (
                f"{int(model.parameter_count)}B"
                if model.parameter_count >= 1
                else f"{int(model.parameter_count * 1000)}M"
            )
        if model.quantization:
            model.metadata.setdefault("quant_bits", quant_bits(model.quantization))
        compatibility = self.compatibility(model)
        model.metadata["compatibility"] = compatibility.to_dict()
        if not compatibility.compatible and model.state not in {"api"}:
            if model.state == "loaded":
                model.metadata["compatibility_warning"] = compatibility.reason
            else:
                model.state = "incompatible"
                model.available = False

    # ------------------------------------------------------------------ #
    def compatibility(self, model: ModelInfo) -> Compatibility:
        required = model.memory_required_bytes
        if model.state == "api" or (model.provider and model.endpoint and not _is_local(model.endpoint)):
            # Remote models do not consume local memory.
            return Compatibility(True, "remote endpoint", None, None, None)
        if self.hardware is None:
            return Compatibility(True, "hardware profile unavailable", required, None, None)
        available = self.hardware.inference_budget_bytes()
        if required is None:
            return Compatibility(True, "size unknown", None, available, None)
        utilization = (required / available) if available else None
        if required > available:
            return Compatibility(
                False,
                f"needs {required / GiB:.1f} GB but only {available / GiB:.1f} GB is safely available",
                required,
                available,
                utilization,
            )
        if utilization is not None and utilization > 0.97:
            return Compatibility(
                True,
                "tight fit: memory pressure likely",
                required,
                available,
                utilization,
            )
        return Compatibility(True, "", required, available, utilization)

    # ------------------------------------------------------------------ #
    @property
    def models(self) -> List[ModelInfo]:
        return list(self._models)

    @property
    def statuses(self) -> List[ProviderStatus]:
        return list(self._statuses)

    def get(self, key: str) -> Optional[ModelInfo]:
        if key in self._by_key:
            return self._by_key[key]
        for model in self._models:
            if model.id == key:
                return model
        return None

    def filter(self, predicate: Callable[[ModelInfo], bool]) -> List[ModelInfo]:
        return [model for model in self._models if predicate(model)]

    def by_provider(self, provider_id: str) -> List[ModelInfo]:
        return [model for model in self._models if model.provider == provider_id]

    def loaded(self) -> List[ModelInfo]:
        return [model for model in self._models if model.loaded and model.available]

    def usable(self) -> List[ModelInfo]:
        return [
            model
            for model in self._models
            if model.available and model.state not in {"incompatible", "unavailable"}
        ]

    def cloud_models(self) -> List[ModelInfo]:
        return [model for model in self._models if model.state == "api"]

    def summary(self) -> Dict[str, Any]:
        states: Dict[str, int] = {}
        providers: Dict[str, int] = {}
        for model in self._models:
            states[model.state] = states.get(model.state, 0) + 1
            providers[model.provider] = providers.get(model.provider, 0) + 1
        return {
            "total": len(self._models),
            "usable": len(self.usable()),
            "loaded": len([m for m in self._models if m.loaded]),
            "by_state": states,
            "by_provider": providers,
            "provider_errors": dict(self.provider_errors),
            "updated_at": self.updated_at,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "models": [model.to_dict() for model in self._models],
            "summary": self.summary(),
            "providers": [status.to_dict() for status in self._statuses],
            "updated_at": self.updated_at,
        }

    # duplicate detection across providers ------------------------------ #
    def cross_provider_duplicates(self) -> List[List[ModelInfo]]:
        groups: Dict[str, List[ModelInfo]] = {}
        for model in self._models:
            key = canonical_model_name(model.name)
            size_bucket = int((model.size_bytes or 0) // (200 * 1024 * 1024))
            groups.setdefault(f"{key}|{size_bucket}", []).append(model)
        return [group for group in groups.values() if len({m.provider for m in group}) > 1]


def _is_local(endpoint: Optional[str]) -> bool:
    from ..utils import is_loopback

    return bool(endpoint) and is_loopback(endpoint)


__all__ = ["ModelRegistry", "Compatibility"]
