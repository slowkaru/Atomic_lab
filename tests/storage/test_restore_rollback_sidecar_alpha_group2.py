"""Group 2 restore safety: reliable rollback snapshots and fail-closed sidecars.

Covers the two remaining ALPHA audit findings for ``restore_backup_file``, all on
disposable ``tmp_path`` databases (never the production database):

* ALPHA-04 - the rollback copy of the current target must be a *real* snapshot:
  a raw :func:`shutil.copyfile` of a live WAL database's main file silently
  misses every committed transaction still resident in ``-wal``. The restore now
  snapshots the target with SQLite's Online Backup API, consolidates and
  integrity/schema-verifies it, and only then replaces anything. A corrupt
  target cannot yield such a snapshot, so its main file and sidecars are
  preserved as *raw* recovery copies (clearly not a guaranteed rollback); if
  neither a verified snapshot nor a complete recovery set exists the restore
  aborts rather than inventing a guarantee.
* ALPHA-05 - a stale ``-wal`` / ``-shm`` sidecar must never survive into a
  published restore: every required removal is checked, the path re-verified and
  the restore aborted with a clear :class:`BackupError` (naming the path and
  cause) rather than reporting success with a stale sidecar beside the new main
  file.

Failure injection is deterministic (monkeypatched ``unlink`` / ``os.replace`` /
``verify_backup``); nothing relies on timing or sleeps.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from shutil import copyfile

import pytest

from atomic_lab.storage import backup as backup_store
from atomic_lab.storage.backup import (
    BackupError,
    RestoreRecovery,
    restore_backup_file,
)
from atomic_lab.storage.database import (
    SCHEMA_VERSION,
    Database,
    _REQUIRED_RESTORE_SCHEMA,
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _values(path, sql: str) -> list:
    """Rows of the first column of ``sql`` from ``path``."""
    connection = sqlite3.connect(str(path))
    try:
        return [row[0] for row in connection.execute(sql).fetchall()]
    finally:
        connection.close()


def _integrity(path) -> str:
    return str(_values(path, "PRAGMA integrity_check")[0])


def _simple_database(path, *, version: int = 13, rows=()) -> Path:
    """A small, valid, self-contained database (schema + labelled rows)."""
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, label TEXT)")
        for label in rows:
            connection.execute("INSERT INTO items(label) VALUES (?)", (label,))
        connection.execute(f"PRAGMA user_version = {int(version)}")
        connection.commit()
    finally:
        connection.close()
    return Path(path)


def _open_wal_database(path):
    """A live WAL database whose newest committed rows live only in ``-wal``.

    The schema and first row are checkpointed into the main file; the two later
    rows are then committed while ``wal_autocheckpoint`` is disabled, so they
    reside solely in the ``-wal`` sidecar. The connection is returned *open* -
    the caller owns its lifetime - so the uncheckpointed WAL is preserved.
    """
    connection = sqlite3.connect(str(path))
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA wal_autocheckpoint = 0")
    connection.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)")
    connection.execute("INSERT INTO notes(body) VALUES ('flushed')")
    connection.commit()
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.execute("INSERT INTO notes(body) VALUES ('wal-only-1')")
    connection.execute("INSERT INTO notes(body) VALUES ('wal-only-2')")
    connection.commit()
    return connection


def _replicate_live_wal(source, target) -> None:
    """Copy a live WAL database (main file + ``-wal``) to ``target``.

    Reproduces a target whose committed data is still only in its write-ahead
    log, as it would be after a process crashed mid-session: the main file alone
    is an *older* consistent image and the newer rows are in the ``-wal``.
    """
    copyfile(source, target)
    wal = Path(f"{source}-wal")
    if wal.exists():
        copyfile(wal, Path(f"{target}-wal"))


def _block_unlink(monkeypatch, blocked: Path, error: OSError) -> None:
    """Make identity-bound and ordinary unlink operations fail for one path."""
    real = Path.unlink
    blocked = Path(blocked)

    def patched(self, *args, **kwargs):
        if Path(self) == blocked:
            raise error
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", patched)
    real_identity_unlink = backup_store._unlink_by_identity

    def patched_identity(path, expected):
        if Path(path) == blocked:
            raise error
        return real_identity_unlink(path, expected)

    monkeypatch.setattr(backup_store, "_unlink_by_identity", patched_identity)


def _persist_unlink(monkeypatch, blocked: Path) -> None:
    """Make unlink silently *not* delete one path (a lying delete)."""
    real = Path.unlink
    blocked = Path(blocked)

    def patched(self, *args, **kwargs):
        if Path(self) == blocked:
            return None
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", patched)
    real_identity_unlink = backup_store._unlink_by_identity

    def patched_identity(path, expected):
        if Path(path) == blocked:
            return None
        return real_identity_unlink(path, expected)

    monkeypatch.setattr(backup_store, "_unlink_by_identity", patched_identity)


def _plant_owned_sidecars_before_restore(monkeypatch, target: Path) -> None:
    """Provide pre-existing sidecars in the immutable ownership inventory."""
    snapshot = target.with_name(f"{target.name}.test-recovery")
    version = backup_store._schema_version_of(target)
    backup_store.create_rollback_snapshot(target, snapshot)
    backup_store._fsync_file(snapshot)
    backup_store._verify_snapshot(snapshot, version)
    Path(f"{target}-wal").write_bytes(b"stale-wal")
    Path(f"{target}-shm").write_bytes(b"stale-shm")
    recovery = RestoreRecovery(
        snapshot=snapshot, verified=True, schema_version=version
    )
    monkeypatch.setattr(
        backup_store, "_prepare_recovery", lambda *args, **kwargs: recovery
    )


def _fail_verify_after_publish(monkeypatch) -> dict:
    """Make the *second* ``verify_backup`` call fail (the post-replacement one)."""
    real = backup_store.verify_backup
    calls = {"n": 0}

    def flaky(path, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise BackupError("simulated post-replacement verification failure")
        return real(path, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", flaky)
    return calls


# --------------------------------------------------------------------------- #
# ALPHA-04 - the rollback snapshot is a real snapshot
# --------------------------------------------------------------------------- #

def test_rollback_snapshot_captures_committed_wal_transactions(tmp_path):
    """A raw main-file copy loses uncheckpointed rows; the snapshot keeps them."""
    target = tmp_path / "live.db"
    connection = _open_wal_database(target)
    try:
        wal = Path(f"{target}-wal")
        assert wal.exists() and wal.stat().st_size > 0

        # The defect this fixes: a raw copy of the main file alone misses the
        # committed rows still resident in -wal.
        raw = tmp_path / "raw.db"
        copyfile(target, raw)
        raw_rows = set(_values(raw, "SELECT body FROM notes"))
        assert raw_rows == {"flushed"}, raw_rows  # the newer rows were lost

        snapshot = tmp_path / "rollback.db"
        backup_store.create_rollback_snapshot(target, snapshot)

        assert set(_values(snapshot, "SELECT body FROM notes")) == {
            "flushed",
            "wal-only-1",
            "wal-only-2",
        }
    finally:
        connection.close()


def test_rollback_snapshot_is_consolidated_and_self_contained(tmp_path):
    target = tmp_path / "live.db"
    connection = _open_wal_database(target)
    try:
        snapshot = tmp_path / "rollback.db"
        backup_store.create_rollback_snapshot(target, snapshot)

        assert snapshot.exists()
        assert not Path(f"{snapshot}-wal").exists()
        assert not Path(f"{snapshot}-shm").exists()
        assert _integrity(snapshot) == "ok"
    finally:
        connection.close()


def test_rollback_snapshot_is_integrity_and_schema_verified(tmp_path):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("a",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)

    assert backup_store._verify_snapshot(snapshot, 13) == 13
    with pytest.raises(BackupError):
        backup_store._verify_snapshot(snapshot, 99)  # incompatible schema version


def test_verify_snapshot_rejects_a_corrupt_file(tmp_path):
    corrupt = tmp_path / "snapshot.db"
    corrupt.write_bytes(b"this is not a database")
    with pytest.raises(BackupError):
        backup_store._verify_snapshot(corrupt)


def test_create_rollback_snapshot_refuses_an_unreadable_source(tmp_path):
    source = tmp_path / "broken.db"
    source.write_bytes(b"not a database at all")
    with pytest.raises(BackupError):
        backup_store.create_rollback_snapshot(source, tmp_path / "rollback.db")


def test_prepare_recovery_uses_a_verified_snapshot_for_a_healthy_target(tmp_path):
    target = tmp_path / "live.db"
    connection = _open_wal_database(target)
    try:
        recovery = backup_store._prepare_recovery(target, "tok")

        assert isinstance(recovery, RestoreRecovery)
        assert recovery.verified is True
        assert recovery.snapshot is not None and recovery.snapshot.exists()
        assert recovery.artifacts == ()
        # The snapshot captured the committed, uncheckpointed WAL rows.
        assert set(_values(recovery.snapshot, "SELECT body FROM notes")) == {
            "flushed",
            "wal-only-1",
            "wal-only-2",
        }
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# ALPHA-04 - corrupt / unreadable target: raw recovery, never a false guarantee
# --------------------------------------------------------------------------- #

def test_prepare_recovery_preserves_raw_copies_for_a_corrupt_target(tmp_path):
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    wal = Path(f"{target}-wal")
    shm = Path(f"{target}-shm")
    wal.write_bytes(b"stale-wal-bytes")
    shm.write_bytes(b"stale-shm-bytes")

    recovery = backup_store._prepare_recovery(target, "tok")

    assert recovery.verified is False
    assert recovery.snapshot is None
    # The corrupt target and *both* sidecars were preserved as separate copies.
    assert len(recovery.artifacts) == 3
    assert target.exists() and wal.exists() and shm.exists()  # originals kept
    for artifact in recovery.artifacts:
        assert artifact.exists()

    # Every copy's SHA-256 is recorded against its original path.
    assert set(recovery.hashes) == {str(target), str(wal), str(shm)}
    main_copy = target.with_name(f"{target.name}.recovery-tok")
    assert set(recovery.artifacts) == {
        main_copy,
        Path(f"{main_copy}-wal"),
        Path(f"{main_copy}-shm"),
    }
    for source, copy in (
        (target, main_copy),
        (wal, Path(f"{main_copy}-wal")),
        (shm, Path(f"{main_copy}-shm")),
    ):
        assert recovery.hashes[str(source)] == backup_store._sha256(copy)

    assert recovery.manifest is not None and recovery.manifest.exists()
    data = json.loads(recovery.manifest.read_text(encoding="utf-8"))
    assert data["kind"] == "raw-recovery"
    assert "not a verified rollback snapshot" in data["note"]


def test_raw_recovery_is_never_claimed_as_a_guaranteed_rollback(tmp_path):
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    recovery = backup_store._prepare_recovery(target, "tok")
    assert recovery.verified is False

    notes = backup_store._recovery_notes(
        recovery, replaced=False, sidecar_removed=False, repaired=False
    )
    text = " ".join(notes)
    assert "raw recovery" in text
    assert "not a verified rollback snapshot" in text
    assert "NOT claimed" in text


def test_prepare_recovery_aborts_when_no_recovery_set_can_be_written(tmp_path, monkeypatch):
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")

    def exploding_copyfile(*args, **kwargs):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(backup_store, "copyfile", exploding_copyfile)

    with pytest.raises(BackupError):
        backup_store._prepare_recovery(target, "tok")

    # No half-written raw recovery artifacts were left behind.
    assert not list(tmp_path.glob("*.recovery-*"))


def test_restore_aborts_when_neither_snapshot_nor_recovery_set_exists(tmp_path, monkeypatch):
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))

    def exploding_copyfile(*args, **kwargs):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(backup_store, "copyfile", exploding_copyfile)

    with pytest.raises(BackupError):
        restore_backup_file(backup, target)

    # The corrupt target was not silently discarded.
    assert target.read_bytes() == b"not a database"


# --------------------------------------------------------------------------- #
# ALPHA-04 - rollback execution restores every committed row
# --------------------------------------------------------------------------- #

def test_failure_after_replacement_reinstates_every_committed_wal_row(tmp_path, monkeypatch):
    live = tmp_path / "live.db"
    connection = _open_wal_database(live)
    try:
        target = tmp_path / "target.db"
        _replicate_live_wal(live, target)
    finally:
        connection.close()
    assert Path(f"{target}-wal").exists()

    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("restored",))
    _fail_verify_after_publish(monkeypatch)

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # The rollback reinstated the previous database, including the rows that
    # only ever lived in the target's -wal.
    assert set(_values(target, "SELECT body FROM notes")) == {
        "flushed",
        "wal-only-1",
        "wal-only-2",
    }
    # ... and the reinstated database is independently integrity-verified.
    assert _integrity(target) == "ok"
    # The original failure is kept as a diagnostic on the raised error.
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "contents were re-verified, but rollback was not accepted as repaired" in notes
    assert "repair acceptance was withheld" in notes


def test_recovery_snapshot_is_preserved_when_rollback_cannot_complete(tmp_path, monkeypatch):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_verify_after_publish(monkeypatch)

    # Fail the rollback *rename* (the second os.replace; the first is the
    # publish) so the previous database cannot be reinstated this time.
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise PermissionError(13, "the target is locked")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # The verified rollback snapshot is preserved rather than deleted, and the
    # error says so explicitly instead of claiming success.
    preserved = list(tmp_path.glob("*.pre-restore-*"))
    assert preserved, "the rollback snapshot was deleted before rollback succeeded"
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "could not be reinstated" in notes


# --------------------------------------------------------------------------- #
# ALPHA-05 - fail-closed sidecar cleanup
# --------------------------------------------------------------------------- #

def test_remove_required_sidecars_removes_both_sidecars(tmp_path):
    target = tmp_path / "app.db"
    target.write_bytes(b"db")
    wal = Path(f"{target}-wal")
    shm = Path(f"{target}-shm")
    wal.write_bytes(b"w")
    shm.write_bytes(b"s")

    removed: list[Path] = []
    backup_store._remove_required_sidecars(target, removed=removed)

    assert not wal.exists() and not shm.exists()
    assert removed == [wal, shm]


def test_remove_required_sidecars_skips_absent_sidecars(tmp_path):
    target = tmp_path / "app.db"
    target.write_bytes(b"db")
    removed: list[Path] = []
    backup_store._remove_required_sidecars(target, removed=removed)
    assert removed == []


def test_remove_required_sidecars_raises_when_wal_removal_is_blocked(tmp_path, monkeypatch):
    target = tmp_path / "app.db"
    target.write_bytes(b"db")
    wal = Path(f"{target}-wal")
    shm = Path(f"{target}-shm")
    wal.write_bytes(b"w")
    shm.write_bytes(b"s")
    _block_unlink(monkeypatch, wal, PermissionError(13, "Access is denied"))

    removed: list[Path] = []
    with pytest.raises(BackupError) as info:
        backup_store._remove_required_sidecars(target, removed=removed)

    assert str(wal) in str(info.value)
    assert "Access is denied" in str(info.value)
    # Fail-closed: nothing removed, and -shm was not even attempted.
    assert removed == []
    assert wal.exists() and shm.exists()


def test_remove_required_sidecars_raises_when_shm_removal_is_blocked(tmp_path, monkeypatch):
    target = tmp_path / "app.db"
    target.write_bytes(b"db")
    wal = Path(f"{target}-wal")
    shm = Path(f"{target}-shm")
    wal.write_bytes(b"w")
    shm.write_bytes(b"s")
    _block_unlink(monkeypatch, shm, PermissionError(13, "Access is denied"))

    removed: list[Path] = []
    with pytest.raises(BackupError) as info:
        backup_store._remove_required_sidecars(target, removed=removed)

    assert str(shm) in str(info.value)
    # The first (WAL) sidecar was removed before the second failed.
    assert removed == [wal]
    assert not wal.exists() and shm.exists()


def test_remove_required_sidecars_raises_when_a_deleted_sidecar_persists(tmp_path, monkeypatch):
    target = tmp_path / "app.db"
    target.write_bytes(b"db")
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"w")
    _persist_unlink(monkeypatch, wal)  # unlink "succeeds" but the file remains

    removed: list[Path] = []
    with pytest.raises(BackupError) as info:
        backup_store._remove_required_sidecars(target, removed=removed)

    assert "still present" in str(info.value)
    assert removed == []


def test_restore_removes_stale_sidecars_before_publishing(tmp_path, monkeypatch):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _plant_owned_sidecars_before_restore(monkeypatch, target)

    restore_backup_file(backup, target)

    assert _values(target, "SELECT label FROM items") == ["new"]
    assert not Path(f"{target}-wal").exists()
    assert not Path(f"{target}-shm").exists()


def test_restore_aborts_before_publishing_when_a_required_sidecar_remains(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _plant_owned_sidecars_before_restore(monkeypatch, target)
    _block_unlink(monkeypatch, Path(f"{target}-wal"), PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # The failure names the offending path and the underlying reason.
    assert f"{target}-wal" in str(info.value)
    assert "Access is denied" in str(info.value)
    # No new database was published, and no staging file was left behind.
    assert _values(target, "SELECT label FROM items") == ["old"]
    assert not list(tmp_path.glob("*.restore-*"))


def test_partial_sidecar_cleanup_keeps_the_previous_database_recoverable(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old-a", "old-b"))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _plant_owned_sidecars_before_restore(monkeypatch, target)
    # The first sidecar (-wal) deletes; the second (-shm) is blocked.
    _block_unlink(monkeypatch, Path(f"{target}-shm"), PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError):
        restore_backup_file(backup, target)

    # The old target's only committed data was NOT silently destroyed: the
    # verified rollback snapshot was reinstated.
    assert set(_values(target, "SELECT label FROM items")) == {"old-a", "old-b"}
    assert _integrity(target) == "ok"


def test_permission_error_on_cleanup_surfaces_as_a_restore_failure(tmp_path, monkeypatch):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _plant_owned_sidecars_before_restore(monkeypatch, target)
    _block_unlink(monkeypatch, Path(f"{target}-shm"), PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError):
        restore_backup_file(backup, target)

    # A restore that could not clean its sidecars never reports success.
    assert _values(target, "SELECT label FROM items") != ["new"]


def test_corrupt_target_restore_cleans_sidecars_and_discards_raw_copies(tmp_path):
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    Path(f"{target}-wal").write_bytes(b"stale-wal")
    Path(f"{target}-shm").write_bytes(b"stale-shm")
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))

    metadata = restore_backup_file(backup, target)

    assert metadata.verified is True
    assert _values(target, "SELECT label FROM items") == ["new"]
    assert not Path(f"{target}-wal").exists()
    assert not Path(f"{target}-shm").exists()
    # Raw recovery copies are only kept until the restore is confirmed.
    assert not list(tmp_path.glob("*.recovery-*"))
    assert not list(tmp_path.glob("*.manifest.json"))


# --------------------------------------------------------------------------- #
# Group 2R - additional fixtures/helpers
# --------------------------------------------------------------------------- #

def _mutate(path, *statements: str) -> None:
    """Apply ``statements`` to an on-disk database as an extra connection."""
    connection = sqlite3.connect(str(path))
    try:
        for statement in statements:
            connection.execute(statement)
        connection.commit()
    finally:
        connection.close()


def _migrated_database(path) -> Path:
    """A real, fully-migrated v13 database (every required table/column)."""
    db = Database(str(path))
    db.migrate()
    db.close()
    return Path(path)


def _fail_rollback_replace(monkeypatch, *, error: OSError | None = None) -> None:
    """Fail the *second* :func:`os.replace` (the rollback publish, not the restore)."""
    real_replace = os.replace
    calls = {"n": 0}
    failure = error or PermissionError(13, "the target is locked")

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise failure
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)


def _verify_snapshot_fails_on(monkeypatch, target: Path) -> None:
    """Make ``_verify_snapshot`` fail only when asked to verify ``target``.

    The staging copy (``*.rollback-*``) and the rollback snapshot
    (``*.pre-restore-*``) are verified through the real implementation; only the
    *published* replacement is refused, deterministically simulating a
    post-publication verification failure.
    """
    real = backup_store._verify_snapshot

    def flaky(path, *args, **kwargs):
        if Path(path) == Path(target):
            raise BackupError("simulated post-publication verification failure")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(backup_store, "_verify_snapshot", flaky)


class _WindowsSharingViolation(PermissionError):
    """A ``PermissionError`` carrying a Windows ``winerror`` (sharing violation)."""

    winerror = 32


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [self._row] if self._row is not None else []


class _FakeConnection:
    """A stand-in connection returning crafted ``PRAGMA`` results."""

    def __init__(self, checkpoint_row, mode_row):
        self._checkpoint_row = checkpoint_row
        self._mode_row = mode_row

    def execute(self, sql, *args):
        statement = sql.strip().upper()
        if statement.startswith("PRAGMA WAL_CHECKPOINT"):
            return _FakeCursor(self._checkpoint_row)
        if statement.startswith("PRAGMA JOURNAL_MODE"):
            return _FakeCursor(self._mode_row)
        return _FakeCursor(None)

    def commit(self):
        pass

    def close(self):
        pass


def _patch_consolidate_connection(monkeypatch, path: Path, checkpoint_row, mode_row) -> None:
    """Return crafted PRAGMA results for ``path`` only; delegate everything else."""
    real_connect = sqlite3.connect
    wanted = str(Path(path))

    def fake_connect(target, *args, **kwargs):
        if str(target) == wanted:
            return _FakeConnection(checkpoint_row, mode_row)
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", fake_connect)


# --------------------------------------------------------------------------- #
# Correction 1 - complete required-schema validation in rollback snapshots
# --------------------------------------------------------------------------- #

def test_verify_snapshot_validates_the_complete_required_schema(tmp_path):
    """Every structural defect (table/column/metadata/version) is refused."""
    good = _migrated_database(tmp_path / "app.db")
    snapshot = tmp_path / "snap.db"
    backup_store.create_rollback_snapshot(good, snapshot)

    assert (
        backup_store._verify_snapshot(snapshot, SCHEMA_VERSION, _REQUIRED_RESTORE_SCHEMA)
        == SCHEMA_VERSION
    )

    missing_table = tmp_path / "missing_table.db"
    copyfile(snapshot, missing_table)
    _mutate(missing_table, "DROP TABLE games")
    with pytest.raises(BackupError, match="required table: games"):
        backup_store._verify_snapshot(
            missing_table, SCHEMA_VERSION, _REQUIRED_RESTORE_SCHEMA
        )

    missing_column = tmp_path / "missing_column.db"
    copyfile(snapshot, missing_column)
    _mutate(missing_column, "ALTER TABLE games RENAME COLUMN source TO source_x")
    with pytest.raises(BackupError, match="missing required columns"):
        backup_store._verify_snapshot(
            missing_column, SCHEMA_VERSION, _REQUIRED_RESTORE_SCHEMA
        )

    no_metadata = tmp_path / "no_metadata.db"
    copyfile(snapshot, no_metadata)
    _mutate(no_metadata, "DELETE FROM migration_maintenance")
    with pytest.raises(BackupError, match="exactly one row"):
        backup_store._verify_snapshot(
            no_metadata, SCHEMA_VERSION, _REQUIRED_RESTORE_SCHEMA
        )

    wrong_version = tmp_path / "wrong_version.db"
    copyfile(snapshot, wrong_version)
    _mutate(
        wrong_version,
        "UPDATE migration_maintenance SET target_version = 99 WHERE id = 1",
    )
    with pytest.raises(BackupError, match="target_version must be"):
        backup_store._verify_snapshot(
            wrong_version, SCHEMA_VERSION, _REQUIRED_RESTORE_SCHEMA
        )


def test_prepare_recovery_never_reports_a_structurally_incompatible_snapshot_verified(
    tmp_path,
):
    """A readable but structurally wrong target is not a *verified* recovery."""
    target = _migrated_database(tmp_path / "app.db")
    _mutate(target, "ALTER TABLE games RENAME COLUMN source TO source_x")

    recovery = backup_store._prepare_recovery(target, "tok", _REQUIRED_RESTORE_SCHEMA)

    assert recovery.verified is False
    assert recovery.snapshot is None
    assert recovery.artifacts  # fell back to raw recovery copies


# --------------------------------------------------------------------------- #
# Correction 2 - journal preservation and manifest integrity
# --------------------------------------------------------------------------- #

def test_prepare_recovery_preserves_a_hot_journal(tmp_path):
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    journal = Path(f"{target}-journal")
    journal.write_bytes(b"hot-journal-bytes")

    recovery = backup_store._prepare_recovery(target, "tok")

    assert recovery.verified is False
    main_copy = target.with_name(f"{target.name}.recovery-tok")
    assert set(recovery.artifacts) == {main_copy, Path(f"{main_copy}-journal")}
    assert journal.exists()  # the original was not consumed
    assert recovery.hashes[str(journal)] == backup_store._sha256(
        Path(f"{main_copy}-journal")
    )


def test_raw_recovery_manifest_records_path_size_and_hash(tmp_path):
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    journal = Path(f"{target}-journal")
    journal.write_bytes(b"journal")
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"wal")

    recovery = backup_store._prepare_recovery(target, "tok")

    assert recovery.manifest is not None and recovery.manifest.exists()
    data = json.loads(recovery.manifest.read_text(encoding="utf-8"))
    entries = {entry["source"]: entry for entry in data["artifacts"]}
    assert set(entries) == {str(target), str(journal), str(wal)}
    for source, entry in entries.items():
        copy_path = Path(entry["copy"])
        assert copy_path.exists()
        assert entry["size"] == copy_path.stat().st_size
        assert entry["sha256"] == backup_store._sha256(copy_path)
        assert recovery.hashes[source] == entry["sha256"]


def test_remove_required_sidecars_removes_a_hot_journal(tmp_path):
    target = tmp_path / "app.db"
    target.write_bytes(b"db")
    journal = Path(f"{target}-journal")
    journal.write_bytes(b"j")

    removed: list[Path] = []
    backup_store._remove_required_sidecars(target, removed=removed)

    assert removed == [journal]
    assert not journal.exists()


def test_restore_removes_a_stale_journal_before_publishing(tmp_path, monkeypatch):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    snapshot = target.with_name(f"{target.name}.test-recovery")
    backup_store.create_rollback_snapshot(target, snapshot)
    backup_store._verify_snapshot(snapshot, 13)
    journal = Path(f"{target}-journal")
    journal.write_bytes(b"stale-journal")
    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)
    monkeypatch.setattr(
        backup_store, "_prepare_recovery", lambda *args, **kwargs: recovery
    )

    restore_backup_file(backup, target)

    assert _values(target, "SELECT label FROM items") == ["new"]
    assert not Path(f"{target}-journal").exists()


# --------------------------------------------------------------------------- #
# Correction 3 - never consume the only verified snapshot prematurely
# --------------------------------------------------------------------------- #

def test_rollback_keeps_the_snapshot_when_post_publication_verification_fails(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_verify_after_publish(monkeypatch)  # the main restore's verify fails...
    _verify_snapshot_fails_on(monkeypatch, target)  # ... and so does the rollback's

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # Publication succeeded (the snapshot content is in place) ...
    assert _values(target, "SELECT label FROM items") == ["old"]
    # ... but verification failed, so the original verified snapshot was kept.
    snapshots = list(tmp_path.glob("*.pre-restore-*"))
    assert snapshots, "the verified snapshot was consumed before it was verified"
    assert _integrity(snapshots[0]) == "ok"  # and it is still valid
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "preserved at" in notes


# --------------------------------------------------------------------------- #
# Correction 4 - strict rollback sidecar cleanup
# --------------------------------------------------------------------------- #

def test_restore_previous_target_keeps_snapshot_when_wal_removal_is_blocked(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"stale-wal")
    _block_unlink(monkeypatch, wal, PermissionError(13, "Access is denied"))

    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)
    outcome = backup_store._restore_previous_target(target, recovery)

    assert outcome.attempted is True
    assert outcome.repaired is False
    assert snapshot.exists()  # never consumed
    assert wal.exists()  # not published over
    assert _values(target, "SELECT label FROM items") == ["old"]


def test_restore_previous_target_keeps_snapshot_when_journal_removal_is_blocked(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)
    journal = Path(f"{target}-journal")
    journal.write_bytes(b"stale-journal")
    _block_unlink(monkeypatch, journal, PermissionError(13, "Access is denied"))

    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)
    outcome = backup_store._restore_previous_target(target, recovery)

    assert outcome.repaired is False
    assert snapshot.exists()
    assert journal.exists()


def test_restore_previous_target_keeps_snapshot_on_partial_cleanup(tmp_path, monkeypatch):
    """-wal deletes but -shm cannot: the rollback aborts and the snapshot survives."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"stale-wal")
    shm = Path(f"{target}-shm")
    shm.write_bytes(b"stale-shm")
    _block_unlink(monkeypatch, shm, PermissionError(13, "Access is denied"))

    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)
    outcome = backup_store._restore_previous_target(target, recovery)

    assert outcome.repaired is False
    assert snapshot.exists()
    assert not wal.exists()  # the first sidecar was removed before the failure
    assert shm.exists()


