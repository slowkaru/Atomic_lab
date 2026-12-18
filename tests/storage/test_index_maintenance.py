"""Phase 9: the GUI-facing Explorer index-maintenance driver.

:meth:`Database.run_index_maintenance` is the orchestrator the Storage page runs
off the GUI thread. It walks the *existing* durable state machine one phase at a
time - build (or adopt), verify, then publish - reusing the Phase 4/5 methods,
and reports ``complete`` only once the state has genuinely reached ``complete``.

These tests pin that contract on disposable databases:

* a fresh install (``schema_ready``) is driven all the way to a verified,
  published ``complete`` state;
* the run is idempotent once complete;
* it resumes correctly from an interrupted ``index_building`` / ``publish_pending``;
* a cooperative cancellation stops before doing work and never reports success;
* a genuine verification failure is never reported as success;
* ``migration_state`` degrades to ``None`` when there is no state to read;
* an invalid starting state raises rather than guessing.

Production activation stays disabled (``MIGRATION_UPGRADE_ENABLED = False``) and
nothing here touches a real database.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from atomic_lab.domain.game import GameSession
from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.database import Database, MigrationError
from atomic_lab.storage.repositories import ImportRepository


LEGACY = "idx_explorer_position_key"
SHADOW = "idx_explorer_position_key_v12"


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


def _open_corpus(path: Path) -> Database:
    """A migrated file database holding two fully indexed games."""
    db = Database(str(path))
    db.migrate()
    job_id = ImportRepository(db).create_job("local_pgn", "corpus.pgn")
    _store(db, job_id, ("e2e4", "d7d5"), white="Alpha")
    _store(db, job_id, ("e2e4", "e7e5"), white="Beta")
    return db


def _state(db: Database) -> str:
    return str(
        db.connection.execute(
            "SELECT state FROM migration_maintenance WHERE id = 1"
        ).fetchone()["state"]
    )


def _set_state(db: Database, state: str) -> None:
    db.connection.execute(
        "UPDATE migration_maintenance SET state = ? WHERE id = 1", (state,)
    )
    db.connection.commit()


def _index_names(db: Database) -> set[str]:
    with db.read_connection() as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }


def _run(db: Database, **kwargs):
    with db.write_connection() as worker:
        return db.run_index_maintenance(worker, **kwargs)


# --------------------------------------------------------------------------- #
# Happy path and idempotency
# --------------------------------------------------------------------------- #

def test_fresh_install_drives_to_complete(tmp_path):
    db = _open_corpus(tmp_path / "fresh.db")
    assert _state(db) == "schema_ready"

    report = _run(db)

    assert report.complete is True
    assert report.state == "complete"
    assert report.built and report.verified and report.published
    assert not report.cancelled
    assert _state(db) == "complete"
    names = _index_names(db)
    assert SHADOW in names and LEGACY not in names
    db.close()


def test_run_is_idempotent_once_complete(tmp_path):
    db = _open_corpus(tmp_path / "idem.db")
    assert _run(db).complete is True

    second = _run(db)

    assert second.complete is True
    assert second.state == "complete"
    # Nothing was rebuilt, re-verified or re-published: the terminal state short
    # circuits the walk, and success is still reported honestly.
    assert not (second.built or second.adopted or second.verified or second.published)
    assert not second.cancelled
    db.close()


def test_requires_a_worker_owned_connection(tmp_path):
    db = _open_corpus(tmp_path / "conn.db")
    with pytest.raises(ValueError):
        db.run_index_maintenance(None)
    db.close()


# --------------------------------------------------------------------------- #
# Resuming an interrupted run
# --------------------------------------------------------------------------- #

def test_resumes_from_index_building(tmp_path):
    db = _open_corpus(tmp_path / "building.db")
    with db.write_connection() as worker:
        assert db.build_shadow_explorer_index(worker).built
    assert _state(db) == "index_building"

    report = _run(db)

    assert report.complete is True
    assert report.verified and report.published
    assert _state(db) == "complete"
    db.close()


def test_resumes_from_publish_pending(tmp_path):
    db = _open_corpus(tmp_path / "pending.db")
    with db.write_connection() as worker:
        assert db.build_shadow_explorer_index(worker).built
        assert db.verify_shadow_explorer_index(worker).verified
    assert _state(db) == "publish_pending"

    report = _run(db)

    assert report.complete is True
    assert report.published is True
    assert _state(db) == "complete"
    assert LEGACY not in _index_names(db)
    db.close()


# --------------------------------------------------------------------------- #
# Cancellation and honest failure reporting
# --------------------------------------------------------------------------- #

def test_cancellation_before_start_performs_no_work(tmp_path):
    db = _open_corpus(tmp_path / "cancel.db")
    cancel = threading.Event()
    cancel.set()

    report = _run(db, cancel_event=cancel)

    assert report.cancelled is True
    assert report.complete is False
    # The cancelled run neither built nor published anything: the legacy index
    # survives and no shadow index was created.
    names = _index_names(db)
    assert LEGACY in names and SHADOW not in names
    assert _state(db) == "schema_ready"
    db.close()


def test_verification_failure_is_not_reported_as_success(tmp_path):
    db = _open_corpus(tmp_path / "verify_fail.db")
    with db.write_connection() as worker:
        assert db.build_shadow_explorer_index(worker).built
    # Replace the shadow with a definition that cannot pass verification.
    db.connection.execute(f"DROP INDEX {SHADOW}")
    db.connection.execute(f"CREATE INDEX {SHADOW} ON explorer_positions(position_key)")
    db.connection.commit()

    report = _run(db)

    assert report.complete is False
    assert report.published is False
    assert report.state == "index_pending"
    assert LEGACY in _index_names(db)
    db.close()


def test_progress_callback_fires(tmp_path):
    db = _open_corpus(tmp_path / "progress.db")
    seen: list[tuple[str, str]] = []

    _run(db, progress_callback=lambda label, detail: seen.append((label, detail)))

    assert seen, "the driver reported no progress"
    assert any("Build" in label or "Verif" in label or "Publish" in label for label, _ in seen)
    db.close()


# --------------------------------------------------------------------------- #
# Invalid state is refused, not guessed
# --------------------------------------------------------------------------- #

def test_invalid_state_raises(tmp_path):
    db = _open_corpus(tmp_path / "invalid.db")
    # ``coverage_running`` is a coverage phase, not an index phase: the index
    # driver must refuse rather than silently do nothing.
    _set_state(db, "coverage_running")

    with pytest.raises(MigrationError):
        _run(db)
    db.close()


# --------------------------------------------------------------------------- #
# migration_state() degrades gracefully
# --------------------------------------------------------------------------- #

def test_migration_state_none_when_unavailable():
    database = Database(":memory:")
    try:
        assert database.migration_state() is None
    finally:
        database.close()
