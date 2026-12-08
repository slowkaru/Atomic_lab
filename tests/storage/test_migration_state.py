from __future__ import annotations

import sqlite3
import threading

import pytest

from atomic_lab.storage.database import (
    MIGRATION_CANCEL_TARGETS,
    MIGRATION_STATES,
    SCHEMA_VERSION,
    Database,
    DatabaseUnreadable,
    IllegalMigrationTransition,
    MigrationError,
    NewerSchemaUnsupported,
    ProtectedUpgradeRequired,
    _upgrade_needs_protection,
    peek_database_state,
    requires_protected_upgrade,
)


def _tables(db: Database) -> set[str]:
    return {
        row[0]
        for row in db.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


def _maintenance(db: Database) -> sqlite3.Row:
    return db.connection.execute(
        "SELECT * FROM migration_maintenance WHERE id = 1"
    ).fetchone()


def _bootstrap_row(db: Database) -> sqlite3.Row:
    return db.connection.execute(
        "SELECT 1 FROM migration_bootstrap WHERE id = 1"
    ).fetchone()


def _make_v12_without_bootstrap(path) -> None:
    """Build a finished database, then strip v13 metadata to look like a legacy v12.

    This reproduces a healthy v1-v12 database that never created
    ``migration_bootstrap`` (because ``_migrate_base`` never ran on it).
    """
    with Database(str(path)) as db:
        db.migrate()
        db.connection.execute("DROP TABLE IF EXISTS migration_bootstrap")
        db.connection.execute("DROP TABLE IF EXISTS migration_maintenance")
        db.connection.execute("PRAGMA user_version = 12")
        db.connection.commit()


# --------------------------------------------------------------------------- #
# Fresh install / metadata
# --------------------------------------------------------------------------- #

def test_fresh_install_reaches_v13_with_valid_metadata(tmp_path):
    db = Database(str(tmp_path / "fresh.db"))
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    assert db.schema_compatibility_ready() is True
    row = _maintenance(db)
    assert row["id"] == 1
    assert row["target_version"] == SCHEMA_VERSION
    assert row["state"] == "schema_ready"
    assert row["backup_verified"] is None
    assert row["attempts"] == 0
    db.close()


def test_bootstrap_marker_removed_when_v13_completes(tmp_path):
    db = Database(str(tmp_path / "boot.db"))
    db.migrate()
    assert _bootstrap_row(db) is None
    db.close()


def test_compatibility_ready_false_before_migration(tmp_path):
    db = Database(str(tmp_path / "pre.db"))
    assert db.schema_version() == 0
    assert db.schema_compatibility_ready() is False
    db.close()


# --------------------------------------------------------------------------- #
# T1 semantics
# --------------------------------------------------------------------------- #

def test_t1_stamps_version_one_before_further_steps(tmp_path):
    db = Database(str(tmp_path / "t1.db"))
    seen: dict[str, int] = {}

    def spy():
        seen["version"] = db.schema_version()
        raise RuntimeError("stop after v2")

    db._migrate_v2 = spy
    with pytest.raises(RuntimeError):
        db.migrate()
    # The base transaction committed version 1 before the next step ran.
    assert seen["version"] == 1
    db.close()


def test_base_schema_not_reexecuted_when_healthy(tmp_path):
    db = Database(str(tmp_path / "dup.db"))
    db.migrate()
    calls: list[int] = []
    original = db._migrate_base

    def spy(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    db._migrate_base = spy
    db.migrate()
    assert calls == []
    db.close()


def test_base_schema_heals_missing_object(tmp_path):
    db = Database(str(tmp_path / "heal.db"))
    db.migrate()
    db.connection.execute("DROP TABLE explanation_cache")
    db.migrate()
    assert "explanation_cache" in _tables(db)
    assert db.schema_version() == SCHEMA_VERSION
    db.close()


def test_step_skips_already_applied_version(tmp_path):
    db = Database(str(tmp_path / "skip.db"))
    db.migrate()
    calls: list[int] = []
    db._run_migration_step(2, lambda: calls.append(1))
    assert calls == []
    db.close()


def test_step_rejects_newer_version_before_skipping(tmp_path):
    db = Database(str(tmp_path / "newer_step.db"))
    db.migrate()
    db.connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(NewerSchemaUnsupported):
        db._run_migration_step(2, lambda: None)
    with pytest.raises(NewerSchemaUnsupported):
        db._apply_base_transaction()
    db.close()


# --------------------------------------------------------------------------- #
# Concurrency
# --------------------------------------------------------------------------- #

def test_two_concurrent_fresh_installs_never_downgrade(tmp_path):
    path = tmp_path / "race.db"
    # Both handles are opened before the race starts, so the test exercises the
    # migration race rather than SQLite's ``journal_mode = WAL`` construction
    # race (which can return a transient ``database is locked``).
    databases = [Database(str(path)), Database(str(path))]
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    versions: list[int] = []

    def worker(db: Database) -> None:
        try:
            barrier.wait(timeout=10)
            db.migrate()
            versions.append(db.schema_version())
        except BaseException as exc:  # noqa: BLE001 - surfaced through ``errors``
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(db,)) for db in databases]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    for db in databases:
        db.close()

    assert not errors, errors
    assert versions == [SCHEMA_VERSION, SCHEMA_VERSION]

    db = Database(str(path))
    assert db.schema_version() == SCHEMA_VERSION
    assert db.schema_compatibility_ready() is True
    assert _bootstrap_row(db) is None
    db.close()


