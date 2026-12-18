from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import chess
import chess.pgn
import pytest

import atomic_lab.importing.lichess_staging as staging
from atomic_lab.importing.pgn_importer import store_atomic_game, store_pgn_text
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    LICHESS_CHUNK_SOURCE_KIND,
    ImportRepository,
    LichessImportCheckpointError,
)

_requires_windows = pytest.mark.skipif(
    sys.platform != "win32", reason="real cross-process mutex checks require Windows"
)


def _pgn(white: str = "Alice", *, variant: str = "Atomic") -> str:
    game = chess.pgn.Game()
    game.headers["Event"] = "Lichess game"
    game.headers["Site"] = "https://lichess.org/test"
    game.headers["White"] = white
    game.headers["Black"] = "Bob"
    game.headers["Result"] = "*"
    game.headers["Variant"] = variant
    game.headers["GameId"] = f"game-{white}"
    game.add_variation(chess.Move.from_uci("e2e4"))
    return str(game)


def _repo() -> tuple[Database, ImportRepository]:
    database = Database(":memory:")
    database.migrate()
    return database, ImportRepository(database)


def _import_state(database: Database, job_id: int) -> tuple[object, ...]:
    connection = database.connection
    job = connection.execute(
        "SELECT * FROM import_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    games = connection.execute(
        "SELECT * FROM imported_games ORDER BY id"
    ).fetchall()
    positions = connection.execute(
        "SELECT * FROM imported_positions ORDER BY game_id, ply, id"
    ).fetchall()
    explorer_tables = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'explorer_%' ORDER BY name"
    ).fetchall()
    explorer_state = tuple(
        (
            table["name"],
            tuple(
                tuple(row)
                for row in connection.execute(
                    f'SELECT * FROM "{table["name"]}"'
                ).fetchall()
            ),
        )
        for table in explorer_tables
    )
    return (
        tuple(job),
        tuple(tuple(row) for row in games),
        tuple(tuple(row) for row in positions),
        explorer_state,
    )


def _as_legacy_run_checkpoint(
    checkpoint: dict[str, object], version: int
) -> dict[str, object]:
    for key in (
        "export_identity",
        "observed_source_records",
        "stream_termination",
        "stream_complete",
        "legacy_unreconciled",
    ):
        checkpoint.pop(key, None)
    checkpoint["version"] = version
    return checkpoint


def _as_legacy_chunk_checkpoint(
    checkpoint: dict[str, object], version: int
) -> dict[str, object]:
    checkpoint.pop("staging_checkpoint", None)
    checkpoint.pop("staging_reconciliation", None)
    checkpoint.pop("finalization", None)
    checkpoint["version"] = version
    if version == 2:
        for key in ("cursor", "cursor_state", "legacy_cursor", "last_outcome"):
            checkpoint.pop(key, None)
    return checkpoint


def _export_identity(
    account: str = "Alice", *, until: int = 1_800_000_000_000, maximum: int | None = None
) -> dict[str, object]:
    return {
        "account": account,
        "since": None,
        "until": until,
        "sort": "dateDesc",
        "performance_type": "atomic",
        "pgn_in_json": True,
        "tags": True,
        "moves": True,
        "clocks": False,
        "evals": False,
        "ongoing": False,
        "finished": True,
        "user_maximum": maximum,
    }


def test_run_and_chunk_creation_is_idempotent_ordered_and_total_aware() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        run = repository.create_lichess_run(
            "Alice",
            filters={"rated": True},
            total_games=12,
            chunk_target_size=5,
            run_id=run_id,
        )
        assert repository.create_lichess_run(
            "Alice",
            filters={"rated": True},
            total_games=12,
            chunk_target_size=5,
            run_id=run_id,
        ).job.id == run.job.id

        chunks = [
            repository.create_lichess_chunk(run_id),
            repository.create_lichess_chunk(run_id),
            repository.create_lichess_chunk(run_id),
        ]
        assert [chunk.sequence for chunk in chunks if chunk is not None] == [1, 2, 3]
        first_checkpoint = json.loads(chunks[0].job.checkpoint)
        assert chunks[0].cursor == 0
        assert first_checkpoint["version"] == 5
        assert first_checkpoint["cursor"] == 0
        assert first_checkpoint["cursor_state"] == "ready"
        assert first_checkpoint["legacy_cursor"] is False
        assert first_checkpoint["last_outcome"] is None
        assert [chunk.job.total_games for chunk in chunks if chunk is not None] == [5, 5, 2]
        assert repository.create_lichess_chunk(run_id) is None
        assert repository.create_lichess_chunk(run_id, sequence=2).job.id == chunks[1].job.id
        assert [chunk.sequence for chunk in repository.list_lichess_chunks(run_id)] == [1, 2, 3]

        other_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=other_id)
        assert repository.get_lichess_run(other_id).run_id == other_id
        assert repository.get_lichess_run(run_id).total_games == 12
    finally:
        database.close()


def test_v5_staging_checkpoint_and_run_observation_commit_atomically(
    tmp_path: Path,
) -> None:
    database, repository = _repo()
    writer = None
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run(
            "Alice",
            export_identity=_export_identity(),
            chunk_target_size=5,
            run_id=run_id,
        )
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        writer = staging.LichessChunkWriter(tmp_path, run_id, chunk.sequence)

        empty_checkpoint = writer.flush_checkpoint()
        claim.record_progress(
            staging_checkpoint=empty_checkpoint,
            observed_source_records=0,
        )
        writer.write_record(
            {"id": "game-one", "createdAt": 1_800_000_000_001, "pgn": _pgn()}
        )
        durable_checkpoint = writer.flush_checkpoint()
        claim.record_progress(
            discovered=1,
            ndjson_received=1,
            staged=1,
            staging_checkpoint=durable_checkpoint,
            observed_source_records=1,
        )

        saved = repository.get_lichess_chunk(chunk.job.id)
        run = repository.get_lichess_run(run_id)
        assert saved is not None and run is not None
        assert saved.staging_checkpoint == json.loads(
            durable_checkpoint.to_payload().decode("utf-8")
        )
        assert saved.progress["ndjson_received"] == saved.progress["staged"] == 1
        assert run.observed_source_records == 1
        assert run.total_games is None

        writer.write_record(
            {"id": "game-two", "createdAt": 1_800_000_000_002, "pgn": _pgn("Alice")}
        )
        uncommitted_checkpoint = writer.flush_checkpoint()
        with database.transaction() as connection:
            connection.execute(
                f"""
                CREATE TRIGGER reject_run_staging_checkpoint
                BEFORE UPDATE OF checkpoint ON import_jobs
                WHEN OLD.id = {run.job.id}
                BEGIN
                    SELECT RAISE(ABORT, 'forced run checkpoint failure');
                END
                """
            )
        with pytest.raises(sqlite3.IntegrityError, match="forced run checkpoint failure"):
            claim.record_progress(
                discovered=1,
                ndjson_received=1,
                staged=1,
                staging_checkpoint=uncommitted_checkpoint,
                observed_source_records=2,
            )

        after = repository.get_lichess_chunk(chunk.job.id)
        unchanged_run = repository.get_lichess_run(run_id)
        assert after is not None and unchanged_run is not None
        assert after.staging_checkpoint == saved.staging_checkpoint
        assert after.progress["ndjson_received"] == after.progress["staged"] == 1
        assert unchanged_run.observed_source_records == 1
        assert after.cursor == 0
    finally:
        if writer is not None:
            writer.abort()
        database.close()


