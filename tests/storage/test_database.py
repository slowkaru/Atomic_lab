from __future__ import annotations

import json
from pathlib import Path

import pytest

from atomic_lab.storage.database import SCHEMA_VERSION, Database
from atomic_lab.storage.repositories import (
    ExplanationCache,
    GameRepository,
    MoveRepository,
    QuizRepository,
    SettingsRepository,
    StatisticsRepository,
)


def open_database(path: Path) -> Database:
    database = Database(path)
    database.migrate()
    return database


def test_database_migrates_and_creates_schema(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")

    tables = {
        row[0]
        for row in database.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }

    assert {"games", "move_analyses", "quizzes", "quiz_attempts", "settings", "explanation_cache"} <= tables
    assert database.schema_version() == SCHEMA_VERSION
    database.close()


def test_recent_mistake_join_uses_imported_game_index(tmp_path: Path) -> None:
    database = open_database(tmp_path / "home-query-index.db")
    plan = database.connection.execute(
        """
        EXPLAIN QUERY PLAN
        SELECT m.id, ig.white
        FROM move_analyses AS m
        JOIN games AS g ON g.id = m.game_id
        LEFT JOIN imported_games AS ig ON ig.analyzed_game_id = g.id
        WHERE m.classification IN ('blunder', 'mistake', 'inaccuracy')
        ORDER BY m.id DESC
        LIMIT 3
        """
    ).fetchall()
    details = [row[3] for row in plan]

    assert any("USING INDEX idx_imported_games_analyzed_game_id" in item for item in details)
    assert not any("SCAN ig" in item for item in details)
    assert database.schema_version() == SCHEMA_VERSION
    database.close()


def test_game_and_move_analysis_round_trip(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    games = GameRepository(database)
    moves = MoveRepository(database)
    game_id = games.create(
        white="Player",
        black="Opponent",
        result="*",
        initial_fen="start",
        pgn="1. e4 e5 *",
        source="manual",
    )
    variations = [{"multipv": 1, "score": 20, "pv": ["e2e4", "e7e5"]}]
    move_id = moves.add(
        game_id=game_id,
        ply=1,
        position_fen="before",
        move_uci="e2e4",
        san="e4",
        best_move="e2e4",
        eval_before=20,
        eval_after=15,
        eval_loss=0,
        variations=variations,
        explanation="Engine-supported opening move.",
        classification="best",
        category="opening",
    )

    game = games.get(game_id)
    saved = moves.for_game(game_id)

    assert game is not None
    assert game.white == "Player"
    assert game.pgn == "1. e4 e5 *"
    assert len(saved) == 1
    assert saved[0].id == move_id
    assert saved[0].best_move == "e2e4"
    assert json.loads(saved[0].variations_json) == variations
    assert saved[0].explanation == "Engine-supported opening move."
    database.close()


def test_game_pgn_can_be_updated_and_game_deleted(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    games = GameRepository(database)
    game_id = games.create("A", "B", "*", "start", "1. e4 *", "live")

    games.update_pgn(game_id, "1. e4 e5 *")
    updated = games.get(game_id)
    games.delete(game_id)

    assert updated is not None
    assert updated.pgn == "1. e4 e5 *"
    assert games.get(game_id) is None
    database.close()


def test_statistics_use_normalized_eval_loss_and_categories(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    games = GameRepository(database)
    moves = MoveRepository(database)
    game_id = games.create("A", "B", "*", "start", "", "review")
    rows = [
        (0, "best", "opening"),
        (20, "good", "opening"),
        (60, "inaccuracy", "calculation"),
        (120, "mistake", "king_safety"),
        (260, "blunder", "explosion_threat"),
    ]
    for ply, (loss, classification, category) in enumerate(rows, start=1):
        moves.add(
            game_id=game_id,
            ply=ply,
            position_fen=f"fen-{ply}",
            move_uci="a2a3",
            san="a3",
            best_move="b2b3",
            eval_before=300,
            eval_after=300 - loss,
            eval_loss=loss,
            variations=[],
            explanation="",
            classification=classification,
            category=category,
        )

    stats = StatisticsRepository(database).summary()

    assert stats.total_games == 1
    assert stats.total_moves == 5
    assert stats.mistakes == 1
    assert stats.blunders == 1
    assert 0 <= stats.average_accuracy <= 100
    assert stats.category_counts["king_safety"] == 1
    assert stats.category_counts["explosion_threat"] == 1
    assert stats.accuracy_trend
    database.close()


def test_recurring_mistakes_are_prioritized(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    games = GameRepository(database)
    moves = MoveRepository(database)
    game_id = games.create("A", "B", "*", "start", "", "review")
    for ply, category in enumerate(("king_safety", "king_safety", "calculation"), start=1):
        moves.add(
            game_id=game_id,
            ply=ply,
            position_fen=f"fen-{ply}",
            move_uci="a2a3",
            san="a3",
            best_move="b2b3",
            eval_before=200,
            eval_after=50,
            eval_loss=150,
            variations=[],
            explanation="",
            classification="mistake",
            category=category,
        )

    recurring = moves.recurring_categories(min_count=2)

    assert recurring[0].category == "king_safety"
    assert recurring[0].count == 2
    database.close()


def test_quiz_and_attempt_history_are_persistent(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    quizzes = QuizRepository(database)
    quiz_id = quizzes.create(
        mode="daily",
        difficulty="medium",
        source_move_id=None,
        position_fen="fen",
        best_move="e2e4",
        played_move="d2d4",
        explanation="Prefer the engine line.",
    )
    attempt_id = quizzes.record_attempt(
        quiz_id=quiz_id,
        attempted_move="e2e4",
        correct=True,
        score=100,
    )

    quiz = quizzes.get(quiz_id)
    history = quizzes.history()

    assert quiz is not None
    assert quiz.best_move == "e2e4"
    assert history[0].id == attempt_id
    assert history[0].correct is True
    assert history[0].score == 100
    database.close()


def test_settings_and_explanation_cache_round_trip(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    settings = SettingsRepository(database)
    cache = ExplanationCache(database)

    settings.set("engine.depth", 14)
    cache.set("abc123", "gemini", "model-x", "Grounded explanation")

    assert settings.get_int("engine.depth") == 14
    assert cache.get("abc123") == "Grounded explanation"
    assert cache.get("missing") is None
    database.close()


def test_account_linked_mistake_classification_and_clear(tmp_path: Path) -> None:
    database = open_database(tmp_path / "accounts.db")
    settings = SettingsRepository(database)
    settings.set("player.lichess_username", "Kero")
    settings.set("player.chesscom_username", "Kero")
    games = GameRepository(database)
    moves = MoveRepository(database)

    g_id = games.create(
        white="kero",
        black="OpponentX",
        result="1-0",
        initial_fen="start",
        pgn='[Site "www.chess.com/variants/atomic/game/1"]\n1. e4 e5 1-0',
        source="review",
    )
    moves.add(g_id, 1, "f1", "e2e4", "e4", "e2e4", 20, 20, 0, [], "", "best", None)
    moves.add(g_id, 2, "f2", "e7e5", "e5", "d7d5", -20, -200, 180, [], "", "blunder", "king_explosion_risk")

    mine = moves.search(is_main_player=1)
    others = moves.search(is_main_player=0)
    assert len(mine) == 1
    assert mine[0].player_username == "kero"
    assert mine[0].account_source == "chesscom"
    assert len(others) == 1
    assert others[0].player_username == "OpponentX"

    # Reclassify when account changes to OpponentX
    moves.reclassify_player_accounts("OpponentX", "")
    assert len(moves.search(is_main_player=1)) == 1
    assert moves.search(is_main_player=1)[0].player_username == "OpponentX"

    database.clear_mistakes_data()
    assert moves.search() == []
    assert games.count() == 0
    database.close()
