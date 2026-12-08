from __future__ import annotations

import chess
import pytest

from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    GameRepository,
    MoveRepository,
    QuizRepository,
)


def _seed(database: Database) -> tuple[int, int]:
    game_id = GameRepository(database).create(
        "White P", "Black P", "*", chess.STARTING_FEN, "1. e4 e5", "manual"
    )
    move_id = MoveRepository(database).add(
        game_id,
        1,
        chess.STARTING_FEN,
        "d2d4",
        "d4",
        "e2e4",
        20,
        -100,
        120,
        [],
        "Engine facts",
        "mistake",
        "king_explosion_risk",
    )
    return game_id, move_id


def _fk_ok(database: Database) -> bool:
    return database.connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_update_annotations_persists_editable_fields() -> None:
    with Database(":memory:") as database:
        database.migrate()
        _, move_id = _seed(database)
        repository = MoveRepository(database)

        changed = repository.update_annotations(
            move_id, classification="blunder", mistake_category="hanging_piece", explanation="new text"
        )
        record = repository.get(move_id)

    assert changed is True
    assert record is not None
    assert record.classification == "blunder"
    assert record.mistake_category == "hanging_piece"
    assert record.explanation == "new text"


def test_update_annotations_can_clear_category() -> None:
    with Database(":memory:") as database:
        database.migrate()
        _, move_id = _seed(database)
        repository = MoveRepository(database)

        repository.update_annotations(move_id, mistake_category="")
        record = repository.get(move_id)

    assert record is not None
    assert record.mistake_category is None


def test_update_annotations_rejects_unknown_classification_without_writing() -> None:
    with Database(":memory:") as database:
        database.migrate()
        _, move_id = _seed(database)
        repository = MoveRepository(database)

        with pytest.raises(ValueError):
            repository.update_annotations(move_id, classification="brilliant")
        record = repository.get(move_id)

    assert record is not None
    assert record.classification == "mistake"  # unchanged


def test_delete_move_removes_record_and_keeps_database_valid() -> None:
    with Database(":memory:") as database:
        database.migrate()
        game_id, move_id = _seed(database)
        # A quiz derived from this mistake must not block the delete.
        quiz_id = QuizRepository(database).create(
            "mistakes", "normal", move_id, chess.STARTING_FEN, "e2e4", "d2d4", "why", san="d4"
        )
        removed = MoveRepository(database).delete(move_id)
        quiz = QuizRepository(database).get(quiz_id)
        remaining = MoveRepository(database).for_game(game_id)
        fk_ok = _fk_ok(database)

    assert removed is True
    assert remaining == []
    assert quiz is not None
    assert quiz.source_move_id is None  # FK set to NULL, no dangling reference
    assert fk_ok is True


def test_game_update_validates_result() -> None:
    with Database(":memory:") as database:
        database.migrate()
        game_id, _ = _seed(database)
        repository = GameRepository(database)

        with pytest.raises(ValueError):
            repository.update(game_id, result="2-0")
        assert repository.get(game_id).result == "*"


def test_game_update_persists_metadata_and_pgn_atomically() -> None:
    with Database(":memory:") as database:
        database.migrate()
        game_id, _ = _seed(database)
        repository = GameRepository(database)

        changed = repository.update(
            game_id, white="Alice", black="Bob", result="1-0", pgn="[Result \"1-0\"]\n\n1. e4 e5 1-0"
        )
        game = repository.get(game_id)

    assert changed is True
    assert game is not None
    assert game.white == "Alice"
    assert game.black == "Bob"
    assert game.result == "1-0"
    assert "1-0" in game.pgn


def test_game_delete_cascades_moves_and_keeps_statistics_consistent() -> None:
    from atomic_lab.storage.repositories import StatisticsRepository

    with Database(":memory:") as database:
        database.migrate()
        game_id, _ = _seed(database)
        before_games = StatisticsRepository(database).summary().total_moves

        GameRepository(database).delete(game_id)
        after = StatisticsRepository(database).summary()
        fk_ok = _fk_ok(database)

    assert before_games == 1
    assert after.total_moves == 0
    assert after.total_games == 0
    assert fk_ok is True


def test_move_text_search_matches_player_move_and_fen() -> None:
    with Database(":memory:") as database:
        database.migrate()
        _seed(database)
        repository = MoveRepository(database)

        assert len(repository.search(text="d2d4")) == 1
        assert len(repository.search(text="white p")) == 1
        assert len(repository.search(text=chess.STARTING_FEN.split(" ")[0])) == 1
        assert repository.search(text="nonexistent-token") == []
