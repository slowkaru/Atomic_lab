"""ALPHA-06 (Group 4): routine-backup integrity verification runs off the lease.

Group 4 shortens the maintenance lease a *routine* backup occupies by splitting
backup creation into two stages:

* **Phase A** - capture and consolidate a self-contained point-in-time snapshot
  of the live database - runs while the caller holds the maintenance lease and
  the cross-process mutex;
* **Phase B** - the expensive full ``integrity_check``, the strict file flush,
  the atomic publication and the metadata write - runs *after* the lease and the
  mutex are released, against the private snapshot only.

The protective *pre-DDL* backups (migration, shadow-index build, index
publication) are unchanged: each is immediately followed by a schema-changing or
destructive operation inside the very same lease, so their verification must and
does stay inside that lease.

Everything here is proven with deterministic barriers - recorded call state and
monkeypatched stages - never with sleeps or wall-clock assertions. The
measurement test records durations for evidence but only asserts the structural
ordering, never a timing magnitude.
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from atomic_lab.storage import backup as backup_store
from atomic_lab.storage import process_lock
from atomic_lab.storage import write_coordinator
from atomic_lab.storage.backup import BackupError, is_partial_backup
from atomic_lab.storage.database import SCHEMA_VERSION, Database
from atomic_lab.storage.process_lock import (
    AcquireResult,
    ProcessLockError,
    ProcessLockReleaseError,
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _seeded_database(path) -> Database:
    """A migrated file database holding one committed game (real content)."""
    db = Database(str(path))
    db.migrate()
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO games(white, black, result, initial_fen, pgn, source)
            VALUES ('alice', 'bob', '1-0', 'startpos', '1. e4', 'test')
            """
        )
    return db


