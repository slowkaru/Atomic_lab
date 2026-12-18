"""Phase 5: verification and atomic publication of the Explorer covering index.

Phase 4 built the covering index off the startup path as
``idx_explorer_position_key_v12`` while preserving the legacy
``idx_explorer_position_key``. Phase 5 proves the replacement is correct
(:meth:`Database.verify_shadow_explorer_index`) and then publishes it
(:meth:`Database.publish_shadow_explorer_index`) -- dropping the legacy index and
advancing the durable maintenance state to ``complete`` inside one transaction.

The guiding rule is that the legacy index is never removed until a *separate*
replacement has been verified and its publication can commit atomically. A
correct covering index that already lives under the legacy name is adopted and
published as a no-op (no rebuild, no rename).

Everything here runs on disposable databases. Production activation stays
disabled (``MIGRATION_UPGRADE_ENABLED = False``) and nothing touches a real
database. Index definitions are inspected through a fresh
:meth:`Database.read_connection` because the shared GUI handle caches the parsed
schema.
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
from atomic_lab.storage.database import (
    MIGRATION_UPGRADE_ENABLED,
    SCHEMA_VERSION,
    Database,
)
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
    _store(db, job_id, ("e2e4", "d7d5"), result="1-0", white="Alpha", date="2025.01.01")
    _store(db, job_id, ("e2e4", "e7e5"), result="0-1", white="Beta", date="2025.01.02")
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


def _last_error(db: Database):
    with db.read_connection() as connection:
        return connection.execute(
            "SELECT last_error FROM migration_maintenance WHERE id = 1"
        ).fetchone()[0]


def _set_state(db: Database, state: str) -> None:
    db.connection.execute(
        "UPDATE migration_maintenance SET state = ? WHERE id = 1", (state,)
    )
    db.connection.commit()


def _make_legacy_covering(db: Database) -> None:
    """Replace the legacy index with the exact covering definition (adoption)."""
    db.connection.execute(f"DROP INDEX {LEGACY}")
    db.connection.execute(
        f"CREATE INDEX {LEGACY} ON explorer_positions({', '.join(COVERING)})"
    )
    db.connection.commit()


def _build(db: Database):
    with db.write_connection() as worker:
        return db.build_shadow_explorer_index(worker)


def _verify(db: Database, **kwargs):
    with db.write_connection() as worker:
        return db.verify_shadow_explorer_index(worker, **kwargs)


def _publish(db: Database, **kwargs):
    with db.write_connection() as worker:
        return db.publish_shadow_explorer_index(worker, **kwargs)


# --------------------------------------------------------------------------- #
# 1. Verification success
# --------------------------------------------------------------------------- #

def test_verify_after_build_advances_to_publish_pending(tmp_path):
    db = _open_corpus(tmp_path / "verify.db")
    assert _build(db).built
    assert _state(db) == "index_building"

    result = _verify(db)

    assert result.verified and not result.cancelled
    assert result.index_name == SHADOW
    assert result.columns == COVERING
    assert result.state == "publish_pending"
    assert _state(db) == "publish_pending"
    # Every structural check ran and is recorded.
    assert "definition:" + SHADOW in result.checks
    assert any(check.startswith("results:") for check in result.checks)
    assert "plan:" + SHADOW in result.checks
    db.close()


def test_verify_requires_a_worker_owned_connection(tmp_path):
    db = _open_corpus(tmp_path / "conn.db")
    assert _build(db).built
    with pytest.raises(ValueError):
        db.verify_shadow_explorer_index(None)
    db.close()


def test_verify_fires_the_progress_callback(tmp_path):
    db = _open_corpus(tmp_path / "progress.db")
    assert _build(db).built
    ticks: list[int] = []
    with db.write_connection() as worker:
        result = db.verify_shadow_explorer_index(worker, progress_callback=ticks.append)
    assert result.verified
    # The callback fires once per sampled position, in order.
    assert ticks == list(range(1, len(ticks) + 1)) and len(ticks) >= 1
    db.close()


def test_verify_cancellation_returns_to_pending(tmp_path):
    db = _open_corpus(tmp_path / "verify_cancel.db")
    assert _build(db).built
    cancel = threading.Event()
    cancel.set()
    result = _verify(db, cancel_event=cancel)
    assert result.cancelled and not result.verified
    assert _state(db) == "index_pending"
    # The legacy index survives a cancelled verification.
    assert LEGACY in _index_names(db)
    db.close()


# --------------------------------------------------------------------------- #
# 2. Verification failure leaves the legacy index intact
# --------------------------------------------------------------------------- #

def test_verify_failure_without_a_covering_index_leaves_legacy(tmp_path):
    db = _open_corpus(tmp_path / "verify_fail.db")
    # No shadow exists and the legacy index is the plain three-column one, so no
    # index matches the covering definition.
    _set_state(db, "index_building")

    result = _verify(db)

    assert not result.verified and not result.cancelled
    assert result.state == "index_pending"
    assert _state(db) == "index_pending"
    assert LEGACY in _index_names(db)
    assert SHADOW not in _index_names(db)
    assert "no index matches" in (_last_error(db) or "")
    db.close()


def test_verify_rejects_a_mismatched_shadow_index(tmp_path):
    db = _open_corpus(tmp_path / "verify_bad_shadow.db")
    # A shadow index that does not carry the required covering columns.
    db.connection.execute(f"CREATE INDEX {SHADOW} ON explorer_positions(position_key)")
    db.connection.commit()
    _set_state(db, "index_building")

    result = _verify(db)

    assert not result.verified
    assert _state(db) == "index_pending"
    # The mismatched shadow index is never published, and the legacy index is kept.
    assert LEGACY in _index_names(db)
    db.close()


def test_verify_plan_failure_is_rejected(tmp_path, monkeypatch):
    db = _open_corpus(tmp_path / "verify_plan.db")
    assert _build(db).built

    monkeypatch.setattr(
        Database,
        "_covering_query_plan",
        staticmethod(lambda connection, index_name, key: ("SCAN explorer_positions",)),
    )
    result = _verify(db)

    assert not result.verified
    assert _state(db) == "index_pending"
    assert "plan" in (_last_error(db) or "")
    db.close()


def test_verify_detects_legacy_and_shadow_disagreement(tmp_path, monkeypatch):
    db = _open_corpus(tmp_path / "verify_mismatch.db")
    assert _build(db).built

    def _fake_aggregate(connection, index_name, key):
        if index_name == LEGACY:
            return ((0, 0, 0, 0), ())
        return ((2, 2, 0, 0), ())

    monkeypatch.setattr(
        Database, "_covering_aggregate_for_index", staticmethod(_fake_aggregate)
    )
    result = _verify(db)

    assert not result.verified
    assert _state(db) == "index_pending"
    db.close()


# --------------------------------------------------------------------------- #
# 3. Existing-index adoption (name-agnostic)
# --------------------------------------------------------------------------- #

def test_existing_correct_legacy_index_verifies_and_publishes_as_noop(tmp_path):
    db = _open_corpus(tmp_path / "adopt.db")
    _make_legacy_covering(db)
    before = _rootpage(db, LEGACY)

    build = _build(db)
    assert build.adopted and build.index_name == LEGACY

    verify = _verify(db)
    assert verify.verified and verify.index_name == LEGACY

    publish = _publish(db)
    assert publish.published and publish.no_op and publish.dropped == ()
    assert publish.index_name == LEGACY
    assert publish.state == "complete"
    assert _state(db) == "complete"
    # Nothing was rebuilt or renamed: the same b-tree stays under its legacy name.
    assert _rootpage(db, LEGACY) == before
    assert SHADOW not in _index_names(db)
    db.close()


# --------------------------------------------------------------------------- #
# 4. Atomic publication
# --------------------------------------------------------------------------- #

def test_publish_drops_legacy_and_advances_to_complete(tmp_path):
    db = _open_corpus(tmp_path / "publish.db")
    assert _build(db).built
    assert _verify(db).verified
    shadow_root = _rootpage(db, SHADOW)

    publish = _publish(db)

    assert publish.published and not publish.no_op
    assert publish.dropped == (LEGACY,)
    assert publish.index_name == SHADOW
    assert publish.state == "complete"
    assert _state(db) == "complete"
    names = _index_names(db)
    assert LEGACY not in names and SHADOW in names
    assert _key_columns(db, SHADOW) == list(COVERING)
    # The shadow index is preserved byte-for-byte, not rebuilt.
    assert _rootpage(db, SHADOW) == shadow_root
    db.close()


def test_publish_requires_a_worker_owned_connection(tmp_path):
    db = _open_corpus(tmp_path / "publish_conn.db")
    assert _build(db).built
    assert _verify(db).verified
    with pytest.raises(ValueError):
        db.publish_shadow_explorer_index(None)
    db.close()


def test_publish_refuses_when_no_covering_index_exists(tmp_path):
    db = _open_corpus(tmp_path / "publish_refuse.db")
    assert _build(db).built
    assert _verify(db).verified
    # Both indexes vanish before publication: nothing valid is left to publish.
    db.connection.execute(f"DROP INDEX {SHADOW}")
    db.connection.execute(f"DROP INDEX {LEGACY}")
    db.connection.commit()

    publish = _publish(db)

    assert not publish.published
    assert publish.state == "index_pending"
    assert _state(db) == "index_pending"
    assert "refused" in (_last_error(db) or "")
    db.close()


def test_publish_is_atomic_on_injected_failure_after_drop(tmp_path, monkeypatch):
    db = _open_corpus(tmp_path / "publish_atomic.db")
    assert _build(db).built
    assert _verify(db).verified

    calls: list[str] = []

    def _boom(connection, target, **kwargs):
        calls.append(target)
        raise RuntimeError("simulated crash after DROP INDEX")

    monkeypatch.setattr(Database, "_advance_migration_state_on", staticmethod(_boom))

    with pytest.raises(RuntimeError):
        _publish(db)

    assert calls == ["complete"]
    # The DROP INDEX rolled back with the failed transaction, so the legacy index
    # is still present and the state is unchanged.
    names = _index_names(db)
    assert LEGACY in names and SHADOW in names
    assert _state(db) == "publish_pending"
    db.close()


def test_publish_is_idempotent(tmp_path):
    db = _open_corpus(tmp_path / "publish_idem.db")
    assert _build(db).built
    assert _verify(db).verified
    first = _publish(db)
    assert first.published and first.dropped == (LEGACY,)

    second = _publish(db)
    assert second.published and second.no_op
    assert second.dropped == ()
    assert second.state == "complete"
    assert _state(db) == "complete"
    assert SHADOW in _index_names(db)
    db.close()


# --------------------------------------------------------------------------- #
# 5. Crash recovery / restart
# --------------------------------------------------------------------------- #

def test_restart_between_build_and_verification(tmp_path):
    path = tmp_path / "restart_build.db"
    db = _open_corpus(path)
    assert _build(db).built
    db.close()

    reopened = Database(str(path))
    assert _state(reopened) == "index_building"
    verify = _verify(reopened)
    assert verify.verified and verify.index_name == SHADOW
    publish = _publish(reopened)
    assert publish.published and publish.dropped == (LEGACY,)
    assert _state(reopened) == "complete"
    reopened.close()


def test_restart_between_verification_and_publication(tmp_path):
    path = tmp_path / "restart_verify.db"
    db = _open_corpus(path)
    assert _build(db).built
    assert _verify(db).verified
    db.close()

    reopened = Database(str(path))
    assert _state(reopened) == "publish_pending"
    publish = _publish(reopened)
    assert publish.published and publish.dropped == (LEGACY,)
    assert _state(reopened) == "complete"
    assert LEGACY not in _index_names(reopened)
    reopened.close()


def test_restart_with_stale_publish_pending_reverifies_and_publishes(tmp_path):
    path = tmp_path / "restart_stale.db"
    db = _open_corpus(path)
    assert _build(db).built
    assert _verify(db).verified
    db.close()

    # Simulate an interrupted publication: the shadow exists and the legacy index
    # is still present, but the state was left at publish_pending.
    reopened = Database(str(path))
    assert LEGACY in _index_names(reopened) and SHADOW in _index_names(reopened)
    publish = _publish(reopened)
    assert publish.published and not publish.no_op
    assert publish.dropped == (LEGACY,)
    assert _state(reopened) == "complete"
    # Re-verification is also allowed from a stale publish_pending.
    reopened.close()


def test_restart_with_verified_shadow_index_present(tmp_path):
    path = tmp_path / "restart_shadow.db"
    db = _open_corpus(path)
    assert _build(db).built
    db.close()

    reopened = Database(str(path))
    # Verification re-enters from index_building and proves the adopted shadow.
    verify = _verify(reopened)
    assert verify.verified and verify.index_name == SHADOW
    assert _state(reopened) == "publish_pending"
    publish = _publish(reopened)
    assert publish.state == "complete"
    reopened.close()


def test_restart_with_already_correct_legacy_index(tmp_path):
    path = tmp_path / "restart_legacy.db"
    db = _open_corpus(path)
    _make_legacy_covering(db)
    db.close()

    reopened = Database(str(path))
    build = _build(reopened)
    assert build.adopted and build.index_name == LEGACY
    verify = _verify(reopened)
    assert verify.verified and verify.index_name == LEGACY
    publish = _publish(reopened)
    assert publish.published and publish.no_op
    assert _state(reopened) == "complete"
    assert LEGACY in _index_names(reopened) and SHADOW not in _index_names(reopened)
    reopened.close()


# --------------------------------------------------------------------------- #
# 6. Shared-connection schema-cache visibility
# --------------------------------------------------------------------------- #

def test_publication_visible_to_a_fresh_read_connection(tmp_path):
    db = _open_corpus(tmp_path / "fresh_read.db")
    assert _build(db).built
    assert _verify(db).verified
    assert _publish(db).published

    with db.read_connection() as connection:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        # A brand-new handle also sees the covering index in the catalog and can
        # use it for an Explorer query.
        assert LEGACY not in names and SHADOW in names
        summary = ExplorerRepository(db).position_summary(
            position_key(chess.variant.AtomicBoard()), connection=connection
        )
        assert summary.matched_games == 2
    db.close()


def test_publication_visible_to_the_shared_connection(tmp_path):
    """The shared GUI handle must observe the published catalog, not a stale one.

    The publication DDL runs on a worker connection. The shared handle was never
    inside an open transaction, so its next statement observes the updated schema
    cookie; no manual refresh or handle replacement is required.
    """
    db = _open_corpus(tmp_path / "shared_read.db")
    assert _build(db).built
    assert _verify(db).verified
    assert _publish(db).published

    names = {
        row[0]
        for row in db.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        )
    }
    assert LEGACY not in names, "the shared handle still sees the dropped legacy index"
    assert SHADOW in names

    # ...and the shared handle can actually use the published covering index.
    summary = ExplorerRepository(db).position_summary(
        position_key(chess.variant.AtomicBoard()), connection=db.connection
    )
    assert summary.matched_games == 2
    db.close()


# --------------------------------------------------------------------------- #
# 7. No production activation
# --------------------------------------------------------------------------- #

def test_verify_and_publish_are_not_wired_into_migrate(tmp_path):
    assert MIGRATION_UPGRADE_ENABLED is False
    db = Database(str(tmp_path / "no_activation.db"), _allow_unprotected_upgrade=True)
    statements: list[str] = []
    db.connection.set_trace_callback(statements.append)
    db.migrate()
    db.connection.set_trace_callback(None)

    joined = "\n".join(statements).upper()
    assert "EXPLORER_POSITION_KEY_V12" not in joined
    # A fresh install stops at schema_ready; nothing builds, verifies or publishes.
    assert _state(db) == "schema_ready"
    assert SHADOW not in _index_names(db)
    db.close()
