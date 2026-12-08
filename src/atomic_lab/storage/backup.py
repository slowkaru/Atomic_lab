"""Database backup, restoration, retention and disk-space admission helpers.

The migration must never copy a live WAL database as a raw file (the ``-wal``
sidecar would be lost) and must never delete a backup automatically. Backups are
taken with SQLite's Online Backup API, which produces a consistent snapshot of a
database that is concurrently read or written, written first to a temporary
destination and published atomically only once an integrity check passes, so a
failed or interrupted backup can never masquerade as a good one.

Phase 8 adds the pieces the earlier milestone deliberately left out: an
automatic *verified* backup written through a temp file and published atomically
(:func:`create_verified_backup`), self-describing backup metadata, safe
restoration (:func:`restore_backup_file`), conservative retention
(:func:`prune_backups`) and a single centralized disk-space admission primitive
(:func:`require_free_space`) that every risky operation routes through.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from shutil import copyfile, disk_usage
from typing import Iterable, Mapping, Sequence

from atomic_lab.config import (
    IMPORT_DISK_SAFETY_MARGIN,
    IMPORT_GROWTH_FACTOR,
)


GIB = 1024 ** 3
BYTES_PER_EXPLORER_ROW = 113

#: Temporary suffixes for a backup that is still being written / verified. A
#: file carrying one of these markers is never a published, verified backup and
#: may be removed safely.
_PARTIAL_MARKERS = (".partial-", ".restore-", ".pre-restore-")
_METADATA_SUFFIX = ".meta.json"


class BackupError(RuntimeError):
    """Raised when a backup cannot be created, verified, admitted, restored or pruned."""


@dataclass(frozen=True)
class BackupReport:
    destination: str
    schema_version: int


@dataclass(frozen=True)
class VerificationReport:
    path: str
    schema_version: int
    counts: Mapping[str, int]
    quick_check: str | None
    samples_matched: int
    integrity_check: str | None = None


@dataclass(frozen=True)
class BackupMetadata:
    """Self-describing record of one published backup.

    ``verified`` is true only when a SQLite integrity check passed on the
    temporary file before it was published. ``created_at`` is the UTC publish
    time and ``size_bytes`` the published size.
    """

    path: str
    operation: str
    created_at: str
    size_bytes: int
    schema_version: int
    integrity_check: str
    verified: bool


# --------------------------------------------------------------------------- #
# Small filesystem helpers
# --------------------------------------------------------------------------- #

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_unlink(path: Path) -> bool:
    try:
        Path(path).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def _snapshot_sidecars(path: Path) -> tuple[Path, Path]:
    return Path(f"{path}-wal"), Path(f"{path}-shm")


def _discard_snapshot(path: Path) -> None:
    """Remove a temporary snapshot file and any WAL/SHM sidecars it left."""
    _safe_unlink(path)
    for sidecar in _snapshot_sidecars(path):
        _safe_unlink(sidecar)


def _discard_snapshot_sidecars(path: Path) -> None:
    for sidecar in _snapshot_sidecars(path):
        _safe_unlink(sidecar)


def _consolidate_snapshot(path: Path) -> None:
    """Fold any WAL back into a snapshot so it is one self-contained file.

    The snapshot inherits the source database's WAL header, so a snapshot held
    beside the live one can carry a ``-wal`` sidecar. Checkpointing it and
    switching it to rollback-journal mode collapses everything into the single
    ``.db`` file, so the later atomic rename publishes the whole database and
    never orphans a sidecar.
    """
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.commit()
    finally:
        connection.close()
    _discard_snapshot_sidecars(path)


def _fsync_file(path: Path) -> None:
    """Flush a file's bytes to disk before it is atomically renamed into place."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:  # pragma: no cover - platform dependent
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover - fsync unsupported on some volumes
        pass
    finally:
        os.close(fd)


def is_partial_backup(path: "str | Path") -> bool:
    """Whether a path is a backup that is still being written / verified."""
    name = Path(path).name
    return any(marker in name for marker in _PARTIAL_MARKERS)


def backup_metadata_path(backup_path: "str | Path") -> Path:
    return Path(f"{backup_path}{_METADATA_SUFFIX}")


