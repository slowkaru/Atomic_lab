from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Callable, Iterator

import pytest

import atomic_lab.importing.lichess_staging as staging
import atomic_lab.importing.lichess_staging_importer as importer
import atomic_lab.storage.repositories as repository_module
from atomic_lab.importing.lichess import LichessGameRecord, LichessPartialStreamError
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportRepository, LichessChunkClaim


_UNTIL_MS = 1_800_000_000_000


def _game(game_id: str, created_at: int, pgn: str | None = None) -> LichessGameRecord:
    return LichessGameRecord(
        game_id=game_id,
        created_at=created_at,
        pgn=pgn if pgn is not None else f'[Event "{game_id}"]\n\n1. e4 *\n',
    )


class _FakeClient:
    def __init__(self, factory: Callable[[], Iterator[LichessGameRecord]]) -> None:
        self.factory = factory
        self.calls: list[dict[str, object]] = []

    def iter_user_games(
        self,
        username: str,
        *,
        since=None,
        until=None,
        max_games=None,
        cancel_event=None,
    ) -> Iterator[LichessGameRecord]:
        self.calls.append(
            {
                "username": username,
                "since": since,
                "until": until,
                "max_games": max_games,
                "cancel_event": cancel_event,
            }
        )
        return self.factory()


def _repository() -> tuple[Database, ImportRepository]:
    database = Database(":memory:")
    database.migrate()
    return database, ImportRepository(database)


def _partial_error(*, retryable: bool = True) -> LichessPartialStreamError:
    return LichessPartialStreamError(
        "simulated partial Lichess export",
        yielded_count=1,
        last_game_id="game-1",
        last_created_at=1,
        retryable=retryable,
    )


def _release_claims(result: importer.LichessStagingImportResult) -> None:
    for claim in result.claims:
        if not claim._released:
            claim.transition("paused")


def test_frozen_export_identity_cap_and_exact_pgn_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, repository = _repository()
    monkeypatch.setattr(importer.time, "time", lambda: _UNTIL_MS / 1000)
    records = [
        _game("one", 1, '[Event "one"]\r\n\r\n1. e4 *\r\n'),
        _game("two", 2, '[Event "two"]\n\n1. d4 *\n'),
        _game("three", 3, '[Event "three"]\n\n1. c4 *\n'),
    ]
    client = _FakeClient(lambda: iter(records))
    try:
        result = importer.stage_lichess_run(
            repository,
            client,
            tmp_path,
            " Alice ",
            since=100,
            max_games=3,
            chunk_target_size=2,
            checkpoint_batch_size=1,
        )

        assert result.termination_reason == "user_maximum_reached"
        assert result.stream_complete is False
        assert result.observed_source_records == 3
        assert result.run.total_games is None
        assert result.run.export_identity == {
            "account": "Alice",
            "since": 100,
            "until": _UNTIL_MS,
            "sort": "dateDesc",
            "performance_type": "atomic",
            "pgn_in_json": True,
            "tags": True,
            "moves": True,
            "clocks": False,
            "evals": False,
            "ongoing": False,
            "finished": True,
            "user_maximum": 3,
        }
        assert client.calls == [
            {
                "username": "Alice",
                "since": 100,
                "until": _UNTIL_MS,
                "max_games": 3,
                "cancel_event": None,
            }
        ]
        assert [chunk.sequence for chunk in result.chunks] == [1, 2]
        assert [chunk.progress["staged"] for chunk in result.chunks] == [2, 1]
        assert all(chunk.status == "staged" for chunk in result.chunks)
        assert all(chunk.finalization["state"] == "verified" for chunk in result.chunks)
        assert all(chunk.input_closed for chunk in result.chunks)
        staged = [
            record
            for chunk in result.chunks
            for record in staging.iter_staging_records(
                staging.staging_layout(tmp_path, result.run.run_id, chunk.sequence)
            )
        ]
        assert [record.pgn for record in staged] == [game.pgn for game in records]
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 0
        assert [chunk.cursor for chunk in result.chunks] == [0, 0]
        _release_claims(result)
    finally:
        database.close()


