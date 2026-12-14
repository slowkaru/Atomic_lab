"""Threat Model A provisioning and pinning for private-migration staging.

The staging namespace is provisioned once by an elevated operator. Normal
migration callers only resolve the current user's fixed protected registration
and hold directory handles that deny delete-sharing for the duration of a run.
This intentionally does not protect against a malicious process running as the
same trusted user.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import uuid
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any
from collections.abc import Iterator


ROOT_PARENT = Path(r"C:\Program Files\AtomicLabPrivateMigration")
REGISTRATION_DIRECTORY = ROOT_PARENT / "registrations"
FORMAT = "atomic-lab-private-migration-staging-v1"

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_READ_ATTRIBUTES = 0x0080
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
CREATE_NEW = 1
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_DIRECTORY = 0x10
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
OWNER_SECURITY_INFORMATION = 0x00000001
GROUP_SECURITY_INFORMATION = 0x00000002
DACL_SECURITY_INFORMATION = 0x00000004
SE_DACL_PRESENT = 0x00000004
SDDL_REVISION_1 = 1
TOKEN_QUERY = 0x0008
TOKEN_ADJUST_PRIVILEGES = 0x0020
TOKEN_USER = 1
TOKEN_PRIVILEGES = 3
ERROR_INSUFFICIENT_BUFFER = 122
SE_PRIVILEGE_ENABLED = 0x00000002
SE_PRIVILEGE_DISABLED = 0x00000000
SE_PRIVILEGE_ENABLED_BY_DEFAULT = 0x00000001
SE_PRIVILEGE_USED_FOR_ACCESS = 0x80000000
FILE_DISPOSITION_INFO_CLASS = 4
FILE_RENAME_INFO_CLASS = 3
MOVEFILE_WRITE_THROUGH = 0x00000008
DELETE = 0x00010000
WRITE_DAC = 0x00040000
WRITE_OWNER = 0x00080000
ERROR_NOT_ALL_ASSIGNED = 1300
ERROR_SHARING_VIOLATION = 32
SE_FILE_OBJECT = 1

_ROOT_USER_RIGHTS = 0x001200E7
_CHILD_USER_RIGHTS = 0xC0130140
_REGISTRATION_READ_RIGHTS = 0x00120089
_MUTATION_RIGHTS = (
    0x10000
    | 0x40000
    | 0x80000
    | 0x2
    | 0x4
    | 0x10
    | 0x40
    | 0x100
    | GENERIC_WRITE
    | 0x10000000
    | 0x00000002
    | 0x00000004
    | 0x00000010
    | 0x00000040
)
_SID_ALIASES = {
    "SY": "S-1-5-18",
    "BA": "S-1-5-32-544",
    "TI": "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",
}


def _sid_binary(value: str) -> bytes:
    value = value.strip()
    canonical = _SID_ALIASES.get(value.upper(), value.upper())
    match = re.fullmatch(r"S-(\d+)-(\d+)((?:-\d+)*)", canonical)
    if match is None:
        raise StagingProvisionError(f"Malformed SID: {value}")
    revision = int(match.group(1))
    authority = int(match.group(2))
    subauthorities = [
        int(part) for part in match.group(3).split("-") if part
    ]
    if (
        revision != 1
        or authority < 0
        or authority > 0xFFFFFFFFFFFF
        or not 1 <= len(subauthorities) <= 15
        or any(part < 0 or part > 0xFFFFFFFF for part in subauthorities)
    ):
        raise StagingProvisionError(f"Malformed SID: {value}")
    normalized = (
        f"S-{revision}-{authority}"
        + "".join(f"-{part}" for part in subauthorities)
    )
    if canonical != normalized:
        raise StagingProvisionError(f"Non-canonical SID: {value}")
    return (
        bytes((revision, len(subauthorities)))
        + authority.to_bytes(6, "big")
        + b"".join(part.to_bytes(4, "little") for part in subauthorities)
    )


def _owner_sid_from_sddl(sddl: str) -> bytes:
    if not sddl.upper().startswith("O:"):
        raise StagingProvisionError("Security descriptor is missing owner SID")
    owner_tail = sddl[2:]
    ends = [
        index
        for marker in ("G:", "D:", "S:")
        if (index := owner_tail.upper().find(marker)) >= 0
    ]
    owner = owner_tail[: min(ends)] if ends else owner_tail
    if not owner or any(character in owner for character in "()"):
        raise StagingProvisionError("Malformed owner SID in security descriptor")
    return _sid_binary(owner)


_SDDL_RIGHTS = {
    "FA": 0x001F01FF,
    "FR": 0x00120089,
    "FW": 0x00120116,
    "FX": 0x001200A0,
    "GA": 0x10000000,
    "GR": GENERIC_READ,
    "GW": GENERIC_WRITE,
    "GX": 0x20000000,
    "SD": 0x10000,
    "RC": 0x20000,
    "WD": 0x40000,
    "WO": 0x80000,
    "LC": 0x1,
    "RP": 0x10,
    "RA": 0x80,
    "CC": 0x4,
    "DC": 0x40,
    "CR": 0x100,
}

_TRUSTED_PARENT_OWNERS = {
    "SY",
    "BA",
    "S-1-5-18",
    "S-1-5-32-544",
    "TI",
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",
}
_TRUSTED_PARENT_OWNER_SIDS = frozenset(
    _sid_binary(owner) for owner in _TRUSTED_PARENT_OWNERS
)

_VALID_ACCESS_MASK_BITS = (
    0xF0000000  # Generic rights
    | 0x001F0000  # Standard rights, including SYNCHRONIZE
    | 0x000001FF  # File and directory specific rights
    | 0x01000000  # ACCESS_SYSTEM_SECURITY
)

_FILE_GENERIC_READ = 0x00120089
_FILE_GENERIC_WRITE = 0x00120116
_FILE_GENERIC_EXECUTE = 0x001200A0
_FILE_ALL_ACCESS = 0x001F01FF


class StagingProvisionError(RuntimeError):
    """Provisioning or verification of the private-migration root failed."""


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


class _FILE_DISPOSITION_INFO(ctypes.Structure):
    _fields_ = [("DeleteFile", wintypes.BOOLEAN)]


class _FILE_RENAME_INFO(ctypes.Structure):
    _fields_ = [
        ("ReplaceIfExists", wintypes.BOOLEAN),
        ("RootDirectory", wintypes.HANDLE),
        ("FileNameLength", wintypes.DWORD),
        ("FileName", wintypes.WCHAR * 1),
    ]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", wintypes.DWORD)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [
        ("PrivilegeCount", wintypes.DWORD),
        ("Privileges", _LUID_AND_ATTRIBUTES * 1),
    ]


def _fail(operation: str) -> StagingProvisionError:
    code = ctypes.get_last_error()
    return StagingProvisionError(
        f"{operation}: {ctypes.FormatError(code).strip()} (WinError {code})"
    )


def _close_handle_error(
    kernel: Any,
    handle: Any,
    operation: str,
) -> BaseException | None:
    try:
        if not kernel.CloseHandle(handle):
            return _fail(operation)
    except BaseException as exc:
        return exc
    return None


def _apis() -> tuple[Any, Any]:
    if os.name != "nt":
        raise StagingProvisionError(
            "Private-migration staging provisioning is supported only on Windows"
        )
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.LookupPrivilegeValueW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.POINTER(_LUID),
    ]
    advapi32.LookupPrivilegeValueW.restype = wintypes.BOOL
    advapi32.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE,
        wintypes.BOOL,
        ctypes.POINTER(_TOKEN_PRIVILEGES),
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    advapi32.AdjustTokenPrivileges.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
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
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel32.FlushFileBuffers.restype = wintypes.BOOL
    kernel32.SetFilePointerEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong),
        wintypes.DWORD,
    ]
    kernel32.SetFilePointerEx.restype = wintypes.BOOL
    kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.MoveFileExW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    kernel32.MoveFileExW.restype = wintypes.BOOL
    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.ConvertStringSidToSidW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    advapi32.LookupAccountSidW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.LookupAccountSidW.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.SetFileSecurityW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    advapi32.SetFileSecurityW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorOwner.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorOwner.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorGroup.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorGroup.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetSecurityInfo.restype = wintypes.DWORD
    advapi32.SetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetSecurityInfo.restype = wintypes.DWORD
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    return kernel32, advapi32


def _current_sid() -> str:
    kernel32, advapi32 = _apis()
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
    ):
        raise _fail("OpenProcessToken")
    try:
        needed = wintypes.DWORD()
        advapi32.GetTokenInformation(token, TOKEN_USER, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            raise _fail("GetTokenInformation(size)")
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token,
            TOKEN_USER,
            buffer,
            needed,
            ctypes.byref(needed),
        ):
            raise _fail("GetTokenInformation(TokenUser)")
        sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        text = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid_pointer, ctypes.byref(text)):
            raise _fail("ConvertSidToStringSidW")
        try:
            return str(text.value)
        finally:
            kernel32.LocalFree(text)
    finally:
        if not kernel32.CloseHandle(token):
            raise _fail("CloseHandle(privilege token)")


def _is_elevated_admin() -> bool:
    _kernel, _advapi = _apis()
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.IsUserAnAdmin.restype = wintypes.BOOL
    return bool(shell32.IsUserAnAdmin())


def _require_trusted_provisioning_entry() -> None:
    """Fail closed until a protected, elevated deployment entry is present.

    This source revision has no signed dedicated installer or protected
    provisioning executable and must not infer trust from a module invocation
    or a caller supplied environment variable. -I, module provenance, or a
    normal application process is not enough.
    """
    raise StagingProvisionError(
        "Provisioning unavailable: no trusted elevated deployment entry is "
        "configured; use the future signed installer/helper supplied by "
        "Atomic Lab rather than python -m or this module"
    )


def _enable_restore_privilege() -> None:
    raise StagingProvisionError(
        "SeRestorePrivilege capture/enable must use _se_restore_privilege"
    )


def _capture_restore_privilege_state() -> dict[str, Any]:
    kernel32, advapi32 = _apis()
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(),
        TOKEN_QUERY | TOKEN_ADJUST_PRIVILEGES,
        ctypes.byref(token),
    ):
        raise _fail("OpenProcessToken(SeRestorePrivilege)")
    try:
        luid = _LUID()
        if not advapi32.LookupPrivilegeValueW(
            None,
            "SeRestorePrivilege",
            ctypes.byref(luid),
        ):
            raise _fail("LookupPrivilegeValueW(SeRestorePrivilege)")
        needed = wintypes.DWORD()
        ctypes.set_last_error(0)
        advapi32.GetTokenInformation(
            token,
            TOKEN_PRIVILEGES,
            None,
            0,
            ctypes.byref(needed),
        )
        buffer = ctypes.create_string_buffer(max(needed.value, 4096))
        ctypes.set_last_error(0)
        if not advapi32.GetTokenInformation(
            token,
            TOKEN_PRIVILEGES,
            buffer,
            len(buffer),
            ctypes.byref(needed),
        ):
            raise _fail("GetTokenInformation(TokenPrivileges)")
        count = ctypes.c_uint32.from_buffer(buffer).value
        offset = ctypes.sizeof(wintypes.DWORD)
        attributes = None
        for _index in range(count):
            entry = _LUID_AND_ATTRIBUTES.from_buffer(buffer, offset)
            offset += ctypes.sizeof(_LUID_AND_ATTRIBUTES)
            if (
                entry.Luid.LowPart == luid.LowPart
                and entry.Luid.HighPart == luid.HighPart
            ):
                attributes = int(entry.Attributes)
                break
        if attributes is None:
            raise StagingProvisionError(
                "The token does not contain SeRestorePrivilege"
            )
        return {
            "token": token,
            "kernel32": kernel32,
            "advapi32": advapi32,
            "luid": luid,
            "attributes": attributes,
            "enabled": bool(attributes & SE_PRIVILEGE_ENABLED),
        }
    except BaseException as original:
        close_error = _close_handle_error(
            kernel32,
            token,
            "CloseHandle(privilege token after capture failure)",
        )
        if close_error is not None:
            try:
                original.add_note(
                    "SeRestorePrivilege token cleanup failed while capturing "
                    f"state: {close_error}"
                )
            except AttributeError:
                pass
        raise


def _apply_restore_privilege_attributes(
    token: Any,
    luid: Any,
    attributes: int,
    advapi32: Any,
) -> None:
    privileges = _TOKEN_PRIVILEGES()
    privileges.PrivilegeCount = 1
    privileges.Privileges[0].Luid = luid
    privileges.Privileges[0].Attributes = int(attributes)
    ctypes.set_last_error(0)
    if not advapi32.AdjustTokenPrivileges(
        token,
        False,
        ctypes.byref(privileges),
        0,
        None,
        None,
    ):
        raise _fail("AdjustTokenPrivileges(restore SeRestorePrivilege)")
    error = ctypes.get_last_error()
    if error == ERROR_NOT_ALL_ASSIGNED:
        raise StagingProvisionError(
            "Restore SeRestorePrivilege: ERROR_NOT_ALL_ASSIGNED "
            "(0x00000514)"
        )
    if error != 0:
        raise _fail("AdjustTokenPrivileges(restore SeRestorePrivilege)")


def _restore_restore_privilege(state: dict[str, Any]) -> None:
    kernel32 = state["kernel32"]
    advapi32 = state["advapi32"]
    token = state["token"]
    restore_error = None
    try:
        previous_state = state.get("previous_state")
        attributes = (
            previous_state["attributes"]
            if previous_state is not None
            else state["attributes"]
        )
        _apply_restore_privilege_attributes(
            token,
            state["luid"],
            int(attributes),
            advapi32,
        )
    except BaseException as exc:
        restore_error = exc
    finally:
        close_error = (
            _close_handle_error(
                kernel32,
                token,
                "CloseHandle(privilege token)",
            )
            if kernel32 is not None
            else StagingProvisionError(
                "Cannot close SeRestorePrivilege token: kernel API unavailable"
            )
        )
        if close_error is not None:
            if restore_error is None:
                restore_error = close_error
            else:
                try:
                    restore_error.add_note(
                        f"SeRestorePrivilege token cleanup failed: {close_error}"
                    )
                except AttributeError:
                    pass
    if restore_error is not None:
        raise restore_error


@contextmanager
def _se_restore_privilege() -> Iterator[dict[str, Any]]:
    state = _capture_restore_privilege_state()
    kernel32 = state["kernel32"]
    advapi32 = state["advapi32"]
    primary_error = None
    cleanup_error = None
    changed = False
    try:
        if not state["enabled"]:
            privileges = _TOKEN_PRIVILEGES()
            privileges.PrivilegeCount = 1
            privileges.Privileges[0].Luid = state["luid"]
            privileges.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
            previous = _TOKEN_PRIVILEGES()
            previous_length = wintypes.DWORD()
            changed = True
            ctypes.set_last_error(0)
            if not advapi32.AdjustTokenPrivileges(
                state["token"],
                False,
                ctypes.byref(privileges),
                ctypes.sizeof(previous),
                ctypes.byref(previous),
                ctypes.byref(previous_length),
            ):
                raise _fail("AdjustTokenPrivileges(enable SeRestorePrivilege)")
            error = ctypes.get_last_error()
            if error == ERROR_NOT_ALL_ASSIGNED:
                raise StagingProvisionError(
                    "Enable SeRestorePrivilege: ERROR_NOT_ALL_ASSIGNED "
                    "(0x00000514)"
                )
            if error != 0:
                raise _fail("AdjustTokenPrivileges(enable SeRestorePrivilege)")
            if previous.PrivilegeCount != 1:
                raise StagingProvisionError(
                    "AdjustTokenPrivileges did not return the prior "
                    "SeRestorePrivilege state"
                )
            previous_luid = previous.Privileges[0].Luid
            if (
                previous_luid.LowPart != state["luid"].LowPart
                or previous_luid.HighPart != state["luid"].HighPart
                or int(previous.Privileges[0].Attributes)
                != int(state["attributes"])
            ):
                raise StagingProvisionError(
                    "SeRestorePrivilege PreviousState differs from captured "
                    "token state"
                )
            state["previous_state"] = {
                "attributes": int(previous.Privileges[0].Attributes),
                "length": int(previous_length.value),
            }
        yield state
    except BaseException as exc:
        primary_error = exc
    finally:
        try:
            if changed:
                _restore_restore_privilege(state)
            elif kernel32 is not None:
                close_error = _close_handle_error(
                    kernel32,
                    state["token"],
                    "CloseHandle(privilege token)",
                )
                if close_error is not None:
                    cleanup_error = close_error
            else:
                cleanup_error = StagingProvisionError(
                    "Cannot close SeRestorePrivilege token: kernel API unavailable"
                )
        except BaseException as restore_error:
            cleanup_error = restore_error
        if primary_error is not None and cleanup_error is not None:
            cleanup_details = str(cleanup_error)
            cleanup_notes = getattr(cleanup_error, "__notes__", ())
            if cleanup_notes:
                cleanup_details += "; " + "; ".join(cleanup_notes)
            try:
                primary_error.add_note(
                    f"SeRestorePrivilege token cleanup failed or restoration "
                    f"failed: {cleanup_details}"
                )
            except AttributeError:
                pass
    if primary_error is not None:
        raise primary_error.with_traceback(primary_error.__traceback__)
    if cleanup_error is not None:
        raise cleanup_error


def _validate_account_sid(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("S-1-"):
        raise StagingProvisionError("An explicit Windows user SID is required")
    kernel32, advapi32 = _apis()
    sid = ctypes.c_void_p()
    if not advapi32.ConvertStringSidToSidW(value, ctypes.byref(sid)):
        raise StagingProvisionError("The supplied target user SID is malformed")
    try:
        name_size = wintypes.DWORD()
        domain_size = wintypes.DWORD()
        use = wintypes.DWORD()
        advapi32.LookupAccountSidW(
            None,
            sid,
            None,
            ctypes.byref(name_size),
            None,
            ctypes.byref(domain_size),
            ctypes.byref(use),
        )
        if ctypes.get_last_error() not in (0, ERROR_INSUFFICIENT_BUFFER):
            raise _fail("LookupAccountSidW(size)")
        name = ctypes.create_unicode_buffer(max(name_size.value, 1))
        domain = ctypes.create_unicode_buffer(max(domain_size.value, 1))
        if not advapi32.LookupAccountSidW(
            None,
            sid,
            name,
            ctypes.byref(name_size),
            domain,
            ctypes.byref(domain_size),
            ctypes.byref(use),
        ):
            raise _fail("LookupAccountSidW")
        if use.value != 1:
            raise StagingProvisionError("The supplied SID is not a user account SID")
        return value
    finally:
        kernel32.LocalFree(sid)


def _base_sddl() -> str:
    return "O:SYG:SYD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"


def _root_sddl(sid: str) -> str:
    return (
        "O:SYG:SYD:P"
        "(D;OICIIO;WDWO;;;OW)"
        "(A;OICI;FA;;;SY)"
        "(A;OICI;FA;;;BA)"
        f"(A;;0x{_ROOT_USER_RIGHTS:08X};;;{sid})"
        f"(A;OICIIO;0x{_CHILD_USER_RIGHTS:08X};;;{sid})"
    )


def _registration_sddl(sid: str) -> str:
    return (
        "O:SYG:SYD:P"
        "(A;;FA;;;SY)"
        "(A;;FA;;;BA)"
        f"(A;;0x{_REGISTRATION_READ_RIGHTS:08X};;;{sid})"
    )


def _descriptor_to_sddl(path: Path) -> str:
    _kernel, advapi = _apis()
    descriptor = ctypes.c_void_p()
    code = advapi.GetNamedSecurityInfoW(
        str(path),
        1,
        OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if code != 0:
        raise StagingProvisionError(
            f"GetNamedSecurityInfoW failed for {path}: WinError {code}"
        )
    text = wintypes.LPWSTR()
    try:
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor,
            SDDL_REVISION_1,
            OWNER_SECURITY_INFORMATION
            | GROUP_SECURITY_INFORMATION
            | DACL_SECURITY_INFORMATION
            | SE_DACL_PRESENT,
            ctypes.byref(text),
            None,
        ):
            raise _fail("ConvertSecurityDescriptorToStringSecurityDescriptorW")
        return str(text.value)
    finally:
        _kernel, advapi2 = _apis()
        _kernel.LocalFree(text)
        _kernel.LocalFree(descriptor)


def _set_sddl(path: Path, sddl: str) -> None:
    _kernel, advapi = _apis()
    descriptor = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl,
        SDDL_REVISION_1,
        ctypes.byref(descriptor),
        None,
    ):
        raise _fail("ConvertStringSecurityDescriptorToSecurityDescriptorW")
    try:
        if not advapi.SetFileSecurityW(
            str(path),
            OWNER_SECURITY_INFORMATION
            | GROUP_SECURITY_INFORMATION
            | DACL_SECURITY_INFORMATION,
            descriptor,
        ):
            raise _fail(f"SetFileSecurityW({path})")
    finally:
        _kernel, _advapi = _apis()
        _kernel.LocalFree(descriptor)


def _set_sddl_handle(handle: Any, sddl: str) -> None:
    kernel, advapi = _apis()
    descriptor = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl,
        SDDL_REVISION_1,
        ctypes.byref(descriptor),
        None,
    ):
        raise _fail("ConvertStringSecurityDescriptorToSecurityDescriptorW")
    try:
        owner = ctypes.c_void_p()
        group = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        defaulted = wintypes.BOOL()
        if not advapi.GetSecurityDescriptorOwner(
            descriptor,
            ctypes.byref(owner),
            ctypes.byref(defaulted),
        ):
            raise _fail("GetSecurityDescriptorOwner")
        if not advapi.GetSecurityDescriptorGroup(
            descriptor,
            ctypes.byref(group),
            ctypes.byref(defaulted),
        ):
            raise _fail("GetSecurityDescriptorGroup")
        present = wintypes.BOOL()
        if not advapi.GetSecurityDescriptorDacl(
            descriptor,
            ctypes.byref(present),
            ctypes.byref(dacl),
            ctypes.byref(defaulted),
        ):
            raise _fail("GetSecurityDescriptorDacl")
        if not present.value or not dacl.value:
            raise StagingProvisionError("Registration security descriptor has no DACL")
        result = advapi.SetSecurityInfo(
            handle,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION
            | GROUP_SECURITY_INFORMATION
            | DACL_SECURITY_INFORMATION,
            owner,
            group,
            dacl,
            None,
        )
        if result != 0:
            raise StagingProvisionError(
                f"SetSecurityInfo(registration handle) failed: "
                f"{ctypes.FormatError(result).strip()} (WinError {result})"
            )
    finally:
        kernel.LocalFree(descriptor)


def _descriptor_to_sddl_handle(handle: Any) -> str:
    kernel, advapi = _apis()
    owner = ctypes.c_void_p()
    group = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    result = advapi.GetSecurityInfo(
        handle,
        SE_FILE_OBJECT,
        OWNER_SECURITY_INFORMATION
        | GROUP_SECURITY_INFORMATION
        | DACL_SECURITY_INFORMATION,
        ctypes.byref(owner),
        ctypes.byref(group),
        ctypes.byref(dacl),
        ctypes.byref(sacl),
        ctypes.byref(descriptor),
    )
    if result != 0:
        raise StagingProvisionError(
            f"GetSecurityInfo(registration handle) failed: "
            f"{ctypes.FormatError(result).strip()} (WinError {result})"
        )
    text = wintypes.LPWSTR()
    try:
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor,
            SDDL_REVISION_1,
            OWNER_SECURITY_INFORMATION
            | GROUP_SECURITY_INFORMATION
            | DACL_SECURITY_INFORMATION
            | SE_DACL_PRESENT,
            ctypes.byref(text),
            None,
        ):
            raise _fail("ConvertSecurityDescriptorToStringSecurityDescriptorW")
        return str(text.value)
    finally:
        kernel.LocalFree(text)
        kernel.LocalFree(descriptor)


def _verify_sddl_handle(handle: Any, expected: str) -> None:
    actual = _descriptor_to_sddl_handle(handle)
    if actual.casefold() != expected.casefold():
        raise StagingProvisionError(
            "Unexpected owner or DACL on owned registration handle"
        )


def _open_registration_temp(kernel: Any, path: Path) -> Any:
    handle = kernel.CreateFileW(
        str(path),
        GENERIC_READ
        | GENERIC_WRITE
        | FILE_READ_ATTRIBUTES
        | DELETE
        | WRITE_DAC
        | WRITE_OWNER,
        0,
        None,
        CREATE_NEW,
        FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise _fail(f"CreateFileW(exclusive registration temporary: {path})")
    return handle


def _readback_handle(handle: Any, expected: bytes, path: Path) -> None:
    kernel, _advapi = _apis()
    position = ctypes.c_longlong()
    if not kernel.SetFilePointerEx(handle, 0, ctypes.byref(position), 0):
        raise _fail(f"SetFilePointerEx(registration read-back: {path})")
    chunks = []
    remaining = len(expected)
    while remaining:
        buffer = ctypes.create_string_buffer(min(4096, remaining))
        read = wintypes.DWORD()
        if not kernel.ReadFile(
            handle,
            buffer,
            len(buffer),
            ctypes.byref(read),
            None,
        ):
            raise _fail(f"ReadFile(registration read-back: {path})")
        if read.value == 0:
            break
        chunks.append(buffer.raw[: read.value])
        remaining -= read.value
    extra = ctypes.create_string_buffer(1)
    read = wintypes.DWORD()
    if not kernel.ReadFile(handle, extra, 1, ctypes.byref(read), None):
        raise _fail(f"ReadFile(registration EOF check: {path})")
    if b"".join(chunks) != expected or read.value:
        raise StagingProvisionError(
            f"Registration temporary read-back mismatch: {path}"
        )


def _rename_registration_handle(handle: Any, destination: Path) -> None:
    kernel, _advapi = _apis()
    encoded_name = str(destination).encode("utf-16-le")
    name_offset = _FILE_RENAME_INFO.FileName.offset
    storage = ctypes.create_string_buffer(name_offset + len(encoded_name))
    rename_info = ctypes.cast(
        storage,
        ctypes.POINTER(_FILE_RENAME_INFO),
    ).contents
    rename_info.ReplaceIfExists = False
    rename_info.RootDirectory = wintypes.HANDLE()
    rename_info.FileNameLength = len(encoded_name)
    ctypes.memmove(
        ctypes.addressof(storage) + name_offset,
        encoded_name,
        len(encoded_name),
    )
    if not kernel.SetFileInformationByHandle(
        handle,
        FILE_RENAME_INFO_CLASS,
        storage,
        len(storage),
    ):
        raise _fail(f"SetFileInformationByHandle(no-overwrite rename: {destination})")


def _verify_handle_path(handle: Any, expected_path: Path) -> None:
    kernel, _advapi = _apis()
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel.GetFinalPathNameByHandleW(
        handle,
        buffer,
        len(buffer),
        0,
    )
    if not length or length >= len(buffer):
        raise _fail("GetFinalPathNameByHandleW(registration)")
    actual = buffer.value
    expected = os.path.abspath(expected_path)
    if actual.startswith("\\\\?\\"):
        actual = actual[4:]
    if os.path.normcase(os.path.abspath(actual)) != os.path.normcase(expected):
        raise StagingProvisionError(
            f"Registration handle published at unexpected path: {actual}"
        )


def _verify_sddl(path: Path, expected: str) -> None:
    actual = _descriptor_to_sddl(path)
    if actual.casefold() != expected.casefold():
        raise StagingProvisionError(
            f"Unexpected owner or DACL on {path}; expected protected staging ACL"
        )


def _verify_trusted_parent_acl(
    path: Path,
    sddl: str | None = None,
    allow_inherit_only: bool = False,
) -> None:
    sddl = _descriptor_to_sddl(path) if sddl is None else sddl
    parsed = _parse_structural_dacl(sddl, path)
    if parsed["owner_sid"] not in _TRUSTED_PARENT_OWNER_SIDS:
        raise StagingProvisionError(f"Untrusted owner on staging trust anchor: {path}")
    if not parsed["protected"]:
        raise StagingProvisionError(
            f"Staging trust anchor DACL is not protected: {path}"
        )
    denied_before: dict[str, dict[str, int]] = {}
    for ace in parsed["aces"]:
        if "IO" in ace["flags"]:
            if (
                not allow_inherit_only
                and ace["type"] in {"A", "OA"}
                and ace["mask"] & _MUTATION_RIGHTS
            ):
                raise StagingProvisionError(
                    f"Inherit-only permission has no verified protected "
                    f"descendant boundary at {path}: {ace['trustee']}"
                )
            continue
        trustee = ace["trustee"].upper()
        if trustee in _TRUSTED_PARENT_OWNERS:
            continue
        dangerous = ace["effective_mask"] & _MUTATION_RIGHTS
        if ace["type"] in {"D", "OD"}:
            denied_before.setdefault(trustee, {})[ace["rights"]] = dangerous
        elif ace["type"] in {"A", "OA"}:
            denied = denied_before.get(trustee, {}).get(ace["rights"], 0)
            if dangerous & ~denied:
                raise StagingProvisionError(
                    f"Untrusted principal can modify staging trust anchor "
                    f"{path}: {trustee}"
                )


def _verify_trusted_path_acls(
    paths: list[Path],
    verify_final_parent: bool = True,
) -> None:
    """Verify every live DACL boundary; protected children block parent inheritance."""
    descriptors = [_descriptor_to_sddl(path) for path in paths]
    parsed_descriptors = [
        _parse_structural_dacl(sddl, path)
        for path, sddl in zip(paths, descriptors)
    ]
    for index in range(1, len(paths)):
        parent = parsed_descriptors[index - 1]
        child = parsed_descriptors[index]
        inherited = []
        if not child["protected"]:
            for ace in parent["aces"]:
                child_flags = _directory_inheritance_flags(ace["flags"])
                if child_flags is not None:
                    inherited.append({**ace, "flags": child_flags})
        for ace in inherited:
            if (
                ace["type"] in {"A", "OA"}
                and ace["effective_mask"] & _MUTATION_RIGHTS
            ):
                raise StagingProvisionError(
                    f"Dangerous inherited permission reaches {paths[index]}: "
                    f"{ace['trustee']}"
                )
        if not child["protected"]:
            raise StagingProvisionError(
                f"Unprotected DACL boundary in staging trust path: {paths[index]}"
            )
    for index, (path, sddl) in enumerate(zip(paths, descriptors)):
        if index == len(paths) - 1 and not verify_final_parent:
            continue
        next_is_protected = (
            index + 1 < len(paths)
            and parsed_descriptors[index + 1]["protected"]
        )
        _verify_trusted_parent_acl(
            path,
            sddl,
            allow_inherit_only=next_is_protected,
        )


def _directory_inheritance_flags(flags: frozenset[str]) -> frozenset[str] | None:
    if "CI" not in flags:
        return None
    inherited = (set(flags) - {"IO"}) | {"ID"}
    if "NP" in inherited:
        inherited -= {"OI", "CI", "NP"}
    return frozenset(inherited)


def _parse_structural_dacl(sddl: str, path: Path) -> dict[str, Any]:
    if not isinstance(sddl, str) or not sddl.strip():
        raise StagingProvisionError(f"Malformed empty security descriptor: {path}")
    try:
        owner_sid = _owner_sid_from_sddl(sddl)
    except StagingProvisionError as exc:
        raise StagingProvisionError(
            f"Malformed or missing owner SID in security descriptor: {path}"
        ) from exc
    dacl_index = sddl.upper().find("D:")
    if dacl_index < 0:
        raise StagingProvisionError(f"Security descriptor is missing DACL: {path}")
    dacl_text = sddl.upper()[dacl_index + 2 :]
    sacl_index = dacl_text.find("S:")
    if sacl_index >= 0:
        dacl_text = dacl_text[:sacl_index]
    if "NO_ACCESS_CONTROL" in dacl_text or dacl_text.strip() == "":
        raise StagingProvisionError(f"NULL or empty DACL rejected: {path}")
    prefix = re.match(r"[A-Z]*", dacl_text).group(0)
    protected = "P" in prefix
    inherited = "AI" in prefix
    ace_region = dacl_text
    for prefix in ("P", "AI", "AR"):
        ace_region = ace_region.removeprefix(prefix)
    if not ace_region.strip().startswith("("):
        raise StagingProvisionError(f"Malformed DACL structure: {path}")
    aces: list[dict[str, Any]] = []
    cursor = 0
    while cursor < len(dacl_text):
        if dacl_text[cursor].isspace():
            cursor += 1
            continue
        if dacl_text[cursor] in ("P", "A", "I", "R") and dacl_text[cursor] != "(":
            cursor += 1
            continue
        if dacl_text[cursor] != "(":
            raise StagingProvisionError(f"Unsupported DACL data: {dacl_text[cursor:]}")
        end = dacl_text.find(")", cursor)
        if end < 0:
            raise StagingProvisionError(f"Malformed unterminated DACL ACE: {path}")
        ace_text = dacl_text[cursor + 1 : end]
        fields = ace_text.split(";")
        if len(fields) != 6:
            raise StagingProvisionError(f"Malformed DACL ACE: {ace_text}")
        ace_type, flag_text, rights, object_guid, inherit_guid, trustee = fields
        if not ace_type or not trustee:
            raise StagingProvisionError(f"Malformed missing ACE field: {ace_text}")
        if ace_type not in {"A", "OA", "D", "OD"}:
            raise StagingProvisionError(
                f"Unsupported ACE type {ace_type}: {path}"
            )
        if object_guid or inherit_guid:
            raise StagingProvisionError(
                f"Object-specific ACEs are unsupported: {ace_text}"
            )
        if len(flag_text) % 2:
            raise StagingProvisionError(f"Malformed ACE flags: {flag_text}")
        flags = {
            flag_text[offset : offset + 2]
            for offset in range(0, len(flag_text), 2)
        }
        if flags - {"OI", "CI", "NP", "IO", "ID"}:
            raise StagingProvisionError(f"Unsupported ACE flags: {flag_text}")
        if "IO" in flags and not flags.intersection({"OI", "CI"}):
            raise StagingProvisionError(
                f"Inherit-only ACE has no inheritance target: {ace_text}"
            )
        if "NP" in flags and not flags.intersection({"OI", "CI"}):
            raise StagingProvisionError(
                f"No-propagate ACE has no inheritance target: {ace_text}"
            )
        mask = _parse_sddl_rights(rights, path)
        aces.append(
            {
                "type": ace_type,
                "flags": frozenset(flags),
                "mask": mask,
                "effective_mask": _map_directory_generic_mask(mask),
                "rights": rights.strip().upper(),
                "trustee": trustee,
            }
        )
        cursor = end + 1
    if not aces:
        raise StagingProvisionError(f"Empty DACL rejected: {path}")
    return {
        "owner_sid": owner_sid,
        "protected": protected,
        "inherited": inherited,
        "aces": aces,
    }


def _parse_sddl_rights(rights: str, path: Path) -> int:
    rights = rights.strip().upper()
    if not rights:
        raise StagingProvisionError(f"ACE has empty rights: {path}")
    if rights.startswith("0X"):
        try:
            mask = int(rights, 16)
        except ValueError as exc:
            raise StagingProvisionError(
                f"Malformed hexadecimal ACE rights: {rights}"
            ) from exc
        if mask < 0 or mask > 0xFFFFFFFF or mask & ~_VALID_ACCESS_MASK_BITS:
            raise StagingProvisionError(
                f"Unsupported numeric ACE rights mask 0x{mask:X}: {path}"
            )
        return mask
    if len(rights) % 2:
        raise StagingProvisionError(f"Unsupported or malformed ACE rights: {rights}")
    mask = 0
    for offset in range(0, len(rights), 2):
        alias = rights[offset : offset + 2]
        if alias not in _SDDL_RIGHTS:
            raise StagingProvisionError(
                f"Unsupported ACE rights alias {alias}: {path}"
            )
        mask |= _SDDL_RIGHTS[alias]
    return mask


def _map_directory_generic_mask(mask: int) -> int:
    """Return mapped rights for policy checks without mutating the ACE mask."""
    generic_mask = GENERIC_READ | GENERIC_WRITE | 0x20000000 | 0x10000000
    result = mask & ~generic_mask
    if mask & 0x10000000:
        result |= _FILE_ALL_ACCESS
    if mask & GENERIC_READ:
        result |= _FILE_GENERIC_READ
    if mask & GENERIC_WRITE:
        result |= _FILE_GENERIC_WRITE
    if mask & 0x20000000:
        result |= _FILE_GENERIC_EXECUTE
    return result


def _verify_child_sddl(path: Path, sid: str) -> None:
    actual = _descriptor_to_sddl(path)
    try:
        expected_owner = _sid_binary(sid)
    except StagingProvisionError as exc:
        raise StagingProvisionError("Expected child owner SID is malformed") from exc
    parsed = _parse_structural_dacl(actual, path)
    if parsed["owner_sid"] != expected_owner:
        raise StagingProvisionError(f"Unexpected child-directory owner: {path}")
    if not parsed["inherited"]:
        raise StagingProvisionError(f"Child directory DACL is not inherited: {path}")
    principals: set[str] = set()
    owner_rights_denied = False
    for ace in parsed["aces"]:
        if ace["type"] not in {"A", "D"}:
            raise StagingProvisionError(f"Unsupported child ACE: {ace['type']}")
        trustee = ace["trustee"].upper()
        if ace["type"] == "D" and trustee == "OW":
            if "IO" in ace["flags"]:
                raise StagingProvisionError(
                    f"Owner rights restriction is inherit-only on child: {path}"
                )
            if ace["mask"] != (_SDDL_RIGHTS["WD"] | _SDDL_RIGHTS["WO"]):
                raise StagingProvisionError(
                    f"Owner rights are not sufficiently restricted: {path}"
                )
            owner_rights_denied = True
            continue
        if ace["type"] != "A":
            raise StagingProvisionError(f"Unexpected child-directory ACE: {path}")
        if trustee not in {"SY", "BA", sid.upper()}:
            raise StagingProvisionError(f"Untrusted principal in child DACL: {path}")
        principals.add(trustee)
        if trustee == sid.upper():
            if ace["mask"] != _CHILD_USER_RIGHTS:
                raise StagingProvisionError(
                    f"Current-user child rights are broader than staging requires: {path}"
                )
    if principals != {"SY", "BA", sid.upper()} or not owner_rights_denied:
        raise StagingProvisionError(f"Required child-directory ACE is missing: {path}")


def _pin_directory(path: Path) -> tuple[Any, dict[str, Any]]:
    kernel, _advapi = _apis()
    attrs = int(kernel.GetFileAttributesW(str(path)))
    if attrs == INVALID_FILE_ATTRIBUTES:
        raise _fail(f"GetFileAttributesW({path})")
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
        raise StagingProvisionError(f"Reparse-point directory rejected: {path}")
    if not attrs & FILE_ATTRIBUTE_DIRECTORY:
        raise StagingProvisionError(f"Expected a directory: {path}")
    handle = kernel.CreateFileW(
        str(path),
        FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise _fail(f"CreateFileW(directory pin: {path})")
    info = BY_HANDLE_FILE_INFORMATION()
    try:
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise _fail(f"GetFileInformationByHandle({path})")
        if info.dwFileAttributes & (
            FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT
        ) != FILE_ATTRIBUTE_DIRECTORY:
            raise StagingProvisionError(f"Unsafe directory object: {path}")
        return handle, {
            "volume": int(info.dwVolumeSerialNumber),
            "file_id": (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow),
        }
    except BaseException:
        kernel.CloseHandle(handle)
        raise


def _walk_and_pin(path: Path) -> list[tuple[Path, Any, dict[str, Any]]]:
    absolute = Path(os.path.abspath(path))
    drive = Path(absolute.anchor)
    components = absolute.parts[1:]
    current = drive
    result: list[tuple[Path, Any, dict[str, Any]]] = []
    try:
        handle, identity = _pin_directory(current)
        result.append((current, handle, identity))
        for component in components:
            current = current / component
            handle, identity = _pin_directory(current)
            result.append((current, handle, identity))
        return result
    except BaseException:
        _close_pins(result)
        raise


def _close_pins(pins: list[tuple[Path, Any, dict[str, Any]]]) -> None:
    kernel, _advapi = _apis()
    errors = []
    while pins:
        path, handle, _identity = pins.pop()
        if not kernel.CloseHandle(handle):
            errors.append(str(_fail(f"CloseHandle({path})")))
    if errors:
        raise StagingProvisionError("; ".join(errors))


def _registration_path(sid: str) -> Path:
    return REGISTRATION_DIRECTORY / f"{sid}.json"


def _read_registration(sid: str, root: Path) -> None:
    path = _registration_path(sid)
    _verify_sddl(path, _registration_sddl(sid))
    kernel, _advapi = _apis()
    attrs = int(kernel.GetFileAttributesW(str(path)))
    if attrs == INVALID_FILE_ATTRIBUTES:
        raise _fail("GetFileAttributesW(registration)")
    if attrs & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY):
        raise StagingProvisionError("Provisioned staging registration is not a regular file")
    handle = kernel.CreateFileW(
        str(path),
        GENERIC_READ | FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ,
        None,
        OPEN_EXISTING,
        FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise _fail("CreateFileW(registration)")
    try:
        info = BY_HANDLE_FILE_INFORMATION()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise _fail("GetFileInformationByHandle(registration)")
        if (
            info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT
            or int(info.nNumberOfLinks) != 1
        ):
            raise StagingProvisionError("Provisioned registration identity is unsafe")
        chunks = []
        while True:
            buffer = ctypes.create_string_buffer(4096)
            read = wintypes.DWORD()
            if not kernel.ReadFile(handle, buffer, len(buffer), ctypes.byref(read), None):
                raise _fail("ReadFile(registration)")
            if not read.value:
                break
            chunks.append(buffer.raw[: read.value])
        record = json.loads(b"".join(chunks).decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise StagingProvisionError(f"Cannot read staging registration: {exc}") from exc
    finally:
        kernel.CloseHandle(handle)
    expected = {"format": FORMAT, "user_sid": sid, "staging_root": str(root)}
    if record != expected:
        raise StagingProvisionError("Staging registration does not match this user/root")


class StagingRootPin:
    """Pin the approved root's ancestry and registration during a migration."""

    def __init__(self) -> None:
        self.sid = ""
        self.root = Path()
        self.handles: list[tuple[Path, Any, dict[str, Any]]] = []
        self._child_handles: dict[Path, tuple[Any, dict[str, Any]]] = {}

    def __enter__(self) -> "StagingRootPin":
        if _is_elevated_admin():
            raise StagingProvisionError(
                "Private migration must run non-elevated; use the provisioning helper only for setup"
            )
        sid = _current_sid()
        root = ROOT_PARENT / sid
        if os.name != "nt":
            raise StagingProvisionError("Private migration staging requires Windows")
        # Program Files is the OS trust anchor. Pin existing ancestors without
        # imposing this feature's private ACL on legitimate Windows ancestors.
        self.handles = _walk_and_pin(root)
        try:
            _verify_trusted_path_acls(
                [
                    Path("C:\\"),
                    Path(r"C:\Program Files"),
                    ROOT_PARENT,
                    root,
                ],
                verify_final_parent=False,
            )
            _verify_trusted_path_acls(
                [
                    Path("C:\\"),
                    Path(r"C:\Program Files"),
                    ROOT_PARENT,
                    REGISTRATION_DIRECTORY,
                ]
            )
            _verify_sddl(ROOT_PARENT, _base_sddl())
            _verify_sddl(REGISTRATION_DIRECTORY, _base_sddl())
            _verify_sddl(root, _root_sddl(sid))
            reg_pins = _walk_and_pin(REGISTRATION_DIRECTORY)
            self.handles.extend(reg_pins[len(_parts(root.drive)):])
            _read_registration(sid, root)
            self.sid = sid
            self.root = root
            return self
        except BaseException:
            _close_pins(self.handles)
            self.handles = []
            raise

    def require_root(self, supplied: str | Path) -> Path:
        path = Path(supplied)
        try:
            resolved = path.resolve(strict=True)
            expected = self.root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise StagingProvisionError(f"Cannot resolve approved staging root: {exc}") from exc
        if resolved != expected:
            raise StagingProvisionError(
                f"Manifest staging root must equal the provisioned root {self.root}"
            )
        return expected

    def contained_path(self, candidate: str | Path, *, label: str) -> Path:
        path = Path(candidate)
        try:
            root = self.root.resolve(strict=True)
            resolved = path.resolve(strict=False)
            resolved.relative_to(root)
        except ValueError as exc:
            raise StagingProvisionError(f"{label} escapes approved staging root") from exc
        except (OSError, RuntimeError) as exc:
            raise StagingProvisionError(f"Cannot safely resolve {label}: {exc}") from exc
        if resolved == root:
            raise StagingProvisionError(f"{label} must be below the staging root")
        return path

    def ensure_directory(self, path: str | Path) -> Path:
        candidate = self.contained_path(path, label="Staging directory")
        relative = candidate.relative_to(self.root)
        current = self.root
        for component in relative.parts:
            current = current / component
            self.contained_path(current, label="Staging directory")
            try:
                current.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise StagingProvisionError(
                    f"Cannot create staging directory {current}: {exc}"
                ) from exc
            if current.is_symlink() or not current.is_dir():
                raise StagingProvisionError(
                    f"Staging child is not a regular directory: {current}"
                )
            _verify_child_sddl(current, self.sid)
            if current not in self._child_handles:
                handle, identity = _pin_directory(current)
                self._child_handles[current] = (handle, identity)
        return candidate

    def verify_directory(self, path: str | Path) -> Path:
        candidate = self.contained_path(path, label="Staging directory")
        if candidate == self.root:
            pinned = next(
                ((handle, identity) for item, handle, identity in self.handles if item == self.root),
                None,
            )
            if pinned is None:
                raise StagingProvisionError("Approved staging root is not pinned")
            return candidate
        if candidate not in self._child_handles:
            raise StagingProvisionError(
                f"Staging directory was not pinned before use: {candidate}"
            )
        current = candidate
        handle, identity = self._child_handles[current]
        check, now = _pin_directory(current)
        try:
            if identity != now:
                raise StagingProvisionError(
                    f"Staging directory identity changed: {current}"
                )
        finally:
            _kernel, _advapi = _apis()
            _kernel.CloseHandle(check)
        return candidate

    def __exit__(self, exc_type, exc, traceback) -> None:
        errors: list[str] = []
        for path, (handle, _identity) in list(self._child_handles.items())[::-1]:
            kernel, _advapi = _apis()
            if not kernel.CloseHandle(handle):
                errors.append(str(_fail(f"CloseHandle({path})")))
        self._child_handles.clear()
        try:
            _close_pins(self.handles)
        except StagingProvisionError as close_error:
            errors.append(str(close_error))
        if errors and exc is None:
            raise StagingProvisionError("; ".join(errors))


