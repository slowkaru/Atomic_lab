"""Phase 7: cross-process database ownership.

Unlike the Phase 6 in-process tests, these exercise the Windows **named mutex**
against *real* second processes: every cross-process scenario starts an actual
``python`` child that opens the same disposable database (or the same
``DatabaseProcessLock``) and reports back over stdout. Nothing here mocks the OS
lock - the kernel is the authority under test.

The single cooperative primitive is ``DatabaseProcessLock`` (module
``atomic_lab.storage.process_lock``); the ``Database`` integration adds it to
every write entry point in the mandated order (coordinator admission ->
cross-process mutex -> ``Database._lock`` -> SQLite ``BEGIN IMMEDIATE``).

Coverage (Phase 7 brief section 9):

* mutex name derivation and different-path isolation;
* same-database mutual exclusion, nested acquisition and thread ownership;
* abandoned-mutex recovery and process termination while owning the mutex;
* competing migrations, competing maintenance workers, reset vs. maintenance;
* normal write serialization, bounded timeouts and GUI non-blocking behaviour;
* external SQLite writer contention and handle cleanup after exceptions.

The true cross-process tests are skipped on non-Windows platforms, where the
module deliberately falls back to an in-process lock (see ``process_lock``).
"""

from __future__ import annotations

import inspect
import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from atomic_lab.storage.database import (
    CROSS_PROCESS_WRITE_TIMEOUT,
    INTERACTIVE_CROSS_PROCESS_WRITE_TIMEOUT,
    MIGRATION_STATES,
    Database,
    DatabaseBusyError,
)
from atomic_lab.storage.process_lock import (
    AcquireResult,
    DatabaseProcessLock,
    ProcessLockError,
    ProcessLockOwnershipError,
    ProcessLockTimeout,
    canonical_database_path,
    mutex_name_for,
)
from atomic_lab.storage.repositories import ImportRepository

_WINDOWS = sys.platform == "win32"
_requires_windows = pytest.mark.skipif(
    not _WINDOWS, reason="real cross-process mutex ownership requires Windows"
)

#: Source root so a child process can import ``atomic_lab`` without pytest.
_SRC = Path(__file__).resolve().parents[2] / "src"


# --------------------------------------------------------------------------- #
# Child driver: one self-contained script, one JSON command per process
# --------------------------------------------------------------------------- #