# --------------------------------------------------------------------------- #
# Correction 5 - consolidation result verification
# --------------------------------------------------------------------------- #

def test_consolidate_snapshot_rejects_a_busy_checkpoint(tmp_path, monkeypatch):
    target = tmp_path / "snap.db"
    _simple_database(target, version=13, rows=("a",))
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"wal")
    journal = Path(f"{target}-journal")
    journal.write_bytes(b"journal")
    _patch_consolidate_connection(monkeypatch, target, (1, 0, 0), ("delete",))

    with pytest.raises(BackupError, match="busy"):
        backup_store._consolidate_snapshot(target)

    # An unsuccessful consolidation never silently discards the sidecars.
    assert wal.exists() and journal.exists()


def test_consolidate_snapshot_rejects_uncheckpointed_frames(tmp_path, monkeypatch):
    target = tmp_path / "snap.db"
    _simple_database(target, version=13, rows=("a",))
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"wal")
    _patch_consolidate_connection(monkeypatch, target, (0, 3, 1), ("delete",))

    with pytest.raises(BackupError, match="uncheckpointed frame"):
        backup_store._consolidate_snapshot(target)

    assert wal.exists()


def test_consolidate_snapshot_rejects_an_unexpected_journal_mode(tmp_path, monkeypatch):
    target = tmp_path / "snap.db"
    _simple_database(target, version=13, rows=("a",))
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"wal")
    _patch_consolidate_connection(monkeypatch, target, (0, 0, 0), ("wal",))

    with pytest.raises(BackupError, match="delete journal mode"):
        backup_store._consolidate_snapshot(target)

    assert wal.exists()


