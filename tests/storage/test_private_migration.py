from __future__ import annotations

import json
import hashlib
import multiprocessing
import os
import sqlite3
import subprocess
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
from atomic_lab.storage import private_migration_staging
from atomic_lab.storage import private_migration_staging


class _TestStagingPin:
    def __init__(self, scope: Path):
        self.scope = scope.resolve()
        self.root: Path | None = None
        self.children: dict[Path, tuple[int, int]] = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return None

    def require_root(self, supplied: str | Path) -> Path:
        root = Path(supplied).resolve(strict=True)
        try:
            root.relative_to(self.scope)
        except ValueError as exc:
            raise private_migration_staging.StagingProvisionError(
                "test root is outside tmp_path"
            ) from exc
        if self.root is not None and self.root != root:
            raise private_migration_staging.StagingProvisionError(
                "manifest root differs from test-approved root"
            )
        self.root = root
        return root

    def contained_path(self, candidate: str | Path, *, label: str) -> Path:
        path = Path(candidate)
        if path.exists() and path.is_symlink():
            raise private_migration_staging.StagingProvisionError(
                f"Reparse-point symlink rejected: {path}"
            )
        resolved = path.resolve(strict=False)
        base = self.root or self.scope
        try:
            resolved.relative_to(base)
        except ValueError as exc:
            raise private_migration_staging.StagingProvisionError(
                f"{label} escapes test root"
            ) from exc
        return path

    def ensure_directory(self, path: str | Path) -> Path:
        candidate = self.contained_path(path, label="test directory")
        base = self.root or self.scope
        relative = candidate.relative_to(base)
        current = base
        for component in relative.parts:
            current = current / component
            current.mkdir(exist_ok=True)
            info = current.stat()
            identity = (int(info.st_dev), int(info.st_ino))
            previous = self.children.get(current)
            if previous is not None and previous != identity:
                raise private_migration_staging.StagingProvisionError(
                    f"test directory identity changed: {current}"
                )
            self.children[current] = identity
        return candidate

    def verify_directory(self, path: str | Path) -> Path:
        candidate = self.contained_path(path, label="test directory")
        if candidate != self.root:
            expected = self.children.get(candidate)
            if expected is None:
                raise private_migration_staging.StagingProvisionError(
                    f"test directory is not pinned: {candidate}"
                )
            info = candidate.stat()
            if expected != (int(info.st_dev), int(info.st_ino)):
                raise private_migration_staging.StagingProvisionError(
                    f"test directory identity changed: {candidate}"
                )
        return candidate


@pytest.fixture(autouse=True)
def _use_temporary_staging_root(monkeypatch, tmp_path):
    monkeypatch.setattr(
        private_migration,
        "StagingRootPin",
        lambda: _TestStagingPin(tmp_path),
    )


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
    assert original.read_bytes() == b"must-never-be-used"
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
    manifest = staging / (
        f"migration-manifest-{manifest_payload['run_id']}.json"
    )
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


@pytest.mark.parametrize(
    "run_id",
    [
        "",
        "../outside",
        r"..\outside",
        r"C:\outside",
        r"C:\../outside",
        "/outside",
        r"\\?\C:\outside",
        r"..\../outside",
        "prefix-3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        "3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6-suffix",
        "not-a-uuid",
    ],
)
def test_invalid_run_id_is_rejected_before_public_entrypoint_io(tmp_path, run_id):
    private = tmp_path / "private.db"
    original = tmp_path / "original.db"
    private.write_bytes(b"fixture")
    with pytest.raises(private_migration.PrivateMigrationError, match="UUID"):
        private_migration.create_run_manifest(
            run_id=run_id,
            original_database_path=original,
            private_database_path=private,
            staging_root=tmp_path,
        )
    impossible_manifest = tmp_path / f"migration-manifest-{run_id}.json"
    with pytest.raises(private_migration.PrivateMigrationError, match="UUID"):
        private_migration.validate_run_manifest(impossible_manifest)
    with pytest.raises(private_migration.PrivateMigrationError, match="UUID"):
        private_migration.migrate_private_database(
            impossible_manifest,
            run_id=run_id,
        )
    assert not list(tmp_path.glob("migration-manifest-*.json"))
    assert not list(tmp_path.glob("*.partial-*"))


def test_legacy_uuid_spelling_is_preserved_in_manifest_but_canonical_in_paths(tmp_path):
    legacy_id = "3F31F8E5-0A3D-4C42-9FC1-1D5ED7FBF8A6"
    private = tmp_path / "private.db"
    private.write_bytes(b"fixture")
    payload = private_migration.create_run_manifest(
        run_id=legacy_id,
        original_database_path=tmp_path / "original.db",
        private_database_path=private,
        staging_root=tmp_path,
    )
    manifest = tmp_path / (
        "migration-manifest-3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6.json"
    )
    assert payload["run_id"] == legacy_id
    assert manifest.is_file()
    validated = private_migration.validate_run_manifest(
        manifest,
        run_id="3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
    )
    assert validated["run_id"] == legacy_id


def test_private_migration_cli_rejects_bad_run_id_before_manifest_io(tmp_path, capsys):
    result = private_migration.main(
        [
            "--manifest",
            str(tmp_path / "manifest-does-not-exist.json"),
            "--run-id",
            "../outside",
        ]
    )
    assert result == 1
    assert "UUID" in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


def test_manifest_file_must_be_inside_approved_root(tmp_path, monkeypatch):
    staging = tmp_path / "manifest-root"
    staging.mkdir()
    private = staging / "private.db"
    private.write_bytes(b"fixture")
    _, manifest = _create_manifest(staging, private, tmp_path / "original.db")
    approved = tmp_path / "approved-root"
    approved.mkdir()
    fixed_pin = _TestStagingPin(tmp_path)
    fixed_pin.root = approved.resolve()
    monkeypatch.setattr(private_migration, "StagingRootPin", lambda: fixed_pin)
    with pytest.raises(private_migration.PrivateMigrationError, match="escapes"):
        private_migration.validate_run_manifest(manifest)


def test_manifest_root_redirect_is_rejected(tmp_path, monkeypatch):
    staging = tmp_path / "manifest-root"
    staging.mkdir()
    private = staging / "private.db"
    private.write_bytes(b"fixture")
    payload, manifest = _create_manifest(staging, private, tmp_path / "original.db")
    redirected = tmp_path / "redirected-root"
    redirected.mkdir()
    payload["staging_root"] = str(redirected)
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    fixed_pin = _TestStagingPin(tmp_path)
    fixed_pin.root = staging.resolve()
    monkeypatch.setattr(private_migration, "StagingRootPin", lambda: fixed_pin)
    with pytest.raises(private_migration.PrivateMigrationError, match="differs"):
        private_migration.validate_run_manifest(manifest)


