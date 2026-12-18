"""Coverage reconciliation runs off the synchronous startup path.

These tests pin the focused correction that moved the pre-v10 Explorer coverage
reconciliation out of ``Database.migrate()``: ``migrate`` only records the
durable requirement, ``MainWindow`` schedules the batched pass on a dedicated
worker once it is on screen, and the GUI thread is never blocked by it.

They prove, at the GUI level:

* ``MainWindow`` appears before coverage reconciliation finishes;
* the GUI event loop stays responsive while the worker reconciles;
* an interrupted pass resumes from its durable checkpoint;
* the normal Explorer PGN backfill cannot race the reconciliation;
* existing Explorer data stays readable during the reconciliation.
"""

from __future__ import annotations

import threading
import time

import chess.variant
from PySide6.QtCore import QTimer

from atomic_lab.domain.explorer import position_key
from atomic_lab.domain.game import GameSession
from atomic_lab.gui.app import MainWindow
from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.database import Database
from atomic_lab.storage.explorer import ExplorerRepository
from atomic_lab.storage.repositories import ImportRepository


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _session(moves: tuple[str, ...]) -> GameSession:
    session = GameSession()
    for move in moves:
        session.play(move)
    return session


def _store(database: Database, job_id: int, index: int) -> int:
    """Store one fully-indexed game (``explorer_indexed = 1``) through import."""
    pgn = export_session(
        _session(("e2e4",)),
        white=f"Player{index}",
        black="Opponent",
        result="1-0",
        extra_headers={"Date": f"2025.01.{index + 1:02d}", "Site": "test"},
    )
    stored, _ = store_pgn_text(
        pgn, ImportRepository(database), job_id=job_id, source_kind="local_pgn"
    )
    assert stored
    row = database.connection.execute(
        "SELECT id FROM imported_games WHERE white = ? ORDER BY id DESC LIMIT 1",
        (f"Player{index}",),
    ).fetchone()
    return int(row["id"])


def _store_indexed(database: Database, count: int) -> None:
    job_id = ImportRepository(database).create_job("local_pgn", "corpus.pgn")
    for index in range(count):
        _store(database, job_id, index)


def _migrated_with_pending_coverage(tmp_path, name: str, count: int):
    """A v13 database whose ``count`` already-indexed games still owe coverage.

    Built the faithful way: a pre-v10 legacy database is upgraded through
    ``migrate`` (which only records the durable ``coverage_pending`` requirement),
    so the reopened handle starts exactly where a real launch would -- with the
    coverage reconciliation still to be done.
    """
    path = tmp_path / name
    with Database(str(path)) as database:
        database.migrate()
        _store_indexed(database, count)
        database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
        database.connection.execute("DROP TABLE migration_maintenance")
        database.connection.execute("DROP TABLE migration_bootstrap")
        database.connection.execute("PRAGMA user_version = 9")
        database.connection.commit()
    # Reaching v13 needs the (not-yet-enabled) protected upgrade path.
    with Database(str(path), _allow_unprotected_upgrade=True) as database:
        database.migrate()
        assert _state(database) == "coverage_pending"
        assert database.coverage_reconciliation_needed() is True
    return path


def _state(database: Database) -> str:
    return str(
        database.connection.execute(
            "SELECT state FROM migration_maintenance WHERE id = 1"
        ).fetchone()["state"]
    )


def _flags(database: Database) -> list[int]:
    return [
        int(row[0])
        for row in database.connection.execute(
            "SELECT explorer_indexed FROM imported_games ORDER BY id"
        ).fetchall()
    ]


def _position_count(database: Database) -> int:
    return int(
        database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0]
    )


def _gate_drive(
    monkeypatch,
    started: threading.Event,
    release: threading.Event,
    finished: threading.Event,
) -> None:
    """Hold the maintenance worker before it does any work, under test control."""
    real = Database.drive_coverage_reconciliation

    def gated(self, connection, *, cancel_event=None, limit=50):
        started.set()
        release.wait(timeout=10.0)
        try:
            return real(self, connection, cancel_event=cancel_event, limit=limit)
        finally:
            finished.set()

    monkeypatch.setattr(Database, "drive_coverage_reconciliation", gated)


