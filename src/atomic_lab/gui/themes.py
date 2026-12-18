from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from atomic_lab.storage.repositories import SettingsRepository


_COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")


@dataclass(frozen=True)
class BoardTheme:
    light_square: str = "#f0d9b5"
    dark_square: str = "#b58863"
    last_move_square: str = "#f7ec71"
    selected_square: str = "#82b366"
    legal_move: str = "#155c3a"
    best_move: str = "#4ade80"
    coordinate: str = "#5d7448"
    background: str = "#262521"


@dataclass(frozen=True)
class AppPalette:
    background: str
    surface: str
    surface_alt: str
    text: str
    muted: str
    border: str
    accent: str
    selection: str
    good: str
    bad: str


APP_PALETTES = {
    "dark": AppPalette(
        # Atomic Lab brand: deep navy background, pink accent.
        background="#0d101a",
        surface="#151a29",
        surface_alt="#1c2233",
        text="#f3f4fa",
        muted="#a3abc0",
        border="#2d3449",
        accent="#d94f70",
        selection="#3a2233",
        good="#62d68a",
        bad="#ff7b72",
    ),
    "light": AppPalette(
        background="#f4f4f4",
        surface="#ffffff",
        surface_alt="#e8ebef",
        text="#20242a",
        muted="#5f6b7a",
        border="#c4cbd4",
        accent="#c0392b",
        selection="#d6e8f7",
        good="#218739",
        bad="#c62828",
    ),
    "midnight": AppPalette(
        background="#0b1320",
        surface="#111d2e",
        surface_alt="#1c304a",
        text="#e7eef8",
        muted="#8fa5bf",
        border="#2b405c",
        accent="#58a6ff",
        selection="#264f78",
        good="#65d68a",
        bad="#ff7b72",
    ),
    "contrast": AppPalette(
        background="#000000",
        surface="#111111",
        surface_alt="#222222",
        text="#ffffff",
        muted="#d0d0d0",
        border="#888888",
        accent="#ffd400",
        selection="#005fcc",
        good="#00ff66",
        bad="#ff5252",
    ),
}

BOARD_PRESETS = {
    "lichess_brown": BoardTheme(),
    "lichess_blue": BoardTheme(
        light_square="#dee3e6",
        dark_square="#8ca2ad",
        last_move_square="#f7ec71",
        selected_square="#7b9ec9",
        legal_move="#2f6690",
        best_move="#2fbf71",
        coordinate="#546e7a",
        background="#2b2c2f",
    ),
    "green": BoardTheme(
        light_square="#eeeed2",
        dark_square="#769656",
        last_move_square="#f7ec71",
        selected_square="#b3cf76",
        legal_move="#3d6b35",
        best_move="#2fbf71",
        coordinate="#4d653d",
        background="#2b2c2f",
    ),
    "walnut": BoardTheme(
        light_square="#f0d9b5",
        dark_square="#a8794b",
        last_move_square="#f4d35e",
        selected_square="#d4a373",
        legal_move="#6b3e26",
        best_move="#43aa8b",
        coordinate="#6b4f3a",
        background="#241d18",
    ),
    "slate": BoardTheme(
        light_square="#dce3ea",
        dark_square="#7d8da1",
        last_move_square="#ffe08a",
        selected_square="#88b7d6",
        legal_move="#39566f",
        best_move="#35b779",
        coordinate="#4b5b6b",
        background="#20262e",
    ),
}


@dataclass(frozen=True)
class AppearanceSettings:
    app_theme: str = "dark"
    board_preset: str = "lichess_brown"
    board_theme: BoardTheme = field(default_factory=BoardTheme)
    accent: str = "#3d83c5"
    show_coordinates: bool = True
    show_legal_moves: bool = True
    piece_set: str = "cburnett"

    @classmethod
    def default(cls) -> AppearanceSettings:
        return cls()


def is_valid_color(value: object) -> bool:
    return isinstance(value, str) and _COLOR_PATTERN.fullmatch(value) is not None