def test_v4_legacy_migration_preserves_progress_and_blocks_staging_resume() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        run = repository.create_lichess_run(
            "Alice", export_identity=_export_identity(), run_id=run_id
        )
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=2, staged=2)
        claim.transition("paused")

        legacy_run = _as_legacy_run_checkpoint(
            json.loads(run.job.checkpoint), 4
        )
        legacy_chunk = _as_legacy_chunk_checkpoint(
            json.loads(repository.get_lichess_chunk(chunk.job.id).job.checkpoint), 4
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(legacy_run), run.job.id),
            )
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(legacy_chunk), chunk.job.id),
            )

        migrated_run = repository.get_lichess_run(run_id)
        migrated_chunk = repository.get_lichess_chunk(chunk.job.id)
        assert migrated_run is not None and migrated_chunk is not None
        assert migrated_run.legacy_unreconciled is True
        assert migrated_run.export_identity is None
        assert migrated_run.observed_source_records is None
        assert migrated_chunk.staging_reconciliation == "legacy_unreconciled"
        assert migrated_chunk.staging_checkpoint is None
        assert migrated_chunk.progress["ndjson_received"] == 2
        with pytest.raises(ValueError, match="Legacy Lichess runs"):
            repository.begin_lichess_stream(run_id)
    finally:
        database.close()


def test_unknown_totals_create_chunks_progressively_and_legacy_history_hides_them() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        run = repository.create_lichess_run(
            "Alice", chunk_target_size=7, run_id=run_id
        )
        first = repository.create_lichess_chunk(run_id)
        second = repository.create_lichess_chunk(run_id)
        assert run.total_games is None
        assert first is not None and second is not None
        assert first.job.total_games == second.job.total_games == 0
        assert first.chunk_target_size == 7

        legacy_id = repository.create_job("local_pgn", "legacy.pgn")
        assert [job.id for job in repository.list_jobs()] == [legacy_id]
        assert repository.latest_resumable() is None
        assert repository.corpus_stats().jobs == 1
        with pytest.raises(ValueError, match="versioned lifecycle"):
            repository.update_progress(
                first.job.id,
                processed_games=0,
                imported_games=0,
                skipped_games=0,
                positions_added=0,
                status="completed",
            )
    finally:
        database.close()


def test_in_memory_claim_registry_does_not_cross_database_objects() -> None:
    database1, repository1 = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository1.create_lichess_run("Alice", run_id=run_id)
        chunk1 = repository1.create_lichess_chunk(run_id)
        assert chunk1 is not None
        stale_claim = repository1.claim_lichess_chunk(chunk1.job.id)
        assert stale_claim is not None
    finally:
        database1.close()

    database2, repository2 = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository2.create_lichess_run("Bob", run_id=run_id)
        chunk2 = repository2.create_lichess_chunk(run_id)
        assert chunk2 is not None
        fresh_claim = repository2.claim_lichess_chunk(chunk2.job.id)
        assert fresh_claim is not None
        fresh_claim.transition("paused")
    finally:
        database2.close()


def test_restart_reloads_unfinished_chunks_and_unknown_total_can_become_known(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "restart.sqlite3"
    run_id = str(uuid.uuid4())
    database = Database(database_path)
    database.migrate()
    repository = ImportRepository(database)
    run = repository.create_lichess_run(
        "Alice", chunk_target_size=3, run_id=run_id
    )
    chunk = repository.create_lichess_chunk(run_id)
    assert chunk is not None
    claim = repository.claim_lichess_chunk(chunk.job.id)
    assert claim is not None
    claim.record_progress(discovered=4, ndjson_received=2)
    claim.transition("paused")
    database.close()

    reopened = Database(database_path)
    reopened.migrate()
    restored = ImportRepository(reopened)
    unfinished = restored.list_unfinished_lichess_chunks()
    assert len(unfinished) == 1
    assert unfinished[0].status == "paused"
    assert unfinished[0].progress["ndjson_received"] == 2
    assert restored.list_unfinished_lichess_runs()[0].run_id == run.run_id

    updated = restored.set_lichess_run_total(run_id, 7)
    assert updated.total_games == 7
    assert restored.get_lichess_chunk(chunk.job.id).job.total_games == 3
    second = restored.create_lichess_chunk(run_id)
    third = restored.create_lichess_chunk(run_id)
    assert second is not None and second.job.total_games == 3
    assert third is not None and third.job.total_games == 1
    assert restored.create_lichess_chunk(run_id) is None
    reopened.close()


def test_claim_state_machine_pause_retry_and_completion_immutability() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None

        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None and claim.status == "downloading"
        claim.record_progress(ndjson_received=1)
        renewed = claim.renew(lease_seconds=120)
        assert renewed.lease_expires_at is not None
        assert renewed.lease_expires_at > time.time()
        assert repository.claim_lichess_chunk(chunk.job.id) is None
        with pytest.raises(ValueError, match="Invalid Lichess chunk transition"):
            claim.transition("queued")

        paused = claim.transition("paused")
        assert paused.status == "paused"
        resumed = repository.claim_lichess_chunk(chunk.job.id)
        assert resumed is not None and resumed.status == "downloading"
        failed = resumed.transition("failed", error="temporary")
        assert failed.status == "failed"

        retried = repository.claim_lichess_chunk(chunk.job.id)
        assert retried is not None and retried.status == "downloading"
        assert repository.get_lichess_chunk(chunk.job.id).retries == 1
        retried.transition("importing")
        repository.record_filtered_lichess_game(
            retried, source_record_sha256="0" * 64
        )
        completed = retried.transition("completed")
        assert completed.status == "completed"
        assert repository.claim_lichess_chunk(chunk.job.id) is None
        assert repository.create_lichess_chunk(run_id, sequence=1).status == "completed"
        original_checkpoint = repository.get_lichess_chunk(chunk.job.id).job.checkpoint
        assert repository.finish_lichess_run(run_id).job.status == "completed"
        assert repository.get_lichess_chunk(chunk.job.id).job.checkpoint == original_checkpoint
        with pytest.raises(ValueError, match="Completed Lichess import runs"):
            repository.create_lichess_chunk(run_id, sequence=2)
        with pytest.raises(ValueError, match="immutable"):
            repository._record_invalid_lichess_game(
                retried, source_record_sha256="0" * 64
            )
    finally:
        database.close()


def test_game_and_positions_accounting_are_atomic_and_duplicates_are_skips() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=3, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=3)
        claim.transition("importing")
        with pytest.raises(ValueError, match="only 0 of 3 received games are accounted"):
            claim.transition("completed")

        game = chess.pgn.read_game(io.StringIO(_pgn()))
        assert game is not None
        assert store_atomic_game(
            game,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            source_game_id="game-Alice",
            bump_generation=False,
            chunk_claim=claim,
        ) == (True, 1)
        assert store_atomic_game(
            game,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            source_game_id="game-Alice",
            bump_generation=False,
            chunk_claim=claim,
        ) == (False, 0)
        assert store_pgn_text(
            '[Event "Bad"]\n[Variant "Atomic"]\n\n1. e2e5 *\n',
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            bump_generation=False,
        ) == (False, 0)

        saved = repository.get_lichess_chunk(chunk.job.id)
        assert saved.job.processed_games == 3
        assert saved.job.imported_games == 1
        assert saved.job.skipped_games == 2
        assert saved.job.positions_added == 1
        assert saved.progress == {
            "discovered": 0,
            "ndjson_received": 3,
            "parsed": 2,
            "accepted_atomic": 2,
            "staged": 0,
            "db_committed": 1,
            "duplicate_skipped": 1,
            "valid_filtered": 0,
            "invalid_rejected": 1,
            "failed": 0,
        }
        assert saved.progress["parsed"] == 2
        assert saved.last_durable_imported["source_game_id"] == "game-Alice"
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 1
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_positions"
        ).fetchone()[0] == 1
        completed = claim.transition("completed")
        assert completed.status == "completed"
        assert repository.finish_lichess_run(run_id).job.status == "completed"
    finally:
        database.close()


