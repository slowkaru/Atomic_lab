from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any, Iterator, Mapping

from atomic_lab.importing.lichess import (
    LichessAPIError,
    LichessClient,
    LichessGameRecord,
    LichessPartialStreamError,
)
from atomic_lab.importing.lichess_importer_ownership import (
    lichess_importer_lock,
)
from atomic_lab.importing.lichess_staging import (
    ChunkFinalizationMetadata,
    DEFAULT_MAX_CHUNK_BYTES,
    DEFAULT_MAX_RECORD_COUNT,
    DurableCheckpoint,
    LichessChunkWriter,
    LichessStagingRecord,
    MANIFEST_FORMAT_VERSION,
    StagingError,
    _chunk_operation_lock,
    _read_seal,
    iter_partial_staging_records,
    iter_staging_records,
    parse_checkpoint,
    publish_chunk,
    recover_chunk,
    serialize_staging_record,
    staging_layout,
    verify_staging_chunk,
)
from atomic_lab.storage.repositories import (
    DEFAULT_LICHESS_CHUNK_SIZE,
    ImportRepository,
    LichessChunkClaim,
    LichessChunkRecord,
    LichessRunRecord,
)


_UNSET = object()
DEFAULT_CHECKPOINT_BATCH_SIZE = 100
LICHESS_STAGING_CLAIM_LEASE_SECONDS = 300


class LichessStagingImportError(RuntimeError):
    """The source stream could not be staged or reconciled safely."""


class LichessStagingReplayError(LichessStagingImportError):
    """The replayed source differs from its durable staging prefix."""


class LichessStagingStreamError(LichessStagingImportError):
    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class LichessStagingImportResult:
    run: LichessRunRecord
    chunks: tuple[LichessChunkRecord, ...]
    termination_reason: str
    stream_complete: bool
    observed_source_records: int
    claims: tuple[LichessChunkClaim, ...]


@dataclass
class _AppendState:
    chunk: LichessChunkRecord
    claim: LichessChunkClaim
    writer: LichessChunkWriter
    pending_records: int = 0
    local_sequence: int = 0


def _milliseconds(value: datetime | int | None, *, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a datetime, integer timestamp, or None")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"{name} must be non-negative")
        return value
    if not isinstance(value, datetime):
        raise ValueError(f"{name} must be a datetime, integer timestamp, or None")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp() * 1000)


def _export_identity(
    account: str,
    *,
    since: int | None,
    until: int,
    maximum: int | None,
) -> dict[str, Any]:
    return {
        "account": account,
        "since": since,
        "until": until,
        "sort": "dateDesc",
        "performance_type": "atomic",
        "pgn_in_json": True,
        "tags": True,
        "moves": True,
        "clocks": False,
        "evals": False,
        "ongoing": False,
        "finished": True,
        "user_maximum": maximum,
    }


def _durable_checkpoint(payload: dict[str, Any]) -> DurableCheckpoint:
    try:
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
        return parse_checkpoint(encoded)
    except (TypeError, ValueError, UnicodeEncodeError, StagingError) as exc:
        raise LichessStagingImportError(
            "Persistent chunk metadata contains an invalid durable checkpoint"
        ) from exc


def _source_record(game: LichessGameRecord) -> tuple[LichessStagingRecord, str]:
    record = LichessStagingRecord(
        id=game.game_id,
        createdAt=game.created_at,
        pgn=game.pgn,
    )
    fingerprint = hashlib.sha256(serialize_staging_record(record)).hexdigest()
    return record, fingerprint


def _same_source_record(
    left: LichessStagingRecord,
    left_fingerprint: str,
    right: LichessStagingRecord,
    right_fingerprint: str,
) -> bool:
    return (
        left.id == right.id
        and left.createdAt == right.createdAt
        and left.pgn == right.pgn
        and left_fingerprint == right_fingerprint
    )


def _chunk_limit(chunk: LichessChunkRecord) -> int:
    if chunk.total_games is None:
        return chunk.chunk_target_size
    return min(
        chunk.chunk_target_size,
        max(0, chunk.total_games - (chunk.sequence - 1) * chunk.chunk_target_size),
    )


def _iter_durable_prefix(
    staging_root: str | os.PathLike[str],
    run_id: str,
    chunks: list[LichessChunkRecord],
) -> Iterator[tuple[int, int, LichessStagingRecord]]:
    for chunk in chunks:
        if chunk.staging_checkpoint is None:
            continue
        checkpoint = _durable_checkpoint(chunk.staging_checkpoint)
        layout = staging_layout(staging_root, run_id, chunk.sequence)
        records = (
            iter_staging_records(layout)
            if chunk.finalization is not None
            else iter_partial_staging_records(layout, checkpoint)
        )
        for local_sequence, record in enumerate(records, start=1):
            yield chunk.sequence, local_sequence, record


def _claim_chunk(
    repository: ImportRepository,
    chunk: LichessChunkRecord,
) -> LichessChunkClaim:
    claim = repository.claim_lichess_chunk(
        chunk.job.id,
        lease_seconds=LICHESS_STAGING_CLAIM_LEASE_SECONDS,
    )
    if claim is None:
        raise LichessStagingImportError(
            f"Lichess chunk {chunk.sequence} is already owned or not claimable"
        )
    return claim


