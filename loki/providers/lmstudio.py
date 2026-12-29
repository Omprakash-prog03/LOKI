"""LM Studio adapter.

LM Studio ships a local OpenAI compatible server (default port 1234) plus a
native REST API (``/api/v0``) and a CLI (``lms``).  LOKI uses, in order:

1. The native REST API for model inventories that include load state.
2. The OpenAI compatible API for inference.
3. The documented ``lms`` CLI for starting the server and loading models
   (only when the CLI is actually installed).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..errors import CapabilityNotSupported, ModelLoadError, ProviderError, ProviderUnavailable
from ..modelmeta import canonical_quant, enrich_from_name
from ..paths import os_family
from ..utils import (
    http_json,
    http_request,
    is_port_open,
    normalize_endpoint,
    parse_endpoint,
    safe_int,
    truncate,
    utc_now_iso,
    which,
)
from .base import HealthReport, ModelInfo, ProviderCapabilities, ProviderStatus
from .openai_compat import OpenAICompatibleAdapter

GiB = 1024**3


def install_dirs() -> List[str]:
    home = Path.home()
    family = os_family()
    dirs: List[str] = []
    if family == "windows":
        local = os.environ.get("LOCALAPPDATA")
        appdata = os.environ.get("APPDATA")
        if local:
            dirs.append(str(Path(local) / "LM-Studio"))
            dirs.append(str(Path(local) / "Programs" / "LM Studio"))
        if appdata:
            dirs.append(str(Path(appdata) / "LM Studio"))
    elif family == "macos":
        dirs.append("/Applications/LM Studio.app")
        dirs.append(str(home / ".lmstudio"))
    else:
        dirs.append(str(home / ".lmstudio"))
        dirs.append(str(home / ".config" / "LM Studio"))
    env = os.environ.get("LMSTUDIO_HOME")
    if env:
        dirs.insert(0, env)
    return dirs


def model_dirs() -> List[str]:
    home = Path.home()
    candidates = [
        home / ".lmstudio" / "models",
        home / ".cache" / "lm-studio" / "models",
        home / "Documents" / "LM Studio" / "models",
    ]
    if os_family() == "windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "LM-Studio" / "models")
    return [str(path) for path in candidates]


def lms_cli() -> Optional[str]:
    found = which("lms")
    if found:
        return found
    home = Path.home()
    candidates = [home / ".lmstudio" / "bin" / "lms"]
    if os_family() == "windows":
        candidates = [home / ".lmstudio" / "bin" / "lms.exe"]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


class LMStudioAdapter(OpenAICompatibleAdapter):
    id = "lmstudio"
    display_name = "LM Studio"
    default_endpoint = "http://127.0.0.1:1234"

    # ------------------------------------------------------------------ #
    def native_models(self) -> List[Dict[str, Any]]:
        """LM Studio's ``/api/v0/models`` includes state and context length.

        Older builds and "OpenAI compatible only" setups answer 404 here; that
        is a documented possibility, not an error, so the caller can fall back
        to ``/v1/models``.
        """
        result = http_request(
            f"{self.endpoint}/api/v0/models",
            timeout=6.0,
            headers=self._headers(),
            provider=self.id,
        )
        if result.status == 404:
            return []
        if result.status >= 400:
            raise ProviderUnavailable(
                f"HTTP {result.status} from /api/v0/models",
                provider=self.id,
                endpoint=self.endpoint,
            )
        payload = result.json()
        if isinstance(payload, dict) and isinstance(payload.get("data"), list):
            return [item for item in payload["data"] if isinstance(item, dict)]
        return []

    def health(self) -> HealthReport:
        from ..utils import monotonic

        started = monotonic()
        try:
            result = http_request(
                f"{self.endpoint}/v1/models",
                timeout=3.0,
                headers=self._headers(),
                provider=self.id,
            )
            latency = (monotonic() - started) * 1000
            healthy = result.status < 400
            return HealthReport(
                provider=self.id,
                healthy=healthy,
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

    def build_model(self, entry: Dict[str, Any], loaded_names: Optional[set] = None) -> Optional[ModelInfo]:
        model_id = entry.get("id") or entry.get("model")
        if not model_id:
            return None
        model_id = str(model_id)
        quant = canonical_quant(entry.get("quantization"))
        context = safe_int(entry.get("max_context_length")) or safe_int(entry.get("loaded_context_length"))
        publisher = entry.get("publisher") if isinstance(entry.get("publisher"), str) else None
        info = enrich_from_name(
            model_id,
            family=entry.get("arch") if isinstance(entry.get("arch"), str) else publisher,
            quantization=quant,
            context_window=context,
        )
        state = str(entry.get("state") or "not-loaded")
        loaded = state == "loaded" or model_id in (loaded_names or set())
        model_type = str(entry.get("type") or "llm")
        compatibility = entry.get("compatibility_type")
        return ModelInfo(
            provider=self.id,
            id=model_id,
            name=model_id,
            family=info["family"],
            parameter_size=info["parameter_size"],
            parameter_count=info["parameter_count"],
            quantization=info["quantization"],
            context_window=info["context_window"],
            size_bytes=safe_int(entry.get("size_bytes")),
            vision=model_type in {"vlm", "vision"} or bool(info["vision"]),
            tools=True,
            embeddings=model_type in {"embeddings", "embedding"} or bool(info["embeddings"]),
            loaded=loaded,
            available=compatibility != "incompatible",
            state="loaded" if loaded else ("installed" if compatibility != "incompatible" else "incompatible"),
            endpoint=self.endpoint,
            memory_required_bytes=info["memory_required_bytes"],
            metadata={
                "arch": entry.get("arch"),
                "publisher": publisher,
                "model_type": model_type,
                "compatibility_type": compatibility,
                "max_context_length": context,
                "derived": info["derived"],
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
        cli = lms_cli()
        installed_dirs = [d for d in install_dirs() if Path(d).exists()]
        status.metadata["cli"] = cli
        status.storage_dirs = [d for d in model_dirs() if Path(d).exists()]
        status.installed = bool(cli or installed_dirs)
        if cli:
            status.evidence.append(f"lms CLI: {cli}")
        if installed_dirs:
            status.evidence.append(f"install dir: {installed_dirs[0]}")
        try:
            native = self.native_models()
            status.reachable = status.running = True
            status.installed = True
            models: List[ModelInfo] = []
            for entry in native:
                model = self.build_model(entry)
                if model:
                    models.append(model)
            if not models:
                # Fall back to the OpenAI listing when the native API is
                # disabled.  Use the raw listing (not list_models) to avoid
                # recursing back into discover().
                entries = self.raw_models()
                loaded = {
                    str(entry.get("id") or entry.get("model") or "")
                    for entry in entries
                    if str(entry.get("state") or "").lower() == "loaded"
                }
                built = [self.build_model(entry, loaded) for entry in entries]
                models = [model for model in built if model is not None]
            status.models = models
            status.evidence.append(f"{len(models)} model(s) from LM Studio API")
            status.version = self._version()
        except ProviderUnavailable as exc:
            status.reachable = status.running = False
            status.error = exc.message
            if status.installed and cli:
                status.metadata["hint"] = (
                    "LM Studio is installed but its local server is not running; "
                    "LOKI can start it with the lms CLI"
                )
            elif status.installed:
                status.metadata["hint"] = (
                    "LM Studio application found. Enable the local server in LM Studio "
                    "(Developer tab) or install the lms CLI"
                )
        except (ProviderError, ValueError) as exc:
            status.error = str(exc)
        status.health = self.health()
        if status.health.healthy:
            status.reachable = status.running = True
        return self._remember(status)

    def capabilities(self) -> ProviderCapabilities:
        cli = bool(lms_cli())
        return ProviderCapabilities(
            can_start_runtime=cli,
            can_stop_runtime=cli,
            can_load_model=cli,
            can_unload_model=cli,
            supports_streaming=True,
            supports_tools=True,
            supports_vision=True,
            supports_embeddings=True,
            supports_openai_api=True,
            is_cloud=False,
            notes=[
                "Server control requires the lms CLI"
                if not cli
                else "Controlled through the lms CLI",
                "Models load just-in-time when the CLI is unavailable",
            ],
        )

    # ------------------------------------------------------------------ #
    # runtime
    # ------------------------------------------------------------------ #
    def _lms(self, args: List[str], timeout: float = 60.0) -> Any:
        from ..utils import run_command

        cli = lms_cli()
        if not cli:
            raise CapabilityNotSupported(
                "The LM Studio CLI (lms) is not installed, so LOKI cannot control the server",
                provider=self.id,
            )
        result = run_command([cli, *args], timeout=timeout)
        return result

    def start_runtime(self, timeout: float = 90.0) -> Dict[str, Any]:
        if self.health().healthy:
            return {
                "provider": self.id,
                "started": False,
                "already_running": True,
                "endpoint": self.endpoint,
                "detail": "LM Studio's server was already running",
            }
        cli = lms_cli()
        if not cli:
            raise CapabilityNotSupported(
                "LM Studio's local server is not running and the lms CLI is unavailable. "
                "Open LM Studio and enable the local server (Developer tab).",
                provider=self.id,
            )
        host, port = self.endpoint_host_port
        result = self._lms(["server", "start", "--port", str(port)], timeout=min(timeout, 60))
        if not result.ok:
            raise ProviderError(
                "lms server start failed",
                provider=self.id,
                stdout=truncate(result.stdout, 300),
                stderr=truncate(result.stderr, 300),
            )
        healthy = self._wait_healthy(timeout)
        if not healthy:
            raise ProviderError(
                "LM Studio's server did not become ready in time",
                provider=self.id,
                endpoint=self.endpoint,
            )
        return {
            "provider": self.id,
            "started": True,
            "already_running": False,
            "endpoint": self.endpoint,
            "cli": cli,
        }

    def _wait_healthy(self, timeout: float) -> bool:
        from ..utils import monotonic
        import time

        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if self.health().healthy:
                return True
            time.sleep(0.5)
        return False

    def stop_runtime(self, timeout: float = 20.0) -> Dict[str, Any]:
        if not lms_cli():
            raise CapabilityNotSupported(
                "The lms CLI is required to stop LM Studio's server", provider=self.id
            )
        result = self._lms(["server", "stop"], timeout=timeout)
        if not result.ok:
            raise ProviderError(
                "lms server stop failed",
                provider=self.id,
                stderr=truncate(result.stderr, 300),
            )
        return {"provider": self.id, "stopped": True}

    # ------------------------------------------------------------------ #
    # model lifecycle
    # ------------------------------------------------------------------ #
    def load_model(self, model_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        timeout = float(timeout or self.config.get("resources.load_timeout_seconds", 240))
        for entry in self.native_models():
            if str(entry.get("id")) == model_id and entry.get("state") == "loaded":
                return {
                    "provider": self.id,
                    "model": model_id,
                    "loaded": True,
                    "already_loaded": True,
                }
        if lms_cli():
            result = self._lms(["load", model_id, "--yes"], timeout=timeout)
            if not result.ok:
                raise ModelLoadError(
                    "lms load failed",
                    provider=self.id,
                    model=model_id,
                    stderr=truncate(result.stderr, 400),
                    stdout=truncate(result.stdout, 400),
                )
            return {"provider": self.id, "model": model_id, "loaded": True, "via": "lms"}
        # Just-in-time loading through a minimal completion request.
        try:
            self.generate(
                model=model_id,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=1,
                timeout=min(timeout, 120.0),
            )
        except ProviderError as exc:
            raise ModelLoadError(
                "LM Studio could not load the model automatically",
                provider=self.id,
                model=model_id,
                detail=exc.message,
            ) from exc
        return {
            "provider": self.id,
            "model": model_id,
            "loaded": True,
            "via": "jit",
            "note": "Model was loaded on demand by LM Studio",
        }

    def unload_model(self, model_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        if not lms_cli():
            raise CapabilityNotSupported(
                "Unloading requires the LM Studio CLI (lms)",
                provider=self.id,
                model=model_id,
            )
        result = self._lms(["unload", model_id], timeout=float(timeout or 60))
        if not result.ok:
            raise ProviderError(
                "lms unload failed",
                provider=self.id,
                model=model_id,
                stderr=truncate(result.stderr, 300),
            )
        return {"provider": self.id, "model": model_id, "unloaded": True}

    def _loaded_names(self) -> set:
        try:
            return {
                str(entry.get("id"))
                for entry in self.native_models()
                if entry.get("state") == "loaded"
            }
        except ProviderUnavailable:
            return set()


__all__ = ["LMStudioAdapter", "lms_cli", "install_dirs", "model_dirs"]
