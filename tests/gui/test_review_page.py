from __future__ import annotations

from pathlib import Path

import chess
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import board_from_fen
from atomic_lab.gui.eval_graph import EvalPoint, EvaluationGraphWidget
from atomic_lab.gui.review_page import ReviewPage
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, MoveRepository


def _create_reviewed_game(database: Database):
    session = GameSession()
    r1 = session.play("g1f3")
    r2 = session.play("e7e5")
    r3 = session.play("f3e5")
    pgn = export_session(session, white="Alice", black="Bob", result="1-0")
    games = GameRepository(database)
    moves = MoveRepository(database)
    game_id = games.create("Alice", "Bob", "1-0", session.initial_fen, pgn, "review")
    moves.add(
        game_id=game_id,
        ply=1,
        position_fen=r1.before_fen,
        move_uci=r1.move_uci,
        san=r1.san,
        best_move="g1f3",
        eval_before=30,
        eval_after=30,
        eval_loss=0,
        variations=[{"multipv": 1, "score_white_cp": 30, "pv": ["g1f3", "e7e5"]}],
        explanation="Best opening move.",
        classification="best",
        category=None,
    )
    moves.add(
        game_id=game_id,
        ply=2,
        position_fen=r2.before_fen,
        move_uci=r2.move_uci,
        san=r2.san,
        best_move="d7d5",
        eval_before=-20,
        eval_after=-220,
        eval_loss=200,
        variations=[{"multipv": 1, "score_white_cp": 20, "pv": ["d7d5", "d2d4"]}],
        explanation="Blunder allowing f3e5.",
        classification="blunder",
        category="king_explosion_risk",
    )
    moves.add(
        game_id=game_id,
        ply=3,
        position_fen=r3.before_fen,
        move_uci=r3.move_uci,
        san=r3.san,
        best_move="f3e5",
        eval_before=220,
        eval_after=240,
        eval_loss=0,
        variations=[{"multipv": 1, "score_white_cp": 220, "pv": ["f3e5"]}],
        explanation="Winning capture.",
        classification="best",
        category=None,
    )
    return games.get(game_id), moves.for_game(game_id)


def test_eval_graph_click_emits_selected_ply(qtbot) -> None:
    graph = EvaluationGraphWidget()
    qtbot.addWidget(graph)
    graph.resize(400, 140)
    graph.set_points(
        [
            EvalPoint(0, 0, "good", "Start"),
            EvalPoint(1, 35, "best", "Nf3"),
            EvalPoint(2, 240, "blunder", "e5"),
        ]
    )

    with qtbot.waitSignal(graph.ply_selected, timeout=1000) as blocker:
        QTest.mouseClick(graph, Qt.LeftButton, pos=QPoint(390, 70))

    assert blocker.args == [2]


def test_review_page_timeline_graph_arrows_and_practice_flow(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "review_page.db") as database:
        database.migrate()
        game, records = _create_reviewed_game(database)
        page = ReviewPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page.refresh_saved_games()
        page.load_game_analysis(game, records)

        assert page.table.rowCount() == 3
        assert len(page.eval_graph.points) == 4
        assert "Alice" in page.summary_label.text()
        assert "Bob" in page.summary_label.text()

        # Select ply 2 (Black's blunder e7e5)
        page._show_move(1, 0)
        assert page._current_ply == 2
        assert page.eval_graph.current_ply == 2
        # Viewing after ply 2 shows next move's best reply (f3e5), which is legal on board at ply 2
        assert page.board.best_move == "f3e5"
        assert chess.Move.from_uci(page.board.best_move) in page.board.board.legal_moves
        assert page.evaluation_bar.score_cp == 220
        assert "BLUNDER" in page.explanation.toPlainText()
        assert "King Explosion Risk" in page.explanation.toPlainText()
        assert page.variations.count() == 1
        assert page.practice_button.isEnabled() is True

        # Toggle compare mode: shows before-move board (ply 1) with green missed best move & orange played move
        page.compare_button.setChecked(True)
        assert page.board.best_move == "d7d5"
        assert page.board.secondary_move == "e7e5"
        assert chess.Move.from_uci(page.board.best_move) in page.board.board.legal_moves

        # Clicking Practice emits a QuizRecord for the mistake
        with qtbot.waitSignal(page.practice_requested, timeout=1000) as blocker:
            page.practice_button.click()
        quiz = blocker.args[0]
        assert quiz.best_move == "d7d5"
        assert quiz.played_move == "e7e5"
        assert quiz.mistake_category == "king_explosion_risk"


