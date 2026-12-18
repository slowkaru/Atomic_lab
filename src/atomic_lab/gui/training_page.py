from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path

import chess
from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal, Slot, Qt
from PySide6.QtGui import QColor, QShowEvent
from PySide6.QtWidgets import (
    QCompleter,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.domain.analysis import (
    EngineVariation,
    MoveAssessment,
    PositionAnalysis,
    assess_move,
    detect_opponent_threat,
)
from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import (
    AtomicRulesError,
    board_from_fen,
    score_to_white,
    terminal_pov_score,
)
from atomic_lab.engine.service import AnalysisCancelled, AnalysisRequest, AsyncEngineService
from atomic_lab.engine.uci import EngineError, EngineSettings, UCIEngine
from atomic_lab.gui.board_widget import ArrowSpec, BoardWidget
from atomic_lab.gui.evaluation_bar import EvaluationBar
from atomic_lab.gui.layout_parts import board_column, page_root, scrollable_sidebar, section_label
from atomic_lab.gui.theme import CLASSIFICATION_COLORS
from atomic_lab.gui.wheel_safe import WheelSafeComboBox, WheelSafeSpinBox
from atomic_lab.gui.workers import run_async
from atomic_lab.review.pgn import PGNError, parse_pgn
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    GameRepository,
    ImportRepository,
    MoveRepository,
    QuizRecord,
    QuizRepository,
    SettingsRepository,
)
from atomic_lab.training.service import (
    AnswerResult,
    CorpusQuizProgress,
    CorpusQuizResult,
    PlayerAnalysisProgress,
    PlayerQuizResult,
    TrainingService,
)

LOGGER = logging.getLogger(__name__)


class _TrainingWorkerSignals(QObject):
    progress = Signal(object)
    result = Signal(object)
    error = Signal(str)


class _TrainingWorker(QRunnable):
    def __init__(self, function: Callable[[Callable[[object], None]], object]) -> None:
        super().__init__()
        self.function = function
        self.signals = _TrainingWorkerSignals()

    @Slot()
    def run(self) -> None:
        try:
            result = self.function(self.signals.progress.emit)
        except Exception as exc:
            self.signals.error.emit(str(exc))
        else:
            self.signals.result.emit(result)


