"""Tests for :func:`detect_opponent_threat` — the Training page's red arrow.

The detector must only ever surface a *real*, engine-declared opponent reply and
must rank it by genuine Atomic Chess danger (king explosion / mate > check >
capture). It must never invent a threat in a quiet position, never reveal the
excluded played move / puzzle solution, and never use Standard Chess rules.
"""

from __future__ import annotations

import chess
import chess.engine

from atomic_lab.domain.analysis import (
    EngineVariation,
    PositionAnalysis,
    THREAT_RANK_CAPTURE,
    THREAT_RANK_CHECK,
    THREAT_RANK_MATE,
    detect_opponent_threat,
)


def analysis(fen: str, pv: tuple[str, ...], *, cp: int = 0) -> PositionAnalysis:
    variation = EngineVariation(
        multipv=1,
        score_white=chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE),
        pv=pv,
    )
    return PositionAnalysis(fen=fen, depth=10, nodes=1_000, variations=(variation,))


def analysis_multi(fen: str, pvs: tuple[tuple[str, ...], ...]) -> PositionAnalysis:
    variations = tuple(
        EngineVariation(
            multipv=index + 1,
            score_white=chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE),
            pv=pv,
        )
        for index, pv in enumerate(pvs)
    )
    return PositionAnalysis(fen=fen, depth=10, nodes=1_000, variations=variations)


# Black to move: the d6 pawn can capture the loose white queen on e5.
CAPTURE_FEN = "4k3/8/3p4/4Q3/8/8/8/4K3 b - - 0 1"
# Black to move: Ra2-a1 checks the white king on h1 along the first rank. The
# extra white pawn keeps the position non-terminal (K+R vs K is flagged as
# insufficient material by AtomicBoard, which would hide any threat).
CHECK_FEN = "4k3/8/8/8/8/8/r3P3/7K b - - 0 1"
# Black to move: Nb3xd2 captures next to the white king on e1, exploding it.
EXPLOSION_FEN = "4k3/8/8/8/8/1n6/3P4/4K3 b - - 0 1"
# Black to move with only a quiet king move available.
QUIET_FEN = "4k3/8/8/8/8/8/4P3/4K3 b - - 0 1"


def test_capture_is_detected_as_a_threat() -> None:
    threat = detect_opponent_threat(analysis(CAPTURE_FEN, ("d6e5",)))
    assert threat is not None
    assert threat.uci == "d6e5"
    assert threat.rank == THREAT_RANK_CAPTURE
    assert threat.reason == "capture"


def test_check_is_detected_and_outranks_a_capture() -> None:
    threat = detect_opponent_threat(analysis(CHECK_FEN, ("a2a1",)))
    assert threat is not None
    assert threat.uci == "a2a1"
    assert threat.rank == THREAT_RANK_CHECK
    assert threat.reason == "check"


def test_king_explosion_is_detected_as_the_top_threat() -> None:
    threat = detect_opponent_threat(analysis(EXPLOSION_FEN, ("b3d2",)))
    assert threat is not None
    assert threat.uci == "b3d2"
    assert threat.rank == THREAT_RANK_MATE
    assert threat.reason == "mate"


def test_most_dangerous_candidate_wins_regardless_of_engine_order() -> None:
    # MultiPV lists a quiet move first and a capture second; the capture is the
    # genuine threat and must be selected.
    candidate = analysis_multi(CAPTURE_FEN, (("e8d7", "d6e5"), ("d6e5",)))
    threat = detect_opponent_threat(candidate)
    assert threat is not None
    assert threat.uci == "d6e5"
    assert threat.rank == THREAT_RANK_CAPTURE


def test_quiet_position_produces_no_threat() -> None:
    assert detect_opponent_threat(analysis(QUIET_FEN, ("e8d7",))) is None


def test_excluded_move_is_never_shown_as_the_threat() -> None:
    # The only tactical candidate is excluded (it is the played move / solution).
    assert detect_opponent_threat(analysis(CAPTURE_FEN, ("d6e5",)), excluded=("d6e5",)) is None


def test_missing_analysis_never_invents_a_threat() -> None:
    empty = PositionAnalysis(fen=CAPTURE_FEN, depth=0, nodes=0, variations=())
    assert detect_opponent_threat(empty) is None


def test_terminal_position_has_no_threat() -> None:
    # Black king is already gone: the position is over, there is no reply to show.
    analysis_terminal = analysis("4K3/8/8/8/8/8/8/8 w - - 0 1", ("e8e7",))
    assert detect_opponent_threat(analysis_terminal) is None


def test_illegal_engine_move_is_ignored() -> None:
    # "e5e6" moves White's queen while it is Black to move, so it is not a legal
    # reply and must never be surfaced as a threat.
    candidate = analysis(CAPTURE_FEN, ("e5e6",))
    assert detect_opponent_threat(candidate) is None