def test_migration_detects_child_directory_swap_after_manifest_validation(
    tmp_path,
    monkeypatch,
):
    child = tmp_path / "private"
    child.mkdir()
    private = child / "atomic-lab.db"
    private.write_bytes(b"synthetic sqlite input")
    _, manifest = _create_manifest(tmp_path, private, tmp_path / "original.db")
    original_validate = private_migration.validate_run_manifest

    def validate_then_swap(*args, **kwargs):
        result = original_validate(*args, **kwargs)
        displaced = tmp_path / "displaced-private"
        os.rename(child, displaced)
        child.mkdir()
        return result

    monkeypatch.setattr(
        private_migration,
        "validate_run_manifest",
        validate_then_swap,
    )
    with pytest.raises(
        private_migration.PrivateMigrationError,
        match="identity changed",
    ):
        private_migration.migrate_private_database(manifest)
    assert (tmp_path / "displaced-private" / private.name).read_bytes() == (
        b"synthetic sqlite input"
    )
    assert not (child / private.name).exists()
    assert not (tmp_path / "verified-v8-backup").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows handle and hard-link semantics")
@pytest.mark.parametrize(
    "name",
    [
        "raw-staged-input-3f31f8e5-0a3d-4c42-9fc1-1d5ed7fbf8a6",
        "failed/atomic-lab.db-wal",
        "recovery/atomic-lab.db",
    ],
)
def test_preserving_copy_never_overwrites_existing_hard_link(tmp_path, name):
    source = tmp_path / "source.db"
    source.write_bytes(b"new source")
    destination = tmp_path / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    sentinel = tmp_path / "sentinel.db"
    sentinel.write_bytes(b"external sentinel")
    try:
        os.link(sentinel, destination)
    except OSError as exc:
        pytest.skip(f"filesystem does not support hard links: {exc}")

    with pytest.raises((OSError, private_migration.PrivateMigrationError)):
        private_migration._copy_and_verify_file(
            source,
            destination,
            _TestStagingPin(tmp_path),
        )
    assert destination.read_bytes() == b"external sentinel"
    assert sentinel.read_bytes() == b"external sentinel"


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive destination semantics")
def test_preserving_copy_never_overwrites_existing_destination(tmp_path):
    source = tmp_path / "source.db"
    destination = tmp_path / "existing.db"
    source.write_bytes(b"synthetic new database")
    destination.write_bytes(b"preexisting artifact")

    with pytest.raises(OSError):
        private_migration._copy_and_verify_file(
            source,
            destination,
            _TestStagingPin(tmp_path),
        )
    assert source.read_bytes() == b"synthetic new database"
    assert destination.read_bytes() == b"preexisting artifact"


@pytest.mark.skipif(os.name != "nt", reason="Windows handle-owned copy semantics")
@pytest.mark.parametrize("cleanup_succeeds", [True, False])
def test_partial_preserving_copy_cleanup_keeps_original_error(
    tmp_path,
    monkeypatch,
    cleanup_succeeds,
):
    source = tmp_path / "source.db"
    source.write_bytes(b"synthetic database bytes")
    destination = tmp_path / "recovery" / "copy.db"

    class KernelProxy:
        def __init__(self, kernel):
            self.kernel = kernel

        def __getattr__(self, name):
            return getattr(self.kernel, name)

        def SetFileInformationByHandle(self, *args):
            if cleanup_succeeds:
                return self.kernel.SetFileInformationByHandle(*args)
            return 0

    proxy = KernelProxy(private_migration._windows_api())
    monkeypatch.setattr(private_migration, "_windows_api", lambda: proxy)

    def fail_write(*_args, **_kwargs):
        raise OSError("injected partial copy failure")

    monkeypatch.setattr(private_migration, "_write_preserved_chunk", fail_write)
    with pytest.raises(OSError, match="injected partial copy failure") as failure:
        private_migration._copy_and_verify_file(
            source,
            destination,
            _TestStagingPin(tmp_path),
        )
    assert source.read_bytes() == b"synthetic database bytes"
    if cleanup_succeeds:
        assert not destination.exists()
    else:
        assert destination.exists()
        assert any(
            "cleanup diagnostic" in note.lower()
            for note in getattr(failure.value, "__notes__", [])
        )


@pytest.mark.skipif(os.name != "nt", reason="Windows security descriptor validation")
def test_child_dacl_rejects_untrusted_principal(tmp_path, monkeypatch):
    path = tmp_path / "child"
    sid = "S-1-5-21-1-2-3-1001"
    good = (
        f"O:{sid}G:{sid}D:AI"
        "(D;OICI;WDWO;;;OW)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        f"(A;OICI;0x{private_migration_staging._CHILD_USER_RIGHTS:08X};;;{sid})"
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: good,
    )
    private_migration_staging._verify_child_sddl(path, sid)

    bad = good.replace("(A;OICI;FA;;;BA)", "(A;OICI;FA;;;WD)")
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: bad,
    )
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
        match="Untrusted principal",
    ):
        private_migration_staging._verify_child_sddl(path, sid)


def test_staging_acl_contract_limits_root_user_rights():
    sid = "S-1-5-21-1-2-3-1001"
    root_sddl = private_migration_staging._root_sddl(sid)
    root_user_mask = private_migration_staging._ROOT_USER_RIGHTS
    child_user_mask = private_migration_staging._CHILD_USER_RIGHTS
    forbidden = 0x10000 | 0x40000 | 0x80000

    assert root_sddl.startswith("O:SYG:SYD:P")
    assert "(D;OICIIO;WDWO;;;OW)" in root_sddl
    assert "(A;OICI;FA;;;SY)" in root_sddl
    assert "(A;OICI;FA;;;BA)" in root_sddl
    assert f"(A;;0x{root_user_mask:08X};;;{sid})" in root_sddl
    assert f"(A;OICIIO;0x{child_user_mask:08X};;;{sid})" in root_sddl
    assert root_user_mask & forbidden == 0
    assert child_user_mask & (0x40000 | 0x80000) == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows trust-anchor ACL inspection")