def test_late_first_transaction_cannot_downgrade(tmp_path, monkeypatch):
    path = tmp_path / "late.db"
    late = Database(str(path))  # constructed while the file is still empty
    release = threading.Event()
    real_schema_version = Database.schema_version

    def stalled(self):
        value = real_schema_version(self)
        if self is late and not release.is_set():
            release.wait(timeout=10)
        return value

    monkeypatch.setattr(Database, "schema_version", stalled)

    finisher = Database(str(path))
    finisher.migrate()
    assert finisher.schema_version() == SCHEMA_VERSION
    finisher.close()

    release.set()
    late.migrate()
    assert late.schema_version() == SCHEMA_VERSION
    assert _bootstrap_row(late) is None
    late.close()


# --------------------------------------------------------------------------- #
# Read-only peek / gate
# --------------------------------------------------------------------------- #

def test_peek_nonexistent_database_is_fresh(tmp_path):
    state = peek_database_state(tmp_path / "missing.db")
    assert state.exists is False
    assert state.readable is True
    assert state.version is None
    assert requires_protected_upgrade(state) is False


def test_peek_v12_without_bootstrap_table_is_readable(tmp_path):
    path = tmp_path / "legacy12.db"
    _make_v12_without_bootstrap(path)

    state = peek_database_state(path)
    assert state.exists is True
    assert state.readable is True
    assert state.version == 12
    assert state.bootstrap_marker is False
    assert requires_protected_upgrade(state) is True

    with pytest.raises(ProtectedUpgradeRequired):
        Database(str(path))

    # ...and opens fine with the explicit test override.
    db = Database(str(path), _allow_unprotected_upgrade=True)
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    db.close()


def test_peek_corrupt_database_is_unreadable(tmp_path):
    path = tmp_path / "corrupt.db"
    path.write_bytes(b"definitely not a sqlite database" * 16)
    state = peek_database_state(path)
    assert state.exists is True
    assert state.readable is False
    # Upgrade protection is irrelevant for a file that cannot be read at all;
    # readability is enforced by its own (earlier) gate, so this must be False.
    assert requires_protected_upgrade(state) is False
    with pytest.raises(DatabaseUnreadable):
        Database(str(path))


def test_gate_allows_fresh_and_current(tmp_path):
    assert requires_protected_upgrade(peek_database_state(tmp_path / "new.db")) is False

    db = Database(str(tmp_path / "current.db"))
    db.migrate()
    db.close()
    assert requires_protected_upgrade(peek_database_state(tmp_path / "current.db")) is False


