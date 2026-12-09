from __future__ import annotations

import html
import json
import threading
from pathlib import Path

import chess
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.ai.coach import Coach
from atomic_lab.ai.config import AISettings
from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import AtomicRulesError, board_from_fen, mover_score_to_white
from atomic_lab.domain.variations import VariationTree
from atomic_lab.engine.uci import EngineSettings, UCIEngine
from atomic_lab.gui.board_widget import ArrowSpec, BoardWidget
from atomic_lab.gui.eval_graph import EvalPoint, EvaluationGraphWidget
from atomic_lab.gui.evaluation_bar import EvaluationBar
from atomic_lab.gui.layout_parts import board_column, page_root, scrollable_sidebar, section_label
from atomic_lab.gui.theme import CLASSIFICATION_COLORS
from atomic_lab.gui.wheel_safe import WheelSafeComboBox
from atomic_lab.gui.workers import run_async
from atomic_lab.review.pgn import export_session, extract_pgn_headers, format_game_metadata, parse_pgn
from atomic_lab.review.service import GameReviewService, ReviewResult
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    ExplanationCache,
    GameRecord,
    GameRepository,
    ImportRepository,
    MoveAnalysisRecord,
    MoveRepository,
    QuizRepository,
    SettingsRepository,
)


_CATEGORY_DESCRIPTIONS = {
    "king_explosion_risk": "King Explosion Risk: Captures explode the 3x3 neighborhood; this move left your king exposed to an immediate explosion.",
    "missed_atomic_tactic": "Missed Atomic Tactic: Overlooked a winning capture explosion, check, or forcing Atomic sequence.",
    "squandered_advantage": "Squandered Advantage: Gave back a clear winning edge instead of keeping pressure on the opponent's king.",
    "bad_capture": "Bad Capture: This capture detonated into an unfavorable material or king-safety trade.",
    "opening_development": "Opening Development: Early move that neglected central control, piece activity, or king safety.",
    "positional_play": "Positional Play: Suboptimal piece placement or coordination in a quiet Atomic position.",
}


def _record_mover(record: MoveAnalysisRecord) -> chess.Color:
    return board_from_fen(record.position_fen).turn


def _to_white_cp(eval_mover_cp: int, mover: chess.Color) -> int:
    return mover_score_to_white(eval_mover_cp, mover)


def _is_chesscom_game(headers: dict[str, str]) -> bool:
    """Detect Chess.com games, which use PGN4 (2PC / FFA) headers.

    Chess.com move classification is unreliable, so these games are reviewed with
    engine analysis only (no Best/Blunder labels) while the eval graph still shows
    the engine's own classification colours.
    """
    if headers.get("StartFen4"):
        return True
    if headers.get("Variant", "").strip().upper() == "FFA":
        return True
    return "chess.com" in headers.get("Site", "").lower()


def _accuracy_for_moves(records: list[MoveAnalysisRecord]) -> float:
    if not records:
        return 0.0
    total = sum(max(0.0, 100.0 - min(rec.eval_loss, 500) / 5.0) for rec in records)
    return round(total / len(records), 1)