def test_valid_non_atomic_pgn_is_filtered_and_accounts_for_known_total() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")

        assert store_pgn_text(
            _pgn(variant="Standard"),
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            bump_generation=False,
        ) == (False, 0)
        saved = repository.get_lichess_chunk(chunk.job.id)
        assert saved.job.processed_games == 1
        assert saved.job.imported_games == 0
        assert saved.job.skipped_games == 1
        assert saved.progress["parsed"] == 1
        assert saved.progress["accepted_atomic"] == 0
        assert saved.progress["valid_filtered"] == 1
        assert saved.progress["invalid_rejected"] == 0
        assert claim.transition("completed").status == "completed"
        assert repository.finish_lichess_run(run_id).job.status == "completed"
    finally:
        database.close()


def test_failed_attempt_is_not_game_accounting_and_invalid_record_can_be_accounted() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        failed = claim.transition("failed", error="temporary parser failure")
        assert failed.status == "failed"
        assert failed.progress["failed"] == 1
        with pytest.raises(ValueError, match="Every Lichess chunk"):
            repository.finish_lichess_run(run_id)

        retry = repository.claim_lichess_chunk(chunk.job.id)
        assert retry is not None and retry.status == "downloading"
        retry.transition("importing")
        assert store_pgn_text(
            '[Event "Bad"]\n[Variant "Atomic"]\n\n1. e2e5 *\n',
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=retry,
            bump_generation=False,
        ) == (False, 0)
        saved = repository.get_lichess_chunk(chunk.job.id)
        assert saved.job.processed_games == 1
        assert saved.job.imported_games == 0
        assert saved.job.skipped_games == 1
        assert saved.progress["parsed"] == 0
        assert saved.progress["invalid_rejected"] == 1
        assert saved.progress["failed"] == 1
        assert retry.transition("completed").status == "completed"
        assert repository.finish_lichess_run(run_id).job.status == "completed"
    finally:
        database.close()


def test_unknown_total_requires_closed_partial_input_and_explicit_run_total() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", chunk_target_size=5, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        assert store_pgn_text(
            _pgn(variant="Standard"),
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            bump_generation=False,
        ) == (False, 0)
        with pytest.raises(ValueError, match="explicitly closed"):
            claim.transition("completed")
        with pytest.raises(ValueError, match="requires its final received-game count"):
            repository.finish_lichess_run(run_id)

        closed = claim.close_input(expected_games=1)
        assert closed.input_closed and closed.input_games == 1
        existing_chunk = repository.create_lichess_chunk(run_id, sequence=1)
        assert existing_chunk is not None
        assert existing_chunk.job.id == chunk.job.id
        with pytest.raises(ValueError, match="must be the final chunk"):
            repository.create_lichess_chunk(run_id)
        assert claim.transition("completed").status == "completed"
        completed_run = repository.finish_lichess_run(run_id, total_games=1)
        assert completed_run.job.status == "completed"
        assert completed_run.total_games == 1
    finally:
        database.close()


def test_game_and_checkpoint_roll_back_together_on_progress_failure() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        with database.transaction() as connection:
            connection.execute(
                f"""
                CREATE TRIGGER reject_chunk_checkpoint
                BEFORE UPDATE OF checkpoint ON import_jobs
                WHEN NEW.source_kind = '{LICHESS_CHUNK_SOURCE_KIND}'
                    AND EXISTS (
                        SELECT 1
                        FROM explorer_positions AS ep
                        JOIN imported_games AS ig ON ig.id = ep.game_id
                        WHERE ig.job_id = NEW.id
                    )
                BEGIN
                    SELECT RAISE(ABORT, 'forced progress write failure');
                END
                """
            )

        before = _import_state(database, chunk.job.id)
        game = chess.pgn.read_game(io.StringIO(_pgn()))
        assert game is not None
        with pytest.raises(sqlite3.IntegrityError, match="forced progress write failure"):
            store_atomic_game(
                game,
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                source_game_id="game-Alice",
                bump_generation=False,
                chunk_claim=claim,
            )
        assert _import_state(database, chunk.job.id) == before
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 0
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_positions"
        ).fetchone()[0] == 0
        saved = repository.get_lichess_chunk(chunk.job.id)
        assert saved.job.processed_games == saved.job.imported_games == 0
        assert saved.progress["db_committed"] == 0
        checkpoint = json.loads(saved.job.checkpoint)
        assert checkpoint["cursor"] == 0
        assert checkpoint["last_outcome"] is None
        with database.transaction() as connection:
            connection.execute("DROP TRIGGER reject_chunk_checkpoint")
        claim.release()
    finally:
        database.close()


def test_failed_claim_transaction_releases_ownership_for_a_later_attempt() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        with database.transaction() as connection:
            connection.execute(
                f"""
                CREATE TRIGGER reject_claim_checkpoint
                BEFORE UPDATE OF checkpoint ON import_jobs
                WHEN NEW.source_kind = '{LICHESS_CHUNK_SOURCE_KIND}'
                BEGIN
                    SELECT RAISE(ABORT, 'forced claim write failure');
                END
                """
            )
        with pytest.raises(sqlite3.IntegrityError, match="forced claim write failure"):
            repository.claim_lichess_chunk(chunk.job.id)
        with database.transaction() as connection:
            connection.execute("DROP TRIGGER reject_claim_checkpoint")
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None and claim.status == "downloading"
        claim.transition("paused")
    finally:
        database.close()


def test_expired_claim_rejects_stale_progress_and_is_recoverable() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id, lease_seconds=0.3)
        assert claim is not None
        owner = claim.owner_token
        claim.owner_token = str(uuid.uuid4())
        with pytest.raises(ValueError, match="stale, expired"):
            claim.record_progress(discovered=1)
        claim.owner_token = owner
        time.sleep(0.35)
        with pytest.raises(ValueError, match="stale, expired"):
            claim.record_progress(discovered=1)
        with pytest.raises(ValueError, match="stale, expired"):
            claim.release()

        recovered = repository.claim_lichess_chunk(chunk.job.id)
        assert recovered is not None and recovered.status == "downloading"
        assert repository.get_lichess_chunk(chunk.job.id).retries == 1
        assert recovered.record_progress(discovered=2).progress["discovered"] == 2
        recovered.transition("paused")
    finally:
        database.close()


def test_corrupt_and_unsupported_checkpoints_fail_closed() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        with database.transaction() as connection:
            checkpoint = json.loads(chunk.job.checkpoint)
            checkpoint["version"] = 99
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), chunk.job.id),
            )
        with pytest.raises(LichessImportCheckpointError, match="unsupported checkpoint"):
            repository.get_lichess_chunk(chunk.job.id)
        with pytest.raises(LichessImportCheckpointError, match="unsupported checkpoint"):
            repository.list_unfinished_lichess_chunks()
    finally:
        database.close()


