"""Consent-gated model downloading (see :mod:`loki.download.manager`)."""

from .manager import (
    ConsentRequired,
    DownloadCancelled,
    DownloadError,
    DownloadJob,
    DownloadManager,
    DownloadPlan,
    get_manager,
    reset_managers,
)

__all__ = [
    "DownloadManager",
    "DownloadPlan",
    "DownloadJob",
    "DownloadError",
    "ConsentRequired",
    "DownloadCancelled",
    "get_manager",
    "reset_managers",
]
