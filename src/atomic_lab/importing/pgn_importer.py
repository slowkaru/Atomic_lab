from __future__ import annotations

import hashlib
import io
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import chess
import chess.pgn
import chess.variant

from atomic_lab.config import (
    IMPORT_DISK_SAFETY_MARGIN,
    IMPORT_GROWTH_FACTOR,
    MAX_DATABASE_BYTES,
)
from atomic_lab.storage.backup import BackupError, check_import_admission
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    ImportJobRecord,
    ImportRepository,
    LichessChunkClaim,
)


class PGNImportError(RuntimeError):
    pass


class ImportAdmissionError(PGNImportError):
    """An import was refused before any game was stored (Phase 8 admission).

    Raised when the import would not fit in the available disk space or would
    exceed the configured storage limit. Subclasses :class:`PGNImportError` so
    existing import error handling keeps working; no game is ever stored, so
    already-committed user data is untouched and no partial transaction remains.
    """


@dataclass(frozen=True)
class _PreparedPGN:
    source_text: str
    source_record_sha256: str
    outcome: Literal["accepted", "filtered", "invalid"]
    headers: tuple[tuple[str, str], ...] = ()
    initial_fen: str | None = None
    positions: tuple[tuple[str, str], ...] = ()


def _require_import_admission(source: Path, database: Database) -> None:
    """Refuse an import up front when it cannot be admitted (Phase 8).

    Estimates the database growth from the source PGN size (deliberately
    pessimistic), then checks it against the free disk space and the optional
    configured storage limit before any game is stored. ``:memory:`` and a
    missing source have nothing to admit.
    """
    if str(database.path) == ":memory:" or not source.is_file():
        return
    try:
        database_bytes = database.path.stat().st_size if database.path.exists() else 0
    except OSError:
        database_bytes = 0
    try:
        check_import_admission(
            database.path.parent,
            source_bytes=source.stat().st_size,
            database_bytes=database_bytes,
            growth_factor=IMPORT_GROWTH_FACTOR,
            max_database_bytes=MAX_DATABASE_BYTES,
            safety_margin=IMPORT_DISK_SAFETY_MARGIN,
            operation="PGN import",
        )
    except BackupError as exc:
        raise ImportAdmissionError(str(exc)) from exc


def _iter_pgn_blocks(stream) -> list[str]:
    """Split a PGN stream containing Chess.com Variants 2PC games into individual game texts."""
    blocks: list[str] = []
    current: list[str] = []
    in_movetext = False
    for line in stream:
        stripped = line.strip()
        if stripped.startswith("[") and in_movetext:
            blocks.append("".join(current))
            current = [line]
            in_movetext = False
            continue
        if stripped and not stripped.startswith("[") and not stripped.startswith("%"):
            in_movetext = True
        current.append(line)
    if any(part.strip() for part in current):
        blocks.append("".join(current))
    return blocks


def _store_chesscom_2pc_text(
    pgn_text: str,
    repository: ImportRepository,
    *,
    job_id: int,
    source_kind: str,
    bump_generation: bool = True,
) -> tuple[bool, int]:
    # Chess.com 2PC ("Variants") exports use the same unified parser as every
    # other source; the original PGN text is preserved verbatim.
    return store_pgn_text(
        pgn_text,
        repository,
        job_id=job_id,
        source_kind=source_kind,
        bump_generation=bump_generation,
    )


def _checkpoint(path: Path, next_game: int) -> str:
    stat = path.stat()
    return json.dumps(
        {
            "version": 1,
            "next_game": next_game,
            "source_size": stat.st_size,
            "source_mtime_ns": stat.st_mtime_ns,
        }
    )


def _checkpoint_start(job: ImportJobRecord, path: Path) -> int:
    if not job.checkpoint:
        return 0
    try:
        data = json.loads(job.checkpoint)
    except (TypeError, json.JSONDecodeError) as exc:
        raise PGNImportError("Import checkpoint is invalid") from exc
    stat = path.stat()
    if (
        data.get("source_size") != stat.st_size
        or data.get("source_mtime_ns") != stat.st_mtime_ns
    ):
        raise PGNImportError("The source PGN file changed after the checkpoint was created")
    next_game = int(data.get("next_game", 0))
    if next_game < 0:
        raise PGNImportError("Import checkpoint has an invalid game offset")
    return next_game