def test_v2_run_and_chunk_checkpoints_migrate_on_read() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        run = repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        run_checkpoint = _as_legacy_run_checkpoint(
            json.loads(run.job.checkpoint), 2
        )
        chunk_checkpoint = _as_legacy_chunk_checkpoint(
            json.loads(chunk.job.checkpoint), 2
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(run_checkpoint), run.job.id),
            )
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(chunk_checkpoint), chunk.job.id),
            )

        assert repository.get_lichess_run(run_id).run_id == run_id
        migrated_chunk = repository.get_lichess_chunk(chunk.job.id)
        assert migrated_chunk is not None and migrated_chunk.progress["ndjson_received"] == 0
        migrated_checkpoint = json.loads(migrated_chunk.job.checkpoint)
        assert migrated_chunk.cursor == 0
        assert migrated_chunk.legacy_cursor is False
        assert migrated_checkpoint["version"] == 5
        assert migrated_checkpoint["cursor"] == 0
        assert migrated_checkpoint["cursor_state"] == "ready"
        assert migrated_checkpoint["legacy_cursor"] is False
        assert migrated_checkpoint["last_outcome"] is None
        assert migrated_chunk.processable is True
        assert all(value == 0 for value in migrated_chunk.progress.values())
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        recorded = repository.record_invalid_lichess_game(
            claim,
            sequence=1,
            source_record_sha256=hashlib.sha256(b"v2-zero").hexdigest(),
        )
        assert recorded.cursor == 1
        assert recorded.processable is True
        claim.release()
        assert json.loads(repository.get_lichess_run(run_id).job.checkpoint)["version"] == 5
    finally:
        database.close()


def test_v2_positive_progress_migrates_readably_without_inventing_cursor() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        checkpoint = _as_legacy_chunk_checkpoint(json.loads(chunk.job.checkpoint), 2)
        original_progress = dict(checkpoint["progress"])
        original_metadata = {
            key: value
            for key, value in checkpoint.items()
            if key
            not in {
                "version",
                "cursor",
                "cursor_state",
                "legacy_cursor",
                "last_outcome",
                "finalization",
            }
        }
        with database.transaction() as connection:
            connection.execute(
                """
                UPDATE import_jobs SET checkpoint = ?, processed_games = 1
                WHERE id = ?
                """,
                (json.dumps(checkpoint), chunk.job.id),
            )

        migrated = repository.get_lichess_chunk(chunk.job.id)
        assert migrated is not None
        migrated_checkpoint = json.loads(migrated.job.checkpoint)
        assert migrated_checkpoint["version"] == 5
        assert migrated_checkpoint["cursor"] is None
        assert migrated_checkpoint["cursor_state"] == "unreconciled_v2"
        assert migrated_checkpoint["last_outcome"] is None
        assert migrated_checkpoint["progress"] == original_progress
        migrated_metadata = {
            key: value
            for key, value in migrated_checkpoint.items()
            if key
            not in {
                "version",
                "cursor",
                "cursor_state",
                "legacy_cursor",
                "last_outcome",
                "staging_checkpoint",
                "staging_reconciliation",
                "finalization",
            }
        }
        assert migrated_metadata == original_metadata
        assert migrated.cursor is None
        assert migrated.processable is False
        assert migrated.job.processed_games == 1
        listed = repository.list_lichess_chunks(run_id)
        assert len(listed) == 1 and listed[0].cursor_state == "unreconciled_v2"
        checkpoint_before = database.connection.execute(
            "SELECT checkpoint FROM import_jobs WHERE id = ?", (chunk.job.id,)
        ).fetchone()
        before = _import_state(database, chunk.job.id)
        with pytest.raises(ValueError, match="unreconciled V2 cursor"):
            repository.claim_lichess_chunk(chunk.job.id)
        assert _import_state(database, chunk.job.id) == before
        saved = database.connection.execute(
            "SELECT checkpoint FROM import_jobs WHERE id = ?", (chunk.job.id,)
        ).fetchone()
        assert saved["checkpoint"] == checkpoint_before["checkpoint"]
    finally:
        database.close()


def test_pause_persists_distinct_run_state_after_claim_release() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        run = repository.create_lichess_run(
            "Alice", export_identity=_export_identity(), run_id=run_id
        )
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None

        with pytest.raises(RuntimeError, match="claim remains active"):
            repository.pause_lichess_run(run_id)

        claim.transition("paused")
        repository.record_lichess_stream_termination(run_id, "cancelled")
        paused = repository.pause_lichess_run(run_id)
        assert paused.job.status == "paused"
        assert paused.run_id == run_id
        assert paused.stream_termination == "cancelled"
        assert paused.stream_complete is False
        assert repository.get_lichess_run(run_id).job.status == "paused"
        summary = repository.list_lichess_runs(limit=10)[0]
        assert summary.status == "paused"
        assert summary.retryable is True
        assert summary.run.job.status == "paused"
    finally:
        database.close()


def test_list_lichess_runs_includes_completed_runs_and_paginates() -> None:
    database, repository = _repo()
    try:
        completed_id = str(uuid.uuid4())
        completed = repository.create_lichess_run(
            "Alice", export_identity=_export_identity(), run_id=completed_id
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET status = 'completed' WHERE id = ?",
                (completed.job.id,),
            )

        paused_id = str(uuid.uuid4())
        repository.create_lichess_run(
            "Bob",
            export_identity=_export_identity("Bob"),
            run_id=paused_id,
        )
        repository.pause_lichess_run(paused_id)

        first_page = repository.list_lichess_runs(limit=1)
        second_page = repository.list_lichess_runs(limit=1, offset=1)
        assert len(first_page) == len(second_page) == 1
        assert first_page[0].run.run_id == paused_id
        assert first_page[0].status == "paused"
        assert first_page[0].run.account == "Bob"
        assert first_page[0].run.job.created_at
        assert second_page[0].run.run_id == completed_id
        assert second_page[0].status == "completed"
        assert second_page[0].run.account == "Alice"

        with pytest.raises(ValueError, match="positive integer"):
            repository.list_lichess_runs(limit=0)
        with pytest.raises(ValueError, match="non-negative"):
            repository.list_lichess_runs(offset=-1)
    finally:
        database.close()


@pytest.mark.parametrize(
    ("outcome", "sequence"),
    [
        pytest.param("accepted", 2, id="explicit-sequence"),
        pytest.param("accepted", None, id="implicit-sequence"),
        pytest.param("accepted", 1, id="historical-c-retry"),
        pytest.param("filtered", 1, id="filtered-explicit"),
        pytest.param("filtered", None, id="filtered-implicit"),
        pytest.param("invalid", 1, id="invalid-explicit"),
        pytest.param("invalid", None, id="invalid-implicit"),
    ],
)
def test_unreconciled_v2_outcome_attempts_leave_all_import_state_unchanged(
    outcome: str, sequence: int | None
) -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=3, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=3)
        claim.transition("importing")

        with database.transaction() as connection:
            checkpoint = json.loads(
                connection.execute(
                    "SELECT checkpoint FROM import_jobs WHERE id = ?",
                    (chunk.job.id,),
                ).fetchone()["checkpoint"]
            )
            checkpoint = _as_legacy_chunk_checkpoint(checkpoint, 2)
            connection.execute(
                "UPDATE import_jobs SET processed_games = 1, checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), chunk.job.id),
            )

        before = _import_state(database, chunk.job.id)
        fingerprint = hashlib.sha256(b"legacy retry").hexdigest()
        with pytest.raises(ValueError, match="unreconciled V2 cursor"):
            if outcome == "accepted":
                store_pgn_text(
                    _pgn("Legacy retry"),
                    repository,
                    job_id=chunk.job.id,
                    source_kind="lichess_api",
                    chunk_claim=claim,
                    record_sequence=sequence,
                    bump_generation=False,
                )
            elif outcome == "filtered":
                repository.record_filtered_lichess_game(
                    claim,
                    sequence=sequence,
                    source_record_sha256=fingerprint,
                )
            else:
                repository.record_invalid_lichess_game(
                    claim,
                    sequence=sequence,
                    source_record_sha256=fingerprint,
                )
        assert _import_state(database, chunk.job.id) == before
    finally:
        database.close()


