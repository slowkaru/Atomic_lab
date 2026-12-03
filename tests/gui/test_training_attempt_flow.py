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
from atomic_lab.gui.board_widget import ArrowSpec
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
        assert page.board.threat_arrows == []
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
        assert page.board.threat_arrows == []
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
        page.board.set_threat_arrows([ArrowSpec("a2a3", color="#d9534f")])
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
        assert page.board.threat_arrows == []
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


def test_incorrect_move_shows_only_genuine_threats_not_the_solution(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "threats.db") as database:
        database.migrate()
        _seed_mistake(database)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        page._on_move_played("d2d4")

        assert page.session is not None and page.current_quiz is not None
        position_fen = page.session.fen()
        assert page.session.board.turn == chess.BLACK
        assert page.session.board.fen() == position_fen
        score = chess.engine.PovScore(chess.engine.Cp(20), chess.WHITE)
        white_turn_analysis = PositionAnalysis(
            fen=position_fen.replace(" b ", " w "),
            depth=8,
            nodes=200,
            variations=(
                EngineVariation(1, score, ("b1c3",)),
                EngineVariation(2, score, ("g1f3",)),
            ),
        )
        page.engine_service = object()
        submitted_fens: list[str] = []
        page._submit_engine_request = lambda fen, _callback: submitted_fens.append(fen)
        page._request_quiz_threat_analysis(position_fen)
        assert submitted_fens == [position_fen]

        threat_analysis = PositionAnalysis(
            fen=position_fen,
            depth=8,
            nodes=200,
            variations=(
                EngineVariation(1, score, ("b1c3",)),
                EngineVariation(2, score, ("g1f3",)),
                EngineVariation(3, score, ("d2d4",)),
                EngineVariation(4, score, ("e7e5",)),
                EngineVariation(5, score, ("d7d5",)),
            ),
        )

        page._apply_quiz_threat_analysis(position_fen, page.current_quiz.id, threat_analysis)

        # Legal but quiet opponent continuations are not tactical threats.
        assert page.board.threat_arrows == []
        assert page.board.best_move is None

        page._apply_quiz_threat_analysis(position_fen, page.current_quiz.id, white_turn_analysis)
        assert page.board.threat_arrows == []

        tactical_fen = "4r1k1/8/8/8/8/8/4P3/4K3 b - - 0 1"
        page.session.load_fen(tactical_fen)
        page._sync_board_and_history()
        page._request_quiz_threat_analysis(tactical_fen)
        assert submitted_fens == [position_fen, tactical_fen]
        tactical_analysis = PositionAnalysis(
            fen=tactical_fen,
            depth=8,
            nodes=200,
            variations=(EngineVariation(1, score, ("e8e2",)),),
        )
        page._apply_quiz_threat_analysis(tactical_fen, page.current_quiz.id, tactical_analysis)
        page.engine_service = None
        threat = chess.Move.from_uci(page.board.threat_arrows[0].uci)
        assert page.board.threat_arrows[0].uci == "e8e2"
        assert threat in page.session.board.legal_moves
        assert page.session.board.piece_at(threat.from_square).color == chess.BLACK
        after_threat = page.session.board.copy()
        after_threat.push(threat)
        assert after_threat.outcome().winner == chess.BLACK

        page._apply_quiz_threat_analysis(
            tactical_fen,
            page.current_quiz.id,
            PositionAnalysis(
                fen=tactical_fen,
                depth=8,
                nodes=200,
                variations=(EngineVariation(1, score, ("e2e4",)),),
            ),
        )
        assert page.board.threat_arrows == []

        # An empty engine result must not produce guessed arrows.
        page._apply_quiz_threat_analysis(
            tactical_fen,
            page.current_quiz.id,
            PositionAnalysis(fen=tactical_fen, depth=0, nodes=0, variations=()),
        )
        assert page.board.threat_arrows == []

        page.hint_level = 1
        page._apply_quiz_threat_analysis(tactical_fen, page.current_quiz.id, tactical_analysis)
        assert page.board.threat_arrows == []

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
