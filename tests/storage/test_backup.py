from __future__ import annotations

import pytest

from atomic_lab.storage.backup import (
    GIB,
    BackupError,
    check_disk_admission,
    create_backup,
    estimate_required_bytes,
    verify_backup,
)
from atomic_lab.storage.database import SCHEMA_VERSION, Database


def _seeded_database(path) -> Database:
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


def test_backup_round_trip_and_verification(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    destination = tmp_path / "backup.db"

    report = create_backup(db.connection, destination)
    assert destination.exists()
    assert report.schema_version == SCHEMA_VERSION

    verification = verify_backup(
        destination,
        expected_schema_version=SCHEMA_VERSION,
        expected_counts={"games": 1, "import_jobs": 1},
        samples=[("SELECT white, black, result FROM games ORDER BY id", [("alice", "bob", "1-0")])],
        quick_check=True,
    )
    assert verification.schema_version == SCHEMA_VERSION
    assert verification.counts["games"] == 1
    assert verification.samples_matched == 1
    assert verification.quick_check == "ok"
    db.close()


def test_backup_survives_live_wal_writes(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    # Commit extra rows without checkpointing; the Online Backup API must still
    # capture a consistent snapshot (a raw file copy would miss the WAL).
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO games(white, black, result, initial_fen, pgn, source)
            VALUES ('carol', 'dave', '0-1', 'startpos', '1. d4', 'test')
            """
        )
    destination = tmp_path / "backup.db"
    create_backup(db.connection, destination)

    verification = verify_backup(
        destination,
        expected_schema_version=SCHEMA_VERSION,
        expected_counts={"games": 2},
    )
    assert verification.counts["games"] == 2
    db.close()


def test_backup_never_overwrites_existing_file(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    destination = tmp_path / "backup.db"
    create_backup(db.connection, destination)
    marker = destination.read_bytes()
    with pytest.raises(BackupError):
        create_backup(db.connection, destination)
    assert destination.read_bytes() == marker
    db.close()


def test_verify_detects_schema_version_mismatch(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    destination = tmp_path / "backup.db"
    create_backup(db.connection, destination)
    with pytest.raises(BackupError):
        verify_backup(destination, expected_schema_version=SCHEMA_VERSION + 1)
    db.close()


def test_verify_detects_count_mismatch(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    destination = tmp_path / "backup.db"
    create_backup(db.connection, destination)
    with pytest.raises(BackupError):
        verify_backup(destination, expected_counts={"games": 999})
    db.close()


def test_verify_detects_sample_mismatch(tmp_path):
    db = _seeded_database(tmp_path / "app.db")
    destination = tmp_path / "backup.db"
    create_backup(db.connection, destination)
    with pytest.raises(BackupError):
        verify_backup(
            destination,
            samples=[("SELECT result FROM games ORDER BY id", [("0-1",)])],
        )
    db.close()


def test_verify_missing_backup_raises(tmp_path):
    with pytest.raises(BackupError):
        verify_backup(tmp_path / "absent.db")


def test_estimate_required_bytes_matches_spec():
    rows = 1_000
    database_bytes = 10 * GIB
    index_bytes = rows * 113
    reserve = max(int(database_bytes * 0.20), GIB)
    assert estimate_required_bytes(rows, database_bytes) == index_bytes * 3 + reserve


def test_estimate_reserve_floor_is_one_gib():
    assert estimate_required_bytes(0, 0) == GIB


def test_check_disk_admission_raises_when_insufficient(tmp_path):
    with pytest.raises(BackupError):
        check_disk_admission(
            tmp_path,
            explorer_rows=1_000_000,
            database_bytes=10 * GIB,
            free_bytes=0,
        )


def test_check_disk_admission_returns_requirement_when_room(tmp_path):
    required = check_disk_admission(
        tmp_path,
        explorer_rows=10,
        database_bytes=1024,
        free_bytes=10 * GIB,
    )
    assert required == estimate_required_bytes(10, 1024)


def test_check_disk_admission_accounts_for_backup_volume(tmp_path):
    rows = 1_000_000
    database_bytes = 10 * GIB
    base = estimate_required_bytes(rows, database_bytes)
    backup_bytes = 5 * GIB
    with pytest.raises(BackupError):
        check_disk_admission(
            tmp_path,
            explorer_rows=rows,
            database_bytes=database_bytes,
            backup_bytes=backup_bytes,
            free_bytes=base + backup_bytes - 1,
        )