def parse_atomic_game(game: chess.pgn.Game) -> tuple[str, list[tuple[str, str]]] | None:
    if game.errors:
        return None
    if game.headers.get("Variant", "").strip().lower() != "atomic":
        return None

    initial_fen = game.headers.get("FEN", chess.variant.AtomicBoard().fen())
    try:
        board = chess.variant.AtomicBoard(initial_fen)
    except ValueError:
        return None

    positions: list[tuple[str, str]] = []
    node = game
    while node.variations:
        node = node.variations[0]
        if node.move is None or node.move not in board.legal_moves:
            return None
        positions.append((board.fen(), node.move.uci()))
        board.push(node.move)
    return (initial_fen, positions) if positions else None


def game_hash(
    headers: chess.pgn.Headers,
    initial_fen: str,
    positions: list[tuple[str, str]],
) -> str:
    digest = hashlib.sha256()
    for name in ("Event", "Site", "Date", "White", "Black", "Result", "Variant"):
        digest.update(headers.get(name, "").encode("utf-8"))
        digest.update(b"\0")
    digest.update(initial_fen.encode("utf-8"))
    for fen, move in positions:
        digest.update(b"\0")
        digest.update(fen.encode("utf-8"))
        digest.update(b"\0")
        digest.update(move.encode("ascii"))
    return digest.hexdigest()


def played_at(headers: chess.pgn.Headers) -> int | None:
    date_value = headers.get("UTCDate", "")
    time_value = headers.get("UTCTime", "00:00:00")
    try:
        played = datetime.strptime(f"{date_value} {time_value}", "%Y.%m.%d %H:%M:%S")
    except ValueError:
        return None
    return int(played.replace(tzinfo=timezone.utc).timestamp())


def store_pgn_text(
    pgn_text: str,
    repository: ImportRepository,
    *,
    job_id: int,
    source_kind: str,
    source_game_id: str | None = None,
    extra_headers: dict[str, str] | None = None,
    bump_generation: bool = True,
    chunk_claim: LichessChunkClaim | None = None,
    record_sequence: int | None = None,
    source_record_sha256: str | None = None,
) -> tuple[bool, int]:
    """Import a single PGN from any source through the shared parser.

    Chess.com (2PC "Variants" and standard Atomic) and Lichess PGNs are parsed
    with the same parser, every position is reconstructed and validated, the
    variant is preserved (standard chess is never silently treated as Atomic),
    and the original PGN text plus source metadata are stored. Returns
    ``(stored, positions_added)``.

    Lichess staging can supply the canonical whole-record fingerprint; the
    database PGN hash remains derived from parsed game semantics.

    ``bump_generation`` is disabled by bulk importers, which invalidate the
    Explorer caches once per batch rather than once per stored game.
    """
    if record_sequence is not None and chunk_claim is None:
        raise ValueError("record_sequence requires a Lichess chunk claim")
    if source_record_sha256 is not None and chunk_claim is None:
        raise ValueError("source_record_sha256 requires a Lichess chunk claim")
    prepared = prepare_pgn_text(pgn_text, extra_headers=extra_headers)
    return store_prepared_pgn(
        prepared,
        repository,
        job_id=job_id,
        source_kind=source_kind,
        source_game_id=source_game_id,
        bump_generation=bump_generation,
        chunk_claim=chunk_claim,
        record_sequence=record_sequence,
        source_record_sha256=source_record_sha256,
    )


