from __future__ import annotations

import itertools
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping

from atomic_lab.config import (
    BACKUP_DIRECTORY_NAME,
    BACKUP_DISK_SAFETY_MARGIN,
    BACKUP_RETENTION,
)
from atomic_lab.storage import backup as backup_store
from atomic_lab.storage.process_lock import (
    DatabaseProcessLock,
    ProcessLockReleaseError,
    ProcessLockTimeout,
)
from atomic_lab.storage.write_coordinator import BoundedWriteQueue, WriteCoordinator


SCHEMA_VERSION = 13
LOGGER = logging.getLogger(__name__)


def validate_expected_database_path(path: str | Path) -> Path:
    """Log the resolved database path and enforce the optional isolation guard."""
    raw_path = os.fspath(path)

    def normalized(value: str) -> str:
        if value == ":memory:":
            return value
        expanded = os.path.expanduser(value)
        return os.path.normcase(os.path.realpath(os.path.abspath(expanded)))

    resolved = Path(normalized(raw_path)) if raw_path != ":memory:" else Path(raw_path)
    LOGGER.info("Resolved database path: %s", resolved)
    expected = os.environ.get("ATOMIC_LAB_EXPECTED_DB_PATH")
    if expected is not None and normalized(expected) != normalized(raw_path):
        expected_resolved = (
            expected
            if expected == ":memory:"
            else os.path.normcase(
                os.path.realpath(os.path.abspath(os.path.expanduser(expected)))
            )
        )
        raise ValueError(
            "database path guard rejected the resolved database path "
            f"{resolved}; expected {expected_resolved}"
        )
    return resolved

# Phase 10K.1: bounded wait for the shared-connection reader drain at close /
# reopen.  Callers that need to retry (a GUI shutdown) may catch
# :class:`SharedReadersBusy` and try again after a short delay.
SHARED_READER_DRAIN_TIMEOUT = 2.0

# The shared GUI connection is used from several threads (the GUI thread plus
# the import/training ``QThreadPool`` workers that call repositories directly).
# SQLite *serialized* mode (``sqlite3.threadsafety == 3``) serialises individual
# C-level calls on a connection, but it does **not** make ``Connection.close()``
# atomic against an in-flight ``execute`` on the same handle: closing while
# another thread may be mid-read is a use-after-free that crashes the
# interpreter (a Windows access violation, exit -1073741819). The fail-closed
# invalidation therefore only *marks* the shared handle and defers its physical
# close to a lifecycle owner where no shared read can be in flight (the
# controlled reopen / ``close``). Serialized mode is still required because the
# shared handle is read from those worker threads, and any lower value would
# need an explicit lock around every shared read; a lower value is refused
# outright (see :func:`_require_serialized_sqlite`).
REQUIRED_SQLITE_THREADSAFETY = 3


def _require_serialized_sqlite() -> None:
    """Fail fast unless the runtime's ``sqlite3`` is in serialized mode.

    An explicit runtime compatibility *check*, not a Python ``assert``: it runs
    under the optimised ``-O`` flag too (where ``assert`` statements are
    stripped), so a packaged build cannot silently skip it. Raises
    :class:`RuntimeError` when ``sqlite3.threadsafety`` is not
    :data:`REQUIRED_SQLITE_THREADSAFETY`, because the shared connection cannot be
    used safely across threads on such a runtime.
    """
    if sqlite3.threadsafety != REQUIRED_SQLITE_THREADSAFETY:
        raise RuntimeError(
            "Atomic Lab requires a CPython sqlite3 built in SQLite serialized "
            f"mode (sqlite3.threadsafety == {REQUIRED_SQLITE_THREADSAFETY}), but "
            f"this runtime reports sqlite3.threadsafety == {sqlite3.threadsafety}; "
            "the shared database connection cannot be used safely across threads"
        )


# Phase 7: bounded waits for the cross-process database mutex.
#
# A *background* writer - the maintenance worker, the coverage batches, the
# Explorer PGN backfill - runs off the GUI thread, so it may legitimately wait a
# few seconds for another Atomic Lab instance to finish. It uses this bound
# (and maintenance ownership, which runs only off the GUI thread, waits
# unbounded instead).
CROSS_PROCESS_WRITE_TIMEOUT = 5.0

# A *GUI-originated* (interactive) write must never freeze the interface behind
# another instance. It waits only this long - well under the ~200 ms threshold
# at which a wait stops feeling instantaneous - and then raises a clear,
# retryable :class:`DatabaseBusyError`. The write is never silently discarded:
# the caller either retries or defers it through
# :attr:`Database.interactive_write_queue`.
INTERACTIVE_CROSS_PROCESS_WRITE_TIMEOUT = 0.2

# The staged v12 -> v13 upgrade is not yet protected by the pre-migration backup
# and the cross-process migration owner. Until those exist (Phase 7) the
# application must not migrate an existing database to v13: opening one for
# writing is refused before any writable handle or ``PRAGMA journal_mode`` is
# issued. Fresh installs and test-only overrides are unaffected.
MIGRATION_UPGRADE_ENABLED = False

# Durable migration state machine. ``schema_pending`` is the only state in which
# the essential schema is not yet compatible with this build; every other state
# means the required schema version has been reached and only Explorer index
# maintenance remains.
MIGRATION_STATES = (
    "schema_pending",
    "schema_ready",
    "coverage_pending",
    "coverage_running",
    "index_pending",
    "index_building",
    "index_verifying",
    "publish_pending",
    "complete",
)

_SCHEMA_COMPATIBLE_STATES = frozenset(MIGRATION_STATES[1:])

# Legal edges of the maintenance state machine. ``complete`` is terminal. A
# self-transition is always permitted (idempotent re-entry).
MIGRATION_TRANSITIONS = {
    "schema_pending": frozenset({"schema_ready"}),
    "schema_ready": frozenset({"coverage_pending", "index_pending", "complete"}),
    "coverage_pending": frozenset({"coverage_running"}),
    "coverage_running": frozenset({"coverage_pending", "index_pending"}),
    "index_pending": frozenset({"index_building"}),
    "index_building": frozenset({"index_pending", "index_verifying"}),
    "index_verifying": frozenset({"index_building", "index_pending", "publish_pending"}),
    "publish_pending": frozenset({"index_verifying", "index_pending", "complete"}),
    "complete": frozenset(),
}

# Cancellation target for every state. Idle/non-active states (and the terminal
# state) self-transition, so cancelling there is a no-op. The map is total, so
# cancellation can never raise ``KeyError``.
MIGRATION_CANCEL_TARGETS = {
    "schema_pending": "schema_pending",
    "schema_ready": "schema_ready",
    "coverage_pending": "coverage_pending",
    "coverage_running": "coverage_pending",
    "index_pending": "index_pending",
    "index_building": "index_pending",
    "index_verifying": "index_pending",
    "publish_pending": "index_pending",
    "complete": "complete",
}

# Maintenance states in which the durable pre-v10 Explorer coverage
# reconciliation owns the resumable cursor (``explorer_index_state.last_game_id``)
# and the per-game coverage flags. While the state machine is in one of these,
# the normal Explorer PGN backfill must not run.
_COVERAGE_STATES = frozenset({"coverage_pending", "coverage_running"})

# Bounded batch size for coverage reconciliation. A batch is a single
# transaction, so this also bounds how much work is redone after an interruption.
_COVERAGE_BATCH_LIMIT = 50

# Explorer's position-key index. ``idx_explorer_position_key`` is the legacy
# name created at v8; the covering definition (those columns plus the three
# aggregate payload columns) is what the Explorer summaries and move statistics
# want. Rebuilding a multi-gigabyte index synchronously would block the GUI
# thread, so the covering index is built off the startup path as a separately
# named shadow index and the legacy index is left in place until the build is
# verified and published (Phase 5).
_EXPLORER_LEGACY_INDEX = "idx_explorer_position_key"
_EXPLORER_SHADOW_INDEX = "idx_explorer_position_key_v12"
_EXPLORER_COVERING_COLUMNS = (
    "position_key",
    "first_occurrence",
    "game_id",
    "result",
    "played_move",
    "played_san",
)
# SQLite reports the default (binary) collation for a column without COLLATE.
_EXPLORER_INDEX_COLLATION = "BINARY"
# SQLite VM instructions between progress-handler heartbeats while the covering
# index is built. Large enough not to slow the build, small enough that
# cancellation is noticed promptly.
_INDEX_PROGRESS_INTERVAL = 10_000
_CREATE_SHADOW_INDEX_SQL = (
    f"CREATE INDEX {_EXPLORER_SHADOW_INDEX} "
    f"ON explorer_positions({', '.join(_EXPLORER_COVERING_COLUMNS)})"
)

_BASE_TABLES = (
    "games",
    "move_analyses",
    "quizzes",
    "quiz_attempts",
    "settings",
    "explanation_cache",
)
_MAINTENANCE_COLUMNS = frozenset(
    {
        "id",
        "target_version",
        "state",
        "backup_path",
        "backup_verified",
        "owner",
        "attempts",
        "last_error",
        "started_at",
        "updated_at",
    }
)
# Essential Atomic Lab tables and the minimum columns each must hold in a v13
# database. A restore refuses a database unless every table exists with at least
# these columns; harmless *extra* columns are tolerated, so a healthy database is
# never rejected over an additive change. The lists mirror the DDL and the
# additive migrations that build the v13 schema (including the columns added by
# later ``ALTER TABLE`` steps), and ``migration_maintenance`` is included because
# the v13 migration state machine reads it on every open.
_ESSENTIAL_SCHEMA: Mapping[str, tuple[str, ...]] = {
    "games": (
        "id",
        "created_at",
        "white",
        "black",
        "result",
        "initial_fen",
        "pgn",
        "variant",
        "source",
    ),
    "move_analyses": (
        "id",
        "game_id",
        "ply",
        "position_fen",
        "move_uci",
        "san",
        "best_move",
        "eval_before",
        "eval_after",
        "eval_loss",
        "variations_json",
        "explanation",
        "classification",
        "mistake_category",
        "created_at",
        "player_username",
        "account_source",
        "is_main_player",
    ),
    "quizzes": (
        "id",
        "created_at",
        "mode",
        "difficulty",
        "source_move_id",
        "position_fen",
        "best_move",
        "played_move",
        "explanation",
        "source_kind",
        "source_position_id",
        "player_color",
        "source_white",
        "source_black",
        "source_result",
        "san",
        "engine_data",
        "mistake_category",
        "completed_at",
        "puzzle_key",
    ),
    "quiz_attempts": (
        "id",
        "quiz_id",
        "attempted_move",
        "correct",
        "score",
        "created_at",
        "eval_loss",
        "classification",
        "used_hint",
    ),
    "settings": ("key", "value", "updated_at"),
    "explanation_cache": ("cache_key", "provider", "model", "response", "created_at"),
    "migration_maintenance": tuple(sorted(_MAINTENANCE_COLUMNS)),
}

# The contract a restored database must satisfy: every essential table with its
# minimum columns, plus the durable ``migration_maintenance`` singleton metadata
# (``target_version`` = the current schema version).
_REQUIRED_RESTORE_SCHEMA = backup_store.RequiredSchema(
    tables=_ESSENTIAL_SCHEMA,
    maintenance_version=SCHEMA_VERSION,
)

_USER_OBJECTS_SQL = "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
_MAINTENANCE_TABLE_SQL = (
    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'migration_maintenance' LIMIT 1"
)
_BOOTSTRAP_TABLE_SQL = (
    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'migration_bootstrap' LIMIT 1"
)
_BOOTSTRAP_ROW_SQL = "SELECT 1 FROM migration_bootstrap WHERE id = 1 LIMIT 1"

_SAVEPOINT_COUNTER = itertools.count()


class MigrationError(RuntimeError):
    """Base class for controlled migration failures.

    Subclasses :class:`RuntimeError` so callers that already treat migration
    failures as a generic runtime error keep working unchanged.
    """


class DatabaseUnreadable(MigrationError):
    """The database file exists but cannot be inspected read-only (fail-closed)."""


class NewerSchemaUnsupported(MigrationError):
    """The database schema is newer than this build supports."""


class ProtectedUpgradeRequired(MigrationError):
    """An existing database would need an unprotected v12 -> v13 upgrade."""


class IllegalMigrationTransition(MigrationError):
    """A requested migration-state transition is not part of the machine."""


class DatabaseBusyError(sqlite3.OperationalError):
    """A write could not proceed because another writer holds the database.

    Raised, after a safe rollback, when SQLite reports ``SQLITE_BUSY`` /
    ``SQLITE_LOCKED`` (another Atomic Lab process holds the cross-process mutex
    past the bounded wait, or an external SQLite client is holding the write
    lock past ``busy_timeout``). It subclasses :class:`sqlite3.OperationalError`
    so existing handlers keep working, and its message is actionable for a
    user-facing busy/retry prompt. SQLite remains the final locking boundary:
    the Atomic Lab mutex cannot control an external client.
    """


class SharedConnectionUnusable(RuntimeError):
    """The shared connection was left unsafe and must be reopened (Phase 10B.1).

    Raised when the shared GUI connection is marked unusable after an
    unrecoverable failure: a COMMIT that failed and whose rollback also failed,
    a rollback that returned without ending its transaction, or a savepoint
    whose cleanup could not be verified. Every shared-connection
    read/write/transaction entry point refuses to run while the connection is
    marked unusable, so a broken handle can never silently keep accepting
    operations. The connection becomes usable again only after a controlled
    reopen (:meth:`Database._reopen_shared_connection`) has succeeded.
    """


class UnresolvedConnection:
    """A tracked independent connection whose physical ``close()`` failed.

    Phase 10K.3: when a ``read_connection`` / ``write_connection`` lease cannot
    physically close its handle, the handle may still be open. It is retained
    here (with the recorded error) instead of being lost, its reader lease stays
    counted, and the lifecycle operations (close / reopen / restore) stay blocked
    until :meth:`Database.cleanup_unresolved_connections` closes it for real.
    """

    __slots__ = ("connection", "error")

    def __init__(self, connection, error: BaseException) -> None:
        self.connection = connection
        self.error = error


class TransactionStateUnverified(RuntimeError):
    """A rollback returned but left the connection inside a transaction.

    Recorded as a secondary failure by :meth:`Database._rollback_after_failure`
    when ``rollback()`` returned normally yet the connection still reports
    ``in_transaction`` (or its state cannot be read). The handle is then closed
    or marked unusable rather than trusted, because a rollback that did not
    actually end the transaction cannot be assumed to have succeeded.
    """


_BUSY_MARKERS = ("database is locked", "database table is locked", "database schema is locked")


def _clarify_sqlite_error(exc: BaseException, *, operation: str) -> BaseException:
    """Return a clearer error for ``SQLITE_BUSY`` / ``SQLITE_LOCKED``, else ``exc``.

    The database's own mutex cannot stop an external process that writes the
    same SQLite file, so a busy/locked failure is translated into an actionable
    :class:`DatabaseBusyError` (keeping the original as ``__cause__``). Any other
    error is returned unchanged so normal error handling is unaffected.
    """
    if isinstance(exc, sqlite3.OperationalError) and not isinstance(exc, DatabaseBusyError):
        message = str(exc).lower()
        if any(marker in message for marker in _BUSY_MARKERS):
            return DatabaseBusyError(
                f"{operation} could not acquire the SQLite write lock ({exc}); "
                "another Atomic Lab process or an external SQLite client is "
                "writing this database - retry shortly"
            )
    return exc


def _reraise_clarified(exc: BaseException, *, operation: str) -> None:
    """Re-raise ``exc``, translating a ``SQLITE_BUSY`` / ``SQLITE_LOCKED`` error."""
    clarified = _clarify_sqlite_error(exc, operation=operation)
    if clarified is exc:
        raise exc
    raise clarified from exc


def _add_note(exc: BaseException, text: str) -> None:
    """Attach a diagnostic note to ``exc`` without replacing it.

    Used to record a secondary failure (for example a rollback that itself
    failed) on the original error so it is never silently swallowed. ``add_note``
    exists from Python 3.11; the guard keeps this harmless on older interpreters.
    """
    add_note = getattr(exc, "add_note", None)
    if add_note is not None:
        add_note(text)


@dataclass(frozen=True)
class DatabaseState:
    """Read-only snapshot used to gate opening a database for writing."""

    exists: bool
    readable: bool
    version: int | None
    has_user_objects: bool
    bootstrap_marker: bool


_PRIVATE_MIGRATION_CAPABILITY_SEAL = object()


class _PrivateMigrationCapability:
    """Opaque in-process capability bound to one validated private run.

    Private attributes prevent accidental API bypasses, not malicious code
    already executing in this Python process. The filesystem identity pins and
    run-manifest validation are the actual migration boundary.
    """

    __slots__ = (
        "_seal",
        "run_id",
        "canonical_path",
        "volume_serial",
        "file_id",
        "sha256",
        "staging_root",
        "original_path",
        "verify_identity",
    )

    def __init__(
        self,
        seal: object,
        *,
        run_id: str,
        canonical_path: str,
        volume_serial: int,
        file_id: str,
        sha256: str,
        staging_root: str,
        original_path: str,
        verify_identity,
    ) -> None:
        if seal is not _PRIVATE_MIGRATION_CAPABILITY_SEAL:
            raise TypeError("private migration capabilities are internally issued")
        self._seal = seal
        self.run_id = run_id
        self.canonical_path = canonical_path
        self.volume_serial = volume_serial
        self.file_id = file_id
        self.sha256 = sha256
        self.staging_root = staging_root
        self.original_path = original_path
        self.verify_identity = verify_identity


def _issue_private_migration_capability(
    *,
    run_id: str,
    canonical_path: str,
    volume_serial: int,
    file_id: str,
    sha256: str,
    staging_root: str,
    original_path: str,
    verify_identity,
) -> _PrivateMigrationCapability:
    """Issue a one-run capability to the validated private migration path."""
    return _PrivateMigrationCapability(
        _PRIVATE_MIGRATION_CAPABILITY_SEAL,
        run_id=run_id,
        canonical_path=canonical_path,
        volume_serial=volume_serial,
        file_id=file_id,
        sha256=sha256,
        staging_root=staging_root,
        original_path=original_path,
        verify_identity=verify_identity,
    )


@dataclass(frozen=True)
class CoverageProgress:
    """Result of one durable Explorer coverage-reconciliation batch.

    ``processed_games`` is the exact number of already-indexed games this batch
    marked as covered, ``last_game_id`` is the durable keyset checkpoint that was
    committed alongside those marks, and ``complete`` is true only once no
    uncovered indexed game remains above the checkpoint.
    """

    processed_games: int
    complete: bool
    last_game_id: int


@dataclass(frozen=True)
class IndexDefinition:
    """Structural definition of one SQLite index, as actually stored.

    ``columns``/``descending``/``collations`` describe the ordered key columns
    (from ``PRAGMA index_xinfo``); ``unique`` and ``partial`` come from
    ``PRAGMA index_list``. Used to adopt an existing correct covering index
    instead of rebuilding it just to change its name.
    """

    columns: tuple[str, ...]
    descending: tuple[int, ...]
    collations: tuple[str, ...]
    unique: bool
    partial: bool

    def matches(self, columns, *, collation: str = _EXPLORER_INDEX_COLLATION) -> bool:
        """Whether this is exactly ``columns``: ascending, same collation, plain."""
        return (
            self.columns == tuple(columns)
            and all(direction == 0 for direction in self.descending)
            and all(name.upper() == collation.upper() for name in self.collations)
            and not self.unique
            and not self.partial
        )


