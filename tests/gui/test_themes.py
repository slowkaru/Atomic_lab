from __future__ import annotations

import chess
import pytest

from atomic_lab.gui.board_widget import BoardWidget
from atomic_lab.gui.themes import (
    BOARD_PRESETS,
    AppearanceSettings,
    BoardTheme,
    build_stylesheet,
    load_appearance,
    save_appearance,
)
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import SettingsRepository


def test_default_appearance_uses_lichess_brown_board() -> None:
    appearance = AppearanceSettings.default()

    assert appearance.board_preset == "lichess_brown"
    assert appearance.board_theme == BOARD_PRESETS["lichess_brown"]
    assert appearance.board_theme.light_square == "#f0d9b5"
    assert appearance.board_theme.dark_square == "#b58863"


def test_custom_appearance_round_trips_through_settings(tmp_path) -> None:
    theme = BoardTheme(
        light_square="#112233",
        dark_square="#445566",
        last_move_square="#778899",
        selected_square="#aabbcc",
        legal_move="#ddeeff",
        best_move="#00ff88",
        coordinate="#abcdef",
        background="#010203",
    )
    appearance = AppearanceSettings(
        app_theme="light",
        board_preset="custom",
        board_theme=theme,
        accent="#123abc",
        show_coordinates=False,
        show_legal_moves=False,
        piece_set="unicode",
    )
    with Database(tmp_path / "appearance.db") as database:
        database.migrate()
        repository = SettingsRepository(database)
        save_appearance(repository, appearance)

        assert load_appearance(repository) == appearance


def test_invalid_persisted_appearance_falls_back_to_defaults(tmp_path) -> None:
    with Database(tmp_path / "invalid-appearance.db") as database:
        database.migrate()
        repository = SettingsRepository(database)
        repository.set(
            "appearance",
            {
                "app_theme": "unknown",
                "board_preset": "unknown",
                "board_theme": {"light_square": "not-a-color"},
                "accent": "bad",
                "show_coordinates": "yes",
                "show_legal_moves": 0,
                "piece_set": "missing",
            },
        )

        assert load_appearance(repository) == AppearanceSettings.default()


def test_board_widget_renders_custom_square_colors_and_hides_optional_layers(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    theme = BoardTheme(
        light_square="#010203",
        dark_square="#040506",
        coordinate="#abcdef",
    )

    widget.set_appearance(theme, show_coordinates=False, show_legal_moves=False)

    assert widget.square_color(chess.E2).name() == "#010203"
    assert widget.square_color(chess.E3).name() == "#040506"
    assert widget.show_coordinates is False
    assert widget.show_legal_moves is False
    widget.grab()


def test_stylesheet_changes_with_app_theme_and_accent() -> None:
    dark = build_stylesheet("dark", "#3d83c5")
    light = build_stylesheet("light", "#c0392b")

    assert "#151a29" in dark
    assert "#151a29" not in light
    assert "#c0392b" in light
