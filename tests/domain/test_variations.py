from __future__ import annotations

import chess
import pytest

from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import AtomicRulesError
from atomic_lab.domain.variations import VariationTree, mainline_fen_at


def _mainline() -> GameSession:
    session = GameSession()
    for uci in ("e2e4", "e7e5", "g1f3"):
        session.play(uci)
    return session


def test_variation_play_does_not_touch_the_mainline() -> None:
    mainline = _mainline()
    tree = VariationTree(mainline)
    original_fen = mainline.fen()
    original_count = mainline.move_count

    branch = tree.start_variation(base_ply=2)
    record = tree.play("b1c3")

    assert record.move_uci == "b1c3"
    assert branch.move_count == 1
    assert mainline.move_count == original_count
    assert mainline.fen() == original_fen


def test_variation_starts_from_the_selected_mainline_position() -> None:
    mainline = _mainline()
    tree = VariationTree(mainline)

    branch = tree.start_variation(base_ply=2)

    assert branch.base_fen == mainline_fen_at(mainline, 2)
    assert branch.session.fen() == branch.base_fen
    # The branch inherits the side to move of the chosen mainline position.
    assert branch.session.board.turn == chess.WHITE


def test_illegal_variation_move_is_rejected_without_change() -> None:
    mainline = _mainline()
    tree = VariationTree(mainline)
    branch = tree.start_variation(base_ply=0)

    with pytest.raises(AtomicRulesError):
        tree.play("e2e5")

    assert branch.move_count == 0


def test_multiple_moves_form_a_valid_branch() -> None:
    mainline = _mainline()
    tree = VariationTree(mainline)
    tree.start_variation(base_ply=0)

    tree.play("d2d4")
    tree.play("d7d5")
    tree.play("c2c4")

    session = tree.active_session()
    assert session.move_count == 3
    assert [record.move_uci for record in session.records] == ["d2d4", "d7d5", "c2c4"]
    assert session.fen() == session.board.fen()


def test_different_positions_have_independent_branches() -> None:
    mainline = _mainline()
    tree = VariationTree(mainline)

    first = tree.start_variation(base_ply=0)
    tree.play("d2d4")
    second = tree.start_variation(base_ply=2)
    tree.play("b1c3")

    assert first.move_count == 1
    assert second.move_count == 1
    assert first.records[0].move_uci == "d2d4"
    assert second.records[0].move_uci == "b1c3"
    assert first.base_fen != second.base_fen


def test_switching_between_mainline_and_variations_restores_state() -> None:
    mainline = _mainline()
    tree = VariationTree(mainline)
    mainline_fen = mainline.fen()

    branch = tree.start_variation(base_ply=1)
    tree.play("d7d5")
    variation_fen = branch.session.fen()

    tree.return_to_mainline()
    assert tree.is_variation_active() is False
    assert tree.active_session() is mainline
    assert mainline.fen() == mainline_fen

    tree.select(branch.id)
    assert tree.is_variation_active() is True
    assert tree.active_session() is branch.session
    assert tree.active_session().fen() == variation_fen


def test_discard_active_if_empty_removes_an_unused_branch() -> None:
    mainline = _mainline()
    tree = VariationTree(mainline)

    branch = tree.start_variation(base_ply=0)
    assert tree.has_variations() is True

    tree.discard_active_if_empty()

    assert tree.has_variations() is False
    assert tree.get(branch.id) is None
    assert tree.active_session() is mainline


def test_mainline_fen_at_clamps_out_of_range_plies() -> None:
    mainline = _mainline()

    assert mainline_fen_at(mainline, -5) == mainline.initial_fen
    assert mainline_fen_at(mainline, 99) == mainline.records[-1].after_fen
