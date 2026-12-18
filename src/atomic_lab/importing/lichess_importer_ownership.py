"""Database-scoped ownership and safe lifecycle for Lichess import work.

The established order is importer lock, chunk claim, filesystem chunk lock
only around a filesystem operation, then the ordinary database transaction
locks. The importer lock does not participate in unrelated database writes.
"""

from __future__ import annotations

import hashlib
import math
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from atomic_lab.storage.database import Database
from atomic_lab.storage.process_lock import (
    DatabaseProcessLock,
    MUTEX_NAMESPACE,
    mutex_name_for,
)

if TYPE_CHECKING:
    from atomic_lab.importing.lichess import LichessClient
    from atomic_lab.importing.lichess_import_worker import (
        LichessImportWorkerResult,
    )
    from atomic_lab.importing.lichess_staging_importer import (
        LichessStagingImportResult,
    )
    from atomic_lab.storage.repositories import ImportRepository


_Result = TypeVar("_Result")


@dataclass(frozen=True)
class ImporterShutdownResult:
    stopped: bool
    still_stopping: bool
    succeeded: bool | None


def lichess_importer_lock(database: Database) -> DatabaseProcessLock:
    """Create the importer-specific lock derived from the database identity.

    File-backed databases share a deterministic Windows mutex; other platforms
    use the existing process-local fallback. In-memory databases are scoped to
    their individual Database object because they have no shareable file path.
    """
    if database.path == Path(":memory:"):
        identity = hashlib.sha256(
            f"{os.getpid()}:{id(database)}".encode("ascii")
        ).hexdigest()
        name = f"{MUTEX_NAMESPACE}\\AtomicLab-LichessImporter-memory-{identity}"
    else:
        name = f"{mutex_name_for(database.path)}-LichessImporter"
    return DatabaseProcessLock(database.path, name=name)


class LichessImporterExecution(Generic[_Result]):
    """Own importer work, claims, cancellation and lock release on one thread."""

    def __init__(
        self,
        database: Database,
        operation: Callable[[threading.Event], _Result],
        *,
        lock_timeout: float = 0.0,
        name: str = "Lichess importer",
    ) -> None:
        if not math.isfinite(lock_timeout) or lock_timeout < 0:
            raise ValueError("lock_timeout must be finite and non-negative")
        self._database = database
        self._operation = operation
        self._lock_timeout = lock_timeout
        self._name = name
        self.cancel_event = threading.Event()
        self._guard = threading.Lock()
        self._thread: threading.Thread | None = None
        self._result: _Result | object = _NO_RESULT
        self._exception: BaseException | None = None
        self._abandoned = False

    @property
    def cross_process(self) -> bool:
        if self._database.path == Path(":memory:"):
            return False
        return lichess_importer_lock(self._database).cross_process

    @property
    def abandoned(self) -> bool:
        with self._guard:
            return self._abandoned

    @property
    def exception(self) -> BaseException | None:
        with self._guard:
            return self._exception

    @property
    def is_alive(self) -> bool:
        with self._guard:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> "LichessImporterExecution[_Result]":
        with self._guard:
            if self._thread is not None:
                raise RuntimeError("Lichess importer execution can only be started once")
            self._thread = threading.Thread(
                target=self._run,
                name=self._name,
                daemon=True,
            )
            self._thread.start()
        return self

    def _release_result_claims(self, result: Any) -> None:
        claims = getattr(result, "claims", ())
        if not isinstance(claims, (tuple, list)):
            return
        first_error: BaseException | None = None
        for claim in reversed(claims):
            try:
                if not claim._released:
                    claim.release()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
                else:
                    add_note = getattr(first_error, "add_note", None)
                    if add_note is not None:
                        add_note(
                            "additional claim cleanup failure: "
                            f"{type(exc).__name__}: {exc}"
                        )
        if first_error is not None:
            raise first_error

    def _run(self) -> None:
        try:
            lock = lichess_importer_lock(self._database)
            with lock.hold(self._lock_timeout) as acquired:
                with self._guard:
                    self._abandoned = acquired.abandoned
                result = self._operation(self.cancel_event)
                self._release_result_claims(result)
                with self._guard:
                    self._result = result
        except BaseException as exc:
            with self._guard:
                self._exception = exc

    def wait(self, timeout: float | None = None) -> ImporterShutdownResult:
        with self._guard:
            thread = self._thread
        if thread is None:
            raise RuntimeError("Lichess importer execution has not been started")
        if thread is threading.current_thread():
            return ImporterShutdownResult(
                stopped=False,
                still_stopping=True,
                succeeded=None,
            )
        thread.join(timeout)
        stopped = not thread.is_alive()
        with self._guard:
            succeeded = (
                None
                if not stopped
                else self._exception is None and self._result is not _NO_RESULT
            )
        return ImporterShutdownResult(
            stopped=stopped,
            still_stopping=not stopped,
            succeeded=succeeded,
        )

    def shutdown(self, timeout: float | None = None) -> ImporterShutdownResult:
        """Request cooperative cancellation and wait without terminating the worker."""
        self.cancel_event.set()
        return self.wait(timeout)

    def result(self, timeout: float | None = None) -> _Result:
        status = self.wait(timeout)
        if status.still_stopping:
            raise TimeoutError("Lichess importer is still stopping")
        with self._guard:
            exception = self._exception
            result = self._result
        if exception is not None:
            raise exception
        if result is _NO_RESULT:
            raise RuntimeError("Lichess importer completed without a result")
        return cast(_Result, result)


