"""Memory and resource management.

LOKI must stay usable on modest machines, so every model load is checked against
the *currently* available memory (not the total), and memory pressure is
classified so the runtime manager can refuse a load instead of triggering the
kernel OOM killer.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..hardware.detect import HardwareProfile, detect_hardware, refresh_memory
from ..logging_setup import get_logger
from ..paths import os_family
from ..utils import human_bytes, monotonic, run_command, utc_now_iso

log = get_logger("runtime.resources")

GiB = 1024**3


@dataclass
class ProcessMemory:
    pid: int
    name: str
    rss_bytes: int

    def to_dict(self) -> Dict[str, Any]:
        return {"pid": self.pid, "name": self.name, "rss_bytes": self.rss_bytes, "rss_human": human_bytes(self.rss_bytes)}


@dataclass
class ResourceSnapshot:
    at: str = field(default_factory=utc_now_iso)
    ram_total_bytes: Optional[int] = None
    ram_available_bytes: Optional[int] = None
    vram_total_bytes: int = 0
    vram_free_bytes: int = 0
    pressure: str = "unknown"
    processes: List[ProcessMemory] = field(default_factory=list)
    model_resident_bytes: int = 0

    @property
    def process_rss_bytes(self) -> int:
        return sum(proc.rss_bytes for proc in self.processes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "ram_total_bytes": self.ram_total_bytes,
            "ram_available_bytes": self.ram_available_bytes,
            "ram_total_human": human_bytes(self.ram_total_bytes),
            "ram_available_human": human_bytes(self.ram_available_bytes),
            "vram_total_bytes": self.vram_total_bytes,
            "vram_free_bytes": self.vram_free_bytes,
            "vram_human": human_bytes(self.vram_free_bytes) if self.vram_free_bytes else "none",
            "pressure": self.pressure,
            "processes": [proc.to_dict() for proc in self.processes],
            "process_rss_bytes": self.process_rss_bytes,
            "model_resident_bytes": self.model_resident_bytes,
        }


def process_rss(pid: int) -> Optional[int]:
    if pid <= 0:
        return None
    family = os_family()
    try:
        if family == "linux":
            status = Path(f"/proc/{pid}/status")
            for line in status.read_text(errors="replace").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
            return None
        if family == "macos":
            result = run_command(["ps", "-o", "rss=", "-p", str(pid)], timeout=5)
            if result.ok and result.stdout.strip().isdigit():
                return int(result.stdout.strip()) * 1024
            return None
        result = run_command(
            ["tasklist", "/FI", f"PID eq {pid}", "/fo", "csv", "/nh"], timeout=6
        )
        if result.ok:
            parts = [part.strip('"') for part in result.stdout.strip().split('","')]
            if len(parts) >= 5:
                raw = parts[4].replace(",", "").replace(" K", "").strip()
                if raw.isdigit():
                    return int(raw) * 1024
    except (OSError, ValueError):  # pragma: no cover - inspection is best effort
        return None
    return None


class ResourceMonitor:
    """Tracks live memory availability and decides if a model may be loaded."""

    def __init__(self, hardware: Optional[HardwareProfile] = None, supervisor: Any = None) -> None:
        self.hardware = hardware or detect_hardware(force=False)
        self.supervisor = supervisor
        self._last_snapshot: Optional[ResourceSnapshot] = None
        self._last_at: float = 0.0
        self._min_free_bytes = 512 * 1024 * 1024

    # ------------------------------------------------------------------ #
    def snapshot(self, force: bool = True) -> ResourceSnapshot:
        if not force and self._last_snapshot and monotonic() - self._last_at < 2.0:
            return self._last_snapshot
        refresh_memory(self.hardware)
        processes: List[ProcessMemory] = []
        if self.supervisor is not None:
            for entry in self.supervisor.list():
                if entry.get("status") not in {"running", "starting"}:
                    continue
                rss = process_rss(int(entry.get("pid") or 0)) or 0
                processes.append(
                    ProcessMemory(
                        pid=int(entry.get("pid") or 0),
                        name=str(entry.get("display_name") or entry.get("name")),
                        rss_bytes=rss,
                    )
                )
        snapshot = ResourceSnapshot(
            ram_total_bytes=self.hardware.total_ram_bytes,
            ram_available_bytes=self.hardware.available_ram_bytes,
            vram_total_bytes=self.hardware.vram_total_bytes,
            vram_free_bytes=self.hardware.vram_free_bytes,
            processes=processes,
            pressure=self._classify(),
        )
        self._last_snapshot = snapshot
        self._last_at = monotonic()
        return snapshot

    def _classify(self) -> str:
        total = self.hardware.total_ram_bytes or 0
        available = self.hardware.available_ram_bytes or 0
        if not total:
            return "unknown"
        ratio = available / total
        if ratio < 0.10:
            return "critical"
        if ratio < 0.20:
            return "high"
        if ratio < 0.35:
            return "moderate"
        return "low"

    # ------------------------------------------------------------------ #
    def can_load(self, required_bytes: Optional[int], safety: float = 0.9) -> tuple[bool, str]:
        """Decide whether loading ``required_bytes`` is safe right now."""
        snapshot = self.snapshot(force=True)
        available = (snapshot.ram_available_bytes or 0) + snapshot.vram_free_bytes
        if snapshot.pressure == "critical":
            return False, "system memory is critically low; close other applications and retry"
        if required_bytes is None:
            return True, "model size unknown"
        min_free = max(self._min_free_bytes, int((snapshot.ram_total_bytes or 0) * 0.10))
        reserve = min_free + snapshot.process_rss_bytes
        if required_bytes + reserve > available:
            return (
                False,
                f"needs {human_bytes(required_bytes)} but only {human_bytes(available)} is available "
                f"after reserving {human_bytes(reserve)} for the system",
            )
        if required_bytes > available * safety:
            return True, "tight fit: expect heavy swapping"
        return True, "ok"

    @property
    def reserve_bytes(self) -> int:
        """Memory kept back for the OS plus LOKI's own supervised runtimes."""
        total = self.hardware.total_ram_bytes or 0
        reserve = max(self._min_free_bytes, int(total * 0.10))
        if self._last_snapshot is not None:
            reserve += self._last_snapshot.process_rss_bytes
        return reserve

    def pressure_report(self) -> Dict[str, Any]:
        snapshot = self.snapshot()
        return {
            "pressure": snapshot.pressure,
            "available_ram": human_bytes(snapshot.ram_available_bytes),
            "total_ram": human_bytes(snapshot.ram_total_bytes),
            "free_vram": human_bytes(snapshot.vram_free_bytes) if snapshot.vram_free_bytes else "none",
            "loki_runtime_rss": human_bytes(snapshot.process_rss_bytes),
            "snapshot": snapshot.to_dict(),
        }

    def record_out_of_memory(self) -> None:
        """Called after a provider reports an OOM; forces a fresh reading."""
        self._last_at = 0.0
        self._min_free_bytes = min(self._min_free_bytes * 2, 4 * GiB)
        log.warning("Out-of-memory reported by a provider; raising reserve to %s", human_bytes(self._min_free_bytes))


__all__ = ["ResourceMonitor", "ResourceSnapshot", "ProcessMemory", "process_rss"]
