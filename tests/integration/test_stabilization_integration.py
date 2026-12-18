"""Cross-system integration tests for the stabilization work.

These exercise the interactions between importing, the database, statistics and
the persistent quiz-completion tracking rather than each feature in isolation.
"""

from __future__ import annotations

from pathlib import Path

from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.storage.database import Database, SCHEMA_VERSION
from atomic_lab.storage.repositories import (
    ImportRepository,
    QuizRepository,
    SettingsRepository,
    StatisticsRepository,
)
from tests.review.test_pgn_atomic_regression import REAL_CHESSCOM_ATOMIC_PGN


def _open(path: Path) -> Database:
    database = Database(path)
    database.migrate()
    return database


def test_imported_chesscom_game_persists_and_drives_statistics(tmp_path: Path) -> None:
    path = tmp_path / "lab.db"
    database = _open(path)
    SettingsRepository(database).set("player.chesscom_username", "slowkaro")
    job_id = ImportRepository(database).create_job("local_pgn", "test:integration")
    stored, added = store_pgn_text(
        REAL_CHESSCOM_ATOMIC_PGN,
        ImportRepository(database),
        job_id=job_id,
        source_kind="local_pgn",
    )
    assert stored is True
    assert added == 15
    database.close()

    # Reopen: the imported game must survive a restart and feed statistics.
    database = _open(path)
    repository = StatisticsRepository(database)
    assert repository.total_imported_games() == 1
    performance = repository.game_performance()
    assert performance.configured is True
    assert performance.overall.games == 1
    # slowkaro played White and the game ended 1-0.
    assert performance.overall.wins == 1
    platforms = {entry.label: entry.tally for entry in performance.by_platform}
    assert platforms["PGN file"].games == 1
    database.close()


def test_deleting_a_game_updates_statistics(tmp_path: Path) -> None:
    path = tmp_path / "lab.db"
    database = _open(path)
    SettingsRepository(database).set("player.chesscom_username", "slowkaro")
    job_id = ImportRepository(database).create_job("local_pgn", "test:integration")
    store_pgn_text(
        REAL_CHESSCOM_ATOMIC_PGN,
        ImportRepository(database),
        job_id=job_id,
        source_kind="local_pgn",
    )
    repository = StatisticsRepository(database)
    assert repository.total_imported_games() == 1

    with database.transaction() as connection:
        connection.execute("DELETE FROM imported_games")

    assert repository.total_imported_games() == 0
    assert repository.game_performance().overall.games == 0
    database.close()


def test_completed_quiz_stays_completed_after_reopen(tmp_path: Path) -> None:
    path = tmp_path / "lab.db"
    database = _open(path)
    quizzes = QuizRepository(database)
    puzzle_key = "fen-pos|d2d4"
    quiz_id = quizzes.create(
        mode="mistake",
        difficulty="normal",
        source_move_id=None,
        position_fen="fen-pos",
        best_move="e2e4",
        played_move="d2d4",
        explanation="Test",
        puzzle_key=puzzle_key,
    )
    assert quizzes.is_puzzle_completed(puzzle_key) is False
    assert [q.id for q in quizzes.pending_quizzes(limit=10)] == [quiz_id]

    quizzes.mark_completed(quiz_id)
    assert quizzes.is_puzzle_completed(puzzle_key) is True
    assert quizzes.pending_quizzes(limit=10) == []
    database.close()

    # Reopen the same database: the completed puzzle must not reappear.
    database = _open(path)
    quizzes = QuizRepository(database)
    assert quizzes.is_puzzle_completed(puzzle_key) is True
    assert quizzes.pending_quizzes(limit=10) == []
    assert any(q.id == quiz_id for q in quizzes.completed_quizzes())

    # A sibling quiz generated under a different (temporary) id but the same
    # puzzle key must still be treated as completed.
    sibling_id = quizzes.create(
        mode="mistake",
        difficulty="normal",
        source_move_id=None,
        position_fen="fen-pos",
        best_move="e2e4",
        played_move="d2d4",
        explanation="Test",
        puzzle_key=puzzle_key,
    )
    pending_ids = {q.id for q in quizzes.pending_quizzes(limit=10)}
    assert sibling_id not in pending_ids
    database.close()


def test_repeated_migration_preserves_quiz_progress(tmp_path: Path) -> None:
    path = tmp_path / "lab.db"
    database = _open(path)
    quizzes = QuizRepository(database)
    puzzle_key = "fen-two|e7e5"
    quiz_id = quizzes.create(
        mode="mistake",
        difficulty="normal",
        source_move_id=None,
        position_fen="fen-two",
        best_move="c7c5",
        played_move="e7e5",
        explanation="Test",
        puzzle_key=puzzle_key,
    )
    quizzes.mark_completed(quiz_id)
    database.close()

    # Re-running the migration ladder must not erase completion state.
    database = _open(path)
    quizzes = QuizRepository(database)
    assert database.schema_version() == SCHEMA_VERSION
    assert quizzes.is_puzzle_completed(puzzle_key) is True
    assert quizzes.pending_quizzes(limit=10) == []
    database.close()
