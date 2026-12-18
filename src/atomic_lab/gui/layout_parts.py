"""Shared layout building blocks for the redesigned pages.

The Analysis tab is the visual reference for the application. These helpers
encode the layout decisions that made it work (a dedicated board column, a
sidebar that scrolls independently and cannot be crushed, reusable panels,
page headers and status badges) so the other pages can reuse the same
structure instead of re-implementing it.
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.gui.design_tokens import (
    BORDER,
    FONT_WEIGHT_SEMIBOLD,
    OBJ_MUTED,
    OBJ_PANEL,
    OBJ_PANEL_TITLE,
    OBJ_PAGE_SUBTITLE,
    OBJ_PAGE_TITLE,
    OBJ_PRIMARY_BUTTON,
    OBJ_SECONDARY_BUTTON,
    OBJ_STATUS_BADGE,
    OBJ_STATUS_BADGE_BAD,
    OBJ_STATUS_BADGE_GOOD,
    PANEL_PADDING_X,
    PANEL_PADDING_Y,
    PANEL_SPACING,
    RADIUS_LG,
)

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


def page_header(title: str, subtitle: str = "") -> tuple[QWidget, QHBoxLayout]:
    """A compact page header with a title and optional subtitle.

    Returns (container, layout) so callers can append toolbar controls to the
    right side while keeping the title pinned to the left.
    """
    container = QWidget()
    layout = QHBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)

    text_layout = QVBoxLayout()
    text_layout.setSpacing(2)
    title_label = QLabel(title)
    title_label.setObjectName(OBJ_PAGE_TITLE)
    text_layout.addWidget(title_label)
    if subtitle:
        sub_label = QLabel(subtitle)
        sub_label.setObjectName(OBJ_PAGE_SUBTITLE)
        text_layout.addWidget(sub_label)
    layout.addLayout(text_layout, 0)
    layout.addStretch(1)
    return container, layout


def content_panel(title: str, parent: QWidget | None = None) -> tuple[QFrame, QVBoxLayout]:
    """A bordered, rounded content panel with a title.

    Mirrors the Home dashboard ``DashboardPanel`` look so every page shares the
    same card language. Returns (frame, inner_layout).
    """
    frame = QFrame(parent)
    frame.setObjectName(OBJ_PANEL)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(PANEL_PADDING_X, PANEL_PADDING_Y, PANEL_PADDING_X, PANEL_PADDING_Y)
    layout.setSpacing(PANEL_SPACING)
    title_label = QLabel(title)
    title_label.setObjectName(OBJ_PANEL_TITLE)
    layout.addWidget(title_label)
    return frame, layout


def panel_header(
    title: str,
    parent: QWidget | None = None,
    action_text: str | None = None,
    action: Callable[[], None] | None = None,
) -> tuple[QFrame, QVBoxLayout]:
    """A content panel whose title row can carry a trailing action link."""
    frame = QFrame(parent)
    frame.setObjectName(OBJ_PANEL)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(PANEL_PADDING_X, PANEL_PADDING_Y, PANEL_PADDING_X, PANEL_PADDING_Y)
    layout.setSpacing(PANEL_SPACING)
    header = QHBoxLayout()
    header.setSpacing(8)
    title_label = QLabel(title)
    title_label.setObjectName(OBJ_PANEL_TITLE)
    header.addWidget(title_label, 1)
    if action_text and action is not None:
        link = QPushButton(action_text)
        link.setCursor(Qt.CursorShape.PointingHandCursor)
        link.clicked.connect(action)
        header.addWidget(link, 0, Qt.AlignmentFlag.AlignRight)
    layout.addLayout(header)
    return frame, layout


def status_badge(text: str, state: str = "neutral") -> QLabel:
    """A small inline status pill.

    ``state`` is one of ``"neutral"``, ``"good"`` or ``"bad"`` and selects the
    badge's object name (and therefore its QSS colour).
    """
    label = QLabel(text)
    name = {
        "good": OBJ_STATUS_BADGE_GOOD,
        "bad": OBJ_STATUS_BADGE_BAD,
    }.get(state, OBJ_STATUS_BADGE)
    label.setObjectName(name)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    return label


def muted(text: str) -> QLabel:
    """A label styled with the muted text colour."""
    label = QLabel(text)
    label.setObjectName(OBJ_MUTED)
    return label


def primary_button(text: str) -> QPushButton:
    """A prominent action button (brand accent fill)."""
    button = QPushButton(text)
    button.setObjectName(OBJ_PRIMARY_BUTTON)
    return button


def secondary_button(text: str) -> QPushButton:
    """A secondary action button (subtle surface fill)."""
    button = QPushButton(text)
    button.setObjectName(OBJ_SECONDARY_BUTTON)
    return button
