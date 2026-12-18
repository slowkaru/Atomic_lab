from __future__ import annotations

import io
import json
import threading
import time
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import chess
import chess.pgn
import requests


@dataclass(frozen=True)
class ImportEstimate:
    username: str
    source: str
    game_count: int | None
    estimated_bytes: int | None
    note: str = ""


def format_byte_size(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "Unknown"
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.1f} GB"


class LichessAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        offending_game_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.offending_game_id = offending_game_id


class LichessRateLimitError(LichessAPIError):
    def __init__(self, retry_after: float | None, *, status_code: int = 429) -> None:
        super().__init__(
            "Lichess rate limit reached (HTTP 429); retry later or reduce the import size",
            status_code=status_code,
        )
        self.retry_after = retry_after


@dataclass(frozen=True)
class LichessGameRecord:
    """One validated user-game record; ``created_at`` is Unix milliseconds."""

    game_id: str
    created_at: int
    pgn: str


class LichessPartialStreamError(LichessAPIError):
    """A stream failure with separate raw-record and processed-PGN progress.

    ``yielded_count`` and ``last_game_id``/``last_created_at`` retain their
    NDJSON meaning. ``processed_record_count`` and ``last_processed_*`` refer
    only to PGN records successfully parsed before the failure.
    """

    def __init__(
        self,
        message: str,
        *,
        yielded_count: int,
        last_game_id: str | None,
        last_created_at: int | None,
        retryable: bool,
        parsed_game_count: int = 0,
        atomic_games_yielded: int = 0,
        offending_game_id: str | None = None,
        last_processed_game_id: str | None = None,
        last_processed_created_at: int | None = None,
    ) -> None:
        super().__init__(message, offending_game_id=offending_game_id)
        # yielded_count tracks validated NDJSON records, not imported PGN games.
        self.yielded_count = yielded_count
        self.last_game_id = last_game_id
        self.last_created_at = last_created_at
        self.retryable = retryable
        self.parsed_game_count = parsed_game_count
        self.processed_record_count = parsed_game_count
        self.atomic_games_yielded = atomic_games_yielded
        self.last_processed_game_id = last_processed_game_id
        self.last_processed_created_at = last_processed_created_at


def _milliseconds(value: datetime | int | None) -> int | None:
    if value is None or isinstance(value, int):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp() * 1000)


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())


