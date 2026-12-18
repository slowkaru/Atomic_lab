"""Group 3 - ALPHA-08 backup metadata durability and publication.

The sidecar metadata is what makes a published backup *discoverable*:
:func:`list_verified_backups` only lists a ``.db`` whose sidecar parses with
``verified`` true. These tests pin the durability and publication contract of
:func:`write_backup_metadata` / :func:`create_verified_backup`, all on
disposable ``tmp_path`` databases (never the production database):

* the metadata temporary file is written, its userspace buffer flushed and the
  strict :func:`_fsync_file` helper used *before* the atomic rename;
* serialization, write, flush, replacement and final read-back-verification
  failures are each surfaced as a :class:`BackupError` (never swallowed);
* a backup whose required metadata could not be durably published is *not*
  reported as a success, while its valid, already-published data file is kept;
* a successfully published metadata file is discoverable through the normal
  listing mechanism and describes the correct completed backup;
* no untracked temporary metadata file is left behind after any failure.

Failure injection is deterministic (monkeypatched ``builtins.open`` /
``os.replace`` / ``_fsync_file`` / ``json``); nothing relies on timing.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from atomic_lab.storage import backup as backup_store
from atomic_lab.storage.backup import (
    BackupError,
    BackupMetadata,
    backup_metadata_path,
    create_verified_backup,
    list_verified_backups,
    read_backup_metadata,
    write_backup_metadata,
)
from atomic_lab.storage.database import SCHEMA_VERSION


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _source(path):
    """A small, valid, self-contained source database connection."""
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, label TEXT)")
        connection.execute("INSERT INTO items(label) VALUES ('x')")
        connection.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
        connection.commit()
    except BaseException:
        connection.close()
        raise
    return connection


def _integrity(path) -> str:
    connection = sqlite3.connect(str(path))
    try:
        return str(connection.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        connection.close()


class _BrokenJson:
    """A ``json`` stand-in whose ``dumps`` always fails (``loads`` stays real)."""

    loads = staticmethod(json.loads)

    @staticmethod
    def dumps(*args, **kwargs):
        raise TypeError("simulated serialization failure")


def _fail_builtin_open(monkeypatch, predicate, error) -> None:
    import builtins

    real_open = builtins.open

    def patched(file, *args, **kwargs):
        if predicate(Path(file)):
            raise error
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", patched)


def _fail_fsync_for_metadata(monkeypatch) -> None:
    real_fsync = backup_store._fsync_file

    def patched(path, *args, **kwargs):
        if ".meta.json.partial-" in Path(path).name:
            raise BackupError(
                f"failed to flush {path} to disk before publishing: simulated"
            )
        return real_fsync(path, *args, **kwargs)

    monkeypatch.setattr(backup_store, "_fsync_file", patched)


# --------------------------------------------------------------------------- #
# Finding 1 - file flush correctness
# --------------------------------------------------------------------------- #

def test_group3_metadata_is_flushed_before_publication(tmp_path, monkeypatch):
    """The metadata buffer is flushed before the atomic rename publishes it."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"

    events: list[tuple[str, str]] = []
    import builtins

    real_open = builtins.open

    class _FlushSpy:
        def __init__(self, handle):
            self._handle = handle

        def write(self, data):
            return self._handle.write(data)

        def flush(self):
            events.append(("flush", str(self._handle.name)))
            return self._handle.flush()

        def close(self):
            return self._handle.close()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._handle.__exit__(*exc)

    def patched_open(file, *args, **kwargs):
        handle = real_open(file, *args, **kwargs)
        if ".meta.json.partial-" in Path(file).name:
            return _FlushSpy(handle)
        return handle

    monkeypatch.setattr(builtins, "open", patched_open)

    real_replace = os.replace

    def patched_replace(src, dst, *args, **kwargs):
        events.append(("replace", Path(src).name))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", patched_replace)

    create_verified_backup(connection, destination)
    connection.close()

    flush_index = next(
        i
        for i, (kind, name) in enumerate(events)
        if kind == "flush" and ".meta.json.partial-" in name
    )
    replace_index = next(
        i
        for i, (kind, name) in enumerate(events)
        if kind == "replace" and ".meta.json.partial-" in name
    )
    assert flush_index < replace_index