def _add_game(db: Database, white: str) -> None:
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO games(white, black, result, initial_fen, pgn, source)
            VALUES (?, 'opponent', '1-0', 'startpos', '1. d4', 'test')
            """,
            (white,),
        )


def _games(db: Database) -> int:
    return int(db.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])


def _games_in_file(path: Path) -> int:
    """Count games in ``path`` read-only, closing the connection before return."""
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])
    finally:
        connection.close()


def _journal_mode(path: Path) -> str:
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        return str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    finally:
        connection.close()


def _sidecars_absent(path: Path) -> bool:
    return not any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-journal", "-shm"))


def _make_populated_v12(path: Path) -> None:
    """A healthy, populated pre-v13 database so a migration has content to protect."""
    db = Database(str(path))
    db.migrate()
    _add_game(db, "legacy")
    db.connection.execute("DROP TABLE IF EXISTS migration_bootstrap")
    db.connection.execute("DROP TABLE IF EXISTS migration_maintenance")
    db.connection.execute("PRAGMA user_version = 12")
    db.connection.commit()
    db.close()


def _writer_can_be_admitted(db: Database) -> bool:
    """Whether a *fresh* writer thread can take a normal write admission right now.

    Uses ``admit(timeout=0)`` so the answer is immediate and deterministic: no
    sleep and no wall-clock wait. Returns ``True`` only when admission was
    actually granted (and releases it again).
    """
    outcome: dict[str, bool] = {}

    def attempt() -> None:
        outcome["admitted"] = db._writes.admit(timeout=0)
        if outcome["admitted"]:
            db._writes.release()

    thread = threading.Thread(target=attempt)
    thread.start()
    thread.join()
    return bool(outcome.get("admitted"))


def _backup_dir_files(db: Database) -> list[Path]:
    backup_dir = db.backup_dir
    if backup_dir is None or not backup_dir.exists():
        return []
    return sorted(backup_dir.iterdir())


# --------------------------------------------------------------------------- #
# Required test 1-2: routine snapshot under the lease, verification off it
# --------------------------------------------------------------------------- #

def test_routine_snapshot_under_lease_and_verification_off_lease(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    observed: dict[str, bool] = {}
    real_stage = backup_store.stage_verified_backup
    real_publish = backup_store.publish_staged_backup

    def stage(source, destination, *, operation="backup"):
        observed["stage_lease"] = db._writes.maintenance_active()
        observed["writer_excluded_at_snapshot"] = not _writer_can_be_admitted(db)
        return real_stage(source, destination, operation=operation)

    def publish(staged, **kwargs):
        observed["publish_lease"] = db._writes.maintenance_active()
        return real_publish(staged, **kwargs)

    monkeypatch.setattr(backup_store, "stage_verified_backup", stage)
    monkeypatch.setattr(backup_store, "publish_staged_backup", publish)

    metadata = db.create_maintenance_backup(operation="manual")

    # 1. snapshot creation happened while the lease was held (and writers excluded);
    # 2. verification happened after the lease was released.
    assert observed["stage_lease"] is True
    assert observed["writer_excluded_at_snapshot"] is True
    assert observed["publish_lease"] is False
    assert metadata.verified is True
    # No lease or admission leak.
    assert db._writes.maintenance_active() is False
    assert db._writes.active_writers() == 0
    db.close()


# --------------------------------------------------------------------------- #
# Required test 3: verification uses the private snapshot, not the live source
# --------------------------------------------------------------------------- #

def test_integrity_check_opens_only_the_private_snapshot(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    verified: list[tuple[Path, bool]] = []
    real_verify = backup_store.verify_backup

    def verify(path, **kwargs):
        verified.append((Path(path), bool(kwargs.get("integrity_check"))))
        return real_verify(path, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", verify)

    db.create_maintenance_backup(operation="manual")

    assert verified, "no verification ran"
    db_path = Path(db.path)
    for path, _integrity in verified:
        # Never the live database; always the private, partial snapshot.
        assert path != db_path
        assert path.parent == db.backup_dir
        assert ".partial-" in path.name
    # The full integrity check really ran (not substituted by quick_check).
    assert any(integrity for _path, integrity in verified)
    db.close()


# --------------------------------------------------------------------------- #
# Required test 4-5: live writes during verification, snapshot unchanged
# --------------------------------------------------------------------------- #

def test_live_writes_proceed_off_lease_and_do_not_alter_the_snapshot(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")  # 1 game
    captured: dict[str, int] = {}
    real_publish = backup_store.publish_staged_backup

    def publish(staged, **kwargs):
        # The maintenance lease is released: an ordinary write is admitted and
        # committed *while* the snapshot is about to be verified.
        _add_game(db, "carol")
        captured["snapshot_games"] = _games_in_file(staged.temp)
        return real_publish(staged, **kwargs)

    monkeypatch.setattr(backup_store, "publish_staged_backup", publish)

    metadata = db.create_maintenance_backup(operation="manual")

    # 4. the live database accepted the write;
    assert _games(db) == 2
    # 5. the private snapshot kept its point-in-time contents (the later write is absent),
    assert captured["snapshot_games"] == 1
    # and the published backup is exactly that point in time.
    assert _games_in_file(Path(metadata.path)) == 1
    db.close()


# --------------------------------------------------------------------------- #
# Required test 5 (ordering): never verified before consolidation + closure
# --------------------------------------------------------------------------- #

def test_snapshot_is_verified_only_after_consolidation_and_closure(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    checks: list[dict] = []
    real_verify = backup_store.verify_backup

    def verify(path, **kwargs):
        path = Path(path)
        checks.append(
            {
                "sidecars_absent": _sidecars_absent(path),
                "journal_mode": _journal_mode(path),
            }
        )
        return real_verify(path, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", verify)

    db.create_maintenance_backup(operation="manual")

    assert checks, "verification never ran"
    for check in checks:
        # Consolidation has folded the WAL back and every snapshot connection was
        # closed before this verification opened the file.
        assert check["sidecars_absent"] is True
        assert check["journal_mode"] == "delete"
    db.close()


# --------------------------------------------------------------------------- #
# Required test 6: integrity failure outside the lease aborts success
# --------------------------------------------------------------------------- #

def test_off_lease_integrity_failure_prevents_backup_success(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    real_verify = backup_store.verify_backup

    def verify(path, **kwargs):
        if kwargs.get("integrity_check"):
            raise BackupError("simulated integrity-check failure off the lease")
        return real_verify(path, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", verify)

    with pytest.raises(BackupError):
        db.create_maintenance_backup(operation="manual")

    # Nothing verified was published; the temporary snapshot is gone.
    assert db.list_maintenance_backups() == []
    assert _backup_dir_files(db) == []
    # 7. resources were released correctly - no lease, mutex or admission leak.
    assert db._writes.maintenance_active() is False
    assert db._writes.active_writers() == 0
    # The live database is untouched and still writable.
    assert _games(db) == 1
    _add_game(db, "carol")
    assert _games(db) == 2
    db.close()


# --------------------------------------------------------------------------- #
# Failure handling: snapshot creation / consolidation / publication
# --------------------------------------------------------------------------- #

def test_snapshot_creation_failure_leaks_no_lease_or_temp(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")

    def boom(source, destination, *, operation="backup"):
        raise BackupError("simulated snapshot creation failure")

    monkeypatch.setattr(backup_store, "stage_verified_backup", boom)

    with pytest.raises(BackupError):
        db.create_maintenance_backup(operation="manual")

    assert db._writes.maintenance_active() is False
    assert _backup_dir_files(db) == []
    assert db.list_maintenance_backups() == []
    db.close()


def test_snapshot_consolidation_failure_discards_the_temp(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")

    def boom(path):
        raise BackupError("simulated consolidation failure")

    monkeypatch.setattr(backup_store, "_consolidate_snapshot", boom)

    with pytest.raises(BackupError):
        db.create_maintenance_backup(operation="manual")

    assert db._writes.maintenance_active() is False
    assert _backup_dir_files(db) == []
    assert db.list_maintenance_backups() == []
    db.close()


def test_publication_failure_off_lease_publishes_nothing(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")

    def boom(src, dst):
        raise OSError("simulated atomic-replace failure")

    monkeypatch.setattr(backup_store.os, "replace", boom)

    with pytest.raises(OSError):
        db.create_maintenance_backup(operation="manual")

    assert db._writes.maintenance_active() is False
    assert _backup_dir_files(db) == []
    assert db.list_maintenance_backups() == []
    db.close()


def test_staged_snapshot_removed_before_publication_fails_closed(tmp_path, monkeypatch):
    """A vanished snapshot (e.g. reclaimed by a concurrent prune) never publishes."""
    db = _seeded_database(tmp_path / "app.db")
    real_publish = backup_store.publish_staged_backup

    def publish(staged, **kwargs):
        backup_store._discard_snapshot(staged.temp)
        return real_publish(staged, **kwargs)

    monkeypatch.setattr(backup_store, "publish_staged_backup", publish)

    with pytest.raises(BackupError):
        db.create_maintenance_backup(operation="manual")

    assert db.list_maintenance_backups() == []
    assert _backup_dir_files(db) == []
    assert db._writes.maintenance_active() is False
    db.close()


# --------------------------------------------------------------------------- #
# Required test 8: metadata publication follows the accepted Group 3 behaviour
# --------------------------------------------------------------------------- #

def test_routine_backup_metadata_is_published_and_discoverable(tmp_path):
    db = _seeded_database(tmp_path / "app.db")

    metadata = db.create_maintenance_backup(operation="manual")

    published = Path(metadata.path)
    assert metadata.verified is True
    record = backup_store.read_backup_metadata(published)
    assert record is not None and record.verified is True
    assert record.path == str(published)
    assert record.size_bytes == published.stat().st_size
    assert record.schema_version == SCHEMA_VERSION
    assert record.integrity_check  # a real integrity result was recorded
    assert db.list_maintenance_backups() == [published]
    db.close()


def test_metadata_publication_failure_preserves_data_but_lists_nothing(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")

    def boom(backup_path, metadata):
        raise BackupError("simulated metadata publication failure")

    monkeypatch.setattr(backup_store, "write_backup_metadata", boom)

    with pytest.raises(BackupError):
        db.create_maintenance_backup(operation="manual")

    # The verified data file was preserved (never silently destroyed) but the
    # backup is not discoverable and is not reported as a success.
    assert db.list_maintenance_backups() == []
    data_files = [p for p in _backup_dir_files(db) if p.suffix == ".db" and not is_partial_backup(p)]
    assert len(data_files) == 1
    db.close()


# --------------------------------------------------------------------------- #
# Required test 9-10: pre-DDL protective backup is unchanged
# --------------------------------------------------------------------------- #

def test_pre_ddl_migration_backup_verifies_inside_the_lease(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    _make_populated_v12(path)
    db = Database(str(path), _allow_unprotected_upgrade=True)
    observed: dict[str, bool] = {}
    real_verify = backup_store.verify_backup

    def verify(p, **kwargs):
        if kwargs.get("integrity_check"):
            observed["integrity_inside_lease"] = db._writes.maintenance_active()
        return real_verify(p, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", verify)

    db.migrate()

    # The protective pre-DDL backup's expensive integrity check still runs while
    # the lease is held - the Group 4 optimisation does not touch this path.
    assert observed.get("integrity_inside_lease") is True
    assert db.schema_version() == SCHEMA_VERSION
    assert db.list_maintenance_backups(), "the migration ran without a protective backup"
    db.close()


def test_pre_ddl_backup_and_destructive_step_share_one_write_exclusion(tmp_path, monkeypatch):
    """No writer can interleave between the protective backup and the schema op."""
    path = tmp_path / "legacy.db"
    _make_populated_v12(path)
    db = Database(str(path), _allow_unprotected_upgrade=True)

    timeline: list[tuple[str, bool, bool]] = []  # (step, lease_held, writer_can_write)
    real_stage = backup_store.stage_verified_backup
    real_publish = backup_store.publish_staged_backup
    real_step = Database._run_migration_step

    def stage(source, destination, *, operation="backup"):
        timeline.append(
            ("stage", db._writes.maintenance_active(), _writer_can_be_admitted(db))
        )
        return real_stage(source, destination, operation=operation)

    def publish(staged, **kwargs):
        timeline.append(
            ("verify", db._writes.maintenance_active(), _writer_can_be_admitted(db))
        )
        return real_publish(staged, **kwargs)

    def migration_step(self, version, step):
        timeline.append(
            ("destructive", db._writes.maintenance_active(), _writer_can_be_admitted(db))
        )
        return real_step(self, version, step)

    monkeypatch.setattr(backup_store, "stage_verified_backup", stage)
    monkeypatch.setattr(backup_store, "publish_staged_backup", publish)
    monkeypatch.setattr(Database, "_run_migration_step", migration_step)

    db.migrate()

    assert [step for step, _lease, _writer in timeline] == ["stage", "verify", "destructive"]
    for step, lease_held, writer_can_write in timeline:
        # Both the protective snapshot/verification and the destructive schema
        # step run inside the one lease, and a fresh writer is excluded at each.
        assert lease_held is True, step
        assert writer_can_write is False, step
    assert db.schema_version() == SCHEMA_VERSION
    db.close()


# --------------------------------------------------------------------------- #
# Required test 6 (evidence): separated lease / snapshot / verification timing
# --------------------------------------------------------------------------- #

def test_lease_duration_evidence(tmp_path, monkeypatch, capsys):
    """Record the separated durations (evidence only; no wall-clock assertion).

    The main success criterion is reduced *lease occupancy*, so the lease-held
    duration is measured separately from the snapshot-creation, verification and
    total durations.
    """
    db = _seeded_database(tmp_path / "app.db")
    marks: dict[str, float] = {}

    real_lease = write_coordinator.WriteCoordinator.maintenance_lease
    real_stage = backup_store.stage_verified_backup
    real_publish = backup_store.publish_staged_backup

    @contextlib.contextmanager
    def lease(self, cancel_event=None):
        marks["lease_acquire"] = time.monotonic()
        with real_lease(self, cancel_event=cancel_event) as event:
            yield event
        marks["lease_release"] = time.monotonic()

    def stage(source, destination, *, operation="backup"):
        marks["stage_entry"] = time.monotonic()
        result = real_stage(source, destination, operation=operation)
        marks["stage_exit"] = time.monotonic()
        return result

    def publish(staged, **kwargs):
        marks["publish_entry"] = time.monotonic()
        result = real_publish(staged, **kwargs)
        marks["publish_exit"] = time.monotonic()
        return result

    monkeypatch.setattr(write_coordinator.WriteCoordinator, "maintenance_lease", lease)
    monkeypatch.setattr(backup_store, "stage_verified_backup", stage)
    monkeypatch.setattr(backup_store, "publish_staged_backup", publish)

    db.create_maintenance_backup(operation="manual")

    lease_held = marks["lease_release"] - marks["lease_acquire"]
    snapshot_creation = marks["stage_exit"] - marks["stage_entry"]
    verification = marks["publish_exit"] - marks["publish_entry"]
    total = marks["publish_exit"] - marks["lease_acquire"]

    with capsys.disabled():
        print(
            "\nALPHA-06 lease-duration evidence (routine backup, 1-game tmp db):\n"
            f"  lease-held (maintenance lease): {lease_held * 1000:.3f} ms\n"
            f"  snapshot creation (Phase A):   {snapshot_creation * 1000:.3f} ms\n"
            f"  integrity verification (B):    {verification * 1000:.3f} ms\n"
            f"  total backup duration:         {total * 1000:.3f} ms\n"
        )

    # Structural invariants only - never a timing magnitude.
    assert marks["publish_entry"] >= marks["lease_release"]
    assert marks["stage_exit"] <= marks["publish_entry"]
    assert lease_held >= 0 and snapshot_creation >= 0 and verification >= 0
    db.close()


# =========================================================================== #
# Group 4R - staged-snapshot lifecycle and strict cleanup
# =========================================================================== #
#
# Two remaining findings from the independent Group 4 review:
#
# Correction 1 - a routine backup may complete Phase A (produce a
# ``StagedBackup``) and then have the maintenance-lease / cross-process-ownership
# *exit* fail. Control must never reach Phase B; the staged snapshot must be
# removed strictly and the release failure must stay primary.
#
# Correction 2 - every staged-snapshot failure path (creation, consolidation,
# connection closure, ownership/lease exit, off-lease verification,
# pre-publication flush and pre-publication replacement) removes the staged main
# file *and* all three sidecars strictly, reporting whatever survives rather than
# silently leaving an artifact behind.
#
# The ownership-release signature is injected with a deterministic, thread-affine
# in-process stand-in for the Windows named mutex (``_make_backend`` redirected),
# so no real kernel object and no real timeout is involved.

# --------------------------------------------------------------------------- #
# Injectable, thread-affine kernel-mutex stand-in (Correction 1)
# --------------------------------------------------------------------------- #

class _FakeMutexBackend:
    """A minimal thread-affine stand-in for the Windows named mutex.

    Reproduces the contract the facade depends on - thread-affine ownership, a
    re-entrant recursion count and a blocking bounded wait - and adds one
    test-only switch, ``fail_signal``, that makes the next kernel release fail so
    a release-failure path can be driven deterministically. ``signals`` counts
    every release attempt so a test can prove no duplicate release is made.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self._cv = threading.Condition()
        self._owner: "int | None" = None
        self._count = 0
        self.closed = False
        self.fail_signal = False
        self.signals = 0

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
        self.signals += 1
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
def fake_mutex_backend(monkeypatch):
    """Route every lock's lazy backend creation through ``_FakeMutexBackend``."""

    def factory(name: str) -> _FakeMutexBackend:
        return _FakeMutexBackend(name)

    monkeypatch.setattr(process_lock, "_make_backend", factory)


