from __future__ import annotations

from dataclasses import dataclass

import chess
import chess.variant

from atomic_lab.domain.rules import AtomicRulesError, board_from_fen, new_board


@dataclass(frozen=True)
class MoveRecord:
    ply: int
    mover: chess.Color
    move_uci: str
    san: str
    before_fen: str
    after_fen: str
    explosion_squares: tuple[chess.Square, ...] = ()


def explosion_squares_for(
    board: chess.variant.AtomicBoard, move: chess.Move
) -> tuple[chess.Square, ...]:
    """The 3x3 neighbourhood detonated by an Atomic capture, or () for a quiet move."""
    if not board.is_capture(move):
        return ()
    target_file = chess.square_file(move.to_square)
    target_rank = chess.square_rank(move.to_square)
    squares: list[chess.Square] = []
    for file in range(max(0, target_file - 1), min(7, target_file + 1) + 1):
        for rank in range(max(0, target_rank - 1), min(7, target_rank + 1) + 1):
            squares.append(chess.square(file, rank))
    return tuple(squares)


class GameSession:
    def __init__(self, board: chess.variant.AtomicBoard | None = None) -> None:
        initial = board.copy() if board is not None else new_board()
        self._boards: list[chess.variant.AtomicBoard] = [initial]
        self._moves: list[chess.Move] = []
        self._records: list[MoveRecord] = []
        self._cursor = 0

    @property
    def board(self) -> chess.variant.AtomicBoard:
        return self._boards[self._cursor].copy()

    @property
    def initial_fen(self) -> str:
        return self._boards[0].fen()

    @property
    def records(self) -> tuple[MoveRecord, ...]:
        return tuple(self._records)

    @property
    def move_count(self) -> int:
        return len(self._moves)

    @property
    def ply(self) -> int:
        return self._cursor

    @property
    def can_undo(self) -> bool:
        return self._cursor > 0

    @property
    def can_redo(self) -> bool:
        return self._cursor < len(self._moves)

    @property
    def legal_moves(self) -> tuple[chess.Move, ...]:
        return tuple(self._boards[self._cursor].legal_moves)

    def fen(self) -> str:
        return self._boards[self._cursor].fen()

    def play(self, move: chess.Move | str) -> MoveRecord:
        board = self._boards[self._cursor]
        parsed = chess.Move.from_uci(move) if isinstance(move, str) else move
        if parsed not in board.legal_moves:
            raise AtomicRulesError(f"Illegal Atomic Chess move: {parsed.uci()}")

        before_fen = board.fen()
        mover = board.turn
        san = board.san(parsed)
        explosion_squares = explosion_squares_for(board, parsed)

        next_board = board.copy()
        next_board.push(parsed)
        self._boards = self._boards[: self._cursor + 1]
        self._moves = self._moves[: self._cursor]
        self._records = self._records[: self._cursor]
        self._boards.append(next_board)
        self._moves.append(parsed)
        self._records.append(
            MoveRecord(
                ply=self._cursor + 1,
                mover=mover,
                move_uci=parsed.uci(),
                san=san,
                before_fen=before_fen,
                after_fen=next_board.fen(),
                explosion_squares=explosion_squares,
            )
        )
        self._cursor += 1
        return self._records[-1]

    def undo(self) -> None:
        if not self.can_undo:
            raise AtomicRulesError("No move to undo")
        self._cursor -= 1

    def redo(self) -> None:
        if not self.can_redo:
            raise AtomicRulesError("No move to redo")
        self._cursor += 1

    def go_to_ply(self, ply: int) -> None:
        if ply < 0 or ply >= len(self._boards):
            raise AtomicRulesError(f"Ply out of range: {ply}")
        self._cursor = ply

    def load_fen(self, fen: str) -> None:
        self._boards = [board_from_fen(fen)]
        self._moves = []
        self._records = []
        self._cursor = 0

    def restart(self) -> None:
        self.load_fen(new_board().fen())