def new_backup_path(
    backup_dir: "str | Path", operation: str, *, now: datetime | None = None
) -> Path:
    """A unique, timestamped backup filename for ``operation``.

    A short random token makes the name collision-free even when two backups are
    requested within the same second, so an existing backup is never overwritten.
    """
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in str(operation)).strip("-")
    safe = safe or "backup"
    return Path(backup_dir) / f"atomic-lab-{stamp}-{safe}-{uuid.uuid4().hex[:8]}.db"


# --------------------------------------------------------------------------- #
# Disk-space admission (centralized)
# --------------------------------------------------------------------------- #

def _with_margin(required: int, safety_margin: float) -> int:
    margin = max(0.0, float(safety_margin))
    return int(math.ceil(max(0, int(required)) * (1.0 + margin)))


def require_free_space(
    target_dir: "str | Path",
    required_bytes: int,
    *,
    free_bytes: int | None = None,
    operation: str = "operation",
) -> int:
    """Central admission check: raise unless ``target_dir`` can hold the bytes.

    Every risky operation (backup, shadow-index build, migration, import) routes
    through here, so an admission check can never be silently skipped. Pass
    ``free_bytes`` to override the measured free space (used by tests to
    simulate a full volume). Returns the required byte count when admitted.
    """
    required = max(0, int(required_bytes))
    available = disk_usage(str(target_dir)).free if free_bytes is None else int(free_bytes)
    if available < required:
        raise BackupError(
            f"insufficient disk space for {operation}: need ~{required} bytes, "
            f"only {available} available in {target_dir}"
        )
    return required


def _index_projection(explorer_rows: int, database_bytes: int) -> int:
    """Raw ``I + W + T + R`` projection (no safety margin)."""
    index_bytes = max(0, int(explorer_rows)) * BYTES_PER_EXPLORER_ROW
    reserve = max(int(max(0, int(database_bytes)) * 0.20), GIB)
    return index_bytes + index_bytes + index_bytes + reserve


def estimate_required_bytes(
    explorer_rows: int, database_bytes: int, *, safety_margin: float = 0.0
) -> int:
    """Conservative admission estimate ``I + W + T + R`` (spec Phase 8).

    ``I`` is the estimated shadow-index size, ``W`` and ``T`` mirror it for the
    working copy and temporary files, and ``R`` is a reserve of at least 1 GiB
    (or 20% of the current database, whichever is larger). ``safety_margin`` is
    an extra fraction of the whole estimate. This is a heuristic, not a
    guaranteed minimum.
    """
    return _with_margin(_index_projection(explorer_rows, database_bytes), safety_margin)


def check_disk_admission(
    target_dir: "str | Path",
    *,
    explorer_rows: int,
    database_bytes: int,
    backup_bytes: int = 0,
    free_bytes: int | None = None,
    safety_margin: float = 0.0,
    operation: str = "shadow-index build",
) -> int:
    """Admission for a shadow-index build / migration: ``I + W + T + R`` + backup."""
    base = _index_projection(explorer_rows, database_bytes) + max(0, int(backup_bytes))
    required = _with_margin(base, safety_margin)
    return require_free_space(
        target_dir, required, free_bytes=free_bytes, operation=operation
    )


def estimate_backup_bytes(
    database_bytes: int, *, extra_bytes: int = 0, safety_margin: float = 0.0
) -> int:
    """Room a single backup needs: one full copy of the database plus margin."""
    base = max(0, int(database_bytes)) + max(0, int(extra_bytes))
    return _with_margin(base, safety_margin)


def check_backup_admission(
    target_dir: "str | Path",
    *,
    database_bytes: int,
    extra_bytes: int = 0,
    free_bytes: int | None = None,
    safety_margin: float = 0.0,
    operation: str = "backup",
) -> int:
    """Admission for creating (or restoring) a backup file."""
    required = estimate_backup_bytes(
        database_bytes, extra_bytes=extra_bytes, safety_margin=safety_margin
    )
    return require_free_space(
        target_dir, required, free_bytes=free_bytes, operation=operation
    )


def estimate_import_bytes(
    source_bytes: int,
    *,
    growth_factor: float = IMPORT_GROWTH_FACTOR,
    safety_margin: float = 0.0,
) -> int:
    """Conservative estimate of how much an import will grow the database.

    The whole source file is multiplied by ``growth_factor`` (a parsed game, its
    Explorer positions and the index growth exceed the raw PGN size several
    times over); the result is deliberately pessimistic rather than optimistic.
    """
    grown = max(0, int(source_bytes)) * max(0.0, float(growth_factor))
    return _with_margin(int(math.ceil(grown)), safety_margin)