def _board_theme_from_value(value: object) -> BoardTheme | None:
    if not isinstance(value, dict):
        return None
    defaults = asdict(BoardTheme())
    values: dict[str, str] = {}
    for key, default in defaults.items():
        candidate = value.get(key, default)
        if not is_valid_color(candidate):
            return None
        values[key] = candidate
    return BoardTheme(**values)


def load_appearance(repository: SettingsRepository) -> AppearanceSettings:
    defaults = AppearanceSettings.default()
    raw = repository.get("appearance")
    if not isinstance(raw, dict):
        return defaults

    app_theme = raw.get("app_theme", defaults.app_theme)
    if app_theme not in APP_PALETTES:
        app_theme = defaults.app_theme

    board_preset = raw.get("board_preset", defaults.board_preset)
    if board_preset != "custom" and board_preset not in BOARD_PRESETS:
        board_preset = defaults.board_preset
    if board_preset == "custom":
        board_theme = _board_theme_from_value(raw.get("board_theme")) or defaults.board_theme
    else:
        board_theme = BOARD_PRESETS[board_preset]

    accent = raw.get("accent", defaults.accent)
    if not is_valid_color(accent):
        accent = defaults.accent

    show_coordinates = raw.get("show_coordinates", defaults.show_coordinates)
    if not isinstance(show_coordinates, bool):
        show_coordinates = defaults.show_coordinates
    show_legal_moves = raw.get("show_legal_moves", defaults.show_legal_moves)
    if not isinstance(show_legal_moves, bool):
        show_legal_moves = defaults.show_legal_moves

    piece_set = raw.get("piece_set", defaults.piece_set)
    if piece_set not in {"unicode", "cburnett"}:
        piece_set = defaults.piece_set

    return AppearanceSettings(
        app_theme=app_theme,
        board_preset=board_preset,
        board_theme=board_theme,
        accent=accent,
        show_coordinates=show_coordinates,
        show_legal_moves=show_legal_moves,
        piece_set=piece_set,
    )


def save_appearance(repository: SettingsRepository, appearance: AppearanceSettings) -> None:
    repository.set("appearance", asdict(appearance))