_CHILD_SCRIPT = r"""
import json, os, sqlite3, sys, time

def emit(*parts):
    sys.stdout.write(" ".join(str(p) for p in parts) + "\n")
    sys.stdout.flush()

def hold(flag, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if flag and os.path.exists(flag):
            return
        time.sleep(0.02)

def main():
    spec = json.loads(sys.argv[1])
    cmd = spec["cmd"]
    path = spec.get("db")

    from atomic_lab.storage.process_lock import DatabaseProcessLock, mutex_name_for

    if cmd == "name":
        emit("NAME", mutex_name_for(path))
        return

    if cmd in ("hold", "kill_hold"):
        lock = DatabaseProcessLock(path)
        result = lock.acquire(spec.get("timeout"))
        emit("ACQUIRED", int(result.acquired), int(result.abandoned))
        if not result.acquired:
            return
        emit("READY")
        if cmd == "hold":
            hold(spec.get("release_flag"), spec.get("hold_seconds", 30))
            lock.release()
            emit("RELEASED")
        else:
            time.sleep(spec.get("hold_seconds", 60))
        return

    if cmd in ("acquire", "try"):
        lock = DatabaseProcessLock(path)
        result = lock.try_acquire() if cmd == "try" else lock.acquire(spec.get("timeout"))
        emit("RESULT", int(result.acquired), int(result.abandoned))
        if result.acquired:
            lock.release()
        return

    from atomic_lab.storage.database import Database

    if cmd == "db_migrate":
        db = Database(path)
        emit("READY")
        hold(spec.get("start_flag"), spec.get("wait_seconds", 30))
        db.migrate()
        state = db.connection.execute(
            "SELECT state FROM migration_maintenance WHERE id = 1"
        ).fetchone()[0]
        emit("STATE", state)
        db.close()
        return

    if cmd == "db_write":
        db = Database(path)
        emit("READY")
        hold(spec.get("start_flag"), spec.get("wait_seconds", 30))
        count = spec.get("count", 10)
        for index in range(count):
            with db.transaction() as connection:
                connection.execute(
                    "INSERT INTO coord_t(value) VALUES(?)",
                    (f"{os.getpid()}-{index}",),
                )
        emit("DONE", count)
        db.close()
        return

    if cmd in ("db_maintenance", "db_maintenance_kill"):
        db = Database(path)
        with db.maintenance_ownership() as cancel:
            emit("READY")
            if cmd == "db_maintenance":
                deadline = time.monotonic() + spec.get("hold_seconds", 30)
                while time.monotonic() < deadline and not cancel.is_set():
                    time.sleep(0.02)
            else:
                time.sleep(spec.get("hold_seconds", 60))
        emit("DONE")
        db.close()
        return

    if cmd == "db_reset":
        db = Database(path)
        emit("READY")
        db.clear_all_data()
        emit("DONE")
        db.close()
        return

    if cmd == "db_recover_probe":
        db = Database(path)
        # The first acquisition in this fresh process creates the named mutex
        # (a crashed owner that held the only handle left no kernel object). The
        # result therefore reports whether ownership was abandoned (0x80) or a
        # brand-new object was granted (WAIT_OBJECT_0) -- in the latter case the
        # durable state, not the OS signal, is the only crash evidence.
        result = db.process_lock.acquire(spec.get("timeout", 5.0))
        emit("ACQUIRED", int(result.acquired), int(result.abandoned))
        if not result.acquired:
            db.close()
            return
        db.process_lock.release()
        # Entering maintenance ownership runs the durable-state recovery.
        with db.maintenance_ownership():
            row = db.connection.execute(
                "SELECT state, owner, attempts FROM migration_maintenance WHERE id = 1"
            ).fetchone()
            emit("ROW", row[0], row[1] or "-", row[2])
        after = db.connection.execute(
            "SELECT owner FROM migration_maintenance WHERE id = 1"
        ).fetchone()
        emit("OWNER_AFTER", after[0] or "-")
        db.close()
        return

    if cmd == "raw_hold":
        connection = sqlite3.connect(path, timeout=5.0)
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT INTO coord_t(value) VALUES('external')")
        emit("READY")
        hold(spec.get("release_flag"), spec.get("hold_seconds", 30))
        connection.commit()
        connection.close()
        emit("DONE")
        return

    raise SystemExit("unknown cmd: " + cmd)

main()
"""

_EOF = object()


class Child:
    """A running second Atomic Lab process driving ``_CHILD_SCRIPT``."""

    def __init__(self, spec: dict) -> None:
        self.spec = spec
        env = os.environ.copy()
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(_SRC) + (os.pathsep + existing if existing else "")
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _CHILD_SCRIPT, json.dumps(spec)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self._lines: "queue.Queue[object]" = queue.Queue()
        self._seen: list[str] = []
        self._stderr: list[str] = []
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    # -- output plumbing --------------------------------------------------- #

    def _pump_stdout(self) -> None:
        try:
            for line in self.proc.stdout:
                self._lines.put(line.rstrip("\r\n"))
        finally:
            self._lines.put(_EOF)

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self._stderr.append(line.rstrip("\r\n"))

    def _fail(self, message: str) -> None:
        raise AssertionError(
            f"{message}\n  returncode={self.proc.poll()}"
            f"\n  seen={self._seen!r}\n  stderr={self._stderr!r}"
        )

    def expect(self, prefix: str, timeout: float = 20.0) -> str:
        """Block until a stdout line starts with ``prefix``; return that line."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._fail(f"timed out waiting for a line starting with {prefix!r}")
            try:
                line = self._lines.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if line is _EOF:
                self._lines.put(_EOF)
                self._fail(f"child exited before emitting {prefix!r}")
            self._seen.append(line)  # type: ignore[arg-type]
            if line.startswith(prefix):  # type: ignore[union-attr]
                return line  # type: ignore[return-value]

    def poll(self, prefix: str, timeout: float) -> bool:
        """Return True if a matching line arrives within ``timeout`` seconds."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                line = self._lines.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                continue
            if line is _EOF:
                self._lines.put(_EOF)
                return False
            self._seen.append(line)  # type: ignore[arg-type]
            if line.startswith(prefix):  # type: ignore[union-attr]
                return True

    # -- lifecycle --------------------------------------------------------- #

    def release(self) -> None:
        flag = self.spec.get("release_flag")
        assert flag, "this child has no release flag"
        Path(flag).write_text("go", encoding="utf-8")

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass

    def wait(self, timeout: float = 20.0) -> int:
        return self.proc.wait(timeout=timeout)

    @property
    def returncode(self) -> "int | None":
        return self.proc.poll()


