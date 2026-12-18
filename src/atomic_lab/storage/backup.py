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

import hashlib
import json
import math
import os
import sqlite3
import uuid
import ctypes
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from shutil import copyfile, copyfileobj, disk_usage
from types import MappingProxyType
from typing import Iterable, Mapping, Sequence

from atomic_lab.config import (
    BACKUP_DISK_SAFETY_MARGIN,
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
class RequiredSchema:
    """The minimum structure a candidate database must have to be restored.

    ``tables`` maps every essential Atomic Lab table to the columns it must
    contain; extra columns are tolerated, so a healthy database is never refused
    over a harmless addition. ``maintenance_version``, when set, additionally
    requires the ``migration_maintenance`` singleton row (``id = 1``) to exist
    with that ``target_version`` - the durable metadata the v13 state machine
    reads on every open. This is a *minimum* contract, not an exact SQL-text
    match: it rejects a database that merely looks current (a foreign file, or a
    truncated table) without being brittle about the rest.
    """

    tables: Mapping[str, Sequence[str]]
    maintenance_version: int | None = None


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


@dataclass(frozen=True)
class StagedBackup:
    """A consolidated, self-contained snapshot awaiting verification/publication.

    Produced by :func:`stage_verified_backup` (Phase A) and consumed by
    :func:`publish_staged_backup` (Phase B). ``temp`` is a private, uniquely
    named ``*.partial-*`` file that no other stage touches; ``destination`` is
    the final published path the snapshot will be renamed onto. Once this object
    exists the snapshot is a valid, consistent point in time and depends on
    neither the live source database nor any active WAL/journal state, so the
    expensive integrity verification may safely run *after* the caller has
    released its maintenance lease.
    """

    destination: Path
    temp: Path
    operation: str
    schema_version: int


@dataclass
class RestoreRecovery:
    """The previous target preserved before a restore, for rollback / recovery.

    ``verified`` is true only when ``snapshot`` is a *consolidated*, integrity-
    and structurally schema-verified Online Backup API snapshot of the previous
    target taken while it was healthy; only then is a rollback from it guaranteed
    to restore the previous logical database. ``schema_version`` records the
    previous target's ``user_version`` so the snapshot can be re-validated
    against it. When the previous target could not be snapshotted (it is corrupt,
    unreadable or structurally incompatible) ``verified`` is false, ``snapshot``
    is ``None`` and ``artifacts`` holds raw recovery copies - the main file plus
    any ``-wal`` / ``-journal`` / ``-shm`` sidecars - whose SHA-256 hashes and
    original paths are recorded in ``hashes`` and in a manifest beside the copies
    (``manifest``). Those raw copies are best-effort recovery data, never a
    guaranteed rollback.
    """

    snapshot: Path | None = None
    verified: bool = False
    schema_version: int | None = None
    artifacts: tuple[Path, ...] = ()
    hashes: Mapping[str, str] = field(default_factory=dict)
    manifest: Path | None = None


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


def _confirmed_absent(path: Path) -> bool:
    """Whether ``path`` is *confirmed* absent, decided by an explicit ``stat``.

    :meth:`Path.exists` can swallow an ``OSError`` and report ``False`` for a path
    it cannot actually inspect (notably on Python 3.13+), which would let a
    surviving safety-critical artifact - a partial recovery copy, a stale
    ``-wal`` - be mistaken for one that is already gone. Here only a confirmed
    :class:`FileNotFoundError` reports absence; a successful ``stat`` reports
    presence; any other ``OSError`` raises :class:`BackupError` naming the exact
    path and OS error, so an uninspectable path is never treated as absent.
    """
    try:
        path.stat()
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise BackupError(
            f"cannot inspect {path}: {_os_error_detail(exc)}"
        ) from exc
    return False


def _staged_entry_absent(path: Path) -> bool:
    """Whether the *directory entry* at ``path`` is confirmed absent (``lstat``).

    Staged cleanup asks a narrower question than the best-effort helpers: does a
    directory entry *exist* at ``path``? :func:`_confirmed_absent` answers with
    ``stat``, which *follows* a symlink, so a dangling symlink (an entry whose
    target does not exist) raises :class:`FileNotFoundError` and would be
    misreported as absent - staged cleanup would then delete nothing, claim
    success and leave the symlink behind. ``lstat`` inspects the entry itself, so
    a dangling (or valid) symlink is correctly seen as present. The three-state
    contract is otherwise identical: a confirmed :class:`FileNotFoundError` is
    absence, a successful ``lstat`` is presence, and any other ``OSError`` raises
    :class:`BackupError` so an uninspectable entry is never treated as gone.
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise BackupError(
            f"cannot inspect {path}: {_os_error_detail(exc)}"
        ) from exc
    return False


def _snapshot_sidecars(path: Path) -> tuple[Path, Path, Path]:
    """Every sidecar SQLite may leave beside ``path``.

    ``-wal`` holds committed-but-uncheckpointed frames, ``-journal`` is a hot
    rollback journal (or super-journal for a multi-database transaction) and
    ``-shm`` is the shared-memory WAL index. All three must be accounted for:
    a surviving ``-wal`` or ``-journal`` beside a replacement main file could
    silently corrupt or revert it, so both are checked and removed, not just the
    ``-wal``.
    """
    return (
        Path(f"{path}-wal"),
        Path(f"{path}-journal"),
        Path(f"{path}-shm"),
    )


@dataclass(frozen=True)
class _FileIdentity:
    device: int
    inode: int
    size: int
    modified_ns: int


class _IdentityDeletionError(BackupError):
    def __init__(self, message: str, *, disposition_succeeded: bool) -> None:
        super().__init__(message)
        self.disposition_succeeded = disposition_succeeded


def _same_file_object(left: _FileIdentity, right: _FileIdentity) -> bool:
    return left.device == right.device and left.inode == right.inode


def _identity_from_stat(info: os.stat_result) -> _FileIdentity:
    return _FileIdentity(
        device=info.st_dev,
        inode=info.st_ino,
        size=info.st_size,
        modified_ns=info.st_mtime_ns,
    )


def _copy_file_to_open_descriptor(source: Path, descriptor: int) -> None:
    """Copy to the exclusively created file object without resolving its path again."""
    duplicate: int | None = os.dup(descriptor)
    try:
        with open(source, "rb") as source_file:
            with os.fdopen(duplicate, "wb") as destination_file:
                duplicate = None
                copyfileobj(source_file, destination_file)
    finally:
        if duplicate is not None:
            os.close(duplicate)


def _file_identity(path: Path) -> _FileIdentity | None:
    """Return a filesystem identity, or ``None`` only for a confirmed absence."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BackupError(
            f"cannot inspect file identity for {path}: {_os_error_detail(exc)}"
        ) from exc
    return _identity_from_stat(info)


def _capture_sidecar_identities(path: Path) -> dict[Path, _FileIdentity]:
    identities: dict[Path, _FileIdentity] = {}
    for sidecar in _snapshot_sidecars(path):
        identity = _file_identity(sidecar)
        if identity is not None:
            identities[sidecar] = identity
    return identities


def _cleanup_sidecar_identities(
    path: Path, initial: Mapping[Path, _FileIdentity]
) -> Mapping[Path, _FileIdentity]:
    """Validate the immutable initial inventory without adopting new sidecars.

    SQLite may rewrite ``-shm`` in place while opening a database, so its
    filesystem object must remain the same even when its size or timestamp moves.
    A file absent from the initial inventory is never owned merely because it
    appeared during snapshot preparation.
    """
    current = _capture_sidecar_identities(path)
    for sidecar, identity in current.items():
        if sidecar not in initial:
            raise BackupError(
                f"unowned sidecar {sidecar} appeared during restore preparation; "
                "refusing to remove it"
            )
        original = initial[sidecar]
        same = (
            _same_file_object(original, identity)
            if sidecar.name.endswith("-shm")
            else identity == original
        )
        if not same:
            raise BackupError(
                f"sidecar {sidecar} changed identity during restore preparation; "
                "refusing to remove it"
            )
    return initial


def _assert_sidecars_absent(path: Path, *, stage: str) -> None:
    """Fail closed if any SQLite sidecar exists at a restore boundary."""
    for sidecar in _snapshot_sidecars(path):
        if _file_identity(sidecar) is not None:
            raise BackupError(
                f"unowned sidecar {sidecar} appeared {stage}; refusing to "
                "continue with an inconsistent database state"
            )


