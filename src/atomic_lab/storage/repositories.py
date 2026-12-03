from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timezone

from atomic_lab.storage.database import Database


@dataclass(frozen=True)
class GameRecord:
    id: int
    created_at: str
    white: str
    black: str
    result: str
    initial_fen: str
    pgn: str
    variant: str
    source: str


@dataclass(frozen=True)
class MoveAnalysisRecord:
    id: int
    game_id: int
    ply: int
    position_fen: str
    move_uci: str
    san: str
    best_move: str
    eval_before: int
    eval_after: int
    eval_loss: int
    variations_json: str
    explanation: str
    classification: str
    mistake_category: str | None
    created_at: str
    player_username: str | None = None
    account_source: str | None = None
    is_main_player: int = 0


@dataclass(frozen=True)
class CategoryCount:
    category: str
    count: int


@dataclass(frozen=True)
class RecentMistake:
    """A stored mistake joined with its source game for dashboard listings."""

    game_id: int
    ply: int
    position_fen: str
    san: str
    classification: str
    eval_loss: int
    played_at: str | None
    opponent: str
    opponent_elo: str | None
    is_main_player: bool


@dataclass(frozen=True)
class PlayerRating:
    """Latest stored rating for the configured player account."""

    rating: int
    source: str
    sample: int


@dataclass(frozen=True)
class AccuracyPoint:
    date: str
    accuracy: float


@dataclass(frozen=True)
class StatisticsSummary:
    total_games: int
    total_moves: int
    mistakes: int
    blunders: int
    average_accuracy: float
    category_counts: dict[str, int]
    accuracy_trend: tuple[AccuracyPoint, ...]
    improvement: float


@dataclass(frozen=True)
class QuizRecord:
    id: int
    created_at: str
    mode: str
    difficulty: str
    source_move_id: int | None
    position_fen: str
    best_move: str
    played_move: str
    san: str | None
    explanation: str
    source_kind: str
    source_position_id: int | None
    player_color: str | None
    source_white: str | None
    source_black: str | None
    source_result: str | None
    engine_data: str | None
    mistake_category: str | None = None


@dataclass(frozen=True)
class CategoryAttemptStats:
    category: str
    attempts: int
    mistakes: int
    correct: int
    accuracy: float


@dataclass(frozen=True)
class ImportJobRecord:
    id: int
    source_kind: str
    source_name: str
    status: str
    total_games: int
    processed_games: int
    imported_games: int
    skipped_games: int
    positions_added: int
    checkpoint: str | None
    error: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ImportedGameRecord:
    id: int
    job_id: int
    source_kind: str
    source_game_id: str | None
    white: str | None
    black: str | None
    result: str
    variant: str
    played_at: int | None
    pgn_hash: str
    created_at: str
    pgn: str | None = None
    analyzed_game_id: int | None = None
    white_elo: str | None = None
    black_elo: str | None = None
    time_control: str | None = None
    site: str | None = None
    date_played: str | None = None


@dataclass(frozen=True)
class ImportedPositionRecord:
    id: int
    game_id: int
    ply: int
    fen: str
    played_move: str
    result: str
    created_at: str


@dataclass(frozen=True)
class CorpusStats:
    jobs: int
    games: int
    positions: int
    quizzed_positions: int


@dataclass(frozen=True)
class QuizAttemptRecord:
    id: int
    quiz_id: int
    attempted_move: str
    correct: bool
    score: int
    created_at: str
    eval_loss: int = 0
    classification: str | None = None
    used_hint: bool = False


def _display_date(date_played: object, played_at: object, created_at: object) -> str | None:
    """Normalise the various stored date formats into a short display string."""
    if date_played:
        return str(date_played).replace(".", "-")
    if played_at:
        try:
            return datetime.fromtimestamp(int(str(played_at)), tz=timezone.utc).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OSError):
            pass
    if created_at:
        return str(created_at)[:10]
    return None


class GameRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(
        self,
        white: str,
        black: str,
        result: str,
        initial_fen: str,
        pgn: str,
        source: str = "manual",
    ) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO games(white, black, result, initial_fen, pgn, variant, source)
                VALUES (?, ?, ?, ?, ?, 'Atomic', ?)
                """,
                (white, black, result, initial_fen, pgn, source),
            )
            return int(cursor.lastrowid)

    def update_pgn(self, game_id: int, pgn: str) -> None:
        with self.database.transaction() as connection:
            connection.execute("UPDATE games SET pgn = ? WHERE id = ?", (pgn, game_id))

    def delete(self, game_id: int) -> None:
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM games WHERE id = ?", (game_id,))

    def get(self, game_id: int) -> GameRecord | None:
        row = self.database.connection.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
        return GameRecord(**dict(row)) if row is not None else None

    def recent(self, limit: int = 50) -> list[GameRecord]:
        rows = self.database.connection.execute(
            "SELECT * FROM games ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [GameRecord(**dict(row)) for row in rows]

    def analyzed_games(self, limit: int = 100) -> list[GameRecord]:
        rows = self.database.connection.execute(
            """
            SELECT g.* FROM games g
            WHERE EXISTS (SELECT 1 FROM move_analyses m WHERE m.game_id = g.id)
            ORDER BY g.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [GameRecord(**dict(row)) for row in rows]

    def count(self) -> int:
        return int(self.database.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])


class ImportRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create_job(
        self,
        source_kind: str,
        source_name: str,
        *,
        total_games: int = 0,
        checkpoint: str | None = None,
    ) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO import_jobs(source_kind, source_name, status, total_games, checkpoint)
                VALUES (?, ?, 'pending', ?, ?)
                """,
                (source_kind, source_name, total_games, checkpoint),
            )
            return int(cursor.lastrowid)

    def update_progress(
        self,
        job_id: int,
        *,
        processed_games: int,
        imported_games: int,
        skipped_games: int,
        positions_added: int,
        status: str,
        checkpoint: str | None = None,
        error: str | None = None,
        total_games: int | None = None,
    ) -> None:
        assignments = [
            "processed_games = ?",
            "imported_games = ?",
            "skipped_games = ?",
            "positions_added = ?",
            "status = ?",
            "checkpoint = ?",
            "error = ?",
            "updated_at = CURRENT_TIMESTAMP",
        ]
        params: list[object] = [
            processed_games,
            imported_games,
            skipped_games,
            positions_added,
            status,
            checkpoint,
            error,
        ]
        if total_games is not None:
            assignments.append("total_games = ?")
            params.append(total_games)
        params.append(job_id)
        with self.database.transaction() as connection:
            connection.execute(
                f"UPDATE import_jobs SET {', '.join(assignments)} WHERE id = ?",
                params,
            )

    def get_job(self, job_id: int) -> ImportJobRecord | None:
        row = self.database.connection.execute(
            "SELECT * FROM import_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return ImportJobRecord(**dict(row)) if row is not None else None

    def list_jobs(self, limit: int = 50) -> list[ImportJobRecord]:
        rows = self.database.connection.execute(
            "SELECT * FROM import_jobs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [ImportJobRecord(**dict(row)) for row in rows]

    def latest_resumable(self, source_kind: str | None = None) -> ImportJobRecord | None:
        query = "SELECT * FROM import_jobs WHERE status IN ('running', 'cancelled', 'failed')"
        params: list[object] = []
        if source_kind is not None:
            query += " AND source_kind = ?"
            params.append(source_kind)
        query += " ORDER BY id DESC LIMIT 1"
        row = self.database.connection.execute(query, params).fetchone()
        return ImportJobRecord(**dict(row)) if row is not None else None

    def add_game(
        self,
        *,
        job_id: int,
        source_kind: str,
        source_game_id: str | None,
        white: str | None,
        black: str | None,
        result: str,
        variant: str,
        played_at: int | None,
        pgn_hash: str,
        pgn: str | None = None,
        white_elo: str | None = None,
        black_elo: str | None = None,
        time_control: str | None = None,
        site: str | None = None,
        date_played: str | None = None,
    ) -> int | None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO imported_games(
                    job_id, source_kind, source_game_id, white, black, result,
                    variant, played_at, pgn_hash, pgn, white_elo, black_elo,
                    time_control, site, date_played
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    source_kind,
                    source_game_id,
                    white,
                    black,
                    result,
                    variant,
                    played_at,
                    pgn_hash,
                    pgn,
                    white_elo,
                    black_elo,
                    time_control,
                    site,
                    date_played,
                ),
            )
            return int(cursor.lastrowid) if cursor.rowcount else None

    def add_game_with_positions(
        self,
        *,
        job_id: int,
        source_kind: str,
        source_game_id: str | None,
        white: str | None,
        black: str | None,
        result: str,
        variant: str,
        played_at: int | None,
        pgn_hash: str,
        positions: list[tuple[int, str, str]],
        pgn: str | None = None,
        white_elo: str | None = None,
        black_elo: str | None = None,
        time_control: str | None = None,
        site: str | None = None,
        date_played: str | None = None,
    ) -> tuple[int | None, int]:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO imported_games(
                    job_id, source_kind, source_game_id, white, black, result,
                    variant, played_at, pgn_hash, pgn, white_elo, black_elo,
                    time_control, site, date_played
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    source_kind,
                    source_game_id,
                    white,
                    black,
                    result,
                    variant,
                    played_at,
                    pgn_hash,
                    pgn,
                    white_elo,
                    black_elo,
                    time_control,
                    site,
                    date_played,
                ),
            )
            if not cursor.rowcount:
                return None, 0
            game_id = int(cursor.lastrowid)
            if positions:
                position_cursor = connection.executemany(
                    """
                    INSERT OR IGNORE INTO imported_positions(game_id, ply, fen, played_move, result)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (game_id, ply, fen, move, result)
                        for ply, fen, move in positions
                    ],
                )
                return game_id, int(position_cursor.rowcount)
            return game_id, 0

    def add_position(
        self,
        game_id: int,
        ply: int,
        fen: str,
        played_move: str,
        result: str,
    ) -> bool:
        return self.add_position_batch([(game_id, ply, fen, played_move, result)]) == 1

    def add_position_batch(
        self,
        rows: list[tuple[int, int, str, str, str]],
    ) -> int:
        if not rows:
            return 0
        with self.database.transaction() as connection:
            cursor = connection.executemany(
                """
                INSERT OR IGNORE INTO imported_positions(game_id, ply, fen, played_move, result)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            return int(cursor.rowcount)

    def corpus_stats(self) -> CorpusStats:
        connection = self.database.connection
        jobs = int(connection.execute("SELECT COUNT(*) FROM import_jobs").fetchone()[0])
        games = int(connection.execute("SELECT COUNT(*) FROM imported_games").fetchone()[0])
        positions = int(connection.execute("SELECT COUNT(*) FROM imported_positions").fetchone()[0])
        quizzed = int(
            connection.execute(
                "SELECT COUNT(*) FROM quizzes WHERE source_position_id IS NOT NULL"
            ).fetchone()[0]
        )
        return CorpusStats(jobs=jobs, games=games, positions=positions, quizzed_positions=quizzed)

    def sample_positions(
        self,
        limit: int,
        *,
        exclude_quizzed: bool = True,
    ) -> list[ImportedPositionRecord]:
        if limit < 1:
            return []
        quiz_filter = """
            AND NOT EXISTS (
                SELECT 1 FROM quizzes
                WHERE quizzes.source_position_id = imported_positions.id
            )
        """ if exclude_quizzed else ""
        maximum = int(
            self.database.connection.execute(
                "SELECT COALESCE(MAX(id), 0) FROM imported_positions"
            ).fetchone()[0]
        )
        if maximum == 0:
            return []
        start = int(self.database.connection.execute("SELECT ABS(RANDOM()) % ?", (maximum,)).fetchone()[0])
        for lower_bound in (max(1, start), 1):
            rows = self.database.connection.execute(
                f"""
                SELECT * FROM imported_positions
                WHERE id >= ? {quiz_filter}
                ORDER BY id
                LIMIT ?
                """,
                (lower_bound, limit),
            ).fetchall()
            if rows:
                return [ImportedPositionRecord(**dict(row)) for row in rows]
        return []

    def games_for_player(
        self,
        username: str,
        *,
        color: str | None = None,
        unanalyzed_only: bool = True,
        limit: int = 500,
    ) -> list[ImportedGameRecord]:
        normalized = username.strip().lower()
        if not normalized:
            return []
        if color == "white":
            color_clause = "LOWER(COALESCE(white, '')) = ?"
            params: list[object] = [normalized]
        elif color == "black":
            color_clause = "LOWER(COALESCE(black, '')) = ?"
            params = [normalized]
        else:
            color_clause = "(LOWER(COALESCE(white, '')) = ? OR LOWER(COALESCE(black, '')) = ?)"
            params = [normalized, normalized]
        analyzed_clause = "AND analyzed_game_id IS NULL" if unanalyzed_only else ""
        params.append(limit)
        rows = self.database.connection.execute(
            f"""
            SELECT * FROM imported_games
            WHERE {color_clause} {analyzed_clause}
            ORDER BY COALESCE(played_at, 0) DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [ImportedGameRecord(**dict(row)) for row in rows]

    def positions_for_game(self, game_id: int) -> list[ImportedPositionRecord]:
        rows = self.database.connection.execute(
            "SELECT * FROM imported_positions WHERE game_id = ? ORDER BY ply ASC",
            (game_id,),
        ).fetchall()
        return [ImportedPositionRecord(**dict(row)) for row in rows]

    def mark_game_analyzed(self, imported_game_id: int, analyzed_game_id: int) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE imported_games SET analyzed_game_id = ? WHERE id = ?",
                (analyzed_game_id, imported_game_id),
            )

    def list_imported_games(
        self,
        *,
        username: str | None = None,
        source_kind: str | None = None,
        limit: int = 12_000,
    ) -> list[ImportedGameRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if username and username.strip():
            norm = username.strip().lower()
            clauses.append("(LOWER(COALESCE(white, '')) = ? OR LOWER(COALESCE(black, '')) = ?)")
            params.extend([norm, norm])
        if source_kind and source_kind.strip():
            clauses.append("source_kind = ?")
            params.append(source_kind.strip())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = self.database.connection.execute(
            f"""
            SELECT * FROM imported_games
            {where}
            ORDER BY COALESCE(played_at, 0) DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [ImportedGameRecord(**dict(row)) for row in rows]

    def get_imported_game(self, imported_game_id: int) -> ImportedGameRecord | None:
        row = self.database.connection.execute(
            "SELECT * FROM imported_games WHERE id = ?",
            (imported_game_id,),
        ).fetchone()
        return ImportedGameRecord(**dict(row)) if row is not None else None

    def distinct_players(self, limit: int = 50) -> list[str]:
        rows = self.database.connection.execute(
            """
            SELECT name FROM (
                SELECT white AS name FROM imported_games WHERE white IS NOT NULL AND white != ''
                UNION
                SELECT black AS name FROM imported_games WHERE black IS NOT NULL AND black != ''
                UNION
                SELECT white AS name FROM games WHERE white IS NOT NULL AND white != '' AND white != 'White'
                UNION
                SELECT black AS name FROM games WHERE black IS NOT NULL AND black != '' AND black != 'Black'
            )
            ORDER BY LOWER(name) ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [str(row["name"]) for row in rows]


class MoveRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def _resolve_player_info(self, game_id: int, ply: int) -> tuple[str | None, str | None, int]:
        row = self.database.connection.execute(
            "SELECT white, black, source, pgn FROM games WHERE id = ?",
            (game_id,),
        ).fetchone()
        if row is None:
            return None, None, 0
        player_name = str(row["white"] if ply % 2 == 1 else row["black"]).strip()
        pgn_lower = str(row["pgn"] or "").lower()
        source = str(row["source"] or "").lower()
        if "chess.com" in pgn_lower or "chesscom" in source:
            account_source = "chesscom"
        elif "lichess" in pgn_lower or "lichess" in source:
            account_source = "lichess"
        else:
            account_source = source or "local"

        main_names = SettingsRepository(self.database).main_account_names_lower()
        is_main = 1 if (player_name and player_name.lower() in main_names) else 0
        return player_name or None, account_source, is_main

    def add(
        self,
        game_id: int,
        ply: int,
        position_fen: str,
        move_uci: str,
        san: str,
        best_move: str,
        eval_before: int,
        eval_after: int,
        eval_loss: int,
        variations: list[dict[str, object]],
        explanation: str,
        classification: str,
        category: str | None,
    ) -> int:
        player_username, account_source, is_main_player = self._resolve_player_info(game_id, ply)
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO move_analyses(
                    game_id, ply, position_fen, move_uci, san, best_move,
                    eval_before, eval_after, eval_loss, variations_json,
                    explanation, classification, mistake_category,
                    player_username, account_source, is_main_player
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_id, ply) DO UPDATE SET
                    position_fen = excluded.position_fen,
                    move_uci = excluded.move_uci,
                    san = excluded.san,
                    best_move = excluded.best_move,
                    eval_before = excluded.eval_before,
                    eval_after = excluded.eval_after,
                    eval_loss = excluded.eval_loss,
                    variations_json = excluded.variations_json,
                    explanation = excluded.explanation,
                    classification = excluded.classification,
                    mistake_category = excluded.mistake_category,
                    player_username = excluded.player_username,
                    account_source = excluded.account_source,
                    is_main_player = excluded.is_main_player
                """,
                (
                    game_id,
                    ply,
                    position_fen,
                    move_uci,
                    san,
                    best_move,
                    eval_before,
                    eval_after,
                    eval_loss,
                    json.dumps(variations),
                    explanation,
                    classification,
                    category,
                    player_username,
                    account_source,
                    is_main_player,
                ),
            )
            return int(cursor.lastrowid)

    def reclassify_player_accounts(
        self,
        lichess_username: str,
        chesscom_username: str,
    ) -> int:
        main_names = {
            name.strip().lower()
            for name in (lichess_username, chesscom_username)
            if name and name.strip()
        }
        rows = self.database.connection.execute(
            """
            SELECT m.id, m.ply, g.white, g.black, g.source, g.pgn
            FROM move_analyses m
            JOIN games g ON g.id = m.game_id
            """
        ).fetchall()
        updates: list[tuple[str | None, str, int, int]] = []
        for row in rows:
            player_name = str(row["white"] if int(row["ply"]) % 2 == 1 else row["black"]).strip()
            pgn_lower = str(row["pgn"] or "").lower()
            source = str(row["source"] or "").lower()
            if "chess.com" in pgn_lower or "chesscom" in source:
                account_source = "chesscom"
            elif "lichess" in pgn_lower or "lichess" in source:
                account_source = "lichess"
            else:
                account_source = source or "local"
            is_main = 1 if (player_name and player_name.lower() in main_names) else 0
            updates.append((player_name or None, account_source, is_main, int(row["id"])))
        with self.database.transaction() as connection:
            connection.executemany(
                """
                UPDATE move_analyses
                SET player_username = ?, account_source = ?, is_main_player = ?
                WHERE id = ?
                """,
                updates,
            )
        return len(updates)

    def for_game(self, game_id: int) -> list[MoveAnalysisRecord]:
        rows = self.database.connection.execute(
            "SELECT * FROM move_analyses WHERE game_id = ? ORDER BY ply", (game_id,)
        ).fetchall()
        return [MoveAnalysisRecord(**dict(row)) for row in rows]

    def get(self, move_id: int) -> MoveAnalysisRecord | None:
        row = self.database.connection.execute(
            "SELECT * FROM move_analyses WHERE id = ?", (move_id,)
        ).fetchone()
        return MoveAnalysisRecord(**dict(row)) if row is not None else None

    def search(
        self,
        *,
        limit: int = 200,
        classification: str | None = None,
        category: str | None = None,
        game_id: int | None = None,
        is_main_player: int | None = None,
        player_username: str | None = None,
    ) -> list[MoveAnalysisRecord]:
        query = "SELECT * FROM move_analyses WHERE 1 = 1"
        params: list[object] = []
        if classification is not None:
            query += " AND classification = ?"
            params.append(classification)
        if category is not None:
            query += " AND mistake_category = ?"
            params.append(category)
        if game_id is not None:
            query += " AND game_id = ?"
            params.append(game_id)
        if is_main_player is not None:
            query += " AND is_main_player = ?"
            params.append(is_main_player)
        if player_username is not None and player_username.strip():
            query += " AND LOWER(COALESCE(player_username, '')) = ?"
            params.append(player_username.strip().lower())
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = self.database.connection.execute(query, params).fetchall()
        return [MoveAnalysisRecord(**dict(row)) for row in rows]

    def distinct_mistake_players(self, *, is_main_player: int | None = None) -> list[str]:
        query = """
            SELECT DISTINCT player_username
            FROM move_analyses
            WHERE player_username IS NOT NULL AND player_username != ''
        """
        params: list[object] = []
        if is_main_player is not None:
            query += " AND is_main_player = ?"
            params.append(is_main_player)
        query += " ORDER BY LOWER(player_username) ASC"
        rows = self.database.connection.execute(query, params).fetchall()
        return [str(row["player_username"]) for row in rows]

    def recurring_categories(
        self,
        min_count: int = 2,
        *,
        is_main_player: int | None = None,
    ) -> list[CategoryCount]:
        query = """
            SELECT mistake_category AS category, COUNT(*) AS count
            FROM move_analyses
            WHERE classification IN ('mistake', 'blunder')
              AND mistake_category IS NOT NULL
        """
        params: list[object] = []
        if is_main_player is not None:
            query += " AND is_main_player = ?"
            params.append(is_main_player)
        query += """
            GROUP BY mistake_category
            HAVING COUNT(*) >= ?
            ORDER BY count DESC, category ASC
        """
        params.append(min_count)
        rows = self.database.connection.execute(query, params).fetchall()
        return [CategoryCount(category=row["category"], count=int(row["count"])) for row in rows]

    def training_candidates(
        self,
        min_loss: int = 75,
        limit: int = 50,
        category: str | None = None,
        is_main_player: int | None = None,
    ) -> list[MoveAnalysisRecord]:
        query = """
            SELECT * FROM move_analyses
            WHERE eval_loss >= ?
              AND classification IN ('inaccuracy', 'mistake', 'blunder')
        """
        params: list[object] = [min_loss]
        if category is not None:
            query += " AND mistake_category = ?"
            params.append(category)
        if is_main_player is not None:
            query += " AND is_main_player = ?"
            params.append(is_main_player)
        query += " ORDER BY eval_loss DESC, id DESC LIMIT ?"
        params.append(limit)
        rows = self.database.connection.execute(query, params).fetchall()
        return [MoveAnalysisRecord(**dict(row)) for row in rows]

    def mistakes_by_player_color(
        self,
        game_id: int,
        color: str,
        limit: int = 200,
    ) -> list[MoveAnalysisRecord]:
        """Return mistakes/inaccuracies/blunders made by the player of the given color in a game.

        ``color`` must be ``'white'`` or ``'black'``.  Odd plies are White, even plies are Black.
        """
        ply_parity = 1 if color == "white" else 0
        query = """
            SELECT * FROM move_analyses
            WHERE game_id = ?
              AND ply % 2 = ?
              AND classification IN ('inaccuracy', 'mistake', 'blunder')
            ORDER BY eval_loss DESC, ply ASC
            LIMIT ?
        """
        rows = self.database.connection.execute(
            query, (game_id, ply_parity, limit)
        ).fetchall()
        return [MoveAnalysisRecord(**dict(row)) for row in rows]

    def recent_mistakes(self, limit: int = 3) -> list[RecentMistake]:
        """Return the most recently stored mistakes with their source-game context.

        The opponent is derived from the ply parity (odd plies are White moves),
        and the opponent rating is taken from the linked imported game when the
        account/game metadata makes it available.
        """
        rows = self.database.connection.execute(
            """
            SELECT m.game_id, m.ply, m.position_fen, m.san, m.classification,
                   m.eval_loss, m.is_main_player,
                   g.white AS game_white, g.black AS game_black, g.created_at AS game_created_at,
                   ig.white AS imported_white, ig.black AS imported_black,
                   ig.white_elo, ig.black_elo, ig.date_played, ig.played_at
            FROM move_analyses AS m
            JOIN games AS g ON g.id = m.game_id
            LEFT JOIN imported_games AS ig ON ig.analyzed_game_id = g.id
            WHERE m.classification IN ('blunder', 'mistake', 'inaccuracy')
            ORDER BY m.id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        results: list[RecentMistake] = []
        for row in rows:
            ply = int(row["ply"])
            white_moved = ply % 2 == 1
            # Prefer the imported game's player names so the opponent label and
            # its rating always come from the same, most accurate source.
            white_name = row["imported_white"] or row["game_white"]
            black_name = row["imported_black"] or row["game_black"]
            opponent = str(black_name if white_moved else white_name)
            elo = row["black_elo"] if white_moved else row["white_elo"]
            results.append(
                RecentMistake(
                    game_id=int(row["game_id"]),
                    ply=ply,
                    position_fen=str(row["position_fen"]),
                    san=str(row["san"] or ""),
                    classification=str(row["classification"]),
                    eval_loss=int(row["eval_loss"]),
                    played_at=_display_date(row["date_played"], row["played_at"], row["game_created_at"]),
                    opponent=opponent or ("Black" if white_moved else "White"),
                    opponent_elo=str(elo) if elo else None,
                    is_main_player=bool(row["is_main_player"]),
                )
            )
        return results


class StatisticsRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def summary(self) -> StatisticsSummary:
        connection = self.database.connection
        total_games = int(connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])
        total_moves = int(connection.execute("SELECT COUNT(*) FROM move_analyses").fetchone()[0])
        mistakes = int(
            connection.execute(
                "SELECT COUNT(*) FROM move_analyses WHERE classification = 'mistake'"
            ).fetchone()[0]
        )
        blunders = int(
            connection.execute(
                "SELECT COUNT(*) FROM move_analyses WHERE classification = 'blunder'"
            ).fetchone()[0]
        )
        average_accuracy = float(
            connection.execute(
                """
                SELECT COALESCE(AVG(MAX(0.0, 100.0 - MIN(eval_loss, 500) / 5.0)), 0.0)
                FROM move_analyses
                """
            ).fetchone()[0]
        )
        category_rows = connection.execute(
            """
            SELECT mistake_category, COUNT(*) AS count
            FROM move_analyses
            WHERE classification IN ('mistake', 'blunder')
              AND mistake_category IS NOT NULL
            GROUP BY mistake_category
            ORDER BY count DESC, mistake_category ASC
            """
        ).fetchall()
        category_counts = {row["mistake_category"]: int(row["count"]) for row in category_rows}
        trend_rows = connection.execute(
            """
            SELECT DATE(created_at) AS day,
                   AVG(MAX(0.0, 100.0 - MIN(eval_loss, 500) / 5.0)) AS accuracy
            FROM move_analyses
            GROUP BY DATE(created_at)
            ORDER BY day ASC
            """
        ).fetchall()
        trend = tuple(
            AccuracyPoint(date=row["day"], accuracy=round(float(row["accuracy"]), 2))
            for row in trend_rows
        )
        improvement = round(trend[-1].accuracy - trend[0].accuracy, 2) if len(trend) > 1 else 0.0
        return StatisticsSummary(
            total_games=total_games,
            total_moves=total_moves,
            mistakes=mistakes,
            blunders=blunders,
            average_accuracy=round(average_accuracy, 2),
            category_counts=category_counts,
            accuracy_trend=trend,
            improvement=improvement,
        )

    def analyzed_game_count(self) -> int:
        """Number of distinct games that have at least one stored move analysis."""
        row = self.database.connection.execute(
            "SELECT COUNT(DISTINCT game_id) FROM move_analyses"
        ).fetchone()
        return int(row[0])

    def quiz_totals(self) -> tuple[int, int]:
        """Return ``(attempts, correct)`` across all stored quiz attempts."""
        row = self.database.connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(correct), 0) FROM quiz_attempts"
        ).fetchone()
        return int(row[0]), int(row[1])

    def quiz_accuracy_history(self) -> tuple[AccuracyPoint, ...]:
        """Daily accuracy derived from real quiz attempts."""
        rows = self.database.connection.execute(
            """
            SELECT DATE(created_at) AS day, AVG(correct) * 100.0 AS accuracy
            FROM quiz_attempts
            GROUP BY DATE(created_at)
            ORDER BY day ASC
            """
        ).fetchall()
        return tuple(
            AccuracyPoint(date=str(row["day"]), accuracy=round(float(row["accuracy"]), 2))
            for row in rows
        )

    def classification_counts(self) -> dict[str, int]:
        """Counts of stored blunders, mistakes and inaccuracies."""
        counts = {"blunder": 0, "mistake": 0, "inaccuracy": 0}
        rows = self.database.connection.execute(
            """
            SELECT classification, COUNT(*) AS amount
            FROM move_analyses
            WHERE classification IN ('blunder', 'mistake', 'inaccuracy')
            GROUP BY classification
            """
        ).fetchall()
        for row in rows:
            key = str(row["classification"])
            if key in counts:
                counts[key] = int(row["amount"])
        return counts

    def activity_streak(self) -> int:
        """Consecutive days (ending today or yesterday) with stored move analysis."""
        rows = self.database.connection.execute(
            "SELECT DISTINCT created_at FROM move_analyses ORDER BY created_at DESC"
        ).fetchall()
        days: set[date] = set()
        for row in rows:
            value = str(row["created_at"] or "")
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            days.add(parsed.astimezone().date())
        if not days:
            return 0
        today = datetime.now().astimezone().date()
        cursor = today if today in days else date.fromordinal(today.toordinal() - 1)
        if cursor not in days:
            return 0
        streak = 0
        while cursor in days:
            streak += 1
            cursor = date.fromordinal(cursor.toordinal() - 1)
        return streak

    def player_rating(self) -> PlayerRating | None:
        """Latest rating for the configured account from imported game metadata.

        Ratings are only reported when the player has configured a Lichess or
        Chess.com account and imported games carry an Elo header for that side.
        """
        names = sorted(SettingsRepository(self.database).main_account_names_lower())
        if not names:
            return None
        placeholders = ", ".join("?" for _ in names)
        rows = self.database.connection.execute(
            f"""
            SELECT LOWER(white) AS white, LOWER(black) AS black,
                   white_elo, black_elo, source_kind
            FROM imported_games
            WHERE (LOWER(white) IN ({placeholders}) OR LOWER(black) IN ({placeholders}))
              AND (white_elo IS NOT NULL OR black_elo IS NOT NULL)
            ORDER BY COALESCE(played_at, 0) DESC, id DESC
            """,
            (*names, *names),
        ).fetchall()
        ratings: list[tuple[int, str]] = []
        for row in rows:
            is_white = str(row["white"] or "") in names
            raw = row["white_elo"] if is_white else row["black_elo"]
            try:
                ratings.append((int(str(raw).strip()), _rating_source(str(row["source_kind"] or ""))))
            except (TypeError, ValueError):
                continue
        if not ratings:
            return None
        rating, source = ratings[0]
        return PlayerRating(rating=rating, source=source, sample=len(ratings))


