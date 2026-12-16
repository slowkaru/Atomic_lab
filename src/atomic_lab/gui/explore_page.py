from __future__ import annotations

import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path

import chess
from PySide6.QtCore import QDate, QObject, QRunnable, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QFrame,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.domain.analysis import PositionAnalysis, ThreatMove, detect_opponent_threat
from atomic_lab.domain.explorer import position_key
from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import AtomicRulesError, board_from_fen, score_to_white
from atomic_lab.engine.uci import AnalysisCancelled, EngineSettings, UCIEngine
from atomic_lab.gui.board_widget import ArrowSpec, BoardWidget
from atomic_lab.gui.layout_parts import (
    board_column,
    content_panel,
    page_header,
    page_root,
)
from atomic_lab.gui.workers import CallbackRelay
from atomic_lab.review.pgn import parse_pgn
from atomic_lab.storage.database import Database
from atomic_lab.storage.explorer import (
    BackfillProgress,
    ExplorerFilters,
    ExplorerGame,
    ExplorerMoveStat,
    ExplorerRepository,
    ExplorerSummary,
)
from atomic_lab.storage.repositories import SettingsRepository


class _ExplorerWorkerSignals(QObject):
    result = Signal(object)
    error = Signal(str)


class _ExplorerWorker(QRunnable):
    def __init__(
        self, function, cancel_event: threading.Event | None = None
    ) -> None:
        super().__init__()
        self.function = function
        self.signals = _ExplorerWorkerSignals()
        self.cancel_event = cancel_event

    @Slot()
    def run(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            return
        try:
            result = self.function()
        except Exception as exc:
            if self.cancel_event is None or not self.cancel_event.is_set():
                self.signals.error.emit(str(exc))
        else:
            if self.cancel_event is None or not self.cancel_event.is_set():
                self.signals.result.emit(result)


class ExplorePage(QWidget):
    """Interactive Atomic position explorer backed by the local PGN corpus."""

    open_source_game_in_analysis = Signal(str, int, object)
    _PAGE_SIZE = 30
    _POPULAR_LINE_PRESETS = (1, 2, 3, 5, 7, 10)
    _GAME_LIMIT_PRESETS = (1_000, 5_000, 10_000, 25_000, 50_000, 75_000, 100_000)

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
        self._loaded = False
        self._loading = False
        self.repository = ExplorerRepository(database)
        self.settings_repository = SettingsRepository(database)
        self.session = GameSession()
        self._last_position_fen = self.session.fen()
        self._last_session = self.session
        self._last_session_ply = self.session.ply
        self._query_token = 0
        self._query_cancel: threading.Event | None = None
        self._query_is_current = False
        self._analysis_token = 0
        self._analysis_cancel = threading.Event()
        self._analysis_running = False
        self._analysis_fen = ""
        self._engine_result: PositionAnalysis | None = None
        self._threat_token = 0
        self._threat_cancel = threading.Event()
        self._threat_running_fen = ""
        self._threat_for_fen = ""
        self._threat_result: ThreatMove | None = None
        self._latest_moves: tuple[ExplorerMoveStat, ...] = ()
        self._backfill_active = False
        self._worker_pool = QThreadPool(self)
        self._worker_pool.setMaxThreadCount(3)
        self._current_query_key = position_key(self.session.board)
        self._next_cursor: int | None = None
        self._latest_matching_count = 0
        self._filter_layout_mode = ""
        self._control_layout_mode = ""
        # Phase 10K.2: central shutdown gate.
        self._shutting_down = False
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(300)
        self._debounce.timeout.connect(self._start_query)
        self._backfill_timer = QTimer(self)
        self._backfill_timer.setSingleShot(True)
        self._backfill_timer.timeout.connect(self._run_backfill_batch)
        # Optional performance instrumentation (set by MainWindow if enabled)
        self._perf_operation_timer = None
        self._build_ui()
        self.board.navigation_requested.connect(self._navigate_history_action)
        self._sync_board()
        if not defer_initial_load:
            self.ensure_loaded()

    def ensure_loaded(self) -> None:
        """Load Explorer's first results once, when the page is first opened.

        MainWindow builds Explorer with ``defer_initial_load=True`` so a
        million-game corpus never delays startup: constructing the page only
        builds widgets. This performs the initial corpus load (and the initial
        engine/threat work) on first visit. Repeated calls are cheap no-ops, so
        returning to an already-populated Explorer does not re-run its queries.
        """
        if self._loaded or self._loading:
            return
        self._loading = True
        self._schedule_refresh(immediate=True)
        if self.engine_toggle.isChecked():
            self._analyze_current_position()
        if self._threat_mode() != "off":
            self._submit_threat_analysis()
        if not self._backfill_active:
            self._backfill_timer.start(0)

    def _build_ui(self) -> None:
        root = page_root(self)
        root.setContentsMargins(8, 3, 8, 3)
        root.setSpacing(3)
        header, header_layout = page_header(
            "Atomic Explorer",
            "Search imported Atomic games by position. W/D/L excludes unknown results.",
        )
        self.scope_label = QLabel("Atomic · Current position")
        self.scope_label.setObjectName("Muted")
        self.scope_label.setToolTip(
            "Move statistics and matching games follow the board's current Atomic position."
        )
        self.database_status_label = QLabel("Connecting to local database…")
        self.database_status_label.setObjectName("StatusBadgeGood")
        self.database_status_label.setToolTip(
            "Imported-game corpus size and current Explorer indexing status."
        )
        header_layout.addWidget(self.scope_label)
        header_layout.addWidget(self.database_status_label)
        root.addWidget(header)

        filter_row = QHBoxLayout()
        self.player_filter = QLineEdit()
        self.player_filter.setPlaceholderText("Player · any side")
        self.player_filter.setToolTip(
            "Search either player's name. When Opponent is set, both names must appear "
            "on opposite sides of the same imported game."
        )
        self.player_filter.setClearButtonEnabled(True)
        self.opponent_filter = QLineEdit()
        self.opponent_filter.setPlaceholderText("Opponent · any side")
        self.opponent_filter.setToolTip(
            "Search the opposing player's name; works in either White/Black assignment."
        )
        self.opponent_filter.setClearButtonEnabled(True)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setObjectName("SecondaryButton")
        self.refresh_button.setToolTip("Refresh current position statistics and matching games.")
        self.refresh_button.clicked.connect(self.refresh)
        self.source_filter = QComboBox()
        self.source_filter.addItem("All platforms", "")
        self.source_filter.setMinimumWidth(108)
        self.result_filter = QComboBox()
        self.result_filter.addItem("All results", "")
        self.result_filter.addItem("White win", "1-0")
        self.result_filter.addItem("Draw", "1/2-1/2")
        self.result_filter.addItem("Black win", "0-1")
        self.result_filter.addItem("Unknown", "unknown")
        self.result_filter.setMinimumWidth(104)
        self.variant_filter = QComboBox()
        self.variant_filter.addItem("All variants", "")
        self.variant_filter.setMinimumWidth(108)
        self.min_elo_filter = QLineEdit()
        self.min_elo_filter.setPlaceholderText("Min Elo")
        self.min_elo_filter.setAccessibleName("Minimum Elo")
        self.min_elo_filter.setClearButtonEnabled(True)
        self.max_elo_filter = QLineEdit()
        self.max_elo_filter.setPlaceholderText("Max Elo")
        self.max_elo_filter.setAccessibleName("Maximum Elo")
        self.max_elo_filter.setClearButtonEnabled(True)
        self.elo_scope_filter = QComboBox()
        self.elo_scope_filter.addItem("Either player", "either")
        self.elo_scope_filter.addItem("White", "white")
        self.elo_scope_filter.addItem("Black", "black")
        self.elo_scope_filter.addItem("Both players", "both")
        self.elo_scope_filter.setAccessibleName("Elo rating scope")
        self.rating_error_label = QLabel()
        self.rating_error_label.setObjectName("StatusBadgeBad")
        self.rating_error_label.setWordWrap(True)
        self.rating_error_label.hide()
        self.min_elo_filter.setToolTip("Inclusive minimum Elo. Leave blank for no minimum.")
        self.max_elo_filter.setToolTip("Inclusive maximum Elo. Leave blank for no maximum.")
        self.elo_scope_filter.setToolTip(
            "Choose whether either rating, a specific color, or both players must be in range."
        )
        self.source_filter.setToolTip("Filter by import source or platform.")
        self.result_filter.setToolTip("Filter by game result.")
        self.variant_filter.setToolTip("Filter by the imported game's variant.")
        filter_row.addWidget(self.player_filter, 1)
        filter_row.addWidget(self.source_filter)
        filter_row.addWidget(self.result_filter)
        filter_row.addWidget(self.variant_filter)

        date_row = QHBoxLayout()
        self.date_from_enabled = QCheckBox("From")
        self.date_from_filter = QDateEdit()
        self.date_from_filter.setCalendarPopup(True)
        self.date_from_filter.setDisplayFormat("yyyy-MM-dd")
        self.date_from_filter.setDate(QDate.currentDate())
        self.date_from_filter.setEnabled(False)
        self.date_to_enabled = QCheckBox("To")
        self.date_to_filter = QDateEdit()
        self.date_to_filter.setCalendarPopup(True)
        self.date_to_filter.setDisplayFormat("yyyy-MM-dd")
        self.date_to_filter.setDate(QDate.currentDate())
        self.date_to_filter.setEnabled(False)
        date_row.addWidget(self.date_from_enabled)
        date_row.addWidget(self.date_from_filter)
        date_row.addWidget(self.date_to_enabled)
        date_row.addWidget(self.date_to_filter)
        self.fen_edit = QLineEdit()
        self.fen_edit.setPlaceholderText("Paste Atomic FEN")
        self.load_fen_button = QPushButton("Load FEN")
        self.load_fen_button.setToolTip("Load the position from the Atomic FEN field.")
        self.clear_filters_button = QPushButton("Clear")
        self.clear_filters_button.setObjectName("GhostButton")
        self.clear_filters_button.setToolTip(
            "Clear player, opponent, Elo, date, result, variant, and platform filters."
        )
        date_row.addWidget(self.fen_edit, 1)
        date_row.addWidget(self.load_fen_button)
        date_row.addWidget(self.clear_filters_button)
        self.status_label = QLabel("Loading position statistics…")
        self.status_label.setObjectName("Muted")
        root.addLayout(filter_row)
        root.addLayout(date_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        board_area, board_layout = board_column()
        board_row = QHBoxLayout()
        board_row.setSpacing(6)
        self.board = BoardWidget()
        self.board.explorer_navigation_enabled = True
        self.board.setMinimumSize(250, 226)
        self.board.move_played.connect(self._play_move)
        board_row.addWidget(self.board, 1)
        board_layout.addLayout(board_row, 1)
        self.fen_status = QLabel()
        self.fen_status.setObjectName("Muted")
        self.fen_status.setWordWrap(True)
        self.fen_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        board_layout.addWidget(self.fen_status)
        board_actions = QHBoxLayout()
        self.first_button = QToolButton()
        self.first_button.setText("First")
        self.previous_button = QPushButton("◀")
        self.next_button = QPushButton("▶")
        self.last_button = QToolButton()
        self.last_button.setText("Last")
        for button, name, tooltip in (
            (self.first_button, "history_first", "Go to the initial position (Home)."),
            (self.previous_button, "history_previous", "Go to the previous position (Left)."),
            (self.next_button, "history_next", "Go to the next position (Right)."),
            (self.last_button, "history_last", "Go to the final position (End)."),
        ):
            button.setObjectName(name)
            button.setToolTip(tooltip)
        self.first_button.clicked.connect(lambda: self._navigate_history_action("first"))
        self.previous_button.clicked.connect(lambda: self._navigate_history_action("previous"))
        self.next_button.clicked.connect(lambda: self._navigate_history_action("next"))
        self.last_button.clicked.connect(lambda: self._navigate_history_action("last"))
        self.undo_button = QToolButton()
        self.undo_button.setText("Undo")
        self.reset_button = QToolButton()
        self.reset_button.setText("Reset")
        self.undo_button.clicked.connect(self._undo)
        self.reset_button.clicked.connect(self._reset)
        self.move_label = QLabel("Starting position")
        self.move_label.setObjectName("Muted")
        board_actions.addWidget(self.first_button)
        board_actions.addWidget(self.previous_button)
        board_actions.addWidget(self.next_button)
        board_actions.addWidget(self.last_button)
        board_actions.addWidget(self.undo_button)
        board_actions.addWidget(self.reset_button)
        board_actions.addWidget(self.move_label, 1)
        board_layout.addLayout(board_actions)
        splitter.addWidget(board_area)

        sidebar_scroll = QScrollArea()
        sidebar_scroll.setObjectName("ExplorerResultsScroll")
        sidebar_scroll.setWidgetResizable(True)
        sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sidebar_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        sidebar_scroll.setMinimumWidth(300)
        sidebar = QWidget()
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(6, 4, 6, 4)
        side_layout.setSpacing(8)
        sidebar_scroll.setWidget(sidebar)
        splitter.addWidget(sidebar_scroll)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

        self.popular_toggle = QCheckBox("Popular")
        self.popular_toggle.setToolTip(
            "Show the most frequent legal continuations from the sampled imported games."
        )
        self.popular_toggle.setChecked(
            self.settings_repository.get("explorer.show_popular_lines", True) is not False
        )
        self.popular_line_count = QComboBox()
        for count in range(1, 11):
            marker = " *" if count in self._POPULAR_LINE_PRESETS else ""
            self.popular_line_count.addItem(f"{count}{marker}", count)
        self.popular_line_count.setToolTip(
            "Popular line count from 1 to 10. Presets are marked * (1, 2, 3, 5, 7, 10)."
        )
        try:
            saved_popular_count = int(
                self.settings_repository.get("explorer.popular_lines", 3)
            )
        except (TypeError, ValueError):
            saved_popular_count = 3
        if self.popular_line_count.findData(saved_popular_count) < 0:
            saved_popular_count = 3
        self.popular_line_count.setCurrentIndex(
            self.popular_line_count.findData(saved_popular_count)
        )
        popular_controls = QHBoxLayout()
        popular_controls.addWidget(self.popular_toggle)
        popular_controls.addWidget(QLabel("Lines"))
        popular_controls.addWidget(self.popular_line_count)
        popular_controls.addStretch(1)
        side_layout.addLayout(popular_controls)

        engine_controls = QVBoxLayout()
        engine_controls.setSpacing(4)
        engine_line_controls = QHBoxLayout()
        self.engine_toggle = QCheckBox("Engine lines")
        self.engine_toggle.setToolTip(
            "Show valid MultiPV recommendations. Engine searches stop when disabled."
        )
        self.engine_toggle.setEnabled(self.engine_path is not None)
        self.engine_toggle.setChecked(
            self.settings_repository.get("explorer.show_engine_lines", False) is True
        )
        self.engine_multipv = QComboBox()
        for count in range(1, 11):
            self.engine_multipv.addItem(str(count), count)
        try:
            saved_multipv = max(
                1, min(10, int(self.settings_repository.get("explorer.engine_multipv", 3)))
            )
        except (TypeError, ValueError):
            saved_multipv = 3
        self.engine_multipv.setCurrentIndex(self.engine_multipv.findData(saved_multipv))
        self.engine_multipv.setToolTip("Maximum number of Fairy-Stockfish principal variations.")
        self.threat_display = QComboBox()
        self.threat_display.addItem("Threats: Off", "off")
        self.threat_display.addItem("Threats: Always", "always")
        self.threat_display.addItem("Threats: Smart", "smart")
        self.threat_display.setMinimumWidth(140)
        self.threat_display.setEnabled(self.engine_path is not None)
        self.threat_display.setToolTip(
            "Off: no threat search. Always: validate every position. Smart: only search "
            "when the opponent-to-move Atomic position has a legal capture or checking move; "
            "the engine candidate must still pass Atomic threat validation. Defaults Off "
            "to avoid background engine work."
        )
        saved_threat_mode = self.settings_repository.get("explorer.threat_display", None)
        if saved_threat_mode not in {"off", "always", "smart"}:
            legacy_enabled = self.settings_repository.get("explorer.show_threats", False) is True
            saved_threat_mode = "always" if legacy_enabled else "off"
        self.threat_display.setCurrentIndex(self.threat_display.findData(saved_threat_mode))
        engine_line_controls.addWidget(self.engine_toggle)
        engine_line_controls.addWidget(QLabel("MultiPV"))
        engine_line_controls.addWidget(self.engine_multipv)
        engine_line_controls.addStretch(1)
        threat_controls = QHBoxLayout()
        threat_controls.addWidget(self.threat_display)
        threat_controls.addStretch(1)
        engine_controls.addLayout(engine_line_controls)
        engine_controls.addLayout(threat_controls)
        side_layout.addLayout(engine_controls)
        self.overlay_legend = QLabel(
            '<span style="color:#2F6FED">Blue: popular</span> · '
            '<span style="color:#20B66A">Green: engine PV</span> · '
            '<span style="color:#A78BFA">Purple: popular + PV1</span> · '
            '<span style="color:#D9534F">Red: validated threat</span>'
        )
        self.overlay_legend.setWordWrap(True)
        self.overlay_legend.setObjectName("Muted")
        side_layout.addWidget(self.overlay_legend)
        self.engine_status = QLabel("Engine analysis is optional.")
        self.engine_status.setWordWrap(True)
        self.engine_status.setObjectName("Muted")
        self.engine_status.setFixedHeight(36)
        self.engine_status.setMinimumWidth(0)
        self.engine_status.setMaximumWidth(300)
        self.engine_status.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )
        side_layout.addWidget(self.engine_status)
        self.engine_lines_label = QLabel(
            "Enable Engine Lines to show current engine candidates."
        )
        self.engine_lines_label.setWordWrap(True)
        self.engine_lines_label.setObjectName("Muted")
        self.engine_lines_label.setFixedHeight(44)
        self.engine_lines_label.setMinimumWidth(0)
        self.engine_lines_label.setMaximumWidth(300)
        self.engine_lines_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )
        side_layout.addWidget(self.engine_lines_label)

        self.position_summary_panel, summary_layout = content_panel("Position statistics")
        sample_controls = QHBoxLayout()
        sample_controls.addWidget(QLabel("Games to Check"))
        self.games_to_check = QComboBox()
        for count in self._GAME_LIMIT_PRESETS:
            self.games_to_check.addItem(f"{count:,}", count)
        try:
            saved_limit = ExplorerRepository.clamp_game_limit(
                int(
                    self.settings_repository.get(
                        "explorer.games_to_check",
                        ExplorerRepository.DEFAULT_GAME_LIMIT,
                    )
                )
            )
        except (TypeError, ValueError):
            saved_limit = ExplorerRepository.DEFAULT_GAME_LIMIT
        if self.games_to_check.findData(saved_limit) < 0:
            saved_limit = ExplorerRepository.DEFAULT_GAME_LIMIT
        self.games_to_check.setCurrentIndex(self.games_to_check.findData(saved_limit))
        self.games_to_check.setToolTip(
            "Maximum filtered imported games sampled for position statistics and popular lines."
        )
        sample_controls.addWidget(self.games_to_check)
        sample_controls.addStretch(1)
        summary_layout.addLayout(sample_controls)
        self.summary_label = QLabel("No matching games yet.")
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        summary_layout.addWidget(self.summary_label)
        side_layout.addWidget(self.position_summary_panel)

        self.moves_panel, moves_layout = content_panel("Popular Move Statistics")
        self.move_table = QTableWidget(0, 5)
        self.move_table.setHorizontalHeaderLabels(
            ["Move", "Games", "White", "Draw", "Black"]
        )
        self.move_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.move_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.move_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.move_table.setAlternatingRowColors(False)
        self.move_table.verticalHeader().setVisible(False)
        self.move_table.verticalHeader().setDefaultSectionSize(42)
        self.move_table.setMinimumHeight(155)
        self.move_table.setMaximumHeight(250)
        self.move_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.move_table.horizontalHeader().setMinimumSectionSize(40)
        self.move_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self.move_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Fixed
        )
        self.move_table.setColumnWidth(1, 42)
        for column in range(2, 5):
            self.move_table.horizontalHeader().setSectionResizeMode(
                column, QHeaderView.ResizeMode.Fixed
            )
            self.move_table.setColumnWidth(column, 46)
        for column, tooltip in (
            (2, "White wins as a share of known results."),
            (3, "Draws as a share of known results."),
            (4, "Black wins as a share of known results."),
        ):
            self.move_table.horizontalHeaderItem(column).setToolTip(
                f"{tooltip} Unknown results are excluded."
            )
        self.move_table.cellClicked.connect(self._on_move_selected)
        moves_layout.addWidget(self.move_table)
        side_layout.addWidget(self.moves_panel)

        self.games_panel, games_layout = content_panel("Matching Games")
        self.games_count_label = QLabel("0 found")
        self.games_count_label.setObjectName("Muted")
        games_layout.addWidget(self.games_count_label)
        self.games_table = QTableWidget(0, 3)
        self.games_table.setHorizontalHeaderLabels(
            ["Players", "Result · date", "Open"]
        )
        self.games_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.games_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.games_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.games_table.verticalHeader().setVisible(False)
        self.games_table.verticalHeader().setDefaultSectionSize(58)
        self.games_table.setMinimumHeight(190)
        self.games_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.games_table.setToolTip(
            "Open a matching game at its first occurrence, or double-click the row."
        )
        self.games_table.horizontalHeader().setMinimumSectionSize(48)
        self.games_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self.games_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Fixed
        )
        self.games_table.setColumnWidth(1, 104)
        self.games_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Fixed
        )
        self.games_table.setColumnWidth(2, 46)
        self.games_table.cellDoubleClicked.connect(self._open_selected_game)
        games_layout.addWidget(self.games_table)
        self.games_empty_label = QLabel(
            "No games match this position and filter set. Try clearing filters or choosing another move."
        )
        self.games_empty_label.setObjectName("Muted")
        self.games_empty_label.setWordWrap(True)
        self.games_empty_label.hide()
        games_layout.addWidget(self.games_empty_label)
        self.next_games_button = QPushButton("Load more matching games")
        self.next_games_button.setObjectName("SecondaryButton")
        self.next_games_button.setEnabled(False)
        self.next_games_button.clicked.connect(self._load_next_games)
        games_layout.addWidget(self.next_games_button, 0, Qt.AlignmentFlag.AlignRight)
        self.open_analysis_button = QPushButton("Open selected in Analysis")
        self.open_analysis_button.setToolTip(
            "Open the complete stored PGN, with metadata, at the first matching position."
        )
        self.open_analysis_button.setEnabled(False)
        self.open_analysis_button.clicked.connect(self._open_selected_game_in_analysis)
        self.games_table.itemSelectionChanged.connect(
            lambda: self.open_analysis_button.setEnabled(
                self._query_is_current
                and bool(self.games_table.selectionModel().selectedRows())
            )
        )
        games_layout.addWidget(self.open_analysis_button, 0, Qt.AlignmentFlag.AlignRight)
        side_layout.addWidget(self.games_panel)
        side_layout.addStretch(1)

        root.addWidget(splitter, 1)
        self.aggregate_label = QLabel("Corpus totals: calculating…")
        self.aggregate_label.setObjectName("Muted")
        self.status_label.setWordWrap(False)
        self.aggregate_label.setWordWrap(False)
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(8)
        bottom_row.addWidget(self.status_label, 1)
        bottom_row.addWidget(self.aggregate_label, 1)
        root.addLayout(bottom_row)

        self.player_filter.setPlaceholderText("Search player")
        self.player_filter.textChanged.connect(self._schedule_refresh)
        self.source_filter.currentIndexChanged.connect(self._schedule_refresh)
        self.result_filter.currentIndexChanged.connect(self._schedule_refresh)
        self.variant_filter.currentIndexChanged.connect(self._schedule_refresh)
        self.min_elo_filter.textChanged.connect(self._schedule_refresh)
        self.max_elo_filter.textChanged.connect(self._schedule_refresh)
        self.elo_scope_filter.currentIndexChanged.connect(self._schedule_refresh)
        self.date_from_enabled.toggled.connect(self.date_from_filter.setEnabled)
        self.date_to_enabled.toggled.connect(self.date_to_filter.setEnabled)
        self.date_from_enabled.toggled.connect(self._schedule_refresh)
        self.date_to_enabled.toggled.connect(self._schedule_refresh)
        self.date_from_filter.dateChanged.connect(
            lambda _date: self._schedule_refresh()
            if self.date_from_enabled.isChecked()
            else None
        )
        self.date_to_filter.dateChanged.connect(
            lambda _date: self._schedule_refresh()
            if self.date_to_enabled.isChecked()
            else None
        )
        self.games_to_check.currentIndexChanged.connect(self._on_game_limit_changed)
        self.popular_toggle.toggled.connect(self._on_popular_options_changed)
        self.popular_line_count.currentIndexChanged.connect(self._on_popular_count_changed)
        self.engine_toggle.toggled.connect(self._on_engine_toggled)
        self.engine_multipv.currentIndexChanged.connect(self._on_engine_multipv_changed)
        self.threat_display.currentIndexChanged.connect(self._on_threat_mode_changed)
        self.load_fen_button.clicked.connect(self._load_fen)
        self.clear_filters_button.clicked.connect(self._clear_filters)
        self.fen_edit.returnPressed.connect(self._load_fen)
        self.opponent_filter.textChanged.connect(self._schedule_refresh)
        self._compose_visual_layout(
            root,
            filter_row,
            date_row,
            board_actions,
            popular_controls,
            engine_controls,
            threat_controls,
            sample_controls,
            summary_layout,
            moves_layout,
            side_layout,
            board_layout,
        )
        self.engine_lines_label.hide()

    def _compose_visual_layout(
        self,
        root: QVBoxLayout,
        filter_row: QHBoxLayout,
        date_row: QHBoxLayout,
        board_actions: QHBoxLayout,
        popular_controls: QHBoxLayout,
        engine_controls: QVBoxLayout,
        threat_controls: QHBoxLayout,
        sample_controls: QHBoxLayout,
        summary_layout: QVBoxLayout,
        moves_layout: QVBoxLayout,
        side_layout: QVBoxLayout,
        board_layout: QVBoxLayout,
    ) -> None:
        filter_toolbar = QFrame(self)
        filter_toolbar.setObjectName("Panel")
        filter_toolbar.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        filter_grid = QGridLayout(filter_toolbar)
        filter_grid.setContentsMargins(10, 4, 10, 4)
        filter_grid.setHorizontalSpacing(8)
        filter_grid.setVerticalSpacing(3)

        def field(title: str, control: QWidget, minimum_width: int) -> QWidget:
            container = QWidget(filter_toolbar)
            container.setMinimumWidth(minimum_width)
            layout = QVBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(2)
            label = QLabel(title)
            label.setObjectName("Muted")
            layout.addWidget(label)
            layout.addWidget(control)
            return container

        date_controls = QWidget(filter_toolbar)
        date_layout = QGridLayout(date_controls)
        date_layout.setContentsMargins(0, 0, 0, 0)
        date_layout.setHorizontalSpacing(4)
        date_layout.setVerticalSpacing(2)
        self.date_from_filter.setMinimumWidth(94)
        self.date_to_filter.setMinimumWidth(94)
        date_layout.addWidget(self.date_from_enabled, 0, 0)
        date_layout.addWidget(self.date_from_filter, 0, 1)
        date_layout.addWidget(self.date_to_enabled, 1, 0)
        date_layout.addWidget(self.date_to_filter, 1, 1)
        date_layout.setColumnStretch(1, 1)

        elo_controls = QWidget(filter_toolbar)
        elo_layout = QVBoxLayout(elo_controls)
        elo_layout.setContentsMargins(0, 0, 0, 0)
        elo_layout.setSpacing(2)
        elo_inputs = QHBoxLayout()
        elo_inputs.setContentsMargins(0, 0, 0, 0)
        elo_inputs.setSpacing(4)
        self.min_elo_filter.setMaximumWidth(78)
        self.max_elo_filter.setMaximumWidth(78)
        elo_inputs.addWidget(self.min_elo_filter)
        elo_inputs.addWidget(self.max_elo_filter)
        elo_inputs.addWidget(self.elo_scope_filter, 1)
        elo_layout.addLayout(elo_inputs)
        elo_layout.addWidget(self.rating_error_label)

        limit_group = QWidget(filter_toolbar)
        limit_layout = QHBoxLayout(limit_group)
        limit_layout.setContentsMargins(0, 0, 0, 0)
        limit_layout.setSpacing(4)
        limit_layout.addWidget(QLabel("Check"))
        limit_layout.addWidget(self.games_to_check, 1)
        self.games_to_check.setToolTip(
            "Maximum filtered imported games sampled for position statistics and popular lines."
        )

        actions = QWidget(filter_toolbar)
        actions_layout = QHBoxLayout(actions)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(5)
        actions_layout.addWidget(self.refresh_button)
        actions_layout.addWidget(self.clear_filters_button)

        fen_controls = QWidget(filter_toolbar)
        fen_layout = QHBoxLayout(fen_controls)
        fen_layout.setContentsMargins(0, 0, 0, 0)
        fen_layout.setSpacing(5)
        fen_layout.addWidget(self.fen_edit, 1)
        fen_layout.addWidget(self.load_fen_button)

        self._filter_groups = [
            field("Player", self.player_filter, 135),
            field("Opponent", self.opponent_filter, 135),
            field("Date range", date_controls, 220),
            field("Elo ratings", elo_controls, 235),
            field("Result", self.result_filter, 105),
            field("Variant", self.variant_filter, 110),
            field("Platform", self.source_filter, 110),
            field("Games to check", limit_group, 130),
            field("Actions", actions, 150),
            field("Atomic FEN", fen_controls, 190),
        ]
        root.removeItem(filter_row)
        root.removeItem(date_row)
        root.insertWidget(1, filter_toolbar)
        self.filter_toolbar = filter_toolbar
        self.filter_layout = filter_grid
        self._relayout_filter_toolbar()

        for button in (
            self.first_button,
            self.previous_button,
            self.next_button,
            self.last_button,
            self.undo_button,
            self.reset_button,
        ):
            board_actions.removeWidget(button)
        board_actions.removeWidget(self.move_label)

        navigation = QWidget(self)
        navigation_layout = QHBoxLayout(navigation)
        navigation_layout.setContentsMargins(0, 0, 0, 0)
        navigation_layout.setSpacing(3)
        for button, width in (
            (self.first_button, 42),
            (self.previous_button, 28),
            (self.next_button, 28),
            (self.last_button, 42),
            (self.undo_button, 40),
            (self.reset_button, 42),
        ):
            button.setFixedWidth(width)
        self.first_button.setAccessibleName("First position")
        self.last_button.setAccessibleName("Last position")
        self.undo_button.setAccessibleName("Undo one move")
        self.reset_button.setAccessibleName("Reset to starting position")
        for button in (
            self.first_button,
            self.previous_button,
            self.next_button,
            self.last_button,
            self.undo_button,
            self.reset_button,
        ):
            button.setFixedHeight(29)
            navigation_layout.addWidget(button)

        popular_widget = QWidget(self)
        side_layout.removeItem(popular_controls)
        popular_widget.setLayout(popular_controls)
        engine_widget = QWidget(self)
        side_layout.removeItem(engine_controls)
        engine_widget.setLayout(engine_controls)
        threat_widget = QWidget(self)
        engine_controls.removeItem(threat_controls)
        threat_widget.setLayout(threat_controls)
        side_layout.removeWidget(self.overlay_legend)
        side_layout.removeWidget(self.engine_status)
        side_layout.removeWidget(self.engine_lines_label)

        self.overlay_legend.setToolTip(
            "Blue shows corpus frequency; green shows engine PV; purple marks a move "
            "shared by popular statistics and engine PV1; red is a validated Atomic threat."
        )
        self.fen_status.hide()
        controls_toolbar = QWidget(self)
        controls_toolbar.setObjectName("ExplorerControlsToolbar")
        controls_toolbar.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        controls_grid = QGridLayout(controls_toolbar)
        controls_grid.setContentsMargins(0, 0, 0, 0)
        controls_grid.setHorizontalSpacing(8)
        controls_grid.setVerticalSpacing(4)
        self._control_groups = [navigation, popular_widget, engine_widget, threat_widget]
        root.insertWidget(2, controls_toolbar)
        self.controls_toolbar = controls_toolbar
        self.controls_layout = controls_grid
        self._relayout_controls_toolbar()

        root.removeWidget(filter_toolbar)
        root.removeWidget(controls_toolbar)
        self.toolbar_scroll = QScrollArea(self)
        self.toolbar_scroll.setObjectName("ExplorerToolbarScroll")
        self.toolbar_scroll.setWidgetResizable(True)
        self.toolbar_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.toolbar_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.toolbar_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.toolbar_scroll.setMinimumSize(0, 0)
        toolbar_content = QWidget()
        toolbar_content.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        toolbar_layout = QVBoxLayout(toolbar_content)
        toolbar_layout.setContentsMargins(0, 0, 0, 0)
        toolbar_layout.setSpacing(3)
        toolbar_layout.addWidget(filter_toolbar)
        toolbar_layout.addWidget(controls_toolbar)
        self.toolbar_scroll.setWidget(toolbar_content)
        self.toolbar_scroll.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        self.toolbar_scroll.setMaximumHeight(toolbar_layout.sizeHint().height())
        root.insertWidget(1, self.toolbar_scroll)

        for item_index in reversed(range(sample_controls.count())):
            item = sample_controls.takeAt(item_index)
            widget = item.widget()
            if widget is not None and widget is not self.games_to_check:
                widget.hide()
        side_layout.removeWidget(self.position_summary_panel)
        side_layout.removeWidget(self.moves_panel)
        side_layout.removeWidget(self.games_panel)
        summary_layout.removeWidget(self.summary_label)
        self.position_summary_panel.hide()
        moves_layout.addWidget(self.summary_label)
        moves_layout.addWidget(self.overlay_legend)
        side_layout.insertWidget(0, self.moves_panel)
        side_layout.insertWidget(1, self.games_panel)
        side_layout.addWidget(self.engine_status)
        side_layout.addWidget(self.engine_lines_label)

        self.games_table.itemSelectionChanged.connect(
            lambda: self.open_analysis_button.setEnabled(
                self._query_is_current
                and bool(self.games_table.selectionModel().selectedRows())
            )
        )
        footer = root.itemAt(root.count() - 1).layout()
        if footer is not None:
            footer.removeWidget(self.status_label)
            footer.removeWidget(self.aggregate_label)
            footer.insertWidget(0, self.move_label, 1)
            footer.addWidget(self.status_label, 2)
            footer.addWidget(self.aggregate_label, 1)

    def _relayout_filter_toolbar(self) -> None:
        if not hasattr(self, "filter_layout"):
            return
        while self.filter_layout.count():
            item = self.filter_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().setParent(self.filter_toolbar)
        width = max(1, self.width())
        columns = 4 if width >= 820 else 2
        for index, group in enumerate(self._filter_groups):
            self.filter_layout.addWidget(group, index // columns, index % columns)
        for column in range(columns):
            self.filter_layout.setColumnStretch(column, 1)

    def _relayout_controls_toolbar(self) -> None:
        if not hasattr(self, "controls_layout"):
            return
        while self.controls_layout.count():
            item = self.controls_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().setParent(self.controls_toolbar)
        width = max(1, self.width())
        columns = 4 if width >= 820 else 2
        for index, group in enumerate(self._control_groups):
            self.controls_layout.addWidget(group, index // columns, index % columns)
        for column in range(columns):
            self.controls_layout.setColumnStretch(column, 1)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if hasattr(self, "filter_toolbar"):
            self._relayout_filter_toolbar()
            self._relayout_controls_toolbar()
            self.toolbar_scroll.setMaximumHeight(
                self.toolbar_scroll.widget().layout().sizeHint().height()
            )

    def _filters(self) -> ExplorerFilters:
        return ExplorerFilters(
            player=self.player_filter.text(),
            opponent=self.opponent_filter.text(),
            source_kind=str(self.source_filter.currentData() or ""),
            result=str(self.result_filter.currentData() or ""),
            date_from=(
                self.date_from_filter.date().toString("yyyy-MM-dd")
                if self.date_from_enabled.isChecked()
                else ""
            ),
            date_to=(
                self.date_to_filter.date().toString("yyyy-MM-dd")
                if self.date_to_enabled.isChecked()
                else ""
            ),
            variant=str(self.variant_filter.currentData() or ""),
            min_elo=self.min_elo_filter.text(),
            max_elo=self.max_elo_filter.text(),
            elo_scope=str(self.elo_scope_filter.currentData() or ""),
        )

    def _clear_filters(self) -> None:
        controls = (
            self.player_filter,
            self.opponent_filter,
            self.source_filter,
            self.result_filter,
            self.variant_filter,
            self.min_elo_filter,
            self.max_elo_filter,
            self.elo_scope_filter,
            self.date_from_enabled,
            self.date_to_enabled,
        )
        for control in controls:
            control.blockSignals(True)
        self.player_filter.clear()
        self.opponent_filter.clear()
        self.source_filter.setCurrentIndex(0)
        self.result_filter.setCurrentIndex(0)
        self.variant_filter.setCurrentIndex(0)
        self.min_elo_filter.clear()
        self.max_elo_filter.clear()
        self.elo_scope_filter.setCurrentIndex(0)
        self.date_from_enabled.setChecked(False)
        self.date_to_enabled.setChecked(False)
        for control in controls:
            control.blockSignals(False)
        self._schedule_refresh()

    def refresh(self) -> None:
        """Refresh after imports or database clearing; index generation invalidates cache.

        A deferred page that has never loaded is intentionally left untouched:
        its first visit reads the already-bumped index generation, so running
        corpus queries for a page the user is not looking at would only
        reintroduce the startup contention this deferral removes.
        """
        if not self._loaded and not self._loading:
            return
        self._schedule_refresh(immediate=True)
        if not self._backfill_active:
            self._backfill_timer.start(0)

    def _schedule_refresh(self, *_args, immediate: bool = False) -> None:
        self._query_token += 1
        if self._query_cancel is not None:
            self._query_cancel.set()
        self._query_is_current = False
        self._current_query_key = position_key(self.session.board)
        self._next_cursor = None
        self.next_games_button.setEnabled(False)
        self.open_analysis_button.setEnabled(False)
        self._refresh_recommendation_arrows()
        try:
            ExplorerRepository.validate_elo_filters(self._filters())
        except ValueError as exc:
            self._debounce.stop()
            self._show_invalid_elo_filter(str(exc))
            return
        self.rating_error_label.clear()
        self.rating_error_label.hide()
        self.status_label.setText("Updating Explorer results…")
        if immediate:
            self._debounce.stop()
            self._start_query()
        else:
            self._debounce.start()

    def _show_invalid_elo_filter(self, message: str) -> None:
        self._query_is_current = False
        self._loading = False
        self._next_cursor = None
        self._latest_moves = ()
        self._latest_matching_count = 0
        self.rating_error_label.setText(message)
        self.rating_error_label.show()
        self.summary_label.setText("Elo filter is invalid; no results are available.")
        self.move_table.setRowCount(0)
        self.games_table.setRowCount(0)
        self.games_table.hide()
        self.games_empty_label.hide()
        self.games_count_label.setText("Unavailable (invalid Elo filter)")
        self.next_games_button.setEnabled(False)
        self.open_analysis_button.setEnabled(False)
        self._refresh_recommendation_arrows()
        self.status_label.setText(f"Invalid Elo filter: {message}")

    @contextmanager
    def _explorer_read_scope(self, cancel_event: threading.Event):
        """Run Explorer's read queries on an isolated, worker-owned connection.

        The connection is created here — inside the QRunnable's thread — so it
        respects SQLite's thread-affinity rules and never touches the shared
        GUI-thread connection. That keeps Explorer's corpus-wide reads from
        blocking the synchronous database work MainWindow performs during
        startup. ``Database.read_connection`` opens the file read-only
        (``query_only``) and the deferred ``BEGIN`` gives the whole batch one
        consistent snapshot; the progress handler lets a cancelled request
        abort promptly instead of running to completion.
        """
        with self.database.read_connection() as connection:
            shared_connection = self.database.path == Path(":memory:")
            if not shared_connection:
                connection.set_progress_handler(
                    lambda: int(cancel_event.is_set()), 1000
                )
            connection.execute("BEGIN")
            try:
                yield connection
            finally:
                connection.rollback()
                if not shared_connection:
                    connection.set_progress_handler(None, 0)

    def _start_query(self) -> None:
        token = self._query_token
        key = self._current_query_key
        filters = self._filters()
        try:
            ExplorerRepository.validate_elo_filters(filters)
        except ValueError as exc:
            self._show_invalid_elo_filter(str(exc))
            return
        game_limit = int(self.games_to_check.currentData())
        cancel_event = threading.Event()
        self._query_cancel = cancel_event
        self.status_label.setText("Searching imported games…")

        def query():
            if cancel_event.is_set():
                return None
            with self._explorer_read_scope(cancel_event) as connection:
                summary = self.repository.position_summary(
                    key, filters, game_limit=game_limit, connection=connection
                )
                if cancel_event.is_set():
                    return None
                moves = self.repository.move_stats(
                    key, filters, game_limit=game_limit, connection=connection
                )
                if cancel_event.is_set():
                    return None
                games_page = self.repository.matching_games(
                    key, filters, limit=self._PAGE_SIZE, connection=connection
                )
                if cancel_event.is_set():
                    return None
                matching_count = self.repository.matching_game_count(
                    key, filters, connection=connection
                )
                if cancel_event.is_set():
                    return None
                corpus = self.repository.corpus_summary(connection=connection)
                readiness = self.repository.index_readiness(connection=connection)
                if cancel_event.is_set():
                    return None
                sources = self.repository.list_sources(connection=connection)
                variants = self.repository.list_variants(connection=connection)
                return (
                    token,
                    key,
                    summary,
                    moves,
                    games_page,
                    matching_count,
                    corpus,
                    readiness,
                    sources,
                    variants,
                )

        self._start_worker(
            query,
            self._query_done,
            lambda message: self._query_failed((token, message)),
            cancel_event=cancel_event,
        )

    def _start_worker(
        self, function, on_result, on_error, *, cancel_event=None
    ) -> _ExplorerWorker:
        # Phase 10K.2: central shutdown gate — never start a new worker once shutdown begins.
        if self._shutting_down:
            # Create a dummy worker that will never be started; the callback will
            # not be called because we return early. Callers that await a result
            # should handle the absence of a worker gracefully.
            return _ExplorerWorker(lambda: None, cancel_event)
        worker = _ExplorerWorker(function, cancel_event)
        # Route through a relay parented to this page so the callbacks keep Qt's
        # queued cross-thread delivery (and auto-disconnect if the page dies).
        relay = CallbackRelay(on_result, on_error, self)
        worker.signals.result.connect(relay.deliver_result)
        worker.signals.error.connect(relay.deliver_error)
        self._worker_pool.start(worker)
        return worker

    def notify_shutdown(self) -> None:
        """Phase 10K.2: set the shutdown gate so no new workers can be launched."""
        self._shutting_down = True
        if self._query_cancel is not None:
            self._query_cancel.set()
        self._cancel_analysis()
        self._cancel_threat_analysis()
        self._backfill_timer.stop()
        self._debounce.stop()

    def is_running(self) -> bool:
        """Return True if any worker pool still has running threads."""
        return self._worker_pool.activeThreadCount() > 0

    @Slot(object)
    def _query_done(self, result) -> None:
        timer = self._perf_operation_timer
        with timer.measure("explore._query_done") if timer is not None else nullcontext():
            # Phase 10K.2: a completion callback must not update the interface once
            # shutdown has started. There is no mandatory cleanup here, so returning
            # early is safe.
            if self._shutting_down:
                return
            if result is None:
                return
            (
                token,
                key,
                summary,
                moves,
                games_page,
                matching_count,
                corpus,
                readiness,
                sources,
                variants,
            ) = result
            if token != self._query_token or key != self._current_query_key:
                return
            self._query_is_current = True
            self._loaded = True
            self._loading = False
            game_limit = int(self.games_to_check.currentData())
            self._latest_moves = moves
            self._show_summary(summary, game_limit)
            self._show_moves(moves)
            self._refresh_recommendation_arrows()
            self._show_games(games_page.games, append=False)
            self._latest_matching_count = matching_count
            self.games_count_label.setText(
                f"{matching_count:,} matching "
                f"{'game' if matching_count == 1 else 'games'}"
            )
            self.games_empty_label.setVisible(matching_count == 0)
            self.games_table.setVisible(matching_count > 0)
            self.open_analysis_button.setEnabled(
                bool(self.games_table.selectionModel().selectedRows())
            )
            self._show_sources(sources)
            self._show_variants(variants)
            if token != self._query_token:
                return
            self._next_cursor = games_page.next_cursor
            self.next_games_button.setEnabled(self._next_cursor is not None)
            game_count, position_count, indexed_plies = corpus
            self.aggregate_label.setText(
                f"Corpus {game_count:,} games · {position_count:,} positions"
            )
            self.aggregate_label.setToolTip(
                f"{game_count:,} imported games · {position_count:,} indexed positions · "
                f"{indexed_plies:,} indexed plies."
            )
            index_status, index_error = readiness
            if index_status == "complete":
                readiness_label = "INDEX READY"
                readiness_object_name = "StatusBadgeGood"
            elif index_error:
                readiness_label = "INDEX ISSUE"
                readiness_object_name = "StatusBadgeBad"
            else:
                readiness_label = "INDEXING"
                readiness_object_name = "StatusBadge"
            self.database_status_label.setText(
                f"LOCAL CORPUS · {game_count:,} games · {readiness_label}"
            )
            self.database_status_label.setObjectName(readiness_object_name)
            self.database_status_label.style().unpolish(self.database_status_label)
            self.database_status_label.style().polish(self.database_status_label)
            if index_error:
                self.database_status_label.setToolTip(
                    f"Explorer index status: {index_status}. Skipped PGN details: {index_error}"
                )
            else:
                self.database_status_label.setToolTip(
                    f"{game_count:,} imported games. Explorer index status: {index_status}."
                )
            matched_noun = "game" if summary.matched_games == 1 else "games"
            self.status_label.setText(
                f"{summary.matched_games:,} matching {matched_noun} · "
                f"{summary.selected_games:,} checked / {summary.eligible_games:,} eligible"
            )
            self.status_label.setToolTip(
                f"{summary.matched_games:,} full filtered position matches; "
                f"{summary.eligible_games:,} eligible games; "
                f"{summary.selected_games:,} selected/checked; "
                f"{summary.indexed_games:,} indexed/considered."
            )

    def _show_sources(self, sources: tuple[str, ...]) -> None:
        self._show_filter_options(
            self.source_filter,
            "All platforms",
            tuple((source.replace("_", " ").title(), source) for source in sources),
        )

    def _show_variants(self, variants: tuple[str, ...]) -> None:
        self._show_filter_options(
            self.variant_filter,
            "All variants",
            tuple((variant, variant) for variant in variants),
        )

    def _show_filter_options(
        self,
        combo: QComboBox,
        placeholder: str,
        options: tuple[tuple[str, str], ...],
    ) -> None:
        selected = combo.currentData()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(placeholder, "")
        for label, value in options:
            combo.addItem(label, value)
        index = combo.findData(selected)
        combo.setCurrentIndex(max(0, index))
        combo.blockSignals(False)
        if selected and index < 0:
            self._schedule_refresh()

    @Slot(object)
    def _query_failed(self, failure) -> None:
        token, message = failure
        if token != self._query_token:
            return
        # Mandatory cleanup (busy state) always runs, even during shutdown.
        self._loading = False
        # Phase 10K.4: suppress the status message once shutdown has started.
        if self._shutting_down:
            return
        self.status_label.setText(f"Explorer query failed: {message}")

    def _on_game_limit_changed(self, _index: int) -> None:
        self.settings_repository.set(
            "explorer.games_to_check", int(self.games_to_check.currentData())
        )
        self._schedule_refresh()

    def _on_popular_options_changed(self, checked: bool) -> None:
        self.settings_repository.set("explorer.show_popular_lines", checked)
        self._refresh_recommendation_arrows()

    def _on_popular_count_changed(self, _index: int) -> None:
        self.settings_repository.set(
            "explorer.popular_lines", int(self.popular_line_count.currentData())
        )
        self._refresh_recommendation_arrows()

    def _refresh_recommendation_arrows(self) -> None:
        legal_moves = {move.uci() for move in self.session.board.legal_moves}
        popular: list[ArrowSpec] = []
        if self._query_is_current and self.popular_toggle.isChecked():
            count = int(self.popular_line_count.currentData())
            for index, stat in enumerate(self._latest_moves):
                if len(popular) >= count:
                    break
                if stat.move_uci not in legal_moves:
                    continue
                popular.append(
                    ArrowSpec(
                        uci=stat.move_uci,
                        color="#2F6FED",
                        alpha=max(72, 238 - index * 28),
                        width=max(3.0, 6.2 - index * 0.48),
                        sources=("popular",),
                        label=f"Popular ({stat.games:,} games)",
                        frequency=stat.games,
                    )
                )
        engine: list[ArrowSpec] = []
        if (
            self.engine_toggle.isChecked()
            and self._engine_result is not None
            and self._engine_result.fen == self.session.fen()
        ):
            opacity = {1: 255, 2: 191, 3: 140, 4: 102}
            seen_engine_moves: set[str] = set()
            for line in sorted(self._engine_result.variations, key=lambda item: item.multipv):
                if not line.pv:
                    continue
                uci = line.pv[0]
                if uci not in legal_moves or uci in seen_engine_moves:
                    continue
                seen_engine_moves.add(uci)
                engine.append(
                    ArrowSpec(
                        uci=uci,
                        color="#20B66A",
                        alpha=opacity.get(line.multipv, 77),
                        width=6.0,
                        sources=(f"engine-pv{line.multipv}",),
                        label=f"Engine PV{line.multipv}",
                        rank=line.multipv,
                    )
                )
        self.board.set_popular_arrows(popular)
        self.board.set_engine_arrows(engine)
        by_move = {arrow.uci: arrow for arrow in popular}
        for arrow in engine:
            existing = by_move.get(arrow.uci)
            if existing is None:
                by_move[arrow.uci] = arrow
                continue
            is_best = arrow.rank == 1
            combined_label = (
                "Popular + Engine PV1"
                if is_best
                else f"Popular + Engine PV{arrow.rank}"
            )
            by_move[arrow.uci] = ArrowSpec(
                uci=arrow.uci,
                color="#A78BFA" if is_best else existing.color,
                alpha=255 if is_best else arrow.alpha,
                width=max(existing.width, arrow.width),
                sources=existing.sources + arrow.sources,
                label=combined_label,
                rank=arrow.rank,
                frequency=existing.frequency,
            )
        order = [arrow.uci for arrow in popular]
        order.extend(arrow.uci for arrow in engine if arrow.uci not in order)
        self.board.set_explorer_recommendation_arrows(
            [by_move[uci] for uci in order if uci in by_move]
        )

    def _show_summary(self, summary: ExplorerSummary, game_limit: int) -> None:
        denominator = summary.known_results
        if denominator:
            rates = (
                f"White wins {summary.white_wins / denominator:.1%} • "
                f"Draws {summary.draws / denominator:.1%} • "
                f"Black wins {summary.black_wins / denominator:.1%}"
            )
        else:
            rates = "W/D/L unavailable (no known results)"
        known_noun = "known-result game" if denominator == 1 else "known-result games"
        matched_noun = "game" if summary.matched_games == 1 else "games"
        sample_scope = (
            f"Limited deterministic sample, capped at {game_limit:,} games."
            if summary.eligible_games > summary.selected_games
            else "All eligible filtered games checked."
        )
        self.summary_label.setText(
            f"{summary.eligible_games:,} eligible • {summary.selected_games:,} selected/checked "
            f"• {summary.indexed_games:,} indexed/considered • "
            f"{summary.matched_games:,} {matched_noun} matched.\n"
            f"{sample_scope} Each game is counted once, at its first occurrence.\n"
            f"{rates} of {denominator:,} {known_noun}; "
            f"{summary.unknown_results:,} unknown results excluded."
        )

    def _show_moves(self, moves: tuple[ExplorerMoveStat, ...]) -> None:
        self.move_table.setRowCount(len(moves))
        for row_index, move in enumerate(moves):
            for col_index, value in enumerate((move.san, str(move.games))):
                item = QTableWidgetItem(value)
                if col_index == 0:
                    item.setData(Qt.ItemDataRole.UserRole, move.move_uci)
                    item.setToolTip(
                        f"{move.games:,} games in the deterministic checked sample."
                    )
                self.move_table.setItem(row_index, col_index, item)
            outcomes = (move.white_wins, move.draws, move.black_wins)
            colors = ("#E7EAF2", "#98A2B8", "#30384B")
            for offset, (count, color) in enumerate(zip(outcomes, colors, strict=True), 2):
                cell = QWidget(self.move_table)
                layout = QVBoxLayout(cell)
                layout.setContentsMargins(3, 3, 3, 3)
                layout.setSpacing(2)
                if move.known_results:
                    percent = count / move.known_results
                    value_label = QLabel(f"{percent:.0%}")
                else:
                    percent = 0.0
                    value_label = QLabel("—")
                value_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
                value_label.setObjectName("Muted")
                bar = QProgressBar(cell)
                bar.setRange(0, 100)
                bar.setValue(round(percent * 100))
                bar.setTextVisible(False)
                bar.setFixedHeight(7)
                bar.setToolTip(
                    f"{count:,} of {move.known_results:,} known results; "
                    f"{move.unknown_results:,} unknown results excluded."
                )
                bar.setStyleSheet(
                    "QProgressBar { border:0; border-radius:3px; background:#252b3b; }"
                    f"QProgressBar::chunk {{ border-radius:3px; background:{color}; }}"
                )
                layout.addWidget(value_label)
                layout.addWidget(bar)
                cell.setToolTip(
                    f"{count:,} of {move.known_results:,} known results "
                    f"({percent:.1%}); unknown results are excluded."
                )
                self.move_table.setCellWidget(row_index, offset, cell)

    def _show_games(self, games: tuple[ExplorerGame, ...], *, append: bool) -> None:
        start = self.games_table.rowCount() if append else 0
        if not append:
            self.games_table.setRowCount(0)
        self.games_table.setRowCount(start + len(games))
        for offset, game in enumerate(games):
            row = start + offset
            white = game.white or "Unknown"
            black = game.black or "Unknown"
            if game.white_elo:
                white += f" ({game.white_elo})"
            if game.black_elo:
                black += f" ({game.black_elo})"
            values = (
                f"{white}  vs  {black}",
                f"{game.result}\n{game.date_played or 'Date unavailable'} · "
                f"{game.source_kind.replace('_', ' ')}",
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, game.game_id)
                item.setToolTip(
                    f"{game.white or 'Unknown'} vs {game.black or 'Unknown'} • "
                    f"{game.date_played or 'Date unavailable'} • {game.source_kind}"
                )
                self.games_table.setItem(row, column, item)
            open_button = QToolButton()
            open_button.setText("Open")
            open_button.setFixedWidth(48)
            open_button.setAccessibleName("Open matching game in Analysis")
            open_button.setToolTip("Open this game at its first matching position.")
            open_button.clicked.connect(
                lambda _checked=False, selected_row=row: self._open_game_button(selected_row)
            )
            self.games_table.setCellWidget(row, 2, open_button)

    def _open_game_button(self, row: int) -> None:
        self.games_table.selectRow(row)
        self._open_selected_game(row, 0)

    def _load_next_games(self) -> None:
        if not self._query_is_current:
            return
        cursor = self._next_cursor
        if cursor is None:
            return
        key = self._current_query_key
        filters = self._filters()
        token = self._query_token
        cancel_event = threading.Event()

        def query():
            if cancel_event.is_set():
                return None
            with self._explorer_read_scope(cancel_event) as connection:
                page = self.repository.matching_games(
                    key,
                    filters,
                    after_game_id=cursor,
                    limit=self._PAGE_SIZE,
                    connection=connection,
                )
            return token, key, page

        self._start_worker(
            query,
            self._next_games_done,
            lambda message: self._query_failed((token, message)),
            cancel_event=cancel_event,
        )

    @Slot(object)
    def _next_games_done(self, result) -> None:
        # Phase 10K.4: no page update once shutdown has started.
        if self._shutting_down:
            return
        if result is None:
            return
        token, key, page = result
        if token != self._query_token or key != self._current_query_key:
            return
        self._show_games(page.games, append=True)
        self._next_cursor = page.next_cursor
        self.next_games_button.setEnabled(self._next_cursor is not None)

    def _open_selected_game(self, row: int, _column: int) -> None:
        if not self._query_is_current:
            return
        item = self.games_table.item(row, 0)
        if item is None:
            return
        game_id = int(item.data(Qt.ItemDataRole.UserRole))
        token = self._query_token
        key = self._current_query_key
        cancel_event = threading.Event()

        def load():
            if cancel_event.is_set():
                return None
            with self._explorer_read_scope(cancel_event) as connection:
                pgn, ply = self.repository.game_at_position(
                    game_id, key, connection=connection
                )
            if not pgn or ply is None:
                return token, key, None, "This legacy game has no stored PGN to restore its history."
            parsed = parse_pgn(pgn)
            parsed.session.go_to_ply(ply)
            return token, key, parsed.session, None

        self._start_worker(
            load,
            self._matching_game_loaded,
            lambda message: self._query_failed((token, message)),
            cancel_event=cancel_event,
        )

    @Slot(object)
    def _matching_game_loaded(self, result) -> None:
        # Phase 10K.4: no session swap or page update once shutdown has started.
        if self._shutting_down:
            return
        if result is None:
            return
        token, key, session, error = result
        if token != self._query_token or key != self._current_query_key:
            return
        if error:
            self.status_label.setText(str(error))
            return
        self.session = session
        self._position_changed()

    def _open_selected_game_in_analysis(self) -> None:
        if not self._query_is_current:
            return
        rows = self.games_table.selectionModel().selectedRows()
        if not rows:
            return
        item = self.games_table.item(rows[0].row(), 0)
        if item is None:
            return
        game_id = int(item.data(Qt.ItemDataRole.UserRole))
        token = self._query_token
        key = self._current_query_key
        cancel_event = threading.Event()

        def load():
            if cancel_event.is_set():
                return None
            with self._explorer_read_scope(cancel_event) as connection:
                pgn, ply = self.repository.game_at_position(
                    game_id, key, connection=connection
                )
            if not pgn or ply is None:
                return token, key, None, None, (
                    "This legacy game has no stored PGN to open in Analysis."
                )
            parsed = parse_pgn(pgn)
            if not parsed.session.records and ply > 0:
                return token, key, None, None, "The stored PGN has no restorable move history."
            matched_ply = max(0, min(parsed.session.move_count, ply))
            return token, key, pgn, matched_ply, None

        self._start_worker(
            load,
            self._source_game_loaded,
            lambda message: self._query_failed((token, message)),
            cancel_event=cancel_event,
        )

    @Slot(object)
    def _source_game_loaded(self, result) -> None:
        # Phase 10K.4: never emit the open-in-analysis request once shutdown has
        # started -- the window is closing and must not navigate.
        if self._shutting_down:
            return
        if result is None:
            return
        token, key, pgn, ply, error = result
        if token != self._query_token or key != self._current_query_key:
            return
        if error:
            self.status_label.setText(error)
            return
        self.open_source_game_in_analysis.emit(pgn, ply, self.board.orientation)

    def _position_changed(self) -> None:
        fen = self.session.fen()
        position_changed = (
            fen != self._last_position_fen
            or self.session is not self._last_session
            or self.session.ply != self._last_session_ply
        )
        self._sync_board()
        if not position_changed:
            return
        self._last_position_fen = fen
        self._last_session = self.session
        self._last_session_ply = self.session.ply
        self._cancel_analysis()
        self._cancel_threat_analysis()
        self._clear_engine_result()
        self._refresh_recommendation_arrows()
        self._schedule_refresh()
        if self.engine_toggle.isChecked():
            self._analyze_current_position()
        if self._threat_mode() != "off":
            self._submit_threat_analysis()

    def _clear_engine_result(self) -> None:
        self._engine_result = None
        self.board.set_best_move(None)
        self.board.set_engine_arrows([])
        self.board.set_variation_arrows([])
        self.engine_lines_label.setText("Enable Engine Lines to show current engine candidates.")
        self.engine_status.setText("Position changed; waiting for current-position analysis.")
        self._refresh_recommendation_arrows()

    def _sync_board(self) -> None:
        board = self.session.board
        self.board.set_board(board)
        self.board.set_interactive(True)
        fen = board.fen()
        self.fen_edit.setText(fen)
        self.fen_edit.setToolTip(fen)
        self.fen_edit.setCursorPosition(0)
        self.fen_status.setText(f"Position key: {position_key(board)[:12]} • history-agnostic")
        current_key = position_key(board)
        self.scope_label.setText(f"Atomic · {current_key[:8]}")
        self.scope_label.setToolTip(
            f"Atomic · current position {current_key[:10]}. "
            "Statistics are history-agnostic."
        )
        self.undo_button.setEnabled(self.session.can_undo)
        self.first_button.setEnabled(self.session.ply > 0)
        self.previous_button.setEnabled(self.session.ply > 0)
        self.next_button.setEnabled(self.session.can_redo)
        self.last_button.setEnabled(self.session.ply < self.session.move_count)
        self.move_label.setText(
            "Starting position"
            if self.session.ply == 0
            else f"Ply {self.session.ply} / {self.session.move_count}"
        )

    def _play_move(self, move_uci: str) -> None:
        try:
            self.session.play(move_uci)
        except (AtomicRulesError, ValueError) as exc:
            self.status_label.setText(f"Move rejected: {exc}")
            self._sync_board()
            return
        self._position_changed()

    def _on_move_selected(self, row: int, _column: int) -> None:
        if not self._query_is_current:
            return
        item = self.move_table.item(row, 0)
        if item is None:
            return
        move = item.data(Qt.ItemDataRole.UserRole)
        if move:
            self._play_move(str(move))

    def _undo(self) -> None:
        self._navigate_history_action("previous")

    def _reset(self) -> None:
        self.session = GameSession()
        self._position_changed()

    def _navigate_history_action(self, action: str) -> None:
        target = {
            "first": 0,
            "previous": self.session.ply - 1,
            "next": self.session.ply + 1,
            "last": self.session.move_count,
        }.get(action)
        if target is None or target < 0 or target > self.session.move_count:
            return
        if target == self.session.ply:
            return
        self.session.go_to_ply(target)
        self._position_changed()

    def _load_fen(self) -> None:
        try:
            board = board_from_fen(self.fen_edit.text().strip())
        except ValueError as exc:
            self.status_label.setText(f"Invalid Atomic FEN: {exc}")
            return
        self.session = GameSession(board)
        self._position_changed()

    def _on_engine_toggled(self, checked: bool) -> None:
        self.settings_repository.set("explorer.show_engine_lines", checked)
        if not checked:
            self._cancel_analysis()
            self._engine_result = None
            self.board.set_engine_arrows([])
            self.engine_lines_label.setText("Engine lines are off.")
            self.engine_status.setText("Engine lines are off.")
            self._refresh_recommendation_arrows()
            return
        if self._engine_result is not None and self._engine_result.fen == self.session.fen():
            self._show_engine_analysis(self._engine_result)
        elif self._analysis_running and self._analysis_fen == self.session.fen():
            return
        else:
            self._analyze_current_position()

    def _on_engine_multipv_changed(self, _index: int) -> None:
        self.settings_repository.set(
            "explorer.engine_multipv", int(self.engine_multipv.currentData())
        )
        if self.engine_toggle.isChecked():
            self._cancel_analysis()
            self._analyze_current_position()

    def _analysis_settings(self, *, multipv: int | None = None) -> EngineSettings:
        return EngineSettings(
            depth=int(self.settings_repository.get("engine.depth", 12)),
            movetime_ms=int(self.settings_repository.get("engine.movetime_ms", 1500)),
            threads=int(self.settings_repository.get("engine.threads", 1)),
            hash_mb=int(self.settings_repository.get("engine.hash_mb", 16)),
            multipv=multipv or int(self.engine_multipv.currentData()),
        )

    def _analyze_current_position(self) -> None:
        if self.engine_path is None:
            self.engine_status.setText("Fairy-Stockfish is not available.")
            return
        fen = self.session.fen()
        if self._analysis_running and self._analysis_fen == fen:
            return
        self._cancel_analysis()
        self._analysis_token += 1
        token = self._analysis_token
        self._analysis_cancel = threading.Event()
        cancel_event = self._analysis_cancel
        self._analysis_fen = fen
        settings = self._analysis_settings()
        self._analysis_running = True
        self.engine_status.setText(f"Analyzing current position • MultiPV {settings.multipv}…")

        def analyze():
            if cancel_event.is_set():
                raise AnalysisCancelled("Position analysis cancelled")
            with UCIEngine(self.engine_path) as engine:
                analysis = engine.analyse(fen, settings, cancel_event)
            return token, fen, analysis

        self._start_worker(
            analyze,
            self._analysis_done,
            lambda message: self._analysis_failed((token, message)),
            cancel_event=cancel_event,
        )

    @Slot(object)
    def _analysis_done(self, result) -> None:
        token, fen, analysis = result
        if token != self._analysis_token or fen != self.session.fen():
            return
        # Mandatory cleanup first, even during shutdown.
        self._analysis_running = False
        self._analysis_fen = ""
        # Phase 10K.4: no engine UI update once shutdown has started.
        if self._shutting_down:
            return
        if analysis.fen != fen:
            self._clear_engine_result()
            self.engine_status.setText(
                "Engine returned analysis for a different position; result discarded."
            )
            return
        self._engine_result = analysis
        self._show_engine_analysis(analysis)

    @Slot(object)
    def _analysis_failed(self, failure) -> None:
        token, message = failure
        if token != self._analysis_token:
            return
        # Mandatory cleanup first, even during shutdown.
        self._analysis_running = False
        self._analysis_fen = ""
        # Phase 10K.4: no engine UI update once shutdown has started.
        if self._shutting_down:
            return
        if self._analysis_cancel.is_set():
            self.engine_status.setText("Position analysis cancelled.")
        else:
            self.engine_status.setText(f"Engine analysis failed: {message}")
            self.board.set_engine_arrows([])
            self._refresh_recommendation_arrows()

    def _show_engine_analysis(self, analysis: PositionAnalysis) -> None:
        if not analysis.variations:
            self.engine_status.setText("The engine returned no usable evaluation.")
            self.board.set_engine_arrows([])
            self._refresh_recommendation_arrows()
            return
        ordered = sorted(analysis.variations, key=lambda line: line.multipv)
        variation = ordered[0]
        score = score_to_white(variation.score_white, chess.WHITE)
        mate = variation.score_white.pov(chess.WHITE).mate()
        score_label = f"{mate:+d} mate" if mate is not None else f"{score / 100:+.2f}"
        best_move = variation.pv[0] if variation.pv else None
        self.board.set_best_move(None)
        legal_moves = set(self.session.board.legal_moves)
        engine_text: list[str] = []
        for index, line in enumerate(ordered):
            if not line.pv:
                continue
            try:
                move = chess.Move.from_uci(line.pv[0])
            except ValueError:
                continue
            if move not in legal_moves:
                continue
            line_score = score_to_white(line.score_white, chess.WHITE)
            line_mate = line.score_white.pov(chess.WHITE).mate()
            line_label = (
                f"M{line_mate:+d}" if line_mate is not None else f"{line_score / 100:+.2f}"
            )
            engine_text.append(f"#{line.multipv} {self.session.board.san(move)} {line_label}")
        self._refresh_recommendation_arrows()
        self.engine_lines_label.setText(
            " · ".join(engine_text) if engine_text else "No legal engine lines returned."
        )
        self.engine_status.setText(
            f"{score_label} • depth {analysis.depth} • {analysis.nodes:,} nodes"
            f" • MultiPV {len(engine_text)}"
            + (f" • best move {best_move}" if best_move else "")
        )

    def _cancel_analysis(self) -> None:
        was_running = self._analysis_running
        self._analysis_cancel.set()
        self._analysis_token += 1
        self._analysis_running = False
        self._analysis_fen = ""
        if hasattr(self, "engine_status") and was_running:
            self.engine_status.setText("Engine search cancelled.")

    @staticmethod
    def _threat_fen_for(board: chess.variant.AtomicBoard) -> str | None:
        if board.is_game_over() or board.is_check():
            return None
        flipped = board.copy()
        flipped.turn = not board.turn
        flipped.ep_square = None
        return flipped.fen()

    def _threat_mode(self) -> str:
        return str(self.threat_display.currentData() or "off")

    @staticmethod
    def _smart_threat_is_critical(fen: str) -> bool:
        """Only search Smart positions with a legal Atomic capture/check candidate."""
        try:
            board = board_from_fen(fen)
        except ValueError:
            return False
        for move in board.legal_moves:
            if board.is_capture(move):
                return True
            probe = board.copy(stack=False)
            probe.push(move)
            outcome = probe.outcome(claim_draw=False)
            if outcome is not None and outcome.winner == board.turn:
                return True
            if probe.is_check():
                return True
        return False

    def _on_threat_mode_changed(self, _index: int) -> None:
        mode = self._threat_mode()
        self.settings_repository.set("explorer.threat_display", mode)
        if mode == "off":
            self._cancel_threat_analysis()
            self.engine_status.setText("Threat display is off.")
            return
        self._submit_threat_analysis()

    def _submit_threat_analysis(self) -> None:
        if self.engine_path is None or self._threat_mode() == "off":
            return
        current_fen = self.session.fen()
        if self._threat_running_fen == current_fen:
            return
        threat_fen = self._threat_fen_for(self.session.board)
        self.board.set_threat_arrows([])
        if threat_fen is None:
            self._threat_result = None
            self._threat_for_fen = current_fen
            self.engine_status.setText("No tactical threat analysis for this position.")
            return
        if (
            self._threat_mode() == "smart"
            and not self._smart_threat_is_critical(threat_fen)
        ):
            self._threat_result = None
            self._threat_for_fen = current_fen
            self.engine_status.setText(
                "Smart threat check skipped: no legal Atomic capture/check candidate."
            )
            return
        self._threat_token += 1
        token = self._threat_token
        self._threat_cancel = threading.Event()
        cancel_event = self._threat_cancel
        self._threat_running_fen = current_fen
        base = self._analysis_settings(
            multipv=min(max(int(self.engine_multipv.currentData()), 3), 5)
        )
        settings = EngineSettings(
            depth=min(base.depth, 10),
            movetime_ms=min(base.movetime_ms or 600, 600),
            threads=base.threads,
            hash_mb=base.hash_mb,
            multipv=base.multipv,
        )
        self.engine_status.setText(
            f"Checking validated Atomic threats ({self._threat_mode()})…"
        )

        def analyze():
            if cancel_event.is_set():
                raise AnalysisCancelled("Threat analysis cancelled")
            with UCIEngine(self.engine_path) as engine:
                analysis = engine.analyse(threat_fen, settings, cancel_event)
            return token, current_fen, threat_fen, analysis

        self._start_worker(
            analyze,
            self._threat_analysis_done,
            lambda message: self._threat_analysis_failed((token, current_fen, message)),
            cancel_event=cancel_event,
        )

    @Slot(object)
    def _threat_analysis_done(self, result) -> None:
        token, current_fen, threat_fen, analysis = result
        if (
            token != self._threat_token
            or self._threat_mode() == "off"
            or current_fen != self.session.fen()
        ):
            return
        self._threat_running_fen = ""
        self._threat_for_fen = current_fen
        # Phase 10K.4: no threat-arrow UI update once shutdown has started.
        if self._shutting_down:
            return
        if analysis.fen != threat_fen:
            self._threat_result = None
            self.board.set_threat_arrows([])
            self.engine_status.setText(
                "Threat analysis returned a different position; result discarded."
            )
            return
        self._threat_result = detect_opponent_threat(analysis)
        if self._threat_result is None:
            self.board.set_threat_arrows([])
            self.engine_status.setText("No validated tactical threat for this position.")
            return
        threat_board = board_from_fen(threat_fen)
        move = chess.Move.from_uci(self._threat_result.uci)
        if move not in threat_board.legal_moves:
            self._threat_result = None
            self.board.set_threat_arrows([])
            self.engine_status.setText("No validated tactical threat for this position.")
            return
        self.board.set_threat_arrows(
            [
                ArrowSpec(
                    uci=move.uci(),
                    color="#D9534F",
                    alpha=225,
                    width=5.5,
                    sources=("validated-threat",),
                    label=f"Validated threat: {self._threat_result.reason}",
                )
            ]
        )
        self.engine_status.setText(
            f"Validated {self._threat_result.reason} threat: "
            f"{threat_board.san(move)} ({move.uci()})."
        )

    @Slot(object)
    def _threat_analysis_failed(self, failure) -> None:
        token, fen, message = failure
        if token != self._threat_token or fen != self.session.fen():
            return
        # Mandatory cleanup first, even during shutdown.
        self._threat_running_fen = ""
        # Phase 10K.4: no threat-arrow UI update once shutdown has started.
        if self._shutting_down:
            return
        if self._threat_cancel.is_set():
            return
        self.board.set_threat_arrows([])
        self.engine_status.setText(f"Threat analysis failed: {message}")

    def _cancel_threat_analysis(self) -> None:
        self._threat_cancel.set()
        self._threat_token += 1
        self._threat_running_fen = ""
        self._threat_for_fen = ""
        self._threat_result = None
        if hasattr(self, "board"):
            self.board.set_threat_arrows([])

    def _run_backfill_batch(self) -> None:
        if self._backfill_active:
            return
        self._backfill_active = True
        self.status_label.setText("Checking the resumable Explorer index…")
        # ``backfill_batch`` opens its own worker-owned connection inside the
        # QRunnable's thread (see ``ExplorerRepository._backfill_transaction``),
        # so the batch never reads from or commits on the shared GUI-thread
        # connection while this page keeps querying the corpus on the main thread.
        self._start_worker(
            lambda: self.repository.backfill_batch(limit=50),
            self._backfill_done,
            self._backfill_failed,
        )

    @Slot(object)
    def _backfill_done(self, progress: BackfillProgress) -> None:
        # Mandatory cleanup first, even during shutdown.
        self._backfill_active = False
        # Phase 10K.4: never reschedule the backfill timer or refresh the page
        # while the application is shutting down.
        if self._shutting_down:
            return
        if progress.processed_games:
            self.status_label.setText(
                f"Explorer index backfill: checked {progress.processed_games} games; "
                f"indexed {progress.indexed_games}; "
                f"skipped {progress.skipped_without_pgn} without PGN; "
                f"skipped {progress.skipped_invalid_pgn} invalid PGNs."
            )
            self._schedule_refresh(immediate=True)
        if progress.last_error:
            self.status_label.setText(
                f"Explorer backfill skipped invalid PGNs: {progress.last_error}"
            )
        if not progress.complete:
            self._backfill_timer.start(0)

    @Slot(str)
    def _backfill_failed(self, message: str) -> None:
        # Mandatory cleanup first, even during shutdown.
        self._backfill_active = False
        if self._shutting_down:
            return
        self.status_label.setText(f"Explorer index backfill failed: {message}")

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        # Phase 10K.2: do not call waitForDone() here — it blocks the GUI thread.
        # The MainWindow's async shutdown drain (_poll_shutdown_drain) waits for
        # all page worker pools to become idle before closing the database.
        self.notify_shutdown()
        self._worker_pool.clear()
        super().closeEvent(event)
