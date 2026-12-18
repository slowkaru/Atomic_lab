from __future__ import annotations

from PySide6.QtWidgets import QApplication, QDialog

from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.developer_contacts import (
    CHESSCOM_ACCOUNTS,
    DISCORD_USERNAME,
    LICHESS_ACCOUNTS,
)
from atomic_lab.gui.explore_page import ExplorePage
from atomic_lab.gui.welcome_dialog import (
    NameSetupDialog,
    WelcomeDialog,
    ensure_profile_setup,
    ensure_welcome_acknowledged,
    get_display_name,
    is_profile_set_up,
    is_welcome_acknowledged,
    load_project_doc,
    register_launch,
    save_display_name,
)
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import SettingsRepository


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
    monkeypatch.setattr(ExplorePage, "_start_query", lambda _self: None)
    monkeypatch.setattr(ExplorePage, "_run_backfill_batch", lambda _self: None)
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
        window.close()


def test_name_setup_dialog_rejects_blank_and_accepts_names(qtbot) -> None:
    dialog = NameSetupDialog()
    qtbot.addWidget(dialog)
    assert dialog.continue_button.text() == "Continue"

    # Empty and whitespace-only names must be rejected.
    for blank in ("", "   ", "\t\n "):
        dialog.name_input.setText(blank)
        dialog.continue_button.click()
        assert dialog.result() != int(QDialog.DialogCode.Accepted)
        assert dialog.error_label.text()

    # Normal names, spaces and Unicode are accepted.
    dialog.name_input.setText("Kero")
    dialog.continue_button.click()
    assert dialog.result() == int(QDialog.DialogCode.Accepted)

    unicode_dialog = NameSetupDialog()
    qtbot.addWidget(unicode_dialog)
    unicode_dialog.name_input.setText("李 雷")
    unicode_dialog.continue_button.click()
    assert unicode_dialog.result() == int(QDialog.DialogCode.Accepted)


def test_register_launch_reports_first_launch_once(tmp_path) -> None:
    with Database(tmp_path / "launch.db") as database:
        database.migrate()
        assert register_launch(database) is True
        assert register_launch(database) is False
        assert register_launch(database) is False


def test_ensure_profile_setup_skips_users_who_already_have_a_name(tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "skip.db") as database:
        database.migrate()
        save_display_name(database, "Kero")
        assert is_profile_set_up(database) is True
        assert get_display_name(database) == "Kero"

        calls = {"shown": 0}

        def fail_if_shown(self: NameSetupDialog) -> int:
            calls["shown"] += 1
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(NameSetupDialog, "exec", fail_if_shown)
        assert ensure_profile_setup(database) == "Kero"
        assert calls["shown"] == 0


def test_ensure_profile_setup_prompts_upgrade_user_without_name(tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "upgrade.db") as database:
        database.migrate()
        # An existing install that already has settings but no profile name.
        repository = SettingsRepository(database)
        repository.set("engine.depth", 21)
        repository.set("player.lichess_username", "slowkaro")

        def accept_with_name(self: NameSetupDialog) -> int:
            self.name_input.setText("Kero")
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(NameSetupDialog, "exec", accept_with_name)
        assert ensure_profile_setup(database) == "Kero"

        # Existing configuration is preserved untouched.
        assert repository.get("engine.depth") == 21
        assert repository.get("player.lichess_username") == "slowkaro"
        assert get_display_name(database) == "Kero"
        assert is_profile_set_up(database) is True


def test_first_run_dialog_personalizes_home_greeting(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "first-run.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        assert window.home_page.welcome_title.text() == "Welcome!"

        def accept_with_name(self: NameSetupDialog) -> int:
            self.name_input.setText("Kero")
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(NameSetupDialog, "exec", accept_with_name)
        window._present_first_run_setup()

        assert get_display_name(database) == "Kero"
        assert window.home_page.welcome_title.accessibleName() == "Welcome, Kero!"
        assert "<span style='color:#d94f70;'>Kero</span>" in window.home_page.welcome_title.text()
        assert window.home_page.name_input.isHidden()
        assert window.settings_page.display_name.text() == "Kero"


def test_greeting_uses_launch_history_not_tab_navigation(qtbot, tmp_path) -> None:
    db_path = tmp_path / "greeting.db"

    with Database(db_path) as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)

        window.settings_page.display_name.setText("Kero")
        window.settings_page.save_profile_button.click()
        assert window.home_page.welcome_title.accessibleName() == "Welcome, Kero!"

        # Navigating between tabs must not change the greeting.
        for row in range(window.navigation.count()):
            window.navigation.setCurrentRow(row)
            assert window.home_page.welcome_title.accessibleName() == "Welcome, Kero!"

        # The window's shutdown is asynchronous: the drain only finalizes once
        # the database has actually closed. Wait for that barrier before the
        # returning window is created, so the two windows never share a live
        # database and cannot race each other's shutdown.
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_finalized, timeout=15000)
        assert window._shutdown_finalized

    # A brand new launch (same database file, reopened) is a returning launch.
    with Database(db_path) as returning_database:
        returning_database.migrate()
        returning_window = MainWindow(returning_database, engine_path=None)
        qtbot.addWidget(returning_window)
        assert returning_window.home_page.welcome_title.accessibleName() == "Welcome back, Kero!"


def test_settings_rejects_blank_name_and_updates_home_immediately(qtbot, tmp_path) -> None:
    with Database(tmp_path / "settings-profile.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        repository = SettingsRepository(database)

        window.settings_page.display_name.setText("   ")
        window.settings_page.save_profile_button.click()
        assert repository.get("profile.display_name", None) is None
        assert "empty" in window.settings_page.profile_status.text().lower()

        window.settings_page.display_name.setText("Kero")
        window.settings_page.save_profile_button.click()
        assert repository.get("profile.display_name") == "Kero"
        assert window.home_page.welcome_title.accessibleName() == "Welcome, Kero!"

        # Changing the name does not disturb unrelated settings.
        repository.set("engine.threads", 3)
        window.settings_page.display_name.setText("Kero Two")
        window.settings_page.save_profile_button.click()
        assert repository.get("engine.threads") == 3
        assert get_display_name(database) == "Kero Two"


def test_display_name_persists_across_restart(qtbot, tmp_path) -> None:
    with Database(tmp_path / "persist.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.settings_page.display_name.setText("Kero")
        window.settings_page.save_profile_button.click()
        window.close()

        restarted = MainWindow(database, engine_path=None)
        qtbot.addWidget(restarted)
        assert restarted.settings_page.display_name.text() == "Kero"
        assert get_display_name(database) == "Kero"
