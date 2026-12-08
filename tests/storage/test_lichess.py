from __future__ import annotations

import sqlite3
from pathlib import Path

import chess
import pytest

from atomic_lab.storage.database import SCHEMA_VERSION, Database
from atomic_lab.storage.repositories import ImportRepository, QuizRepository


def test_schema_v2_migrates_existing_quizzes_without_data_loss(tmp_path: Path) -> None:
    path = tmp_path / "v1.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE quizzes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            mode TEXT NOT NULL,
            difficulty TEXT NOT NULL,
            source_move_id INTEGER REFERENCES move_analyses(id) ON DELETE SET NULL,
            position_fen TEXT NOT NULL,
            best_move TEXT NOT NULL,
            played_move TEXT NOT NULL,
            explanation TEXT NOT NULL
        );
        INSERT INTO quizzes(mode, difficulty, position_fen, best_move, played_move, explanation)
        VALUES ('mistakes', 'medium', 'fen', 'e2e4', 'd2d4', 'existing');
        PRAGMA user_version = 1;
        """
    )
    connection.commit()
    connection.close()

    with Database(path, _allow_unprotected_upgrade=True) as database:
        database.migrate()
        row = database.connection.execute("SELECT * FROM quizzes").fetchone()
        tables = {
            item[0]
            for item in database.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        schema_version = database.schema_version()

    assert schema_version == SCHEMA_VERSION
    assert row["explanation"] == "existing"
    assert row["source_kind"] == "mistake"
    assert row["source_position_id"] is None
    assert {"import_jobs", "imported_games", "imported_positions"} <= tables


def test_import_repository_tracks_jobs_deduplicates_and_samples_positions() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("local_pgn", "atomic-games.pgn")
        imports.update_progress(
            job_id,
            processed_games=3,
            imported_games=2,
            skipped_games=1,
            positions_added=2,
            status="completed",
            checkpoint='{"next_game": 3}',
        )

        first_game_id = imports.add_game(
            job_id=job_id,
            source_kind="local_pgn",
            source_game_id=None,
            white="Alice",
            black="Bob",
            result="1-0",
            variant="Atomic",
            played_at=None,
            pgn_hash="hash-1",
        )
        duplicate_game_id = imports.add_game(
            job_id=job_id,
            source_kind="local_pgn",
            source_game_id=None,
            white="Alice",
            black="Bob",
            result="1-0",
            variant="Atomic",
            played_at=None,
            pgn_hash="hash-1",
        )
        assert first_game_id is not None
        assert duplicate_game_id is None

        assert imports.add_position(first_game_id, 1, chess.STARTING_FEN, "e2e4", "1-0")
        assert not imports.add_position(first_game_id, 1, chess.STARTING_FEN, "e2e4", "1-0")

        job = imports.get_job(job_id)
        stats = imports.corpus_stats()
        samples = imports.sample_positions(limit=5)
        quizzes = QuizRepository(database)
        quiz_id = quizzes.create(
            mode="lichess",
            difficulty="medium",
            source_move_id=None,
            position_fen=chess.STARTING_FEN,
            best_move="d2d4",
            played_move="e2e4",
            explanation="Engine-selected line from a Lichess Atomic game.",
            source_kind="lichess",
            source_position_id=samples[0].id,
        )
        quiz = quizzes.get(quiz_id)
        position_source_exists = quizzes.position_source_exists(samples[0].id)

    assert job is not None
    assert job.status == "completed"
    assert job.processed_games == 3
    assert job.imported_games == 2
    assert job.skipped_games == 1
    assert job.positions_added == 2
    assert job.checkpoint == '{"next_game": 3}'
    assert stats.jobs == 1
    assert stats.games == 1
    assert stats.positions == 1
    assert len(samples) == 1
    assert position_source_exists
    assert quiz is not None
    assert quiz.source_kind == "lichess"


def test_game_and_positions_roll_back_together_on_insert_failure() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("local_pgn", "atomic.pgn")
        database.connection.executescript(
            """
            CREATE TRIGGER fail_position_insert
            BEFORE INSERT ON imported_positions
            BEGIN
                SELECT RAISE(ABORT, 'position insert failed');
            END;
            """
        )

        with pytest.raises(sqlite3.IntegrityError):
            imports.add_game_with_positions(
                job_id=job_id,
                source_kind="local_pgn",
                source_game_id=None,
                white="Alice",
                black="Bob",
                result="*",
                variant="Atomic",
                played_at=None,
                pgn_hash="atomic-hash",
                positions=[(1, None, "e2e4")],
            )

        assert database.connection.execute("SELECT COUNT(*) FROM imported_games").fetchone()[0] == 0
        assert database.connection.execute("SELECT COUNT(*) FROM imported_positions").fetchone()[0] == 0
