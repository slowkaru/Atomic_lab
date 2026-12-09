from __future__ import annotations

import logging
import shutil
import threading
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, QThreadPool, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.gui.layout_parts import page_root
from atomic_lab.gui.maintenance import (
    MaintenanceRelay,
    MaintenanceTask,
    RestoreBackupDialog,
    describe_backup,
    human_size,
)
from atomic_lab.gui.storage_messages import describe_storage_error
from atomic_lab.gui.wheel_safe import WheelSafeComboBox, WheelSafeDoubleSpinBox, WheelSafeSpinBox
from atomic_lab.gui.themes import (
    APP_PALETTES,
    BOARD_PRESETS,
    AppearanceSettings,
    BoardTheme,
    is_valid_color,
    load_appearance,
    save_appearance,
)
from atomic_lab.gui.workers import run_async
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import MoveRepository, SettingsRepository

LOGGER = logging.getLogger(__name__)

# Human-readable labels for the durable maintenance states, so the Storage
# section never shows a raw state key to the user.
_MAINTENANCE_STATE_LABELS = {
    "schema_pending": "Preparing the database…",
    "schema_ready": "Explorer index maintenance has not run yet",
    "coverage_pending": "Explorer data preparation pending",
    "coverage_running": "Preparing Explorer data…",
    "index_pending": "Explorer index not built yet",
    "index_building": "Explorer index build was interrupted",
    "index_verifying": "Explorer index verification was interrupted",
    "publish_pending": "Explorer index ready to publish",
    "complete": "Up to date",
}