def test_program_files_trust_anchor_has_no_untrusted_mutation_rights(monkeypatch):
    sddl = (
        "O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "G:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    private_migration_staging._verify_trusted_parent_acl(Path(r"C:\Program Files"))


@pytest.mark.skipif(os.name != "nt", reason="Windows staging root handle integration")
@pytest.mark.parametrize("redirect_registration", [False, True])
def test_staging_root_resolver_pins_only_registered_temp_root(
    tmp_path,
    monkeypatch,
    redirect_registration,
):
    sid = "S-1-5-21-11-22-33-1001"
    root_parent = tmp_path / "secure-parent"
    registrations = root_parent / "registrations"
    root = root_parent / sid
    root_parent.mkdir()
    registrations.mkdir()
    root.mkdir()
    registration = registrations / f"{sid}.json"
    record_root = tmp_path / "redirected" if redirect_registration else root
    registration.write_text(
        json.dumps(
            {
                "format": private_migration_staging.FORMAT,
                "user_sid": sid,
                "staging_root": str(record_root),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(private_migration_staging, "ROOT_PARENT", root_parent)
    monkeypatch.setattr(
        private_migration_staging,
        "REGISTRATION_DIRECTORY",
        registrations,
    )
    monkeypatch.setattr(private_migration_staging, "_current_sid", lambda: sid)
    monkeypatch.setattr(private_migration_staging, "_is_elevated_admin", lambda: False)
    monkeypatch.setattr(
        private_migration_staging,
        "_verify_trusted_parent_acl",
        lambda _path: None,
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_verify_trusted_path_acls",
        lambda _paths, **_kwargs: None,
    )
    original_descriptor = private_migration_staging._descriptor_to_sddl

    def descriptor(path):
        candidate = Path(path)
        if candidate == root_parent or candidate == registrations:
            return private_migration_staging._base_sddl()
        if candidate == root:
            return private_migration_staging._root_sddl(sid)
        if candidate == registration:
            return private_migration_staging._registration_sddl(sid)
        if candidate == root / "run":
            return (
                f"O:{sid}G:{sid}D:AI"
                "(D;OICI;WDWO;;;OW)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
                f"(A;OICI;0x{private_migration_staging._CHILD_USER_RIGHTS:08X};;;{sid})"
            )
        return original_descriptor(candidate)

    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        descriptor,
    )
    if redirect_registration:
        with pytest.raises(
            private_migration_staging.StagingProvisionError,
            match="does not match",
        ):
            with private_migration_staging.StagingRootPin():
                pass
        return

    with private_migration_staging.StagingRootPin() as pin:
        assert pin.sid == sid
        assert pin.root == root
        run_directory = pin.ensure_directory(root / "run")
        assert pin.verify_directory(run_directory) == run_directory


@pytest.mark.skipif(os.name != "nt", reason="Windows directory handle semantics")
@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_staging_directory_pin_rejects_reparse_points(tmp_path, kind):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / kind
    if kind == "symlink":
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"directory symlink unavailable: {exc}")
    else:
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            pytest.skip(f"junction creation unavailable: {result.stderr.strip()}")
    with pytest.raises(private_migration_staging.StagingProvisionError, match="Reparse"):
        private_migration_staging._pin_directory(link)


@pytest.mark.skipif(os.name != "nt", reason="Windows directory handle semantics")
def test_directory_identity_pin_detects_child_swap(tmp_path):
    child = tmp_path / "child"
    child.mkdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    displaced = tmp_path / "displaced"
    handle, _identity = private_migration_staging._pin_directory(child)
    pin = private_migration_staging.StagingRootPin()
    pin.root = tmp_path
    pin._child_handles[child] = (handle, _identity)
    try:
        os.rename(child, displaced)
        os.rename(replacement, child)
        with pytest.raises(
            private_migration_staging.StagingProvisionError,
            match="identity changed",
        ):
            pin.verify_directory(child)
    finally:
        kernel, _advapi = private_migration_staging._apis()
        assert kernel.CloseHandle(handle)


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


def test_exact_recorded_C_drive_descriptor_is_accepted(monkeypatch, tmp_path):
    c_drive_sddl = (
        "O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "G:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "D:PAI"
        "(A;;LC;;;AU)"
        "(A;OICIIO;SDGXGWGR;;;AU)"
        "(A;OICI;FA;;;SY)"
        "(A;OICI;FA;;;BA)"
        "(A;OICI;0x1200A9;;;BU)"
        "(A;;0x1000A1;;;S-1-15-3-65536-1888954469-739942743-1668119174-2468466756-4239452838-1296943325-355587736-700089176)"
    )
    program_files_sddl = (
        "O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "G:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "D:PAI"
        "(A;OICIIO;GA;;;CO)"
        "(A;OICIIO;GA;;;SY)"
        "(A;;0x1301BF;;;SY)"
        "(A;OICIIO;GA;;;BA)"
        "(A;;0x1301BF;;;BA)"
        "(A;OICIIO;GXGR;;;BU)"
        "(A;;0x1200A9;;;BU)"
        "(A;CIIO;GA;;;S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464)"
        "(A;;FA;;;S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464)"
        "(A;;0x1200A9;;;AC)"
        "(A;OICIIO;GXGR;;;AC)"
        "(A;;0x1200A9;;;S-1-15-2-2)"
        "(A;OICIIO;GXGR;;;S-1-15-2-2)"
    )
    staging_parent_sddl = (
        "O:SYG:SYD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    )
    descriptors = {
        Path("C:\\"): c_drive_sddl,
        Path(r"C:\Program Files"): program_files_sddl,
        private_migration_staging.ROOT_PARENT: staging_parent_sddl,
    }
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda path: descriptors[Path(path)],
    )
    private_migration_staging._verify_trusted_path_acls(
        [
            Path("C:\\"),
            Path(r"C:\Program Files"),
            private_migration_staging.ROOT_PARENT,
        ]
    )


def test_exact_recorded_program_files_descriptor_is_accepted(monkeypatch, tmp_path):
    sddl = (
        "O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "G:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "D:PAI"
        "(A;OICIIO;GA;;;CO)"
        "(A;OICIIO;GA;;;SY)"
        "(A;;0x1301BF;;;SY)"
        "(A;OICIIO;GA;;;BA)"
        "(A;;0x1301BF;;;BA)"
        "(A;OICIIO;GXGR;;;BU)"
        "(A;;0x1200A9;;;BU)"
        "(A;CIIO;GA;;;S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464)"
        "(A;;FA;;;S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464)"
        "(A;;0x1200A9;;;AC)"
        "(A;OICIIO;GXGR;;;AC)"
        "(A;;0x1200A9;;;S-1-15-2-2)"
        "(A;OICIIO;GXGR;;;S-1-15-2-2)"
    )
    child_sddl = "O:SYG:SYD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    descriptors = {
        Path(r"C:\Program Files"): sddl,
        private_migration_staging.ROOT_PARENT: child_sddl,
    }
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda path: descriptors[Path(path)],
    )
    private_migration_staging._verify_trusted_path_acls(
        [Path(r"C:\Program Files"), private_migration_staging.ROOT_PARENT]
    )


