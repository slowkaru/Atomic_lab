"""Phase 10J.1: the ALPHA-12 Windows mutex handoff race.

The cross-process lock keeps two views of ownership that must never disagree:
the kernel's (the named Windows mutex) and the facade's Python bookkeeping
(``_owner``/``_depth``). The pre-fix :meth:`DatabaseProcessLock.release` dropped
``_guard`` *before* calling the kernel ``ReleaseMutex`` and only updated the
bookkeeping afterwards, which opened a window in which a thread that won the
kernel mutex the instant it was freed could read the *departing* owner's stale
``_depth``/``_owner``. The kernel then said B owned the mutex while Python still
said A did, and B's later ``release`` raised ``ProcessLockOwnershipError``.

These tests pin that interleaving deterministically with an injectable backend
hook, then stress the handoff without instrumentation. They are written against
the *fixed* ordering; ``test_alpha12_legacy_ordering_exposes_the_race`` also
reconstructs the old ordering to prove the deterministic harness genuinely
exercises the race - and therefore that the other tests have teeth.

Coverage (Phase 10J.1 brief section 6):

1.  release racing with another thread waiting;
2.  hundreds/thousands of rapid ownership handoffs;
3.  re-entrant acquisition and release;
4.  nested release preserving ownership until depth reaches zero;
5.  timeout when another thread owns the mutex;
6.  wrong-thread release;
7.  release failure without falsely updating ownership;
8.  thread termination / abandoned mutex;
9.  handle closure racing with a waiting thread;
10. wrong-thread close while owned;
11. timeout followed immediately by close;
12. concurrent normal writes (mutual exclusion through the lock).
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from atomic_lab.storage.process_lock import (
    DatabaseProcessLock,
    ProcessLockError,
    ProcessLockOwnershipError,
    ProcessLockTimeout,
)

_WINDOWS = sys.platform == "win32"
_requires_windows = pytest.mark.skipif(
    not _WINDOWS, reason="real kernel-mutex ownership requires Windows"
)

#: How long the injected release hook waits for the racing thread to finish its
#: bookkeeping. It returns immediately when the old (raced) ordering is in
#: effect; under the fixed ordering the racing thread is blocked on ``_guard``
#: and the hook simply times out, so this is a bound, not a sleep used to widen a
#: window.
_HANDOFF_HOOK_TIMEOUT = 1.5


# --------------------------------------------------------------------------- #
# Injectable, thread-affine kernel-mutex stand-in
# --------------------------------------------------------------------------- #

class _GatedMutexBackend:
    """A threads-rugged stand-in for the Windows named mutex.

    It reproduces the contract the facade depends on - thread-affine ownership, a
    re-entrant recursion count, a blocking bounded wait and ``WAIT_ABANDONED``
    recovery - while letting a test observe and pin the exact interleaving:

    * ``on_after_release`` runs *inside* :meth:`signal`, after the kernel level has
      been given back but before the facade updates its bookkeeping. This is the
      ALPHA-12 window.
    * ``fail_signal`` makes the kernel release fail on demand.
    * ``abandon()`` simulates an owner that dies without releasing.
    * ``wait_entered`` is set the moment a non-owner blocks in :meth:`wait`.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self._cv = threading.Condition()
        self._owner: "int | None" = None
        self._count = 0
        self._abandoned = False
        self.closed = False
        self.fail_signal = False
        #: 1-based index of the ``signal`` call that must raise, so a test can
        #: fail exactly one kernel release (e.g. only the waiter's hand-back)
        #: deterministically. Combined with ``fail_signal``.
        self.signal_calls = 0
        self.fail_signal_on = None
        self.on_after_release = None
        self.wait_entered = threading.Event()

    # -- kernel surface ---------------------------------------------------- #

    def wait(self, timeout):
        me = threading.get_ident()
        with self._cv:
            if self._owner == me:
                self._count += 1
                return _acquired(abandoned=False)
            self.wait_entered.set()
            deadline = None if timeout is None else time.monotonic() + timeout
            while self._owner is not None:
                if deadline is None:
                    self._cv.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _not_acquired()
                    self._cv.wait(remaining)
            abandoned = self._abandoned
            self._abandoned = False
            self._owner = me
            self._count = 1
            return _acquired(abandoned=abandoned)

    def signal(self) -> None:
        self.signal_calls += 1
        if self.fail_signal or self.fail_signal_on == self.signal_calls:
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
        hook = self.on_after_release
        if hook is not None:
            hook()

    def close(self) -> None:
        self.closed = True

    # -- test-only controls ------------------------------------------------ #

    def abandon(self) -> None:
        """Kernel-level abandonment: ownership vanishes, recovery is flagged."""
        with self._cv:
            self._owner = None
            self._count = 0
            self._abandoned = True
            self._cv.notify_all()

    def forfeit(self) -> None:
        """Kernel-level loss of ownership *without* the abandoned flag.

        Simulates a lost kernel level (e.g. a failed/lost release) while the
        Python bookkeeping is deliberately left pointing at a foreign owner, so
        a later ``WAIT_OBJECT_0`` grant must overwrite that stale ownership
        (J1-03) rather than inherit it.
        """
        with self._cv:
            self._owner = None
            self._count = 0
            self._abandoned = False
            self._cv.notify_all()


