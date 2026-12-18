from __future__ import annotations

import contextlib
import hashlib
import json
import math
import sqlite3
import threading
import time
import uuid
import weakref
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal, Mapping

from atomic_lab.importing.lichess_staging import (
    DurableCheckpoint,
    StagingVerificationError,
    MANIFEST_FORMAT_VERSION,
    parse_checkpoint,
)
from atomic_lab.storage.database import CROSS_PROCESS_WRITE_TIMEOUT, Database
from atomic_lab.storage.process_lock import DatabaseProcessLock, mutex_name_for


@dataclass(frozen=True)
class GameRecord:
    id: int
    created_at: str
    white: str
    black: str
    result: str
    initial_fen: str
    pgn: str
    variant: str
    source: str


@dataclass(frozen=True)
class MoveAnalysisRecord:
    id: int
    game_id: int
    ply: int
    position_fen: str
    move_uci: str
    san: str
    best_move: str
    eval_before: int
    eval_after: int
    eval_loss: int
    variations_json: str
    explanation: str
    classification: str
    mistake_category: str | None
    created_at: str
    player_username: str | None = None
    account_source: str | None = None
    is_main_player: int = 0


@dataclass(frozen=True)
class PlayerMistakeRow:
    """A stored mistake joined with the colour the player had and the source game.

    Returned by :meth:`MoveRepository.mistakes_by_username` so a single indexed
    query can serve quiz generation without a per-game query round-trip.
    """

    move: MoveAnalysisRecord
    player_color: str
    source_white: str | None
    source_black: str | None
    source_result: str | None


@dataclass(frozen=True)
class CategoryCount:
    category: str
    count: int


@dataclass(frozen=True)
class RecentMistake:
    """A stored mistake joined with its source game for dashboard listings."""

    game_id: int
    ply: int
    position_fen: str
    san: str
    classification: str
    eval_loss: int
    played_at: str | None
    opponent: str
    opponent_elo: str | None
    is_main_player: bool


@dataclass(frozen=True)
class PlayerRating:
    """Latest stored rating for the configured player account."""

    rating: int
    source: str
    sample: int


@dataclass(frozen=True)
class AccuracyPoint:
    date: str
    accuracy: float


@dataclass(frozen=True)
class StatisticsSummary:
    total_games: int
    total_moves: int
    mistakes: int
    blunders: int
    average_accuracy: float
    category_counts: dict[str, int]
    accuracy_trend: tuple[AccuracyPoint, ...]
    improvement: float


@dataclass(frozen=True)
class ResultTally:
    """Wins/losses/draws for a set of games from one player's perspective."""

    games: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0

    @property
    def win_rate(self) -> float:
        """Share of games won, as a percentage of the tally's games."""
        return round(self.wins * 100.0 / self.games, 1) if self.games else 0.0

    @property
    def score_percent(self) -> float:
        """Chess score (win = 1, draw = 0.5), as a percentage."""
        if not self.games:
            return 0.0
        return round((self.wins + self.draws * 0.5) * 100.0 / self.games, 1)


@dataclass(frozen=True)
class BreakdownEntry:
    """A labelled result tally used for platform/opponent/period breakdowns."""

    label: str
    tally: ResultTally


@dataclass(frozen=True)
class GamePerformance:
    """Result statistics derived from the stored imported-game records.

    ``configured`` is False when no player account is available, in which case
    only the game-independent breakdowns (platform, variant) are meaningful and
    the player-scoped tallies are empty rather than invented.
    """

    configured: bool
    username: str | None
    variant: str | None
    overall: ResultTally
    as_white: ResultTally
    as_black: ResultTally
    by_platform: tuple[BreakdownEntry, ...]
    by_opponent: tuple[BreakdownEntry, ...]
    by_period: tuple[BreakdownEntry, ...]
    variants: tuple[str, ...]


@dataclass(frozen=True)
class QuizRecord:
    id: int
    created_at: str
    mode: str
    difficulty: str
    source_move_id: int | None
    position_fen: str
    best_move: str
    played_move: str
    san: str | None
    explanation: str
    source_kind: str
    source_position_id: int | None
    player_color: str | None
    source_white: str | None
    source_black: str | None
    source_result: str | None
    engine_data: str | None
    mistake_category: str | None = None
    completed_at: str | None = None
    puzzle_key: str | None = None


@dataclass(frozen=True)
class CategoryAttemptStats:
    category: str
    attempts: int
    mistakes: int
    correct: int
    accuracy: float


@dataclass(frozen=True)
class ImportJobRecord:
    id: int
    source_kind: str
    source_name: str
    status: str
    total_games: int
    processed_games: int
    imported_games: int
    skipped_games: int
    positions_added: int
    checkpoint: str | None
    error: str | None
    created_at: str
    updated_at: str


LICHESS_RUN_SOURCE_KIND = "lichess_import_run"
LICHESS_CHUNK_SOURCE_KIND = "lichess_import_chunk"
LICHESS_CHECKPOINT_VERSION = 5
DEFAULT_LICHESS_CHUNK_SIZE = 5_000
LICHESS_CHUNK_STATES = frozenset(
    {
        "queued",
        "downloading",
        "staged",
        "importing",
        "completed",
        "paused",
        "failed",
        "interrupted",
    }
)
_LICHESS_CHUNK_TRANSITIONS = {
    "queued": frozenset({"downloading", "paused", "failed", "interrupted"}),
    "downloading": frozenset(
        {"staged", "importing", "completed", "paused", "failed", "interrupted"}
    ),
    "staged": frozenset({"importing", "completed", "paused", "failed", "interrupted"}),
    "importing": frozenset({"completed", "paused", "failed", "interrupted"}),
    "paused": frozenset({"downloading", "staged", "importing", "failed", "interrupted"}),
    "failed": frozenset({"downloading", "interrupted"}),
    "interrupted": frozenset({"downloading", "failed"}),
    "completed": frozenset(),
}
_LICHESS_PROGRESS_KEYS = (
    "discovered",
    "ndjson_received",
    "parsed",
    "accepted_atomic",
    "staged",
    "db_committed",
    "duplicate_skipped",
    "valid_filtered",
    "invalid_rejected",
    "failed",
)
_LICHESS_RUN_V4_CHECKPOINT_KEYS = frozenset(
    {
        "type",
        "version",
        "run_id",
        "account",
        "filters",
        "chunk_target_size",
        "total_games",
    }
)
_LICHESS_CHUNK_V4_CHECKPOINT_KEYS = frozenset(
    {
        "type",
        "version",
        "run_id",
        "sequence",
        "account",
        "filters",
        "chunk_target_size",
        "chunk_limit",
        "total_games",
        "progress",
        "retries",
        "lease",
        "resume_status",
        "last_durable_imported",
        "input_closed",
        "input_games",
        "cursor",
        "cursor_state",
        "legacy_cursor",
        "last_outcome",
        "recovered_at",
        "recovered_abandoned_mutex",
    }
)
_LICHESS_RUN_CHECKPOINT_KEYS = _LICHESS_RUN_V4_CHECKPOINT_KEYS | frozenset(
    {
        "export_identity",
        "observed_source_records",
        "stream_termination",
        "stream_complete",
        "legacy_unreconciled",
    }
)
_LICHESS_CHUNK_CHECKPOINT_KEYS = _LICHESS_CHUNK_V4_CHECKPOINT_KEYS | frozenset(
    {"staging_checkpoint", "staging_reconciliation", "finalization"}
)
_LICHESS_FINALIZATION_KEYS = frozenset(
    {
        "state",
        "checkpoint_identity",
        "seal_identity",
        "payload_sha256",
        "manifest_identity",
        "manifest_sha256",
        "verified_record_count",
    }
)
_LICHESS_CHECKPOINT_IDENTITY_KEYS = frozenset(
    {
        "byte_offset",
        "chunk_sequence",
        "format_version",
        "prefix_sha256",
        "record_count",
        "run_uuid",
    }
)
_LICHESS_SEAL_IDENTITY_KEYS = frozenset(
    {"run_uuid", "chunk_sequence", "sha256"}
)
_LICHESS_MANIFEST_IDENTITY_KEYS = frozenset(
    {"run_uuid", "chunk_sequence", "format_version", "payload_sha256"}
)
_LICHESS_TERMINATION_REASONS = frozenset(
    {
        "stream_exhausted",
        "user_maximum_reached",
        "cancelled",
        "interrupted",
        "failed",
    }
)
_LICHESS_EXPORT_IDENTITY_KEYS = frozenset(
    {
        "account",
        "since",
        "until",
        "sort",
        "performance_type",
        "pgn_in_json",
        "tags",
        "moves",
        "clocks",
        "evals",
        "ongoing",
        "finished",
        "user_maximum",
    }
)
_ACTIVE_CHUNK_CLAIMS: dict[object, threading.Thread] = {}
_ACTIVE_CHUNK_CLAIMS_GUARD = threading.Lock()


def _reserve_chunk_claim(key: object) -> threading.Thread | None:
    thread = threading.current_thread()
    with _ACTIVE_CHUNK_CLAIMS_GUARD:
        owner = _ACTIVE_CHUNK_CLAIMS.get(key)
        if (
            isinstance(key, tuple)
            and key
            and isinstance(key[0], weakref.ReferenceType)
            and key[0]() is None
        ):
            owner = None
        if owner is not None and owner.is_alive():
            return None
        _ACTIVE_CHUNK_CLAIMS[key] = thread
        return thread


def _release_chunk_claim(key: object, owner: threading.Thread) -> None:
    with _ACTIVE_CHUNK_CLAIMS_GUARD:
        if _ACTIVE_CHUNK_CLAIMS.get(key) is owner:
            del _ACTIVE_CHUNK_CLAIMS[key]


class LichessImportCheckpointError(ValueError):
    """A Lichess run or chunk checkpoint is malformed or unsupported."""


@dataclass(frozen=True)
class LichessRunRecord:
    job: ImportJobRecord
    run_id: str
    account: str
    filters: dict[str, Any]
    chunk_target_size: int
    total_games: int | None
    export_identity: dict[str, Any] | None = None
    observed_source_records: int | None = None
    stream_termination: str | None = None
    stream_complete: bool = False
    legacy_unreconciled: bool = False


@dataclass(frozen=True)
class LichessChunkRecord:
    job: ImportJobRecord
    run_id: str
    sequence: int
    chunk_target_size: int
    total_games: int | None
    progress: dict[str, int]
    retries: int
    lease_owner: str | None
    lease_expires_at: float | None
    last_durable_imported: dict[str, Any] | None
    input_closed: bool
    input_games: int | None
    cursor: int | None = 0
    cursor_state: Literal["ready", "unreconciled_v2"] = "ready"
    legacy_cursor: bool = False
    staging_checkpoint: dict[str, Any] | None = None
    staging_reconciliation: str = "uninitialized"
    finalization: dict[str, Any] | None = None

    @property
    def status(self) -> str:
        return self.job.status

    @property
    def processable(self) -> bool:
        return self.cursor_state == "ready"


@dataclass(frozen=True)
class LichessRunSummary:
    run: LichessRunRecord
    chunks: tuple[LichessChunkRecord, ...]
    status: str
    retryable: bool
    errors: tuple[str, ...]
    received_games: int
    staged_games: int
    processed_games: int
    imported_games: int
    duplicate_games: int
    filtered_games: int
    rejected_games: int
    failed_games: int


class _ChunkClaimLock:
    """A per-chunk kernel mutex held for the lifetime of an active claim."""

    def __init__(
        self,
        registry_key: object,
        registry_owner: threading.Thread,
        lock: DatabaseProcessLock | None = None,
    ) -> None:
        self._registry_key = registry_key
        self._registry_owner = registry_owner
        self._lock = lock
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        try:
            if self._lock is not None:
                try:
                    self._lock.release()
                finally:
                    self._lock.close()
        finally:
            _release_chunk_claim(self._registry_key, self._registry_owner)
            self._released = True


class LichessChunkClaim:
    """Thread-affine owner handle for a claimed chunk."""

    def __init__(
        self,
        repository: "ImportRepository",
        job_id: int,
        owner_token: str,
        status: str,
        claim_lock: _ChunkClaimLock,
    ) -> None:
        self.repository = repository
        self.job_id = job_id
        self.owner_token = owner_token
        self.status = status
        self._claim_lock = claim_lock
        self._thread_id = threading.get_ident()
        self._released = False

    def _assert_thread(self) -> None:
        if threading.get_ident() != self._thread_id:
            raise RuntimeError("Lichess chunk claims must be used by their owning thread")
        if self._released:
            raise RuntimeError("Lichess chunk claim has been released")

    def renew(self, *, lease_seconds: float = 60.0) -> LichessChunkRecord:
        self._assert_thread()
        return self.repository._renew_lichess_chunk_claim(
            self, lease_seconds=lease_seconds
        )

    def record_progress(
        self,
        *,
        discovered: int = 0,
        ndjson_received: int = 0,
        staged: int = 0,
        staging_checkpoint: DurableCheckpoint | None = None,
        observed_source_records: int | None = None,
    ) -> LichessChunkRecord:
        self._assert_thread()
        return self.repository._record_lichess_chunk_progress(
            self,
            discovered=discovered,
            ndjson_received=ndjson_received,
            staged=staged,
            staging_checkpoint=staging_checkpoint,
            observed_source_records=observed_source_records,
        )

    def record_finalization(
        self, finalization: Mapping[str, Any]
    ) -> LichessChunkRecord:
        self._assert_thread()
        return self.repository._record_lichess_chunk_finalization(
            self, finalization=finalization
        )

    def close_input(self, *, expected_games: int) -> LichessChunkRecord:
        self._assert_thread()
        return self.repository._close_lichess_chunk_input(
            self, expected_games=expected_games
        )

    def transition(
        self,
        status: Literal[
            "queued",
            "downloading",
            "staged",
            "importing",
            "completed",
            "paused",
            "failed",
            "interrupted",
        ],
        *,
        error: str | None = None,
    ) -> LichessChunkRecord:
        self._assert_thread()
        record = self.repository._transition_lichess_chunk(
            self, status=status, error=error
        )
        self.status = record.status
        if record.status in {"completed", "paused", "failed", "interrupted"}:
            self._release_lock()
        return record

    def _release_lock(self) -> None:
        if self._released:
            return
        self._claim_lock.release()
        self._released = True

    def release(self) -> None:
        if self._released:
            return
        self._assert_thread()
        try:
            if self.status not in {"completed", "paused", "failed", "interrupted"}:
                self.transition("paused")
        finally:
            self._release_lock()

    def __enter__(self) -> "LichessChunkClaim":
        self._assert_thread()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        try:
            if not self._released and self.status not in {
                "completed",
                "paused",
                "failed",
                "interrupted",
            }:
                self.transition("interrupted" if exc_type is not None else "paused")
        finally:
            self._release_lock()
        return False


@dataclass(frozen=True)
class ImportedGameRecord:
    id: int
    job_id: int
    source_kind: str
    source_game_id: str | None
    white: str | None
    black: str | None
    result: str
    variant: str
    played_at: int | None
    pgn_hash: str
    created_at: str
    pgn: str | None = None
    analyzed_game_id: int | None = None
    white_elo: str | None = None
    black_elo: str | None = None
    time_control: str | None = None
    site: str | None = None
    date_played: str | None = None
    explorer_indexed: int = 0


@dataclass(frozen=True)
class ImportedPositionRecord:
    id: int
    game_id: int
    ply: int
    fen: str
    played_move: str
    result: str
    created_at: str


@dataclass(frozen=True)
class CorpusStats:
    jobs: int
    games: int
    positions: int
    quizzed_positions: int


@dataclass(frozen=True)
class QuizAttemptRecord:
    id: int
    quiz_id: int
    attempted_move: str
    correct: bool
    score: int
    created_at: str
    eval_loss: int = 0
    classification: str | None = None
    used_hint: bool = False


def _display_date(date_played: object, played_at: object, created_at: object) -> str | None:
    """Normalise the various stored date formats into a short display string."""
    if date_played:
        return str(date_played).replace(".", "-")
    if played_at:
        try:
            return datetime.fromtimestamp(int(str(played_at)), tz=timezone.utc).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OSError):
            pass
    if created_at:
        return str(created_at)[:10]
    return None


MOVE_CLASSIFICATIONS: tuple[str, ...] = ("best", "good", "inaccuracy", "mistake", "blunder")
VALID_RESULTS: frozenset[str] = frozenset({"1-0", "0-1", "1/2-1/2", "*"})


class GameRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(
        self,
        white: str,
        black: str,
        result: str,
        initial_fen: str,
        pgn: str,
        source: str = "manual",
    ) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO games(white, black, result, initial_fen, pgn, variant, source)
                VALUES (?, ?, ?, ?, ?, 'Atomic', ?)
                """,
                (white, black, result, initial_fen, pgn, source),
            )
            return int(cursor.lastrowid)

    def update_pgn(self, game_id: int, pgn: str) -> None:
        with self.database.transaction() as connection:
            connection.execute("UPDATE games SET pgn = ? WHERE id = ?", (pgn, game_id))

    def update(
        self,
        game_id: int,
        *,
        white: str | None = None,
        black: str | None = None,
        result: str | None = None,
        pgn: str | None = None,
    ) -> bool:
        """Edit a stored game's metadata and/or PGN in a single transaction.

        Only the supplied fields change, and the whole edit is committed
        atomically so a validation error can never leave a partial update. The
        result string is validated against the accepted Atomic result codes.
        Returns True when a row was updated.
        """
        assignments: list[str] = []
        params: list[object] = []
        if white is not None:
            assignments.append("white = ?")
            params.append(white.strip())
        if black is not None:
            assignments.append("black = ?")
            params.append(black.strip())
        if result is not None:
            normalized = result.strip()
            if normalized not in VALID_RESULTS:
                raise ValueError(f"Invalid result code: {result!r}")
            assignments.append("result = ?")
            params.append(normalized)
        if pgn is not None:
            assignments.append("pgn = ?")
            params.append(pgn)
        if not assignments:
            return False
        params.append(game_id)
        with self.database.transaction() as connection:
            cursor = connection.execute(
                f"UPDATE games SET {', '.join(assignments)} WHERE id = ?", params
            )
            return cursor.rowcount > 0

    def delete(self, game_id: int) -> None:
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM games WHERE id = ?", (game_id,))

    def get(self, game_id: int) -> GameRecord | None:
        with self.database.shared_read() as connection:
            row = connection.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
        return GameRecord(**dict(row)) if row is not None else None

    def recent(self, limit: int = 50) -> list[GameRecord]:
        with self.database.shared_read() as connection:
            rows = connection.execute(
                "SELECT * FROM games ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [GameRecord(**dict(row)) for row in rows]

    def analyzed_games(self, limit: int = 100) -> list[GameRecord]:
        with self.database.shared_read() as connection:
            rows = connection.execute(
                """
                SELECT g.* FROM games g
                WHERE EXISTS (SELECT 1 FROM move_analyses m WHERE m.game_id = g.id)
                ORDER BY g.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [GameRecord(**dict(row)) for row in rows]

    def count(self) -> int:
        with self.database.shared_read() as connection:
            return int(connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])


class ImportRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _begin_immediate(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")

    @staticmethod
    def _job_from_row(row: sqlite3.Row | None) -> ImportJobRecord | None:
        return ImportJobRecord(**dict(row)) if row is not None else None

    @staticmethod
    def _assert_legacy_job(connection: sqlite3.Connection, job_id: int) -> None:
        row = connection.execute(
            "SELECT source_kind FROM import_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if row is not None and row["source_kind"] in {
            LICHESS_RUN_SOURCE_KIND,
            LICHESS_CHUNK_SOURCE_KIND,
        }:
            raise ValueError(
                "Lichess run and chunk jobs require their versioned lifecycle APIs"
            )

    @staticmethod
    def _checkpoint(job: ImportJobRecord, expected_type: str) -> dict[str, Any]:
        try:
            checkpoint = json.loads(job.checkpoint or "")
        except (TypeError, json.JSONDecodeError) as exc:
            raise LichessImportCheckpointError(
                f"Import job {job.id} has an invalid Lichess checkpoint"
            ) from exc
        if not isinstance(checkpoint, dict) or checkpoint.get("type") != expected_type:
            raise LichessImportCheckpointError(
                f"Import job {job.id} does not contain a {expected_type} checkpoint"
            )
        version = checkpoint.get("version")
        if type(version) is not int or version not in {2, 3, 4, LICHESS_CHECKPOINT_VERSION}:
            raise LichessImportCheckpointError(
                f"Import job {job.id} uses unsupported checkpoint version {version!r}"
            )
        if version == 2:
            if expected_type == "lichess_run":
                if checkpoint.keys() != _LICHESS_RUN_V4_CHECKPOINT_KEYS:
                    raise LichessImportCheckpointError(
                        f"Import job {job.id} has an invalid V2 Lichess run shape"
                    )
            elif expected_type == "lichess_chunk":
                legacy_keys = _LICHESS_CHUNK_V4_CHECKPOINT_KEYS - {
                    "cursor",
                    "cursor_state",
                    "legacy_cursor",
                    "last_outcome",
                }
                if not legacy_keys.issuperset(checkpoint.keys()) or not (
                    legacy_keys - {"recovered_at", "recovered_abandoned_mutex"}
                ).issubset(checkpoint.keys()):
                    raise LichessImportCheckpointError(
                        f"Import job {job.id} has an invalid V2 Lichess chunk shape"
                    )
            else:
                raise LichessImportCheckpointError(
                    f"Unknown Lichess checkpoint type {expected_type!r}"
                )
            checkpoint["version"] = 4
            version = 4
            if expected_type == "lichess_chunk":
                if job.processed_games == 0:
                    checkpoint["cursor"] = 0
                    checkpoint["cursor_state"] = "ready"
                    checkpoint["legacy_cursor"] = False
                else:
                    checkpoint["cursor"] = None
                    checkpoint["cursor_state"] = "unreconciled_v2"
                    checkpoint["legacy_cursor"] = False
                checkpoint["last_outcome"] = None
        elif expected_type == "lichess_run":
            expected_keys = (
                _LICHESS_RUN_CHECKPOINT_KEYS
                if version == LICHESS_CHECKPOINT_VERSION
                else _LICHESS_RUN_V4_CHECKPOINT_KEYS
            )
            if checkpoint.keys() != expected_keys:
                raise LichessImportCheckpointError(
                    f"Import job {job.id} has an invalid V{version} Lichess run shape"
                )
        elif expected_type == "lichess_chunk":
            if version == 3:
                checkpoint["cursor_state"] = "ready"
            elif version == 4:
                # V4 checkpoints written before cursor_state was introduced
                # have explicit cursors and retain their prior ready semantics.
                checkpoint.setdefault("cursor_state", "ready")
            allowed_keys = (
                _LICHESS_CHUNK_CHECKPOINT_KEYS
                if version == LICHESS_CHECKPOINT_VERSION
                else _LICHESS_CHUNK_V4_CHECKPOINT_KEYS
            )
            required_keys = allowed_keys - {
                "recovered_at",
                "recovered_abandoned_mutex",
            }
            if version == LICHESS_CHECKPOINT_VERSION:
                required_keys = required_keys - {"finalization"}
            if version in {3, 4}:
                required_keys = required_keys - {"cursor_state"}
            if not allowed_keys.issuperset(checkpoint.keys()) or not required_keys.issubset(
                checkpoint.keys()
            ):
                raise LichessImportCheckpointError(
                    f"Import job {job.id} has an invalid V{version} Lichess chunk shape"
                )
        else:
            raise LichessImportCheckpointError(
                f"Unknown Lichess checkpoint type {expected_type!r}"
            )
        return checkpoint

    @staticmethod
    def _serialize_checkpoint(checkpoint: dict[str, Any]) -> str:
        return json.dumps(checkpoint, separators=(",", ":"), sort_keys=True)

    @staticmethod
    def _valid_record_fingerprint(value: object) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 64
            and all(character in "0123456789abcdef" for character in value)
        )

    @staticmethod
    def _operation_identity(**fields: Any) -> str:
        serialized = json.dumps(fields, separators=(",", ":"), sort_keys=True)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def _upgrade_checkpoint(
        self,
        connection: sqlite3.Connection,
        job: ImportJobRecord,
        expected_type: str,
    ) -> ImportJobRecord:
        try:
            raw_checkpoint = json.loads(job.checkpoint or "")
        except (TypeError, json.JSONDecodeError):
            raw_checkpoint = None
        if not isinstance(raw_checkpoint, dict):
            self._checkpoint(job, expected_type)
            raise AssertionError("checkpoint validation returned without a checkpoint")
        version = raw_checkpoint.get("version")
        needs_cursor_state = (
            version == 4
            and expected_type == "lichess_chunk"
            and "cursor_state" not in raw_checkpoint
        )
        if version not in {2, 3, 4} and not needs_cursor_state:
            return job

        checkpoint = self._checkpoint(job, expected_type)
        if expected_type == "lichess_run":
            self._run_record(job)
        else:
            self._chunk_record(job)
        if version == 3:
            checkpoint["version"] = 4
            if (
                expected_type == "lichess_chunk"
                and checkpoint["cursor"] > 0
                and checkpoint["last_outcome"] is not None
            ):
                checkpoint["last_outcome"] = None
                checkpoint["legacy_cursor"] = True
        elif (
            version == 2
            and expected_type == "lichess_chunk"
            and job.status == "completed"
        ):
            # Completed V2 chunks are readable but their persisted record is immutable.
            return job
        checkpoint["version"] = LICHESS_CHECKPOINT_VERSION
        if expected_type == "lichess_run":
            checkpoint.update(
                {
                    "export_identity": None,
                    "observed_source_records": None,
                    "stream_termination": None,
                    "stream_complete": False,
                    "legacy_unreconciled": True,
                }
            )
        else:
            checkpoint.update(
                {
                    "staging_checkpoint": None,
                    "staging_reconciliation": "legacy_unreconciled",
                    "finalization": None,
                }
            )
        serialized = self._serialize_checkpoint(checkpoint)
        self._begin_immediate(connection)
        cursor = connection.execute(
            """
            UPDATE import_jobs SET checkpoint = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = ? AND checkpoint = ?
            """,
            (serialized, job.id, job.status, job.checkpoint),
        )
        if cursor.rowcount == 1:
            updated_row = connection.execute(
                "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
            ).fetchone()
            updated = self._job_from_row(updated_row)
            assert updated is not None
            if expected_type == "lichess_run":
                self._run_record(updated)
            else:
                self._chunk_record(updated)
            return updated

        current = self._job_from_row(
            connection.execute(
                "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
            ).fetchone()
        )
        if current is None:
            raise LichessImportCheckpointError(
                f"Import job {job.id} disappeared during checkpoint migration"
            )
        if expected_type == "lichess_run":
            self._run_record(current)
        else:
            self._chunk_record(current)
        return current

    def _upgrade_checkpoint_if_needed(
        self, job: ImportJobRecord, expected_type: str
    ) -> ImportJobRecord:
        self._checkpoint(job, expected_type)
        raw_checkpoint = json.loads(job.checkpoint or "")
        if raw_checkpoint["version"] not in {2, 3, 4} and not (
            raw_checkpoint["version"] == 4
            and expected_type == "lichess_chunk"
            and "cursor_state" not in raw_checkpoint
        ):
            return job
        with self.database.transaction(
            timeout=CROSS_PROCESS_WRITE_TIMEOUT
        ) as connection:
            self._begin_immediate(connection)
            current = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            if current is None:
                raise LichessImportCheckpointError(
                    f"Import job {job.id} disappeared during checkpoint migration"
                )
            return self._upgrade_checkpoint(connection, current, expected_type)

    @staticmethod
    def _validate_run_id(run_id: str | None) -> str:
        if run_id is None:
            return str(uuid.uuid4())
        try:
            return str(uuid.UUID(run_id))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("run_id must be a UUID") from exc

    @staticmethod
    def _validate_filters(filters: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            result = dict(filters or {})
        except (TypeError, ValueError) as exc:
            raise ValueError("Lichess filters must be a mapping") from exc
        forbidden = {
            "authorization",
            "password",
            "secret",
            "token",
            "api_key",
            "apikey",
            "credential",
        }

        def visit(value: Any) -> None:
            if isinstance(value, Mapping):
                for key, nested in value.items():
                    if not isinstance(key, str):
                        raise ValueError("Lichess filter keys must be strings")
                    normalized = key.lower().replace("-", "_")
                    if normalized in forbidden or any(
                        term in normalized
                        for term in ("password", "secret", "token", "credential", "auth")
                    ) or "apikey" in normalized:
                        raise ValueError("Credentials must not be stored in import filters")
                    visit(nested)
            elif isinstance(value, (list, tuple)):
                for nested in value:
                    visit(nested)

        visit(result)
        try:
            json.dumps(result, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("Lichess filters must be JSON serializable") from exc
        return result

    @staticmethod
    def _validate_export_identity(
        identity: Mapping[str, Any],
        *,
        account: str | None = None,
    ) -> dict[str, Any]:
        try:
            result = dict(identity)
        except (TypeError, ValueError) as exc:
            raise ValueError("Lichess export identity must be a mapping") from exc
        if result.keys() != _LICHESS_EXPORT_IDENTITY_KEYS:
            raise ValueError("Lichess export identity has an invalid shape")
        if (
            not isinstance(result.get("account"), str)
            or not result["account"].strip()
            or (account is not None and result["account"] != account)
            or (result.get("since") is not None and (
                type(result["since"]) is not int or result["since"] < 0
            ))
            or type(result.get("until")) is not int
            or result["until"] < 0
            or (
                result.get("since") is not None
                and result["since"] > result["until"]
            )
            or result.get("sort") != "dateDesc"
            or result.get("performance_type") != "atomic"
            or any(
                type(result.get(key)) is not bool
                for key in ("pgn_in_json", "tags", "moves", "clocks", "evals", "ongoing", "finished")
            )
            or (
                result.get("user_maximum") is not None
                and (
                    type(result["user_maximum"]) is not int
                    or result["user_maximum"] < 1
                )
            )
        ):
            raise ValueError("Lichess export identity contains invalid values")
        return result

    @staticmethod
    def _validate_finalization(
        finalization: Mapping[str, Any],
    ) -> dict[str, Any]:
        try:
            result = dict(finalization)
        except (TypeError, ValueError) as exc:
            raise ValueError("Lichess finalization must be a mapping") from exc
        if result.keys() != _LICHESS_FINALIZATION_KEYS:
            raise ValueError("Lichess finalization has an invalid shape")

        checkpoint_identity = result.get("checkpoint_identity")
        if (
            not isinstance(checkpoint_identity, dict)
            or checkpoint_identity.keys() != _LICHESS_CHECKPOINT_IDENTITY_KEYS
        ):
            raise ValueError("Lichess finalization checkpoint identity is invalid")
        try:
            parsed_checkpoint = parse_checkpoint(
                json.dumps(
                    checkpoint_identity,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
            )
        except (
            TypeError,
            ValueError,
            UnicodeEncodeError,
            StagingVerificationError,
        ) as exc:
            raise ValueError(
                "Lichess finalization checkpoint identity is invalid"
            ) from exc

        def valid_sha256(value: object) -> bool:
            return (
                isinstance(value, str)
                and len(value) == 64
                and value == value.lower()
                and all(char in "0123456789abcdef" for char in value)
            )

        seal_identity = result.get("seal_identity")
        manifest_identity = result.get("manifest_identity")
        if (
            not isinstance(seal_identity, dict)
            or seal_identity.keys() != _LICHESS_SEAL_IDENTITY_KEYS
            or seal_identity.get("run_uuid") != parsed_checkpoint.run_uuid
            or type(seal_identity.get("chunk_sequence")) is not int
            or seal_identity["chunk_sequence"] != parsed_checkpoint.chunk_sequence
            or not valid_sha256(seal_identity.get("sha256"))
            or not valid_sha256(result.get("payload_sha256"))
            or result["payload_sha256"] != parsed_checkpoint.prefix_sha256
            or not isinstance(manifest_identity, dict)
            or manifest_identity.keys() != _LICHESS_MANIFEST_IDENTITY_KEYS
            or manifest_identity.get("run_uuid") != parsed_checkpoint.run_uuid
            or type(manifest_identity.get("chunk_sequence")) is not int
            or manifest_identity["chunk_sequence"] != parsed_checkpoint.chunk_sequence
            or type(manifest_identity.get("format_version")) is not int
            or manifest_identity["format_version"] != MANIFEST_FORMAT_VERSION
            or manifest_identity.get("payload_sha256") != result["payload_sha256"]
        ):
            raise ValueError("Lichess finalization artifact identity is invalid")

        state = result.get("state")
        manifest_sha256 = result.get("manifest_sha256")
        verified_record_count = result.get("verified_record_count")
        if state == "intent":
            if manifest_sha256 is not None or verified_record_count is not None:
                raise ValueError("Lichess finalization intent contains verification data")
        elif state == "verified":
            if (
                not valid_sha256(manifest_sha256)
                or type(verified_record_count) is not int
                or verified_record_count < 1
                or verified_record_count != parsed_checkpoint.record_count
            ):
                raise ValueError("Lichess verified finalization metadata is invalid")
        else:
            raise ValueError("Lichess finalization state is invalid")

        result["checkpoint_identity"] = json.loads(
            parsed_checkpoint.to_payload().decode("utf-8")
        )
        return result

    @staticmethod
    def _run_source_name(run_id: str) -> str:
        return f"lichess-run:{run_id}"

    @classmethod
    def _chunk_source_name(cls, run_id: str, sequence: int) -> str:
        return f"{cls._run_source_name(run_id)}:chunk:{sequence}"

    @staticmethod
    def _run_record(job: ImportJobRecord) -> LichessRunRecord:
        checkpoint = ImportRepository._checkpoint(job, "lichess_run")
        version = checkpoint["version"]
        if (
            not isinstance(checkpoint.get("run_id"), str)
            or not isinstance(checkpoint.get("account"), str)
            or not checkpoint["account"].strip()
            or not isinstance(checkpoint.get("filters"), dict)
            or type(checkpoint.get("chunk_target_size")) is not int
            or checkpoint["chunk_target_size"] < 1
            or (
                checkpoint.get("total_games") is not None
                and (
                    type(checkpoint["total_games"]) is not int
                    or checkpoint["total_games"] < 0
                )
            )
            or job.total_games
            != (checkpoint["total_games"] or 0)
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has invalid Lichess run metadata"
            )
        export_identity = None
        observed_source_records = None
        stream_termination = None
        stream_complete = False
        legacy_unreconciled = True
        if version == LICHESS_CHECKPOINT_VERSION:
            export_identity = checkpoint.get("export_identity")
            observed_source_records = checkpoint.get("observed_source_records")
            stream_termination = checkpoint.get("stream_termination")
            stream_complete = checkpoint.get("stream_complete")
            legacy_unreconciled = checkpoint.get("legacy_unreconciled")
            if (
                type(legacy_unreconciled) is not bool
                or type(stream_complete) is not bool
                or (
                    observed_source_records is not None
                    and (
                        type(observed_source_records) is not int
                        or observed_source_records < 0
                    )
                )
                or (
                    stream_termination is not None
                    and (
                        not isinstance(stream_termination, str)
                        or stream_termination not in _LICHESS_TERMINATION_REASONS
                    )
                )
                or (
                    legacy_unreconciled
                    and (
                        export_identity is not None
                        or observed_source_records is not None
                        or stream_termination is not None
                        or stream_complete
                    )
                )
                or (
                    not legacy_unreconciled
                    and (
                        not isinstance(export_identity, dict)
                        or observed_source_records is None
                        or (stream_complete != (stream_termination == "stream_exhausted"))
                    )
                )
            ):
                raise LichessImportCheckpointError(
                    f"Import job {job.id} has invalid V5 Lichess stream metadata"
                )
            if not legacy_unreconciled:
                try:
                    export_identity = ImportRepository._validate_export_identity(
                        export_identity,
                        account=checkpoint["account"],
                    )
                except ValueError as exc:
                    raise LichessImportCheckpointError(
                        f"Import job {job.id} has invalid V5 Lichess export identity"
                    ) from exc
        try:
            run_id = ImportRepository._validate_run_id(checkpoint["run_id"])
            ImportRepository._validate_filters(checkpoint["filters"])
        except ValueError as exc:
            raise LichessImportCheckpointError(
                f"Import job {job.id} has invalid Lichess run metadata"
            ) from exc
        if (
            job.source_kind != LICHESS_RUN_SOURCE_KIND
            or job.source_name != ImportRepository._run_source_name(run_id)
            or job.status not in {"queued", "running", "paused", "completed"}
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} does not match its Lichess run checkpoint"
            )
        return LichessRunRecord(
            job=job,
            run_id=run_id,
            account=checkpoint["account"],
            filters=checkpoint["filters"],
            chunk_target_size=checkpoint["chunk_target_size"],
            total_games=checkpoint["total_games"],
            export_identity=export_identity,
            observed_source_records=observed_source_records,
            stream_termination=stream_termination,
            stream_complete=stream_complete,
            legacy_unreconciled=legacy_unreconciled,
        )

    @staticmethod
    def _chunk_record(job: ImportJobRecord) -> LichessChunkRecord:
        checkpoint = ImportRepository._checkpoint(job, "lichess_chunk")
        if (
            not isinstance(checkpoint.get("run_id"), str)
            or type(checkpoint.get("sequence")) is not int
            or checkpoint["sequence"] < 1
            or not isinstance(checkpoint.get("account"), str)
            or not checkpoint["account"].strip()
            or type(checkpoint.get("chunk_target_size")) is not int
            or checkpoint["chunk_target_size"] < 1
            or (
                checkpoint.get("total_games") is not None
                and (
                    type(checkpoint["total_games"]) is not int
                    or checkpoint["total_games"] < 0
                )
            )
            or type(checkpoint.get("retries")) is not int
            or checkpoint["retries"] < 0
            or not isinstance(checkpoint.get("cursor_state"), str)
            or checkpoint["cursor_state"] not in {"ready", "unreconciled_v2"}
            or (
                checkpoint["cursor_state"] == "ready"
                and (
                    type(checkpoint.get("cursor")) is not int
                    or checkpoint["cursor"] < 0
                    or checkpoint["cursor"] != job.processed_games
                )
            )
            or (
                checkpoint["cursor_state"] == "unreconciled_v2"
                and (
                    checkpoint.get("cursor") is not None
                    or job.processed_games <= 0
                    or checkpoint["legacy_cursor"]
                    or checkpoint.get("last_outcome") is not None
                )
            )
            or type(checkpoint.get("legacy_cursor")) is not bool
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has invalid Lichess chunk metadata"
            )
        progress = checkpoint.get("progress")
        if (
            not isinstance(progress, dict)
            or progress.keys() != set(_LICHESS_PROGRESS_KEYS)
            or any(
                type(progress.get(key)) is not int or progress[key] < 0
                for key in _LICHESS_PROGRESS_KEYS
            )
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has invalid Lichess progress counters"
            )
        staging_checkpoint = None
        staging_reconciliation = "legacy_unreconciled"
        if checkpoint["version"] == LICHESS_CHECKPOINT_VERSION:
            staging_checkpoint = checkpoint.get("staging_checkpoint")
            staging_reconciliation = checkpoint.get("staging_reconciliation")
            if not isinstance(staging_reconciliation, str) or staging_reconciliation not in {
                "uninitialized",
                "ready",
                "legacy_unreconciled",
            }:
                raise LichessImportCheckpointError(
                    f"Import job {job.id} has invalid staging reconciliation state"
                )
            if staging_checkpoint is None:
                if (
                    staging_reconciliation == "ready"
                    or (
                        staging_reconciliation == "uninitialized"
                        and (
                            progress["ndjson_received"] != 0
                            or progress["staged"] != 0
                        )
                    )
                ):
                    raise LichessImportCheckpointError(
                        f"Import job {job.id} has progress without a durable staging checkpoint"
                    )
            else:
                if not isinstance(staging_checkpoint, dict):
                    raise LichessImportCheckpointError(
                        f"Import job {job.id} has an invalid durable staging checkpoint"
                    )
                try:
                    checkpoint_bytes = json.dumps(
                        staging_checkpoint,
                        separators=(",", ":"),
                        sort_keys=True,
                    ).encode("utf-8")
                    parsed_staging_checkpoint = parse_checkpoint(checkpoint_bytes)
                except (TypeError, ValueError, UnicodeEncodeError, StagingVerificationError) as exc:
                    raise LichessImportCheckpointError(
                        f"Import job {job.id} has an invalid durable staging checkpoint"
                    ) from exc
                if (
                    staging_reconciliation != "ready"
                    or parsed_staging_checkpoint.run_uuid != checkpoint["run_id"]
                    or parsed_staging_checkpoint.chunk_sequence != checkpoint["sequence"]
                    or parsed_staging_checkpoint.record_count
                    != progress["ndjson_received"]
                    or parsed_staging_checkpoint.record_count != progress["staged"]
                ):
                    raise LichessImportCheckpointError(
                        f"Import job {job.id} has unreconciled durable staging progress"
                    )
                staging_checkpoint = json.loads(
                    parsed_staging_checkpoint.to_payload().decode("utf-8")
                )
            finalization = checkpoint.get("finalization")
            if finalization is not None:
                try:
                    finalization = ImportRepository._validate_finalization(
                        finalization
                    )
                except ValueError as exc:
                    raise LichessImportCheckpointError(
                        f"Import job {job.id} has invalid V5 finalization metadata"
                    ) from exc
                if (
                    staging_checkpoint is None
                    or finalization["checkpoint_identity"] != staging_checkpoint
                ):
                    raise LichessImportCheckpointError(
                        f"Import job {job.id} finalization checkpoint disagrees with durable progress"
                    )
        elif checkpoint["version"] != LICHESS_CHECKPOINT_VERSION:
            staging_checkpoint = None
            staging_reconciliation = "legacy_unreconciled"
            finalization = None
        input_closed = checkpoint.get("input_closed")
        input_games = checkpoint.get("input_games")
        if type(input_closed) is not bool or (
            input_closed
            and (
                type(input_games) is not int
                or input_games < 0
                or input_games > checkpoint["chunk_target_size"]
            )
        ) or (not input_closed and input_games is not None):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has invalid Lichess input-closure metadata"
            )
        if finalization is not None and (
            not input_closed
            or input_games <= 0
            or progress["ndjson_received"] != input_games
            or progress["staged"] != input_games
            or finalization["verified_record_count"] is not None
            and finalization["verified_record_count"] != input_games
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} finalization disagrees with closed chunk input"
            )
        lease = checkpoint.get("lease")
        if lease is not None and (
            not isinstance(lease, dict)
            or lease.keys() != {"owner", "expires_at"}
            or not isinstance(lease.get("owner"), str)
            or not lease["owner"]
            or type(lease.get("expires_at")) not in (int, float)
            or not math.isfinite(lease.get("expires_at"))
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has an invalid Lichess lease"
            )
        if job.status not in LICHESS_CHUNK_STATES:
            raise LichessImportCheckpointError(
                f"Import job {job.id} has an invalid Lichess state {job.status!r}"
            )
        try:
            normalized_run_id = ImportRepository._validate_run_id(checkpoint["run_id"])
            ImportRepository._validate_filters(checkpoint["filters"])
        except (KeyError, ValueError) as exc:
            raise LichessImportCheckpointError(
                f"Import job {job.id} has invalid Lichess chunk metadata"
            ) from exc
        if (
            job.source_kind != LICHESS_CHUNK_SOURCE_KIND
            or job.source_name
            != ImportRepository._chunk_source_name(
                normalized_run_id, checkpoint["sequence"]
            )
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} does not match its Lichess chunk checkpoint"
            )
        if (
            (job.status in {"downloading", "staged", "importing"})
            != (lease is not None)
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has a lease inconsistent with its Lichess state"
            )
        resume_status = checkpoint.get("resume_status")
        if resume_status is not None and (
            not isinstance(resume_status, str)
            or resume_status not in {"downloading", "staged", "importing"}
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has an invalid resume state"
            )
        if checkpoint["cursor_state"] == "ready" and (
            job.imported_games != progress["db_committed"]
            or job.processed_games
            != progress["db_committed"]
            + progress["duplicate_skipped"]
            + progress["valid_filtered"]
            + progress["invalid_rejected"]
            or job.skipped_games
            != progress["duplicate_skipped"]
            + progress["valid_filtered"]
            + progress["invalid_rejected"]
            or job.processed_games > progress["ndjson_received"]
            or (
                input_closed
                and job.processed_games > input_games
            )
            or progress["parsed"]
            != progress["accepted_atomic"] + progress["valid_filtered"]
            or progress["accepted_atomic"]
            != progress["db_committed"] + progress["duplicate_skipped"]
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has unreconciled Lichess progress"
            )
        chunk_limit = checkpoint.get("chunk_limit")
        if (
            type(chunk_limit) is not int
            or chunk_limit < 0
            or chunk_limit > checkpoint["chunk_target_size"]
            or job.total_games
            != (chunk_limit if checkpoint["total_games"] is not None else 0)
            or progress["ndjson_received"] > chunk_limit
            or progress["staged"] > chunk_limit
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has an invalid Lichess chunk limit"
            )
        if checkpoint["cursor_state"] == "ready" and input_closed and (
            progress["ndjson_received"] != input_games
            or (
                checkpoint["total_games"] is not None
                and input_games != chunk_limit
            )
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has inconsistent Lichess input-closure counts"
            )
        last_durable = checkpoint.get("last_durable_imported")
        if last_durable is not None and (
            not isinstance(last_durable, dict)
            or last_durable.keys()
            != {"database_game_id", "source_game_id", "played_at"}
            or type(last_durable.get("database_game_id")) is not int
            or last_durable["database_game_id"] < 1
            or not isinstance(last_durable.get("source_game_id"), (str, type(None)))
            or type(last_durable.get("played_at")) not in (int, type(None))
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has an invalid durable game checkpoint"
            )
        if checkpoint["cursor_state"] == "ready" and (
            (last_durable is not None) != (progress["db_committed"] > 0)
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has unreconciled durable-game metadata"
            )
        if (
            (
                "recovered_at" in checkpoint
                and (
                    type(checkpoint["recovered_at"]) not in (int, float)
                    or not math.isfinite(checkpoint["recovered_at"])
                )
            )
            or (
                "recovered_abandoned_mutex" in checkpoint
                and type(checkpoint["recovered_abandoned_mutex"]) is not bool
            )
            or (
                ("recovered_at" in checkpoint)
                != ("recovered_abandoned_mutex" in checkpoint)
            )
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has invalid recovery metadata"
            )
        last_outcome = checkpoint.get("last_outcome")
        outcome_keys = {
            "sequence",
            "source_record_sha256",
            "kind",
            "stored",
            "database_game_id",
            "positions_added",
        }
        if checkpoint["version"] in {4, LICHESS_CHECKPOINT_VERSION}:
            outcome_keys.add("operation_identity")
        if checkpoint["cursor_state"] == "unreconciled_v2":
            if last_outcome is not None:
                raise LichessImportCheckpointError(
                    f"Import job {job.id} has an outcome for an unreconciled V2 cursor"
                )
        elif checkpoint["cursor"] == 0:
            if last_outcome is not None or checkpoint["legacy_cursor"]:
                raise LichessImportCheckpointError(
                    f"Import job {job.id} has an outcome without a committed cursor"
                )
        elif last_outcome is None:
            if not checkpoint["legacy_cursor"]:
                raise LichessImportCheckpointError(
                    f"Import job {job.id} is missing its committed outcome"
                )
        elif (
            checkpoint["legacy_cursor"]
            or not isinstance(last_outcome, dict)
            or last_outcome.keys() != outcome_keys
            or type(last_outcome.get("sequence")) is not int
            or last_outcome["sequence"] != checkpoint["cursor"]
            or not ImportRepository._valid_record_fingerprint(
                last_outcome.get("source_record_sha256")
            )
            or (
                checkpoint["version"] in {4, LICHESS_CHECKPOINT_VERSION}
                and not ImportRepository._valid_record_fingerprint(
                    last_outcome.get("operation_identity")
                )
            )
            or last_outcome.get("kind") not in {"accepted", "filtered", "invalid"}
            or type(last_outcome.get("stored")) is not bool
            or (
                last_outcome.get("database_game_id") is not None
                and (
                    type(last_outcome["database_game_id"]) is not int
                    or last_outcome["database_game_id"] < 1
                )
            )
            or type(last_outcome.get("positions_added")) is not int
            or last_outcome["positions_added"] < 0
            or (
                last_outcome["kind"] != "accepted"
                and (last_outcome["stored"] or last_outcome["positions_added"])
            )
            or (
                not last_outcome["stored"] and last_outcome["positions_added"] != 0
            )
            or (
                last_outcome["stored"]
                != (last_outcome.get("database_game_id") is not None)
            )
            or (
                last_outcome["stored"]
                and (
                    last_durable is None
                    or last_durable["database_game_id"]
                    != last_outcome["database_game_id"]
                )
            )
        ):
            raise LichessImportCheckpointError(
                f"Import job {job.id} has an invalid committed outcome"
            )
        return LichessChunkRecord(
            job=job,
            run_id=normalized_run_id,
            sequence=checkpoint["sequence"],
            chunk_target_size=checkpoint["chunk_target_size"],
            total_games=checkpoint["total_games"],
            progress=dict(progress),
            retries=checkpoint["retries"],
            lease_owner=lease.get("owner") if lease else None,
            lease_expires_at=lease.get("expires_at") if lease else None,
            last_durable_imported=last_durable,
            input_closed=input_closed,
            input_games=input_games,
            cursor=checkpoint["cursor"],
            cursor_state=checkpoint["cursor_state"],
            legacy_cursor=checkpoint["legacy_cursor"],
            staging_checkpoint=staging_checkpoint,
            staging_reconciliation=staging_reconciliation,
            finalization=finalization,
        )

    def create_lichess_run(
        self,
        account: str,
        *,
        filters: Mapping[str, Any] | None = None,
        export_identity: Mapping[str, Any] | None = None,
        total_games: int | None = None,
        chunk_target_size: int = DEFAULT_LICHESS_CHUNK_SIZE,
        run_id: str | None = None,
    ) -> LichessRunRecord:
        account = account.strip()
        if not account:
            raise ValueError("Lichess account cannot be empty")
        if total_games is not None and (
            type(total_games) is not int or total_games < 0
        ):
            raise ValueError("total_games must be a non-negative integer or None")
        if type(chunk_target_size) is not int or chunk_target_size < 1:
            raise ValueError("chunk_target_size must be a positive integer")
        normalized_run_id = self._validate_run_id(run_id)
        normalized_filters = self._validate_filters(filters)
        identity_was_supplied = export_identity is not None
        if export_identity is None:
            export_identity = {
                "account": account,
                "since": None,
                "until": int(time.time() * 1000),
                "sort": "dateDesc",
                "performance_type": "atomic",
                "pgn_in_json": True,
                "tags": True,
                "moves": True,
                "clocks": False,
                "evals": False,
                "ongoing": False,
                "finished": True,
                "user_maximum": None,
            }
        normalized_identity = self._validate_export_identity(
            export_identity,
            account=account,
        )
        source_name = self._run_source_name(normalized_run_id)
        checkpoint = {
            "type": "lichess_run",
            "version": LICHESS_CHECKPOINT_VERSION,
            "run_id": normalized_run_id,
            "account": account,
            "filters": normalized_filters,
            "chunk_target_size": chunk_target_size,
            "total_games": total_games,
            "export_identity": normalized_identity,
            "observed_source_records": 0,
            "stream_termination": None,
            "stream_complete": False,
            "legacy_unreconciled": False,
        }
        serialized = self._serialize_checkpoint(checkpoint)
        with self.database.transaction() as connection:
            # The existing cross-process writer mutex plus BEGIN IMMEDIATE
            # serializes this lookup/insert, so the existing schema needs no
            # uniqueness migration for API-created run identities.
            self._begin_immediate(connection)
            rows = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name = ?
                """,
                (LICHESS_RUN_SOURCE_KIND, source_name),
            ).fetchall()
            if len(rows) > 1:
                raise LichessImportCheckpointError(
                    f"Duplicate persistent Lichess run identity: {normalized_run_id}"
                )
            row = rows[0] if rows else None
            if row is not None:
                existing = self._job_from_row(row)
                assert existing is not None
                existing = self._upgrade_checkpoint(
                    connection, existing, "lichess_run"
                )
                current = self._run_record(existing)
                if (
                    current.account != account
                    or current.filters != normalized_filters
                    or current.chunk_target_size != chunk_target_size
                    or current.total_games != total_games
                    or (
                        identity_was_supplied
                        and current.export_identity != normalized_identity
                    )
                ):
                    raise ValueError("run_id already exists with different import settings")
                return current
            cursor = connection.execute(
                """
                INSERT INTO import_jobs(
                    source_kind, source_name, status, total_games, checkpoint
                ) VALUES (?, ?, 'queued', ?, ?)
                """,
                (
                    LICHESS_RUN_SOURCE_KIND,
                    source_name,
                    total_games or 0,
                    serialized,
                ),
            )
            row = connection.execute(
                "SELECT * FROM import_jobs WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            job = self._job_from_row(row)
            assert job is not None
            return self._run_record(job)

    def get_lichess_run(self, run_id: str) -> LichessRunRecord | None:
        normalized_run_id = self._validate_run_id(run_id)
        with self.database.shared_read() as connection:
            row = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name = ?
                """,
                (
                    LICHESS_RUN_SOURCE_KIND,
                    self._run_source_name(normalized_run_id),
                ),
            ).fetchone()
            job = self._job_from_row(row)
        if job is None:
            return None
        job = self._upgrade_checkpoint_if_needed(job, "lichess_run")
        return self._run_record(job)

    def begin_lichess_stream(self, run_id: str) -> LichessRunRecord:
        normalized_run_id = self._validate_run_id(run_id)
        with self.database.transaction() as connection:
            self._begin_immediate(connection)
            row = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name = ?
                """,
                (
                    LICHESS_RUN_SOURCE_KIND,
                    self._run_source_name(normalized_run_id),
                ),
            ).fetchone()
            job = self._job_from_row(row)
            if job is None:
                raise KeyError(f"Lichess import run not found: {normalized_run_id}")
            job = self._upgrade_checkpoint(connection, job, "lichess_run")
            run = self._run_record(job)
            if run.legacy_unreconciled or run.export_identity is None:
                raise ValueError(
                    "Legacy Lichess runs without a frozen export identity require a new run"
                )
            if run.stream_complete:
                return run
            if run.stream_termination == "user_maximum_reached":
                return run
            if run.stream_termination is None:
                return run
            checkpoint = self._checkpoint(job, "lichess_run")
            checkpoint["stream_termination"] = None
            updated = connection.execute(
                """
                UPDATE import_jobs SET checkpoint = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = ? AND checkpoint = ?
                """,
                (
                    self._serialize_checkpoint(checkpoint),
                    job.id,
                    job.status,
                    job.checkpoint,
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Lichess run changed while starting stream recovery")
            persisted = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert persisted is not None
            return self._run_record(persisted)

    def record_lichess_stream_termination(
        self,
        run_id: str,
        termination_reason: str,
    ) -> LichessRunRecord:
        if (
            not isinstance(termination_reason, str)
            or termination_reason not in _LICHESS_TERMINATION_REASONS
        ):
            raise ValueError("Invalid Lichess stream termination reason")
        normalized_run_id = self._validate_run_id(run_id)
        with self.database.transaction() as connection:
            self._begin_immediate(connection)
            row = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name = ?
                """,
                (
                    LICHESS_RUN_SOURCE_KIND,
                    self._run_source_name(normalized_run_id),
                ),
            ).fetchone()
            job = self._job_from_row(row)
            if job is None:
                raise KeyError(f"Lichess import run not found: {normalized_run_id}")
            job = self._upgrade_checkpoint(connection, job, "lichess_run")
            run = self._run_record(job)
            if run.legacy_unreconciled or run.export_identity is None:
                raise ValueError("Cannot terminate an unreconciled legacy Lichess run")
            if run.stream_complete:
                if termination_reason == "stream_exhausted":
                    return run
                raise ValueError("A verified exhausted Lichess stream is immutable")
            stream_complete = termination_reason == "stream_exhausted"
            if stream_complete:
                if (
                    run.observed_source_records is None
                    or run.total_games != run.observed_source_records
                    or (
                        run.export_identity["user_maximum"] is not None
                        and run.observed_source_records
                        >= run.export_identity["user_maximum"]
                    )
                ):
                    raise ValueError(
                        "Exact source exhaustion requires a known total below the user maximum"
                    )
            if termination_reason == "user_maximum_reached" and (
                run.export_identity["user_maximum"] is None
                or run.observed_source_records != run.export_identity["user_maximum"]
            ):
                raise ValueError(
                    "User-maximum termination requires the exact frozen maximum count"
                )
            checkpoint = self._checkpoint(job, "lichess_run")
            checkpoint["stream_termination"] = termination_reason
            checkpoint["stream_complete"] = stream_complete
            updated = connection.execute(
                """
                UPDATE import_jobs SET checkpoint = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = ? AND checkpoint = ?
                """,
                (
                    self._serialize_checkpoint(checkpoint),
                    job.id,
                    job.status,
                    job.checkpoint,
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Lichess run changed while recording termination")
            persisted = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert persisted is not None
            return self._run_record(persisted)

    def set_lichess_run_total(
        self, run_id: str, total_games: int
    ) -> LichessRunRecord:
        if type(total_games) is not int or total_games < 0:
            raise ValueError("total_games must be a non-negative integer")
        normalized_run_id = self._validate_run_id(run_id)
        with self.database.transaction() as connection:
            self._begin_immediate(connection)
            row = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name = ?
                """,
                (
                    LICHESS_RUN_SOURCE_KIND,
                    self._run_source_name(normalized_run_id),
                ),
            ).fetchone()
            job = self._job_from_row(row)
            if job is None:
                raise KeyError(f"Lichess import run not found: {normalized_run_id}")
            job = self._upgrade_checkpoint(connection, job, "lichess_run")
            current = self._run_record(job)
            if job.status == "completed":
                raise ValueError("Completed Lichess import runs are immutable")
            chunks = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name LIKE ?
                """,
                (
                    LICHESS_CHUNK_SOURCE_KIND,
                    f"{self._run_source_name(normalized_run_id)}:chunk:%",
                ),
            ).fetchall()
            chunk_jobs = [
                self._upgrade_checkpoint(connection, chunk_job, "lichess_chunk")
                for item in chunks
                if (chunk_job := self._job_from_row(item)) is not None
            ]
            if any(not self._chunk_record(item).processable for item in chunk_jobs):
                raise ValueError(
                    "Cannot update a Lichess run with an unreconciled V2 chunk cursor"
                )
            max_sequence = max(
                (self._chunk_record(item).sequence for item in chunk_jobs),
                default=0,
            )
            max_chunks = (total_games + current.chunk_target_size - 1) // current.chunk_target_size
            if max_sequence > max_chunks:
                raise ValueError("total_games is smaller than the already-created chunk range")
            checkpoint = self._checkpoint(job, "lichess_run")
            checkpoint["total_games"] = total_games
            serialized = self._serialize_checkpoint(checkpoint)
            cursor = connection.execute(
                """
                UPDATE import_jobs SET total_games = ?, checkpoint = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = ? AND checkpoint = ?
                """,
                (total_games, serialized, job.id, job.status, job.checkpoint),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Lichess import run changed during total update")
            for chunk_job in chunk_jobs:
                chunk = self._chunk_record(chunk_job)
                chunk_limit = min(
                    current.chunk_target_size,
                    total_games - (chunk.sequence - 1) * current.chunk_target_size,
                )
                chunk_checkpoint = self._checkpoint(chunk_job, "lichess_chunk")
                received = chunk_checkpoint["progress"]["ndjson_received"]
                if (
                    chunk_job.processed_games > chunk_limit
                    or received > chunk_limit
                    or (
                        chunk_checkpoint["input_closed"]
                        and chunk_checkpoint["input_games"] != chunk_limit
                    )
                ):
                    raise ValueError(
                        "total_games is smaller than already-processed chunk progress"
                    )
                if chunk.status == "completed":
                    if (
                        chunk_job.processed_games != chunk_limit
                        or received != chunk_limit
                    ):
                        raise ValueError(
                            "total_games does not match an already-completed chunk"
                        )
                    continue
                chunk_checkpoint["total_games"] = total_games
                chunk_checkpoint["chunk_limit"] = chunk_limit
                update = connection.execute(
                    """
                    UPDATE import_jobs SET total_games = ?, checkpoint = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = ? AND checkpoint = ?
                    """,
                    (
                        chunk_limit,
                        self._serialize_checkpoint(chunk_checkpoint),
                        chunk_job.id,
                        chunk_job.status,
                        chunk_job.checkpoint,
                    ),
                )
                if update.rowcount != 1:
                    raise RuntimeError("Lichess chunk changed during total update")
            updated = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert updated is not None
            return self._run_record(updated)

    def create_lichess_chunk(
        self, run_id: str, *, sequence: int | None = None
    ) -> LichessChunkRecord | None:
        normalized_run_id = self._validate_run_id(run_id)
        with self.database.transaction() as connection:
            self._begin_immediate(connection)
            run_row = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name = ?
                """,
                (
                    LICHESS_RUN_SOURCE_KIND,
                    self._run_source_name(normalized_run_id),
                ),
            ).fetchone()
            run_job = self._job_from_row(run_row)
            if run_job is None:
                raise KeyError(f"Lichess import run not found: {normalized_run_id}")
            run_job = self._upgrade_checkpoint(
                connection, run_job, "lichess_run"
            )
            run = self._run_record(run_job)
            if run_job.status == "completed":
                raise ValueError("Completed Lichess import runs cannot create chunks")
            chunk_rows = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name LIKE ?
                """,
                (
                    LICHESS_CHUNK_SOURCE_KIND,
                    f"{self._run_source_name(normalized_run_id)}:chunk:%",
                ),
            ).fetchall()
            existing: dict[int, ImportJobRecord] = {}
            for chunk_row in chunk_rows:
                chunk_job = self._job_from_row(chunk_row)
                assert chunk_job is not None
                chunk_job = self._upgrade_checkpoint(
                    connection, chunk_job, "lichess_chunk"
                )
                chunk = self._chunk_record(chunk_job)
                if chunk.sequence in existing:
                    raise LichessImportCheckpointError(
                        f"Duplicate Lichess chunk sequence {chunk.sequence} "
                        f"for run {normalized_run_id}"
                    )
                existing[chunk.sequence] = chunk_job
                if not chunk.processable:
                    raise ValueError(
                        "Cannot create a Lichess chunk after an unreconciled V2 cursor"
                    )
            next_sequence = max(existing, default=0) + 1
            selected = next_sequence if sequence is None else sequence
            if type(selected) is not int or selected < 1:
                raise ValueError("chunk sequence must be a positive integer")
            if selected in existing:
                return self._chunk_record(existing[selected])
            if selected != next_sequence:
                raise ValueError("Lichess chunks must be created in sequence")
            if run.total_games is None and existing:
                previous = self._chunk_record(existing[next_sequence - 1])
                if (
                    previous.input_closed
                    and previous.input_games is not None
                    and previous.input_games < run.chunk_target_size
                ):
                    raise ValueError(
                        "A partial unknown-total chunk must be the final chunk"
                    )
            if run.total_games is not None:
                max_chunks = (
                    run.total_games + run.chunk_target_size - 1
                ) // run.chunk_target_size
                if selected > max_chunks:
                    return None
                chunk_limit = min(
                    run.chunk_target_size,
                    run.total_games - (selected - 1) * run.chunk_target_size,
                )
            else:
                chunk_limit = run.chunk_target_size
            checkpoint = {
                "type": "lichess_chunk",
                "version": LICHESS_CHECKPOINT_VERSION,
                "run_id": normalized_run_id,
                "sequence": selected,
                "account": run.account,
                "filters": run.filters,
                "chunk_target_size": run.chunk_target_size,
                "chunk_limit": chunk_limit,
                "total_games": run.total_games,
                "progress": {key: 0 for key in _LICHESS_PROGRESS_KEYS},
                "retries": 0,
                "lease": None,
                "resume_status": None,
                "last_durable_imported": None,
                "input_closed": False,
                "input_games": None,
                "cursor": 0,
                "cursor_state": "ready",
                "legacy_cursor": False,
                "last_outcome": None,
                "staging_checkpoint": None,
                "staging_reconciliation": "uninitialized",
                "finalization": None,
            }
            cursor = connection.execute(
                """
                INSERT INTO import_jobs(
                    source_kind, source_name, status, total_games, checkpoint
                ) VALUES (?, ?, 'queued', ?, ?)
                """,
                (
                    LICHESS_CHUNK_SOURCE_KIND,
                    self._chunk_source_name(normalized_run_id, selected),
                    chunk_limit if run.total_games is not None else 0,
                    self._serialize_checkpoint(checkpoint),
                ),
            )
            if run_job.status == "queued":
                updated_run = connection.execute(
                    """
                    UPDATE import_jobs SET status = 'running',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = ? AND checkpoint = ?
                    """,
                    (run_job.id, run_job.status, run_job.checkpoint),
                )
                if updated_run.rowcount != 1:
                    raise RuntimeError("Lichess import run changed while creating a chunk")
            chunk_job = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (cursor.lastrowid,)
                ).fetchone()
            )
            assert chunk_job is not None
            return self._chunk_record(chunk_job)

    def get_lichess_chunk(self, job_id: int) -> LichessChunkRecord | None:
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT * FROM import_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            job = self._job_from_row(row)
        if job is None or job.source_kind != LICHESS_CHUNK_SOURCE_KIND:
            return None
        job = self._upgrade_checkpoint_if_needed(job, "lichess_chunk")
        return self._chunk_record(job)

    def list_lichess_chunks(self, run_id: str) -> list[LichessChunkRecord]:
        normalized_run_id = self._validate_run_id(run_id)
        with self.database.shared_read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name LIKE ?
                ORDER BY id
                """,
                (
                    LICHESS_CHUNK_SOURCE_KIND,
                    f"{self._run_source_name(normalized_run_id)}:chunk:%",
                ),
            ).fetchall()
        jobs = [
            self._upgrade_checkpoint_if_needed(job, "lichess_chunk")
            for row in rows
            if (job := self._job_from_row(row)) is not None
        ]
        chunks = [self._chunk_record(job) for job in jobs]
        sequences = [chunk.sequence for chunk in chunks]
        if len(sequences) != len(set(sequences)):
            raise LichessImportCheckpointError(
                f"Run {normalized_run_id} contains duplicate chunk sequences"
            )
        return sorted(chunks, key=lambda chunk: chunk.sequence)

    def list_unfinished_lichess_chunks(self) -> list[LichessChunkRecord]:
        with self.database.shared_read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND status != 'completed'
                ORDER BY id
                """,
                (LICHESS_CHUNK_SOURCE_KIND,),
            ).fetchall()
        jobs = [
            self._upgrade_checkpoint_if_needed(job, "lichess_chunk")
            for row in rows
            if (job := self._job_from_row(row)) is not None
        ]
        return [self._chunk_record(job) for job in jobs]

    def list_unfinished_lichess_runs(self) -> list[LichessRunRecord]:
        with self.database.shared_read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND status != 'completed'
                ORDER BY id
                """,
                (LICHESS_RUN_SOURCE_KIND,),
            ).fetchall()
        jobs = [
            self._upgrade_checkpoint_if_needed(job, "lichess_run")
            for row in rows
            if (job := self._job_from_row(row)) is not None
        ]
        return [self._run_record(job) for job in jobs]

    @staticmethod
    def _lichess_run_summary(
        run: LichessRunRecord,
        chunks: list[LichessChunkRecord],
    ) -> LichessRunSummary:
        if run.job.status == "completed":
            status = "completed"
        elif run.stream_termination == "failed" or any(
            chunk.status == "failed" for chunk in chunks
        ):
            status = "failed"
        elif run.stream_termination == "interrupted" or any(
            chunk.status == "interrupted" for chunk in chunks
        ):
            status = "interrupted"
        elif any(
            chunk.status in {"downloading", "staged", "importing"}
            for chunk in chunks
        ):
            now = time.time()
            status = (
                "running"
                if any(
                    chunk.lease_expires_at is not None
                    and chunk.lease_expires_at > now
                    for chunk in chunks
                    if chunk.status in {"downloading", "staged", "importing"}
                )
                else "interrupted"
            )
        elif run.job.status == "paused" or any(
            chunk.status == "paused" for chunk in chunks
        ):
            status = "paused"
        elif run.stream_termination == "cancelled":
            status = "cancelled"
        elif (
            run.stream_termination == "user_maximum_reached"
            and all(chunk.status == "completed" for chunk in chunks)
        ):
            status = "user_maximum_reached"
        elif run.stream_complete:
            status = "interrupted"
        elif not chunks:
            status = "queued"
        else:
            status = "interrupted"

        errors: list[str] = []
        if run.job.error:
            errors.append(run.job.error)
        for chunk in chunks:
            if chunk.job.error and chunk.job.error not in errors:
                errors.append(chunk.job.error)
        retryable = (
            not run.legacy_unreconciled
            and all(chunk.processable for chunk in chunks)
            and (
                status in {"paused", "interrupted", "cancelled"}
                or status == "queued"
                or (
                    status == "failed"
                    and (
                        not chunks
                        or any(
                            chunk.status in {"paused", "interrupted"}
                            for chunk in chunks
                        )
                    )
                )
            )
        )
        return LichessRunSummary(
            run=run,
            chunks=tuple(chunks),
            status=status,
            retryable=retryable,
            errors=tuple(errors),
            received_games=sum(
                chunk.progress["ndjson_received"] for chunk in chunks
            ),
            staged_games=sum(chunk.progress["staged"] for chunk in chunks),
            processed_games=sum(chunk.job.processed_games for chunk in chunks),
            imported_games=sum(chunk.job.imported_games for chunk in chunks),
            duplicate_games=sum(
                chunk.progress["duplicate_skipped"] for chunk in chunks
            ),
            filtered_games=sum(
                chunk.progress["valid_filtered"] for chunk in chunks
            ),
            rejected_games=sum(
                chunk.progress["invalid_rejected"] for chunk in chunks
            ),
            failed_games=sum(chunk.progress["failed"] for chunk in chunks),
        )

    def list_lichess_runs(
        self, *, limit: int = 100, offset: int = 0
    ) -> list[LichessRunSummary]:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        with self.database.shared_read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ?
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (LICHESS_RUN_SOURCE_KIND, limit, offset),
            ).fetchall()
        runs = [
            self._run_record(
                self._upgrade_checkpoint_if_needed(job, "lichess_run")
            )
            for row in rows
            if (job := self._job_from_row(row)) is not None
        ]
        return [
            self._lichess_run_summary(
                run,
                self.list_lichess_chunks(run.run_id),
            )
            for run in runs
        ]

    def pause_lichess_run(self, run_id: str) -> LichessRunRecord:
        """Persist a resumable pause after its worker has stopped at a safe boundary.

        The importer mutex prevents a new worker from racing the pause write.
        Callers must first signal cooperative cancellation and wait for the
        worker to release its claims and ownership on the worker thread.
        """
        from atomic_lab.importing.lichess_importer_ownership import (
            lichess_importer_lock,
        )

        normalized_run_id = self._validate_run_id(run_id)
        with lichess_importer_lock(self.database).hold(0):
            with self.database.transaction(timeout=None) as connection:
                self._begin_immediate(connection)
                row = connection.execute(
                    """
                    SELECT * FROM import_jobs
                    WHERE source_kind = ? AND source_name = ?
                    """,
                    (
                        LICHESS_RUN_SOURCE_KIND,
                        self._run_source_name(normalized_run_id),
                    ),
                ).fetchone()
                job = self._job_from_row(row)
                if job is None:
                    raise KeyError(f"Lichess import run not found: {normalized_run_id}")
                job = self._upgrade_checkpoint(connection, job, "lichess_run")
                run = self._run_record(job)
                if run.legacy_unreconciled:
                    raise ValueError(
                        "Legacy Lichess runs without frozen identity cannot be paused safely"
                    )
                if job.status == "completed":
                    raise ValueError("Completed Lichess import runs cannot be paused")

                chunk_rows = connection.execute(
                    """
                    SELECT * FROM import_jobs
                    WHERE source_kind = ? AND source_name LIKE ?
                    """,
                    (
                        LICHESS_CHUNK_SOURCE_KIND,
                        f"{self._run_source_name(normalized_run_id)}:chunk:%",
                    ),
                ).fetchall()
                for chunk_row in chunk_rows:
                    chunk_job = self._job_from_row(chunk_row)
                    if chunk_job is None:
                        continue
                    chunk_job = self._upgrade_checkpoint(
                        connection, chunk_job, "lichess_chunk"
                    )
                    chunk = self._chunk_record(chunk_job)
                    if chunk.lease_owner is not None:
                        raise RuntimeError(
                            "Cannot persist a Lichess pause while a chunk claim remains active"
                        )

                if job.status == "paused":
                    return run
                updated = connection.execute(
                    """
                    UPDATE import_jobs SET status = 'paused',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = ? AND checkpoint = ?
                    """,
                    (job.id, job.status, job.checkpoint),
                )
                if updated.rowcount != 1:
                    raise RuntimeError("Lichess run changed while persisting its pause")
                persisted = self._job_from_row(
                    connection.execute(
                        "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                    ).fetchone()
                )
                assert persisted is not None
                return self._run_record(persisted)

    def finish_lichess_run(
        self, run_id: str, *, total_games: int | None = None
    ) -> LichessRunRecord:
        normalized_run_id = self._validate_run_id(run_id)
        if total_games is not None and (type(total_games) is not int or total_games < 0):
            raise ValueError("total_games must be a non-negative integer")
        with self.database.transaction() as connection:
            self._begin_immediate(connection)
            row = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name = ?
                """,
                (
                    LICHESS_RUN_SOURCE_KIND,
                    self._run_source_name(normalized_run_id),
                ),
            ).fetchone()
            job = self._job_from_row(row)
            if job is None:
                raise KeyError(f"Lichess import run not found: {normalized_run_id}")
            job = self._upgrade_checkpoint(connection, job, "lichess_run")
            run = self._run_record(job)
            if job.status == "completed":
                if total_games is not None and total_games != run.total_games:
                    raise ValueError("Completed Lichess import runs are immutable")
                return run
            capped_run = run.stream_termination == "user_maximum_reached"
            if capped_run:
                if run.stream_complete or run.total_games is not None:
                    raise ValueError(
                        "A user-capped Lichess run must retain an unknown source total"
                    )
                if (
                    run.observed_source_records is None
                    or run.export_identity is None
                    or run.export_identity["user_maximum"]
                    != run.observed_source_records
                ):
                    raise ValueError(
                        "A user-capped Lichess run must match its frozen maximum"
                    )
                if total_games is not None:
                    raise ValueError(
                        "A user-capped Lichess run cannot be assigned a source total"
                    )
                final_total = None
            elif run.total_games is None:
                if total_games is None:
                    raise ValueError(
                        "Finishing an unknown-total run requires its final received-game count"
                    )
                final_total = total_games
            else:
                if total_games is not None and total_games != run.total_games:
                    raise ValueError("Final game count does not match the known run total")
                final_total = run.total_games
            chunks = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind = ? AND source_name LIKE ?
                """,
                (
                    LICHESS_CHUNK_SOURCE_KIND,
                    f"{self._run_source_name(normalized_run_id)}:chunk:%",
                ),
            ).fetchall()
            chunk_jobs = [
                self._upgrade_checkpoint(connection, chunk_job, "lichess_chunk")
                for item in chunks
                if (chunk_job := self._job_from_row(item)) is not None
            ]
            records = sorted(
                (self._chunk_record(chunk_job) for chunk_job in chunk_jobs),
                key=lambda chunk: chunk.sequence,
            )
            if any(not chunk.processable for chunk in records):
                raise ValueError(
                    "Cannot finish a Lichess run with an unreconciled V2 chunk cursor"
                )
            if any(chunk.status != "completed" for chunk in records):
                raise ValueError("Every Lichess chunk must be completed before its run")
            if [chunk.sequence for chunk in records] != list(
                range(1, len(records) + 1)
            ):
                raise LichessImportCheckpointError(
                    "Lichess run has missing or out-of-order chunks"
                )
            if capped_run:
                if any(
                    chunk.lease_owner is not None
                    or chunk.lease_expires_at is not None
                    or not chunk.input_closed
                    or chunk.input_games is None
                    or chunk.input_games <= 0
                    or chunk.finalization is None
                    or chunk.finalization.get("state") != "verified"
                    or chunk.finalization.get("verified_record_count")
                    != chunk.input_games
                    or chunk.cursor != chunk.input_games
                    or chunk.job.processed_games != chunk.input_games
                    or chunk.progress["ndjson_received"] != chunk.input_games
                    or chunk.progress["staged"] != chunk.input_games
                    or chunk.job.processed_games
                    != chunk.job.imported_games + chunk.job.skipped_games
                    or chunk.progress["parsed"]
                    != chunk.progress["accepted_atomic"]
                    + chunk.progress["valid_filtered"]
                    or chunk.progress["accepted_atomic"]
                    != chunk.progress["db_committed"]
                    + chunk.progress["duplicate_skipped"]
                    or chunk.job.imported_games != chunk.progress["db_committed"]
                    or chunk.job.skipped_games
                    != chunk.progress["duplicate_skipped"]
                    + chunk.progress["valid_filtered"]
                    + chunk.progress["invalid_rejected"]
                    or chunk.job.processed_games
                    != chunk.progress["parsed"]
                    + chunk.progress["invalid_rejected"]
                    for chunk in records
                ):
                    raise ValueError(
                        "Every user-capped Lichess chunk must be finalized, "
                        "unclaimed, and fully accounted"
                    )
                accounted_total = sum(
                    chunk.job.processed_games for chunk in records
                )
                if accounted_total != run.observed_source_records:
                    raise ValueError(
                        "Completed user-capped Lichess chunks do not match "
                        "the observed source-record count"
                    )
            elif run.total_games is not None:
                required = (
                    run.total_games + run.chunk_target_size - 1
                ) // run.chunk_target_size
                if len(records) != required:
                    raise ValueError("The known Lichess total has unscheduled chunks")
                accounted_total = sum(chunk.job.processed_games for chunk in records)
            else:
                if any(not chunk.input_closed for chunk in records):
                    raise ValueError(
                        "Every unknown-total chunk must have closed input before the run"
                    )
                if any(
                    chunk.input_games != run.chunk_target_size
                    for chunk in records[:-1]
                ):
                    raise ValueError(
                        "Only the final unknown-total chunk may be partial"
                    )
                accounted_total = sum(
                    chunk.input_games or 0 for chunk in records
                )
            if not capped_run and accounted_total != final_total:
                raise ValueError(
                    f"Cannot complete Lichess run: {accounted_total} of "
                    f"{final_total} games are accounted"
                )
            checkpoint = self._checkpoint(job, "lichess_run")
            if capped_run:
                cursor = connection.execute(
                    """
                    UPDATE import_jobs SET status = 'completed',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = ? AND checkpoint = ?
                    """,
                    (job.id, job.status, job.checkpoint),
                )
            else:
                checkpoint["total_games"] = final_total
                cursor = connection.execute(
                    """
                    UPDATE import_jobs SET status = 'completed', total_games = ?,
                        checkpoint = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = ? AND checkpoint = ?
                    """,
                    (
                        final_total,
                        self._serialize_checkpoint(checkpoint),
                        job.id,
                        job.status,
                        job.checkpoint,
                    ),
                )
            if cursor.rowcount != 1:
                raise RuntimeError("Lichess import run changed during completion")
            completed = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert completed is not None
            return self._run_record(completed)

    def claim_lichess_chunk(
        self,
        job_id: int,
        *,
        lease_seconds: float = 60.0,
    ) -> LichessChunkClaim | None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        job = self.get_job(job_id)
        if job is None or job.source_kind != LICHESS_CHUNK_SOURCE_KIND:
            return None
        chunk = self._chunk_record(job)
        if chunk.status == "completed":
            return None
        if not chunk.processable:
            raise ValueError("Cannot claim a chunk with an unreconciled V2 cursor")
        claim_lock: _ChunkClaimLock | None = None
        abandoned = False
        if self.database.path == Path(":memory:"):
            registry_key = (weakref.ref(self.database), job_id)
        else:
            registry_key = (
                f"{mutex_name_for(self.database.path)}-import-{job_id}"
            )
        registry_owner = _reserve_chunk_claim(registry_key)
        if registry_owner is None:
            return None
        if self.database.path == Path(":memory:"):
            claim_lock = _ChunkClaimLock(registry_key, registry_owner)
        else:
            lock_name = (
                f"{mutex_name_for(self.database.path)}-import-"
                f"{hashlib.sha256(f'{chunk.run_id}:{chunk.sequence}'.encode()).hexdigest()}"
            )
            process_lock = DatabaseProcessLock(self.database.path, name=lock_name)
            result = process_lock.try_acquire()
            if not result.acquired:
                try:
                    process_lock.close()
                finally:
                    _release_chunk_claim(registry_key, registry_owner)
                return None
            claim_lock = _ChunkClaimLock(registry_key, registry_owner, lock=process_lock)
            abandoned = result.abandoned

        transferred = False
        claim_result: LichessChunkClaim | None = None
        try:
            now = time.time()
            with self.database.transaction(timeout=None) as connection:
                self._begin_immediate(connection)
                row = connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job_id,)
                ).fetchone()
                current_job = self._job_from_row(row)
                if current_job is None or current_job.source_kind != LICHESS_CHUNK_SOURCE_KIND:
                    return None
                current_job = self._upgrade_checkpoint(
                    connection, current_job, "lichess_chunk"
                )
                current = self._chunk_record(current_job)
                if current.status == "completed":
                    return None
                if not current.processable:
                    raise ValueError(
                        "Cannot claim a chunk with an unreconciled V2 cursor"
                    )
                if current.status not in {
                    "queued",
                    "paused",
                    "failed",
                    "interrupted",
                    "downloading",
                    "staged",
                    "importing",
                }:
                    return None
                checkpoint = self._checkpoint(current_job, "lichess_chunk")
                resumed_from = current.status
                if current.status in {"downloading", "staged", "importing"}:
                    checkpoint["retries"] += 1
                    checkpoint["recovered_at"] = now
                    checkpoint["recovered_abandoned_mutex"] = abandoned
                elif current.status == "queued":
                    resumed_from = "downloading"
                elif current.status == "paused":
                    resumed_from = checkpoint.get("resume_status") or "downloading"
                elif current.status == "failed":
                    checkpoint["retries"] += 1
                    resumed_from = "downloading"
                elif current.status == "interrupted":
                    checkpoint["retries"] += 1
                    resumed_from = checkpoint.get("resume_status") or "downloading"
                checkpoint["resume_status"] = None
                owner = str(uuid.uuid4())
                checkpoint["lease"] = {
                    "owner": owner,
                    "expires_at": now + lease_seconds,
                }
                cursor = connection.execute(
                    """
                    UPDATE import_jobs SET status = ?, checkpoint = ?, error = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = ? AND checkpoint = ?
                    """,
                    (
                        resumed_from,
                        self._serialize_checkpoint(checkpoint),
                        job_id,
                        current_job.status,
                        current_job.checkpoint,
                    ),
                )
                if cursor.rowcount != 1:
                    return None
                claim_result = LichessChunkClaim(
                    self,
                    job_id,
                    owner,
                    resumed_from,
                    claim_lock,
                )
            transferred = claim_result is not None
            return claim_result
        finally:
            if not transferred:
                if claim_lock is not None:
                    claim_lock.release()
                else:
                    _release_chunk_claim(registry_key, registry_owner)

    def _claimed_chunk_in_transaction(
        self,
        connection: sqlite3.Connection,
        claim: LichessChunkClaim,
        *,
        now: float,
    ) -> tuple[ImportJobRecord, dict[str, Any]]:
        row = connection.execute(
            "SELECT * FROM import_jobs WHERE id = ?", (claim.job_id,)
        ).fetchone()
        job = self._job_from_row(row)
        if job is None or job.source_kind != LICHESS_CHUNK_SOURCE_KIND:
            raise ValueError("Lichess chunk disappeared")
        job = self._upgrade_checkpoint(connection, job, "lichess_chunk")
        self._chunk_record(job)
        checkpoint = self._checkpoint(job, "lichess_chunk")
        if job.status == "completed":
            raise ValueError("Completed Lichess chunks are immutable")
        if not self._chunk_record(job).processable:
            raise ValueError("Cannot process a chunk with an unreconciled V2 cursor")
        lease = checkpoint.get("lease")
        if (
            not isinstance(lease, dict)
            or lease.get("owner") != claim.owner_token
            or type(lease.get("expires_at")) not in (int, float)
            or lease["expires_at"] <= now
        ):
            raise ValueError("Lichess chunk claim is stale, expired, or owned by another worker")
        return job, checkpoint

    @staticmethod
    def _ensure_game_accountable(
        job: ImportJobRecord, checkpoint: dict[str, Any]
    ) -> None:
        if job.status != "importing":
            raise ValueError("Games can only be accounted while a chunk is importing")
        expected = (
            checkpoint["input_games"]
            if checkpoint["input_closed"]
            else checkpoint["chunk_limit"]
        )
        if job.processed_games >= checkpoint["progress"]["ndjson_received"]:
            raise ValueError("No unaccounted NDJSON record is available for this game")
        if job.processed_games >= expected:
            raise ValueError("Lichess chunk has no remaining game capacity")

    @staticmethod
    def _resolve_lichess_sequence(
        checkpoint: dict[str, Any],
        *,
        sequence: int | None,
        source_record_sha256: str | None,
        operation_identity: str,
        kind: str,
    ) -> tuple[int, dict[str, Any] | None]:
        if checkpoint.get("cursor_state", "ready") != "ready":
            raise ValueError("Cannot resolve a record sequence for an unreconciled V2 cursor")
        if not ImportRepository._valid_record_fingerprint(source_record_sha256):
            raise ValueError("source_record_sha256 must be a lowercase SHA-256 digest")
        if not ImportRepository._valid_record_fingerprint(operation_identity):
            raise ValueError("operation_identity must be a lowercase SHA-256 digest")
        cursor = checkpoint["cursor"]
        if sequence is None:
            return cursor + 1, None
        if type(sequence) is not int:
            raise ValueError("Lichess record sequence must be an integer")
        if sequence < cursor:
            raise ValueError("Lichess record sequence is stale")
        if sequence == cursor:
            last_outcome = checkpoint["last_outcome"]
            if (
                source_record_sha256 is not None
                and last_outcome is not None
                and last_outcome["source_record_sha256"] == source_record_sha256
            ):
                if last_outcome["kind"] != kind:
                    raise ValueError(
                        "Lichess record retry has a different outcome kind"
                    )
                if last_outcome["operation_identity"] != operation_identity:
                    raise ValueError(
                        "Lichess record retry has a different operation identity"
                    )
                return sequence, last_outcome
            raise ValueError("Lichess record sequence is stale")
        if sequence > cursor + 1:
            raise ValueError("Lichess record sequence has a gap")
        if sequence < 1:
            raise ValueError("Lichess record sequence must be positive")
        return sequence, None

    def _commit_lichess_outcome(
        self,
        connection: sqlite3.Connection,
        job: ImportJobRecord,
        checkpoint: dict[str, Any],
        *,
        sequence: int,
        source_record_sha256: str,
        operation_identity: str,
        kind: str,
        stored: bool,
        positions_added: int,
        database_game_id: int | None = None,
        source_game_id: str | None = None,
        played_at: int | None = None,
    ) -> None:
        if checkpoint.get("cursor_state", "ready") != "ready":
            raise ValueError("Cannot commit an outcome for an unreconciled V2 cursor")
        progress = checkpoint["progress"]
        counters = {
            "processed_games": job.processed_games + 1,
            "imported_games": job.imported_games,
            "skipped_games": job.skipped_games,
            "positions_added": job.positions_added,
        }
        if kind == "accepted":
            progress["parsed"] += 1
            progress["accepted_atomic"] += 1
            if stored:
                progress["db_committed"] += 1
                counters["imported_games"] += 1
                counters["positions_added"] += positions_added
                checkpoint["last_durable_imported"] = {
                    "database_game_id": database_game_id,
                    "source_game_id": source_game_id,
                    "played_at": played_at,
                }
            else:
                progress["duplicate_skipped"] += 1
                counters["skipped_games"] += 1
        elif kind == "filtered":
            progress["parsed"] += 1
            progress["valid_filtered"] += 1
            counters["skipped_games"] += 1
        elif kind == "invalid":
            progress["invalid_rejected"] += 1
            counters["skipped_games"] += 1
        else:
            raise ValueError(f"Unknown Lichess outcome kind: {kind!r}")

        checkpoint["cursor"] = sequence
        checkpoint["legacy_cursor"] = False
        checkpoint["last_outcome"] = {
            "sequence": sequence,
            "source_record_sha256": source_record_sha256,
            "operation_identity": operation_identity,
            "kind": kind,
            "stored": stored,
            "database_game_id": database_game_id if stored else None,
            "positions_added": positions_added,
        }
        self._save_claimed_chunk(
            connection,
            job,
            checkpoint,
            counters=counters,
        )

    @staticmethod
    def _save_claimed_chunk(
        connection: sqlite3.Connection,
        job: ImportJobRecord,
        checkpoint: dict[str, Any],
        *,
        status: str | None = None,
        error: str | None = None,
        counters: dict[str, int] | None = None,
    ) -> None:
        assignments = [
            "checkpoint = ?",
            "error = ?",
            "updated_at = CURRENT_TIMESTAMP",
        ]
        params: list[Any] = [
            ImportRepository._serialize_checkpoint(checkpoint),
            error,
        ]
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
        if counters:
            for column, value in counters.items():
                assignments.append(f"{column} = ?")
                params.append(value)
        params.extend((job.id, job.status, job.checkpoint))
        cursor = connection.execute(
            f"UPDATE import_jobs SET {', '.join(assignments)} "
            "WHERE id = ? AND status = ? AND checkpoint = ?",
            params,
        )
        if cursor.rowcount != 1:
            raise ValueError("Lichess chunk changed while applying a claimed update")

    def _renew_lichess_chunk_claim(
        self, claim: LichessChunkClaim, *, lease_seconds: float
    ) -> LichessChunkRecord:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        now = time.time()
        with self.database.transaction(timeout=None) as connection:
            self._begin_immediate(connection)
            job, checkpoint = self._claimed_chunk_in_transaction(
                connection, claim, now=now
            )
            checkpoint["lease"]["expires_at"] = now + lease_seconds
            self._save_claimed_chunk(connection, job, checkpoint)
            row = connection.execute(
                "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
            ).fetchone()
            updated = self._job_from_row(row)
            assert updated is not None
            return self._chunk_record(updated)

    def _record_lichess_chunk_progress(
        self,
        claim: LichessChunkClaim,
        *,
        discovered: int,
        ndjson_received: int,
        staged: int,
        staging_checkpoint: DurableCheckpoint | None,
        observed_source_records: int | None,
    ) -> LichessChunkRecord:
        increments = {
            "discovered": discovered,
            "ndjson_received": ndjson_received,
            "staged": staged,
        }
        if any(type(value) is not int or value < 0 for value in increments.values()):
            raise ValueError("Progress increments must be non-negative integers")
        if observed_source_records is not None and (
            type(observed_source_records) is not int or observed_source_records < 0
        ):
            raise ValueError("Observed source-record count must be non-negative")
        if observed_source_records is not None and staging_checkpoint is None:
            raise ValueError(
                "Observed source-record count requires a durable staging checkpoint"
            )
        normalized_checkpoint = None
        if staging_checkpoint is not None:
            if not isinstance(staging_checkpoint, DurableCheckpoint):
                raise ValueError("staging_checkpoint must be a DurableCheckpoint")
            try:
                normalized_checkpoint = parse_checkpoint(
                    staging_checkpoint.to_payload()
                )
            except StagingVerificationError as exc:
                raise ValueError("staging_checkpoint is invalid") from exc
        now = time.time()
        with self.database.transaction(timeout=None) as connection:
            self._begin_immediate(connection)
            job, checkpoint = self._claimed_chunk_in_transaction(
                connection, claim, now=now
            )
            if checkpoint["input_closed"] and (
                discovered or ndjson_received
            ):
                raise ValueError("Cannot receive additional games after chunk input closes")
            if (
                checkpoint["progress"]["ndjson_received"] + ndjson_received
                > checkpoint["chunk_limit"]
                or checkpoint["progress"]["staged"] + staged
                > checkpoint["chunk_limit"]
            ):
                raise ValueError("Lichess chunk progress exceeds its target size")
            for key, increment in increments.items():
                checkpoint["progress"][key] += increment
            if normalized_checkpoint is not None:
                if (
                    normalized_checkpoint.run_uuid != checkpoint["run_id"]
                    or normalized_checkpoint.chunk_sequence != checkpoint["sequence"]
                    or normalized_checkpoint.record_count
                    != checkpoint["progress"]["ndjson_received"]
                    or normalized_checkpoint.record_count
                    != checkpoint["progress"]["staged"]
                ):
                    raise ValueError(
                        "Durable staging checkpoint does not match chunk progress"
                    )
                previous = checkpoint.get("staging_checkpoint")
                if previous is not None:
                    prior_checkpoint = parse_checkpoint(
                        json.dumps(
                            previous, separators=(",", ":"), sort_keys=True
                        ).encode("utf-8")
                    )
                    if (
                        normalized_checkpoint.record_count < prior_checkpoint.record_count
                        or normalized_checkpoint.byte_offset < prior_checkpoint.byte_offset
                    ):
                        raise ValueError(
                            "Durable staging checkpoint cannot move backwards"
                        )
                checkpoint["staging_checkpoint"] = json.loads(
                    normalized_checkpoint.to_payload().decode("utf-8")
                )
                checkpoint["staging_reconciliation"] = "ready"
            elif ndjson_received or staged:
                if checkpoint.get("staging_checkpoint") is None:
                    checkpoint["staging_reconciliation"] = "legacy_unreconciled"
            self._save_claimed_chunk(connection, job, checkpoint)
            if observed_source_records is not None:
                run_row = connection.execute(
                    """
                    SELECT * FROM import_jobs
                    WHERE source_kind = ? AND source_name = ?
                    """,
                    (
                        LICHESS_RUN_SOURCE_KIND,
                        self._run_source_name(checkpoint["run_id"]),
                    ),
                ).fetchone()
                run_job = self._job_from_row(run_row)
                if run_job is None:
                    raise LichessImportCheckpointError(
                        f"Run {checkpoint['run_id']} disappeared during staging progress"
                    )
                run_job = self._upgrade_checkpoint(
                    connection, run_job, "lichess_run"
                )
                run_record = self._run_record(run_job)
                if run_record.legacy_unreconciled:
                    raise ValueError(
                        "Cannot record Stage 3-A progress for an unreconciled legacy run"
                    )
                if observed_source_records < (run_record.observed_source_records or 0):
                    raise ValueError("Observed source-record count cannot move backwards")
                run_checkpoint = self._checkpoint(run_job, "lichess_run")
                run_checkpoint["observed_source_records"] = observed_source_records
                updated_run = connection.execute(
                    """
                    UPDATE import_jobs SET checkpoint = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = ? AND checkpoint = ?
                    """,
                    (
                        self._serialize_checkpoint(run_checkpoint),
                        run_job.id,
                        run_job.status,
                        run_job.checkpoint,
                    ),
                )
                if updated_run.rowcount != 1:
                    raise RuntimeError(
                        "Lichess run changed while recording staging progress"
                    )
                persisted_run = self._job_from_row(
                    connection.execute(
                        "SELECT * FROM import_jobs WHERE id = ?", (run_job.id,)
                    ).fetchone()
                )
                assert persisted_run is not None
                self._run_record(persisted_run)
            updated = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert updated is not None
            return self._chunk_record(updated)

    def _record_lichess_chunk_finalization(
        self,
        claim: LichessChunkClaim,
        *,
        finalization: Mapping[str, Any],
    ) -> LichessChunkRecord:
        try:
            normalized = self._validate_finalization(finalization)
        except ValueError:
            raise
        now = time.time()
        with self.database.transaction(timeout=None) as connection:
            self._begin_immediate(connection)
            job, checkpoint = self._claimed_chunk_in_transaction(
                connection, claim, now=now
            )
            current = self._chunk_record(job)
            if job.status not in {"downloading", "staged"}:
                raise ValueError("Only a downloaded chunk can be finalized")
            if (
                not current.input_closed
                or current.input_games is None
                or current.input_games <= 0
                or current.progress["ndjson_received"] != current.input_games
                or current.progress["staged"] != current.input_games
            ):
                raise ValueError(
                    "Chunk finalization requires closed input with matching non-empty progress"
                )
            if (
                current.staging_checkpoint is None
                or normalized["checkpoint_identity"] != current.staging_checkpoint
            ):
                raise ValueError(
                    "Finalization checkpoint does not match persisted durable progress"
                )

            existing = current.finalization
            if existing is None:
                if normalized["state"] != "intent":
                    raise ValueError(
                        "Finalization must persist intent before verification"
                    )
            elif existing == normalized:
                return current
            elif (
                existing["state"] != "intent"
                or normalized["state"] != "verified"
                or any(
                    existing[key] != normalized[key]
                    for key in (
                        "checkpoint_identity",
                        "seal_identity",
                        "payload_sha256",
                        "manifest_identity",
                    )
                )
            ):
                raise ValueError("Lichess finalization state cannot be changed or reversed")

            checkpoint["finalization"] = normalized
            self._save_claimed_chunk(connection, job, checkpoint)
            updated = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert updated is not None
            return self._chunk_record(updated)

    def _close_lichess_chunk_input(
        self,
        claim: LichessChunkClaim,
        *,
        expected_games: int,
    ) -> LichessChunkRecord:
        if type(expected_games) is not int or expected_games < 0:
            raise ValueError("expected_games must be a non-negative integer")
        now = time.time()
        with self.database.transaction(timeout=None) as connection:
            self._begin_immediate(connection)
            job, checkpoint = self._claimed_chunk_in_transaction(
                connection, claim, now=now
            )
            if job.status not in {"downloading", "staged", "importing"}:
                raise ValueError("Chunk input can only close while it is active")
            if expected_games > checkpoint["chunk_limit"]:
                raise ValueError("Lichess chunk input exceeds its target size")
            if checkpoint["progress"]["ndjson_received"] != expected_games:
                raise ValueError(
                    "Closed input count must match the number of NDJSON records received"
                )
            if (
                checkpoint["total_games"] is not None
                and expected_games != checkpoint["chunk_limit"]
            ):
                raise ValueError(
                    "Closed input count must match the known Lichess chunk size"
                )
            if checkpoint["input_closed"]:
                if checkpoint["input_games"] != expected_games:
                    raise ValueError("Lichess chunk input was already closed at another count")
            else:
                checkpoint["input_closed"] = True
                checkpoint["input_games"] = expected_games
                self._save_claimed_chunk(connection, job, checkpoint)
            updated = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert updated is not None
            return self._chunk_record(updated)

    def _transition_lichess_chunk(
        self,
        claim: LichessChunkClaim,
        *,
        status: str,
        error: str | None,
    ) -> LichessChunkRecord:
        if status not in LICHESS_CHUNK_STATES:
            raise ValueError(f"Unknown Lichess chunk state: {status!r}")
        now = time.time()
        with self.database.transaction(timeout=None) as connection:
            self._begin_immediate(connection)
            job, checkpoint = self._claimed_chunk_in_transaction(
                connection, claim, now=now
            )
            if status != job.status and status not in _LICHESS_CHUNK_TRANSITIONS[job.status]:
                raise ValueError(
                    f"Invalid Lichess chunk transition: {job.status} -> {status}"
                )
            if job.status == "completed":
                raise ValueError("Completed Lichess chunks are immutable")
            if status == "completed":
                expected_games = (
                    checkpoint["chunk_limit"]
                    if checkpoint["total_games"] is not None
                    else checkpoint["input_games"]
                    if checkpoint["input_closed"]
                    else None
                )
                if expected_games is None:
                    raise ValueError(
                        "Unknown-total chunk input must be explicitly closed before completion"
                    )
                received = checkpoint["progress"]["ndjson_received"]
                if received != expected_games:
                    raise ValueError(
                        f"Cannot complete chunk: {received} of {expected_games} "
                        "NDJSON records were received"
                    )
                if job.processed_games != expected_games:
                    raise ValueError(
                        f"Cannot complete chunk: only {job.processed_games} of "
                        f"{expected_games} received games are accounted"
                    )
            if status == "paused":
                checkpoint["resume_status"] = job.status
                checkpoint["lease"] = None
            elif status == "interrupted":
                checkpoint["resume_status"] = job.status
                checkpoint["lease"] = None
            elif status in {"completed", "failed"}:
                checkpoint["lease"] = None
            if status == "failed":
                checkpoint["progress"]["failed"] += 1
            self._save_claimed_chunk(
                connection,
                job,
                checkpoint,
                status=status,
                error=error,
            )
            updated = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert updated is not None
            return self._chunk_record(updated)

    def _record_invalid_lichess_game(
        self,
        claim: LichessChunkClaim,
        *,
        sequence: int | None = None,
        source_record_sha256: str | None = None,
    ) -> LichessChunkRecord:
        if not self._valid_record_fingerprint(source_record_sha256):
            raise ValueError("source_record_sha256 must be a lowercase SHA-256 digest")
        operation_identity = self._operation_identity(kind="invalid")
        now = time.time()
        with self.database.transaction(timeout=None) as connection:
            self._begin_immediate(connection)
            job, checkpoint = self._claimed_chunk_in_transaction(
                connection, claim, now=now
            )
            sequence, replay = self._resolve_lichess_sequence(
                checkpoint,
                sequence=sequence,
                source_record_sha256=source_record_sha256,
                operation_identity=operation_identity,
                kind="invalid",
            )
            if replay is not None:
                return self._chunk_record(job)
            self._ensure_game_accountable(job, checkpoint)
            self._commit_lichess_outcome(
                connection,
                job,
                checkpoint,
                sequence=sequence,
                source_record_sha256=source_record_sha256,
                operation_identity=operation_identity,
                kind="invalid",
                stored=False,
                positions_added=0,
            )
            updated = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert updated is not None
            return self._chunk_record(updated)

    def _record_filtered_lichess_game(
        self,
        claim: LichessChunkClaim,
        *,
        sequence: int | None = None,
        source_record_sha256: str | None = None,
    ) -> LichessChunkRecord:
        if not self._valid_record_fingerprint(source_record_sha256):
            raise ValueError("source_record_sha256 must be a lowercase SHA-256 digest")
        operation_identity = self._operation_identity(kind="filtered")
        now = time.time()
        with self.database.transaction(timeout=None) as connection:
            self._begin_immediate(connection)
            job, checkpoint = self._claimed_chunk_in_transaction(
                connection, claim, now=now
            )
            sequence, replay = self._resolve_lichess_sequence(
                checkpoint,
                sequence=sequence,
                source_record_sha256=source_record_sha256,
                operation_identity=operation_identity,
                kind="filtered",
            )
            if replay is not None:
                return self._chunk_record(job)
            self._ensure_game_accountable(job, checkpoint)
            self._commit_lichess_outcome(
                connection,
                job,
                checkpoint,
                sequence=sequence,
                source_record_sha256=source_record_sha256,
                operation_identity=operation_identity,
                kind="filtered",
                stored=False,
                positions_added=0,
            )
            updated = self._job_from_row(
                connection.execute(
                    "SELECT * FROM import_jobs WHERE id = ?", (job.id,)
                ).fetchone()
            )
            assert updated is not None
            return self._chunk_record(updated)

    def record_invalid_lichess_game(
        self,
        claim: LichessChunkClaim,
        *,
        sequence: int | None = None,
        source_record_sha256: str | None = None,
    ) -> LichessChunkRecord:
        claim._assert_thread()
        if claim.repository.database is not self.database:
            raise ValueError("Lichess chunk claim belongs to a different database")
        return self._record_invalid_lichess_game(
            claim,
            sequence=sequence,
            source_record_sha256=source_record_sha256,
        )

    def record_filtered_lichess_game(
        self,
        claim: LichessChunkClaim,
        *,
        sequence: int | None = None,
        source_record_sha256: str | None = None,
    ) -> LichessChunkRecord:
        claim._assert_thread()
        if claim.repository.database is not self.database:
            raise ValueError("Lichess chunk claim belongs to a different database")
        return self._record_filtered_lichess_game(
            claim,
            sequence=sequence,
            source_record_sha256=source_record_sha256,
        )

    def create_job(
        self,
        source_kind: str,
        source_name: str,
        *,
        total_games: int = 0,
        checkpoint: str | None = None,
    ) -> int:
        if source_kind in {LICHESS_RUN_SOURCE_KIND, LICHESS_CHUNK_SOURCE_KIND}:
            raise ValueError("The Lichess job source kinds are reserved")
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO import_jobs(source_kind, source_name, status, total_games, checkpoint)
                VALUES (?, ?, 'pending', ?, ?)
                """,
                (source_kind, source_name, total_games, checkpoint),
            )
            return int(cursor.lastrowid)

    def update_progress(
        self,
        job_id: int,
        *,
        processed_games: int,
        imported_games: int,
        skipped_games: int,
        positions_added: int,
        status: str,
        checkpoint: str | None = None,
        error: str | None = None,
        total_games: int | None = None,
    ) -> None:
        assignments = [
            "processed_games = ?",
            "imported_games = ?",
            "skipped_games = ?",
            "positions_added = ?",
            "status = ?",
            "checkpoint = ?",
            "error = ?",
            "updated_at = CURRENT_TIMESTAMP",
        ]
        params: list[object] = [
            processed_games,
            imported_games,
            skipped_games,
            positions_added,
            status,
            checkpoint,
            error,
        ]
        if total_games is not None:
            assignments.append("total_games = ?")
            params.append(total_games)
        params.append(job_id)
        with self.database.transaction() as connection:
            self._assert_legacy_job(connection, job_id)
            connection.execute(
                f"UPDATE import_jobs SET {', '.join(assignments)} WHERE id = ?",
                params,
            )

    def get_job(self, job_id: int) -> ImportJobRecord | None:
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT * FROM import_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return ImportJobRecord(**dict(row)) if row is not None else None

    def list_jobs(self, limit: int = 50) -> list[ImportJobRecord]:
        with self.database.shared_read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM import_jobs
                WHERE source_kind NOT IN (?, ?)
                ORDER BY id DESC LIMIT ?
                """,
                (LICHESS_RUN_SOURCE_KIND, LICHESS_CHUNK_SOURCE_KIND, limit),
            ).fetchall()
        return [ImportJobRecord(**dict(row)) for row in rows]

    def latest_resumable(self, source_kind: str | None = None) -> ImportJobRecord | None:
        query = """
            SELECT * FROM import_jobs
            WHERE source_kind NOT IN (?, ?)
              AND status IN ('running', 'cancelled', 'failed')
        """
        params: list[object] = [LICHESS_RUN_SOURCE_KIND, LICHESS_CHUNK_SOURCE_KIND]
        if source_kind is not None:
            query += " AND source_kind = ?"
            params.append(source_kind)
        query += " ORDER BY id DESC LIMIT 1"
        with self.database.shared_read() as connection:
            row = connection.execute(query, params).fetchone()
        return ImportJobRecord(**dict(row)) if row is not None else None

    def add_game(
        self,
        *,
        job_id: int,
        source_kind: str,
        source_game_id: str | None,
        white: str | None,
        black: str | None,
        result: str,
        variant: str,
        played_at: int | None,
        pgn_hash: str,
        pgn: str | None = None,
        white_elo: str | None = None,
        black_elo: str | None = None,
        time_control: str | None = None,
        site: str | None = None,
        date_played: str | None = None,
    ) -> int | None:
        with self.database.transaction() as connection:
            self._assert_legacy_job(connection, job_id)
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO imported_games(
                    job_id, source_kind, source_game_id, white, black, result,
                    variant, played_at, pgn_hash, pgn, white_elo, black_elo,
                    time_control, site, date_played
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    source_kind,
                    source_game_id,
                    white,
                    black,
                    result,
                    variant,
                    played_at,
                    pgn_hash,
                    pgn,
                    white_elo,
                    black_elo,
                    time_control,
                    site,
                    date_played,
                ),
            )
            if not cursor.rowcount:
                return None
            game_id = int(cursor.lastrowid)
            from atomic_lab.storage.explorer import ExplorerRepository

            ExplorerRepository.mark_game_added(connection, game_id)
            return game_id

    def add_game_with_positions(
        self,
        *,
        job_id: int,
        source_kind: str,
        source_game_id: str | None,
        white: str | None,
        black: str | None,
        result: str,
        variant: str,
        played_at: int | None,
        pgn_hash: str,
        positions: list[tuple[int, str, str]],
        pgn: str | None = None,
        explorer_history_known: bool = True,
        white_elo: str | None = None,
        black_elo: str | None = None,
        time_control: str | None = None,
        site: str | None = None,
        date_played: str | None = None,
        bump_generation: bool = True,
        chunk_claim: LichessChunkClaim | None = None,
        record_sequence: int | None = None,
        source_record_sha256: str | None = None,
    ) -> tuple[int | None, int]:
        operation_identity: str | None = None
        if chunk_claim is not None:
            chunk_claim._assert_thread()
            if chunk_claim.repository.database is not self.database:
                raise ValueError("Lichess chunk claim belongs to a different database")
            if chunk_claim.job_id != job_id or source_kind != "lichess_api":
                raise ValueError(
                    "A Lichess chunk claim must store its own Lichess API game"
                )
            if not self._valid_record_fingerprint(source_record_sha256):
                raise ValueError(
                    "source_record_sha256 must be a lowercase SHA-256 digest"
                )
            positions = list(positions)
            operation_identity = self._operation_identity(
                kind="accepted",
                job_id=job_id,
                source_kind=source_kind,
                source_game_id=source_game_id,
                white=white,
                black=black,
                result=result,
                variant=variant,
                played_at=played_at,
                pgn_hash=pgn_hash,
                positions=positions,
                pgn=pgn,
                explorer_history_known=explorer_history_known,
                white_elo=white_elo,
                black_elo=black_elo,
                time_control=time_control,
                site=site,
                date_played=date_played,
                bump_generation=bump_generation,
            )
        transaction = (
            self.database.transaction(timeout=CROSS_PROCESS_WRITE_TIMEOUT)
            if chunk_claim is not None
            else self.database.transaction()
        )
        with transaction as connection:
            claim_job: ImportJobRecord | None = None
            claim_checkpoint: dict[str, Any] | None = None
            outcome_sequence: int | None = None
            if chunk_claim is not None:
                assert operation_identity is not None
                self._begin_immediate(connection)
                claim_job, claim_checkpoint = self._claimed_chunk_in_transaction(
                    connection, chunk_claim, now=time.time()
                )
                outcome_sequence, replay = self._resolve_lichess_sequence(
                    claim_checkpoint,
                    sequence=record_sequence,
                    source_record_sha256=source_record_sha256,
                    operation_identity=operation_identity,
                    kind="accepted",
                )
                if replay is not None:
                    return (
                        replay["database_game_id"],
                        replay["positions_added"],
                    )
                self._ensure_game_accountable(claim_job, claim_checkpoint)
            else:
                if record_sequence is not None or source_record_sha256 is not None:
                    raise ValueError(
                        "Lichess sequence metadata requires a chunk claim"
                    )
                self._assert_legacy_job(connection, job_id)
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO imported_games(
                    job_id, source_kind, source_game_id, white, black, result,
                    variant, played_at, pgn_hash, pgn, white_elo, black_elo,
                    time_control, site, date_played
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    source_kind,
                    source_game_id,
                    white,
                    black,
                    result,
                    variant,
                    played_at,
                    pgn_hash,
                    pgn,
                    white_elo,
                    black_elo,
                    time_control,
                    site,
                    date_played,
                ),
            )
            is_new = bool(cursor.rowcount)
            if is_new:
                game_id = int(cursor.lastrowid)
            else:
                existing = connection.execute(
                    "SELECT id FROM imported_games WHERE pgn_hash = ?",
                    (pgn_hash,),
                ).fetchone()
                if existing is None:
                    return None, 0
                game_id = int(existing["id"])
            added_positions = 0
            if positions and is_new:
                position_cursor = connection.executemany(
                    """
                    INSERT OR IGNORE INTO imported_positions(game_id, ply, fen, played_move, result)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (game_id, ply, fen, move, result)
                        for ply, fen, move in positions
                    ],
                )
                added_positions = int(position_cursor.rowcount)
            if positions:
                from atomic_lab.storage.explorer import ExplorerRepository

                ExplorerRepository(self.database).index_game(
                    game_id,
                    result,
                    positions,
                    history_known=explorer_history_known,
                    connection=connection,
                    bump_generation=bump_generation,
                )
            elif is_new:
                from atomic_lab.storage.explorer import ExplorerRepository

                ExplorerRepository.mark_game_added(
                    connection, game_id, bump_generation=bump_generation
                )
            if chunk_claim is not None:
                assert (
                    claim_job is not None
                    and claim_checkpoint is not None
                    and outcome_sequence is not None
                )
                self._commit_lichess_outcome(
                    connection,
                    claim_job,
                    claim_checkpoint,
                    sequence=outcome_sequence,
                    source_record_sha256=source_record_sha256,
                    operation_identity=operation_identity,
                    kind="accepted",
                    stored=is_new,
                    positions_added=added_positions,
                    database_game_id=game_id if is_new else None,
                    source_game_id=source_game_id,
                    played_at=played_at,
                )
            return (game_id if is_new else None), added_positions

    def bump_explorer_generation(self) -> None:
        """Invalidate Explorer caches once, at a bulk-import batch boundary.

        Bulk importers store each game with ``bump_generation=False`` and call this
        per batch so the 128-entry Explorer result cache is invalidated a handful
        of times per import instead of once per stored game.
        """
        from atomic_lab.storage.explorer import ExplorerRepository

        with self.database.transaction() as connection:
            ExplorerRepository.bump_generation(connection)

    def add_position(
        self,
        game_id: int,
        ply: int,
        fen: str,
        played_move: str,
        result: str,
    ) -> bool:
        return self.add_position_batch([(game_id, ply, fen, played_move, result)]) == 1

    def add_position_batch(
        self,
        rows: list[tuple[int, int, str, str, str]],
    ) -> int:
        if not rows:
            return 0
        with self.database.transaction() as connection:
            cursor = connection.executemany(
                """
                INSERT OR IGNORE INTO imported_positions(game_id, ply, fen, played_move, result)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            return int(cursor.rowcount)

    def corpus_stats(self) -> CorpusStats:
        with self.database.shared_read() as connection:
            jobs = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM import_jobs
                    WHERE source_kind NOT IN (?, ?)
                    """,
                    (LICHESS_RUN_SOURCE_KIND, LICHESS_CHUNK_SOURCE_KIND),
                ).fetchone()[0]
            )
            games = int(connection.execute("SELECT COUNT(*) FROM imported_games").fetchone()[0])
            positions = int(connection.execute("SELECT COUNT(*) FROM imported_positions").fetchone()[0])
            quizzed = int(
                connection.execute(
                    "SELECT COUNT(*) FROM quizzes WHERE source_position_id IS NOT NULL"
                ).fetchone()[0]
            )
        return CorpusStats(jobs=jobs, games=games, positions=positions, quizzed_positions=quizzed)

    def sample_positions(
        self,
        limit: int,
        *,
        exclude_quizzed: bool = True,
    ) -> list[ImportedPositionRecord]:
        if limit < 1:
            return []
        quiz_filter = """
            AND NOT EXISTS (
                SELECT 1 FROM quizzes
                WHERE quizzes.source_position_id = imported_positions.id
            )
        """ if exclude_quizzed else ""
        with self.database.shared_read() as connection:
            maximum = int(
                connection.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM imported_positions"
                ).fetchone()[0]
            )
            if maximum == 0:
                return []
            start = int(connection.execute("SELECT ABS(RANDOM()) % ?", (maximum,)).fetchone()[0])
            for lower_bound in (max(1, start), 1):
                rows = connection.execute(
                    f"""
                    SELECT * FROM imported_positions
                    WHERE id >= ? {quiz_filter}
                    ORDER BY id
                    LIMIT ?
                    """,
                    (lower_bound, limit),
                ).fetchall()
                if rows:
                    return [ImportedPositionRecord(**dict(row)) for row in rows]
            return []

    def games_for_player(
        self,
        username: str,
        *,
        color: str | None = None,
        unanalyzed_only: bool = True,
        limit: int = 500,
    ) -> list[ImportedGameRecord]:
        normalized = username.strip().lower()
        if not normalized:
            return []
        if color == "white":
            color_clause = "LOWER(COALESCE(white, '')) = ?"
            params: list[object] = [normalized]
        elif color == "black":
            color_clause = "LOWER(COALESCE(black, '')) = ?"
            params = [normalized]
        else:
            color_clause = "(LOWER(COALESCE(white, '')) = ? OR LOWER(COALESCE(black, '')) = ?)"
            params = [normalized, normalized]
        analyzed_clause = "AND analyzed_game_id IS NULL" if unanalyzed_only else ""
        params.append(limit)
        with self.database.shared_read() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM imported_games
                WHERE {color_clause} {analyzed_clause}
                ORDER BY COALESCE(played_at, 0) DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [ImportedGameRecord(**dict(row)) for row in rows]

    def positions_for_game(self, game_id: int) -> list[ImportedPositionRecord]:
        with self.database.shared_read() as connection:
            rows = connection.execute(
                "SELECT * FROM imported_positions WHERE game_id = ? ORDER BY ply ASC",
                (game_id,),
            ).fetchall()
        return [ImportedPositionRecord(**dict(row)) for row in rows]

    def mark_game_analyzed(self, imported_game_id: int, analyzed_game_id: int) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE imported_games SET analyzed_game_id = ? WHERE id = ?",
                (analyzed_game_id, imported_game_id),
            )

    @staticmethod
    def _imported_game_filters(
        username: str | None,
        source_kind: str | None,
    ) -> tuple[str, list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        if username and username.strip():
            norm = username.strip().lower()
            clauses.append("(LOWER(COALESCE(white, '')) = ? OR LOWER(COALESCE(black, '')) = ?)")
            params.extend([norm, norm])
        if source_kind and source_kind.strip():
            clauses.append("source_kind = ?")
            params.append(source_kind.strip())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    # The listing projection omits the (potentially large) PGN text when it is
    # not needed: callers can then fetch an individual game's PGN only when it is
    # actually opened.
    _GAME_LIST_COLUMNS = (
        "id, job_id, source_kind, source_game_id, white, black, result, variant, "
        "played_at, pgn_hash, created_at, analyzed_game_id, white_elo, black_elo, "
        "time_control, site, date_played"
    )

    def count_imported_games(
        self,
        *,
        username: str | None = None,
        source_kind: str | None = None,
    ) -> int:
        where, params = self._imported_game_filters(username, source_kind)
        with self.database.shared_read() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) FROM imported_games {where}", params
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def list_imported_games(
        self,
        *,
        username: str | None = None,
        source_kind: str | None = None,
        limit: int = 12_000,
        after: tuple[int, int] | None = None,
        include_pgn: bool = True,
    ) -> list[ImportedGameRecord]:
        """List imported games, newest first.

        ``after`` enables cursor (keyset) pagination: pass the ``(played_at, id)``
        key of the last row already displayed to fetch the next page without
        re-scanning earlier rows. This keeps deep pagination cheap on very large
        corpora and avoids offset-based ``O(offset)`` scans.

        Set ``include_pgn=False`` for bulk listings that never render the PGN
        text; the resulting records carry ``pgn=None`` and can be hydrated on
        demand with :meth:`get_imported_game`.
        """
        where, params = self._imported_game_filters(username, source_kind)
        if after is not None:
            after_key, after_id = int(after[0]), int(after[1])
            cursor_clause = (
                "WHERE (COALESCE(played_at, 0) < ? OR (COALESCE(played_at, 0) = ? AND id < ?))"
                if not where
                else "AND (COALESCE(played_at, 0) < ? OR (COALESCE(played_at, 0) = ? AND id < ?))"
            )
            params.extend([after_key, after_key, after_id])
        else:
            cursor_clause = ""
        columns = self._GAME_LIST_COLUMNS if not include_pgn else "*"
        params.append(limit)
        with self.database.shared_read() as connection:
            rows = connection.execute(
                f"""
                SELECT {columns} FROM imported_games
                {where} {cursor_clause}
                ORDER BY COALESCE(played_at, 0) DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [ImportedGameRecord(**dict(row)) for row in rows]

    def get_imported_game(self, imported_game_id: int) -> ImportedGameRecord | None:
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT * FROM imported_games WHERE id = ?",
                (imported_game_id,),
            ).fetchone()
        return ImportedGameRecord(**dict(row)) if row is not None else None

    def distinct_players(
        self,
        limit: int = 50,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> list[str]:
        """List distinct player names, optionally using a caller-owned connection."""
        lease = (
            contextlib.nullcontext(connection)
            if connection is not None
            else self.database.shared_read()
        )
        with lease as db_connection:
            rows = db_connection.execute(
                """
                SELECT name FROM (
                    SELECT white AS name FROM imported_games WHERE white IS NOT NULL AND white != ''
                    UNION
                    SELECT black AS name FROM imported_games WHERE black IS NOT NULL AND black != ''
                    UNION
                    SELECT white AS name FROM games WHERE white IS NOT NULL AND white != '' AND white != 'White'
                    UNION
                    SELECT black AS name FROM games WHERE black IS NOT NULL AND black != '' AND black != 'Black'
                )
                ORDER BY LOWER(name) ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [str(row["name"]) for row in rows]


class MoveRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def _resolve_player_info(self, game_id: int, ply: int) -> tuple[str | None, str | None, int]:
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT white, black, source, pgn FROM games WHERE id = ?",
                (game_id,),
            ).fetchone()
        if row is None:
            return None, None, 0
        player_name = str(row["white"] if ply % 2 == 1 else row["black"]).strip()
        pgn_lower = str(row["pgn"] or "").lower()
        source = str(row["source"] or "").lower()
        if "chess.com" in pgn_lower or "chesscom" in source:
            account_source = "chesscom"
        elif "lichess" in pgn_lower or "lichess" in source:
            account_source = "lichess"
        else:
            account_source = source or "local"

        main_names = SettingsRepository(self.database).main_account_names_lower()
        is_main = 1 if (player_name and player_name.lower() in main_names) else 0
        return player_name or None, account_source, is_main

    def add(
        self,
        game_id: int,
        ply: int,
        position_fen: str,
        move_uci: str,
        san: str,
        best_move: str,
        eval_before: int,
        eval_after: int,
        eval_loss: int,
        variations: list[dict[str, object]],
        explanation: str,
        classification: str,
        category: str | None,
    ) -> int:
        player_username, account_source, is_main_player = self._resolve_player_info(game_id, ply)
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO move_analyses(
                    game_id, ply, position_fen, move_uci, san, best_move,
                    eval_before, eval_after, eval_loss, variations_json,
                    explanation, classification, mistake_category,
                    player_username, account_source, is_main_player
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_id, ply) DO UPDATE SET
                    position_fen = excluded.position_fen,
                    move_uci = excluded.move_uci,
                    san = excluded.san,
                    best_move = excluded.best_move,
                    eval_before = excluded.eval_before,
                    eval_after = excluded.eval_after,
                    eval_loss = excluded.eval_loss,
                    variations_json = excluded.variations_json,
                    explanation = excluded.explanation,
                    classification = excluded.classification,
                    mistake_category = excluded.mistake_category,
                    player_username = excluded.player_username,
                    account_source = excluded.account_source,
                    is_main_player = excluded.is_main_player
                """,
                (
                    game_id,
                    ply,
                    position_fen,
                    move_uci,
                    san,
                    best_move,
                    eval_before,
                    eval_after,
                    eval_loss,
                    json.dumps(variations),
                    explanation,
                    classification,
                    category,
                    player_username,
                    account_source,
                    is_main_player,
                ),
            )
            row = connection.execute(
                "SELECT id FROM move_analyses WHERE game_id = ? AND ply = ?",
                (game_id, ply),
            ).fetchone()
            if row is None:
                raise RuntimeError("Failed to retrieve saved move analysis")
            return int(row["id"])

    def reclassify_player_accounts(
        self,
        lichess_username: str,
        chesscom_username: str,
    ) -> int:
        """Recompute the stored player attribution on every analysed move.

        The whole pass is expressed as one ``UPDATE ... FROM`` so a corpus with
        hundreds of thousands of analysed moves is re-attributed inside SQLite
        instead of being materialised row by row in Python. Returns the number
        of analysed moves the statement touched.
        """
        main_names = sorted(
            {
                name.strip().lower()
                for name in (lichess_username, chesscom_username)
                if name and name.strip()
            }
        )
        player_name = "CASE WHEN m.ply % 2 = 1 THEN g.white ELSE g.black END"
        if main_names:
            placeholders = ", ".join("?" for _ in main_names)
            is_main = (
                f"CASE WHEN NULLIF(TRIM({player_name}), '') IS NOT NULL"
                f" AND LOWER(TRIM({player_name})) IN ({placeholders}) THEN 1 ELSE 0 END"
            )
        else:
            is_main = "0"
        with self.database.transaction() as connection:
            cursor = connection.execute(
                f"""
                UPDATE move_analyses AS m
                SET player_username = NULLIF(TRIM({player_name}), ''),
                    account_source = CASE
                        WHEN INSTR(LOWER(COALESCE(g.pgn, '')), 'chess.com') > 0
                             OR INSTR(LOWER(COALESCE(g.source, '')), 'chesscom') > 0
                            THEN 'chesscom'
                        WHEN INSTR(LOWER(COALESCE(g.pgn, '')), 'lichess') > 0
                             OR INSTR(LOWER(COALESCE(g.source, '')), 'lichess') > 0
                            THEN 'lichess'
                        ELSE COALESCE(NULLIF(LOWER(COALESCE(g.source, '')), ''), 'local')
                    END,
                    is_main_player = {is_main}
                FROM games AS g
                WHERE g.id = m.game_id
                """,
                tuple(main_names),
            )
            return cursor.rowcount if cursor.rowcount is not None else 0

    def for_game(self, game_id: int) -> list[MoveAnalysisRecord]:
        with self.database.shared_read() as connection:
            rows = connection.execute(
                "SELECT * FROM move_analyses WHERE game_id = ? ORDER BY ply", (game_id,)
            ).fetchall()
        return [MoveAnalysisRecord(**dict(row)) for row in rows]

    def get(self, move_id: int) -> MoveAnalysisRecord | None:
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT * FROM move_analyses WHERE id = ?", (move_id,)
            ).fetchone()
        return MoveAnalysisRecord(**dict(row)) if row is not None else None

    def search(
        self,
        *,
        limit: int = 200,
        classification: str | None = None,
        category: str | None = None,
        game_id: int | None = None,
        is_main_player: int | None = None,
        player_username: str | None = None,
        text: str | None = None,
    ) -> list[MoveAnalysisRecord]:
        query = "SELECT * FROM move_analyses WHERE 1 = 1"
        params: list[object] = []
        if classification is not None:
            query += " AND classification = ?"
            params.append(classification)
        if category is not None:
            query += " AND mistake_category = ?"
            params.append(category)
        if game_id is not None:
            query += " AND game_id = ?"
            params.append(game_id)
        if is_main_player is not None:
            query += " AND is_main_player = ?"
            params.append(is_main_player)
        if player_username is not None and player_username.strip():
            query += " AND LOWER(COALESCE(player_username, '')) = ?"
            params.append(player_username.strip().lower())
        if text is not None and text.strip():
            like = f"%{text.strip().lower()}%"
            query += (
                " AND (LOWER(move_uci) LIKE ?"
                " OR LOWER(best_move) LIKE ?"
                " OR LOWER(COALESCE(san, '')) LIKE ?"
                " OR LOWER(COALESCE(player_username, '')) LIKE ?"
                " OR LOWER(COALESCE(mistake_category, '')) LIKE ?"
                " OR LOWER(position_fen) LIKE ?)"
            )
            params.extend([like] * 6)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self.database.shared_read() as connection:
            rows = connection.execute(query, params).fetchall()
        return [MoveAnalysisRecord(**dict(row)) for row in rows]

    def update_annotations(
        self,
        move_id: int,
        *,
        classification: str | None = None,
        mistake_category: str | None = None,
        explanation: str | None = None,
    ) -> bool:
        """Edit a stored mistake's annotations inside one transaction.

        Only the supplied fields change. ``classification`` is validated against
        the known set so an unknown value can never be persisted, and an empty
        category clears it. Returns True when a row was updated.
        """
        assignments: list[str] = []
        params: list[object] = []
        if classification is not None:
            if classification not in MOVE_CLASSIFICATIONS:
                raise ValueError(f"Unknown classification: {classification!r}")
            assignments.append("classification = ?")
            params.append(classification)
        if mistake_category is not None:
            assignments.append("mistake_category = ?")
            params.append(mistake_category.strip() or None)
        if explanation is not None:
            assignments.append("explanation = ?")
            params.append(explanation)
        if not assignments:
            return False
        params.append(move_id)
        with self.database.transaction() as connection:
            cursor = connection.execute(
                f"UPDATE move_analyses SET {', '.join(assignments)} WHERE id = ?", params
            )
            return cursor.rowcount > 0

    def delete(self, move_id: int) -> bool:
        """Delete one mistake record.

        Dependent quizzes keep working: foreign keys set their ``source_move_id``
        to NULL (and cascade any attempt rows), so no dangling reference or
        orphaned statistics survive the delete. Returns True when a row was
        removed.
        """
        with self.database.transaction() as connection:
            cursor = connection.execute("DELETE FROM move_analyses WHERE id = ?", (move_id,))
            return cursor.rowcount > 0

    def distinct_mistake_players(self, *, is_main_player: int | None = None) -> list[str]:
        query = """
            SELECT DISTINCT player_username
            FROM move_analyses
            WHERE player_username IS NOT NULL AND player_username != ''
        """
        params: list[object] = []
        if is_main_player is not None:
            query += " AND is_main_player = ?"
            params.append(is_main_player)
        query += " ORDER BY LOWER(player_username) ASC"
        with self.database.shared_read() as connection:
            rows = connection.execute(query, params).fetchall()
        return [str(row["player_username"]) for row in rows]

    def recurring_categories(
        self,
        min_count: int = 2,
        *,
        is_main_player: int | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> list[CategoryCount]:
        query = """
            SELECT mistake_category AS category, COUNT(*) AS count
            FROM move_analyses
            WHERE classification IN ('mistake', 'blunder')
              AND mistake_category IS NOT NULL
        """
        params: list[object] = []
        if is_main_player is not None:
            query += " AND is_main_player = ?"
            params.append(is_main_player)
        query += """
            GROUP BY mistake_category
            HAVING COUNT(*) >= ?
            ORDER BY count DESC, category ASC
        """
        params.append(min_count)
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            rows = db_connection.execute(query, params).fetchall()
        return [CategoryCount(category=row["category"], count=int(row["count"])) for row in rows]

    def training_candidates(
        self,
        min_loss: int = 75,
        limit: int = 50,
        category: str | None = None,
        is_main_player: int | None = None,
    ) -> list[MoveAnalysisRecord]:
        query = """
            SELECT * FROM move_analyses
            WHERE eval_loss >= ?
              AND classification IN ('inaccuracy', 'mistake', 'blunder')
        """
        params: list[object] = [min_loss]
        if category is not None:
            query += " AND mistake_category = ?"
            params.append(category)
        if is_main_player is not None:
            query += " AND is_main_player = ?"
            params.append(is_main_player)
        query += " ORDER BY eval_loss DESC, id DESC LIMIT ?"
        params.append(limit)
        with self.database.shared_read() as connection:
            rows = connection.execute(query, params).fetchall()
        return [MoveAnalysisRecord(**dict(row)) for row in rows]

    def mistakes_by_player_color(
        self,
        game_id: int,
        color: str,
        limit: int = 200,
    ) -> list[MoveAnalysisRecord]:
        """Return mistakes/inaccuracies/blunders made by the player of the given color in a game.

        ``color`` must be ``'white'`` or ``'black'``.  Odd plies are White, even plies are Black.
        """
        ply_parity = 1 if color == "white" else 0
        query = """
            SELECT * FROM move_analyses
            WHERE game_id = ?
              AND ply % 2 = ?
              AND classification IN ('inaccuracy', 'mistake', 'blunder')
            ORDER BY eval_loss DESC, ply ASC
            LIMIT ?
        """
        with self.database.shared_read() as connection:
            rows = connection.execute(
                query, (game_id, ply_parity, limit)
            ).fetchall()
        return [MoveAnalysisRecord(**dict(row)) for row in rows]

    def mistakes_by_username(
        self,
        username: str,
        *,
        color: str | None = None,
        game_window: int = 10_000,
        mistake_limit: int = 2_000,
    ) -> list[PlayerMistakeRow]:
        """Return a player's mistakes across their most recent games in one query.

        The per-game ``mistakes_by_player_color`` loop is replaced by a single
        indexed join over ``games`` so quiz generation never issues one query per
        game (the previous N+1 pattern). ``game_window`` bounds the recency window
        to the most recent games by id, and ``mistake_limit`` bounds the rows
        pulled back, keeping memory flat regardless of corpus size.

        Rows are ordered by ``eval_loss`` descending (the same ordering the caller
        previously produced in Python), then by game id descending and ply
        ascending to keep tie-breaks deterministic. ``color`` restricts the result
        to mistakes made as ``'white'`` or ``'black'``. When a player faced
        themselves (both names match) only the White moves are returned, matching
        the previous White-priority behaviour.
        """
        normalized = username.strip().lower()
        if not normalized:
            return []
        recent_clause = (
            "g.id >= (SELECT MIN(id) FROM "
            "(SELECT id FROM games ORDER BY id DESC LIMIT :game_window))"
        )
        if color == "white":
            parity_clause = "LOWER(TRIM(g.white)) = :username AND m.ply % 2 = 1"
        elif color == "black":
            parity_clause = "LOWER(TRIM(g.black)) = :username AND m.ply % 2 = 0"
        else:
            parity_clause = (
                "(LOWER(TRIM(g.white)) = :username AND m.ply % 2 = 1)"
                " OR (LOWER(TRIM(g.black)) = :username AND m.ply % 2 = 0"
                " AND LOWER(TRIM(g.white)) <> :username)"
            )
        with self.database.shared_read() as connection:
            rows = connection.execute(
                f"""
                SELECT m.*, g.white AS source_white, g.black AS source_black,
                       g.result AS source_result
                FROM move_analyses AS m
                JOIN games AS g ON g.id = m.game_id
                WHERE m.classification IN ('inaccuracy', 'mistake', 'blunder')
                  AND {recent_clause}
                  AND ({parity_clause})
                ORDER BY m.eval_loss DESC, g.id DESC, m.ply ASC
                LIMIT :mistake_limit
                """,
                {
                    "username": normalized,
                    "game_window": int(game_window),
                    "mistake_limit": int(mistake_limit),
                },
            ).fetchall()
        results: list[PlayerMistakeRow] = []
        for row in rows:
            data = dict(row)
            source_white = data.pop("source_white")
            source_black = data.pop("source_black")
            source_result = data.pop("source_result")
            move = MoveAnalysisRecord(**data)
            results.append(
                PlayerMistakeRow(
                    move=move,
                    player_color="white" if move.ply % 2 == 1 else "black",
                    source_white=source_white,
                    source_black=source_black,
                    source_result=source_result,
                )
            )
        return results

    def recent_mistakes(
        self,
        limit: int = 3,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> list[RecentMistake]:
        """Return the most recently stored mistakes with their source-game context.

        The opponent is derived from the ply parity (odd plies are White moves),
        and the opponent rating is taken from the linked imported game when the
        account/game metadata makes it available.
        """
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            rows = db_connection.execute(
                """
                SELECT m.game_id, m.ply, m.position_fen, m.san, m.classification,
                       m.eval_loss, m.is_main_player,
                       g.white AS game_white, g.black AS game_black, g.created_at AS game_created_at,
                       ig.white AS imported_white, ig.black AS imported_black,
                       ig.white_elo, ig.black_elo, ig.date_played, ig.played_at
                FROM move_analyses AS m
                JOIN games AS g ON g.id = m.game_id
                LEFT JOIN imported_games AS ig ON ig.analyzed_game_id = g.id
                WHERE m.classification IN ('blunder', 'mistake', 'inaccuracy')
                ORDER BY m.id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        results: list[RecentMistake] = []
        for row in rows:
            ply = int(row["ply"])
            white_moved = ply % 2 == 1
            # Prefer the imported game's player names so the opponent label and
            # its rating always come from the same, most accurate source.
            white_name = row["imported_white"] or row["game_white"]
            black_name = row["imported_black"] or row["game_black"]
            opponent = str(black_name if white_moved else white_name)
            elo = row["black_elo"] if white_moved else row["white_elo"]
            results.append(
                RecentMistake(
                    game_id=int(row["game_id"]),
                    ply=ply,
                    position_fen=str(row["position_fen"]),
                    san=str(row["san"] or ""),
                    classification=str(row["classification"]),
                    eval_loss=int(row["eval_loss"]),
                    played_at=_display_date(row["date_played"], row["played_at"], row["game_created_at"]),
                    opponent=opponent or ("Black" if white_moved else "White"),
                    opponent_elo=str(elo) if elo else None,
                    is_main_player=bool(row["is_main_player"]),
                )
            )
        return results


class StatisticsRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def summary(self) -> StatisticsSummary:
        with self.database.shared_read() as connection:
            total_games = int(connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])
            total_moves = int(connection.execute("SELECT COUNT(*) FROM move_analyses").fetchone()[0])
            mistakes = int(
                connection.execute(
                    "SELECT COUNT(*) FROM move_analyses WHERE classification = 'mistake'"
                ).fetchone()[0]
            )
            blunders = int(
                connection.execute(
                    "SELECT COUNT(*) FROM move_analyses WHERE classification = 'blunder'"
                ).fetchone()[0]
            )
            average_accuracy = float(
                connection.execute(
                    """
                    SELECT COALESCE(AVG(MAX(0.0, 100.0 - MIN(eval_loss, 500) / 5.0)), 0.0)
                    FROM move_analyses
                    """
                ).fetchone()[0]
            )
            category_rows = connection.execute(
                """
                SELECT mistake_category, COUNT(*) AS count
                FROM move_analyses
                WHERE classification IN ('mistake', 'blunder')
                  AND mistake_category IS NOT NULL
                GROUP BY mistake_category
                ORDER BY count DESC, mistake_category ASC
                """
            ).fetchall()
            category_counts = {row["mistake_category"]: int(row["count"]) for row in category_rows}
            trend_rows = connection.execute(
                """
                SELECT DATE(created_at) AS day,
                       AVG(MAX(0.0, 100.0 - MIN(eval_loss, 500) / 5.0)) AS accuracy
                FROM move_analyses
                GROUP BY DATE(created_at)
                ORDER BY day ASC
                """
            ).fetchall()
            trend = tuple(
                AccuracyPoint(date=row["day"], accuracy=round(float(row["accuracy"]), 2))
                for row in trend_rows
            )
            improvement = round(trend[-1].accuracy - trend[0].accuracy, 2) if len(trend) > 1 else 0.0
        return StatisticsSummary(
            total_games=total_games,
            total_moves=total_moves,
            mistakes=mistakes,
            blunders=blunders,
            average_accuracy=round(average_accuracy, 2),
            category_counts=category_counts,
            accuracy_trend=trend,
            improvement=improvement,
        )

    def analyzed_game_count(
        self, *, connection: sqlite3.Connection | None = None
    ) -> int:
        """Number of distinct games that have at least one stored move analysis."""
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            row = db_connection.execute(
                "SELECT COUNT(DISTINCT game_id) FROM move_analyses"
            ).fetchone()
        return int(row[0])

    def quiz_totals(
        self, *, connection: sqlite3.Connection | None = None
    ) -> tuple[int, int]:
        """Return ``(attempts, correct)`` across all stored quiz attempts."""
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            row = db_connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(correct), 0) FROM quiz_attempts"
            ).fetchone()
        return int(row[0]), int(row[1])

    def quiz_accuracy_history(
        self, *, connection: sqlite3.Connection | None = None
    ) -> tuple[AccuracyPoint, ...]:
        """Daily accuracy derived from real quiz attempts."""
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            rows = db_connection.execute(
                """
                SELECT DATE(created_at) AS day, AVG(correct) * 100.0 AS accuracy
                FROM quiz_attempts
                GROUP BY DATE(created_at)
                ORDER BY day ASC
                """
            ).fetchall()
        return tuple(
            AccuracyPoint(date=str(row["day"]), accuracy=round(float(row["accuracy"]), 2))
            for row in rows
        )

    def classification_counts(
        self, *, connection: sqlite3.Connection | None = None
    ) -> dict[str, int]:
        """Counts of stored blunders, mistakes and inaccuracies."""
        counts = {"blunder": 0, "mistake": 0, "inaccuracy": 0}
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            rows = db_connection.execute(
                """
                SELECT classification, COUNT(*) AS amount
                FROM move_analyses
                WHERE classification IN ('blunder', 'mistake', 'inaccuracy')
                GROUP BY classification
                """
            ).fetchall()
        for row in rows:
            key = str(row["classification"])
            if key in counts:
                counts[key] = int(row["amount"])
        return counts

    def activity_streak(
        self, *, connection: sqlite3.Connection | None = None
    ) -> int:
        """Consecutive days (ending today or yesterday) with stored move analysis.

        Only the distinct activity days are fetched from SQLite, so the streak is
        derived from a few hundred rows even when the corpus holds millions of
        individual analysed moves.
        """
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            rows = db_connection.execute(
                """
                SELECT DISTINCT DATE(created_at, 'localtime') AS day
                FROM move_analyses
                WHERE created_at IS NOT NULL
                """
            ).fetchall()
        days: set[date] = set()
        for row in rows:
            value = row["day"]
            if not value:
                continue
            try:
                days.add(date.fromisoformat(str(value)))
            except ValueError:
                continue
        if not days:
            return 0
        today = datetime.now().astimezone().date()
        cursor = today if today in days else date.fromordinal(today.toordinal() - 1)
        if cursor not in days:
            return 0
        streak = 0
        while cursor in days:
            streak += 1
            cursor = date.fromordinal(cursor.toordinal() - 1)
        return streak

    def player_rating(
        self, *, connection: sqlite3.Connection | None = None
    ) -> PlayerRating | None:
        """Latest rating for the configured account from imported game metadata.

        Ratings are only reported when the player has configured a Lichess or
        Chess.com account and imported games carry an Elo header for that side.
        The newest rating and the sample size are both resolved inside SQLite so
        the player's entire imported history is never loaded into Python.
        """
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            names = sorted(
                SettingsRepository(self.database).main_account_names_lower(
                    connection=db_connection
                )
            )
            if not names:
                return None
            params = {f"name{index}": name for index, name in enumerate(names)}
            name_list = ", ".join(f":name{index}" for index in range(len(names)))
            elo = (
                f"CASE WHEN LOWER(COALESCE(white, '')) IN ({name_list}) "
                "THEN white_elo ELSE black_elo END"
            )
            numeric = (
                f"LTRIM(TRIM({elo}), '+-') <> '' "
                f"AND LTRIM(TRIM({elo}), '+-') NOT GLOB '*[^0-9]*'"
            )
            match = (
                f"(LOWER(COALESCE(white, '')) IN ({name_list}) "
                f"OR LOWER(COALESCE(black, '')) IN ({name_list}))"
            )
            sample_row = db_connection.execute(
                f"SELECT COUNT(*) AS sample FROM imported_games "
                f"WHERE {match} AND {elo} IS NOT NULL AND {numeric}",
                params,
            ).fetchone()
            sample = int(sample_row["sample"]) if sample_row is not None else 0
            if sample == 0:
                return None
            latest = db_connection.execute(
                f"""
                SELECT CAST(TRIM({elo}) AS INTEGER) AS rating, source_kind
                FROM imported_games
                WHERE {match} AND {elo} IS NOT NULL AND {numeric}
                ORDER BY COALESCE(played_at, 0) DESC, id DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
            if latest is None:
                return None
            return PlayerRating(
                rating=int(latest["rating"]),
                source=_rating_source(str(latest["source_kind"] or "")),
                sample=sample,
            )

    def total_imported_games(self) -> int:
        """Number of stored imported games (the statistics' source of record)."""
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM imported_games"
            ).fetchone()
        return int(row[0])

    def variant_options(self) -> tuple[str, ...]:
        """Distinct variants present in the stored imported games."""
        with self.database.shared_read() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT variant FROM imported_games
                WHERE variant IS NOT NULL AND variant != ''
                ORDER BY LOWER(variant) ASC
                """
            ).fetchall()
        return tuple(str(row["variant"]) for row in rows)

    def game_performance(
        self,
        *,
        username: str | None = None,
        variant: str | None = None,
        opponent_limit: int = 15,
    ) -> GamePerformance:
        """Result statistics derived from the stored imported-game records.

        Everything is computed from persisted rows: wins/losses/draws overall and
        per colour, plus breakdowns by platform, opponent and month. Games with an
        unknown result (``*``) or without a usable date are simply not attributed
        to a bucket rather than being counted as an invented value. When no player
        account is available, only the platform/variant breakdowns are populated.

        The aggregation runs inside SQLite and only the small grouped result sets
        (platform, month, and the top opponents) are read back, so the size of the
        imported corpus never dictates the memory used here.
        """
        main_accounts = SettingsRepository(self.database).main_account_names_lower()
        lookup = (username or "").strip().lower()
        if not lookup and main_accounts:
            lookup = sorted(main_accounts)[0]

        variants = self.variant_options()
        configured = bool(lookup)
        lookup_name = lookup if configured else None

        params: dict[str, object] = {}
        clauses: list[str] = []
        if variant:
            clauses.append("LOWER(COALESCE(variant, '')) = :variant")
            params["variant"] = variant.strip().lower()
        variant_where = (" AND " + " AND ".join(clauses)) if clauses else ""

        def _tally(values: list[int]) -> ResultTally:
            return ResultTally(games=values[0], wins=values[1], losses=values[2], draws=values[3])

        platform_totals: dict[str, int] = {}
        platform_player: dict[str, list[int]] = {}
        overall = [0, 0, 0, 0]
        white = [0, 0, 0, 0]
        black = [0, 0, 0, 0]
        periods: dict[str, list[int]] = {}

        if configured:
            params["name"] = lookup_name
            match = (
                "(LOWER(COALESCE(white, '')) = :name"
                " OR LOWER(COALESCE(black, '')) = :name)"
            )
            is_white = "CASE WHEN LOWER(COALESCE(white, '')) = :name THEN 1 ELSE 0 END"
            outcome = (
                "CASE"
                " WHEN result = '1-0' THEN CASE WHEN LOWER(COALESCE(white, '')) = :name"
                " THEN 'win' ELSE 'loss' END"
                " WHEN result = '0-1' THEN CASE WHEN LOWER(COALESCE(white, '')) = :name"
                " THEN 'loss' ELSE 'win' END"
                " ELSE 'draw' END"
            )
            with self.database.shared_read() as connection:
                rows = connection.execute(
                    f"""
                    SELECT COALESCE(source_kind, '') AS source_kind,
                           {is_white} AS is_white,
                           {_PERIOD_SQL} AS period,
                           {outcome} AS outcome,
                           COUNT(*) AS amount
                    FROM imported_games
                    WHERE result IN ('1-0', '0-1', '1/2-1/2'){variant_where}
                      AND {match}
                    GROUP BY source_kind, is_white, period, outcome
                    """,
                    params,
                ).fetchall()
            for row in rows:
                amount = int(row["amount"])
                index = 1 if row["outcome"] == "win" else 2 if row["outcome"] == "loss" else 3
                label = _platform_label(str(row["source_kind"] or ""))
                bucket = platform_player.setdefault(label, [0, 0, 0, 0])
                target = white if int(row["is_white"]) else black
                for group in (overall, target, bucket):
                    group[0] += amount
                    group[index] += amount
                period_label = row["period"]
                if period_label:
                    period_bucket = periods.setdefault(str(period_label), [0, 0, 0, 0])
                    period_bucket[0] += amount
                    period_bucket[index] += amount

            opponent_column = (
                f"CASE WHEN {is_white} = 1"
                " THEN CASE WHEN COALESCE(black, '') = '' THEN 'Unknown' ELSE black END"
                " ELSE CASE WHEN COALESCE(white, '') = '' THEN 'Unknown' ELSE white END END"
            )
            with self.database.shared_read() as connection:
                opponent_rows = connection.execute(
                    f"""
                    SELECT opponent,
                           SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) AS wins,
                           SUM(CASE WHEN outcome = 'loss' THEN 1 ELSE 0 END) AS losses,
                           SUM(CASE WHEN outcome = 'draw' THEN 1 ELSE 0 END) AS draws,
                           COUNT(*) AS amount
                    FROM (
                        SELECT {opponent_column} AS opponent, {outcome} AS outcome
                        FROM imported_games
                        WHERE result IN ('1-0', '0-1', '1/2-1/2'){variant_where}
                          AND {match}
                    )
                    GROUP BY opponent
                    ORDER BY amount DESC, LOWER(opponent) ASC
                    LIMIT :opponent_limit
                    """,
                    {**params, "opponent_limit": max(0, opponent_limit)},
                ).fetchall()
            opponent_entries = tuple(
                BreakdownEntry(
                    label=str(row["opponent"]),
                    tally=ResultTally(
                        games=int(row["amount"]),
                        wins=int(row["wins"]),
                        losses=int(row["losses"]),
                        draws=int(row["draws"]),
                    ),
                )
                for row in opponent_rows
            )
            platform_entries = tuple(
                BreakdownEntry(label=label, tally=_tally(values))
                for label, values in sorted(
                    platform_player.items(),
                    key=lambda item: (-item[1][0], item[0]),
                )
                if values[0] > 0
            )
        else:
            # Without a player account we cannot attribute wins/losses, so the
            # platform breakdown only reports how many stored games each source
            # contributed rather than inventing results.
            with self.database.shared_read() as connection:
                rows = connection.execute(
                    f"""
                    SELECT COALESCE(source_kind, '') AS source_kind, COUNT(*) AS amount
                    FROM imported_games
                    WHERE 1 = 1{variant_where}
                    GROUP BY source_kind
                    """,
                    params,
                ).fetchall()
            for row in rows:
                label = _platform_label(str(row["source_kind"] or ""))
                platform_totals[label] = platform_totals.get(label, 0) + int(row["amount"])
            platform_entries = tuple(
                BreakdownEntry(label=label, tally=ResultTally(games=count))
                for label, count in sorted(
                    platform_totals.items(),
                    key=lambda item: (-item[1], item[0]),
                )
                if count > 0
            )
            opponent_entries = ()

        period_entries = tuple(
            BreakdownEntry(label=label, tally=_tally(values))
            for label, values in sorted(periods.items(), key=lambda item: item[0])
        )
        return GamePerformance(
            configured=configured,
            username=lookup_name,
            variant=variant,
            overall=_tally(overall),
            as_white=_tally(white),
            as_black=_tally(black),
            by_platform=platform_entries,
            by_opponent=opponent_entries,
            by_period=period_entries,
            variants=variants,
        )


# Derives a "YYYY-MM" bucket inside SQLite from whichever date field is present.
# Mirrors the previous Python helper: a parseable ``date_played`` wins, otherwise
# the epoch-based ``played_at`` is used, otherwise the row contributes no period.
_PERIOD_SQL = """
    CASE
        WHEN NULLIF(TRIM(COALESCE(date_played, '')), '') IS NOT NULL
             AND strftime(
                 '%Y-%m',
                 REPLACE(REPLACE(TRIM(date_played), '.', '-'), '/', '-')
             ) IS NOT NULL
            THEN strftime(
                '%Y-%m',
                REPLACE(REPLACE(TRIM(date_played), '.', '-'), '/', '-')
            )
        WHEN played_at IS NOT NULL
            THEN strftime('%Y-%m', CAST(played_at AS INTEGER), 'unixepoch')
        ELSE NULL
    END
