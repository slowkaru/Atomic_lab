from __future__ import annotations

"""Bounded, filesystem-only staging for Lichess NDJSON records.

Path checks reject observed links/reparse points, but path-based filesystem
operations are not handle-relative and remain subject to a local TOCTOU race.
Cooperating processes serialize chunk operations with a per-chunk exclusive
lock. That lock does not protect against an arbitrary same-user process that
bypasses the staging lock protocol or replaces a pathname after validation.
Chunk writers and their lock handles are thread-affine: use and release them
only from the thread that created them. Directly constructed writers require
explicit cleanup by that thread; context-manager use provides deterministic
cleanup.
Lock release separates ownership from descriptor cleanup. A successful OS
unlock ends logical ownership immediately, even if closing the descriptor
subsequently fails. Any close error is treated as an ambiguous outcome on all
platforms: only non-actionable diagnostic state is retained, and the descriptor
is never closed again. If it remained open, it may leak until process exit.
On Windows, file synchronization and write-through moves are requested; parent
directory synchronization and power-loss persistence of directory metadata are
not claimed. POSIX publication is no-overwrite hard-link/unlink, not a durable
rename guarantee.
"""

import ctypes
import hashlib
import json
import os
import stat
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping


MAX_RECORD_BYTES = 16 * 1024 * 1024
MANIFEST_FORMAT_VERSION = 1
PAYLOAD_FORMAT_VERSION = 1
CHECKPOINT_FORMAT_VERSION = 1
SEAL_FORMAT_VERSION = 1
DEFAULT_MAX_RECORD_COUNT = 5_000
DEFAULT_MAX_CHUNK_BYTES = 256 * 1024 * 1024


class StagingError(Exception):
    """Base typed error for the standalone Lichess staging primitive."""


class StagingRecordError(StagingError, ValueError):
    pass


class StagingLimitError(StagingError, ValueError):
    pass


class StagingPathError(StagingError, ValueError):
    pass


class StagingManifestError(StagingError, ValueError):
    pass


class StagingSealError(StagingError, RuntimeError):
    pass


class StagingPublishError(StagingError, RuntimeError):
    pass


class StagingVerificationError(StagingError, RuntimeError):
    pass


class StagingLockError(StagingSealError):
    pass


class StagingThreadAffinityError(StagingSealError):
    """Raised when a writer or lock handle is used from another thread."""


@dataclass(frozen=True)
class LichessStagingRecord:
    id: str
    createdAt: int
    pgn: str


StagingRecord = LichessStagingRecord


@dataclass(frozen=True)
class DurableCheckpoint:
    run_uuid: str
    chunk_sequence: int
    byte_offset: int
    record_count: int
    prefix_sha256: str
    format_version: int = CHECKPOINT_FORMAT_VERSION

    @property
    def offset(self) -> int:
        return self.byte_offset

    @property
    def sha256(self) -> str:
        return self.prefix_sha256

    def to_payload(self) -> bytes:
        return _canonical_json(
            {
                "byte_offset": self.byte_offset,
                "chunk_sequence": self.chunk_sequence,
                "format_version": self.format_version,
                "prefix_sha256": self.prefix_sha256,
                "record_count": self.record_count,
                "run_uuid": self.run_uuid,
            },
            StagingVerificationError,
            "checkpoint",
        )

    serialize = to_payload

    @classmethod
    def from_payload(cls, payload: bytes) -> DurableCheckpoint:
        return parse_checkpoint(payload)


@dataclass(frozen=True)
class ChunkFinalizationMetadata:
    run_uuid: str
    chunk_sequence: int
    record_count: int
    payload_byte_length: int
    sha256: str
    first_id: str | None
    last_id: str | None
    payload_format_version: int = PAYLOAD_FORMAT_VERSION

    @property
    def payload_length(self) -> int:
        return self.payload_byte_length


ChunkFinalization = ChunkFinalizationMetadata


@dataclass(frozen=True)
class ChunkManifest:
    manifest_format_version: int
    run_uuid: str
    chunk_sequence: int
    record_count: int
    payload_byte_length: int
    sha256: str
    first_id: str | None
    last_id: str | None
    payload_format_version: int

    def to_payload(self) -> bytes:
        return _canonical_json(
            {
                "manifest_format_version": self.manifest_format_version,
                "run_uuid": self.run_uuid,
                "chunk_sequence": self.chunk_sequence,
                "record_count": self.record_count,
                "payload_byte_length": self.payload_byte_length,
                "sha256": self.sha256,
                "first_id": self.first_id,
                "last_id": self.last_id,
                "payload_format_version": self.payload_format_version,
            },
            StagingManifestError,
            "manifest",
        )

    @property
    def payload_length(self) -> int:
        return self.payload_byte_length

    @property
    def checksum(self) -> str:
        return self.sha256


@dataclass(frozen=True)
class StagingLayout:
    staging_root: Path
    run_uuid: str
    chunk_sequence: int

    @property
    def run_dir(self) -> Path:
        return self.staging_root / self.run_uuid

    @property
    def partial_path(self) -> Path:
        return self.run_dir / f"chunk-{self.chunk_sequence:06d}.ndjson.partial"

    @property
    def payload_path(self) -> Path:
        return self.run_dir / f"chunk-{self.chunk_sequence:06d}.ndjson"

    @property
    def manifest_path(self) -> Path:
        return self.run_dir / f"chunk-{self.chunk_sequence:06d}.manifest.json"

    @property
    def seal_path(self) -> Path:
        return self.run_dir / f"chunk-{self.chunk_sequence:06d}.seal"


class _ChunkOperationLockEntry:
    """Owns the OS resource while individual handles hold references."""

    def __init__(
        self,
        key: str,
        fd: int,
        thread_id: int,
        device: int | None = None,
        inode: int | None = None,
    ) -> None:
        self.key = key
        self.fd: int | None = fd
        self.thread_id = thread_id
        self.references = 1
        self.unlocked = False
        self.registered = True
        self.device = device
        self.inode = inode


@dataclass(frozen=True)
class PendingDescriptorCleanup:
    """Non-actionable diagnostic for an ambiguous descriptor close outcome."""

    token: str
    key: str
    attempts: int
    state: str = "close_outcome_unknown"
    retryable: bool = False
    fd: None = None
    device: None = None
    inode: None = None


class _PendingDescriptorCleanupRecord:
    def __init__(self, token: str, key: str) -> None:
        self.token = token
        self.key = key
        self.state = "close_outcome_unknown"


_OPERATION_LOCKS: dict[str, _ChunkOperationLockEntry] = {}
_PENDING_DESCRIPTOR_CLEANUP: dict[str, _PendingDescriptorCleanupRecord] = {}
_OPERATION_LOCKS_GUARD = threading.RLock()
_OPERATION_ACQUIRE_GUARD = threading.Lock()


def _unlock_chunk_lock_descriptor(fd: int) -> None:
    """Release the OS lock on the owning descriptor.

    Windows uses ``msvcrt.locking`` and must not close the descriptor first;
    POSIX uses ``flock``. The caller keeps ownership when this raises.
    """

    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _detach_entry_locked(key: str, entry: _ChunkOperationLockEntry) -> None:
    if _OPERATION_LOCKS.get(key) is entry:
        del _OPERATION_LOCKS[key]
    entry.registered = False
    entry.references = 0


def _track_pending_descriptor_cleanup_locked(
    key: str,
) -> str:
    record = _PendingDescriptorCleanupRecord(
        token=uuid.uuid4().hex,
        key=key,
    )
    _PENDING_DESCRIPTOR_CLEANUP[record.token] = record
    return record.token


def _close_descriptor_or_record_outcome(key: str, fd: int) -> None:
    """Close once; retain only a non-actionable diagnostic on any error."""

    try:
        os.close(fd)
    except OSError:
        with _OPERATION_LOCKS_GUARD:
            _track_pending_descriptor_cleanup_locked(key)


def pending_descriptor_cleanup() -> tuple[PendingDescriptorCleanup, ...]:
    """Snapshot of descriptors awaiting cleanup after a failed close()."""

    with _OPERATION_LOCKS_GUARD:
        records = [
            PendingDescriptorCleanup(
                token=record.token,
                key=record.key,
                attempts=0,
                state=record.state,
                retryable=False,
            )
            for record in _PENDING_DESCRIPTOR_CLEANUP.values()
        ]
    return tuple(sorted(records, key=lambda item: item.token))


def _retry_pending_descriptor_cleanup_locked() -> int:
    """Compatibility no-op: ambiguous descriptors are never safe to retry."""
    return 0


def retry_pending_descriptor_cleanup() -> int:
    """Compatibility no-op; close-outcome diagnostics are not actionable."""
    return _retry_pending_descriptor_cleanup_locked()