def _acquired(*, abandoned: bool):
    from atomic_lab.storage.process_lock import AcquireResult

    return AcquireResult(acquired=True, abandoned=abandoned)


def _not_acquired():
    from atomic_lab.storage.process_lock import AcquireResult

    return AcquireResult(acquired=False)


class _LegacyOrderingLock(DatabaseProcessLock):
    """The pre-fix ``release`` ordering, kept only to prove the race is real.

    It drops ``_guard`` before the kernel ``ReleaseMutex`` and updates the
    bookkeeping afterwards - exactly the ALPHA-12 defect. It also restores the
    pre-fix grant rule (``_record_grant_locked``) so the characterisation test
    reconstructs the *whole* pre-fix code path: under the fixed acquire a foreign
    fresh grant already overwrites the stale owner (J1-03), which would mask the
    release-side defect this test exists to expose.
    """

    def release(self) -> None:  # type: ignore[override]
        ident = threading.get_ident()
        with self._guard:
            if self._depth == 0 or self._owner != ident:
                raise ProcessLockOwnershipError(
                    "the calling thread does not own this database mutex"
                )
            backend = self._backend
            assert backend is not None
        backend.signal()  # kernel release OUTSIDE the guard (the defect)
        with self._guard:
            self._depth -= 1
            if self._depth == 0:
                self._owner = None

    def _record_grant_locked(self, ident: int, result) -> None:  # type: ignore[override]
        # The pre-fix rule: only a kernel abandonment or a depth of zero reset
        # ownership, so a fresh grant silently inherited a foreign stale owner.
        if result.abandoned or self._depth == 0:
            self._owner = ident
            self._depth = 1
        else:
            self._depth += 1


class _LegacyCloseLock(DatabaseProcessLock):
    """The pre-fix ``close``, kept only to prove the J1-01 defect is real.

    It swallows a failed kernel ``ReleaseMutex`` and then clears the ownership
    and finalises the handle anyway - so the kernel keeps owning a level while
    Python says the lock is gone.
    """

    def close(self) -> None:  # type: ignore[override]
        with self._guard:
            if self._closed:
                return
            self._closed = True
            backend = self._backend
            if (
                backend is not None
                and self._depth
                and self._owner == threading.get_ident()
            ):
                for _ in range(self._depth):
                    try:
                        backend.signal()
                    except ProcessLockError:
                        break
                self._depth = 0
                self._owner = None
            self._maybe_finalize_locked()


@pytest.fixture
def gated_backend(monkeypatch):
    """Route the facade's lazy backend creation through ``_GatedMutexBackend``."""
    import atomic_lab.storage.process_lock as process_lock

    def factory(name: str) -> _GatedMutexBackend:
        return _GatedMutexBackend(name)

    monkeypatch.setattr(process_lock, "_make_backend", factory)
    return factory


# --------------------------------------------------------------------------- #
# Deterministic ALPHA-12 harness
# --------------------------------------------------------------------------- #

