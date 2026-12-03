from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication

from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.themes import BOARD_PRESETS, load_appearance
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import SettingsRepository


def test_main_window_builds_all_seven_pages(qtbot, tmp_path) -> None:
    with Database(tmp_path / "gui.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)

        assert window.page_stack.count() == 7
        assert window.navigation.count() == 7
        labels = [window.navigation.item(i).text() for i in range(window.navigation.count())]
        assert "Games Import" in labels
        assert "Lichess Import" not in labels
        # Badges live inside the pages, not beside the sidebar nav items.
        assert window.navigation.item(1).icon().isNull()
        assert window.navigation.item(2).icon().isNull()
        assert window.page_stack.currentWidget() is window.analysis_page
        window.show()
        qtbot.waitExposed(window)
        window.grab()


def test_saving_appearance_updates_every_board_live(qtbot, tmp_path) -> None:
    with Database(tmp_path / "live-appearance.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        settings = window.settings_page
        settings.app_theme.setCurrentIndex(settings.app_theme.findData("light"))
        settings.board_preset.setCurrentIndex(settings.board_preset.findData("lichess_blue"))

        settings.save_button.click()

        assert window.analysis_page.board_widget.board_theme == BOARD_PRESETS["lichess_blue"]
        assert window.review_page.board.board_theme == BOARD_PRESETS["lichess_blue"]
        assert window.training_page.board.board_theme == BOARD_PRESETS["lichess_blue"]
        assert load_appearance(SettingsRepository(database)).app_theme == "light"
        assert "#f4f4f4" in QApplication.instance().styleSheet()


def test_window_close_waits_for_background_import_and_training(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "closing.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.import_page._running = True
        window.training_page._generating = True
        monkeypatch.setattr(QTimer, "singleShot", lambda *_: None)
        event = QCloseEvent()

        window.closeEvent(event)

        assert not event.isAccepted()
        assert window.import_page.cancel_event.is_set()
        assert window.training_page.cancel_event.is_set()
        window.import_page._running = False
        window.training_page._generating = False
