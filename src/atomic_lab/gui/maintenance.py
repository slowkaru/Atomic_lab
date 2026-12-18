"""Reusable GUI pieces for non-blocking database maintenance (Phase 9).

Two small, focused tools live here so every maintenance surface built on the
Phase 5-8 storage layer behaves the same way:

* :class:`MaintenanceTask` - a :class:`~PySide6.QtCore.QRunnable` that runs one
  storage call off the GUI thread, forwards cooperative progress, and reports the
  result or the *exception object* (so the caller can translate it, never a raw
  stack trace). It is paired with :class:`MaintenanceRelay`, which delivers those
  signals to plain callbacks on the owning widget's thread - the same
  destroy-safe relay pattern the rest of the GUI already uses
  (``atomic_lab.gui.workers``).
* :class:`RestoreBackupDialog` - the read-only chooser for a restoration, which
  lists the verified backups with their timestamp, size, schema version and
  operation so the user can see exactly which snapshot will replace the database.

Neither performs any storage work itself; they only marshal it onto a worker and
present it safely, so the maintenance logic stays in the storage layer.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.storage import backup as backup_store

LOGGER = logging.getLogger(__name__)

__all__ = [
    "MaintenanceTask",
    "MaintenanceRelay",
    "RestoreBackupDialog",
    "human_size",
    "describe_backup",
]


def human_size(size_bytes: int) -> str:
    """Format a byte count for display (e.g. ``12.3 MB``)."""
    value = float(max(0, int(size_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"  # pragma: no cover - unreachable, kept for clarity


def describe_backup(path: Path) -> str:
    """A one-line, human-readable summary of a verified backup."""
    metadata = backup_store.read_backup_metadata(path)
    if metadata is None:
        return f"{path.name}  (metadata unavailable)"
    stamp = metadata.created_at.replace("T", " ").replace("+00:00", " UTC")
    return (
        f"{stamp}  ·  {human_size(metadata.size_bytes)}  ·  "
        f"schema v{metadata.schema_version}  ·  {metadata.operation}"
    )


class MaintenanceSignals(QObject):
    """Signals emitted by :class:`MaintenanceTask` (owned by the creating thread)."""

    progress = Signal(str, str)
    result = Signal(object)
    error = Signal(object)


class MaintenanceTask(QRunnable):
    """Run one maintenance function on a worker thread with a cancel handle.

    ``function(cancel_event, progress)`` receives the cooperative
    :class:`threading.Event` the storage layer polls and a ``progress(label,
    detail)`` callback it may call as often as it likes. A raised exception is
    forwarded *as the exception object* through :attr:`MaintenanceSignals.error`,
    never as a stringified traceback, so the GUI can present a translated
    message while the diagnostics stay in the log.
    """

    def __init__(
        self,
        function: Callable[[threading.Event, Callable[[str, str], None]], object],
        cancel_event: threading.Event,
    ) -> None:
        super().__init__()
        self._function = function
        self._cancel_event = cancel_event
        self.signals = MaintenanceSignals()

    @Slot()
    def run(self) -> None:  # noqa: D401 - QRunnable entry point
        try:
            value = self._function(self._cancel_event, self._emit_progress)
        except Exception as exc:  # noqa: BLE001 - forwarded for translation
            self.signals.error.emit(exc)
        else:
            self.signals.result.emit(value)

    def _emit_progress(self, label: str, detail: str = "") -> None:
        self.signals.progress.emit(label, detail)


class MaintenanceRelay(QObject):
    """Deliver a task's signals to plain callbacks on the owning widget's thread.

    Parented to the owning widget, so Qt tears the connections down with it and a
    worker can never update a deleted widget (mirrors
    :class:`atomic_lab.gui.workers.CallbackRelay`).
    """

    def __init__(
        self,
        on_progress: Callable[[str, str], None],
        on_result: Callable[[object], None],
        on_error: Callable[[BaseException], None],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_progress = on_progress
        self._on_result = on_result
        self._on_error = on_error

    @Slot(str, str)
    def deliver_progress(self, label: str, detail: str) -> None:
        self._on_progress(label, detail)

    @Slot(object)
    def deliver_result(self, value: object) -> None:
        self._on_result(value)

    @Slot(object)
    def deliver_error(self, exc: object) -> None:
        self._on_error(exc)  # type: ignore[arg-type]


class RestoreBackupDialog(QDialog):
    """Let the user pick which verified backup to restore.

    Read-only: it only selects a path. The caller performs the explicit
    confirmation and the actual restoration, so this dialog can never, by
    itself, touch the database.
    """

    def __init__(self, backups: list[Path], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Restore database from backup")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Choose the backup to restore. The current database is preserved "
            "until the selected backup is verified, so an interrupted restore "
            "leaves it intact."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.list = QListWidget()
        for path in backups:
            item = QListWidgetItem(f"{describe_backup(path)}\n{path.name}")
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            item.setToolTip(str(path))
            self.list.addItem(item)
        layout.addWidget(self.list, 1)
        if backups:
            self.list.setCurrentRow(0)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def selected_path(self) -> Path | None:
        """The chosen backup path, or ``None`` when nothing is selected."""
        item = self.list.currentItem()
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return Path(str(data)) if data is not None else None