def _mark_handle_for_delete(handle) -> None:
    """Mark the exact Windows file object held by ``handle`` for deletion."""
    from ctypes import wintypes

    class FileDispositionInfo(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_information = kernel32.SetFileInformationByHandle
    set_information.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    set_information.restype = wintypes.BOOL
    disposition = FileDispositionInfo(True)
    if not set_information(
        handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def _unlink_by_identity(path: Path, expected: _FileIdentity) -> bool:
    """Delete only the file object whose identity was established by the caller.

    Windows deletion is bound to an open handle, so replacing the directory entry
    after the identity check cannot redirect deletion to the replacement. Other
    platforms lack a portable identity-bound delete primitive; there we fail
    closed and leave the file for recovery rather than falling back to unlink.
    """
    if os.name != "nt":
        raise BackupError(
            f"identity-bound deletion is unavailable for {path}; preserving it"
        )

    from ctypes import wintypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    handle = create_file(
        str(path),
        # GENERIC_READ | DELETE | FILE_READ_ATTRIBUTES
        0x80000000 | 0x00010000 | 0x00000080,
        0x00000001 | 0x00000002 | 0x00000004,  # share read/write/delete
        None,
        3,  # OPEN_EXISTING
        0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
        None,
    )
    if handle in (None, wintypes.HANDLE(-1).value):
        error = ctypes.get_last_error()
        if error in (2, 3):  # FILE_NOT_FOUND / PATH_NOT_FOUND
            return False
        raise ctypes.WinError(error)

    descriptor: int | None = None
    failure: BaseException | None = None
    disposition_succeeded = False
    try:
        descriptor = msvcrt.open_osfhandle(
            handle, os.O_RDONLY | getattr(os, "O_BINARY", 0)
        )
        handle = None  # The descriptor now owns the native handle.
        stat = os.fstat(descriptor)
        actual = _FileIdentity(
            device=stat.st_dev,
            inode=stat.st_ino,
            size=stat.st_size,
            modified_ns=stat.st_mtime_ns,
        )
        if actual != expected:
            raise BackupError(
                f"file {path} changed identity before deletion; preserving it"
            )
        _mark_handle_for_delete(msvcrt.get_osfhandle(descriptor))
        disposition_succeeded = True
    except BaseException as exc:
        failure = exc
    if descriptor is not None:
        try:
            os.close(descriptor)
        except OSError as exc:
            if failure is None:
                failure = exc
    elif handle not in (None, wintypes.HANDLE(-1).value):
        closed = bool(close_handle(handle))
        if not closed and failure is None:
            failure = ctypes.WinError(ctypes.get_last_error())
    if failure is not None:
        if disposition_succeeded:
            raise _IdentityDeletionError(
                f"file {path} was marked for deletion but its handle did not close "
                f"cleanly: {failure}",
                disposition_succeeded=True,
            ) from failure
        raise failure
    return disposition_succeeded


def _cleanup_owned_file(
    path: Path, expected: _FileIdentity | None
) -> str | None:
    """Remove a file only while its observed identity still matches ownership."""
    try:
        current = _file_identity(path)
    except BackupError as exc:
        return f"{path} could not be inspected for cleanup: {exc}"
    if current is None:
        return None
    if expected is None or current != expected:
        return (
            f"{path} was not removed because its identity changed or ownership "
            "could not be established"
        )
    try:
        _unlink_by_identity(path, expected)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"{path} could not be removed: {_os_error_detail(exc)}"
    except BackupError as exc:
        return f"{path} could not be removed: {exc}"
    try:
        remaining = _file_identity(path)
    except BackupError as exc:
        return f"{path} could not be inspected after cleanup: {exc}"
    if remaining is not None:
        return f"{path} is still present after a removal attempt"
    return None


def _discard_snapshot(path: Path) -> None:
    """Remove a temporary snapshot file and any WAL/journal/SHM sidecars it left."""
    _safe_unlink(path)
    for sidecar in _snapshot_sidecars(path):
        _safe_unlink(sidecar)


def _discard_snapshot_sidecars(path: Path) -> None:
    for sidecar in _snapshot_sidecars(path):
        _safe_unlink(sidecar)


def _remove_snapshot_sidecars_strict(path: Path) -> None:
    """Remove a consolidated snapshot's ``-wal`` / ``-journal`` / ``-shm``, fail-closed.

    Unlike :func:`_discard_snapshot_sidecars` (best-effort, for a temporary file
    that is about to be discarded anyway), every sidecar that still exists beside
    a *consolidated snapshot* must be confirmed gone before that snapshot may be
    accepted as self-contained: a surviving ``-wal`` or ``-journal`` could be
    replayed into the main file - or lost - on a later open, so the snapshot
    would silently not be the single self-contained file it claims to be. The
    first sidecar that cannot be removed (a ``PermissionError``, a Windows
    sharing violation, or a delete that does not actually remove the file) raises
    a :class:`BackupError` naming the operation, the exact sidecar path and the
    structured OS diagnostic (message, ``errno`` and ``WinError`` where
    available); nothing is swallowed, so the snapshot is never reported as
    verified recovery. Sidecars already removed are left removed; any that could
    not be are left in place as recovery artifacts, and the caller (see
    :func:`_prepare_recovery`) rejects the candidate and falls back to raw
    recovery rather than trusting a snapshot-only file.
    """
    for sidecar in _snapshot_sidecars(path):
        if _confirmed_absent(sidecar):
            continue
        try:
            Path(sidecar).unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise BackupError(
                f"snapshot sidecar cleanup failed for {sidecar}: "
                f"{_os_error_detail(exc)}"
            ) from exc
        if not _confirmed_absent(sidecar):
            raise BackupError(
                f"snapshot sidecar {sidecar} is still present after a removal "
                "attempt; refusing to accept the snapshot as self-contained"
            )


@dataclass(frozen=True)
class StagedCleanupOutcome:
    """Result of strictly removing a staged snapshot's files (Group 4R).

    ``complete`` is true only when every staged path - the main ``*.partial-*``
    file and its ``-wal`` / ``-journal`` / ``-shm`` sidecars - is *confirmed*
    absent afterwards. ``remaining`` names every path that could not be removed
    or inspected, and ``diagnostics`` carries the ordered, actionable detail
    (operation, path, OS error, ``errno`` and ``WinError`` where available) for
    each failure.
    """

    complete: bool
    remaining: tuple[str, ...]
    diagnostics: tuple[str, ...]


def cleanup_staged_snapshot(path: "str | Path") -> StagedCleanupOutcome:
    """Strictly remove a staged snapshot and report every path that survives.

    Used on every staged-snapshot failure path - snapshot creation,
    consolidation, connection closure, ownership/lease exit, off-lease
    verification, pre-publication flush and pre-publication replacement - so a
    failed operation never silently leaves a ``*.partial-*`` file (or one of its
    sidecars) behind. Unlike :func:`_discard_snapshot` (best-effort, for a file
    that is about to be discarded anyway) this accounts for each path exactly:

    1. every one of the four paths is inspected *independently* with an explicit
       ``lstat`` (see :func:`_staged_entry_absent`); only a confirmed
       :class:`FileNotFoundError` counts as absent, and any other ``OSError`` is
       recorded as an inspection *failure* with the path reported as remaining
       rather than assumed gone. ``lstat`` is deliberate: a *dangling symlink* is
       a real directory entry that ``stat`` would follow and misreport as absent,
       so cleanup would delete nothing and falsely claim success. Inspecting the
       entry itself lets a dangling symlink be removed like any other artifact;
    2. a path is deleted only once it is confirmed present, and the deletion
       result is re-checked with a second independent ``lstat``;
    3. cleanup is reported successful for a path only when its absence is
       *confirmed* - a ``PermissionError`` / Windows sharing violation, an
       uninspectable path or a delete that leaves the file behind are all
       reported, never claimed as cleaned;
    4. a failure on one path never stops the other three from being inspected,
       so a partial cleanup reports exactly what survived.

    This helper never raises; it returns the outcome so a caller can attach the
    diagnostics to the real (primary) operational failure, or raise its own
    :class:`BackupError` when cleanup itself is the operation.
    """
    targets: list[Path] = [Path(path), *_snapshot_sidecars(Path(path))]
    remaining: list[str] = []
    diagnostics: list[str] = []
    for target in targets:
        try:
            if _staged_entry_absent(target):
                continue
        except BackupError as exc:
            diagnostics.append(
                f"staged artifact {target} could not be inspected for removal: {exc}"
            )
            remaining.append(str(target))
            continue
        unlink_error: str | None = None
        try:
            target.unlink()
        except FileNotFoundError:
            # The delete itself confirmed the path was already gone.
            continue
        except OSError as exc:
            unlink_error = _os_error_detail(exc)
        try:
            gone = _staged_entry_absent(target)
        except BackupError as exc:
            detail = (
                f"staged artifact {target} could not be inspected after a removal "
                f"attempt: {exc}"
            )
            if unlink_error is not None:
                detail += f" (removal error: {unlink_error})"
            diagnostics.append(detail)
            remaining.append(str(target))
            continue
        if gone:
            continue
        remaining.append(str(target))
        if unlink_error is not None:
            diagnostics.append(
                f"staged artifact {target} could not be removed: {unlink_error}"
            )
        else:
            diagnostics.append(
                f"staged artifact {target} is still present after a removal attempt"
            )
    return StagedCleanupOutcome(
        complete=not remaining,
        remaining=tuple(remaining),
        diagnostics=tuple(diagnostics),
    )


def discard_staged_snapshot_on_failure(
    path: "str | Path", primary: BaseException
) -> None:
    """Strictly clean a failed stage's artifacts, attaching notes to ``primary``.

    The operational exception (a creation/consolidation/verification/flush/
    replace/ownership-release failure) stays **primary**: it is never replaced by
    a cleanup failure and never swallowed. When :func:`cleanup_staged_snapshot`
    cannot confirm that every staged path is gone, the surviving paths and the
    structured OS diagnostics are attached to ``primary`` via ``add_note`` so the
    leak is visible and actionable. This function never raises.
    """
    outcome = cleanup_staged_snapshot(path)
    if outcome.complete:
        return
    note = (
        "staged snapshot cleanup could not confirm removal of every artifact; "
        f"surviving paths: {', '.join(outcome.remaining)}"
    )
    if outcome.diagnostics:
        note += "; " + "; ".join(outcome.diagnostics)
    add_note = getattr(primary, "add_note", None)
    if add_note is not None:
        add_note(note)


def _consolidate_snapshot(path: Path) -> None:
    """Fold any WAL back into a snapshot so it is one self-contained file.

    The snapshot inherits the source database's WAL header, so a snapshot held
    beside the live one can carry a ``-wal`` sidecar. Checkpointing it and
    switching it to rollback-journal mode collapses everything into the single
    ``.db`` file, so the later atomic rename publishes the whole database and
    never orphans a sidecar.

    Neither PRAGMA is trusted merely because it did not raise: the checkpoint
    result is inspected for a *busy* condition and for frames that were not
    checkpointed, and the returned journal mode must actually be ``delete``. If
    either is not confirmed the snapshot is left untouched and a
    :class:`BackupError` is raised, so a caller never publishes a
    half-consolidated file (or deletes a sidecar that may still hold committed
    data).

    Once both are confirmed the ordering is deliberate and load-bearing:

    1. the checkpoint is complete and validated;
    2. ``journal_mode`` is confirmed to be ``delete``;
    3. every SQLite connection used for the consolidation is closed (below), so
       no handle is still open on the snapshot;
    4. the remaining ``-wal`` / ``-journal`` / ``-shm`` sidecars are removed
       *strictly* (fail-closed) - a potentially active sidecar is never deleted
       while SQLite still has a connection open on the file;
    5. :func:`_require_self_contained` reopens the file independently, re-checks
       that all three sidecar paths are absent, and runs ``integrity_check``.

    A sidecar that cannot be removed raises :class:`BackupError` (leaving the
    snapshot and any remaining sidecars on disk rather than silently discarding
    them), so the snapshot is never reported as verified recovery; the caller
    (:func:`_prepare_recovery`) then rejects it and falls back to raw recovery.
    """
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row is None:
            raise BackupError(
                f"snapshot consolidation could not confirm the wal checkpoint: {path}"
            )
        busy, log_frames, checkpointed = int(row[0]), int(row[1]), int(row[2])
        if busy:
            raise BackupError(
                f"snapshot consolidation could not checkpoint {path}: "
                "the checkpoint was busy (another connection is reading or writing)"
            )
        # ``log_frames`` is -1 for a non-WAL database (nothing to checkpoint);
        # otherwise every frame must have been checkpointed.
        if log_frames >= 0 and log_frames - checkpointed > 0:
            raise BackupError(
                f"snapshot consolidation left {log_frames - checkpointed} "
                f"uncheckpointed frame(s) in {path}"
            )
        mode_row = connection.execute("PRAGMA journal_mode = DELETE").fetchone()
        mode = str(mode_row[0]).lower() if mode_row else ""
        if mode != "delete":
            raise BackupError(
                f"snapshot consolidation failed to switch {path} to the delete "
                f"journal mode (got {mode!r})"
            )
        connection.commit()
    finally:
        connection.close()
    # The consolidation handle is now closed: no SQLite connection is open on
    # the snapshot, so a remaining sidecar can be removed strictly (fail-closed)
    # without racing an active writer. The final self-contained verification
    # runs *after* strict cleanup, so a snapshot that still carries a sidecar is
    # never accepted.
    _remove_snapshot_sidecars_strict(path)
    _require_self_contained(path)


def _require_self_contained(path: Path) -> None:
    """Independently reopen ``path`` read-only and prove it is one intact file.

    Runs *after* :func:`_remove_snapshot_sidecars_strict`, so a snapshot that
    still carries a ``-wal`` / ``-journal`` / ``-shm`` sidecar can never be
    accepted. The three sidecar paths are checked on the filesystem *first* (an
    on-disk fact, and the clearest failure to report), then the file is reopened
    read-only and its journal mode must be ``delete`` and its ``integrity_check``
    must pass. A file failing any of these is not the single self-contained
    database it is claimed to be.
    """
    # Filesystem check first: a stray sidecar both proves the snapshot is not
    # self-contained and (for ``-wal`` / ``-journal``) would otherwise skew the
    # journal mode SQLite reports when the file is reopened below.
    for sidecar in _snapshot_sidecars(path):
        if not _confirmed_absent(sidecar):
            raise BackupError(
                f"consolidated snapshot {path} is not self-contained: "
                f"sidecar {sidecar} is still present"
            )
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise BackupError(
            f"consolidated snapshot is not a valid database: {path} ({exc})"
        ) from exc
    try:
        mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if mode != "delete":
            raise BackupError(
                f"consolidated snapshot {path} is not self-contained "
                f"(journal mode {mode!r})"
            )
        status = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        if status != "ok":
            raise BackupError(
                f"consolidated snapshot failed integrity_check: {path} ({status})"
            )
    except sqlite3.DatabaseError as exc:
        raise BackupError(
            f"consolidated snapshot is not a valid database: {path} ({exc})"
        ) from exc
    finally:
        connection.close()


def _fsync_file(path: Path) -> None:
    """Flush ``path``'s bytes to disk before it is published.

    A failed flush is fatal: a file whose bytes were not confirmed durable must
    never be published as a verified backup or rollback snapshot. Both ``open``
    and ``fsync`` failures raise :class:`BackupError` carrying the affected path
    and the original OS error (preserved via ``__cause__``), so a caller can
    never mistake an unflushed file for a durable one. Every caller is expected
    to abort publication on this error.
    """
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError as exc:
        raise BackupError(
            f"cannot open {path} to flush it before publishing: {exc}"
        ) from exc
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            raise BackupError(
                f"failed to flush {path} to disk before publishing: {exc}"
            ) from exc
    finally:
        os.close(fd)


def _durable_replace(source: Path, destination: Path) -> None:
    """Atomically publish a flushed file with a Windows write-through rename.

    On Windows, ``MoveFileExW(MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)``
    is the available supported request to wait for the rename to reach disk.
    This does not claim a portable parent-directory fsync. If Windows cannot
    perform the write-through move, publication fails closed.
    """
    source = Path(source)
    destination = Path(destination)
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.MoveFileExW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
        ]
        kernel32.MoveFileExW.restype = wintypes.BOOL
        flags = 0x00000001 | 0x00000008
        if not kernel32.MoveFileExW(str(source), str(destination), flags):
            code = ctypes.get_last_error()
            raise BackupError(
                f"Windows write-through publication failed for {destination}: "
                f"{ctypes.FormatError(code).strip()}"
            )
        return
    os.replace(source, destination)


def _durable_publish_new(source: Path, destination: Path) -> None:
    """Write-through rename a flushed file without replacing an existing path.

    Protected private migration artifacts cannot rely on a preceding existence
    check because another process can create the destination before publication.
    Windows performs a same-volume rename with write-through requested and
    without ``MOVEFILE_REPLACE_EXISTING`` or ``MOVEFILE_COPY_ALLOWED``. Other
    platforms fail closed because an equivalent durable contract is not
    established here.
    """
    source = Path(source)
    destination = Path(destination)
    if os.name != "nt":
        raise BackupError(
            "protected no-overwrite publication is supported only on Windows"
        )
    try:
        source_stat = os.stat(source, follow_symlinks=False)
        destination_parent_stat = os.stat(destination.parent)
    except OSError as exc:
        raise BackupError(
            f"cannot verify same-volume protected publication for "
            f"{destination}: {_os_error_detail(exc)}"
        ) from exc
    if os.path.islink(source) or source_stat.st_dev != destination_parent_stat.st_dev:
        raise BackupError(
            f"protected publication source and destination are not same-volume "
            f"paths: {source} -> {destination}"
        )

    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.MoveFileExW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    kernel32.MoveFileExW.restype = wintypes.BOOL
    # MOVEFILE_WRITE_THROUGH only: no replacement and no cross-volume copy.
    if not kernel32.MoveFileExW(str(source), str(destination), 0x00000008):
        code = ctypes.get_last_error()
        raise BackupError(
            f"Windows no-overwrite write-through publication failed for "
            f"{destination}: {ctypes.FormatError(code).strip()}"
        )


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


def estimate_restore_bytes(
    target_bytes: int, backup_bytes: int, *, safety_margin: float = 0.0
) -> int:
    """Room a restore needs on the *destination* volume, before it may start.

    A restore writes two new files beside the target: a rollback copy of the
    current target (the size it already has) and a staging copy of the backup
    being restored. The backup may live on a different volume, so only the
    destination volume needs room for both; already-present files (the target
    and, if it shares the volume, the backup) are not counted as new space.
    ``safety_margin`` adds a reserve as a fraction of the whole estimate.
    """
    base = max(0, int(target_bytes)) + max(0, int(backup_bytes))
    return _with_margin(base, safety_margin)


def check_restore_admission(
    target_dir: "str | Path",
    *,
    target_bytes: int,
    backup_bytes: int,
    free_bytes: int | None = None,
    safety_margin: float = BACKUP_DISK_SAFETY_MARGIN,
    operation: str = "restore",
) -> int:
    """Admission for replacing a database: rollback copy + staging copy + margin.

    Must run against the *destination* directory (where the target lives) and
    before any destructive step, so a restore that cannot also keep a rollback
    copy never begins.
    """
    required = estimate_restore_bytes(
        target_bytes, backup_bytes, safety_margin=safety_margin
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


def stage_verified_backup(
    source: sqlite3.Connection,
    destination: "str | Path",
    *,
    operation: str = "backup",
) -> StagedBackup:
    """Phase A: capture and consolidate a self-contained snapshot (no verification).

    Uses SQLite's Online Backup API to write a consistent point-in-time copy of
    ``source`` to a unique temporary file beside ``destination`` and then
    *consolidates* it (:func:`_consolidate_snapshot`): the snapshot's WAL is
    checkpointed, its journal mode forced to ``delete``, its SQLite connection
    closed, its sidecars removed strictly, and the file reopened read-only to
    prove it is one intact, self-contained database. When this returns, the
    snapshot no longer depends on the live source database, on any active WAL or
    journal state, or on any open connection - it is an independent file that a
    later writer on the live database cannot alter.

    This is the part that must run while the caller holds the maintenance lease
    and the cross-process mutex: it reads the live source, so it needs a
    quiescent database with no writer mid-flight. The expensive *verification*
    is deliberately left to :func:`publish_staged_backup` so it can run after the
    lease is released.

    On any failure - an interrupted copy, a failed consolidation, a connection
    that could not be closed - the temporary file (and its sidecars) is removed
    *strictly* (see :func:`cleanup_staged_snapshot`) and the exception is
    re-raised, so no half-written snapshot is ever handed back and a surviving
    artifact is reported rather than hidden.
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
            # The snapshot destination handle is closed here (before any
            # consolidation or cleanup), so a later unlink never races a live
            # SQLite connection on Windows. If the close itself fails, the
            # exception reaches the handler below and the original failure is
            # preserved while the cleanup diagnostics are attached to it.
            target.close()
        # The snapshot inherits the source's WAL header; fold the WAL back into
        # the main file so the published backup is one self-contained file and
        # A single rename moves the whole database (a WAL/SHM sidecar left beside
        # the temporary would otherwise be orphaned by publication).
        _consolidate_snapshot(temp)
    except BaseException as exc:
        # Strict cleanup: every staged path is inspected and reported. The
        # operational failure stays primary; cleanup problems are attached as a
        # note rather than replacing it.
        discard_staged_snapshot_on_failure(temp, exc)
        raise
    return StagedBackup(
        destination=destination,
        temp=temp,
        operation=str(operation),
        schema_version=schema_version,
    )


def publish_staged_backup(
    staged: StagedBackup,
    *,
    expected_schema_version: int | None = None,
    quick_check: bool = True,
    integrity_check: bool = True,
    durable: bool = False,
    no_overwrite: bool = False,
) -> BackupMetadata:
    """Phase B: verify a staged snapshot, then publish it and its metadata.

    Runs the full verification (schema version, optional structural schema,
    ``quick_check`` and the expensive ``integrity_check``) against the *private
    snapshot* ``staged.temp`` - never against the live source database - then
    flushes it strictly, renames it atomically onto ``staged.destination`` and
    writes the required metadata sidecar. Protected callers set ``durable=True``
    and ``no_overwrite=True`` to require Windows write-through publication that
    rejects any existing destination. Because the snapshot was already made
    self-contained by :func:`stage_verified_backup`, this whole phase needs no
    connection to the live database and no maintenance lease, so a caller may
    release the lease before calling it: concurrent writers on the live database
    cannot change the snapshot being verified.

    A failure before the rename (verification, flush, replacement) discards the
    temporary snapshot *strictly* (see :func:`cleanup_staged_snapshot`) and
    raises, leaving ``destination`` exactly as it was; a surviving artifact is
    reported rather than hidden. A failure after the rename (the published size
    cannot be inspected, or the metadata cannot be durably published) preserves
    the published data file and raises a :class:`BackupError` naming both paths -
    the backup is *not* a success and is not listable - so a caller never reports
    a backup that is not discoverable.
    """
    temp = staged.temp
    destination = staged.destination
    try:
        verification = verify_backup(
            temp,
            expected_schema_version=expected_schema_version,
            quick_check=quick_check,
            integrity_check=integrity_check,
        )
        _fsync_file(temp)
        if no_overwrite:
            if not durable:
                raise BackupError(
                    "no-overwrite publication requires durable publication"
                )
            _durable_publish_new(temp, destination)
        elif durable:
            _durable_replace(temp, destination)
        else:
            os.replace(temp, destination)
    except BaseException as exc:
        # Strict cleanup of the private snapshot: the verification/flush/replace
        # failure stays primary; any artifact that could not be removed (e.g. a
        # temporary that still exists after a failed replace) is attached as a
        # note. The published data file is never touched here.
        discard_staged_snapshot_on_failure(temp, exc)
        raise
    _discard_snapshot_sidecars(temp)

    # The metadata path is fixed as soon as the data file is published, so a
    # failure to inspect the published size can still name *both* the surviving
    # data file and the metadata file that could not be written.
    meta_path = backup_metadata_path(destination)
    try:
        size_bytes = destination.stat().st_size
    except OSError as exc:
        # The backup data file is already published and verified, but its
        # required metadata cannot be written without the published size, so the
        # backup is *not* a success and is not discoverable. The published data
        # file is preserved - deleting it could destroy the only good copy - and
        # both paths and the underlying OS diagnostic are named.
        raise BackupError(
            f"backup data was published at {destination}, but its size could not "
            f"be inspected to write the required metadata at {meta_path}: "
            f"{_os_error_detail(exc)}; the backup is not registered or listable"
        ) from exc

    metadata = BackupMetadata(
        path=str(destination),
        operation=staged.operation,
        created_at=utc_now_iso(),
        size_bytes=size_bytes,
        schema_version=verification.schema_version,
        integrity_check=verification.integrity_check or verification.quick_check or "ok",
        verified=True,
    )
    try:
        if no_overwrite:
            write_backup_metadata(
                destination,
                metadata,
                durable=True,
                no_overwrite=True,
            )
        elif durable:
            write_backup_metadata(destination, metadata, durable=True)
        else:
            write_backup_metadata(destination, metadata)
    except BackupError as exc:
        # The backup *data* file is already published and verified, but it is not
        # discoverable without its sidecar metadata (:func:`list_verified_backups`
        # only lists a ``.db`` whose metadata parses with ``verified`` true), so
        # the backup is *not* a success. The verified data file is preserved -
        # deleting it could destroy the only good copy - and both paths are named.
        # The original OS exception (when there is one) is carried as the cause.
        raise BackupError(
            f"backup data was verified and published at {destination}, but its "
            f"required metadata at {meta_path} could not be durably published "
            f"({exc}); the backup is not registered or listable"
        ) from (exc.__cause__ if exc.__cause__ is not None else exc)
    return metadata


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

    A thin convenience wrapper over the two stages: :func:`stage_verified_backup`
    captures and consolidates the snapshot, then :func:`publish_staged_backup`
    verifies and publishes it. When both stages run inside one maintenance lease
    - the protective pre-DDL backup, which is immediately followed by a
    schema-changing or destructive operation - the verification stays inside the
    lease exactly as before; callers that can separate the stages (a routine
    backup) may release the lease between them.
    """
    staged = stage_verified_backup(source, destination, operation=operation)
    return publish_staged_backup(
        staged,
        expected_schema_version=expected_schema_version,
        quick_check=quick_check,
        integrity_check=integrity_check,
    )


def _temp_cleanup_note(temp: Path) -> str:
    """Reclaim a failed write's temporary file, naming it if it could not be removed.

    Returns an empty string when the temporary is confirmed gone and a
    ``"; <diagnostic>"`` fragment naming the surviving path otherwise, so a
    cleanup failure is reported rather than hidden.
    """
    leftover = _cleanup_recovery_copy(temp)
    return f"; {leftover}" if leftover else ""


def write_backup_metadata(
    backup_path: "str | Path",
    metadata: BackupMetadata,
    *,
    durable: bool = False,
    no_overwrite: bool = False,
) -> Path:
    """Serialize, durably flush, atomically publish and re-verify the sidecar JSON.

    The metadata sidecar is not optional: a published ``.db`` is only discoverable
    through :func:`list_verified_backups` when its sidecar parses with ``verified``
    true, so a backup whose metadata never lands durably is not a usable backup.

    The JSON is written to a temporary file *in the same directory* as its final
    destination. The userspace buffer is flushed and the handle closed, and only
    then is the strict
    :func:`_fsync_file` helper used to confirm the bytes reached disk. Only after
    a successful flush is the file renamed onto the final path, and the result is
    read back and checked to confirm it parses and describes this backup. Every
    failure - serialization, write, flush, replacement or the read-back check -
    raises :class:`BackupError` naming the metadata path and the failed operation
    and chaining the original OS exception, so metadata durability is never
    reported merely because ``write()`` returned successfully. The temporary file
    is reclaimed on failure (and the surviving path reported if it cannot be), so
    no untracked partial metadata is left behind.

    With ``no_overwrite=True``, Windows uses a same-volume ``MoveFileExW`` rename
    with ``MOVEFILE_WRITE_THROUGH`` and without replacement or copy flags;
    publication fails if the destination already exists. This protected route
    fails closed on other platforms. Otherwise the historical replace behavior
    is preserved, including for ordinary backup callers.

    Durability limitation: file flushing and Windows write-through publication
    request OS-level persistence, but do not establish power-loss guarantees for
    hardware/controller caches. No parent-directory flush is performed.
    """
    backup_path = Path(backup_path)
    meta_path = backup_metadata_path(backup_path)
    temp = meta_path.with_name(f"{meta_path.name}.partial-{uuid.uuid4().hex}")

    try:
        payload = json.dumps(asdict(metadata), indent=2, sort_keys=True)
    except Exception as exc:
        # ``json.dumps`` fails for an unserializable value (``TypeError`` /
        # ``ValueError``) but can also fail under resource pressure
        # (``MemoryError``) or for another ordinary serialization fault. All are
        # application failures that must still surface as a structured
        # ``BackupError`` naming the metadata destination and the failed
        # operation (with the original exception chained). ``Exception`` is the
        # boundary for ordinary failures: it deliberately excludes
        # process-control exceptions (``KeyboardInterrupt`` / ``SystemExit``),
        # which are not swallowed. The failing data is not serialized again.
        raise BackupError(
            f"cannot serialize backup metadata {meta_path}: {exc}"
        ) from exc

    try:
        handle = open(temp, "w", encoding="utf-8")
        try:
            handle.write(payload)
            handle.flush()
        finally:
            handle.close()
    except OSError as exc:
        raise BackupError(
            f"cannot write backup metadata {meta_path}: "
            f"{_os_error_detail(exc)}{_temp_cleanup_note(temp)}"
        ) from exc

    try:
        _fsync_file(temp)
    except BackupError as exc:
        raise BackupError(
            f"cannot flush backup metadata {meta_path}: {exc}{_temp_cleanup_note(temp)}"
        ) from (exc.__cause__ if exc.__cause__ is not None else exc)

    try:
        if no_overwrite:
            if not durable:
                raise BackupError(
                    "no-overwrite metadata publication requires durable publication"
                )
            _durable_publish_new(temp, meta_path)
        elif durable:
            _durable_replace(temp, meta_path)
        else:
            os.replace(temp, meta_path)
    except BackupError as exc:
        raise BackupError(
            f"cannot publish backup metadata {meta_path}: "
            f"{exc}{_temp_cleanup_note(temp)}"
        ) from exc
    except OSError as exc:
        raise BackupError(
            f"cannot publish backup metadata {meta_path}: "
            f"{_os_error_detail(exc)}{_temp_cleanup_note(temp)}"
        ) from exc

    published = read_backup_metadata(backup_path)
    if published is None:
        raise BackupError(
            f"published backup metadata {meta_path} could not be read back and parsed"
        )
    if (
        published.path != metadata.path
        or not published.verified
        or published.size_bytes != metadata.size_bytes
    ):
        raise BackupError(
            f"published backup metadata at {meta_path} does not describe the backup "
            f"at {metadata.path}"
        )
    return meta_path


def read_backup_metadata(backup_path: "str | Path") -> BackupMetadata | None:
    """Read a backup's sidecar metadata, or ``None`` if it is absent/invalid.

    The JSON is validated *strictly by type*: every field is accepted only when
    its actual JSON type matches the field's declared type, so a malformed
    record can never be coerced into a believable one.

    * ``path`` / ``operation`` / ``created_at`` / ``integrity_check`` must be JSON
      strings (``isinstance(value, str)``).
    * ``size_bytes`` / ``schema_version`` must be JSON integers by *exact* type
      (``type(value) is int``): a numeric string, a floating-point value and a
      boolean are all rejected - ``bool`` is a subclass of ``int`` in Python, so
      it is refused explicitly.
    * ``verified`` must be a JSON boolean by *exact* type
      (``type(value) is bool``): the strings ``"false"`` / ``"0"``, which are
      truthy, are rejected rather than read as ``True``.

    A missing or wrong-typed field makes the whole record invalid, and an invalid
    record yields ``None`` - the same signal used for absent or unreadable
    metadata - so a strict caller (the publication read-back and the verified
    listing) refuses it instead of trusting coerced values.
    """
    meta_path = backup_metadata_path(backup_path)
    if not meta_path.exists():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    path = data.get("path")
    operation = data.get("operation")
    created_at = data.get("created_at")
    size_bytes = data.get("size_bytes")
    schema_version = data.get("schema_version")
    integrity_check = data.get("integrity_check")
    verified = data.get("verified")

    if not isinstance(path, str):
        return None
    if not isinstance(operation, str):
        return None
    if not isinstance(created_at, str):
        return None
    if isinstance(size_bytes, bool) or type(size_bytes) is not int:
        return None
    if isinstance(schema_version, bool) or type(schema_version) is not int:
        return None
    if not isinstance(integrity_check, str):
        return None
    if type(verified) is not bool:
        return None

    return BackupMetadata(
        path=path,
        operation=operation,
        created_at=created_at,
        size_bytes=size_bytes,
        schema_version=schema_version,
        integrity_check=integrity_check,
        verified=verified,
    )


def _schema_version_of(path: "str | Path") -> int:
    connection = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #

def _verify_required_schema(
    connection: sqlite3.Connection, required_schema: RequiredSchema
) -> None:
    """Fail unless ``connection`` structurally satisfies ``required_schema``.

    Each essential table must exist and contain every listed column - a missing
    table, a renamed/lost column or a same-named but structurally different
    table is refused - while extra columns are ignored. When a
    ``maintenance_version`` is required the ``migration_maintenance`` singleton
    row must be present with that ``target_version``; this catches a database
    that has the right tables but has lost the durable migration metadata the
    schema version claims to carry.
    """
    for table, columns in required_schema.tables.items():
        present = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if present is None:
            raise BackupError(f"backup is missing required table: {table}")
        actual = {
            row[1]
            for row in connection.execute(f'PRAGMA table_info("{table}")').fetchall()
        }
        missing = [column for column in columns if column not in actual]
        if missing:
            raise BackupError(
                f"backup table {table} is missing required columns: {missing}"
            )
    if required_schema.maintenance_version is not None:
        rows = connection.execute(
            "SELECT id, target_version FROM migration_maintenance"
        ).fetchall()
        if len(rows) != 1:
            raise BackupError(
                "backup migration_maintenance must hold exactly one row, "
                f"found {len(rows)}"
            )
        singleton_id, target_version = int(rows[0][0]), int(rows[0][1])
        if singleton_id != 1:
            raise BackupError(
                "backup migration_maintenance singleton id must be 1, "
                f"found {singleton_id}"
            )
        if target_version != required_schema.maintenance_version:
            raise BackupError(
                "backup migration_maintenance target_version must be "
                f"{required_schema.maintenance_version}, found {target_version}"
            )


def verify_backup(
    path: "str | Path",
    *,
    expected_schema_version: int | None = None,
    required_schema: RequiredSchema | None = None,
    expected_counts: Mapping[str, int] | None = None,
    samples: Sequence[tuple[str, Sequence[tuple]]] | None = None,
    quick_check: bool = False,
    integrity_check: bool = False,
) -> VerificationReport:
    """Verify a backup's schema version, structural schema, counts and samples.

    ``required_schema`` additionally validates the essential Atomic Lab tables
    and their columns (and, when required, the ``migration_maintenance``
    singleton metadata), so a database that merely *looks* current - a foreign
    SQLite file that happens to report the same ``user_version``, or a v13 file
    whose tables were truncated - is rejected rather than restored.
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
        if required_schema is not None:
            _verify_required_schema(connection, required_schema)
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
# Rollback snapshots and recovery sets (ALPHA-04)
# --------------------------------------------------------------------------- #

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_rollback_snapshot(
    source_path: "str | Path", snapshot_path: "str | Path"
) -> None:
    """Write a self-contained Online Backup API snapshot of ``source_path``.

    A raw file copy of a *live* WAL database's main file silently misses every
    committed transaction still resident in its ``-wal`` sidecar. This uses
    SQLite's Online Backup API instead, so those committed transactions are
    captured, and then consolidates the result (WAL checkpointed, switched to
    rollback-journal mode) into one file so a later :func:`os.replace` publishes
    the whole database and never orphans a sidecar.
    """
    source_path = Path(source_path)
    snapshot_path = Path(snapshot_path)
    try:
        source = sqlite3.connect(str(source_path))
    except sqlite3.Error as exc:
        raise BackupError(
            f"cannot open {source_path} for a rollback snapshot: {exc}"
        ) from exc
    try:
        destination = sqlite3.connect(str(snapshot_path))
        try:
            source.backup(destination)
            destination.commit()
        finally:
            destination.close()
    except sqlite3.Error as exc:
        raise BackupError(f"rollback snapshot of {source_path} failed: {exc}") from exc
    finally:
        source.close()
    _consolidate_snapshot(snapshot_path)


def _verify_snapshot(
    snapshot_path: Path,
    expected_version: int | None = None,
    required_schema: RequiredSchema | None = None,
) -> int:
    """Prove a rollback snapshot is an intact database of a compatible schema.

    Runs SQLite's ``integrity_check`` and, when ``expected_version`` is given,
    requires the snapshot's ``user_version`` to match the target it was taken
    from. When ``required_schema`` is given the *whole* required structure is
    validated through :func:`_verify_required_schema` - every essential table
    with its required columns and the ``migration_maintenance`` singleton
    metadata - so a snapshot that merely reports a matching ``user_version`` but
    is structurally incompatible is never reported as a verified recovery.
    """
    snapshot_path = Path(snapshot_path)
    uri = f"{snapshot_path.resolve().as_uri()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise BackupError(
            f"rollback snapshot is not a valid database: {snapshot_path} ({exc})"
        ) from exc
    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if expected_version is not None and version != expected_version:
            raise BackupError(
                "rollback snapshot schema version "
                f"{version} != current target {expected_version}"
            )
        if required_schema is not None:
            _verify_required_schema(connection, required_schema)
        status = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        if status != "ok":
            raise BackupError(f"rollback snapshot integrity_check failed: {status}")
        return version
    except sqlite3.DatabaseError as exc:
        raise BackupError(
            f"rollback snapshot is not a valid database: {snapshot_path} ({exc})"
        ) from exc
    finally:
        connection.close()


@dataclass
class _RecoveryArtifact:
    """One registered source/destination pair, tracked through preservation.

    ``role`` is ``"snapshot-candidate"`` (a failed ``.pre-restore-`` candidate)
    or ``"target"`` (the original database being replaced). ``operation`` is
    ``"move"`` (an atomic :func:`os.replace` of a candidate artifact, whose
    original path is then free) or ``"copy"`` (a :func:`shutil.copyfile` of a
    target artifact, whose original is kept). ``source`` is the original path
    and ``recovery`` the intended recovery destination; both are registered up
    front, before any inspection, so the complete path set is fixed before any
    filesystem call.

    ``state`` starts ``"not-inspected"`` (registered, not yet observed), becomes
    ``"present"`` / ``"absent"`` / ``"inspection-failed"`` once the source is
    inspected, and then tracks the operation (``"preserved"`` /
    ``"replace-failed"`` / ``"moved-unhashed"`` / ``"failed"`` / ``"removed"``).
    ``size`` is the inspected size (``None`` while unknown); ``sha256`` is
    filled in only once the artifact has been preserved. ``error`` names the OS
    or inspection failure and ``cause`` keeps the underlying exception (so a
    raised diagnostic can chain to it). An artifact that could not be hashed is
    never marked ``"preserved"``.
    """

    role: str
    operation: str
    source: Path
    recovery: Path
    size: int | None = None
    sha256: str | None = None
    state: str = "not-inspected"
    error: str | None = None
    cause: BaseException | None = None


def _inspect_artifact_size(path: Path) -> int | None:
    """``path``'s size, or ``None`` when it is confirmed absent.

    A confirmed :class:`FileNotFoundError` means the file genuinely does not
    exist; any *other* inspection failure - a ``PermissionError``, a Windows
    sharing violation, a broken metadata read - raises :class:`BackupError`
    naming the exact path and the OS error. The distinction is deliberate: an
    uninspectable candidate must never be folded into "absent" and silently
    dropped from the recovery manifest.
    """
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BackupError(
            f"cannot inspect recovery candidate {path}: {_os_error_detail(exc)}"
        ) from exc


def _register_artifacts(
    pairs: Iterable[tuple[str, Path, Path]], operation: str
) -> list[_RecoveryArtifact]:
    """Register every ``(role, source, destination)`` pair, touching nothing.

    Registration is deliberately separated from inspection. The complete set of
    intended source *and* destination paths is fixed here - before any ``stat``
    and before any move or copy runs - so no later inspection or preservation
    failure can shrink the set of paths the recovery diagnostic must account
    for. Every artifact starts ``"not-inspected"``.
    """
    return [
        _RecoveryArtifact(role, operation, source, recovery)
        for role, source, recovery in pairs
    ]


def _observe_artifacts(
    artifacts: Sequence[_RecoveryArtifact],
) -> list[_RecoveryArtifact]:
    """Observe every registered source, never stopping at the first failure.

    Each artifact is inspected independently (see :func:`_inspect_artifact_size`)
    and its state set to ``"present"`` / ``"absent"`` / ``"inspection-failed"``.
    An inspection failure on one artifact is recorded on that artifact (with its
    underlying exception kept on ``cause``) and does *not* prevent the remaining
    artifacts from being inspected, so a single unreadable path can never hide
    the rest of the inventory. The confirmed-present artifacts - the only ones
    worth preserving - are returned; absent and uninspectable paths stay in the
    caller's full inventory so they are still reported.
    """
    present: list[_RecoveryArtifact] = []
    for artifact in artifacts:
        try:
            size = _inspect_artifact_size(artifact.source)
        except BackupError as exc:
            artifact.state = "inspection-failed"
            artifact.error = str(exc)
            artifact.cause = exc.__cause__
            continue
        if size is None:
            artifact.state = "absent"
            continue
        artifact.size = size
        artifact.state = "present"
        present.append(artifact)
    return present


def _inspect_path_state(path: Path) -> tuple[str, int | None, str | None]:
    """Observe ``path``'s actual state, never inferring it from an operation.

    Returns ``(state, size, detail)``:

    * ``("present", size, None)`` - a successful ``stat``: confirmed present.
    * ``("absent", None, None)`` - a confirmed :class:`FileNotFoundError`.
    * ``("inspection-failed", None, detail)`` - any other ``OSError``: the path
      cannot be inspected, so its presence is *unknown* and it must never be
      reported as absent.
    """
    try:
        stat_result = path.stat()
    except FileNotFoundError:
        return "absent", None, None
    except OSError as exc:
        return "inspection-failed", None, _os_error_detail(exc)
    return "present", stat_result.st_size, None


def _render_state(state: str, size: int | None, detail: str | None) -> str:
    """Render one observed path state as a one-line phrase.

    ``present`` carries the inspected size, ``absent`` is a confirmed
    :class:`FileNotFoundError`, ``inspection-failed`` any other error, and
    ``not-inspected`` a known path whose inspection could not be attempted (with
    the ``detail`` explaining why). None of these is ever inferred from an
    earlier operation.
    """
    if state == "present":
        return f"present (size={size})"
    if state == "absent":
        return "absent"
    if state == "not-inspected":
        return f"not inspected ({detail})"
    return f"inspection failed ({detail})"


def _render_path_state(path: Path) -> str:
    """A one-line observed state for ``path`` (present / absent / unreadable)."""
    return _render_state(*_inspect_path_state(path))


def _artifact_history(artifact: _RecoveryArtifact) -> str:
    """The artifact's operation result as *history*, never proof of location."""
    state = artifact.state
    if state == "preserved":
        return (
            f"previous operation {artifact.operation} reported success "
            f"(preserved at {artifact.recovery})"
        )
    if state == "moved-unhashed":
        return (
            f"previous operation {artifact.operation} reported moved to "
            f"{artifact.recovery} but not hashed ({artifact.error})"
        )
    if state == "removed":
        return (
            f"previous operation {artifact.operation} reported success; the "
            f"recovery copy at {artifact.recovery} was removed"
        )
    if state == "present" or state == "not-inspected":
        return f"operation {artifact.operation} not attempted"
    if state == "absent":
        return (
            f"source confirmed absent; operation {artifact.operation} "
            "not attempted"
        )
    if state == "inspection-failed":
        return f"source not inspected ({artifact.error})"
    return f"previous operation {artifact.operation} reported: {artifact.error}"


def _artifact_location(
    artifact: _RecoveryArtifact, source_state: str, destination_state: str
) -> str:
    """Where the artifact's bytes are *now*, from fresh source/destination stats.

    Never derived from the operation result: an inspection failure on either
    path makes the location explicitly unconfirmed, and a move that reported
    success but whose destination cannot be read is *not* reported as present at
    the destination.
    """
    if source_state == "inspection-failed" or destination_state == "inspection-failed":
        return "not confirmed (a source or destination path could not be inspected)"
    if destination_state == "present" and source_state == "present":
        return "present at both the source and the destination"
    if destination_state == "present":
        return f"confirmed at {artifact.recovery}"
    if source_state == "present":
        return f"confirmed at {artifact.source}"
    return "not observed at the source or the destination"


def _artifact_status(artifact: _RecoveryArtifact) -> str:
    """Observe a tracked artifact's source *and* destination, in every state.

    A fresh ``stat`` of both the original source and the intended recovery
    destination is always taken - for a preserved artifact, a moved-but-unhashed
    one, one whose operation was never attempted, and one whose operation failed
    alike - and the two observations are recorded independently, so the
    operation's reported result is kept only as history and never used to infer
    where the file now is. An inspection failure on one path never prevents the
    other from being inspected, and an uncertain location is reported as such.
    """
    source_state, source_size, source_detail = _inspect_path_state(artifact.source)
    destination_state, destination_size, destination_detail = _inspect_path_state(
        artifact.recovery
    )
    return "; ".join(
        (
            f"source {artifact.source}: "
            f"{_render_state(source_state, source_size, source_detail)}",
            f"destination {artifact.recovery}: "
            f"{_render_state(destination_state, destination_size, destination_detail)}",
            _artifact_history(artifact),
            "current location: "
            f"{_artifact_location(artifact, source_state, destination_state)}",
        )
    )


def _failure_inventory(
    headline: str,
    *,
    operation: str,
    error: BaseException | None,
    candidate_artifacts: Sequence[_RecoveryArtifact],
    target_artifacts: Sequence[_RecoveryArtifact],
    manifest_path: Path | None = None,
    extra: Sequence[str] = (),
) -> str:
    """A complete, observed account of every recovery artifact after a failure.

    Every registered candidate and target source and every intended destination
    is inspected *now* and reported as confirmed present / confirmed absent /
    inspection failed (a known path whose inspection could not be attempted is
    reported as not inspected) - including artifacts whose operation was never
    attempted and artifacts processed before the failure. A separate inspection
    failures block names each uninspectable path with its inspection error, so a
    path is never omitted merely because its metadata could not be read. The
    failed operation, the underlying exception (with OS ``errno`` / ``WinError``
    where available) and the paths of everything already preserved are all
    included, so no pending artifact can silently disappear from the report and
    a complete recovery set is never falsely claimed. Plain text only - this
    must never itself fail.
    """
    if error is None:
        detail = "(no single underlying error captured)"
    elif isinstance(error, OSError):
        detail = _os_error_detail(error)
    else:
        detail = str(error)
    lines: list[str] = [
        headline,
        f"failed operation {operation}: {detail}",
    ]
    lines.extend(extra)
    if candidate_artifacts:
        lines.append("candidate artifact inventory:")
        lines.extend(
            f"snapshot-candidate {artifact.source}: {_artifact_status(artifact)}"
            for artifact in candidate_artifacts
        )
    if target_artifacts:
        lines.append("target artifact inventory:")
        lines.extend(
            f"target {artifact.source}: {_artifact_status(artifact)}"
            for artifact in target_artifacts
        )
    inspection_failures = [
        artifact
        for artifact in (*candidate_artifacts, *target_artifacts)
        if artifact.state == "inspection-failed"
    ]
    if inspection_failures:
        lines.append("inspection failures:")
        lines.extend(
            f"{artifact.source}: {artifact.error}"
            for artifact in inspection_failures
        )
    preserved = [
        artifact
        for artifact in (*candidate_artifacts, *target_artifacts)
        if artifact.state in {"preserved", "moved-unhashed"}
    ]
    if preserved:
        lines.append(
            "previously preserved artifacts: "
            + ", ".join(str(artifact.recovery) for artifact in preserved)
        )
    if manifest_path is not None:
        lines.append(
            f"intended manifest {manifest_path}: "
            f"{_render_path_state(manifest_path)}"
        )
    return "; ".join(lines)


def _cleanup_recovery_copy(path: Path) -> str | None:
    """Remove a recovery copy, returning a diagnostic if it could not be removed.

    Used on the failure path to reclaim a half-written or now-unwanted copy.
    Every existence check uses an explicit ``stat`` (never :meth:`Path.exists`,
    which can hide an ``OSError`` as a false "absent" on Python 3.13+): absence
    is *confirmed* before and after the delete, a removal that silently leaves
    the file behind returns a diagnostic naming the exact path, and an
    uninspectable path is reported by name rather than being treated as removed.
    """
    try:
        if _confirmed_absent(path):
            return None
    except BackupError as exc:
        return f"{path} could not be inspected for removal: {exc}"
    try:
        path.unlink()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"{path} could not be removed: {_os_error_detail(exc)}"
    try:
        if _confirmed_absent(path):
            return None
    except BackupError as exc:
        return f"{path} could not be inspected after removal: {exc}"
    return f"{path} is still present after a removal attempt"


def _preserve_raw_recovery(
    target_path: Path, token: str, *, candidate: Path | None = None
) -> RestoreRecovery:
    """Preserve a corrupt/unreadable target and any failed snapshot candidate.

    Two kinds of file are preserved, as unverified *raw* recovery copies:

    * the original target's main database file plus any surviving ``-wal`` /
      ``-journal`` / ``-shm`` sidecar, taken with :func:`shutil.copyfile` (the
      originals are left untouched);
    * an optional *failed snapshot candidate* (``candidate``) - the
      ``.pre-restore-`` snapshot whose consolidation / self-contained
      verification failed - together with every sidecar it left behind.

    Every relevant candidate and target artifact is inventoried (``stat``) up
    front, so the complete set of source and destination paths is known before
    anything is moved or copied. The candidate is *moved* (``os.replace``) to a
    clear, unique recovery name rather than copied, so the failed
    ``.pre-restore-`` file never lingers to be mistaken for a verified snapshot
    and no partially preserved candidate file can exist. Each move is tracked
    individually - a sequence of moves is never assumed to be atomic as a group
    - so a failure on one leaves every artifact accounted for. The target's own
    files are copied with the originals kept. None of these files is ever a
    verified rollback snapshot. Every artifact's role, operation, original path,
    recovery path, size, SHA-256 and a ``verified: false`` status are written to
    one manifest beside the copies.

    Raises :class:`BackupError` (aborting the restore) if any candidate artifact
    cannot be inspected, moved or hashed, if a target copy cannot be written, or
    if the manifest cannot be published. On such a failure the exact location of
    every artifact is reported - already-moved candidate artifacts stay in place,
    a half-written target copy is removed only after its absence is verified (and
    its path reported if it survives) - and no partially preserved data is
    silently deleted. In every failure case raw recovery is *not* reported as
    established.

    The repository uses no SQLite ``ATTACH`` / multi-database transactions, so
    ``-journal`` can only ever be a single-database rollback journal; there is no
    super-journal artifact axis to preserve, and no wildcard copying is done -
    only the specific sidecars SQLite may leave beside the main file.
    """
    main = target_path.with_name(f"{target_path.name}.recovery-{token}")

    # 1. Register, then inspect. Every relevant candidate and target source -
    #    and every intended recovery destination - is *registered* first, before
    #    any filesystem call, so the set of paths the diagnostic must account for
    #    is fixed up front. Each registered source is then inspected
    #    independently: a confirmed-absent file is skipped, but an inspection
    #    failure (a PermissionError, a sharing violation, ...) is recorded on
    #    that artifact and never stops the remaining paths from being inspected.
    #    If any registered path cannot be inspected the state of the recovery set
    #    cannot be established, so the restore aborts before anything is touched
    #    - a target-only raw recovery is never attempted while a candidate
    #    artifact remains unaccounted for.
    candidate_pairs: list[tuple[str, Path, Path]] = []
    if candidate is not None:
        cand_main = target_path.with_name(
            f"{target_path.name}.failed-candidate-{token}"
        )
        candidate_pairs.append(("snapshot-candidate", candidate, cand_main))
        for sidecar in _snapshot_sidecars(candidate):
            suffix = sidecar.name[len(candidate.name):]
            candidate_pairs.append(
                ("snapshot-candidate", sidecar, Path(f"{cand_main}{suffix}"))
            )
    target_pairs: list[tuple[str, Path, Path]] = [("target", target_path, main)]
    for sidecar in _snapshot_sidecars(target_path):
        suffix = sidecar.name[len(target_path.name):]
        target_pairs.append(("target", sidecar, Path(f"{main}{suffix}")))

    candidate_artifacts = _register_artifacts(candidate_pairs, "move")
    target_artifacts = _register_artifacts(target_pairs, "copy")
    candidate_present = _observe_artifacts(candidate_artifacts)
    target_present = _observe_artifacts(target_artifacts)

    inspection_failures = [
        artifact
        for artifact in (*candidate_artifacts, *target_artifacts)
        if artifact.state == "inspection-failed"
    ]
    if inspection_failures:
        areas: list[str] = []
        if any(a.state == "inspection-failed" for a in candidate_artifacts):
            areas.append("failed snapshot candidate")
        if any(a.state == "inspection-failed" for a in target_artifacts):
            areas.append("original target")
        first = inspection_failures[0]
        raise BackupError(
            _failure_inventory(
                "cannot establish the state of every recovery artifact "
                f"({' and '.join(areas)}); aborting the restore, and no complete "
                "recovery set is claimed",
                operation="artifact inventory",
                error=first.error,
                candidate_artifacts=candidate_artifacts,
                target_artifacts=target_artifacts,
            )
        ) from first.cause

    # 2. Move every candidate artifact, one atomic ``os.replace`` at a time. A
    #    failure on one move does not stop the others: every accessible
    #    candidate artifact is still preserved, then the restore aborts with a
    #    complete inventory of where every candidate *and* target artifact
    #    actually is. An ``os.replace`` that raises may still have taken effect,
    #    so - for every failed or unattempted artifact - both the source and the
    #    destination are inspected when the inventory is built, never inferred
    #    from the operation's reported result.
    first_error: BaseException | None = None
    for artifact in candidate_present:
        try:
            os.replace(artifact.source, artifact.recovery)
        except OSError as exc:
            artifact.state = "replace-failed"
            artifact.error = _os_error_detail(exc)
            if first_error is None:
                first_error = exc
            continue
        try:
            artifact.size = artifact.recovery.stat().st_size
            artifact.sha256 = _sha256(artifact.recovery)
        except OSError as exc:
            artifact.state = "moved-unhashed"
            artifact.error = _os_error_detail(exc)
            if first_error is None:
                first_error = exc
            continue
        artifact.state = "preserved"
    if any(artifact.state != "preserved" for artifact in candidate_present):
        raise BackupError(
            _failure_inventory(
                "cannot account for every failed snapshot candidate; aborting "
                "the restore, and the failed candidate is not counted as "
                "verified recovery",
                operation="candidate move",
                error=first_error,
                candidate_artifacts=candidate_artifacts,
                target_artifacts=target_artifacts,
            )
        ) from first_error

    # 3. Copy the original target and its existing sidecars (originals kept).
    #    Each intended destination is registered before the copy runs; if a copy
    #    fails, the whole inventory is reported - the failed destination (which
    #    may be half-written) is inspected and cleaned up only after its absence
    #    is confirmed, every *unattempted* target artifact is still listed with
    #    its observed state, and any earlier preserved copy is reported if it
    #    survives.
    for artifact in target_present:
        try:
            copyfile(artifact.source, artifact.recovery)
            _fsync_file(artifact.recovery)
            artifact.size = artifact.recovery.stat().st_size
            artifact.sha256 = _sha256(artifact.recovery)
        except (OSError, BackupError) as exc:
            artifact.state = "failed"
            artifact.error = (
                _os_error_detail(exc) if isinstance(exc, OSError) else str(exc)
            )
            extra = [
                f"cannot preserve a recovery copy of {artifact.source} at "
                f"{artifact.recovery}: {artifact.error}"
            ]
            remnant = _cleanup_recovery_copy(artifact.recovery)
            if remnant is not None:
                extra.append(f"a partial recovery copy remains: {remnant}")
            for earlier in target_present:
                if earlier is artifact or earlier.state != "preserved":
                    continue
                leftover = _cleanup_recovery_copy(earlier.recovery)
                if leftover is not None:
                    extra.append(f"a recovery copy could not be removed: {leftover}")
                else:
                    earlier.state = "removed"
            moved = ", ".join(
                str(candidate.recovery)
                for candidate in candidate_present
                if candidate.state in {"preserved", "moved-unhashed"}
            )
            if moved:
                extra.append(f"failed candidate artifacts preserved at: {moved}")
            raise BackupError(
                _failure_inventory(
                    "cannot preserve a recovery copy of the original target; "
                    "aborting the restore",
                    operation=artifact.operation,
                    error=exc,
                    candidate_artifacts=candidate_artifacts,
                    target_artifacts=target_artifacts,
                    extra=extra,
                )
            ) from exc
        artifact.state = "preserved"

    # 4. Publish one manifest describing every preserved artifact. Serialization
    #    itself is inside the error boundary: a failure here (a ``TypeError``, a
    #    ``ValueError``, a ``MemoryError`` while encoding, or the write itself)
    #    happens *after* candidate moves and target copies, so it must account
    #    for every surviving artifact path - without a recursive serialization
    #    attempt - keep the recovery copies on disk and abort the restore.
    preserved = candidate_present + target_present
    manifest = target_path.with_name(f"{main.name}.manifest.json")
    payload = {
        "kind": "raw-recovery",
        "note": "raw recovery copies, not a verified rollback "
                "snapshot; rollback from them is not guaranteed",
        "artifacts": [
            {
                "role": artifact.role,
                "operation": artifact.operation,
                "status": artifact.state,
                "source": str(artifact.source),
                "copy": str(artifact.recovery),
                "intended": str(artifact.recovery),
                "size": artifact.size,
                "sha256": artifact.sha256,
                "verified": False,
            }
            for artifact in preserved
        ],
    }
    try:
        manifest_payload = json.dumps(payload, indent=2, sort_keys=True)
        manifest.write_text(manifest_payload, encoding="utf-8")
    except (TypeError, ValueError, MemoryError) as exc:
        raise BackupError(
            _failure_inventory(
                f"cannot serialize the raw recovery manifest {manifest} "
                "(JSON serialization failed); raw recovery is not established",
                operation="manifest serialization",
                error=exc,
                candidate_artifacts=candidate_artifacts,
                target_artifacts=target_artifacts,
                manifest_path=manifest,
            )
        ) from exc
    except OSError as exc:
        raise BackupError(
            _failure_inventory(
                f"cannot write the raw recovery manifest {manifest} "
                "(underlying error: the write failed); the recovery copies are "
                "preserved on disk; raw recovery is not established",
                operation="manifest write",
                error=exc,
                candidate_artifacts=candidate_artifacts,
                target_artifacts=target_artifacts,
                manifest_path=manifest,
            )
        ) from exc
    return RestoreRecovery(
        verified=False,
        artifacts=tuple(artifact.recovery for artifact in preserved),
        hashes={str(artifact.source): artifact.sha256 for artifact in preserved},
        manifest=manifest,
    )


def _snapshot_candidate_to_preserve(path: Path) -> Path | None:
    """The failed snapshot candidate worth preserving, or ``None`` when nothing
    was left behind.

    The candidate main file and *all three* possible sidecars (``-wal`` /
    ``-journal`` / ``-shm``) are inspected - each with :func:`_inspect_path_state`
    so a failure on one sidecar never stops the others from being inspected (the
    complete set of result states is what :func:`_preserve_raw_recovery`
    re-observes and reports). Any path that is confirmed *present* - even a
    zero-length main file beside a non-empty ``-wal``/``-journal`` - makes the
    candidate worth preserving, because a sidecar may still hold committed
    recovery data. A path whose inspection *failed* (a ``PermissionError``, a
    sharing violation, ...) is deliberately treated the same way: its presence
    is unproven, so the candidate must still be preserved and accounted for
    rather than silently dropped. Only when every candidate path is confirmed
    absent is the candidate truly not present.
    """
    present = False
    for artifact in (path, *_snapshot_sidecars(path)):
        state, _, _ = _inspect_path_state(artifact)
        if state in {"present", "inspection-failed"}:
            present = True
    return path if present else None


def _attach_snapshot_failure_context(
    error: BackupError, snapshot_error: BaseException
) -> None:
    """Attach the original snapshot failure to a preservation failure, as a note."""
    add_note = getattr(error, "add_note", None)
    if add_note is not None:
        add_note(
            "the rollback snapshot failed before recovery copies could be "
            f"preserved: {snapshot_error}"
        )


def _prepare_recovery(
    target_path: Path, token: str, required_schema: RequiredSchema | None = None
) -> RestoreRecovery:
    """Secure rollback protection for ``target_path`` before it is modified.

    A healthy target yields a consolidated, integrity- and schema-verified
    Online Backup API snapshot (:attr:`RestoreRecovery.verified`); when a
    ``required_schema`` is supplied the snapshot is validated against the *whole*
    required structure too, so a target that merely reports a matching
    ``user_version`` but is structurally incompatible is never accepted as a
    verified recovery. When a target cannot produce one - it is corrupt or
    unreadable, or the snapshot's consolidation / self-contained / schema
    verification fails - its main file and sidecars are preserved as raw
    recovery copies instead (never as a verified rollback snapshot); if even
    those cannot be written the restore is aborted rather than continued without
    a recovery path.

    A failed snapshot candidate is *never discarded*: the ``.pre-restore-`` file
    it produced (and any ``-wal`` / ``-journal`` / ``-shm`` sidecar it left) is
    preserved as an unverified recovery artifact and recorded in the raw-recovery
    manifest alongside the target's own copies. If the candidate cannot be
    inspected, preserved or hashed - or the manifest cannot be published - the
    restore is aborted and the original snapshot failure is preserved as a
    diagnostic on the raised error.
    """
    rollback = target_path.with_name(f"{target_path.name}.pre-restore-{token}")
    try:
        target_version = _schema_version_of(target_path)
        create_rollback_snapshot(target_path, rollback)
        _fsync_file(rollback)
        _verify_snapshot(rollback, target_version, required_schema)
    except (BackupError, sqlite3.DatabaseError) as snapshot_error:
        try:
            candidate = _snapshot_candidate_to_preserve(rollback)
            return _preserve_raw_recovery(target_path, token, candidate=candidate)
        except BackupError as preservation_error:
            _attach_snapshot_failure_context(preservation_error, snapshot_error)
            raise
    return RestoreRecovery(snapshot=rollback, verified=True, schema_version=target_version)


def _remove_required_sidecars(
    target_path: Path,
    *,
    removed: list[Path],
    expected_identities: Mapping[Path, _FileIdentity] | None = None,
) -> None:
    """Delete the target's stale ``-wal`` / ``-journal`` / ``-shm`` sidecars, fail-closed.

    Each sidecar that exists must be gone before a restored database may be
    published. ``-wal`` is attempted before ``-journal`` and ``-shm`` because the
    write-ahead log is the sidecar whose survival could silently lose committed
    data: a failure to remove it therefore leaves the previous target completely
    intact. A hot ``-journal`` is just as dangerous beside a replacement main
    file - it would be rolled back into it on the next open - so it is checked
    and removed too, never left behind. On the first sidecar that cannot be
    removed, a :class:`BackupError` carrying the operation, the exact sidecar
    path and the structured OS diagnostic (message, ``errno`` and ``WinError``
    where available) is raised - a ``PermissionError`` or a Windows sharing
    violation is never swallowed - so the caller aborts before publishing
    anything. Each sidecar actually removed is appended to ``removed`` so the
    caller can tell whether the previous target was altered.
    """
    for sidecar in _snapshot_sidecars(target_path):
        identity = _file_identity(sidecar)
        if identity is None:
            continue
        expected = (
            identity
            if expected_identities is None
            else expected_identities.get(sidecar)
        )
        if (
            expected is not None
            and sidecar.name.endswith("-shm")
            and _same_file_object(identity, expected)
        ):
            # SQLite may update the existing shared-memory object in place.
            # Bind deletion to its current metadata while retaining the original
            # inventory's file-object ownership.
            expected = identity
        identity_matches = expected is not None and (
            identity == expected
            or (
                sidecar.name.endswith("-shm")
                and _same_file_object(identity, expected)
            )
        )
        if not identity_matches:
            raise BackupError(
                f"sidecar {sidecar} changed identity before cleanup; "
                "refusing to remove it"
            )
        observed = _file_identity(sidecar)
        if observed is None or not (
            observed == expected
            or (
                sidecar.name.endswith("-shm")
                and expected is not None
                and _same_file_object(observed, expected)
            )
        ):
            raise BackupError(
                f"sidecar {sidecar} changed identity during cleanup; "
                "refusing to remove it"
            )
        disposition_succeeded = False
        try:
            disposition_succeeded = _unlink_by_identity(sidecar, expected)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise BackupError(
                _describe_os_error("sidecar cleanup", sidecar, exc)
            ) from exc
        except _IdentityDeletionError as exc:
            if exc.disposition_succeeded:
                removed.append(sidecar)
            raise BackupError(
                f"rollback sidecar cleanup failed for {sidecar}: {exc}"
            ) from exc
        except BackupError as exc:
            raise BackupError(
                f"rollback sidecar cleanup refused for {sidecar}: {exc}"
            ) from exc
        if disposition_succeeded:
            removed.append(sidecar)
        if _file_identity(sidecar) is not None:
            raise BackupError(
                f"required sidecar {sidecar} is still present after a removal "
                "attempt; refusing to publish the restored database"
            )
        if not disposition_succeeded:
            removed.append(sidecar)
    for sidecar in _snapshot_sidecars(target_path):
        if _file_identity(sidecar) is not None:
            raise BackupError(
                f"required sidecar {sidecar} appeared during cleanup; "
                "refusing to publish the restored database"
            )


def _os_error_detail(exc: OSError) -> str:
    """Format an OS error with its message, ``errno`` and ``WinError`` where present."""
    detail = str(exc)
    errno = getattr(exc, "errno", None)
    winerror = getattr(exc, "winerror", None)
    if errno is not None:
        detail = f"{detail} (errno={errno})"
    if winerror is not None:
        detail = f"{detail} (WinError={winerror})"
    return detail


def _describe_os_error(operation: str, path: Path, exc: OSError) -> str:
    """A rollback diagnostic naming the operation, path, OS error, errno and WinError."""
    return f"rollback {operation} failed for {path}: {_os_error_detail(exc)}"


@dataclass(frozen=True)
class RollbackOutcome:
    """Structured result of trying to reinstate the previous target.

    ``attempted`` is true when a verified snapshot existed and a rollback was
    tried; ``repaired`` is true only when the previous database was reinstated
    *and* re-verified. ``snapshot`` is the preserved verified snapshot and
    ``diagnostics`` carries the ordered, actionable failure detail (failed
    operation, affected path, OS error, errno, WinError) for the caller to
    attach to the original restore error. A failed rollback is never represented
    as success.
    """

    attempted: bool = False
    repaired: bool = False
    snapshot: Path | None = None
    diagnostics: tuple[str, ...] = ()


def _restore_previous_target(
    target_path: Path,
    recovery: RestoreRecovery | None,
    required_schema: RequiredSchema | None = None,
    *,
    expected_target_identity: _FileIdentity | None = None,
    sidecar_identities: Mapping[Path, _FileIdentity] | None = None,
) -> RollbackOutcome:
    """Reinstate the previous target from its verified snapshot; never consume it.

    The verified snapshot is treated as immutable: the target is reinstated from
    a *separate* staging copy, so if any step fails the original snapshot is
    still on disk and its location is reported. The order is:

    1. copy the verified snapshot to a fresh staging file beside the target;
    2. flush and verify the staging copy (against the complete ``required_schema``)
       *before* anything is published;
    3. strictly remove the target's stale ``-wal`` / ``-journal`` / ``-shm``
       sidecars (a leftover would be replayed into a reinstated file on open);
    4. re-check that no sidecar appeared immediately before publication;
    5. publish the staging copy with :func:`os.replace`, then check again;
    6. verify the published target and sidecar-free state before acceptance.

    The published database is re-verified, but this function cannot hold an
    operating-system lock on the sidecar namespace against arbitrary filesystem
    writers. Therefore it never reports ``repaired=True``: the caller must retain
    the verified snapshot rather than treating path scans as an atomic exclusion
    guarantee. A raw recovery set (``verified is False``) is never used: a
    rollback from raw copies is not a guarantee. Every failure or withheld
    acceptance is returned as an ordered diagnostic naming the operation, the
    path and the OS error (with ``errno`` / ``WinError`` where available).
    The production caller holds the maintenance lease and cross-process mutex
    across this sequence, which excludes cooperating application writers only.
    """
    if recovery is None or not recovery.verified or recovery.snapshot is None:
        return RollbackOutcome()
    snapshot = recovery.snapshot
    expected_version = recovery.schema_version
    if not snapshot.exists():
        return RollbackOutcome(
            attempted=True,
            snapshot=snapshot,
            diagnostics=(
                "rollback could not run: the verified rollback snapshot "
                f"{snapshot} is no longer present",
            ),
        )
    diagnostics: list[str] = []
    staging = target_path.with_name(f"{target_path.name}.rollback-{uuid.uuid4().hex}")
    staging_identity: _FileIdentity | None = None
    staging_created = False
    staging_descriptor: int | None = None

    def target_identity_problem() -> str | None:
        if expected_target_identity is None:
            return None
        try:
            current = _file_identity(target_path)
        except BackupError as exc:
            return f"rollback cannot inspect the current target identity: {exc}"
        if current != expected_target_identity:
            return (
                f"rollback refused to replace {target_path}: its identity changed "
                "after this restore began"
            )
        return None

    problem = target_identity_problem()
    if problem is not None:
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=(problem,)
        )
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        try:
            staging_descriptor = os.open(staging, flags, 0o600)
        except FileExistsError as exc:
            raise BackupError(
                f"rollback staging path already exists; refusing to overwrite {staging}"
            ) from exc
        staging_created = True
        staging_identity = _identity_from_stat(os.fstat(staging_descriptor))
        created_identity = staging_identity
        try:
            if os.name == "nt":
                # The open CRT handle denies delete-sharing while copyfile opens
                # the path, preventing a Windows pathname swap during the copy.
                copyfile(snapshot, staging)
            else:
                _copy_file_to_open_descriptor(snapshot, staging_descriptor)
        except OSError:
            try:
                copied_identity = _identity_from_stat(os.fstat(staging_descriptor))
                staging_identity = (
                    copied_identity
                    if _same_file_object(created_identity, copied_identity)
                    else None
                )
            except OSError:
                staging_identity = None
            raise
        copied_identity = _identity_from_stat(os.fstat(staging_descriptor))
        if not _same_file_object(created_identity, copied_identity):
            raise BackupError(
                f"rollback staging object changed while copying {staging}"
            )
        staging_identity = copied_identity
        if _file_identity(staging) != staging_identity:
            raise BackupError(
                f"rollback staging path no longer names its exclusively created "
                f"file: {staging}"
            )
        _fsync_file(staging)
        staging_identity = _identity_from_stat(os.fstat(staging_descriptor))
        if _file_identity(staging) != staging_identity:
            raise BackupError(
                f"rollback staging path changed before verification: {staging}"
            )
        descriptor = staging_descriptor
        staging_descriptor = None
        os.close(descriptor)
        _verify_snapshot(staging, expected_version, required_schema)
        if _file_identity(staging) != staging_identity:
            raise BackupError(
                f"rollback staging identity changed after verification: {staging}"
            )
    except (OSError, BackupError) as exc:
        close_diagnostic = None
        if staging_descriptor is not None:
            descriptor = staging_descriptor
            staging_descriptor = None
            try:
                os.close(descriptor)
            except OSError as close_exc:
                close_diagnostic = (
                    f"could not close rollback staging handle: "
                    f"{_os_error_detail(close_exc)}"
                )
        cleanup = (
            _cleanup_owned_file(staging, staging_identity) if staging_created else None
        )
        if isinstance(exc, OSError):
            diagnostic = _describe_os_error(
                "staging copy of the verified snapshot", staging, exc
            )
        else:
            diagnostic = (
                "rollback aborted before publishing: the staging copy of the "
                f"verified snapshot did not verify: {exc}"
            )
        if cleanup is not None:
            diagnostic = f"{diagnostic}; staging cleanup: {cleanup}"
        if close_diagnostic is not None:
            diagnostic = f"{diagnostic}; {close_diagnostic}"
        diagnostics.append(diagnostic)
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=tuple(diagnostics)
        )
    problem = target_identity_problem()
    if problem is not None:
        cleanup = _cleanup_owned_file(staging, staging_identity)
        if cleanup is not None:
            problem = f"{problem}; staging cleanup: {cleanup}"
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=(problem,)
        )
    try:
        _remove_required_sidecars(
            target_path,
            removed=[],
            expected_identities=sidecar_identities,
        )
    except BackupError as exc:
        cleanup = _cleanup_owned_file(staging, staging_identity)
        diagnostic = f"rollback aborted before publishing: {exc}"
        if cleanup is not None:
            diagnostic = f"{diagnostic}; staging cleanup: {cleanup}"
        diagnostics.append(diagnostic)
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=tuple(diagnostics)
        )
    try:
        _assert_sidecars_absent(
            target_path, stage="after rollback cleanup and before publication"
        )
    except BackupError as exc:
        cleanup = _cleanup_owned_file(staging, staging_identity)
        diagnostic = f"rollback aborted before publishing: {exc}"
        if cleanup is not None:
            diagnostic = f"{diagnostic}; staging cleanup: {cleanup}"
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=(diagnostic,)
        )
    problem = target_identity_problem()
    if problem is not None:
        cleanup = _cleanup_owned_file(staging, staging_identity)
        if cleanup is not None:
            problem = f"{problem}; staging cleanup: {cleanup}"
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=(problem,)
        )
    try:
        os.replace(staging, target_path)
    except OSError as exc:
        cleanup = _cleanup_owned_file(staging, staging_identity)
        diagnostic = _describe_os_error(
            "publication of the staging copy", target_path, exc
        )
        if cleanup is not None:
            diagnostic = f"{diagnostic}; staging cleanup: {cleanup}"
        diagnostics.append(diagnostic)
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=tuple(diagnostics)
        )

    def published_identity_problem(stage: str) -> str | None:
        try:
            published_identity = _file_identity(target_path)
        except BackupError as exc:
            return (
                f"rollback could not verify the published target identity {stage}: "
                f"{exc}; the verified rollback snapshot is preserved at {snapshot}"
            )
        if published_identity != staging_identity:
            return (
                f"rollback published target {target_path} does not match the "
                f"verified staging database {stage}; refusing to report repair and "
                f"preserving the verified rollback snapshot at {snapshot}"
            )
        return None

    identity_problem = published_identity_problem("immediately after publication")
    if identity_problem is not None:
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=(identity_problem,)
        )
    try:
        _assert_sidecars_absent(
            target_path, stage="during rollback publication"
        )
    except BackupError as exc:
        return RollbackOutcome(
            attempted=True,
            snapshot=snapshot,
            diagnostics=(
                f"rollback publication left an unresolved sidecar state: {exc}; "
                f"the verified rollback snapshot is preserved at {snapshot}",
            ),
        )
    try:
        _verify_snapshot(target_path, expected_version, required_schema)
    except BackupError as exc:
        diagnostics.append(
            f"rollback publication to {target_path} succeeded but re-verifying the "
            f"published target failed: {exc}; the verified rollback snapshot is "
            f"preserved at {snapshot}"
        )
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=tuple(diagnostics)
        )
    identity_problem = published_identity_problem("after verification")
    if identity_problem is not None:
        return RollbackOutcome(
            attempted=True, snapshot=snapshot, diagnostics=(identity_problem,)
        )
    try:
        _assert_sidecars_absent(
            target_path, stage="after rollback verification and before acceptance"
        )
    except BackupError as exc:
        return RollbackOutcome(
            attempted=True,
            snapshot=snapshot,
            diagnostics=(
                f"rollback verification left an unresolved sidecar state: {exc}; "
                f"the verified rollback snapshot is preserved at {snapshot}",
            ),
        )
    return RollbackOutcome(
        attempted=True,
        snapshot=snapshot,
        diagnostics=(
            "rollback database contents were re-verified, but repair acceptance "
            "was withheld because arbitrary filesystem writers are not excluded "
            "from introducing target sidecars; the verified recovery snapshot "
            f"must be retained at {snapshot}",
        ),
    )


