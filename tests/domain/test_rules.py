from __future__ import annotations

import io

import chess
import chess.pgn
import pytest

from atomic_lab.domain.rules import (
    AtomicRulesError,
    board_from_fen,
    classify_winning_chance_loss,
    mate_kind,
    mover_score_to_white,
    new_board,
    score_to_mover,
    score_to_white,
    win_percent,
    winning_chances,
)


def test_new_board_is_atomic_board() -> None:
    board = new_board()

    assert isinstance(board, chess.variant.AtomicBoard)
    assert board.fen() == chess.variant.AtomicBoard().fen()


@pytest.mark.parametrize(
    ("score", "mover", "expected_white"),
    (
        (250, chess.WHITE, 250),
        (250, chess.BLACK, -250),
        (-250, chess.WHITE, -250),
        (-250, chess.BLACK, 250),
        (997_000, chess.BLACK, -997_000),
        (-998_000, chess.BLACK, 998_000),
    ),
)
def test_mover_relative_centipawn_and_mate_values_normalize_to_white(
    score: int, mover: chess.Color, expected_white: int
) -> None:
    assert mover_score_to_white(score, mover) == expected_white


def test_capture_explodes_adjacent_non_pawns_but_spares_pawns() -> None:
    board = board_from_fen("4k3/8/2p1P3/8/2rp4/4P3/8/4K3 w - - 0 1")

    board.push_san("exd4")

    assert board.piece_at(chess.D4) is None
    assert board.piece_at(chess.C4) is None
    assert board.piece_at(chess.E3) is None
    assert board.piece_at(chess.C6) == chess.Piece(chess.PAWN, chess.BLACK)
    assert board.piece_at(chess.E6) == chess.Piece(chess.PAWN, chess.WHITE)


def test_en_passant_explosion_removes_adjacent_non_pawns() -> None:
    board = board_from_fen("4k3/2p2p2/4N3/2rpP3/8/8/8/4K3 w - d6 0 2")

    board.push(chess.Move.from_uci("e5d6"))

    assert board.piece_at(chess.D6) is None
    assert board.piece_at(chess.D5) is None
    assert board.piece_at(chess.E5) is None
    assert board.piece_at(chess.C5) is None
    assert board.piece_at(chess.E6) is None
    assert board.piece_at(chess.C7) == chess.Piece(chess.PAWN, chess.BLACK)
    assert board.piece_at(chess.F7) == chess.Piece(chess.PAWN, chess.BLACK)


def test_atomic_kings_may_be_adjacent_but_cannot_capture() -> None:
    board = board_from_fen("8/8/8/8/4k3/8/4K3/8 w - - 0 1")

    assert board.is_legal(chess.Move.from_uci("e2e3"))

    adjacent = board_from_fen("8/8/8/8/4k3/4K3/8/8 w - - 0 1")
    assert not adjacent.is_legal(chess.Move.from_uci("e3e4"))


def test_atomic_castling_moves_king_and_rook() -> None:
    board = board_from_fen("4k3/8/8/8/8/8/8/R3K2R w KQ - 0 1")

    board.push_san("O-O")

    assert board.piece_at(chess.G1) == chess.Piece(chess.KING, chess.WHITE)
    assert board.piece_at(chess.F1) == chess.Piece(chess.ROOK, chess.WHITE)
    assert board.piece_at(chess.H1) is None


def test_king_explosion_is_a_terminal_win() -> None:
    board = board_from_fen("4k3/3p4/8/8/8/8/8/3R2K1 w - - 0 1")

    board.push_san("Rxd7")

    assert board.is_variant_end()
    assert board.outcome() is not None
    assert board.outcome().winner == chess.WHITE


def test_atomic_checkmate_is_detected() -> None:
    board = board_from_fen("7k/6Q1/5K2/8/8/8/8/8 b - - 0 1")

    assert board.is_check()
    assert board.is_checkmate()
    assert board.outcome() is not None
    assert board.outcome().winner == chess.WHITE


def test_invalid_fen_raises_domain_error() -> None:
    with pytest.raises(AtomicRulesError):
        board_from_fen("not a fen")


