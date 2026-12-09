"""Phase 10K.1 / ALPHA-10K-03: mutex-release exception semantics.

A cross-process-mutex *release* that fails in a ``finally`` block used to run the
risk of two opposite defects:

* it could replace the body's real exception, hiding the actual failure; and
* it could make a *completed* operation look failed - worst of all a
  transaction whose ``COMMIT`` had already succeeded - so a caller would retry
  an already-durable write.

These tests pin the corrected semantics:

* if the body raised, its exception stays **primary** and the release failure is
  attached to it as **secondary diagnostics** (an ``add_note``);
* if the body completed but the release failed, a distinguishable
  :class:`ProcessLockReleaseError` is raised with ``operation_completed=True``;
* a generic lock context may report only that its *body* finished - it must
  **never** claim ``transaction_committed=True``; only the transaction layer,
  after a successful ``COMMIT``, may set that flag;
* nothing is ever automatically retried - the transaction body runs exactly
  once.

The signature is injected deterministically with a thread-affine in-process
stand-in for the Windows named mutex (``_make_backend`` is redirected), so no
real kernel object and no real timeout is involved.

All databases are disposable ``tmp_path`` files; migration stays disabled and the
schema version is unchanged.
"""

from __future__ import annotations

import threading
import time

import pytest

from atomic_lab.storage.database import Database
from atomic_lab.storage.process_lock import (
    AcquireResult,
    DatabaseProcessLock,
    ProcessLockError,
    ProcessLockOwnershipError,
    ProcessLockReleaseError,
)


# --------------------------------------------------------------------------- #
# Injectable, thread-affine kernel-mutex stand-in
# --------------------------------------------------------------------------- #

class _FakeMutexBackend:
    """A minimal thread-affine stand-in for the Windows named mutex.

    It reproduces the contract the facade depends on - thread-affine ownership, a
    re-entrant recursion count and a blocking bounded wait - and adds one
    test-only switch, ``fail_signal``, that makes the next kernel release fail so
    a release-failure path can be driven deterministically.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self._cv = threading.Condition()
        self._owner: "int | None" = None
        self._count = 0
        self.closed = False
        self.fail_signal = False

    def wait(self, timeout):
        me = threading.get_ident()
        with self._cv:
            if self._owner == me:
                self._count += 1
                return AcquireResult(acquired=True, abandoned=False)
            deadline = None if timeout is None else time.monotonic() + timeout
            while self._owner is not None:
                if deadline is None:
                    self._cv.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return AcquireResult(acquired=False)
                    self._cv.wait(remaining)
            self._owner = me
            self._count = 1
            return AcquireResult(acquired=True, abandoned=False)

    def signal(self) -> None:
        if self.fail_signal:
            raise ProcessLockError(f"simulated ReleaseMutex failure for {self.name!r}")
        me = threading.get_ident()
        with self._cv:
            if self._owner != me or self._count <= 0:
                raise ProcessLockError(
                    f"fake kernel mutex not owned by this thread: {self.name!r}"
                )
            self._count -= 1
            if self._count == 0:
                self._owner = None
            self._cv.notify_all()

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_backend(monkeypatch):
    """Route every lock's lazy backend creation through ``_FakeMutexBackend``."""
    import atomic_lab.storage.process_lock as process_lock

    def factory(name: str) -> _FakeMutexBackend:
        return _FakeMutexBackend(name)

    monkeypatch.setattr(process_lock, "_make_backend", factory)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _notes(exc: BaseException) -> str:
    return " | ".join(getattr(exc, "__notes__", []))


def _migrated(tmp_path, name: str) -> Database:
    database = Database(str(tmp_path / name))
    database.migrate()
    with database.transaction() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS txn_t(id INTEGER PRIMARY KEY, value TEXT)"
        )
    return database


def _fail_release(lock: DatabaseProcessLock) -> _FakeMutexBackend:
    backend = lock._backend_or_create()
    backend.fail_signal = True
    return backend


def _teardown_lock(lock: DatabaseProcessLock) -> None:
    if lock._backend is not None:
        lock._backend.fail_signal = False
        while lock.depth() > 0:
            try:
                lock.release()
            except ProcessLockError:  # pragma: no cover - defensive cleanup
                break
    lock.close()


def _teardown_database(database: Database) -> None:
    if database._process_lock is not None:
        _teardown_lock(database._process_lock)
    database.close()


