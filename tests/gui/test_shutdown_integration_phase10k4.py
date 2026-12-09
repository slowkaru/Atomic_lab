"""Phase 10K.4: final application shutdown integration.

Tests prove:

* A finalized shutdown accepts the re-entrant close event and never restarts
  the drain sequence.
* ``_complete_shutdown`` marks the shutdown finalized *before* ``self.close()``.
* Multiple consecutive ``SharedReadersBusy`` failures keep shutdown pending and
  the close eventually succeeds on a later retry.
* The shutdown passes the shorter, configurable close timeout only when the
  database supports it.
* An unexpected close failure logs its traceback, keeps shutdown pending,
  reports a non-modal message and offers a controlled retry that can recover.
* Import, analysis, threat, review, explore and storage worker launches are all
  rejected once shutdown begins.
* Completion callbacks still perform mandatory cleanup (busy state, worker
  references) while their dialogs, UI updates and follow-up signals are
  suppressed.
* A previously failed independent connection close is retried during shutdown
  and its reader lease is released only once it really closes.
* The application window only closes after the database has closed.
"""

from __future__ import annotations

import logging
import sqlite3
from unittest.mock import MagicMock, patch

import chess
import chess.engine
import pytest
from PySide6.QtCore import QThreadPool, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QMessageBox

from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.gui.app import (
    SHUTDOWN_DB_CLOSE_RETRY_MS,
    SHUTDOWN_DB_CLOSE_TIMEOUT,
    MainWindow,
)
from atomic_lab.storage.database import Database, SharedReadersBusy


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _window(tmp_path, qtbot):
    """Return a fully-constructed MainWindow with an empty temporary database."""
    db = Database(tmp_path / "shutdown_10k4.db")
    db.migrate()
    win = MainWindow(db, engine_path=None)
    qtbot.addWidget(win)
    return win, db


def _close_event() -> QCloseEvent:
    return QCloseEvent()


def _silence_page_closes(monkeypatch, win) -> None:
    """Replace the (slow) page teardown with no-ops; the drain is under test."""
    monkeypatch.setattr(win, "close", lambda: None)
    for attr in (
        "analysis_page",
        "review_page",
        "import_page",
        "explore_page",
        "training_page",
    ):
        monkeypatch.setattr(getattr(win, attr), "close", lambda: None)


class _DialogRecorder:
    """Minimal QMessageBox replacement that records instead of showing dialogs."""

    def __init__(self, calls: list) -> None:
        self._calls = calls

    # QMessageBox is only ever used through these entry points in the pages
    # under test.
    def information(self, *args, **kwargs):  # noqa: D102
        self._calls.append(("information", args))

    def warning(self, *args, **kwargs):  # noqa: D102
        self._calls.append(("warning", args))

    def critical(self, *args, **kwargs):  # noqa: D102
        self._calls.append(("critical", args))


# ---------------------------------------------------------------------------
# Part A - finalized shutdown state
# ---------------------------------------------------------------------------

def test_complete_shutdown_marks_finalized_before_close(qtbot, tmp_path, monkeypatch):
    """_complete_shutdown must set _shutdown_finalized *before* self.close()."""
    win, db = _window(tmp_path, qtbot)
    win._shutting_down = True
    win._shutdown_pending = True

    observed: dict[str, bool] = {}

    def fake_close() -> None:
        observed["finalized"] = win._shutdown_finalized
        observed["pending"] = win._shutdown_pending

    monkeypatch.setattr(win, "close", fake_close)

    win._complete_shutdown()

    assert observed["finalized"] is True, "_shutdown_finalized must be set before close()"
    assert observed["pending"] is False, "_shutdown_pending must be cleared before close()"
    assert win._shutdown_finalized is True
    assert win._shutdown_pending is False
    db.close()


