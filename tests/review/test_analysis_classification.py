"""Regression tests for move classifications in the Analysis tab.

Root cause locked by these tests: the Analysis move list only classified a move
that the user played *live* (``_move_analysis_done``); a *loaded* game (Lichess or
Chess.com) was rendered by ``_refresh_board`` with no classification at all. The
classifications the user saw for Lichess came from the separate Game Review tab
(``GameReviewService``).

The fix reuses that exact pipeline (``GameReviewService`` -> ``assess_move`` +
``categorize_mistake``) for the loaded game and renders a per-ply badge in the
Analysis history. These tests assert:

* the history renderer shows a classification badge when an assessment exists,
* it never fabricates a badge for incomplete/missing analyses,
* Chess.com and an equivalent Lichess PGN classify identically (same logic),
* qualifying mistakes are persisted so the training system can reuse them.

Engine-backed tests are skipped when the bundled Fairy-Stockfish binary is absent.
"""

from __future__ import annotations

from types import SimpleNamespace

import chess
import pytest

from atomic_lab.ai.coach import Coach, CoachExplanation
from atomic_lab.domain.analysis import MoveAssessment
from atomic_lab.engine.uci import EngineSettings, UCIEngine
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.gui.theme import CLASSIFICATION_COLORS
from atomic_lab.review.pgn import export_session, parse_pgn
from atomic_lab.review.service import GameReviewService
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import MoveRepository

from tests.engine.test_uci import ENGINE_PATH
from tests.review.test_pgn_atomic_regression import REAL_CHESSCOM_ATOMIC_PGN


def _page_with_assessments(assessments: dict[int, MoveAssessment]) -> AnalysisPage:
    """Build an AnalysisPage shell without constructing any Qt widgets."""
    page = AnalysisPage.__new__(AnalysisPage)
    page._assessments_by_ply = assessments
    return page


def test_history_entry_shows_classification_badge() -> None:
    record = SimpleNamespace(ply=3, mover=chess.WHITE, san="Nf3")
    assessment = SimpleNamespace(classification="mistake")
    page = _page_with_assessments({3: assessment})

    text, color = page._history_entry(record)

    assert "[mistake]" in text
    assert text.startswith("2. Nf3")
    assert color == CLASSIFICATION_COLORS.get("mistake")


def test_history_entry_never_fabricates_incomplete_or_missing() -> None:
    record = SimpleNamespace(ply=1, mover=chess.WHITE, san="e4")

    # No assessment for this ply -> no badge, no colour.
    text, color = _page_with_assessments({})._history_entry(record)
    assert text == "1. e4"
    assert color is None

    # Incomplete engine analysis -> classified as analysis_incomplete -> no badge.
    incomplete = SimpleNamespace(classification="analysis_incomplete")
    text, color = _page_with_assessments({1: incomplete})._history_entry(record)
    assert text == "1. e4"
    assert color is None


class _NoopCoach(Coach):
    """Coach stand-in that never calls a provider (deterministic review)."""

    def __init__(self) -> None:  # noqa: D107 - intentionally minimal
        pass

    def explain(self, assessment: MoveAssessment, category=None) -> CoachExplanation:  # type: ignore[override]
        return CoachExplanation(text="noop", source="noop")


def _equivalent_lichess_pgn() -> str:
    """Return a Lichess-style (standard-coordinate) Atomic PGN of the same game."""
    parsed = parse_pgn(REAL_CHESSCOM_ATOMIC_PGN)
    headers = parsed.headers
    return export_session(
        parsed.session,
        white=headers.get("White", "White"),
        black=headers.get("Black", "Black"),
        result=headers.get("Result", "*"),
    )


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_chesscom_and_lichess_classify_identically() -> None:
    """Both sources must use the same assessment logic and agree per ply."""
    chesscom = REAL_CHESSCOM_ATOMIC_PGN
    lichess = _equivalent_lichess_pgn()

    # Sanity: the two PGNs really are the same move order.
    assert [r.move_uci for r in parse_pgn(chesscom).session.records] == [
        r.move_uci for r in parse_pgn(lichess).session.records
    ]

    settings = EngineSettings()
    com_db = Database(":memory:")
    com_db.migrate()
    lichess_db = Database(":memory:")
    lichess_db.migrate()
    with UCIEngine(ENGINE_PATH) as engine:
        com_result = GameReviewService(
            engine, com_db, _NoopCoach(), settings
        ).review_pgn(chesscom, source="analysis")
        lichess_result = GameReviewService(
            engine, lichess_db, _NoopCoach(), settings
        ).review_pgn(lichess, source="analysis")

    com_by_ply = {m.record.ply: m.assessment.classification for m in com_result.moves}
    lichess_by_ply = {m.record.ply: m.assessment.classification for m in lichess_result.moves}

    assert com_by_ply == lichess_by_ply
    # Every played move received a real classification (none left unclassified).
    assert set(com_by_ply) == set(range(1, len(com_by_ply) + 1))
    assert all(value for value in com_by_ply.values())


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_classification_persists_mistakes_for_training_reuse() -> None:
    """The classification pass persists move analyses the training system reads."""
    database = Database(":memory:")
    database.migrate()
    settings = EngineSettings()

    with UCIEngine(ENGINE_PATH) as engine:
        service = GameReviewService(engine, database, _NoopCoach(), settings)
        result = service.review_pgn(REAL_CHESSCOM_ATOMIC_PGN, source="analysis")

    moves = MoveRepository(database)
    stored = moves.for_game(result.game_id)
    assert len(stored) == len(result.moves)
    assert all(record.classification for record in stored)

    # Qualifying mistakes are queryable through the same repository the training
    # system uses (no separate Chess.com store).
    mistakes = moves.search(classification="mistake", limit=500)
    blunders = moves.search(classification="blunder", limit=500)
    inaccuracies = moves.search(classification="inaccuracy", limit=500)
    qualifying = len(mistakes) + len(blunders) + len(inaccuracies)
    # This game contains a decisive king-capture finish, so at least one move is
    # a qualifying mistake available to the trainer.
    assert qualifying >= 1