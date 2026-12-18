from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtGui import QCloseEvent, QGuiApplication
from PySide6.QtWidgets import QApplication
import pytest

from atomic_lab.gui.app import (
    MainWindow,
    _self_test_report_path,
    _write_measurement_startup_marker,
)
from atomic_lab.gui.themes import BOARD_PRESETS, load_appearance
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import SettingsRepository


def test_measurement_startup_marker_binds_process_run_path_and_stage(
    tmp_path,
    monkeypatch,
) -> None:
    import json
    import os

    marker_root = tmp_path / "markers"
    database_path = tmp_path / "private" / "atomic-lab.db"
    database_path.parent.mkdir()
    monkeypatch.setenv("ATOMIC_LAB_STARTUP_MARKER_ROOT", str(marker_root))
    monkeypatch.setenv("ATOMIC_LAB_MEASUREMENT_RUN_ID", "fixture-run-id")

    _write_measurement_startup_marker("database_path_validated", database_path)

    marker = json.loads(
        (marker_root / "database_path_validated.json").read_text(encoding="utf-8")
    )
    assert marker == {
        "process_id": os.getpid(),
        "run_id": "fixture-run-id",
        "timestamp": marker["timestamp"],
        "resolved_database_path": str(database_path.resolve()),
        "initialization_stage": "database_path_validated",
    }
    assert marker["timestamp"]


def test_measurement_startup_marker_fails_closed_without_run_id(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATOMIC_LAB_STARTUP_MARKER_ROOT", str(tmp_path))
    monkeypatch.delenv("ATOMIC_LAB_MEASUREMENT_RUN_ID", raising=False)

    with pytest.raises(RuntimeError, match="RUN_ID is required"):
        _write_measurement_startup_marker(
            "database_preflight_complete",
            tmp_path / "atomic-lab.db",
        )


def test_measurement_startup_marker_does_not_replace_existing(
    tmp_path,
    monkeypatch,
) -> None:
    marker_root = tmp_path / "markers"
    marker_root.mkdir()
    marker_path = marker_root / "database_initialized.json"
    marker_path.write_text("preserved", encoding="utf-8")
    monkeypatch.setenv("ATOMIC_LAB_STARTUP_MARKER_ROOT", str(marker_root))
    monkeypatch.setenv("ATOMIC_LAB_MEASUREMENT_RUN_ID", "fixture-run-id")

    with pytest.raises(FileExistsError):
        _write_measurement_startup_marker(
            "database_initialized",
            tmp_path / "atomic-lab.db",
        )
    assert marker_path.read_text(encoding="utf-8") == "preserved"


def test_main_window_builds_all_existing_pages_and_dashboard(qtbot, tmp_path) -> None:
    with Database(tmp_path / "gui.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)

        assert window.page_stack.count() == 9
        assert window.navigation.count() == 9
        labels = [window.navigation.item(i).text() for i in range(window.navigation.count())]
        assert labels == [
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
        assert "Lichess Import" not in labels
        assert window.page_stack.currentWidget() is window.home_page
        assert window.navigation_rows["analysis"] == 1
        assert window.navigation_rows["explore"] == 3
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            assert window.width() == min(1680, max(960, available.width() - 40))
            assert window.height() == min(960, max(620, available.height() - 40))
        window.show()
        qtbot.waitExposed(window)
        window.grab()


def test_saving_appearance_updates_every_board_live(qtbot, tmp_path) -> None:
    with Database(tmp_path / "live-appearance.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        settings = window.settings_page
        settings.app_theme.setCurrentIndex(settings.app_theme.findData("light"))
        settings.board_preset.setCurrentIndex(settings.board_preset.findData("lichess_blue"))

        settings.save_button.click()

        assert window.analysis_page.board_widget.board_theme == BOARD_PRESETS["lichess_blue"]
        assert window.review_page.board.board_theme == BOARD_PRESETS["lichess_blue"]
        assert window.training_page.board.board_theme == BOARD_PRESETS["lichess_blue"]
        assert load_appearance(SettingsRepository(database)).app_theme == "light"
        assert "#f4f4f4" in QApplication.instance().styleSheet()


def test_window_close_waits_for_background_import_and_training(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "closing.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.import_page._running = True
        window.training_page._generating = True
        monkeypatch.setattr(QTimer, "singleShot", lambda *_: None)
        event = QCloseEvent()

        window.closeEvent(event)

        assert not event.isAccepted()
        assert window.import_page.cancel_event.is_set()
        assert window.training_page.cancel_event.is_set()
        window.import_page._running = False
        window.training_page._generating = False


def test_performance_overlay_is_off_by_default_and_toggles_live(qtbot, tmp_path) -> None:
    with Database(tmp_path / "overlay.db") as database:
        database.migrate()
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.show()
        qtbot.waitExposed(window)

        overlay = window.performance_overlay
        assert not overlay.is_active()
        assert not overlay.isVisible()
        assert window.settings_page.performance_overlay.isChecked() is False

        window.settings_page.performance_overlay.setChecked(True)
        assert overlay.is_active()
        assert overlay.isVisible()
        assert "FPS" in overlay.fps_label.text()
        assert SettingsRepository(database).get("dev.performance_overlay") is True

        window.settings_page.performance_overlay.setChecked(False)
        assert not overlay.is_active()
        assert not overlay.isVisible()
        assert SettingsRepository(database).get("dev.performance_overlay") is False


def test_performance_overlay_restores_saved_choice_on_launch(qtbot, tmp_path) -> None:
    with Database(tmp_path / "overlay-restore.db") as database:
        database.migrate()
        SettingsRepository(database).set("dev.performance_overlay", True)

        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)

        assert window.performance_overlay.is_active()
        assert window.settings_page.performance_overlay.isChecked() is True


def test_self_test_report_path_parses_arguments() -> None:
    assert _self_test_report_path([]) is None
    assert _self_test_report_path(["--self-test"]) == ""
    assert _self_test_report_path(["--self-test=C:\\reports\\r.json"]) == "C:\\reports\\r.json"
    # A bare flag wins even when other arguments follow it.
    assert _self_test_report_path(["AtomicLab.exe", "--self-test", "extra"]) == ""
    assert _self_test_report_path(["--unrelated"]) is None


def test_self_test_flag_short_circuits_before_qt(tmp_path, monkeypatch) -> None:
    import sys

    import atomic_lab.gui.app as app_module

    report = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["AtomicLab.exe", f"--self-test={report}"])
    calls = {}

    def fake_self_test(path):
        calls["path"] = path
        return 0

    class ExplodingApplication:
        def __init__(self, *_args, **_kwargs) -> None:
            raise AssertionError("Qt must not start when --self-test is requested")

    monkeypatch.setattr(app_module, "run_storage_self_test", fake_self_test)
    monkeypatch.setattr(app_module, "QApplication", ExplodingApplication)

    assert app_module.main() == 0
    assert calls["path"] == str(report)
