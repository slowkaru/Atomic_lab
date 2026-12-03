from __future__ import annotations

from PySide6.QtWidgets import QApplication, QDialog

from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.developer_contacts import (
    CHESSCOM_ACCOUNTS,
    DISCORD_USERNAME,
    LICHESS_ACCOUNTS,
)
from atomic_lab.gui.welcome_dialog import (
    WelcomeDialog,
    ensure_welcome_acknowledged,
    is_welcome_acknowledged,
    load_project_doc,
)
from atomic_lab.storage.database import Database


def test_welcome_dialog_gating_and_persistence(qtbot, tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "welcome.db"

    dialog = WelcomeDialog()
    qtbot.addWidget(dialog)
    assert not dialog.ack_checkbox.isChecked()
    assert not dialog.enter_button.isEnabled()
    assert dialog.enter_button.text() == "ENTER ATOMIC LAB"
    assert dialog.width() <= 760
    assert dialog.height() <= 580

    # Must not contain Developer Contacts inside WelcomeDialog
    dialog_text = " ".join(lbl.text() for lbl in dialog.findChildren(type(dialog.ack_checkbox).__bases__[0]))
    assert "slowkaru" not in dialog_text
    assert "krkrrom" not in dialog_text

    # Enabling checkbox enables primary button
    dialog.ack_checkbox.setChecked(True)
    assert dialog.enter_button.isEnabled()

    # Closing unacknowledged must NOT persist acknowledgment
    with Database(db_path) as database:
        database.migrate()
        assert not is_welcome_acknowledged(database)

        monkeypatch.setattr(WelcomeDialog, "exec", lambda self: int(QDialog.DialogCode.Rejected))
        assert ensure_welcome_acknowledged(database) is False
        assert not is_welcome_acknowledged(database)

        # Accepting WITH checkbox checked persists across fresh database sessions
        def accept_checked(self: WelcomeDialog) -> int:
            self.ack_checkbox.setChecked(True)
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(WelcomeDialog, "exec", accept_checked)
        assert ensure_welcome_acknowledged(database) is True
        assert is_welcome_acknowledged(database) is True

    # Returning user opens directly without showing WelcomeDialog again
    shown_again = {"called": False}

    def fail_if_shown(self: WelcomeDialog) -> int:
        shown_again["called"] = True
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(WelcomeDialog, "exec", fail_if_shown)
    with Database(db_path) as database:
        assert ensure_welcome_acknowledged(database) is True
    assert shown_again["called"] is False


def test_project_docs_available_verbatim() -> None:
    fair_play = load_project_doc("FAIR_PLAY.md")
    dev_note = load_project_doc("DEVELOPER_NOTE.md")
    assert "# Fair Play & Responsible Use" in fair_play
    assert "Play fair. Learn honestly." in fair_play
    assert "# A Little Note From the Dev" in dev_note
    assert "**--Kero**" in dev_note


def test_sidebar_developer_contacts_and_about_menu(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "contacts.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.show()
        qtbot.waitExposed(window)

        contacts = window.developer_contacts
        assert contacts.isVisible()
        assert DISCORD_USERNAME in contacts.discord_label.text()
        for username, url in LICHESS_ACCOUNTS:
            assert username in contacts.lichess_label.text()
            assert url in contacts.lichess_label.text()
        for username, url in CHESSCOM_ACCOUNTS:
            assert username in contacts.chesscom_label.text()
            assert url in contacts.chesscom_label.text()

        # Copy Discord button puts slowkaru onto clipboard
        contacts.copy_discord_button.click()
        assert QApplication.clipboard().text() == DISCORD_USERNAME

        # Remains visible across every page
        for row in range(window.navigation.count()):
            window.navigation.setCurrentRow(row)
            assert contacts.isVisible()

        # Sidebar collapses cleanly and exposes compact icon tooltips
        window.sidebar_toggle_button.click()
        assert window._sidebar_collapsed is True
        assert contacts.collapsed_widget.isVisible()
        assert DISCORD_USERNAME in contacts.collapsed_discord_btn.toolTip()

        # Help -> About Atomic Lab opens WelcomeDialog in about_mode
        captured = {}

        def fake_about_exec(self: WelcomeDialog) -> int:
            captured["about_mode"] = self.about_mode
            captured["button_text"] = self.enter_button.text()
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(WelcomeDialog, "exec", fake_about_exec)
        window.about_action.trigger()
        assert captured == {"about_mode": True, "button_text": "Close"}