@pytest.mark.parametrize(
    "sddl",
    [
        "O:SYG:SYD:P(A;;FA;;;AU)",
        "O:SYG:SYD:P(A;CI;WD;;;BU)",
        "O:SYG:SYD:P(A;CI;FA;;;CO)",
        "O:SYG:SYD:P(A;OICI;FA;;;AC)",
        "O:SYG:SYD:P(A;OICI;FA;;;S-1-5-21-9-8-7-1001)",
    ],
)
def test_untrusted_and_unknown_trustee_dangerous_aces_rejected(
    sddl,
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    with pytest.raises(private_migration_staging.StagingProvisionError):
        private_migration_staging._verify_trusted_parent_acl(tmp_path)


@pytest.mark.parametrize(
        "aces",
        [
            "(D;;GA;;;S-1-5-21-1-2-3-1001)(A;;FA;;;S-1-5-21-1-2-3-1001)",
            "(D;;FA;;;S-1-5-21-1-2-3-1001)(A;;GA;;;S-1-5-21-1-2-3-1001)",
            "(D;;GA;;;S-1-5-21-1-2-3-1001)(A;;FA;;;S-1-5-32-545)",
        ],
)
def test_generic_and_file_all_denies_do_not_neutralize_allows(
        aces,
        tmp_path,
        monkeypatch,
):
        sddl = f"O:SYG:SYD:P{aces}"
        monkeypatch.setattr(
            private_migration_staging,
            "_descriptor_to_sddl",
            lambda _path: sddl,
        )
        with pytest.raises(private_migration_staging.StagingProvisionError):
            private_migration_staging._verify_trusted_parent_acl(tmp_path)


@pytest.mark.parametrize(
        "rights",
        ["GA", "FA", "0x001F01FF", "GAFR"],
)
def test_dangerous_right_forms_rejected_for_untrusted_sid(
        rights,
        tmp_path,
        monkeypatch,
):
        sddl = f"O:SYG:SYD:P(A;;{rights};;;S-1-5-21-1-2-3-1001)"
        monkeypatch.setattr(
            private_migration_staging,
            "_descriptor_to_sddl",
            lambda _path: sddl,
        )
        with pytest.raises(private_migration_staging.StagingProvisionError):
            private_migration_staging._verify_trusted_parent_acl(tmp_path)


def test_file_generic_all_is_accepted_for_trusted_principal(tmp_path, monkeypatch):
        sddl = "O:SYG:SYD:P(A;;FA;;;SY)"
        monkeypatch.setattr(
            private_migration_staging,
            "_descriptor_to_sddl",
            lambda _path: sddl,
        )
        parsed = private_migration_staging._parse_structural_dacl(sddl, tmp_path)
        assert parsed["aces"][0]["mask"] == 0x001F01FF
        assert parsed["aces"][0]["rights"] == "FA"
        assert parsed["aces"][0]["effective_mask"] == 0x001F01FF
        private_migration_staging._verify_trusted_parent_acl(tmp_path)


def test_generic_rights_and_standard_rights_remain_distinct(tmp_path):
        parsed = private_migration_staging._parse_structural_dacl(
            "O:SYG:SYD:P(A;;GASD;;;SY)",
            tmp_path,
        )
        ace = parsed["aces"][0]
        assert ace["rights"] == "GASD"
        assert ace["mask"] == 0x10010000
        assert ace["effective_mask"] == 0x001F01FF


@pytest.mark.parametrize(
        "owner",
        [
            "S-1-5-18-1",
            "S-1-5-18x",
            "S-1-5-18-4294967296",
        ],
)
def test_owner_sid_must_match_exact_canonical_sid(owner, tmp_path, monkeypatch):
        sddl = f"O:{owner}G:SYD:P(A;;FA;;;SY)"
        monkeypatch.setattr(
            private_migration_staging,
            "_descriptor_to_sddl",
            lambda _path: sddl,
        )
        with pytest.raises(private_migration_staging.StagingProvisionError):
            private_migration_staging._verify_trusted_parent_acl(tmp_path)


def test_harmless_inherit_only_ace_is_not_effective_on_directory(
    tmp_path,
    monkeypatch,
):
    sddl = "O:SYG:SYD:P(A;CIIO;GR;;;AU)"
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    private_migration_staging._verify_trusted_parent_acl(tmp_path)


def test_protected_child_dacl_blocks_dangerous_parent_inheritance(
    monkeypatch,
):
    parent = Path(r"C:\Program Files")
    child = Path(r"C:\Program Files\AtomicLabPrivateMigration")
    descriptors = {
        parent: (
            "O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
            "G:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
            "D:P(A;CIIO;FA;;;AU)"
        ),
        child: "O:SYG:SYD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)",
    }
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda path: descriptors[Path(path)],
    )
    private_migration_staging._verify_trusted_path_acls([parent, child])


def test_dangerous_inherited_ace_reaching_staging_is_rejected(monkeypatch):
    parent = Path(r"C:\Program Files")
    child = Path(r"C:\Program Files\AtomicLabPrivateMigration")
    descriptors = {
        parent: "O:SYG:SYD:P(A;CIIO;WD;;;AU)",
        child: "O:SYG:SYD:PAI(A;CIID;WD;;;AU)",
    }
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda path: descriptors[Path(path)],
    )
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
        match="Untrusted principal",
    ):
        private_migration_staging._verify_trusted_path_acls([parent, child])


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (frozenset({"CI", "IO"}), frozenset({"CI", "ID"})),
        (frozenset({"CI", "IO", "NP", "OI"}), frozenset({"ID"})),
        (frozenset({"OI", "IO"}), None),
        (frozenset({"CI"}), frozenset({"CI", "ID"})),
    ],
)
def test_directory_inheritance_flags(flags, expected):
    assert private_migration_staging._directory_inheritance_flags(flags) == expected


@pytest.mark.parametrize(
    ("aces", "rejected"),
    [
        ("(D;;WD;;;S-1-5-21-1-2-3-1001)(A;;WD;;;S-1-5-21-1-2-3-1001)", False),
        ("(A;;WD;;;S-1-5-21-1-2-3-1001)(D;;WD;;;S-1-5-21-1-2-3-1001)", True),
    ],
)
def test_dacl_allow_deny_ordering_is_respected(aces, rejected, tmp_path, monkeypatch):
    sddl = f"O:SYG:SYD:P{aces}"
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    if rejected:
        with pytest.raises(private_migration_staging.StagingProvisionError):
            private_migration_staging._verify_trusted_parent_acl(tmp_path)
    else:
        private_migration_staging._verify_trusted_parent_acl(tmp_path)


def test_valid_file_all_access_mask_is_syntactic_but_not_authorized(tmp_path, monkeypatch):
    assert private_migration_staging._parse_sddl_rights(
        "0x001F01FF", tmp_path
    ) == 0x001F01FF
    sddl = "O:SYG:SYD:P(A;;0x001F01FF;;;S-1-5-21-1-2-3-1001)"
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    with pytest.raises(private_migration_staging.StagingProvisionError):
        private_migration_staging._verify_trusted_parent_acl(tmp_path)