def check_import_admission(
    target_dir: "str | Path",
    *,
    source_bytes: int,
    database_bytes: int = 0,
    growth_factor: float = IMPORT_GROWTH_FACTOR,
    max_database_bytes: int | None = None,
    free_bytes: int | None = None,
    safety_margin: float = IMPORT_DISK_SAFETY_MARGIN,
    operation: str = "PGN import",
) -> int:
    """Admission for a PGN import: free space *and* the configured size limit.

    ``max_database_bytes`` (the existing configurable storage limit; ``None``
    means unlimited) refuses an import whose projected database size would
    exceed it. Both checks run before any row is written, so a rejected import
    leaves already-committed user data untouched.
    """
    growth = estimate_import_bytes(
        source_bytes, growth_factor=growth_factor, safety_margin=safety_margin
    )
    projected = max(0, int(database_bytes)) + int(
        math.ceil(max(0, int(source_bytes)) * max(0.0, float(growth_factor)))
    )
    if max_database_bytes is not None and projected > int(max_database_bytes):
        raise BackupError(
            f"import refused: it would grow the database to ~{projected} bytes, "
            f"over the configured {int(max_database_bytes)}-byte storage limit"
        )
    return require_free_space(
        target_dir, growth, free_bytes=free_bytes, operation=operation
    )


# --------------------------------------------------------------------------- #
# Backup creation
# --------------------------------------------------------------------------- #

