"""Model metadata heuristics shared by discovery, selection and adapters.

Providers rarely expose parameter counts or quantisation for every model, so
LOKI derives them from the model name/tag when the provider API does not supply
the value.  Derived values are always flagged as ``heuristic`` in the model
metadata so the UI can distinguish measured facts from inference.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

GiB = 1024**3

# Approximate bits-per-weight for common GGUF quantisation schemes.
QUANT_BITS: Dict[str, float] = {
    "F32": 32.0,
    "F16": 16.0,
    "BF16": 16.0,
    "Q8_0": 8.5,
    "Q6_K": 6.6,
    "Q5_K_M": 5.7,
    "Q5_K_S": 5.6,
    "Q5_1": 6.0,
    "Q5_0": 5.5,
    "Q4_K_M": 4.85,
    "Q4_K_S": 4.58,
    "Q4_1": 5.0,
    "Q4_0": 4.55,
    "Q3_K_L": 4.3,
    "Q3_K_M": 3.9,
    "Q3_K_S": 3.5,
    "Q2_K": 2.6,
    "IQ4_XS": 4.25,
    "IQ4_NL": 4.5,
    "IQ3_M": 3.66,
    "IQ2_M": 2.7,
}

DEFAULT_QUANT_BITS = 4.85  # Q4_K_M is the most common default

_FAMILIES = {
    "llama": ("llama", "llama2", "llama3", "llama-3", "codellama", "vicuna", "alpaca"),
    "qwen": ("qwen", "qwen2", "qwen2.5", "qwen3"),
    "mistral": ("mistral", "mixtral", "magistral"),
    "gemma": ("gemma", "gemma2", "gemma3"),
    "phi": ("phi", "phi3", "phi4"),
    "deepseek": ("deepseek",),
    "gemma3": ("gemma3",),
    "granite": ("granite",),
    "smollm": ("smollm",),
    "nomic": ("nomic", "bge", "e5", "all-minilm", "mxbai"),
    "command": ("command-r", "command"),
    "yi": ("yi",),
    "stablelm": ("stablelm",),
    "olmo": ("olmo",),
    "gpt-oss": ("gpt-oss", "gptoss"),
}

_PARAM_RE = re.compile(r"(?:^|[^a-z0-9])(\d+(?:\.\d+)?)\s*[xX]\s*(\d+(?:\.\d+)?)\s*[bB](?![a-z0-9])")
_PARAM_SIMPLE_RE = re.compile(r"(?:^|[^a-z0-9])(\d+(?:\.\d+)?)\s*[bB](?![a-z0-9])")
_PARAM_M_RE = re.compile(r"(?:^|[^a-z0-9])(\d+(?:\.\d+)?)\s*[mM](?![a-zA-Z0-9])")
_QUANT_RE = re.compile(
    r"\b(IQ\d+[A-Z0-9_]*|Q\d+(?:_[A-Z0-9]+)*|F16|F32|BF16)\b", re.IGNORECASE
)


def canonical_quant(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    normalized = str(value).strip().upper().replace("-", "_")
    normalized = re.sub(r"_+", "_", normalized)
    if normalized in QUANT_BITS:
        return normalized
    match = _QUANT_RE.search(normalized)
    return match.group(1).upper() if match else None


def quant_bits(quant: Optional[str]) -> float:
    key = canonical_quant(quant)
    if key and key in QUANT_BITS:
        return QUANT_BITS[key]
    return DEFAULT_QUANT_BITS


def parse_parameter_size(name: str) -> Tuple[Optional[str], Optional[float]]:
    """Return ``("7B", 7.0)`` for ``qwen2.5:7b-instruct``."""
    if not name:
        return None, None
    text = str(name)
    moe = _PARAM_RE.search(text)
    if moe:
        count = float(moe.group(1)) * float(moe.group(2))
        return f"{moe.group(1)}x{moe.group(2)}B", round(count, 2)
    simple = _PARAM_SIMPLE_RE.search(text)
    if simple:
        value = float(simple.group(1))
        if 0.1 <= value <= 2000:
            label = f"{int(value)}B" if value == int(value) else f"{value}B"
            return label, value
    millions = _PARAM_M_RE.search(text)
    if millions:
        value = float(millions.group(1)) / 1000.0
        if 0.01 <= value <= 2.0:
            return f"{int(float(millions.group(1)))}M", round(value, 3)
    return None, None


def parse_quantization(name: str) -> Optional[str]:
    if not name:
        return None
    match = _QUANT_RE.search(str(name))
    return match.group(1).upper() if match else None


def detect_family(name: str) -> Optional[str]:
    lowered = (name or "").lower()
    for family, needles in _FAMILIES.items():
        for needle in needles:
            if needle in lowered:
                return family
    return None


def capability_hints(name: str, family: Optional[str] = None) -> Dict[str, bool]:
    """Name based capability *hints* (never treated as measured facts)."""
    lowered = (name or "").lower()
    fam = (family or detect_family(name) or "").lower()
    vision = any(token in lowered for token in ("vision", "-vl", "vl:", "llava", "moondream", "bakllava")) or lowered.endswith("vl")
    embedding = fam in {"nomic"} or any(
        token in lowered for token in ("embed", "bge", "e5-", "minilm")
    )
    tools = any(
        token in lowered
        for token in ("tool", "functionary", "hermes", "qwen", "mistral", "llama-3", "llama3", "granite", "command-r", "gpt-oss", "deepseek")
    ) or fam in {"qwen", "mistral", "llama", "granite", "deepseek", "command", "gpt-oss"}
    return {"vision": bool(vision), "embeddings": bool(embedding), "tools": bool(tools) and not embedding}


def guess_context_window(name: str, family: Optional[str] = None) -> Optional[int]:
    fam = (family or detect_family(name) or "").lower()
    defaults = {
        "llama": 8192,
        "qwen": 32768,
        "mistral": 32768,
        "gemma": 8192,
        "gemma3": 32768,
        "phi": 4096,
        "deepseek": 32768,
        "granite": 131072,
        "smollm": 8192,
        "command": 131072,
        "gpt-oss": 131072,
        "yi": 32768,
    }
    return defaults.get(fam)


def estimate_memory_requirement(
    parameter_count_billions: Optional[float],
    quantization: Optional[str] = None,
    context_window: Optional[int] = None,
    size_bytes: Optional[int] = None,
    overhead: float = 1.18,
) -> Optional[int]:
    """Estimate resident memory in bytes.

    ``size_bytes`` (actual weights on disk) is preferred when available because
    it is measured.  Otherwise estimate from parameter count and quantisation,
    then add a KV-cache allowance proportional to the context window.
    """
    if size_bytes and size_bytes > 0:
        weights = float(size_bytes)
    elif parameter_count_billions and parameter_count_billions > 0:
        bits = quant_bits(quantization)
        weights = parameter_count_billions * 1e9 * bits / 8.0
    else:
        return None

    kv_cache = 0.0
    if context_window and parameter_count_billions:
        # ~ 2 bytes per KV element, roughly 0.12 MB per 1K context per 1B params.
        kv_cache = (context_window / 1024.0) * parameter_count_billions * 0.12 * 1024 * 1024
    elif context_window:
        kv_cache = (context_window / 1024.0) * 64 * 1024 * 1024
    else:
        kv_cache = 256 * 1024 * 1024
    return int(weights * overhead + kv_cache)


def enrich_from_name(
    name: str,
    *,
    family: Optional[str] = None,
    quantization: Optional[str] = None,
    parameter_size: Optional[str] = None,
    parameter_count: Optional[float] = None,
    context_window: Optional[int] = None,
    size_bytes: Optional[int] = None,
) -> Dict[str, Any]:
    """Fill the gaps in a provider's metadata using the model name."""
    derived: Dict[str, Any] = {}
    if not family:
        family = detect_family(name)
        if family:
            derived["family"] = True
    if not quantization:
        quantization = parse_quantization(name)
        if quantization:
            derived["quantization"] = True
    if parameter_count is None:
        label, count = parse_parameter_size(name)
        if count is not None:
            parameter_count = count
            parameter_size = parameter_size or label
            derived["parameter_size"] = True
    if not context_window:
        guessed = guess_context_window(name, family)
        if guessed:
            context_window = guessed
            derived["context_window"] = True
    hints = capability_hints(name, family)
    memory = estimate_memory_requirement(
        parameter_count, quantization, context_window, size_bytes
    )
    return {
        "family": family,
        "quantization": quantization,
        "parameter_size": parameter_size,
        "parameter_count": parameter_count,
        "context_window": context_window,
        "vision": hints["vision"],
        "tools": hints["tools"],
        "embeddings": hints["embeddings"],
        "memory_required_bytes": memory,
        "derived": derived,
    }


def human_parameters(count: Optional[float]) -> Optional[str]:
    if not count:
        return None
    if count < 1:
        return f"{int(count * 1000)}M"
    return f"{count:g}B"


__all__ = [
    "QUANT_BITS",
    "canonical_quant",
    "quant_bits",
    "parse_parameter_size",
    "parse_quantization",
    "detect_family",
    "capability_hints",
    "guess_context_window",
    "estimate_memory_requirement",
    "enrich_from_name",
    "human_parameters",
    "GiB",
]