@pytest.fixture
def start_child():
    """Spawn child processes and guarantee they are terminated at teardown."""
    started: list[Child] = []

    def _start(spec: dict) -> Child:
        child = Child(spec)
        started.append(child)
        return child

    yield _start
    for child in started:
        child.kill()


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #

def _migrated(tmp_path: Path, name: str, *, coord_table: bool = True) -> Database:
    database = Database(str(tmp_path / name))
    database.migrate()
    if coord_table:
        with database.transaction() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS coord_t(id INTEGER PRIMARY KEY, value TEXT)"
            )
    return database


def _count(database: Database, table: str) -> int:
    with database.read_connection() as reader:
        return int(reader.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


# =========================================================================== #
# 1. Mutex name derivation
# =========================================================================== #

def test_mutex_name_is_deterministic_and_path_specific(tmp_path: Path) -> None:
    a = str(tmp_path / "Atomic.db")
    b = str(tmp_path / "Other.db")

    assert mutex_name_for(a) == mutex_name_for(a)  # stable
    assert mutex_name_for(a) != mutex_name_for(b)  # independent per file
    assert mutex_name_for(a).startswith("Local\\AtomicLab-")


def test_canonical_path_normalizes_spelling(tmp_path: Path) -> None:
    a = tmp_path / "Atomic.db"
    a.write_bytes(b"")
    spellings = [
        str(a),
        os.path.join(str(tmp_path), ".", "Atomic.db"),
        os.path.join(str(tmp_path), "sub", "..", "Atomic.db"),
    ]
    if _WINDOWS:
        spellings.append(str(a).upper())
    names = {mutex_name_for(s) for s in spellings}
    assert len(names) == 1, names
    assert canonical_database_path(str(a)) == canonical_database_path(str(a))


def test_in_memory_database_has_no_cross_process_identity() -> None:
    with pytest.raises(ProcessLockError):
        canonical_database_path(":memory:")
    with pytest.raises(ProcessLockError):
        mutex_name_for(":memory:")

    database = Database(":memory:")
    database.migrate()
    assert database.process_lock is None  # nothing to coordinate across processes
    database.close()


def test_hash_is_collision_resistant_length(tmp_path: Path) -> None:
    name = mutex_name_for(str(tmp_path / "Atomic.db"))
    token = name.split("-", 1)[1]
    assert len(token) == 64  # SHA-256 hex digest
    int(token, 16)  # parses as hex, i.e. a real digest not a truncated path


# =========================================================================== #
# 2. In-process ownership semantics (re-entrancy, thread affinity, cleanup)
# =========================================================================== #

def test_reentrant_acquisition_and_release(tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "reentrant.db"))
    try:
        assert lock.acquire(0.0).acquired is True
        assert lock.acquire(0.0).acquired is True  # kernel recursion count
        assert lock.depth() == 2
        assert lock.is_owned_by_current_thread() is True

        lock.release()
        assert lock.depth() == 1
        lock.release()
        assert lock.depth() == 0
        assert lock.is_owned_by_current_thread() is False
        with pytest.raises(ProcessLockOwnershipError):
            lock.release()  # released more times than acquired
    finally:
        lock.close()


def test_reentrant_via_two_handles_and_thread_affinity(tmp_path: Path) -> None:
    path = str(tmp_path / "two-handles.db")
    first = DatabaseProcessLock(path)
    second = DatabaseProcessLock(path)
    try:
        assert first.acquire(0.0).acquired is True
        # A second handle on the same thread re-enters the same kernel mutex.
        assert second.acquire(0.0).acquired is True

        # A different thread cannot acquire while this thread owns it.
        from_other: dict[str, AcquireResult] = {}

        def other_thread() -> None:
            other = DatabaseProcessLock(path)
            try:
                from_other["result"] = other.try_acquire()
            finally:
                other.close()

        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join(10)
        assert from_other["result"].acquired is False

        second.release()
        first.release()
    finally:
        second.close()
        first.close()