@dataclass(frozen=True)
class ShadowIndexProgress:
    """Result of one shadow Explorer covering-index build attempt.

    ``built`` is true only when this call created and committed the shadow
    index; ``adopted`` is true when an existing index already satisfied the
    required covering definition (so nothing was rebuilt); ``cancelled`` is true
    when cooperative cancellation aborted the build (nothing was published);
    ``complete`` is true whenever the covering requirement is now satisfied.
    Verification and publication are deliberately left to a later phase.
    """

    index_name: str
    columns: tuple[str, ...]
    built: bool
    adopted: bool
    cancelled: bool
    complete: bool


@dataclass(frozen=True)
class ShadowIndexVerification:
    """Result of one shadow Explorer covering-index verification attempt.

    ``verified`` is true only once the resolved covering index was proven -- by
    its stored definition, by result equivalence with the legacy index and by a
    covering query plan -- to satisfy the Explorer covering requirement.
    Verification is deliberately name-agnostic, so an index adopted under the
    legacy name verifies exactly like a freshly built shadow index.
    ``cancelled`` is true when cooperative cancellation stopped verification
    before it finished; ``state`` is the durable maintenance state left behind
    (``publish_pending`` on success, ``index_pending`` on a cancelled or failed
    attempt) and ``checks`` records the checks that ran, for diagnostics.
    """

    index_name: str | None
    columns: tuple[str, ...]
    verified: bool
    cancelled: bool
    state: str
    checks: tuple[str, ...] = ()


@dataclass(frozen=True)
class ShadowIndexPublication:
    """Result of one shadow Explorer covering-index publication attempt.

    ``dropped`` lists the indexes this call removed (the legacy index only, and
    only when a separate verified shadow replacement exists); ``no_op`` is true
    when the correct covering index already lived under the legacy name, so
    nothing had to change and nothing was rebuilt; ``published`` is true once the
    durable state reached ``complete`` and ``state`` is the resulting state.
    """

    index_name: str | None
    dropped: tuple[str, ...]
    no_op: bool
    published: bool
    state: str


@dataclass(frozen=True)
class IndexMaintenanceReport:
    """Outcome of one full Explorer index-maintenance run (build/verify/publish).

    ``complete`` is true only once the covering index has been verified *and*
    published - the state machine reached ``complete`` - so a caller can never
    report success from a build that was merely adopted or verified but not yet
    published. ``cancelled`` records a cooperative cancellation; ``state`` is the
    durable migration state when the run finished.
    """

    built: bool
    adopted: bool
    verified: bool
    published: bool
    cancelled: bool
    complete: bool
    state: str


def _upgrade_needs_protection(
    version: int | None, has_user_objects: bool, bootstrap_marker: bool
) -> bool:
    """Whether opening this database for writing would perform an unprotected upgrade.

    A database already at the required version, one carrying the durable
    fresh-install bootstrap marker (any incomplete 0-12 migration), or a
    genuinely empty file is safe. Anything else is an existing user database
    that still needs the protected upgrade path. A ``None`` version means the
    file does not exist yet (a fresh database) and needs no protection.
    """
    if version is None:
        return False
    if version >= SCHEMA_VERSION:
        return False
    if bootstrap_marker:
        return False
    if version == 0 and not has_user_objects:
        return False
    return True


def requires_protected_upgrade(state: DatabaseState) -> bool:
    """Public wrapper over :func:`_upgrade_needs_protection` for the app preflight."""
    return _upgrade_needs_protection(state.version, state.has_user_objects, state.bootstrap_marker)


def _split_statements(script: str) -> list[str]:
    """Split a SQL script into individual statements using SQLite's own parser.

    ``sqlite3.complete_statement`` understands string literals, comments and
    trigger bodies, so this never corrupts a statement the way a naive split on
    ``;`` would. The migration scripts contain no triggers, but the helper stays
    correct regardless.
    """
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                statements.append(statement)
            buffer = ""
    leftover = buffer.strip()
    if leftover:
        statements.append(leftover)
    return statements


