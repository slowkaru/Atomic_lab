"""Phase 4: deferred shadow construction of the Explorer covering index.

``Database.migrate`` no longer rebuilds the multi-gigabyte position-key index on
the startup path. Instead the covering index
(``idx_explorer_position_key_v12``) is built off the startup path by
:meth:`Database.build_shadow_explorer_index` on a dedicated worker-owned
connection, while the legacy ``idx_explorer_position_key`` is preserved until a
later phase verifies and publishes the replacement.

These tests exercise the builder, the existing-index adoption, the cooperative
cancellation, the restart path and the interaction with coverage reconciliation
on disposable databases. Production activation stays disabled
(``MIGRATION_UPGRADE_ENABLED = False``); nothing here touches a real database.

Index *definitions* are inspected through the public :meth:`Database.read_connection`
(a fresh read-only handle). The shared GUI handle caches the parsed schema, so a
brand-new index created on another connection is only visible there after a
schema reload -- exactly why a fresh handle is used, both here and by real
consumers.
"""

from __future__ import annotations

import threading
from pathlib import Path

import chess.variant
import pytest

from atomic_lab.domain.explorer import position_key
from atomic_lab.domain.game import GameSession
from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.database import SCHEMA_VERSION, Database
from atomic_lab.storage.explorer import ExplorerRepository
from atomic_lab.storage.repositories import ImportRepository


LEGACY = "idx_explorer_position_key"
SHADOW = "idx_explorer_position_key_v12"
LEGACY_COLUMNS = ("position_key", "first_occurrence", "game_id")
COVERING = (
    "position_key",
    "first_occurrence",
    "game_id",
    "result",
    "played_move",
    "played_san",
)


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
    pgn = export_session(
        _session(moves),
        white=white,
        black="Opponent",
        result=result,
        extra_headers={"Date": date, "Site": "test"},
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


def _open_corpus(path: Path) -> Database:
    """A migrated file database holding two fully indexed games."""
    db = Database(str(path))
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    job_id = ImportRepository(db).create_job("local_pgn", "corpus.pgn")
    _store(db, job_id, ("e2e4",), result="1-0", white="Alpha", date="2025.01.01")
    _store(db, job_id, ("d2d4",), result="0-1", white="Beta", date="2025.01.02")
    return db


def _index_names(db: Database) -> set[str]:
    with db.read_connection() as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }


def _key_columns(db: Database, name: str) -> list[str]:
    with db.read_connection() as connection:
        return [
            row[2]
            for row in connection.execute(f"PRAGMA index_xinfo({name})")
            if row[5] == 1
        ]


def _rootpage(db: Database, name: str):
    with db.read_connection() as connection:
        row = connection.execute(
            "SELECT rootpage FROM sqlite_master WHERE type = 'index' AND name = ?",
            (name,),
        ).fetchone()
    return None if row is None else int(row[0])


def _state(db: Database) -> str:
    with db.read_connection() as connection:
        return connection.execute(
            "SELECT state FROM migration_maintenance WHERE id = 1"
        ).fetchone()[0]


def _create_covering_index(connection) -> None:
    connection.execute(
        f"CREATE INDEX {SHADOW} ON explorer_positions({', '.join(COVERING)})"
    )


# --------------------------------------------------------------------------- #
# 1. Synchronous construction removed
# --------------------------------------------------------------------------- #

def test_migrate_never_builds_the_covering_index(tmp_path):
    """``migrate`` must never drop, rebuild or build the position-key index."""
    db = Database(str(tmp_path / "no_build.db"), _allow_unprotected_upgrade=True)
    statements: list[str] = []
    db.connection.set_trace_callback(statements.append)
    db.migrate()

    # Re-run the v10 -> v13 path on its own so the base index creation (which is
    # an idempotent ``CREATE INDEX IF NOT EXISTS``) is not part of the sample.
    statements.clear()
    db.connection.execute("PRAGMA user_version = 10")
    db.migrate()
    db.connection.set_trace_callback(None)

    assert db.schema_version() == SCHEMA_VERSION
    index_ddl = [
        text
        for text in statements
        if "CREATE INDEX" in text.upper()
        or "CREATE UNIQUE INDEX" in text.upper()
        or "DROP INDEX" in text.upper()
    ]
    assert not any("EXPLORER_POSITION_KEY" in text.upper() for text in index_ddl), index_ddl
    assert SHADOW not in _index_names(db)
    assert _key_columns(db, LEGACY) == list(LEGACY_COLUMNS)
    db.close()


# --------------------------------------------------------------------------- #
# 2. Existing index detection and adoption
# --------------------------------------------------------------------------- #

def test_existing_covering_index_is_adopted_without_rebuilding(tmp_path):
    db = _open_corpus(tmp_path / "adopt.db")
    _create_covering_index(db.connection)
    db.connection.commit()
    before = _rootpage(db, SHADOW)

    traced: list[str] = []
    with db.write_connection() as worker:
        worker.set_trace_callback(traced.append)
        result = db.build_shadow_explorer_index(worker)

    assert result.adopted and not result.built and result.complete
    assert result.index_name == SHADOW
    assert result.columns == COVERING
    # Nothing was rebuilt: no CREATE/DROP INDEX ran, and the b-tree is unchanged.
    assert not any("CREATE INDEX" in t.upper() or "DROP INDEX" in t.upper() for t in traced)
    assert _rootpage(db, SHADOW) == before
    db.close()


