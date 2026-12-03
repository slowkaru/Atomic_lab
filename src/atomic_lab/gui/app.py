from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QPoint, QSize, QTimer, Qt
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPen, QPixmap, QPolygon
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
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
from atomic_lab.gui.explore_page import ExplorePage
from atomic_lab.gui.home_page import AtomMark, HomeDashboardPage
from atomic_lab.gui.import_page import ImportPage
from atomic_lab.gui.performance_overlay import PerformanceOverlay
from atomic_lab.gui.review_page import ReviewPage
from atomic_lab.gui.settings_page import SettingsPage
from atomic_lab.gui.statistics_page import StatisticsPage
from atomic_lab.gui.theme import load_application_fonts
from atomic_lab.gui.themes import AppearanceSettings, build_stylesheet, load_appearance
from atomic_lab.gui.training_page import TrainingPage
from atomic_lab.gui.welcome_dialog import WelcomeDialog, ensure_profile_setup, register_launch
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import SettingsRepository


def _navigation_icon(name: str) -> QIcon:
    def render(color: str) -> QPixmap:
        pixmap = QPixmap(24, 24)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(color), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                            Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if name == "home":
            painter.drawPolyline(QPolygon([QPoint(3, 11), QPoint(12, 3), QPoint(21, 11)]))
            painter.drawRoundedRect(5, 10, 14, 11, 1, 1)
            painter.drawLine(10, 21, 10, 15)
            painter.drawLine(14, 21, 14, 15)
        elif name == "analyze":
            painter.drawEllipse(3, 3, 12, 12)
            painter.drawLine(13, 13, 21, 21)
            painter.drawLine(6, 11, 9, 8)
            painter.drawLine(9, 8, 12, 10)
        elif name == "train":
            painter.drawEllipse(9, 3, 6, 6)
            painter.drawEllipse(6, 10, 12, 8)
            painter.drawRoundedRect(4, 18, 16, 3, 1, 1)
        elif name == "explore":
            painter.drawEllipse(3, 3, 18, 18)
            painter.drawPolygon(QPolygon([QPoint(14, 6), QPoint(11, 13), QPoint(6, 17), QPoint(13, 14)]))
        elif name == "review":
            painter.drawRoundedRect(5, 3, 14, 18, 2, 2)
            painter.drawLine(8, 8, 16, 8)
            painter.drawLine(8, 12, 16, 12)
            painter.drawLine(8, 16, 13, 16)
        elif name == "import":
            painter.drawLine(12, 3, 12, 15)
            painter.drawPolyline(QPolygon([QPoint(7, 10), QPoint(12, 15), QPoint(17, 10)]))
            painter.drawPolyline(QPolygon([QPoint(4, 16), QPoint(4, 21), QPoint(20, 21), QPoint(20, 16)]))
        elif name == "database":
            painter.drawEllipse(4, 3, 16, 6)
            painter.drawArc(4, 5, 16, 7, 180 * 16, 180 * 16)
            painter.drawArc(4, 10, 16, 7, 180 * 16, 180 * 16)
            painter.drawArc(4, 15, 16, 6, 180 * 16, 180 * 16)
            painter.drawLine(4, 6, 4, 18)
            painter.drawLine(20, 6, 20, 18)
        elif name == "statistics":
            painter.drawLine(3, 21, 21, 21)
            painter.drawRoundedRect(5, 13, 3, 8, 1, 1)
            painter.drawRoundedRect(11, 8, 3, 13, 1, 1)
            painter.drawRoundedRect(17, 4, 3, 17, 1, 1)
        else:
            painter.drawEllipse(8, 8, 8, 8)
            for angle in range(0, 360, 45):
                painter.save()
                painter.translate(12, 12)
                painter.rotate(angle)
                painter.drawLine(0, -10, 0, -8)
                painter.restore()
            painter.drawEllipse(3, 3, 18, 18)
        painter.end()
        return pixmap

    icon = QIcon()
    icon.addPixmap(render("#aeb8cc"), QIcon.Mode.Normal)
    icon.addPixmap(render("#e7799a"), QIcon.Mode.Selected)
    return icon


