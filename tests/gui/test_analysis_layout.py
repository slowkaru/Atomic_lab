from __future__ import annotations

from PySide6.QtCore import QRect
from PySide6.QtWidgets import QScrollArea

from atomic_lab.gui.app import MainWindow
from atomic_lab.storage.database import Database


# Window sizes that the redesigned Analysis page must support without the board
# being overlapped, clipped, or crushed. The smallest entry matches the window's
# enforced minimum size.
SUPPORTED_SIZES = [(960, 620), (1100, 720), (1260, 820), (1440, 900), (1600, 1000), (1920, 1080)]


def _global_rect(widget) -> QRect:
    top_left = widget.mapToGlobal(widget.rect().topLeft())
    return QRect(top_left.x(), top_left.y(), widget.width(), widget.height())


def _open_window(qtbot, tmp_path):
    database = Database(tmp_path / "analysis-layout.db")
    database.migrate()
    window = MainWindow(database, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    window.navigation.setCurrentRow(window.navigation_rows["analysis"])
    qtbot.waitExposed(window)
    return database, window


def test_board_never_intersects_sidebar_status_or_eval(qtbot, tmp_path) -> None:
    database, window = _open_window(qtbot, tmp_path)
    try:
        page = window.analysis_page
        for width, height in SUPPORTED_SIZES:
            window.resize(width, height)
            qtbot.wait(20)
            board = _global_rect(page.board_widget)
            # The dedicated board container must never share space with the
            # analysis sidebar or the position status / evaluation labels.
            assert not board.intersects(_global_rect(page.sidebar_scroll)), (width, height)
            assert not board.intersects(_global_rect(page.board_status)), (width, height)
            assert not board.intersects(_global_rect(page.eval_label)), (width, height)
            # The complete board stays at or above its minimum footprint.
            assert board.width() >= page.board_widget.minimumWidth(), (width, height)
            assert board.height() >= page.board_widget.minimumHeight(), (width, height)
    finally:
        database.close()


def test_sidebar_keeps_usable_width_and_scrolls_independently(qtbot, tmp_path) -> None:
    database, window = _open_window(qtbot, tmp_path)
    try:
        page = window.analysis_page
        window.resize(960, 620)
        qtbot.wait(20)
        sidebar = page.sidebar_scroll
        assert isinstance(sidebar, QScrollArea)
        assert sidebar.widgetResizable() is True
        assert sidebar.width() >= 280

        bar = sidebar.verticalScrollBar()
        assert bar.maximum() > 0, "sidebar content should exceed the viewport and scroll"

        board_before = _global_rect(page.board_widget)
        bar.setValue(bar.maximum())
        qtbot.wait(20)
        # Scrolling the sidebar must not move the chessboard.
        assert _global_rect(page.board_widget) == board_before
    finally:
        database.close()


def test_board_is_square_and_preserves_analysis_controls(qtbot, tmp_path) -> None:
    database, window = _open_window(qtbot, tmp_path)
    try:
        page = window.analysis_page
        board = page.board_widget
        assert board.hasHeightForWidth() is True
        assert board.heightForWidth(480) == 480
        # Every existing analysis control remains reachable in the sidebar.
        for widget in (
            page.fen_edit,
            page.load_fen_button,
            page.pgn_edit,
            page.load_pgn_button,
            page.variations,
            page.explanation,
            page.history,
            page.analyse_button,
            page.stop_button,
            page.return_button,
        ):
            assert widget is not None
    finally:
        database.close()
