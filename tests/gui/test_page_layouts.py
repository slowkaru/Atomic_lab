from __future__ import annotations

from PySide6.QtCore import QRect
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QScrollArea

from atomic_lab.gui.app import MainWindow
from atomic_lab.storage.database import Database


# The smallest entry matches the window's enforced minimum size; every page must
# stay usable and unclipped across all of them.
SUPPORTED_SIZES = [(960, 620), (1100, 720), (1260, 820), (1440, 900), (1600, 1000), (1920, 1080)]

# (navigation row, page attribute, status/eval widget attribute) for every tab
# that renders a chessboard.
BOARD_TABS = [
    (3, "explore_page", "status_label"),
    (4, "review_page", "position_label"),
    (2, "training_page", "eval_label"),
]

# Every main navigation entry, in the order the sidebar lists them.
ALL_TABS = [
    "Home",
    "Analyze",
    "Train",
    "Explore",
    "Game Review",
    "Games Import",
    "Mistake Database",
    "Statistics",
    "Settings",
]


def _global_rect(widget) -> QRect:
    top_left = widget.mapToGlobal(widget.rect().topLeft())
    return QRect(top_left.x(), top_left.y(), widget.width(), widget.height())


def _open_window(qtbot, tmp_path):
    database = Database(tmp_path / "page-layouts.db")
    database.migrate()
    window = MainWindow(database, engine_path=None)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    return database, window


def test_boards_are_never_obstructed_by_sidebar_or_status(qtbot, tmp_path) -> None:
    """No chessboard may be covered, clipped, or obstructed by surrounding UI."""
    database, window = _open_window(qtbot, tmp_path)
    try:
        for width, height in SUPPORTED_SIZES:
            window.resize(width, height)
            for row, page_attr, status_attr in BOARD_TABS:
                window.navigation.setCurrentRow(row)
                qtbot.wait(20)
                page = getattr(window, page_attr)
                board = _global_rect(page.board)
                # Dedicated board container: the sidebar and the status/eval
                # labels must never overlap the board.
                sidebar = page.findChild(QScrollArea)
                assert sidebar is not None, (page_attr, width, height)
                assert not board.intersects(_global_rect(sidebar)), (page_attr, width, height)
                assert not board.intersects(_global_rect(getattr(page, status_attr))), (page_attr, width, height)
                # The whole board stays at or above its minimum footprint.
                assert board.width() >= page.board.minimumWidth(), (page_attr, width, height)
                assert board.height() >= page.board.minimumHeight(), (page_attr, width, height)
                assert page.board.hasHeightForWidth() is True
    finally:
        database.close()


def test_boards_grow_with_the_window(qtbot, tmp_path) -> None:
    """The boards must resize intelligently instead of staying crushed."""
    database, window = _open_window(qtbot, tmp_path)
    try:
        for row, page_attr, _status_attr in BOARD_TABS:
            window.navigation.setCurrentRow(row)
            window.resize(960, 620)
            qtbot.wait(20)
            page = getattr(window, page_attr)
            small = min(page.board.width(), page.board.height())
            window.resize(1600, 1000)
            qtbot.wait(20)
            large = min(page.board.width(), page.board.height())
            assert large > small, (page_attr, small, large)
    finally:
        database.close()


def test_no_page_is_clipped_at_the_minimum_window_size(qtbot, tmp_path) -> None:
    """Every page must fit the enforced minimum window size without clipping."""
    database, window = _open_window(qtbot, tmp_path)
    try:
        window.resize(960, 620)
        qtbot.wait(20)
        for row, name in enumerate(ALL_TABS):
            window.navigation.setCurrentRow(row)
            qtbot.wait(20)
            page = window.page_stack.widget(row)
            assert page.minimumSizeHint().height() <= page.height() + 1, name
    finally:
        database.close()


def test_sidebar_keeps_reference_width_and_all_navigation_entries(qtbot, tmp_path) -> None:
    database, window = _open_window(qtbot, tmp_path)
    try:
        assert window.sidebar.width() == 228
        assert window.navigation.count() == len(ALL_TABS)
        assert window.navigation.iconSize().width() == 22

        window.sidebar_toggle_button.click()
        assert window.sidebar.width() == 56
        window.sidebar_toggle_button.click()
        assert window.sidebar.width() == 228
    finally:
        database.close()


def test_explore_toolbar_scrolls_controls_without_obscuring_board(
    qtbot, tmp_path
) -> None:
    database, window = _open_window(qtbot, tmp_path)
    try:
        window.navigation.setCurrentRow(3)
        for width, height in ((960, 620), (1260, 820), (1600, 1000)):
            window.resize(width, height)
            qtbot.wait(30)
            page = window.explore_page
            toolbar = page.toolbar_scroll
            scrollbar = toolbar.verticalScrollBar()

            if (width, height) == (960, 620):
                natural_maximum = toolbar.maximumHeight()
                content_height = toolbar.widget().sizeHint().height()
                toolbar.setMaximumHeight(max(1, content_height // 2))
                qtbot.wait(20)
                board_rect = _global_rect(page.board)
                assert content_height > toolbar.viewport().height()
                assert scrollbar.maximum() > scrollbar.minimum()
                initial_scroll = scrollbar.value()
                scrollbar.setValue(scrollbar.maximum())
                qtbot.wait(20)
                assert scrollbar.value() == scrollbar.maximum()
                assert scrollbar.value() != initial_scroll
                assert _global_rect(page.board) == board_rect
                toolbar.setMaximumHeight(natural_maximum)
                qtbot.wait(20)
            board_rect = _global_rect(page.board)

            for control in (page.fen_edit, page.load_fen_button):
                toolbar.ensureWidgetVisible(control)
                qtbot.wait(10)
                assert _global_rect(toolbar.viewport()).contains(
                    _global_rect(control)
                ), (width, height, control.objectName())
                assert _global_rect(page.board) == board_rect

            sidebar = page.findChild(QScrollArea, "ExplorerResultsScroll")
            assert sidebar is not None
            assert not board_rect.intersects(_global_rect(toolbar)), (width, height)
            assert not board_rect.intersects(_global_rect(sidebar)), (width, height)
            assert not board_rect.intersects(_global_rect(page.status_label)), (
                width,
                height,
            )
    finally:
        database.close()


def test_initial_window_size_uses_available_screen_geometry(qtbot, tmp_path) -> None:
    database, window = _open_window(qtbot, tmp_path)
    try:
        screen = QGuiApplication.primaryScreen()
        assert screen is not None
        available = screen.availableGeometry()
        expected_width = min(1680, max(960, available.width() - 40))
        expected_height = min(960, max(620, available.height() - 40))

        assert window.width() == expected_width
        assert window.height() == expected_height
    finally:
        database.close()