def _run_pinned_handoff(make_gated, lock_cls, path: str):
    """Force the ALPHA-12 interleaving: A releases while B waits.

    Thread A owns the mutex and releases it; an injected hook, running inside the
    kernel release, lets thread B acquire before A reaches its bookkeeping update.
    Returns the lock, a result dict and the two thread idents.
    """
    lock = lock_cls(path)
    a_ident: dict = {}
    b_ident: dict = {}
    a_ready = threading.Event()
    b_started = threading.Event()
    b_done = threading.Event()
    result: dict = {}

    def thread_a() -> None:
        lock.acquire(0.0)
        a_ident["id"] = threading.get_ident()
        # Installed now that the lazy backend exists: pin the handoff window.
        lock._backend.on_after_release = lambda: b_done.wait(_HANDOFF_HOOK_TIMEOUT)
        a_ready.set()
        b_started.wait(5.0)
        lock.release()
        result["a_released"] = True

    def thread_b() -> None:
        a_ready.wait(5.0)
        b_started.set()
        res = lock.acquire(5.0)
        result["res"] = res
        b_ident["id"] = threading.get_ident()
        result["owner_after_acquire"] = lock._owner
        b_done.set()
        if res.acquired:
            try:
                lock.release()
                result["released"] = True
            except ProcessLockOwnershipError as exc:
                result["released"] = False
                result["exception"] = exc

    ta = threading.Thread(target=thread_a, name="A")
    tb = threading.Thread(target=thread_b, name="B")
    ta.start()
    tb.start()
    ta.join(20)
    tb.join(20)
    assert not ta.is_alive() and not tb.is_alive(), "reproduction threads hung"
    return lock, result, a_ident.get("id"), b_ident.get("id")


# =========================================================================== #
# 1. Release racing with another thread waiting (the ALPHA-12 handoff)
# =========================================================================== #

def test_alpha12_fixed_handoff_keeps_kernel_and_python_ownership_consistent(
    gated_backend, tmp_path: Path
) -> None:
    lock, result, _a_id, b_id = _run_pinned_handoff(
        gated_backend, DatabaseProcessLock, str(tmp_path / "fixed.db")
    )
    assert result["res"].acquired is True
    assert result["res"].abandoned is False
    # The acquiring thread is recorded as the owner *before* acquire returns, so
    # kernel and Python ownership never disagree.
    assert result["owner_after_acquire"] == b_id
    assert result["released"] is True  # B can release its own level cleanly
    assert lock.depth() == 0
    lock.close()
    assert lock._finalized is True


def test_alpha12_legacy_ordering_exposes_the_race(gated_backend, tmp_path: Path) -> None:
    """Characterisation test: the old ordering really does break, deterministically.

    This proves the harness above exercises the ALPHA-12 window rather than a
    benign path - the fixed class passes the same interleaving, this one does not.
    """
    lock, result, a_id, b_id = _run_pinned_handoff(
        gated_backend, _LegacyOrderingLock, str(tmp_path / "legacy.db")
    )
    assert result["res"].acquired is True
    # B owns the kernel mutex but the stale Python bookkeeping still names A.
    assert result["owner_after_acquire"] == a_id
    assert result["owner_after_acquire"] != b_id
    assert result["released"] is False
    assert isinstance(result["exception"], ProcessLockOwnershipError)
    # Final disagreement: kernel says B, Python says A.
    assert lock._backend._owner == b_id
    assert lock._owner == a_id


# =========================================================================== #
# 2. Hundreds/thousands of rapid ownership handoffs
# =========================================================================== #