@pytest.mark.parametrize("version", list(range(0, SCHEMA_VERSION)))
def test_bootstrap_marker_makes_incomplete_versions_safe(version):
    assert _upgrade_needs_protection(version, True, True) is False


def test_legacy_db_without_marker_still_protected():
    assert _upgrade_needs_protection(12, True, False) is True
    assert _upgrade_needs_protection(0, True, False) is True
    assert _upgrade_needs_protection(0, False, False) is False


# --------------------------------------------------------------------------- #
# Recovery
# --------------------------------------------------------------------------- #

def test_fresh_install_resumes_after_t1(tmp_path):
    path = tmp_path / "resume_t1.db"
    db = Database(str(path))

    def boom():
        raise RuntimeError("interrupted in v2")

    db._migrate_v2 = boom
    with pytest.raises(RuntimeError):
        db.migrate()
    assert db.schema_version() == 1
    db.close()

    state = peek_database_state(path)
    assert state.bootstrap_marker is True
    assert requires_protected_upgrade(state) is False

    db2 = Database(str(path))
    db2.migrate()
    assert db2.schema_version() == SCHEMA_VERSION
    assert _bootstrap_row(db2) is None
    db2.close()


def test_fresh_install_resumes_mid_migration(tmp_path):
    path = tmp_path / "resume_mid.db"
    db = Database(str(path))
    original = db._migrate_v5

    def boom():
        raise RuntimeError("interrupted in v5")

    db._migrate_v5 = boom
    with pytest.raises(RuntimeError):
        db.migrate()
    assert db.schema_version() == 4
    db.close()

    state = peek_database_state(path)
    assert state.version == 4
    assert state.bootstrap_marker is True
    assert requires_protected_upgrade(state) is False

    db2 = Database(str(path))
    db2.migrate()
    assert db2.schema_version() == SCHEMA_VERSION
    assert _bootstrap_row(db2) is None
    db2.close()


def test_v13_failure_rolls_back_and_recovers(tmp_path):
    path = tmp_path / "v13fail.db"
    db = Database(str(path))
    original = db._migrate_v13

    def boom():
        raise RuntimeError("v13 interrupted")

    db._migrate_v13 = boom
    with pytest.raises(RuntimeError):
        db.migrate()
    assert db.schema_version() == 12
    assert "migration_maintenance" not in _tables(db)
    # The fresh-install marker survives a failed v13, so the retry is allowed.
    assert _bootstrap_row(db) is not None

    db._migrate_v13 = original
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    assert db.schema_compatibility_ready() is True
    db.close()


def test_v12_upgrade_without_bootstrap_table(tmp_path):
    path = tmp_path / "v12.db"
    _make_v12_without_bootstrap(path)
    assert peek_database_state(path).bootstrap_marker is False

    db = Database(str(path), _allow_unprotected_upgrade=True)
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    assert _maintenance(db)["state"] == "schema_ready"
    assert _bootstrap_row(db) is None
    db.close()


# --------------------------------------------------------------------------- #
# Maintenance metadata validation
# --------------------------------------------------------------------------- #

def _open_v13(tmp_path, name: str) -> Database:
    db = Database(str(tmp_path / name))
    db.migrate()
    return db


def _replace_maintenance(db: Database, create_sql: str, insert_sql: str | None = None) -> None:
    db.connection.execute("DROP TABLE migration_maintenance")
    db.connection.execute(create_sql)
    if insert_sql is not None:
        db.connection.execute(insert_sql)


_FULL_MAINTENANCE = """
    CREATE TABLE migration_maintenance (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        target_version INTEGER NOT NULL,
        state TEXT NOT NULL,
        backup_path TEXT,
        backup_verified INTEGER,
        owner TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
"""


def test_metadata_missing_table_raises(tmp_path):
    db = _open_v13(tmp_path, "m_missing.db")
    db.connection.execute("DROP TABLE migration_maintenance")
    with pytest.raises(MigrationError):
        db.schema_compatibility_ready()
    db.close()


