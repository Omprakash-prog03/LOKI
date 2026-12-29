"""Runtime process supervisor.

Responsibilities: start compatible inference services, remember their pid and
endpoint, watch their health, restart failures a bounded number of times, refuse
to create duplicate instances, and shut down only what LOKI owns.

Process records are persisted so a crash of LOKI itself does not leave orphaned
children behind: on the next start LOKI reconciles the records, verifies the pid
still belongs to the expected command line, and adopts or cleans up.
"""

from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..logging_setup import get_logger
from ..paths import LokiPaths
from ..utils import (
    atomic_write,
    http_request,
    monotonic,
    read_json_file,
    utc_now_iso,
    wait_for_http,
)
from .os_adapters import ProcessLauncher

log = get_logger("runtime.supervisor")

MAX_RESTARTS = 3
RESTART_BACKOFF = (2.0, 5.0, 15.0)


@dataclass
class SupervisedProcess:
    name: str
    pid: int
    command: List[str]
    log_path: str
    started_at: str
    display_name: str = ""
    port: Optional[int] = None
    host: Optional[str] = None
    health_url: Optional[str] = None
    group_id: Optional[int] = None
    restarts: int = 0
    status: str = "running"
    managed: bool = True
    token: str = ""
    last_check: Optional[str] = None
    healthy: Optional[bool] = None
    last_error: Optional[str] = None

    @property
    def endpoint(self) -> Optional[str]:
        if self.host and self.port:
            return f"http://{self.host}:{self.port}"
        return None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ProcessSupervisor:
    """Owns every inference runtime process that LOKI starts."""

    def __init__(
        self,
        paths: LokiPaths,
        launcher: Optional[ProcessLauncher] = None,
        max_restarts: int = MAX_RESTARTS,
    ) -> None:
        self.paths = paths
        self.launcher = launcher or ProcessLauncher(paths.runtime_log_dir)
        self.max_restarts = max_restarts
        self._processes: Dict[str, SupervisedProcess] = {}
        self._lock = threading.RLock()
        self._stopping = threading.Event()
        self._reconcile()
        self._load_records()

    # ------------------------------------------------------------------ #
    # persistence / reconciliation
    # ------------------------------------------------------------------ #
    def _load_records(self) -> None:
        payload = read_json_file(self.paths.supervisor_file, default={}) or {}
        records = payload.get("processes", []) if isinstance(payload, dict) else []
        for raw in records:
            if not isinstance(raw, dict):
                continue
            try:
                record = SupervisedProcess(**{k: raw.get(k) for k in SupervisedProcess.__annotations__})
            except TypeError:  # pragma: no cover - forward compatibility
                continue
            token = record.token or (record.command[0] if record.command else "")
            if self.launcher.is_alive(record.pid) and self._identity_matches(record, token):
                record.status = "running"
                record.healthy = self._probe(record)
                self._processes[record.name] = record
                log.info("Adopted surviving supervised process %s (pid=%s)", record.name, record.pid)
            else:
                log.debug("Dropping stale supervisor record %s (pid=%s)", record.name, record.pid)
        self._persist()

    def _identity_matches(self, record: SupervisedProcess, token: str) -> bool:
        from ..discovery.processes import owns_process

        if not token:
            return True
        try:
            return owns_process(record.pid, token)
        except Exception:  # pragma: no cover - inspection failure
            return False

    def _persist(self) -> None:
        with self._lock:
            payload = {
                "updated_at": utc_now_iso(),
                "processes": [record.to_dict() for record in self._processes.values()],
            }
        try:
            atomic_write(
                self.paths.supervisor_file,
                __import__("json").dumps(payload, indent=2),
                mode=0o600,
            )
        except OSError as exc:  # pragma: no cover
            log.warning("Could not persist supervisor state: %s", exc)

    def _reconcile(self) -> None:
        """Clean up records whose process is gone at import time."""
        self._processes.clear()

    # ------------------------------------------------------------------ #
    # queries
    # ------------------------------------------------------------------ #
    def get(self, name: str) -> Optional[SupervisedProcess]:
        with self._lock:
            record = self._processes.get(name)
        if record is None:
            return None
        if not self.launcher.is_alive(record.pid):
            return None
        return record

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            records = list(self._processes.values())
        result = []
        for record in records:
            alive = self.launcher.is_alive(record.pid)
            entry = record.to_dict()
            entry["alive"] = alive
            entry["endpoint"] = record.endpoint
            result.append(entry)
        return result

    def is_healthy(self, name: str) -> bool:
        record = self.get(name)
        if record is None:
            return False
        return self._probe(record)

    def _probe(self, record: SupervisedProcess) -> bool:
        if not self.launcher.is_alive(record.pid):
            record.healthy = False
            record.status = "exited"
            return False
        if not record.health_url:
            record.healthy = True
            return True
        try:
            result = http_request(record.health_url, timeout=3.0)
            healthy = result.status < 500
        except Exception:  # pragma: no cover - network errors are "unhealthy"
            healthy = False
        record.healthy = healthy
        record.last_check = utc_now_iso()
        if healthy:
            record.status = "running"
        return healthy

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def spawn(
        self,
        name: str,
        command: List[str],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = None,
        port: Optional[int] = None,
        host: Optional[str] = None,
        health_url: Optional[str] = None,
        log_name: Optional[str] = None,
        display_name: Optional[str] = None,
    ) -> SupervisedProcess:
        """Start a service, or return the already running instance."""
        with self._lock:
            existing = self._processes.get(name)
            if existing is not None:
                if self.launcher.is_alive(existing.pid) and self._identity_matches(
                    existing, existing.token or existing.command[0]
                ):
                    if health_url is None or self._probe(existing):
                        log.info("Reusing supervised process %s (pid=%s)", name, existing.pid)
                        return existing
                    log.warning("Supervised process %s is alive but unhealthy; restarting", name)
                    self._terminate_record(existing)
                self._processes.pop(name, None)

            # Never duplicate a runtime that is already reachable on the port.
            if health_url and wait_for_http(health_url, timeout=0.4, interval=0.0):
                raise RuntimeError(
                    f"A service is already listening at {health_url} but LOKI does not own it. "
                    "Use the existing service instead of starting a duplicate."
                )

            launched = self.launcher.spawn(
                name=name, command=command, env=env, cwd=cwd, log_name=log_name or name
            )
            record = SupervisedProcess(
                name=name,
                pid=launched.pid,
                command=list(command),
                log_path=str(launched.log_path),
                started_at=utc_now_iso(),
                display_name=display_name or name,
                port=port,
                host=host,
                health_url=health_url,
                group_id=launched.group_id,
                status="starting",
                token=Path(str(command[0])).name,
            )
            self._processes[name] = record
            self._persist()
            return record

    def wait_healthy(self, name: str, timeout: float = 60.0) -> bool:
        record = self.get(name)
        if record is None:
            return False
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if not self.launcher.is_alive(record.pid):
                record.status = "exited"
                record.last_error = self.tail_log(record.name, lines=6)
                self._persist()
                return False
            if record.health_url:
                try:
                    result = http_request(record.health_url, timeout=2.5)
                    if result.status < 500:
                        record.healthy = True
                        record.status = "running"
                        self._persist()
                        return True
                except Exception:
                    pass
            else:
                record.healthy = True
                record.status = "running"
                return True
            time.sleep(0.35)
        record.status = "timeout"
        record.last_error = "service did not become healthy in time"
        self._persist()
        return False

    def stop(self, name: str, timeout: float = 20.0) -> bool:
        with self._lock:
            record = self._processes.get(name)
            if record is None:
                return True
            self._processes.pop(name, None)
        return self._terminate_record(record, timeout=timeout)

    def _terminate_record(self, record: SupervisedProcess, timeout: float = 20.0) -> bool:
        if not self._identity_matches(record, record.token or record.command[0]):
            log.warning(
                "Refusing to terminate %s (pid=%s): the pid no longer belongs to LOKI's process",
                record.name,
                record.pid,
            )
            return False
        ok = self.launcher.terminate(record.pid, timeout=timeout, group_id=record.group_id)
        log.info("Stopped %s (pid=%s): %s", record.name, record.pid, "ok" if ok else "failed")
        record.status = "stopped" if ok else "stop_failed"
        return ok

    def shutdown(self) -> Dict[str, Any]:
        """Stop every supervised service (bounded, graceful)."""
        self._stopping.set()
        stopped: List[str] = []
        failed: List[str] = []
        with self._lock:
            records = list(self._processes.values())
        for record in records:
            try:
                if self._terminate_record(record, timeout=15):
                    stopped.append(record.name)
                else:
                    failed.append(record.name)
            except Exception as exc:  # pragma: no cover - shutdown must continue
                log.warning("Error stopping %s: %s", record.name, exc)
                failed.append(record.name)
        with self._lock:
            self._processes.clear()
        self._persist()
        return {"stopped": stopped, "failed": failed}

    # ------------------------------------------------------------------ #
    # monitoring
    # ------------------------------------------------------------------ #
    def monitor(self, restart: bool = True) -> List[Dict[str, Any]]:
        """Probe every supervised service; restart failures with backoff."""
        events: List[Dict[str, Any]] = []
        with self._lock:
            records = list(self._processes.values())
        for record in records:
            alive = self.launcher.is_alive(record.pid)
            healthy = self._probe(record) if alive else False
            if alive and healthy:
                continue
            event = {
                "name": record.name,
                "pid": record.pid,
                "alive": alive,
                "healthy": healthy,
                "at": utc_now_iso(),
            }
            if self._stopping.is_set() or not restart:
                events.append(event)
                continue
            if record.restarts >= self.max_restarts:
                record.status = "failed"
                record.last_error = "restart limit reached"
                event["action"] = "give_up"
                events.append(event)
                self._persist()
                continue
            backoff = RESTART_BACKOFF[min(record.restarts, len(RESTART_BACKOFF) - 1)]
            record.restarts += 1
            record.status = "restarting"
            log.warning(
                "Supervised process %s is unhealthy; restarting (%d/%d) after %.0fs",
                record.name,
                record.restarts,
                self.max_restarts,
                backoff,
            )
            time.sleep(min(backoff, 5.0))
            try:
                launched = self.launcher.spawn(
                    name=record.name,
                    command=record.command,
                    log_name=record.name,
                )
                record.pid = launched.pid
                record.group_id = launched.group_id
                record.started_at = utc_now_iso()
                healthy_again = self.wait_healthy(record.name, timeout=60.0)
                event["action"] = "restarted" if healthy_again else "restart_failed"
                event["new_pid"] = record.pid
            except Exception as exc:  # pragma: no cover - spawn failure
                event["action"] = "restart_error"
                event["error"] = str(exc)
            events.append(event)
            self._persist()
        return events

    def tail_log(self, name: str, lines: int = 20) -> str:
        record = self._processes.get(name)
        if record is None:
            return ""
        try:
            content = Path(record.log_path).read_text(errors="replace").splitlines()
            return "\n".join(content[-lines:])
        except OSError:
            return ""


__all__ = ["ProcessSupervisor", "SupervisedProcess", "MAX_RESTARTS"]
