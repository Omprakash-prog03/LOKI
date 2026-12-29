"""llama.cpp adapter.

llama.cpp has no single canonical installation layout, so LOKI looks for the
documented ``llama-server`` binary on PATH and in common build directories, and
treats ``*.gguf`` files in the configured model directories as candidate
models.  When LOKI starts ``llama-server`` itself it records the process so it
can be stopped again; a server started by the user is only ever read.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..errors import CapabilityNotSupported, ModelLoadError, ProviderError, ProviderUnavailable
from ..modelmeta import canonical_quant, enrich_from_name, parse_parameter_size
from ..paths import os_family
from ..utils import (
    find_free_port,
    http_json,
    http_request,
    is_port_open,
    parse_endpoint,
    safe_int,
    truncate,
    utc_now_iso,
    which,
)
from .base import (
    GenerationResult,
    HealthReport,
    ModelInfo,
    ProviderCapabilities,
    ProviderStatus,
)
from .openai_compat import OpenAICompatibleAdapter

BINARY_NAMES = ("llama-server", "llama-server.exe", "server", "server.exe")
MAX_GGUF_SCAN = 400


def build_dirs() -> List[str]:
    home = Path.home()
    candidates = [
        home / "llama.cpp" / "build" / "bin",
        home / "llama.cpp",
        Path("/opt/llama.cpp/build/bin"),
        Path("/usr/local/lib/llama.cpp"),
        Path("/usr/lib/llama.cpp"),
        Path("/opt/homebrew/bin"),
    ]
    if os_family() == "windows":
        for env in ("LOCALAPPDATA", "PROGRAMFILES"):
            base = os.environ.get(env)
            if base:
                candidates.append(Path(base) / "llama.cpp" / "build" / "bin")
                candidates.append(Path(base) / "llama.cpp")
    return [str(path) for path in candidates]


def default_model_dirs() -> List[str]:
    home = Path.home()
    candidates = [
        home / "models",
        home / ".local" / "share" / "llamacpp" / "models",
        home / "llama.cpp" / "models",
        Path("/usr/share/llama.cpp/models"),
    ]
    return [str(path) for path in candidates]


class LlamaCppAdapter(OpenAICompatibleAdapter):
    id = "llamacpp"
    display_name = "llama.cpp"
    default_endpoint = "http://127.0.0.1:8080"

    # ------------------------------------------------------------------ #
    # binaries & model files
    # ------------------------------------------------------------------ #
    def find_binary(self) -> Optional[str]:
        configured = self.settings.get("binary")
        if configured and Path(str(configured)).expanduser().is_file():
            return str(Path(str(configured)).expanduser())
        for name in BINARY_NAMES:
            found = which(name, extra_dirs=build_dirs())
            if found:
                return found
        return None

    def model_roots(self) -> List[str]:
        roots: List[str] = []
        try:
            self.paths.models_dir.mkdir(parents=True, exist_ok=True)
        except OSError:  # pragma: no cover - read-only data dir
            pass
        configured = self.settings.get("model_dirs") or []
        if isinstance(configured, str):
            configured = [configured]
        for entry in list(configured) + list(self.config.get("discovery.extra_model_dirs", []) or []):
            roots.append(str(Path(str(entry)).expanduser()))
        # Models LOKI downloaded itself live in the LOKI data directory, which
        # is not a conventional llama.cpp location.
        try:
            roots.append(str(self.paths.models_dir))
        except Exception:  # pragma: no cover - paths are always present
            pass
        roots.extend(default_model_dirs())
        deduped: List[str] = []
        for root in roots:
            if root not in deduped:
                deduped.append(root)
        return [root for root in deduped if Path(root).exists()]

    def scan_models(self, roots: Optional[List[str]] = None) -> List[Tuple[Path, int]]:
        """Bounded scan for GGUF weights (never a full disk walk)."""
        found: List[Tuple[Path, int]] = []
        for root in roots if roots is not None else self.model_roots():
            base = Path(root)
            try:
                for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
                    depth = len(Path(dirpath).relative_to(base).parts)
                    if depth >= 3:
                        dirnames[:] = []
                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                    for filename in filenames:
                        if len(found) >= MAX_GGUF_SCAN:
                            return found
                        if not filename.lower().endswith(".gguf"):
                            continue
                        path = Path(dirpath) / filename
                        try:
                            size = path.stat().st_size
                        except OSError:
                            continue
                        if size < 1024 * 1024:
                            continue
                        found.append((path, size))
            except OSError:
                continue
        found.sort(key=lambda item: str(item[0]))
        return found

    def models_from_disk(self) -> List[ModelInfo]:
        from ..modelmeta import estimate_memory_requirement, quant_bits

        models: List[ModelInfo] = []
        for path, size in self.scan_models():
            stem = path.name[: -len(".gguf")]
            quant = canonical_quant(stem) or canonical_quant(path.parent.name)
            _, params = parse_parameter_size(stem)
            info = enrich_from_name(
                stem,
                quantization=quant,
                parameter_count=params,
                size_bytes=size,
            )
            models.append(
                ModelInfo(
                    provider=self.id,
                    id=str(path),
                    name=stem,
                    family=info["family"],
                    parameter_size=info["parameter_size"],
                    parameter_count=info["parameter_count"],
                    quantization=info["quantization"],
                    context_window=info["context_window"],
                    size_bytes=size,
                    vision=bool(info["vision"]),
                    tools=True,
                    embeddings=bool(info["embeddings"]),
                    loaded=False,
                    available=bool(self.find_binary()),
                    state="installed" if self.find_binary() else "unavailable",
                    endpoint=self.endpoint,
                    memory_required_bytes=info["memory_required_bytes"],
                    modified_at=_mtime_iso(path),
                    source="disk",
                    metadata={
                        "path": str(path),
                        "quant_bits": quant_bits(info["quantization"]),
                        "derived": info["derived"],
                        "requires_binary": True,
                    },
                )
            )
        return models

    # ------------------------------------------------------------------ #
    # discovery
    # ------------------------------------------------------------------ #
    def health(self) -> HealthReport:
        from ..utils import monotonic

        started = monotonic()
        for path in ("/health", "/v1/models"):
            try:
                result = http_request(f"{self.endpoint}{path}", timeout=2.5, provider=self.id)
                latency = (monotonic() - started) * 1000
                if result.status < 400:
                    return HealthReport(
                        provider=self.id,
                        healthy=True,
                        latency_ms=latency,
                        detail=f"{path} ok",
                        endpoint=self.endpoint,
                    )
            except ProviderUnavailable:
                continue
        return HealthReport(
            provider=self.id,
            healthy=False,
            latency_ms=(monotonic() - started) * 1000,
            detail="llama-server is not reachable",
            endpoint=self.endpoint,
        )

    def server_props(self) -> Dict[str, Any]:
        try:
            payload = http_json(f"{self.endpoint}/props", timeout=4.0, provider=self.id)
            return payload if isinstance(payload, dict) else {}
        except (ProviderUnavailable, ProviderError):
            return {}

    def discover(self, deep: bool = True) -> ProviderStatus:
        status = ProviderStatus(
            provider=self.id,
            display_name=self.display_name,
            endpoint=self.endpoint,
            capabilities=self.capabilities(),
        )
        binary = self.find_binary()
        status.executable = binary
        roots = self.model_roots()
        status.storage_dirs = roots
        disk_models = self.models_from_disk() if deep or binary else []
        if binary:
            status.installed = True
            status.evidence.append(f"llama-server binary: {binary}")
        if roots:
            status.evidence.append(f"model directories: {', '.join(roots[:3])}")
        if disk_models:
            status.evidence.append(f"{len(disk_models)} GGUF file(s) on disk")

        host, port = self.endpoint_host_port
        serving = is_port_open(host, port, timeout=0.3)
        props = self.server_props() if serving else {}
        api_models: List[ModelInfo] = []
        if serving:
            try:
                entries = self.raw_models()
                loaded_model_path = str(props.get("model_path") or "")
                ctx = safe_int(props.get("default_generation_settings", {}).get("n_ctx")) if isinstance(props.get("default_generation_settings"), dict) else None
                for entry in entries:
                    model = self.build_model(entry)
                    if model is None:
                        continue
                    model.state = "loaded"
                    model.loaded = True
                    model.available = True
                    if ctx:
                        model.context_window = ctx
                    if loaded_model_path:
                        model.metadata["model_path"] = loaded_model_path
                    api_models.append(model)
                status.evidence.append("llama-server /v1/models responded")
            except (ProviderUnavailable, ProviderError) as exc:
                status.evidence.append(f"llama-server API error: {exc}")
        status.reachable = serving
        status.running = serving

        merged = _merge_disk_and_api(disk_models, api_models)
        status.models = merged
        if not status.installed and not merged:
            status.error = "llama.cpp is not installed and no GGUF models were found"
        elif status.installed and not merged:
            status.metadata["hint"] = (
                "llama.cpp found but no .gguf model files were discovered in the configured "
                "model directories"
            )
        elif merged and not serving:
            status.metadata["hint"] = "llama-server is not running; LOKI can start it"
        status.health = self.health()
        return self._remember(status)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            can_start_runtime=bool(self.find_binary()),
            can_stop_runtime=True,
            can_load_model=bool(self.find_binary()),
            can_unload_model=True,
            supports_streaming=True,
            supports_tools=True,
            supports_vision=True,
            supports_embeddings=True,
            supports_openai_api=True,
            is_cloud=False,
            notes=[
                "LOKI starts llama-server with an explicit --model path",
                "Only one model can be resident per llama-server process",
            ],
        )

    # ------------------------------------------------------------------ #
    # runtime
    # ------------------------------------------------------------------ #
    def _current_server_model(self) -> Optional[str]:
        props = self.server_props()
        path = props.get("model_path")
        return str(path) if path else None

    def start_runtime(self, timeout: float = 180.0, model_path: Optional[str] = None) -> Dict[str, Any]:
        if self.health().healthy:
            return {
                "provider": self.id,
                "started": False,
                "already_running": True,
                "endpoint": self.endpoint,
                "model": self._current_server_model(),
            }
        binary = self.find_binary()
        if not binary:
            raise CapabilityNotSupported(
                "llama-server is not installed; LOKI cannot start llama.cpp",
                provider=self.id,
                hint="Build llama.cpp or install it with your package manager",
            )
        target = model_path or self._pick_model_path()
        if not target:
            raise CapabilityNotSupported(
                "No .gguf model file was found for llama.cpp",
                provider=self.id,
                searched=self.model_roots(),
            )
        if self.supervisor is None:
            raise ProviderError("No process supervisor available", provider=self.id)
        host, port = self.endpoint_host_port
        selected = next((m for m in self.models_from_disk() if m.id == target), None)
        ctx = selected.context_window if selected and selected.context_window else 8192
        gpu_layers = self._gpu_layers()
        command = [
            binary,
            "--model",
            str(target),
            "--host",
            host,
            "--port",
            str(port),
            "--ctx-size",
            str(ctx),
        ]
        if gpu_layers:
            command.extend(["--n-gpu-layers", str(gpu_layers)])
        process = self.supervisor.spawn(
            name="llamacpp",
            command=command,
            port=port,
            host=host,
            health_url=f"{self.endpoint}/health",
            log_name="llamacpp",
            display_name="llama.cpp server",
        )
        healthy = self.supervisor.wait_healthy("llamacpp", timeout=timeout)
        if not healthy:
            raise ProviderError(
                "llama-server did not become ready",
                provider=self.id,
                pid=process.pid,
                model=str(target),
            )
        return {
            "provider": self.id,
            "started": True,
            "already_running": False,
            "pid": process.pid,
            "endpoint": self.endpoint,
            "model": str(target),
            "command": command,
        }

    def _gpu_layers(self) -> Optional[int]:
        hardware = self.hardware
        if hardware is None:
            return 0
        if hardware.vram_free_bytes and hardware.vram_free_bytes > 2 * 1024**3:
            return 999  # offload everything, llama.cpp clamps internally
        return 0

    def _pick_model_path(self) -> Optional[str]:
        models = self.models_from_disk()
        if not models:
            return None
        preferred = self.config.get("preferred.model")
        for model in models:
            if model.id == preferred:
                return model.id
        models.sort(key=lambda m: (m.size_bytes or 0), reverse=True)
        return models[0].id

    def stop_runtime(self, timeout: float = 25.0) -> Dict[str, Any]:
        if self.supervisor is None or not self.supervisor.get("llamacpp"):
            raise CapabilityNotSupported(
                "LOKI did not start llama-server on this machine, so it will not stop it",
                provider=self.id,
            )
        stopped = self.supervisor.stop("llamacpp", timeout=timeout)
        return {"provider": self.id, "stopped": stopped}

    def runtime_status(self) -> Dict[str, Any]:
        report = self.health()
        managed = bool(self.supervisor and self.supervisor.get("llamacpp"))
        return {
            "provider": self.id,
            "running": report.healthy,
            "endpoint": self.endpoint,
            "managed_by_loki": managed,
            "model": self._current_server_model(),
            "detail": report.detail,
        }

    # ------------------------------------------------------------------ #
    # model lifecycle
    # ------------------------------------------------------------------ #
    def resolve_model_path(self, model_id: str) -> Optional[str]:
        """Map a model id (as reported by discovery) back to its GGUF file."""
        if not model_id:
            return None
        expanded = Path(model_id).expanduser()
        if expanded.is_file():
            return str(expanded.resolve())
        # A bare file name: look through every configured model root.
        for root in self.model_roots():
            candidate = Path(root).expanduser() / model_id
            try:
                if candidate.is_file():
                    return str(candidate.resolve())
            except OSError:  # pragma: no cover - unreadable dir
                continue
        # Last resort: rescan for an id match (handles renamed/relative ids).
        try:
            for found, _size in self.scan_models():
                stem = found.name
                if stem == model_id or stem.split(".")[0] == model_id:
                    return str(found.resolve())
        except OSError:  # pragma: no cover
            pass
        return None

    def load_model(self, model_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        resolved = self.resolve_model_path(model_id)
        path = resolved or (model_id if os.path.isabs(model_id) else str(Path(model_id).expanduser()))
        if not Path(path).is_file():
            raise ModelLoadError(
                "Model file not found", provider=self.id, model=model_id, path=path
            )
        if self.health().healthy and self._current_server_model() == path:
            return {
                "provider": self.id,
                "model": model_id,
                "loaded": True,
                "already_loaded": True,
            }
        if self.health().healthy and not (self.supervisor and self.supervisor.get("llamacpp")):
            raise CapabilityNotSupported(
                "A llama-server instance that LOKI did not start is already running with a "
                "different model. Stop it or point LOKI at a different port.",
                provider=self.id,
                requested=path,
                running=self._current_server_model(),
            )
        if self.supervisor and self.supervisor.get("llamacpp"):
            self.supervisor.stop("llamacpp", timeout=15)
        result = self.start_runtime(
            timeout=float(timeout or self.config.get("resources.load_timeout_seconds", 240)),
            model_path=path,
        )
        result["loaded"] = True
        return result

    def unload_model(self, model_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        if not (self.supervisor and self.supervisor.get("llamacpp")):
            raise CapabilityNotSupported(
                "Model unloading requires a llama-server started by LOKI",
                provider=self.id,
                model=model_id,
            )
        stopped = self.supervisor.stop("llamacpp", timeout=float(timeout or 25))
        return {"provider": self.id, "model": model_id, "unloaded": bool(stopped)}

    def generate(self, *args: Any, **kwargs: Any) -> GenerationResult:
        return super().generate(*args, **kwargs)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _merge_disk_and_api(disk: List[ModelInfo], api: List[ModelInfo]) -> List[ModelInfo]:
    if not api:
        disk.sort(key=lambda m: (m.size_bytes or 0), reverse=True)
        return disk
    by_name = {Path(m.id).name: m for m in disk}
    by_stem = {Path(m.id).stem: m for m in disk}
    combined: List[ModelInfo] = []
    seen_ids = set()
    for served in api:
        served_name = Path(served.id).name
        match = by_name.get(served_name) or by_stem.get(Path(served.id).stem)
        if match:
            match.loaded = True
            match.state = "loaded"
            match.available = True
            if not match.context_window and served.context_window:
                match.context_window = served.context_window
            match.metadata["served_as"] = served.id
            combined.append(match)
            seen_ids.add(match.id)
        else:
            combined.append(served)
            seen_ids.add(served.id)
    for model in disk:
        if model.id not in seen_ids:
            combined.append(model)
    combined.sort(key=lambda m: (not m.loaded, -(m.size_bytes or 0)))
    return combined


def _mtime_iso(path: Path) -> Optional[str]:
    try:
        import datetime

        return datetime.datetime.fromtimestamp(
            path.stat().st_mtime, tz=datetime.timezone.utc
        ).isoformat(timespec="seconds")
    except OSError:
        return None


__all__ = ["LlamaCppAdapter", "build_dirs", "default_model_dirs"]
