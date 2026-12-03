"""Source-independent PGN import regression tests (Chess.com 2PC + Lichess).

These lock the unified import path: every source (Chess.com 2PC "Variants",
Chess.com standard Atomic, Lichess) is parsed through the shared parser,
positions are reconstructed/validated, the variant is preserved, the original
PGN text and source metadata are stored, and the stored game can be reviewed.

The engine-backed test is skipped when the bundled Fairy-Stockfish binary is
unavailable; the parsing/import tests always run.
"""

from __future__ import annotations

import chess
import chess.pgn
import pytest

from atomic_lab.ai.coach import Coach, CoachExplanation
from atomic_lab.domain.analysis import MoveAssessment
from atomic_lab.engine.uci import EngineSettings, UCIEngine
from atomic_lab.importing.pgn_importer import store_atomic_game, store_pgn_text
from atomic_lab.review.service import GameReviewService
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportRepository

from tests.engine.test_uci import ENGINE_PATH
from tests.review.test_pgn_atomic_regression import REAL_CHESSCOM_ATOMIC_PGN


def _new_job(database: Database) -> int:
    database.migrate()
    return ImportRepository(database).create_job("local_pgn", "test:source")


def test_store_pgn_text_imports_chesscom_2pc_and_preserves_original() -> None:
    with Database(":memory:") as database:
        job_id = _new_job(database)
        stored, added = store_pgn_text(
            REAL_CHESSCOM_ATOMIC_PGN,
            ImportRepository(database),
            job_id=job_id,
            source_kind="local_pgn",
        )
        row = database.connection.execute(
            "SELECT variant, pgn, white, black, site FROM imported_games"
        ).fetchone()
        position_count = database.connection.execute(
            "SELECT COUNT(*) AS c FROM imported_positions"
        ).fetchone()["c"]

    assert stored is True
    assert added == 15
    assert row["variant"] == "Atomic"
    # Original PGN text is preserved verbatim (not a lossy re-export).
    assert row["pgn"] == REAL_CHESSCOM_ATOMIC_PGN
    # Source metadata is preserved.
    assert row["white"] == "slowkaro"
    assert row["black"] == "chichenplayschess"
    assert "chess.com" in (row["site"] or "")
    assert position_count == 15


def test_store_pgn_text_never_imports_standard_chess_as_atomic() -> None:
    standard_pgn = (
        '[Event "Test"]\n[White "Alice"]\n[Black "Bob"]\n'
        '[Result "1-0"]\n[Variant "Standard"]\n\n1. e4 e5 2. Nf3 Nc6 1-0\n'
    )
    with Database(":memory:") as database:
        job_id = _new_job(database)
        stored, added = store_pgn_text(
            standard_pgn, ImportRepository(database), job_id=job_id, source_kind="local_pgn"
        )
        count = database.connection.execute(
            "SELECT COUNT(*) AS c FROM imported_games"
        ).fetchone()["c"]

    assert stored is False
    assert added == 0
    assert count == 0


def test_store_pgn_text_distinguishes_4pc_preset_from_2pc() -> None:
    # A 4PC (four-player) preset must not be interpreted as the 2PC Atomic preset.
    four_pc_pgn = REAL_CHESSCOM_ATOMIC_PGN.replace("2PC", "4PC")
    with Database(":memory:") as database:
        job_id = _new_job(database)
        stored, added = store_pgn_text(
            four_pc_pgn, ImportRepository(database), job_id=job_id, source_kind="local_pgn"
        )
        count = database.connection.execute(
            "SELECT COUNT(*) AS c FROM imported_games"
        ).fetchone()["c"]

    assert stored is False
    assert added == 0
    assert count == 0
    game = chess.pgn.Game()
    game.headers["Event"] = "Test"
    game.headers["White"] = "Alice"
    game.headers["Black"] = "Bob"
    game.headers["Variant"] = "Atomic"
    game.headers["Result"] = "*"
    node = game
    for uci in ("e2e4", "e7e5"):
        node = node.add_variation(chess.Move.from_uci(uci))

    with Database(":memory:") as database:
        job_id = _new_job(database)
        stored, added = store_atomic_game(
            game, ImportRepository(database), job_id=job_id, source_kind="lichess_api"
        )
        count = database.connection.execute(
            "SELECT COUNT(*) AS c FROM imported_games"
        ).fetchone()["c"]

    assert stored is True
    assert added == 2
    assert count == 1


class _NoopCoach(Coach):
    def __init__(self) -> None:  # noqa: D107 - intentionally minimal
        pass

    def explain(self, assessment: MoveAssessment, category=None) -> CoachExplanation:  # type: ignore[override]
        return CoachExplanation(text="noop", source="noop")


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_imported_chesscom_game_can_be_reviewed_end_to_end() -> None:
    with Database(":memory:") as database:
        job_id = _new_job(database)
        stored, added = store_pgn_text(
            REAL_CHESSCOM_ATOMIC_PGN,
            ImportRepository(database),
            job_id=job_id,
            source_kind="local_pgn",
        )
        assert stored is True and added == 15
        stored_pgn = database.connection.execute(
            "SELECT pgn FROM imported_games LIMIT 1"
        ).fetchone()["pgn"]

        with UCIEngine(ENGINE_PATH) as engine:
            service = GameReviewService(engine, database, _NoopCoach(), EngineSettings())
            result = service.review_pgn(stored_pgn, source="imported_review")

        assert len(result.moves) == 15