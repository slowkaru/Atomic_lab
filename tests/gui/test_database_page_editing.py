from __future__ import annotations

import chess
from PySide6.QtWidgets import QDialog, QMessageBox

from atomic_lab.gui.database_page import DatabasePage
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, MoveRepository


def _seed(database: Database) -> tuple[int, int]:
    game_id = GameRepository(database).create(
        "White P", "Black P", "*", chess.STARTING_FEN, "1. e4 e5", "manual"
    )
    move_id = MoveRepository(database).add(
        game_id,
        1,
        chess.STARTING_FEN,
        "d2d4",
        "d4",
        "e2e4",
        20,
        -100,
        120,
        [],
        "Engine facts",
        "mistake",
        "king_explosion_risk",
    )
    return game_id, move_id


class _FakeMoveDialog:
    values_result: dict[str, str] = {}

    def __init__(self, record, parent=None) -> None:
        self.record = record

    def exec(self):  # noqa: A003 - matches QDialog API
        return QDialog.DialogCode.Accepted

    def values(self) -> dict[str, str]:
        return _FakeMoveDialog.values_result


def _silence_messageboxes(monkeypatch) -> None:
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)


def test_action_buttons_enable_on_selection(qtbot, tmp_path) -> None:
    with Database(tmp_path / "db.db") as database:
        database.migrate()
        _seed(database)
        page = DatabasePage(database)
        qtbot.addWidget(page)
        assert page.edit_move_button.isEnabled() is False

        page.table.selectRow(0)
        page._show_detail(0, 0)

        assert page.edit_move_button.isEnabled() is True
        assert page.delete_move_button.isEnabled() is True
        assert page.delete_game_button.isEnabled() is True


def test_edit_move_updates_record_and_emits_signal(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "db.db") as database:
        database.migrate()
        _, move_id = _seed(database)
        page = DatabasePage(database)
        qtbot.addWidget(page)
        page.table.selectRow(0)
        page._show_detail(0, 0)

        _FakeMoveDialog.values_result = {
            "classification": "good",
            "mistake_category": "fork",
            "explanation": "edited explanation",
        }
        monkeypatch.setattr("atomic_lab.gui.database_page._MoveEditDialog", _FakeMoveDialog)
        _silence_messageboxes(monkeypatch)

        with qtbot.waitSignal(page.database_updated, timeout=1000):
            page._edit_move()

        record = MoveRepository(database).get(move_id)

    assert record is not None
    assert record.classification == "good"
    assert record.mistake_category == "fork"
    assert record.explanation == "edited explanation"


def test_delete_move_requires_confirmation(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "db.db") as database:
        database.migrate()
        _, move_id = _seed(database)
        page = DatabasePage(database)
        qtbot.addWidget(page)
        page.table.selectRow(0)
        page._show_detail(0, 0)
        _silence_messageboxes(monkeypatch)

        # Cancelled confirmation must keep the record.
        monkeypatch.setattr(page, "_confirm", lambda *a, **k: False)
        page._delete_move()
        assert MoveRepository(database).get(move_id) is not None

        # Confirmed deletion removes it and signals dependents.
        monkeypatch.setattr(page, "_confirm", lambda *a, **k: True)
        with qtbot.waitSignal(page.database_updated, timeout=1000):
            page._delete_move()
        assert MoveRepository(database).get(move_id) is None
        assert page.table.rowCount() == 0


def test_delete_game_cascades_moves(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "db.db") as database:
        database.migrate()
        game_id, move_id = _seed(database)
        page = DatabasePage(database)
        qtbot.addWidget(page)
        page.table.selectRow(0)
        page._show_detail(0, 0)
        _silence_messageboxes(monkeypatch)
        monkeypatch.setattr(page, "_confirm", lambda *a, **k: True)

        page._delete_game()

        assert GameRepository(database).get(game_id) is None
        assert MoveRepository(database).get(move_id) is None
        assert database.connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_search_filters_rows(qtbot, tmp_path) -> None:
    with Database(tmp_path / "db.db") as database:
        database.migrate()
        _seed(database)
        page = DatabasePage(database)
        qtbot.addWidget(page)
        assert page.table.rowCount() == 1

        page.search_edit.setText("d2d4")
        page.refresh()
        assert page.table.rowCount() == 1

        page.search_edit.setText("no-such-move")
        page.refresh()
        assert page.table.rowCount() == 0
