from __future__ import annotations

import os
import threading
from contextlib import nullcontext
from pathlib import Path

import chess
import chess.engine
import chess.variant
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QShowEvent
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.ai.coach import Coach
from atomic_lab.ai.config import AISettings
from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.domain.analysis import MoveAssessment, PositionAnalysis, assess_move
from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import (
    AtomicRulesError,
    board_from_fen,
    mover_score_to_white,
    score_to_white,
    terminal_pov_score,
)
from atomic_lab.domain.variations import VariationTree
from atomic_lab.engine.service import AnalysisCancelled, AsyncEngineService
from atomic_lab.engine.uci import AnalysisCancelled, EngineError, EngineSettings, UCIEngine
from atomic_lab.gui.board_widget import ArrowSpec, BoardWidget
from atomic_lab.gui.design_tokens import OBJ_EVAL_SCORE, OBJ_MUTED
from atomic_lab.gui.eval_graph import EvalPoint, EvaluationGraphWidget
from atomic_lab.gui.evaluation_bar import EvaluationBar
from atomic_lab.gui.layout_parts import (
    OBJ_PANEL,
    OBJ_PANEL_TITLE,
    board_column,
    content_panel,
    page_header,
    primary_button,
    secondary_button,
    status_badge,
)
from atomic_lab.gui.theme import CLASSIFICATION_COLORS
from atomic_lab.gui.wheel_safe import WheelSafeComboBox, WheelSafeSlider
from atomic_lab.gui.workers import run_async
from atomic_lab.review.mistakes import categorize_mistake
from atomic_lab.review.pgn import PGNError, export_session, parse_pgn
from atomic_lab.review.service import GameReviewService, ReviewResult
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ExplanationCache, GameRepository, MoveRepository, SettingsRepository


class _StatusLabel(QLabel):
    """A wrapping status label that mirrors its full text into a tooltip.

    Its host row is given a fixed height so engine notices and evaluation
    lines cannot resize the board. When a very long message has to be clipped
    to fit that fixed height, the complete text stays reachable on hover
    instead of being lost.
    """

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setToolTip(text)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt override
        super().setText(text)
        self.setToolTip(text)


