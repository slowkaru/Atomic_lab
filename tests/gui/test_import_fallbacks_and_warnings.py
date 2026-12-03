"""Headless regression tests for the import fallbacks and warning UI.

Covers:
* Chess.com "Open in Game Review" shows the under-development notice and offers
  the Analysis workaround instead of faking a successful Game Review open.
* The Settings LLM AI section shows the experimental-feature warning.
"""

from __future__ import annotations

from pathlib import Path

import chess
import chess.pgn
from PySide6.QtWidgets import QLabel, QMessageBox

import atomic_lab.gui.import_page as ip_mod
from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.gui.import_page import ImportPage
from atomic_lab.gui.settings_page import SettingsPage
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportRepository


def _store_chesscom_game(database: Database, tmp_path: Path) -> None:
    imports = ImportRepository(database)
    job_id = imports.create_job("chesscom_api", "chesscom:alice")
    game = chess.pgn.Game()
    game.headers["White"] = "Alice"
    game.headers["Black"] = "Bob"
    game.headers["Result"] = "1-0"
    game.headers["Variant"] = "Atomic"
    game.add_variation(chess.Move.from_uci("g1f3"))
    from atomic_lab.importing.pgn_importer import store_atomic_game

    store_atomic_game(game, imports, job_id=job_id, source_kind="chesscom_api")


class _FakeButton:
    pass


def test_chesscom_review_offers_analysis_workaround(qtbot, tmp_path: Path, monkeypatch) -> None:
    captured: list[str] = []

    class _FakeBox:
        def __init__(self, *_a, **_k):
            self._open = _FakeButton()
            self._close = _FakeButton()

        def setWindowTitle(self, *_a):
            pass

        def setIcon(self, *_a):
            pass

        def setText(self, text: str):
            captured.append(text)

        def setInformativeText(self, *_a):
            pass

        def addButton(self, _text, role):
            return self._open if role == QMessageBox.ButtonRole.AcceptRole else self._close

        def exec(self):
            return 0

        def clickedButton(self):
            return self._open

    class _FakeMB:
        Icon = QMessageBox.Icon
        ButtonRole = QMessageBox.ButtonRole
        StandardButton = QMessageBox.StandardButton
        warning = staticmethod(QMessageBox.warning)

        def __new__(cls, *_a, **_k):
            return _FakeBox()

    monkeypatch.setattr(ip_mod, "QMessageBox", _FakeMB)

    with Database(tmp_path / "cc_review.db") as database:
        database.migrate()
        _store_chesscom_game(database, tmp_path)
        page = ImportPage(database)
        qtbot.addWidget(page)
        page.games_table.selectRow(0)

        review_calls: list[object] = []
        analysis_calls: list[object] = []
        page.open_game_in_review.connect(lambda *a: review_calls.append(a))
        page.open_game_in_analysis.connect(lambda *a: analysis_calls.append(a))

        page._open_selected_in_review()

        # Game Review must NOT be reported as opened; Analysis workaround offered.
        assert review_calls == []
        assert analysis_calls, "expected the Analysis workaround to be offered"
        assert captured and "under development" in captured[0].lower()
        page.close()


def test_settings_shows_llm_experimental_warning(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "settings.db") as database:
        database.migrate()
        page = SettingsPage(database, CredentialStore(backend=None))
        qtbot.addWidget(page)

        labels = page.findChildren(QLabel)
        warning = [lbl for lbl in labels if "Experimental Feature" in lbl.text()]
        assert warning, "LLM AI experimental warning label is missing"
        text = warning[0].text()
        assert "untested" in text.lower()
        assert "experimental" in text.lower()
        page.close()


_CHESSCOM_PGN4 = """[GameNr "113793474"]
[TimeControl "0+1"]
[Variant "FFA"]
[RuleVariants "Atomic EnPassant Play4Mate"]
[StartFen4 "2PC"]
[White "THEGENERAL1000"]
[WhiteElo "2057"]
[Black "slowkaro"]
[BlackElo "1621"]
[Result "1-0"]

1. Nj4-i6 .. i10-i9
2. h5-h6 .. g10-g8
"""


def test_games_import_shows_chesscom_badge(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "badge.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)

        # Lichess (default) hides the Chess.com warning badge.
        assert page.api_source.currentText() == "Lichess"
        assert page.chesscom_badge.isHidden()

        page.api_source.setCurrentText("Chess.com")
        assert not page.chesscom_badge.isHidden(), "Chess.com import warning badge should appear"

        page.api_source.setCurrentText("Lichess")
        assert page.chesscom_badge.isHidden()
        page.close()


def test_analysis_page_accepts_pasted_chesscom_pgn4(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "analysis_paste.db") as database:
        database.migrate()
        page = AnalysisPage(database, engine_path=None, credentials=CredentialStore())
        qtbot.addWidget(page)

        page.pgn_edit.setPlainText(_CHESSCOM_PGN4)
        page._load_pasted_pgn()

        # 4 half-moves parsed from the Chess.com PGN4 coordinate notation.
        assert page.session.move_count == 4
        assert "THEGENERAL1000 (2057)" in page.game_info_label.text()
        page.close()