def test_metadata_missing_column_raises(tmp_path):
    db = _open_v13(tmp_path, "m_cols.db")
    _replace_maintenance(db, "CREATE TABLE migration_maintenance (id INTEGER PRIMARY KEY)")
    with pytest.raises(MigrationError):
        db._validate_maintenance_metadata()
    db.close()


def test_metadata_zero_rows_raises(tmp_path):
    db = _open_v13(tmp_path, "m_zero.db")
    db.connection.execute("DELETE FROM migration_maintenance")
    with pytest.raises(MigrationError):
        db._validate_maintenance_metadata()
    db.close()


def test_metadata_two_rows_raises(tmp_path):
    db = _open_v13(tmp_path, "m_two.db")
    _replace_maintenance(
        db,
        "CREATE TABLE migration_maintenance ("
        "id INTEGER PRIMARY KEY, target_version INTEGER, state TEXT, "
        "backup_path TEXT, backup_verified INTEGER, owner TEXT, "
        "attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, "
        "started_at TEXT, updated_at TEXT)",
        "INSERT INTO migration_maintenance(id, target_version, state) "
        f"VALUES (1, {SCHEMA_VERSION}, 'schema_ready'), (2, {SCHEMA_VERSION}, 'schema_ready')",
    )
    with pytest.raises(MigrationError):
        db._validate_maintenance_metadata()
    db.close()


def test_metadata_wrong_id_raises(tmp_path):
    db = _open_v13(tmp_path, "m_id.db")
    _replace_maintenance(
        db,
        "CREATE TABLE migration_maintenance ("
        "id INTEGER PRIMARY KEY, target_version INTEGER, state TEXT, "
        "backup_path TEXT, backup_verified INTEGER, owner TEXT, "
        "attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, "
        "started_at TEXT, updated_at TEXT)",
        "INSERT INTO migration_maintenance(id, target_version, state) "
        f"VALUES (2, {SCHEMA_VERSION}, 'schema_ready')",
    )
    with pytest.raises(MigrationError):
        db._validate_maintenance_metadata()
    db.close()


def test_metadata_wrong_target_version_raises(tmp_path):
    db = _open_v13(tmp_path, "m_target.db")
    db.connection.execute("UPDATE migration_maintenance SET target_version = 12")
    with pytest.raises(MigrationError):
        db._validate_maintenance_metadata()
    db.close()


def test_metadata_invalid_state_raises(tmp_path):
    db = _open_v13(tmp_path, "m_state.db")
    db.connection.execute("UPDATE migration_maintenance SET state = 'bogus'")
    with pytest.raises(MigrationError):
        db._validate_maintenance_metadata()
    db.close()


def test_metadata_invalid_backup_verified_raises(tmp_path):
    db = _open_v13(tmp_path, "m_backup.db")
    db.connection.execute("UPDATE migration_maintenance SET backup_verified = 7")
    with pytest.raises(MigrationError):
        db._validate_maintenance_metadata()
    db.close()


def test_metadata_malformed_schema_is_controlled_error(tmp_path):
    db = _open_v13(tmp_path, "m_malformed.db")
    _replace_maintenance(db, "CREATE TABLE migration_maintenance (id INTEGER)")
    with pytest.raises(MigrationError):
        db._validate_maintenance_metadata()
    db.close()


# --------------------------------------------------------------------------- #
# State machine
# --------------------------------------------------------------------------- #

def test_cancel_targets_cover_all_states():
    assert set(MIGRATION_CANCEL_TARGETS) == set(MIGRATION_STATES)
    assert all(target in MIGRATION_STATES for target in MIGRATION_CANCEL_TARGETS.values())


def test_advance_follows_legal_edges(tmp_path):
    db = _open_v13(tmp_path, "sm.db")
    db._advance_migration_state("index_pending")
    assert _maintenance(db)["state"] == "index_pending"
    db._advance_migration_state("index_building")
    db._advance_migration_state("index_verifying")
    db._advance_migration_state("publish_pending")
    db._advance_migration_state("complete")
    assert _maintenance(db)["state"] == "complete"
    db.close()