def test_natural_exhaustion_sets_exact_total_and_exact_multiple_has_no_empty_chunk(
    tmp_path: Path,
) -> None:
    database, repository = _repository()
    records = [_game(f"game-{n}", n) for n in range(1, 5)]
    client = _FakeClient(lambda: iter(records))
    try:
        result = importer.stage_lichess_run(
            repository,
            client,
            tmp_path,
            "Alice",
            max_games=10,
            chunk_target_size=2,
            checkpoint_batch_size=1,
        )
        assert result.termination_reason == "stream_exhausted"
        assert result.stream_complete is True
        assert result.run.total_games == 4
        assert result.run.observed_source_records == 4
        assert [chunk.sequence for chunk in result.chunks] == [1, 2]
        assert [chunk.progress["ndjson_received"] for chunk in result.chunks] == [2, 2]
        _release_claims(result)
    finally:
        database.close()


def test_zero_record_exhaustion_creates_no_chunk(tmp_path: Path) -> None:
    database, repository = _repository()
    client = _FakeClient(lambda: iter(()))
    try:
        result = importer.stage_lichess_run(
            repository,
            client,
            tmp_path,
            "Alice",
        )
        assert result.termination_reason == "stream_exhausted"
        assert result.stream_complete is True
        assert result.run.total_games == 0
        assert result.observed_source_records == 0
        assert result.chunks == ()
        assert result.claims == ()
    finally:
        database.close()


def test_fsync_precedes_each_sqlite_checkpoint_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, repository = _repository()
    events: list[str] = []
    real_fsync = staging._fsync_file
    real_progress = LichessChunkClaim.record_progress

    def record_fsync(path: Path) -> None:
        events.append("fsync")
        real_fsync(path)

    def record_progress(self: LichessChunkClaim, **kwargs):
        events.append("sqlite")
        return real_progress(self, **kwargs)

    monkeypatch.setattr(staging, "_fsync_file", record_fsync)
    monkeypatch.setattr(LichessChunkClaim, "record_progress", record_progress)
    client = _FakeClient(lambda: iter([_game("one", 1)]))
    try:
        result = importer.stage_lichess_run(
            repository,
            client,
            tmp_path,
            "Alice",
            checkpoint_batch_size=1,
        )
        assert events.count("sqlite") >= 2
        for index, event in enumerate(events):
            if event == "sqlite":
                assert "fsync" in events[:index]
                assert events[index - 1] == "fsync"
        _release_claims(result)
    finally:
        database.close()


