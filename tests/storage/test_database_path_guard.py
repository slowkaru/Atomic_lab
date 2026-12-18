from __future__ import annotations

import os
from pathlib import Path

import pytest

from atomic_lab.storage.database import Database


def test_expected_database_path_guard_allows_normalized_matching_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    database_path = tmp_path / "private" / "atomic-lab.db"
    expected = str(database_path).replace("\\", "/")
    if os.name == "nt":
        expected = expected.swapcase()
    monkeypatch.setenv("ATOMIC_LAB_EXPECTED_DB_PATH", expected)
    caplog.set_level("INFO", logger="atomic_lab.storage.database")

    database = Database(database_path)
    try:
        assert database.path == database_path
        assert database_path.exists()
        assert "Resolved database path" in caplog.text
        assert os.path.normcase(str(database_path.resolve())) in caplog.text
    finally:
        database.close()


def test_expected_database_path_guard_fails_before_creating_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actual = tmp_path / "wrong" / "atomic-lab.db"
    expected = tmp_path / "private" / "atomic-lab.db"
    monkeypatch.setenv("ATOMIC_LAB_EXPECTED_DB_PATH", str(expected))

    with pytest.raises(ValueError, match="database path guard rejected"):
        Database(actual)

    assert not actual.parent.exists()
    assert not actual.exists()


def test_database_resolution_is_unchanged_when_guard_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ATOMIC_LAB_EXPECTED_DB_PATH", raising=False)
    database_path = tmp_path / "ordinary.db"

    database = Database(database_path)
    try:
        assert database.path == database_path
        assert database_path.exists()
    finally:
        database.close()