def build_stylesheet(app_theme: str = "dark", accent: str | None = None) -> str:
    palette = APP_PALETTES.get(app_theme, APP_PALETTES["dark"])
    resolved_accent = accent if is_valid_color(accent) else palette.accent
    return f"""
QWidget {{
    background-color: {palette.background};
    color: {palette.text};
    font-family: "Segoe UI";
    font-size: 13px;
}}
QMainWindow, QDialog {{
    background-color: {palette.background};
}}
QListWidget, QTableWidget, QTextEdit, QPlainTextEdit {{
    background-color: {palette.surface};
    border: 1px solid {palette.border};
    border-radius: 6px;
    selection-background-color: {palette.selection};
}}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background-color: {palette.surface};
    border: 1px solid {palette.border};
    border-radius: 5px;
    padding: 5px;
    min-height: 20px;
}}
QPushButton {{
    background-color: {palette.surface_alt};
    border: 1px solid {palette.border};
    border-radius: 5px;
    padding: 7px 12px;
}}
QPushButton:hover {{
    background-color: {resolved_accent};
    color: #ffffff;
}}
QPushButton:disabled {{
    background-color: {palette.surface};
    color: {palette.muted};
    border-color: {palette.border};
}}
QLabel#Title {{
    font-size: 22px;
    font-weight: 600;
}}
QLabel#SectionTitle {{
    font-size: 16px;
    font-weight: 600;
}}
QLabel#Muted {{
    color: {palette.muted};
}}
QLabel#Good {{
    color: {palette.good};
}}
QLabel#Bad {{
    color: {palette.bad};
}}
QProgressBar {{
    background-color: {palette.surface};
    border: 1px solid {palette.border};
    border-radius: 5px;
    text-align: center;
}}
QProgressBar::chunk {{
    background-color: {resolved_accent};
    border-radius: 4px;
}}
QSplitter::handle {{
    background-color: {palette.border};
}}
QScrollBar:vertical {{
    background: transparent;
    width: 12px;
    margin: 0;
    border: none;
}}
QScrollBar::handle:vertical {{
    background: {palette.border};
    border-radius: 5px;
    min-height: 30px;
}}
QScrollBar::handle:vertical:hover {{
    background: {resolved_accent};
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 12px;
    margin: 0;
    border: none;
}}
QScrollBar::handle:horizontal {{
    background: {palette.border};
    border-radius: 5px;
    min-width: 30px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {resolved_accent};
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    width: 0;
    height: 0;
    border: none;
    background: none;
}}
QScrollBar::add-page, QScrollBar::sub-page {{
    background: none;
}}
QTabWidget::pane {{
    border: 1px solid {palette.border};
    border-radius: 6px;
}}
QSlider::groove:horizontal {{
    border: none;
    height: 6px;
    background: {palette.border};
    border-radius: 3px;
}}
QSlider::sub-page:horizontal {{
    background: {resolved_accent};
    border-radius: 3px;
}}
QSlider::handle:horizontal {{
    background: {resolved_accent};
    border: 2px solid {palette.surface};
    width: 14px;
    height: 14px;
    margin: -4px 0;
    border-radius: 7px;
}}
QFrame#Panel {{
    background-color: {palette.surface};
    border: 1px solid {palette.border};
    border-radius: 13px;
}}
QLabel#PanelTitle {{
    color: {palette.text};
    font-size: 15px;
    font-weight: 700;
}}
QLabel#PageTitle {{
    color: {palette.text};
    font-size: 22px;
    font-weight: 600;
}}
QLabel#PageSubtitle {{
    color: {palette.muted};
    font-size: 12px;
}}
QPushButton#PrimaryButton {{
    background-color: {resolved_accent};
    color: #ffffff;
    border: none;
    border-radius: 9px;
    padding: 8px 16px;
    font-weight: 700;
}}
QPushButton#PrimaryButton:hover {{
    background-color: #ed6385;
}}
QPushButton#PrimaryButton:disabled {{
    background-color: #3a2233;
    color: #737b8c;
}}
QPushButton#SecondaryButton {{
    background-color: {palette.surface_alt};
    color: {palette.text};
    border: 1px solid {palette.border};
    border-radius: 9px;
    padding: 7px 14px;
}}
QPushButton#SecondaryButton:hover {{
    border-color: {resolved_accent};
}}
QPushButton#SecondaryButton:disabled {{
    background-color: {palette.surface};
    color: {palette.muted};
}}
QLabel#StatusBadge {{
    background-color: {palette.surface_alt};
    color: {palette.text};
    border: 1px solid {palette.border};
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 600;
}}
QLabel#StatusBadgeGood {{
    background-color: rgba(98, 214, 138, 22);
    color: {palette.good};
    border: 1px solid rgba(98, 214, 138, 60);
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 600;
}}
QLabel#StatusBadgeBad {{
    background-color: rgba(255, 123, 114, 22);
    color: {palette.bad};
    border: 1px solid rgba(255, 123, 114, 60);
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 600;
}}
QLabel#EvalScore {{
    color: {palette.text};
    font-size: 28px;
    font-weight: 750;
}}
QLabel#MoveNumber {{
    color: {palette.muted};
    font-size: 12px;
    font-weight: 600;
}}
QTabWidget::pane {{
    border: 1px solid {palette.border};
    border-radius: 10px;
    top: -1px;
}}
QTabBar::tab {{
    background: transparent;
    color: {palette.muted};
    border: none;
    padding: 8px 16px;
    font-weight: 600;
}}
QTabBar::tab:selected {{
    color: {resolved_accent};
    border-bottom: 2px solid {resolved_accent};
}}
QTabBar::tab:hover {{
    color: {palette.text};
}}
QCheckBox {{
    color: {palette.text};
    spacing: 8px;
}}
QCheckBox::indicator {{
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid {palette.border};
    background: {palette.surface};
}}
QCheckBox::indicator:checked {{
    background: {resolved_accent};
    border-color: {resolved_accent};
}}
"""