def test_filesystem_ahead_is_truncated_then_partial_prefix_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, repository = _repository()
    run_id = str(uuid.uuid4())
    first, second, third = (
        _game("one", 1),
        _game("two", 2),
        _game("three", 3),
    )
    real_progress = LichessChunkClaim.record_progress

    def fail_second_checkpoint(
        self: LichessChunkClaim, **kwargs
    ):
        if kwargs.get("observed_source_records") == 2:
            raise OSError("simulated SQLite failure after filesystem fsync")
        return real_progress(self, **kwargs)

    monkeypatch.setattr(
        LichessChunkClaim, "record_progress", fail_second_checkpoint
    )
    first_client = _FakeClient(lambda: iter([first, second]))
    try:
        with pytest.raises(OSError, match="after filesystem fsync"):
            importer.stage_lichess_run(
                repository,
                first_client,
                tmp_path,
                "Alice",
                run_id=run_id,
                chunk_target_size=2,
                checkpoint_batch_size=1,
            )

        chunk = repository.list_lichess_chunks(run_id)[0]
        checkpoint = staging.parse_checkpoint(
            json.dumps(
                chunk.staging_checkpoint,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        )
        path = staging.staging_layout(tmp_path, run_id, 1).partial_path
        assert path.stat().st_size > checkpoint.byte_offset
        assert chunk.progress["ndjson_received"] == 1

        monkeypatch.setattr(LichessChunkClaim, "record_progress", real_progress)
        resumed_client = _FakeClient(lambda: iter([first, second, third]))
        result = importer.stage_lichess_run(
            repository,
            resumed_client,
            tmp_path,
            "Alice",
            run_id=run_id,
            checkpoint_batch_size=1,
        )
        assert result.termination_reason == "stream_exhausted"
        assert result.observed_source_records == 3
        assert [chunk.sequence for chunk in result.chunks] == [1, 2]
        recovered_records = [
            record.id
            for chunk in result.chunks
            for record in staging.iter_staging_records(
                staging.staging_layout(tmp_path, run_id, chunk.sequence),
            )
        ]
        assert recovered_records == ["one", "two", "three"]
        _release_claims(result)
    finally:
        database.close()


@pytest.mark.parametrize(
    ("retryable", "expected_status"),
    [(True, "paused"), (False, "failed")],
)
def test_partial_stream_errors_preserve_durable_progress_and_retryability(
    tmp_path: Path,
    retryable: bool,
    expected_status: str,
) -> None:
    database, repository = _repository()
    run_id = str(uuid.uuid4())

    def stream() -> Iterator[LichessGameRecord]:
        yield _game("one", 1)
        raise _partial_error(retryable=retryable)

    try:
        with pytest.raises(importer.LichessStagingStreamError) as caught:
            importer.stage_lichess_run(
                repository,
                _FakeClient(stream),
                tmp_path,
                "Alice",
                run_id=run_id,
                checkpoint_batch_size=1,
            )
        assert caught.value.retryable is retryable
        assert repository.get_lichess_run(run_id).stream_termination == "failed"
        chunk = repository.list_lichess_chunks(run_id)[0]
        assert chunk.status == expected_status
        assert chunk.progress["ndjson_received"] == 1
        assert chunk.input_closed is False
    finally:
        database.close()


def test_cancellation_does_not_close_input_or_mark_stream_complete(
    tmp_path: Path,
) -> None:
    database, repository = _repository()
    cancel = Event()
    cancel.set()
    client = _FakeClient(lambda: iter([_game("unread", 1)]))
    try:
        result = importer.stage_lichess_run(
            repository,
            client,
            tmp_path,
            "Alice",
            cancel_event=cancel,
        )
        assert result.termination_reason == "cancelled"
        assert result.stream_complete is False
        assert result.run.stream_termination == "cancelled"
        assert result.chunks == ()
    finally:
        database.close()


def test_midstream_cancellation_keeps_partial_chunk_open_and_resumable(
    tmp_path: Path,
) -> None:
    database, repository = _repository()
    run_id = str(uuid.uuid4())
    cancel = Event()

    def cancelled_stream() -> Iterator[LichessGameRecord]:
        yield _game("one", 1)
        cancel.set()
        yield _game("two", 2)

    try:
        cancelled = importer.stage_lichess_run(
            repository,
            _FakeClient(cancelled_stream),
            tmp_path,
            "Alice",
            run_id=run_id,
            chunk_target_size=3,
            checkpoint_batch_size=1,
            cancel_event=cancel,
        )
        chunk = cancelled.chunks[0]
        layout = staging.staging_layout(tmp_path, run_id, chunk.sequence)
        assert cancelled.termination_reason == "cancelled"
        assert chunk.input_closed is False
        assert chunk.status == "paused"
        assert chunk.finalization is None
        assert layout.partial_path.exists()
        assert not layout.seal_path.exists()
        _release_claims(cancelled)

        resumed = importer.stage_lichess_run(
            repository,
            _FakeClient(lambda: iter([_game("one", 1), _game("two", 2)])),
            tmp_path,
            "Alice",
            run_id=run_id,
            checkpoint_batch_size=1,
        )
        assert resumed.termination_reason == "stream_exhausted"
        assert resumed.chunks[0].status == "staged"
        assert resumed.chunks[0].finalization["state"] == "verified"
        _release_claims(resumed)
    finally:
        database.close()


def test_unexpected_publication_artifact_is_preserved_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, repository = _repository()
    real_finalize = importer._finalize_closed_chunks
    run_id = str(uuid.uuid4())
    try:
        monkeypatch.setattr(importer, "_finalize_closed_chunks", lambda *args: None)
        partial = importer.stage_lichess_run(
            repository,
            _FakeClient(lambda: iter([_game("one", 1)])),
            tmp_path,
            "Alice",
            run_id=run_id,
            checkpoint_batch_size=1,
        )
        chunk = partial.chunks[0]
        layout = staging.staging_layout(tmp_path, run_id, chunk.sequence)
        conflicting_payload = b"unrecognized published payload"
        layout.payload_path.write_bytes(conflicting_payload)
        _release_claims(partial)

        monkeypatch.setattr(importer, "_finalize_closed_chunks", real_finalize)
        with pytest.raises(
            importer.LichessStagingImportError,
            match="Published artifacts exist without persisted finalization intent",
        ):
            importer.stage_lichess_run(
                repository,
                _FakeClient(lambda: iter([_game("one", 1)])),
                tmp_path,
                "Alice",
                run_id=run_id,
                checkpoint_batch_size=1,
            )
        assert layout.payload_path.read_bytes() == conflicting_payload
        assert layout.partial_path.exists()
    finally:
        database.close()


@pytest.mark.parametrize("difference", ["id", "timestamp", "pgn", "ordering", "missing"])
def test_replay_mismatch_aborts_and_preserves_committed_artifacts(
    tmp_path: Path,
    difference: str,
) -> None:
    database, repository = _repository()
    run_id = str(uuid.uuid4())
    original = [_game("one", 1), _game("two", 2)]

    def interrupted_prefix() -> Iterator[LichessGameRecord]:
        yield from original
        raise _partial_error()

    try:
        with pytest.raises(importer.LichessStagingStreamError):
            importer.stage_lichess_run(
                repository,
                _FakeClient(interrupted_prefix),
                tmp_path,
                "Alice",
                run_id=run_id,
                chunk_target_size=3,
                checkpoint_batch_size=1,
            )
        chunk = repository.list_lichess_chunks(run_id)[0]
        layout = staging.staging_layout(tmp_path, run_id, chunk.sequence)
        before = layout.partial_path.read_bytes()
        changed = list(original)
        if difference == "id":
            changed[0] = _game("changed", 1)
        elif difference == "timestamp":
            changed[0] = _game("one", 9)
        elif difference == "pgn":
            changed[0] = _game("one", 1, '[Event "changed"]\n\n1. d4 *\n')
        elif difference == "ordering":
            changed.reverse()
        else:
            changed = changed[:1]

        with pytest.raises(importer.LichessStagingReplayError):
            importer.stage_lichess_run(
                repository,
                _FakeClient(lambda: iter(changed)),
                tmp_path,
                "Alice",
                run_id=run_id,
                checkpoint_batch_size=1,
            )
        assert layout.partial_path.read_bytes() == before
        saved = repository.get_lichess_chunk(chunk.job.id)
        assert saved is not None
        assert saved.staging_checkpoint is not None
        assert saved.status == "failed"
    finally:
        database.close()


def test_additional_source_records_after_verified_exhaustion_abort_recovery(
    tmp_path: Path,
) -> None:
    database, repository = _repository()
    run_id = str(uuid.uuid4())
    first = _game("one", 1)
    try:
        completed = importer.stage_lichess_run(
            repository,
            _FakeClient(lambda: iter([first])),
            tmp_path,
            "Alice",
            run_id=run_id,
        )
        chunk = completed.chunks[0]
        layout = staging.staging_layout(tmp_path, run_id, chunk.sequence)
        before = layout.payload_path.read_bytes()
        completed.claims[0].release()
        with pytest.raises(importer.LichessStagingReplayError, match="exhaustion"):
            importer.stage_lichess_run(
                repository,
                _FakeClient(lambda: iter([first, _game("later", 2)])),
                tmp_path,
                "Alice",
                run_id=run_id,
            )
        saved_run = repository.get_lichess_run(run_id)
        assert saved_run is not None
        assert saved_run.stream_complete is True
        assert saved_run.stream_termination == "stream_exhausted"
        assert layout.payload_path.read_bytes() == before
    finally:
        database.close()


def test_changed_user_maximum_requires_a_new_run(
    tmp_path: Path,
) -> None:
    database, repository = _repository()
    run_id = str(uuid.uuid4())

    def stream() -> Iterator[LichessGameRecord]:
        yield _game("one", 1)
        raise _partial_error()

    try:
        with pytest.raises(importer.LichessStagingStreamError):
            importer.stage_lichess_run(
                repository,
                _FakeClient(stream),
                tmp_path,
                "Alice",
                run_id=run_id,
                max_games=3,
                checkpoint_batch_size=1,
            )
        rejected_client = _FakeClient(lambda: iter(()))
        with pytest.raises(ValueError, match="different user maximum"):
            importer.stage_lichess_run(
                repository,
                rejected_client,
                tmp_path,
                "Alice",
                run_id=run_id,
                max_games=4,
            )
        assert rejected_client.calls == []
    finally:
        database.close()


def test_legacy_run_without_identity_is_not_resumed(
    tmp_path: Path,
) -> None:
    database, repository = _repository()
    run_id = str(uuid.uuid4())
    try:
        run = repository.create_lichess_run("Alice", run_id=run_id)
        with database.transaction() as connection:
            checkpoint = json.loads(run.job.checkpoint)
            for key in (
                "export_identity",
                "observed_source_records",
                "stream_termination",
                "stream_complete",
                "legacy_unreconciled",
            ):
                checkpoint.pop(key)
            checkpoint["version"] = 4
            connection.execute(
                "UPDATE import_jobs SET checkpoint = ? WHERE id = ?",
                (json.dumps(checkpoint), run.job.id),
            )
        with pytest.raises(importer.LichessStagingImportError, match="Legacy"):
            importer.stage_lichess_run(
                repository,
                _FakeClient(lambda: iter(())),
                tmp_path,
                "Alice",
                run_id=run_id,
            )
    finally:
        database.close()


def test_oversized_record_fails_without_importing_or_advancing_cursor(
    tmp_path: Path,
) -> None:
    database, repository = _repository()
    oversized = _game("oversized", 1, "x" * (staging.MAX_RECORD_BYTES + 1))
    try:
        with pytest.raises(staging.StagingLimitError):
            importer.stage_lichess_run(
                repository,
                _FakeClient(lambda: iter([oversized])),
                tmp_path,
                "Alice",
                checkpoint_batch_size=1,
            )
        run = repository.list_unfinished_lichess_runs()[0]
        assert repository.list_lichess_chunks(run.run_id) == []
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 0
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_positions"
        ).fetchone()[0] == 0
    finally:
        database.close()


