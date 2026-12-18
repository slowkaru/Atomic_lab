from __future__ import annotations

import multiprocessing
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest

import atomic_lab.importing.lichess_import_worker as worker
import atomic_lab.importing.lichess_importer_ownership as ownership
import atomic_lab.storage.repositories as repository_module
from atomic_lab.importing.lichess import LichessGameRecord
from atomic_lab.importing.lichess_importer_ownership import (
    LichessImporterExecution,
    lichess_importer_lock,
    stage_and_import_lichess_run,
)
from atomic_lab.importing.lichess_staging_importer import stage_lichess_run
from atomic_lab.storage.database import Database
from atomic_lab.storage.process_lock import AcquireResult, ProcessLockTimeout
from atomic_lab.storage.repositories import ImportRepository


def _try_importer_lock_in_child(path: str, results) -> None:
    database = Database(path)
    lock = lichess_importer_lock(database)
    acquired = lock.acquire(0.15)
    results.put((acquired.acquired, acquired.abandoned))
    if acquired.acquired:
        lock.release()
    database.close()


def _hold_importer_lock_in_child(path: str, ready) -> None:
    database = Database(path)
    lock = lichess_importer_lock(database)
    acquired = lock.acquire(5)
    if acquired.acquired:
        ready.set()
        threading.Event().wait(60)


class _FakeClient:
    def __init__(self, factory):
        self.factory = factory

    def iter_user_games(self, _account: str, *, cancel_event=None, **_kwargs):
        return self.factory(cancel_event)


def _game(game_id: str = "ownership-test") -> LichessGameRecord:
    return LichessGameRecord(
        game_id=game_id,
        created_at=1,
        pgn=(
            '[Event "Ownership test"]\n'
            '[White "Alice"]\n'
            '[Black "Bob"]\n'
            '[Result "*"]\n'
            '[Variant "Atomic"]\n\n'
            "1. e4 *\n"
        ),
    )


def test_importer_lock_is_database_scoped_and_ordinary_writes_are_independent() -> None:
    first = Database(":memory:")
    second = Database(":memory:")
    first.migrate()
    second.migrate()
    first_lock = lichess_importer_lock(first)
    second_lock = lichess_importer_lock(second)
    try:
        assert first_lock.name != second_lock.name
        execution = LichessImporterExecution(first, lambda _event: None)
        assert execution.cross_process is False
        with first_lock.hold(0):
            acquired = threading.Event()
            errors: list[BaseException] = []

            def use_other_database() -> None:
                try:
                    with lichess_importer_lock(second).hold(0):
                        acquired.set()
                except BaseException as exc:
                    errors.append(exc)

            thread = threading.Thread(target=use_other_database)
            thread.start()
            thread.join(2)
            assert not thread.is_alive()
            assert not errors
            assert acquired.is_set()

            first.connection.execute("CREATE TABLE ownership_write (value INTEGER)")
            write_done = threading.Event()
            write_errors: list[BaseException] = []

            def ordinary_write() -> None:
                try:
                    with first.transaction(timeout=1) as connection:
                        connection.execute(
                            "INSERT INTO ownership_write (value) VALUES (1)"
                        )
                except BaseException as exc:
                    write_errors.append(exc)
                finally:
                    write_done.set()

            writer = threading.Thread(target=ordinary_write)
            writer.start()
            assert write_done.wait(2)
            writer.join()
            assert not write_errors
            assert first.connection.execute(
                "SELECT value FROM ownership_write"
            ).fetchone()[0] == 1
    finally:
        first.close()
        second.close()


