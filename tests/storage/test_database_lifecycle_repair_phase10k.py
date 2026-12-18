"""Regression coverage for the repaired Phase 10K database lifecycle."""

from __future__ import annotations

import ast
import importlib
import sqlite3
import threading
from pathlib import Path

import pytest

from atomic_lab.storage import backup as backup_store
from atomic_lab.storage import database as database_module
from atomic_lab.storage.database import (
    Database,
    SharedConnectionUnusable,
    SharedReadersBusy,
)


def _migrated(tmp_path, name: str = "lifecycle.db") -> Database:
    database = Database(str(tmp_path / name))
    database.migrate()
    return database


class _ControlledConnection:
    def __init__(
        self,
        connection,
        *,
        close_started: threading.Event | None = None,
        allow_close: threading.Event | None = None,
        close_error: BaseException | None = None,
        setup_error: str | None = None,
    ) -> None:
        self.connection = connection
        self.close_started = close_started
        self.allow_close = allow_close
        self.close_error = close_error
        self.setup_error = setup_error
        self.closed = False

    @property
    def row_factory(self):
        return self.connection.row_factory

    @row_factory.setter
    def row_factory(self, value):
        self.connection.row_factory = value

    def execute(self, sql, *args, **kwargs):
        if self.setup_error is not None and self.setup_error in sql:
            raise RuntimeError(f"injected setup failure: {self.setup_error}")
        return self.connection.execute(sql, *args, **kwargs)

    def close(self):
        if self.close_started is not None:
            self.close_started.set()
        if self.allow_close is not None and not self.allow_close.wait(5.0):
            raise TimeoutError("test did not release the controlled close")
        if self.close_error is not None:
            raise self.close_error
        self.closed = True
        self.connection.close()

    def __getattr__(self, name):
        return getattr(self.connection, name)


class _BlockingRecoveryConnection(_ControlledConnection):
    def __init__(self, connection, entered, release):
        super().__init__(connection)
        self.entered = entered
        self.release = release
        self.block_once = True

    def execute(self, sql, *args, **kwargs):
        if "SELECT state, owner" in sql and self.block_once:
            self.block_once = False
            self.entered.set()
            if not self.release.wait(5.0):
                raise TimeoutError("test did not release the recovery read")
        return self.connection.execute(sql, *args, **kwargs)


def test_database_module_source_parses() -> None:
    source = Path(database_module.__file__).read_text(encoding="utf-8")
    ast.parse(source)


def test_database_module_imports() -> None:
    assert importlib.import_module("atomic_lab.storage.database") is database_module


def test_successful_reader_drain_keeps_admission_closed(tmp_path) -> None:
    database = _migrated(tmp_path)
    try:
        database._drain_shared_readers(timeout=0.1)

        assert database._readers_draining is True
        with pytest.raises(SharedReadersBusy):
            with database.shared_read():
                pytest.fail("reader entered after a successful drain")
    finally:
        with database._readers_lock:
            database._readers_draining = False
        database.close(timeout=0.1)


def test_reader_admission_and_registration_are_atomic(tmp_path) -> None:
    database = _migrated(tmp_path)
    attempted = threading.Event()
    errors: list[BaseException] = []

    def read() -> None:
        attempted.set()
        try:
            with database.shared_read():
                pytest.fail("reader entered after the gate closed")
        except BaseException as exc:
            errors.append(exc)

    try:
        with database._readers_lock:
            thread = threading.Thread(target=read)
            thread.start()
            assert attempted.wait(5.0), "reader did not attempt admission"
            database._readers_draining = True
            database._readers_lock.notify_all()

        thread.join(5.0)
        assert not thread.is_alive(), "reader admission thread did not finish"
        assert len(errors) == 1
        assert isinstance(errors[0], SharedReadersBusy)
        assert database._active_readers == 0
    finally:
        with database._readers_lock:
            database._readers_draining = False
        database.close(timeout=0.1)


