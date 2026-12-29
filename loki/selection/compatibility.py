"""Hardware/model compatibility maths.

These are engineering estimates, not benchmarks.  Every number is derived from
measured hardware facts (RAM, VRAM, cores) and model metadata, with the formulas
documented here so the UI can explain *why* a model was chosen.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from ..hardware.detect import HardwareProfile
from ..modelmeta import estimate_memory_requirement, quant_bits
from ..providers.base import ModelInfo

GiB = 1024**3

# Rough decode throughput model: tokens/second per billion parameters, scaled by
# quantisation and by whether the weights fit in VRAM.
_CPU_BASE_TPS_PER_BILLION = 9.0
_GPU_SPEEDUP = 7.0
_QUANT_SPEED_FACTOR = {"Q8_0": 0.85, "Q6_K": 0.95, "Q5_K_M": 1.0, "Q4_K_M": 1.08, "Q4_0": 1.12, "Q3_K_M": 1.2, "Q2_K": 1.35}


@dataclass
class FitResult:
    fits: bool
    required_bytes: Optional[int]
    budget_bytes: int
    utilization: Optional[float]
    in_vram: bool
    reason: str = ""


def estimate_required_memory(model: ModelInfo) -> Optional[int]:
    if model.memory_required_bytes:
        return model.memory_required_bytes
    return estimate_memory_requirement(
        model.parameter_count, model.quantization, model.context_window, model.size_bytes
    )


def evaluate_fit(model: ModelInfo, hardware: Optional[HardwareProfile]) -> FitResult:
    required = estimate_required_memory(model)
    if hardware is None:
        return FitResult(True, required, 0, None, False, "hardware profile unavailable")
    budget = hardware.inference_budget_bytes()
    if required is None:
        return FitResult(True, None, budget, None, False, "size unknown")
    in_vram = bool(hardware.vram_free_bytes) and required <= hardware.vram_free_bytes * 0.9
    if required > budget:
        return FitResult(
            False,
            required,
            budget,
            required / budget if budget else None,
            in_vram,
            f"requires {required / GiB:.1f} GB, budget is {budget / GiB:.1f} GB",
        )
    return FitResult(True, required, budget, required / budget if budget else None, in_vram)


def estimate_tokens_per_second(model: ModelInfo, hardware: Optional[HardwareProfile]) -> Optional[float]:
    """Very coarse decode throughput estimate used only for ranking."""
    params = model.parameter_count
    if not params or hardware is None:
        return None
    quant = (model.quantization or "").upper()
    quant_factor = _QUANT_SPEED_FACTOR.get(quant, 1.0)
    cores = max(1, hardware.cpu_threads or 1)
    cpu_tps = (_CPU_BASE_TPS_PER_BILLION / max(params, 0.2)) * (cores / 4.0) ** 0.65 * quant_factor
    fit = evaluate_fit(model, hardware)
    if fit.in_vram:
        return round(cpu_tps * _GPU_SPEEDUP, 2)
    # Partial offload still helps; blend conservatively.
    if hardware.vram_free_bytes and model.size_bytes:
        ratio = min(1.0, hardware.vram_free_bytes / max(model.size_bytes, 1))
        return round(cpu_tps * (1.0 + (_GPU_SPEEDUP - 1.0) * ratio * 0.6), 2)
    return round(cpu_tps, 2)


def context_satisfies(model: ModelInfo, required: int) -> bool:
    if not model.context_window:
        return True  # unknown: do not exclude
    return model.context_window >= required


def quantization_quality(model: ModelInfo) -> float:
    """0..1 quality/space trade-off score."""
    bits = quant_bits(model.quantization)
    if bits >= 16:
        return 0.99
    if bits >= 8:
        return 0.95
    if bits >= 6:
        return 0.90
    if bits >= 5:
        return 0.84
    if bits >= 4.5:
        return 0.78
    if bits >= 4.0:
        return 0.72
    if bits >= 3.0:
        return 0.58
    return 0.40


def explain(model: ModelInfo, hardware: Optional[HardwareProfile]) -> dict:
    fit = evaluate_fit(model, hardware)
    return {
        "required_bytes": fit.required_bytes,
        "required_gb": round(fit.required_bytes / GiB, 2) if fit.required_bytes else None,
        "budget_gb": round(fit.budget_bytes / GiB, 2) if fit.budget_bytes else None,
        "utilization": round(fit.utilization, 3) if fit.utilization is not None else None,
        "fits": fit.fits,
        "in_vram": fit.in_vram,
        "estimated_tokens_per_second": estimate_tokens_per_second(model, hardware),
        "quantization_bits": quant_bits(model.quantization),
        "reason": fit.reason,
    }


__all__ = [
    "FitResult",
    "estimate_required_memory",
    "evaluate_fit",
    "estimate_tokens_per_second",
    "context_satisfies",
    "quantization_quality",
    "explain",
]