def test_close_event_reentry_after_finalized_is_accepted_without_restart(
    qtbot, tmp_path, monkeypatch
):
    """A re-entrant closeEvent after finalization is accepted and starts nothing."""
    win, db = _window(tmp_path, qtbot)
    _silence_page_closes(monkeypatch, win)

    win._complete_shutdown()
    assert win._shutdown_finalized is True

    # Even if a stale pending flag were left behind, finalization wins.
    win._shutdown_pending = True

    notified: list[str] = []
    monkeypatch.setattr(win.import_page, "notify_shutdown", lambda: notified.append("import"))

    event = _close_event()
    win.closeEvent(event)

    assert event.isAccepted(), "a finalized shutdown must accept the close event"
    assert notified == [], "finalized re-entry must not restart the shutdown sequence"
    assert win._shutdown_pending is True, "the drain must not be restarted"
    db.close()


def test_close_event_while_pending_is_ignored_without_side_effects(
    qtbot, tmp_path, monkeypatch
):
    """A duplicate close while the drain runs is ignored outright."""
    win, db = _window(tmp_path, qtbot)
    monkeypatch.setattr(QTimer, "start", lambda *_: None)

    first = _close_event()
    win.closeEvent(first)
    assert not first.isAccepted()
    assert win._shutdown_pending is True

    notified: list[str] = []
    monkeypatch.setattr(win.import_page, "notify_shutdown", lambda: notified.append("import"))

    second = _close_event()
    win.closeEvent(second)

    assert not second.isAccepted()
    assert notified == [], "a duplicate close must not re-issue cancellations"
    assert win._shutdown_finalized is False
    db.close()


# ---------------------------------------------------------------------------
# Part B - persistent, safe database-close retry
# ---------------------------------------------------------------------------

def test_multiple_shared_readers_busy_retries_then_success(
    qtbot, tmp_path, monkeypatch
):
    """Three consecutive SharedReadersBusy failures still end in a clean close."""
    win, db = _window(tmp_path, qtbot)
    _silence_page_closes(monkeypatch, win)
    win._shutting_down = True
    win._shutdown_pending = True

    attempts: list[int] = []

    def close_side_effect() -> None:
        attempts.append(len(attempts) + 1)
        if len(attempts) <= 3:
            raise SharedReadersBusy(f"readers still active ({len(attempts)})")

    completed: list[int] = []
    monkeypatch.setattr(win, "_complete_shutdown", lambda: completed.append(1))

    delays: list[int] = []

    def immediate_single_shot(ms, fn):
        delays.append(ms)
        fn()

    monkeypatch.setattr(QTimer, "singleShot", immediate_single_shot)

    with patch.object(db, "close", side_effect=close_side_effect):
        win._poll_shutdown_drain()

    assert len(attempts) == 4, "the close must be retried until it succeeds"
    assert delays == [SHUTDOWN_DB_CLOSE_RETRY_MS] * 3
    assert completed == [1], "shutdown completes only after the successful close"
    db.close()


def test_single_retry_timer_is_never_duplicated(qtbot, tmp_path, monkeypatch):
    """A second schedule request while one is armed must be ignored."""
    win, db = _window(tmp_path, qtbot)
    win._shutting_down = True
    win._shutdown_pending = True

    delays: list[int] = []
    monkeypatch.setattr(QTimer, "singleShot", lambda ms, fn: delays.append(ms))

    with patch.object(db, "close", side_effect=SharedReadersBusy("readers active")):
        win._poll_shutdown_drain()

    assert delays == [SHUTDOWN_DB_CLOSE_RETRY_MS]
    # A concurrent close attempt would schedule again; the guard prevents it.
    win._schedule_database_close_retry()
    assert delays == [SHUTDOWN_DB_CLOSE_RETRY_MS], "no duplicate retry timer may be armed"
    db.close()


def test_shutdown_passes_shorter_timeout_only_when_supported(
    qtbot, tmp_path, monkeypatch
):
    """The shorter shutdown timeout is used only when close() accepts it."""
    win, db = _window(tmp_path, qtbot)
    _silence_page_closes(monkeypatch, win)
    win._shutting_down = True
    win._shutdown_pending = True

    recorded: list[object] = []

    def recording_close(timeout=None):
        recorded.append(timeout)

    monkeypatch.setattr(db, "close", recording_close)
    win._finalize_database_and_close()

    assert recorded == [SHUTDOWN_DB_CLOSE_TIMEOUT], "the bounded timeout must be passed"
    assert win._shutdown_finalized is True

    # A legacy / test-double close() without the keyword keeps working.
    win._shutdown_finalized = False
    win._shutdown_pending = True
    recorded.clear()
    monkeypatch.setattr(db, "close", lambda: recorded.append("no-timeout"))
    win._finalize_database_and_close()

    assert recorded == ["no-timeout"], "a zero-argument close() must still be supported"
    db.close()