def test_close_rejects_each_reader_entry_during_physical_close(tmp_path) -> None:
    database = _migrated(tmp_path)
    close_started = threading.Event()
    allow_close = threading.Event()
    original_connection = database._connection
    database._connection = _ControlledConnection(
        original_connection,
        close_started=close_started,
        allow_close=allow_close,
    )
    errors: list[BaseException] = []

    def close_database() -> None:
        try:
            database.close(timeout=1.0)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=close_database)
    thread.start()
    try:
        assert close_started.wait(5.0), "physical close did not begin"
        assert database._readers_draining is True

        with pytest.raises(SharedReadersBusy):
            with database.shared_read():
                pytest.fail("shared reader entered during physical close")
        with pytest.raises(SharedReadersBusy):
            with database.read_connection():
                pytest.fail("independent read entered during physical close")
        with pytest.raises(SharedReadersBusy):
            with database.write_connection():
                pytest.fail("independent write entered during physical close")
    finally:
        allow_close.set()
        thread.join(5.0)
        assert not thread.is_alive(), "close thread did not finish"

    assert errors == []
    assert database._permanently_closed is True


def test_failed_physical_close_keeps_gate_closed_and_marks_unusable(tmp_path) -> None:
    database = _migrated(tmp_path)
    controlled = _ControlledConnection(
        database._connection,
        close_error=OSError("injected physical close failure"),
    )
    database._connection = controlled

    try:
        with pytest.raises(OSError, match="injected physical close failure"):
            database.close(timeout=0.1)

        assert database._readers_draining is True
        assert database.shared_connection_broken is True
        with pytest.raises(SharedConnectionUnusable):
            with database.shared_read():
                pytest.fail("reader entered after uncertain physical close")
    finally:
        controlled.close_error = None
        database.close(timeout=0.1)


def test_close_uses_configured_timeout_when_omitted(tmp_path, monkeypatch) -> None:
    database = _migrated(tmp_path)
    monkeypatch.setattr(database_module, "SHARED_READER_DRAIN_TIMEOUT", 0.37)
    observed: dict[str, float | None] = {}

    def timed_out(predicate, timeout=None):
        observed["timeout"] = timeout
        return False

    monkeypatch.setattr(database._readers_lock, "wait_for", timed_out)
    with database._readers_lock:
        database._active_readers = 1

    try:
        with pytest.raises(SharedReadersBusy):
            database.close()
        assert observed["timeout"] == 0.37
    finally:
        monkeypatch.undo()
        with database._readers_lock:
            database._active_readers = 0
            database._readers_draining = False
        database.close(timeout=0.1)


def test_permanent_close_rejects_shared_and_independent_connections(tmp_path) -> None:
    database = _migrated(tmp_path)
    database.close(timeout=0.1)

    assert database._permanently_closed is True
    with pytest.raises(SharedConnectionUnusable):
        with database.shared_read():
            pytest.fail("shared reader entered after permanent close")
    with pytest.raises(SharedConnectionUnusable):
        with database.read_connection():
            pytest.fail("independent reader entered after permanent close")
    with pytest.raises(SharedConnectionUnusable):
        with database.write_connection():
            pytest.fail("independent writer entered after permanent close")
    with pytest.raises(SharedConnectionUnusable):
        _ = database.connection

    database.close(timeout=0.1)


def test_recovery_read_registers_but_only_bypasses_broken_state(tmp_path) -> None:
    database = _migrated(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    database._connection = _BlockingRecoveryConnection(
        database._connection,
        entered,
        release,
    )
    database._shared_connection_broken = True
    result: list[tuple[str, str | None]] = []
    errors: list[BaseException] = []

    def recover() -> None:
        try:
            result.append(database._read_migration_state_and_owner())
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=recover)
    thread.start()
    try:
        assert entered.wait(5.0), "recovery read did not execute"
        assert database._active_readers == 1
        with database._readers_lock:
            database._readers_draining = True
        with pytest.raises(SharedReadersBusy):
            database._read_migration_state_and_owner()
    finally:
        release.set()
        thread.join(5.0)
        assert not thread.is_alive(), "recovery read did not finish"
        with database._readers_lock:
            database._readers_draining = False
        database._shared_connection_broken = False
        database.close(timeout=0.1)

    assert errors == []
    assert result and result[0][0] == "schema_ready"
    assert database._active_readers == 0


