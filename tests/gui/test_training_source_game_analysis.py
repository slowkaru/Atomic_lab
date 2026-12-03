"""Preserve full game context when analysing quiz games.

When a Training quiz was generated from an imported / previously played game,
Analyze Game must open the *complete original PGN* in the Analysis tab,
positioned at the puzzle move, instead of reconstructing the game from the
puzzle FEN. Manually created quizzes keep the position-only behaviour.
"""

from __future__ import annotations

import chess

from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.training_page import TrainingPage
from atomic_lab.review.pgn import parse_pgn
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    GameRepository,
    MoveRepository,
    QuizRepository,
)


_SOURCE_PGN = """[Event "Rated Atomic game"]
[Site "https://lichess.org/AbCdEfGh"]
[Date "2026.11.30"]
[White "slowkiru"]
[Black "opponent123"]
[Result "1-0"]
[WhiteElo "2100"]
[BlackElo "1980"]
[TimeControl "180+0"]
[Variant "Atomic"]

1. Nf3 f6 2. e4 e6 3. Nc3 d5 1-0
"""

# The move the quiz was generated from; the puzzle position is the position
# just *before* it.
_SOURCE_PLY = 3
_SOURCE_MAINLINE_SAN = ["Nf3", "f6", "e4", "e6", "Nc3", "d5"]


def _position_fen_before(pgn: str, ply: int) -> str:
    session = parse_pgn(pgn).session
    session.go_to_ply(ply - 1)
    return session.fen()


def _add_mistake(database: Database, game_id: int, position_fen: str, ply: int = 1) -> int:
    return MoveRepository(database).add(
        game_id=game_id,
        ply=ply,
        position_fen=position_fen,
        move_uci="d2d4",
        san="d4",
        best_move="e2e4",
        eval_before=30,
        eval_after=-120,
        eval_loss=150,
        variations=[{"multipv": 1, "score_white_cp": 30, "pv": ["e2e4", "e7e5"]}],
        explanation="Engine facts: e2e4 is strongest.",
        classification="mistake",
        category="opening_development",
    )


def _seed_source_quiz(
    database: Database, *, pgn: str = _SOURCE_PGN, ply: int = _SOURCE_PLY
) -> tuple[int, int, int, str]:
    """Create a game + analysed source move + quiz linked to that game."""
    games = GameRepository(database)
    quizzes = QuizRepository(database)

    game_id = games.create(
        "slowkiru", "opponent123", "1-0", chess.STARTING_FEN, pgn, "lichess_import"
    )
    position_fen = _position_fen_before(pgn, ply)
    move_id = MoveRepository(database).add(
        game_id=game_id,
        ply=ply,
        position_fen=position_fen,
        move_uci="e2e4",
        san="e4",
        best_move="d2d4",
        eval_before=20,
        eval_after=-160,
        eval_loss=180,
        variations=[{"multipv": 1, "score_white_cp": 20, "pv": ["d2d4", "d7d5"]}],
        explanation="Engine facts: d2d4 is strongest.",
        classification="mistake",
        category="opening_development",
    )
    quiz_id = quizzes.create(
        mode="mistake",
        difficulty="easy",
        source_move_id=move_id,
        position_fen=position_fen,
        best_move="d2d4",
        played_move="e2e4",
        san="e4",
        explanation="Engine facts: d2d4 is strongest.",
        source_kind="lichess",
        source_white="slowkiru",
        source_black="opponent123",
        source_result="1-0",
    )
    return game_id, move_id, quiz_id, position_fen


def _open_source_quiz(qtbot, database: Database, quiz_id: int) -> MainWindow:
    window = MainWindow(database, engine_path=None)
    qtbot.addWidget(window)
    window.training_page.load_quiz(QuizRepository(database).get(quiz_id))
    window.training_page.open_analysis_button.click()
    return window


# -- Source-game quizzes ----------------------------------------------------


def test_source_quiz_emits_the_complete_original_pgn(qtbot, tmp_path) -> None:
    with Database(tmp_path / "source-pgn.db") as database:
        database.migrate()
        _game_id, _move_id, quiz_id, _fen = _seed_source_quiz(database)

        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.load_quiz(QuizRepository(database).get(quiz_id))

        with qtbot.waitSignal(page.open_source_game_in_analysis, timeout=1000) as blocker:
            page.open_analysis_button.click()

        pgn_text, ply, _orientation = blocker.args
        assert pgn_text == _SOURCE_PGN, "the complete original PGN must be forwarded"
        assert ply == _SOURCE_PLY
        page.close()


def test_source_game_starts_from_its_real_starting_position(qtbot, tmp_path) -> None:
    with Database(tmp_path / "start.db") as database:
        database.migrate()
        _game_id, _move_id, quiz_id, _fen = _seed_source_quiz(database)
        window = _open_source_quiz(qtbot, database, quiz_id)

        page = window.analysis_page
        assert page.session.initial_fen == chess.STARTING_FEN
        # The whole game is present, not a 0-ply position rebuilt from the FEN.
        assert page.session.move_count == 6
        assert [record.san for record in page.session.records] == _SOURCE_MAINLINE_SAN
        window.close()


