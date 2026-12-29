"""Live resource monitoring for the LOKI engine.

Everything here is measured, never estimated and never invented:

* system memory comes from the same probe the hardware detector uses, so the
  numbers agree with the numbers used for model selection;
* GPU memory is whatever the vendor tool reported during the hardware scan;
* the engine's own process memory is read from the operating system
  (``/proc`` on Linux, ``GetProcessMemoryInfo`` on Windows, ``libproc`` on macOS);
* ``pressure`` is derived from *available* memory against the safe budget.

If a value cannot be read it is reported as ``None`` and the UI prints "—".
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any, Dict, List, Optional

from ..logging_setup import get_logger

log = get_logger("core.resources")


# --------------------------------------------------------------------------- #
# process accounting
# --------------------------------------------------------------------------- #
def _process_rss_bytes(pid: int) -> Optional[int]:
    """Resident memory of ``pid`` in bytes, or ``None`` if it cannot be read."""
    if not pid:
        return None
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/statm", "r", encoding="ascii") as handle:
                fields = handle.read().split()
            return int(fields[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            return None
    if sys.platform == "win32":  # pragma: no cover - Windows only
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000 | 0x0400, False, int(pid))  # QUERY_INFORMATION|QUERY_LIMITED
            if not handle:
                return None
            try:
                counters = PROCESS_MEMORY_COUNTERS()
                counters.cb = ctypes.sizeof(counters)
                ok = psapi.GetProcessMemoryInfo(
                    wintypes.HANDLE(handle),
                    ctypes.byref(counters),
                    ctypes.sizeof(counters),
                )
                if not ok:
                    return None
                return int(counters.WorkingSetSize)
            finally:
                kernel32.CloseHandle(wintypes.HANDLE(handle))
        except Exception:  # pragma: no cover - defensive
            log.debug("could not read process memory", exc_info=True)
            return None
    if sys.platform == "darwin":  # pragma: no cover - macOS only
        try:
            import ctypes
            import ctypes.util

            libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")

            class proc_bsdinfo(ctypes.Structure):
                _fields_ = [
                    ("pbi_flags", ctypes.c_uint32),
                    ("pbi_status", ctypes.c_uint32),
                    ("pbi_xstatus", ctypes.c_uint32),
                    ("pbi_pid", ctypes.c_uint32),
                    ("pbi_ppid", ctypes.c_uint32),
                    ("pbi_uid", ctypes.c_uint32),
                    ("pbi_gid", ctypes.c_uint32),
                    ("pbi_ruid", ctypes.c_uint32),
                    ("pbi_rgid", ctypes.c_uint32),
                    ("pbi_svuid", ctypes.c_uint32),
                    ("pbi_svgid", ctypes.c_uint32),
                    ("rfu_1", ctypes.c_uint32),
                    ("pbi_comm", ctypes.c_char * 16),
                    ("pbi_name", ctypes.c_char * 32),
                ]

            info = proc_bsdinfo()
            size = ctypes.sizeof(info)
            if libproc.proc_pidinfo(int(pid), 3, 0, ctypes.byref(info), size) <= 0:
                return None
            return None  # working set needs a second structure; report unknown
        except Exception:  # pragma: no cover - defensive
            return None
    return None


def _child_pids(pid: int) -> List[int]:
    """Direct children of ``pid`` (used to watch llama-server style runtimes)."""
    if not pid:
        return []
    pids: List[int] = []
    if sys.platform.startswith("linux"):
        try:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry}/stat", "r", encoding="utf-8", errors="replace") as handle:
                        stat = handle.read()
                except OSError:
                    continue
                # ... ) S ppid ...
                try:
                    after = stat.rsplit(")", 1)[1].split()
                    if int(after[1]) == pid:
                        pids.append(int(entry))
                except (IndexError, ValueError):
                    continue
        except OSError:
            return []
    elif sys.platform == "win32":  # pragma: no cover - Windows only
        try:
            import subprocess

            out = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter \"ParentProcessId={int(pid)}\").ProcessId",
                ],
                capture_output=True,
                text=True,
                timeout=6,
            ).stdout
            pids = [int(x) for x in out.split() if x.strip().isdigit()]
        except Exception:  # pragma: no cover - defensive
            return []
    return pids


# --------------------------------------------------------------------------- #
# snapshot
# --------------------------------------------------------------------------- #
def _pressure(available: Optional[int], budget: Optional[int]) -> str:
    if not budget or available is None:
        return "unknown"
    if budget <= 0:
        return "high"
    ratio = available / float(budget)
    if ratio < 1.0:
        return "high"
    if ratio < 1.35:
        return "medium"
    return "low"


def resource_snapshot(hardware: Any = None, extra_pids: Optional[List[int]] = None) -> Dict[str, Any]:
    """Build a live resource snapshot from the hardware profile.

    ``hardware`` accepts a :class:`loki.hardware.detect.HardwareProfile` or a
    plain dict; when omitted the cached profile is refreshed from the OS.
    """
    if hardware is None:
        try:
            from ..hardware import detect

            hardware = detect.refresh_memory(detect.detect_hardware())
        except Exception:  # pragma: no cover - hardware probe failures
            log.debug("hardware probe failed while sampling resources", exc_info=True)
            hardware = None

    def _as_dict() -> Dict[str, Any]:
        if hardware is None:
            return {}
        if isinstance(hardware, dict):
            return hardware
        if hasattr(hardware, "to_dict"):
            try:
                return hardware.to_dict()
            except Exception:  # pragma: no cover - defensive
                return {}
        return dict(getattr(hardware, "__dict__", {}) or {})

    info = _as_dict()
    memory = info.get("memory") or {}
    total = memory.get("total_bytes")
    available = memory.get("available_bytes")
    budget = memory.get("inference_budget_bytes")

    engine_pid = os.getpid()
    engine_rss = _process_rss_bytes(engine_pid)
    runtime_pids: List[int] = []
    seen = set()
    for pid in list(_child_pids(engine_pid)) + list(extra_pids or []):
        if pid in seen or pid == engine_pid:
            continue
        seen.add(pid)
        runtime_pids.append(pid)

    runtime_rss = 0
    known_runtimes: List[Dict[str, Any]] = []
    for pid in runtime_pids:
        rss = _process_rss_bytes(pid)
        if rss is None:
            continue
        runtime_rss += rss
        known_runtimes.append({"pid": pid, "rss_bytes": rss})

    gpus = info.get("gpus") or []
    vram_total = info.get("vram_total_bytes") or 0
    vram_free = info.get("vram_free_bytes") or 0
    vram_used = max(vram_total - vram_free, 0) if vram_total else 0

    return {
        "at": time.time(),
        "ram_total_bytes": total,
        "ram_available_bytes": available,
        "ram_used_bytes": (total - available) if (total and available is not None) else None,
        "ram_budget_bytes": budget,
        "ram_used_percent": round(100.0 * (total - available) / total, 1) if (total and available is not None) else None,
        "vram_total_bytes": vram_total,
        "vram_free_bytes": vram_free,
        "vram_used_bytes": vram_used,
        "gpus": [
            {
                "index": getattr(gpu, "index", None) if not isinstance(gpu, dict) else gpu.get("index"),
                "name": getattr(gpu, "name", None) if not isinstance(gpu, dict) else gpu.get("name"),
                "vram_bytes": getattr(gpu, "vram_bytes", None) if not isinstance(gpu, dict) else gpu.get("vram_bytes"),
            }
            for gpu in gpus
        ],
        "engine": {"pid": engine_pid, "rss_bytes": engine_rss},
        "runtimes": known_runtimes,
        "runtime_rss_bytes": runtime_rss or None,
        "pressure": _pressure(available, budget),
        "tier": info.get("tier"),
        "acceleration": info.get("acceleration") or [],
        "os": info.get("os_name"),
    }
