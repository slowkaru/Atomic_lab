"""Regression test for a real Chess.com 2PC Atomic PGN (game 113899239).

This PGN was reported to intermittently trigger Fairy-Stockfish "non-Atomic
bestmove" / "non-Atomic variation" errors during review. The test locks the
full pipeline for this concrete game:

    PGN parse -> 2PC board reconstruction -> per-position engine analysis
    -> full GameReviewService review (with move persistence)

It guarantees the game can always be analysed without ever accepting an
illegal (non-Atomic) engine move, and that the final king-capture position is
treated as terminal. The engine-backed tests are skipped when the bundled
Fairy-Stockfish binary is unavailable; the parsing/reconstruction test always
runs.
"""

from __future__ import annotations

import chess
import chess.variant
import pytest

from atomic_lab.ai.coach import Coach, CoachExplanation
from atomic_lab.domain.analysis import MoveAssessment
from atomic_lab.engine.uci import (
    EngineSettings,
    UCIEngine,
    validate_atomic_pv,
)
from atomic_lab.review.pgn import parse_pgn
from atomic_lab.review.service import GameReviewService
from atomic_lab.storage.database import Database

from tests.engine.test_uci import ENGINE_PATH

# Real Chess.com "Atomic EnPassant Play4Mate" game. 2PC coordinates are mapped
# to the standard 8x8 board by the existing parser (d4..k11 -> a1..h8).
REAL_CHESSCOM_ATOMIC_PGN = """[GameNr "113899239"]
[TimeControl "10+0"]
[Variant "FFA"]
[RuleVariants "Atomic EnPassant Play4Mate"]
[StartFen4 "2PC"]
[White "slowkaro"]
[WhiteElo "2012"]
[Black "chichenplayschess"]
[BlackElo "1524"]
[Result "1-0"]
[Termination "King captured \u2022 1-0"]
[Site "www.chess.com/variants/atomic/game/113899239"]
[Date "Tue Dec 01 2026 09:54:59 GMT+0000 (Coordinated Universal Time)"]
[CurrentMove "15"]

1. Nj4-i6 .. i10-i9
2. Ne4-f6 .. h10-h8
3. h5-h7 .. Bi11-e7
4. Ni6-j8 .. Be7xNf6
5. Nj8-i10 .. Qg11-h10
6. Ni10-g9+ .. f10xNg9
7. g5-g7 .. h8xg7
8. Qg4xg10#
"""

# The exact UCI move order the 2PC reconstruction must produce.
EXPECTED_UCI = [
    "g1f3", "f7f6", "b1c3", "e7e5", "e2e4", "f8b4", "f3g5", "b4c3",
    "g5f7", "d8e7", "f7d6", "c7d6", "d2d4", "e5d4", "d1d7",
]


def test_parse_and_reconstruct_real_chesscom_pgn() -> None:
    """The PGN must parse and reconstruct to a legal Atomic game (no engine)."""
    parsed = parse_pgn(REAL_CHESSCOM_ATOMIC_PGN)

    assert parsed.initial_fen == chess.variant.AtomicBoard().fen()
    assert [rec.move_uci for rec in parsed.session.records] == EXPECTED_UCI
    # Variant / RuleVariants / StartFen4 metadata is preserved (PGN4 recognition).
    assert parsed.headers.get("Variant") == "FFA"
    assert "Atomic" in parsed.headers.get("RuleVariants", "")
    assert parsed.headers.get("StartFen4") == "2PC"

    # Every reconstructed position must be a legal Atomic position, and the
    # final position (king captured) must be terminal.
    board = chess.variant.AtomicBoard(parsed.initial_fen)
    for rec in parsed.session.records:
        assert rec.before_fen == board.fen()
        move = chess.Move.from_uci(rec.move_uci)
        assert move in board.legal_moves
        board.push(move)
    assert rec.after_fen == board.fen()
    assert board.is_game_over()


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_real_engine_analyses_every_position_of_real_pgn() -> None:
    """No position of the game may yield an illegal bestmove or variation."""
    parsed = parse_pgn(REAL_CHESSCOM_ATOMIC_PGN)
    settings = EngineSettings()

    with UCIEngine(ENGINE_PATH) as engine:
        assert engine.atomic_verified and engine.nnue_verified

        positions = []
        for rec in parsed.session.records:
            positions.append(rec.before_fen)
            positions.append(rec.after_fen)

        for fen in positions:
            board = chess.variant.AtomicBoard(fen)
            result = engine.analyse(fen, settings)

            if board.is_game_over():
                # Terminal king-capture position: complete, no variations, and
                # never a fabricated move.
                assert result.analysis_complete is True
                assert result.variations == ()
                continue

            assert result.analysis_complete is True
            assert result.variations, f"no variations for {fen}"
            legal = {move.uci() for move in board.legal_moves}
            # The engine's best move must be a legal Atomic move (never accepted
            # otherwise), and every reported PV must be fully legal in Atomic.
            assert result.best_move in legal, (fen, result.best_move)
            assert result.diagnostic is None, (fen, result.diagnostic)
            for line in result.variations:
                assert line.pv
                assert validate_atomic_pv(board, line.pv), (fen, line.pv)


