from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

import chess
import chess.variant


ATOMIC_RULE_ID = "atomic-explosion-v1"


def position_key(board: chess.variant.AtomicBoard) -> str:
    """Return a history-agnostic identity for the current Atomic board state."""
    identity = {
        "variant": board.uci_variant,
        "rules": ATOMIC_RULE_ID,
        "placement": board.board_fen(promoted=True),
        "promoted": format(board.promoted, "x"),
        "turn": "w" if board.turn else "b",
        "castling": format(board.clean_castling_rights(), "x"),
        "en_passant": (
            chess.square_name(board.ep_square)
            if board.ep_square is not None and board.has_legal_en_passant()
            else None
        ),
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class PositionContext:
    halfmove_clock: int
    fullmove_number: int
    repetition_count: int
    history_known: bool


def position_context(
    board: chess.variant.AtomicBoard,
    prior_keys: tuple[str, ...],
    *,
    history_known: bool,
) -> PositionContext:
    """Keep clock and repetition context separate from the aggregation key."""
    key = position_key(board)
    return PositionContext(
        halfmove_clock=board.halfmove_clock,
        fullmove_number=board.fullmove_number,
        repetition_count=1 + sum(previous == key for previous in prior_keys),
        history_known=history_known,
    )


@dataclass(frozen=True)
class ExplorerPosition:
    ply: int
    position_key: str
    fen: str
    played_move: str | None
    played_san: str | None
    halfmove_clock: int
    fullmove_number: int
    repetition_count: int
    history_known: bool
    first_occurrence: bool


def build_explorer_timeline(
    positions: list[tuple[int, str, str]],
    *,
    history_known: bool,
) -> tuple[ExplorerPosition, ...]:
    """Build every-ply context rows, including the final reached position."""
    timeline: list[ExplorerPosition] = []
    counts: dict[str, int] = {}

    def append_position(
        ply: int,
        board: chess.variant.AtomicBoard,
        played_move: str | None,
        played_san: str | None,
    ) -> None:
        key = position_key(board)
        context = PositionContext(
            halfmove_clock=board.halfmove_clock,
            fullmove_number=board.fullmove_number,
            repetition_count=counts.get(key, 0) + 1,
            history_known=history_known,
        )
        timeline.append(
            ExplorerPosition(
                ply=ply,
                position_key=key,
                fen=board.fen(),
                played_move=played_move,
                played_san=played_san,
                halfmove_clock=context.halfmove_clock,
                fullmove_number=context.fullmove_number,
                repetition_count=context.repetition_count,
                history_known=context.history_known,
                first_occurrence=key not in counts,
            )
        )
        counts[key] = context.repetition_count

    if not positions:
        return tuple(timeline)

    # Replay the moves from the initial position rather than re-parsing the
    # stored FEN of every ply. FEN round-trips are lossy for Atomic Chess:
    # python-chess omits an en-passant square when ``has_legal_en_passant()``
    # disagrees with the actual legal moves, so a board reconstructed from such
    # a FEN can reject a move the game legally played. Pushing the moves keeps
    # the transient en-passant square intact and is also far cheaper than
    # building a fresh board for every ply.
    board = chess.variant.AtomicBoard(positions[0][1])
    for move_ply, _fen, move_uci in positions:
        move = chess.Move.from_uci(move_uci)
        if move not in board.legal_moves:
            raise ValueError(f"Illegal move in Explorer timeline at ply {move_ply}: {move_uci}")
        san = board.san(move)
        append_position(max(0, move_ply - 1), board, move_uci, san)
        board.push(move)

    append_position(positions[-1][0], board, None, None)
    return tuple(timeline)
