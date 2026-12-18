"""Phase 3: durable, batched Explorer coverage reconciliation.

These tests drive the pre-v10 coverage pass directly through
:class:`Database` and through the normal Explorer backfill so the durable
checkpoint, the coverage flags, the backfill gating and the worker-owned
connection are all exercised on disposable databases.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager

import pytest

from atomic_lab.domain.explorer import position_key
from atomic_lab.domain.game import GameSession
from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.database import SCHEMA_VERSION, CoverageProgress, Database
from atomic_lab.storage.explorer import ExplorerRepository
from atomic_lab.storage.repositories import ImportRepository

import chess.variant


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _session(moves: tuple[str, ...]) -> GameSession:
    session = GameSession()
    for move in moves:
        session.play(move)
    return session


def _store(
    database: Database,
    job_id: int,
    moves: tuple[str, ...],
    *,
    result: str,
    white: str,
    date: str,
) -> int:
    """Store one fully-indexed game through the normal import path."""
    pgn = export_session(
        _session(moves),
        white=white,
        black="Opponent",
        result=result,
        extra_headers={"Date": date, "Site": "test"},
    )
    stored, _ = store_pgn_text(pgn, ImportRepository(database), job_id=job_id, source_kind="local_pgn")
    assert stored
    row = database.connection.execute(
        "SELECT id FROM imported_games WHERE white = ? ORDER BY id DESC LIMIT 1",
        (white,),
    ).fetchone()
    return int(row["id"])


def _store_indexed(database: Database, count: int) -> list[int]:
    """Store ``count`` games, each carrying Explorer rows (``explorer_indexed = 1``)."""
    job_id = ImportRepository(database).create_job("local_pgn", "corpus.pgn")
    ids: list[int] = []
    for index in range(count):
        ids.append(
            _store(
                database,
                job_id,
                ("e2e4",),
                result="1-0",
                white=f"Player{index}",
                date=f"2025.01.{index + 1:02d}",
            )
        )
    return ids


def _maintenance(database: Database) -> sqlite3.Row:
    return database.connection.execute(
        "SELECT * FROM migration_maintenance WHERE id = 1"
    ).fetchone()


def _set_state(database: Database, state: str) -> None:
    database.connection.execute(
        "UPDATE migration_maintenance SET state = ? WHERE id = 1", (state,)
    )
    database.connection.commit()


def _cursor(database: Database) -> int:
    row = database.connection.execute(
        "SELECT last_game_id FROM explorer_index_state WHERE id = 1"
    ).fetchone()
    return int(row["last_game_id"]) if row is not None else 0


def _set_cursor(database: Database, value: int) -> None:
    database.connection.execute(
        "UPDATE explorer_index_state SET last_game_id = ? WHERE id = 1", (value,)
    )
    database.connection.commit()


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


def _duplicate_positions(database: Database) -> int:
    return int(
        database.connection.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT game_id, ply, position_key
                FROM explorer_positions
                GROUP BY game_id, ply, position_key
                HAVING COUNT(*) > 1
            )
            """
        ).fetchone()[0]
    )


def _drive(database: Database, *, limit: int = 2) -> CoverageProgress:
    """Run the durable reconciliation to completion in bounded batches."""
    while True:
        progress = database.reconcile_coverage_batch(limit=limit)
        if progress.complete:
            return progress


def _uncovered_indexed(database: Database) -> int:
    return int(
        database.connection.execute(
            """
            SELECT COUNT(*) FROM imported_games g
            WHERE g.explorer_indexed = 0
              AND EXISTS (SELECT 1 FROM explorer_positions p WHERE p.game_id = g.id)
            """
        ).fetchone()[0]
    )


# --------------------------------------------------------------------------- #
# Fresh and legacy database behaviour
# --------------------------------------------------------------------------- #

def test_fresh_database_has_nothing_to_reconcile(tmp_path) -> None:
    database = Database(str(tmp_path / "fresh.db"))
    database.migrate()
    assert database.schema_version() == SCHEMA_VERSION == 13
    assert database.coverage_reconciliation_needed() is False
    assert database.coverage_reconciliation_owns_cursor() is False
    # A no-op batch reports completion without disturbing the healthy state.
    progress = database.reconcile_coverage_batch()
    assert progress == CoverageProgress(0, True, 0)
    assert _maintenance(database)["state"] == "schema_ready"
    database.close()


