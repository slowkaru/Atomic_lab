"""Group 1 restore preconditions: schema admission, disk admission and quiescence.

Covers the ALPHA audit findings, all on disposable ``tmp_path`` databases:

* ALPHA-03 - a restore must reject an older, newer, foreign or structurally
  incomplete database instead of silently accepting (and never migrating) it.
* ALPHA-07 - a restore must check disk space on the *destination* volume before
  it changes any file, so it can always keep a rollback copy.
* ALPHA-11 - a restore must retry unresolved independent handles and abort if
  any remain, then drain every registered reader/writer before replacing the
  target.

No production database is touched; full volumes are simulated by substituting
the measured free space rather than by filling a real disk.
"""

from __future__ import annotations

import sqlite3
import threading
import types
from pathlib import Path

import pytest

from atomic_lab.storage import backup as backup_store
from atomic_lab.storage import database as database_module
from atomic_lab.storage.backup import (
    BackupError,
    check_restore_admission,
    create_verified_backup,
    estimate_restore_bytes,
)
from atomic_lab.storage.database import (
    SCHEMA_VERSION,
    Database,
    SharedReadersBusy,
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _free_space(free: int):
    """A ``shutil.disk_usage`` stand-in so a full volume can be simulated."""
    return types.SimpleNamespace(total=free, used=0, free=free)


def _games(db: Database) -> int:
    return int(db.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])


def _seeded_database(path) -> Database:
    """A migrated file database holding one committed game."""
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


def _snapshot(db: Database, path) -> Path:
    path = Path(path)
    create_verified_backup(db.connection, path)
    return path


def _set_user_version(path, version: int) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(f"PRAGMA user_version = {int(version)}")
        connection.commit()
    finally:
        connection.close()


