"""Background service manager: periodic maintenance and health monitoring."""

from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ..logging_setup import get_logger
from ..utils import monotonic, utc_now_iso

log = get_logger("services.background")


@dataclass
class BackgroundJob:
    name: str
    func: Callable[[], Any]
    interval: float
    run_immediately: bool = False
    enabled: bool = True
    last_run: Optional[str] = None
    last_duration_ms: Optional[float] = None
    last_error: Optional[str] = None
    runs: int = 0
    failures: int = 0
    _next_due: float = field(default=0.0)

    def schedule(self, now: Optional[float] = None) -> None:
        now = monotonic() if now is None else now
        self._next_due = now if self.run_immediately and self.runs == 0 else now + self.interval

    def due(self, now: Optional[float] = None) -> bool:
        now = monotonic() if now is None else now
        return self.enabled and now >= self._next_due

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "interval": self.interval,
            "enabled": self.enabled,
            "runs": self.runs,
            "failures": self.failures,
            "last_run": self.last_run,
            "last_duration_ms": round(self.last_duration_ms, 2)
            if self.last_duration_ms is not None
            else None,
            "last_error": self.last_error,
            "next_due_in": round(max(0.0, self._next_due - monotonic()), 2),
        }


class BackgroundServiceManager:
    """Runs registered jobs on a single scheduler thread.

    Jobs are isolated: an exception in one job is recorded and never terminates
    the scheduler or the application.
    """

    def __init__(self, event_bus: Any = None, tick: float = 1.0) -> None:
        self.event_bus = event_bus
        self.tick = max(0.2, float(tick))
        self._jobs: Dict[str, BackgroundJob] = {}
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._started_at: Optional[str] = None
        self._running = False

    # ------------------------------------------------------------------ #
    def register(
        self,
        name: str,
        func: Callable[[], Any],
        interval: float,
        run_immediately: bool = False,
        enabled: bool = True,
    ) -> BackgroundJob:
        job = BackgroundJob(
            name=name,
            func=func,
            interval=max(1.0, float(interval)),
            run_immediately=run_immediately,
            enabled=enabled,
        )
        job.schedule()
        with self._lock:
            self._jobs[name] = job
        return job

    def unregister(self, name: str) -> None:
        with self._lock:
            self._jobs.pop(name, None)

    def jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [job.to_dict() for job in self._jobs.values()]

    # ------------------------------------------------------------------ #
    def start(self) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._stop.clear()
            self._started_at = utc_now_iso()
            self._thread = threading.Thread(target=self._loop, name="loki-background", daemon=True)
            self._thread.start()
        log.info("Background service manager started with %d job(s)", len(self._jobs))
        return True

    def stop(self, timeout: float = 5.0) -> bool:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        with self._lock:
            self._running = False
            self._thread = None
        log.info("Background service manager stopped")
        return True

    # ------------------------------------------------------------------ #
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_due()
            except Exception:  # pragma: no cover - the loop must survive anything
                log.exception("Background scheduler error")
            self._stop.wait(self.tick)

    def run_due(self) -> List[str]:
        ran: List[str] = []
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if not job.due():
                continue
            self._execute(job)
            ran.append(job.name)
        return ran

    def run_once(self, name: str) -> Dict[str, Any]:
        with self._lock:
            job = self._jobs.get(name)
        if job is None:
            return {"ok": False, "error": f"Unknown job: {name}"}
        self._execute(job)
        return {"ok": job.last_error is None, "job": job.to_dict()}

    def _execute(self, job: BackgroundJob) -> None:
        started = monotonic()
        try:
            job.func()
            job.last_error = None
        except Exception as exc:  # noqa: BLE001 - isolation is the whole point
            job.failures += 1
            job.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("Background job %s failed: %s", job.name, job.last_error)
            log.debug("%s", traceback.format_exc())
            if self.event_bus is not None and job.failures <= 3:
                try:
                    self.event_bus.publish(
                        "background.job_failed",
                        {"job": job.name, "error": job.last_error},
                    )
                except Exception:  # pragma: no cover
                    pass
        finally:
            job.runs += 1
            job.last_run = utc_now_iso()
            job.last_duration_ms = (monotonic() - started) * 1000
            job.schedule()

    # ------------------------------------------------------------------ #
    def status(self) -> Dict[str, Any]:
        with self._lock:
            jobs = [job.to_dict() for job in self._jobs.values()]
            running = self._running
        return {
            "running": running,
            "started_at": self._started_at,
            "jobs": jobs,
            "job_count": len(jobs),
            "failures": sum(job["failures"] for job in jobs),
        }


__all__ = ["BackgroundServiceManager", "BackgroundJob"]
