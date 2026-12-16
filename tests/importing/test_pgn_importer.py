from __future__ import annotations

import hashlib
import threading
from dataclasses import FrozenInstanceError
from pathlib import Path

import chess
import chess.pgn
import pytest

from atomic_lab.importing.pgn_importer import (
    PGNImportError,
    _prepare_pgn,
    import_pgn_file,
    store_pgn_text,
)
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportJobRecord, ImportRepository


def _atomic_pgn(
    white: str,
    moves: tuple[str, ...] = ("e2e4", "e7e5"),
    *,
    variant: str = "Atomic",
    result: str = "*",
) -> str:
    game = chess.pgn.Game()
    game.headers["Event"] = "Test"
    game.headers["White"] = white
    game.headers["Black"] = "Bob"
    game.headers["Result"] = result
    game.headers["Variant"] = variant
    node = game
    for uci in moves:
        node = node.add_variation(chess.Move.from_uci(uci))
    return str(game)


def _write_games(path: Path, games: list[str]) -> None:
    path.write_text("\n\n".join(games) + "\n", encoding="utf-8")


def test_streams_atomic_games_skips_invalid_and_deduplicates_positions(tmp_path: Path) -> None:
    path = tmp_path / "collection.pgn"
    _write_games(
        path,
        [
            _atomic_pgn("Alice"),
            _atomic_pgn("Standard", variant="Standard"),
            _atomic_pgn("Bob"),
            '[Event "Malformed"]\n\n1. e2e5 *\n',
            (
                '[Variant "Atomic"]\n[SetUp "1"]\n'
                '[FEN "8/8/8/8/4k3/4K3/8/8 w - - 0 1"]\n\n1. Ke4 *\n'
            ),
        ],
    )
    progress: list[ImportJobRecord] = []

    with Database(":memory:") as database:
        database.migrate()
        job = import_pgn_file(path, database, batch_size=2, on_progress=progress.append)
        positions = database.connection.execute(
            "SELECT fen, played_move FROM imported_positions ORDER BY ply, id"
        ).fetchall()
        games = database.connection.execute(
            "SELECT white FROM imported_games ORDER BY id"
        ).fetchall()

    assert job.status == "completed"
    assert job.processed_games == 5
    assert job.imported_games == 2
    assert job.skipped_games == 3
    assert job.positions_added == 2
    assert [row["white"] for row in games] == ["Alice", "Bob"]
    assert [row["played_move"] for row in positions] == ["e2e4", "e7e5"]
    assert progress[-1].status == "completed"
    assert progress[-1].processed_games == 5


def test_cancelled_import_resumes_from_checkpoint(tmp_path: Path) -> None:
    path = tmp_path / "resume.pgn"
    _write_games(
        path,
        [
            _atomic_pgn("Alice", ("e2e4", "e7e5")),
            _atomic_pgn("Bob", ("d2d4", "d7d5")),
            _atomic_pgn("Carol", ("g1f3", "b8c6")),
        ],
    )
    cancel = threading.Event()

    def cancel_after_two(job: ImportJobRecord) -> None:
        if job.status == "running" and job.processed_games >= 2:
            cancel.set()

    with Database(":memory:") as database:
        database.migrate()
        cancelled = import_pgn_file(
            path,
            database,
            batch_size=1,
            cancel_event=cancel,
            on_progress=cancel_after_two,
        )
        assert cancelled.status == "cancelled"
        assert cancelled.processed_games == 2
        assert cancelled.checkpoint is not None
        assert '"next_game": 2' in cancelled.checkpoint

        resumed = import_pgn_file(path, database, job_id=cancelled.id, resume=True)
        stats = ImportRepository(database).corpus_stats()

    assert resumed.status == "completed"
    assert resumed.processed_games == 3
    assert resumed.imported_games == 3
    assert resumed.skipped_games == 0
    assert resumed.positions_added == 4
    assert stats.games == 3
    assert stats.positions == 4


def test_resume_rejects_a_changed_source_file(tmp_path: Path) -> None:
    path = tmp_path / "changed.pgn"
    _write_games(path, [_atomic_pgn("Alice", ("e2e4",)), _atomic_pgn("Bob", ("d2d4",))])
    cancel = threading.Event()

    def cancel_after_one(job: ImportJobRecord) -> None:
        if job.status == "running" and job.processed_games >= 1:
            cancel.set()

    with Database(":memory:") as database:
        database.migrate()
        cancelled = import_pgn_file(
            path,
            database,
            batch_size=1,
            cancel_event=cancel,
            on_progress=cancel_after_one,
        )
        assert cancelled.status == "cancelled"
        with path.open("a", encoding="utf-8") as stream:
            stream.write("\n")

        with pytest.raises(PGNImportError, match="changed"):
            import_pgn_file(path, database, job_id=cancelled.id, resume=True)


def test_streams_large_collection_and_deduplicates_repeated_positions(tmp_path: Path) -> None:
    path = tmp_path / "large.pgn"
    _write_games(path, [_atomic_pgn(f"Player {index}") for index in range(250)])

    with Database(":memory:") as database:
        database.migrate()
        job = import_pgn_file(path, database, batch_size=50)
        stats = ImportRepository(database).corpus_stats()

    assert job.status == "completed"
    assert job.processed_games == 250
    assert job.imported_games == 250
    assert job.skipped_games == 0
    assert job.positions_added == 2
    assert stats.games == 250
    assert stats.positions == 2


def test_existing_job_requires_explicit_resume(tmp_path: Path) -> None:
    path = tmp_path / "existing.pgn"
    _write_games(path, [_atomic_pgn("Alice")])

    with Database(":memory:") as database:
        database.migrate()
        job = import_pgn_file(path, database)

        with pytest.raises(ValueError, match="resume"):
            import_pgn_file(path, database, job_id=job.id)


def test_prepared_pgn_is_immutable_and_fingerprints_source_record() -> None:
    source = _atomic_pgn("Alice")
    prepared = _prepare_pgn(source)

    assert prepared.outcome == "accepted"
    assert prepared.source_text == source
    assert prepared.source_record_sha256 == hashlib.sha256(
        source.encode("utf-8")
    ).hexdigest()
    assert isinstance(prepared.headers, tuple)
    assert isinstance(prepared.positions, tuple)
    with pytest.raises(FrozenInstanceError):
        prepared.outcome = "invalid"


def test_record_sequence_requires_a_claim() -> None:
    with Database(":memory:") as database:
        database.migrate()
        repository = ImportRepository(database)
        job_id = repository.create_job("local_pgn", "legacy.pgn")

        with pytest.raises(ValueError, match="requires a Lichess chunk claim"):
            store_pgn_text(
                _atomic_pgn("Alice"),
                repository,
                job_id=job_id,
                source_kind="local_pgn",
                record_sequence=1,
            )