def test_group3_metadata_flush_uses_strict_fsync_helper(tmp_path, monkeypatch):
    """Publishing metadata routes its flush through the strict ``_fsync_file``."""
    seen: list[str] = []
    real_fsync = backup_store._fsync_file

    def spy(path, *args, **kwargs):
        seen.append(str(path))
        return real_fsync(path, *args, **kwargs)

    monkeypatch.setattr(backup_store, "_fsync_file", spy)

    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    create_verified_backup(connection, destination)
    connection.close()

    assert any(".meta.json.partial-" in Path(path).name for path in seen)


def test_group3_metadata_flush_failure_aborts_publication(tmp_path, monkeypatch):
    """A metadata flush failure never publishes metadata and aborts creation."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    _fail_fsync_for_metadata(monkeypatch)

    with pytest.raises(BackupError):
        create_verified_backup(connection, destination)
    connection.close()

    assert not backup_metadata_path(destination).exists()
    assert list(destination.parent.glob("*.partial-*")) == []
    # The verified data file is preserved.
    assert destination.exists()


def test_group3_fsync_file_strict_errors_remain_intact(tmp_path, monkeypatch):
    """The Group 2S strict ``_fsync_file`` behavior (open / fsync) is unchanged."""
    path = tmp_path / "data.db"
    path.write_bytes(b"x")

    real_open = os.open

    def bad_open(p, *args, **kwargs):
        if str(p) == str(path):
            raise OSError(2, "No such file or directory")
        return real_open(p, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "open", bad_open)
        with pytest.raises(BackupError) as info:
            backup_store._fsync_file(path)
        assert "cannot open" in str(info.value)
        assert isinstance(info.value.__cause__, OSError)

    def bad_fsync(fd, *args, **kwargs):
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fsync", bad_fsync)
        with pytest.raises(BackupError) as info:
            backup_store._fsync_file(path)
        assert "failed to flush" in str(info.value)
        assert isinstance(info.value.__cause__, OSError)


# --------------------------------------------------------------------------- #
# Finding 2 - metadata temporary-file durability
# --------------------------------------------------------------------------- #

def test_group3_metadata_write_failure_is_surfaced(tmp_path, monkeypatch):
    """A metadata write failure is surfaced with the metadata path and cause."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    _fail_builtin_open(
        monkeypatch,
        lambda path: ".meta.json.partial-" in path.name,
        OSError(28, "No space left on device"),
    )

    with pytest.raises(BackupError) as info:
        create_verified_backup(connection, destination)
    connection.close()

    assert "cannot write backup metadata" in str(info.value)
    assert str(backup_metadata_path(destination)) in str(info.value)
    assert "errno=28" in str(info.value)
    assert isinstance(info.value.__cause__, OSError)
    assert not backup_metadata_path(destination).exists()


def test_group3_metadata_serialization_failure_is_surfaced(tmp_path, monkeypatch):
    """A metadata serialization failure is surfaced and publishes nothing."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    monkeypatch.setattr(backup_store, "json", _BrokenJson)

    with pytest.raises(BackupError) as info:
        create_verified_backup(connection, destination)
    connection.close()

    assert "cannot serialize backup metadata" in str(info.value)
    assert isinstance(info.value.__cause__, TypeError)
    assert not backup_metadata_path(destination).exists()
    assert list(destination.parent.glob("*.partial-*")) == []


def test_group3_metadata_replace_failure_is_surfaced(tmp_path, monkeypatch):
    """An atomic-rename failure is surfaced and the temporary file is reclaimed."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    real_replace = os.replace

    def patched(src, dst, *args, **kwargs):
        if str(dst).endswith(".meta.json"):
            raise OSError(5, "Access is denied")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", patched)

    with pytest.raises(BackupError) as info:
        create_verified_backup(connection, destination)
    connection.close()

    assert "cannot publish backup metadata" in str(info.value)
    assert isinstance(info.value.__cause__, OSError)
    assert not backup_metadata_path(destination).exists()
    assert list(destination.parent.glob("*.partial-*")) == []
    assert destination.exists()