def test_completed_v2_chunk_is_readable_without_checkpoint_mutation() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        assert store_pgn_text(
            _pgn("Completed legacy"),
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            bump_generation=False,
        ) == (True, 1)
        claim.transition("completed")
        claim.release()

        with database.transaction() as connection:
            checkpoint = json.loads(
                connection.execute(
                    "SELECT checkpoint FROM import_jobs WHERE id = ?",
                    (chunk.job.id,),
                ).fetchone()["checkpoint"]
            )
            checkpoint = _as_legacy_chunk_checkpoint(checkpoint, 2)
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), chunk.job.id),
            )
        original = database.connection.execute(
            "SELECT checkpoint FROM import_jobs WHERE id = ?", (chunk.job.id,)
        ).fetchone()["checkpoint"]
        before = _import_state(database, chunk.job.id)

        completed = repository.get_lichess_chunk(chunk.job.id)
        assert completed is not None and completed.status == "completed"
        assert completed.cursor is None
        assert completed.cursor_state == "unreconciled_v2"
        assert repository.list_lichess_chunks(run_id)[0].status == "completed"
        assert repository.claim_lichess_chunk(chunk.job.id) is None
        saved = database.connection.execute(
            "SELECT checkpoint FROM import_jobs WHERE id = ?", (chunk.job.id,)
        ).fetchone()["checkpoint"]
        assert saved == original
        assert _import_state(database, chunk.job.id) == before
    finally:
        database.close()


def test_v2_list_migration_commits_rows_independently_and_skips_v3_updates() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        first = repository.create_lichess_chunk(run_id)
        second = repository.create_lichess_chunk(run_id)
        assert first is not None and second is not None
        first_checkpoint = _as_legacy_chunk_checkpoint(
            json.loads(first.job.checkpoint), 2
        )
        second_checkpoint = _as_legacy_chunk_checkpoint(
            json.loads(second.job.checkpoint), 2
        )
        second_checkpoint["progress"]["parsed"] = 1
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(first_checkpoint), first.job.id),
            )
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(second_checkpoint), second.job.id),
            )

        with pytest.raises(LichessImportCheckpointError, match="unreconciled"):
            repository.list_unfinished_lichess_chunks()

        first_row = database.connection.execute(
            "SELECT checkpoint FROM import_jobs WHERE id = ?", (first.job.id,)
        ).fetchone()
        second_row = database.connection.execute(
            "SELECT checkpoint FROM import_jobs WHERE id = ?", (second.job.id,)
        ).fetchone()
        assert json.loads(first_row["checkpoint"])["version"] == 5
        assert json.loads(second_row["checkpoint"])["version"] == 2
        assert database.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        sentinel = "2000-01-01 00:00:00"
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET updated_at = ? WHERE id = ?",
                (sentinel, first.job.id),
            )
        repository.get_lichess_chunk(first.job.id)
        unchanged = database.connection.execute(
            "SELECT updated_at FROM import_jobs WHERE id = ?", (first.job.id,)
        ).fetchone()
        assert unchanged["updated_at"] == sentinel
    finally:
        database.close()


def test_v2_positive_progress_does_not_infer_retry_cursor() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=2, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=2)
        claim.transition("importing")
        source_record = '[Event "Bad"]\n[Variant "Atomic"]\n\n1. e2e5 *\n'
        assert store_pgn_text(
            source_record,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            bump_generation=False,
        ) == (False, 0)
        claim.transition("paused")

        saved = repository.get_lichess_chunk(chunk.job.id)
        assert saved is not None
        checkpoint = _as_legacy_chunk_checkpoint(
            json.loads(saved.job.checkpoint), 2
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), chunk.job.id),
            )

        migrated = repository.get_lichess_chunk(chunk.job.id)
        assert migrated is not None
        migrated_checkpoint = json.loads(migrated.job.checkpoint)
        assert migrated.cursor is None
        assert migrated.cursor_state == "unreconciled_v2"
        assert migrated.processable is False
        assert migrated_checkpoint["cursor"] is None
        assert migrated_checkpoint["cursor_state"] == "unreconciled_v2"
        assert migrated_checkpoint["legacy_cursor"] is False
        assert migrated_checkpoint["last_outcome"] is None
        before = _import_state(database, chunk.job.id)
        with pytest.raises(ValueError, match="unreconciled V2 cursor"):
            repository.claim_lichess_chunk(chunk.job.id)
        assert _import_state(database, chunk.job.id) == before
    finally:
        database.close()


def test_v4_checkpoint_rejects_unknown_fields() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        checkpoint = _as_legacy_chunk_checkpoint(
            json.loads(chunk.job.checkpoint), 4
        )
        checkpoint["unrecognized"] = True
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), chunk.job.id),
            )

        with pytest.raises(LichessImportCheckpointError, match="V4.*shape"):
            repository.get_lichess_chunk(chunk.job.id)
    finally:
        database.close()


def test_v5_checkpoint_rejects_unknown_fields() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        checkpoint = json.loads(chunk.job.checkpoint)
        checkpoint["unrecognized"] = True
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), chunk.job.id),
            )

        with pytest.raises(LichessImportCheckpointError, match="V5.*shape"):
            repository.get_lichess_chunk(chunk.job.id)
    finally:
        database.close()


def test_v3_outcome_without_operation_identity_migrates_to_legacy_cursor() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=2, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=2)
        claim.transition("importing")
        first_record = _pgn("Legacy first")
        assert store_pgn_text(
            first_record,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            source_game_id="legacy-first",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (True, 1)

        with database.transaction() as connection:
            checkpoint = json.loads(
                connection.execute(
                    "SELECT checkpoint FROM import_jobs WHERE id = ?",
                    (chunk.job.id,),
                ).fetchone()["checkpoint"]
            )
            checkpoint = _as_legacy_chunk_checkpoint(checkpoint, 3)
            checkpoint["last_outcome"].pop("operation_identity")
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), chunk.job.id),
            )

        migrated = repository.get_lichess_chunk(chunk.job.id)
        assert migrated is not None
        migrated_checkpoint = json.loads(migrated.job.checkpoint)
        assert migrated_checkpoint["version"] == 5
        assert migrated.cursor == 1
        assert migrated.cursor_state == "ready"
        assert migrated.processable is True
        assert migrated.legacy_cursor is True
        assert migrated_checkpoint["last_outcome"] is None
        assert migrated.job.imported_games == 1

        with pytest.raises(ValueError, match="stale"):
            store_pgn_text(
                first_record,
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                source_game_id="legacy-first",
                chunk_claim=claim,
                record_sequence=1,
                bump_generation=False,
            )
        assert store_pgn_text(
            _pgn("Legacy second"),
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            source_game_id="legacy-second",
            chunk_claim=claim,
            bump_generation=False,
        ) == (True, 0)
        current = repository.get_lichess_chunk(chunk.job.id)
        assert current is not None
        assert current.cursor == 2
        assert current.legacy_cursor is False
        assert current.job.processed_games == current.job.imported_games == 2
    finally:
        database.close()


