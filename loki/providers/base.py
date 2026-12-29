"""Universal provider contract.

Everything the LOKI core knows about AI backends is expressed here.  The core
application never assumes a particular provider, model name, endpoint shape or
API dialect: it talks to :class:`ProviderAdapter` only.
"""

from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional

from ..errors import CapabilityNotSupported, ProviderError, ProviderUnavailable
from ..hardware.detect import HardwareProfile
from ..logging_setup import get_logger
from ..paths import LokiPaths, os_family
from ..utils import human_bytes, monotonic, utc_now_iso

log = get_logger("providers")


# --------------------------------------------------------------------------- #
# normalised model record
# --------------------------------------------------------------------------- #
MODEL_STATES = (
    "installed",      # weights present / served, not in memory
    "loaded",         # currently resident in the provider's memory
    "api",            # available only through a remote/API endpoint
    "unavailable",    # present but cannot be served right now
    "incompatible",   # cannot run on this hardware
)


@dataclass
class ModelInfo:
    provider: str
    id: str
    name: str
    family: Optional[str] = None
    parameter_size: Optional[str] = None
    parameter_count: Optional[float] = None  # billions
    quantization: Optional[str] = None
    context_window: Optional[int] = None
    size_bytes: Optional[int] = None
    vision: bool = False
    tools: bool = False
    embeddings: bool = False
    loaded: bool = False
    available: bool = True
    state: str = "installed"
    endpoint: Optional[str] = None
    memory_required_bytes: Optional[int] = None
    modified_at: Optional[str] = None
    source: str = "api"
    metadata: Dict[str, Any] = field(default_factory=dict)
    discovered_at: str = field(default_factory=utc_now_iso)

    @property
    def key(self) -> str:
        """Globally unique identifier: ``provider::model``."""
        return f"{self.provider}::{self.id}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "provider": self.provider,
            "id": self.id,
            "name": self.name,
            "family": self.family,
            "parameter_size": self.parameter_size,
            "parameter_count": self.parameter_count,
            "quantization": self.quantization,
            "context_window": self.context_window,
            "size_bytes": self.size_bytes,
            "size_human": human_bytes(self.size_bytes) if self.size_bytes else None,
            "vision": self.vision,
            "tools": self.tools,
            "embeddings": self.embeddings,
            "loaded": self.loaded,
            "available": self.available,
            "state": self.state,
            "endpoint": self.endpoint,
            "memory_required_bytes": self.memory_required_bytes,
            "memory_required_human": human_bytes(self.memory_required_bytes)
            if self.memory_required_bytes
            else None,
            "modified_at": self.modified_at,
            "source": self.source,
            "metadata": self.metadata,
            "discovered_at": self.discovered_at,
        }


@dataclass
class ProviderCapabilities:
    can_start_runtime: bool = False
    can_stop_runtime: bool = False
    can_load_model: bool = False
    can_unload_model: bool = False
    supports_streaming: bool = True
    supports_tools: bool = False
    supports_vision: bool = False
    supports_embeddings: bool = False
    supports_openai_api: bool = False
    is_cloud: bool = False
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "can_start_runtime": self.can_start_runtime,
            "can_stop_runtime": self.can_stop_runtime,
            "can_load_model": self.can_load_model,
            "can_unload_model": self.can_unload_model,
            "supports_streaming": self.supports_streaming,
            "supports_tools": self.supports_tools,
            "supports_vision": self.supports_vision,
            "supports_embeddings": self.supports_embeddings,
            "supports_openai_api": self.supports_openai_api,
            "is_cloud": self.is_cloud,
            "notes": list(self.notes),
        }


@dataclass
class ProviderStatus:
    provider: str
    display_name: str
    installed: bool = False
    running: bool = False
    reachable: bool = False
    version: Optional[str] = None
    executable: Optional[str] = None
    endpoint: Optional[str] = None
    storage_dirs: List[str] = field(default_factory=list)
    models: List[ModelInfo] = field(default_factory=list)
    error: Optional[str] = None
    evidence: List[str] = field(default_factory=list)
    discovery_ms: float = 0.0
    health: Optional["HealthReport"] = None
    capabilities: Optional[ProviderCapabilities] = None
    managed_by_loki: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)
    discovered_at: str = field(default_factory=utc_now_iso)

    @property
    def usable(self) -> bool:
        return self.reachable and bool(self.models)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "display_name": self.display_name,
            "installed": self.installed,
            "running": self.running,
            "reachable": self.reachable,
            "version": self.version,
            "executable": self.executable,
            "endpoint": self.endpoint,
            "storage_dirs": list(self.storage_dirs),
            "models": [m.to_dict() for m in self.models],
            "model_count": len(self.models),
            "error": self.error,
            "evidence": list(self.evidence),
            "discovery_ms": round(self.discovery_ms, 2),
            "health": self.health.to_dict() if self.health else None,
            "capabilities": self.capabilities.to_dict() if self.capabilities else None,
            "managed_by_loki": self.managed_by_loki,
            "metadata": self.metadata,
            "usable": self.usable,
            "discovered_at": self.discovered_at,
        }


