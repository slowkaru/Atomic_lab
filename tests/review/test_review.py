from __future__ import annotations

import json
import threading

import chess
import chess.engine
import chess.variant
import pytest

from atomic_lab.ai.coach import CoachExplanation
from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.domain.game import GameSession
from atomic_lab.engine.uci import AnalysisCancelled, EngineError, EngineSettings
from atomic_lab.review.service import GameReviewService
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    ExplanationCache,
    GameRepository,
    MoveRepository,
    StatisticsRepository,
)


class FakeEngine:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def analyse(
        self,
        fen: str,
        settings: EngineSettings,
        cancel_event: threading.Event | None = None,
    ) -> PositionAnalysis:
        self.calls.append(fen)
        board = chess.variant.AtomicBoard(fen)
        move = next(iter(board.legal_moves))
        score = 20 if board.turn == chess.WHITE else -20
        return PositionAnalysis(
            fen=fen,
            depth=8,
            nodes=100,
            variations=(
                EngineVariation(
                    multipv=1,
                    score_white=chess.engine.PovScore(chess.engine.Cp(score), chess.WHITE),
                    pv=(move.uci(),),
                ),
            ),
        )


class FakeCoach:
    def __init__(self) -> None:
        self.categories: list[str | None] = []

    def explain(self, assessment, category=None) -> CoachExplanation:
        self.categories.append(category)
        return CoachExplanation(
            text=f"Explanation for {assessment.played_move}",
            source="offline",
        )


def test_review_analyses_every_move_for_both_players_and_persists() -> None:
    session = GameSession()
    session.play("e2e4")
    session.play("e7e5")
    engine = FakeEngine()
    coach = FakeCoach()

    with Database(":memory:") as database:
        database.migrate()
        service = GameReviewService(engine, database, coach)
        progress: list[int] = []
        result = service.review_session(
            session,
            white="Alice",
            black="Bob",
            result="*",
            progress=lambda current, total, move: progress.append(current),
        )

        game = GameRepository(database).get(result.game_id)
        moves = MoveRepository(database).for_game(result.game_id)
        stats = StatisticsRepository(database).summary()

    assert game is not None
    assert game.white == "Alice"
    assert len(result.moves) == 2
    assert [move.assessment.mover for move in result.moves] == [chess.WHITE, chess.BLACK]
    assert len(engine.calls) == 3
    assert len(coach.categories) == 2
    assert progress == [1, 2]
    assert len(moves) == 2
    assert stats.total_games == 1
    assert stats.total_moves == 2
    assert json.loads(moves[0].variations_json)[0]["pv"]


def test_review_pgn_uses_headers_and_saves_source() -> None:
    pgn = """[White "Alice"]
[Black "Bob"]
[Result "1-0"]
[Variant "Atomic"]

1. e4 e5 1-0
"""
    with Database(":memory:") as database:
        database.migrate()
        service = GameReviewService(FakeEngine(), database, FakeCoach())

        result = service.review_pgn(pgn, source="pgn-test")
        game = GameRepository(database).get(result.game_id)

    assert game is not None
    assert game.source == "pgn-test"
    assert game.result == "1-0"
    assert len(result.moves) == 2


def test_review_reuses_previous_position_analysis() -> None:
    session = GameSession()
    session.play("d2d4")
    session.play("d7d5")
    engine = FakeEngine()

    with Database(":memory:") as database:
        database.migrate()
        GameReviewService(engine, database, FakeCoach()).review_session(session)

    assert engine.calls[1] == session.records[0].after_fen
    assert engine.calls[1] == session.records[1].before_fen


def test_review_cancellation_stops_before_saving_next_move() -> None:
    session = GameSession()
    session.play("e2e4")
    session.play("e7e5")
    cancel = threading.Event()
    cancel.set()

    with Database(":memory:") as database:
        database.migrate()
        service = GameReviewService(FakeEngine(), database, FakeCoach())
        with pytest.raises(AnalysisCancelled):
            service.review_session(session, cancel_event=cancel)

        assert GameRepository(database).count() == 0
        assert MoveRepository(database).search() == []


def test_review_cancellation_removes_partial_game() -> None:
    session = GameSession()
    session.play("e2e4")
    session.play("e7e5")
    cancel = threading.Event()

    with Database(":memory:") as database:
        database.migrate()
        service = GameReviewService(FakeEngine(), database, FakeCoach())

        def cancel_after_first_move(current: int, total: int, move) -> None:
            cancel.set()

        with pytest.raises(AnalysisCancelled):
            service.review_session(
                session,
                progress=cancel_after_first_move,
                cancel_event=cancel,
            )

        assert GameRepository(database).count() == 0
        assert MoveRepository(database).search() == []


class _FailingFakeEngine:
    """Fake engine that raises EngineError for a designated position FEN."""

    def __init__(self, fail_fen: str | None = None) -> None:
        self.fail_fen = fail_fen
        self.calls: list[str] = []

    def analyse(
        self,
        fen: str,
        settings: EngineSettings,
        cancel_event: threading.Event | None = None,
    ) -> PositionAnalysis:
        self.calls.append(fen)
        if fen == self.fail_fen:
            raise EngineError("simulated non-Atomic best move")
        board = chess.variant.AtomicBoard(fen)
        move = next(iter(board.legal_moves))
        score = 20 if board.turn == chess.WHITE else -20
        return PositionAnalysis(
            fen=fen,
            depth=8,
            nodes=100,
            variations=(
                EngineVariation(
                    multipv=1,
                    score_white=chess.engine.PovScore(chess.engine.Cp(score), chess.WHITE),
                    pv=(move.uci(),),
                ),
            ),
        )


def test_review_one_bad_position_does_not_abort_entire_game() -> None:
    session = GameSession()
    session.play("e2e4")
    session.play("e7e5")
    session.play("g1f3")
    # This single position is shared by two moves: it is the "after" position of 1.e4
    # and the "before" position of 1...e5. Both moves genuinely depend on it, so both
    # must be flagged incomplete (the engine cannot evaluate the position, so neither
    # move may be assessed or classified as a mistake).
    fail_fen = session.records[1].before_fen

    engine = _FailingFakeEngine(fail_fen=fail_fen)
    coach = FakeCoach()

    with Database(":memory:") as database:
        database.migrate()
        service = GameReviewService(engine, database, coach)
        result = service.review_session(session, white="Alice", black="Bob", result="*")
        saved_games = GameRepository(database).count()

    # Every move was still reviewed; the game was not aborted by the bad position.
    assert len(result.moves) == 3
    classifications = [m.assessment.classification for m in result.moves]
    assert "analysis_incomplete" in classifications
    incomplete = [
        m for m in result.moves if m.assessment.classification == "analysis_incomplete"
    ]
    # The two moves sharing the bad position are flagged; the unrelated third is not.
    assert len(incomplete) == 2
    assert {m.record.ply for m in incomplete} == {1, 2}
    for move in incomplete:
        assert move.assessment.eval_loss == 0
        assert move.assessment.best_move == move.assessment.played_move
    # The game was saved (not deleted) despite the failing position.
    assert saved_games == 1
    # The engine really was asked to evaluate the failing position (no silent fabrication).
    assert fail_fen in engine.calls
