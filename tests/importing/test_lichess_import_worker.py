from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Callable, Iterator

import chess
import chess.pgn
import pytest

import atomic_lab.importing.lichess_import_worker as worker
import atomic_lab.importing.lichess_staging as staging
from atomic_lab.importing.lichess import LichessGameRecord
from atomic_lab.importing.lichess_staging import LichessStagingRecord
from atomic_lab.importing.lichess_staging_importer import stage_lichess_run
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportRepository


class _FakeClient:
    def __init__(self, factory: Callable[[], Iterator[LichessGameRecord]]) -> None:
        self.factory = factory

    def iter_user_games(self, username: str, **kwargs):
        return self.factory()


def _pgn(
    white: str,
    *,
    variant: str = "Atomic",
    moves: tuple[str, ...] = ("e2e4", "e7e5"),
    utcdate: str = "2020.01.02",
    utctime: str = "03:04:05",
) -> str:
    game = chess.pgn.Game()
    game.headers["Event"] = "Worker test"
    game.headers["White"] = white
    game.headers["Black"] = "Bob"
    game.headers["Result"] = "*"
    game.headers["Variant"] = variant
    game.headers["UTCDate"] = utcdate
    game.headers["UTCTime"] = utctime
    node = game
    for move in moves:
        node = node.add_variation(chess.Move.from_uci(move))
    return str(game)


def _record(game_id: str, created_at: int, pgn: str) -> LichessGameRecord:
    return LichessGameRecord(game_id=game_id, created_at=created_at, pgn=pgn)


def _stage(
    database: Database,
    repository: ImportRepository,
    staging_root: Path,
    records: list[LichessGameRecord],
    *,
    chunk_size: int,
    max_games: int | None = None,
) -> str:
    run_id = str(uuid.uuid4())
    staged = stage_lichess_run(
        repository,
        _FakeClient(lambda: iter(records)),
        staging_root,
        "Alice",
        run_id=run_id,
        max_games=max_games,
        chunk_target_size=chunk_size,
        checkpoint_batch_size=1,
    )
    for claim in staged.claims:
        claim.release()
    return run_id


