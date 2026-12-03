from __future__ import annotations

from pathlib import Path

import chess
import chess.engine
import chess.variant
import pytest

from atomic_lab.domain.analysis import EngineDiagnostic, EngineVariation, PositionAnalysis
from atomic_lab.engine.uci import (
    EngineError,
    EngineSettings,
    InfoUpdate,
    UCIEngine,
    legal_pv_prefix,
    strip_castling_rights,
    validate_atomic_pv,
)


class _StubEngine(UCIEngine):
    """UCIEngine stand-in that returns canned engine output (no real process)."""

    def __init__(self, bestmove, updates) -> None:
        super().__init__(Path("does-not-exist.exe"))
        self._canned_bestmove = bestmove
        self._canned_updates = dict(updates)
        self.calls: list[int] = []
        self.atomic_verified = True
        self.nnue_verified = True

    def start(self) -> "_StubEngine":
        return self

    def _run_search(
        self,
        board,
        engine_fen: str,
        settings: EngineSettings,
        cancel_event,
        on_info,
    ):
        self.calls.append(1)
        return self._canned_bestmove, dict(self._canned_updates)


def _info(multipv: int, pv: tuple[str, ...], depth: int = 5, cp: int = 20) -> InfoUpdate:
    return InfoUpdate(
        depth=depth,
        nodes=100,
        multipv=multipv,
        score=chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE),
        pv=pv,
    )


def _board() -> chess.variant.AtomicBoard:
    return chess.variant.AtomicBoard()


def test_legal_pv_prefix_preserves_valid_prefix() -> None:
    board = _board()
    assert legal_pv_prefix(board, ("e2e4", "e7e5", "e1g1")) == ("e2e4", "e7e5")


def test_legal_pv_prefix_illegal_first_move_is_empty() -> None:
    board = _board()
    assert legal_pv_prefix(board, ("e1g1", "e7e5")) == ()


def test_validate_atomic_pv_rejects_castling() -> None:
    board = _board()
    assert validate_atomic_pv(board, ("e2e4",)) is True
    assert validate_atomic_pv(board, ("e1g1",)) is False


def test_strip_castling_rights_clears_castling_field() -> None:
    fen = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
    assert strip_castling_rights(fen) == "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w - - 0 1"


def test_strip_castling_rights_preserves_side_to_move() -> None:
    # The side-to-move field (index 1) must be preserved; only castling (index 2)
    # is cleared. A Black-to-move position must stay Black-to-move.
    fen = "rnbqkbnr/pppppppp/8/8/3P4/8/PPP1PPPP/RNBQKBNR b KQkq - 0 1"
    assert strip_castling_rights(fen) == "rnbqkbnr/pppppppp/8/8/3P4/8/PPP1PPPP/RNBQKBNR b - - 0 1"


def test_analyse_pv_with_invalid_continuation_preserves_legal_prefix() -> None:
    # PV starts legal but contains an illegal continuation (castling). The valid
    # prefix must be preserved and the analysis must not fail.
    engine = _StubEngine(
        bestmove="e2e4",
        updates={1: _info(1, ("e2e4", "e7e5", "e1g1"))},
    )
    result = engine.analyse(_board().fen(), EngineSettings(depth=5, multipv=3))

    assert result.analysis_complete is True
    assert len(result.variations) == 1
    assert result.variations[0].multipv == 1
    assert result.variations[0].pv == ("e2e4", "e7e5")
    assert result.best_move == "e2e4"
    assert result.diagnostic is not None
    assert result.diagnostic.failure_type == "illegal_continuation"


def test_analyse_invalid_secondary_multipv_is_discarded() -> None:
    # Multipv 2 has an illegal first move; it must be discarded without aborting
    # the analysis when a valid alternative (multipv 1) remains.
    engine = _StubEngine(
        bestmove="e2e4",
        updates={
            1: _info(1, ("e2e4",), cp=30),
            2: _info(2, ("e1g1", "e7e5"), cp=10),
        },
    )
    result = engine.analyse(_board().fen(), EngineSettings(depth=5, multipv=3))

    assert result.analysis_complete is True
    assert {v.multipv for v in result.variations} == {1}
    assert result.variations[0].pv == ("e2e4",)
    assert result.diagnostic is not None
    assert "discarded multipv 2" in result.diagnostic.note