# --------------------------------------------------------------------------- #
# MainWindow appears before reconciliation finishes
# --------------------------------------------------------------------------- #

def test_mainwindow_appears_before_coverage_reconciliation_finishes(
    qtbot, tmp_path, monkeypatch
) -> None:
    path = _migrated_with_pending_coverage(tmp_path, "appears.db", 6)
    database = Database(str(path))

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    _gate_drive(monkeypatch, started, release, finished)

    window = MainWindow(database, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    window.start_background_maintenance()

    # Reconciliation is demonstrably running (blocked on the gate) yet the window
    # is already on screen: startup did not wait for the coverage pass.
    qtbot.waitUntil(started.is_set, timeout=5000)
    assert window.isVisible()
    assert finished.is_set() is False
    assert _state(database) == "coverage_pending"
    assert _flags(database) == [0] * 6

    release.set()
    qtbot.waitUntil(finished.is_set, timeout=10000)
    qtbot.waitUntil(lambda: window._reconciliation_pool is None, timeout=10000)
    assert _state(database) == "index_pending"
    assert _flags(database) == [1] * 6
    window.close()
    database.close()


# --------------------------------------------------------------------------- #
# The GUI event loop stays responsive
# --------------------------------------------------------------------------- #

def test_gui_event_loop_stays_responsive_during_reconciliation(
    qtbot, tmp_path, monkeypatch
) -> None:
    path = _migrated_with_pending_coverage(tmp_path, "responsive.db", 16)
    database = Database(str(path))

    real_batch = Database.reconcile_coverage_batch
    real_drive = Database.drive_coverage_reconciliation
    reconcile_finished = threading.Event()

    def slow_batch(self, *, limit=50, connection=None):
        # One game per batch, each batch deliberately slow, so the pass takes
        # clearly measurable time while the event loop runs.
        time.sleep(0.05)
        return real_batch(self, limit=1, connection=connection)

    def drive_small(self, connection, *, cancel_event=None, limit=50):
        try:
            return real_drive(self, connection, cancel_event=cancel_event, limit=1)
        finally:
            reconcile_finished.set()

    monkeypatch.setattr(Database, "reconcile_coverage_batch", slow_batch)
    monkeypatch.setattr(Database, "drive_coverage_reconciliation", drive_small)

    window = MainWindow(database, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    ticks: list[int] = []
    timer = QTimer()
    timer.setInterval(1)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()

    window.start_background_maintenance()

    # The event loop keeps firing the timer while the worker reconciles: the GUI
    # thread is responsive, not blocked behind the coverage pass.
    qtbot.waitUntil(lambda: len(ticks) >= 5, timeout=5000)
    assert len(ticks) >= 5
    assert reconcile_finished.is_set() is False

    qtbot.waitUntil(reconcile_finished.is_set, timeout=10000)
    timer.stop()
    qtbot.waitUntil(lambda: window._reconciliation_pool is None, timeout=10000)
    assert _state(database) == "index_pending"
    assert _flags(database) == [1] * 16
    window.close()
    database.close()


# --------------------------------------------------------------------------- #
# Coverage resumes after interruption
# --------------------------------------------------------------------------- #

def test_coverage_resumes_after_interruption(qtbot, tmp_path, monkeypatch) -> None:
    path = _migrated_with_pending_coverage(tmp_path, "resume.db", 8)
    database = Database(str(path))

    real_batch = Database.reconcile_coverage_batch
    real_drive = Database.drive_coverage_reconciliation
    first_batch = threading.Event()
    pause = threading.Event()

    def one_batch(self, *, limit=50, connection=None):
        progress = real_batch(self, limit=1, connection=connection)
        first_batch.set()
        pause.wait(timeout=10.0)  # hold the worker after exactly one committed batch
        return progress

    def drive_small(self, connection, *, cancel_event=None, limit=50):
        return real_drive(self, connection, cancel_event=cancel_event, limit=1)

    monkeypatch.setattr(Database, "reconcile_coverage_batch", one_batch)
    monkeypatch.setattr(Database, "drive_coverage_reconciliation", drive_small)

    window = MainWindow(database, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    window.start_background_maintenance()
    qtbot.waitUntil(first_batch.is_set, timeout=5000)

    # Interrupt deterministically: ask the driver to stop, then let it observe the
    # cancellation and finish touching the database.
    window._reconciliation_cancel.set()
    pause.set()
    window._reconciliation_pool.waitForDone()
    window.close()
    database.close()

    # A partial, durable checkpoint survived the interruption.
    resumed = Database(str(path))
    assert resumed.coverage_reconciliation_needed() is True
    assert resumed.coverage_reconciliation_owns_cursor() is True
    flags = _flags(resumed)
    assert flags.count(1) == 1  # exactly the first committed batch
    assert flags.count(0) == 7
    assert _state(resumed) == "coverage_running"

    # Restart: the next launch resumes from the checkpoint and finishes the pass.
    window2 = MainWindow(resumed, engine_path=None)
    qtbot.addWidget(window2)
    window2.show()
    qtbot.waitExposed(window2)
    window2.start_background_maintenance()
    qtbot.waitUntil(lambda: window2._reconciliation_pool is None, timeout=10000)
    assert _state(resumed) == "index_pending"
    assert _flags(resumed) == [1] * 8
    window2.close()
    resumed.close()


# --------------------------------------------------------------------------- #
# Backfill cannot race reconciliation
# --------------------------------------------------------------------------- #

def test_backfill_cannot_race_reconciliation(qtbot, tmp_path, monkeypatch) -> None:
    path = _migrated_with_pending_coverage(tmp_path, "no-race.db", 6)
    database = Database(str(path))

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    _gate_drive(monkeypatch, started, release, finished)

    window = MainWindow(database, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    window.start_background_maintenance()
    qtbot.waitUntil(started.is_set, timeout=5000)

    # While reconciliation owns the cursor the normal Explorer PGN backfill must
    # stand down rather than race it: it reports completion without indexing.
    assert database.coverage_reconciliation_owns_cursor() is True
    gated = ExplorerRepository(database).backfill_batch(limit=50)
    assert gated.complete is True
    assert gated.processed_games == 0
    assert _flags(database) == [0] * 6  # nothing was touched by the backfill

    release.set()
    qtbot.waitUntil(lambda: window._reconciliation_pool is None, timeout=10000)
    # Once the pass completes, the backfill is free to run again.
    assert database.coverage_reconciliation_owns_cursor() is False
    assert _state(database) == "index_pending"
    assert _flags(database) == [1] * 6
    window.close()
    database.close()


# --------------------------------------------------------------------------- #
# Existing Explorer data remains accessible
# --------------------------------------------------------------------------- #

def test_existing_explorer_data_remains_accessible_during_reconciliation(
    qtbot, tmp_path, monkeypatch
) -> None:
    path = _migrated_with_pending_coverage(tmp_path, "readable.db", 6)
    database = Database(str(path))
    expected_positions = _position_count(database)
    assert expected_positions > 0

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    _gate_drive(monkeypatch, started, release, finished)

    window = MainWindow(database, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    window.start_background_maintenance()
    qtbot.waitUntil(started.is_set, timeout=5000)

    # The already-indexed corpus stays fully readable while the pass runs: a
    # worker-owned read connection sees every position and can still summarize.
    with database.read_connection() as connection:
        assert (
            int(
                connection.execute(
                    "SELECT COUNT(*) FROM explorer_positions"
                ).fetchone()[0]
            )
            == expected_positions
        )
        summary = ExplorerRepository(database).position_summary(
            position_key(chess.variant.AtomicBoard()), connection=connection
        )
    assert summary.matched_games >= 1

    release.set()
    qtbot.waitUntil(lambda: window._reconciliation_pool is None, timeout=10000)
    assert _state(database) == "index_pending"
    window.close()
    database.close()