def test_legacy_pre_v10_database_establishes_coverage_state_on_migrate(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    with Database(str(path)) as database:
        database.migrate()
        ids = _store_indexed(database, 4)
        positions_before = _position_count(database)
        # Simulate a pre-v10 corpus: per-game coverage is unknown everywhere.
        database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
        database.connection.execute("DROP TABLE migration_maintenance")
        database.connection.execute("DROP TABLE migration_bootstrap")
        database.connection.execute("PRAGMA user_version = 9")
        database.connection.commit()

    with Database(str(path), _allow_unprotected_upgrade=True) as database:
        database.migrate()
        assert database.schema_version() == SCHEMA_VERSION == 13
        # ``migrate`` establishes the durable requirement and returns without
        # processing the corpus: the games are not flagged and the maintenance
        # state records that a coverage pass is owed.
        assert _maintenance(database)["state"] == "coverage_pending"
        assert database.coverage_reconciliation_needed() is True
        assert _flags(database) == [0, 0, 0, 0]
        # Only the batched pass (driven off the startup path) does the work...
        _drive(database)
        assert _flags(database) == [1, 1, 1, 1]
        # ...without rewriting or duplicating a single Explorer row.
        assert _position_count(database) == positions_before
        assert _duplicate_positions(database) == 0
        assert database.coverage_reconciliation_needed() is False
        assert _maintenance(database)["state"] == "index_pending"
        assert _cursor(database) == 0
        assert ids  # the stored ids are the games the walk covered


def test_already_reconciled_database_is_not_reprocessed(tmp_path) -> None:
    path = tmp_path / "reconciled.db"
    with Database(str(path)) as database:
        database.migrate()
        _store_indexed(database, 3)
        database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
        _set_state(database, "schema_ready")
        _drive(database)
        assert _maintenance(database)["state"] == "index_pending"

    with Database(str(path)) as database:
        # Re-opening and migrating again must not repeat the coverage pass.
        database.migrate()
        assert database.coverage_reconciliation_needed() is False
        assert _maintenance(database)["state"] == "index_pending"
        assert _flags(database) == [1, 1, 1]


# --------------------------------------------------------------------------- #
# Coverage flags
# --------------------------------------------------------------------------- #

def test_reconciliation_only_flags_games_with_explorer_rows(tmp_path) -> None:
    database = Database(str(tmp_path / "flags.db"))
    database.migrate()
    indexed_ids = _store_indexed(database, 2)
    imports = ImportRepository(database)
    job_id = imports.create_job("legacy", "old.db")
    plain_id = imports.add_game(
        job_id=job_id,
        source_kind="legacy",
        source_game_id=None,
        white="Plain",
        black="Nobody",
        result="*",
        variant="Atomic",
        played_at=None,
        pgn_hash="plain-no-index",
    )
    assert plain_id is not None
    # Simulate the pre-v10 state: nothing is flagged, only some games have rows.
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    _set_state(database, "schema_ready")

    _drive(database)

    flags = dict(
        database.connection.execute("SELECT id, explorer_indexed FROM imported_games")
    )
    assert flags[indexed_ids[0]] == 1
    assert flags[indexed_ids[1]] == 1
    # A game with no Explorer rows stays eligible for the normal backfill.
    assert flags[plain_id] == 0
    database.close()


# --------------------------------------------------------------------------- #
# Interruption, restart and idempotency
# --------------------------------------------------------------------------- #

def test_partial_batch_interruption_resumes_without_skipping_or_duplicating(tmp_path) -> None:
    path = tmp_path / "resume.db"
    with Database(str(path)) as database:
        database.migrate()
        ids = _store_indexed(database, 5)
        database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
        _set_state(database, "schema_ready")

        first = database.reconcile_coverage_batch(limit=2)
        assert first.complete is False
        assert first.processed_games == 2
        assert first.last_game_id == ids[1]
        assert _flags(database) == [1, 1, 0, 0, 0]
        assert _cursor(database) == ids[1]
        assert _maintenance(database)["state"] == "coverage_running"
        # Pretend the process stopped here: everything above is committed.

    with Database(str(path)) as database:
        # The durable checkpoint and the coverage phase survived the restart.
        assert _maintenance(database)["state"] == "coverage_running"
        assert _cursor(database) == ids[1]
        assert database.coverage_reconciliation_owns_cursor() is True

        second = database.reconcile_coverage_batch(limit=2)
        assert second.processed_games == 2
        assert second.last_game_id == ids[3]
        assert _flags(database) == [1, 1, 1, 1, 0]

        third = database.reconcile_coverage_batch(limit=2)
        assert third.complete is True
        assert third.processed_games == 1
        assert _maintenance(database)["state"] == "index_pending"
        assert _cursor(database) == 0
        assert _flags(database) == [1, 1, 1, 1, 1]
        assert _duplicate_positions(database) == 0


def test_repeated_reconciliation_is_idempotent(tmp_path) -> None:
    database = Database(str(tmp_path / "idempotent.db"))
    database.migrate()
    _store_indexed(database, 3)
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    _set_state(database, "schema_ready")
    _drive(database)
    positions_after_first = _position_count(database)
    assert _flags(database) == [1, 1, 1]

    # Re-running the pass never re-parses, re-flags or duplicates anything.
    for _ in range(3):
        progress = database.reconcile_coverage_batch(limit=1)
        assert progress.complete is True
        assert progress.processed_games == 0
    assert _flags(database) == [1, 1, 1]
    assert _position_count(database) == positions_after_first
    assert _cursor(database) == 0
    database.close()


# --------------------------------------------------------------------------- #
# Missing and stale checkpoints
# --------------------------------------------------------------------------- #

def test_stale_checkpoint_ahead_of_the_work_is_rewound(tmp_path) -> None:
    database = Database(str(tmp_path / "stale.db"))
    database.migrate()
    ids = _store_indexed(database, 3)
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    _set_state(database, "coverage_running")
    # A checkpoint ahead of every uncovered game: a naive walk would skip them.
    _set_cursor(database, 10_000)

    first = database.reconcile_coverage_batch(limit=2)
    # The stale checkpoint is detected and the whole-corpus walk restarts at 0.
    assert first.processed_games == 2
    assert first.last_game_id == ids[1]
    assert first.complete is False

    final = database.reconcile_coverage_batch(limit=2)
    assert final.complete is True
    assert final.processed_games == 1
    assert _flags(database) == [1, 1, 1]
    database.close()


def test_missing_checkpoint_row_is_recreated(tmp_path) -> None:
    database = Database(str(tmp_path / "missing.db"))
    database.migrate()
    _store_indexed(database, 1)
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    _set_state(database, "coverage_running")
    database.connection.execute("DELETE FROM explorer_index_state")
    database.connection.commit()
    assert database.coverage_reconciliation_owns_cursor() is True

    progress = database.reconcile_coverage_batch(limit=5)
    assert progress.complete is True
    assert progress.processed_games == 1
    assert _cursor(database) == 0
    assert database.connection.execute(
        "SELECT COUNT(*) FROM explorer_index_state"
    ).fetchone()[0] == 1
    database.close()


# --------------------------------------------------------------------------- #
# Reset behaviour
# --------------------------------------------------------------------------- #

def test_reset_rewinds_and_resumes_from_the_beginning(tmp_path) -> None:
    database = Database(str(tmp_path / "reset.db"))
    database.migrate()
    ids = _store_indexed(database, 3)
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    _set_state(database, "coverage_running")
    _set_cursor(database, ids[2])

    database.reset_coverage_reconciliation(reason="test reset")

    assert _cursor(database) == 0
    assert _maintenance(database)["state"] == "coverage_pending"
    assert database.coverage_reconciliation_needed() is True

    final = _drive(database)
    assert final.complete is True
    assert _flags(database) == [1, 1, 1]
    database.close()


def test_reset_is_inert_when_no_coverage_phase_is_active(tmp_path) -> None:
    database = Database(str(tmp_path / "reset-idle.db"))
    database.migrate()

    database.reset_coverage_reconciliation()

    assert _maintenance(database)["state"] == "schema_ready"
    assert _cursor(database) == 0
    database.close()


# --------------------------------------------------------------------------- #
# Failure recovery
# --------------------------------------------------------------------------- #

def test_failed_batch_rolls_back_and_retries_cleanly(tmp_path, monkeypatch) -> None:
    database = Database(str(tmp_path / "failure.db"))
    database.migrate()
    _store_indexed(database, 4)
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    _set_state(database, "schema_ready")

    real = Database._mark_indexed_covered
    calls = {"count": 0}

    def flaky(connection, game_ids):
        calls["count"] += 1
        if calls["count"] == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real(connection, game_ids)

    monkeypatch.setattr(Database, "_mark_indexed_covered", staticmethod(flaky))

    try:
        database.reconcile_coverage_batch(limit=2)
    except sqlite3.OperationalError:
        pass
    else:  # pragma: no cover - the injected failure must surface
        raise AssertionError("expected the injected failure to propagate")

    # Marks, checkpoint and state transition rolled back together.
    assert _flags(database) == [0, 0, 0, 0]
    assert _cursor(database) == 0
    assert _maintenance(database)["state"] == "schema_ready"
    assert database.coverage_reconciliation_owns_cursor() is False

    final = _drive(database)
    assert final.complete is True
    assert _flags(database) == [1, 1, 1, 1]
    database.close()


# --------------------------------------------------------------------------- #
# PGN backfill gating
# --------------------------------------------------------------------------- #

def test_pgn_backfill_stands_down_while_coverage_owns_the_cursor(tmp_path) -> None:
    database = Database(str(tmp_path / "gate.db"))
    database.migrate()
    ids = _store_indexed(database, 3)
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    _set_state(database, "coverage_running")
    _set_cursor(database, ids[0])
    assert database.coverage_reconciliation_owns_cursor() is True

    explorer = ExplorerRepository(database)
    progress = explorer.backfill_batch(limit=50)

    # The normal backfill reports done without touching the corpus...
    assert progress.processed_games == 0
    assert progress.indexed_games == 0
    assert progress.complete is True
    # ...does not move the reconciliation checkpoint...
    assert _cursor(database) == ids[0]
    # ...and does not re-flag any game while coverage reconciliation is running.
    assert _flags(database) == [0, 0, 0]
    database.close()


def test_pgn_backfill_resumes_after_coverage_completes(tmp_path) -> None:
    database = Database(str(tmp_path / "handoff.db"))
    database.migrate()
    # One already-indexed game (coverage work) with no PGN (nothing to re-parse).
    indexed_id = _store_indexed(database, 1)[0]
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    # One genuinely unindexed game with a PGN (normal backfill work).
    imports = ImportRepository(database)
    job_id = imports.create_job("legacy", "old.db")
    pending_pgn = export_session(
        _session(("d2d4",)), white="Pending", black="Nobody", result="1-0"
    )
    pending_id = imports.add_game(
        job_id=job_id,
        source_kind="legacy",
        source_game_id=None,
        white="Pending",
        black="Nobody",
        result="1-0",
        variant="Atomic",
        played_at=None,
        pgn_hash="pending-game",
        pgn=pending_pgn,
    )
    assert pending_id is not None
    database.connection.execute(
        "UPDATE imported_games SET explorer_indexed = 0 WHERE id = ?", (pending_id,)
    )
    database.connection.commit()
    _set_state(database, "coverage_running")

    explorer = ExplorerRepository(database)
    gated = explorer.backfill_batch(limit=50)
    assert gated.complete is True
    assert gated.processed_games == 0
    assert database.connection.execute(
        "SELECT explorer_indexed FROM imported_games WHERE id = ?", (pending_id,)
    ).fetchone()[0] == 0

    _drive(database)
    assert database.coverage_reconciliation_owns_cursor() is False
    assert _flags(database)[-1] == 0  # the plain game still needs indexing

    resumed = explorer.backfill_batch(limit=50)
    assert resumed.processed_games == 1
    assert resumed.indexed_games == 1
    flags = dict(
        database.connection.execute("SELECT id, explorer_indexed FROM imported_games")
    )
    assert flags[indexed_id] == 1  # reconciled
    assert flags[pending_id] == 1  # indexed by the normal backfill
    database.close()


# --------------------------------------------------------------------------- #
# Worker-owned connection behaviour
# --------------------------------------------------------------------------- #

def test_backfill_batch_uses_a_worker_owned_connection(tmp_path, monkeypatch) -> None:
    database = Database(str(tmp_path / "worker.db"))
    database.migrate()
    imports = ImportRepository(database)
    job_id = imports.create_job("legacy", "old.db")
    pgn = export_session(_session(("e2e4",)), white="Worker", black="Nobody", result="1-0")
    game_id = imports.add_game(
        job_id=job_id,
        source_kind="legacy",
        source_game_id=None,
        white="Worker",
        black="Nobody",
        result="1-0",
        variant="Atomic",
        played_at=None,
        pgn_hash="worker-game",
        pgn=pgn,
    )
    assert game_id is not None
    database.connection.execute(
        "UPDATE imported_games SET explorer_indexed = 0 WHERE id = ?", (game_id,)
    )
    database.connection.commit()

    seen: dict[str, object] = {}
    original = database.write_connection

    @contextmanager
    def spy():
        with original() as connection:
            seen["connection"] = connection
            yield connection

    monkeypatch.setattr(database, "write_connection", spy)

    progress = ExplorerRepository(database).backfill_batch(limit=10)

    assert progress.indexed_games == 1
    assert "connection" in seen
    # The batch ran on its own connection, never the shared GUI-thread handle.
    assert seen["connection"] is not database.connection
    assert database.connection.execute(
        "SELECT explorer_indexed FROM imported_games WHERE id = ?", (game_id,)
    ).fetchone()[0] == 1
    database.close()


def test_write_connection_waits_rather_than_failing_when_locked(tmp_path) -> None:
    path = tmp_path / "contended.db"
    database = Database(str(path))
    database.migrate()

    blocker = sqlite3.connect(str(path))
    blocker.execute("BEGIN IMMEDIATE")
    blocker.execute(
        "UPDATE explorer_index_state SET updated_at = updated_at WHERE id = 1"
    )

    acquired = threading.Event()
    failures: list[BaseException] = []

    def writer() -> None:
        try:
            with database.write_connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE explorer_index_state SET updated_at = updated_at WHERE id = 1"
                )
                connection.commit()
            acquired.set()
        except BaseException as exc:  # pragma: no cover - diagnostic
            failures.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    # While the lock is held the worker must block (busy_timeout), not fail fast.
    assert acquired.wait(timeout=0.3) is False
    assert failures == []

    blocker.commit()
    assert acquired.wait(timeout=5.0) is True
    assert failures == []
    worker.join(timeout=5.0)
    blocker.close()
    database.close()


