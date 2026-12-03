"""Feature 1 / Feature 3 tests: red opponent-threat arrows and the Hint contract.

These tests drive ``_complete_move_review`` directly with synthetic
``PositionAnalysis`` objects, so they run fully offline (``engine_path=None``)
and never depend on the Fairy-Stockfish binary. They assert the rules the quiz
must obey:

* an incorrect move may surface the opponent's *genuine* reply as a red arrow;
* a correct move never draws any arrow, not even a real threat;
* a quiet position never fabricates an arrow;
* incomplete analysis never fabricates an arrow;
* a Hint clears any threat arrow and shows only the solution;
* ``← Try Again`` clears the threat arrow and restores the decision position.
"""

from __future__ import annotations

from pathlib import Path

import chess
import chess.engine

from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.gui.board_widget import ArrowSpec
from atomic_lab.gui.training_page import TrainingPage
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, MoveRepository

# White: Ke1, Nb1. Black: Ke8, Nb3.
# 1.Nb1-d2?? hangs the knight next to White's own king; ...Nb3xd2 explodes it.
BEFORE_FEN = "4k3/8/8/8/8/1n6/8/1N2K3 w - - 0 1"
BLUNDER_UCI = "b1d2"
BEST_UCI = "b1c3"
THREAT_UCI = "b3d2"  # Nxd2 -> atomic king explosion (a genuine, forced reply)

# White: Kh1, Pe2. Black: Ke8, Ra2.
# 1.e2-e3 keeps White out of trouble, yet Black can still play ...Ra2-a1+.
CHECK_BEFORE_FEN = "4k3/8/8/8/8/8/r3P3/7K w - - 0 1"
CHECK_BEST_UCI = "e2e3"
CHECK_THREAT_UCI = "a2a1"


def analysis(fen: str, pv: tuple[str, ...], *, cp: int = 0) -> PositionAnalysis:
    variation = EngineVariation(
        multipv=1,
        score_white=chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE),
        pv=pv,
    )
    return PositionAnalysis(fen=fen, depth=12, nodes=5_000, variations=(variation,))


def _seed(
    database: Database,
    *,
    fen: str,
    played_move: str,
    best_move: str,
    score_white_cp: int = 50,
) -> int:
    game_id = GameRepository(database).create("Alice", "Bob", "0-1", fen, "", "review")
    return MoveRepository(database).add(
        game_id=game_id,
        ply=1,
        position_fen=fen,
        move_uci=played_move,
        san=played_move,
        best_move=best_move,
        eval_before=score_white_cp,
        eval_after=-150,
        eval_loss=200,
        variations=[{"multipv": 1, "score_white_cp": score_white_cp, "pv": [best_move]}],
        explanation="Engine facts.",
        classification="mistake",
        category="tactics",
    )


def test_incorrect_move_shows_genuine_opponent_threat(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "threat.db") as database:
        database.migrate()
        _seed(database, fen=BEFORE_FEN, played_move=BLUNDER_UCI, best_move=BEST_UCI)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        assert page.session is not None and page.session.ply == 0

        before = analysis(BEFORE_FEN, (BEST_UCI,), cp=120)
        page.session.play(BLUNDER_UCI)
        after_fen = page.session.fen()
        after = analysis(after_fen, (THREAT_UCI,), cp=-900)
        page._complete_move_review(
            before, after, BLUNDER_UCI, chess.WHITE, 1, False, quiz_turn=True
        )

        assert page.quiz_failed is True
        # The opponent's real reply is drawn in red ...
        assert [spec.uci for spec in page.board.threat_arrows] == [THREAT_UCI]
        assert page.board.threat_arrows[0].color == "#d9534f"
        # ... but the solution is never revealed, as an arrow or in text.
        assert page.board.best_move is None
        assert page.board.secondary_move is None
        assert BEST_UCI not in page.prompt.text()
        assert BEST_UCI not in page.explanation.toPlainText()
        page.close()


