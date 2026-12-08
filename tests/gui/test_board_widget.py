from __future__ import annotations

import chess
import chess.variant
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest

from atomic_lab.gui.board_widget import BoardWidget


def test_click_to_move_emits_legal_uci(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard())

    QTest.mouseClick(widget, Qt.LeftButton, pos=widget.square_center(chess.E2).toPoint())
    assert widget.selected_square == chess.E2

    with qtbot.waitSignal(widget.move_played, timeout=1000) as blocker:
        QTest.mouseClick(widget, Qt.LeftButton, pos=widget.square_center(chess.E4).toPoint())

    assert blocker.args == ["e2e4"]


def test_illegal_destination_does_not_emit_move(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard())

    QTest.mouseClick(widget, Qt.LeftButton, pos=widget.square_center(chess.E2).toPoint())
    with qtbot.assertNotEmitted(widget.move_played):
        QTest.mouseClick(widget, Qt.LeftButton, pos=widget.square_center(chess.E5).toPoint())

    assert widget.selected_square == chess.E2


def test_flipped_board_maps_clicks_to_rendered_square(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard())
    widget.set_orientation(chess.BLACK)

    QTest.mouseClick(widget, Qt.LeftButton, pos=widget.square_center(chess.E2).toPoint())

    assert widget.selected_square == chess.E2


def test_arrow_endpoints_match_square_centers_after_flip_and_resize(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    move = chess.Move.from_uci("e2e4")
    for size, orientation in (
        ((420, 540), chess.WHITE),
        ((700, 500), chess.WHITE),
        ((620, 620), chess.BLACK),
        ((960, 720), chess.BLACK),
    ):
        widget.resize(*size)
        widget.set_orientation(orientation)
        start, end = widget.arrow_endpoints(move)
        assert start == widget.square_center(move.from_square)
        assert end == widget.square_center(move.to_square)
        assert start != end


def test_explorer_board_navigation_keys_only_when_enabled(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.setFocus()

    with qtbot.assertNotEmitted(widget.navigation_requested):
        QTest.keyClick(widget, Qt.Key.Key_Left)

    widget.explorer_navigation_enabled = True
    with qtbot.waitSignal(widget.navigation_requested, timeout=1000) as blocker:
        QTest.keyClick(widget, Qt.Key.Key_Left)
    assert blocker.args == ["previous"]
    with qtbot.waitSignal(widget.navigation_requested, timeout=1000) as blocker:
        QTest.keyClick(widget, Qt.Key.Key_Right)
    assert blocker.args == ["next"]
    with qtbot.waitSignal(widget.navigation_requested, timeout=1000) as blocker:
        QTest.keyClick(widget, Qt.Key.Key_Home)
    assert blocker.args == ["first"]
    with qtbot.waitSignal(widget.navigation_requested, timeout=1000) as blocker:
        QTest.keyClick(widget, Qt.Key.Key_End)
    assert blocker.args == ["last"]


def test_explosion_and_best_move_are_exposed_for_rendering(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard())

    widget.set_best_move("e2e4")
    widget.show_explosion((chess.D4, chess.E4))

    assert widget.best_move == "e2e4"
    assert set(widget.explosion_squares) == {chess.D4, chess.E4}
    widget.grab()


def test_drag_tracks_ghost_piece_and_emits_move_on_legal_drop(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard())
    source = widget.square_center(chess.E2).toPoint()
    target = widget.square_center(chess.E4).toPoint()

    QTest.mousePress(widget, Qt.LeftButton, pos=source)
    QTest.mouseMove(widget, target)
    assert widget.dragging is True
    assert widget.drag_piece == chess.Piece(chess.PAWN, chess.WHITE)
    assert widget.drag_position == QPointF(target)
    widget.grab()

    with qtbot.waitSignal(widget.move_played, timeout=1000) as blocker:
        QTest.mouseRelease(widget, Qt.LeftButton, pos=target)

    assert blocker.args == ["e2e4"]
    assert widget.dragging is False
    assert widget.drag_piece is None
    assert widget.drag_position is None


def test_drag_outside_board_cancels_and_resets_state(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard())
    source = widget.square_center(chess.E2).toPoint()
    outside = QPoint(2, 2)

    QTest.mousePress(widget, Qt.LeftButton, pos=source)
    QTest.mouseMove(widget, outside)
    with qtbot.assertNotEmitted(widget.move_played):
        QTest.mouseRelease(widget, Qt.LeftButton, pos=outside)

    assert widget.dragging is False
    assert widget.drag_piece is None
    assert widget.drag_position is None
    assert widget.selected_square is None


def test_escape_cancels_active_drag(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard())
    source = widget.square_center(chess.E2).toPoint()
    target = widget.square_center(chess.E4).toPoint()

    QTest.mousePress(widget, Qt.LeftButton, pos=source)
    QTest.mouseMove(widget, target)
    QTest.keyPress(widget, Qt.Key.Key_Escape)

    assert widget.dragging is False
    assert widget.drag_piece is None
    assert widget.selected_square is None


def test_promotion_cancel_keeps_selection_and_does_not_emit(qtbot, monkeypatch) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard("7k/P7/8/8/8/8/8/7K w - - 0 1"))
    monkeypatch.setattr(widget, "_choose_promotion", lambda: None)

    QTest.mouseClick(widget, Qt.LeftButton, pos=widget.square_center(chess.A7).toPoint())
    with qtbot.assertNotEmitted(widget.move_played):
        QTest.mouseClick(widget, Qt.LeftButton, pos=widget.square_center(chess.A8).toPoint())

    assert widget.selected_square == chess.A7


def test_promotion_choice_emits_selected_promotion_uci(qtbot, monkeypatch) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard("7k/P7/8/8/8/8/8/7K w - - 0 1"))
    monkeypatch.setattr(widget, "_choose_promotion", lambda: chess.KNIGHT)

    QTest.mouseClick(widget, Qt.LeftButton, pos=widget.square_center(chess.A7).toPoint())
    with qtbot.waitSignal(widget.move_played, timeout=1000) as blocker:
        QTest.mouseClick(widget, Qt.LeftButton, pos=widget.square_center(chess.A8).toPoint())

    assert blocker.args == ["a7a8n"]


def test_drag_promotion_emits_selected_promotion_uci(qtbot, monkeypatch) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard("7k/P7/8/8/8/8/8/7K w - - 0 1"))
    monkeypatch.setattr(widget, "_choose_promotion", lambda: chess.KNIGHT)
    source = widget.square_center(chess.A7).toPoint()
    target = widget.square_center(chess.A8).toPoint()

    QTest.mousePress(widget, Qt.LeftButton, pos=source)
    QTest.mouseMove(widget, target)
    with qtbot.waitSignal(widget.move_played, timeout=1000) as blocker:
        QTest.mouseRelease(widget, Qt.LeftButton, pos=target)

    assert blocker.args == ["a7a8n"]


def test_disabling_interaction_resets_drag_state(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.resize(480, 480)
    widget.set_board(chess.variant.AtomicBoard())
    source = widget.square_center(chess.E2).toPoint()
    target = widget.square_center(chess.E4).toPoint()

    QTest.mousePress(widget, Qt.LeftButton, pos=source)
    QTest.mouseMove(widget, target)
    widget.set_interactive(False)

    assert widget.dragging is False
    assert widget.drag_piece is None
    assert widget.selected_square is None