def test_consolidate_snapshot_publishes_a_verified_self_contained_file(tmp_path):
    """A confirmed consolidation is independently re-opened and verified."""
    target = tmp_path / "live.db"
    connection = _open_wal_database(target)
    try:
        snapshot = tmp_path / "snap.db"
        backup_store.create_rollback_snapshot(target, snapshot)

        assert not Path(f"{snapshot}-wal").exists()
        assert not Path(f"{snapshot}-journal").exists()
        backup_store._require_self_contained(snapshot)  # does not raise
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Correction 6 - actionable rollback failure diagnostics
# --------------------------------------------------------------------------- #

def test_rollback_permission_error_is_attached_to_the_original_restore_error(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_verify_after_publish(monkeypatch)
    _fail_rollback_replace(monkeypatch, error=PermissionError(13, "the target is locked"))

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # The original restore error is preserved, not replaced by a rollback error.
    assert "simulated post-replacement verification failure" in str(info.value)
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "rollback publication of the staging copy failed" in notes
    assert str(target) in notes
    assert "errno=13" in notes
    # A failed rollback is never reported as a successful recovery.
    assert "could not be reinstated" in notes
    assert "reinstated from a verified rollback snapshot and re-verified" not in notes
    # The verified snapshot is preserved and its location is reported.
    assert list(tmp_path.glob("*.pre-restore-*"))


def test_rollback_windows_sharing_violation_is_reported_with_winerror(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_verify_after_publish(monkeypatch)
    _fail_rollback_replace(
        monkeypatch,
        error=_WindowsSharingViolation(13, "The process cannot access the file"),
    )

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "rollback" in notes
    assert "WinError=32" in notes
    assert "errno=13" in notes


# =========================================================================== #
# Group 2S - final backup/restore corrections
# =========================================================================== #

# --------------------------------------------------------------------------- #
# Correction 1 - raw recovery requires a persisted manifest
# --------------------------------------------------------------------------- #

def _fail_manifest_write(monkeypatch) -> None:
    """Make ``Path.write_text`` raise on any ``*.manifest.json`` write."""
    real = Path.write_text

    def patched(self, data, *args, **kwargs):
        if str(self).endswith(".manifest.json"):
            raise OSError(28, "No space left on device")
        return real(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", patched)


def test_raw_recovery_manifest_write_failure_aborts_restore(tmp_path, monkeypatch):
    """A manifest that cannot be written means raw recovery is not established."""
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a sqlite database")
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_manifest_write(monkeypatch)

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # The destructive restore never ran: the corrupt target is untouched.
    assert target.read_bytes() == b"not a sqlite database"
    # The failure names the manifest and the underlying error.
    assert "manifest" in str(info.value).lower()
    # The recovery copies already written are preserved, not deleted.
    copies = list(tmp_path.glob("*.recovery-*"))
    assert copies, "recovery copies should be preserved after a manifest failure"


def test_raw_recovery_manifest_failure_is_not_reported_as_verified(tmp_path, monkeypatch):
    """A manifest failure must never surface as a successful recovery set."""
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a sqlite database")
    _fail_manifest_write(monkeypatch)

    with pytest.raises(BackupError):
        backup_store._preserve_raw_recovery(target, "tok")

    # No manifest was published.
    assert not list(tmp_path.glob("*.manifest.json"))


# --------------------------------------------------------------------------- #
# Correction 2 - flush failures prevent publication
# --------------------------------------------------------------------------- #

def test_fsync_file_raises_on_open_failure(tmp_path, monkeypatch):
    path = tmp_path / "data.db"
    path.write_bytes(b"x")
    real_open = os.open

    def patched(p, *args, **kwargs):
        if str(p) == str(path):
            raise OSError(2, "No such file or directory")
        return real_open(p, *args, **kwargs)

    monkeypatch.setattr(os, "open", patched)

    with pytest.raises(BackupError) as info:
        backup_store._fsync_file(path)

    assert "cannot open" in str(info.value)
    assert isinstance(info.value.__cause__, OSError)


def test_fsync_file_raises_on_fsync_failure(tmp_path, monkeypatch):
    path = tmp_path / "data.db"
    path.write_bytes(b"x")

    def patched(fd, *args, **kwargs):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "fsync", patched)

    with pytest.raises(BackupError) as info:
        backup_store._fsync_file(path)

    assert "failed to flush" in str(info.value)
    assert isinstance(info.value.__cause__, OSError)


def test_rollback_staging_flush_failure_keeps_original_snapshot(tmp_path, monkeypatch):
    """A staging flush failure must not publish the staging file or consume the snapshot."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_verify_after_publish(monkeypatch)  # force the rollback path
    real_fsync = backup_store._fsync_file

    def patched(path, *args, **kwargs):
        if ".rollback-" in Path(path).name:
            raise BackupError(
                f"failed to flush {path} to disk before publishing: simulated"
            )
        return real_fsync(path, *args, **kwargs)

    monkeypatch.setattr(backup_store, "_fsync_file", patched)

    with pytest.raises(BackupError):
        restore_backup_file(backup, target)

    # The only verified rollback snapshot is still on disk.
    snapshots = list(tmp_path.glob("*.pre-restore-*"))
    assert snapshots, "the verified rollback snapshot must survive a staging flush failure"
    # No staging copy was published or left behind.
    assert not list(tmp_path.glob("*.rollback-*"))


def test_snapshot_flush_failure_never_uses_unflushed_snapshot(tmp_path, monkeypatch):
    """An unflushed pre-restore snapshot is discarded; raw recovery is used instead."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    real_fsync = backup_store._fsync_file

    def patched(path, *args, **kwargs):
        if ".pre-restore-" in Path(path).name:
            raise BackupError(
                f"failed to flush {path} to disk before publishing: simulated"
            )
        return real_fsync(path, *args, **kwargs)

    monkeypatch.setattr(backup_store, "_fsync_file", patched)

    result = restore_backup_file(backup, target)

    # The restore still succeeded (via raw-recovery fallback) ...
    assert result.verified is True
    # ... but the unflushed snapshot was never left behind as a verified snapshot.
    assert not list(tmp_path.glob("*.pre-restore-*"))


# --------------------------------------------------------------------------- #
# Correction 3 - structured OS diagnostics for rollback sidecar failures
# --------------------------------------------------------------------------- #

def _fail_verify_and_plant_sidecar(monkeypatch, target: Path, suffix: str, data: bytes) -> None:
    """Make the post-replacement ``verify_backup`` plant a sidecar, then fail."""
    real = backup_store.verify_backup
    calls = {"n": 0}

    def flaky(path, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            Path(f"{target}{suffix}").write_bytes(data)
            raise BackupError("simulated post-replacement verification failure")
        return real(path, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", flaky)


def test_rollback_wal_permission_error_carries_errno_in_diagnostics(tmp_path, monkeypatch):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"stale-wal")
    _block_unlink(monkeypatch, wal, PermissionError(13, "Access is denied"))

    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)
    outcome = backup_store._restore_previous_target(target, recovery)

    assert outcome.repaired is False
    joined = " ".join(outcome.diagnostics)
    assert "sidecar cleanup" in joined
    assert "errno=13" in joined
    assert str(wal) in joined


def test_rollback_journal_sharing_violation_carries_winerror(tmp_path, monkeypatch):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)
    journal = Path(f"{target}-journal")
    journal.write_bytes(b"stale-journal")
    _block_unlink(
        monkeypatch,
        journal,
        _WindowsSharingViolation(13, "The process cannot access the file"),
    )

    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)
    outcome = backup_store._restore_previous_target(target, recovery)

    assert outcome.repaired is False
    joined = " ".join(outcome.diagnostics)
    assert "sidecar cleanup" in joined
    assert "errno=13" in joined
    assert "WinError=32" in joined


def test_rollback_partial_sidecar_cleanup_reports_the_failing_sidecar(tmp_path, monkeypatch):
    """-wal is removed but -shm fails: the diagnostic names -shm with errno."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"stale-wal")
    shm = Path(f"{target}-shm")
    shm.write_bytes(b"stale-shm")
    _block_unlink(monkeypatch, shm, PermissionError(13, "Access is denied"))

    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)
    outcome = backup_store._restore_previous_target(target, recovery)

    assert outcome.repaired is False
    assert not wal.exists()  # first sidecar removed before the failure
    assert shm.exists()
    joined = " ".join(outcome.diagnostics)
    assert str(shm) in joined
    assert "errno=13" in joined


def test_rollback_sidecar_diagnostics_are_attached_to_the_restore_error(tmp_path, monkeypatch):
    """The original error stays primary when rollback finds an unowned sidecar."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    wal = Path(f"{target}-wal")
    _fail_verify_and_plant_sidecar(monkeypatch, target, "-wal", b"stale")

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # The original restore failure is the primary error (not replaced).
    assert "simulated post-replacement verification failure" in str(info.value)
    # The new sidecar is preserved because rollback cannot establish ownership.
    assert wal.read_bytes() == b"stale"
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "changed identity before cleanup" in notes
    assert "rollback snapshot is preserved" in notes


# =========================================================================== #
# Group 2T - final snapshot sidecar safety correction
# =========================================================================== #
#
# A consolidated snapshot is only truly self-contained when *none* of its
# ``-wal`` / ``-journal`` / ``-shm`` sidecars survive. ``_consolidate_snapshot``
# now removes them fail-closed (after the consolidation connection is closed)
# and only then runs the independent self-contained verification, so a snapshot
# that still carries a sidecar can never be accepted as verified recovery. Every
# test below is deterministic: filesystem failures are injected by
# monkeypatching ``Path.unlink`` / ``sqlite3.connect`` - no sleeps, no timing.

def test_group2t_wal_sidecar_prevents_self_contained_verification(tmp_path):
    path = _simple_database(tmp_path / "snap.db", version=13, rows=("a",))
    Path(f"{path}-wal").write_bytes(b"wal")

    with pytest.raises(BackupError) as info:
        backup_store._require_self_contained(path)

    assert f"{path}-wal" in str(info.value)
    assert "not self-contained" in str(info.value)