class AnalysisPage(QWidget):
    _game_review_progress = Signal(int, int, int)

    def __init__(
        self,
        database: Database,
        engine_path: Path | None,
        credentials: CredentialStore,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.database = database
        self.engine_path = engine_path
        self.credentials = credentials
        self.settings_repo = SettingsRepository(database)
        self.games = GameRepository(database)
        self.moves = MoveRepository(database)
        self.session = GameSession()
        # The mainline is the game as imported/created; ``self.session`` may be
        # swapped to a variation session during manual exploration, but the
        # original line is always preserved here.
        self._mainline_session = self.session
        self.variation_tree = VariationTree(self.session)
        self._manual_moves_go_to_variation = False
        self._updating_variation_combo = False
        self.engine_service = AsyncEngineService(engine_path) if engine_path is not None else None
        if self.engine_service is not None:
            service = self.engine_service
            self.destroyed.connect(lambda _obj=None, service=service: service.close())
        self.coach = self._make_coach()
        self.current_analysis: PositionAnalysis | None = None
        self.current_threat_analysis: PositionAnalysis | None = None
        self._threat_for_fen: str = ""
        self.live_game_id: int | None = None
        self._game_headers: dict[str, str] = {}
        self._hint_level = 0
        self._pending_hint = False
        self._request = None
        self._request_callback = None
        self._request_fen = ""
        self._initial_analysis_requested = False
        self._retry_request = None
        self._preview_board: chess.variant.AtomicBoard | None = None
        # When set, the move list highlights this ply (the move a quiz was
        # generated from) while the board sits on the position just before it.
        self._highlight_ply: int | None = None
        self._workers = []
        # Phase 10K.2: central shutdown gate.
        self._shutting_down = False
        # Per-ply move assessments for the loaded game, reusing the same
        # assessment/classification logic as Game Review (assess_move +
        # categorize_mistake). Empty when no loaded game has been classified.
        self._assessments_by_ply: dict[int, MoveAssessment] = {}
        self._review_explanations_by_ply: dict[int, str] = {}
        self._classify_worker = None
        self._classify_token = 0
        self._game_review_cancel_event = threading.Event()
        self._game_review_running = False
        self._game_review_progress_dialog: QProgressDialog | None = None
        self._game_review_cancel_button = None
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(75)
        self._poll_timer.timeout.connect(self._poll_analysis)
        self._arrow_refresh_seconds = int(
            self.settings_repo.get("analysis.arrow_refresh_seconds", 2)
        )
        if self._arrow_refresh_seconds not in (1, 2, 3, 5):
            self._arrow_refresh_seconds = 2
        self._auto_depth = self.settings_repo.get("engine.auto_depth", False) is True
        self._unlimited_search = (
            self.settings_repo.get("analysis.unlimited_search", False) is True
        )
        self._arrow_timer = QTimer(self)
        self._arrow_timer.setInterval(self._arrow_refresh_seconds * 1000)
        self._arrow_timer.timeout.connect(self._redraw_live_arrows)
        self._pending_arrow_refresh = False
        self._last_partial: PositionAnalysis | None = None
        # Optional performance instrumentation (set by MainWindow if enabled)
        self._perf_operation_timer = None

        self._build_ui()
        self._refresh_variation_selector()
        self._refresh_board()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._initial_analysis_requested and not self._shutting_down:
            self._initial_analysis_requested = True
            self._submit_current_analysis()

    def _apply_status_bar_height(self) -> None:
        """Reserve a fixed two-line height for the board status / evaluation row.

        The row's height must not follow the text: engine notices and
        evaluation summaries change length constantly during a search, and a
        growing row would steal vertical space from the board above it. The
        stylesheet font is only resolved once the widgets are polished, so this
        is recomputed whenever the font changes (see :meth:`changeEvent`).
        """
        line_height = max(
            self.board_status.fontMetrics().lineSpacing(),
            self.eval_label.fontMetrics().lineSpacing(),
        )
        height = 2 * line_height
        if height == self._status_bar_height:
            return
        self._status_bar_height = height
        self.status_bar.setFixedHeight(height)
        self.board_status.setFixedHeight(height)
        self.eval_label.setFixedHeight(height)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._apply_status_bar_height()

    def _make_coach(self) -> Coach:
        settings = AISettings(
            provider=str(self.settings_repo.get("ai.provider", "ollama")),
            model=str(self.settings_repo.get("ai.model", "")),
            endpoint=str(self.settings_repo.get("ai.endpoint", "")),
            temperature=float(self.settings_repo.get("ai.temperature", 0.2)),
            timeout_seconds=float(self.settings_repo.get("ai.timeout_seconds", 30.0)),
        )
        return Coach(settings, self.credentials, ExplanationCache(self.database))

    def reload_ai_settings(self) -> None:
        self.coach = self._make_coach()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # --- Page header ----------------------------------------------------
        header, header_layout = page_header(
            "Atomic Chess Analysis",
            "Position analysis with Fairy-Stockfish",
        )
        # Compact secondary status area: the engine / rules badges sit at the
        # right of the header so the toolbar below keeps only actionable
        # controls. Both badges stay visible at every window size.
        self.engine_badge = status_badge("Fairy-Stockfish", "good")
        self.atomic_mode_badge = status_badge("Atomic Mode", "good")
        header_layout.addWidget(self.engine_badge)
        header_layout.addWidget(self.atomic_mode_badge)
        root.addWidget(header)

        # --- Primary analysis toolbar --------------------------------------
        # Compact control strip: Load Position, PGN, Depth, MultiPV, Start/Stop.
        toolbar = QFrame()
        toolbar.setObjectName(OBJ_PANEL)
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(10, 8, 10, 8)
        toolbar_layout.setSpacing(8)

        self.load_position_button = secondary_button("Load Position")
        self.pgn_button = secondary_button("PGN")
        toolbar_layout.addWidget(self.load_position_button)
        toolbar_layout.addWidget(self.pgn_button)

        # The busy indicator is a slim bar inside the (fixed-height) toolbar
        # rather than its own row. A widget that appears and disappears in the
        # vertical stack just above the board used to hand ~33px back and forth
        # to the splitter on every search — that is exactly what made the board
        # shrink and then spring back while the engine worked. The toolbar's
        # height is fixed by its buttons, and the bar sits ahead of the flexible
        # spacer, so toggling it can move neither the board nor other controls.
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedHeight(8)
        self.progress.setMinimumWidth(56)
        self.progress.setMaximumWidth(140)
        self.progress.hide()
        toolbar_layout.addWidget(self.progress)
        self.retry_analysis_button = secondary_button("Retry Analysis")
        self.retry_analysis_button.hide()
        self.retry_analysis_button.clicked.connect(self._retry_analysis)
        toolbar_layout.addWidget(self.retry_analysis_button)

        toolbar_layout.addStretch(1)

        # Depth & MultiPV dropdowns keep the toolbar compact while the full
        # sliders remain available in the Info tab.
        self.depth_combo = WheelSafeComboBox()
        self.depth_combo.addItem("Auto")
        self.depth_combo.addItems([str(d) for d in range(1, 31)])
        self.multipv_combo = WheelSafeComboBox()
        self.multipv_combo.addItems([str(m) for m in range(1, 11)])
        toolbar_layout.addWidget(QLabel("Depth"))
        toolbar_layout.addWidget(self.depth_combo)
        toolbar_layout.addWidget(QLabel("MultiPV"))
        toolbar_layout.addWidget(self.multipv_combo)

        self.analyse_button = primary_button("▶ Start Analysis")
        self.analyse_button.setText("Review Game")
        self.analyse_button.setToolTip(
            "Analyze every move in the loaded game and populate the evaluation graph."
        )
        self.stop_button = secondary_button("■ Stop")
        self.stop_button.setEnabled(False)
        toolbar_layout.addWidget(self.analyse_button)
        toolbar_layout.addWidget(self.stop_button)

        root.addWidget(toolbar)

        # --- Secondary toolbar: game / edit controls -----------------------
        # Short enough to stay readable at the minimum window width; the
        # playback toggles live in the scrollable sidebar below.
        play_row = QHBoxLayout()
        play_row.setSpacing(8)
        self.new_button = QPushButton("New")
        self.import_button = QPushButton("Import")
        self.export_button = QPushButton("Export PGN")
        self.undo_button = QPushButton("Undo")
        self.redo_button = QPushButton("Redo")
        self.restart_button = QPushButton("Restart")
        self.flip_button = QPushButton("Flip")
        for w in (
            self.new_button, self.import_button, self.export_button,
            self.undo_button, self.redo_button, self.restart_button, self.flip_button,
        ):
            w.setMinimumWidth(0)
            play_row.addWidget(w)
        play_row.addStretch(1)
        self.hint_button = QPushButton("Hint")
        self.engine_move_button = QPushButton("Engine move")
        play_row.addWidget(self.hint_button)
        play_row.addWidget(self.engine_move_button)
        root.addLayout(play_row)

        # --- Main workspace: board (left) + analysis sidebar (right) --------
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # Left: dedicated board container.
        left, left_layout = board_column()

        board_row = QHBoxLayout()
        board_row.setSpacing(6)
        self.evaluation_bar = EvaluationBar()
        self.board_widget = BoardWidget()
        board_row.addWidget(self.evaluation_bar)
        board_row.addWidget(self.board_widget, 1)
        left_layout.addLayout(board_row, 1)

        # The status / evaluation line is hosted in a fixed-height bar. Engine
        # notices ("Analyzing…") and evaluation summaries change length while a
        # search runs; if the row were free to grow, the board above it would
        # shrink and only spring back once the text settled. Reserving two text
        # lines keeps the board steady. The labels still wrap and keep their
        # whole message in a tooltip, so nothing is lost when a longer notice
        # is clipped to the reserved height.
        self.board_status = _StatusLabel("White to move")
        self.board_status.setObjectName("SectionTitle")
        self.board_status.setWordWrap(True)
        self.eval_label = _StatusLabel("Evaluation: —")
        self.eval_label.setObjectName(OBJ_MUTED)
        self.eval_label.setWordWrap(True)
        self.status_bar = QWidget()
        status_row = QHBoxLayout(self.status_bar)
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(12)
        status_row.addWidget(self.board_status)
        status_row.addWidget(self.eval_label, 1)
        self._status_bar_height = 0
        self._apply_status_bar_height()
        left_layout.addWidget(self.status_bar)

        splitter.addWidget(left)

        # Right: scrollable sidebar with panels.
        sidebar_scroll = QScrollArea()
        sidebar_scroll.setWidgetResizable(True)
        sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sidebar_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        sidebar_scroll.setMinimumWidth(320)
        self.sidebar_scroll = sidebar_scroll
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(8)
        self.sidebar_layout = right_layout

        # Engine settings shared by toolbar combos and Info-tab sliders.
        self._time_steps_ms = [200, 500, 1000, 1500, 2000, 3000, 5000, 10000, 15000, 30000, 60000]
        self._hash_steps_mb = [16, 32, 64, 128, 256, 512, 1024, 2048, 4096]
        self._max_threads = max(16, min(64, os.cpu_count() or 16))
        defaults = self._engine_settings()

        self.time_slider, self.time_value_label, time_row = self._make_slider(
            0, len(self._time_steps_ms) - 1,
            min(range(len(self._time_steps_ms)), key=lambda i: abs(self._time_steps_ms[i] - defaults.movetime_ms)),
        )
        self.multipv_slider, self.multipv_value_label, multipv_row = self._make_slider(
            1, 10, defaults.multipv
        )
        self.threads_slider, self.threads_value_label, threads_row = self._make_slider(
            1, self._max_threads, min(defaults.threads, self._max_threads)
        )
        self.hash_slider, self.hash_value_label, hash_row = self._make_slider(
            0, len(self._hash_steps_mb) - 1,
            min(range(len(self._hash_steps_mb)), key=lambda i: abs(self._hash_steps_mb[i] - defaults.hash_mb)),
        )
        self.depth_slider, self.depth_value_label, depth_row = self._make_slider(
            1, 30, min(defaults.depth, 30)
        )

        # --- Tabbed analysis panel: Evaluation / Lines / Info ---------------
        self.right_tabs = QTabWidget()
        self.right_tabs.setDocumentMode(True)

        # Evaluation tab ----------------------------------------------------
        eval_tab = QWidget()
        eval_layout = QVBoxLayout(eval_tab)
        eval_layout.setContentsMargins(8, 8, 8, 8)
        eval_layout.setSpacing(8)
        eval_score_row = QHBoxLayout()
        eval_score_row.setSpacing(8)
        self.eval_score_label = QLabel("—")
        self.eval_score_label.setObjectName(OBJ_EVAL_SCORE)
        self.eval_perspective_label = QLabel("White perspective")
        self.eval_perspective_label.setObjectName(OBJ_MUTED)
        eval_score_row.addWidget(self.eval_score_label)
        eval_score_row.addStretch(1)
        eval_score_row.addWidget(self.eval_perspective_label)
        eval_layout.addLayout(eval_score_row)
        self.eval_graph = EvaluationGraphWidget()
        self.eval_graph.setMinimumHeight(120)
        eval_layout.addWidget(self.eval_graph)
        self.right_tabs.addTab(eval_tab, "Evaluation")

        # Lines tab ---------------------------------------------------------
        lines_tab = QWidget()
        lines_layout = QVBoxLayout(lines_tab)
        lines_layout.setContentsMargins(8, 8, 8, 8)
        lines_layout.setSpacing(8)
        self.lines_depth_label = QLabel("")
        self.lines_depth_label.setObjectName(OBJ_MUTED)
        lines_layout.addWidget(self.lines_depth_label)
        self.variations = QListWidget()
        self.variations.setMinimumHeight(160)
        lines_layout.addWidget(self.variations, 1)
        self.return_button = QPushButton("Return to live position")
        self.return_button.setEnabled(False)
        lines_layout.addWidget(self.return_button)
        self.right_tabs.addTab(lines_tab, "Lines")

        # Info tab: engine output + advanced settings -----------------------
        info_tab = QWidget()
        info_layout = QVBoxLayout(info_tab)
        info_layout.setContentsMargins(8, 8, 8, 8)
        info_layout.setSpacing(10)

        info_grid = QFormLayout()
        info_grid.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        info_grid.setSpacing(6)
        self.engine_status_label = QLabel("Idle")
        self.depth_info_label = QLabel("—")
        self.seldepth_info_label = QLabel("—")
        self.nodes_info_label = QLabel("—")
        self.nps_info_label = QLabel("—")
        self.time_info_label = QLabel("—")
        for label, widget in (
            ("Status", self.engine_status_label),
            ("Depth", self.depth_info_label),
            ("Selective depth", self.seldepth_info_label),
            ("Nodes", self.nodes_info_label),
            ("NPS", self.nps_info_label),
            ("Time", self.time_info_label),
        ):
            widget.setObjectName(OBJ_MUTED)
            info_grid.addRow(label, widget)
        info_layout.addLayout(info_grid)

        advanced_title = QLabel("Advanced engine settings")
        advanced_title.setObjectName(OBJ_PANEL_TITLE)
        info_layout.addWidget(advanced_title)
        advanced_form = QFormLayout()
        advanced_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        self.unlimited_search = QCheckBox("No time limit (stop manually)")
        self.unlimited_search.setChecked(self._unlimited_search)
        self.unlimited_search.toggled.connect(self._on_unlimited_search_toggled)
        for label, row_widget in (
            ("Search time", time_row),
            ("Multiple lines", multipv_row),
            ("Threads", threads_row),
            ("Memory", hash_row),
            ("Depth", depth_row),
        ):
            advanced_form.addRow(label, row_widget)
        advanced_form.addRow("Time limit", self.unlimited_search)
        info_layout.addLayout(advanced_form)
        info_layout.addStretch(1)
        self.right_tabs.addTab(info_tab, "Info")

        right_layout.addWidget(self.right_tabs)

        # --- Playback panel -------------------------------------------------
        # Board-interaction controls live in the scrollable sidebar (alongside
        # the other control panels) so they can never be clipped at narrow
        # window widths. All controls keep their original behaviour.
        playback_panel, playback_layout = content_panel("Playback")
        self.playback_panel = playback_panel
        play_as_row = QHBoxLayout()
        play_as_row.setSpacing(8)
        play_as_row.addWidget(QLabel("Play as"))
        self.play_as = WheelSafeComboBox()
        self.play_as.addItems(["Both players", "White", "Black"])
        play_as_row.addWidget(self.play_as, 1)
        playback_layout.addLayout(play_as_row)
        self.play_vs_computer = QCheckBox("Play vs Computer")
        playback_layout.addWidget(self.play_vs_computer)
        self.show_variation_arrows = QCheckBox("Variation arrows")
        self.show_variation_arrows.setChecked(True)
        playback_layout.addWidget(self.show_variation_arrows)
        arrow_refresh_row = QHBoxLayout()
        arrow_refresh_row.setSpacing(8)
        arrow_refresh_row.addWidget(QLabel("Arrow refresh"))
        self.arrow_refresh_combo = WheelSafeComboBox()
        for seconds in (1, 2, 3, 5):
            self.arrow_refresh_combo.addItem(f"{seconds} s", seconds)
        self.arrow_refresh_combo.setCurrentIndex(
            (1, 2, 3, 5).index(self._arrow_refresh_seconds)
        )
        arrow_refresh_row.addWidget(self.arrow_refresh_combo, 1)
        playback_layout.addLayout(arrow_refresh_row)
        self.show_threat = QCheckBox("Show threat")
        self.show_threat.setChecked(False)
        playback_layout.addWidget(self.show_threat)

        # --- Game Info panel ------------------------------------------------
        # Keep available metadata at the top of the scrollable analysis sidebar.
        self.game_info_panel, self.game_info_layout = content_panel("Game Info")
        self.game_info_grid = QFormLayout()
        self.game_info_grid.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        self.game_info_grid.setSpacing(4)
        self.info_white = QLabel("")
        self.game_info_label = self.info_white
        self.info_black = QLabel("")
        self.info_result = QLabel("")
        self.info_date = QLabel("")
        self.info_platform = QLabel("")
        self.info_time_control = QLabel("")
        self.info_variant = QLabel("")
        for label, widget in (
            ("White", self.info_white),
            ("Black", self.info_black),
            ("Result", self.info_result),
            ("Date", self.info_date),
            ("Platform", self.info_platform),
            ("Time", self.info_time_control),
            ("Variant", self.info_variant),
        ):
            widget.setObjectName(OBJ_MUTED)
            self.game_info_grid.addRow(label, widget)
        self.game_info_layout.addLayout(self.game_info_grid)
        right_layout.insertWidget(0, self.game_info_panel)
        self._populate_game_info({})

        # --- Move history panel --------------------------------------------
        history_panel, history_layout = content_panel("Move History")
        self.history = QListWidget()
        self.history.setMinimumHeight(120)
        history_layout.addWidget(self.history, 1)
        right_layout.addWidget(history_panel)

        # --- Manual variations panel ---------------------------------------
        var_panel, var_layout = content_panel("Manual Variations")
        manual_row = QHBoxLayout()
        self.variation_selector = WheelSafeComboBox()
        self.variation_selector.addItem("Main line")
        self.new_variation_button = QPushButton("New variation from here")
        manual_row.addWidget(self.variation_selector, 1)
        manual_row.addWidget(self.new_variation_button)
        var_layout.addLayout(manual_row)
        self.variation_status = QLabel("Viewing: Main line")
        self.variation_status.setObjectName(OBJ_MUTED)
        var_layout.addWidget(self.variation_status)
        right_layout.addWidget(var_panel)

        # --- FEN / PGN panel -----------------------------------------------
        io_panel, io_layout = content_panel("Position & PGN")
        fen_row = QHBoxLayout()
        self.fen_edit = QLineEdit()
        self.fen_edit.setText(self.session.fen())
        self.load_fen_button = QPushButton("Load FEN")
        fen_row.addWidget(self.fen_edit, 1)
        fen_row.addWidget(self.load_fen_button)
        io_layout.addLayout(fen_row)
        self.pgn_edit = QTextEdit()
        self.pgn_edit.setPlaceholderText(
            "Paste a Chess.com (PGN4) or Lichess Atomic PGN here, then click 'Load PGN'."
        )
        self.pgn_edit.setMinimumHeight(70)
        io_layout.addWidget(self.pgn_edit)
        self.load_pgn_button = QPushButton("Load PGN")
        io_layout.addWidget(self.load_pgn_button, 0, Qt.AlignmentFlag.AlignRight)
        right_layout.addWidget(io_panel)

        # --- Explanation panel ---------------------------------------------
        expl_panel, expl_layout = content_panel("Move Explanation")
        self.explanation_panel = expl_panel
        self.explanation_source = QLabel("No move analyzed yet")
        self.explanation_source.setObjectName(OBJ_MUTED)
        expl_layout.addWidget(self.explanation_source)
        self.explanation = QTextEdit()
        self.explanation.setReadOnly(True)
        self.explanation.setMinimumHeight(100)
        expl_layout.addWidget(self.explanation, 1)
        eval_layout.addWidget(expl_panel)
        eval_layout.addStretch(1)

        right_layout.addWidget(playback_panel)
        right_layout.addStretch(1)
        sidebar_scroll.setWidget(right)
        splitter.addWidget(sidebar_scroll)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([740, 420])
        root.addWidget(splitter, 1)

        # Sync combos with slider defaults.
        self._sync_slider_labels()

        # --- Signal connections --------------------------------------------
        self.load_position_button.clicked.connect(self._load_position_dialog)
        self.pgn_button.clicked.connect(self._import_pgn)
        self.new_button.clicked.connect(self._new_game)
        self.import_button.clicked.connect(self._import_pgn)
        self.export_button.clicked.connect(self._export_pgn)
        self.undo_button.clicked.connect(self._undo)
        self.redo_button.clicked.connect(self._redo)
        self.restart_button.clicked.connect(self._restart)
        self.flip_button.clicked.connect(self._flip)
        self.load_fen_button.clicked.connect(self._load_fen)
        self.load_pgn_button.clicked.connect(self._load_pasted_pgn)
        self.analyse_button.clicked.connect(self._start_full_game_review)
        self._game_review_progress.connect(self._update_game_review_progress)
        self.stop_button.clicked.connect(self._stop_analysis)
        self.engine_move_button.clicked.connect(self._play_engine_move)
        self.return_button.clicked.connect(self._return_to_live)
        self.board_widget.move_played.connect(self._play_move)
        self.history.currentRowChanged.connect(self._navigate_history)
        self.variations.itemClicked.connect(self._preview_variation)
        self.play_as.currentIndexChanged.connect(self._play_as_changed)
        self.variation_selector.currentIndexChanged.connect(self._on_variation_selected)
        self.new_variation_button.clicked.connect(self._new_variation)
        self.play_vs_computer.toggled.connect(self._on_play_vs_computer_toggled)
        self.hint_button.clicked.connect(self._show_hint)
        self.show_variation_arrows.toggled.connect(self._on_arrow_options_changed)
        self.show_threat.toggled.connect(self._on_threat_toggled)
        self.depth_combo.currentIndexChanged.connect(self._on_depth_combo_changed)
        self.multipv_combo.currentIndexChanged.connect(self._on_multipv_combo_changed)
        self.arrow_refresh_combo.currentIndexChanged.connect(self._on_arrow_refresh_changed)
        self.eval_graph.ply_selected.connect(self._on_eval_graph_ply_selected)
        for slider in (
            self.time_slider,
            self.multipv_slider,
            self.threads_slider,
            self.hash_slider,
            self.depth_slider,
        ):
            slider.valueChanged.connect(self._sync_slider_labels)
            slider.sliderReleased.connect(self._on_engine_slider_committed)

    @staticmethod
    def _make_slider(minimum: int, maximum: int, value: int) -> tuple[QSlider, QLabel, QWidget]:
        container = QWidget()
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        slider = WheelSafeSlider(Qt.Orientation.Horizontal)
        slider.setRange(minimum, maximum)
        slider.setValue(value)
        label = QLabel("")
        label.setMinimumWidth(58)
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(slider, 1)
        row.addWidget(label)
        return slider, label, container

    def _sync_slider_labels(self) -> None:
        ms = self._time_steps_ms[self.time_slider.value()]
        self.time_value_label.setText(f"{ms}ms" if ms < 1000 else f"{ms // 1000}s" if ms % 1000 == 0 else f"{ms / 1000:.1f}s")
        self.multipv_value_label.setText(f"{self.multipv_slider.value()} / 10")
        self.threads_value_label.setText(f"{self.threads_slider.value()} / {self._max_threads}")
        self.hash_value_label.setText(f"{self._hash_steps_mb[self.hash_slider.value()]}MB")
        self.depth_value_label.setText(str(self.depth_slider.value()))
        # Keep the toolbar combos in sync with the sliders (no signal loop).
        self.depth_combo.blockSignals(True)
        self.depth_combo.setCurrentIndex(
            0 if self._auto_depth else self.depth_slider.value()
        )
        self.depth_combo.blockSignals(False)
        self.multipv_combo.blockSignals(True)
        self.multipv_combo.setCurrentIndex(self.multipv_slider.value() - 1)
        self.multipv_combo.blockSignals(False)

    def _on_depth_combo_changed(self, index: int) -> None:
        if index == 0:
            self._auto_depth = True
            self.settings_repo.set("engine.auto_depth", True)
            self._submit_current_analysis()
            return
        self._auto_depth = False
        self.settings_repo.set("engine.auto_depth", False)
        self.depth_slider.setValue(index)
        self._on_engine_slider_committed()

    def _on_multipv_combo_changed(self, index: int) -> None:
        self.multipv_slider.setValue(index + 1)
        self._on_engine_slider_committed()

    def _on_arrow_refresh_changed(self, _index: int) -> None:
        seconds = self.arrow_refresh_combo.currentData()
        if seconds not in (1, 2, 3, 5):
            return
        self._arrow_refresh_seconds = int(seconds)
        self.settings_repo.set("analysis.arrow_refresh_seconds", self._arrow_refresh_seconds)
        self._arrow_timer.setInterval(self._arrow_refresh_seconds * 1000)

    def _on_unlimited_search_toggled(self, checked: bool) -> None:
        self._unlimited_search = checked
        self.settings_repo.set("analysis.unlimited_search", checked)
        self._on_engine_slider_committed()

    def _load_position_dialog(self) -> None:
        """Open the FEN entry inline by scrolling to the Position & PGN panel."""
        self.sidebar_scroll.ensureWidgetVisible(self.fen_edit)
        self.fen_edit.setFocus()
        self.fen_edit.selectAll()

    def _on_engine_slider_committed(self) -> None:
        if self.sender() is self.depth_slider:
            self._auto_depth = False
            self._sync_slider_labels()
        settings = self._controls_settings()
        self.settings_repo.set("engine.depth", settings.depth)
        self.settings_repo.set("engine.auto_depth", self._auto_depth)
        if settings.movetime_ms is not None:
            self.settings_repo.set("engine.movetime_ms", settings.movetime_ms)
        self.settings_repo.set("engine.threads", settings.threads)
        self.settings_repo.set("engine.hash_mb", settings.hash_mb)
        self.settings_repo.set("engine.multipv", settings.multipv)
        self._submit_current_analysis()

    def _engine_settings(self) -> EngineSettings:
        return EngineSettings(
            depth=int(self.settings_repo.get("engine.depth", 12)),
            movetime_ms=int(self.settings_repo.get("engine.movetime_ms", 1500)),
            threads=int(self.settings_repo.get("engine.threads", 1)),
            hash_mb=int(self.settings_repo.get("engine.hash_mb", 16)),
            multipv=int(self.settings_repo.get("engine.multipv", 3)),
            auto_depth=self._auto_depth,
        )

    def _controls_settings(self) -> EngineSettings:
        return EngineSettings(
            depth=self.depth_slider.value(),
            movetime_ms=(
                None
                if self._unlimited_search
                else self._time_steps_ms[self.time_slider.value()]
            ),
            threads=self.threads_slider.value(),
            hash_mb=self._hash_steps_mb[self.hash_slider.value()],
            multipv=self.multipv_slider.value(),
            auto_depth=self._auto_depth,
        )

    def _history_entry(self, record) -> tuple[str, str | None]:
        """Render one history row label and its classification colour.

        Reuses the per-ply assessment produced by the same logic as Game Review.
        Incomplete engine analyses are never shown as a classification (no
        fabrication): ``analysis_incomplete`` yields no badge.
        """
        move_number = (record.ply + 1) // 2
        prefix = f"{move_number}." if record.mover == chess.WHITE else f"{move_number}..."
        text = f"{prefix} {record.san}"
        assessment = self._assessments_by_ply.get(record.ply)
        if assessment is not None and assessment.classification != "analysis_incomplete":
            text += f"  [{assessment.classification}]"
            return text, CLASSIFICATION_COLORS.get(assessment.classification)
        return text, None

    def _refresh_board(self) -> None:
        self.fen_edit.setText(self.session.fen())
        self.board_widget.set_board(self.session.board)
        self.board_widget.set_last_move(None)
        if self.session.ply:
            record = self.session.records[self.session.ply - 1]
            move = chess.Move.from_uci(record.move_uci)
            self.board_widget.set_last_move((move.from_square, move.to_square))
        self.history.blockSignals(True)
        self.history.clear()
        for record in self.session.records:
            text, color = self._history_entry(record)
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, record.ply)
            if color is not None:
                item.setForeground(QColor(color))
            self.history.addItem(item)
        highlight_ply = self.session.ply
        if self._highlight_ply is not None:
            if self._highlight_ply - 1 == self.session.ply:
                highlight_ply = self._highlight_ply
            else:
                # The board moved away from the quiz position; stop highlighting.
                self._highlight_ply = None
        self.history.setCurrentRow(highlight_ply - 1)
        self.history.blockSignals(False)
        if self.eval_graph.points:
            self.eval_graph.set_current_ply(self.session.ply)
        self.undo_button.setEnabled(self.session.can_undo)
        self.redo_button.setEnabled(self.session.can_redo)
        self._update_turn_status()
        self._refresh_variation_selector()
        self._show_review_explanation(self.session.ply)

    # -- manual variations -------------------------------------------------
    def _sync_session_from_tree(self) -> None:
        """Point ``self.session`` at whatever line the variation tree shows."""
        self.session = self.variation_tree.active_session()

    def _refresh_variation_selector(self) -> None:
        """Rebuild the Main line / variation selector without firing signals."""
        active = self.variation_tree.active_variation()
        variations = self.variation_tree.variations()
        self.variation_selector.blockSignals(True)
        self.variation_selector.clear()
        self.variation_selector.addItem("Main line")
        for index, variation in enumerate(variations, start=1):
            self.variation_selector.addItem(variation.label(index), variation.id)
        if active is None:
            self.variation_selector.setCurrentIndex(0)
            self.variation_status.setText("Viewing: Main line")
        else:
            position = self.variation_selector.findData(active.id)
            if position >= 0:
                self.variation_selector.setCurrentIndex(position)
            self.variation_status.setText(f"Viewing: {active.label(variations.index(active) + 1)}")
        self.variation_selector.blockSignals(False)

    def _on_variation_selected(self, index: int) -> None:
        variation_id = self.variation_selector.itemData(index)
        if variation_id is None:
            self.variation_tree.return_to_mainline()
        else:
            self.variation_tree.select(variation_id)
        self._sync_session_from_tree()
        self._after_line_switch()

    def _new_variation(self) -> None:
        """Start a branch from the position currently on the board."""
        active = self.variation_tree.active_variation()
        if active is None:
            base_ply = self._mainline_session.ply
            base_fen = self._mainline_session.fen()
        else:
            base_ply = active.base_ply + active.session.ply
            base_fen = active.session.fen()
        self.variation_tree.start_variation(
            base_ply=base_ply,
            base_fen=base_fen,
            parent_id=active.id if active is not None else None,
        )
        self._sync_session_from_tree()
        self._after_line_switch()

    def _after_line_switch(self) -> None:
        """Reset transient analysis state after switching mainline/variation."""
        self._stop_analysis()
        self._preview_board = None
        self.return_button.setEnabled(False)
        self.current_analysis = None
        self.current_threat_analysis = None
        self._threat_for_fen = ""
        self._hint_level = 0
        self.board_widget.set_hint_square(None)
        self._refresh_board()
        if self.session is self._mainline_session:
            self._show_review_evaluation(self.session.ply)
        self._submit_current_analysis(clear_eval=False)

    def _update_turn_status(self) -> None:
        board = self.session.board
        if board.is_game_over():
            self.board_status.setText(f"Game over: {board.result()}")
        else:
            self.board_status.setText(f"{'White' if board.turn else 'Black'} to move")
        selected = self.play_as.currentIndex()
        human_turn = not self.play_vs_computer.isChecked() or selected == 0 or (
            selected == 1 and board.turn == chess.WHITE
        ) or (selected == 2 and board.turn == chess.BLACK)
        self.board_widget.set_interactive(human_turn and self._preview_board is None and not board.is_game_over())

    def _play_as_changed(self) -> None:
        if self.play_as.currentIndex() == 1:
            self.board_widget.set_orientation(chess.WHITE)
        elif self.play_as.currentIndex() == 2:
            self.board_widget.set_orientation(chess.BLACK)
        self._update_turn_status()
        self._maybe_trigger_computer_move()

    def _on_play_vs_computer_toggled(self, checked: bool) -> None:
        if checked and self.play_as.currentIndex() == 0:
            self.play_as.setCurrentIndex(1 if self.board_widget.orientation == chess.WHITE else 2)
        self._update_turn_status()
        if checked:
            self._maybe_trigger_computer_move()

    def _is_computer_turn(self) -> bool:
        if not self.play_vs_computer.isChecked() or self._preview_board is not None:
            return False
        board = self.session.board
        if board.is_game_over():
            return False
        selected = self.play_as.currentIndex()
        if selected == 1:
            return board.turn == chess.BLACK
        if selected == 2:
            return board.turn == chess.WHITE
        return False

    def _maybe_trigger_computer_move(self) -> None:
        # Phase 10K.4: never schedule a deferred follow-up move during shutdown.
        if self._shutting_down:
            return
        if not self._is_computer_turn():
            return
        if self.current_analysis is not None and self.current_analysis.fen == self.session.fen() and self.current_analysis.variations:
            best = self.current_analysis.best_move
            expected_fen = self.session.fen()
            QTimer.singleShot(
                100,
                lambda f=expected_fen, m=best: self._play_move(m) if self.session.fen() == f and self._is_computer_turn() else None,
            )

    def _show_hint(self) -> None:
        if self._preview_board is not None or self.session.board.is_game_over():
            return
        if self.current_analysis is None or self.current_analysis.fen != self.session.fen():
            self._pending_hint = True
            self._submit_current_analysis()
            self.board_status.setText("Calculating engine hint…")
            return
        if not self.current_analysis.variations:
            return
        best = self.current_analysis.best_move
        try:
            move = chess.Move.from_uci(best)
        except ValueError:
            return
        if self._hint_level == 0:
            self._hint_level = 1
            self.board_widget.set_hint_square(move.from_square)
            piece = self.session.board.piece_at(move.from_square)
            name = chess.piece_name(piece.piece_type).title() if piece else "Piece"
            self.board_status.setText(f"Hint: Move the {name} on {chess.square_name(move.from_square)}")
        else:
            self._hint_level = 2
            self.board_widget.set_hint_square(None)
            self.board_widget.set_best_move(best)
            self.board_widget.set_variation_arrows([ArrowSpec(uci=best, color=None, alpha=225, width=6.0)])
            san = self.session.board.san(move)
            self.board_status.setText(f"Hint: Best move is {san} ({best})")

    def _new_game(self) -> None:
        self._stop_analysis()
        self.session = GameSession()
        self._mainline_session = self.session
        self.variation_tree.reset(self.session)
        self.live_game_id = None
        self._clear_assessments()
        self.current_analysis = None
        self.current_threat_analysis = None
        self._threat_for_fen = ""
        self._game_headers = {}
        self._populate_game_info({})
        self._reset_info_labels()
        self._preview_board = None
        self.return_button.setEnabled(False)
        self.explanation.clear()
        self.explanation_source.setText("No move analyzed yet")
        self._refresh_board()
        self._submit_current_analysis()

    def _restart(self) -> None:
        self._stop_analysis()
        self._leave_variation()
        self.session.restart()
        self.variation_tree.reset(self.session)
        self.live_game_id = None
        self._clear_assessments()
        self.current_analysis = None
        self.current_threat_analysis = None
        self._threat_for_fen = ""
        self._game_headers = {}
        self._populate_game_info({})
        self._reset_info_labels()
        self._refresh_board()
        self._submit_current_analysis()

    def _load_fen(self) -> None:
        self._leave_variation()
        try:
            self.session.load_fen(self.fen_edit.text().strip())
        except AtomicRulesError as exc:
            QMessageBox.warning(self, "Invalid FEN", str(exc))
            return
        self.variation_tree.reset(self.session)
        self.live_game_id = None
        self._clear_assessments()
        self.current_analysis = None
        self.current_threat_analysis = None
        self._threat_for_fen = ""
        self._game_headers = {}
        self._populate_game_info({})
        self._reset_info_labels()
        self._refresh_board()
        self._submit_current_analysis()

    def load_position(self, fen: str, *, orientation: chess.Color | None = None) -> None:
        """Load an arbitrary Atomic FEN into Analysis mode and start Fairy-Stockfish analysis."""
        self._stop_analysis()
        self._preview_board = None
        self._highlight_ply = None
        self.return_button.setEnabled(False)
        self.session = GameSession(board_from_fen(fen))
        self._mainline_session = self.session
        self.variation_tree.reset(self.session)
        self.live_game_id = None
        self._clear_assessments()
        self.current_analysis = None
        self.current_threat_analysis = None
        self._threat_for_fen = ""
        self._game_headers = {}
        self._populate_game_info({})
        self._reset_info_labels()
        self.explanation.clear()
        self.explanation_source.setText("No move analyzed yet")
        if orientation is not None:
            self.board_widget.set_orientation(orientation)
        else:
            self.board_widget.set_orientation(self.session.board.turn)
        self._refresh_board()
        self._submit_current_analysis()

    def load_pgn(
        self,
        pgn_text: str,
        *,
        headers: dict[str, str] | None = None,
        navigate_to_ply: int | None = None,
        navigate_to_position: int | None = None,
    ) -> None:
        """Load a PGN (Lichess or Chess.com) into Analysis mode and display metadata.

        When ``navigate_to_ply`` is given, the board is placed on the position
        just *before* that move (the quiz position) and the move list highlights
        the move itself. ``navigate_to_position`` places the board after exactly
        that many mainline moves. The complete game and full mainline are
        preserved either way; only the viewing cursor moves.
        """
        if navigate_to_ply is not None and navigate_to_position is not None:
            raise ValueError("Choose either a move ply or a position ply, not both.")
        parsed = parse_pgn(pgn_text)
        self.pgn_edit.setPlainText(pgn_text)
        self._stop_analysis()
        self._clear_assessments()
        self._preview_board = None
        self.return_button.setEnabled(False)
        self.session = parsed.session
        self._mainline_session = self.session
        self.variation_tree.reset(self.session)
        self.live_game_id = None
        self.current_analysis = None
        self.current_threat_analysis = None
        self._threat_for_fen = ""
        merged_headers = dict(parsed.headers)
        if headers:
            for key, value in headers.items():
                if value and not merged_headers.get(key):
                    merged_headers[key] = value
        self._game_headers = merged_headers
        self._populate_game_info(merged_headers)
        self._highlight_ply = None
        if navigate_to_position is not None:
            position_ply = max(0, min(self.session.move_count, navigate_to_position))
            self.session.go_to_ply(position_ply)
        elif navigate_to_ply is not None:
            ply = max(0, min(self.session.move_count, navigate_to_ply))
            if ply > 0:
                self.session.go_to_ply(ply - 1)
                self._highlight_ply = ply
        self._refresh_board()
        self._submit_current_analysis()

    def _clear_assessments(self) -> None:
        """Drop stale game-review data and cancel work tied to the previous game."""
        self._game_review_cancel_event.set()
        self._classify_token += 1
        self._assessments_by_ply = {}
        self._classify_worker = None
        self._game_review_running = False
        self.analyse_button.setEnabled(self.engine_service is not None)
        self._close_game_review_progress()
        self.eval_graph.set_points([])
        self._review_explanations_by_ply = {}
        self.explanation.clear()
        self.explanation_source.setText("No move analyzed yet")

    def _close_game_review_progress(self) -> None:
        dialog = self._game_review_progress_dialog
        self._game_review_progress_dialog = None
        if dialog is None:
            return
        try:
            dialog.canceled.disconnect(self._game_review_cancel_event.set)
        except (RuntimeError, TypeError):
            pass
        if self._game_review_cancel_button is not None:
            try:
                self._game_review_cancel_button.clicked.disconnect(
                    self._game_review_cancel_event.set
                )
            except (RuntimeError, TypeError):
                pass
            self._game_review_cancel_button = None
        dialog.reset()
        dialog.close()

    def _reset_info_labels(self) -> None:
        """Clear engine/game info labels back to their idle state."""
        self.eval_score_label.setText("—")
        self.eval_perspective_label.setText("White perspective")
        self.lines_depth_label.setText("")
        self.engine_status_label.setText("Idle")
        self.depth_info_label.setText("—")
        self.nodes_info_label.setText("—")
        self.nps_info_label.setText("—")
        self.time_info_label.setText("—")
        self.eval_graph.set_points([])

    def _populate_game_info(self, headers: dict[str, str]) -> None:
        """Show only metadata actually present in the loaded game."""
        def player_value(name_key: str, rating_key: str) -> str:
            name = headers.get(name_key, "").strip()
            rating = headers.get(rating_key, "").strip()
            if rating in {"", "?", "-"}:
                rating = ""
            if name in {"?", "-"}:
                name = ""
            if name.casefold() == name_key.casefold() and not rating:
                name = ""
            if name and rating:
                return f"{name} ({rating})"
            if name:
                return name
            return f"{rating} Elo" if rating else ""

        values = (
            (self.info_white, player_value("White", "WhiteElo")),
            (self.info_black, player_value("Black", "BlackElo")),
            (
                self.info_result,
                "" if headers.get("Result", "").strip() in {"", "*", "?"}
                else headers["Result"].strip(),
            ),
            (
                self.info_date,
                next(
                    (
                        value.strip()
                        for value in (headers.get("Date", ""), headers.get("UTCDate", ""))
                        if value.strip() and value.strip() != "????.??.??"
                    ),
                    "",
                ),
            ),
            (self.info_platform, headers.get("Site", "").strip()),
            (
                self.info_time_control,
                "" if headers.get("TimeControl", "").strip() in {"", "-", "?"}
                else headers["TimeControl"].strip(),
            ),
            (self.info_variant, headers.get("Variant", "").strip()),
        )
        has_metadata = False
        for field, value in values:
            field.setText(value)
            self.game_info_grid.setRowVisible(field, bool(value))
            has_metadata = has_metadata or bool(value)
        self.game_info_panel.setVisible(has_metadata)

    def _show_review_explanation(self, ply: int) -> None:
        if self.session is not self._mainline_session:
            self.explanation_source.setText("Manual variation")
            self.explanation.setPlainText(
                "Move explanations are available for the reviewed main game."
            )
            return
        if ply == 0:
            self.explanation_source.setText("Game start")
            self.explanation.setPlainText("Select a move to see its review explanation.")
            return
        text = self._review_explanations_by_ply.get(ply)
        assessment = self._assessments_by_ply.get(ply)
        if text is None or assessment is None:
            return
        self.explanation_source.setText(
            f"{assessment.classification.replace('_', ' ').title()} • Full-game review"
        )
        self.explanation.setPlainText(text)

    def _start_full_game_review(self) -> None:
        """Run Game Review's engine/assessment pipeline for the loaded mainline."""
        # Phase 10K.2: central shutdown gate — reject new work when shutdown has started.
        if self._shutting_down:
            return
        mainline = self._mainline_session
        if not mainline.records:
            self.board_status.setText(
                "Load a PGN or play at least one move before starting a full-game review."
            )
            return
        if self.engine_path is None:
            self.board_status.setText(
                "Fairy-Stockfish is not installed; full-game review is unavailable."
            )
            return
        if self._game_review_running:
            self.board_status.setText("Full-game review is already in progress.")
            return

        review_session = GameSession(board_from_fen(mainline.initial_fen))
        for record in mainline.records:
            review_session.play(record.move_uci)

        self._classify_token += 1
        token = self._classify_token
        cancel_event = threading.Event()
        self._game_review_cancel_event = cancel_event
        self._game_review_running = True
        headers = self._game_headers
        white = headers.get("White", "White")
        black = headers.get("Black", "Black")
        result = headers.get("Result", "*")
        settings = self._controls_settings()
        engine_path = self.engine_path
        database = self.database
        # Offline coach: classification uses only engine facts, never an LLM.
        coach = Coach(AISettings(model=""), self.credentials, ExplanationCache(database))

        self.right_tabs.setCurrentIndex(0)
        self.engine_status_label.setText("Reviewing every move…")
        self.analyse_button.setEnabled(False)
        total_moves = len(review_session.records)
        progress_dialog = QProgressDialog(
            f"Reviewing {total_moves} moves with Fairy-Stockfish…",
            "Cancel review",
            0,
            total_moves,
            self,
        )
        progress_dialog.setWindowModality(Qt.WindowModality.NonModal)
        progress_dialog.setMinimumDuration(0)
        progress_dialog.canceled.connect(cancel_event.set)
        self._game_review_cancel_button = progress_dialog.findChild(QPushButton)
        if self._game_review_cancel_button is not None:
            self._game_review_cancel_button.clicked.connect(cancel_event.set)
        self._game_review_progress_dialog = progress_dialog
        progress_dialog.show()

        def run_review():
            if cancel_event.is_set():
                raise AnalysisCancelled("Game review cancelled")
            with UCIEngine(engine_path) as engine:
                service = GameReviewService(engine, database, coach, settings)
                return service.review_session(
                    review_session,
                    white=white,
                    black=black,
                    result=result,
                    source="analysis",
                    extra_headers=headers,
                    progress=lambda current, total, _move: self._game_review_progress.emit(
                        token, current, total
                    ),
                    cancel_event=cancel_event,
                )

        self._classify_worker = run_async(
            run_review,
            lambda review: self._game_review_done(token, mainline, review),
            lambda message: self._game_review_failed(token, message),
            context=self,
        )

    def _update_game_review_progress(self, token: int, current: int, total: int) -> None:
        if token != self._classify_token or not self._game_review_running:
            return
        dialog = self._game_review_progress_dialog
        if dialog is not None:
            dialog.setMaximum(max(1, total))
            dialog.setValue(current)
            dialog.setLabelText(f"Reviewing move {current} / {total} with Fairy-Stockfish…")
        self.engine_status_label.setText(f"Reviewing move {current} / {total}…")

    def _game_review_done(
        self,
        token: int,
        mainline: GameSession,
        result: ReviewResult,
    ) -> None:
        if token != self._classify_token or self._mainline_session is not mainline:
            return
        self._close_game_review_progress()
        self._game_review_running = False
        self._classify_worker = None
        self.analyse_button.setEnabled(self.engine_service is not None)
        self._assessments_by_ply = {
            reviewed.record.ply: reviewed.assessment for reviewed in result.moves
        }
        self._review_explanations_by_ply = {
            reviewed.record.ply: reviewed.explanation.text for reviewed in result.moves
        }
        self._refresh_board()
        self._refresh_eval_graph()
        if self.session is mainline:
            self._show_review_evaluation(self.session.ply)
        if self.eval_graph.points:
            self.engine_status_label.setText("Full-game review complete")
        else:
            self.engine_status_label.setText("Review complete; no usable evaluations were returned")

    def _game_review_failed(self, token: int, message: str) -> None:
        if token != self._classify_token:
            return
        self._close_game_review_progress()
        self._game_review_running = False
        self._classify_worker = None
        self.analyse_button.setEnabled(self.engine_service is not None)
        if "cancelled" in message.lower():
            self.engine_status_label.setText("Full-game review cancelled")
            self.board_status.setText("Full-game review cancelled")
        else:
            self.engine_status_label.setText("Full-game review failed")
            self.board_status.setText(f"Full-game review failed: {message}")

    @staticmethod
    def _review_score(assessment: MoveAssessment | None, ply: int):
        if assessment is None:
            return None
        analysis = assessment.before if ply == 0 else assessment.after
        if analysis.analysis_complete and analysis.variations:
            return analysis.best_variation.score_white
        if ply > 0:
            return terminal_pov_score(board_from_fen(assessment.after.fen))
        return None

    @staticmethod
    def _format_evaluation(score) -> str:
        white_score = score.pov(chess.WHITE)
        if white_score.is_mate():
            mate = white_score.mate()
            sign = "+" if white_score > chess.engine.Cp(0) else "-"
            return f"{sign}M{abs(mate or 0)}"
        centipawns = white_score.score()
        return f"{centipawns / 100:+.2f}" if centipawns is not None else "—"

    def _show_review_evaluation(self, ply: int) -> None:
        assessment = (
            self._assessments_by_ply.get(ply)
            if ply > 0
            else self._assessments_by_ply.get(1)
        )
        score = self._review_score(assessment, ply)
        if score is None:
            return
        white_cp = self._review_eval_white_cp(assessment, ply)
        label = self._format_evaluation(score)
        self.evaluation_bar.set_score(white_cp)
        self.eval_score_label.setText(label)
        self.eval_perspective_label.setText("White perspective")
        self.eval_label.setText(f"Evaluation: {label} (White perspective) • Full-game review")

    @staticmethod
    def _review_eval_white_cp(assessment: MoveAssessment, ply: int) -> int:
        mover_score = (
            assessment.eval_before_mover if ply == 0 else assessment.eval_after_mover
        )
        return mover_score_to_white(mover_score, assessment.mover)

    def _load_pasted_pgn(self) -> None:
        """Load PGN text pasted into the text box (Chess.com PGN4 or Lichess)."""
        text = self.pgn_edit.toPlainText()
        if not text.strip():
            QMessageBox.information(
                self,
                "No PGN",
                "Paste a Chess.com (PGN4) or Lichess Atomic PGN into the text box first.",
            )
            return
        try:
            self.load_pgn(text)
        except PGNError as exc:
            QMessageBox.warning(
                self,
                "Unsupported or invalid PGN",
                f"This text could not be imported as an Atomic Chess game:\n{exc}",
            )
            return
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid PGN", str(exc))
            return

    def _import_pgn(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import Atomic Chess Game (PGN from Chess.com or Lichess)",
            "",
            "PGN files (*.pgn);;All files (*.*)",
        )
        if not path:
            return
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            QMessageBox.warning(self, "Import failed", f"Could not read the selected file:\n{exc}")
            return
        try:
            self.load_pgn(text)
        except PGNError as exc:
            QMessageBox.warning(
                self,
                "Unsupported or invalid PGN",
                f"This file could not be imported as an Atomic Chess game:\n{exc}",
            )
            return
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid PGN", str(exc))
            return

    def _export_pgn(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export Atomic Chess PGN", "atomic-game.pgn", "PGN files (*.pgn)")
        if not path:
            return
        try:
            Path(path).write_text(export_session(self._mainline_session), encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Export failed", str(exc))

    def _undo(self) -> None:
        if not self.session.can_undo:
            return
        self._stop_analysis()
        self.session.undo()
        self.current_analysis = None
        self._hint_level = 0
        self.board_widget.set_hint_square(None)
        self._refresh_board()
        self._submit_current_analysis()

    def _redo(self) -> None:
        if not self.session.can_redo:
            return
        self._stop_analysis()
        self.session.redo()
        self.current_analysis = None
        self._hint_level = 0
        self.board_widget.set_hint_square(None)
        self._refresh_board()
        self._submit_current_analysis()

    def _flip(self) -> None:
        self.board_widget.set_orientation(chess.BLACK if self.board_widget.orientation == chess.WHITE else chess.WHITE)

    def _navigate_history(self, row: int) -> None:
        if row < 0:
            return
        ply = row + 1
        if ply == self.session.ply:
            return
        self._stop_analysis()
        self.session.go_to_ply(ply)
        self.current_analysis = None
        self._hint_level = 0
        self.board_widget.set_hint_square(None)
        self._refresh_board()
        self._submit_current_analysis()

    def _on_eval_graph_ply_selected(self, ply: int) -> None:
        if self.session is self._mainline_session and ply == self.session.ply:
            return
        self._stop_analysis()
        self._leave_variation()
        self.session.go_to_ply(ply)
        self.current_analysis = None
        self._hint_level = 0
        self.board_widget.set_hint_square(None)
        self._refresh_board()
        self._show_review_evaluation(ply)
        self._submit_current_analysis(clear_eval=False)

    def _keyboard_focus_uses_arrows(self) -> bool:
        """True when the focused control must keep the arrow keys for itself."""
        focus = QApplication.focusWidget()
        return isinstance(
            focus,
            (QLineEdit, QTextEdit, QComboBox, QAbstractSpinBox, QListWidget, QSlider),
        )

    def _leave_variation(self) -> bool:
        """Exit any engine preview / user variation, back to the mainline."""
        changed = False
        if self._preview_board is not None:
            self._preview_board = None
            self.return_button.setEnabled(False)
            changed = True
        if self.variation_tree.is_variation_active():
            self.variation_tree.return_to_mainline()
            self._sync_session_from_tree()
            changed = True
        if changed:
            self._refresh_variation_selector()
        return changed

    def _navigate_mainline(self, ply: int) -> None:
        """Move along the original game line, leaving any variation preview."""
        changed = self._leave_variation()
        mainline = self._mainline_session
        target = max(0, min(mainline.move_count, ply))
        if target == mainline.ply:
            if changed:
                self.board_widget.set_hint_square(None)
                self._refresh_board()
                self._refresh_arrows()
            return
        self._stop_analysis()
        mainline.go_to_ply(target)
        self.current_analysis = None
        self._hint_level = 0
        self.board_widget.set_hint_square(None)
        self._refresh_board()
        self._submit_current_analysis()

    def _handle_navigation_key(self, key: int) -> None:
        """Left/Right/Home/End always walk the imported mainline."""
        current = self._mainline_session.ply
        if key == Qt.Key.Key_Left:
            self._navigate_mainline(current - 1)
        elif key == Qt.Key.Key_Right:
            self._navigate_mainline(current + 1)
        elif key == Qt.Key.Key_Home:
            self._navigate_mainline(0)
        else:
            self._navigate_mainline(self._mainline_session.move_count)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home, Qt.Key.Key_End):
            if self._keyboard_focus_uses_arrows():
                super().keyPressEvent(event)
                return
            self._handle_navigation_key(key)
            event.accept()
            return
        super().keyPressEvent(event)

    def _play_move(self, uci: str) -> None:
        if self._preview_board is not None:
            return
        on_variation = self.variation_tree.is_variation_active()
        before_fen = self.session.fen()
        before_analysis = self.current_analysis if self.current_analysis and self.current_analysis.fen == before_fen else None
        try:
            record = self.session.play(uci)
        except AtomicRulesError as exc:
            QMessageBox.warning(self, "Illegal move", str(exc))
            if on_variation:
                # An illegal first move leaves an unused branch behind.
                self.variation_tree.discard_active_if_empty()
                self._sync_session_from_tree()
                self._refresh_board()
            return
        if on_variation:
            # Manual exploration lives on a branch: the imported game, its PGN
            # and every stored analysis stay untouched.
            if record.explosion_squares:
                self.board_widget.show_explosion(record.explosion_squares)
            self.current_analysis = None
            self._hint_level = 0
            self.board_widget.set_hint_square(None)
            self._refresh_board()
            self._submit_current_analysis()
            return
        self._clear_assessments()
        if self.live_game_id is None:
            self.live_game_id = self.games.create(
                white="White",
                black="Black",
                result="*",
                initial_fen=self.session.initial_fen,
                pgn=export_session(self.session),
                source="live",
            )
        else:
            self.games.update_pgn(self.live_game_id, export_session(self.session))
        if record.explosion_squares:
            self.board_widget.show_explosion(record.explosion_squares)
        self.current_analysis = None
        self._hint_level = 0
        self.board_widget.set_hint_square(None)
        self._refresh_board()
        if before_analysis is None:
            self._request_analysis(
                before_fen,
                lambda analysis, rec=record: self._request_analysis(
                    rec.after_fen,
                    lambda after, rec=rec, before=analysis: self._move_analysis_done(before, after, rec),
                ),
            )
        else:
            self._request_analysis(
                record.after_fen,
                lambda after, rec=record, before=before_analysis: self._move_analysis_done(before, after, rec),
            )

    def _play_engine_move(self) -> None:
        if self.current_analysis is None or self.current_analysis.fen != self.session.fen():
            self.board_status.setText("Wait for the current position analysis")
            return
        self._play_move(self.current_analysis.best_move)

    def _submit_current_analysis(self, *, clear_eval: bool = True) -> None:
        self.current_threat_analysis = None
        self._threat_for_fen = ""
        self.board_widget.set_threat_arrows([])
        self.board_widget.set_variation_arrows([])
        self._request_analysis(
            self.session.fen(),
            self._current_analysis_done,
            clear_eval=clear_eval,
        )

    def _request_analysis(
        self,
        fen: str,
        callback,
        *,
        clear_eval: bool = True,
        settings: EngineSettings | None = None,
    ) -> None:
        # Phase 10K.4: never submit new engine work once shutdown begins.
        if self._shutting_down:
            return
        self._initial_analysis_requested = True
        if clear_eval:
            self.evaluation_bar.set_score(None)
        if self.engine_service is None:
            self.board_status.setText("Fairy-Stockfish is not installed; engine analysis is unavailable")
            self.analyse_button.setEnabled(False)
            self.engine_move_button.setEnabled(False)
            return
        self._stop_analysis()
        self._request_fen = fen
        self._request_callback = callback
        effective_settings = settings or self._controls_settings()
        self._retry_request = (fen, callback, clear_eval, effective_settings)
        self.retry_analysis_button.hide()
        try:
            self._request = self.engine_service.submit(fen, effective_settings)
        except Exception as exc:
            self.board_status.setText(f"Engine error: {exc}")
            self.retry_analysis_button.show()
            return
        self._last_partial = None
        self._pending_arrow_refresh = False
        self.progress.show()
        self.stop_button.setEnabled(True)
        self.engine_status_label.setText("Searching…")
        if clear_eval:
            self.board_status.setText("Analyzing Atomic Chess position…")
        self._poll_timer.start()
        if fen == self.session.fen():
            self._arrow_timer.start()

    def _poll_analysis(self) -> None:
        timer = self._perf_operation_timer
        with timer.measure("analysis._poll_analysis") if timer is not None else nullcontext():
            if self._shutting_down:
                self._stop_analysis()
                return
            if self._request is None:
                self._poll_timer.stop()
                self._arrow_timer.stop()
                return
            if not self._request.future.done():
                partial = self._request.get_partial()
                if (
                    partial is not None
                    and partial is not self._last_partial
                    and partial.fen == self.session.fen()
                    and self._request_fen == self.session.fen()
                    and partial.variations
                ):
                    self._last_partial = partial
                    self._show_live_analysis(partial)
                return
            request = self._request
            callback = self._request_callback
            self._request = None
            self._request_callback = None
            self._poll_timer.stop()
            self._arrow_timer.stop()
            self._pending_arrow_refresh = False
            self.progress.hide()
            self.stop_button.setEnabled(False)
            self.engine_status_label.setText("Idle")
            try:
                result = request.future.result()
            except AnalysisCancelled:
                self.board_status.setText("Analysis cancelled")
                return
            except EngineError as exc:
                self.board_status.setText(str(exc))
                self.retry_analysis_button.show()
                return
            except Exception as exc:
                self.board_status.setText(f"Engine error: {exc}")
                self.retry_analysis_button.show()
                return
            self.retry_analysis_button.hide()
            if callback is not None:
                callback(result)

    def _retry_analysis(self) -> None:
        if self._retry_request is None:
            return
        fen, callback, clear_eval, settings = self._retry_request
        self._request_analysis(
            fen,
            callback,
            clear_eval=clear_eval,
            settings=settings,
        )

    def _stop_analysis(self) -> None:
        if self._request is not None and self.engine_service is not None:
            self.engine_service.cancel_all()
        self._request = None
        self._request_callback = None
        self._poll_timer.stop()
        self._arrow_timer.stop()
        self._pending_arrow_refresh = False
        self.progress.hide()
        self.stop_button.setEnabled(False)

    def _show_live_analysis(self, analysis: PositionAnalysis) -> None:
        timer = self._perf_operation_timer
        with timer.measure("analysis._show_live_analysis") if timer is not None else nullcontext():
            if analysis.fen != self.session.fen():
                return
            self.current_analysis = analysis
            self.variations.clear()
            for line in analysis.variations:
                score = score_to_white(line.score_white)
                item = QListWidgetItem(
                    f"#{line.multipv}  {score / 100:+.2f}  {' '.join(line.pv)}"
                )
                item.setData(Qt.ItemDataRole.UserRole, line.pv)
                self.variations.addItem(item)

            score = score_to_white(analysis.best_variation.score_white)
            self.evaluation_bar.set_score(score)
            self.eval_score_label.setText(f"{score / 100:+.2f}")
            self.eval_perspective_label.setText(
                "Black perspective"
                if self.board_widget.orientation == chess.BLACK
                else "White perspective"
            )
            self.lines_depth_label.setText(f"Depth {analysis.depth}")
            self.depth_info_label.setText(str(analysis.depth))
            self.seldepth_info_label.setText(
                str(analysis.seldepth) if analysis.seldepth else "—"
            )
            self.nodes_info_label.setText(f"{analysis.nodes:,}")
            self.nps_info_label.setText(f"{analysis.nps:,}" if analysis.nps else "—")
            self.time_info_label.setText(
                f"{analysis.time_ms / 1000:.1f}s" if analysis.time_ms else "—"
            )
            self.engine_status_label.setText(f"Analyzing… depth {analysis.depth}")
            self.eval_label.setText(
                f"Evaluation: {score / 100:+.2f} (White perspective)  •  "
                f"Depth {analysis.depth}  •  Nodes {analysis.nodes:,}"
            )
            self._pending_arrow_refresh = True

    def _redraw_live_arrows(self) -> None:
        if not self._pending_arrow_refresh:
            return
        self._pending_arrow_refresh = False
        if (
            self.current_analysis is not None
            and self.current_analysis.fen == self.session.fen()
        ):
            self._refresh_arrows()

    def _current_analysis_done(self, analysis: PositionAnalysis) -> None:
        # Phase 10K.4: suppress the UI refresh and any follow-up work (hint,
        # computer move, threat analysis) once shutdown begins.
        if self._shutting_down:
            return
        if analysis.fen != self.session.fen():
            return
        self.current_analysis = analysis
        self._show_analysis(analysis)
        if self._pending_hint:
            self._pending_hint = False
            self._show_hint()
        if self._is_computer_turn():
            self._maybe_trigger_computer_move()
            return
        if self.show_threat.isChecked():
            self._submit_threat_analysis(analysis.fen)

    def _show_analysis(self, analysis: PositionAnalysis) -> None:
        self.variations.clear()
        if not analysis.variations:
            terminal = terminal_pov_score(board_from_fen(analysis.fen))
            score = score_to_white(terminal) if terminal is not None else None
            self.evaluation_bar.set_score(score)
            self.eval_label.setText(
                f"Evaluation: {score / 100:+.2f} (Game over)" if score is not None else "Evaluation: Game over"
            )
            self.eval_score_label.setText("—" if score is None else f"{score / 100:+.2f}")
            self.board_widget.set_best_move(None)
            self.board_widget.set_variation_arrows([])
            self.board_widget.set_threat_arrows([])
            self._update_turn_status()
            return
        for line in analysis.variations:
            score = score_to_white(line.score_white)
            item = QListWidgetItem(f"#{line.multipv}  {score / 100:+.2f}  {' '.join(line.pv)}")
            item.setData(Qt.ItemDataRole.UserRole, line.pv)
            self.variations.addItem(item)
        best = analysis.best_variation
        score = score_to_white(best.score_white)
        self.evaluation_bar.set_score(score)
        self.eval_score_label.setText(f"{score / 100:+.2f}")
        self.eval_perspective_label.setText(
            "Black perspective" if self.board_widget.orientation == chess.BLACK else "White perspective"
        )
        self.lines_depth_label.setText(f"Depth {analysis.depth}")
        self.depth_info_label.setText(str(analysis.depth))
        self.seldepth_info_label.setText(
            str(analysis.seldepth) if analysis.seldepth else "—"
        )
        self.nodes_info_label.setText(f"{analysis.nodes:,}")
        self.time_info_label.setText(
            f"{analysis.time_ms / 1000:.1f}s" if analysis.time_ms else "—"
        )
        self.nps_info_label.setText(f"{analysis.nps:,}" if analysis.nps else "—")
        self.engine_status_label.setText("Analysis complete")
        self.eval_label.setText(
            f"Evaluation: {score / 100:+.2f} (White perspective)  •  Depth {analysis.depth}  •  Nodes {analysis.nodes:,}"
        )
        self._refresh_eval_graph()
        self._refresh_arrows()
        self._update_turn_status()

    def _refresh_eval_graph(self) -> None:
        """Populate the graph from complete, white-relative review evaluations."""
        points: list[EvalPoint] = []
        records = self._mainline_session.records
        first = self._assessments_by_ply.get(1)
        initial_score = self._review_score(first, 0)
        if first is not None and initial_score is not None and records:
            points.append(
                EvalPoint(
                    ply=0,
                    eval_white_cp=self._review_eval_white_cp(first, 0),
                    classification="good",
                    san="Start",
                    eval_label=self._format_evaluation(initial_score),
                )
            )
        for record in records:
            assessment = self._assessments_by_ply.get(record.ply)
            score = self._review_score(assessment, record.ply)
            if assessment is None or score is None:
                continue
            points.append(
                EvalPoint(
                    ply=record.ply,
                    eval_white_cp=self._review_eval_white_cp(assessment, record.ply),
                    classification=(
                        assessment.classification
                        if assessment is not None
                        and assessment.classification != "analysis_incomplete"
                        else "good"
                    ),
                    san=record.san,
                    eval_label=self._format_evaluation(score),
                )
            )
        self.eval_graph.set_points(points)
        self.eval_graph.set_current_ply(self.session.ply)

    @staticmethod
    def _threat_fen_for(board: chess.variant.AtomicBoard) -> str | None:
        if board.is_game_over() or board.is_check():
            return None
        flipped = board.copy()
        flipped.turn = not board.turn
        flipped.ep_square = None
        return flipped.fen()

    def _submit_threat_analysis(self, for_fen: str) -> None:
        # Phase 10K.2: reject new threat-analysis work once shutdown has started.
        if self._shutting_down:
            return
        if self.engine_service is None or self.session.fen() != for_fen:
            return
        threat_fen = self._threat_fen_for(self.session.board)
        if threat_fen is None:
            self.current_threat_analysis = None
            self._threat_for_fen = ""
            self._refresh_arrows()
            return
        base = self._controls_settings()
        threat_settings = EngineSettings(
            depth=min(base.depth, 10),
            movetime_ms=min(base.movetime_ms or 600, 600),
            threads=base.threads,
            hash_mb=base.hash_mb,
            multipv=min(max(base.multipv, 3), 5),
            auto_depth=False,
        )
        self._request_analysis(
            threat_fen,
            lambda threat_res, expected=for_fen: self._threat_analysis_done(expected, threat_res),
            clear_eval=False,
            settings=threat_settings,
        )

    def _threat_analysis_done(self, for_fen: str, threat_analysis: PositionAnalysis) -> None:
        if self.session.fen() != for_fen:
            return
        self.current_threat_analysis = threat_analysis
        self._threat_for_fen = for_fen
        self._refresh_arrows()

    def _on_arrow_options_changed(self, _checked: bool = False) -> None:
        self._refresh_arrows()

    def _on_threat_toggled(self, checked: bool) -> None:
        self._refresh_arrows()
        if checked and self.current_analysis is not None and self._threat_for_fen != self.session.fen():
            self._submit_threat_analysis(self.session.fen())

    def _refresh_arrows(self) -> None:
        timer = self._perf_operation_timer
        with timer.measure("analysis._refresh_arrows") if timer is not None else nullcontext():
            var_alphas = (225, 150, 100, 68, 48)
            var_widths = (6.0, 5.0, 4.3, 3.7, 3.2)
            threat_alphas = (210, 145, 95, 65, 45)
            threat_widths = (5.5, 4.6, 4.0, 3.4, 3.0)

            analysis = self.current_analysis
            if analysis is not None and analysis.variations and self.show_variation_arrows.isChecked():
                ordered = sorted(analysis.variations, key=lambda v: v.multipv)
                # When Show Threat is also enabled, limit variation arrows to 1st best move only.
                limit = 1 if self.show_threat.isChecked() else len(ordered)
                arrows: list[ArrowSpec] = []
                for idx, line in enumerate(ordered[:limit]):
                    if not line.pv:
                        continue
                    alpha = var_alphas[idx] if idx < len(var_alphas) else max(32, 48 - (idx - 4) * 8)
                    width = var_widths[idx] if idx < len(var_widths) else 3.0
                    arrows.append(ArrowSpec(uci=line.pv[0], color=None, alpha=alpha, width=width))
                self.board_widget.set_best_move(analysis.best_move)
                self.board_widget.set_variation_arrows(arrows)
            else:
                self.board_widget.set_best_move(None)
                self.board_widget.set_variation_arrows([])

            if (
                self.show_threat.isChecked()
                and self.current_threat_analysis is not None
                and self._threat_for_fen == self.session.fen()
                and self.current_threat_analysis.variations
            ):
                ordered_threats = sorted(self.current_threat_analysis.variations, key=lambda v: v.multipv)
                t_arrows: list[ArrowSpec] = []
                for idx, line in enumerate(ordered_threats):
                    if not line.pv:
                        continue
                    alpha = threat_alphas[idx] if idx < len(threat_alphas) else max(30, 45 - (idx - 4) * 8)
                    width = threat_widths[idx] if idx < len(threat_widths) else 2.8
                    t_arrows.append(ArrowSpec(uci=line.pv[0], color="#d9534f", alpha=alpha, width=width))
                self.board_widget.set_threat_arrows(t_arrows)
            else:
                self.board_widget.set_threat_arrows([])

    def _move_analysis_done(self, before: PositionAnalysis, after: PositionAnalysis, record) -> None:
        # Phase 10K.2: central shutdown gate. Once shutdown has started this
        # completion callback must suppress every UI update and the follow-up
        # explanation worker, not merely the worker. It owns no mandatory
        # cleanup, so returning here is safe.
        if self._shutting_down:
            return
        assessment = assess_move(before, after, record.move_uci, record.mover)
        category = categorize_mistake(assessment, record.ply)
        self.current_analysis = after
        self._show_analysis(after)
        if self._is_computer_turn():
            self._maybe_trigger_computer_move()
        elif self.show_threat.isChecked():
            self._submit_threat_analysis(after.fen)
        self.explanation_source.setText(
            f"{assessment.classification.title()} • loss {assessment.eval_loss} cp • generating explanation…"
        )
        self.explanation.setText("Engine assessment complete. Generating grounded explanation…")

        def save_explanation(explanation) -> None:
            self.explanation.setPlainText(explanation.text)
            self.explanation_source.setText(
                f"{assessment.classification.title()} • loss {assessment.eval_loss} cp • "
                f"{'AI provider' if explanation.source == 'ai' else 'factual offline summary'}"
            )
            self.explanation_source.setStyleSheet(
                f"color: {CLASSIFICATION_COLORS.get(assessment.classification, '#97a3b5')};"
            )
            if self.live_game_id is None:
                return
            variations = [
                {
                    "multipv": line.multipv,
                    "score_white_cp": score_to_white(line.score_white),
                    "pv": list(line.pv),
                }
                for line in before.variations
            ]
            self.moves.add(
                game_id=self.live_game_id,
                ply=record.ply,
                position_fen=record.before_fen,
                move_uci=record.move_uci,
                san=record.san,
                best_move=assessment.best_move,
                eval_before=assessment.eval_before_mover,
                eval_after=assessment.eval_after_mover,
                eval_loss=assessment.eval_loss,
                variations=variations,
                explanation=explanation.text,
                classification=assessment.classification,
                category=category,
            )

        self._workers.append(
            run_async(
                lambda: self.coach.explain(assessment, category),
                save_explanation,
                lambda message: self.explanation_source.setText(f"Explanation error: {message}"),
                context=self,
            )
        )

    def _preview_variation(self, item: QListWidgetItem) -> None:
        pv = item.data(Qt.ItemDataRole.UserRole)
        if not pv:
            return
        board = self.session.board.copy()
        try:
            for uci in pv:
                board.push_uci(uci)
        except ValueError:
            return
        self._preview_board = board
        self.board_widget.set_board(board)
        self.board_widget.set_variation_arrows([])
        self.board_widget.set_threat_arrows([])
        self.board_widget.set_best_move(None)
        self.board_widget.set_interactive(False)
        self.return_button.setEnabled(True)
        self.board_status.setText("Previewing engine variation")

    def _return_to_live(self) -> None:
        self._preview_board = None
        self.return_button.setEnabled(False)
        self._refresh_board()
        self._refresh_arrows()

    def notify_shutdown(self) -> None:
        """Phase 10K.2: set the shutdown gate so no new workers can be launched."""
        self._shutting_down = True
        self._game_review_cancel_event.set()
        self._stop_analysis()
        if self.engine_service is not None:
            self.engine_service.close()

    def is_running(self) -> bool:
        """Return True if a worker is still running."""
        return (
            self._game_review_running
            or self._classify_worker is not None
            or bool(self._workers)
            or (
                self.engine_service is not None
                and self.engine_service.shutdown_pending()
            )
        )

    def closeEvent(self, event) -> None:
        self._clear_assessments()
        self._stop_analysis()
        if self.engine_service is not None:
            self.engine_service.close()
        super().closeEvent(event)
