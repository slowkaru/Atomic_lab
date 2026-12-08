"""Phase 10B.1: transaction atomicity and COMMIT-failure recovery.

These tests exercise the corrected nested-transaction and COMMIT-recovery
behaviour of :class:`~atomic_lab.storage.database.Database` against real
file-backed SQLite databases (disposable ``tmp_path`` files):

* ALPHA-01 - a nested :meth:`Database.transaction` must never commit the
  connection, so the outer context keeps full control of the atomic unit.
* ALPHA-02 - a failed COMMIT in ``_worker_transaction`` / ``_explicit_transaction``
  (and the application path) must leave the connection clean or explicitly
  unusable, and must never leak write admission or the cross-process mutex.

COMMIT failures are injected by wrapping the real handle in a delegating proxy;
SQLite's C ``Connection`` type rejects attribute assignment, so wrapping is the
only way to make COMMIT fail without touching unrelated code. These are
simulated failures - a real disk-full / I/O-error condition is not reproduced.
"""

from __future__ import annotations

import sqlite3

import pytest

from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository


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


def _values(database: Database) -> list[str]:
    rows = database._connection.execute("SELECT value FROM txn_t").fetchall()
    return sorted(row[0] for row in rows)


def _count(database: Database, table: str = "txn_t") -> int:
    return int(
        database._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    )


class _CommitFailingConnection:
    """Delegate to a real connection but fail every ``commit()``.

    SQLite's C ``Connection`` type rejects attribute assignment, so a failing
    COMMIT is injected by wrapping the real handle rather than monkeypatching it.
    Simulates an ``SQLITE_FULL`` / ``SQLITE_IOERR`` / ``SQLITE_INTERRUPT`` COMMIT
    failure; it does not reproduce a real disk-full or I/O-error condition.
    """

    def __init__(self, real, commit_exc):
        self._real = real
        self._commit_exc = commit_exc
        self.commit_attempts = 0

    def commit(self):
        self.commit_attempts += 1
        raise self._commit_exc

    def __getattr__(self, name):
        return getattr(self._real, name)


class _CommitAndRollbackFailingConnection(_CommitFailingConnection):
    """A COMMIT-failing handle whose recovery ``rollback()`` also fails."""

    def __init__(self, real, commit_exc, rollback_exc):
        super().__init__(real, commit_exc)
        self._rollback_exc = rollback_exc
        self.rollback_attempts = 0

    def rollback(self):
        self.rollback_attempts += 1
        raise self._rollback_exc


class _ExecuteCommitFailingConnection:
    """Delegate to a real connection but fail an explicit ``execute('COMMIT')``.

    ``_worker_transaction`` issues COMMIT with ``connection.execute("COMMIT")``,
    so the worker-path failure is injected at ``execute``.
    """

    def __init__(self, real, commit_exc, *, fail_rollback=False, rollback_exc=None):
        self._real = real
        self._commit_exc = commit_exc
        self._fail_rollback = fail_rollback
        self._rollback_exc = rollback_exc
        self.closed = False
        self.commit_attempts = 0

    def execute(self, sql, *params):
        if sql.strip().upper().startswith("COMMIT"):
            self.commit_attempts += 1
            raise self._commit_exc
        return self._real.execute(sql, *params)

    def rollback(self):
        if self._fail_rollback:
            raise self._rollback_exc
        return self._real.rollback()

    def close(self):
        self.closed = True
        self._real.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


def _assert_commit_failure_rolls_back(tmp_path, name: str, commit_exc) -> None:
    """A shared-handle COMMIT failure rolls back and preserves the original error."""
    database = _migrated(tmp_path, name)
    coordinator = database.write_coordinator
    real = database.connection
    proxy = _CommitFailingConnection(real, commit_exc)
    database._connection = proxy
    try:
        with pytest.raises(type(commit_exc)) as caught:
            with database.transaction() as connection:
                connection.execute("INSERT INTO txn_t(value) VALUES('uncommitted')")
        assert caught.value is commit_exc
        assert proxy.commit_attempts == 1
        # The still-active transaction was rolled back: no open transaction and
        # no persisted row.
        assert real.in_transaction is False
        assert database.shared_connection_broken is False
    finally:
        database._connection = real
    assert _count(database) == 0
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 1. Outer transaction with nested DML followed by an outer exception
# --------------------------------------------------------------------------- #

def test_outer_exception_rolls_back_nested_work(tmp_path) -> None:
    """ALPHA-01: the inner context must never commit the outer transaction."""
    database = _migrated(tmp_path, "alpha01.db")
    coordinator = database.write_coordinator

    with pytest.raises(RuntimeError):
        with database.transaction() as outer:
            outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
            with database.transaction() as inner:
                assert inner is outer
                inner.execute("INSERT INTO txn_t(value) VALUES('inner')")
            # The inner context exited normally; the outer raises afterwards.
            raise RuntimeError("outer failure after a nested commit")

    # Both writes are undone - the nested RELEASE did not commit them.
    assert _values(database) == []
    assert database.connection.in_transaction is False
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 2. Inner failure caught by the outer transaction
# --------------------------------------------------------------------------- #

