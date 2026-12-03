from __future__ import annotations

import os
from pathlib import Path

import chess
import chess.variant
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.ai.coach import Coach
from atomic_lab.ai.config import AISettings
from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.domain.analysis import MoveAssessment, PositionAnalysis, assess_move
from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import AtomicRulesError, board_from_fen, score_to_white, terminal_pov_score
from atomic_lab.domain.variations import VariationTree
from atomic_lab.engine.service import AnalysisCancelled, AsyncEngineService
from atomic_lab.engine.uci import EngineError, EngineSettings, UCIEngine
from atomic_lab.gui.board_widget import ArrowSpec, BoardWidget
from atomic_lab.gui.evaluation_bar import EvaluationBar
from atomic_lab.gui.theme import CLASSIFICATION_COLORS
from atomic_lab.gui.wheel_safe import WheelSafeComboBox, WheelSafeSlider
from atomic_lab.gui.workers import run_async
from atomic_lab.review.mistakes import categorize_mistake
from atomic_lab.review.pgn import PGNError, export_session, format_game_metadata, parse_pgn
from atomic_lab.review.service import GameReviewService
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ExplanationCache, GameRepository, MoveRepository, SettingsRepository


class AnalysisPage(QWidget):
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
        self._preview_board: chess.variant.AtomicBoard | None = None
        # When set, the move list highlights this ply (the move a quiz was
        # generated from) while the board sits on the position just before it.
        self._highlight_ply: int | None = None
        self._workers = []
        # Per-ply move assessments for the loaded game, reusing the same
        # assessment/classification logic as Game Review (assess_move +
        # categorize_mistake). Empty when no loaded game has been classified.
        self._assessments_by_ply: dict[int, MoveAssessment] = {}
        self._classify_worker = None
        self._classify_token = 0
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(75)
        self._poll_timer.timeout.connect(self._poll_analysis)

        self._build_ui()
        self._refresh_variation_selector()
        self._refresh_board()
        self._submit_current_analysis()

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

        # --- Compact top toolbar ---
        title = QLabel("Atomic Chess Analysis")
        title.setObjectName("Title")
        root.addWidget(title)

        # Toolbar controls sit toward the upper-right; the title keeps the left edge.
        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        self.new_button = QPushButton("New")
        self.import_button = QPushButton("Import")
        self.export_button = QPushButton("Export PGN")
        self.undo_button = QPushButton("Undo")
        self.redo_button = QPushButton("Redo")
        self.restart_button = QPushButton("Restart")
        self.flip_button = QPushButton("Flip")
        toolbar.addStretch(1)
        for widget in (
            self.new_button,
            self.import_button,
            self.export_button,
            self.undo_button,
            self.redo_button,
            self.restart_button,
            self.flip_button,
        ):
            widget.setMinimumWidth(0)
            toolbar.addWidget(widget)
        root.addLayout(toolbar)

        play_row = QHBoxLayout()
        play_row.setSpacing(8)
        self.play_as = WheelSafeComboBox()
        self.play_as.addItems(["Both players", "White", "Black"])
        self.play_vs_computer = QCheckBox("Play vs Computer")
        self.hint_button = QPushButton("Hint")
        self.engine_move_button = QPushButton("Engine move")
        self.show_variation_arrows = QCheckBox("Variation arrows")
        self.show_variation_arrows.setChecked(True)
        self.show_threat = QCheckBox("Show threat")
        self.show_threat.setChecked(False)
        play_row.addStretch(1)
        play_row.addWidget(QLabel("Play as"))
        play_row.addWidget(self.play_as)
        play_row.addWidget(self.play_vs_computer)
        play_row.addWidget(self.hint_button)
        play_row.addWidget(self.engine_move_button)
        play_row.addWidget(self.show_variation_arrows)
        play_row.addWidget(self.show_threat)
        root.addLayout(play_row)

        self.game_info_label = QLabel("")
        self.game_info_label.setObjectName("Muted")
        self.game_info_label.hide()
        root.addWidget(self.game_info_label)

        # --- Main workspace: board (left) + analysis sidebar (right) ---
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # Left: dedicated board container. Nothing else shares the board's space.
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)

        board_row = QHBoxLayout()
        board_row.setSpacing(6)
        self.evaluation_bar = EvaluationBar()
        self.board_widget = BoardWidget()
        board_row.addWidget(self.evaluation_bar)
        board_row.addWidget(self.board_widget, 1)
        left_layout.addLayout(board_row, 1)

        # Position info lives in its own row beneath the board, never overlapping it.
        status_row = QHBoxLayout()
        status_row.setSpacing(12)
        self.board_status = QLabel("White to move")
        self.board_status.setObjectName("SectionTitle")
        self.eval_label = QLabel("Evaluation: —")
        self.eval_label.setObjectName("Muted")
        status_row.addWidget(self.board_status)
        status_row.addWidget(self.eval_label, 1)
        left_layout.addLayout(status_row)

        splitter.addWidget(left)

        # Right: independently scrollable analysis sidebar. A minimum width keeps
        # every engine control usable instead of letting the splitter crush it.
        sidebar_scroll = QScrollArea()
        sidebar_scroll.setWidgetResizable(True)
        sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sidebar_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        sidebar_scroll.setMinimumWidth(300)
        self.sidebar_scroll = sidebar_scroll
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(8, 8, 8, 8)
        right_layout.setSpacing(8)

        # Engine controls
        controls_title = QLabel("Engine controls")
        controls_title.setObjectName("SectionTitle")
        right_layout.addWidget(controls_title)
        self._time_steps_ms = [200, 500, 1000, 1500, 2000, 3000, 5000, 10000, 15000, 30000, 60000]
        self._hash_steps_mb = [16, 32, 64, 128, 256, 512, 1024, 2048, 4096]
        self._max_threads = max(16, min(64, os.cpu_count() or 16))
        defaults = self._engine_settings()

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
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
        for label, row_widget in (
            ("Search time", time_row),
            ("Multiple lines", multipv_row),
            ("Threads", threads_row),
            ("Memory", hash_row),
            ("Depth", depth_row),
        ):
            form.addRow(label, row_widget)
        right_layout.addLayout(form)
        self._sync_slider_labels()

        engine_buttons = QHBoxLayout()
        self.analyse_button = QPushButton("Analyze position")
        self.stop_button = QPushButton("Stop")
        self.stop_button.setEnabled(False)
        engine_buttons.addWidget(self.analyse_button)
        engine_buttons.addWidget(self.stop_button)
        right_layout.addLayout(engine_buttons)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        right_layout.addWidget(self.progress)

        # Engine variations
        variations_title = QLabel("Engine variations")
        variations_title.setObjectName("SectionTitle")
        right_layout.addWidget(variations_title)
        self.variations = QListWidget()
        self.variations.setMinimumHeight(140)
        right_layout.addWidget(self.variations, 1)
        self.return_button = QPushButton("Return to live position")
        self.return_button.setEnabled(False)
        right_layout.addWidget(self.return_button)

        # Move explanation
        explanation_title = QLabel("Move explanation")
        explanation_title.setObjectName("SectionTitle")
        right_layout.addWidget(explanation_title)
        self.explanation_source = QLabel("No move analyzed yet")
        self.explanation_source.setObjectName("Muted")
        right_layout.addWidget(self.explanation_source)
        self.explanation = QTextEdit()
        self.explanation.setReadOnly(True)
        self.explanation.setMinimumHeight(120)
        right_layout.addWidget(self.explanation, 1)

        # FEN / PGN controls
        fen_title = QLabel("FEN")
        fen_title.setObjectName("SectionTitle")
        right_layout.addWidget(fen_title)
        fen_row = QHBoxLayout()
        self.fen_edit = QLineEdit()
        self.fen_edit.setText(self.session.fen())
        self.load_fen_button = QPushButton("Load FEN")
        fen_row.addWidget(self.fen_edit, 1)
        fen_row.addWidget(self.load_fen_button)
        right_layout.addLayout(fen_row)

        pgn_title = QLabel("Import game from text (Chess.com PGN4 or Lichess PGN)")
        pgn_title.setObjectName("SectionTitle")
        pgn_row = QHBoxLayout()
        self.load_pgn_button = QPushButton("Load PGN")
        pgn_row.addStretch(1)
        pgn_row.addWidget(self.load_pgn_button)
        right_layout.addWidget(pgn_title)
        right_layout.addLayout(pgn_row)
        self.pgn_edit = QTextEdit()
        self.pgn_edit.setPlaceholderText(
            "Paste a Chess.com (PGN4) or Lichess Atomic PGN here, then click 'Load PGN'."
        )
        self.pgn_edit.setMinimumHeight(70)
        right_layout.addWidget(self.pgn_edit)

        # Move history
        history_title = QLabel("Move history")
        history_title.setObjectName("SectionTitle")
        right_layout.addWidget(history_title)
        self.history = QListWidget()
        self.history.setMinimumHeight(110)
        right_layout.addWidget(self.history, 1)

        # Manual variations: user-created branches layered over the imported
        # game. The original line is never overwritten; each branch owns its own
        # move history seeded from the mainline position it started at.
        manual_title = QLabel("Manual variations")
        manual_title.setObjectName("SectionTitle")
        right_layout.addWidget(manual_title)
        manual_row = QHBoxLayout()
        self.variation_selector = WheelSafeComboBox()
        self.variation_selector.addItem("Main line")
        self.new_variation_button = QPushButton("New variation from here")
        manual_row.addWidget(self.variation_selector, 1)
        manual_row.addWidget(self.new_variation_button)
        right_layout.addLayout(manual_row)
        self.variation_status = QLabel("Viewing: Main line")
        self.variation_status.setObjectName("Muted")
        right_layout.addWidget(self.variation_status)

        right_layout.addStretch(1)
        sidebar_scroll.setWidget(right)
        splitter.addWidget(sidebar_scroll)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([720, 400])
        root.addWidget(splitter, 1)

        self.new_button.clicked.connect(self._new_game)
        self.import_button.clicked.connect(self._import_pgn)
        self.export_button.clicked.connect(self._export_pgn)
        self.undo_button.clicked.connect(self._undo)
        self.redo_button.clicked.connect(self._redo)
        self.restart_button.clicked.connect(self._restart)
        self.flip_button.clicked.connect(self._flip)
        self.load_fen_button.clicked.connect(self._load_fen)
        self.load_pgn_button.clicked.connect(self._load_pasted_pgn)
        self.analyse_button.clicked.connect(self._submit_current_analysis)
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

    def _on_engine_slider_committed(self) -> None:
        settings = self._controls_settings()
        self.settings_repo.set("engine.depth", settings.depth)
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
        )

    def _controls_settings(self) -> EngineSettings:
        return EngineSettings(
            depth=self.depth_slider.value(),
            movetime_ms=self._time_steps_ms[self.time_slider.value()],
            threads=self.threads_slider.value(),
            hash_mb=self._hash_steps_mb[self.hash_slider.value()],
            multipv=self.multipv_slider.value(),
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
        self.undo_button.setEnabled(self.session.can_undo)
        self.redo_button.setEnabled(self.session.can_redo)
        self._update_turn_status()
        self._refresh_variation_selector()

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
        self._submit_current_analysis()

    def _update_turn_status(self) -> None:
        board = self.session.board
        if board.is_game_over():
            self.board_status.setText(f"Game over: {board.result()}")
        else:
            self.board_status.setText(f"{'White' if board.turn else 'Black'} to move")
        selected = self.play_as.currentIndex()
        human_turn = selected == 0 or (selected == 1 and board.turn == chess.WHITE) or (
            selected == 2 and board.turn == chess.BLACK
        )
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
        self.game_info_label.hide()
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
        self.game_info_label.hide()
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
        self.game_info_label.hide()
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
        self.game_info_label.hide()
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
    ) -> None:
        """Load a PGN (Lichess or Chess.com) into Analysis mode and display metadata.

        When ``navigate_to_ply`` is given, the board is placed on the position
        just *before* that move (the quiz position) and the move list highlights
        the move itself. The complete game (start position and full mainline) is
        preserved either way; only the viewing cursor moves.
        """
        parsed = parse_pgn(pgn_text)
        self.pgn_edit.setPlainText(pgn_text)
        self._stop_analysis()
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
        self.game_info_label.setText(format_game_metadata(merged_headers))
        self.game_info_label.show()
        self._highlight_ply = None
        if navigate_to_ply is not None:
            ply = max(0, min(self.session.move_count, navigate_to_ply))
            if ply > 0:
                self.session.go_to_ply(ply - 1)
                self._highlight_ply = ply
        self._refresh_board()
        self._submit_current_analysis()
        self._start_loaded_game_classification()

    def _clear_assessments(self) -> None:
        """Drop any loaded-game classifications and invalidate pending work."""
        self._classify_token += 1
        self._assessments_by_ply = {}
        self._classify_worker = None

    def _start_loaded_game_classification(self) -> None:
        """Classify every move of the loaded game for the Analysis move list.

        Reuses Game Review's exact assessment/classification pipeline
        (``GameReviewService`` -> ``assess_move`` + ``categorize_mistake``) so
        Lichess and Chess.com games are classified identically. Runs in the
        background with an offline coach (classifications only, no LLM calls)
        and persists the move analyses so qualifying mistakes remain available
        to the training system. Incomplete analyses are not fabricated.
        """
        self._clear_assessments()
        if self.engine_path is None or not self.session.records:
            return
        token = self._classify_token
        session = self.session
        headers = self._game_headers
        white = headers.get("White", "White")
        black = headers.get("Black", "Black")
        result = headers.get("Result", "*")
        settings = self._controls_settings()
        engine_path = self.engine_path
        database = self.database
        # Offline coach: classification uses only engine facts, never an LLM.
        coach = Coach(AISettings(model=""), self.credentials, ExplanationCache(database))

        def run_classification():
            with UCIEngine(engine_path) as engine:
                service = GameReviewService(engine, database, coach, settings)
                return service.review_session(
                    session,
                    white=white,
                    black=black,
                    result=result,
                    source="analysis",
                )

        def classification_done(result) -> None:
            if token != self._classify_token or self.session is not session:
                return
            self._assessments_by_ply = {
                reviewed.record.ply: reviewed.assessment for reviewed in result.moves
            }
            self._refresh_board()

        def classification_failed(message: str) -> None:
            if token != self._classify_token or self.session is not session:
                return
            self.board_status.setText(f"Move classification unavailable: {message}")

        self._classify_worker = run_async(
            run_classification, classification_done, classification_failed
        )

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

    def _submit_current_analysis(self) -> None:
        self.current_threat_analysis = None
        self._threat_for_fen = ""
        self.board_widget.set_threat_arrows([])
        self.board_widget.set_variation_arrows([])
        self._request_analysis(self.session.fen(), self._current_analysis_done)

    def _request_analysis(
        self,
        fen: str,
        callback,
        *,
        clear_eval: bool = True,
        settings: EngineSettings | None = None,
    ) -> None:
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
        self._request = self.engine_service.submit(fen, settings or self._controls_settings())
        self.progress.show()
        self.stop_button.setEnabled(True)
        if clear_eval:
            self.board_status.setText("Analyzing Atomic Chess position…")
        self._poll_timer.start()

    def _poll_analysis(self) -> None:
        if self._request is None:
            self._poll_timer.stop()
            return
        if not self._request.future.done():
            partial = self._request.get_partial()
            if partial is not None and partial.fen == self.session.fen() and partial.variations:
                score = score_to_white(partial.best_variation.score_white)
                self.evaluation_bar.set_score(score)
                self.eval_label.setText(
                    f"Evaluation: {score / 100:+.2f} (White perspective)  •  Depth {partial.depth}…  •  Nodes {partial.nodes:,}"
                )
            return
        request = self._request
        callback = self._request_callback
        self._request = None
        self._request_callback = None
        self._poll_timer.stop()
        self.progress.hide()
        self.stop_button.setEnabled(False)
        try:
            result = request.future.result()
        except AnalysisCancelled:
            self.board_status.setText("Analysis cancelled")
            return
        except EngineError as exc:
            self.board_status.setText(str(exc))
            return
        except Exception as exc:
            self.board_status.setText(f"Engine error: {exc}")
            return
        if callback is not None:
            callback(result)

    def _stop_analysis(self) -> None:
        if self._request is not None and self.engine_service is not None:
            self.engine_service.cancel_all()
        self._request = None
        self._request_callback = None
        self._poll_timer.stop()
        self.progress.hide()
        self.stop_button.setEnabled(False)

    def _current_analysis_done(self, analysis: PositionAnalysis) -> None:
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
        self.eval_label.setText(
            f"Evaluation: {score / 100:+.2f} (White perspective)  •  Depth {analysis.depth}  •  Nodes {analysis.nodes:,}"
        )
        self._refresh_arrows()
        self._update_turn_status()

    @staticmethod
    def _threat_fen_for(board: chess.variant.AtomicBoard) -> str | None:
        if board.is_game_over() or board.is_check():
            return None
        flipped = board.copy()
        flipped.turn = not board.turn
        flipped.ep_square = None
        return flipped.fen()

    def _submit_threat_analysis(self, for_fen: str) -> None:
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
            movetime_ms=min(base.movetime_ms, 600),
            threads=base.threads,
            hash_mb=base.hash_mb,
            multipv=min(max(base.multipv, 3), 5),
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

    def closeEvent(self, event) -> None:
        self._clear_assessments()
        self._stop_analysis()
        if self.engine_service is not None:
            self.engine_service.close()
        super().closeEvent(event)