class _ChunkOperationLockHandle:
    def __init__(self, entry: _ChunkOperationLockEntry) -> None:
        self.entry = entry
        self.key = entry.key
        self.thread_id = entry.thread_id
        self.active = True

    @property
    def fd(self) -> int | None:
        return self.entry.fd

    def release(self) -> None:
        with _OPERATION_LOCKS_GUARD:
            entry = self.entry
            if entry.thread_id != threading.get_ident():
                raise StagingThreadAffinityError(
                    "chunk operation lock handle cannot be released from another thread"
                )
            if not self.active:
                return
            if not entry.registered or _OPERATION_LOCKS.get(self.key) is not entry:
                raise StagingLockError(
                    "chunk operation lock registry entry is missing"
                )
            if entry.references <= 0:
                raise StagingLockError(
                    "chunk operation lock reference count is inconsistent"
                )
            if entry.references > 1:
                entry.references -= 1
                self.active = False
                return

            fd = entry.fd
            if fd is None:
                raise StagingLockError(
                    "final chunk operation lock reference has no descriptor"
                )
            if not entry.unlocked:
                try:
                    _unlock_chunk_lock_descriptor(fd)
                except Exception as exc:
                    raise StagingLockError(
                        "chunk operation lock OS unlock failed; ownership remains "
                        f"active and release is retryable: {exc}"
                    ) from exc
                entry.unlocked = True

            # The OS lock is gone, so logical ownership ends here. Descriptor
            # cleanup is a separate concern and must not keep the lock active.
            _detach_entry_locked(self.key, entry)
            self.active = False
            entry.fd = None
            entry.device = None
            entry.inode = None
            _close_descriptor_or_record_outcome(self.key, fd)


def _operation_lock_path(layout: StagingLayout) -> Path:
    return layout.run_dir / f".chunk-{layout.chunk_sequence:06d}.operation.lock"


def _acquire_chunk_operation_lock_locked(
    layout: StagingLayout,
    *,
    reentrant: bool = False,
) -> _ChunkOperationLockHandle:
    lock_path = _operation_lock_path(layout)
    key = str(lock_path.absolute())
    thread_id = threading.get_ident()
    with _OPERATION_LOCKS_GUARD:
        entry = _OPERATION_LOCKS.get(key)
        if entry is not None:
            if entry.thread_id != thread_id:
                raise StagingLockError(
                    f"chunk operation lock is held by another thread: {lock_path}"
                )
            if not reentrant:
                raise StagingLockError(
                    f"chunk operation lock is already held: {lock_path}"
                )
            if not entry.registered or entry.fd is None or entry.unlocked:
                raise StagingLockError(
                    f"chunk operation lock is being cleaned up: {lock_path}"
                )
            entry.references += 1
            return _ChunkOperationLockHandle(entry)

    fd: int | None = None
    device: int | None = None
    inode: int | None = None
    try:
        if lock_path.exists() or lock_path.is_symlink():
            if _is_reparse_or_link(lock_path):
                raise StagingLockError(
                    f"chunk operation lock is a link or reparse point: {lock_path}"
                )
            info = lock_path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise StagingLockError(
                    f"chunk operation lock is not a regular file: {lock_path}"
                )
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(lock_path), flags, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StagingLockError(
                f"chunk operation lock is not a regular file: {lock_path}"
            )
        device = info.st_dev
        inode = info.st_ino
        if info.st_size == 0:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)

        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (StagingLockError, BlockingIOError, PermissionError, OSError) as exc:
        if fd is not None:
            _close_descriptor_or_record_outcome(key, fd)
        if isinstance(exc, StagingLockError):
            raise
        raise StagingLockError(
            f"cannot acquire exclusive chunk operation lock {lock_path}: {exc}"
        ) from exc

    if fd is None:
        raise StagingLockError(
            f"chunk operation lock descriptor was not created: {lock_path}"
        )
    with _OPERATION_LOCKS_GUARD:
        entry = _ChunkOperationLockEntry(key, fd, thread_id, device, inode)
        _OPERATION_LOCKS[key] = entry
    return _ChunkOperationLockHandle(entry)


def _acquire_chunk_operation_lock(
    layout: StagingLayout,
    *,
    reentrant: bool = False,
) -> _ChunkOperationLockHandle:
    with _OPERATION_ACQUIRE_GUARD:
        return _acquire_chunk_operation_lock_locked(
            layout,
            reentrant=reentrant,
        )


@contextmanager
def _chunk_operation_lock(layout: StagingLayout):
    handle = _acquire_chunk_operation_lock(layout, reentrant=True)
    try:
        yield handle
    finally:
        handle.release()


ChunkLayout = StagingLayout


def validate_run_uuid(run_uuid: str) -> str:
    if not isinstance(run_uuid, str):
        raise StagingPathError("run UUID must be a string")
    try:
        parsed = uuid.UUID(run_uuid)
    except (ValueError, AttributeError) as exc:
        raise StagingPathError("run UUID is invalid") from exc
    canonical = str(parsed)
    if run_uuid.strip() != run_uuid or canonical != run_uuid:
        raise StagingPathError("run UUID must be canonical lowercase UUID text")
    return canonical


def validate_chunk_sequence(sequence: int) -> int:
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence <= 0:
        raise StagingPathError("chunk sequence must be a positive integer")
    return sequence


def _is_reparse_or_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    if _is_windows():
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetFileAttributesW.restype = wintypes.DWORD
        ctypes.set_last_error(0)
        attrs = kernel32.GetFileAttributesW(str(path))
        invalid_attributes = wintypes.DWORD(-1).value
        if attrs == invalid_attributes:
            error = ctypes.get_last_error()
            if error in (2, 3):
                return False
            raise StagingPathError(
                f"cannot inspect Windows path attributes for {path}: "
                f"{ctypes.FormatError(error).strip()}"
            )
        return bool(attrs & 0x400)
    return False


def _verify_existing_components(path: Path) -> None:
    absolute = Path(os.path.abspath(str(path)))
    current = Path(absolute.anchor)
    for component in absolute.parts[1:] if absolute.anchor else absolute.parts:
        current = current / component
        if current.exists() or current.is_symlink():
            if _is_reparse_or_link(current):
                raise StagingPathError(f"unsafe link or reparse point in staging path: {current}")


def staging_layout(
    staging_root: str | os.PathLike[str],
    run_uuid: str,
    chunk_sequence: int,
) -> StagingLayout:
    if not isinstance(staging_root, (str, os.PathLike)):
        raise StagingPathError("staging root must be a path")
    root = Path(staging_root)
    if not str(root):
        raise StagingPathError("staging root cannot be empty")
    canonical_run = validate_run_uuid(run_uuid)
    sequence = validate_chunk_sequence(chunk_sequence)
    _verify_existing_components(root)
    absolute_root = Path(os.path.abspath(str(root)))
    resolved_root = absolute_root.resolve(strict=False)
    if resolved_root != absolute_root:
        raise StagingPathError("staging root contains a link or reparse point")
    resolved_run = resolved_root / canonical_run
    if resolved_run.parent != resolved_root:
        raise StagingPathError("run directory escapes staging root")
    _verify_existing_components(resolved_run)
    if _is_reparse_or_link(resolved_run):
        raise StagingPathError("run directory is a link or reparse point")
    if resolved_root.exists() and not resolved_root.is_dir():
        raise StagingPathError("staging root must be a directory")
    if resolved_run.exists() and not resolved_run.is_dir():
        raise StagingPathError("run directory must be a directory")
    return StagingLayout(resolved_root, canonical_run, sequence)


def _checked_layout(layout: StagingLayout) -> StagingLayout:
    if not isinstance(layout, StagingLayout):
        raise StagingPathError("staging layout is invalid")
    checked = staging_layout(
        layout.staging_root,
        layout.run_uuid,
        layout.chunk_sequence,
    )
    if checked != layout:
        raise StagingPathError("staging layout paths are not canonical")
    return checked


def _ensure_layout_dirs(layout: StagingLayout) -> StagingLayout:
    layout = _checked_layout(layout)
    _verify_existing_components(layout.staging_root)
    try:
        layout.staging_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StagingPathError(f"cannot create staging root: {exc}") from exc
    if _is_reparse_or_link(layout.staging_root) or not layout.staging_root.is_dir():
        raise StagingPathError("staging root must be a regular directory")
    _verify_existing_components(layout.run_dir)
    try:
        layout.run_dir.mkdir(exist_ok=True)
    except OSError as exc:
        raise StagingPathError(f"cannot create run staging directory: {exc}") from exc
    if _is_reparse_or_link(layout.run_dir) or not layout.run_dir.is_dir():
        raise StagingPathError("run directory must be a regular directory")
    return layout


def _canonical_json(
    payload: Mapping[str, object],
    error_type: type[StagingError],
    label: str,
) -> bytes:
    try:
        text = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return text.encode("utf-8")
    except (UnicodeEncodeError, TypeError, ValueError, RecursionError) as exc:
        raise error_type(f"{label} cannot be serialized: {exc}") from exc


def _json_bytes(payload: Mapping[str, object]) -> bytes:
    return _canonical_json(payload, StagingRecordError, "record")


def normalize_staging_record(record: Mapping[str, object] | LichessStagingRecord) -> LichessStagingRecord:
    if isinstance(record, LichessStagingRecord):
        game_id = record.id
        created_at = record.createdAt
        pgn = record.pgn
    elif isinstance(record, Mapping):
        if "id" not in record or "createdAt" not in record or "pgn" not in record:
            raise StagingRecordError("missing required staging record fields")
        game_id = record["id"]
        created_at = record["createdAt"]
        pgn = record["pgn"]
    else:
        raise StagingRecordError("staging record must be an object")

    if not isinstance(game_id, str) or not game_id or not game_id.strip():
        raise StagingRecordError("invalid Lichess game ID")
    if isinstance(created_at, bool) or not isinstance(created_at, int) or created_at < 0:
        raise StagingRecordError("invalid createdAt timestamp")
    if not isinstance(pgn, str) or not pgn or not pgn.strip():
        raise StagingRecordError("pgn must be a non-empty string")
    try:
        pgn.encode("utf-8")
        game_id.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StagingRecordError("staging record contains invalid Unicode") from exc
    return LichessStagingRecord(game_id, created_at, pgn)