def test_independent_reader_registration_covers_open_and_context(tmp_path, monkeypatch) -> None:
    database = _migrated(tmp_path)
    real_connect = database_module.sqlite3.connect
    connect_started = threading.Event()
    allow_connect = threading.Event()
    context_entered = threading.Event()
    allow_context_exit = threading.Event()
    close_done = threading.Event()
    errors: list[BaseException] = []

    def controlled_connect(*args, **kwargs):
        connect_started.set()
        if not allow_connect.wait(5.0):
            raise TimeoutError("test did not release connection open")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(database_module.sqlite3, "connect", controlled_connect)

    def read() -> None:
        try:
            with database.read_connection():
                context_entered.set()
                allow_context_exit.wait(5.0)
        except BaseException as exc:
            errors.append(exc)

    def close() -> None:
        try:
            database.close(timeout=3.0)
        except BaseException as exc:
            errors.append(exc)
        finally:
            close_done.set()

    reader = threading.Thread(target=read)
    reader.start()
    closer = None
    try:
        assert connect_started.wait(5.0), "independent connection did not start opening"
        assert database._active_readers == 1

        closer = threading.Thread(target=close)
        closer.start()
        assert database._readers_lock.wait_for(
            lambda: database._readers_draining,
            timeout=5.0,
        )
        assert not close_done.is_set()

        allow_connect.set()
        assert context_entered.wait(5.0), "reader context did not start"
        assert database._active_readers == 1
        assert not close_done.is_set()
        allow_context_exit.set()
        reader.join(5.0)
        closer.join(5.0)
        assert not reader.is_alive() and not closer.is_alive()
    finally:
        allow_connect.set()
        allow_context_exit.set()
        if closer is not None:
            closer.join(5.0)
        reader.join(5.0)
        monkeypatch.undo()

    assert errors == []
    assert close_done.is_set()


def test_independent_reader_lease_remains_until_handle_closes(
    tmp_path, monkeypatch
) -> None:
    database = _migrated(tmp_path)
    real_connect = database_module.sqlite3.connect
    controlled: list[_ControlledConnection] = []

    def controlled_connect(*args, **kwargs):
        connection = _ControlledConnection(
            real_connect(*args, **kwargs),
            close_error=OSError("injected independent close failure"),
        )
        controlled.append(connection)
        return connection

    monkeypatch.setattr(database_module.sqlite3, "connect", controlled_connect)
    try:
        with pytest.raises(OSError, match="injected independent close failure"):
            with database.read_connection():
                pass

        assert database._active_readers == 1
        assert controlled[0].closed is False
    finally:
        monkeypatch.undo()
        if controlled:
            controlled[0].close_error = None
            controlled[0].close()
            database._unregister_reader()
        database.close(timeout=0.1)


def test_reopen_keeps_gate_closed_until_initialized_handle_is_published(
    tmp_path, monkeypatch
) -> None:
    database = _migrated(tmp_path)
    publish_started = threading.Event()
    allow_publish = threading.Event()
    errors: list[BaseException] = []
    real_publish = Database._publish_shared_connection

    def controlled_publish(instance, connection):
        if instance is database:
            publish_started.set()
            if not allow_publish.wait(5.0):
                raise TimeoutError("test did not release connection publication")
        real_publish(instance, connection)

    monkeypatch.setattr(Database, "_publish_shared_connection", controlled_publish)

    def reopen() -> None:
        try:
            database._reopen_shared_connection()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=reopen)
    thread.start()
    try:
        assert publish_started.wait(5.0), "replacement handle was not initialized"
        assert database._readers_draining is True
        with pytest.raises(SharedReadersBusy):
            with database.shared_read():
                pytest.fail("reader entered before connection publication")
        allow_publish.set()
        thread.join(5.0)
        assert not thread.is_alive(), "reopen thread did not finish"
        assert errors == []
        assert database._readers_draining is False
        assert database._permanently_closed is False
        assert database.connection.execute("SELECT 1").fetchone()[0] == 1
    finally:
        allow_publish.set()
        thread.join(5.0)
        monkeypatch.undo()
        if not thread.is_alive():
            database.close(timeout=0.1)