def _add_second_game(db: Database) -> None:
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO games(white, black, result, initial_fen, pgn, source)
            VALUES ('carol', 'dave', '0-1', 'startpos', '1. d4', 'test')
            """
        )


def _assert_no_restore_artifacts(directory: Path) -> None:
    leftovers = [
        p
        for p in directory.iterdir()
        if ".restore-" in p.name or ".pre-restore-" in p.name
    ]
    assert leftovers == [], f"restore left temporary files behind: {leftovers}"


def _target_fingerprint(db: Database, path: Path) -> tuple:
    """A logical fingerprint of the live target: version plus per-table counts.

    A rejected restore must leave the live database exactly as it was: the same
    schema version, the same rows in every essential table, and no stray
    rollback/staging sidecars. (The live ``-wal``/``-shm`` sidecars may briefly
    close and reopen as the shared handle is cycled, so equality is asserted on
    the *data*, not on raw sidecar bytes.)
    """
    version = int(db.connection.execute("PRAGMA user_version").fetchone()[0])
    tables = (
        "games",
        "move_analyses",
        "quizzes",
        "quiz_attempts",
        "settings",
        "explanation_cache",
    )
    counts = tuple(
        (table, int(db.connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]))
        for table in tables
    )
    return (version, counts)


def _mutate(path, *statements: str) -> None:
    """Apply ``statements`` to an on-disk candidate as an extra connection."""
    connection = sqlite3.connect(str(path))
    try:
        for statement in statements:
            connection.execute(statement)
        connection.commit()
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# ALPHA-03 - restore schema validation
# --------------------------------------------------------------------------- #

def test_restore_defaults_to_current_schema_version(tmp_path) -> None:
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")

    # No explicit expected_schema_version: the current version is assumed.
    report = db.restore_from_backup(snapshot)

    assert report.schema_version == SCHEMA_VERSION
    assert _games(db) == 1
    db.close()


def test_restore_rejects_older_schema(tmp_path) -> None:
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    _set_user_version(snapshot, SCHEMA_VERSION - 1)  # a v12 database

    with pytest.raises(BackupError, match="schema version"):
        db.restore_from_backup(snapshot)

    assert _games(db) == 1
    assert db.connection.execute("SELECT 1").fetchone()[0] == 1
    db.close()


def test_restore_rejects_newer_schema(tmp_path) -> None:
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    _set_user_version(snapshot, SCHEMA_VERSION + 1)  # a future v14 database

    with pytest.raises(BackupError, match="schema version"):
        db.restore_from_backup(snapshot)

    assert _games(db) == 1
    db.close()


def test_restore_rejects_foreign_database(tmp_path) -> None:
    db = _seeded_database(tmp_path / "app.db")
    foreign = tmp_path / "foreign.db"
    connection = sqlite3.connect(str(foreign))
    try:
        connection.execute("CREATE TABLE unrelated(x INTEGER)")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(BackupError):
        db.restore_from_backup(foreign)

    assert _games(db) == 1
    db.close()


def test_restore_rejects_foreign_database_reporting_current_version(tmp_path) -> None:
    """A structurally foreign file that fakes the version is still refused."""
    db = _seeded_database(tmp_path / "app.db")
    foreign = tmp_path / "foreign-v13.db"
    connection = sqlite3.connect(str(foreign))
    try:
        connection.execute("CREATE TABLE unrelated(x INTEGER)")
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(BackupError, match="required table"):
        db.restore_from_backup(foreign)

    assert _games(db) == 1
    db.close()


def test_restore_rejects_missing_essential_table(tmp_path) -> None:
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    connection = sqlite3.connect(str(snapshot))
    try:
        connection.execute("DROP TABLE games")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(BackupError, match="required table"):
        db.restore_from_backup(snapshot)

    assert _games(db) == 1
    db.close()


# --------------------------------------------------------------------------- #
# ALPHA-03 (Group 1R) - structural schema validation
# --------------------------------------------------------------------------- #

def test_restore_accepts_correct_v13_schema(tmp_path) -> None:
    """A well-formed v13 database is accepted and the replacement actually runs."""
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    _add_second_game(db)
    assert _games(db) == 2

    report = db.restore_from_backup(snapshot)

    assert report.verified is True
    assert report.schema_version == SCHEMA_VERSION
    assert _games(db) == 1
    db.close()


def test_restore_rejects_missing_required_column(tmp_path) -> None:
    """Tables present but a required column lost is still refused."""
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    before = _target_fingerprint(db, tmp_path / "app.db")
    _mutate(snapshot, "ALTER TABLE games RENAME COLUMN source TO source_x")

    with pytest.raises(BackupError, match="missing required columns"):
        db.restore_from_backup(snapshot)

    assert _target_fingerprint(db, tmp_path / "app.db") == before
    _assert_no_restore_artifacts(tmp_path)
    db.close()


def test_restore_rejects_incorrect_essential_table_structure(tmp_path) -> None:
    """A same-named but structurally different essential table is refused."""
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    before = _target_fingerprint(db, tmp_path / "app.db")
    _mutate(
        snapshot,
        "DROP TABLE settings",
        "CREATE TABLE settings(not_a_key INTEGER)",
    )

    with pytest.raises(BackupError, match="settings"):
        db.restore_from_backup(snapshot)

    assert _target_fingerprint(db, tmp_path / "app.db") == before
    _assert_no_restore_artifacts(tmp_path)
    db.close()


def test_restore_rejects_missing_migration_maintenance_table(tmp_path) -> None:
    """The v13 structural metadata table must be present."""
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    before = _target_fingerprint(db, tmp_path / "app.db")
    _mutate(snapshot, "DROP TABLE migration_maintenance")

    with pytest.raises(BackupError, match="required table: migration_maintenance"):
        db.restore_from_backup(snapshot)

    assert _target_fingerprint(db, tmp_path / "app.db") == before
    _assert_no_restore_artifacts(tmp_path)
    db.close()


def test_restore_rejects_missing_migration_maintenance_metadata(tmp_path) -> None:
    """The table may exist but must carry its singleton metadata row."""
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    before = _target_fingerprint(db, tmp_path / "app.db")
    _mutate(snapshot, "DELETE FROM migration_maintenance")

    with pytest.raises(BackupError, match="exactly one row"):
        db.restore_from_backup(snapshot)

    assert _target_fingerprint(db, tmp_path / "app.db") == before
    _assert_no_restore_artifacts(tmp_path)
    db.close()


def test_restore_rejects_wrong_migration_target_version(tmp_path) -> None:
    """A singleton row that claims the wrong target version is refused."""
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    before = _target_fingerprint(db, tmp_path / "app.db")
    _mutate(snapshot, "UPDATE migration_maintenance SET target_version = 99 WHERE id = 1")

    with pytest.raises(BackupError, match="target_version must be"):
        db.restore_from_backup(snapshot)

    assert _target_fingerprint(db, tmp_path / "app.db") == before
    _assert_no_restore_artifacts(tmp_path)
    db.close()


# --------------------------------------------------------------------------- #
# ALPHA-07 - restore disk-space admission
# --------------------------------------------------------------------------- #

def test_estimate_restore_bytes_sums_target_and_backup_with_margin() -> None:
    assert estimate_restore_bytes(100, 50, safety_margin=0.0) == 150
    assert estimate_restore_bytes(100, 50, safety_margin=0.1) == 165


def test_backup_and_target_on_same_volume_are_not_double_counted() -> None:
    """Only the *new* rollback + staging copies are required, not the inputs."""
    assert estimate_restore_bytes(1000, 400, safety_margin=0.0) == 1400


def test_restore_refused_when_volume_full(tmp_path, monkeypatch) -> None:
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    monkeypatch.setattr(backup_store, "disk_usage", lambda _p: _free_space(0))

    with pytest.raises(BackupError, match="insufficient disk space"):
        db.restore_from_backup(snapshot)

    assert _games(db) == 1
    assert db.connection.execute("SELECT 1").fetchone()[0] == 1
    _assert_no_restore_artifacts(tmp_path)
    db.close()


def test_restore_refused_when_destination_insufficient(tmp_path, monkeypatch) -> None:
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    target_bytes = (tmp_path / "app.db").stat().st_size
    backup_bytes = snapshot.stat().st_size
    # Enough to copy the two files once, but below the safety-margin estimate.
    monkeypatch.setattr(
        backup_store,
        "disk_usage",
        lambda _p: _free_space(target_bytes + backup_bytes),
    )

    with pytest.raises(BackupError, match="insufficient disk space"):
        db.restore_from_backup(snapshot)

    assert _games(db) == 1
    _assert_no_restore_artifacts(tmp_path)
    db.close()


def test_restore_admission_targets_destination_not_source_volume(
    tmp_path, monkeypatch
) -> None:
    """A full *source* volume must not block a restore; the destination decides."""
    dest = tmp_path / "vol_dest"
    src = tmp_path / "vol_src"
    dest.mkdir()
    src.mkdir()
    db = _seeded_database(dest / "app.db")
    snapshot = _snapshot(db, src / "snap.db")
    _add_second_game(db)
    assert _games(db) == 2

    def fake_usage(path):
        return _free_space(0 if "vol_src" in str(path) else 10 ** 12)

    monkeypatch.setattr(backup_store, "disk_usage", fake_usage)

    report = db.restore_from_backup(snapshot)

    assert report.verified is True
    assert _games(db) == 1  # the restore actually ran
    db.close()


def test_restore_refused_when_destination_volume_is_full(tmp_path, monkeypatch) -> None:
    dest = tmp_path / "vol_dest"
    src = tmp_path / "vol_src"
    dest.mkdir()
    src.mkdir()
    db = _seeded_database(dest / "app.db")
    snapshot = _snapshot(db, src / "snap.db")

    def fake_usage(path):
        return _free_space(0 if "vol_dest" in str(path) else 10 ** 12)

    monkeypatch.setattr(backup_store, "disk_usage", fake_usage)

    with pytest.raises(BackupError, match="insufficient disk space"):
        db.restore_from_backup(snapshot)

    assert _games(db) == 1
    _assert_no_restore_artifacts(dest)
    db.close()


def test_check_restore_admission_returns_required_bytes(tmp_path) -> None:
    required = check_restore_admission(
        tmp_path, target_bytes=100, backup_bytes=50, free_bytes=10 ** 9, safety_margin=0.0
    )
    assert required == 150


# --------------------------------------------------------------------------- #
# ALPHA-11 - restore quiescence
# --------------------------------------------------------------------------- #

def _hold_reader(db: Database, opener, *, ready: threading.Event, release: threading.Event):
    """Run ``with opener() as _`` on a worker thread until ``release`` is set."""
    errors: list[BaseException] = []

    def body() -> None:
        try:
            with opener():
                ready.set()
                release.wait(5.0)
        except BaseException as exc:  # pragma: no cover - surfaced to the caller
            errors.append(exc)

    thread = threading.Thread(target=body)
    thread.start()
    assert ready.wait(5.0), "the reader/writer never entered its lease"
    return thread, errors


def test_active_shared_reader_blocks_restore(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(database_module, "SHARED_READER_DRAIN_TIMEOUT", 0.2)
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")

    ready, release = threading.Event(), threading.Event()
    thread, errors = _hold_reader(db, db.shared_read, ready=ready, release=release)
    try:
        with pytest.raises(SharedReadersBusy):
            db.restore_from_backup(snapshot)
        assert _games(db) == 1
    finally:
        release.set()
        thread.join(5.0)

    assert errors == []
    assert db.connection.execute("SELECT 1").fetchone()[0] == 1
    db.close()


def test_independent_reader_blocks_restore(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(database_module, "SHARED_READER_DRAIN_TIMEOUT", 0.2)
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")

    ready, release = threading.Event(), threading.Event()
    thread, errors = _hold_reader(db, db.read_connection, ready=ready, release=release)
    try:
        with pytest.raises(SharedReadersBusy):
            db.restore_from_backup(snapshot)
        assert _games(db) == 1
    finally:
        release.set()
        thread.join(5.0)

    assert errors == []
    db.close()


def test_independent_writer_blocks_restore(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(database_module, "SHARED_READER_DRAIN_TIMEOUT", 0.2)
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")

    ready, release = threading.Event(), threading.Event()
    thread, errors = _hold_reader(db, db.write_connection, ready=ready, release=release)
    try:
        with pytest.raises(SharedReadersBusy):
            db.restore_from_backup(snapshot)
        assert _games(db) == 1
    finally:
        release.set()
        thread.join(5.0)

    assert errors == []
    db.close()


class _NeverCloses:
    def close(self) -> None:  # pragma: no cover - deliberately always fails
        raise RuntimeError("handle still open")


class _ClosesOnRetry:
    """Fails its first ``close()`` (as a leaked handle would), then succeeds."""

    def __init__(self) -> None:
        self.calls = 0

    def close(self) -> None:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("first close failed")


def test_restore_aborts_when_unresolved_handle_remains(tmp_path) -> None:
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")

    # Simulate an independent handle whose physical close failed: the real
    # registry path records it and keeps its reader lease counted.
    db._register_reader()
    with pytest.raises(RuntimeError):
        db._close_independent_connection(_NeverCloses())

    try:
        with pytest.raises(SharedReadersBusy, match="could not be closed"):
            db.restore_from_backup(snapshot)
        # Aborted before the lease: the shared connection is untouched.
        assert _games(db) == 1
        assert db.connection.execute("SELECT 1").fetchone()[0] == 1
    finally:
        with db._unresolved_lock:
            db._unresolved_connections.clear()
        with db._readers_lock:
            db._active_readers = 0
        db.close()


def test_restore_runs_cleanup_before_drain_and_then_proceeds(tmp_path) -> None:
    db = _seeded_database(tmp_path / "app.db")
    snapshot = _snapshot(db, tmp_path / "snap.db")
    _add_second_game(db)
    assert _games(db) == 2

    # A leaked handle whose close fails once: only the pre-drain cleanup can
    # close it. If cleanup ran *after* the drain, the drain would time out.
    db._register_reader()
    with pytest.raises(RuntimeError):
        db._close_independent_connection(_ClosesOnRetry())
    assert db._unresolved_connections, "the failed close was not tracked"

    report = db.restore_from_backup(snapshot)

    assert report.verified is True
    assert _games(db) == 1  # rolled back to the snapshot -> replacement ran
    assert db._unresolved_connections == []
    assert db.connection.execute("SELECT 1").fetchone()[0] == 1
    db.close()