def _checkpoint_identity(checkpoint: DurableCheckpoint) -> dict[str, Any]:
    return json.loads(checkpoint.to_payload().decode("utf-8"))


def _has_artifact(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _seal_metadata_matches_checkpoint(
    metadata: ChunkFinalizationMetadata,
    checkpoint: DurableCheckpoint,
    expected_count: int,
    first_id: str | None,
    last_id: str | None,
) -> bool:
    return (
        metadata.run_uuid == checkpoint.run_uuid
        and metadata.chunk_sequence == checkpoint.chunk_sequence
        and metadata.record_count == expected_count == checkpoint.record_count
        and metadata.payload_byte_length == checkpoint.byte_offset
        and metadata.sha256 == checkpoint.prefix_sha256
        and metadata.first_id == first_id
        and metadata.last_id == last_id
    )


def _read_and_verify_partial_seal(
    layout: Any,
    checkpoint: DurableCheckpoint,
    expected_count: int,
) -> tuple[ChunkFinalizationMetadata, str]:
    first_id = None
    last_id = None
    record_count = 0
    with _chunk_operation_lock(layout):
        metadata = _read_seal(layout)
        seal_bytes = layout.seal_path.read_bytes()
        for record in iter_partial_staging_records(layout, checkpoint):
            if first_id is None:
                first_id = record.id
            last_id = record.id
            record_count += 1
    if record_count != expected_count or not _seal_metadata_matches_checkpoint(
        metadata,
        checkpoint,
        expected_count,
        first_id,
        last_id,
    ):
        raise LichessStagingImportError(
            "Durable seal does not match the closed chunk checkpoint and records"
        )
    return metadata, hashlib.sha256(seal_bytes).hexdigest()


def _finalization_intent(
    checkpoint: DurableCheckpoint,
    metadata: ChunkFinalizationMetadata,
    seal_sha256: str,
) -> dict[str, Any]:
    return {
        "state": "intent",
        "checkpoint_identity": _checkpoint_identity(checkpoint),
        "seal_identity": {
            "run_uuid": metadata.run_uuid,
            "chunk_sequence": metadata.chunk_sequence,
            "sha256": seal_sha256,
        },
        "payload_sha256": metadata.sha256,
        "manifest_identity": {
            "run_uuid": metadata.run_uuid,
            "chunk_sequence": metadata.chunk_sequence,
            "format_version": MANIFEST_FORMAT_VERSION,
            "payload_sha256": metadata.sha256,
        },
        "manifest_sha256": None,
        "verified_record_count": None,
    }


def _verify_published_finalization(
    chunk: LichessChunkRecord,
    checkpoint: DurableCheckpoint,
    finalization: dict[str, Any],
    staging_root: str | os.PathLike[str],
) -> dict[str, Any]:
    layout = staging_layout(staging_root, chunk.run_id, chunk.sequence)
    if _has_artifact(layout.seal_path):
        verified = recover_chunk(layout)
    else:
        with _chunk_operation_lock(layout):
            verified = verify_staging_chunk(layout)
    manifest = verified.manifest
    manifest_sha256 = hashlib.sha256(manifest.to_payload()).hexdigest()
    if (
        manifest.run_uuid != chunk.run_id
        or manifest.chunk_sequence != chunk.sequence
        or manifest.record_count != chunk.input_games
        or manifest.record_count != checkpoint.record_count
        or manifest.sha256 != checkpoint.prefix_sha256
        or manifest.payload_byte_length != checkpoint.byte_offset
        or manifest.run_uuid != finalization["manifest_identity"]["run_uuid"]
        or manifest.chunk_sequence
        != finalization["manifest_identity"]["chunk_sequence"]
        or manifest.manifest_format_version
        != finalization["manifest_identity"]["format_version"]
        or manifest.sha256
        != finalization["manifest_identity"]["payload_sha256"]
        or finalization["payload_sha256"] != checkpoint.prefix_sha256
        or (
            finalization["state"] == "verified"
            and (
                finalization["manifest_sha256"] != manifest_sha256
                or finalization["verified_record_count"] != manifest.record_count
            )
        )
    ):
        raise LichessStagingImportError(
            "Published staging artifacts disagree with persisted finalization intent"
        )
    verified_state = dict(finalization)
    verified_state["state"] = "verified"
    verified_state["manifest_sha256"] = manifest_sha256
    verified_state["verified_record_count"] = manifest.record_count
    return verified_state


def _ensure_finalization_intent(
    claim: LichessChunkClaim,
    chunk: LichessChunkRecord,
    staging_root: str | os.PathLike[str],
) -> tuple[LichessChunkRecord, ChunkFinalizationMetadata, bool]:
    claim.renew(lease_seconds=300)
    if (
        not chunk.input_closed
        or chunk.input_games is None
        or chunk.input_games <= 0
        or chunk.progress["ndjson_received"] != chunk.input_games
        or chunk.progress["staged"] != chunk.input_games
        or chunk.staging_checkpoint is None
    ):
        raise LichessStagingImportError(
            "Only non-empty chunks with closed, durable, matching input can be finalized"
        )
    checkpoint = _durable_checkpoint(chunk.staging_checkpoint)
    if checkpoint.record_count != chunk.input_games:
        raise LichessStagingImportError(
            "Closed chunk count does not match its durable checkpoint"
        )
    layout = staging_layout(staging_root, chunk.run_id, chunk.sequence)
    has_seal = _has_artifact(layout.seal_path)
    has_payload = _has_artifact(layout.payload_path)
    has_manifest = _has_artifact(layout.manifest_path)

    if chunk.finalization is not None:
        finalization = chunk.finalization
        if finalization["checkpoint_identity"] != _checkpoint_identity(checkpoint):
            raise LichessStagingImportError(
                "Persisted finalization is bound to another durable checkpoint"
            )
        if has_seal:
            with _chunk_operation_lock(layout):
                metadata = _read_seal(layout)
                seal_sha256 = hashlib.sha256(
                    layout.seal_path.read_bytes()
                ).hexdigest()
            if _has_artifact(layout.partial_path):
                metadata, partial_seal_sha256 = _read_and_verify_partial_seal(
                    layout, checkpoint, chunk.input_games
                )
                if partial_seal_sha256 != seal_sha256:
                    raise LichessStagingImportError(
                        "Durable seal changed while reconciling its partial payload"
                    )
            elif not has_payload:
                raise LichessStagingImportError(
                    "Persisted seal has neither its partial nor published payload"
                )
            if (
                finalization["seal_identity"]["sha256"] != seal_sha256
                or metadata.sha256 != finalization["payload_sha256"]
                or not _seal_metadata_matches_checkpoint(
                    metadata,
                    checkpoint,
                    chunk.input_games,
                    metadata.first_id,
                    metadata.last_id,
                )
            ):
                raise LichessStagingImportError(
                    "Durable seal conflicts with persisted finalization intent"
                )
            return chunk, metadata, False
        if not (has_payload and has_manifest):
            raise LichessStagingImportError(
                "Finalization intent has neither its seal nor a fully published chunk"
            )
        return chunk, ChunkFinalizationMetadata(
            run_uuid=checkpoint.run_uuid,
            chunk_sequence=checkpoint.chunk_sequence,
            record_count=checkpoint.record_count,
            payload_byte_length=checkpoint.byte_offset,
            sha256=checkpoint.prefix_sha256,
            first_id=None,
            last_id=None,
        ), False

    created_seal = False
    if has_seal:
        if has_payload or has_manifest or not _has_artifact(layout.partial_path):
            raise LichessStagingImportError(
                "Unexpected publication artifacts exist before finalization intent"
            )
        metadata, seal_sha256 = _read_and_verify_partial_seal(
            layout, checkpoint, chunk.input_games
        )
    else:
        if has_payload or has_manifest:
            raise LichessStagingImportError(
                "Published artifacts exist without persisted finalization intent"
            )
        writer = LichessChunkWriter.resume(
            staging_root,
            chunk.run_id,
            chunk.sequence,
            checkpoint,
            max_record_count=min(
                DEFAULT_MAX_RECORD_COUNT, chunk.chunk_target_size
            ),
            max_chunk_bytes=DEFAULT_MAX_CHUNK_BYTES,
        )
        try:
            final_checkpoint = writer.flush_checkpoint()
        finally:
            writer.close()
        if final_checkpoint != checkpoint:
            raise LichessStagingImportError(
                "Final payload checkpoint differs from the persisted durable prefix"
            )
        chunk = claim.record_progress(staging_checkpoint=final_checkpoint)

        writer = LichessChunkWriter.resume(
            staging_root,
            chunk.run_id,
            chunk.sequence,
            final_checkpoint,
            max_record_count=min(
                DEFAULT_MAX_RECORD_COUNT, chunk.chunk_target_size
            ),
            max_chunk_bytes=DEFAULT_MAX_CHUNK_BYTES,
        )
        try:
            metadata = writer.prepare_seal()
        except Exception:
            writer.abort()
            raise
        else:
            writer.close()
        created_seal = True
        metadata, seal_sha256 = _read_and_verify_partial_seal(
            layout, final_checkpoint, chunk.input_games
        )

    if not _seal_metadata_matches_checkpoint(
        metadata,
        checkpoint,
        chunk.input_games,
        metadata.first_id,
        metadata.last_id,
    ):
        raise LichessStagingImportError(
            "Prepared seal does not match the final durable checkpoint"
        )
    intent = _finalization_intent(checkpoint, metadata, seal_sha256)
    chunk = claim.record_finalization(intent)
    return chunk, metadata, created_seal


def _recover_finalization(
    repository: ImportRepository,
    claim: LichessChunkClaim,
    chunk: LichessChunkRecord,
    staging_root: str | os.PathLike[str],
) -> LichessChunkRecord:
    chunk, metadata, created_seal = _ensure_finalization_intent(
        claim,
        chunk,
        staging_root,
    )
    checkpoint = _durable_checkpoint(chunk.staging_checkpoint)
    layout = staging_layout(staging_root, chunk.run_id, chunk.sequence)
    if chunk.finalization is None:
        raise LichessStagingImportError(
            "Finalization intent was not persisted before publication"
        )
    if chunk.finalization["state"] == "intent":
        if created_seal:
            claim.renew(lease_seconds=300)
            publish_chunk(layout, metadata)
        elif _has_artifact(layout.seal_path) or (
            _has_artifact(layout.payload_path)
            and _has_artifact(layout.manifest_path)
        ):
            claim.renew(lease_seconds=300)
            recover_chunk(layout)
        else:
            claim.renew(lease_seconds=300)
            publish_chunk(layout, metadata)
        verified_state = _verify_published_finalization(
            chunk,
            checkpoint,
            chunk.finalization,
            staging_root,
        )
        chunk = claim.record_finalization(verified_state)
    else:
        verified_state = _verify_published_finalization(
            chunk,
            checkpoint,
            chunk.finalization,
            staging_root,
        )
        if verified_state != chunk.finalization:
            raise LichessStagingImportError(
                "Verified staging finalization changed during recovery"
            )
    if chunk.finalization["state"] != "verified":
        raise LichessStagingImportError(
            "Staging finalization did not reach verified state"
        )
    return chunk


def _finalize_closed_chunks(
    repository: ImportRepository,
    staging_root: str | os.PathLike[str],
    run_id: str,
    claims_by_sequence: dict[int, LichessChunkClaim],
    active_claims: list[LichessChunkClaim] | None = None,
) -> None:
    for chunk in repository.list_lichess_chunks(run_id):
        if not chunk.input_closed or chunk.status == "completed":
            continue
        claim = claims_by_sequence.get(chunk.sequence)
        if claim is None:
            raise LichessStagingImportError(
                f"Closed Lichess chunk {chunk.sequence} has no active claim"
            )
        try:
            claim.renew(
                lease_seconds=LICHESS_STAGING_CLAIM_LEASE_SECONDS
            )
        except ValueError as exc:
            if "stale, expired" not in str(exc):
                raise
            claim._release_lock()
            replacement = _claim_chunk(repository, chunk)
            claims_by_sequence[chunk.sequence] = replacement
            if active_claims is not None:
                for index, active_claim in enumerate(active_claims):
                    if active_claim is claim:
                        active_claims[index] = replacement
                        break
            claim = replacement
            claim.renew(
                lease_seconds=LICHESS_STAGING_CLAIM_LEASE_SECONDS
            )
        finalized = _recover_finalization(
            repository,
            claim,
            chunk,
            staging_root,
        )
        if finalized.status not in {"staged", "importing"}:
            claim.transition("staged")


def _claim_and_verify_existing_chunks(
    repository: ImportRepository,
    staging_root: str | os.PathLike[str],
    run_id: str,
    chunks: list[LichessChunkRecord],
) -> tuple[dict[int, LichessChunkClaim], int]:
    claims: dict[int, LichessChunkClaim] = {}
    durable_record_count = 0
    if [chunk.sequence for chunk in chunks] != list(
        range(1, len(chunks) + 1)
    ):
        raise LichessStagingImportError(
            f"Run {run_id} has a missing or non-sequential chunk"
        )

    try:
        for chunk in chunks:
            if chunk.staging_reconciliation == "legacy_unreconciled":
                raise LichessStagingImportError(
                    f"Legacy chunk {chunk.sequence} has no provable durable staging checkpoint; "
                    "start a new import run"
                )
            checkpoint_payload = chunk.staging_checkpoint
            if checkpoint_payload is None:
                if (
                    chunk.progress["ndjson_received"] != 0
                    or chunk.progress["staged"] != 0
                ):
                    raise LichessStagingImportError(
                        f"Chunk {chunk.sequence} has progress without a durable checkpoint"
                    )
                if chunk.status == "completed":
                    raise LichessStagingImportError(
                        f"Completed chunk {chunk.sequence} has no durable checkpoint"
                    )
                claim = _claim_chunk(repository, chunk)
                claims[chunk.sequence] = claim
                layout = staging_layout(staging_root, run_id, chunk.sequence)
                if layout.partial_path.exists() or layout.partial_path.is_symlink():
                    raise StagingError(
                        f"Uncheckpointed partial payload cannot be reconciled: {layout.partial_path}"
                    )
                continue

            checkpoint = _durable_checkpoint(checkpoint_payload)
            if (
                checkpoint.record_count != chunk.progress["ndjson_received"]
                or checkpoint.record_count != chunk.progress["staged"]
            ):
                raise LichessStagingImportError(
                    f"Chunk {chunk.sequence} checkpoint does not match persisted progress"
                )
            layout = staging_layout(staging_root, run_id, chunk.sequence)
            if chunk.status == "completed":
                if (
                    not chunk.input_closed
                    or chunk.input_games is None
                    or chunk.input_games != checkpoint.record_count
                    or chunk.finalization is None
                    or chunk.finalization["state"] != "verified"
                ):
                    raise LichessStagingImportError(
                        f"Completed chunk {chunk.sequence} lacks verified closed staging metadata"
                    )
                verified_state = _verify_published_finalization(
                    chunk,
                    checkpoint,
                    chunk.finalization,
                    staging_root,
                )
                if verified_state != chunk.finalization:
                    raise LichessStagingImportError(
                        f"Completed chunk {chunk.sequence} finalization changed during verification"
                    )
                durable_record_count += checkpoint.record_count
                continue
            claim = _claim_chunk(repository, chunk)
            claims[chunk.sequence] = claim
            if (
                chunk.finalization is not None
                or _has_artifact(layout.seal_path)
                or _has_artifact(layout.payload_path)
                or _has_artifact(layout.manifest_path)
            ):
                if not chunk.input_closed:
                    raise LichessStagingImportError(
                        f"Chunk {chunk.sequence} has finalization artifacts before input was closed"
                    )
                _recover_finalization(repository, claim, chunk, staging_root)
                durable_record_count += checkpoint.record_count
                continue
            writer = LichessChunkWriter.resume(
                staging_root,
                run_id,
                chunk.sequence,
                checkpoint,
                max_record_count=min(
                    DEFAULT_MAX_RECORD_COUNT, chunk.chunk_target_size
                ),
                max_chunk_bytes=DEFAULT_MAX_CHUNK_BYTES,
            )
            writer.close()
            durable_record_count += checkpoint.record_count
    except Exception as exc:
        for claim in claims.values():
            if not claim._released:
                claim.transition("failed", error=str(exc))
        raise
    return claims, durable_record_count


def _failure_cleanup(
    writer: LichessChunkWriter | None,
    claims: list[LichessChunkClaim],
    *,
    status: str,
    error: str,
    preserve_staged: bool = False,
) -> None:
    if writer is not None:
        writer.abort()
    for claim in claims:
        if claim._released:
            continue
        current = claim.repository.get_lichess_chunk(claim.job_id)
        if current is not None and current.status == "staged":
            claim.status = "staged"
            if not preserve_staged:
                claim._release_lock()
            continue
        try:
            claim.transition(status, error=error)
        except ValueError as exc:
            if "stale, expired" not in str(exc):
                raise
            claim._release_lock()


def _stage_lichess_run_locked(
    repository: ImportRepository,
    client: LichessClient,
    staging_root: str | os.PathLike[str],
    account: str,
    *,
    run_id: str | None = None,
    since: datetime | int | None | object = _UNSET,
    until: datetime | int | None | object = _UNSET,
    max_games: int | None | object = _UNSET,
    chunk_target_size: int | object = _UNSET,
    checkpoint_batch_size: int = DEFAULT_CHECKPOINT_BATCH_SIZE,
    cancel_event: Event | None = None,
) -> LichessStagingImportResult:
    """Stream and durably stage one frozen Lichess export without importing games.

    Claims remain owned in the successful result for Stage 3-B to continue the
    existing chunk lifecycle. On cancellation and controlled failures, claims
    transition through the repository's existing recovery states.
    """
    normalized_account = account.strip()
    if not normalized_account:
        raise ValueError("Lichess account cannot be empty")
    if type(checkpoint_batch_size) is not int or checkpoint_batch_size < 1:
        raise ValueError("checkpoint_batch_size must be a positive integer")
    if chunk_target_size is not _UNSET and (
        type(chunk_target_size) is not int
        or chunk_target_size < 1
        or chunk_target_size > DEFAULT_MAX_RECORD_COUNT
    ):
        raise ValueError(
            f"chunk_target_size must be between 1 and {DEFAULT_MAX_RECORD_COUNT}"
        )
    if max_games is not _UNSET and max_games is not None and (
        type(max_games) is not int or max_games < 1
    ):
        raise ValueError("max_games must be a positive integer or None")

    if run_id is not None:
        try:
            normalized_run_id = str(uuid.UUID(run_id))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("run_id must be a UUID") from exc
    else:
        normalized_run_id = str(uuid.uuid4())

    existing_run = (
        repository.get_lichess_run(normalized_run_id)
        if run_id is not None
        else None
    )
    if existing_run is None:
        requested_since = (
            None if since is _UNSET else _milliseconds(since, name="since")
        )
        requested_until = (
            None if until is _UNSET else _milliseconds(until, name="until")
        )
        effective_until = (
            int(time.time() * 1000) if requested_until is None else requested_until
        )
        requested_maximum = None if max_games is _UNSET else max_games
        requested_chunk_target = (
            DEFAULT_LICHESS_CHUNK_SIZE
            if chunk_target_size is _UNSET
            else chunk_target_size
        )
        identity = _export_identity(
            normalized_account,
            since=requested_since,
            until=effective_until,
            maximum=requested_maximum,
        )
        run = repository.create_lichess_run(
            normalized_account,
            export_identity=identity,
            total_games=None,
            chunk_target_size=requested_chunk_target,
            run_id=normalized_run_id,
        )
    else:
        if existing_run.legacy_unreconciled or existing_run.export_identity is None:
            raise LichessStagingImportError(
                "Legacy Lichess run has no exact frozen export identity; start a new import run"
            )
        identity = existing_run.export_identity
        if normalized_account != identity["account"]:
            raise ValueError("run_id already exists with a different Lichess account")
        if since is not _UNSET and _milliseconds(since, name="since") != identity["since"]:
            raise ValueError("run_id already exists with a different Lichess since filter")
        if until is not _UNSET and until is not None:
            if _milliseconds(until, name="until") != identity["until"]:
                raise ValueError("run_id already exists with a different Lichess until filter")
        if max_games is not _UNSET and max_games != identity["user_maximum"]:
            raise ValueError("run_id already exists with a different user maximum")
        if (
            chunk_target_size is not _UNSET
            and chunk_target_size != existing_run.chunk_target_size
        ):
            raise ValueError("run_id already exists with a different chunk target size")
        if existing_run.chunk_target_size > DEFAULT_MAX_RECORD_COUNT:
            raise ValueError(
                f"Existing chunk target exceeds {DEFAULT_MAX_RECORD_COUNT} staging records"
            )
        run = existing_run

    run = repository.begin_lichess_stream(run.run_id)
    chunks = repository.list_lichess_chunks(run.run_id)
    claims_by_sequence: dict[int, LichessChunkClaim] = {}
    claims: list[LichessChunkClaim] = []
    writer: LichessChunkWriter | None = None
    append_state: _AppendState | None = None
    source_iterator = None
    was_complete = run.stream_complete

    try:
        claims_by_sequence, durable_count = _claim_and_verify_existing_chunks(
            repository,
            staging_root,
            run.run_id,
            chunks,
        )
        claims.extend(claims_by_sequence.values())
        chunks = repository.list_lichess_chunks(run.run_id)
        if run.observed_source_records != durable_count:
            raise LichessStagingImportError(
                "Run observed count does not match the durable chunk prefixes"
            )
        observed_source_records = 0
        source_records_seen = 0
        durable_prefix = _iter_durable_prefix(staging_root, run.run_id, chunks)
        next_expected = next(durable_prefix, None)
        replayed_count = 0
        expected_by_sequence = {chunk.sequence: chunk for chunk in chunks}

        def renew_active_claims() -> None:
            for sequence, claim in list(claims_by_sequence.items()):
                try:
                    claim.renew(
                        lease_seconds=LICHESS_STAGING_CLAIM_LEASE_SECONDS
                    )
                except ValueError as exc:
                    if "stale, expired" not in str(exc):
                        raise
                    chunk = repository.get_lichess_chunk(claim.job_id)
                    if chunk is None:
                        raise LichessStagingImportError(
                            f"Lichess chunk {sequence} disappeared while renewing its claim"
                        ) from exc
                    claim._release_lock()
                    replacement = _claim_chunk(repository, chunk)
                    claims_by_sequence[sequence] = replacement
                    for index, active_claim in enumerate(claims):
                        if active_claim is claim:
                            claims[index] = replacement
                            break

        source_iterator = client.iter_user_games(
            identity["account"],
            since=identity["since"],
            until=identity["until"],
            max_games=identity["user_maximum"],
            cancel_event=cancel_event,
        )

        def persist_batch(state: _AppendState) -> None:
            if state.pending_records == 0:
                return
            renew_active_claims()
            active_claim = claims_by_sequence.get(state.chunk.sequence)
            if active_claim is None:
                raise LichessStagingImportError(
                    f"Chunk {state.chunk.sequence} lost its active claim"
                )
            state.claim = active_claim
            durable_checkpoint = state.writer.flush_checkpoint()
            updated = state.claim.record_progress(
                discovered=state.pending_records,
                ndjson_received=state.pending_records,
                staged=state.pending_records,
                staging_checkpoint=durable_checkpoint,
                observed_source_records=source_records_seen,
            )
            state.chunk = updated
            state.pending_records = 0

        def open_append_state() -> _AppendState:
            if append_state is not None:
                return append_state
            if chunks:
                last_chunk = repository.get_lichess_chunk(chunks[-1].job.id)
                if last_chunk is None:
                    raise LichessStagingImportError("Final Lichess chunk disappeared")
                last_claim = claims_by_sequence.get(last_chunk.sequence)
                if last_claim is None:
                    raise LichessStagingImportError(
                        f"Final Lichess chunk {last_chunk.sequence} is not claimed"
                    )
                checkpoint_payload = last_chunk.staging_checkpoint
                if (
                    not last_chunk.input_closed
                    and checkpoint_payload is not None
                    and _durable_checkpoint(checkpoint_payload).record_count
                    < _chunk_limit(last_chunk)
                ):
                    writer = LichessChunkWriter.resume(
                        staging_root,
                        run.run_id,
                        last_chunk.sequence,
                        _durable_checkpoint(checkpoint_payload),
                        max_record_count=min(
                            DEFAULT_MAX_RECORD_COUNT,
                            last_chunk.chunk_target_size,
                        ),
                        max_chunk_bytes=DEFAULT_MAX_CHUNK_BYTES,
                    )
                    return _AppendState(
                        chunk=last_chunk,
                        claim=last_claim,
                        writer=writer,
                        local_sequence=writer.record_count,
                    )
                if (
                    not last_chunk.input_closed
                    and checkpoint_payload is None
                    and last_chunk.staging_reconciliation == "uninitialized"
                ):
                    layout = staging_layout(staging_root, run.run_id, last_chunk.sequence)
                    if layout.partial_path.exists() or layout.partial_path.is_symlink():
                        raise StagingError(
                            "Uncheckpointed partial payload cannot be resumed"
                        )
                    writer = LichessChunkWriter(
                        staging_root,
                        run.run_id,
                        last_chunk.sequence,
                        max_record_count=min(
                            DEFAULT_MAX_RECORD_COUNT,
                            last_chunk.chunk_target_size,
                        ),
                        max_chunk_bytes=DEFAULT_MAX_CHUNK_BYTES,
                    )
                    try:
                        empty_checkpoint = writer.flush_checkpoint()
                        last_claim.record_progress(
                            staging_checkpoint=empty_checkpoint,
                            observed_source_records=source_records_seen,
                        )
                    except Exception:
                        writer.abort()
                        raise
                    updated_chunk = repository.get_lichess_chunk(last_chunk.job.id)
                    if updated_chunk is None:
                        writer.abort()
                        raise LichessStagingImportError(
                            "Final Lichess chunk disappeared after checkpoint initialization"
                        )
                    return _AppendState(
                        chunk=updated_chunk,
                        claim=last_claim,
                        writer=writer,
                    )

            next_chunk = repository.create_lichess_chunk(run.run_id)
            if next_chunk is None:
                raise LichessStagingImportError(
                    "No further Lichess chunks are available for this run"
                )
            next_claim = _claim_chunk(repository, next_chunk)
            claims_by_sequence[next_chunk.sequence] = next_claim
            claims.append(next_claim)
            next_writer = LichessChunkWriter(
                staging_root,
                run.run_id,
                next_chunk.sequence,
                max_record_count=min(
                    DEFAULT_MAX_RECORD_COUNT,
                    next_chunk.chunk_target_size,
                ),
                max_chunk_bytes=DEFAULT_MAX_CHUNK_BYTES,
            )
            try:
                empty_checkpoint = next_writer.flush_checkpoint()
                next_chunk = next_claim.record_progress(
                    staging_checkpoint=empty_checkpoint,
                    observed_source_records=source_records_seen,
                )
            except Exception:
                next_writer.abort()
                raise
            return _AppendState(
                chunk=next_chunk,
                claim=next_claim,
                writer=next_writer,
            )

        replay_since_renew = 0
        for game in source_iterator:
            if cancel_event is not None and cancel_event.is_set():
                break
            source_records_seen += 1
            observed_source_records = source_records_seen
            if (
                identity["user_maximum"] is not None
                and source_records_seen > identity["user_maximum"]
            ):
                raise LichessStagingReplayError(
                    "Lichess stream exceeded its frozen user maximum"
                )
            record, fingerprint = _source_record(game)
            if next_expected is not None:
                chunk_sequence, local_sequence, staged_record = next_expected
                staged_fingerprint = hashlib.sha256(
                    serialize_staging_record(staged_record)
                ).hexdigest()
                if not _same_source_record(
                    staged_record,
                    staged_fingerprint,
                    record,
                    fingerprint,
                ):
                    raise LichessStagingReplayError(
                        "Lichess replay diverged at durable record "
                        f"{local_sequence} in chunk {chunk_sequence}"
                    )
                replayed_count += 1
                replay_since_renew += 1
                if replay_since_renew >= 1000:
                    renew_active_claims()
                    replay_since_renew = 0
                chunk = expected_by_sequence[chunk_sequence]
                if (
                    local_sequence == _chunk_limit(chunk)
                    and not chunk.input_closed
                ):
                    claim = claims_by_sequence[chunk_sequence]
                    claim.close_input(expected_games=local_sequence)
                    expected_by_sequence[chunk_sequence] = repository.get_lichess_chunk(
                        chunk.job.id
                    )
                next_expected = next(durable_prefix, None)
                continue

            if was_complete:
                raise LichessStagingReplayError(
                    "Lichess source produced additional records beyond its verified exhaustion boundary"
                )
            if (
                identity["user_maximum"] is not None
                and source_records_seen > identity["user_maximum"]
            ):
                raise LichessStagingReplayError(
                    "Lichess source produced records beyond the frozen user maximum"
                )
            if append_state is None:
                append_state = open_append_state()
                writer = append_state.writer
            append_state.local_sequence += 1
            append_state.writer.write_record(record)
            append_state.pending_records += 1
            limit = _chunk_limit(append_state.chunk)
            if (
                append_state.pending_records >= checkpoint_batch_size
                or append_state.writer.record_count >= limit
            ):
                persist_batch(append_state)
            if append_state.writer.record_count >= limit:
                if not append_state.chunk.input_closed:
                    append_state.claim.close_input(expected_games=limit)
                append_state.writer.close()
                append_state = None
                writer = None

        cancelled = cancel_event is not None and cancel_event.is_set()
        if not cancelled and replayed_count != durable_count:
            raise LichessStagingReplayError(
                "Lichess source ended before the durable staged prefix was replayed"
            )
        if append_state is not None:
            if cancelled:
                persist_batch(append_state)
            elif append_state.pending_records:
                persist_batch(append_state)
            append_state.writer.close()
            writer = None
            append_state = None

        if cancelled:
            _finalize_closed_chunks(
                repository,
                staging_root,
                run.run_id,
                claims_by_sequence,
                claims,
            )
            if not was_complete:
                repository.record_lichess_stream_termination(
                    run.run_id, "cancelled"
                )
            _failure_cleanup(
                None,
                claims,
                status="paused",
                error="Lichess staging was cancelled",
                preserve_staged=True,
            )
            termination_reason = (
                "stream_exhausted" if was_complete else "cancelled"
            )
        else:
            if identity["user_maximum"] is not None and (
                observed_source_records == identity["user_maximum"]
            ):
                termination_reason = "user_maximum_reached"
            else:
                termination_reason = "stream_exhausted"

            final_chunks = repository.list_lichess_chunks(run.run_id)
            if final_chunks:
                last_chunk = final_chunks[-1]
                if (
                    last_chunk is not None
                    and not last_chunk.input_closed
                    and last_chunk.sequence in claims_by_sequence
                ):
                    expected_games = last_chunk.progress["ndjson_received"]
                    claims_by_sequence[last_chunk.sequence].close_input(
                        expected_games=expected_games
                    )
            if termination_reason == "stream_exhausted":
                repository.set_lichess_run_total(
                    run.run_id,
                    observed_source_records,
                )
            _finalize_closed_chunks(
                repository,
                staging_root,
                run.run_id,
                claims_by_sequence,
                claims,
            )
            repository.record_lichess_stream_termination(
                run.run_id,
                termination_reason,
            )

        final_run = repository.get_lichess_run(run.run_id)
        if final_run is None:
            raise LichessStagingImportError("Lichess run disappeared after staging")
        return LichessStagingImportResult(
            run=final_run,
            chunks=tuple(repository.list_lichess_chunks(run.run_id)),
            termination_reason=termination_reason,
            stream_complete=final_run.stream_complete,
            observed_source_records=final_run.observed_source_records or 0,
            claims=tuple(claims),
        )
    except LichessPartialStreamError as exc:
        _failure_cleanup(
            writer,
            claims,
            status="paused" if exc.retryable else "failed",
            error=str(exc),
        )
        if not was_complete:
            repository.record_lichess_stream_termination(run.run_id, "failed")
        raise LichessStagingStreamError(
            str(exc),
            retryable=exc.retryable,
        ) from exc
    except LichessAPIError as exc:
        _failure_cleanup(writer, claims, status="failed", error=str(exc))
        if not was_complete:
            repository.record_lichess_stream_termination(run.run_id, "failed")
        raise LichessStagingStreamError(str(exc), retryable=False) from exc
    except KeyboardInterrupt:
        _failure_cleanup(
            writer,
            claims,
            status="interrupted",
            error="Lichess staging was interrupted",
        )
        if not was_complete:
            repository.record_lichess_stream_termination(run.run_id, "interrupted")
        raise
    except Exception as exc:
        _failure_cleanup(writer, claims, status="failed", error=str(exc))
        if not was_complete:
            repository.record_lichess_stream_termination(run.run_id, "failed")
        raise
    finally:
        if source_iterator is not None:
            close = getattr(source_iterator, "close", None)
            if callable(close):
                close()


def stage_lichess_run(
    repository: ImportRepository,
    client: LichessClient,
    staging_root: str | os.PathLike[str],
    account: str,
    *,
    run_id: str | None = None,
    since: datetime | int | None | object = _UNSET,
    until: datetime | int | None | object = _UNSET,
    max_games: int | None | object = _UNSET,
    chunk_target_size: int | object = _UNSET,
    checkpoint_batch_size: int = DEFAULT_CHECKPOINT_BATCH_SIZE,
    cancel_event: Event | None = None,
    importer_lock_timeout: float = 0.0,
) -> LichessStagingImportResult:
    """Stage under importer ownership and return claims to this owner thread.

    Callers that stop after staging must release returned claims on this thread;
    :func:`stage_and_import_lichess_run` keeps ownership through both phases.
    """
    lock = lichess_importer_lock(repository.database)
    with lock.hold(importer_lock_timeout):
        return _stage_lichess_run_locked(
            repository,
            client,
            staging_root,
            account,
            run_id=run_id,
            since=since,
            until=until,
            max_games=max_games,
            chunk_target_size=chunk_target_size,
            checkpoint_batch_size=checkpoint_batch_size,
            cancel_event=cancel_event,
        )


__all__ = [
    "DEFAULT_CHECKPOINT_BATCH_SIZE",
    "LichessStagingImportError",
    "LichessStagingImportResult",
    "LichessStagingReplayError",
    "LichessStagingStreamError",
    "stage_lichess_run",
]