def test_group2t_journal_sidecar_prevents_self_contained_verification(tmp_path):
    path = _simple_database(tmp_path / "snap.db", version=13, rows=("a",))
    Path(f"{path}-journal").write_bytes(b"journal")

    with pytest.raises(BackupError) as info:
        backup_store._require_self_contained(path)

    assert f"{path}-journal" in str(info.value)
    assert "not self-contained" in str(info.value)


def test_group2t_shm_sidecar_prevents_self_contained_verification(tmp_path):
    path = _simple_database(tmp_path / "snap.db", version=13, rows=("a",))
    Path(f"{path}-shm").write_bytes(b"shm")

    with pytest.raises(BackupError) as info:
        backup_store._require_self_contained(path)

    assert f"{path}-shm" in str(info.value)
    assert "not self-contained" in str(info.value)


def test_group2t_wal_removal_failure_aborts_consolidation(tmp_path, monkeypatch):
    target = tmp_path / "snap.db"
    _simple_database(target, version=13, rows=("a",))
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"wal")
    _patch_consolidate_connection(monkeypatch, target, (0, 0, 0), ("delete",))
    _block_unlink(monkeypatch, wal, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._consolidate_snapshot(target)

    assert "snapshot sidecar cleanup failed" in str(info.value)
    assert str(wal) in str(info.value)
    assert "Access is denied" in str(info.value)
    assert "errno=13" in str(info.value)
    assert wal.exists()  # left in place, never silently discarded


def test_group2t_journal_removal_failure_aborts_consolidation(tmp_path, monkeypatch):
    target = tmp_path / "snap.db"
    _simple_database(target, version=13, rows=("a",))
    journal = Path(f"{target}-journal")
    journal.write_bytes(b"journal")
    _patch_consolidate_connection(monkeypatch, target, (0, 0, 0), ("delete",))
    _block_unlink(monkeypatch, journal, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._consolidate_snapshot(target)

    assert "snapshot sidecar cleanup failed" in str(info.value)
    assert str(journal) in str(info.value)
    assert journal.exists()


def test_group2t_shm_removal_failure_aborts_consolidation(tmp_path, monkeypatch):
    target = tmp_path / "snap.db"
    _simple_database(target, version=13, rows=("a",))
    shm = Path(f"{target}-shm")
    shm.write_bytes(b"shm")
    _patch_consolidate_connection(monkeypatch, target, (0, 0, 0), ("delete",))
    _block_unlink(monkeypatch, shm, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._consolidate_snapshot(target)

    assert "snapshot sidecar cleanup failed" in str(info.value)
    assert str(shm) in str(info.value)
    assert shm.exists()


def test_group2t_a_delete_that_does_not_remove_the_file_aborts_consolidation(
    tmp_path, monkeypatch
):
    """A sidecar that "deletes" but persists is refused, not assumed gone."""
    target = tmp_path / "snap.db"
    _simple_database(target, version=13, rows=("a",))
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"wal")
    _patch_consolidate_connection(monkeypatch, target, (0, 0, 0), ("delete",))
    _persist_unlink(monkeypatch, wal)

    with pytest.raises(BackupError) as info:
        backup_store._consolidate_snapshot(target)

    assert "still present" in str(info.value)
    assert str(wal) in str(info.value)
    assert wal.exists()


def test_group2t_successful_cleanup_removes_all_sidecars_before_final_verification(
    tmp_path, monkeypatch
):
    target = tmp_path / "snap.db"
    _simple_database(target, version=13, rows=("a",))
    sidecars = [Path(f"{target}-{suffix}") for suffix in ("wal", "journal", "shm")]
    for sidecar in sidecars:
        sidecar.write_bytes(b"sidecar")
    _patch_consolidate_connection(monkeypatch, target, (0, 0, 0), ("delete",))

    observed: dict = {}
    real_require = backup_store._require_self_contained

    def spy(path):
        observed["sidecars_present_at_verification"] = [
            str(sidecar) for sidecar in sidecars if sidecar.exists()
        ]
        return real_require(path)

    monkeypatch.setattr(backup_store, "_require_self_contained", spy)

    backup_store._consolidate_snapshot(target)

    # All three sidecars were removed *before* the final verification ran ...
    assert observed["sidecars_present_at_verification"] == []
    # ... and none survive afterwards.
    assert not any(sidecar.exists() for sidecar in sidecars)


def test_group2t_cleanup_failure_never_yields_verified_recovery(tmp_path, monkeypatch):
    """A snapshot whose sidecars cannot be cleaned is rejected, never "verified"."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))

    def failing_strict(path):
        raise BackupError(
            f"snapshot sidecar cleanup failed for {path}-wal: "
            "simulated sharing violation (errno=13) (WinError=32)"
        )

    monkeypatch.setattr(backup_store, "_remove_snapshot_sidecars_strict", failing_strict)

    recovery = backup_store._prepare_recovery(target, "tok")

    # The invalid candidate is rejected and raw recovery is established instead.
    assert recovery.verified is False
    assert recovery.snapshot is None
    assert recovery.artifacts
    assert recovery.manifest is not None and recovery.manifest.exists()


def test_group2t_cleanup_failure_preserves_remaining_snapshot_artifacts(
    tmp_path, monkeypatch
):
    """After a cleanup failure the snapshot and unhandled sidecar stay on disk."""
    target = tmp_path / "snap.db"
    _simple_database(target, version=13, rows=("a",))
    wal = Path(f"{target}-wal")
    wal.write_bytes(b"wal")
    shm = Path(f"{target}-shm")
    shm.write_bytes(b"shm")
    _patch_consolidate_connection(monkeypatch, target, (0, 0, 0), ("delete",))
    _block_unlink(monkeypatch, shm, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError):
        backup_store._consolidate_snapshot(target)

    # The snapshot main file is preserved, the sidecar that could not be handled
    # is left for diagnosis, and the one already removed stays removed.
    assert target.exists()
    assert shm.exists()
    assert not wal.exists()


# =========================================================================== #
# Group 2U - a failed snapshot candidate is preserved, never discarded
# =========================================================================== #
#
# When ``_consolidate_snapshot`` fails (strict sidecar cleanup or final
# self-contained verification), ``_prepare_recovery`` must not delete the
# ``.pre-restore-`` candidate: it is preserved (moved to a clear unique recovery
# name, with every surviving sidecar) and recorded in the raw-recovery manifest
# as an *unverified* artifact, distinguished from the target's own copies. Every
# test drives the real ``_prepare_recovery`` catch-and-fallback path; failures
# are injected deterministically (no sleeps).

def _fail_strict_cleanup(monkeypatch, *, plant_suffix: str | None = None) -> None:
    """Make strict snapshot cleanup fail for any candidate.

    Optionally leaves a sidecar beside the candidate first, reproducing the
    Group 2T scenario where a ``-wal`` / ``-journal`` / ``-shm`` survives.
    """
    def patched(path):
        if plant_suffix is not None:
            Path(f"{path}{plant_suffix}").write_bytes(b"candidate-sidecar")
        raise BackupError(
            f"snapshot sidecar cleanup failed for {path}{plant_suffix or ''}: "
            "simulated sharing violation (errno=13) (WinError=32)"
        )

    monkeypatch.setattr(backup_store, "_remove_snapshot_sidecars_strict", patched)


def _candidate_recovery(target: Path, token: str = "tok") -> Path:
    return target.with_name(f"{target.name}.failed-candidate-{token}")


def _manifest_entries(recovery) -> list[dict]:
    data = json.loads(recovery.manifest.read_text(encoding="utf-8"))
    return data["artifacts"]


def test_group2u_prepare_recovery_preserves_candidate_on_strict_cleanup_failure(
    tmp_path, monkeypatch
):
    """The catch-and-fallback path preserves the candidate and records it."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")

    recovery = backup_store._prepare_recovery(target, "tok")

    assert recovery.verified is False
    assert recovery.snapshot is None
    assert recovery.manifest is not None and recovery.manifest.exists()
    roles = {entry["role"] for entry in _manifest_entries(recovery)}
    assert roles == {"snapshot-candidate", "target"}


def test_group2u_failed_candidate_main_snapshot_survives(tmp_path, monkeypatch):
    """The candidate main file is preserved under a clear, unique recovery name."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")

    recovery = backup_store._prepare_recovery(target, "tok")

    candidate = _candidate_recovery(target)
    assert candidate.exists() and candidate.stat().st_size > 0
    assert candidate in recovery.artifacts
    # The failed ``.pre-restore-`` file never lingers to be mistaken for a
    # verified snapshot - it was moved to the recovery name above.
    assert not list(tmp_path.glob("*.pre-restore-*"))


def test_group2u_failed_candidate_sidecars_survive(tmp_path, monkeypatch):
    """A surviving candidate sidecar is preserved beside the candidate copy."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-journal")

    recovery = backup_store._prepare_recovery(target, "tok")

    candidate_journal = Path(f"{_candidate_recovery(target)}-journal")
    assert candidate_journal.exists()
    assert candidate_journal.read_bytes() == b"candidate-sidecar"
    assert candidate_journal in recovery.artifacts


def test_group2u_manifest_records_failed_candidate_artifacts(tmp_path, monkeypatch):
    """The persisted manifest records the candidate's role, paths, size and hash."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")

    recovery = backup_store._prepare_recovery(target, "tok")

    candidate_entries = [
        entry for entry in _manifest_entries(recovery)
        if entry["role"] == "snapshot-candidate"
    ]
    assert candidate_entries
    for entry in candidate_entries:
        copy_path = Path(entry["copy"])
        assert copy_path.exists()
        assert entry["size"] == copy_path.stat().st_size
        assert entry["sha256"] == backup_store._sha256(copy_path)


def test_group2u_candidate_artifacts_are_marked_unverified(tmp_path, monkeypatch):
    """Every candidate artifact - and the recovery as a whole - is unverified."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")

    recovery = backup_store._prepare_recovery(target, "tok")

    candidate_entries = [
        entry for entry in _manifest_entries(recovery)
        if entry["role"] == "snapshot-candidate"
    ]
    assert candidate_entries and all(entry["verified"] is False for entry in candidate_entries)
    assert recovery.verified is False
    assert recovery.snapshot is None


def test_group2u_target_recovery_artifacts_remain_recorded(tmp_path, monkeypatch):
    """The ordinary raw-recovery fallback still preserves the original target."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")

    recovery = backup_store._prepare_recovery(target, "tok")

    target_entries = [
        entry for entry in _manifest_entries(recovery) if entry["role"] == "target"
    ]
    assert [entry["source"] for entry in target_entries] == [str(target)]
    target_copy = Path(target_entries[0]["copy"])
    assert target_copy.exists()
    assert target_copy.read_bytes() == target.read_bytes()
    assert target.exists()  # the original target is never consumed


def test_group2u_preservation_failure_aborts_restore_and_keeps_candidate(
    tmp_path, monkeypatch
):
    """A candidate that cannot be preserved aborts the restore, kept on disk."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")

    real_replace = os.replace

    def patched_replace(src, dst, *args, **kwargs):
        if ".pre-restore-" in Path(src).name:
            raise PermissionError(13, "Access is denied")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", patched_replace)

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # The restore aborted before touching the target.
    assert _values(target, "SELECT label FROM items") == ["old"]
    # The original snapshot failure is preserved as a diagnostic on the error.
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "rollback snapshot failed" in notes
    # The candidate was not silently deleted.
    assert list(tmp_path.glob("*.pre-restore-*"))


def test_group2u_manifest_failure_aborts_and_keeps_candidate_artifacts(
    tmp_path, monkeypatch
):
    """A manifest failure aborts - but the already-preserved candidate stays."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")
    _fail_manifest_write(monkeypatch)

    with pytest.raises(BackupError) as info:
        backup_store._prepare_recovery(target, "tok")

    assert "manifest" in str(info.value).lower()
    candidate = _candidate_recovery(target)
    assert candidate.exists()
    assert Path(f"{candidate}-wal").exists()
    assert not list(tmp_path.glob("*.manifest.json"))


def test_group2u_restore_records_candidate_and_never_leaves_a_pre_restore_file(
    tmp_path, monkeypatch
):
    """End-to-end: a failed candidate never masquerades as a verified snapshot."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")

    metadata = restore_backup_file(backup, target)

    assert metadata.verified is True
    assert _values(target, "SELECT label FROM items") == ["new"]
    # The restore succeeded, so its recovery set was cleaned up - but the failed
    # candidate never survived as a ``.pre-restore-`` file mistaken for a
    # verified snapshot.
    assert not list(tmp_path.glob("*.pre-restore-*"))
    assert not list(tmp_path.glob("*.failed-candidate-*"))


# =========================================================================== #
# Group 2V - recovery artifact accounting
# =========================================================================== #
#
# Correction 1 (HIGH): a candidate inspection error (a ``PermissionError``, a
# Windows sharing violation, any failed metadata read) must never be folded into
# "no candidate" - it aborts the restore. A confirmed absence (FileNotFoundError)
# is the *only* case treated as "nothing to preserve", and an empty main file
# beside a non-empty sidecar is still worth preserving.
#
# Correction 2 (MEDIUM): every candidate and target artifact is inventoried up
# front and tracked individually, so a partial move sequence or a half-written
# target copy can never leave an artifact silently unaccounted for; the manifest
# only ever records artifacts that actually exist.
#
# Failures are injected deterministically (monkeypatched ``Path.stat`` /
# ``Path.unlink`` / ``os.replace`` / ``shutil.copyfile``); no sleeps or timing.