class Database:
    def __init__(
        self,
        path: str | Path,
        *,
        _allow_unprotected_upgrade: bool = False,
        _defer_private_connection: bool = False,
        _private_migration_capability: _PrivateMigrationCapability | None = None,
    ) -> None:
        # Refuse to start on a runtime whose ``sqlite3`` is not built in
        # serialized mode before any handle is opened (Phase 10J.3).
        _require_serialized_sqlite()
        validate_expected_database_path(path)
        self.path = Path(path)
        self._allow_unprotected_upgrade = _allow_unprotected_upgrade
        self._defer_private_connection = bool(_defer_private_connection)
        self._private_migration_capability = _private_migration_capability
        if self._defer_private_connection and _private_migration_capability is None:
            raise TypeError("deferred database initialization requires a migration capability")
        if not self._defer_private_connection and _private_migration_capability is not None:
            raise TypeError("migration capabilities are accepted only for deferred initialization")
        if str(path) != ":memory:" and not self._defer_private_connection:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # The shared GUI connection, published only through
        # :meth:`_publish_shared_connection` and read (guarded) through the
        # read-only :attr:`connection` property. ``None`` only before the first
        # open completes.
        self._connection = None
        # Per-thread nesting depth of application ``transaction()`` contexts.
        # The outermost context owns the real transaction boundary; a nested
        # context only owns a SQLite savepoint (Phase 10B.1), so an inner
        # commit can never commit unrelated outer work. Held under ``_lock``,
        # which is already re-entrant and held across the whole transaction.
        self._txn_state = threading.local()
        # Set when a failure left the shared connection in a state that could not
        # be safely recovered (a COMMIT failed and its rollback failed too). The
        # shared handle is *marked* (so every guarded access refuses it); its
        # physical close is deferred to the controlled reopen / ``close`` because
        # closing it while another thread may be mid-read would crash the
        # interpreter under a non-atomic close. A worker-owned handle in the same
        # situation is closed immediately without marking
        # (see ``_invalidate_connection``).
        self._shared_connection_broken = False
        self._shared_connection_uncertain = False
        # Phase 10K.1: reader lease tracking.
        # ``_active_readers`` counts all currently live shared_read() leases plus
        # any open read_connection() / write_connection() contexts.  It is
        # incremented inside the respective context-manager entry point (under
        # ``_readers_lock``) and decremented on exit.  ``close()`` and
        # ``_reopen_shared_connection()`` wait (bounded) for it to reach zero
        # before physically touching the handle.
        # ``_readers_draining`` closes admission for the full lifecycle operation,
        # from reader drain through physical close/replacement and publication.
        self._readers_lock = threading.Condition()
        self._active_readers: int = 0
        self._readers_draining: bool = False
        # Once permanently closed, no public reader or connection entry is
        # admitted, even after the drain itself has completed.
        self._permanently_closed: bool = False
        # Phase 10K.3: independent-connection cleanup registry. When an
        # independent (worker/reader) connection's physical ``close()`` fails,
        # the handle may still be open; it is retained here (with the recorded
        # error) so it is never lost, its reader lease stays counted in
        # ``_active_readers``, and the lifecycle operations (close / reopen /
        # restore) remain blocked until ``cleanup_unresolved_connections`` closes
        # it for real. Guarded by its own lock so the registry never widens the
        # ``_readers_lock`` critical section.
        self._unresolved_lock = threading.Lock()
        self._unresolved_connections: list[UnresolvedConnection] = []
        # Alias used in tests via monkeypatch.
        self._readers_ready = self._readers_lock
        # In-process write coordination (Phase 6): every mutation funnels
        # through this gate so application writes can never race exclusive
        # maintenance or a reset. See ``storage/write_coordinator.py``.
        self._writes = WriteCoordinator()
        self._write_queue = BoundedWriteQueue(self._writes)
        # Cross-process ownership (Phase 7): a Windows named mutex keyed by the
        # canonical database path, so two Atomic Lab instances cannot write the
        # same file at once. ``:memory:`` has no cross-process identity and is
        # served entirely in-process. See ``storage/process_lock.py``.
        self._process_lock = (
            None if str(path) == ":memory:" else DatabaseProcessLock(self.path)
        )
        # A maintenance run's diagnostic identifier (never the authority; the OS
        # mutex is). Recorded in ``migration_maintenance.owner`` while the
        # cross-process mutex is held for an exclusive operation.
        self._maintenance_run_id: str | None = None
        if str(path) != ":memory:" and not self._defer_private_connection:
            # Compatibility is checked before any writable handle exists and
            # before WAL is enabled, so a refused upgrade leaves the database
            # file completely untouched.
            self._assert_open_compatible(
                self.peek_database_state(self.path),
                allow=_allow_unprotected_upgrade,
            )
        if not self._defer_private_connection:
            self._open_shared_connection()

    def initialize_private_migration(
        self,
        capability: _PrivateMigrationCapability,
    ) -> None:
        """Initialize SQLite only after private-run ownership has been acquired."""
        self._validate_private_migration_capability(capability)
        if self._connection is not None:
            raise RuntimeError("private migration database is already initialized")
        capability.verify_identity()
        state = self.peek_database_state(self.path)
        self._assert_open_compatible(state, allow=True)
        capability.verify_identity()
        self._open_shared_connection(private_migration=True)

    def _validate_private_migration_capability(
        self,
        capability: _PrivateMigrationCapability,
    ) -> None:
        if (
            not self._defer_private_connection
            or capability is not self._private_migration_capability
            or capability._seal is not _PRIVATE_MIGRATION_CAPABILITY_SEAL
        ):
            raise ProtectedUpgradeRequired("private migration capability is invalid")
        actual = os.path.normcase(os.path.realpath(os.path.abspath(self.path)))
        expected = os.path.normcase(
            os.path.realpath(os.path.abspath(capability.canonical_path))
        )
        if actual != expected:
            raise ProtectedUpgradeRequired(
                "private migration capability is bound to another database path"
            )
        if os.path.normcase(actual) == os.path.normcase(
            os.path.realpath(os.path.abspath(capability.original_path))
        ):
            raise ProtectedUpgradeRequired(
                "private migration capability cannot authorize the original database"
            )
        staging_root = os.path.normcase(
            os.path.realpath(os.path.abspath(capability.staging_root))
        )
        try:
            if os.path.commonpath((actual, staging_root)) != staging_root:
                raise ProtectedUpgradeRequired(
                    "private migration capability is bound to another staging root"
                )
        except ValueError as exc:
            raise ProtectedUpgradeRequired(
                "private migration capability staging root is invalid"
            ) from exc
        identity = capability.verify_identity()
        if (
            int(identity.get("volume_serial", capability.volume_serial))
            != capability.volume_serial
            or str(identity.get("file_id", capability.file_id)).upper()
            != capability.file_id.upper()
            or str(identity.get("sha256", capability.sha256)).upper()
            != capability.sha256.upper()
        ):
            raise ProtectedUpgradeRequired(
                "private migration capability file identity does not match"
            )

    def close_private_connection(self) -> None:
        """Close the deferred migration connection while its owner scope is held."""
        connection = self._connection
        if connection is None:
            return
        with self._lock:
            connection.close()
            self._connection = None

    def _open_shared_connection(self, *, private_migration: bool = False) -> None:
        """Open the shared GUI-thread connection.

        Kept in one place so a safe restoration can reopen it after the file has
        been replaced (Phase 8): the shared handle must be closed before an
        atomic ``os.replace`` over the database path, then reopened identically.

        The handle is only *published* (through
        :meth:`_publish_shared_connection`) -- and the
        ``shared_connection_broken`` marker cleared -- once it has opened and
        every initialization PRAGMA has been applied. A failed open therefore
        closes the half-initialized handle and leaves the previous handle and the
        broken marker exactly as they were, so a broken shared connection is
        never silently "repaired" by publishing an unusable handle (Phase 10B.1).
        """
        connection = sqlite3.connect(str(self.path), check_same_thread=False)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            if str(self.path) != ":memory:" and not private_migration:
                connection.execute("PRAGMA journal_mode = WAL")
        except BaseException:
            self._close_quietly(connection)
            raise
        # Only now is the new handle known-good (opened *and* initialized): the
        # controlled publication seam assigns it and clears the unusable marker
        # together, under ``_lock``. A failed open above left both the old handle
        # and the marker untouched.
        try:
            self._publish_shared_connection(connection)
        except BaseException:
            self._close_quietly(connection)
            raise

    def _publish_shared_connection(self, connection) -> None:
        """Publish a freshly opened, fully initialized shared handle (private).

        The *only* place ``self._connection`` is assigned and the *only* way the
        ``shared_connection_broken`` marker is cleared. It runs under ``_lock``,
        so a concurrent direct read observes either the previous handle or the
        new one -- never a half-published state -- and the marker is cleared only
        once the replacement is known-good. Deliberately not public: there is no
        setter for the read-only :attr:`connection` property, so no caller can
        bypass the open/reopen lifecycle and its lock order.
        """
        with self._lock:
            self._connection = connection
            self._shared_connection_broken = False
            self._shared_connection_uncertain = False

    def _reopen_shared_connection(self) -> None:
        """Controlled reopen: the supported way to clear :attr:`shared_connection_broken`.

        Acquires the complete lifecycle lock order - the in-process maintenance
        lease, then the cross-process database mutex, then ``_lock`` - so a
        reopen can never run while application writes (or another process) are
        active, and can never bypass the controlled publication seam. The actual
        replacement runs in :meth:`_reopen_shared_connection_locked`, which is
        also used by callers (``restore_from_backup``) that already hold the
        gates.
        """
        with self._writes.maintenance_lease():
            with self._cross_process_owned(CROSS_PROCESS_WRITE_TIMEOUT):
                self._drain_shared_readers(SHARED_READER_DRAIN_TIMEOUT)
                with self._lock:
                    self._reopen_shared_connection_locked()

    def _reopen_shared_connection_locked(self) -> None:
        """Safely replace the shared connection after an unrecoverable failure.

        The locked body of :meth:`_reopen_shared_connection`; the caller must
        already hold the maintenance lease, the cross-process mutex and
        ``_lock`` (locking order: lease -> mutex -> ``_lock``). Reopening is a
        controlled lifecycle with no application transaction in flight. It is
        refused while a nested ``transaction()`` context is active
        (``depth != 0``) and while a *healthy* handle is still inside a
        transaction -- otherwise live work could be silently discarded. A handle
        already marked broken is closed here: this locked body is the deferred,
        safe close point, since the maintenance lease has drained writers and no
        application transaction is in flight, so closing cannot race a direct
        read. The marker is cleared only once the replacement has opened and
        passed its initialization (see :meth:`_open_shared_connection`); a reopen
        that fails leaves the connection marked unusable rather than pretending it
        was repaired.
        """
        existing = getattr(self, "_connection", None)
        try:
            self._assert_shared_connection_can_reopen(existing)
        except BaseException:
            self._release_reader_admission()
            raise
        if existing is not None:
            self._shared_connection_broken = True
            try:
                existing.close()
            except BaseException:
                self._shared_connection_broken = True
                self._shared_connection_uncertain = True
                raise
            self._connection = None
        try:
            self._open_shared_connection()
        except BaseException:
            # The replacement could not be opened and initialized: the database
            # stays unusable rather than pretending the reopen repaired it.
            with self._lock:
                self._shared_connection_broken = True
                self._shared_connection_uncertain = True
            raise
        with self._readers_lock:
            self._permanently_closed = False
            self._readers_draining = False
            self._readers_lock.notify_all()

    def _assert_shared_connection_can_reopen(self, existing) -> None:
        if str(self.path) == ":memory:":
            raise SharedConnectionUnusable(
                "a :memory: database cannot be reopened without losing its data"
            )
        if getattr(self._txn_state, "depth", 0) != 0:
            raise SharedConnectionUnusable(
                "cannot reopen the shared connection while a transaction is active"
            )
        if (
            existing is not None
            and not self._shared_connection_broken
            and self._connection_in_transaction(existing)
        ):
            raise SharedConnectionUnusable(
                "cannot reopen the shared connection while a transaction is active"
            )

    def _assert_shared_connection_usable(self) -> None:
        """Refuse to use the shared connection while it is marked unusable.

        The central fail-closed check (Phase 10B.1) called by every shared-
        connection read/write/transaction entry point. Raises
        :class:`SharedConnectionUnusable` so a connection left unsafe by an
        earlier unrecoverable failure can never silently keep accepting work.
        """
        with self._readers_lock:
            if self._permanently_closed:
                raise SharedConnectionUnusable(
                    "the shared database connection has been permanently closed"
                )
            if self._shared_connection_uncertain or self._shared_connection_broken:
                raise SharedConnectionUnusable(
                    "the shared database connection was left in an unusable state by an "
                    "earlier unrecoverable failure; it must be reopened through the "
                    "controlled reopen before further use"
                )
            if self._readers_draining:
                raise SharedReadersBusy(
                    "a drain is in progress; new database readers are not allowed"
                )

    @property
    def shared_connection_broken(self) -> bool:
        """True when the shared connection is marked unusable."""
        return self._shared_connection_broken

    def _register_reader(self, *, allow_broken: bool = False) -> None:
        """Atomically enforce reader admission and take a reader lease."""
        with self._readers_lock:
            if self._permanently_closed:
                raise SharedConnectionUnusable(
                    "the shared database connection has been permanently closed"
                )
            if self._shared_connection_uncertain:
                raise SharedConnectionUnusable(
                    "the shared database connection state is uncertain"
                )
            if self._readers_draining:
                raise SharedReadersBusy(
                    "a drain is in progress; new database readers are not allowed"
                )
            if self._shared_connection_broken and not allow_broken:
                raise SharedConnectionUnusable(
                    "the shared database connection is unusable and must be reopened"
                )
            self._active_readers += 1

    def _register_reader_no_broken_check(self) -> None:
        """Take a recovery-read lease while still enforcing lifecycle gates."""
        self._register_reader(allow_broken=True)

    def _unregister_reader(self) -> None:
        with self._readers_lock:
            self._active_readers -= 1
            self._readers_lock.notify_all()

    def _release_reader_admission(self) -> None:
        with self._readers_lock:
            if not self._permanently_closed:
                self._readers_draining = False
            self._readers_lock.notify_all()

    def _drain_shared_readers(self, timeout: float | None = None) -> None:
        """Wait up to ``timeout`` seconds for all active readers to finish.

        Raises :class:`SharedReadersBusy` when readers have not drained before
        the deadline. A successful drain retains the closed admission gate for
        the lifecycle operation that owns it. Failed drains reopen admission.

        Called while holding the in-process maintenance lease (and optionally
        the cross-process mutex) but NOT holding ``_lock``: a finishing reader
        may need ``_lock`` to release its lease, so the drain must not hold it.
        """
        timeout = SHARED_READER_DRAIN_TIMEOUT if timeout is None else timeout
        with self._readers_lock:
            self._readers_draining = True
            self._readers_lock.notify_all()
            try:
                drained = self._readers_lock.wait_for(
                    lambda: self._active_readers == 0,
                    timeout=timeout,
                )
            except BaseException:
                if not self._permanently_closed:
                    self._readers_draining = False
                self._readers_lock.notify_all()
                raise
            if not drained:
                if not self._permanently_closed:
                    self._readers_draining = False
                self._readers_lock.notify_all()
                raise SharedReadersBusy(
                    f"shared-connection readers did not drain within {timeout:.1f}s; "
                    "the lifecycle operation was deferred"
                )

    @contextmanager
    def shared_read(self):
        """Yield the shared GUI connection under a reader lease.

        Phase 10K.1: every caller that may access the shared handle outside a
        full ``transaction()`` block must do so through this context manager so
        the reader count is tracked and ``close()`` / ``_reopen_shared_connection()``
        can wait for all readers to finish before physically touching the handle.

        Refused (raises :class:`SharedConnectionUnusable`) when the shared
        connection is marked unusable.  Refused (raises :class:`SharedReadersBusy`)
        while a drain is in progress (a close or reopen is waiting for readers to
        finish).
        """
        self._register_reader()
        try:
            # For :memory: databases the shared connection is used directly
            # (there is no independent file to open), held under _lock just as
            # read_connection / write_connection do.
            if self.path == Path(":memory:"):
                with self._lock:
                    yield self._connection
            else:
                yield self._connection
        finally:
            with self._readers_lock:
                self._active_readers -= 1
                self._readers_lock.notify_all()

    def _close_independent_connection(self, connection) -> None:
        """Close an independent connection, retaining it if the close fails.

        Phase 10K.3. On success the reader lease is released. If the underlying
        ``close`` raises, the handle may still be open, so it must not be
        unregistered: it is recorded in :attr:`_unresolved_connections` (with the
        failure) and its reader lease stays counted, so close / reopen / restore
        remain blocked and the handle is never silently lost. The failure is
        re-raised so the caller observes it.
        """
        try:
            connection.close()
        except BaseException as exc:
            with self._unresolved_lock:
                self._unresolved_connections.append(
                    UnresolvedConnection(connection, exc)
                )
            raise
        self._unregister_reader()

    def cleanup_unresolved_connections(self) -> int:
        """Retry closing every unresolved independent connection.

        Phase 10K.3. Returns the number of handles that are *still* unresolved
        (whose physical close failed again). Each handle that closes
        successfully is dropped from the registry and its reader lease released,
        so ``_active_readers`` returns to its correct value only once every
        handle is genuinely closed -- it is never decremented to make shutdown
        finish.
        """
        with self._unresolved_lock:
            pending = list(self._unresolved_connections)
        remaining: list[UnresolvedConnection] = []
        for record in pending:
            try:
                record.connection.close()
            except BaseException as exc:
                record.error = exc
                remaining.append(record)
            else:
                self._unregister_reader()
        with self._unresolved_lock:
            self._unresolved_connections = remaining
        return len(remaining)

    @property
    def connection(self):
        """The shared GUI connection, refusing use while it is marked unusable.

        Read-only: there is deliberately no setter. The handle is only ever
        replaced through the controlled publication seam
        (:meth:`_publish_shared_connection`), which the open/reopen lifecycle
        calls under its locks, so no caller can bypass that lifecycle and pin an
        unguarded handle. Reading this property is fail-closed (Phase 10J.3):
        while the connection is marked unusable a direct read raises
        :class:`SharedConnectionUnusable` instead of silently operating on a
        broken handle. Internal recovery/lifecycle code that must access the raw
        handle regardless of the marker uses ``self._connection`` directly.
        """
        self._assert_shared_connection_usable()
        return self._connection

    @property
    def write_coordinator(self) -> WriteCoordinator:
        """The in-process write coordinator gating every mutation (Phase 6)."""
        return self._writes

    @property
    def interactive_write_queue(self) -> BoundedWriteQueue:
        """Bounded queue for interactive writes deferred behind maintenance."""
        return self._write_queue

    @property
    def process_lock(self) -> DatabaseProcessLock | None:
        """The cross-process database mutex, or ``None`` for ``:memory:`` (Phase 7)."""
        return self._process_lock

    @property
    def shared_connection_broken(self) -> bool:
        """Whether an unrecoverable failure left the shared handle unusable.

        Set when a COMMIT failed and the follow-up rollback failed too, when a
        rollback returned without ending its transaction, or when a savepoint
        cleanup could not be verified, so the shared GUI connection could not be
        returned to a known state (Phase 10B.1). The shared handle is *marked* so
        every guarded access refuses it; its physical close is deferred to the
        controlled reopen / ``close`` (closing it while another thread may be
        mid-read would crash the interpreter). A worker-owned handle in the same
        situation is closed immediately without marking (Phase 10J.3).

        While set, every shared-connection read/write/transaction entry point -
        including a direct read through the guarded :attr:`connection` property -
        refuses to run, raising :class:`SharedConnectionUnusable`; the marker is
        cleared only by a successful controlled reopen
        (:meth:`_reopen_shared_connection`).
        """
        return self._shared_connection_broken

    def write_admission(self, timeout: float | None = None):
        """Acquire a normal write admission (see :class:`WriteCoordinator`)."""
        return self._writes.write_admission(timeout)

    @contextmanager
    def cross_process_lock(self, timeout: float | None = CROSS_PROCESS_WRITE_TIMEOUT):
        """Hold the cross-process mutex for the duration of the block.

        A no-op for ``:memory:`` (which has no cross-process identity). On a
        real database it acquires the Windows named mutex keyed by this file,
        waiting at most ``timeout`` seconds (``None`` waits indefinitely). A
        timeout raises :class:`ProcessLockTimeout`.

        The default is the *background* bound used by worker-owned write paths
        (``_explicit_transaction`` / ``_worker_transaction`` / Explorer's
        backfill). GUI-originated writes pass
        :data:`INTERACTIVE_CROSS_PROCESS_WRITE_TIMEOUT` (via
        :meth:`transaction`) and surface the timeout as a retryable
        :class:`DatabaseBusyError` rather than blocking the interface.

        Thread-affine: the block must be entered and exited on the same thread,
        which is why it is only ever used from the synchronous write entry
        points (``transaction`` / ``_explicit_transaction`` /
        ``_worker_transaction`` / Explorer's backfill) and from the maintenance
        lease, never handed to another thread.
        """
        if self._process_lock is None:
            yield None
            return
        with self._process_lock.hold(timeout):
            yield self._process_lock

    @staticmethod
    def peek_database_state(path: str | Path) -> DatabaseState:
        """Inspect a database read-only without creating or modifying it.

        Fail-closed: a missing file is reported as a fresh database, but an
        existing file that cannot be read (corrupt, wrong format, locked) is
        reported unreadable so callers refuse to open it for writing. The
        ``migration_bootstrap`` probe checks ``sqlite_master`` first, because
        legacy v1-v12 databases never created that table.
        """
        if str(path) == ":memory:":
            return DatabaseState(False, True, None, False, False)
        target = Path(path)
        if not target.exists():
            return DatabaseState(False, True, None, False, False)
        connection = None
        try:
            uri = f"{target.resolve().as_uri()}?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=5.0)
            connection.row_factory = sqlite3.Row
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            has_user_objects = connection.execute(_USER_OBJECTS_SQL).fetchone() is not None
            bootstrap_present = connection.execute(_BOOTSTRAP_TABLE_SQL).fetchone() is not None
            bootstrap_marker = (
                connection.execute(_BOOTSTRAP_ROW_SQL).fetchone() is not None
                if bootstrap_present
                else False
            )
            return DatabaseState(True, True, version, has_user_objects, bootstrap_marker)
        except sqlite3.DatabaseError:
            return DatabaseState(True, False, None, False, False)
        finally:
            if connection is not None:
                connection.close()

    def _assert_open_compatible(self, state: DatabaseState, *, allow: bool) -> None:
        if not state.readable:
            raise DatabaseUnreadable(
                f"Cannot read database {self.path}: it exists but is not readable "
                "(corrupt or locked); refusing to open it for writing."
            )
        if state.version is not None and state.version > SCHEMA_VERSION:
            raise NewerSchemaUnsupported(
                f"Database schema {state.version} is newer than supported {SCHEMA_VERSION}"
            )
        if requires_protected_upgrade(state) and not MIGRATION_UPGRADE_ENABLED and not allow:
            raise ProtectedUpgradeRequired(
                f"This database needs an upgrade to schema {SCHEMA_VERSION} that is not "
                "yet protected by a verified backup; refusing to migrate it."
            )

    def migrate(self, *, _allow_unprotected_upgrade: bool = False) -> None:
        self._assert_shared_connection_usable()
        allow = self._allow_unprotected_upgrade or _allow_unprotected_upgrade
        if str(self.path) != ":memory:":
            # Re-checked here (not only in ``__init__``) so a pre-existing handle
            # can never migrate a protected database, and so a test can pass the
            # override straight to ``migrate``.
            self._assert_open_compatible(self.peek_database_state(self.path), allow=allow)

        # Schema setup is exclusive maintenance: it takes the same lease as the
        # coverage/index maintenance so it can never interleave with a normal
        # application write. Its own ``_explicit_transaction`` calls are
        # privileged (same thread owns the lease) and never re-acquire admission.
        with self.maintenance_ownership():
            # ``current`` is only a fast-path hint; every transaction re-reads
            # the real version under its own write lock before acting on it.
            current = self.schema_version()
            if current < SCHEMA_VERSION and self._database_needs_backup():
                # An existing, populated database is about to be migrated: admit
                # the disk space and take a verified backup first. A refused
                # admission or a failed backup raises here, so the migration is
                # never run without its protection (Phase 8).
                self.check_maintenance_admission("schema migration")
                self._ensure_maintenance_backup("migration")
            self._apply_base_transaction()
            for version, step in self._migration_steps():
                if current < version:
                    self._run_migration_step(version, step)
            # Idempotent hot-fix index, kept unconditional (as it always has been)
            # so it exists after any startup; it runs in its own explicit
            # transaction.
            with self._explicit_transaction():
                self._execute_script(
                    """
                    CREATE INDEX IF NOT EXISTS idx_imported_games_analyzed_game_id
                    ON imported_games(analyzed_game_id);
                    """
                )
            if self.schema_version() >= SCHEMA_VERSION:
                self._validate_maintenance_metadata()
                # The pre-v10 coverage pass is deferred out of ``_migrate_v10`` so
                # it never rewrites the whole corpus in one migration transaction.
                # ``migrate`` only establishes the durable coverage state and
                # returns: the batched pass itself runs off the startup path on
                # the maintenance worker.
                self._establish_coverage_reconciliation()

    def _migrate_v9_through_v13_locked(self) -> None:
        """Run the shared v9-v13 migration steps while maintenance owns the run.

        This is internal migration logic for the private, run-authorized
        entrypoint and the public migration front door. It intentionally has no
        override parameter: callers must already hold :meth:`maintenance_ownership`
        and supply the run protection required for existing databases.
        """
        self._assert_shared_connection_usable()
        capability = self._private_migration_capability
        if capability is not None:
            capability.verify_identity()
        for version, step in self._migration_steps():
            if version >= 9:
                if capability is not None:
                    capability.verify_identity()
                self._run_migration_step(version, step)
                if capability is not None:
                    capability.verify_identity()

        # Idempotent hot-fix index, kept unconditional (as it always has been)
        # so it exists after any startup.
        if capability is not None:
            capability.verify_identity()
        with self._explicit_transaction():
            self._execute_script(
                """
                CREATE INDEX IF NOT EXISTS idx_imported_games_analyzed_game_id
                ON imported_games(analyzed_game_id);
                """
            )
        if capability is not None:
            capability.verify_identity()
        if self.schema_version() >= SCHEMA_VERSION:
            if capability is not None:
                capability.verify_identity()
            self._validate_maintenance_metadata()
            self._establish_coverage_reconciliation()
            if capability is not None:
                capability.verify_identity()

    def _apply_base_transaction(self) -> None:
        """Base schema (version 1), decided under the write lock, in its own transaction.

        The pre-transaction version is never trusted: a concurrent instance may
        already have completed the whole migration, in which case this becomes a
        no-op and ``user_version`` is never written back to 1. The base schema is
        idempotent and must not be version-gated, because a legacy database can
        report a ``user_version`` while still missing base objects.
        """
        with self._explicit_transaction():
            locked = int(self._connection.execute("PRAGMA user_version").fetchone()[0])
            if locked > SCHEMA_VERSION:
                raise NewerSchemaUnsupported(
                    f"Database schema {locked} is newer than supported {SCHEMA_VERSION}"
                )
            has_objects = self._has_user_objects()
            needs_base = locked < 1 or self._base_objects_missing()
            if needs_base:
                self._migrate_base(bootstrap=(locked < 1 and not has_objects))
            if locked < 1:
                self._connection.execute("PRAGMA user_version = 1")

    def _has_user_objects(self) -> bool:
        return self._connection.execute(_USER_OBJECTS_SQL).fetchone() is not None

    def _base_objects_missing(self) -> bool:
        present = {
            row[0]
            for row in self._connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        return not set(_BASE_TABLES) <= present

    def _migration_steps(self):
        """Ordered ``(version, step)`` pairs; each runs in its own transaction.

        Base schema is version 1 and is applied by :meth:`_apply_base_transaction`;
        it is deliberately absent here so it is never applied twice.
        """
        return (
            (2, self._migrate_v2),
            (3, self._migrate_v3),
            (4, self._migrate_v4),
            (5, self._migrate_v5),
            (6, self._migrate_v6),
            (7, self._migrate_v7),
            (8, self._migrate_v8),
            (9, self._migrate_v9),
            (10, self._migrate_v10),
            (11, self._migrate_v11),
            (12, self._migrate_v12),
            (13, self._migrate_v13),
        )

    def _run_migration_step(self, version: int, step) -> None:
        """Run one step and stamp ``user_version`` in the same commit.

        The version is re-read under the write lock. A newer-than-supported
        version is rejected *before* an already-applied step is skipped; a step
        at or below the stored version is already applied and is skipped, so a
        concurrent instance that raced ahead is never undone. A failure rolls
        back only this step; earlier committed steps and their ``user_version``
        markers survive, so a restart resumes from the failed version.
        """
        with self._explicit_transaction() as connection:
            locked = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if locked > SCHEMA_VERSION:
                raise NewerSchemaUnsupported(
                    f"Database schema {locked} is newer than supported {SCHEMA_VERSION}"
                )
            if locked >= version:
                return
            step()
            connection.execute(f"PRAGMA user_version = {version}")

    def _execute_script(self, script: str) -> None:
        """Run a multi-statement DDL script one statement at a time.

        ``executescript`` is never used on a migration boundary because it
        implicitly commits any open transaction.
        """
        for statement in _split_statements(script):
            self._connection.execute(statement)

    def _migrate_base(self, *, bootstrap: bool = False) -> None:
        """Create the base schema; ``bootstrap`` adds the durable fresh-install marker.

        The marker is written only while creating a genuinely fresh database (no
        pre-existing user objects) in the same transaction as the base DDL and
        the ``user_version = 1`` stamp. It lets an interrupted fresh install
        resume without weakening protection for an existing user database, and
        is removed atomically when v13 completes.
        """
        self._execute_script(
            """
            CREATE TABLE IF NOT EXISTS games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                white TEXT NOT NULL,
                black TEXT NOT NULL,
                result TEXT NOT NULL,
                initial_fen TEXT NOT NULL,
                pgn TEXT NOT NULL,
                variant TEXT NOT NULL DEFAULT 'Atomic',
                source TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS move_analyses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                ply INTEGER NOT NULL,
                position_fen TEXT NOT NULL,
                move_uci TEXT NOT NULL,
                san TEXT NOT NULL,
                best_move TEXT NOT NULL,
                eval_before INTEGER NOT NULL,
                eval_after INTEGER NOT NULL,
                eval_loss INTEGER NOT NULL,
                variations_json TEXT NOT NULL,
                explanation TEXT NOT NULL,
                classification TEXT NOT NULL,
                mistake_category TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(game_id, ply)
            );

            CREATE TABLE IF NOT EXISTS quizzes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                mode TEXT NOT NULL,
                difficulty TEXT NOT NULL,
                source_move_id INTEGER REFERENCES move_analyses(id) ON DELETE SET NULL,
                position_fen TEXT NOT NULL,
                best_move TEXT NOT NULL,
                played_move TEXT NOT NULL,
                explanation TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS quiz_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
                attempted_move TEXT NOT NULL,
                correct INTEGER NOT NULL,
                score INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS explanation_cache (
                cache_key TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                response TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_move_analyses_game
                ON move_analyses(game_id, ply);
            CREATE INDEX IF NOT EXISTS idx_move_analyses_classification
                ON move_analyses(classification);
            CREATE INDEX IF NOT EXISTS idx_move_analyses_category
                ON move_analyses(mistake_category);
            CREATE INDEX IF NOT EXISTS idx_quiz_attempts_quiz
                ON quiz_attempts(quiz_id);

            CREATE TABLE IF NOT EXISTS migration_bootstrap (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                bootstrapped_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        if bootstrap:
            self._connection.execute("INSERT OR IGNORE INTO migration_bootstrap(id) VALUES (1)")

    def _migrate_v2(self) -> None:
        self._execute_script(
            """
            CREATE TABLE IF NOT EXISTS import_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_kind TEXT NOT NULL,
                source_name TEXT NOT NULL,
                status TEXT NOT NULL,
                total_games INTEGER NOT NULL DEFAULT 0,
                processed_games INTEGER NOT NULL DEFAULT 0,
                imported_games INTEGER NOT NULL DEFAULT 0,
                skipped_games INTEGER NOT NULL DEFAULT 0,
                positions_added INTEGER NOT NULL DEFAULT 0,
                checkpoint TEXT,
                error TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS imported_games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL REFERENCES import_jobs(id) ON DELETE CASCADE,
                source_kind TEXT NOT NULL,
                source_game_id TEXT,
                white TEXT,
                black TEXT,
                result TEXT NOT NULL,
                variant TEXT NOT NULL,
                played_at INTEGER,
                pgn_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS imported_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_id INTEGER NOT NULL REFERENCES imported_games(id) ON DELETE CASCADE,
                ply INTEGER NOT NULL,
                fen TEXT NOT NULL UNIQUE,
                played_move TEXT NOT NULL,
                result TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_imported_positions_game
                ON imported_positions(game_id, ply);
            CREATE INDEX IF NOT EXISTS idx_import_jobs_status
                ON import_jobs(status, id);
            """
        )
        quiz_columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(quizzes)").fetchall()
        }
        if "source_kind" not in quiz_columns:
            self._connection.execute(
                "ALTER TABLE quizzes ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'mistake'"
            )
        if "source_position_id" not in quiz_columns:
            self._connection.execute(
                """
                ALTER TABLE quizzes
                ADD COLUMN source_position_id INTEGER REFERENCES imported_positions(id) ON DELETE SET NULL
                """
            )
        self._connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_quizzes_source_position
            ON quizzes(source_position_id)
            WHERE source_position_id IS NOT NULL
            """
        )

    def _migrate_v3(self) -> None:
        self._execute_script(
            """
            CREATE TABLE IF NOT EXISTS game_players (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                color TEXT NOT NULL,
                username TEXT NOT NULL,
                UNIQUE(game_id, color)
            );
            CREATE INDEX IF NOT EXISTS idx_game_players_game ON game_players(game_id, color);
            """
        )
        quiz_columns = {row[1] for row in self._connection.execute("PRAGMA table_info(quizzes)").fetchall()}
        if "player_color" not in quiz_columns:
            self._connection.execute(
                "ALTER TABLE quizzes ADD COLUMN player_color TEXT"
            )
        if "source_white" not in quiz_columns:
            self._connection.execute(
                "ALTER TABLE quizzes ADD COLUMN source_white TEXT"
            )
        if "source_black" not in quiz_columns:
            self._connection.execute(
                "ALTER TABLE quizzes ADD COLUMN source_black TEXT"
            )
        if "source_result" not in quiz_columns:
            self._connection.execute(
                "ALTER TABLE quizzes ADD COLUMN source_result TEXT"
            )
        if "san" not in quiz_columns:
            self._connection.execute(
                "ALTER TABLE quizzes ADD COLUMN san TEXT"
            )
        if "engine_data" not in quiz_columns:
            self._connection.execute(
                "ALTER TABLE quizzes ADD COLUMN engine_data TEXT"
            )
        self._connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_quizzes_player_color
            ON quizzes(player_color)
            """
        )
        self._connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_quizzes_source_kind_player
            ON quizzes(source_kind, player_color)
            """
        )

    def _migrate_v4(self) -> None:
        imported_cols = {
            row[1] for row in self._connection.execute("PRAGMA table_info(imported_games)").fetchall()
        }
        if "pgn" not in imported_cols:
            self._connection.execute("ALTER TABLE imported_games ADD COLUMN pgn TEXT")
        if "analyzed_game_id" not in imported_cols:
            self._connection.execute(
                """
                ALTER TABLE imported_games
                ADD COLUMN analyzed_game_id INTEGER REFERENCES games(id) ON DELETE SET NULL
                """
            )
        quiz_cols = {
            row[1] for row in self._connection.execute("PRAGMA table_info(quizzes)").fetchall()
        }
        if "mistake_category" not in quiz_cols:
            self._connection.execute("ALTER TABLE quizzes ADD COLUMN mistake_category TEXT")
        attempt_cols = {
            row[1] for row in self._connection.execute("PRAGMA table_info(quiz_attempts)").fetchall()
        }
        if "eval_loss" not in attempt_cols:
            self._connection.execute(
                "ALTER TABLE quiz_attempts ADD COLUMN eval_loss INTEGER NOT NULL DEFAULT 0"
            )
        if "classification" not in attempt_cols:
            self._connection.execute("ALTER TABLE quiz_attempts ADD COLUMN classification TEXT")
        if "used_hint" not in attempt_cols:
            self._connection.execute(
                "ALTER TABLE quiz_attempts ADD COLUMN used_hint INTEGER NOT NULL DEFAULT 0"
            )
        self._connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_imported_games_players
            ON imported_games(white, black)
            """
        )
        self._connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_quizzes_category
            ON quizzes(mistake_category)
            """
        )

    def _migrate_v5(self) -> None:
        imp_cols = {
            row[1] for row in self._connection.execute("PRAGMA table_info(imported_games)").fetchall()
        }
        for col in ("white_elo", "black_elo", "time_control", "site", "date_played"):
            if col not in imp_cols:
                self._connection.execute(f"ALTER TABLE imported_games ADD COLUMN {col} TEXT")

    def _migrate_v6(self) -> None:
        move_cols = {
            row[1] for row in self._connection.execute("PRAGMA table_info(move_analyses)").fetchall()
        }
        if "player_username" not in move_cols:
            self._connection.execute("ALTER TABLE move_analyses ADD COLUMN player_username TEXT")
        if "account_source" not in move_cols:
            self._connection.execute("ALTER TABLE move_analyses ADD COLUMN account_source TEXT")
        if "is_main_player" not in move_cols:
            self._connection.execute(
                "ALTER TABLE move_analyses ADD COLUMN is_main_player INTEGER NOT NULL DEFAULT 0"
            )
        self._connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_move_analyses_player_scope
            ON move_analyses(is_main_player, player_username)
            """
        )

    def _migrate_v7(self) -> None:
        """Persist quiz completion and a stable puzzle identity on each quiz.

        ``completed_at`` records that a puzzle was fully solved so it stays solved
        across restarts independently of the attempts table, and ``puzzle_key`` is
        a deterministic identifier (position + played move) that lets the same
        puzzle be recognised even when it could be generated through different
        paths. Existing rows are backfilled in place; no history is deleted.
        """
        quiz_cols = {
            row[1] for row in self._connection.execute("PRAGMA table_info(quizzes)").fetchall()
        }
        if "completed_at" not in quiz_cols:
            self._connection.execute("ALTER TABLE quizzes ADD COLUMN completed_at TEXT")
        if "puzzle_key" not in quiz_cols:
            self._connection.execute("ALTER TABLE quizzes ADD COLUMN puzzle_key TEXT")
        self._connection.execute(
            """
            UPDATE quizzes
            SET puzzle_key = position_fen || '|' || played_move
            WHERE puzzle_key IS NULL OR puzzle_key = ''
            """
        )
        # A quiz that already has a correct attempt is treated as completed so the
        # migration never resurrects previously solved puzzles.
        self._connection.execute(
            """
            UPDATE quizzes
            SET completed_at = COALESCE(completed_at, created_at)
            WHERE completed_at IS NULL
              AND EXISTS (
                  SELECT 1 FROM quiz_attempts a WHERE a.quiz_id = quizzes.id AND a.correct = 1
              )
            """
        )
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_quizzes_puzzle_key ON quizzes(puzzle_key)"
        )
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_quizzes_completed ON quizzes(completed_at)"
        )

    def _migrate_v8(self) -> None:
        """Create the dedicated, history-preserving Atomic Explorer index."""
        self._execute_script(
            """
            CREATE TABLE IF NOT EXISTS explorer_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_id INTEGER NOT NULL REFERENCES imported_games(id) ON DELETE CASCADE,
                ply INTEGER NOT NULL CHECK (ply >= 0),
                position_key TEXT NOT NULL,
                fen TEXT NOT NULL,
                played_move TEXT,
                played_san TEXT,
                result TEXT NOT NULL,
                halfmove_clock INTEGER NOT NULL,
                fullmove_number INTEGER NOT NULL,
                repetition_count INTEGER NOT NULL,
                history_known INTEGER NOT NULL CHECK (history_known IN (0, 1)),
                first_occurrence INTEGER NOT NULL CHECK (first_occurrence IN (0, 1)),
                UNIQUE(game_id, ply)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_explorer_first_game_key
                ON explorer_positions(game_id, position_key)
                WHERE first_occurrence = 1;
            CREATE INDEX IF NOT EXISTS idx_explorer_position_key
                ON explorer_positions(position_key, first_occurrence, game_id);
            CREATE INDEX IF NOT EXISTS idx_explorer_game_ply
                ON explorer_positions(game_id, ply);
            CREATE TABLE IF NOT EXISTS explorer_index_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_game_id INTEGER NOT NULL DEFAULT 0,
                backfill_status TEXT NOT NULL DEFAULT 'pending',
                backfill_error TEXT,
                generation INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT OR IGNORE INTO explorer_index_state(id) VALUES (1);
            """
        )

    def _migrate_v9(self) -> None:
        """Add indexes for query patterns that dominate a large corpus.

        These cover the filters and orderings the application actually issues once
        the corpus grows into the hundreds of thousands of games: Explorer metadata
        filters (source/result/variant), case-insensitive player-name lookups,
        the ``played_at`` ordering used by several game listings and rating
        lookups, the training candidate scan, and quiz-to-source lookups. The
        expression indexes match the exact ``LOWER(COALESCE(...))`` predicates
        used by the repositories so they remain index-usable.
        """
        self._execute_script(
            """
            CREATE INDEX IF NOT EXISTS idx_imported_games_source_kind
                ON imported_games(source_kind);
            CREATE INDEX IF NOT EXISTS idx_imported_games_result
                ON imported_games(result);
            CREATE INDEX IF NOT EXISTS idx_imported_games_variant
                ON imported_games(variant);
            CREATE INDEX IF NOT EXISTS idx_imported_games_played_at
                ON imported_games(COALESCE(played_at, 0) DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_imported_games_white_lower
                ON imported_games(LOWER(COALESCE(white, '')));
            CREATE INDEX IF NOT EXISTS idx_imported_games_black_lower
                ON imported_games(LOWER(COALESCE(black, '')));
            CREATE INDEX IF NOT EXISTS idx_move_analyses_training
                ON move_analyses(eval_loss DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_quizzes_source_move_id
                ON quizzes(source_move_id);
            """
        )

    def _migrate_v10(self) -> None:
        """Track per-game Explorer index coverage (schema version 10).

        Before v10 the resumable backfill advanced a single high-water cursor
        (``explorer_index_state.last_game_id``) that the importer never moved, so
        a corpus whose games were already indexed inline by an import still
        reported ``backfill_status = 'pending'`` and its PGNs were re-parsed on
        the first Explorer visit. A cursor cannot express "game X is unindexed
        while a later game Y is indexed", so coverage is recorded per game.

        ``explorer_indexed`` is 0 while a game still needs indexing, 1 once its
        Explorer rows exist, and 2 when indexing was attempted but is not
        possible (no stored PGN, or an unparseable one).

        This step only adds the column and its lookup index. Flagging the games
        that already have Explorer rows would rewrite an arbitrarily large
        ``imported_games`` table inside a single migration transaction, so that
        work is deferred to the durable, batched :meth:`reconcile_coverage_batch`,
        which records its results and its checkpoint together and can be
        interrupted and resumed without re-parsing an already-indexed PGN.
        """
        columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(imported_games)")
        }
        if "explorer_indexed" not in columns:
            self._connection.execute(
                "ALTER TABLE imported_games ADD COLUMN explorer_indexed INTEGER NOT NULL DEFAULT 0"
            )
        self._connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_imported_games_explorer_indexed
            ON imported_games(explorer_indexed, id)
            """
        )

    def _migrate_v11(self) -> None:
        """Reserved for the game-ordered position-key index (schema version 11).

        Historically this step rebuilt ``idx_explorer_position_key`` as
        ``(position_key, first_occurrence, game_id)`` with a synchronous
        ``DROP INDEX`` / ``CREATE INDEX``. That rebuild rewrote a
        multi-gigabyte index inside the startup migration and blocked the GUI
        thread, so the reorder is no longer performed here: the legacy index is
        left in place and the covering index is built lazily off the startup
        path as a shadow index (see :meth:`build_shadow_explorer_index`). The
        step is kept so the ``user_version`` sequence is unchanged for existing
        databases.
        """

    def _migrate_v12(self) -> None:
        """Reserved for the covering position-key index (schema version 12).

        Historically this step rebuilt ``idx_explorer_position_key`` as the
        six-column covering index with a synchronous ``DROP INDEX`` /
        ``CREATE INDEX``. Deferring it keeps ``Database.migrate()`` from
        building the large covering index on the startup path: an existing
        covering index is adopted and a legacy index is retained until the
        shadow build is verified and published. The step is kept so the
        ``user_version`` sequence is unchanged for existing databases.
        """

    def _migrate_v13(self) -> None:
        """Introduce the durable migration-maintenance metadata (schema version 13).

        Creates the singleton ``migration_maintenance`` row in its pending state
        and advances it to ``schema_ready`` once the essential schema is in place.
        The fresh-install ``migration_bootstrap`` marker is dropped here, in the
        same transaction, because its job is done once v13 commits.

        ``migration_bootstrap`` is created with ``IF NOT EXISTS`` before the
        ``DELETE``: healthy v1-v12 databases skip ``_migrate_base`` and therefore
        never created that table, so a bare ``DELETE`` would fail on them.
        """
        self._execute_script(
            f"""
            CREATE TABLE IF NOT EXISTS migration_maintenance (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                target_version INTEGER NOT NULL,
                state TEXT NOT NULL,
                backup_path TEXT,
                backup_verified INTEGER,
                owner TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            INSERT OR IGNORE INTO migration_maintenance(id, target_version, state)
            VALUES (1, {SCHEMA_VERSION}, 'schema_pending');

            CREATE TABLE IF NOT EXISTS migration_bootstrap (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                bootstrapped_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            DELETE FROM migration_bootstrap WHERE id = 1;
            """
        )
        self._connection.execute(
            """
            UPDATE migration_maintenance
            SET state = 'schema_ready', updated_at = CURRENT_TIMESTAMP
            WHERE id = 1 AND state = 'schema_pending'
            """
        )

    def clear_mistakes_data(self) -> None:
        # Migration-maintenance metadata is deliberately preserved: this reset
        # only clears user data, never the durable migration state. The reset
        # barrier cancels cancellable maintenance and waits for maintenance and
        # in-flight writers to finish before the deletes run, so a reset can
        # never race coverage or index maintenance.
        with self._writes.reset_barrier():
            # A reset runs off the GUI thread (a worker) and may legitimately
            # wait for another instance, so it keeps the longer background bound.
            with self.transaction(timeout=CROSS_PROCESS_WRITE_TIMEOUT) as connection:
                connection.execute("DELETE FROM quiz_attempts")
                connection.execute("DELETE FROM quizzes")
                connection.execute("DELETE FROM move_analyses")
                connection.execute("UPDATE imported_games SET analyzed_game_id = NULL")
                connection.execute("DELETE FROM games")

    def clear_all_data(self) -> None:
        # Migration-maintenance metadata is deliberately preserved: this reset
        # only clears user data, never the durable migration state. The reset
        # barrier cancels cancellable maintenance and waits for maintenance and
        # in-flight writers to finish before the deletes run, so a reset can
        # never race coverage or index maintenance.
        with self._writes.reset_barrier():
            # A reset runs off the GUI thread (a worker) and may legitimately
            # wait for another instance, so it keeps the longer background bound.
            with self.transaction(timeout=CROSS_PROCESS_WRITE_TIMEOUT) as connection:
                connection.execute("DELETE FROM quiz_attempts")
                connection.execute("DELETE FROM quizzes")
                connection.execute("DELETE FROM move_analyses")
                connection.execute("DELETE FROM imported_positions")
                connection.execute("DELETE FROM explorer_positions")
                connection.execute(
                    """
                    UPDATE explorer_index_state
                    SET last_game_id = 0, backfill_status = 'pending',
                        backfill_error = NULL, generation = generation + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                    """
                )
                connection.execute("DELETE FROM imported_games")
                connection.execute("DELETE FROM import_jobs")
                connection.execute("DELETE FROM games")
                connection.execute("DELETE FROM explanation_cache")

    def schema_version(self) -> int:
        self._assert_shared_connection_usable()
        return int(self._connection.execute("PRAGMA user_version").fetchone()[0])

    def schema_compatibility_ready(self) -> bool:
        """Whether normal application startup may proceed.

        The essential schema must be at the required version and, at v13, the
        durable migration-maintenance metadata must exist and be valid. Explorer
        index-maintenance completion is tracked separately by the state machine
        and does not block starting on a compatible schema. Raises
        :class:`MigrationError` when the metadata is missing or malformed.
        """
        if self.schema_version() < SCHEMA_VERSION:
            return False
        self._validate_maintenance_metadata()
        return True

    def migration_state(self) -> str | None:
        """The durable maintenance state, or ``None`` when it is not available.

        Read-only convenience for the GUI: a database below v13 (or one whose
        metadata cannot be read) has no state to report, so this returns ``None``
        instead of raising, letting a status display degrade gracefully.
        """
        self._assert_shared_connection_usable()
        try:
            return self._read_state_on(self._connection)
        except (MigrationError, sqlite3.DatabaseError):
            return None

    def _validate_maintenance_metadata(self) -> None:
        """Validate the ``migration_maintenance`` singleton, fail-closed.

        A missing table or column, a wrong ``target_version``, an invalid state
        or an invalid ``backup_verified`` value is surfaced as a controlled
        :class:`MigrationError` rather than a raw ``sqlite3`` error.
        """
        try:
            present = self._connection.execute(_MAINTENANCE_TABLE_SQL).fetchone() is not None
            if not present:
                raise MigrationError("migration_maintenance table is missing")
            columns = {
                row[1]
                for row in self._connection.execute(
                    "PRAGMA table_info(migration_maintenance)"
                ).fetchall()
            }
            missing = _MAINTENANCE_COLUMNS - columns
            if missing:
                raise MigrationError(
                    f"migration_maintenance is missing columns: {sorted(missing)}"
                )
            rows = self._connection.execute(
                """
                SELECT id, target_version, state, backup_verified, attempts
                FROM migration_maintenance
                """
            ).fetchall()
            if len(rows) != 1:
                raise MigrationError(
                    f"migration_maintenance must hold exactly one row, found {len(rows)}"
                )
            row = rows[0]
            if int(row["id"]) != 1:
                raise MigrationError(
                    f"migration_maintenance singleton id must be 1, found {row['id']}"
                )
            if int(row["target_version"]) != SCHEMA_VERSION:
                raise MigrationError(
                    "migration_maintenance target_version must be "
                    f"{SCHEMA_VERSION}, found {row['target_version']}"
                )
            if row["state"] not in MIGRATION_STATES:
                raise MigrationError(f"migration_maintenance has invalid state {row['state']!r}")
            backup_verified = row["backup_verified"]
            if backup_verified is not None and int(backup_verified) not in (0, 1):
                raise MigrationError(
                    f"migration_maintenance has invalid backup_verified {backup_verified!r}"
                )
            if row["attempts"] is None or int(row["attempts"]) < 0:
                raise MigrationError(
                    f"migration_maintenance has invalid attempts {row['attempts']!r}"
                )
        except (sqlite3.DatabaseError, ValueError, TypeError) as exc:
            raise MigrationError(f"migration_maintenance metadata is unreadable: {exc}") from exc

    def _read_migration_state(self) -> str:
        try:
            row = self._connection.execute(
                "SELECT state FROM migration_maintenance WHERE id = 1"
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise MigrationError(f"migration_maintenance metadata is unreadable: {exc}") from exc
        if row is None:
            raise MigrationError("migration_maintenance singleton row is missing")
        state = row["state"]
        if state not in MIGRATION_STATES:
            raise MigrationError(f"unknown migration state {state!r}")
        return state

    def _advance_migration_state(
        self, target: str, *, error: str | None = None, bump_attempts: bool = False
    ) -> None:
        """Move the maintenance state machine one legal step on the shared handle.

        An unknown stored state or an unlisted transition raises a controlled
        :class:`MigrationError` / :class:`IllegalMigrationTransition`; a
        self-transition is always permitted.
        """
        with self._explicit_transaction() as connection:
            self._advance_migration_state_on(
                connection, target, error=error, bump_attempts=bump_attempts
            )

    @staticmethod
    def _advance_migration_state_on(
        connection,
        target: str,
        *,
        error: str | None = None,
        bump_attempts: bool = False,
    ) -> None:
        """Validate and apply one state transition on ``connection``.

        The transaction is owned by the caller: this only reads the current
        state, enforces the legal edge and writes the new state, so a coverage
        batch can fold the transition into its own atomic batch+checkpoint
        transaction on either the shared handle or a worker-owned one.
        """
        if target not in MIGRATION_STATES:
            raise IllegalMigrationTransition(f"unknown target state {target!r}")
        row = connection.execute(
            "SELECT state, attempts FROM migration_maintenance WHERE id = 1"
        ).fetchone()
        if row is None:
            raise MigrationError("migration_maintenance singleton row is missing")
        stored = row["state"]
        if stored not in MIGRATION_STATES:
            raise MigrationError(f"unknown stored migration state {stored!r}")
        if target != stored and target not in MIGRATION_TRANSITIONS[stored]:
            raise IllegalMigrationTransition(
                f"illegal migration transition {stored!r} -> {target!r}"
            )
        attempts = int(row["attempts"]) + (1 if bump_attempts else 0)
        connection.execute(
            """
            UPDATE migration_maintenance
            SET state = ?, attempts = ?,
                last_error = COALESCE(?, last_error),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            (target, attempts, error),
        )

    def cancel_migration(self, *, reason: str) -> None:
        """Cancel an in-progress maintenance phase, if one is running.

        Every state has an explicit cancellation target, so this never raises
        ``KeyError``. Cancelling an idle or terminal state is a no-op; a running
        phase returns to its pending state.
        """
        stored = self._read_migration_state()
        target = MIGRATION_CANCEL_TARGETS.get(stored)
        if target is None:
            raise MigrationError(f"no cancellation target for state {stored!r}")
        if target == stored:
            return
        self._advance_migration_state(target, error=reason, bump_attempts=True)

    # ------------------------------------------------------------------ #
    # Explorer coverage reconciliation
    # ------------------------------------------------------------------ #

    def coverage_reconciliation_owns_cursor(self, connection=None) -> bool:
        """Whether coverage reconciliation currently owns the resumable cursor.

        True only while the maintenance state machine is in a coverage state.
        While true the normal Explorer PGN backfill must not run: it would race
        the reconciliation over the shared cursor and the per-game coverage
        flags. A database below the current schema version cannot be reconciled
        and reports False.

        ``connection`` lets a worker-owned connection make this check without
        touching the shared GUI-thread handle; when omitted the shared
        connection is used.
        """
        if connection is None:
            self._assert_shared_connection_usable()
        reader = self._connection if connection is None else connection
        try:
            return self._read_state_on(reader) in _COVERAGE_STATES
        except (MigrationError, sqlite3.DatabaseError):
            # A missing migration_maintenance table (a database below v13) or
            # malformed metadata means reconciliation cannot own the cursor.
            return False

    def coverage_reconciliation_needed(self) -> bool:
        """Whether the durable pre-v10 coverage reconciliation still has work.

        True while the state machine sits in a coverage state (an interrupted
        reconciliation that must be resumed), or while a database that has just
        reached ``schema_ready`` still holds an already-indexed game whose
        ``explorer_indexed`` flag is unset. A fresh install and a legacy database
        whose coverage was already recorded are False, so a completed migration
        never repeats the pass unnecessarily.
        """
        self._assert_shared_connection_usable()
        return self._coverage_reconciliation_needed_on(self._connection)

    def _coverage_reconciliation_needed_on(self, connection) -> bool:
        """Connection-aware :meth:`coverage_reconciliation_needed`.

        Lets the maintenance worker decide whether a resumed pass is required
        from its own handle, without touching the shared GUI-thread connection.
        """
        try:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        except sqlite3.DatabaseError:
            return False
        if version < SCHEMA_VERSION:
            return False
        try:
            state = self._read_state_on(connection)
        except MigrationError:
            return False
        if state in _COVERAGE_STATES:
            return True
        if state == "schema_ready":
            return self._has_uncovered_indexed_game(connection)
        return False

    def _establish_coverage_reconciliation(self) -> None:
        """Durably record that a pre-v10 coverage pass is still required, then return.

        A database that has just reached ``schema_ready`` while still holding
        already-indexed games whose coverage flag is unset is moved to
        ``coverage_pending`` so the requirement is persisted without touching the
        corpus. The batch work itself runs off the startup path on the maintenance
        worker (see :meth:`drive_coverage_reconciliation`). A database already in
        a coverage state, or one with nothing to reconcile, is left untouched, so
        ``migrate`` never loops over the corpus.
        """
        try:
            state = self._read_migration_state()
        except MigrationError:
            return
        if state != "schema_ready":
            return
        with self._explicit_transaction() as connection:
            if self._has_uncovered_indexed_game(connection):
                self._advance_migration_state_on(connection, "coverage_pending")

    def reconcile_coverage_batch(
        self, *, limit: int = _COVERAGE_BATCH_LIMIT, connection=None
    ) -> CoverageProgress:
        """Reconcile one bounded batch of already-indexed games, durably.

        The batch marks the games in a deterministic keyset window
        (``id > last_game_id ORDER BY id LIMIT n``) that already have Explorer
        rows as covered (``explorer_indexed = 1``), commits the exact number of
        marks and the advanced checkpoint together, and only reports completion
        once no already-indexed game is left unmarked anywhere in the corpus.
        Nothing is loaded whole: the window, the index probe and the completion
        check are all bounded.

        Re-entrant and resumable: an interruption rolls the whole batch back
        (marks, checkpoint and state move together), so a restart resumes from the
        last committed checkpoint and never skips or double-processes a game. The
        first batch drives ``schema_ready -> coverage_pending -> coverage_running``;
        the last resets the checkpoint and drives ``coverage_running ->
        index_pending`` in the same transaction, handing a clean cursor back to the
        resumable backfill.

        ``connection`` is the worker-owned handle the maintenance worker runs the
        pass on; when omitted the shared GUI-thread connection is used under the
        migration-owned transaction. Either way the batch, its checkpoint and its
        state transition commit atomically.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if connection is not None:
            with self._worker_transaction(connection):
                return self._reconcile_coverage_batch_on(connection, limit)
        with self._explicit_transaction() as shared:
            return self._reconcile_coverage_batch_on(shared, limit)

    def _reconcile_coverage_batch_on(self, connection, limit: int) -> CoverageProgress:
        """Body of one coverage batch; the caller owns the transaction."""
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version < SCHEMA_VERSION:
            raise MigrationError(
                f"coverage reconciliation requires schema version {SCHEMA_VERSION}, "
                f"found {version}"
            )
        state = self._read_state_on(connection)
        if state == "schema_ready":
            if not self._has_uncovered_indexed_game(connection):
                # Nothing to reconcile: leave the state untouched so a healthy
                # or fresh database is never disturbed.
                return CoverageProgress(0, True, self._coverage_cursor(connection))
            self._advance_migration_state_on(connection, "coverage_pending")
            state = "coverage_pending"
        if state == "coverage_pending":
            self._advance_migration_state_on(
                connection, "coverage_running", bump_attempts=True
            )
            state = "coverage_running"
        if state != "coverage_running":
            # Not owned by coverage reconciliation (already published, or a
            # reset); nothing to do.
            return CoverageProgress(0, True, self._coverage_cursor(connection))

        cursor = self._coverage_cursor(connection)
        candidates = self._scan_uncovered_above(connection, cursor, limit)
        if not candidates and self._has_uncovered_indexed_game(connection):
            # The stored checkpoint is stale (ahead of the real work); restart
            # the whole-corpus walk from the beginning rather than skipping it.
            cursor = 0
            self._write_coverage_cursor(connection, 0)
            candidates = self._scan_uncovered_above(connection, cursor, limit)

        processed = 0
        if candidates:
            processed = self._mark_indexed_covered(connection, candidates)
            cursor = candidates[-1]
            self._write_coverage_cursor(connection, cursor)

        if self._has_uncovered_indexed_game(connection):
            return CoverageProgress(processed, False, cursor)

        self._write_coverage_cursor(connection, 0)
        self._advance_migration_state_on(connection, "index_pending")
        return CoverageProgress(processed, True, 0)

    def reset_coverage_reconciliation(
        self, *, reason: str = "coverage reconciliation reset"
    ) -> None:
        """Rewind the durable coverage reconciliation to its starting point.

        The checkpoint is reset to zero and, if a coverage phase is active, the
        state machine returns to ``coverage_pending`` so the next batch re-scans
        the whole corpus from the first game. Used to recover from a corrupt or
        untrusted checkpoint without ever trusting an approximate count.
        """
        version = self.schema_version()
        if version < SCHEMA_VERSION:
            raise MigrationError(
                f"coverage reconciliation requires schema version {SCHEMA_VERSION}, "
                f"found {version}"
            )
        with self._explicit_transaction() as connection:
            self._write_coverage_cursor(connection, 0)
            if self._read_state_on(connection) in _COVERAGE_STATES:
                self._advance_migration_state_on(
                    connection, "coverage_pending", error=reason, bump_attempts=True
                )

    def drive_coverage_reconciliation(
        self,
        connection,
        *,
        cancel_event: threading.Event | None = None,
        limit: int = _COVERAGE_BATCH_LIMIT,
    ) -> bool:
        """Run the durable coverage reconciliation to completion on ``connection``.

        ``connection`` must be a worker-owned handle (see
        :meth:`write_connection`), never the shared GUI-thread connection: the
        maintenance worker drives the pass here so the GUI thread is never
        blocked. Each :meth:`reconcile_coverage_batch` runs and commits atomically
        on it, so the checkpoint and the state advance survive an interruption and
        a restart resumes exactly where the last committed batch stopped.

        Returns ``True`` once nothing is left to reconcile, or ``False`` if
        ``cancel_event`` was set before the next batch started (a cooperative
        cancellation that leaves the durable checkpoint intact for a later
        resume). Each batch advances the checkpoint past at least one examined
        game or reports completion, so the loop always terminates.
        """
        if connection is None:
            raise ValueError(
                "drive_coverage_reconciliation requires a worker-owned connection"
            )
        # Exclusive maintenance: take the write lease for the whole pass so it
        # drains in-flight application writers, defers new ones, and exposes a
        # cancel handle a reset can signal. The pass' committed checkpoint is
        # left intact, so a cancelled pass resumes exactly where it stopped.
        with self.maintenance_ownership(cancel_event=cancel_event) as cancel:
            while self._coverage_reconciliation_needed_on(connection):
                if cancel.is_set():
                    return False
                if self.reconcile_coverage_batch(
                    limit=limit, connection=connection
                ).complete:
                    return True
            return True

    @staticmethod
    def _read_state_on(connection) -> str:
        row = connection.execute(
            "SELECT state FROM migration_maintenance WHERE id = 1"
        ).fetchone()
        if row is None:
            raise MigrationError("migration_maintenance singleton row is missing")
        state = row["state"]
        if state not in MIGRATION_STATES:
            raise MigrationError(f"unknown stored migration state {state!r}")
        return state

    @staticmethod
    def _has_uncovered_indexed_game(connection) -> bool:
        """Exact probe: is any game flagged unindexed yet already indexed?"""
        return (
            connection.execute(
                """
                SELECT 1 FROM imported_games g
                WHERE g.explorer_indexed = 0
                  AND EXISTS (SELECT 1 FROM explorer_positions p WHERE p.game_id = g.id)
                LIMIT 1
                """
            ).fetchone()
            is not None
        )

    @staticmethod
    def _scan_uncovered_above(connection, cursor: int, limit: int) -> list[int]:
        """Deterministic keyset window of unindexed games above the checkpoint."""
        rows = connection.execute(
            """
            SELECT id FROM imported_games
            WHERE explorer_indexed = 0 AND id > ?
            ORDER BY id
            LIMIT ?
            """,
            (cursor, limit),
        ).fetchall()
        return [int(row[0]) for row in rows]

    @staticmethod
    def _mark_indexed_covered(connection, game_ids: list[int]) -> int:
        """Mark the window's already-indexed games covered; return the exact count."""
        placeholders = ", ".join("?" for _ in game_ids)
        result = connection.execute(
            f"""
            UPDATE imported_games
            SET explorer_indexed = 1
            WHERE explorer_indexed = 0
              AND id IN ({placeholders})
              AND EXISTS (
                  SELECT 1 FROM explorer_positions p WHERE p.game_id = imported_games.id
              )
            """,
            tuple(game_ids),
        )
        return int(result.rowcount)

    @staticmethod
    def _coverage_cursor(connection) -> int:
        row = connection.execute(
            "SELECT last_game_id FROM explorer_index_state WHERE id = 1"
        ).fetchone()
        return int(row["last_game_id"]) if row is not None else 0

    @staticmethod
    def _write_coverage_cursor(connection, value: int) -> None:
        # Tolerate a missing singleton row: recreate it, then set the checkpoint.
        connection.execute("INSERT OR IGNORE INTO explorer_index_state(id) VALUES (1)")
        connection.execute(
            """
            UPDATE explorer_index_state
            SET last_game_id = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            (value,),
        )

    # ------------------------------------------------------------------ #
    # Explorer shadow covering-index construction
    # ------------------------------------------------------------------ #

    @staticmethod
    def _index_definition(connection, name: str) -> IndexDefinition | None:
        """Inspect one index's ordered key columns and structural properties.

        Reads the real stored definition rather than trusting a name: ordered
        key columns, their sort direction and collation come from
        ``PRAGMA index_xinfo`` (only rows whose key flag is set), while
        uniqueness and partial-ness come from ``PRAGMA index_list``. Returns
        ``None`` when no index with that name exists.
        """
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
        ).fetchone()
        if exists is None:
            return None
        key_rows = [
            row
            for row in connection.execute(f"PRAGMA index_xinfo({name})").fetchall()
            if row[5] == 1
        ]
        unique = False
        partial = False
        for meta in connection.execute("PRAGMA index_list(explorer_positions)").fetchall():
            if meta[1] == name:
                unique = bool(meta[2])
                partial = bool(meta[4])
                break
        return IndexDefinition(
            columns=tuple(row[2] for row in key_rows),
            descending=tuple(int(row[3]) for row in key_rows),
            collations=tuple(str(row[4]) for row in key_rows),
            unique=unique,
            partial=partial,
        )

    def matching_explorer_covering_index(self, connection=None) -> str | None:
        """Name of an existing index that already satisfies the covering definition.

        The shadow name is preferred over the legacy name, but either is valid:
        an index that already carries exactly the required ordered columns, sort
        direction, collation and non-unique, non-partial shape is adopted as-is
        and must never be rebuilt merely to change its name. ``connection`` lets
        a caller inspect from a worker-owned handle; when omitted the shared
        GUI-thread connection is used.
        """
        if connection is None:
            self._assert_shared_connection_usable()
        reader = self._connection if connection is None else connection
        for name in (_EXPLORER_SHADOW_INDEX, _EXPLORER_LEGACY_INDEX):
            definition = self._index_definition(reader, name)
            if definition is not None and definition.matches(_EXPLORER_COVERING_COLUMNS):
                return name
        return None

    @staticmethod
    def _explorer_sample_keys(connection, limit: int = 8) -> list[str]:
        """A deterministic sample of indexed position keys for equivalence checks.

        One ``first_occurrence`` row is chosen per distinct key (the exact rows
        the covering index and the Explorer summaries both read), so the sample
        is stable across runs and never depends on insertion order.
        """
        rows = connection.execute(
            """
            SELECT DISTINCT position_key FROM explorer_positions
            WHERE first_occurrence = 1
            ORDER BY position_key
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [str(row[0]) for row in rows]

    @staticmethod
    def _covering_aggregate_for_index(connection, index_name: str, key: str):
        """Aggregate the covering columns for one key, pinned to a named index.

        ``INDEXED BY`` forces the planner to reach the rows through
        ``index_name`` (rather than silently choosing the other index), so two
        calls -- one per index -- are directly comparable. The projection mirrors
        what the Explorer summary/move-statistics queries aggregate
        (``result``, ``played_move``, ``played_san``) so an equivalence check
        here proves the Explorer results themselves are index-independent.
        """
        summary = connection.execute(
            f"""
            SELECT COUNT(*) AS games,
                   SUM(CASE WHEN p.result = '1-0' THEN 1 ELSE 0 END) AS white_wins,
                   SUM(CASE WHEN p.result = '1/2-1/2' THEN 1 ELSE 0 END) AS draws,
                   SUM(CASE WHEN p.result = '0-1' THEN 1 ELSE 0 END) AS black_wins
            FROM explorer_positions p INDEXED BY {index_name}
            WHERE p.position_key = ? AND p.first_occurrence = 1
            """,
            (key,),
        ).fetchone()
        moves = connection.execute(
            f"""
            SELECT p.played_move, p.played_san, COUNT(*) AS games
            FROM explorer_positions p INDEXED BY {index_name}
            WHERE p.position_key = ? AND p.first_occurrence = 1
                  AND p.played_move IS NOT NULL
            GROUP BY p.played_move, p.played_san
            ORDER BY games DESC, p.played_san, p.played_move
            """,
            (key,),
        ).fetchall()
        return (
            (int(summary[0]), int(summary[1] or 0), int(summary[2] or 0), int(summary[3] or 0)),
            tuple((str(row[0]), row[1], int(row[2])) for row in moves),
        )

    @staticmethod
    def _covering_query_plan(connection, index_name: str, key: str) -> tuple[str, ...]:
        """``EXPLAIN QUERY PLAN`` detail lines for a covering lookup on one index."""
        rows = connection.execute(
            f"""
            EXPLAIN QUERY PLAN
            SELECT p.game_id FROM explorer_positions p INDEXED BY {index_name}
            WHERE p.position_key = ? AND p.first_occurrence = 1
            ORDER BY p.game_id
            """,
            (key,),
        ).fetchall()
        return tuple(str(row[3]) for row in rows)

    def build_shadow_explorer_index(
        self,
        connection,
        *,
        cancel_event: threading.Event | None = None,
        progress_callback=None,
        progress_interval: int = _INDEX_PROGRESS_INTERVAL,
    ) -> ShadowIndexProgress:
        """Build the covering Explorer index under the exclusive maintenance lease.

        Public entry point: takes the in-process maintenance lease (deferring
        application writes and exposing a cancel handle a reset can signal) and
        delegates the build to :meth:`_build_shadow_explorer_index`.
        """
        if connection is None:
            raise ValueError(
                "build_shadow_explorer_index requires a worker-owned connection"
            )
        with self.maintenance_ownership(cancel_event=cancel_event) as cancel:
            return self._build_shadow_explorer_index(
                connection,
                cancel_event=cancel,
                progress_callback=progress_callback,
                progress_interval=progress_interval,
            )

    def _build_shadow_explorer_index(
        self,
        connection,
        *,
        cancel_event: threading.Event | None = None,
        progress_callback=None,
        progress_interval: int = _INDEX_PROGRESS_INTERVAL,
    ) -> ShadowIndexProgress:
        """Build the covering Explorer index as a preserved shadow index.

        Runs on ``connection``, which must be a worker-owned handle (see
        :meth:`write_connection`), never the shared GUI-thread connection, so the
        multi-gigabyte build never blocks the interface. The index is created as
        ``idx_explorer_position_key_v12`` by a single atomic ``CREATE INDEX``
        inside one transaction; the legacy ``idx_explorer_position_key`` is left
        in place, so Explorer keeps working from it throughout the build and an
        interruption rolls the whole statement back, leaving the legacy index and
        the corpus untouched.

        If an existing index already matches the required covering definition it
        is adopted and nothing is rebuilt -- even a correct multi-gigabyte index
        is never rebuilt merely to change its name -- and a restart that finds an
        already-created shadow index adopts that too.

        The maintenance state is persisted as ``index_building`` while the build
        is owned and, on cooperative cancellation, returned to ``index_pending``;
        verification and publication are left to a later phase. ``cancel_event``
        is polled from SQLite's progress handler roughly every
        ``progress_interval`` VM instructions, which also fires
        ``progress_callback`` as a heartbeat.
        """
        if connection is None:
            raise ValueError(
                "build_shadow_explorer_index requires a worker-owned connection"
            )
        if progress_interval < 1:
            raise ValueError("progress_interval must be at least 1")
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version < SCHEMA_VERSION:
            raise MigrationError(
                f"shadow index construction requires schema version {SCHEMA_VERSION}, "
                f"found {version}"
            )

        state = self._read_state_on(connection)
        if state == "schema_ready":
            self._set_index_state(connection, "index_pending")
            state = "index_pending"
        if state not in ("index_pending", "index_building"):
            raise MigrationError(
                f"shadow index construction is not valid in migration state {state!r}"
            )

        existing = self.matching_explorer_covering_index(connection)
        if existing is not None:
            self._ensure_index_building(connection)
            return ShadowIndexProgress(
                index_name=existing,
                columns=_EXPLORER_COVERING_COLUMNS,
                built=False,
                adopted=True,
                cancelled=False,
                complete=True,
            )

        if self._index_definition(connection, _EXPLORER_SHADOW_INDEX) is not None:
            raise MigrationError(
                f"{_EXPLORER_SHADOW_INDEX} already exists but does not match the "
                "required covering-index definition"
            )

        if cancel_event is not None and cancel_event.is_set():
            return ShadowIndexProgress(
                index_name=_EXPLORER_SHADOW_INDEX,
                columns=_EXPLORER_COVERING_COLUMNS,
                built=False,
                adopted=False,
                cancelled=True,
                complete=False,
            )

        # A build is about to create a large index on the existing corpus: admit
        # the disk space and take a verified backup first. A refused admission or
        # a failed backup raises here, so the build never runs unprotected
        # (Phase 8). A no-op adoption (handled above) never reaches this point.
        explorer_rows = int(
            connection.execute("SELECT COUNT(*) FROM explorer_positions").fetchone()[0]
        )
        self.check_maintenance_admission(
            "shadow-index build",
            explorer_rows=explorer_rows,
            extra_bytes=self._database_file_bytes(),
        )
        self._ensure_maintenance_backup("index-build", source=connection)

        self._ensure_index_building(connection)

        heartbeat = {"ticks": 0, "interrupted": False}

        def _on_progress() -> int:
            # Only ever interrupt once: a second interrupt would also abort the
            # rollback that follows, masking the cancellation.
            if heartbeat["interrupted"]:
                return 0
            heartbeat["ticks"] += 1
            if progress_callback is not None:
                progress_callback(heartbeat["ticks"])
            if cancel_event is not None and cancel_event.is_set():
                heartbeat["interrupted"] = True
                return 1
            return 0

        try:
            with self._worker_transaction(connection):
                connection.set_progress_handler(_on_progress, progress_interval)
                try:
                    connection.execute(_CREATE_SHADOW_INDEX_SQL)
                finally:
                    connection.set_progress_handler(None, 0)
        except sqlite3.OperationalError as exc:
            if not heartbeat["interrupted"]:
                raise
            # Cooperative cancellation: the atomic CREATE rolled back, so the
            # legacy index is intact and no shadow index was published.
            self._set_index_state(
                connection,
                "index_pending",
                error=f"shadow index build cancelled: {exc}",
            )
            return ShadowIndexProgress(
                index_name=_EXPLORER_SHADOW_INDEX,
                columns=_EXPLORER_COVERING_COLUMNS,
                built=False,
                adopted=False,
                cancelled=True,
                complete=False,
            )

        return ShadowIndexProgress(
            index_name=_EXPLORER_SHADOW_INDEX,
            columns=_EXPLORER_COVERING_COLUMNS,
            built=True,
            adopted=False,
            cancelled=False,
            complete=True,
        )

    def _set_index_state(
        self, connection, target: str, *, error: str | None = None
    ) -> None:
        """Persist one index-maintenance transition on a worker-owned connection."""
        with self._worker_transaction(connection):
            self._advance_migration_state_on(
                connection, target, error=error, bump_attempts=True
            )

    def _ensure_index_building(self, connection) -> None:
        """Persist ``index_building`` as the owned, not-yet-verified index state."""
        if self._read_state_on(connection) != "index_building":
            self._set_index_state(connection, "index_building")

    def verify_shadow_explorer_index(
        self,
        connection,
        *,
        cancel_event: threading.Event | None = None,
        progress_callback=None,
    ) -> ShadowIndexVerification:
        """Verify the covering Explorer index under the maintenance lease.

        Public entry point: takes the in-process maintenance lease (deferring
        application writes and exposing a cancel handle a reset can signal) and
        delegates the verification to :meth:`_verify_shadow_explorer_index`.
        """
        if connection is None:
            raise ValueError(
                "verify_shadow_explorer_index requires a worker-owned connection"
            )
        with self.maintenance_ownership(cancel_event=cancel_event) as cancel:
            return self._verify_shadow_explorer_index(
                connection,
                cancel_event=cancel,
                progress_callback=progress_callback,
            )

    def _verify_shadow_explorer_index(
        self,
        connection,
        *,
        cancel_event: threading.Event | None = None,
        progress_callback=None,
    ) -> ShadowIndexVerification:
        """Verify the covering Explorer index before it may be published.

        Runs on ``connection``, which must be a worker-owned handle (see
        :meth:`write_connection`), never the shared GUI-thread connection, so the
        (potentially long) verification never blocks the interface. The check is
        definition-based, never name-based: a correct covering index that already
        lives under the legacy name is verified exactly like a freshly built
        shadow index, so adoption never triggers a pointless multi-gigabyte
        rebuild.

        The proof is threefold: the resolved index must carry the exact ordered
        covering columns (ascending, ``BINARY`` collation, non-unique,
        non-partial); representative Explorer results must be identical whether
        the rows are reached through the legacy index or the covering index, and
        must agree with the real ``ExplorerRepository`` methods; and the covering
        query plan must use the index without a temporary B-tree. Success advances
        ``index_verifying`` -> ``publish_pending``; a failed or cancelled attempt
        leaves the legacy index untouched and returns the state to
        ``index_pending`` with ``last_error`` recorded, so a later run can retry.

        Entering from ``index_building`` (the build just finished) or from a
        stale ``publish_pending`` (an interrupted earlier publication) is allowed;
        re-entering ``index_verifying`` is idempotent.
        """
        if connection is None:
            raise ValueError(
                "verify_shadow_explorer_index requires a worker-owned connection"
            )
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version < SCHEMA_VERSION:
            raise MigrationError(
                f"shadow index verification requires schema version {SCHEMA_VERSION}, "
                f"found {version}"
            )

        state = self._read_state_on(connection)
        if state in ("index_building", "publish_pending"):
            # Entering from the build, or re-verifying a stale publish_pending
            # left behind by an interrupted earlier publication.
            self._set_index_state(connection, "index_verifying")
            state = "index_verifying"
        if state != "index_verifying":
            raise MigrationError(
                f"shadow index verification is not valid in migration state {state!r}"
            )

        checks: list[str] = []

        def _fail(reason: str) -> ShadowIndexVerification:
            self._set_index_state(connection, "index_pending", error=reason)
            return ShadowIndexVerification(
                index_name=None,
                columns=_EXPLORER_COVERING_COLUMNS,
                verified=False,
                cancelled=False,
                state="index_pending",
                checks=tuple(checks),
            )

        def _cancel(reason: str, covering_name: str | None) -> ShadowIndexVerification:
            self._set_index_state(connection, "index_pending", error=reason)
            return ShadowIndexVerification(
                index_name=covering_name,
                columns=_EXPLORER_COVERING_COLUMNS,
                verified=False,
                cancelled=True,
                state="index_pending",
                checks=tuple(checks),
            )

        # 1. Definition check -- name-agnostic, via the shared adoption helper.
        covering = self.matching_explorer_covering_index(connection)
        if covering is None:
            return _fail(
                "verification failed: no index matches the required covering definition"
            )
        definition = self._index_definition(connection, covering)
        if definition is None or not definition.matches(_EXPLORER_COVERING_COLUMNS):
            return _fail(
                f"verification failed: index {covering!r} does not match the required "
                "covering definition"
            )
        checks.append(f"definition:{covering}")

        if cancel_event is not None and cancel_event.is_set():
            return _cancel("shadow index verification cancelled", covering)

        # 2. Result equivalence: compare rows reached through the legacy index
        #    with rows reached through the covering index (only meaningful when a
        #    separate shadow replacement exists next to a non-covering legacy
        #    index), and confirm the real Explorer methods agree.
        keys = self._explorer_sample_keys(connection)
        legacy_definition = self._index_definition(connection, _EXPLORER_LEGACY_INDEX)
        dual = (
            covering == _EXPLORER_SHADOW_INDEX
            and legacy_definition is not None
            and legacy_definition.columns != _EXPLORER_COVERING_COLUMNS
        )

        # ``position_summary``/``move_stats`` sample games deterministically, so
        # they can only be compared for exact equality while the whole corpus fits
        # inside the sampling window; the row-exact ``matching_game_count`` is
        # always comparable.
        total_games = int(
            connection.execute("SELECT COUNT(*) FROM imported_games").fetchone()[0]
        )

        from atomic_lab.storage.explorer import ExplorerRepository

        repository = ExplorerRepository(self)

        for position, key in enumerate(keys):
            if cancel_event is not None and cancel_event.is_set():
                return _cancel("shadow index verification cancelled", covering)
            covering_aggregate = self._covering_aggregate_for_index(
                connection, covering, key
            )
            if dual:
                legacy_aggregate = self._covering_aggregate_for_index(
                    connection, _EXPLORER_LEGACY_INDEX, key
                )
                if covering_aggregate != legacy_aggregate:
                    return _fail(
                        "verification failed: the covering index and the legacy index "
                        f"return different results for position {key!r}"
                    )
            matched = repository.matching_game_count(key, connection=connection)
            if matched != covering_aggregate[0][0]:
                return _fail(
                    f"verification failed: Explorer count {matched} disagrees with the "
                    f"covering index rows for position {key!r}"
                )
            summary = repository.position_summary(
                key,
                game_limit=ExplorerRepository.MAX_GAME_LIMIT,
                connection=connection,
            )
            repository.move_stats(key, connection=connection)
            if total_games <= ExplorerRepository.MAX_GAME_LIMIT and (
                summary.matched_games != covering_aggregate[0][0]
            ):
                return _fail(
                    f"verification failed: Explorer summary disagrees with the covering "
                    f"index for position {key!r}"
                )
            if progress_callback is not None:
                progress_callback(position + 1)
        checks.append(f"results:{len(keys)}")

        # 3. Covering query plan: the lookup must be answered by the covering
        #    index, in index order, without a temporary B-tree.
        plan_key = keys[0] if keys else ""
        plan = self._covering_query_plan(connection, covering, plan_key)
        joined = " | ".join(plan).upper()
        if covering.upper() not in joined or "INDEX" not in joined:
            return _fail(
                f"verification failed: the covering query plan does not use "
                f"{covering!r}: {plan}"
            )
        if "TEMP B-TREE" in joined:
            return _fail(
                "verification failed: the covering query needs a temporary B-tree: "
                f"{plan}"
            )
        checks.append(f"plan:{covering}")

        self._set_index_state(connection, "publish_pending")
        return ShadowIndexVerification(
            index_name=covering,
            columns=_EXPLORER_COVERING_COLUMNS,
            verified=True,
            cancelled=False,
            state="publish_pending",
            checks=tuple(checks),
        )

    def publish_shadow_explorer_index(
        self,
        connection,
        *,
        cancel_event: threading.Event | None = None,
    ) -> ShadowIndexPublication:
        """Publish a verified covering index under the maintenance lease.

        Public entry point: takes the in-process maintenance lease (deferring
        application writes and exposing a cancel handle a reset can signal) and
        delegates publication to :meth:`_publish_shadow_explorer_index`.
        """
        if connection is None:
            raise ValueError(
                "publish_shadow_explorer_index requires a worker-owned connection"
            )
        with self.maintenance_ownership(cancel_event=cancel_event) as cancel:
            return self._publish_shadow_explorer_index(
                connection, cancel_event=cancel
            )

    def _publish_shadow_explorer_index(
        self,
        connection,
        *,
        cancel_event: threading.Event | None = None,
    ) -> ShadowIndexPublication:
        """Publish a verified covering Explorer index, atomically.

        Runs on ``connection``, a worker-owned handle. The catalog is re-checked
        first (a stale ``publish_pending`` from an interrupted run must never be
        trusted), then the legacy index is dropped and the durable state advanced
        to ``complete`` inside one short ``BEGIN IMMEDIATE`` transaction, so the
        two changes commit together or roll back together. The legacy index is
        dropped only when a separate verified shadow replacement exists, so it is
        never removed while the replacement is unproven.

        A correct covering index that already lives under the legacy name makes
        publication a no-op: nothing is dropped, nothing is rebuilt, the state
        simply advances to ``complete``. SQLite has no ``ALTER INDEX ... RENAME``,
        so the canonical outcome keeps whichever name the correct index already
        has rather than rebuilding a multi-gigabyte index to rename it.

        Calling this again once the state is ``complete`` is an idempotent no-op.
        """
        if connection is None:
            raise ValueError(
                "publish_shadow_explorer_index requires a worker-owned connection"
            )
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version < SCHEMA_VERSION:
            raise MigrationError(
                f"shadow index publication requires schema version {SCHEMA_VERSION}, "
                f"found {version}"
            )

        state = self._read_state_on(connection)
        if state == "complete":
            # Idempotent repeated publication: the covering index is the published
            # one already, so there is nothing to drop and nothing to rebuild.
            return ShadowIndexPublication(
                index_name=self.matching_explorer_covering_index(connection),
                dropped=(),
                no_op=True,
                published=True,
                state="complete",
            )
        if state != "publish_pending":
            raise MigrationError(
                f"shadow index publication is not valid in migration state {state!r}"
            )

        # Re-verify the catalog: never trust a stale publish_pending.
        covering = self.matching_explorer_covering_index(connection)
        if covering is None:
            self._set_index_state(
                connection,
                "index_pending",
                error="publication refused: no index matches the covering definition",
            )
            return ShadowIndexPublication(
                index_name=None,
                dropped=(),
                no_op=False,
                published=False,
                state="index_pending",
            )

        if cancel_event is not None and cancel_event.is_set():
            self._set_index_state(
                connection, "index_pending", error="shadow index publication cancelled"
            )
            return ShadowIndexPublication(
                index_name=covering,
                dropped=(),
                no_op=False,
                published=False,
                state="index_pending",
            )

        dropped: tuple[str, ...] = ()
        if covering == _EXPLORER_SHADOW_INDEX and (
            self._index_definition(connection, _EXPLORER_LEGACY_INDEX) is not None
        ):
            # A separate verified shadow replacement exists: drop the legacy index
            # in the very same transaction as the state advance, so a crash rolls
            # both back. When the covering index already lives under the legacy
            # name, publication is a no-op instead.
            dropped = (_EXPLORER_LEGACY_INDEX,)

        if dropped:
            # Publication is about to drop the legacy index, replacing the
            # production index state: take a verified backup first. A failed
            # backup raises here, so publication never runs unprotected
            # (Phase 8). A no-op publication (nothing dropped) needs no backup.
            self._ensure_maintenance_backup("index-publish", source=connection)

        with self._worker_transaction(connection):
            for name in dropped:
                connection.execute(f"DROP INDEX {name}")
            self._advance_migration_state_on(connection, "complete")

        return ShadowIndexPublication(
            index_name=covering,
            dropped=dropped,
            no_op=not dropped,
            published=True,
            state="complete",
        )

    def run_index_maintenance(
        self,
        connection,
        *,
        cancel_event: threading.Event | None = None,
        progress_callback=None,
    ) -> IndexMaintenanceReport:
        """Drive the full Explorer index maintenance to a verified publication.

        This is the GUI-facing orchestrator: it walks the *existing* durable state
        machine one phase at a time - build (or adopt), verify, then publish -
        reusing :meth:`build_shadow_explorer_index`,
        :meth:`verify_shadow_explorer_index` and
        :meth:`publish_shadow_explorer_index`. Each phase takes and releases its
        own exclusive maintenance lease and cross-process mutex, so an
        interruption between phases leaves a resumable pending state and the next
        call simply continues; no phase is ever run while another is owned.

        ``connection`` must be a worker-owned handle (see
        :meth:`write_connection`); the multi-gigabyte build and verification never
        touch the shared GUI-thread connection. ``cancel_event`` is polled
        cooperatively inside each phase, so a cancel request stops before the next
        atomic statement rather than mid-transaction.

        ``complete`` is reported true only when the durable state has reached
        ``complete``: a merely-built or merely-verified index is never reported as
        success. On any failure or cancellation the run stops and returns the
        partial report, leaving the database in a safe, resumable state.
        """
        if connection is None:
            raise ValueError("run_index_maintenance requires a worker-owned connection")

        def _report(label: str, detail: str = "") -> None:
            if progress_callback is not None:
                progress_callback(label, detail)

        built = adopted = verified = published = False
        cancelled = False

        # A bounded walk: the state machine is acyclic, so a handful of iterations
        # is always enough. The bound is a safety net against a state that keeps
        # requesting the same phase, never a normal control-flow path.
        for _ in range(6):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            state = self._read_state_on(connection)
            if state == "complete":
                # Already published by an earlier run: nothing left to do.
                break
            if state in ("schema_ready", "index_pending"):
                _report("Building the Explorer index")
                progress = self.build_shadow_explorer_index(
                    connection,
                    cancel_event=cancel_event,
                    progress_callback=lambda ticks: _report(
                        "Building the Explorer index", f"{ticks} steps"
                    ),
                )
                built = built or progress.built
                adopted = adopted or progress.adopted
                if progress.cancelled:
                    cancelled = True
                    break
            elif state in ("index_building", "index_verifying"):
                _report("Verifying the Explorer index")
                result = self.verify_shadow_explorer_index(
                    connection,
                    cancel_event=cancel_event,
                    progress_callback=lambda position: _report(
                        "Verifying the Explorer index", f"{position} checks"
                    ),
                )
                if result.cancelled:
                    cancelled = True
                    break
                if not result.verified:
                    # A genuine verification failure: stop and let the user retry.
                    break
                verified = True
            elif state == "publish_pending":
                _report("Publishing the Explorer index")
                publication = self.publish_shadow_explorer_index(
                    connection, cancel_event=cancel_event
                )
                if not publication.published:
                    break
                published = True
            else:
                raise MigrationError(
                    f"index maintenance is not valid in migration state {state!r}"
                )
        else:
            # The loop exhausted its bound without reaching a terminal state.
            raise MigrationError(
                "index maintenance did not converge; the database was left in a "
                "safe, resumable state"
            )

        state = self._read_state_on(connection)
        complete = state == "complete"
        return IndexMaintenanceReport(
            built=built,
            adopted=adopted,
            verified=verified,
            published=published,
            cancelled=cancelled,
            complete=complete,
            state=state,
        )

    # ------------------------------------------------------------------ #
    # Automatic backups, disk-space admission and restoration (Phase 8)
    # ------------------------------------------------------------------ #

    @property
    def backup_dir(self) -> Path | None:
        """Directory holding this database's automatic backups (``None`` for ``:memory:``)."""
        if self._process_lock is None:
            return None
        return self.path.parent / BACKUP_DIRECTORY_NAME

    def _database_file_bytes(self) -> int:
        """Rough on-disk size of this database: the main file plus its WAL."""
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += Path(f"{self.path}{suffix}").stat().st_size
            except OSError:
                continue
        return total

    def _database_needs_backup(self) -> bool:
        """Whether this database holds state a risky operation could destroy.

        ``:memory:`` has no file to protect; a file that does not exist yet, or
        one with no user objects (a fresh, still-empty database), has nothing
        worth a backup, so an automatic backup is skipped for it.
        """
        if self._process_lock is None:
            return False
        if not self.path.exists():
            return False
        try:
            return self._has_user_objects()
        except sqlite3.DatabaseError:
            return False

    def check_maintenance_admission(
        self, operation: str, *, explorer_rows: int = 0, extra_bytes: int = 0
    ) -> int:
        """Central disk-space admission for a risky maintenance operation.

        Every risky operation (backup, shadow-index build, migration, import)
        routes through here so an admission check can never be silently skipped.
        The estimate covers the shadow/working/temporary copies, the existing
        database and a configurable safety margin. Returns the required byte
        count when admitted; raises
        :class:`~atomic_lab.storage.backup.BackupError` with an actionable
        message when the volume cannot hold it.
        """
        if self._process_lock is None:
            return 0
        return backup_store.check_disk_admission(
            self.path.parent,
            explorer_rows=explorer_rows,
            database_bytes=self._database_file_bytes(),
            backup_bytes=extra_bytes,
            safety_margin=BACKUP_DISK_SAFETY_MARGIN,
            operation=operation,
        )

    def _record_maintenance_backup(self, metadata: "backup_store.BackupMetadata") -> None:
        """Record a backup's path and verification status in the metadata row.

        Best-effort: a database below v13 has no ``migration_maintenance`` table
        yet (the migration that would create it has not run), and a failure here
        must not mask the backup that already succeeded on disk.
        """
        try:
            with self._explicit_transaction() as connection:
                connection.execute(
                    """
                    UPDATE migration_maintenance
                    SET backup_path = ?, backup_verified = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                    """,
                    (metadata.path, 1 if metadata.verified else 0),
                )
        except sqlite3.DatabaseError:
            pass

    def _prepare_maintenance_backup(self, operation: str) -> tuple[Path, Path] | None:
        """Resolve the backup destination for a risky operation, or ``None``.

        Shared admission front-door: returns ``None`` when there is nothing to
        protect (``:memory:`` or a database with no user content), otherwise the
        ``(backup_dir, destination)`` a backup should be written to. The
        destination name is unique, so an existing backup is never overwritten.
        Runs the disk-space admission, which raises
        :class:`~atomic_lab.storage.backup.BackupError` when the volume cannot
        hold the backup.
        """
        backup_dir = self.backup_dir
        if backup_dir is None or not self._database_needs_backup():
            return None
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_store.check_backup_admission(
            backup_dir,
            database_bytes=self._database_file_bytes(),
            safety_margin=BACKUP_DISK_SAFETY_MARGIN,
            operation=f"{operation} backup",
        )
        destination = backup_store.new_backup_path(backup_dir, operation)
        return backup_dir, destination

    def _ensure_maintenance_backup(
        self, operation: str, *, source: sqlite3.Connection | None = None
    ) -> "backup_store.BackupMetadata | None":
        """Create, verify and publish a protective backup *inside* the lease.

        Used by the pre-DDL callers - :meth:`migrate`,
        :meth:`build_shadow_explorer_index`, :meth:`publish_shadow_explorer_index`
        - which each take the maintenance ownership *and then run a
        schema-changing or otherwise destructive operation in the very same
        lease*. For these the snapshot, the expensive integrity verification and
        the publication all stay inside that one lease (via
        :func:`~atomic_lab.storage.backup.create_verified_backup`), so no writer
        can interleave between the protective snapshot and the destructive
        operation it protects: releasing the lease to verify off-lease would
        reopen exactly that window, which is why the pre-DDL boundary is left
        unchanged.

        The snapshot is taken with SQLite's Online Backup API while the caller
        holds the lease and the cross-process mutex, so it is a consistent
        point-in-time copy with no writer mid-flight; it is written to a
        temporary file, integrity-checked, and only then published atomically.
        The original database is never touched.

        Returns ``None`` when there is nothing to protect (``:memory:`` or a
        database with no user content), otherwise the published backup's
        metadata. Raises :class:`~atomic_lab.storage.backup.BackupError` when the
        database holds content but the backup cannot be admitted, created or
        verified - the caller must then abort the risky operation, so a failed
        backup can never be followed by an unprotected migration or index
        publication.
        """
        prepared = self._prepare_maintenance_backup(operation)
        if prepared is None:
            return None
        _backup_dir, destination = prepared
        metadata = backup_store.create_verified_backup(
            source if source is not None else self._connection,
            destination,
            operation=operation,
        )
        self._record_maintenance_backup(metadata)
        self.prune_maintenance_backups(protect=(destination,))
        return metadata

    def create_maintenance_backup(
        self, *, operation: str = "manual"
    ) -> "backup_store.BackupMetadata | None":
        """Create a verified backup of this database, coordinated with owners.

        Takes the in-process maintenance lease and the cross-process mutex only
        for *snapshot creation*: the consistent point-in-time copy is captured
        and consolidated (made self-contained, all snapshot connections closed,
        no dependence on live WAL/journal state) under the lease and mutex, which
        are then released. The expensive full ``integrity_check``, the strict
        file flush, the atomic publication and the metadata write then run
        *after* the lease is released, against the private snapshot only - so the
        maintenance lease is held for a much shorter time and ordinary database
        writes can proceed while the integrity check runs, without altering the
        snapshot being verified.

        The backup is admitted (Phase 8 disk-space admission) before the
        snapshot, and is only ever reported as verified once every required check
        has passed. On any failure nothing is published as a verified backup and
        no lease, mutex or temporary file is leaked.

        Group 4R: the :class:`~atomic_lab.storage.backup.StagedBackup` reference
        is held in a local across the *whole* maintenance lease and cross-process
        ownership context. Phase A may succeed and then exiting either context may
        raise - notably a cross-process mutex release failure, which surfaces as
        :class:`~atomic_lab.storage.process_lock.ProcessLockReleaseError` from the
        ownership context - in which case control must never reach Phase B. The
        already-produced snapshot is then removed strictly (its main file and
        every sidecar), the release failure is preserved as primary and the
        cleanup diagnostics are attached to it as a note. The lease and the mutex
        are never released a second time merely because cleanup is required.
        """
        staged: "backup_store.StagedBackup | None" = None
        try:
            with self._writes.maintenance_lease():
                with self._cross_process_owned(CROSS_PROCESS_WRITE_TIMEOUT):
                    prepared = self._prepare_maintenance_backup(operation)
                    if prepared is None:
                        return None
                    _backup_dir, destination = prepared
                    # Phase A: consistent snapshot + consolidation, under the
                    # lease. The returned reference outlives both contexts below.
                    staged = backup_store.stage_verified_backup(
                        self._connection, destination, operation=operation
                    )
        except BaseException as exc:
            # Phase A succeeded but exiting the lease or the cross-process
            # ownership context failed (e.g. a mutex release failure), so Phase B
            # is never entered. Strictly remove the staged snapshot - a failure
            # here is attached to ``exc`` as a note, never substituted for it -
            # and re-raise the original failure. No lease or mutex is released
            # again on this path.
            if staged is not None:
                backup_store.discard_staged_snapshot_on_failure(staged.temp, exc)
            raise
        # Phase B: the lease and the cross-process mutex were released cleanly.
        # The staged snapshot is self-contained, so the expensive integrity
        # verification runs on it alone; live writes may now proceed. An explicit
        # check, not an ``assert`` (which ``-O`` would strip): the only way to
        # reach here without a staged snapshot is a broken invariant, and a
        # stripped assert would then surface as a confusing ``NoneType`` error
        # instead of a clear, fail-closed diagnostic.
        if staged is None:
            raise RuntimeError(
                "routine maintenance backup reached publication without a staged "
                "snapshot; Phase A did not run"
            )
        metadata = backup_store.publish_staged_backup(staged)
        self._record_maintenance_backup(metadata)
        self.prune_maintenance_backups(protect=(destination,))
        return metadata

    def list_maintenance_backups(self) -> list[Path]:
        """Every verified backup for this database, newest first."""
        backup_dir = self.backup_dir
        if backup_dir is None:
            return []
        return backup_store.list_verified_backups(backup_dir)

    def prune_maintenance_backups(
        self, *, keep: int | None = None, protect=()
    ) -> list[Path]:
        """Apply conservative backup retention (see :func:`backup.prune_backups`).

        The newest verified backup and the only verified backup are never
        deleted, and any path in ``protect`` (a backup currently in use) is
        never deleted. ``keep`` defaults to the configurable
        :data:`~atomic_lab.config.BACKUP_RETENTION`.
        """
        backup_dir = self.backup_dir
        if backup_dir is None:
            return []
        return backup_store.prune_backups(
            backup_dir,
            keep=BACKUP_RETENTION if keep is None else keep,
            protect=protect,
        )

    def restore_from_backup(
        self, backup_path: str | Path, *, expected_schema_version: int | None = SCHEMA_VERSION
    ) -> "backup_store.BackupMetadata":
        """Replace this database with ``backup_path``, safely (Phase 8).

        The current production database is preserved until the restored file is
        proven valid:

        * the backup is fully validated *before* the current database is touched,
          including its schema version (exactly :data:`SCHEMA_VERSION`, which
          defaults in), every essential Atomic Lab table with its required
          columns, and the durable ``migration_maintenance`` metadata, so a
          v12/v14, foreign or structurally malformed database is rejected rather
          than silently accepted; an incompatible database is never migrated on
          restore;
        * disk-space admission runs before any file is touched, so a restore that
          cannot also keep a rollback copy never begins;
        * the in-process maintenance lease and the cross-process mutex are held
          for the whole replacement, so no application write - in this process
          or another - can run during it;
        * the current file is copied to a rollback file and the restored file is
          written to a temporary file, then renamed into place with
          :func:`os.replace`, so the database path is only ever the old file or
          the fully written new one;
        * the restored file is re-verified and, on any failure, the rollback copy
          is put back, so an interrupted restoration cannot silently destroy the
          only valid database;
        * the shared connection is closed for the replacement and reopened after
          through the controlled reopen lifecycle, so a stale handle never
          lingers on the replaced file and a previously unusable handle is
          cleared only once the replacement has opened successfully.

        Quiescence (ALPHA-11): before the lease is taken, independent connections
        whose physical close previously failed are retried via
        :meth:`cleanup_unresolved_connections`; if any handle remains unresolved
        the restore aborts, because it may still be using the target. Every
        connection that can use the live target is then excluded: registered
        ``shared_read`` / ``read_connection`` / ``write_connection`` leases are
        drained (the reader gate stays closed through the replacement) and
        in-process writers are excluded by the maintenance lease. The validation
        and re-verification inside :func:`backup_store.restore_backup_file`
        address the *backup* file and the freshly replaced target respectively,
        never the live pre-restore target, so neither needs reader tracking.

        Returns the restored database's metadata (with its schema version).
        """
        if self._process_lock is None:
            raise backup_store.BackupError("cannot restore into a :memory: database")
        backup_path = Path(backup_path)
        if not backup_path.exists():
            raise backup_store.BackupError(f"backup not found: {backup_path}")
        # Phase 10K.4 / ALPHA-11: retry independent handles whose close failed
        # and refuse to replace the target while any may still be using it.
        # Runs before the lease so a leaked handle is reported instead of
        # silently starving the reader drain below.
        remaining = self.cleanup_unresolved_connections()
        if remaining:
            raise SharedReadersBusy(
                f"{remaining} independent database connection(s) could not be "
                "closed; refusing to replace the database while a handle may "
                "still be in use"
            )
        with self._writes.maintenance_lease():
            # Recover any interrupted phase first, then hold the mutex for the
            # whole replacement; the durable owner row is not rewritten here
            # because the database file itself is replaced by the backup.
            with self._cross_process_owned(CROSS_PROCESS_WRITE_TIMEOUT):
                self._drain_shared_readers(SHARED_READER_DRAIN_TIMEOUT)
                with self._lock:
                    try:
                        self._assert_shared_connection_can_reopen(self._connection)
                    except BaseException:
                        self._release_reader_admission()
                        raise
                    self._shared_connection_broken = True
                    try:
                        self._connection.close()
                    except BaseException:
                        self._shared_connection_uncertain = True
                        raise
                    self._connection = None
                    restore_error = None
                    metadata = None
                    try:
                        metadata = backup_store.restore_backup_file(
                            backup_path,
                            self.path,
                            expected_schema_version=expected_schema_version,
                            required_schema=_REQUIRED_RESTORE_SCHEMA,
                        )
                    except BaseException as exc:
                        restore_error = exc
                    try:
                        self._reopen_shared_connection_locked()
                    except BaseException as reopen_error:
                        if restore_error is not None:
                            add_note = getattr(restore_error, "add_note", None)
                            if add_note is not None:
                                add_note(
                                    "Reopening the database after the restore failure "
                                    f"also failed: {reopen_error!r}"
                                )
                            raise restore_error from reopen_error
                        raise
                    if restore_error is not None:
                        raise restore_error
                    return metadata

    # ------------------------------------------------------------------ #
    # Cross-process maintenance ownership (Phase 7)
    # ------------------------------------------------------------------ #

    @contextmanager
    def maintenance_ownership(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout: float | None = None,
    ) -> Iterator[threading.Event]:
        """Exclusive maintenance ownership across threads *and* processes.

        Enforces the single legal order: the in-process maintenance lease first
        (deferring application writers and draining the ones already in flight),
        then the cross-process database mutex for the *whole* run, so a second
        Atomic Lab instance cannot interleave its own maintenance with this one.
        Yields the cooperative cancel :class:`threading.Event`.

        ``timeout`` bounds the wait for the cross-process mutex; ``None`` (the
        default for background maintenance) waits indefinitely, which is safe
        because maintenance always runs off the GUI thread. Before any work
        starts, the durable maintenance state and the real SQLite catalog are
        inspected and any interrupted phase left by a previous owner is rewound
        - on *every* acquisition, not only when the kernel reports
        ``WAIT_ABANDONED`` (see :meth:`_cross_process_owned`).
        """
        with self._writes.maintenance_lease(cancel_event=cancel_event) as cancel:
            if self._defer_private_connection and self._connection is None:
                if self._process_lock is None:
                    raise RuntimeError(
                        "private migration requires a file-backed process mutex"
                    )
                with self._process_lock.hold(timeout):
                    yield cancel
                return
            with self._cross_process_owned(timeout) as recovery:
                self._record_maintenance_owner(recovery=recovery)
                try:
                    yield cancel
                finally:
                    self._clear_maintenance_owner()

    @contextmanager
    def _cross_process_owned(self, timeout: float | None):
        """Hold the cross-process mutex; recover any interrupted maintenance phase.

        Recovery is driven by the durable database state, never by the OS signal
        alone. A previous owner that crashed while holding the *only* handle to
        the named mutex makes Windows destroy the kernel object, so a later
        process creates a fresh, unowned mutex and is granted it with
        ``WAIT_OBJECT_0`` -- the abandoned signal is then never observed, even
        though an interrupted phase is still recorded durably. The durable
        migration state and the real SQLite catalog are therefore inspected on
        every granted acquisition (see
        :meth:`_recover_interrupted_ownership`).

        Yields the recovery tag (``"abandoned"`` / ``"stale-owner"`` / ``None``)
        for the ownership metadata record.
        """
        if self._process_lock is None:
            yield None
            return
        with self._process_lock.hold(timeout) as result:
            yield self._recover_interrupted_ownership(abandoned=result.abandoned)

    def _record_maintenance_owner(self, *, recovery: str | None = None) -> None:
        """Record diagnostic ownership metadata for a maintenance run.

        The OS mutex is the authority; this row (PID, run identifier, phase via
        ``state``, acquisition timestamp, and whether this run recovered an
        interrupted predecessor) only helps a later instance understand what was
        running if the owner crashes. It is best-effort: a database below v13 has
        no metadata table and the failure must not block the work.
        """
        if self._process_lock is None:
            return
        run_id = uuid.uuid4().hex
        self._maintenance_run_id = run_id
        suffix = f";recovered={recovery}" if recovery else ""
        owner = f"pid={os.getpid()};run={run_id}{suffix}"
        try:
            with self._explicit_transaction() as connection:
                connection.execute(
                    """
                    UPDATE migration_maintenance
                    SET owner = ?, started_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                    """,
                    (owner,),
                )
        except sqlite3.DatabaseError:
            self._maintenance_run_id = None

    def _clear_maintenance_owner(self) -> None:
        """Clear this run's ownership metadata after a successful release."""
        self._maintenance_run_id = None
        if self._process_lock is None:
            return
        try:
            with self._explicit_transaction() as connection:
                # The mutex is still held here, so this process is the sole
                # owner; clearing the diagnostic owner string is safe.
                connection.execute(
                    """
                    UPDATE migration_maintenance
                    SET owner = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                    """
                )
        except sqlite3.DatabaseError:
            # A database below v13 has no metadata table: nothing to clear.
            pass

    def _read_migration_state_and_owner(self) -> tuple[str, str | None]:
        """Read the durable maintenance state and its recorded owner marker."""
        self._register_reader_no_broken_check()
        try:
            row = self._connection.execute(
                "SELECT state, owner FROM migration_maintenance WHERE id = 1"
            ).fetchone()
        finally:
            self._unregister_reader()
        if row is None:
            raise MigrationError("migration_maintenance singleton row is missing")
        state = row["state"]
        if state not in MIGRATION_STATES:
            raise MigrationError(f"unknown migration state {state!r}")
        return state, row["owner"]

    def _inspect_explorer_catalog(self) -> str | None:
        """Name of the covering Explorer index that really exists in the catalog.

        Reads the real SQLite catalog (``sqlite_master`` / ``PRAGMA index_xinfo``)
        rather than trusting a durable claim, so recovery can recognise an index
        that a crashed owner already committed. Best-effort: a database that
        predates the Explorer index, or is unreadable mid-recovery, reports
        ``None``.
        """
        self._register_reader_no_broken_check()
        try:
            try:
                return self.matching_explorer_covering_index(self._connection)
            except sqlite3.DatabaseError:
                return None
        finally:
            self._unregister_reader()

    def _recover_interrupted_ownership(self, *, abandoned: bool) -> str | None:
        """Reconcile an interrupted maintenance phase against durable state + catalog.

        Runs on *every* granted exclusive acquisition (see
        :meth:`_cross_process_owned`), not only after the kernel reports
        ``WAIT_ABANDONED``. Two durable signals are inspected so recovery does not
        depend on the OS signal surviving: the ``migration_maintenance`` row
        (state and the recorded ``owner`` marker, which a run clears on its clean
        release, so a non-NULL marker means the owner died mid-run) and the actual
        SQLite catalog (whether a covering Explorer index really exists).

        An interrupted *running* phase is rewound to its resumable pending state
        so the work is redone rather than trusted; completion is never published
        here. A pending/terminal state reached by a clean release is an ordinary
        resume and is left untouched.

        Returns the recovery tag (``"abandoned"`` / ``"stale-owner"``) when a
        phase was recovered, else ``None``.
        """
        if self._process_lock is None:
            return None
        try:
            state, owner = self._read_migration_state_and_owner()
        except (MigrationError, sqlite3.DatabaseError):
            return None
        if not abandoned and owner is None:
            # The previous owner released cleanly, so a pending phase is an
            # ordinary resume (e.g. verify -> publish), not a crash. Leave it be.
            return None
        target = MIGRATION_CANCEL_TARGETS.get(state)
        if target is None or target == state:
            # Idle/terminal state: the crash left no in-flight phase. The stale
            # diagnostic owner marker is overwritten by this run's record.
            return None
        # A running phase was interrupted: SQLite rolled its uncommitted
        # transaction back when the owner died, so it must be redone. Inspect the
        # real catalog first so an already-committed covering index is adopted,
        # never rebuilt blindly.
        reason = (
            "recovered after an abandoned cross-process owner terminated"
            if abandoned
            else "recovered an interrupted cross-process owner (mutex object recreated)"
        )
        covering = self._inspect_explorer_catalog()
        if covering is not None:
            reason += f"; catalog already holds covering index {covering!r}"
        self._advance_migration_state(target, error=reason, bump_attempts=True)
        return "abandoned" if abandoned else "stale-owner"

    # ------------------------------------------------------------------ #
    # Transaction failure recovery (Phase 10B.1)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _close_quietly(connection) -> None:
        """Close ``connection``, ignoring any error (best-effort cleanup)."""
        try:
            connection.close()
        except BaseException:  # pragma: no cover - defensive
            pass

    @staticmethod
    def _connection_in_transaction(connection) -> bool:
        """Best-effort read of ``connection.in_transaction`` (``False`` if unreadable).

        A closed or otherwise unusable handle raises rather than reporting a
        state; that is treated as "not verifiably in a transaction" so callers
        make a fail-closed decision from the surrounding evidence instead of
        crashing while inspecting the handle.
        """
        try:
            return bool(connection.in_transaction)
        except BaseException:
            return False

    def _invalidate_connection(self, connection) -> None:
        """Make an unsafe ``connection`` unusable after an unrecoverable failure.

        A worker-owned handle is closed immediately (it is never shared). The
        shared GUI handle is *marked* unusable under ``_lock`` -- so the guarded
        accessor and every entry point refuse it -- but deliberately **not**
        closed here. SQLite serialized mode (``threadsafety == 3``) serialises
        individual C-level calls but does *not* make ``Connection.close()``
        atomic against an in-flight ``execute`` on the same handle: closing while
        another thread is mid-read is a use-after-free that crashes the
        interpreter (a Windows access violation). The marker is therefore set
        first and the physical close is deferred to a lifecycle owner that runs
        when no shared read can be in flight - the controlled reopen
        (:meth:`_reopen_shared_connection_locked`, which must close the handle
        under the maintenance lease -> cross-process mutex -> ``_lock`` before an
        atomic ``os.replace`` over the database path) and :meth:`close`. Until
        then a retained *shared* reference stays open yet is refused by every
        guarded access; the deterministic ``sqlite3.ProgrammingError`` guarantee
        applies to closed worker-owned handles.
        """
        if connection is self._connection:
            with self._lock:
                self._shared_connection_broken = True
        else:
            self._close_quietly(connection)

    def _rollback_after_failure(
        self,
        connection,
        *,
        expect_transaction_cleared: bool = True,
    ):
        """Roll ``connection`` back and *verify* the resulting state.

        Returning from ``connection.rollback()`` is not proof that the
        transaction ended, so when ``expect_transaction_cleared`` is set (a
        top-level rollback) the connection must report ``in_transaction == False``
        afterwards. A rollback of only a nested savepoint legitimately leaves an
        outer transaction active, so that path passes
        ``expect_transaction_cleared=False``.

        Returns the rollback exception when the rollback failed, or a
        :class:`TransactionStateUnverified` when it returned but the transaction
        was still active; returns ``None`` only when the connection is verifiably
        clean. A connection that could not be returned to a known state is never
        reused: it is invalidated through :meth:`_invalidate_connection` (a
        worker-owned handle is closed immediately; the shared handle is marked
        unusable and its physical close deferred).
        """
        rollback_exc = None
        try:
            connection.rollback()
        except BaseException as exc:
            rollback_exc = exc

        still_active = (
            expect_transaction_cleared and self._connection_in_transaction(connection)
        )
        if rollback_exc is None and still_active:
            rollback_exc = TransactionStateUnverified(
                "rollback returned but the connection is still inside a transaction"
            )

        if rollback_exc is not None:
            self._invalidate_connection(connection)
        return rollback_exc

    def _recover_failed_commit(
        self, connection, commit_exc, *, operation: str
    ) -> None:
        """Recover from a failed COMMIT, then re-raise the original error.

        A COMMIT can fail (``SQLITE_FULL`` / ``SQLITE_IOERR`` / ``SQLITE_INTERRUPT``
        / ``SQLITE_BUSY``) while leaving the connection inside a transaction. The
        still-active transaction is rolled back -- and the rollback is *verified*
        -- so the connection is not left in an unexplained state; a rollback that
        also fails (or that returns without ending the transaction) is recorded on
        the original error and invalidates the connection (the shared handle is
        marked unusable, its physical close deferred; a worker-owned handle is
        closed), as decided by :meth:`_invalidate_connection`. The original COMMIT
        exception is always preserved -- COMMIT is deliberately never blindly
        retried.
        """
        rollback_exc = None
        if connection.in_transaction:
            rollback_exc = self._rollback_after_failure(connection)
        if rollback_exc is not None:
            _add_note(
                commit_exc,
                f"rollback after a failed {operation} COMMIT also failed: "
                f"{rollback_exc!r}",
            )
        _reraise_clarified(commit_exc, operation=operation)

    def _cleanup_failed_savepoint(
        self, connection, name: str, primary_exc: BaseException, *, operation: str
    ) -> None:
        """Clean up savepoint ``name`` after a body failure, preserving ``primary_exc``.

        The body exception is always the primary error: a cleanup step that fails
        is recorded as a *note* on it rather than allowed to replace it (Phase
        10B.1). ``ROLLBACK TO`` is attempted first; ``RELEASE`` is only attempted
        when the rollback succeeded, because releasing a savepoint whose changes
        were not rolled back would silently keep them. If either step fails the
        connection state cannot be proven, so the handle is invalidated
        (:meth:`_invalidate_connection`): an independent worker handle is closed
        immediately, while the shared handle is marked unusable and its physical
        close deferred.
        """
        rollback_to_exc = None
        try:
            connection.execute(f"ROLLBACK TO {name}")
        except BaseException as exc:
            rollback_to_exc = exc

        release_exc = None
        if rollback_to_exc is None:
            try:
                connection.execute(f"RELEASE {name}")
            except BaseException as exc:
                release_exc = exc

        if rollback_to_exc is not None:
            _add_note(
                primary_exc,
                f"rolling back to savepoint {name!r} after a failed {operation} "
                f"also failed: {rollback_to_exc!r}",
            )
        if release_exc is not None:
            _add_note(
                primary_exc,
                f"releasing savepoint {name!r} after a failed {operation} also "
                f"failed: {release_exc!r}",
            )
        if rollback_to_exc is not None or release_exc is not None:
            self._invalidate_connection(connection)

    @contextmanager
    def _nested_savepoint(self, connection, *, ensure_transaction: bool, operation: str):
        """Run nested work inside a scoped SQLite SAVEPOINT on ``connection``.

        A nested transaction must never commit the connection, so its work runs
        in a savepoint that is released on success or rolled back on error,
        leaving the enclosing transaction (and any unrelated outer work) intact.
        When ``ensure_transaction`` is set and no transaction is active a lazy
        ``BEGIN`` establishes the enclosing boundary first: releasing a savepoint
        that itself *started* the transaction would otherwise commit it.

        The original body exception is never replaced by a cleanup failure
        (Phase 10B.1): cleanup steps are attempted independently, secondary
        failures are recorded on the primary exception, and a savepoint whose
        cleanup cannot be verified leaves the handle invalidated
        (:meth:`_invalidate_connection`): an independent worker handle is closed
        immediately, while the shared handle is marked unusable and its physical
        close deferred.
        """
        name = f"atomic_lab_sp_{next(_SAVEPOINT_COUNTER)}"
        began_here = False
        if ensure_transaction and not connection.in_transaction:
            connection.execute("BEGIN")
            began_here = True
        try:
            connection.execute(f"SAVEPOINT {name}")
        except BaseException as exc:
            # The savepoint could not be established. If we opened the enclosing
            # transaction ourselves, undo that BEGIN so a failed savepoint never
            # leaves an orphan transaction behind; a cleanup that also fails is
            # recorded and leaves the handle invalidated.
            if began_here:
                rollback_exc = self._rollback_after_failure(connection)
                if rollback_exc is not None:
                    _add_note(
                        exc,
                        f"cleanup after a failed savepoint ({operation}) also "
                        f"failed: {rollback_exc!r}",
                    )
            _reraise_clarified(exc, operation=operation)
        try:
            yield connection
        except BaseException as exc:
            self._cleanup_failed_savepoint(connection, name, exc, operation=operation)
            _reraise_clarified(exc, operation=operation)
        else:
            try:
                connection.execute(f"RELEASE {name}")
            except BaseException as exc:
                # The savepoint could not be released: the connection is left in
                # a state we cannot trust, so it is closed / marked unusable
                # rather than silently assumed clean.
                self._invalidate_connection(connection)
                _reraise_clarified(exc, operation=operation)

    @contextmanager
    def _worker_transaction(self, connection):
        """Atomic batch transaction on a caller-owned (worker) connection.

        Used when the coverage reconciliation is driven from the maintenance
        worker on its own handle: ``BEGIN IMMEDIATE`` takes the write lock so the
        batch, its checkpoint and its state transition commit together, exactly as
        they do on the shared handle under :meth:`_explicit_transaction`.
        ``busy_timeout`` (set by :meth:`write_connection`) lets the batch wait for
        a concurrent writer instead of failing.

        A failed COMMIT is recovered explicitly (Phase 10B.1): the still-active
        transaction is rolled back, and if that rollback also fails the
        worker-owned connection is closed rather than reused in an unknown state.
        The original COMMIT error is always preserved, so maintenance stays
        resumable from its last committed checkpoint.

        A failed *body* likewise verifies its rollback: a rollback that fails or
        that returns without ending the transaction invalidates the handle
        (Phase 10B.1). An independent worker-owned handle is closed immediately,
        while the shared GUI handle is *marked* unusable with its physical close
        deferred (:meth:`_invalidate_connection`), so it is never reused in an
        unknown state. This holds even when the caller did not wrap the call in
        :meth:`write_connection`.

        Only this method distinguishes an independent worker handle from the
        shared handle: a worker-owned handle is used as-is, while the shared
        handle is refused outright when it is already marked broken, so a caller
        can never drive a batch through an invalidated shared connection.

        Lock order: coordinator admission, then the cross-process database mutex,
        then the SQLite transaction. A maintenance thread that owns the lease and
        the mutex is privileged/recursive and proceeds without waiting.
        """
        if connection is self._connection:
            self._assert_shared_connection_usable()
        with self._writes.write_admission():
            with self.cross_process_lock():
                try:
                    connection.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    _reraise_clarified(exc, operation="worker write")
                try:
                    yield connection
                except BaseException as exc:
                    # The body failed: roll the batch back so the connection is
                    # left clean for the caller. Rollback success is *verified*;
                    # a rollback that fails or leaves the transaction active
                    # closes/invalidates the handle rather than reusing it in an
                    # unknown state. The original error is still what propagates
                    # and the secondary failure is recorded on it, not hidden.
                    rollback_exc = self._rollback_after_failure(connection)
                    if rollback_exc is not None:
                        _add_note(
                            exc,
                            "rollback after a failed worker write also failed: "
                            f"{rollback_exc!r}",
                        )
                    _reraise_clarified(exc, operation="worker write")
                else:
                    try:
                        connection.execute("COMMIT")
                    except BaseException as commit_exc:
                        self._recover_failed_commit(
                            connection,
                            commit_exc,
                            operation="worker write",
                        )

    @contextmanager
    def _explicit_transaction(self):
        """Migration-owned transaction: ``BEGIN IMMEDIATE`` or a nested SAVEPOINT.

        Deliberately does not touch ``isolation_level``; if the connection is
        already inside a transaction the request nests through a SAVEPOINT so the
        outer owner keeps control of the commit. COMMIT and ROLLBACK are issued
        explicitly so the transaction boundary is owned by the migration.

        The nested path reuses the common :meth:`_nested_savepoint` helper and the
        top-level recovery reuses :meth:`_rollback_after_failure` /
        :meth:`_recover_failed_commit`, so explicit and ordinary transactions
        share one savepoint/rollback-cleanup implementation instead of two
        subtle variants (Phase 10B.1). A failed COMMIT is recovered explicitly:
        the still-active transaction is rolled back and *verified*, and a handle
        that cannot be returned to a known state is marked unusable rather than
        reused.

        Lock order: coordinator admission, the cross-process database mutex, then
        ``self._lock``, then the SQLite transaction. The mutex and ``_lock`` are
        only ever taken after admission, so a maintenance owner (which never
        holds a normal admission) can always take them without waiting behind a
        deferred writer.

        Lifecycle revalidation (Phase 10K.3): the pre-admission check can be
        preempted -- ``close()`` may complete while this transaction is parked
        before admission. The shared-connection state is therefore rechecked
        *after* admission is granted and before SQLite is touched, so a
        transaction that resumes behind a shutdown is refused
        (:class:`SharedConnectionUnusable`) instead of running on a closed
        connection.
        """
        self._assert_shared_connection_usable()
        with self._writes.write_admission():
            # Revalidate after admission: a concurrent close may have completed
            # while this transaction was parked before the gate.
            self._assert_shared_connection_usable()
            with self.cross_process_lock():
                with self._lock:
                    connection = self._connection
                    if connection.in_transaction:
                        # Already inside a transaction (a migration step nested in
                        # another): nest through the shared savepoint helper so the
                        # outer owner keeps control of the commit.
                        with self._nested_savepoint(
                            connection,
                            ensure_transaction=False,
                            operation="migration write",
                        ):
                            yield connection
                        return
                    try:
                        connection.execute("BEGIN IMMEDIATE")
                    except sqlite3.OperationalError as exc:
                        _reraise_clarified(exc, operation="migration write")
                    try:
                        yield connection
                    except BaseException as exc:
                        rollback_exc = self._rollback_after_failure(connection)
                        if rollback_exc is not None:
                            _add_note(
                                exc,
                                "rollback after a failed migration write also failed: "
                                f"{rollback_exc!r}",
                            )
                        _reraise_clarified(exc, operation="migration write")
                    else:
                        try:
                            connection.execute("COMMIT")
                        except BaseException as commit_exc:
                            self._recover_failed_commit(
                                connection,
                                commit_exc,
                                operation="migration write",
                            )

    @contextmanager
    def transaction(
        self, *, timeout: float | None = INTERACTIVE_CROSS_PROCESS_WRITE_TIMEOUT
    ):
        """Normal application write: admission, then commit/rollback, then release.

        Admission is held for the whole transaction and only released after the
        commit (or rollback) completes, so a write is never reported as
        successful before it has durably committed, and exclusive maintenance can
        never start until the transaction it is waiting on has finished. The
        cross-process database mutex is held across the whole transaction too, so
        a second Atomic Lab instance serializes against this write instead of
        racing it.

        This is the GUI-originated (interactive) write path, so its default
        ``timeout`` is the short :data:`INTERACTIVE_CROSS_PROCESS_WRITE_TIMEOUT`:
        it waits at most ~200 ms for the cross-process mutex and then raises a
        retryable :class:`DatabaseBusyError` instead of freezing the interface
        behind another instance. The write is never silently discarded -- the
        caller retries the whole transaction, or defers it through
        :attr:`interactive_write_queue`. A background caller that may legitimately
        wait longer passes ``timeout=CROSS_PROCESS_WRITE_TIMEOUT``.

        Nesting (Phase 10B.1): the outermost context owns the real transaction
        boundary and commits (or, on any failure, rolls back) the whole
        connection. A nested context runs inside a SQLite SAVEPOINT and never
        commits the connection, so:
        * an inner failure rolls back only the inner work and, once caught by the
          outer caller, leaves unrelated outer work intact;
        * an uncaught inner failure still lets the outer context roll everything
          back;
        * the interactive savepoint is scoped and safely named, and admission,
          the cross-process mutex and ``_lock`` remain held re-entrantly by the
          same thread in the established order.

        Lifecycle revalidation (Phase 10K.3): the shared-connection usability
        check below can be preempted by a concurrent ``close()`` that completes
        before this transaction reaches admission. The state is therefore
        rechecked *after* admission is granted and before SQLite is touched, so
        a transaction that was waiting behind shutdown is refused
        (:class:`SharedConnectionUnusable`) rather than resuming on a closed
        connection. A re-entrant (nested) admission by the same thread simply
        re-observes the already-validated state.
        """
        self._assert_shared_connection_usable()
        transaction_committed = False
        with self._writes.write_admission():
            # Revalidate after admission: a concurrent close may have completed
            # while this transaction was parked before the gate.
            self._assert_shared_connection_usable()
            try:
                with self.cross_process_lock(timeout):
                    with self._lock:
                        depth = getattr(self._txn_state, "depth", 0)
                        if depth == 0 and not self._connection.in_transaction:
                            # Outermost transaction: owns commit/rollback.
                            self._txn_state.depth = 1
                            try:
                                try:
                                    yield self._connection
                                except BaseException as exc:
                                    rollback_exc = self._rollback_after_failure(
                                        self._connection
                                    )
                                    if rollback_exc is not None:
                                        _add_note(
                                            exc,
                                            "rollback after a failed application "
                                            f"write also failed: {rollback_exc!r}",
                                        )
                                    _reraise_clarified(
                                        exc, operation="application write"
                                    )
                                try:
                                    self._connection.commit()
                                    transaction_committed = True
                                except BaseException as commit_exc:
                                    self._recover_failed_commit(
                                        self._connection,
                                        commit_exc,
                                        operation="application write",
                                    )
                            finally:
                                self._txn_state.depth = 0
                        else:
                            # Nested: a scoped savepoint; never commits here.
                            self._txn_state.depth = depth + 1
                            try:
                                with self._nested_savepoint(
                                    self._connection,
                                    ensure_transaction=True,
                                    operation="application write",
                                ):
                                    yield self._connection
                            finally:
                                self._txn_state.depth = depth
            except ProcessLockReleaseError as exc:
                if transaction_committed:
                    exc.transaction_committed = True
                raise
            except ProcessLockTimeout as exc:
                raise DatabaseBusyError(
                    f"another Atomic Lab process is writing {self.path.name!r}; the "
                    f"interactive write could not start within {timeout}s - retry "
                    "shortly (the write was not applied)"
                ) from exc

    @contextmanager
    def read_connection(self):
        self._register_reader()
        connection = None
        try:
            if self.path == Path(":memory:"):
                with self._lock:
                    yield self._connection
                return

            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=5.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            yield connection
        finally:
            if connection is None:
                self._unregister_reader()
            else:
                # A failed physical close leaves the handle possibly open: it is
                # retained and tracked and its lease stays counted (Phase 10K.3)
                # instead of being silently dropped.
                self._close_independent_connection(connection)

    @contextmanager
    def write_connection(self):
        """Yield a worker-owned writable connection for maintenance writes.

        Explorer's PGN backfill runs on a ``QThreadPool`` worker; a SQLite
        connection must never be shared across threads, so the worker opens its
        own connection here (as Explorer's reads already do through
        :meth:`read_connection`) instead of touching the shared GUI-thread
        connection. ``busy_timeout`` lets a concurrent writer wait rather than
        fail immediately with ``SQLITE_BUSY``. ``:memory:`` databases cannot be
        shared across connections, so there the single shared connection is
        yielded under the per-database lock.

        Refused while the shared connection is marked unusable (Phase 10B.1):
        the database is not in a trustworthy state until it is reopened, so no
        read or write path may silently proceed.
        """
        self._register_reader()
        connection = None
        try:
            if self.path == Path(":memory:"):
                with self._lock:
                    yield self._connection
                return

            connection = sqlite3.connect(str(self.path), timeout=5.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            yield connection
        finally:
            if connection is None:
                self._unregister_reader()
            else:
                # A failed physical close leaves the handle possibly open: it is
                # retained and tracked and its lease stays counted (Phase 10K.3)
                # instead of being silently dropped.
                self._close_independent_connection(connection)

    def close(self, timeout: float | None = None) -> None:
        """Close the shared connection, waiting for active readers to drain first.

        The reader gate remains closed through physical close. A timeout leaves
        the connection untouched and reopens admission; a physical-close failure
        leaves the gate closed and marks the handle uncertain.

        Writer-coordination closure (Phase 10K.3): the whole close runs under the
        exclusive maintenance lease, so it (a) blocks any *new* transaction
        admission and (b) waits for the transactions already admitted to finish
        before the physical close. Because the lease blocks admission until
        ``_permanently_closed`` has been set and released, a transaction parked
        before admission resumes only to revalidate the lifecycle state and is
        refused -- it can never run on the closed connection. The lease keeps the
        established lock order (coordinator admission -> cross-process mutex ->
        ``_lock``): ``_drain_shared_readers`` still runs without ``_lock``.
        """
        with self._readers_lock:
            if self._permanently_closed:
                return
        with self._writes.maintenance_lease():
            self._drain_shared_readers(
                SHARED_READER_DRAIN_TIMEOUT if timeout is None else timeout
            )

            with self._lock:
                connection = self._connection
                if connection is not None:
                    self._shared_connection_broken = True
                    try:
                        connection.close()
                    except BaseException:
                        self._shared_connection_broken = True
                        self._shared_connection_uncertain = True
                        raise
                with self._readers_lock:
                    self._permanently_closed = True
                    self._readers_draining = True
                    self._readers_lock.notify_all()
            # Release the cross-process mutex handle so a later instance is not
            # left contending with a kernel object this process no longer needs.
            if self._process_lock is not None:
                self._process_lock.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()


def peek_database_state(path: str | Path) -> DatabaseState:
    """Module-level convenience wrapper around :meth:`Database.peek_database_state`."""
    return Database.peek_database_state(path)
class SharedReadersBusy(RuntimeError):
    """Raised when a shared-connection close/replacement could not drain active readers."""
