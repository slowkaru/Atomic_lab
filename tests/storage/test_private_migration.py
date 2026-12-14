from __future__ import annotations

import json
import hashlib
import multiprocessing
import os
import sqlite3
from types import SimpleNamespace
from contextlib import closing
from contextlib import contextmanager
from pathlib import Path

import pytest

from atomic_lab.storage.database import (
    MIGRATION_UPGRADE_ENABLED,
    Database,
    ProtectedUpgradeRequired,
)
from atomic_lab.storage import private_migration


def _create_raced_destination(start_event, complete_event, destination: str) -> None:
    if not start_event.wait(timeout=30):
        raise TimeoutError("publication race was not released")
    try:
        with Path(destination).open("xb") as stream:
            stream.write(b"created-by-competing-process")
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        complete_event.set()


def _make_v8_fixture(path: Path) -> dict[str, int]:
    database = Database(":memory:")
    with database.maintenance_ownership():
        database._apply_base_transaction()
        for version, step in database._migration_steps():
            if version > 8:
                break
            database._run_migration_step(version, step)
        database.connection.execute(
            """
            INSERT INTO games(
                white, black, result, initial_fen, pgn, variant, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "preserved-white",
                "preserved-black",
                "1-0",
                "startpos",
                "1. e4",
                "chess",
                "fixture",
            ),
        )
        database.connection.execute(
            """
            INSERT INTO import_jobs(
                source_kind, source_name, status
            ) VALUES (?, ?, ?)
            """,
            ("fixture", "preserved-fixture", "complete"),
        )
        job_id = int(
            database.connection.execute(
                "SELECT id FROM import_jobs WHERE source_name='preserved-fixture'"
            ).fetchone()[0]
        )
        database.connection.execute(
            """
            INSERT INTO imported_games(
                job_id, source_kind, source_game_id, white, black,
                result, variant, played_at, pgn_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                "fixture",
                "game-1",
                "preserved-white",
                "preserved-black",
                "1-0",
                "chess",
                1700000000,
                "preserved-pgn-hash",
            ),
        )
        database.connection.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
            ("preserved_setting", "preserved-value"),
        )
        database.connection.execute(
            """
            INSERT OR IGNORE INTO explorer_positions(
                game_id, ply, position_key, fen, played_move, played_san,
                result, halfmove_clock, fullmove_number, repetition_count,
                history_known, first_occurrence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1,
                0,
                "fixture-position",
                "startpos",
                "e2e4",
                "e4",
                "1-0",
                0,
                1,
                0,
                1,
                1,
            ),
        )
        database.connection.commit()
        database.connection.execute("DROP TABLE IF EXISTS migration_bootstrap")
        database.connection.execute("PRAGMA user_version = 8")
        database.connection.commit()

    with closing(sqlite3.connect(path)) as target:
        database.connection.backup(target)
    database.close()

    counts = {}
    with closing(sqlite3.connect(path)) as connection:
        for table in (
            "games",
            "settings",
            "import_jobs",
            "imported_games",
            "explorer_positions",
        ):
            try:
                counts[table] = int(
                    connection.execute(
                        f'SELECT COUNT(*) FROM "{table}"'
                    ).fetchone()[0]
                )
            except sqlite3.OperationalError:
                counts[table] = 0
    return counts


def _create_manifest(tmp_path: Path, private: Path, original: Path) -> tuple[dict, Path]:
    run_id = "3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6"
    payload = private_migration.create_run_manifest(
        run_id=run_id,
        original_database_path=original,
        private_database_path=private,
        staging_root=tmp_path,
    )
    manifest = tmp_path / f"migration-manifest-{run_id}.json"
    return payload, manifest


@pytest.mark.skipif(os.name != "nt", reason="protected publication requires Windows")
def test_populated_v8_private_migration_preserves_data(tmp_path):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    counts = _make_v8_fixture(private)

    _, manifest = _create_manifest(staging, private, original)
    result = private_migration.migrate_private_database(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        original_database_path=original,
    )

    assert result["status"] == "complete", result
    evidence = result["backup_evidence"]
    assert evidence["schema_version"] == 8
    assert evidence["integrity_check"] == "ok"
    assert evidence["sha256"] == hashlib.sha256(
        Path(evidence["backup_path"]).read_bytes()
    ).hexdigest().upper()
    assert evidence["size"] == Path(evidence["backup_path"]).stat().st_size
    artifact_directory = Path(evidence["backup_path"]).parent
    assert not list(artifact_directory.glob("*.partial-*"))
    post = result["post_migration"]
    assert post["schema_version"] == 13
    assert post["integrity_check"] == ["ok"]
    assert post["maintenance_state"] in {
        "schema_ready",
        "coverage_pending",
        "index_pending",
        "complete",
    }
    for table, count in counts.items():
        assert post["preserved"][table]["count"] == count


def test_original_path_rejected_before_database_construction(tmp_path, monkeypatch):
    staging = tmp_path / "private-run"
    staging.mkdir()
    original = staging / "atomic-lab.db"
    original.write_bytes(b"not sqlite")
    manifest_payload = {
        "format": private_migration.MANIFEST_FORMAT,
        "run_id": "3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        "original_database_path": str(original),
        "private_database_path": str(original),
        "canonical_database_path": str(original),
        "staging_root": str(staging),
        "volume_serial": 0,
        "file_id": "0",
        "size": original.stat().st_size,
        "sha256": private_migration._sha256(original),
    }
    manifest = staging / "manifest.json"
    manifest.write_text(json.dumps(manifest_payload), encoding="utf-8")

    def forbidden_database(*args, **kwargs):
        raise AssertionError("SQLite/Database construction must not occur")

    monkeypatch.setattr(private_migration, "Database", forbidden_database)
    with pytest.raises(
        private_migration.PrivateMigrationError,
        match="Original",
    ):
        private_migration.migrate_private_database(manifest)


def test_invalid_run_id_is_rejected(tmp_path):
    private = tmp_path / "private.db"
    private.write_bytes(b"fixture")
    original = tmp_path / "original.db"
    payload, manifest = _create_manifest(tmp_path, private, original)
    payload["run_id"] = "00000000-0000-0000-0000-000000000000"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(private_migration.PrivateMigrationError, match="run ID does not match"):
        private_migration.validate_run_manifest(
            manifest,
            run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        )


def test_migration_manifest_publication_is_durable_and_no_overwrite(tmp_path):
    private = tmp_path / "private.db"
    _make_v8_fixture(private)
    original = tmp_path / "original.db"
    original.write_bytes(b"fixture original")
    _, manifest = _create_manifest(tmp_path, private, original)
    published_bytes = manifest.read_bytes()

    with pytest.raises(
        private_migration.PrivateMigrationError,
        match="Could not durably publish",
    ):
        private_migration.create_run_manifest(
            run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
            original_database_path=original,
            private_database_path=private,
            staging_root=tmp_path,
        )

    assert manifest.read_bytes() == published_bytes
    assert not list(tmp_path.glob(manifest.name + ".partial-*"))


def test_global_migration_gate_remains_disabled():
    assert MIGRATION_UPGRADE_ENABLED is False


@pytest.mark.skipif(os.name == "nt", reason="Windows provides the protected publication API")
def test_protected_no_overwrite_publication_fails_closed_off_windows(tmp_path):
    source = tmp_path / "source.partial"
    destination = tmp_path / "published.db"
    source.write_bytes(b"source")
    destination.write_bytes(b"existing")

    with pytest.raises(
        private_migration.backup_store.BackupError,
        match="supported only on Windows",
    ):
        private_migration.backup_store._durable_publish_new(source, destination)

    assert source.read_bytes() == b"source"
    assert destination.read_bytes() == b"existing"


def test_ordinary_database_construction_cannot_bypass_private_upgrade(tmp_path):
    private = tmp_path / "private.db"
    _make_v8_fixture(private)

    with pytest.raises(ProtectedUpgradeRequired):
        Database(private)
    with pytest.raises(TypeError):
        Database(private, _private_migration_run_id="arbitrary-run")


@pytest.mark.skipif(os.name != "nt", reason="protected publication requires Windows")
def test_private_ownership_precedes_sqlite_open_and_identity_remains_pinned(
    tmp_path,
    monkeypatch,
):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)
    owner_active = False
    opened = []
    original_owner = Database.maintenance_ownership
    original_open = Database._open_shared_connection
    original_verify = private_migration.WindowsIdentityPin.verify
    identity_checks = []

    @contextmanager
    def observed_owner(self, *args, **kwargs):
        nonlocal owner_active
        with original_owner(self, *args, **kwargs) as cancel:
            owner_active = True
            try:
                yield cancel
            finally:
                owner_active = False

    def observed_open(self, *, private_migration=False):
        assert owner_active
        assert private_migration
        self._private_migration_capability.verify_identity()
        opened.append(self.path)
        return original_open(self, private_migration=private_migration)

    def observed_verify(self, *, verify_content=True):
        identity_checks.append(verify_content)
        return original_verify(self, verify_content=verify_content)

    monkeypatch.setattr(Database, "maintenance_ownership", observed_owner)
    monkeypatch.setattr(Database, "_open_shared_connection", observed_open)
    monkeypatch.setattr(
        private_migration.WindowsIdentityPin,
        "verify",
        observed_verify,
    )
    result = private_migration.migrate_private_database(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        original_database_path=original,
    )
    assert result["status"] == "complete", result
    assert opened == [private]
    assert identity_checks.count(False) >= 10


@pytest.mark.skipif(os.name != "nt", reason="protected publication requires Windows")
def test_preservation_snapshot_runs_inside_maintenance_ownership(
    tmp_path,
    monkeypatch,
):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)
    owner_active = False
    original_owner = Database.maintenance_ownership
    original_capture = private_migration.capture_data_preservation

    @contextmanager
    def observed_owner(self, *args, **kwargs):
        nonlocal owner_active
        with original_owner(self, *args, **kwargs) as cancel:
            owner_active = True
            try:
                yield cancel
            finally:
                owner_active = False

    def observed_capture(connection):
        assert owner_active
        return original_capture(connection)

    monkeypatch.setattr(Database, "maintenance_ownership", observed_owner)
    monkeypatch.setattr(private_migration, "capture_data_preservation", observed_capture)
    result = private_migration.migrate_private_database(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        original_database_path=original,
    )
    assert result["status"] == "complete", result


@pytest.mark.skipif(os.name != "nt", reason="protected publication requires Windows")
def test_failure_copy_runs_after_sqlite_connection_is_closed(tmp_path, monkeypatch):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)
    closed = False
    owner_active = False
    original_owner = Database.maintenance_ownership
    original_close = Database.close_private_connection
    original_copy = private_migration._copy_failure_artifacts

    @contextmanager
    def observed_owner(self, *args, **kwargs):
        nonlocal owner_active
        with original_owner(self, *args, **kwargs) as cancel:
            owner_active = True
            try:
                yield cancel
            finally:
                owner_active = False

    def interrupted(self):
        Path(str(self.path) + "-journal").write_bytes(b"failure-sidecar")
        raise RuntimeError("injected migration interruption")

    def observed_close(self):
        nonlocal closed
        original_close(self)
        closed = self._connection is None

    def observed_copy(**kwargs):
        assert closed
        assert owner_active
        return original_copy(**kwargs)

    monkeypatch.setattr(Database, "maintenance_ownership", observed_owner)
    monkeypatch.setattr(Database, "_migrate_v9_through_v13_locked", interrupted)
    monkeypatch.setattr(Database, "close_private_connection", observed_close)
    monkeypatch.setattr(private_migration, "_copy_failure_artifacts", observed_copy)
    result = private_migration.migrate_private_database(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        original_database_path=original,
    )
    assert result["status"] == "failed"
    assert result["recovery"]["failed_sidecars"]
    assert Path(result["recovery"]["failed_sidecars"][0]).read_bytes() == b"failure-sidecar"
    assert Path(result["recovery"]["raw_staged_input"], private.name).is_file()


@pytest.mark.skipif(os.name != "nt", reason="protected publication requires Windows")
def test_backup_evidence_publication_failure_prevents_ddl(tmp_path, monkeypatch):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)
    ddl = []

    original_publish = private_migration._fsync_json_atomic

    def fail_evidence(path, *args, **kwargs):
        if Path(path).name.endswith(".migration-evidence.json"):
            raise OSError("injected durable evidence publication failure")
        return original_publish(path, *args, **kwargs)

    monkeypatch.setattr(private_migration, "_fsync_json_atomic", fail_evidence)
    monkeypatch.setattr(
        Database,
        "_migrate_v9_through_v13_locked",
        lambda self: ddl.append("ddl"),
    )
    result = private_migration.migrate_private_database(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        original_database_path=original,
    )
    assert result["status"] == "failed"
    assert ddl == []


@pytest.mark.parametrize("failed_stage", ["before_backup", "before_ddl"])
@pytest.mark.skipif(os.name != "nt", reason="protected publication requires Windows")
def test_disk_admission_failure_at_each_stage_prevents_ddl(
    tmp_path,
    monkeypatch,
    failed_stage,
):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)
    ddl = []
    available = [0] if failed_stage == "before_backup" else [10**12, 0]
    monkeypatch.setattr(
        private_migration.backup_store,
        "disk_usage",
        lambda _path: SimpleNamespace(free=available.pop(0)),
    )
    monkeypatch.setattr(
        Database,
        "_migrate_v9_through_v13_locked",
        lambda self: ddl.append("ddl"),
    )
    result = private_migration.migrate_private_database(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        original_database_path=original,
    )
    assert result["status"] == "failed"
    assert "insufficient disk space" in result["error"].lower()
    assert ddl == []


def test_acl_comparison_detects_unequal_control(monkeypatch, tmp_path):
    left = tmp_path / "left-control.db"
    right = tmp_path / "right-control.db"
    left.write_bytes(b"left")
    right.write_bytes(b"right")
    values = iter(("O:SYG:SYD:(A;;FA;;;SY)", "O:SYG:SYD:(A;;FR;;;SY)"))
    monkeypatch.setattr(private_migration, "windows_sddl", lambda path: next(values))
    assert private_migration.compare_windows_acls(left, right) is False


def test_windows_identity_handle_sharing_flags_are_unchanged():
    class FakeKernel:
        def __init__(self):
            self.calls = []

        def CreateFileW(self, *args):
            self.calls.append(args)
            return 7

    kernel = FakeKernel()
    private_migration._open_private_handle(kernel, r"C:\staging\private.db")
    private_migration._open_directory_pin(kernel, r"C:\staging")
    file_call, directory_call = kernel.calls
    assert file_call[1:6] == (
        private_migration.GENERIC_READ | private_migration.FILE_READ_ATTRIBUTES,
        private_migration.FILE_SHARE_READ | private_migration.FILE_SHARE_WRITE,
        None,
        private_migration.OPEN_EXISTING,
        private_migration.FILE_FLAG_OPEN_REPARSE_POINT,
    )
    assert directory_call[1:6] == (
        private_migration.FILE_READ_ATTRIBUTES,
        private_migration.FILE_SHARE_READ,
        None,
        private_migration.OPEN_EXISTING,
        private_migration.FILE_FLAG_BACKUP_SEMANTICS
        | private_migration.FILE_FLAG_OPEN_REPARSE_POINT,
    )


@pytest.mark.skipif(os.name != "nt", reason="protected publication uses Windows rename semantics")
@pytest.mark.parametrize("publication", ["backup", "metadata", "evidence"])
@pytest.mark.parametrize("collision", ["existing", "raced"])
def test_protected_publication_never_replaces_destination_or_runs_ddl(
    tmp_path,
    monkeypatch,
    publication,
    collision,
):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)
    backup = (
        staging
        / "verified-v8-backup"
        / "atomic-lab-v8-3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6.db"
    )
    targets = {
        "backup": backup,
        "metadata": private_migration.backup_store.backup_metadata_path(backup),
        "evidence": backup.with_name(backup.name + ".migration-evidence.json"),
    }
    target = targets[publication]
    target.parent.mkdir(parents=True, exist_ok=True)
    marker = b"created-by-competing-process"
    start_event = complete_event = process = None
    if collision == "existing":
        target.write_bytes(marker)
    else:
        context = multiprocessing.get_context("spawn")
        start_event = context.Event()
        complete_event = context.Event()
        process = context.Process(
            target=_create_raced_destination,
            args=(start_event, complete_event, str(target)),
        )
        process.start()

    ddl = []
    publication_calls = []
    original_publish = private_migration.backup_store._durable_publish_new

    def raced_publish(source, destination):
        if Path(destination) == target and collision == "raced":
            publication_calls.append(Path(destination))
            start_event.set()
            assert complete_event.wait(timeout=30)
            process.join(timeout=30)
            assert process.exitcode == 0
        return original_publish(source, destination)

    monkeypatch.setattr(
        private_migration.backup_store,
        "_durable_publish_new",
        raced_publish,
    )
    monkeypatch.setattr(
        Database,
        "_migrate_v9_through_v13_locked",
        lambda self: ddl.append("ddl"),
    )
    try:
        result = private_migration.migrate_private_database(
            manifest,
            run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
            original_database_path=original,
        )
    finally:
        if process is not None and process.is_alive():
            process.terminate()
            process.join(timeout=5)
    assert result["status"] == "failed"
    assert ddl == []
    assert target.read_bytes() == marker
    assert not list(target.parent.glob(target.name + ".partial-*"))
    if collision == "raced":
        assert publication_calls == [target]


@pytest.mark.skipif(os.name != "nt", reason="Windows directory reparse-point semantics")
def test_exact_directory_reparse_substitution_is_rejected(tmp_path):
    staging = tmp_path / "private-run"
    staging.mkdir()
    real_directory = staging / "real"
    real_directory.mkdir()
    private = real_directory / "atomic-lab.db"
    _make_v8_fixture(private)
    payload, manifest = _create_manifest(staging, private, staging / "original.db")
    alias = staging / "directory-alias"
    try:
        os.symlink(real_directory, alias, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlink creation is not permitted: {exc}")
    payload["private_database_path"] = str(alias / private.name)
    payload["canonical_database_path"] = "\\\\?\\" + str(alias / private.name)
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(private_migration.PrivateMigrationError, match="Reparse-point"):
        private_migration.validate_run_manifest(manifest)


def test_private_migration_requires_schema_eight(tmp_path):
    private = tmp_path / "private.db"
    with Database(str(private)) as database:
        database.migrate()
        assert database.schema_version() == 13

    with Database(str(private)) as database:
        with pytest.raises(
            private_migration.PrivateMigrationError,
            match="requires schema 8",
        ):
            private_migration.create_verified_v8_backup(
                database,
                tmp_path / "backup.db",
            )


def test_combined_disk_admission_is_one_atomic_check(tmp_path, monkeypatch):
    private = tmp_path / "private.db"
    private.write_bytes(b"x" * 4096)
    calls = []

    def require_free_space(target, required, *, operation, free_bytes=None):
        calls.append((Path(target), required, operation, free_bytes))
        raise private_migration.backup_store.BackupError("insufficient disk space")

    monkeypatch.setattr(
        private_migration.backup_store,
        "require_free_space",
        require_free_space,
    )
    with pytest.raises(private_migration.backup_store.BackupError, match="insufficient"):
        private_migration.combined_disk_admission(private, tmp_path)
    assert len(calls) == 1
    assert calls[0][2] == "combined protected private migration"


def test_explicit_acl_comparison_control(tmp_path):
    left = tmp_path / "left.db"
    right = tmp_path / "right.db"
    left.write_bytes(b"left")
    right.write_bytes(b"right")

    if private_migration.os.name == "nt":
        assert private_migration.compare_windows_acls(left, right)
    else:
        assert private_migration.compare_windows_acls(left, right) is True


@pytest.mark.skipif(os.name != "nt", reason="protected publication requires Windows")
def test_exactly_one_private_maintenance_ownership_acquisition(tmp_path):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)
    acquisitions = []
    original_owner = Database.maintenance_ownership

    @contextmanager
    def counted_owner(self, *args, **kwargs):
        acquisitions.append(str(self.path))
        with original_owner(self, *args, **kwargs) as cancel:
            yield cancel

    Database.maintenance_ownership = counted_owner
    try:
        result = private_migration.migrate_private_database(
            manifest,
            run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
            original_database_path=original,
        )
    finally:
        Database.maintenance_ownership = original_owner
    assert result["status"] == "complete", result
    assert len(acquisitions) == 1
    assert os.path.normcase(acquisitions[0]) == os.path.normcase(str(private))


def test_private_ownership_conflict_is_preserved_and_no_migration_runs(tmp_path, monkeypatch):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)
    calls = []

    @contextmanager
    def conflict_owner(self, *args, **kwargs):
        calls.append("ownership")
        raise TimeoutError("maintenance ownership conflict")
        yield

    monkeypatch.setattr(Database, "maintenance_ownership", conflict_owner)
    result = private_migration.migrate_private_database(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        original_database_path=original,
    )
    assert result["status"] == "failed"
    assert "ownership conflict" in result["error"].lower()
    assert calls == ["ownership"]
    assert private_migration.Database


@pytest.mark.skipif(os.name != "nt", reason="protected publication requires Windows")
def test_migration_interruption_preserves_failed_db_backup_and_recovers_new_directory(tmp_path, monkeypatch):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)

    def interrupted_migration(self):
        raise RuntimeError("injected migration interruption")

    monkeypatch.setattr(
        Database,
        "_migrate_v9_through_v13_locked",
        interrupted_migration,
    )
    result = private_migration.migrate_private_database(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        original_database_path=original,
    )
    assert result["status"] == "failed"
    recovery = result["recovery"]
    assert recovery["failed_working_database"]
    assert recovery["verified_v8_backup"]
    assert recovery["raw_staged_input"]
    assert recovery["recovery_database"] is not None
    assert Path(recovery["recovery_database"]).is_file()

    with closing(sqlite3.connect(Path(recovery["recovery_database"]))) as connection:
        assert int(connection.execute("PRAGMA user_version").fetchone()[0]) == 8
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.skipif(os.name != "nt", reason="protected publication requires Windows")
def test_backup_evidence_exists_before_migration_ddl(tmp_path, monkeypatch):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    original = tmp_path / "original.db"
    original.write_bytes(b"must-never-be-used")
    _make_v8_fixture(private)
    _, manifest = _create_manifest(staging, private, original)
    order = []

    original_backup = private_migration.create_verified_v8_backup
    original_migration = Database._migrate_v9_through_v13_locked
    original_evidence_check = private_migration.verify_durable_backup_evidence

    def observed_backup(database, destination):
        evidence = original_backup(database, destination)
        order.append(("backup", evidence["schema_version"]))
        return evidence

    def observed_evidence_check(destination, evidence):
        original_evidence_check(destination, evidence)
        published = Path(destination).with_name(
            Path(destination).name + ".migration-evidence.json"
        )
        assert json.loads(published.read_text(encoding="utf-8")) == evidence
        order.append(("durable", evidence["schema_version"]))

    def observed_migration(database):
        order.append(("ddl", database.schema_version()))
        return original_migration(database)

    monkeypatch.setattr(private_migration, "create_verified_v8_backup", observed_backup)
    monkeypatch.setattr(
        private_migration,
        "verify_durable_backup_evidence",
        observed_evidence_check,
    )
    monkeypatch.setattr(Database, "_migrate_v9_through_v13_locked", observed_migration)
    result = private_migration.migrate_private_database(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        original_database_path=original,
    )
    assert result["status"] == "complete", result
    assert order == [("backup", 8), ("durable", 8), ("ddl", 8)]


def test_identity_sha_mismatch_is_rejected_before_sqlite(tmp_path, monkeypatch):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    private.write_bytes(b"x")
    original = tmp_path / "original.db"
    original.write_bytes(b"original")
    payload, manifest = _create_manifest(staging, private, original)
    payload["sha256"] = "0" * 64
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    def forbidden_database(*args, **kwargs):
        raise AssertionError("SQLite must not be opened")

    monkeypatch.setattr(private_migration, "Database", forbidden_database)
    with pytest.raises(
        private_migration.PrivateMigrationError,
        match="SHA-256",
    ):
        private_migration.migrate_private_database(manifest)


@pytest.mark.skipif(os.name != "nt", reason="Windows hard-link semantics")
def test_hard_link_private_input_is_rejected(tmp_path):
    staging = tmp_path / "private-run"
    staging.mkdir()
    private = staging / "atomic-lab.db"
    private.write_bytes(b"fixture")
    original = staging / "original-hard-link.db"
    payload, manifest = _create_manifest(
        staging,
        private,
        staging / "original.db",
    )
    os.link(private, original)
    payload["original_database_path"] = str(original)
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(private_migration.PrivateMigrationError, match="Hard-linked"):
        private_migration.validate_run_manifest(manifest)
