from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.engine.uci import find_engine
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.gui.database_page import DatabasePage
from atomic_lab.gui.developer_contacts import DeveloperContactsWidget
from atomic_lab.gui.import_page import ImportPage
from atomic_lab.gui.review_page import ReviewPage
from atomic_lab.gui.settings_page import SettingsPage
from atomic_lab.gui.statistics_page import StatisticsPage
from atomic_lab.gui.theme import load_application_fonts
from atomic_lab.gui.themes import AppearanceSettings, build_stylesheet, load_appearance
from atomic_lab.gui.training_page import TrainingPage
from atomic_lab.gui.welcome_dialog import WelcomeDialog, ensure_welcome_acknowledged
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import SettingsRepository


class MainWindow(QMainWindow):
    def __init__(
        self,
        database: Database,
        engine_path: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        load_application_fonts()
        self.database = database
        self.settings_repo = SettingsRepository(database)
        self.engine_path = engine_path
        self.credentials = CredentialStore()
        self.setWindowTitle("Atomic Lab — Atomic Chess Analysis & Coaching")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        # Minimum size keeps the board pane (>= board minimum) and the analysis
        # sidebar (>= its 300px floor) side by side without clipping either.
        self.setMinimumSize(960, 620)
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            self.resize(min(1260, max(900, avail.width() - 80)), min(820, max(620, avail.height() - 80)))
        else:
            self.resize(1200, 780)

        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(8)

        self.sidebar = QWidget()
        self.sidebar.setFixedWidth(212)
        self._sidebar_collapsed = False
        sidebar_layout = QVBoxLayout(self.sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(6)

        sidebar_header = QHBoxLayout()
        sidebar_header.setContentsMargins(6, 2, 4, 2)
        self.sidebar_brand = QLabel("Atomic Lab")
        self.sidebar_brand.setStyleSheet("font-weight: 700; font-size: 13px;")
        self.sidebar_toggle_button = QPushButton("«")
        self.sidebar_toggle_button.setFixedSize(26, 24)
        self.sidebar_toggle_button.setToolTip("Collapse or expand navigation sidebar")
        self.sidebar_toggle_button.clicked.connect(self._toggle_sidebar)
        sidebar_header.addWidget(self.sidebar_brand, 1)
        sidebar_header.addWidget(self.sidebar_toggle_button, 0)
        sidebar_layout.addLayout(sidebar_header)

        self.navigation = QListWidget()
        self.navigation.addItems(
            [
                "Analysis",
                "Game Review",
                "Games Import",
                "Mistake Database",
                "Training",
                "Statistics",
                "Settings",
            ]
        )
        for index in range(self.navigation.count()):
            item = self.navigation.item(index)
            if item is not None:
                item.setToolTip(item.text())
        self.developer_contacts = DeveloperContactsWidget(self.sidebar)
        sidebar_layout.addWidget(self.navigation, 1)
        sidebar_layout.addWidget(self.developer_contacts, 0)

        self.page_stack = QStackedWidget()

        self.analysis_page = AnalysisPage(database, engine_path, self.credentials)
        self.review_page = ReviewPage(database, engine_path, self.credentials)
        self.import_page = ImportPage(database, engine_path)
        self.database_page = DatabasePage(database)
        self.training_page = TrainingPage(database, engine_path)
        self.statistics_page = StatisticsPage(database)
        self.settings_page = SettingsPage(database, self.credentials)
        for page in (
            self.analysis_page,
            self.review_page,
            self.import_page,
            self.database_page,
            self.training_page,
            self.statistics_page,
            self.settings_page,
        ):
            self.page_stack.addWidget(page)

        layout.addWidget(self.sidebar)
        layout.addWidget(self.page_stack, 1)
        self.setCentralWidget(central)
        self._setup_menu_bar()
        self.navigation.currentRowChanged.connect(self.page_stack.setCurrentIndex)
        self.navigation.currentRowChanged.connect(self._on_page_changed)
        self.navigation.setCurrentRow(0)
        self.appearance = load_appearance(self.settings_repo)
        self.apply_appearance(self.appearance)
        self.settings_page.settings_saved.connect(self._settings_saved)
        self.settings_page.settings_saved.connect(self.analysis_page.reload_ai_settings)
        self.settings_page.settings_saved.connect(self.review_page.reload_ai_settings)
        self.settings_page.settings_saved.connect(self.database_page.refresh)
        self.database_page.accounts_updated.connect(self.settings_page.reload_accounts)
        self.database_page.database_cleared.connect(self._on_database_cleared)
        self.import_page.quizzes_created.connect(self._on_quizzes_created)
        self.import_page.open_game_in_analysis.connect(self._on_open_game_in_analysis)
        self.import_page.open_game_in_review.connect(self._on_open_game_in_review)
        self.review_page.review_completed.connect(self._on_review_completed)
        self.review_page.practice_requested.connect(self._on_practice_requested)
        self.review_page.open_in_analysis_requested.connect(self._on_open_game_in_analysis)
        self.training_page.open_in_analysis.connect(self._on_open_training_position_in_analysis)
        self.training_page.open_source_game_in_analysis.connect(
            self._on_open_training_source_game_in_analysis
        )
        self.training_page.open_in_review.connect(self._on_open_training_position_in_review)

        if engine_path is None:
            self.analysis_page.board_status.setText(
                "Fairy-Stockfish was not found. Install the bundled engine to enable analysis."
            )

    def apply_appearance(self, appearance: AppearanceSettings) -> None:
        self.appearance = appearance
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_stylesheet(appearance.app_theme, appearance.accent))
        for board in (
            self.analysis_page.board_widget,
            self.review_page.board,
            self.training_page.board,
        ):
            board.set_appearance(
                appearance.board_theme,
                show_coordinates=appearance.show_coordinates,
                show_legal_moves=appearance.show_legal_moves,
                piece_set=appearance.piece_set,
            )

    def _settings_saved(self) -> None:
        self.apply_appearance(load_appearance(self.settings_repo))

    def _on_page_changed(self, index: int) -> None:
        page = self.page_stack.widget(index)
        if page is self.review_page:
            self.review_page.refresh_saved_games()
        elif page is self.database_page:
            self.database_page.refresh()
        elif page is self.training_page:
            self.training_page.refresh_quizzes()
        elif page is self.statistics_page:
            self.statistics_page.refresh()

    def _on_quizzes_created(self, username: str, _count: int) -> None:
        self.training_page.refresh_quizzes(username)
        self.database_page.refresh()
        self.statistics_page.refresh()
        self.review_page.refresh_saved_games()

    def _setup_menu_bar(self) -> None:
        self.help_menu = self.menuBar().addMenu("Help")
        self.about_action = self.help_menu.addAction("About Atomic Lab")
        self.about_action.triggered.connect(self._show_about_dialog)

    def _show_about_dialog(self) -> None:
        dialog = WelcomeDialog(about_mode=True, parent=self)
        dialog.exec()

    def _toggle_sidebar(self) -> None:
        self._sidebar_collapsed = not self._sidebar_collapsed
        self.sidebar.setFixedWidth(56 if self._sidebar_collapsed else 212)
        self.sidebar_brand.setVisible(not self._sidebar_collapsed)
        self.sidebar_toggle_button.setText("»" if self._sidebar_collapsed else "«")
        self.developer_contacts.set_collapsed(self._sidebar_collapsed)

    def _on_review_completed(self, _game_id: int) -> None:
        self.database_page.refresh()
        self.statistics_page.refresh()
        self.training_page.refresh_quizzes()
        self.import_page._refresh_games_table()

    def _on_database_cleared(self) -> None:
        self.import_page._refresh()
        self.review_page.refresh_saved_games()
        self.training_page.refresh_quizzes()
        self.statistics_page.refresh()

    def _on_practice_requested(self, quiz) -> None:
        self.training_page.load_quiz(quiz)
        self.navigation.setCurrentRow(4)

    def _on_open_training_position_in_analysis(self, fen: str, orientation) -> None:
        self.analysis_page.load_position(fen, orientation=orientation)
        self.navigation.setCurrentRow(0)

    def _on_open_training_source_game_in_analysis(self, pgn_text: str, ply: int, orientation) -> None:
        """Open a quiz's complete source game in Analysis, positioned at the quiz move."""
        try:
            self.analysis_page.load_pgn(pgn_text, navigate_to_ply=ply)
            if orientation is not None:
                self.analysis_page.board_widget.set_orientation(orientation)
            self.navigation.setCurrentRow(0)
        except Exception as exc:
            QMessageBox.warning(self, "Could not open source game", str(exc))

    def _on_open_training_position_in_review(self, game_id: int, ply: int) -> None:
        if self.review_page.open_game_at_ply(game_id, ply):
            self.navigation.setCurrentRow(1)

    def _on_open_game_in_analysis(self, pgn_text: str, headers: dict) -> None:
        try:
            self.analysis_page.load_pgn(pgn_text, headers=headers)
            self.navigation.setCurrentRow(0)
        except Exception as exc:
            QMessageBox.warning(self, "Could not open game", str(exc))

    def _on_open_game_in_review(self, pgn_text: str, headers: dict, analyzed_game_id) -> None:
        try:
            self.review_page.load_pgn(
                pgn_text,
                headers=headers,
                analyzed_game_id=analyzed_game_id,
            )
            self.navigation.setCurrentRow(1)
        except Exception as exc:
            # Game Review could not open the game: keep the imported data and offer
            # the reliable Analysis workaround instead of faking success.
            box = QMessageBox(self)
            box.setWindowTitle("Game Review unavailable")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText(
                "Unable to open this game in Game Review? You can import its PGN directly "
                "into the Analysis tab instead."
            )
            box.setInformativeText(str(exc))
            open_analysis = box.addButton("Open in Analysis", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("Close", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is open_analysis:
                self._on_open_game_in_analysis(pgn_text, headers)

    def closeEvent(self, event) -> None:
        if self.import_page.is_running() or self.training_page.is_generating():
            self.import_page.cancel()
            self.training_page.cancel()
            self.statusBar().showMessage("Cancelling background work before exit…", 3000)
            QTimer.singleShot(150, self.close)
            event.ignore()
            return
        self.analysis_page.close()
        self.review_page.close()
        self.import_page.close()
        self.training_page.close()
        super().closeEvent(event)


def database_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "AtomicLab" / "atomic-lab.db"


def main() -> int:
    app = QApplication(sys.argv)
    load_application_fonts()
    app.setStyle("Fusion")
    database = Database(database_path())
    try:
        database.migrate()
    except Exception as exc:
        QMessageBox.critical(None, "Atomic Lab database error", str(exc))
        database.close()
        return 1
    if not ensure_welcome_acknowledged(database):
        database.close()
        return 0
    window = MainWindow(database, find_engine())
    window.show()
    result = app.exec()
    database.close()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
