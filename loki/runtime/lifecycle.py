"""Model lifecycle state machine.

Every state change is logged and emitted as an event so the startup UI can show
real progress (never a scripted animation) and the diagnostics report can show
where a load actually failed.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ..logging_setup import get_logger
from ..utils import monotonic, utc_now_iso

log = get_logger("runtime.lifecycle")

DISCOVERING = "DISCOVERING"
DISCOVERED = "DISCOVERED"
VALIDATING = "VALIDATING"
RUNTIME_STARTING = "RUNTIME_STARTING"
RUNTIME_READY = "RUNTIME_READY"
MODEL_LOADING = "MODEL_LOADING"
MODEL_READY = "MODEL_READY"
INFERENCE_TESTING = "INFERENCE_TESTING"
ACTIVE = "ACTIVE"
UNAVAILABLE = "UNAVAILABLE"
ERROR = "ERROR"
STOPPING = "STOPPING"

STATES = (
    DISCOVERING,
    DISCOVERED,
    VALIDATING,
    RUNTIME_STARTING,
    RUNTIME_READY,
    MODEL_LOADING,
    MODEL_READY,
    INFERENCE_TESTING,
    ACTIVE,
    UNAVAILABLE,
    ERROR,
    STOPPING,
)

TERMINAL_STATES = (ACTIVE, ERROR, UNAVAILABLE)

ALLOWED_TRANSITIONS: Dict[str, tuple] = {
    DISCOVERING: (DISCOVERED, VALIDATING, UNAVAILABLE, ERROR),
    DISCOVERED: (VALIDATING, UNAVAILABLE, ERROR),
    VALIDATING: (RUNTIME_STARTING, MODEL_LOADING, UNAVAILABLE, ERROR),
    RUNTIME_STARTING: (RUNTIME_READY, ERROR, UNAVAILABLE),
    RUNTIME_READY: (MODEL_LOADING, INFERENCE_TESTING, ERROR, UNAVAILABLE),
    MODEL_LOADING: (MODEL_READY, ERROR, UNAVAILABLE),
    MODEL_READY: (INFERENCE_TESTING, ERROR, UNAVAILABLE),
    INFERENCE_TESTING: (ACTIVE, ERROR, UNAVAILABLE),
    ACTIVE: (STOPPING, UNAVAILABLE, ERROR),
    UNAVAILABLE: (DISCOVERED, VALIDATING, MODEL_LOADING, STOPPING, ERROR),
    ERROR: (DISCOVERED, VALIDATING, STOPPING, UNAVAILABLE, ERROR),
    STOPPING: (UNAVAILABLE, ERROR),
}


@dataclass
class LifecycleEvent:
    state: str
    at: str
    elapsed_ms: float
    provider: Optional[str] = None
    model: Optional[str] = None
    detail: str = ""
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "at": self.at,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "provider": self.provider,
            "model": self.model,
            "detail": self.detail,
            "error": self.error,
        }


class ModelLifecycle:
    """Tracks one model's path from discovery to active (or failure)."""

    def __init__(
        self,
        model_key: str,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        on_event: Optional[Callable[[LifecycleEvent], None]] = None,
    ) -> None:
        self.model_key = model_key
        self.provider = provider
        self.model = model
        self.state = DISCOVERING
        self.started_at = monotonic()
        self.events: List[LifecycleEvent] = [
            LifecycleEvent(
                state=DISCOVERING,
                at=utc_now_iso(),
                elapsed_ms=0.0,
                provider=provider,
                model=model,
                detail="looking for providers and models",
            )
        ]
        self._on_event = on_event
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    def can_transition(self, state: str) -> bool:
        if state == ERROR:
            return self.state != ERROR
        if state == self.state:
            return True
        return state in ALLOWED_TRANSITIONS.get(self.state, ())

    def transition(
        self,
        state: str,
        detail: str = "",
        error: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        force: bool = False,
    ) -> LifecycleEvent:
        with self._lock:
            if state not in STATES:
                raise ValueError(f"Unknown lifecycle state: {state}")
            if not force and not self.can_transition(state):
                raise ValueError(
                    f"Illegal model lifecycle transition {self.state} -> {state}"
                )
            self.state = state
            if provider:
                self.provider = provider
            if model:
                self.model = model
            event = LifecycleEvent(
                state=state,
                at=utc_now_iso(),
                elapsed_ms=(monotonic() - self.started_at) * 1000,
                provider=self.provider,
                model=self.model,
                detail=detail,
                error=error,
            )
            self.events.append(event)
            if state == ERROR:
                log.error("Model lifecycle %s -> ERROR: %s", self.model_key, error or detail)
            else:
                log.info("Model lifecycle %s -> %s %s", self.model_key, state, f"({detail})" if detail else "")
        if self._on_event:
            try:
                self._on_event(event)
            except Exception:  # pragma: no cover - observers must not break the load
                pass
        return event

    def snapshot(self) -> Dict[str, Any]:
        return {
            "model_key": self.model_key,
            "provider": self.provider,
            "model": self.model,
            "state": self.state,
            "elapsed_ms": round((monotonic() - self.started_at) * 1000, 2),
            "events": [event.to_dict() for event in self.events],
        }


def describe_state(state: str) -> str:
    return {
        DISCOVERING: "Scanning for AI runtimes and models",
        DISCOVERED: "Model found",
        VALIDATING: "Validating provider, model and resources",
        RUNTIME_STARTING: "Starting the inference service",
        RUNTIME_READY: "Inference service is ready",
        MODEL_LOADING: "Loading the model into memory",
        MODEL_READY: "Model loaded",
        INFERENCE_TESTING: "Running a test inference",
        ACTIVE: "Model is active",
        UNAVAILABLE: "Model is unavailable",
        ERROR: "Model initialisation failed",
        STOPPING: "Stopping the model",
    }.get(state, state)


__all__ = [
    "ModelLifecycle",
    "LifecycleEvent",
    "STATES",
    "ALLOWED_TRANSITIONS",
    "describe_state",
] + list(STATES)
