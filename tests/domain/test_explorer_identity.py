from __future__ import annotations

import chess
import chess.variant

from atomic_lab.domain.explorer import position_context, position_key


def _with_fen_fields(board: chess.variant.AtomicBoard, *, halfmove: int, fullmove: int):
    fields = board.fen().split()
    fields[4] = str(halfmove)
    fields[5] = str(fullmove)
    return chess.variant.AtomicBoard(" ".join(fields))


def test_position_key_ignores_halfmove_and_fullmove_clocks() -> None:
    board = chess.variant.AtomicBoard()
    other_clocks = _with_fen_fields(board, halfmove=87, fullmove=42)

    assert position_key(board) == position_key(other_clocks)
    assert position_context(board, (), history_known=True).halfmove_clock == 0
    assert position_context(other_clocks, (), history_known=True).halfmove_clock == 87
    assert position_context(other_clocks, (), history_known=True).fullmove_number == 42


def test_position_key_includes_side_to_move_and_castling_rights() -> None:
    board = chess.variant.AtomicBoard()
    black_to_move = board.copy()
    black_to_move.turn = chess.BLACK
    no_castling = board.copy()
    no_castling.castling_rights = chess.BB_EMPTY

    assert position_key(board) != position_key(black_to_move)
    assert position_key(board) != position_key(no_castling)


def test_position_key_includes_variant_and_promoted_piece_state() -> None:
    atomic = chess.variant.AtomicBoard()
    standard = chess.Board()
    promoted = chess.variant.AtomicBoard(
        "4k3/8/8/8/8/8/8/4K2Q~ w - - 0 1"
    )
    unpromoted = chess.variant.AtomicBoard(
        "4k3/8/8/8/8/8/8/4K2Q w - - 0 1"
    )

    assert position_key(atomic) != position_key(standard)
    assert position_key(promoted) != position_key(unpromoted)


def test_position_key_includes_legally_available_en_passant() -> None:
    without_ep = chess.variant.AtomicBoard(
        "rnbqkbnr/pppppppp/8/8/3pP3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 2"
    )
    with_ep = chess.variant.AtomicBoard(
        "rnbqkbnr/pppppppp/8/8/3pP3/8/PPPP1PPP/RNBQKBNR b KQkq e3 0 2"
    )

    assert with_ep.has_legal_en_passant()
    assert position_key(without_ep) != position_key(with_ep)

    unavailable_ep = chess.variant.AtomicBoard(
        "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq e3 0 2"
    )
    unavailable_without_ep = chess.variant.AtomicBoard(
        "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 2"
    )
    assert not unavailable_ep.has_legal_en_passant()
    assert position_key(unavailable_ep) == position_key(unavailable_without_ep)


def test_position_context_retains_repetition_history_separately() -> None:
    board = chess.variant.AtomicBoard()
    key = position_key(board)
    context = position_context(board, (key, key), history_known=False)

    assert context.repetition_count == 3
    assert not context.history_known
