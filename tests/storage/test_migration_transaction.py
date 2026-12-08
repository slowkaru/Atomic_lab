from __future__ import annotations

import ast
import inspect

import pytest

from atomic_lab.storage import database as database_module
from atomic_lab.storage.database import SCHEMA_VERSION, Database


def _table_names(db: Database) -> set[str]:
    rows = db.connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row[0] for row in rows}


def _index_names(db: Database) -> set[str]:
    rows = db.connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    return {row[0] for row in rows}


def _columns(db: Database, table: str) -> set[str]:
    return {row[1] for row in db.connection.execute(f"PRAGMA table_info({table})").fetchall()}


def _index_key_columns(db: Database, name: str) -> list[str]:
    return [
        row[2]
        for row in db.connection.execute(f"PRAGMA index_xinfo({name})")
        if row[5] == 1
    ]


def _record_index_ddl(db: Database) -> list[str]:
    """Run :meth:`Database.migrate` and return every INDEX statement it issued."""
    statements: list[str] = []
    db.connection.set_trace_callback(statements.append)
    try:
        db.migrate()
    finally:
        db.connection.set_trace_callback(None)
    return [text for text in statements if "INDEX" in text.upper()]


def _step_attribute(version: int) -> str:
    return "_migrate_base" if version == 1 else f"_migrate_v{version}"


def test_fresh_database_reaches_current_version(tmp_path):
    db = Database(str(tmp_path / "fresh.db"))
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    tables = _table_names(db)
    assert {
        "games",
        "move_analyses",
        "quizzes",
        "settings",
        "import_jobs",
        "imported_games",
        "explorer_positions",
        "explorer_index_state",
        "game_players",
        "migration_maintenance",
        "migration_bootstrap",
    } <= tables
    assert "idx_explorer_position_key" in _index_names(db)
    assert "idx_imported_games_analyzed_game_id" in _index_names(db)
    db.close()


def test_migration_is_idempotent(tmp_path):
    db = Database(str(tmp_path / "idempotent.db"))
    db.migrate()
    db.migrate()
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    db.close()


def test_base_schema_runs_unconditionally_when_version_is_current(tmp_path):
    """Base schema must not be gated by user_version.

    The historical base ``executescript`` ran on every startup, so a database
    that reports a current user_version but is missing a base object still gets
    it created (``tests/storage/test_lichess.py`` relies on this for legacy v1
    databases).
    """
    db = Database(str(tmp_path / "base_unconditional.db"))
    db.migrate()
    db.connection.execute("DROP TABLE explanation_cache")
    db.migrate()
    assert "explanation_cache" in _table_names(db)
    assert db.schema_version() == SCHEMA_VERSION
    db.close()


def test_covering_index_columns_after_migration(tmp_path):
    db = Database(str(tmp_path / "covering.db"))
    db.migrate()
    columns = [
        row[2]
        for row in db.connection.execute("PRAGMA index_xinfo(idx_explorer_position_key)")
        if row[5] == 1
    ]
    # v8 creates the base, game-ordered index. The covering index is built off
    # the startup path as a shadow index (Phase 4), so ``migrate`` deliberately
    # does not build it synchronously and never creates it here.
    assert columns == ["position_key", "first_occurrence", "game_id"]
    assert "idx_explorer_position_key_v12" not in _index_names(db)
    db.close()


def test_newer_schema_version_is_rejected(tmp_path):
    db = Database(str(tmp_path / "newer.db"))
    db.connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError):
        db.migrate()
    db.close()


@pytest.mark.parametrize("failed_version", list(range(1, SCHEMA_VERSION + 1)))
def test_partial_migration_rolls_back_only_failed_step_and_resumes(tmp_path, failed_version):
    """Every step boundary is restart-safe: the failing step rolls back alone."""
    db = Database(str(tmp_path / f"partial_{failed_version}.db"))
    attribute = _step_attribute(failed_version)
    original = getattr(db, attribute)

    def broken(*args, **kwargs):
        raise RuntimeError(f"injected failure at version {failed_version}")

    setattr(db, attribute, broken)
    with pytest.raises(RuntimeError):
        db.migrate()

    # The base schema is version 1: a failure at version 1 rolls the whole base
    # transaction back and leaves 0, while failures at 2..13 leave the previous
    # step's marker.
    expected = 0 if failed_version == 1 else failed_version - 1
    assert db.schema_version() == expected
    assert not db.connection.in_transaction

    setattr(db, attribute, original)
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    db.close()


