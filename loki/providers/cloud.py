"""Hosted (cloud) providers - strictly opt-in.

LOKI is local-first: every cloud adapter is disabled by default, never
contacted during discovery unless the user has granted explicit consent, and
refuses inference without that consent.  Without an API key they also stay
dormant, so a missing key never turns into a network error at startup.

Only OpenAI-compatible hosted APIs are listed here; providers with a different
wire protocol (e.g. Anthropic's native Messages API) are not supported by this
build and are reported as such instead of being faked.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..errors import ProviderError
from ..logging_setup import get_logger
from .base import ModelInfo, ProviderCapabilities, ProviderStatus
from .openai_compat import OpenAICompatibleAdapter

log = get_logger("providers.cloud")

CONSENT_MESSAGE = (
    "Cloud inference is disabled. LOKI only contacts a hosted provider after you "
    "explicitly enable cloud access in AI SYSTEM → Cloud inference."
)


class CloudProviderAdapter(OpenAICompatibleAdapter):
    """Base class for opt-in hosted providers."""

    requires_consent = True
    is_hosted = True
    api_prefix = ""  # the configured endpoint already includes the API version
    api_key_env = ""
    docs_url = ""

    # ------------------------------------------------------------------ #
    @property
    def api_key(self) -> Optional[str]:
        key = self.settings.get("api_key")
        if key:
            return str(key)
        import os

        if self.api_key_env:
            env_value = os.environ.get(self.api_key_env)
            if env_value:
                return env_value
        return os.environ.get(f"LOKI_{self.id.upper()}_API_KEY") or None

    @property
    def ready_for_use(self) -> bool:
        return bool(self.enabled and self.consent_granted() and self.api_key)

    # ------------------------------------------------------------------ #
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            can_start_runtime=False,
            can_stop_runtime=False,
            can_load_model=False,
            can_unload_model=False,
            supports_streaming=True,
            supports_tools=True,
            supports_vision=True,
            supports_embeddings=True,
            supports_openai_api=True,
            is_cloud=True,
            notes=[
                "Hosted inference: requires explicit consent and an API key",
                "Model loading is managed by the provider",
            ],
        )

    # ------------------------------------------------------------------ #
    def discover(self, deep: bool = True) -> ProviderStatus:
        status = ProviderStatus(
            provider=self.id,
            display_name=self.display_name,
            endpoint=self.endpoint,
            capabilities=self.capabilities(),
            installed=True,  # nothing to install; the API is "installed" as long as there is a key
        )
        status.metadata.update(
            {
                "hosted": True,
                "requires_consent": True,
                "consent_granted": self.consent_granted(),
                "has_api_key": bool(self.api_key),
                "docs_url": self.docs_url,
            }
        )
        if not self.enabled:
            status.installed = False
            status.error = "Cloud provider is disabled in the configuration"
            status.evidence.append("provider disabled")
            return self._remember(status)
        if not self.consent_granted():
            status.installed = False
            status.error = CONSENT_MESSAGE
            status.evidence.append("cloud consent not granted - no network request made")
            status.metadata["hint"] = "Enable cloud inference in AI SYSTEM to use this provider"
            return self._remember(status)
        if not self.api_key:
            status.installed = False
            status.error = (
                f"No API key configured for {self.display_name}. "
                "Add it in AI SYSTEM → providers, or set "
                f"{self.api_key_env or ('LOKI_' + self.id.upper() + '_API_KEY')}."
            )
            status.evidence.append("missing API key")
            return self._remember(status)
        status = super().discover(deep=deep)
        status.installed = True
        return status

    # ------------------------------------------------------------------ #
    def _guard(self) -> None:
        self.require_consent()
        if not self.api_key:
            raise ProviderError(
                f"{self.display_name} needs an API key before it can be used",
                provider=self.id,
                hint=f"Set {self.api_key_env or ('LOKI_' + self.id.upper() + '_API_KEY')}",
            )

    def generate(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        self._guard()
        return super().generate(*args, **kwargs)

    def stream(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        self._guard()
        return super().stream(*args, **kwargs)

    def embed(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        self._guard()
        return super().embed(*args, **kwargs)

    def test_inference(  # type: ignore[override]
        self,
        model: str,
        timeout: Optional[float] = None,
        prompt: str = "Reply with exactly one word: LOKI",
    ):
        self._guard()
        return super().test_inference(model, timeout=timeout, prompt=prompt)

    def build_model(self, entry: Dict[str, Any], loaded_names: Optional[set] = None) -> Optional[ModelInfo]:
        model = super().build_model(entry, loaded_names)
        if model is not None:
            model.state = "api"
            model.loaded = True
            model.available = True
            model.metadata["hosted"] = True
        return model


class OpenAIAdapter(CloudProviderAdapter):
    id = "openai"
    display_name = "OpenAI"
    default_endpoint = "https://api.openai.com/v1"
    api_key_env = "OPENAI_API_KEY"
    docs_url = "https://platform.openai.com/api-keys"


class GroqAdapter(CloudProviderAdapter):
    id = "groq"
    display_name = "Groq"
    default_endpoint = "https://api.groq.com/openai/v1"
    api_key_env = "GROQ_API_KEY"
    docs_url = "https://console.groq.com/keys"


class TogetherAdapter(CloudProviderAdapter):
    id = "together"
    display_name = "Together AI"
    default_endpoint = "https://api.together.xyz/v1"
    api_key_env = "TOGETHER_API_KEY"
    docs_url = "https://api.together.ai/settings/api-keys"


class OpenRouterAdapter(CloudProviderAdapter):
    id = "openrouter"
    display_name = "OpenRouter"
    default_endpoint = "https://openrouter.ai/api/v1"
    api_key_env = "OPENROUTER_API_KEY"
    docs_url = "https://openrouter.ai/keys"


CLOUD_ADAPTERS = (OpenAIAdapter, GroqAdapter, TogetherAdapter, OpenRouterAdapter)

__all__ = [
    "CloudProviderAdapter",
    "OpenAIAdapter",
    "GroqAdapter",
    "TogetherAdapter",
    "OpenRouterAdapter",
    "CLOUD_ADAPTERS",
    "CONSENT_MESSAGE",
]
