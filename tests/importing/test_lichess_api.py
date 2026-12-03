from __future__ import annotations

from datetime import datetime, timezone

import pytest
import requests

from atomic_lab.importing.lichess import (
    LichessAPIError,
    LichessClient,
    LichessRateLimitError,
)


ATOMIC_PGN = '[Event "Atomic"]\n[Variant "Atomic"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *\n'
STANDARD_PGN = '[Event "Standard"]\n[Variant "Standard"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *\n'


class FakeResponse:
    def __init__(self, status_code: int, pgn: str = "", headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._pgn = pgn
        self.closed = False

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.closed = True

    def iter_lines(self, decode_unicode: bool = False):
        assert decode_unicode is True
        yield from self._pgn.splitlines()


class BrokenResponse(FakeResponse):
    def iter_lines(self, decode_unicode: bool = False):
        yield from super().iter_lines(decode_unicode=decode_unicode)
        raise requests.ConnectionError("connection dropped")


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs) -> FakeResponse:
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError("Unexpected HTTP request")
        return self.responses.pop(0)


def test_export_builds_atomic_request_and_streams_only_atomic_games() -> None:
    response = FakeResponse(200, ATOMIC_PGN + "\n\n" + STANDARD_PGN)
    session = FakeSession([response])
    client = LichessClient(session=session, api_token="secret-token")
    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    until = int(datetime(2024, 2, 1, tzinfo=timezone.utc).timestamp() * 1000)

    games = list(client.export_games("alice", since=since, until=until, max_games=2))

    assert len(games) == 1
    assert games[0].headers["Variant"] == "Atomic"
    url, kwargs = session.calls[0]
    assert url == "https://lichess.org/api/games/user/alice"
    assert kwargs["params"]["perfType"] == "atomic"
    assert kwargs["params"]["since"] == int(since.timestamp() * 1000)
    assert kwargs["params"]["until"] == until
    assert kwargs["params"]["max"] == 2
    assert kwargs["params"]["moves"] is True
    assert kwargs["params"]["tags"] is True
    assert kwargs["headers"]["Accept"] == "application/x-chess-pgn"
    assert kwargs["headers"]["Authorization"] == "Bearer secret-token"
    assert kwargs["stream"] is True
    assert response.closed


def test_rate_limit_is_retried_after_retry_after() -> None:
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "0"}),
            FakeResponse(200, ATOMIC_PGN),
        ]
    )
    sleeps: list[float] = []
    client = LichessClient(session=session, max_retries=2, sleep=sleeps.append)

    games = list(client.export_games("alice"))

    assert len(games) == 1
    assert len(session.calls) == 2
    assert sleeps == [0.0]


def test_server_errors_are_retried() -> None:
    session = FakeSession([FakeResponse(503), FakeResponse(200, ATOMIC_PGN)])
    sleeps: list[float] = []
    client = LichessClient(session=session, max_retries=1, sleep=sleeps.append)

    games = list(client.export_games("alice"))

    assert len(games) == 1
    assert len(session.calls) == 2
    assert sleeps == [1.0]


def test_rate_limit_error_is_clear_when_retries_are_exhausted() -> None:
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "0"}),
            FakeResponse(429, headers={"Retry-After": "0"}),
        ]
    )
    client = LichessClient(session=session, max_retries=1, sleep=lambda _: None)

    with pytest.raises(LichessRateLimitError) as caught:
        list(client.export_games("alice"))

    assert caught.value.status_code == 429
    assert caught.value.retry_after == 0.0


def test_http_errors_include_status_without_leaking_token() -> None:
    session = FakeSession([FakeResponse(404)])
    client = LichessClient(session=session, api_token="secret-token")

    with pytest.raises(LichessAPIError) as caught:
        list(client.export_games("missing-user"))

    assert caught.value.status_code == 404
    assert "secret-token" not in str(caught.value)


def test_mid_stream_network_errors_are_wrapped() -> None:
    session = FakeSession([BrokenResponse(200, ATOMIC_PGN)])
    client = LichessClient(session=session, api_token="secret-token")

    with pytest.raises(LichessAPIError, match="stream") as caught:
        list(client.export_games("alice"))

    assert "secret-token" not in str(caught.value)
