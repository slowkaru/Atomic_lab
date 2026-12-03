from __future__ import annotations

from pathlib import Path

import chess
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from atomic_lab.gui.training_page import TrainingPage
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, MoveRepository, QuizRepository, SettingsRepository


ROOT = Path(__file__).resolve().parents[2]
ENGINE_PATH = ROOT / "assets" / "engine" / "fairy-stockfish-x86-64.exe"


def _seed_mistake(database: Database) -> int:
    game_id = GameRepository(database).create("Alice", "Bob", "0-1", chess.STARTING_FEN, "", "review")
    return MoveRepository(database).add(
        game_id=game_id,
        ply=1,
        position_fen=chess.STARTING_FEN,
        move_uci="d2d4",
        san="d4",
        best_move="e2e4",
        eval_before=30,
        eval_after=-120,
        eval_loss=150,
        variations=[{"multipv": 1, "score_white_cp": 30, "pv": ["e2e4", "e7e5"]}],
        explanation="Engine facts: e2e4 is strongest.",
        classification="mistake",
        category="opening_development",
    )


def test_training_page_interactive_moves_sync_board_history_undo_and_hints(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "interactive_training.db") as database:
        database.migrate()
        _seed_mistake(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.resize(1100, 760)
        page.show()

        page.generate_button.click()
        assert page.current_quiz is not None
        assert page.session is not None
        assert page.session.ply == 0

        # Progressive hint level 1 highlights source square; level 2 draws best move arrow
        page.hint_button.click()
        assert page.board.hint_square == chess.E2
        assert page.board.best_move is None

        page.hint_button.click()
        assert page.board.hint_square is None
        assert page.board.best_move == "e2e4"

        # Reset clears hint arrow
        page.reset_button.click()
        assert page.board.best_move is None

        # Play a legal move via click-to-move on BoardWidget
        QTest.mouseClick(page.board, Qt.LeftButton, pos=page.board.square_center(chess.E2).toPoint())
        QTest.mouseClick(page.board, Qt.LeftButton, pos=page.board.square_center(chess.E4).toPoint())

        assert page.session.ply == 1
        assert page.board.board.fen() == page.session.fen()
        assert page.board.board.piece_at(chess.E4) == chess.Piece(chess.PAWN, chess.WHITE)
        assert page.board.board.piece_at(chess.E2) is None
        assert page.move_history.count() == 2
        assert page.undo_button.isEnabled() is True
        assert page.answered is True

        # Attempt was persisted in SQLite
        attempts = QuizRepository(database).history()
        assert len(attempts) == 1
        assert attempts[0].attempted_move == "e2e4"
        assert attempts[0].correct is True
        assert attempts[0].used_hint is True

        # Play opponent reply move and test Undo / Redo synchronization
        QTest.mouseClick(page.board, Qt.LeftButton, pos=page.board.square_center(chess.E7).toPoint())
        QTest.mouseClick(page.board, Qt.LeftButton, pos=page.board.square_center(chess.E5).toPoint())
        assert page.session.ply == 2
        assert page.board.board.piece_at(chess.E5) == chess.Piece(chess.PAWN, chess.BLACK)

        page.undo_button.click()
        assert page.session.ply == 1
        assert page.board.board.fen() == page.session.fen()
        assert page.board.board.piece_at(chess.E5) is None
        assert page.redo_button.isEnabled() is True

        page.redo_button.click()
        assert page.session.ply == 2
        assert page.board.board.piece_at(chess.E5) == chess.Piece(chess.PAWN, chess.BLACK)

        page.close()


def test_training_page_tracks_recurring_weakness_on_wrong_move(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "weakness_training.db") as database:
        database.migrate()
        _seed_mistake(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()

        QTest.mouseClick(page.board, Qt.LeftButton, pos=page.board.square_center(chess.D2).toPoint())
        QTest.mouseClick(page.board, Qt.LeftButton, pos=page.board.square_center(chess.D4).toPoint())

        assert page.session is not None
        assert page.session.ply == 1
        assert page.board.board.piece_at(chess.D4) == chess.Piece(chess.PAWN, chess.WHITE)
        # Feature 5: a wrong move must NOT auto-reveal the engine's solution arrow.
        assert page.board.best_move is None
        assert page.try_again_button.isEnabled() is True
        attempts = QuizRepository(database).history()
        assert len(attempts) == 1
        assert attempts[0].correct is False
        assert "Opening Development: 1 missed/1" in page.weakness_label.text()

        with qtbot.waitSignal(page.open_in_analysis, timeout=1000) as blocker:
            page.open_analysis_button.click()
        assert blocker.args[0] == page.session.fen()
        page.close()


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_training_page_async_engine_review_synchronizes_eval_and_db(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "engine_training.db") as database:
        database.migrate()
        settings = SettingsRepository(database)
        settings.set("engine.depth", 4)
        settings.set("engine.movetime_ms", 200)
        settings.set("engine.multipv", 2)
        _seed_mistake(database)

        page = TrainingPage(database, engine_path=ENGINE_PATH)
        qtbot.addWidget(page)
        try:
            page.generate_button.click()

            page._on_move_played("d2d4")
            qtbot.waitUntil(
                lambda: 1 in page._move_assessments and page.variations.count() > 0,
                timeout=6000,
            )

            attempts = QuizRepository(database).history()
            assert len(attempts) == 1
            assert attempts[0].classification is not None
            assert page.evaluation_bar.score_cp is not None
            assert "Evaluation:" in page.eval_label.text()
        finally:
            page.close()


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_training_page_multi_move_quiz_plays_engine_reply_and_increments_streak(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "multimove_training.db") as database:
        database.migrate()
        settings = SettingsRepository(database)
        settings.set("engine.depth", 4)
        settings.set("engine.movetime_ms", 120)
        settings.set("engine.multipv", 2)

        game_id = GameRepository(database).create("Alice", "Bob", "*", chess.STARTING_FEN, "", "review")
        MoveRepository(database).add(
            game_id=game_id,
            ply=1,
            position_fen=chess.STARTING_FEN,
            move_uci="d2d4",
            san="d4",
            best_move="g1f3",
            eval_before=30,
            eval_after=-80,
            eval_loss=110,
            variations=[{"multipv": 1, "score_white_cp": 30, "pv": ["g1f3", "e7e6"]}],
            explanation="Ng1-f3 is the strongest Atomic opening move.",
            classification="mistake",
            category="opening_development",
        )

        page = TrainingPage(database, engine_path=ENGINE_PATH)
        qtbot.addWidget(page)
        try:
            page.quiz_moves_spin.setValue(2)
            page.generate_button.click()

            # Move 1: player plays g1f3 -> engine should reply automatically (ply becomes 2)
            page._on_move_played("g1f3")
            qtbot.waitUntil(
                lambda: page.session is not None and (page.session.ply == 2 or page.quiz_completed),
                timeout=6000,
            )
            if not page.quiz_completed:
                qtbot.waitUntil(
                    lambda: page.session.fen() in page._position_analyses,
                    timeout=6000,
                )
                best2 = page._position_analyses[page.session.fen()].best_move
                page._on_move_played(best2)
                qtbot.waitUntil(lambda: page.quiz_completed, timeout=6000)

            assert "Congratulations" in page.prompt.text()
            assert page.play_vs_computer_btn.isEnabled() is True
            assert page.service.statistics().current_streak >= 1
        finally:
            page.close()