@_requires_windows
def test_rapid_ownership_handoffs_do_not_corrupt_bookkeeping(tmp_path: Path) -> None:
    path = str(tmp_path / "handoff.db")
    lock = DatabaseProcessLock(path)
    thread_count = 4
    per_thread = 500
    barrier = threading.Barrier(thread_count)
    errors: list = []
    lock_errors: list = []

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            for _ in range(per_thread):
                res = lock.acquire(5.0)
                if not res.acquired:
                    errors.append("unexpected timeout while handing off")
                    continue
                # Immediately after a successful kernel acquisition the facade
                # must already reflect this thread as the owner.
                if not lock.is_owned_by_current_thread():
                    errors.append("bookkeeping disagrees with kernel ownership")
                lock.release()
        except BaseException as exc:  # noqa: BLE001 - the type is the finding
            lock_errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker) for _ in range(thread_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert all(not thread.is_alive() for thread in threads)
    # No ProcessLockOwnershipError (or any other) may be swallowed into a pass.
    assert lock_errors == [], lock_errors
    assert errors == [], errors
    assert lock.depth() == 0
    lock.close()


# =========================================================================== #
# 3. Re-entrant acquisition and release
# =========================================================================== #

@_requires_windows
def test_reentrant_acquisition_and_release(tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "reentrant.db"))
    try:
        assert lock.acquire(0.0).acquired is True
        assert lock.acquire(0.0).acquired is True
        assert lock.acquire(0.0).acquired is True
        assert lock.depth() == 3
        assert lock.is_owned_by_current_thread() is True

        lock.release()
        assert lock.depth() == 2
        lock.release()
        assert lock.depth() == 1
        lock.release()
        assert lock.depth() == 0
        with pytest.raises(ProcessLockOwnershipError):
            lock.release()  # one release too many
    finally:
        lock.close()


# =========================================================================== #
# 4. Nested release preserves ownership until depth reaches zero
# =========================================================================== #

@_requires_windows
def test_nested_release_holds_ownership_until_depth_zero(tmp_path: Path) -> None:
    path = str(tmp_path / "nested.db")
    lock = DatabaseProcessLock(path)

    def probe_from_other_thread() -> bool:
        """Try to acquire from a *different* thread (a same-thread handle would
        simply re-enter the re-entrant kernel mutex and never contend)."""
        box: dict = {}

        def run() -> None:
            other = DatabaseProcessLock(path)
            try:
                res = other.try_acquire()
                if res.acquired:
                    other.release()
                box["acquired"] = res.acquired
            finally:
                other.close()

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(10)
        return box["acquired"]

    try:
        lock.acquire(0.0)
        lock.acquire(0.0)
        lock.acquire(0.0)
        assert lock.depth() == 3

        # While any level remains, another thread cannot slip in.
        assert probe_from_other_thread() is False
        lock.release()
        assert lock.depth() == 2
        assert probe_from_other_thread() is False
        lock.release()
        assert lock.depth() == 1
        assert probe_from_other_thread() is False
        lock.release()
        assert lock.depth() == 0
        assert probe_from_other_thread() is True  # free only at depth zero
    finally:
        lock.close()


# =========================================================================== #
# 5. Timeout when another thread owns the mutex
# =========================================================================== #

@_requires_windows
def test_timeout_while_another_thread_owns(tmp_path: Path) -> None:
    path = str(tmp_path / "timeout.db")
    lock = DatabaseProcessLock(path)
    holder = DatabaseProcessLock(path)
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        holder.acquire(0.0)
        held.set()
        release.wait(5.0)
        holder.release()

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(5.0)
        started = time.monotonic()
        res = lock.acquire(0.2)
        elapsed = time.monotonic() - started
        assert res.acquired is False
        assert 0.1 <= elapsed < 2.0
        assert lock.depth() == 0  # a timed-out acquisition acquires nothing
    finally:
        release.set()
        thread.join(10)
        assert lock.acquire(5.0).acquired is True
        lock.release()
        lock.close()
        holder.close()


# =========================================================================== #
# 6. Wrong-thread release
# =========================================================================== #

@_requires_windows
def test_wrong_thread_release_is_refused_and_owner_preserved(tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "affinity.db"))
    try:
        lock.acquire(0.0)
        captured: list = []

        def stranger() -> None:
            try:
                lock.release()
            except BaseException as exc:  # noqa: BLE001 - asserted below
                captured.append(exc)

        thread = threading.Thread(target=stranger)
        thread.start()
        thread.join(10)
        assert len(captured) == 1
        assert isinstance(captured[0], ProcessLockOwnershipError)
        # The true owner is untouched and can still release cleanly.
        assert lock.depth() == 1
        assert lock.is_owned_by_current_thread() is True
        lock.release()
        assert lock.depth() == 0
    finally:
        lock.close()


# =========================================================================== #
# 7. Release failure without falsely updating ownership
# =========================================================================== #