def test_group3_metadata_readback_mismatch_is_surfaced(tmp_path, monkeypatch):
    """A read-back whose contents do not describe this backup aborts creation."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    mismatch = BackupMetadata(
        path=str(destination),
        operation="backup",
        created_at="1970-01-01T00:00:00+00:00",
        size_bytes=1,  # deliberately wrong
        schema_version=SCHEMA_VERSION,
        integrity_check="ok",
        verified=True,
    )
    monkeypatch.setattr(backup_store, "read_backup_metadata", lambda *a, **k: mismatch)

    with pytest.raises(BackupError) as info:
        create_verified_backup(connection, destination)
    connection.close()

    assert "does not describe the backup" in str(info.value)


# --------------------------------------------------------------------------- #
# Finding 3 - required metadata publication failures are surfaced
# --------------------------------------------------------------------------- #

def test_group3_backup_not_successful_when_metadata_missing(tmp_path, monkeypatch):
    """A required-metadata publication failure is a backup-creation failure."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"

    def patched(*args, **kwargs):
        raise BackupError("simulated metadata publication failure")

    monkeypatch.setattr(backup_store, "write_backup_metadata", patched)

    with pytest.raises(BackupError):
        create_verified_backup(connection, destination)
    connection.close()

    assert list_verified_backups(destination.parent) == []
    assert not backup_metadata_path(destination).exists()


def test_group3_backup_not_successful_when_metadata_unreadable(tmp_path, monkeypatch):
    """Metadata that lands but cannot be read back is surfaced, not swallowed."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    real_replace = os.replace

    def patched(src, dst, *args, **kwargs):
        result = real_replace(src, dst, *args, **kwargs)
        if str(dst).endswith(".meta.json"):
            Path(dst).write_bytes(b"{ this is not valid json")
        return result

    monkeypatch.setattr(os, "replace", patched)

    with pytest.raises(BackupError) as info:
        create_verified_backup(connection, destination)
    connection.close()

    assert "could not be read back and parsed" in str(info.value)
    assert list_verified_backups(destination.parent) == []


def test_group3_published_metadata_is_discoverable(tmp_path):
    """A published metadata file is found by the normal listing mechanism."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    create_verified_backup(connection, destination)
    connection.close()

    assert backup_metadata_path(destination).exists()
    assert list_verified_backups(destination.parent) == [destination]
    reloaded = read_backup_metadata(destination)
    assert reloaded is not None and reloaded.verified is True


def test_group3_metadata_refers_to_the_completed_backup(tmp_path):
    """The published metadata identifies the correct completed backup file."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    create_verified_backup(connection, destination)
    connection.close()

    raw = json.loads(backup_metadata_path(destination).read_text(encoding="utf-8"))
    assert raw["path"] == str(destination)
    assert raw["size_bytes"] == destination.stat().st_size
    assert raw["verified"] is True

    reloaded = read_backup_metadata(destination)
    assert reloaded is not None
    assert reloaded.path == str(destination)
    assert reloaded.size_bytes == destination.stat().st_size
    assert reloaded.integrity_check


def test_group3_valid_backup_preserved_when_metadata_fails(tmp_path, monkeypatch):
    """A valid published backup survives a subsequent metadata failure."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"

    def patched(*args, **kwargs):
        raise BackupError("simulated metadata publication failure")

    monkeypatch.setattr(backup_store, "write_backup_metadata", patched)

    with pytest.raises(BackupError):
        create_verified_backup(connection, destination)
    connection.close()

    # The data file is preserved and is still a valid database ...
    assert destination.exists()
    assert _integrity(destination) == "ok"
    # ... but no metadata and no untracked temporary file was left behind.
    assert not backup_metadata_path(destination).exists()
    assert list(destination.parent.glob("*.partial-*")) == []