def test_v6_failure_rolls_back_its_ddl_only(tmp_path):
    db = Database(str(tmp_path / "v6.db"))
    original = db._migrate_v6

    def broken_v6():
        db.connection.execute("ALTER TABLE move_analyses ADD COLUMN sentinel_col TEXT")
        raise RuntimeError("injected failure in v6")

    db._migrate_v6 = broken_v6
    with pytest.raises(RuntimeError):
        db.migrate()

    assert db.schema_version() == 5
    # The failed step's ALTER was rolled back...
    assert "sentinel_col" not in _columns(db, "move_analyses")
    # ...while earlier committed steps survive.
    assert {"games", "import_jobs", "game_players"} <= _table_names(db)

    db._migrate_v6 = original
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION
    assert "player_username" in _columns(db, "move_analyses")
    db.close()


def test_v11_step_does_not_rebuild_the_explorer_index(tmp_path):
    """The v10 -> v11 upgrade must not drop/recreate the Explorer index.

    The old v11 step rewrote ``idx_explorer_position_key`` synchronously on the
    startup path. It is now a no-op: the legacy index survives unchanged and the
    covering index is deferred to the shadow build.
    """
    db = Database(str(tmp_path / "v11_keep.db"), _allow_unprotected_upgrade=True)
    db.migrate()
    baseline = _index_key_columns(db, "idx_explorer_position_key")
    db.connection.execute("PRAGMA user_version = 10")

    index_ddl = _record_index_ddl(db)

    assert db.schema_version() == SCHEMA_VERSION
    # Nothing rebuilt or dropped the Explorer index during the upgrade.
    assert not any(
        "EXPLORER_POSITION_KEY" in text.upper() for text in index_ddl
    ), index_ddl
    assert _index_key_columns(db, "idx_explorer_position_key") == baseline
    assert "idx_explorer_position_key_v12" not in _index_names(db)
    db.close()


def test_v12_step_does_not_rebuild_the_explorer_index(tmp_path):
    """The v11 -> v12 upgrade must not build the covering index synchronously."""
    db = Database(str(tmp_path / "v12_keep.db"), _allow_unprotected_upgrade=True)
    db.migrate()
    baseline = _index_key_columns(db, "idx_explorer_position_key")
    db.connection.execute("PRAGMA user_version = 11")

    index_ddl = _record_index_ddl(db)

    assert db.schema_version() == SCHEMA_VERSION
    assert not any(
        "EXPLORER_POSITION_KEY" in text.upper() for text in index_ddl
    ), index_ddl
    assert _index_key_columns(db, "idx_explorer_position_key") == baseline
    assert "idx_explorer_position_key_v12" not in _index_names(db)
    db.close()


def test_top_level_explicit_transaction_rolls_back_on_error(tmp_path):
    db = Database(str(tmp_path / "rollback.db"))
    with pytest.raises(RuntimeError):
        with db._explicit_transaction():
            db.connection.execute("CREATE TABLE rollback_t (x INTEGER)")
            raise RuntimeError("boom")
    assert "rollback_t" not in _table_names(db)
    assert not db.connection.in_transaction
    db.close()


def test_nested_explicit_transaction_uses_savepoint(tmp_path):
    db = Database(str(tmp_path / "nested.db"))
    with db._explicit_transaction():
        db.connection.execute("CREATE TABLE outer_t (x INTEGER)")
        with db._explicit_transaction():
            db.connection.execute("CREATE TABLE inner_t (x INTEGER)")
    assert {"outer_t", "inner_t"} <= _table_names(db)
    assert not db.connection.in_transaction
    db.close()


def test_nested_rollback_keeps_outer_work(tmp_path):
    db = Database(str(tmp_path / "nested_rollback.db"))
    with db._explicit_transaction():
        db.connection.execute("CREATE TABLE keep_t (x INTEGER)")
        with pytest.raises(RuntimeError):
            with db._explicit_transaction():
                db.connection.execute("CREATE TABLE drop_t (x INTEGER)")
                raise RuntimeError("boom")
    tables = _table_names(db)
    assert "keep_t" in tables
    assert "drop_t" not in tables
    assert not db.connection.in_transaction
    db.close()


def test_migration_module_does_not_call_executescript():
    tree = ast.parse(inspect.getsource(database_module))
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "executescript" not in called
