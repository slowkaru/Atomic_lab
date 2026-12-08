"""Centralized design tokens for the Atomic Lab GUI.

This module holds the brand palette, spacing, typography, radius and state
tokens shared by every page. Pages that need a distinctive look (e.g. the
Home dashboard) may still scope overrides, but the defaults defined here are
the single source of truth so Analysis, Training, Game Review, Statistics and
Games Import all feel like one application.
"""

from __future__ import annotations

# --- Brand palette ---------------------------------------------------------
PINK = "#d94f70"
TEAL = "#39c5bb"
YELLOW = "#ffd21f"

# Deep navy / charcoal backgrounds
BG = "#0d101a"
PANEL = "#151a29"
PANEL_ALT = "#1c2233"
PANEL_HOVER = "#232a3d"

BORDER = "#2d3449"
BORDER_STRONG = "#3d4660"

TEXT = "#f3f4fa"
MUTED = "#a3abc0"
MUTED_DIM = "#7a8399"

# Semantic colors
GOOD = "#62d68a"
BAD = "#ff7b72"
WARNING = "#ed9b4b"
INFO = "#58a6ff"

# Move classification colors (mirrors gui.theme.CLASSIFICATION_COLORS)
CLASSIFICATION_BEST = GOOD
CLASSIFICATION_GOOD = "#9bd68a"
CLASSIFICATION_INACCURACY = "#e8c55b"
CLASSIFICATION_MISTAKE = WARNING
CLASSIFICATION_BLUNDER = BAD

# --- Spacing ---------------------------------------------------------------
PAGE_MARGIN = 8
PAGE_SPACING = 6
PANEL_PADDING_X = 14
PANEL_PADDING_Y = 12
PANEL_SPACING = 10
CONTENT_SPACING = 8
TOOLBAR_SPACING = 6

# --- Radii -----------------------------------------------------------------
RADIUS_SM = 6
RADIUS_MD = 9
RADIUS_LG = 13
RADIUS_PILL = 999

# --- Typography ------------------------------------------------------------
FONT_FAMILY = "Segoe UI"
FONT_SIZE_BASE = 13
FONT_SIZE_SM = 11.5
FONT_SIZE_MD = 13
FONT_SIZE_LG = 15
FONT_SIZE_XL = 20
FONT_SIZE_2XL = 27

FONT_WEIGHT_REGULAR = 400
FONT_WEIGHT_MEDIUM = 550
FONT_WEIGHT_SEMIBOLD = 650
FONT_WEIGHT_BOLD = 750

# --- Widget heights --------------------------------------------------------
BUTTON_HEIGHT = 30
INPUT_HEIGHT = 28
DROPDOWN_HEIGHT = 28

# --- Component object names ------------------------------------------------
# These are the QSS object names used by the shared stylesheet. Keeping them
# in one place prevents typos across pages.
OBJ_PANEL = "Panel"
OBJ_PANEL_TITLE = "PanelTitle"
OBJ_PAGE_TITLE = "PageTitle"
OBJ_PAGE_SUBTITLE = "PageSubtitle"
OBJ_PRIMARY_BUTTON = "PrimaryButton"
OBJ_SECONDARY_BUTTON = "SecondaryButton"
OBJ_GHOST_BUTTON = "GhostButton"
OBJ_STATUS_BADGE = "StatusBadge"
OBJ_STATUS_BADGE_GOOD = "StatusBadgeGood"
OBJ_STATUS_BADGE_BAD = "StatusBadgeBad"
OBJ_MUTED = "Muted"
OBJ_EVAL_SCORE = "EvalScore"
OBJ_MOVE_NUMBER = "MoveNumber"