def test_release_from_non_owning_thread_is_refused(tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "affinity.db"))
    try:
        lock.acquire(0.0)
        captured: list[BaseException] = []

        def stub_thread() -> None:
            try:
                lock.release()
            except BaseException as exc:  # noqa: BLE001 - asserted below
                captured.append(exc)

        thread = threading.Thread(target=stub_thread)
        thread.start()
        thread.join(10)
        assert len(captured) == 1
        assert isinstance(captured[0], ProcessLockOwnershipError)
        # The owning thread still owns it, so it can release cleanly.
        assert lock.is_owned_by_current_thread() is True
        lock.release()
    finally:
        lock.close()


def test_bounded_timeout_raises_and_leaves_no_ownership(tmp_path: Path) -> None:
    path = str(tmp_path / "timeout.db")
    lock = DatabaseProcessLock(path)
    holder = DatabaseProcessLock(path)
    held = threading.Event()
    released = threading.Event()

    def hold_on_other_thread() -> None:
        # Ownership must live on a *different* thread: a Windows mutex is
        # thread-affine, so the same thread would simply re-enter.
        holder.acquire(0.0)
        held.set()
        released.wait(10)
        holder.release()

    thread = threading.Thread(target=hold_on_other_thread)
    thread.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        with pytest.raises(ProcessLockTimeout):
            with lock.hold(timeout=0.2):
                pass  # never reached
        elapsed = time.monotonic() - started
        assert 0.15 <= elapsed < 2.0
        assert lock.depth() == 0  # a failed acquisition acquires nothing
        assert lock.try_acquire().acquired is False
    finally:
        released.set()
        thread.join(10)
        assert lock.try_acquire().acquired is True  # reusable once it is free
        lock.release()
        lock.close()
        holder.close()


def test_close_releases_and_is_idempotent(tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "close.db"))
    lock.acquire(0.0)
    lock.close()  # releases the outstanding ownership, then closes the handle
    assert lock.depth() == 0
    lock.close()  # idempotent
    with pytest.raises(ProcessLockError):
        lock.acquire(0.0)

    # The kernel object is free again for a fresh handle.
    fresh = DatabaseProcessLock(str(tmp_path / "close.db"))
    try:
        assert fresh.try_acquire().acquired is True
        fresh.release()
    finally:
        fresh.close()


def test_hold_releases_on_exception(tmp_path: Path) -> None:
    lock = DatabaseProcessLock(str(tmp_path / "exception.db"))
    try:
        with pytest.raises(RuntimeError):
            with lock.hold(timeout=1.0):
                raise RuntimeError("boom")
        assert lock.depth() == 0
        assert lock.try_acquire().acquired is True  # reusable after the failure
        lock.release()
    finally:
        lock.close()


# =========================================================================== #
# 3. Cross-process acquisition, isolation and timeouts
# =========================================================================== #

@_requires_windows
def test_child_process_derives_the_same_mutex_name(tmp_path: Path, start_child) -> None:
    path = str(tmp_path / "shared.db")
    child = start_child({"cmd": "name", "db": path})
    line = child.expect("NAME")
    assert child.wait(10) == 0
    assert line == f"NAME {mutex_name_for(path)}"


@_requires_windows
def test_different_database_paths_are_independent(tmp_path: Path, start_child) -> None:
    path_a = str(tmp_path / "a.db")
    path_b = str(tmp_path / "b.db")
    holder = start_child({"cmd": "hold", "db": path_a, "hold_seconds": 30})
    holder.expect("READY")

    lock_b = DatabaseProcessLock(path_b)
    try:
        # A different database file is a different mutex: no contention.
        assert lock_b.try_acquire().acquired is True
        lock_b.release()
    finally:
        lock_b.close()
    holder.kill()


@_requires_windows
def test_same_database_is_mutually_exclusive(tmp_path: Path, start_child) -> None:
    path = str(tmp_path / "exclusive.db")
    holder = start_child(
        {
            "cmd": "hold",
            "db": path,
            "release_flag": str(tmp_path / "rel.flag"),
        }
    )
    holder.expect("READY")

    lock = DatabaseProcessLock(path)
    try:
        assert lock.try_acquire().acquired is False
        assert lock.acquire(0.3).acquired is False

        holder.release()
        holder.expect("RELEASED")
        assert holder.wait(10) == 0
        assert lock.acquire(5.0).acquired is True
        lock.release()
    finally:
        lock.close()


