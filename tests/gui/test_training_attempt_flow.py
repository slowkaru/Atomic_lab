"""Regression tests for Feature 5 (no auto-reveal + hint arrow) and Feature 6
(``← Try Again``) on the Training page.

These tests run in *offline* mode (``engine_path=None``) so they are fully
deterministic and never depend on the Fairy-Stockfish binary.
"""

from __future__ import annotations

from pathlib import Path

import chess
import chess.engine
import pytest

from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.gui.training_page import TrainingPage
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    GameRepository,
    MoveRepository,
    QuizRepository,
)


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


def _make_page(qtbot, tmp_path: Path, name: str) -> TrainingPage:
    database = Database(tmp_path / name)
    database.migrate()
    _seed_mistake(database)
    page = TrainingPage(database, engine_path=None)
    qtbot.addWidget(page)
    page.resize(1100, 760)
    page.show()
    page.generate_button.click()
    return page


# --------------------------------------------------------------------------- #
# Feature 5 — Training must not auto-reveal the solution
# --------------------------------------------------------------------------- #


def test_hint_reveals_move_arrow_without_playing_the_move(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "hint.db") as database:
        database.migrate()
        _seed_mistake(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        assert page.session is not None and page.session.ply == 0

        # Level 1 only highlights the origin square.
        page.hint_button.click()
        assert page.board.hint_square == chess.E2
        assert page.board.best_move is None

        # Level 2 reveals the correct move as an origin -> destination arrow.
        page.hint_button.click()
        assert page.board.hint_square is None
        assert page.board.best_move == "e2e4"

        # The hint is only drawn - the move is never executed on the board.
        assert page.session.ply == 0
        assert page.board.board.fen() == chess.STARTING_FEN
        page.close()


def test_correct_move_does_not_auto_reveal_the_solution(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "correct.db") as database:
        database.migrate()
        _seed_mistake(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()

        page._on_move_played("e2e4")

        assert page.quiz_completed is True
        # Solving the quiz must not push the engine's move/line onto the board.
        assert page.board.best_move is None
        assert page.board.secondary_move is None
        page.close()


def test_incorrect_move_does_not_auto_reveal_the_solution(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "wrong.db") as database:
        database.migrate()
        _seed_mistake(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()

        page._on_move_played("d2d4")

        assert page.quiz_failed is True
        assert page.board.best_move is None
        assert page.board.secondary_move is None
        # Neither the prompt nor the feedback panel names the solution.
        assert "e2e4" not in page.prompt.text()
        assert "e2e4" not in page.explanation.toPlainText()
        assert page.try_again_button.isEnabled() is True
        page.close()


# --------------------------------------------------------------------------- #
# Feature 6 — ``← Try Again``
# --------------------------------------------------------------------------- #


def test_try_again_is_disabled_until_an_incorrect_attempt(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "disabled.db") as database:
        database.migrate()
        _seed_mistake(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()

        assert page.try_again_button.isEnabled() is False
        page.close()


def test_try_again_restores_position_and_reactivates_the_quiz(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "retry.db") as database:
        database.migrate()
        source_move_id = _seed_mistake(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()

        page._on_move_played("d2d4")
        assert page.quiz_failed is True
        assert page.session is not None and page.session.ply == 1
        assert page.try_again_button.isEnabled() is True
        quiz_id = page.current_quiz.id

        page.try_again_button.click()

        # Exact previous board position and side to move are restored.
        assert page.session.ply == 0
        assert page.board.board.fen() == chess.STARTING_FEN
        assert page.session.board.turn == chess.WHITE
        assert page.move_history.currentRow() == 0
        # Incorrect feedback is cleared and the quiz is active again.
        assert page.quiz_failed is False
        assert page.quiz_completed is False
        assert page.answered is False
        assert page.board.best_move is None
        assert page.class_label.text() == "Classification: —"
        assert page.try_again_button.isEnabled() is False
        # It never advances to the next puzzle ...
        assert page.current_quiz.id == quiz_id
        # ... and never touches saved data.
        assert MoveRepository(database).get(source_move_id) is not None
        assert QuizRepository(database).get(quiz_id) is not None

        # The learner can now solve it and the retry is evaluated normally.
        page._on_move_played("e2e4")
        assert page.quiz_completed is True
        page.close()


def test_try_again_returns_to_the_latest_decision_point(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "multistep.db") as database:
        database.migrate()
        _seed_mistake(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.quiz_moves_spin.setValue(3)
        page.generate_button.click()

        # One solved step, the engine's reply, then an incorrect continuation.
        page.session.play("e2e4")
        page.session.play("e7e5")
        page.session.play("a2a3")
        page.player_moves_done = 1
        page.quiz_failed = True
        page._arm_try_again(page.session.ply - 1)
        page._sync_board_and_history()
        decision_fen = page.session.records[1].after_fen

        page.try_again_button.click()

        # The completed step is preserved and we are back at the decision point.
        assert page.session.ply == 2
        assert page.session.fen() == decision_fen
        assert page.board.board.fen() == decision_fen
        assert page.player_moves_done == 1
        assert page.quiz_failed is False
        assert page.board.best_move is None
        page.close()


# --------------------------------------------------------------------------- #
# Phase 1 — a Good alternative is accepted with a distinct BLUE best-move arrow
# --------------------------------------------------------------------------- #

# White: Kh1, Pe2. Black: Ke8, Ra2. White to move; e2-e3 is the engine's top
# choice and h1-g1 is a sound alternative that loses almost no winning chances.
GOOD_FEN = "4k3/8/8/8/8/8/r3P3/7K w - - 0 1"
GOOD_BEST_UCI = "e2e3"
GOOD_ALT_UCI = "h1g1"
GOOD_STORED_UCI = "h1h2"


def _analysis(fen: str, pv: tuple[str, ...], *, cp: int = 0) -> PositionAnalysis:
    variation = EngineVariation(
        multipv=1,
        score_white=chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE),
        pv=pv,
    )
    return PositionAnalysis(fen=fen, depth=12, nodes=5_000, variations=(variation,))


def _seed_good_alternative(database: Database) -> None:
    game_id = GameRepository(database).create("Alice", "Bob", "*", GOOD_FEN, "", "review")
    MoveRepository(database).add(
        game_id=game_id,
        ply=1,
        position_fen=GOOD_FEN,
        move_uci=GOOD_STORED_UCI,
        san="Kh2",
        best_move=GOOD_BEST_UCI,
        eval_before=30,
        eval_after=-150,
        eval_loss=180,
        variations=[{"multipv": 1, "score_white_cp": 30, "pv": [GOOD_BEST_UCI]}],
        explanation="Engine facts.",
        classification="mistake",
        category="tactics",
    )


def _play_good_alternative(page: TrainingPage, *, auto_reply: bool) -> None:
    """Drive the engine-review path with a Good alternative (not the top move)."""
    assert page.session is not None
    before = _analysis(GOOD_FEN, (GOOD_BEST_UCI,), cp=30)
    page.session.play(GOOD_ALT_UCI)
    after = _analysis(page.session.fen(), ("e8e7",), cp=10)
    page._complete_move_review(
        before, after, GOOD_ALT_UCI, chess.WHITE, 1, False,
        auto_reply=auto_reply, quiz_turn=True,
    )


def test_good_alternative_is_accepted_with_a_blue_best_move_arrow(
    qtbot, tmp_path: Path
) -> None:
    with Database(tmp_path / "good_alt.db") as database:
        database.migrate()
        _seed_good_alternative(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        assert page.session is not None and page.session.ply == 0

        _play_good_alternative(page, auto_reply=False)

        # Accepted as a good move — never failed for differing from the top choice.
        assert page.quiz_failed is False
        assert page.quiz_completed is True
        assert page.player_moves_done == 1
        assert "Good move" in page.prompt.text()
        assert "Incorrect" not in page.prompt.text()
        # The engine's best move is shown as a distinct BLUE arrow.
        assert page.board.best_move_arrow == GOOD_BEST_UCI
        assert page.board.best_move_arrow_color == "#2f6fed"
        assert GOOD_BEST_UCI in page.explanation.toPlainText()
        # Not the red threat arrow, and not a hint arrow claiming the played move was best.
        assert page.board.threat_arrows == []
        assert page.board.best_move is None
        # The puzzle is persisted as solved with a correct attempt.
        assert page.service.completed_quizzes()
        page.close()


def test_good_alternative_does_not_fully_solve_a_multi_step_quiz(
    qtbot, tmp_path: Path
) -> None:
    with Database(tmp_path / "good_alt_multi.db") as database:
        database.migrate()
        _seed_good_alternative(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        assert page.session is not None and page.session.ply == 0

        _play_good_alternative(page, auto_reply=True)

        # A single Good move advances one step but does not solve the multi-step quiz.
        assert page.player_moves_done == 1
        assert page.quiz_completed is False
        assert page.quiz_failed is False
        assert page._awaiting_engine_reply is True
        assert page.board.best_move_arrow == GOOD_BEST_UCI

        # Let the scheduled engine reply apply so no timer leaks into teardown.
        qtbot.waitUntil(lambda: page.session is not None and page.session.ply == 2, timeout=2000)
        assert page.quiz_completed is False
        page.close()


def test_completed_quiz_is_not_regenerated_as_the_next_puzzle(
    qtbot, tmp_path: Path
) -> None:
    with Database(tmp_path / "no_regen.db") as database:
        database.migrate()
        _seed_mistake(database)  # a single mistake -> exactly one puzzle
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()

        page._on_move_played("e2e4")
        assert page.quiz_completed is True
        solved_key = page.current_quiz.puzzle_key

        # Generating again must not offer the same solved puzzle under a new id.
        assert page.service.generate("mistakes", count=1) == []
        assert page.service.quizzes.is_puzzle_completed(solved_key) is True
        page.close()
