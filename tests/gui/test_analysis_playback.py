from __future__ import annotations

import chess
import chess.engine
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.storage.database import Database


def _open_page(qtbot, tmp_path):
    database = Database(tmp_path / "analysis-playback.db")
    database.migrate()
    page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
    qtbot.addWidget(page)
    page._request_analysis = lambda *_args, **_kwargs: None
    page.resize(1100, 720)
    page.show()
    qtbot.waitExposed(page)
    return database, page


def _click_move(page: AnalysisPage, source: chess.Square, target: chess.Square) -> None:
    assert page.board_widget.interactive
    QTest.mouseClick(
        page.board_widget,
        Qt.MouseButton.LeftButton,
        pos=page.board_widget.square_center(source).toPoint(),
    )
    QTest.mouseClick(
        page.board_widget,
        Qt.MouseButton.LeftButton,
        pos=page.board_widget.square_center(target).toPoint(),
    )


def _analysis_for(page: AnalysisPage, move_uci: str) -> PositionAnalysis:
    return PositionAnalysis(
        fen=page.session.fen(),
        depth=1,
        nodes=1,
        variations=(
            EngineVariation(
                1,
                chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE),
                (move_uci,),
            ),
        ),
    )


@pytest.mark.parametrize("selected_color", [1, 2], ids=["white", "black"])
def test_selected_color_allows_manual_moves_for_both_sides_when_computer_is_off(
    qtbot, tmp_path, selected_color
) -> None:
    with _database_and_page(qtbot, tmp_path) as (database, page):
        page.play_as.setCurrentIndex(selected_color)
        assert not page.play_vs_computer.isChecked()
        assert page.board_widget.interactive

        _click_move(page, chess.E2, chess.E4)
        assert page.session.records[-1].move_uci == "e2e4"
        assert page.board_widget.interactive

        _click_move(page, chess.E7, chess.E5)
        assert [record.move_uci for record in page.session.records] == ["e2e4", "e7e5"]
        assert page.board_widget.interactive


def test_computer_plays_opposite_color_and_input_returns_after_its_move(
    qtbot, tmp_path
) -> None:
    with _database_and_page(qtbot, tmp_path) as (_database, page):
        page.play_as.setCurrentIndex(1)
        page.play_vs_computer.setChecked(True)
        _click_move(page, chess.E2, chess.E4)
        assert not page.board_widget.interactive

        page.current_analysis = _analysis_for(page, "e7e5")
        page._maybe_trigger_computer_move()
        qtbot.waitUntil(lambda: page.session.ply == 2, timeout=2000)
        assert page.session.records[-1].move_uci == "e7e5"
        assert page.board_widget.interactive


def test_computer_plays_white_when_user_selects_black(qtbot, tmp_path) -> None:
    with _database_and_page(qtbot, tmp_path) as (_database, page):
        page.play_as.setCurrentIndex(2)
        page.play_vs_computer.setChecked(True)
        assert not page.board_widget.interactive

        page.current_analysis = _analysis_for(page, "e2e4")
        page._maybe_trigger_computer_move()
        qtbot.waitUntil(lambda: page.session.ply == 1, timeout=2000)
        assert page.session.records[-1].move_uci == "e2e4"
        assert page.board_widget.interactive

        _click_move(page, chess.E7, chess.E5)
        assert not page.board_widget.interactive
        page.current_analysis = _analysis_for(page, "d2d4")
        page._maybe_trigger_computer_move()
        qtbot.waitUntil(lambda: page.session.ply == 3, timeout=2000)
        assert page.session.records[-1].move_uci == "d2d4"
        assert page.board_widget.interactive


def test_playback_mode_transitions_and_illegal_move_rejection(qtbot, tmp_path) -> None:
    with _database_and_page(qtbot, tmp_path) as (_database, page):
        page.play_as.setCurrentIndex(1)
        _click_move(page, chess.E2, chess.E4)
        page.play_as.setCurrentIndex(2)
        assert page.board_widget.interactive
        _click_move(page, chess.E7, chess.E5)

        page.play_as.setCurrentIndex(0)
        assert page.board_widget.interactive
        page.play_vs_computer.setChecked(True)
        assert page.play_as.currentIndex() in (1, 2)
        page.play_vs_computer.setChecked(False)
        assert page.board_widget.interactive

        page._new_game()
        assert page.board_widget.interactive
        QTest.mouseClick(
            page.board_widget,
            Qt.MouseButton.LeftButton,
            pos=page.board_widget.square_center(chess.E2).toPoint(),
        )
        with qtbot.assertNotEmitted(page.board_widget.move_played):
            QTest.mouseClick(
                page.board_widget,
                Qt.MouseButton.LeftButton,
                pos=page.board_widget.square_center(chess.E5).toPoint(),
            )
        assert page.session.move_count == 0


class _PageContext:
    def __init__(self, qtbot, tmp_path):
        self.qtbot = qtbot
        self.tmp_path = tmp_path

    def __enter__(self):
        self.database, self.page = _open_page(self.qtbot, self.tmp_path)
        return self.database, self.page

    def __exit__(self, *_args):
        self.page.close()
        self.database.close()


def _database_and_page(qtbot, tmp_path):
    return _PageContext(qtbot, tmp_path)
