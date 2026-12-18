"""Phase 8: production backups, disk-space admission, restoration and retention.

Phase 7 gave the database a single cross-process owner. Phase 8 protects the
data that owner is responsible for: every risky maintenance operation
(migration, shadow-index build, index publication, large import) is now routed
through a centralized disk-space admission check and, when the database holds
real content, takes a *verified* backup first. Backups are written with SQLite's
Online Backup API to a temporary file, integrity-checked there, and only then
published atomically; restoration validates the backup before touching the live
file and can always roll back; retention never deletes the newest or the only
verified backup.

Everything here runs on disposable databases. Full volumes are simulated by
substituting the measured free space (``disk_usage``) rather than by filling a
real disk, so no production data is ever put at risk. Production activation of
the staged v12 -> v13 upgrade stays disabled
(``MIGRATION_UPGRADE_ENABLED = False``); the migration scenarios run against
throwaway copies, never the production database.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import types
from contextlib import contextmanager
from pathlib import Path

import chess.pgn
import pytest

from atomic_lab.config import BACKUP_RETENTION
from atomic_lab.domain.game import GameSession
from atomic_lab.importing import pgn_importer
from atomic_lab.importing.pgn_importer import (
    ImportAdmissionError,
    import_pgn_file,
    store_pgn_text,
)
from atomic_lab.review.pgn import export_session
from atomic_lab.storage import backup as backup_store
from atomic_lab.storage import database as database_module
from atomic_lab.storage.backup import (
    BackupError,
    check_backup_admission,
    check_disk_admission,
    check_import_admission,
    create_verified_backup,
    list_verified_backups,
    prune_backups,
    read_backup_metadata,
    require_free_space,
    verify_backup,
)
from atomic_lab.storage.database import (
    MIGRATION_UPGRADE_ENABLED,
    SCHEMA_VERSION,
    Database,
)
from atomic_lab.storage.process_lock import DatabaseProcessLock, ProcessLockTimeout
from atomic_lab.storage.repositories import ImportRepository


LEGACY = "idx_explorer_position_key"
SHADOW = "idx_explorer_position_key_v12"
COVERING = (
    "position_key",
    "first_occurrence",
    "game_id",
    "result",
    "played_move",
    "played_san",
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _free_space(free: int):
    """A ``shutil.disk_usage`` stand-in so a full volume can be simulated."""
    return types.SimpleNamespace(total=free, used=0, free=free)


def _games(db: Database) -> int:
    return int(db.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])


def _imported_games(db: Database) -> int:
    return int(
        db.connection.execute("SELECT COUNT(*) FROM imported_games").fetchone()[0]
    )


def _seeded_database(path) -> Database:
    """A migrated file database holding one committed game and one import job."""
    db = Database(str(path))
    db.migrate()
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO games(white, black, result, initial_fen, pgn, source)
            VALUES ('alice', 'bob', '1-0', 'startpos', '1. e4', 'test')
            """
        )
        connection.execute(
            """
            INSERT INTO import_jobs(source_kind, source_name, status)
            VALUES ('file', 'sample.pgn', 'complete')
            """
        )
    return db


def _atomic_pgn(white: str, moves: tuple[str, ...] = ("e2e4", "e7e5")) -> str:
    game = chess.pgn.Game()
    game.headers["Event"] = "Test"
    game.headers["White"] = white
    game.headers["Black"] = "Bob"
    game.headers["Result"] = "*"
    game.headers["Variant"] = "Atomic"
    node = game
    for uci in moves:
        node = node.add_variation(chess.Move.from_uci(uci))
    return str(game)


def _session(moves: tuple[str, ...]) -> GameSession:
    session = GameSession()
    for move in moves:
        session.play(move)
    return session


def _store(db: Database, job_id: int, moves: tuple[str, ...], *, white: str) -> None:
    pgn = export_session(
        _session(moves),
        white=white,
        black="Opponent",
        result="1-0",
        extra_headers={"Date": "2025.01.01", "Site": "test"},
    )
    stored, _ = store_pgn_text(
        pgn, ImportRepository(db), job_id=job_id, source_kind="local_pgn"
    )
    assert stored


