from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.gui.layout_parts import page_root
from atomic_lab.gui.theme import CLASSIFICATION_COLORS
from atomic_lab.gui.wheel_safe import WheelSafeComboBox
from atomic_lab.gui.workers import run_async
from atomic_lab.review.pgn import PGNError, parse_pgn
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    MOVE_CLASSIFICATIONS,
    GameRecord,
    GameRepository,
    MoveAnalysisRecord,
    MoveRepository,
    QuizRepository,
    SettingsRepository,
)


class _MoveEditDialog(QDialog):
    """Edit the editable annotations of a single stored mistake record."""

    def __init__(self, record: MoveAnalysisRecord, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Edit mistake — game {record.game_id}, ply {record.ply}")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.classification = QComboBox()
        self.classification.addItems(list(MOVE_CLASSIFICATIONS))
        if record.classification in MOVE_CLASSIFICATIONS:
            self.classification.setCurrentText(record.classification)
        self.category = QLineEdit(record.mistake_category or "")
        self.category.setPlaceholderText("e.g. hanging piece, missed mate")
        self.explanation = QPlainTextEdit(record.explanation or "")
        self.explanation.setMinimumHeight(170)
        form.addRow("Classification", self.classification)
        form.addRow("Category", self.category)
        form.addRow("Explanation", self.explanation)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> dict[str, str]:
        return {
            "classification": self.classification.currentText(),
            "mistake_category": self.category.text(),
            "explanation": self.explanation.toPlainText(),
        }


class _GameEditDialog(QDialog):
    """Edit a stored game's metadata and PGN, validating the PGN before saving."""

    def __init__(self, game: GameRecord, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Edit game {game.id}")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.white = QLineEdit(game.white)
        self.black = QLineEdit(game.black)
        self.result = QComboBox()
        self.result.addItems(["1-0", "0-1", "1/2-1/2", "*"])
        if game.result in ("1-0", "0-1", "1/2-1/2", "*"):
            self.result.setCurrentText(game.result)
        self.pgn = QPlainTextEdit(game.pgn)
        self.pgn.setMinimumHeight(240)
        form.addRow("White", self.white)
        form.addRow("Black", self.black)
        form.addRow("Result", self.result)
        form.addRow("PGN", self.pgn)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self) -> None:
        # Validate the edited PGN before closing, so a corrupt game is never saved.
        try:
            parse_pgn(self.pgn.toPlainText())
        except (PGNError, ValueError) as exc:
            QMessageBox.warning(self, "Invalid PGN", f"The PGN could not be parsed:\n\n{exc}")
            return
        super().accept()

    def values(self) -> dict[str, str]:
        return {
            "white": self.white.text(),
            "black": self.black.text(),
            "result": self.result.currentText(),
            "pgn": self.pgn.toPlainText(),
        }


class DatabasePage(QWidget):
    accounts_updated = Signal()
    database_cleared = Signal()
    database_updated = Signal()

    def __init__(
        self,
        database: Database,
        parent: QWidget | None = None,
        *,
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)
        self.database = database
        self.repository = MoveRepository(database)
        self.games = GameRepository(database)
        self.quizzes = QuizRepository(database)
        self.settings_repo = SettingsRepository(database)
        self._records: list[MoveAnalysisRecord] = []
        self._loaded = False
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.refresh)
        self._build_ui()
        self._load_accounts()
        if not defer_initial_load:
            self.refresh()

    def ensure_loaded(self) -> None:
        """Load the mistake listing once, on first visit (see :meth:`refresh`)."""
        if not self._loaded:
            self.refresh()

    def _build_ui(self) -> None:
        root = page_root(self)
        title = QLabel("Mistake Database")
        title.setObjectName("Title")
        root.addWidget(title)

        accounts_row = QHBoxLayout()
        self.lichess_account_edit = QLineEdit()
        self.lichess_account_edit.setPlaceholderText("Main Lichess username")
        self.chesscom_account_edit = QLineEdit()
        self.chesscom_account_edit.setPlaceholderText("Main Chess.com username")
        self.save_accounts_button = QPushButton("Link accounts")
        self.clear_db_button = QPushButton("Clear database…")
        accounts_row.addWidget(QLabel("My Lichess"))
        accounts_row.addWidget(self.lichess_account_edit, 1)
        accounts_row.addWidget(QLabel("My Chess.com"))
        accounts_row.addWidget(self.chesscom_account_edit, 1)
        accounts_row.addWidget(self.save_accounts_button)
        accounts_row.addWidget(self.clear_db_button)
        root.addLayout(accounts_row)

        filters = QHBoxLayout()
        self.scope = WheelSafeComboBox()
        self.scope.addItem("All mistakes", None)
        self.scope.addItem("My mistakes (linked accounts)", 1)
        self.scope.addItem("Other players' mistakes", 0)
        self.player_filter = WheelSafeComboBox()
        self.player_filter.addItem("All players")
        self.classification = WheelSafeComboBox()
        self.classification.addItems(["All classifications", *MOVE_CLASSIFICATIONS])
        self.category = WheelSafeComboBox()
        self.category.addItem("All categories")
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search move / player / FEN…")
        self.refresh_button = QPushButton("Refresh")
        filters.addWidget(QLabel("Database"))
        filters.addWidget(self.scope)
        filters.addWidget(QLabel("Player"))
        filters.addWidget(self.player_filter)
        filters.addWidget(QLabel("Class"))
        filters.addWidget(self.classification)
        filters.addWidget(QLabel("Category"))
        filters.addWidget(self.category)
        filters.addWidget(self.search_edit, 1)
        filters.addWidget(self.refresh_button)
        root.addLayout(filters)

        actions = QHBoxLayout()
        self.edit_move_button = QPushButton("Edit mistake…")
        self.edit_game_button = QPushButton("Edit game…")
        self.delete_move_button = QPushButton("Delete mistake…")
        self.delete_game_button = QPushButton("Delete game…")
        actions.addWidget(self.edit_move_button)
        actions.addWidget(self.edit_game_button)
        actions.addWidget(self.delete_move_button)
        actions.addWidget(self.delete_game_button)
        actions.addStretch(1)
        root.addLayout(actions)

        self.recurring = QLabel("Recurring weaknesses: none yet")
        self.recurring.setObjectName("Muted")
        self.recurring.setWordWrap(True)
        root.addWidget(self.recurring)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(
            ["Game", "Ply", "Move", "Best", "Loss", "Class", "Category", "Player", "Source"]
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        splitter.addWidget(self.table)
        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        splitter.addWidget(self.detail)
        splitter.setSizes([780, 400])
        root.addWidget(splitter, 1)

        self.save_accounts_button.clicked.connect(self._save_accounts)
        self.clear_db_button.clicked.connect(self._clear_database)
        self.refresh_button.clicked.connect(self.refresh)
        self.scope.currentIndexChanged.connect(self.refresh)
        self.player_filter.currentIndexChanged.connect(self.refresh)
        self.classification.currentIndexChanged.connect(self.refresh)
        self.category.currentIndexChanged.connect(self.refresh)
        self.search_edit.textChanged.connect(self._search_timer.start)
        self.table.cellClicked.connect(self._show_detail)
        self.edit_move_button.clicked.connect(self._edit_move)
        self.edit_game_button.clicked.connect(self._edit_game)
        self.delete_move_button.clicked.connect(self._delete_move)
        self.delete_game_button.clicked.connect(self._delete_game)

    def _load_accounts(self) -> None:
        lichess_user, chesscom_user = self.settings_repo.main_accounts()
        self.lichess_account_edit.setText(lichess_user)
        self.chesscom_account_edit.setText(chesscom_user)

    def _save_accounts(self) -> None:
        lichess_user = self.lichess_account_edit.text().strip()
        chesscom_user = self.chesscom_account_edit.text().strip()
        self.settings_repo.set("player.lichess_username", lichess_user)
        self.settings_repo.set("player.chesscom_username", chesscom_user)
        updated = self.repository.reclassify_player_accounts(lichess_user, chesscom_user)
        self.refresh()
        self.accounts_updated.emit()
        self.database_updated.emit()
        QMessageBox.information(
            self,
            "Accounts linked",
            f"Saved main accounts (Lichess: '{lichess_user or '—'}', Chess.com: '{chesscom_user or '—'}').\n"
            f"Reclassified {updated} analyzed move(s).",
        )

    def _clear_database(self) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("Clear Database — Warning")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(
            "Warning: Clearing the database permanently deletes stored records and cannot be undone.\n\n"
            "Choose what to clear:"
        )
        mistakes_btn = box.addButton("Clear Mistakes & Quizzes only", QMessageBox.ButtonRole.AcceptRole)
        all_btn = box.addButton("Clear ENTIRE Database (incl. Imported Games)", QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked == mistakes_btn:
            task = self.database.clear_mistakes_data
        elif clicked == all_btn:
            task = self.database.clear_all_data
        else:
            return
        # A reset cancels cancellable maintenance and waits for in-flight writers,
        # so it can take a while. Run it on a worker so the GUI thread never
        # blocks behind the maintenance lease; show an explicit busy state and
        # re-enable once persistence is confirmed.
        self._set_busy(True)
        run_async(task, self._on_clear_done, self._on_clear_failed, context=self)

    def _set_busy(self, busy: bool) -> None:
        self.clear_db_button.setEnabled(not busy)
        self.detail.setPlainText("Clearing database…" if busy else "")

    def _on_clear_done(self, _result: object) -> None:
        self._set_busy(False)
        self.detail.clear()
        self.refresh()
        self.database_cleared.emit()

    def _on_clear_failed(self, message: str) -> None:
        self._set_busy(False)
        QMessageBox.warning(
            self,
            "Clear database failed",
            f"The database could not be cleared:\n\n{message}",
        )

    def refresh(self) -> None:
        self._loaded = True
        self._load_accounts()
        scope_value = self.scope.currentData()
        player_text = self.player_filter.currentText()
        classification = self.classification.currentText()
        category = self.category.currentText()

        records = self.repository.search(
            limit=500,
            classification=None if classification.startswith("All") else classification,
            category=None if category.startswith("All") else category,
            is_main_player=scope_value,
            player_username=None if player_text.startswith("All") else player_text,
            text=self.search_edit.text(),
        )
        self._records = records
        self.table.setRowCount(0)
        for row, record in enumerate(records):
            self.table.insertRow(row)
            scope_tag = " [Me]" if record.is_main_player else ""
            values = [
                str(record.game_id),
                str(record.ply),
                record.move_uci,
                record.best_move,
                str(record.eval_loss),
                record.classification,
                record.mistake_category or "—",
                f"{record.player_username or '—'}{scope_tag}",
                record.account_source or "—",
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 5:
                    color = CLASSIFICATION_COLORS.get(record.classification, "#e6eaf0")
                    item.setForeground(QColor(color))
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()

        # Refresh player & category dropdowns without retriggering refresh
        players = self.repository.distinct_mistake_players(is_main_player=scope_value)
        self.player_filter.blockSignals(True)
        self.player_filter.clear()
        self.player_filter.addItem("All players")
        self.player_filter.addItems(players)
        if player_text in players:
            self.player_filter.setCurrentText(player_text)
        self.player_filter.blockSignals(False)

        categories = sorted({record.mistake_category for record in records if record.mistake_category})
        current = self.category.currentText()
        self.category.blockSignals(True)
        self.category.clear()
        self.category.addItem("All categories")
        self.category.addItems(categories)
        if current in categories:
            self.category.setCurrentText(current)
        self.category.blockSignals(False)

        recurring = self.repository.recurring_categories(min_count=2, is_main_player=scope_value)
        quiz_weak = [item for item in self.quizzes.recurring_quiz_mistakes(min_attempts=1) if item.mistakes > 0]
        parts: list[str] = []
        if recurring:
            parts.append("Games: " + ", ".join(f"{item.category} ({item.count})" for item in recurring))
        if quiz_weak:
            parts.append(
                "Quizzes: " + ", ".join(f"{item.category} ({item.mistakes} missed / {item.attempts})" for item in quiz_weak)
            )
        self.recurring.setText("Recurring weaknesses: " + ("  •  ".join(parts) if parts else "none yet"))

        self._update_action_state()

    def _selected_record(self) -> MoveAnalysisRecord | None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._records):
            return None
        return self._records[row]

    def _update_action_state(self) -> None:
        has_selection = self._selected_record() is not None
        for button in (
            self.edit_move_button,
            self.edit_game_button,
            self.delete_move_button,
            self.delete_game_button,
        ):
            button.setEnabled(has_selection)

    def _show_detail(self, row: int, column: int) -> None:
        self._update_action_state()
        if row < 0 or row >= len(self._records):
            return
        record = self._records[row]
        owner = "Main player" if record.is_main_player else "Other player"
        self.detail.setPlainText(
            f"Player: {record.player_username or '—'} ({owner}, {record.account_source or 'local'})\n"
            f"Position: {record.position_fen}\n"
            f"Played: {record.move_uci} ({record.san})\n"
            f"Engine best: {record.best_move}\n"
            f"Evaluation: {record.eval_before} → {record.eval_after} cp\n"
            f"Loss: {record.eval_loss} cp\n"
            f"Classification: {record.classification}\n"
            f"Category: {record.mistake_category or 'none'}\n\n"
            f"{record.explanation}"
        )

    def _edit_move(self) -> None:
        record = self._selected_record()
        if record is None:
            QMessageBox.information(self, "No selection", "Select a mistake row first.")
            return
        dialog = _MoveEditDialog(record, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.values()
        try:
            updated = self.repository.update_annotations(
                record.id,
                classification=values["classification"],
                mistake_category=values["mistake_category"],
                explanation=values["explanation"],
            )
        except Exception as exc:  # invalid field / DB error — nothing was persisted
            QMessageBox.critical(self, "Update failed", str(exc))
            return
        if not updated:
            QMessageBox.warning(self, "Update failed", "The record no longer exists.")
            return
        self.refresh()
        self.database_updated.emit()
        QMessageBox.information(self, "Saved", "Mistake updated.")

    def _edit_game(self) -> None:
        record = self._selected_record()
        if record is None:
            QMessageBox.information(self, "No selection", "Select a mistake row first.")
            return
        game = self.games.get(record.game_id)
        if game is None:
            QMessageBox.warning(self, "Game not found", f"Game {record.game_id} no longer exists.")
            self.refresh()
            return
        dialog = _GameEditDialog(game, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.values()
        try:
            updated = self.games.update(
                game.id,
                white=values["white"],
                black=values["black"],
                result=values["result"],
                pgn=values["pgn"],
            )
        except Exception as exc:
            QMessageBox.critical(self, "Update failed", str(exc))
            return
        if not updated:
            QMessageBox.warning(self, "Update failed", "The game no longer exists.")
            return
        self.refresh()
        self.database_updated.emit()
        QMessageBox.information(self, "Saved", "Game updated.")

    def _confirm(self, title: str, text: str) -> bool:
        """Explicit yes/no confirmation; defaults to Cancel so nothing is lost by accident."""
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(text)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _delete_move(self) -> None:
        record = self._selected_record()
        if record is None:
            QMessageBox.information(self, "No selection", "Select a mistake row first.")
            return
        if not self._confirm(
            "Delete mistake",
            "Delete this mistake record?\n\n"
            f"Game {record.game_id}, ply {record.ply}: {record.move_uci} ({record.classification})\n\n"
            "This cannot be undone.",
        ):
            return
        try:
            removed = self.repository.delete(record.id)
        except Exception as exc:
            QMessageBox.critical(self, "Delete failed", str(exc))
            return
        if not removed:
            QMessageBox.warning(self, "Delete failed", "The record no longer exists.")
        self.detail.clear()
        self.refresh()
        self.database_updated.emit()

    def _delete_game(self) -> None:
        record = self._selected_record()
        if record is None:
            QMessageBox.information(self, "No selection", "Select a mistake row first.")
            return
        if not self._confirm(
            "Delete game",
            f"Delete game {record.game_id} and all of its analyzed moves?\n\n"
            "This also removes the game's stored mistakes and cannot be undone.",
        ):
            return
        try:
            self.games.delete(record.game_id)
        except Exception as exc:
            QMessageBox.critical(self, "Delete failed", str(exc))
            return
        self.detail.clear()
        self.refresh()
        self.database_updated.emit()