def _parts(drive: str) -> tuple[str, ...]:
    return Path(drive).parts


def _ensure_directory(path: Path, sddl: str) -> None:
    try:
        path.mkdir()
    except FileExistsError:
        if path.is_symlink() or not path.is_dir():
            raise StagingProvisionError(f"Provisioning path is not a regular directory: {path}")
    except OSError as exc:
        raise StagingProvisionError(f"Cannot create provisioning directory {path}: {exc}") from exc
    kernel, _advapi = _apis()
    before_handle, before_identity = _pin_directory(path)
    if not kernel.CloseHandle(before_handle):
        raise _fail(f"CloseHandle(provisioning directory: {path})")
    _set_sddl(path, sddl)
    _verify_sddl(path, sddl)
    after_handle, after_identity = _pin_directory(path)
    try:
        if before_identity != after_identity:
            raise StagingProvisionError(
                f"Provisioning directory identity changed while setting ACL: {path}"
            )
    finally:
        if not kernel.CloseHandle(after_handle):
            raise _fail(f"CloseHandle(provisioning directory: {path})")


def _registration_phase(_phase: str) -> None:
    return None


def _identity_from_handle(handle: Any, operation: str) -> tuple[int, int, int]:
    kernel, _advapi = _apis()
    info = BY_HANDLE_FILE_INFORMATION()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise _fail(f"GetFileInformationByHandle({operation})")
    if int(info.dwFileAttributes) & FILE_ATTRIBUTE_REPARSE_POINT:
        raise StagingProvisionError(f"Reparse-point registration object: {operation}")
    if int(info.nNumberOfLinks) != 1:
        raise StagingProvisionError(f"Hard-linked registration object: {operation}")
    return (
        int(info.dwVolumeSerialNumber),
        (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow),
        int(info.nFileSizeHigh) << 32 | int(info.nFileSizeLow),
    )


