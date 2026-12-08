"""Phase 9: storage failures become plain-language, non-traceback messages.

:func:`describe_storage_error` is the single translation point the Storage page
(and any future surface) uses. These tests pin the mapping for each reliability
exception, including the two behaviours that matter most to a user: a
momentarily busy database is marked *retryable*, and no raw stack trace is ever
put in front of the user.
"""

from __future__ import annotations

import pytest

from atomic_lab.gui.storage_messages import (
    StorageMessage,
    describe_storage_error,
    looks_like_disk_space_error,
)
from atomic_lab.storage.backup import BackupError
from atomic_lab.storage.database import DatabaseBusyError, MigrationError
from atomic_lab.storage.process_lock import ProcessLockTimeout


def test_busy_database_is_retryable() -> None:
    message = describe_storage_error(DatabaseBusyError("database is locked"))
    assert isinstance(message, StorageMessage)
    assert message.retryable is True
    assert "temporarily unavailable" in message.title.lower()


def test_cross_process_owner_is_retryable() -> None:
    message = describe_storage_error(
        ProcessLockTimeout("timed out waiting for exclusive ownership")
    )
    assert message.retryable is True
    assert "another atomic lab" in message.title.lower()


def test_insufficient_disk_space_is_not_retryable() -> None:
    exc = BackupError("insufficient disk space for the backup on C:\\ (needs 2 GB)")
    message = describe_storage_error(exc)
    assert message.retryable is False
    assert "disk space" in message.title.lower()


def test_generic_backup_error_is_reported_verbatim() -> None:
    message = describe_storage_error(BackupError("backup is not a valid database"))
    assert message.retryable is False
    assert "not a valid database" in message.body


def test_migration_error_is_explained() -> None:
    message = describe_storage_error(MigrationError("unexpected migration state 'x'"))
    assert message.retryable is False
    assert "unexpected migration state" in message.body
    assert "recoverable" in message.body.lower()


def test_os_error_is_reported_as_file_access() -> None:
    message = describe_storage_error(FileNotFoundError("missing backup directory"))
    assert message.retryable is False
    assert "file" in message.title.lower()


def test_unknown_error_never_leaks_a_traceback() -> None:
    try:
        raise RuntimeError("something exploded deep in the stack")
    except RuntimeError as exc:
        message = describe_storage_error(exc)
    assert "something exploded deep in the stack" in message.body
    # No traceback machinery is ever surfaced.
    assert "Traceback" not in message.body
    assert "atomic_lab" not in message.body


def test_operation_name_is_recorded_in_the_log(caplog) -> None:
    with caplog.at_level("ERROR"):
        describe_storage_error(RuntimeError("boom"), operation="Index maintenance")
    assert any("Index maintenance failed" in record.message for record in caplog.records)
    # The logged record carries the exception so diagnostics are preserved.
    assert any(record.exc_info for record in caplog.records)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("insufficient disk space", True),
        ("No space left on device", True),
        ("backup verification failed", False),
    ],
)
def test_disk_space_detection(text: str, expected: bool) -> None:
    assert looks_like_disk_space_error(RuntimeError(text)) is expected
