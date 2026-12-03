"""Feature 1 acceptance: keyboard move navigation follows the original mainline.

Left / Right / Home / End must walk the imported game line in both Analysis and
Game Review, must never wander into user variations, and must leave text fields
and other controls with their normal keyboard behaviour.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QListWidgetItem

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.gui.review_page import ReviewPage
from atomic_lab.storage.database import Database


_SAMPLE_PGN = """[Event "Rated Atomic game"]
[Site "https://lichess.org/AbCdEfGh"]
[Date "2026.11.30"]
[White "slowkiru"]
[Black "opponent123"]
[Result "1-0"]
[Variant "Atomic"]

1. Nf3 f6 2. e4 e6 3. Nc3 d5 1-0
"""


class _FakeKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


def _analysis_page(qtbot, tmp_path) -> AnalysisPage:
    with Database(tmp_path / "keyboard-analysis.db") as database:
        database.migrate()
        page = AnalysisPage(database, None, CredentialStore(_FakeKeyring()))
        qtbot.addWidget(page)
        page.load_pgn(_SAMPLE_PGN)
        return page


def _review_page(qtbot, tmp_path) -> ReviewPage:
    with Database(tmp_path / "keyboard-review.db") as database:
        database.migrate()
        page = ReviewPage(database, None, CredentialStore(_FakeKeyring()))
        qtbot.addWidget(page)
        page.load_pgn(_SAMPLE_PGN)
        return page


def test_analysis_keyboard_navigation_walks_the_mainline(qtbot, tmp_path) -> None:
    page = _analysis_page(qtbot, tmp_path)
    assert page.session.move_count == 6

    qtbot.keyClick(page, Qt.Key.Key_Home)
    assert page.session.ply == 0

    qtbot.keyClick(page, Qt.Key.Key_Right)
    assert page.session.ply == 1
    qtbot.keyClick(page, Qt.Key.Key_Right)
    assert page.session.ply == 2
    qtbot.keyClick(page, Qt.Key.Key_Left)
    assert page.session.ply == 1

    qtbot.keyClick(page, Qt.Key.Key_End)
    assert page.session.ply == 6
    # End never runs past the imported mainline.
    qtbot.keyClick(page, Qt.Key.Key_Right)
    assert page.session.ply == 6
    # Left at the start never goes negative.
    qtbot.keyClick(page, Qt.Key.Key_Home)
    qtbot.keyClick(page, Qt.Key.Key_Left)
    assert page.session.ply == 0

    # Navigation never edits the imported game.
    assert page.session.move_count == 6


def test_analysis_keyboard_navigation_leaves_a_variation_for_the_mainline(qtbot, tmp_path) -> None:
    page = _analysis_page(qtbot, tmp_path)
    page._navigate_mainline(3)
    assert page.session.ply == 3

    item = QListWidgetItem()
    item.setData(Qt.ItemDataRole.UserRole, ["e7e6"])
    page._preview_variation(item)
    assert page._preview_board is not None, "preview should be active"

    qtbot.keyClick(page, Qt.Key.Key_Right)

    assert page._preview_board is None, "keyboard navigation must exit the variation"
    assert page.session.ply == 4, "navigation continues from the mainline position"


def test_analysis_text_fields_keep_arrow_keys(qtbot, tmp_path) -> None:
    page = _analysis_page(qtbot, tmp_path)
    page._navigate_mainline(3)

    qtbot.keyClick(page.fen_edit, Qt.Key.Key_Left)

    assert page.session.ply == 3, "typing in the FEN field must not move the game"


def test_review_keyboard_navigation_walks_the_mainline(qtbot, tmp_path) -> None:
    page = _review_page(qtbot, tmp_path)
    assert page.session is not None
    assert page.session.move_count == 6

    qtbot.keyClick(page, Qt.Key.Key_Home)
    assert page._current_ply == 0

    qtbot.keyClick(page, Qt.Key.Key_Right)
    assert page._current_ply == 1
    qtbot.keyClick(page, Qt.Key.Key_End)
    assert page._current_ply == 6
    qtbot.keyClick(page, Qt.Key.Key_Left)
    assert page._current_ply == 5

    assert page.session.move_count == 6


def test_review_text_fields_keep_arrow_keys(qtbot, tmp_path) -> None:
    page = _review_page(qtbot, tmp_path)
    page._go_to_ply(3)
    assert page._current_ply == 3

    qtbot.keyClick(page.pgn_edit, Qt.Key.Key_Left)

    assert page._current_ply == 3, "editing the PGN box must not move the game"