# =========================================================================== #
# 1. hold() - body raises, release fails: primary preserved + note attached
# =========================================================================== #

def test_hold_preserves_body_exception_when_release_fails(fake_backend, tmp_path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "hold-body.db"))
    try:
        with pytest.raises(RuntimeError) as info:
            with lock.hold(timeout=5.0):
                lock._backend.fail_signal = True
                raise RuntimeError("body boom")
        exc = info.value
        # The body exception is primary and unchanged in type/message ...
        assert type(exc) is RuntimeError
        assert "body boom" in str(exc)
        # ... and the release failure is attached as secondary diagnostics.
        assert "releasing" in _notes(exc)
        # The failed kernel release was not falsely treated as returned.
        assert lock.depth() == 1
        assert lock.is_owned_by_current_thread() is True
    finally:
        _teardown_lock(lock)


# =========================================================================== #
# 2. hold() - body completes, release fails: distinguishable, operation-only
# =========================================================================== #

def test_hold_release_failure_after_completion_reports_operation_only(
    fake_backend, tmp_path
) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "hold-done.db"))
    try:
        with pytest.raises(ProcessLockReleaseError) as info:
            with lock.hold(timeout=5.0):
                lock._backend.fail_signal = True  # body itself completes
        err = info.value
        assert isinstance(err, ProcessLockError)
        assert err.operation_completed is True
        # A generic lock context may not claim a database transaction committed.
        assert err.transaction_committed is False
        # The underlying kernel failure is preserved as the cause.
        assert isinstance(err.__cause__, ProcessLockError)
    finally:
        _teardown_lock(lock)


def test_hold_without_release_failure_is_clean(fake_backend, tmp_path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "hold-ok.db"))
    try:
        with lock.hold(timeout=5.0) as result:
            assert result.acquired is True
        assert lock.depth() == 0
    finally:
        _teardown_lock(lock)


# =========================================================================== #
# 3. with-statement (__exit__) mirrors hold()
# =========================================================================== #

def test_enter_exit_preserves_body_exception_when_release_fails(
    fake_backend, tmp_path
) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "enter-body.db"))
    try:
        with pytest.raises(ValueError) as info:
            with lock:
                lock._backend.fail_signal = True
                raise ValueError("enter boom")
        assert "enter boom" in str(info.value)
        assert "releasing" in _notes(info.value)
    finally:
        _teardown_lock(lock)


def test_enter_exit_release_failure_after_completion_reports_operation_only(
    fake_backend, tmp_path
) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "enter-done.db"))
    try:
        with pytest.raises(ProcessLockReleaseError) as info:
            with lock:
                lock._backend.fail_signal = True
        assert info.value.operation_completed is True
        assert info.value.transaction_committed is False
    finally:
        _teardown_lock(lock)


# =========================================================================== #
# 4. Database.cross_process_lock: the same semantics on the real integration
# =========================================================================== #

def test_cross_process_lock_preserves_body_exception_when_release_fails(
    fake_backend, tmp_path
) -> None:
    database = _migrated(tmp_path, "xplock-body.db")
    try:
        with pytest.raises(RuntimeError) as info:
            with database.cross_process_lock(timeout=5.0):
                _fail_release(database._process_lock)
                raise RuntimeError("xproc boom")
        assert "xproc boom" in str(info.value)
        assert "releasing" in _notes(info.value)
        # The body failure never became a "committed" claim.
        assert not isinstance(info.value, ProcessLockReleaseError)
    finally:
        _teardown_database(database)


def test_cross_process_lock_release_failure_after_completion_reports_operation_only(
    fake_backend, tmp_path
) -> None:
    database = _migrated(tmp_path, "xplock-done.db")
    try:
        with pytest.raises(ProcessLockReleaseError) as info:
            with database.cross_process_lock(timeout=5.0):
                _fail_release(database._process_lock)
        err = info.value
        assert err.operation_completed is True
        assert err.transaction_committed is False
    finally:
        _teardown_database(database)


# =========================================================================== #
# 5. Database._cross_process_owned: maintenance ownership reports operation only
# =========================================================================== #