def _open_corpus(path: Path) -> Database:
    """A migrated file database holding two fully indexed games."""
    db = Database(str(path))
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    job_id = ImportRepository(db).create_job("local_pgn", "corpus.pgn")
    _store(db, job_id, ("e2e4",), white="Alpha")
    _store(db, job_id, ("d2d4",), white="Beta")
    return db


def _index_names(db: Database) -> set[str]:
    with db.read_connection() as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }


def _make_populated_v12(path: Path) -> None:
    """Build a finished database, strip v13 metadata and relabel it v12.

    Reproduces a healthy, *populated* pre-v13 database so a migration has real
    content to protect and the Phase 8 backup/admission gate is exercised.
    """
    db = Database(str(path))
    db.migrate()
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO games(white, black, result, initial_fen, pgn, source)
            VALUES ('legacy', 'user', '1-0', 'startpos', '1. e4', 'test')
            """
        )
    db.connection.execute("DROP TABLE IF EXISTS migration_bootstrap")
    db.connection.execute("DROP TABLE IF EXISTS migration_maintenance")
    db.connection.execute("PRAGMA user_version = 12")
    db.connection.commit()
    db.close()


def _publish(db: Database, backup_dir: Path, name: str, *, mtime: float):
    """Publish a verified backup and pin its mtime so ordering is deterministic."""
    path = backup_dir / name
    create_verified_backup(db.connection, path)
    os.utime(path, (mtime, mtime))
    return path


@contextmanager
def _held_database_lock(path):
    """Hold the cross-process mutex for ``path`` on a *different* thread.

    A Windows mutex is thread-affine, so both the acquisition and the release
    run on the holder thread; the yielded body runs on the caller's thread while
    the lock is held elsewhere.
    """
    lock = DatabaseProcessLock(path)
    acquired = threading.Event()
    release = threading.Event()
    outcome: dict[str, bool] = {}

    def hold() -> None:
        result = lock.acquire(5.0)
        outcome["acquired"] = result.acquired
        acquired.set()
        release.wait(10.0)
        lock.release()
        lock.close()

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert acquired.wait(10.0), "the holder thread never acquired the mutex"
    assert outcome.get("acquired"), "the holder thread failed to acquire the mutex"
    try:
        yield
    finally:
        release.set()
        thread.join(10.0)


class _InterruptingSource:
    """A connection wrapper whose backup dies partway through the write."""

    def __init__(self, real: sqlite3.Connection) -> None:
        self._real = real

    def execute(self, sql, *args, **kwargs):
        return self._real.execute(sql, *args, **kwargs)

    def backup(self, target, *args, **kwargs):  # pragma: no cover - always raises
        target.execute("CREATE TABLE interrupted_marker(x)")
        target.commit()
        raise sqlite3.OperationalError("simulated interruption during backup")


# --------------------------------------------------------------------------- #
# 1. Backup creation and verification
# --------------------------------------------------------------------------- #

def test_verified_backup_records_metadata_and_integrity(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"

    metadata = create_verified_backup(db.connection, destination, operation="migration")

    assert destination.exists()
    assert metadata.verified is True
    assert metadata.operation == "migration"
    assert metadata.schema_version == SCHEMA_VERSION
    assert metadata.size_bytes == destination.stat().st_size
    assert metadata.integrity_check  # a real integrity result was recorded

    reloaded = read_backup_metadata(destination)
    assert reloaded is not None
    assert reloaded.verified is True and reloaded.operation == "migration"
    assert reloaded.size_bytes == metadata.size_bytes
    db.close()


def test_verify_backup_runs_integrity_check_and_flags_corruption(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    good = tmp_path / "backups" / "good.db"
    create_verified_backup(db.connection, good)

    report = verify_backup(
        good,
        expected_schema_version=SCHEMA_VERSION,
        expected_counts={"games": 1},
        quick_check=True,
        integrity_check=True,
    )
    assert report.quick_check == "ok"
    assert report.integrity_check == "ok"
    assert report.counts["games"] == 1

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is definitely not a sqlite database")
    with pytest.raises(BackupError):
        verify_backup(corrupt, integrity_check=True)
    db.close()


def test_verified_backup_is_consistent_with_live_wal(tmp_path):
    """A raw file copy would lose uncheckpointed WAL rows; the backup API must not."""
    db = _seeded_database(tmp_path / "app.db")
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO games(white, black, result, initial_fen, pgn, source)
            VALUES ('carol', 'dave', '0-1', 'startpos', '1. d4', 'test')
            """
        )
    destination = tmp_path / "backups" / "wal.db"
    create_verified_backup(db.connection, destination)

    report = verify_backup(
        destination,
        expected_schema_version=SCHEMA_VERSION,
        expected_counts={"games": 2},
        quick_check=True,
        integrity_check=True,
    )
    assert report.counts["games"] == 2
    db.close()


