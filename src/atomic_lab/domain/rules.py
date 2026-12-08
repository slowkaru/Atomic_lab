from __future__ import annotations

import math

import chess
import chess.engine
import chess.variant


class AtomicRulesError(ValueError):
    pass


def new_board() -> chess.variant.AtomicBoard:
    return chess.variant.AtomicBoard()


def board_from_fen(fen: str) -> chess.variant.AtomicBoard:
    try:
        return chess.variant.AtomicBoard(fen)
    except ValueError as exc:
        raise AtomicRulesError(f"Invalid Atomic Chess FEN: {fen}") from exc


def _score_value(score: chess.engine.Score) -> int:
    if score.is_mate():
        mate = score.mate()
        magnitude = 1_000_000 - abs(mate) * 1_000
        if mate == 0:
            return magnitude if score > chess.engine.Cp(0) else -magnitude
        return magnitude if mate > 0 else -magnitude
    cp = score.cp
    if cp is None:
        raise AtomicRulesError("Engine score has neither centipawn nor mate value")
    return cp


def terminal_pov_score(board: chess.variant.AtomicBoard) -> chess.engine.PovScore | None:
    if not board.is_game_over():
        return None
    outcome = board.outcome()
    if outcome is not None and outcome.winner is not None:
        return chess.engine.PovScore(chess.engine.MateGiven, outcome.winner)
    return chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE)


def _white_relative_value(
    score: chess.engine.Score | chess.engine.PovScore,
    perspective: chess.Color,
) -> int:
    pov = score if isinstance(score, chess.engine.PovScore) else chess.engine.PovScore(score, perspective)
    return _score_value(pov.white())


def score_to_white(
    score: chess.engine.Score | chess.engine.PovScore,
    perspective: chess.Color = chess.WHITE,
) -> int:
    return _white_relative_value(score, perspective)


def score_to_mover(
    score: chess.engine.Score | chess.engine.PovScore,
    turn: chess.Color,
) -> int:
    pov = score if isinstance(score, chess.engine.PovScore) else chess.engine.PovScore(score, turn)
    return _score_value(pov.pov(turn))


def mover_score_to_white(score: int, mover: chess.Color) -> int:
    """Convert a centipawn-or-mate score from the moving side to White's POV."""
    return score if mover == chess.WHITE else -score


# ---------------------------------------------------------------------------
# Lichess-winning-chance move classification
# ---------------------------------------------------------------------------
#
# Atomic Lab classifies a move by how much it damages the *winning chances* of
# the player who made it, reproducing Lichess's methodology
# (``modules/analyse/.../WinPercent.scala`` for the conversion and
#  ``modules/tree/src/main/Advice.scala`` for the judgements).
#
# Lichess keeps two concepts strictly apart:
#   1. Winning-chance loss -> drives move classifications (implemented here).
#   2. Accuracy percentage  -> drives the accuracy score (NOT implemented here;
#      its ``103.1668 * exp(-0.04354 * delta) - 3.1669`` formula must never be
#      used as the Inaccuracy/Mistake/Blunder threshold system).
#
# Winning chances live on the raw -1..+1 logistic scale, NOT the 0..100 Win%
# scale. The displayed Win% is ``50 + 50 * winning_chances(cp)``.
#
# CALIBRATION NOTE: Lichess fitted the constants below to empirical *Standard*
# Chess games. Atomic Chess is not automatically the same, so the conversion is
# deliberately isolated in ``winning_chances`` and documented here: it can be
# recalibrated from real Atomic game data later without touching the threshold
# table, the perspective handling, or any calling code. The thresholds
# themselves are the documented Lichess values and must not be silently changed.
_WINNING_CHANCE_SCALE = 0.00368208
_WINNING_CHANCE_CP_CLAMP = 1000


def winning_chances(cp: float) -> float:
    """Convert a centipawn evaluation to Lichess winning chances in -1..+1.

    Centipawns are clamped to +/-1000 first (as in ``WinPercent.winningChances``),
    so mate scores -- which this codebase encodes as very large values -- saturate
    rather than dominate.
    """
    cp = max(-_WINNING_CHANCE_CP_CLAMP, min(_WINNING_CHANCE_CP_CLAMP, cp))
    return 2.0 / (1.0 + math.exp(-_WINNING_CHANCE_SCALE * cp)) - 1.0


def win_percent(cp: float) -> float:
    """The displayed Lichess Win% in 0..100: ``50 + 50 * winning_chances(cp)``.

    Kept separate from :func:`winning_chances` so the raw -1..+1 scale used for
    classification is never confused with the 0..100 display scale.
    """
    return 50.0 + 50.0 * winning_chances(cp)


# Thresholds taken verbatim from lila's ``CpAdvice.winningChanceJudgements`` and
# applied to the raw -1..+1 winning-chance difference. In percentage points these
# are 5pp (inaccuracy), 10pp (mistake) and 15pp (blunder) -- i.e. ``0.10`` is a
# five-point loss on the 0..100 scale, not a ten-point loss.
_WINNING_CHANCE_JUDGEMENTS: tuple[tuple[float, str], ...] = (
    (0.30, "blunder"),
    (0.20, "mistake"),
    (0.10, "inaccuracy"),
)


def classify_winning_chance_loss(loss: float) -> str | None:
    """Map a winning-chance loss to a judgement, mirroring Lichess ``CpAdvice``.

    ``loss`` is the raw -1..+1 winning-chance difference from the moving player's
    perspective (positive = the move worsened their chances). Returns
    ``"blunder"``/``"mistake"``/``"inaccuracy"`` or ``None`` when the move barely
    changes the mover's winning chances -- Lichess emits no advice in that case.
    """
    for threshold, judgement in _WINNING_CHANCE_JUDGEMENTS:
        if loss >= threshold:
            return judgement
    return None


def mate_kind(score: chess.engine.Score) -> str:
    """Classify a score already expressed from one player's point of view.

    Returns ``"mate_for"`` when that player forces mate, ``"mate_against"`` when
    that player is being mated, or ``"cp"`` for an ordinary evaluation. Handles
    the ``Mate(0)``/``MateGiven`` ambiguity (both report ``mate() == 0``) via the
    score's total order.
    """
    if not score.is_mate():
        return "cp"
    return "mate_for" if score > chess.engine.Cp(0) else "mate_against"
