"""PATH integration: add/remove the LOKI launcher directory, with permission.

Rules this module follows (they are part of the product contract):

* the user's PATH is **never** modified silently — callers must pass
  ``confirm=True`` (the installer asks, the CLI asks with ``--yes``);
* on Windows the *user* PATH is edited (``HKCU\\Environment``), never the
  machine-wide PATH, so no administrator rights are needed and other users are
  unaffected;
* existing terminals get an explicit refresh instruction instead of a broken
  ``loki`` command;
* every change is reversible — the previous value is returned so it can be
  restored, and :func:`remove_from_path` performs that restore.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

WINDOWS_PATH_HINT = (
    "PATH was updated. Open a NEW terminal (PowerShell, CMD or Windows Terminal)\n"
    "to use the `loki` command. In an already open terminal run:\n"
    '  PowerShell:  $env:Path = [Environment]::GetEnvironmentVariable("Path","User") + ";" + '
    '[Environment]::GetEnvironmentVariable("Path","Machine")\n'
    "  CMD:         set PATH=%PATH%;%LOCALAPPDATA%\\LOKI\\bin"
)

POSIX_PATH_HINT = (
    "PATH was updated for new shells. In this terminal run:\n"
    '  export PATH="$PATH:{directory}"'
)


def default_launcher_dir() -> Path:
    """Where the ``loki`` launcher lives on this platform.

    For an installed (frozen) build that is the directory holding ``loki.exe``;
    for a source checkout it is the per-user launcher directory the installer
    would use, so the message is always concrete.
    """
    if getattr(sys, "frozen", False):  # pragma: no cover - frozen builds only
        return Path(sys.executable).resolve().parent
    if sys.platform == "win32":  # pragma: no cover - Windows only
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "LOKI" / "bin"
    data_home = os.environ.get("XDG_DATA_HOME")
    if data_home:
        return Path(data_home) / "loki" / "bin"
    return Path.home() / ".local" / "share" / "loki" / "bin"


def _read_windows_user_path() -> str:  # pragma: no cover - Windows only
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
        try:
            value, _ = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            return ""
    return str(value or "")


def _write_windows_user_path(value: str) -> None:  # pragma: no cover - Windows only
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, value)
    _broadcast_environment_change()


def _broadcast_environment_change() -> None:  # pragma: no cover - Windows only
    """Tell Explorer to re-read the environment so new shells see the change."""
    try:
        import ctypes

        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        result = ctypes.c_long()
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST,
            WM_SETTINGCHANGE,
            0,
            ctypes.c_wchar_p("Environment"),
            SMTO_ABORTIFHUNG,
            5000,
            ctypes.byref(result),
        )
    except Exception:  # pragma: no cover - best effort only
        pass


def _split_path(value: str) -> List[str]:
    return [part for part in (value or "").split(os.pathsep) if part.strip()]


def path_state(directory: Optional[Path] = None) -> Dict[str, Any]:
    """Report whether ``directory`` is on PATH for this process and for new shells."""
    directory = Path(directory) if directory else default_launcher_dir()
    target = str(directory)
    current_parts = _split_path(os.environ.get("PATH", ""))
    on_current = any(Path(part).resolve() == directory.resolve() for part in current_parts if part)

    persisted: Optional[bool] = None
    persisted_value: Optional[str] = None
    if sys.platform == "win32":  # pragma: no cover - Windows only
        try:
            persisted_value = _read_windows_user_path()
            persisted = any(
                Path(p.strip('"')).resolve() == directory.resolve()
                for p in _split_path(persisted_value)
            )
        except Exception:
            persisted = None
    else:
        persisted = on_current

    return {
        "directory": target,
        "exists": directory.exists(),
        "on_current_path": on_current,
        "persisted": persisted,
        "file_on_path": shutil.which("loki"),
        "hint": _hint_text(directory, on_current),
    }


def _hint_text(directory: Path, on_current: bool) -> str:
    if on_current:
        return ""
    if sys.platform == "win32":  # pragma: no cover - Windows only
        return WINDOWS_PATH_HINT.format(directory=directory)
    return POSIX_PATH_HINT.format(directory=directory)


def add_to_path(
    directory: Optional[Path] = None,
    confirm: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Add ``directory`` to the *user* PATH.

    ``confirm=False`` returns the plan and changes nothing.
    """
    directory = Path(directory) if directory else default_launcher_dir()
    state = path_state(directory)
    result: Dict[str, Any] = {
        "directory": str(directory),
        "already_present": bool(state["persisted"]),
        "changed": False,
        "dry_run": dry_run or not confirm,
        "previous": None,
    }
    if state["persisted"]:
        result["hint"] = state["hint"]
        return result
    if dry_run or not confirm:
        result["hint"] = _hint_text(directory, False)
        result["action"] = f"add {directory} to the user PATH"
        return result

    if sys.platform == "win32":  # pragma: no cover - Windows only
        previous = _read_windows_user_path()
        new_value = (previous + ";" + str(directory)) if previous else str(directory)
        _write_windows_user_path(new_value)
        result.update({"changed": True, "previous": previous, "value": new_value})
    else:
        # POSIX: create a profile snippet instead of rewriting the user's shell rc.
        profile_dir = Path.home() / ".config" / "loki"
        profile_dir.mkdir(parents=True, exist_ok=True)
        snippet = profile_dir / "path.sh"
        line = f'case ":$PATH:" in *":{directory}:"*) ;; *) export PATH="$PATH:{directory}" ;; esac\n'
        snippet.write_text(line, encoding="utf-8")
        result.update({"changed": True, "value": str(snippet), "snippet": line})

    os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + str(directory)
    result["hint"] = _hint_text(directory, False)
    result["on_current_path"] = True
    return result