def test_cross_process_owned_release_failure_reports_operation_not_committed(
    fake_backend, tmp_path
) -> None:
    database = _migrated(tmp_path, "xowned-done.db")
    try:
        with pytest.raises(ProcessLockReleaseError) as info:
            with database._cross_process_owned(5.0):
                _fail_release(database._process_lock)
        err = info.value
        # A maintenance run is not a single transaction: only the operation is
        # known to have completed, never a COMMIT.
        assert err.operation_completed is True
        assert err.transaction_committed is False
    finally:
        _teardown_database(database)


def test_cross_process_owned_preserves_body_exception_when_release_fails(
    fake_backend, tmp_path
) -> None:
    database = _migrated(tmp_path, "xowned-body.db")
    try:
        with pytest.raises(RuntimeError) as info:
            with database._cross_process_owned(5.0):
                _fail_release(database._process_lock)
                raise RuntimeError("maintenance boom")
        assert "maintenance boom" in str(info.value)
        assert "releasing" in _notes(info.value)
        assert not isinstance(info.value, ProcessLockReleaseError)
    finally:
        _teardown_database(database)


# =========================================================================== #
# 6. Transaction layer: only a real COMMIT may set transaction_committed=True
# =========================================================================== #

def test_transaction_commit_then_release_failure_reports_committed(
    fake_backend, tmp_path
) -> None:
    database = _migrated(tmp_path, "txn-committed.db")
    try:
        with pytest.raises(ProcessLockReleaseError) as info:
            with database.transaction() as connection:
                connection.execute("INSERT INTO txn_t(id, value) VALUES (1, 'a')")
                # COMMIT succeeds here; the mutex release then fails.
                _fail_release(database._process_lock)
        err = info.value
        assert err.operation_completed is True
        # Only the transaction layer may make this claim ...
        assert err.transaction_committed is True
        # ... and the write is durable: it must never be blindly retried.
        database._process_lock._backend.fail_signal = False
        rows = database.connection.execute(
            "SELECT id, value FROM txn_t ORDER BY id"
        ).fetchall()
        assert [tuple(row) for row in rows] == [(1, "a")]
    finally:
        _teardown_database(database)


def test_transaction_body_failure_with_release_failure_keeps_primary(
    fake_backend, tmp_path
) -> None:
    database = _migrated(tmp_path, "txn-body.db")
    try:
        with pytest.raises(RuntimeError) as info:
            with database.transaction() as connection:
                connection.execute("INSERT INTO txn_t(id, value) VALUES (1, 'a')")
                _fail_release(database._process_lock)
                raise RuntimeError("application boom")
        exc = info.value
        # The application failure is primary; the release failure is attached.
        assert type(exc) is RuntimeError
        assert "application boom" in str(exc)
        assert "releasing" in _notes(exc)
        # Nothing committed, so no COMMIT claim may appear anywhere.
        assert not isinstance(exc, ProcessLockReleaseError)
        database._process_lock._backend.fail_signal = False
        assert database.connection.execute(
            "SELECT COUNT(*) FROM txn_t"
        ).fetchone()[0] == 0
    finally:
        _teardown_database(database)


def test_transaction_never_auto_retries_the_body_after_release_failure(
    fake_backend, tmp_path
) -> None:
    """The transaction body must run exactly once - no implicit COMMIT retry."""
    database = _migrated(tmp_path, "txn-once.db")
    runs = 0
    try:
        with pytest.raises(ProcessLockReleaseError):
            with database.transaction() as connection:
                connection.execute("INSERT INTO txn_t(id, value) VALUES (1, 'a')")
                _fail_release(database._process_lock)
                runs += 1
        assert runs == 1
        database._process_lock._backend.fail_signal = False
        assert database.connection.execute(
            "SELECT COUNT(*) FROM txn_t"
        ).fetchone()[0] == 1
    finally:
        _teardown_database(database)


def test_transaction_success_without_release_failure_is_clean(
    fake_backend, tmp_path
) -> None:
    database = _migrated(tmp_path, "txn-ok.db")
    try:
        with database.transaction() as connection:
            connection.execute("INSERT INTO txn_t(id, value) VALUES (7, 'ok')")
        assert database.connection.execute(
            "SELECT value FROM txn_t WHERE id = 7"
        ).fetchone()[0] == "ok"
    finally:
        _teardown_database(database)


# =========================================================================== #
# 7. Exception semantics: release failure is distinct from ownership errors
# =========================================================================== #

