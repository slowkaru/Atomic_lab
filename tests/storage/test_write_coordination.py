"""Phase 6: centralized in-process write coordination.

These tests exercise the :class:`~atomic_lab.storage.write_coordinator.WriteCoordinator`
and its integration into :class:`~atomic_lab.storage.database.Database` against
real file-backed SQLite databases (disposable ``tmp_path`` files), never mocked
locks. They cover the sixteen required categories from the Phase 6 brief:

1. concurrent normal application writes;
2. multiple writers and nested transaction ownership;
3. maintenance waits for active writers;
4. new writes are deferred while maintenance owns the exclusive lease;
5. maintenance cancellation releases the writer gate;
6. interactive write requests do not block the submitting (GUI) thread;
7. import pause and resume;
8. coverage worker coordination;
9. shadow-index worker coordination;
10. reset during coverage maintenance;
11. reset during index maintenance;
12. no stale worker writes after reset;
13. exception and rollback behaviour;
14. coordinator release after a worker failure;
15. bounded retry and queue exhaustion behaviour;
16. no lock-order deadlocks.
"""

from __future__ import annotations

import threading
import time

import pytest

from atomic_lab.domain.game import GameSession
from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportRepository
from atomic_lab.storage.write_coordinator import (
    BoundedWriteQueue,
    WriteCoordinationError,
    WriteQueueFull,
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _migrated(tmp_path, name: str) -> Database:
    database = Database(str(tmp_path / name))
    database.migrate()
    with database.transaction() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS coord_t (id INTEGER PRIMARY KEY, value TEXT)"
        )
    return database


def _store_indexed(database: Database, count: int) -> None:
    """Store ``count`` games that already carry Explorer rows (``explorer_indexed = 1``)."""
    job_id = ImportRepository(database).create_job("local_pgn", "corpus.pgn")
    for index in range(count):
        session = GameSession()
        session.play("e2e4")
        pgn = export_session(
            session,
            white=f"Player{index}",
            black="Opponent",
            result="1-0",
            extra_headers={"Date": f"2025.01.{index + 1:02d}", "Site": "test"},
        )
        stored, _ = store_pgn_text(
            pgn, ImportRepository(database), job_id=job_id, source_kind="local_pgn"
        )
        assert stored


def _pending_coverage_corpus(tmp_path, name: str, count: int) -> Database:
    """A v13 database with ``count`` already-indexed games that still owe coverage."""
    database = _migrated(tmp_path, name)
    _store_indexed(database, count)
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    database.connection.execute(
        "UPDATE migration_maintenance SET state = 'schema_ready' WHERE id = 1"
    )
    database.connection.commit()
    assert database.coverage_reconciliation_needed() is True
    return database


def _maintenance_row(database: Database):
    return database.connection.execute(
        "SELECT * FROM migration_maintenance WHERE id = 1"
    ).fetchone()