"""


def _rating_source(source_kind: str) -> str:
    lowered = source_kind.lower()
    if "lichess" in lowered:
        return "Lichess"
    if "chesscom" in lowered or "chess.com" in lowered:
        return "Chess.com"
    return "Imported"


def _platform_label(source_kind: str) -> str:
    lowered = (source_kind or "").lower()
    if "lichess" in lowered:
        return "Lichess"
    if "chesscom" in lowered or "chess.com" in lowered:
        return "Chess.com"
    if "pgn" in lowered:
        return "PGN file"
    return source_kind.replace("_", " ").title() if source_kind else "Unknown"


def puzzle_key_for(position_fen: str, played_move: str) -> str:
    """Stable identifier for a training puzzle.

    A puzzle is defined by its position plus the move that was actually played, so
    the same puzzle can be recognised no matter which generation path produced it
    (mistakes, player mistakes, or the imported-position corpus). Matches the value
    backfilled by schema migration v7.
    """
    return f"{position_fen}|{played_move}"


class QuizRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(
        self,
        mode: str,
        difficulty: str,
        source_move_id: int | None,
        position_fen: str,
        best_move: str,
        played_move: str,
        explanation: str,
        *,
        source_kind: str = "mistake",
        source_position_id: int | None = None,
        san: str | None = None,
        player_color: str | None = None,
        source_white: str | None = None,
        source_black: str | None = None,
        source_result: str | None = None,
        engine_data: str | None = None,
        mistake_category: str | None = None,
        puzzle_key: str | None = None,
    ) -> int:
        if puzzle_key is None:
            puzzle_key = puzzle_key_for(position_fen, played_move)
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO quizzes(
                    mode, difficulty, source_move_id, position_fen,
                    best_move, played_move, san, explanation, source_kind, source_position_id,
                    player_color, source_white, source_black, source_result, engine_data, mistake_category,
                    puzzle_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mode,
                    difficulty,
                    source_move_id,
                    position_fen,
                    best_move,
                    played_move,
                    san,
                    explanation,
                    source_kind,
                    source_position_id,
                    player_color,
                    source_white,
                    source_black,
                    source_result,
                    engine_data,
                    mistake_category,
                    puzzle_key,
                ),
            )
            return int(cursor.lastrowid)

    def get(self, quiz_id: int) -> QuizRecord | None:
        with self.database.shared_read() as connection:
            row = connection.execute("SELECT * FROM quizzes WHERE id = ?", (quiz_id,)).fetchone()
        return QuizRecord(**dict(row)) if row is not None else None

    def source_exists(self, source_move_id: int) -> bool:
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT 1 FROM quizzes WHERE source_move_id = ? LIMIT 1", (source_move_id,)
            ).fetchone()
        return row is not None

    def position_source_exists(self, source_position_id: int) -> bool:
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT 1 FROM quizzes WHERE source_position_id = ? LIMIT 1",
                (source_position_id,),
            ).fetchone()
        return row is not None

    def puzzle_exists(self, puzzle_key: str) -> bool:
        """True when any quiz (completed or not) already represents this puzzle."""
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT 1 FROM quizzes WHERE puzzle_key = ? LIMIT 1", (puzzle_key,)
            ).fetchone()
        return row is not None

    def is_puzzle_completed(self, puzzle_key: str) -> bool:
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT 1 FROM quizzes WHERE puzzle_key = ? AND completed_at IS NOT NULL LIMIT 1",
                (puzzle_key,),
            ).fetchone()
        return row is not None

    def mark_completed(self, quiz_id: int) -> None:
        """Persist completion for a solved puzzle.

        Marks the quiz itself and every sibling quiz that shares the puzzle key, so
        the same puzzle generated through a different path is never offered again.
        The update is transactional and idempotent (an existing ``completed_at`` is
        preserved), so it is safe under shutdown/restart.
        """
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT puzzle_key FROM quizzes WHERE id = ?", (quiz_id,)
            ).fetchone()
            connection.execute(
                "UPDATE quizzes SET completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP) WHERE id = ?",
                (quiz_id,),
            )
            if row is not None and row["puzzle_key"]:
                connection.execute(
                    """
                    UPDATE quizzes
                    SET completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP)
                    WHERE puzzle_key = ?
                    """,
                    (row["puzzle_key"],),
                )

    def completed_quizzes(self, limit: int = 200) -> list[QuizRecord]:
        """Completed puzzles, newest first, for a review-only view."""
        with self.database.shared_read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM quizzes
                WHERE completed_at IS NOT NULL
                ORDER BY completed_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [QuizRecord(**dict(row)) for row in rows]

    def pending_quizzes(
        self,
        *,
        mode: str | None = None,
        is_main_player: int | None = None,
        limit: int = 50,
    ) -> list[QuizRecord]:
        return self.quizzes_for_scope(
            "main" if is_main_player == 1 else ("opponent" if is_main_player == 0 else "all"),
            mode=mode,
            pending_only=True,
            limit=limit,
        )

    def quizzes_for_scope(
        self,
        scope: str = "all",
        *,
        mode: str | None = None,
        pending_only: bool = True,
        limit: int = 50,
    ) -> list[QuizRecord]:
        """Return quizzes filtered by player ownership scope ('all', 'main', 'opponent')."""
        query = """
            SELECT q.* FROM quizzes q
            LEFT JOIN move_analyses m ON m.id = q.source_move_id
            WHERE 1 = 1
        """
        params: list[object] = []
        if pending_only:
            query += """
              AND q.completed_at IS NULL
              AND (
                  q.puzzle_key IS NULL OR NOT EXISTS (
                      SELECT 1 FROM quizzes c
                      WHERE c.puzzle_key = q.puzzle_key AND c.completed_at IS NOT NULL
                  )
              )
              AND NOT EXISTS (
                  SELECT 1 FROM quiz_attempts a WHERE a.quiz_id = q.id AND a.correct = 1
              )
            """
        if mode is not None:
            query += " AND q.mode = ?"
            params.append(mode)
        if scope == "main":
            query += " AND m.is_main_player = 1"
        elif scope == "opponent":
            query += " AND m.id IS NOT NULL AND m.is_main_player = 0"
        query += " ORDER BY q.id DESC LIMIT ?"
        params.append(limit)
        with self.database.shared_read() as connection:
            rows = connection.execute(query, params).fetchall()
        return [QuizRecord(**dict(row)) for row in rows]

    def record_attempt(
        self,
        quiz_id: int,
        attempted_move: str,
        correct: bool,
        score: int,
        *,
        eval_loss: int = 0,
        classification: str | None = None,
        used_hint: bool = False,
    ) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO quiz_attempts(quiz_id, attempted_move, correct, score, eval_loss, classification, used_hint)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (quiz_id, attempted_move, int(correct), score, eval_loss, classification, int(used_hint)),
            )
            return int(cursor.lastrowid)

    def update_attempt_review(self, attempt_id: int, eval_loss: int, classification: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                UPDATE quiz_attempts
                SET eval_loss = ?, classification = ?
                WHERE id = ?
                """,
                (eval_loss, classification, attempt_id),
            )

    def history(self, limit: int = 100) -> list[QuizAttemptRecord]:
        with self.database.shared_read() as connection:
            rows = connection.execute(
                "SELECT * FROM quiz_attempts ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            QuizAttemptRecord(
                id=row["id"],
                quiz_id=row["quiz_id"],
                attempted_move=row["attempted_move"],
                correct=bool(row["correct"]),
                score=row["score"],
                created_at=row["created_at"],
                eval_loss=int(row["eval_loss"] or 0),
                classification=row["classification"],
                used_hint=bool(row["used_hint"]),
            )
            for row in rows
        ]

    def recurring_quiz_mistakes(self, min_attempts: int = 1) -> list[CategoryAttemptStats]:
        with self.database.shared_read() as connection:
            rows = connection.execute(
                """
                SELECT COALESCE(q.mistake_category, m.mistake_category, 'uncategorized') AS category,
                       COUNT(*) AS attempts,
                       SUM(CASE WHEN a.correct = 0 THEN 1 ELSE 0 END) AS mistakes,
                       SUM(CASE WHEN a.correct = 1 THEN 1 ELSE 0 END) AS correct
                FROM quiz_attempts a
                JOIN quizzes q ON q.id = a.quiz_id
                LEFT JOIN move_analyses m ON m.id = q.source_move_id
                GROUP BY COALESCE(q.mistake_category, m.mistake_category, 'uncategorized')
                HAVING COUNT(*) >= ?
                ORDER BY mistakes DESC, attempts DESC, category ASC
                """,
                (min_attempts,),
            ).fetchall()
        results: list[CategoryAttemptStats] = []
        for row in rows:
            attempts = int(row["attempts"])
            correct = int(row["correct"] or 0)
            mistakes = int(row["mistakes"] or 0)
            accuracy = round(correct * 100.0 / attempts, 1) if attempts else 0.0
            results.append(
                CategoryAttemptStats(
                    category=str(row["category"]),
                    attempts=attempts,
                    mistakes=mistakes,
                    correct=correct,
                    accuracy=accuracy,
                )
            )
        return results


class SettingsRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def set(self, key: str, value: object) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO settings(key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """,
                (key, json.dumps(value)),
            )

    def get(
        self,
        key: str,
        default: object = None,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> object:
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            row = db_connection.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return json.loads(row["value"]) if row is not None else default

    def get_int(self, key: str, default: int = 0) -> int:
        value = self.get(key, default)
        return int(value)

    def main_accounts(
        self, *, connection: sqlite3.Connection | None = None
    ) -> tuple[str, str]:
        lichess = str(
            self.get("player.lichess_username", "", connection=connection) or ""
        ).strip()
        chesscom = str(
            self.get("player.chesscom_username", "", connection=connection) or ""
        ).strip()
        return lichess, chesscom

    def main_account_names_lower(
        self, *, connection: sqlite3.Connection | None = None
    ) -> set[str]:
        lichess, chesscom = self.main_accounts(connection=connection)
        return {name.lower() for name in (lichess, chesscom) if name}


class ExplanationCache:
    def __init__(self, database: Database) -> None:
        self.database = database

    def set(self, cache_key: str, provider: str, model: str, response: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO explanation_cache(cache_key, provider, model, response, created_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(cache_key) DO UPDATE SET
                    provider = excluded.provider,
                    model = excluded.model,
                    response = excluded.response,
                    created_at = CURRENT_TIMESTAMP
                """,
                (cache_key, provider, model, response),
            )

    def get(self, cache_key: str) -> str | None:
        with self.database.shared_read() as connection:
            row = connection.execute(
                "SELECT response FROM explanation_cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
        return row["response"] if row is not None else None
