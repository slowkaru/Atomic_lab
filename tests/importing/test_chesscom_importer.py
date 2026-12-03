from __future__ import annotations

from pathlib import Path

import requests

from atomic_lab.importing.chesscom import ChessComClient
from atomic_lab.importing.chesscom_importer import import_chesscom_user_games
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportRepository

from tests.review.test_pgn_atomic_regression import REAL_CHESSCOM_ATOMIC_PGN


class _FakeResponse:
    def __init__(self, payload: dict, *, status_code: int = 200) -> None:
        import json

        self._payload = payload
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self.content = json.dumps(payload).encode("utf-8")

    def json(self) -> dict:
        return self._payload

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeSession:
    def __init__(self, responses: dict[str, dict]) -> None:
        self._responses = responses

    def get(self, url: str, **_kwargs):
        return _FakeResponse(self._responses[url])


def test_chesscom_importer_estimates_and_imports_atomic_games_with_metadata(tmp_path: Path) -> None:
    archive_url = "https://api.chess.com/pub/player/alice/games/2026/11"
    archives_url = "https://api.chess.com/pub/player/alice/games/archives"
    atomic_pgn = """[Event "Live Chess"]
[Site "Chess.com"]
[White "Alice"]
[Black "Bob"]
[WhiteElo "1920"]
[BlackElo "1850"]
[TimeControl "180+2"]
[Result "1-0"]
[Variant "Atomic"]

1. Nf3 f6 2. Ne5 e6 3. Nxf7 1-0
"""
    standard_pgn = """[Event "Live Chess"]
[White "Alice"]
[Black "Bob"]
[Result "1-0"]

1. e4 e5 1-0
"""
    session = _FakeSession(
        {
            archives_url: {"archives": [archive_url]},
            archive_url: {
                "games": [
                    {
                        "url": "https://www.chess.com/game/live/1001",
                        "rules": "chess",
                        "pgn": standard_pgn,
                        "end_time": 1700000000,
                    },
                    {
                        "url": "https://www.chess.com/game/live/1002",
                        "rules": "atomic",
                        "pgn": atomic_pgn,
                        "time_control": "180+2",
                        "end_time": 1700000100,
                        "white": {"username": "Alice", "rating": 1920},
                        "black": {"username": "Bob", "rating": 1850},
                    },
                ]
            },
        }
    )
    client = ChessComClient(session=session)
    estimate = client.estimate_user_games("alice")
    assert estimate.source == "Chess.com"
    assert estimate.game_count == 2
    assert estimate.estimated_bytes is not None and estimate.estimated_bytes > 0

    with Database(tmp_path / "chesscom.db") as database:
        database.migrate()
        job = import_chesscom_user_games("alice", database, client=client)
        games = ImportRepository(database).list_imported_games(username="alice")

    assert job.status == "completed"
    assert job.imported_games == 1
    assert len(games) == 1
    assert games[0].source_kind == "chesscom_api"
    assert games[0].white_elo == "1920"
    assert games[0].black_elo == "1850"
    assert games[0].time_control == "180+2"


_ARCHIVE_URL = "https://api.chess.com/pub/player/alice/games/2026/11"
_ARCHIVES_URL = "https://api.chess.com/pub/player/alice/games/archives"


def _client_with_games(games: list[dict]) -> ChessComClient:
    return ChessComClient(
        session=_FakeSession({_ARCHIVES_URL: {"archives": [_ARCHIVE_URL]}, _ARCHIVE_URL: {"games": games}})
    )


def test_real_chesscom_2pc_atomic_pgn_imports(tmp_path: Path) -> None:
    """A real Chess.com 2PC Atomic PGN must import (not report zero games)."""
    client = _client_with_games(
        [
            {
                "url": "https://www.chess.com/variants/atomic/game/113899239",
                "rules": "atomic",
                "pgn": REAL_CHESSCOM_ATOMIC_PGN,
                "time_control": "10+0",
                "end_time": 1700000100,
            }
        ]
    )
    with Database(tmp_path / "cc.db") as database:
        database.migrate()
        job = import_chesscom_user_games("alice", database, client=client)
        games = ImportRepository(database).list_imported_games(limit=50)

    assert job.status == "completed"
    assert job.imported_games == 1
    assert len(games) == 1
    assert games[0].source_kind == "chesscom_api"
    # Variant/metadata preserved through the shared parser.
    assert games[0].white == "slowkaro"


def test_atomic_parse_failure_is_not_a_silent_zero_import(tmp_path: Path) -> None:
    """An Atomic game that cannot be parsed must fail, not report success with 0."""
    bad_2pc = (
        '[Event "Live"]\n[Variant "FFA"]\n'
        '[RuleVariants "Atomic EnPassant Play4Mate"]\n[StartFen4 "2PC"]\n\n'
        "1. e4 e5 1-0\n"  # standard coords are invalid in the 2PC preset
    )
    client = _client_with_games(
        [{"url": "u1", "rules": "atomic", "pgn": bad_2pc, "end_time": 1700000100}]
    )
    with Database(tmp_path / "cc.db") as database:
        database.migrate()
        job = import_chesscom_user_games("alice", database, client=client)
        games = ImportRepository(database).list_imported_games(limit=50)

    assert job.status == "failed"
    assert job.imported_games == 0
    assert job.error and "parsing failed" in job.error.lower()
    assert games == []


def test_no_atomic_games_reports_no_games_found(tmp_path: Path) -> None:
    """A user with only non-Atomic games yields a clear 'no games found' status."""
    standard_pgn = '[Event "Live"]\n[Variant "Standard"]\n\n1. e4 e5 1-0\n'
    client = _client_with_games(
        [{"url": "u2", "rules": "chess", "pgn": standard_pgn, "end_time": 1700000100}]
    )
    with Database(tmp_path / "cc.db") as database:
        database.migrate()
        job = import_chesscom_user_games("alice", database, client=client)

    assert job.status == "completed"
    assert job.imported_games == 0
    assert job.error and "no atomic games found" in job.error.lower()


def test_archive_download_failure_is_reported(tmp_path: Path) -> None:
    """A failed archive download must be reported as a failure, not zero success."""

    class _BoomSession:
        def get(self, url: str, **_kwargs):
            raise requests.RequestException("connection reset")

    client = ChessComClient(session=_BoomSession(), max_retries=0)
    with Database(tmp_path / "cc.db") as database:
        database.migrate()
        job = import_chesscom_user_games("alice", database, client=client)

    assert job.status == "failed"
    assert job.imported_games == 0
    assert job.error