# --------------------------------------------------------------------------- #
# Concurrency
# --------------------------------------------------------------------------- #

def test_explorer_reads_run_concurrently_with_coverage_reconciliation(tmp_path) -> None:
    database = Database(str(tmp_path / "concurrent.db"))
    database.migrate()
    _store_indexed(database, 8)
    database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    _set_state(database, "schema_ready")

    explorer = ExplorerRepository(database)
    start_key = position_key(chess.variant.AtomicBoard())
    done = threading.Event()
    summaries: list[int] = []
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _drive(database, limit=1)
        except BaseException as exc:  # pragma: no cover - diagnostic
            errors.append(exc)
        finally:
            done.set()

    def reader() -> None:
        try:
            while True:
                with database.read_connection() as connection:
                    summary = explorer.position_summary(start_key, connection=connection)
                summaries.append(summary.matched_games)
                if done.is_set():
                    return
        except BaseException as exc:  # pragma: no cover - diagnostic
            errors.append(exc)
            done.set()

    writer_thread = threading.Thread(target=writer)
    reader_thread = threading.Thread(target=reader)
    writer_thread.start()
    reader_thread.start()
    writer_thread.join(timeout=15.0)
    reader_thread.join(timeout=15.0)

    assert errors == []
    assert summaries  # reads really ran against the corpus
    assert _flags(database) == [1] * 8
    assert _uncovered_indexed(database) == 0
    database.close()