def test_review_graph_uses_position_turn_for_black_to_move_start(
    qtbot, tmp_path: Path
) -> None:
    start = chess.variant.AtomicBoard()
    start.push_uci("e2e4")
    session = GameSession(start)
    first = session.play("e7e5")
    second = session.play("g1f3")
    pgn = export_session(session, white="Alice", black="Bob", result="*")

    with Database(tmp_path / "review_black_to_move_start.db") as database:
        database.migrate()
        game_id = GameRepository(database).create(
            "Alice", "Bob", "*", session.initial_fen, pgn, "review"
        )
        moves = MoveRepository(database)
        moves.add(
            game_id=game_id,
            ply=1,
            position_fen=first.before_fen,
            move_uci=first.move_uci,
            san=first.san,
            best_move=first.move_uci,
            eval_before=250,
            eval_after=-100,
            eval_loss=0,
            variations=[],
            explanation="",
            classification="best",
            category=None,
        )
        moves.add(
            game_id=game_id,
            ply=2,
            position_fen=second.before_fen,
            move_uci=second.move_uci,
            san=second.san,
            best_move=second.move_uci,
            eval_before=300,
            eval_after=150,
            eval_loss=0,
            variations=[],
            explanation="",
            classification="best",
            category=None,
        )
        game = GameRepository(database).get(game_id)
        assert game is not None
        records = moves.for_game(game_id)
        assert board_from_fen(records[0].position_fen).turn == chess.BLACK

        page = ReviewPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page.load_game_analysis(game, records)

        assert [point.eval_white_cp for point in page.eval_graph.points] == [
            -250,
            100,
            150,
        ]
        assert page.evaluation_bar.score_cp == 100
        assert page.eval_graph.current_ply == 1
        page.close()


def test_review_page_loads_chesscom_pgn_with_elo_and_time(qtbot, tmp_path: Path) -> None:
    pgn = """[GameNr "113793474"]
[TimeControl "0+1"]
[Variant "FFA"]
[RuleVariants "Atomic EnPassant Play4Mate"]
[StartFen4 "2PC"]
[White "THEGENERAL1000"]
[WhiteElo "2057"]
[Black "slowkaro"]
[BlackElo "1621"]
[Result "1-0"]

1. Nj4-i6 .. i10-i9
2. h5-h6 .. g10-g8
"""
    with Database(tmp_path / "chesscom_review.db") as database:
        database.migrate()
        page = ReviewPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page.load_pgn(pgn)

        assert page.table.rowCount() == 4
        assert "THEGENERAL1000 (2057)" in page.metadata_label.text()
        assert "slowkaro (1621)" in page.metadata_label.text()
        assert "Time 0+1" in page.metadata_label.text()
        page.close()


def test_review_page_chesscom_uses_engine_analysis_only(qtbot, tmp_path: Path) -> None:
    """Chess.com games in Game Review are reviewed with engine analysis only (no labels)."""
    pgn = """[GameNr "113793474"]
[TimeControl "0+1"]
[Variant "FFA"]
[RuleVariants "Atomic EnPassant Play4Mate"]
[StartFen4 "2PC"]
[White "THEGENERAL1000"]
[WhiteElo "2057"]
[Black "slowkaro"]
[BlackElo "1621"]
[Result "1-0"]

1. Nj4-i6 .. i10-i9
2. h5-h6 .. g10-g8
"""
    with Database(tmp_path / "chesscom_classification.db") as database:
        database.migrate()
        page = ReviewPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page.load_pgn(pgn)

        # Chess.com games fall back to engine analysis only; no classification labels.
        assert page._classification_enabled is False
        assert page.table.item(0, 4).text() == "—"
        assert page.table.item(0, 5).text() == "—"

        # Threat/PV controls exist: PV on by default, threat off by default.
        assert page.show_pv_lines.isChecked() is True
        assert page.show_threat.isChecked() is False

        # BETA banner warns it *may* not work, without claiming it is broken.
        banner = page.beta_banner.text().lower()
        assert "beta" in banner
        assert "may not work" in banner

        # "Open this game in Analysis" forwards the pasted PGN.
        with qtbot.waitSignal(page.open_in_analysis_requested, timeout=1000) as blocker:
            page._open_current_in_analysis()
        assert "Nj4-i6" in blocker.args[0]
        page.close()