class LichessClient:
    _STREAM_CHUNK_SIZE = 8192
    _MAX_NDJSON_LINE_BYTES = 16 * 1024 * 1024
    _STREAM_READ_TIMEOUT_SECONDS = 5

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        api_token: str | None = None,
        base_url: str = "https://lichess.org",
        max_retries: int = 3,
        sleep=None,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        self._session = session or requests.Session()
        self._api_token = api_token
        self._base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self._sleep = sleep or time.sleep
        self._default_sleep = sleep is None
        self._export_lock = threading.Lock()

    def estimate_user_games(
        self,
        username: str,
        *,
        max_games: int | None = None,
    ) -> ImportEstimate:
        username = username.strip()
        if not username:
            raise ValueError("Lichess username cannot be empty")
        headers = {
            "Accept": "application/json",
            "User-Agent": "AtomicLab/0.1",
        }
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"
        response = self._request(
            f"{self._base_url}/api/user/{quote(username, safe='')}",
            params={},
            headers=headers,
        )
        try:
            with response:
                data = response.json()
        except (ValueError, requests.RequestException) as exc:
            raise LichessAPIError(f"Failed to read Lichess profile for {username}: {exc}") from exc

        atomic_games = int(data.get("perfs", {}).get("atomic", {}).get("games", 0) or 0)
        count = min(atomic_games, max_games) if max_games is not None else atomic_games
        estimated_bytes = count * 1150
        return ImportEstimate(
            username=data.get("username", username),
            source="Lichess",
            game_count=count,
            estimated_bytes=estimated_bytes,
            note=f"Total Atomic games on Lichess: {atomic_games}",
        )

    def export_games(
        self,
        username: str,
        *,
        since: datetime | int | None = None,
        until: datetime | int | None = None,
        max_games: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[chess.pgn.Game]:
        username = username.strip()
        if not username:
            raise ValueError("Lichess username cannot be empty")
        since_ms = _milliseconds(since)
        until_ms = _milliseconds(until)
        if since_ms is not None and until_ms is not None and since_ms > until_ms:
            raise ValueError("since cannot be later than until")
        if max_games is not None and max_games < 1:
            raise ValueError("max_games must be at least 1")

        records = self.iter_user_games(
            username,
            since=since,
            until=until,
            max_games=max_games,
            cancel_event=cancel_event,
        )
        records_yielded = 0
        parsed_game_count = 0
        atomic_games_yielded = 0
        last_processed_game_id: str | None = None
        last_processed_created_at: int | None = None

        def reject_pgn(record: LichessGameRecord, detail: str) -> LichessPartialStreamError:
            return LichessPartialStreamError(
                f"Invalid PGN for Lichess game {record.game_id!r} "
                f"(ndjson_records_yielded={records_yielded}, "
                f"processed_record_count={parsed_game_count}, "
                f"last_processed_game_id={last_processed_game_id!r}, "
                f"last_processed_created_at={last_processed_created_at!r}, "
                f"offending_game_id={record.game_id!r}, "
                f"parsed_pgn_games={parsed_game_count}, "
                f"atomic_games_yielded={atomic_games_yielded}, "
                f"last_ndjson_game_id={record.game_id!r}, "
                f"last_ndjson_created_at={record.created_at}, retryable=False): {detail}",
                yielded_count=records_yielded,
                last_game_id=record.game_id,
                last_created_at=record.created_at,
                retryable=False,
                parsed_game_count=parsed_game_count,
                atomic_games_yielded=atomic_games_yielded,
                offending_game_id=record.game_id,
                last_processed_game_id=last_processed_game_id,
                last_processed_created_at=last_processed_created_at,
            )

        try:
            for record in records:
                records_yielded += 1
                try:
                    game = chess.pgn.read_game(io.StringIO(record.pgn))
                except ValueError as exc:
                    raise reject_pgn(record, str(exc)) from exc
                if game is None:
                    raise reject_pgn(record, "PGN parser returned no game")
                if game.errors:
                    raise reject_pgn(record, str(game.errors[0]))
                if game.end().ply() == 0 and all(
                    game.headers.get(header) == placeholder
                    for header, placeholder in (
                        ("Event", "?"),
                        ("White", "?"),
                        ("Black", "?"),
                        ("Date", "????.??.??"),
                    )
                ):
                    raise reject_pgn(record, "PGN contains no game moves or identifying headers")
                parsed_game_count += 1
                last_processed_game_id = record.game_id
                last_processed_created_at = record.created_at
                game.headers["GameId"] = record.game_id
                if game.headers.get("Variant", "").strip().lower() == "atomic":
                    atomic_games_yielded += 1
                    yield game
        except LichessPartialStreamError as exc:
            raise LichessPartialStreamError(
                f"{exc} (ndjson_records_yielded={exc.yielded_count}, "
                f"processed_record_count={parsed_game_count}, "
                f"last_processed_game_id={last_processed_game_id!r}, "
                f"last_processed_created_at={last_processed_created_at!r}, "
                f"offending_game_id={exc.offending_game_id!r}, "
                f"atomic_games_yielded={atomic_games_yielded})",
                yielded_count=exc.yielded_count,
                last_game_id=exc.last_game_id,
                last_created_at=exc.last_created_at,
                retryable=exc.retryable,
                parsed_game_count=parsed_game_count,
                atomic_games_yielded=atomic_games_yielded,
                offending_game_id=exc.offending_game_id,
                last_processed_game_id=last_processed_game_id,
                last_processed_created_at=last_processed_created_at,
            ) from exc
        finally:
            records.close()

    def iter_user_games(
        self,
        username: str,
        *,
        since: datetime | int | None = None,
        until: datetime | int | None = None,
        max_games: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Generator[LichessGameRecord, None, None]:
        """Stream validated Lichess NDJSON records, including each game's PGN.

        Memory use is bounded by the current line and its transient parse copies;
        prior records are never retained. A socket read can block until the
        configured five-second read timeout; cancellation closes the response
        as soon as the read returns.
        """
        username = username.strip()
        if not username:
            raise ValueError("Lichess username cannot be empty")
        since_ms = _milliseconds(since)
        until_ms = _milliseconds(until)
        if since_ms is not None and until_ms is not None and since_ms > until_ms:
            raise ValueError("since cannot be later than until")
        if max_games is not None and max_games < 1:
            raise ValueError("max_games must be at least 1")
        if cancel_event is not None and cancel_event.is_set():
            return

        params: dict[str, object] = {
            "perfType": "atomic",
            "pgnInJson": True,
            "moves": True,
            "tags": True,
            "clocks": False,
            "evals": False,
            "ongoing": False,
            "finished": True,
            "sort": "dateDesc",
        }
        if since_ms is not None:
            params["since"] = since_ms
        if until_ms is not None:
            params["until"] = until_ms
        if max_games is not None:
            params["max"] = max_games
        headers = {
            "Accept": "application/x-ndjson",
            "User-Agent": "AtomicLab/0.1",
        }
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"

        while not self._acquire_export_lock(cancel_event):
            if cancel_event is not None and cancel_event.is_set():
                return
        try:
            response = self._request(
                f"{self._base_url}/api/games/user/{quote(username, safe='')}",
                params=params,
                headers=headers,
                cancel_event=cancel_event,
                timeout=(5, self._STREAM_READ_TIMEOUT_SECONDS),
            )
            if response is None:
                return
            yielded_count = 0
            last_game_id = None
            last_created_at = None
            line_number = 0
            pending = bytearray()
            with response:
                try:
                    for chunk in response.iter_content(
                        chunk_size=self._STREAM_CHUNK_SIZE,
                        decode_unicode=False,
                    ):
                        if cancel_event is not None and cancel_event.is_set():
                            return
                        if not chunk:
                            continue
                        pending.extend(chunk)
                        while True:
                            newline = pending.find(b"\n")
                            if newline < 0:
                                break
                            if newline > self._MAX_NDJSON_LINE_BYTES:
                                raise LichessAPIError(
                                    "Lichess game record exceeds the 16 MiB NDJSON line limit"
                                )
                            line = bytes(pending[:newline])
                            del pending[: newline + 1]
                            line_number += 1
                            record = self._parse_game_record(line, line_number)
                            if record is None:
                                continue
                            yielded_count += 1
                            last_game_id = record.game_id
                            last_created_at = record.created_at
                            yield record
                            if cancel_event is not None and cancel_event.is_set():
                                return
                        if len(pending) > self._MAX_NDJSON_LINE_BYTES:
                            raise LichessAPIError(
                                "Lichess game record exceeds the 16 MiB NDJSON line limit"
                            )
                    if pending and (cancel_event is None or not cancel_event.is_set()):
                        if len(pending) > self._MAX_NDJSON_LINE_BYTES:
                            raise LichessAPIError(
                                "Lichess game record exceeds the 16 MiB NDJSON line limit"
                            )
                        line_number += 1
                        record = self._parse_game_record(bytes(pending), line_number)
                        if record is not None:
                            yielded_count += 1
                            last_game_id = record.game_id
                            last_created_at = record.created_at
                            yield record
                except LichessAPIError as exc:
                    raise LichessPartialStreamError(
                        f"Lichess game stream rejected a record after {yielded_count} "
                        f"records (last_game_id={last_game_id!r}, "
                        f"last_created_at={last_created_at!r}, "
                        f"offending_game_id={exc.offending_game_id!r}, retryable=False): {exc}",
                        yielded_count=yielded_count,
                        last_game_id=last_game_id,
                        last_created_at=last_created_at,
                        retryable=False,
                        offending_game_id=exc.offending_game_id,
                    ) from exc
                except requests.RequestException as exc:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    retryable = not isinstance(exc, requests.exceptions.SSLError)
                    raise LichessPartialStreamError(
                        f"Lichess game stream failed after {yielded_count} records "
                        f"(last_game_id={last_game_id!r}, "
                        f"last_created_at={last_created_at!r}, "
                        f"retryable={retryable}): {exc}",
                        yielded_count=yielded_count,
                        last_game_id=last_game_id,
                        last_created_at=last_created_at,
                        retryable=retryable,
                    ) from exc
        finally:
            self._export_lock.release()

    @staticmethod
    def _parse_game_record(line: bytes, line_number: int) -> LichessGameRecord | None:
        if not line.strip():
            return None
        try:
            data = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LichessAPIError(
                f"Invalid Lichess NDJSON at record line {line_number}: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise LichessAPIError(
                f"Invalid Lichess game record at line {line_number}: expected an object"
            )
        game_id = data.get("id")
        created_at = data.get("createdAt")
        pgn = data.get("pgn")
        offending_game_id = (
            game_id if isinstance(game_id, str) and game_id.strip() else None
        )
        if not isinstance(game_id, str) or not game_id.strip():
            raise LichessAPIError(
                f"Invalid Lichess game record at line {line_number}: missing string id"
            )
        if isinstance(created_at, bool) or not isinstance(created_at, int) or created_at < 0:
            raise LichessAPIError(
                f"Invalid Lichess game record at line {line_number}: "
                "missing non-negative integer createdAt"
            )
        if not isinstance(pgn, str) or not pgn.strip():
            raise LichessAPIError(
                f"Invalid Lichess game record at line {line_number}: missing string pgn",
                offending_game_id=offending_game_id,
            )
        return LichessGameRecord(game_id=game_id, created_at=created_at, pgn=pgn)

    def _acquire_export_lock(self, cancel_event: threading.Event | None) -> bool:
        if cancel_event is None:
            self._export_lock.acquire()
            return True
        while not cancel_event.is_set():
            if self._export_lock.acquire(timeout=0.1):
                return True
        return False

    def _wait(self, delay: float, cancel_event: threading.Event | None) -> bool:
        if delay <= 0:
            return cancel_event is None or not cancel_event.is_set()
        if cancel_event is None:
            self._sleep(delay)
            return True
        if self._default_sleep:
            return not cancel_event.wait(delay)
        remaining = delay
        while remaining > 0 and not cancel_event.is_set():
            interval = min(0.1, remaining)
            self._sleep(interval)
            remaining -= interval
        return not cancel_event.is_set()

    def _request(
        self,
        url: str,
        *,
        params: dict[str, object],
        headers: dict[str, str],
        cancel_event: threading.Event | None = None,
        timeout: tuple[float, float] = (10, 60),
    ):
        for attempt in range(self._max_retries + 1):
            if cancel_event is not None and cancel_event.is_set():
                return None
            try:
                response = self._session.get(
                    url,
                    params=params,
                    headers=headers,
                    stream=True,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                if attempt < self._max_retries:
                    if not self._wait(float(2**attempt), cancel_event):
                        return None
                    continue
                raise LichessAPIError(f"Lichess request failed: {exc}") from exc

            if response.status_code == 200:
                return response
            retry_after = _retry_after(response.headers.get("Retry-After"))
            retryable = response.status_code == 429 or 500 <= response.status_code < 600
            close = getattr(response, "close", None)
            if callable(close):
                close()
            if retryable and attempt < self._max_retries:
                delay = (
                    max(60.0, retry_after or 0.0)
                    if response.status_code == 429
                    else retry_after
                    if retry_after is not None
                    else float(2**attempt)
                )
                if not self._wait(delay, cancel_event):
                    return None
                continue
            if response.status_code == 429:
                raise LichessRateLimitError(retry_after)
            if response.status_code in {401, 403}:
                raise LichessAPIError(
                    f"Lichess authentication/authorization failed (HTTP {response.status_code})",
                    status_code=response.status_code,
                )
            raise LichessAPIError(
                f"Lichess API returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        raise LichessAPIError("Lichess request failed")