@_requires_windows
def test_bounded_acquire_times_out_against_other_process(
    tmp_path: Path, start_child
) -> None:
    path = str(tmp_path / "bounded.db")
    holder = start_child({"cmd": "hold", "db": path, "hold_seconds": 30})
    holder.expect("READY")

    probe = start_child({"cmd": "acquire", "db": path, "timeout": 0.4})
    line = probe.expect("RESULT")
    assert probe.wait(10) == 0
    assert line == "RESULT 0 0"  # not acquired, not abandoned
    holder.kill()


# =========================================================================== #
# 4. Abandoned mutex recovery after a process terminates while owning it
# =========================================================================== #

@_requires_windows
def test_abandoned_mutex_recovered_after_process_termination(
    tmp_path: Path, start_child
) -> None:
    path = str(tmp_path / "abandoned.db")
    holder = start_child({"cmd": "kill_hold", "db": path, "hold_seconds": 60})
    holder.expect("READY")

    lock = DatabaseProcessLock(path)
    try:
        # A live peer already holds a handle to the named mutex, so the kernel
        # object survives the owner's death and reports WAIT_ABANDONED. (If the
        # object were allowed to be destroyed first, the next open would simply
        # create a fresh, unowned mutex - there would be nothing to abandon.)
        assert lock.try_acquire().acquired is False

        # Terminate the owner mid-hold: the kernel marks the mutex abandoned.
        holder.kill()
        assert holder.returncode not in (None, 0)

        result = lock.acquire(5.0)
        assert result.acquired is True
        assert result.abandoned is True  # authoritative crashed-owner signal
        lock.release()
    finally:
        lock.close()


@_requires_windows
def test_database_maintenance_recovers_from_abandoned_owner(
    tmp_path: Path, start_child
) -> None:
    path = str(tmp_path / "recover.db")
    database = _migrated(tmp_path, "recover.db")
    # Simulate an interrupted running phase left by a crashed owner.
    database.connection.execute(
        "UPDATE migration_maintenance SET state = 'index_building', attempts = 2 "
        "WHERE id = 1"
    )
    database.connection.commit()

    holder = start_child({"cmd": "db_maintenance_kill", "db": path, "hold_seconds": 60})
    holder.expect("READY")
    # Hold a handle as the live peer does, so the kernel object survives the
    # owner's crash and its abandonment is observable.
    assert database.process_lock is not None
    assert database.process_lock.try_acquire().acquired is False

    holder.kill()
    assert holder.returncode not in (None, 0)

    try:
        with database.maintenance_ownership():
            row = database.connection.execute(
                "SELECT state, owner, attempts FROM migration_maintenance WHERE id = 1"
            ).fetchone()
            # The durable running phase was rewound to its resumable pending
            # state, and this run recorded that it recovered an abandoned owner.
            assert row["state"] == "index_pending"
            assert "recovered=abandoned" in (row["owner"] or "")
            assert int(row["attempts"]) >= 3

        after = database.connection.execute(
            "SELECT owner FROM migration_maintenance WHERE id = 1"
        ).fetchone()
        assert after["owner"] is None  # cleared after a successful release
    finally:
        database.close()


