from __future__ import annotations

import time

import chess
import chess.pgn
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QLineEdit, QMessageBox

import atomic_lab.gui.app as app_module
from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.home_page import (
    AccuracyChart,
    FocusTimerPanel,
    HomeDashboardPage,
    StatTile,
)
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    GameRepository,
    ImportRepository,
    MoveRepository,
    QuizRepository,
    SettingsRepository,
)


def _add_analyzed_game(database: Database, classification: str = "blunder") -> tuple[int, int]:
    game = chess.pgn.Game()
    game.headers["Event"] = "Dashboard test"
    game.headers["White"] = "White Player"
    game.headers["Black"] = "Black Player"
    game.headers["Result"] = "*"
    game.add_variation(chess.Move.from_uci("e2e4"))
    pgn = str(game)
    game_id = GameRepository(database).create(
        "White Player",
        "Black Player",
        "*",
        chess.STARTING_FEN,
        pgn,
        "dashboard_test",
    )
    move_id = MoveRepository(database).add(
        game_id,
        1,
        chess.STARTING_FEN,
        "e2e4",
        "e4",
        "d2d4",
        30,
        -220,
        250,
        [{"multipv": 1, "score_white_cp": 30, "pv": ["d2d4"]}],
        "Test analysis record",
        classification,
        "missed_atomic_tactic",
    )
    return game_id, move_id


def test_home_is_personalized_and_profile_saves_locally(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-profile.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)

        assert window.page_stack.currentWidget() is window.home_page
        assert window.home_page.welcome_title.text() == "Welcome!"
        assert not window.home_page.name_input.isHidden()
        window.home_page.name_input.setText("slowkaro")
        window.home_page.save_name_button.click()

        assert SettingsRepository(database).get("profile.display_name") == "slowkaro"
        assert window.home_page.welcome_title.text() == "Welcome, slowkaro!"
        assert window.settings_page.display_name.text() == "slowkaro"

        window.navigation.setCurrentRow(window.navigation_rows["settings"])
        window.settings_page.display_name.setText("Atomic Player")
        window.settings_page.save_profile_button.click()
        assert SettingsRepository(database).get("profile.display_name") == "Atomic Player"
        assert window.home_page.welcome_title.text() == "Welcome, Atomic Player!"
        window.close()

        returning_window = MainWindow(database, engine_path=None)
        qtbot.addWidget(returning_window)
        assert returning_window.home_page.welcome_title.text() == "Welcome back, Atomic Player!"


def test_application_launches_home_without_acknowledgment_modal(monkeypatch, tmp_path) -> None:
    calls = {}

    class FakeApplication:
        def __init__(self, _args) -> None:
            pass

        def setStyle(self, _style: str) -> None:
            pass

        def exec(self) -> int:
            return 0

    class FakeDatabase:
        def __init__(self, path) -> None:
            calls["database_path"] = path

        def migrate(self) -> None:
            calls["migrated"] = True

        def close(self) -> None:
            calls["closed"] = True

    class FakeWindow:
        def __init__(self, database, engine, **kwargs) -> None:
            calls["window_args"] = (database, engine)
            calls["window_kwargs"] = kwargs

        def show(self) -> None:
            calls["shown"] = True

    monkeypatch.setattr(app_module, "QApplication", FakeApplication)
    monkeypatch.setattr(app_module, "load_application_fonts", lambda: None)
    monkeypatch.setattr(app_module, "Database", FakeDatabase)
    monkeypatch.setattr(app_module, "find_engine", lambda: None)
    monkeypatch.setattr(app_module, "MainWindow", FakeWindow)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    assert app_module.main() == 0
    assert calls["migrated"] is True
    assert calls["shown"] is True
    assert calls["closed"] is True


def test_dashboard_shows_only_real_empty_data(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-empty.db") as database:
        database.migrate()
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)

        assert page.stat_values["rating"].text() == "—"
        assert page.stat_values["quiz_accuracy"].text() == "—"
        assert page.stat_values["games"].text() == "0"
        assert page.stat_values["streak"].text() == "0"
        assert all(value.text() == "0" for value in page.legend_values.values())
        assert page.accuracy_chart.points == []
        assert page.recent_body.itemAt(0).widget().text().startswith("No analyzed mistakes")