def store_prepared_pgn(
    prepared: _PreparedPGN,
    repository: ImportRepository,
    *,
    job_id: int,
    source_kind: str,
    source_game_id: str | None = None,
    bump_generation: bool = True,
    chunk_claim: LichessChunkClaim | None = None,
    record_sequence: int | None = None,
    source_record_sha256: str | None = None,
) -> tuple[bool, int]:
    if record_sequence is not None and chunk_claim is None:
        raise ValueError("record_sequence requires a Lichess chunk claim")
    if source_record_sha256 is not None:
        if chunk_claim is None:
            raise ValueError("source_record_sha256 requires a Lichess chunk claim")
        if (
            not isinstance(source_record_sha256, str)
            or len(source_record_sha256) != 64
            or any(
                character not in "0123456789abcdef"
                for character in source_record_sha256
            )
        ):
            raise ValueError("source_record_sha256 must be a lowercase SHA-256 digest")
    record_fingerprint = source_record_sha256 or prepared.source_record_sha256
    if prepared.outcome == "invalid":
        if chunk_claim is not None:
            repository.record_invalid_lichess_game(
                chunk_claim,
                sequence=record_sequence,
                source_record_sha256=record_fingerprint,
            )
        return False, 0
    if prepared.outcome == "filtered":
        if chunk_claim is not None:
            repository.record_filtered_lichess_game(
                chunk_claim,
                sequence=record_sequence,
                source_record_sha256=record_fingerprint,
            )
        return False, 0

    headers = dict(prepared.headers)
    if prepared.initial_fen is None:
        raise PGNImportError("Prepared Atomic PGN is missing its initial position")
    pseudo_headers = chess.pgn.Headers(headers)
    result = headers.get("Result", "*")
    positions = list(prepared.positions)
    game_id, added = repository.add_game_with_positions(
        job_id=job_id,
        source_kind=source_kind,
        source_game_id=source_game_id or headers.get("GameNr") or headers.get("GameId"),
        white=headers.get("White"),
        black=headers.get("Black"),
        result=result,
        variant="Atomic",
        played_at=played_at(pseudo_headers),
        pgn_hash=game_hash(pseudo_headers, prepared.initial_fen, positions),
        positions=[(ply, fen, move) for ply, (fen, move) in enumerate(positions, start=1)],
        pgn=prepared.source_text,
        explorer_history_known="FEN" not in headers,
        white_elo=headers.get("WhiteElo"),
        black_elo=headers.get("BlackElo"),
        time_control=headers.get("TimeControl"),
        site=headers.get("Site"),
        date_played=headers.get("UTCDate") or headers.get("Date"),
        bump_generation=bump_generation,
        chunk_claim=chunk_claim,
        record_sequence=record_sequence if chunk_claim is not None else None,
        source_record_sha256=record_fingerprint if chunk_claim is not None else None,
    )
    return (game_id is not None), added


def prepare_pgn_text(
    pgn_text: str,
    *,
    extra_headers: dict[str, str] | None = None,
) -> _PreparedPGN:
    from atomic_lab.review.pgn import PGNError, PGNFilteredError, parse_pgn

    source_record_sha256 = hashlib.sha256(pgn_text.encode("utf-8")).hexdigest()
    try:
        parsed = parse_pgn(pgn_text)
    except PGNFilteredError:
        return _PreparedPGN(
            pgn_text, source_record_sha256, "filtered"
        )
    except PGNError:
        return _PreparedPGN(
            pgn_text, source_record_sha256, "invalid"
        )
    if not parsed.session.records:
        return _PreparedPGN(
            pgn_text, source_record_sha256, "filtered"
        )

    headers = dict(parsed.headers)
    if extra_headers:
        for key, value in extra_headers.items():
            if value is None:
                continue
            text = str(value).strip()
            if text and not headers.get(key):
                headers[key] = text
    positions = tuple(
        (record.before_fen, record.move_uci) for record in parsed.session.records
    )
    return _PreparedPGN(
        source_text=pgn_text,
        source_record_sha256=source_record_sha256,
        outcome="accepted",
        headers=tuple(headers.items()),
        initial_fen=parsed.initial_fen,
        positions=positions,
    )


_prepare_pgn = prepare_pgn_text


def store_atomic_game(
    game: chess.pgn.Game,
    repository: ImportRepository,
    *,
    job_id: int,
    source_kind: str,
    source_game_id: str | None = None,
    bump_generation: bool = True,
    chunk_claim: LichessChunkClaim | None = None,
    record_sequence: int | None = None,
) -> tuple[bool, int]:
    """Backward-compatible wrapper that stores an in-memory game.

    Delegates to :func:`store_pgn_text` so every source shares one parsing and
    validation path (Lichess and Chess.com alike).
    """
    return store_pgn_text(
        str(game),
        repository,
        job_id=job_id,
        source_kind=source_kind,
        source_game_id=source_game_id,
        extra_headers=dict(game.headers),
        bump_generation=bump_generation,
        chunk_claim=chunk_claim,
        record_sequence=record_sequence,
    )


