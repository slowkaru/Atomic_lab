"""Phase 10K.1 / ALPHA-10K-01: shared-connection reader lifecycle.

These tests pin the explicit reader-lease lifecycle that closes the reader/close
race on the *shared* SQLite handle (a use-after-free on Windows: an access
violation, exit -1073741819):

* a shared read holds a lease for the whole time it may touch the handle;
* a controlled close / reopen / restore refuses *new* readers and waits (bounded)
  for the active ones to drain before it physically closes or replaces the file;
* the drain never holds ``Database._lock`` while waiting, so a finishing reader
  that itself needs ``_lock`` can still make progress (no deadlock);
* on a drain timeout the retryable :class:`SharedReadersBusy` is raised and the
  handle is left *intact* - nothing is closed, replaced or invalidated;
* independent worker handles (``read_connection`` / ``write_connection``) are
  registered as database users too, so a controlled close waits for them.

All databases are disposable ``tmp_path`` files; migration stays disabled and the
schema version is unchanged.
"""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from atomic_lab.storage import backup as backup_store
from atomic_lab.storage import database as database_module
from atomic_lab.storage.database import (
    Database,
    SharedConnectionUnusable,
    SharedReadersBusy,
)
from atomic_lab.storage.database import SHARED_READER_DRAIN_TIMEOUT


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _migrated(tmp_path, name: str) -> Database:
    database = Database(str(tmp_path / name))
    database.migrate()
    with database.transaction() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS txn_t(id INTEGER PRIMARY KEY, value TEXT)"
        )
    return database


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# --------------------------------------------------------------------------- #
# 1. shared_read() yields the shared handle under a lease
# --------------------------------------------------------------------------- #

def test_shared_read_yields_the_shared_handle(tmp_path) -> None:
    database = _migrated(tmp_path, "shared-read.db")
    with database.shared_read() as connection:
        assert connection is database._connection
        assert connection.execute("SELECT 1").fetchone()[0] == 1
        # The lease is held for the whole block.
        assert database._active_readers == 1
    assert database._active_readers == 0
    database.close()


def test_shared_read_refused_while_broken_and_releases_slot(tmp_path) -> None:
    database = _migrated(tmp_path, "shared-broken.db")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        with database.shared_read():
            pass  # pragma: no cover - never reached
    # Fail-closed without leaking a reader slot.
    assert database._active_readers == 0
    database.close()


# --------------------------------------------------------------------------- #
# 2. Independent worker handles are registered as database users
# --------------------------------------------------------------------------- #

def test_read_connection_registers_a_reader_slot(tmp_path) -> None:
    database = _migrated(tmp_path, "independent-read.db")
    with database.read_connection() as connection:
        assert database._active_readers == 1
        connection.execute("SELECT 1").fetchone()
    assert database._active_readers == 0
    database.close()


def test_write_connection_registers_a_reader_slot(tmp_path) -> None:
    database = _migrated(tmp_path, "independent-write.db")
    with database.write_connection() as connection:
        assert database._active_readers == 1
    assert database._active_readers == 0
    database.close()


# --------------------------------------------------------------------------- #
# 3. A controlled close waits for active readers
# --------------------------------------------------------------------------- #

def test_close_waits_for_active_shared_reader(tmp_path) -> None:
    database = _migrated(tmp_path, "close-waits.db")
    reader_in = threading.Event()
    allow_exit = threading.Event()
    close_done = threading.Event()
    errors: list[BaseException] = []

    def reader() -> None:
        with database.shared_read() as connection:
            reader_in.set()
            allow_exit.wait(5.0)
            connection.execute("SELECT 1").fetchone()

    def closer() -> None:
        try:
            database.close()
        except BaseException as exc:  # pragma: no cover - would be a defect
            errors.append(exc)
        finally:
            close_done.set()

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    assert reader_in.wait(5.0)

    close_thread = threading.Thread(target=closer)
    close_thread.start()
    # The reader still holds its lease, so the physical close must not complete.
    assert not close_done.wait(0.3)

    allow_exit.set()
    reader_thread.join(5.0)
    assert close_done.wait(5.0)
    close_thread.join(5.0)
    assert errors == []


def test_close_waits_for_independent_worker_handle(tmp_path) -> None:
    database = _migrated(tmp_path, "close-independent.db")
    worker_in = threading.Event()
    allow_exit = threading.Event()
    close_done = threading.Event()

    def worker() -> None:
        with database.read_connection() as connection:
            worker_in.set()
            allow_exit.wait(5.0)
            connection.execute("SELECT 1").fetchone()

    def closer() -> None:
        database.close()
        close_done.set()

    worker_thread = threading.Thread(target=worker)
    worker_thread.start()
    assert worker_in.wait(5.0)

    close_thread = threading.Thread(target=closer)
    close_thread.start()
    assert not close_done.wait(0.3)

    allow_exit.set()
    worker_thread.join(5.0)
    assert close_done.wait(5.0)
    close_thread.join(5.0)