def test_dashboard_refreshes_real_mistakes_and_opens_exact_game_position(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-data.db") as database:
        database.migrate()
        game_id, _move_id = _add_analyzed_game(database, "blunder")
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)

        assert page.stat_values["games"].text() == "1"
        assert page.legend_values["blunder"].text() == "1 (100%)"
        assert page.donut.counts["blunder"] == 1
        row = page.recent_body.itemAt(0).widget()
        assert row is not None
        with qtbot.waitSignal(page.mistake_open_requested, timeout=1000) as signal:
            row.click()
        assert signal.args == [game_id, 1]


def test_accuracy_trend_uses_stored_quiz_attempts(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-accuracy.db") as database:
        database.migrate()
        quizzes = QuizRepository(database)
        quiz_id = quizzes.create(
            "review",
            "easy",
            None,
            chess.STARTING_FEN,
            "e2e4",
            "d2d4",
            "test position",
        )
        quizzes.record_attempt(quiz_id, "e2e4", True, 10)
        quizzes.record_attempt(quiz_id, "d2d4", False, 0)

        page = HomeDashboardPage(database)
        qtbot.addWidget(page)
        assert page.stat_values["quiz_accuracy"].text() == "50%"
        assert len(page.accuracy_chart.points) == 1
        assert page.accuracy_chart.points[0][1] == 50.0


def test_home_quick_actions_and_suggestions_route_to_existing_pages(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-actions.db") as database:
        database.migrate()
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)

        for destination, button in page.quick_action_buttons.items():
            with qtbot.waitSignal(page.navigate_requested, timeout=1000) as signal:
                button.click()
            assert signal.args == [destination]

        suggestion_buttons = page.suggestions_panel.findChildren(type(page.save_name_button), "SuggestionAction")
        assert len(suggestion_buttons) == 3
        expected = ["training", "database", "explore"]
        for button, destination in zip(suggestion_buttons, expected, strict=True):
            with qtbot.waitSignal(page.navigate_requested, timeout=1000) as signal:
                button.click()
            assert signal.args == [destination]


def test_dashboard_clock_updates_from_local_time(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-clock.db") as database:
        database.migrate()
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)
        initial = page.clock_card.time_label.text()
        qtbot.waitUntil(lambda: page.clock_card.time_label.text() != initial, timeout=2500)
        assert page.clock_card.date_label.text()


def test_focus_timer_adjusts_pauses_resets_and_notifies(qtbot, monkeypatch) -> None:
    panel = FocusTimerPanel()
    qtbot.addWidget(panel)
    assert panel.display.text() == "00:10:00"

    panel.plus_button.click()
    assert panel.display.text() == "00:11:00"
    panel.minus_button.click()
    assert panel.display.text() == "00:10:00"

    panel.start()
    panel.start()
    assert panel.timer.isActive()
    panel.stop()
    assert not panel.timer.isActive()
    panel.start()

    notified = {}
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notified.setdefault("shown", True))
    panel._deadline = time.monotonic() - 1
    panel._tick()
    assert not panel.timer.isActive()
    assert panel.display.text() == "00:00:00"
    assert notified["shown"] is True

    panel.reset()
    assert panel.display.text() == "00:10:00"


def test_dashboard_reflows_without_horizontal_overflow(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-responsive.db") as database:
        database.migrate()
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)
        page.show()

        page.resize(700, 480)
        qtbot.wait(30)
        assert all(page.dashboard_grid.getItemPosition(i)[1] == 0
                   for i in range(page.dashboard_grid.count()))
        assert page.scroll.horizontalScrollBarPolicy().name == "ScrollBarAlwaysOff"

        page.resize(900, 580)
        qtbot.wait(30)
        assert page.dashboard_grid.getItemPosition(0)[3] == 2

        page.resize(1200, 680)
        qtbot.wait(30)
        assert page.dashboard_grid.count() == 3
        assert all(column.layout().count() == 2 for column in page.dashboard_columns)


def test_dashboard_mistake_action_opens_review_at_exact_position(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "home-open-game.db") as database:
        database.migrate()
        game_id, _move_id = _add_analyzed_game(database)
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        opened = {}
        monkeypatch.setattr(
            window.review_page,
            "open_game_at_ply",
            lambda game, ply: opened.update(game_id=game, ply=ply) or True,
        )
        window.home_page.refresh_data()
        row = window.home_page.recent_body.itemAt(0).widget()
        row.click()

        assert opened == {"game_id": game_id, "ply": 1}
        assert window.page_stack.currentWidget() is window.review_page


