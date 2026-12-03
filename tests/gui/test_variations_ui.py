"""Feature 2 acceptance: manual variation trees in Analysis and Game Review.

User-created branches must layer over the imported game without ever mutating
the original line, its PGN, or (in Review) its move classifications. These tests
drive the real page objects and assert that the mainline stays byte-for-byte the
same while branches behave like proper Atomic games.
"""

from __future__ import annotations

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.gui.review_page import ReviewPage
from atomic_lab.review.pgn import export_session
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


def _silence_warnings(monkeypatch, *modules) -> None:
    """Replace QMessageBox.warning with a no-op so modal dialogs never block."""
    fake = type("FakeMB", (), {"warning": staticmethod(lambda *a, **k: None)})
    for module in modules:
        monkeypatch.setattr(module, "QMessageBox", fake)


def _analysis_page(qtbot, tmp_path) -> AnalysisPage:
    with Database(tmp_path / "variations-analysis.db") as database:
        database.migrate()
        page = AnalysisPage(database, None, CredentialStore(_FakeKeyring()))
        qtbot.addWidget(page)
        page.load_pgn(_SAMPLE_PGN)
        return page


def _review_page(qtbot, tmp_path) -> ReviewPage:
    with Database(tmp_path / "variations-review.db") as database:
        database.migrate()
        page = ReviewPage(database, None, CredentialStore(_FakeKeyring()))
        qtbot.addWidget(page)
        page.load_pgn(_SAMPLE_PGN)
        return page


# -- Analysis ---------------------------------------------------------------


def test_analysis_manual_move_does_not_touch_the_imported_game(qtbot, tmp_path, monkeypatch) -> None:
    import atomic_lab.gui.analysis_page as analysis_mod

    _silence_warnings(monkeypatch, analysis_mod)
    page = _analysis_page(qtbot, tmp_path)
    mainline = page._mainline_session
    original_records = tuple(mainline.records)
    original_pgn = export_session(mainline)

    page._navigate_mainline(0)
    page._new_variation()
    assert page.variation_tree.is_variation_active()

    page._play_move("d2d4")

    # The branch recorded the move; the imported line did not change at all.
    variation = page.variation_tree.active_variation()
    assert variation is not None
    assert variation.session.move_count == 1
    assert variation.session.records[0].move_uci == "d2d4"
    assert mainline.move_count == 6
    assert tuple(mainline.records) == original_records
    assert export_session(mainline) == original_pgn


def test_analysis_multiple_moves_form_a_branch(qtbot, tmp_path) -> None:
    page = _analysis_page(qtbot, tmp_path)
    page._navigate_mainline(0)
    page._new_variation()

    page._play_move("d2d4")
    page._play_move("d7d5")
    page._play_move("c2c4")

    variation = page.variation_tree.active_variation()
    assert variation is not None
    assert [r.move_uci for r in variation.session.records] == ["d2d4", "d7d5", "c2c4"]
    assert page._mainline_session.move_count == 6


def test_analysis_illegal_move_is_rejected_and_empty_branch_discarded(qtbot, tmp_path, monkeypatch) -> None:
    import atomic_lab.gui.analysis_page as analysis_mod

    _silence_warnings(monkeypatch, analysis_mod)
    page = _analysis_page(qtbot, tmp_path)
    page._navigate_mainline(0)
    page._new_variation()

    page._play_move("e2e5")  # illegal Atomic move from the initial position

    assert page.variation_tree.has_variations() is False
    assert page.variation_tree.is_variation_active() is False
    assert page._mainline_session.move_count == 6


def test_analysis_switching_back_to_mainline_restores_position(qtbot, tmp_path) -> None:
    page = _analysis_page(qtbot, tmp_path)
    page._navigate_mainline(2)
    mainline_fen = page._mainline_session.fen()

    page._new_variation()
    page._play_move("d2d4")
    assert page.session.fen() != mainline_fen

    # Selecting "Main line" (index 0) returns to the untouched original line.
    page.variation_selector.setCurrentIndex(0)
    assert page.session is page._mainline_session
    assert page.session.fen() == mainline_fen

    # And the branch is still there to re-enter.
    assert page.variation_tree.has_variations() is True
    page.variation_selector.setCurrentIndex(1)
    assert page.variation_tree.is_variation_active() is True
    assert page.session.records[0].move_uci == "d2d4"


def test_analysis_branches_from_independent_positions(qtbot, tmp_path) -> None:
    page = _analysis_page(qtbot, tmp_path)

    page._navigate_mainline(0)
    page._new_variation()
    page._play_move("d2d4")

    page._navigate_mainline(2)
    page._new_variation()
    page._play_move("b1c3")

    variations = page.variation_tree.variations()
    assert len(variations) == 2
    assert variations[0].records[0].move_uci == "d2d4"
    assert variations[1].records[0].move_uci == "b1c3"
    assert variations[0].base_fen != variations[1].base_fen
    assert page._mainline_session.move_count == 6


# -- Game Review ------------------------------------------------------------


def test_review_manual_move_is_stored_as_a_separate_variation(qtbot, tmp_path, monkeypatch) -> None:
    import atomic_lab.gui.review_page as review_mod

    _silence_warnings(monkeypatch, review_mod)
    page = _review_page(qtbot, tmp_path)
    mainline = page.session
    assert mainline is not None
    original_records = tuple(mainline.records)
    original_fen = mainline.fen()
    original_classifications = tuple(page._records)

    page._new_review_variation()
    assert page._variation_is_active()

    page._on_variation_move("d2d4")

    variation = page.variation_tree.active_variation()
    assert variation is not None
    assert variation.session.move_count == 1
    assert variation.session.records[0].move_uci == "d2d4"

    # The imported game, its classifications and its live records are untouched.
    assert tuple(mainline.records) == original_records
    assert mainline.fen() == original_fen
    assert tuple(page._records) == original_classifications


def test_review_illegal_move_is_rejected_and_variation_discarded(qtbot, tmp_path, monkeypatch) -> None:
    import atomic_lab.gui.review_page as review_mod

    _silence_warnings(monkeypatch, review_mod)
    page = _review_page(qtbot, tmp_path)
    page._new_review_variation()

    page._on_variation_move("e2e5")  # illegal

    assert page.variation_tree.has_variations() is False
    assert page._variation_is_active() is False
    assert page.session.move_count == 6


def test_review_switching_back_to_mainline_restores_the_imported_game(qtbot, tmp_path) -> None:
    page = _review_page(qtbot, tmp_path)
    original_fen = page.session.fen()

    page._new_review_variation()
    page._on_variation_move("d2d4")

    # The branch advanced; the imported game session itself never moved.
    variation = page.variation_tree.active_variation()
    assert variation is not None
    assert variation.session.fen() != original_fen
    assert page.session.fen() == original_fen

    page.variation_selector.setCurrentIndex(0)
    assert page._variation_is_active() is False
    assert page.session.fen() == original_fen
    assert page.session.move_count == 6
    # The board is back on the mainline position that was displayed before.
    assert page.board.board.fen() == original_fen
