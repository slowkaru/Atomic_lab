from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import sqlite3
import sys
import traceback
import uuid
from contextlib import contextmanager
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from atomic_lab.storage import backup as backup_store
from atomic_lab.storage.database import (
    Database,
    SCHEMA_VERSION,
    _issue_private_migration_capability,
)
from atomic_lab.storage.private_migration_staging import (
    StagingProvisionError,
    StagingRootPin,
)


MANIFEST_FORMAT = "atomic-lab-private-migration-v1"

GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x0080
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
CREATE_NEW = 1
FILE_DISPOSITION_INFO_CLASS = 4
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_DIRECTORY = 0x10
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF


class PrivateMigrationError(RuntimeError):
    pass


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", FILETIME),
        ("ftLastAccessTime", FILETIME),
        ("ftLastWriteTime", FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


def _normalized_absolute(path: str | Path) -> str:
    raw = os.path.expanduser(os.fspath(path))
    if not os.path.isabs(raw):
        raise PrivateMigrationError(f"Manifest paths must be absolute: {raw}")
    normalized = os.path.normcase(os.path.abspath(raw))
    if os.path.splitdrive(normalized)[0] == "":
        raise PrivateMigrationError(f"Manifest path is not on a local drive: {normalized}")
    return normalized


def _canonical_run_id(value: object) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise PrivateMigrationError("Run ID must be a valid UUID") from exc


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _windows_api():
    if os.name != "nt":
        raise PrivateMigrationError("Windows file identity pinning requires Windows.")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    kernel32.GetVolumePathNameW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    kernel32.GetVolumePathNameW.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(BY_HANDLE_FILE_INFORMATION),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL
    kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel32.FlushFileBuffers.restype = wintypes.BOOL
    kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.SetFilePointerEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong),
        wintypes.DWORD,
    ]
    kernel32.SetFilePointerEx.restype = wintypes.BOOL
    return kernel32


def _winerror(operation: str, path: str) -> OSError:
    code = ctypes.get_last_error()
    return OSError(code, f"{operation} failed for {path!r}: {ctypes.FormatError(code).strip()}")


def _reject_reparse_components(path: str | Path) -> str:
    kernel32 = _windows_api()
    absolute = _normalized_absolute(path)
    if absolute.startswith("\\\\"):
        raise PrivateMigrationError(f"UNC/network paths are not accepted: {absolute}")
    drive, tail = os.path.splitdrive(absolute)
    current = drive + os.sep
    for component in [part for part in tail.split(os.sep) if part]:
        current = os.path.join(current, component)
        attrs = int(kernel32.GetFileAttributesW(current))
        if attrs == INVALID_FILE_ATTRIBUTES:
            code = ctypes.get_last_error()
            raise OSError(code, f"GetFileAttributesW failed for {current}")
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            raise PrivateMigrationError(
                f"Reparse-point redirection is not accepted: {current}"
            )
    return absolute


def _open_private_handle(kernel32, path: str):
    handle = kernel32.CreateFileW(
        path,
        GENERIC_READ | FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise _winerror("CreateFileW", path)
    return handle


def _open_directory_pin(kernel32, path: str):
    handle = kernel32.CreateFileW(
        path,
        FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise _winerror("CreateFileW(directory pin)", path)
    return handle


def _file_identity(kernel32, handle, path: str) -> dict[str, object]:
    info = BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise _winerror("GetFileInformationByHandle", path)
    if info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT):
        raise PrivateMigrationError(f"Private migration input is not a regular file: {path}")
    if int(info.nNumberOfLinks) != 1:
        raise PrivateMigrationError(
            f"Hard-linked private migration input is not accepted: {path}"
        )
    capacity = 32768
    buffer = ctypes.create_unicode_buffer(capacity)
    length = kernel32.GetFinalPathNameByHandleW(handle, buffer, capacity, 0)
    if length == 0 or length >= capacity:
        raise _winerror("GetFinalPathNameByHandleW", path)
    size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
    file_id = f"{info.nFileIndexHigh:08X}{info.nFileIndexLow:08X}"
    return {
        "canonical_path": str(buffer.value),
        "volume_serial": int(info.dwVolumeSerialNumber),
        "file_id": file_id,
        "size": size,
    }


def _same_file_object(left: Mapping[str, object], right: Mapping[str, object]) -> bool:
    return all(
        left.get(field) == right.get(field)
        for field in ("canonical_path", "volume_serial", "file_id")
    )


def _write_preserved_chunk(
    kernel32,
    destination_handle,
    buffer,
    length: int,
    destination: Path,
) -> None:
    written = wintypes.DWORD()
    if not kernel32.WriteFile(
        destination_handle,
        buffer,
        length,
        ctypes.byref(written),
        None,
    ):
        raise _winerror("WriteFile(destination)", str(destination))
    if written.value != length:
        raise PrivateMigrationError(f"Short write while preserving {destination}")


def _directory_identity(kernel32, handle, path: str) -> dict[str, object]:
    info = BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise _winerror("GetFileInformationByHandle(directory)", path)
    if not info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY:
        raise PrivateMigrationError(f"Expected a directory identity pin: {path}")
    if info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
        raise PrivateMigrationError(f"Directory is a reparse point: {path}")
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
    if length == 0 or length >= len(buffer):
        raise _winerror("GetFinalPathNameByHandleW(directory)", path)
    return {
        "canonical_path": str(buffer.value),
        "volume_serial": int(info.dwVolumeSerialNumber),
        "file_id": f"{info.nFileIndexHigh:08X}{info.nFileIndexLow:08X}",
    }


def _sha256_handle(kernel32, handle, path: str) -> str:
    position = ctypes.c_longlong()
    if not kernel32.SetFilePointerEx(handle, 0, ctypes.byref(position), 0):
        raise _winerror("SetFilePointerEx", path)
    digest = hashlib.sha256()
    while True:
        buffer = ctypes.create_string_buffer(1024 * 1024)
        read_count = wintypes.DWORD()
        if not kernel32.ReadFile(
            handle,
            buffer,
            len(buffer),
            ctypes.byref(read_count),
            None,
        ):
            raise _winerror("ReadFile", path)
        if read_count.value == 0:
            break
        digest.update(buffer.raw[: read_count.value])
    return digest.hexdigest().upper()


def windows_sddl(path: str | Path) -> str:
    """Return the Windows DACL/owner/group SDDL for an explicit ACL comparison."""
    if os.name != "nt":
        return ""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    OWNER_SECURITY_INFORMATION = 0x00000001
    GROUP_SECURITY_INFORMATION = 0x00000002
    DACL_SECURITY_INFORMATION = 0x00000004
    SE_DACL_PRESENT = 0x00000004
    SDDL_REVISION_1 = 1
    sd = ctypes.c_void_p()
    code = advapi32.GetNamedSecurityInfoW(
        str(path),
        1,
        OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(sd),
        None,
    )
    if code != 0:
        raise PrivateMigrationError(f"GetNamedSecurityInfoW failed for {path}: error {code}")
    output = wintypes.LPWSTR()
    try:
        if not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd,
            SDDL_REVISION_1,
            OWNER_SECURITY_INFORMATION
            | GROUP_SECURITY_INFORMATION
            | DACL_SECURITY_INFORMATION
            | SE_DACL_PRESENT,
            ctypes.byref(output),
            None,
        ):
            raise PrivateMigrationError(f"Could not convert ACL to SDDL for {path}")
        return str(output.value)
    finally:
        if output:
            kernel32.LocalFree(output)
        if sd:
            kernel32.LocalFree(sd)