def test_unexpected_close_failure_keeps_pending_and_reports(
    qtbot, tmp_path, monkeypatch, caplog
):
    """An unexpected close failure logs, stays pending and reports non-modally."""
    caplog.set_level(logging.WARNING)
    win, db = _window(tmp_path, qtbot)
    _silence_page_closes(monkeypatch, win)
    win._shutting_down = True
    win._shutdown_pending = True

    completed: list[int] = []
    monkeypatch.setattr(win, "_complete_shutdown", lambda: completed.append(1))

    scheduled: list = []
    monkeypatch.setattr(QTimer, "singleShot", lambda ms, fn: scheduled.append(fn))

    with patch.object(db, "close", side_effect=RuntimeError("handle exploded")):
        win._poll_shutdown_drain()

    assert completed == [], "a failed close must never finalize the shutdown"
    assert win._shutdown_pending is True, "shutdown stays pending after the failure"
    assert win._shutdown_finalized is False
    assert len(scheduled) == 1, "exactly one controlled retry is scheduled"
    assert win.statusBar().currentMessage() != "", "a non-modal status message is shown"

    failure_records = [
        record
        for record in caplog.records
        if "Unexpected failure while closing the database at shutdown" in record.message
    ]
    assert failure_records, "the unexpected failure must be logged"
    assert failure_records[0].exc_info is not None, "the complete traceback must be logged"

    # The scheduled retry is the controlled recovery path: it can still succeed.
    with patch.object(db, "close"):
        scheduled[0]()
    assert completed == [1], "the retry path must be able to complete the shutdown"
    db.close()


def test_application_closes_only_after_database_close_succeeds(
    qtbot, tmp_path, monkeypatch
):
    """The window is only allowed to close once the database has closed."""
    win, db = _window(tmp_path, qtbot)
    _silence_page_closes(monkeypatch, win)
    win._shutting_down = True
    win._shutdown_pending = True

    close_calls: list[int] = []
    monkeypatch.setattr(win, "close", lambda: close_calls.append(1))

    scheduled: list = []
    monkeypatch.setattr(QTimer, "singleShot", lambda ms, fn: scheduled.append(fn))

    with patch.object(db, "close", side_effect=SharedReadersBusy("readers active")):
        win._poll_shutdown_drain()

    assert close_calls == [], "the window must not close while the database is open"
    assert win._shutdown_finalized is False
    assert win._shutdown_pending is True

    with patch.object(db, "close"):
        scheduled[0]()

    assert close_calls == [1], "the window closes once the database has closed"
    assert win._shutdown_finalized is True
    assert win._shutdown_pending is False
    db.close()


# ---------------------------------------------------------------------------
# Part C/D - import worker gates and callback cleanup
# ---------------------------------------------------------------------------

def test_import_probe_not_launched_after_shutdown(qtbot, tmp_path):
    """_start_api must not submit a probe worker once shutdown has started."""
    win, db = _window(tmp_path, qtbot)
    page = win.import_page
    page.username_edit.setText("someone")
    page.notify_shutdown()

    started: list = []
    pool = QThreadPool.globalInstance()
    with patch.object(pool, "start", side_effect=lambda worker: started.append(worker)):
        page._start_api()

    assert started == [], "no probe worker may reach the pool after shutdown"
    assert page._running is False
    db.close()


