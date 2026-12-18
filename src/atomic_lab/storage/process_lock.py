"""Phase 7: cross-process database ownership.

:class:`~atomic_lab.storage.write_coordinator.WriteCoordinator` serializes the
threads of *one* running application. Two Atomic Lab instances - two operating
system processes - each have their own coordinator and would therefore happily
write the same SQLite file at the same time. This module supplies the missing
boundary: a single, named, cross-process lock keyed by the canonical database
path so that every process that opens the same database contends for the same
kernel object.

Design
------
A **Windows named mutex** is used, created with ``CreateMutexW`` in the
``Local\\`` namespace, which is the correct scope for several processes running
in the same user session (``Global\\`` would cross sessions and is not needed).

* The name is derived deterministically from the canonical, normalized database
  path with a collision-resistant hash (SHA-256), so every instance that opens
  the same file derives the same name, and two different files get independent
  mutexes.
* The OS mutex is authoritative. Ownership is granted and released by the
  kernel, so a crashed owner does not leave the lock stuck: the kernel marks the
  mutex *abandoned* and the next waiter is told ``WAIT_ABANDONED``. That signal
  - and nothing else - is the authority that a previous owner died while
  holding the lock (see the Phase 7 recovery path on
  :class:`~atomic_lab.storage.database.Database`).
* Admission and release are **thread-affine**: a Windows mutex is owned by the
  thread that waited on it, so :class:`DatabaseProcessLock` performs its
  ``WaitForSingleObject`` and ``ReleaseMutex`` on the calling thread and tracks
  the owning thread (and re-entrant depth) so a wrong-thread release is refused
  with a clear error rather than corrupting the OS state. Re-entrant acquisition
  by the same thread is supported (the kernel increments the recursion count).

The module deliberately avoids a lock *file*: a file cannot be released by the
kernel when a process dies, so a stale-owner recovery protocol would have to be
invented and proven safe. The named mutex gets that behaviour from the OS for
free.

Portability
-----------
Atomic Lab is a Windows desktop application. On non-Windows platforms the module
falls back to an **in-process** lock keyed by the same name so imports and unit
tests keep working; that fallback does not coordinate separate processes and is
reported as such (:attr:`DatabaseProcessLock.cross_process` is ``False``). Real
cross-process behaviour is only provided on Windows.
"""

from __future__ import annotations

import hashlib
import os
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Optional

__all__ = [
    "ProcessLockError",
    "ProcessLockTimeout",
    "ProcessLockOwnershipError",
    "ProcessLockReleaseError",
    "AcquireResult",
    "canonical_database_path",
    "mutex_name_for",
    "DatabaseProcessLock",
    "MUTEX_NAMESPACE",
]

#: Windows namespace for several processes in the same user session. ``Local``
#: is per-session; ``Global`` would be visible across sessions and is not wanted.
MUTEX_NAMESPACE = "Local"

#: Human-readable prefix so the mutex is identifiable in tools such as
#: ``WinObj`` or Process Explorer.
_MUTEX_PREFIX = "AtomicLab"

_IS_WINDOWS = sys.platform == "win32"

# ``WaitForSingleObject`` results.
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF
_INFINITE = 0xFFFFFFFF


class ProcessLockError(RuntimeError):
    """Raised when the cross-process lock cannot be created or used."""


class ProcessLockTimeout(ProcessLockError):
    """Raised when a bounded acquisition is not granted before its deadline."""


class ProcessLockOwnershipError(ProcessLockError):
    """Raised when a thread releases (or checks) a lock it does not own."""


class ProcessLockReleaseError(ProcessLockError):
    """Raised when the cross-process mutex could not be released.

    Deliberately distinct from a failure *inside* the protected operation, and
    from a failure to *acquire*. ``operation_completed`` records whether the lock
    context's body ran to completion (``True``) or raised (``False``).

    ``transaction_committed`` is **not** set by the generic lock context: a lock
    context can only report that its *body* finished, never that a database
    transaction committed. Only the database transaction layer, after a
    successful ``COMMIT``, sets it (``True``). A caller must never blindly retry
    an operation whose ``transaction_committed`` is ``True`` - the write is
    already durable.
    """

    def __init__(
        self,
        message: str,
        *,
        operation_completed: bool,
        transaction_committed: bool = False,
    ) -> None:
        super().__init__(message)
        self.operation_completed = operation_completed
        self.transaction_committed = transaction_committed


