from __future__ import annotations

import io
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, time, timezone
from pathlib import Path

import chess
from PySide6.QtCore import QDate, QObject, QRunnable, QThreadPool, QTimer, Signal, Slot, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import board_from_fen
from atomic_lab.engine.uci import EngineSettings, UCIEngine
from atomic_lab.gui.layout_parts import page_root
from atomic_lab.gui.wheel_safe import WheelSafeComboBox, WheelSafeSpinBox
from atomic_lab.importing.chesscom import ChessComClient
from atomic_lab.importing.chesscom_importer import import_chesscom_user_games
from atomic_lab.importing.lichess import ImportEstimate, LichessClient, format_byte_size
from atomic_lab.importing.lichess_importer_ownership import (
    stage_and_import_lichess_run,
)
from atomic_lab.importing.pgn_importer import _iter_pgn_blocks, import_pgn_file, store_pgn_text
from atomic_lab.review.pgn import PGNError, export_session, parse_pgn
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    ImportJobRecord,
    ImportRepository,
    ImportedGameRecord,
    LichessRunSummary,
    SettingsRepository,
)
from atomic_lab.training.service import (
    PlayerAnalysisProgress,
    PlayerQuizResult,
    TrainingService,
)

LARGE_IMPORT_WARNING_BYTES = 120 * 1024 * 1024

# The Imported Games browser renders records incrementally so the UI stays
# responsive against a million-game corpus. Only this many rows are materialised
# per page; the rest are fetched on demand via the "Load more" button using
# cursor (keyset) pagination.
GAMES_PAGE_SIZE = 500


class _ImportWorkerSignals(QObject):
    progress = Signal(object)
    result = Signal(object)
    error = Signal(str)


class _ImportWorker(QRunnable):
    def __init__(self, function: Callable[[Callable[[ImportJobRecord], None]], ImportJobRecord]) -> None:
        super().__init__()
        self.function = function
        self.signals = _ImportWorkerSignals()

    @Slot()
    def run(self) -> None:
        try:
            result = self.function(self.signals.progress.emit)
        except Exception as exc:
            self.signals.error.emit(str(exc))
        else:
            self.signals.result.emit(result)


class _ProbeSignals(QObject):
    result = Signal(object)
    error = Signal(str)


class _ProbeWorker(QRunnable):
    def __init__(self, function: Callable[[], ImportEstimate]) -> None:
        super().__init__()
        self.function = function
        self.signals = _ProbeSignals()

    @Slot()
    def run(self) -> None:
        try:
            res = self.function()
        except Exception as exc:
            self.signals.error.emit(str(exc))
        else:
            self.signals.result.emit(res)


class _LichessRunsSignals(QObject):
    result = Signal(object)
    error = Signal(str)


class _LichessRunsWorker(QRunnable):
    def __init__(self, function: Callable[[], list[LichessRunSummary]]) -> None:
        super().__init__()
        self.function = function
        self.signals = _LichessRunsSignals()

    @Slot()
    def run(self) -> None:
        try:
            runs = self.function()
        except Exception as exc:
            self.signals.error.emit(str(exc))
        else:
            self.signals.result.emit(runs)


class _LichessPipelineSignals(QObject):
    result = Signal(object)
    error = Signal(str)


class _LichessPipelineWorker(QRunnable):
    def __init__(self, function: Callable[[], object]) -> None:
        super().__init__()
        self.function = function
        self.signals = _LichessPipelineSignals()

    @Slot()
    def run(self) -> None:
        try:
            result = self.function()
        except Exception as exc:
            self.signals.error.emit(str(exc))
        else:
            self.signals.result.emit(result)


class _QuizStateSignals(QObject):
    result = Signal(object)
    error = Signal(object)


class _QuizStateWorker(QRunnable):
    def __init__(self, username: str, function: Callable[[], bool]) -> None:
        super().__init__()
        self.username = username
        self.function = function
        self.signals = _QuizStateSignals()

    @Slot()
    def run(self) -> None:
        try:
            has_games = self.function()
        except Exception as exc:
            self.signals.error.emit((self.username, str(exc)))
        else:
            self.signals.result.emit((self.username, has_games))


class _PlayerQuizSignals(QObject):
    progress = Signal(object)
    result = Signal(object)
    error = Signal(str)


class _PlayerQuizWorker(QRunnable):
    def __init__(self, function: Callable[[Callable[[PlayerAnalysisProgress], None]], PlayerQuizResult]) -> None:
        super().__init__()
        self.function = function
        self.signals = _PlayerQuizSignals()

    @Slot()
    def run(self) -> None:
        try:
            result = self.function(self.signals.progress.emit)
        except Exception as exc:
            self.signals.error.emit(str(exc))
        else:
            self.signals.result.emit(result)