def _pre_restore_candidate(target: Path, token: str = "tok") -> Path:
    """The ``.pre-restore-`` failed-snapshot candidate beside ``target``."""
    return target.with_name(f"{target.name}.pre-restore-{token}")


def _patch_stat_error(monkeypatch, blocked: Path, error: OSError) -> None:
    """Make ``Path.stat`` raise ``error`` for exactly one path."""
    real = Path.stat
    blocked = Path(blocked)

    def patched(self, *args, **kwargs):
        if Path(self) == blocked:
            raise error
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", patched)


def _fail_replace_for(monkeypatch, blocked: Path, error: OSError) -> None:
    """Make ``os.replace`` raise ``error`` when moving ``blocked``."""
    real = os.replace
    blocked = Path(blocked)

    def patched(src, dst, *args, **kwargs):
        if Path(src) == blocked:
            raise error
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", patched)


def _fail_stat_matching(monkeypatch, predicate, error: OSError) -> None:
    """Make ``Path.stat`` raise ``error`` for any path matching ``predicate``."""
    real = Path.stat

    def patched(self, *args, **kwargs):
        if predicate(Path(self)):
            raise error
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", patched)


def _fail_replace_matching(monkeypatch, predicate, error: OSError) -> None:
    """Make ``os.replace`` raise ``error`` when moving any ``predicate`` source."""
    real = os.replace

    def patched(src, dst, *args, **kwargs):
        if predicate(Path(src)):
            raise error
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", patched)


def _candidate_with_sidecars(
    target: Path, token: str = "tok", *, suffixes=("-wal", "-journal", "-shm")
) -> Path:
    """A ``.pre-restore-`` candidate main file plus the requested sidecars."""
    candidate = _pre_restore_candidate(target, token)
    candidate.write_bytes(b"candidate-main-bytes")
    for suffix in suffixes:
        Path(f"{candidate}{suffix}").write_bytes(f"{suffix}-bytes".encode())
    return candidate


# --------------------------------------------------------------------------- #
# Correction 1 - candidate inspection errors must abort safely
# --------------------------------------------------------------------------- #

def test_group2v_candidate_main_inspection_error_aborts_recovery(tmp_path, monkeypatch):
    """A PermissionError on the candidate main file aborts instead of vanishing."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch)  # leave a real failed candidate behind
    rollback = _pre_restore_candidate(target)
    _patch_stat_error(monkeypatch, rollback, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._prepare_recovery(target, "tok")

    # The candidate path and the underlying OS error are both reported.
    assert str(rollback) in str(info.value)
    assert "Access is denied" in str(info.value)
    # The uninspectable candidate was not silently deleted.
    assert list(tmp_path.glob("*.pre-restore-*"))


def test_group2v_candidate_sidecar_inspection_error_aborts_recovery(tmp_path, monkeypatch):
    """An OSError on a candidate sidecar aborts; the candidate is not dropped."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")
    rollback = _pre_restore_candidate(target)
    sidecar = Path(f"{rollback}-wal")
    _patch_stat_error(monkeypatch, sidecar, OSError(5, "Input/output error"))

    with pytest.raises(BackupError) as info:
        backup_store._prepare_recovery(target, "tok")

    assert str(sidecar) in str(info.value)
    assert "Input/output error" in str(info.value)


def test_group2v_inspection_error_is_not_treated_as_absence(tmp_path, monkeypatch):
    """The inspection helper raises for an OS failure but is silent for absence."""
    blocked = tmp_path / "blocked.db"
    blocked.write_bytes(b"x")
    _patch_stat_error(monkeypatch, blocked, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._inspect_artifact_size(blocked)

    assert str(blocked) in str(info.value)
    assert "Access is denied" in str(info.value)
    assert isinstance(info.value.__cause__, PermissionError)
    # ... whereas a genuinely missing file is confirmed absent, never an error.
    assert backup_store._inspect_artifact_size(tmp_path / "absent.db") is None


def test_group2v_confirmed_absence_is_distinguished_from_inspection_error(tmp_path):
    """Only a confirmed FileNotFoundError means 'no candidate'."""
    missing = tmp_path / "absent.db"
    # No candidate main file and no sidecars: a confirmed absence, not an error.
    assert backup_store._snapshot_candidate_to_preserve(missing) is None

    # A corrupt target with no candidate still yields a target-only raw recovery.
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a database")
    recovery = backup_store._prepare_recovery(corrupt, "tok")
    assert recovery.verified is False
    assert recovery.snapshot is None
    assert recovery.artifacts  # the target itself was preserved
    assert all(
        Path(artifact).name.startswith("corrupt.db.recovery-")
        for artifact in recovery.artifacts
    )


def test_group2v_empty_candidate_main_with_nonempty_wal_is_not_ignored(tmp_path):
    """An empty main file beside a non-empty sidecar is still a candidate."""
    candidate = tmp_path / "x.db.pre-restore-tok"
    candidate.write_bytes(b"")  # empty main file ...
    Path(f"{candidate}-wal").write_bytes(b"committed-frames")  # ... useful sidecar

    assert backup_store._snapshot_candidate_to_preserve(candidate) == candidate

    # Only the main file present, but zero-length, is still a candidate.
    empty_only = tmp_path / "empty.db.pre-restore-tok"
    empty_only.write_bytes(b"")
    assert backup_store._snapshot_candidate_to_preserve(empty_only) == empty_only

    # A candidate path with nothing at all is a confirmed absence, not a keep.
    absent = tmp_path / "gone.db.pre-restore-tok"
    assert backup_store._snapshot_candidate_to_preserve(absent) is None


def test_group2v_empty_candidate_main_with_sidecar_is_preserved(tmp_path):
    """An empty candidate main plus a non-empty WAL survives as an artifact."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _pre_restore_candidate(target)
    candidate.write_bytes(b"")
    Path(f"{candidate}-wal").write_bytes(b"committed-frames")

    recovery = backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    candidate_entries = [
        entry for entry in _manifest_entries(recovery)
        if entry["role"] == "snapshot-candidate"
    ]
    names = {Path(entry["copy"]).name for entry in candidate_entries}
    assert f"{target.name}.failed-candidate-tok" in names
    assert f"{target.name}.failed-candidate-tok-wal" in names
    wal_copy = target.with_name(f"{target.name}.failed-candidate-tok-wal")
    assert wal_copy.read_bytes() == b"committed-frames"


def test_group2v_candidate_inspection_error_reports_path_and_os_error(
    tmp_path, monkeypatch
):
    """The abort diagnostic names the exact candidate path and OS error detail."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    _fail_strict_cleanup(monkeypatch)
    rollback = _pre_restore_candidate(target)
    _patch_stat_error(monkeypatch, rollback, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._prepare_recovery(target, "tok")

    message = str(info.value)
    assert "cannot inspect recovery candidate" in message
    assert str(rollback) in message
    assert "errno=13" in message
    assert isinstance(info.value.__cause__, PermissionError)


def test_group2v_candidate_inspection_failure_aborts_restore(tmp_path, monkeypatch):
    """An uninspectable candidate aborts the destructive restore entirely."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_strict_cleanup(monkeypatch)
    _fail_stat_matching(
        monkeypatch,
        lambda path: ".pre-restore-" in path.name,
        PermissionError(13, "Access is denied"),
    )

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # No complete preservation was established, so nothing was replaced.
    assert _values(target, "SELECT label FROM items") == ["old"]
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "rollback snapshot failed" in notes
    assert list(tmp_path.glob("*.pre-restore-*"))


# --------------------------------------------------------------------------- #
# Correction 2 - account for every artifact during partial preservation failure
# --------------------------------------------------------------------------- #

def test_group2v_candidate_wal_move_failure_after_main_move_succeeds(
    tmp_path, monkeypatch
):
    """The main move succeeds, the WAL move fails, and both are accounted for."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    _fail_replace_for(
        monkeypatch, Path(f"{candidate}-wal"), PermissionError(13, "Access is denied")
    )

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    # The main file was moved to its recovery name and is preserved.
    assert not candidate.exists()
    assert cand_main.exists()
    # The failed WAL move leaves the sidecar at its original path - never lost.
    assert Path(f"{candidate}-wal").exists()
    # The later journal / SHM moves were still attempted and preserved.
    assert Path(f"{cand_main}-journal").exists()
    assert Path(f"{cand_main}-shm").exists()

    message = str(info.value)
    assert cand_main.exists() and "preserved at" in message  # main: preserved
    assert str(Path(f"{candidate}-wal")) in message  # wal: failed, path reported


def test_group2v_later_move_failure_still_inventories_journal_and_shm(
    tmp_path, monkeypatch
):
    """Journal and SHM paths are still inventoried when an earlier move fails."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    _fail_replace_for(
        monkeypatch, Path(f"{candidate}-wal"), PermissionError(13, "Access is denied")
    )

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    # Every candidate source path is inventoried - including the journal and SHM
    # that were never blocked.
    assert str(candidate) in message
    assert str(Path(f"{candidate}-wal")) in message
    assert str(Path(f"{candidate}-journal")) in message
    assert str(Path(f"{candidate}-shm")) in message
    assert "cannot account for every failed snapshot candidate" in message


def test_group2v_partial_target_copy_is_created_then_cleaned_up(
    tmp_path, monkeypatch
):
    """A copyfile that half-writes then raises leaves no partial destination."""
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    main = target.with_name(f"{target.name}.recovery-tok")

    def partial_then_fail(src, dst, *args, **kwargs):
        Path(dst).write_bytes(b"partial-copy")  # destination created, then ...
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(backup_store, "copyfile", partial_then_fail)

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok")

    # The partial destination was registered, cleaned up, and its absence proved.
    assert not main.exists()
    assert not list(tmp_path.glob("*.recovery-*"))
    assert "Input/output error" in str(info.value)
    assert str(target) in str(info.value)


def test_group2v_partial_target_copy_cleanup_failure_reports_path(
    tmp_path, monkeypatch
):
    """A partial copy that cannot be removed is reported by its exact path."""
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    main = target.with_name(f"{target.name}.recovery-tok")

    def partial_then_fail(src, dst, *args, **kwargs):
        Path(dst).write_bytes(b"partial-copy")
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(backup_store, "copyfile", partial_then_fail)
    _block_unlink(monkeypatch, main, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok")

    # The cleanup failure is never swallowed: the surviving path is reported.
    assert main.exists()
    assert str(main) in str(info.value)
    assert "partial recovery copy remains" in str(info.value)


def test_group2v_previously_moved_candidate_accounted_when_target_copy_fails(
    tmp_path, monkeypatch
):
    """A later target-copy failure still reports the already-moved candidate."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target, suffixes=("-wal",))
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")

    def exploding_copyfile(src, dst, *args, **kwargs):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(backup_store, "copyfile", exploding_copyfile)

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    # The candidate artifacts stay where they were moved and are reported.
    assert cand_main.exists()
    assert Path(f"{cand_main}-wal").exists()
    assert str(cand_main) in message
    assert "failed candidate artifacts preserved at" in message


def test_group2v_manifest_entries_reflect_artifacts_that_exist(tmp_path):
    """Every manifest entry points at a real artifact with real size and hash."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target, suffixes=("-wal",))

    recovery = backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    entries = _manifest_entries(recovery)
    assert {entry["role"] for entry in entries} == {"snapshot-candidate", "target"}
    for entry in entries:
        copy_path = Path(entry["copy"])
        assert copy_path.exists()
        assert entry["size"] == copy_path.stat().st_size
        assert entry["sha256"] == backup_store._sha256(copy_path)
        assert entry["verified"] is False
        assert entry["operation"] in {"move", "copy"}
        assert entry["status"] == "preserved"
        assert entry["intended"] == entry["copy"]
    assert recovery.verified is False
    assert recovery.snapshot is None


def test_group2v_manifest_failure_lists_known_artifact_paths(tmp_path, monkeypatch):
    """A manifest that cannot be persisted aborts and names the preserved paths."""
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    main = target.with_name(f"{target.name}.recovery-tok")
    _fail_manifest_write(monkeypatch)

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok")

    assert "manifest" in str(info.value).lower()
    # The already-written recovery copies are named and never deleted.
    assert str(main) in str(info.value)
    assert main.exists()
    assert not list(tmp_path.glob("*.manifest.json"))


def test_group2v_partial_target_copy_aborts_restore(tmp_path, monkeypatch):
    """A partial target copy aborts the restore before anything is published."""
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))

    def partial_then_fail(src, dst, *args, **kwargs):
        Path(dst).write_bytes(b"partial-copy")
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(backup_store, "copyfile", partial_then_fail)

    with pytest.raises(BackupError):
        restore_backup_file(backup, target)

    # The destructive restore never ran: the corrupt target is untouched.
    assert target.read_bytes() == b"not a database"


def test_group2v_candidate_move_failure_aborts_restore(tmp_path, monkeypatch):
    """An incomplete candidate move aborts the restore; the candidate is kept."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_strict_cleanup(monkeypatch, plant_suffix="-wal")
    _fail_replace_matching(
        monkeypatch,
        lambda path: ".pre-restore-" in path.name,
        PermissionError(13, "Access is denied"),
    )

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    assert _values(target, "SELECT label FROM items") == ["old"]
    assert "failed snapshot candidate" in str(info.value)
    # The candidate could not be moved, so it was neither deleted nor mistaken
    # for a verified snapshot.
    assert list(tmp_path.glob("*.pre-restore-*"))


# =========================================================================== #
# Group 2W - complete recovery artifact failure accounting
# =========================================================================== #
#
# Correction 1: every candidate *and* target source and every intended
# destination is inventoried on *every* preservation failure - attempted or not -
# and a failed ``os.replace`` is never assumed to have left the artifact at its
# source: both ends are inspected and the actual state reported.
#
# Correction 2: the safety-critical cleanup / recovery-artifact checks use an
# explicit ``stat`` (never ``Path.exists``, which can hide an ``OSError`` as a
# false "absent" on Python 3.13+).
#
# Correction 3: the manifest serialization runs inside the error boundary, so a
# ``TypeError`` / ``ValueError`` / ``MemoryError`` after candidate moves and
# target copies aborts the restore with a full artifact inventory.
#
# Failures are injected deterministically (monkeypatched ``os.replace`` /
# ``Path.stat`` / ``Path.unlink`` / ``shutil.copyfile`` / ``json.dumps``); no
# sleeps or timing.

def _fail_json_dumps(monkeypatch, error: BaseException) -> None:
    """Make ``json.dumps`` raise ``error`` (a deterministic serialization failure)."""
    def patched(*args, **kwargs):
        raise error

    monkeypatch.setattr(backup_store.json, "dumps", patched)


# --------------------------------------------------------------------------- #
# Correction 1 - complete failure inventory
# --------------------------------------------------------------------------- #

def test_group2w_later_candidate_move_failure_lists_all_candidate_and_target_paths(
    tmp_path, monkeypatch
):
    """A later candidate move failure still names every candidate and target path."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    _fail_replace_for(
        monkeypatch, Path(f"{candidate}-wal"), PermissionError(13, "Access is denied")
    )

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    # Every candidate source path, including the ones never blocked.
    assert str(candidate) in message
    assert str(Path(f"{candidate}-wal")) in message
    assert str(Path(f"{candidate}-journal")) in message
    assert str(Path(f"{candidate}-shm")) in message
    # The candidate destinations too.
    assert str(cand_main) in message
    # ... and the target's own source and intended destination.
    assert str(target) in message
    assert str(target.with_name(f"{target.name}.recovery-tok")) in message


def test_group2w_ambiguous_replace_failure_observes_source_and_destination(
    tmp_path, monkeypatch
):
    """A move that raised *after taking effect* is observed, never inferred."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _pre_restore_candidate(target)
    candidate.write_bytes(b"candidate-main")
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    real_replace = os.replace

    def replace_then_raise(src, dst, *args, **kwargs):
        if Path(src) == candidate:
            real_replace(src, dst)  # the move actually takes effect ...
            raise PermissionError(13, "Access is denied")  # ... then it errors
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_then_raise)

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    # The artifact really moved, despite the reported failure.
    assert not candidate.exists()
    assert cand_main.exists()
    message = str(info.value)
    assert f"source {candidate}: absent" in message
    assert f"destination {cand_main}: present" in message


