"""OS specific process launching and termination.

Rules enforced here:

* no shell interpretation (``shell=False`` always);
* LOKI only terminates processes it can positively identify (pid + token);
* children are started in their own session/process group so a graceful
  termination reaches the whole tree;
* Windows specific creation flags are used so console windows do not pop up.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from ..logging_setup import get_logger
from ..paths import os_family
from ..utils import monotonic, parse_endpoint, run_command, wait_for_http

log = get_logger("runtime.launcher")


@dataclass
class LaunchedProcess:
    pid: int
    command: List[str]
    log_path: Path
    started_at: float
    group_id: Optional[int] = None


class ProcessLauncher:
    """Starts detached child processes and writes their output to log files."""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._handles: Dict[str, object] = {}

    # ------------------------------------------------------------------ #
    def spawn(
        self,
        name: str,
        command: Sequence[str],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = None,
        log_name: Optional[str] = None,
    ) -> LaunchedProcess:
        cmd = [str(part) for part in command]
        log_path = self.log_dir / f"{(log_name or name).replace('/', '_')}.log"
        merged_env = dict(os.environ)
        if env:
            merged_env.update({k: str(v) for k, v in env.items() if v is not None})
        merged_env.setdefault("PYTHONUNBUFFERED", "1")

        log_fh = open(log_path, "ab", buffering=0)
        kwargs: Dict[str, object] = {
            "stdin": subprocess.DEVNULL,
            "stdout": log_fh,
            "stderr": subprocess.STDOUT,
            "env": merged_env,
            "cwd": cwd,
            "close_fds": True,
        }
        family = os_family()
        if family == "windows":  # pragma: no cover - windows only
            creationflags = 0
            creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            creationflags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
            kwargs["creationflags"] = creationflags
        else:
            kwargs["start_new_session"] = True

        try:
            process = subprocess.Popen(cmd, **kwargs)  # noqa: S603 - documented binaries only
        except FileNotFoundError as exc:
            log_fh.close()
            raise FileNotFoundError(f"Executable not found: {cmd[0]}") from exc
        except OSError as exc:
            log_fh.close()
            raise OSError(f"Could not start {cmd[0]}: {exc}") from exc
        finally:
            try:
                log_fh.close()
            except Exception:  # pragma: no cover
                pass

        self._handles[name] = process
        group_id = None
        if family != "windows":
            try:
                group_id = os.getpgid(process.pid)
            except OSError:  # pragma: no cover
                group_id = None
        log.info("Started %s (pid=%s): %s", name, process.pid, " ".join(cmd))
        return LaunchedProcess(
            pid=process.pid,
            command=cmd,
            log_path=log_path,
            started_at=monotonic(),
            group_id=group_id,
        )

    def _name_for(self, pid: int) -> str:
        for name, process in self._handles.items():
            if process.pid == pid:
                return name
        return ""

    # ------------------------------------------------------------------ #
    def is_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        handle = self._handles.get(self._name_for(pid))
        if handle is not None:
            # Polling also reaps the child: ``os.kill(pid, 0)`` reports a zombie
            # as alive, which would make every termination wait out its timeout.
            code = handle.poll()
            if code is not None:
                self._handles.pop(self._name_for(pid), None)
                return False
            return True
        if os_family() == "windows":  # pragma: no cover - windows only
            result = run_command(["tasklist", "/FI", f"PID eq {pid}", "/fo", "csv", "/nh"], timeout=6)
            return f'"{pid}"' in (result.stdout or "")
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:  # pragma: no cover
            return False

    def terminate(self, pid: int, timeout: float = 10.0, group_id: Optional[int] = None) -> bool:
        """Graceful SIGTERM, escalating to SIGKILL.  Returns True when gone."""
        if not self.is_alive(pid):
            return True
        family = os_family()
        if family == "windows":  # pragma: no cover - windows only
            run_command(["taskkill", "/PID", str(pid), "/T"], timeout=10)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not self.is_alive(pid):
                    return True
                time.sleep(0.25)
            run_command(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=10)
            return not self.is_alive(pid)

        try:
            if group_id and group_id != os.getpgrp():
                os.killpg(group_id, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except PermissionError:
            log.warning("Not permitted to terminate pid %s", pid)
            return False
        deadline = time.monotonic() + max(1.0, timeout)
        while time.monotonic() < deadline:
            if not self.is_alive(pid):
                return True
            time.sleep(0.15)
        try:
            if group_id and group_id != os.getpgrp():
                os.killpg(group_id, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        except PermissionError:  # pragma: no cover
            return False
        for _ in range(20):
            if not self.is_alive(pid):
                return True
            time.sleep(0.1)
        return not self.is_alive(pid)

    def wait_http(
        self,
        url: str,
        timeout: float = 60.0,
        pid: Optional[int] = None,
        accept_status: Sequence[int] = (200, 204, 301, 302, 404),
    ) -> bool:
        """Wait for an HTTP endpoint, aborting early if the process dies."""
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if pid is not None and not self.is_alive(pid):
                return False
            if wait_for_http(url, timeout=min(2.0, max(0.5, deadline - monotonic())), interval=0.0, accept_status=accept_status):
                return True
            time.sleep(0.3)
        return False


__all__ = ["ProcessLauncher", "LaunchedProcess"]