# --------------------------------------------------------------------------- #
# 4. Drain timeout is retryable and leaves the handle intact (ALPHA-10K-01/02)
# --------------------------------------------------------------------------- #

def test_close_raises_shared_readers_busy_on_drain_timeout(tmp_path, monkeypatch) -> None:
    database = _migrated(tmp_path, "close-timeout.db")
    monkeypatch.setattr(database_module, "SHARED_READER_DRAIN_TIMEOUT", 0.2)
    entered = threading.Event()
    hold = threading.Event()

    def reader() -> None:
        with database.shared_read():
            entered.set()
            hold.wait(5.0)

    thread = threading.Thread(target=reader)
    thread.start()
    assert entered.wait(5.0)

    with pytest.raises(SharedReadersBusy):
        database.close()

    # Nothing was closed, replaced or invalidated: the database is recoverable.
    assert database._connection.execute("SELECT 1").fetchone()[0] == 1
    assert database.shared_connection_broken is False
    # The draining gate was released, so a later close can still succeed.
    assert database._readers_draining is False

    hold.set()
    thread.join(5.0)
    database.close()


def test_reopen_raises_shared_readers_busy_on_drain_timeout(tmp_path, monkeypatch) -> None:
    database = _migrated(tmp_path, "reopen-timeout.db")
    monkeypatch.setattr(database_module, "SHARED_READER_DRAIN_TIMEOUT", 0.2)
    entered = threading.Event()
    hold = threading.Event()

    def reader() -> None:
        with database.shared_read():
            entered.set()
            hold.wait(5.0)

    thread = threading.Thread(target=reader)
    thread.start()
    assert entered.wait(5.0)

    with pytest.raises(SharedReadersBusy):
        database._reopen_shared_connection()

    # The reopen was refused without touching the healthy handle.
    assert database.shared_connection_broken is False
    assert database._readers_draining is False
    assert database.connection.execute("SELECT 1").fetchone()[0] == 1

    hold.set()
    thread.join(5.0)
    database.close()


def test_new_readers_are_refused_while_draining(tmp_path, monkeypatch) -> None:
    database = _migrated(tmp_path, "drain-gate.db")
    monkeypatch.setattr(database_module, "SHARED_READER_DRAIN_TIMEOUT", 1.0)
    entered = threading.Event()
    hold = threading.Event()
    drained = threading.Event()

    def reader() -> None:
        with database.shared_read():
            entered.set()
            hold.wait(5.0)

    def closer() -> None:
        try:
            database.close()
        finally:
            drained.set()

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    assert entered.wait(5.0)

    close_thread = threading.Thread(target=closer)
    close_thread.start()
    # Wait until the drain has set the gate, then prove a new reader is refused.
    assert _wait_until(lambda: database._readers_draining)
    with pytest.raises(SharedReadersBusy):
        with database.shared_read():
            pass  # pragma: no cover - never reached

    hold.set()
    reader_thread.join(5.0)
    assert drained.wait(5.0)
    close_thread.join(5.0)


# --------------------------------------------------------------------------- #
# 5. The drain never holds Database._lock (lock-order guarantee)
# --------------------------------------------------------------------------- #

def test_drain_does_not_hold_lock_while_waiting_for_readers(tmp_path) -> None:
    """A finishing reader that needs ``_lock`` must not deadlock the drain.

    The drain holds only the maintenance lease + cross-process mutex and waits on
    ``_readers_lock``; ``Database._lock`` is taken *after* the drain. If the drain
    held ``_lock`` while waiting, this reader (which takes ``_lock`` before
    releasing its lease) would block forever.
    """
    database = _migrated(tmp_path, "lock-order.db")
    reader_in = threading.Event()
    proceed = threading.Event()
    close_done = threading.Event()

    def reader() -> None:
        with database.shared_read():
            reader_in.set()
            proceed.wait(5.0)
            # A finishing reader may legitimately need ``_lock``.
            with database._lock:
                pass

    def closer() -> None:
        database.close()
        close_done.set()

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    assert reader_in.wait(5.0)

    close_thread = threading.Thread(target=closer)
    close_thread.start()
    # Let the drain begin, then release the reader into its ``_lock`` section.
    assert _wait_until(lambda: database._readers_draining)
    proceed.set()

    assert close_done.wait(5.0), "close deadlocked while draining readers"
    reader_thread.join(5.0)
    close_thread.join(5.0)