def test_group3_failure_diagnostics_name_both_paths(tmp_path, monkeypatch):
    """A metadata failure names the surviving backup path and the metadata path."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    _fail_fsync_for_metadata(monkeypatch)

    with pytest.raises(BackupError) as info:
        create_verified_backup(connection, destination)
    connection.close()

    message = str(info.value)
    assert str(destination) in message
    assert str(backup_metadata_path(destination)) in message


@pytest.mark.parametrize(
    "kind", ["serialize", "write", "flush", "replace", "readback"]
)
def test_group3_no_untracked_metadata_temp_after_failure(tmp_path, monkeypatch, kind):
    """Every injected metadata failure leaves no untracked temporary file."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"

    if kind == "serialize":
        monkeypatch.setattr(backup_store, "json", _BrokenJson)
    elif kind == "write":
        _fail_builtin_open(
            monkeypatch,
            lambda path: ".meta.json.partial-" in path.name,
            OSError(28, "No space left on device"),
        )
    elif kind == "flush":
        _fail_fsync_for_metadata(monkeypatch)
    elif kind == "replace":
        real_replace = os.replace

        def patched(src, dst, *args, **kwargs):
            if str(dst).endswith(".meta.json"):
                raise OSError(5, "Access is denied")
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", patched)
    elif kind == "readback":
        monkeypatch.setattr(backup_store, "read_backup_metadata", lambda *a, **k: None)

    with pytest.raises(BackupError):
        create_verified_backup(connection, destination)
    connection.close()

    assert list(destination.parent.glob("*.partial-*")) == []


# --------------------------------------------------------------------------- #
# Direct ``write_backup_metadata`` coverage
# --------------------------------------------------------------------------- #

def test_group3_write_backup_metadata_publishes_and_reads_back(tmp_path):
    """``write_backup_metadata`` durably publishes a parseable sidecar."""
    destination = tmp_path / "backups" / "snap.db"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"whatever")
    metadata = BackupMetadata(
        path=str(destination),
        operation="manual",
        created_at="2020-01-01T00:00:00+00:00",
        size_bytes=destination.stat().st_size,
        schema_version=SCHEMA_VERSION,
        integrity_check="ok",
        verified=True,
    )

    meta_path = write_backup_metadata(destination, metadata)

    assert meta_path == backup_metadata_path(destination)
    assert meta_path.exists()
    reloaded = read_backup_metadata(destination)
    assert reloaded == metadata


# --------------------------------------------------------------------------- #
# Group 3R - Correction 1: discovery validates metadata against the database
# --------------------------------------------------------------------------- #

def _valid_record(destination: Path, size_bytes=None, **overrides) -> dict:
    """A well-formed sidecar record for ``destination``, with typed overrides."""
    record = {
        "path": str(destination),
        "operation": "backup",
        "created_at": "2020-01-01T00:00:00+00:00",
        "size_bytes": (
            destination.stat().st_size if size_bytes is None else size_bytes
        ),
        "schema_version": SCHEMA_VERSION,
        "integrity_check": "ok",
        "verified": True,
    }
    record.update(overrides)
    return record


def _write_record(destination: Path, record: dict) -> Path:
    meta_path = backup_metadata_path(destination)
    meta_path.write_text(json.dumps(record), encoding="utf-8")
    return meta_path


def _fail_stat_for(monkeypatch, target: Path, error) -> None:
    """Make ``Path.stat`` raise ``error`` for ``target`` once that path exists.

    Until the path exists the real ``stat`` still runs (so a preceding
    ``exists()`` check genuinely returns ``False``); afterwards every
    ``Path.stat`` on the path raises ``error``. ``os.stat`` is untouched.
    """
    real_stat = Path.stat
    target_str = str(target)

    def patched(self, *args, **kwargs):
        if str(self) == target_str and os.path.exists(target_str):
            raise error
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", patched)


def test_group3r_discovery_lists_matching_database(tmp_path):
    """A database with correct, matching metadata is listed."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    db = backup_dir / "snap.db"
    db.write_bytes(b"database-bytes")
    _write_record(db, _valid_record(db))

    assert list_verified_backups(backup_dir) == [db]


def test_group3r_discovery_excludes_wrong_metadata_path(tmp_path):
    """Metadata naming a different path does not make this database verified."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    db = backup_dir / "snap.db"
    db.write_bytes(b"database-bytes")
    _write_record(db, _valid_record(db, path=str(backup_dir / "other.db")))

    assert list_verified_backups(backup_dir) == []
    # Nothing was repaired or rewritten.
    assert json.loads(backup_metadata_path(db).read_text())["path"].endswith(
        "other.db"
    )