class TrainingPage(QWidget):
    open_in_analysis = Signal(str, object)
    open_source_game_in_analysis = Signal(str, int, object)
    open_in_review = Signal(int, int)
    quiz_attempt_recorded = Signal()

    def __init__(
        self,
        database: Database,
        engine_path: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.database = database
        self.engine_path = engine_path
        self.service = TrainingService(database)
        self.quizzes = QuizRepository(database)
        self.moves_repo = MoveRepository(database)
        self.imports = ImportRepository(database)
        self.games = GameRepository(database)
        self.settings_repo = SettingsRepository(database)
        self.engine_service = AsyncEngineService(engine_path) if engine_path is not None else None
        if self.engine_service is not None:
            service = self.engine_service
            self.destroyed.connect(lambda _obj=None, service=service: service.close())

        self.queue: list[QuizRecord] = []
        self.current_quiz: QuizRecord | None = None
        self.session: GameSession | None = None
        self.answered = False
        self.attempt_recorded = False
        self.active_attempt_id: int | None = None
        self.used_hint = False
        self.hint_level = 0
        self.review_mode = False
        self.target_player_moves = 5
        self.player_moves_done = 0
        self.quiz_completed = False
        self.quiz_failed = False
        self.quiz_player_color = chess.WHITE
        self._awaiting_engine_reply = False
        self.retry_ply: int | None = None
        self.quiz_moves: list[tuple[str, str]] = []
        self._position_analyses: dict[str, PositionAnalysis] = {}
        self._move_assessments: dict[int, MoveAssessment] = {}

        self.cancel_event = threading.Event()
        self._worker: _TrainingWorker | None = None
        self._generating = False
        self._shutting_down = False
        self._player_suggestions: tuple[str, ...] | None = None
        self._player_suggestions_generation = 0
        self._player_suggestions_in_flight: int | None = None
        self._player_suggestions_failed_generation: int | None = None
        self._request: AnalysisRequest | None = None
        self._request_callback: Callable[[PositionAnalysis], None] | None = None
        self._request_fen = ""
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(75)
        self._poll_timer.timeout.connect(self._poll_analysis)
        # Optional performance instrumentation (set by MainWindow if enabled)
        self._perf_operation_timer = None

        self._build_ui()
        self._refresh_history()

    def _build_ui(self) -> None:
        root = page_root(self)
        title = QLabel("Personalized Training")
        title.setObjectName("Title")
        root.addWidget(title)

        controls = QHBoxLayout()
        self.mode = WheelSafeComboBox()
        self.mode.addItems(["mistakes", "recurring", "daily", "lichess", "player_mistakes"])
        self.mistake_scope = WheelSafeComboBox()
        self.mistake_scope.addItems(["All mistakes", "My mistakes", "Opponent mistakes"])
        self.mistake_scope.setToolTip("Train on your linked-account mistakes, opponent mistakes, or all recorded mistakes")
        self.count = WheelSafeSpinBox()
        self.count.setRange(1, 20)
        self.quiz_moves_spin = WheelSafeSpinBox()
        self.quiz_moves_spin.setRange(1, 10)
        self.quiz_moves_spin.setValue(5)
        self.quiz_moves_spin.setToolTip("Number of player moves required to solve each quiz (1–10)")
        self.player_color = WheelSafeComboBox()
        self.player_color.addItems(["All", "White", "Black"])
        self.username_edit = QLineEdit()
        self.username_edit.setPlaceholderText("Lichess username (player_mistakes)")
        self.username_edit.setMaximumWidth(220)
        self.username_edit.hide()
        self.player_suggestions_status = QLabel(
            "Player names load when Training opens."
        )
        self.player_suggestions_status.setObjectName("Muted")
        self.player_suggestions_status.setWordWrap(True)
        self.player_suggestions_status.hide()
        self.retry_player_suggestions_button = QPushButton("Retry")
        self.retry_player_suggestions_button.hide()
        self.generate_button = QPushButton("Generate quizzes")
        self.next_button = QPushButton("Next quiz")
        self.next_button.setEnabled(False)
        self.review_button = QPushButton("Show full review")
        self.review_button.setEnabled(False)
        controls.addWidget(QLabel("Mode"))
        controls.addWidget(self.mode)
        controls.addWidget(QLabel("Train on"))
        controls.addWidget(self.mistake_scope)
        controls.addWidget(QLabel("Player"))
        controls.addWidget(self.player_color)
        controls.addWidget(QLabel("Count"))
        controls.addWidget(self.count)
        controls.addWidget(QLabel("Quiz moves"))
        controls.addWidget(self.quiz_moves_spin)
        controls.addWidget(self.username_edit)
        controls.addWidget(self.player_suggestions_status)
        controls.addWidget(self.retry_player_suggestions_button)
        controls.addWidget(self.generate_button)
        controls.addWidget(self.next_button)
        controls.addWidget(self.review_button)
        controls.addStretch(1)
        root.addLayout(controls)

        board_controls = QHBoxLayout()
        self.undo_button = QPushButton("Undo")
        self.redo_button = QPushButton("Redo")
        self.reset_button = QPushButton("Reset position")
        self.try_again_button = QPushButton("← Try Again")
        self.try_again_button.setToolTip(
            "Undo the incorrect move and retry from the same position"
        )
        self.hint_button = QPushButton("Hint")
        self.flip_button = QPushButton("Flip board")
        self.open_analysis_button = QPushButton("Analyze position")
        self.open_review_button = QPushButton("Open in Game Review")
        self.play_vs_computer_btn = QPushButton("Play vs Computer")
        self.play_vs_computer_btn.setCheckable(True)
        self.play_vs_computer_btn.setEnabled(False)
        for button in (
            self.undo_button,
            self.redo_button,
            self.reset_button,
            self.try_again_button,
            self.hint_button,
            self.open_analysis_button,
            self.open_review_button,
            self.play_vs_computer_btn,
        ):
            button.setEnabled(False)
            board_controls.addWidget(button)
        board_controls.addWidget(self.flip_button)
        board_controls.addStretch(1)
        root.addLayout(board_controls)

        # Progress and status share one compact row so the header stays slim and
        # the board keeps its vertical space.
        corpus_progress = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.hide()
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.corpus_status = QLabel("")
        self.corpus_status.setObjectName("Muted")
        corpus_progress.addWidget(self.progress_bar, 1)
        corpus_progress.addWidget(self.cancel_button)
        corpus_progress.addWidget(self.corpus_status, 2)
        root.addLayout(corpus_progress)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # Left: dedicated board column. The board row is the only stretch item,
        # so status text and the task prompt can never clip the board.
        left, left_layout = board_column()
        board_row = QHBoxLayout()
        board_row.setSpacing(6)
        self.evaluation_bar = EvaluationBar()
        self.board = BoardWidget()
        board_row.addWidget(self.evaluation_bar)
        board_row.addWidget(self.board, 1)
        left_layout.addLayout(board_row, 1)

        status_row = QHBoxLayout()
        status_row.setSpacing(12)
        self.eval_label = QLabel("Evaluation: —")
        self.eval_label.setObjectName("Muted")
        self.class_label = QLabel("Classification: —")
        self.class_label.setObjectName("Muted")
        status_row.addWidget(self.eval_label)
        status_row.addWidget(self.class_label, 1)
        left_layout.addLayout(status_row)
        splitter.addWidget(left)

        # Right: independently scrollable sidebar for the task, feedback and history.
        sidebar_scroll, right_layout = scrollable_sidebar()

        right_layout.addWidget(section_label("Current task"))
        self.prompt = QLabel("Generate a quiz from your mistake database or imported Lichess games to begin.")
        self.prompt.setWordWrap(True)
        right_layout.addWidget(self.prompt)

        right_layout.addWidget(section_label("Quiz move history"))
        self.move_history = QListWidget()
        self.move_history.setMinimumHeight(120)
        right_layout.addWidget(self.move_history)

        right_layout.addWidget(section_label("Explanation & feedback"))
        self.explanation = QTextEdit()
        self.explanation.setReadOnly(True)
        self.explanation.setMinimumHeight(140)
        right_layout.addWidget(self.explanation, 1)

        right_layout.addWidget(section_label("Engine variations"))
        self.variations = QListWidget()
        self.variations.setMinimumHeight(110)
        right_layout.addWidget(self.variations)

        right_layout.addWidget(section_label("Recurring weaknesses"))
        self.weakness_label = QLabel("No recurring weaknesses recorded yet")
        self.weakness_label.setWordWrap(True)
        self.weakness_label.setObjectName("Muted")
        right_layout.addWidget(self.weakness_label)

        right_layout.addWidget(section_label("Attempt history"))
        self.stats_label = QLabel("No training attempts yet")
        self.stats_label.setObjectName("Muted")
        self.stats_label.setWordWrap(True)
        right_layout.addWidget(self.stats_label)
        self.history = QTableWidget(0, 6)
        self.history.setHorizontalHeaderLabels(["Quiz", "Attempt", "Result", "Class", "Loss", "Date"])
        self.history.horizontalHeader().setStretchLastSection(True)
        right_layout.addWidget(self.history, 1)

        splitter.addWidget(sidebar_scroll)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([740, 460])
        root.addWidget(splitter, 1)

        self.generate_button.clicked.connect(self._generate)
        self.next_button.clicked.connect(self._next)
        self.review_button.clicked.connect(self._show_full_review)
        self.cancel_button.clicked.connect(self._cancel)
        self.undo_button.clicked.connect(self._undo)
        self.redo_button.clicked.connect(self._redo)
        self.reset_button.clicked.connect(self._reset_quiz_position)
        self.try_again_button.clicked.connect(self._try_again)
        self.hint_button.clicked.connect(self._show_hint)
        self.flip_button.clicked.connect(self._flip_board)
        self.open_analysis_button.clicked.connect(self._open_in_analysis)
        self.open_review_button.clicked.connect(self._open_in_review)
        self.play_vs_computer_btn.toggled.connect(self._on_play_vs_computer_toggled)
        self.board.move_played.connect(self._on_move_played)
        self.move_history.currentRowChanged.connect(self._navigate_move_history)
        self.mode.currentTextChanged.connect(self._mode_changed)
        self.retry_player_suggestions_button.clicked.connect(
            self._retry_player_suggestions
        )

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        self._refresh_player_suggestions()

    def _engine_settings(self) -> EngineSettings:
        return EngineSettings(
            depth=int(self.settings_repo.get("engine.depth", 12)),
            movetime_ms=int(self.settings_repo.get("engine.movetime_ms", 1500)),
            threads=int(self.settings_repo.get("engine.threads", 1)),
            hash_mb=int(self.settings_repo.get("engine.hash_mb", 16)),
            multipv=int(self.settings_repo.get("engine.multipv", 3)),
        )

    def _refresh_player_suggestions(self) -> None:
        if self._shutting_down or self._player_suggestions is not None:
            return
        generation = self._player_suggestions_generation
        if (
            self._player_suggestions_in_flight is not None
            or self._player_suggestions_failed_generation == generation
        ):
            return

        self._player_suggestions_in_flight = generation
        self.retry_player_suggestions_button.setEnabled(False)
        self.retry_player_suggestions_button.hide()
        self.player_suggestions_status.setText("Loading player names...")
        if self.mode.currentText() == "player_mistakes":
            self.player_suggestions_status.show()

        database = self.database
        imports = self.imports

        def load_suggestions() -> list[str]:
            with database.read_connection() as connection:
                return imports.distinct_players(
                    limit=50,
                    connection=connection,
                )

        run_async(
            load_suggestions,
            lambda players: self._player_suggestions_loaded(
                generation, players
            ),
            lambda message: self._player_suggestions_failed(
                generation, message
            ),
            context=self,
        )

    def _apply_player_suggestions(self, players: tuple[str, ...]) -> None:
        if players:
            completer = QCompleter(list(players), self.username_edit)
            completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            self.username_edit.setCompleter(completer)
            self.player_suggestions_status.setText("")
        else:
            self.username_edit.setCompleter(None)
            self.player_suggestions_status.setText("No player names found.")
        self.retry_player_suggestions_button.hide()
        self.retry_player_suggestions_button.setEnabled(True)
        if self.mode.currentText() == "player_mistakes":
            self.player_suggestions_status.show()

    def _player_suggestions_loaded(
        self, generation: int, players: object
    ) -> None:
        if self._player_suggestions_in_flight == generation:
            self._player_suggestions_in_flight = None
        if self._shutting_down:
            return
        if generation != self._player_suggestions_generation:
            if self.isVisible():
                self._refresh_player_suggestions()
            return
        if not isinstance(players, list) or not all(
            isinstance(player, str) for player in players
        ):
            self._player_suggestions_failed(
                generation, "The player lookup returned invalid data."
            )
            return
        self._player_suggestions = tuple(players)
        self._player_suggestions_failed_generation = None
        self._apply_player_suggestions(self._player_suggestions)

    def _player_suggestions_failed(self, generation: int, message: str) -> None:
        if self._player_suggestions_in_flight == generation:
            self._player_suggestions_in_flight = None
        if self._shutting_down:
            return
        if generation != self._player_suggestions_generation:
            if self.isVisible():
                self._refresh_player_suggestions()
            return
        self._player_suggestions_failed_generation = generation
        LOGGER.error("Could not load training player suggestions: %s", message)
        self.player_suggestions_status.setText(
            f"Could not load player names: {message}"
        )
        self.retry_player_suggestions_button.setEnabled(True)
        self.retry_player_suggestions_button.setVisible(
            self.mode.currentText() == "player_mistakes"
        )
        if self.mode.currentText() == "player_mistakes":
            self.player_suggestions_status.show()

    def invalidate_player_suggestions(self) -> None:
        self._player_suggestions_generation += 1
        self._player_suggestions = None
        self._player_suggestions_failed_generation = None
        self.username_edit.setCompleter(None)
        self.player_suggestions_status.setText("Loading player names...")
        if self.isVisible():
            self._refresh_player_suggestions()

    def _retry_player_suggestions(self) -> None:
        self._player_suggestions_failed_generation = None
        self._refresh_player_suggestions()

    def _selected_scope(self) -> str:
        text = self.mistake_scope.currentText()
        if text == "My mistakes":
            return "main"
        if text == "Opponent mistakes":
            return "opponent"
        return "all"

    def _mode_changed(self, text: str) -> None:
        self.username_edit.setVisible(text == "player_mistakes")
        self.player_suggestions_status.setVisible(text == "player_mistakes")
        self.retry_player_suggestions_button.setVisible(
            text == "player_mistakes"
            and self._player_suggestions_failed_generation
            == self._player_suggestions_generation
        )
        self.mistake_scope.setEnabled(text in {"mistakes", "recurring", "daily"})
        if text == "player_mistakes":
            self._refresh_player_suggestions()

    def refresh_quizzes(self, username: str | None = None) -> None:
        self._refresh_history()
        if username:
            self.username_edit.setText(username)

    def _generate(self) -> None:
        # Phase 10K.2: central shutdown gate.
        if self._shutting_down:
            return
        mode = self.mode.currentText()
        if mode == "lichess":
            self._generate_lichess()
            return
        if mode == "player_mistakes":
            self._generate_player_mistakes()
            return
        scope = self._selected_scope()
        self.queue = self.service.generate(mode, self.count.value(), scope=scope)
        if not self.queue:
            pending = self.quizzes.quizzes_for_scope(scope, mode=mode, pending_only=True, limit=self.count.value())
            if pending:
                self.queue = pending
        if not self.queue:
            if scope == "main":
                self.prompt.setText(
                    "No quizzes found for your linked accounts yet. Link your Lichess/Chess.com username in Settings or switch 'Train on' to All mistakes."
                )
            elif scope == "opponent":
                self.prompt.setText(
                    "No opponent mistake quizzes are available yet. Analyze an imported game in Game Review first."
                )
            else:
                self.prompt.setText("No new quizzes are available. Analyze more games or choose another mode.")
            self.board.set_interactive(True)
            return
        self._show_next()

    def _generate_player_mistakes(self) -> None:
        username = self.username_edit.text().strip()
        if not username:
            QMessageBox.warning(self, "Username required", "Enter a Lichess username first.")
            return
        color_text = self.player_color.currentText()
        color = None if color_text == "All" else color_text.lower()
        count = self.count.value()
        try:
            self.queue = self.service.generate_player_mistakes(username, count=count, color=color)
        except Exception as exc:
            QMessageBox.warning(self, "Failed to generate quizzes", str(exc))
            return
        if self.queue:
            self._show_next()
            return

        # If there are unanalyzed imported games for this user, run Fairy-Stockfish analysis now.
        unanalyzed = self.imports.games_for_player(username, color=color, unanalyzed_only=True, limit=10)
        if unanalyzed and self.engine_path is not None:
            self._analyze_player_games_async(username, color=color, count=count)
            return
        if unanalyzed and self.engine_path is None:
            self.prompt.setText(
                f"Found {len(unanalyzed)} imported game(s) for {username}, but Fairy-Stockfish is unavailable."
            )
            return

        self.prompt.setText(
            f"No mistakes found for {username}. Import their Lichess games first or adjust the color filter."
        )
        self.board.set_interactive(True)

    def _analyze_player_games_async(self, username: str, *, color: str | None, count: int) -> None:
        # Phase 10K.2: central shutdown gate.
        if self._shutting_down:
            return
        if self._generating or self.engine_path is None:
            return
        settings = self._engine_settings()
        self.cancel_event = threading.Event()
        self._generating = True
        self.generate_button.setEnabled(False)
        self.mode.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        self.corpus_status.setText(f"Analyzing {username}'s imported Atomic games with Fairy-Stockfish…")

        def run(progress: Callable[[PlayerAnalysisProgress], None]) -> PlayerQuizResult:
            with UCIEngine(self.engine_path) as engine:
                return self.service.analyze_imported_player_games(
                    username,
                    engine,
                    settings=settings,
                    count=count,
                    max_games=10,
                    color=color,
                    cancel_event=self.cancel_event,
                    on_progress=progress,
                )

        worker = _TrainingWorker(run)
        worker.signals.progress.connect(self._player_analysis_progress)
        worker.signals.result.connect(self._player_analysis_done)
        worker.signals.error.connect(self._corpus_failed)
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    @Slot(object)
    def _player_analysis_progress(self, progress: PlayerAnalysisProgress) -> None:
        if progress.games_total > 0:
            self.progress_bar.setRange(0, progress.games_total)
            self.progress_bar.setValue(progress.games_analyzed)
        self.corpus_status.setText(
            f"Analyzed {progress.games_analyzed}/{progress.games_total} imported games • "
            f"{progress.positions_analyzed} positions • {progress.mistakes_found} mistakes found"
        )

    @Slot(object)
    def _player_analysis_done(self, result: PlayerQuizResult) -> None:
        self._worker = None
        self._generating = False
        self.generate_button.setEnabled(True)
        self.mode.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self.progress_bar.hide()
        self.queue = result.quizzes
        status = "Cancelled" if result.cancelled else "Complete"
        self.corpus_status.setText(
            f"{status} • analyzed {result.games_analyzed} games • "
            f"found {result.mistakes_found} mistakes • {len(result.quizzes)} quizzes ready"
        )
        # Phase 10K.2: suppress follow-up work when shutdown has started.
        if self._shutting_down:
            return
        if self.queue:
            self._show_next()
        else:
            self.prompt.setText("No new player mistake quizzes found.")
            self.board.set_interactive(True)

    def _generate_lichess(self) -> None:
        # Phase 10K.2: central shutdown gate.
        if self._shutting_down:
            return
        if self._generating:
            return
        if self.engine_path is None:
            QMessageBox.warning(self, "Engine unavailable", "Fairy-Stockfish is required for Lichess training.")
            return
        settings = self._engine_settings()
        count = self.count.value()
        self.cancel_event = threading.Event()
        self._generating = True
        self.generate_button.setEnabled(False)
        self.mode.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.progress_bar.setRange(0, count)
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        self.corpus_status.setText("Sampling imported Atomic positions…")

        def run(progress: Callable[[CorpusQuizProgress], None]) -> CorpusQuizResult:
            with UCIEngine(self.engine_path) as engine:
                return self.service.generate_lichess(
                    engine,
                    count=count,
                    settings=settings,
                    cancel_event=self.cancel_event,
                    on_progress=progress,
                )

        worker = _TrainingWorker(run)
        worker.signals.progress.connect(self._corpus_progress)
        worker.signals.result.connect(self._corpus_done)
        worker.signals.error.connect(self._corpus_failed)
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    @Slot(object)
    def _corpus_progress(self, progress: CorpusQuizProgress) -> None:
        self.progress_bar.setRange(0, progress.sampled)
        self.progress_bar.setValue(progress.analyzed)
        self.corpus_status.setText(
            f"Analyzed {progress.analyzed}/{progress.sampled} sampled positions • "
            f"created {progress.created} quizzes"
        )

    @Slot(object)
    def _corpus_done(self, result: CorpusQuizResult) -> None:
        self._worker = None
        self._generating = False
        self.generate_button.setEnabled(True)
        self.mode.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self.progress_bar.hide()
        self.queue = result.quizzes
        status = "Cancelled" if result.cancelled else "Complete"
        self.corpus_status.setText(f"{status} • created {len(result.quizzes)} Lichess quizzes")
        # Phase 10K.2: suppress follow-up work when shutdown has started.
        if self._shutting_down:
            return
        if self.queue:
            self._show_next()
        else:
            self.prompt.setText(
                "No new Lichess quizzes are available. Import more Atomic games or increase the sample count."
            )
            self.board.set_interactive(True)

    @Slot(str)
    def _corpus_failed(self, message: str) -> None:
        self._worker = None
        self._generating = False
        self.generate_button.setEnabled(True)
        self.mode.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self.progress_bar.hide()
        self.corpus_status.setText(f"Failed • {message}")
        # Phase 10K.2: suppress dialogs when shutdown has started.
        if self._shutting_down:
            return
        QMessageBox.warning(self, "Training generation failed", message)

    def is_generating(self) -> bool:
        return self._generating or (
            self.engine_service is not None
            and self.engine_service.shutdown_pending()
        )

    def cancel(self) -> None:
        self._cancel()

    def notify_shutdown(self) -> None:
        """Phase 10K.2: set the shutdown gate so no new workers can be launched."""
        self._shutting_down = True
        self.cancel_event.set()
        self._stop_engine_analysis()
        if self.engine_service is not None:
            self.engine_service.close()

    def _cancel(self) -> None:
        self.cancel_event.set()
        self.cancel_button.setEnabled(False)
        self.corpus_status.setText("Cancelling engine analysis…")

    @staticmethod
    def _parse_quiz_engine_data(quiz: QuizRecord) -> PositionAnalysis | None:
        if not quiz.engine_data:
            return None
        try:
            payload = json.loads(quiz.engine_data)
            board = board_from_fen(quiz.position_fen)
            variations: list[EngineVariation] = []
            for item in payload.get("variations", []):
                cp = int(item.get("score_white_cp", 0))
                pv = tuple(str(m) for m in item.get("pv", []))
                if pv:
                    variations.append(
                        EngineVariation(
                            multipv=int(item.get("multipv", len(variations) + 1)),
                            score_white=chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE),
                            pv=pv,
                        )
                    )
            if not variations:
                return None
            return PositionAnalysis(
                fen=quiz.position_fen,
                depth=int(payload.get("depth", 12)),
                nodes=int(payload.get("nodes", 0)),
                variations=tuple(variations),
            )
        except Exception:
            return None

    def _show_next(self) -> None:
        self._stop_engine_analysis()
        if not self.queue:
            self.current_quiz = None
            self.session = None
            self.prompt.setText("Queue complete. Generate more quizzes when ready.")
            self.next_button.setEnabled(False)
            self.review_button.setEnabled(False)
            for button in (
                self.undo_button,
                self.redo_button,
                self.reset_button,
                self.try_again_button,
                self.hint_button,
                self.open_analysis_button,
                self.open_review_button,
                self.play_vs_computer_btn,
            ):
                button.setEnabled(False)
            self.board.set_interactive(False)
            self.evaluation_bar.set_score(None)
            self.eval_label.setText("Evaluation: —")
            self.class_label.setText("Classification: —")
            self.variations.clear()
            self.move_history.clear()
            return

        quiz = self.queue.pop(0)
        self.load_quiz(quiz)

    def load_quiz(self, quiz: QuizRecord) -> None:
        """Load a quiz into the interactive board and reset quiz-local state."""
        self._stop_engine_analysis()
        self.current_quiz = quiz
        self.session = GameSession(board_from_fen(quiz.position_fen))
        self.answered = False
        self.attempt_recorded = False
        self.active_attempt_id = None
        self.used_hint = False
        self.hint_level = 0
        self.review_mode = False
        self.target_player_moves = self.quiz_moves_spin.value()
        self.player_moves_done = 0
        self.quiz_completed = False
        self.quiz_failed = False
        self._awaiting_engine_reply = False
        self.retry_ply = None
        self.quiz_moves = []
        self._position_analyses = {}
        self._move_assessments = {}

        seeded = self._parse_quiz_engine_data(quiz)
        if seeded is not None:
            self._position_analyses[quiz.position_fen] = seeded

        board = self.session.board
        self.quiz_player_color = board.turn
        if quiz.player_color == "white":
            self.board.set_orientation(chess.WHITE)
        elif quiz.player_color == "black":
            self.board.set_orientation(chess.BLACK)
        else:
            self.board.set_orientation(board.turn)

        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_threat_arrows(None)
        self.board.set_best_move_arrow(None)
        self.board.set_hint_square(None)
        self.board.set_last_move(None)
        self.board.set_review_info()
        self.hint_button.setText("Hint")
        self.hint_button.setEnabled(True)
        self.open_analysis_button.setEnabled(True)
        self.open_review_button.setEnabled(self._resolve_quiz_review_target(quiz) is not None)
        self.reset_button.setText("Reset position")
        self.reset_button.setEnabled(True)
        self.try_again_button.setEnabled(False)
        self.play_vs_computer_btn.blockSignals(True)
        self.play_vs_computer_btn.setChecked(False)
        self.play_vs_computer_btn.setEnabled(False)
        self.play_vs_computer_btn.blockSignals(False)
        self.review_button.setEnabled(True)
        self.next_button.setEnabled(bool(self.queue))
        self.eval_label.setText("Evaluation: —")
        self.class_label.setText("Classification: —")
        self.variations.clear()
        self.explanation.clear()

        self._sync_board_and_history()

        if seeded is not None:
            score = score_to_white(seeded.best_variation.score_white)
            self.evaluation_bar.set_score(score)
            self.eval_label.setText(f"Evaluation: {score / 100:+.2f} (White)")
        else:
            self.evaluation_bar.set_score(None)
            self._analyze_current_position()

        player_info = ""
        if quiz.source_white or quiz.source_black:
            player_info = f" ({quiz.source_white or '?'} vs {quiz.source_black or '?'})"
        played_label = quiz.san or quiz.played_move
        side = "White" if board.turn == chess.WHITE else "Black"
        self.prompt.setText(
            f"{quiz.difficulty.title()} • {side} to move{player_info}. "
            f"In the game, {played_label} was played — find a stronger Atomic move!"
        )

    def _sync_board_and_history(self) -> None:
        if self.session is None:
            return
        board = self.session.board
        self.board.set_board(board)
        if self.session.ply > 0:
            record = self.session.records[self.session.ply - 1]
            move = chess.Move.from_uci(record.move_uci)
            self.board.set_last_move((move.from_square, move.to_square))
        else:
            self.board.set_last_move(None)
        self.board.set_interactive(not board.is_game_over())
        self.undo_button.setEnabled(self.session.can_undo)
        self.redo_button.setEnabled(self.session.can_redo)
        self.reset_button.setEnabled(self.session.ply > 0 or self.hint_level > 0)

        self.move_history.blockSignals(True)
        self.move_history.clear()
        start_item = QListWidgetItem("0. Start position")
        start_item.setData(Qt.ItemDataRole.UserRole, 0)
        self.move_history.addItem(start_item)
        for record in self.session.records:
            move_number = (record.ply + 1) // 2
            prefix = f"{move_number}." if record.mover == chess.WHITE else f"{move_number}..."
            assessment = self._move_assessments.get(record.ply)
            badge = f" [{assessment.classification}]" if assessment is not None else ""
            item = QListWidgetItem(f"{prefix} {record.san}{badge}")
            item.setData(Qt.ItemDataRole.UserRole, record.ply)
            if assessment is not None:
                color = CLASSIFICATION_COLORS.get(assessment.classification)
                if color:
                    item.setForeground(QColor(color))
            self.move_history.addItem(item)
        self.move_history.setCurrentRow(self.session.ply)
        self.move_history.blockSignals(False)

    def _next(self) -> None:
        self._show_next()

    def _on_move_played(self, uci: str) -> None:
        """Handle a move played interactively via drag-and-drop or click-to-move."""
        if self.current_quiz is None or self.session is None or self._awaiting_engine_reply:
            return
        before_fen = self.session.fen()
        try:
            record = self.session.play(uci)
        except AtomicRulesError as exc:
            self.prompt.setText(str(exc))
            self._sync_board_and_history()
            return

        # Drop stale assessments beyond the new branch point
        for ply in [k for k in self._move_assessments if k >= record.ply]:
            del self._move_assessments[ply]
        self.quiz_moves = [(rec.move_uci, "") for rec in self.session.records]

        self.hint_level = 0
        self.hint_button.setText("Hint")
        self.board.set_hint_square(None)
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_best_move_arrow(None)
        self.board.set_threat_arrows(None)
        self.board.set_review_info()
        self._sync_board_and_history()
        if record.explosion_squares:
            self.board.show_explosion(record.explosion_squares)

        # Offline mode (no Fairy-Stockfish engine available)
        if self.engine_service is None:
            if not self.quiz_completed and not self.quiz_failed and record.ply == 1 and not self.attempt_recorded:
                try:
                    answer = self.service.answer(
                        self.current_quiz.id,
                        record.move_uci,
                        used_hint=self.used_hint,
                    )
                except ValueError as exc:
                    self.prompt.setText(str(exc))
                    return
                self.attempt_recorded = True
                self.active_attempt_id = answer.attempt_id
                self.answered = True
                if answer.correct:
                    self.quiz_completed = True
                    self.service.mark_quiz_completed(self.current_quiz.id)
                    stats = self.service.statistics()
                    self.prompt.setText(
                        f"Congratulations! {record.san} is the best move (score {answer.score})! "
                        f"Streak: {stats.current_streak}."
                    )
                    self.explanation.setPlainText(
                        "Correct — quiz solved. Use 'Next quiz' or enable 'Play vs Computer'."
                    )
                else:
                    self.quiz_failed = True
                    self._arm_try_again(0)
                    self.prompt.setText(
                        f"Incorrect ({record.san}). Click '← Try Again' to retry or 'Hint' for the best move."
                    )
                    self.explanation.setPlainText(
                        "Incorrect. Use '← Try Again' to retry, or 'Hint' to reveal the engine's suggested move."
                    )
                self._refresh_history()
                self.quiz_attempt_recorded.emit()
            else:
                self.prompt.setText(f"Played {record.san}.")
            return

        # Post-quiz Play vs Computer or free exploration mode
        if self.quiz_completed or self.quiz_failed:
            self.prompt.setText(f"Played {record.san} • analyzing…")
            should_reply = (
                self.play_vs_computer_btn.isChecked()
                and not self.session.board.is_game_over()
                and self.session.board.turn != self.quiz_player_color
            )
            self._review_move_async(
                before_fen,
                record.after_fen,
                record.move_uci,
                record.mover,
                record.ply,
                update_attempt=False,
                auto_reply=should_reply,
                quiz_turn=False,
            )
            return

        # Active multi-move quiz with Fairy-Stockfish
        self.prompt.setText(f"Played {record.san} — checking with Fairy-Stockfish…")
        self._review_move_async(
            before_fen,
            record.after_fen,
            record.move_uci,
            record.mover,
            record.ply,
            update_attempt=(record.ply == 1),
            auto_reply=True,
            quiz_turn=(record.mover == self.quiz_player_color),
        )

    def _review_move_async(
        self,
        before_fen: str,
        after_fen: str,
        move_uci: str,
        mover: chess.Color,
        ply: int,
        update_attempt: bool,
        *,
        auto_reply: bool = False,
        quiz_turn: bool = False,
    ) -> None:
        if self.engine_service is None:
            return

        before = self._position_analyses.get(before_fen) or self.engine_service.get_cached(
            before_fen, self._engine_settings()
        )
        if before is None:
            self._submit_engine_request(
                before_fen,
                lambda b: (
                    self._cache_analysis(b),
                    self._submit_engine_request(
                        after_fen,
                        lambda a: self._complete_move_review(
                            b, a, move_uci, mover, ply, update_attempt,
                            auto_reply=auto_reply, quiz_turn=quiz_turn,
                        ),
                    ),
                ),
            )
        else:
            self._submit_engine_request(
                after_fen,
                lambda a: self._complete_move_review(
                    before, a, move_uci, mover, ply, update_attempt,
                    auto_reply=auto_reply, quiz_turn=quiz_turn,
                ),
            )

    def _analyze_current_position(self) -> None:
        if self.session is None or self.engine_service is None:
            return
        fen = self.session.fen()
        cached = self._position_analyses.get(fen)
        if cached is not None:
            self._display_position_analysis(cached)
            return
        self._submit_engine_request(fen, self._display_position_analysis)

    def _cache_analysis(self, analysis: PositionAnalysis) -> None:
        self._position_analyses[analysis.fen] = analysis

    def _display_position_analysis(self, analysis: PositionAnalysis) -> None:
        self._position_analyses[analysis.fen] = analysis
        if self.session is None or self.session.fen() != analysis.fen:
            return
        self.variations.clear()
        if analysis.variations:
            best = analysis.best_variation
            score = score_to_white(best.score_white)
            self.evaluation_bar.set_score(score)
            self.eval_label.setText(
                f"Evaluation: {score / 100:+.2f} (White) • Depth {analysis.depth}"
            )
            for line in analysis.variations:
                line_score = score_to_white(line.score_white)
                self.variations.addItem(
                    QListWidgetItem(f"#{line.multipv}  {line_score / 100:+.2f}  {' '.join(line.pv)}")
                )
        else:
            terminal = terminal_pov_score(self.session.board)
            if terminal is not None:
                score = score_to_white(terminal)
                self.evaluation_bar.set_score(score)
                self.eval_label.setText(f"Game over: {self.session.board.result()}")

    def _complete_move_review(
        self,
        before: PositionAnalysis,
        after: PositionAnalysis,
        move_uci: str,
        mover: chess.Color,
        ply: int,
        update_attempt: bool,
        *,
        auto_reply: bool = False,
        quiz_turn: bool = False,
    ) -> None:
        self._position_analyses[before.fen] = before
        self._position_analyses[after.fen] = after
        assessment = assess_move(before, after, move_uci, mover)
        self._move_assessments[ply] = assessment

        if self.session is None or self.session.fen() != after.fen:
            return

        self._sync_board_and_history()
        self._display_position_analysis(after)

        if quiz_turn and self.current_quiz is not None and not self.quiz_completed and not self.quiz_failed:
            # The engine could not reliably evaluate this move: it is not graded at
            # all, so the quiz stays active and the learner is never told they failed.
            if assessment.classification == "analysis_incomplete":
                self.prompt.setText(
                    "Fairy-Stockfish could not fully evaluate this move, so it is not graded. "
                    "Try again or play another move."
                )
                return
            is_best_at_start = ply == 1 and move_uci == self.current_quiz.best_move
            replayed_mistake = ply == 1 and move_uci == self.current_quiz.played_move
            # Grade purely by the move's real quality (best/good are both correct);
            # a Good alternative is never failed just for not matching the top move.
            move_ok = is_best_at_start or (
                not replayed_mistake and assessment.classification in {"best", "good"}
            )
            if move_ok:
                self.player_moves_done += 1
                self._apply_assessment_to_ui(assessment, update_prompt=False)
                if self.player_moves_done >= self.target_player_moves or self.session.board.is_game_over():
                    self._finish_quiz_success(assessment)
                elif auto_reply and after.variations:
                    reply_uci = after.best_move
                    expected_fen = after.fen
                    self._awaiting_engine_reply = True
                    self.board.set_interactive(False)
                    label = "Best move" if assessment.classification == "best" else "Good move"
                    self.prompt.setText(
                        f"{label} ({self.player_moves_done}/{self.target_player_moves})! Engine is replying…"
                    )
                    QTimer.singleShot(
                        120,
                        lambda f=expected_fen, r=reply_uci: self._apply_engine_reply(f, r, during_quiz=True),
                    )
                else:
                    self._finish_quiz_success(assessment)
                return

            # Player failed this move in the quiz
            self._finish_quiz_failure(assessment)
            return

        if update_attempt and not self.attempt_recorded and self.current_quiz is not None:
            res = self.service.answer(
                self.current_quiz.id,
                move_uci,
                eval_loss=assessment.eval_loss,
                classification=assessment.classification,
                used_hint=self.used_hint,
            )
            self.attempt_recorded = True
            self.active_attempt_id = res.attempt_id
            self._refresh_history()
            self.quiz_attempt_recorded.emit()
        elif update_attempt and self.active_attempt_id is not None:
            self.quizzes.update_attempt_review(
                self.active_attempt_id,
                assessment.eval_loss,
                assessment.classification,
            )
            self._refresh_history()

        self._apply_assessment_to_ui(assessment)
        if auto_reply and after.variations and not self.session.board.is_game_over():
            reply_uci = after.best_move
            expected_fen = after.fen
            self._awaiting_engine_reply = True
            QTimer.singleShot(
                120,
                lambda f=expected_fen, r=reply_uci: self._apply_engine_reply(f, r, during_quiz=False),
            )

    def _finish_quiz_success(self, assessment: MoveAssessment) -> None:
        self.quiz_completed = True
        self.answered = True
        if self.current_quiz is not None and not self.attempt_recorded:
            first_uci = self.session.records[0].move_uci if self.session and self.session.records else assessment.played_move
            # Record the move's real quality (best or good); a good alternative must
            # not be stored as if it were the engine's top move.
            first_assessment = self._move_assessments.get(1)
            first_classification = (
                first_assessment.classification if first_assessment is not None else assessment.classification
            )
            if first_classification not in {"best", "good"}:
                first_classification = "good"
            res = self.service.answer(
                self.current_quiz.id,
                first_uci,
                eval_loss=first_assessment.eval_loss if first_assessment is not None else 0,
                classification=first_classification,
                used_hint=self.used_hint,
            )
            self.attempt_recorded = True
            self.active_attempt_id = res.attempt_id
            self._refresh_history()
            self.quiz_attempt_recorded.emit()
        # Persist completion against the puzzle's stable identity so it never
        # reappears, even after restarting the application.
        if self.current_quiz is not None:
            self.service.mark_quiz_completed(self.current_quiz.id)
        stats = self.service.statistics()
        # Feature 5: never auto-reveal the engine's move once the quiz is solved. The
        # blue best-move arrow set for a Good alternative is deliberately kept: it is
        # positive feedback for a correct-but-not-top move, not a hint for an unsolved
        # puzzle (a plain Best move never sets it in the first place).
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_threat_arrows(None)
        self.play_vs_computer_btn.setEnabled(self.engine_service is not None)
        good_alternative = (
            assessment.classification == "good"
            and bool(assessment.best_move)
            and assessment.played_move != assessment.best_move
        )
        headline = "Good move!" if good_alternative else "Congratulations!"
        self.prompt.setText(
            f"{headline} Quiz solved in {self.player_moves_done} move(s)! "
            f"Current streak: {stats.current_streak} (Best: {stats.best_streak}). "
            f"Enable 'Play vs Computer' or click 'Next quiz'."
        )

    def _finish_quiz_failure(self, assessment: MoveAssessment) -> None:
        self.quiz_failed = True
        self.answered = True
        if self.current_quiz is not None and not self.attempt_recorded:
            first_uci = self.session.records[0].move_uci if self.session and self.session.records else assessment.played_move
            res = self.service.answer(
                self.current_quiz.id,
                first_uci,
                eval_loss=assessment.eval_loss,
                classification=assessment.classification,
                used_hint=self.used_hint,
            )
            self.attempt_recorded = True
            self.active_attempt_id = res.attempt_id
            self._refresh_history()
            self.quiz_attempt_recorded.emit()
        self._apply_assessment_to_ui(assessment, update_prompt=False, show_threat=True)
        self._arm_try_again(max(0, self.session.ply - 1) if self.session is not None else 0)
        self.play_vs_computer_btn.setEnabled(self.engine_service is not None)
        self.prompt.setText(
            f"Incorrect ({assessment.played_move}, {assessment.classification}, loss {assessment.eval_loss} cp). "
            f"Click '← Try Again' to retry or 'Hint' for the best move."
        )

    def _apply_engine_reply(self, expected_fen: str, reply_uci: str, *, during_quiz: bool) -> None:
        self._awaiting_engine_reply = False
        if self.session is None or self.session.fen() != expected_fen:
            return
        try:
            record = self.session.play(reply_uci)
        except AtomicRulesError:
            self._sync_board_and_history()
            return
        self.quiz_moves = [(rec.move_uci, "") for rec in self.session.records]
        self._sync_board_and_history()
        # The opponent's reply replaces any prior threat / best-move arrow on the
        # board, so no arrow is ever left pointing at a stale position.
        self.board.set_threat_arrows(None)
        self.board.set_best_move_arrow(None)
        if record.explosion_squares:
            self.board.show_explosion(record.explosion_squares)
        if during_quiz:
            if self.session.board.is_game_over():
                if self.current_quiz is not None and not self.attempt_recorded:
                    first_uci = self.session.records[0].move_uci
                    first_assessment = self._move_assessments.get(1)
                    first_classification = (
                        first_assessment.classification if first_assessment is not None else "best"
                    )
                    if first_classification not in {"best", "good"}:
                        first_classification = "good"
                    res = self.service.answer(
                        self.current_quiz.id,
                        first_uci,
                        eval_loss=first_assessment.eval_loss if first_assessment is not None else 0,
                        classification=first_classification,
                        used_hint=self.used_hint,
                    )
                    self.attempt_recorded = True
                    self.active_attempt_id = res.attempt_id
                    self._refresh_history()
                    self.quiz_attempt_recorded.emit()
                if self.current_quiz is not None:
                    self.service.mark_quiz_completed(self.current_quiz.id)
                self.quiz_completed = True
                self.answered = True
                stats = self.service.statistics()
                self.play_vs_computer_btn.setEnabled(self.engine_service is not None)
                self.prompt.setText(
                    f"Congratulations! Game ended after {self.player_moves_done} move(s)! "
                    f"Streak: {stats.current_streak}."
                )
            else:
                self.prompt.setText(
                    f"Engine played {record.san}. Your turn ({self.player_moves_done + 1}/{self.target_player_moves})!"
                )
                self._analyze_current_position()
        else:
            if self.session.board.is_game_over():
                self.prompt.setText(f"Game over: {self.session.board.result()}")
            else:
                self.prompt.setText(f"Computer played {record.san}. Your move!")
                self._analyze_current_position()

    def _on_play_vs_computer_toggled(self, checked: bool) -> None:
        if not checked or self.session is None or self.engine_service is None:
            return
        if self.session.board.is_game_over():
            return
        if self.session.board.turn != self.quiz_player_color:
            fen = self.session.fen()
            cached = self._position_analyses.get(fen)
            if cached is not None and cached.variations:
                self._awaiting_engine_reply = True
                QTimer.singleShot(
                    100,
                    lambda f=fen, r=cached.best_move: self._apply_engine_reply(f, r, during_quiz=False),
                )
            else:
                self._submit_engine_request(
                    fen,
                    lambda res, f=fen: (
                        self._cache_analysis(res),
                        self._apply_engine_reply(f, res.best_move, during_quiz=False) if res.variations else None,
                    ),
                )

    def _opponent_threat_arrows(self, assessment: MoveAssessment) -> list[ArrowSpec] | None:
        """Red arrow for the opponent's genuine reply to an incorrect move.

        Reuses the analysis already computed for the played move (``assessment``)
        instead of issuing a new engine search. The learner's own move and the
        puzzle solution are always excluded so the arrow can never give away the
        answer, and the position is left arrow-free when no real threat exists.
        """
        if self.current_quiz is None:
            return None
        excluded = {assessment.played_move, self.current_quiz.best_move}
        threat = detect_opponent_threat(assessment.after, excluded=excluded)
        if threat is None:
            return None
        return [ArrowSpec(uci=threat.uci, color="#d9534f", alpha=225, width=6.0)]

    def _apply_assessment_to_ui(
        self, assessment: MoveAssessment, *, update_prompt: bool = True, show_threat: bool = False
    ) -> None:
        if assessment.after.variations:
            score = score_to_white(assessment.after.best_variation.score_white)
        else:
            terminal = terminal_pov_score(board_from_fen(assessment.after.fen))
            score = score_to_white(terminal) if terminal is not None else 0

        self.evaluation_bar.set_score(score)
        self.class_label.setText(f"{assessment.classification.title()} • loss {assessment.eval_loss} cp")
        self.board.set_review_info(
            evaluation_cp=score,
            classification=assessment.classification,
            eval_loss=assessment.eval_loss,
        )
        # A Good move that is not the engine's top choice is still correct: show it
        # positively and mark the engine's preferred move with a distinct BLUE arrow
        # (never the red threat arrow, and never auto-playing it). Incorrect moves may
        # show the opponent's genuine reply as a red threat arrow instead.
        is_good_alternative = (
            assessment.classification == "good"
            and bool(assessment.best_move)
            and assessment.played_move != assessment.best_move
        )
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_best_move_arrow(assessment.best_move if is_good_alternative else None)
        self.board.set_threat_arrows(self._opponent_threat_arrows(assessment) if show_threat else None)
        if update_prompt:
            if assessment.classification == "best":
                self.prompt.setText(
                    f"Best move! {assessment.played_move} keeps evaluation {score / 100:+.2f}. "
                    f"Continue playing or click Next quiz."
                )
            elif is_good_alternative:
                self.prompt.setText(
                    f"Good move! {assessment.played_move} is a strong alternative "
                    f"(loss {assessment.eval_loss} cp). The blue arrow shows the engine's "
                    f"top choice — keep playing or continue the sequence."
                )
            else:
                self.prompt.setText(
                    f"Played {assessment.played_move} ({assessment.classification}, loss {assessment.eval_loss} cp). "
                    f"Click '← Try Again' to retry or 'Hint' for the best move."
                )
        if assessment.classification == "best":
            self.explanation.setPlainText(
                f"Best move ({assessment.played_move}). Evaluation loss {assessment.eval_loss} cp."
            )
        elif is_good_alternative:
            self.explanation.setPlainText(
                f"Good alternative ({assessment.played_move}). Evaluation loss {assessment.eval_loss} cp. "
                f"The blue arrow marks the engine's best move ({assessment.best_move})."
            )
        else:
            self.explanation.setPlainText(
                f"{assessment.classification.title()} move ({assessment.played_move}). "
                f"Evaluation loss {assessment.eval_loss} cp. "
                "Use 'Hint' to reveal the engine's suggested move."
            )

    def _submit_engine_request(
        self,
        fen: str,
        callback: Callable[[PositionAnalysis], None],
    ) -> None:
        if self.engine_service is None:
            return
        self._stop_engine_analysis()
        self._request_fen = fen
        self._request_callback = callback
        self._request = self.engine_service.submit(fen, self._engine_settings())
        self.eval_label.setText("Evaluation: analyzing…")
        self._poll_timer.start()

    def _poll_analysis(self) -> None:
        timer = self._perf_operation_timer
        with timer.measure("training._poll_analysis") if timer is not None else nullcontext():
            if self._request is None:
                self._poll_timer.stop()
                return
            if not self._request.future.done():
                partial = self._request.get_partial()
                if partial is not None and self.session is not None and partial.fen == self.session.fen():
                    if partial.variations:
                        score = score_to_white(partial.best_variation.score_white)
                        self.evaluation_bar.set_score(score)
                        self.eval_label.setText(f"Evaluation: {score / 100:+.2f} • Depth {partial.depth}…")
                return
            request = self._request
            callback = self._request_callback
            self._request = None
            self._request_callback = None
            self._poll_timer.stop()
            try:
                result = request.future.result()
            except (AnalysisCancelled, EngineError):
                return
            except Exception as exc:
                self.eval_label.setText(f"Engine error: {exc}")
                return
            if callback is not None:
                callback(result)

    def _stop_engine_analysis(self) -> None:
        if self._request is not None and self.engine_service is not None:
            self.engine_service.cancel_all()
        self._request = None
        self._request_callback = None
        self._poll_timer.stop()

    def _undo(self) -> None:
        if self.session is None or not self.session.can_undo:
            return
        self._stop_engine_analysis()
        self.session.undo()
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_hint_square(None)
        self.board.set_best_move_arrow(None)
        self.board.set_threat_arrows(None)
        self.board.set_review_info()
        self._sync_board_and_history()
        self._restore_ply_feedback()

    def _redo(self) -> None:
        if self.session is None or not self.session.can_redo:
            return
        self._stop_engine_analysis()
        self.session.redo()
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_hint_square(None)
        self.board.set_best_move_arrow(None)
        self.board.set_threat_arrows(None)
        self.board.set_review_info()
        self._sync_board_and_history()
        self._restore_ply_feedback()

    def _arm_try_again(self, ply: int) -> None:
        """Remember the decision point of an incorrect attempt and offer a retry."""
        self.retry_ply = max(0, ply)
        self.try_again_button.setEnabled(True)

    def _try_again(self) -> None:
        """Undo the latest incorrect attempt and reopen the quiz at that decision point.

        Feature 6: only the incorrect move is rolled back. Any previously solved
        steps of a multi-move puzzle are preserved, no quiz data is deleted and no
        solution arrow is revealed — the engine's move is only shown on request.
        """
        if self.session is None or self.current_quiz is None or self.retry_ply is None:
            return
        target = max(0, min(self.retry_ply, self.session.move_count))
        self._stop_engine_analysis()
        self._awaiting_engine_reply = False
        if target != self.session.ply:
            self.session.go_to_ply(target)
        # Drop assessments for the discarded attempt so the move list and board no
        # longer display the incorrect move's classification.
        for ply in [k for k in self._move_assessments if k > target]:
            del self._move_assessments[ply]
        self.quiz_failed = False
        self.quiz_completed = False
        self.answered = False
        self.attempt_recorded = False
        self.active_attempt_id = None
        self.retry_ply = None
        self.try_again_button.setEnabled(False)
        self.hint_level = 0
        self.hint_button.setText("Hint")
        self.play_vs_computer_btn.blockSignals(True)
        self.play_vs_computer_btn.setChecked(False)
        self.play_vs_computer_btn.setEnabled(False)
        self.play_vs_computer_btn.blockSignals(False)
        self.board.set_interactive(True)
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_hint_square(None)
        self.board.set_best_move_arrow(None)
        self.board.set_threat_arrows(None)
        self.board.set_review_info()
        self.class_label.setText("Classification: —")
        self.explanation.clear()
        self.variations.clear()
        self._sync_board_and_history()
        self._analyze_current_position()
        self.prompt.setText(
            f"Try again — find a stronger move "
            f"({self.player_moves_done}/{self.target_player_moves} solved)."
        )

    def _reset_quiz_position(self) -> None:
        if self.session is None or self.current_quiz is None:
            return
        self._stop_engine_analysis()
        self._awaiting_engine_reply = False
        self.session.go_to_ply(0)
        self.player_moves_done = 0
        self.quiz_completed = False
        self.quiz_failed = False
        self.retry_ply = None
        self.try_again_button.setEnabled(False)
        self.target_player_moves = self.quiz_moves_spin.value()
        self.hint_level = 0
        self.hint_button.setText("Hint")
        self.reset_button.setText("Reset position")
        self.play_vs_computer_btn.blockSignals(True)
        self.play_vs_computer_btn.setChecked(False)
        self.play_vs_computer_btn.setEnabled(False)
        self.play_vs_computer_btn.blockSignals(False)
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_hint_square(None)
        self.board.set_best_move_arrow(None)
        self.board.set_threat_arrows(None)
        self.board.set_review_info()
        self.class_label.setText("Classification: —")
        self._sync_board_and_history()
        self._restore_ply_feedback()
        self.prompt.setText(
            f"Back at the quiz start position. Find the best Atomic sequence ({self.target_player_moves} move(s))!"
        )

    def _navigate_move_history(self, row: int) -> None:
        if self.session is None or row < 0 or row > self.session.move_count:
            return
        if row == self.session.ply:
            return
        self._stop_engine_analysis()
        self.session.go_to_ply(row)
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_hint_square(None)
        self.board.set_best_move_arrow(None)
        self.board.set_threat_arrows(None)
        self.board.set_review_info()
        self._sync_board_and_history()
        self._restore_ply_feedback()

    def _restore_ply_feedback(self) -> None:
        if self.session is None:
            return
        assessment = self._move_assessments.get(self.session.ply)
        if assessment is not None:
            self._apply_assessment_to_ui(assessment)
            self._display_position_analysis(assessment.after)
            return
        self.class_label.setText("Classification: —")
        self._analyze_current_position()

    def _show_hint(self) -> None:
        if self.session is None or self.current_quiz is None:
            return
        if self.session.board.is_game_over():
            self.prompt.setText("Position is already game over.")
            return
        self.used_hint = True
        fen = self.session.fen()
        best_uci: str | None = None
        if self.session.ply == 0:
            best_uci = self.current_quiz.best_move
        elif fen in self._position_analyses and self._position_analyses[fen].variations:
            best_uci = self._position_analyses[fen].best_move

        if best_uci is None:
            if self.engine_service is None:
                self.prompt.setText("Engine unavailable for hint at this ply.")
                return
            self.prompt.setText("Calculating engine hint…")
            self._submit_engine_request(fen, self._apply_hint_from_analysis)
            return

        self._apply_hint_move(best_uci)

    def _apply_hint_from_analysis(self, analysis: PositionAnalysis) -> None:
        # Feature 5: a hint only reveals the single correct move, never the
        # surrounding engine variations.
        self._position_analyses[analysis.fen] = analysis
        if analysis.variations:
            self._apply_hint_move(analysis.best_move)

    def _apply_hint_move(self, best_uci: str) -> None:
        if self.session is None:
            return
        try:
            move = chess.Move.from_uci(best_uci)
        except ValueError:
            return
        board = self.session.board
        if move not in board.legal_moves:
            return
        # Feature 3: an explicit hint replaces any threat arrow / blue best-move
        # arrow so only the solution (origin square, then origin -> destination) is shown.
        self.board.set_threat_arrows(None)
        self.board.set_best_move_arrow(None)
        if self.hint_level == 0:
            self.hint_level = 1
            self.board.set_hint_square(move.from_square)
            self.board.set_best_move(None)
            self.hint_button.setText("Show best move")
            self.reset_button.setEnabled(True)
            piece = board.piece_at(move.from_square)
            piece_name = chess.piece_name(piece.piece_type).title() if piece else "Piece"
            self.prompt.setText(
                f"Hint: Move the {piece_name} on {chess.square_name(move.from_square)}."
            )
        else:
            self.hint_level = 2
            self.board.set_hint_square(None)
            self.board.set_best_move(best_uci)
            self.hint_button.setText("Hint")
            self.reset_button.setEnabled(True)
            san = board.san(move)
            self.prompt.setText(f"Engine solution: {san} ({best_uci}).")

    def _flip_board(self) -> None:
        self.board.set_orientation(
            chess.BLACK if self.board.orientation == chess.WHITE else chess.WHITE
        )

    def _open_in_analysis(self) -> None:
        if self.session is None:
            return
        source = self._resolve_quiz_source_game(self.current_quiz)
        if source is not None:
            pgn_text, ply = source
            # Only open the complete original game when its stored PGN is present
            # and usable; the game is never reconstructed from the puzzle FEN.
            if self._pgn_is_usable(pgn_text):
                self.open_source_game_in_analysis.emit(pgn_text, ply, self.board.orientation)
                return
        self.open_in_analysis.emit(self.session.fen(), self.board.orientation)

    def _resolve_quiz_source_game(self, quiz: QuizRecord | None) -> tuple[str, int] | None:
        """Return ``(original_pgn, source_ply)`` for a quiz's source game, or ``None``.

        Only the stored, complete PGN of the game a quiz was generated from is
        used. Manually created quizzes (no source game) and quizzes whose source
        PGN is missing or unavailable return ``None`` so callers keep the
        position-only behaviour.
        """
        if quiz is None:
            return None
        if quiz.source_move_id is not None:
            move = self.moves_repo.get(quiz.source_move_id)
            if move is not None:
                game = self.games.get(move.game_id)
                if game is not None and game.pgn.strip():
                    return (game.pgn, move.ply)
        if quiz.source_position_id is not None:
            with self.database.shared_read() as connection:
                row = connection.execute(
                    """
                    SELECT g.analyzed_game_id, g.pgn AS imported_pgn, p.ply
                    FROM imported_positions p
                    JOIN imported_games g ON g.id = p.game_id
                    WHERE p.id = ?
                    """,
                    (quiz.source_position_id,),
                ).fetchone()
            if row is not None:
                pgn_text: str | None = None
                if row["analyzed_game_id"] is not None:
                    game = self.games.get(int(row["analyzed_game_id"]))
                    if game is not None and game.pgn.strip():
                        pgn_text = game.pgn
                if pgn_text is None and row["imported_pgn"] and row["imported_pgn"].strip():
                    pgn_text = row["imported_pgn"]
                if pgn_text is not None:
                    return (pgn_text, int(row["ply"]))
        return None

    @staticmethod
    def _pgn_is_usable(pgn_text: str) -> bool:
        """True when the stored PGN parses as a real game (never crash on bad data)."""
        try:
            parse_pgn(pgn_text)
        except (PGNError, ValueError):
            return False
        return True

    def _resolve_quiz_review_target(self, quiz: QuizRecord | None) -> tuple[int, int] | None:
        if quiz is None:
            return None
        if quiz.source_move_id is not None:
            move = self.moves_repo.get(quiz.source_move_id)
            if move is not None:
                return (move.game_id, move.ply)
        if quiz.source_position_id is not None:
            with self.database.shared_read() as connection:
                row = connection.execute(
                    """
                    SELECT g.analyzed_game_id, p.ply
                    FROM imported_positions p
                    JOIN imported_games g ON g.id = p.game_id
                    WHERE p.id = ?
                    """,
                    (quiz.source_position_id,),
                ).fetchone()
            if row is not None and row["analyzed_game_id"] is not None:
                return (int(row["analyzed_game_id"]), int(row["ply"]))
        return None

    def _open_in_review(self) -> None:
        target = self._resolve_quiz_review_target(self.current_quiz)
        if target is None:
            QMessageBox.information(
                self,
                "Source game unavailable",
                "This quiz does not link to a reviewed game yet.",
            )
            return
        game_id, ply = target
        self.open_in_review.emit(game_id, ply)

    def _show_full_review(self) -> None:
        if self.current_quiz is None:
            return
        self.answered = True
        self.board.set_hint_square(None)
        if self.session is not None and self.session.ply == 0:
            self.board.set_best_move(self.current_quiz.best_move)
        lines = [f"Full review for {self.current_quiz.mode} quiz\n"]
        if self.current_quiz.source_white or self.current_quiz.source_black:
            lines.append(
                f"Game: {self.current_quiz.source_white or '?'} vs {self.current_quiz.source_black or '?'} "
                f"({self.current_quiz.source_result or '*'})"
            )
        if self.current_quiz.mistake_category:
            lines.append(f"Category: {self.current_quiz.mistake_category.replace('_', ' ').title()}")
        lines.append(f"Position: {self.current_quiz.position_fen}")
        lines.append(f"Game move: {self.current_quiz.san or self.current_quiz.played_move}")
        lines.append(f"Best move: {self.current_quiz.best_move}")
        if self.session is not None and self.session.records:
            lines.append("")
            lines.append("Moves played in quiz:")
            for rec in self.session.records:
                assessment = self._move_assessments.get(rec.ply)
                summary = (
                    f"{assessment.classification} (loss {assessment.eval_loss} cp)"
                    if assessment is not None
                    else "pending"
                )
                lines.append(f"  {rec.ply}. {rec.san} ({rec.move_uci}) — {summary}")
        lines.append("")
        lines.append(self.current_quiz.explanation)
        self.explanation.setPlainText("\n".join(lines))
        self._refresh_history()

    def _answer(self, uci: str) -> None:
        if self.current_quiz is None or self.answered:
            return
        try:
            result: AnswerResult = self.service.answer(self.current_quiz.id, uci, used_hint=self.used_hint)
        except ValueError as exc:
            self.prompt.setText(str(exc))
            return
        self.answered = True
        self.attempt_recorded = True
        self.active_attempt_id = result.attempt_id
        self.board.set_interactive(True)
        self.board.set_best_move(result.best_move)
        self.prompt.setText(
            f"{'Correct' if result.correct else 'Incorrect'} • Your move: {result.attempted_move} • "
            f"Engine best: {result.best_move} • Score: {result.score}"
        )
        self.explanation.setPlainText(result.explanation)
        self._refresh_history()
        self.quiz_attempt_recorded.emit()

    def _refresh_history(self) -> None:
        stats = self.service.statistics()
        self.stats_label.setText(
            f"Attempts: {stats.attempts} • Accuracy: {stats.accuracy:.1f}% • "
            f"Current streak: {stats.current_streak} • Best streak: {stats.best_streak}"
        )
        weaknesses = self.service.recurring_quiz_weaknesses(min_attempts=1)
        if weaknesses:
            summary = " • ".join(
                f"{w.category.replace('_', ' ').title()}: {w.mistakes} missed/{w.attempts} ({w.accuracy:.0f}%)"
                for w in weaknesses[:4]
            )
            self.weakness_label.setText(summary)
        else:
            game_weak = self.service.recurring_game_weaknesses(min_count=2)
            if game_weak:
                self.weakness_label.setText(
                    "From analyzed games: "
                    + " • ".join(f"{w.category.replace('_', ' ').title()} ({w.count})" for w in game_weak[:4])
                )
            else:
                self.weakness_label.setText("No recurring weaknesses recorded yet")

        attempts = self.quizzes.history(limit=100)
        self.history.setRowCount(0)
        for row, attempt in enumerate(attempts):
            quiz = self.quizzes.get(attempt.quiz_id)
            self.history.insertRow(row)
            values = [
                str(attempt.quiz_id),
                attempt.attempted_move,
                "Correct" if attempt.correct else "Missed",
                (attempt.classification or "—").title(),
                f"{attempt.eval_loss} cp" if attempt.eval_loss else "0 cp",
                attempt.created_at,
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 2:
                    item.setForeground(QColor("#62d68a") if attempt.correct else QColor("#ff6b6b"))
                self.history.setItem(row, column, item)
            if quiz is not None:
                self.history.item(row, 0).setToolTip(quiz.position_fen)
        self.history.resizeColumnsToContents()

    def close(self) -> bool:
        self.cancel_event.set()
        self._stop_engine_analysis()
        if self.engine_service is not None:
            self.engine_service.close()
        return super().close()

    def closeEvent(self, event) -> None:
        self.cancel_event.set()
        self._stop_engine_analysis()
        if self.engine_service is not None:
            self.engine_service.close()
        super().closeEvent(event)