def _identity_at_path(path: Path, operation: str) -> tuple[int, int, int]:
    kernel, _advapi = _apis()
    handle = kernel.CreateFileW(
        str(path),
        FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise _fail(f"CreateFileW({operation}: {path})")
    error = None
    identity = None
    try:
        identity = _identity_from_handle(handle, operation)
    except BaseException as exc:
        error = exc
    close_error = _close_handle_error(
        kernel,
        handle,
        f"CloseHandle({operation}: {path})",
    )
    if close_error is not None:
        if error is not None:
            try:
                error.add_note(str(close_error))
            except AttributeError:
                pass
        else:
            error = close_error
    if error is not None:
        raise error
    return identity


def _write_registration(path: Path, sid: str, root: Path) -> None:
    record = {
        "format": FORMAT,
        "user_sid": sid,
        "staging_root": str(root),
    }
    encoded = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if os.path.lexists(path):
        raise StagingProvisionError(
            f"Refusing to replace existing registration: {path}"
        )
    temp = path.with_name(f".{path.name}.partial-{uuid.uuid4().hex}")
    kernel, _advapi = _apis()
    handle = wintypes.HANDLE(-1).value
    owned_identity = None
    published = False
    try:
        handle = _open_registration_temp(kernel, temp)
        owned_identity = _identity_from_handle(
            handle,
            f"new registration temporary: {temp}",
        )
        _registration_phase("created")
        offset = 0
        while offset < len(encoded):
            buffer = ctypes.create_string_buffer(encoded[offset:])
            written = wintypes.DWORD()
            if not kernel.WriteFile(
                handle,
                buffer,
                len(encoded) - offset,
                ctypes.byref(written),
                None,
            ):
                raise _fail(f"WriteFile(registration temporary: {temp})")
            if written.value == 0:
                raise StagingProvisionError(
                    f"Short write while creating registration temporary: {temp}"
                )
            offset += written.value
        if _identity_from_handle(
            handle,
            f"registration temporary after write: {temp}",
        )[:2] != owned_identity[:2]:
            raise StagingProvisionError(
                f"Registration temporary identity changed: {temp}"
            )
        _registration_phase("written")
        if not kernel.FlushFileBuffers(handle):
            raise _fail(f"FlushFileBuffers(registration temporary: {temp})")
        _registration_phase("flushed")
        _set_sddl_handle(handle, _registration_sddl(sid))
        _registration_phase("security-applied")
        _verify_sddl_handle(handle, _registration_sddl(sid))
        if _identity_from_handle(
            handle,
            f"verify registration security: {temp}",
        )[:2] != owned_identity[:2]:
            raise StagingProvisionError(
                f"Registration temporary identity changed during ACL verification: {temp}"
            )
        _registration_phase("security-verified")
        _readback_handle(handle, encoded, temp)
        _registration_phase("read-back-verified")
        _registration_phase("before-publication")
        _rename_registration_handle(handle, path)
        published = True
        _registration_phase("published")
        if not path.is_file() or path.is_symlink():
            raise StagingProvisionError(
                f"Registration publication is not a regular file: {path}"
            )
        if _identity_from_handle(
            handle,
            f"published registration handle: {path}",
        )[:2] != owned_identity[:2]:
            raise StagingProvisionError(
                f"Owned registration identity changed after publication: {path}"
            )
        _verify_handle_path(handle, path)
        _verify_sddl_handle(handle, _registration_sddl(sid))
        _registration_phase("post-publish-verified")
        close_error = _close_handle_error(
            kernel,
            handle,
            f"CloseHandle(published registration: {path})",
        )
        if close_error is not None:
            raise close_error
        handle = wintypes.HANDLE(-1).value
    except BaseException as original:
        cleanup_errors = []
        artifact = path if published else temp
        delete_requested = False
        if handle != wintypes.HANDLE(-1).value:
            try:
                handle_identity = _identity_from_handle(
                    handle,
                    f"registration cleanup ownership check: {artifact}",
                )
                if (
                    owned_identity is not None
                    and handle_identity[:2] != owned_identity[:2]
                ):
                    cleanup_errors.append(
                        f"owned identity changed; retained artifact: {artifact}"
                    )
                else:
                    disposition = _FILE_DISPOSITION_INFO(True)
                    if not kernel.SetFileInformationByHandle(
                        handle,
                        FILE_DISPOSITION_INFO_CLASS,
                        ctypes.byref(disposition),
                        ctypes.sizeof(disposition),
                    ):
                        cleanup_errors.append(
                            str(_fail(
                                f"SetFileInformationByHandle(cleanup registration: {artifact})"
                            ))
                        )
                    else:
                        delete_requested = True
            except BaseException as cleanup_exc:
                cleanup_errors.append(str(cleanup_exc))
            close_error = _close_handle_error(
                kernel,
                handle,
                f"CloseHandle(registration cleanup: {artifact})",
            )
            if close_error is not None:
                cleanup_errors.append(str(close_error))
            if delete_requested and os.path.lexists(artifact):
                try:
                    remaining_identity = _identity_at_path(
                        artifact,
                        "verify registration cleanup",
                    )
                    if (
                        owned_identity is not None
                        and remaining_identity[:2] == owned_identity[:2]
                    ):
                        cleanup_errors.append(
                            f"owned registration artifact remains: {artifact}"
                        )
                    else:
                        cleanup_errors.append(
                            f"registration path was replaced; external artifact preserved: {artifact}"
                        )
                except BaseException as cleanup_exc:
                    cleanup_errors.append(
                        f"cannot verify whether registration artifact remains at "
                        f"{artifact}: {cleanup_exc}"
                    )
        if cleanup_errors:
            try:
                original.add_note(
                    f"Registration artifact may remain at {artifact}; cleanup failed: "
                    + "; ".join(cleanup_errors)
                )
            except AttributeError:
                pass
        raise


def provision_user_staging(user_sid: str) -> Path:
    """Provision one explicit account. This must be called elevated by an operator."""
    _require_trusted_provisioning_entry()
    sid = _validate_account_sid(user_sid)
    _kernel, _advapi = _apis()
    if not _is_elevated_admin():
        raise StagingProvisionError("Provisioning requires an elevated administrator")
    trusted_parent = Path(r"C:\Program Files")
    if trusted_parent.is_symlink() or not trusted_parent.is_dir():
        raise StagingProvisionError("C:\\Program Files is unavailable or redirected")
    with _se_restore_privilege():
        anchor_pins = _walk_and_pin(trusted_parent)
        try:
            _verify_trusted_path_acls(
                [Path("C:\\"), trusted_parent]
            )
            _ensure_directory(ROOT_PARENT, _base_sddl())
            _ensure_directory(REGISTRATION_DIRECTORY, _base_sddl())
            root = ROOT_PARENT / sid
            _ensure_directory(root, _root_sddl(sid))
            _verify_trusted_path_acls(
                [Path("C:\\"), trusted_parent, ROOT_PARENT, root],
                verify_final_parent=False,
            )
            _verify_trusted_path_acls(
                [
                    Path("C:\\"),
                    trusted_parent,
                    ROOT_PARENT,
                    REGISTRATION_DIRECTORY,
                ]
            )
            registration = _registration_path(sid)
            if registration.exists():
                _verify_sddl(registration, _registration_sddl(sid))
                _read_registration(sid, root)
            else:
                _write_registration(registration, sid, root)
            _verify_sddl(ROOT_PARENT, _base_sddl())
            _verify_sddl(REGISTRATION_DIRECTORY, _base_sddl())
            _verify_sddl(root, _root_sddl(sid))
            return root
        finally:
            _close_pins(anchor_pins)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Provision private migration staging for one explicit Windows user SID"
    )
    parser.add_argument("--user-sid", required=True)
    args = parser.parse_args(argv)
    try:
        root = provision_user_staging(args.user_sid)
    except StagingProvisionError as exc:
        print(f"Provisioning failed: {exc}")
        return 1
    print(f"Provisioned private migration staging: {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
