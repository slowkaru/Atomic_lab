from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

from atomic_lab.importing.lichess_importer_ownership import (
    lichess_importer_lock,
)
from atomic_lab.importing.lichess_staging import (
    PAYLOAD_FORMAT_VERSION,
    DurableCheckpoint,
    LichessStagingRecord,
    StagingError,
    iter_staging_records,
    parse_checkpoint,
    serialize_staging_record,
    staging_layout,
    verify_staging_chunk,
)
from atomic_lab.importing.pgn_importer import (
    prepare_pgn_text,
    store_prepared_pgn,
)
from atomic_lab.storage.repositories import (
    ImportRepository,
    LichessChunkClaim,
    LichessChunkRecord,
    LichessRunRecord,
)


class LichessImportWorkerError(RuntimeError):
    """A verified Lichess chunk could not be imported safely."""


@dataclass(frozen=True)
class LichessImportWorkerResult:
    run: LichessRunRecord
    chunks: tuple[LichessChunkRecord, ...]
    cancelled: bool
    completed_run: bool
    records_processed: int


def _checkpoint(chunk: LichessChunkRecord) -> DurableCheckpoint:
    if chunk.staging_checkpoint is None:
        raise LichessImportWorkerError(
            f"Lichess chunk {chunk.sequence} has no durable staging checkpoint"
        )
    try:
        payload = json.dumps(
            chunk.staging_checkpoint,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return parse_checkpoint(payload)
    except (TypeError, ValueError, UnicodeEncodeError, StagingError) as exc:
        raise LichessImportWorkerError(
            f"Lichess chunk {chunk.sequence} has an invalid durable checkpoint"
        ) from exc


def _verify_finalized_chunk(
    chunk: LichessChunkRecord,
    staging_root: str | Path,
) -> None:
    finalization = chunk.finalization
    if (
        finalization is None
        or finalization.get("state") != "verified"
        or not chunk.input_closed
        or chunk.input_games is None
        or chunk.input_games <= 0
    ):
        raise LichessImportWorkerError(
            f"Lichess chunk {chunk.sequence} is not a verified, non-empty finalized chunk"
        )
    if (
        chunk.progress["ndjson_received"] != chunk.input_games
        or chunk.progress["staged"] != chunk.input_games
    ):
        raise LichessImportWorkerError(
            f"Lichess chunk {chunk.sequence} finalization count is inconsistent"
        )

    checkpoint = _checkpoint(chunk)
    checkpoint_identity = json.loads(checkpoint.to_payload().decode("utf-8"))
    if (
        checkpoint.run_uuid != chunk.run_id
        or checkpoint.chunk_sequence != chunk.sequence
        or checkpoint.record_count != chunk.input_games
        or finalization["checkpoint_identity"] != checkpoint_identity
        or finalization["verified_record_count"] != chunk.input_games
        or finalization["payload_sha256"] != checkpoint.prefix_sha256
    ):
        raise LichessImportWorkerError(
            f"Lichess chunk {chunk.sequence} finalization checkpoint identity disagrees"
        )

    layout = staging_layout(staging_root, chunk.run_id, chunk.sequence)
    verified = verify_staging_chunk(layout)
    manifest = verified.manifest
    manifest_identity = finalization["manifest_identity"]
    manifest_sha256 = hashlib.sha256(manifest.to_payload()).hexdigest()
    if (
        manifest.run_uuid != chunk.run_id
        or manifest.chunk_sequence != chunk.sequence
        or manifest.record_count != chunk.input_games
        or manifest.record_count != checkpoint.record_count
        or manifest.payload_byte_length != checkpoint.byte_offset
        or manifest.sha256 != checkpoint.prefix_sha256
        or manifest.payload_format_version != PAYLOAD_FORMAT_VERSION
        or manifest.manifest_format_version != manifest_identity["format_version"]
        or manifest.run_uuid != manifest_identity["run_uuid"]
        or manifest.chunk_sequence != manifest_identity["chunk_sequence"]
        or manifest.sha256 != manifest_identity["payload_sha256"]
        or manifest_sha256 != finalization["manifest_sha256"]
    ):
        raise LichessImportWorkerError(
            f"Lichess chunk {chunk.sequence} manifest disagrees with persisted finalization"
        )


def _validate_chunk_accounting(chunk: LichessChunkRecord) -> None:
    cursor = chunk.cursor
    job = chunk.job
    progress = chunk.progress
    if (
        type(cursor) is not int
        or cursor < 0
        or cursor > (chunk.input_games or 0)
        or cursor != job.processed_games
        or job.processed_games != job.imported_games + job.skipped_games
        or progress["parsed"] != progress["accepted_atomic"] + progress["valid_filtered"]
        or progress["accepted_atomic"]
        != progress["db_committed"] + progress["duplicate_skipped"]
        or job.imported_games != progress["db_committed"]
        or job.skipped_games
        != progress["duplicate_skipped"]
        + progress["valid_filtered"]
        + progress["invalid_rejected"]
        or job.processed_games
        != progress["parsed"] + progress["invalid_rejected"]
    ):
        raise LichessImportWorkerError(
            f"Lichess chunk {chunk.sequence} has inconsistent durable outcome accounting"
        )


def _account_record(
    repository: ImportRepository,
    claim: LichessChunkClaim,
    chunk: LichessChunkRecord,
    record: LichessStagingRecord,
    *,
    sequence: int,
    lease_seconds: float,
) -> None:
    fingerprint = hashlib.sha256(serialize_staging_record(record)).hexdigest()
    prepared = prepare_pgn_text(record.pgn)
    claim.renew(lease_seconds=lease_seconds)
    store_prepared_pgn(
        prepared,
        repository,
        job_id=chunk.job.id,
        source_kind="lichess_api",
        source_game_id=record.id,
        chunk_claim=claim,
        record_sequence=sequence,
        source_record_sha256=fingerprint,
    )


def _import_chunk(
    repository: ImportRepository,
    chunk: LichessChunkRecord,
    staging_root: str | Path,
    *,
    cancel_event: Event | None,
    lease_seconds: float,
    active_claim: LichessChunkClaim | None = None,
) -> tuple[bool, int]:
    if active_claim is None:
        claim = repository.claim_lichess_chunk(
            chunk.job.id,
            lease_seconds=lease_seconds,
        )
        if claim is None:
            raise LichessImportWorkerError(
                f"Lichess chunk {chunk.sequence} is already owned or not claimable"
            )
    else:
        try:
            active_claim._assert_thread()
        except RuntimeError as exc:
            raise LichessImportWorkerError(
                f"Lichess chunk {chunk.sequence} claim is not owned by this worker"
            ) from exc
        if (
            active_claim.repository is not repository
            or active_claim.job_id != chunk.job.id
        ):
            raise LichessImportWorkerError(
                f"Lichess chunk {chunk.sequence} has a mismatched active claim"
            )
        claim = active_claim

    records_processed = 0
    try:
        if active_claim is not None:
            claim.renew(lease_seconds=lease_seconds)
        claimed_chunk = repository.get_lichess_chunk(chunk.job.id)
        if claimed_chunk is None:
            raise LichessImportWorkerError(
                f"Lichess chunk {chunk.sequence} disappeared after claim"
            )
        _verify_finalized_chunk(claimed_chunk, staging_root)
        _validate_chunk_accounting(claimed_chunk)
        expected = claimed_chunk.input_games
        cursor = claimed_chunk.cursor
        if expected is None or cursor is None or cursor > expected:
            raise LichessImportWorkerError(
                f"Lichess chunk {chunk.sequence} has an invalid import cursor"
            )

        if cancel_event is not None and cancel_event.is_set():
            claim.transition("paused", error="Lichess import was cancelled")
            return True, records_processed

        if claim.status != "importing":
            claim.transition("importing")

        layout = staging_layout(staging_root, chunk.run_id, chunk.sequence)
        last_sequence = 0
        for sequence, record in enumerate(iter_staging_records(layout), start=1):
            last_sequence = sequence
            if cancel_event is not None and cancel_event.is_set():
                claim.transition("paused", error="Lichess import was cancelled")
                return True, records_processed
            if sequence < cursor:
                continue
            if sequence > cursor + 1:
                raise LichessImportWorkerError(
                    f"Lichess chunk {chunk.sequence} import cursor has a sequence gap"
                )
            claim.renew(lease_seconds=lease_seconds)
            _account_record(
                repository,
                claim,
                claimed_chunk,
                record,
                sequence=sequence,
                lease_seconds=lease_seconds,
            )
            records_processed += 1
            if sequence > cursor:
                cursor = sequence

        if last_sequence != expected or cursor != expected:
            raise LichessImportWorkerError(
                f"Lichess chunk {chunk.sequence} ended at {cursor} of {expected} outcomes"
            )
        if cancel_event is not None and cancel_event.is_set():
            claim.transition("paused", error="Lichess import was cancelled")
            return True, records_processed
        final_chunk = repository.get_lichess_chunk(chunk.job.id)
        if final_chunk is None:
            raise LichessImportWorkerError(
                f"Lichess chunk {chunk.sequence} disappeared before completion"
            )
        _validate_chunk_accounting(final_chunk)
        if (
            final_chunk.cursor != expected
            or final_chunk.job.error is not None
        ):
            raise LichessImportWorkerError(
                f"Lichess chunk {chunk.sequence} has unresolved errors or incomplete outcomes"
            )
        claim.transition("completed")
        return False, records_processed
    except BaseException as exc:
        try:
            if not claim._released:
                current = repository.get_lichess_chunk(chunk.job.id)
                if current is not None and current.status == "completed":
                    claim.status = "completed"
                    claim._release_lock()
                elif current is not None and current.status not in {
                    "paused",
                    "failed",
                    "interrupted",
                }:
                    recovery_status = (
                        "interrupted"
                        if isinstance(exc, (KeyboardInterrupt, SystemExit))
                        else "paused"
                    )
                    claim.transition(recovery_status, error=str(exc))
                else:
                    claim._release_lock()
        except BaseException as cleanup_exc:
            add_note = getattr(exc, "add_note", None)
            if add_note is not None:
                add_note(
                    f"chunk {chunk.sequence} cleanup also failed: "
                    f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                )
            if not claim._released:
                try:
                    claim._release_lock()
                except BaseException as release_exc:
                    if add_note is not None:
                        add_note(
                            "releasing the chunk lock also failed: "
                            f"{type(release_exc).__name__}: {release_exc}"
                        )
        raise


def _import_lichess_run_locked(
    repository: ImportRepository,
    staging_root: str | Path,
    run_id: str,
    *,
    cancel_event: Event | None = None,
    lease_seconds: float = 300,
    active_claims: tuple[LichessChunkClaim, ...] = (),
) -> LichessImportWorkerResult:
    """Import verified finalized chunks sequentially without downloading games."""
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    run = repository.get_lichess_run(run_id)
    if run is None:
        raise KeyError(f"Lichess import run not found: {run_id}")
    if run.legacy_unreconciled:
        raise LichessImportWorkerError(
            "Legacy Lichess run metadata cannot be imported safely"
        )
    if run.stream_complete and run.stream_termination == "stream_exhausted" and (
        run.total_games is None
        or run.observed_source_records != run.total_games
    ):
        raise LichessImportWorkerError(
            "Naturally exhausted Lichess run is missing its exact source total"
        )
    chunks = repository.list_lichess_chunks(run.run_id)
    if [chunk.sequence for chunk in chunks] != list(range(1, len(chunks) + 1)):
        raise LichessImportWorkerError(
            f"Lichess run {run.run_id} has missing or non-sequential chunks"
        )
    claims_by_job_id: dict[int, LichessChunkClaim] = {}
    for claim in active_claims:
        try:
            claim._assert_thread()
        except RuntimeError as exc:
            raise LichessImportWorkerError(
                "Active Lichess chunk claim is not owned by this worker"
            ) from exc
        if claim.repository is not repository or claim.job_id in claims_by_job_id:
            raise LichessImportWorkerError(
                "Active Lichess chunk claims are duplicated or belong to another repository"
            )
        claims_by_job_id[claim.job_id] = claim

    eligible_statuses = {
        "staged",
        "importing",
        "paused",
        "failed",
        "interrupted",
        "downloading",
    }
    candidates: list[LichessChunkRecord] = []
    for chunk in chunks:
        if chunk.status == "completed":
            if chunk.finalization is None:
                raise LichessImportWorkerError(
                    f"Completed Lichess chunk {chunk.sequence} has no finalization metadata"
                )
            _verify_finalized_chunk(chunk, staging_root)
            _validate_chunk_accounting(chunk)
            continue
        if chunk.status not in eligible_statuses:
            continue
        if chunk.finalization is None:
            if chunk.input_closed:
                raise LichessImportWorkerError(
                    f"Closed Lichess chunk {chunk.sequence} is not finalized"
                )
            continue
        _verify_finalized_chunk(chunk, staging_root)
        _validate_chunk_accounting(chunk)
        candidates.append(chunk)

    cancelled = cancel_event is not None and cancel_event.is_set()
    records_processed = 0
    for chunk in candidates:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        was_cancelled, processed = _import_chunk(
            repository,
            chunk,
            staging_root,
            cancel_event=cancel_event,
            lease_seconds=lease_seconds,
            active_claim=claims_by_job_id.get(chunk.job.id),
        )
        records_processed += processed
        if was_cancelled:
            cancelled = True
            break

    current_chunks = repository.list_lichess_chunks(run.run_id)
    if (
        not cancelled
        and run.stream_complete
        and run.stream_termination == "stream_exhausted"
        and run.total_games is not None
        and all(chunk.status == "completed" for chunk in current_chunks)
    ):
        run = repository.finish_lichess_run(run.run_id)
    else:
        run = repository.get_lichess_run(run.run_id) or run

    return LichessImportWorkerResult(
        run=run,
        chunks=tuple(repository.list_lichess_chunks(run.run_id)),
        cancelled=cancelled,
        completed_run=run.job.status == "completed",
        records_processed=records_processed,
    )


def import_lichess_run(
    repository: ImportRepository,
    staging_root: str | Path,
    run_id: str,
    *,
    cancel_event: Event | None = None,
    lease_seconds: float = 300,
    active_claims: tuple[LichessChunkClaim, ...] = (),
    importer_lock_timeout: float = 0.0,
) -> LichessImportWorkerResult:
    """Import verified chunks under importer ownership.

    Supplied active claims are consumed on this thread; the caller must release
    any unused claims before stopping this execution context.
    """
    lock = lichess_importer_lock(repository.database)
    with lock.hold(importer_lock_timeout):
        return _import_lichess_run_locked(
            repository,
            staging_root,
            run_id,
            cancel_event=cancel_event,
            lease_seconds=lease_seconds,
            active_claims=active_claims,
        )
