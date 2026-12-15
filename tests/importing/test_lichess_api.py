from __future__ import annotations

import json
import threading
import tracemalloc
from datetime import datetime, timezone

import pytest
import requests

from atomic_lab.importing.lichess import (
    LichessAPIError,
    LichessClient,
    LichessPartialStreamError,
    LichessRateLimitError,
)


ATOMIC_PGN = '[Event "Atomic"]\n[Variant "Atomic"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *\n'
STANDARD_PGN = '[Event "Standard"]\n[Variant "Standard"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *\n'


def _record(game_id: str = "game-1", created_at: int = 1_700_000_000_000, pgn: str = ATOMIC_PGN):
    return {"id": game_id, "createdAt": created_at, "pgn": pgn}


def _line(data: dict[str, object]) -> bytes:
    return json.dumps(data, separators=(",", ":")).encode("utf-8") + b"\n"


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        body: bytes | str = b"",
        headers: dict[str, str] | None = None,
        *,
        chunks=None,
        failure: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self._chunks = chunks
        self._failure = failure
        self.closed = False
        self.chunks_read = 0

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def close(self) -> None:
        self.closed = True

    def iter_content(self, chunk_size: int, decode_unicode: bool = False):
        assert decode_unicode is False
        if self._chunks is not None:
            for chunk in self._chunks:
                self.chunks_read += 1
                yield chunk
        elif self._body:
            for start in range(0, len(self._body), chunk_size):
                self.chunks_read += 1
                yield self._body[start : start + chunk_size]
        if self._failure is not None:
            raise self._failure


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._lock = threading.Lock()

    def get(self, url: str, **kwargs) -> FakeResponse:
        with self._lock:
            self.calls.append((url, kwargs))
            if not self.responses:
                raise AssertionError("Unexpected HTTP request")
            return self.responses.pop(0)


def test_export_requests_ndjson_with_pgn_and_keeps_atomic_games_only() -> None:
    body = _line(
        _record(
            "atomic-id",
            pgn='[GameId "pgn-value"]\n' + ATOMIC_PGN,
        )
    ) + _line(_record("standard-id", pgn=STANDARD_PGN))
    response = FakeResponse(200, body)
    session = FakeSession([response])
    client = LichessClient(session=session, api_token="secret-token")
    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    until = int(datetime(2024, 2, 1, tzinfo=timezone.utc).timestamp() * 1000)

    games = list(client.export_games("alice", since=since, until=until, max_games=2))

    assert len(games) == 1
    assert games[0].headers["Variant"] == "Atomic"
    assert games[0].headers["GameId"] == "atomic-id"
    url, kwargs = session.calls[0]
    assert url == "https://lichess.org/api/games/user/alice"
    assert kwargs["params"]["perfType"] == "atomic"
    assert kwargs["params"]["pgnInJson"] is True
    assert kwargs["params"]["since"] == int(since.timestamp() * 1000)
    assert kwargs["params"]["until"] == until
    assert kwargs["params"]["max"] == 2
    assert kwargs["params"]["moves"] is True
    assert kwargs["params"]["tags"] is True
    assert kwargs["headers"]["Accept"] == "application/x-ndjson"
    assert kwargs["headers"]["Authorization"] == "Bearer secret-token"
    assert kwargs["stream"] is True
    assert kwargs["timeout"] == (5, LichessClient._STREAM_READ_TIMEOUT_SECONDS)
    assert response.closed


def test_user_game_ndjson_handles_split_lines_coalesced_records_and_blanks() -> None:
    first = _line(_record("split", 100))
    second = _line(_record("coalesced", 200))
    payload = b"\n" + first + b"\n" + second + b"\n"
    chunks = [payload[:7], payload[7:22], payload[22:55], payload[55:]]
    response = FakeResponse(200, chunks=chunks)
    client = LichessClient(session=FakeSession([response]))

    records = list(client.iter_user_games("alice"))

    assert [(record.game_id, record.created_at) for record in records] == [
        ("split", 100),
        ("coalesced", 200),
    ]
    assert all(record.pgn == ATOMIC_PGN for record in records)
    assert response.closed