def _count(database: Database, table: str) -> int:
    return int(database.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _run_in_thread(function) -> threading.Thread:
    thread = threading.Thread(target=function, daemon=True)
    thread.start()
    return thread


# --------------------------------------------------------------------------- #
# 1. Concurrent normal application writes
# --------------------------------------------------------------------------- #

def test_concurrent_normal_writes_all_commit(tmp_path) -> None:
    database = _migrated(tmp_path, "concurrent.db")
    coordinator = database.write_coordinator
    errors: list[BaseException] = []

    def writer(worker_id: int) -> None:
        try:
            for index in range(10):
                with database.transaction() as connection:
                    connection.execute(
                        "INSERT INTO coord_t(value) VALUES(?)",
                        (f"{worker_id}-{index}",),
                    )
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            errors.append(exc)

    threads = [_run_in_thread(lambda n=n: writer(n)) for n in range(4)]
    for thread in threads:
        thread.join(10)

    assert errors == []
    assert _count(database, "coord_t") == 40
    assert coordinator.active_writers() == 0
    database.close()


def test_transaction_commit_is_durable_before_admission_release(tmp_path) -> None:
    database = _migrated(tmp_path, "durable.db")

    with database.transaction() as connection:
        connection.execute("INSERT INTO coord_t(value) VALUES('committed')")

    # A fresh handle sees the row: the write committed before the admission was
    # released, so it was never reported successful before it was durable.
    with database.read_connection() as reader:
        assert int(reader.execute("SELECT COUNT(*) FROM coord_t").fetchone()[0]) == 1
    database.close()


# --------------------------------------------------------------------------- #
# 2. Multiple writers and nested transaction ownership
# --------------------------------------------------------------------------- #

def test_nested_transactions_borrow_one_admission(tmp_path) -> None:
    database = _migrated(tmp_path, "nested.db")
    coordinator = database.write_coordinator

    with database.transaction() as outer:
        assert coordinator.active_writers() == 1
        with database.transaction() as inner:
            assert inner is outer
            # A nested request must not register as a second active writer.
            assert coordinator.active_writers() == 1
        assert coordinator.active_writers() == 1
    assert coordinator.active_writers() == 0
    database.close()


def test_two_writers_are_each_counted_once(tmp_path) -> None:
    database = _migrated(tmp_path, "two-writers.db")
    coordinator = database.write_coordinator
    first_entered = threading.Event()
    second_entered = threading.Event()
    release = threading.Event()

    def hold(signal: threading.Event) -> None:
        with database.write_admission():
            signal.set()
            release.wait(5)

    first = _run_in_thread(lambda: hold(first_entered))
    assert first_entered.wait(5)
    second = _run_in_thread(lambda: hold(second_entered))
    assert second_entered.wait(5)
    assert coordinator.active_writers() == 2
    release.set()
    first.join(5)
    second.join(5)
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 3. Maintenance waits for active writers
# --------------------------------------------------------------------------- #

def test_maintenance_lease_waits_for_active_writer(tmp_path) -> None:
    database = _migrated(tmp_path, "wait-writers.db")
    coordinator = database.write_coordinator
    writer_entered = threading.Event()
    release_writer = threading.Event()
    maintenance_acquired = threading.Event()

    def writer() -> None:
        with database.transaction():
            writer_entered.set()
            release_writer.wait(5)

    def maintenance() -> None:
        with coordinator.maintenance_lease():
            maintenance_acquired.set()

    writer_thread = _run_in_thread(writer)
    assert writer_entered.wait(5)
    maintenance_thread = _run_in_thread(maintenance)

    # The lease blocks new writers immediately but its body is blocked behind the
    # live application writer until that writer drains.
    assert maintenance_acquired.wait(0.3) is False
    assert writer_thread.is_alive() is True

    release_writer.set()
    writer_thread.join(5)
    assert maintenance_acquired.wait(5) is True
    maintenance_thread.join(5)
    assert coordinator.maintenance_active() is False
    database.close()


# --------------------------------------------------------------------------- #
# 4. New writes are deferred while maintenance owns the exclusive lease
# --------------------------------------------------------------------------- #

def test_new_writes_deferred_while_maintenance_owns_lease(tmp_path) -> None:
    database = _migrated(tmp_path, "deferred.db")
    coordinator = database.write_coordinator
    maintenance_entered = threading.Event()
    release_maintenance = threading.Event()
    writer_admitted = threading.Event()

    def maintenance() -> None:
        with coordinator.maintenance_lease():
            maintenance_entered.set()
            release_maintenance.wait(5)

    def writer() -> None:
        with database.write_admission():
            writer_admitted.set()

    maintenance_thread = _run_in_thread(maintenance)
    assert maintenance_entered.wait(5)
    assert coordinator.maintenance_active() is True

    writer_thread = _run_in_thread(writer)
    assert writer_admitted.wait(0.3) is False  # deferred, not admitted

    release_maintenance.set()
    maintenance_thread.join(5)
    assert writer_admitted.wait(5) is True  # admitted once the lease cleared
    writer_thread.join(5)
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 5. Maintenance cancellation releases the writer gate
# --------------------------------------------------------------------------- #

def test_maintenance_cancel_releases_writer_gate(tmp_path) -> None:
    database = _migrated(tmp_path, "cancel.db")
    coordinator = database.write_coordinator
    cancel = threading.Event()

    with coordinator.maintenance_lease(cancel_event=cancel) as event:
        assert coordinator.maintenance_active() is True
        assert event is cancel
        # From another thread a bounded admission is refused, not silently
        # queued, while the lease owns the gate.
        refused = threading.Event()

        def other_thread() -> None:
            if coordinator.admit(timeout=0.05) is False:
                refused.set()

        other = _run_in_thread(other_thread)
        other.join(5)
        assert refused.is_set() is True
        # Cancellation is signalled without blocking on the maintenance owner.
        assert coordinator.request_maintenance_cancel() is True
        assert cancel.is_set() is True

    assert coordinator.maintenance_active() is False
    assert coordinator.request_maintenance_cancel() is False  # nothing to cancel
    # The writer gate is free again.
    with database.write_admission():
        pass
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 6. Interactive write requests do not block the submitting (GUI) thread
# --------------------------------------------------------------------------- #

def test_interactive_write_queue_does_not_block_submitter(tmp_path) -> None:
    database = _migrated(tmp_path, "interactive.db")
    coordinator = database.write_coordinator
    queue = database.interactive_write_queue
    maintenance_entered = threading.Event()
    release_maintenance = threading.Event()
    ran: list[str] = []

    def maintenance() -> None:
        with coordinator.maintenance_lease():
            maintenance_entered.set()
            release_maintenance.wait(5)

    maintenance_thread = _run_in_thread(maintenance)
    assert maintenance_entered.wait(5)

    # Submitting while maintenance owns the gate returns immediately: the caller
    # (GUI thread) is never blocked, and the request is not dropped.
    submitted_at = time.monotonic()
    queue.submit(lambda: ran.append("job"))
    assert time.monotonic() - submitted_at < 0.5
    assert len(queue) == 1
    assert ran == []

    # A bounded drain attempt defers the job (re-queued), never discards it.
    assert queue.run_next(timeout=0.05) is None
    assert len(queue) == 1

    release_maintenance.set()
    maintenance_thread.join(5)
    assert queue.drain(timeout=1.0) == 1
    assert ran == ["job"]
    assert len(queue) == 0
    database.close()


# --------------------------------------------------------------------------- #
# 7. Import pause and resume
# --------------------------------------------------------------------------- #

def test_import_write_pauses_during_maintenance_and_resumes(tmp_path) -> None:
    database = _migrated(tmp_path, "import.db")
    coordinator = database.write_coordinator
    maintenance_entered = threading.Event()
    release_maintenance = threading.Event()
    result: dict[str, object] = {}

    def maintenance() -> None:
        with coordinator.maintenance_lease():
            maintenance_entered.set()
            release_maintenance.wait(5)

    def importer() -> None:
        # An import worker writes through the repository (a normal application
        # write); it must pause behind the maintenance lease and resume after.
        result["job"] = ImportRepository(database).create_job("local_pgn", "paused.pgn")

    maintenance_thread = _run_in_thread(maintenance)
    assert maintenance_entered.wait(5)
    importer_thread = _run_in_thread(importer)

    assert importer_thread.is_alive()
    assert "job" not in result  # paused behind the lease

    release_maintenance.set()
    maintenance_thread.join(5)
    importer_thread.join(10)
    assert isinstance(result.get("job"), int)  # resumed and committed
    assert _count(database, "import_jobs") == 1
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 8. Coverage worker coordination
# --------------------------------------------------------------------------- #

def test_coverage_worker_holds_maintenance_lease(tmp_path, monkeypatch) -> None:
    database = _pending_coverage_corpus(tmp_path, "coverage.db", 4)
    coordinator = database.write_coordinator
    in_batch = threading.Event()
    release_batch = threading.Event()
    real_batch = Database.reconcile_coverage_batch

    def slow_batch(self, *, limit=50, connection=None):
        in_batch.set()
        release_batch.wait(5)
        return real_batch(self, limit=limit, connection=connection)

    monkeypatch.setattr(Database, "reconcile_coverage_batch", slow_batch)
    result: dict[str, object] = {}

    def drive() -> None:
        with database.write_connection() as connection:
            result["done"] = database.drive_coverage_reconciliation(connection, limit=1)

    driver = _run_in_thread(drive)
    assert in_batch.wait(5)
    assert coordinator.maintenance_active() is True

    # A normal write is deferred while the coverage worker owns the lease.
    admitted = threading.Event()
    writer = _run_in_thread(lambda: _admit_into(database, admitted))
    assert admitted.wait(0.3) is False

    release_batch.set()
    driver.join(10)
    writer.join(5)
    assert result["done"] is True
    assert admitted.is_set() is True
    assert coordinator.maintenance_active() is False
    database.close()


def _admit_into(database: Database, signal: threading.Event) -> None:
    with database.write_admission():
        signal.set()


# --------------------------------------------------------------------------- #
# 9. Shadow-index worker coordination
# --------------------------------------------------------------------------- #

def test_shadow_index_worker_holds_maintenance_lease(tmp_path, monkeypatch) -> None:
    database = _migrated(tmp_path, "shadow.db")
    _store_indexed(database, 3)
    coordinator = database.write_coordinator
    entered = threading.Event()
    release = threading.Event()
    real_build = Database._build_shadow_explorer_index

    def gated_build(self, connection, **kwargs):
        entered.set()
        release.wait(5)
        return real_build(self, connection, **kwargs)

    monkeypatch.setattr(Database, "_build_shadow_explorer_index", gated_build)
    result: dict[str, object] = {}

    def build() -> None:
        with database.write_connection() as connection:
            result["progress"] = database.build_shadow_explorer_index(connection)

    builder = _run_in_thread(build)
    assert entered.wait(5)
    assert coordinator.maintenance_active() is True

    admitted = threading.Event()
    writer = _run_in_thread(lambda: _admit_into(database, admitted))
    assert admitted.wait(0.3) is False  # deferred behind the index maintenance

    release.set()
    builder.join(10)
    writer.join(5)
    assert result["progress"] is not None
    assert admitted.is_set() is True
    assert coordinator.maintenance_active() is False
    database.close()


# --------------------------------------------------------------------------- #
# 10. Reset during coverage maintenance
# --------------------------------------------------------------------------- #

def test_reset_during_coverage_maintenance_cancels_and_clears(tmp_path, monkeypatch) -> None:
    database = _pending_coverage_corpus(tmp_path, "reset-coverage.db", 12)
    coordinator = database.write_coordinator
    in_batch = threading.Event()
    release_batch = threading.Event()
    real_batch = Database.reconcile_coverage_batch

    def slow_batch(self, *, limit=50, connection=None):
        in_batch.set()
        release_batch.wait(5)
        return real_batch(self, limit=limit, connection=connection)

    monkeypatch.setattr(Database, "reconcile_coverage_batch", slow_batch)
    cancel = threading.Event()
    result: dict[str, object] = {}

    def drive() -> None:
        with database.write_connection() as connection:
            result["done"] = database.drive_coverage_reconciliation(
                connection, cancel_event=cancel, limit=1
            )

    driver = _run_in_thread(drive)
    assert in_batch.wait(5)

    reset_done = threading.Event()
    reset_thread = _run_in_thread(lambda: _reset(database, reset_done))
    # Give the reset a moment to request cancellation, then let the batch finish.
    time.sleep(0.2)
    release_batch.set()

    driver.join(10)
    reset_thread.join(10)
    assert reset_done.is_set()

    assert result["done"] is False  # the coverage pass observed the cancellation
    assert cancel.is_set() is True
    # The reset never raced maintenance: the data is fully cleared and the
    # durable migration metadata survived.
    assert _count(database, "imported_games") == 0
    assert _count(database, "explorer_positions") == 0
    assert _maintenance_row(database) is not None
    assert coordinator.maintenance_active() is False
    assert coordinator.reset_active() is False
    database.close()


def _reset(database: Database, done: threading.Event) -> None:
    database.clear_all_data()
    done.set()


# --------------------------------------------------------------------------- #
# 11. Reset during index maintenance
# --------------------------------------------------------------------------- #

def test_reset_during_index_maintenance_cancels_and_clears(tmp_path, monkeypatch) -> None:
    database = _migrated(tmp_path, "reset-index.db")
    _store_indexed(database, 3)
    coordinator = database.write_coordinator
    entered = threading.Event()
    release = threading.Event()
    real_build = Database._build_shadow_explorer_index

    def gated_build(self, connection, **kwargs):
        entered.set()
        release.wait(5)
        return real_build(self, connection, **kwargs)

    monkeypatch.setattr(Database, "_build_shadow_explorer_index", gated_build)
    cancel = threading.Event()
    result: dict[str, object] = {}

    def build() -> None:
        with database.write_connection() as connection:
            result["progress"] = database.build_shadow_explorer_index(
                connection, cancel_event=cancel
            )

    builder = _run_in_thread(build)
    assert entered.wait(5)
    assert coordinator.maintenance_active() is True

    reset_done = threading.Event()
    reset_thread = _run_in_thread(lambda: _reset(database, reset_done))
    time.sleep(0.2)
    release.set()

    builder.join(10)
    reset_thread.join(10)
    assert reset_done.is_set()

    progress = result["progress"]
    assert getattr(progress, "cancelled") is True
    assert cancel.is_set() is True
    assert _count(database, "imported_games") == 0
    assert _maintenance_row(database) is not None
    assert coordinator.maintenance_active() is False
    assert coordinator.reset_active() is False
    database.close()


# --------------------------------------------------------------------------- #
# 12. No stale worker writes after reset
# --------------------------------------------------------------------------- #

def test_no_stale_worker_writes_after_reset(tmp_path, monkeypatch) -> None:
    database = _pending_coverage_corpus(tmp_path, "stale.db", 12)
    coordinator = database.write_coordinator
    in_batch = threading.Event()
    release_batch = threading.Event()
    real_batch = Database.reconcile_coverage_batch

    def slow_batch(self, *, limit=50, connection=None):
        in_batch.set()
        release_batch.wait(5)
        return real_batch(self, limit=limit, connection=connection)

    monkeypatch.setattr(Database, "reconcile_coverage_batch", slow_batch)
    cancel = threading.Event()
    result: dict[str, object] = {}

    def drive() -> None:
        with database.write_connection() as connection:
            result["done"] = database.drive_coverage_reconciliation(
                connection, cancel_event=cancel, limit=1
            )

    driver = _run_in_thread(drive)
    assert in_batch.wait(5)

    reset_done = threading.Event()
    reset_thread = _run_in_thread(lambda: _reset(database, reset_done))
    time.sleep(0.2)
    release_batch.set()
    driver.join(10)
    reset_thread.join(10)

    # Hold here until the (now stale) coverage worker is fully finished: it must
    # not be able to repopulate the cleared tables after the reset.
    assert driver.is_alive() is False
    assert result["done"] is False
    assert _count(database, "imported_games") == 0
    assert _count(database, "explorer_positions") == 0
    assert coordinator.reset_epoch() >= 1

    # The gate is healthy again and a subsequent write succeeds normally.
    with database.transaction() as connection:
        connection.execute("INSERT INTO coord_t(value) VALUES('after-reset')")
    assert _count(database, "coord_t") == 1
    database.close()


# --------------------------------------------------------------------------- #
# 13. Exception and rollback behaviour
# --------------------------------------------------------------------------- #

def test_transaction_exception_rolls_back_and_releases_admission(tmp_path) -> None:
    database = _migrated(tmp_path, "rollback.db")
    coordinator = database.write_coordinator

    with pytest.raises(RuntimeError):
        with database.transaction() as connection:
            connection.execute("INSERT INTO coord_t(value) VALUES('rolled-back')")
            raise RuntimeError("boom")

    assert _count(database, "coord_t") == 0
    assert coordinator.active_writers() == 0
    database.close()


def test_worker_transaction_exception_rolls_back(tmp_path) -> None:
    database = _migrated(tmp_path, "worker-rollback.db")
    coordinator = database.write_coordinator

    with database.write_connection() as connection:
        with pytest.raises(RuntimeError):
            with database._worker_transaction(connection):
                connection.execute("INSERT INTO coord_t(value) VALUES('worker')")
                raise RuntimeError("boom")

    assert _count(database, "coord_t") == 0
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 14. Coordinator release after a worker failure
# --------------------------------------------------------------------------- #

def test_maintenance_lease_released_after_failure(tmp_path) -> None:
    database = _migrated(tmp_path, "maint-fail.db")
    coordinator = database.write_coordinator

    def failing() -> None:
        with coordinator.maintenance_lease():
            raise RuntimeError("maintenance crashed")

    with pytest.raises(RuntimeError):
        failing()

    assert coordinator.maintenance_active() is False
    assert coordinator.active_writers() == 0
    with database.write_admission():
        pass
    database.close()


def test_reset_barrier_released_after_failure(tmp_path) -> None:
    database = _migrated(tmp_path, "reset-fail.db")
    coordinator = database.write_coordinator

    def failing() -> None:
        with coordinator.reset_barrier():
            raise RuntimeError("reset crashed")

    with pytest.raises(RuntimeError):
        failing()

    assert coordinator.reset_active() is False
    assert coordinator.active_writers() == 0
    with database.write_admission():
        pass
    database.close()


def test_write_admission_released_after_exception(tmp_path) -> None:
    database = _migrated(tmp_path, "admission-fail.db")
    coordinator = database.write_coordinator

    with pytest.raises(RuntimeError):
        with database.write_admission():
            raise RuntimeError("boom")

    assert coordinator.active_writers() == 0
    database.close()


def test_release_without_admission_raises(tmp_path) -> None:
    database = _migrated(tmp_path, "release.db")
    coordinator = database.write_coordinator
    with pytest.raises(WriteCoordinationError):
        coordinator.release()
    database.close()


def test_double_maintenance_same_thread_is_reentrant(tmp_path) -> None:
    database = _migrated(tmp_path, "maint-nested.db")
    coordinator = database.write_coordinator

    with coordinator.maintenance_lease():
        with coordinator.maintenance_lease():
            assert coordinator.maintenance_active() is True
        assert coordinator.maintenance_active() is True
    assert coordinator.maintenance_active() is False
    database.close()


def test_maintenance_lease_rejects_start_while_holding_admission(tmp_path) -> None:
    database = _migrated(tmp_path, "maint-admission.db")
    coordinator = database.write_coordinator

    with database.write_admission():
        with pytest.raises(WriteCoordinationError):
            with coordinator.maintenance_lease():
                pass
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 15. Bounded retry and queue exhaustion behaviour
# --------------------------------------------------------------------------- #

def test_bounded_queue_exhaustion_and_retry(tmp_path) -> None:
    database = _migrated(tmp_path, "queue.db")
    coordinator = database.write_coordinator
    queue = BoundedWriteQueue(coordinator, capacity=2)

    assert queue.capacity == 2
    queue.submit(lambda: 1)
    queue.submit(lambda: 2)
    assert len(queue) == 2
    with pytest.raises(WriteQueueFull):
        queue.submit(lambda: 3)  # bounded: never grows without limit

    maintenance_entered = threading.Event()
    release_maintenance = threading.Event()

    def maintenance() -> None:
        with coordinator.maintenance_lease():
            maintenance_entered.set()
            release_maintenance.wait(5)

    maintenance_thread = _run_in_thread(maintenance)
    assert maintenance_entered.wait(5)

    # Bounded drain while the gate is owned: refused, but the jobs stay queued.
    assert queue.run_next(timeout=0.05) is None
    assert len(queue) == 2

    release_maintenance.set()
    maintenance_thread.join(5)
    assert queue.drain(timeout=1.0) == 2
    assert len(queue) == 0
    database.close()


def test_write_admission_timeout_raises_bounded_error(tmp_path) -> None:
    database = _migrated(tmp_path, "timeout.db")
    coordinator = database.write_coordinator
    maintenance_entered = threading.Event()
    release_maintenance = threading.Event()

    def maintenance() -> None:
        with coordinator.maintenance_lease():
            maintenance_entered.set()
            release_maintenance.wait(5)

    maintenance_thread = _run_in_thread(maintenance)
    assert maintenance_entered.wait(5)

    from atomic_lab.storage.write_coordinator import WriteCoordinationTimeout

    with pytest.raises(WriteCoordinationTimeout):
        with database.write_admission(timeout=0.05):
            pass  # never reached

    release_maintenance.set()
    maintenance_thread.join(5)
    database.close()


# --------------------------------------------------------------------------- #
# 16. No lock-order deadlocks
# --------------------------------------------------------------------------- #

def test_no_lock_order_deadlock_across_writers_maintenance_and_reset(tmp_path) -> None:
    database = _migrated(tmp_path, "deadlock.db")
    coordinator = database.write_coordinator
    stop = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        while not stop.is_set():
            try:
                with database.transaction() as connection:
                    connection.execute("INSERT INTO coord_t(value) VALUES('w')")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

    def maintenance() -> None:
        while not stop.is_set():
            try:
                with coordinator.maintenance_lease():
                    time.sleep(0.001)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

    def resetter() -> None:
        while not stop.is_set():
            try:
                database.clear_mistakes_data()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

    threads = [
        _run_in_thread(writer),
        _run_in_thread(maintenance),
        _run_in_thread(writer),
        _run_in_thread(resetter),
    ]
    time.sleep(0.6)
    stop.set()
    for thread in threads:
        thread.join(10)

    assert all(not thread.is_alive() for thread in threads), "deadlock detected"
    assert errors == []
    assert coordinator.active_writers() == 0
    assert coordinator.maintenance_active() is False
    assert coordinator.reset_active() is False
    database.close()