def test_group3r_discovery_excludes_wrong_metadata_size(tmp_path):
    """Metadata whose size disagrees with the file excludes it from the listing."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    db = backup_dir / "snap.db"
    db.write_bytes(b"database-bytes")
    _write_record(db, _valid_record(db, size_bytes=db.stat().st_size + 1))

    assert list_verified_backups(backup_dir) == []


def test_group3r_discovery_excludes_missing_database_file(tmp_path):
    """A sidecar whose database is gone is not a verified backup."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    db = backup_dir / "snap.db"
    db.write_bytes(b"database-bytes")
    _write_record(db, _valid_record(db))
    db.unlink()

    assert list_verified_backups(backup_dir) == []
    # The orphaned sidecar is preserved, not deleted.
    assert backup_metadata_path(db).exists()


def test_group3r_discovery_stat_failure_is_not_verified(tmp_path, monkeypatch):
    """A database whose size cannot be inspected is never reported as verified."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    db = backup_dir / "snap.db"
    db.write_bytes(b"database-bytes")
    _write_record(db, _valid_record(db))

    with monkeypatch.context() as scoped:
        _fail_stat_for(scoped, db, PermissionError(13, "Access is denied"))
        assert list_verified_backups(backup_dir) == []


@pytest.mark.parametrize("value", ["false", "0", 1, 0])
def test_group3r_discovery_requires_strict_boolean_verified(tmp_path, value):
    """``verified`` must be exactly boolean ``True``; anything else is excluded."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    db = backup_dir / "snap.db"
    db.write_bytes(b"database-bytes")
    _write_record(db, _valid_record(db, verified=value))

    assert list_verified_backups(backup_dir) == []


# --------------------------------------------------------------------------- #
# Group 3R - Correction 2: strict JSON type validation
# --------------------------------------------------------------------------- #

def _strict_meta_case(tmp_path, **overrides):
    """Write a sidecar for a small dummy database and return that database path."""
    db = tmp_path / "snap.db"
    db.write_bytes(b"database-bytes")
    _write_record(db, _valid_record(db, **overrides))
    return db


@pytest.mark.parametrize("value", ["false", "0"])
def test_group3r_read_rejects_truthy_string_boolean(tmp_path, value):
    """A truthy string for a boolean field is rejected, not coerced to ``True``."""
    db = _strict_meta_case(tmp_path, verified=value)

    assert read_backup_metadata(db) is None


@pytest.mark.parametrize("field", ["size_bytes", "schema_version"])
def test_group3r_read_rejects_numeric_string_integer(tmp_path, field):
    """A numeric string for an integer field is rejected."""
    db = _strict_meta_case(tmp_path, **{field: "123"})

    assert read_backup_metadata(db) is None


@pytest.mark.parametrize("field", ["size_bytes", "schema_version"])
def test_group3r_read_rejects_float_integer(tmp_path, field):
    """A floating-point value for an integer field is rejected (no truncation)."""
    db = _strict_meta_case(tmp_path, **{field: 123.5})

    assert read_backup_metadata(db) is None


@pytest.mark.parametrize("field", ["size_bytes", "schema_version"])
def test_group3r_read_rejects_boolean_integer(tmp_path, field):
    """A boolean for an integer field is rejected (``bool`` subclasses ``int``)."""
    db = _strict_meta_case(tmp_path, **{field: True})

    assert read_backup_metadata(db) is None


@pytest.mark.parametrize(
    "field",
    [
        "path",
        "operation",
        "created_at",
        "size_bytes",
        "schema_version",
        "integrity_check",
        "verified",
    ],
)
def test_group3r_read_rejects_missing_required_field(tmp_path, field):
    """A record missing any required field is invalid."""
    db = tmp_path / "snap.db"
    db.write_bytes(b"database-bytes")
    record = _valid_record(db)
    del record[field]
    _write_record(db, record)

    assert read_backup_metadata(db) is None


@pytest.mark.parametrize("field", ["path", "operation", "created_at", "integrity_check"])
def test_group3r_read_rejects_wrong_type_string(tmp_path, field):
    """A non-string value for a string field is invalid."""
    db = _strict_meta_case(tmp_path, **{field: 7})

    assert read_backup_metadata(db) is None