@dataclass(frozen=True)
class LichessStageAndImportResult:
    staging: LichessStagingImportResult
    importing: LichessImportWorkerResult
    abandoned_lock_recovered: bool


def stage_and_import_lichess_run(
    repository: ImportRepository,
    client: LichessClient,
    staging_root: str | os.PathLike[str],
    account: str,
    *,
    cancel_event: threading.Event | None = None,
    lease_seconds: float = 300,
    importer_lock_timeout: float = 0.0,
    **stage_options: Any,
) -> LichessStageAndImportResult:
    """Keep importer ownership and chunk claims through staging and import."""
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    reserved_options = {"cancel_event", "importer_lock_timeout"}.intersection(
        stage_options
    )
    if reserved_options:
        raise TypeError(
            "stage options cannot override: " + ", ".join(sorted(reserved_options))
        )
    from atomic_lab.importing.lichess_import_worker import import_lichess_run
    from atomic_lab.importing.lichess_staging_importer import stage_lichess_run

    lock = lichess_importer_lock(repository.database)
    with lock.hold(importer_lock_timeout) as acquisition:
        staging_result = None
        primary_error: BaseException | None = None
        try:
            staging_result = stage_lichess_run(
                repository,
                client,
                staging_root,
                account,
                cancel_event=cancel_event,
                importer_lock_timeout=importer_lock_timeout,
                **stage_options,
            )
            for claim in reversed(staging_result.claims):
                if not claim._released:
                    # Hand off persisted staged state to fresh worker claims.
                    claim._assert_thread()
                    claim._release_lock()
            importing_result = import_lichess_run(
                repository,
                staging_root,
                staging_result.run.run_id,
                cancel_event=cancel_event,
                lease_seconds=lease_seconds,
                importer_lock_timeout=importer_lock_timeout,
            )
            return LichessStageAndImportResult(
                staging=staging_result,
                importing=importing_result,
                abandoned_lock_recovered=acquisition.abandoned,
            )
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            if staging_result is not None:
                try:
                    _release_claims(staging_result.claims)
                except BaseException as cleanup_error:
                    if primary_error is None:
                        raise
                    add_note = getattr(primary_error, "add_note", None)
                    if add_note is not None:
                        add_note(
                            "additionally, releasing staged chunk claims failed: "
                            f"{type(cleanup_error).__name__}: {cleanup_error}"
                        )


def _release_claims(claims: tuple[Any, ...]) -> None:
    first_error: BaseException | None = None
    for claim in reversed(claims):
        try:
            if not claim._released:
                claim.release()
        except BaseException as exc:
            if first_error is None:
                first_error = exc
            else:
                add_note = getattr(first_error, "add_note", None)
                if add_note is not None:
                    add_note(
                        "additional claim cleanup failure: "
                        f"{type(exc).__name__}: {exc}"
                    )
    if first_error is not None:
        raise first_error


__all__ = [
    "ImporterShutdownResult",
    "LichessImporterExecution",
    "LichessStageAndImportResult",
    "lichess_importer_lock",
    "stage_and_import_lichess_run",
]


_NO_RESULT = object()
