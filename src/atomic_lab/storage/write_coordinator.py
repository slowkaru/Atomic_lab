"""Phase 6: centralized in-process write coordination.

Every database mutation in Atomic Lab funnels through a small, fixed set of
transaction entry points on :class:`~atomic_lab.storage.database.Database`:

* ``transaction()`` -- normal application writes on the shared GUI connection
  (every repository mutator, ``clear_all_data`` / ``clear_mistakes_data``).
* ``_explicit_transaction()`` -- migration/maintenance writes on the shared
  connection (``migrate``, ``_advance_migration_state``, coverage batches on the
  shared handle).
* ``_worker_transaction()`` -- writes on a worker-owned connection (coverage
  reconciliation, shadow-index build/verify/publish, ``_set_index_state``).
* Explorer's ``_backfill_transaction`` -- the resumable PGN backfill, either on
  a worker-owned connection or, for ``:memory:``, the shared handle.

This module puts a single in-process gate in front of all of them so that three
classes of operation can never race:

* **normal application writes** -- short, admission-gated transactions;
* **exclusive maintenance** -- the durable coverage reconciliation and the
  shadow-index build/verify/publish, which hold an exclusive *lease* for their
  whole run, draining existing writers and deferring new ones;
* **reset operations** -- ``clear_all_data`` / ``clear_mistakes_data``, which
  cancel cancellable maintenance, wait for maintenance and in-flight writers to
  finish, and then own the database exclusively while they run.

Scope
-----
This is deliberately an **in-process** coordinator: it serializes the threads of
one running application (the GUI thread, the import and maintenance workers, the
Explorer backfill). It does **not** coordinate a second process; cross-process
ownership (a Windows named mutex) is Phase 7.

Lock-acquisition order
----------------------
There is exactly one legal order, and every writer follows it::

    coordinator admission      (write_admission / maintenance_lease / reset_barrier)
        -> Database._lock       (the shared-connection re-entrant lock)
            -> SQLite write transaction (BEGIN IMMEDIATE / implicit commit)

Consequences enforced by construction:

* A thread acquires coordinator admission *before* it opens a SQLite write
  transaction, so it never waits for admission while holding a write lock.
* A thread takes ``Database._lock`` only *after* it holds admission, so a
  maintenance owner (which never takes a normal admission) can always take
  ``Database._lock`` without waiting behind a deferred writer.
* The maintenance owner and the reset owner are *privileged*: their own nested
  ``transaction()`` / ``_worker_transaction()`` calls reuse the exclusive lease
  instead of trying to acquire an incompatible second one, so no self-deadlock
  is possible.
* The coordinator only ever holds its internal condition lock for the duration
  of a state change, never across a long database operation, so a reset can
  request maintenance cancellation without ever blocking on the maintenance
  worker's lock.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Callable, Deque, Iterator


class WriteCoordinationError(RuntimeError):
    """Raised for an inconsistent or incompatible coordination request."""


class WriteCoordinationTimeout(WriteCoordinationError):
    """Raised when a bounded write admission is not granted before its deadline."""


class WriteQueueFull(WriteCoordinationError):
    """Raised when a bounded interactive write queue is already at capacity."""


class WriteCoordinator:
    """A re-entrant, thread-aware gate in front of every database write.

    One instance is owned by a :class:`~atomic_lab.storage.database.Database`.
    The gate is deliberately *not* fair/queued: SQLite's own ``BEGIN IMMEDIATE``
    and ``busy_timeout`` already bound contention, so the coordinator only has to
    guarantee mutual exclusion between the writer classes and that no thread
    waits for admission while holding a write transaction.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition(threading.Lock())
        # thread ident -> re-entrant depth of a *normal* write admission.
        # ``len(self._depth)`` is exactly the number of active application
        # writers, because a thread only ever appears once (its nested calls
        # borrow the outermost admission).
        self._depth: dict[int, int] = {}
        # thread ident -> re-entrant depth of a *privileged* admission (held
        # while the thread owns the maintenance lease or the reset barrier).
        self._privileged: dict[int, int] = {}
        # The single exclusive maintenance owner, and its cooperative cancel
        # handle, or ``None`` while no maintenance is running.
        self._maintenance_owner: int | None = None
        self._maintenance_depth = 0
        self._maintenance_cancel: threading.Event | None = None
        # The single exclusive reset owner, or ``None``.
        self._reset_owner: int | None = None
        # Monotonic counter advanced on every reset so a stale worker can tell
        # its snapshot predates a reset.
        self._reset_epoch = 0

    # ------------------------------------------------------------------ #
    # Introspection (also used by tests and diagnostics)
    # ------------------------------------------------------------------ #

    def active_writers(self) -> int:
        """Number of threads currently holding a normal write admission."""
        with self._condition:
            return len(self._depth)

    def maintenance_active(self) -> bool:
        """Whether exclusive maintenance currently owns the gate (non-blocking)."""
        with self._condition:
            return self._maintenance_owner is not None

    def reset_active(self) -> bool:
        """Whether a reset currently owns the gate (non-blocking)."""
        with self._condition:
            return self._reset_owner is not None

    def reset_epoch(self) -> int:
        """Monotonic reset counter; advanced when a reset takes the gate."""
        with self._condition:
            return self._reset_epoch

    def is_privileged(self, ident: int | None = None) -> bool:
        """Whether ``ident`` (default: the caller) may write without admission."""
        if ident is None:
            ident = threading.get_ident()
        with self._condition:
            if self._privileged.get(ident, 0) > 0:
                return True
            return ident == self._maintenance_owner or ident == self._reset_owner

    # ------------------------------------------------------------------ #
    # Normal application writes
    # ------------------------------------------------------------------ #

    def admit(self, timeout: float | None = None) -> bool:
        """Try to acquire a normal write admission.

        Re-entrant: a thread that already holds an admission (or is privileged
        because it owns the maintenance lease / reset barrier) succeeds
        immediately and never waits. Otherwise the call waits until no exclusive
        maintenance or reset owns the gate.

        ``timeout`` bounds the wait in seconds; ``None`` waits indefinitely.
        Returns ``True`` when admission was granted and ``False`` on timeout.
        The caller must pair a successful ``admit`` with exactly one
        :meth:`release`.
        """
        ident = threading.get_ident()
        with self._condition:
            # Privileged: inside maintenance / reset, or already privileged.
            if self._privileged.get(ident, 0) > 0:
                self._privileged[ident] += 1
                return True
            if ident == self._maintenance_owner or ident == self._reset_owner:
                self._privileged[ident] = 1
                return True
            # Re-entrant normal writer: borrow the outermost admission.
            if self._depth.get(ident, 0) > 0:
                self._depth[ident] += 1
                return True
            # A fresh normal writer: wait for the exclusive gate to clear.
            deadline = None if timeout is None else time.monotonic() + timeout
            while self._maintenance_owner is not None or self._reset_owner is not None:
                if deadline is None:
                    self._condition.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(remaining)
            self._depth[ident] = 1
            return True

    def release(self) -> None:
        """Release one level of write admission previously granted by :meth:`admit`."""
        ident = threading.get_ident()
        with self._condition:
            privileged = self._privileged.get(ident, 0)
            if privileged > 0:
                if privileged > 1:
                    self._privileged[ident] = privileged - 1
                else:
                    del self._privileged[ident]
                return
            depth = self._depth.get(ident, 0)
            if depth <= 0:
                raise WriteCoordinationError("release() called without a matching admit()")
            if depth > 1:
                self._depth[ident] = depth - 1
                return
            del self._depth[ident]
            self._condition.notify_all()

    @contextmanager
    def write_admission(self, timeout: float | None = None) -> Iterator[None]:
        """Context manager wrapping :meth:`admit` / :meth:`release`.

        Raises :class:`WriteCoordinationTimeout` when a bounded ``timeout``
        expires, so an interactive caller can surface a busy/retry response
        instead of blocking the GUI thread or silently dropping the write.
        """
        if not self.admit(timeout):
            raise WriteCoordinationTimeout(
                "timed out waiting for write admission; database maintenance is busy"
            )
        try:
            yield
        finally:
            self.release()

    # ------------------------------------------------------------------ #
    # Exclusive maintenance
    # ------------------------------------------------------------------ #

    @contextmanager
    def maintenance_lease(
        self, cancel_event: threading.Event | None = None
    ) -> Iterator[threading.Event]:
        """Take the exclusive maintenance lease for the duration of the block.

        Immediately blocks *new* application writers, then waits for the writers
        already in flight to drain, so the maintenance operation starts from a
        quiescent database. Yields a :class:`threading.Event` the operation must
        poll for cooperative cancellation; it is set by a reset request (or by
        the caller passing its own ``cancel_event``).

        Re-entrant for the same thread. Raises :class:`WriteCoordinationError` if
        the calling thread already holds a normal write admission, because
        waiting for the writers to drain would then wait on itself.
        """
        ident = threading.get_ident()
        with self._condition:
            if self._depth.get(ident, 0) > 0:
                raise WriteCoordinationError(
                    "cannot take the maintenance lease while holding a write admission"
                )
            if self._maintenance_owner == ident:
                self._maintenance_depth += 1
            else:
                while (
                    self._maintenance_owner is not None or self._reset_owner is not None
                ):
                    self._condition.wait()
                self._maintenance_owner = ident
                self._maintenance_depth = 1
                self._maintenance_cancel = (
                    cancel_event if cancel_event is not None else threading.Event()
                )
            # Drain the writers already in flight; new ones are now deferred
            # because ``_maintenance_owner`` is set.
            while self._depth:
                self._condition.wait()
            event = self._maintenance_cancel
        try:
            yield event
        finally:
            with self._condition:
                self._maintenance_depth -= 1
                if self._maintenance_depth <= 0 and self._maintenance_owner == ident:
                    self._maintenance_owner = None
                    self._maintenance_cancel = None
                    self._maintenance_depth = 0
                    self._condition.notify_all()

    def request_maintenance_cancel(self) -> bool:
        """Ask the running maintenance operation to stop (never blocks).

        Returns ``True`` if a maintenance lease was active and its cancel handle
        was signalled, ``False`` if nothing cancellable was running. The
        condition lock is only held for the field read, so this can be called
        from the GUI thread while the maintenance worker owns the lease.
        """
        with self._condition:
            cancel = self._maintenance_cancel
        if cancel is None:
            return False
        cancel.set()
        return True

    # ------------------------------------------------------------------ #
    # Reset operations
    # ------------------------------------------------------------------ #

    @contextmanager
    def reset_barrier(self) -> Iterator[None]:
        """Take the exclusive reset barrier for the duration of the block.

        Sequence: first signal cooperative cancellation to any running
        maintenance (without blocking on it), then block new writers and new
        maintenance, then wait for the running maintenance to release and for the
        in-flight writers to drain. The block then runs with the database
        exclusively owned, so a reset can never race coverage or index
        maintenance. The reset owner is privileged, so its own ``transaction()``
        calls proceed without re-acquiring admission.
        """
        ident = threading.get_ident()
        # 1. Cooperative cancellation first, before we take the condition lock
        #    for the wait, so a cancellable maintenance op is already stopping.
        self.request_maintenance_cancel()
        with self._condition:
            if self._depth.get(ident, 0) > 0:
                raise WriteCoordinationError(
                    "cannot start a reset while holding a write admission"
                )
            while self._reset_owner is not None:
                self._condition.wait()
            self._reset_owner = ident
            self._reset_epoch += 1
            # 2. Wait for the current maintenance lease and every in-flight
            #    writer to finish. New writers and maintenance are already
            #    blocked by ``_reset_owner``.
            while self._maintenance_owner is not None or self._depth:
                self._condition.wait()
            self._privileged[ident] = 1
        try:
            yield
        finally:
            with self._condition:
                self._privileged.pop(ident, None)
                if self._reset_owner == ident:
                    self._reset_owner = None
                    self._condition.notify_all()