@_requires_windows
def test_crash_recovery_when_mutex_object_is_recreated(
    tmp_path: Path, start_child
) -> None:
    """Recovery must not depend on ``WAIT_ABANDONED`` alone.

    Windows destroys a named-mutex kernel object when its last handle closes. If
    the owner that crashed held the *only* handle, the object is gone and a later
    process opens a *fresh*, unowned mutex, granted with ``WAIT_OBJECT_0`` -- the
    abandoned signal is therefore never observed even though an interrupted phase
    is still recorded durably. Here the durable state plus the real SQLite
    catalog are the only crash evidence, and recovery must still rewind the
    interrupted phase (inspecting the catalog rather than trusting a claim).
    """
    path = str(tmp_path / "recreated.db")
    database = _migrated(tmp_path, "recreated.db")
    # A running phase left behind by a crashed owner.
    database.connection.execute(
        "UPDATE migration_maintenance SET state = 'index_building', attempts = 2 "
        "WHERE id = 1"
    )
    database.connection.commit()
    # Release this process's mutex handle so nothing keeps the kernel object
    # alive: the crashed child below holds the *only* handle.
    database.close()

    crasher = start_child({"cmd": "db_maintenance_kill", "db": path, "hold_seconds": 60})
    crasher.expect("READY")  # owner marker recorded while the mutex is held
    crasher.kill()
    assert crasher.returncode not in (None, 0)

    # A genuinely fresh process opens the (recreated) mutex and recovers.
    probe = start_child({"cmd": "db_recover_probe", "db": path})
    assert probe.expect("ACQUIRED") == "ACQUIRED 1 0"  # WAIT_OBJECT_0, not 0x80
    fields = probe.expect("ROW").split(" ")
    assert fields[0] == "ROW"
    assert fields[1] == "index_pending"  # rewound to the resumable pending phase
    assert "recovered=stale-owner" in fields[2]  # recovered without abandonment
    assert int(fields[3]) >= 3  # the attempt counter was bumped
    assert probe.expect("OWNER_AFTER") == "OWNER_AFTER -"  # cleared on release
    assert probe.wait(20) == 0

    # The durable result survives: a pending phase, no owner, work to be redone.
    check = Database(path)
    try:
        final = check.connection.execute(
            "SELECT state, owner, attempts FROM migration_maintenance WHERE id = 1"
        ).fetchone()
        assert final["state"] == "index_pending"
        assert final["owner"] is None
        assert int(final["attempts"]) >= 3
    finally:
        check.close()


# =========================================================================== #
# 5. Competing writers: normal writes, migrations, maintenance, reset
# =========================================================================== #

@_requires_windows
def test_normal_write_serialization_across_processes(
    tmp_path: Path, start_child
) -> None:
    database = _migrated(tmp_path, "writes.db")
    path = str(tmp_path / "writes.db")
    flag = str(tmp_path / "go.flag")
    per_child = 15

    first = start_child(
        {"cmd": "db_write", "db": path, "count": per_child, "start_flag": flag}
    )
    second = start_child(
        {"cmd": "db_write", "db": path, "count": per_child, "start_flag": flag}
    )
    first.expect("READY")
    second.expect("READY")
    Path(flag).write_text("go", encoding="utf-8")

    assert first.expect("DONE") == f"DONE {per_child}"
    assert second.expect("DONE") == f"DONE {per_child}"
    assert first.wait(20) == 0
    assert second.wait(20) == 0

    assert _count(database, "coord_t") == 2 * per_child
    database.close()


@_requires_windows
def test_competing_migrations_both_succeed(tmp_path: Path, start_child) -> None:
    path = str(tmp_path / "compete.db")
    # A fresh, empty WAL database: both processes race the same real migration.
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA journal_mode = WAL")
    raw.close()
    flag = str(tmp_path / "migrate.flag")

    first = start_child({"cmd": "db_migrate", "db": path, "start_flag": flag})
    second = start_child({"cmd": "db_migrate", "db": path, "start_flag": flag})
    first.expect("READY")
    second.expect("READY")
    Path(flag).write_text("go", encoding="utf-8")

    state_first = first.expect("STATE").split(" ", 1)[1]
    state_second = second.expect("STATE").split(" ", 1)[1]
    assert first.wait(30) == 0
    assert second.wait(30) == 0
    # Both instances ran the migration to completion, sharing one mutex.
    assert state_first in MIGRATION_STATES
    assert state_second in MIGRATION_STATES
    assert state_first == state_second != "schema_pending"

    check = Database(path)
    try:
        assert check.schema_version() == 13
        assert check.schema_compatibility_ready() is True
    finally:
        check.close()