def test_covering_index_under_the_legacy_name_is_adopted_not_renamed(tmp_path):
    """A correct covering index is never rebuilt merely to change its name."""
    db = _open_corpus(tmp_path / "legacy_cover.db")
    db.connection.execute(f"DROP INDEX {LEGACY}")
    db.connection.execute(
        f"CREATE INDEX {LEGACY} ON explorer_positions({', '.join(COVERING)})"
    )
    db.connection.commit()
    before = _rootpage(db, LEGACY)

    with db.write_connection() as worker:
        result = db.build_shadow_explorer_index(worker)

    assert result.adopted and not result.built and result.complete
    assert result.index_name == LEGACY
    assert _rootpage(db, LEGACY) == before
    assert SHADOW not in _index_names(db)
    db.close()


def test_non_covering_legacy_index_is_not_adopted_and_a_shadow_is_built(tmp_path):
    db = _open_corpus(tmp_path / "build.db")
    assert _key_columns(db, LEGACY) == list(LEGACY_COLUMNS)

    with db.write_connection() as worker:
        result = db.build_shadow_explorer_index(worker)

    assert result.built and not result.adopted and result.complete
    assert result.index_name == SHADOW
    assert SHADOW in _index_names(db)
    db.close()


# --------------------------------------------------------------------------- #
# 3. Exact index definition
# --------------------------------------------------------------------------- #

def test_shadow_index_has_the_exact_required_definition(tmp_path):
    db = _open_corpus(tmp_path / "exact.db")
    with db.write_connection() as worker:
        result = db.build_shadow_explorer_index(worker)
    assert result.built and not result.adopted

    with db.read_connection() as connection:
        key_rows = [
            row
            for row in connection.execute(f"PRAGMA index_xinfo({SHADOW})").fetchall()
            if row[5] == 1
        ]
        meta = [
            row
            for row in connection.execute(
                "PRAGMA index_list(explorer_positions)"
            ).fetchall()
            if row[1] == SHADOW
        ]

    assert [row[2] for row in key_rows] == list(COVERING)
    # Ascending, default (binary) collation, on every key column.
    assert all(int(row[3]) == 0 for row in key_rows)
    assert all(str(row[4]).upper() == "BINARY" for row in key_rows)
    assert len(meta) == 1
    assert int(meta[0][2]) == 0  # not unique
    assert int(meta[0][4]) == 0  # not partial
    db.close()


# --------------------------------------------------------------------------- #
# 4. Preserving the legacy index / no deletion before verification
# --------------------------------------------------------------------------- #

def test_legacy_index_survives_a_successful_build(tmp_path):
    db = _open_corpus(tmp_path / "preserve.db")
    traced: list[str] = []
    with db.write_connection() as worker:
        worker.set_trace_callback(traced.append)
        result = db.build_shadow_explorer_index(worker)

    assert result.built
    names = _index_names(db)
    assert LEGACY in names and SHADOW in names
    # The legacy index is byte-for-byte the same definition, and nothing dropped.
    assert _key_columns(db, LEGACY) == list(LEGACY_COLUMNS)
    assert not any("DROP INDEX" in t.upper() for t in traced)
    db.close()


def test_legacy_index_and_reads_remain_available_during_construction(tmp_path):
    """The legacy index and Explorer reads stay usable while the shadow builds."""
    db = _open_corpus(tmp_path / "during.db")
    start_key = position_key(chess.variant.AtomicBoard())
    observed = {"heartbeats": 0, "legacy": None, "shadow": None, "matched": None}

    def heartbeat(_ticks: int) -> None:
        if observed["heartbeats"]:
            return
        observed["heartbeats"] = 1
        # Reads from a separate handle while the worker holds its build
        # transaction: WAL keeps readers unblocked.
        names = _index_names(db)
        observed["legacy"] = LEGACY in names
        observed["shadow"] = SHADOW in names
        observed["matched"] = ExplorerRepository(db).position_summary(start_key).matched_games

    with db.write_connection() as worker:
        result = db.build_shadow_explorer_index(
            worker, progress_callback=heartbeat, progress_interval=1
        )

    assert result.built
    assert observed["heartbeats"] == 1, "the progress heartbeat never fired"
    assert observed["legacy"] is True, "legacy index missing during construction"
    assert observed["shadow"] is False, "shadow index visible before it committed"
    assert observed["matched"] == 2, "Explorer reads failed during construction"
    assert _key_columns(db, LEGACY) == list(LEGACY_COLUMNS)
    db.close()


# --------------------------------------------------------------------------- #
# 5. Cancellation and interruption
# --------------------------------------------------------------------------- #