@dataclass(frozen=True)
class AcquireResult:
    """Outcome of an acquisition attempt.

    ``acquired`` is whether this thread now owns (one level of) the lock.
    ``abandoned`` is True only when ownership was granted because the previous
    owner terminated without releasing - the authoritative crashed-owner signal.
    """

    acquired: bool
    abandoned: bool = False


def _attach_release_failure(primary: BaseException, release_error: BaseException) -> None:
    """Record a mutex-release failure as *secondary* diagnostics on ``primary``.

    Used when the lock body already raised: the body's exception is the primary
    failure and must never be replaced, but the release failure is real and must
    never be silently swallowed. ``add_note`` exists from Python 3.11; the guard
    keeps this harmless on older interpreters.
    """
    note = (
        "additionally, releasing the cross-process database mutex failed with "
        f"{type(release_error).__name__}: {release_error}; OS mutex ownership may "
        "be inconsistent and the mutex may still be held"
    )
    add_note = getattr(primary, "add_note", None)
    if add_note is not None:
        add_note(note)


# --------------------------------------------------------------------------- #
# Name derivation
# --------------------------------------------------------------------------- #

def canonical_database_path(path: "str | os.PathLike[str]") -> str:
    """Return the canonical, normalized identity of a database file.

    Resolves the path to an absolute, symlink-free form and normalizes case on
    Windows, so ``C:\\Data\\Atomic.db``, ``c:/data/ATOMIC.DB`` and a relative
    path that resolves to the same file all produce the same identity.
    """
    raw = os.fspath(path)
    if raw == ":memory:":
        raise ProcessLockError(
            "an in-memory database has no cross-process identity"
        )
    real = os.path.realpath(os.path.abspath(raw))
    return os.path.normcase(real)


def mutex_name_for(path: "str | os.PathLike[str]") -> str:
    """Derive the deterministic kernel-mutex name for a database path.

    The canonical path is hashed with SHA-256, which is collision-resistant and
    yields a fixed-length, name-safe token, so different databases never share a
    mutex and every instance of the same database agrees on the name.
    """
    canonical = canonical_database_path(path)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{MUTEX_NAMESPACE}\\{_MUTEX_PREFIX}-{digest}"


def _to_millis(timeout: Optional[float]) -> int:
    """Convert a timeout in seconds to ``WaitForSingleObject`` milliseconds."""
    if timeout is None:
        return _INFINITE
    if timeout < 0:
        raise ValueError("timeout must be non-negative or None")
    if timeout == 0:
        return 0
    millis = int(timeout * 1000.0)
    if millis <= 0:
        # A tiny positive timeout must not collapse to a non-blocking probe.
        millis = 1
    if millis >= _INFINITE:
        millis = _INFINITE - 1
    return millis


# --------------------------------------------------------------------------- #
# Backends (raw OS wait/signal; ownership bookkeeping lives in the facade)
# --------------------------------------------------------------------------- #