# --------------------------------------------------------------------------- #
# Helpers (Correction 1 / Correction 2)
# --------------------------------------------------------------------------- #

def _notes(exc: BaseException) -> str:
    return " | ".join(getattr(exc, "__notes__", []))


def _staged_paths(path) -> tuple[Path, Path, Path, Path]:
    path = Path(path)
    return (path, Path(f"{path}-wal"), Path(f"{path}-journal"), Path(f"{path}-shm"))


def _force_release_failure(db: Database) -> _FakeMutexBackend:
    backend = db._process_lock._backend_or_create()
    backend.fail_signal = True
    return backend


def _teardown_database(db: Database) -> None:
    """Release an injected, still-held mutex and close the database."""
    lock = db._process_lock
    if lock is not None and lock._backend is not None:
        lock._backend.fail_signal = False
        while lock.depth() > 0:
            try:
                lock.release()
            except ProcessLockError:  # pragma: no cover - defensive cleanup
                break
    db.close()


def _fail_unlink_for(monkeypatch, predicate, exc: OSError | None = None) -> None:
    """Make ``Path.unlink`` raise for every path ``predicate`` selects."""
    real_unlink = pathlib.Path.unlink

    def fake_unlink(self, *args, **kwargs):
        if predicate(Path(self)):
            raise exc if exc is not None else PermissionError(13, "Access is denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "unlink", fake_unlink)


# =========================================================================== #
# Correction 1: ownership/lease exit failure after a successful Phase A
# =========================================================================== #

def test_ownership_release_failure_after_phase_a_never_enters_phase_b(
    fake_mutex_backend, tmp_path, monkeypatch
) -> None:
    """Phase A succeeds, the mutex release fails: Phase B must never run."""
    db = _seeded_database(tmp_path / "app.db")
    real_stage = backup_store.stage_verified_backup
    real_publish = backup_store.publish_staged_backup
    phase_b_entered: list[bool] = []
    captured: dict[str, int] = {}

    def stage(source, destination, *, operation="backup"):
        result = real_stage(source, destination, operation=operation)
        # Phase A produced the staged snapshot. The mutex is held at exactly one
        # level here; record the release-attempt count so a *duplicate* release
        # later would be detectable, then make the ownership context *exit* fail
        # while the body itself completed cleanly.
        captured["signals_before"] = db._process_lock._backend.signals
        _force_release_failure(db)
        return result

    def publish(staged, **kwargs):
        phase_b_entered.append(True)
        return real_publish(staged, **kwargs)

    monkeypatch.setattr(backup_store, "stage_verified_backup", stage)
    monkeypatch.setattr(backup_store, "publish_staged_backup", publish)

    try:
        with pytest.raises(ProcessLockReleaseError) as info:
            db.create_maintenance_backup(operation="manual")

        err = info.value
        # The original ownership-release exception stays primary and accessible.
        assert type(err) is ProcessLockReleaseError
        assert err.operation_completed is True
        assert err.transaction_committed is False
        assert isinstance(err.__cause__, ProcessLockError)
        # Phase B was never entered and nothing was published.
        assert phase_b_entered == []
        assert db.list_maintenance_backups() == []
        assert _backup_dir_files(db) == []
        # The maintenance lease was fully released.
        assert db._writes.maintenance_active() is False
        assert db._writes.active_writers() == 0
        # Exactly one release was attempted on exit (the failed one); cleanup
        # never made a *duplicate* release attempt.
        assert db._process_lock._backend.signals == captured["signals_before"] + 1
    finally:
        _teardown_database(db)


def test_ownership_release_failure_strictly_cleans_staged_file_and_sidecars(
    fake_mutex_backend, tmp_path, monkeypatch
) -> None:
    """Every staged path - the main file and all sidecars - is removed."""
    db = _seeded_database(tmp_path / "app.db")
    real_stage = backup_store.stage_verified_backup
    captured: dict[str, Path] = {}

    def stage(source, destination, *, operation="backup"):
        result = real_stage(source, destination, operation=operation)
        temp = Path(result.temp)
        captured["temp"] = temp
        # Simulate a sidecar that survived consolidation, so all four paths are
        # exercised by the strict cleanup.
        for sidecar in _staged_paths(temp)[1:]:
            sidecar.write_bytes(b"sidecar")
        _force_release_failure(db)
        return result

    monkeypatch.setattr(backup_store, "stage_verified_backup", stage)

    try:
        with pytest.raises(ProcessLockReleaseError):
            db.create_maintenance_backup(operation="manual")

        for path in _staged_paths(captured["temp"]):
            assert not path.exists(), path
        assert _backup_dir_files(db) == []
        assert db.list_maintenance_backups() == []
    finally:
        _teardown_database(db)


def test_ownership_release_failure_with_cleanup_failure_reports_remaining_paths(
    fake_mutex_backend, tmp_path, monkeypatch
) -> None:
    """When cleanup cannot remove the artifacts, every survivor is reported."""
    db = _seeded_database(tmp_path / "app.db")
    real_stage = backup_store.stage_verified_backup
    captured: dict[str, Path] = {}

    def stage(source, destination, *, operation="backup"):
        result = real_stage(source, destination, operation=operation)
        temp = Path(result.temp)
        captured["temp"] = temp
        for sidecar in _staged_paths(temp)[1:]:
            sidecar.write_bytes(b"sidecar")
        _force_release_failure(db)
        return result

    monkeypatch.setattr(backup_store, "stage_verified_backup", stage)
    # Every staged path resists removal, so cleanup must report all four.
    _fail_unlink_for(monkeypatch, lambda p: ".partial-" in p.name)

    try:
        with pytest.raises(ProcessLockReleaseError) as info:
            db.create_maintenance_backup(operation="manual")

        err = info.value
        # The release failure stays primary - cleanup never replaces it ...
        assert type(err) is ProcessLockReleaseError
        assert err.operation_completed is True
        # ... and the surviving paths (with the OS diagnostics) are attached.
        notes = _notes(err)
        assert "surviving paths" in notes
        for path in _staged_paths(captured["temp"]):
            assert str(path) in notes
            assert path.exists()
        assert "errno=13" in notes
    finally:
        _teardown_database(db)


def test_maintenance_lease_exit_failure_cleans_staged_snapshot(
    fake_mutex_backend, tmp_path, monkeypatch
) -> None:
    """A maintenance-lease exit failure gets the same staged cleanup protection."""
    db = _seeded_database(tmp_path / "app.db")
    real_lease = write_coordinator.WriteCoordinator.maintenance_lease
    real_stage = backup_store.stage_verified_backup
    captured: dict[str, Path] = {}
    state = {"raised": False}

    @contextlib.contextmanager
    def lease(self, cancel_event=None):
        with real_lease(self, cancel_event=cancel_event) as event:
            yield event
        # The lease released cleanly, but its exit then fails - once, so later
        # lifecycle uses of the lease (``db.close()``) behave normally.
        if not state["raised"]:
            state["raised"] = True
            raise RuntimeError("simulated maintenance-lease exit failure")

    def stage(source, destination, *, operation="backup"):
        result = real_stage(source, destination, operation=operation)
        captured["temp"] = Path(result.temp)
        return result

    monkeypatch.setattr(write_coordinator.WriteCoordinator, "maintenance_lease", lease)
    monkeypatch.setattr(backup_store, "stage_verified_backup", stage)

    try:
        with pytest.raises(RuntimeError) as info:
            db.create_maintenance_backup(operation="manual")

        assert "simulated maintenance-lease exit failure" in str(info.value)
        # The staged snapshot was removed strictly; nothing was published.
        assert not captured["temp"].exists()
        assert _backup_dir_files(db) == []
        assert db.list_maintenance_backups() == []
        # The lease did unwind (its exit failure happened after the release).
        assert db._writes.maintenance_active() is False
        assert db._writes.active_writers() == 0
    finally:
        _teardown_database(db)


# =========================================================================== #
# Correction 2: strict staged-artifact cleanup helper (unit)
# =========================================================================== #

def test_cleanup_staged_snapshot_removes_main_and_all_sidecars(tmp_path) -> None:
    temp = tmp_path / "app.db.partial-abc123"
    for path in _staged_paths(temp):
        path.write_bytes(b"artifact")

    outcome = backup_store.cleanup_staged_snapshot(temp)

    assert outcome.complete is True
    assert outcome.remaining == ()
    assert outcome.diagnostics == ()
    for path in _staged_paths(temp):
        assert not path.exists(), path


@pytest.mark.parametrize("suffix", ["-wal", "-journal", "-shm"])
def test_cleanup_staged_snapshot_removes_each_sidecar_type(tmp_path, suffix) -> None:
    temp = tmp_path / "app.db.partial-sidecar"
    temp.write_bytes(b"snapshot")
    sidecar = Path(f"{temp}{suffix}")
    sidecar.write_bytes(b"sidecar")

    outcome = backup_store.cleanup_staged_snapshot(temp)

    assert outcome.complete is True
    assert outcome.remaining == ()
    assert not temp.exists()
    assert not sidecar.exists()


def test_cleanup_staged_snapshot_partial_cleanup_reports_only_survivors(
    tmp_path, monkeypatch
) -> None:
    """Some artifacts removed, one retained: only the survivor is reported."""
    temp = tmp_path / "app.db.partial-partial"
    temp.write_bytes(b"snapshot")
    wal = Path(f"{temp}-wal")
    wal.write_bytes(b"wal")
    shm = Path(f"{temp}-shm")
    shm.write_bytes(b"shm")
    _fail_unlink_for(monkeypatch, lambda p: p == shm)

    outcome = backup_store.cleanup_staged_snapshot(temp)

    assert outcome.complete is False
    assert outcome.remaining == (str(shm),)
    assert not temp.exists()
    assert not wal.exists()
    assert shm.exists()
    assert any("could not be removed" in d for d in outcome.diagnostics)
    assert any("errno=13" in d for d in outcome.diagnostics)


def test_cleanup_staged_snapshot_reports_unlink_failure_with_errno(
    tmp_path, monkeypatch
) -> None:
    temp = tmp_path / "app.db.partial-perm"
    temp.write_bytes(b"snapshot")
    _fail_unlink_for(monkeypatch, lambda p: True)  # never removed

    outcome = backup_store.cleanup_staged_snapshot(temp)

    assert outcome.complete is False
    assert str(temp) in outcome.remaining
    assert temp.exists()
    joined = "; ".join(outcome.diagnostics)
    assert str(temp) in joined
    assert "errno=13" in joined


def test_cleanup_staged_snapshot_reports_inspection_failure(
    tmp_path, monkeypatch
) -> None:
    """An uninspectable path is reported as remaining, never assumed absent."""
    temp = tmp_path / "app.db.partial-insp"
    temp.write_bytes(b"snapshot")
    real_lstat = pathlib.Path.lstat

    def fake_lstat(self, *args, **kwargs):
        if Path(self) == temp:
            raise OSError(5, "I/O error")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "lstat", fake_lstat)

    outcome = backup_store.cleanup_staged_snapshot(temp)

    assert outcome.complete is False
    assert str(temp) in outcome.remaining
    joined = "; ".join(outcome.diagnostics)
    assert "could not be inspected" in joined
    assert "errno=5" in joined
    # The un-inspectable file was never touched.
    assert temp.exists()


