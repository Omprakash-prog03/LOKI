"""PyInstaller entry point for the native LOKI window (``LOKI.exe``).

Kept deliberately tiny: everything it does is call the package, so a frozen
build and a source checkout run exactly the same code.
"""

from __future__ import annotations

import multiprocessing
import sys


def main() -> int:
    # A frozen Windows GUI app has no console: make sure a crash still lands in
    # the log file instead of vanishing.
    multiprocessing.freeze_support()
    from loki.desktop.main import main as desktop_main

    return int(desktop_main(sys.argv[1:]))


if __name__ == "__main__":
    raise SystemExit(main())