def test_finalization_persists_checkpoint_before_seal_and_staged_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, repository = _repository()
    events: list[str] = []
    real_fsync = staging._fsync_file
    real_close_input = LichessChunkClaim.close_input
    real_record_progress = LichessChunkClaim.record_progress
    real_prepare_seal = staging.LichessChunkWriter.prepare_seal
    real_record_finalization = LichessChunkClaim.record_finalization
    real_publish = importer.publish_chunk
    real_verify = importer.verify_staging_chunk
    real_transition = LichessChunkClaim.transition

    def record_fsync(path: Path) -> None:
        real_fsync(path)
        events.append("fsync")

    def close_input(self: LichessChunkClaim, *, expected_games: int):
        result = real_close_input(self, expected_games=expected_games)
        events.append("input_closed")
        return result

    def record_progress(self: LichessChunkClaim, **kwargs):
        result = real_record_progress(self, **kwargs)
        if kwargs.get("staging_checkpoint") is not None and not kwargs.get("discovered"):
            events.append("checkpoint")
        return result

    def prepare_seal(writer: staging.LichessChunkWriter):
        metadata = real_prepare_seal(writer)
        events.append("seal")
        return metadata

    def record_finalization(self: LichessChunkClaim, finalization):
        events.append(finalization["state"])
        return real_record_finalization(self, finalization)

    def publish(layout, metadata):
        events.append("publish")
        return real_publish(layout, metadata)

    def verify(layout):
        result = real_verify(layout)
        events.append("verify")
        return result

    def transition(self: LichessChunkClaim, status: str, *, error=None):
        result = real_transition(self, status, error=error)
        if status == "staged":
            events.append("staged")
        return result

    monkeypatch.setattr(staging, "_fsync_file", record_fsync)
    monkeypatch.setattr(LichessChunkClaim, "close_input", close_input)
    monkeypatch.setattr(LichessChunkClaim, "record_progress", record_progress)
    monkeypatch.setattr(staging.LichessChunkWriter, "prepare_seal", prepare_seal)
    monkeypatch.setattr(LichessChunkClaim, "record_finalization", record_finalization)
    monkeypatch.setattr(importer, "publish_chunk", publish)
    monkeypatch.setattr(importer, "verify_staging_chunk", verify)
    monkeypatch.setattr(LichessChunkClaim, "transition", transition)

    try:
        result = importer.stage_lichess_run(
            repository,
            _FakeClient(lambda: iter([_game("one", 1)])),
            tmp_path,
            "Alice",
            chunk_target_size=3,
            checkpoint_batch_size=1,
        )
        closed_index = events.index("input_closed")
        checkpoint_index = events.index("checkpoint", closed_index)
        seal_index = events.index("seal", checkpoint_index)
        intent_index = events.index("intent", seal_index)
        publish_index = events.index("publish", intent_index)
        verify_index = events.index("verify", publish_index)
        verified_index = events.index("verified", verify_index)
        staged_index = events.index("staged", verified_index)
        assert events.index("fsync", closed_index) < checkpoint_index
        assert checkpoint_index < seal_index < intent_index
        assert intent_index < publish_index < verify_index < verified_index < staged_index
        chunk = result.chunks[0]
        assert chunk.finalization is not None
        assert chunk.finalization["checkpoint_identity"] == chunk.staging_checkpoint
        assert chunk.finalization["payload_sha256"] == chunk.staging_checkpoint["prefix_sha256"]
        assert chunk.finalization["verified_record_count"] == 1
        assert chunk.status == "staged"
        assert not result.claims[0]._released
        _release_claims(result)
    finally:
        database.close()