@dataclass
class HealthReport:
    provider: str
    healthy: bool
    latency_ms: Optional[float] = None
    detail: str = ""
    checked_at: str = field(default_factory=utc_now_iso)
    endpoint: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "healthy": self.healthy,
            "latency_ms": round(self.latency_ms, 2) if self.latency_ms is not None else None,
            "detail": self.detail,
            "checked_at": self.checked_at,
            "endpoint": self.endpoint,
        }


@dataclass
class GenerationResult:
    provider: str
    model: str
    text: str
    finish_reason: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    duration_ms: float = 0.0
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> Optional[int]:
        if self.prompt_tokens is None and self.completion_tokens is None:
            return None
        return (self.prompt_tokens or 0) + (self.completion_tokens or 0)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "text": self.text,
            "finish_reason": self.finish_reason,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "duration_ms": round(self.duration_ms, 2),
            "tool_calls": self.tool_calls,
        }


@dataclass
class InferenceTest:
    passed: bool
    provider: str
    model: str
    response: str = ""
    latency_ms: Optional[float] = None
    error: Optional[str] = None
    checked_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "passed": self.passed,
            "provider": self.provider,
            "model": self.model,
            "response": self.response[:500],
            "latency_ms": round(self.latency_ms, 2) if self.latency_ms is not None else None,
            "error": self.error,
            "checked_at": self.checked_at,
        }