def test_review_page_lichess_keeps_classification(qtbot, tmp_path: Path) -> None:
    """Lichess games keep move classification labels enabled."""
    pgn = """[Event "Rated Atomic game"]
[Site "https://lichess.org/abcd1234"]
[White "Alice"]
[Black "Bob"]
[Result "1-0"]
[Variant "Atomic"]

1. Nf3 e5 2. Nxe5 *
"""
    with Database(tmp_path / "lichess_classification.db") as database:
        database.migrate()
        page = ReviewPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)
        page.load_pgn(pgn)

        assert page._classification_enabled is True
        assert page.table.item(0, 4).text() == "Unanalyzed"
        page.close()


def test_review_page_shows_chesscom_manual_import_notice(qtbot, tmp_path: Path) -> None:
    """Game Review shows a small, non-obstructive Chess.com manual-import notice."""
    pgn = """[Event "Rated Atomic game"]
[Site "https://lichess.org/abcd1234"]
[White "Alice"]
[Black "Bob"]
[Result "1-0"]
[Variant "Atomic"]

1. Nf3 e5 2. Nxe5 *
"""
    with Database(tmp_path / "review_notice.db") as database:
        database.migrate()
        page = ReviewPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)

        # The notice is shown before any game is loaded.
        assert not page.chesscom_notice_widget.isHidden()
        text = page.chesscom_review_notice.text()
        assert "Review a Chess.com game" in text
        assert "temporarily unavailable" in text.lower()

        # The "Paste PGN" button routes focus to the manual PGN input box.
        page.chesscom_paste_button.click()
        assert page.focusWidget() is page.pgn_edit

        # Once a game loads successfully the notice is hidden automatically.
        page.load_pgn(pgn)
        assert page.chesscom_notice_widget.isHidden()
        page.close()


@pytest.mark.engine
@pytest.mark.skipif(
    not (Path(__file__).resolve().parents[2] / "assets" / "engine" / "fairy-stockfish-x86-64.exe").exists(),
    reason="Fairy-Stockfish binary is not installed",
)
def test_review_page_analyses_chesscom_2pc_pgn_end_to_end(qtbot, tmp_path: Path) -> None:
    from atomic_lab.storage.repositories import SettingsRepository

    engine_path = Path(__file__).resolve().parents[2] / "assets" / "engine" / "fairy-stockfish-x86-64.exe"
    pgn = """[GameNr "113793474"]
[TimeControl "0+1"]
[Variant "FFA"]
[RuleVariants "Atomic EnPassant Play4Mate"]
[StartFen4 "2PC"]
[White "THEGENERAL1000"]
[WhiteElo "2057"]
[Black "slowkaro"]
[BlackElo "1621"]
[Result "1-0"]

1. Nj4-i6 .. i10-i9
2. h5-h6 .. g10-g8
3. g5-g7 .. Nj11-k9
"""
    with Database(tmp_path / "chesscom_full_review.db") as database:
        database.migrate()
        settings = SettingsRepository(database)
        settings.set("engine.depth", 4)
        settings.set("engine.movetime_ms", 80)
        settings.set("engine.multipv", 2)

        page = ReviewPage(database, engine_path=engine_path, credentials=CredentialStore())
        qtbot.addWidget(page)
        page.load_pgn(pgn)
        page._analyse()
        qtbot.waitUntil(lambda: page.review_result is not None, timeout=8000)

        assert len(page.review_result.moves) == 6
        assert page.table.rowCount() == 6
        assert "THEGENERAL1000 (2057)" in page.summary_label.text()
        assert "Time 0+1" in page.summary_label.text()
        page.close()
