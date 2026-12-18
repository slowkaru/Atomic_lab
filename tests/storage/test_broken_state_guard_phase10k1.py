"""Phase 10K.1 / ALPHA-10K-02: broken-state guard on public shared reads.

While the shared handle is marked unusable (``_shared_connection_broken``), every
public read that uses the shared connection must *fail closed* - raise
:class:`SharedConnectionUnusable` - instead of silently returning a value read off
an unsafe handle or disguising an unusable database as an ordinary empty result
(``None`` / ``False``).

The explicit, caller-supplied *independent* worker connections must remain
unaffected: a worker inspecting the database through its own handle is not using
the shared connection and is never gated by the shared marker.

All databases are disposable ``tmp_path`` files; migration stays disabled and the
schema version is unchanged.
"""

from __future__ import annotations

import sqlite3

import pytest

from atomic_lab.storage.database import (
    SCHEMA_VERSION,
    Database,
    SharedConnectionUnusable,
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _migrated(tmp_path, name: str) -> Database:
    database = Database(str(tmp_path / name))
    database.migrate()
    return database


def _worker_connection(database: Database) -> sqlite3.Connection:
    connection = sqlite3.connect(str(database.path))
    connection.row_factory = sqlite3.Row
    return connection


# --------------------------------------------------------------------------- #
# 1. Healthy baseline (no guard regression on a usable handle)
# --------------------------------------------------------------------------- #

def test_public_reads_work_on_a_healthy_handle(tmp_path) -> None:
    database = _migrated(tmp_path, "healthy.db")
    assert database.schema_version() == SCHEMA_VERSION
    assert database.migration_state() == "schema_ready"
    assert database.coverage_reconciliation_owns_cursor() is False
    assert isinstance(database.coverage_reconciliation_needed(), bool)
    # No covering index has been built yet in this fresh database.
    assert database.matching_explorer_covering_index() is None
    database.close()


# --------------------------------------------------------------------------- #
# 2. schema_version()
# --------------------------------------------------------------------------- #

def test_schema_version_fails_closed_when_broken(tmp_path) -> None:
    database = _migrated(tmp_path, "schema-version.db")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        database.schema_version()
    database.close()


# --------------------------------------------------------------------------- #
# 3. migration_state() raises instead of disguising an unusable database as None
# --------------------------------------------------------------------------- #

def test_migration_state_raises_when_broken(tmp_path) -> None:
    database = _migrated(tmp_path, "migration-state.db")
    database._shared_connection_broken = True
    # Must raise, never silently return ``None`` (which would disguise an
    # unusable database as "no state to report").
    with pytest.raises(SharedConnectionUnusable):
        database.migration_state()
    database.close()


# --------------------------------------------------------------------------- #
# 4. coverage_reconciliation_owns_cursor()
# --------------------------------------------------------------------------- #

def test_coverage_reconciliation_owns_cursor_fails_closed_when_broken(tmp_path) -> None:
    database = _migrated(tmp_path, "owns-cursor.db")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        database.coverage_reconciliation_owns_cursor()
    database.close()


def test_coverage_reconciliation_owns_cursor_worker_connection_unaffected(
    tmp_path,
) -> None:
    database = _migrated(tmp_path, "owns-cursor-worker.db")
    database._shared_connection_broken = True
    worker = _worker_connection(database)
    try:
        # An explicit worker-owned handle is inspected as-is and is never gated
        # by the shared marker.
        assert database.coverage_reconciliation_owns_cursor(worker) is False
    finally:
        worker.close()
        database.close()


# --------------------------------------------------------------------------- #
# 5. coverage_reconciliation_needed()
# --------------------------------------------------------------------------- #

def test_coverage_reconciliation_needed_fails_closed_when_broken(tmp_path) -> None:
    database = _migrated(tmp_path, "reconcile-needed.db")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        database.coverage_reconciliation_needed()
    database.close()


# --------------------------------------------------------------------------- #
# 6. matching_explorer_covering_index()
# --------------------------------------------------------------------------- #

def test_matching_explorer_covering_index_fails_closed_when_broken(tmp_path) -> None:
    database = _migrated(tmp_path, "matching-index.db")
    database._shared_connection_broken = True
    with pytest.raises(SharedConnectionUnusable):
        database.matching_explorer_covering_index()
    database.close()


def test_matching_explorer_covering_index_worker_connection_unaffected(tmp_path) -> None:
    database = _migrated(tmp_path, "matching-index-worker.db")
    database._shared_connection_broken = True
    worker = _worker_connection(database)
    try:
        # Explicitly unaffected: returns a value (``None`` here) rather than
        # raising, exactly as it does on a healthy database.
        assert database.matching_explorer_covering_index(worker) is None
    finally:
        worker.close()
        database.close()
