from __future__ import annotations

import inspect
import json
import logging
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QPoint, QSize, QThreadPool, QTimer, Qt, Signal, Slot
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
from atomic_lab.gui.workers import CallbackRelay, Worker
from atomic_lab.storage.database import (
    MIGRATION_UPGRADE_ENABLED,
    SCHEMA_VERSION,
    Database,
    SharedReadersBusy,
    peek_database_state,
    requires_protected_upgrade,
    validate_expected_database_path,
)
from atomic_lab.storage.repositories import SettingsRepository
from atomic_lab.storage.self_test import run_storage_self_test


LOGGER = logging.getLogger(__name__)

# Phase 10K.4: application shutdown uses a shorter, bounded database-close
# timeout than the default drain, and retries on a single-shot timer while any
# reader/independent connection has not yet released its lease.  The application
# never accepts the final close event, and never exits, with the database open.
SHUTDOWN_DB_CLOSE_TIMEOUT = 0.5
SHUTDOWN_DB_CLOSE_RETRY_MS = 500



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
        # Explorer coverage reconciliation runs on a dedicated worker, never on
        # the GUI thread, and only once the window is on screen (see
        # ``start_background_maintenance``).
        self._maintenance_started = False
        # Phase 10K.2: central shutdown gate.
        # ``_shutting_down`` is set before any worker or callback may check it;
        # ``_shutdown_pending`` is True while we are waiting for the async drain
        # to complete so that a second close request does not start a duplicate
        # sequence.
        self._shutting_down = False
        self._shutdown_pending = False
        # Phase 10K.4: ``_shutdown_finalized`` is set only once the database has
        # closed successfully, immediately before the window is allowed to
        # close; it is what makes the re-entrant closeEvent accept the event.
        self._shutdown_finalized = False
        # Guards against scheduling more than one database-close retry at a time.
        self._db_close_retry_scheduled = False
        # Timer used to poll the async drain during shutdown without blocking
        # the GUI event loop.  Created once; started only during shutdown.
        self._shutdown_poll_timer = QTimer(self)
        self._shutdown_poll_timer.setInterval(100)
        self._shutdown_poll_timer.timeout.connect(self._poll_shutdown_drain)
        # Optional performance instrumentation (set by main() if enabled)
        self._perf_collector = None
        self._reconciliation_cancel: threading.Event | None = None
        self._reconciliation_pool: QThreadPool | None = None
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
        self._sidebar_layout = None
        self.sidebar.setStyleSheet(
            """
            QWidget#AppSidebar { background:#11141f; border-right:1px solid #2b3040; }
            QListWidget#MainNavigation {
                background:transparent; border:none; outline:none; padding:4px 0;
            }
            QListWidget#MainNavigation::item {
                color:#c0c6d6; border:1px solid transparent; border-radius:9px;
                min-height:38px; padding:6px 9px; margin:3px 0;
            }
            QListWidget#MainNavigation::item:hover { background:#202536; color:white; border-color:#2d3449; }
            QListWidget#MainNavigation::item:selected {
                background:#302438; color:white; border-left:4px solid #d94f70;
            }
            """
        )
        self.sidebar.setFixedWidth(228)
        self._sidebar_collapsed = False
        sidebar_layout = QVBoxLayout(self.sidebar)
        self._sidebar_layout = sidebar_layout
        sidebar_layout.setContentsMargins(13, 10, 13, 10)
        sidebar_layout.setSpacing(10)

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
        brand_layout.setSpacing(4)
        self.sidebar_logo = AtomMark(self.sidebar_brand_block)
        self.sidebar_logo.setFixedSize(86, 86)
        self.sidebar_brand = QLabel("Atomic Lab")
        self.sidebar_brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sidebar_brand.setStyleSheet("font-size:20px; font-weight:750; color:#f3f4fa;")
        self.sidebar_subtitle = QLabel("Your Atomic Chess Workshop")
        self.sidebar_subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sidebar_subtitle.setStyleSheet("font-size:10.5px; color:#a3abc0;")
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
        self.navigation.setIconSize(QSize(22, 22))
        self._navigation_labels = tuple(text for text, _icon_name in navigation_items)
        for text, icon_name in navigation_items:
            item = QListWidgetItem(_navigation_icon(icon_name), text)
            item.setToolTip(text)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, text)
            self.navigation.addItem(item)
        self.developer_contacts = DeveloperContactsWidget(self.sidebar)
        sidebar_layout.addWidget(self.navigation, 1)
        sidebar_layout.addWidget(self.developer_contacts, 0)

        self.page_stack = QStackedWidget()

        self.home_page = HomeDashboardPage(database, returning=self._returning)
        self.analysis_page = AnalysisPage(database, engine_path, self.credentials)
        # Heavy pages build their widgets eagerly but defer their first database
        # load until the page is actually shown, so a million-game corpus never
        # delays application startup.
        self.review_page = ReviewPage(database, engine_path, self.credentials, defer_initial_load=True)
        self.import_page = ImportPage(database, engine_path, defer_initial_load=True)
        self.explore_page = ExplorePage(database, engine_path, defer_initial_load=True)
        self.database_page = DatabasePage(database, defer_initial_load=True)
        self.training_page = TrainingPage(database, engine_path)
        self.statistics_page = StatisticsPage(database, defer_initial_load=True)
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
        # A restored database reopens the shared connection with different
        # contents, so every page that caches data is refreshed.
        self.settings_page.database_restored.connect(self._on_database_restored)
        self.database_page.accounts_updated.connect(self.settings_page.reload_accounts)
        self.database_page.accounts_updated.connect(self.home_page.invalidate_data)
        self.database_page.database_cleared.connect(self._on_database_cleared)
        self.database_page.database_updated.connect(self._on_database_updated)
        self.import_page.quizzes_created.connect(self._on_quizzes_created)
        self.import_page.import_completed.connect(self.explore_page.refresh)
        self.import_page.import_completed.connect(
            self.training_page.invalidate_player_suggestions
        )
        self.import_page.import_completed.connect(self.home_page.invalidate_data)
        self.import_page.open_game_in_analysis.connect(self._on_open_game_in_analysis)
        self.import_page.open_game_in_review.connect(self._on_open_game_in_review)
        self.review_page.review_completed.connect(self._on_review_completed)
        self.review_page.practice_requested.connect(self._on_practice_requested)
        self.review_page.open_in_analysis_requested.connect(self._on_open_game_in_analysis)
        self.training_page.open_in_analysis.connect(self._on_open_training_position_in_analysis)
        self.training_page.open_source_game_in_analysis.connect(
            self._on_open_training_source_game_in_analysis
        )
        self.training_page.quiz_attempt_recorded.connect(
            self.home_page.invalidate_data
        )
        self.explore_page.open_source_game_in_analysis.connect(
            self._on_open_explorer_position_in_analysis
        )
        self.training_page.open_in_review.connect(self._on_open_training_position_in_review)
        self.statusBar().showMessage("●  Ready")
        self.home_page.refresh_failed.connect(self.statusBar().showMessage)
        self.statusBar().addPermanentWidget(QLabel("Atomic Lab v1.0.0"))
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

    def start_background_maintenance(self) -> None:
        """Reconcile Explorer coverage on a worker, off the startup path.

        Called once the window is on screen (see :func:`main`) so a database that
        still owes the pre-v10 coverage pass is reconciled by a dedicated worker
        on its own connection instead of blocking startup. The pass is durable and
        resumable -- the worker commits bounded atomic batches, so an
        interruption, cancellation or restart resumes from the last committed
        checkpoint. Idempotent: a second call does nothing, and a database with
        nothing to reconcile never starts a worker at all.
        """
        if self._maintenance_started or self._shutting_down:
            return
        self._maintenance_started = True
        if not self.database.coverage_reconciliation_needed():
            return
        self._reconciliation_cancel = threading.Event()
        self._reconciliation_pool = QThreadPool(self)
        self._reconciliation_pool.setMaxThreadCount(1)
        self._launch_reconciliation()
    def _launch_reconciliation(self) -> None:
        cancel = self._reconciliation_cancel
        pool = self._reconciliation_pool
        if cancel is None or pool is None:
            return
        # Phase 10K.2: never start a new maintenance worker once shutdown begins.
        if self._shutting_down:
            return

        def reconcile() -> bool:
            # ``write_connection`` opens a worker-owned handle inside this
            # QRunnable's thread, so the reconciliation never touches the shared
            # GUI-thread connection.
            with self.database.write_connection() as connection:
                return self.database.drive_coverage_reconciliation(
                    connection, cancel_event=cancel
                )

        worker = Worker(reconcile)
        relay = CallbackRelay(
            self._on_reconciliation_done, self._on_reconciliation_failed, self
        )
        worker.signals.result.connect(relay.deliver_result)
        worker.signals.error.connect(relay.deliver_error)
        pool.start(worker)

    @Slot(object)
    def _on_reconciliation_done(self, completed: object) -> None:
        self._reconciliation_cancel = None
        self._reconciliation_pool = None

    @Slot(str)
    def _on_reconciliation_failed(self, message: str) -> None:
        # The worker hands back a diagnostic string; keep it in the log and tell
        # the user in plain terms that the pass will resume, without showing a
        # raw error.
        LOGGER.error("Explorer coverage reconciliation did not finish: %s", message)
        self._reconciliation_cancel = None
        self._reconciliation_pool = None
        # Phase 10K.2: suppress follow-up messages if shutdown already started.
        if self._shutting_down:
            return
        self.statusBar().showMessage(
            "Explorer data preparation could not finish; it will resume "
            "automatically next time.",
            10000,
        )

    def _stop_background_maintenance(self) -> None:
        """Cancel the maintenance worker cooperatively.

        Sets the cancel event so :meth:`Database.drive_coverage_reconciliation`
        stops before its next batch.  The pool is cleared (queued but not yet
        started workers are dropped) but we do *not* call ``waitForDone`` here:
        doing so on the GUI thread blocks the event loop.  The shutdown drain
        timer (``_poll_shutdown_drain``) confirms the pool is idle before the
        database is closed.
        """
        if self._reconciliation_cancel is not None:
            self._reconciliation_cancel.set()
        pool = self._reconciliation_pool
        if pool is not None:
            pool.clear()
        # ``_reconciliation_cancel`` / ``_reconciliation_pool`` are cleared by
        # ``_on_reconciliation_done`` / ``_on_reconciliation_failed`` once the
        # worker delivers its result signal.  During shutdown the drain timer
        # checks ``activeThreadCount()`` before proceeding.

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
        self._apply_explorer_navigation_style(page is self.explore_page)
        if page is self.home_page:
            self.home_page.refresh_data()
        elif page is self.review_page:
            # Load once on first visit; the page keeps its widgets alive and
            # refreshes itself after a completed review.
            self.review_page.ensure_saved_games_loaded()
        elif page is self.database_page:
            self.database_page.ensure_loaded()
        elif page is self.import_page:
            self.import_page.ensure_loaded()
        elif page is self.training_page:
            self.training_page.refresh_quizzes()
        elif page is self.statistics_page:
            # Aggregations run off the Qt main thread so switching tabs never blocks.
            self.statistics_page.refresh_async()
        elif page is self.explore_page:
            # First visit starts Explorer's corpus load asynchronously; later
            # visits reuse the already-loaded results instead of re-querying.
            self.explore_page.ensure_loaded()

    def _apply_explorer_navigation_style(self, active: bool) -> None:
        if active:
            self.sidebar.setFixedWidth(82)
            self.sidebar_brand_block.hide()
            self.developer_contacts.set_collapsed(True)
            self.developer_contacts.show()
            self.sidebar_toggle_button.hide()
            self._sidebar_layout.setContentsMargins(5, 8, 5, 8)
            self._sidebar_layout.setSpacing(5)
            self.navigation.setStyleSheet(
                "QListWidget#MainNavigation::item:selected { "
                "background:#302747; color:#f3f4fa; "
                "border-left:4px solid #A78BFA; }"
            )
        else:
            self.sidebar.setFixedWidth(56 if self._sidebar_collapsed else 228)
            self.sidebar_brand_block.setVisible(not self._sidebar_collapsed)
            self.developer_contacts.set_collapsed(self._sidebar_collapsed)
            self.developer_contacts.setVisible(not self._sidebar_collapsed)
            self.sidebar_toggle_button.show()
            self._sidebar_layout.setContentsMargins(13, 10, 13, 10)
            self._sidebar_layout.setSpacing(10)
            self.navigation.setStyleSheet("")
        for index, label in enumerate(self._navigation_labels):
            item = self.navigation.item(index)
            if item is not None:
                item.setText("" if active else label)
                item.setToolTip(label)
                item.setData(Qt.ItemDataRole.AccessibleTextRole, label)

    def _on_quizzes_created(self, username: str, _count: int) -> None:
        self.training_page.refresh_quizzes(username)
        self.database_page.refresh()
        self.statistics_page.refresh()
        self.review_page.refresh_saved_games()
        self.home_page.invalidate_data()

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
        self.sidebar.setFixedWidth(56 if self._sidebar_collapsed else 228)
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
        self.training_page.invalidate_player_suggestions()
        self.training_page.refresh_quizzes()
        self.import_page._refresh_games_table()
        self.home_page.invalidate_data()

    def _on_database_cleared(self) -> None:
        self.import_page._refresh()
        self.review_page.refresh_saved_games()
        self.explore_page.refresh()
        self.training_page.invalidate_player_suggestions()
        self.training_page.refresh_quizzes()
        self.statistics_page.refresh()
        self.home_page.invalidate_data()

    def _on_database_restored(self) -> None:
        """Refresh pages after a backup was restored over the open database.

        The shared connection was closed and reopened against the restored file,
        so every page that cached rows must reload rather than trust its old
        view. This mirrors the post-clear refresh, plus the Explorer page whose
        corpus is replaced by the restored snapshot.
        """
        self.database_page.refresh()
        self.import_page._refresh()
        self.review_page.refresh_saved_games()
        self.explore_page.refresh()
        self.training_page.invalidate_player_suggestions()
        self.training_page.refresh_quizzes()
        self.statistics_page.refresh()
        self.home_page.invalidate_data()
        self.statusBar().showMessage("Database restored from backup.", 10000)

    def announce_interrupted_maintenance(self) -> None:
        """Tell the user, non-intrusively, when a prior run was interrupted.

        Read from the durable maintenance state before any worker touches the
        database, so a run interrupted mid-build/mid-verify (a crashed or killed
        process) is surfaced as a recoverable notice rather than silently
        resumed. The state is rewound and the work redone the next time index
        maintenance runs, so nothing is claimed as done prematurely.
        """
        state = self.database.migration_state()
        if state in ("coverage_running", "index_building", "index_verifying", "publish_pending"):
            self.statusBar().showMessage(
                "A previous database maintenance run was interrupted. Your data "
                "is safe; open Settings → Storage to resume it.",
                15000,
            )

    def _on_database_updated(self) -> None:
        """Refresh dependent pages after an in-place edit/delete of the database."""
        self.review_page.refresh_saved_games()
        self.training_page.invalidate_player_suggestions()
        self.training_page.refresh_quizzes()
        self.statistics_page.refresh()
        self.home_page.invalidate_data()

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

    def _on_open_explorer_position_in_analysis(
        self, pgn_text: str, position_ply: int, orientation
    ) -> None:
        """Open an Explorer match at the exact position occurrence in its game."""
        try:
            self.analysis_page.load_pgn(
                pgn_text, navigate_to_position=position_ply
            )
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

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        # Phase 10K.4: once the database has closed the shutdown is finalized and
        # the re-entrant close (raised by ``_complete_shutdown``) is accepted.
        if self._shutdown_finalized:
            event.accept()
            return
        # Phase 10K.2/10K.4: a close request while the async drain is already
        # running is a duplicate and must be ignored outright -- it must never
        # clear the pending state or restart the drain sequence.
        if self._shutdown_pending:
            event.ignore()
            return

        # Raise the central gate: from this point no new worker may be launched
        # by any page, and no completion callback may schedule follow-up work.
        self._shutting_down = True
        self._shutdown_pending = True

        # Request cooperative cancellation on every running worker.
        self.import_page.notify_shutdown()
        self.training_page.notify_shutdown()
        self.settings_page.notify_shutdown()
        self._stop_background_maintenance()
        self.explore_page.notify_shutdown()
        self.review_page.notify_shutdown()
        self.analysis_page.notify_shutdown()

        self.statusBar().showMessage("Finishing background work before exit…", 0)
        # Kick off the asynchronous drain loop; event loop stays responsive.
        self._shutdown_poll_timer.start()
        event.ignore()

    def _workers_active(self) -> bool:
        """Return True if any worker pool still has running threads."""
        reconciliation_pool = self._reconciliation_pool
        if reconciliation_pool is not None and reconciliation_pool.activeThreadCount() > 0:
            return True
        if self.import_page.is_running():
            return True
        if self.training_page.is_generating():
            return True
        if self.settings_page.is_storage_busy():
            return True
        if self.explore_page.is_running():
            return True
        if self.review_page.is_running():
            return True
        if self.analysis_page.is_running():
            return True
        return False

    def _poll_shutdown_drain(self) -> None:
        """Called by the shutdown poll timer every 100 ms.

        Waits for all workers to become idle, then finalizes the pages and
        attempts database closure.  The window is only allowed to close once the
        database has really closed; ``SharedReadersBusy`` and unexpected close
        failures keep the shutdown pending and schedule another attempt.
        """
        if self._workers_active():
            # Still draining; keep polling.
            return

        # All workers finished.  Stop the timer and do the synchronous teardown.
        self._shutdown_poll_timer.stop()

        # Finalize pages (closes engine services, etc.) without blocking on pools.
        self.analysis_page.close()
        self.review_page.close()
        self.import_page.close()
        self.explore_page.close()
        self.training_page.close()

        self._finalize_database_and_close()

    def _finalize_database_and_close(self) -> None:
        """First shutdown attempt: the drain finished, so run the close sequence.

        Phase 10K.4, Part E: retry any independent connection whose physical
        close previously failed *before* the shared connection is closed.  The
        helper never blocks, never forces a reader count to change and is safe on
        the GUI thread; a failed retry or an unresolved connection simply leaves
        shutdown pending.

        Phase 10K.4, Part B: the shutdown stays pending until the database has
        really closed.  A transient ``SharedReadersBusy`` schedules another
        attempt, and an unexpected exception logs the full traceback, keeps
        shutdown pending, reports a non-modal status message and offers the same
        controlled retry path -- the application never silently exits with the
        database still open.

        Phase 10K.4R: this and every retry (:meth:`_retry_database_close`) share
        the single :meth:`_attempt_database_close` sequence, so the initial
        attempt and each retry always repeat the unresolved-connection cleanup
        before attempting the shared close.
        """
        self._attempt_database_close()

    def _attempt_database_close(self) -> None:
        """One complete shutdown close attempt, shared by the initial drain and
        every retry.

        The sequence is identical on the first attempt and on each retry:

        1. Retry cleanup of already-registered failed independent connections
           (:meth:`Database.cleanup_unresolved_connections`).
        2. If any connection is *still* unresolved, do not touch the shared
           connection at all; keep shutdown pending and schedule another retry.
        3. Otherwise attempt the bounded shared ``Database.close``.
        4. ``SharedReadersBusy`` or an unexpected exception also keeps shutdown
           pending and schedules another retry.
        5. Only a successful close lets :meth:`_complete_shutdown` run.

        Reader counts are never decremented artificially and no unresolved handle
        is ever force-closed: cleanup drops a handle only once its physical close
        has really succeeded, so the application can never report a completed
        shutdown while an independent connection remains open.
        """
        try:
            unresolved = self.database.cleanup_unresolved_connections()
        except Exception as exc:  # noqa: BLE001 - keep shutdown pending
            LOGGER.exception("Failed to clean up unresolved database connections")
            self._report_database_close_failure(exc)
            self._schedule_database_close_retry()
            return

        if unresolved:
            # A registered independent connection is still physically open.  Its
            # reader lease keeps the shared close from succeeding, so do not even
            # attempt it and never report a completed shutdown.
            LOGGER.warning(
                "Database shutdown: %s unresolved connection(s) remain; "
                "scheduling another cleanup and close attempt", unresolved)
            self._schedule_database_close_retry()
            return

        try:
            self._close_database_once()
        except SharedReadersBusy as exc:
            LOGGER.warning(
                "Database readers still active at shutdown; scheduling another "
                "close attempt: %s", exc)
            self._schedule_database_close_retry()
            return
        except Exception as exc:  # noqa: BLE001 - keep shutdown pending
            LOGGER.exception("Unexpected failure while closing the database at shutdown")
            self._report_database_close_failure(exc)
            self._schedule_database_close_retry()
            return

        # Database closed successfully: allow the window to actually close now.
        self._complete_shutdown()

    def _close_database_once(self) -> None:
        """Attempt one database close, using the shorter shutdown timeout.

        The timeout is only passed when the database implementation accepts it,
        so a database (or a test double) exposing the legacy zero-argument
        ``close()`` keeps working unchanged.
        """
        close = self.database.close
        try:
            parameters = inspect.signature(close).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "timeout" in parameters:
            close(timeout=SHUTDOWN_DB_CLOSE_TIMEOUT)
        else:
            close()

    def _schedule_database_close_retry(self) -> None:
        """Schedule one more close attempt without ever duplicating the timer."""
        if self._db_close_retry_scheduled:
            return
        self._db_close_retry_scheduled = True
        QTimer.singleShot(SHUTDOWN_DB_CLOSE_RETRY_MS, self._retry_database_close)

    def _retry_database_close(self) -> None:
        """Single-shot timer callback: repeat the full shutdown close attempt.

        Phase 10K.4R: every retry re-runs the unresolved-connection cleanup via
        :meth:`_attempt_database_close`, so a handle that failed to close on the
        first attempt (and on earlier retries) is retried until it really closes.
        Only one attempt runs at a time; the retry is re-armed only after this
        attempt fails to complete the shutdown.
        """
        self._db_close_retry_scheduled = False
        if self._shutdown_finalized:
            return
        self._attempt_database_close()

    def _report_database_close_failure(self, exc: Exception) -> None:
        """Report a non-modal status message for an unexpected close failure."""
        self.statusBar().showMessage(
            "The database could not be closed cleanly yet "
            f"({type(exc).__name__}); retrying before exit…", 0)

    def _complete_shutdown(self) -> None:
        """Finalize shutdown after the database has closed successfully."""
        if self._shutdown_finalized:
            return
        # Mark the shutdown finalized *before* asking Qt to close: the resulting
        # re-entrant closeEvent must accept the event instead of starting the
        # whole drain sequence over again.  Pending state is cleared only here,
        # after a successful close -- never on a failed attempt.
        self._shutdown_finalized = True
        self._db_close_retry_scheduled = False
        self._shutdown_pending = False
        # Let Qt close the window normally now.
        self.close()