def test_group2w_target_copy_failure_lists_pending_sources_and_destinations(
    tmp_path, monkeypatch
):
    """A target-copy failure still inventorises the targets not yet attempted."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    Path(f"{target}-wal").write_bytes(b"stale-wal")
    Path(f"{target}-journal").write_bytes(b"stale-journal")
    Path(f"{target}-shm").write_bytes(b"stale-shm")
    main = target.with_name(f"{target.name}.recovery-tok")

    def exploding_copyfile(src, dst, *args, **kwargs):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(backup_store, "copyfile", exploding_copyfile)

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok")

    message = str(info.value)
    # Every target source, both the attempted one and the pending ones.
    for path in (
        target,
        Path(f"{target}-wal"),
        Path(f"{target}-journal"),
        Path(f"{target}-shm"),
    ):
        assert str(path) in message
    # Every intended destination, including those never attempted.
    for path in (
        main,
        Path(f"{main}-wal"),
        Path(f"{main}-journal"),
        Path(f"{main}-shm"),
    ):
        assert str(path) in message
    assert "not attempted" in message


def test_group2w_inspection_failure_of_one_path_does_not_hide_others(
    tmp_path, monkeypatch
):
    """An uninspectable inventory path is reported without hiding the rest."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    Path(f"{target}-wal").write_bytes(b"stale-wal")
    main = target.with_name(f"{target.name}.recovery-tok")
    blocked = Path(f"{main}-wal")

    def exploding_copyfile(src, dst, *args, **kwargs):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(backup_store, "copyfile", exploding_copyfile)
    _patch_stat_error(monkeypatch, blocked, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok")

    message = str(info.value)
    # The uninspectable destination is reported as an inspection failure ...
    assert f"destination {blocked}: inspection failed" in message
    assert "Access is denied" in message
    # ... while the other inventory entries are still present.
    assert str(target) in message
    assert str(main) in message


def test_group2w_hashing_failure_reports_moved_artifact_path(tmp_path, monkeypatch):
    """A hash failure after a successful move names the artifact's real path."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _pre_restore_candidate(target)
    candidate.write_bytes(b"candidate-main")
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")

    def failing_sha256(path):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(backup_store, "_sha256", failing_sha256)

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    assert cand_main.exists() and not candidate.exists()
    assert f"moved to {cand_main}" in message
    assert "Input/output error" in message


def test_group2w_failure_never_infers_location_without_inspection(
    tmp_path, monkeypatch
):
    """A move that genuinely did not take effect is still observed, not assumed."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _pre_restore_candidate(target)
    candidate.write_bytes(b"candidate-main")
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    _fail_replace_for(monkeypatch, candidate, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    # The source is inspected and found present, the destination inspected and
    # found absent - with no "left at <source>" style inference anywhere.
    assert f"source {candidate}: present" in message
    assert f"destination {cand_main}: absent" in message
    assert "left at" not in message


# --------------------------------------------------------------------------- #
# Correction 2 - explicit stat handling during partial-copy cleanup
# --------------------------------------------------------------------------- #

def test_group2w_cleanup_reports_absent_destination_as_clean(tmp_path):
    """A confirmed-absent destination is reported as already clean."""
    assert backup_store._cleanup_recovery_copy(tmp_path / "absent-copy") is None


def test_group2w_cleanup_removes_an_existing_destination(tmp_path):
    """An existing destination is removed and confirmed gone."""
    path = tmp_path / "partial-copy"
    path.write_bytes(b"partial")
    assert backup_store._cleanup_recovery_copy(path) is None
    assert not os.path.exists(str(path))


def test_group2w_cleanup_reports_destination_that_survives(tmp_path, monkeypatch):
    """A removal that fails leaves the destination, reported by its exact path."""
    path = tmp_path / "partial-copy"
    path.write_bytes(b"partial")
    _block_unlink(monkeypatch, path, PermissionError(13, "Access is denied"))

    diagnostic = backup_store._cleanup_recovery_copy(path)

    assert diagnostic is not None
    assert str(path) in diagnostic
    assert "Access is denied" in diagnostic
    assert os.path.exists(str(path))


def test_group2w_cleanup_reports_inspection_failure_before_removal(
    tmp_path, monkeypatch
):
    """A stat failure before cleanup is reported, never treated as absence."""
    path = tmp_path / "partial-copy"
    path.write_bytes(b"partial")
    _patch_stat_error(monkeypatch, path, PermissionError(13, "Access is denied"))

    diagnostic = backup_store._cleanup_recovery_copy(path)

    assert diagnostic is not None
    assert str(path) in diagnostic
    assert "Access is denied" in diagnostic


def test_group2w_cleanup_reports_post_deletion_inspection_failure(
    tmp_path, monkeypatch
):
    """A stat failure *after* the delete is reported rather than assumed gone."""
    path = tmp_path / "partial-copy"
    path.write_bytes(b"partial")
    real_stat = Path.stat
    calls = {"n": 0}

    def flaky_stat(self, *args, **kwargs):
        if Path(self) == path:
            calls["n"] += 1
            if calls["n"] >= 2:  # 1st: pre-removal; 2nd: post-removal
                raise OSError(5, "Input/output error")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)

    diagnostic = backup_store._cleanup_recovery_copy(path)

    assert diagnostic is not None
    assert str(path) in diagnostic
    assert "Input/output error" in diagnostic
    assert not os.path.exists(str(path))  # the delete itself did happen


def test_group2w_inaccessible_partial_copy_is_never_reported_removed(
    tmp_path, monkeypatch
):
    """An uninspectable partial copy is never reported as successfully removed."""
    path = tmp_path / "partial-copy"
    path.write_bytes(b"partial")
    _patch_stat_error(monkeypatch, path, PermissionError(13, "Access is denied"))

    diagnostic = backup_store._cleanup_recovery_copy(path)

    assert diagnostic is not None  # never None ("cleaned up")
    assert str(path) in diagnostic
    # The file is left in place, not deleted on an unproven assumption.
    assert os.path.exists(str(path))


# --------------------------------------------------------------------------- #
# Correction 3 - manifest serialization failures
# --------------------------------------------------------------------------- #

def test_group2w_manifest_typeerror_aborts_and_keeps_recovery_files(
    tmp_path, monkeypatch
):
    """``json.dumps`` raising TypeError aborts the restore, keeping the files."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target, suffixes=("-wal",))
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    main = target.with_name(f"{target.name}.recovery-tok")
    _fail_json_dumps(monkeypatch, TypeError("Object of type X is not JSON serializable"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    assert "manifest" in str(info.value).lower()
    # The original serialization exception is preserved as the cause.
    assert isinstance(info.value.__cause__, TypeError)
    # Every already-preserved recovery file survives.
    assert cand_main.exists()
    assert Path(f"{cand_main}-wal").exists()
    assert main.exists()
    assert not list(tmp_path.glob("*.manifest.json"))


def test_group2w_manifest_memoryerror_aborts_and_keeps_recovery_files(
    tmp_path, monkeypatch
):
    """A ``MemoryError`` during serialization is handled the same way."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target, suffixes=("-wal",))
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    main = target.with_name(f"{target.name}.recovery-tok")
    _fail_json_dumps(monkeypatch, MemoryError("out of memory"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    assert isinstance(info.value.__cause__, MemoryError)
    assert "manifest" in str(info.value).lower()
    assert cand_main.exists() and main.exists()


def test_group2w_serialization_failure_inventory_lists_surviving_artifacts(
    tmp_path, monkeypatch
):
    """The serialization-failure diagnostic names every surviving artifact path."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target, suffixes=("-wal",))
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    main = target.with_name(f"{target.name}.recovery-tok")
    _fail_json_dumps(monkeypatch, TypeError("bad"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    for path in (cand_main, Path(f"{cand_main}-wal"), main):
        assert str(path) in message
    assert "preserved" in message
    # The target's own source is inventoried too.
    assert str(target) in message


def test_group2w_serialization_failure_preserves_recovery_files_on_disk(
    tmp_path, monkeypatch
):
    """A serialization failure never deletes the files already preserved."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target, suffixes=("-wal",))
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    main = target.with_name(f"{target.name}.recovery-tok")
    _fail_json_dumps(monkeypatch, TypeError("bad"))

    with pytest.raises(BackupError):
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    assert cand_main.read_bytes() == b"candidate-main-bytes"
    assert Path(f"{cand_main}-wal").read_bytes() == b"-wal-bytes"
    assert main.exists() and main.stat().st_size > 0


def test_group2w_serialization_failure_aborts_restore_without_publishing(
    tmp_path, monkeypatch
):
    """End to end: a serialization failure aborts the restore, publishing nothing."""
    target = tmp_path / "corrupt.db"
    target.write_bytes(b"not a database")
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_json_dumps(monkeypatch, TypeError("bad"))

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # Nothing was published: the corrupt target is untouched.
    assert target.read_bytes() == b"not a database"
    # The target's raw recovery copy survives.
    assert list(tmp_path.glob("*.recovery-*"))
    assert "manifest" in str(info.value).lower()


# =========================================================================== #
# Group 2X - complete observed-state inventory
# =========================================================================== #
#
# Correction 1: ``_preserve_raw_recovery`` *registers* every candidate/target
# source and every intended recovery destination before any filesystem call, then
# *observes* each path independently. A metadata failure on one path is recorded
# on that artifact and never stops the remaining paths from being inspected, so
# a single unreadable candidate can neither hide the target paths nor reduce the
# inventory. If any registered path cannot be inspected the restore aborts before
# anything is touched - a target-only raw recovery is never attempted while a
# candidate artifact remains unaccounted for.
#
# Correction 2: ``_artifact_status`` always takes a *fresh* ``stat`` of both the
# original source and the intended recovery destination, for *every* operation
# state (``preserved``, ``moved-unhashed``, ``pending``, ``replace-failed``,
# ``copy-failed``, ...). The operation's reported result is kept only as history;
# an uninspectable path is reported explicitly and a move whose destination cannot
# be read is reported as an *unconfirmed* location, never as preserved.
#
# Failures are injected deterministically (monkeypatched ``Path.stat``); no
# sleeps or timing.

def test_group2x_candidate_main_inspection_failure_still_inspects_sidecars(
    tmp_path, monkeypatch
):
    """A candidate main stat failure does not stop the sidecars being inspected."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    _patch_stat_error(monkeypatch, candidate, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    # The main file could not be inspected ...
    assert f"source {candidate}: inspection failed" in message
    # ... yet every sidecar was still inspected (fresh, unreadable main aside).
    for suffix in ("-wal", "-journal", "-shm"):
        assert f"source {Path(f'{candidate}{suffix}')}: present" in message


def test_group2x_candidate_wal_inspection_failure_still_inspects_journal_and_shm(
    tmp_path, monkeypatch
):
    """A candidate WAL stat failure leaves the journal and SHM inspected."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    _patch_stat_error(
        monkeypatch, Path(f"{candidate}-wal"), PermissionError(13, "Access is denied")
    )

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    assert f"source {Path(f'{candidate}-wal')}: inspection failed" in message
    assert f"source {candidate}: present" in message
    for suffix in ("-journal", "-shm"):
        assert f"source {Path(f'{candidate}{suffix}')}: present" in message


def test_group2x_candidate_inventory_failure_keeps_target_paths(tmp_path, monkeypatch):
    """A candidate inspection failure never omits the original target paths."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    _patch_stat_error(monkeypatch, candidate, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    main = target.with_name(f"{target.name}.recovery-tok")
    # Every original target source and its intended destination is still present.
    for base in (target, main):
        for suffix in ("", "-wal", "-journal", "-shm"):
            assert str(Path(f"{base}{suffix}")) in message


def test_group2x_target_inventory_failure_keeps_candidate_and_destination_paths(
    tmp_path, monkeypatch
):
    """A target inspection failure never omits candidate or destination paths."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    _patch_stat_error(monkeypatch, target, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    assert f"source {target}: inspection failed" in message
    # The candidate paths survive the target failure.
    for suffix in ("", "-wal", "-journal", "-shm"):
        assert str(Path(f"{candidate}{suffix}")) in message
    # ... and the intended target destination is still represented.
    main = target.with_name(f"{target.name}.recovery-tok")
    assert f"destination {main}: absent" in message


def test_group2x_recovery_destinations_represented_when_source_uninspectable(
    tmp_path, monkeypatch
):
    """Every intended recovery destination is reported even if a source fails."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    _patch_stat_error(monkeypatch, candidate, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    main = target.with_name(f"{target.name}.recovery-tok")
    for base in (cand_main, main):
        for suffix in ("", "-wal", "-journal", "-shm"):
            assert f"destination {Path(f'{base}{suffix}')}:" in message


def test_group2x_preserved_artifact_is_inspected_fresh(tmp_path):
    """A ``preserved`` artifact gets a fresh source *and* destination stat."""
    source = tmp_path / "src.db"
    source.write_bytes(b"src")
    recovery = tmp_path / "dst.db"
    recovery.write_bytes(b"dst-bytes")
    artifact = backup_store._RecoveryArtifact("target", "copy", source, recovery)
    artifact.state = "preserved"

    status = backup_store._artifact_status(artifact)
    assert f"source {source}: present (size=3)" in status
    assert f"destination {recovery}: present (size=9)" in status
    assert "previous operation copy reported success (preserved at" in status
    assert "current location: present at both the source and the destination" in status

    # The observation is fresh, not cached from the "preserved" label: once the
    # recovery file is gone, the very same artifact reports its absence.
    recovery.unlink()
    refreshed = backup_store._artifact_status(artifact)
    assert f"destination {recovery}: absent" in refreshed
    assert f"current location: confirmed at {source}" in refreshed


def test_group2x_moved_unhashed_artifact_is_inspected_fresh(tmp_path):
    """A ``moved-unhashed`` artifact gets a fresh source *and* destination stat."""
    source = tmp_path / "moved-src.db"  # absent: the move took effect
    recovery = tmp_path / "moved-dst.db"
    recovery.write_bytes(b"moved-bytes")
    artifact = backup_store._RecoveryArtifact(
        "snapshot-candidate", "move", source, recovery
    )
    artifact.state = "moved-unhashed"
    artifact.error = "Input/output error"

    status = backup_store._artifact_status(artifact)
    assert f"source {source}: absent" in status
    assert f"destination {recovery}: present (size=11)" in status
    assert (
        f"previous operation move reported moved to {recovery} but not hashed" in status
    )
    assert f"current location: confirmed at {recovery}" in status


def test_group2x_move_success_with_destination_stat_failure_is_uncertain(
    tmp_path, monkeypatch
):
    """A move reported as successful but whose destination stat fails is unconfirmed."""
    source = tmp_path / "moved-src.db"  # absent: the move took effect
    recovery = tmp_path / "moved-dst.db"
    recovery.write_bytes(b"moved-bytes")
    artifact = backup_store._RecoveryArtifact(
        "snapshot-candidate", "move", source, recovery
    )
    artifact.state = "preserved"  # the move reported success
    _patch_stat_error(monkeypatch, recovery, PermissionError(13, "Access is denied"))

    status = backup_store._artifact_status(artifact)
    assert f"source {source}: absent" in status
    assert f"destination {recovery}: inspection failed" in status
    # The success is kept only as history ...
    assert "previous operation move reported success" in status
    # ... and the location is explicitly unconfirmed, never "preserved".
    assert "current location: not confirmed" in status
    assert f"current location: confirmed at {recovery}" not in status


def test_group2x_source_stat_failure_does_not_prevent_destination_inspection(
    tmp_path, monkeypatch
):
    """An uninspectable source never stops the destination from being inspected."""
    source = tmp_path / "src.db"
    source.write_bytes(b"src")
    recovery = tmp_path / "dst.db"
    recovery.write_bytes(b"dst-bytes")
    artifact = backup_store._RecoveryArtifact("target", "copy", source, recovery)
    artifact.state = "preserved"
    _patch_stat_error(monkeypatch, source, PermissionError(13, "Access is denied"))

    status = backup_store._artifact_status(artifact)
    assert f"source {source}: inspection failed" in status
    assert f"destination {recovery}: present (size=9)" in status


def test_group2x_destination_stat_failure_does_not_prevent_source_inspection(
    tmp_path, monkeypatch
):
    """An uninspectable destination never stops the source from being inspected."""
    source = tmp_path / "src.db"
    source.write_bytes(b"src")
    recovery = tmp_path / "dst.db"
    recovery.write_bytes(b"dst-bytes")
    artifact = backup_store._RecoveryArtifact("target", "copy", source, recovery)
    artifact.state = "preserved"
    _patch_stat_error(monkeypatch, recovery, PermissionError(13, "Access is denied"))

    status = backup_store._artifact_status(artifact)
    assert f"source {source}: present (size=3)" in status
    assert f"destination {recovery}: inspection failed" in status


def test_group2x_multiple_inspection_failures_appear_in_one_diagnostic(
    tmp_path, monkeypatch
):
    """Two uninspectable paths both appear in one complete failure inventory."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    _fail_stat_matching(
        monkeypatch,
        lambda path: path in {candidate, target},
        PermissionError(13, "Access is denied"),
    )

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    assert "inspection failures:" in message
    block = message.split("inspection failures:", 1)[1]
    assert str(candidate) in block
    assert str(target) in block


def test_group2x_no_known_artifact_path_omitted_after_inventory_failure(
    tmp_path, monkeypatch
):
    """Every known artifact path survives a candidate inspection failure."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    candidate = _candidate_with_sidecars(target)
    _patch_stat_error(monkeypatch, candidate, PermissionError(13, "Access is denied"))

    with pytest.raises(BackupError) as info:
        backup_store._preserve_raw_recovery(target, "tok", candidate=candidate)

    message = str(info.value)
    cand_main = target.with_name(f"{target.name}.failed-candidate-tok")
    main = target.with_name(f"{target.name}.recovery-tok")
    known = {
        Path(f"{base}{suffix}")
        for base in (candidate, cand_main, target, main)
        for suffix in ("", "-wal", "-journal", "-shm")
    }
    missing = {str(path) for path in known if str(path) not in message}
    assert not missing, missing


def test_group2x_recovery_aborts_before_destructive_restore(tmp_path, monkeypatch):
    """An unestablishable candidate state aborts before anything is replaced."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _fail_strict_cleanup(monkeypatch)  # leave a real failed candidate behind
    _fail_stat_matching(
        monkeypatch,
        lambda path: ".pre-restore-" in path.name,
        PermissionError(13, "Access is denied"),
    )

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    # The destructive restore never ran: the target still holds the old rows.
    assert _values(target, "SELECT label FROM items") == ["old"]
    assert isinstance(info.value.__cause__, PermissionError)
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "rollback snapshot failed" in notes
    # The uninspectable candidate is retained, never discarded.
    assert list(tmp_path.glob("*.pre-restore-*"))


@pytest.mark.parametrize(
    "suffixes",
    [("-wal",), ("-journal",), ("-wal", "-journal")],
)
def test_restore_preserves_orphan_sidecars_when_publication_fails(
    tmp_path, monkeypatch, suffixes
):
    """Orphan WAL/journal files are backed up before cleanup, even without a main."""
    target = tmp_path / "missing.db"
    original = {}
    for suffix in suffixes:
        contents = f"recoverable{suffix}".encode()
        Path(f"{target}{suffix}").write_bytes(contents)
        original[suffix] = contents
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))

    real_replace = os.replace

    def fail_restore_publish(src, dst, *args, **kwargs):
        if Path(dst) == target and ".restore-" in Path(src).name:
            raise PermissionError(13, "restore publication blocked")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_restore_publish)

    with pytest.raises(BackupError, match="restore publication blocked"):
        restore_backup_file(backup, target)

    assert not target.exists()
    for suffix, contents in original.items():
        copies = list(tmp_path.glob(f"missing.db.recovery-*{suffix}"))
        assert len(copies) == 1
        assert copies[0].read_bytes() == contents
    assert list(tmp_path.glob("missing.db.recovery-*.manifest.json"))