def test_closing_legacy_export_iterator_closes_ndjson_response() -> None:
    response = FakeResponse(
        200,
        _line(_record("first")) + _line(_record("second")),
    )
    client = LichessClient(session=FakeSession([response]))
    games = client.export_games("alice")

    assert next(games).headers["GameId"] == "first"
    games.close()

    assert response.closed


def test_malformed_first_pgn_fails_with_offending_game_and_progress() -> None:
    bad_pgn = "not a PGN at all"
    response = FakeResponse(200, _line(_record("bad-first", 42, bad_pgn)))
    client = LichessClient(session=FakeSession([response]))

    with pytest.raises(LichessPartialStreamError, match="no game moves or identifying headers") as caught:
        list(client.export_games("alice"))

    error = caught.value
    assert error.yielded_count == 1
    assert error.last_game_id == "bad-first"
    assert error.last_created_at == 42
    assert error.parsed_game_count == 0
    assert error.processed_record_count == 0
    assert error.last_processed_game_id is None
    assert error.last_processed_created_at is None
    assert error.atomic_games_yielded == 0
    assert error.offending_game_id == "bad-first"
    assert error.retryable is False
    assert response.closed


def test_malformed_pgn_after_atomic_game_reports_partial_export_progress() -> None:
    bad_pgn = '[Event "Broken"]\n[Variant "Atomic"]\n\n1. e2e5 *\n'
    response = FakeResponse(
        200,
        _line(_record("last-good", 42)) + _line(_record("bad-after", 43, bad_pgn)),
    )
    client = LichessClient(session=FakeSession([response]))
    games = client.export_games("alice")

    assert next(games).headers["GameId"] == "last-good"
    with pytest.raises(LichessPartialStreamError, match="bad-after") as caught:
        next(games)

    error = caught.value
    assert error.yielded_count == 2
    assert error.last_game_id == "bad-after"
    assert error.last_created_at == 43
    assert error.parsed_game_count == 1
    assert error.processed_record_count == 1
    assert error.last_processed_game_id == "last-good"
    assert error.last_processed_created_at == 42
    assert error.atomic_games_yielded == 1
    assert error.offending_game_id == "bad-after"
    assert error.retryable is False
    assert response.closed


@pytest.mark.parametrize("pgn", [None, ""])
def test_missing_or_blank_pgn_preserves_prior_success_and_offending_id(pgn) -> None:
    invalid_record = {"id": "bad-pgn", "createdAt": 43, "pgn": pgn}
    response = FakeResponse(
        200,
        _line(_record("last-good", 42)) + _line(invalid_record),
    )
    client = LichessClient(session=FakeSession([response]))
    games = client.export_games("alice")

    assert next(games).headers["GameId"] == "last-good"
    with pytest.raises(LichessPartialStreamError, match="bad-pgn") as caught:
        next(games)

    error = caught.value
    assert error.yielded_count == 1
    assert error.last_game_id == "last-good"
    assert error.last_created_at == 42
    assert error.processed_record_count == 1
    assert error.last_processed_game_id == "last-good"
    assert error.last_processed_created_at == 42
    assert error.offending_game_id == "bad-pgn"
    assert error.retryable is False
    assert response.closed


def test_none_from_pgn_parser_is_a_nonretryable_partial_stream_error(monkeypatch) -> None:
    response = FakeResponse(200, _line(_record("no-game", 44, "nonempty but unparsable")))
    client = LichessClient(session=FakeSession([response]))
    monkeypatch.setattr("atomic_lab.importing.lichess.chess.pgn.read_game", lambda _stream: None)

    with pytest.raises(LichessPartialStreamError, match="parser returned no game") as caught:
        list(client.export_games("alice"))

    assert caught.value.yielded_count == 1
    assert caught.value.last_game_id == "no-game"
    assert caught.value.offending_game_id == "no-game"
    assert caught.value.retryable is False
    assert response.closed


def test_invalid_json_record_fails_clearly_and_closes_response() -> None:
    response = FakeResponse(200, b"{not-json}\n")
    session = FakeSession([response])
    client = LichessClient(session=session)

    with pytest.raises(LichessPartialStreamError, match="Invalid Lichess NDJSON") as caught:
        list(client.iter_user_games("alice"))

    assert caught.value.yielded_count == 0
    assert caught.value.last_game_id is None
    assert caught.value.last_created_at is None
    assert caught.value.retryable is False
    assert len(session.calls) == 1
    assert response.closed


