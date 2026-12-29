"""Universal AI provider layer."""

from .base import (
    GenerationResult,
    HealthReport,
    InferenceTest,
    ModelInfo,
    ProviderAdapter,
    ProviderCapabilities,
    ProviderStatus,
    canonical_model_name,
    dedupe_models,
)
from .registry import ProviderRegistry, build_registry

__all__ = [
    "ProviderAdapter",
    "ProviderCapabilities",
    "ProviderStatus",
    "ModelInfo",
    "HealthReport",
    "GenerationResult",
    "InferenceTest",
    "dedupe_models",
    "canonical_model_name",
    "ProviderRegistry",
    "build_registry",
]