def test_correct_move_shows_no_arrow_even_with_a_real_threat(
    qtbot, tmp_path: Path
) -> None:
    with Database(tmp_path / "correct.db") as database:
        database.migrate()
        _seed(
            database,
            fen=CHECK_BEFORE_FEN,
            played_move=CHECK_BEST_UCI,
            best_move=CHECK_BEST_UCI,
            score_white_cp=40,
        )
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        assert page.session is not None and page.session.ply == 0

        before = analysis(CHECK_BEFORE_FEN, (CHECK_BEST_UCI,), cp=40)
        page.session.play(CHECK_BEST_UCI)
        after_fen = page.session.fen()
        # Black's best reply really is ...Ra2-a1+, yet a solved quiz must stay
        # arrow-free: correctness is acknowledged without giving the continuation.
        after = analysis(after_fen, (CHECK_THREAT_UCI,), cp=-30)
        page._complete_move_review(
            before, after, CHECK_BEST_UCI, chess.WHITE, 1, False, quiz_turn=True
        )

        assert page.quiz_completed is True
        assert page.board.threat_arrows == []
        assert page.board.best_move is None
        assert page.board.secondary_move is None
        page.close()


def test_quiet_position_produces_no_fabricated_arrow(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "quiet.db") as database:
        database.migrate()
        _seed(database, fen=BEFORE_FEN, played_move=BLUNDER_UCI, best_move=BEST_UCI)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        assert page.session is not None and page.session.ply == 0

        before = analysis(BEFORE_FEN, (BEST_UCI,), cp=120)
        page.session.play(BLUNDER_UCI)
        after_fen = page.session.fen()
        # The engine's reply is a harmless king shuffle: no threat exists, so the
        # board must not invent one.
        quiet = analysis(after_fen, ("e8e7",), cp=-200)
        page._complete_move_review(
            before, quiet, BLUNDER_UCI, chess.WHITE, 1, False, quiz_turn=True
        )

        assert page.quiz_failed is True
        assert page.board.threat_arrows == []
        page.close()


def test_incomplete_analysis_never_invents_a_threat(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "incomplete.db") as database:
        database.migrate()
        _seed(database, fen=BEFORE_FEN, played_move=BLUNDER_UCI, best_move=BEST_UCI)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        assert page.session is not None and page.session.ply == 0

        before = analysis(BEFORE_FEN, (BEST_UCI,), cp=120)
        page.session.play(BLUNDER_UCI)
        after_fen = page.session.fen()
        incomplete = PositionAnalysis(
            fen=after_fen, depth=0, nodes=0, variations=(), analysis_complete=False
        )
        page._complete_move_review(
            before, incomplete, BLUNDER_UCI, chess.WHITE, 1, False, quiz_turn=True
        )

        assert page.board.threat_arrows == []
        page.close()


def test_hint_clears_any_threat_arrow_and_reveals_only_the_solution(
    qtbot, tmp_path: Path
) -> None:
    with Database(tmp_path / "hint.db") as database:
        database.migrate()
        _seed(database, fen=BEFORE_FEN, played_move=BLUNDER_UCI, best_move=BEST_UCI)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        assert page.session is not None and page.session.ply == 0

        # A stale threat arrow must never survive an explicit hint.
        page.board.set_threat_arrows(
            [ArrowSpec(uci=THREAT_UCI, color="#d9534f", alpha=225, width=6.0)]
        )
        page.hint_button.click()  # level 1: origin square only
        assert page.board.threat_arrows == []
        assert page.board.hint_square == chess.B1
        assert page.board.best_move is None

        page.hint_button.click()  # level 2: the solution arrow
        assert page.board.threat_arrows == []
        assert page.board.hint_square is None
        assert page.board.best_move == BEST_UCI
        # The hint is only drawn; the move is never executed.
        assert page.session.ply == 0
        assert page.board.board.fen() == BEFORE_FEN
        page.close()


def test_try_again_removes_the_threat_arrow_and_restores_position(
    qtbot, tmp_path: Path
) -> None:
    with Database(tmp_path / "retry.db") as database:
        database.migrate()
        _seed(database, fen=BEFORE_FEN, played_move=BLUNDER_UCI, best_move=BEST_UCI)
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.generate_button.click()
        assert page.session is not None and page.session.ply == 0

        before = analysis(BEFORE_FEN, (BEST_UCI,), cp=120)
        page.session.play(BLUNDER_UCI)
        after_fen = page.session.fen()
        after = analysis(after_fen, (THREAT_UCI,), cp=-900)
        page._complete_move_review(
            before, after, BLUNDER_UCI, chess.WHITE, 1, False, quiz_turn=True
        )
        assert [spec.uci for spec in page.board.threat_arrows] == [THREAT_UCI]

        page.try_again_button.click()

        assert page.board.threat_arrows == []
        assert page.board.best_move is None
        assert page.board.secondary_move is None
        assert page.quiz_failed is False
        assert page.answered is False
        assert page.session.ply == 0
        assert page.board.board.fen() == BEFORE_FEN
        assert page.class_label.text() == "Classification: —"
        page.close()
