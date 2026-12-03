from __future__ import annotations

import chess

from atomic_lab.domain.analysis import MoveAssessment
from atomic_lab.domain.rules import board_from_fen


def _ends_game(board: chess.variant.AtomicBoard, move: chess.Move) -> bool:
    candidate = board.copy()
    candidate.push(move)
    return candidate.is_variant_end()


def _allows_king_explosion(board: chess.variant.AtomicBoard) -> bool:
    for move in board.legal_moves:
        candidate = board.copy()
        candidate.push(move)
        if candidate.is_variant_win():
            return True
    return False


def categorize_mistake(assessment: MoveAssessment, ply: int) -> str | None:
    if assessment.eval_loss < 75:
        return None
    board = board_from_fen(assessment.before.fen)
    played = chess.Move.from_uci(assessment.played_move)
    best = chess.Move.from_uci(assessment.best_move)

    if assessment.eval_before_mover >= 150:
        return "squandered_advantage"
    if _ends_game(board, best):
        return "missed_atomic_tactic"
    after = board.copy()
    after.push(played)
    if _allows_king_explosion(after):
        return "king_explosion_risk"
    if board.is_capture(best) or board.gives_check(best):
        return "missed_atomic_tactic"
    if board.is_capture(played):
        return "bad_capture"
    if ply <= 10:
        return "opening_development"
    return "positional_play"