def test_pre_set_cancel_event_skips_the_build(tmp_path):
    db = _open_corpus(tmp_path / "pre_cancel.db")
    cancel = threading.Event()
    cancel.set()
    with db.write_connection() as worker:
        result = db.build_shadow_explorer_index(worker, cancel_event=cancel)

    assert result.cancelled and not result.built and not result.complete
    assert SHADOW not in _index_names(db)
    assert LEGACY in _index_names(db)
    db.close()


def test_cancellation_during_build_restores_state_and_preserves_legacy(tmp_path):
    db = _open_corpus(tmp_path / "cancel.db")
    cancel = threading.Event()
    traced: list[str] = []

    def heartbeat(_ticks: int) -> None:
        cancel.set()

    with db.write_connection() as worker:
        worker.set_trace_callback(traced.append)
        result = db.build_shadow_explorer_index(
            worker,
            cancel_event=cancel,
            progress_callback=heartbeat,
            progress_interval=1,
        )

    assert result.cancelled and not result.built and not result.complete
    # The atomic CREATE rolled back: the legacy index is intact and no shadow
    # index was published, so an interruption is always restart-safe.
    names = _index_names(db)
    assert LEGACY in names and SHADOW not in names
    assert _key_columns(db, LEGACY) == list(LEGACY_COLUMNS)
    assert not any("DROP INDEX" in t.upper() for t in traced)
    # The maintenance state is returned to ``index_pending`` for a later resume.
    assert _state(db) == "index_pending"
    db.close()


def test_cancelled_build_can_be_resumed(tmp_path):
    db = _open_corpus(tmp_path / "resume.db")
    cancel = threading.Event()

    with db.write_connection() as worker:
        first = db.build_shadow_explorer_index(
            worker,
            cancel_event=cancel,
            progress_callback=lambda _ticks: cancel.set(),
            progress_interval=1,
        )
    assert first.cancelled
    assert _state(db) == "index_pending"

    with db.write_connection() as worker:
        second = db.build_shadow_explorer_index(worker)
    assert second.built and second.complete
    assert _key_columns(db, SHADOW) == list(COVERING)
    assert LEGACY in _index_names(db)
    db.close()


# --------------------------------------------------------------------------- #
# 6. Restart with an already-created shadow index
# --------------------------------------------------------------------------- #

def test_restart_adopts_an_already_created_shadow_index(tmp_path):
    path = tmp_path / "restart.db"
    db = _open_corpus(path)
    with db.write_connection() as worker:
        first = db.build_shadow_explorer_index(worker)
    assert first.built and not first.adopted
    db.close()

    # A fresh process (a new handle) finds the shadow index already present.
    reopened = Database(str(path))
    before = _rootpage(reopened, SHADOW)
    with reopened.write_connection() as worker:
        second = reopened.build_shadow_explorer_index(worker)

    assert second.adopted and not second.built and second.complete
    assert second.index_name == SHADOW
    assert _rootpage(reopened, SHADOW) == before
    assert LEGACY in _index_names(reopened)
    reopened.close()


# --------------------------------------------------------------------------- #
# 7. Dedicated worker connection ownership
# --------------------------------------------------------------------------- #

def test_build_requires_a_worker_owned_connection(tmp_path):
    db = _open_corpus(tmp_path / "requires.db")
    with pytest.raises(ValueError):
        db.build_shadow_explorer_index(None)
    db.close()


def test_build_never_uses_the_shared_gui_connection(tmp_path):
    db = _open_corpus(tmp_path / "ownership.db")
    shared_sql: list[str] = []
    db.connection.set_trace_callback(shared_sql.append)

    with db.write_connection() as worker:
        assert worker is not db.connection
        result = db.build_shadow_explorer_index(worker)

    db.connection.set_trace_callback(None)
    assert result.built
    # The build ran entirely on the worker handle; the GUI connection never
    # issued the CREATE INDEX.
    assert not any(
        "CREATE INDEX" in text.upper() and "EXPLORER_POSITION_KEY_V12" in text.upper()
        for text in shared_sql
    ), shared_sql
    # ...and the committed index is visible to a fresh read handle.
    assert SHADOW in _index_names(db)
    db.close()


# --------------------------------------------------------------------------- #
# 8. No regression to coverage reconciliation
# --------------------------------------------------------------------------- #

def test_shadow_build_composes_with_coverage_reconciliation(tmp_path):
    db = _open_corpus(tmp_path / "flow.db")
    # Simulate a pre-v10 corpus: already-indexed games whose flag is unset.
    db.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
    db.connection.commit()
    db.migrate()
    assert _state(db) == "coverage_pending"

    with db.write_connection() as worker:
        assert db.drive_coverage_reconciliation(worker) is True
    assert _state(db) == "index_pending"
    assert (
        db.connection.execute(
            "SELECT COUNT(*) FROM imported_games WHERE explorer_indexed = 0"
        ).fetchone()[0]
        == 0
    )

    with db.write_connection() as worker:
        result = db.build_shadow_explorer_index(worker)
    assert result.built and result.complete
    assert _key_columns(db, SHADOW) == list(COVERING)
    assert _key_columns(db, LEGACY) == list(LEGACY_COLUMNS)
    db.close()
