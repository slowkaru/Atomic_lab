from __future__ import annotations

import time
import threading
from concurrent.futures import Future
from pathlib import Path

import chess
import chess.engine
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.engine.service import AnalysisRequest
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.domain.game import GameSession
from atomic_lab.engine.uci import AnalysisCancelled
from atomic_lab.review.pgn import export_session, parse_pgn
from atomic_lab.domain.rules import board_from_fen
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, MoveRepository, SettingsRepository


ROOT = Path(__file__).resolve().parents[2]
ENGINE_PATH = ROOT / "assets" / "engine" / "fairy-stockfish-x86-64.exe"

REVIEW_PGN = """[White "Alice"]
[Black "Bob"]
[Result "*"]
[Variant "Atomic"]

1. Nf3 e5 2. Nxe5 *
"""


class _FakeReviewEngine:
    def __init__(self, scores=None, *, wait_for_cancel: bool = False) -> None:
        self.scores = list(scores or [])
        self.wait_for_cancel = wait_for_cancel
        self.calls = 0

    def analyse(self, fen, _settings, cancel_event=None):
        if self.wait_for_cancel:
            while cancel_event is not None and not cancel_event.is_set():
                time.sleep(0.01)
            raise AnalysisCancelled("Game review cancelled")
        board = chess.variant.AtomicBoard(fen)
        move = next(iter(board.legal_moves))
        score = self.scores[self.calls] if self.scores else chess.engine.PovScore(
            chess.engine.Cp(0), chess.WHITE
        )
        self.calls += 1
        return PositionAnalysis(
            fen=fen,
            depth=8,
            nodes=100,
            variations=(EngineVariation(1, score, (move.uci(),)),),
        )


class _SideToMoveReviewEngine:
    def __init__(self) -> None:
        self.scores = (
            chess.engine.Cp(250),
            chess.engine.Cp(-100),
            chess.engine.Cp(150),
            chess.engine.Mate(2),
        )
        self.calls = 0

    def analyse(self, fen, _settings, cancel_event=None):
        if cancel_event is not None and cancel_event.is_set():
            raise AnalysisCancelled("Game review cancelled")
        board = board_from_fen(fen)
        score = self.scores[self.calls]
        self.calls += 1
        move = next(iter(board.legal_moves))
        return PositionAnalysis(
            fen=fen,
            depth=8,
            nodes=100,
            variations=(
                EngineVariation(
                    1,
                    chess.engine.PovScore(score, board.turn),
                    (move.uci(),),
                ),
            ),
        )


class _FakeEngineContext:
    def __init__(self, engine) -> None:
        self.engine = engine

    def __enter__(self):
        return self.engine

    def __exit__(self, *_args):
        return None


class _EngineServiceStub:
    def close(self) -> None:
        return None


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_live_gui_moves_produce_analysis_explanations_and_current_pgn(qtbot, tmp_path) -> None:
    with Database(tmp_path / "gui-flow.db") as database:
        database.migrate()
        settings = SettingsRepository(database)
        settings.set("engine.depth", 4)
        settings.set("engine.movetime_ms", 200)
        settings.set("engine.multipv", 2)
        page = AnalysisPage(database, ENGINE_PATH, CredentialStore())
        qtbot.addWidget(page)
        page.show()

        qtbot.waitUntil(lambda: page.current_analysis is not None, timeout=5000)
        page._play_move("e2e4")
        qtbot.waitUntil(
            lambda: page.current_analysis is not None
            and page.current_analysis.fen == page.session.fen()
            and "generating" not in page.explanation_source.text().lower()
            and len(MoveRepository(database).for_game(page.live_game_id)) == 1,
            timeout=5000,
        )

        page._play_move("e7e5")
        qtbot.waitUntil(
            lambda: page.current_analysis is not None
            and page.current_analysis.fen == page.session.fen()
            and "generating" not in page.explanation_source.text().lower()
            and len(MoveRepository(database).for_game(page.live_game_id)) == 2,
            timeout=5000,
        )

        records = MoveRepository(database).for_game(page.live_game_id)
        game = GameRepository(database).get(page.live_game_id)
        assert len(records) == 2
        assert [record.move_uci for record in records] == ["e2e4", "e7e5"]
        assert all(record.explanation for record in records)
        assert game is not None
        assert parse_pgn(game.pgn).session.ply == 2
        assert page.session.board.fen() == chess.variant.AtomicBoard(
            "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
        ).fen()
        page.close()


