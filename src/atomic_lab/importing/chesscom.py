from __future__ import annotations

import io
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote

import chess
import chess.pgn
import requests

from atomic_lab.importing.lichess import ImportEstimate, _retry_after
from atomic_lab.review.pgn import PGNError, parse_pgn


class ChessComAPIError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ChessComRateLimitError(ChessComAPIError):
    def __init__(self, retry_after: float | None, *, status_code: int = 429) -> None:
        super().__init__(
            "Chess.com rate limit reached; retry later or reduce the import size",
            status_code=status_code,
        )
        self.retry_after = retry_after


@dataclass
class ChessComScanStats:
    """Counters describing what a Chess.com export scan actually observed.

    These let the importer distinguish "no Atomic games found" from a real
    failure (download/parse/insertion) instead of silently reporting a
    successful import that contains zero games.
    """

    archives: int = 0
    games_seen: int = 0
    atomic_candidates: int = 0
    non_atomic: int = 0
    empty_pgn: int = 0
    parse_failed: int = 0
    yielded: int = 0


def _seconds(value: datetime | int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value // 1000 if value > 10_000_000_000 else value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp())


def _archive_in_range(url: str, since_s: int | None, until_s: int | None) -> bool:
    parts = url.rstrip("/").split("/")
    if len(parts) < 2:
        return True
    try:
        year = int(parts[-2])
        month = int(parts[-1])
    except ValueError:
        return True
    month_start = int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp())
    if month == 12:
        next_month_start = int(datetime(year + 1, 1, 1, tzinfo=timezone.utc).timestamp())
    else:
        next_month_start = int(datetime(year, month + 1, 1, tzinfo=timezone.utc).timestamp())
    if since_s is not None and next_month_start <= since_s:
        return False
    if until_s is not None and month_start > until_s:
        return False
    return True


def _classify_chesscom_entry(entry: dict[str, object]) -> tuple[str, chess.pgn.Game | None]:
    """Classify one Chess.com API game entry.

    Returns ``(kind, game)`` where ``kind`` is one of:

    * ``"empty"``        - the entry carries no PGN text.
    * ``"non_atomic"``   - the game is a different variant (skipped, not an error).
    * ``"parse_failed"`` - the game is Atomic but its PGN is unsupported/invalid.
    * ``"ok"``           - a usable Atomic game (``game`` is populated).

    ``parse_failed`` is reported separately from ``non_atomic`` so an Atomic game
    that cannot be parsed is never silently dropped as if it did not exist.
    """
    rules = str(entry.get("rules", "")).strip().lower()
    pgn_text = str(entry.get("pgn") or "").strip()
    if not pgn_text:
        return "empty", None
    is_atomic = rules == "atomic" or "atomic" in pgn_text.lower()
    if not is_atomic:
        return "non_atomic", None

    # Parse via our unified PGN parser (handles both standard Atomic and Chess.com 2PC Variants)
    try:
        parsed = parse_pgn(pgn_text)
    except PGNError:
        return "parse_failed", None

    # Reconstruct chess.pgn.Game from normalized PGN
    game = chess.pgn.read_game(io.StringIO(parsed.pgn))
    if game is None:
        return "parse_failed", None

    white_info = entry.get("white") if isinstance(entry.get("white"), dict) else {}
    black_info = entry.get("black") if isinstance(entry.get("black"), dict) else {}
    if white_info.get("username"):
        game.headers["White"] = str(white_info["username"])
    if white_info.get("rating") is not None:
        game.headers["WhiteElo"] = str(white_info["rating"])
    if black_info.get("username"):
        game.headers["Black"] = str(black_info["username"])
    if black_info.get("rating") is not None:
        game.headers["BlackElo"] = str(black_info["rating"])
    if entry.get("time_control"):
        game.headers["TimeControl"] = str(entry["time_control"])
    if entry.get("url"):
        game.headers["Site"] = str(entry["url"])
        game.headers["GameId"] = str(entry["url"]).rstrip("/").split("/")[-1]
    end_time = entry.get("end_time")
    if isinstance(end_time, int):
        dt = datetime.fromtimestamp(end_time, tz=timezone.utc)
        game.headers["UTCDate"] = dt.strftime("%Y.%m.%d")
        game.headers["UTCTime"] = dt.strftime("%H:%M:%S")
    game.headers["Variant"] = "Atomic"
    return "ok", game


def _game_from_chesscom_entry(entry: dict[str, object]) -> chess.pgn.Game | None:
    """Backward-compatible helper returning only a usable Atomic game (or None)."""
    kind, game = _classify_chesscom_entry(entry)
    return game if kind == "ok" else None