def test_malformed_v3_checkpoint_is_rejected_before_migration_write() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        checkpoint = _as_legacy_chunk_checkpoint(
            json.loads(chunk.job.checkpoint), 3
        )
        checkpoint["cursor"] = 1
        malformed_v3 = json.dumps(checkpoint, separators=(",", ":"), sort_keys=True)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (malformed_v3, chunk.job.id),
            )

        with pytest.raises(LichessImportCheckpointError):
            repository.get_lichess_chunk(chunk.job.id)

        saved = database.connection.execute(
            "SELECT checkpoint FROM import_jobs WHERE id = ?", (chunk.job.id,)
        ).fetchone()
        assert saved["checkpoint"] == malformed_v3
        assert json.loads(saved["checkpoint"])["version"] == 3
    finally:
        database.close()


def test_v3_checkpoint_migration_failure_preserves_original_content() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        checkpoint = _as_legacy_chunk_checkpoint(
            json.loads(chunk.job.checkpoint), 3
        )
        original_v3 = json.dumps(checkpoint, indent=2, sort_keys=True)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (original_v3, chunk.job.id),
            )
            connection.execute(
                f"""
                CREATE TRIGGER reject_v3_checkpoint_migration
                BEFORE UPDATE OF checkpoint ON import_jobs
                WHEN OLD.id = {chunk.job.id}
                BEGIN
                    SELECT RAISE(ABORT, 'forced migration failure');
                END
                """
            )

        with pytest.raises(sqlite3.IntegrityError, match="forced migration failure"):
            repository.get_lichess_chunk(chunk.job.id)

        saved = database.connection.execute(
            "SELECT checkpoint FROM import_jobs WHERE id = ?", (chunk.job.id,)
        ).fetchone()
        assert saved["checkpoint"] == original_v3
        assert json.loads(saved["checkpoint"])["version"] == 3
    finally:
        database.close()


