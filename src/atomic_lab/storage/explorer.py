from __future__ import annotations

import contextlib
import threading
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from atomic_lab.domain.explorer import ExplorerPosition, build_explorer_timeline
from atomic_lab.review.pgn import PGNError, parse_pgn
from atomic_lab.storage.database import Database


@dataclass(frozen=True)
class ExplorerFilters:
    player: str = ""
    source_kind: str = ""
    result: str = ""
    date_from: str = ""
    date_to: str = ""
    variant: str = ""
    opponent: str = ""
    min_elo: str = ""
    max_elo: str = ""
    elo_scope: str = "either"


@dataclass(frozen=True)
class ExplorerSummary:
    matched_games: int
    white_wins: int
    draws: int
    black_wins: int
    known_results: int
    unknown_results: int
    eligible_games: int = 0
    selected_games: int = 0
    indexed_games: int = 0


@dataclass(frozen=True)
class ExplorerMoveStat:
    move_uci: str
    san: str
    games: int
    white_wins: int
    draws: int
    black_wins: int
    known_results: int
    unknown_results: int


@dataclass(frozen=True)
class ExplorerGame:
    game_id: int
    white: str | None
    black: str | None
    result: str
    date_played: str | None
    source_kind: str
    move_uci: str | None
    san: str | None
    white_elo: str | None = None
    black_elo: str | None = None


@dataclass(frozen=True)
class ExplorerPage:
    games: tuple[ExplorerGame, ...]
    next_cursor: int | None


@dataclass(frozen=True)
class BackfillProgress:
    processed_games: int
    indexed_games: int
    skipped_without_pgn: int
    skipped_invalid_pgn: int
    complete: bool
    last_error: str | None


