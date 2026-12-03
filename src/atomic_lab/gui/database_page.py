from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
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
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import MoveRepository, QuizRepository, SettingsRepository


class DatabasePage(QWidget):
    accounts_updated = Signal()
    database_cleared = Signal()

    def __init__(self, database: Database, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.database = database
        self.repository = MoveRepository(database)
        self.quizzes = QuizRepository(database)
        self.settings_repo = SettingsRepository(database)
        self._build_ui()
        self._load_accounts()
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
        self.classification.addItems(["All classifications", "best", "good", "inaccuracy", "mistake", "blunder"])
        self.category = WheelSafeComboBox()
        self.category.addItem("All categories")
        self.refresh_button = QPushButton("Refresh")
        filters.addWidget(QLabel("Database"))
        filters.addWidget(self.scope)
        filters.addWidget(QLabel("Player"))
        filters.addWidget(self.player_filter)
        filters.addWidget(QLabel("Class"))
        filters.addWidget(self.classification)
        filters.addWidget(QLabel("Category"))
        filters.addWidget(self.category)
        filters.addWidget(self.refresh_button)
        filters.addStretch(1)
        root.addLayout(filters)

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
        self.table.cellClicked.connect(self._show_detail)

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
            self.database.clear_mistakes_data()
        elif clicked == all_btn:
            self.database.clear_all_data()
        else:
            return
        self.detail.clear()
        self.refresh()
        self.database_cleared.emit()

    def refresh(self) -> None:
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
        )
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

    def _show_detail(self, row: int, column: int) -> None:
        if row < 0 or row >= self.table.rowCount():
            return
        game_id = int(self.table.item(row, 0).text())
        ply = int(self.table.item(row, 1).text())
        records = self.repository.search(game_id=game_id, limit=1000)
        record = next((item for item in records if item.ply == ply), None)
        if record is None:
            return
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