def test_imports_multiple_verified_chunks_with_exact_outcomes_and_fingerprints(
    tmp_path: Path,
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    accepted_pgn = _pgn("Alice")
    records = [
        _record("accepted", 100, accepted_pgn),
        _record("duplicate", 101, accepted_pgn),
        _record("filtered", 102, _pgn("Standard", variant="Standard")),
        _record("invalid", 103, _pgn("Bad", moves=("e2e5",))),
    ]
    try:
        run_id = _stage(
            database,
            repository,
            tmp_path,
            records,
            chunk_size=1,
        )
        result = worker.import_lichess_run(repository, tmp_path, run_id)

        assert result.completed_run
        assert result.run.stream_complete is True
        assert result.run.stream_termination == "stream_exhausted"
        assert [chunk.status for chunk in result.chunks] == ["completed"] * 4
        assert [chunk.job.processed_games for chunk in result.chunks] == [1] * 4
        assert [chunk.job.imported_games for chunk in result.chunks] == [1, 0, 0, 0]
        assert [chunk.job.skipped_games for chunk in result.chunks] == [0, 1, 1, 1]

        game = database.connection.execute(
            "SELECT source_game_id, pgn, played_at FROM imported_games"
        ).fetchone()
        assert game["source_game_id"] == "accepted"
        assert game["pgn"] == accepted_pgn
        assert game["played_at"] == int(
            datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp()
        )

        outcomes = [
            json.loads(chunk.job.checkpoint)["last_outcome"]
            for chunk in result.chunks
        ]
        fingerprints = [
            hashlib.sha256(
                staging.serialize_staging_record(
                    LichessStagingRecord(record.game_id, record.created_at, record.pgn)
                )
            ).hexdigest()
            for record in records
        ]
        assert [outcome["source_record_sha256"] for outcome in outcomes] == fingerprints
        assert [outcome["kind"] for outcome in outcomes] == [
            "accepted",
            "accepted",
            "filtered",
            "invalid",
        ]
        assert outcomes[1]["stored"] is False
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 1
    finally:
        database.close()


def test_positive_cursor_retry_after_lost_ack_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    records = [
        _record("one", 1, _pgn("Alice")),
        _record("two", 2, _pgn("Carol", moves=("d2d4", "d7d5"))),
    ]
    failed_once = False
    real_store = worker.store_prepared_pgn

    def commit_then_lose_ack(*args, **kwargs):
        nonlocal failed_once
        result = real_store(*args, **kwargs)
        if kwargs["record_sequence"] == 1 and not failed_once:
            failed_once = True
            raise RuntimeError("simulated lost acknowledgement")
        return result

    try:
        run_id = _stage(
            database,
            repository,
            tmp_path,
            records,
            chunk_size=2,
        )
        monkeypatch.setattr(worker, "store_prepared_pgn", commit_then_lose_ack)
        with pytest.raises(RuntimeError, match="lost acknowledgement"):
            worker.import_lichess_run(repository, tmp_path, run_id)
        first = repository.list_lichess_chunks(run_id)[0]
        assert first.status == "paused"
        assert first.cursor == 1
        assert first.job.processed_games == 1
        assert first.job.imported_games + first.job.skipped_games == 1

        monkeypatch.setattr(worker, "store_prepared_pgn", real_store)
        result = worker.import_lichess_run(repository, tmp_path, run_id)
        chunk = result.chunks[0]
        assert chunk.status == "completed"
        assert chunk.cursor == 2
        assert chunk.job.processed_games == 2
        assert chunk.job.imported_games + chunk.job.skipped_games == 2
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 2
    finally:
        database.close()


def test_failed_record_transaction_rolls_back_game_positions_and_cursor(
    tmp_path: Path,
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    record = _record("one", 1, _pgn("Alice"))
    try:
        run_id = _stage(
            database,
            repository,
            tmp_path,
            [record],
            chunk_size=1,
        )
        with database.transaction() as connection:
            connection.execute(
                """
                CREATE TRIGGER reject_worker_checkpoint
                BEFORE UPDATE OF checkpoint ON import_jobs
                WHEN NEW.source_kind = 'lichess_import_chunk'
                    AND EXISTS (
                        SELECT 1
                        FROM explorer_positions AS ep
                        JOIN imported_games AS ig ON ig.id = ep.game_id
                        WHERE ig.job_id = NEW.id
                    )
                BEGIN
                    SELECT RAISE(ABORT, 'forced outcome checkpoint failure');
                END
                """
            )

        with pytest.raises(sqlite3.IntegrityError, match="forced outcome checkpoint"):
            worker.import_lichess_run(repository, tmp_path, run_id)

        chunk = repository.list_lichess_chunks(run_id)[0]
        assert chunk.status == "paused"
        assert chunk.cursor == 0
        assert chunk.job.processed_games == 0
        assert chunk.last_durable_imported is None
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 0
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0] == 0
    finally:
        database.close()


def test_all_finalized_artifacts_are_verified_before_any_game_write(
    tmp_path: Path,
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    records = [
        _record("one", 1, _pgn("Alice")),
        _record("two", 2, _pgn("Carol", moves=("d2d4", "d7d5"))),
    ]
    try:
        run_id = _stage(
            database,
            repository,
            tmp_path,
            records,
            chunk_size=1,
        )
        chunks = repository.list_lichess_chunks(run_id)
        second_layout = staging.staging_layout(tmp_path, run_id, 2)
        second_layout.payload_path.write_bytes(b"corrupt")

        with pytest.raises(staging.StagingVerificationError):
            worker.import_lichess_run(repository, tmp_path, run_id)

        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 0
        assert [chunk.cursor for chunk in repository.list_lichess_chunks(run_id)] == [
            0,
            0,
        ]
        assert [chunk.status for chunk in repository.list_lichess_chunks(run_id)] == [
            "paused",
            "paused",
        ]
    finally:
        database.close()


def test_cancellation_between_records_preserves_cursor_and_staged_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    cancel = Event()
    records = [
        _record("one", 1, _pgn("Alice")),
        _record("two", 2, _pgn("Carol", moves=("d2d4", "d7d5"))),
        _record("three", 3, _pgn("Eve", moves=("g1f3", "b8c6"))),
    ]
    real_store = worker.store_prepared_pgn

    def commit_then_cancel(*args, **kwargs):
        result = real_store(*args, **kwargs)
        if kwargs["record_sequence"] == 1:
            cancel.set()
        return result

    try:
        run_id = _stage(
            database,
            repository,
            tmp_path,
            records,
            chunk_size=3,
        )
        monkeypatch.setattr(worker, "store_prepared_pgn", commit_then_cancel)
        result = worker.import_lichess_run(
            repository,
            tmp_path,
            run_id,
            cancel_event=cancel,
        )
        chunk = result.chunks[0]
        assert result.cancelled is True
        assert not result.completed_run
        assert chunk.status == "paused"
        assert chunk.cursor == 1
        assert chunk.job.processed_games == 1
        layout = staging.staging_layout(tmp_path, run_id, 1)
        assert layout.payload_path.exists()
        assert layout.manifest_path.exists()
    finally:
        database.close()


def test_user_cap_does_not_complete_run_and_zero_exhaustion_can_complete(
    tmp_path: Path,
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    try:
        capped_run = _stage(
            database,
            repository,
            tmp_path / "capped",
            [
                _record("one", 1, _pgn("Alice")),
                _record("two", 2, _pgn("Carol", moves=("d2d4", "d7d5"))),
            ],
            chunk_size=2,
            max_games=2,
        )
        before = repository.get_lichess_run(capped_run)
        assert before is not None
        assert before.stream_termination == "user_maximum_reached"
        assert before.stream_complete is False
        capped_result = worker.import_lichess_run(
            repository,
            tmp_path / "capped",
            capped_run,
        )
        assert capped_result.chunks[0].status == "completed"
        assert capped_result.completed_run is False
        assert capped_result.run.job.status != "completed"

        empty_run = _stage(
            database,
            repository,
            tmp_path / "empty",
            [],
            chunk_size=2,
        )
        empty_result = worker.import_lichess_run(
            repository,
            tmp_path / "empty",
            empty_run,
        )
        assert empty_result.chunks == ()
        assert empty_result.completed_run is True
        assert empty_result.run.total_games == 0
    finally:
        database.close()


def test_claim_operations_remain_thread_affine() -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    try:
        run_id = repository.create_lichess_run("Alice").run_id
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(claim.renew)
            with pytest.raises(RuntimeError, match="owning thread"):
                future.result()
        claim.transition("paused")
    finally:
        database.close()