class _WindowsMutexBackend:
    """A raw handle to a named Windows mutex."""

    def __init__(self, name: str) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        self._kernel32.CreateMutexW.restype = wintypes.HANDLE
        self._kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._kernel32.WaitForSingleObject.restype = wintypes.DWORD
        self._kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        self._kernel32.ReleaseMutex.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL

        self._name = name
        # ``initial_owner=False``: create the object without owning it. A second
        # process opening the same name gets a handle to the same kernel object.
        handle = self._kernel32.CreateMutexW(None, False, name)
        if not handle:
            raise ProcessLockError(
                f"CreateMutexW failed for {name!r}: {self._error()}"
            )
        self._handle = handle

    def _error(self) -> str:
        code = self._ctypes.get_last_error()
        try:
            message = self._ctypes.FormatError(code).strip()
        except Exception:  # pragma: no cover - defensive
            message = ""
        detail = f": {message}" if message else ""
        return f"Windows error {code}{detail}"

    def wait(self, timeout: Optional[float]) -> AcquireResult:
        result = self._kernel32.WaitForSingleObject(self._handle, _to_millis(timeout))
        if result == _WAIT_FAILED:
            raise ProcessLockError(
                f"WaitForSingleObject failed for {self._name!r}: {self._error()}"
            )
        if result == _WAIT_TIMEOUT:
            return AcquireResult(acquired=False)
        if result == _WAIT_ABANDONED:
            # The previous owner died without releasing: the kernel hands us
            # ownership and flags the abnormal release.
            return AcquireResult(acquired=True, abandoned=True)
        if result == _WAIT_OBJECT_0:
            return AcquireResult(acquired=True)
        raise ProcessLockError(  # pragma: no cover - defensive
            f"unexpected WaitForSingleObject result {result:#010x} for {self._name!r}"
        )

    def signal(self) -> None:
        if not self._kernel32.ReleaseMutex(self._handle):
            raise ProcessLockError(
                f"ReleaseMutex failed for {self._name!r}: {self._error()}"
            )

    def close(self) -> None:
        handle = self._handle
        if handle:
            self._handle = None
            self._kernel32.CloseHandle(handle)


class _InProcessMutexBackend:
    """Non-Windows fallback: an in-process recursive lock keyed by name.

    It preserves recursion and mutual exclusion *within one process* so the
    application and unit tests keep working, but it cannot coordinate separate
    processes. It never reports an abandoned acquisition.
    """

    _registry: "dict[str, threading.RLock]" = {}
    _registry_guard = threading.Lock()

    def __init__(self, name: str) -> None:
        self._name = name
        with _InProcessMutexBackend._registry_guard:
            self._lock = _InProcessMutexBackend._registry.setdefault(
                name, threading.RLock()
            )
        self._closed = False

    def wait(self, timeout: Optional[float]) -> AcquireResult:
        if timeout is None:
            self._lock.acquire()
        else:
            # RLock.acquire accepts a bounded timeout in seconds; 0 is a
            # non-blocking probe. It is not perfectly precise but is adequate for
            # the fallback, which never backs a real cross-process test.
            acquired = self._lock.acquire(timeout=timeout)
            if not acquired:
                return AcquireResult(acquired=False)
        return AcquireResult(acquired=True)

    def signal(self) -> None:
        try:
            self._lock.release()
        except RuntimeError as exc:  # released by a non-owner
            raise ProcessLockError(
                f"fallback lock release failed for {self._name!r}: {exc}"
            ) from exc

    def close(self) -> None:
        self._closed = True

    def owned_by_current_thread(self) -> bool:
        return bool(getattr(self._lock, "_is_owned", lambda: False)())


def _make_backend(name: str):
    if _IS_WINDOWS:
        return _WindowsMutexBackend(name)
    return _InProcessMutexBackend(name)


# --------------------------------------------------------------------------- #
# Public facade
# --------------------------------------------------------------------------- #

