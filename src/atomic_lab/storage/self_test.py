"""Frozen-build storage self-test (Phase 9).

The storage reliability work (Phases 5-8) is proven by the test suite in the
Python development environment. That does not prove the *packaged* Windows
executable behaves the same way: PyInstaller changes the interpreter, the
on-disk layout and the availability of native libraries, and a missing bundled
module is only observable at run time. In particular the cross-process database
mutex uses ``ctypes`` against ``kernel32`` and the storage layer relies on
SQLite's Online Backup API, neither of which the source test run exercises from
inside a frozen process.

This module runs a small, self-contained storage exercise *inside* the frozen
process so a build can prove - on the machine that will ship - that the real
storage layer still works end to end. It is invoked by the packaged executable
(``AtomicLab.exe --self-test=<report.json>``) and by the Windows build script.

It is deliberately independent of Qt (no window is created), operates only on a
throwaway database inside a temporary directory, and never touches the user's
production database.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from atomic_lab.storage import backup as backup_store
from atomic_lab.storage.database import (
    MIGRATION_UPGRADE_ENABLED,
    SCHEMA_VERSION,
    Database,
)
from atomic_lab.storage.process_lock import DatabaseProcessLock
from atomic_lab.storage.repositories import SettingsRepository


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one self-test check."""

    name: str
    passed: bool
    detail: str


def _emit(line: str) -> None:
    """Best-effort console output.

    A windowed (``console=False``) frozen build may have no stdout at all, so a
    write is never allowed to fail the self-test; the machine-readable report
    file is the authoritative output.
    """
    stream = sys.stdout
    if stream is None:
        return
    try:
        stream.write(line + "\n")
        stream.flush()
    except Exception:  # pragma: no cover - no console in a windowed build
        pass


