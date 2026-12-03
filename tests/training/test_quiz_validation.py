"""Feature 4 acceptance: quizzes must not be generated from hopeless positions.

A puzzle whose solver is already facing an unavoidable forced mate is not a
puzzle. These tests cover the position validator directly and through the
generation paths, and assert that defensible (or winning-by-force) positions are
still accepted. Atomic terminal conditions are handled via the real variant.
"""

from __future__ import annotations

import chess
import chess.engine
import chess.variant

from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.engine.uci import EngineSettings
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, ImportRepository, MoveRepository, QuizRepository
from atomic_lab.training.service import TrainingService


START = chess.STARTING_FEN
# Black is checkmated: the position is over and has no legal moves.
CHECKMATE_FEN = "7k/6Q1/5K2/8/8/8/8/8 b - - 0 1"


def _fen_after(moves: str) -> str:
    board = chess.variant.AtomicBoard()
    for uci in moves.split():
        board.push_uci(uci)
    return board.fen()


def _analysis(fen: str, *, depth: int = 12, mate_for_white: int | None = None, cp: int = 25,
              complete: bool = True) -> PositionAnalysis:
    if mate_for_white is not None:
        score = chess.engine.PovScore(chess.engine.Mate(mate_for_white), chess.WHITE)
    else:
        score = chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE)
    return PositionAnalysis(
        fen=fen,
        depth=depth,
        nodes=1_000,
        variations=(EngineVariation(multipv=1, score_white=score, pv=("e2e4",)),),
        analysis_complete=complete,
    )


def _service() -> TrainingService:
    database = Database(":memory:")
    database.migrate()
    return TrainingService(database)


# -- validator --------------------------------------------------------------


def test_terminal_checkmate_position_is_rejected() -> None:
    service = _service()
    reason = service._quiz_position_rejection_reason(CHECKMATE_FEN, _analysis(CHECKMATE_FEN))
    assert reason is not None


def test_forced_mate_against_the_solver_is_rejected() -> None:
    service = _service()
    # White to move and White is mated by force -> unfair puzzle.
    reason = service._quiz_position_rejection_reason(START, _analysis(START, mate_for_white=-2))
    assert reason == "forced_loss"


def test_solver_winning_forced_mate_is_kept() -> None:
    service = _service()
    # White to move and White can force mate -> perfectly good puzzle.
    reason = service._quiz_position_rejection_reason(START, _analysis(START, mate_for_white=2))
    assert reason is None


def test_defensible_position_is_kept() -> None:
    service = _service()
    assert service._quiz_position_rejection_reason(START, _analysis(START, cp=-40)) is None


def test_incomplete_analysis_is_rejected_conservatively() -> None:
    service = _service()
    reason = service._quiz_position_rejection_reason(START, _analysis(START, complete=False))
    assert reason == "unreliable_analysis"


def test_shallow_analysis_is_rejected_conservatively() -> None:
    service = _service()
    reason = service._quiz_position_rejection_reason(START, _analysis(START, depth=3))
    assert reason == "unreliable_analysis"


def test_missing_analysis_is_rejected() -> None:
    service = _service()
    assert service._quiz_position_rejection_reason(START, None) == "unreliable_analysis"


def test_illegal_fen_is_rejected() -> None:
    service = _service()
    assert service._quiz_position_rejection_reason("not a fen", None) == "illegal_position"


def test_verdicts_are_cached_by_fen() -> None:
    service = _service()
    service._quiz_position_rejection_reason(START, _analysis(START))
    assert START in service._quiz_validation_cache


def test_stored_analysis_round_trips_mate_scores() -> None:
    # -998000 mirrors the mate encoding used by rules._score_value.
    stored = '[{"multipv": 1, "score_white_cp": -998000, "pv": ["e2e4"]}]'
    analysis = TrainingService._stored_position_analysis(START, stored)
    assert analysis is not None
    service = _service()
    assert service._quiz_position_rejection_reason(START, analysis) == "forced_loss"


