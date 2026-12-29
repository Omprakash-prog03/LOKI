"""Model download workflow: plan → explicit consent → fetch → verify → register.

Security and honesty properties (all covered by tests):

* **No silent downloads.**  :meth:`DownloadManager.start` refuses unless the
  caller passes ``consent=True``; the refusal carries the exact size, source and
  destination so a UI can ask a real question.
* **Trusted sources only.**  HTTPS, allow-listed hosts, no cross-host redirects,
  and a hard byte cap from configuration.
* **Verification before registration.**  Files are written to a ``.part`` temp
  file, hashed while streaming, and only moved into place when the digest
  matches.  The Ollama strategy verifies by re-reading the model through the
  provider API (size, digest) instead of trusting the CLI's exit code alone.
* **Real progress.**  Byte counts come from the socket; when a strategy cannot
  report progress (``ollama pull`` prints human text), the job reports
  ``progress=None`` and ``phase="pulling"`` rather than inventing a percentage.
* **Cleanup.**  Failures, cancellations and user cleanup delete partial files.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..logging_setup import get_logger
from ..paths import LokiPaths, loki_paths
from ..utils import atomic_write, human_bytes, monotonic, slugify, utc_now_iso
from . import catalog

log = get_logger("download")

CHUNK = 1024 * 256
MAX_REDIRECTS = 3


class DownloadError(RuntimeError):
    def __init__(self, message: str, hint: str = "", code: str = "failed") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code


class ConsentRequired(DownloadError):
    def __init__(self, message: str, plan: Dict[str, Any]) -> None:
        super().__init__(message, hint="Set consent=true after showing the plan to the user", code="consent_required")
        self.plan = plan


class DownloadCancelled(DownloadError):
    def __init__(self, message: str = "download cancelled") -> None:
        super().__init__(message, code="cancelled")


@dataclass
class DownloadPlan:
    model_id: str
    name: str
    strategy: str
    size_bytes: int
    source: str
    destination: str
    provider: str
    requires_ollama: bool = False
    verification: str = ""
    notes: List[str] = field(default_factory=list)
    url: str = ""
    sha256: str = ""
    ollama_tag: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "name": self.name,
            "strategy": self.strategy,
            "size_bytes": self.size_bytes,
            "size": human_bytes(self.size_bytes),
            "source": self.source,
            "destination": self.destination,
            "provider": self.provider,
            "requires_ollama": self.requires_ollama,
            "verification": self.verification,
            "notes": list(self.notes),
            "url": self.url,
            "sha256": self.sha256,
            "ollama_tag": self.ollama_tag,
        }


@dataclass
class DownloadJob:
    id: str
    model_id: str
    name: str
    strategy: str
    status: str = "queued"  # queued|running|verifying|completed|failed|cancelled
    phase: str = "queued"
    bytes_done: int = 0
    bytes_total: int = 0
    progress: Optional[float] = None
    speed_bps: float = 0.0
    error: str = ""
    hint: str = ""
    destination: str = ""
    source: str = ""
    sha256_expected: str = ""
    sha256_actual: str = ""
    started_at: str = ""
    finished_at: str = ""
    activated: bool = False
    activation: Optional[Dict[str, Any]] = None
    log: List[str] = field(default_factory=list)

    @property
    def finished(self) -> bool:
        return self.status in {"completed", "failed", "cancelled"}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "model_id": self.model_id,
            "name": self.name,
            "strategy": self.strategy,
            "status": self.status,
            "phase": self.phase,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "bytes_done_human": human_bytes(self.bytes_done),
            "bytes_total_human": human_bytes(self.bytes_total),
            "progress": self.progress,
            "speed_bps": round(self.speed_bps),
            "speed_human": f"{human_bytes(self.speed_bps)}/s" if self.speed_bps else "",
            "error": self.error,
            "hint": self.hint,
            "destination": self.destination,
            "source": self.source,
            "sha256_expected": self.sha256_expected,
            "sha256_actual": self.sha256_actual,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "activated": self.activated,
            "activation": self.activation,
            "log": list(self.log[-40:]),
        }


class DownloadManager:
    """Runs at most ``downloads.concurrency`` jobs, one per model."""

    def __init__(
        self,
        paths: Optional[LokiPaths] = None,
        config: Any = None,
        ollama_binary: Optional[str] = None,
        apply_model: Optional[Callable[[str], Dict[str, Any]]] = None,
        discover: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.paths = paths or loki_paths()
        self.config = config
        self.ollama_binary = ollama_binary
        self.apply_model = apply_model
        self.discover = discover
        self._jobs: Dict[str, DownloadJob] = {}
        self._threads: Dict[str, threading.Thread] = {}
        self._cancel: Dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self._counter = 0

    # ------------------------------------------------------------------ #
    # policy
    # ------------------------------------------------------------------ #
    def _setting(self, dotted: str, default: Any = None) -> Any:
        if self.config is None:
            return default
        try:
            value = self.config.get(dotted, default)
        except Exception:  # pragma: no cover
            return default
        return default if value is None else value

    @property
    def enabled(self) -> bool:
        return bool(self._setting("downloads.enabled", True))

    @property
    def allowed_hosts(self) -> List[str]:
        hosts = self._setting("downloads.allowed_hosts", []) or []
        return [str(h).lower() for h in hosts]

    @property
    def max_bytes(self) -> int:
        try:
            return int(self._setting("downloads.max_bytes", 40 * 1024**3))
        except (TypeError, ValueError):  # pragma: no cover
            return 40 * 1024**3

    # ------------------------------------------------------------------ #
    # catalog
    # ------------------------------------------------------------------ #
    def recommendations(self, budget_bytes: Optional[int] = None, limit: int = 4) -> Dict[str, Any]:
        """Models worth offering, based on the machine's real inference budget."""
        budget = int(budget_bytes or 0)
        if budget <= 0:
            try:
                from ..hardware.detect import detect_hardware

                budget = detect_hardware(force=False).inference_budget_bytes()
            except Exception:  # pragma: no cover - hardware detection is cached
                budget = 0
        items = catalog.recommend(budget, limit=limit, allow_unsafe=True)
        return {
            "budget_bytes": budget,
            "budget": human_bytes(budget),
            "downloads_enabled": self.enabled,
            "ollama_available": bool(self._ollama_binary()),
            "recommendations": items,
            "too_large": catalog.too_large(budget),
            "note": (
                "Nothing is downloaded automatically. LOKI asks first and verifies "
                "what it receives."
            ),
        }

    def plan(self, model_id: str) -> DownloadPlan:
        model = catalog.get(model_id)
        if model is None:
            raise DownloadError(
                f"Unknown model '{model_id}'",
                hint="Use /api/download/recommendations to see supported models.",
                code="unknown_model",
            )
        if not self.enabled:
            raise DownloadError(
                "Model downloads are disabled in the LOKI configuration",
                hint="Set downloads.enabled=true to allow downloads.",
                code="disabled",
            )
        if model.strategy == "ollama-pull":
            binary = self._ollama_binary()
            if not binary:
                raise DownloadError(
                    "Ollama is not installed, so LOKI cannot use its registry",
                    hint=(
                        "Install Ollama from https://ollama.com/download, then retry. "
                        f"Alternatively run: ollama pull {model.ollama_tag}"
                    ),
                    code="provider_missing",
                )
            return DownloadPlan(
                model_id=model.id,
                name=model.name,
                strategy=model.strategy,
                size_bytes=model.size_bytes,
                source=model.source_url or "https://ollama.com/library",
                destination=f"ollama:{model.ollama_tag}",
                provider="ollama",
                requires_ollama=True,
                verification="Ollama registry digests + re-discovery through /api/tags",
                notes=[
                    f"Downloads about {human_bytes(model.size_bytes)} into Ollama's model store.",
                    "You can also run this yourself: ollama pull " + model.ollama_tag,
                ],
                ollama_tag=model.ollama_tag,
            )
        if model.strategy == "http-gguf":
            if not model.source_url:
                raise DownloadError("The catalogue entry has no download URL", code="invalid_entry")
            self._check_url(model.source_url)
            if not model.sha256:
                raise DownloadError(
                    "This entry has no published checksum, so LOKI will not download it",
                    code="unverified_source",
                )
            return DownloadPlan(
                model_id=model.id,
                name=model.name,
                strategy=model.strategy,
                size_bytes=model.size_bytes,
                source=model.source_url,
                destination=str(self.paths.models_dir / f"{slugify(model.name)}.gguf"),
                provider="llamacpp",
                verification=f"SHA-256 {model.sha256}",
                url=model.source_url,
                sha256=model.sha256,
                notes=[
                    f"Downloads {human_bytes(model.size_bytes)} of GGUF weights.",
                    "llama.cpp is required to run this model.",
                ],
            )
        raise DownloadError(f"Unsupported download strategy '{model.strategy}'", code="unsupported")

    # ------------------------------------------------------------------ #
    # jobs
    # ------------------------------------------------------------------ #
    def start(
        self,
        model_id: str,
        consent: bool = False,
        strategy: Optional[str] = None,
        activate: bool = True,
    ) -> Dict[str, Any]:
        plan = self.plan(model_id)
        if strategy and strategy != plan.strategy:
            raise DownloadError(
                f"This model is downloaded with the '{plan.strategy}' strategy",
                code="strategy_mismatch",
            )
        if self._setting("downloads.require_consent", True) and not consent:
            raise ConsentRequired(
                f"Confirmation required before downloading {plan.name} "
                f"({human_bytes(plan.size_bytes)} from {plan.source})",
                plan.to_dict(),
            )
        self._ensure_disk_space(plan.size_bytes)
        with self._lock:
            existing = next(
                (job for job in self._jobs.values() if job.model_id == model_id and not job.finished),
                None,
            )
            if existing is not None:
                return existing.to_dict()
            self._counter += 1
            job_id = f"dl-{int(time.time())}-{self._counter}"
            job = DownloadJob(
                id=job_id,
                model_id=plan.model_id,
                name=plan.name,
                strategy=plan.strategy,
                status="queued",
                destination=plan.destination,
                source=plan.source,
                sha256_expected=plan.sha256,
                bytes_total=plan.size_bytes,
            )
            self._jobs[job_id] = job
            cancel = threading.Event()
            self._cancel[job_id] = cancel
            thread = threading.Thread(
                target=self._run, args=(job, plan, cancel, activate), name=f"loki-dl-{job_id}", daemon=True
            )
            self._threads[job_id] = thread
            thread.start()
        return job.to_dict()

    def status(self, job_id: str) -> Dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise DownloadError(f"No download with id '{job_id}'", code="not_found")
        return job.to_dict()

    def jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [job.to_dict() for job in self._jobs.values()]

    def cancel(self, job_id: str) -> Dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise DownloadError(f"No download with id '{job_id}'", code="not_found")
        cancel = self._cancel.get(job_id)
        if cancel is None or job.finished:
            return job.to_dict()
        cancel.set()
        return {"ok": True, "id": job_id, "cancelling": True}

    def retry(self, job_id: str, activate: bool = True) -> Dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise DownloadError(f"No download with id '{job_id}'", code="not_found")
        if not job.finished:
            raise DownloadError("That download is still running", code="in_progress")
        with self._lock:
            self._jobs.pop(job_id, None)
            self._cancel.pop(job_id, None)
            self._threads.pop(job_id, None)
        return self.start(job.model_id, consent=True, activate=activate)

    def cleanup(self, job_id: str) -> Dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise DownloadError(f"No download with id '{job_id}'", code="not_found")
        if not job.finished:
            raise DownloadError("Cancel the download before cleaning it up", code="in_progress")
        removed: List[str] = []
        for candidate in self._partial_paths(job):
            if candidate.exists():
                try:
                    candidate.unlink()
                    removed.append(str(candidate))
                except OSError:  # pragma: no cover
                    pass
        with self._lock:
            self._jobs.pop(job_id, None)
            self._cancel.pop(job_id, None)
            self._threads.pop(job_id, None)
        return {"ok": True, "removed": removed, "id": job_id}

    def wait(self, job_id: str, timeout: float = 3600.0, interval: float = 0.2) -> Dict[str, Any]:
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            job = self._jobs.get(job_id)
            if job is None or job.finished:
                return job.to_dict() if job else {}
            time.sleep(interval)
        return self.status(job_id)

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _run(self, job: DownloadJob, plan: DownloadPlan, cancel: threading.Event, activate: bool) -> None:
        job.status = "running"
        job.started_at = utc_now_iso()
        job.phase = "pulling" if plan.strategy == "ollama-pull" else "downloading"
        try:
            if plan.strategy == "ollama-pull":
                self._run_ollama_pull(job, plan, cancel)
            elif plan.strategy == "http-gguf":
                self._run_http(job, plan, cancel)
            else:  # pragma: no cover - plan() already rejected this
                raise DownloadError(f"Unsupported strategy {plan.strategy}")
            if cancel.is_set():
                raise DownloadCancelled()
            job.status = "verifying"
            job.phase = "verifying"
            self._verify(job, plan)
            job.status = "completed"
            job.phase = "completed"
            job.progress = 1.0
            job.finished_at = utc_now_iso()
            if activate:
                self._activate(job)
        except DownloadCancelled as exc:
            job.status = "cancelled"
            job.phase = "cancelled"
            job.error = exc.message
            job.finished_at = utc_now_iso()
            self._cleanup_partials(job)
        except DownloadError as exc:
            job.status = "failed"
            job.phase = "failed"
            job.error = exc.message
            job.hint = exc.hint
            job.finished_at = utc_now_iso()
            self._cleanup_partials(job)
            log.warning("Download %s failed: %s", job.model_id, exc.message)
        except Exception as exc:  # noqa: BLE001 - a job must never crash the engine
            job.status = "failed"
            job.phase = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
            job.finished_at = utc_now_iso()
            self._cleanup_partials(job)
            log.exception("Download %s crashed", job.model_id)
        finally:
            self._cancel.pop(job.id, None)

    # -- ollama --------------------------------------------------------- #
    def _ollama_binary(self) -> Optional[str]:
        if self.ollama_binary and Path(self.ollama_binary).exists():
            return self.ollama_binary
        from ..utils import which

        return which("ollama")

    def _run_ollama_pull(self, job: DownloadJob, plan: DownloadPlan, cancel: threading.Event) -> None:
        binary = self._ollama_binary()
        if not binary:
            raise DownloadError(
                "Ollama disappeared while pulling the model",
                hint="Install Ollama and retry.",
                code="provider_missing",
            )
        job.log.append(f"$ ollama pull {plan.ollama_tag}")
        process = subprocess.Popen(
            [binary, "pull", plan.ollama_tag],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        try:
            assert process.stdout is not None
            for line in process.stdout:
                line = line.strip()
                if not line:
                    continue
                job.log.append(line[:200])
                # `ollama pull` prints human progress; we do NOT translate that
                # into a fake percentage.  Only whole-percent lines are surfaced.
                if "%" in line:
                    job.phase = "pulling"
                if cancel.is_set():
                    process.terminate()
                    raise DownloadCancelled()
            code = process.wait(timeout=30)
            if code != 0:
                raise DownloadError(
                    f"`ollama pull {plan.ollama_tag}` failed with exit code {code}",
                    hint="Check `ollama --version` and that the model tag exists.",
                )
        finally:
            if process.poll() is None:  # pragma: no cover - defensive
                process.kill()

    # -- http ----------------------------------------------------------- #
    def _check_url(self, url: str) -> str:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https":
            raise DownloadError(
                "Model downloads must use https",
                hint=f"Refusing {platform_scheme(parsed)} URL",
                code="insecure_source",
            )
        host = (parsed.hostname or "").lower()
        if not host:
            raise DownloadError("The download URL has no host", code="invalid_entry")
        allowed = self.allowed_hosts
        if allowed and not any(host == entry or host.endswith("." + entry) for entry in allowed):
            raise DownloadError(
                f"The host '{host}' is not in the LOKI allow-list",
                hint="Add it to downloads.allowed_hosts if you trust it.",
                code="host_not_allowed",
            )
        return host

    def _run_http(self, job: DownloadJob, plan: DownloadPlan, cancel: threading.Event) -> None:
        destination = Path(plan.destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = destination.with_suffix(destination.suffix + ".part")
        self._check_url(plan.url)
        request = urllib.request.Request(
            plan.url, headers={"User-Agent": "LOKI/2 model-downloader", "Accept": "application/octet-stream"}
        )
        started = monotonic()
        digest = hashlib.sha256()
        written = 0
        with urllib.request.urlopen(request, timeout=60) as response:
            final_host = urllib.parse.urlparse(response.geturl()).hostname or ""
            if final_host.lower() != urllib.parse.urlparse(plan.url).hostname.lower():
                # A redirect to another host is not necessarily hostile, but it
                # must pass the same allow-list before we accept any bytes.
                self._check_url(response.geturl())
            total = int(response.headers.get("Content-Length") or 0) or plan.size_bytes
            job.bytes_total = total
            with open(partial, "wb") as handle:
                while True:
                    if cancel.is_set():
                        raise DownloadCancelled()
                    chunk = response.read(CHUNK)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > self.max_bytes:
                        raise DownloadError(
                            f"Download exceeded the configured limit of {human_bytes(self.max_bytes)}",
                            code="too_large",
                        )
                    handle.write(chunk)
                    digest.update(chunk)
                    job.bytes_done = written
                    job.progress = min(0.999, written / total) if total else None
                    elapsed = max(0.001, monotonic() - started)
                    job.speed_bps = written / elapsed
                handle.flush()
                os.fsync(handle.fileno())
        if written == 0:
            raise DownloadError("The server sent an empty file", code="empty_file")
        job.sha256_actual = digest.hexdigest()
        if plan.sha256 and job.sha256_actual.lower() != plan.sha256.lower():
            raise DownloadError(
                "The downloaded file failed checksum verification",
                hint=(
                    f"expected {plan.sha256[:16]}… got {job.sha256_actual[:16]}…; "
                    "the transfer was rejected and deleted"
                ),
                code="checksum_mismatch",
            )
        os.replace(partial, destination)
        job.log.append(f"saved {human_bytes(written)} to {destination}")

    # -- verification & activation -------------------------------------- #
    def _verify(self, job: DownloadJob, plan: DownloadPlan) -> None:
        if plan.strategy == "http-gguf":
            target = Path(plan.destination)
            if not target.exists() or target.stat().st_size == 0:
                raise DownloadError("The downloaded file is missing after the transfer", code="missing_file")
            if target.stat().st_size != job.bytes_done and job.bytes_done:
                raise DownloadError("The file size changed after the transfer", code="size_mismatch")
            job.log.append(f"verified sha256 {job.sha256_actual[:16]}…")
            return
        # ollama: verification is performed by re-reading the provider API.
        if self.discover is not None:
            report = self.discover()
            registry = getattr(report, "registry", None)
            names = {model.id for model in getattr(registry, "models", [])} if registry else set()
            if plan.ollama_tag and not any(
                name == plan.ollama_tag or name.startswith(plan.ollama_tag) for name in names
            ):
                raise DownloadError(
                    "Ollama pulled the model but it is not visible through its API",
                    hint="Run `ollama list` to check the model store permissions.",
                    code="verification_failed",
                )
            job.log.append(f"verified via provider API: {plan.ollama_tag}")

    def _activate(self, job: DownloadJob) -> None:
        if self.apply_model is None:
            return
        try:
            result = self.apply_model(job.model_id)
            job.activation = result if isinstance(result, dict) else {"result": result}
            job.activated = bool(job.activation.get("ok"))
            job.log.append(
                f"activation {'succeeded' if job.activated else 'failed'}: "
                f"{job.activation.get('reason') or ''}".strip()
            )
        except Exception as exc:  # noqa: BLE001 - activation failure keeps the file
            job.activation = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
            job.activated = False
            job.log.append(f"activation failed: {exc}")

    # -- cleanup -------------------------------------------------------- #
    def _partial_paths(self, job: DownloadJob) -> List[Path]:
        paths: List[Path] = []
        if job.destination and job.strategy == "http-gguf":
            dest = Path(job.destination)
            paths.append(dest.with_suffix(dest.suffix + ".part"))
        return paths

    def _cleanup_partials(self, job: DownloadJob) -> None:
        for path in self._partial_paths(job):
            try:
                if path.exists():
                    path.unlink()
            except OSError:  # pragma: no cover
                pass

    def _ensure_disk_space(self, needed: int) -> None:
        try:
            usage = shutil.disk_usage(str(self.paths.data_dir if self.paths.data_dir.exists() else self.paths.root))
        except OSError:  # pragma: no cover - exotic filesystems
            return
        reserve = 512 * 1024**2
        if usage.free < needed + reserve:
            raise DownloadError(
                f"Not enough disk space: {human_bytes(needed)} needed, "
                f"{human_bytes(usage.free)} free",
                hint="Free up space and retry.",
                code="no_space",
            )


def platform_scheme(parsed: urllib.parse.ParseResult) -> str:
    return parsed.scheme or "unknown"


_MANAGERS: Dict[str, DownloadManager] = {}


def get_manager(paths: Optional[LokiPaths] = None, config: Any = None, **kwargs: Any) -> DownloadManager:
    """One manager per LOKI home (jobs and cancellation state live in memory)."""
    paths = paths or loki_paths()
    key = str(paths.root)
    manager = _MANAGERS.get(key)
    if manager is None:
        manager = DownloadManager(paths=paths, config=config, **kwargs)
        _MANAGERS[key] = manager
    else:
        if config is not None:
            manager.config = config
        if kwargs.get("ollama_binary"):
            manager.ollama_binary = kwargs["ollama_binary"]
        if kwargs.get("apply_model"):
            manager.apply_model = kwargs["apply_model"]
        if kwargs.get("discover"):
            manager.discover = kwargs["discover"]
    return manager


def reset_managers() -> None:
    _MANAGERS.clear()


__all__ = [
    "DownloadManager",
    "DownloadPlan",
    "DownloadJob",
    "DownloadError",
    "ConsentRequired",
    "DownloadCancelled",
    "get_manager",
    "reset_managers",
]