@pytest.mark.parametrize(
    ("record", "message"),
    [
        ({"createdAt": 1, "pgn": ATOMIC_PGN}, "missing string id"),
        ({"id": "id", "pgn": ATOMIC_PGN}, "createdAt"),
        ({"id": "id", "createdAt": 1}, "missing string pgn"),
    ],
)
def test_required_user_game_fields_are_validated(record, message: str) -> None:
    response = FakeResponse(200, _line(record))
    session = FakeSession([response])
    client = LichessClient(session=session)

    with pytest.raises(LichessPartialStreamError, match=message) as caught:
        list(client.iter_user_games("alice"))

    assert caught.value.yielded_count == 0
    assert caught.value.last_game_id is None
    assert caught.value.last_created_at is None
    assert caught.value.retryable is False
    assert len(session.calls) == 1
    assert response.closed


@pytest.mark.parametrize(
    ("invalid_line", "message", "offending_game_id"),
    [
        (b"{not-json}\n", "Invalid Lichess NDJSON at record line 2", None),
        (_line({"id": "missing-pgn", "createdAt": 99}), "missing string pgn", "missing-pgn"),
    ],
)
def test_protocol_failure_after_yield_reports_partial_stream_metadata(
    invalid_line: bytes, message: str, offending_game_id: str | None
) -> None:
    response = FakeResponse(
        200,
        chunks=[_line(_record("last-good", 42)), invalid_line],
    )
    session = FakeSession([response, FakeResponse(200, _line(_record("must-not-retry")))])
    client = LichessClient(session=session, max_retries=3)
    stream = client.iter_user_games("alice")

    assert next(stream).game_id == "last-good"
    with pytest.raises(LichessPartialStreamError, match=message) as caught:
        next(stream)

    assert caught.value.yielded_count == 1
    assert caught.value.last_game_id == "last-good"
    assert caught.value.last_created_at == 42
    assert caught.value.retryable is False
    assert caught.value.offending_game_id == offending_game_id
    assert len(session.calls) == 1
    assert response.closed


def test_mid_stream_transport_failure_reports_last_yielded_record() -> None:
    first_line = _line(_record("last-good", 42))

    def chunks():
        yield first_line
        raise requests.ConnectionError("connection dropped")

    response = FakeResponse(200, chunks=chunks())
    session = FakeSession([response])
    client = LichessClient(session=session, max_retries=3)
    stream = client.iter_user_games("alice")

    assert next(stream).game_id == "last-good"
    with pytest.raises(LichessPartialStreamError, match="after 1 records") as caught:
        next(stream)

    assert caught.value.yielded_count == 1
    assert caught.value.last_game_id == "last-good"
    assert caught.value.last_created_at == 42
    assert caught.value.retryable is True
    assert len(session.calls) == 1
    assert response.closed


@pytest.mark.parametrize(("retry_after", "expected_wait"), [("0", 60.0), ("75", 75.0)])
def test_rate_limit_waits_at_least_sixty_seconds_and_honors_longer_header(
    retry_after: str, expected_wait: float
) -> None:
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": retry_after}),
            FakeResponse(200, _line(_record())),
        ]
    )
    waits: list[float] = []
    client = LichessClient(session=session, max_retries=1, sleep=waits.append)

    records = list(client.iter_user_games("alice"))

    assert len(records) == 1
    assert sum(waits) == pytest.approx(expected_wait)
    assert len(session.calls) == 2


def test_server_errors_keep_exponential_retry_policy() -> None:
    session = FakeSession(
        [FakeResponse(503), FakeResponse(200, _line(_record()))]
    )
    waits: list[float] = []
    client = LichessClient(session=session, max_retries=1, sleep=waits.append)

    assert len(list(client.iter_user_games("alice"))) == 1
    assert len(session.calls) == 2
    assert waits == [1.0]


