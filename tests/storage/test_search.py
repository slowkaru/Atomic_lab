from __future__ import annotations

import chess

from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, MoveRepository


def test_move_search_filters_classification_and_category() -> None:
    with Database(":memory:") as database:
        database.migrate()
        game_id = GameRepository(database).create("W", "B", "*", chess.STARTING_FEN, "", "test")
        repository = MoveRepository(database)
        for ply, classification, category in (
            (1, "mistake", "king_explosion_risk"),
            (2, "blunder", "bad_capture"),
            (3, "best", None),
        ):
            repository.add(
                game_id,
                ply,
                chess.STARTING_FEN,
                "e2e4",
                "e4",
                "e2e4",
                20,
                10,
                10,
                [],
                "explanation",
                classification,
                category,
            )

        mistakes = repository.search(classification="mistake")
        category = repository.search(category="bad_capture")

    assert len(mistakes) == 1
    assert mistakes[0].ply == 1
    assert len(category) == 1
    assert category[0].ply == 2