def _discard_recovery(recovery: RestoreRecovery | None) -> None:
    """Remove rollback/recovery artifacts once they are no longer needed."""
    if recovery is None:
        return
    if recovery.snapshot is not None:
        _discard_snapshot(recovery.snapshot)
    for artifact in recovery.artifacts:
        _safe_unlink(artifact)
    if recovery.manifest is not None:
        _safe_unlink(recovery.manifest)


def _recovery_notes(
    recovery: RestoreRecovery | None,
    *,
    replaced: bool,
    sidecar_removed: bool,
    repaired: bool,
    diagnostics: Sequence[str] = (),
) -> list[str]:
    """Diagnostic notes describing the previous target's state after a failure."""
    if recovery is None:
        return []
    notes: list[str] = []
    if recovery.verified:
        if repaired:
            notes.append(
                "the previous database was reinstated from a verified rollback "
                "snapshot and re-verified"
            )
        elif any(
            "repair acceptance was withheld" in diagnostic
            for diagnostic in diagnostics
        ):
            notes.append(
                "the previous database contents were re-verified, but rollback "
                "was not accepted as repaired; the verified snapshot is preserved "
                f"at {recovery.snapshot}"
            )
        elif replaced or sidecar_removed:
            notes.append(
                "the previous database could not be reinstated from the verified "
                "rollback snapshot; "
                "the verified rollback snapshot is preserved at "
                f"{recovery.snapshot}"
            )
        else:
            notes.append("the previous database was not modified")
    else:
        copies = ", ".join(str(artifact) for artifact in recovery.artifacts)
        notes.append(
            "the previous filesystem state has no verified rollback snapshot; "
            f"raw recovery artifacts are preserved at: {copies}"
        )
        notes.append(
            "those copies are raw recovery data, not a verified rollback "
            "snapshot; guaranteed rollback from them is NOT claimed"
        )
        if replaced:
            notes.append(
                "the target was replaced but its new contents could not be "
                "verified and the previous database could not be guaranteed "
                "restored; the target is left in an uncertain state"
            )
    return notes


