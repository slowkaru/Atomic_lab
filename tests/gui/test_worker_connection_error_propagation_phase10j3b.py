"""Phase 10J.3B: connection errors propagate safely through worker error paths.

Requirement 3 of the Phase 10J.3B approval: a ``SharedConnectionUnusable`` (the
fail-closed marker raised by an invalidated shared connection) and a
closed-reference ``sqlite3.ProgrammingError`` must propagate *safely* through the
Import and Training worker error-handling paths -- caught, surfaced as an error
signal, and never mistaken for a successful result or allowed to crash the
worker thread.

Only the worker's own ``run`` error handling is exercised here (it is the path
that owns the ``try`` / ``except Exception`` around the database work); the pages
that consume the ``error`` signal are covered by the existing import/training GUI
tests.
"""

from __future__ import annotations

import sqlite3

import pytest

from atomic_lab.gui.import_page import (
    _ImportWorker,
    _PlayerQuizWorker,
    _ProbeWorker,
)
from atomic_lab.gui.training_page import _TrainingWorker
from atomic_lab.storage.database import SharedConnectionUnusable

# Every worker takes a callable and owns a ``progress`` / ``result`` / ``error``
# signal triple; ``run`` invokes the callable (some pass the progress emitter).
_WORKERS = {
    "import": _ImportWorker,
    "probe": _ProbeWorker,
    "player-quiz": _PlayerQuizWorker,
    "training": _TrainingWorker,
}


def _usability_error() -> SharedConnectionUnusable:
    return SharedConnectionUnusable(
        "the shared database connection was left in an unusable state"
    )


def _closed_reference_error() -> sqlite3.ProgrammingError:
    """A *real* closed-reference ``ProgrammingError`` from sqlite3."""
    connection = sqlite3.connect(":memory:")
    connection.close()
    try:
        connection.execute("SELECT 1")
    except sqlite3.ProgrammingError as exc:
        return exc
    raise AssertionError("a closed connection must raise ProgrammingError")  # pragma: no cover


def _raising(exc: BaseException):
    def _boom(*args, **kwargs):
        raise exc

    return _boom


def _drive(worker) -> tuple[list[str], list[object]]:
    """Run ``worker`` synchronously, capturing its error and result signals."""
    errors: list[str] = []
    results: list[object] = []
    worker.signals.error.connect(errors.append)
    worker.signals.result.connect(results.append)
    worker.run()
    return errors, results


@pytest.mark.parametrize("worker_name", sorted(_WORKERS))
@pytest.mark.parametrize(
    "exc_factory",
    [_usability_error, _closed_reference_error],
    ids=["shared-connection-unusable", "closed-reference-programming-error"],
)
def test_worker_surfaces_connection_error(qtbot, worker_name, exc_factory) -> None:
    exc = exc_factory()
    worker = _WORKERS[worker_name](_raising(exc))

    errors, results = _drive(worker)

    # The error is surfaced (not swallowed) and no result is reported.
    assert errors == [str(exc)]
    assert results == []


def test_closed_reference_error_is_a_programming_error() -> None:
    """Sanity: the injected error really is the closed-reference failure."""
    exc = _closed_reference_error()
    assert isinstance(exc, sqlite3.ProgrammingError)
    assert "closed database" in str(exc).lower()