class MainWindow(QMainWindow):
    def __init__(
        self,
        database: Database,
        engine_path: Path | None = None,
        parent: QWidget | None = None,
        *,
        first_run: bool = False,
    ) -> None:
        super().__init__(parent)
        load_application_fonts()
        self.database = database
        self.settings_repo = SettingsRepository(database)
        self.engine_path = engine_path
        # Greeting history is keyed off how many times the app has launched, so
        # navigating between tabs never re-triggers "Welcome back".
        self._returning = not register_launch(database)
        self.credentials = CredentialStore()
        self.setWindowTitle("Atomic Lab")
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
            self.resize(
                min(1680, max(960, avail.width() - 40)),
                min(960, max(620, avail.height() - 40)),
            )
        else:
            self.resize(1600, 900)

        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.sidebar = QWidget()
        self.sidebar.setObjectName("AppSidebar")
        self.sidebar.setStyleSheet(
            """
            QWidget#AppSidebar { background:#11141f; border-right:1px solid #2b3040; }
            QListWidget#MainNavigation {
                background:transparent; border:none; outline:none; padding:4px 0;
            }
            QListWidget#MainNavigation::item {
                color:#c0c6d6; border:1px solid transparent; border-radius:9px;
                min-height:34px; padding:5px 8px; margin:2px 0;
            }
            QListWidget#MainNavigation::item:hover { background:#202536; color:white; }
            QListWidget#MainNavigation::item:selected {
                background:#2b2435; color:white; border-left:3px solid #d94f70;
            }
            """
        )
        self.sidebar.setFixedWidth(212)
        self._sidebar_collapsed = False
        sidebar_layout = QVBoxLayout(self.sidebar)
        sidebar_layout.setContentsMargins(12, 10, 12, 10)
        sidebar_layout.setSpacing(9)

        sidebar_header = QHBoxLayout()
        sidebar_header.setContentsMargins(0, 0, 0, 0)
        self.sidebar_toggle_button = QPushButton("«")
        self.sidebar_toggle_button.setFixedSize(26, 24)
        self.sidebar_toggle_button.setToolTip("Collapse or expand navigation sidebar")
        self.sidebar_toggle_button.clicked.connect(self._toggle_sidebar)
        sidebar_header.addStretch(1)
        sidebar_header.addWidget(self.sidebar_toggle_button, 0)
        sidebar_layout.addLayout(sidebar_header)

        self.sidebar_brand_block = QWidget()
        brand_layout = QVBoxLayout(self.sidebar_brand_block)
        brand_layout.setContentsMargins(0, 0, 0, 6)
        brand_layout.setSpacing(3)
        self.sidebar_logo = AtomMark(self.sidebar_brand_block)
        self.sidebar_logo.setFixedSize(78, 78)
        self.sidebar_brand = QLabel("Atomic Lab")
        self.sidebar_brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sidebar_brand.setStyleSheet("font-size:19px; font-weight:750; color:#f3f4fa;")
        self.sidebar_subtitle = QLabel("Your Atomic Chess Workshop")
        self.sidebar_subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sidebar_subtitle.setStyleSheet("font-size:10px; color:#a3abc0;")
        brand_layout.addWidget(self.sidebar_logo, 0, Qt.AlignmentFlag.AlignHCenter)
        brand_layout.addWidget(self.sidebar_brand)
        brand_layout.addWidget(self.sidebar_subtitle)
        sidebar_layout.addWidget(self.sidebar_brand_block)

        self.navigation = QListWidget()
        self.navigation.setObjectName("MainNavigation")
        self.navigation.setFrameShape(QFrame.Shape.NoFrame)
        navigation_items = (
            ("Home", "home"),
            ("Analyze", "analyze"),
            ("Train", "train"),
            ("Explore", "explore"),
            ("Game Review", "review"),
            ("Games Import", "import"),
            ("Mistake Database", "database"),
            ("Statistics", "statistics"),
            ("Settings", "settings"),
        )
        self.navigation.setIconSize(QSize(20, 20))
        for text, icon_name in navigation_items:
            item = QListWidgetItem(_navigation_icon(icon_name), text)
            item.setToolTip(text)
            self.navigation.addItem(item)
        self.developer_contacts = DeveloperContactsWidget(self.sidebar)
        sidebar_layout.addWidget(self.navigation, 1)
        sidebar_layout.addWidget(self.developer_contacts, 0)

        self.page_stack = QStackedWidget()

        self.home_page = HomeDashboardPage(database, returning=self._returning)
        self.analysis_page = AnalysisPage(database, engine_path, self.credentials)
        self.review_page = ReviewPage(database, engine_path, self.credentials)
        self.import_page = ImportPage(database, engine_path)
        self.explore_page = ExplorePage()
        self.database_page = DatabasePage(database)
        self.training_page = TrainingPage(database, engine_path)
        self.statistics_page = StatisticsPage(database)
        self.settings_page = SettingsPage(database, self.credentials)
        self.navigation_rows = {
            "home": 0,
            "analysis": 1,
            "training": 2,
            "explore": 3,
            "review": 4,
            "import": 5,
            "database": 6,
            "statistics": 7,
            "settings": 8,
        }
        for page in (
            self.home_page,
            self.analysis_page,
            self.training_page,
            self.explore_page,
            self.review_page,
            self.import_page,
            self.database_page,
            self.statistics_page,
            self.settings_page,
        ):
            self.page_stack.addWidget(page)

        layout.addWidget(self.sidebar)
        layout.addWidget(self.page_stack, 1)
        self.setCentralWidget(central)
        # Opt-in developer overlay floats above the dashboard; it stays hidden
        # unless the user enables it in Settings, so normal use is unaffected.
        self.performance_overlay = PerformanceOverlay(central)
        self._setup_menu_bar()
        self.navigation.currentRowChanged.connect(self.page_stack.setCurrentIndex)
        self.navigation.currentRowChanged.connect(self._on_page_changed)
        self.navigation.setCurrentRow(0)
        self.home_page.navigate_requested.connect(self._navigate)
        self.home_page.mistake_open_requested.connect(self._on_open_dashboard_mistake)
        self.home_page.display_name_saved.connect(self.settings_page.reload_profile)
        self.settings_page.profile_saved.connect(self.home_page.set_greeting)
        self.appearance = load_appearance(self.settings_repo)
        self.apply_appearance(self.appearance)
        # Restore the developer overlay choice from the previous session.
        self._apply_performance_overlay(
            self.settings_repo.get("dev.performance_overlay", False) is True
        )
        self.settings_page.settings_saved.connect(self._settings_saved)
        self.settings_page.performance_overlay_changed.connect(self._apply_performance_overlay)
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
        self.statusBar().showMessage("●  Ready")
        self.statusBar().addPermanentWidget(QLabel("Atomic Lab v0.1.0"))
        self.statusBar().addPermanentWidget(QLabel("Atomic Chess  ·  Offline Mode"))

        if engine_path is None:
            self.analysis_page.board_status.setText(
                "Fairy-Stockfish was not found. Install the bundled engine to enable analysis."
            )

        # First launch (or an upgrade from a version without a saved name) asks
        # the user what to call them once the window is on screen.
        if first_run:
            QTimer.singleShot(0, self._present_first_run_setup)

    def _present_first_run_setup(self) -> None:
        """Show the first-run name dialog and personalize the Home greeting."""
        name = ensure_profile_setup(self.database, self)
        if name:
            self.home_page.set_greeting(name, returning=self._returning)
            self.settings_page.reload_profile()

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

    def _apply_performance_overlay(self, enabled: bool) -> None:
        """Show or hide the developer overlay live, without restarting."""
        self.performance_overlay.set_active(enabled)
        self._position_overlay()

    def _position_overlay(self) -> None:
        overlay = getattr(self, "performance_overlay", None)
        if overlay is None:
            return
        parent = overlay.parentWidget()
        if parent is None:
            return
        overlay.adjustSize()
        margin = 16
        x = max(margin, parent.width() - overlay.width() - margin)
        overlay.move(x, margin)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._position_overlay()

    def _on_page_changed(self, index: int) -> None:
        page = self.page_stack.widget(index)
        if page is self.home_page:
            self.home_page.refresh_data()
        elif page is self.review_page:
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
        self.home_page.refresh_data()

    def _navigate(self, destination: str) -> None:
        row = self.navigation_rows.get(destination)
        if row is not None:
            self.navigation.setCurrentRow(row)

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
        self.sidebar_brand_block.setVisible(not self._sidebar_collapsed)
        self.sidebar_toggle_button.setText("»" if self._sidebar_collapsed else "«")
        self.developer_contacts.set_collapsed(self._sidebar_collapsed)

    def _on_open_dashboard_mistake(self, game_id: int, ply: int) -> None:
        if self.review_page.open_game_at_ply(game_id, ply):
            self._navigate("review")
        else:
            QMessageBox.warning(
                self,
                "Game unavailable",
                "The original analyzed game could not be opened from this mistake.",
            )

    def _on_review_completed(self, _game_id: int) -> None:
        self.database_page.refresh()
        self.statistics_page.refresh()
        self.training_page.refresh_quizzes()
        self.import_page._refresh_games_table()
        self.home_page.refresh_data()

    def _on_database_cleared(self) -> None:
        self.import_page._refresh()
        self.review_page.refresh_saved_games()
        self.training_page.refresh_quizzes()
        self.statistics_page.refresh()
        self.home_page.refresh_data()

    def _on_practice_requested(self, quiz) -> None:
        self.training_page.load_quiz(quiz)
        self._navigate("training")

    def _on_open_training_position_in_analysis(self, fen: str, orientation) -> None:
        self.analysis_page.load_position(fen, orientation=orientation)
        self._navigate("analysis")

    def _on_open_training_source_game_in_analysis(self, pgn_text: str, ply: int, orientation) -> None:
        """Open a quiz's complete source game in Analysis, positioned at the quiz move."""
        try:
            self.analysis_page.load_pgn(pgn_text, navigate_to_ply=ply)
            if orientation is not None:
                self.analysis_page.board_widget.set_orientation(orientation)
            self._navigate("analysis")
        except Exception as exc:
            QMessageBox.warning(self, "Could not open source game", str(exc))

    def _on_open_training_position_in_review(self, game_id: int, ply: int) -> None:
        if self.review_page.open_game_at_ply(game_id, ply):
            self._navigate("review")

    def _on_open_game_in_analysis(self, pgn_text: str, headers: dict) -> None:
        try:
            self.analysis_page.load_pgn(pgn_text, headers=headers)
            self._navigate("analysis")
        except Exception as exc:
            QMessageBox.warning(self, "Could not open game", str(exc))

    def _on_open_game_in_review(self, pgn_text: str, headers: dict, analyzed_game_id) -> None:
        try:
            self.review_page.load_pgn(
                pgn_text,
                headers=headers,
                analyzed_game_id=analyzed_game_id,
            )
            self._navigate("review")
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
    _icon_path = Path(__file__).resolve().parent / 'assets' / 'icon' / 'atomic-lab.ico'
    if hasattr(app, 'setWindowIcon'):
        app.setWindowIcon(QIcon(str(_icon_path)))
    load_application_fonts()
    app.setStyle("Fusion")
    database = Database(database_path())
    try:
        database.migrate()
    except Exception as exc:
        QMessageBox.critical(None, "Atomic Lab database error", str(exc))
        database.close()
        return 1
    window = MainWindow(database, find_engine(), first_run=True)
    if hasattr(window, 'setWindowIcon'):
        window.setWindowIcon(app.windowIcon())
    window.show()
    result = app.exec()
    database.close()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