class _NoopCoach(Coach):
    """Coach stand-in that never calls a provider (deterministic review)."""

    def __init__(self) -> None:  # noqa: D107 - intentionally minimal
        pass

    def explain(self, assessment: MoveAssessment, category=None) -> CoachExplanation:  # type: ignore[override]
        return CoachExplanation(text="noop", source="noop")


class _OfflineCoach(Coach):
    """Real Coach with no provider configured -> uses factual_summary (offline).

    This exercises the exact code path that historically raised
    "Position analysis contains no engine variations" on terminal
    king-capture positions.
    """

    def __init__(self, database: Database) -> None:
        from atomic_lab.ai.config import AISettings
        from atomic_lab.ai.credentials import CredentialStore
        from atomic_lab.storage.repositories import ExplanationCache

        class _NoKeys(CredentialStore):
            def get(self, provider):  # type: ignore[override]
                return None

        super().__init__(AISettings(), _NoKeys(), ExplanationCache(database))


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_full_review_of_real_pgn_completes_without_error() -> None:
    """The entire game must review end-to-end and persist every move."""
    database = Database(":memory:")
    database.migrate()
    settings = EngineSettings()

    with UCIEngine(ENGINE_PATH) as engine:
        service = GameReviewService(engine, database, _NoopCoach(), settings)
        result = service.review_pgn(REAL_CHESSCOM_ATOMIC_PGN, source="review")

    assert len(result.moves) == len(EXPECTED_UCI)
    # The final move is the king capture (Play4Mate) and must be the engine best.
    assert result.moves[-1].record.move_uci == "d1d7"
    assert result.moves[-1].assessment.best_move == "d1d7"
    # Every reviewed position has a played move (non-terminal), so the engine's
    # best move must be a legal Atomic move -- never an illegal recommendation
    # silently accepted as the player's move.
    for reviewed in result.moves:
        legal = {
            m.uci()
            for m in chess.variant.AtomicBoard(reviewed.record.position_fen).legal_moves
        }
        assert reviewed.assessment.best_move in legal, (
            reviewed.record.ply,
            reviewed.assessment.best_move,
        )


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_offline_coach_review_of_king_capture_game_does_not_raise() -> None:
    """Regression: terminal king-capture positions must not raise
    "Position analysis contains no engine variations" via the offline coach."""
    database = Database(":memory:")
    database.migrate()

    with UCIEngine(ENGINE_PATH) as engine:
        service = GameReviewService(engine, database, _OfflineCoach(database), EngineSettings())
        result = service.review_pgn(REAL_CHESSCOM_ATOMIC_PGN, source="review")

    assert len(result.moves) == len(EXPECTED_UCI)
    # The terminal final move still gets a factual (offline) explanation.
    assert result.moves[-1].explanation.text