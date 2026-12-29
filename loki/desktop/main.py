"""Entry point for the native desktop application (``loki-desktop`` / ``loki``)."""

from __future__ import annotations

import sys
from typing import List, Optional

from ..logging_setup import configure_logging, get_logger
from ..paths import loki_paths

log = get_logger("desktop.main")

QT_MISSING_HELP = """\
LOKI's desktop interface needs Qt (PySide6), which is not installed for this Python.

Install it with one of:
  pip install "loki-ai[desktop]"
  pip install PySide6-Essentials

The engine, the CLI and the browser interface work without it:
  loki start          start the engine
  loki status         print status
  loki chat           chat in the terminal
  loki --web          open the browser interface
"""


def _qt_available() -> tuple[bool, str]:
    try:
        import PySide6  # noqa: F401
        from PySide6 import QtWidgets  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - any import failure means "no Qt"
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def main(argv: Optional[List[str]] = None) -> int:
    """Show the desktop application.  Returns a process exit code."""
    args = list(argv if argv is not None else sys.argv[1:])
    paths = loki_paths()
    configure_logging(paths, "INFO")

    ok, detail = _qt_available()
    if not ok:
        print(QT_MISSING_HELP, file=sys.stderr)
        log.error("Qt is unavailable: %s", detail)
        return 4

    from PySide6.QtWidgets import QApplication, QMessageBox

    from .controller import DesktopController
    from .qt.app import DesktopShell

    controller = DesktopController(paths=paths, autostart="--no-autostart" not in args)
    shell = DesktopShell(controller=controller, argv=[sys.argv[0]])
    log.info("Desktop window created (home=%s)", paths.root)
    try:
        return shell.run()
    except Exception as exc:  # pragma: no cover - last-resort user feedback
        log.exception("Desktop application crashed")
        try:
            QMessageBox.critical(None, "LOKI failed to start", f"{type(exc).__name__}: {exc}")
        except Exception:
            pass
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
