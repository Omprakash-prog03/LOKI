"""Runtime manager: from "no model configured" to "inference is working".

This module implements the heart of LOKI's self-startup: it takes a discovery
report, selects a model, starts the provider runtime if necessary, loads the
model, verifies readiness with a *real* inference call, and registers the result
as the active backend.  Failures are retried with the next best compatible model
instead of aborting the application.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional

from ..discovery.engine import DiscoveryEngine, DiscoveryReport
from ..errors import (
    CapabilityNotSupported,
    InferenceError,
    LokiError,
    ModelLoadError,
    ProviderError,
    ProviderUnavailable,
)
from ..hardware.detect import HardwareProfile, detect_hardware
from ..logging_setup import get_logger
from ..paths import LokiPaths
from ..providers.base import GenerationResult, InferenceTest, ModelInfo, ProviderAdapter
from ..providers.registry import ProviderRegistry
from ..selection.selector import SelectionResult, select_model
from ..utils import human_bytes, monotonic, utc_now_iso
from .lifecycle import (
    ACTIVE,
    ERROR,
    INFERENCE_TESTING,
    MODEL_LOADING,
    MODEL_READY,
    RUNTIME_READY,
    RUNTIME_STARTING,
    STOPPING,
    UNAVAILABLE,
    VALIDATING,
    ModelLifecycle,
    describe_state,
)
from .resources import ResourceMonitor

log = get_logger("runtime.manager")

MAX_ATTEMPTS = 4


# --------------------------------------------------------------------------- #
# result objects
# --------------------------------------------------------------------------- #
@dataclass
class AttemptRecord:
    provider: str
    model: str
    key: str
    stage: str
    outcome: str
    error: Optional[str] = None
    hint: Optional[str] = None
    duration_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "key": self.key,
            "stage": self.stage,
            "outcome": self.outcome,
            "error": self.error,
            "hint": self.hint,
            "duration_ms": round(self.duration_ms, 2),
        }


@dataclass
class ActiveModel:
    provider: str
    model_id: str
    key: str
    endpoint: Optional[str]
    capabilities: Dict[str, Any] = field(default_factory=dict)
    started_at: str = field(default_factory=utc_now_iso)
    inference_latency_ms: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model_id,
            "key": self.key,
            "endpoint": self.endpoint,
            "capabilities": dict(self.capabilities),
            "started_at": self.started_at,
            "inference_latency_ms": self.inference_latency_ms,
        }


@dataclass
class InitializationOutcome:
    ok: bool
    status: str  # ready | no_model | failed
    provider: Optional[str] = None
    model: Optional[str] = None
    endpoint: Optional[str] = None
    reason: str = ""
    hint: str = ""
    attempts: List[AttemptRecord] = field(default_factory=list)
    inference: Optional[InferenceTest] = None
    lifecycle: List[Dict[str, Any]] = field(default_factory=list)
    selection: Optional[Dict[str, Any]] = None
    guidance: List[Dict[str, Any]] = field(default_factory=list)
    duration_ms: float = 0.0
    runtime_started: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "provider": self.provider,
            "model": self.model,
            "endpoint": self.endpoint,
            "reason": self.reason,
            "hint": self.hint,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "inference": self.inference.to_dict() if self.inference else None,
            "lifecycle": list(self.lifecycle),
            "selection": self.selection,
            "guidance": list(self.guidance),
            "duration_ms": round(self.duration_ms, 2),
            "runtime_started": self.runtime_started,
        }


# --------------------------------------------------------------------------- #
# manager
# --------------------------------------------------------------------------- #
class RuntimeManager:
    """Owns the active model and every transition around it."""

    def __init__(
        self,
        config: Any,
        paths: LokiPaths,
        providers: ProviderRegistry,
        discovery: DiscoveryEngine,
        supervisor: Any,
        hardware: Optional[HardwareProfile] = None,
        event_bus: Any = None,
    ) -> None:
        self.config = config
        self.paths = paths
        self.providers = providers
        self.discovery = discovery
        self.supervisor = supervisor
        self.hardware = hardware or detect_hardware(force=False)
        self.event_bus = event_bus
        self.resources = ResourceMonitor(self.hardware, supervisor)
        self.active: Optional[ActiveModel] = None
        self.last_outcome: Optional[InitializationOutcome] = None
        self.last_selection: Optional[SelectionResult] = None
        self.last_discovery: Optional[DiscoveryReport] = None
        self.lifecycle: Optional[ModelLifecycle] = None
        self._lock = threading.RLock()
        self._init_lock = threading.Lock()
        self._in_use = 0
        self._last_used = monotonic()
        self._stopping = threading.Event()
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------------ #
    # events
    # ------------------------------------------------------------------ #
    def _emit(self, kind: str, payload: Dict[str, Any]) -> None:
        if self.event_bus is None:
            return
        try:
            self.event_bus.publish(kind, payload)
        except Exception:  # pragma: no cover - observers must not break startup
            pass

    # ------------------------------------------------------------------ #
    # main entry point
    # ------------------------------------------------------------------ #
    def initialize(
        self,
        discovery: Optional[DiscoveryReport] = None,
        profile: Optional[str] = None,
        preferred: Optional[tuple[str, str]] = None,
        deep: bool = True,
        max_attempts: int = MAX_ATTEMPTS,
        use_cache: bool = False,
        progress: Optional[Callable[[str, str, float], None]] = None,
        explicit: bool = False,
    ) -> InitializationOutcome:
        """Discover → select → start runtime → load → verify → activate."""
        started = monotonic()
        attempts: List[AttemptRecord] = []
        with self._init_lock:
            profile = profile or self.config.operating_profile
            report = discovery or self.discovery.run(deep=deep, use_cache=use_cache)
            self.last_discovery = report
            self.hardware = report.hardware
            self.resources.hardware = report.hardware

            def progress_cb(state: str, detail: str, fraction: float) -> None:
                if progress:
                    try:
                        progress(state, detail, fraction)
                    except Exception:  # pragma: no cover
                        pass
                self._emit(
                    "runtime.progress",
                    {"state": state, "detail": detail, "fraction": fraction, "at": utc_now_iso()},
                )

            progress_cb(VALIDATING, "evaluating installed models", 0.35)

            # Preferred model first when usable, then the selector's ranking.
            selection = select_model(
                report.registry,
                report.hardware,
                profile=profile,
                config=self.config,
                statuses=report.statuses,
            )
            self.last_selection = selection
            ordered = self._order_candidates(
                selection, report, preferred, explicit=explicit
            )

            if not ordered:
                outcome = self._no_model_outcome(report, selection, attempts, started)
                self.last_outcome = outcome
                self._emit("runtime.failed", outcome.to_dict())
                return outcome

            for index, model in enumerate(ordered[:max_attempts]):
                attempt_started = monotonic()
                adapter = self.providers.get(model.provider)
                lifecycle = ModelLifecycle(
                    model_key=model.key,
                    provider=model.provider,
                    model=model.id,
                    on_event=lambda event: self._emit("model.lifecycle", event.to_dict()),
                )
                self.lifecycle = lifecycle
                progress_cb(VALIDATING, f"validating {model.name}", 0.4 + index * 0.05)
                record = AttemptRecord(
                    provider=model.provider,
                    model=model.id,
                    key=model.key,
                    stage=VALIDATING,
                    outcome="pending",
                )
                try:
                    if adapter is None:
                        raise ProviderUnavailable(
                            "No adapter for this provider", provider=model.provider
                        )
                    self._validate_candidate(adapter, model, report)
                    lifecycle.transition(VALIDATING, detail="provider, model and resources validated")

                    # ---- runtime -------------------------------------
                    progress_cb(RUNTIME_STARTING, f"checking {adapter.display_name} runtime", 0.45)
                    record.stage = RUNTIME_STARTING
                    lifecycle.transition(RUNTIME_STARTING, detail="checking runtime health")
                    runtime_started = self._ensure_runtime(adapter, timeout=self._load_timeout())
                    lifecycle.transition(
                        RUNTIME_READY,
                        detail="runtime started by LOKI" if runtime_started else "runtime already running",
                    )

                    # ---- model load ----------------------------------
                    record.stage = MODEL_LOADING
                    progress_cb(MODEL_LOADING, f"loading {model.name}", 0.55)
                    lifecycle.transition(MODEL_LOADING, detail="requesting model load")
                    self._load_model(adapter, model)
                    lifecycle.transition(MODEL_READY, detail="model reported ready")

                    # ---- inference test ------------------------------
                    record.stage = INFERENCE_TESTING
                    progress_cb(INFERENCE_TESTING, "testing inference", 0.7)
                    lifecycle.transition(INFERENCE_TESTING, detail="running a test completion")
                    test = adapter.test_inference(model.id, timeout=self._inference_timeout())
                    if not test.passed:
                        raise InferenceError(
                            "The inference test did not return a usable response",
                            provider=model.provider,
                            model=model.id,
                            detail=test.error,
                        )

                    # ---- activate ------------------------------------
                    with self._lock:
                        self.active = ActiveModel(
                            provider=model.provider,
                            model_id=model.id,
                            key=model.key,
                            endpoint=adapter.endpoint,
                            capabilities=adapter.capabilities().to_dict(),
                            inference_latency_ms=test.latency_ms,
                        )
                        self._last_used = monotonic()
                        self.last_error = None
                    lifecycle.transition(ACTIVE, detail="inference verified; model is active")
                    if not self.config.get("preferred.pinned", False):
                        self.config.set_preferred(model.provider, model.id, adapter.endpoint)
                    record.outcome = "success"
                    record.duration_ms = (monotonic() - attempt_started) * 1000
                    attempts.append(record)
                    progress_cb(ACTIVE, f"{model.name} is active", 0.9)

                    outcome = InitializationOutcome(
                        ok=True,
                        status="ready",
                        provider=model.provider,
                        model=model.id,
                        endpoint=adapter.endpoint,
                        reason=selection.reason,
                        attempts=attempts,
                        inference=test,
                        lifecycle=[event.to_dict() for event in lifecycle.events],
                        selection=selection.to_dict(),
                        duration_ms=(monotonic() - started) * 1000,
                        runtime_started=runtime_started,
                    )
                    self.last_outcome = outcome
                    self._emit("runtime.ready", outcome.to_dict())
                    log.info(
                        "Runtime ready: %s via %s (%.0f ms inference test)",
                        model.id,
                        model.provider,
                        test.latency_ms or 0,
                    )
                    return outcome

                except CapabilityNotSupported as exc:
                    record.outcome = "unsupported"
                    record.error = exc.message
                    record.hint = str(exc.context.get("hint") or "")
                    lifecycle.transition(ERROR, detail="provider cannot perform this step", error=exc.message, force=True)
                    log.warning("Provider %s cannot complete the load: %s", model.provider, exc)
                except (ProviderUnavailable, ModelLoadError, ProviderError) as exc:
                    record.outcome = "failed"
                    record.error = exc.message
                    record.hint = str(exc.context.get("hint") or "")
                    lifecycle.transition(ERROR, detail=f"failed during {record.stage}", error=exc.message, force=True)
                    if _looks_like_oom(exc):
                        self.resources.record_out_of_memory()
                    log.warning(
                        "Model %s via %s failed at %s: %s",
                        model.id,
                        model.provider,
                        record.stage,
                        exc,
                    )
                except LokiError as exc:
                    record.outcome = "failed"
                    record.error = exc.message
                    lifecycle.transition(ERROR, detail=f"failed during {record.stage}", error=exc.message, force=True)
                    log.warning("Model %s failed: %s", model.id, exc)
                except Exception as exc:  # noqa: BLE001 - never abort startup
                    record.outcome = "error"
                    record.error = f"{type(exc).__name__}: {exc}"
                    lifecycle.transition(ERROR, detail=f"unexpected failure during {record.stage}", error=record.error, force=True)
                    log.exception("Unexpected error initialising %s", model.key)
                record.duration_ms = (monotonic() - attempt_started) * 1000
                attempts.append(record)
                progress_cb(
                    ERROR,
                    f"{model.name} failed: {record.error or 'unknown error'} — trying another model",
                    min(0.85, 0.5 + index * 0.1),
                )

            outcome = InitializationOutcome(
                ok=False,
                status="failed",
                reason=_failure_reason(attempts),
                hint=_first_hint(attempts) or "Open the AI SYSTEM settings to choose another model.",
                attempts=attempts,
                lifecycle=[event.to_dict() for event in (self.lifecycle.events if self.lifecycle else [])],
                selection=selection.to_dict() if selection else None,
                guidance=self.setup_guidance(report),
                duration_ms=(monotonic() - started) * 1000,
            )
            self.last_outcome = outcome
            self._emit("runtime.failed", outcome.to_dict())
            return outcome

    # ------------------------------------------------------------------ #
    # steps
    # ------------------------------------------------------------------ #
    def _order_candidates(
        self,
        selection: SelectionResult,
        report: DiscoveryReport,
        preferred: Optional[tuple[str, str]],
        explicit: bool = False,
    ) -> List[ModelInfo]:
        models: List[ModelInfo] = [candidate.model for candidate in selection.candidates]
        priority: List[ModelInfo] = []
        wanted = preferred
        if wanted is None:
            provider, model_id, _endpoint = self.config.preferred_model
            if provider and model_id:
                wanted = (provider, model_id)
        if wanted:
            provider, model_id = wanted
            match = next(
                (m for m in models if m.provider == provider and (m.id == model_id or m.key == model_id)),
                None,
            )
            if match is not None:
                priority.append(match)
            if explicit:
                # An explicit request must never degrade into "some other model":
                # only the requested model (on any provider that serves it) is
                # attempted, so failures are reported instead of hidden.
                return priority + [
                    m for m in models
                    if m not in priority and m.id == model_id
                ]
        for model in models:
            if model not in priority:
                priority.append(model)
        return priority

    def _validate_candidate(
        self, adapter: ProviderAdapter, model: ModelInfo, report: DiscoveryReport
    ) -> None:
        if not adapter.enabled:
            raise ProviderUnavailable(
                "Provider is disabled in the LOKI configuration", provider=adapter.id
            )
        if adapter.requires_consent and not adapter.consent_granted():
            raise CapabilityNotSupported(
                "Cloud inference requires explicit permission in AI SYSTEM settings",
                provider=adapter.id,
                model=model.id,
                hint="Grant cloud permission only if you are happy to send prompts to a remote service.",
            )
        if model.state == "incompatible":
            reason = model.metadata.get("compatibility", {}).get("reason") or "incompatible"
            raise ProviderError(
                f"{model.name} is incompatible with this hardware: {reason}",
                provider=adapter.id,
                model=model.id,
            )
        if model.state == "unavailable" and not model.loaded:
            raise ProviderError(
                f"{model.name} is not currently available from {adapter.display_name}",
                provider=adapter.id,
                model=model.id,
            )
        if not model.loaded:
            available, reason = self.resources.can_load(model.memory_required_bytes)
            if not available:
                raise ProviderError(
                    f"Not enough memory to load {model.name}: {reason}",
                    provider=adapter.id,
                    model=model.id,
                    hint="Try the Lightweight profile or close other applications.",
                )

    def _ensure_runtime(self, adapter: ProviderAdapter, timeout: float) -> bool:
        """Return True if LOKI had to start the runtime."""
        health = adapter.health()
        if health.healthy:
            log.info("%s runtime already running at %s", adapter.display_name, adapter.endpoint)
            return False
        capabilities = adapter.capabilities()
        if not capabilities.can_start_runtime:
            raise CapabilityNotSupported(
                f"{adapter.display_name} is not running and LOKI cannot start it automatically. "
                "Start it manually, then refresh discovery.",
                provider=adapter.id,
                hint="See AI SYSTEM → provider details for launch instructions.",
            )
        try:
            result = adapter.start_runtime(timeout=timeout)
        except TypeError:
            result = adapter.start_runtime()  # adapters with a simpler signature
        started = bool(result.get("started"))
        if not adapter.health().healthy:
            raise ProviderUnavailable(
                f"{adapter.display_name} did not become reachable after starting",
                provider=adapter.id,
                result=result,
            )
        return started

    def _load_model(self, adapter: ProviderAdapter, model: ModelInfo) -> None:
        try:
            result = adapter.load_model(model.id, timeout=self._load_timeout())
            if isinstance(result, dict) and result.get("loaded") is False:
                raise ModelLoadError(
                    "Provider reported the model as not loaded",
                    provider=adapter.id,
                    model=model.id,
                    result=result,
                )
        except CapabilityNotSupported as exc:
            # Just-in-time providers legitimately have no explicit load step.
            log.info("%s loads models on demand: %s", adapter.display_name, exc.message)
            return
        capabilities = adapter.capabilities()
        if capabilities.can_load_model:
            try:
                loaded = adapter.loaded_models()
            except (ProviderError, ProviderUnavailable):
                loaded = []
            if loaded and model.id not in loaded and not any(
                name.split(":")[0] == model.id.split(":")[0] for name in loaded
            ):
                log.info(
                    "Provider did not report %s as loaded (reported: %s); relying on the inference test",
                    model.id,
                    loaded,
                )

    # ------------------------------------------------------------------ #
    def _no_model_outcome(
        self,
        report: DiscoveryReport,
        selection: Optional[SelectionResult],
        attempts: List[AttemptRecord],
        started: float,
    ) -> InitializationOutcome:
        usable = [status for status in report.statuses if status.reachable]
        if not usable:
            reason = (
                "No AI inference engine is running or installed on this computer. "
                "LOKI started without an AI backend."
            )
        elif not report.registry.models:
            reason = (
                "An inference engine was found but it has no models installed. "
                "LOKI started without an AI backend."
            )
        else:
            reason = (
                "Models were found but none is compatible with this hardware or the "
                "current operating profile."
            )
        excluded_hint = ""
        if selection and selection.excluded:
            sized = [c for c in selection.excluded if c.model.memory_required_bytes]
            if sized:
                # Report the smallest rejected model: it is the closest to fitting.
                top = min(sized, key=lambda c: c.model.memory_required_bytes or 0)
            else:
                top = selection.excluded[0]
            excluded_hint = (
                f" Closest candidate was rejected: {top.model.name} - "
                f"{top.excluded_reason}."
            )
        return InitializationOutcome(
            ok=False,
            status="no_model",
            reason=reason + excluded_hint,
            hint="Install a local engine or connect an OpenAI compatible endpoint in AI SYSTEM settings.",
            attempts=attempts,
            selection=selection.to_dict() if selection else None,
            guidance=self.setup_guidance(report),
            duration_ms=(monotonic() - started) * 1000,
        )

    def setup_guidance(self, report: Optional[DiscoveryReport] = None) -> List[Dict[str, Any]]:
        """Actionable, honest next steps when no model is usable."""
        guidance: List[Dict[str, Any]] = []
        statuses = {status.provider: status for status in (report.statuses if report else [])}
        ollama = statuses.get("ollama")
        if ollama is None or not ollama.installed:
            guidance.append(
                {
                    "provider": "ollama",
                    "title": "Install Ollama (recommended)",
                    "detail": "Ollama is the easiest local engine for LOKI.",
                    "action": "Install Ollama, then run: ollama pull llama3.2:3b",
                    "url": "https://ollama.com/download",
                    "auto_install": False,
                }
            )
        elif ollama.installed and not ollama.models:
            guidance.append(
                {
                    "provider": "ollama",
                    "title": "Add a model to Ollama",
                    "detail": "Ollama is installed but has no models yet.",
                    "action": "In a terminal run: ollama pull llama3.2:3b",
                    "url": "https://ollama.com/library",
                    "auto_install": False,
                }
            )
        elif ollama.installed and not ollama.reachable:
            guidance.append(
                {
                    "provider": "ollama",
                    "title": "Start Ollama",
                    "detail": "Ollama is installed but its service is not running.",
                    "action": "LOKI can start it automatically: AI SYSTEM → Providers → Start",
                    "url": None,
                    "auto_install": False,
                }
            )
        lmstudio = statuses.get("lmstudio")
        if lmstudio is None or not lmstudio.reachable:
            guidance.append(
                {
                    "provider": "lmstudio",
                    "title": "LM Studio with its local server enabled",
                    "detail": "Download models in LM Studio, then enable the local server.",
                    "action": "LM Studio → Developer → Start Server (port 1234)",
                    "url": "https://lmstudio.ai",
                    "auto_install": False,
                }
            )
        llamacpp = statuses.get("llamacpp")
        if llamacpp is None or not llamacpp.installed:
            guidance.append(
                {
                    "provider": "llamacpp",
                    "title": "llama.cpp with a GGUF file",
                    "detail": "Point LOKI at a folder containing .gguf files; it can start llama-server itself.",
                    "action": "Download a GGUF model (e.g. from Hugging Face) and add its folder in AI SYSTEM",
                    "url": "https://github.com/ggml-org/llama.cpp",
                    "auto_install": False,
                }
            )
        guidance.append(
            {
                "provider": "custom",
                "title": "Connect an OpenAI compatible endpoint",
                "detail": "A local vLLM/text-generation-webui server, or a remote endpoint (requires cloud permission).",
                "action": "AI SYSTEM → Add endpoint",
                "url": None,
                "auto_install": False,
            }
        )
        return guidance

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _load_timeout(self) -> float:
        return float(self.config.get("resources.load_timeout_seconds", 240))

    def _inference_timeout(self) -> float:
        return float(self.config.get("resources.inference_test_timeout_seconds", 180))

    @property
    def active_adapter(self) -> Optional[ProviderAdapter]:
        with self._lock:
            if self.active is None:
                return None
            return self.providers.get(self.active.provider)

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self.active is not None

    def begin_use(self) -> None:
        with self._lock:
            self._in_use += 1
            self._last_used = monotonic()

    def end_use(self) -> None:
        with self._lock:
            self._in_use = max(0, self._in_use - 1)
            self._last_used = monotonic()

    # ------------------------------------------------------------------ #
    # inference
    # ------------------------------------------------------------------ #
    def generate(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        timeout: Optional[float] = None,
        options: Optional[Dict[str, Any]] = None,
        allow_recovery: bool = True,
    ) -> GenerationResult:
        adapter, model = self.active_adapter, self.active
        if adapter is None or model is None:
            raise InferenceError(
                "LOKI has no active AI model",
                hint="Open AI SYSTEM to initialise or choose a model.",
            )
        self.begin_use()
        try:
            return adapter.generate(
                model=model.model_id,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                timeout=timeout or 180.0,
                options=options,
            )
        except (ProviderUnavailable, ProviderError) as exc:
            self.last_error = exc.message
            log.warning("Inference failed on %s: %s", model.key, exc)
            if allow_recovery:
                outcome = self.recover()
                if outcome.ok:
                    return self.generate(
                        messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        tools=tools,
                        timeout=timeout,
                        options=options,
                        allow_recovery=False,
                    )
            raise InferenceError(
                "The active model stopped responding",
                provider=model.provider,
                model=model.model_id,
                detail=exc.message,
            ) from exc
        finally:
            self.end_use()

    def stream(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        timeout: Optional[float] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> Iterable[Dict[str, Any]]:
        adapter, model = self.active_adapter, self.active
        if adapter is None or model is None:
            raise InferenceError(
                "LOKI has no active AI model",
                hint="Open AI SYSTEM to initialise or choose a model.",
            )
        self.begin_use()
        try:
            yield from adapter.stream(
                model=model.model_id,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                timeout=timeout or 300.0,
                options=options,
            )
        except (ProviderUnavailable, ProviderError) as exc:
            self.last_error = exc.message
            raise InferenceError(
                "The active model stopped responding",
                provider=model.provider,
                model=model.model_id,
                detail=exc.message,
            ) from exc
        finally:
            self.end_use()

    def embed(self, texts: List[str], timeout: float = 60.0) -> List[List[float]]:
        adapter, model = self.active_adapter, self.active
        if adapter is None or model is None:
            raise InferenceError("LOKI has no active AI model for embeddings")
        if not adapter.capabilities().supports_embeddings:
            raise CapabilityNotSupported(
                "The active provider does not support embeddings", provider=adapter.id
            )
        return adapter.embed(model.model_id, texts, timeout=timeout)

    # ------------------------------------------------------------------ #
    # control
    # ------------------------------------------------------------------ #
    def switch_model(self, key_or_model: str, persist: bool = True) -> InitializationOutcome:
        """Activate exactly the model the user asked for (or say why not)."""
        started = monotonic()
        adapter, model = self.providers.find_model(key_or_model)
        if adapter is None or model is None:
            raise LokiError(
                "Model not found among discovered models", model=key_or_model
            )
        report = self.last_discovery
        if report is None:
            report = self.discovery.run(deep=False, use_cache=True)
        # Prefer the registry's annotated copy: it carries the compatibility
        # verdict computed against this machine's hardware.
        annotated = report.registry.get(model.key) or report.registry.get(model.id)
        if annotated is not None:
            model = annotated
        # Validate before touching the configuration: a rejected request must
        # leave the currently active model untouched.
        try:
            self._validate_candidate(adapter, model, report)
        except (ProviderError, ProviderUnavailable, CapabilityNotSupported) as exc:
            reason = getattr(exc, "message", str(exc))
            hint = getattr(exc, "hint", "") or ""
            log.warning("Model switch to %s refused: %s", model.key, reason)
            outcome = InitializationOutcome(
                ok=False,
                status="unavailable" if isinstance(exc, (ProviderUnavailable, CapabilityNotSupported)) else "failed",
                provider=adapter.id,
                model=model.id,
                endpoint=adapter.endpoint,
                reason=reason,
                hint=hint,
                attempts=[
                    AttemptRecord(
                        provider=adapter.id,
                        model=model.id,
                        key=model.key,
                        stage=VALIDATING,
                        outcome="refused",
                        error=reason,
                    )
                ],
                duration_ms=(monotonic() - started) * 1000,
            )
            self.last_outcome = outcome
            self._emit("runtime.failed", outcome.to_dict())
            return outcome
        if persist:
            self.config.set_preferred(adapter.id, model.id, adapter.endpoint, pinned=False)
        with self._lock:
            previous_active = self.active
            previous_lifecycle = self.lifecycle
            self.active = None
        outcome = self.initialize(
            preferred=(adapter.id, model.id),
            deep=False,
            use_cache=True,
            explicit=True,
        )
        if not outcome.ok and previous_active is not None:
            # A failed switch must not leave the user without a working model.
            with self._lock:
                self.active = previous_active
                self.lifecycle = previous_lifecycle
            kept = (
                f" The previous model {previous_active.model_id} via "
                f"{previous_active.provider} is still active."
            )
            outcome.hint = (outcome.hint or "") + kept
            log.warning("Model switch to %s failed; kept %s active", model.key, previous_active.key)
            self._emit(
                "model.restored",
                {
                    "provider": previous_active.provider,
                    "model": previous_active.model_id,
                    "at": utc_now_iso(),
                },
            )
        return outcome

    def unload_active(self) -> Dict[str, Any]:
        with self._lock:
            active = self.active
            in_use = self._in_use
        if active is None:
            return {"unloaded": False, "reason": "no active model"}
        if in_use > 0:
            return {"unloaded": False, "reason": "model is in use by an active conversation"}
        adapter = self.providers.get(active.provider)
        if adapter is None:
            return {"unloaded": False, "reason": "provider unavailable"}
        if self.lifecycle is not None and self.lifecycle.state == ACTIVE:
            self.lifecycle.transition(STOPPING, detail="unloading the active model")
        try:
            result = adapter.unload_model(active.model_id)
        except CapabilityNotSupported as exc:
            return {"unloaded": False, "reason": exc.message, "provider": adapter.id}
        except (ProviderError, ProviderUnavailable) as exc:
            return {"unloaded": False, "reason": exc.message, "provider": adapter.id}
        with self._lock:
            self.active = None
        if self.lifecycle is not None and self.lifecycle.state == STOPPING:
            self.lifecycle.transition(UNAVAILABLE, detail="model unloaded")
        return {"unloaded": bool(result.get("unloaded", True)), **result}

    def recover(self) -> InitializationOutcome:
        """Controlled recovery: re-discover and re-initialise without touching config."""
        log.warning("Attempting runtime recovery")
        with self._lock:
            previous = self.active
            self.active = None
        try:
            self.providers.refresh()
            report = self.discovery.run(deep=False, use_cache=False)
            outcome = self.initialize(discovery=report, deep=False)
        except Exception as exc:  # noqa: BLE001
            log.exception("Recovery failed")
            return InitializationOutcome(
                ok=False, status="failed", reason=f"Recovery failed: {exc}"
            )
        if not outcome.ok and previous is not None:
            # Keep the previous preference so the user can retry later.
            log.warning("Recovery could not restore a model; LOKI stays operational without AI")
        return outcome

    def monitor(self) -> Dict[str, Any]:
        """Background health pass: runtimes, providers, memory, idle unload."""
        result: Dict[str, Any] = {"at": utc_now_iso(), "checked": []}
        supervisor_events = []
        try:
            supervisor_events = self.supervisor.monitor(restart=True) if self.supervisor else []
        except Exception as exc:  # pragma: no cover - supervision must not crash
            log.warning("Supervisor monitor failed: %s", exc)
        result["supervisor"] = supervisor_events

        for adapter in self.providers.enabled_adapters():
            try:
                report = adapter.health()
            except Exception as exc:  # pragma: no cover
                report = None
                log.debug("health probe failed for %s: %s", adapter.id, exc)
            if report is not None:
                result["checked"].append(report.to_dict())

        snapshot = self.resources.snapshot()
        result["resources"] = snapshot.to_dict()

        active = self.active
        if active is not None:
            adapter = self.providers.get(active.provider)
            healthy = bool(adapter and adapter.health().healthy)
            result["active"] = {"key": active.key, "healthy": healthy}
            if not healthy and not self._stopping.is_set():
                result["recovery"] = self.recover().to_dict()
        else:
            idle_limit = float(self.config.get("resources.idle_unload_seconds", 1800))
            if (
                self.lifecycle is not None
                and self.lifecycle.state == ACTIVE
                and self._in_use == 0
                and idle_limit > 0
                and monotonic() - self._last_used > idle_limit
            ):
                result["idle_unload"] = self.unload_active()
        return result

    def shutdown(self) -> Dict[str, Any]:
        """Graceful shutdown: never leave LOKI owned processes behind."""
        self._stopping.set()
        report: Dict[str, Any] = {"at": utc_now_iso()}
        try:
            report["unload"] = self.unload_active()
        except Exception as exc:  # pragma: no cover
            report["unload"] = {"error": str(exc)}
        try:
            report["supervisor"] = self.supervisor.shutdown() if self.supervisor else {}
        except Exception as exc:  # pragma: no cover
            report["supervisor"] = {"error": str(exc)}
        with self._lock:
            self.active = None
        log.info("Runtime manager shut down")
        return report

    # ------------------------------------------------------------------ #
    def status(self) -> Dict[str, Any]:
        with self._lock:
            active = self.active.to_dict() if self.active else None
            in_use = self._in_use
        return {
            "ready": active is not None,
            "active": active,
            "in_use": in_use,
            "last_error": self.last_error,
            "lifecycle": self.lifecycle.snapshot() if self.lifecycle else None,
            "last_outcome": self.last_outcome.to_dict() if self.last_outcome else None,
            "selection": self.last_selection.to_dict() if self.last_selection else None,
            "resources": self.resources.snapshot(force=False).to_dict(),
            "supervised_processes": self.supervisor.list() if self.supervisor else [],
            "hardware_tier": self.hardware.tier() if self.hardware else None,
        }


def _looks_like_oom(exc: BaseException) -> bool:
    text = f"{exc}".lower()
    return any(
        token in text
        for token in ("out of memory", "oom", "not enough memory", "insufficient memory", "memory allocation")
    )


def _failure_reason(attempts: List[AttemptRecord]) -> str:
    """Explain the last concrete failure instead of a generic message."""
    if not attempts:
        return "No model could be initialised. LOKI keeps running without an AI backend."
    last = attempts[-1]
    stage = (last.stage or "initialisation").replace("_", " ").lower()
    detail = last.error or "unknown error"
    prefix = (
        f"All {len(attempts)} candidate model(s) failed. "
        f"Last attempt: {last.model} via {last.provider} failed during {stage}: {detail}. "
    )
    if last.stage == INFERENCE_TESTING:
        prefix += (
            "The runtime answered but did not complete a verified inference, so LOKI refuses "
            "to report the model as active. "
        )
    return prefix + "LOKI keeps running without an AI backend."


def _first_hint(attempts: List[AttemptRecord]) -> str:
    for attempt in attempts:
        if attempt.hint:
            return attempt.hint
    return ""


__all__ = ["RuntimeManager", "InitializationOutcome", "ActiveModel", "AttemptRecord"]