def test_restore_keeps_gate_closed_through_replacement_and_publication(
    tmp_path, monkeypatch
) -> None:
    database = _migrated(tmp_path)
    snapshot = tmp_path / "snapshot.db"
    backup_store.create_verified_backup(database.connection, snapshot)
    replacement_started = threading.Event()
    allow_replacement = threading.Event()
    errors: list[BaseException] = []
    real_restore = backup_store.restore_backup_file

    def controlled_restore(*args, **kwargs):
        replacement_started.set()
        if not allow_replacement.wait(5.0):
            raise TimeoutError("test did not release backup replacement")
        return real_restore(*args, **kwargs)

    monkeypatch.setattr(backup_store, "restore_backup_file", controlled_restore)

    def restore() -> None:
        try:
            database.restore_from_backup(snapshot)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=restore)
    thread.start()
    try:
        assert replacement_started.wait(5.0), "backup replacement did not start"
        assert database._readers_draining is True
        with pytest.raises(SharedReadersBusy):
            with database.read_connection():
                pytest.fail("independent reader entered during backup replacement")
        allow_replacement.set()
        thread.join(5.0)
        assert not thread.is_alive(), "restore thread did not finish"
        assert errors == []
        assert database._readers_draining is False
        assert database._permanently_closed is False
        assert database.connection.execute("SELECT 1").fetchone()[0] == 1
    finally:
        allow_replacement.set()
        thread.join(5.0)
        monkeypatch.undo()
        if not thread.is_alive():
            database.close(timeout=0.1)


def test_shared_close_failure_during_reopen_keeps_gate_closed(tmp_path) -> None:
    database = _migrated(tmp_path)
    controlled = _ControlledConnection(
        database._connection,
        close_error=OSError("injected reopen close failure"),
    )
    database._connection = controlled

    try:
        with pytest.raises(OSError, match="injected reopen close failure"):
            database._reopen_shared_connection()

        assert database._readers_draining is True
        assert database.shared_connection_broken is True
        with pytest.raises(SharedConnectionUnusable):
            with database.shared_read():
                pytest.fail("reader entered after uncertain replacement")
    finally:
        controlled.close_error = None
        controlled.close()
        database.close(timeout=0.1)


def test_failed_reopen_after_close_keeps_gate_closed(tmp_path, monkeypatch) -> None:
    database = _migrated(tmp_path)
    original_connection = database._connection
    database._shared_connection_broken = True

    def fail_open(*args, **kwargs):
        raise OSError("injected replacement open failure")

    monkeypatch.setattr(database_module.sqlite3, "connect", fail_open)
    try:
        with pytest.raises(OSError, match="injected replacement open failure"):
            database._reopen_shared_connection()

        with pytest.raises(sqlite3.ProgrammingError):
            original_connection.execute("SELECT 1")
        assert database._readers_draining is True
        assert database.shared_connection_broken is True
        with pytest.raises(SharedConnectionUnusable):
            _ = database.connection
    finally:
        monkeypatch.undo()
        database.close(timeout=0.1)


@pytest.mark.parametrize(
    ("context_name", "setup_error"),
    [
        ("read_connection", "query_only"),
        ("write_connection", "foreign_keys"),
    ],
)
def test_independent_setup_failure_closes_and_unregisters(
    tmp_path, monkeypatch, context_name, setup_error
) -> None:
    database = _migrated(tmp_path)
    real_connect = database_module.sqlite3.connect
    opened: list[_ControlledConnection] = []

    def controlled_connect(*args, **kwargs):
        connection = _ControlledConnection(
            real_connect(*args, **kwargs),
            setup_error=setup_error,
        )
        opened.append(connection)
        return connection

    monkeypatch.setattr(database_module.sqlite3, "connect", controlled_connect)

    try:
        with pytest.raises(RuntimeError, match="injected setup failure"):
            with getattr(database, context_name)():
                pytest.fail("connection setup unexpectedly succeeded")

        assert len(opened) == 1
        assert opened[0].closed is True
        assert database._active_readers == 0
    finally:
        monkeypatch.undo()
        database.close(timeout=0.1)