def test_inner_failure_caught_leaves_outer_work(tmp_path) -> None:
    database = _migrated(tmp_path, "inner-caught.db")

    with database.transaction() as outer:
        outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
        with pytest.raises(RuntimeError):
            with database.transaction() as inner:
                inner.execute("INSERT INTO txn_t(value) VALUES('inner')")
                raise RuntimeError("inner failure")
        # The outer transaction is still usable and its own work is intact.
        outer.execute("INSERT INTO txn_t(value) VALUES('after')")

    assert _values(database) == ["after", "outer"]
    assert database.connection.in_transaction is False
    database.close()


# --------------------------------------------------------------------------- #
# 3. Inner failure propagating to the outer transaction
# --------------------------------------------------------------------------- #

def test_inner_failure_propagating_rolls_back_all(tmp_path) -> None:
    database = _migrated(tmp_path, "inner-prop.db")

    with pytest.raises(RuntimeError):
        with database.transaction() as outer:
            outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
            with database.transaction() as inner:
                inner.execute("INSERT INTO txn_t(value) VALUES('inner')")
                raise RuntimeError("inner failure")

    assert _values(database) == []
    assert database.connection.in_transaction is False
    database.close()


# --------------------------------------------------------------------------- #
# 4. Nested repository calls
# --------------------------------------------------------------------------- #

def test_nested_repository_calls_are_one_atomic_unit(tmp_path) -> None:
    database = _migrated(tmp_path, "nested-repo.db")
    repository = GameRepository(database)

    with database.transaction():
        repository.create("White A", "Black A", "1-0", "", "1. e4", source="manual")
        repository.create("White B", "Black B", "0-1", "", "1. d4", source="manual")
    assert repository.count() == 2

    with pytest.raises(RuntimeError):
        with database.transaction():
            # Each repository call opens its own (nested) transaction context.
            repository.create("White C", "Black C", "1/2-1/2", "", "1. c4", source="manual")
            raise RuntimeError("outer failure after a nested repository write")

    # The nested repository insert was rolled back with the outer transaction.
    assert repository.count() == 2
    assert database.connection.in_transaction is False
    database.close()


# --------------------------------------------------------------------------- #
# 5. Connection transaction state after every failure
# --------------------------------------------------------------------------- #

def test_connection_state_after_nested_failures(tmp_path) -> None:
    database = _migrated(tmp_path, "state.db")

    # A caught inner failure leaves the outer transaction active (it still owns
    # the boundary) and usable.
    with database.transaction() as outer:
        outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
        with pytest.raises(RuntimeError):
            with database.transaction():
                raise RuntimeError("caught inner")
        assert database.connection.in_transaction is True
    assert database.connection.in_transaction is False

    # A propagating inner failure returns the connection to a clean state.
    with pytest.raises(RuntimeError):
        with database.transaction():
            with database.transaction():
                raise RuntimeError("propagated inner")
    assert database.connection.in_transaction is False
    assert getattr(database._txn_state, "depth", 0) == 0
    database.close()


# --------------------------------------------------------------------------- #
# 6 & 7. COMMIT failure caused by a simulated SQLITE_FULL / I/O error
# --------------------------------------------------------------------------- #

def test_commit_failure_sqlite_full_rolls_back(tmp_path) -> None:
    _assert_commit_failure_rolls_back(
        tmp_path, "commit-full.db", sqlite3.OperationalError("database or disk is full")
    )


def test_commit_failure_io_error_rolls_back(tmp_path) -> None:
    _assert_commit_failure_rolls_back(
        tmp_path, "commit-ioerr.db", sqlite3.OperationalError("disk I/O error")
    )


# --------------------------------------------------------------------------- #
# 8. COMMIT interruption
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "commit_exc",
    [sqlite3.OperationalError("interrupted"), KeyboardInterrupt()],
    ids=["sqlite-interrupt", "keyboard-interrupt"],
)
def test_commit_interruption_rolls_back(tmp_path, commit_exc) -> None:
    database = _migrated(tmp_path, "commit-interrupt.db")
    real = database.connection
    proxy = _CommitFailingConnection(real, commit_exc)
    database._connection = proxy
    try:
        with pytest.raises(type(commit_exc)) as caught:
            with database.transaction() as connection:
                connection.execute("INSERT INTO txn_t(value) VALUES('uncommitted')")
        assert caught.value is commit_exc
        assert real.in_transaction is False
    finally:
        database._connection = real
    assert _count(database) == 0
    database.close()


# --------------------------------------------------------------------------- #
# 9. Rollback failure handling
# --------------------------------------------------------------------------- #