def test_chunk_cursor_replay_is_idempotent_and_rejects_stale_or_gaps() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=3, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=3)
        claim.transition("importing")
        first_record = _pgn("Alice")

        assert store_pgn_text(
            first_record,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (True, 1)
        after_commit = repository.get_lichess_chunk(chunk.job.id)
        assert after_commit is not None
        checkpoint_after_commit = after_commit.job.checkpoint
        assert json.loads(checkpoint_after_commit)["cursor"] == 1
        assert json.loads(checkpoint_after_commit)["last_outcome"]["source_record_sha256"] == (
            hashlib.sha256(first_record.encode("utf-8")).hexdigest()
        )

        assert store_pgn_text(
            first_record,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (True, 1)
        replayed = repository.get_lichess_chunk(chunk.job.id)
        assert replayed is not None
        assert replayed.job.checkpoint == checkpoint_after_commit
        assert replayed.cursor == 1
        assert replayed.job.processed_games == 1

        with pytest.raises(ValueError, match="stale"):
            store_pgn_text(
                _pgn("Different"),
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                chunk_claim=claim,
                record_sequence=1,
                bump_generation=False,
            )
        with pytest.raises(ValueError, match="gap"):
            store_pgn_text(
                _pgn("Gap"),
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                chunk_claim=claim,
                record_sequence=3,
                bump_generation=False,
            )
        with pytest.raises(ValueError, match="stale"):
            store_pgn_text(
                first_record,
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                chunk_claim=claim,
                record_sequence=0,
                bump_generation=False,
            )

        assert store_pgn_text(
            _pgn("Second"),
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            record_sequence=2,
            bump_generation=False,
        ) == (True, 0)
        stale = repository.get_lichess_chunk(chunk.job.id)
        assert stale is not None
        assert stale.job.processed_games == 2
        assert stale.cursor == 2
        assert json.loads(stale.job.checkpoint)["cursor"] == 2
    finally:
        database.close()


@pytest.mark.parametrize("changed_metadata", ["source_game_id", "extra_header"])
def test_accepted_replay_requires_identical_persistence_metadata(
    changed_metadata: str,
) -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=2, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        source_record = _pgn("Metadata")

        assert store_pgn_text(
            source_record,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            source_game_id="source-A",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (True, 1)
        first = repository.get_lichess_chunk(chunk.job.id)
        assert first is not None
        checkpoint = json.loads(first.job.checkpoint)
        first_game_id = checkpoint["last_outcome"]["database_game_id"]
        assert checkpoint["last_outcome"]["source_record_sha256"] == hashlib.sha256(
            source_record.encode("utf-8")
        ).hexdigest()
        assert database.connection.execute(
            "SELECT id FROM imported_games WHERE job_id = ?", (chunk.job.id,)
        ).fetchone()["id"] == first_game_id
        before = _import_state(database, chunk.job.id)

        retry_source_game_id = "source-A"
        retry_extra_headers = None
        if changed_metadata == "source_game_id":
            retry_source_game_id = "source-B"
        else:
            retry_extra_headers = {"WhiteElo": "2400"}
        with pytest.raises(ValueError, match="different operation identity"):
            store_pgn_text(
                source_record,
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                source_game_id=retry_source_game_id,
                extra_headers=retry_extra_headers,
                chunk_claim=claim,
                record_sequence=1,
                bump_generation=False,
            )
        assert _import_state(database, chunk.job.id) == before

        assert store_pgn_text(
            source_record,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            source_game_id="source-A",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (True, 1)
        replayed = repository.get_lichess_chunk(chunk.job.id)
        assert replayed is not None
        assert replayed.job.checkpoint == first.job.checkpoint
        assert json.loads(replayed.job.checkpoint)["last_outcome"][
            "database_game_id"
        ] == first_game_id
        assert _import_state(database, chunk.job.id) == before
    finally:
        database.close()


def test_accepted_replay_treats_omitted_optional_metadata_as_none() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        source_record_sha256 = hashlib.sha256(b"record").hexdigest()
        fields = {
            "job_id": chunk.job.id,
            "source_kind": "lichess_api",
            "source_game_id": None,
            "white": None,
            "black": None,
            "result": "*",
            "variant": "Atomic",
            "played_at": None,
            "pgn_hash": "empty-metadata",
            "positions": [],
            "chunk_claim": claim,
            "record_sequence": 1,
            "source_record_sha256": source_record_sha256,
            "bump_generation": False,
        }

        first = repository.add_game_with_positions(**fields)
        before = _import_state(database, chunk.job.id)
        explicit_none = {
            **fields,
            "pgn": None,
            "white_elo": None,
            "black_elo": None,
            "time_control": None,
            "site": None,
            "date_played": None,
        }
        assert repository.add_game_with_positions(**explicit_none) == first
        assert _import_state(database, chunk.job.id) == before
    finally:
        database.close()


@pytest.mark.parametrize(
    ("field", "original", "changed"),
    [
        ("source_game_id", None, ""),
        ("white", None, ""),
        ("black", None, ""),
        ("result", "*", "1-0"),
        ("variant", "Atomic", "Standard"),
        ("played_at", None, 0),
        ("pgn", None, ""),
        ("white_elo", None, ""),
        ("black_elo", None, ""),
        ("time_control", None, ""),
        ("site", None, ""),
        ("date_played", None, ""),
    ],
)
def test_accepted_replay_rejects_supported_metadata_distinctions(
    field: str, original: object, changed: object
) -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        fields = {
            "job_id": chunk.job.id,
            "source_kind": "lichess_api",
            "source_game_id": None,
            "white": None,
            "black": None,
            "result": "*",
            "variant": "Atomic",
            "played_at": None,
            "pgn_hash": "metadata-identity",
            "positions": [],
            "chunk_claim": claim,
            "record_sequence": 1,
            "source_record_sha256": hashlib.sha256(b"record").hexdigest(),
            "bump_generation": False,
        }
        fields[field] = original
        repository.add_game_with_positions(**fields)
        before = _import_state(database, chunk.job.id)

        changed_fields = {**fields, field: changed}
        with pytest.raises(ValueError, match="different operation identity"):
            repository.add_game_with_positions(**changed_fields)
        assert _import_state(database, chunk.job.id) == before
    finally:
        database.close()


@pytest.mark.parametrize(
    ("first_kind", "replay_kind"),
    [
        ("accepted", "invalid"),
        ("invalid", "filtered"),
        ("filtered", "accepted"),
    ],
)
def test_chunk_cursor_replay_rejects_a_different_outcome_kind(
    first_kind: str, replay_kind: str
) -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=2, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        source_record = _pgn("Alice")
        fingerprint = hashlib.sha256(source_record.encode("utf-8")).hexdigest()

        if first_kind == "accepted":
            assert store_pgn_text(
                source_record,
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                chunk_claim=claim,
                record_sequence=1,
                bump_generation=False,
            ) == (True, 1)
        elif first_kind == "invalid":
            repository.record_invalid_lichess_game(
                claim, sequence=1, source_record_sha256=fingerprint
            )
        else:
            repository.record_filtered_lichess_game(
                claim, sequence=1, source_record_sha256=fingerprint
            )

        before = repository.get_lichess_chunk(chunk.job.id)
        assert before is not None
        before_state = (
            before.job.checkpoint,
            before.job.processed_games,
            before.job.imported_games,
            before.job.skipped_games,
            before.job.positions_added,
        )
        before_games = database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0]
        before_positions = database.connection.execute(
            "SELECT COUNT(*) FROM imported_positions"
        ).fetchone()[0]

        with pytest.raises(ValueError, match="different outcome kind"):
            if replay_kind == "invalid":
                repository.record_invalid_lichess_game(
                    claim, sequence=1, source_record_sha256=fingerprint
                )
            elif replay_kind == "filtered":
                repository.record_filtered_lichess_game(
                    claim, sequence=1, source_record_sha256=fingerprint
                )
            else:
                repository.add_game_with_positions(
                    job_id=chunk.job.id,
                    source_kind="lichess_api",
                    source_game_id="would-be-added",
                    white="Alice",
                    black="Bob",
                    result="*",
                    variant="Atomic",
                    played_at=None,
                    pgn_hash="would-be-added",
                    positions=[],
                    chunk_claim=claim,
                    record_sequence=1,
                    source_record_sha256=fingerprint,
                )

        after = repository.get_lichess_chunk(chunk.job.id)
        assert after is not None
        assert (
            after.job.checkpoint,
            after.job.processed_games,
            after.job.imported_games,
            after.job.skipped_games,
            after.job.positions_added,
        ) == before_state
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == before_games
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_positions"
        ).fetchone()[0] == before_positions
    finally:
        database.close()


def test_duplicate_accepted_outcome_rejects_identity_mismatch_and_replays() -> None:
    database, repository = _repo()
    try:
        source_record = _pgn("Alice")
        legacy_job_id = repository.create_job("local_pgn", "existing.pgn")
        assert store_pgn_text(
            source_record,
            repository,
            job_id=legacy_job_id,
            source_kind="local_pgn",
            bump_generation=False,
        ) == (True, 1)

        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")

        assert store_pgn_text(
            source_record,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            source_game_id="A",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (False, 0)
        first = repository.get_lichess_chunk(chunk.job.id)
        assert first is not None
        assert first.job.processed_games == 1
        assert first.job.skipped_games == 1
        assert first.progress["duplicate_skipped"] == 1
        assert first.job.checkpoint is not None
        first_checkpoint = first.job.checkpoint
        before = _import_state(database, chunk.job.id)

        with pytest.raises(ValueError, match="different operation identity"):
            store_pgn_text(
                source_record,
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                source_game_id="B",
                chunk_claim=claim,
                record_sequence=1,
                bump_generation=False,
            )
        assert _import_state(database, chunk.job.id) == before

        assert store_pgn_text(
            source_record,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            source_game_id="A",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (False, 0)
        replay = repository.get_lichess_chunk(chunk.job.id)
        assert replay is not None
        assert replay.job.checkpoint == first_checkpoint
        assert replay.job.processed_games == 1
        assert replay.job.skipped_games == 1
        assert _import_state(database, chunk.job.id) == before
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 1
    finally:
        database.close()


@pytest.mark.parametrize("kind", ["accepted", "invalid", "filtered"])
@pytest.mark.parametrize(
    ("sequence", "fingerprint"),
    [(None, None), (1, "A" * 64)],
)
def test_chunk_outcomes_require_canonical_fingerprints_before_mutation(
    kind: str, sequence: int | None, fingerprint: str | None
) -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        before = repository.get_lichess_chunk(chunk.job.id)
        assert before is not None
        before_checkpoint = before.job.checkpoint

        with pytest.raises(ValueError, match="lowercase SHA-256"):
            if kind == "invalid":
                repository.record_invalid_lichess_game(
                    claim, sequence=sequence, source_record_sha256=fingerprint
                )
            elif kind == "filtered":
                repository.record_filtered_lichess_game(
                    claim, sequence=sequence, source_record_sha256=fingerprint
                )
            else:
                repository.add_game_with_positions(
                    job_id=chunk.job.id,
                    source_kind="lichess_api",
                    source_game_id="uncommitted",
                    white="Alice",
                    black="Bob",
                    result="*",
                    variant="Atomic",
                    played_at=None,
                    pgn_hash="uncommitted",
                    positions=[],
                    chunk_claim=claim,
                    record_sequence=sequence,
                    source_record_sha256=fingerprint,
                )

        after = repository.get_lichess_chunk(chunk.job.id)
        assert after is not None
        assert after.job.checkpoint == before_checkpoint
        assert after.job.processed_games == after.job.imported_games == 0
        assert after.job.skipped_games == after.job.positions_added == 0
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 0
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_positions"
        ).fetchone()[0] == 0
    finally:
        database.close()


@pytest.mark.parametrize("bad_fingerprint", [None, "A" * 64])
def test_v4_positive_cursor_rejects_corrupt_stored_fingerprint_without_writes(
    bad_fingerprint: str | None,
) -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        source_record = _pgn("Persisted")
        assert store_pgn_text(
            source_record,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            source_game_id="persisted-game",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (True, 1)

        with database.transaction() as connection:
            checkpoint = json.loads(
                connection.execute(
                    "SELECT checkpoint FROM import_jobs WHERE id = ?",
                    (chunk.job.id,),
                ).fetchone()["checkpoint"]
            )
            assert checkpoint["cursor"] == 1
            assert checkpoint["legacy_cursor"] is False
            checkpoint["last_outcome"]["source_record_sha256"] = bad_fingerprint
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), chunk.job.id),
            )
        before = _import_state(database, chunk.job.id)

        with pytest.raises(LichessImportCheckpointError, match="invalid committed outcome"):
            repository.get_lichess_chunk(chunk.job.id)
        assert _import_state(database, chunk.job.id) == before

        with pytest.raises(LichessImportCheckpointError, match="invalid committed outcome"):
            store_pgn_text(
                source_record,
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                source_game_id="persisted-game",
                chunk_claim=claim,
                record_sequence=1,
                bump_generation=False,
            )
        assert _import_state(database, chunk.job.id) == before
    finally:
        database.close()


def test_corrupt_chunk_semantics_reject_accepted_game_before_any_write() -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")
        with database.transaction() as connection:
            checkpoint = json.loads(
                connection.execute(
                    "SELECT checkpoint FROM import_jobs WHERE id = ?",
                    (chunk.job.id,),
                ).fetchone()["checkpoint"]
            )
            checkpoint["progress"]["parsed"] = 1
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), chunk.job.id),
            )
        before = database.connection.execute(
            """
            SELECT checkpoint, processed_games, imported_games, skipped_games,
                positions_added
            FROM import_jobs WHERE id = ?
            """,
            (chunk.job.id,),
        ).fetchone()
        explorer_tables = database.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'explorer_%'"
        ).fetchall()
        explorer_counts = {
            row["name"]: database.connection.execute(
                f'SELECT COUNT(*) FROM "{row["name"]}"'
            ).fetchone()[0]
            for row in explorer_tables
        }

        with pytest.raises(LichessImportCheckpointError, match="unreconciled"):
            store_pgn_text(
                _pgn(),
                repository,
                job_id=chunk.job.id,
                source_kind="lichess_api",
                chunk_claim=claim,
                bump_generation=False,
            )

        after = database.connection.execute(
            """
            SELECT checkpoint, processed_games, imported_games, skipped_games,
                positions_added
            FROM import_jobs WHERE id = ?
            """,
            (chunk.job.id,),
        ).fetchone()
        assert tuple(after) == tuple(before)
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 0
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_positions"
        ).fetchone()[0] == 0
        assert {
            row["name"]: database.connection.execute(
                f'SELECT COUNT(*) FROM "{row["name"]}"'
            ).fetchone()[0]
            for row in explorer_tables
        } == explorer_counts
    finally:
        database.close()