@pytest.mark.parametrize(
    "crash_phase",
    [
        "final-checkpoint",
        "checkpoint",
        "seal",
        "intent",
        "payload",
        "manifest",
        "staged",
    ],
)
def test_finalization_recovers_after_each_publication_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crash_phase: str,
) -> None:
    database, repository = _repository()
    run_id = str(uuid.uuid4())
    record = _game("recovered", 1)
    failed_once = False
    real_record_progress = LichessChunkClaim.record_progress
    real_prepare_seal = staging.LichessChunkWriter.prepare_seal
    real_record_finalization = LichessChunkClaim.record_finalization
    real_publish = importer.publish_chunk
    real_publish_manifest = staging._publish_manifest
    real_verify = importer.verify_staging_chunk
    real_transition = LichessChunkClaim.transition

    def fail() -> None:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError(f"simulated crash after {crash_phase}")

    if crash_phase == "final-checkpoint":
        def record_progress(self: LichessChunkClaim, **kwargs):
            current = self.repository.get_lichess_chunk(self.job_id)
            if (
                kwargs.get("staging_checkpoint") is not None
                and not kwargs.get("discovered")
                and current is not None
                and current.input_closed
            ):
                fail()
            return real_record_progress(self, **kwargs)

        monkeypatch.setattr(LichessChunkClaim, "record_progress", record_progress)
    elif crash_phase == "checkpoint":
        def prepare_seal(writer: staging.LichessChunkWriter):
            fail()
            return real_prepare_seal(writer)

        monkeypatch.setattr(staging.LichessChunkWriter, "prepare_seal", prepare_seal)
    elif crash_phase == "seal":
        def record_finalization(self: LichessChunkClaim, finalization):
            if finalization["state"] == "intent":
                fail()
            return real_record_finalization(self, finalization)

        monkeypatch.setattr(
            LichessChunkClaim, "record_finalization", record_finalization
        )
    elif crash_phase == "intent":
        def publish(layout, metadata):
            fail()
            return real_publish(layout, metadata)

        monkeypatch.setattr(importer, "publish_chunk", publish)
    elif crash_phase == "payload":
        def publish_manifest(layout, manifest):
            fail()
            return real_publish_manifest(layout, manifest)

        monkeypatch.setattr(staging, "_publish_manifest", publish_manifest)
    elif crash_phase == "manifest":
        def verify(layout):
            verified = real_verify(layout)
            fail()
            return verified

        monkeypatch.setattr(importer, "verify_staging_chunk", verify)
    else:
        def transition(self: LichessChunkClaim, status: str, *, error=None):
            result = real_transition(self, status, error=error)
            if status == "staged":
                fail()
            return result

        monkeypatch.setattr(LichessChunkClaim, "transition", transition)

    try:
        with pytest.raises(RuntimeError, match="simulated crash"):
            importer.stage_lichess_run(
                repository,
                _FakeClient(lambda: iter([record])),
                tmp_path,
                "Alice",
                run_id=run_id,
                chunk_target_size=3,
                checkpoint_batch_size=1,
            )

        first_chunk = repository.list_lichess_chunks(run_id)[0]
        layout = staging.staging_layout(tmp_path, run_id, first_chunk.sequence)
        assert first_chunk.input_closed
        if crash_phase in {"final-checkpoint", "checkpoint"}:
            assert first_chunk.finalization is None
            assert layout.partial_path.exists()
            assert not layout.seal_path.exists()
        elif crash_phase == "seal":
            assert first_chunk.finalization is None
            assert layout.seal_path.exists()
        elif crash_phase in {"intent", "payload"}:
            assert first_chunk.finalization["state"] == "intent"
            assert layout.seal_path.exists()
        elif crash_phase in {"manifest", "staged"}:
            assert first_chunk.finalization["state"] == (
                "intent" if crash_phase == "manifest" else "verified"
            )
            assert layout.payload_path.exists()
            assert layout.manifest_path.exists()

        monkeypatch.undo()
        staged_transitions: list[int] = []

        def track_staged_transition(
            self: LichessChunkClaim, status: str, *, error=None
        ):
            if status == "staged":
                staged_transitions.append(self.job_id)
            return real_transition(self, status, error=error)

        monkeypatch.setattr(
            LichessChunkClaim, "transition", track_staged_transition
        )
        result = importer.stage_lichess_run(
            repository,
            _FakeClient(lambda: iter([record])),
            tmp_path,
            "Alice",
            run_id=run_id,
            chunk_target_size=3,
            checkpoint_batch_size=1,
        )
        assert result.chunks[0].status == "staged"
        assert result.chunks[0].finalization["state"] == "verified"
        assert result.chunks[0].finalization["verified_record_count"] == 1
        assert list(staging.iter_staging_records(layout))[0].id == "recovered"
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games"
        ).fetchone()[0] == 0
        assert result.chunks[0].cursor == 0
        assert staged_transitions == ([] if crash_phase == "staged" else [result.chunks[0].job.id])
        _release_claims(result)
    finally:
        database.close()