def compare_windows_acls(left: str | Path, right: str | Path) -> bool:
    return windows_sddl(left) == windows_sddl(right)


class WindowsIdentityPin:
    def __init__(self, path: str | Path, manifest: Mapping[str, object]) -> None:
        self.path = Path(path)
        self.manifest = manifest
        self.kernel32 = None
        self.handle = None
        self.identity: dict[str, object] | None = None
        self.directory_handles: list[tuple[Path, object, dict[str, object]]] = []

    def __enter__(self) -> "WindowsIdentityPin":
        if os.name != "nt":
            self.verify()
            return self
        self.kernel32 = _windows_api()
        absolute = _reject_reparse_components(self.path)
        try:
            current = Path(absolute).anchor
            directory_paths = [Path(current)]
            for component in Path(absolute).parent.parts[1:]:
                current = os.path.join(current, component)
                directory_paths.append(Path(current))
            for directory in directory_paths:
                directory_text = str(directory)
                handle = _open_directory_pin(self.kernel32, directory_text)
                try:
                    identity = _directory_identity(
                        self.kernel32,
                        handle,
                        directory_text,
                    )
                    expected = "\\\\?\\" + os.path.abspath(directory_text)
                    if str(identity["canonical_path"]).casefold() != expected.casefold():
                        raise PrivateMigrationError(
                            f"Directory identity changed during pin: {directory_text}"
                        )
                    if int(identity["volume_serial"]) != int(
                        self.manifest["volume_serial"]
                    ):
                        raise PrivateMigrationError(
                            "Private database directory is on another volume"
                        )
                    self.directory_handles.append((directory, handle, identity))
                except BaseException:
                    self.kernel32.CloseHandle(handle)
                    raise

            self.handle = _open_private_handle(self.kernel32, absolute)
            self.identity = _file_identity(self.kernel32, self.handle, absolute)
            canonical = str(self.identity["canonical_path"])
            if canonical.casefold() != ("\\\\?\\" + absolute).casefold():
                raise PrivateMigrationError(
                    f"Private database canonical path changed: {canonical}"
                )
            self.verify()
        except BaseException:
            if self.handle is not None:
                self.kernel32.CloseHandle(self.handle)
            self.handle = None
            self._close_directories()
            raise
        return self

    def verify(self, *, verify_content: bool = True) -> dict[str, object]:
        if os.name == "nt":
            if self.handle is None or self.identity is None:
                raise PrivateMigrationError("Windows database identity pin is not held")
            current_identity = _file_identity(
                self.kernel32,
                self.handle,
                str(self.path),
            )
            identity_fields = ("canonical_path", "volume_serial", "file_id")
            if any(
                current_identity[field] != self.identity[field]
                for field in identity_fields
            ):
                raise PrivateMigrationError(
                    "Pinned database file identity changed during migration"
                )
            for directory, handle, expected_identity in self.directory_handles:
                actual_identity = _directory_identity(
                    self.kernel32,
                    handle,
                    str(directory),
                )
                if actual_identity != expected_identity:
                    raise PrivateMigrationError(
                        f"Pinned directory identity changed: {directory}"
                    )
            sha256 = (
                _sha256_handle(self.kernel32, self.handle, str(self.path))
                if verify_content
                else str(self.manifest["sha256"]).upper()
            )
        else:
            if not self.path.is_file() or self.path.is_symlink():
                raise PrivateMigrationError("Private migration input is not a regular file")
            sha256 = (
                _sha256(self.path)
                if verify_content
                else str(self.manifest["sha256"]).upper()
            )
            size = self.path.stat().st_size
        if os.name == "nt":
            size = int(self.identity["size"])
        if verify_content and sha256 != str(self.manifest["sha256"]).upper():
            raise PrivateMigrationError("Private migration database SHA-256 changed")
        if verify_content and size != int(self.manifest["size"]):
            raise PrivateMigrationError("Private migration database size changed")
        if os.name == "nt":
            if self.identity is None:
                raise PrivateMigrationError("Windows identity pin is not held")
            if int(self.identity["volume_serial"]) != int(self.manifest["volume_serial"]):
                raise PrivateMigrationError("Private database volume serial changed")
            if str(self.identity["file_id"]).upper() != str(
                self.manifest["file_id"]
            ).upper():
                raise PrivateMigrationError("Private database file ID changed")
            if int(self.identity["size"]) != size:
                raise PrivateMigrationError("Private database identity size changed")
        return {
            "sha256": sha256,
            "size": size,
            **(dict(self.identity or {})),
        }

    def issue_capability(self):
        identity = self.verify()
        return _issue_private_migration_capability(
            run_id=str(self.manifest["run_id"]),
            canonical_path=str(self.path),
            volume_serial=int(self.manifest["volume_serial"]),
            file_id=str(self.manifest["file_id"]),
            sha256=str(identity["sha256"]),
            staging_root=str(self.manifest["staging_root"]),
            original_path=str(self.manifest["original_database_path"]),
            verify_identity=lambda: self.verify(verify_content=False),
        )

    def release_database_pin(self) -> None:
        if self.handle is not None and self.kernel32 is not None:
            if not self.kernel32.CloseHandle(self.handle):
                raise _winerror("CloseHandle", str(self.path))
            self.handle = None

    def reacquire_database_pin_exclusive(self) -> list[tuple[Path, object]]:
        if os.name != "nt":
            return []
        self.release_database_pin()
        handles = []
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(str(self.path) + suffix)
            if not path.exists():
                continue
            absolute = _reject_reparse_components(path)
            handle = self.kernel32.CreateFileW(
                absolute,
                GENERIC_READ | FILE_READ_ATTRIBUTES,
                0,
                None,
                OPEN_EXISTING,
                FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if handle == wintypes.HANDLE(-1).value:
                for _path, opened in reversed(handles):
                    self.kernel32.CloseHandle(opened)
                raise _winerror("CreateFileW(exclusive recovery pin)", absolute)
            try:
                identity = _file_identity(self.kernel32, handle, absolute)
                if suffix == "" and any(
                    identity[field] != self.identity[field]
                    for field in ("canonical_path", "volume_serial", "file_id")
                ):
                    raise PrivateMigrationError(
                        "Database identity changed before failure preservation"
                    )
                handles.append((path, handle))
            except BaseException:
                self.kernel32.CloseHandle(handle)
                for _path, opened in reversed(handles):
                    self.kernel32.CloseHandle(opened)
                raise
        return handles

    def _close_directories(self) -> None:
        while self.directory_handles:
            _path, handle, _identity = self.directory_handles.pop()
            if not self.kernel32.CloseHandle(handle):
                raise _winerror("CloseHandle(directory pin)", str(_path))

    def __exit__(self, exc_type, exc, traceback) -> None:
        try:
            self.release_database_pin()
        finally:
            if self.kernel32 is not None:
                self._close_directories()


def validate_run_manifest(
    manifest_path: str | Path,
    *,
    run_id: str | None = None,
    original_database_path: str | Path | None = None,
    _staging_pin: StagingRootPin | None = None,
) -> dict[str, object]:
    if run_id is not None:
        _canonical_run_id(run_id)
    manifest_file = Path(manifest_path)
    filename_prefix = "migration-manifest-"
    if not manifest_file.name.startswith(filename_prefix) or not manifest_file.name.endswith(".json"):
        raise PrivateMigrationError("Run manifest filename must contain a UUID")
    filename_run_id = manifest_file.name[len(filename_prefix) : -len(".json")]
    canonical_filename_run_id = _canonical_run_id(filename_run_id)
    if _staging_pin is None:
        try:
            with StagingRootPin() as staging_pin:
                return validate_run_manifest(
                    manifest_path,
                    run_id=run_id,
                    original_database_path=original_database_path,
                    _staging_pin=staging_pin,
                )
        except StagingProvisionError as exc:
            raise PrivateMigrationError(str(exc)) from exc
    _staging_pin.contained_path(manifest_file, label="Run manifest")
    if manifest_file.is_symlink() or not manifest_file.is_file():
        raise PrivateMigrationError("Run manifest must be a regular private file")
    try:
        payload = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PrivateMigrationError(f"Invalid run manifest: {exc}") from exc
    if not isinstance(payload, dict):
        raise PrivateMigrationError("Run manifest must contain a JSON object")
    required = {
        "format",
        "run_id",
        "original_database_path",
        "private_database_path",
        "canonical_database_path",
        "staging_root",
        "volume_serial",
        "file_id",
        "size",
        "sha256",
    }
    missing = sorted(required - set(payload))
    if missing:
        raise PrivateMigrationError(f"Run manifest missing fields: {', '.join(missing)}")
    if payload["format"] != MANIFEST_FORMAT:
        raise PrivateMigrationError("Run manifest format is not authorized")
    canonical_run_id = _canonical_run_id(payload["run_id"])
    if run_id is not None and canonical_run_id != _canonical_run_id(run_id):
        raise PrivateMigrationError("Run manifest run ID does not match")
    if canonical_filename_run_id != canonical_run_id:
        raise PrivateMigrationError("Run manifest filename does not match its UUID")
    try:
        payload["volume_serial"] = int(payload["volume_serial"])
        payload["size"] = int(payload["size"])
    except (TypeError, ValueError) as exc:
        raise PrivateMigrationError("Run manifest identity numbers are invalid") from exc
    payload["sha256"] = str(payload["sha256"]).upper()
    payload["file_id"] = str(payload["file_id"]).upper()
    if len(payload["sha256"]) != 64:
        raise PrivateMigrationError("Run manifest has an invalid SHA-256")

    original = _normalized_absolute(payload["original_database_path"])
    private = _normalized_absolute(payload["private_database_path"])
    staging_root = _normalized_absolute(payload["staging_root"])
    try:
        approved_root = _staging_pin.require_root(staging_root)
        if Path(manifest_file).parent.resolve(strict=True) != approved_root:
            raise PrivateMigrationError("Run manifest must be directly under its staging root")
        private_candidate = _staging_pin.contained_path(
            private,
            label="Private database",
        )
        if not Path(private_candidate).parent.is_dir():
            raise PrivateMigrationError("Private database parent directory is missing")
        _staging_pin.ensure_directory(Path(private_candidate).parent)
    except StagingProvisionError as exc:
        raise PrivateMigrationError(str(exc)) from exc
    if original == private:
        raise PrivateMigrationError("Original and private database paths must differ")
    if os.path.normcase(original) == os.path.normcase(private):
        raise PrivateMigrationError("The original database path is not allowed")

    private_path = Path(private)
    if private_path.is_symlink() or not private_path.is_file():
        raise PrivateMigrationError("Private database must be a regular file")
    try:
        private_path.relative_to(Path(staging_root))
    except ValueError as exc:
        raise PrivateMigrationError("Private database is outside its staging root") from exc
    if os.name == "nt":
        reparse_free_private = _reject_reparse_components(private)
        expected_canonical = "\\\\?\\" + reparse_free_private
        if str(payload["canonical_database_path"]).casefold() != expected_canonical.casefold():
            raise PrivateMigrationError(
                "Run manifest canonical database path does not match"
            )
        kernel32 = _windows_api()
        handle = _open_private_handle(kernel32, reparse_free_private)
        try:
            identity = _file_identity(kernel32, handle, reparse_free_private)
            if identity["canonical_path"].casefold() != expected_canonical.casefold():
                raise PrivateMigrationError("Private database canonical identity mismatch")
            if int(identity["volume_serial"]) != int(payload["volume_serial"]):
                raise PrivateMigrationError(
                    "Private database volume serial does not match the run manifest"
                )
            if str(identity["file_id"]).upper() != str(payload["file_id"]).upper():
                raise PrivateMigrationError(
                    "Private database file ID does not match the run manifest"
                )
            if int(identity["size"]) != int(payload["size"]):
                raise PrivateMigrationError(
                    "Private database size does not match the run manifest"
                )
            if _sha256_handle(kernel32, handle, reparse_free_private) != str(
                payload["sha256"]
            ).upper():
                raise PrivateMigrationError(
                    "Private database SHA-256 does not match the run manifest"
                )
        finally:
            kernel32.CloseHandle(handle)
    elif str(payload["canonical_database_path"]) != private:
        raise PrivateMigrationError(
            "Run manifest canonical database path does not match"
        )

    if original_database_path is not None:
        claimed_original = _normalized_absolute(original_database_path)
        if claimed_original != original:
            raise PrivateMigrationError("Run manifest original database path mismatch")
    if Path(original).exists() and Path(private).exists():
        try:
            if os.path.samefile(original, private):
                raise PrivateMigrationError(
                    "The private database resolves to the original database path"
                )
        except OSError as exc:
            raise PrivateMigrationError(
                f"Could not compare original and private database identities: {exc}"
            ) from exc

    payload["private_database_path"] = private
    payload["original_database_path"] = original
    payload["staging_root"] = staging_root
    return payload


def create_run_manifest(
    *,
    run_id: str,
    original_database_path: str | Path,
    private_database_path: str | Path,
    staging_root: str | Path,
    _staging_pin: StagingRootPin | None = None,
) -> dict[str, object]:
    canonical_run_id = _canonical_run_id(run_id)
    if _staging_pin is None:
        try:
            with StagingRootPin() as staging_pin:
                return create_run_manifest(
                    run_id=run_id,
                    original_database_path=original_database_path,
                    private_database_path=private_database_path,
                    staging_root=staging_root,
                    _staging_pin=staging_pin,
                )
        except StagingProvisionError as exc:
            raise PrivateMigrationError(str(exc)) from exc
    try:
        approved_root = _staging_pin.require_root(staging_root)
        private_candidate = _staging_pin.contained_path(
            private_database_path,
            label="Private database",
        )
        if not Path(private_candidate).parent.is_dir():
            raise PrivateMigrationError("Private database parent directory is missing")
        _staging_pin.ensure_directory(Path(private_candidate).parent)
    except StagingProvisionError as exc:
        raise PrivateMigrationError(str(exc)) from exc
    private = Path(_normalized_absolute(private_database_path))
    if os.name == "nt":
        private_text = _reject_reparse_components(private)
        kernel32 = _windows_api()
        handle = _open_private_handle(kernel32, private_text)
        try:
            identity = _file_identity(kernel32, handle, private_text)
        finally:
            kernel32.CloseHandle(handle)
        sha256 = _sha256(private)
    else:
        identity = {
            "volume_serial": 0,
            "file_id": "0",
            "size": private.stat().st_size,
        }
        sha256 = _sha256(private)

    payload = {
        "format": MANIFEST_FORMAT,
        "run_id": str(run_id),
        "original_database_path": _normalized_absolute(original_database_path),
        "private_database_path": _normalized_absolute(private),
        "staging_root": str(approved_root),
        "canonical_database_path": (
            str(identity.get("canonical_path"))
            if os.name == "nt"
            else _normalized_absolute(private)
        ),
        "volume_serial": int(identity["volume_serial"]),
        "file_id": str(identity["file_id"]),
        "size": int(identity["size"]),
        "sha256": sha256,
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }
    manifest_path = approved_root / f"migration-manifest-{canonical_run_id}.json"
    _staging_pin.verify_directory(approved_root)
    _fsync_json_atomic(manifest_path, payload)
    return payload


def combined_disk_admission(
    private_database: str | Path,
    evidence_directory: str | Path,
    *,
    manifest: Mapping[str, object] | None = None,
    stage: str = "before_backup",
    backup_path: str | Path | None = None,
    raw_input_path: str | Path | None = None,
) -> int:
    """Admit peak per-volume use for the migration and non-destructive recovery.

    The breakdown includes the already-resident private input and sidecars,
    migration growth, SQLite rollback/WAL/scratch space, raw staged-input copy,
    verified backup, failure-time copies, durable evidence, and reserve. The
    resident and already-published portions are subtracted from the free-space
    requirement because the filesystem has already charged them:

    ``peak = resident + snapshot + migration_growth + journal_wal + scratch``
    ``       + raw_copy + failed_copy + backup_copy + recovery_copy + evidence + reserve``
    ``required = max(0, peak - resident - already_published)``
    """
    private = Path(private_database)
    root = Path(evidence_directory)
    database_size = max(
        private.stat().st_size,
        int(manifest["size"]) if manifest is not None else 0,
    )
    sidecar_sizes = {
        suffix: Path(str(private) + suffix).stat().st_size
        for suffix in ("-wal", "-shm", "-journal")
        if Path(str(private) + suffix).is_file()
    }
    sidecars = sum(sidecar_sizes.values())
    snapshot = database_size + 1024 * 1024
    migration_growth = database_size
    journal_wal = 2 * database_size + sidecars
    sqlite_scratch = database_size
    raw_copy = database_size + sidecars
    failed_working_copy = database_size + sidecars
    backup_archive_copy = snapshot
    recovered_working_copy = snapshot
    evidence_and_metadata = 8 * 1024 * 1024
    reserve = max(database_size // 5, 256 * 1024 * 1024)
    resident = database_size + sidecars
    peak = (
        resident
        + snapshot
        + migration_growth
        + journal_wal
        + sqlite_scratch
        + raw_copy
        + failed_working_copy
        + backup_archive_copy
        + recovered_working_copy
        + evidence_and_metadata
        + reserve
    )
    already_published = 0
    if stage == "before_ddl":
        if backup_path is None:
            raise ValueError("backup_path is required for before_ddl admission")
        backup = Path(backup_path)
        if backup.is_file():
            already_published += backup.stat().st_size
        for published in (
            backup_store.backup_metadata_path(backup),
            backup.with_name(backup.name + ".migration-evidence.json"),
        ):
            if published.is_file():
                already_published += published.stat().st_size
        if raw_input_path is not None:
            raw_path = Path(raw_input_path)
            for suffix in ("", "-wal", "-shm", "-journal"):
                copy = Path(str(raw_path) + suffix)
                if copy.is_file():
                    already_published += copy.stat().st_size
    elif stage != "before_backup":
        raise ValueError(f"unknown private migration space-admission stage: {stage}")
    required = max(0, peak - resident - already_published)
    available = backup_store.disk_usage(str(root)).free
    return backup_store.require_free_space(
        root,
        required,
        free_bytes=available,
        operation="combined protected private migration",
    )


_PRESERVATION_COLUMNS = {
    "games": (
        "id", "created_at", "white", "black", "result", "initial_fen", "pgn",
        "variant", "source",
    ),
    "settings": ("key", "value"),
    "import_jobs": (
        "id", "source_kind", "source_name", "status", "total_games",
        "processed_games", "imported_games", "skipped_games", "positions_added",
        "checkpoint", "error", "created_at", "updated_at",
    ),
    "imported_games": (
        "id", "job_id", "source_kind", "source_game_id", "white", "black",
        "result", "variant", "played_at", "pgn_hash",
    ),
    "explorer_positions": (
        "id", "game_id", "ply", "position_key", "fen", "played_move",
        "played_san", "result", "halfmove_clock", "fullmove_number",
        "repetition_count", "history_known", "first_occurrence",
    ),
}


def _table_fingerprint(connection: sqlite3.Connection, table: str) -> dict[str, object]:
    digest = hashlib.sha256()
    count = 0
    try:
        available = {
            str(row[1])
            for row in connection.execute(f'PRAGMA table_info("{table}")')
        }
        columns = [
            column
            for column in _PRESERVATION_COLUMNS[table]
            if column in available
        ]
        if not columns:
            raise sqlite3.OperationalError(f"no preservation columns in {table}")
        projection = ", ".join(f'"{column}"' for column in columns)
        cursor = connection.execute(f'SELECT {projection} FROM "{table}"')
    except sqlite3.OperationalError:
        return {"count": 0, "sha256": None, "missing": True}
    digest.update(json.dumps(columns, sort_keys=True).encode("utf-8"))
    while True:
        rows = cursor.fetchmany(256)
        if not rows:
            break
        for row in rows:
            count += 1
            digest.update(
                json.dumps(
                    [None if value is None else str(value) for value in row],
                    ensure_ascii=False,
                ).encode("utf-8")
            )
    return {"count": count, "sha256": digest.hexdigest().upper(), "missing": False}


def capture_data_preservation(connection: sqlite3.Connection) -> dict[str, dict[str, object]]:
    return {
        table: _table_fingerprint(connection, table)
        for table in (
            "games",
            "settings",
            "import_jobs",
            "imported_games",
            "explorer_positions",
        )
    }


def verify_post_migration(
    database: Database,
    before: Mapping[str, Mapping[str, object]],
) -> dict[str, object]:
    if database.schema_version() != SCHEMA_VERSION:
        raise PrivateMigrationError(
            f"Private migration did not reach schema {SCHEMA_VERSION}"
        )
    if not database.schema_compatibility_ready():
        raise PrivateMigrationError("V13 metadata and migration readiness are missing")
    integrity = [
        str(row[0])
        for row in database.connection.execute("PRAGMA integrity_check")
    ]
    if integrity != ["ok"]:
        raise PrivateMigrationError(
            f"Post-migration integrity_check failed: {integrity!r}"
        )

    indexes = {
        str(row[0])
        for row in database.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )
    }
    required_v9_v10_indexes = {
        "idx_imported_games_source_kind",
        "idx_imported_games_result",
        "idx_imported_games_variant",
        "idx_imported_games_played_at",
        "idx_imported_games_white_lower",
        "idx_imported_games_black_lower",
        "idx_move_analyses_training",
        "idx_quizzes_source_move_id",
        "idx_imported_games_explorer_indexed",
    }
    missing = sorted(required_v9_v10_indexes - indexes)
    if missing:
        raise PrivateMigrationError(
            f"Required v9/v10 indexes are missing: {', '.join(missing)}"
        )
    if "idx_explorer_position_key" not in indexes:
        raise PrivateMigrationError("Reserved v11/v12 migration removed the legacy Explorer index")
    if "idx_explorer_position_key_v12" in indexes:
        raise PrivateMigrationError("Reserved v11/v12 migration created the deferred shadow index")

    row = database.connection.execute(
        "SELECT id, target_version, state, backup_verified, owner "
        "FROM migration_maintenance WHERE id = 1"
    ).fetchone()
    state = str(row[2]) if row is not None else None
    if (
        row is None
        or int(row[1]) != SCHEMA_VERSION
        or state not in {"schema_ready", "coverage_pending", "index_pending", "complete"}
    ):
        row_value = tuple(row) if row is not None else None
        raise PrivateMigrationError(
            f"V13 migration metadata is not ready: row={row_value!r}"
        )

    after = capture_data_preservation(database.connection)
    changed = {}
    for table, before_value in before.items():
        after_value = after[table]
        if before_value != after_value:
            changed[table] = {"before": before_value, "after": after_value}
    if changed:
        raise PrivateMigrationError(
            "Populated data changed during migration: " + ", ".join(sorted(changed))
        )
    return {
        "integrity_check": integrity,
        "schema_version": SCHEMA_VERSION,
        "maintenance_state": str(row[2]),
        "preserved": dict(after),
    }


def _fsync_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    """Flush and atomically publish private migration evidence without replacement."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.partial-{uuid.uuid4().hex}")
    try:
        encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        with temp.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        backup_store._fsync_file(temp)
        backup_store._durable_publish_new(temp, path)
        with path.open("rb") as stream:
            if stream.read() != encoded:
                raise PrivateMigrationError(
                    f"Backup evidence read-back mismatch: {path}"
                )
    except BaseException as exc:
        cleanup_error = None
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        except OSError as cleanup_exc:
            cleanup_error = cleanup_exc
        cleanup_detail = (
            f"; temporary file cleanup failed at {temp}: {cleanup_error}"
            if cleanup_error is not None
            else ""
        )
        raise PrivateMigrationError(
            f"Could not durably publish backup evidence at {path}: "
            f"{exc}{cleanup_detail}"
        ) from exc


def _verified_backup_identity(path: Path) -> dict[str, object]:
    if os.name == "nt":
        absolute = _reject_reparse_components(path)
        kernel32 = _windows_api()
        handle = _open_private_handle(kernel32, absolute)
        try:
            identity = _file_identity(kernel32, handle, absolute)
            expected_canonical = "\\\\?\\" + absolute
            if str(identity["canonical_path"]).casefold() != expected_canonical.casefold():
                raise PrivateMigrationError(
                    f"Verified backup canonical path changed: {path}"
                )
            sha256 = _sha256_handle(kernel32, handle, absolute)
        finally:
            if not kernel32.CloseHandle(handle):
                raise _winerror("CloseHandle(verified backup)", absolute)
    else:
        if path.is_symlink() or not path.is_file():
            raise PrivateMigrationError(f"Verified backup is not a regular file: {path}")
        identity = {
            "canonical_path": _normalized_absolute(path),
            "volume_serial": 0,
            "file_id": "0",
            "size": path.stat().st_size,
        }
        sha256 = _sha256(path)
    if int(identity["size"]) != path.stat().st_size:
        raise PrivateMigrationError("Verified backup size changed during identity check")
    return {**identity, "sha256": sha256}


def create_verified_v8_backup(
    database: Database,
    destination: str | Path,
) -> dict[str, object]:
    if database.schema_version() != 8:
        raise PrivateMigrationError(
            f"Protected private migration requires schema 8, found {database.schema_version()}"
        )
    destination = Path(destination)
    staged = backup_store.stage_verified_backup(
        database.connection,
        destination,
        operation="private-migration-v8",
    )
    metadata = backup_store.publish_staged_backup(
        staged,
        expected_schema_version=8,
        quick_check=True,
        integrity_check=True,
        durable=True,
        no_overwrite=True,
    )
    verification = backup_store.verify_backup(
        destination,
        expected_schema_version=8,
        quick_check=True,
        integrity_check=True,
    )
    size = destination.stat().st_size
    identity = _verified_backup_identity(destination)
    sha256 = str(identity["sha256"])
    if int(identity["size"]) != size:
        raise PrivateMigrationError("Verified v8 backup size changed during publication")
    evidence = {
        "status": "complete",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "backup_path": str(destination),
        "schema_version": verification.schema_version,
        "integrity_check": verification.integrity_check,
        "quick_check": verification.quick_check,
        "size": size,
        "sha256": sha256,
        "identity": identity,
        "metadata": {
            "path": metadata.path,
            "operation": metadata.operation,
            "size_bytes": metadata.size_bytes,
            "schema_version": metadata.schema_version,
            "integrity_check": metadata.integrity_check,
            "verified": metadata.verified,
        },
    }
    evidence_path = destination.with_name(
        destination.name + ".migration-evidence.json"
    )
    _fsync_json_atomic(evidence_path, evidence)
    read_back = json.loads(
        evidence_path.read_text(encoding="utf-8")
    )
    if read_back != evidence:
        raise PrivateMigrationError("Durable backup evidence read-back mismatch")
    return evidence


def verify_durable_backup_evidence(
    backup_path: str | Path,
    evidence: Mapping[str, object],
) -> None:
    backup = Path(backup_path)
    identity = _verified_backup_identity(backup)
    if identity != evidence.get("identity"):
        raise PrivateMigrationError("Verified v8 backup identity changed before DDL")
    if identity["sha256"] != evidence.get("sha256"):
        raise PrivateMigrationError("Verified v8 backup hash changed before DDL")
    evidence_path = backup.with_name(backup.name + ".migration-evidence.json")
    published_evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    if published_evidence != dict(evidence):
        raise PrivateMigrationError("Durable backup evidence changed before DDL")


def _copy_locked_handle(
    kernel32,
    handle,
    destination: Path,
    label: str,
    staging_pin: StagingRootPin,
) -> None:
    if os.name != "nt":
        raise PrivateMigrationError(
            "Security-sensitive migration copies require Windows handle ownership"
        )
    try:
        staging_pin.contained_path(label, label="Preserved source")
        staging_pin.contained_path(destination, label="Preserved destination")
        staging_pin.ensure_directory(destination.parent)
    except StagingProvisionError as exc:
        raise PrivateMigrationError(str(exc)) from exc
    source_identity = _file_identity(kernel32, handle, label)
    source_hash = _sha256_handle(kernel32, handle, label)
    owned = kernel32.CreateFileW(
        str(destination),
        GENERIC_READ | 0x40000000 | FILE_READ_ATTRIBUTES | 0x00010000,
        0,
        None,
        CREATE_NEW,
        FILE_FLAG_OPEN_REPARSE_POINT | FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if owned == wintypes.HANDLE(-1).value:
        raise _winerror("CreateFileW(exclusive preserved destination)", str(destination))
    owned_identity = None
    try:
        owned_identity = _file_identity(kernel32, owned, str(destination))
        position = ctypes.c_longlong()
        if not kernel32.SetFilePointerEx(handle, 0, ctypes.byref(position), 0):
            raise _winerror("SetFilePointerEx(source)", label)
        while True:
            buffer = ctypes.create_string_buffer(1024 * 1024)
            read_count = wintypes.DWORD()
            if not kernel32.ReadFile(
                handle,
                buffer,
                len(buffer),
                ctypes.byref(read_count),
                None,
            ):
                raise _winerror("ReadFile(source)", label)
            if read_count.value == 0:
                break
            _write_preserved_chunk(
                kernel32,
                owned,
                buffer,
                read_count.value,
                destination,
            )
        if not kernel32.FlushFileBuffers(owned):
            raise _winerror("FlushFileBuffers(destination)", str(destination))
        current_identity = _file_identity(kernel32, owned, str(destination))
        if not _same_file_object(current_identity, owned_identity):
            raise PrivateMigrationError(
                f"Preserved destination identity changed: {destination}"
            )
        final_source_identity = _file_identity(kernel32, handle, label)
        if (
            int(current_identity["size"]) != int(source_identity["size"])
            or _sha256_handle(kernel32, owned, str(destination)) != source_hash
            or not _same_file_object(final_source_identity, source_identity)
            or int(final_source_identity["size"]) != int(source_identity["size"])
            or _sha256_handle(kernel32, handle, label) != source_hash
        ):
            raise PrivateMigrationError(
                f"Preserved copy verification failed: {destination}"
            )
        staging_pin.verify_directory(destination.parent)
    except BaseException as exc:
        cleanup_error = None
        try:
            current = _file_identity(kernel32, owned, str(destination))
            if owned_identity is not None and _same_file_object(current, owned_identity):
                disposition = ctypes.c_byte(1)
                if not kernel32.SetFileInformationByHandle(
                    owned,
                    FILE_DISPOSITION_INFO_CLASS,
                    ctypes.byref(disposition),
                    ctypes.sizeof(disposition),
                ):
                    cleanup_error = _winerror(
                        "SetFileInformationByHandle(delete owned copy)",
                        str(destination),
                    )
            else:
                cleanup_error = PrivateMigrationError(
                    f"Preserved destination ownership changed; artifact retained: {destination}"
                )
        except BaseException as cleanup_exc:
            cleanup_error = cleanup_exc
        if not kernel32.CloseHandle(owned):
            close_error = _winerror("CloseHandle(destination)", str(destination))
            cleanup_error = close_error if cleanup_error is None else RuntimeError(
                f"{cleanup_error}; {close_error}"
            )
        if cleanup_error is not None:
            try:
                exc.add_note(f"Preserved-copy cleanup diagnostic: {cleanup_error}")
            except AttributeError:
                pass
        raise
    else:
        if not kernel32.CloseHandle(owned):
            raise _winerror("CloseHandle(destination)", str(destination))


def _copy_and_verify_file(
    source: Path,
    destination: Path,
    staging_pin: StagingRootPin,
) -> None:
    if os.name != "nt":
        raise PrivateMigrationError(
            "Security-sensitive migration copies require Windows handle ownership"
        )
    source = Path(source)
    if source.is_symlink() or not source.is_file():
        raise PrivateMigrationError(f"Preserved source must be a regular file: {source}")
    try:
        staging_pin.contained_path(source, label="Preserved source")
        staging_pin.contained_path(destination, label="Preserved destination")
        staging_pin.ensure_directory(destination.parent)
    except StagingProvisionError as exc:
        raise PrivateMigrationError(str(exc)) from exc
    kernel32 = _windows_api()
    source_path = _reject_reparse_components(source)
    source_handle = _open_private_handle(kernel32, source_path)
    try:
        _file_identity(kernel32, source_handle, source_path)
        _copy_locked_handle(
            kernel32,
            source_handle,
            destination,
            source_path,
            staging_pin,
        )
    except BaseException as exc:
        if not kernel32.CloseHandle(source_handle):
            try:
                exc.add_note(str(_winerror("CloseHandle(source)", source_path)))
            except AttributeError:
                pass
        raise
    else:
        if not kernel32.CloseHandle(source_handle):
            raise _winerror("CloseHandle(source)", source_path)


def _copy_raw_staged_input(
    pin: WindowsIdentityPin,
    staging_root: Path,
    staging_pin: StagingRootPin,
    *,
    allow_existing: bool = False,
) -> Path:
    canonical_run_id = _canonical_run_id(pin.manifest["run_id"])
    raw_directory = staging_root / f"raw-staged-input-{canonical_run_id}"
    if raw_directory.exists():
        if not allow_existing:
            raise PrivateMigrationError(
                f"Raw staged-input destination already exists: {raw_directory}"
            )
        try:
            staging_pin.verify_directory(raw_directory)
        except StagingProvisionError as exc:
            raise PrivateMigrationError(str(exc)) from exc
        return raw_directory / pin.path.name
    try:
        staging_pin.ensure_directory(raw_directory)
    except StagingProvisionError as exc:
        raise PrivateMigrationError(str(exc)) from exc
    if os.name == "nt":
        pin.verify()
        for path, handle, identity in [
            (pin.path, pin.handle, pin.identity),
        ]:
            if identity is None or handle is None:
                raise PrivateMigrationError(f"Missing held input identity for {path}")
            destination = raw_directory / path.name
            _copy_locked_handle(
                pin.kernel32,
                handle,
                destination,
                str(path),
                staging_pin,
            )
            if _sha256(destination) != _sha256_handle(
                pin.kernel32,
                handle,
                str(path),
            ):
                raise PrivateMigrationError(f"Raw staged input copy mismatch: {path}")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(pin.path) + suffix)
            if sidecar.is_file():
                _copy_and_verify_file(
                    sidecar,
                    raw_directory / sidecar.name,
                    staging_pin,
                )
        pin.verify()
    else:
        for suffix in ("", "-wal", "-shm", "-journal"):
            source = Path(str(pin.path) + suffix)
            if source.is_file():
                _copy_and_verify_file(source, raw_directory / source.name, staging_pin)
    return raw_directory / pin.path.name


def _copy_failure_artifacts(
    *,
    manifest: Mapping[str, object],
    private_database: Path,
    backup: Path,
    error: BaseException,
    pin: WindowsIdentityPin,
    staging_pin: StagingRootPin,
    raw_input_database: Path | None,
) -> dict[str, object]:
    staging_root = Path(str(manifest["staging_root"]))
    if raw_input_database is None or not raw_input_database.is_file():
        raw_input_database = _copy_raw_staged_input(
            pin,
            staging_root,
            staging_pin,
            allow_existing=True,
        )
    raw_directory = raw_input_database.parent

    recovery_directory = staging_root / f"private-migration-recovery-{uuid.uuid4().hex}"
    staging_pin.ensure_directory(recovery_directory)
    failed_directory = recovery_directory / "failed"
    backup_directory = recovery_directory / "verified-v8-backup"
    staging_pin.ensure_directory(failed_directory)
    staging_pin.ensure_directory(backup_directory)

    verified_backup = False
    verified_backup_evidence: dict[str, object] | None = None
    try:
        backup_store.verify_backup(
            backup,
            expected_schema_version=8,
            quick_check=True,
            integrity_check=True,
        )
        metadata = backup_store.read_backup_metadata(backup)
        verified_backup = bool(
            metadata is not None
            and metadata.verified
            and metadata.schema_version == 8
            and _verified_backup_identity(backup)["size"] == metadata.size_bytes
        )
        evidence_path = backup.with_name(backup.name + ".migration-evidence.json")
        verified_backup = verified_backup and evidence_path.is_file()
        if verified_backup:
            saved_evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            verified_backup = verified_backup and (
                saved_evidence.get("identity") == _verified_backup_identity(backup)
                and saved_evidence.get("size") == metadata.size_bytes
            )
            if verified_backup:
                verified_backup_evidence = saved_evidence
    except (OSError, ValueError, backup_store.BackupError, PrivateMigrationError):
        verified_backup = False

    recovery_handles = pin.reacquire_database_pin_exclusive()
    try:
        if os.name == "nt":
            handle_by_path = {str(path): handle for path, handle in recovery_handles}
            for suffix in ("", "-wal", "-shm", "-journal"):
                source = Path(str(private_database) + suffix)
                handle = handle_by_path.get(str(source))
                if handle is not None:
                    _copy_locked_handle(
                        pin.kernel32,
                        handle,
                        failed_directory / (private_database.name + suffix),
                        str(source),
                        staging_pin,
                    )
        else:
            for suffix in ("", "-wal", "-shm", "-journal"):
                source = Path(str(private_database) + suffix)
                if source.is_file():
                    _copy_and_verify_file(
                        source,
                        failed_directory / (private_database.name + suffix),
                        staging_pin,
                    )
    finally:
        for _source, handle in reversed(recovery_handles):
            if not pin.kernel32.CloseHandle(handle):
                raise _winerror("CloseHandle(recovery copy)", str(private_database))

    for suffix in ("", "-wal", "-shm", "-journal"):
        source = Path(str(backup) + suffix)
        if source.is_file():
            _copy_and_verify_file(
                source,
                backup_directory / (backup.name + suffix),
                staging_pin,
            )
    backup_metadata = backup_store.backup_metadata_path(backup)
    if backup_metadata.is_file():
        _copy_and_verify_file(
            backup_metadata,
            backup_directory / backup_metadata.name,
            staging_pin,
        )
    backup_evidence = backup.with_name(backup.name + ".migration-evidence.json")
    if backup_evidence.is_file():
        _copy_and_verify_file(
            backup_evidence,
            backup_directory / backup_evidence.name,
            staging_pin,
        )
    if verified_backup:
        preserved_backup = backup_directory / backup.name
        try:
            copied_identity = _verified_backup_identity(preserved_backup)
            backup_store.verify_backup(
                preserved_backup,
                expected_schema_version=8,
                quick_check=True,
                integrity_check=True,
            )
            verified_backup = bool(
                verified_backup_evidence is not None
                and copied_identity["sha256"]
                == verified_backup_evidence.get("sha256")
                and copied_identity["size"]
                == verified_backup_evidence.get("size")
            )
        except (OSError, ValueError, backup_store.BackupError, PrivateMigrationError):
            verified_backup = False

    if verified_backup:
        new_private_directory = staging_root / f"private-working-{uuid.uuid4().hex}"
        staging_pin.ensure_directory(new_private_directory)
        new_private_database = new_private_directory / "atomic-lab.db"
        _copy_and_verify_file(backup, new_private_database, staging_pin)
        if (
            verified_backup_evidence is None
            or new_private_database.stat().st_size
            != verified_backup_evidence.get("size")
            or _sha256(new_private_database)
            != verified_backup_evidence.get("sha256")
        ):
            raise PrivateMigrationError("Recovered private database copy verification failed")
        backup_store.verify_backup(
            new_private_database,
            expected_schema_version=8,
            quick_check=True,
            integrity_check=True,
        )
        recovery_database = str(new_private_database)
    else:
        recovery_database = None
    diagnostics = {
        "status": "failed",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "run_id": str(manifest["run_id"]),
        "error": f"{type(error).__name__}: {error}",
        "traceback": traceback.format_exc(),
        "failed_working_database": str(failed_directory / private_database.name),
        "recovery_database": recovery_database,
        "verified_v8_backup": (
            str(backup_directory / backup.name) if verified_backup else None
        ),
        "unverified_backup_artifact": (
            str(backup_directory / backup.name)
            if backup.is_file() and not verified_backup
            else None
        ),
        "raw_staged_input": str(raw_directory),
        "failed_sidecars": [
            str(failed_directory / (private_database.name + suffix))
            for suffix in ("-wal", "-shm", "-journal")
            if (failed_directory / (private_database.name + suffix)).is_file()
        ],
    }
    diagnostics_path = recovery_directory / "migration-failure-diagnostics.json"
    _fsync_json_atomic(diagnostics_path, diagnostics)
    return diagnostics


def migrate_private_database(
    manifest_path: str | Path,
    *,
    run_id: str | None = None,
    original_database_path: str | Path | None = None,
    _staging_pin: StagingRootPin | None = None,
) -> dict[str, object]:
    if _staging_pin is None:
        try:
            with StagingRootPin() as staging_pin:
                return migrate_private_database(
                    manifest_path,
                    run_id=run_id,
                    original_database_path=original_database_path,
                    _staging_pin=staging_pin,
                )
        except StagingProvisionError as exc:
            raise PrivateMigrationError(str(exc)) from exc
    manifest = validate_run_manifest(
        manifest_path,
        run_id=run_id,
        original_database_path=original_database_path,
        _staging_pin=_staging_pin,
    )
    private_database = Path(str(manifest["private_database_path"]))
    staging_root = Path(str(manifest["staging_root"]))
    try:
        _staging_pin.verify_directory(private_database.parent)
    except StagingProvisionError as exc:
        raise PrivateMigrationError(str(exc)) from exc
    backup_directory = staging_root / "verified-v8-backup"
    _staging_pin.ensure_directory(backup_directory)
    canonical_run_id = _canonical_run_id(manifest["run_id"])
    backup = backup_directory / f"atomic-lab-v8-{canonical_run_id}.db"

    pin = WindowsIdentityPin(private_database, manifest)
    database: Database | None = None
    raw_input_database: Path | None = None
    failure_copy_started = False
    pin.__enter__()
    try:
        try:
            capability = pin.issue_capability()
            database = Database(
                private_database,
                _defer_private_connection=True,
                _private_migration_capability=capability,
            )
            with database.maintenance_ownership():
                try:
                    pin.verify()
                    database.initialize_private_migration(capability)
                    combined_disk_admission(
                        private_database,
                        staging_root,
                        manifest=manifest,
                        stage="before_backup",
                    )
                    raw_input_database = (
                        staging_root
                        / f"raw-staged-input-{canonical_run_id}"
                        / private_database.name
                    )
                    _copy_raw_staged_input(pin, staging_root, _staging_pin)
                    before = capture_data_preservation(database.connection)
                    pin.verify()
                    evidence = create_verified_v8_backup(database, backup)
                    combined_disk_admission(
                        private_database,
                        staging_root,
                        manifest=manifest,
                        stage="before_ddl",
                        backup_path=backup,
                        raw_input_path=raw_input_database,
                    )
                    verify_durable_backup_evidence(backup, evidence)
                    pin.verify()
                    database._migrate_v9_through_v13_locked()
                    pin.verify(verify_content=False)
                    post = verify_post_migration(database, before)
                    pin.verify(verify_content=False)
                except BaseException as exc:
                    database.close_private_connection()
                    failure_copy_started = True
                    recovery = _copy_failure_artifacts(
                        manifest=manifest,
                        private_database=private_database,
                        backup=backup,
                        error=exc,
                        pin=pin,
                        staging_pin=_staging_pin,
                        raw_input_database=raw_input_database,
                    )
                    return {
                        "status": "failed",
                        "run_id": str(manifest["run_id"]),
                        "error": f"{type(exc).__name__}: {exc}",
                        "recovery": recovery,
                    }
                finally:
                    database.close_private_connection()
            return {
                "status": "complete",
                "run_id": str(manifest["run_id"]),
                "private_database": str(private_database),
                "backup_evidence": evidence,
                "post_migration": post,
            }
        except BaseException as exc:
            if failure_copy_started:
                raise
            if database is not None and database._connection is not None:
                raise PrivateMigrationError(
                    "SQLite connection could not be closed; failure artifacts were not copied"
                ) from exc
            recovery = _copy_failure_artifacts(
                manifest=manifest,
                private_database=private_database,
                backup=backup,
                error=exc,
                pin=pin,
                staging_pin=_staging_pin,
                raw_input_database=raw_input_database,
            )
            return {
                "status": "failed",
                "run_id": str(manifest["run_id"]),
                "error": f"{type(exc).__name__}: {exc}",
                "recovery": recovery,
            }
    finally:
        try:
            pin.__exit__(None, None, None)
        finally:
            if database is not None and database._process_lock is not None:
                database._process_lock.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the isolated Phase 2.2C protected private migration"
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--original-database", type=Path)
    args = parser.parse_args(argv)
    try:
        result = migrate_private_database(
            args.manifest,
            run_id=args.run_id,
            original_database_path=args.original_database,
        )
    except BaseException as exc:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