@pytest.mark.parametrize(
    "pgn_text",
    [
        _pgn("Filtered", variant="Standard"),
        '[Event "Bad"]\n[Variant "Atomic"]\n\n1. e2e5 *\n',
    ],
)
def test_filtered_and_invalid_chunk_outcomes_are_idempotent(pgn_text: str) -> None:
    database, repository = _repo()
    try:
        run_id = str(uuid.uuid4())
        repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        claim = repository.claim_lichess_chunk(chunk.job.id)
        assert claim is not None
        claim.record_progress(ndjson_received=1)
        claim.transition("importing")

        assert store_pgn_text(
            pgn_text,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (False, 0)
        first = repository.get_lichess_chunk(chunk.job.id)
        assert first is not None
        assert json.loads(first.job.checkpoint)["last_outcome"][
            "source_record_sha256"
        ] == hashlib.sha256(pgn_text.encode("utf-8")).hexdigest()
        assert store_pgn_text(
            pgn_text,
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            record_sequence=1,
            bump_generation=False,
        ) == (False, 0)
        replay = repository.get_lichess_chunk(chunk.job.id)
        assert replay is not None
        assert replay.job.checkpoint == first.job.checkpoint
        assert replay.job.processed_games == 1
    finally:
        database.close()


@_requires_windows
def test_accepted_chunk_write_waits_for_background_mutex_timeout(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "accepted-contention.sqlite3"
    database = Database(database_path)
    database.migrate()
    repository = ImportRepository(database)
    run_id = str(uuid.uuid4())
    repository.create_lichess_run("Alice", total_games=1, run_id=run_id)
    chunk = repository.create_lichess_chunk(run_id)
    assert chunk is not None
    claim = repository.claim_lichess_chunk(chunk.job.id)
    assert claim is not None
    claim.record_progress(ndjson_received=1)
    claim.transition("importing")

    holder_script = """
import sys
import time
from atomic_lab.storage.process_lock import DatabaseProcessLock

lock = DatabaseProcessLock(sys.argv[1])
result = lock.acquire(5)
print("held" if result.acquired else "busy", flush=True)
if result.acquired:
    time.sleep(0.5)
    lock.release()
"""
    environment = os.environ.copy()
    source_path = str(Path(__file__).resolve().parents[2] / "src")
    environment["PYTHONPATH"] = os.pathsep.join(
        [source_path, environment.get("PYTHONPATH", "")]
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(database_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"
        assert store_pgn_text(
            _pgn(),
            repository,
            job_id=chunk.job.id,
            source_kind="lichess_api",
            chunk_claim=claim,
            bump_generation=False,
        ) == (True, 1)
        stdout, stderr = holder.communicate(timeout=10)
        assert holder.returncode == 0, (stdout, stderr)
    finally:
        if holder.poll() is None:
            holder.terminate()
            holder.communicate(timeout=10)
        database.close()


@_requires_windows
def test_cross_process_chunk_creation_and_claim_ownership(tmp_path: Path) -> None:
    database_path = tmp_path / "lichess-jobs.sqlite3"
    database = Database(database_path)
    database.migrate()
    repository = ImportRepository(database)
    run_id = str(uuid.uuid4())

    child_script = """
import sys
import time
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportRepository

database = Database(sys.argv[1])
repository = ImportRepository(database)
operation = sys.argv[2]
if operation == "create":
    run = repository.create_lichess_run("Alice", run_id=sys.argv[3])
    chunk = repository.create_lichess_chunk(sys.argv[3], sequence=1)
    print(str(run.job.id) + ":" + str(chunk.job.id))
elif operation == "hold":
    claim = repository.claim_lichess_chunk(int(sys.argv[3]))
    print("busy" if claim is None else "held:" + claim.status, flush=True)
    if claim is not None:
        time.sleep(60)
else:
    claim = repository.claim_lichess_chunk(int(sys.argv[3]))
    if claim is None:
        print("busy")
    else:
        print("claimed:" + claim.status)
        claim.transition("paused")
database.close()
"""
    environment = os.environ.copy()
    source_path = str(Path(__file__).resolve().parents[2] / "src")
    environment["PYTHONPATH"] = os.pathsep.join(
        [source_path, environment.get("PYTHONPATH", "")]
    )

    creators = [
        subprocess.Popen(
            [sys.executable, "-c", child_script, str(database_path), "create", run_id],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
        )
        for _ in range(2)
    ]
    create_results = [process.communicate(timeout=20) for process in creators]
    assert all(process.returncode == 0 for process in creators), create_results
    assert len({stdout.strip() for stdout, _ in create_results}) == 1
    run_id_num, chunk_id_text = create_results[0][0].strip().split(":")
    assert repository.get_lichess_run(run_id).job.id == int(run_id_num)
    chunk_id = int(chunk_id_text)

    claim = repository.claim_lichess_chunk(chunk_id)
    assert claim is not None
    blocked = subprocess.run(
        [
            sys.executable,
            "-c",
            child_script,
            str(database_path),
            "claim",
            str(chunk_id),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        env=environment,
        check=True,
    )
    assert blocked.stdout.strip() == "busy"
    claim.transition("paused")

    recovered = subprocess.run(
        [
            sys.executable,
            "-c",
            child_script,
            str(database_path),
            "claim",
            str(chunk_id),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        env=environment,
        check=True,
    )
    assert recovered.stdout.strip() == "claimed:downloading"

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            child_script,
            str(database_path),
            "hold",
            str(chunk_id),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    assert holder.stdout is not None
    held = holder.stdout.readline().strip()
    if holder.poll() is None:
        holder.terminate()
    holder_out, holder_err = holder.communicate(timeout=20)
    assert held == "held:downloading", (holder.returncode, holder_out, holder_err)
    reclaimed = repository.claim_lichess_chunk(chunk_id)
    assert reclaimed is not None and reclaimed.status == "downloading", (
        holder.returncode,
        holder_out,
        holder_err,
        repository.get_lichess_chunk(chunk_id),
    )
    assert repository.get_lichess_chunk(chunk_id).retries == 1
    reclaimed.transition("paused")
    database.close()