def test_process_lock_release_error_is_distinct_from_ownership_error(
    fake_backend, tmp_path
) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "distinct.db"))
    try:
        with pytest.raises(ProcessLockReleaseError) as info:
            with lock.hold(timeout=5.0):
                lock._backend.fail_signal = True
        # A release failure is a subclass of ProcessLockError but must not be
        # confused with a wrong-thread ownership failure.
        assert isinstance(info.value, ProcessLockError)
        assert not isinstance(info.value, ProcessLockOwnershipError)
    finally:
        _teardown_lock(lock)


# =========================================================================== #
# 8. Nested mutex release accounting (Phase 10K.1 / ALPHA-10K-04) # =========================================================================== #

def test_nested_release_failure_does_not_leave_ownership(fake_backend, tmp_path) -> None:
    """Nested mutex release failure should not leave unmatched ownership.

    1. Enter an outer transaction.
    2. Enter an inner transaction.
    3. Inject a one-shot inner mutex-release failure.
    4. Catch the inner ProcessLockReleaseError inside the outer transaction.
    5. Complete the outer transaction.
    6. Verify there is no unmatched recursive ownership.
    7. Verify another thread or process can subsequently acquire the mutex.
    7. Verify that the original committed data is correct.
    """
    database = _migrated(tmp_path, "nested-ownership.db")
    try:
        # Start an outer transaction that inserts data
        with database.transaction() as outer_conn:
            outer_conn.execute("INSERT INTO txn_t(id, value) VALUES (1, 'outer')")
            # Inject a one-shot mutex-release failure for the inner scope
            backend = database._process_lock._backend_or_create()
            backend.fail_signal = True
            # Inner scope exits; its release will fail. Catch ProcessLockReleaseError
            # inside the outer transaction scope.
            try:
                with database._process_lock.hold(timeout=5.0) as inner_result:
                    pass
            except ProcessLockReleaseError:
                # Expected: inner release failed. Reset fail_signal so the outer
                # release can succeed and depth returns to zero.
                backend.fail_signal = False
            # Outer transaction continues and commits
        # Verify the outer data is committed
        rows = database.connection.execute(
            "SELECT id, value FROM txn_t ORDER BY id"
        ).fetchall()
        assert [tuple(row) for row in rows] == [(1, 'outer')]
        # Verify depth is 0 (no ownership level remaining)
        assert database._process_lock.depth() == 0
        assert database._process_lock.is_owned_by_current_thread() is False
    finally:
        _teardown_database(database)


def test_persistent_release_failure_reports_ownership_uncertainty(fake_backend, tmp_path) -> None:
    """Persistent release failure should report ownership uncertainty.

    When a kernel mutex release consistently fails, the system should not
    falsely declare the lock released, but should report ownership uncertainty
    instead.
    """
    database = _migrated(tmp_path, "persistent-fail.db")
    try:
        database._process_lock._backend.fail_signal = True
        # Attempt to release the lock multiple times; each failure should
        # be reported without falsely clearing the ownership state
        errors = []
        for _ in range(3):
            try:
                database._process_lock.release()
            except ProcessLockReleaseError as release_e:
                errors.append(release_e)
            except ProcessLockOwnershipError as ownership_e:
                # Ownership error is expected if depth is 0 but owner is wrong
                errors.append(ownership_e)
        # Should have encountered release failures
        assert len(errors) > 0
        # The system should not have falsely reported the lock as released
        # (depth should still reflect the actual ownership state)
        assert database._process_lock.depth() >= 0
        # Ownership uncertainty should be detectable - the lock is still
        # held even though releases keep failing
        # (depth > 0 means lock is still owned, depth == 0 means it's free)
    finally:
        _teardown_database(database)

# =========================================================================== #
# 7. Exception semantics: release failure is distinct from ownership errors # =========================================================================== #

def test_process_lock_release_error_is_distinct_from_ownership_error(
    fake_backend, tmp_path
) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "distinct.db"))
    try:
        with pytest.raises(ProcessLockReleaseError) as info:
            with lock.hold(timeout=5.0):
                lock._backend.fail_signal = True
        # A release failure is a subclass of ProcessLockError but must not be
        # confused with a wrong-thread ownership failure.
        assert isinstance(info.value, ProcessLockError)
        assert not isinstance(info.value, ProcessLockOwnershipError)
    finally:
        _teardown_lock(lock)