def database_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "AtomicLab" / "atomic-lab.db"


def _write_measurement_startup_marker(stage: str, path: Path) -> None:
    marker_root = os.environ.get("ATOMIC_LAB_STARTUP_MARKER_ROOT")
    if not marker_root:
        return
    run_id = os.environ.get("ATOMIC_LAB_MEASUREMENT_RUN_ID")
    if not run_id:
        raise RuntimeError(
            "ATOMIC_LAB_MEASUREMENT_RUN_ID is required when startup markers are enabled"
        )
    marker_names = {
        "database_path_validated": "database_path_validated.json",
        "database_preflight_complete": "database_preflight_complete.json",
        "database_initialized": "database_initialized.json",
    }
    try:
        filename = marker_names[stage]
    except KeyError as exc:
        raise ValueError(f"Unknown startup initialization stage: {stage}") from exc
    marker = {
        "process_id": os.getpid(),
        "run_id": run_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "resolved_database_path": str(path.resolve()),
        "initialization_stage": stage,
    }
    marker_path = Path(marker_root) / filename
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    with marker_path.open("x", encoding="utf-8") as marker_file:
        json.dump(marker, marker_file, sort_keys=True)
        marker_file.write("\n")
        marker_file.flush()
        os.fsync(marker_file.fileno())