def test_restore_cleanup_failure_keeps_original_error_and_orphan_recovery(
    tmp_path, monkeypatch
):
    """A failed rollback cleanup never masks the restore error or deletes recovery."""
    target = tmp_path / "missing.db"
    wal = Path(f"{target}-wal")
    journal = Path(f"{target}-journal")
    wal.write_bytes(b"wal-recovery")
    journal.write_bytes(b"journal-recovery")
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    original_error = BackupError("primary post-publication verification failure")
    real_verify = backup_store.verify_backup

    def fail_post_publish(path, **kwargs):
        if Path(path) == target:
            raise original_error
        return real_verify(path, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", fail_post_publish)
    real_identity_unlink = backup_store._unlink_by_identity

    def fail_target_cleanup(path, expected):
        if Path(path) == target:
            raise PermissionError(13, "rollback cleanup blocked")
        return real_identity_unlink(path, expected)

    monkeypatch.setattr(backup_store, "_unlink_by_identity", fail_target_cleanup)

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    assert info.value is original_error
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "rollback cleanup" in notes
    assert "rollback cleanup blocked" in notes
    assert target.exists()  # cleanup failed closed; do not claim rollback succeeded
    assert (
        list(tmp_path.glob("missing.db.recovery-*-wal"))[0].read_bytes()
        == b"wal-recovery"
    )
    assert (
        list(tmp_path.glob("missing.db.recovery-*-journal"))[0].read_bytes()
        == b"journal-recovery"
    )


def test_restore_never_deletes_an_externally_replaced_sidecar(tmp_path, monkeypatch):
    """A sidecar replaced during snapshot preparation is not restore-owned."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    shm = Path(f"{target}-shm")
    shm.write_bytes(b"initial-sidecar")
    real_prepare = backup_store._prepare_recovery

    def replace_sidecar_after_snapshot(*args, **kwargs):
        recovery = real_prepare(*args, **kwargs)
        replacement = tmp_path / "external-shm"
        replacement.write_bytes(b"external-replacement")
        os.replace(replacement, shm)
        return recovery

    monkeypatch.setattr(
        backup_store, "_prepare_recovery", replace_sidecar_after_snapshot
    )

    with pytest.raises(BackupError, match="changed identity"):
        restore_backup_file(backup, target)

    assert _values(target, "SELECT label FROM items") == ["old"]
    assert shm.read_bytes() == b"external-replacement"
    assert list(tmp_path.glob("app.db.pre-restore-*"))


@pytest.mark.skipif(os.name != "nt", reason="requires Windows handle-bound deletion")
def test_restore_preserves_sidecar_replaced_at_handle_deletion_boundary(
    tmp_path, monkeypatch
):
    """Deletion is bound to the checked handle, not a replacement at the path."""
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    _plant_owned_sidecars_before_restore(monkeypatch, target)
    wal = Path(f"{target}-wal")
    displaced = tmp_path / "displaced-wal"
    real_mark_for_delete = backup_store._mark_handle_for_delete
    replaced = False

    def replace_before_handle_delete(handle):
        nonlocal replaced
        if not replaced:
            os.rename(wal, displaced)
            wal.write_bytes(b"external-replacement")
            replaced = True
        return real_mark_for_delete(handle)

    monkeypatch.setattr(
        backup_store, "_mark_handle_for_delete", replace_before_handle_delete
    )

    with pytest.raises(BackupError, match="still present"):
        restore_backup_file(backup, target)

    assert wal.read_bytes() == b"external-replacement"
    assert not displaced.exists()
    assert _values(target, "SELECT label FROM items") == ["old"]
    assert list(tmp_path.glob("app.db.test-recovery"))


def test_post_publish_failure_does_not_adopt_external_sidecar_ownership(
    tmp_path, monkeypatch
):
    live = tmp_path / "live.db"
    connection = _open_wal_database(live)
    target = tmp_path / "target.db"
    try:
        _replicate_live_wal(live, target)
    finally:
        connection.close()
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    wal = Path(f"{target}-wal")
    external_wal = b"external post-publication WAL"
    original_error = BackupError("injected post-publication verification failure")
    real_verify = backup_store.verify_backup

    def fail_after_publication(path, **kwargs):
        if Path(path) == target:
            assert not wal.exists()
            wal.write_bytes(external_wal)
            raise original_error
        return real_verify(path, **kwargs)

    monkeypatch.setattr(backup_store, "verify_backup", fail_after_publication)

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    assert info.value is original_error
    assert wal.read_bytes() == external_wal
    snapshots = list(tmp_path.glob("target.db.pre-restore-*"))
    assert len(snapshots) == 1
    assert set(_values(snapshots[0], "SELECT body FROM notes")) == {
        "flushed",
        "wal-only-1",
        "wal-only-2",
    }
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "could not be reinstated" in notes
    assert str(snapshots[0]) in notes


def test_rollback_staging_replacement_after_verification_is_not_repaired(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)
    foreign = _simple_database(
        tmp_path / "foreign.db", version=13, rows=("external-stage",)
    )
    real_verify = backup_store._verify_snapshot
    replaced = False

    def replace_staging_after_verification(path, *args, **kwargs):
        nonlocal replaced
        result = real_verify(path, *args, **kwargs)
        if ".rollback-" in Path(path).name and not replaced:
            os.replace(foreign, path)
            replaced = True
        return result

    monkeypatch.setattr(
        backup_store, "_verify_snapshot", replace_staging_after_verification
    )
    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)

    outcome = backup_store._restore_previous_target(target, recovery)

    assert replaced
    assert outcome.attempted is True
    assert outcome.repaired is False
    assert snapshot.exists()
    assert _values(target, "SELECT label FROM items") == ["old"]
    staging_files = list(tmp_path.glob("app.db.rollback-*"))
    assert len(staging_files) == 1
    assert _values(staging_files[0], "SELECT label FROM items") == ["external-stage"]
    assert any("identity changed after verification" in note for note in outcome.diagnostics)


def test_rollback_does_not_report_replaced_published_target_as_repaired(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)
    foreign = _simple_database(
        tmp_path / "foreign.db", version=13, rows=("external-target",)
    )
    real_replace = os.replace

    def replace_target_after_publication(src, dst):
        result = real_replace(src, dst)
        if Path(dst) == target and ".rollback-" in Path(src).name:
            real_replace(foreign, dst)
        return result

    monkeypatch.setattr(os, "replace", replace_target_after_publication)
    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)

    outcome = backup_store._restore_previous_target(target, recovery)

    assert outcome.attempted is True
    assert outcome.repaired is False
    assert snapshot.exists()
    assert _values(target, "SELECT label FROM items") == ["external-target"]
    assert any("does not match the verified staging database" in note for note in outcome.diagnostics)


def _partial_rollback_copy_failure(source, destination):
    if isinstance(destination, int):
        os.write(destination, b"partial rollback copy")
    else:
        with open(destination, "wb") as stream:
            stream.write(b"partial rollback copy")
    raise OSError(5, "injected partial copyfile failure")


def test_rollback_partial_copy_failure_cleans_only_its_exclusive_staging_file(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)

    if os.name == "nt":
        monkeypatch.setattr(backup_store, "copyfile", _partial_rollback_copy_failure)
    else:
        monkeypatch.setattr(
            backup_store,
            "_copy_file_to_open_descriptor",
            _partial_rollback_copy_failure,
        )
    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)

    outcome = backup_store._restore_previous_target(target, recovery)

    assert outcome.attempted is True
    assert outcome.repaired is False
    assert snapshot.exists()
    assert _values(target, "SELECT label FROM items") == ["old"]
    staging_files = list(tmp_path.glob("app.db.rollback-*"))
    if os.name == "nt":
        assert not staging_files
    else:
        assert len(staging_files) == 1
        assert any(
            "identity-bound deletion is unavailable" in note
            for note in outcome.diagnostics
        )
    assert any("injected partial copyfile failure" in note for note in outcome.diagnostics)


def test_rollback_partial_copy_preserves_externally_replaced_staging_file(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    snapshot = tmp_path / "rollback.db"
    backup_store.create_rollback_snapshot(target, snapshot)
    foreign = _simple_database(
        tmp_path / "foreign.db", version=13, rows=("external-stage",)
    )
    real_cleanup = backup_store._cleanup_owned_file
    replaced = False

    def replace_before_cleanup(path, expected):
        nonlocal replaced
        if ".rollback-" in Path(path).name and not replaced:
            os.replace(foreign, path)
            replaced = True
        return real_cleanup(path, expected)

    if os.name == "nt":
        monkeypatch.setattr(backup_store, "copyfile", _partial_rollback_copy_failure)
    else:
        monkeypatch.setattr(
            backup_store,
            "_copy_file_to_open_descriptor",
            _partial_rollback_copy_failure,
        )
    monkeypatch.setattr(backup_store, "_cleanup_owned_file", replace_before_cleanup)
    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)

    outcome = backup_store._restore_previous_target(target, recovery)

    assert replaced
    assert outcome.attempted is True
    assert outcome.repaired is False
    assert snapshot.exists()
    assert _values(target, "SELECT label FROM items") == ["old"]
    staging_files = list(tmp_path.glob("app.db.rollback-*"))
    assert len(staging_files) == 1
    assert _values(staging_files[0], "SELECT label FROM items") == ["external-stage"]
    assert any("injected partial copyfile failure" in note for note in outcome.diagnostics)
    assert any("identity changed or ownership" in note for note in outcome.diagnostics)


def test_sidecar_disposition_is_recorded_before_external_replacement_check(
    tmp_path, monkeypatch
):
    live = tmp_path / "live.db"
    connection = _open_wal_database(live)
    target = tmp_path / "target.db"
    _replicate_live_wal(live, target)
    snapshot = tmp_path / "target.db.pre-restore-m1"
    backup_store.create_rollback_snapshot(live, snapshot)
    connection.close()
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    wal = Path(f"{target}-wal")
    displaced = tmp_path / "displaced-original-wal"
    external_wal = b"external WAL replacement"
    recovery = RestoreRecovery(snapshot=snapshot, verified=True, schema_version=13)

    def prepare_with_verified_snapshot(target_path, token, required_schema=None):
        assert Path(target_path) == target
        assert wal.exists()
        return recovery

    monkeypatch.setattr(
        backup_store, "_prepare_recovery", prepare_with_verified_snapshot
    )
    real_mark_for_delete = backup_store._mark_handle_for_delete
    replaced = False

    def replace_at_disposition(handle):
        nonlocal replaced
        if not replaced:
            os.rename(wal, displaced)
            wal.write_bytes(external_wal)
            replaced = True
        return real_mark_for_delete(handle)

    monkeypatch.setattr(backup_store, "_mark_handle_for_delete", replace_at_disposition)

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    assert replaced
    assert wal.read_bytes() == external_wal
    assert not displaced.exists()
    snapshots = list(tmp_path.glob("target.db.pre-restore-*"))
    assert len(snapshots) == 1
    assert set(_values(snapshots[0], "SELECT body FROM notes")) == {
        "flushed",
        "wal-only-1",
        "wal-only-2",
    }
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "could not be reinstated" in notes
    assert str(snapshots[0]) in notes


def _genuine_wal_for_snapshot(snapshot: Path) -> bytes:
    """Create a committed, uncheckpointed WAL against a copy of a snapshot."""
    template = snapshot.with_name(f"{snapshot.name}.external-wal-template")
    copyfile(snapshot, template)
    connection = sqlite3.connect(str(template))
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        connection.execute(
            "INSERT INTO items(label) VALUES ('external-wal-commit')"
        )
        connection.commit()
        return Path(f"{template}-wal").read_bytes()
    finally:
        connection.close()


def test_restore_does_not_adopt_genuine_wal_created_after_snapshot(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    wal = Path(f"{target}-wal")
    assert not wal.exists()
    real_prepare = backup_store._prepare_recovery
    recovery_holder = []
    writer_holder = []
    rollback_calls = []
    real_rollback = backup_store._restore_previous_target

    def prepare_then_create_external_wal(*args, **kwargs):
        recovery = real_prepare(*args, **kwargs)
        recovery_holder.append(recovery)
        writer = sqlite3.connect(str(target))
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute(
            "INSERT INTO items(label) VALUES ('external-wal-commit')"
        )
        writer.commit()
        writer_holder.append(writer)
        return recovery

    def record_rollback(*args, **kwargs):
        rollback_calls.append(True)
        return real_rollback(*args, **kwargs)

    monkeypatch.setattr(
        backup_store, "_prepare_recovery", prepare_then_create_external_wal
    )
    monkeypatch.setattr(backup_store, "_restore_previous_target", record_rollback)

    with pytest.raises(BackupError, match="unowned sidecar") as info:
        restore_backup_file(backup, target)

    assert recovery_holder[0].verified is True
    snapshot = recovery_holder[0].snapshot
    assert snapshot is not None and snapshot.exists()
    assert not rollback_calls
    assert wal.exists()
    assert _values(snapshot, "SELECT label FROM items") == ["old"]
    assert _values(target, "SELECT label FROM items") == [
        "old",
        "external-wal-commit",
    ]
    assert "previous database was not modified" in " ".join(
        getattr(info.value, "__notes__", [])
    )
    writer_holder[0].close()


def test_rollback_rejects_genuine_wal_at_publication_boundary(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    original_error = BackupError("injected post-publication verification failure")
    real_prepare = backup_store._prepare_recovery
    recovery_holder = []
    wal_holder = []
    real_verify = backup_store.verify_backup
    real_rollback = backup_store._restore_previous_target
    real_replace = os.replace
    wal = Path(f"{target}-wal")
    injected = False
    rollback_outcomes = []

    def prepare_with_genuine_wal(*args, **kwargs):
        recovery = real_prepare(*args, **kwargs)
        recovery_holder.append(recovery)
        assert recovery.snapshot is not None
        wal_holder.append(_genuine_wal_for_snapshot(recovery.snapshot))
        return recovery

    def fail_restored_target(path, **kwargs):
        if Path(path) == target:
            raise original_error
        return real_verify(path, **kwargs)

    def record_rollback_outcome(*args, **kwargs):
        outcome = real_rollback(*args, **kwargs)
        rollback_outcomes.append(outcome)
        return outcome

    def create_wal_before_rollback_publication(source, destination):
        nonlocal injected
        if (
            Path(destination) == target
            and ".rollback-" in Path(source).name
        ):
            assert not wal.exists()
            wal.write_bytes(wal_holder[0])
            injected = True
        return real_replace(source, destination)

    monkeypatch.setattr(backup_store, "_prepare_recovery", prepare_with_genuine_wal)
    monkeypatch.setattr(backup_store, "verify_backup", fail_restored_target)
    monkeypatch.setattr(
        backup_store, "_restore_previous_target", record_rollback_outcome
    )
    monkeypatch.setattr(os, "replace", create_wal_before_rollback_publication)

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    assert info.value is original_error
    assert injected
    assert len(rollback_outcomes) == 1
    assert rollback_outcomes[0].repaired is False
    assert any(
        "unresolved sidecar state" in note
        for note in rollback_outcomes[0].diagnostics
    )
    assert wal.exists()
    recovery = recovery_holder[0]
    assert recovery.snapshot is not None and recovery.snapshot.exists()
    assert _values(recovery.snapshot, "SELECT label FROM items") == ["old"]
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "unresolved sidecar state" in notes
    assert "could not be reinstated" in notes
    assert str(recovery.snapshot) in notes
    connection = sqlite3.connect(str(target))
    try:
        assert [
            row[0]
            for row in connection.execute("SELECT label FROM items").fetchall()
        ] == ["old", "external-wal-commit"]
        assert wal.exists()
    finally:
        connection.close()


def test_rollback_withholds_repaired_claim_after_final_sidecar_check(
    tmp_path, monkeypatch
):
    target = _simple_database(tmp_path / "app.db", version=13, rows=("old",))
    backup = _simple_database(tmp_path / "backup.db", version=13, rows=("new",))
    original_error = BackupError("injected post-publication verification failure")
    recovery_holder = []
    writer_holder = []
    real_prepare = backup_store._prepare_recovery
    real_verify = backup_store.verify_backup
    real_assert_sidecars_absent = backup_store._assert_sidecars_absent
    injected = False

    def remember_recovery(*args, **kwargs):
        recovery = real_prepare(*args, **kwargs)
        recovery_holder.append(recovery)
        return recovery

    def fail_restored_target(path, **kwargs):
        if Path(path) == target:
            raise original_error
        return real_verify(path, **kwargs)

    def add_genuine_wal_after_final_check(path, *, stage):
        nonlocal injected
        result = real_assert_sidecars_absent(path, stage=stage)
        if stage == "after rollback verification and before acceptance":
            assert not Path(f"{target}-wal").exists()
            writer = sqlite3.connect(str(target))
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            writer.execute(
                "INSERT INTO items(label) VALUES ('late-external-wal-commit')"
            )
            writer.commit()
            writer_holder.append(writer)
            injected = True
        return result

    monkeypatch.setattr(backup_store, "_prepare_recovery", remember_recovery)
    monkeypatch.setattr(backup_store, "verify_backup", fail_restored_target)
    monkeypatch.setattr(
        backup_store, "_assert_sidecars_absent", add_genuine_wal_after_final_check
    )

    with pytest.raises(BackupError) as info:
        restore_backup_file(backup, target)

    assert info.value is original_error
    assert injected
    recovery = recovery_holder[0]
    assert recovery.verified is True
    assert recovery.snapshot is not None and recovery.snapshot.exists()
    assert _values(recovery.snapshot, "SELECT label FROM items") == ["old"]
    wal = Path(f"{target}-wal")
    assert wal.exists()
    assert _values(target, "SELECT label FROM items") == [
        "old",
        "late-external-wal-commit",
    ]
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "repair acceptance was withheld" in notes
    assert "rollback was not accepted as repaired" in notes
    assert str(recovery.snapshot) in notes
    writer_holder[0].close()