class ReviewPage(QWidget):
    review_completed = Signal(int)
    practice_requested = Signal(object)
    open_in_analysis_requested = Signal(str, object)
    _review_progress = Signal(int, int)

    def __init__(
        self,
        database: Database,
        engine_path: Path | None,
        credentials: CredentialStore,
        parent: QWidget | None = None,
        *,
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)
        self.database = database
        self.engine_path = engine_path
        self.credentials = credentials
        self.settings_repo = SettingsRepository(database)
        self.games = GameRepository(database)
        self.moves_repo = MoveRepository(database)
        self.quizzes = QuizRepository(database)

        self.session: GameSession | None = None
        # Manual variations layered over the reviewed game. The imported PGN,
        # its move classifications and every stored review record stay untouched.
        self.variation_tree: VariationTree | None = None
        self.review_result: ReviewResult | None = None
        self._parsed_headers: dict[str, str] = {}
        self._records: list[MoveAnalysisRecord] = []
        self._records_by_ply: dict[int, MoveAnalysisRecord] = {}
        self._explanations_by_ply: dict[int, str] = {}
        self._current_game_id: int | None = None
        self._imported_game_id: int | None = None
        self._current_ply = 0
        self._compare_best_move = False
        self._preview_active = False
        # Move classification (best/good/inaccuracy/mistake/blunder) labels are shown for
        # Lichess games; Chess.com games fall back to engine analysis only.
        self._classification_enabled = True
        # Cached red "threat" arrows keyed by the displayed position FEN.
        self._threat_cache: dict[str, list[ArrowSpec]] = {}
        self._threat_pending_fen = ""
        self._threat_cancel = threading.Event()
        self._threat_worker = None

        self.cancel_event = threading.Event()
        self._worker = None
        self._saved_games_loaded = False
        # Phase 10K.2: central shutdown gate.
        self._shutting_down = False
        self.coach = self._make_coach()
        self._build_ui()
        if not defer_initial_load:
            self.refresh_saved_games()

    def ensure_saved_games_loaded(self) -> None:
        """Load the saved-games list once, on first visit (see :meth:`refresh_saved_games`)."""
        if not self._saved_games_loaded:
            self.refresh_saved_games()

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
        root = page_root(self)
        title = QLabel("Game Review")
        title.setObjectName("Title")
        root.addWidget(title)

        # Red BETA banner: Game Review may not work reliably and is under active development.
        self.beta_banner = QLabel(
            "<b>BETA — Game Review may not work.</b> Move classification and the review timeline "
            "may be unreliable or incorrect. If the results look wrong, paste a Lichess game below "
            "(or use the Analysis tab) for dependable analysis."
        )
        self.beta_banner.setWordWrap(True)
        self.beta_banner.setTextFormat(Qt.TextFormat.RichText)
        self.beta_banner.setStyleSheet(
            "background:#d9534f; color:#ffffff; padding:6px 10px; border-radius:6px;"
        )
        root.addWidget(self.beta_banner)

        controls = QHBoxLayout()
        self.import_button = QPushButton("Import PGN")
        self.load_pasted_button = QPushButton("Load PGN")
        self.analyse_button = QPushButton("Analyze every move")
        self.export_button = QPushButton("Export PGN")
        self.export_button.setEnabled(False)
        self.open_analysis_button = QPushButton("Open this game in Analysis")
        self.open_analysis_button.setToolTip(
            "Send the PGN above to the Analysis tab for reliable, classification-free analysis."
        )
        self.saved_games_combo = WheelSafeComboBox()
        self.saved_games_combo.setMinimumWidth(180)
        self.load_saved_button = QPushButton("Load saved")
        controls.addWidget(self.import_button)
        controls.addWidget(self.load_pasted_button)
        controls.addWidget(self.analyse_button)
        controls.addWidget(self.export_button)
        controls.addWidget(self.open_analysis_button)
        controls.addWidget(QLabel("Saved:"))
        controls.addWidget(self.saved_games_combo, 1)
        controls.addWidget(self.load_saved_button)
        root.addLayout(controls)

        self.summary_label = QLabel("No game analyzed yet")
        self.summary_label.setObjectName("SectionTitle")
        root.addWidget(self.summary_label)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # Left: dedicated board column. The board row is the only stretch item,
        # so the evaluation graph and other panels can never clip the board.
        left, left_layout = board_column()
        board_row = QHBoxLayout()
        board_row.setSpacing(6)
        self.evaluation_bar = EvaluationBar()
        self.board = BoardWidget()
        board_row.addWidget(self.evaluation_bar)
        board_row.addWidget(self.board, 1)
        left_layout.addLayout(board_row, 1)

        nav_row = QHBoxLayout()
        self.start_button = QPushButton("|<")
        self.prev_button = QPushButton("<")
        self.next_button = QPushButton(">")
        self.end_button = QPushButton(">|")
        self.flip_button = QPushButton("Flip")
        self.compare_button = QPushButton("Show missed best move")
        self.compare_button.setCheckable(True)
        self.compare_button.setEnabled(False)
        self.practice_button = QPushButton("Practice this mistake")
        self.practice_button.setEnabled(False)
        for btn in (
            self.start_button,
            self.prev_button,
            self.next_button,
            self.end_button,
            self.flip_button,
            self.compare_button,
            self.practice_button,
        ):
            nav_row.addWidget(btn)
        nav_row.addStretch(1)
        left_layout.addLayout(nav_row)

        self.position_label = QLabel("No game loaded")
        self.position_label.setObjectName("Muted")
        left_layout.addWidget(self.position_label)
        splitter.addWidget(left)

        # Right: independently scrollable sidebar. Fixed-height panels scroll
        # instead of pushing the page taller than the window and clipping it.
        sidebar_scroll, right_layout = scrollable_sidebar()

        # Informational notice for Chess.com users. It lives in the scrolling
        # sidebar (never the board column) and hides itself as soon as a game is
        # loaded for review, so it does not obstruct the board or the controls.
        # The whole row is wrapped in a container so it can be hidden cleanly
        # (hiding individual layout items would still reserve space).
        self.chesscom_notice_widget = QWidget()
        notice_row = QHBoxLayout(self.chesscom_notice_widget)
        notice_row.setContentsMargins(0, 0, 0, 0)
        self.chesscom_review_notice = QLabel(
            "<b>Review a Chess.com game</b><br>"
            "Automatic Chess.com importing is temporarily unavailable. To review your "
            "game, copy or export its PGN from Chess.com and paste it into the box below."
        )
        self.chesscom_review_notice.setObjectName("ChesscomReviewNotice")
        self.chesscom_review_notice.setTextFormat(Qt.TextFormat.RichText)
        self.chesscom_review_notice.setWordWrap(True)
        self.chesscom_review_notice.setStyleSheet(
            "background:#eef3ff; color:#1b2a4a; border:1px solid #b8c8ea;"
            "padding:6px 10px; border-radius:6px;"
        )
        notice_row.addWidget(self.chesscom_review_notice, 1)
        self.chesscom_paste_button = QPushButton("Paste PGN")
        self.chesscom_paste_button.setToolTip(
            "Jump to the manual PGN box to paste a Chess.com game."
        )
        notice_row.addWidget(self.chesscom_paste_button)
        right_layout.addWidget(self.chesscom_notice_widget)

        right_layout.addWidget(section_label("Paste game PGN"))
        self.pgn_edit = QTextEdit()
        self.pgn_edit.setPlaceholderText(
            "Paste a Chess.com or Lichess Atomic PGN here, import a .pgn file, or load a saved game."
        )
        self.pgn_edit.setMinimumHeight(70)
        right_layout.addWidget(self.pgn_edit)

        self.metadata_label = QLabel("")
        self.metadata_label.setObjectName("Muted")
        self.metadata_label.hide()
        right_layout.addWidget(self.metadata_label)

        options_row = QHBoxLayout()
        self.show_pv_lines = QCheckBox("Show PV lines")
        self.show_pv_lines.setChecked(True)
        self.show_pv_lines.setToolTip(
            "Draw the engine's principal variation (best lines) as arrows on the board."
        )
        self.show_threat = QCheckBox("Show threat")
        self.show_threat.setChecked(False)
        self.show_threat.setToolTip(
            "Draw red arrows for the opponent's best replies (what your opponent threatens)."
        )
        options_row.addWidget(self.show_pv_lines)
        options_row.addWidget(self.show_threat)
        options_row.addStretch(1)
        right_layout.addLayout(options_row)

        right_layout.addWidget(section_label("Evaluation graph"))
        self.eval_graph = EvaluationGraphWidget()
        right_layout.addWidget(self.eval_graph)

        right_layout.addWidget(section_label("Move timeline"))
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Move", "Played", "Eval", "Loss", "Class", "Category"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        right_layout.addWidget(self.table, 1)

        right_layout.addWidget(section_label("Visual explanation"))
        self.explanation = QTextEdit()
        self.explanation.setReadOnly(True)
        self.explanation.setMinimumHeight(120)
        right_layout.addWidget(self.explanation, 1)

        var_header = QHBoxLayout()
        var_header.addWidget(section_label("Engine lines (click to preview)"))
        self.exit_preview_button = QPushButton("Return to move")
        self.exit_preview_button.setEnabled(False)
        var_header.addStretch(1)
        var_header.addWidget(self.exit_preview_button)
        right_layout.addLayout(var_header)

        self.variations = QListWidget()
        self.variations.setMinimumHeight(100)
        right_layout.addWidget(self.variations)

        var_header2 = QHBoxLayout()
        var_header2.addWidget(section_label("Manual variations"))
        right_layout.addLayout(var_header2)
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

        splitter.addWidget(sidebar_scroll)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([760, 480])
        root.addWidget(splitter, 1)

        self.import_button.clicked.connect(self._import_pgn)
        self.load_pasted_button.clicked.connect(self._load_pasted_pgn)
        self.chesscom_paste_button.clicked.connect(self._focus_manual_pgn_box)
        self.analyse_button.clicked.connect(self._analyse)
        self.export_button.clicked.connect(self._export_pgn)
        self.open_analysis_button.clicked.connect(self._open_current_in_analysis)
        self.load_saved_button.clicked.connect(self._load_selected_saved_game)
        self.table.cellClicked.connect(self._show_move)
        self.eval_graph.ply_selected.connect(self._go_to_ply)
        self.start_button.clicked.connect(lambda: self._go_to_ply(0))
        self.prev_button.clicked.connect(lambda: self._go_to_ply(self._current_ply - 1))
        self.next_button.clicked.connect(lambda: self._go_to_ply(self._current_ply + 1))
        self.end_button.clicked.connect(
            lambda: self._go_to_ply(self.session.move_count if self.session else 0)
        )
        self.flip_button.clicked.connect(self._flip_board)
        self.compare_button.toggled.connect(self._toggle_compare_best_move)
        self.practice_button.clicked.connect(self._practice_selected_mistake)
        self.variations.itemClicked.connect(self._preview_variation)
        self.exit_preview_button.clicked.connect(self._exit_preview)
        self.variation_selector.currentIndexChanged.connect(self._on_variation_selected)
        self.new_variation_button.clicked.connect(self._new_review_variation)
        self.board.move_played.connect(self._on_variation_move)
        self.show_pv_lines.toggled.connect(self._on_arrow_options_changed)
        self.show_threat.toggled.connect(self._on_arrow_options_changed)
        self._review_progress.connect(self._on_review_progress)
        self._update_nav_buttons()
        self._refresh_variation_selector()

    def refresh_saved_games(self) -> None:
        self._saved_games_loaded = True
        current_id = self.saved_games_combo.currentData()
        self.saved_games_combo.clear()
        games = self.games.analyzed_games(limit=50)
        if not games:
            self.saved_games_combo.addItem("No saved analyzed games", None)
            self.load_saved_button.setEnabled(False)
            return
        self.load_saved_button.setEnabled(True)
        for game in games:
            label = f"#{game.id} • {game.white} vs {game.black} ({game.result}) [{game.source}]"
            self.saved_games_combo.addItem(label, game.id)
        if current_id is not None:
            idx = self.saved_games_combo.findData(current_id)
            if idx >= 0:
                self.saved_games_combo.setCurrentIndex(idx)

    def _load_selected_saved_game(self) -> None:
        game_id = self.saved_games_combo.currentData()
        if game_id is None:
            return
        game = self.games.get(int(game_id))
        if game is None:
            return
        records = self.moves_repo.for_game(game.id)
        if not records:
            QMessageBox.information(self, "No move analysis", "This game has no saved move analyses yet.")
            return
        self.load_game_analysis(game, records)

    def load_game_analysis(self, game: GameRecord, records: list[MoveAnalysisRecord]) -> None:
        self._current_game_id = game.id
        self._parsed_headers = {}
        if game.pgn.strip():
            try:
                parsed = parse_pgn(game.pgn)
                self.session = parsed.session
                self._parsed_headers = dict(parsed.headers)
                self.pgn_edit.setPlainText(game.pgn)
            except ValueError:
                self.session = GameSession(board_from_fen(game.initial_fen))
                self._parsed_headers = extract_pgn_headers(game.pgn)
        else:
            self.session = GameSession(board_from_fen(game.initial_fen))
            for rec in sorted(records, key=lambda r: r.ply):
                try:
                    self.session.play(rec.move_uci)
                except Exception:
                    break
        self._parsed_headers.setdefault("White", game.white)
        self._parsed_headers.setdefault("Black", game.black)
        self._parsed_headers.setdefault("Result", game.result)
        self._classification_enabled = not _is_chesscom_game(self._parsed_headers)
        self.metadata_label.setText(format_game_metadata(self._parsed_headers))
        self.metadata_label.show()
        self.review_result = None
        self.variation_tree = None
        self._refresh_variation_selector()
        self.export_button.setEnabled(self.session is not None)
        self._populate_timeline(
            records,
            explanations={r.ply: r.explanation for r in records},
            white=game.white,
            black=game.black,
            result=game.result,
        )
        self._hide_chesscom_notice()

    def open_game_at_ply(self, game_id: int, ply: int) -> bool:
        """Load an analyzed game by id and jump directly to the given ply."""
        game = self.games.get(int(game_id))
        if game is None:
            return False
        records = self.moves_repo.for_game(game.id)
        if not records:
            if game.pgn.strip():
                self.load_pgn(game.pgn)
                self._go_to_ply(max(0, ply - 1))
                return True
            return False
        self.load_game_analysis(game, records)
        self._go_to_ply(max(0, ply))
        return True

    def load_pgn(
        self,
        pgn_text: str,
        *,
        headers: dict[str, str] | None = None,
        analyzed_game_id: int | None = None,
    ) -> None:
        raw_imported_id = headers.get("_imported_game_id") if headers else None
        self._imported_game_id = int(raw_imported_id) if raw_imported_id else None

        if analyzed_game_id is not None:
            game = self.games.get(int(analyzed_game_id))
            if game is not None:
                records = self.moves_repo.for_game(game.id)
                if records:
                    self.load_game_analysis(game, records)
                    return

        self.pgn_edit.setPlainText(pgn_text)
        parsed = parse_pgn(pgn_text)
        self.session = parsed.session
        merged = dict(parsed.headers)
        if headers:
            for key, value in headers.items():
                if key.startswith("_"):
                    continue
                if value and not merged.get(key):
                    merged[key] = value
        with self.database.shared_read() as connection:
            existing_match = connection.execute(
                "SELECT id FROM games WHERE white = ? AND black = ? AND pgn = ? ORDER BY id DESC LIMIT 1",
                (
                    merged.get("White", "White"),
                    merged.get("Black", "Black"),
                    pgn_text,
                ),
            ).fetchone()
        if existing_match is not None:
            existing_game = self.games.get(int(existing_match["id"]))
            if existing_game is not None:
                existing_records = self.moves_repo.for_game(existing_game.id)
                if existing_records:
                    if self._imported_game_id is not None:
                        ImportRepository(self.database).mark_game_analyzed(self._imported_game_id, existing_game.id)
                    self.load_game_analysis(existing_game, existing_records)
                    return

        self._current_game_id = None
        self._parsed_headers = merged
        self._classification_enabled = not _is_chesscom_game(merged)
        self.review_result = None
        self.variation_tree = None
        self._refresh_variation_selector()
        self._records = []
        self._records_by_ply = {}
        self._threat_cache.clear()
        self._threat_pending_fen = ""
        self.eval_graph.set_points([])
        self.export_button.setEnabled(True)
        meta_text = format_game_metadata(merged)
        self.metadata_label.setText(meta_text)
        self.metadata_label.show()
        if self._classification_enabled:
            self.summary_label.setText(f"{meta_text}  •  Click 'Analyze every move' for Fairy-Stockfish review")
        else:
            self.summary_label.setText(
                f"{meta_text}  •  Move classification is off — engine analysis only. "
                "Click 'Analyze every move'."
            )

        self.table.setRowCount(0)
        class_placeholder = "Unanalyzed" if self._classification_enabled else "—"
        for row, rec in enumerate(self.session.records):
            self.table.insertRow(row)
            move_num = (rec.ply + 1) // 2
            move_label = f"{move_num}." if rec.ply % 2 == 1 else f"{move_num}..."
            for column, value in enumerate((move_label, rec.san, "—", "—", class_placeholder, "—")):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, rec.ply)
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()
        self._go_to_ply(0)
        self._hide_chesscom_notice()

    def _open_current_in_analysis(self) -> None:
        """Send the currently loaded PGN to the Analysis tab (reliable review)."""
        text = self.pgn_edit.toPlainText().strip()
        if not text:
            QMessageBox.information(self, "No PGN", "Paste or import a game first.")
            return
        headers = dict(self._parsed_headers)
        self.open_in_analysis_requested.emit(text, headers)

    def _load_pasted_pgn(self) -> None:
        text = self.pgn_edit.toPlainText()
        if not text.strip():
            QMessageBox.information(self, "No PGN", "Paste a Chess.com or Lichess PGN first.")
            return
        try:
            self.load_pgn(text)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid PGN", str(exc))
            return

    def _focus_manual_pgn_box(self) -> None:
        """Route the Chess.com notice button to the manual PGN input box."""
        self.pgn_edit.setFocus()
        self.pgn_edit.ensureCursorVisible()

    def _hide_chesscom_notice(self) -> None:
        """Hide the Chess.com notice once a game is loaded for review."""
        self.chesscom_notice_widget.hide()

    def _import_pgn(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import Atomic Chess PGN", "", "PGN files (*.pgn);;All files (*.*)")
        if not path:
            return
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
            self.load_pgn(text)
        except OSError as exc:
            QMessageBox.warning(self, "Import failed", str(exc))
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid PGN", str(exc))
            self.session = None

    def _on_review_progress(self, current: int, total: int) -> None:
        if hasattr(self, "progress_dialog") and self.progress_dialog is not None:
            self.progress_dialog.setMaximum(max(1, total))
            self.progress_dialog.setValue(current)
            self.progress_dialog.setLabelText(
                f"Analyzing move {current} / {total} with Fairy-Stockfish…"
            )

    def _analyse(self) -> None:
        # Phase 10K.2: central shutdown gate — reject new work when shutdown has started.
        if self._shutting_down:
            return
        if self.engine_path is None:
            QMessageBox.warning(self, "Engine unavailable", "Fairy-Stockfish is not installed.")
            return
        pgn_text = self.pgn_edit.toPlainText()
        try:
            parsed = parse_pgn(pgn_text)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid PGN", str(exc))
            return
        if not parsed.session.records:
            QMessageBox.information(self, "No moves", "The PGN contains no moves to analyze.")
            return
        self._parsed_headers = dict(parsed.headers)
        self._classification_enabled = not _is_chesscom_game(self._parsed_headers)
        self._threat_cache.clear()
        self._threat_pending_fen = ""
        self.metadata_label.setText(format_game_metadata(self._parsed_headers))
        self.metadata_label.show()
        self.session = parsed.session
        self._hide_chesscom_notice()
        self.cancel_event = threading.Event()
        self.analyse_button.setEnabled(False)
        total_moves = len(parsed.session.records)
        self.progress_dialog = QProgressDialog(
            f"Analyzing {total_moves} moves with Fairy-Stockfish…",
            "Cancel",
            0,
            total_moves,
            self,
        )
        self.progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
        self.progress_dialog.canceled.connect(self.cancel_event.set)
        self.progress_dialog.show()

        settings = EngineSettings(
            depth=int(self.settings_repo.get("engine.depth", 12)),
            movetime_ms=int(self.settings_repo.get("engine.movetime_ms", 1500)),
            threads=int(self.settings_repo.get("engine.threads", 1)),
            hash_mb=int(self.settings_repo.get("engine.hash_mb", 16)),
            multipv=int(self.settings_repo.get("engine.multipv", 3)),
        )
        coach = self._make_coach()
        engine_path = self.engine_path

        existing_game_id = self._current_game_id
        imported_game_id = self._imported_game_id

        def run_review() -> ReviewResult:
            with UCIEngine(engine_path) as engine:
                service = GameReviewService(engine, self.database, coach, settings)
                return service.review_pgn(
                    pgn_text,
                    source="imported_review" if imported_game_id is not None else "review",
                    existing_game_id=existing_game_id,
                    progress=lambda current, total, _move: self._review_progress.emit(current, total),
                    cancel_event=self.cancel_event,
                )

        self._worker = run_async(run_review, self._review_done, self._review_failed, context=self)

    def _close_progress_dialog(self) -> None:
        if hasattr(self, "progress_dialog") and self.progress_dialog is not None:
            try:
                self.progress_dialog.canceled.disconnect(self.cancel_event.set)
            except (RuntimeError, TypeError):
                pass
            self.progress_dialog.reset()
            self.progress_dialog.close()

    def _review_done(self, result: ReviewResult) -> None:
        # Mandatory lifecycle cleanup (worker reference, progress dialog, button
        # state) always runs -- it must not be skipped during shutdown.
        self._worker = None
        self._close_progress_dialog()
        self.analyse_button.setEnabled(True)
        # Phase 10K.4: on shutdown suppress the timeline/saved-games refresh and
        # the follow-up signal instead of populating a window that is closing.
        if self._shutting_down:
            return
        self.review_result = result
        self._current_game_id = result.game_id
        if self._imported_game_id is not None:
            ImportRepository(self.database).mark_game_analyzed(self._imported_game_id, result.game_id)
        self.export_button.setEnabled(True)
        game = self.games.get(result.game_id)
        records = [item.record for item in result.moves]
        explanations = {item.record.ply: item.explanation.text for item in result.moves}
        self._populate_timeline(
            records,
            explanations=explanations,
            white=game.white if game else "White",
            black=game.black if game else "Black",
            result=game.result if game else "*",
        )
        self.refresh_saved_games()
        self.review_completed.emit(result.game_id)

    def _populate_timeline(
        self,
        records: list[MoveAnalysisRecord],
        *,
        explanations: dict[int, str],
        white: str,
        black: str,
        result: str,
    ) -> None:
        self._records = sorted(records, key=lambda r: r.ply)
        self._records_by_ply = {rec.ply: rec for rec in self._records}
        self._explanations_by_ply = explanations

        white_moves = [r for r in self._records if r.ply % 2 == 1]
        black_moves = [r for r in self._records if r.ply % 2 == 0]
        w_acc = _accuracy_for_moves(white_moves)
        b_acc = _accuracy_for_moves(black_moves)
        w_err = sum(1 for r in white_moves if r.classification in {"inaccuracy", "mistake", "blunder"})
        b_err = sum(1 for r in black_moves if r.classification in {"inaccuracy", "mistake", "blunder"})
        w_label = f"{white} ({self._parsed_headers['WhiteElo']})" if self._parsed_headers.get("WhiteElo") else white
        b_label = f"{black} ({self._parsed_headers['BlackElo']})" if self._parsed_headers.get("BlackElo") else black
        tc = self._parsed_headers.get("TimeControl", "").strip()
        tc_part = f"  •  Time {tc}" if tc and tc != "-" else ""
        self.summary_label.setText(
            f"{w_label} ({w_acc:.1f}% acc, {w_err} errors)  vs  {b_label} ({b_acc:.1f}% acc, {b_err} errors){tc_part}  •  {result}"
        )
        if not self._classification_enabled:
            self.summary_label.setText(
                self.summary_label.text() + "  •  Move classification off (engine analysis only)"
            )

        self.table.setRowCount(0)
        graph_points: list[EvalPoint] = []
        if self._records:
            first = self._records[0]
            graph_points.append(
                EvalPoint(
                    ply=max(0, first.ply - 1),
                    eval_white_cp=_to_white_cp(first.eval_before, _record_mover(first)),
                    classification="good",
                    san="Start",
                )
            )

        for row, record in enumerate(self._records):
            self.table.insertRow(row)
            move_num = (record.ply + 1) // 2
            move_label = f"{move_num}." if record.ply % 2 == 1 else f"{move_num}..."
            eval_after_white = _to_white_cp(record.eval_after, _record_mover(record))
            if self._classification_enabled:
                category_text = (
                    record.mistake_category.replace("_", " ").title()
                    if record.mistake_category
                    else "—"
                )
                class_text = record.classification.title()
            else:
                # Chess.com games: no classification labels, engine analysis only.
                category_text = "—"
                class_text = "—"
            values = [
                move_label,
                record.san or record.move_uci,
                f"{eval_after_white / 100:+.2f}",
                f"{record.eval_loss} cp",
                class_text,
                category_text,
            ]
            color_hex = (
                CLASSIFICATION_COLORS.get(record.classification, "#e6eaf0")
                if self._classification_enabled
                else None
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, record.ply)
                if color_hex is not None and column in (1, 4):
                    item.setForeground(QColor(color_hex))
                self.table.setItem(row, column, item)

            graph_points.append(
                EvalPoint(
                    ply=record.ply,
                    eval_white_cp=eval_after_white,
                    classification=record.classification,
                    san=record.san or record.move_uci,
                )
            )

        self.table.resizeColumnsToContents()
        self.eval_graph.set_points(graph_points)
        if self._records:
            self.table.selectRow(0)
            self._show_move(0, 0)
        else:
            self._go_to_ply(0)

    def _review_failed(self, message: str) -> None:
        # Mandatory lifecycle cleanup first, even during shutdown.
        self._worker = None
        self._close_progress_dialog()
        self.analyse_button.setEnabled(True)
        # Phase 10K.4: never raise an error dialog while the application exits.
        if self._shutting_down:
            return
        if "cancelled" not in message.lower():
            QMessageBox.warning(self, "Review failed", message)

    def _go_to_ply(self, ply: int) -> None:
        if self.session is None:
            return
        # Explicit navigation always follows the imported mainline.
        self._leave_variation()
        clamped = max(0, min(self.session.move_count, ply))
        self._preview_active = False
        self.exit_preview_button.setEnabled(False)
        self._current_ply = clamped
        self.eval_graph.set_current_ply(clamped)

        matching_row = next(
            (i for i, rec in enumerate(self._records) if rec.ply == clamped),
            None,
        )
        self.table.blockSignals(True)
        if matching_row is not None:
            self.table.selectRow(matching_row)
        else:
            self.table.clearSelection()
        self.table.blockSignals(False)

        self._render_current_ply()

    def _render_current_ply(self) -> None:
        if self.session is None:
            return
        ply = self._current_ply
        record = self._records_by_ply.get(ply)

        if self._compare_best_move and record is not None and ply > 0:
            # Show position BEFORE the move so both missed best move (green) and played move (orange) are valid!
            display_ply = ply - 1
            self.session.go_to_ply(display_ply)
            board = self.session.board
            self.board.set_board(board)
            self.board.set_interactive(False)
            if display_ply > 0 and display_ply - 1 < len(self.session.records):
                prev_mv = chess.Move.from_uci(self.session.records[display_ply - 1].move_uci)
                self.board.set_last_move((prev_mv.from_square, prev_mv.to_square))
            else:
                self.board.set_last_move(None)
            self.board.set_best_move(record.best_move)
            self.board.set_secondary_arrow(
                record.move_uci if record.move_uci != record.best_move else None,
                "#ed9b4b",
            )
            eval_white = _to_white_cp(record.eval_before, _record_mover(record))
            self.evaluation_bar.set_score(eval_white)
            self.board.set_review_info(
                evaluation_cp=eval_white,
                classification=record.classification if self._classification_enabled else None,
                eval_loss=record.eval_loss,
            )
            self.position_label.setText(
                f"Ply {display_ply} (before {record.san}) • Green: best {record.best_move} • Orange: played {record.move_uci}"
            )
        else:
            self.session.go_to_ply(ply)
            board = self.session.board
            self.board.set_board(board)
            self.board.set_interactive(False)
            self.board.set_secondary_arrow(None)
            if ply > 0 and ply - 1 < len(self.session.records):
                mv = chess.Move.from_uci(self.session.records[ply - 1].move_uci)
                self.board.set_last_move((mv.from_square, mv.to_square))
            else:
                self.board.set_last_move(None)

            # Show engine best move arrow for the NEXT turn (legal on current board)
            next_record = self._records_by_ply.get(ply + 1)
            self.board.set_best_move(next_record.best_move if next_record is not None else None)

            if record is not None:
                eval_white = _to_white_cp(record.eval_after, _record_mover(record))
                self.evaluation_bar.set_score(eval_white)
                self.board.set_review_info(
                    evaluation_cp=eval_white,
                    classification=record.classification if self._classification_enabled else None,
                    eval_loss=record.eval_loss,
                )
            elif next_record is not None:
                eval_white = _to_white_cp(
                    next_record.eval_before, _record_mover(next_record)
                )
                self.evaluation_bar.set_score(eval_white)
                self.board.set_review_info()
            else:
                self.evaluation_bar.set_score(None)
                self.board.set_review_info()

            self.position_label.setText(f"Ply {ply} • {board.fen()}")

        self._update_explanation_and_variations(record)
        self._update_nav_buttons()
        self._refresh_review_arrows()

    def _review_engine_settings(self) -> EngineSettings:
        """Short, low-cost engine settings for on-demand arrow analysis."""
        return EngineSettings(
            depth=min(int(self.settings_repo.get("engine.depth", 12)), 10),
            movetime_ms=min(int(self.settings_repo.get("engine.movetime_ms", 1500)), 600),
            threads=int(self.settings_repo.get("engine.threads", 1)),
            hash_mb=int(self.settings_repo.get("engine.hash_mb", 16)),
            multipv=min(max(int(self.settings_repo.get("engine.multipv", 3)), 3), 5),
        )

    @staticmethod
    def _threat_fen_for(board: chess.variant.AtomicBoard) -> str | None:
        if board.is_game_over() or board.is_check():
            return None
        flipped = board.copy()
        flipped.turn = not board.turn
        flipped.ep_square = None
        return flipped.fen()

    def _lines_for_fen(self, fen: str) -> list[dict]:
        """Stored engine lines for the exact position ``fen`` (the move that starts there)."""
        for rec in self._records:
            if rec.position_fen == fen:
                try:
                    return json.loads(rec.variations_json) if rec.variations_json else []
                except json.JSONDecodeError:
                    return []
        return []

    def _refresh_review_arrows(self) -> None:
        board = self.board.board
        fen = board.fen()

        arrows: list[ArrowSpec] = []
        if self.show_pv_lines.isChecked():
            alphas = (225, 150, 100, 68, 48)
            widths = (6.0, 5.0, 4.3, 3.7, 3.2)
            for idx, var in enumerate(self._lines_for_fen(fen)[:5]):
                pv = var.get("pv") or []
                if not pv:
                    continue
                arrows.append(
                    ArrowSpec(
                        uci=pv[0],
                        color=None,
                        alpha=alphas[idx] if idx < len(alphas) else 48,
                        width=widths[idx] if idx < len(widths) else 3.0,
                    )
                )
        self.board.set_variation_arrows(arrows)

        if self.show_threat.isChecked():
            cached = self._threat_cache.get(fen)
            if cached is not None:
                self.board.set_threat_arrows(cached)
            else:
                self.board.set_threat_arrows([])
                self._request_review_threat(fen, board)
        else:
            self.board.set_threat_arrows([])

    def _request_review_threat(self, fen: str, board: chess.variant.AtomicBoard) -> None:
        # Phase 10K.2: central shutdown gate — reject new work when shutdown has started.
        if self._shutting_down:
            return
        if self.engine_path is None or self._threat_pending_fen == fen:
            return
        threat_fen = self._threat_fen_for(board)
        if threat_fen is None:
            self._threat_cache[fen] = []
            return
        # Cancel any in-flight threat search before starting a new one.
        self._threat_cancel.set()
        self._threat_cancel = threading.Event()
        self._threat_pending_fen = fen
        settings = self._review_engine_settings()
        engine_path = self.engine_path
        cancel_event = self._threat_cancel

        def run():
            with UCIEngine(engine_path) as engine:
                return engine.analyse(threat_fen, settings, cancel_event)

        worker = None

        def _release_threat_worker() -> None:
            """Release the worker reference once its search has finished.

            Phase 10K.4: ``is_running()`` must stop reporting a finished search,
            otherwise the application's drain loop could never complete.  The
            identity check guarantees a stale callback cannot clear a newer
            worker that has already replaced it.
            """
            nonlocal worker
            if worker is not None and self._threat_worker is worker:
                self._threat_worker = None

        def done(analysis) -> None:
            # Phase 10K.2/10K.4: the mandatory cleanup (clearing the pending
            # marker and releasing the worker) always runs; only the board's UI
            # update is suppressed once shutdown has started.
            self._threat_pending_fen = ""
            _release_threat_worker()
            alphas = (210, 145, 95, 65, 45)
            widths = (5.5, 4.6, 4.0, 3.4, 3.0)
            threat_arrows: list[ArrowSpec] = []
            for idx, line in enumerate(sorted(analysis.variations, key=lambda v: v.multipv)[:5]):
                if not line.pv:
                    continue
                threat_arrows.append(
                    ArrowSpec(
                        uci=line.pv[0],
                        color="#d9534f",
                        alpha=alphas[idx] if idx < len(alphas) else 45,
                        width=widths[idx] if idx < len(widths) else 3.0,
                    )
                )
            self._threat_cache[fen] = threat_arrows
            if (
                not self._shutting_down
                and self.board.board.fen() == fen
                and self.show_threat.isChecked()
            ):
                self.board.set_threat_arrows(threat_arrows)

        def failed(_message: str) -> None:
            self._threat_pending_fen = ""
            _release_threat_worker()

        worker = run_async(run, done, failed, context=self)
        self._threat_worker = worker

    def _on_arrow_options_changed(self, _checked: bool = False) -> None:
        if self._variation_is_active():
            return
        self._render_current_ply()

    def _update_explanation_and_variations(self, record: MoveAnalysisRecord | None) -> None:
        self.variations.clear()
        if record is None:
            self.compare_button.setEnabled(False)
            self.practice_button.setEnabled(False)
            self.explanation.setPlainText("Start position. Use > or click any move in the timeline to inspect analysis.")
            return

        is_error = record.classification in {"inaccuracy", "mistake", "blunder"}
        self.compare_button.setEnabled(True)
        # Chess.com games are engine analysis only: never offer classification-based practice.
        self.practice_button.setEnabled(is_error and self._classification_enabled)

        mover = _record_mover(record)
        before_white = _to_white_cp(record.eval_before, mover)
        after_white = _to_white_cp(record.eval_after, mover)
        explanation_text = self._explanations_by_ply.get(record.ply, record.explanation)

        best_san = record.best_move
        try:
            before_board = board_from_fen(record.position_fen)
            best_san = before_board.san(chess.Move.from_uci(record.best_move))
        except ValueError:
            pass

        if self._classification_enabled:
            badge_color = CLASSIFICATION_COLORS.get(record.classification, "#97a3b5")
            parts = [
                f"<div style='font-family: Segoe UI; line-height: 1.45;'>",
                f"<p><span style='background:{badge_color}; color:#11151d; padding:2px 8px; "
                f"border-radius:4px; font-weight:700;'>{html.escape(record.classification.upper())}</span> "
                f"&nbsp; <b>Ply {record.ply}</b> &nbsp;•&nbsp; Loss: <b>{record.eval_loss} cp</b></p>",
                f"<p><b>Played:</b> {html.escape(record.san or record.move_uci)} (<code>{html.escape(record.move_uci)}</code>) "
                f"&nbsp;&nbsp;|&nbsp;&nbsp; <b>Engine Best:</b> {html.escape(best_san)} (<code>{html.escape(record.best_move)}</code>)</p>",
                f"<p><b>White Eval:</b> {before_white / 100:+.2f} &rarr; {after_white / 100:+.2f}</p>",
            ]
            category_title = (
                record.mistake_category.replace("_", " ").title()
                if record.mistake_category
                else "Solid Atomic Move"
            )
            category_desc = _CATEGORY_DESCRIPTIONS.get(record.mistake_category or "", "")
            if record.mistake_category:
                parts.append(
                    f"<p style='color:#e8c55b;'><b>Category: {html.escape(category_title)}</b>"
                    + (f"<br><span style='color:#c7d0dd;'>{html.escape(category_desc)}</span>" if category_desc else "")
                    + "</p>"
                )
        else:
            # Classification disabled: engine analysis only, no classification labels.
            parts = [
                "<div style='font-family: Segoe UI; line-height: 1.45;'>",
                f"<p><b>Ply {record.ply}</b> &nbsp;•&nbsp; Loss: <b>{record.eval_loss} cp</b> "
                "<span style='color:#c7d0dd;'>(engine analysis only &mdash; classification disabled)</span></p>",
                f"<p><b>Played:</b> {html.escape(record.san or record.move_uci)} (<code>{html.escape(record.move_uci)}</code>) "
                f"&nbsp;&nbsp;|&nbsp;&nbsp; <b>Engine Best:</b> {html.escape(best_san)} (<code>{html.escape(record.best_move)}</code>)</p>",
                f"<p><b>White Eval:</b> {before_white / 100:+.2f} &rarr; {after_white / 100:+.2f}</p>",
            ]
        parts.append(f"<pre style='white-space:pre-wrap; font-family: Segoe UI;'>{html.escape(explanation_text)}</pre>")
        parts.append("</div>")
        self.explanation.setHtml("".join(parts))

        try:
            variations = json.loads(record.variations_json) if record.variations_json else []
        except json.JSONDecodeError:
            variations = []
        for var in variations:
            cp = int(var.get("score_white_cp", 0))
            pv = var.get("pv", [])
            mpv = var.get("multipv", 1)
            item = QListWidgetItem(f"#{mpv}  {cp / 100:+.2f}  {' '.join(pv)}")
            item.setData(Qt.ItemDataRole.UserRole, (record.position_fen, pv))
            self.variations.addItem(item)

    def _update_nav_buttons(self) -> None:
        total = self.session.move_count if self.session else 0
        self.start_button.setEnabled(self.session is not None and self._current_ply > 0)
        self.prev_button.setEnabled(self.session is not None and self._current_ply > 0)
        self.next_button.setEnabled(self.session is not None and self._current_ply < total)
        self.end_button.setEnabled(self.session is not None and self._current_ply < total)
        self.new_variation_button.setEnabled(self.session is not None)

    def _show_move(self, row: int, column: int) -> None:
        if row < 0:
            return
        if row < len(self._records):
            record = self._records[row]
            self._go_to_ply(record.ply)
        elif self.session is not None and row < self.session.move_count:
            self._go_to_ply(row + 1)

    def _toggle_compare_best_move(self, checked: bool) -> None:
        self._compare_best_move = checked
        if self._variation_is_active():
            return
        self._render_current_ply()

    def _flip_board(self) -> None:
        self.board.set_orientation(
            chess.BLACK if self.board.orientation == chess.WHITE else chess.WHITE
        )

    def _preview_variation(self, item: QListWidgetItem) -> None:
        data = item.data(Qt.ItemDataRole.UserRole)
        if not data:
            return
        fen, pv = data
        try:
            board = board_from_fen(fen)
            last_mv: tuple[chess.Square, chess.Square] | None = None
            for uci in pv:
                mv = chess.Move.from_uci(uci)
                if mv not in board.legal_moves:
                    break
                board.push(mv)
                last_mv = (mv.from_square, mv.to_square)
        except Exception:
            return
        self._preview_active = True
        self.exit_preview_button.setEnabled(True)
        self.board.set_board(board)
        self.board.set_last_move(last_mv)
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.position_label.setText(f"Previewing engine line: {' '.join(pv)}")

    def _exit_preview(self) -> None:
        self._preview_active = False
        self.exit_preview_button.setEnabled(False)
        self._render_current_ply()

    # -- manual variations -------------------------------------------------
    def _ensure_variation_tree(self) -> VariationTree | None:
        if self.session is None:
            return None
        if self.variation_tree is None or self.variation_tree.mainline is not self.session:
            self.variation_tree = VariationTree(self.session)
        return self.variation_tree

    def _variation_is_active(self) -> bool:
        return self.variation_tree is not None and self.variation_tree.is_variation_active()

    def _refresh_variation_selector(self) -> None:
        tree = self.variation_tree
        variations = tree.variations() if tree is not None else []
        active = tree.active_variation() if tree is not None else None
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

    def _leave_variation(self) -> bool:
        if not self._variation_is_active():
            return False
        self.variation_tree.return_to_mainline()
        self._refresh_variation_selector()
        return True

    def _new_review_variation(self) -> None:
        """Branch from the currently displayed position without editing the game."""
        tree = self._ensure_variation_tree()
        if tree is None:
            return
        tree.start_variation(base_ply=self._current_ply)
        self._after_variation_switch()

    def _on_variation_selected(self, index: int) -> None:
        tree = self.variation_tree
        if tree is None:
            return
        variation_id = self.variation_selector.itemData(index)
        if variation_id is None:
            tree.return_to_mainline()
        else:
            tree.select(variation_id)
        self._after_variation_switch()

    def _after_variation_switch(self) -> None:
        self._refresh_variation_selector()
        if self._variation_is_active():
            self._render_variation()
        else:
            self._go_to_ply(self._current_ply)

    def _render_variation(self) -> None:
        tree = self.variation_tree
        variation = tree.active_variation() if tree is not None else None
        if tree is None or variation is None:
            return
        self._preview_active = False
        self.exit_preview_button.setEnabled(False)
        session = variation.session
        board = session.board
        self.board.set_board(board)
        self.board.set_interactive(not board.is_game_over())
        self.board.set_best_move(None)
        self.board.set_secondary_arrow(None)
        self.board.set_variation_arrows([])
        self.board.set_threat_arrows([])
        self.board.set_review_info()
        self.variations.clear()
        if session.ply > 0:
            move = chess.Move.from_uci(session.records[session.ply - 1].move_uci)
            self.board.set_last_move((move.from_square, move.to_square))
        else:
            self.board.set_last_move(None)
        label = variation.label(tree.variations().index(variation) + 1)
        self.position_label.setText(f"{label} • {board.fen()}")
        self._update_nav_buttons()

    def _on_variation_move(self, uci: str) -> None:
        tree = self.variation_tree
        if tree is None or not tree.is_variation_active():
            return
        try:
            record = tree.play(uci)
        except AtomicRulesError as exc:
            QMessageBox.warning(self, "Illegal move", str(exc))
            tree.discard_active_if_empty()
            self._after_variation_switch()
            return
        if record.explosion_squares:
            self.board.show_explosion(record.explosion_squares)
        self._render_variation()

    def _practice_selected_mistake(self) -> None:
        record = self._records_by_ply.get(self._current_ply)
        if record is None:
            return
        difficulty = "hard" if record.eval_loss > 175 else "medium" if record.eval_loss > 75 else "easy"
        quiz_id = self.quizzes.create(
            mode="mistakes",
            difficulty=difficulty,
            source_move_id=record.id,
            position_fen=record.position_fen,
            best_move=record.best_move,
            played_move=record.move_uci,
            san=record.san,
            explanation=record.explanation,
            player_color="white" if record.ply % 2 == 1 else "black",
            engine_data=json.dumps({"variations": json.loads(record.variations_json)}) if record.variations_json else None,
            mistake_category=record.mistake_category,
        )
        quiz = self.quizzes.get(quiz_id)
        if quiz is not None:
            self.practice_requested.emit(quiz)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home, Qt.Key.Key_End):
            focus = QApplication.focusWidget()
            if isinstance(
                focus,
                (QLineEdit, QTextEdit, QComboBox, QAbstractSpinBox, QListWidget, QTableWidget),
            ):
                super().keyPressEvent(event)
                return
            if key == Qt.Key.Key_Left:
                self._go_to_ply(self._current_ply - 1)
            elif key == Qt.Key.Key_Right:
                self._go_to_ply(self._current_ply + 1)
            elif key == Qt.Key.Key_Home:
                self._go_to_ply(0)
            else:
                self._go_to_ply(self.session.move_count if self.session else 0)
            event.accept()
            return
        super().keyPressEvent(event)

    def _export_pgn(self) -> None:
        if self.session is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export Atomic Chess PGN", "reviewed-game.pgn", "PGN files (*.pgn)")
        if not path:
            return
        try:
            Path(path).write_text(export_session(self.session), encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Export failed", str(exc))

    def notify_shutdown(self) -> None:
        """Phase 10K.2: set the shutdown gate so no new workers can be launched."""
        self._shutting_down = True
        self.cancel_event.set()
        self._threat_cancel.set()

    def is_running(self) -> bool:
        """Return True if a worker is still running."""
        return self._worker is not None or self._threat_worker is not None

    def close(self) -> bool:
        self.cancel_event.set()
        return super().close()

    def closeEvent(self, event) -> None:
        self.cancel_event.set()
        super().closeEvent(event)
