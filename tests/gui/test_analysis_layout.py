from __future__ import annotations

from PySide6.QtCore import QRect
from PySide6.QtWidgets import QScrollArea

from atomic_lab.gui.app import MainWindow
from atomic_lab.storage.database import Database


# Window sizes that the redesigned Analysis page must support without the board
# being overlapped, clipped, or crushed. The smallest entry matches the window's
# enforced minimum size.
SUPPORTED_SIZES = [
    (960, 620),
    (1100, 720),
    (1260, 820),
    (1440, 900),
    (1536, 960),
    (1600, 1000),
    (1920, 1080),
]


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


def _close(a: QRect, b: QRect, tol: int = 1) -> bool:
    return (
        abs(a.x() - b.x()) <= tol
        and abs(a.y() - b.y()) <= tol
        and abs(a.width() - b.width()) <= tol
        and abs(a.height() - b.height()) <= tol
    )


# Text that the engine status / evaluation line carries while a search runs.
# These change length constantly, which is what used to resize the board.
STATUS_TEXTS = [
    "White to move",
    "Analyzing Atomic Chess position…",
    "Black to move",
    "Analysis cancelled",
    "Fairy-Stockfish is not installed; engine analysis is unavailable",
    "Engine error: the search aborted unexpectedly",
]
EVAL_TEXTS = [
    "Evaluation: —",
    "Evaluation: +2.11 (White perspective)  •  Depth 12…  •  Nodes 191,068",
    "Evaluation: -9.99 (White perspective)  •  Depth 30  •  Nodes 123,456,789",
    "Evaluation: Game over",
]


def test_engine_status_and_eval_updates_do_not_move_the_board(qtbot, tmp_path) -> None:
    """Status / evaluation text changes must not resize or move the board."""
    database, window = _open_window(qtbot, tmp_path)
    try:
        page = window.analysis_page
        for width, height in SUPPORTED_SIZES:
            window.resize(width, height)
            qtbot.wait(20)
            baseline = _global_rect(page.board_widget)
            for text in STATUS_TEXTS:
                page.board_status.setText(text)
                for ev in EVAL_TEXTS:
                    page.eval_label.setText(ev)
                    qtbot.wait(5)
                    assert _close(_global_rect(page.board_widget), baseline), (width, height, text, ev)
            page.board_status.setText("White to move")
            page.eval_label.setText("Evaluation: —")
            qtbot.wait(5)
    finally:
        database.close()


def test_progress_toggle_does_not_resize_the_board(qtbot, tmp_path) -> None:
    """Showing/hiding the busy indicator must not resize or move the board."""
    database, window = _open_window(qtbot, tmp_path)
    try:
        page = window.analysis_page
        for width, height in SUPPORTED_SIZES:
            window.resize(width, height)
            qtbot.wait(20)
            baseline = _global_rect(page.board_widget)
            for _ in range(3):
                page.progress.show()
                qtbot.wait(10)
                assert _close(_global_rect(page.board_widget), baseline), (width, height, "shown")
                page.progress.hide()
                qtbot.wait(10)
                assert _close(_global_rect(page.board_widget), baseline), (width, height, "hidden")
    finally:
        database.close()


def test_repeated_analysis_start_stop_preserves_layout(qtbot, tmp_path) -> None:
    """A full start -> analyse -> stop cycle may not shift the board."""
    database, window = _open_window(qtbot, tmp_path)
    try:
        page = window.analysis_page
        window.resize(1100, 720)
        qtbot.wait(20)
        baseline = _global_rect(page.board_widget)
        for _ in range(4):
            # "start analysis"
            page.progress.show()
            page.board_status.setText("Analyzing Atomic Chess position…")
            page.eval_label.setText("Evaluation: +0.00 (White perspective)  •  Depth 6…  •  Nodes 4,096")
            qtbot.wait(10)
            assert _close(_global_rect(page.board_widget), baseline), "during analysis"
            # "stop / finish"
            page.progress.hide()
            page.board_status.setText("White to move")
            page.eval_label.setText("Evaluation: +0.32 (White perspective)  •  Depth 18  •  Nodes 2,000,000")
            qtbot.wait(10)
            assert _close(_global_rect(page.board_widget), baseline), "after analysis"
    finally:
        database.close()


def test_board_still_resizes_with_the_window(qtbot, tmp_path) -> None:
    """The stability fix must not stop the board from adapting to the window."""
    database, window = _open_window(qtbot, tmp_path)
    try:
        page = window.analysis_page
        window.resize(960, 620)
        qtbot.wait(20)
        small = page.board_widget.width()
        window.resize(1536, 960)
        qtbot.wait(20)
        large = page.board_widget.width()
        assert large > small, (small, large)
        # The status row keeps a fixed two-line height so its content cannot
        # ever feed back into the board's geometry.
        assert page.status_bar.height() == page.board_status.height()
        assert page.status_bar.height() == page.eval_label.height()
    finally:
        database.close()


def test_game_info_graph_explanation_and_playback_hierarchy(qtbot, tmp_path) -> None:
    database, window = _open_window(qtbot, tmp_path)
    try:
        page = window.analysis_page
        page._populate_game_info(
            {
                "White": "Alice",
                "WhiteElo": "1800",
                "Black": "Bob",
                "Result": "1-0",
                "Date": "2026.12.04",
                "Site": "https://lichess.org/example",
                "TimeControl": "5+3",
                "Variant": "Atomic",
            }
        )
        evaluation_layout = page.explanation_panel.parentWidget().layout()
        assert page.game_info_panel.isVisible()
        assert page.sidebar_layout.itemAt(0).widget() is page.game_info_panel
        assert page.sidebar_layout.itemAt(
            page.sidebar_layout.count() - 2
        ).widget() is page.playback_panel
        assert evaluation_layout.indexOf(page.explanation_panel) == (
            evaluation_layout.indexOf(page.eval_graph) + 1
        )
        assert page.info_white.text() == "Alice (1800)"
        assert page.info_black.text() == "Bob"
        assert page.info_platform.text() == "https://lichess.org/example"
        assert page.game_info_grid.isRowVisible(page.game_info_grid.getWidgetPosition(page.info_white)[0])

        page._populate_game_info({"White": "Alice"})
        assert page.info_white.isVisible()
        assert not page.info_black.isVisible()
        assert not page.info_platform.isVisible()
        assert not page.info_result.isVisible()

        for width, height in ((960, 620), (1100, 720), (1260, 820), (1536, 960)):
            window.resize(width, height)
            qtbot.wait(20)
            assert _global_rect(page.board_widget).width() >= page.board_widget.minimumWidth()
            assert _global_rect(page.board_widget).height() >= page.board_widget.minimumHeight()
            assert page.game_info_panel.geometry().top() < page.right_tabs.geometry().top()
            assert page.eval_graph.geometry().bottom() < page.explanation_panel.geometry().top()
    finally:
        database.close()
