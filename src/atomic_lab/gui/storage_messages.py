"""Turn storage-layer failures into understandable, user-facing messages.

The reliability architecture (Phases 5-8) raises precise, technical exceptions -
:class:`~atomic_lab.storage.process_lock.ProcessLockTimeout`,
:class:`~atomic_lab.storage.database.DatabaseBusyError`,
:class:`~atomic_lab.storage.backup.BackupError`,
:class:`~atomic_lab.storage.database.MigrationError`. Those messages are written
for an engineer reading a log, not for a chess player; a raw stack trace or an
``sqlite3`` string must never be shown as an ordinary dialog.

:func:`describe_storage_error` maps such an exception to a short, plain-language
:class:`StorageMessage` and records the full diagnostic (traceback included) in
the module logger, so the detail is always available in the log while the user
only sees something actionable. It is the single place this translation lives,
so every GUI surface - backup, restore, index maintenance, startup recovery -
reports failures consistently.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from atomic_lab.storage.backup import BackupError
from atomic_lab.storage.database import DatabaseBusyError, MigrationError
from atomic_lab.storage.process_lock import ProcessLockTimeout

LOGGER = logging.getLogger(__name__)

__all__ = ["StorageMessage", "describe_storage_error", "looks_like_disk_space_error"]

#: Marker used by the storage layer when the volume cannot hold an operation.
_DISK_SPACE_MARKERS = ("insufficient disk space", "no space left on device")


@dataclass(frozen=True)
class StorageMessage:
    """A ready-to-display message for a storage failure.

    ``retryable`` is ``True`` when the same action can simply be tried again
    shortly (the database is momentarily busy), and ``False`` when the user has
    to change something first (free disk space, choose a valid backup).
    """

    title: str
    body: str
    retryable: bool = False


def looks_like_disk_space_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a disk-space admission/creation failure."""
    message = str(exc).lower()
    return any(marker in message for marker in _DISK_SPACE_MARKERS)


def describe_storage_error(
    exc: BaseException, *, operation: str = "The storage operation"
) -> StorageMessage:
    """Map a storage exception to a plain-language user message.

    The full exception - including its traceback - is logged so diagnostics are
    preserved; only a short, actionable summary is returned for display.
    """
    LOGGER.error("%s failed: %s", operation, exc, exc_info=exc)

    if isinstance(exc, DatabaseBusyError):
        return StorageMessage(
            title="Database temporarily unavailable",
            body=(
                "Another program is writing this database right now, so the "
                "operation could not start. Nothing was changed - please try "
                "again in a moment."
            ),
            retryable=True,
        )
    if isinstance(exc, ProcessLockTimeout):
        return StorageMessage(
            title="Another Atomic Lab window is using the database",
            body=(
                "A different Atomic Lab window currently owns this database, so "
                "maintenance cannot run while it is working. Nothing was changed "
                "- close the other window or try again shortly."
            ),
            retryable=True,
        )
    if isinstance(exc, BackupError):
        if looks_like_disk_space_error(exc):
            return StorageMessage(
                title="Not enough free disk space",
                body=(
                    "There is not enough free space on the drive that holds the "
                    "database and its backups to do this safely. Free up some "
                    "disk space and try again; the database has not been changed."
                ),
                retryable=False,
            )
        return StorageMessage(
            title="Backup or restore failed",
            body=f"{exc}",
            retryable=False,
        )
    if isinstance(exc, MigrationError):
        return StorageMessage(
            title="Database maintenance problem",
            body=(
                f"{exc}\n\nThe database was left in a safe, recoverable state; "
                "you can retry the maintenance later."
            ),
            retryable=False,
        )
    if isinstance(exc, OSError):
        return StorageMessage(
            title="File access problem",
            body=(
                "A file needed for this operation could not be read or written "
                f"({exc}). Check that the folder exists and is writable."
            ),
            retryable=False,
        )
    # Any other error: still never surface a traceback, but keep the message.
    detail = str(exc).strip() or exc.__class__.__name__
    return StorageMessage(
        title="Unexpected storage error",
        body=(
            f"{detail}\n\nYour database has not been changed. Detailed "
            "diagnostics were written to the application log."
        ),
        retryable=False,
    )