def _write_report(report_path: str | os.PathLike[str] | None, results, ok: bool) -> None:
    if not report_path:
        return
    payload = {
        "ok": ok,
        "schema_version": SCHEMA_VERSION,
        "migration_upgrade_enabled": MIGRATION_UPGRADE_ENABLED,
        "checks": [asdict(result) for result in results],
    }
    try:
        path = Path(report_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    except OSError as exc:  # pragma: no cover - report path is caller-supplied
        _emit(f"could not write self-test report: {exc}")


def run_storage_self_test(report_path: "str | os.PathLike[str] | None" = None) -> int:
    """Exercise the packaged storage layer and return a process exit code.

    Returns ``0`` when every check passed and ``2`` when any check failed, so a
    build script can gate on the exit code. A JSON report is written to
    ``report_path`` when one is given.
    """
    results: list[CheckResult] = []

    def record(name: str, fn: Callable[[], str | None]) -> None:
        try:
            detail = fn()
        except BaseException as exc:  # noqa: BLE001 - a check failure is data, not a crash
            results.append(CheckResult(name, False, f"{type(exc).__name__}: {exc}"))
            _emit(f"FAIL  {name}: {type(exc).__name__}: {exc}")
        else:
            results.append(CheckResult(name, True, str(detail or "")))
            _emit(f"PASS  {name}: {detail or ''}")

    workdir = Path(tempfile.mkdtemp(prefix="atomic-lab-self-test-"))
    database_path = workdir / "self-test.db"
    context: dict[str, object] = {
        "db": None,
        "backup": None,
        "marker": "self.test.marker",
    }

    # -- production-migration guard ---------------------------------------- #
    def migrations_stay_disabled() -> str:
        assert MIGRATION_UPGRADE_ENABLED is False, (
            "production migration activation must remain disabled in a shipped build"
        )
        assert SCHEMA_VERSION == 13, f"unexpected schema version {SCHEMA_VERSION}"
        return f"schema v{SCHEMA_VERSION}, upgrade disabled"

    # -- open + migrate ---------------------------------------------------- #
    def open_and_migrate() -> str:
        database = Database(database_path)
        database.migrate()
        assert database.schema_compatibility_ready(), "schema not ready after migrate"
        context["db"] = database
        state = database.migration_state()
        assert state is not None, "no maintenance state after migrate"
        return f"state={state}"

    # -- cross-process named mutex (Windows kernel object) ----------------- #
    def mutex_is_cross_process() -> str:
        lock = DatabaseProcessLock(database_path)
        try:
            assert lock.cross_process, (
                "the database mutex is not cross-process; a frozen Windows build "
                "must use the named kernel mutex"
            )
            assert lock.name.startswith("Local\\AtomicLab-"), lock.name
            with lock.hold(timeout=5.0):
                assert lock.is_owned_by_current_thread(), "lock not owned after acquire"
                other = DatabaseProcessLock(database_path)
                try:
                    gate: dict[str, object] = {}

                    def attempt() -> None:
                        gate["result"] = other.try_acquire()

                    worker = threading.Thread(target=attempt, name="self-test-mutex")
                    worker.start()
                    worker.join(5.0)
                    assert not worker.is_alive(), "contending acquisition hung"
                    result = gate.get("result")
                    assert result is not None, "contending acquisition produced no result"
                    assert result.acquired is False, (
                        "a second owner acquired the mutex while it was held; the "
                        "named kernel object is not enforcing mutual exclusion"
                    )
                    # Once released, the contending handle can take it.
                    with other.hold(timeout=5.0):
                        pass
                finally:
                    other.close()
            assert not lock.is_owned_by_current_thread(), "lock still owned after release"
            return f"name={lock.name}"
        finally:
            lock.close()

    # -- disk-space admission --------------------------------------------- #
    def disk_admission() -> str:
        database = context["db"]
        assert isinstance(database, Database)
        required = backup_store.require_free_space(workdir, 4096, operation="self-test")
        assert required == 4096, f"unexpected admission result {required}"
        admitted = database.check_maintenance_admission("self-test", explorer_rows=0)
        assert admitted >= 0
        try:
            backup_store.require_free_space(workdir, 10 ** 18, operation="self-test")
        except backup_store.BackupError:
            pass
        else:
            raise AssertionError("an impossible disk-space request was not refused")
        return f"admitted={admitted}"

    # -- verified backup creation ----------------------------------------- #
    def create_verified_backup() -> str:
        database = context["db"]
        assert isinstance(database, Database)
        SettingsRepository(database).set(context["marker"], "original")
        metadata = database.create_maintenance_backup(operation="self-test")
        assert metadata is not None, "no backup was produced for a non-empty database"
        assert metadata.verified, "backup was not marked verified"
        path = Path(metadata.path)
        assert path.exists(), f"backup file missing: {path}"
        listed = database.list_maintenance_backups()
        assert path in listed, "newly created backup is not listed as verified"
        context["backup"] = path
        return f"{path.name} ({metadata.size_bytes} bytes)"

    # -- independent backup verification ---------------------------------- #
    def verify_backup() -> str:
        backup = context["backup"]
        assert backup is not None, "no backup to verify"
        report = backup_store.verify_backup(
            backup,
            expected_schema_version=SCHEMA_VERSION,
            quick_check=True,
            integrity_check=True,
        )
        assert report.quick_check == "ok", report.quick_check
        assert report.integrity_check == "ok", report.integrity_check
        return f"integrity={report.integrity_check} schema=v{report.schema_version}"

    # -- restoration reopens the shared connection ------------------------ #
    def restore_reopens_connection() -> str:
        database = context["db"]
        backup = context["backup"]
        assert isinstance(database, Database) and backup is not None
        repository = SettingsRepository(database)
        repository.set(context["marker"], "changed")
        assert repository.get(context["marker"]) == "changed"
        metadata = database.restore_from_backup(backup)
        assert metadata.verified, "restored database was not re-verified"
        # The shared handle must have been reopened against the restored file.
        restored = repository.get(context["marker"])
        assert restored == "original", f"restored value was {restored!r}, expected 'original'"
        # And a fresh write on the reopened connection must succeed.
        repository.set(context["marker"], "after-restore")
        assert repository.get(context["marker"]) == "after-restore"
        return "data restored and connection reopened"

    # -- missing / inaccessible backup directory --------------------------- #
    def missing_backups_rejected() -> str:
        database = context["db"]
        assert isinstance(database, Database)
        assert backup_store.list_verified_backups(workdir / "no-such-dir") == []
        assert backup_store.read_backup_metadata(workdir / "no-such.db") is None
        try:
            database.restore_from_backup(workdir / "no-such.db")
        except backup_store.BackupError:
            pass
        else:
            raise AssertionError("restoring a missing backup was not refused")
        return "missing backup directory handled safely"

    # -- restart after recovery -------------------------------------------- #
    def restart_recovers_interrupted_run() -> str:
        database = context["db"]
        assert isinstance(database, Database)
        # Simulate a process that died mid-build: a running state plus a non-NULL
        # owner marker (a clean release always clears the marker).
        with database.transaction() as connection:
            connection.execute(
                "UPDATE migration_maintenance SET state = 'index_building', owner = ? "
                "WHERE id = 1",
                ("pid=0;run=self-test",),
            )
        database.close()
        # "Restart": reopen the same file in a fresh Database instance.
        restarted = Database(database_path)
        context["db"] = restarted
        try:
            restarted.migrate()
            restarted.create_maintenance_backup(operation="self-test-restart")
            state = restarted.migration_state()
            assert state == "index_pending", (
                f"interrupted maintenance was not recovered on restart (state={state!r})"
            )
            return f"recovered interrupted state to {state!r}"
        finally:
            restarted.close()

    try:
        record("migrations-disabled", migrations_stay_disabled)
        record("open-and-migrate", open_and_migrate)
        record("cross-process-mutex", mutex_is_cross_process)
        record("disk-space-admission", disk_admission)
        record("verified-backup-created", create_verified_backup)
        record("backup-verified", verify_backup)
        record("restore-reopens-connection", restore_reopens_connection)
        record("missing-backup-dir", missing_backups_rejected)
        record("restart-recovers-interrupted-run", restart_recovers_interrupted_run)
    finally:
        live_database = context.get("db")
        if isinstance(live_database, Database):
            try:
                live_database.close()
            except Exception:  # pragma: no cover - best effort cleanup
                pass
        shutil.rmtree(workdir, ignore_errors=True)

    ok = all(result.passed for result in results)
    _emit("self-test: " + ("PASSED" if ok else "FAILED"))
    _write_report(report_path, results, ok)
    return 0 if ok else 2