@pytest.mark.parametrize("flags", ["OICI", "CI", "OI", "ID", "CIIO"])
def test_owner_rights_restriction_must_apply_to_current_child(
    flags,
    monkeypatch,
    tmp_path,
):
    sid = "S-1-5-21-1-2-3-1001"
    sddl = (
        f"O:{sid}G:{sid}D:AI"
        f"(D;{flags};WDWO;;;OW)"
        "(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        f"(A;OICI;0x{private_migration_staging._CHILD_USER_RIGHTS:08X};;;{sid})"
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    if "IO" in flags:
        with pytest.raises(
            private_migration_staging.StagingProvisionError,
            match="inherit-only",
        ):
            private_migration_staging._verify_child_sddl(tmp_path, sid)
    else:
        private_migration_staging._verify_child_sddl(tmp_path, sid)


@pytest.mark.parametrize(
    ("attributes", "link_count", "rejected"),
    [
        (0, 1, False),
        (private_migration_staging.FILE_ATTRIBUTE_REPARSE_POINT, 1, True),
        (0, 2, True),
    ],
)
def test_registration_handle_identity_rejects_reparse_or_hardlink(
    attributes,
    link_count,
    rejected,
    monkeypatch,
):
    import ctypes

    class FakeKernel:
        def GetFileInformationByHandle(self, _handle, output):
            info = ctypes.cast(
                output,
                ctypes.POINTER(private_migration_staging.BY_HANDLE_FILE_INFORMATION),
            ).contents
            info.dwFileAttributes = attributes
            info.dwVolumeSerialNumber = 7
            info.nFileIndexHigh = 1
            info.nFileIndexLow = 9
            info.nFileSizeHigh = 0
            info.nFileSizeLow = 4
            info.nNumberOfLinks = link_count
            return True

    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: (FakeKernel(), SimpleNamespace()),
    )
    if rejected:
        with pytest.raises(private_migration_staging.StagingProvisionError):
            private_migration_staging._identity_from_handle(1, "test registration")
    else:
        assert private_migration_staging._identity_from_handle(
            1,
            "test registration",
        ) == (7, (1 << 32) | 9, 4)


@pytest.mark.parametrize(
    "sddl",
    [
        "O:SYG:SYD:P(A;CIIO;0x40000;;;S-1-5-21-1-2-3-1001)",
        "O:SYG:SYD:P(A;OICIIO;0x40000;;;S-1-5-21-1-2-3-1001)",
        "O:SYG:SYD:P(A;OIIO;0x80000;;;S-1-5-21-1-2-3-1001)",
        "O:SYG:SYD:P(A;OICI;0x40000000;;;S-1-5-21-1-2-3-1001)",
        "O:SYG:SYD:P(A;CI;0x40000;;;S-1-5-21-1-2-3-1001)",
    ],
)
def test_genuinely_dangerous_inherited_and_current_permissions_rejected(
    sddl,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
        match="Unsupported numeric|Inherited dangerous|Untrusted|Inherit-only",
    ):
        private_migration_staging._verify_trusted_parent_acl(tmp_path)


@pytest.mark.parametrize(
    "sddl",
    [
        "O:SYG:SYD:P(A;OICI;0xDEADBEEF;;;S-1-5-21-1-2-3-1001)",
        "O:SYG:SYD:P(A;OICI;FA;object;;;SY)",
        "O:SYG:SYD:P(X;OICI;FA;;;SY)",
        "O:SYG:SYD:P(A;OICI;FA",
        "O:SYG:SYD:",
        "O:SYG:SYD:NO_ACCESS_CONTROL",
    ],
)
def test_unsupported_numeric_rights_and_unsupported_aces_rejected(sddl, tmp_path):
    with pytest.raises(private_migration_staging.StagingProvisionError):
        private_migration_staging._parse_structural_dacl(sddl, tmp_path)


def test_se_restore_complete_attributes_are_restored(monkeypatch):
    attrs = (
        private_migration_staging.SE_PRIVILEGE_ENABLED
        | private_migration_staging.SE_PRIVILEGE_ENABLED_BY_DEFAULT
        | private_migration_staging.SE_PRIVILEGE_USED_FOR_ACCESS
    )
    state = {
        "token": object(),
        "luid": private_migration_staging._LUID(),
        "attributes": attrs,
        "enabled": True,
    }
    restored_attributes = []
    closed = []

    class FakeAdvapi:
        def AdjustTokenPrivileges(self, *args, **kwargs):
            pointer = ctypes.cast(
                args[2],
                ctypes.POINTER(private_migration_staging._TOKEN_PRIVILEGES),
            )
            restored_attributes.append(
                pointer.contents.Privileges[0].Attributes
            )
            return True

    import ctypes

    class FakeKernel:
        def CloseHandle(self, _handle):
            closed.append(True)
            return True

    kernel = FakeKernel()
    advapi = FakeAdvapi()
    state["kernel32"] = kernel
    state["advapi32"] = advapi
    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: pytest.fail("_apis must not be reinitialized during restore"),
    )
    private_migration_staging._restore_restore_privilege(state)
    assert restored_attributes == [attrs]
    assert closed == [True]


def test_se_restore_capture_retains_both_api_bindings(monkeypatch):
    class FakeKernel:
        def GetCurrentProcess(self):
            return 7

        def CloseHandle(self, _handle):
            return True

    class FakeAdvapi:
        def OpenProcessToken(self, _process, _access, token_pointer):
            ctypes.cast(
                token_pointer,
                ctypes.POINTER(private_migration_staging.wintypes.HANDLE),
            ).contents.value = 11
            return True

        def LookupPrivilegeValueW(self, _system, _name, luid_pointer):
            luid = ctypes.cast(
                luid_pointer,
                ctypes.POINTER(private_migration_staging._LUID),
            ).contents
            luid.LowPart = 23
            luid.HighPart = 0
            return True

        def GetTokenInformation(
            self,
            _token,
            _information_class,
            buffer,
            _buffer_length,
            needed_pointer,
        ):
            needed = ctypes.cast(
                needed_pointer,
                ctypes.POINTER(private_migration_staging.wintypes.DWORD),
            ).contents
            needed.value = (
                ctypes.sizeof(private_migration_staging.wintypes.DWORD)
                + ctypes.sizeof(private_migration_staging._LUID_AND_ATTRIBUTES)
            )
            if buffer is None:
                return False
            privileges = private_migration_staging._TOKEN_PRIVILEGES.from_buffer(
                buffer
            )
            privileges.PrivilegeCount = 1
            privileges.Privileges[0].Luid.LowPart = 23
            privileges.Privileges[0].Luid.HighPart = 0
            privileges.Privileges[0].Attributes = (
                private_migration_staging.SE_PRIVILEGE_DISABLED
            )
            return True

    import ctypes

    kernel = FakeKernel()
    advapi = FakeAdvapi()
    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: (kernel, advapi),
    )
    state = private_migration_staging._capture_restore_privilege_state()
    assert state["kernel32"] is kernel
    assert state["advapi32"] is advapi
    assert state["attributes"] == private_migration_staging.SE_PRIVILEGE_DISABLED


