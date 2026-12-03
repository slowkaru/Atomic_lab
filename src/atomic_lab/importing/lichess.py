from __future__ import annotations

import threading
import time
from collections.abc import Iterator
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
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LichessRateLimitError(LichessAPIError):
    def __init__(self, retry_after: float | None, *, status_code: int = 429) -> None:
        super().__init__(
            "Lichess rate limit reached; retry later or reduce the import size",
            status_code=status_code,
        )
        self.retry_after = retry_after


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


class _LineReader:
    def __init__(self, lines) -> None:
        self._lines = iter(lines)

    def readline(self) -> str:
        try:
            return next(self._lines) + "\n"
        except StopIteration:
            return ""


class LichessClient:
    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        api_token: str | None = None,
        base_url: str = "https://lichess.org",
        max_retries: int = 3,
        sleep=time.sleep,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        self._session = session or requests.Session()
        self._api_token = api_token
        self._base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self._sleep = sleep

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

        params: dict[str, object] = {
            "perfType": "atomic",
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
            "Accept": "application/x-chess-pgn",
            "User-Agent": "AtomicLab/0.1",
        }
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"

        if cancel_event is not None and cancel_event.is_set():
            return
        response = self._request(
            f"{self._base_url}/api/games/user/{quote(username, safe='')}",
            params=params,
            headers=headers,
        )
        try:
            with response:
                response.encoding = "utf-8"
                lines = _LineReader(response.iter_lines(decode_unicode=True))
                while True:
                    game = chess.pgn.read_game(lines)
                    if game is None:
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if game.headers.get("Variant", "").strip().lower() == "atomic":
                        yield game
        except requests.RequestException as exc:
            raise LichessAPIError(f"Lichess game stream failed: {exc}") from exc

    def _request(self, url: str, *, params: dict[str, object], headers: dict[str, str]):
        for attempt in range(self._max_retries + 1):
            try:
                response = self._session.get(
                    url,
                    params=params,
                    headers=headers,
                    stream=True,
                    timeout=(10, 60),
                )
            except requests.RequestException as exc:
                if attempt < self._max_retries:
                    self._sleep(float(2**attempt))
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
                self._sleep(retry_after if retry_after is not None else float(2**attempt))
                continue
            if response.status_code == 429:
                raise LichessRateLimitError(retry_after)
            raise LichessAPIError(
                f"Lichess API returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        raise LichessAPIError("Lichess request failed")
