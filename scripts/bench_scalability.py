#!/usr/bin/env python3
"""Scalability benchmark harness for Atomic Lab.

The harness generates realistic Atomic Chess PGNs, imports them through the
*real* import pipeline into disposable databases sized 1K / 10K / 100K / 500K /
1M games, and measures every quantity required by the scalability review:

* cold startup (import cost, ``QApplication``, ``MainWindow`` build, time until
  the Home dashboard is interactive),
* first database initialisation (empty-DB migration),
* import throughput and position-indexing throughput,
* Explorer position summary / move statistics / matching-game retrieval,
* metadata filtering, sorting and keyset pagination,
* statistics aggregations,
* peak process memory and database file size.

Usage
-----
    # Probe the generator + importer round trip on a handful of games
    python scripts/bench_scalability.py --probe

    # Full run (each size is executed in its own subprocess so peak memory and
    # the Qt platform are measured cleanly)
    python scripts/bench_scalability.py --sizes 1000,10000,100000,500000,1000000 --out bench.json

The real user database (``%LOCALAPPDATA%/AtomicLab/atomic-lab.db``) is never
touched: every database lives in a disposable temporary directory.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

SCRIPT = Path(__file__).resolve()
PROJECT_ROOT = SCRIPT.parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# --------------------------------------------------------------------------- #
# Realistic corpus generation
# --------------------------------------------------------------------------- #

_USERNAME_STEMS = (
    "atomic", "blast", "nova", "fusion", "prime", "quantum", "vertex", "rune",
    "cobalt", "onyx", "zephyr", "lumen", "ember", "vortex", "prism", "halo",
    "kilo", "delta", "titan", "orbit", "pixel", "flux", "gamma", "raven",
)
_USERNAME_TAILS = ("", "_pro", "master", "88", "2026", "_x", "ito", "Chess", "Lab", "_v2")
_USERNAMES = [f"{stem}{tail}" for stem in _USERNAME_STEMS for tail in _USERNAME_TAILS]

_EVENTS = (
    "Rated Blitz game", "Rated Bullet game", "Rated Rapid game",
    "Casual Blitz game", "Casual Rapid game", "Arena Tournament",
)
_TIME_CONTROLS = ("30+0", "60+0", "120+1", "180+2", "300+0", "600+5", "900+10")
_RESULTS = ("1-0", "0-1", "1/2-1/2", "*")
_RESULT_WEIGHTS = (0.40, 0.40, 0.15, 0.05)

_TODAY = datetime(2026, 12, 6)


def _generate_game(rng: random.Random, index: int) -> str:
    """Return one realistic Atomic PGN string (round-trips through parse_pgn).

    Moves are played directly on an :class:`AtomicBoard` and printed through
    ``chess.pgn`` (whose ``Game.board()`` honours the ``Variant`` header), so the
    SAN movetext is generated exactly as the application's own exporter would.
    """
    import chess.pgn
    import chess.variant

    board = chess.variant.AtomicBoard()
    played_moves = []
    target_plies = rng.randint(6, 80)
    for _ in range(target_plies):
        legal = list(board.legal_moves)
        if not legal:
            break
        if rng.random() < 0.62:
            captures = [move for move in legal if board.is_capture(move)]
            move = rng.choice(captures) if captures else rng.choice(legal)
        else:
            move = rng.choice(legal)
        played_moves.append(move)
        board.push(move)
        if board.king(board.turn) is None:  # the side to move just exploded
            break

    result = rng.choices(_RESULTS, weights=_RESULT_WEIGHTS, k=1)[0]
    played = _TODAY - timedelta(
        days=rng.randint(0, 1095), seconds=rng.randint(0, 86_399)
    )
    date_str = played.strftime("%Y.%m.%d")
    white = rng.choice(_USERNAMES)
    black = rng.choice(_USERNAMES)
    while black == white:
        black = rng.choice(_USERNAMES)

    game = chess.pgn.Game()
    game.headers["Event"] = rng.choice(_EVENTS)
    game.headers["Site"] = f"https://www.chess.com/game/live/{index}"
    game.headers["Date"] = date_str
    game.headers["UTCDate"] = date_str
    game.headers["UTCTime"] = played.strftime("%H:%M:%S")
    game.headers["White"] = white
    game.headers["Black"] = black
    game.headers["Result"] = result
    game.headers["Variant"] = "Atomic"
    game.headers["WhiteElo"] = str(rng.randint(700, 2500))
    game.headers["BlackElo"] = str(rng.randint(700, 2500))
    game.headers["TimeControl"] = rng.choice(_TIME_CONTROLS)
    game.headers["Termination"] = "Normal"

    node = game
    for move in played_moves:
        node = node.add_variation(move)
    return str(game) + "\n"


_CHUNK_GAMES = 400


def _generate_chunk(task: tuple[int, int, int]) -> str:
    """Generate a contiguous run of games; top level so it can be pickled.

    ``task`` is ``(start_index, count, seed)``. A per-chunk RNG seeded only from
    the task makes the output identical regardless of how many worker processes
    are used, so a corpus is reproducible.
    """
    start_index, count, seed = task
    rng = random.Random(seed)
    return "".join(
        _generate_game(rng, start_index + offset) + "\n\n" for offset in range(count)
    )


def generate_pgn_file(
    path: Path, count: int, *, seed: int, workers: int | None = None
) -> float:
    """Stream ``count`` generated games into ``path``; return elapsed seconds.

    Generation is pure CPU work, so it is split across worker processes (each
    chunk gets an independent RNG seed) to keep the harness from spending hours
    producing a million-game corpus.
    """
    import multiprocessing

    tasks: list[tuple[int, int, int]] = []
    index = 0
    while index < count:
        chunk = min(_CHUNK_GAMES, count - index)
        tasks.append((index, chunk, seed * 1_000_003 + index))
        index += chunk

    if workers is None:
        workers = min(16, os.cpu_count() or 1)
    started = time.perf_counter()
    if workers <= 1 or len(tasks) <= 1:
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for task in tasks:
                handle.write(_generate_chunk(task))
        return time.perf_counter() - started

    with multiprocessing.Pool(processes=workers) as pool:
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for text in pool.imap(_generate_chunk, tasks, chunksize=1):
                handle.write(text)
    return time.perf_counter() - started


# --------------------------------------------------------------------------- #
# Process memory
# --------------------------------------------------------------------------- #

if os.name == "nt":
    import ctypes.wintypes as _wintypes

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", _wintypes.DWORD),
            ("PageFaultCount", _wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    def _get_process_memory_info() -> "_PROCESS_MEMORY_COUNTERS | None":
        """Query the OS for this process' memory counters (Windows only).

        ``GetCurrentProcess`` returns a pseudo-handle whose value is ``-1`` /
        ``0xFFFFFFFFFFFFFFFF``; without explicit ``argtypes`` ctypes truncates it
        to a 32-bit ``int``, so the call silently fails and every field reads as
        zero. Declaring the signature (and ``BOOL`` return type) fixes it.
        """
        for library, symbol in (
            (ctypes.WinDLL("psapi"), "GetProcessMemoryInfo"),
            (ctypes.WinDLL("kernel32"), "K32GetProcessMemoryInfo"),
        ):
            try:
                function = getattr(library, symbol)
            except (AttributeError, OSError):
                continue
            function.argtypes = [
                _wintypes.HANDLE,
                ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                _wintypes.DWORD,
            ]
            function.restype = _wintypes.BOOL
            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if function(handle, ctypes.byref(counters), counters.cb):
                return counters
        return None
else:  # pragma: no cover - non-Windows dev machines
    def _get_process_memory_info():
        return None


def peak_working_set_mb() -> float | None:
    """Peak process working set (MB) on Windows, else ``None``."""
    counters = _get_process_memory_info()
    if counters is None:
        return None
    return round(counters.PeakWorkingSetSize / (1024 * 1024), 1)


def working_set_mb() -> float | None:
    """Current process working set (MB) on Windows, else ``None``."""
    counters = _get_process_memory_info()
    if counters is None:
        return None
    return round(counters.WorkingSetSize / (1024 * 1024), 1)


# --------------------------------------------------------------------------- #
# Query benchmarks
# --------------------------------------------------------------------------- #

def _timed(callable_, *, repeat: int = 1) -> tuple[float, object]:
    """Run ``callable_`` ``repeat`` times; return (best_ms, last_result)."""
    best = float("inf")
    result = None
    for _ in range(repeat):
        start = time.perf_counter()
        result = callable_()
        best = min(best, (time.perf_counter() - start) * 1000.0)
    return round(best, 2), result


def benchmark_queries(database, database_path: Path) -> dict:
    from atomic_lab.storage.explorer import ExplorerRepository
    from atomic_lab.storage.repositories import (
        ImportRepository,
        StatisticsRepository,
    )

    explorer = ExplorerRepository(database)
    imports = ImportRepository(database)
    stats = StatisticsRepository(database)
    connection = database.connection
    metrics: dict[str, object] = {}

    # --- corpus facts ------------------------------------------------------ #
    games = int(connection.execute("SELECT COUNT(*) FROM imported_games").fetchone()[0])
    positions = int(connection.execute("SELECT COUNT(*) FROM imported_positions").fetchone()[0])
    indexed = int(connection.execute("SELECT COUNT(*) FROM explorer_positions").fetchone()[0])
    metrics["imported_games"] = games
    metrics["imported_positions"] = positions
    metrics["explorer_rows"] = indexed
    metrics["distinct_position_keys"] = int(
        connection.execute(
            "SELECT COUNT(DISTINCT position_key) FROM explorer_positions"
        ).fetchone()[0]
    )

    # Most frequent first-occurrence position == the start position, which every
    # game contains; a strong worst case for matching-game retrieval.
    common_row = connection.execute(
        """
        SELECT position_key, COUNT(*) AS amount
        FROM explorer_positions
        WHERE first_occurrence = 1 AND played_move IS NOT NULL
        GROUP BY position_key
        ORDER BY amount DESC
        LIMIT 1
        """
    ).fetchone()
    common_key = str(common_row["position_key"])
    metrics["common_position_occurrences"] = int(common_row["amount"])
    mid_row = connection.execute(
        """
        SELECT position_key, COUNT(*) AS amount
        FROM explorer_positions
        WHERE first_occurrence = 1 AND played_move IS NOT NULL
          AND ply BETWEEN 8 AND 30
        GROUP BY position_key
        ORDER BY amount DESC
        LIMIT 1
        """
    ).fetchone()
    mid_key = str(mid_row["position_key"]) if mid_row else common_key
    metrics["mid_position_occurrences"] = int(mid_row["amount"]) if mid_row else 0

    rare_row = connection.execute(
        """
        SELECT position_key FROM explorer_positions
        WHERE first_occurrence = 1
        ORDER BY id DESC LIMIT 1
        """
    ).fetchone()
    rare_key = str(rare_row["position_key"]) if rare_row else common_key

    # --- Explorer cold vs cached ------------------------------------------ #
    explorer._cache.clear()  # noqa: SLF001 - benchmark harness
    metrics["explorer_position_summary_ms"], summary = _timed(
        lambda: explorer.position_summary(common_key, game_limit=100_000)
    )
    metrics["explorer_position_summary_cached_ms"], _ = _timed(
        lambda: explorer.position_summary(common_key, game_limit=100_000)
    )
    metrics["explorer_summary_matched_games"] = summary.matched_games
    metrics["explorer_summary_eligible_games"] = summary.eligible_games
    metrics["explorer_summary_selected_games"] = summary.selected_games

    metrics["explorer_move_stats_ms"], move_stats = _timed(
        lambda: explorer.move_stats(common_key, game_limit=100_000)
    )
    metrics["explorer_move_stats_rows"] = len(move_stats)

    metrics["explorer_matching_count_ms"], _ = _timed(
        lambda: explorer.matching_game_count(common_key)
    )

    metrics["explorer_matching_first_page_ms"], page = _timed(
        lambda: explorer.matching_games(common_key, limit=50)
    )
    metrics["explorer_matching_first_page_games"] = len(page.games)

    # Deep keyset pagination: walk sequential pages and report the average.
    cursor = 0
    pages = 0
    started = time.perf_counter()
    while pages < 20:
        page = explorer.matching_games(common_key, after_game_id=cursor, limit=50)
        if not page.games:
            break
        cursor = page.games[-1].game_id
        pages += 1
        if page.next_cursor is None:
            break
    elapsed = (time.perf_counter() - started) * 1000.0
    metrics["explorer_pagination_pages_walked"] = pages
    metrics["explorer_pagination_avg_page_ms"] = round(elapsed / pages, 2) if pages else None

    metrics["explorer_rare_position_summary_ms"], _ = _timed(
        lambda: explorer.position_summary(rare_key, game_limit=100_000), repeat=3
    )
    metrics["explorer_corpus_summary_ms"], _ = _timed(lambda: explorer.corpus_summary())
    metrics["explorer_list_sources_ms"], _ = _timed(lambda: explorer.list_sources())

    plan_rows = connection.execute(
        f"""
        EXPLAIN QUERY PLAN
        SELECT g.id FROM explorer_positions p
        JOIN imported_games g ON g.id = p.game_id
        WHERE p.position_key = '{common_key}' AND p.first_occurrence = 1
          AND g.id > 0
        ORDER BY g.id LIMIT 51
        """
    ).fetchall()
    metrics["explorer_matching_plan"] = [str(row[-1]) for row in plan_rows]

    # --- metadata filtering / sorting / listing ---------------------------- #
    metrics["listing_count_all_ms"], _ = _timed(lambda: imports.count_imported_games())
    metrics["listing_first_page_ms"], first_page = _timed(
        lambda: imports.list_imported_games(limit=500, include_pgn=False)
    )
    metrics["listing_first_page_rows"] = len(first_page)

    last = first_page[-1]
    metrics["listing_deep_page_ms"], deep_page = _timed(
        lambda: imports.list_imported_games(
            limit=500,
            include_pgn=False,
            after=(last.played_at or 0, last.id),
        )
    )
    metrics["listing_deep_page_rows"] = len(deep_page)

    # Walk far into the corpus to prove keyset pagination stays flat.
    cursor_rows = first_page
    walked = 0
    started = time.perf_counter()
    while walked < 40 and cursor_rows:
        tail = cursor_rows[-1]
        cursor_rows = imports.list_imported_games(
            limit=500, include_pgn=False, after=(tail.played_at or 0, tail.id)
        )
        if not cursor_rows:
            break
        walked += 1
    metrics["listing_pagination_pages_walked"] = walked
    metrics["listing_pagination_total_ms"] = round(
        (time.perf_counter() - started) * 1000.0, 2
    )

    # A player filter matches a large fraction of the corpus (25 players).
    sample_player = connection.execute(
        "SELECT white FROM imported_games WHERE white IS NOT NULL LIMIT 1"
    ).fetchone()[0]
    metrics["listing_player_filter_ms"], _ = _timed(
        lambda: imports.count_imported_games(username=str(sample_player))
    )

    metrics["listing_distinct_players_ms"], _ = _timed(
        lambda: imports.distinct_players(limit=50)
    )

    # --- statistics aggregations ------------------------------------------ #
    metrics["stats_total_imported_games_ms"], _ = _timed(
        lambda: stats.total_imported_games()
    )
    metrics["stats_variant_options_ms"], _ = _timed(lambda: stats.variant_options())
    metrics["stats_game_performance_ms"], _ = _timed(
        lambda: stats.game_performance(opponent_limit=15), repeat=2
    )
    metrics["stats_summary_ms"], _ = _timed(lambda: stats.summary())

    # --- file size -------------------------------------------------------- #
    size = database_path.stat().st_size
    wal = database_path.with_name(database_path.name + "-wal")
    size += wal.stat().st_size if wal.exists() else 0
    metrics["db_bytes"] = size
    metrics["db_mb"] = round(size / (1024 * 1024), 1)
    return metrics


# --------------------------------------------------------------------------- #
# Single-size run
# --------------------------------------------------------------------------- #

def run_single(size: int, workdir: Path, *, seed: int, keep: bool) -> dict:
    from atomic_lab.importing.pgn_importer import import_pgn_file
    from atomic_lab.storage.database import Database

    result: dict[str, object] = {"games_target": size}
    db_path = workdir / f"atomic-{size}.db"
    pgn_path = workdir / f"games-{size}.pgn"

    # First database initialisation: migrate a brand-new empty file.
    init_started = time.perf_counter()
    bootstrap = Database(db_path)
    bootstrap.migrate()
    bootstrap.close()
    result["first_db_init_seconds"] = round(time.perf_counter() - init_started, 3)

    result["generation_seconds"] = round(
        generate_pgn_file(pgn_path, size, seed=seed), 2
    )
    result["pgn_mb"] = round(pgn_path.stat().st_size / (1024 * 1024), 1)

    bytes_before = peak_working_set_mb()
    database = Database(db_path)
    database.migrate()
    import_started = time.perf_counter()
    job = import_pgn_file(pgn_path, database, batch_size=500)
    import_seconds = time.perf_counter() - import_started
    bytes_after = peak_working_set_mb()
    result["import_seconds"] = round(import_seconds, 2)
    result["import_processed"] = job.processed_games
    result["import_imported"] = job.imported_games
    result["import_skipped"] = job.skipped_games
    result["import_positions_added"] = job.positions_added
    result["import_games_per_sec"] = (
        round(job.imported_games / import_seconds, 1) if import_seconds else None
    )
    result["indexing_plies_per_sec"] = (
        round(job.positions_added / import_seconds, 0) if import_seconds else None
    )
    result["peak_import_working_set_mb"] = bytes_after
    if bytes_before is not None and bytes_after is not None:
        result["peak_import_delta_mb"] = round(bytes_after - bytes_before, 1)

    result.update(benchmark_queries(database, db_path))
    result["peak_process_working_set_mb"] = peak_working_set_mb()
    result["working_set_after_mb"] = working_set_mb()

    database.close()

    file_size = db_path.stat().st_size + (
        db_path.with_name(db_path.name + "-wal").stat().st_size
        if db_path.with_name(db_path.name + "-wal").exists() else 0
    )
    result["db_mb"] = round(file_size / (1024 * 1024), 1)

    if not keep:
        _cleanup(db_path)
        pgn_path.unlink(missing_ok=True)
    return result


def _cleanup(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# Representative bulk loader (500K / 1M)
# --------------------------------------------------------------------------- #

# The real importer replays every game through python-chess, which caps the
# throughput at a few tens of games per second (measured: ~21 games/s at 100K).
# That is far too slow to reach 500K / 1M, so those two points are built by a
# *representative* bulk loader. It still plays every game on a real
# ``chess.variant.AtomicBoard`` and derives every position key with the
# application's own ``atomic_lab.domain.explorer.position_key``, so the corpus
# carries the genuine position identity rather than fabricated hashes: the real
# starting-position key is present, shallow positions are shared across many
# games (a heavy-tailed opening book), deep positions are near-unique, and one
# ``first_occurrence = 1`` sighting is recorded per (game, distinct position),
# exactly as ``ExplorerRepository.index_game`` does. It only bypasses the slow
# PGN *parsing* loop by writing the equivalent rows directly; the stored rows
# are structurally identical to real imported data, and ``imported_positions``
# is populated with the real (deduplicated) FENs for structural equivalence.

_REAL_CHUNK = 2000         # games generated per worker process
_BOOK_DEPTH = 12           # plies governed by the shared opening book
_BOOK_WIDTH = 12           # distinct openings explored per book position
_BOOK_DECAY = 0.85         # Zipf exponent: shallow moves are heavy-tailed
_BOOK_CAPTURE_BIAS = 0.62  # prefer captures after the book, like real games

_CHUNK_SCHEMA = """
CREATE TABLE g(
    id INTEGER PRIMARY KEY, job_id INTEGER, source_kind TEXT, source_game_id TEXT,
    white TEXT, black TEXT, result TEXT, variant TEXT, played_at INTEGER,
    pgn_hash TEXT, pgn TEXT, white_elo TEXT, black_elo TEXT, time_control TEXT,
    site TEXT, date_played TEXT, explorer_indexed INTEGER
);
CREATE TABLE e(
    game_id INTEGER, ply INTEGER, position_key TEXT, fen TEXT, played_move TEXT,
    played_san TEXT, result TEXT, halfmove_clock INTEGER, fullmove_number INTEGER,
    repetition_count INTEGER, history_known INTEGER, first_occurrence INTEGER
);
CREATE TABLE p(
    game_id INTEGER, ply INTEGER, fen TEXT UNIQUE, played_move TEXT, result TEXT
);
"""


def _real_game(rng: random.Random, game_id: int, job_id: int, size: int):
    """Play one real Atomic game; return (game_row, explorer_rows, position_rows).

    Moves are chosen directly on an :class:`AtomicBoard`. The first
    ``_BOOK_DEPTH`` plies follow a shared, heavy-tailed opening book (the
    ``i``-th legal move in UCI order, weighted ``1 / (i + 1) ** _BOOK_DECAY``),
    so hundreds of thousands of games share the same shallow positions; deeper
    plies branch over every legal move, so deep positions become near-unique --
    the shape a real opening database has.
    """
    import chess.variant

    from atomic_lab.domain.explorer import position_key

    board = chess.variant.AtomicBoard()
    target_plies = min(80, max(6, int(rng.gauss(24.0, 9.0))))
    result = rng.choices(_RESULTS, weights=_RESULT_WEIGHTS, k=1)[0]
    played = _TODAY - timedelta(days=rng.randint(0, 1095), seconds=rng.randint(0, 86_399))
    date_str = played.strftime("%Y.%m.%d")
    white = rng.choice(_USERNAMES)
    black = rng.choice(_USERNAMES)
    while black == white:
        black = rng.choice(_USERNAMES)
    white_elo = str(rng.randint(900, 2600))
    black_elo = str(rng.randint(900, 2600))
    time_control = rng.choice(_TIME_CONTROLS)

    explorer_rows: list[tuple] = []
    position_rows: list[tuple] = []
    san_moves: list[str] = []
    counts: dict[str, int] = {}

    def emit(played_move: str | None, played_san: str | None) -> None:
        key = position_key(board)
        seen = counts.get(key, 0)
        counts[key] = seen + 1
        explorer_rows.append((
            game_id, len(san_moves), key, board.fen(), played_move, played_san,
            result, board.halfmove_clock, board.fullmove_number, seen + 1, 1,
            1 if seen == 0 else 0,
        ))

    for _ in range(target_plies):
        legal = list(board.legal_moves)
        if not legal:
            break
        if len(san_moves) < _BOOK_DEPTH:
            legal.sort(key=lambda candidate: candidate.uci())
            width = min(len(legal), _BOOK_WIDTH)
            weights = [1.0 / ((index + 1) ** _BOOK_DECAY) for index in range(width)]
            move = legal[rng.choices(range(width), weights=weights, k=1)[0]]
        else:
            captures = [candidate for candidate in legal if board.is_capture(candidate)]
            move = (
                rng.choice(captures)
                if captures and rng.random() < _BOOK_CAPTURE_BIAS
                else rng.choice(legal)
            )
        san = board.san(move)
        emit(move.uci(), san)
        position_rows.append((game_id, len(san_moves) + 1, board.fen(), move.uci(), result))
        san_moves.append(san)
        board.push(move)
        if board.king(board.turn) is None:  # the side to move just exploded
            break
    emit(None, None)  # the final reached position

    headers = [
        f'[Event "{rng.choice(_EVENTS)}"]',
        f'[Site "https://www.chess.com/game/live/{game_id}"]',
        f'[Date "{date_str}"]',
        f'[UTCDate "{date_str}"]',
        f'[UTCTime "{played.strftime("%H:%M:%S")}"]',
        f'[White "{white}"]',
        f'[Black "{black}"]',
        f'[Result "{result}"]',
        '[Variant "Atomic"]',
        f'[WhiteElo "{white_elo}"]',
        f'[BlackElo "{black_elo}"]',
        f'[TimeControl "{time_control}"]',
        '[Termination "Normal"]',
    ]
    tokens: list[str] = []
    for index, san in enumerate(san_moves):
        if index % 2 == 0:
            tokens.append(f"{index // 2 + 1}.")
        tokens.append(san)
    tokens.append(result)
    pgn = "\n".join(headers) + "\n\n" + " ".join(tokens) + "\n"

    game_row = (
        game_id, job_id, "bulk", str(game_id), white, black, result, "Atomic",
        int(played.timestamp()), f"real-{size}-{game_id:012d}", pgn, white_elo,
        black_elo, time_control, "bulk", date_str, 1,
    )
    return game_row, explorer_rows, position_rows


def _real_chunk(task: tuple) -> dict:
    """Generate one contiguous game range into its own private chunk database.

    Runs in a worker process. Writing each chunk to its own SQLite file avoids
    shipping tens of millions of rows back through a pipe; the parent merges the
    chunk files with a SQLite-native ``INSERT ... SELECT``.
    """
    start_index, count, seed, size, chunk_path, job_id = task

    connection = sqlite3.connect(chunk_path)
    connection.execute("PRAGMA journal_mode = OFF")
    connection.execute("PRAGMA synchronous = OFF")
    connection.executescript(_CHUNK_SCHEMA)
    rng = random.Random(seed)

    insert_game = "INSERT INTO g VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    insert_explorer = "INSERT INTO e VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
    insert_position = "INSERT OR IGNORE INTO p VALUES (?,?,?,?,?)"

    game_rows: list[tuple] = []
    explorer_rows: list[tuple] = []
    position_rows: list[tuple] = []
    explorer_total = 0
    connection.execute("BEGIN")
    for offset in range(count):
        game_id = start_index + offset + 1
        game_row, game_explorer, game_positions = _real_game(rng, game_id, job_id, size)
        game_rows.append(game_row)
        explorer_rows.extend(game_explorer)
        position_rows.extend(game_positions)
        explorer_total += len(game_explorer)
        if len(game_rows) >= 200:
            connection.executemany(insert_game, game_rows)
            connection.executemany(insert_explorer, explorer_rows)
            connection.executemany(insert_position, position_rows)
            game_rows.clear()
            explorer_rows.clear()
            position_rows.clear()
    if game_rows:
        connection.executemany(insert_game, game_rows)
        connection.executemany(insert_explorer, explorer_rows)
        connection.executemany(insert_position, position_rows)
    connection.commit()
    connection.close()
    return {"games": count, "explorer_rows": explorer_total}


_EXPLORER_INDEXES = (
    "CREATE UNIQUE INDEX idx_explorer_first_game_key "
    "ON explorer_positions(game_id, position_key) WHERE first_occurrence = 1",
    "CREATE INDEX idx_explorer_position_key "
    "ON explorer_positions("
    "position_key, first_occurrence, game_id, result, played_move, played_san)",
    "CREATE INDEX idx_explorer_game_ply ON explorer_positions(game_id, ply)",
)


def bulk_load(db_path: Path, size: int, *, seed: int, workers: int | None = None) -> dict:
    """Populate a disposable, million-game-shaped DB with ``size`` real games.

    Games are generated (and their genuine position keys computed) in parallel
    worker processes, each writing a private chunk database. The parent merges
    the chunks with SQLite-native ``INSERT ... SELECT``. The
    ``explorer_positions`` indexes are dropped for the merge and rebuilt
    afterwards, so the final database carries exactly the schema
    ``Database.migrate`` produces without paying per-row index maintenance over
    tens of millions of rows.
    """
    import multiprocessing

    from atomic_lab.storage.database import Database

    started = time.perf_counter()
    bootstrap = Database(db_path)
    bootstrap.migrate()
    with bootstrap.transaction() as tx:
        tx.execute(
            "INSERT INTO import_jobs("
            "source_kind, source_name, status, total_games, processed_games, imported_games) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("bulk", f"bulk-{size}", "completed", size, size, size),
        )
        job_id = int(tx.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
    bootstrap.close()

    if workers is None:
        workers = min(16, os.cpu_count() or 1)
    chunk_dir = Path(tempfile.mkdtemp(prefix="atomic-lab-bulkchunk-"))
    tasks: list[tuple] = []
    index = 0
    chunk_index = 0
    while index < size:
        count = min(_REAL_CHUNK, size - index)
        tasks.append((
            index, count, seed * 1_000_003 + index, size,
            str(chunk_dir / f"chunk-{chunk_index:05d}.db"), job_id,
        ))
        index += count
        chunk_index += 1

    explorer_total = 0
    if workers <= 1 or len(tasks) <= 1:
        for task in tasks:
            explorer_total += _real_chunk(task)["explorer_rows"]
    else:
        with multiprocessing.Pool(processes=workers) as pool:
            for outcome in pool.imap_unordered(_real_chunk, tasks, chunksize=1):
                explorer_total += outcome["explorer_rows"]
    generate_seconds = time.perf_counter() - started

    merge_started = time.perf_counter()
    connection = sqlite3.connect(str(db_path), isolation_level=None)
    connection.execute("PRAGMA synchronous = OFF")
    connection.execute("PRAGMA cache_size = -262144")  # 256 MB page cache
    for name in (
        "idx_explorer_first_game_key",
        "idx_explorer_position_key",
        "idx_explorer_game_ply",
        "idx_imported_positions_game",
    ):
        connection.execute(f"DROP INDEX IF EXISTS {name}")
    for chunk_index in range(len(tasks)):
        chunk_path = chunk_dir / f"chunk-{chunk_index:05d}.db"
        connection.execute("ATTACH DATABASE ? AS chunk", (str(chunk_path),))
        connection.execute("BEGIN")
        connection.execute(
            "INSERT INTO imported_games("
            "id, job_id, source_kind, source_game_id, white, black, result, variant, "
            "played_at, pgn_hash, pgn, white_elo, black_elo, time_control, site, "
            "date_played, explorer_indexed) "
            "SELECT id, job_id, source_kind, source_game_id, white, black, result, "
            "variant, played_at, pgn_hash, pgn, white_elo, black_elo, time_control, "
            "site, date_played, explorer_indexed FROM chunk.g"
        )
        connection.execute(
            "INSERT INTO explorer_positions("
            "game_id, ply, position_key, fen, played_move, played_san, result, "
            "halfmove_clock, fullmove_number, repetition_count, history_known, "
            "first_occurrence) "
            "SELECT game_id, ply, position_key, fen, played_move, played_san, result, "
            "halfmove_clock, fullmove_number, repetition_count, history_known, "
            "first_occurrence FROM chunk.e"
        )
        connection.execute(
            "INSERT OR IGNORE INTO imported_positions("
            "game_id, ply, fen, played_move, result) "
            "SELECT game_id, ply, fen, played_move, result FROM chunk.p"
        )
        connection.execute("COMMIT")
        connection.execute("DETACH DATABASE chunk")
        Path(chunk_path).unlink(missing_ok=True)
    for statement in _EXPLORER_INDEXES:
        connection.execute(statement)
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_imported_positions_game "
        "ON imported_positions(game_id, ply)"
    )
    connection.execute(
        "UPDATE explorer_index_state "
        "SET last_game_id = ?, backfill_status = 'complete', generation = 1 WHERE id = 1",
        (size,),
    )
    connection.execute("PRAGMA optimize")
    connection.close()
    shutil.rmtree(chunk_dir, ignore_errors=True)
    return {
        "bulk_load_seconds": round(time.perf_counter() - started, 2),
        "bulk_generate_seconds": round(generate_seconds, 2),
        "bulk_merge_seconds": round(time.perf_counter() - merge_started, 2),
        "bulk_explorer_rows": explorer_total,
    }


def run_bulk(size: int, workdir: Path, *, seed: int, keep: bool) -> dict:
    """Bulk-build a ``size``-game DB, then run the real queries + memory probes."""
    from atomic_lab.storage.database import Database

    result: dict[str, object] = {"games_target": size, "bulk_loaded": True}
    db_path = workdir / f"atomic-{size}.db"

    init_started = time.perf_counter()
    bootstrap = Database(db_path)
    bootstrap.migrate()
    bootstrap.close()
    result["first_db_init_seconds"] = round(time.perf_counter() - init_started, 3)

    bytes_before = peak_working_set_mb()
    result.update(bulk_load(db_path, size, seed=seed))
    bytes_after = peak_working_set_mb()
    result["peak_bulk_working_set_mb"] = bytes_after
    if bytes_before is not None and bytes_after is not None:
        result["peak_bulk_delta_mb"] = round(bytes_after - bytes_before, 1)
    load_seconds = float(result.get("bulk_load_seconds") or 0.0)
    result["bulk_games_per_sec"] = round(size / load_seconds, 1) if load_seconds else None

    database = Database(db_path)
    database.migrate()
    result.update(benchmark_queries(database, db_path))
    result["peak_process_working_set_mb"] = peak_working_set_mb()
    result["working_set_after_mb"] = working_set_mb()
    database.close()

    file_size = db_path.stat().st_size + (
        db_path.with_name(db_path.name + "-wal").stat().st_size
        if db_path.with_name(db_path.name + "-wal").exists() else 0
    )
    result["db_mb"] = round(file_size / (1024 * 1024), 1)

    if not keep:
        _cleanup(db_path)
    return result


# --------------------------------------------------------------------------- #
# GUI startup measurement (offscreen, one clean process)
# --------------------------------------------------------------------------- #

def run_gui(db_path: Path) -> dict:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    result: dict[str, object] = {}

    started = time.perf_counter()
    from atomic_lab.gui import app as app_module
    result["gui_app_import_seconds"] = round(time.perf_counter() - started, 3)

    from PySide6.QtWidgets import QApplication

    started = time.perf_counter()
    qapp = QApplication.instance() or QApplication(["bench"])
    result["gui_qapp_seconds"] = round(time.perf_counter() - started, 3)

    from atomic_lab.storage.database import Database

    database = Database(db_path)
    migrate_started = time.perf_counter()
    database.migrate()
    result["gui_migrate_seconds"] = round(time.perf_counter() - migrate_started, 3)

    started = time.perf_counter()
    window = app_module.MainWindow(database, None)
    result["gui_mainwindow_seconds"] = round(time.perf_counter() - started, 3)

    window.show()
    qapp.processEvents()
    result["gui_home_interactive_seconds"] = round(time.perf_counter() - started, 3)

    deadline = time.perf_counter() + 120.0
    while time.perf_counter() < deadline:
        qapp.processEvents()
        if getattr(window.home_page, "_dashboard_cache_valid", False):
            break
        time.sleep(0.01)
    result["gui_home_dashboard_seconds"] = round(time.perf_counter() - started, 3)
    result["gui_home_dashboard_ready"] = bool(
        getattr(window.home_page, "_dashboard_cache_valid", False)
    )

    # Explorer must stay unloaded through startup: opening it is what triggers
    # the corpus load, not constructing MainWindow.
    explore = window.explore_page
    result["gui_explorer_loaded_during_startup"] = bool(getattr(explore, "_loaded", False))

    explore_started = time.perf_counter()
    window._navigate("explore")  # noqa: SLF001 - benchmark harness
    qapp.processEvents()
    # Time until Explorer's page is on screen showing its loading state.
    result["gui_explorer_display_seconds"] = round(
        time.perf_counter() - explore_started, 3
    )

    deadline = time.perf_counter() + 600.0
    while time.perf_counter() < deadline:
        qapp.processEvents()
        if getattr(explore, "_loaded", False):
            break
        time.sleep(0.01)
    result["gui_explorer_first_open_seconds"] = round(
        time.perf_counter() - explore_started, 3
    )
    result["gui_explorer_first_open_ready"] = bool(getattr(explore, "_loaded", False))
    result["gui_explorer_first_open_rows"] = int(explore.move_table.rowCount())

    # Reopening an already-loaded Explorer must not re-run the corpus queries.
    reopen_started = time.perf_counter()
    window._navigate("home")  # noqa: SLF001 - benchmark harness
    qapp.processEvents()
    window._navigate("explore")  # noqa: SLF001 - benchmark harness
    qapp.processEvents()
    result["gui_explorer_reopen_seconds"] = round(
        time.perf_counter() - reopen_started, 3
    )
    result["gui_explorer_reopen_loaded"] = bool(getattr(explore, "_loaded", False))

    window.close()
    database.close()
    return result


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def _child_env() -> dict:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + existing if existing else "")
    return env


def _run_child(args: list[str]) -> None:
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        env=_child_env(),
        cwd=str(PROJECT_ROOT),
    )
    if completed.returncode != 0:
        raise RuntimeError(f"Benchmark child failed: {' '.join(args)}")


def probe() -> int:
    """Validate that generated PGNs round-trip through the real importer."""
    workdir = Path(tempfile.mkdtemp(prefix="atomic-lab-probe-"))
    try:
        db_path = workdir / "probe.db"
        pgn_path = workdir / "probe.pgn"
        generate_pgn_file(pgn_path, 8, seed=1)
        from atomic_lab.importing.pgn_importer import import_pgn_file
        from atomic_lab.storage.database import Database

        database = Database(db_path)
        database.migrate()
        job = import_pgn_file(pgn_path, database, batch_size=500)
        print(
            json.dumps(
                {
                    "processed": job.processed_games,
                    "imported": job.imported_games,
                    "skipped": job.skipped_games,
                    "positions": job.positions_added,
                },
                indent=2,
            )
        )
        database.close()
        return 0 if job.imported_games == 8 else 1
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="1000,10000,100000,500000,1000000")
    parser.add_argument("--out", default="bench_scalability.json")
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument(
        "--bulk-from",
        type=int,
        default=500_000,
        help="sizes >= this are bulk-loaded instead of imported through the real pipeline",
    )
    parser.add_argument("--single", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--bulk", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--gui-only", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.probe:
        return probe()

    if args.single is not None:
        workdir = Path(args.workdir)
        result = run_single(args.single, workdir, seed=args.seed, keep=args.keep)
        Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(json.dumps(result, indent=2))
        return 0

    if args.bulk is not None:
        workdir = Path(args.workdir)
        result = run_bulk(args.bulk, workdir, seed=args.seed, keep=args.keep)
        Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(json.dumps(result, indent=2))
        return 0

    if args.gui_only is not None:
        result = run_gui(Path(args.gui_only))
        Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(json.dumps(result, indent=2))
        return 0

    sizes = [int(part) for part in args.sizes.split(",") if part.strip()]
    workdir = Path(args.workdir) if args.workdir else Path(
        tempfile.mkdtemp(prefix="atomic-lab-bench-")
    )
    workdir.mkdir(parents=True, exist_ok=True)

    report: dict[str, object] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "sizes": sizes,
        "results": {},
    }
    for size in sizes:
        bulk = size >= args.bulk_from
        print(
            f"\n=== Benchmarking {size:,} games "
            f"({'bulk-loaded' if bulk else 'real pipeline'}) ===",
            flush=True,
        )
        size_json = workdir / f"result-{size}.json"
        _run_child(
            [("--bulk" if bulk else "--single"), str(size), "--workdir", str(workdir),
             "--out", str(size_json), "--seed", str(args.seed)]
            + (["--keep"] if args.keep else [])
        )
        result = json.loads(size_json.read_text(encoding="utf-8"))
        db_path = workdir / f"atomic-{size}.db"
        if db_path.exists():
            gui_json = workdir / f"gui-{size}.json"
            try:
                _run_child(["--gui-only", str(db_path), "--out", str(gui_json)])
                result["gui"] = json.loads(gui_json.read_text(encoding="utf-8"))
            except RuntimeError as exc:  # pragma: no cover - GUI env dependent
                result["gui_error"] = str(exc)
        report["results"][str(size)] = result
        print(json.dumps({k: v for k, v in result.items() if not k.startswith("explorer_plan")},
                         indent=2), flush=True)
        if not args.keep:
            db_path.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm"):
                Path(str(db_path) + suffix).unlink(missing_ok=True)
            (workdir / f"games-{size}.pgn").unlink(missing_ok=True)

    Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nWrote {args.out}", flush=True)
    if not args.keep:
        shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