def test_analyse_illegal_first_engine_move_is_not_accepted() -> None:
    # The engine's reported bestmove is castling (illegal in Atomic). It must be
    # retried, diagnosed, and never accepted as the position's best move.
    engine = _StubEngine(
        bestmove="e1g1",
        updates={1: _info(1, ("e1g1", "e7e5"))},
    )
    result = engine.analyse(_board().fen(), EngineSettings(depth=5, multipv=3))

    assert result.analysis_complete is False
    assert result.variations == ()
    assert result.diagnostic is not None
    assert result.diagnostic.failure_type == "illegal_first_move"
    assert result.diagnostic.raw_bestmove == "e1g1"
    assert _board().fen() in result.diagnostic.note
    assert engine.calls == [1, 1]


def test_analyse_illegal_bestmove_recovers_on_retry() -> None:
    # First attempt returns an illegal bestmove; the retry returns a legal one,
    # so the position is still evaluated (retry-safe).
    call_count = 0

    def _run_search(board, engine_fen, settings, cancel_event, on_info):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return "e1g1", {1: _info(1, ("e1g1",))}
        return "e2e4", {1: _info(1, ("e2e4",))}

    engine = _StubEngine(bestmove="e1g1", updates={1: _info(1, ("e1g1",))})
    engine._run_search = _run_search  # type: ignore[method-assign]
    result = engine.analyse(_board().fen(), EngineSettings(depth=5, multipv=3))

    assert result.analysis_complete is True
    assert result.best_move == "e2e4"
    assert result.variations[0].pv == ("e2e4",)


def test_analyse_terminal_position_returns_empty_complete() -> None:
    engine = _StubEngine(bestmove="(none)", updates={})
    import chess.variant as variant

    original = variant.AtomicBoard.is_game_over
    variant.AtomicBoard.is_game_over = lambda self: True
    try:
        result = engine.analyse(_board().fen(), EngineSettings(depth=5, multipv=3))
    finally:
        variant.AtomicBoard.is_game_over = original

    assert result.analysis_complete is True
    assert result.variations == ()


# --- Castling must be preserved, not stripped (Atomic supports castling) ---

_CASTLE_FEN = "4k3/8/8/8/8/8/5PPP/4K2R w K - 0 1"  # e1g1 is legally available


class _CapturingStubEngine(_StubEngine):
    """Stub that records the engine FEN it was asked to search."""

    def __init__(self, bestmove, updates) -> None:
        super().__init__(bestmove, updates)
        self.engine_fens: list[str] = []

    def _run_search(self, board, engine_fen, settings, cancel_event, on_info):
        self.engine_fens.append(engine_fen)
        return self._canned_bestmove, dict(self._canned_updates)


def test_analyse_preserves_castling_rights_in_engine_fen() -> None:
    # The engine must receive the FEN verbatim (KQkq intact) so that legal
    # castling moves are not discarded.
    engine = _CapturingStubEngine(
        bestmove="e1g1",
        updates={1: _info(1, ("e1g1",))},
    )
    result = engine.analyse(_CASTLE_FEN, EngineSettings(depth=5, multipv=3))

    assert engine.engine_fens == [_CASTLE_FEN]
    assert result.analysis_complete is True
    assert result.best_move == "e1g1"


def test_analyse_accepts_legal_castling_bestmove() -> None:
    # A legal castling bestmove must be accepted (not treated as non-Atomic).
    engine = _StubEngine(
        bestmove="e1g1",
        updates={1: _info(1, ("e1g1",))},
    )
    result = engine.analyse(_CASTLE_FEN, EngineSettings(depth=5, multipv=3))

    assert result.analysis_complete is True
    assert result.best_move == "e1g1"
    assert result.variations[0].pv == ("e1g1",)
    # No diagnostic: a legal castling move is not an error.
    assert result.diagnostic is None

