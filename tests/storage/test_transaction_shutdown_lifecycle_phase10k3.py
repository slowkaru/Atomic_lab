"""Phase 10K.3: transaction/close race and independent-connection close failures.

Deterministic coverage for the two database lifecycle corrections:

* A transaction can pass its initial shared-connection usability check, be
  parked before it acquires write admission, and then resume after
  :meth:`Database.close` has physically closed the shared connection.
* An independent connection (``read_connection`` / ``write_connection``) whose
  physical ``close()`` raises currently skips reader unregistration, leaving the
  lease active while the handle becomes unreachable.

The tests use :class:`threading.Event` barriers and controlled connection
wrappers -- never arbitrary sleeps for synchronisation.
"""

from __future__ import annotations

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


def _migrated(tmp_path, name: str = "phase10k3.db") -> Database:
    database = Database(str(tmp_path / name))
    database.migrate()
    return database


class _ClosableConnection:
    """A connection wrapper whose physical ``close`` can be observed/blocked.

    ``close_started`` is set when ``close`` begins; ``close_error`` makes the
    physical close fail (so the handle stays open and unreachable unless a
    cleanup registry retains it).
    """

    def __init__(
        self,
        connection,
        *,
        close_started: threading.Event | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self._connection = connection
        self.close_started = close_started
        self.close_error = close_error
        self.closed = False
        self.close_attempts = 0

    def close(self) -> None:
        self.close_attempts += 1
        if self.close_started is not None:
            self.close_started.set()
        if self.close_error is not None:
            raise self.close_error
        self.closed = True
        self._connection.close()

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _registered_handles(database: Database) -> list:
    return [record.connection for record in database._unresolved_connections]


# ---------------------------------------------------------------------------
# Part A: the transaction / close race
# ---------------------------------------------------------------------------

def _race_close_during_pause(
    tmp_path, monkeypatch, enter_transaction, *, label: str
) -> dict:
    """Park the transaction after its initial check, close, then resume it.

    Reproduces the exact window the independent review described: the
    transaction passes the shared-connection usability check, then pauses before
    it acquires write admission; ``Database.close`` runs to completion; the
    transaction resumes.
    """
    database = _migrated(tmp_path, name=f"race_{label}.db")
    checked = threading.Event()
    release = threading.Event()
    real_assert = Database._assert_shared_connection_usable

    def gated_assert(instance) -> None:
        # The usability check succeeds *first* (the connection is still open),
        # then the transaction parks before it acquires write admission. This is
        # exactly the reviewed window: pass the check -> pause -> close -> resume.
        real_assert(instance)
        if instance is database and not checked.is_set():
            checked.set()
            if not release.wait(5.0):
                raise TimeoutError("test did not release the parked transaction")

    monkeypatch.setattr(Database, "_assert_shared_connection_usable", gated_assert)

    outcome: dict = {}
    errors: list[BaseException] = []

    def run() -> None:
        try:
            enter_transaction(database, outcome)
        except BaseException as exc:  # noqa: BLE001 - asserted on below
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert checked.wait(5.0), "transaction did not reach its initial check"
        # Close fully while the transaction is parked before admission.
        database.close(timeout=0.1)
        assert database._permanently_closed is True
    finally:
        release.set()
        thread.join(5.0)
        assert not thread.is_alive(), "transaction thread did not finish"
        monkeypatch.undo()

    outcome["errors"] = errors
    return outcome


def test_transaction_refused_after_concurrent_close(tmp_path, monkeypatch) -> None:
    def enter(database, outcome):
        with database.transaction():
            outcome["yielded"] = True
            outcome["connection"] = database._connection

    outcome = _race_close_during_pause(tmp_path, monkeypatch, enter, label="txn")

    assert "yielded" not in outcome, "transaction entered with a closed connection"
    assert len(outcome["errors"]) == 1
    assert isinstance(outcome["errors"][0], SharedConnectionUnusable)


def test_explicit_transaction_refused_after_concurrent_close(tmp_path, monkeypatch) -> None:
    def enter(database, outcome):
        with database._explicit_transaction():
            outcome["yielded"] = True
            outcome["connection"] = database._connection

    outcome = _race_close_during_pause(tmp_path, monkeypatch, enter, label="explicit")

    assert "yielded" not in outcome, "explicit transaction entered with a closed connection"
    assert len(outcome["errors"]) == 1
    assert isinstance(outcome["errors"][0], SharedConnectionUnusable)


def test_close_waits_for_admitted_transaction_before_physical_close(tmp_path) -> None:
    """An already-admitted transaction must finish before the physical close."""
    database = _migrated(tmp_path, name="drain_transaction.db")
    entered = threading.Event()
    release = threading.Event()
    close_started = threading.Event()
    database._connection = _ClosableConnection(
        database._connection, close_started=close_started
    )
    order: list[str] = []
    errors: list[BaseException] = []

    def run_transaction() -> None:
        try:
            with database.transaction():
                entered.set()
                if not release.wait(5.0):
                    raise TimeoutError("test did not release the transaction")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        order.append("transaction")

    def run_close() -> None:
        try:
            database.close(timeout=1.0)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        order.append("close")

    transaction_thread = threading.Thread(target=run_transaction)
    transaction_thread.start()
    assert entered.wait(5.0), "transaction did not start"

    close_thread = threading.Thread(target=run_close)
    close_thread.start()
    # The physical close cannot begin while the transaction is still active.
    assert not close_started.wait(0.5), "physical close raced an active transaction"
    assert close_thread.is_alive(), "close should still be waiting on the transaction"

    release.set()
    transaction_thread.join(5.0)
    close_thread.join(5.0)
    assert not transaction_thread.is_alive() and not close_thread.is_alive()
    assert errors == []
    assert close_started.is_set(), "physical close never ran"
    assert order == ["transaction", "close"]


# ---------------------------------------------------------------------------
# Part B: independent-connection close failures
# ---------------------------------------------------------------------------

def _controlled_connect(monkeypatch, opened: list, message: str) -> None:
    real_connect = database_module.sqlite3.connect

    def controlled_connect(*args, **kwargs):
        wrapper = _ClosableConnection(
            real_connect(*args, **kwargs),
            close_error=OSError(message),
        )
        opened.append(wrapper)
        return wrapper

    monkeypatch.setattr(database_module.sqlite3, "connect", controlled_connect)


def test_read_connection_close_failure_retains_and_tracks_handle(
    tmp_path, monkeypatch
) -> None:
    database = _migrated(tmp_path, name="read_close.db")
    opened: list[_ClosableConnection] = []
    _controlled_connect(monkeypatch, opened, "read close failure")
    try:
        with pytest.raises(OSError, match="read close failure"):
            with database.read_connection():
                pass

        assert len(opened) == 1
        assert opened[0].closed is False, "the handle may still be open"
        # The lease is retained (never faked down) and the failed handle is tracked.
        assert database._active_readers == 1
        assert opened[0] in _registered_handles(database)

        # A safe retry/cleanup path resolves it and restores the reader count.
        opened[0].close_error = None
        assert database.cleanup_unresolved_connections() == 0
        assert database._active_readers == 0
    finally:
        opened[0].close_error = None
        monkeypatch.undo()
        database.close(timeout=0.1)


def test_write_connection_close_failure_retains_and_tracks_handle(
    tmp_path, monkeypatch
) -> None:
    database = _migrated(tmp_path, name="write_close.db")
    opened: list[_ClosableConnection] = []
    _controlled_connect(monkeypatch, opened, "write close failure")
    try:
        with pytest.raises(OSError, match="write close failure"):
            with database.write_connection():
                pass

        assert len(opened) == 1
        assert opened[0].closed is False
        assert database._active_readers == 1
        assert opened[0] in _registered_handles(database)
    finally:
        opened[0].close_error = None
        monkeypatch.undo()
        assert database.cleanup_unresolved_connections() == 0
        assert database._active_readers == 0
        database.close(timeout=0.1)


def test_unresolved_connection_blocks_close_reopen_and_restore(
    tmp_path, monkeypatch
) -> None:
    database = _migrated(tmp_path, name="blocked.db")
    snapshot = tmp_path / "snapshot.db"
    # The fault-injection patch replaces ``sqlite3.connect`` for *every* opener,
    # including the backup utility's own internal destination handle, so the
    # valid snapshot is produced first. The patch then targets only the
    # database's independent read/write handles.
    backup_store.create_verified_backup(database.connection, snapshot)

    opened: list[_ClosableConnection] = []
    _controlled_connect(monkeypatch, opened, "stuck close")
    try:
        with pytest.raises(OSError, match="stuck close"):
            with database.write_connection():
                pass

        with pytest.raises(SharedReadersBusy):
            database.close(timeout=0.1)
        with pytest.raises(SharedReadersBusy):
            database._reopen_shared_connection()
        with pytest.raises(SharedReadersBusy):
            database.restore_from_backup(snapshot)

        # The failed handle is still tracked and the lease was not faked down.
        assert database._active_readers == 1
        assert opened[0] in _registered_handles(database)
        # The shared connection was never touched by the refused operations.
        assert database._permanently_closed is False
        assert database.connection.execute("SELECT 1").fetchone()[0] == 1

        opened[0].close_error = None
        assert database.cleanup_unresolved_connections() == 0
        assert database._active_readers == 0
    finally:
        monkeypatch.undo()
        database.close(timeout=0.1)


def test_repeated_close_failures_then_cleanup_restores_reader_count(
    tmp_path, monkeypatch
) -> None:
    database = _migrated(tmp_path, name="repeat.db")
    opened: list[_ClosableConnection] = []
    _controlled_connect(monkeypatch, opened, "repeated close failure")
    try:
        for _ in range(2):
            with pytest.raises(OSError, match="repeated close failure"):
                with database.read_connection():
                    pass

        assert database._active_readers == 2
        # Cleaning up while every handle still fails reports them still unresolved.
        assert database.cleanup_unresolved_connections() == 2
        assert database._active_readers == 2

        for wrapper in opened:
            wrapper.close_error = None
        assert database.cleanup_unresolved_connections() == 0
        assert database._active_readers == 0
    finally:
        monkeypatch.undo()
        database.close(timeout=0.1)