def test_finalization_requires_matching_closed_input_count_and_thread_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, repository = _repository()
    real_finalize = importer._finalize_closed_chunks
    try:
        monkeypatch.setattr(importer, "_finalize_closed_chunks", lambda *args: None)
        result = importer.stage_lichess_run(
            repository,
            _FakeClient(lambda: iter([_game("one", 1)])),
            tmp_path,
            "Alice",
            chunk_target_size=3,
            checkpoint_batch_size=1,
        )
        chunk = result.chunks[0]
        assert chunk.input_closed and chunk.input_games == 1
        with pytest.raises(importer.LichessStagingImportError, match="closed, durable"):
            importer._ensure_finalization_intent(
                result.claims[0],
                replace(chunk, input_games=2),
                tmp_path,
            )

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(result.claims[0].renew)
            with pytest.raises(RuntimeError, match="owning thread"):
                future.result()
        result.claims[0].transition("paused")
    finally:
        monkeypatch.setattr(importer, "_finalize_closed_chunks", real_finalize)
        database.close()


def test_multiple_chunk_claims_renew_and_reacquire_across_deterministic_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, repository = _repository()
    clock = {"now": 1_700_000_000.0}

    monkeypatch.setattr(repository_module.time, "time", lambda: clock["now"])
    try:
        def records():
            for index in range(6):
                if index:
                    clock["now"] += 301.0
                yield _game(f"game-{index}", index + 1)

        result = importer.stage_lichess_run(
            repository,
            _FakeClient(records),
            tmp_path,
            "Alice",
            max_games=6,
            chunk_target_size=1,
            checkpoint_batch_size=1,
        )

        assert result.termination_reason == "user_maximum_reached"
        assert len(result.chunks) == 6
        assert all(chunk.input_closed for chunk in result.chunks)
        assert all(chunk.status == "staged" for chunk in result.chunks)
        assert all(
            chunk.lease_owner is not None
            and chunk.lease_expires_at is not None
            and chunk.lease_expires_at > clock["now"] - 301
            for chunk in result.chunks
        )
        assert all(claim.renew(lease_seconds=300).lease_owner is not None
                   for claim in result.claims)
        _release_claims(result)
    finally:
        database.close()


