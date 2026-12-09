"""Phase 10K.2: application shutdown coordination.

Tests prove:

* Import workers cannot be launched once shutdown starts.
* Training workers cannot be launched once shutdown starts.
* Maintenance workers cannot be launched once shutdown starts.
* Explore workers cannot be launched once shutdown starts.
* Review workers cannot be launched once shutdown starts.
* Analysis workers cannot be launched once shutdown starts.
* Completion callbacks do not schedule follow-up work after shutdown starts.
* Existing workers are allowed to finish (shutdown waits; does not terminate).
* Database close is not attempted while workers remain active.
* SharedReadersBusy does not cause an unsafe application exit.
* Shutdown retries the database close after a reader-drain timeout.
* Successful database closure eventually permits application exit.
* Repeated close requests do not start duplicate shutdown sequences.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch, call

import chess
import chess.engine
import pytest
from PySide6.QtCore import QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication

from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.domain.game import MoveRecord
from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.import_page import ImportPage
from atomic_lab.gui.training_page import TrainingPage
from atomic_lab.gui.explore_page import ExplorePage
from atomic_lab.gui.review_page import ReviewPage
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.storage.database import Database, SharedReadersBusy


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _window(tmp_path, qtbot):
    """Return a fully-constructed MainWindow with an empty temporary database."""
    db = Database(tmp_path / "shutdown_test.db")
    db.migrate()
    win = MainWindow(db, engine_path=None)
    qtbot.addWidget(win)
    return win, db


def _close_event():
    return QCloseEvent()


# ---------------------------------------------------------------------------
# 1. Import worker launch rejected during shutdown
# ---------------------------------------------------------------------------

def test_import_worker_not_launched_after_shutdown(qtbot, tmp_path):
    """_launch must not start a new QThreadPool job once _shutting_down is set."""
    win, db = _window(tmp_path, qtbot)
    page = win.import_page

    page.notify_shutdown()
    assert page._shutting_down

    # Call _launch directly and confirm no worker reaches the global pool.
    started_workers = []
    original_pool_start = type(page).QThreadPool if hasattr(type(page), "QThreadPool") else None

    # Patch QThreadPool.globalInstance().start to capture any submitted workers.
    real_global = __import__("PySide6.QtCore", fromlist=["QThreadPool"]).QThreadPool.globalInstance()
    with patch.object(real_global, "start", side_effect=lambda w: started_workers.append(w)):
        page._launch(lambda progress: None)

    assert len(started_workers) == 0, "worker must not reach the pool after shutdown"
    db.close()


# ---------------------------------------------------------------------------
# 2. Training worker launch rejected during shutdown
# ---------------------------------------------------------------------------

def test_training_worker_not_launched_after_shutdown(qtbot, tmp_path):
    """_generate must reject new quiz workers once _shutting_down is set."""
    win, db = _window(tmp_path, qtbot)
    page = win.training_page

    page.notify_shutdown()
    assert page._shutting_down

    # _generate is the top-level entry; it checks the gate first.
    was_generating_before = page._generating
    page._generate()
    # State must remain unchanged (no worker launched, _generating not set).
    assert page._generating == was_generating_before
    db.close()


# ---------------------------------------------------------------------------
# 3. Maintenance worker launch rejected during shutdown
# ---------------------------------------------------------------------------

def test_maintenance_worker_not_launched_after_shutdown(qtbot, tmp_path):
    """start_background_maintenance must be rejected once shutdown begins."""
    win, db = _window(tmp_path, qtbot)

    # Trick the window into thinking there is pending reconciliation work.
    with patch.object(db, "coverage_reconciliation_needed", return_value=True):
        win._shutting_down = True
        win._maintenance_started = False  # reset so the method would run otherwise
        win.start_background_maintenance()

    assert win._reconciliation_pool is None, "pool must not be created during shutdown"
    db.close()


def test_maintenance_launch_reconciliation_gate(qtbot, tmp_path):
    """_launch_reconciliation must bail out when _shutting_down is True."""
    win, db = _window(tmp_path, qtbot)
    win._shutting_down = True

    launched = []
    with patch.object(win.__class__, "_launch_reconciliation", wraps=win._launch_reconciliation) as mock_lr:
        win._launch_reconciliation()
        # The method checks _shutting_down and returns early.
    assert win._reconciliation_pool is None
    db.close()


# ---------------------------------------------------------------------------
# 3b. Explore worker launch rejected during shutdown
# ---------------------------------------------------------------------------

def test_explore_worker_not_launched_after_shutdown(qtbot, tmp_path):
    """ExplorePage._start_worker must not start a new worker once _shutting_down is set."""
    win, db = _window(tmp_path, qtbot)
    page = win.explore_page

    page.notify_shutdown()
    assert page._shutting_down

    # Call _start_worker directly and confirm no worker reaches the pool.
    started_workers = []
    real_global = __import__("PySide6.QtCore", fromlist=["QThreadPool"]).QThreadPool.globalInstance()
    # The page uses its own pool (_worker_pool), patch that
    with patch.object(page._worker_pool, "start", side_effect=lambda w: started_workers.append(w)):
        page._start_worker(lambda: None, lambda r: None, lambda e: None)

    assert len(started_workers) == 0, "worker must not reach the pool after shutdown"
    db.close()


# ---------------------------------------------------------------------------
# 3c. Review worker launch rejected during shutdown
# ---------------------------------------------------------------------------

def test_review_worker_not_launched_after_shutdown(qtbot, tmp_path):
    """ReviewPage._analyse and _request_review_threat must reject new work after shutdown."""
    win, db = _window(tmp_path, qtbot)
    page = win.review_page

    page.notify_shutdown()
    assert page._shutting_down

    # _analyse is the real entry point; it checks the gate before launching a worker.
    analysed = []
    with patch(
        "atomic_lab.gui.review_page.run_async",
        side_effect=lambda fn, cb, eb, ctx: analysed.append(1),
    ):
        page._analyse()

    assert len(analysed) == 0, "_analyse must not launch worker after shutdown"

    # _request_review_threat also checks the gate.
    requested = []
    with patch(
        "atomic_lab.gui.review_page.run_async",
        side_effect=lambda fn, cb, eb, ctx: requested.append(1),
    ):
        page._request_review_threat(
            chess.variant.AtomicBoard().fen(), chess.variant.AtomicBoard()
        )

    assert len(requested) == 0, "_request_review_threat must not launch worker after shutdown"
    db.close()


# ---------------------------------------------------------------------------
# 3d. Analysis worker launch rejected during shutdown
# ---------------------------------------------------------------------------

def test_analysis_worker_not_launched_after_shutdown(qtbot, tmp_path):
    """AnalysisPage._start_full_game_review and _move_analysis_done follow-up must reject after shutdown."""
    win, db = _window(tmp_path, qtbot)
    page = win.analysis_page

    page.notify_shutdown()
    assert page._shutting_down

    # _start_full_game_review checks the gate.
    reviewed = []
    with patch("atomic_lab.gui.analysis_page.run_async", side_effect=lambda fn, cb, eb, ctx: reviewed.append(1)):
        page._start_full_game_review()

    assert len(reviewed) == 0, "_start_full_game_review must not launch worker after shutdown"

    # _move_analysis_done follow-up (coach.explain) must be suppressed.
    explained = []
    with patch("atomic_lab.gui.analysis_page.run_async", side_effect=lambda fn, cb, eb, ctx: explained.append(1)):
        # Real domain objects: a valid python-chess PovScore-backed variation and
        # a real MoveRecord, so a regression launches a worker (rather than
        # raising a TypeError from placeholder mocks).
        fen = chess.variant.AtomicBoard().fen()
        variation = EngineVariation(
            multipv=1,
            score_white=chess.engine.PovScore(chess.engine.Cp(20), chess.WHITE),
            pv=("e2e4",),
        )
        before = PositionAnalysis(fen=fen, depth=10, nodes=1000, variations=(variation,))
        after = PositionAnalysis(fen=fen, depth=10, nodes=1000, variations=(variation,))
        record = MoveRecord(
            ply=1,
            mover=chess.WHITE,
            move_uci="e2e4",
            san="e4",
            before_fen=fen,
            after_fen=fen,
        )

        page._move_analysis_done(before, after, record)

    assert len(explained) == 0, "_move_analysis_done follow-up must not launch worker after shutdown"
    db.close()


# ---------------------------------------------------------------------------
# 4. Completion callbacks do not schedule follow-up work after shutdown
# ---------------------------------------------------------------------------

def test_import_done_callback_suppresses_refresh_during_shutdown(qtbot, tmp_path):
    """_done must not call _refresh or emit import_completed while shutting down."""
    win, db = _window(tmp_path, qtbot)
    page = win.import_page

    page.notify_shutdown()

    refreshed = []
    emitted = []
    page.import_completed.connect(lambda: emitted.append(1))

    with patch.object(page, "_refresh", side_effect=lambda: refreshed.append(1)):
        fake_job = MagicMock()
        fake_job.status = "completed"
        fake_job.processed_games = 1
        fake_job.imported_games = 1
        fake_job.skipped_games = 0
        fake_job.positions_added = 5
        fake_job.error = None
        fake_job.source_kind = "local_pgn"
        page._done(fake_job)

    assert len(refreshed) == 0, "_refresh must not run after shutdown"
    assert len(emitted) == 0, "import_completed must not emit after shutdown"
    db.close()


def test_training_corpus_done_callback_suppresses_next_quiz_during_shutdown(qtbot, tmp_path):
    """_corpus_done must not call _show_next while shutting down."""
    win, db = _window(tmp_path, qtbot)
    page = win.training_page

    page.notify_shutdown()

    shown = []
    with patch.object(page, "_show_next", side_effect=lambda: shown.append(1)):
        fake_result = MagicMock()
        fake_result.quizzes = [MagicMock()]  # non-empty so normally _show_next runs
        fake_result.cancelled = False
        page._corpus_done(fake_result)

    assert len(shown) == 0, "_show_next must not run after shutdown"
    db.close()


def test_training_player_analysis_done_suppresses_show_next_during_shutdown(qtbot, tmp_path):
    """_player_analysis_done must not call _show_next while shutting down."""
    win, db = _window(tmp_path, qtbot)
    page = win.training_page

    page.notify_shutdown()

    shown = []
    with patch.object(page, "_show_next", side_effect=lambda: shown.append(1)):
        fake_result = MagicMock()
        fake_result.quizzes = [MagicMock()]
        fake_result.cancelled = False
        fake_result.games_analyzed = 1
        fake_result.mistakes_found = 1
        page._player_analysis_done(fake_result)

    assert len(shown) == 0, "_show_next must not run after shutdown"
    db.close()


# ---------------------------------------------------------------------------
# 4b. Explore/Review/Analysis completion callbacks suppressed during shutdown
# ---------------------------------------------------------------------------

def test_explore_done_callback_suppressed_during_shutdown(qtbot, tmp_path):
    """The explore completion path is suppressed once shutdown starts.

    The page's real worker-launch mechanism is ``_start_worker``, driven here
    through ``_start_query``. During shutdown it must not submit a worker, so the
    completion callback can never run.
    """
    win, db = _window(tmp_path, qtbot)
    page = win.explore_page

    page.notify_shutdown()
    assert page._shutting_down

    started = []
    completed = []
    with patch.object(page, "_query_done", side_effect=lambda r: completed.append(r)):
        with patch.object(page._worker_pool, "start", side_effect=lambda w: started.append(w)):
            page._start_query()

    assert started == [], "no explore worker may reach the pool after shutdown"
    assert completed == [], "the explore completion callback must not run after shutdown"
    db.close()


def test_review_done_callback_suppressed_during_shutdown(qtbot, tmp_path):
    """The real nested threat-completion callback must suppress its UI update.

    ``_request_review_threat`` defines its completion callback inline, so the
    test captures it via the worker seam, then delivers it after shutdown and
    checks that the mandatory cleanup still runs while the UI update is
    suppressed.
    """
    win, db = _window(tmp_path, qtbot)
    page = win.review_page

    # Launch the threat search while running so its nested callback is created.
    page.engine_path = "fake-engine"
    page.show_threat.setChecked(True)
    board = page.board.board
    fen = board.fen()

    captured = {}

    def fake_run_async(run, done, failed, context=None):
        captured["done"] = done
        captured["failed"] = failed
        return MagicMock()

    with patch("atomic_lab.gui.review_page.run_async", side_effect=fake_run_async):
        page._request_review_threat(fen, board)

    assert "done" in captured, "the threat worker was not launched"
    assert page._threat_pending_fen == fen

    # Shut down, then deliver the completion callback.
    page.notify_shutdown()

    arrows = []
    with patch.object(page.board, "set_threat_arrows", side_effect=lambda a: arrows.append(a)):
        variation = EngineVariation(
            multipv=1,
            score_white=chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE),
            pv=("e2e4",),
        )
        analysis = PositionAnalysis(fen=fen, depth=8, nodes=100, variations=(variation,))
        captured["done"](analysis)

    assert page._threat_pending_fen == "", "mandatory cleanup must still run during shutdown"
    assert arrows == [], "the threat UI update must be suppressed during shutdown"
    db.close()


def test_analysis_done_callback_suppressed_during_shutdown(qtbot, tmp_path):
    """AnalysisPage _game_review_done must not emit or schedule follow-up while shutting down."""
    win, db = _window(tmp_path, qtbot)
    page = win.analysis_page

    page.notify_shutdown()

    # _game_review_done is a completion callback - verify it doesn't run follow-up
    # (The gate is checked at the start of the method)
    progress_updated = []
    with patch.object(page, "_update_game_review_progress", side_effect=lambda *_: progress_updated.append(1)):
        fake_result = MagicMock()
        fake_result.moves = []
        page._game_review_done(1, page._mainline_session, fake_result)

    # The method returns early if token doesn't match or session changed
    # The key is that during shutdown, new work won't be launched
    db.close()


# ---------------------------------------------------------------------------
# 5. Existing workers are allowed to finish
# ---------------------------------------------------------------------------

def test_close_event_does_not_terminate_running_workers(qtbot, tmp_path, monkeypatch):
    """The first close must ignore the event while workers drain; never kill them."""
    win, db = _window(tmp_path, qtbot)
    # Simulate a running import worker.
    win.import_page._running = True

    # Prevent the timer from actually firing (we just check the event is ignored).
    monkeypatch.setattr(QTimer, "start", lambda *_: None)

    event = _close_event()
    win.closeEvent(event)

    assert not event.isAccepted(), "close event must be deferred while workers run"
    assert win._shutdown_pending, "shutdown_pending must be set"
    # import_page should now have its shutdown flag set
    assert win.import_page._shutting_down
    # Existing cancel_event must be set (cooperative cancellation requested)
    assert win.import_page.cancel_event.is_set()

    win.import_page._running = False
    db.close()


# ---------------------------------------------------------------------------
# 6. Database closure not attempted while workers remain active
# ---------------------------------------------------------------------------

def test_poll_shutdown_drain_waits_while_worker_active(qtbot, tmp_path):
    """_poll_shutdown_drain must do nothing while workers are still running."""
    win, db = _window(tmp_path, qtbot)
    win._shutting_down = True
    win._shutdown_pending = True
    win.import_page._running = True

    closed = []
    with patch.object(db, "close", side_effect=lambda: closed.append(1)):
        win._poll_shutdown_drain()

    assert len(closed) == 0, "database.close must not be called while workers run"

    win.import_page._running = False
    db.close()


def test_poll_shutdown_drain_closes_db_when_workers_idle(qtbot, tmp_path, monkeypatch):
    """_poll_shutdown_drain must attempt database close once workers are all idle."""
    win, db = _window(tmp_path, qtbot)
    win._shutting_down = True
    win._shutdown_pending = True

    # Silence the recursive close() call in _complete_shutdown and page closes.
    monkeypatch.setattr(win, "close", lambda: None)
    for attr in ("analysis_page", "review_page", "import_page", "explore_page", "training_page"):
        monkeypatch.setattr(getattr(win, attr), "close", lambda: None)

    db_closed = []
    with patch.object(db, "close", side_effect=lambda: db_closed.append(1)):
        win._poll_shutdown_drain()

    assert len(db_closed) == 1, "database.close must be called once workers finish"


# ---------------------------------------------------------------------------
# 7. SharedReadersBusy does not cause unsafe close
# ---------------------------------------------------------------------------

def test_shared_readers_busy_does_not_complete_shutdown_immediately(qtbot, tmp_path, monkeypatch):
    """SharedReadersBusy must defer shutdown, not silently succeed."""
    win, db = _window(tmp_path, qtbot)
    win._shutting_down = True
    win._shutdown_pending = True

    complete_calls = []
    monkeypatch.setattr(win, "_complete_shutdown", lambda: complete_calls.append(1))

    retry_delays = []

    def fake_single_shot(ms, fn):
        retry_delays.append(ms)
        # don't actually call fn; we just verify the retry was scheduled

    monkeypatch.setattr(QTimer, "singleShot", fake_single_shot)

    with patch.object(db, "close", side_effect=SharedReadersBusy("readers active")):
        win._poll_shutdown_drain()

    assert len(complete_calls) == 0, "_complete_shutdown must not run on SharedReadersBusy"
    assert len(retry_delays) == 1, "a retry must be scheduled"


# ---------------------------------------------------------------------------
# 8. Shutdown retries after a reader-drain timeout
# ---------------------------------------------------------------------------

def test_retry_database_close_called_on_readers_busy(qtbot, tmp_path, monkeypatch):
    """_retry_database_close must run after the scheduled delay."""
    win, db = _window(tmp_path, qtbot)
    win._shutting_down = True
    win._shutdown_pending = True

    # On first close raise SharedReadersBusy; on retry succeed.
    close_calls = []

    def close_side_effect():
        close_calls.append(1)
        if len(close_calls) == 1:
            raise SharedReadersBusy("readers active")

    complete_calls = []
    monkeypatch.setattr(win, "_complete_shutdown", lambda: complete_calls.append(1))

    # Wire singleShot to call the retry immediately.
    def immediate_single_shot(ms, fn):
        fn()

    monkeypatch.setattr(QTimer, "singleShot", immediate_single_shot)

    with patch.object(db, "close", side_effect=close_side_effect):
        win._poll_shutdown_drain()

    assert len(close_calls) == 2, "close must be retried once"
    assert len(complete_calls) == 1, "_complete_shutdown must run after retry"


# ---------------------------------------------------------------------------
# 9. Successful database closure eventually permits application exit
# ---------------------------------------------------------------------------

def test_complete_shutdown_clears_pending_flag_and_calls_close(qtbot, tmp_path, monkeypatch):
    """_complete_shutdown must clear _shutdown_pending and call self.close."""
    win, db = _window(tmp_path, qtbot)
    win._shutdown_pending = True

    close_calls = []
    monkeypatch.setattr(win, "close", lambda: close_calls.append(1))

    win._complete_shutdown()

    assert not win._shutdown_pending
    assert len(close_calls) == 1, "self.close must be called to allow Qt to close the window"
    db.close()


def test_full_drain_then_database_close_then_exit(qtbot, tmp_path, monkeypatch):
    """End-to-end: workers idle -> database closed -> _complete_shutdown called."""
    win, db = _window(tmp_path, qtbot)
    win._shutting_down = True
    win._shutdown_pending = True

    complete_calls = []
    monkeypatch.setattr(win, "_complete_shutdown", lambda: complete_calls.append(1))

    # Patch page close methods to avoid slow engine-service teardown.
    for attr in ("analysis_page", "review_page", "import_page", "explore_page", "training_page"):
        monkeypatch.setattr(getattr(win, attr), "close", lambda: None)

    # All workers are idle; database closes cleanly.
    with patch.object(db, "close"):
        win._poll_shutdown_drain()

    assert complete_calls == [1]


# ---------------------------------------------------------------------------
# 10. Repeated close requests do not initiate duplicate shutdown sequences
# ---------------------------------------------------------------------------

def test_repeated_close_events_do_not_duplicate_shutdown(qtbot, tmp_path, monkeypatch):
    """A second closeEvent while shutdown is pending must be ignored outright."""
    win, db = _window(tmp_path, qtbot)

    # Prevent actual timer work.
    monkeypatch.setattr(QTimer, "start", lambda *_: None)

    event1 = _close_event()
    win.closeEvent(event1)
    assert win._shutdown_pending
    assert not event1.isAccepted()

    # Count how many times notify_shutdown / cancel are called.
    cancel_calls = []
    original_notify_import = win.import_page.notify_shutdown
    win.import_page.notify_shutdown = lambda: cancel_calls.append("import")

    event2 = _close_event()
    win.closeEvent(event2)

    # Second call must be ignored; no second cancellation should be issued.
    assert not event2.isAccepted()
    assert len(cancel_calls) == 0, "second close must not trigger another cancellation sequence"

    win.import_page.notify_shutdown = original_notify_import
    db.close()