def test_file_backed_database_instances_share_importer_identity(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite"
    first = Database(path)
    second = Database(path)
    try:
        first_lock = lichess_importer_lock(first)
        second_lock = lichess_importer_lock(second)
        assert first_lock.name == second_lock.name
        assert first_lock.cross_process is (sys.platform == "win32")
    finally:
        first.close()
        second.close()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows named mutexes")
def test_importer_lock_excludes_processes_and_reports_abandonment(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "cross-process.sqlite")
    database = Database(path)
    context = multiprocessing.get_context("spawn")
    lock = lichess_importer_lock(database)
    try:
        with lock.hold(0):
            results = context.Queue()
            child = context.Process(
                target=_try_importer_lock_in_child,
                args=(path, results),
            )
            child.start()
            child.join(10)
            assert child.exitcode == 0
            assert results.get(timeout=2) == (False, False)
            results.close()

        ready = context.Event()
        child = context.Process(
            target=_hold_importer_lock_in_child,
            args=(path, ready),
        )
        child.start()
        assert ready.wait(10)
        child.terminate()
        child.join(10)
        assert not child.is_alive()
        acquired = lock.acquire(2)
        assert acquired.acquired
        assert acquired.abandoned
        lock.release()
    finally:
        database.close()


def test_stage_busy_rejects_before_creating_a_run(tmp_path: Path) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    run_id = str(uuid.uuid4())
    failure: list[BaseException] = []
    try:
        with lichess_importer_lock(database).hold(0):
            def stage() -> None:
                try:
                    stage_lichess_run(
                        repository,
                        _FakeClient(lambda _event: iter(())),
                        tmp_path,
                        "Alice",
                        run_id=run_id,
                        importer_lock_timeout=0,
                    )
                except BaseException as exc:
                    failure.append(exc)

            thread = threading.Thread(target=stage)
            thread.start()
            thread.join(2)
            assert not thread.is_alive()

        assert len(failure) == 1
        assert isinstance(failure[0], ProcessLockTimeout)
        assert repository.get_lichess_run(run_id) is None
    finally:
        database.close()


def test_execution_timeout_keeps_lock_until_owner_thread_stops() -> None:
    database = Database(":memory:")
    database.migrate()
    started = threading.Event()
    finish = threading.Event()

    def operation(cancel_event: threading.Event) -> bool:
        started.set()
        while not finish.wait(0.005):
            if cancel_event.is_set():
                continue
        return cancel_event.is_set()

    execution = LichessImporterExecution(database, operation).start()
    try:
        assert started.wait(2)
        shutdown = execution.shutdown(timeout=0.01)
        assert shutdown.stopped is False
        assert shutdown.still_stopping is True
        assert shutdown.succeeded is None
        with pytest.raises(ProcessLockTimeout):
            with lichess_importer_lock(database).hold(0):
                pass

        finish.set()
        shutdown = execution.shutdown(timeout=2)
        assert shutdown.stopped is True
        assert shutdown.still_stopping is False
        assert shutdown.succeeded is True
        assert execution.result() is True
        with lichess_importer_lock(database).hold(0):
            pass
    finally:
        finish.set()
        database.close()


def test_execution_releases_ownership_after_controlled_failure() -> None:
    database = Database(":memory:")
    database.migrate()

    def fail(_cancel_event: threading.Event) -> None:
        raise RuntimeError("controlled worker failure")

    execution = LichessImporterExecution(database, fail).start()
    try:
        with pytest.raises(RuntimeError, match="controlled worker failure"):
            execution.result(timeout=2)
        assert execution.wait().succeeded is False
        with lichess_importer_lock(database).hold(0):
            pass
    finally:
        database.close()


def test_execution_preserves_abandoned_mutex_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database(":memory:")

    class AbandonedLock:
        cross_process = True

        @contextmanager
        def hold(self, _timeout):
            yield AcquireResult(acquired=True, abandoned=True)

    monkeypatch.setattr(ownership, "lichess_importer_lock", lambda _db: AbandonedLock())
    execution = LichessImporterExecution(database, lambda _event: "recovered").start()
    try:
        assert execution.result(timeout=2) == "recovered"
        assert execution.abandoned is True
    finally:
        database.close()


def test_stage_and_import_hands_off_expired_claims_to_sequential_worker_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr(repository_module.time, "time", lambda: clock["now"])
    original_claim = repository.claim_lichess_chunk
    staging_claims = []
    worker_claims = []
    importing = False

    def track_claim(job_id: int, **kwargs):
        nonlocal importing
        if importing and worker_claims:
            assert worker_claims[-1]._released
        claim = original_claim(job_id, **kwargs)
        assert claim is not None
        (worker_claims if importing else staging_claims).append(claim)
        return claim

    original_import = worker.import_lichess_run

    def import_after_staging_claims_expire(*args, **kwargs):
        nonlocal importing
        assert "active_claims" not in kwargs
        assert len(staging_claims) == 2
        assert all(claim._released for claim in staging_claims)
        staged_leases = [
            repository.get_lichess_chunk(claim.job_id).lease_expires_at
            for claim in staging_claims
        ]
        clock["now"] += 301
        assert all(
            expiry is not None and expiry < clock["now"]
            for expiry in staged_leases
        )
        importing = True
        return original_import(*args, **kwargs)

    repository.claim_lichess_chunk = track_claim
    monkeypatch.setattr(
        worker, "import_lichess_run", import_after_staging_claims_expire
    )
    try:
        result = stage_and_import_lichess_run(
            repository,
            _FakeClient(lambda _event: iter([_game("first"), _game("second")])),
            tmp_path,
            "Alice",
            run_id=str(uuid.uuid4()),
            chunk_target_size=1,
            checkpoint_batch_size=1,
        )

        assert result.staging.stream_complete
        assert result.importing.completed_run
        assert [chunk.status for chunk in result.importing.chunks] == [
            "completed",
            "completed",
        ]
        assert [claim.job_id for claim in staging_claims] == [
            chunk.job.id for chunk in result.staging.chunks
        ]
        assert [claim.job_id for claim in worker_claims] == [
            chunk.job.id for chunk in result.staging.chunks
        ]
        assert all(
            old_claim is not new_claim
            and old_claim.owner_token != new_claim.owner_token
            for old_claim, new_claim in zip(staging_claims, worker_claims)
        )
        assert all(claim._released for claim in worker_claims)
        assert all(claim._released for claim in result.staging.claims)
    finally:
        database.close()


def test_stage_and_import_zero_record_run_completes_without_chunks(
    tmp_path: Path,
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    try:
        result = stage_and_import_lichess_run(
            repository,
            _FakeClient(lambda _event: iter(())),
            tmp_path,
            "Alice",
            run_id=str(uuid.uuid4()),
        )

        assert result.staging.termination_reason == "stream_exhausted"
        assert result.staging.stream_complete is True
        assert result.staging.chunks == ()
        assert result.importing.chunks == ()
        assert result.importing.completed_run is True
        assert result.importing.run.total_games == 0
    finally:
        database.close()


def test_stage_and_import_user_cap_completes_exact_multiple_without_total(
    tmp_path: Path,
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    run_id = str(uuid.uuid4())
    try:
        result = stage_and_import_lichess_run(
            repository,
            _FakeClient(lambda _event: iter([_game("first"), _game("second")])),
            tmp_path,
            "Alice",
            run_id=run_id,
            max_games=2,
            chunk_target_size=1,
            checkpoint_batch_size=1,
        )

        assert result.staging.termination_reason == "user_maximum_reached"
        assert result.staging.stream_complete is False
        assert result.staging.observed_source_records == 2
        assert result.staging.run.total_games is None
        assert [chunk.sequence for chunk in result.staging.chunks] == [1, 2]
        assert [chunk.sequence for chunk in result.importing.chunks] == [1, 2]
        assert [chunk.status for chunk in result.importing.chunks] == [
            "completed",
            "completed",
        ]
        assert result.importing.completed_run is True
        assert result.importing.run.job.status == "completed"
        persisted = repository.get_lichess_run(run_id)
        assert persisted is not None
        assert persisted.stream_termination == "user_maximum_reached"
        assert persisted.stream_complete is False
        assert persisted.total_games is None
        assert persisted.job.total_games == 0
    finally:
        database.close()


def test_stage_and_import_accounts_all_outcomes_across_final_partial_chunk(
    tmp_path: Path,
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    accepted = _game("accepted")
    records = [
        accepted,
        LichessGameRecord("duplicate", 2, accepted.pgn),
        LichessGameRecord(
            "filtered",
            3,
            accepted.pgn.replace('[Variant "Atomic"]', '[Variant "Standard"]'),
        ),
        LichessGameRecord(
            "invalid",
            4,
            accepted.pgn.replace("1. e4 *", "1. e5 *"),
        ),
    ]
    try:
        result = stage_and_import_lichess_run(
            repository,
            _FakeClient(lambda _event: iter(records)),
            tmp_path,
            "Alice",
            run_id=str(uuid.uuid4()),
            chunk_target_size=3,
            checkpoint_batch_size=1,
        )

        assert result.staging.termination_reason == "stream_exhausted"
        assert result.staging.stream_complete is True
        assert result.staging.run.total_games == 4
        assert [chunk.progress["staged"] for chunk in result.staging.chunks] == [
            3,
            1,
        ]
        assert result.importing.completed_run is True
        assert [chunk.status for chunk in result.importing.chunks] == [
            "completed",
            "completed",
        ]
        first, final_partial = result.importing.chunks
        assert first.job.processed_games == 3
        assert first.job.imported_games == 1
        assert first.job.skipped_games == 2
        assert first.progress["db_committed"] == 1
        assert first.progress["duplicate_skipped"] == 1
        assert first.progress["valid_filtered"] == 1
        assert final_partial.job.processed_games == 1
        assert final_partial.progress["invalid_rejected"] == 1
        imported = database.connection.execute(
            "SELECT source_game_id, pgn FROM imported_games"
        ).fetchone()
        assert imported["source_game_id"] == accepted.game_id
        assert imported["pgn"] == accepted.pgn
    finally:
        database.close()


def test_stage_and_import_replays_committed_record_after_lost_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    records = [
        LichessGameRecord(
            "recover-one",
            1,
            '[Event "Recovery one"]\n[White "Alice"]\n[Black "Bob"]\n'
            '[Result "*"]\n[Variant "Atomic"]\n\n1. e4 *\n',
        ),
        LichessGameRecord(
            "recover-two",
            2,
            '[Event "Recovery two"]\n[White "Carol"]\n[Black "Dave"]\n'
            '[Result "*"]\n[Variant "Atomic"]\n\n1. d4 *\n',
        ),
    ]
    client = _FakeClient(lambda _event: iter(records))
    run_id = str(uuid.uuid4())
    real_store = worker.store_prepared_pgn
    failed_once = False

    def commit_then_lose_ack(*args, **kwargs):
        nonlocal failed_once
        result = real_store(*args, **kwargs)
        if kwargs["record_sequence"] == 1 and not failed_once:
            failed_once = True
            raise RuntimeError("simulated lost acknowledgement")
        return result

    try:
        monkeypatch.setattr(worker, "store_prepared_pgn", commit_then_lose_ack)
        with pytest.raises(RuntimeError, match="lost acknowledgement"):
            stage_and_import_lichess_run(
                repository,
                client,
                tmp_path,
                "Alice",
                run_id=run_id,
                chunk_target_size=2,
                checkpoint_batch_size=1,
            )

        interrupted = repository.list_lichess_chunks(run_id)[0]
        assert interrupted.status == "paused"
        assert interrupted.cursor == 1
        assert interrupted.job.processed_games == 1

        monkeypatch.setattr(worker, "store_prepared_pgn", real_store)
        resumed = stage_and_import_lichess_run(
            repository,
            client,
            tmp_path,
            "Alice",
            run_id=run_id,
            chunk_target_size=2,
            checkpoint_batch_size=1,
        )

        assert resumed.staging.stream_complete is True
        assert resumed.importing.completed_run is True
        assert resumed.importing.chunks[0].cursor == 2
        assert resumed.importing.chunks[0].job.processed_games == 2
        imported = database.connection.execute(
            "SELECT source_game_id, pgn FROM imported_games ORDER BY source_game_id"
        ).fetchall()
        assert [(row["source_game_id"], row["pgn"]) for row in imported] == [
            (record.game_id, record.pgn) for record in records
        ]
    finally:
        database.close()


def test_stage_and_import_recovers_completed_chunk_before_run_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    run_id = str(uuid.uuid4())
    client = _FakeClient(lambda _event: iter([_game("completed-before-run")]))
    finish_run = repository.finish_lichess_run
    fail_once = True

    def fail_before_run_completion(target_run_id: str):
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise RuntimeError("simulated interruption before run completion")
        return finish_run(target_run_id)

    try:
        monkeypatch.setattr(
            repository, "finish_lichess_run", fail_before_run_completion
        )
        with pytest.raises(RuntimeError, match="before run completion"):
            stage_and_import_lichess_run(
                repository,
                client,
                tmp_path,
                "Alice",
                run_id=run_id,
                chunk_target_size=1,
                checkpoint_batch_size=1,
            )

        completed_chunk = repository.list_lichess_chunks(run_id)[0]
        assert completed_chunk.status == "completed"
        interrupted_run = repository.get_lichess_run(run_id)
        assert interrupted_run is not None
        assert interrupted_run.job.status != "completed"

        monkeypatch.setattr(repository, "finish_lichess_run", finish_run)
        resumed = stage_and_import_lichess_run(
            repository,
            client,
            tmp_path,
            "Alice",
            run_id=run_id,
            chunk_target_size=1,
            checkpoint_batch_size=1,
        )

        assert resumed.staging.stream_complete is True
        assert resumed.importing.completed_run is True
        assert [chunk.status for chunk in resumed.importing.chunks] == ["completed"]
    finally:
        database.close()


def test_import_interruption_releases_claim_as_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    staged = stage_lichess_run(
        repository,
        _FakeClient(lambda _event: iter([_game()])),
        tmp_path,
        "Alice",
        run_id=str(uuid.uuid4()),
        chunk_target_size=1,
        checkpoint_batch_size=1,
    )

    def interrupted(_layout):
        raise KeyboardInterrupt
        yield

    monkeypatch.setattr(worker, "iter_staging_records", interrupted)
    try:
        for claim in staged.claims:
            claim._release_lock()
        with pytest.raises(KeyboardInterrupt):
            worker.import_lichess_run(
                repository,
                tmp_path,
                staged.run.run_id,
            )
        chunk = repository.list_lichess_chunks(staged.run.run_id)[0]
        assert chunk.status == "interrupted"
        assert all(claim._released for claim in staged.claims)
    finally:
        database.close()


def test_execution_cancellation_leaves_run_resumable(tmp_path: Path) -> None:
    database = Database(":memory:")
    database.migrate()
    repository = ImportRepository(database)
    started = threading.Event()
    run_id = str(uuid.uuid4())

    def stream(cancel_event: threading.Event | None) -> Iterator[LichessGameRecord]:
        started.set()
        while cancel_event is None or not cancel_event.is_set():
            time.sleep(0.005)
            yield _game()

    client = _FakeClient(stream)
    execution = LichessImporterExecution(
        database,
        lambda cancel_event: stage_and_import_lichess_run(
            repository,
            client,
            tmp_path,
            "Alice",
            run_id=run_id,
            chunk_target_size=1,
            cancel_event=cancel_event,
        ),
    ).start()
    try:
        assert started.wait(2)
        shutdown = execution.shutdown(timeout=5)
        assert shutdown.stopped is True
        result = execution.result()
        assert result.staging.termination_reason == "cancelled"
        assert result.importing.cancelled
        assert not result.importing.completed_run
        assert result.importing.run.job.status != "completed"
        assert all(claim._released for claim in result.staging.claims)
        with lichess_importer_lock(database).hold(0):
            pass
    finally:
        database.close()