@_requires_windows
def test_competing_maintenance_workers_are_serialized(
    tmp_path: Path, start_child
) -> None:
    path = str(tmp_path / "maintenance.db")
    database = _migrated(tmp_path, "maintenance.db")

    first = start_child({"cmd": "db_maintenance", "db": path, "hold_seconds": 1.2})
    first.expect("READY")

    second = start_child({"cmd": "db_maintenance", "db": path, "hold_seconds": 0.05})
    # While the first worker owns the mutex the second cannot start its run.
    assert second.poll("READY", timeout=0.5) is False

    assert first.expect("DONE") == "DONE"
    assert second.expect("READY") == "READY"
    assert second.expect("DONE") == "DONE"
    assert first.wait(20) == 0
    assert second.wait(20) == 0
    database.close()


@_requires_windows
def test_reset_waits_for_maintenance_across_processes(
    tmp_path: Path, start_child
) -> None:
    database = _migrated(tmp_path, "reset.db")
    path = str(tmp_path / "reset.db")
    # A row that ``clear_all_data`` deletes, to prove the reset actually ran.
    ImportRepository(database).create_job("local_pgn", "corpus.pgn")
    assert _count(database, "import_jobs") == 1

    maintenance = start_child(
        {"cmd": "db_maintenance", "db": path, "hold_seconds": 1.2}
    )
    maintenance.expect("READY")

    resetter = start_child({"cmd": "db_reset", "db": path})
    resetter.expect("READY")
    # The reset is blocked behind the cross-process maintenance owner.
    assert resetter.poll("DONE", timeout=0.5) is False

    assert maintenance.expect("DONE") == "DONE"
    assert resetter.expect("DONE") == "DONE"
    assert maintenance.wait(20) == 0
    assert resetter.wait(20) == 0

    assert _count(database, "import_jobs") == 0
    database.close()


# =========================================================================== #
# 6. GUI responsiveness: interactive writes are bounded, never indefinite
# =========================================================================== #

@_requires_windows
def test_interactive_write_is_bounded_not_indefinite(
    tmp_path: Path, start_child
) -> None:
    database = _migrated(tmp_path, "gui.db")
    path = str(tmp_path / "gui.db")
    holder = start_child(
        {"cmd": "hold", "db": path, "release_flag": str(tmp_path / "rel.flag")}
    )
    holder.expect("READY")

    # Two distinct bounds: background writers keep the longer wait, while
    # GUI-originated writes use a short interactive bound (well under the
    # ~200 ms threshold at which a wait stops feeling instantaneous).
    assert CROSS_PROCESS_WRITE_TIMEOUT == 5.0
    assert 0.0 < INTERACTIVE_CROSS_PROCESS_WRITE_TIMEOUT <= 0.2
    assert (
        inspect.signature(Database.cross_process_lock)
        .parameters["timeout"]
        .default
        == CROSS_PROCESS_WRITE_TIMEOUT
    )
    assert (
        inspect.signature(Database.transaction).parameters["timeout"].default
        == INTERACTIVE_CROSS_PROCESS_WRITE_TIMEOUT
    )

    # A short bounded acquisition surfaces a busy state quickly (no GUI freeze).
    started = time.monotonic()
    with pytest.raises(ProcessLockTimeout):
        with database.cross_process_lock(timeout=0.3):
            pass  # never reached
    elapsed = time.monotonic() - started
    assert 0.25 <= elapsed < 2.0

    holder.release()
    holder.expect("RELEASED")
    database.close()


@_requires_windows
def test_gui_originated_write_raises_busy_after_bounded_wait(
    tmp_path: Path, start_child
) -> None:
    database = _migrated(tmp_path, "gui-write.db")
    path = str(tmp_path / "gui-write.db")
    holder = start_child(
        {"cmd": "hold", "db": path, "release_flag": str(tmp_path / "rel.flag")}
    )
    holder.expect("READY")

    started = time.monotonic()
    with pytest.raises(DatabaseBusyError) as caught:
        with database.transaction() as connection:
            connection.execute("INSERT INTO coord_t(value) VALUES('gui')")
    elapsed = time.monotonic() - started
    # The GUI thread was released after the short interactive bound - far under
    # the multi-second background bound - with a clear, retryable busy state
    # instead of a freeze or a silent drop.
    assert elapsed < 1.0
    assert "retry" in str(caught.value).lower()
    assert _count(database, "coord_t") == 0  # nothing was written behind the peer

    # The interactive write is never silently discarded: retrying once the other
    # process releases the mutex applies it.
    holder.release()
    holder.expect("RELEASED")
    with database.transaction() as connection:
        connection.execute("INSERT INTO coord_t(value) VALUES('gui')")
    assert _count(database, "coord_t") == 1
    database.close()