def test_se_restore_error_not_all_assigned_is_explicit(monkeypatch):
    kernel = SimpleNamespace(CloseHandle=lambda _handle: True)
    advapi = SimpleNamespace(
        AdjustTokenPrivileges=lambda *_args, **_kwargs: True,
    )
    state = {
        "token": object(),
        "kernel32": kernel,
        "advapi32": advapi,
        "luid": private_migration_staging._LUID(),
        "attributes": private_migration_staging.SE_PRIVILEGE_DISABLED,
        "enabled": False,
    }
    monkeypatch.setattr(
        private_migration_staging,
        "_capture_restore_privilege_state",
        lambda: state,
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: pytest.fail("_apis must not be reinitialized"),
    )
    monkeypatch.setattr(private_migration_staging.ctypes, "get_last_error", lambda: 1300)
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
        match="ERROR_NOT_ALL_ASSIGNED",
    ):
        with private_migration_staging._se_restore_privilege():
            pass


def test_se_restore_previous_state_error_is_explicit(monkeypatch):
    closed = []
    kernel = SimpleNamespace(
        CloseHandle=lambda _handle: closed.append(True) or True
    )
    advapi = SimpleNamespace(
        AdjustTokenPrivileges=lambda *_args, **_kwargs: True,
    )
    state = {
        "token": object(),
        "kernel32": kernel,
        "advapi32": advapi,
        "luid": private_migration_staging._LUID(),
        "attributes": private_migration_staging.SE_PRIVILEGE_DISABLED,
        "enabled": False,
    }
    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: pytest.fail("_apis must not be reinitialized"),
    )
    monkeypatch.setattr(private_migration_staging.ctypes, "get_last_error", lambda: 1300)
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
        match="Restore SeRestorePrivilege",
    ):
        private_migration_staging._restore_restore_privilege(state)
    assert closed == [True]


@pytest.mark.parametrize(
    "sddl",
    [
        "O:SYG:SYD:NO_ACCESS_CONTROL",
        "O:SYG:SYD:",
        "O:SYG:SY",
        "O:SYG:SYD:P",
        "O:SYG:SYD:PA(A;OICI;NO_RIGHTS;;;SY)",
        "O:SYG:SYD:P(A;OICI",
        "O:SYG:SYD:P(A;OICI;FA;BAD;;;SY)",
    ],
)
def test_structural_dacl_rejects_null_empty_malformed_or_unsupported(sddl, tmp_path):
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
    ):
        private_migration_staging._parse_structural_dacl(sddl, tmp_path)


@pytest.mark.parametrize(
    "rights",
    [
        "0x40000000",
        "0x10000000",
        "0x10000",
        "0x40000",
        "0x80000",
        "GW",
        "GA",
        "SD",
        "WD",
        "WO",
    ],
)
def test_trusted_parent_rejects_generic_or_dangerous_untrusted_rights(
    rights,
    tmp_path,
    monkeypatch,
):
    sddl = (
        f"O:SYG:SYD:P"
        f"(A;OICI;{rights};;;S-1-5-21-1-2-3-1001)"
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
        match="Untrusted|Unsupported|modif",
    ):
        private_migration_staging._verify_trusted_parent_acl(tmp_path)


def test_trusted_parent_accepts_only_expected_trusted_allow_aces(tmp_path, monkeypatch):
    sddl = (
        "O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "G:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
        "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    private_migration_staging._verify_trusted_parent_acl(tmp_path)


def test_inherited_dangerous_right_is_rejected(tmp_path, monkeypatch):
    sddl = (
        "O:SYG:SYD:P"
        "(A;OICIIO;0x40000;;;S-1-5-21-1-2-3-1001)"
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: sddl,
    )
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
        match="Inherited dangerous|Unsupported numeric|Inherit-only",
    ):
        private_migration_staging._verify_trusted_parent_acl(tmp_path)


def test_provisioning_entry_is_fail_closed_without_launcher(monkeypatch):
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
        match="no trusted elevated deployment entry",
    ):
        private_migration_staging.provision_user_staging(
            "S-1-5-21-1-2-3-1001"
        )


def test_main_reports_provisioning_unavailable(monkeypatch, capsys):
    def unavailable(*_args, **_kwargs):
        raise private_migration_staging.StagingProvisionError(
            "Provisioning unavailable: no trusted elevated deployment entry"
        )

    monkeypatch.setattr(
        private_migration_staging,
        "provision_user_staging",
        unavailable,
    )
    result = private_migration_staging.main(["--user-sid", "S-1-5-21-1-2-3-1001"])
    assert result == 1
    assert "Provisioning unavailable" in capsys.readouterr().out


def test_se_restore_context_restores_disabled_privilege(monkeypatch):
    import ctypes

    restored = []
    kernel = SimpleNamespace(CloseHandle=lambda _handle: True)
    state = {
        "token": object(),
        "kernel32": kernel,
        "luid": private_migration_staging._LUID(),
        "enabled": False,
        "attributes": private_migration_staging.SE_PRIVILEGE_DISABLED,
    }
    monkeypatch.setattr(
        private_migration_staging,
        "_capture_restore_privilege_state",
        lambda: state,
    )
    def adjust_privileges(_token, _disable, _new, _length, previous, returned):
        state_buffer = ctypes.cast(
            previous,
            ctypes.POINTER(private_migration_staging._TOKEN_PRIVILEGES),
        ).contents
        state_buffer.PrivilegeCount = 1
        state_buffer.Privileges[0].Luid = state["luid"]
        state_buffer.Privileges[0].Attributes = state["attributes"]
        ctypes.cast(returned, ctypes.POINTER(private_migration_staging.wintypes.DWORD)).contents.value = ctypes.sizeof(
            private_migration_staging._TOKEN_PRIVILEGES
        )
        return True

    advapi = SimpleNamespace(AdjustTokenPrivileges=adjust_privileges)
    state["advapi32"] = advapi
    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: pytest.fail("_apis must not be reinitialized"),
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_restore_restore_privilege",
        lambda value: restored.append(dict(value)),
    )
    with private_migration_staging._se_restore_privilege():
        assert restored == []
    assert restored == [state]


def test_se_restore_context_does_not_adjust_already_enabled_privilege(monkeypatch):
    kernel = SimpleNamespace(CloseHandle=lambda _handle: True)
    advapi = SimpleNamespace(
        AdjustTokenPrivileges=lambda *_args, **_kwargs: pytest.fail(
            "already-enabled privilege must not be adjusted"
        )
    )
    state = {
        "token": object(),
        "kernel32": kernel,
        "advapi32": advapi,
        "luid": private_migration_staging._LUID(),
        "enabled": True,
        "attributes": (
            private_migration_staging.SE_PRIVILEGE_ENABLED
            | private_migration_staging.SE_PRIVILEGE_ENABLED_BY_DEFAULT
        ),
    }
    calls = []
    monkeypatch.setattr(
        private_migration_staging,
        "_capture_restore_privilege_state",
        lambda: state,
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: pytest.fail("_apis must not be reinitialized"),
    )
    with private_migration_staging._se_restore_privilege():
        pass
    assert calls == []