def test_import_probe_callbacks_cleanup_without_dialog(
    qtbot, tmp_path, monkeypatch
):
    """Probe callbacks release the worker but show no dialog during shutdown."""
    win, db = _window(tmp_path, qtbot)
    page = win.import_page

    dialogs: list = []
    monkeypatch.setattr("atomic_lab.gui.import_page.QMessageBox", _DialogRecorder(dialogs))

    page._worker = MagicMock()
    page._pending_import_params = ("Lichess", "u", None, None, None)
    page._set_running(True)
    page.notify_shutdown()

    confirmations: list = []
    monkeypatch.setattr(
        page, "_confirm_import_estimate", lambda estimate: confirmations.append(estimate) or True
    )
    launched: list = []
    monkeypatch.setattr(page, "_begin_api_import", lambda *args, **kwargs: launched.append(args))

    page._on_probe_done(MagicMock())
    assert page._worker is None, "the worker reference must be released"
    assert page._running is False, "the busy state must be cleared"
    assert page._pending_import_params is None
    assert confirmations == [], "no confirmation dialog may be shown"
    assert launched == [], "no follow-up import may be launched"

    page._worker = MagicMock()
    page._pending_import_params = ("Lichess", "u", None, None, None)
    page._set_running(True)

    page._on_probe_failed("network down")
    assert page._worker is None
    assert page._running is False
    assert launched == []
    assert dialogs == [], "no failure dialog may be shown during shutdown"
    db.close()


# ---------------------------------------------------------------------------
# Part C - analysis and threat worker gates
# ---------------------------------------------------------------------------

def test_analysis_request_rejected_after_shutdown(qtbot, tmp_path):
    """_request_analysis must not submit new engine work after shutdown."""
    win, db = _window(tmp_path, qtbot)
    page = win.analysis_page
    service = MagicMock()
    page.engine_service = service
    page.notify_shutdown()

    page._request_analysis(page.session.fen(), lambda result: None)

    service.submit.assert_not_called()
    assert page._request is None
    db.close()


def test_analysis_threat_request_rejected_after_shutdown(
    qtbot, tmp_path, monkeypatch
):
    """_submit_threat_analysis must not schedule a threat search after shutdown."""
    win, db = _window(tmp_path, qtbot)
    page = win.analysis_page
    page.engine_service = MagicMock()
    page.notify_shutdown()

    requested: list = []
    monkeypatch.setattr(page, "_request_analysis", lambda *args, **kwargs: requested.append(args))

    page._submit_threat_analysis(page.session.fen())

    assert requested == [], "no threat analysis may be requested after shutdown"
    db.close()


def test_analysis_computer_move_not_scheduled_after_shutdown(
    qtbot, tmp_path, monkeypatch
):
    """_maybe_trigger_computer_move must not defer a move once shutdown begins."""
    win, db = _window(tmp_path, qtbot)
    page = win.analysis_page

    # Genuinely the computer's turn, with a usable analysis, so an ungated call
    # would schedule a deferred move. The human plays Black, so the computer
    # plays White and it is White to move from the initial position.
    page.play_vs_computer.setChecked(True)
    page.play_as.setCurrentIndex(2)
    assert page._is_computer_turn()
    fen = page.session.fen()
    page.current_analysis = PositionAnalysis(
        fen=fen,
        depth=5,
        nodes=100,
        variations=(
            EngineVariation(
                multipv=1,
                score_white=chess.engine.PovScore(chess.engine.Cp(30), chess.WHITE),
                pv=("e2e4",),
            ),
        ),
    )
    page.notify_shutdown()

    scheduled: list[int] = []
    monkeypatch.setattr(QTimer, "singleShot", lambda ms, fn: scheduled.append(ms))

    page._maybe_trigger_computer_move()

    assert scheduled == [], "no deferred computer move may be scheduled after shutdown"
    db.close()


# ---------------------------------------------------------------------------
# Part D - review callback suppression with mandatory cleanup
# ---------------------------------------------------------------------------

def test_review_done_suppresses_ui_but_releases_worker(qtbot, tmp_path, monkeypatch):
    """_review_done releases the worker while suppressing every UI side effect."""
    win, db = _window(tmp_path, qtbot)
    page = win.review_page

    populated: list = []
    refreshed: list = []
    completed: list = []
    page.review_completed.connect(lambda *_: completed.append(1))
    monkeypatch.setattr(page, "_populate_timeline", lambda *a, **k: populated.append(1))
    monkeypatch.setattr(page, "refresh_saved_games", lambda: refreshed.append(1))

    page._worker = MagicMock()
    page.notify_shutdown()

    result = MagicMock()
    result.game_id = 5
    result.moves = []

    page._review_done(result)

    assert page._worker is None, "the worker reference must be released during shutdown"
    assert page.analyse_button.isEnabled(), "the analyse button must be re-enabled"
    assert populated == [], "the timeline must not be populated during shutdown"
    assert refreshed == [], "the saved games must not be refreshed during shutdown"
    assert completed == [], "no follow-up signal may be emitted during shutdown"

    # Control: the very same call without shutdown does perform the UI work, so
    # the assertions above prove suppression rather than a broken callback.
    page._shutting_down = False
    page._worker = MagicMock()
    page._review_done(result)

    assert populated == [1]
    assert refreshed == [1]
    assert completed == [1]
    db.close()


