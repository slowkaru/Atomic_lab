from __future__ import annotations

from PySide6.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.gui.layout_parts import page_root, section_label
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import QuizRepository, StatisticsRepository


class StatisticsPage(QWidget):
    def __init__(self, database: Database, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.database = database
        self.repository = StatisticsRepository(database)
        self.quizzes = QuizRepository(database)
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        root = page_root(self)
        title = QLabel("Statistics")
        title.setObjectName("Title")
        root.addWidget(title)
        controls = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh")
        controls.addWidget(self.refresh_button)
        controls.addStretch(1)
        root.addLayout(controls)

        self.summary_labels: dict[str, QLabel] = {}
        form = QFormLayout()
        for key, label in (
            ("total_games", "Games"),
            ("total_moves", "Analyzed moves"),
            ("mistakes", "Mistakes"),
            ("blunders", "Blunders"),
            ("average_accuracy", "Average accuracy"),
            ("improvement", "First-to-latest trend"),
        ):
            value = QLabel("—")
            self.summary_labels[key] = value
            form.addRow(label, value)
        root.addLayout(form)

        splitter = QSplitter()
        splitter.setChildrenCollapsible(False)
        categories = QWidget()
        categories_layout = QVBoxLayout(categories)
        categories_layout.addWidget(section_label("Mistake categories"))
        self.category_table = QTableWidget(0, 2)
        self.category_table.setHorizontalHeaderLabels(["Category", "Count"])
        self.category_table.horizontalHeader().setStretchLastSection(True)
        categories_layout.addWidget(self.category_table)
        splitter.addWidget(categories)

        trends = QWidget()
        trends_layout = QVBoxLayout(trends)
        trends_layout.addWidget(section_label("Accuracy trend"))
        self.trend_table = QTableWidget(0, 2)
        self.trend_table.setHorizontalHeaderLabels(["Date", "Accuracy"])
        self.trend_table.horizontalHeader().setStretchLastSection(True)
        trends_layout.addWidget(self.trend_table)
        splitter.addWidget(trends)

        quiz_panel = QWidget()
        quiz_layout = QVBoxLayout(quiz_panel)
        quiz_layout.addWidget(section_label("Quiz recurring weaknesses"))
        self.quiz_table = QTableWidget(0, 4)
        self.quiz_table.setHorizontalHeaderLabels(["Category", "Attempts", "Mistakes", "Accuracy"])
        self.quiz_table.horizontalHeader().setStretchLastSection(True)
        quiz_layout.addWidget(self.quiz_table)
        splitter.addWidget(quiz_panel)

        splitter.setSizes([300, 300, 340])
        root.addWidget(splitter, 1)
        self.refresh_button.clicked.connect(self.refresh)

    def refresh(self) -> None:
        summary = self.repository.summary()
        values = {
            "total_games": str(summary.total_games),
            "total_moves": str(summary.total_moves),
            "mistakes": str(summary.mistakes),
            "blunders": str(summary.blunders),
            "average_accuracy": f"{summary.average_accuracy:.1f}%",
            "improvement": f"{summary.improvement:+.1f} percentage points",
        }
        for key, value in values.items():
            self.summary_labels[key].setText(value)

        self.category_table.setRowCount(0)
        for row, (category, count) in enumerate(summary.category_counts.items()):
            self.category_table.insertRow(row)
            self.category_table.setItem(row, 0, QTableWidgetItem(category))
            self.category_table.setItem(row, 1, QTableWidgetItem(str(count)))
        self.category_table.resizeColumnsToContents()

        self.trend_table.setRowCount(0)
        for row, point in enumerate(summary.accuracy_trend):
            self.trend_table.insertRow(row)
            self.trend_table.setItem(row, 0, QTableWidgetItem(point.date))
            self.trend_table.setItem(row, 1, QTableWidgetItem(f"{point.accuracy:.1f}%"))
        self.trend_table.resizeColumnsToContents()

        self.quiz_table.setRowCount(0)
        for row, item in enumerate(self.quizzes.recurring_quiz_mistakes(min_attempts=1)):
            self.quiz_table.insertRow(row)
            self.quiz_table.setItem(row, 0, QTableWidgetItem(item.category.replace("_", " ").title()))
            self.quiz_table.setItem(row, 1, QTableWidgetItem(str(item.attempts)))
            self.quiz_table.setItem(row, 2, QTableWidgetItem(str(item.mistakes)))
            self.quiz_table.setItem(row, 3, QTableWidgetItem(f"{item.accuracy:.1f}%"))
        self.quiz_table.resizeColumnsToContents()
