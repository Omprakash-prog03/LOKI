"""LOKI exception hierarchy.

Every failure path in LOKI raises one of these.  Nothing in the core swallows
an exception silently: failures are converted into structured errors that carry
an operator readable message plus machine readable context so that the startup
diagnostics can report *actual* results.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


class LokiError(Exception):
    """Base class for all LOKI errors."""

    code = "loki.error"
    severity = "error"

    def __init__(self, message: str, **context: Any) -> None:
        super().__init__(message)
        self.message = message
        self.context: Dict[str, Any] = context

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": type(self).__name__,
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "context": self.context,
        }

    def __str__(self) -> str:  # pragma: no cover - trivial
        if not self.context:
            return self.message
        detail = ", ".join(f"{k}={v!r}" for k, v in self.context.items())
        return f"{self.message} ({detail})"


class ConfigError(LokiError):
    code = "loki.config"


class DatabaseError(LokiError):
    code = "loki.database"


class SecurityError(LokiError):
    code = "loki.security"


class ResourceError(LokiError):
    code = "loki.resource"


class ServiceError(LokiError):
    code = "loki.service"


class DiscoveryError(LokiError):
    code = "loki.discovery"


class ProviderError(LokiError):
    code = "loki.provider"

    def __init__(self, message: str, provider: Optional[str] = None, **context: Any) -> None:
        if provider:
            context.setdefault("provider", provider)
        super().__init__(message, **context)
        self.provider = provider


class ProviderUnavailable(ProviderError):
    """Provider is installed/configured but cannot be reached right now."""

    code = "loki.provider.unavailable"
    severity = "warning"


class CapabilityNotSupported(ProviderError):
    """The provider legitimately cannot perform the requested operation."""

    code = "loki.provider.capability"
    severity = "info"


class ModelError(ProviderError):
    code = "loki.model"


class ModelLoadError(ModelError):
    code = "loki.model.load"


class ModelNotFound(ModelError):
    code = "loki.model.not_found"


class InferenceError(ModelError):
    code = "loki.model.inference"


class NoModelAvailable(LokiError):
    """No usable model exists on this machine yet (first run scenario F)."""

    code = "loki.model.none"
    severity = "warning"


class RuntimeErrorLoki(LokiError):
    """Runtime (inference service) could not be started or supervised."""

    code = "loki.runtime"


class PermissionDenied(LokiError):
    code = "loki.permission"


__all__ = [
    "LokiError",
    "ConfigError",
    "DatabaseError",
    "SecurityError",
    "ResourceError",
    "ServiceError",
    "DiscoveryError",
    "ProviderError",
    "ProviderUnavailable",
    "CapabilityNotSupported",
    "ModelError",
    "ModelLoadError",
    "ModelNotFound",
    "InferenceError",
    "NoModelAvailable",
    "RuntimeErrorLoki",
    "PermissionDenied",
]
