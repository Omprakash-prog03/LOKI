"""Cross-platform process inspection.

Used to *corroborate* API based discovery (never as the only signal) and to make
sure LOKI only ever signals processes it can positively identify as its own.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

from ..logging_setup import get_logger
from ..paths import os_family
from ..utils import run_command

log = get_logger("discovery.processes")


@dataclass
class ProcessInfo:
    pid: int
    name: str
    cmdline: str = ""
    source: str = "proc"

    @property
    def lowered(self) -> str:
        return f"{self.name} {self.cmdline}".lower()

    def to_dict(self) -> Dict[str, object]:
        return {"pid": self.pid, "name": self.name, "cmdline": self.cmdline, "source": self.source}


def list_processes() -> List[ProcessInfo]:
    family = os_family()
    try:
        if family == "linux":
            return _linux_processes()
        if family == "windows":
            return _windows_processes()
        return _ps_processes()
    except Exception as exc:  # pragma: no cover - inspection must never crash
        log.debug("process listing failed: %s", exc)
        return []


def _linux_processes() -> List[ProcessInfo]:
    results: List[ProcessInfo] = []
    proc = Path("/proc")
    try:
        entries = [entry for entry in proc.iterdir() if entry.name.isdigit()]
    except OSError:  # pragma: no cover
        return results
    for entry in entries:
        pid = int(entry.name)
        name = ""
        cmdline = ""
        try:
            raw = (entry / "comm").read_text(errors="replace").strip()
            name = raw
        except OSError:
            pass
        try:
            raw_cmd = (entry / "cmdline").read_bytes()
            cmdline = raw_cmd.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        except OSError:
            pass
        if not name and cmdline:
            name = cmdline.split(" ")[0]
        if not name:
            continue
        results.append(ProcessInfo(pid=pid, name=name, cmdline=cmdline, source="/proc"))
    return results


def _ps_processes() -> List[ProcessInfo]:
    result = run_command(["ps", "-axo", "pid=,comm=,args="], timeout=8)
    if not result.ok:
        return []
    processes: List[ProcessInfo] = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        processes.append(
            ProcessInfo(
                pid=pid,
                name=parts[1],
                cmdline=parts[2] if len(parts) > 2 else "",
                source="ps",
            )
        )
    return processes


def _windows_processes() -> List[ProcessInfo]:
    result = run_command(["tasklist", "/fo", "csv", "/nh"], timeout=12)
    if not result.ok:
        return []
    processes: List[ProcessInfo] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        parts = [part.strip('"') for part in line.split('","')]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            continue
        processes.append(
            ProcessInfo(pid=pid, name=parts[0], cmdline="", source="tasklist")
        )
    return processes


def find_processes(patterns: Iterable[str], processes: Optional[List[ProcessInfo]] = None) -> List[ProcessInfo]:
    """Return processes whose name/cmdline contains any pattern (case insensitive)."""
    needles = [str(p).lower() for p in patterns if p]
    if not needles:
        return []
    pool = processes if processes is not None else list_processes()
    return [proc for proc in pool if any(needle in proc.lowered for needle in needles)]


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os_family() == "windows":  # pragma: no cover - windows only
        result = run_command(["tasklist", "/FI", f"PID eq {pid}", "/fo", "csv", "/nh"], timeout=8)
        return str(pid) in (result.stdout or "")
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:  # process exists but belongs to another user
        return True
    except OSError:  # pragma: no cover
        return False


def process_identity(pid: int) -> Optional[ProcessInfo]:
    for proc in list_processes():
        if proc.pid == pid:
            return proc
    return None


def owns_process(pid: int, token: str) -> bool:
    """Verify a pid still belongs to the process LOKI started.

    Guards against PID reuse: LOKI refuses to signal a process whose command
    line no longer contains the expected token.
    """
    proc = process_identity(pid)
    if proc is None:
        return False
    if not token:
        return True
    return token.lower() in proc.lowered


def listening_ports() -> Set[int]:
    """Linux only: read listening TCP ports from /proc without connecting."""
    if os_family() != "linux":
        return set()
    ports: Set[int] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 4:
                continue
            local = parts[1]
            state = parts[3]
            if state != "0A":  # TCP_LISTEN
                continue
            try:
                port = int(local.split(":")[1], 16)
            except (IndexError, ValueError):
                continue
            ports.add(port)
    return ports


def runtime_process_evidence() -> Dict[str, List[ProcessInfo]]:
    """Map known engines to observed processes (evidence, not a decision)."""
    patterns = {
        "ollama": ["ollama"],
        "lmstudio": ["lm studio", "lmstudio", "lms server"],
        "llamacpp": ["llama-server", "llama.cpp/build"],
        "koboldcpp": ["koboldcpp"],
        "localai": ["local-ai", "localai"],
        "jan": ["jan.exe", "/jan", "jan.app"],
    }
    pool = list_processes()
    evidence: Dict[str, List[ProcessInfo]] = {}
    for provider, needles in patterns.items():
        found = find_processes(needles, processes=pool)
        # Filter out LOKI's own process and shells mentioning the name.
        filtered = [
            proc
            for proc in found
            if proc.pid != os.getpid()
            and not re.search(r"\b(grep|rg|pkill|ps)\b", proc.cmdline.lower())
        ]
        if filtered:
            evidence[provider] = filtered
    return evidence


__all__ = [
    "ProcessInfo",
    "list_processes",
    "find_processes",
    "process_alive",
    "process_identity",
    "owns_process",
    "listening_ports",
    "runtime_process_evidence",
]
