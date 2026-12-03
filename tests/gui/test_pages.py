from __future__ import annotations

import chess

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.gui.database_page import DatabasePage
from atomic_lab.gui.settings_page import SettingsPage
from atomic_lab.gui.themes import load_appearance
from atomic_lab.gui.training_page import TrainingPage
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, MoveRepository, SettingsRepository


class FakeKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


def add_mistake(database: Database) -> None:
    game_id = GameRepository(database).create("W", "B", "*", chess.STARTING_FEN, "", "test")
    MoveRepository(database).add(
        game_id,
        1,
        chess.STARTING_FEN,
        "d2d4",
        "d4",
        "e2e4",
        20,
        -100,
        120,
        [{"multipv": 1, "score_white_cp": 20, "pv": ["e2e4"]}],
        "Engine facts",
        "mistake",
        "king_explosion_risk",
    )


def test_settings_page_saves_configuration_without_exposing_key(qtbot, tmp_path) -> None:
    backend = FakeKeyring()
    with Database(tmp_path / "settings.db") as database:
        database.migrate()
        page = SettingsPage(database, CredentialStore(backend))
        qtbot.addWidget(page)
        page.provider.setCurrentText("gemini")
        page.model.setText("gemini-test")
        page.api_key.setText("secret")
        page.save_button.click()

        assert SettingsRepository(database).get("ai.provider") == "gemini"
        assert SettingsRepository(database).get("ai.model") == "gemini-test"
        assert page.api_key.text() == ""
        assert backend.values[("AtomicLab", "gemini-api-key")] == "secret"


def test_training_page_generates_and_answers_quiz(qtbot, tmp_path) -> None:
    with Database(tmp_path / "training.db") as database:
        database.migrate()
        add_mistake(database)
        page = TrainingPage(database)
        qtbot.addWidget(page)
        page.generate_button.click()

        assert page.current_quiz is not None
        page._answer("e2e4")

        assert page.answered is True
        assert "Correct" in page.prompt.text()
        assert "Attempts: 1" in page.stats_label.text()


def test_training_page_exposes_lichess_mode(qtbot, tmp_path) -> None:
    with Database(tmp_path / "lichess-training.db") as database:
        database.migrate()
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)

        assert "lichess" in [page.mode.itemText(i) for i in range(page.mode.count())]


def test_database_page_displays_saved_mistake(qtbot, tmp_path) -> None:
    with Database(tmp_path / "database.db") as database:
        database.migrate()
        add_mistake(database)
        page = DatabasePage(database)
        qtbot.addWidget(page)

        assert page.table.rowCount() == 1
        assert page.table.item(0, 2).text() == "d2d4"
        page._show_detail(0, 0)
        assert "Engine facts" in page.detail.toPlainText()


def test_settings_page_saves_custom_appearance(qtbot, tmp_path) -> None:
    backend = FakeKeyring()
    with Database(tmp_path / "appearance-settings.db") as database:
        database.migrate()
        page = SettingsPage(database, CredentialStore(backend))
        qtbot.addWidget(page)
        page.app_theme.setCurrentIndex(page.app_theme.findData("light"))
        page.board_preset.setCurrentIndex(page.board_preset.findData("custom"))
        page.light_square.setText("#112233")
        page.dark_square.setText("#445566")
        page.accent.setText("#123abc")
        page.piece_set.setCurrentIndex(page.piece_set.findData("cburnett"))
        page.show_coordinates.setChecked(False)
        page.show_legal_moves.setChecked(False)
        page.save_button.click()

        appearance = load_appearance(SettingsRepository(database))
        assert appearance.app_theme == "light"
        assert appearance.board_preset == "custom"
        assert appearance.board_theme.light_square == "#112233"
        assert appearance.board_theme.dark_square == "#445566"
        assert appearance.accent == "#123abc"
        assert appearance.piece_set == "cburnett"
        assert appearance.show_coordinates is False
        assert appearance.show_legal_moves is False
