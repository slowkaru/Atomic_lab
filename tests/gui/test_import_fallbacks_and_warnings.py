"""Headless regression tests for the import UI fallbacks, notices and warnings.

Covers the temporary withdrawal of *automated* Chess.com importing:

* Chess.com is no longer offered as a selectable automated import source.
* The "Chess.com manual import" informational notice is displayed.
* Lichess remains selectable and the automated import probe still runs.
* The manual PGN importer is available and reliably imports a real Chess.com
  Atomic PGN (with metadata preserved), rejecting Standard Chess with an
  explanation.
* Existing Chess.com database records remain accessible.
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

from tests.review.test_pgn_atomic_regression import REAL_CHESSCOM_ATOMIC_PGN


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


def _patch_message_boxes(monkeypatch) -> dict[str, list[tuple]]:
    """Capture (non-blocking) message boxes emitted by the import page."""
    calls: dict[str, list[tuple]] = {"information": [], "warning": []}
    monkeypatch.setattr(
        ip_mod.QMessageBox,
        "information",
        lambda *a, **k: calls["information"].append(a) or QMessageBox.StandardButton.Ok,
    )
    monkeypatch.setattr(
        ip_mod.QMessageBox,
        "warning",
        lambda *a, **k: calls["warning"].append(a) or QMessageBox.StandardButton.Ok,
    )
    return calls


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

_STANDARD_CHESS_PGN = (
    '[Event "Live Chess"]\n[Site "Chess.com"]\n[White "Alice"]\n'
    '[Black "Bob"]\n[Result "1-0"]\n[Variant "Standard"]\n\n1. e4 e5 2. Nf3 Nc6 1-0\n'
)

_ILLEGAL_MOVE_PGN = """[White "Alice"]
[Black "Bob"]
[Result "1-0"]
[Variant "Atomic"]

1. e4 e5 2. Kd8 1-0
"""


def test_chesscom_is_not_an_automated_import_source(qtbot, tmp_path: Path) -> None:
    """Chess.com must no longer be selectable as an automated import source."""
    with Database(tmp_path / "no_cc_source.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)

        assert page.api_source.currentText() == "Lichess"
        assert page.api_source.count() == 1
        assert page.api_source.findText("Chess.com") == -1
        page.close()


def test_games_import_shows_chesscom_manual_import_notice(qtbot, tmp_path: Path) -> None:
    """The Chess.com limitation notice must be displayed and worded as guidance."""
    with Database(tmp_path / "notice.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)

        assert not page.chesscom_notice.isHidden(), "Chess.com notice must be visible"
        text = page.chesscom_notice.text()
        assert "Chess.com manual import" in text
        assert "temporarily unavailable" in text.lower()
        # It is guidance, not a claim that Chess.com games are unsupported.
        assert "manual PGN importer" in text
        page.close()


def test_lichess_import_remains_selectable_and_starts(qtbot, tmp_path: Path, monkeypatch) -> None:
    """Selecting Lichess must start the normal import probe, not a blocking warning."""
    warnings: list[tuple] = []

    class _FakePool:
        @staticmethod
        def globalInstance():
            return _FakePool()

        def start(self, _worker) -> None:  # never actually run the probe
            pass

    monkeypatch.setattr(ip_mod, "QThreadPool", _FakePool)
    monkeypatch.setattr(
        ip_mod.QMessageBox, "warning", lambda *a, **k: warnings.append(a) or QMessageBox.StandardButton.No
    )

    with Database(tmp_path / "lichess_block.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)
        assert page.api_source.currentText() == "Lichess"
        page.username_edit.setText("someone")

        page._start_api()

        assert warnings == [], "Lichess import must not raise a blocking warning"
        assert page.is_running() is True
        assert "Lichess" in page.status_label.text()
        page._cancel()
        page.close()


def test_manual_pgn_import_is_available(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "manual_available.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)

        assert not page.manual_import_button.isHidden()
        assert page.manual_import_button.isEnabled()
        assert not page.manual_pgn_edit.isHidden()
        page.close()


def test_manual_chesscom_atomic_pgn_imports_with_metadata(
    qtbot, tmp_path: Path, monkeypatch
) -> None:
    """A real Chess.com Atomic PGN must import manually, preserving metadata."""
    calls = _patch_message_boxes(monkeypatch)

    with Database(tmp_path / "manual_cc.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)

        page.manual_pgn_edit.setPlainText(REAL_CHESSCOM_ATOMIC_PGN)
        page._start_manual_pgn()

        repository = ImportRepository(database)
        games = repository.list_imported_games(limit=10)
        assert len(games) == 1, "the Chess.com Atomic PGN should import exactly once"
        game = games[0]
        assert game.source_kind == "manual_pgn"
        # Player names, ratings and time control are preserved.
        assert game.white == "slowkaro"
        assert game.black == "chichenplayschess"
        assert game.white_elo == "2012"
        assert game.black_elo == "1524"
        assert game.time_control == "10+0"
        assert game.pgn is not None and "StartFen4" in game.pgn
        assert "Imported 1 game" in page.status_label.text()
        assert calls["warning"] == []
        page.close()


def test_manual_import_rejects_standard_chess_with_reason(
    qtbot, tmp_path: Path, monkeypatch
) -> None:
    """Standard Chess must never be silently imported as Atomic."""
    calls = _patch_message_boxes(monkeypatch)

    with Database(tmp_path / "manual_standard.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)

        page.manual_pgn_edit.setPlainText(_STANDARD_CHESS_PGN)
        page._start_manual_pgn()

        assert ImportRepository(database).list_imported_games(limit=10) == []
        assert page.status_label.text().startswith("Manual PGN import failed")
        assert calls["warning"], "an explanation must be shown"
        message = calls["warning"][0][2]
        assert "No game was imported" in message
        assert "Atomic" in message
        page.close()


def test_manual_import_reports_invalid_pgn_reason(qtbot, tmp_path: Path, monkeypatch) -> None:
    calls = _patch_message_boxes(monkeypatch)

    with Database(tmp_path / "manual_invalid.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)

        page.manual_pgn_edit.setPlainText(_ILLEGAL_MOVE_PGN)
        page._start_manual_pgn()

        assert ImportRepository(database).list_imported_games(limit=10) == []
        assert calls["warning"], "an explanation must be shown for an invalid PGN"
        assert "No game was imported" in calls["warning"][0][2]
        page.close()


def test_manual_import_empty_input_warns_without_importing(
    qtbot, tmp_path: Path, monkeypatch
) -> None:
    calls = _patch_message_boxes(monkeypatch)

    with Database(tmp_path / "manual_empty.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)

        page.manual_pgn_edit.setPlainText("   ")
        page._start_manual_pgn()

        assert ImportRepository(database).list_imported_games(limit=10) == []
        assert calls["warning"], "empty input must be reported"
        assert "Paste a PGN" in calls["warning"][0][2]
        page.close()


def test_existing_chesscom_records_remain_accessible(qtbot, tmp_path: Path) -> None:
    """Previously imported Chess.com games must stay in the database and UI."""
    with Database(tmp_path / "existing_cc.db") as database:
        database.migrate()
        _store_chesscom_game(database, tmp_path)
        page = ImportPage(database)
        qtbot.addWidget(page)

        games = ImportRepository(database).list_imported_games(limit=10)
        assert len(games) == 1
        assert games[0].source_kind == "chesscom_api"
        assert games[0].white == "Alice"
        # The record is still listed in the Imported Games table (chesscom_api label).
        labels = [
            page.games_table.item(row, 0).text()
            for row in range(page.games_table.rowCount())
        ]
        assert any("Alice" in text for text in labels)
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
