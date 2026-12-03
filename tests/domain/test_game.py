from __future__ import annotations

import chess
import pytest

from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import AtomicRulesError


def test_new_session_starts_from_atomic_start_position() -> None:
    session = GameSession()

    assert session.fen() == chess.variant.AtomicBoard().fen()
    assert session.move_count == 0
    assert session.ply == 0
    assert not session.can_undo
    assert not session.can_redo


def test_play_records_before_and_after_positions() -> None:
    session = GameSession()

    record = session.play("e2e4")

    assert record.san == "e4"
    assert record.move_uci == "e2e4"
    assert record.mover == chess.WHITE
    assert record.before_fen == chess.variant.AtomicBoard().fen()
    assert record.after_fen == session.fen()
    assert session.ply == 1
    assert session.can_undo


def test_illegal_move_raises_without_changing_session() -> None:
    session = GameSession()

    with pytest.raises(AtomicRulesError):
        session.play("e2e5")

    assert session.ply == 0
    assert session.move_count == 0


def test_undo_redo_and_navigation_restore_exact_positions() -> None:
    session = GameSession()
    first = session.play("e2e4")
    second = session.play("e7e5")
    final_fen = session.fen()

    session.undo()
    assert session.ply == 1
    assert session.fen() == first.after_fen

    session.redo()
    assert session.ply == 2
    assert session.fen() == final_fen

    session.go_to_ply(0)
    assert session.ply == 0
    assert session.fen() == chess.variant.AtomicBoard().fen()

    session.go_to_ply(2)
    assert session.fen() == final_fen
    assert session.records[1].move_uci == second.move_uci


def test_playing_after_undo_discards_redo_branch() -> None:
    session = GameSession()
    session.play("e2e4")
    session.play("e7e5")
    session.undo()

    session.play("c7c5")

    assert not session.can_redo
    assert session.move_count == 2
    assert session.records[-1].move_uci == "c7c5"


def test_load_fen_and_restart_reset_history() -> None:
    session = GameSession()
    session.play("e2e4")
    fen = "4k3/8/8/8/8/8/4P3/4K3 w - - 0 1"

    session.load_fen(fen)
    assert session.fen() == fen
    assert session.move_count == 0

    session.play("e2e4")
    session.restart()
    assert session.fen() == chess.variant.AtomicBoard().fen()
    assert session.move_count == 0


def test_atomic_capture_record_exposes_explosion_area() -> None:
    session = GameSession()
    session.load_fen("4k3/8/8/8/3p4/4P3/8/4K3 w - - 0 1")

    record = session.play("e3d4")

    assert chess.D4 in record.explosion_squares
    assert chess.C3 in record.explosion_squares
    assert chess.E5 in record.explosion_squares
    assert len(record.explosion_squares) == 9


def test_out_of_range_navigation_raises() -> None:
    session = GameSession()

    with pytest.raises(AtomicRulesError):
        session.go_to_ply(1)