def serialize_staging_record(
    record: Mapping[str, object] | LichessStagingRecord,
) -> bytes:
    normalized = normalize_staging_record(record)
    encoded = _json_bytes(
        {"id": normalized.id, "createdAt": normalized.createdAt, "pgn": normalized.pgn}
    )
    if len(encoded) > MAX_RECORD_BYTES:
        raise StagingLimitError(
            f"serialized Lichess record exceeds the 16 MiB limit ({len(encoded)} bytes)"
        )
    return encoded


serialize_record = serialize_staging_record


def parse_staging_record_line(line: bytes, *, line_number: int = 1) -> LichessStagingRecord:
    if len(line) > MAX_RECORD_BYTES:
        raise StagingRecordError(
            f"staging record line {line_number} exceeds the 16 MiB limit"
        )
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StagingRecordError(f"staging record line {line_number} is not UTF-8") from exc

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise StagingRecordError(
                    f"duplicate key {key!r} in staging record line {line_number}"
                )
            result[key] = value
        return result

    try:
        payload = json.loads(text, object_pairs_hook=reject_duplicate_keys)
    except StagingRecordError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise StagingRecordError(
            f"malformed JSON in staging record line {line_number}: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise StagingRecordError(
            f"staging record line {line_number} must contain a JSON object"
        )
    if set(payload) != {"id", "createdAt", "pgn"}:
        raise StagingRecordError(
            f"staging record line {line_number} has missing or unsupported fields"
        )
    normalized = normalize_staging_record(payload)
    canonical = _json_bytes(
        {"id": normalized.id, "createdAt": normalized.createdAt, "pgn": normalized.pgn}
    )
    if canonical != line:
        raise StagingRecordError(
            f"staging record line {line_number} is not normalized compact JSON"
        )
    return normalized


