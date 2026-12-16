from __future__ import annotations

import json
import uuid
from pathlib import Path
from threading import Event
from typing import Callable, Iterator

import pytest

import atomic_lab.importing.lichess_staging as staging
import atomic_lab.importing.lichess_staging_importer as importer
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
        assert all(chunk.status == "downloading" for chunk in result.chunks)
        assert all(chunk.input_closed for chunk in result.chunks)
        staged = [
            record
            for chunk in result.chunks
            for record in staging.iter_partial_staging_records(
                staging.staging_layout(tmp_path, result.run.run_id, chunk.sequence),
                staging.parse_checkpoint(
                    json.dumps(
                        chunk.staging_checkpoint,
                        separators=(",", ":"),
                        sort_keys=True,
                    ).encode("utf-8")
                ),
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
            for record in staging.iter_partial_staging_records(
                staging.staging_layout(tmp_path, run_id, chunk.sequence),
                staging.parse_checkpoint(
                    json.dumps(
                        chunk.staging_checkpoint,
                        separators=(",", ":"),
                        sort_keys=True,
                    ).encode("utf-8")
                ),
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
        before = layout.partial_path.read_bytes()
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
        assert layout.partial_path.read_bytes() == before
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