# --------------------------------------------------------------------------- #
# Restoration
# --------------------------------------------------------------------------- #

def restore_backup_file(
    backup_path: "str | Path",
    target_path: "str | Path",
    *,
    expected_schema_version: int | None = None,
    required_schema: RequiredSchema | None = None,
    quick_check: bool = True,
    integrity_check: bool = True,
    operation: str = "restore",
) -> BackupMetadata:
    """Replace ``target_path`` with ``backup_path``, safely and atomically.

    Guarantees:

    * Disk-space admission runs first, before any file is touched: the
      destination volume must be able to hold a rollback snapshot of the current
      target *and* a staging copy of the backup.
    * The backup is fully validated *before* the target is touched, including
      its schema version and, when a :class:`RequiredSchema` is supplied, its
      essential tables, columns and migration metadata.
    * Rollback protection is established *before* the target or any of its
      sidecars are modified (ALPHA-04): a healthy target is snapshotted with
      SQLite's Online Backup API - capturing committed transactions that still
      live in ``-wal`` - then consolidated and integrity- and schema-verified; a
      corrupt target instead has its main file and sidecars preserved as raw
      recovery copies. If the main file is absent, any existing sidecars are
      preserved as raw recovery artifacts before they are removed. A destructive
      restore only proceeds once recovery protection exists, and the replacement
      is staged to a temporary file and renamed into place with
      :func:`os.replace`, so the target is only ever the old file or the fully
      written new one - never a half-written mixture.
    * Stale ``-wal`` / ``-journal`` / ``-shm`` sidecars are removed fail-closed
      (ALPHA-05): each removal is limited to the filesystem identity observed
      during preparation, then re-verified; if a sidecar changed or remains the
      restore aborts *before* publishing. A hot ``-journal`` is never left beside
      a replacement main file.
    * The restored file is re-verified; on any failure the verified rollback
      snapshot is put back *from a separate staging copy* (so the only verified
      snapshot is never consumed before the replacement verifies) and re-verified,
      so an interrupted or corrupt restoration can never silently destroy the
      previous, known-good database.

    The caller is responsible for excluding concurrent writers (the Database
    takes the cross-process mutex and the maintenance lease around this call).
    Sidecar absence is checked after cleanup, across publication, and after
    verification; these path checks are not an atomic lock against arbitrary
    non-cooperating filesystem writers.
    """
    backup_path = Path(backup_path)
    target_path = Path(target_path)
    if not backup_path.exists():
        raise BackupError(f"backup not found: {backup_path}")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    # 0. Disk-space admission, before any file is touched. A restore writes a
    #    rollback snapshot of the current target and a staging copy of the
    #    backup to the *destination* volume; if that volume cannot hold both,
    #    the restore must never begin (so it can still be rolled back).
    check_restore_admission(
        target_path.parent,
        target_bytes=target_path.stat().st_size if target_path.exists() else 0,
        backup_bytes=backup_path.stat().st_size,
        operation=f"restore of {backup_path.name}",
    )
    # 1. Validate the backup completely before the target is touched.
    verify_backup(
        backup_path,
        expected_schema_version=expected_schema_version,
        required_schema=required_schema,
        quick_check=quick_check,
        integrity_check=integrity_check,
    )
    token = uuid.uuid4().hex
    partial = target_path.with_name(f"{target_path.name}.restore-{token}")
    target_identity = _file_identity(target_path)
    initial_sidecar_identities = MappingProxyType(
        _capture_sidecar_identities(target_path)
    )
    had_target = target_identity is not None
    recovery: RestoreRecovery | None = None
    replaced = False
    removed_sidecars: list[Path] = []
    partial_identity: _FileIdentity | None = None
    partial_identity_error: BackupError | None = None
    try:
        # 2. Establish rollback protection before the target or its sidecars are
        #    modified (ALPHA-04), validated against the complete required schema
        #    so a structurally incompatible snapshot is never accepted as a
        #    verified recovery. A destructive restore never begins without it.
        if had_target:
            recovery = _prepare_recovery(target_path, token, required_schema)
        elif initial_sidecar_identities:
            # A sidecar without its main file is still potentially recoverable.
            # Preserve the complete raw set before cleanup; do not ask SQLite to
            # open a nonexistent target and thereby create a new empty database.
            recovery = _preserve_raw_recovery(target_path, token)
        cleanup_sidecar_identities = _cleanup_sidecar_identities(
            target_path, initial_sidecar_identities
        )
        # 3. Stage the replacement beside the target.
        if _file_identity(partial) is not None:
            raise BackupError(
                f"restore staging path already exists; refusing to overwrite {partial}"
            )
        try:
            copyfile(backup_path, partial)
        except OSError:
            try:
                partial_identity = _file_identity(partial)
            except BackupError as identity_error:
                partial_identity_error = identity_error
            raise
        partial_identity = _file_identity(partial)
        if partial_identity is None:
            raise BackupError(f"restore staging copy is missing: {partial}")
        _fsync_file(partial)
        # 4. Fail-closed sidecar cleanup, checked before anything is published
        #    (ALPHA-05). Raises BackupError - and publishes nothing - if a
        #    required sidecar survives.
        _remove_required_sidecars(
            target_path,
            removed=removed_sidecars,
            expected_identities=cleanup_sidecar_identities,
        )
        _assert_sidecars_absent(
            target_path, stage="after restore cleanup and before publication"
        )
        # 5. Publish atomically.
        os.replace(partial, target_path)
        replaced = True
        if _file_identity(target_path) != partial_identity:
            raise BackupError(
                f"published restore target {target_path} changed identity; "
                "refusing to report success"
            )
        _assert_sidecars_absent(
            target_path, stage="during restore publication"
        )
        # 6. Prove the restored file is a valid database before declaring success.
        verify_backup(
            target_path,
            expected_schema_version=expected_schema_version,
            required_schema=required_schema,
            quick_check=quick_check,
            integrity_check=integrity_check,
        )
        if _file_identity(target_path) != partial_identity:
            raise BackupError(
                f"restore target {target_path} changed identity during verification"
            )
        _assert_sidecars_absent(
            target_path, stage="after restore verification and before acceptance"
        )
    except BaseException as exc:
        cleanup_notes: list[str] = []
        if partial_identity_error is not None:
            cleanup_notes.append(
                f"could not establish restore staging ownership: "
                f"{partial_identity_error}"
            )
        partial_cleanup = _cleanup_owned_file(partial, partial_identity)
        if partial_cleanup is not None:
            cleanup_notes.append(f"restore staging cleanup: {partial_cleanup}")
        published = replaced
        if not published and partial_identity is not None:
            try:
                published = _file_identity(target_path) == partial_identity
            except BackupError as identity_error:
                cleanup_notes.append(
                    f"could not establish whether the restore was published: "
                    f"{identity_error}"
                )
        if published:
            replaced = True
        # Any sidecar actually removed (``-wal`` / ``-journal`` / ``-shm``) left
        # the previous target altered, so a rollback is warranted even when the
        # main file was never replaced.
        sidecar_removed = bool(removed_sidecars)
        outcome = RollbackOutcome()
        if had_target and (replaced or sidecar_removed):
            expected_target = partial_identity if replaced else target_identity
            rollback_sidecars = (
                MappingProxyType({})
                if replaced
                else cleanup_sidecar_identities
            )
            try:
                outcome = _restore_previous_target(
                    target_path,
                    recovery,
                    required_schema,
                    expected_target_identity=expected_target,
                    sidecar_identities=rollback_sidecars,
                )
            except Exception as rollback_error:
                outcome = RollbackOutcome(
                    attempted=True,
                    snapshot=recovery.snapshot if recovery is not None else None,
                    diagnostics=(f"rollback raised unexpectedly: {rollback_error}",),
                )
        elif not had_target and replaced:
            cleanup = _cleanup_owned_file(target_path, partial_identity)
            if cleanup is None:
                cleanup_notes.append(
                    "the target was originally absent; the restore-created "
                    "database was removed after the restore failed"
                )
            else:
                cleanup_notes.append(
                    f"the target was originally absent; rollback cleanup: {cleanup}"
                )
        # Preserve the original restore error; the rollback outcome is attached
        # to it as diagnostics, never raised in its place.
        if isinstance(exc, BackupError):
            error = exc
        else:
            error = BackupError(f"restoration from {backup_path.name} failed: {exc}")
            error.__cause__ = exc
        add_note = getattr(error, "add_note", None)
        if add_note is not None:
            for message in cleanup_notes:
                add_note(message)
            for message in _recovery_notes(
                recovery,
                replaced=replaced,
                sidecar_removed=sidecar_removed,
                repaired=outcome.repaired,
                diagnostics=outcome.diagnostics,
            ):
                add_note(message)
            for message in outcome.diagnostics:
                add_note(message)
        # Preserve the recovery artifacts unless the rollback was confirmed, so
        # an uncertain or failed restore never discards its only recovery path.
        if outcome.repaired:
            _discard_recovery(recovery)
        raise error

    _discard_recovery(recovery)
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
    """Every published, verified backup in ``backup_dir``, newest first.

    A ``.db`` is listed only when its sidecar metadata *and* the database file
    itself agree. Trusting the sidecar alone would let a mismatched record - a
    stale, copied or hand-edited ``.meta.json`` - keep an unrelated or modified
    database discoverable, so all of the following are required before the path
    is listed:

    * the sidecar parses as a complete record whose fields all have valid types
      (:func:`read_backup_metadata` returns ``None`` otherwise);
    * ``verified`` is *exactly* the boolean ``True`` (no truthiness);
    * the recorded ``path`` equals the discovered file's path;
    * the recorded ``size_bytes`` equals the file's current size, and that size
      can actually be inspected.

    On any mismatch the entry is treated like any other invalid record: it is
    excluded, the files are left exactly as they are (nothing is repaired,
    rewritten, moved or deleted), and an inspection failure is never reported as
    verified.
    """
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir():
        return []
    found: list[Path] = []
    for path in backup_dir.glob("*.db"):
        if is_partial_backup(path):
            continue
        metadata = read_backup_metadata(path)
        if metadata is None or metadata.verified is not True:
            continue
        if metadata.path != str(path):
            continue
        try:
            actual_size = path.stat().st_size
        except OSError:
            continue
        if metadata.size_bytes != actual_size:
            continue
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
