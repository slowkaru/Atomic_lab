from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.gui.layout_parts import page_root, section_label
from atomic_lab.gui.workers import run_async
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    BreakdownEntry,
    CategoryAttemptStats,
    GamePerformance,
    PlayerRating,
    QuizRepository,
    StatisticsRepository,
    StatisticsSummary,
)

ALL_VARIANTS = "All variants"


@dataclass(frozen=True)
class _StatsData:
    """Immutable statistics snapshot collected off the Qt main thread."""

    performance: GamePerformance
    rating: PlayerRating | None
    summary: StatisticsSummary
    imported_games: int
    quiz_rows: tuple[CategoryAttemptStats, ...]


class StatisticsPage(QWidget):
    def __init__(
        self,
        database: Database,
        parent: QWidget | None = None,
        *,
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)
        self.database = database
        self.repository = StatisticsRepository(database)
        self.quizzes = QuizRepository(database)
        self._loading = False
        self._loaded = False
        self._build_ui()
        if not defer_initial_load:
            self.refresh()

    def ensure_loaded(self) -> None:
        """Kick off the first load once; no-op afterwards.

        Used by the main window when the page becomes visible so a million-game
        corpus never delays application startup.
        """
        if not self._loaded and not self._loading:
            self.refresh_async()

    def _build_ui(self) -> None:
        root = page_root(self)
        title = QLabel("Statistics")
        title.setObjectName("Title")
        root.addWidget(title)
        controls = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh")
        controls.addWidget(self.refresh_button)
        controls.addWidget(QLabel("Variant:"))
        self.variant_combo = QComboBox()
        self.variant_combo.addItem(ALL_VARIANTS)
        self.variant_combo.setMinimumWidth(140)
        controls.addWidget(self.variant_combo)
        controls.addStretch(1)
        root.addLayout(controls)

        self.summary_labels: dict[str, QLabel] = {}
        results_form = QFormLayout()
        for key, label in (
            ("result_player", "Player"),
            ("result_games", "Games (player)"),
            ("result_record", "Wins / losses / draws"),
            ("result_win_rate", "Win rate"),
            ("result_score", "Score"),
            ("result_white", "As White"),
            ("result_black", "As Black"),
            ("rating", "Latest rating"),
        ):
            value = QLabel("—")
            self.summary_labels[key] = value
            results_form.addRow(label, value)

        analysis_form = QFormLayout()
        for key, label in (
            ("total_games", "Analyzed games"),
            ("imported_games", "Imported games"),
            ("total_moves", "Analyzed moves"),
            ("mistakes", "Mistakes"),
            ("blunders", "Blunders"),
            ("average_accuracy", "Average accuracy"),
            ("improvement", "First-to-latest trend"),
        ):
            value = QLabel("—")
            self.summary_labels[key] = value
            analysis_form.addRow(label, value)

        # The two summary forms sit side by side so the page still fits the
        # enforced minimum window height without clipping.
        forms_row = QHBoxLayout()
        forms_row.addLayout(results_form, 1)
        forms_row.addLayout(analysis_form, 1)
        root.addLayout(forms_row)

        tabs = QTabWidget()

        breakdowns = QWidget()
        breakdowns_layout = QVBoxLayout(breakdowns)
        breakdown_splitter = QSplitter()
        breakdown_splitter.setChildrenCollapsible(False)
        self.platform_table = self._make_table(["Platform", "Games", "W", "L", "D"])
        breakdown_splitter.addWidget(self._table_panel("By platform", self.platform_table))
        self.opponent_table = self._make_table(["Opponent", "Games", "W", "L", "D"])
        breakdown_splitter.addWidget(self._table_panel("By opponent", self.opponent_table))
        self.period_table = self._make_table(["Period", "Games", "W", "L", "D"])
        breakdown_splitter.addWidget(self._table_panel("By month", self.period_table))
        breakdown_splitter.setSizes([300, 300, 300])
        breakdowns_layout.addWidget(breakdown_splitter)
        tabs.addTab(breakdowns, "Results")

        categories = QWidget()
        categories_layout = QVBoxLayout(categories)
        categories_layout.addWidget(section_label("Mistake categories"))
        self.category_table = QTableWidget(0, 2)
        self.category_table.setHorizontalHeaderLabels(["Category", "Count"])
        self.category_table.horizontalHeader().setStretchLastSection(True)
        categories_layout.addWidget(self.category_table)
        tabs.addTab(categories, "Mistakes")

        trends = QWidget()
        trends_layout = QVBoxLayout(trends)
        trends_layout.addWidget(section_label("Accuracy trend"))
        self.trend_table = QTableWidget(0, 2)
        self.trend_table.setHorizontalHeaderLabels(["Date", "Accuracy"])
        self.trend_table.horizontalHeader().setStretchLastSection(True)
        trends_layout.addWidget(self.trend_table)
        tabs.addTab(trends, "Accuracy trend")

        quiz_panel = QWidget()
        quiz_layout = QVBoxLayout(quiz_panel)
        quiz_layout.addWidget(section_label("Quiz recurring weaknesses"))
        self.quiz_table = QTableWidget(0, 4)
        self.quiz_table.setHorizontalHeaderLabels(["Category", "Attempts", "Mistakes", "Accuracy"])
        self.quiz_table.horizontalHeader().setStretchLastSection(True)
        quiz_layout.addWidget(self.quiz_table)
        tabs.addTab(quiz_panel, "Training")

        root.addWidget(tabs, 1)
        self.refresh_button.clicked.connect(self.refresh)
        self.variant_combo.currentIndexChanged.connect(self.refresh)

    def _make_table(self, headers: list[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.horizontalHeader().setStretchLastSection(True)
        return table

    def _table_panel(self, title: str, table: QTableWidget) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.addWidget(section_label(title))
        layout.addWidget(table)
        return panel

    def _selected_variant(self) -> str | None:
        current = self.variant_combo.currentText()
        return None if current == ALL_VARIANTS else current

    def refresh(self) -> None:
        """Synchronously load and display statistics.

        Kept synchronous for direct callers and tests; the main window uses
        :meth:`refresh_async` so heavy aggregations never block the UI.
        """
        self._apply_variants(self.repository.variant_options())
        self._apply(self._collect(self._selected_variant()))

    def refresh_async(self) -> None:
        """Load statistics on a background thread and apply them when ready."""
        if self._loading:
            return
        self._loading = True
        variant = self._selected_variant()
        run_async(
            lambda: (self.repository.variant_options(), self._collect(variant)),
            self._on_async_loaded,
            self._on_async_failed,
            context=self,
        )

    def _on_async_loaded(self, payload: object) -> None:
        self._loading = False
        self._loaded = True
        variants, data = payload  # type: ignore[misc]
        self._apply_variants(variants)
        self._apply(data)

    def _on_async_failed(self, _message: str) -> None:
        self._loading = False

    def _collect(self, variant: str | None) -> _StatsData:
        """Gather a statistics snapshot. Safe to run off the Qt main thread."""
        return _StatsData(
            performance=self.repository.game_performance(variant=variant),
            rating=self.repository.player_rating(),
            summary=self.repository.summary(),
            imported_games=self.repository.total_imported_games(),
            quiz_rows=tuple(self.quizzes.recurring_quiz_mistakes(min_attempts=1)),
        )

    def _apply_variants(self, variants) -> None:
        # Keep the variant filter in sync with the stored data without losing the
        # user's current selection.
        desired = self.variant_combo.currentText()
        self.variant_combo.blockSignals(True)
        self.variant_combo.clear()
        self.variant_combo.addItem(ALL_VARIANTS)
        self.variant_combo.addItems(list(variants))
        if desired and desired in variants:
            self.variant_combo.setCurrentText(desired)
        self.variant_combo.blockSignals(False)

    def _apply(self, data: _StatsData) -> None:
        performance = data.performance
        rating = data.rating

        if performance.configured and performance.username:
            player_text = performance.username
        else:
            player_text = "No account configured"
        overall = performance.overall
        self.summary_labels["result_player"].setText(player_text)
        self.summary_labels["result_games"].setText(str(overall.games))
        self.summary_labels["result_record"].setText(
            f"{overall.wins} / {overall.losses} / {overall.draws}"
        )
        self.summary_labels["result_win_rate"].setText(
            f"{overall.win_rate:.1f}%" if overall.games else "—"
        )
        self.summary_labels["result_score"].setText(
            f"{overall.score_percent:.1f}%" if overall.games else "—"
        )
        self.summary_labels["result_white"].setText(self._colour_text(performance.as_white))
        self.summary_labels["result_black"].setText(self._colour_text(performance.as_black))
        self.summary_labels["rating"].setText(
            f"{rating.rating} ({rating.source})" if rating is not None else "—"
        )

        summary = data.summary
        values = {
            "total_games": str(summary.total_games),
            "imported_games": str(data.imported_games),
            "total_moves": str(summary.total_moves),
            "mistakes": str(summary.mistakes),
            "blunders": str(summary.blunders),
            "average_accuracy": f"{summary.average_accuracy:.1f}%",
            "improvement": f"{summary.improvement:+.1f} percentage points",
        }
        for key, value in values.items():
            self.summary_labels[key].setText(value)

        self._fill_breakdown(self.platform_table, performance.by_platform, show_record=performance.configured)
        self._fill_breakdown(self.opponent_table, performance.by_opponent, show_record=True)
        self._fill_breakdown(self.period_table, performance.by_period, show_record=True)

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
        for row, item in enumerate(data.quiz_rows):
            self.quiz_table.insertRow(row)
            self.quiz_table.setItem(row, 0, QTableWidgetItem(item.category.replace("_", " ").title()))
            self.quiz_table.setItem(row, 1, QTableWidgetItem(str(item.attempts)))
            self.quiz_table.setItem(row, 2, QTableWidgetItem(str(item.mistakes)))
            self.quiz_table.setItem(row, 3, QTableWidgetItem(f"{item.accuracy:.1f}%"))
        self.quiz_table.resizeColumnsToContents()

    @staticmethod
    def _colour_text(tally) -> str:
        if not tally.games:
            return "—"
        return f"{tally.wins}-{tally.losses}-{tally.draws} ({tally.games} games)"

    def _fill_breakdown(
        self,
        table: QTableWidget,
        entries: tuple[BreakdownEntry, ...],
        *,
        show_record: bool,
    ) -> None:
        table.setRowCount(0)
        for row, entry in enumerate(entries):
            table.insertRow(row)
            table.setItem(row, 0, QTableWidgetItem(entry.label))
            table.setItem(row, 1, QTableWidgetItem(str(entry.tally.games)))
            table.setItem(row, 2, QTableWidgetItem(str(entry.tally.wins) if show_record else "—"))
            table.setItem(row, 3, QTableWidgetItem(str(entry.tally.losses) if show_record else "—"))
            table.setItem(row, 4, QTableWidgetItem(str(entry.tally.draws) if show_record else "—"))
        table.resizeColumnsToContents()