def test_rate_limit_error_is_clear_when_retry_budget_exhausted() -> None:
    responses = [
        FakeResponse(429, headers={"Retry-After": "0"}),
        FakeResponse(429, headers={"Retry-After": "0"}),
    ]
    session = FakeSession(responses)
    waits: list[float] = []
    client = LichessClient(session=session, max_retries=1, sleep=waits.append)

    with pytest.raises(LichessRateLimitError) as caught:
        list(client.iter_user_games("alice"))

    assert caught.value.status_code == 429
    assert caught.value.retry_after == 0.0
    assert sum(waits) == pytest.approx(60.0)
    assert all(response.closed for response in responses)


@pytest.mark.parametrize(("status", "message"), [(401, "authentication"), (403, "authentication")])
def test_authentication_errors_are_distinct(status: int, message: str) -> None:
    response = FakeResponse(status)
    client = LichessClient(session=FakeSession([response]), api_token="secret-token")

    with pytest.raises(LichessAPIError, match=message) as caught:
        list(client.iter_user_games("alice"))

    assert caught.value.status_code == status
    assert "secret-token" not in str(caught.value)
    assert response.closed


def test_http_errors_include_status_without_leaking_token() -> None:
    response = FakeResponse(404)
    client = LichessClient(session=FakeSession([response]), api_token="secret-token")

    with pytest.raises(LichessAPIError) as caught:
        list(client.iter_user_games("missing-user"))

    assert caught.value.status_code == 404
    assert "secret-token" not in str(caught.value)
    assert response.closed


def test_cancellation_during_rate_limit_wait_prevents_retry() -> None:
    cancel = threading.Event()
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "60"}),
            FakeResponse(200, _line(_record())),
        ]
    )
    waits: list[float] = []

    def cancel_on_first_wait(interval: float) -> None:
        waits.append(interval)
        cancel.set()

    client = LichessClient(session=session, max_retries=1, sleep=cancel_on_first_wait)

    assert list(client.iter_user_games("alice", cancel_event=cancel)) == []
    assert len(session.calls) == 1
    assert waits == [0.1]
    assert session.responses[0].closed is False


def test_cancellation_during_stream_closes_response_without_reading_more() -> None:
    cancel = threading.Event()
    produced = 0

    def chunks():
        nonlocal produced
        produced += 1
        yield _line(_record("first"))
        produced += 1
        yield _line(_record("second"))

    response = FakeResponse(200, chunks=chunks())
    client = LichessClient(session=FakeSession([response]))
    stream = client.iter_user_games("alice", cancel_event=cancel)

    assert next(stream).game_id == "first"
    cancel.set()
    assert list(stream) == []
    assert produced == 1
    assert response.closed


def test_exports_on_one_client_do_not_issue_concurrent_requests() -> None:
    first_response = FakeResponse(200, chunks=[_line(_record("first")), _line(_record("rest"))])
    second_response = FakeResponse(200, _line(_record("second")))
    session = FakeSession([first_response, second_response])
    client = LichessClient(session=session)
    first_stream = client.iter_user_games("alice")
    assert next(first_stream).game_id == "first"

    completed = threading.Event()
    result: list[str] = []

    def second_export() -> None:
        result.extend(record.game_id for record in client.iter_user_games("bob"))
        completed.set()

    worker = threading.Thread(target=second_export)
    worker.start()
    assert not completed.wait(0.1)
    assert len(session.calls) == 1
    first_stream.close()
    assert completed.wait(2)
    worker.join()

    assert result == ["second"]
    assert len(session.calls) == 2
    assert first_response.closed
    assert second_response.closed


def test_large_generated_stream_is_lazy_and_does_not_buffer_all_records() -> None:
    count = 10_000
    generated = 0

    def chunks():
        nonlocal generated
        for index in range(count):
            generated += 1
            yield _line(_record(f"id-{index}", index))

    response = FakeResponse(200, chunks=chunks())
    client = LichessClient(session=FakeSession([response]))
    stream = client.iter_user_games("alice")
    tracemalloc.start()
    try:
        first = next(stream)
        assert first.game_id == "id-0"
        assert generated == 1
        yielded = 1 + sum(1 for _ in stream)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert yielded == count
    assert generated == count
    assert peak < 4 * 1024 * 1024
    assert response.closed