class BoundedWriteQueue:
    """A small bounded FIFO of pending interactive write requests.

    Interactive (GUI-originated) writes must never block the main thread behind a
    long maintenance operation and must never be queued without bound. This queue
    holds at most ``capacity`` pending jobs: :meth:`submit` raises
    :class:`WriteQueueFull` once it is full (so the caller shows a busy/retry
    response instead of silently discarding the request), and draining runs each
    job under a bounded write admission.

    It is intentionally not a worker pool: the caller supplies the thread that
    drains it. Its purpose is to make the bounded, never-silently-dropped policy
    explicit and testable.
    """

    def __init__(self, coordinator: WriteCoordinator, *, capacity: int = 8) -> None:
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self._coordinator = coordinator
        self._capacity = capacity
        self._pending: Deque[Callable[[], object]] = deque()
        self._lock = threading.Lock()

    @property
    def capacity(self) -> int:
        return self._capacity

    def __len__(self) -> int:
        with self._lock:
            return len(self._pending)

    def submit(self, job: Callable[[], object]) -> None:
        """Enqueue ``job``; raise :class:`WriteQueueFull` when at capacity."""
        with self._lock:
            if len(self._pending) >= self._capacity:
                raise WriteQueueFull(
                    f"interactive write queue is full ({self._capacity} pending)"
                )
            self._pending.append(job)

    def run_next(self, *, timeout: float | None = None) -> object | None:
        """Pop and run one job under a bounded write admission.

        Returns the job's result, or ``None`` when the queue is empty. Raises
        :class:`WriteCoordinationTimeout` when admission is not granted before
        ``timeout`` -- the popped job is re-queued at the front so it is never
        silently lost.
        """
        with self._lock:
            if not self._pending:
                return None
            job = self._pending.popleft()
        try:
            with self._coordinator.write_admission(timeout):
                return job()
        except WriteCoordinationTimeout:
            # Re-queue at the front so a later drain can still run it: a busy
            # database defers the request, it never silently discards it.
            with self._lock:
                self._pending.appendleft(job)
            return None

    def drain(self, *, timeout: float | None = None) -> int:
        """Run every queued job, stopping early if admission is refused."""
        completed = 0
        while True:
            with self._lock:
                if not self._pending:
                    return completed
            before = len(self)
            self.run_next(timeout=timeout)
            if len(self) == before:
                # Admission was refused; leave the rest queued for a later drain.
                return completed
            completed += 1