class DatabaseProcessLock:
    """Thread-affine, re-entrant, cross-process lock for one database file.

    One instance owns one kernel-mutex handle. Any thread of the process may
    :meth:`acquire` it, but only the acquiring thread may :meth:`release` it -
    a Windows mutex is thread-affine and releasing it from another thread would
    raise the mutex's ownership elsewhere. The facade therefore tracks the
    owning thread and the re-entrant depth and refuses a wrong-thread release
    with :class:`ProcessLockOwnershipError`.

    The OS handle is created lazily on first use and closed by :meth:`close`, so
    a read-only or short-lived :class:`~atomic_lab.storage.database.Database`
    never pays for a kernel object it does not need.

    The kernel mutex and the ``_owner``/``_depth`` bookkeeping must never
    disagree. :meth:`release` therefore performs ownership validation, the
    kernel ``ReleaseMutex`` and the ``_owner``/``_depth`` update as one atomic
    step while ``_guard`` is held, so the thread that wins the kernel mutex the
    instant it is freed cannot observe the *previous* owner's stale depth (the
    ALPHA-12 handoff race). :meth:`acquire` keeps its blocking kernel wait
    *outside* ``_guard`` - and counts itself as an active waiter - so a wait can
    never stall bookkeeping, and :meth:`close` never closes the raw handle
    underneath a thread that is still waiting on it.
    """

    def __init__(self, path: "str | os.PathLike[str]", *, name: Optional[str] = None) -> None:
        self._path = os.fspath(path)
        self._name = name if name is not None else mutex_name_for(path)
        self._backend = None
        self._owner: Optional[int] = None
        self._depth = 0
        # Number of threads currently inside ``backend.wait()``. The blocking
        # wait runs outside ``_guard`` (so it can never stall another thread's
        # bookkeeping), but the raw handle must not be closed underneath it, so
        # this count defers :meth:`close` until the last waiter returns.
        self._waiters = 0
        # ``_closed`` is the *request* to close (it rejects new acquisitions);
        # ``_finalized`` records that the OS handle has actually been released.
        # They differ while a wait is in flight or another thread still owns the
        # mutex - ``close`` finishes the job once that is safe.
        self._closed = False
        self._finalized = False
        # Guards name->backend creation, the owner/depth bookkeeping and the
        # lifecycle flags. It is only ever held for the duration of a short
        # state change (including the non-blocking kernel release/signal), never
        # across a blocking wait.
        self._guard = threading.Lock()

    # -- introspection ----------------------------------------------------- #

    @property
    def name(self) -> str:
        """The deterministic kernel-mutex name this lock uses."""
        return self._name

    @property
    def path(self) -> str:
        """The database path this lock was derived from."""
        return self._path

    @property
    def cross_process(self) -> bool:
        """Whether this lock actually coordinates separate OS processes."""
        return _IS_WINDOWS

    def is_owned_by_current_thread(self) -> bool:
        with self._guard:
            return self._depth > 0 and self._owner == threading.get_ident()

    def depth(self) -> int:
        """Current re-entrant acquisition depth for the owning thread."""
        with self._guard:
            return self._depth

    # -- acquisition ------------------------------------------------------- #

    def _backend_or_create(self):
        if self._backend is None:
            self._backend = _make_backend(self._name)
        return self._backend

    def _record_grant_locked(self, ident: int, result: AcquireResult) -> None:
        """Record a granted kernel acquisition against ``ident`` (caller holds ``_guard``).

        A brand-new owner, a kernel ``WAIT_ABANDONED`` recovery, or a fresh
        acquisition that must not inherit stale bookkeeping left by a *different*
        Python thread (J1-03) becomes the single, depth-one owner; a re-entrant
        acquisition by the thread already recorded simply bumps the depth. Kept
        as an overridable seam so a test can reconstruct the pre-fix rule.
        """
        if result.abandoned or self._depth == 0 or self._owner != ident:
            self._owner = ident
            self._depth = 1
        else:
            self._depth += 1

    def acquire(self, timeout: Optional[float] = None) -> AcquireResult:
        """Acquire one level of the lock, waiting at most ``timeout`` seconds.

        ``timeout`` of ``None`` waits indefinitely, ``0`` is a non-blocking
        probe. Re-entrant acquisition by the thread that already owns it
        succeeds immediately. Returns an :class:`AcquireResult`; it never raises
        on a mere timeout.

        The blocking kernel wait runs *outside* ``_guard`` so one thread's wait
        can never stall another thread's bookkeeping. For that window the caller
        is counted as an active waiter, so :meth:`close` never closes the raw
        handle underneath it. The bookkeeping is then synchronised under
        ``_guard``: a fresh owner (or a kernel ``WAIT_ABANDONED`` recovery, whose
        previous bookkeeping is stale) is recorded as the single owner, and a
        re-entrant acquisition only bumps the depth.
        """
        with self._guard:
            if self._closed:
                raise ProcessLockError("this process lock has been closed")
            backend = self._backend_or_create()
            self._waiters += 1
        try:
            result = backend.wait(timeout)
        except BaseException:
            # The wait itself failed (e.g. WAIT_FAILED): stop being a waiter.
            with self._guard:
                self._waiters -= 1
                self._maybe_finalize_locked()
            raise
        ident = threading.get_ident()
        with self._guard:
            self._waiters -= 1
            if not result.acquired:
                self._maybe_finalize_locked()
                return result
            if self._closed:
                # ``close`` raced this wait. The handle is being torn down, so
                # never keep Python ownership on the success path: give the
                # kernel level straight back and report the acquisition as not
                # granted, letting the teardown finalise. If that release fails
                # the level was *not* safely returned, so record it against this
                # thread (keeping kernel and Python ownership consistent) and let
                # the failure surface instead of finalising the handle underneath
                # a mutex this thread still owns (J1-02).
                try:
                    backend.signal()
                except ProcessLockError:
                    self._owner = ident
                    self._depth = 1
                    raise
                self._maybe_finalize_locked()
                return AcquireResult(acquired=False)
            self._record_grant_locked(ident, result)
            self._maybe_finalize_locked()
        return result

    def try_acquire(self) -> AcquireResult:
        """Non-blocking acquisition attempt."""
        return self.acquire(0)

    def release(self) -> None:
        """Release one level of the lock; must run on the owning thread.

        Ownership validation, the kernel ``ReleaseMutex`` and the
        ``_owner``/``_depth`` update form a single atomic step performed while
        ``_guard`` is held. This is the ALPHA-12 fix: without it a thread could
        win the kernel mutex the moment it was freed and read the departing
        owner's stale ``_depth``/``_owner`` before the bookkeeping caught up,
        leaving kernel and Python ownership permanently out of step.

        If the kernel release fails, :class:`ProcessLockError` propagates and the
        bookkeeping is deliberately left untouched - the depth is not decremented
        and the owner is not cleared on a release that did not happen.
        """
        ident = threading.get_ident()
        with self._guard:
            if self._depth == 0 or self._owner != ident:
                raise ProcessLockOwnershipError(
                    "the calling thread does not own this database mutex "
                    "(Windows mutex ownership is thread-affine)"
                )
            backend = self._backend
            assert backend is not None  # an owned lock always has a backend
            # One synchronised handoff: validate -> kernel release -> bookkeeping.
            backend.signal()
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
            self._maybe_finalize_locked()

    @contextmanager
    def hold(self, timeout: Optional[float] = None) -> Iterator[AcquireResult]:
        """Context manager: acquire (bounded) and release on the same thread.

        Raises :class:`ProcessLockTimeout` when a bounded ``timeout`` expires,
        so an interactive caller can surface a busy/retry response instead of
        silently dropping the operation.

        Exception semantics on a *release* failure (Phase 10K.1 / ALPHA-10K-03):
        a mutex-release failure must never replace the body's own exception and
        must never be silently swallowed. If the body raised, that exception stays
        primary and the release failure is attached to it as secondary
        diagnostics. If the body completed, a :class:`ProcessLockReleaseError` is
        raised with ``operation_completed=True`` and ``transaction_committed``
        left ``False`` - a lock context may report that its *body* finished, but
        only the transaction layer may claim a COMMIT. Nothing is ever retried
        here.
        """
        result = self.acquire(timeout)
        if not result.acquired:
            raise ProcessLockTimeout(
                f"timed out after {timeout}s acquiring the database lock for "
                f"{self._path!r}; another Atomic Lab process is writing"
            )
        body_error: Optional[BaseException] = None
        try:
            yield result
        except BaseException as exc:
            body_error = exc
            raise
        finally:
            self._release_on_exit(body_error)

    def _release_on_exit(self, body_error: Optional[BaseException]) -> None:
        """Release the mutex, preserving any active body exception as primary.

        Shared by :meth:`hold` and :meth:`__exit__`. A bare ``release()`` in a
        ``finally`` could otherwise replace the operation's real failure (or make
        a completed operation look failed) - the ALPHA-10K-03 defect.
        """
        try:
            self.release()
        except BaseException as release_error:  # noqa: BLE001 - re-raised or attached
            if body_error is not None:
                # The body already failed: keep its exception primary and record
                # the release failure as secondary diagnostics.
                _attach_release_failure(body_error, release_error)
                return
            # Body completed but the kernel release failed. Decrement depth from
            # Python's perspective so nested ownership accounting stays balanced
            # (the inner level is given up even though the kernel release did not
            # happen). The kernel/Python mismatch is reported via
            # ProcessLockReleaseError; callers must not trust the lock after this.
            with self._guard:
                if self._depth > 0:
                    self._depth -= 1
                    if self._depth == 0:
                        self._owner = None
            raise ProcessLockReleaseError(
                f"the database operation completed but releasing the "
                f"cross-process mutex for {self._path!r} failed "
                f"({type(release_error).__name__}: {release_error}); the operation "
                "must not be blindly retried - verify the database state and "
                "recover ownership before proceeding",
                operation_completed=True,
                transaction_committed=False,
            ) from release_error

    def __enter__(self) -> AcquireResult:
        result = self.acquire(None)
        if not result.acquired:  # pragma: no cover - unbounded wait cannot time out
            raise ProcessLockTimeout(f"failed to acquire the database lock for {self._path!r}")
        return result

    def __exit__(self, exc_type, exc, traceback) -> bool:
        # ``exc`` is the body's exception (None when the body completed). Preserve
        # it as primary and never replace it with a release failure
        # (ALPHA-10K-03).
        self._release_on_exit(exc)
        return False

    # -- lifecycle --------------------------------------------------------- #

    def _finalize_locked(self) -> None:
        """Close the raw OS handle. Caller holds ``_guard`` and has verified safety."""
        backend = self._backend
        self._backend = None
        self._finalized = True
        if backend is not None:
            backend.close()

    def _maybe_finalize_locked(self) -> None:
        """Complete a pending :meth:`close` as soon as it is safe to do so.

        Safe means: a close was requested, this facade owns no level of the
        mutex, and no thread is still inside a backend wait. Called under
        ``_guard`` from every point that can change one of those conditions
        (acquire, release and close), so the handle is closed exactly once, by
        whichever thread completes the last outstanding operation.
        """
        if not self._closed or self._finalized:
            return
        if self._depth > 0 or self._waiters > 0:
            return
        self._finalize_locked()

    def close(self) -> None:
        """Close the OS handle once it is safe; never underneath a live user.

        Idempotent, and safe to call from any thread. Closing is a *request*
        recorded under ``_guard``: new acquisitions are refused immediately, but
        the raw handle is released only when this facade owns no level of the
        mutex **and** no thread is inside a blocking kernel wait. A waiter holds
        the raw handle outside ``_guard``, so ``CloseHandle`` underneath it would
        be undefined; a wait that is in flight, or an owner on another thread, is
        therefore *deferred* and finished later by whichever thread completes the
        outstanding operation (see :meth:`_maybe_finalize_locked`).

        If the calling thread itself owns the lock it is released first (a
        Windows mutex is thread-affine, so only that thread may release it); if
        another thread owns it, the bookkeeping is left untouched rather than
        falsely cleared and the handle stays open until that thread releases.

        A failed kernel release is never swallowed: it propagates, the levels
        that were *not* returned stay owned (so ``_owner``/``_depth`` keep
        matching the kernel), and the handle is not finalised while the kernel
        still holds it. The close can then be retried, or the remaining levels
        returned with :meth:`release`.
        """
        with self._guard:
            # Record the close request. This is idempotent: a repeated close
            # still tries to return any level a failed first attempt left owned,
            # then finalises exactly once.
            self._closed = True
            backend = self._backend
            if (
                backend is not None
                and self._depth
                and self._owner == threading.get_ident()
            ):
                # Return our own outstanding levels as part of the handoff. One
                # successful kernel release drops one depth level; a failed
                # release propagates and leaves the remaining levels owned - the
                # owner and depth are never cleared for a release that did not
                # happen, and the handle is not finalised while the kernel still
                # holds it (J1-01).
                while self._depth > 0:
                    backend.signal()
                    self._depth -= 1
                self._owner = None
            self._maybe_finalize_locked()

    def __del__(self) -> None:  # pragma: no cover - best effort at GC
        try:
            self.close()
        except Exception:
            pass