def test_source_analysis_opens_at_the_puzzle_position(qtbot, tmp_path) -> None:
    with Database(tmp_path / "position.db") as database:
        database.migrate()
        _game_id, _move_id, quiz_id, position_fen = _seed_source_quiz(database)
        window = _open_source_quiz(qtbot, database, quiz_id)

        page = window.analysis_page
        assert window.page_stack.currentWidget() is page
        # Board sits on the quiz position (the position before the source move).
        assert page.session.ply == _SOURCE_PLY - 1
        assert page.session.fen() == position_fen
        # ...and the source move itself is highlighted in the move list.
        assert page._highlight_ply == _SOURCE_PLY
        assert page.history.currentRow() == _SOURCE_PLY - 1
        window.close()


def test_source_game_navigation_follows_the_original_mainline(qtbot, tmp_path) -> None:
    with Database(tmp_path / "nav.db") as database:
        database.migrate()
        _game_id, _move_id, quiz_id, _fen = _seed_source_quiz(database)
        window = _open_source_quiz(qtbot, database, quiz_id)

        page = window.analysis_page
        # Backwards and forwards from the puzzle position stay on the mainline.
        page._navigate_mainline(_SOURCE_PLY - 2)
        assert page.session.ply == 1
        page._navigate_mainline(_SOURCE_PLY)
        assert page.session.ply == 3
        page._navigate_mainline(0)
        assert page.session.ply == 0
        page._navigate_mainline(6)
        assert page.session.ply == 6
        assert [record.san for record in page.session.records] == _SOURCE_MAINLINE_SAN
        window.close()


# -- Manually generated quizzes ---------------------------------------------


def test_manual_quiz_opens_only_its_current_position(qtbot, tmp_path) -> None:
    with Database(tmp_path / "manual.db") as database:
        database.migrate()
        fen = _position_fen_before(_SOURCE_PGN, _SOURCE_PLY)
        quiz_id = QuizRepository(database).create(
            mode="manual",
            difficulty="easy",
            source_move_id=None,
            position_fen=fen,
            best_move="d2d4",
            played_move="",
            explanation="Hand-made puzzle.",
            source_kind="manual",
        )
        window = _open_source_quiz(qtbot, database, quiz_id)

        page = window.analysis_page
        assert page.session.fen() == fen
        # No original game is invented: the position is a lone root with no history.
        assert page.session.move_count == 0
        assert page.session.initial_fen == fen
        assert page._highlight_ply is None
        assert page.pgn_edit.toPlainText() == ""
        window.close()


# -- Data integrity ---------------------------------------------------------


def test_missing_source_pgn_falls_back_without_crashing(qtbot, tmp_path) -> None:
    with Database(tmp_path / "missing.db") as database:
        database.migrate()
        games = GameRepository(database)
        quizzes = QuizRepository(database)

        # (a) source game exists but its PGN was never stored.
        empty_game = games.create("Alice", "Bob", "*", chess.STARTING_FEN, "", "review")
        empty_move = _add_mistake(database, empty_game, chess.STARTING_FEN)
        empty_quiz = quizzes.create(
            mode="mistake", difficulty="easy", source_move_id=empty_move,
            position_fen=chess.STARTING_FEN, best_move="e2e4", played_move="d2d4",
            explanation="x", source_kind="mistake",
        )

        # (b) source game exists but its stored PGN is not a usable Atomic game.
        broken_pgn = '[Event "x"]\n[Variant "Standard"]\n\n1. e4 e5 *\n'
        broken_game = games.create("Alice", "Bob", "*", chess.STARTING_FEN, broken_pgn, "review")
        broken_move = _add_mistake(database, broken_game, chess.STARTING_FEN)
        broken_quiz = quizzes.create(
            mode="mistake", difficulty="easy", source_move_id=broken_move,
            position_fen=chess.STARTING_FEN, best_move="e2e4", played_move="d2d4",
            explanation="x", source_kind="mistake",
        )

        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        for quiz_id in (empty_quiz, broken_quiz):
            window.training_page.load_quiz(QuizRepository(database).get(quiz_id))
            with qtbot.waitSignal(window.training_page.open_in_analysis, timeout=1000) as blocker:
                window.training_page.open_analysis_button.click()
            assert blocker.args[0] == chess.STARTING_FEN

        # The application survived and Analysis still holds a valid position.
        assert window.analysis_page.session.fen() == chess.STARTING_FEN
        window.close()


def test_opening_the_source_game_never_modifies_original_data(qtbot, tmp_path) -> None:
    with Database(tmp_path / "integrity.db") as database:
        database.migrate()
        game_id, _move_id, quiz_id, position_fen = _seed_source_quiz(database)
        window = _open_source_quiz(qtbot, database, quiz_id)

        page = window.analysis_page
        # A user branches off and navigates the whole opened game.
        page._navigate_mainline(0)
        page._new_variation()
        page._play_move("d2d4")
        page._navigate_mainline(6)
        page._navigate_mainline(_SOURCE_PLY - 1)

        # The user's analysis variation survives navigation.
        assert page.variation_tree.has_variations() is True
        assert page.variation_tree.variations()[0].records[0].move_uci == "d2d4"

        # The stored original game and the quiz's saved position are unchanged.
        assert GameRepository(database).get(game_id).pgn == _SOURCE_PGN
        assert QuizRepository(database).get(quiz_id).position_fen == position_fen
        window.close()