def test_se_restore_api_initialization_failure_closes_token_and_preserves_error(
    monkeypatch,
):
    import ctypes

    closed = []
    token = object()
    state = {
        "token": token,
        "kernel32": SimpleNamespace(
            CloseHandle=lambda handle: closed.append(handle) or True
        ),
        "luid": private_migration_staging._LUID(),
        "enabled": False,
        "attributes": private_migration_staging.SE_PRIVILEGE_DISABLED,
    }

    def adjust(_token, _disable, _new, _length, previous, returned):
        if previous is None:
            return True
        prior = ctypes.cast(
            previous,
            ctypes.POINTER(private_migration_staging._TOKEN_PRIVILEGES),
        ).contents
        prior.PrivilegeCount = 1
        prior.Privileges[0].Luid = state["luid"]
        prior.Privileges[0].Attributes = state["attributes"]
        ctypes.cast(
            returned,
            ctypes.POINTER(private_migration_staging.wintypes.DWORD),
        ).contents.value = ctypes.sizeof(
            private_migration_staging._TOKEN_PRIVILEGES
        )
        return True

    state["advapi32"] = SimpleNamespace(AdjustTokenPrivileges=adjust)
    calls = []

    monkeypatch.setattr(
        private_migration_staging,
        "_capture_restore_privilege_state",
        lambda: state,
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: calls.append(True) or pytest.fail("_apis must not be reinitialized"),
    )
    monkeypatch.setattr(private_migration_staging.ctypes, "get_last_error", lambda: 0)
    with pytest.raises(RuntimeError, match="original provisioning failure") as error:
        with private_migration_staging._se_restore_privilege():
            raise RuntimeError("original provisioning failure")
    assert closed == [token]
    assert calls == []
    assert not getattr(error.value, "__notes__", [])


def test_se_restore_context_preserves_original_error_on_restore_failure(monkeypatch):
    import ctypes

    calls = []
    closed = []

    def adjust(_token, _disable, _new, _length, previous, returned):
        calls.append(True)
        if len(calls) > 1:
            return False
        prior = ctypes.cast(
            previous,
            ctypes.POINTER(private_migration_staging._TOKEN_PRIVILEGES),
        ).contents
        prior.PrivilegeCount = 1
        prior.Privileges[0].Luid = state["luid"]
        prior.Privileges[0].Attributes = state["attributes"]
        ctypes.cast(
            returned,
            ctypes.POINTER(private_migration_staging.wintypes.DWORD),
        ).contents.value = ctypes.sizeof(
            private_migration_staging._TOKEN_PRIVILEGES
        )
        return True

    state = {
        "token": object(),
        "kernel32": SimpleNamespace(
            CloseHandle=lambda _handle: closed.append(True) or False
        ),
        "luid": private_migration_staging._LUID(),
        "enabled": False,
        "attributes": private_migration_staging.SE_PRIVILEGE_DISABLED,
    }
    state["advapi32"] = SimpleNamespace(AdjustTokenPrivileges=adjust)
    monkeypatch.setattr(
        private_migration_staging,
        "_capture_restore_privilege_state",
        lambda: state,
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: pytest.fail("_apis must not be reinitialized"),
    )
    monkeypatch.setattr(private_migration_staging.ctypes, "get_last_error", lambda: 0)
    monkeypatch.setattr(private_migration_staging, "_fail", lambda operation: RuntimeError(operation))
    with pytest.raises(RuntimeError, match="original provisioning failure") as failure:
        with private_migration_staging._se_restore_privilege():
            raise RuntimeError("original provisioning failure")
    notes = "\n".join(getattr(failure.value, "__notes__", []))
    assert closed == [True]
    assert len(calls) == 2
    assert "AdjustTokenPrivileges(restore SeRestorePrivilege)" in notes
    assert "CloseHandle(privilege token)" in notes