def test_release_failure_does_not_update_ownership(gated_backend, tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "failsignal.db"))
    lock.acquire(0.0)
    backend = lock._backend
    backend.fail_signal = True

    with pytest.raises(ProcessLockError):
        lock.release()

    # A failed kernel release must not decrement the depth or clear the owner.
    assert lock.depth() == 1
    assert lock.is_owned_by_current_thread() is True

    backend.fail_signal = False
    lock.release()  # the lock is still usable and releases cleanly
    assert lock.depth() == 0
    lock.close()
    assert lock._finalized is True


# =========================================================================== #
# 8. Thread termination / abandoned mutex
# =========================================================================== #

def test_abandoned_owner_resets_stale_bookkeeping(gated_backend, tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "abandoned.db"))
    lock.acquire(0.0)
    backend = lock._backend
    # The owner dies without releasing: the kernel clears ownership and flags
    # abandonment, but the Python bookkeeping is stranded.
    backend.abandon()
    assert lock._owner == threading.get_ident()  # stale bookkeeping survives

    result: dict = {}

    def recover() -> None:
        result["res"] = lock.acquire(5.0)
        result["owner"] = lock._owner
        result["ident"] = threading.get_ident()
        result["depth_owned"] = lock.depth()
        lock.release()
        result["owner_after"] = lock._owner

    thread = threading.Thread(target=recover)
    thread.start()
    thread.join(10)

    assert result["res"].acquired is True
    assert result["res"].abandoned is True  # authoritative crashed-owner signal
    assert result["owner"] == result["ident"]  # the stale owner was overwritten
    assert result["depth_owned"] == 1
    assert result["owner_after"] is None
    assert lock.depth() == 0
    lock.close()


# =========================================================================== #
# 9. Handle closure racing with a waiting thread
# =========================================================================== #

def test_close_defers_until_waiting_thread_returns(gated_backend, tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "close-race.db"))
    lock.acquire(0.0)  # this (main) thread owns the kernel mutex
    backend = lock._backend
    backend.wait_entered.clear()

    got: dict = {}

    def waiter() -> None:
        got["res"] = lock.acquire(5.0)

    thread = threading.Thread(target=waiter)
    thread.start()
    # Deterministically wait until the waiter is blocked inside backend.wait.
    assert backend.wait_entered.wait(5.0)
    # ``close`` on the owning thread releases its own level, but because a waiter
    # is in flight it must NOT close the raw handle underneath it.
    lock.close()
    assert lock.depth() == 0  # the owner's level was given back
    assert backend.closed is False  # the raw handle is still open for the waiter
    assert lock._finalized is False
    thread.join(10)

    assert got["res"].acquired is False  # the close raced this wait
    assert backend.closed is True  # closed once the last waiter left
    assert lock._finalized is True
    assert lock.depth() == 0


# =========================================================================== #
# 10. Wrong-thread close while owned
# =========================================================================== #

def test_close_from_wrong_thread_while_owned_is_deferred(
    gated_backend, tmp_path: Path
) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "wrong-close.db"))
    ready = threading.Event()
    may_release = threading.Event()
    released = threading.Event()

    def owner() -> None:
        lock.acquire(0.0)
        ready.set()
        may_release.wait(5.0)
        lock.release()
        released.set()

    thread = threading.Thread(target=owner)
    thread.start()
    try:
        assert ready.wait(5.0)
        backend = lock._backend
        lock.close()  # called from a thread that does NOT own the mutex
        assert backend.closed is False
        assert lock._finalized is False
        assert lock.depth() == 1  # the owner's bookkeeping is not falsely cleared
    finally:
        may_release.set()
        thread.join(10)

    assert released.is_set()  # the owner could still release normally
    assert backend.closed is True  # finalised once the owner released
    assert lock.depth() == 0


# =========================================================================== #
# 11. Timeout followed immediately by close
# =========================================================================== #

