"""Base adapter for OpenAI compatible inference servers.

LM Studio, LocalAI, KoboldCpp, Jan, llama.cpp's server, vLLM, text-generation-webui,
Ollama's ``/v1`` shim and hosted cloud APIs all speak (a subset of) the OpenAI
REST dialect.  Implementing that once keeps the specialised adapters tiny and
means a user's custom endpoint is a first class citizen.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional

from ..errors import ProviderError, ProviderUnavailable
from ..modelmeta import enrich_from_name
from ..utils import (
    http_json,
    http_request,
    is_loopback,
    iter_sse,
    monotonic,
    truncate,
)
from .base import (
    GenerationResult,
    HealthReport,
    ModelInfo,
    ProviderAdapter,
    ProviderCapabilities,
    ProviderStatus,
)


class OpenAICompatibleAdapter(ProviderAdapter):
    """Implements discovery, chat, streaming and embeddings over ``/v1``."""

    id = "openai"
    display_name = "OpenAI-compatible endpoint"
    default_endpoint = "http://127.0.0.1:8000"
    api_prefix = "/v1"
    installed_hint_dirs: List[str] = []
    storage_hint_dirs: List[str] = []

    # ------------------------------------------------------------------ #
    # configuration helpers
    # ------------------------------------------------------------------ #
    @property
    def api_key(self) -> Optional[str]:
        key = self.settings.get("api_key") or None
        if not key:
            import os

            key = os.environ.get(f"LOKI_{self.id.upper()}_API_KEY")
        return key or None

    def _headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        key = self.api_key
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _url(self, path: str) -> str:
        prefix = self.api_prefix.rstrip("/")
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.endpoint}{prefix}{path}"

    # ------------------------------------------------------------------ #
    # discovery
    # ------------------------------------------------------------------ #
    def health(self) -> HealthReport:
        started = monotonic()
        try:
            result = http_request(
                self._url("/models"),
                timeout=3.0,
                headers=self._headers(),
                provider=self.id,
            )
            latency = (monotonic() - started) * 1000
            if result.status < 400:
                return HealthReport(
                    provider=self.id,
                    healthy=True,
                    latency_ms=latency,
                    detail=f"HTTP {result.status}",
                    endpoint=self.endpoint,
                )
            return HealthReport(
                provider=self.id,
                healthy=False,
                latency_ms=latency,
                detail=f"HTTP {result.status}: {truncate(result.text, 160)}",
                endpoint=self.endpoint,
            )
        except ProviderUnavailable as exc:
            return HealthReport(
                provider=self.id,
                healthy=False,
                latency_ms=(monotonic() - started) * 1000,
                detail=exc.message,
                endpoint=self.endpoint,
            )

    def raw_models(self) -> List[Dict[str, Any]]:
        payload = http_json(
            self._url("/models"), timeout=6.0, headers=self._headers(), provider=self.id
        )
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
            models = payload.get("models")
            if isinstance(models, list):
                return [item for item in models if isinstance(item, dict)]
            return []
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        return []

    def build_model(self, entry: Dict[str, Any], loaded_names: Optional[set] = None) -> Optional[ModelInfo]:
        raw_id = entry.get("id") or entry.get("model") or entry.get("name")
        if not raw_id:
            return None
        model_id = str(raw_id)
        meta: Dict[str, Any] = {}
        extra = entry.get("meta")
        if isinstance(extra, dict):
            meta.update(extra)
        size = entry.get("size") or entry.get("size_bytes")
        try:
            size_bytes = int(size) if size else None
        except (TypeError, ValueError):
            size_bytes = None
        info = enrich_from_name(
            model_id,
            family=(entry.get("owned_by") if isinstance(entry.get("owned_by"), str) else None),
            size_bytes=size_bytes,
        )
        loaded = model_id in (loaded_names or set()) or bool(
            entry.get("loaded") or (isinstance(extra, dict) and extra.get("loaded"))
        )
        model = ModelInfo(
            provider=self.id,
            id=model_id,
            name=str(entry.get("name") or model_id),
            family=info["family"],
            parameter_size=info["parameter_size"],
            parameter_count=info["parameter_count"],
            quantization=info["quantization"],
            context_window=info["context_window"],
            size_bytes=size_bytes,
            vision=info["vision"],
            tools=info["tools"],
            embeddings=info["embeddings"],
            loaded=loaded,
            available=True,
            state="loaded" if loaded else ("api" if self.is_cloud else "installed"),
            endpoint=self.endpoint,
            memory_required_bytes=info["memory_required_bytes"],
            metadata={**meta, "derived": info["derived"], "raw": _trim(entry)},
        )
        return model

    def discover(self, deep: bool = True) -> ProviderStatus:
        status = ProviderStatus(
            provider=self.id,
            display_name=self.display_name,
            endpoint=self.endpoint,
            capabilities=self.capabilities(),
        )
        status.installed = self._detect_installation()
        try:
            raw = self.raw_models()
            status.reachable = True
            status.running = True
            status.evidence.append("GET /v1/models succeeded")
            loaded = self._loaded_names()
            models = [self.build_model(entry, loaded) for entry in raw]
            status.models = [m for m in models if m is not None]
            status.version = self._version()
            if not status.models:
                status.error = "Endpoint is reachable but exposes no models"
        except ProviderUnavailable as exc:
            status.reachable = False
            status.running = False
            status.error = exc.message
            status.evidence.append("GET /v1/models failed")
        except ProviderError as exc:
            status.error = exc.message
        status.installed = status.installed or status.reachable
        status.health = HealthReport(
            provider=self.id,
            healthy=status.reachable,
            detail=status.error or "endpoint reachable",
            endpoint=self.endpoint,
        )
        return self._remember(status)

    def _version(self) -> Optional[str]:
        for path in ("/version", "/props", "/health"):
            try:
                result = http_request(
                    f"{self.endpoint}{path}", timeout=2.5, headers=self._headers()
                )
                if result.status < 400 and result.body:
                    payload = result.json()
                    if isinstance(payload, dict):
                        for key in ("version", "app", "build", "server"):
                            value = payload.get(key)
                            if isinstance(value, str) and value:
                                return value
                            if isinstance(value, dict):
                                for inner in ("version", "build"):
                                    if isinstance(value.get(inner), str):
                                        return value[inner]
                    return result.text.strip()[:64] or None
            except (ProviderUnavailable, ProviderError, ValueError):
                continue
        return None

    def _loaded_names(self) -> set:
        """Hook for providers that report loaded models (default: unknown)."""
        return set()

    def _detect_installation(self) -> bool:
        from ..utils import which

        if self.reachable_probe():
            return True
        for directory in self.installed_hint_dirs:
            try:
                from pathlib import Path

                if Path(directory).expanduser().exists():
                    return True
            except OSError:  # pragma: no cover
                continue
        for binary in getattr(self, "binaries", []):
            if which(binary):
                return True
        return False

    def reachable_probe(self) -> bool:
        from ..utils import is_port_open

        host, port = self.endpoint_host_port
        return is_port_open(host, port, timeout=0.25)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            can_start_runtime=False,
            can_stop_runtime=False,
            can_load_model=False,
            can_unload_model=False,
            supports_streaming=True,
            supports_tools=True,
            supports_vision=False,
            supports_embeddings=True,
            supports_openai_api=True,
            is_cloud=not is_loopback(self.endpoint),
            notes=["Model loading is managed by the server (just-in-time)"],
        )

    # ------------------------------------------------------------------ #
    # inference
    # ------------------------------------------------------------------ #
    def _chat_payload(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: Optional[int],
        tools: Optional[List[Dict[str, Any]]],
        stream: bool,
        options: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": float(temperature),
            "stream": bool(stream),
        }
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)
        if tools:
            payload["tools"] = tools
            payload.setdefault("tool_choice", "auto")
        for key, value in (options or {}).items():
            if value is not None:
                payload[key] = value
        return payload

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
        self.require_consent()
        payload = self._chat_payload(
            model, messages, temperature, max_tokens, tools, False, options
        )
        started = monotonic()
        result = http_request(
            self._url("/chat/completions"),
            method="POST",
            json_body=payload,
            timeout=float(timeout or 120.0),
            headers=self._headers(),
            provider=self.id,
        )
        elapsed = (monotonic() - started) * 1000
        if result.status >= 400:
            raise ProviderError(
                f"{self.display_name} rejected the completion request: HTTP {result.status}",
                provider=self.id,
                detail=truncate(result.text, 400),
                model=model,
            )
        data = result.json() or {}
        choices = data.get("choices") or []
        choice = choices[0] if choices else {}
        message = choice.get("message") or {}
        text = _content_to_text(message.get("content"))
        usage = data.get("usage") or {}
        return GenerationResult(
            provider=self.id,
            model=str(data.get("model") or model),
            text=text,
            finish_reason=choice.get("finish_reason"),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            duration_ms=elapsed,
            tool_calls=list(message.get("tool_calls") or []),
            raw=_trim(data),
        )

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
        self.require_consent()
        payload = self._chat_payload(
            model, messages, temperature, max_tokens, tools, True, options
        )
        for chunk in iter_sse(
            self._url("/chat/completions"),
            payload,
            timeout=float(timeout or 180.0),
            headers=self._headers(),
            provider=self.id,
        ):
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            text = delta.get("content")
            tool_calls = delta.get("tool_calls")
            if text or tool_calls:
                yield {
                    "delta": _content_to_text(text),
                    "done": False,
                    "tool_calls": tool_calls or [],
                }
            if choices[0].get("finish_reason"):
                yield {"delta": "", "done": True, "finish_reason": choices[0]["finish_reason"]}
                return
        yield {"delta": "", "done": True}

    def embed(self, model: str, texts: List[str], timeout: float = 60.0) -> List[List[float]]:
        self.require_consent()
        payload = {"model": model, "input": texts}
        result = http_request(
            self._url("/embeddings"),
            method="POST",
            json_body=payload,
            timeout=timeout,
            headers=self._headers(),
            provider=self.id,
        )
        if result.status >= 400:
            raise ProviderError(
                f"{self.display_name} rejected the embedding request: HTTP {result.status}",
                provider=self.id,
                detail=truncate(result.text, 300),
            )
        data = result.json() or {}
        items = data.get("data") or []
        vectors = [item.get("embedding") for item in items if isinstance(item, dict)]
        return [vector for vector in vectors if isinstance(vector, list)]


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif item.get("type") == "text" and isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "".join(parts)
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"]
    return str(content)


def _trim(payload: Any, limit: int = 60) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    trimmed: Dict[str, Any] = {}
    for index, (key, value) in enumerate(payload.items()):
        if index >= limit:
            break
        if isinstance(value, (str, int, float, bool)) or value is None:
            trimmed[key] = value
        elif isinstance(value, dict):
            trimmed[key] = _trim(value, limit=20)
        elif isinstance(value, list):
            trimmed[key] = value[:8]
    return trimmed


__all__ = ["OpenAICompatibleAdapter", "_content_to_text"]