class ImportPage(QWidget):
    quizzes_created = Signal(str, int)
    import_completed = Signal()
    open_game_in_analysis = Signal(str, object)
    open_game_in_review = Signal(str, object, object)

    def __init__(
        self,
        database: Database,
        engine_path: Path | None = None,
        parent: QWidget | None = None,
        *,
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)
        self.database = database
        self.engine_path = engine_path
        self.repository = ImportRepository(database)
        self.settings_repo = SettingsRepository(database)
        self.training_service = TrainingService(database)
        self.cancel_event = threading.Event()
        self._worker: QRunnable | None = None
        self._running = False
        self._shutting_down = False
        self._loaded = False
        self._last_lichess_username: str | None = None
        self._pending_import_params: tuple[str, str, datetime, datetime, int | None] | None = None
        self._quiz_state_loading = False
        self._quiz_state_worker: QRunnable | None = None
        self._lichess_runs: list[LichessRunSummary] = []
        self._lichess_runs_loading = False
        self._lichess_runs_worker: QRunnable | None = None
        self._active_lichess_run_id: str | None = None
        self._lichess_pause_requested = False
        self._lichess_pause_event = threading.Event()
        self._lichess_pause_persisted = threading.Event()
        self._lichess_pipeline_worker: QRunnable | None = None
        self._lichess_progress_timer = QTimer(self)
        self._lichess_progress_timer.setInterval(1200)
        self._lichess_progress_timer.timeout.connect(
            lambda: self._request_lichess_runs(reset=True)
        )
        self._loaded_games: list[ImportedGameRecord] = []
        self._games_cursor: tuple[int, int] | None = None
        self._games_total = 0
        self._games_filter_user: str | None = None
        # Debounce the per-keystroke quiz-button database lookup.
        self._quiz_state_timer = QTimer(self)
        self._quiz_state_timer.setSingleShot(True)
        self._quiz_state_timer.setInterval(300)
        self._quiz_state_timer.timeout.connect(self._update_quiz_button_state)
        self._build_ui()
        if not defer_initial_load:
            self._refresh()

    def ensure_loaded(self) -> None:
        """Load the corpus summary once, on first visit.

        ``_refresh`` runs several aggregate ``COUNT(*)`` queries that can be slow
        on a million-game corpus, so the main window defers it until the page is
        actually visible.
        """
        if not self._loaded:
            self._refresh()
        else:
            self._request_lichess_runs(reset=True)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        # The import controls and the games tables are tall; a scroll area keeps
        # the bottom of the tables reachable instead of clipping them.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        container = QWidget()
        root = page_root(container)
        title = QLabel("Import Games (Lichess & Chess.com)")
        title.setObjectName("Title")
        root.addWidget(title)
        help_label = QLabel(
            "Import Atomic Chess games from local PGN files, Lichess, or Chess.com. "
            "Browse any player's imported games below and open them in Analysis or Game Review."
        )
        help_label.setWordWrap(True)
        help_label.setObjectName("Muted")
        root.addWidget(help_label)

        self.stats_label = QLabel()
        self.stats_label.setObjectName("SectionTitle")
        root.addWidget(self.stats_label)

        # Informational (not an error) notice: automated Chess.com importing is
        # temporarily unavailable, but Chess.com games are still fully supported
        # through the manual PGN workflow below.
        self.chesscom_notice = QLabel(
            "<b>Chess.com manual import</b><br>"
            "Automatic Chess.com importing is temporarily unavailable due to integration "
            "limitations. You can still import your Chess.com games by copying or exporting "
            "their PGN and pasting it into Atomic Lab's manual PGN importer below."
        )
        self.chesscom_notice.setObjectName("ChesscomManualImportNotice")
        self.chesscom_notice.setTextFormat(Qt.TextFormat.RichText)
        self.chesscom_notice.setWordWrap(True)
        self.chesscom_notice.setStyleSheet(
            "background:#eef3ff; color:#1b2a4a; border:1px solid #b8c8ea;"
            "padding:6px 10px; border-radius:6px;"
        )
        root.addWidget(self.chesscom_notice)

        # Manual PGN importer: the reliable alternative to automated Chess.com
        # importing. Accepts one game or several pasted Chess.com/Lichess Atomic PGNs.
        manual_group = QGroupBox("Manual PGN (paste)")
        manual_layout = QVBoxLayout(manual_group)
        manual_help = QLabel(
            "Paste a Chess.com or Lichess Atomic PGN here and import it directly. "
            "Standard Chess PGNs are rejected with an explanation (they are never treated as Atomic)."
        )
        manual_help.setObjectName("Muted")
        manual_help.setWordWrap(True)
        manual_layout.addWidget(manual_help)
        self.manual_pgn_edit = QTextEdit()
        self.manual_pgn_edit.setPlaceholderText(
            "Paste a Chess.com or Lichess Atomic PGN here, then click 'Import pasted PGN'."
        )
        self.manual_pgn_edit.setMinimumHeight(90)
        manual_layout.addWidget(self.manual_pgn_edit)
        manual_actions = QHBoxLayout()
        manual_actions.addStretch(1)
        self.manual_import_button = QPushButton("Import pasted PGN")
        manual_actions.addWidget(self.manual_import_button)
        manual_layout.addLayout(manual_actions)
        root.addWidget(manual_group)

        local_group = QGroupBox("Local PGN collection")
        local_layout = QHBoxLayout(local_group)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("Choose a .pgn file")
        self.path_edit.setReadOnly(True)
        self.browse_button = QPushButton("Browse…")
        self.import_button = QPushButton("Import collection")
        self.resume_button = QPushButton("Resume last local import")
        for widget in (
            self.path_edit,
            self.browse_button,
            self.import_button,
            self.resume_button,
        ):
            local_layout.addWidget(widget)
        root.addWidget(local_group)

        api_group = QGroupBox("Online Player Import (Lichess)")
        api_form = QFormLayout(api_group)
        self.api_source = WheelSafeComboBox()
        # Automated Chess.com archive importing is temporarily withdrawn; only
        # Lichess remains as a selectable automated source. The Chess.com client
        # and importer stay in the codebase for a possible future restoration.
        self.api_source.addItems(["Lichess"])
        self.username_edit = QLineEdit()
        self.username_edit.setPlaceholderText("Lichess username")
        self.since_edit = QDateEdit()
        self.since_edit.setCalendarPopup(True)
        self.since_edit.setDisplayFormat("yyyy-MM-dd")
        self.until_edit = QDateEdit()
        self.until_edit.setCalendarPopup(True)
        self.until_edit.setDisplayFormat("yyyy-MM-dd")
        today = QDate.currentDate()
        self.since_edit.setDate(today.addYears(-1))
        self.until_edit.setDate(today)
        self.max_spin = WheelSafeSpinBox()
        self.max_spin.setRange(0, 1_000_000)
        self.max_spin.setSpecialValueText("All")
        self.max_spin.setValue(0)
        api_form.addRow("Source", self.api_source)
        api_form.addRow("Username", self.username_edit)
        api_form.addRow("Since", self.since_edit)
        api_form.addRow("Until", self.until_edit)
        api_form.addRow("Maximum games", self.max_spin)

        api_actions = QHBoxLayout()
        self.api_import_button = QPushButton("Import from Lichess")
        self.quiz_button = QPushButton("Create mistake quizzes for this user")
        self.quiz_button.setEnabled(False)
        self.view_player_games_button = QPushButton("View player games")
        api_actions.addWidget(self.api_import_button)
        api_actions.addWidget(self.quiz_button)
        api_actions.addWidget(self.view_player_games_button)
        api_actions.addStretch(1)
        api_form.addRow(api_actions)
        root.addWidget(api_group)

        progress_row = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.hide()
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        progress_row.addWidget(self.progress_bar, 1)
        progress_row.addWidget(self.cancel_button)
        root.addLayout(progress_row)
        self.status_label = QLabel("No import running")
        self.status_label.setObjectName("Muted")
        root.addWidget(self.status_label)

        self.tabs = QTabWidget()

        # Tab 1: Imported Games Browser
        games_tab = QWidget()
        games_layout = QVBoxLayout(games_tab)
        games_filter = QHBoxLayout()
        self.player_filter_edit = QLineEdit()
        self.player_filter_edit.setPlaceholderText("Filter imported games by player username (blank = all)")
        self.filter_games_button = QPushButton("Filter")
        self.open_analysis_button = QPushButton("Inspect in Analysis")
        self.open_review_button = QPushButton("Open in Game Review")
        self.open_analysis_button.setEnabled(False)
        self.open_review_button.setEnabled(False)
        games_filter.addWidget(self.player_filter_edit, 1)
        games_filter.addWidget(self.filter_games_button)
        games_filter.addWidget(self.open_analysis_button)
        games_filter.addWidget(self.open_review_button)
        games_layout.addLayout(games_filter)

        self.games_count_label = QLabel("Showing 0 imported games")
        self.games_count_label.setObjectName("Muted")
        games_layout.addWidget(self.games_count_label)

        self.games_table = QTableWidget(0, 7)
        self.games_table.setHorizontalHeaderLabels(
            ["White (Elo)", "Black (Elo)", "Result", "Time", "Date", "Source", "Analyzed"]
        )
        self.games_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.games_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.games_table.horizontalHeader().setStretchLastSection(True)
        games_layout.addWidget(self.games_table, 1)
        # Incremental loading: the table never renders the whole corpus at once.
        self.load_more_button = QPushButton("Load more")
        self.load_more_button.setVisible(False)
        games_layout.addWidget(self.load_more_button)
        self.tabs.addTab(games_tab, "Imported Games")

        # Tab 2: Import Jobs History
        jobs_tab = QWidget()
        jobs_layout = QVBoxLayout(jobs_tab)
        self.jobs_table = QTableWidget(0, 6)
        self.jobs_table.setHorizontalHeaderLabels(
            ["Source", "Status", "Processed", "Imported", "Skipped", "Positions"]
        )
        self.jobs_table.horizontalHeader().setStretchLastSection(True)
        self.jobs_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        jobs_layout.addWidget(self.jobs_table, 1)
        self.tabs.addTab(jobs_tab, "Import Jobs")

        lichess_tab = QWidget()
        lichess_layout = QVBoxLayout(lichess_tab)
        self.lichess_runs_label = QLabel(
            "Persistent Lichess runs, grouped by account"
        )
        self.lichess_runs_label.setObjectName("Muted")
        lichess_layout.addWidget(self.lichess_runs_label)
        self.lichess_runs_tree = QTreeWidget()
        self.lichess_runs_tree.setColumnCount(5)
        self.lichess_runs_tree.setHeaderLabels(
            [
                "Account / run",
                "Status",
                "Received / staged / processed",
                "Imported / duplicate / filtered / rejected / failed",
                "Source total / details",
            ]
        )
        self.lichess_runs_tree.setAlternatingRowColors(True)
        self.lichess_runs_tree.setUniformRowHeights(True)
        self.lichess_runs_tree.header().setStretchLastSection(True)
        lichess_layout.addWidget(self.lichess_runs_tree, 1)
        run_actions = QHBoxLayout()
        self.start_lichess_run_button = QPushButton("Start new Lichess import")
        self.pause_lichess_run_button = QPushButton("Pause")
        self.resume_lichess_run_button = QPushButton("Resume / retry selected")
        self.cancel_lichess_run_button = QPushButton("Cancel")
        self.refresh_lichess_runs_button = QPushButton("Refresh")
        self.load_more_lichess_runs_button = QPushButton("Load more runs")
        self.pause_lichess_run_button.setEnabled(False)
        self.resume_lichess_run_button.setEnabled(False)
        self.cancel_lichess_run_button.setEnabled(False)
        self.load_more_lichess_runs_button.setVisible(False)
        for button in (
            self.start_lichess_run_button,
            self.pause_lichess_run_button,
            self.resume_lichess_run_button,
            self.cancel_lichess_run_button,
            self.refresh_lichess_runs_button,
            self.load_more_lichess_runs_button,
        ):
            run_actions.addWidget(button)
        run_actions.addStretch(1)
        lichess_layout.addLayout(run_actions)
        self.tabs.addTab(lichess_tab, "Lichess Runs")

        root.addWidget(self.tabs, 1)

        scroll.setWidget(container)
        outer.addWidget(scroll)

        self.browse_button.clicked.connect(self._browse)
        self.import_button.clicked.connect(lambda: self._start_local())
        self.resume_button.clicked.connect(lambda: self._start_local(resume=True))
        self.manual_import_button.clicked.connect(self._start_manual_pgn)
        self.api_source.currentTextChanged.connect(self._on_api_source_changed)
        self.api_import_button.clicked.connect(self._start_api)
        self.quiz_button.clicked.connect(self._create_quizzes_for_user)
        self.view_player_games_button.clicked.connect(self._filter_by_api_username)
        self.cancel_button.clicked.connect(self._cancel)
        self.username_edit.textChanged.connect(self._quiz_state_timer.start)
        self.filter_games_button.clicked.connect(self._refresh_games_table)
        self.player_filter_edit.returnPressed.connect(self._refresh_games_table)
        self.load_more_button.clicked.connect(self._load_more_games)
        self.games_table.itemSelectionChanged.connect(self._update_game_action_buttons)
        self.games_table.cellDoubleClicked.connect(lambda _r, _c: self._open_selected_in_review())
        self.open_analysis_button.clicked.connect(self._inspect_selected_in_analysis)
        self.open_review_button.clicked.connect(self._open_selected_in_review)
        self.start_lichess_run_button.clicked.connect(self._start_new_lichess_run)
        self.pause_lichess_run_button.clicked.connect(self._pause_lichess_run)
        self.resume_lichess_run_button.clicked.connect(self._resume_selected_lichess_run)
        self.cancel_lichess_run_button.clicked.connect(self._cancel_lichess_run)
        self.load_more_lichess_runs_button.clicked.connect(
            lambda: self._request_lichess_runs(reset=False)
        )
        self.refresh_lichess_runs_button.clicked.connect(
            lambda: self._request_lichess_runs(reset=True)
        )
        self.lichess_runs_tree.itemSelectionChanged.connect(
            self._update_lichess_run_actions
        )

    def _on_api_source_changed(self, source: str) -> None:
        self.api_import_button.setText(f"Import from {source}")
        self.username_edit.setPlaceholderText(f"{source} username")

    def _update_quiz_button_state(self) -> None:
        if self._shutting_down or self._running:
            self.quiz_button.setEnabled(False)
            return
        username = self.username_edit.text().strip() or self._last_lichess_username
        if not username:
            self.quiz_button.setEnabled(False)
            return
        self.quiz_button.setEnabled(False)
        if self._quiz_state_loading:
            return
        self._quiz_state_loading = True
        worker = _QuizStateWorker(
            username,
            lambda: bool(
                self.repository.games_for_player(
                    username, unanalyzed_only=False, limit=1
                )
            ),
        )
        worker.signals.result.connect(self._on_quiz_state_loaded)
        worker.signals.error.connect(self._on_quiz_state_failed)
        self._quiz_state_worker = worker
        QThreadPool.globalInstance().start(worker)

    @Slot(object)
    def _on_quiz_state_loaded(self, result: object) -> None:
        self._quiz_state_loading = False
        self._quiz_state_worker = None
        if self._shutting_down:
            return
        username, has_games = result
        current_username = (
            self.username_edit.text().strip() or self._last_lichess_username
        )
        if username != current_username:
            self._quiz_state_timer.start()
            return
        self.quiz_button.setEnabled(not self._running and has_games)
        self.quiz_button.setToolTip(
            "Create quizzes from this player's imported games"
            if has_games
            else "No imported games are available for this player"
        )

    @Slot(object)
    def _on_quiz_state_failed(self, error: object) -> None:
        self._quiz_state_loading = False
        self._quiz_state_worker = None
        if self._shutting_down:
            return
        username, message = error
        current_username = (
            self.username_edit.text().strip() or self._last_lichess_username
        )
        if username != current_username:
            self._quiz_state_timer.start()
            return
        self.quiz_button.setEnabled(False)
        self.quiz_button.setToolTip(f"Could not check imported games: {message}")
        self.status_label.setText(f"Could not check imported games for {username}: {message}")

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose Atomic Chess PGN collection",
            "",
            "PGN files (*.pgn);;All files (*.*)",
        )
        if path:
            self.path_edit.setText(path)

    def _refresh(self) -> None:
        self._loaded = True
        stats = self.repository.corpus_stats()
        self.stats_label.setText(
            f"Jobs: {stats.jobs} • Games: {stats.games} • "
            f"Positions: {stats.positions} • Quizzed: {stats.quizzed_positions}"
        )
        jobs = self.repository.list_jobs(limit=30)
        self.jobs_table.setRowCount(0)
        for row, job in enumerate(jobs):
            self.jobs_table.insertRow(row)
            values = [
                job.source_name,
                job.status,
                str(job.processed_games),
                str(job.imported_games),
                str(job.skipped_games),
                str(job.positions_added),
            ]
            for column, value in enumerate(values):
                self.jobs_table.setItem(row, column, QTableWidgetItem(value))
        resumable = self.repository.latest_resumable("local_pgn")
        self.resume_button.setEnabled(not self._running and resumable is not None)
        if resumable is not None:
            self.resume_button.setToolTip(resumable.source_name)
        self._refresh_games_table()
        self._update_quiz_button_state()
        self._request_lichess_runs(reset=True)

    def _request_lichess_runs(self, *, reset: bool) -> None:
        if self._shutting_down or self._lichess_runs_loading:
            return
        self._lichess_runs_loading = True
        offset = 0 if reset else len(self._lichess_runs)
        worker = _LichessRunsWorker(
            lambda: self.repository.list_lichess_runs(limit=100, offset=offset)
        )
        worker.signals.result.connect(self._on_lichess_runs_loaded)
        worker.signals.error.connect(self._on_lichess_runs_failed)
        self._lichess_runs_worker = worker
        QThreadPool.globalInstance().start(worker)

    @Slot(object)
    def _on_lichess_runs_loaded(self, result: object) -> None:
        self._lichess_runs_loading = False
        self._lichess_runs_worker = None
        if self._shutting_down:
            return
        runs = result
        known = {summary.run.run_id: summary for summary in self._lichess_runs}
        known.update({summary.run.run_id: summary for summary in runs})
        self._lichess_runs = sorted(
            known.values(),
            key=lambda summary: summary.run.job.id,
            reverse=True,
        )
        self._render_lichess_runs()
        self.lichess_runs_label.setText(
            f"{len(self._lichess_runs)} persistent Lichess run(s); "
            "source totals are shown only when authoritative"
        )
        self.load_more_lichess_runs_button.setVisible(len(runs) == 100)
        self._update_active_lichess_progress()
        self._update_lichess_run_actions()

    @Slot(str)
    def _on_lichess_runs_failed(self, message: str) -> None:
        self._lichess_runs_loading = False
        self._lichess_runs_worker = None
        if self._shutting_down:
            return
        self.lichess_runs_label.setText(f"Could not load Lichess runs: {message}")

    def _render_lichess_runs(self) -> None:
        expanded_accounts = {
            self.lichess_runs_tree.topLevelItem(index).text(0)
            for index in range(self.lichess_runs_tree.topLevelItemCount())
            if self.lichess_runs_tree.topLevelItem(index).isExpanded()
        }
        selected_id = self._selected_lichess_run_id()
        self.lichess_runs_tree.clear()
        groups: dict[str, QTreeWidgetItem] = {}
        selected_item: QTreeWidgetItem | None = None
        for summary in self._lichess_runs:
            account = summary.run.account
            group = groups.get(account)
            if group is None:
                group = QTreeWidgetItem([account, "", "", "", ""])
                group.setFirstColumnSpanned(True)
                self.lichess_runs_tree.addTopLevelItem(group)
                groups[account] = group
            created = summary.run.job.created_at
            try:
                created_label = datetime.fromisoformat(
                    created.replace("Z", "+00:00")
                ).astimezone().strftime("%Y-%m-%d %H:%M")
            except (AttributeError, ValueError):
                created_label = f"Run {summary.run.job.id}"
            identity = summary.run.export_identity or {}
            maximum = identity.get("user_maximum")
            run_label = (
                f"Import {created_label}"
                + (f" • cap {maximum}" if isinstance(maximum, int) else "")
            )
            status = self._lichess_run_display_status(summary)
            total = (
                str(summary.run.total_games)
                if summary.run.stream_complete
                and summary.run.total_games is not None
                else "unknown"
            )
            total_label = f"Source total: {total}"
            if summary.run.stream_termination == "user_maximum_reached":
                total_label += " (cap reached; not exhaustion)"

            def format_bound(value: object) -> str:
                if value is None:
                    return "any"
                if isinstance(value, int):
                    try:
                        return datetime.fromtimestamp(
                            value / 1000, tz=timezone.utc
                        ).strftime("%Y-%m-%d")
                    except (OverflowError, OSError, ValueError):
                        return "invalid"
                return "unknown"

            identity_text = (
                f"Atomic • since {format_bound(identity.get('since'))} • "
                f"until {format_bound(identity.get('until'))} • "
                f"user cap {maximum if isinstance(maximum, int) else 'none'}"
            )
            if summary.errors:
                identity_text += "; " + " | ".join(summary.errors)
            item = QTreeWidgetItem(
                [
                    run_label,
                    status,
                    f"{summary.received_games} / {summary.staged_games} / "
                    f"{summary.processed_games}",
                    f"{summary.imported_games} / {summary.duplicate_games} / "
                    f"{summary.filtered_games} / {summary.rejected_games} / "
                    f"{summary.failed_games}",
                    total_label,
                ]
            )
            item.setData(0, Qt.ItemDataRole.UserRole, summary.run.run_id)
            item.setToolTip(
                0,
                f"Run ID: {summary.run.run_id}\n"
                f"Frozen export identity: {identity!r}\n"
                f"Termination: {summary.run.stream_termination or 'not terminated'}\n"
                f"{identity_text}",
            )
            item.setToolTip(4, identity_text)
            group.addChild(item)
            if summary.run.run_id == selected_id:
                selected_item = item
        for account, group in groups.items():
            group.setExpanded(account in expanded_accounts or not expanded_accounts)
        if not self._lichess_runs:
            empty = QTreeWidgetItem(["No Lichess runs yet"])
            self.lichess_runs_tree.addTopLevelItem(empty)
        if selected_item is not None:
            self.lichess_runs_tree.setCurrentItem(selected_item)

    def _selected_lichess_run_id(self) -> str | None:
        item = self.lichess_runs_tree.currentItem()
        if item is None or item.parent() is None:
            return None
        run_id = item.data(0, Qt.ItemDataRole.UserRole)
        return run_id if isinstance(run_id, str) else None

    def _selected_lichess_summary(self) -> LichessRunSummary | None:
        run_id = self._selected_lichess_run_id()
        if run_id is None:
            return None
        return next(
            (summary for summary in self._lichess_runs if summary.run.run_id == run_id),
            None,
        )

    def _lichess_run_display_status(self, summary: LichessRunSummary) -> str:
        if summary.run.run_id != self._active_lichess_run_id or not self._running:
            if summary.status == "completed":
                if summary.run.stream_complete:
                    return "Completed · source exhausted"
                if summary.run.stream_termination == "user_maximum_reached":
                    return "Completed · cap reached"
            if summary.status == "interrupted" and summary.run.stream_complete:
                return "Import interrupted · source exhausted"
            if summary.status == "user_maximum_reached":
                return "User cap reached"
            return summary.status.replace("_", " ").title()
        if any(chunk.status == "importing" for chunk in summary.chunks):
            return "Importing"
        if any(
            chunk.finalization is not None
            and chunk.finalization.get("state") != "verified"
            for chunk in summary.chunks
        ):
            return "Finalizing / verifying"
        if any(chunk.status == "downloading" for chunk in summary.chunks):
            if any(chunk.progress["ndjson_received"] for chunk in summary.chunks):
                return "Staging"
            return "Downloading"
        return "Downloading"

    def _update_active_lichess_progress(self) -> None:
        run_id = self._active_lichess_run_id
        if run_id is None:
            return
        summary = next(
            (item for item in self._lichess_runs if item.run.run_id == run_id),
            None,
        )
        if summary is None:
            return
        phase = self._lichess_run_display_status(summary)
        authoritative_total = (
            summary.run.total_games if summary.run.stream_complete else None
        )
        count = (
            summary.processed_games
            if phase == "Importing"
            else summary.received_games
        )
        if isinstance(authoritative_total, int) and authoritative_total > 0:
            self.progress_bar.setRange(0, authoritative_total)
            self.progress_bar.setValue(min(count, authoritative_total))
        else:
            self.progress_bar.setRange(0, 0)
        self.status_label.setText(
            f"{phase} • downloaded {summary.received_games} • "
            f"durably staged {summary.staged_games} • "
            f"processed {summary.processed_games} • "
            f"source total {authoritative_total if authoritative_total is not None else 'unknown'}"
        )

    def _update_lichess_run_actions(self) -> None:
        summary = self._selected_lichess_summary()
        running_lichess = self._running and self._active_lichess_run_id is not None
        self.start_lichess_run_button.setEnabled(
            not self._running and not self._shutting_down
        )
        self.pause_lichess_run_button.setEnabled(
            running_lichess and not self._lichess_pause_requested
        )
        self.cancel_lichess_run_button.setEnabled(
            running_lichess and not self.cancel_event.is_set()
        )
        self.resume_lichess_run_button.setEnabled(
            not self._running and summary is not None and summary.retryable
        )
        if summary is None:
            self.resume_lichess_run_button.setToolTip(
                "Select a paused or recoverable run to resume it"
            )
        elif summary.retryable:
            self.resume_lichess_run_button.setToolTip(
                f"Resume the frozen export for {summary.run.account}"
            )
        elif summary.run.legacy_unreconciled:
            self.resume_lichess_run_button.setToolTip(
                "Cannot retry: this legacy run has no reconciled checkpoint"
            )
        elif summary.status == "completed":
            self.resume_lichess_run_button.setToolTip("This run is already completed")
        elif summary.status == "failed":
            self.resume_lichess_run_button.setToolTip(
                "This failure has no supported recoverable checkpoint"
            )
        else:
            self.resume_lichess_run_button.setToolTip("This run is not resumable")

    def _start_new_lichess_run(self) -> None:
        if self._running:
            return
        self._start_api()

    def _resume_selected_lichess_run(self) -> None:
        summary = self._selected_lichess_summary()
        if summary is None or not summary.retryable or self._running:
            return
        identity = summary.run.export_identity
        if identity is None or summary.run.legacy_unreconciled:
            return
        self.username_edit.setText(summary.run.account)
        self._last_lichess_username = summary.run.account
        self._begin_lichess_pipeline(
            summary.run.account,
            run_id=summary.run.run_id,
            since=identity["since"],
            until=identity["until"],
            max_games=identity["user_maximum"],
        )

    def _begin_lichess_pipeline(
        self,
        account: str,
        *,
        run_id: str | None = None,
        since: datetime | int | None,
        until: datetime | int | None,
        max_games: int | None,
    ) -> None:
        if self._shutting_down or self._running:
            return
        selected_run_id = run_id or str(uuid.uuid4())
        cancel_event = threading.Event()
        self.cancel_event = cancel_event
        self._active_lichess_run_id = selected_run_id
        self._lichess_pause_requested = False
        pause_event = threading.Event()
        self._lichess_pause_event = pause_event
        self._lichess_pause_persisted.clear()
        self._set_running(True)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setValue(0)
        self.status_label.setText(
            f"Downloading and staging Lichess games for {account}…"
        )
        self._request_lichess_runs(reset=True)
        self._lichess_progress_timer.start()

        if self.database.path == Path(":memory:"):
            staging_root = (
                Path.home() / "AppData" / "Roaming" / "AtomicLab" / "lichess-staging"
            )
        else:
            staging_root = self.database.path.parent / "lichess-staging"

        def execute() -> object:
            try:
                return stage_and_import_lichess_run(
                    self.repository,
                    LichessClient(),
                    staging_root,
                    account,
                    run_id=selected_run_id,
                    since=since,
                    until=until,
                    max_games=max_games,
                    cancel_event=cancel_event,
                )
            finally:
                if pause_event.is_set():
                    saved = self.repository.get_lichess_run(selected_run_id)
                    if saved is None:
                        raise RuntimeError(
                            "Lichess run was not persisted, so its pause could not be saved"
                        )
                    self.repository.pause_lichess_run(selected_run_id)
                    self._lichess_pause_persisted.set()

        worker = _LichessPipelineWorker(execute)
        worker.signals.result.connect(self._on_lichess_pipeline_done)
        worker.signals.error.connect(self._on_lichess_pipeline_failed)
        self._lichess_pipeline_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _pause_lichess_run(self) -> None:
        if not self._running or self._active_lichess_run_id is None:
            return
        self._lichess_pause_requested = True
        self._lichess_pause_event.set()
        self.cancel_event.set()
        self.pause_lichess_run_button.setEnabled(False)
        self.status_label.setText("Pausing at a safe record boundary…")

    def _cancel_lichess_run(self) -> None:
        if not self._running or self._active_lichess_run_id is None:
            return
        self.cancel_event.set()
        self.cancel_lichess_run_button.setEnabled(False)
        self.status_label.setText("Cancelling Lichess import safely…")

    @Slot(object)
    def _on_lichess_pipeline_done(self, result: object) -> None:
        self._finish_lichess_pipeline()
        importing = result.importing
        run = importing.run
        if self._lichess_pause_persisted.is_set():
            self.status_label.setText("Lichess import paused and ready to resume.")
        elif importing.cancelled:
            termination = (
                " Source stream was exhausted."
                if run.stream_complete
                else " Source total remains unknown."
            )
            self.status_label.setText(
                f"Lichess import cancelled; durable work is resumable.{termination}"
            )
        elif importing.completed_run:
            if run.stream_complete:
                ending = "source exhausted; total is exact"
            elif run.stream_termination == "user_maximum_reached":
                ending = "user cap reached; source total is unknown"
            else:
                ending = "source total is unknown"
            self.status_label.setText(
                f"Lichess import completed • {importing.records_processed} record(s) "
                f"processed • {ending}"
            )
        else:
            self.status_label.setText(
                "Lichess stream ended; source total remains unknown unless exhausted."
            )
        if self._shutting_down:
            return
        self._refresh()
        self.import_completed.emit()

    @Slot(str)
    def _on_lichess_pipeline_failed(self, message: str) -> None:
        was_paused = self._lichess_pause_persisted.is_set()
        self._finish_lichess_pipeline()
        if was_paused:
            self.status_label.setText(
                f"Lichess import paused at a safe boundary • {message}"
            )
        elif self._lichess_pause_requested:
            self.status_label.setText(
                f"Pause was requested but could not be persisted • {message}"
            )
        else:
            self.status_label.setText(f"Lichess import failed • {message}")
        if self._shutting_down:
            return
        self._refresh()
        self.import_completed.emit()
        QMessageBox.warning(
            self,
            "Lichess import paused with an issue"
            if was_paused
            else "Could not persist Lichess pause"
            if self._lichess_pause_requested
            else "Lichess import failed",
            message,
        )

    def _finish_lichess_pipeline(self) -> None:
        self._lichess_progress_timer.stop()
        self._lichess_pipeline_worker = None
        self._active_lichess_run_id = None
        self._set_running(False)
        self._request_lichess_runs(reset=True)

    def _refresh_games_table(self) -> None:
        """Reset the browser to the first page of the current filter.

        Only ``GAMES_PAGE_SIZE`` records are materialised synchronously; the
        remaining matches are loaded on demand via the "Load more" button. This
        keeps a million-game corpus from ever being rendered at once.
        """
        filter_user = self.player_filter_edit.text().strip() or None
        self._games_filter_user = filter_user
        self._games_total = self.repository.count_imported_games(username=filter_user)
        first_page = self.repository.list_imported_games(
            username=filter_user, limit=GAMES_PAGE_SIZE, include_pgn=False
        )
        self._loaded_games = []
        self._games_cursor = None
        self.games_table.setRowCount(0)
        self._append_games(first_page)
        self._update_game_action_buttons()

    def _load_more_games(self) -> None:
        """Append the next page of imported games using cursor pagination."""
        if self._games_cursor is None:
            return
        page = self.repository.list_imported_games(
            username=self._games_filter_user,
            limit=GAMES_PAGE_SIZE,
            after=self._games_cursor,
            include_pgn=False,
        )
        self._append_games(page)

    def _append_games(self, games: list[ImportedGameRecord]) -> None:
        """Render ``games`` after the rows already shown and advance the cursor."""
        if not games:
            self._update_games_header()
            return
        start = self.games_table.rowCount()
        source_labels = {
            "lichess_api": "Lichess",
            "chesscom_api": "Chess.com",
            "local_pgn": "Local PGN",
            "manual_pgn": "Manual PGN",
        }
        self.games_table.setUpdatesEnabled(False)
        try:
            for offset, game in enumerate(games):
                row = start + offset
                self.games_table.insertRow(row)
                w_name = game.white or "White"
                b_name = game.black or "Black"
                w_label = f"{w_name} ({game.white_elo})" if game.white_elo else w_name
                b_label = f"{b_name} ({game.black_elo})" if game.black_elo else b_name
                date_str = game.date_played or ""
                if not date_str and game.played_at:
                    date_str = datetime.fromtimestamp(game.played_at, tz=timezone.utc).strftime("%Y.%m.%d")
                values = [
                    w_label,
                    b_label,
                    game.result,
                    game.time_control or "—",
                    date_str or "—",
                    source_labels.get(game.source_kind, game.source_kind),
                    "Yes" if game.analyzed_game_id is not None else "No",
                ]
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, game.id)
                    self.games_table.setItem(row, column, item)
        finally:
            self.games_table.setUpdatesEnabled(True)
        self._loaded_games.extend(games)
        last = games[-1]
        self._games_cursor = (last.played_at or 0, last.id)
        self._update_games_header()

    def _update_games_header(self) -> None:
        loaded = len(self._loaded_games)
        if self._games_total > loaded:
            self.games_count_label.setText(
                f"Showing {loaded:,} of {self._games_total:,} imported game(s)"
            )
        else:
            self.games_count_label.setText(f"Showing {loaded:,} imported game(s)")
        has_more = self._games_total > loaded
        self.load_more_button.setVisible(has_more)
        self.load_more_button.setEnabled(has_more)

    def _update_game_action_buttons(self) -> None:
        has_sel = self._selected_imported_game() is not None
        self.open_analysis_button.setEnabled(has_sel)
        self.open_review_button.setEnabled(has_sel)

    def _selected_imported_game(self) -> ImportedGameRecord | None:
        row = self.games_table.currentRow()
        if row < 0 or row >= len(self._loaded_games):
            return None
        return self._loaded_games[row]

    def _build_pgn_and_headers(self, game: ImportedGameRecord) -> tuple[str, dict[str, str]]:
        # Listings omit the (large) PGN text; fetch it only for the game being opened.
        if game.pgn is None:
            full = self.repository.get_imported_game(game.id)
            if full is not None:
                game = full
        headers = {
            "White": game.white or "White",
            "Black": game.black or "Black",
            "Result": game.result or "*",
            "Variant": "Atomic",
        }
        if game.white_elo:
            headers["WhiteElo"] = game.white_elo
        if game.black_elo:
            headers["BlackElo"] = game.black_elo
        if game.time_control:
            headers["TimeControl"] = game.time_control
        if game.site:
            headers["Site"] = game.site
        if game.date_played:
            headers["Date"] = game.date_played
        if game.pgn and game.pgn.strip():
            return game.pgn, headers
        positions = self.repository.positions_for_game(game.id)
        if not positions:
            return export_session(GameSession(), white=headers["White"], black=headers["Black"], result=headers["Result"], extra_headers=headers), headers
        session = GameSession(board_from_fen(positions[0].fen))
        for pos in positions:
            try:
                session.play(pos.played_move)
            except Exception:
                break
        return export_session(
            session,
            white=headers["White"],
            black=headers["Black"],
            result=headers["Result"],
            extra_headers=headers,
        ), headers

    def _inspect_selected_in_analysis(self) -> None:
        game = self._selected_imported_game()
        if game is None:
            return
        pgn_text, headers = self._build_pgn_and_headers(game)
        self.open_game_in_analysis.emit(pgn_text, headers)

    def _open_selected_in_review(self) -> None:
        game = self._selected_imported_game()
        if game is None:
            return
        if game.source_kind == "chesscom_api":
            self._show_chesscom_review_notice(game)
            return
        pgn_text, headers = self._build_pgn_and_headers(game)
        headers["_imported_game_id"] = str(game.id)
        self.open_game_in_review.emit(pgn_text, headers, game.analyzed_game_id)

    def _show_chesscom_review_notice(self, game: ImportedGameRecord) -> None:
        """Chess.com Game Review is unreliable; offer the Analysis workaround.

        The imported game and its data are kept intact; nothing is discarded and
        no success is implied for Game Review.
        """
        box = QMessageBox(self)
        box.setWindowTitle("Chess.com Game Review")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(
            "Chess.com Game Review is currently under development. This feature will be "
            "improved in a future update.\n\n"
            "For now, you can import your game directly into the Analysis tab to review and "
            "analyze it."
        )
        open_analysis = box.addButton("Open in Analysis", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Close", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is open_analysis:
            pgn_text, headers = self._build_pgn_and_headers(game)
            self.open_game_in_analysis.emit(pgn_text, headers)

    def _filter_by_api_username(self) -> None:
        username = self.username_edit.text().strip() or self._last_lichess_username or ""
        self.player_filter_edit.setText(username)
        self._refresh_games_table()
        self.tabs.setCurrentIndex(0)

    def _set_running(self, running: bool) -> None:
        self._running = running
        for button in (
            self.browse_button,
            self.import_button,
            self.api_import_button,
            self.manual_import_button,
        ):
            button.setEnabled(not running)
        self.cancel_button.setEnabled(running)
        self.cancel_button.setVisible(
            running and self._active_lichess_run_id is None
        )
        self.progress_bar.setVisible(running)
        self.resume_button.setEnabled(not running and self.repository.latest_resumable("local_pgn") is not None)
        self._update_lichess_run_actions()
        self._update_quiz_button_state()

    def _start_local(self, *, resume: bool = False) -> None:
        if self._running:
            return
        job_id = None
        if resume:
            job = self.repository.latest_resumable("local_pgn")
            if job is None:
                return
            job_id = job.id
            path = Path(job.source_name)
            self.path_edit.setText(str(path))
        else:
            path = Path(self.path_edit.text())
        if not path.is_file():
            QMessageBox.warning(self, "Import failed", "Choose an existing PGN file first.")
            return
        file_size = path.stat().st_size
        if not resume and file_size > LARGE_IMPORT_WARNING_BYTES:
            reply = QMessageBox.warning(
                self,
                "Large PGN File Confirmation",
                f"Are you sure you want to import '{path.name}'?\n"
                f"File size: {format_byte_size(file_size)} (exceeds 120 MB).",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self.cancel_event = threading.Event()
        self._set_running(True)
        self.status_label.setText("Resuming local import…" if resume else "Importing local PGN…")
        self.progress_bar.setRange(0, 0)

        def run(progress: Callable[[ImportJobRecord], None]) -> ImportJobRecord:
            return import_pgn_file(
                path,
                self.database,
                job_id=job_id,
                resume=resume,
                cancel_event=self.cancel_event,
                on_progress=progress,
            )

        self._launch(run)

    def _start_manual_pgn(self) -> None:
        """Import pasted PGN text (one or several games) via the shared parser.

        This is the reliable manual alternative to automated Chess.com importing.
        Standard Chess and other unsupported variants are rejected with an
        explanation (never silently treated as Atomic); Atomic PGNs — including
        Chess.com 2PC "Variants" exports — are stored with player names, ratings,
        result, time control and other metadata preserved.
        """
        if self._running:
            return
        text = self.manual_pgn_edit.toPlainText().strip()
        if not text:
            QMessageBox.warning(self, "Manual PGN import", "Paste a PGN before importing.")
            return
        blocks = [block for block in _iter_pgn_blocks(io.StringIO(text)) if block.strip()]
        if not blocks:
            QMessageBox.warning(self, "Manual PGN import", "No PGN game was found in the pasted text.")
            return

        job_id = self.repository.create_job("manual_pgn", "Manual PGN paste")
        imported = 0
        skipped = 0
        positions_added = 0
        errors: list[str] = []
        for block in blocks:
            stored, added = store_pgn_text(
                block, self.repository, job_id=job_id, source_kind="manual_pgn"
            )
            if stored:
                imported += 1
                positions_added += added
            else:
                skipped += 1
                errors.append(self._manual_pgn_failure_reason(block))

        self.repository.update_progress(
            job_id,
            processed_games=len(blocks),
            imported_games=imported,
            skipped_games=skipped,
            positions_added=positions_added,
            status="completed" if imported else "failed",
            error="; ".join(errors[:3]) if errors else None,
        )
        self._refresh()
        self._report_manual_import(imported, skipped, errors)

    @staticmethod
    def _manual_pgn_failure_reason(pgn_text: str) -> str:
        """Explain why a pasted PGN could not be imported."""
        try:
            parse_pgn(pgn_text)
        except PGNError as exc:
            return str(exc)
        except Exception as exc:  # defensive: never crash the import summary
            return str(exc)
        return "The PGN contained no usable Atomic moves."

    def _report_manual_import(self, imported: int, skipped: int, errors: list[str]) -> None:
        if imported and not skipped:
            self.status_label.setText(f"Imported {imported} game(s) from pasted PGN.")
            QMessageBox.information(
                self,
                "Manual PGN import",
                f"Imported {imported} Atomic game(s). Select a game in the Imported Games "
                "table below and open it in Game Review.",
            )
            return
        if imported and skipped:
            self.status_label.setText(f"Imported {imported} game(s); skipped {skipped}.")
            details = "\n".join(f"• {reason}" for reason in errors[:5])
            QMessageBox.information(
                self,
                "Manual PGN import",
                f"Imported {imported} Atomic game(s) and skipped {skipped} that could not be "
                f"imported:\n\n{details}",
            )
            return
        reason = errors[0] if errors else "The PGN could not be parsed."
        self.status_label.setText(f"Manual PGN import failed • {reason}")
        QMessageBox.warning(self, "Manual PGN import", f"No game was imported.\n\n{reason}")

    @staticmethod
    def _probe_player_import(
        source: str,
        username: str,
        since: datetime,
        until: datetime,
        max_games: int | None,
    ) -> ImportEstimate:
        if source == "Chess.com":
            return ChessComClient().estimate_user_games(
                username,
                since=since,
                until=until,
                max_games=max_games,
            )
        return LichessClient().estimate_user_games(
            username,
            max_games=max_games,
        )

    def _confirm_import_estimate(self, estimate: ImportEstimate) -> bool:
        count_text = str(estimate.game_count) if estimate.game_count is not None else "unknown"
        size_text = format_byte_size(estimate.estimated_bytes)
        is_large = (estimate.estimated_bytes or 0) > LARGE_IMPORT_WARNING_BYTES
        lines = [
            f"Profile estimate: {count_text} games for {estimate.username} ({estimate.source}).",
            f"Estimated file size: {size_text}",
        ]
        if estimate.source == "Lichess":
            lines.append(
                "This is not an authoritative source total; only natural stream exhaustion establishes that."
            )
        if estimate.note:
            lines.append(estimate.note)
        if is_large:
            lines.append("\nWarning: Estimated download size exceeds 120 MB!")
        box = QMessageBox(self)
        box.setWindowTitle("Confirm Player Import")
        box.setIcon(QMessageBox.Icon.Warning if is_large else QMessageBox.Icon.Question)
        box.setText("\n".join(lines))
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No if is_large else QMessageBox.StandardButton.Yes)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _start_api(self) -> None:
        # Phase 10K.4: central shutdown gate — never start a new probe once
        # shutdown begins.
        if self._shutting_down:
            return
        if self._running:
            return
        username = self.username_edit.text().strip()
        if not username:
            QMessageBox.warning(self, "Import failed", "Enter a username first.")
            return
        since = datetime.combine(self.since_edit.date().toPython(), time.min, tzinfo=timezone.utc)
        until = datetime.combine(self.until_edit.date().toPython(), time.max, tzinfo=timezone.utc)
        if since > until:
            QMessageBox.warning(self, "Import failed", "The since date must not be later than the until date.")
            return
        max_games = self.max_spin.value() or None
        source = self.api_source.currentText()
        self._last_lichess_username = username
        self._pending_import_params = (source, username, since, until, max_games)

        self.cancel_event = threading.Event()
        self._set_running(True)
        self.progress_bar.setRange(0, 0)
        self.status_label.setText(f"Checking {source} game count and size for {username}…")

        worker = _ProbeWorker(lambda: self._probe_player_import(source, username, since, until, max_games))
        worker.signals.result.connect(self._on_probe_done)
        worker.signals.error.connect(self._on_probe_failed)
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    @Slot(object)
    def _on_probe_done(self, estimate: ImportEstimate) -> None:
        # Mandatory cleanup first, even during shutdown.
        self._worker = None
        self._set_running(False)
        params = self._pending_import_params
        self._pending_import_params = None
        # Phase 10K.4: no confirmation dialog and no import launch after shutdown.
        if self._shutting_down:
            return
        if params is None:
            return
        if self.cancel_event.is_set():
            self.status_label.setText("Import cancelled before the Lichess stream started.")
            return
        source, username, since, until, max_games = params
        if not self._confirm_import_estimate(estimate):
            self.status_label.setText("Import cancelled by user.")
            return
        self._begin_api_import(source, username, since, until, max_games)

    @Slot(str)
    def _on_probe_failed(self, message: str) -> None:
        # Mandatory cleanup first, even during shutdown.
        self._worker = None
        self._set_running(False)
        params = self._pending_import_params
        self._pending_import_params = None
        # Phase 10K.4: no "attempt anyway?" dialog and no import launch after shutdown.
        if self._shutting_down:
            return
        if params is None:
            return
        if self.cancel_event.is_set():
            self.status_label.setText("Import cancelled before the Lichess stream started.")
            return
        source, username, since, until, max_games = params
        reply = QMessageBox.warning(
            self,
            "Could not estimate import size",
            f"Could not inspect {username} on {source} ({message}).\n\nDo you still want to attempt the import?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._begin_api_import(source, username, since, until, max_games)
        else:
            self.status_label.setText(f"Import cancelled ({message})")

    def _begin_api_import(
        self,
        source: str,
        username: str,
        since: datetime,
        until: datetime,
        max_games: int | None,
    ) -> None:
        if source == "Lichess":
            self._begin_lichess_pipeline(
                username,
                since=since,
                until=until,
                max_games=max_games,
            )
            return
        self.cancel_event = threading.Event()
        self._set_running(True)
        self.status_label.setText(f"Importing Atomic games for {username} from {source}…")
        self.progress_bar.setRange(0, max_games or 0)
        self.progress_bar.setValue(0)

        def run(progress: Callable[[ImportJobRecord], None]) -> ImportJobRecord:
            if source == "Chess.com":
                return import_chesscom_user_games(
                    username,
                    self.database,
                    since=since,
                    until=until,
                    max_games=max_games,
                    cancel_event=self.cancel_event,
                    on_progress=progress,
                )
            raise ValueError(f"Unsupported automated import source: {source}")

        self._launch(run)

    def _launch(self, function: Callable[[Callable[[ImportJobRecord], None]], ImportJobRecord]) -> None:
        # Phase 10K.2: central shutdown gate — never start a new worker once shutdown begins.
        if self._shutting_down:
            return
        worker = _ImportWorker(function)
        worker.signals.progress.connect(self._progress)
        worker.signals.result.connect(self._done)
        worker.signals.error.connect(self._failed)
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    @Slot(object)
    def _progress(self, job: ImportJobRecord) -> None:
        # Progress ticks can fire hundreds of times per second; only the cheap
        # widgets are touched here. The corpus totals, job history and games
        # table are refreshed once, on completion, to keep the UI responsive.
        if job.total_games > 0:
            self.progress_bar.setRange(0, job.total_games)
            self.progress_bar.setValue(job.processed_games)
        else:
            self.progress_bar.setRange(0, 0)
        self.status_label.setText(
            f"{job.status.title()} • processed {job.processed_games} • "
            f"imported {job.imported_games} • skipped {job.skipped_games} • "
            f"positions {job.positions_added}"
        )

    @Slot(object)
    def _done(self, job: ImportJobRecord) -> None:
        self._worker = None
        self._set_running(False)
        self.status_label.setText(
            f"{job.status.title()} • processed {job.processed_games} • "
            f"imported {job.imported_games} • skipped {job.skipped_games} • "
            f"positions {job.positions_added}"
        )
        if job.error:
            self.status_label.setText(f"{self.status_label.text()} • {job.error}")
        # Phase 10K.2: suppress follow-up work when shutdown has started.
        if self._shutting_down:
            return
        if job.source_kind in {"lichess_api", "chesscom_api"} and job.status == "completed" and self._last_lichess_username:
            self.quiz_button.setEnabled(True)
            if not self.player_filter_edit.text().strip():
                self.player_filter_edit.setText(self._last_lichess_username)
        self._refresh()
        self.import_completed.emit()

    @Slot(str)
    def _failed(self, message: str) -> None:
        self._worker = None
        self._set_running(False)
        self.status_label.setText(f"Failed • {message}")
        # Phase 10K.2: suppress follow-up work when shutdown has started.
        if self._shutting_down:
            return
        self._refresh()
        self.import_completed.emit()
        QMessageBox.warning(self, "Import failed", message)

    def is_running(self) -> bool:
        return self._running

    def cancel(self) -> None:
        self._cancel()

    def _cancel(self) -> None:
        if self._active_lichess_run_id is not None:
            self._cancel_lichess_run()
            return
        self.cancel_event.set()
        self.cancel_button.setEnabled(False)
        self.status_label.setText("Cancelling import…")

    def notify_shutdown(self) -> None:
        """Phase 10K.2: set the shutdown gate so no new workers can be launched."""
        self._shutting_down = True
        self.cancel_event.set()

    def closeEvent(self, event) -> None:
        self.notify_shutdown()
        self._quiz_state_timer.stop()
        self._lichess_progress_timer.stop()
        super().closeEvent(event)

    def _create_quizzes_for_user(self) -> None:
        # Phase 10K.2: reject new work when shutdown has started.
        if self._shutting_down:
            return
        if self._running:
            return
        username = self.username_edit.text().strip() or self._last_lichess_username
        if not username:
            QMessageBox.warning(self, "Cannot create quizzes", "Enter or import a username first.")
            return
        if self.engine_path is None:
            QMessageBox.warning(self, "Engine unavailable", "Fairy-Stockfish is required to analyze games and create quizzes.")
            return
        self._last_lichess_username = username
        settings = EngineSettings(
            depth=int(self.settings_repo.get("engine.depth", 10)),
            movetime_ms=int(self.settings_repo.get("engine.movetime_ms", 800)),
            threads=int(self.settings_repo.get("engine.threads", 1)),
            hash_mb=int(self.settings_repo.get("engine.hash_mb", 16)),
            multipv=int(self.settings_repo.get("engine.multipv", 3)),
        )
        self.cancel_event = threading.Event()
        self._set_running(True)
        self.progress_bar.setRange(0, 0)
        self.status_label.setText(f"Analyzing {username}'s imported Atomic games with Fairy-Stockfish…")

        def run(progress: Callable[[PlayerAnalysisProgress], None]) -> PlayerQuizResult:
            with UCIEngine(self.engine_path) as engine:
                return self.training_service.analyze_imported_player_games(
                    username,
                    engine,
                    settings=settings,
                    count=10,
                    max_games=10,
                    cancel_event=self.cancel_event,
                    on_progress=progress,
                )

        worker = _PlayerQuizWorker(run)
        worker.signals.progress.connect(self._quiz_analysis_progress)
        worker.signals.result.connect(self._quiz_analysis_done)
        worker.signals.error.connect(self._quiz_analysis_failed)
        self._worker = worker
        # Phase 10K.2: check gate once more immediately before starting the worker.
        if self._shutting_down:
            self._set_running(False)
            return
        QThreadPool.globalInstance().start(worker)

    @Slot(object)
    def _quiz_analysis_progress(self, progress: PlayerAnalysisProgress) -> None:
        if progress.games_total > 0:
            self.progress_bar.setRange(0, progress.games_total)
            self.progress_bar.setValue(progress.games_analyzed)
        self.status_label.setText(
            f"Analyzing games ({progress.games_analyzed}/{progress.games_total}) • "
            f"positions {progress.positions_analyzed} • mistakes found {progress.mistakes_found}"
        )

    @Slot(object)
    def _quiz_analysis_done(self, result: PlayerQuizResult) -> None:
        self._worker = None
        self._set_running(False)
        username = self._last_lichess_username or "player"
        status = "Cancelled" if result.cancelled else "Complete"
        self.status_label.setText(
            f"{status} • analyzed {result.games_analyzed} games • "
            f"found {result.mistakes_found} mistakes • created {len(result.quizzes)} quizzes for {username}"
        )
        # Phase 10K.2: suppress follow-up work when shutdown has started.
        if self._shutting_down:
            return
        self._refresh()
        if result.quizzes:
            self.quizzes_created.emit(username, len(result.quizzes))
            QMessageBox.information(
                self,
                "Quizzes created",
                f"Analyzed {result.games_analyzed} imported game(s) with Fairy-Stockfish and prepared "
                f"{len(result.quizzes)} personalized mistake quiz(zes) for {username}.\n\n"
                f"Open the Training page to practice them.",
            )
        elif not result.cancelled:
            QMessageBox.information(
                self,
                "No mistakes found",
                f"No new mistakes found for {username}. Import more Atomic games or play more positions.",
            )

    @Slot(str)
    def _quiz_analysis_failed(self, message: str) -> None:
        self._worker = None
        self._set_running(False)
        self.status_label.setText(f"Quiz analysis failed • {message}")
        # Phase 10K.2: suppress dialogs when shutdown has started.
        if self._shutting_down:
            return
        QMessageBox.warning(self, "Quiz analysis failed", message)

    def closeEvent(self, event) -> None:
        self.cancel_event.set()
        super().closeEvent(event)