def import_pgn_file(
    path: str | Path,
    database: Database,
    *,
    job_id: int | None = None,
    resume: bool = False,
    batch_size: int = 500,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[ImportJobRecord], None] | None = None,
) -> ImportJobRecord:
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if resume and job_id is None:
        raise ValueError("job_id is required when resuming an import")
    if job_id is not None and not resume:
        raise ValueError("resume must be true when using an existing import job")

    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise PGNImportError(f"PGN file not found: {source}")

    # Admit the import before any game is stored: a refused admission leaves
    # already-committed user data untouched and creates no partial state.
    _require_import_admission(source, database)

    repository = ImportRepository(database)
    if job_id is None:
        job_id = repository.create_job(
            "local_pgn",
            str(source),
            checkpoint=_checkpoint(source, 0),
        )
    job = repository.get_job(job_id)
    if job is None:
        raise PGNImportError(f"Import job not found: {job_id}")
    if job.source_kind != "local_pgn" or job.source_name != str(source):
        raise PGNImportError("Import job belongs to a different PGN source")
    if resume and job.status == "completed":
        raise PGNImportError("Completed import jobs cannot be resumed")

    processed = job.processed_games
    imported = job.imported_games
    skipped = job.skipped_games
    positions_added = job.positions_added
    start_game = _checkpoint_start(job, source) if resume else 0

    def save(status: str, *, error: str | None = None) -> ImportJobRecord:
        checkpoint = _checkpoint(source, processed)
        repository.update_progress(
            job_id,
            processed_games=processed,
            imported_games=imported,
            skipped_games=skipped,
            positions_added=positions_added,
            status=status,
            checkpoint=checkpoint,
            error=error,
        )
        record = repository.get_job(job_id)
        if record is None:
            raise PGNImportError(f"Import job disappeared: {job_id}")
        if on_progress is not None:
            on_progress(record)
        return record

    try:
        save("running")
        if cancel_event is not None and cancel_event.is_set():
            return save("cancelled")

        index = 0
        since_checkpoint = 0
        with source.open("r", encoding="utf-8-sig", errors="replace") as stream:
            head = stream.read(4096)
            stream.seek(0)
            if "StartFen4" in head or "RuleVariants" in head:
                for block in _iter_pgn_blocks(stream):
                    current_index = index
                    index += 1
                    if current_index < start_game:
                        continue
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if "StartFen4" in block or "RuleVariants" in block:
                        stored, added = _store_chesscom_2pc_text(
                            block,
                            repository,
                            job_id=job_id,
                            source_kind="local_pgn",
                            bump_generation=False,
                        )
                    else:
                        parsed_game = chess.pgn.read_game(io.StringIO(block))
                        stored, added = (
                            store_atomic_game(
                                parsed_game,
                                repository,
                                job_id=job_id,
                                source_kind="local_pgn",
                                bump_generation=False,
                            )
                            if parsed_game is not None
                            else (False, 0)
                        )
                    if stored:
                        imported += 1
                        positions_added += added
                    else:
                        skipped += 1
                    processed += 1
                    since_checkpoint += 1
                    if since_checkpoint >= batch_size:
                        save("running")
                        repository.bump_explorer_generation()
                        since_checkpoint = 0
                        if cancel_event is not None and cancel_event.is_set():
                            break
            else:
                while True:
                    game = chess.pgn.read_game(stream)
                    if game is None:
                        break
                    current_index = index
                    index += 1
                    if current_index < start_game:
                        continue
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    stored, added = store_atomic_game(
                        game,
                        repository,
                        job_id=job_id,
                        source_kind="local_pgn",
                        bump_generation=False,
                    )
                    if stored:
                        imported += 1
                        positions_added += added
                    else:
                        skipped += 1
                    processed += 1
                    since_checkpoint += 1
                    if since_checkpoint >= batch_size:
                        save("running")
                        repository.bump_explorer_generation()
                        since_checkpoint = 0
                        if cancel_event is not None and cancel_event.is_set():
                            break

        if index < start_game:
            raise PGNImportError("The source PGN file is shorter than its checkpoint")
        if cancel_event is not None and cancel_event.is_set():
            return save("cancelled")
        return save("completed")
    except Exception as exc:
        repository.update_progress(
            job_id,
            processed_games=processed,
            imported_games=imported,
            skipped_games=skipped,
            positions_added=positions_added,
            status="failed",
            checkpoint=_checkpoint(source, processed),
            error=str(exc),
        )
        raise
    finally:
        # Invalidate Explorer results once at the end even when the final partial
        # batch (or a cancelled/failed import) never reached a batch boundary.
        # Best-effort: a failure here must never mask the import outcome.
        try:
            repository.bump_explorer_generation()
        except Exception:
            pass
