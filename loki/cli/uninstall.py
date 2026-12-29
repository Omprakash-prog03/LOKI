"""Uninstall workflow shared by ``loki uninstall`` and the Windows uninstaller.

The default is *always* "keep user data": conversations, memories, settings,
logs and downloaded models stay on disk so a reinstall continues where the user
left off.  Removing data requires an explicit flag **and** a confirmation.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..logging_setup import get_logger
from ..paths import LokiPaths, loki_paths
from .pathenv import default_launcher_dir, remove_from_path

log = get_logger("cli.uninstall")

START_MENU_DIRS = (
    "%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\LOKI",
    "%PROGRAMDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\LOKI",
)


def _program_dir() -> Optional[Path]:
    """Directory the application itself is installed in (frozen builds only)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return None


def _start_menu_dirs() -> List[Path]:
    found: List[Path] = []
    if sys.platform != "win32":  # pragma: no cover - Windows only
        return found
    for template in START_MENU_DIRS:  # pragma: no cover - Windows only
        expanded = os.path.expandvars(template)
        if "%" in expanded:  # environment variable missing
            continue
        path = Path(expanded)
        if path.exists():
            found.append(path)
    return found


def plan(paths: Optional[LokiPaths] = None, remove_data: bool = False) -> Dict[str, Any]:
    """Describe exactly what an uninstall would do.  Changes nothing."""
    paths = paths or loki_paths()
    program_dir = _program_dir()
    launcher_dir = default_launcher_dir()
    data_items: List[str] = []
    if paths.root.exists():
        for entry in sorted(paths.root.iterdir()):
            data_items.append(str(entry))
    return {
        "engine": "stop the LOKI engine (if running)",
        "path_entry": str(launcher_dir),
        "launcher_files": [str(p) for p in launcher_dir.glob("*")] if launcher_dir.exists() else [],
        "shortcuts": [str(p) for p in _start_menu_dirs()],
        "program_dir": str(program_dir) if program_dir else None,
        "data_dir": str(paths.root),
        "data_items": data_items,
        "data_removed": bool(remove_data),
        "data_preserved": [] if remove_data else data_items,
    }


def run(
    paths: Optional[LokiPaths] = None,
    confirm: bool = False,
    remove_data: bool = False,
    dry_run: bool = False,
    echo: Callable[[str], None] = print,
) -> Dict[str, Any]:
    """Perform the uninstall.  ``confirm=False`` only reports the plan."""
    paths = paths or loki_paths()
    report = plan(paths, remove_data=remove_data)
    if dry_run or not confirm:
        report["performed"] = False
        echo("Uninstall plan (nothing has been changed):")
        echo(f"  stop engine            {'yes' if True else ''}")
        echo(f"  remove PATH entry      {report['path_entry']}")
        echo(f"  remove launcher files  {len(report['launcher_files'])}")
        echo(f"  remove shortcuts       {len(report['shortcuts'])}")
        echo(f"  remove program files   {report['program_dir'] or '(run from a source checkout — nothing to remove)'}")
        echo(f"  user data              {'REMOVE ' + report['data_dir'] if remove_data else 'KEEP ' + report['data_dir']}")
        return report

    from ..daemon import stop_engine

    stop = stop_engine(paths)
    report["engine"] = stop
    echo(f"engine:  {'stopped' if stop.get('stopped') else stop.get('reason')}")

    path_result = remove_from_path(default_launcher_dir(), confirm=True)
    report["path"] = path_result
    echo(f"PATH:    {'updated' if path_result.get('changed') else 'unchanged'}")

    removed_shortcuts = 0
    for directory in _start_menu_dirs():  # pragma: no cover - Windows only
        try:
            shutil.rmtree(directory)
            removed_shortcuts += 1
        except OSError:
            log.debug("could not remove %s", directory, exc_info=True)
    report["shortcuts_removed"] = removed_shortcuts
    echo(f"shortcuts: {removed_shortcuts} removed")

    launcher_dir = default_launcher_dir()
    if launcher_dir.exists():
        try:
            shutil.rmtree(launcher_dir)
            report["launcher_removed"] = True
        except OSError as exc:
            report["launcher_removed"] = False
            report["launcher_error"] = str(exc)
    echo(f"launchers: {'removed' if report.get('launcher_removed') else 'kept'}")

    if remove_data and paths.root.exists():
        errors: List[str] = []
        for entry in sorted(paths.root.iterdir()):
            try:
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            except OSError as exc:
                errors.append(f"{entry}: {exc}")
        report["data_removed"] = True
        report["data_errors"] = errors
        echo(f"data:    removed {paths.root}" + (f" ({len(errors)} problem(s))" if errors else ""))
    else:
        report["data_preserved"] = report["data_items"]
        echo(f"data:    kept {paths.root}")

    report["performed"] = True
    return report


__all__ = ["plan", "run"]