# --------------------------------------------------------------------------- #
# Maintenance worker (off the startup path)
# --------------------------------------------------------------------------- #

def _legacy_with_uncovered_indexed(tmp_path, name: str, count: int):
    """A pre-v10 database whose ``count`` indexed games all owe coverage."""
    path = tmp_path / name
    with Database(str(path)) as database:
        database.migrate()
        _store_indexed(database, count)
        database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
        database.connection.execute("DROP TABLE migration_maintenance")
        database.connection.execute("DROP TABLE migration_bootstrap")
        database.connection.execute("PRAGMA user_version = 9")
        database.connection.commit()
    return path


def test_migrate_records_coverage_state_without_processing_the_corpus(tmp_path) -> None:
    path = _legacy_with_uncovered_indexed(tmp_path, "deferred.db", 6)

    with Database(str(path), _allow_unprotected_upgrade=True) as database:
        database.migrate()

        # ``migrate`` returned after recording the durable requirement only.
        assert _maintenance(database)["state"] == "coverage_pending"
        assert database.coverage_reconciliation_needed() is True
        assert _flags(database) == [0] * 6
        assert _cursor(database) == 0
        # The batched pass then runs off the startup path (as the worker does).
        assert database.drive_coverage_reconciliation(database.connection) is True
        assert _flags(database) == [1] * 6
        assert _maintenance(database)["state"] == "index_pending"


