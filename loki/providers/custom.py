"""User configured OpenAI compatible endpoints (local or cloud).

This is how a user adds a provider LOKI does not know: a vLLM server, a remote
OpenAI compatible gateway, text-generation-webui, or a company internal
endpoint.  Cloud endpoints are gated behind explicit consent — LOKI never
silently sends data off the machine.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..errors import CapabilityNotSupported, ProviderError
from ..utils import is_loopback, normalize_endpoint
from .base import ProviderCapabilities, ProviderStatus
from .openai_compat import OpenAICompatibleAdapter


class CustomEndpointAdapter(OpenAICompatibleAdapter):
    """A single user defined endpoint from ``config.custom_endpoints``."""

    def __init__(self, entry: Dict[str, Any], *args: Any, **kwargs: Any) -> None:
        self.entry = dict(entry)
        self.id = str(entry.get("id") or "custom")
        self.display_name = str(entry.get("label") or entry.get("name") or self.id)
        self.default_endpoint = normalize_endpoint(str(entry.get("endpoint") or ""))
        super().__init__(*args, **kwargs)

    # -- configuration -------------------------------------------------- #
    @property
    def settings(self) -> Dict[str, Any]:
        merged = dict(self.entry)
        configured = self.config.provider_settings(self.id) if self.config else {}
        merged.update(configured)
        return merged

    @property
    def enabled(self) -> bool:
        return bool(self.entry.get("enabled", True))

    @property
    def endpoint(self) -> str:
        return normalize_endpoint(str(self.entry.get("endpoint") or self.default_endpoint))

    @property
    def is_remote(self) -> bool:
        return not is_loopback(self.endpoint)

    @property
    def requires_consent(self) -> bool:  # type: ignore[override]
        return self.is_remote

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            can_start_runtime=False,
            can_stop_runtime=False,
            can_load_model=False,
            can_unload_model=False,
            supports_streaming=bool(self.entry.get("supports_streaming", True)),
            supports_tools=bool(self.entry.get("supports_tools", True)),
            supports_vision=bool(self.entry.get("supports_vision", False)),
            supports_embeddings=bool(self.entry.get("supports_embeddings", True)),
            supports_openai_api=True,
            is_cloud=self.is_remote,
            notes=[
                "User configured endpoint",
                "Cloud endpoint: explicit consent required" if self.is_remote else "Local endpoint",
            ],
        )

    def discover(self, deep: bool = True) -> ProviderStatus:
        status = super().discover(deep=deep)
        status.metadata.update(
            {
                "custom": True,
                "remote": self.is_remote,
                "requires_consent": self.is_remote,
                "label": self.display_name,
            }
        )
        if self.is_remote and not self.config.cloud_enabled:
            status.error = (
                status.error
                or "Cloud endpoint disabled until the user grants cloud permission"
            )
            for model in status.models:
                model.available = False
                model.metadata["blocked"] = "cloud consent required"
        return status

    def generate(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        self.require_consent()
        return super().generate(*args, **kwargs)

    def stream(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        self.require_consent()
        return super().stream(*args, **kwargs)

    def embed(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        self.require_consent()
        return super().embed(*args, **kwargs)

    def model_list(self) -> List[str]:
        return [model.id for model in self.discover(deep=False).models]


def build_custom_adapters(config: Any, paths: Any, hardware: Any, supervisor: Any) -> List[CustomEndpointAdapter]:
    adapters: List[CustomEndpointAdapter] = []
    for entry in config.custom_endpoints():
        try:
            adapters.append(
                CustomEndpointAdapter(entry, config=config, paths=paths, hardware=hardware, supervisor=supervisor)
            )
        except (ProviderError, CapabilityNotSupported):
            continue
    return adapters


__all__ = ["CustomEndpointAdapter", "build_custom_adapters"]