def test_review_failed_suppresses_dialog_but_cleans_up(qtbot, tmp_path, monkeypatch):
    """_review_failed performs cleanup and raises no dialog during shutdown."""
    win, db = _window(tmp_path, qtbot)
    page = win.review_page

    dialogs: list = []
    monkeypatch.setattr("atomic_lab.gui.review_page.QMessageBox", _DialogRecorder(dialogs))

    page._worker = MagicMock()
    page.notify_shutdown()

    page._review_failed("Fairy-Stockfish crashed")

    assert page._worker is None, "the worker reference must be released"
    assert page.analyse_button.isEnabled()
    assert dialogs == [], "no error dialog may be raised during shutdown"
    db.close()


# ---------------------------------------------------------------------------
# Part D - explorer callback suppression with mandatory cleanup
# ---------------------------------------------------------------------------

def test_explore_query_failed_cleans_up_without_status_update(qtbot, tmp_path):
    """_query_failed clears the busy state but writes no status during shutdown."""
    win, db = _window(tmp_path, qtbot)
    page = win.explore_page

    page._loading = True
    page._query_token = 7
    page.notify_shutdown()
    before = page.status_label.text()

    page._query_failed((7, "boom"))

    assert page._loading is False, "the busy state must be cleared"
    assert page.status_label.text() == before, "no status message may be written"
    db.close()


def test_explore_backfill_done_does_not_reschedule_during_shutdown(
    qtbot, tmp_path, monkeypatch
):
    """_backfill_done clears its busy flag and never restarts the timer."""
    win, db = _window(tmp_path, qtbot)
    page = win.explore_page
    page._backfill_active = True
    page.notify_shutdown()

    restarted: list[int] = []
    monkeypatch.setattr(page._backfill_timer, "start", lambda ms: restarted.append(ms))

    progress = MagicMock()
    progress.processed_games = 10
    progress.complete = False

    page._backfill_done(progress)

    assert page._backfill_active is False, "the backfill busy flag must be cleared"
    assert restarted == [], "the backfill timer must not be restarted during shutdown"
    db.close()


def test_explore_source_game_signal_suppressed_during_shutdown(qtbot, tmp_path):
    """_source_game_loaded must not ask the window to open a game on shutdown."""
    win, db = _window(tmp_path, qtbot)
    page = win.explore_page

    page._query_token = 3
    page._current_query_key = "key"
    opened: list = []
    page.open_source_game_in_analysis.connect(lambda *a: opened.append(a))
    page.notify_shutdown()

    page._source_game_loaded((3, "key", "1. e4 *", 1, None))

    assert opened == [], "no navigation request may be emitted during shutdown"
    db.close()


# ---------------------------------------------------------------------------
# Part C/D - storage worker gates and callback cleanup
# ---------------------------------------------------------------------------

def test_storage_launches_rejected_during_shutdown(qtbot, tmp_path):
    """Backup, maintenance and restore must not start a worker after shutdown."""
    win, db = _window(tmp_path, qtbot)
    page = win.settings_page
    page.notify_shutdown()

    started: list = []
    with patch.object(page._storage_pool, "start", side_effect=lambda task: started.append(task)):
        page._create_backup()
        page._run_index_maintenance()
        page._restore_from(tmp_path / "missing.backup")

    assert started == [], "no storage worker may be launched during shutdown"
    assert page.is_storage_busy() is False
    db.close()


