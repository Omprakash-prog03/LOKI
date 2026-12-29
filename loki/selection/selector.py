"""Intelligent default model selection.

The selector answers one question: *given this machine, this catalogue of models
and the user's operating profile, which model should LOKI load?*

It is deliberately not "pick the largest model".  Each candidate is scored on
memory fit, quantisation quality, context window, tool support, estimated
throughput, liveness and explicit user preference; the resulting score is
explainable and is surfaced in the UI.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..discovery.registry import ModelRegistry
from ..hardware.detect import HardwareProfile
from ..logging_setup import get_logger
from ..providers.base import ModelInfo, ProviderStatus
from .compatibility import (
    evaluate_fit,
    estimate_tokens_per_second,
    quantization_quality,
)

log = get_logger("selection")

GiB = 1024**3

PROFILE_RULES: Dict[str, Dict[str, Any]] = {
    "lightweight": {
        "label": "Lightweight",
        "description": "Fast, low memory use. Good for older laptops and low RAM machines.",
        "target_utilization": 0.45,
        "preferred_parameters": (0.5, 4.0),
        "min_context": 4096,
        "prefer_tools": False,
        "max_utilization": 0.75,
        "weights": {"fit": 0.24, "quality": 0.16, "speed": 0.22, "context": 0.10, "capability": 0.10, "liveness": 0.18},
    },
    "balanced": {
        "label": "Balanced",
        "description": "Everyday assistant use: capable models that still leave headroom.",
        "target_utilization": 0.62,
        "preferred_parameters": (3.0, 14.0),
        "min_context": 8192,
        "prefer_tools": True,
        "max_utilization": 0.92,
        "weights": {"fit": 0.24, "quality": 0.24, "speed": 0.12, "context": 0.12, "capability": 0.14, "liveness": 0.14},
    },
    "performance": {
        "label": "Performance",
        "description": "Largest model that fits comfortably, best tool use and long context.",
        "target_utilization": 0.82,
        "preferred_parameters": (7.0, 70.0),
        "min_context": 16384,
        "prefer_tools": True,
        "max_utilization": 0.97,
        "weights": {"fit": 0.20, "quality": 0.28, "speed": 0.10, "context": 0.16, "capability": 0.16, "liveness": 0.10},
    },
}

_EMBEDDING_HINTS = ("embed", "bge", "minilm", "e5-", "mxbai", "nomic-embed")


@dataclass
class Candidate:
    model: ModelInfo
    score: float
    components: Dict[str, float]
    reasons: List[str] = field(default_factory=list)
    compatible: bool = True
    excluded_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.model.key,
            "id": self.model.id,
            "provider": self.model.provider,
            "name": self.model.name,
            "score": round(self.score, 3),
            "components": {k: round(v, 3) for k, v in self.components.items()},
            "reasons": list(self.reasons),
            "compatible": self.compatible,
            "excluded_reason": self.excluded_reason,
            "parameter_size": self.model.parameter_size,
            "quantization": self.model.quantization,
            "context_window": self.model.context_window,
            "memory_required_bytes": self.model.memory_required_bytes,
            "loaded": self.model.loaded,
        }


@dataclass
class SelectionResult:
    model: Optional[ModelInfo]
    provider: Optional[str]
    profile: str
    reason: str
    candidates: List[Candidate] = field(default_factory=list)
    excluded: List[Candidate] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.model is not None

    def ranked_models(self, limit: int = 5) -> List[ModelInfo]:
        return [candidate.model for candidate in self.candidates[:limit]]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "profile": self.profile,
            "reason": self.reason,
            "selected": self.model.to_dict() if self.model else None,
            "candidates": [candidate.to_dict() for candidate in self.candidates[:10]],
            "excluded": [candidate.to_dict() for candidate in self.excluded[:10]],
        }


def is_chat_model(model: ModelInfo) -> bool:
    name = (model.name or model.id or "").lower()
    if any(hint in name for hint in _EMBEDDING_HINTS):
        return False
    model_type = str(model.metadata.get("model_type") or "").lower()
    if model_type in {"embeddings", "embedding"}:
        return False
    if model.embeddings and not model.tools and not model.vision:
        return False
    return True


def rank_models(
    registry: ModelRegistry,
    hardware: Optional[HardwareProfile],
    profile: str = "balanced",
    config: Any = None,
    statuses: Optional[Sequence[ProviderStatus]] = None,
    include_unavailable: bool = False,
) -> tuple[List[Candidate], List[Candidate]]:
    """Return ``(ranked_candidates, excluded)``."""
    rules = PROFILE_RULES.get(profile, PROFILE_RULES["balanced"])
    weights = rules["weights"]
    budget = hardware.inference_budget_bytes() if hardware else 0
    preferred_provider = config.get("preferred.provider") if config else None
    preferred_model = config.get("preferred.model") if config else None
    pinned = bool(config.get("preferred.pinned", False)) if config else False
    cloud_allowed = bool(config.cloud_enabled) if config else False
    reachable = {status.provider: status.reachable for status in (statuses or registry.statuses)}

    candidates: List[Candidate] = []
    excluded: List[Candidate] = []

    for model in registry.models:
        candidate = Candidate(model=model, score=0.0, components={})
        reason = _exclusion_reason(model, hardware, rules, cloud_allowed)
        if reason:
            candidate.compatible = False
            candidate.excluded_reason = reason
            excluded.append(candidate)
            continue

        fit = evaluate_fit(model, hardware)
        components = {
            "fit": _fit_score(fit.utilization, rules["target_utilization"], in_vram=fit.in_vram),
            "quality": _quality_score(model, rules),
            "speed": _speed_score(estimate_tokens_per_second(model, hardware)),
            "context": _context_score(model, int(rules["min_context"])),
            "capability": _capability_score(model, rules),
            "liveness": _liveness_score(model, reachable.get(model.provider, False)),
        }
        total = sum(weights[key] * components[key] for key in weights)
        reasons: List[str] = []

        # Explicit user preference: strong, but never overrides hard exclusion.
        if preferred_provider and model.provider == preferred_provider:
            total += 0.12
            reasons.append(f"preferred provider ({preferred_provider})")
        if preferred_model and model.id == preferred_model:
            total += 0.22 if pinned else 0.15
            reasons.append("preferred model")
        if model.loaded:
            total += 0.08
            reasons.append("already loaded in memory")
        if fit.in_vram:
            reasons.append("fits fully in GPU memory")
        elif fit.utilization is not None and budget:
            reasons.append(f"uses ~{fit.utilization * 100:.0f}% of the safe memory budget")
        if model.tools and rules["prefer_tools"]:
            reasons.append("supports tool calling")
        if model.vision:
            reasons.append("supports vision")
        if model.quantization:
            reasons.append(f"{model.quantization} quantisation")
        if model.parameter_size:
            reasons.append(f"{model.parameter_size} parameters")
        if not reachable.get(model.provider, False):
            reasons.append("provider runtime not running yet")

        candidate.score = round(min(1.5, total), 4)
        candidate.components = components
        candidate.reasons = reasons
        candidates.append(candidate)

    candidates.sort(key=lambda c: (-c.score, -(c.model.parameter_count or 0), c.model.name))
    excluded.sort(key=lambda c: c.model.name)
    return candidates, excluded


def _exclusion_reason(
    model: ModelInfo, hardware: Optional[HardwareProfile], rules: Dict[str, Any], cloud_allowed: bool
) -> Optional[str]:
    if not is_chat_model(model):
        return "embedding model (not a chat model)"
    if model.state == "incompatible":
        return model.metadata.get("compatibility", {}).get("reason") or "incompatible with this hardware"
    if model.state == "unavailable" and not model.loaded:
        return "provider reports this model as unavailable"
    if model.state == "api" and not cloud_allowed:
        return "cloud model requires explicit user permission"
    if model.loaded:
        return None  # something is already running: always a candidate
    fit = evaluate_fit(model, hardware)
    if not fit.fits:
        return fit.reason or "does not fit in available memory"
    max_util = float(rules.get("max_utilization", 0.95))
    if fit.utilization is not None and fit.utilization > max_util:
        return (
            f"too large for the {rules.get('label', 'selected')} profile "
            f"({fit.utilization * 100:.0f}% of budget)"
        )
    return None


def _fit_score(utilization: Optional[float], target: float, in_vram: bool = False) -> float:
    if utilization is None:
        return 0.5
    # Overshooting the profile's target is risky (memory pressure, swapping), so
    # it decays quickly.  Undershooting is merely wasteful: the same Gaussian
    # with a much wider sigma keeps the reward for using available capacity
    # without punishing genuinely small models.
    deviation = utilization - target
    sigma = 0.22 if deviation >= 0 else 0.55
    score = math.exp(-(deviation**2) / (2 * sigma**2))
    if utilization > 0.95:
        score *= 0.5
    if in_vram:
        score = min(1.0, score * 1.15)
    return max(0.0, min(1.0, score))


def _quality_score(model: ModelInfo, rules: Dict[str, Any]) -> float:
    quality = quantization_quality(model)
    low, high = rules["preferred_parameters"]
    params = model.parameter_count
    if not params:
        return quality * 0.6
    if low <= params <= high:
        size_score = 1.0
    elif params < low:
        size_score = max(0.25, params / low)
    else:
        size_score = max(0.3, high / params)
    return max(0.0, min(1.0, 0.45 * quality + 0.55 * size_score))


def _speed_score(tps: Optional[float]) -> float:
    if not tps or tps <= 0:
        return 0.5
    # 1 tps is unusable, 20+ tps is snappy.
    return max(0.0, min(1.0, math.log10(1 + tps) / math.log10(21)))


def _context_score(model: ModelInfo, minimum: int) -> float:
    ctx = model.context_window
    if not ctx:
        return 0.5
    if ctx < minimum:
        return max(0.0, ctx / minimum * 0.6)
    # Reward up to 32k, then flatten (longer contexts cost memory).
    return max(0.0, min(1.0, 0.6 + 0.4 * min(1.0, (ctx - minimum) / max(1, 32768 - minimum))))


def _capability_score(model: ModelInfo, rules: Dict[str, Any]) -> float:
    score = 0.35
    if model.tools:
        score += 0.45 if rules["prefer_tools"] else 0.2
    if model.vision:
        score += 0.15
    if model.embeddings:
        score += 0.05
    return max(0.0, min(1.0, score))


def _liveness_score(model: ModelInfo, reachable: bool) -> float:
    if model.loaded:
        return 1.0
    if reachable:
        return 0.85
    return 0.45


def select_model(
    registry: ModelRegistry,
    hardware: Optional[HardwareProfile],
    profile: str = "balanced",
    config: Any = None,
    statuses: Optional[Sequence[ProviderStatus]] = None,
    exclude_keys: Optional[Iterable[str]] = None,
    include_unavailable: bool = False,
) -> SelectionResult:
    """Pick the best model, or explain why none is usable."""
    profile = profile if profile in PROFILE_RULES else "balanced"
    candidates, excluded = rank_models(
        registry, hardware, profile, config, statuses, include_unavailable=include_unavailable
    )
    blocked = set(exclude_keys or ())
    filtered: List[Candidate] = []
    for candidate in candidates:
        if candidate.model.key in blocked or candidate.model.id in blocked:
            candidate.excluded_reason = "excluded by the caller (previous failure)"
            excluded.append(candidate)
            continue
        filtered.append(candidate)
    candidates = filtered

    if not candidates:
        return SelectionResult(
            model=None,
            provider=None,
            profile=profile,
            reason=(
                "No compatible model was found. "
                f"{len(excluded)} candidate(s) were rejected (memory, availability or consent)."
            ),
            candidates=[],
            excluded=excluded,
        )

    best = candidates[0]
    reason = f"Best {PROFILE_RULES[profile]['label'].lower()} match: {best.model.name}"
    if best.reasons:
        reason += " — " + "; ".join(best.reasons[:4])
    log.info("Selected model %s (%s) score=%.3f", best.model.key, profile, best.score)
    return SelectionResult(
        model=best.model,
        provider=best.model.provider,
        profile=profile,
        reason=reason,
        candidates=candidates,
        excluded=excluded,
    )


def selection_preview(
    registry: ModelRegistry,
    hardware: Optional[HardwareProfile],
    config: Any = None,
    statuses: Optional[Sequence[ProviderStatus]] = None,
) -> Dict[str, Any]:
    """Score every model under all three profiles (used by the AI settings UI)."""
    preview: Dict[str, Any] = {}
    for profile in PROFILE_RULES:
        result = select_model(registry, hardware, profile, config, statuses)
        preview[profile] = {
            "selected": result.model.key if result.model else None,
            "reason": result.reason,
            "top": [candidate.to_dict() for candidate in result.candidates[:5]],
        }
    return preview


__all__ = [
    "PROFILE_RULES",
    "Candidate",
    "SelectionResult",
    "rank_models",
    "select_model",
    "selection_preview",
    "is_chat_model",
]