def test_drive_reconciliation_on_worker_connection_never_uses_the_shared_handle(
    tmp_path,
) -> None:
    path = _legacy_with_uncovered_indexed(tmp_path, "worker-drive.db", 5)

    with Database(str(path), _allow_unprotected_upgrade=True) as database:
        database.migrate()
        seen: dict[str, object] = {}

        with database.write_connection() as connection:
            seen["connection"] = connection
            completed = database.drive_coverage_reconciliation(connection)

        assert completed is True
        # The whole pass ran on the worker-owned handle, never the shared one.
        assert seen["connection"] is not database.connection
        assert _flags(database) == [1] * 5
        assert _maintenance(database)["state"] == "index_pending"
        assert _cursor(database) == 0
        assert _duplicate_positions(database) == 0


def test_drive_reconciliation_requires_a_worker_owned_connection(tmp_path) -> None:
    database = Database(str(tmp_path / "needs-connection.db"))
    database.migrate()
    with pytest.raises(ValueError):
        database.drive_coverage_reconciliation(None)
    database.close()


def test_cancelled_drive_leaves_checkpoint_and_resumes(tmp_path, monkeypatch) -> None:
    path = _legacy_with_uncovered_indexed(tmp_path, "resume-drive.db", 6)

    with Database(str(path), _allow_unprotected_upgrade=True) as database:
        database.migrate()
        cancel = threading.Event()
        real = Database.reconcile_coverage_batch

        def cancel_after_each_batch(self, *, limit=50, connection=None):
            progress = real(self, limit=limit, connection=connection)
            cancel.set()  # ask the driver to stop before its next batch
            return progress

        monkeypatch.setattr(Database, "reconcile_coverage_batch", cancel_after_each_batch)

        with database.write_connection() as connection:
            assert database.drive_coverage_reconciliation(
                connection, cancel_event=cancel, limit=2
            ) is False

        # Exactly one committed batch: the checkpoint and state survived the stop.
        assert _maintenance(database)["state"] == "coverage_running"
        assert _flags(database) == [1, 1, 0, 0, 0, 0]
        assert _cursor(database) == _flags(database).index(0)
        assert database.coverage_reconciliation_owns_cursor() is True

    # Restart: a fresh driver resumes from the durable checkpoint and finishes.
    with Database(str(path), _allow_unprotected_upgrade=True) as database:
        assert _maintenance(database)["state"] == "coverage_running"
        with database.write_connection() as connection:
            assert database.drive_coverage_reconciliation(
                connection, cancel_event=threading.Event(), limit=2
            ) is True
        assert _flags(database) == [1] * 6
        assert _maintenance(database)["state"] == "index_pending"
        assert _cursor(database) == 0
        assert _duplicate_positions(database) == 0