def test_storage_callbacks_cleanup_without_dialogs_during_shutdown(
    qtbot, tmp_path, monkeypatch
):
    """Every storage callback cleans up while suppressing dialogs and signals."""
    win, db = _window(tmp_path, qtbot)
    page = win.settings_page

    dialogs: list = []
    monkeypatch.setattr(
        "atomic_lab.gui.settings_page.QMessageBox", _DialogRecorder(dialogs)
    )
    refreshed: list = []
    monkeypatch.setattr(page, "_refresh_storage_status", lambda: refreshed.append(1))
    restored: list = []
    page.database_restored.connect(lambda: restored.append(1))

    page._set_storage_busy(True, cancellable=True)
    page.notify_shutdown()

    page._on_backup_done(None)
    assert page.is_storage_busy() is False
    assert page._storage_relay is None, "the relay must be released"

    page._set_storage_busy(True)
    page._on_index_maintenance_done(MagicMock())
    assert page.is_storage_busy() is False

    page._set_storage_busy(True, cancellable=True)
    page._on_restore_done(None)
    assert page.is_storage_busy() is False

    page._set_storage_busy(True)
    page._on_storage_error(RuntimeError("io failure"))
    assert page.is_storage_busy() is False

    assert dialogs == [], "no storage dialog may be shown during shutdown"
    assert refreshed == [], "no storage status refresh may run during shutdown"
    assert restored == [], "no page-refresh signal may be emitted during shutdown"
    db.close()


# ---------------------------------------------------------------------------
# Part E - unresolved independent connection cleanup
# ---------------------------------------------------------------------------

def test_shutdown_recovers_after_failed_independent_connection_close(
    qtbot, tmp_path, monkeypatch
):
    """A previously failed independent close is retried, then the DB closes."""
    win, db = _window(tmp_path, qtbot)
    _silence_page_closes(monkeypatch, win)

    baseline_readers = db._active_readers

    class FlakyConnection:
        """A handle whose physical close fails twice before succeeding."""

        def __init__(self) -> None:
            self.failures_remaining = 2
            self.closed = 0

        def close(self) -> None:
            if self.failures_remaining > 0:
                self.failures_remaining -= 1
                raise sqlite3.OperationalError("unable to close due to unfinalized statements")
            self.closed += 1

    db._register_reader()
    connection = FlakyConnection()
    with pytest.raises(sqlite3.OperationalError):
        db._close_independent_connection(connection)

    assert [record.connection for record in db._unresolved_connections] == [connection]
    assert db._active_readers == baseline_readers + 1, "the lease stays counted"

    # A retry that fails again must preserve the registration and the lease.
    assert db.cleanup_unresolved_connections() == 1
    assert [record.connection for record in db._unresolved_connections] == [connection]
    assert db._active_readers == baseline_readers + 1

    # Shutdown retries the unresolved connection, then closes the database.
    timeouts: list = []
    real_close = db.close

    def recording_close(timeout=None):
        timeouts.append(timeout)
        real_close(timeout=timeout)

    monkeypatch.setattr(db, "close", recording_close)

    win._shutting_down = True
    win._shutdown_pending = True
    win._poll_shutdown_drain()

    assert connection.closed == 1, "the previously failing handle must be closed"
    assert db._unresolved_connections == [], "the registry must be empty afterwards"
    assert db._active_readers == baseline_readers, "the reader lease must be released"
    assert timeouts == [SHUTDOWN_DB_CLOSE_TIMEOUT], "cleanup runs before the shared close"
    assert win._shutdown_finalized is True
    db.close()


# ---------------------------------------------------------------------------
# Part 10K.4R - every retry repeats unresolved connection cleanup
# ---------------------------------------------------------------------------

