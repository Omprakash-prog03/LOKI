"""Logging configuration for LOKI (console + rotating file)."""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from typing import Optional

from .paths import LokiPaths

LOGGER_NAME = "loki"
_CONFIGURED = False


class _RedactingFilter(logging.Filter):
    """Strip obvious secrets from log records."""

    _MARKERS = ("api_key", "apikey", "authorization", "token", "secret", "password")

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover
            return True
        lowered = message.lower()
        for marker in self._MARKERS:
            idx = lowered.find(marker)
            if idx == -1:
                continue
            # Keep the marker, redact everything after the separator.
            tail = message[idx:]
            for sep in (":", "="):
                if sep in tail:
                    prefix = message[: idx + len(marker)]
                    record.msg = prefix + sep + " <redacted>"
                    record.args = ()
                    break
        return True


def configure_logging(paths: LokiPaths, level: Optional[str] = None) -> logging.Logger:
    global _CONFIGURED
    logger = logging.getLogger(LOGGER_NAME)
    if _CONFIGURED:
        return logger
    resolved = (level or os.environ.get("LOKI_LOG_LEVEL") or "INFO").upper()
    logger.setLevel(getattr(logging, resolved, logging.INFO))
    logger.propagate = False

    formatter = logging.Formatter(
        fmt="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    redactor = _RedactingFilter()

    console = logging.StreamHandler(stream=sys.stderr)
    console.setFormatter(formatter)
    console.addFilter(redactor)
    logger.addHandler(console)

    try:
        paths.log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            paths.main_log, maxBytes=4 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        logger.addHandler(file_handler)
    except OSError:  # pragma: no cover - read only install
        logger.warning("Could not open log file, continuing with console logging only")

    _CONFIGURED = True
    return logger


def get_logger(name: str) -> logging.Logger:
    if name == LOGGER_NAME or name.startswith(LOGGER_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{LOGGER_NAME}.{name}")


def reset_logging() -> None:
    """Test helper: detach handlers so a fresh LOKI_HOME can be used."""
    global _CONFIGURED
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        try:
            handler.close()
        except Exception:  # pragma: no cover
            pass
        logger.removeHandler(handler)
    _CONFIGURED = False


__all__ = ["configure_logging", "get_logger", "reset_logging", "LOGGER_NAME"]
