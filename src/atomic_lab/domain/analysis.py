from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import chess
import chess.engine

from atomic_lab.domain.rules import (
    board_from_fen,
    classify_winning_chance_loss,
    mate_kind,
    score_to_mover,
    score_to_white,
    terminal_pov_score,
    winning_chances,
)


@dataclass(frozen=True)
class EngineVariation:
    multipv: int
    score_white: chess.engine.PovScore
    pv: tuple[str, ...]


@dataclass(frozen=True)
class EngineDiagnostic:
    """Diagnostic information captured when an engine recommendation cannot be fully validated.

    Never fabricates moves or evaluations; only records what the engine actually returned
    and why it could not be used.
    """

    position_fen: str
    raw_bestmove: str | None
    failed_multipv: int | None
    raw_pv: tuple[str, ...]
    failure_type: str  # "illegal_first_move" | "illegal_continuation" | "none"
    legal_prefix: tuple[str, ...]
    note: str


@dataclass(frozen=True)
class PositionAnalysis:
    fen: str
    depth: int
    nodes: int
    variations: tuple[EngineVariation, ...]
    analysis_complete: bool = True
    diagnostic: EngineDiagnostic | None = None
    seldepth: int = 0
    nps: int = 0
    time_ms: int = 0

    @property
    def best_variation(self) -> EngineVariation:
        if not self.variations:
            raise ValueError("Position analysis contains no engine variations")
        return min(self.variations, key=lambda line: line.multipv)

    @property
    def best_move(self) -> str:
        pv = self.best_variation.pv
        if not pv:
            raise ValueError("Best engine variation has no move")
        return pv[0]


@dataclass(frozen=True)
class MoveAssessment:
    before: PositionAnalysis
    after: PositionAnalysis
    played_move: str
    best_move: str
    mover: chess.Color
    eval_before_mover: int
    eval_after_mover: int
    eval_loss: int
    classification: str
    # Raw -1..+1 winning-chance loss from the mover's perspective (positive = the
    # move worsened their chances). This is what drives ``classification``; it is
    # kept alongside ``eval_loss`` (centipawns, used for display/difficulty) so the
    # two scales are never confused.
    winning_chance_loss: float = 0.0


# Forced checkmate is encoded by ``rules._score_value`` as a very large score
# (``1_000_000 - |mate| * 1000``), so any true mate dwarfs ordinary centipawn
# values. This threshold tells mate scores apart from material swings without
# matching any realistic evaluation.
_FORCED_MATE_THRESHOLD = 900_000


def solver_has_forced_mate_loss(analysis: PositionAnalysis, solver: chess.Color) -> bool:
    """True when even the engine's best line is checkmate against ``solver``.

    Only a *mate* against the solving side counts: a position where the solver
    can force mate themselves (or merely stands worse on material) is not a
    forced loss and must remain a valid puzzle. ``solver`` is the side to move,
    so evaluations are interpreted from the correct player's perspective.
    """
    if not analysis.variations:
        return False
    best_score = score_to_mover(analysis.best_variation.score_white, solver)
    return best_score <= -_FORCED_MATE_THRESHOLD


def _winning_chance_loss(
    before_pov: chess.engine.PovScore,
    after_pov: chess.engine.PovScore,
    mover: chess.Color,
) -> float:
    """Signed winning-chance loss for the moving player (positive = worse).

    Both evaluations must share the same reference perspective; here they are the
    white-relative scores, and the sign is flipped for Black so a positive result
    always means the *mover's* chances dropped. Mate scores saturate through
    ``winning_chances``' +/-1000 clamp.
    """
    before_wc = winning_chances(score_to_white(before_pov))
    after_wc = winning_chances(score_to_white(after_pov))
    if mover == chess.WHITE:
        return before_wc - after_wc
    return after_wc - before_wc


