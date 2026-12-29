"""Visual identity for the LOKI desktop application.

A dark, high-contrast "control room" look: near-black surfaces, a cyan/teal
accent for live state, amber for degraded, red for failures.  All styling is
plain Qt style sheets — no external assets, no web view.
"""

from __future__ import annotations

ACCENT = "#39e0c8"
ACCENT_DIM = "#1d8f80"
AMBER = "#f3b23c"
RED = "#ff5c6c"
GREEN = "#4ade80"
TEXT = "#e8eef5"
MUTED = "#8698ab"
BG = "#070b10"
SURFACE = "#0d141c"
SURFACE_ALT = "#111a24"
BORDER = "#1d2a36"

STYLESHEET = f"""
* {{
    font-family: "Segoe UI", "Inter", "Noto Sans", system-ui, sans-serif;
    font-size: 13px;
    color: {TEXT};
}}
QWidget#Root {{ background: {BG}; }}
QFrame#Sidebar {{
    background: {SURFACE};
    border-right: 1px solid {BORDER};
}}
QLabel#Brand {{
    font-size: 20px;
    font-weight: 700;
    letter-spacing: 3px;
    color: {TEXT};
}}
QLabel#BrandAccent {{ color: {ACCENT}; font-weight: 700; letter-spacing: 3px; }}
QLabel#Tagline {{ color: {MUTED}; font-size: 11px; letter-spacing: 1px; }}
QLabel#SectionTitle {{
    font-size: 15px;
    font-weight: 600;
    letter-spacing: 1px;
    color: {TEXT};
}}
QLabel#Muted {{ color: {MUTED}; }}
QLabel#Mono {{ font-family: "Cascadia Mono", "Consolas", monospace; color: {MUTED}; }}
QLabel#Value {{ font-size: 15px; font-weight: 600; }}
QLabel#Pill {{
    border-radius: 9px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 1px;
}}
QPushButton#NavButton {{
    text-align: left;
    padding: 11px 14px;
    border: 1px solid transparent;
    border-radius: 9px;
    color: {MUTED};
    background: transparent;
    font-weight: 600;
    letter-spacing: 1px;
}}
QPushButton#NavButton:hover {{ background: {SURFACE_ALT}; color: {TEXT}; }}
QPushButton#NavButton:checked {{
    background: {SURFACE_ALT};
    color: {ACCENT};
    border: 1px solid {BORDER};
}}
QPushButton {{
    background: {SURFACE_ALT};
    border: 1px solid {BORDER};
    border-radius: 9px;
    padding: 8px 14px;
    font-weight: 600;
}}
QPushButton:hover {{ border-color: {ACCENT_DIM}; }}
QPushButton:pressed {{ background: #0a1118; }}
QPushButton:disabled {{ color: #4a5a6a; border-color: #17222c; }}
QPushButton#Primary {{
    background: {ACCENT_DIM};
    border: 1px solid {ACCENT};
    color: #02100d;
}}
QPushButton#Primary:hover {{ background: {ACCENT}; }}
QPushButton#Danger {{ border-color: #4a1f26; color: {RED}; }}
QPushButton#Ghost {{ background: transparent; }}
QPushButton#IconButton {{
    background: transparent;
    border: none;
    padding: 6px;
    font-size: 15px;
}}
QPushButton#IconButton:hover {{ color: {ACCENT}; }}
QFrame#Card {{
    background: {SURFACE};
    border: 1px solid {BORDER};
    border-radius: 14px;
}}
QFrame#CardAccent {{
    background: {SURFACE};
    border: 1px solid {ACCENT_DIM};
    border-radius: 14px;
}}
QFrame#Separator {{ background: {BORDER}; max-height: 1px; }}
QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox {{
    background: #0a1119;
    border: 1px solid {BORDER};
    border-radius: 9px;
    padding: 8px 10px;
    selection-background-color: {ACCENT_DIM};
}}
QLineEdit:focus, QTextEdit:focus, QComboBox:focus {{ border-color: {ACCENT_DIM}; }}
QComboBox::drop-down {{ border: none; width: 18px; }}
QComboBox QAbstractItemView {{
    background: {SURFACE_ALT};
    border: 1px solid {BORDER};
    selection-background-color: {ACCENT_DIM};
}}
QTableWidget {{
    background: {SURFACE};
    border: 1px solid {BORDER};
    border-radius: 12px;
    gridline-color: #16212c;
    selection-background-color: #123a37;
}}
QHeaderView::section {{
    background: {SURFACE_ALT};
    color: {MUTED};
    border: none;
    border-bottom: 1px solid {BORDER};
    padding: 7px;
    font-weight: 700;
    letter-spacing: 1px;
    font-size: 11px;
}}
QTabWidget::pane {{ border: 1px solid {BORDER}; border-radius: 12px; }}
QTabBar::tab {{
    background: transparent;
    color: {MUTED};
    padding: 8px 16px;
    border-bottom: 2px solid transparent;
}}
QTabBar::tab:selected {{ color: {ACCENT}; border-bottom: 2px solid {ACCENT}; }}
QProgressBar {{
    background: #0a1119;
    border: 1px solid {BORDER};
    border-radius: 7px;
    height: 12px;
    text-align: center;
    font-size: 10px;
    color: {MUTED};
}}
QProgressBar::chunk {{ background: {ACCENT_DIM}; border-radius: 6px; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QAbstractScrollArea::viewport {{ background: transparent; }}
QTextEdit, QPlainTextEdit {{ background: #0a1119; }}
QTableView, QTableWidget, QTreeView, QListView {{ background: #0a1119; alternate-background-color: #0d141c; gridline-color: {BORDER}; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #22303d; border-radius: 5px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: #2d4050; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
QCheckBox {{ spacing: 8px; }}
QCheckBox::indicator {{
    width: 16px; height: 16px; border-radius: 4px;
    border: 1px solid {BORDER}; background: #0a1119;
}}
QCheckBox::indicator:checked {{ background: {ACCENT_DIM}; border-color: {ACCENT}; }}
QStatusBar {{ background: {SURFACE}; color: {MUTED}; border-top: 1px solid {BORDER}; }}
QMenu {{ background: {SURFACE_ALT}; border: 1px solid {BORDER}; padding: 6px; }}
QMenu::item {{ padding: 7px 22px; border-radius: 6px; }}
QMenu::item:selected {{ background: {SURFACE}; color: {ACCENT}; }}
QToolTip {{
    background: {SURFACE_ALT};
    color: {TEXT};
    border: 1px solid {BORDER};
    padding: 6px;
}}
QListWidget {{
    background: {SURFACE};
    border: 1px solid {BORDER};
    border-radius: 12px;
}}
QListWidget::item {{ padding: 8px; border-bottom: 1px solid #131e28; }}
QListWidget::item:selected {{ background: #123a37; color: {TEXT}; }}
"""


def pill_style(kind: str) -> str:
    """Background/foreground pair for a status pill."""
    palette = {
        "ok": ("#0f2f28", ACCENT),
        "warn": ("#2f2410", AMBER),
        "bad": ("#2f1218", RED),
        "info": ("#101c28", "#7db8ff"),
        "dim": ("#161f28", MUTED),
    }
    background, foreground = palette.get(kind, palette["dim"])
    return f"background: {background}; color: {foreground};"


def status_kind(status: str) -> str:
    value = (status or "").upper()
    if value in {"OPERATIONAL", "READY", "OK", "ACTIVE", "RUNNING", "PASSED", "COMPLETED"}:
        return "ok"
    if value in {"DEGRADED", "INITIALIZING", "WARNING", "PENDING", "STARTING", "STOPPING", "PULLING", "DOWNLOADING"}:
        return "warn"
    if value in {"OFFLINE", "FAILED", "ERROR", "UNHEALTHY", "CANCELLED"}:
        return "bad"
    return "dim"


__all__ = ["STYLESHEET", "pill_style", "status_kind", "ACCENT", "MUTED", "SURFACE", "BORDER"]
