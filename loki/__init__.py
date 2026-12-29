"""LOKI — universal, model independent personal AI assistant platform.

Importing :mod:`loki` must stay cheap: no discovery, no network, no database.
Application wiring lives in :mod:`loki.core.app`.
"""

from __future__ import annotations

from .version import CODENAME, __version__

__all__ = ["__version__", "CODENAME"]