def remove_from_path(directory: Optional[Path] = None, confirm: bool = False) -> Dict[str, Any]:
    """Remove ``directory`` from the user PATH (used by the uninstaller)."""
    directory = Path(directory) if directory else default_launcher_dir()
    result: Dict[str, Any] = {"directory": str(directory), "changed": False, "dry_run": not confirm}
    if sys.platform == "win32":  # pragma: no cover - Windows only
        try:
            previous = _read_windows_user_path()
        except Exception:
            return result
        parts = [p for p in _split_path(previous) if Path(p.strip('"')).resolve() != directory.resolve()]
        if len(parts) == len(_split_path(previous)):
            return result
        if not confirm:
            result["action"] = f"remove {directory} from the user PATH"
            return result
        _write_windows_user_path(";".join(parts))
        result.update({"changed": True, "previous": previous, "value": ";".join(parts)})
        return result

    snippet = Path.home() / ".config" / "loki" / "path.sh"
    if snippet.exists():
        if not confirm:
            result["action"] = f"delete {snippet}"
            return result
        snippet.unlink()
        result["changed"] = True
    return result


def refresh_instruction(directory: Optional[Path] = None) -> str:
    directory = Path(directory) if directory else default_launcher_dir()
    if sys.platform == "win32":  # pragma: no cover - Windows only
        return WINDOWS_PATH_HINT.format(directory=directory)
    return POSIX_PATH_HINT.format(directory=directory)


def write_launcher(directory: Optional[Path] = None) -> Dict[str, Any]:
    """Create the ``loki``/``loki.cmd`` shims that call the installed package."""
    directory = Path(directory) if directory else default_launcher_dir()
    directory.mkdir(parents=True, exist_ok=True)
    python = sys.executable or "python"
    written: List[str] = []
    if sys.platform == "win32":  # pragma: no cover - Windows only
        cmd = directory / "loki.cmd"
        cmd.write_text(
            "@echo off\r\n"
            "rem LOKI launcher (generated by the LOKI installer)\r\n"
            f'"{python}" -m loki %*\r\n',
            encoding="utf-8",
        )
        written.append(str(cmd))
        ps1 = directory / "loki.ps1"
        ps1.write_text(
            "# LOKI launcher (generated by the LOKI installer)\r\n"
            f'& "{python}" -m loki @args\r\n'
            "exit $LASTEXITCODE\r\n",
            encoding="utf-8",
        )
        written.append(str(ps1))
    else:
        shim = directory / "loki"
        shim.write_text(
            "#!/bin/sh\n"
            "# LOKI launcher (generated by the LOKI installer)\n"
            f'exec "{python}" -m loki "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)
        written.append(str(shim))
    return {"directory": str(directory), "written": written}


def which_loki() -> Optional[str]:
    return shutil.which("loki") or shutil.which("loki.cmd")


def shell_that_started_us() -> str:
    """Best-effort description of the terminal, used in the CLI banner."""
    if os.environ.get("WT_SESSION"):
        return "Windows Terminal"
    return "PowerShell" if os.environ.get("PSModulePath") else "shell"


def open_new_terminal(directory: Optional[Path] = None) -> Dict[str, Any]:
    """Open a fresh terminal in ``directory`` (Windows convenience)."""
    if sys.platform != "win32":  # pragma: no cover - Windows only
        return {"opened": False, "reason": "only available on Windows"}
    target = str(directory or Path.home())
    for candidate in ("wt", "powershell", "cmd"):
        exe = shutil.which(candidate)
        if not exe:
            continue
        try:
            subprocess.Popen([exe], cwd=target, close_fds=True)  # noqa: S603 - fixed argv
            return {"opened": True, "terminal": candidate}
        except OSError:
            continue
    return {"opened": False, "reason": "no terminal found"}


__all__ = [
    "default_launcher_dir",
    "path_state",
    "add_to_path",
    "remove_from_path",
    "refresh_instruction",
    "write_launcher",
    "which_loki",
    "open_new_terminal",
    "shell_that_started_us",
    "WINDOWS_PATH_HINT",
    "POSIX_PATH_HINT",
]