def _classify_mate_transition(
    before_mover: chess.engine.Score,
    after_mover: chess.engine.Score,
    eval_before_mover: int,
    eval_after_mover: int,
) -> str | None:
    """Mirror lila's ``MateSequence``/``MateAdvice`` severity, from the mover's POV.

    Returns a classification only when the move *created* a forced mate for the
    opponent or *threw away* the mover's own forced mate; otherwise ``None`` so
    the ordinary winning-chance comparison decides. This adapts the Lichess logic
    to Atomic Chess, where a terminal position usually comes from a king
    explosion rather than checkmate -- the score objects (``MateGiven`` etc.) are
    read from Fairy-Stockfish's actual output, never assumed.
    """
    before_is_mate = before_mover.is_mate()
    after_is_mate = after_mover.is_mate()

    if not before_is_mate and after_is_mate and after_mover < chess.engine.Cp(0):
        # MateCreated: a forced mate against the mover appeared where there was none.
        if eval_before_mover < -999:
            return "inaccuracy"
        if eval_before_mover < -700:
            return "mistake"
        return "blunder"

    if before_is_mate and before_mover > chess.engine.Cp(0) and not after_is_mate:
        # MateLost: the mover's forced mate is gone.
        if eval_after_mover > 999:
            return "inaccuracy"
        if eval_after_mover > 700:
            return "mistake"
        return "blunder"

    # MateDelayed (a deeper mate either way) or a mate that already existed: no
    # negative label -- the mover had no realistic way to prevent it.
    return None


def assess_move(
    before: PositionAnalysis,
    after: PositionAnalysis,
    played_move: str,
    mover: chess.Color,
) -> MoveAssessment:
    # If the engine could not reliably evaluate either position, never classify the
    # played move as a mistake and never present an illegal engine recommendation
    # as the player's error.
    if (
        not before.variations
        or not before.analysis_complete
        or not after.analysis_complete
    ):
        return MoveAssessment(
            before=before,
            after=after,
            played_move=played_move,
            best_move=played_move,
            mover=mover,
            eval_before_mover=0,
            eval_after_mover=0,
            eval_loss=0,
            classification="analysis_incomplete",
        )

    best_move = before.best_move

    # A genuinely forced position (a single legal Atomic move) carries no decision:
    # never penalise the only move available. The engine may report just one
    # MultiPV line here, but that is not what makes the move forced -- the board's
    # actual legal-move count does.
    if board_from_fen(before.fen).legal_moves.count() <= 1:
        forced_score = score_to_mover(before.best_variation.score_white, mover)
        return MoveAssessment(
            before=before,
            after=after,
            played_move=played_move,
            best_move=best_move,
            mover=mover,
            eval_before_mover=forced_score,
            eval_after_mover=forced_score,
            eval_loss=0,
            winning_chance_loss=0.0,
            classification="best",
        )

    before_pov = before.best_variation.score_white
    if after.variations:
        after_pov = after.best_variation.score_white
    else:
        terminal = terminal_pov_score(board_from_fen(after.fen))
        after_pov = terminal if terminal is not None else before_pov

    before_score = score_to_mover(before_pov, mover)
    after_score = score_to_mover(after_pov, mover)

    # Matching the engine's preferred move keeps its Best designation regardless
    # of any evaluation drift between the separate before/after searches.
    if played_move == best_move:
        return MoveAssessment(
            before=before,
            after=after,
            played_move=played_move,
            best_move=best_move,
            mover=mover,
            eval_before_mover=before_score,
            eval_after_mover=after_score,
            eval_loss=0,
            winning_chance_loss=0.0,
            classification="best",
        )

    wc_loss = _winning_chance_loss(before_pov, after_pov, mover)
    mate_classification = _classify_mate_transition(
        before_pov.pov(mover), after_pov.pov(mover), before_score, after_score
    )
    if mate_classification is not None:
        classification = mate_classification
    else:
        classification = classify_winning_chance_loss(wc_loss) or "good"

    return MoveAssessment(
        before=before,
        after=after,
        played_move=played_move,
        best_move=best_move,
        mover=mover,
        eval_before_mover=before_score,
        eval_after_mover=after_score,
        eval_loss=max(0, before_score - after_score),
        winning_chance_loss=wc_loss,
        classification=classification,
    )