# =========================================================================== #
# 7. External SQLite clients: SQLite remains the final boundary
# =========================================================================== #

@_requires_windows
def test_external_writer_busy_is_reported_after_bounded_wait(
    tmp_path: Path, start_child
) -> None:
    database = _migrated(tmp_path, "external.db")
    path = str(tmp_path / "external.db")
    # An external client ignores the Atomic Lab mutex and holds SQLite's write
    # lock directly. Shrink the busy timeout so the test is quick.
    database.connection.execute("PRAGMA busy_timeout = 250")

    external = start_child({"cmd": "raw_hold", "db": path, "hold_seconds": 4.0})
    external.expect("READY")

    started = time.monotonic()
    with pytest.raises(DatabaseBusyError):
        with database.transaction() as connection:
            connection.execute("INSERT INTO coord_t(value) VALUES('app')")
    elapsed = time.monotonic() - started
    assert elapsed < 2.0  # bounded by busy_timeout, not indefinite

    # A rollback already happened; the connection is healthy again afterwards.
    external.kill()
    assert _count(database, "coord_t") == 0
    database.close()


@_requires_windows
def test_external_writer_is_serialized_by_sqlite_locking(
    tmp_path: Path, start_child
) -> None:
    database = _migrated(tmp_path, "external-serial.db")
    path = str(tmp_path / "external-serial.db")
    # Keep the default 5s busy timeout so the app write waits for the external
    # client to commit, then proceeds.
    external = start_child({"cmd": "raw_hold", "db": path, "hold_seconds": 1.0})
    external.expect("READY")

    with database.transaction() as connection:
        connection.execute("INSERT INTO coord_t(value) VALUES('app')")
    assert external.expect("DONE") == "DONE"
    assert external.wait(20) == 0

    with database.read_connection() as reader:
        values = {
            row[0] for row in reader.execute("SELECT value FROM coord_t").fetchall()
        }
    assert values == {"external", "app"}
    database.close()


# =========================================================================== #
# 8. Handle cleanup after exceptions / failed acquisitions
# =========================================================================== #

@_requires_windows
def test_handle_cleanup_after_timeout_allows_later_acquisition(
    tmp_path: Path, start_child
) -> None:
    path = str(tmp_path / "cleanup.db")
    holder = start_child(
        {"cmd": "hold", "db": path, "release_flag": str(tmp_path / "rel.flag")}
    )
    holder.expect("READY")

    lock = DatabaseProcessLock(path)
    try:
        with pytest.raises(ProcessLockTimeout):
            with lock.hold(timeout=0.2):
                pass
        assert lock.depth() == 0  # the failed acquisition left nothing behind

        holder.release()
        holder.expect("RELEASED")
        assert holder.wait(10) == 0

        assert lock.acquire(5.0).acquired is True
        lock.release()
    finally:
        lock.close()


# =========================================================================== #
# 9. Latency measurements (Phase 7 brief section 11)
# =========================================================================== #

def test_phase7_latency_measurements(tmp_path: Path) -> None:
    database = _migrated(tmp_path, "latency.db")
    lock = database.process_lock
    assert lock is not None

    acquisitions = 50
    started = time.monotonic()
    for _ in range(acquisitions):
        lock.acquire(0.0)
        lock.release()
    acquire_ms = (time.monotonic() - started) / acquisitions * 1000.0

    started = time.monotonic()
    for index in range(50):
        with database.transaction() as connection:
            connection.execute("INSERT INTO coord_t(value) VALUES(?)", (index,))
    write_ms = (time.monotonic() - started) / 50 * 1000.0

    started = time.monotonic()
    with database.maintenance_ownership():
        pass
    maintenance_ms = (time.monotonic() - started) * 1000.0

    # Loose upper bounds: these are correctness smoke checks, not benchmarks.
    assert acquire_ms < 50.0
    assert write_ms < 100.0
    assert maintenance_ms < 1000.0
    print(
        f"\n[Phase 7] mutex acquire {acquire_ms:.3f} ms/op; "
        f"normal write {write_ms:.3f} ms/op; "
        f"maintenance acquisition {maintenance_ms:.1f} ms"
    )
    database.close()