@pytest.mark.skipif(os.name != "nt", reason="Windows registration handle publication")
def test_registration_publication_rejects_existing_destination(tmp_path, monkeypatch):
    sid = "S-1-5-21-1-2-3-1001"
    root = tmp_path / sid
    root.mkdir()
    registration_directory = tmp_path / "registrations"
    registration_directory.mkdir()
    destination = registration_directory / f"{sid}.json"
    monkeypatch.setattr(
        private_migration_staging,
        "REGISTRATION_DIRECTORY",
        registration_directory,
    )
    destination.write_bytes(b"existing")

    monkeypatch.setattr(
        private_migration_staging,
        "_descriptor_to_sddl",
        lambda _path: private_migration_staging._registration_sddl(sid),
    )
    with pytest.raises(
        private_migration_staging.StagingProvisionError,
        match="existing registration",
    ):
        private_migration_staging._write_registration(destination, sid, root)
    assert destination.read_bytes() == b"existing"


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing semantics")
def test_registration_temporary_blocks_concurrent_windows_open(tmp_path):
    import ctypes

    kernel, _advapi = private_migration_staging._apis()
    path = tmp_path / "exclusive-registration.partial"
    handle = private_migration_staging._open_registration_temp(kernel, path)
    try:
        ctypes.set_last_error(0)
        concurrent = kernel.CreateFileW(
            str(path),
            private_migration_staging.GENERIC_READ
            | private_migration_staging.FILE_READ_ATTRIBUTES,
            private_migration_staging.FILE_SHARE_READ
            | private_migration_staging.FILE_SHARE_WRITE
            | private_migration_staging.FILE_SHARE_DELETE,
            None,
            private_migration_staging.OPEN_EXISTING,
            private_migration_staging.FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        assert concurrent == private_migration_staging.wintypes.HANDLE(-1).value
        assert ctypes.get_last_error() == private_migration_staging.ERROR_SHARING_VIOLATION
    finally:
        assert kernel.CloseHandle(handle)
        path.unlink()


def _install_fake_registration_api(tmp_path, monkeypatch, *, fail_cleanup=False):
    import ctypes

    class FakeKernel:
        def __init__(self):
            self.next_handle = 10
            self.handles = {}
            self.handle_objects = {}
            self.object_ids = {}
            self.object_sizes = {}
            self.positions = {}
            self.closed = []

        def CreateFileW(
            self,
            path,
            _access,
            _share,
            _security,
            disposition,
            _flags,
            _template,
        ):
            path = Path(path)
            if disposition == private_migration_staging.CREATE_NEW:
                try:
                    with path.open("xb"):
                        pass
                except FileExistsError:
                    return private_migration_staging.wintypes.HANDLE(-1).value
                self.object_ids[path] = self.next_handle
                self.object_sizes[self.next_handle] = 0
            elif not path.exists():
                return private_migration_staging.wintypes.HANDLE(-1).value
            handle = self.next_handle
            self.next_handle += 1
            self.handles[handle] = path
            self.handle_objects[handle] = self.object_ids[path]
            self.positions[handle] = 0
            return handle

        def WriteFile(self, handle, buffer, length, written, _overlapped):
            path = self.handles[handle]
            data = ctypes.string_at(buffer, length)
            object_id = self.handle_objects[handle]
            if self.object_ids.get(path) == object_id:
                with path.open("ab") as stream:
                    stream.write(data)
            self.object_sizes[object_id] = self.object_sizes.get(object_id, 0) + len(data)
            ctypes.cast(
                written,
                ctypes.POINTER(private_migration_staging.wintypes.DWORD),
            ).contents.value = len(data)
            return True

        def ReadFile(self, handle, buffer, length, read, _overlapped):
            path = self.handles[handle]
            with path.open("rb") as stream:
                stream.seek(self.positions[handle])
                data = stream.read(length)
            if data:
                ctypes.memmove(buffer, data, len(data))
            self.positions[handle] += len(data)
            ctypes.cast(
                read,
                ctypes.POINTER(private_migration_staging.wintypes.DWORD),
            ).contents.value = len(data)
            return True

        def SetFilePointerEx(self, handle, _offset, new_position, _method):
            self.positions[handle] = 0
            ctypes.cast(
                new_position,
                ctypes.POINTER(ctypes.c_longlong),
            ).contents.value = 0
            return True

        def FlushFileBuffers(self, _handle):
            return True

        def CloseHandle(self, handle):
            self.closed.append(handle)
            return True

        def SetFileInformationByHandle(
            self,
            handle,
            info_class,
            info_buffer,
            _size,
        ):
            if info_class == private_migration_staging.FILE_RENAME_INFO_CLASS:
                info = ctypes.cast(
                    info_buffer,
                    ctypes.POINTER(private_migration_staging._FILE_RENAME_INFO),
                ).contents
                encoded = ctypes.string_at(
                    ctypes.addressof(info_buffer)
                    + private_migration_staging._FILE_RENAME_INFO.FileName.offset,
                    info.FileNameLength,
                )
                destination = Path(encoded.decode("utf-16-le"))
                source = self.handles[handle]
                if destination.exists() or info.ReplaceIfExists:
                    return False
                os.rename(source, destination)
                self.object_ids[destination] = self.object_ids.pop(source)
                for opened, current in list(self.handles.items()):
                    if current == source:
                        self.handles[opened] = destination
                return True
            if fail_cleanup:
                return False
            path = self.handles[handle]
            object_id = self.handle_objects[handle]
            if path.exists() and self.object_ids.get(path) == object_id:
                path.unlink()
                self.object_ids.pop(path, None)
            return True

        def identity(self, handle):
            object_id = self.handle_objects[handle]
            return (1, object_id, self.object_sizes.get(object_id, 0))

        def identity_at(self, path):
            path = Path(path)
            return (1, self.object_ids[path], path.stat().st_size)

    kernel = FakeKernel()
    monkeypatch.setattr(
        private_migration_staging,
        "_apis",
        lambda: (kernel, SimpleNamespace()),
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_identity_from_handle",
        lambda handle, _operation: kernel.identity(handle),
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_identity_at_path",
        lambda path, _operation: kernel.identity_at(path),
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_set_sddl_handle",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_verify_sddl_handle",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        private_migration_staging,
        "_verify_handle_path",
        lambda *_args, **_kwargs: None,
    )
    return kernel


@pytest.mark.parametrize(
    "fail_phase",
    [
        "created",
        "written",
        "flushed",
        "security-applied",
        "security-verified",
        "read-back-verified",
        "before-publication",
        "published",
        "post-publish-verified",
    ],
)
def test_registration_failure_removes_only_owned_object(
    tmp_path,
    monkeypatch,
    fail_phase,
):
    kernel = _install_fake_registration_api(tmp_path, monkeypatch)
    registration_dir = tmp_path / "registrations"
    registration_dir.mkdir()
    sid = "S-1-5-21-1-2-3-1001"
    root = tmp_path / sid
    root.mkdir()
    destination = registration_dir / f"{sid}.json"

    def inject(phase):
        if phase == fail_phase:
            raise RuntimeError(f"injected {phase}")

    monkeypatch.setattr(private_migration_staging, "_registration_phase", inject)
    with pytest.raises(RuntimeError, match=f"injected {fail_phase}"):
        private_migration_staging._write_registration(destination, sid, root)
    assert not destination.exists()
    assert not list(registration_dir.glob("*.partial-*"))
    assert len(kernel.closed) >= 1


def test_registration_cleanup_failure_preserves_original_and_reports_artifact(
    tmp_path,
    monkeypatch,
):
    _install_fake_registration_api(tmp_path, monkeypatch, fail_cleanup=True)
    registration_dir = tmp_path / "registrations"
    registration_dir.mkdir()
    sid = "S-1-5-21-1-2-3-1001"
    root = tmp_path / sid
    root.mkdir()
    destination = registration_dir / f"{sid}.json"

    def inject(phase):
        if phase == "written":
            raise RuntimeError("original injected failure")

    monkeypatch.setattr(private_migration_staging, "_registration_phase", inject)
    with pytest.raises(RuntimeError, match="original injected failure") as error:
        private_migration_staging._write_registration(destination, sid, root)
    notes = "\n".join(getattr(error.value, "__notes__", []))
    assert "artifact may remain" in notes
    assert list(registration_dir.glob(".*.partial-*"))
    assert not destination.exists()


def test_registration_cleanup_never_deletes_external_replacement(
    tmp_path,
    monkeypatch,
):
    kernel = _install_fake_registration_api(tmp_path, monkeypatch)
    registration_dir = tmp_path / "registrations"
    registration_dir.mkdir()
    sid = "S-1-5-21-1-2-3-1001"
    root = tmp_path / sid
    root.mkdir()
    destination = registration_dir / f"{sid}.json"

    def replace_owned_name(phase):
        if phase != "created":
            return
        temp = next(registration_dir.glob(".*.partial-*"))
        temp.unlink()
        temp.write_bytes(b"external replacement")
        kernel.object_ids[temp] = 99999
        kernel.object_sizes[99999] = len(b"external replacement")
        raise RuntimeError("injected replacement race")

    monkeypatch.setattr(
        private_migration_staging,
        "_registration_phase",
        replace_owned_name,
    )
    with pytest.raises(RuntimeError, match="replacement race"):
        private_migration_staging._write_registration(destination, sid, root)
    replacement = next(registration_dir.glob(".*.partial-*"))
    assert replacement.read_bytes() == b"external replacement"
    assert not destination.exists()


def test_registration_publication_success_leaves_exact_record(
    tmp_path,
    monkeypatch,
):
    _install_fake_registration_api(tmp_path, monkeypatch)
    registration_dir = tmp_path / "registrations"
    registration_dir.mkdir()
    sid = "S-1-5-21-1-2-3-1001"
    root = tmp_path / sid
    root.mkdir()
    destination = registration_dir / f"{sid}.json"
    private_migration_staging._write_registration(destination, sid, root)
    assert json.loads(destination.read_text(encoding="utf-8")) == {
        "format": private_migration_staging.FORMAT,
        "user_sid": sid,
        "staging_root": str(root),
    }
    assert not list(registration_dir.glob(".*.partial-*"))