def test_drain_exception_cleanup_resets_gate(tmp_path, monkeypatch) -> None:
    """An exception during Condition.wait() in _drain_shared_readers() must
    reset the draining gate and propagate the original exception.

    After the failed drain, new readers must be able to enter and the shared
    connection must remain usable.
    """
    database = _migrated(tmp_path, "drain-exception.db")
    try:
        entered = threading.Event()
        hold = threading.Event()

        def reader() -> None:
            with database.shared_read():
                entered.set()
                hold.wait(5.0)

        thread = threading.Thread(target=reader)
        thread.start()
        assert entered.wait(5.0)

        # Inject an exception into Condition.wait() during the drain.
        class InjectedError(RuntimeError):
            pass

        original_wait = database._readers_ready.wait

        def raising_wait(*args, **kwargs):
            raise InjectedError("injected wait failure")

        monkeypatch.setattr(database._readers_ready, "wait", raising_wait)

        # The original exception must propagate.
        with pytest.raises(InjectedError, match="injected wait failure"):
            database._drain_shared_readers(SHARED_READER_DRAIN_TIMEOUT)

        # The draining gate must be reset.
        assert database._readers_draining is False

        # Readers must be notified and able to enter again.
        hold.set()
        thread.join(5.0)

        # The shared connection remains usable.
        assert database.connection.execute("SELECT 1").fetchone()[0] == 1

        # A new reader can register after the failed drain.
        with database.shared_read() as connection:
            assert connection.execute("SELECT 1").fetchone()[0] == 1

        database.close()
    finally:
        try:
            database.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 6. Restore integrates with reader quiescence
# --------------------------------------------------------------------------- #

def test_restore_waits_for_active_shared_reader(tmp_path) -> None:
    database = _migrated(tmp_path, "restore-drain.db")
    snapshot = tmp_path / "snapshot.db"
    backup_store.create_verified_backup(database.connection, snapshot)

    reader_in = threading.Event()
    allow_exit = threading.Event()
    restore_done = threading.Event()
    errors: list[BaseException] = []

    def reader() -> None:
        with database.shared_read():
            reader_in.set()
            allow_exit.wait(5.0)

    def restorer() -> None:
        try:
            database.restore_from_backup(snapshot)
        except BaseException as exc:  # pragma: no cover - would be a defect
            errors.append(exc)
        finally:
            restore_done.set()

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    assert reader_in.wait(5.0)

    restore_thread = threading.Thread(target=restorer)
    restore_thread.start()
    # The reader holds its lease, so the file replacement must not complete.
    assert not restore_done.wait(0.3)

    allow_exit.set()
    reader_thread.join(5.0)
    assert restore_done.wait(5.0)
    restore_thread.join(5.0)
    assert errors == []
    assert database.connection.execute("SELECT 1").fetchone()[0] == 1
    database.close()


# --------------------------------------------------------------------------- #
# 7. Concurrent GUI/worker reads during a controlled reopen are safe
# --------------------------------------------------------------------------- #

def test_concurrent_reads_during_reopen_are_safe(tmp_path) -> None:
    """Reads racing a controlled reopen either complete or get SharedReadersBusy.

    The reopen drains readers before it closes/replaces the handle and only
    releases the gate once the new handle is published, so a shared read can
    never observe a closed handle (which would crash on Windows).
    """
    database = _migrated(tmp_path, "concurrent-reopen.db")
    stop = threading.Event()
    errors: list[BaseException] = []
    reads = [0]

    def reader() -> None:
        while not stop.is_set():
            try:
                with database.shared_read() as connection:
                    connection.execute("SELECT 1").fetchone()
                    reads[0] += 1
            except SharedReadersBusy:
                # A drain is in progress; retry until it finishes.
                pass
            except SharedConnectionUnusable:  # pragma: no cover - marker never set
                errors.append(AssertionError("unexpected unusable handle"))
                return
            except BaseException as exc:  # pragma: no cover - would be a defect
                errors.append(exc)
                return
            time.sleep(0.001)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()
    try:
        # A GUI-thread read alongside the workers.
        with database.shared_read() as connection:
            connection.execute("SELECT 1").fetchone()
        time.sleep(0.05)
        database._reopen_shared_connection()
    finally:
        stop.set()
        for thread in threads:
            thread.join(5.0)

    assert errors == []
    assert reads[0] > 0
    assert all(not thread.is_alive() for thread in threads)
    assert database.connection.execute("SELECT 1").fetchone()[0] == 1
    database.close()