def test_commit_failure_with_failing_rollback_marks_shared_connection(tmp_path) -> None:
    """A COMMIT failure whose rollback also fails must mark the shared handle."""
    database = _migrated(tmp_path, "commit-rollback-fail.db")
    coordinator = database.write_coordinator
    real = database.connection
    commit_exc = sqlite3.OperationalError("disk I/O error")
    rollback_exc = sqlite3.OperationalError("disk I/O error")
    proxy = _CommitAndRollbackFailingConnection(real, commit_exc, rollback_exc)
    database._connection = proxy
    try:
        with pytest.raises(sqlite3.OperationalError) as caught:
            with database.transaction() as connection:
                connection.execute("INSERT INTO txn_t(value) VALUES('uncommitted')")
        # The original COMMIT error is preserved, and the secondary rollback
        # failure is recorded on it rather than silently swallowed.
        assert caught.value is commit_exc
        assert proxy.rollback_attempts == 1
        assert database.shared_connection_broken is True
        notes = getattr(commit_exc, "__notes__", [])
        assert any("rollback" in note for note in notes)
    finally:
        # Restore a known handle so the test can clean up; the uncommitted row
        # on the real handle is discarded when it is closed.
        database._connection = real
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 10. Worker connection cleanup
# --------------------------------------------------------------------------- #

def test_worker_commit_failure_rolls_back_and_releases(tmp_path) -> None:
    database = _migrated(tmp_path, "worker-commit.db")
    coordinator = database.write_coordinator
    commit_exc = sqlite3.OperationalError("database or disk is full")

    with database.write_connection() as real:
        proxy = _ExecuteCommitFailingConnection(real, commit_exc)
        with pytest.raises(sqlite3.OperationalError) as caught:
            with database._worker_transaction(proxy):
                proxy.execute("INSERT INTO txn_t(value) VALUES('worker')")
        assert caught.value is commit_exc
        assert proxy.commit_attempts == 1
        # Rollback succeeded, so the reclaimed handle is left clean.
        assert real.in_transaction is False

    # ``write_connection`` always closes its worker-owned handle.
    assert _count(database) == 0
    assert coordinator.active_writers() == 0
    database.close()


def test_worker_unrecoverable_commit_failure_closes_connection(tmp_path) -> None:
    """When a worker COMMIT and its rollback both fail, the handle is closed."""
    database = _migrated(tmp_path, "worker-unrecoverable.db")
    coordinator = database.write_coordinator
    commit_exc = sqlite3.OperationalError("disk I/O error")
    rollback_exc = sqlite3.OperationalError("disk I/O error")

    with database.write_connection() as real:
        proxy = _ExecuteCommitFailingConnection(
            real, commit_exc, fail_rollback=True, rollback_exc=rollback_exc
        )
        with pytest.raises(sqlite3.OperationalError) as caught:
            with database._worker_transaction(proxy):
                proxy.execute("INSERT INTO txn_t(value) VALUES('worker')")
        assert caught.value is commit_exc
        # The worker-owned handle could not be rolled back, so it is closed
        # rather than reused in an unknown state.
        assert proxy.closed is True

    assert coordinator.active_writers() == 0
    assert _count(database) == 0
    database.close()


# --------------------------------------------------------------------------- #
# 11. Admission and mutex release after failure
# --------------------------------------------------------------------------- #

def test_admission_and_mutex_released_after_transaction_failure(tmp_path) -> None:
    database = _migrated(tmp_path, "release.db")
    coordinator = database.write_coordinator

    with pytest.raises(RuntimeError):
        with database.transaction() as connection:
            connection.execute("INSERT INTO txn_t(value) VALUES('x')")
            raise RuntimeError("boom")

    assert coordinator.active_writers() == 0
    assert coordinator.maintenance_active() is False

    # Both gates can be re-acquired: nothing leaked on failure.
    with database.write_admission():
        pass
    with database.cross_process_lock(timeout=1.0):
        pass

    # And a later write still succeeds normally.
    with database.transaction() as connection:
        connection.execute("INSERT INTO txn_t(value) VALUES('after')")
    assert _values(database) == ["after"]
    database.close()


# --------------------------------------------------------------------------- #
# 12. Regression: normal, non-nested transactions
# --------------------------------------------------------------------------- #

def test_plain_transaction_commits(tmp_path) -> None:
    database = _migrated(tmp_path, "plain.db")

    with database.transaction() as connection:
        connection.execute("INSERT INTO txn_t(value) VALUES('one')")

    assert _count(database) == 1
    assert database.connection.in_transaction is False
    assert getattr(database._txn_state, "depth", 0) == 0
    database.close()


def test_plain_transaction_rolls_back_on_error(tmp_path) -> None:
    database = _migrated(tmp_path, "plain-rollback.db")

    with pytest.raises(RuntimeError):
        with database.transaction() as connection:
            connection.execute("INSERT INTO txn_t(value) VALUES('one')")
            raise RuntimeError("boom")

    assert _count(database) == 0
    assert database.connection.in_transaction is False
    assert getattr(database._txn_state, "depth", 0) == 0
    database.close()
