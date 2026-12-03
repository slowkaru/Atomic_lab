from __future__ import annotations

import chess
import chess.engine
import chess.variant
import pytest

from atomic_lab.domain.analysis import (
    EngineVariation,
    PositionAnalysis,
    assess_move,
    factual_summary,
)


def analysis(fen: str, cp: int, pv: tuple[str, ...], *, mate: int | None = None) -> PositionAnalysis:
    score = chess.engine.Mate(mate) if mate is not None else chess.engine.Cp(cp)
    variation = EngineVariation(
        multipv=1,
        score_white=chess.engine.PovScore(score, chess.WHITE),
        pv=pv,
    )
    return PositionAnalysis(fen=fen, depth=10, nodes=1_000, variations=(variation,))


def test_assess_move_uses_moving_side_perspective() -> None:
    before_fen = "4k3/8/8/8/8/8/4P3/4K3 w - - 0 1"
    after_fen = "4k3/8/8/8/4P3/8/8/4K3 b - - 0 1"
    before = analysis(before_fen, 120, ("e2e4", "e7e5"))
    after = analysis(after_fen, 70, ("e7e5",))

    result = assess_move(before, after, "e2e4", chess.WHITE)

    assert result.best_move == "e2e4"
    assert result.played_move == "e2e4"
    assert result.eval_before_mover == 120
    assert result.eval_after_mover == 70
    assert result.eval_loss == 0
    assert result.classification == "best"


def test_assess_black_move_does_not_invert_eval_loss_sign() -> None:
    before_fen = "4k3/4p3/8/8/8/8/4P3/4K3 b - - 0 1"
    after_fen = "4k3/8/8/8/4P3/8/8/4K3 w - - 0 1"
    before = analysis(before_fen, -120, ("e7e6", "e2e4"))
    after = analysis(after_fen, -40, ("e2e4",))

    result = assess_move(before, after, "e7e5", chess.BLACK)

    assert result.eval_before_mover == 120
    assert result.eval_after_mover == 40
    assert result.eval_loss == 80
    # Winning-chance loss is computed from the mover's perspective: Black dropped
    # from wc(-120) to wc(-40), i.e. +0.1439 raw -> Inaccuracy (not inverted twice).
    assert result.winning_chance_loss == pytest.approx(0.1439, abs=1e-3)
    assert result.classification == "inaccuracy"


