"""Shared layout building blocks for the redesigned pages.

The Analysis tab is the visual reference for the application. These helpers
encode the layout decisions that made it work (a dedicated board column, a
sidebar that scrolls independently and cannot be crushed) so the other pages
can reuse the same structure instead of re-implementing it.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QScrollArea, QVBoxLayout, QWidget

# Layout constants shared with the Analysis page so every page lines up.
PAGE_MARGINS = (8, 8, 8, 8)
PAGE_SPACING = 6
SIDEBAR_MIN_WIDTH = 300


def page_root(page: QWidget) -> QVBoxLayout:
    """Return a standard page root layout with the shared margins and spacing."""
    layout = QVBoxLayout(page)
    layout.setContentsMargins(*PAGE_MARGINS)
    layout.setSpacing(PAGE_SPACING)
    return layout


def board_column() -> tuple[QWidget, QVBoxLayout]:
    """A dedicated container for a chessboard.

    The board row is the only stretch item in this column, so surrounding
    status/controls can never steal the board's vertical space and clip it.
    """
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(PAGE_SPACING)
    return widget, layout


def scrollable_sidebar(min_width: int = SIDEBAR_MIN_WIDTH) -> tuple[QScrollArea, QVBoxLayout]:
    """A vertical-scrolling sidebar for secondary information.

    A guaranteed minimum width stops the splitter from crushing the controls,
    and the scroll area keeps fixed-height widgets from clipping the page.
    """
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setFrameShape(QScrollArea.Shape.NoFrame)
    scroll.setMinimumWidth(min_width)
    inner = QWidget()
    layout = QVBoxLayout(inner)
    layout.setContentsMargins(8, 8, 8, 8)
    layout.setSpacing(8)
    scroll.setWidget(inner)
    return scroll, layout


def section_label(text: str) -> QLabel:
    """A section header styled consistently with the Analysis sidebar."""
    label = QLabel(text)
    label.setObjectName("SectionTitle")
    return label
