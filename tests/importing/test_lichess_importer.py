from __future__ import annotations

import io
import json
import threading
from datetime import datetime, timezone

import chess
import chess.pgn
import pytest

from atomic_lab.importing.lichess import LichessClient
from atomic_lab.importing.lichess_importer import import_lichess_user_games
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportJobRecord


def _pgn(white: str, move: str = "e2e4", *, day: int = 1, variant: str = "Atomic") -> str:
    game = chess.pgn.Game()
    game.headers["Event"] = "Lichess game"
    game.headers["Site"] = "https://lichess.org/test"
    game.headers["White"] = white
    game.headers["Black"] = "Bob"
    game.headers["Result"] = "*"
    game.headers["Variant"] = variant
    game.headers["UTCDate"] = f"2024.01.{day:02d}"
    game.headers["UTCTime"] = "12:00:00"
    game.headers["GameId"] = f"game-{white}"
    game.add_variation(chess.Move.from_uci(move))
    return str(game)


class FakeResponse:
    def __init__(self, status_code: int, pgn: str = "") -> None:
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self._pgn = pgn

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        pass

    def iter_content(self, chunk_size: int, decode_unicode: bool = False):
        assert decode_unicode is False
        body = self._pgn.encode("utf-8")
        for start in range(0, len(body), chunk_size):
            yield body[start : start + chunk_size]


class FakeSession:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.calls: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs) -> FakeResponse:
        self.calls.append((url, kwargs))
        return self.response


def _ndjson(*pgns: str) -> str:
    records = []
    for index, pgn in enumerate(pgns):
        headers = chess.pgn.read_game(io.StringIO(pgn)).headers
        records.append(
            {
                "id": headers.get("GameId", f"game-{index}"),
                "createdAt": 1_704_110_400_000 + index,
                "pgn": pgn,
            }
        )
    return "\n".join(json.dumps(record) for record in records)


def test_imports_streamed_atomic_games_through_existing_storage_path() -> None:
    session = FakeSession(FakeResponse(200, _ndjson(_pgn("Alice"))))
    client = LichessClient(session=session, api_token="secret-token")
    progress: list[ImportJobRecord] = []
    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    until = datetime(2024, 2, 1, tzinfo=timezone.utc)

    with Database(":memory:") as database:
        database.migrate()
        job = import_lichess_user_games(
            "alice",
            database,
            client=client,
            since=since,
            until=until,
            max_games=1,
            batch_size=1,
            on_progress=progress.append,
        )
        games = database.connection.execute(
            "SELECT source_kind, source_game_id, played_at FROM imported_games"
        ).fetchall()
        positions = database.connection.execute("SELECT COUNT(*) FROM imported_positions").fetchone()[0]

    assert job.status == "completed"
    assert job.total_games == 1
    assert job.processed_games == 1
    assert job.imported_games == 1
    assert job.skipped_games == 0
    assert job.positions_added == 1
    assert games[0]["source_kind"] == "lichess_api"
    assert games[0]["source_game_id"] == "game-Alice"
    assert games[0]["played_at"] is not None
    assert positions == 1
    assert progress[-1].status == "completed"
    assert session.calls[0][1]["params"]["max"] == 1


def test_malformed_streamed_pgn_fails_after_preserving_prior_atomic_import() -> None:
    malformed = (
        '[Event "Bad"]\n[Variant "Atomic"]\n[White "Bad"]\n[Black "Bob"]\n'
        '[Result "*"]\n[UTCDate "2024.01.02"]\n[UTCTime "12:00:00"]\n\n1. e2e5 *\n'
    )
    session = FakeSession(FakeResponse(200, _ndjson(_pgn("Alice"), malformed)))
    client = LichessClient(session=session, api_token="secret-token")

    with Database(":memory:") as database:
        database.migrate()
        job = import_lichess_user_games(
            "alice",
            database,
            client=client,
            max_games=2,
            batch_size=1,
        )
        games = database.connection.execute(
            "SELECT source_kind, source_game_id, played_at FROM imported_games"
        ).fetchall()
        positions = database.connection.execute("SELECT COUNT(*) FROM imported_positions").fetchone()[0]

    assert job.status == "failed"
    assert job.total_games == 2
    assert job.processed_games == 1
    assert job.imported_games == 1
    assert job.skipped_games == 0
    assert job.positions_added == 1
    assert job.error is not None
    assert "game-1" in job.error
    assert "atomic_games_yielded=1" in job.error
    assert games[0]["source_kind"] == "lichess_api"
    assert games[0]["source_game_id"] == "game-Alice"
    assert games[0]["played_at"] is not None
    assert positions == 1
    assert session.calls[0][1]["params"]["max"] == 2


def test_cancellation_marks_job_cancelled() -> None:
    session = FakeSession(
        FakeResponse(200, _ndjson(_pgn("Alice"), _pgn("Bob", "d2d4", day=2)))
    )
    client = LichessClient(session=session)
    cancel = threading.Event()

    def cancel_after_one(job: ImportJobRecord) -> None:
        if job.status == "running" and job.processed_games >= 1:
            cancel.set()

    with Database(":memory:") as database:
        database.migrate()
        job = import_lichess_user_games(
            "alice",
            database,
            client=client,
            batch_size=1,
            cancel_event=cancel,
            on_progress=cancel_after_one,
        )

    assert job.status == "cancelled"
    assert job.processed_games == 1
    assert job.imported_games == 1


def test_http_failure_marks_job_failed_without_token() -> None:
    client = LichessClient(session=FakeSession(FakeResponse(404)), api_token="secret-token")

    with Database(":memory:") as database:
        database.migrate()
        job = import_lichess_user_games("missing", database, client=client)

    assert job.status == "failed"
    assert job.error is not None
    assert "404" in job.error
    assert "secret-token" not in job.error