def test_pgn_round_trip_preserves_atomic_variant_and_moves() -> None:
    game = chess.pgn.Game()
    game.headers["Variant"] = "Atomic"
    board = new_board()
    node = game
    for san in ("e4", "e5", "Nf3", "Nc6"):
        node = node.add_variation(board.parse_san(san))
        board.push(node.move)

    exported = io.StringIO()
    print(game, file=exported)
    imported = chess.pgn.read_game(io.StringIO(exported.getvalue()))

    assert imported is not None
    assert imported.headers["Variant"] == "Atomic"
    assert isinstance(imported.board(), chess.variant.AtomicBoard)
    assert [move.uci() for move in imported.mainline_moves()] == [
        "e2e4",
        "e7e5",
        "g1f3",
        "b8c6",
    ]


@pytest.mark.parametrize(
    ("white_score", "turn", "expected"),
    [
        (chess.engine.PovScore(chess.engine.Cp(120), chess.WHITE), chess.WHITE, 120),
        (chess.engine.Cp(120), chess.WHITE, 120),
        (chess.engine.Cp(80), chess.BLACK, 80),
    ],
)
def test_score_to_mover_normalizes_perspective(
    white_score: chess.engine.PovScore | chess.engine.Score,
    turn: chess.Color,
    expected: int,
) -> None:
    assert score_to_mover(white_score, turn) == expected


def test_score_to_white_normalizes_perspective() -> None:
    assert score_to_white(chess.engine.Cp(90), chess.BLACK) == -90
    assert score_to_white(chess.engine.PovScore(chess.engine.Cp(90), chess.WHITE), chess.BLACK) == 90


@pytest.mark.parametrize(
    ("loss", "expected"),
    [
        (0.0, None),
        (0.0999, None),
        (0.10, "inaccuracy"),
        (0.15, "inaccuracy"),
        (0.1999, "inaccuracy"),
        (0.20, "mistake"),
        (0.25, "mistake"),
        (0.2999, "mistake"),
        (0.30, "blunder"),
        (0.45, "blunder"),
        (1.0, "blunder"),
        (-0.5, None),
    ],
)
def test_classify_winning_chance_loss_thresholds(loss: float, expected: str | None) -> None:
    # Thresholds are the documented Lichess values on the raw -1..+1 scale:
    # 0.10 -> 5pp, 0.20 -> 10pp, 0.30 -> 15pp. Below 0.10 Lichess emits no advice.
    assert classify_winning_chance_loss(loss) == expected


def test_winning_chances_is_zero_at_balance() -> None:
    assert winning_chances(0) == 0.0
    assert win_percent(0) == pytest.approx(50.0)


def test_winning_chances_is_signed_by_advantage() -> None:
    assert winning_chances(300) > 0
    assert winning_chances(-300) < 0
    assert winning_chances(300) > winning_chances(100) > 0


def test_winning_chances_is_antisymmetric() -> None:
    for cp in (0, 50, 137, 500, 1000):
        assert winning_chances(-cp) == pytest.approx(-winning_chances(cp))


def test_winning_chances_clamps_centipawns() -> None:
    # Mate scores arrive as huge values; they must saturate at +/-1000 cp.
    assert winning_chances(1_000_000) == winning_chances(1000)
    assert winning_chances(-1_000_000) == winning_chances(-1000)
    # The documented Lichess conversion value at the clamp boundary.
    assert winning_chances(1000) == pytest.approx(0.9508, abs=1e-4)


def test_win_percent_matches_documented_formula() -> None:
    for cp in (-400, -37, 0, 88, 250):
        assert win_percent(cp) == pytest.approx(50.0 + 50.0 * winning_chances(cp))


def test_mate_kind_reads_signed_mate_scores() -> None:
    assert mate_kind(chess.engine.Cp(120)) == "cp"
    assert mate_kind(chess.engine.Mate(4)) == "mate_for"
    assert mate_kind(chess.engine.MateGiven) == "mate_for"
    assert mate_kind(chess.engine.Mate(-3)) == "mate_against"
    # Mate(0) means "we are mated" and must not be mistaken for a winning mate.
    assert mate_kind(chess.engine.Mate(0)) == "mate_against"
