"""Adapters for LocalAI, KoboldCpp and Jan.

Each adapter is honest about what it can do: LocalAI and KoboldCpp can be
started by LOKI when their executable is present, Jan cannot (its server is
controlled by the Jan application) and says so instead of pretending.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..discovery.modelfiles import scan_model_files
from ..errors import CapabilityNotSupported, ModelLoadError, ProviderError, ProviderUnavailable
from ..modelmeta import enrich_from_name
from ..paths import os_family
from ..utils import (
    http_json,
    http_request,
    is_port_open,
    safe_int,
    truncate,
    utc_now_iso,
    which,
)
from .base import HealthReport, ModelInfo, ProviderCapabilities, ProviderStatus
from .openai_compat import OpenAICompatibleAdapter


# --------------------------------------------------------------------------- #
# LocalAI
# --------------------------------------------------------------------------- #
class LocalAIAdapter(OpenAICompatibleAdapter):
    id = "localai"
    display_name = "LocalAI"
    default_endpoint = "http://127.0.0.1:8080"
    binaries = ("local-ai", "localai", "local-ai.exe")

    def install_dirs(self) -> List[str]:
        home = Path.home()
        dirs = [
            home / ".local" / "share" / "local-ai",
            Path("/usr/share/local-ai"),
            Path("/opt/local-ai"),
        ]
        if os_family() == "windows":
            local = os.environ.get("LOCALAPPDATA")
            if local:
                dirs.append(Path(local) / "LocalAI")
        return [str(path) for path in dirs]

    def model_roots(self) -> List[str]:
        roots = [
            Path(str(self.settings.get("models_dir") or "")).expanduser()
            if self.settings.get("models_dir")
            else None,
            Path.home() / ".local" / "share" / "local-ai" / "models",
            Path("/usr/share/local-ai/models"),
            Path("/models"),
        ]
        return [str(root) for root in roots if root and Path(root).exists()]

    def find_binary(self) -> Optional[str]:
        configured = self.settings.get("binary")
        if configured and Path(str(configured)).expanduser().is_file():
            return str(Path(str(configured)).expanduser())
        for name in self.binaries:
            found = which(name, extra_dirs=self.install_dirs())
            if found:
                return found
        return None

    def discover(self, deep: bool = True) -> ProviderStatus:
        status = super().discover(deep=deep)
        binary = self.find_binary()
        status.executable = binary
        installed_dirs = [d for d in self.install_dirs() if Path(d).exists()]
        status.storage_dirs = self.model_roots()
        if binary or installed_dirs:
            status.installed = True
            status.evidence.append(f"LocalAI binary: {binary or 'not found'}")
        if not status.reachable and deep:
            files = scan_model_files(self.model_roots(), extensions=(".gguf", ".bin"))
            if files and not status.models:
                status.models = [
                    ModelInfo(
                        provider=self.id,
                        id=item.stem,
                        name=item.stem,
                        family=enrich_from_name(item.stem, quantization=item.quant)["family"],
                        parameter_size=item.parameter_size,
                        parameter_count=item.parameter_count,
                        quantization=item.quant,
                        size_bytes=item.size_bytes,
                        available=False,
                        state="unavailable",
                        endpoint=self.endpoint,
                        source="disk",
                        metadata={"path": str(item.path), "reason": "LocalAI server is not running"},
                    )
                    for item in files[:50]
                ]
                status.evidence.append(f"{len(files)} model file(s) on disk (server offline)")
        if status.reachable and not status.models:
            status.error = None
            status.metadata["hint"] = "LocalAI is running but exposes no models"
        return status

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            can_start_runtime=bool(self.find_binary()),
            can_stop_runtime=True,
            can_load_model=False,
            can_unload_model=False,
            supports_streaming=True,
            supports_tools=True,
            supports_vision=True,
            supports_embeddings=True,
            supports_openai_api=True,
            is_cloud=False,
            notes=["LocalAI manages model loading itself via its gallery/model configuration"],
        )

    def start_runtime(self, timeout: float = 90.0) -> Dict[str, Any]:
        if self.health().healthy:
            return {
                "provider": self.id,
                "started": False,
                "already_running": True,
                "endpoint": self.endpoint,
            }
        binary = self.find_binary()
        if not binary:
            raise CapabilityNotSupported(
                "LocalAI is not installed", provider=self.id
            )
        if self.supervisor is None:
            raise ProviderError("No process supervisor available", provider=self.id)
        host, port = self.endpoint_host_port
        process = self.supervisor.spawn(
            name="localai",
            command=[binary, "--address", f"{host}:{port}"],
            port=port,
            host=host,
            health_url=f"{self.endpoint}/v1/models",
            log_name="localai",
            display_name="LocalAI server",
        )
        if not self.supervisor.wait_healthy("localai", timeout=timeout):
            raise ProviderError(
                "LocalAI did not become ready", provider=self.id, pid=process.pid
            )
        return {"provider": self.id, "started": True, "pid": process.pid}


# --------------------------------------------------------------------------- #
# KoboldCpp
# --------------------------------------------------------------------------- #
class KoboldCppAdapter(OpenAICompatibleAdapter):
    id = "koboldcpp"
    display_name = "KoboldCpp"
    default_endpoint = "http://127.0.0.1:5001"
    binaries = ("koboldcpp", "koboldcpp.exe", "koboldcpp-linux-x64")

    def install_dirs(self) -> List[str]:
        home = Path.home()
        dirs = [home / "koboldcpp", home / "KoboldCpp", Path("/opt/koboldcpp")]
        if os_family() == "windows":
            for env in ("LOCALAPPDATA", "PROGRAMFILES", "USERPROFILE"):
                base = os.environ.get(env)
                if base:
                    dirs.append(Path(base) / "KoboldCpp")
        return [str(path) for path in dirs]

    def model_roots(self) -> List[str]:
        configured = self.settings.get("model_dirs") or []
        if isinstance(configured, str):
            configured = [configured]
        roots = [str(Path(str(item)).expanduser()) for item in configured]
        roots.extend(str(path) for path in self.install_dirs())
        roots.append(str(Path.home() / "models"))
        seen: List[str] = []
        for root in roots:
            if root not in seen and Path(root).exists():
                seen.append(root)
        return seen

    def find_binary(self) -> Optional[str]:
        configured = self.settings.get("binary")
        if configured and Path(str(configured)).expanduser().is_file():
            return str(Path(str(configured)).expanduser())
        for name in self.binaries:
            found = which(name, extra_dirs=self.install_dirs())
            if found:
                return found
        return None

    def model_name(self) -> Optional[str]:
        try:
            payload = http_json(f"{self.endpoint}/api/v1/model", timeout=3.0, provider=self.id)
            if isinstance(payload, dict):
                return str(payload.get("result") or "") or None
        except (ProviderUnavailable, ProviderError):
            return None
        return None

    def version(self) -> Optional[str]:
        try:
            payload = http_json(f"{self.endpoint}/api/extra/version", timeout=3.0, provider=self.id)
            if isinstance(payload, dict):
                return str(payload.get("version") or payload.get("result") or "") or None
        except (ProviderUnavailable, ProviderError):
            return None
        return None

    def discover(self, deep: bool = True) -> ProviderStatus:
        status = super().discover(deep=deep)
        binary = self.find_binary()
        status.executable = binary
        status.storage_dirs = self.model_roots()
        if binary:
            status.installed = True
            status.evidence.append(f"KoboldCpp binary: {binary}")
        status.version = self.version() or status.version
        current = self.model_name()
        if current:
            status.metadata["loaded_model"] = current
            for model in status.models:
                if model.id == current or model.name == current:
                    model.loaded = True
                    model.state = "loaded"
        if not status.reachable and deep:
            files = scan_model_files(self.model_roots(), extensions=(".gguf",))
            if files:
                status.models = status.models or [
                    ModelInfo(
                        provider=self.id,
                        id=str(item.path),
                        name=item.stem,
                        parameter_size=item.parameter_size,
                        parameter_count=item.parameter_count,
                        quantization=item.quant,
                        size_bytes=item.size_bytes,
                        available=bool(binary),
                        state="installed" if binary else "unavailable",
                        endpoint=self.endpoint,
                        source="disk",
                        metadata={"path": str(item.path)},
                    )
                    for item in files[:50]
                ]
                status.evidence.append(f"{len(files)} GGUF file(s) on disk")
        if status.reachable and not status.models:
            status.metadata["hint"] = (
                "KoboldCpp is running but did not report models through the OpenAI API"
            )
        return status

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            can_start_runtime=bool(self.find_binary()),
            can_stop_runtime=True,
            can_load_model=True,
            can_unload_model=False,
            supports_streaming=True,
            supports_tools=True,
            supports_vision=False,
            supports_embeddings=True,
            supports_openai_api=True,
            is_cloud=False,
            notes=["Model switching uses KoboldCpp's /api/v1/model endpoint"],
        )

    def start_runtime(self, timeout: float = 180.0, model_path: Optional[str] = None) -> Dict[str, Any]:
        if self.health().healthy:
            return {
                "provider": self.id,
                "started": False,
                "already_running": True,
                "endpoint": self.endpoint,
            }
        binary = self.find_binary()
        if not binary:
            raise CapabilityNotSupported("KoboldCpp is not installed", provider=self.id)
        if self.supervisor is None:
            raise ProviderError("No process supervisor available", provider=self.id)
        target = model_path or self._pick_model()
        if not target:
            raise CapabilityNotSupported(
                "No GGUF model available for KoboldCpp",
                provider=self.id,
                searched=self.model_roots(),
            )
        host, port = self.endpoint_host_port
        command = [
            binary,
            "--model",
            str(target),
            "--port",
            str(port),
            "--host",
            host,
            "--skiplauncher",
        ]
        process = self.supervisor.spawn(
            name="koboldcpp",
            command=command,
            port=port,
            host=host,
            health_url=f"{self.endpoint}/api/v1/model",
            log_name="koboldcpp",
            display_name="KoboldCpp server",
        )
        if not self.supervisor.wait_healthy("koboldcpp", timeout=timeout):
            raise ProviderError(
                "KoboldCpp did not become ready", provider=self.id, pid=process.pid
            )
        return {"provider": self.id, "started": True, "pid": process.pid, "model": str(target)}

    def _pick_model(self) -> Optional[str]:
        files = scan_model_files(self.model_roots(), extensions=(".gguf",))
        return str(files[0].path) if files else None

    def load_model(self, model_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        path = Path(str(model_id)).expanduser()
        name = path.name if path.suffix else str(model_id)
        try:
            result = http_request(
                f"{self.endpoint}/api/v1/model",
                method="POST",
                json_body={"model_name": name},
                timeout=float(timeout or 180),
                provider=self.id,
            )
        except ProviderUnavailable as exc:
            raise ModelLoadError(
                "KoboldCpp is not reachable", provider=self.id, model=model_id, reason=exc.message
            ) from exc
        if result.status >= 400:
            raise ModelLoadError(
                "KoboldCpp rejected the model load request",
                provider=self.id,
                model=model_id,
                status=result.status,
                detail=truncate(result.text, 300),
            )
        loaded_now = (self.model_name() or "") == name
        return {"provider": self.id, "model": model_id, "loaded": loaded_now}

    def stop_runtime(self, timeout: float = 25.0) -> Dict[str, Any]:
        if self.supervisor is None or not self.supervisor.get("koboldcpp"):
            raise CapabilityNotSupported(
                "LOKI did not start KoboldCpp, so it will not stop it", provider=self.id
            )
        return {"provider": self.id, "stopped": self.supervisor.stop("koboldcpp", timeout=timeout)}


# --------------------------------------------------------------------------- #
# Jan
# --------------------------------------------------------------------------- #
class JanAdapter(OpenAICompatibleAdapter):
    id = "jan"
    display_name = "Jan"
    default_endpoint = "http://127.0.0.1:1337"

    def install_dirs(self) -> List[str]:
        home = Path.home()
        family = os_family()
        dirs: List[str] = []
        if family == "windows":
            appdata = os.environ.get("APPDATA")
            if appdata:
                dirs.append(str(Path(appdata) / "Jan"))
            local = os.environ.get("LOCALAPPDATA")
            if local:
                dirs.append(str(Path(local) / "Programs" / "Jan"))
        elif family == "macos":
            dirs.append(str(home / "Library" / "Application Support" / "Jan"))
            dirs.append("/Applications/Jan.app")
        else:
            dirs.append(str(home / ".config" / "Jan"))
            dirs.append(str(home / ".local" / "share" / "Jan"))
            dirs.append("/opt/Jan.AppImage")
        dirs.append(str(home / "jan"))
        return dirs

    def model_roots(self) -> List[str]:
        roots: List[str] = []
        for directory in self.install_dirs():
            base = Path(directory)
            roots.append(str(base / "data" / "models"))
            roots.append(str(base / "models"))
        roots.append(str(Path.home() / "jan" / "models"))
        seen: List[str] = []
        for root in roots:
            if root not in seen and Path(root).exists():
                seen.append(root)
        return seen

    def discover(self, deep: bool = True) -> ProviderStatus:
        status = super().discover(deep=deep)
        installed_dirs = [d for d in self.install_dirs() if Path(d).exists()]
        status.installed = status.installed or bool(installed_dirs)
        status.storage_dirs = self.model_roots()
        if installed_dirs:
            status.evidence.append(f"Jan application data: {installed_dirs[0]}")
        if deep:
            files = scan_model_files(self.model_roots(), extensions=(".gguf",))
            known = {model.id for model in status.models}
            for item in files[:80]:
                if item.stem in known:
                    continue
                info = enrich_from_name(item.stem, quantization=item.quant, size_bytes=item.size_bytes)
                status.models.append(
                    ModelInfo(
                        provider=self.id,
                        id=item.stem,
                        name=item.stem,
                        family=info["family"],
                        parameter_size=info["parameter_size"],
                        parameter_count=info["parameter_count"],
                        quantization=info["quantization"],
                        context_window=info["context_window"],
                        size_bytes=item.size_bytes,
                        vision=bool(info["vision"]),
                        tools=bool(info["tools"]),
                        loaded=False,
                        available=status.reachable,
                        state="installed" if status.reachable else "unavailable",
                        endpoint=self.endpoint,
                        source="disk",
                        metadata={
                            "path": str(item.path),
                            "note": "Requires Jan's local API server" if not status.reachable else "",
                        },
                        discovered_at=utc_now_iso(),
                    )
                )
        if status.installed and not status.reachable:
            status.metadata["hint"] = (
                "Jan is installed. Start Jan and enable its local API server to use its models "
                "from LOKI, or let LOKI serve the same GGUF files through llama.cpp."
            )
        if not status.reachable and not status.installed:
            status.error = "Jan is not installed"
        return status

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
            is_cloud=False,
            notes=[
                "Jan's API server is controlled by the Jan desktop application",
                "LOKI cannot start Jan automatically (no documented headless mode)",
            ],
        )

    def start_runtime(self, timeout: float = 30.0) -> Dict[str, Any]:
        raise CapabilityNotSupported(
            "Jan's local API server can only be started from the Jan application; "
            "enable it in Jan's settings, or point LOKI at another local provider",
            provider=self.id,
        )


__all__ = ["LocalAIAdapter", "KoboldCppAdapter", "JanAdapter"]