def _self_test_report_path(argv: list[str]) -> str | None:
    """Return the report path when ``--self-test`` was requested, else ``None``.

    ``--self-test`` runs the packaged storage self-test with no report file;
    ``--self-test=PATH`` also writes a JSON report there. Any other argument -
    including none - leaves the application on its normal startup path.
    """
    for argument in argv:
        if argument == "--self-test":
            return ""
        if argument.startswith("--self-test="):
            return argument.split("=", 1)[1]
    return None


def _close_database_safely(database: Database) -> None:
    """Close the shared database at shutdown, tolerating a reader-drain timeout.

    Phase 10K.2: :meth:`Database.close` raises :class:`SharedReadersBusy` when
    readers have not drained within its bounded wait.  At process exit there is
    nobody left to retry -- the OS reclaims the handle -- so a deferred drain is
    logged rather than propagated.  Calling close on an already-closed connection
    is also handled gracefully.
    """
    try:
        database.close()
    except SharedReadersBusy as exc:
        LOGGER.error(
            "Database could not be closed cleanly at shutdown (a shared reader was "
            "still active); leaving the connection intact for the OS to reclaim: %s",
            exc,
        )
    except Exception:
        # Ignore double-close or other post-shutdown errors.
        pass


def main() -> int:
    # The packaged storage self-test short-circuits before Qt starts, so the
    # frozen build can be verified headlessly (see ``storage/self_test.py``).
    self_test_report = _self_test_report_path(sys.argv)
    if self_test_report is not None:
        return run_storage_self_test(self_test_report or None)
    app = QApplication(sys.argv)
    _icon_path = Path(__file__).resolve().parent / 'assets' / 'icon' / 'atomic-lab.ico'
    if hasattr(app, 'setWindowIcon'):
        app.setWindowIcon(QIcon(str(_icon_path)))
    load_application_fonts()
    app.setStyle("Fusion")
    path = database_path()
    try:
        validate_expected_database_path(path)
    except ValueError as exc:
        QMessageBox.critical(None, "Atomic Lab database error", str(exc))
        return 1
    try:
        _write_measurement_startup_marker("database_path_validated", path)
    except (OSError, RuntimeError, ValueError) as exc:
        LOGGER.exception("Could not publish database path validation marker")
        QMessageBox.critical(None, "Atomic Lab startup error", str(exc))
        return 1
    # Read-only preflight: never open a writable handle (or enable WAL) for a
    # database this build cannot safely migrate.
    state = peek_database_state(path)
    if state.readable and state.version is not None and state.version > SCHEMA_VERSION:
        QMessageBox.critical(
            None,
            "Atomic Lab database error",
            f"The database schema ({state.version}) is newer than this version of "
            f"Atomic Lab supports ({SCHEMA_VERSION}). Please update Atomic Lab.",
        )
        return 1
    if requires_protected_upgrade(state) and not MIGRATION_UPGRADE_ENABLED:
        QMessageBox.critical(
            None,
            "Atomic Lab database error",
            "This database needs an upgrade that is not yet enabled in this build. "
            "Your data has not been modified.",
        )
        return 1
    try:
        _write_measurement_startup_marker("database_preflight_complete", path)
    except (OSError, RuntimeError, ValueError) as exc:
        LOGGER.exception("Could not publish database preflight marker")
        QMessageBox.critical(None, "Atomic Lab startup error", str(exc))
        return 1
    database = Database(path)
    try:
        database.migrate()
        # Essential schema compatibility must be verified before normal startup;
        # Explorer index maintenance is tracked separately and never blocks this.
        if not database.schema_compatibility_ready():
            raise RuntimeError(
                "Database schema or migration metadata is not ready for startup."
            )
        _write_measurement_startup_marker("database_initialized", path)
        opened_marker = os.environ.get("ATOMIC_LAB_DB_OPENED_MARKER")
        if opened_marker:
            marker_path = Path(opened_marker)
            with marker_path.open("x", encoding="utf-8") as marker_file:
                marker = {
                    "process_id": os.getpid(),
                    "run_id": os.environ.get("ATOMIC_LAB_MEASUREMENT_RUN_ID"),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "resolved_database_path": str(database.path.resolve()),
                    "initialization_stage": "database_initialized",
                }
                json.dump(marker, marker_file, sort_keys=True)
                marker_file.write("\n")
                marker_file.flush()
                os.fsync(marker_file.fileno())
    except Exception as exc:
        QMessageBox.critical(None, "Atomic Lab database error", str(exc))
        _close_database_safely(database)
        return 1

    # Check if performance instrumentation is enabled
    enable_perf = os.environ.get("ATOMIC_LAB_PERF") == "1"
    perf_collector = None
    if enable_perf:
        from atomic_lab.gui.perf_instrument import PerformanceCollector
        perf_collector = PerformanceCollector()

    window = MainWindow(database, find_engine(), first_run=True)
    if hasattr(window, 'setWindowIcon'):
        window.setWindowIcon(app.windowIcon())

    # Inject instrumentation if enabled
    if enable_perf and perf_collector is not None:
        window._perf_collector = perf_collector
        perf_collector.activate()

        # Inject independent paint trackers for each board widget
        window.analysis_page.board_widget._perf_paint_tracker = perf_collector.paint_registry.get_tracker("analysis_board")
        window.review_page.board._perf_paint_tracker = perf_collector.paint_registry.get_tracker("review_board")
        window.training_page.board._perf_paint_tracker = perf_collector.paint_registry.get_tracker("training_board")

        # Inject operation timer into pages
        window.analysis_page._perf_operation_timer = perf_collector.operation_timer
        window.explore_page._perf_operation_timer = perf_collector.operation_timer
        window.training_page._perf_operation_timer = perf_collector.operation_timer

    window.show()
    # Surface an interrupted prior maintenance run before any worker rewinds it,
    # so the user is told their data is safe and the work will resume.
    window.announce_interrupted_maintenance()
    # Only now that the window is on screen does the durable Explorer coverage
    # reconciliation start, on its own worker: a pre-v10 corpus is reconciled in
    # the background instead of blocking startup.
    window.start_background_maintenance()
    if (
        enable_perf
        and perf_collector is not None
        and os.environ.get("ATOMIC_LAB_IDLE_MEASUREMENT") == "1"
    ):
        measurement_timer = perf_collector.measurement_timer
        measurement_timer.setParent(window)

        def finish_idle_measurement() -> None:
            perf_collector.stop_measurement_window()
            idle_report_path = Path(
                os.environ.get(
                    "ATOMIC_LAB_IDLE_REPORT",
                    Path.home() / "atomic-lab-idle-measurement.json",
                )
            )
            if perf_collector.save_measurement_report(idle_report_path):
                print(f"Idle measurement report saved to: {idle_report_path}")

        def finish_idle_measurement_at_deadline() -> None:
            remaining_ns = perf_collector.finish_measurement_window_if_due()
            if remaining_ns > 0:
                remaining_ms = max(1, (remaining_ns + 999_999) // 1_000_000)
                measurement_timer.start(int(remaining_ms))
                return
            finish_idle_measurement()

        measurement_timer.timeout.connect(finish_idle_measurement_at_deadline)

        def confirm_readiness_and_start() -> None:
            answer = QMessageBox.question(
                window,
                "Idle performance measurement",
                "Wait until Atomic Lab has fully settled, then select Yes. "
                "The 60-second measurement will finish automatically.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            deadline_ns = perf_collector.start_measurement_window()
            clock_ns = perf_collector.measurement_window.clock_ns
            remaining_ms = max(
                1,
                (deadline_ns - clock_ns() + 999_999) // 1_000_000,
            )
            measurement_timer.start(int(remaining_ms))

        try:
            readiness_delay_seconds = max(
                0.0,
                float(os.environ.get("ATOMIC_LAB_IDLE_READINESS_DELAY_SECONDS", "1")),
            )
        except ValueError:
            readiness_delay_seconds = 10.0
        QTimer.singleShot(
            int(readiness_delay_seconds * 1000),
            confirm_readiness_and_start,
        )
    result = app.exec()

    # Save performance report if instrumentation was enabled (best-effort)
    if enable_perf and perf_collector is not None:
        try:
            report_path = Path(
                os.environ.get(
                    "ATOMIC_LAB_PERF_REPORT",
                    Path.home() / "atomic-lab-perf-report.json",
                )
            )
            if perf_collector.save_report(report_path):
                print(f"Performance report saved to: {report_path}")
        except Exception as e:
            LOGGER.warning(f"Failed to save performance report: {e}")

    _close_database_safely(database)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