def test_timeout_then_close_is_safe(gated_backend, tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "timeout-close.db"))
    ready = threading.Event()
    may_release = threading.Event()

    def owner() -> None:
        lock.acquire(0.0)
        ready.set()
        may_release.wait(5.0)
        lock.release()

    thread = threading.Thread(target=owner)
    thread.start()
    try:
        assert ready.wait(5.0)
        backend = lock._backend
        started = time.monotonic()
        assert lock.acquire(0.15).acquired is False  # timed out against the owner
        assert 0.1 <= time.monotonic() - started < 2.0
        assert lock.depth() == 1  # the owner still holds exactly one level

        lock.close()  # requested immediately after the failed acquisition
        assert backend.closed is False  # deferred behind the live owner
        assert lock._finalized is False
    finally:
        may_release.set()
        thread.join(10)

    assert backend.closed is True
    assert lock._finalized is True
    assert lock.depth() == 0


# =========================================================================== #
# 12. Concurrent normal writes (mutual exclusion through the lock)
# =========================================================================== #

@_requires_windows
def test_concurrent_writes_are_serialized_by_the_lock(tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "concurrent.db"))
    writers = 6
    per_writer = 40
    barrier = threading.Barrier(writers)
    gate = threading.Lock()
    inside = 0
    max_inside = 0
    failures: list = []

    def worker() -> None:
        nonlocal inside, max_inside
        try:
            barrier.wait(timeout=10)
            for _ in range(per_writer):
                with lock.hold(timeout=5.0):
                    with gate:
                        inside += 1
                        max_inside = max(max_inside, inside)
                    with gate:
                        inside -= 1
        except BaseException as exc:  # noqa: BLE001 - the type is the finding
            failures.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker) for _ in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert all(not thread.is_alive() for thread in threads)
    assert failures == [], failures
    assert max_inside == 1  # never two writers inside at once
    assert lock.depth() == 0
    lock.close()


# =========================================================================== #
# Phase 10J.3A: mutex close-failure recovery
#
# ``close`` must obey the same rule as ``release``: a kernel ``ReleaseMutex``
# that fails may never clear the Python ownership or finalise the handle, and
# the failure must never be swallowed. These tests pin that with deterministic
# injected kernel failures (``fail_signal`` / ``fail_signal_on``) and events.
# =========================================================================== #

def test_legacy_close_signal_failure_falsely_finalizes(gated_backend, tmp_path: Path) -> None:
    """Characterisation: the pre-fix ``close`` really does break, deterministically.

    This reproduces the reported J1-01 defect (and proves the assertions in the
    tests below have teeth): the old ``close`` swallowed the failed kernel
    release, cleared ``_owner``/``_depth`` and finalised the handle while the
    kernel still owned the mutex.
    """
    lock = _LegacyCloseLock(str(tmp_path / "legacy-close.db"))
    lock.acquire(0.0)
    backend = lock._backend
    backend.fail_signal = True

    lock.close()  # the defect swallows the failure and finalises anyway

    assert lock.depth() == 0  # ownership falsely cleared ...
    assert lock._finalized is True  # ... and the handle closed ...
    assert backend.closed is True
    # ... while the kernel still owns the level: a permanent disagreement.
    assert backend._owner == threading.get_ident()


def test_owner_close_signal_failure_at_depth_one_keeps_ownership(
    gated_backend, tmp_path: Path
) -> None:
    """J1-01 at depth 1: a failed release must not clear owner/depth or close."""
    lock = DatabaseProcessLock(str(tmp_path / "close-fail-1.db"))
    lock.acquire(0.0)
    backend = lock._backend
    backend.fail_signal = True

    with pytest.raises(ProcessLockError):
        lock.close()

    # The kernel level was NOT returned: ownership is intact and the handle
    # must not have been finalised underneath a still-owned mutex.
    assert lock.depth() == 1
    assert lock.is_owned_by_current_thread() is True
    assert lock._finalized is False
    assert backend.closed is False
    assert backend._owner == threading.get_ident()  # kernel agrees

    # The failure is retryable: clearing it lets a second close finish the job.
    backend.fail_signal = False
    lock.close()
    assert lock.depth() == 0
    assert lock._finalized is True
    assert backend.closed is True
    assert backend._owner is None