# --------------------------------------------------------------------------- #
# adapter contract
# --------------------------------------------------------------------------- #
class ProviderAdapter(abc.ABC):
    """Abstract base class every inference backend implements."""

    id: str = "base"
    display_name: str = "Base Provider"
    default_endpoint: str = ""
    requires_consent: bool = False  # cloud providers demand explicit permission

    def __init__(
        self,
        config: Any,
        paths: LokiPaths,
        hardware: Optional[HardwareProfile] = None,
        supervisor: Any = None,
    ) -> None:
        self.config = config
        self.paths = paths
        self.hardware = hardware
        self.supervisor = supervisor
        self.log = get_logger(f"providers.{self.id}")
        self._status: Optional[ProviderStatus] = None
        self._status_ts: float = 0.0

    # -- configuration -------------------------------------------------- #
    @property
    def settings(self) -> Dict[str, Any]:
        return self.config.provider_settings(self.id)

    @property
    def endpoint(self) -> str:
        raw = self.settings.get("endpoint") or self.default_endpoint
        return str(raw).rstrip("/")

    @property
    def enabled(self) -> bool:
        return bool(self.settings.get("enabled", True))

    @property
    def endpoint_host_port(self) -> tuple[str, int]:
        from ..utils import parse_endpoint

        return parse_endpoint(self.endpoint)

    @property
    def is_cloud(self) -> bool:
        return bool(self.capabilities().is_cloud)

    def consent_granted(self) -> bool:
        if not self.requires_consent:
            return True
        return bool(self.config.cloud_enabled)

    def require_consent(self) -> None:
        if not self.consent_granted():
            raise CapabilityNotSupported(
                "This cloud provider requires explicit user permission before use",
                provider=self.id,
            )

    # -- discovery ------------------------------------------------------ #
    @abc.abstractmethod
    def discover(self, deep: bool = True) -> ProviderStatus:
        """Locate the provider, its endpoint, version and models."""

    @abc.abstractmethod
    def health(self) -> HealthReport:
        """Cheap liveness probe."""

    def list_models(self) -> List[ModelInfo]:
        return list(self.discover(deep=False).models)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities()

    # -- runtime -------------------------------------------------------- #
    def start_runtime(self, timeout: float = 90.0) -> Dict[str, Any]:
        raise CapabilityNotSupported(
            "LOKI cannot start this provider's runtime automatically; start it manually",
            provider=self.id,
        )

    def stop_runtime(self, timeout: float = 20.0) -> Dict[str, Any]:
        raise CapabilityNotSupported(
            "LOKI will not stop this provider's runtime", provider=self.id
        )

    def runtime_status(self) -> Dict[str, Any]:
        report = self.health()
        return {
            "provider": self.id,
            "running": report.healthy,
            "endpoint": self.endpoint,
            "managed_by_loki": False,
            "detail": report.detail,
        }

    # -- model lifecycle ------------------------------------------------ #
    def load_model(self, model_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        raise CapabilityNotSupported(
            "This provider loads models on demand; an explicit load request is not required",
            provider=self.id,
            model=model_id,
        )

    def unload_model(self, model_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        raise CapabilityNotSupported(
            "This provider does not expose model unloading", provider=self.id, model=model_id
        )

    def loaded_models(self) -> List[str]:
        return [m.id for m in self.list_models() if m.loaded]

    # -- inference ------------------------------------------------------ #
    @abc.abstractmethod
    def generate(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        timeout: Optional[float] = 120.0,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> GenerationResult:
        """Run a blocking chat completion."""

    @abc.abstractmethod
    def stream(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        timeout: Optional[float] = 180.0,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Yield ``{"delta": str, "done": bool}`` chunks."""

    def embed(self, model: str, texts: List[str], timeout: float = 60.0) -> List[List[float]]:
        raise CapabilityNotSupported(
            "This provider does not expose embeddings", provider=self.id, model=model
        )

    # -- helpers -------------------------------------------------------- #
    def test_inference(
        self,
        model: str,
        timeout: Optional[float] = None,
        prompt: str = "Reply with exactly one word: LOKI",
    ) -> InferenceTest:
        timeout = float(timeout or self.config.get("resources.inference_test_timeout_seconds", 180))
        started = monotonic()
        try:
            result = self.generate(
                model=model,
                messages=[
                    {"role": "system", "content": "You are a health check. Answer with one short word."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
                max_tokens=32,
                timeout=timeout,
            )
            latency = (monotonic() - started) * 1000
            text = (result.text or "").strip()
            passed = bool(text)
            return InferenceTest(
                passed=passed,
                provider=self.id,
                model=model,
                response=text,
                latency_ms=latency,
                error=None if passed else "Provider returned an empty response",
            )
        except (ProviderUnavailable, ProviderError) as exc:
            return InferenceTest(
                passed=False,
                provider=self.id,
                model=model,
                error=str(exc),
                latency_ms=(monotonic() - started) * 1000,
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.log.warning("Inference test crashed: %s", exc)
            return InferenceTest(
                passed=False,
                provider=self.id,
                model=model,
                error=f"{type(exc).__name__}: {exc}",
                latency_ms=(monotonic() - started) * 1000,
            )

    # -- caching -------------------------------------------------------- #
    def cached_status(self, ttl: Optional[float] = None) -> Optional[ProviderStatus]:
        if self._status is None:
            return None
        limit = ttl if ttl is not None else float(
            self.config.get("discovery.cache_ttl_seconds", 900)
        )
        if time.monotonic() - self._status_ts > limit:
            return None
        return self._status

    def _remember(self, status: ProviderStatus) -> ProviderStatus:
        status.capabilities = status.capabilities or self.capabilities()
        self._status = status
        self._status_ts = time.monotonic()
        return status

    @staticmethod
    def platform_key() -> str:
        return os_family()

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"<{type(self).__name__} id={self.id} endpoint={self.endpoint}>"


def model_sort_key(model: ModelInfo) -> tuple:
    """Stable ordering: loaded first, then larger context, then name."""
    return (
        0 if model.loaded else 1,
        0 if model.available else 1,
        -(model.parameter_count or 0),
        model.name.lower(),
    )


def dedupe_models(models: Iterable[ModelInfo]) -> List[ModelInfo]:
    """Collapse duplicates of the same weights exposed through several APIs."""
    seen: Dict[str, ModelInfo] = {}
    for model in models:
        canonical = canonical_model_name(model.name or model.id)
        size_bucket = None
        if model.size_bytes:
            # Bucket to 50 MB so identical weights on two endpoints merge.
            size_bucket = int(model.size_bytes // (50 * 1024 * 1024))
        key = f"{canonical}|{size_bucket or ''}"
        existing = seen.get(key)
        if existing is None:
            seen[key] = model
            continue
        # Prefer the entry that is loaded / locally reachable.
        if (model.loaded and not existing.loaded) or (
            model.available and not existing.available
        ):
            seen[key] = model
        else:
            existing.metadata.setdefault("duplicates", []).append(model.key)
    return sorted(seen.values(), key=model_sort_key)


def canonical_model_name(name: str) -> str:
    import re

    base = (name or "").lower()
    base = base.split(":")[0]  # ollama tag
    base = base.split("/")[-1]  # registry namespace
    base = re.sub(r"\.gguf$", "", base)
    base = re.sub(r"[-_.](q\d.*|f16|f32|bf16|iq\d.*)$", "", base)
    base = re.sub(r"[^a-z0-9.]+", "-", base).strip("-")
    return base


__all__ = [
    "ModelInfo",
    "MODEL_STATES",
    "ProviderCapabilities",
    "ProviderStatus",
    "HealthReport",
    "GenerationResult",
    "InferenceTest",
    "ProviderAdapter",
    "model_sort_key",
    "dedupe_models",
    "canonical_model_name",
]
