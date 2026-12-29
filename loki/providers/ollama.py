"""Ollama adapter — the reference local inference provider.

Uses only Ollama's documented HTTP API (``/api/version``, ``/api/tags``,
``/api/ps``, ``/api/show``, ``/api/generate``, ``/api/chat``, ``/api/embed``).
LOKI never runs ``ollama pull`` or any other command that would download model
weights behind the user's back, and it never installs Ollama.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from ..errors import CapabilityNotSupported, ModelLoadError, ProviderError, ProviderUnavailable
from ..logging_setup import get_logger
from ..modelmeta import (
    canonical_quant,
    enrich_from_name,
    parse_parameter_size,
    quant_bits,
)
from ..paths import os_family
from ..utils import (
    http_json,
    http_request,
    is_port_open,
    iter_ndjson,
    normalize_endpoint,
    parse_endpoint,
    parse_size,
    safe_int,
    truncate,
    utc_now_iso,
    which,
)
from .base import (
    GenerationResult,
    HealthReport,
    ModelInfo,
    ProviderAdapter,
    ProviderCapabilities,
    ProviderStatus,
)

log = get_logger("providers.ollama")

BINARY_CANDIDATES = {
    "linux": [
        "/usr/local/bin/ollama",
        "/usr/bin/ollama",
        "/opt/ollama/bin/ollama",
        "/snap/bin/ollama",
    ],
    "macos": [
        "/Applications/Ollama.app/Contents/Resources/ollama",
        "/usr/local/bin/ollama",
        "/opt/homebrew/bin/ollama",
    ],
}


def _windows_candidates() -> List[str]:
    candidates: List[str] = []
    for env in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.environ.get(env)
        if not base:
            continue
        candidates.append(str(Path(base) / "Programs" / "Ollama" / "ollama.exe"))
        candidates.append(str(Path(base) / "Ollama" / "ollama.exe"))
    return candidates


def candidate_binaries() -> List[str]:
    family = os_family()
    if family == "windows":
        return _windows_candidates()
    return list(BINARY_CANDIDATES.get(family, [])) + [
        str(Path.home() / ".local" / "bin" / "ollama"),
        str(Path.home() / "bin" / "ollama"),
    ]


def model_storage_dirs() -> List[str]:
    dirs: List[str] = []
    env = os.environ.get("OLLAMA_MODELS")
    if env:
        dirs.append(env)
    home = Path.home()
    dirs.append(str(home / ".ollama" / "models"))
    if os_family() == "linux":
        dirs.append("/usr/share/ollama/.ollama/models")
        dirs.append("/var/lib/ollama/models")
    if os_family() == "macos":
        dirs.append(str(home / "Library" / "Application Support" / "Ollama" / "models"))
    if os_family() == "windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(str(Path(local) / "Ollama" / "models"))
    deduped: List[str] = []
    for directory in dirs:
        if directory and directory not in deduped:
            deduped.append(directory)
    return deduped


class OllamaAdapter(ProviderAdapter):
    id = "ollama"
    display_name = "Ollama"
    default_endpoint = "http://127.0.0.1:11434"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._show_cache: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------ #
    # discovery
    # ------------------------------------------------------------------ #
    @property
    def host_port(self) -> tuple[str, int]:
        return parse_endpoint(self.endpoint)

    def find_binary(self) -> Optional[str]:
        configured = self.settings.get("binary")
        if configured and Path(str(configured)).expanduser().exists():
            return str(configured)
        found = which("ollama", extra_dirs=candidate_binaries())
        if found:
            return found
        for candidate in candidate_binaries():
            try:
                path = Path(candidate).expanduser()
                if path.is_file():
                    return str(path)
            except OSError:  # pragma: no cover
                continue
        return None

    def version_from_binary(self, binary: str) -> Optional[str]:
        from ..utils import run_command

        result = run_command([binary, "--version"], timeout=8)
        if result.ok:
            text = (result.stdout or result.stderr).strip()
            for token in text.split():
                if token[:1].isdigit():
                    return token
            return text[:64] or None
        return None

    @property
    def endpoint(self) -> str:
        """Configuration wins, then ``OLLAMA_HOST`` (Ollama's own convention)."""
        import os

        configured = self.settings.get("endpoint")
        if configured and str(configured).rstrip("/") != self.default_endpoint:
            return normalize_endpoint(str(configured))
        env_host = os.environ.get("OLLAMA_HOST")
        if env_host:
            return normalize_endpoint(env_host)
        return normalize_endpoint(str(configured or self.default_endpoint))

    def health(self) -> HealthReport:
        from ..utils import monotonic

        started = monotonic()
        try:
            result = http_request(f"{self.endpoint}/api/version", timeout=3.0, provider=self.id)
            latency = (monotonic() - started) * 1000
            if result.status == 200:
                payload = result.json() or {}
                return HealthReport(
                    provider=self.id,
                    healthy=True,
                    latency_ms=latency,
                    detail=f"Ollama {payload.get('version', 'unknown')}",
                    endpoint=self.endpoint,
                )
            return HealthReport(
                provider=self.id,
                healthy=False,
                latency_ms=latency,
                detail=f"HTTP {result.status}",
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

    def server_version(self) -> Optional[str]:
        try:
            payload = http_json(f"{self.endpoint}/api/version", timeout=4.0, provider=self.id)
            if isinstance(payload, dict):
                return str(payload.get("version") or "") or None
        except (ProviderUnavailable, ProviderError):
            return None
        return None

    def _tags(self) -> List[Dict[str, Any]]:
        payload = http_json(f"{self.endpoint}/api/tags", timeout=8.0, provider=self.id)
        if isinstance(payload, dict):
            models = payload.get("models")
            if isinstance(models, list):
                return [m for m in models if isinstance(m, dict)]
        return []

    def _ps(self) -> List[Dict[str, Any]]:
        try:
            payload = http_json(f"{self.endpoint}/api/ps", timeout=5.0, provider=self.id)
        except (ProviderUnavailable, ProviderError):
            return []
        if isinstance(payload, dict) and isinstance(payload.get("models"), list):
            return [m for m in payload["models"] if isinstance(m, dict)]
        return []

    def show(self, model_id: str, refresh: bool = False) -> Dict[str, Any]:
        if not refresh and model_id in self._show_cache:
            return self._show_cache[model_id]
        try:
            payload = http_json(
                f"{self.endpoint}/api/show",
                method="POST",
                json_body={"model": model_id},
                timeout=10.0,
                provider=self.id,
            )
        except (ProviderUnavailable, ProviderError) as exc:
            self.log.debug("api/show failed for %s: %s", model_id, exc)
            payload = {}
        if isinstance(payload, dict):
            self._show_cache[model_id] = payload
            return payload
        return {}

    def _model_from_entry(
        self, entry: Dict[str, Any], running: Dict[str, Dict[str, Any]], deep: bool
    ) -> Optional[ModelInfo]:
        model_id = entry.get("name") or entry.get("model")
        if not model_id:
            return None
        model_id = str(model_id)
        details = entry.get("details") or {}
        size_bytes = safe_int(entry.get("size"))
        show = self.show(model_id) if deep else {}
        show_details = show.get("details") or {}
        model_info = show.get("model_info") or {}

        parameter_label = details.get("parameter_size") or show_details.get("parameter_size")
        parameter_count: Optional[float] = None
        if parameter_label:
            _, parameter_count = parse_parameter_size(str(parameter_label))
        quant = canonical_quant(
            details.get("quantization_level") or show_details.get("quantization_level")
        )
        family = details.get("family") or show_details.get("family")

        context_window = None
        architecture = model_info.get("general.architecture")
        if architecture:
            for key in (f"{architecture}.context_length", f"{architecture}.context_window"):
                value = safe_int(model_info.get(key))
                if value:
                    context_window = value
                    break
        if not context_window:
            for key, value in model_info.items():
                if key.endswith(".context_length"):
                    context_window = safe_int(value)
                    if context_window:
                        break

        capabilities = set(show.get("capabilities") or [])
        vision = "vision" in capabilities
        tools = "tools" in capabilities
        embeddings = "embedding" in show.get("capabilities", [])
        info = enrich_from_name(
            model_id,
            family=str(family) if family else None,
            quantization=quant,
            parameter_size=str(parameter_label) if parameter_label else None,
            parameter_count=parameter_count,
            context_window=context_window,
            size_bytes=size_bytes,
        )
        if capabilities:
            info["vision"] = vision
            info["tools"] = tools
            info["embeddings"] = embeddings
        running_entry = running.get(model_id) or running.get(model_id.replace(":latest", ""))
        loaded = running_entry is not None
        resident = safe_int(running_entry.get("size")) if running_entry else None
        memory = resident or info["memory_required_bytes"]
        if size_bytes and memory and info["memory_required_bytes"]:
            # Never estimate below the weight size itself.
            memory = max(memory, int(size_bytes * 1.05))
        return ModelInfo(
            provider=self.id,
            id=model_id,
            name=model_id,
            family=info["family"],
            parameter_size=info["parameter_size"],
            parameter_count=info["parameter_count"],
            quantization=info["quantization"],
            context_window=info["context_window"],
            size_bytes=size_bytes,
            vision=bool(info["vision"]),
            tools=bool(info["tools"]),
            embeddings=bool(info["embeddings"]),
            loaded=loaded,
            available=True,
            state="loaded" if loaded else "installed",
            endpoint=self.endpoint,
            memory_required_bytes=memory,
            modified_at=entry.get("modified_at"),
            source="api" if loaded else "disk",
            metadata={
                "digest": entry.get("digest"),
                "family_families": details.get("families"),
                "format": details.get("format"),
                "capabilities": sorted(capabilities),
                "size_vram": safe_int(running_entry.get("size_vram")) if running_entry else None,
                "expires_at": running_entry.get("expires_at") if running_entry else None,
                "derived": info["derived"],
                "parameter_size_source": "provider" if parameter_label else "heuristic",
                "quant_bits": quant_bits(info["quantization"]),
            },
            discovered_at=utc_now_iso(),
        )

    def discover(self, deep: bool = True) -> ProviderStatus:
        status = ProviderStatus(
            provider=self.id,
            display_name=self.display_name,
            endpoint=self.endpoint,
            capabilities=self.capabilities(),
        )
        binary = self.find_binary()
        status.executable = binary
        if binary:
            status.installed = True
            status.evidence.append(f"executable found: {binary}")
        storage = [d for d in model_storage_dirs() if Path(d).exists()]
        status.storage_dirs = storage
        if storage:
            status.evidence.append(f"model storage: {', '.join(storage)}")

        host, port = self.host_port
        if is_port_open(host, port, timeout=0.3):
            status.evidence.append(f"tcp port {port} open")

        try:
            tags = self._tags()
            status.reachable = True
            status.running = True
            status.installed = True
            status.version = self.server_version()
            running = {}
            for item in self._ps():
                name = item.get("name") or item.get("model")
                if name:
                    running[str(name)] = item
            models = [self._model_from_entry(entry, running, deep) for entry in tags]
            status.models = [m for m in models if m is not None]
            status.evidence.append(f"{len(status.models)} model(s) reported by /api/tags")
            if not status.models:
                status.error = None
                status.metadata["hint"] = "Ollama is running but has no models installed"
        except ProviderUnavailable as exc:
            status.reachable = False
            status.running = False
            status.error = exc.message
            if not binary and not storage:
                status.error = "Ollama is not installed"
                status.installed = False
            elif binary:
                status.metadata["hint"] = "Ollama is installed but its service is not running"
        status.health = self.health()
        if status.health.healthy and not status.version:
            status.version = status.health.detail.replace("Ollama ", "") or None
        return self._remember(status)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            can_start_runtime=bool(self.find_binary()),
            can_stop_runtime=True,  # only when LOKI started the service
            can_load_model=True,
            can_unload_model=True,
            supports_streaming=True,
            supports_tools=True,
            supports_vision=True,
            supports_embeddings=True,
            supports_openai_api=True,
            is_cloud=False,
            notes=["Uses the documented Ollama REST API"],
        )

    # ------------------------------------------------------------------ #
    # runtime control
    # ------------------------------------------------------------------ #
    def runtime_status(self) -> Dict[str, Any]:
        report = self.health()
        managed = False
        if self.supervisor is not None:
            managed = bool(self.supervisor.get("ollama"))
        return {
            "provider": self.id,
            "running": report.healthy,
            "endpoint": self.endpoint,
            "managed_by_loki": managed,
            "detail": report.detail,
        }

    def start_runtime(self, timeout: float = 90.0) -> Dict[str, Any]:
        report = self.health()
        if report.healthy:
            return {
                "provider": self.id,
                "started": False,
                "already_running": True,
                "endpoint": self.endpoint,
                "detail": "Ollama was already running; LOKI reused the existing service",
            }
        binary = self.find_binary()
        if not binary:
            raise CapabilityNotSupported(
                "Ollama is not installed on this machine, so LOKI cannot start it",
                provider=self.id,
                hint="Install Ollama from https://ollama.com/download or configure another provider",
            )
        if self.supervisor is None:
            raise ProviderError(
                "No process supervisor is available to start Ollama", provider=self.id
            )
        host, port = self.host_port
        env = {"OLLAMA_HOST": f"{host}:{port}"}
        process = self.supervisor.spawn(
            name="ollama",
            command=[binary, "serve"],
            env=env,
            port=port,
            host=host,
            health_url=f"{self.endpoint}/api/version",
            log_name="ollama",
            display_name="Ollama service",
        )
        healthy = self.supervisor.wait_healthy("ollama", timeout=timeout)
        if not healthy:
            raise ProviderError(
                "Ollama was started but did not become ready in time",
                provider=self.id,
                pid=process.pid,
                timeout=timeout,
                endpoint=self.endpoint,
            )
        return {
            "provider": self.id,
            "started": True,
            "already_running": False,
            "pid": process.pid,
            "endpoint": self.endpoint,
            "binary": binary,
            "managed_by_loki": True,
        }

    def stop_runtime(self, timeout: float = 20.0) -> Dict[str, Any]:
        if self.supervisor is None or not self.supervisor.get("ollama"):
            raise CapabilityNotSupported(
                "LOKI did not start Ollama on this machine, so it will not stop it "
                "(another application may be using the service)",
                provider=self.id,
            )
        stopped = self.supervisor.stop("ollama", timeout=timeout)
        return {"provider": self.id, "stopped": stopped, "managed_by_loki": True}

    # ------------------------------------------------------------------ #
    # model lifecycle
    # ------------------------------------------------------------------ #
    def loaded(self) -> Dict[str, Dict[str, Any]]:
        return {
            str(item.get("name") or item.get("model")): item
            for item in self._ps()
            if item.get("name") or item.get("model")
        }

    def load_model(self, model_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        timeout = float(timeout or self.config.get("resources.load_timeout_seconds", 240))
        already = self.loaded()
        if model_id in already:
            return {
                "provider": self.id,
                "model": model_id,
                "loaded": True,
                "already_loaded": True,
                "size": already[model_id].get("size"),
            }
        keep_alive = str(self.settings.get("keep_alive") or "30m")
        try:
            result = http_request(
                f"{self.endpoint}/api/generate",
                method="POST",
                json_body={"model": model_id, "keep_alive": keep_alive},
                timeout=timeout,
                provider=self.id,
            )
        except ProviderUnavailable as exc:
            raise ModelLoadError(
                f"Could not reach Ollama to load {model_id}",
                provider=self.id,
                model=model_id,
                reason=exc.message,
            ) from exc
        if result.status >= 400:
            raise ModelLoadError(
                f"Ollama refused to load {model_id}",
                provider=self.id,
                model=model_id,
                status=result.status,
                detail=truncate(result.text, 400),
            )
        now_loaded = self.loaded()
        loaded = model_id in now_loaded
        return {
            "provider": self.id,
            "model": model_id,
            "loaded": loaded,
            "already_loaded": False,
            "keep_alive": keep_alive,
            "size": (now_loaded.get(model_id) or {}).get("size"),
            "size_vram": (now_loaded.get(model_id) or {}).get("size_vram"),
        }

    def unload_model(self, model_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        try:
            result = http_request(
                f"{self.endpoint}/api/generate",
                method="POST",
                json_body={"model": model_id, "keep_alive": 0},
                timeout=float(timeout or 30.0),
                provider=self.id,
            )
        except ProviderUnavailable as exc:
            raise ProviderError(
                f"Could not reach Ollama to unload {model_id}",
                provider=self.id,
                model=model_id,
                reason=exc.message,
            ) from exc
        if result.status >= 400:
            raise ProviderError(
                f"Ollama refused to unload {model_id}",
                provider=self.id,
                status=result.status,
                detail=truncate(result.text, 300),
            )
        return {
            "provider": self.id,
            "model": model_id,
            "unloaded": model_id not in self.loaded(),
        }

    # ------------------------------------------------------------------ #
    # inference
    # ------------------------------------------------------------------ #
    def _chat_options(
        self, temperature: float, max_tokens: Optional[int], options: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        merged: Dict[str, Any] = {"temperature": float(temperature)}
        if max_tokens is not None:
            merged["num_predict"] = int(max_tokens)
        for key, value in (options or {}).items():
            if value is not None:
                merged[key] = value
        return merged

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
        from ..utils import monotonic

        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": self._chat_options(temperature, max_tokens, options),
        }
        if tools:
            payload["tools"] = tools
        started = monotonic()
        result = http_request(
            f"{self.endpoint}/api/chat",
            method="POST",
            json_body=payload,
            timeout=float(timeout or 120.0),
            provider=self.id,
        )
        elapsed = (monotonic() - started) * 1000
        if result.status >= 400:
            raise ProviderError(
                f"Ollama rejected the chat request: HTTP {result.status}",
                provider=self.id,
                model=model,
                detail=truncate(result.text, 400),
            )
        data = result.json() or {}
        message = data.get("message") or {}
        return GenerationResult(
            provider=self.id,
            model=str(data.get("model") or model),
            text=str(message.get("content") or ""),
            finish_reason=data.get("done_reason") or ("stop" if data.get("done") else None),
            prompt_tokens=data.get("prompt_eval_count"),
            completion_tokens=data.get("eval_count"),
            duration_ms=elapsed,
            tool_calls=list(message.get("tool_calls") or []),
            raw={
                "total_duration": data.get("total_duration"),
                "load_duration": data.get("load_duration"),
                "eval_duration": data.get("eval_duration"),
                "thinking": message.get("thinking"),
            },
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
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
            "options": self._chat_options(temperature, max_tokens, options),
        }
        if tools:
            payload["tools"] = tools
        for chunk in iter_ndjson(
            f"{self.endpoint}/api/chat",
            payload,
            timeout=float(timeout or 180.0),
            provider=self.id,
        ):
            message = chunk.get("message") or {}
            content = message.get("content") or ""
            done = bool(chunk.get("done"))
            tool_calls = message.get("tool_calls") or []
            if content or tool_calls or done:
                yield {
                    "delta": content,
                    "done": done,
                    "tool_calls": tool_calls,
                    "finish_reason": chunk.get("done_reason"),
                }

    def embed(self, model: str, texts: List[str], timeout: float = 60.0) -> List[List[float]]:
        payload = {"model": model, "input": texts}
        result = http_request(
            f"{self.endpoint}/api/embed",
            method="POST",
            json_body=payload,
            timeout=timeout,
            provider=self.id,
        )
        if result.status == 404:
            # Older Ollama exposes /api/embeddings with a single prompt.
            vectors: List[List[float]] = []
            for text in texts:
                legacy = http_request(
                    f"{self.endpoint}/api/embeddings",
                    method="POST",
                    json_body={"model": model, "prompt": text},
                    timeout=timeout,
                    provider=self.id,
                )
                if legacy.status >= 400:
                    raise ProviderError(
                        "Ollama does not support embeddings for this model",
                        provider=self.id,
                        model=model,
                        status=legacy.status,
                    )
                data = legacy.json() or {}
                vector = data.get("embedding")
                if isinstance(vector, list):
                    vectors.append(vector)
            return vectors
        if result.status >= 400:
            raise ProviderError(
                f"Ollama rejected the embedding request: HTTP {result.status}",
                provider=self.id,
                model=model,
                detail=truncate(result.text, 300),
            )
        data = result.json() or {}
        embeddings = data.get("embeddings")
        if isinstance(embeddings, list):
            return [list(map(float, vector)) for vector in embeddings if isinstance(vector, list)]
        return []


__all__ = ["OllamaAdapter", "candidate_binaries", "model_storage_dirs"]