def test_illegal_transition_raises(tmp_path):
    db = _open_v13(tmp_path, "ill.db")
    with pytest.raises(IllegalMigrationTransition):
        db._advance_migration_state("publish_pending")
    db.close()


def test_unknown_target_raises(tmp_path):
    db = _open_v13(tmp_path, "unk_target.db")
    with pytest.raises(IllegalMigrationTransition):
        db._advance_migration_state("bogus")
    db.close()


def test_unknown_stored_state_raises_migration_error(tmp_path):
    db = _open_v13(tmp_path, "unk_state.db")
    db.connection.execute("UPDATE migration_maintenance SET state = 'weird'")
    with pytest.raises(MigrationError) as excinfo:
        db._read_migration_state()
    assert not isinstance(excinfo.value, KeyError)
    with pytest.raises(MigrationError):
        db._advance_migration_state("schema_ready")
    with pytest.raises(MigrationError):
        db.cancel_migration(reason="x")
    db.close()


def test_advance_bump_attempts(tmp_path):
    db = _open_v13(tmp_path, "attempts.db")
    db._advance_migration_state("index_pending", bump_attempts=True)
    assert _maintenance(db)["attempts"] == 1
    db.close()


def test_cancel_from_active_state_returns_to_pending(tmp_path):
    db = _open_v13(tmp_path, "cancel_active.db")
    db._advance_migration_state("index_pending")
    db._advance_migration_state("index_building")
    db.cancel_migration(reason="user cancelled")
    row = _maintenance(db)
    assert row["state"] == "index_pending"
    assert row["last_error"] == "user cancelled"
    assert row["attempts"] == 1
    db.close()


def test_cancel_from_idle_state_is_noop(tmp_path):
    db = _open_v13(tmp_path, "cancel_idle.db")
    before = _maintenance(db)
    db.cancel_migration(reason="nothing running")
    after = _maintenance(db)
    assert after["state"] == before["state"]
    assert after["attempts"] == before["attempts"]
    db.close()


def test_cancel_from_complete_is_noop(tmp_path):
    db = _open_v13(tmp_path, "cancel_complete.db")
    db._advance_migration_state("index_pending")
    db._advance_migration_state("index_building")
    db._advance_migration_state("index_verifying")
    db._advance_migration_state("publish_pending")
    db._advance_migration_state("complete")
    db.cancel_migration(reason="too late")
    assert _maintenance(db)["state"] == "complete"
    db.close()


# --------------------------------------------------------------------------- #
# Reset preservation and index stability
# --------------------------------------------------------------------------- #

def test_resets_preserve_maintenance_metadata(tmp_path):
    db = _open_v13(tmp_path, "reset.db")
    db.clear_mistakes_data()
    assert _maintenance(db)["state"] == "schema_ready"
    db.clear_all_data()
    assert _maintenance(db)["state"] == "schema_ready"
    assert _bootstrap_row(db) is None
    db.close()


def test_v13_upgrade_leaves_legacy_index_and_defers_covering_index(tmp_path):
    """The v12 -> v13 upgrade must not build the large covering index.

    ``migrate`` leaves the legacy Explorer index exactly as it was and never
    creates ``idx_explorer_position_key_v12``: the covering index is deferred to
    the shadow build (Phase 4).
    """
    path = tmp_path / "index.db"
    _make_v12_without_bootstrap(path)
    db = Database(str(path), _allow_unprotected_upgrade=True)
    db.migrate()
    columns = [
        row[2]
        for row in db.connection.execute("PRAGMA index_xinfo(idx_explorer_position_key)")
        if row[5] == 1
    ]
    assert columns == ["position_key", "first_occurrence", "game_id"]
    shadow = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' "
        "AND name = 'idx_explorer_position_key_v12'"
    ).fetchone()
    assert shadow is None
    db.close()