def _fsync_file(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError as exc:
        raise StagingSealError(f"cannot open staging file for synchronization: {path}") from exc
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            raise StagingSealError(f"cannot synchronize staging file: {path}") from exc
    finally:
        os.close(fd)


def _validate_publication_paths(source: Path, destination: Path) -> None:
    try:
        source_info = source.stat(follow_symlinks=False)
        if stat.S_ISLNK(source_info.st_mode) or not stat.S_ISREG(source_info.st_mode):
            raise StagingPublishError(f"publish source is not a regular file: {source}")
        if destination.exists() or destination.is_symlink():
            raise StagingPublishError(f"refusing to overwrite finalized artifact: {destination}")
        if source.parent.stat().st_dev != destination.parent.stat().st_dev:
            raise StagingPublishError("payload and destination are on different volumes")
    except StagingPublishError:
        raise
    except OSError as exc:
        raise StagingPublishError(f"cannot verify publication paths: {exc}") from exc


def _unlink_source(path: Path) -> None:
    path.unlink()


def _is_windows() -> bool:
    return os.name == "nt"


def _publish_posix_link(source: Path, destination: Path) -> None:
    try:
        os.link(source, destination)
    except OSError as exc:
        raise StagingPublishError(f"cannot create no-overwrite publication link: {exc}") from exc
    try:
        _unlink_source(source)
    except OSError as exc:
        raise StagingPublishError(
            f"publication link exists but source unlink failed; both names retained: {exc}"
        ) from exc


def _publish_no_replace(source: Path, destination: Path) -> None:
    source = Path(source)
    destination = Path(destination)
    _validate_publication_paths(source, destination)
    if _is_windows():
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        kernel32.MoveFileExW.restype = wintypes.BOOL
        if not kernel32.MoveFileExW(str(source), str(destination), 0x00000008):
            code = ctypes.get_last_error()
            raise StagingPublishError(
                f"Windows write-through rename failed for {destination}: "
                f"{ctypes.FormatError(code).strip()}"
            )
        return

    _publish_posix_link(source, destination)


class LichessChunkWriter:
    """Thread-affine chunk writer; close/abort it in its creating thread."""

    def __init__(
        self,
        staging_root: str | os.PathLike[str],
        run_uuid: str,
        chunk_sequence: int,
        *,
        max_record_count: int = DEFAULT_MAX_RECORD_COUNT,
        max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
    ) -> None:
        if (
            isinstance(max_record_count, bool)
            or not isinstance(max_record_count, int)
            or max_record_count <= 0
        ):
            raise StagingLimitError("max record count must be a positive integer")
        if (
            isinstance(max_chunk_bytes, bool)
            or not isinstance(max_chunk_bytes, int)
            or max_chunk_bytes <= 0
        ):
            raise StagingLimitError("max chunk bytes must be a positive integer")
        self._writer_thread_id = threading.get_ident()
        self._writer_state = "open"
        self.layout = staging_layout(staging_root, run_uuid, chunk_sequence)
        self.max_record_count = max_record_count
        self.max_chunk_bytes = max_chunk_bytes
        self.record_count = 0
        self.payload_bytes = 0
        self.first_id: str | None = None
        self.last_id: str | None = None
        self._file = None
        self._sealed = False
        self._poisoned = False
        self._digest = hashlib.sha256()
        self._operation_lock: _ChunkOperationLockHandle | None = None

        self.layout = _ensure_layout_dirs(self.layout)
        try:
            self._operation_lock = _acquire_chunk_operation_lock(self.layout)
        except StagingError:
            raise

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        try:
            fd = os.open(str(self.layout.partial_path), flags, 0o600)
            self._file = os.fdopen(fd, "wb", buffering=0)
        except FileExistsError as exc:
            if self._operation_lock is not None:
                self._operation_lock.release()
                self._operation_lock = None
            raise StagingPublishError(
                f"refusing to overwrite existing partial chunk: {self.layout.partial_path}"
            ) from exc
        except OSError as exc:
            if self._operation_lock is not None:
                self._operation_lock.release()
                self._operation_lock = None
            raise StagingSealError(
                f"cannot create partial staging chunk: {self.layout.partial_path}"
            ) from exc

    @property
    def count(self) -> int:
        return self.record_count

    @property
    def bytes(self) -> int:
        return self.payload_bytes

    def _verify_writer_thread(self) -> None:
        if threading.get_ident() != self._writer_thread_id:
            raise StagingThreadAffinityError(
                "Lichess chunk writer operation is not allowed from another thread"
            )

    def __enter__(self) -> LichessChunkWriter:
        self._verify_writer_thread()
        if self._writer_state != "open" or self._file is None or self._file.closed:
            raise StagingSealError("Lichess chunk writer is not usable")
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._verify_writer_thread()
        if exc_type is None:
            self.close()
        else:
            self.abort()
        return False

    def write(
        self,
        record: Mapping[str, object] | LichessStagingRecord,
    ) -> LichessStagingRecord:
        self._verify_writer_thread()
        if self._sealed:
            raise StagingSealError("sealed staging chunk cannot accept records")
        if self._poisoned:
            raise StagingSealError("staging writer is poisoned after an I/O failure")
        if self._file is None or self._file.closed:
            raise StagingSealError("staging chunk is closed")
        if self.record_count >= self.max_record_count:
            raise StagingLimitError("chunk record count limit reached")

        normalized = normalize_staging_record(record)
        line = serialize_staging_record(normalized)
        line_size = len(line) + 1
        if self.payload_bytes + line_size > self.max_chunk_bytes:
            raise StagingLimitError("chunk byte limit would be exceeded")

        view = memoryview(line)
        written = 0
        try:
            while written < len(line):
                amount = self._file.write(view[written:])
                if amount is None or amount <= 0:
                    raise StagingSealError("short write while staging Lichess record")
                written += amount
            amount = self._file.write(b"\n")
            if amount != 1:
                raise StagingSealError("short write of staging record newline")
        except Exception as exc:
            self._poisoned = True
            try:
                if self._file is not None and not self._file.closed:
                    self._file.close()
            finally:
                if self._operation_lock is not None:
                    self._operation_lock.release()
                    self._operation_lock = None
            if isinstance(exc, StagingError):
                raise
            raise StagingSealError(
                f"cannot write staging record to {self.layout.partial_path}"
            ) from exc

        self.record_count += 1
        self.payload_bytes += line_size
        self._digest.update(line)
        self._digest.update(b"\n")
        if self.first_id is None:
            self.first_id = normalized.id
        self.last_id = normalized.id
        return normalized

    write_record = write

    def flush_checkpoint(self) -> DurableCheckpoint:
        self._verify_writer_thread()
        if self._poisoned:
            raise StagingSealError("staging writer is poisoned after an I/O failure")
        if self._file is None or self._file.closed:
            raise StagingSealError("cannot checkpoint a closed staging chunk")
        try:
            self._file.flush()
            _fsync_file(self.layout.partial_path)
        except StagingError:
            self._poisoned = True
            raise
        except OSError as exc:
            self._poisoned = True
            raise StagingSealError("cannot flush staging chunk") from exc
        return DurableCheckpoint(
            run_uuid=self.layout.run_uuid,
            chunk_sequence=self.layout.chunk_sequence,
            byte_offset=self.payload_bytes,
            record_count=self.record_count,
            prefix_sha256=self._digest.hexdigest(),
        )

    checkpoint = flush_checkpoint

    def close(self) -> None:
        self._verify_writer_thread()
        if self._writer_state in ("closed", "aborted"):
            if self._operation_lock is not None:
                self._operation_lock.release()
                self._operation_lock = None
            return
        try:
            if self._file is not None and not self._file.closed:
                try:
                    self._file.flush()
                    _fsync_file(self.layout.partial_path)
                except Exception:
                    self._poisoned = True
                    self._writer_state = "poisoned"
                    raise
                finally:
                    self._file.close()
            self._writer_state = "closed"
        finally:
            if self._operation_lock is not None:
                self._operation_lock.release()
                self._operation_lock = None

    def prepare_seal(self) -> ChunkFinalizationMetadata:
        self._verify_writer_thread()
        if self._poisoned:
            raise StagingSealError("staging writer is poisoned after an I/O failure")
        if self._sealed:
            raise StagingSealError("chunk has already been sealed")
        if self._file is None:
            raise StagingSealError("staging chunk has no payload")
        if not self._file.closed:
            try:
                self._file.flush()
            except OSError as exc:
                self._poisoned = True
                if self._operation_lock is not None:
                    self._operation_lock.release()
                    self._operation_lock = None
                raise StagingSealError("cannot flush staging chunk before seal") from exc
        try:
            _fsync_file(self.layout.partial_path)
        except StagingError:
            self._poisoned = True
            if self._operation_lock is not None:
                self._operation_lock.release()
                self._operation_lock = None
            raise
        if not self._file.closed:
            self._file.close()

        try:
            verified = _verify_payload_file(self.layout.partial_path)
            if verified.record_count != self.record_count:
                raise StagingSealError("sealed payload record count changed")
            if verified.payload_byte_length != self.payload_bytes:
                raise StagingSealError("sealed payload length changed")
            if verified.first_id != self.first_id or verified.last_id != self.last_id:
                raise StagingSealError("sealed payload first/last IDs changed")
            if self.record_count == 0:
                raise StagingSealError("empty staging chunks cannot be sealed")

            metadata = ChunkFinalizationMetadata(
                run_uuid=self.layout.run_uuid,
                chunk_sequence=self.layout.chunk_sequence,
                record_count=self.record_count,
                payload_byte_length=self.payload_bytes,
                sha256=verified.sha256,
                first_id=self.first_id,
                last_id=self.last_id,
            )
            _persist_seal(self.layout, metadata)
            self._sealed = True
            return metadata
        except Exception:
            self._poisoned = True
            if self._operation_lock is not None:
                self._operation_lock.release()
                self._operation_lock = None
            raise

    seal = prepare_seal

    def abort(self) -> None:
        self._verify_writer_thread()
        if self._writer_state in ("closed", "aborted"):
            if self._operation_lock is not None:
                self._operation_lock.release()
                self._operation_lock = None
            return
        try:
            if self._file is not None and not self._file.closed:
                self._file.close()
        finally:
            self._writer_state = "aborted"
            if self._operation_lock is not None:
                self._operation_lock.release()
                self._operation_lock = None

    @classmethod
    def resume(
        cls,
        staging_root: str | os.PathLike[str],
        run_uuid: str,
        chunk_sequence: int,
        checkpoint: DurableCheckpoint,
        *,
        max_record_count: int = DEFAULT_MAX_RECORD_COUNT,
        max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
    ) -> LichessChunkWriter:
        if (
            isinstance(max_record_count, bool)
            or not isinstance(max_record_count, int)
            or max_record_count <= 0
        ):
            raise StagingLimitError("max record count must be a positive integer")
        if (
            isinstance(max_chunk_bytes, bool)
            or not isinstance(max_chunk_bytes, int)
            or max_chunk_bytes <= 0
        ):
            raise StagingLimitError("max chunk bytes must be a positive integer")
        layout = staging_layout(staging_root, run_uuid, chunk_sequence)
        _validate_checkpoint_metadata(layout, checkpoint)
        if checkpoint.byte_offset > max_chunk_bytes:
            raise StagingLimitError("durable checkpoint exceeds configured chunk byte limit")
        if checkpoint.record_count > max_record_count:
            raise StagingLimitError("durable checkpoint exceeds configured record count limit")

        operation_lock = _acquire_chunk_operation_lock(layout)
        stream = None
        try:
            if (
                layout.seal_path.exists()
                or layout.seal_path.is_symlink()
                or layout.payload_path.exists()
                or layout.payload_path.is_symlink()
                or layout.manifest_path.exists()
                or layout.manifest_path.is_symlink()
            ):
                raise StagingSealError(
                    "cannot resume a chunk that already has seal/final artifacts"
                )
            _regular_nonlink_file(layout.partial_path, "partial staging payload")
            try:
                stream = layout.partial_path.open("r+b", buffering=0)
            except OSError as exc:
                raise StagingVerificationError(
                    f"cannot open partial staging payload for resume: {layout.partial_path}"
                ) from exc
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise StagingVerificationError(
                    "opened partial staging payload is not a regular file"
                )
            stats = _measure_checkpoint_prefix(stream, checkpoint)
            _truncate_to_checkpoint(stream, checkpoint.byte_offset)
            _fsync_open_file(stream, layout.partial_path)
            post_stats = _measure_checkpoint_prefix(
                stream,
                checkpoint,
                require_exact_size=True,
            )
            if (
                post_stats.record_count != checkpoint.record_count
                or post_stats.payload_byte_length != checkpoint.byte_offset
                or post_stats.digest.hexdigest() != checkpoint.prefix_sha256
                or post_stats.first_id != stats.first_id
                or post_stats.last_id != stats.last_id
            ):
                raise StagingVerificationError(
                    "checkpointed prefix changed after truncation and synchronization"
                )
            stream.seek(checkpoint.byte_offset)
            stats = post_stats
        except StagingError:
            if stream is not None:
                stream.close()
            operation_lock.release()
            raise
        except OSError as exc:
            if stream is not None:
                stream.close()
            operation_lock.release()
            raise StagingSealError(
                f"cannot resume partial staging payload: {layout.partial_path}"
            ) from exc

        writer = cls.__new__(cls)
        writer.layout = layout
        writer.max_record_count = max_record_count
        writer.max_chunk_bytes = max_chunk_bytes
        writer.record_count = stats.record_count
        writer.payload_bytes = stats.payload_byte_length
        writer.first_id = stats.first_id
        writer.last_id = stats.last_id
        writer._file = stream
        writer._sealed = False
        writer._poisoned = False
        writer._digest = stats.digest
        writer._operation_lock = operation_lock
        writer._writer_thread_id = threading.get_ident()
        writer._writer_state = "open"
        return writer


resume_chunk_writer = LichessChunkWriter.resume


StagingChunkWriter = LichessChunkWriter
LichessStagingWriter = LichessChunkWriter
ChunkWriter = LichessChunkWriter


@dataclass(frozen=True)
class VerifiedChunk:
    layout: StagingLayout
    manifest: ChunkManifest

    @property
    def record_count(self) -> int:
        return self.manifest.record_count

    @property
    def payload_byte_length(self) -> int:
        return self.manifest.payload_byte_length

    def iter_records(self) -> Iterator[LichessStagingRecord]:
        return iter_chunk_records(self.layout)


@dataclass(frozen=True)
class _PayloadVerification:
    record_count: int
    payload_byte_length: int
    sha256: str
    first_id: str | None
    last_id: str | None


@dataclass(frozen=True)
class _PrefixStats:
    record_count: int
    payload_byte_length: int
    first_id: str | None
    last_id: str | None
    digest: Any


def _regular_nonlink_file(path: Path, label: str) -> os.stat_result:
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError as exc:
        raise StagingVerificationError(f"missing {label}: {path}") from exc
    except OSError as exc:
        raise StagingVerificationError(f"cannot inspect {label}: {path}") from exc
    if _is_reparse_or_link(path) or stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise StagingVerificationError(f"{label} must be a regular non-link file: {path}")
    return info


def _verify_payload_file(
    path: Path,
) -> _PayloadVerification:
    _regular_nonlink_file(path, "staging payload")
    digest = hashlib.sha256()
    count = 0
    payload_length = 0
    first_id: str | None = None
    last_id: str | None = None
    try:
        with path.open("rb", buffering=0) as stream:
            while True:
                line = stream.readline(MAX_RECORD_BYTES + 1)
                if not line:
                    break
                if not line.endswith(b"\n"):
                    if len(line) == MAX_RECORD_BYTES + 1:
                        raise StagingVerificationError(
                            "staging payload contains an oversized or unterminated record"
                        )
                    raise StagingVerificationError(
                        "staging payload is truncated; every record must end with newline"
                    )
                payload_line = line[:-1]
                if len(payload_line) > MAX_RECORD_BYTES:
                    raise StagingVerificationError(
                        "staging payload record exceeds the 16 MiB limit"
                    )
                record = parse_staging_record_line(payload_line, line_number=count + 1)
                digest.update(line)
                payload_length += len(line)
                count += 1
                if first_id is None:
                    first_id = record.id
                last_id = record.id
    except StagingVerificationError:
        raise
    except (OSError, StagingRecordError) as exc:
        if isinstance(exc, StagingRecordError):
            raise StagingVerificationError(str(exc)) from exc
        raise StagingVerificationError(f"cannot read staging payload: {path}") from exc
    return _PayloadVerification(
        record_count=count,
        payload_byte_length=payload_length,
        sha256=digest.hexdigest(),
        first_id=first_id,
        last_id=last_id,
    )


def _strict_object(
    payload: bytes,
    label: str,
    error_type: type[StagingError] = StagingManifestError,
) -> dict[str, object]:
    if len(payload) > 1024 * 1024:
        raise error_type(f"{label} exceeds 1 MiB")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise error_type(f"{label} is not UTF-8") from exc

    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise error_type(f"duplicate key {key!r} in {label}")
            result[key] = value
        return result

    try:
        parsed = json.loads(text, object_pairs_hook=reject_duplicates)
    except error_type:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise error_type(f"malformed JSON in {label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise error_type(f"{label} must contain a JSON object")
    return parsed


def parse_checkpoint(payload: bytes) -> DurableCheckpoint:
    data = _strict_object(payload, "durable checkpoint", StagingVerificationError)
    if set(data) != {
        "byte_offset",
        "chunk_sequence",
        "format_version",
        "prefix_sha256",
        "record_count",
        "run_uuid",
    }:
        raise StagingVerificationError(
            "durable checkpoint has missing or unsupported fields"
        )
    for key in ("byte_offset", "chunk_sequence", "format_version", "record_count"):
        if isinstance(data[key], bool) or not isinstance(data[key], int):
            raise StagingVerificationError(
                f"durable checkpoint field {key} must be an integer"
            )
    try:
        run_uuid = validate_run_uuid(data["run_uuid"])
    except (StagingPathError, TypeError) as exc:
        raise StagingVerificationError("durable checkpoint run UUID is invalid") from exc
    if data["format_version"] != CHECKPOINT_FORMAT_VERSION:
        raise StagingVerificationError("unsupported durable checkpoint format version")
    if data["chunk_sequence"] <= 0 or data["byte_offset"] < 0 or data["record_count"] < 0:
        raise StagingVerificationError("durable checkpoint values are out of range")
    sha256 = data["prefix_sha256"]
    if (
        not isinstance(sha256, str)
        or len(sha256) != 64
        or sha256 != sha256.lower()
        or any(char not in "0123456789abcdef" for char in sha256)
    ):
        raise StagingVerificationError("durable checkpoint prefix SHA-256 is invalid")
    checkpoint = DurableCheckpoint(
        run_uuid=run_uuid,
        chunk_sequence=data["chunk_sequence"],
        byte_offset=data["byte_offset"],
        record_count=data["record_count"],
        prefix_sha256=sha256,
        format_version=data["format_version"],
    )
    if checkpoint.to_payload() != payload:
        raise StagingVerificationError(
            "durable checkpoint is not normalized compact JSON"
        )
    return checkpoint


deserialize_checkpoint = parse_checkpoint


def serialize_checkpoint(checkpoint: DurableCheckpoint) -> bytes:
    return checkpoint.to_payload()


def read_manifest(layout: StagingLayout) -> ChunkManifest:
    layout = _checked_layout(layout)
    manifest_info = _regular_nonlink_file(layout.manifest_path, "staging manifest")
    if manifest_info.st_size > 1024 * 1024:
        raise StagingManifestError("staging manifest exceeds 1 MiB")
    try:
        payload = layout.manifest_path.read_bytes()
    except OSError as exc:
        raise StagingManifestError(
            f"cannot read staging manifest: {layout.manifest_path}"
        ) from exc
    data = _strict_object(payload, "staging manifest")
    required = {
        "manifest_format_version",
        "run_uuid",
        "chunk_sequence",
        "record_count",
        "payload_byte_length",
        "sha256",
        "first_id",
        "last_id",
        "payload_format_version",
    }
    if set(data) != required:
        raise StagingManifestError("staging manifest has missing or unsupported fields")

    for key in (
        "manifest_format_version",
        "chunk_sequence",
        "record_count",
        "payload_byte_length",
        "payload_format_version",
    ):
        if isinstance(data[key], bool) or not isinstance(data[key], int):
            raise StagingManifestError(f"staging manifest field {key} must be an integer")

    if data["manifest_format_version"] != MANIFEST_FORMAT_VERSION:
        raise StagingManifestError(
            f"unsupported manifest format version: {data['manifest_format_version']}"
        )
    if data["payload_format_version"] != PAYLOAD_FORMAT_VERSION:
        raise StagingManifestError(
            f"unsupported payload format version: {data['payload_format_version']}"
        )
    if not isinstance(data["run_uuid"], str):
        raise StagingManifestError("staging manifest run_uuid must be a string")
    try:
        canonical_run = validate_run_uuid(data["run_uuid"])
    except StagingPathError as exc:
        raise StagingManifestError(str(exc)) from exc
    if canonical_run != layout.run_uuid or data["run_uuid"] != layout.run_uuid:
        raise StagingManifestError("staging manifest run identity mismatch")
    if data["chunk_sequence"] != layout.chunk_sequence:
        raise StagingManifestError("staging manifest chunk identity mismatch")
    if data["record_count"] < 0:
        raise StagingManifestError("staging manifest record_count cannot be negative")
    if data["record_count"] == 0:
        raise StagingManifestError("empty chunks cannot have a published manifest")
    if data["payload_byte_length"] < 0:
        raise StagingManifestError("staging manifest payload length cannot be negative")
    if data["chunk_sequence"] <= 0:
        raise StagingManifestError("staging manifest chunk sequence must be positive")

    sha256 = data["sha256"]
    if (
        not isinstance(sha256, str)
        or len(sha256) != 64
        or sha256 != sha256.lower()
        or any(char not in "0123456789abcdef" for char in sha256)
    ):
        raise StagingManifestError("staging manifest has an invalid SHA-256")
    first_id = data["first_id"]
    last_id = data["last_id"]
    if data["record_count"] == 0:
        if first_id is not None or last_id is not None:
            raise StagingManifestError("empty chunk must not have first/last IDs")
    else:
        if not isinstance(first_id, str) or not isinstance(last_id, str):
            raise StagingManifestError("non-empty chunk requires first/last IDs")
        try:
            normalize_staging_record(
                {"id": first_id, "createdAt": 0, "pgn": "placeholder"}
            )
            normalize_staging_record(
                {"id": last_id, "createdAt": 0, "pgn": "placeholder"}
            )
        except StagingRecordError as exc:
            raise StagingManifestError(str(exc)) from exc

    canonical = _canonical_json(
        {
            "manifest_format_version": data["manifest_format_version"],
            "run_uuid": canonical_run,
            "chunk_sequence": data["chunk_sequence"],
            "record_count": data["record_count"],
            "payload_byte_length": data["payload_byte_length"],
            "sha256": sha256,
            "first_id": first_id,
            "last_id": last_id,
            "payload_format_version": data["payload_format_version"],
        },
        StagingManifestError,
        "manifest",
    )
    if canonical != payload:
        raise StagingManifestError("staging manifest is not normalized compact JSON")

    return ChunkManifest(
        manifest_format_version=MANIFEST_FORMAT_VERSION,
        run_uuid=canonical_run,
        chunk_sequence=data["chunk_sequence"],
        record_count=data["record_count"],
        payload_byte_length=data["payload_byte_length"],
        sha256=sha256,
        first_id=first_id,
        last_id=last_id,
        payload_format_version=PAYLOAD_FORMAT_VERSION,
    )


def verify_chunk(layout: StagingLayout) -> VerifiedChunk:
    layout = _checked_layout(layout)
    manifest = read_manifest(layout)
    payload = _verify_payload_file(layout.payload_path)
    if payload.payload_byte_length != manifest.payload_byte_length:
        raise StagingVerificationError("staging payload length mismatch")
    if payload.record_count != manifest.record_count:
        raise StagingVerificationError("staging payload record count mismatch")
    if payload.sha256 != manifest.sha256:
        raise StagingVerificationError("staging payload SHA-256 mismatch")
    if payload.first_id != manifest.first_id or payload.last_id != manifest.last_id:
        raise StagingVerificationError("staging payload first/last ID mismatch")
    return VerifiedChunk(layout=layout, manifest=manifest)


def _verify_payload_against_manifest(layout: StagingLayout) -> VerifiedChunk:
    return verify_chunk(layout)


def iter_chunk_records(layout: StagingLayout) -> Iterator[LichessStagingRecord]:
    layout = _checked_layout(layout)
    verified = _verify_payload_against_manifest(layout)
    manifest = verified.manifest
    _regular_nonlink_file(layout.payload_path, "staging payload")

    # Full bounded verification is completed before iteration begins.
    try:
        with layout.payload_path.open("rb", buffering=0) as stream:
            count = 0
            digest = hashlib.sha256()
            first_id: str | None = None
            last_id: str | None = None
            while True:
                line = stream.readline(MAX_RECORD_BYTES + 1)
                if not line:
                    break
                if not line.endswith(b"\n"):
                    raise StagingVerificationError(
                        "staging payload is truncated; every record must end with newline"
                    )
                payload_line = line[:-1]
                record = parse_staging_record_line(
                    payload_line, line_number=count + 1
                )
                digest.update(line)
                count += 1
                if first_id is None:
                    first_id = record.id
                last_id = record.id

            if count != manifest.record_count:
                raise StagingVerificationError("staging payload record count changed")
            if stream.seek(0, os.SEEK_END) != manifest.payload_byte_length:
                raise StagingVerificationError("staging payload length changed")
            if digest.hexdigest() != manifest.sha256:
                raise StagingVerificationError("staging payload checksum changed")
            if first_id != manifest.first_id or last_id != manifest.last_id:
                raise StagingVerificationError("staging payload first/last IDs changed")
            stream.seek(0)

            for line_number in range(1, count + 1):
                line = stream.readline(MAX_RECORD_BYTES + 1)
                if not line.endswith(b"\n"):
                    raise StagingVerificationError("staging payload changed during reading")
                yield parse_staging_record_line(
                    line[:-1], line_number=line_number
                )
    except StagingVerificationError:
        raise
    except (OSError, StagingRecordError) as exc:
        if isinstance(exc, StagingRecordError):
            raise StagingVerificationError(str(exc)) from exc
        raise StagingVerificationError(
            f"cannot sequentially read staging payload: {layout.payload_path}"
        ) from exc


def _resolve_layout(
    layout: StagingLayout | str | os.PathLike[str],
    run_uuid: str | None = None,
    chunk_sequence: int | None = None,
) -> StagingLayout:
    if isinstance(layout, StagingLayout):
        return layout
    if run_uuid is None or chunk_sequence is None:
        raise StagingPathError(
            "layout requires a run UUID and positive chunk sequence"
        )
    return staging_layout(layout, run_uuid, chunk_sequence)


def verify_staging_chunk(
    layout: StagingLayout | str | os.PathLike[str],
    run_uuid: str | None = None,
    chunk_sequence: int | None = None,
) -> VerifiedChunk:
    return verify_chunk(_resolve_layout(layout, run_uuid, chunk_sequence))


def iter_staging_records(
    layout: StagingLayout | str | os.PathLike[str],
    run_uuid: str | None = None,
    chunk_sequence: int | None = None,
) -> Iterator[LichessStagingRecord]:
    return iter_chunk_records(
        _resolve_layout(layout, run_uuid, chunk_sequence)
    )


read_chunk_records = iter_staging_records


def _validate_checkpoint_metadata(
    layout: StagingLayout,
    checkpoint: DurableCheckpoint,
) -> DurableCheckpoint:
    layout = _checked_layout(layout)
    if not isinstance(checkpoint, DurableCheckpoint):
        raise StagingVerificationError("invalid durable checkpoint")
    try:
        canonical_run = validate_run_uuid(checkpoint.run_uuid)
    except StagingPathError as exc:
        raise StagingVerificationError("durable checkpoint run UUID is invalid") from exc
    if canonical_run != layout.run_uuid:
        raise StagingVerificationError("durable checkpoint run identity mismatch")
    if (
        isinstance(checkpoint.chunk_sequence, bool)
        or not isinstance(checkpoint.chunk_sequence, int)
        or checkpoint.chunk_sequence != layout.chunk_sequence
    ):
        raise StagingVerificationError("durable checkpoint chunk identity mismatch")
    if (
        isinstance(checkpoint.format_version, bool)
        or not isinstance(checkpoint.format_version, int)
        or checkpoint.format_version != CHECKPOINT_FORMAT_VERSION
    ):
        raise StagingVerificationError("unsupported durable checkpoint format version")
    if (
        isinstance(checkpoint.byte_offset, bool)
        or not isinstance(checkpoint.byte_offset, int)
        or checkpoint.byte_offset < 0
    ):
        raise StagingVerificationError("invalid durable byte offset")
    if (
        isinstance(checkpoint.record_count, bool)
        or not isinstance(checkpoint.record_count, int)
        or checkpoint.record_count < 0
    ):
        raise StagingVerificationError("invalid durable record count")
    if (
        not isinstance(checkpoint.prefix_sha256, str)
        or len(checkpoint.prefix_sha256) != 64
        or checkpoint.prefix_sha256 != checkpoint.prefix_sha256.lower()
        or any(char not in "0123456789abcdef" for char in checkpoint.prefix_sha256)
    ):
        raise StagingVerificationError("invalid durable checkpoint prefix SHA-256")
    return checkpoint


def _measure_checkpoint_prefix(
    stream,
    checkpoint: DurableCheckpoint,
    *,
    require_exact_size: bool = False,
) -> _PrefixStats:
    try:
        info = os.fstat(stream.fileno())
    except OSError as exc:
        raise StagingVerificationError("cannot inspect opened partial staging payload") from exc
    if not stat.S_ISREG(info.st_mode):
        raise StagingVerificationError("opened partial staging payload is not a regular file")
    if info.st_size < checkpoint.byte_offset:
        raise StagingVerificationError(
            "partial staging payload is shorter than the durable checkpoint offset"
        )
    if require_exact_size and info.st_size != checkpoint.byte_offset:
        raise StagingVerificationError(
            "partial staging payload changed size after checkpoint truncation"
        )

    prefix_count = 0
    digest = hashlib.sha256()
    first_id: str | None = None
    last_id: str | None = None
    try:
        stream.seek(0)
        remaining = checkpoint.byte_offset
        while remaining:
            read_limit = min(MAX_RECORD_BYTES + 1, remaining)
            line = stream.readline(read_limit)
            if not line:
                raise StagingVerificationError("durable checkpoint prefix is truncated")
            if len(line) > remaining:
                raise StagingVerificationError(
                    "durable checkpoint offset ends inside or beyond an NDJSON record"
                )
            if not line.endswith(b"\n"):
                if len(line) > MAX_RECORD_BYTES:
                    raise StagingVerificationError(
                        "durable checkpoint prefix record exceeds the 16 MiB limit"
                    )
                raise StagingVerificationError(
                    "durable checkpoint offset is not a record boundary"
                )
            payload_line = line[:-1]
            if len(payload_line) > MAX_RECORD_BYTES:
                raise StagingVerificationError(
                    "durable checkpoint prefix record exceeds the 16 MiB limit"
                )
            record = parse_staging_record_line(
                payload_line, line_number=prefix_count + 1
            )
            digest.update(line)
            prefix_count += 1
            if first_id is None:
                first_id = record.id
            last_id = record.id
            remaining -= len(line)
    except StagingVerificationError:
        raise
    except StagingRecordError as exc:
        raise StagingVerificationError(
            f"invalid durable checkpoint prefix: {exc}"
        ) from exc
    except OSError as exc:
        raise StagingVerificationError(
            "cannot read partial staging checkpoint prefix"
        ) from exc

    if prefix_count != checkpoint.record_count:
        raise StagingVerificationError(
            "durable checkpoint record count mismatch: "
            f"expected {checkpoint.record_count}, prefix contains {prefix_count}"
        )
    if digest.hexdigest() != checkpoint.prefix_sha256:
        raise StagingVerificationError("durable checkpoint prefix SHA-256 mismatch")
    return _PrefixStats(
        record_count=prefix_count,
        payload_byte_length=checkpoint.byte_offset,
        first_id=first_id,
        last_id=last_id,
        digest=digest,
    )


def _truncate_to_checkpoint(stream, byte_offset: int) -> None:
    try:
        stream.truncate(byte_offset)
        stream.flush()
    except OSError as exc:
        raise StagingSealError("cannot truncate partial to durable checkpoint") from exc


def _fsync_open_file(stream, path: Path) -> None:
    try:
        os.fsync(stream.fileno())
    except OSError as exc:
        raise StagingSealError(
            f"cannot synchronize truncated staging payload: {path}"
        ) from exc


def verify_partial_checkpoint(
    layout: StagingLayout,
    checkpoint: DurableCheckpoint,
) -> DurableCheckpoint:
    layout = _checked_layout(layout)
    checkpoint = _validate_checkpoint_metadata(layout, checkpoint)
    _regular_nonlink_file(layout.partial_path, "partial staging payload")
    try:
        with layout.partial_path.open("rb", buffering=0) as stream:
            _measure_checkpoint_prefix(stream, checkpoint)
    except StagingVerificationError:
        raise
    except OSError as exc:
        raise StagingVerificationError(
            f"cannot open partial staging checkpoint: {layout.partial_path}"
        ) from exc
    return checkpoint


def iter_partial_staging_records(
    layout: StagingLayout,
    checkpoint: DurableCheckpoint,
) -> Iterator[LichessStagingRecord]:
    layout = _checked_layout(layout)
    checkpoint = verify_partial_checkpoint(layout, checkpoint)
    _regular_nonlink_file(layout.partial_path, "partial staging payload")
    digest = hashlib.sha256()
    record_count = 0
    byte_offset = 0
    try:
        with layout.partial_path.open("rb", buffering=0) as stream:
            while record_count < checkpoint.record_count:
                remaining = checkpoint.byte_offset - byte_offset
                if remaining <= 0:
                    raise StagingVerificationError(
                        "durable checkpoint record count exceeds its byte offset"
                    )
                line = stream.readline(min(MAX_RECORD_BYTES + 1, remaining))
                if not line:
                    raise StagingVerificationError(
                        "durable checkpoint prefix is truncated"
                    )
                if len(line) > remaining or not line.endswith(b"\n"):
                    raise StagingVerificationError(
                        "durable checkpoint offset is not a record boundary"
                    )
                payload_line = line[:-1]
                if len(payload_line) > MAX_RECORD_BYTES:
                    raise StagingVerificationError(
                        "durable checkpoint prefix record exceeds the 16 MiB limit"
                    )
                record = parse_staging_record_line(
                    payload_line, line_number=record_count + 1
                )
                digest.update(line)
                record_count += 1
                byte_offset += len(line)
                yield record

            if (
                record_count != checkpoint.record_count
                or byte_offset != checkpoint.byte_offset
                or digest.hexdigest() != checkpoint.prefix_sha256
            ):
                raise StagingVerificationError(
                    "partial staging payload changed while reading checkpointed records"
                )
    except StagingVerificationError:
        raise
    except (OSError, StagingRecordError) as exc:
        if isinstance(exc, StagingRecordError):
            raise StagingVerificationError(str(exc)) from exc
        raise StagingVerificationError(
            f"cannot sequentially read partial staging payload: {layout.partial_path}"
        ) from exc


def _seal_payload(metadata: ChunkFinalizationMetadata) -> bytes:
    return _canonical_json(
        {
            "seal_format_version": SEAL_FORMAT_VERSION,
            "run_uuid": metadata.run_uuid,
            "chunk_sequence": metadata.chunk_sequence,
            "record_count": metadata.record_count,
            "payload_byte_length": metadata.payload_byte_length,
            "sha256": metadata.sha256,
            "first_id": metadata.first_id,
            "last_id": metadata.last_id,
            "payload_format_version": metadata.payload_format_version,
        },
        StagingSealError,
        "seal metadata",
    )


def _read_seal(layout: StagingLayout) -> ChunkFinalizationMetadata:
    layout = _checked_layout(layout)
    seal_info = _regular_nonlink_file(layout.seal_path, "chunk seal")
    if seal_info.st_size > 1024 * 1024:
        raise StagingPublishError("chunk seal exceeds 1 MiB")
    try:
        payload = layout.seal_path.read_bytes()
    except OSError as exc:
        raise StagingPublishError(f"cannot read chunk seal: {layout.seal_path}") from exc
    data = _strict_object(payload, "chunk seal", StagingPublishError)
    if set(data) != {
        "seal_format_version",
        "run_uuid",
        "chunk_sequence",
        "record_count",
        "payload_byte_length",
        "sha256",
        "first_id",
        "last_id",
        "payload_format_version",
    }:
        raise StagingPublishError("chunk seal has missing or unsupported fields")
    if (
        isinstance(data["seal_format_version"], bool)
        or not isinstance(data["seal_format_version"], int)
        or data["seal_format_version"] != SEAL_FORMAT_VERSION
    ):
        raise StagingPublishError("unsupported chunk seal format version")
    if not isinstance(data["run_uuid"], str):
        raise StagingPublishError("chunk seal run UUID is invalid")
    try:
        run_uuid = validate_run_uuid(data["run_uuid"])
    except StagingPathError as exc:
        raise StagingPublishError("chunk seal run UUID is invalid") from exc
    numeric = (
        "chunk_sequence",
        "record_count",
        "payload_byte_length",
        "payload_format_version",
    )
    for key in numeric:
        if isinstance(data[key], bool) or not isinstance(data[key], int):
            raise StagingPublishError(f"chunk seal field {key} must be an integer")
    metadata = ChunkFinalizationMetadata(
        run_uuid=run_uuid,
        chunk_sequence=data["chunk_sequence"],
        record_count=data["record_count"],
        payload_byte_length=data["payload_byte_length"],
        sha256=data["sha256"],
        first_id=data["first_id"],
        last_id=data["last_id"],
        payload_format_version=data["payload_format_version"],
    )
    manifest = _validate_finalization_metadata(layout, metadata)
    if metadata.record_count == 0:
        raise StagingPublishError("empty chunk seal is invalid")
    expected = _canonical_json(
        {
            "seal_format_version": SEAL_FORMAT_VERSION,
            "run_uuid": metadata.run_uuid,
            "chunk_sequence": metadata.chunk_sequence,
            "record_count": metadata.record_count,
            "payload_byte_length": metadata.payload_byte_length,
            "sha256": metadata.sha256,
            "first_id": metadata.first_id,
            "last_id": metadata.last_id,
            "payload_format_version": metadata.payload_format_version,
        },
        StagingPublishError,
        "chunk seal",
    )
    if expected != payload:
        raise StagingPublishError("chunk seal is not normalized compact JSON")
    if (
        manifest.run_uuid != layout.run_uuid
        or manifest.chunk_sequence != layout.chunk_sequence
    ):
        raise StagingPublishError("chunk seal identity mismatch")
    return metadata


def _persist_seal(layout: StagingLayout, metadata: ChunkFinalizationMetadata) -> None:
    if metadata.record_count == 0:
        raise StagingSealError("empty staging chunks cannot be sealed")
    payload = _seal_payload(metadata)
    if layout.seal_path.exists() or layout.seal_path.is_symlink():
        existing = _read_seal(layout)
        if existing != metadata:
            raise StagingSealError("a conflicting chunk seal already exists")
        return
    fd: int | None = None
    temp: Path | None = None
    try:
        fd, temp_name = tempfile.mkstemp(
            dir=str(layout.run_dir),
            prefix=f".{layout.seal_path.name}.",
            suffix=".tmp",
        )
        temp = Path(temp_name)
        with os.fdopen(fd, "wb", buffering=0) as stream:
            fd = None
            written = 0
            while written < len(payload):
                amount = stream.write(payload[written:])
                if amount is None or amount <= 0:
                    raise StagingSealError("short write while preparing chunk seal")
                written += amount
        _fsync_file(temp)
        _publish_no_replace(temp, layout.seal_path)
    except StagingError:
        raise
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        raise StagingSealError(
            f"cannot persist chunk seal; retained temporary {temp}"
        ) from exc


def _write_manifest_temp(layout: StagingLayout, payload: bytes) -> Path:
    fd: int | None = None
    temp: Path | None = None
    try:
        fd, temp_name = tempfile.mkstemp(
            dir=str(layout.run_dir),
            prefix=f".{layout.manifest_path.name}.",
            suffix=".tmp",
        )
        temp = Path(temp_name)
        with os.fdopen(fd, "wb", buffering=0) as stream:
            fd = None
            view = memoryview(payload)
            written = 0
            while written < len(view):
                amount = stream.write(view[written:])
                if amount is None or amount <= 0:
                    raise StagingPublishError(
                        "short write while preparing staging manifest"
                    )
                written += amount
        _fsync_file(temp)
        return temp
    except (StagingSealError, StagingPublishError) as exc:
        if isinstance(exc, StagingPublishError):
            raise
        raise StagingPublishError(
            f"cannot synchronize staging manifest temporary file; retained {temp}"
        ) from exc
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        raise StagingPublishError(
            f"cannot prepare staging manifest temporary file in {layout.run_dir}; "
            f"retained {temp}"
        ) from exc


def _validate_finalization_metadata(
    layout: StagingLayout,
    metadata: ChunkFinalizationMetadata,
) -> ChunkManifest:
    if not isinstance(metadata, ChunkFinalizationMetadata):
        raise StagingManifestError("invalid chunk finalization metadata")
    if not isinstance(metadata.run_uuid, str) or metadata.run_uuid != layout.run_uuid:
        raise StagingManifestError("finalization run identity mismatch")
    if (
        isinstance(metadata.chunk_sequence, bool)
        or not isinstance(metadata.chunk_sequence, int)
        or metadata.chunk_sequence != layout.chunk_sequence
    ):
        raise StagingManifestError("finalization chunk identity mismatch")
    if (
        isinstance(metadata.record_count, bool)
        or not isinstance(metadata.record_count, int)
        or metadata.record_count < 0
    ):
        raise StagingManifestError("invalid finalization record count")
    if (
        isinstance(metadata.payload_byte_length, bool)
        or not isinstance(metadata.payload_byte_length, int)
        or metadata.payload_byte_length < 0
    ):
        raise StagingManifestError("invalid finalization payload byte length")
    if (
        isinstance(metadata.payload_format_version, bool)
        or not isinstance(metadata.payload_format_version, int)
        or metadata.payload_format_version != PAYLOAD_FORMAT_VERSION
    ):
        raise StagingManifestError("unsupported finalization payload format")
    if (
        not isinstance(metadata.sha256, str)
        or len(metadata.sha256) != 64
        or metadata.sha256 != metadata.sha256.lower()
        or any(char not in "0123456789abcdef" for char in metadata.sha256)
    ):
        raise StagingManifestError("invalid finalization SHA-256")
    if metadata.record_count == 0:
        raise StagingManifestError("empty chunks cannot be finalized or published")
    else:
        if not isinstance(metadata.first_id, str) or not isinstance(metadata.last_id, str):
            raise StagingManifestError(
                "non-empty finalization requires first/last IDs"
            )
        for game_id in (metadata.first_id, metadata.last_id):
            try:
                normalize_staging_record(
                    {"id": game_id, "createdAt": 0, "pgn": "placeholder"}
                )
            except StagingRecordError as exc:
                raise StagingManifestError(
                    "finalization contains an invalid game ID"
                ) from exc
    return ChunkManifest(
        manifest_format_version=MANIFEST_FORMAT_VERSION,
        run_uuid=layout.run_uuid,
        chunk_sequence=layout.chunk_sequence,
        record_count=metadata.record_count,
        payload_byte_length=metadata.payload_byte_length,
        sha256=metadata.sha256,
        first_id=metadata.first_id,
        last_id=metadata.last_id,
        payload_format_version=metadata.payload_format_version,
    )


def _check_payload_metadata(
    payload: _PayloadVerification,
    manifest: ChunkManifest,
) -> None:
    if payload.record_count != manifest.record_count:
        raise StagingPublishError("sealed payload record count mismatch")
    if payload.payload_byte_length != manifest.payload_byte_length:
        raise StagingPublishError("sealed payload length mismatch")
    if payload.sha256 != manifest.sha256:
        raise StagingPublishError("sealed payload checksum mismatch")
    if payload.first_id != manifest.first_id or payload.last_id != manifest.last_id:
        raise StagingPublishError("sealed payload first/last ID mismatch")


def _reconcile_posix_duplicate_payload(
    layout: StagingLayout,
    manifest: ChunkManifest,
) -> None:
    """Reconcile a POSIX link/unlink interruption without deleting distinct data."""
    with _chunk_operation_lock(layout):
        try:
            _regular_nonlink_file(layout.partial_path, "partial staging payload")
            _regular_nonlink_file(layout.payload_path, "final staging payload")
            if not os.path.samefile(layout.partial_path, layout.payload_path):
                raise StagingPublishError(
                    "partial and final payload are distinct files; refusing reconciliation"
                )
            sealed = _read_seal(layout)
            expected = _validate_finalization_metadata(layout, sealed)
            if expected != manifest:
                raise StagingPublishError(
                    "partial/final payload identity disagrees with durable seal"
                )
            payload = _verify_payload_file(layout.payload_path)
            _check_payload_metadata(payload, manifest)

            # Recheck immediately before cleanup. The lock excludes cooperating
            # application operations, while an arbitrary same-user process can
            # still replace a pathname after the check.
            _regular_nonlink_file(layout.partial_path, "partial staging payload")
            _regular_nonlink_file(layout.payload_path, "final staging payload")
            if not os.path.samefile(layout.partial_path, layout.payload_path):
                raise StagingPublishError(
                    "partial/final payload replacement detected; refusing reconciliation"
                )
        except StagingPublishError:
            raise
        except StagingError as exc:
            raise StagingPublishError(
                f"cannot validate duplicate POSIX publication names: {exc}"
            ) from exc
        except OSError as exc:
            raise StagingPublishError(
                f"cannot compare duplicate POSIX publication names: {exc}"
            ) from exc

        try:
            _unlink_source(layout.partial_path)
        except OSError as exc:
            raise StagingPublishError(
                "matching hard-link source could not be removed; both names retained"
            ) from exc


def _publish_manifest_unlocked(layout: StagingLayout, manifest: ChunkManifest) -> ChunkManifest:
    if layout.manifest_path.exists() or layout.manifest_path.is_symlink():
        try:
            verified = verify_chunk(layout)
        except StagingError as exc:
            raise StagingPublishError(
                f"existing manifest/payload cannot be adopted: {exc}"
            ) from exc
        if verified.manifest != manifest:
            raise StagingPublishError("existing manifest conflicts with sealed metadata")
        return verified.manifest

    temp_manifest = _write_manifest_temp(layout, manifest.to_payload())
    try:
        _publish_no_replace(temp_manifest, layout.manifest_path)
    except StagingPublishError:
        if layout.manifest_path.exists():
            try:
                verified = verify_chunk(layout)
            except StagingError as exc:
                raise StagingPublishError(
                    f"racing manifest publication cannot be adopted: {exc}"
                ) from exc
            if verified.manifest == manifest:
                return verified.manifest
        raise
    try:
        verified = verify_chunk(layout)
    except StagingError as exc:
        raise StagingPublishError(
            f"published artifacts failed verification: {exc}"
        ) from exc
    if verified.manifest != manifest:
        raise StagingPublishError("published manifest differs from sealed metadata")
    return verified.manifest


def _publish_manifest(layout: StagingLayout, manifest: ChunkManifest) -> ChunkManifest:
    with _chunk_operation_lock(layout):
        return _publish_manifest_unlocked(layout, manifest)


def _unlink_seal(layout: StagingLayout) -> None:
    layout.seal_path.unlink()


def _cleanup_verified_seal(layout: StagingLayout) -> None:
    try:
        _unlink_seal(layout)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise StagingPublishError(
            f"chunk is published and verified, but its seal remains for recovery: {exc}"
        ) from exc


def _publish_sealed_chunk_unlocked(
    layout: StagingLayout,
    metadata: ChunkFinalizationMetadata,
) -> ChunkManifest:
    manifest = _validate_finalization_metadata(layout, metadata)
    if metadata.record_count == 0:
        raise StagingPublishError("empty chunks cannot be published")
    sealed = _read_seal(layout)
    if sealed != metadata:
        raise StagingPublishError("durable seal disagrees with finalization metadata")

    partial_exists = layout.partial_path.exists() or layout.partial_path.is_symlink()
    payload_exists = layout.payload_path.exists() or layout.payload_path.is_symlink()
    if partial_exists and payload_exists:
        if _is_windows():
            raise StagingPublishError(
                "both partial and final payload exist on Windows; refusing ambiguous recovery"
            )
        _reconcile_posix_duplicate_payload(layout, manifest)
        partial_exists = False
        payload_exists = True

    if partial_exists:
        try:
            _regular_nonlink_file(layout.partial_path, "sealed staging payload")
            partial = _verify_payload_file(layout.partial_path)
        except StagingError as exc:
            raise StagingPublishError(f"sealed partial payload is invalid: {exc}") from exc
        _check_payload_metadata(partial, manifest)
        try:
            _publish_no_replace(layout.partial_path, layout.payload_path)
        except StagingPublishError as exc:
            if not layout.payload_path.exists():
                raise
            if layout.partial_path.exists() or layout.partial_path.is_symlink():
                if _is_windows():
                    raise StagingPublishError(
                        "payload publication failed with both Windows names present; "
                        "refusing ambiguous recovery"
                    ) from exc
                _reconcile_posix_duplicate_payload(layout, manifest)
            else:
                try:
                    adopted = _verify_payload_file(layout.payload_path)
                    _check_payload_metadata(adopted, manifest)
                except StagingError as verify_exc:
                    raise StagingPublishError(
                        f"payload publication conflict cannot be adopted: {verify_exc}"
                    ) from exc
    elif payload_exists:
        try:
            _regular_nonlink_file(layout.payload_path, "final staging payload")
            final = _verify_payload_file(layout.payload_path)
        except StagingError as exc:
            raise StagingPublishError(f"final payload cannot be adopted: {exc}") from exc
        _check_payload_metadata(final, manifest)
    else:
        raise StagingPublishError(
            "sealed chunk has neither partial nor final payload to publish"
        )

    published = _publish_manifest(layout, manifest)
    _cleanup_verified_seal(layout)
    return published


def _publish_sealed_chunk(
    layout: StagingLayout,
    metadata: ChunkFinalizationMetadata,
) -> ChunkManifest:
    with _chunk_operation_lock(layout):
        return _publish_sealed_chunk_unlocked(layout, metadata)


def publish_chunk(
    layout: StagingLayout,
    metadata: ChunkFinalizationMetadata,
) -> ChunkManifest:
    try:
        layout = _checked_layout(layout)
        return _publish_sealed_chunk(layout, metadata)
    except StagingPublishError:
        raise
    except StagingError as exc:
        raise StagingPublishError(f"cannot publish sealed chunk: {exc}") from exc
    except OSError as exc:
        raise StagingPublishError(f"filesystem error while publishing chunk: {exc}") from exc


def _recover_chunk_unlocked(layout: StagingLayout) -> VerifiedChunk:
    """Validate a durable seal and idempotently finish/adopt its publication."""
    try:
        layout = _checked_layout(layout)
        if not layout.seal_path.exists() and not layout.seal_path.is_symlink():
            if not layout.payload_path.exists() or not layout.manifest_path.exists():
                raise StagingPublishError(
                    "chunk has no seal for recovery and is not fully published"
                )
            return verify_chunk(layout)
        metadata = _read_seal(layout)
        _publish_sealed_chunk(layout, metadata)
        return verify_chunk(layout)
    except StagingPublishError:
        raise
    except StagingError as exc:
        raise StagingPublishError(f"cannot recover sealed chunk: {exc}") from exc
    except OSError as exc:
        raise StagingPublishError(f"filesystem error while recovering chunk: {exc}") from exc


def recover_chunk(layout: StagingLayout) -> VerifiedChunk:
    layout = _checked_layout(layout)
    with _chunk_operation_lock(layout):
        return _recover_chunk_unlocked(layout)


recover_or_adopt_chunk = recover_chunk
adopt_chunk = recover_chunk


publish_staging_chunk = publish_chunk


def verify_chunk_layout(
    staging_root: str | os.PathLike[str],
    run_uuid: str,
    chunk_sequence: int,
) -> VerifiedChunk:
    return verify_staging_chunk(staging_layout(staging_root, run_uuid, chunk_sequence))