# =========================================================================== #
# Correction 2: strict cleanup on every staged-snapshot failure path
# =========================================================================== #

def _spy_cleanup(monkeypatch) -> list[Path]:
    """Record every strict-cleanup invocation and delegate to the real one."""
    calls: list[Path] = []
    real_cleanup = backup_store.cleanup_staged_snapshot

    def spy(path):
        calls.append(Path(path))
        return real_cleanup(path)

    monkeypatch.setattr(backup_store, "cleanup_staged_snapshot", spy)
    return calls


def test_staged_cleanup_runs_on_snapshot_creation_failure(tmp_path, monkeypatch) -> None:
    db = _seeded_database(tmp_path / "app.db")
    calls = _spy_cleanup(monkeypatch)
    real_connect = sqlite3.connect

    def fake_connect(path, *args, **kwargs):
        if ".partial-" in str(path):
            # Leave a *created* staged file behind, then fail creation.
            Path(path).write_bytes(b"partial snapshot")
            raise RuntimeError("simulated snapshot creation failure")
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(backup_store.sqlite3, "connect", fake_connect)

    with pytest.raises(RuntimeError):
        db.create_maintenance_backup(operation="manual")

    assert len(calls) == 1
    assert ".partial-" in calls[0].name
    assert not calls[0].exists()
    assert _backup_dir_files(db) == []
    db.close()


