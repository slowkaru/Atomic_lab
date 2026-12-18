"""Tests for the frozen-build storage self-test (Phase 9).

The self-test is the packaged executable's own proof that the storage layer
(mutex, backup, verification, restoration, disk admission, recovery) still works
once frozen by PyInstaller. These tests exercise the same code path in the
development environment, on a throwaway database in a temporary directory.
"""

from __future__ import annotations

import json

from atomic_lab.storage import backup as backup_store
from atomic_lab.storage.database import Database
from atomic_lab.storage.self_test import run_storage_self_test


_EXPECTED_CHECKS = (
    "migrations-disabled",
    "open-and-migrate",
    "cross-process-mutex",
    "disk-space-admission",
    "verified-backup-created",
    "backup-verified",
    "restore-reopens-connection",
    "missing-backup-dir",
    "restart-recovers-interrupted-run",
)


def test_storage_self_test_passes_on_a_throwaway_database(tmp_path) -> None:
    report_path = tmp_path / "report.json"

    exit_code = run_storage_self_test(report_path)

    assert exit_code == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert report["schema_version"] == 13
    # Production migration activation must be reported as still disabled.
    assert report["migration_upgrade_enabled"] is False


def test_storage_self_test_reports_every_check_as_passed(tmp_path) -> None:
    report_path = tmp_path / "report.json"

    assert run_storage_self_test(report_path) == 0

    report = json.loads(report_path.read_text(encoding="utf-8"))
    names = [check["name"] for check in report["checks"]]
    assert names == list(_EXPECTED_CHECKS)
    assert all(check["passed"] for check in report["checks"])


def test_storage_self_test_works_without_a_report_path(tmp_path) -> None:
    # A bare ``--self-test`` passes no path; the function must still return 0.
    assert run_storage_self_test(None) == 0


def test_storage_self_test_fails_when_a_check_fails(tmp_path, monkeypatch) -> None:
    report_path = tmp_path / "report.json"

    def boom(self, *args, **kwargs):
        raise backup_store.BackupError("simulated packaged backup failure")

    monkeypatch.setattr(Database, "create_maintenance_backup", boom)

    exit_code = run_storage_self_test(report_path)

    assert exit_code == 2
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is False
    by_name = {check["name"]: check for check in report["checks"]}
    assert by_name["verified-backup-created"]["passed"] is False
    # The failure is surfaced as a controlled message, never a raw traceback.
    assert "Traceback" not in by_name["verified-backup-created"]["detail"]


def test_storage_self_test_never_touches_a_production_database(tmp_path, monkeypatch) -> None:
    # Point the default database location at a poisoned path and confirm the
    # self-test still only operates inside its own temporary directory.
    sentinel = tmp_path / "production.db"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    assert run_storage_self_test(None) == 0
    assert not sentinel.exists()
