from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import datetime

from atomic_lab.importing.lichess import LichessClient
from atomic_lab.importing.pgn_importer import played_at, store_atomic_game
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportJobRecord, ImportRepository


def import_lichess_user_games(
    username: str,
    database: Database,
    *,
    client: LichessClient | None = None,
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
        raise ValueError("Lichess username cannot be empty")

    repository = ImportRepository(database)
    job_id = repository.create_job(
        "lichess_api",
        f"lichess:{username}",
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
        active_client = client or LichessClient()
        for game in active_client.export_games(
            username,
            since=since,
            until=until,
            max_games=max_games,
            cancel_event=cancel_event,
        ):
            stored, added = store_atomic_game(
                game,
                repository,
                job_id=job_id,
                source_kind="lichess_api",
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
        return save("completed")
    except Exception as exc:
        return save("failed", error=str(exc))
    finally:
        try:
            repository.bump_explorer_generation()
        except Exception:
            pass