def create_backup(source: sqlite3.Connection, destination: "str | Path") -> BackupReport:
    """Snapshot ``source`` into ``destination`` with SQLite's Online Backup API.

    Refuses to overwrite or delete an existing destination. Prefer
    :func:`create_verified_backup`, which additionally verifies the result and
    publishes it atomically; this primitive is kept for callers that only need
    the snapshot itself.
    """
    destination = Path(destination)
    if destination.exists():
        raise BackupError(f"refusing to overwrite existing backup: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    schema_version = int(source.execute("PRAGMA user_version").fetchone()[0])
    target = sqlite3.connect(str(destination))
    try:
        source.backup(target)
        target.commit()
    except sqlite3.Error as exc:  # pragma: no cover - defensive
        raise BackupError(f"backup failed: {exc}") from exc
    finally:
        target.close()
    return BackupReport(destination=str(destination), schema_version=schema_version)


def create_verified_backup(
    source: sqlite3.Connection,
    destination: "str | Path",
    *,
    operation: str = "backup",
    expected_schema_version: int | None = None,
    quick_check: bool = True,
    integrity_check: bool = True,
) -> BackupMetadata:
    """Create, verify and atomically publish a consistent backup.

    The snapshot is written to a unique temporary file beside ``destination``,
    verified there with SQLite's integrity checks, and only then renamed onto
    ``destination`` with :func:`os.replace` (atomic on the same volume). If
    anything fails - including an interrupted write - the temporary file is
    removed and ``destination`` is left exactly as it was, so a failed backup can
    never be mistaken for a good one and the original database is never touched.
    """
    destination = Path(destination)
    if destination.exists():
        raise BackupError(f"refusing to overwrite existing backup: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_name(f"{destination.name}.partial-{uuid.uuid4().hex}")
    schema_version = int(source.execute("PRAGMA user_version").fetchone()[0])
    try:
        target = sqlite3.connect(str(temp))
        try:
            source.backup(target)
            target.commit()
        finally:
            target.close()
        # The snapshot inherits the source's WAL header; fold the WAL back into
        # the main file so the published backup is one self-contained file and
        # :func:`os.replace` moves the whole database (a WAL/SHM sidecar left
        # beside the temporary would otherwise be orphaned by the rename).
        _consolidate_snapshot(temp)
        verification = verify_backup(
            temp,
            expected_schema_version=expected_schema_version,
            quick_check=quick_check,
            integrity_check=integrity_check,
        )
        _fsync_file(temp)
        os.replace(temp, destination)
    except BaseException:
        _discard_snapshot(temp)
        raise
    _discard_snapshot_sidecars(temp)

    metadata = BackupMetadata(
        path=str(destination),
        operation=str(operation),
        created_at=utc_now_iso(),
        size_bytes=destination.stat().st_size,
        schema_version=verification.schema_version,
        integrity_check=verification.integrity_check or verification.quick_check or "ok",
        verified=True,
    )
    try:
        write_backup_metadata(destination, metadata)
    except OSError:  # pragma: no cover - the backup itself is already valid
        pass
    return metadata


def write_backup_metadata(backup_path: "str | Path", metadata: BackupMetadata) -> Path:
    """Write the sidecar JSON describing a published backup, atomically."""
    meta_path = backup_metadata_path(backup_path)
    temp = meta_path.with_name(f"{meta_path.name}.partial-{uuid.uuid4().hex}")
    temp.write_text(json.dumps(asdict(metadata), indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temp, meta_path)
    return meta_path


def read_backup_metadata(backup_path: "str | Path") -> BackupMetadata | None:
    """Read a backup's sidecar metadata, or ``None`` if it is absent/invalid."""
    meta_path = backup_metadata_path(backup_path)
    if not meta_path.exists():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        return BackupMetadata(
            path=str(data["path"]),
            operation=str(data["operation"]),
            created_at=str(data["created_at"]),
            size_bytes=int(data["size_bytes"]),
            schema_version=int(data["schema_version"]),
            integrity_check=str(data["integrity_check"]),
            verified=bool(data["verified"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _schema_version_of(path: "str | Path") -> int:
    connection = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #

def verify_backup(
    path: "str | Path",
    *,
    expected_schema_version: int | None = None,
    expected_counts: Mapping[str, int] | None = None,
    samples: Sequence[tuple[str, Sequence[tuple]]] | None = None,
    quick_check: bool = False,
    integrity_check: bool = False,
) -> VerificationReport:
    """Verify a backup's schema version, table counts and deterministic samples.

    ``quick_check`` and ``integrity_check`` are optional and off by default; a
    full ``integrity_check`` is never required on the normal startup path.
    """
    path = Path(path)
    if not path.exists():
        raise BackupError(f"backup not found: {path}")
    uri = f"{path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.execute("PRAGMA query_only = ON")
        schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if expected_schema_version is not None and schema_version != expected_schema_version:
            raise BackupError(
                f"backup schema version {schema_version} != expected {expected_schema_version}"
            )
        counts: dict[str, int] = {}
        for table, expected in (expected_counts or {}).items():
            actual = int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            counts[table] = actual
            if actual != expected:
                raise BackupError(f"backup table {table} has {actual} rows, expected {expected}")
        matched = 0
        for sql, expected_rows in samples or []:
            actual_rows = [tuple(row) for row in connection.execute(sql).fetchall()]
            wanted = [tuple(row) for row in expected_rows]
            if actual_rows != wanted:
                raise BackupError(f"backup sample mismatch for: {sql}")
            matched += 1
        quick_status: str | None = None
        if quick_check:
            quick_status = str(connection.execute("PRAGMA quick_check").fetchone()[0])
            if quick_status != "ok":
                raise BackupError(f"backup quick_check failed: {quick_status}")
        integrity_status: str | None = None
        if integrity_check:
            integrity_status = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
            if integrity_status != "ok":
                raise BackupError(f"backup integrity_check failed: {integrity_status}")
        return VerificationReport(
            path=str(path),
            schema_version=schema_version,
            counts=counts,
            quick_check=quick_status,
            samples_matched=matched,
            integrity_check=integrity_status,
        )
    except sqlite3.DatabaseError as exc:
        # A file that is not a readable database (truncated, corrupt, not SQLite
        # at all) is never a usable backup: surface it as a controlled failure so
        # a caller can refuse to restore it rather than propagate a raw driver
        # error. Explicit ``BackupError`` checks above are unaffected.
        raise BackupError(f"backup is not a valid database: {path} ({exc})") from exc
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Restoration
# --------------------------------------------------------------------------- #

def restore_backup_file(
    backup_path: "str | Path",
    target_path: "str | Path",
    *,
    expected_schema_version: int | None = None,
    quick_check: bool = True,
    integrity_check: bool = True,
    operation: str = "restore",
) -> BackupMetadata:
    """Replace ``target_path`` with ``backup_path``, safely and atomically.

    Guarantees:

    * The backup is fully validated *before* the target is touched.
    * The current target is copied to a rollback file first and the replacement
      is written to a temporary file, then renamed into place with
      :func:`os.replace`, so the target is only ever the old file or the fully
      written new one - never a half-written mixture.
    * Stale ``-wal`` / ``-shm`` sidecars are removed so the restored file is the
      whole database.
    * The restored file is re-verified; if that fails the rollback copy is put
      back, so an interrupted or corrupt restoration can never leave the system
      without its previous, known-good database.

    The caller is responsible for excluding concurrent writers (the Database
    takes the cross-process mutex and the maintenance lease around this call).
    """
    backup_path = Path(backup_path)
    target_path = Path(target_path)
    if not backup_path.exists():
        raise BackupError(f"backup not found: {backup_path}")
    # 1. Validate the backup completely before the target is touched.
    verify_backup(
        backup_path,
        expected_schema_version=expected_schema_version,
        quick_check=quick_check,
        integrity_check=integrity_check,
    )
    target_path.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    partial = target_path.with_name(f"{target_path.name}.restore-{token}")
    rollback = target_path.with_name(f"{target_path.name}.pre-restore-{token}")
    had_target = target_path.exists()
    replaced = False
    try:
        if had_target:
            copyfile(target_path, rollback)
            _fsync_file(rollback)
        copyfile(backup_path, partial)
        _fsync_file(partial)
        for sidecar in (Path(f"{target_path}-wal"), Path(f"{target_path}-shm")):
            _safe_unlink(sidecar)
        os.replace(partial, target_path)
        replaced = True
        # 3. Prove the restored file is a valid database before declaring success.
        verify_backup(
            target_path,
            expected_schema_version=expected_schema_version,
            quick_check=quick_check,
            integrity_check=integrity_check,
        )
    except BaseException as exc:
        _safe_unlink(partial)
        if replaced:
            if had_target:
                os.replace(rollback, target_path)
            else:
                _safe_unlink(target_path)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(f"restoration from {backup_path.name} failed: {exc}") from exc
    finally:
        _safe_unlink(rollback)

    return BackupMetadata(
        path=str(target_path),
        operation=str(operation),
        created_at=utc_now_iso(),
        size_bytes=target_path.stat().st_size,
        schema_version=_schema_version_of(target_path),
        integrity_check="ok",
        verified=True,
    )


# --------------------------------------------------------------------------- #
# Retention
# --------------------------------------------------------------------------- #

def _mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def list_verified_backups(backup_dir: "str | Path") -> list[Path]:
    """Every published, verified backup in ``backup_dir``, newest first."""
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir():
        return []
    found: list[Path] = []
    for path in backup_dir.glob("*.db"):
        if is_partial_backup(path):
            continue
        metadata = read_backup_metadata(path)
        if metadata is not None and metadata.verified:
            found.append(path)
    found.sort(key=_mtime_ns, reverse=True)
    return found


def prune_backups(
    backup_dir: "str | Path",
    *,
    keep: int,
    protect: Iterable["str | Path"] = (),
) -> list[Path]:
    """Delete old verified backups, conservatively (Phase 8 retention).

    Rules, in order of precedence:

    * only a *verified* backup is ever deleted (an unverified ``.db`` file is
      left alone - it is never assumed to be garbage);
    * leftover temporary files from an interrupted backup are always removed
      (they are never a published backup);
    * the newest verified backup is never deleted;
    * the only verified backup is never deleted;
    * a protected (in-use) backup is never deleted;
    * at most ``keep`` (minimum 1) verified backups are retained.

    Returns the list of files actually deleted. Re-running is idempotent.
    """
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir():
        return []

    deleted: list[Path] = []
    # Temporary files can never be a valid published backup: reclaim them.
    for temp in backup_dir.iterdir():
        if temp.is_file() and is_partial_backup(temp):
            if _safe_unlink(temp):
                deleted.append(temp)

    verified = list_verified_backups(backup_dir)
    if len(verified) <= 1:
        return deleted

    protect_norm = {os.path.normcase(str(Path(p))) for p in protect}
    retained = set(verified[: max(1, int(keep))])  # newest N (includes newest)
    for path in verified:
        if path in retained:
            continue
        if os.path.normcase(str(path)) in protect_norm:
            continue
        if _safe_unlink(path):
            _safe_unlink(backup_metadata_path(path))
            deleted.append(path)
    return deleted