class ExplorerRepository:
    """Indexed, history-aware corpus queries for Atomic Explorer."""

    _CACHE_LIMIT = 128
    MIN_GAME_LIMIT = 1_000
    MAX_GAME_LIMIT = 100_000
    DEFAULT_GAME_LIMIT = 10_000

    def __init__(self, database: Database) -> None:
        self.database = database
        self._cache: OrderedDict[tuple[object, ...], object] = OrderedDict()
        self._cache_lock = threading.Lock()

    def _generation(self, connection=None) -> int:
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            row = db_connection.execute(
                "SELECT generation FROM explorer_index_state WHERE id = 1"
            ).fetchone()
        return int(row["generation"]) if row else 0

    @staticmethod
    def bump_generation(connection) -> None:
        """Invalidate every cached Explorer result by advancing the corpus generation.

        Bulk importers call this once per batch instead of once per game (the
        default elsewhere) so a large import does not repeatedly evict the whole
        result cache while it runs.
        """
        connection.execute(
            """
            UPDATE explorer_index_state
            SET generation = generation + 1, updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    @staticmethod
    def mark_game_added(connection, game_id: int, *, bump_generation: bool = True) -> None:
        """Invalidate corpus caches and flag an unindexed game for the backfill.

        ``bump_generation`` may be disabled by a bulk importer that invalidates the
        caches once per batch rather than once per stored game.

        This is only called for a stored game that has **no** Explorer rows yet
        (a metadata-only row, or a row imported without positions). The new game
        carries ``explorer_indexed = 0`` by default, so the resumable backfill is
        reopened. Games whose positions are indexed inline are marked complete by
        :meth:`index_game` and never reach this path.
        """
        if bump_generation:
            ExplorerRepository.bump_generation(connection)
        connection.execute(
            """
            UPDATE explorer_index_state
            SET backfill_status = 'pending', updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    def _cache_get(self, key: tuple[object, ...]):
        with self._cache_lock:
            value = self._cache.get(key)
            if value is not None:
                self._cache.move_to_end(key)
            return value

    def _cache_set(self, key: tuple[object, ...], value: object) -> None:
        with self._cache_lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while len(self._cache) > self._CACHE_LIMIT:
                self._cache.popitem(last=False)

    @staticmethod
    def _normalized_elo_bound(value: str | None, label: str) -> str | None:
        if value == "":
            return None
        if not isinstance(value, str) or not value.isascii() or not value.isdigit():
            raise ValueError(f"{label} Elo must be a non-negative whole number.")
        return value.lstrip("0") or "0"

    @classmethod
    def validate_elo_filters(cls, filters: ExplorerFilters) -> None:
        minimum = cls._normalized_elo_bound(filters.min_elo, "Minimum")
        maximum = cls._normalized_elo_bound(filters.max_elo, "Maximum")
        if filters.elo_scope not in {"either", "white", "black", "both"}:
            raise ValueError("Choose Either player, White, Black, or Both players.")
        if minimum is not None and maximum is not None:
            if (len(minimum), minimum) > (len(maximum), maximum):
                raise ValueError("Minimum Elo cannot be greater than maximum Elo.")

    @staticmethod
    def _filter_sql(filters: ExplorerFilters) -> tuple[str, tuple[object, ...]]:
        clauses: list[str] = []
        params: list[object] = []
        player = filters.player.strip().lower()
        opponent = filters.opponent.strip().lower()
        if player and opponent:
            clauses.append(
                "((LOWER(COALESCE(g.white, '')) LIKE ? AND "
                "LOWER(COALESCE(g.black, '')) LIKE ?) OR "
                "(LOWER(COALESCE(g.black, '')) LIKE ? AND "
                "LOWER(COALESCE(g.white, '')) LIKE ?))"
            )
            player_value = f"%{player}%"
            opponent_value = f"%{opponent}%"
            params.extend(
                (player_value, opponent_value, player_value, opponent_value)
            )
        elif player or opponent:
            clauses.append(
                "(LOWER(COALESCE(g.white, '')) LIKE ? OR "
                "LOWER(COALESCE(g.black, '')) LIKE ?)"
            )
            value = f"%{player or opponent}%"
            params.extend((value, value))
        if filters.source_kind.strip():
            clauses.append("g.source_kind = ?")
            params.append(filters.source_kind.strip())
        if filters.result.strip():
            if filters.result.strip().lower() == "unknown":
                clauses.append("g.result NOT IN ('1-0', '1/2-1/2', '0-1')")
            else:
                clauses.append("g.result = ?")
                params.append(filters.result.strip())
        if filters.date_from.strip():
            clauses.append(
                "date(replace(substr(COALESCE(g.date_played, ''), 1, 10), '.', '-')) >= date(?)"
            )
            params.append(filters.date_from.strip())
        if filters.date_to.strip():
            clauses.append(
                "date(replace(substr(COALESCE(g.date_played, ''), 1, 10), '.', '-')) <= date(?)"
            )
            params.append(filters.date_to.strip())
        if filters.variant.strip():
            clauses.append("g.variant = ?")
            params.append(filters.variant.strip())
        ExplorerRepository.validate_elo_filters(filters)
        minimum = ExplorerRepository._normalized_elo_bound(filters.min_elo, "Minimum")
        maximum = ExplorerRepository._normalized_elo_bound(filters.max_elo, "Maximum")
        if minimum is not None or maximum is not None:
            def rating_matches(column: str) -> str:
                clauses_for_rating = [
                    f"(typeof({column}) = 'text' AND {column} <> '' "
                    f"AND {column} NOT GLOB '*[^0-9]*')"
                ]
                normalized = (
                    f"(CASE WHEN ltrim({column}, '0') = '' THEN '0' "
                    f"ELSE ltrim({column}, '0') END)"
                )
                if minimum is not None:
                    clauses_for_rating.append(
                        f"(length({normalized}) > ? OR "
                        f"(length({normalized}) = ? AND {normalized} >= ? COLLATE BINARY))"
                    )
                    params.extend((len(minimum), len(minimum), minimum))
                if maximum is not None:
                    clauses_for_rating.append(
                        f"(length({normalized}) < ? OR "
                        f"(length({normalized}) = ? AND {normalized} <= ? COLLATE BINARY))"
                    )
                    params.extend((len(maximum), len(maximum), maximum))
                return "(" + " AND ".join(clauses_for_rating) + ")"

            if filters.elo_scope == "white":
                clauses.append(rating_matches("g.white_elo"))
            elif filters.elo_scope == "black":
                clauses.append(rating_matches("g.black_elo"))
            elif filters.elo_scope == "both":
                clauses.append(
                    f"({rating_matches('g.white_elo')} AND "
                    f"{rating_matches('g.black_elo')})"
                )
            else:
                clauses.append(
                    f"({rating_matches('g.white_elo')} OR "
                    f"{rating_matches('g.black_elo')})"
                )
        return (" AND " + " AND ".join(clauses) if clauses else "", tuple(params))

    @staticmethod
    def _summary_from_row(row) -> ExplorerSummary:
        return ExplorerSummary(
            matched_games=int(row["matched_games"]),
            white_wins=int(row["white_wins"]),
            draws=int(row["draws"]),
            black_wins=int(row["black_wins"]),
            known_results=int(row["known_results"]),
            unknown_results=int(row["unknown_results"]),
            eligible_games=int(row["eligible_games"]),
            selected_games=int(row["selected_games"]),
            indexed_games=int(row["indexed_games"]),
        )

    @classmethod
    def clamp_game_limit(cls, game_limit: int) -> int:
        return max(cls.MIN_GAME_LIMIT, min(cls.MAX_GAME_LIMIT, int(game_limit)))

    @staticmethod
    def _sample_ctes(filters: ExplorerFilters, game_limit: int) -> tuple[str, tuple[object, ...]]:
        filter_sql, params = ExplorerRepository._filter_sql(filters)
        # ``eligible`` also carries each game's per-game coverage flag so the
        # ``indexed`` count below can be answered from the sampled rows alone.
        # Deriving it from ``imported_games.explorer_indexed`` (the authoritative
        # per-game coverage record) is exactly equivalent to counting sampled
        # games that own Explorer rows, but avoids the ``COUNT(DISTINCT
        # p.game_id)`` join that materialised every sampled game's explorer rows
        # -- the single most expensive part of a cold position summary.
        ctes = f"""
        WITH eligible AS (
            SELECT g.id AS id, g.explorer_indexed AS explorer_indexed
            FROM imported_games g
            WHERE 1 = 1 {filter_sql}
        ),
        sampled AS (
            SELECT id, explorer_indexed
            FROM eligible
            ORDER BY ((id % 2147483647) * 48271) % 2147483647, id
            LIMIT ?
        ),
        indexed AS (
            SELECT id
            FROM sampled
            WHERE explorer_indexed = 1
        )
        """
        return ctes, (*params, ExplorerRepository.clamp_game_limit(game_limit))

    def sampled_game_ids(
        self,
        filters: ExplorerFilters = ExplorerFilters(),
        *,
        game_limit: int = DEFAULT_GAME_LIMIT,
        connection=None,
    ) -> tuple[int, ...]:
        """Return the deterministic, ID-hash sample after applying active metadata filters.

        Multiplication modulo a prime permutes ordinary positive row IDs rather than
        selecting a chronological prefix or suffix. Ties are resolved by ID.
        """
        ctes, params = self._sample_ctes(filters, game_limit)
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            rows = db_connection.execute(
                f"""
                {ctes}
                SELECT id FROM sampled
                ORDER BY ((id % 2147483647) * 48271) % 2147483647, id
                """,
                params,
            ).fetchall()
        return tuple(int(row["id"]) for row in rows)

    def position_summary(
        self,
        key: str,
        filters: ExplorerFilters = ExplorerFilters(),
        *,
        game_limit: int = DEFAULT_GAME_LIMIT,
        connection=None,
    ) -> ExplorerSummary:
        generation = self._generation(connection)
        game_limit = self.clamp_game_limit(game_limit)
        cache_key = ("summary", generation, key, filters, game_limit)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        ctes, params = self._sample_ctes(filters, game_limit)
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            row = db_connection.execute(
                f"""
                {ctes},
                matches AS (
                    SELECT s.id AS game_id, p.result
                    FROM sampled s
                    CROSS JOIN explorer_positions p
                      ON p.game_id = s.id AND p.position_key = ? AND p.first_occurrence = 1
                )
                SELECT (SELECT COUNT(*) FROM eligible) AS eligible_games,
                       (SELECT COUNT(*) FROM sampled) AS selected_games,
                       (SELECT COUNT(*) FROM indexed) AS indexed_games,
                       COUNT(*) AS matched_games,
                       COALESCE(SUM(CASE WHEN result = '1-0' THEN 1 ELSE 0 END), 0) AS white_wins,
                       COALESCE(SUM(CASE WHEN result = '1/2-1/2' THEN 1 ELSE 0 END), 0) AS draws,
                       COALESCE(SUM(CASE WHEN result = '0-1' THEN 1 ELSE 0 END), 0) AS black_wins,
                       COALESCE(SUM(CASE WHEN result IN ('1-0', '1/2-1/2', '0-1') THEN 1 ELSE 0 END), 0)
                           AS known_results,
                       COALESCE(SUM(CASE WHEN result IN ('1-0', '1/2-1/2', '0-1') THEN 0 ELSE 1 END), 0)
                           AS unknown_results
                FROM matches
                """,
                (*params, key),
            ).fetchone()
        summary = self._summary_from_row(row)
        self._cache_set(cache_key, summary)
        return summary

    def move_stats(
        self,
        key: str,
        filters: ExplorerFilters = ExplorerFilters(),
        *,
        game_limit: int = DEFAULT_GAME_LIMIT,
        connection=None,
    ) -> tuple[ExplorerMoveStat, ...]:
        generation = self._generation(connection)
        game_limit = self.clamp_game_limit(game_limit)
        cache_key = ("moves", generation, key, filters, game_limit)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        ctes, params = self._sample_ctes(filters, game_limit)
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            rows = db_connection.execute(
                f"""
                {ctes}
                SELECT p.played_move, p.played_san, COUNT(*) AS games,
                       SUM(CASE WHEN p.result = '1-0' THEN 1 ELSE 0 END) AS white_wins,
                       SUM(CASE WHEN p.result = '1/2-1/2' THEN 1 ELSE 0 END) AS draws,
                       SUM(CASE WHEN p.result = '0-1' THEN 1 ELSE 0 END) AS black_wins,
                       SUM(CASE WHEN p.result IN ('1-0', '1/2-1/2', '0-1') THEN 1 ELSE 0 END)
                           AS known_results,
                       SUM(CASE WHEN p.result IN ('1-0', '1/2-1/2', '0-1') THEN 0 ELSE 1 END)
                           AS unknown_results
                FROM sampled s
                CROSS JOIN explorer_positions p
                  ON p.game_id = s.id AND p.position_key = ? AND p.first_occurrence = 1
                WHERE p.played_move IS NOT NULL
                GROUP BY p.played_move, p.played_san
                ORDER BY games DESC, p.played_san, p.played_move
                """,
                (*params, key),
            ).fetchall()
        result = tuple(
            ExplorerMoveStat(
                move_uci=str(row["played_move"]),
                san=str(row["played_san"] or row["played_move"]),
                games=int(row["games"]),
                white_wins=int(row["white_wins"]),
                draws=int(row["draws"]),
                black_wins=int(row["black_wins"]),
                known_results=int(row["known_results"]),
                unknown_results=int(row["unknown_results"]),
            )
            for row in rows
        )
        self._cache_set(cache_key, result)
        return result

    def matching_games(
        self,
        key: str,
        filters: ExplorerFilters = ExplorerFilters(),
        *,
        after_game_id: int = 0,
        limit: int = 50,
        connection=None,
    ) -> ExplorerPage:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        filter_sql, params = self._filter_sql(filters)
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        # Drive the scan from ``explorer_positions`` so the position-key index
        # bounds the work to the matching games only, and order by ``p.game_id``
        # -- the index's trailing column -- so a page arrives already in game
        # order. Ordering by ``g.id`` on this join made SQLite build a
        # corpus-sized temporary B-tree, while driving from ``imported_games``
        # (the previous form) rescanned every game to reach a rare position.
        # ``p.game_id`` equals ``g.id`` on the join, so the ordering, the keyset
        # cursor and the filters are unchanged.
        with lease as db_connection:
            rows = db_connection.execute(
                f"""
                SELECT g.id, g.white, g.black, g.result, g.date_played,
                       g.source_kind, g.white_elo, g.black_elo,
                       p.played_move, p.played_san
                FROM explorer_positions p
                JOIN imported_games g ON g.id = p.game_id
                WHERE p.position_key = ? AND p.first_occurrence = 1 AND p.game_id > ? {filter_sql}
                ORDER BY p.game_id
                LIMIT ?
                """,
                (key, after_game_id, *params, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        visible = rows[:limit]
        games = tuple(
            ExplorerGame(
                game_id=int(row["id"]),
                white=row["white"],
                black=row["black"],
                result=str(row["result"]),
                date_played=row["date_played"],
                source_kind=str(row["source_kind"]),
                move_uci=row["played_move"],
                san=row["played_san"],
                white_elo=row["white_elo"],
                black_elo=row["black_elo"],
            )
            for row in visible
        )
        return ExplorerPage(
            games=games,
            next_cursor=games[-1].game_id if has_more and games else None,
        )

    def matching_game_count(
        self, key: str, filters: ExplorerFilters = ExplorerFilters(), *, connection=None
    ) -> int:
        filter_sql, params = self._filter_sql(filters)
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            if not filter_sql:
                # ``idx_explorer_first_game_key`` is UNIQUE on (game_id, position_key)
                # for first_occurrence rows, so a matching game contributes exactly one
                # row. Counting rows is therefore counting games, and the covering
                # position-key index answers it without touching ``imported_games``
                # (which is what made the joined count read every PGN).
                row = db_connection.execute(
                    """
                    SELECT COUNT(*) AS games
                    FROM explorer_positions
                    WHERE position_key = ? AND first_occurrence = 1
                    """,
                    (key,),
                ).fetchone()
                return int(row["games"])
            # With filters the metadata columns force the join, but the same
            # uniqueness means ``COUNT(*)`` already equals ``COUNT(DISTINCT g.id)``
            # (the PK join cannot duplicate a row) -- skipping the DISTINCT avoids a
            # corpus-sized temporary B-tree.
            row = db_connection.execute(
                f"""
                SELECT COUNT(*) AS games
                FROM explorer_positions p
                JOIN imported_games g ON g.id = p.game_id
                WHERE p.position_key = ? AND p.first_occurrence = 1 {filter_sql}
                """,
                (key, *params),
            ).fetchone()
            return int(row["games"])

    def game_at_position(
        self, game_id: int, key: str, *, connection=None
    ) -> tuple[str | None, int | None]:
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            row = db_connection.execute(
                """
                SELECT g.pgn, p.ply
                FROM imported_games g
                LEFT JOIN explorer_positions p
                  ON p.game_id = g.id AND p.position_key = ? AND p.first_occurrence = 1
                WHERE g.id = ?
                """,
                (key, game_id),
            ).fetchone()
        if row is None:
            return None, None
        return row["pgn"], int(row["ply"]) if row["ply"] is not None else None

    def corpus_summary(self, *, connection=None) -> tuple[int, int, int]:
        generation = self._generation(connection)
        cache_key = ("corpus", generation)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        # Three independent aggregates instead of a single LEFT JOIN: the join
        # materialised every explorer row of the whole corpus (tens of millions
        # at a million games) only to compute these three counts. ``games`` and
        # ``indexed_plies`` are plain row counts, and ``positions`` can be
        # answered from the covering ``idx_explorer_position_key`` index, so the
        # query no longer scales with the corpus join size.
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            row = db_connection.execute(
                """
                SELECT (SELECT COUNT(*) FROM imported_games) AS games,
                       (SELECT COUNT(DISTINCT position_key) FROM explorer_positions) AS positions,
                       (SELECT COUNT(*) FROM explorer_positions) AS indexed_plies
                """
            ).fetchone()
        summary = (int(row["games"]), int(row["positions"]), int(row["indexed_plies"]))
        self._cache_set(cache_key, summary)
        return summary

    def index_readiness(self, *, connection=None) -> tuple[str, str | None]:
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            row = db_connection.execute(
                """
                SELECT backfill_status, backfill_error
                FROM explorer_index_state
                WHERE id = 1
                """
            ).fetchone()
        if row is None:
            raise RuntimeError("Explorer index state is missing")
        return str(row["backfill_status"]), row["backfill_error"]

    def list_sources(self, *, connection=None) -> tuple[str, ...]:
        generation = self._generation(connection)
        cache_key = ("sources", generation)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            rows = db_connection.execute(
                "SELECT DISTINCT source_kind FROM imported_games ORDER BY source_kind"
            ).fetchall()
        sources = tuple(str(row["source_kind"]) for row in rows if row["source_kind"])
        self._cache_set(cache_key, sources)
        return sources

    def list_variants(self, *, connection=None) -> tuple[str, ...]:
        generation = self._generation(connection)
        cache_key = ("variants", generation)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        lease = contextlib.nullcontext(connection) if connection is not None else self.database.shared_read()
        with lease as db_connection:
            rows = db_connection.execute(
                "SELECT DISTINCT variant FROM imported_games ORDER BY variant"
            ).fetchall()
        variants = tuple(str(row["variant"]) for row in rows if row["variant"])
        self._cache_set(cache_key, variants)
        return variants

    def index_game(
        self,
        game_id: int,
        result: str,
        positions: list[tuple[int, str, str]],
        *,
        history_known: bool = True,
        connection=None,
        bump_generation: bool = True,
    ) -> int:
        timeline = build_explorer_timeline(positions, history_known=history_known)
        if connection is not None:
            return self._insert_timeline(
                connection, game_id, result, timeline, bump_generation=bump_generation
            )
        with self.database.transaction() as transaction:
            return self._insert_timeline(
                transaction, game_id, result, timeline, bump_generation=bump_generation
            )

    def _insert_timeline(
        self,
        connection,
        game_id: int,
        result: str,
        timeline: tuple[ExplorerPosition, ...],
        *,
        bump_generation: bool = True,
    ) -> int:
        if not timeline:
            return 0
        cursor = connection.executemany(
            """
            INSERT OR IGNORE INTO explorer_positions(
                game_id, ply, position_key, fen, played_move, played_san,
                result, halfmove_clock, fullmove_number, repetition_count,
                history_known, first_occurrence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    game_id,
                    position.ply,
                    position.position_key,
                    position.fen,
                    position.played_move,
                    position.played_san,
                    result,
                    position.halfmove_clock,
                    position.fullmove_number,
                    position.repetition_count,
                    int(position.history_known),
                    int(position.first_occurrence),
                )
                for position in timeline
            ],
        )
        inserted = int(cursor.rowcount)
        if inserted and bump_generation:
            self.bump_generation(connection)
        # The game now owns a complete Explorer timeline; record that coverage so
        # the resumable backfill never re-parses its PGN. ``INSERT OR IGNORE``
        # keeps a re-index idempotent, so marking on an already-covered game is
        # harmless.
        connection.execute(
            "UPDATE imported_games SET explorer_indexed = 1 WHERE id = ?",
            (game_id,),
        )
        return inserted

    def backfill_batch(self, *, limit: int = 50) -> BackfillProgress:
        """Index a bounded batch of imported games that still lack Explorer rows.

        Coverage is tracked per game (``imported_games.explorer_indexed``): a game
        the importer already indexed inline is never re-parsed, a genuinely
        unindexed game is picked up in ascending ID order, and a game whose stored
        PGN is missing or unparseable is marked terminal (``2``) so the walk can
        still report completion without retrying it forever. The batch runs in a
        single transaction, so it is idempotent and safely resumable after a
        restart or interruption.

        The batch runs on a worker-owned connection (see
        :meth:`_backfill_transaction`): Explorer drives it from a ``QThreadPool``
        worker, so it must never read or commit on the shared GUI-thread handle.
        While the durable coverage reconciliation owns the resumable cursor the
        normal backfill stands down rather than race it over the same corpus.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        with self._backfill_transaction() as connection:
            if self.database.coverage_reconciliation_owns_cursor(connection):
                # Coverage reconciliation is using the corpus and the cursor;
                # report the batch as done so the caller does not busy-retry.
                return BackfillProgress(0, 0, 0, 0, True, None)
            return self._backfill_batch_on(connection, limit)

    @contextmanager
    def _backfill_transaction(self):
        """A durable write transaction for the PGN backfill on its own connection.

        A file-backed database gets a worker-owned connection with an explicit
        ``BEGIN IMMEDIATE``: the batch commits all of its coverage marks together
        and ``busy_timeout`` makes a concurrent writer wait instead of failing.
        ``:memory:`` cannot be shared across connections, so there the shared
        connection is used under the database lock (and committed by
        :meth:`Database.transaction`).
        """
        if self.database.path == Path(":memory:"):
            # The shared connection is guarded by ``Database.transaction`` (which
            # already takes write admission and the cross-process mutex), so
            # nothing else is needed here.
            with self.database.transaction() as connection:
                yield connection
            return
        # Worker-owned connection: participate in the same in-process write
        # coordination and cross-process ownership as every other mutation.
        # Admission is taken *before* the cross-process mutex and *before*
        # ``BEGIN IMMEDIATE`` so the backfill never waits for a gate while
        # holding a SQLite write transaction (see ``write_coordinator`` and
        # ``process_lock``). A maintenance owner is privileged/recursive, so it
        # proceeds without waiting.
        with self.database.write_admission():
            with self.database.cross_process_lock():
                with self.database.write_connection() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        yield connection
                    except BaseException:
                        connection.rollback()
                        raise
                    else:
                        connection.commit()

    def _backfill_batch_on(self, connection, limit: int) -> BackfillProgress:
        state = connection.execute(
            "SELECT backfill_status, backfill_error FROM explorer_index_state WHERE id = 1"
        ).fetchone()
        if state is None:
            raise RuntimeError("Explorer index state is missing")
        if state["backfill_status"] == "complete":
            return BackfillProgress(0, 0, 0, 0, True, state["backfill_error"])

        games = connection.execute(
            """
            SELECT id, pgn, result
            FROM imported_games
            WHERE explorer_indexed = 0
            ORDER BY id
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        indexed = skipped_without_pgn = skipped_invalid = 0
        errors: list[str] = []
        for game in games:
            game_id = int(game["id"])
            pgn = game["pgn"]
            if not pgn:
                skipped_without_pgn += 1
                self._mark_index_skipped(connection, game_id)
                continue
            try:
                parsed = parse_pgn(str(pgn))
                if not parsed.session.records:
                    skipped_invalid += 1
                    self._mark_index_skipped(connection, game_id)
                    continue
                positions = [
                    (record.ply, record.before_fen, record.move_uci)
                    for record in parsed.session.records
                ]
                # ``index_game`` marks the game covered (``explorer_indexed``
                # = 1) inside this same transaction.
                self.index_game(
                    game_id,
                    str(game["result"]),
                    positions,
                    history_known="FEN" not in parsed.headers,
                    connection=connection,
                )
                indexed += 1
            except (PGNError, ValueError) as exc:
                skipped_invalid += 1
                self._mark_index_skipped(connection, game_id)
                errors.append(f"Game {game_id}: {exc}")

        remaining = connection.execute(
            "SELECT 1 FROM imported_games WHERE explorer_indexed = 0 LIMIT 1"
        ).fetchone()
        complete = remaining is None
        error_text = "; ".join(errors[:3]) if errors else None
        connection.execute(
            """
            UPDATE explorer_index_state
            SET backfill_status = ?, backfill_error = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            ("complete" if complete else "running", error_text),
        )
        return BackfillProgress(
            processed_games=len(games),
            indexed_games=indexed,
            skipped_without_pgn=skipped_without_pgn,
            skipped_invalid_pgn=skipped_invalid,
            complete=complete,
            last_error=error_text,
        )

    @staticmethod
    def _mark_index_skipped(connection, game_id: int) -> None:
        """Record that a game cannot be indexed (no PGN, or an unparseable one).

        ``2`` is terminal: the game is neither counted as indexed nor retried, so
        the resumable backfill can still reach ``complete`` without falsely
        claiming the game has Explorer coverage.
        """
        connection.execute(
            "UPDATE imported_games SET explorer_indexed = 2 WHERE id = ?",
            (game_id,),
        )

    def reset_backfill(self) -> None:
        """Force every imported game to be re-examined by the resumable backfill."""
        with self.database.transaction() as connection:
            connection.execute("UPDATE imported_games SET explorer_indexed = 0")
            connection.execute(
                """
                UPDATE explorer_index_state
                SET last_game_id = 0, backfill_status = 'pending',
                    backfill_error = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE id = 1
                """
            )