class ChessComClient:
    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        base_url: str = "https://api.chess.com",
        max_retries: int = 3,
        sleep=time.sleep,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        self._session = session or requests.Session()
        self._base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self._sleep = sleep

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "User-Agent": "AtomicLab/0.1 (Python requests)",
        }

    def _archives(
        self,
        username: str,
        *,
        since: datetime | int | None = None,
        until: datetime | int | None = None,
    ) -> list[str]:
        since_s = _seconds(since)
        until_s = _seconds(until)
        url = f"{self._base_url}/pub/player/{quote(username.lower(), safe='')}/games/archives"
        response = self._request(url)
        try:
            with response:
                data = response.json()
        except (ValueError, requests.RequestException) as exc:
            raise ChessComAPIError(f"Failed to read Chess.com archives: {exc}") from exc
        archives = [str(item) for item in data.get("archives", [])]
        filtered = [u for u in archives if _archive_in_range(u, since_s, until_s)]
        filtered.reverse()
        return filtered

    def estimate_user_games(
        self,
        username: str,
        *,
        since: datetime | int | None = None,
        until: datetime | int | None = None,
        max_games: int | None = None,
    ) -> ImportEstimate:
        username = username.strip()
        if not username:
            raise ValueError("Chess.com username cannot be empty")
        archives = self._archives(username, since=since, until=until)
        if not archives:
            return ImportEstimate(
                username=username,
                source="Chess.com",
                game_count=0,
                estimated_bytes=0,
                note="No monthly archives in the selected date range.",
            )

        # Sample the newest archive to estimate average games/month and payload size
        sample_resp = self._request(archives[0])
        try:
            with sample_resp:
                raw_bytes = len(sample_resp.content)
                sample_games = sample_resp.json().get("games", [])
        except (ValueError, requests.RequestException) as exc:
            raise ChessComAPIError(f"Failed to inspect Chess.com archive: {exc}") from exc

        if len(archives) == 1:
            est_games = len(sample_games)
            est_bytes = raw_bytes
        else:
            avg_games = max(1, len(sample_games))
            est_games = avg_games * len(archives)
            est_bytes = max(raw_bytes, avg_games * 2200) * len(archives)

        if max_games is not None and est_games > max_games:
            ratio = max_games / max(1, est_games)
            est_games = max_games
            est_bytes = int(est_bytes * ratio)

        return ImportEstimate(
            username=username,
            source="Chess.com",
            game_count=est_games,
            estimated_bytes=est_bytes,
            note=f"Estimated across {len(archives)} monthly archive(s); Atomic games will be filtered during import.",
        )

    def export_games(
        self,
        username: str,
        *,
        since: datetime | int | None = None,
        until: datetime | int | None = None,
        max_games: int | None = None,
        cancel_event: threading.Event | None = None,
        stats: ChessComScanStats | None = None,
    ) -> Iterator[chess.pgn.Game]:
        username = username.strip()
        if not username:
            raise ValueError("Chess.com username cannot be empty")
        since_s = _seconds(since)
        until_s = _seconds(until)
        if since_s is not None and until_s is not None and since_s > until_s:
            raise ValueError("since cannot be later than until")
        if max_games is not None and max_games < 1:
            raise ValueError("max_games must be at least 1")

        archives = self._archives(username, since=since, until=until)
        if stats is not None:
            stats.archives = len(archives)
        yielded = 0
        for archive_url in archives:
            if cancel_event is not None and cancel_event.is_set():
                return
            response = self._request(archive_url)
            try:
                with response:
                    games = response.json().get("games", [])
            except (ValueError, requests.RequestException) as exc:
                raise ChessComAPIError(f"Chess.com download failed for archive {archive_url}: {exc}") from exc

            for entry in reversed(games):
                if cancel_event is not None and cancel_event.is_set():
                    return
                if not isinstance(entry, dict):
                    continue
                end_time = entry.get("end_time")
                if isinstance(end_time, int):
                    if since_s is not None and end_time < since_s:
                        continue
                    if until_s is not None and end_time > until_s:
                        continue
                if stats is not None:
                    stats.games_seen += 1
                kind, game = _classify_chesscom_entry(entry)
                if stats is not None:
                    if kind == "non_atomic":
                        stats.non_atomic += 1
                    elif kind == "empty":
                        stats.empty_pgn += 1
                    elif kind == "parse_failed":
                        stats.atomic_candidates += 1
                        stats.parse_failed += 1
                if kind != "ok" or game is None:
                    continue
                if stats is not None:
                    stats.atomic_candidates += 1
                yield game
                yielded += 1
                if stats is not None:
                    stats.yielded += 1
                if max_games is not None and yielded >= max_games:
                    return

    def _request(self, url: str):
        headers = self._headers()
        for attempt in range(self._max_retries + 1):
            try:
                response = self._session.get(
                    url,
                    headers=headers,
                    timeout=(10, 60),
                )
            except requests.RequestException as exc:
                if attempt < self._max_retries:
                    self._sleep(float(2**attempt))
                    continue
                raise ChessComAPIError(f"Chess.com request failed: {exc}") from exc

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
                raise ChessComRateLimitError(retry_after)
            raise ChessComAPIError(
                f"Chess.com API returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        raise ChessComAPIError("Chess.com request failed")