def factual_summary(assessment: MoveAssessment) -> str:
    lines = [
        "Engine facts (no LLM interpretation):",
        f"Best move: {assessment.best_move}",
        f"Played move: {assessment.played_move}",
        f"Evaluation before: {assessment.eval_before_mover} cp (moving side)",
        f"Evaluation after: {assessment.eval_after_mover} cp (moving side)",
        f"Evaluation loss: {assessment.eval_loss} cp",
        f"Winning-chance loss: {assessment.winning_chance_loss:.4f} (raw -1..+1 scale)",
        f"Classification: {assessment.classification}",
    ]
    best_pv = ""
    if assessment.before.variations:
        best_pv = " ".join(assessment.before.best_variation.pv)
    if best_pv:
        lines.append(f"Best engine continuation: {best_pv}")
    if assessment.classification == "analysis_incomplete":
        lines.append(
            "Analysis incomplete: the engine could not reliably evaluate this position "
            "(no valid engine recommendation). This move is not classified as a mistake."
        )
    lines.append("AI explanation was not generated; configure a provider for coached interpretation.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Opponent threat detection (used by Training to explain *why* a move was bad)
# --------------------------------------------------------------------------- #

# Higher rank == more dangerous. Only ranks >= 1 are considered "threats"; a
# quiet move is never drawn as a threat.
THREAT_RANK_MATE = 3
THREAT_RANK_CHECK = 2
THREAT_RANK_CAPTURE = 1
THREAT_RANK_QUIET = 0


@dataclass(frozen=True)
class ThreatMove:
    """The opponent's most dangerous reply to the played move."""

    uci: str
    rank: int
    reason: str  # "mate" | "check" | "capture"


def _rank_opponent_reply(
    board: chess.variant.AtomicBoard,
    move: chess.Move,
    opponent: chess.Color,
) -> ThreatMove:
    """Rank a legal opponent move using real Atomic Chess rules only.

    An immediate win (king explosion or checkmate) outranks a check, which
    outranks a capture. Explosions are detected through the Atomic board's own
    outcome, never through Standard Chess assumptions.
    """
    probe = board.copy(stack=False)
    probe.push(move)
    outcome = probe.outcome(claim_draw=False)
    if outcome is not None and outcome.winner is not None:
        if outcome.winner == opponent:
            return ThreatMove(move.uci(), THREAT_RANK_MATE, "mate")
        # The opponent's own move ends the game against them (e.g. self-explosion).
        return ThreatMove(move.uci(), THREAT_RANK_QUIET, "quiet")
    if probe.is_check():
        return ThreatMove(move.uci(), THREAT_RANK_CHECK, "check")
    if board.is_capture(move):
        return ThreatMove(move.uci(), THREAT_RANK_CAPTURE, "capture")
    return ThreatMove(move.uci(), THREAT_RANK_QUIET, "quiet")


def detect_opponent_threat(
    analysis: PositionAnalysis,
    *,
    excluded: Iterable[str] = (),
) -> ThreatMove | None:
    """Return the opponent's most dangerous *tactical* reply, or ``None``.

    Only the engine's own candidate moves (the first move of each MultiPV line)
    are considered, so a threat is never invented: if the engine returned no
    usable analysis, or none of its candidates is tactical, the result is
    ``None`` and the caller must show feedback without an arrow.

    ``excluded`` lets the caller hide the move the learner just played and the
    puzzle solution so neither is ever drawn as the opponent's threat.
    """
    if not analysis.variations:
        return None
    try:
        board = board_from_fen(analysis.fen)
    except ValueError:
        return None
    if board.is_game_over():
        return None
    opponent = board.turn
    excluded_uci = {uci for uci in excluded if uci}

    best: ThreatMove | None = None
    # Iterate in engine strength order (best MultiPV first) so ties keep the
    # engine's preferred move.
    for variation in sorted(analysis.variations, key=lambda line: line.multipv):
        if not variation.pv:
            continue
        uci = variation.pv[0]
        if uci in excluded_uci:
            continue
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            continue
        if move not in board.legal_moves:
            continue
        candidate = _rank_opponent_reply(board, move, opponent)
        if candidate.rank == THREAT_RANK_QUIET:
            continue
        if best is None or candidate.rank > best.rank:
            best = candidate
    return best