def test_owner_close_signal_failure_at_depth_greater_than_one(
    gated_backend, tmp_path: Path
) -> None:
    """J1-01 at depth > 1: only the released levels drop; the rest stay owned."""
    lock = DatabaseProcessLock(str(tmp_path / "close-fail-3.db"))
    lock.acquire(0.0)
    lock.acquire(0.0)
    lock.acquire(0.0)
    assert lock.depth() == 3
    backend = lock._backend
    backend.fail_signal_on = 2  # first release succeeds, the second fails

    with pytest.raises(ProcessLockError):
        lock.close()

    # Exactly the levels that were returned were removed; the rest are owned.
    assert lock.depth() == 2
    assert lock.is_owned_by_current_thread() is True
    assert backend._count == 2  # kernel still owns two levels, matching Python
    assert lock._finalized is False
    assert backend.closed is False

    # Retrying returns the remaining levels and finalises.
    backend.fail_signal_on = None
    lock.close()
    assert lock.depth() == 0
    assert lock._finalized is True
    assert backend.closed is True


def test_close_race_waiter_signal_failure_does_not_finalize(
    gated_backend, tmp_path: Path
) -> None:
    """J1-02: a close-race hand-back failure is surfaced, not swallowed."""
    lock = DatabaseProcessLock(str(tmp_path / "close-race-fail.db"))
    lock.acquire(0.0)  # this (main) thread owns the kernel mutex
    backend = lock._backend
    backend.wait_entered.clear()
    got: dict = {}

    def waiter() -> None:
        try:
            got["res"] = lock.acquire(5.0)
        except ProcessLockError as exc:
            got["exc"] = exc
            got["owner"] = lock._owner
            got["ident"] = threading.get_ident()
            got["depth"] = lock.depth()
            got["finalized_at_failure"] = lock._finalized
            got["closed_at_failure"] = backend.closed
            # The injected failure is over: return the level this thread still
            # holds so the handle can finalise deterministically.
            backend.fail_signal_on = None
            lock.release()
            got["finalized_after_release"] = lock._finalized
            got["closed_after_release"] = backend.closed

    thread = threading.Thread(target=waiter)
    thread.start()
    try:
        # Deterministically block the waiter inside backend.wait first.
        assert backend.wait_entered.wait(5.0)
        # Main's own close-release is signal call #1; the waiter's hand-back of
        # the raced acquisition is call #2 and must fail.
        backend.fail_signal_on = 2
        lock.close()  # releases main's level; finalisation deferred behind waiter
        thread.join(10)
    finally:
        thread.join(10)

    assert isinstance(got.get("exc"), ProcessLockError)
    # The un-returned level is recorded against the thread that could not return
    # it, so kernel and Python ownership stay consistent.
    assert got["owner"] == got["ident"]
    assert got["depth"] == 1
    # Finalisation was never falsely reported while the kernel level was held.
    assert got["finalized_at_failure"] is False
    assert got["closed_at_failure"] is False
    assert lock._waiters == 0  # waiter accounting fully cleaned up
    # Releasing the recorded level finalises cleanly once.
    assert got["finalized_after_release"] is True
    assert got["closed_after_release"] is True


def test_finalization_not_reported_after_failed_kernel_release(
    gated_backend, tmp_path: Path
) -> None:
    """A requested close must not report a finalised handle on a failed release."""
    lock = DatabaseProcessLock(str(tmp_path / "no-false-finalize.db"))
    lock.acquire(0.0)
    backend = lock._backend
    backend.fail_signal = True

    with pytest.raises(ProcessLockError):
        lock.close()

    assert lock._closed is True  # the close was requested
    assert lock._finalized is False  # but the handle is still open
    assert backend.closed is False
    # Even the deferred-finalisation check must refuse while a level is owned.
    lock._maybe_finalize_locked()
    assert lock._finalized is False
    assert backend.closed is False