def test_home_actions_navigate_to_their_real_pages(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-navigation.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        targets = {
            "training": window.training_page,
            "analysis": window.analysis_page,
            "explore": window.explore_page,
            "review": window.review_page,
        }
        for destination, button in window.home_page.quick_action_buttons.items():
            window._navigate("home")
            button.click()
            assert window.page_stack.currentWidget() is targets[destination]

        assert "Atomic Explorer is coming soon" in window.explore_page.findChild(
            type(window.home_page.welcome_title), "ExploreHeadline"
        ).text()


def _add_multi_ply_analyzed_game(database: Database, blunder_ply: int = 3) -> int:
    """Create a three-move game (1.e4 e5 2.Nf3) whose final ply is a blunder."""
    game = chess.pgn.Game()
    game.headers["White"] = "slowkaro"
    game.headers["Black"] = "Rival"
    game.headers["Result"] = "*"
    board = chess.Board()
    node = game
    for uci in ("e2e4", "e7e5", "g1f3"):
        move = chess.Move.from_uci(uci)
        node = node.add_variation(move)
        board.push(move)
    pgn = str(game)
    game_id = GameRepository(database).create(
        "slowkaro", "Rival", "*", chess.STARTING_FEN, pgn, "dashboard_test"
    )
    moves = MoveRepository(database)
    board = chess.Board()
    for ply, uci in enumerate(("e2e4", "e7e5", "g1f3"), start=1):
        fen = board.fen()
        move = chess.Move.from_uci(uci)
        san = board.san(move)
        board.push(move)
        classification = "blunder" if ply == blunder_ply else "best"
        moves.add(
            game_id, ply, fen, uci, san, "a2a3", 20, -200 if ply == blunder_ply else 20,
            220 if ply == blunder_ply else 0,
            [{"multipv": 1, "score_white_cp": 20, "pv": ["a2a3"]}],
            "Test analysis record", classification, "missed_atomic_tactic",
        )
    return game_id


def test_dashboard_recent_mistake_shows_real_opponent_elo_date_and_reference(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-recent.db") as database:
        database.migrate()
        game_id, _move_id = _add_analyzed_game(database)
        imports = ImportRepository(database)
        job_id = imports.create_job("lichess", "slowkaro")
        imported_id = imports.add_game(
            job_id=job_id,
            source_kind="lichess",
            source_game_id="abc",
            white="slowkaro",
            black="Rival",
            result="*",
            variant="Atomic",
            played_at=None,
            pgn_hash="hash-1",
            white_elo="1500",
            black_elo="1600",
            date_played="2026.01.05",
        )
        imports.mark_game_analyzed(imported_id, game_id)

        page = HomeDashboardPage(database)
        qtbot.addWidget(page)
        row = page.recent_body.itemAt(0).widget()
        labels = " ".join(label.text() for label in row.findChildren(QLabel))
        assert "Blunder · 1. e4" in labels
        assert "vs Rival" in labels
        assert "(1600)" in labels
        assert "2026-01-05" in labels
        assert "Ply 1" in labels


def test_dashboard_statistics_tiles_are_read_only(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-readonly.db") as database:
        database.migrate()
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)

        assert all(isinstance(label, QLabel) for label in page.stat_values.values())
        assert page.stats_panel.findChildren(QLineEdit) == []
        assert page.recent_panel.findChildren(QLineEdit) == []
        assert page.mistakes_panel.findChildren(QLineEdit) == []


def test_dashboard_counts_track_new_records(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-track.db") as database:
        database.migrate()
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)
        assert page.donut.counts == {"blunder": 0, "mistake": 0, "inaccuracy": 0}

        _add_analyzed_game(database, "inaccuracy")
        page.refresh_data()
        assert page.donut.counts["inaccuracy"] == 1

        _add_analyzed_game(database, "blunder")
        page.refresh_data()
        assert page.donut.counts["blunder"] == 1
        assert page.stat_values["games"].text() == "2"
        assert page.stat_values["streak"].text() == "1"


def test_dashboard_rating_comes_from_real_imported_metadata(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-rating.db") as database:
        database.migrate()
        SettingsRepository(database).set("player.lichess_username", "slowkaro")
        game_id, _move_id = _add_analyzed_game(database)
        imports = ImportRepository(database)
        job_id = imports.create_job("lichess", "slowkaro")
        imported_id = imports.add_game(
            job_id=job_id,
            source_kind="lichess",
            source_game_id="abc",
            white="slowkaro",
            black="Rival",
            result="*",
            variant="Atomic",
            played_at=None,
            pgn_hash="hash-1",
            white_elo="1842",
            black_elo="1750",
        )
        imports.mark_game_analyzed(imported_id, game_id)

        page = HomeDashboardPage(database)
        qtbot.addWidget(page)
        assert page.stat_values["rating"].text() == "1,842"
        assert "Lichess" in page.stat_notes["rating"].text()


def test_dashboard_suggestions_use_recurring_real_data(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-suggestions.db") as database:
        database.migrate()
        _add_analyzed_game(database, "blunder")
        _add_analyzed_game(database, "blunder")
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)

        assert "Missed atomic tactic" in page.suggestion_details["training"].text()
        assert "2 blunders" in page.suggestion_details["database"].text()


def test_dashboard_mistake_opens_full_original_game_at_exact_ply(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-full-game.db") as database:
        database.migrate()
        game_id = _add_multi_ply_analyzed_game(database, blunder_ply=3)
        original_pgn = GameRepository(database).get(game_id).pgn
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)

        window.home_page.refresh_data()
        row = window.home_page.recent_body.itemAt(0).widget()
        row.click()

        review = window.review_page
        assert window.page_stack.currentWidget() is review
        assert review._current_game_id == game_id
        assert review._current_ply == 3
        assert review.session is not None and review.session.move_count == 3
        assert GameRepository(database).get(game_id).pgn == original_pgn


def test_dashboard_missing_source_game_is_handled_safely(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "home-missing.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        warnings: list[tuple] = []
        monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))

        window._on_open_dashboard_mistake(9999, 5)

        assert warnings
        assert window.page_stack.currentWidget() is window.home_page


def test_accuracy_chart_range_only_slices_real_points(qtbot) -> None:
    chart = AccuracyChart()
    qtbot.addWidget(chart)
    real = [("2026-01-01", 40.0), ("2026-01-02", 55.0), ("2026-01-03", 62.5)]

    # A range selection narrows the view to the most recent real points.
    chart.set_points(real, limit=2)
    assert chart.points == real[-2:]
    # "All time" keeps every genuine data point untouched.
    chart.set_points(real, limit=0)
    assert chart.points == real
    # No synthesised points are ever added for missing days.
    assert len(chart.points) == len(real)


def test_accuracy_chart_date_labels_are_human_readable() -> None:
    assert AccuracyChart._date_label("2026-01-05") == "Jan 05"
    assert AccuracyChart._date_label("not-a-date") == "not-a-date"


def test_dashboard_accuracy_range_selector_uses_stored_history(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-range.db") as database:
        database.migrate()
        quizzes = QuizRepository(database)
        quiz_id = quizzes.create(
            "review", "easy", None, chess.STARTING_FEN, "e2e4", "d2d4", "test position"
        )
        quizzes.record_attempt(quiz_id, "e2e4", True, 10)
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)

        assert page.accuracy_range.count() == 4
        assert page.accuracy_range.currentData() == 7
        page.accuracy_range.setCurrentIndex(page.accuracy_range.findData(0))
        assert page.accuracy_chart.points == page._accuracy_points


def test_stat_tiles_open_read_only_statistics_view(qtbot, tmp_path) -> None:
    with Database(tmp_path / "home-tiles.db") as database:
        database.migrate()
        page = HomeDashboardPage(database)
        qtbot.addWidget(page)

        tile = page.stats_panel.findChild(StatTile)
        assert tile is not None
        assert tile.cursor().shape() == Qt.CursorShape.PointingHandCursor
        with qtbot.waitSignal(page.navigate_requested, timeout=1000) as signal:
            qtbot.mouseClick(tile, Qt.MouseButton.LeftButton, pos=tile.rect().center())
        assert signal.args == ["statistics"]