def test_memory_database_read_connection_uses_shared_handle_under_lock() -> None:
    """A ``:memory:`` database cannot open an independent handle; it is shared."""
    database = Database(":memory:")
    with database.read_connection() as connection:
        assert connection is database._connection
    with database.write_connection() as connection:
        assert connection is database._connection
    database.close()


# --------------------------------------------------------------------------- #
# 3. :memory: shared_read() preserves _lock protection
# --------------------------------------------------------------------------- #

def test_memory_shared_read_holds_lock_during_lease() -> None:
    """A :memory: shared_read() holds ``Database._lock`` for the whole lease.

    This prevents a shared read from interleaving with an active transaction
    on the same connection. A transaction on one thread holds ``_lock``; a
    concurrent ``shared_read()`` on another thread must block until the
    transaction releases ``_lock``.
    """
    database = Database(":memory:")
    database.migrate()
    try:
        # Synchronisation between the two threads.
        txn_ready = threading.Event()   # transaction thread has acquired _lock
        read_started = threading.Event()  # reader thread has entered shared_read()
        proceed = threading.Event()        # transaction thread may commit
        read_completed = threading.Event() # reader thread has finished

        read_result = {}

        def transaction_thread() -> None:
            with database.transaction() as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS t(id INTEGER PRIMARY KEY, value TEXT)"
                )
                connection.execute("INSERT INTO t(id, value) VALUES (1, 'txn')")
                txn_ready.set()  # _lock is held; reader should now block
                proceed.wait()   # wait for the reader to attempt entry
                connection.execute("UPDATE t SET value = 'committed' WHERE id = 1")
            read_completed.set()  # transaction fully exited

        def reader_thread() -> None:
            with database.shared_read() as connection:
                read_started.set()  # we are inside shared_read() (holds _lock)
                proceed.wait()      # wait for the transaction to update
                row = connection.execute(
                    "SELECT value FROM t WHERE id = 1"
                ).fetchone()
                read_result["value"] = row[0] if row else None

        t1 = threading.Thread(target=transaction_thread)
        t2 = threading.Thread(target=reader_thread)
        t1.start()
        t2.start()

        # The transaction should acquire _lock first; the reader must block.
        assert txn_ready.wait(timeout=5.0), "transaction did not acquire _lock"
        # Give the reader a chance to try entering shared_read(); it should
        # block on _lock because the transaction holds it.
        assert not read_started.wait(timeout=1.0), (
            "shared_read() did not block on _lock during active transaction"
        )

        # Let the transaction commit, then the reader.
        proceed.set()
        assert read_completed.wait(timeout=5.0), "transaction did not complete"
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert not t1.is_alive() and not t2.is_alive(), "threads did not finish"

        # The reader must not see uncommitted data; after the transaction
        # committed, it should see the committed value.
        assert read_result.get("value") == "committed", (
            f"expected 'committed', got {read_result.get('value')!r}"
        )

    finally:
        database.close()


def test_memory_close_waits_for_active_shared_reader() -> None:
    """A controlled close on :memory: waits for an active shared_read() lease."""
    database = Database(":memory:")
    database.migrate()
    try:
        read_started = threading.Event()
        close_started = threading.Event()
        close_returned = threading.Event()
        reader_release = threading.Event()
        close_blocked = threading.Event()
        close_error = []

        def reader_thread() -> None:
            with database.shared_read() as connection:
                read_started.set()
                reader_release.wait()  # wait for close to start draining
                connection.execute("SELECT 1").fetchone()

        def close_thread() -> None:
            try:
                close_started.set()  # signal that close is about to begin
                database.close()
            except Exception as exc:  # noqa: BLE001
                close_error.append(exc)
            finally:
                close_returned.set()

        t1 = threading.Thread(target=reader_thread)
        t2 = threading.Thread(target=close_thread)
        t1.start()
        t2.start()

        # Wait until the reader is inside shared_read() (holds _lock + reader lease).
        assert read_started.wait(timeout=5.0), "reader did not enter shared_read()"

        # Wait until close() has begun (it will block on the drain).
        assert close_started.wait(timeout=5.0), "close() did not start"
        # Give close a moment to enter the drain and see the active reader.
        threading.Event().wait(0.2)
        assert not close_returned.wait(timeout=1.0), (
            "close() returned while a shared_read() was still active"
        )
        close_blocked.set()

        # Release the reader; close should then complete.
        reader_release.set()
        assert close_returned.wait(timeout=5.0), "close() did not return after reader finished"
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert not t1.is_alive() and not t2.is_alive(), "threads did not finish"
        assert not close_error, f"close() raised unexpectedly: {close_error[0]!r}"

    finally:
        # Ensure the database is closed even if the test failed.
        try:
            database.close()
        except Exception:
            pass