# -- generation integration -------------------------------------------------


def _add_mistake(database: Database, *, fen: str, ply: int, move_uci: str, best_move: str,
                 variations: list[dict], eval_loss: int = 150) -> int:
    game_id = GameRepository(database).create("White", "Black", "*", fen, "", "test")
    return MoveRepository(database).add(
        game_id=game_id,
        ply=ply,
        position_fen=fen,
        move_uci=move_uci,
        san=move_uci,
        best_move=best_move,
        eval_before=20,
        eval_after=20 - eval_loss,
        eval_loss=eval_loss,
        variations=variations,
        explanation="Engine explanation",
        classification="mistake",
        category="king_explosion_risk",
    )


def test_generate_rejects_a_forced_loss_candidate() -> None:
    with Database(":memory:") as database:
        database.migrate()
        _add_mistake(
            database,
            fen=START,
            ply=1,
            move_uci="d2d4",
            best_move="e2e4",
            variations=[{"multipv": 1, "score_white_cp": -998000, "pv": ["e2e4"]}],
        )
        quizzes = TrainingService(database).generate("mistakes", count=1)

    assert quizzes == []


def test_generate_skips_the_lost_position_and_returns_the_next_one() -> None:
    after_e4 = _fen_after("e2e4")
    with Database(":memory:") as database:
        database.migrate()
        # White is already lost here (evaluated with a higher eval_loss so it is
        # considered first).
        _add_mistake(
            database,
            fen=START,
            ply=1,
            move_uci="d2d4",
            best_move="e2e4",
            variations=[{"multipv": 1, "score_white_cp": -998000, "pv": ["e2e4"]}],
            eval_loss=250,
        )
        # Defensible Black-to-move position -> stays eligible.
        _add_mistake(
            database,
            fen=after_e4,
            ply=2,
            move_uci="e7e5",
            best_move="b8c6",
            variations=[{"multipv": 1, "score_white_cp": -30, "pv": ["b8c6"]}],
            eval_loss=120,
        )
        quizzes = TrainingService(database).generate("mistakes", count=1)

    assert len(quizzes) == 1
    assert quizzes[0].position_fen == after_e4
    assert quizzes[0].best_move == "b8c6"


class _CorpusEngine:
    def __init__(self, mate_for_white: int | None) -> None:
        self.mate_for_white = mate_for_white
        self.calls = 0

    def analyse(self, fen: str, settings: EngineSettings, cancel_event=None) -> PositionAnalysis:
        self.calls += 1
        return _analysis(fen, mate_for_white=self.mate_for_white)


def _add_corpus_position(database: Database) -> None:
    imports = ImportRepository(database)
    job_id = imports.create_job("local_pgn", "corpus.pgn")
    game_id = imports.add_game(
        job_id=job_id,
        source_kind="local_pgn",
        source_game_id=None,
        white="Alice",
        black="Bob",
        result="1-0",
        variant="Atomic",
        played_at=None,
        pgn_hash="corpus-hash-validation",
    )
    assert game_id is not None
    imports.add_position(game_id, 1, START, "d2d4", "1-0")


def test_generate_lichess_rejects_forced_loss_position() -> None:
    with Database(":memory:") as database:
        database.migrate()
        _add_corpus_position(database)
        engine = _CorpusEngine(mate_for_white=-2)
        result = TrainingService(database).generate_lichess(engine, count=1, settings=EngineSettings())

    assert engine.calls == 1
    assert result.quizzes == []


def test_generate_lichess_keeps_winning_forced_mate_position() -> None:
    with Database(":memory:") as database:
        database.migrate()
        _add_corpus_position(database)
        engine = _CorpusEngine(mate_for_white=2)
        result = TrainingService(database).generate_lichess(engine, count=1, settings=EngineSettings())
        quiz = QuizRepository(database).get(result.quizzes[0].id) if result.quizzes else None

    assert len(result.quizzes) == 1
    assert quiz is not None
    assert quiz.best_move == "e2e4"