class SettingsPage(QWidget):
    settings_saved = Signal()
    profile_saved = Signal(str)
    performance_overlay_changed = Signal(bool)
    database_restored = Signal()

    def __init__(
        self,
        database: Database,
        credentials: CredentialStore,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.database = database
        self.credentials = credentials
        self.repository = SettingsRepository(database)
        self._workers = []
        self._loading_appearance = False
        self._board_theme_template = BoardTheme()
        self._build_ui()
        self._load()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        container = QWidget()
        root = page_root(container)
        title = QLabel("Settings")
        title.setObjectName("Title")
        root.addWidget(title)

        profile_title = QLabel("Profile")
        profile_title.setObjectName("SectionTitle")
        root.addWidget(profile_title)
        profile_description = QLabel("Choose the name shown on your Home dashboard.")
        profile_description.setObjectName("Muted")
        profile_description.setWordWrap(True)
        root.addWidget(profile_description)
        profile_row = QHBoxLayout()
        self.display_name = QLineEdit()
        self.display_name.setMaxLength(48)
        self.display_name.setPlaceholderText("Display name")
        self.save_profile_button = QPushButton("Save Changes")
        profile_row.addWidget(self.display_name, 1)
        profile_row.addWidget(self.save_profile_button)
        root.addLayout(profile_row)
        self.profile_status = QLabel("")
        self.profile_status.setObjectName("Muted")
        root.addWidget(self.profile_status)

        ai_title = QLabel("AI coach")
        ai_title.setObjectName("SectionTitle")
        root.addWidget(ai_title)

        ai_warning_row = QHBoxLayout()
        ai_warning_icon = QLabel()
        ai_warning_icon.setPixmap(
            self.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning).pixmap(20, 20)
        )
        ai_warning_row.addWidget(ai_warning_icon, 0, Qt.AlignmentFlag.AlignTop)
        ai_warning = QLabel(
            "Experimental Feature\n\n"
            "LLM AI integration is currently untested and may not work as intended. It could "
            "produce unexpected results or cause application instability, including crashes.\n\n"
            "This feature is experimental and is still being developed."
        )
        ai_warning.setObjectName("Warning")
        ai_warning.setWordWrap(True)
        ai_warning.setStyleSheet(
            "background-color: rgba(237, 155, 75, 0.15);"
            "color: #ed9b4b;"
            "border: 1px solid #ed9b4b;"
            "border-radius: 6px;"
            "padding: 8px;"
        )
        ai_warning_row.addWidget(ai_warning, 1)
        root.addLayout(ai_warning_row)

        form = QFormLayout()
        self.provider = WheelSafeComboBox()
        self.provider.addItems(["ollama", "openai", "gemini"])
        self.model = QLineEdit()
        self.endpoint = QLineEdit()
        self.endpoint.setPlaceholderText("Leave blank for the provider default")
        self.temperature = WheelSafeDoubleSpinBox()
        self.temperature.setRange(0.0, 2.0)
        self.temperature.setSingleStep(0.1)
        self.timeout = WheelSafeDoubleSpinBox()
        self.timeout.setRange(1.0, 300.0)
        self.timeout.setSuffix(" s")
        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setPlaceholderText("Stored in Windows Credential Manager; never displayed")
        for label, widget in (
            ("Provider", self.provider),
            ("Model", self.model),
            ("Endpoint", self.endpoint),
            ("Temperature", self.temperature),
            ("Timeout", self.timeout),
            ("API key", self.api_key),
        ):
            form.addRow(label, widget)
        root.addLayout(form)

        ai_buttons = QHBoxLayout()
        self.save_button = QPushButton("Save settings")
        self.delete_key_button = QPushButton("Delete saved API key")
        self.test_button = QPushButton("Test provider")
        ai_buttons.addWidget(self.save_button)
        ai_buttons.addWidget(self.delete_key_button)
        ai_buttons.addWidget(self.test_button)
        root.addLayout(ai_buttons)
        self.status = QLabel("API keys are stored only in Windows Credential Manager.")
        self.status.setObjectName("Muted")
        root.addWidget(self.status)

        appearance_title = QLabel("Appearance")
        appearance_title.setObjectName("SectionTitle")
        root.addWidget(appearance_title)
        appearance_form = QFormLayout()
        self.app_theme = WheelSafeComboBox()
        for key, label in (
            ("dark", "Dark"),
            ("light", "Light"),
            ("midnight", "Midnight"),
            ("contrast", "High contrast"),
        ):
            self.app_theme.addItem(label, key)
        self.board_preset = WheelSafeComboBox()
        for key, label in (
            ("lichess_brown", "Lichess Brown"),
            ("lichess_blue", "Lichess Blue"),
            ("green", "Green"),
            ("walnut", "Walnut"),
            ("slate", "Slate"),
            ("custom", "Custom"),
        ):
            self.board_preset.addItem(label, key)
        appearance_form.addRow("App theme", self.app_theme)
        appearance_form.addRow("Board preset", self.board_preset)
        self.piece_set = WheelSafeComboBox()
        self.piece_set.addItem("Cburnett (Lichess)", "cburnett")
        self.piece_set.addItem("Unicode", "unicode")
        appearance_form.addRow("Piece set", self.piece_set)
        for label, attribute in (
            ("Light squares", "light_square"),
            ("Dark squares", "dark_square"),
            ("Last move", "last_move_square"),
            ("Selected square", "selected_square"),
            ("Coordinates", "coordinate"),
            ("Accent", "accent"),
        ):
            self._add_color_row(appearance_form, label, attribute)
        self.show_coordinates = QCheckBox("Show board coordinates")
        self.show_legal_moves = QCheckBox("Show legal move hints")
        appearance_form.addRow(self.show_coordinates)
        appearance_form.addRow(self.show_legal_moves)
        self.performance_overlay = QCheckBox("Developer Performance Overlay")
        self.performance_overlay.setToolTip(
            "Show an FPS / CPU / GPU readout in the corner. Disabled by default."
        )
        appearance_form.addRow(self.performance_overlay)
        root.addLayout(appearance_form)

        engine_title = QLabel("Engine defaults")
        engine_title.setObjectName("SectionTitle")
        root.addWidget(engine_title)
        engine_form = QFormLayout()
        self.depth = WheelSafeSpinBox()
        self.depth.setRange(1, 99)
        self.movetime = WheelSafeSpinBox()
        self.movetime.setRange(1, 600_000)
        self.movetime.setSuffix(" ms")
        self.threads = WheelSafeSpinBox()
        self.threads.setRange(1, 64)
        self.hash_mb = WheelSafeSpinBox()
        self.hash_mb.setRange(1, 4096)
        self.hash_mb.setSuffix(" MB")
        self.multipv = WheelSafeSpinBox()
        self.multipv.setRange(1, 10)
        for label, widget in (
            ("Depth", self.depth),
            ("Move time", self.movetime),
            ("Threads", self.threads),
            ("Hash", self.hash_mb),
            ("MultiPV", self.multipv),
        ):
            engine_form.addRow(label, widget)
        root.addLayout(engine_form)

        accounts_title = QLabel("Player accounts (Mistake Database)")
        accounts_title.setObjectName("SectionTitle")
        root.addWidget(accounts_title)
        accounts_form = QFormLayout()
        self.lichess_username = QLineEdit()
        self.lichess_username.setPlaceholderText("Your Lichess username")
        self.chesscom_username = QLineEdit()
        self.chesscom_username.setPlaceholderText("Your Chess.com username")
        accounts_form.addRow("Lichess username", self.lichess_username)
        accounts_form.addRow("Chess.com username", self.chesscom_username)
        root.addLayout(accounts_form)

        self._build_storage_section(root)
        root.addStretch(1)
        scroll.setWidget(container)
        outer.addWidget(scroll)

        self.provider.currentTextChanged.connect(self._provider_changed)
        self.board_preset.currentIndexChanged.connect(self._board_preset_changed)
        for attribute in (
            "light_square",
            "dark_square",
            "last_move_square",
            "selected_square",
            "coordinate",
        ):
            getattr(self, attribute).textChanged.connect(self._color_edited)
        self.save_button.clicked.connect(self._save)
        self.performance_overlay.toggled.connect(self._performance_overlay_toggled)
        self.save_profile_button.clicked.connect(self._save_profile)
        self.delete_key_button.clicked.connect(self._delete_key)
        self.test_button.clicked.connect(self._test_provider)

    # ------------------------------------------------------------------ #
    # Storage maintenance (Phase 9): backup, index maintenance, restore
    # ------------------------------------------------------------------ #

    def _build_storage_section(self, root: QVBoxLayout) -> None:
        """Build the "Storage" section: status, actions and progress.

        Every action is dispatched to a dedicated single-thread worker pool (see
        :meth:`_start_storage_task`), so the GUI thread never blocks behind a
        backup, an index build/verify/publish or a restoration.
        """
        title = QLabel("Storage")
        title.setObjectName("SectionTitle")
        root.addWidget(title)
        description = QLabel(
            "Create verified backups, build the Explorer index, and restore a "
            "backup. These tasks run in the background, so you can keep using "
            "Atomic Lab while they work."
        )
        description.setObjectName("Muted")
        description.setWordWrap(True)
        root.addWidget(description)

        self.storage_status = QLabel("")
        self.storage_status.setObjectName("Muted")
        self.storage_status.setWordWrap(True)
        self.storage_status.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        root.addWidget(self.storage_status)

        buttons = QHBoxLayout()
        self.backup_button = QPushButton("Create verified backup")
        self.maintenance_button = QPushButton("Build / verify Explorer index")
        self.restore_button = QPushButton("Restore from backup…")
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        for button, handler in (
            (self.backup_button, self._create_backup),
            (self.maintenance_button, self._run_index_maintenance),
            (self.restore_button, self._restore_backup),
            (self.cancel_button, self._cancel_maintenance),
        ):
            button.clicked.connect(handler)
            buttons.addWidget(button)
        buttons.addStretch(1)
        root.addLayout(buttons)

        self.storage_progress = QProgressBar()
        # Indeterminate: the storage layer reports meaningful milestones, not a
        # trustworthy percentage, so a spinner is more honest than a fake bar.
        self.storage_progress.setRange(0, 0)
        self.storage_progress.setTextVisible(False)
        self.storage_progress.setVisible(False)
        root.addWidget(self.storage_progress)

        self.storage_detail = QLabel("")
        self.storage_detail.setObjectName("Muted")
        self.storage_detail.setWordWrap(True)
        root.addWidget(self.storage_detail)

        # A dedicated, single-thread pool so only one maintenance task ever runs
        # at a time and the global pool used by the rest of the GUI stays free.
        self._storage_pool = QThreadPool(self)
        self._storage_pool.setMaxThreadCount(1)
        self._storage_relay: MaintenanceRelay | None = None
        self._storage_cancel: threading.Event | None = None
        self._storage_busy = False
        self._storage_cancellable = False
        self._storage_operation = "The storage operation"
        self._storage_retry: Callable[[], None] | None = None
        # Phase 10K.4: set once the application starts shutting down; no new
        # storage work may be launched and completion dialogs are suppressed.
        self._shutting_down = False

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        # Refresh the status whenever the page becomes visible so the size,
        # maintenance state and backup count reflect the latest work.
        self._refresh_storage_status()

    def _refresh_storage_status(self) -> None:
        """Show the database path/size, maintenance state and backup location."""
        database = self.database
        try:
            database_path = Path(database.path).resolve()
        except OSError:
            database_path = Path(database.path)
        size = 0
        for suffix in ("", "-wal"):
            try:
                size += Path(f"{database.path}{suffix}").stat().st_size
            except OSError:
                continue
        lines = [f"Database: {database_path}  ({human_size(size)})"]
        state = database.migration_state()
        if state is None:
            lines.append("Maintenance status: not available for this database")
        else:
            lines.append(f"Maintenance status: {_MAINTENANCE_STATE_LABELS.get(state, state)}")
        backup_dir = database.backup_dir
        if backup_dir is None:
            lines.append("Backups: not available for an in-memory database")
        else:
            backups = database.list_maintenance_backups()
            lines.append(f"Backups: {len(backups)} verified in {backup_dir}")
            try:
                usage = shutil.disk_usage(database_path.parent)
                lines.append(f"Free disk space: {human_size(usage.free)}")
            except OSError:
                lines.append("Free disk space: unavailable")
        self.storage_status.setText("\n".join(lines))

    def _set_storage_busy(self, busy: bool, *, cancellable: bool = False) -> None:
        """Toggle the busy state: actions are disabled, Cancel is enabled only
        when the running task can be stopped safely."""
        self._storage_busy = busy
        self._storage_cancellable = busy and cancellable
        for button in (self.backup_button, self.maintenance_button, self.restore_button):
            button.setEnabled(not busy)
        self.cancel_button.setEnabled(busy and cancellable)
        self.storage_progress.setVisible(busy)
        if not busy:
            self._storage_cancel = None
            relay = self._storage_relay
            self._storage_relay = None
            if relay is not None:
                relay.deleteLater()
            self.storage_detail.clear()

    def _start_storage_task(
        self,
        function: Callable[[threading.Event, Callable[[str, str], None]], object],
        *,
        operation: str,
        busy_text: str,
        on_success: Callable[[object], None],
        cancellable: bool = False,
        retry: Callable[[], None] | None = None,
    ) -> None:
        """Run one storage call on the storage worker, off the GUI thread.

        ``function(cancel_event, progress)`` receives the cooperative cancel
        event the storage layer polls and a ``progress(label, detail)`` callback.
        A raised exception is delivered as the *exception object* so the message
        shown to the user is translated (never a raw traceback) while the full
        diagnostic is logged by :func:`describe_storage_error`.
        """
        if self._shutting_down or self._storage_busy:
            return
        self._storage_operation = operation
        self._storage_retry = retry
        self._set_storage_busy(True, cancellable=cancellable)
        self.storage_detail.setText(busy_text)
        cancel = threading.Event()
        self._storage_cancel = cancel

        task = MaintenanceTask(function, cancel)
        previous = self._storage_relay
        relay = MaintenanceRelay(
            self._on_storage_progress, on_success, self._on_storage_error, self
        )
        task.signals.progress.connect(relay.deliver_progress)
        task.signals.result.connect(relay.deliver_result)
        task.signals.error.connect(relay.deliver_error)
        self._storage_relay = relay
        if previous is not None:
            previous.deleteLater()
        self._storage_pool.start(task)

    def _on_storage_progress(self, label: str, detail: str) -> None:
        self.storage_detail.setText(f"{label}… {detail}".strip() if detail else f"{label}…")

    def _on_storage_error(self, exc: BaseException) -> None:
        """Present a storage failure as a friendly message; keep the details logged."""
        message = describe_storage_error(exc, operation=self._storage_operation)
        retry = self._storage_retry
        # Mandatory cleanup runs first, even during shutdown.
        self._set_storage_busy(False)
        if self._shutting_down:
            # No dialog and no retry path once the application is shutting down.
            LOGGER.info("Storage failure during shutdown suppressed: %s", message.title)
            return
        self._refresh_storage_status()
        box = QMessageBox(self)
        box.setWindowTitle(message.title)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(message.title)
        box.setInformativeText(message.body)
        retry_button = None
        if message.retryable and retry is not None:
            retry_button = box.addButton("Try again", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if retry_button is not None and box.clickedButton() is retry_button:
            retry()

    def request_storage_cancel(self) -> None:
        """Ask the running task to stop, if it can be stopped safely.

        Only a task whose cancellation the storage layer polls cooperatively -
        index maintenance - is stopped; a backup or a restoration runs to a
        atomic, safe conclusion rather than being interrupted.
        """
        cancel = self._storage_cancel
        if cancel is not None and self._storage_cancellable:
            cancel.set()

    def _cancel_maintenance(self) -> None:
        """Cancel button handler: request a safe stop and reflect it in the UI."""
        if not self._storage_cancellable:
            return
        self.request_storage_cancel()
        self.cancel_button.setEnabled(False)
        self.storage_detail.setText("Cancelling safely…")

    def _create_backup(self) -> None:
        def run(cancel_event: threading.Event, progress) -> object:
            progress("Creating a verified backup", "")
            return self.database.create_maintenance_backup(operation="manual")

        self._start_storage_task(
            run,
            operation="The backup",
            busy_text="Creating a verified backup…",
            on_success=self._on_backup_done,
            retry=self._create_backup,
        )

    def _on_backup_done(self, metadata: object) -> None:
        self._set_storage_busy(False)
        if self._shutting_down:
            return
        self._refresh_storage_status()
        if metadata is None:
            QMessageBox.information(
                self,
                "Nothing to back up",
                "This database is empty, so there is nothing worth backing up yet.",
            )
            return
        path = getattr(metadata, "path", None)
        QMessageBox.information(
            self,
            "Backup created",
            "A verified backup was created and its integrity check passed.\n\n"
            + (describe_backup(Path(path)) if path else ""),
        )

    def _run_index_maintenance(self) -> None:
        def run(cancel_event: threading.Event, progress) -> object:
            # A worker-owned handle: the multi-gigabyte build and verification
            # never touch the shared GUI-thread connection.
            with self.database.write_connection() as connection:
                return self.database.run_index_maintenance(
                    connection,
                    cancel_event=cancel_event,
                    progress_callback=progress,
                )

        self._start_storage_task(
            run,
            operation="Index maintenance",
            busy_text="Preparing the Explorer index…",
            on_success=self._on_index_maintenance_done,
            cancellable=True,
        )

    def _on_index_maintenance_done(self, report: object) -> None:
        self._set_storage_busy(False)
        if self._shutting_down:
            return
        self._refresh_storage_status()
        if getattr(report, "cancelled", False):
            QMessageBox.information(
                self,
                "Index maintenance cancelled",
                "Index maintenance was stopped before it finished. Your data is "
                "safe and the work will resume the next time you run it.",
            )
            return
        if getattr(report, "complete", False):
            QMessageBox.information(
                self,
                "Explorer index ready",
                "The Explorer index was built, verified and published successfully.",
            )
            return
        # Not complete and not cancelled: an honest, non-success report.
        QMessageBox.warning(
            self,
            "Index maintenance incomplete",
            "Explorer index maintenance did not finish. The database is in a safe, "
            "resumable state - please try again.",
        )

    def _restore_backup(self) -> None:
        backups = self.database.list_maintenance_backups()
        if not backups:
            QMessageBox.information(
                self,
                "No backups available",
                "There are no verified backups to restore yet. Create a backup "
                "first, or check the backup folder shown above.",
            )
            return
        dialog = RestoreBackupDialog(backups, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        path = dialog.selected_path()
        if path is None:
            return

        # Explicit confirmation, naming the exact snapshot that will replace the
        # current database.
        confirm = QMessageBox(self)
        confirm.setWindowTitle("Restore database")
        confirm.setIcon(QMessageBox.Icon.Warning)
        confirm.setText("Replace the current database with this backup?")
        confirm.setInformativeText(
            f"{describe_backup(path)}\n\n{path}\n\n"
            "The current database is preserved until the selected backup is "
            "verified, so an interrupted restore leaves it intact. Atomic Lab "
            "will reload your data afterwards."
        )
        restore_button = confirm.addButton("Restore", QMessageBox.ButtonRole.DestructiveRole)
        confirm.addButton(QMessageBox.StandardButton.Cancel)
        confirm.setDefaultButton(QMessageBox.StandardButton.Cancel)
        confirm.exec()
        if confirm.clickedButton() is not restore_button:
            return
        self._restore_from(path)

    def _restore_from(self, path: Path) -> None:
        def run(cancel_event: threading.Event, progress) -> object:
            progress("Restoring the database from backup", path.name)
            return self.database.restore_from_backup(path)

        self._start_storage_task(
            run,
            operation="Restoration",
            busy_text=f"Restoring from {path.name}…",
            on_success=self._on_restore_done,
        )

    def _on_restore_done(self, metadata: object) -> None:
        self._set_storage_busy(False)
        if self._shutting_down:
            # Cleanup (relay release, busy flag) is done; suppress both the
            # dialog and the page-refresh signal while the application exits.
            return
        self._refresh_storage_status()
        QMessageBox.information(
            self,
            "Database restored",
            "The database was restored from the selected backup and re-verified. "
            "The application has reloaded its data.",
        )
        # Tell the window to refresh every affected page against the reopened
        # shared connection.
        self.database_restored.emit()

    def is_storage_busy(self) -> bool:
        """Whether a storage task is currently running (used by window shutdown)."""
        return self._storage_busy

    def notify_shutdown(self) -> None:
        """Enter shutdown: refuse new storage work and cancel what can be stopped.

        Phase 10K.4: called by ``MainWindow.closeEvent`` before the asynchronous
        drain begins.  Once set, ``_start_storage_task`` rejects new backup,
        restore or maintenance launches and the completion callbacks suppress
        their dialogs and follow-up signals (while still performing mandatory
        cleanup).
        """
        self._shutting_down = True
        self.request_storage_cancel()

    def shutdown_storage(self) -> None:
        """Cancel any cancellable storage task.

        Phase 10K.2: we no longer call ``waitForDone`` here because doing so on
        the GUI thread blocks the event loop.  The window's async drain timer
        (``_poll_shutdown_drain``) queries ``is_storage_busy()`` and waits for
        the pool to become idle before closing the database.
        """
        self.request_storage_cancel()

    def _add_color_row(self, form: QFormLayout, label: str, attribute: str) -> None:
        editor = QLineEdit()
        editor.setMaxLength(7)
        setattr(self, attribute, editor)
        button = QPushButton("Choose…")
        button.clicked.connect(lambda _checked=False, target=editor: self._choose_color(target))
        container = QWidget()
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(editor, 1)
        row.addWidget(button)
        form.addRow(label, container)

    def _choose_color(self, editor: QLineEdit) -> None:
        initial = QColor(editor.text())
        if not initial.isValid():
            initial = QColor("#ffffff")
        color = QColorDialog.getColor(initial, self, "Choose color")
        if color.isValid():
            editor.setText(color.name())

    def _board_preset_changed(self) -> None:
        if self._loading_appearance:
            return
        preset = self.board_preset.currentData()
        if preset not in BOARD_PRESETS:
            return
        theme = BOARD_PRESETS[preset]
        self._board_theme_template = theme
        self._loading_appearance = True
        self.light_square.setText(theme.light_square)
        self.dark_square.setText(theme.dark_square)
        self.last_move_square.setText(theme.last_move_square)
        self.selected_square.setText(theme.selected_square)
        self.coordinate.setText(theme.coordinate)
        self._loading_appearance = False

    def _color_edited(self) -> None:
        if self._loading_appearance:
            return
        custom_index = self.board_preset.findData("custom")
        if custom_index >= 0:
            self.board_preset.setCurrentIndex(custom_index)

    def _load(self) -> None:
        self.reload_profile()
        self.provider.setCurrentText(str(self.repository.get("ai.provider", "ollama")))
        self.model.setText(str(self.repository.get("ai.model", "")))
        self.endpoint.setText(str(self.repository.get("ai.endpoint", "")))
        self.temperature.setValue(float(self.repository.get("ai.temperature", 0.2)))
        self.timeout.setValue(float(self.repository.get("ai.timeout_seconds", 30.0)))
        self.depth.setValue(int(self.repository.get("engine.depth", 12)))
        self.movetime.setValue(int(self.repository.get("engine.movetime_ms", 1500)))
        self.threads.setValue(int(self.repository.get("engine.threads", 1)))
        self.hash_mb.setValue(int(self.repository.get("engine.hash_mb", 16)))
        self.multipv.setValue(int(self.repository.get("engine.multipv", 3)))
        lichess_user, chesscom_user = self.repository.main_accounts()
        self.lichess_username.setText(lichess_user)
        self.chesscom_username.setText(chesscom_user)
        self._provider_changed()
        self._load_appearance()
        self.performance_overlay.setChecked(
            self.repository.get("dev.performance_overlay", False) is True
        )

    def reload_profile(self) -> None:
        self.display_name.setText(str(self.repository.get("profile.display_name", "") or ""))

    def _save_profile(self) -> None:
        name = self.display_name.text().strip()
        if not name:
            self.profile_status.setText("Display name must not be empty.")
            self.profile_status.setStyleSheet("color: #ff6b6b;")
            self.display_name.setFocus()
            return
        # Only the profile keys are touched here, so saved statistics, game
        # history and training progress are never affected.
        self.repository.set("profile.display_name", name)
        self.repository.set("profile.setup_completed", True)
        self.profile_status.setText("Display name saved.")
        self.profile_status.setStyleSheet("color: #62d68a;")
        self.profile_saved.emit(name)

    def reload_accounts(self) -> None:
        lichess_user, chesscom_user = self.repository.main_accounts()
        self.lichess_username.setText(lichess_user)
        self.chesscom_username.setText(chesscom_user)

    def _load_appearance(self) -> None:
        appearance = load_appearance(self.repository)
        self._loading_appearance = True
        self.app_theme.setCurrentIndex(self.app_theme.findData(appearance.app_theme))
        self.board_preset.setCurrentIndex(self.board_preset.findData(appearance.board_preset))
        self.piece_set.setCurrentIndex(self.piece_set.findData(appearance.piece_set))
        self._board_theme_template = appearance.board_theme
        self.light_square.setText(appearance.board_theme.light_square)
        self.dark_square.setText(appearance.board_theme.dark_square)
        self.last_move_square.setText(appearance.board_theme.last_move_square)
        self.selected_square.setText(appearance.board_theme.selected_square)
        self.coordinate.setText(appearance.board_theme.coordinate)
        self.accent.setText(appearance.accent)
        self.show_coordinates.setChecked(appearance.show_coordinates)
        self.show_legal_moves.setChecked(appearance.show_legal_moves)
        self._loading_appearance = False

    def _appearance_from_controls(self) -> AppearanceSettings:
        preset = self.board_preset.currentData() or "lichess_brown"
        if preset in BOARD_PRESETS:
            board_theme = BOARD_PRESETS[preset]
        else:
            colors = {
                "light_square": self.light_square.text().strip(),
                "dark_square": self.dark_square.text().strip(),
                "last_move_square": self.last_move_square.text().strip(),
                "selected_square": self.selected_square.text().strip(),
                "coordinate": self.coordinate.text().strip(),
            }
            invalid = [name for name, value in colors.items() if not is_valid_color(value)]
            if invalid:
                raise ValueError(f"Invalid color for {invalid[0].replace('_', ' ')}; use #RRGGBB.")
            board_theme = BoardTheme(
                **colors,
                legal_move=self._board_theme_template.legal_move,
                best_move=self._board_theme_template.best_move,
                background=self._board_theme_template.background,
            )
        accent = self.accent.text().strip()
        if not is_valid_color(accent):
            raise ValueError("Invalid accent color; use #RRGGBB.")
        return AppearanceSettings(
            app_theme=self.app_theme.currentData() or "dark",
            board_preset=preset,
            board_theme=board_theme,
            accent=accent,
            show_coordinates=self.show_coordinates.isChecked(),
            show_legal_moves=self.show_legal_moves.isChecked(),
            piece_set=self.piece_set.currentData() or "cburnett",
        )

    def _provider_changed(self) -> None:
        is_ollama = self.provider.currentText() == "ollama"
        self.api_key.setEnabled(not is_ollama)
        self.delete_key_button.setEnabled(not is_ollama)

    def _performance_overlay_toggled(self, enabled: bool) -> None:
        """Store the developer overlay choice and apply it without a restart."""
        self.repository.set("dev.performance_overlay", bool(enabled))
        self.performance_overlay_changed.emit(bool(enabled))

    def _save(self) -> None:
        try:
            appearance = self._appearance_from_controls()
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        save_appearance(self.repository, appearance)
        self.repository.set("dev.performance_overlay", self.performance_overlay.isChecked())
        provider = self.provider.currentText()
        self.repository.set("ai.provider", provider)
        self.repository.set("ai.model", self.model.text().strip())
        self.repository.set("ai.endpoint", self.endpoint.text().strip())
        self.repository.set("ai.temperature", self.temperature.value())
        self.repository.set("ai.timeout_seconds", self.timeout.value())
        self.repository.set("engine.depth", self.depth.value())
        self.repository.set("engine.movetime_ms", self.movetime.value())
        self.repository.set("engine.threads", self.threads.value())
        self.repository.set("engine.hash_mb", self.hash_mb.value())
        self.repository.set("engine.multipv", self.multipv.value())
        lichess_user = self.lichess_username.text().strip()
        chesscom_user = self.chesscom_username.text().strip()
        self.repository.set("player.lichess_username", lichess_user)
        self.repository.set("player.chesscom_username", chesscom_user)
        MoveRepository(self.database).reclassify_player_accounts(lichess_user, chesscom_user)
        if provider != "ollama" and self.api_key.text().strip():
            self.credentials.set(provider, self.api_key.text())
            self.api_key.clear()
        self.status.setText("Settings saved.")
        self.settings_saved.emit()

    def _delete_key(self) -> None:
        provider = self.provider.currentText()
        if provider == "ollama":
            return
        self.credentials.delete(provider)
        self.api_key.clear()
        self.status.setText(f"Deleted the saved {provider} API key.")

    def _test_provider(self) -> None:
        from atomic_lab.ai.config import AISettings
        from atomic_lab.ai.providers import AIProviderError, build_client

        provider = self.provider.currentText()
        if not self.model.text().strip():
            self.status.setText("Enter a model name before testing.")
            return
        settings = AISettings(
            provider=provider,
            model=self.model.text().strip(),
            endpoint=self.endpoint.text().strip(),
            temperature=self.temperature.value(),
            timeout_seconds=self.timeout.value(),
        )

        def test() -> str:
            try:
                return build_client(settings, self.credentials).complete(
                    "Reply with exactly: OK", "Atomic Chess provider connection test."
                )
            except AIProviderError as exc:
                raise RuntimeError(str(exc)) from None

        self.status.setText("Testing provider…")
        self.test_button.setEnabled(False)

        def done(response: str) -> None:
            self.test_button.setEnabled(True)
            self.status.setText(f"Provider responded: {response[:120]}")

        def failed(message: str) -> None:
            self.test_button.setEnabled(True)
            self.status.setText(f"Provider test failed: {message}")

        self._workers.append(run_async(test, done, failed, context=self))