def test_group3r_read_accepts_valid_metadata(tmp_path):
    """A well-typed record still parses, with the exact types preserved."""
    db = _strict_meta_case(tmp_path)

    metadata = read_backup_metadata(db)
    assert metadata is not None
    assert metadata.verified is True
    assert type(metadata.verified) is bool
    assert metadata.path == str(db)
    assert type(metadata.size_bytes) is int
    assert metadata.size_bytes == db.stat().st_size
    assert type(metadata.schema_version) is int
    assert metadata.schema_version == SCHEMA_VERSION


# --------------------------------------------------------------------------- #
# Group 3R - Correction 3: serialization resource / unexpected exceptions
# --------------------------------------------------------------------------- #

class _RaisingJson:
    """A ``json`` stand-in whose ``dumps`` raises ``error`` (``loads`` stays real)."""

    loads = staticmethod(json.loads)

    def __init__(self, error):
        self._error = error

    def dumps(self, *args, **kwargs):
        raise self._error


@pytest.mark.parametrize(
    "error",
    [
        TypeError("simulated type failure"),
        ValueError("simulated value failure"),
        MemoryError("simulated out of memory"),
        RuntimeError("simulated unexpected serialization failure"),
    ],
    ids=["type", "value", "memory", "unexpected"],
)
def test_group3r_serialization_failures_are_surfaced(tmp_path, monkeypatch, error):
    """Every ordinary serialization fault becomes a ``BackupError`` and publishes nothing."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    monkeypatch.setattr(backup_store, "json", _RaisingJson(error))

    with pytest.raises(BackupError) as info:
        create_verified_backup(connection, destination)
    connection.close()

    message = str(info.value)
    assert "cannot serialize backup metadata" in message
    assert str(backup_metadata_path(destination)) in message
    assert info.value.__cause__ is error
    assert not backup_metadata_path(destination).exists()
    assert list(destination.parent.glob("*.partial-*")) == []


def test_group3r_serialization_failure_preserves_data_and_names_paths(
    tmp_path, monkeypatch
):
    """A serialization failure keeps the published data and names both paths."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    monkeypatch.setattr(
        backup_store, "json", _RaisingJson(MemoryError("simulated out of memory"))
    )

    with pytest.raises(BackupError) as info:
        create_verified_backup(connection, destination)
    connection.close()

    message = str(info.value)
    assert str(destination) in message
    assert str(backup_metadata_path(destination)) in message
    assert isinstance(info.value.__cause__, MemoryError)
    # The published data file survives and is a valid database ...
    assert destination.exists()
    assert _integrity(destination) == "ok"
    # ... but no metadata and no untracked temporary file remain.
    assert not backup_metadata_path(destination).exists()
    assert list(destination.parent.glob("*.partial-*")) == []
    assert list_verified_backups(destination.parent) == []


def test_group3r_process_control_exception_is_not_swallowed(tmp_path, monkeypatch):
    """A ``KeyboardInterrupt`` from serialization is never converted to ``BackupError``."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    monkeypatch.setattr(backup_store, "json", _RaisingJson(KeyboardInterrupt()))

    with pytest.raises(KeyboardInterrupt):
        create_verified_backup(connection, destination)
    connection.close()

    assert destination.exists()


# --------------------------------------------------------------------------- #
# Group 3R - Correction 4: post-publication backup size inspection
# --------------------------------------------------------------------------- #

def test_group3r_published_size_inspection_failure_is_surfaced(tmp_path, monkeypatch):
    """A size-inspection failure after publication names both paths and keeps the data."""
    connection = _source(tmp_path / "app.db")
    destination = tmp_path / "backups" / "snap.db"
    meta_path = backup_metadata_path(destination)

    with monkeypatch.context() as scoped:
        _fail_stat_for(scoped, destination, PermissionError(13, "Access is denied"))
        with pytest.raises(BackupError) as info:
            create_verified_backup(connection, destination)
    connection.close()

    message = str(info.value)
    assert str(destination) in message
    assert str(meta_path) in message
    assert "errno=13" in message
    assert isinstance(info.value.__cause__, PermissionError)

    # The already-published data file survives; no metadata was published and no
    # temporary file was left behind, so the state is not a completed backup.
    assert destination.exists()
    assert _integrity(destination) == "ok"
    assert not meta_path.exists()
    assert list(destination.parent.glob("*.partial-*")) == []
    assert list_verified_backups(destination.parent) == []
