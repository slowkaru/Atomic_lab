from __future__ import annotations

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
        repository.record_filtered_lichess_game(retried)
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
            repository._record_invalid_lichess_game(retried)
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
                BEGIN
                    SELECT RAISE(ABORT, 'forced progress write failure');
                END
                """
            )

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
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 0
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_positions"
        ).fetchone()[0] == 0
        saved = repository.get_lichess_chunk(chunk.job.id)
        assert saved.job.processed_games == saved.job.imported_games == 0
        assert saved.progress["db_committed"] == 0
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