def test_staged_cleanup_runs_on_consolidation_failure(tmp_path, monkeypatch) -> None:
    db = _seeded_database(tmp_path / "app.db")
    calls = _spy_cleanup(monkeypatch)

    def boom(path):
        raise BackupError("simulated consolidation failure")

    monkeypatch.setattr(backup_store, "_consolidate_snapshot", boom)

    with pytest.raises(BackupError):
        db.create_maintenance_backup(operation="manual")

    assert len(calls) == 1
    assert not calls[0].exists()
    assert _backup_dir_files(db) == []
    db.close()


def test_staged_cleanup_runs_on_connection_close_failure(tmp_path, monkeypatch) -> None:
    """A snapshot connection whose close fails leaves no staged artifact behind."""
    db = _seeded_database(tmp_path / "app.db")
    calls = _spy_cleanup(monkeypatch)
    real_connect = sqlite3.connect

    class _CloseFailsOnce(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._fail_next_close = True

        def close(self):
            if self._fail_next_close:
                self._fail_next_close = False
                super().close()  # the file is really closed (never left locked)
                raise sqlite3.OperationalError("simulated snapshot close failure")
            return super().close()

    def fake_connect(path, *args, **kwargs):
        if ".partial-" in str(path):
            return _CloseFailsOnce(path)
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(backup_store.sqlite3, "connect", fake_connect)

    with pytest.raises(sqlite3.OperationalError) as info:
        db.create_maintenance_backup(operation="manual")

    # The original close failure stays primary; the snapshot was cleaned.
    assert "simulated snapshot close failure" in str(info.value)
    assert len(calls) == 1
    assert not calls[0].exists()
    assert _backup_dir_files(db) == []
    db.close()


def test_off_lease_integrity_failure_with_cleanup_failure_reports_remaining(
    tmp_path, monkeypatch
) -> None:
    db = _seeded_database(tmp_path / "app.db")
    real_verify = backup_store.verify_backup

    def verify(path, **kwargs):
        if kwargs.get("integrity_check"):
            raise BackupError("simulated off-lease integrity failure")
        return real_verify(path, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", verify)
    _fail_unlink_for(monkeypatch, lambda p: ".partial-" in p.name)

    with pytest.raises(BackupError) as info:
        db.create_maintenance_backup(operation="manual")

    err = info.value
    # The verification failure stays primary; the surviving snapshot is named.
    assert "simulated off-lease integrity failure" in str(err)
    notes = _notes(err)
    assert "surviving paths" in notes
    partials = [p for p in _backup_dir_files(db) if ".partial-" in p.name]
    assert len(partials) == 1
    assert str(partials[0]) in notes
    assert db.list_maintenance_backups() == []
    db.close()


def test_staged_cleanup_runs_on_prepublication_flush_failure(tmp_path, monkeypatch) -> None:
    db = _seeded_database(tmp_path / "app.db")
    calls = _spy_cleanup(monkeypatch)

    def boom(path):
        raise OSError(5, "simulated fsync failure")

    monkeypatch.setattr(backup_store, "_fsync_file", boom)

    with pytest.raises(OSError) as info:
        db.create_maintenance_backup(operation="manual")

    assert "simulated fsync failure" in str(info.value)
    assert len(calls) == 1
    assert not calls[0].exists()
    assert _backup_dir_files(db) == []
    # The live database is untouched and still writable.
    assert _games(db) == 1
    _add_game(db, "carol")
    assert _games(db) == 2
    db.close()


def test_prepublication_replace_failure_with_cleanup_failure_reports_remaining(
    tmp_path, monkeypatch
) -> None:
    db = _seeded_database(tmp_path / "app.db")

    def boom(src, dst):
        raise OSError("simulated atomic-replace failure")

    monkeypatch.setattr(backup_store.os, "replace", boom)
    _fail_unlink_for(monkeypatch, lambda p: ".partial-" in p.name)

    with pytest.raises(OSError) as info:
        db.create_maintenance_backup(operation="manual")

    err = info.value
    assert "simulated atomic-replace failure" in str(err)
    notes = _notes(err)
    assert "surviving paths" in notes
    partials = [p for p in _backup_dir_files(db) if ".partial-" in p.name]
    assert len(partials) == 1
    for path in partials:
        assert str(path) in notes
        assert path.exists()
    # The temporary staged file was never published to the final destination.
    assert db.list_maintenance_backups() == []
    db.close()


# =========================================================================== #
# Group 4R follow-up: dangling symlinks and unexpected directory entries
# =========================================================================== #
#
# Staged cleanup inspects the *directory entry* (``lstat``), not the file a
# symlink points at (``stat``). With ``stat`` a dangling symlink raised
# ``FileNotFoundError`` and was misreported as absent, so strict staged cleanup
# deleted nothing, claimed success and left the symlink behind. The shared
# ``_confirmed_absent`` (best-effort removal and recovery-copy cleanup) keeps its
# original ``stat`` semantics unchanged; only staged cleanup uses the dedicated
# ``_staged_entry_absent``.

def _make_dangling_symlink(link: Path) -> None:
    """Create a symlink whose target does not exist (``link`` -> missing)."""
    try:
        os.symlink(str(link.parent / f"missing-{link.name}"), str(link))
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform
        pytest.skip(f"cannot create symlinks on this platform: {exc}")


def _is_dangling_symlink(path: Path) -> bool:
    if not path.is_symlink():
        return False
    try:
        path.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def test_staged_entry_absent_detects_dangling_symlink_as_present(tmp_path) -> None:
    """A dangling symlink is an existing directory entry, not an absent path."""
    link = tmp_path / "app.db.partial-dangling"
    _make_dangling_symlink(link)
    # Precondition: the entry exists but the file it points at does not, so
    # ``stat``/``exists`` (which follow the link) report the wrong answer.
    assert _is_dangling_symlink(link) is True
    assert link.exists() is False

    # The staged inspection must treat the directory entry as *present*.
    assert backup_store._staged_entry_absent(link) is False
    assert os.path.lexists(str(link)) is True


def test_cleanup_staged_snapshot_removes_dangling_symlink(tmp_path) -> None:
    """A dangling staged symlink is removed like any other staged artifact."""
    link = tmp_path / "app.db.partial-dangling-remove"
    _make_dangling_symlink(link)

    outcome = backup_store.cleanup_staged_snapshot(link)

    assert outcome.complete is True
    assert outcome.remaining == ()
    assert not link.is_symlink()
    assert os.path.lexists(str(link)) is False


def test_cleanup_staged_snapshot_reports_surviving_dangling_symlink(
    tmp_path, monkeypatch
) -> None:
    """A dangling symlink that cannot be removed is reported as surviving."""
    link = tmp_path / "app.db.partial-dangling-blocked"
    _make_dangling_symlink(link)
    _fail_unlink_for(monkeypatch, lambda p: p == link)

    outcome = backup_store.cleanup_staged_snapshot(link)

    assert outcome.complete is False
    assert outcome.remaining == (str(link),)
    assert os.path.lexists(str(link)) is True
    assert any("could not be removed" in d for d in outcome.diagnostics)
    assert any("errno=13" in d for d in outcome.diagnostics)


def test_cleanup_staged_snapshot_handles_directory_at_staged_path(tmp_path) -> None:
    """An unexpected directory at a staged path is reported, never mis-handled."""
    staged = tmp_path / "app.db.partial-dir"
    staged.mkdir()
    (staged / "keep.txt").write_bytes(b"data")

    outcome = backup_store.cleanup_staged_snapshot(staged)

    # The directory is present, so cleanup must fail closed and name it.
    assert outcome.complete is False
    assert str(staged) in outcome.remaining
    assert staged.is_dir()
    assert (staged / "keep.txt").exists()
    assert any("could not be removed" in d for d in outcome.diagnostics)


def test_cleanup_staged_snapshot_removes_regular_file_and_symlink_sidecar(
    tmp_path,
) -> None:
    """Existing regular-file and SQLite-sidecar behavior is unchanged."""
    staged = tmp_path / "app.db.partial-mixed"
    staged.write_bytes(b"snapshot")
    wal = Path(f"{staged}-wal")
    _make_dangling_symlink(wal)  # a symlink sidecar must be removed too
    journal = Path(f"{staged}-journal")
    journal.write_bytes(b"journal")
    shm = Path(f"{staged}-shm")
    shm.write_bytes(b"shm")

    outcome = backup_store.cleanup_staged_snapshot(staged)

    assert outcome.complete is True
    assert outcome.remaining == ()
    assert not staged.exists()
    assert os.path.lexists(str(wal)) is False
    assert not journal.exists()
    assert not shm.exists()


def test_cleanup_staged_snapshot_reports_inspection_failure_after_unlink(
    tmp_path, monkeypatch
) -> None:
    """``unlink`` succeeds but the confirming ``lstat`` fails: fail closed."""
    staged = tmp_path / "app.db.partial-inspect-after"
    staged.write_bytes(b"snapshot")
    real_lstat = pathlib.Path.lstat
    calls = {"n": 0}

    def fake_lstat(self, *args, **kwargs):
        if Path(self) == staged:
            calls["n"] += 1
            if calls["n"] >= 2:  # the post-unlink confirmation
                raise OSError(5, "I/O error")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "lstat", fake_lstat)

    outcome = backup_store.cleanup_staged_snapshot(staged)

    # The path was deleted but its absence could not be *confirmed*, so it is
    # reported as remaining rather than claimed clean.
    assert outcome.complete is False
    assert str(staged) in outcome.remaining
    joined = "; ".join(outcome.diagnostics)
    assert "could not be inspected after a removal attempt" in joined
    assert "errno=5" in joined


def test_ambiguous_replace_keeps_published_data_and_cleans_staged_temp(
    tmp_path, monkeypatch
) -> None:
    """A replace that renames then raises: temp is gone, published data survives."""
    db = _seeded_database(tmp_path / "app.db")
    real_replace = backup_store.os.replace

    def replace_then_fail(src, dst):
        real_replace(src, dst)  # the rename actually completes ...
        raise OSError("simulated error after a completed rename")

    monkeypatch.setattr(backup_store.os, "replace", replace_then_fail)

    with pytest.raises(OSError) as info:
        db.create_maintenance_backup(operation="manual")

    err = info.value
    assert "simulated error after a completed rename" in str(err)
    # No staged ``*.partial-*`` artifact survives (it was renamed away) and no
    # cleanup note is attached (nothing was left behind to report).
    files = _backup_dir_files(db)
    assert [p for p in files if ".partial-" in p.name] == []
    assert _notes(err) == ""
    # The published data file is preserved - never deleted by staged cleanup -
    # and holds the verified snapshot ...
    published = [p for p in files if p.name.endswith(".db")]
    assert len(published) == 1
    assert published[0].exists()
    assert _games_in_file(published[0]) == 1
    # ... but without metadata the backup is not a success and not listable.
    assert db.list_maintenance_backups() == []
    db.close()