def test_assess_move_marks_non_best_line_as_inaccuracy() -> None:
    before = analysis("4k3/8/8/8/8/8/4P3/4K3 w - - 0 1", 100, ("e2e4",))
    after = analysis("4k3/8/8/8/4P3/8/8/4K3 b - - 0 1", 40, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.best_move == "e2e4"
    assert result.classification == "inaccuracy"
    assert result.eval_loss == 60
    # wc(100) - wc(40) = 0.18212 - 0.07350 = 0.10862 (5pp band).
    assert result.winning_chance_loss == pytest.approx(0.1086, abs=1e-3)


def test_factual_summary_never_claims_ai_analysis() -> None:
    before = analysis("4k3/8/8/8/8/8/4P3/4K3 w - - 0 1", 100, ("e2e4", "e7e5"))
    after = analysis("4k3/8/8/8/4P3/8/8/4K3 b - - 0 1", 40, ("e7e5",))
    result = assess_move(before, after, "d2d4", chess.WHITE)

    summary = factual_summary(result)

    assert "Engine facts" in summary
    assert "Best move: e2e4" in summary
    assert "Played move: d2d4" in summary
    assert "AI explanation was not generated" in summary
    assert "inaccuracy" in summary.lower()


def test_assess_move_handles_terminal_atomic_king_explosion() -> None:
    import chess.variant

    board = chess.variant.AtomicBoard()
    for uci in ("g1f3", "d7d5", "f3e5", "e7e6"):
        board.push_uci(uci)
    before_fen = board.fen()
    board.push_uci("e5f7")
    after_fen = board.fen()

    before = analysis(before_fen, 50, ("e5f7",), mate=1)
    after = PositionAnalysis(fen=after_fen, depth=0, nodes=0, variations=())

    result = assess_move(before, after, "e5f7", chess.WHITE)

    assert result.eval_after_mover == 1_000_000
    assert result.eval_loss == 0
    assert result.classification == "best"


def test_assess_move_incomplete_before_never_classifies_mistake() -> None:
    # When the engine could not evaluate the position, the played move must not be
    # classified as a mistake and no illegal engine recommendation is accepted.
    import chess.variant

    before_fen = chess.variant.AtomicBoard().fen()
    after_fen = chess.variant.AtomicBoard().fen()
    before = PositionAnalysis(
        fen=before_fen,
        depth=0,
        nodes=0,
        variations=(),
        analysis_complete=False,
    )
    after = PositionAnalysis(fen=after_fen, depth=0, nodes=0, variations=())

    result = assess_move(before, after, "e2e4", chess.WHITE)

    assert result.classification == "analysis_incomplete"
    assert result.best_move == "e2e4"
    assert result.eval_loss == 0


def test_assess_move_incomplete_after_never_classifies_mistake() -> None:
    # Even when only the "after" position is incomplete, the played move is not
    # blamed on the player.
    import chess.variant

    before_fen = chess.variant.AtomicBoard().fen()
    after_fen = chess.variant.AtomicBoard().fen()
    before = analysis(before_fen, 100, ("e2e4",))
    after = PositionAnalysis(
        fen=after_fen, depth=0, nodes=0, variations=(), analysis_complete=False
    )

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.classification == "analysis_incomplete"
    assert result.eval_loss == 0


def test_factual_summary_notes_analysis_incomplete() -> None:
    import chess.variant

    before_fen = chess.variant.AtomicBoard().fen()
    after_fen = chess.variant.AtomicBoard().fen()
    before = PositionAnalysis(
        fen=before_fen, depth=0, nodes=0, variations=(), analysis_complete=False
    )
    after = PositionAnalysis(fen=after_fen, depth=0, nodes=0, variations=())
    result = assess_move(before, after, "e2e4", chess.WHITE)

    summary = factual_summary(result)
    assert "Analysis incomplete" in summary
    assert "not classified as a mistake" in summary


# ---------------------------------------------------------------------------
# Lichess-inspired winning-chance classification regressions
# ---------------------------------------------------------------------------
#
# Positions below are plain Atomic positions with well over one legal move, so
# the forced-move guard never triggers; only the evaluation objects (which is
# what ``assess_move`` classifies on) differ between cases.

FEN_A = "4k3/8/8/8/8/8/4P3/4K3 w - - 0 1"
FEN_B = "4k3/8/8/8/4P3/8/8/4K3 b - - 0 1"
FORCED_FEN = "7r/8/8/4k3/8/8/8/r6K w - - 0 1"


def multi_analysis(fen: str, lines: tuple[tuple[int, int, tuple[str, ...]], ...]) -> PositionAnalysis:
    """Build a PositionAnalysis from ``(multipv, cp, pv)`` lines (all white POV)."""
    variations = tuple(
        EngineVariation(
            multipv=multipv,
            score_white=chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE),
            pv=pv,
        )
        for multipv, cp, pv in lines
    )
    return PositionAnalysis(fen=fen, depth=10, nodes=1_000, variations=variations)


# --- Perspective -----------------------------------------------------------