def _rating_source(source_kind: str) -> str:
    lowered = source_kind.lower()
    if "lichess" in lowered:
        return "Lichess"
    if "chesscom" in lowered or "chess.com" in lowered:
        return "Chess.com"
    return "Imported"


class QuizRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(
        self,
        mode: str,
        difficulty: str,
        source_move_id: int | None,
        position_fen: str,
        best_move: str,
        played_move: str,
        explanation: str,
        *,
        source_kind: str = "mistake",
        source_position_id: int | None = None,
        san: str | None = None,
        player_color: str | None = None,
        source_white: str | None = None,
        source_black: str | None = None,
        source_result: str | None = None,
        engine_data: str | None = None,
        mistake_category: str | None = None,
    ) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO quizzes(
                    mode, difficulty, source_move_id, position_fen,
                    best_move, played_move, san, explanation, source_kind, source_position_id,
                    player_color, source_white, source_black, source_result, engine_data, mistake_category
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mode,
                    difficulty,
                    source_move_id,
                    position_fen,
                    best_move,
                    played_move,
                    san,
                    explanation,
                    source_kind,
                    source_position_id,
                    player_color,
                    source_white,
                    source_black,
                    source_result,
                    engine_data,
                    mistake_category,
                ),
            )
            return int(cursor.lastrowid)

    def get(self, quiz_id: int) -> QuizRecord | None:
        row = self.database.connection.execute("SELECT * FROM quizzes WHERE id = ?", (quiz_id,)).fetchone()
        return QuizRecord(**dict(row)) if row is not None else None

    def source_exists(self, source_move_id: int) -> bool:
        row = self.database.connection.execute(
            "SELECT 1 FROM quizzes WHERE source_move_id = ? LIMIT 1", (source_move_id,)
        ).fetchone()
        return row is not None

    def position_source_exists(self, source_position_id: int) -> bool:
        row = self.database.connection.execute(
            "SELECT 1 FROM quizzes WHERE source_position_id = ? LIMIT 1",
            (source_position_id,),
        ).fetchone()
        return row is not None

    def pending_quizzes(
        self,
        *,
        mode: str | None = None,
        is_main_player: int | None = None,
        limit: int = 50,
    ) -> list[QuizRecord]:
        return self.quizzes_for_scope(
            "main" if is_main_player == 1 else ("opponent" if is_main_player == 0 else "all"),
            mode=mode,
            pending_only=True,
            limit=limit,
        )

    def quizzes_for_scope(
        self,
        scope: str = "all",
        *,
        mode: str | None = None,
        pending_only: bool = True,
        limit: int = 50,
    ) -> list[QuizRecord]:
        """Return quizzes filtered by player ownership scope ('all', 'main', 'opponent')."""
        query = """
            SELECT q.* FROM quizzes q
            LEFT JOIN move_analyses m ON m.id = q.source_move_id
            WHERE 1 = 1
        """
        params: list[object] = []
        if pending_only:
            query += """
              AND NOT EXISTS (
                  SELECT 1 FROM quiz_attempts a WHERE a.quiz_id = q.id AND a.correct = 1
              )
            """
        if mode is not None:
            query += " AND q.mode = ?"
            params.append(mode)
        if scope == "main":
            query += " AND m.is_main_player = 1"
        elif scope == "opponent":
            query += " AND m.id IS NOT NULL AND m.is_main_player = 0"
        query += " ORDER BY q.id DESC LIMIT ?"
        params.append(limit)
        rows = self.database.connection.execute(query, params).fetchall()
        return [QuizRecord(**dict(row)) for row in rows]

    def record_attempt(
        self,
        quiz_id: int,
        attempted_move: str,
        correct: bool,
        score: int,
        *,
        eval_loss: int = 0,
        classification: str | None = None,
        used_hint: bool = False,
    ) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO quiz_attempts(quiz_id, attempted_move, correct, score, eval_loss, classification, used_hint)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (quiz_id, attempted_move, int(correct), score, eval_loss, classification, int(used_hint)),
            )
            return int(cursor.lastrowid)

    def update_attempt_review(self, attempt_id: int, eval_loss: int, classification: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                UPDATE quiz_attempts
                SET eval_loss = ?, classification = ?
                WHERE id = ?
                """,
                (eval_loss, classification, attempt_id),
            )

    def history(self, limit: int = 100) -> list[QuizAttemptRecord]:
        rows = self.database.connection.execute(
            "SELECT * FROM quiz_attempts ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            QuizAttemptRecord(
                id=row["id"],
                quiz_id=row["quiz_id"],
                attempted_move=row["attempted_move"],
                correct=bool(row["correct"]),
                score=row["score"],
                created_at=row["created_at"],
                eval_loss=int(row["eval_loss"] or 0),
                classification=row["classification"],
                used_hint=bool(row["used_hint"]),
            )
            for row in rows
        ]

    def recurring_quiz_mistakes(self, min_attempts: int = 1) -> list[CategoryAttemptStats]:
        rows = self.database.connection.execute(
            """
            SELECT COALESCE(q.mistake_category, m.mistake_category, 'uncategorized') AS category,
                   COUNT(*) AS attempts,
                   SUM(CASE WHEN a.correct = 0 THEN 1 ELSE 0 END) AS mistakes,
                   SUM(CASE WHEN a.correct = 1 THEN 1 ELSE 0 END) AS correct
            FROM quiz_attempts a
            JOIN quizzes q ON q.id = a.quiz_id
            LEFT JOIN move_analyses m ON m.id = q.source_move_id
            GROUP BY COALESCE(q.mistake_category, m.mistake_category, 'uncategorized')
            HAVING COUNT(*) >= ?
            ORDER BY mistakes DESC, attempts DESC, category ASC
            """,
            (min_attempts,),
        ).fetchall()
        results: list[CategoryAttemptStats] = []
        for row in rows:
            attempts = int(row["attempts"])
            correct = int(row["correct"] or 0)
            mistakes = int(row["mistakes"] or 0)
            accuracy = round(correct * 100.0 / attempts, 1) if attempts else 0.0
            results.append(
                CategoryAttemptStats(
                    category=str(row["category"]),
                    attempts=attempts,
                    mistakes=mistakes,
                    correct=correct,
                    accuracy=accuracy,
                )
            )
        return results


class SettingsRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def set(self, key: str, value: object) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO settings(key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """,
                (key, json.dumps(value)),
            )

    def get(self, key: str, default: object = None) -> object:
        row = self.database.connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row is not None else default

    def get_int(self, key: str, default: int = 0) -> int:
        value = self.get(key, default)
        return int(value)

    def main_accounts(self) -> tuple[str, str]:
        lichess = str(self.get("player.lichess_username", "") or "").strip()
        chesscom = str(self.get("player.chesscom_username", "") or "").strip()
        return lichess, chesscom

    def main_account_names_lower(self) -> set[str]:
        lichess, chesscom = self.main_accounts()
        return {name.lower() for name in (lichess, chesscom) if name}


class ExplanationCache:
    def __init__(self, database: Database) -> None:
        self.database = database

    def set(self, cache_key: str, provider: str, model: str, response: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO explanation_cache(cache_key, provider, model, response, created_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(cache_key) DO UPDATE SET
                    provider = excluded.provider,
                    model = excluded.model,
                    response = excluded.response,
                    created_at = CURRENT_TIMESTAMP
                """,
                (cache_key, provider, model, response),
            )

    def get(self, cache_key: str) -> str | None:
        row = self.database.connection.execute(
            "SELECT response FROM explanation_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        return row["response"] if row is not None else None