def test_finalize_reacquires_expired_closed_chunk_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, repository = _repository()
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr(repository_module.time, "time", lambda: clock["now"])
    real_finalize = importer._finalize_closed_chunks
    try:
        monkeypatch.setattr(importer, "_finalize_closed_chunks", lambda *args: None)
        result = importer.stage_lichess_run(
            repository,
            _FakeClient(lambda: iter([
                _game("one", 1),
                _game("two", 2),
                _game("three", 3),
            ])),
            tmp_path,
            "Alice",
            max_games=3,
            chunk_target_size=1,
            checkpoint_batch_size=1,
        )
        assert len(result.claims) == 3
        claims = {
            chunk.sequence: claim
            for chunk, claim in zip(result.chunks, result.claims)
        }
        active_claims = list(result.claims)
        clock["now"] += 301.0

        monkeypatch.setattr(importer, "_finalize_closed_chunks", real_finalize)
        importer._finalize_closed_chunks(
            repository,
            tmp_path,
            result.run.run_id,
            claims,
            active_claims,
        )

        chunks = repository.list_lichess_chunks(result.run.run_id)
        assert all(chunk.status in {"staged", "importing"} for chunk in chunks)
        assert all(chunk.finalization is not None for chunk in chunks)
        assert all(chunk.finalization["state"] == "verified" for chunk in chunks)
        _release_claims(replace(result, claims=tuple(active_claims)))
    finally:
        database.close()
