"""Phase 9: the Storage page integrates the reliability layer without blocking.

These tests exercise the *real* storage calls through the Storage page's worker
path on disposable databases. They prove:

* the section exists and is idle on construction;
* a backup runs on the worker while the GUI event loop keeps ticking;
* index maintenance reports progress and can be cancelled safely;
* a restoration reverts the database, reopens the shared connection and tells
  the window to refresh;
* storage failures become friendly, non-traceback messages - including the
  retryable owner-conflict and the non-retryable disk-space cases;
* an interrupted prior run is announced without claiming success.

Only the modal dialogs are silenced; the storage work itself is real.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.domain.game import GameSession
from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.maintenance import MaintenanceTask, RestoreBackupDialog
from atomic_lab.gui.settings_page import SettingsPage
from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.backup import BackupError
from atomic_lab.storage.database import Database
from atomic_lab.storage.process_lock import ProcessLockTimeout
from atomic_lab.storage.repositories import ImportRepository


class FakeKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _session(moves: tuple[str, ...]) -> GameSession:
    session = GameSession()
    for move in moves:
        session.play(move)
    return session


def _store(database: Database, job_id: int, moves: tuple[str, ...], *, white: str) -> int:
    pgn = export_session(
        _session(moves),
        white=white,
        black="Opponent",
        result="1-0",
        extra_headers={"Date": "2025.01.01", "Site": "test"},
    )
    stored, _ = store_pgn_text(
        pgn, ImportRepository(database), job_id=job_id, source_kind="local_pgn"
    )
    assert stored
    row = database.connection.execute(
        "SELECT id FROM imported_games WHERE white = ? ORDER BY id DESC LIMIT 1",
        (white,),
    ).fetchone()
    return int(row["id"])


def _corpus(path: Path) -> Database:
    """A migrated file database with two imported games (real content to back up)."""
    db = Database(str(path))
    db.migrate()
    job_id = ImportRepository(db).create_job("local_pgn", "corpus.pgn")
    _store(db, job_id, ("e2e4", "d7d5"), white="Alpha")
    _store(db, job_id, ("e2e4", "e7e5"), white="Beta")
    return db


def _game_count(db: Database) -> int:
    return int(db.connection.execute("SELECT COUNT(*) FROM imported_games").fetchone()[0])


def _page(db: Database, qtbot) -> SettingsPage:
    page = SettingsPage(db, CredentialStore(FakeKeyring()))
    qtbot.addWidget(page)
    page.show()
    return page


@pytest.fixture
def dialogs(monkeypatch):
    """Silence and capture modal dialogs so no test blocks on user input."""
    captured = {"static": [], "exec": []}

    def _record_static(kind):
        def handler(parent, title, text, *args, **kwargs):
            captured["static"].append((kind, title, text))
            return None

        return handler

    monkeypatch.setattr(QMessageBox, "information", staticmethod(_record_static("information")))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(_record_static("warning")))

    def _exec(self):  # noqa: ANN001 - patched Qt method
        captured["exec"].append((self.windowTitle(), self.text(), self.informativeText()))
        return 0

    monkeypatch.setattr(QMessageBox, "exec", _exec)
    return captured


# --------------------------------------------------------------------------- #
# The section exists and is idle
# --------------------------------------------------------------------------- #

def test_storage_section_is_present_and_idle(qtbot, tmp_path) -> None:
    db = _corpus(tmp_path / "idle.db")
    page = _page(db, qtbot)

    assert page.is_storage_busy() is False
    assert page.backup_button.isEnabled()
    assert page.maintenance_button.isEnabled()
    assert page.restore_button.isEnabled()
    assert page.cancel_button.isEnabled() is False
    # The status line reports the database and its maintenance state.
    status = page.storage_status.text()
    assert str(tmp_path / "idle.db") in status
    assert "Maintenance status" in status

    page.shutdown_storage()
    db.close()


def test_restore_without_backups_explains_and_does_nothing(qtbot, tmp_path, dialogs) -> None:
    db = _corpus(tmp_path / "nobackup.db")
    page = _page(db, qtbot)

    page._restore_backup()

    assert page.is_storage_busy() is False
    assert any("No backups" in title for _kind, title, _text in dialogs["static"])

    page.shutdown_storage()
    db.close()


# --------------------------------------------------------------------------- #
# Backup: runs off the GUI thread, GUI stays responsive
# --------------------------------------------------------------------------- #

def test_backup_runs_off_gui_thread_and_gui_stays_responsive(
    qtbot, tmp_path, monkeypatch, dialogs
) -> None:
    db = _corpus(tmp_path / "responsive.db")
    page = _page(db, qtbot)

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    real = Database.create_maintenance_backup

    def gated(self, *, operation="manual"):
        started.set()
        release.wait(timeout=10.0)
        try:
            return real(self, operation=operation)
        finally:
            finished.set()

    monkeypatch.setattr(Database, "create_maintenance_backup", gated)

    ticks: list[int] = []
    timer = QTimer()
    timer.setInterval(1)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()

    page._create_backup()
    qtbot.waitUntil(started.is_set, timeout=5000)

    # The worker is demonstrably mid-backup yet the actions are locked and the
    # event loop keeps firing: the GUI thread is not blocked.
    assert page.is_storage_busy() is True
    assert page.backup_button.isEnabled() is False
    qtbot.waitUntil(lambda: len(ticks) >= 5, timeout=5000)
    assert finished.is_set() is False

    release.set()
    qtbot.waitUntil(lambda: page.is_storage_busy() is False, timeout=10000)
    timer.stop()

    assert finished.is_set()
    assert any("Backup created" in title for _kind, title, _text in dialogs["static"])
    assert db.list_maintenance_backups(), "no verified backup was published"

    page.shutdown_storage()
    db.close()


# --------------------------------------------------------------------------- #
# Index maintenance: progress and safe cancellation
# --------------------------------------------------------------------------- #

def test_index_maintenance_progress_is_reported(qtbot, tmp_path, dialogs) -> None:
    db = _corpus(tmp_path / "progress.db")
    page = _page(db, qtbot)

    seen: list[str] = []
    original = page._on_storage_progress

    def spy(label: str, detail: str) -> None:
        seen.append(label)
        original(label, detail)

    page._on_storage_progress = spy  # type: ignore[method-assign]

    page._run_index_maintenance()
    qtbot.waitUntil(lambda: page.is_storage_busy() is False, timeout=15000)

    assert seen, "no progress was reported to the page"
    assert any("index" in title.lower() for _kind, title, _text in dialogs["static"])

    page.shutdown_storage()
    db.close()


def test_index_maintenance_cancellation_is_cooperative(
    qtbot, tmp_path, monkeypatch, dialogs
) -> None:
    db = _corpus(tmp_path / "cancel.db")
    page = _page(db, qtbot)

    started = threading.Event()
    release = threading.Event()
    real = Database.run_index_maintenance

    def gated(self, connection, **kwargs):
        started.set()
        release.wait(timeout=10.0)
        return real(self, connection, **kwargs)

    monkeypatch.setattr(Database, "run_index_maintenance", gated)

    page._run_index_maintenance()
    qtbot.waitUntil(started.is_set, timeout=5000)

    # Cancellation is offered for the index build/verify/publish...
    assert page.cancel_button.isEnabled() is True
    page._cancel_maintenance()
    assert page.cancel_button.isEnabled() is False
    release.set()
    qtbot.waitUntil(lambda: page.is_storage_busy() is False, timeout=10000)

    # ...and the driver honours it: a cancelled run, never a false success.
    assert any("cancel" in title.lower() for _kind, title, _text in dialogs["static"])
    assert not any("Explorer index ready" in title for _kind, title, _text in dialogs["static"])

    page.shutdown_storage()
    db.close()


# --------------------------------------------------------------------------- #
# Restoration: reverts, reopens the connection, refreshes the window
# --------------------------------------------------------------------------- #

def test_restoration_reverts_database_and_reopens_connection(
    qtbot, tmp_path, dialogs
) -> None:
    db = _corpus(tmp_path / "restore.db")
    metadata = db.create_maintenance_backup(operation="manual")
    assert metadata is not None
    backup_path = Path(metadata.path)

    # Change the database after the snapshot was taken.
    job_id = ImportRepository(db).create_job("local_pgn", "more.pgn")
    _store(db, job_id, ("d2d4", "g8f6"), white="Gamma")
    assert _game_count(db) == 3

    page = _page(db, qtbot)
    restored: list[int] = []
    page.database_restored.connect(lambda: restored.append(1))

    page._restore_from(backup_path)
    qtbot.waitUntil(lambda: page.is_storage_busy() is False, timeout=15000)

    # The window was told to refresh, and the reopened shared connection now
    # reflects the restored snapshot (the post-backup game is gone).
    assert restored == [1]
    assert _game_count(db) == 2
    assert (
        db.connection.execute("SELECT COUNT(*) FROM imported_games").fetchone()[0] == 2
    )
    assert any("restored" in title.lower() for _kind, title, _text in dialogs["static"])

    page.shutdown_storage()
    db.close()


def test_window_refreshes_after_restoration(qtbot, tmp_path) -> None:
    db = _corpus(tmp_path / "window.db")
    window = MainWindow(db, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    # The signal is wired to a refresh handler: calling it must not raise even
    # though the Explorer corpus and mistake database are reloaded.
    window._on_database_restored()
    assert "restored" in window.statusBar().currentMessage().lower()

    window.close()
    db.close()


# --------------------------------------------------------------------------- #
# Failure notifications
# --------------------------------------------------------------------------- #

def test_disk_space_failure_is_friendly(qtbot, tmp_path, monkeypatch, dialogs) -> None:
    db = _corpus(tmp_path / "disk.db")
    page = _page(db, qtbot)

    def boom(self, *, operation="manual"):
        raise BackupError("insufficient disk space for the backup on C:\\")

    monkeypatch.setattr(Database, "create_maintenance_backup", boom)

    page._create_backup()
    qtbot.waitUntil(lambda: page.is_storage_busy() is False, timeout=10000)

    titles = [title for title, _text, _info in dialogs["exec"]]
    assert any("disk space" in title.lower() for title in titles)
    # No raw traceback is shown to the user.
    for _title, _text, info in dialogs["exec"]:
        assert "Traceback" not in info

    page.shutdown_storage()
    db.close()


def test_owner_conflict_is_friendly_and_retryable(
    qtbot, tmp_path, monkeypatch, dialogs
) -> None:
    db = _corpus(tmp_path / "owner.db")
    page = _page(db, qtbot)

    def boom(self, *, operation="manual"):
        raise ProcessLockTimeout("timed out waiting for exclusive database ownership")

    monkeypatch.setattr(Database, "create_maintenance_backup", boom)

    page._create_backup()
    qtbot.waitUntil(lambda: page.is_storage_busy() is False, timeout=10000)

    titles = [title for title, _text, _info in dialogs["exec"]]
    assert any("another atomic lab" in title.lower() for title in titles)
    # The database is untouched and the page is usable again.
    assert page.backup_button.isEnabled()

    page.shutdown_storage()
    db.close()


# --------------------------------------------------------------------------- #
# Recovery notification at startup
# --------------------------------------------------------------------------- #

def test_interrupted_maintenance_is_announced(qtbot, tmp_path) -> None:
    db = _corpus(tmp_path / "interrupted.db")
    db.connection.execute(
        "UPDATE migration_maintenance SET state = 'index_building' WHERE id = 1"
    )
    db.connection.commit()

    window = MainWindow(db, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    window.announce_interrupted_maintenance()

    assert "interrupted" in window.statusBar().currentMessage().lower()
    window.close()
    db.close()


def test_complete_maintenance_is_not_announced(qtbot, tmp_path) -> None:
    db = _corpus(tmp_path / "complete.db")
    db.connection.execute("UPDATE migration_maintenance SET state = 'complete' WHERE id = 1")
    db.connection.commit()

    window = MainWindow(db, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    window.announce_interrupted_maintenance()

    assert "interrupted" not in window.statusBar().currentMessage().lower()
    window.close()
    db.close()


# --------------------------------------------------------------------------- #
# The reusable maintenance pieces
# --------------------------------------------------------------------------- #

def test_maintenance_task_forwards_result_and_progress() -> None:
    results: list[object] = []
    errors: list[object] = []
    progress: list[tuple[str, str]] = []
    task = MaintenanceTask(
        lambda cancel, report: (report("Building", "10 steps"), 42)[1], threading.Event()
    )
    task.signals.result.connect(results.append)
    task.signals.error.connect(errors.append)
    task.signals.progress.connect(lambda label, detail: progress.append((label, detail)))

    task.run()

    assert results == [42]
    assert errors == []
    assert progress == [("Building", "10 steps")]


def test_maintenance_task_forwards_the_exception_object() -> None:
    def boom(cancel, progress):
        raise BackupError("verification failed")

    task = MaintenanceTask(boom, threading.Event())
    errors: list[object] = []
    task.signals.error.connect(errors.append)

    task.run()

    assert len(errors) == 1
    assert isinstance(errors[0], BackupError)


def test_restore_dialog_lists_and_selects_a_backup(qtbot, tmp_path) -> None:
    db = _corpus(tmp_path / "dialog.db")
    metadata = db.create_maintenance_backup(operation="manual")
    assert metadata is not None
    backups = db.list_maintenance_backups()
    assert backups

    dialog = RestoreBackupDialog(backups, None)
    qtbot.addWidget(dialog)

    assert dialog.list.count() == len(backups)
    assert dialog.selected_path() == backups[0]

    db.close()