def test_review_game_action_populates_graph_and_synchronizes_move_selection(
    qtbot, tmp_path, monkeypatch
) -> None:
    scores = [
        chess.engine.PovScore(chess.engine.Mate(3), chess.WHITE),
        chess.engine.PovScore(chess.engine.Cp(35), chess.WHITE),
        chess.engine.PovScore(chess.engine.Mate(-2), chess.WHITE),
        chess.engine.PovScore(chess.engine.Cp(80), chess.WHITE),
    ]
    engine = _FakeReviewEngine(scores)
    with Database(tmp_path / "analysis-review-workflow.db") as database:
        database.migrate()
        page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page.engine_path = Path("fake-fairy-stockfish.exe")
        page.engine_service = _EngineServiceStub()
        page._request_analysis = lambda *_args, **_kwargs: None
        page.load_pgn(REVIEW_PGN)
        monkeypatch.setattr(
            "atomic_lab.gui.analysis_page.UCIEngine",
            lambda _path: _FakeEngineContext(engine),
        )
        page.analyse_button.setEnabled(True)
        page.resize(1200, 850)
        page.show()
        qtbot.waitExposed(page)

        page.analyse_button.click()
        qtbot.waitUntil(lambda: not page._game_review_running, timeout=5000)

        points = page.eval_graph.points
        assert [point.ply for point in points] == [0, 1, 2, 3]
        assert [point.eval_label for point in points] == ["+M3", "+0.35", "-M2", "+0.80"]
        assert page.eval_graph.isVisible()
        assert page.explanation.toPlainText() == page._review_explanations_by_ply[3]
        assert "Full-game review complete" in page.engine_status_label.text()

        graph_x = round(10 + (page.eval_graph.width() - 20) * (2 / 3))
        with qtbot.waitSignal(page.eval_graph.ply_selected, timeout=1000):
            QTest.mouseClick(
                page.eval_graph,
                Qt.MouseButton.LeftButton,
                pos=QPoint(graph_x, page.eval_graph.height() // 2),
            )
        assert page.session.ply == 2
        assert page.history.currentRow() == 1
        assert page.eval_graph.current_ply == 2
        assert page.eval_score_label.text() == "-M2"
        assert page.evaluation_bar.score_cp == -998_000
        assert page.explanation.toPlainText() == page._review_explanations_by_ply[2]
        page.close()


def test_manual_and_imported_black_to_move_game_review_match_white_pov_and_navigation(
    qtbot, tmp_path, monkeypatch
) -> None:
    start = chess.variant.AtomicBoard()
    start.push_uci("e2e4")
    initial_fen = start.fen()
    expected_moves = ("e7e5", "g1f3", "b8c6")
    with Database(tmp_path / "analysis-manual-imported-review.db") as database:
        database.migrate()
        page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page._request_analysis = lambda *_args, **_kwargs: None
        page.engine_path = Path("fake-fairy-stockfish.exe")
        page.engine_service = _EngineServiceStub()
        page.analyse_button.setEnabled(True)
        page.resize(1200, 850)
        page.show()
        qtbot.waitExposed(page)

        page.load_position(initial_fen)
        assert page.session.board.turn == chess.BLACK
        assert not page.game_info_panel.isVisible()
        for move in expected_moves:
            page._play_move(move)

        manual_records = page._mainline_session.records
        manual_final_fen = page._mainline_session.fen()
        manual_pgn = export_session(page._mainline_session)
        assert [record.move_uci for record in manual_records] == list(expected_moves)
        assert manual_records[0].before_fen == initial_fen
        assert manual_final_fen == manual_records[-1].after_fen
        assert "[Variant \"Atomic\"]" in manual_pgn
        assert f'[FEN "{initial_fen}"]' in manual_pgn

        monkeypatch.setattr(
            "atomic_lab.gui.analysis_page.UCIEngine",
            lambda _path: _FakeEngineContext(_SideToMoveReviewEngine()),
        )

        def finish_review():
            page._start_full_game_review()
            qtbot.waitUntil(lambda: not page._game_review_running, timeout=5000)
            return page.eval_graph.points

        manual_points = finish_review()
        assert [point.ply for point in manual_points] == [0, 1, 2, 3]
        assert [point.eval_white_cp for point in manual_points] == [
            -250,
            -100,
            -150,
            998_000,
        ]
        assert manual_points[-1].eval_label == "+M2"

        # Import the exact PGN generated from the unsaved manual session; metadata
        # placeholders stay hidden and every move/FEN is retained.
        page.load_pgn(manual_pgn)
        imported_records = page._mainline_session.records
        assert [record.move_uci for record in imported_records] == list(expected_moves)
        assert page._mainline_session.initial_fen == initial_fen
        assert page._mainline_session.fen() == manual_final_fen
        assert page.info_white.isHidden()
        assert page.info_black.isHidden()

        imported_points = finish_review()
        assert len(imported_points) == 4
        assert [
            (point.ply, point.eval_white_cp, point.eval_label)
            for point in imported_points
        ] == [
            (point.ply, point.eval_white_cp, point.eval_label)
            for point in manual_points
        ]

        graph_x = round(10 + (page.eval_graph.width() - 20) * (2 / 3))
        QTest.mouseClick(
            page.eval_graph,
            Qt.MouseButton.LeftButton,
            pos=QPoint(graph_x, page.eval_graph.height() // 2),
        )
        assert page.session.ply == 2
        assert page.history.currentRow() == 1
        assert page.session.fen() == imported_records[1].after_fen
        assert page.eval_graph.current_ply == 2
        assert page.evaluation_bar.score_cp == -150
        assert page.explanation.toPlainText() == page._review_explanations_by_ply[2]
        page.close()


def test_full_game_review_requires_move_history_but_keeps_position_analysis(
    qtbot, tmp_path
) -> None:
    with Database(tmp_path / "analysis-review-fen.db") as database:
        database.migrate()
        page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page._request_analysis = lambda *_args, **_kwargs: None
        page.load_position(chess.variant.AtomicBoard().fen())

        page._start_full_game_review()

        assert not page._game_review_running
        assert "play at least one move" in page.board_status.text()
        assert page.session.move_count == 0
        page.close()


def test_auto_depth_stream_updates_metrics_and_throttles_arrows(
    qtbot, tmp_path, monkeypatch
) -> None:
    with Database(tmp_path / "analysis-auto-depth.db") as database:
        database.migrate()
        page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        fen = page.session.fen()
        partial = PositionAnalysis(
            fen=fen,
            depth=7,
            nodes=12_345,
            variations=(
                EngineVariation(
                    1, chess.engine.PovScore(chess.engine.Cp(45), chess.WHITE), ("g1f3",)
                ),
                EngineVariation(
                    2, chess.engine.PovScore(chess.engine.Cp(20), chess.WHITE), ("e2e4",)
                ),
            ),
            seldepth=11,
            nps=54_321,
            time_ms=2_500,
        )
        request = AnalysisRequest(1, Future(), threading.Event())
        request.set_partial(partial)
        page._request = request
        page._request_fen = fen
        assert page.arrow_refresh_combo.currentData() == 2
        searches = []
        monkeypatch.setattr(page, "_submit_current_analysis", lambda: searches.append(True))
        arrow_redraws = []
        monkeypatch.setattr(
            page, "_refresh_arrows", lambda: arrow_redraws.append(page.current_analysis)
        )

        assert page._controls_settings().auto_depth is False
        page.depth_combo.setCurrentIndex(0)
        assert page._controls_settings().auto_depth is True
        assert database.connection.execute(
            "SELECT value FROM settings WHERE key = 'engine.auto_depth'"
        ).fetchone()["value"] == "true"
        assert searches == [True]

        page._poll_analysis()
        assert page.current_analysis is partial
        assert page.evaluation_bar.score_cp == 45
        assert page.variations.count() == 2
        assert page.depth_info_label.text() == "7"
        assert page.seldepth_info_label.text() == "11"
        assert page.nodes_info_label.text() == "12,345"
        assert page.nps_info_label.text() == "54,321"
        assert page.time_info_label.text() == "2.5s"
        assert page._pending_arrow_refresh
        assert arrow_redraws == []

        page.arrow_refresh_combo.setCurrentIndex(3)
        assert page._arrow_refresh_seconds == 5
        assert page._arrow_timer.interval() == 5_000
        assert page.settings_repo.get("analysis.arrow_refresh_seconds") == 5
        assert searches == [True]
        assert page._request is request

        page.unlimited_search.setChecked(True)
        assert page._controls_settings().movetime_ms is None
        assert page.settings_repo.get("analysis.unlimited_search") is True
        page.unlimited_search.setChecked(False)
        assert page._controls_settings().movetime_ms == 1_500
        assert page.settings_repo.get("engine.movetime_ms") == 1_500

        page._redraw_live_arrows()
        assert arrow_redraws == [partial]
        assert not page._pending_arrow_refresh
        page.close()


def test_auto_depth_discards_partial_for_old_position(qtbot, tmp_path) -> None:
    with Database(tmp_path / "analysis-auto-depth-stale.db") as database:
        database.migrate()
        page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        current_fen = page.session.fen()
        stale = PositionAnalysis(
            fen=current_fen,
            depth=4,
            nodes=100,
            variations=(
                EngineVariation(
                    1, chess.engine.PovScore(chess.engine.Cp(10), chess.WHITE), ("g1f3",)
                ),
            ),
        )
        request = AnalysisRequest(1, Future(), threading.Event())
        request.set_partial(stale)
        page._request = request
        page._request_fen = "stale-request-fen"

        page._poll_analysis()

        assert page.current_analysis is None
        assert page.variations.count() == 0
        assert not page._pending_arrow_refresh
        page.close()


def test_depth_slider_switches_from_auto_to_fixed_depth(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "analysis-auto-depth-slider.db") as database:
        database.migrate()
        page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        monkeypatch.setattr(page, "_submit_current_analysis", lambda: None)

        page.depth_combo.setCurrentIndex(0)
        page.depth_slider.setValue(6)
        page.depth_slider.sliderReleased.emit()

        assert page._controls_settings().auto_depth is False
        assert page._controls_settings().depth == 6
        assert page.depth_combo.currentText() == "6"
        assert page.settings_repo.get("engine.auto_depth") is False
        page.close()


def test_full_game_review_reports_engine_startup_failure(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "analysis-review-engine-error.db") as database:
        database.migrate()
        page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page.engine_path = Path("missing-engine.exe")
        page.engine_service = _EngineServiceStub()
        page._request_analysis = lambda *_args, **_kwargs: None
        page.load_pgn(REVIEW_PGN)

        class _FailingEngine:
            def __init__(self, _path):
                raise RuntimeError("engine failed to start")

        monkeypatch.setattr("atomic_lab.gui.analysis_page.UCIEngine", _FailingEngine)
        page._start_full_game_review()
        qtbot.waitUntil(lambda: not page._game_review_running, timeout=5000)

        assert "engine failed to start" in page.board_status.text()
        assert page.eval_graph.points == []
        assert page.analyse_button.isEnabled()
        page.close()


def test_full_game_review_cancellation_is_reported(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "analysis-review-cancel.db") as database:
        database.migrate()
        page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page.engine_path = Path("fake-fairy-stockfish.exe")
        page.engine_service = _EngineServiceStub()
        page._request_analysis = lambda *_args, **_kwargs: None
        page.load_pgn(REVIEW_PGN)
        engine = _FakeReviewEngine(wait_for_cancel=True)
        monkeypatch.setattr(
            "atomic_lab.gui.analysis_page.UCIEngine",
            lambda _path: _FakeEngineContext(engine),
        )
        page._start_full_game_review()
        qtbot.waitUntil(lambda: page._game_review_progress_dialog is not None, timeout=1000)
        page._game_review_cancel_button.click()
        qtbot.waitUntil(lambda: page._game_review_cancel_event.is_set(), timeout=1000)
        qtbot.waitUntil(lambda: not page._game_review_running, timeout=5000)

        assert "cancelled" in page.engine_status_label.text().lower()
        assert page.eval_graph.points == []
        page.close()