def test_perspective_white_deterioration() -> None:
    before = analysis(FEN_A, 100, ("e2e4",))
    after = analysis(FEN_B, 40, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.winning_chance_loss == pytest.approx(0.1086, abs=1e-3)
    assert result.classification == "inaccuracy"


def test_perspective_black_deterioration() -> None:
    before = analysis(FEN_A, -100, ("e7e6",))
    after = analysis(FEN_B, -40, ("e2e4",))

    result = assess_move(before, after, "a7a6", chess.BLACK)

    assert result.winning_chance_loss == pytest.approx(0.1086, abs=1e-3)
    assert result.classification == "inaccuracy"


def test_perspective_white_improvement() -> None:
    before = analysis(FEN_A, 40, ("e2e4",))
    after = analysis(FEN_B, 100, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    # A losing move for the opponent gains chances for White: negative loss, no label.
    assert result.winning_chance_loss == pytest.approx(-0.1086, abs=1e-3)
    assert result.classification == "good"


def test_perspective_black_improvement() -> None:
    before = analysis(FEN_A, -40, ("e7e6",))
    after = analysis(FEN_B, -100, ("e2e4",))

    result = assess_move(before, after, "a7a6", chess.BLACK)

    assert result.winning_chance_loss == pytest.approx(-0.1086, abs=1e-3)
    assert result.classification == "good"


def test_perspective_is_equivalent_for_opposite_colours() -> None:
    white_before = analysis(FEN_A, 100, ("e2e4",))
    white_after = analysis(FEN_B, 40, ("e7e5",))
    black_before = analysis(FEN_A, -100, ("e7e6",))
    black_after = analysis(FEN_B, -40, ("e2e4",))

    white = assess_move(white_before, white_after, "d2d4", chess.WHITE)
    black = assess_move(black_before, black_after, "a7a6", chess.BLACK)

    assert white.winning_chance_loss == pytest.approx(black.winning_chance_loss)
    assert white.classification == black.classification


# --- Classification via assess_move ----------------------------------------


def test_negligible_winning_chance_loss_is_not_penalised() -> None:
    before = analysis(FEN_A, 0, ("e2e4",))
    after = analysis(FEN_B, -20, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert 0.0 < result.winning_chance_loss < 0.10
    assert result.classification == "good"


def test_mistake_band_is_classified_as_mistake() -> None:
    before = analysis(FEN_A, 120, ("e2e4",))
    after = analysis(FEN_B, -20, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert 0.20 <= result.winning_chance_loss < 0.30
    assert result.classification == "mistake"


def test_large_loss_is_classified_as_blunder() -> None:
    before = analysis(FEN_A, 300, ("e2e4",))
    after = analysis(FEN_B, -200, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.winning_chance_loss >= 0.30
    assert result.classification == "blunder"


def test_second_ranked_move_with_negligible_loss_is_not_negative() -> None:
    # MultiPV rank 2 is not itself an error; its small impact keeps it positive.
    before = multi_analysis(
        FEN_A, ((1, 50, ("e2e4",)), (2, 48, ("d2d4",)))
    )
    after = analysis(FEN_B, 47, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.best_move == "e2e4"
    assert result.classification not in {"inaccuracy", "mistake", "blunder"}
    assert result.classification == "good"


def test_non_first_ranked_move_with_substantial_loss_is_negative() -> None:
    before = multi_analysis(
        FEN_A, ((1, 300, ("e2e4",)), (2, 300, ("d2d4",)))
    )
    after = analysis(FEN_B, -200, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.classification == "blunder"


# --- Special cases ----------------------------------------------------------


def test_forced_move_is_never_penalised() -> None:
    assert chess.variant.AtomicBoard(FORCED_FEN).legal_moves.count() == 1
    # Even with an inconsistent engine line, the only legal move must stay "best".
    before = analysis(FORCED_FEN, -900, ("h1h2",))
    after = analysis("7r/8/8/4k3/8/8/6K1/r7 b - - 0 1", -950, ("a1a2",))

    result = assess_move(before, after, "h1g2", chess.WHITE)

    assert result.classification == "best"
    assert result.eval_loss == 0
    assert result.winning_chance_loss == 0.0


def test_single_engine_pv_does_not_imply_a_forced_move() -> None:
    # One MultiPV line but many legal Atomic moves: the move is still assessed.
    assert chess.variant.AtomicBoard(FEN_A).legal_moves.count() > 1
    before = analysis(FEN_A, 100, ("e2e4",))
    after = analysis(FEN_B, 40, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.played_move == "d2d4"
    assert result.classification == "inaccuracy"


def test_mate_created_for_opponent_is_blunder() -> None:
    before = analysis(FEN_A, 200, ("e2e4",))
    after = analysis(FEN_B, 0, ("e7e5",), mate=-2)  # White is now getting mated

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.classification == "blunder"


def test_mate_created_when_already_lost_is_only_inaccuracy() -> None:
    before = analysis(FEN_A, -1000, ("e2e4",))
    after = analysis(FEN_B, 0, ("e7e5",), mate=-2)

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.classification == "inaccuracy"


def test_lost_forced_mate_is_blunder() -> None:
    before = analysis(FEN_A, 0, ("e2e4",), mate=2)  # White had a forced mate
    after = analysis(FEN_B, 100, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.classification == "blunder"


def test_lost_forced_mate_while_still_winning_is_only_inaccuracy() -> None:
    before = analysis(FEN_A, 0, ("e2e4",), mate=2)
    after = analysis(FEN_B, 1000, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.classification == "inaccuracy"


def test_delayed_forced_mate_is_not_an_error() -> None:
    before = analysis(FEN_A, 0, ("e2e4",), mate=2)
    after = analysis(FEN_B, 0, ("e7e5",), mate=4)

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.classification == "good"


def test_atomic_king_explosion_win_is_never_negative() -> None:
    import chess.variant

    board = chess.variant.AtomicBoard()
    for uci in ("g1f3", "d7d5", "f3e5", "e7e6"):
        board.push_uci(uci)
    before_fen = board.fen()
    board.push_uci("e5f7")  # knight captures e-pawn, exploding Black's king
    after_fen = board.fen()
    assert chess.variant.AtomicBoard(after_fen).is_variant_end()

    # Terminal position reached by a king explosion (not checkmate): the mover
    # wins, so the move can never be a mistake.
    before = analysis(before_fen, 300, ("g1f3", "e5f7"))
    after = PositionAnalysis(fen=after_fen, depth=0, nodes=0, variations=())

    result = assess_move(before, after, "e5f7", chess.WHITE)

    assert result.classification not in {"inaccuracy", "mistake", "blunder"}
    assert result.classification == "good"


# --- Supplied diagnostic examples ------------------------------------------


def test_supplied_example_a_is_inaccuracy_not_mistake() -> None:
    # +3.36 -> +2.45 from White's perspective. Documented expected loss ~0.1274:
    # crosses the 0.10 Inaccuracy threshold but not the 0.20 Mistake threshold.
    before = analysis(FEN_A, 336, ("e2e4",))
    after = analysis(FEN_B, 245, ("e7e5",))

    result = assess_move(before, after, "d2d4", chess.WHITE)

    assert result.winning_chance_loss == pytest.approx(0.1274, abs=1e-3)
    assert result.classification == "inaccuracy"


def test_supplied_example_b_opening_best_moves_stay_best() -> None:
    # Rounded Lichess opening evaluations: a Best move must keep its Best label.
    for before_cp, after_cp in (
        (400, 380),
        (380, 360),
        (360, 330),
        (330, 390),
        (390, 320),
        (320, 390),
        (390, 420),
    ):
        before = analysis(FEN_A, before_cp, ("e2e4",))
        after = analysis(FEN_B, after_cp, ("e7e5",))

        result = assess_move(before, after, "e2e4", chess.WHITE)

        assert result.classification == "best"


def test_supplied_example_b_e5_discrepancy_is_not_forced() -> None:
    # Displayed +4.2 -> +4.9 (Black). The estimated Black winning-chance loss from
    # the displayed values is ~0.0687, below the 0.10 threshold, so those rounded
    # values alone do NOT explain Lichess's Inaccuracy label (the real judgement
    # must have come from different raw evaluations or analysis conditions). We
    # document the discrepancy rather than hard-coding a label to match it.
    before = analysis(FEN_A, 420, ("e7e5",))  # white POV +4.2
    after = analysis(FEN_B, 490, ("e2e4",))  # white POV +4.9

    result = assess_move(before, after, "a7a6", chess.BLACK)

    assert result.winning_chance_loss == pytest.approx(0.0687, abs=2e-3)
    assert result.winning_chance_loss < 0.10
    assert result.classification == "good"


def test_factual_summary_reports_winning_chance_loss() -> None:
    before = analysis(FEN_A, 336, ("e2e4",))
    after = analysis(FEN_B, 245, ("e7e5",))

    summary = factual_summary(assess_move(before, after, "d2d4", chess.WHITE))

    assert "Winning-chance loss" in summary
    assert "0.1274" in summary
