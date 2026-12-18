"""Phase 10J.2: complete transaction-recovery hardening.

These tests cover the recovery defects that Phase 10B.1 left open (Copilot's
review of ALPHA-01 / ALPHA-02):

* 10B-A - a broken shared connection must be *refused*, never silently reused.
* 10B-B - a savepoint cleanup failure must never replace the body exception.
* 10B-C - a top-level rollback's resulting state must be verified.
* 10B-D - a worker body rollback failure must close/invalidate the handle.
* 10B-E - explicit and ordinary transactions must share one savepoint/rollback
  cleanup implementation.

Failures are injected by wrapping the real SQLite handle in a delegating proxy;
SQLite's C ``Connection`` type rejects attribute assignment, so wrapping is the
only way to fail a specific statement/method without touching unrelated code.
These are *simulated* driver failures (an ``sqlite3.OperationalError`` raised by
the proxy); a real SQLite disk-full / I/O-error condition is not reproduced.
"""

from __future__ import annotations

import sqlite3

import pytest

from atomic_lab.storage import database as database_module
from atomic_lab.storage.database import (
    Database,
    SharedConnectionUnusable,
    TransactionStateUnverified,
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


def _values(database: Database) -> list[str]:
    rows = database._connection.execute("SELECT value FROM txn_t").fetchall()
    return sorted(row[0] for row in rows)


def _count(database: Database, table: str = "txn_t") -> int:
    return int(
        database._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    )


def _notes(exc: BaseException) -> list[str]:
    return list(getattr(exc, "__notes__", []))


class _DelegatingConnection:
    """Delegate to a real connection, recording transaction statements.

    ``sqlite3.Connection`` rejects attribute assignment, so a failure is injected
    by wrapping the real handle. Every statement that is not deliberately failed
    is forwarded to the real handle; ``in_transaction`` and friends are proxied
    through ``__getattr__``.
    """

    def __init__(self, real) -> None:
        self._real = real
        self.closed = False
        self.savepoint_attempted = False
        self.rollback_to_attempted = False
        self.release_attempted = False
        self.rollback_attempts = 0

    def execute(self, sql, *params):
        upper = sql.strip().upper()
        if upper.startswith("SAVEPOINT"):
            self.savepoint_attempted = True
        elif upper.startswith("ROLLBACK TO"):
            self.rollback_to_attempted = True
        elif upper.startswith("RELEASE"):
            self.release_attempted = True
        return self._real.execute(sql, *params)

    def close(self):
        self.closed = True
        self._real.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


class _SavepointFaultConnection(_DelegatingConnection):
    """Fail selected savepoint statements (``SAVEPOINT`` / ``ROLLBACK TO`` / ``RELEASE``)."""

    def __init__(
        self, real, *, fail_savepoint=False, fail_rollback_to=False, fail_release=False
    ) -> None:
        super().__init__(real)
        self._fail_savepoint = fail_savepoint
        self._fail_rollback_to = fail_rollback_to
        self._fail_release = fail_release

    def execute(self, sql, *params):
        upper = sql.strip().upper()
        if self._fail_savepoint and upper.startswith("SAVEPOINT"):
            self.savepoint_attempted = True
            raise sqlite3.OperationalError("injected SAVEPOINT failure")
        if self._fail_rollback_to and upper.startswith("ROLLBACK TO"):
            self.rollback_to_attempted = True
            raise sqlite3.OperationalError("injected ROLLBACK TO failure")
        if self._fail_release and upper.startswith("RELEASE"):
            self.release_attempted = True
            raise sqlite3.OperationalError("injected RELEASE failure")
        return super().execute(sql, *params)


class _RollbackFaultConnection(_DelegatingConnection):
    """A handle whose ``rollback()`` always raises."""

    def __init__(self, real, rollback_exc) -> None:
        super().__init__(real)
        self._rollback_exc = rollback_exc

    def rollback(self):
        self.rollback_attempts += 1
        raise self._rollback_exc


class _NoOpRollbackConnection(_DelegatingConnection):
    """A handle whose ``rollback()`` returns as if it succeeded but does nothing.

    Reproduces the 10B-C case: ``rollback()`` returns normally yet the
    transaction is *still* active afterwards, so a return value alone is not
    proof the connection is clean.
    """

    def rollback(self):
        self.rollback_attempts += 1
        return None


# --------------------------------------------------------------------------- #
# 1. Broken shared connection rejects transaction entry (10B-A)
# --------------------------------------------------------------------------- #

def test_broken_shared_connection_rejects_transaction_entry(tmp_path) -> None:
    database = _migrated(tmp_path, "broken-entry.db")
    coordinator = database.write_coordinator
    database._shared_connection_broken = True

    with pytest.raises(SharedConnectionUnusable):
        with database.transaction():
            pass  # pragma: no cover - never reached

    # The refusal happens before admission is taken: nothing leaked.
    assert coordinator.active_writers() == 0
    database.close()


# --------------------------------------------------------------------------- #
# 2. Broken shared connection rejects the read/write APIs using it (10B-A)
# --------------------------------------------------------------------------- #

def test_broken_shared_connection_rejects_read_and_write_apis(tmp_path) -> None:
    database = _migrated(tmp_path, "broken-apis.db")
    database._shared_connection_broken = True

    with pytest.raises(SharedConnectionUnusable):
        with database.read_connection():
            pass  # pragma: no cover - never reached
    with pytest.raises(SharedConnectionUnusable):
        with database.write_connection():
            pass  # pragma: no cover - never reached
    with pytest.raises(SharedConnectionUnusable):
        database.migrate()
    with pytest.raises(SharedConnectionUnusable):
        with database._explicit_transaction():
            pass  # pragma: no cover - never reached
    database.close()


def test_broken_memory_shared_connection_rejects_read_and_write_apis() -> None:
    database = Database(":memory:")
    database._shared_connection_broken = True

    with pytest.raises(SharedConnectionUnusable):
        with database.read_connection():
            pass  # pragma: no cover - never reached
    with pytest.raises(SharedConnectionUnusable):
        with database.write_connection():
            pass  # pragma: no cover - never reached
    database.close()


def test_memory_database_cannot_be_reopened() -> None:
    database = Database(":memory:")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        database._reopen_shared_connection()
    database.close()


# --------------------------------------------------------------------------- #
# 3. Safe controlled reopen resets broken state (10B-A)
# --------------------------------------------------------------------------- #

def test_controlled_reopen_resets_broken_state(tmp_path) -> None:
    database = _migrated(tmp_path, "reopen-ok.db")
    stale = database.connection
    # A genuinely stuck handle: broken, with an open transaction.
    stale.execute("BEGIN")
    database._shared_connection_broken = True

    database._reopen_shared_connection()

    assert database.shared_connection_broken is False
    assert database.connection is not stale  # stale reference is not reused
    # The database is fully usable again.
    with database.transaction() as connection:
        connection.execute("INSERT INTO txn_t(value) VALUES('after-reopen')")
    assert _values(database) == ["after-reopen"]
    assert database.connection.in_transaction is False
    database.close()


def test_reopen_is_refused_while_a_transaction_is_active(tmp_path) -> None:
    database = _migrated(tmp_path, "reopen-active.db")
    database.connection.execute("BEGIN")
    try:
        # A *healthy* handle with a live transaction must not be silently replaced.
        with pytest.raises(SharedConnectionUnusable):
            database._reopen_shared_connection()
    finally:
        database.connection.rollback()
    database.close()


# --------------------------------------------------------------------------- #
# 4. Failed reopen does not clear broken state (10B-A)
# --------------------------------------------------------------------------- #

def test_failed_reopen_does_not_clear_broken_state(tmp_path, monkeypatch) -> None:
    database = _migrated(tmp_path, "reopen-fail.db")
    database._shared_connection_broken = True

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("injected connect failure")

    monkeypatch.setattr(database_module.sqlite3, "connect", boom)
    with pytest.raises(sqlite3.OperationalError):
        database._reopen_shared_connection()

    # The failed open never cleared the marker: the database stays unusable.
    assert database.shared_connection_broken is True
    monkeypatch.undo()
    database.close()


# --------------------------------------------------------------------------- #
# 5. ROLLBACK TO failure preserves the original body exception (10B-B)
# --------------------------------------------------------------------------- #

def test_rollback_to_failure_preserves_original_exception(tmp_path) -> None:
    database = _migrated(tmp_path, "nested-rbto-fail.db")
    real = database.connection
    proxy = _SavepointFaultConnection(real, fail_rollback_to=True)
    database._connection = proxy
    body_exc = RuntimeError("inner body failure")
    with pytest.raises(RuntimeError) as caught:
        with database.transaction() as outer:
            outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
            with database.transaction():  # nested -> SAVEPOINT
                raise body_exc

    # The body exception is the primary error, not the cleanup failure.
    assert caught.value is body_exc
    assert proxy.rollback_to_attempted is True
    assert any("ROLLBACK TO" in note for note in _notes(body_exc))
    # Cleanup could not be proven, so the shared handle is *marked* unusable
    # (Phase 10J.3B). Its physical close is deferred to a safe lifecycle point
    # (the controlled reopen / ``close``) so it can never race a concurrent read.
    assert database.shared_connection_broken is True
    assert proxy.closed is False
    assert database._connection is proxy
    # Reopening is the only controlled way to clear the marker, and the
    # rolled-back write is gone.
    database._reopen_shared_connection()
    assert database.shared_connection_broken is False
    assert _count(database) == 0
    database.close()


# --------------------------------------------------------------------------- #
# 6. RELEASE failure is surfaced and invalidates unsafe connection state (10B-B)
# --------------------------------------------------------------------------- #

def test_release_failure_on_success_is_surfaced_and_invalidates(tmp_path) -> None:
    database = _migrated(tmp_path, "release-fail.db")
    real = database.connection
    proxy = _SavepointFaultConnection(real, fail_release=True)
    database._connection = proxy
    with pytest.raises(sqlite3.OperationalError):
        with database.transaction() as outer:
            outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
            with database.transaction():  # nested body succeeds, RELEASE fails
                outer.execute("INSERT INTO txn_t(value) VALUES('inner')")

    assert proxy.release_attempted is True
    assert database.shared_connection_broken is True
    assert proxy.closed is False  # marked now; the physical close is deferred
    database.close()


def test_release_failure_during_cleanup_is_recorded_not_raised(tmp_path) -> None:
    database = _migrated(tmp_path, "release-cleanup-fail.db")
    real = database.connection
    proxy = _SavepointFaultConnection(real, fail_release=True)
    database._connection = proxy
    body_exc = RuntimeError("inner body failure")
    with pytest.raises(RuntimeError) as caught:
        with database.transaction() as outer:
            outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
            with database.transaction():
                raise body_exc

    assert caught.value is body_exc
    assert any("RELEASE" in note for note in _notes(body_exc))
    assert database.shared_connection_broken is True
    assert proxy.closed is False
    database.close()


# --------------------------------------------------------------------------- #
# 7. Failed top-level rollback returning without clearing in_transaction (10B-C)
# --------------------------------------------------------------------------- #

def test_top_level_rollback_without_clearing_transaction(tmp_path) -> None:
    database = _migrated(tmp_path, "rollback-noop.db")
    real = database.connection
    proxy = _NoOpRollbackConnection(real)
    database._connection = proxy
    body_exc = RuntimeError("body failure")
    with pytest.raises(RuntimeError) as caught:
        with database.transaction() as connection:
            connection.execute("INSERT INTO txn_t(value) VALUES('x')")
            raise body_exc
    assert caught.value is body_exc
    # ``rollback()`` returned but the transaction was still active: the handle
    # must not be trusted, so it is marked unusable (the physical close is
    # deferred to a safe lifecycle point).
    assert database.shared_connection_broken is True
    assert proxy.closed is False
    assert any("still inside a transaction" in note for note in _notes(body_exc))
    database.close()


def test_rollback_after_failure_reports_unverified_state(tmp_path) -> None:
    database = _migrated(tmp_path, "unverified-state.db")
    real = database.connection
    proxy = _NoOpRollbackConnection(real)
    database._connection = proxy
    # Establish a real transaction so the no-op ``rollback()`` leaves observable
    # residue: without an active transaction the no-op is indistinguishable from
    # success and there is nothing to verify.
    proxy.execute("INSERT INTO txn_t(value) VALUES('x')")
    assert real.in_transaction is True
    result = database._rollback_after_failure(proxy)
    assert isinstance(result, TransactionStateUnverified)
    assert database.shared_connection_broken is True
    assert proxy.closed is False
    database.close()


# --------------------------------------------------------------------------- #
# 8. Worker body rollback failure closes/invalidates the worker connection (10B-D)
# --------------------------------------------------------------------------- #

def test_worker_body_rollback_failure_closes_connection(tmp_path) -> None:
    database = _migrated(tmp_path, "worker-body-rollback.db")
    coordinator = database.write_coordinator
    rollback_exc = sqlite3.OperationalError("injected worker rollback failure")
    body_exc = RuntimeError("worker body failure")

    with database.write_connection() as real:
        proxy = _RollbackFaultConnection(real, rollback_exc)
        with pytest.raises(RuntimeError) as caught:
            with database._worker_transaction(proxy):
                proxy.execute("INSERT INTO txn_t(value) VALUES('worker')")
                raise body_exc
        assert caught.value is body_exc
        assert proxy.rollback_attempts == 1
        # The worker-owned handle could not be rolled back, so it is closed
        # rather than reused -- without relying on the caller's write_connection.
        assert proxy.closed is True
        assert any("rollback" in note.lower() for note in _notes(body_exc))

    assert coordinator.active_writers() == 0
    database.close()


def test_worker_body_rollback_failure_invalidates_shared_handle(tmp_path) -> None:
    """A shared handle passed to ``_worker_transaction`` is invalidated (marked).

    Phase 10J.3B (mark-only, deferred close): the shared GUI handle is never left
    *usable* after an unrecoverable rollback failure, but it is only *marked*
    unusable -- every guarded access refuses it -- while its physical close is
    deferred to a safe lifecycle point (the controlled reopen / ``close``), so it
    can never race a concurrent shared read.
    """
    database = _migrated(tmp_path, "worker-shared-identity.db")
    real = database.connection
    proxy = _RollbackFaultConnection(real, sqlite3.OperationalError("rollback boom"))
    database._connection = proxy
    with pytest.raises(RuntimeError):
        with database._worker_transaction(proxy):
            proxy.execute("INSERT INTO txn_t(value) VALUES('worker')")
            raise RuntimeError("body failure")
    assert database.shared_connection_broken is True
    assert proxy.closed is False  # marked now; the physical close is deferred
    database.close()


# --------------------------------------------------------------------------- #
# 9. Explicit nested transaction savepoint cleanup (10B-E)
# --------------------------------------------------------------------------- #

def test_explicit_nested_success_uses_shared_savepoint_helper(tmp_path) -> None:
    database = _migrated(tmp_path, "explicit-nested-ok.db")
    with database._explicit_transaction():
        database.connection.execute("CREATE TABLE outer_t (x INTEGER)")
        with database._explicit_transaction():
            database.connection.execute("CREATE TABLE inner_t (x INTEGER)")
    tables = {
        row[0]
        for row in database.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert {"outer_t", "inner_t"} <= tables
    assert database.connection.in_transaction is False
    database.close()


def test_explicit_nested_rollback_failure_preserves_exception(tmp_path) -> None:
    database = _migrated(tmp_path, "explicit-nested-fail.db")
    real = database.connection
    proxy = _SavepointFaultConnection(real, fail_rollback_to=True)
    database._connection = proxy
    body_exc = RuntimeError("explicit nested failure")
    with pytest.raises(RuntimeError) as caught:
        with database._explicit_transaction():
            proxy.execute("CREATE TABLE keep_t (x INTEGER)")
            with database._explicit_transaction():  # nested -> SAVEPOINT
                raise body_exc

    assert caught.value is body_exc
    assert proxy.rollback_to_attempted is True
    assert any("ROLLBACK TO" in note for note in _notes(body_exc))
    assert database.shared_connection_broken is True
    assert proxy.closed is False
    database.close()


# --------------------------------------------------------------------------- #
# 10. Savepoint creation failure (10B-B)
# --------------------------------------------------------------------------- #

def test_savepoint_creation_failure_propagates(tmp_path) -> None:
    database = _migrated(tmp_path, "savepoint-create.db")
    real = database.connection
    proxy = _SavepointFaultConnection(real, fail_savepoint=True)
    database._connection = proxy
    try:
        with pytest.raises(sqlite3.OperationalError) as caught:
            with database.transaction() as outer:
                outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
                with database.transaction():  # nested -> SAVEPOINT fails
                    pass  # pragma: no cover - never reached
        assert "SAVEPOINT" in str(caught.value).upper()
    finally:
        database._connection = real
        real.rollback()

    assert proxy.savepoint_attempted is True
    # The failed SAVEPOINT did not invalidate a handle that the outer rollback
    # could still clean: it stays healthy.
    assert database.shared_connection_broken is False
    assert getattr(database._txn_state, "depth", 0) == 0
    database.close()


def test_savepoint_creation_failure_after_implicit_begin_cleans_up(tmp_path) -> None:
    database = _migrated(tmp_path, "savepoint-create-begin.db")
    real = database.connection
    proxy = _SavepointFaultConnection(real, fail_savepoint=True)
    database._connection = proxy
    try:
        with pytest.raises(sqlite3.OperationalError):
            with database.transaction() as outer:
                # No DML in the outer yet: the nested helper issues its own BEGIN,
                # then SAVEPOINT fails -- that BEGIN must be undone.
                assert outer.in_transaction is False
                with database.transaction():
                    pass  # pragma: no cover - never reached
    finally:
        database._connection = real

    assert proxy.savepoint_attempted is True
    assert real.in_transaction is False
    assert database.shared_connection_broken is False
    assert getattr(database._txn_state, "depth", 0) == 0
    database.close()


# --------------------------------------------------------------------------- #
# 11. Cleanup steps attempted independently; secondary failures reported (10B-B)
# --------------------------------------------------------------------------- #

def test_cleanup_does_not_release_after_a_failed_rollback_to(tmp_path) -> None:
    database = _migrated(tmp_path, "cleanup-ordering.db")
    real = database.connection
    proxy = _SavepointFaultConnection(real, fail_rollback_to=True)
    database._connection = proxy
    body_exc = RuntimeError("body")
    with pytest.raises(RuntimeError) as caught:
        with database.transaction() as outer:
            outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
            with database.transaction():
                raise body_exc

    assert caught.value is body_exc
    assert proxy.rollback_to_attempted is True
    # Releasing a savepoint whose changes were not rolled back would silently
    # keep them, so RELEASE must NOT be attempted after a failed ROLLBACK TO.
    assert proxy.release_attempted is False
    notes = _notes(body_exc)
    assert any("ROLLBACK TO" in note for note in notes)
    assert type(caught.value) is RuntimeError
    assert proxy.closed is False
    database.close()


# --------------------------------------------------------------------------- #
# 12. Transaction depth returns to a safe state after failures
# --------------------------------------------------------------------------- #

def test_transaction_depth_returns_to_zero_after_failures(tmp_path) -> None:
    # A plain body failure.
    database = _migrated(tmp_path, "depth-plain.db")
    with pytest.raises(RuntimeError):
        with database.transaction() as connection:
            connection.execute("INSERT INTO txn_t(value) VALUES('x')")
            raise RuntimeError("boom")
    assert getattr(database._txn_state, "depth", 0) == 0
    database.close()

    # A nested cleanup failure.
    database = _migrated(tmp_path, "depth-nested.db")
    real = database.connection
    proxy = _SavepointFaultConnection(real, fail_rollback_to=True)
    database._connection = proxy
    with pytest.raises(RuntimeError):
        with database.transaction() as outer:
            outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
            with database.transaction():
                raise RuntimeError("inner")
    assert getattr(database._txn_state, "depth", 0) == 0
    assert proxy.closed is False
    database.close()


# --------------------------------------------------------------------------- #
# 13. No write admission or process mutex leak after a failure
# --------------------------------------------------------------------------- #

def test_no_write_admission_or_mutex_leak_after_failure(tmp_path) -> None:
    database = _migrated(tmp_path, "leak.db")
    coordinator = database.write_coordinator
    real = database.connection
    proxy = _SavepointFaultConnection(real, fail_rollback_to=True)
    database._connection = proxy
    with pytest.raises(RuntimeError):
        with database.transaction() as outer:
            outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
            with database.transaction():
                raise RuntimeError("inner")

    assert proxy.closed is False
    assert coordinator.active_writers() == 0
    assert coordinator.maintenance_active() is False
    # Both gates can be re-acquired: nothing leaked on failure.
    with database.write_admission():
        pass
    with database.cross_process_lock(timeout=1.0):
        pass
    database.close()


# --------------------------------------------------------------------------- #
# 14. Regression: normal nested and non-nested behaviour is unchanged
# --------------------------------------------------------------------------- #

def test_normal_nested_transaction_commits_as_one_unit(tmp_path) -> None:
    database = _migrated(tmp_path, "regress-nested.db")
    with database.transaction() as outer:
        outer.execute("INSERT INTO txn_t(value) VALUES('outer')")
        with database.transaction() as inner:
            assert inner is outer
            inner.execute("INSERT INTO txn_t(value) VALUES('inner')")
    assert _values(database) == ["inner", "outer"]
    assert database.connection.in_transaction is False
    assert getattr(database._txn_state, "depth", 0) == 0
    database.close()


def test_normal_plain_transaction_commits(tmp_path) -> None:
    database = _migrated(tmp_path, "regress-plain.db")
    with database.transaction() as connection:
        connection.execute("INSERT INTO txn_t(value) VALUES('one')")
    assert _count(database) == 1
    assert database.connection.in_transaction is False
    database.close()


def test_normal_plain_transaction_rolls_back_on_error(tmp_path) -> None:
    database = _migrated(tmp_path, "regress-plain-rollback.db")
    with pytest.raises(RuntimeError):
        with database.transaction() as connection:
            connection.execute("INSERT INTO txn_t(value) VALUES('one')")
            raise RuntimeError("boom")
    assert _count(database) == 0
    assert database.connection.in_transaction is False
    assert getattr(database._txn_state, "depth", 0) == 0
    database.close()