def test_interrupted_backup_publishes_nothing_and_keeps_the_database(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"

    with pytest.raises(sqlite3.OperationalError):
        create_verified_backup(_InterruptingSource(db.connection), destination)

    # Nothing was published, no temporary file was left behind, and the source
    # database is untouched.
    assert not destination.exists()
    assert list_verified_backups(destination.parent) == []
    leftovers = list(destination.parent.iterdir())
    assert leftovers == [], leftovers
    assert _games(db) == 1
    db.close()


def test_backup_under_ownership_is_admitted_and_published(tmp_path):
    db = _seeded_database(tmp_path / "app.db")

    metadata = db.create_maintenance_backup(operation="manual")

    assert metadata is not None and metadata.verified is True
    backups = db.list_maintenance_backups()
    assert [Path(metadata.path)] == backups
    assert read_backup_metadata(backups[0]).verified is True
    db.close()


# --------------------------------------------------------------------------- #
# 2. Centralized disk-space admission
# --------------------------------------------------------------------------- #

def test_require_free_space_never_silently_skips(tmp_path):
    with pytest.raises(BackupError):
        require_free_space(tmp_path, 1024, free_bytes=1023)
    assert require_free_space(tmp_path, 1024, free_bytes=1024) == 1024


def test_backup_admission_enforces_a_safety_margin(tmp_path):
    # No margin: the exact requirement is admitted, one byte short is refused.
    assert check_backup_admission(tmp_path, database_bytes=1000, free_bytes=1000) == 1000
    with pytest.raises(BackupError):
        check_backup_admission(tmp_path, database_bytes=1000, free_bytes=999)
    # With a margin the requirement grows, so "just enough" is no longer enough.
    with pytest.raises(BackupError):
        check_backup_admission(
            tmp_path, database_bytes=1000, free_bytes=1000, safety_margin=0.10
        )


def test_disk_admission_accounts_for_temporary_and_existing_bytes(tmp_path):
    with pytest.raises(BackupError):
        check_disk_admission(
            tmp_path, explorer_rows=1_000_000, database_bytes=10 * 1024 ** 3, free_bytes=0
        )
    with pytest.raises(BackupError):
        check_import_admission(tmp_path, source_bytes=1_000_000, free_bytes=0)


def test_backup_is_refused_when_the_volume_is_full(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    monkeypatch.setattr(backup_store, "disk_usage", lambda _p: _free_space(0))

    with pytest.raises(BackupError):
        db.create_maintenance_backup()

    assert db.list_maintenance_backups() == []
    assert _games(db) == 1  # committed user data preserved
    db.close()


def test_maintenance_admission_is_never_skipped(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    monkeypatch.setattr(backup_store, "disk_usage", lambda _p: _free_space(0))
    with pytest.raises(BackupError):
        db.check_maintenance_admission("shadow-index build", explorer_rows=10)
    db.close()


# --------------------------------------------------------------------------- #
# 3. Import admission
# --------------------------------------------------------------------------- #

def test_import_admission_rejects_over_the_storage_limit(tmp_path):
    with pytest.raises(BackupError):
        check_import_admission(
            tmp_path, source_bytes=1_000_000, database_bytes=0, max_database_bytes=1
        )


def test_import_is_refused_before_any_game_is_stored(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    source = tmp_path / "one.pgn"
    source.write_text(_atomic_pgn("Alice"), encoding="utf-8")
    before_games = _games(db)
    before_imported = _imported_games(db)

    # The projected database size would blow a one-byte storage limit.
    monkeypatch.setattr(pgn_importer, "MAX_DATABASE_BYTES", 1)
    with pytest.raises(ImportAdmissionError):
        import_pgn_file(source, db)

    assert _imported_games(db) == before_imported
    assert _games(db) == before_games
    # No half-created job was left behind either.
    assert db.connection.execute("SELECT COUNT(*) FROM import_jobs").fetchone()[0] == 1
    db.close()


def test_import_is_refused_when_the_volume_is_full(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    source = tmp_path / "one.pgn"
    source.write_text(_atomic_pgn("Alice"), encoding="utf-8")
    monkeypatch.setattr(backup_store, "disk_usage", lambda _p: _free_space(0))

    with pytest.raises(ImportAdmissionError):
        import_pgn_file(source, db)

    assert _imported_games(db) == 0
    db.close()


def test_rejected_import_preserves_a_previously_imported_corpus(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    first = tmp_path / "first.pgn"
    first.write_text("\n\n".join([_atomic_pgn("Alice"), _atomic_pgn("Bob")]), encoding="utf-8")
    import_pgn_file(first, db)
    committed = _imported_games(db)
    assert committed == 2

    second = tmp_path / "second.pgn"
    second.write_text(_atomic_pgn("Carol"), encoding="utf-8")
    monkeypatch.setattr(backup_store, "disk_usage", lambda _p: _free_space(0))
    with pytest.raises(ImportAdmissionError):
        import_pgn_file(second, db)

    assert _imported_games(db) == committed
    db.close()


# --------------------------------------------------------------------------- #
# 4. Index-build and migration admission
# --------------------------------------------------------------------------- #

def test_shadow_index_build_is_refused_when_the_volume_is_full(tmp_path, monkeypatch):
    db = _open_corpus(tmp_path / "corpus.db")
    monkeypatch.setattr(backup_store, "disk_usage", lambda _p: _free_space(0))

    with db.write_connection() as worker:
        with pytest.raises(BackupError):
            db.build_shadow_explorer_index(worker)

    names = _index_names(db)
    assert SHADOW not in names
    assert LEGACY in names
    db.close()


def test_migration_upgrade_stays_disabled():
    assert MIGRATION_UPGRADE_ENABLED is False


def test_migration_is_refused_when_the_volume_is_full(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    _make_populated_v12(path)
    db = Database(str(path), _allow_unprotected_upgrade=True)
    monkeypatch.setattr(backup_store, "disk_usage", lambda _p: _free_space(0))

    with pytest.raises(BackupError):
        db.migrate()

    assert db.schema_version() == 12  # the upgrade never ran
    db.close()


def test_migration_takes_a_verified_backup_before_upgrading(tmp_path):
    path = tmp_path / "legacy.db"
    _make_populated_v12(path)
    db = Database(str(path), _allow_unprotected_upgrade=True)

    db.migrate()

    assert db.schema_version() == SCHEMA_VERSION
    backups = db.list_maintenance_backups()
    assert backups, "the migration ran without taking a protective backup"
    metadata = read_backup_metadata(backups[0])
    assert metadata is not None and metadata.verified is True
    db.close()


# --------------------------------------------------------------------------- #
# 5. Restoration
# --------------------------------------------------------------------------- #

def test_restoration_replaces_the_database_and_verifies(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    snapshot = tmp_path / "backups" / "snap.db"
    create_verified_backup(db.connection, snapshot)
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO games(white, black, result, initial_fen, pgn, source)
            VALUES ('carol', 'dave', '0-1', 'startpos', '1. d4', 'test')
            """
        )
    assert _games(db) == 2

    report = db.restore_from_backup(snapshot)

    assert report.verified is True
    assert report.schema_version == SCHEMA_VERSION
    assert _games(db) == 1  # rolled back to the snapshot
    assert (
        db.connection.execute("SELECT white FROM games").fetchone()[0] == "alice"
    )
    db.close()


def test_restoration_refuses_a_corrupt_backup_and_preserves_the_database(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a database")

    with pytest.raises(BackupError):
        db.restore_from_backup(corrupt)

    assert _games(db) == 1
    db.close()


def test_interrupted_restoration_rolls_back_to_the_previous_database(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    snapshot = tmp_path / "backups" / "snap.db"
    create_verified_backup(db.connection, snapshot)
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO games(white, black, result, initial_fen, pgn, source)
            VALUES ('carol', 'dave', '0-1', 'startpos', '1. d4', 'test')
            """
        )
    assert _games(db) == 2

    real_verify = backup_store.verify_backup
    calls = {"n": 0}

    def flaky(path, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:  # the post-replacement verification is interrupted
            raise BackupError("simulated interruption after replacement")
        return real_verify(path, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", flaky)

    with pytest.raises(BackupError):
        db.restore_from_backup(snapshot)

    # The rollback copy was put back: the *pre-restore* database survives.
    assert _games(db) == 2
    db.close()


def test_restoration_waits_for_cross_process_ownership(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    snapshot = tmp_path / "backups" / "snap.db"
    create_verified_backup(db.connection, snapshot)
    monkeypatch.setattr(database_module, "CROSS_PROCESS_WRITE_TIMEOUT", 0.2)

    with _held_database_lock(db.path):
        with pytest.raises(ProcessLockTimeout):
            db.restore_from_backup(snapshot)

    # Nothing was replaced while another owner held the database.
    assert _games(db) == 1
    db.close()


def test_backup_creation_waits_for_cross_process_ownership(tmp_path, monkeypatch):
    db = _seeded_database(tmp_path / "app.db")
    monkeypatch.setattr(database_module, "CROSS_PROCESS_WRITE_TIMEOUT", 0.2)

    with _held_database_lock(db.path):
        with pytest.raises(ProcessLockTimeout):
            db.create_maintenance_backup()

    assert db.list_maintenance_backups() == []
    assert _games(db) == 1
    db.close()


# --------------------------------------------------------------------------- #
# 6. Retention
# --------------------------------------------------------------------------- #

def test_retention_never_deletes_the_only_backup(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    backup_dir = tmp_path / "backups"
    _publish(db, backup_dir, "only.db", mtime=1000)

    assert prune_backups(backup_dir, keep=0) == []
    assert [p.name for p in list_verified_backups(backup_dir)] == ["only.db"]
    db.close()


def test_retention_never_deletes_the_newest_backup(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    backup_dir = tmp_path / "backups"
    _publish(db, backup_dir, "old.db", mtime=1000)
    _publish(db, backup_dir, "mid.db", mtime=2000)
    newest = _publish(db, backup_dir, "new.db", mtime=3000)

    deleted = prune_backups(backup_dir, keep=1)

    remaining = list_verified_backups(backup_dir)
    assert newest in remaining
    assert [p.name for p in remaining] == ["new.db"]
    # Deletion proceeds newest-of-the-old first.
    assert [p.name for p in deleted] == ["mid.db", "old.db"]
    db.close()


def test_retention_never_deletes_a_protected_backup(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    backup_dir = tmp_path / "backups"
    oldest = _publish(db, backup_dir, "old.db", mtime=1000)
    _publish(db, backup_dir, "mid.db", mtime=2000)
    newest = _publish(db, backup_dir, "new.db", mtime=3000)

    deleted = prune_backups(backup_dir, keep=1, protect=[oldest])

    remaining = {p.name for p in list_verified_backups(backup_dir)}
    assert oldest.name in remaining
    assert newest.name in remaining
    assert [p.name for p in deleted] == ["mid.db"]
    db.close()


def test_retention_reclaims_incomplete_backup_files_safely(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True)
    partial = backup_dir / "atomic-lab-20240101T000000Z-migration-deadbeef.db.partial-cafe"
    partial.write_bytes(b"half-written backup")
    good = _publish(db, backup_dir, "good.db", mtime=1000)

    deleted = prune_backups(backup_dir, keep=1)

    assert partial in deleted
    assert not partial.exists()
    assert good.exists()  # the single verified backup is untouched
    db.close()


def test_database_retention_uses_the_configurable_default(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    backup_dir = db.backup_dir
    assert backup_dir is not None
    for index, name in enumerate(("a.db", "b.db", "c.db", "d.db")):
        _publish(db, backup_dir, name, mtime=1000 + index)

    deleted = db.prune_maintenance_backups()

    remaining = list_verified_backups(backup_dir)
    assert len(remaining) == min(BACKUP_RETENTION, 4)
    assert len(deleted) == 4 - len(remaining)
    db.close()