def test_stale_owner_depth_then_wait_object_0_resets_ownership(
    gated_backend, tmp_path: Path
) -> None:
    """J1-03: a fresh WAIT_OBJECT_0 grant must not inherit a foreign owner."""
    lock = DatabaseProcessLock(str(tmp_path / "stale.db"))
    lock.acquire(0.0)  # main owns the kernel level (recursion count 1)
    backend = lock._backend
    # The kernel level is lost *without* the abandoned flag (a failed/lost
    # release) while the Python bookkeeping is left naming a foreign thread.
    backend.forfeit()
    lock._owner = threading.get_ident() + 1  # a different, stale Python owner
    lock._depth = 1
    result: dict = {}

    def reacquire() -> None:
        res = lock.acquire(5.0)  # kernel is free -> WAIT_OBJECT_0, not abandoned
        result["res"] = res
        result["owner"] = lock._owner
        result["ident"] = threading.get_ident()
        result["depth"] = lock.depth()
        try:
            lock.release()  # only possible if the stale owner was overwritten
            result["released"] = True
        except ProcessLockOwnershipError as exc:  # pragma: no cover - the bug
            result["released"] = False
            result["exception"] = exc

    thread = threading.Thread(target=reacquire)
    thread.start()
    thread.join(10)

    assert result["res"].acquired is True
    assert result["res"].abandoned is False  # a plain WAIT_OBJECT_0 grant
    assert result["owner"] == result["ident"]  # stale owner replaced, not merged
    assert result["depth"] == 1  # not inherited as depth 2
    assert result["released"] is True  # and releases cleanly (no OwnershipError)
    assert lock.depth() == 0
    lock.close()


def test_normal_owner_close_returns_level_and_finalizes(
    gated_backend, tmp_path: Path
) -> None:
    """Baseline: the owning thread's close returns its level and finalises."""
    lock = DatabaseProcessLock(str(tmp_path / "owner-close.db"))
    lock.acquire(0.0)
    backend = lock._backend
    lock.close()
    assert lock.depth() == 0
    assert backend._owner is None
    assert lock._finalized is True
    assert backend.closed is True


def test_reentrant_close_returns_every_level_and_is_idempotent(
    gated_backend, tmp_path: Path
) -> None:
    """A re-entrant owner close returns every level, then finalises exactly once."""
    lock = DatabaseProcessLock(str(tmp_path / "reentrant-close.db"))
    lock.acquire(0.0)
    lock.acquire(0.0)
    lock.acquire(0.0)
    assert lock.depth() == 3
    backend = lock._backend

    lock.close()
    assert lock.depth() == 0
    assert backend._owner is None
    assert lock._finalized is True
    assert backend.closed is True

    lock.close()  # idempotent, and must not raise or double-close
    assert lock._finalized is True
    assert backend.closed is True


def test_non_owner_close_defers_and_preserves_ownership(
    gated_backend, tmp_path: Path
) -> None:
    """A close from a non-owning thread leaves state intact and defers."""
    lock = DatabaseProcessLock(str(tmp_path / "non-owner-close.db"))
    ready = threading.Event()
    may_release = threading.Event()

    def owner() -> None:
        lock.acquire(0.0)
        ready.set()
        may_release.wait(5.0)
        lock.release()

    thread = threading.Thread(target=owner)
    thread.start()
    try:
        assert ready.wait(5.0)
        backend = lock._backend
        lock.close()  # called from a thread that does NOT own the mutex
        assert lock.depth() == 1  # the owner's bookkeeping is not falsely cleared
        assert lock._finalized is False
        assert backend.closed is False
    finally:
        may_release.set()
        thread.join(10)

    assert lock.depth() == 0
    assert lock._finalized is True  # finalised once the owner released
    assert backend.closed is True


def test_timeout_cleans_up_waiter_count(gated_backend, tmp_path: Path) -> None:
    """A timed-out wait leaves no waiter behind and does not disturb the owner."""
    lock = DatabaseProcessLock(str(tmp_path / "waitcount.db"))
    lock.acquire(0.0)  # main owns the kernel mutex
    backend = lock._backend
    backend.wait_entered.clear()
    got: dict = {}

    def waiter() -> None:
        got["res"] = lock.acquire(0.15)  # times out against the live owner

    thread = threading.Thread(target=waiter)
    thread.start()
    assert backend.wait_entered.wait(5.0)  # waiter is inside backend.wait
    assert lock._waiters == 1  # counted while blocking
    thread.join(10)

    assert got["res"].acquired is False
    assert got["res"].abandoned is False
    assert lock._waiters == 0  # waiter accounting fully cleaned up
    assert lock.depth() == 1  # the owner was not disturbed

    lock.close()  # a later close finalises normally
    assert lock._finalized is True
    assert backend.closed is True
