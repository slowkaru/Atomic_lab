"""Phase 10J.3B: complete broken shared-connection enforcement.

These tests pin the behaviours introduced to close the four Phase 10J.2 findings
against the *guarded* shared connection:

* J2-01 - a direct shared read must not bypass the broken marker; the guarded
  ``Database.connection`` property is fail-closed.
* J2-02 - reopening the shared connection must run under the complete lifecycle
  lock order and can never bypass the controlled publication seam.
* J2-03 - only ``_worker_transaction`` distinguishes an independent worker handle
  from the shared handle; ``read_connection`` / ``write_connection`` stay
  fail-closed while the shared connection is broken.
* J2-04 - an invalidated shared handle is *marked* (every guarded access is
  refused deterministically with ``SharedConnectionUnusable``); its physical
  close is deferred to a provably safe lifecycle point, where a stale raw
  reference then fails with ``sqlite3.ProgrammingError`` (worker-owned handles
  are closed immediately, so their stale references fail the same way).

They also cover the extra safeguards: the explicit ``sqlite3.threadsafety == 3``
runtime compatibility check (not a Python ``assert``), a read-only
``Database.connection`` with no public setter, controlled publication under
``Database._lock``, concurrent invalidation against a direct shared read, the
locked reopen used by the restore path, and lock/admission cleanup.

All databases are disposable ``tmp_path`` files; migration stays disabled and the
schema version is unchanged.
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from atomic_lab.storage import database as database_module
from atomic_lab.storage.database import (
    Database,
    SharedConnectionUnusable,
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _migrated(tmp_path, name: str) -> Database:
    database = Database(str(tmp_path / name))
    database.migrate()
    with database.transaction() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS txn_t (id INTEGER PRIMARY KEY, value TEXT)"
        )
    return database


def _count(database: Database, table: str = "txn_t") -> int:
    return int(
        database._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    )


# --------------------------------------------------------------------------- #
# 1. Explicit serialized-SQLite runtime compatibility check (not an assert)
# --------------------------------------------------------------------------- #

def test_runtime_sqlite_is_serialized_mode() -> None:
    """The packaged runtime must report SQLite serialized mode."""
    assert sqlite3.threadsafety == 3
    # The explicit check agrees and does not raise on this interpreter.
    database_module._require_serialized_sqlite()


def test_require_serialized_sqlite_raises_when_not_serialized(monkeypatch) -> None:
    monkeypatch.setattr(database_module.sqlite3, "threadsafety", 0)
    with pytest.raises(RuntimeError):
        database_module._require_serialized_sqlite()


def test_database_init_enforces_serialized_sqlite(monkeypatch) -> None:
    """A non-serialized runtime is refused before any handle is opened."""
    monkeypatch.setattr(database_module.sqlite3, "threadsafety", 1)
    with pytest.raises(RuntimeError):
        Database(":memory:")


def test_threadsafety_check_is_a_real_runtime_check(monkeypatch) -> None:
    """Every non-serialized value is refused by an explicit ``raise``."""
    for unsafe in (0, 1, 2):
        monkeypatch.setattr(database_module.sqlite3, "threadsafety", unsafe)
        with pytest.raises(RuntimeError):
            database_module._require_serialized_sqlite()
        monkeypatch.undo()
    assert sqlite3.threadsafety == 3


# --------------------------------------------------------------------------- #
# 2. Database.connection is read-only (no unrestricted public setter)
# --------------------------------------------------------------------------- #

def test_connection_property_is_read_only(tmp_path) -> None:
    prop = Database.connection
    assert isinstance(prop, property)
    assert prop.fset is None

    database = _migrated(tmp_path, "readonly.db")
    assert database.connection is database._connection
    with pytest.raises(AttributeError):
        database.connection = sqlite3.connect(":memory:")  # type: ignore[misc]
    database.close()


# --------------------------------------------------------------------------- #
# 3. J2-01: a direct shared read cannot bypass the broken marker
# --------------------------------------------------------------------------- #

def test_direct_shared_read_refused_while_broken(tmp_path) -> None:
    database = _migrated(tmp_path, "direct-read.db")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        database.connection
    # Internal recovery code still reaches the raw handle.
    assert database._connection is not None
    database.close()


def test_memory_direct_shared_read_refused_while_broken() -> None:
    database = Database(":memory:")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        database.connection
    database.close()


# --------------------------------------------------------------------------- #
# 4. Controlled publication under Database._lock
# --------------------------------------------------------------------------- #

def test_controlled_publication_assigns_under_lock(tmp_path) -> None:
    database = _migrated(tmp_path, "publish.db")
    database._shared_connection_broken = True
    replacement = sqlite3.connect(str(database.path))
    # Re-entrant lock: publishing from inside a ``_lock`` hold must not deadlock,
    # confirming the seam is guarded by the same lock.
    with database._lock:
        database._publish_shared_connection(replacement)
    assert database.connection is replacement
    assert database.shared_connection_broken is False
    database.close()


# --------------------------------------------------------------------------- #
# 5. J2-02: reopen runs under the complete lifecycle lock order
# --------------------------------------------------------------------------- #

def test_reopen_defers_behind_an_active_writer(tmp_path) -> None:
    """A reopen must wait for the maintenance lease (which drains writers)."""
    database = _migrated(tmp_path, "reopen-order.db")
    holder_ready = threading.Event()
    release = threading.Event()
    reopened = threading.Event()

    def holder() -> None:
        with database.write_admission():
            holder_ready.set()
            release.wait(5.0)

    def reopener() -> None:
        database._reopen_shared_connection()
        reopened.set()

    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    assert holder_ready.wait(5.0)

    reopen_thread = threading.Thread(target=reopener)
    reopen_thread.start()
    # The writer still holds admission, so the lease cannot be taken yet and the
    # reopen must not have completed.
    assert not reopened.wait(0.3)

    release.set()
    reopen_thread.join(5.0)
    holder_thread.join(5.0)
    assert reopened.is_set()
    assert database.shared_connection_broken is False
    database.close()


def test_reopen_refused_while_holding_a_write_admission(tmp_path) -> None:
    """The public reopen cannot be driven from inside an active write."""
    from atomic_lab.storage.write_coordinator import WriteCoordinationError

    database = _migrated(tmp_path, "reopen-admission.db")
    with database.write_admission():
        with pytest.raises(WriteCoordinationError):
            database._reopen_shared_connection()
    # Nothing leaked: the gates are re-acquirable and the handle is healthy.
    assert database.shared_connection_broken is False
    with database.transaction() as connection:
        connection.execute("INSERT INTO txn_t(value) VALUES('ok')")
    assert _count(database) == 1
    database.close()


def test_restore_path_uses_the_locked_reopen(tmp_path, monkeypatch) -> None:
    """``restore_from_backup`` reuses the locked variant, not the public gate."""
    from atomic_lab.storage import backup as backup_store
    from atomic_lab.storage.database import Database as DatabaseClass

    database = _migrated(tmp_path, "restore-locked.db")
    snapshot = tmp_path / "snap.db"
    backup_store.create_verified_backup(database.connection, snapshot)

    calls: list[str] = []
    real_locked = DatabaseClass._reopen_shared_connection_locked.__get__(database)

    def spy_locked(self=None):
        calls.append("locked")
        return real_locked()

    def fail_public(self=None):
        raise AssertionError("restore_from_backup must not call the public reopen")

    monkeypatch.setattr(database, "_reopen_shared_connection_locked", spy_locked)
    monkeypatch.setattr(database, "_reopen_shared_connection", fail_public)

    database.restore_from_backup(snapshot)
    assert calls == ["locked"]
    assert database.connection.execute("SELECT 1").fetchone()[0] == 1
    database.close()


# --------------------------------------------------------------------------- #
# 6. J2-04: invalidation marks the shared handle; close is deferred and safe
# --------------------------------------------------------------------------- #

def test_invalidation_marks_shared_handle_and_defers_close(tmp_path) -> None:
    database = _migrated(tmp_path, "invalidate-shared.db")
    retained = database._connection
    database._invalidate_connection(retained)

    assert database.shared_connection_broken is True
    # Mark-only: the shared handle is *not* closed here. Closing it while another
    # thread may be mid-read is a use-after-free (Windows access violation), so
    # the physical close is deferred to a lifecycle owner where no shared read can
    # be in flight (the controlled reopen / ``close``).
    assert retained.execute("SELECT 1").fetchone()[0] == 1
    # Every guarded access is refused while the handle is marked.
    with pytest.raises(SharedConnectionUnusable):
        database.connection

    # At the deferred, provably safe close point a stale raw reference then fails
    # deterministically.
    database.close()
    with pytest.raises(sqlite3.ProgrammingError):
        retained.execute("SELECT 1")


def test_invalidation_of_worker_handle_does_not_mark_shared(tmp_path) -> None:
    database = _migrated(tmp_path, "invalidate-worker.db")
    worker = sqlite3.connect(str(database.path))
    database._invalidate_connection(worker)

    assert database.shared_connection_broken is False
    with pytest.raises(sqlite3.ProgrammingError):
        worker.execute("SELECT 1")
    # The shared handle is untouched and still usable.
    assert database.connection.execute("SELECT 1").fetchone()[0] == 1
    database.close()


def test_concurrent_invalidation_with_a_direct_shared_read(tmp_path) -> None:
    """Invalidating while another thread reads the shared handle must be safe.

    Invalidation only *marks* the shared handle; it never closes it while reads
    may be in flight. A concurrent direct read therefore either completes
    normally or is refused with ``SharedConnectionUnusable`` -- it can never crash
    the interpreter as an out-of-band ``close()`` would (a Windows access
    violation, exit -1073741819). Serialized mode (``threadsafety == 3``)
    serialises individual C-level calls but does *not* make ``close()`` atomic
    against an in-flight ``execute`` on the same handle, which is exactly why the
    close is deferred.
    """
    database = _migrated(tmp_path, "concurrent.db")
    started = threading.Event()
    stop = threading.Event()
    observed: list[str] = []

    def reader() -> None:
        started.set()
        while not stop.is_set():
            try:
                database.connection.execute("SELECT 1").fetchone()
            except SharedConnectionUnusable:
                observed.append("unusable")
            except sqlite3.ProgrammingError:  # pragma: no cover - close is deferred
                observed.append("closed")
            except BaseException as exc:  # pragma: no cover - would be a defect
                observed.append(f"unexpected:{exc!r}")

    thread = threading.Thread(target=reader)
    thread.start()
    assert started.wait(5.0)
    database._invalidate_connection(database._connection)
    stop.set()
    thread.join(5.0)

    assert not thread.is_alive()
    # No unexpected failure (and, since the close is deferred, never "closed").
    assert all(entry == "unusable" for entry in observed), observed
    # The shared handle was marked, not closed: it is still physically open.
    assert database.shared_connection_broken is True
    assert database._connection.execute("SELECT 1").fetchone()[0] == 1
    # Subsequent guarded accesses are refused (fail-closed).
    with pytest.raises(SharedConnectionUnusable):
        database.connection
    database.close()


# --------------------------------------------------------------------------- #
# 7. J2-03 / worker policy: independent handles vs the shared handle
# --------------------------------------------------------------------------- #

def test_read_and_write_connection_fail_closed_while_broken(tmp_path) -> None:
    database = _migrated(tmp_path, "fail-closed.db")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        with database.read_connection():
            pass  # pragma: no cover - never reached
    with pytest.raises(SharedConnectionUnusable):
        with database.write_connection():
            pass  # pragma: no cover - never reached
    database.close()


def test_worker_transaction_refuses_broken_shared_handle(tmp_path) -> None:
    database = _migrated(tmp_path, "worker-shared-broken.db")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        with database._worker_transaction(database._connection):
            pass  # pragma: no cover - never reached
    database.close()


def test_worker_transaction_allows_independent_handle_while_shared_broken(
    tmp_path,
) -> None:
    """Only ``_worker_transaction`` distinguishes an independent worker handle."""
    database = _migrated(tmp_path, "worker-independent.db")
    database._shared_connection_broken = True
    worker = sqlite3.connect(str(database.path))
    worker.row_factory = sqlite3.Row
    with database._worker_transaction(worker):
        worker.execute("INSERT INTO txn_t(value) VALUES('worker')")

    checker = sqlite3.connect(str(database.path))
    try:
        assert checker.execute("SELECT COUNT(*) FROM txn_t").fetchone()[0] == 1
    finally:
        checker.close()
        worker.close()
    # The shared marker is unchanged: a worker handle never touches it.
    assert database.shared_connection_broken is True
    database.close()


# --------------------------------------------------------------------------- #
# 8. Lock / admission cleanup after a failing reopen
# --------------------------------------------------------------------------- #

def test_failed_reopen_keeps_marker_and_leaves_no_locked_gates(
    tmp_path, monkeypatch
) -> None:
    database = _migrated(tmp_path, "reopen-fail-locks.db")
    database._shared_connection_broken = True
    coordinator = database.write_coordinator

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("injected connect failure")

    monkeypatch.setattr(database_module.sqlite3, "connect", boom)
    with pytest.raises(sqlite3.OperationalError):
        database._reopen_shared_connection()
    monkeypatch.undo()

    # The marker is preserved and every lifecycle gate was released.
    assert database.shared_connection_broken is True
    assert coordinator.active_writers() == 0
    assert coordinator.maintenance_active() is False
    with database.write_admission():
        pass
    with database.cross_process_lock(timeout=1.0):
        pass
    database.close()
