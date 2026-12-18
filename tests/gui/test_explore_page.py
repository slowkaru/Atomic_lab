from __future__ import annotations

import threading
from pathlib import Path

import chess
import chess.engine
import chess.variant
from PySide6.QtCore import QDate, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QProgressBar

from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import board_from_fen
from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.explore_page import ExplorePage
from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.database import Database
from atomic_lab.storage.explorer import ExplorerMoveStat
from atomic_lab.storage.repositories import ImportRepository


def _import_game(
    database: Database,
    result: str = "1-0",
    *,
    white: str = "Alice",
    black: str = "Bob",
    date: str = "2025.03.01",
    source_kind: str = "local_pgn",
    moves: tuple[str, ...] = ("e2e4", "e7e5", "g1f3"),
) -> str:
    session = GameSession()
    for move in moves:
        session.play(move)
    pgn = export_session(
        session,
        white=white,
        black=black,
        result=result,
        extra_headers={"Date": date, "Site": "test"},
    )
    repository = ImportRepository(database)
    job_id = repository.create_job(source_kind, "explore-test.pgn")
    stored, _ = store_pgn_text(
        pgn, repository, job_id=job_id, source_kind=source_kind
    )
    assert stored
    return pgn


def test_explorer_move_statistics_board_and_game_navigation(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-ui.db") as database:
        database.migrate()
        _import_game(database)
        expected_position = chess.variant.AtomicBoard()
        expected_position.push_uci("e2e4")
        page = ExplorePage(database)
        qtbot.addWidget(page)
        page.resize(1260, 820)
        page.show()
        qtbot.waitExposed(page)
        qtbot.waitUntil(
            lambda: page.move_table.rowCount() == 1
            and page.status_label.text().startswith("1 matching game"),
            timeout=5000,
        )

        assert page.board.isVisible()
        assert page.source_filter.findData("local_pgn") >= 0
        assert page.move_table.item(0, 0).text() == "e4"
        assert page.move_table.item(0, 1).text() == "1"
        assert page.games_table.horizontalHeaderItem(1).text() == "Result · date"
        assert page.games_table.cellWidget(0, 2).text() == "Open"
        rect = page.move_table.visualItemRect(page.move_table.item(0, 0))
        QTest.mouseClick(
            page.move_table.viewport(),
            Qt.MouseButton.LeftButton,
            pos=rect.center(),
        )
        qtbot.waitUntil(
            lambda: page.session.ply == 1
            and page.session.board.piece_at(chess.E4) is not None
            and page.move_table.rowCount() == 1
            and page.move_table.item(0, 0).text() == "e5",
            timeout=5000,
        )
        page.source_filter.setCurrentIndex(page.source_filter.findData("local_pgn"))
        qtbot.waitUntil(
            lambda: page.status_label.text().startswith("1 matching game"),
            timeout=5000,
        )

        game_rect = page.games_table.visualItemRect(page.games_table.item(0, 0))
        QTest.mouseDClick(
            page.games_table.viewport(),
            Qt.MouseButton.LeftButton,
            pos=game_rect.center(),
        )
        qtbot.waitUntil(
            lambda: page.session.ply == 1
            and page.session.fen() == expected_position.fen(),
            timeout=5000,
        )
        qtbot.waitUntil(
            lambda: database.connection.execute(
                "SELECT backfill_status FROM explorer_index_state WHERE id = 1"
            ).fetchone()[0]
            == "complete",
            timeout=5000,
        )
        page.close()


def test_explorer_history_controls_shortcuts_branching_and_statistics(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-history.db") as database:
        database.migrate()
        _import_game(database, moves=("e2e4", "e7e5", "g1f3", "b8c6"))
        page = ExplorePage(database)
        qtbot.addWidget(page)
        page.show()
        assert page.first_button.text() == "First"
        assert page.last_button.text() == "Last"
        assert page.undo_button.text() == "Undo"
        assert page.reset_button.text() == "Reset"
        qtbot.waitUntil(
            lambda: page._query_is_current and page.move_table.rowCount() == 1,
            timeout=5000,
        )

        assert not page.first_button.isEnabled()
        assert not page.previous_button.isEnabled()
        page._play_move("e2e4")
        qtbot.waitUntil(
            lambda: page._query_is_current
            and page.session.ply == 1
            and page.move_table.item(0, 0).text() == "e5",
            timeout=5000,
        )
        assert page.first_button.isEnabled()
        assert page.previous_button.isEnabled()
        assert page.next_button.isEnabled() is False
        assert page.last_button.isEnabled() is False

        page._play_move("e7e5")
        qtbot.waitUntil(
            lambda: page._query_is_current
            and page.session.ply == 2
            and page.move_table.item(0, 0).text() == "Nf3",
            timeout=5000,
        )
        page.board.setFocus()
        QTest.keyClick(page.board, Qt.Key.Key_Left)
        assert page.session.ply == 1
        qtbot.waitUntil(
            lambda: page._query_is_current
            and page.move_table.item(0, 0).text() == "e5",
            timeout=5000,
        )

        page.fen_edit.setFocus()
        cursor_before = page.fen_edit.cursorPosition()
        QTest.keyClick(page.fen_edit, Qt.Key.Key_Left)
        assert page.session.ply == 1
        assert page.fen_edit.cursorPosition() <= cursor_before

        page.next_button.click()
        assert page.session.ply == 2
        assert page.next_button.isEnabled() is False
        page._play_move("d2d4")
        assert page.session.ply == page.session.move_count == 3, (
            f"ply={page.session.ply}, move_count={page.session.move_count}, "
            f"fen={page.session.fen()}, status={page.status_label.text()}"
        )
        assert [record.move_uci for record in page.session.records] == [
            "e2e4",
            "e7e5",
            "d2d4",
        ]
        assert not page.next_button.isEnabled()
        assert not page.last_button.isEnabled()
        assert page.session.board.piece_at(chess.D4) == chess.Piece(chess.PAWN, chess.WHITE)
        page.first_button.click()
        assert page.session.ply == 0
        page.last_button.click()
        assert page.session.ply == 3
        page.close()


def test_explorer_ui_passes_player_source_result_date_and_variant_filters(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-filters.db") as database:
        database.migrate()
        _import_game(database)
        _import_game(
            database,
            result="0-1",
            white="Carol",
            date="2025.03.05",
            source_kind="lichess",
        )
        database.connection.execute(
            "UPDATE imported_games SET variant = 'Atomic Study' WHERE white = 'Carol'"
        )
        database.connection.execute(
            "UPDATE imported_games SET white_elo = '1832', black_elo = '1720' "
            "WHERE white = 'Carol'"
        )
        # Explorer reads through a separate read-only connection, so setup
        # writes made directly on the primary connection must be committed
        # before the page can observe them.
        database.connection.commit()
        page = ExplorePage(database)
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(
            lambda: page.games_table.rowCount() == 2
            and page.variant_filter.findData("Atomic Study") >= 0,
            timeout=5000,
        )

        page.player_filter.setText("Carol")
        page.source_filter.setCurrentIndex(page.source_filter.findData("lichess"))
        page.result_filter.setCurrentIndex(page.result_filter.findData("0-1"))
        page.variant_filter.setCurrentIndex(page.variant_filter.findData("Atomic Study"))
        page.date_from_enabled.setChecked(True)
        page.date_from_filter.setDate(QDate(2025, 3, 2))
        page.date_to_enabled.setChecked(True)
        page.date_to_filter.setDate(QDate(2025, 3, 6))
        qtbot.waitUntil(
            lambda: page.status_label.text().startswith("1 matching game")
            and page.games_table.rowCount() == 1,
            timeout=5000,
        )

        filters = page._filters()
        assert filters.player == "Carol"
        assert filters.source_kind == "lichess"
        assert filters.result == "0-1"
        assert filters.date_from == "2025-03-02"
        assert filters.date_to == "2025-03-06"
        assert filters.variant == "Atomic Study"
        assert page.opponent_filter.text() == ""
        assert page.games_count_label.text() == "1 matching game"

        page.date_to_filter.setDate(QDate(2025, 3, 4))
        qtbot.waitUntil(
            lambda: page.status_label.text().startswith("0 matching games")
            and page.games_table.rowCount() == 0,
            timeout=5000,
        )
        page.clear_filters_button.click()
        qtbot.waitUntil(
            lambda: page.status_label.text().startswith("2 matching games")
            and page.games_table.rowCount() == 2,
            timeout=5000,
        )
        assert page._filters().player == ""
        assert page._filters().date_from == ""
        assert page._filters().date_to == ""
        assert page._filters().variant == ""
        qtbot.waitUntil(
            lambda: page.games_table.rowCount() == 2
            and page.games_count_label.text() == "2 matching games",
            timeout=5000,
        )
        assert "1832" in page.games_table.item(1, 0).text()
        assert "1720" in page.games_table.item(1, 0).text()
        page.player_filter.setText("Alice")
        page.opponent_filter.setText("Bob")
        qtbot.waitUntil(
            lambda: page.status_label.text().startswith("1 matching game")
            and page.games_table.rowCount() == 1,
            timeout=5000,
        )
        assert page._filters().player == "Alice"
        assert page._filters().opponent == "Bob"
        page.player_filter.setText("Bob")
        page.opponent_filter.setText("Alice")
        qtbot.waitUntil(
            lambda: page.status_label.text().startswith("1 matching game")
            and page.games_table.rowCount() == 1,
            timeout=5000,
        )
        assert page._filters().player == "Bob"
        assert page._filters().opponent == "Alice"
        page.close()


def test_explorer_elo_controls_filter_clear_and_reject_invalid_ranges(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-elo-controls.db") as database:
        database.migrate()
        _import_game(database, white="Rated")
        _import_game(database, white="Unknown")
        database.connection.execute(
            "UPDATE imported_games SET white_elo = '1800', black_elo = '1700' "
            "WHERE white = 'Rated'"
        )
        database.connection.execute(
            "UPDATE imported_games SET white_elo = '?', black_elo = '-1' "
            "WHERE white = 'Unknown'"
        )
        database.connection.commit()
        page = ExplorePage(database)
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(
            lambda: page._query_is_current and page.games_table.rowCount() == 2,
            timeout=5000,
        )

        assert page.min_elo_filter.text() == ""
        assert page.max_elo_filter.text() == ""
        assert page.elo_scope_filter.currentData() == "either"
        page.min_elo_filter.setText("1800")
        page.max_elo_filter.setText("1800")
        page.elo_scope_filter.setCurrentIndex(page.elo_scope_filter.findData("white"))
        qtbot.waitUntil(
            lambda: page._query_is_current and page.games_table.rowCount() == 1,
            timeout=5000,
        )
        assert page.games_count_label.text() == "1 matching game"

        page.elo_scope_filter.setCurrentIndex(page.elo_scope_filter.findData("black"))
        qtbot.waitUntil(
            lambda: page._query_is_current and page.games_table.rowCount() == 0,
            timeout=5000,
        )
        assert page.games_count_label.text() == "0 matching games"

        page.min_elo_filter.setText("2000")
        assert page._query_is_current is False
        assert page.rating_error_label.isVisible()
        assert "greater than" in page.rating_error_label.text()
        assert page.games_table.rowCount() == 0
        assert page.games_count_label.text() == "Unavailable (invalid Elo filter)"
        page.min_elo_filter.setText("1800")
        page.max_elo_filter.setText("invalid")
        assert page._query_is_current is False
        assert page.rating_error_label.isVisible()
        assert "whole number" in page.rating_error_label.text()
        assert page.games_table.rowCount() == 0
        assert page.games_count_label.text() == "Unavailable (invalid Elo filter)"
        assert page.status_label.text().startswith("Invalid Elo filter:")

        page.clear_filters_button.click()
        qtbot.waitUntil(
            lambda: page._query_is_current and page.games_table.rowCount() == 2,
            timeout=5000,
        )
        assert page.min_elo_filter.text() == ""
        assert page.max_elo_filter.text() == ""
        assert page.elo_scope_filter.currentData() == "either"
        assert not page.rating_error_label.isVisible()
        page.close()


def test_explorer_layout_reflows_and_outcome_bars_exclude_unknown_results(
    qtbot, tmp_path
) -> None:
    with Database(tmp_path / "explorer-layout.db") as database:
        database.migrate()
        _import_game(database, result="1-0", white="White win")
        _import_game(database, result="1/2-1/2", white="Draw")
        _import_game(database, result="*", white="Unknown")
        page = ExplorePage(database)
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(
            lambda: page._query_is_current and page.move_table.rowCount() == 1,
            timeout=5000,
        )

        assert page.move_table.columnCount() == 5
        assert page.move_table.item(0, 0).text() == "e4"
        assert page.move_table.item(0, 1).text() == "3"
        white_cell = page.move_table.cellWidget(0, 2)
        draw_cell = page.move_table.cellWidget(0, 3)
        black_cell = page.move_table.cellWidget(0, 4)
        white_bar = white_cell.findChild(QProgressBar)
        draw_bar = draw_cell.findChild(QProgressBar)
        black_bar = black_cell.findChild(QProgressBar)
        assert white_bar is not None and white_bar.value() == 50
        assert draw_bar is not None and draw_bar.value() == 50
        assert black_bar is not None and black_bar.value() == 0
        assert "2 known results" in white_cell.toolTip()
        assert page.summary_label.text().find("1 unknown results excluded") >= 0
        assert page.games_count_label.text() == "3 matching games"
        assert page.board.minimumWidth() >= 250

        expected_columns = (
            (960, 4, 4),
            (1100, 4, 4),
            (1260, 4, 4),
            (1536, 4, 4),
        )
        for width, filter_columns, control_columns in expected_columns:
            page.resize(width, 720)
            page._relayout_filter_toolbar()
            page._relayout_controls_toolbar()
            filter_positions = [
                page.filter_layout.getItemPosition(index)[1]
                for index in range(page.filter_layout.count())
            ]
            control_positions = [
                page.controls_layout.getItemPosition(index)[1]
                for index in range(page.controls_layout.count())
            ]
            assert max(filter_positions) + 1 == filter_columns
            assert max(control_positions) + 1 == control_columns
        page.close()


def test_explorer_sidebar_compacts_and_restores_for_other_pages(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-sidebar.db") as database:
        database.migrate()
        window = MainWindow(database)
        qtbot.addWidget(window)
        window.show()

        explorer_row = window.navigation_rows["explore"]
        window.navigation.setCurrentRow(explorer_row)
        assert window.sidebar.width() == 82
        assert window.navigation.item(explorer_row).text() == ""
        assert (
            window.navigation.item(explorer_row).data(Qt.ItemDataRole.AccessibleTextRole)
            == "Explore"
        )
        assert "#A78BFA" in window.navigation.styleSheet()

        window.navigation.setCurrentRow(window.navigation_rows["analysis"])
        assert window.sidebar.width() == 228
        assert window.navigation.item(explorer_row).text() == "Explore"
        assert window.navigation.styleSheet() == ""
        window.close()


def test_explorer_ui_uses_bounded_keyset_pages(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-pages.db") as database:
        database.migrate()
        for index in range(31):
            _import_game(
                database,
                white=f"Player{index:02}",
                date=f"2025.04.{index % 30 + 1:02}",
            )
        database.connection.execute("UPDATE imported_games SET white_elo = '1800'")
        database.connection.commit()
        page = ExplorePage(database)
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(
            lambda: page.games_table.rowCount() == 30
            and page.next_games_button.isEnabled()
            and page._query_is_current
            and not page._backfill_active
            and not page._debounce.isActive()
            and database.connection.execute(
                "SELECT backfill_status FROM explorer_index_state WHERE id = 1"
            ).fetchone()[0]
            == "complete",
            timeout=10_000,
        )

        assert page.games_count_label.text() == "31 matching games"
        assert page._next_cursor is not None
        first_page_ids = {
            int(page.games_table.item(row, 0).data(Qt.ItemDataRole.UserRole))
            for row in range(page.games_table.rowCount())
        }
        assert len(first_page_ids) == 30

        page.next_games_button.click()
        qtbot.waitUntil(
            lambda: page.games_table.rowCount() == 31
            and not page.next_games_button.isEnabled(),
            timeout=5000,
        )
        all_ids = {
            int(page.games_table.item(row, 0).data(Qt.ItemDataRole.UserRole))
            for row in range(page.games_table.rowCount())
        }
        assert len(all_ids) == 31
        assert first_page_ids < all_ids

        page.min_elo_filter.setText("1800")
        assert page._next_cursor is None
        assert not page.next_games_button.isEnabled()
        qtbot.waitUntil(
            lambda: page._query_is_current
            and page.games_table.rowCount() == 30
            and page.next_games_button.isEnabled(),
            timeout=5000,
        )
        page.next_games_button.click()
        qtbot.waitUntil(
            lambda: page.games_table.rowCount() == 31
            and not page.next_games_button.isEnabled(),
            timeout=5000,
        )
        page.close()


def test_explorer_refresh_debounces_and_discards_stale_results(
    qtbot, tmp_path, monkeypatch
) -> None:
    with Database(tmp_path / "explorer-refresh.db") as database:
        database.migrate()
        _import_game(database)
        page = ExplorePage(database)
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(
            lambda: page._query_is_current and page.games_table.rowCount() == 1,
            timeout=5000,
        )

        original_summary = page.repository.position_summary
        slow_started = threading.Event()
        release_slow_query = threading.Event()
        queried_players: list[str] = []

        def delayed_summary(key, filters, *, game_limit, connection=None):
            queried_players.append(filters.player)
            if filters.player == "slow":
                slow_started.set()
                release_slow_query.wait(5)
            return original_summary(
                key, filters, game_limit=game_limit, connection=connection
            )

        monkeypatch.setattr(page.repository, "position_summary", delayed_summary)
        page.player_filter.setText("slow")
        qtbot.waitUntil(slow_started.is_set, timeout=5000)
        stale_cancel = page._query_cancel
        assert stale_cancel is not None
        assert page.games_table.rowCount() == 1

        page.player_filter.setText("No matches")
        page.player_filter.setText("Alice")
        assert stale_cancel.is_set()
        assert page.games_table.rowCount() == 1
        qtbot.waitUntil(
            lambda: page._query_is_current
            and page.status_label.text().startswith("1 matching game"),
            timeout=5000,
        )
        release_slow_query.set()
        qtbot.waitUntil(
            lambda: page._worker_pool.activeThreadCount() == 0,
            timeout=5000,
        )

        assert queried_players == ["slow", "Alice"]
        assert page.games_table.rowCount() == 1
        assert page._debounce.isSingleShot()
        assert not page._debounce.isActive()
        page.close()


def test_explorer_popular_arrows_follow_move_scope_and_persist_settings(
    qtbot, tmp_path
) -> None:
    with Database(tmp_path / "explorer-popular.db") as database:
        database.migrate()
        for index, moves in enumerate(
            (
                ("e2e4", "e7e5"),
                ("e2e4", "e7e5"),
                ("e2e4", "d7d5"),
                ("d2d4", "d7d5"),
            )
        ):
            _import_game(database, white=f"Sample{index}", moves=moves)

        page = ExplorePage(database)
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(
            lambda: page._query_is_current and len(page.board.popular_arrows) == 2,
            timeout=5000,
        )
        assert page._latest_moves[0].move_uci == "e2e4"
        assert page._latest_moves[0].games == 3
        assert page.board.popular_arrows[0].width > page.board.popular_arrows[1].width
        assert all(arrow.color == "#2F6FED" for arrow in page.board.popular_arrows)

        page.popular_line_count.setCurrentIndex(page.popular_line_count.findData(1))
        assert len(page.board.popular_arrows) == 1
        assert page.settings_repository.get("explorer.popular_lines") == 1
        page.popular_line_count.setCurrentIndex(page.popular_line_count.findData(3))

        page._play_move("e2e4")
        assert page.board.popular_arrows == []
        qtbot.waitUntil(
            lambda: page._query_is_current
            and page._latest_moves
            and page._latest_moves[0].move_uci == "e7e5"
            and len(page.board.popular_arrows) == 2,
            timeout=5000,
        )
        page._undo()
        qtbot.waitUntil(
            lambda: page._query_is_current
            and page._latest_moves
            and page._latest_moves[0].move_uci == "e2e4",
            timeout=5000,
        )
        page._play_move("e2e4")
        page._reset()
        qtbot.waitUntil(
            lambda: page._query_is_current
            and page._latest_moves
            and page._latest_moves[0].move_uci == "e2e4",
            timeout=5000,
        )

        page.games_to_check.setCurrentIndex(page.games_to_check.findData(1000))
        qtbot.waitUntil(
            lambda: page._query_is_current
            and "4 matching games" in page.status_label.text(),
            timeout=5000,
        )
        assert page.settings_repository.get("explorer.games_to_check") == 1000

        page.player_filter.setText("No matching player")
        qtbot.waitUntil(
            lambda: page._query_is_current
            and page.status_label.text().startswith("0 matching games"),
            timeout=5000,
        )
        assert page.board.popular_arrows == []
        page.close()


class _EngineStub:
    def analyse(self, fen, settings, _cancel_event=None):
        board = board_from_fen(fen)
        moves = list(board.legal_moves)[: settings.multipv]
        variations = tuple(
            EngineVariation(
                index,
                chess.engine.PovScore(chess.engine.Cp(75 - index * 10), chess.WHITE),
                (move.uci(),),
            )
            for index, move in enumerate(moves, start=1)
        )
        return PositionAnalysis(
            fen=fen,
            depth=7,
            nodes=1234,
            variations=variations,
        )


class _EngineContext:
    def __enter__(self):
        return _EngineStub()

    def __exit__(self, *_args):
        return None


def test_explorer_engine_lines_are_compact_and_ranked_without_an_evaluation_panel(
    qtbot, tmp_path, monkeypatch
) -> None:
    with Database(tmp_path / "explorer-engine.db") as database:
        database.migrate()
        page = ExplorePage(database, engine_path=Path("fake-fairy-stockfish.exe"))
        qtbot.addWidget(page)
        page.show()
        qtbot.waitExposed(page)
        qtbot.waitUntil(
            lambda: page._query_is_current and not page._backfill_active,
            timeout=5000,
        )
        page.resize(960, 620)
        qtbot.wait(50)
        board_size_before_engine = page.board.size()
        monkeypatch.setattr(
            "atomic_lab.gui.explore_page.UCIEngine",
            lambda _path: _EngineContext(),
        )

        page.engine_toggle.setChecked(True)
        qtbot.waitUntil(
            lambda: "depth 7" in page.engine_status.text(),
            timeout=5000,
        )

        assert not hasattr(page, "engine_panel")
        assert not hasattr(page, "analyze_button")
        assert not hasattr(page, "eval_graph")
        assert not hasattr(page, "evaluation_bar")
        assert not page.engine_lines_label.isVisible()
        assert page.board.best_move is None
        assert len(page.board.engine_arrows) == 3
        assert [arrow.alpha for arrow in page.board.engine_arrows] == [255, 191, 140]
        assert all(arrow.color == "#20B66A" for arrow in page.board.engine_arrows)
        assert page.board.size() == board_size_before_engine
        assert len({arrow.uci for arrow in page.board.explorer_recommendation_arrows}) == 3

        popular_move = page.board.engine_arrows[0].uci
        page._latest_moves = (
            ExplorerMoveStat(popular_move, "best", 20, 10, 0, 10, 20, 0),
        )
        page._query_is_current = True
        page._refresh_recommendation_arrows()
        shared = next(
            arrow for arrow in page.board.explorer_recommendation_arrows
            if arrow.uci == popular_move
        )
        assert shared.color == "#A78BFA"
        assert shared.sources == ("popular", "engine-pv1")
        assert shared.label == "Popular + Engine PV1"
        assert len(page.board.explorer_recommendation_arrows) == 3

        page.engine_toggle.setChecked(False)
        assert page.board.engine_arrows == []
        assert [arrow.uci for arrow in page.board.explorer_recommendation_arrows] == [
            popular_move
        ]
        assert page.board.explorer_recommendation_arrows[0].color == "#2F6FED"
        page.close()


def test_explorer_recommendations_dedupe_sources_and_preserve_rank_opacity(
    qtbot, tmp_path
) -> None:
    with Database(tmp_path / "explorer-recommendation-layers.db") as database:
        database.migrate()
        page = ExplorePage(database, engine_path=Path("unused-test-engine.exe"))
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(
            lambda: page._query_is_current and not page._backfill_active,
            timeout=5000,
        )
        legal = [move.uci() for move in page.session.board.legal_moves]
        page._latest_moves = tuple(
            ExplorerMoveStat(move, move, 20 - index, 1, 0, 0, 1, 0)
            for index, move in enumerate(legal[:10])
        )
        page._query_is_current = True
        page.popular_toggle.setChecked(True)
        for count in (1, 3, 5, 10):
            page.popular_line_count.setCurrentIndex(
                page.popular_line_count.findData(count)
            )
            page._refresh_recommendation_arrows()
            assert len(page.board.popular_arrows) == count
            assert len({arrow.uci for arrow in page.board.popular_arrows}) == count

        page.engine_toggle.blockSignals(True)
        page.engine_toggle.setChecked(True)
        page.engine_toggle.blockSignals(False)
        page._engine_result = PositionAnalysis(
            fen=page.session.fen(),
            depth=8,
            nodes=5000,
            variations=tuple(
                EngineVariation(
                    rank,
                    chess.engine.PovScore(chess.engine.Cp(500 - rank * 30), chess.WHITE),
                    (legal[rank - 1] if rank <= 4 else legal[rank + 5],),
                )
                for rank in range(1, 7)
            ),
        )
        page._refresh_recommendation_arrows()

        arrows = page.board.explorer_recommendation_arrows
        by_uci = {arrow.uci: arrow for arrow in arrows}
        assert len(arrows) == len(set(legal[:10] + [legal[10], legal[11]])) == 12
        assert by_uci[legal[0]].color == "#A78BFA"
        assert by_uci[legal[0]].sources == ("popular", "engine-pv1")
        assert by_uci[legal[0]].label == "Popular + Engine PV1"
        assert by_uci[legal[1]].color == "#2F6FED"
        assert by_uci[legal[1]].sources == ("popular", "engine-pv2")
        assert "PV2" in by_uci[legal[1]].label
        assert by_uci[legal[2]].color == "#2F6FED"
        assert by_uci[legal[2]].sources == ("popular", "engine-pv3")
        assert "PV3" in by_uci[legal[2]].label and "PV1" not in by_uci[legal[2]].label
        assert by_uci[legal[11]].color == "#20B66A"
        assert by_uci[legal[11]].rank == 6
        assert {
            rank: by_uci[legal[rank - 1]].alpha for rank in range(1, 5)
        } | {
            5: by_uci[legal[10]].alpha,
            6: by_uci[legal[11]].alpha,
        } == {1: 255, 2: 191, 3: 140, 4: 102, 5: 77, 6: 77}

        page.engine_toggle.setChecked(False)
        assert not page.board.engine_arrows
        assert [arrow.uci for arrow in page.board.explorer_recommendation_arrows] == legal[:10]
        assert all(
            arrow.color == "#2F6FED"
            for arrow in page.board.explorer_recommendation_arrows
        )
        page.close()


def test_explorer_engine_multipv_cancels_stale_position_results(
    qtbot, tmp_path, monkeypatch
) -> None:
    with Database(tmp_path / "explorer-engine-stale.db") as database:
        database.migrate()
        page = ExplorePage(database, engine_path=Path("fake-fairy-stockfish.exe"))
        qtbot.addWidget(page)
        page.show()

        first_started = threading.Event()
        release_first = threading.Event()
        calls: list[tuple[str, int]] = []

        class MultiPvEngine:
            def analyse(self, fen, settings, _cancel_event=None):
                calls.append((fen, settings.multipv))
                if len(calls) == 1:
                    first_started.set()
                    release_first.wait(5)
                board = board_from_fen(fen)
                variations = tuple(
                    EngineVariation(
                        index,
                        chess.engine.PovScore(
                            chess.engine.Cp(100 - index * 20), chess.WHITE
                        ),
                        (move.uci(),),
                    )
                    for index, move in enumerate(
                        list(board.legal_moves)[: settings.multipv], start=1
                    )
                )
                return PositionAnalysis(
                    fen=fen,
                    depth=8,
                    nodes=9000,
                    variations=variations,
                )

        class MultiPvContext:
            def __enter__(self):
                return MultiPvEngine()

            def __exit__(self, *_args):
                return None

        monkeypatch.setattr(
            "atomic_lab.gui.explore_page.UCIEngine",
            lambda _path: MultiPvContext(),
        )
        page.engine_multipv.setCurrentIndex(page.engine_multipv.findData(4))
        page.engine_toggle.setChecked(True)
        qtbot.waitUntil(first_started.is_set, timeout=5000)
        stale_cancel = page._analysis_cancel
        old_fen = page.session.fen()

        page._play_move("e2e4")
        qtbot.waitUntil(
            lambda: page._engine_result is not None
            and page._engine_result.fen == page.session.fen()
            and len(page.board.engine_arrows) == 4,
            timeout=5000,
        )
        new_fen = page.session.fen()
        assert stale_cancel.is_set()
        assert new_fen != old_fen
        assert calls == [(old_fen, 4), (new_fen, 4)]
        assert all(
            chess.Move.from_uci(arrow.uci) in page.session.board.legal_moves
            for arrow in page.board.engine_arrows
        )

        release_first.set()
        qtbot.waitUntil(
            lambda: page._worker_pool.activeThreadCount() == 0,
            timeout=5000,
        )
        assert page._engine_result is not None
        assert page._engine_result.fen == new_fen
        page._position_changed()
        assert len(calls) == 2
        page.engine_toggle.setChecked(False)
        assert page.board.engine_arrows == []
        assert page.settings_repository.get("explorer.show_engine_lines") is False
        page.close()


def test_explorer_threat_overlay_cancels_and_only_draws_validated_moves(
    qtbot, tmp_path, monkeypatch
) -> None:
    with Database(tmp_path / "explorer-threats.db") as database:
        database.migrate()
        page = ExplorePage(database, engine_path=Path("fake-fairy-stockfish.exe"))
        qtbot.addWidget(page)
        page.show()
        threat_position = "4k3/8/8/8/8/8/r3P3/7K w - - 0 1"
        page.fen_edit.setText(threat_position)
        page.load_fen_button.click()
        assert page.session.fen() == threat_position

        first_started = threading.Event()
        release_first = threading.Event()
        calls = 0

        class ThreatEngine:
            def analyse(self, fen, _settings, _cancel_event=None):
                nonlocal calls
                calls += 1
                if calls == 1:
                    first_started.set()
                    release_first.wait(5)
                board = board_from_fen(fen)
                move = (
                    chess.Move.from_uci("a2a1")
                    if "r3P3" in fen
                    else chess.Move.from_uci("a7a6")
                )
                if move not in board.legal_moves:
                    move = next(iter(board.legal_moves))
                return PositionAnalysis(
                    fen=fen,
                    depth=8,
                    nodes=9000,
                    variations=(
                        EngineVariation(
                            1,
                            chess.engine.PovScore(chess.engine.Cp(30), chess.WHITE),
                            (move.uci(),),
                        ),
                    ),
                )

        class ThreatContext:
            def __enter__(self):
                return ThreatEngine()

            def __exit__(self, *_args):
                return None

        monkeypatch.setattr(
            "atomic_lab.gui.explore_page.UCIEngine",
            lambda _path: ThreatContext(),
        )
        assert not page.engine_toggle.isChecked()
        page.threat_display.setCurrentIndex(page.threat_display.findData("always"))
        qtbot.waitUntil(first_started.is_set, timeout=5000)
        cancelled = page._threat_cancel
        page.threat_display.setCurrentIndex(page.threat_display.findData("off"))
        assert cancelled.is_set()
        assert page.board.threat_arrows == []
        release_first.set()

        page.threat_display.setCurrentIndex(page.threat_display.findData("always"))
        qtbot.waitUntil(
            lambda: len(page.board.threat_arrows) == 1,
            timeout=5000,
        )
        assert page.board.threat_arrows[0].uci == "a2a1"
        assert page.board.threat_arrows[0].color == "#D9534F"
        assert page.engine_toggle.isChecked() is False
        page.threat_display.setCurrentIndex(page.threat_display.findData("off"))
        assert page.board.threat_arrows == []

        page.fen_edit.setText(chess.variant.AtomicBoard().fen())
        page.load_fen_button.click()
        page.threat_display.setCurrentIndex(page.threat_display.findData("always"))
        qtbot.waitUntil(lambda: calls >= 3, timeout=5000)
        qtbot.waitUntil(
            lambda: not page._threat_running_fen
            and page._threat_for_fen == page.session.fen(),
            timeout=5000,
        )
        assert page.board.threat_arrows == []
        page.close()


def test_smart_threat_mode_skips_quiet_and_searches_atomic_critical_positions(
    qtbot, tmp_path, monkeypatch
) -> None:
    with Database(tmp_path / "explorer-smart-threats.db") as database:
        database.migrate()
        page = ExplorePage(database, engine_path=Path("fake-fairy-stockfish.exe"))
        qtbot.addWidget(page)
        page.show()
        assert page.threat_display.currentData() == "off"
        quiet_threat_fen = page._threat_fen_for(page.session.board)
        assert quiet_threat_fen is not None
        assert not page._smart_threat_is_critical(quiet_threat_fen)

        calls: list[str] = []

        class SmartThreatEngine:
            def analyse(self, fen, _settings, _cancel_event=None):
                calls.append(fen)
                board = board_from_fen(fen)
                move = chess.Move.from_uci("a2a1")
                assert move in board.legal_moves and board.is_check() is False
                probe = board.copy()
                probe.push(move)
                assert probe.is_check()
                return PositionAnalysis(
                    fen=fen,
                    depth=6,
                    nodes=1234,
                    variations=(
                        EngineVariation(
                            1,
                            chess.engine.PovScore(chess.engine.Cp(20), chess.WHITE),
                            (move.uci(),),
                        ),
                    ),
                )

        class SmartThreatContext:
            def __enter__(self):
                return SmartThreatEngine()

            def __exit__(self, *_args):
                return None

        monkeypatch.setattr(
            "atomic_lab.gui.explore_page.UCIEngine",
            lambda _path: SmartThreatContext(),
        )
        page.threat_display.setCurrentIndex(page.threat_display.findData("smart"))
        qtbot.waitUntil(
            lambda: page._threat_for_fen == page.session.fen()
            and not page._threat_running_fen,
            timeout=5000,
        )
        assert calls == []
        assert page.board.threat_arrows == []
        assert "skipped" in page.engine_status.text().lower()

        critical_fen = "4k3/8/8/8/8/8/r3P3/7K w - - 0 1"
        critical_threat_fen = page._threat_fen_for(board_from_fen(critical_fen))
        assert critical_threat_fen is not None
        assert page._smart_threat_is_critical(critical_threat_fen)
        page.fen_edit.setText(critical_fen)
        page.load_fen_button.click()
        qtbot.waitUntil(
            lambda: len(calls) == 1 and page._threat_for_fen == page.session.fen(),
            timeout=5000,
        )
        assert page.board.threat_arrows
        assert page.board.threat_arrows[0].uci == "a2a1"

        page._play_move("e2e4")
        qtbot.waitUntil(
            lambda: page._threat_for_fen == page.session.fen()
            and not page._threat_running_fen,
            timeout=5000,
        )
        assert len(calls) == 1
        assert page.board.threat_arrows == []
        page.threat_display.setCurrentIndex(page.threat_display.findData("off"))
        assert page.board.threat_arrows == []
        page.close()


def test_explorer_opens_full_pgn_in_analysis_at_matching_position(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-open-analysis.db") as database:
        database.migrate()
        pgn = _import_game(database, moves=("e2e4", "e7e5", "g1f3", "b8c6"))
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.resize(1100, 720)
        window.show()
        window._navigate("explore")
        page = window.explore_page
        qtbot.waitUntil(
            lambda: page._query_is_current,
            timeout=5000,
        )
        page._play_move("e2e4")
        qtbot.waitUntil(
            lambda: page._query_is_current and page.games_table.rowCount() == 1,
            timeout=5000,
        )
        page.games_table.selectRow(0)

        with qtbot.waitSignal(page.open_source_game_in_analysis, timeout=5000) as blocker:
            page.open_analysis_button.click()

        emitted_pgn, position_ply, orientation = blocker.args
        qtbot.waitUntil(
            lambda: window.page_stack.currentWidget() is window.analysis_page,
            timeout=5000,
        )
        assert emitted_pgn == pgn
        assert position_ply == 1
        assert orientation == chess.WHITE
        assert window.analysis_page.session.ply == 1
        assert window.analysis_page.session.fen() == page.session.fen()
        assert window.analysis_page.session.move_count == 4
        assert window.analysis_page._game_headers["White"] == "Alice"
        assert window.analysis_page._game_headers["Date"] == "2025.03.01"
        assert window.analysis_page.pgn_edit.toPlainText() == pgn
        window.close()


def test_explorer_fen_load_rejects_invalid_input_and_updates_atomic_board(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-fen.db") as database:
        database.migrate()
        page = ExplorePage(database)
        qtbot.addWidget(page)
        page.fen_edit.setText("not a FEN")
        page.load_fen_button.click()
        assert "Invalid Atomic FEN" in page.status_label.text()

        board = chess.variant.AtomicBoard()
        board.push_uci("e2e4")
        page.fen_edit.setText(board.fen())
        page.load_fen_button.click()
        assert page.session.fen() == board.fen()
        assert page.board.board.fen() == board.fen()
        page.close()


def test_explorer_optional_engine_controls_fit_compact_sidebar(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-compact.db") as database:
        database.migrate()
        page = ExplorePage(database, engine_path=Path("fake-fairy-stockfish.exe"))
        qtbot.addWidget(page)
        page.resize(732, 580)
        page.show()
        qtbot.waitExposed(page)
        page.engine_toggle.setChecked(True)
        qtbot.wait(50)

        assert page.board.width() >= page.board.minimumWidth()
        assert page.engine_toggle.isVisible()
        assert page.engine_multipv.isVisible()
        assert page.threat_display.isVisible()
        assert not hasattr(page, "engine_panel")
        assert not hasattr(page, "eval_graph")
        assert not hasattr(page, "analyze_button")
        page.close()
