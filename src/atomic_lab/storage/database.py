from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path


SCHEMA_VERSION = 6


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.connection = sqlite3.connect(str(path), check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            self.connection.execute("PRAGMA journal_mode = WAL")

    def migrate(self) -> None:
        current = self.schema_version()
        if current > SCHEMA_VERSION:
            raise RuntimeError(f"Database schema {current} is newer than supported {SCHEMA_VERSION}")
        with self.transaction():
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS games (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    white TEXT NOT NULL,
                    black TEXT NOT NULL,
                    result TEXT NOT NULL,
                    initial_fen TEXT NOT NULL,
                    pgn TEXT NOT NULL,
                    variant TEXT NOT NULL DEFAULT 'Atomic',
                    source TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS move_analyses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                    ply INTEGER NOT NULL,
                    position_fen TEXT NOT NULL,
                    move_uci TEXT NOT NULL,
                    san TEXT NOT NULL,
                    best_move TEXT NOT NULL,
                    eval_before INTEGER NOT NULL,
                    eval_after INTEGER NOT NULL,
                    eval_loss INTEGER NOT NULL,
                    variations_json TEXT NOT NULL,
                    explanation TEXT NOT NULL,
                    classification TEXT NOT NULL,
                    mistake_category TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(game_id, ply)
                );

                CREATE TABLE IF NOT EXISTS quizzes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    mode TEXT NOT NULL,
                    difficulty TEXT NOT NULL,
                    source_move_id INTEGER REFERENCES move_analyses(id) ON DELETE SET NULL,
                    position_fen TEXT NOT NULL,
                    best_move TEXT NOT NULL,
                    played_move TEXT NOT NULL,
                    explanation TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS quiz_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
                    attempted_move TEXT NOT NULL,
                    correct INTEGER NOT NULL,
                    score INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS explanation_cache (
                    cache_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    response TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_move_analyses_game
                    ON move_analyses(game_id, ply);
                CREATE INDEX IF NOT EXISTS idx_move_analyses_classification
                    ON move_analyses(classification);
                CREATE INDEX IF NOT EXISTS idx_move_analyses_category
                    ON move_analyses(mistake_category);
                CREATE INDEX IF NOT EXISTS idx_quiz_attempts_quiz
                    ON quiz_attempts(quiz_id);
                """
            )
            if current < 2:
                self._migrate_v2()
            if current < 3:
                self._migrate_v3()
            if current < 4:
                self._migrate_v4()
            if current < 5:
                self._migrate_v5()
            if current < 6:
                self._migrate_v6()
            self.connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _migrate_v2(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS import_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_kind TEXT NOT NULL,
                source_name TEXT NOT NULL,
                status TEXT NOT NULL,
                total_games INTEGER NOT NULL DEFAULT 0,
                processed_games INTEGER NOT NULL DEFAULT 0,
                imported_games INTEGER NOT NULL DEFAULT 0,
                skipped_games INTEGER NOT NULL DEFAULT 0,
                positions_added INTEGER NOT NULL DEFAULT 0,
                checkpoint TEXT,
                error TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS imported_games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL REFERENCES import_jobs(id) ON DELETE CASCADE,
                source_kind TEXT NOT NULL,
                source_game_id TEXT,
                white TEXT,
                black TEXT,
                result TEXT NOT NULL,
                variant TEXT NOT NULL,
                played_at INTEGER,
                pgn_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS imported_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_id INTEGER NOT NULL REFERENCES imported_games(id) ON DELETE CASCADE,
                ply INTEGER NOT NULL,
                fen TEXT NOT NULL UNIQUE,
                played_move TEXT NOT NULL,
                result TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_imported_positions_game
                ON imported_positions(game_id, ply);
            CREATE INDEX IF NOT EXISTS idx_import_jobs_status
                ON import_jobs(status, id);
            """
        )
        quiz_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(quizzes)").fetchall()
        }
        if "source_kind" not in quiz_columns:
            self.connection.execute(
                "ALTER TABLE quizzes ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'mistake'"
            )
        if "source_position_id" not in quiz_columns:
            self.connection.execute(
                """
                ALTER TABLE quizzes
                ADD COLUMN source_position_id INTEGER REFERENCES imported_positions(id) ON DELETE SET NULL
                """
            )
        self.connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_quizzes_source_position
            ON quizzes(source_position_id)
            WHERE source_position_id IS NOT NULL
            """
        )

    def _migrate_v3(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS game_players (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                color TEXT NOT NULL,
                username TEXT NOT NULL,
                UNIQUE(game_id, color)
            );
            CREATE INDEX IF NOT EXISTS idx_game_players_game ON game_players(game_id, color);
            """
        )
        quiz_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(quizzes)").fetchall()}
        if "player_color" not in quiz_columns:
            self.connection.execute(
                "ALTER TABLE quizzes ADD COLUMN player_color TEXT"
            )
        if "source_white" not in quiz_columns:
            self.connection.execute(
                "ALTER TABLE quizzes ADD COLUMN source_white TEXT"
            )
        if "source_black" not in quiz_columns:
            self.connection.execute(
                "ALTER TABLE quizzes ADD COLUMN source_black TEXT"
            )
        if "source_result" not in quiz_columns:
            self.connection.execute(
                "ALTER TABLE quizzes ADD COLUMN source_result TEXT"
            )
        if "san" not in quiz_columns:
            self.connection.execute(
                "ALTER TABLE quizzes ADD COLUMN san TEXT"
            )
        if "engine_data" not in quiz_columns:
            self.connection.execute(
                "ALTER TABLE quizzes ADD COLUMN engine_data TEXT"
            )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_quizzes_player_color
            ON quizzes(player_color)
            """
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_quizzes_source_kind_player
            ON quizzes(source_kind, player_color)
            """
        )

    def _migrate_v4(self) -> None:
        imported_cols = {
            row[1] for row in self.connection.execute("PRAGMA table_info(imported_games)").fetchall()
        }
        if "pgn" not in imported_cols:
            self.connection.execute("ALTER TABLE imported_games ADD COLUMN pgn TEXT")
        if "analyzed_game_id" not in imported_cols:
            self.connection.execute(
                """
                ALTER TABLE imported_games
                ADD COLUMN analyzed_game_id INTEGER REFERENCES games(id) ON DELETE SET NULL
                """
            )
        quiz_cols = {
            row[1] for row in self.connection.execute("PRAGMA table_info(quizzes)").fetchall()
        }
        if "mistake_category" not in quiz_cols:
            self.connection.execute("ALTER TABLE quizzes ADD COLUMN mistake_category TEXT")
        attempt_cols = {
            row[1] for row in self.connection.execute("PRAGMA table_info(quiz_attempts)").fetchall()
        }
        if "eval_loss" not in attempt_cols:
            self.connection.execute(
                "ALTER TABLE quiz_attempts ADD COLUMN eval_loss INTEGER NOT NULL DEFAULT 0"
            )
        if "classification" not in attempt_cols:
            self.connection.execute("ALTER TABLE quiz_attempts ADD COLUMN classification TEXT")
        if "used_hint" not in attempt_cols:
            self.connection.execute(
                "ALTER TABLE quiz_attempts ADD COLUMN used_hint INTEGER NOT NULL DEFAULT 0"
            )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_imported_games_players
            ON imported_games(white, black)
            """
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_quizzes_category
            ON quizzes(mistake_category)
            """
        )

    def _migrate_v5(self) -> None:
        imp_cols = {
            row[1] for row in self.connection.execute("PRAGMA table_info(imported_games)").fetchall()
        }
        for col in ("white_elo", "black_elo", "time_control", "site", "date_played"):
            if col not in imp_cols:
                self.connection.execute(f"ALTER TABLE imported_games ADD COLUMN {col} TEXT")

    def _migrate_v6(self) -> None:
        move_cols = {
            row[1] for row in self.connection.execute("PRAGMA table_info(move_analyses)").fetchall()
        }
        if "player_username" not in move_cols:
            self.connection.execute("ALTER TABLE move_analyses ADD COLUMN player_username TEXT")
        if "account_source" not in move_cols:
            self.connection.execute("ALTER TABLE move_analyses ADD COLUMN account_source TEXT")
        if "is_main_player" not in move_cols:
            self.connection.execute(
                "ALTER TABLE move_analyses ADD COLUMN is_main_player INTEGER NOT NULL DEFAULT 0"
            )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_move_analyses_player_scope
            ON move_analyses(is_main_player, player_username)
            """
        )

    def clear_mistakes_data(self) -> None:
        with self.transaction() as connection:
            connection.execute("DELETE FROM quiz_attempts")
            connection.execute("DELETE FROM quizzes")
            connection.execute("DELETE FROM move_analyses")
            connection.execute("UPDATE imported_games SET analyzed_game_id = NULL")
            connection.execute("DELETE FROM games")

    def clear_all_data(self) -> None:
        with self.transaction() as connection:
            connection.execute("DELETE FROM quiz_attempts")
            connection.execute("DELETE FROM quizzes")
            connection.execute("DELETE FROM move_analyses")
            connection.execute("DELETE FROM imported_positions")
            connection.execute("DELETE FROM imported_games")
            connection.execute("DELETE FROM import_jobs")
            connection.execute("DELETE FROM games")
            connection.execute("DELETE FROM explanation_cache")

    def schema_version(self) -> int:
        return int(self.connection.execute("PRAGMA user_version").fetchone()[0])

    @contextmanager
    def transaction(self):
        with self._lock:
            try:
                yield self.connection
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            self.connection.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()