def test_retry_repeats_unresolved_connection_cleanup(qtbot, tmp_path, monkeypatch):
    """Cleanup runs on every attempt; an unresolved connection blocks close."""
    win, db = _window(tmp_path, qtbot)
    _silence_page_closes(monkeypatch, win)
    win._shutting_down = True
    win._shutdown_pending = True

    real_close = db.close

    cleanup_results = iter([2, 0])
    cleanup_calls: list[int] = []

    def fake_cleanup() -> int:
        value = next(cleanup_results)
        cleanup_calls.append(value)
        return value

    monkeypatch.setattr(db, "cleanup_unresolved_connections", fake_cleanup)

    close_calls: list = []
    monkeypatch.setattr(db, "close", lambda timeout=None: close_calls.append(timeout))

    scheduled: list = []
    monkeypatch.setattr(QTimer, "singleShot", lambda ms, fn: scheduled.append(fn))

    completions: list[int] = []
    real_complete = win._complete_shutdown

    def recording_complete() -> None:
        completions.append(1)
        real_complete()

    monkeypatch.setattr(win, "_complete_shutdown", recording_complete)

    # Initial attempt: cleanup reports 2 unresolved connections, so the shared
    # close must not even be attempted.
    win._poll_shutdown_drain()
    assert cleanup_calls == [2], "the initial attempt must run cleanup first"
    assert close_calls == [], "close must not run while a connection is unresolved"
    assert len(scheduled) == 1, "a retry must be scheduled"
    assert win._shutdown_pending is True
    assert win._shutdown_finalized is False
    assert completions == []

    # A duplicate schedule request while the retry is armed must be ignored.
    win._schedule_database_close_retry()
    assert len(scheduled) == 1, "no duplicate retry timer may be armed"

    # The retry re-runs cleanup (now clean) and only then closes the database.
    scheduled[0]()
    assert cleanup_calls == [2, 0], "every retry must repeat the cleanup"
    assert close_calls == [SHUTDOWN_DB_CLOSE_TIMEOUT], "close runs once cleanup is clean"
    assert completions == [1], "the shutdown must complete exactly once"
    assert win._shutdown_finalized is True
    assert win._shutdown_pending is False
    real_close()


def test_repeated_cleanup_failure_then_success(qtbot, tmp_path, monkeypatch):
    """Several unresolved-cleanup failures retry until cleanup and close succeed."""
    win, db = _window(tmp_path, qtbot)
    _silence_page_closes(monkeypatch, win)
    win._shutting_down = True
    win._shutdown_pending = True

    real_close = db.close

    cleanup_results = iter([3, 2, 1, 0])
    cleanup_calls: list[int] = []

    def fake_cleanup() -> int:
        value = next(cleanup_results)
        cleanup_calls.append(value)
        return value

    monkeypatch.setattr(db, "cleanup_unresolved_connections", fake_cleanup)

    close_calls: list = []
    monkeypatch.setattr(db, "close", lambda timeout=None: close_calls.append(timeout))

    scheduled: list = []
    monkeypatch.setattr(QTimer, "singleShot", lambda ms, fn: scheduled.append(fn))

    completions: list[int] = []
    real_complete = win._complete_shutdown

    def recording_complete() -> None:
        completions.append(1)
        real_complete()

    monkeypatch.setattr(win, "_complete_shutdown", recording_complete)

    win._poll_shutdown_drain()

    # Drive the scheduled retries until the close is finally attempted.
    guard = 0
    while close_calls == [] and scheduled:
        scheduled.pop(0)()
        guard += 1
        assert guard < 10, "retries must converge, not loop forever"

    assert cleanup_calls == [3, 2, 1, 0], "cleanup runs once per attempt"
    assert close_calls == [SHUTDOWN_DB_CLOSE_TIMEOUT], "close runs after cleanup succeeds"
    assert completions == [1], "the shutdown must complete exactly once"
    assert win._shutdown_finalized is True
    assert win._shutdown_pending is False
    real_close()


def test_unresolved_cleanup_never_duplicates_retry_scheduling(
    qtbot, tmp_path, monkeypatch
):
    """While a cleanup retry is armed, a second attempt cannot arm another timer."""
    win, db = _window(tmp_path, qtbot)
    win._shutting_down = True
    win._shutdown_pending = True

    monkeypatch.setattr(db, "cleanup_unresolved_connections", lambda: 1)

    delays: list[int] = []
    monkeypatch.setattr(QTimer, "singleShot", lambda ms, fn: delays.append(ms))

    win._attempt_database_close()
    assert delays == [SHUTDOWN_DB_CLOSE_RETRY_MS]

    # A concurrent attempt (for example a second poll tick) must not arm a second
    # timer while one is already scheduled.
    win._attempt_database_close()
    assert delays == [SHUTDOWN_DB_CLOSE_RETRY_MS], "no duplicate retry timer may be armed"
    db.close()
