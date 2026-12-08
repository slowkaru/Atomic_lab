from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import datetime

from atomic_lab.importing.chesscom import ChessComClient, ChessComScanStats
from atomic_lab.importing.pgn_importer import played_at, store_atomic_game
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportJobRecord, ImportRepository


def import_chesscom_user_games(
    username: str,
    database: Database,
    *,
    client: ChessComClient | None = None,
    since: datetime | int | None = None,
    until: datetime | int | None = None,
    max_games: int | None = None,
    batch_size: int = 500,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[ImportJobRecord], None] | None = None,
) -> ImportJobRecord:
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    username = username.strip()
    if not username:
        raise ValueError("Chess.com username cannot be empty")

    repository = ImportRepository(database)
    job_id = repository.create_job(
        "chesscom_api",
        f"chesscom:{username}",
        total_games=max_games or 0,
    )
    processed = 0
    imported = 0
    skipped = 0
    positions_added = 0
    last_played_at: int | None = None

    def save(status: str, *, error: str | None = None) -> ImportJobRecord:
        repository.update_progress(
            job_id,
            processed_games=processed,
            imported_games=imported,
            skipped_games=skipped,
            positions_added=positions_added,
            status=status,
            checkpoint=json.dumps({"last_played_at": last_played_at}),
            error=error,
            total_games=max_games,
        )
        record = repository.get_job(job_id)
        if record is None:
            raise RuntimeError(f"Import job disappeared: {job_id}")
        if on_progress is not None:
            on_progress(record)
        return record

    try:
        save("running")
        if cancel_event is not None and cancel_event.is_set():
            return save("cancelled")
        active_client = client or ChessComClient()
        stats = ChessComScanStats()
        for game in active_client.export_games(
            username,
            since=since,
            until=until,
            max_games=max_games,
            cancel_event=cancel_event,
            stats=stats,
        ):
            stored, added = store_atomic_game(
                game,
                repository,
                job_id=job_id,
                source_kind="chesscom_api",
                source_game_id=game.headers.get("GameId"),
                bump_generation=False,
            )
            if stored:
                imported += 1
                positions_added += added
            else:
                skipped += 1
            processed += 1
            timestamp = played_at(game.headers)
            if timestamp is not None:
                last_played_at = timestamp if last_played_at is None else min(last_played_at, timestamp)
            if processed % batch_size == 0:
                save("running")
                repository.bump_explorer_generation()
        if cancel_event is not None and cancel_event.is_set():
            return save("cancelled")

        # Distinguish the real outcomes instead of reporting a successful import
        # that silently contains zero games.
        if imported > 0:
            return save("completed")
        if stats.parse_failed > 0:
            # Atomic games were found but none could be parsed: this is a failure,
            # never a successful zero-game import.
            return save(
                "failed",
                error=(
                    f"Unsupported or invalid Atomic PGN: parsing failed for "
                    f"{stats.parse_failed} of {stats.atomic_candidates} Atomic game(s); "
                    f"0 games imported (scanned {stats.games_seen} game(s) across "
                    f"{stats.archives} archive(s))."
                ),
            )
        # No Atomic games existed in the selected range: a genuine "no games found".
        return save(
            "completed",
            error=(
                f"No Atomic games found for {username} "
                f"(scanned {stats.games_seen} game(s) across {stats.archives} archive(s); "
                f"{stats.non_atomic} non-Atomic, {stats.empty_pgn} without PGN)."
            ),
        )
    except Exception as exc:
        return save("failed", error=str(exc))
    finally:
        try:
            repository.bump_explorer_generation()
        except Exception:
            pass
