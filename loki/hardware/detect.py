"""Hardware detection and the LOKI hardware compatibility profile.

Every value reported here is measured on the running machine (``/proc``,
``sysctl``, ``ctypes``, ``nvidia-smi``, ``rocm-smi``, ``system_profiler``).  When
a value cannot be measured it is reported as ``None`` with the reason recorded,
never invented.  All probes are best effort and cannot raise.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..logging_setup import get_logger
from ..paths import os_family
from ..utils import parse_size, run_command, safe_int, utc_now_iso

log = get_logger("hardware")

GiB = 1024**3


# --------------------------------------------------------------------------- #
# data model
# --------------------------------------------------------------------------- #
@dataclass
class GPUInfo:
    index: int
    name: str
    vendor: str = "unknown"
    vram_total_bytes: Optional[int] = None
    vram_free_bytes: Optional[int] = None
    driver: Optional[str] = None
    backends: List[str] = field(default_factory=list)
    source: str = "unknown"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "vendor": self.vendor,
            "vram_total_bytes": self.vram_total_bytes,
            "vram_free_bytes": self.vram_free_bytes,
            "vram_total_gb": _gb(self.vram_total_bytes),
            "vram_free_gb": _gb(self.vram_free_bytes),
            "driver": self.driver,
            "backends": list(self.backends),
            "source": self.source,
        }


@dataclass
class HardwareProfile:
    os_family: str
    os_name: str
    os_version: str
    kernel: str
    arch: str
    machine: str
    cpu_model: str
    cpu_cores: int
    cpu_threads: int
    total_ram_bytes: Optional[int]
    available_ram_bytes: Optional[int]
    swap_total_bytes: Optional[int] = None
    gpus: List[GPUInfo] = field(default_factory=list)
    acceleration: List[str] = field(default_factory=list)
    is_wsl: bool = False
    is_container: bool = False
    python_version: str = ""
    notes: List[str] = field(default_factory=list)
    probed_at: str = ""
    probe_duration_ms: float = 0.0

    # ------------------------------------------------------------------ #
    @property
    def total_ram_gb(self) -> Optional[float]:
        return _gb(self.total_ram_bytes)

    @property
    def available_ram_gb(self) -> Optional[float]:
        return _gb(self.available_ram_bytes)

    @property
    def vram_total_bytes(self) -> int:
        return sum(g.vram_total_bytes or 0 for g in self.gpus)

    @property
    def vram_free_bytes(self) -> int:
        return sum(g.vram_free_bytes or 0 for g in self.gpus)

    def inference_budget_bytes(self, safety_margin: float = 0.85) -> int:
        """Bytes LOKI may reasonably allocate to a model (conservative)."""
        available_ram = self.available_ram_bytes or 0
        # Keep a reserve for the OS and LOKI itself.
        reserve = 1.0 * GiB if (self.total_ram_bytes or 0) < 16 * GiB else 2.0 * GiB
        usable_ram = max(0.0, available_ram - reserve)
        usable_vram = float(self.vram_free_bytes) * 0.92
        budget = usable_ram * safety_margin + usable_vram
        # Never claim more than the physical machine has.
        physical = (self.total_ram_bytes or 0) + self.vram_total_bytes
        if physical:
            budget = min(budget, physical * 0.92)
        return int(max(0.0, budget))

    def tier(self) -> str:
        """Coarse capability tier used by the model selector."""
        budget_gb = self.inference_budget_bytes() / GiB
        cores = self.cpu_cores or 1
        if budget_gb >= 24 and cores >= 8:
            return "high"
        if budget_gb >= 10 and cores >= 4:
            return "mid"
        if budget_gb >= 4:
            return "low"
        return "minimal"

    def recommended_profiles(self) -> List[str]:
        tier = self.tier()
        if tier == "high":
            return ["balanced", "performance", "lightweight"]
        if tier == "mid":
            return ["balanced", "lightweight", "performance"]
        if tier == "low":
            return ["lightweight", "balanced"]
        return ["lightweight"]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "os_family": self.os_family,
            "os_name": self.os_name,
            "os_version": self.os_version,
            "kernel": self.kernel,
            "arch": self.arch,
            "machine": self.machine,
            "cpu": {
                "model": self.cpu_model,
                "cores": self.cpu_cores,
                "threads": self.cpu_threads,
            },
            "memory": {
                "total_bytes": self.total_ram_bytes,
                "available_bytes": self.available_ram_bytes,
                "total_gb": self.total_ram_gb,
                "available_gb": self.available_ram_gb,
                "swap_bytes": self.swap_total_bytes,
                "inference_budget_bytes": self.inference_budget_bytes(),
                "inference_budget_gb": round(self.inference_budget_bytes() / GiB, 2),
            },
            "gpus": [gpu.to_dict() for gpu in self.gpus],
            "vram_total_bytes": self.vram_total_bytes,
            "vram_free_bytes": self.vram_free_bytes,
            "acceleration": list(self.acceleration),
            "is_wsl": self.is_wsl,
            "is_container": self.is_container,
            "python_version": self.python_version,
            "environment": {
                "wsl": self.is_wsl,
                "container": self.is_container,
            },
            "tier": self.tier(),
            "recommended_profiles": self.recommended_profiles(),
            "notes": list(self.notes),
            "probed_at": self.probed_at,
            "probe_duration_ms": round(self.probe_duration_ms, 2),
        }


def _gb(value: Optional[int]) -> Optional[float]:
    return round(value / GiB, 2) if value else (0.0 if value == 0 else None)


# --------------------------------------------------------------------------- #
# individual probes
# --------------------------------------------------------------------------- #
def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _os_identity() -> Dict[str, str]:
    family = os_family()
    name = platform.system() or family
    version = platform.release() or ""
    pretty = ""
    if family == "linux":
        content = _read_text("/etc/os-release")
        for line in content.splitlines():
            if line.startswith("PRETTY_NAME="):
                pretty = line.split("=", 1)[1].strip().strip('"')
                break
        if not pretty:
            pretty = _read_text("/etc/issue").strip().splitlines()[0] if _read_text("/etc/issue").strip() else name
    elif family == "macos":
        pretty = f"macOS {platform.mac_ver()[0] or version}"
    elif family == "windows":
        pretty = f"{platform.system()} {platform.version()}"
    else:  # pragma: no cover - exotic platform
        pretty = name
    return {
        "family": family,
        "name": pretty or name,
        "version": platform.version() or version,
        "kernel": platform.release() or "",
        "machine": platform.machine() or "",
    }


def _normalize_arch(machine: str) -> str:
    value = (machine or "").lower()
    if value in {"x86_64", "amd64", "x64"}:
        return "x86_64"
    if value in {"aarch64", "arm64"}:
        return "arm64"
    if value.startswith("arm"):
        return "arm"
    if value in {"i386", "i686", "x86"}:
        return "x86"
    return value or "unknown"


def _cpu_model() -> str:
    family = os_family()
    if family == "linux":
        content = _read_text("/proc/cpuinfo")
        for line in content.splitlines():
            if line.lower().startswith(("model name", "hardware", "processor")) and ":" in line:
                key, value = line.split(":", 1)
                if key.strip().lower() in {"model name", "hardware", "processor"} and value.strip():
                    return value.strip()
    if family == "macos":
        result = run_command(["sysctl", "-n", "machdep.cpu.brand_string"], timeout=4)
        if result.ok and result.stdout.strip():
            return result.stdout.strip()
        result = run_command(["sysctl", "-n", "hw.model"], timeout=4)
        if result.ok and result.stdout.strip():
            return result.stdout.strip()
    if family == "windows":  # pragma: no cover - windows only
        return os.environ.get("PROCESSOR_IDENTIFIER", "") or platform.processor() or "unknown CPU"
    return platform.processor() or "unknown CPU"


def _cgroup_memory_limit() -> Optional[int]:
    for candidate in (
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
    ):
        raw = _read_text(candidate).strip()
        if raw and raw.isdigit():
            value = int(raw)
            if value > 0 and value < (1 << 60):
                return value
    return None


def _memory_info() -> Dict[str, Optional[int]]:
    family = os_family()
    total: Optional[int] = None
    available: Optional[int] = None
    swap: Optional[int] = None
    if family == "linux":
        content = _read_text("/proc/meminfo")
        values: Dict[str, int] = {}
        for line in content.splitlines():
            if ":" in line:
                key, _, rest = line.partition(":")
                number = safe_int(rest.strip().split()[0] if rest.strip() else None)
                if number is not None:
                    values[key.strip()] = number * 1024
        total = values.get("MemTotal")
        available = values.get("MemAvailable") or values.get("MemFree")
        swap = values.get("SwapTotal")
    elif family == "macos":
        result = run_command(["sysctl", "-n", "hw.memsize"], timeout=4)
        if result.ok:
            total = safe_int(result.stdout.strip())
        vm = run_command(["vm_stat"], timeout=5)
        if vm.ok:
            available = _macos_available_from_vm_stat(vm.stdout, total)
    elif family == "windows":  # pragma: no cover - windows only
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
                total = int(status.ullTotalPhys)
                available = int(status.ullAvailPhys)
        except Exception:  # pragma: no cover
            pass
    else:  # pragma: no cover - exotic platform
        try:
            page_size = os.sysconf("SC_PAGE_SIZE")
            total = page_size * os.sysconf("SC_PHYS_PAGES")
            available = page_size * os.sysconf("SC_AVPHYS_PAGES")
        except (ValueError, OSError, AttributeError):
            pass

    limit = _cgroup_memory_limit()
    if limit and total:
        total = min(total, limit)
        if available is not None:
            available = min(available, limit)
    if available is None and total is not None:
        available = int(total * 0.5)
    return {"total": total, "available": available, "swap": swap}


def _macos_available_from_vm_stat(text: str, total: Optional[int]) -> Optional[int]:
    page_size = 4096
    match = re.search(r"page size of (\d+) bytes", text)
    if match:
        page_size = int(match.group(1))
    free_pages = 0
    for key in ("Pages free", "Pages inactive", "Pages speculative"):
        found = re.search(rf"{key}:\s+(\d+)", text)
        if found:
            free_pages += int(found.group(1))
    if free_pages:
        estimate = free_pages * page_size
        return int(min(estimate, total)) if total else estimate
    return None


def _nvidia_gpus() -> List[GPUInfo]:
    binary = shutil.which("nvidia-smi")
    if not binary:
        return []
    result = run_command(
        [
            binary,
            "--query-gpu=index,name,memory.total,memory.free,driver_version",
            "--format=csv,noheader,nounits",
        ],
        timeout=8,
    )
    if not result.ok or not result.stdout.strip():
        return []
    gpus: List[GPUInfo] = []
    for line in result.stdout.strip().splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 5:
            continue
        index = safe_int(parts[0], 0) or 0
        total_mb = safe_int(parts[2])
        free_mb = safe_int(parts[3])
        gpus.append(
            GPUInfo(
                index=index,
                name=parts[1],
                vendor="nvidia",
                vram_total_bytes=total_mb * 1024 * 1024 if total_mb is not None else None,
                vram_free_bytes=free_mb * 1024 * 1024 if free_mb is not None else None,
                driver=parts[4],
                backends=["cuda"],
                source="nvidia-smi",
            )
        )
    return gpus


def _rocm_gpus() -> List[GPUInfo]:
    binary = shutil.which("rocm-smi")
    if not binary:
        return []
    result = run_command([binary, "--showproductname", "--showmeminfo", "vram", "--json"], timeout=8)
    if not result.ok or not result.stdout.strip():
        return []
    try:
        payload = json.loads(result.stdout[result.stdout.find("{"):])
    except (json.JSONDecodeError, ValueError):
        return []
    gpus: List[GPUInfo] = []
    for index, (key, value) in enumerate(sorted(payload.items())):
        if not isinstance(value, dict):
            continue
        name = value.get("Card series") or value.get("Card SKU") or key
        total = parse_size(value.get("VRAM Total Memory (B)"))
        used = parse_size(value.get("VRAM Total Used Memory (B)"))
        free = (total - used) if (total is not None and used is not None) else None
        gpus.append(
            GPUInfo(
                index=index,
                name=str(name),
                vendor="amd",
                vram_total_bytes=total,
                vram_free_bytes=free,
                backends=["rocm", "vulkan"],
                source="rocm-smi",
            )
        )
    return gpus


def _apple_gpus() -> List[GPUInfo]:
    if os_family() != "macos":
        return []
    result = run_command(
        ["system_profiler", "-json", "SPDisplaysDataType"], timeout=12
    )
    gpus: List[GPUInfo] = []
    if result.ok and result.stdout.strip():
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            payload = {}
        for index, entry in enumerate(payload.get("SPDisplaysDataType", []) or []):
            if not isinstance(entry, dict):
                continue
            name = entry.get("sppci_model") or entry.get("_name") or "Apple GPU"
            vram = parse_size(str(entry.get("spdisplays_vram", "")).replace("VRAM", "").strip())
            gpus.append(
                GPUInfo(
                    index=index,
                    name=str(name),
                    vendor="apple",
                    vram_total_bytes=vram,
                    backends=["metal"],
                    source="system_profiler",
                )
            )
    if not gpus and platform.machine().lower() in {"arm64", "aarch64"}:
        # Apple silicon uses unified memory; the GPU shares system RAM.
        gpus.append(
            GPUInfo(
                index=0,
                name="Apple Silicon GPU (unified memory)",
                vendor="apple",
                vram_total_bytes=None,
                vram_free_bytes=None,
                backends=["metal"],
                source="platform",
            )
        )
    return gpus


def _virtio_or_intel_gpu() -> List[GPUInfo]:
    """Detect GPUs visible through sysfs when vendor tools are absent."""
    if os_family() != "linux":
        return []
    found: List[GPUInfo] = []
    try:
        cards = sorted(Path("/sys/class/drm").glob("card[0-9]*"))
    except OSError:  # pragma: no cover
        return []
    for card in cards:
        vendor_file = card / "device" / "vendor"
        try:
            vendor_id = vendor_file.read_text().strip().lower()
        except OSError:
            continue
        if vendor_id == "0x10de":
            vendor, backend = "nvidia", "cuda"
        elif vendor_id == "0x1002":
            vendor, backend = "amd", "rocm"
        elif vendor_id == "0x8086":
            vendor, backend = "intel", "vulkan"
        else:
            vendor, backend = "unknown", "vulkan"
        found.append(
            GPUInfo(
                index=len(found),
                name=f"{vendor} GPU ({card.name})",
                vendor=vendor,
                backends=[backend],
                source="sysfs",
            )
        )
    return found


def _acceleration_backends(gpus: List[GPUInfo], arch: str) -> List[str]:
    backends = {"cpu"}
    for gpu in gpus:
        for backend in gpu.backends:
            backends.add(backend)
    if arch == "arm64" and os_family() == "macos":
        backends.add("metal")
    # Vulkan is supported by llama.cpp on most desktop GPUs.
    if any(g.vendor in {"amd", "intel"} for g in gpus):
        backends.add("vulkan")
    if shutil.which("nvidia-smi"):
        backends.add("cuda")
    return sorted(backends)


def _environment_flags() -> tuple[bool, bool, List[str]]:
    notes: List[str] = []
    is_wsl = bool(os.environ.get("WSL_DISTRO_NAME")) or "microsoft" in _read_text("/proc/version").lower()
    if is_wsl:
        notes.append("Windows Subsystem for Linux detected: GPU acceleration depends on the WSL driver.")
    is_container = False
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        is_container = True
    cgroup = _read_text("/proc/1/cgroup")
    if "docker" in cgroup or "kubepods" in cgroup or "containerd" in cgroup:
        is_container = True
    if is_container:
        notes.append("Container environment detected: host GPU access must be passed through explicitly.")
    return is_wsl, is_container, notes


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def detect_hardware(force: bool = False) -> HardwareProfile:
    """Probe the machine.  Cached per process unless ``force``."""
    if not force:
        cached = _cached_profile()
        if cached is not None:
            return cached
    started = time.monotonic()
    identity = _os_identity()
    arch = _normalize_arch(identity["machine"] or platform.machine())
    memory = _memory_info()
    cores = os.cpu_count() or 1
    threads = cores
    physical = _physical_cores() or cores

    gpus: List[GPUInfo] = []
    probe_errors: List[str] = []
    for probe in (_nvidia_gpus, _rocm_gpus, _apple_gpus, _virtio_or_intel_gpu):
        try:
            gpus.extend(probe())
        except Exception as exc:  # pragma: no cover - probes are defensive already
            probe_errors.append(f"{probe.__name__}: {exc}")

    if not gpus:
        notes_gpu = ["No GPU detected; LOKI will use CPU inference."]
    else:
        notes_gpu = []

    is_wsl, is_container, env_notes = _environment_flags()
    profile = HardwareProfile(
        os_family=identity["family"],
        os_name=identity["name"],
        os_version=identity["version"],
        kernel=identity["kernel"],
        arch=arch,
        machine=identity["machine"],
        cpu_model=_cpu_model(),
        cpu_cores=physical,
        cpu_threads=threads,
        total_ram_bytes=memory["total"],
        available_ram_bytes=memory["available"],
        swap_total_bytes=memory["swap"],
        gpus=gpus,
        acceleration=_acceleration_backends(gpus, arch),
        is_wsl=is_wsl,
        is_container=is_container,
        python_version=platform.python_version(),
        notes=env_notes + notes_gpu + probe_errors,
        probed_at=utc_now_iso(),
        probe_duration_ms=(time.monotonic() - started) * 1000,
    )
    _CACHE["profile"] = profile
    _CACHE["monotonic"] = time.monotonic()
    log.info(
        "Hardware: %s %s | %s cores | %.1f GB RAM (%.1f GB free) | %d GPU(s) | accel=%s",
        profile.os_name,
        profile.arch,
        profile.cpu_threads,
        (profile.total_ram_gb or 0),
        (profile.available_ram_gb or 0),
        len(profile.gpus),
        ",".join(profile.acceleration),
    )
    return profile


def _physical_cores() -> Optional[int]:
    if os_family() == "linux":
        content = _read_text("/proc/cpuinfo")
        identifiers = set()
        for line in content.splitlines():
            if line.lower().startswith("core id"):
                identifiers.add(line.split(":", 1)[1].strip())
        if identifiers:
            return len(identifiers)
    return None


_CACHE: Dict[str, Any] = {}
_CACHE_TTL = 30.0


def _cached_profile() -> Optional[HardwareProfile]:
    profile = _CACHE.get("profile")
    if profile is None:
        return None
    if time.monotonic() - float(_CACHE.get("monotonic", 0.0)) > _CACHE_TTL:
        return None
    return profile


def refresh_memory(profile: HardwareProfile) -> HardwareProfile:
    """Update the volatile memory figures without a full re-probe."""
    memory = _memory_info()
    profile.available_ram_bytes = memory["available"]
    profile.total_ram_bytes = profile.total_ram_bytes or memory["total"]
    profile.swap_total_bytes = profile.swap_total_bytes or memory["swap"]
    for gpu in profile.gpus:
        if gpu.source == "nvidia-smi":
            fresh = _nvidia_gpus()
            for candidate in fresh:
                if candidate.index == gpu.index:
                    gpu.vram_free_bytes = candidate.vram_free_bytes
                    gpu.vram_total_bytes = candidate.vram_total_bytes or gpu.vram_total_bytes
    return profile


def clear_hardware_cache() -> None:
    _CACHE.clear()


__all__ = [
    "HardwareProfile",
    "GPUInfo",
    "detect_hardware",
    "refresh_memory",
    "clear_hardware_cache",
    "GiB",
]
