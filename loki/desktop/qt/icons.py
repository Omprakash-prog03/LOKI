"""Application icon loading (with a painted fallback so it can never be blank)."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

_ICON_CACHE: dict = {}


def assets_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "assets"


def icon_path() -> Optional[Path]:
    for name in ("loki.ico", "loki-512.png"):
        candidate = assets_dir() / name
        if candidate.is_file():
            return candidate
    return None


def app_icon():
    """Return a ``QIcon`` for the application, tray and window title bar."""
    from PySide6.QtGui import QIcon, QPixmap, QPainter, QColor, QPolygonF
    from PySide6.QtCore import QPointF

    if "icon" in _ICON_CACHE:
        return _ICON_CACHE["icon"]

    path = icon_path()
    if path is not None:
        icon = QIcon(str(path))
        if not icon.isNull():
            _ICON_CACHE["icon"] = icon
            return icon

    # Fallback: paint a simple angular rune so the window still has branding.
    pixmap = QPixmap(256, 256)
    pixmap.fill(QColor("#070b10"))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setPen(QColor("#39e0c8"))
    from PySide6.QtGui import QPen

    pen = QPen(QColor("#39e0c8"))
    pen.setWidth(10)
    painter.setPen(pen)
    polygon = QPolygonF(
        [
            QPointF(128, 34),
            QPointF(206, 92),
            QPointF(176, 214),
            QPointF(128, 180),
            QPointF(80, 214),
            QPointF(50, 92),
        ]
    )
    painter.drawPolygon(polygon)
    painter.end()
    icon = QIcon(pixmap)
    _ICON_CACHE["icon"] = icon
    return icon


def icon_for(state: str):
    """Tray icon variant: the same artwork (state is conveyed by the tooltip)."""
    return app_icon()


__all__ = ["app_icon", "icon_for", "icon_path", "assets_dir"]
