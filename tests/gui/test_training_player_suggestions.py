from __future__ import annotations

import threading

import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCompleter

from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.training_page import TrainingPage
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, ImportRepository


def _database(path) -> Database:
    database = Database(path)
    database.migrate()
    return database


def _add_named_game(database: Database, white: str, black: str) -> None:
    GameRepository(database).create(
        white,
        black,
        "*",
        "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "",
        "test",
    )


def test_mainwindow_and_training_construction_do_not_query_player_names(
    qtbot, tmp_path, monkeypatch
) -> None:
    def unexpected_query(*_args, **_kwargs):
        raise AssertionError("player suggestions must not load during construction")

    monkeypatch.setattr(ImportRepository, "distinct_players", unexpected_query)
    with _database(tmp_path / "lazy-suggestions-construction.db") as database:
        window = MainWindow(database, engine_path=None, first_run=False)
        qtbot.addWidget(window)

        assert window.training_page._player_suggestions is None
        assert window.training_page.player_suggestions_status.text() == (
            "Player names load when Training opens."
        )


def test_first_activation_loads_once_and_navigation_uses_cached_completer(
    qtbot, tmp_path, monkeypatch
) -> None:
    started = threading.Event()
    release = threading.Event()
    calls = []

    def load(_repository, limit=50, *, connection=None):
        calls.append((threading.get_ident(), connection))
        started.set()
        assert release.wait(5)
        return ["Ada", "Boris"]

    monkeypatch.setattr(ImportRepository, "distinct_players", load)
    with _database(tmp_path / "lazy-suggestions-cache.db") as database:
        _add_named_game(database, "Ada", "Boris")
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.show()
        assert started.wait(2)

        page.mode.setCurrentText("player_mistakes")
        page._refresh_player_suggestions()
        assert len(calls) == 1
        release.set()
        qtbot.waitUntil(lambda: page._player_suggestions == ("Ada", "Boris"))

        completer = page.username_edit.completer()
        assert completer is not None
        assert completer.caseSensitivity() == Qt.CaseSensitivity.CaseInsensitive
        assert completer.model().stringList() == ["Ada", "Boris"]
        assert page.username_edit.isVisible()
        page.username_edit.setText("aDa")
        assert page.username_edit.text() == "aDa"

        page.hide()
        page.show()
        page._refresh_player_suggestions()
        qtbot.wait(25)
        assert len(calls) == 1


def test_suggestions_use_worker_owned_read_connection(qtbot, tmp_path, monkeypatch) -> None:
    observed = []
    original = ImportRepository.distinct_players

    def record(repository, limit=50, *, connection=None):
        observed.append((threading.get_ident(), connection))
        return original(repository, limit=limit, connection=connection)

    monkeypatch.setattr(ImportRepository, "distinct_players", record)
    with _database(tmp_path / "lazy-suggestions-connection.db") as database:
        _add_named_game(database, "Ada", "Boris")
        gui_thread = threading.get_ident()
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(lambda: page._player_suggestions is not None)

        assert len(observed) == 1
        worker_thread, connection = observed[0]
        assert worker_thread != gui_thread
        assert connection is not database.connection
        assert page._player_suggestions == ("Ada", "Boris")


def test_mainwindow_training_navigation_reuses_loaded_suggestions(
    qtbot, tmp_path, monkeypatch
) -> None:
    calls = []

    def load(_repository, limit=50, *, connection=None):
        calls.append(threading.get_ident())
        return ["Ada"]

    monkeypatch.setattr(ImportRepository, "distinct_players", load)
    with _database(tmp_path / "lazy-suggestions-navigation.db") as database:
        window = MainWindow(database, engine_path=None, first_run=False)
        qtbot.addWidget(window)
        window.show()
        window.navigation.setCurrentRow(window.navigation_rows["training"])
        qtbot.waitUntil(
            lambda: window.training_page._player_suggestions == ("Ada",)
        )

        window.navigation.setCurrentRow(window.navigation_rows["home"])
        window.navigation.setCurrentRow(window.navigation_rows["training"])
        qtbot.wait(25)

        assert len(calls) == 1


def test_invalidation_reloads_and_stale_results_are_discarded(
    qtbot, tmp_path, monkeypatch
) -> None:
    first_started = threading.Event()
    release_first = threading.Event()
    calls = []

    def load(_repository, limit=50, *, connection=None):
        calls.append(threading.get_ident())
        if len(calls) == 1:
            first_started.set()
            assert release_first.wait(5)
            return ["Stale"]
        return ["Current"]

    monkeypatch.setattr(ImportRepository, "distinct_players", load)
    with _database(tmp_path / "lazy-suggestions-stale.db") as database:
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.show()
        assert first_started.wait(2)

        page.invalidate_player_suggestions()
        release_first.set()
        qtbot.waitUntil(lambda: page._player_suggestions == ("Current",))

        assert len(calls) == 2
        assert page.username_edit.completer().model().stringList() == ["Current"]


def test_import_invalidation_and_controlled_error_retry_keep_page_usable(
    qtbot, tmp_path, monkeypatch
) -> None:
    calls = []

    def load(_repository, limit=50, *, connection=None):
        calls.append(threading.get_ident())
        if len(calls) == 1:
            return ["Before import"]
        if len(calls) == 2:
            raise RuntimeError("temporary read failure")
        return ["After import"]

    monkeypatch.setattr(ImportRepository, "distinct_players", load)
    with _database(tmp_path / "lazy-suggestions-retry.db") as database:
        window = MainWindow(database, engine_path=None, first_run=False)
        qtbot.addWidget(window)
        page = window.training_page
        window.show()
        window.navigation.setCurrentRow(window.navigation_rows["training"])
        qtbot.waitUntil(lambda: page._player_suggestions == ("Before import",))

        window.import_page.import_completed.emit()
        qtbot.waitUntil(
            lambda: page._player_suggestions_failed_generation
            == page._player_suggestions_generation
        )
        assert "temporary read failure" in page.player_suggestions_status.text()
        page.mode.setCurrentText("player_mistakes")
        assert page.retry_player_suggestions_button.isVisible()
        page.username_edit.setText("typed while unavailable")
        assert page.username_edit.text() == "typed while unavailable"
        assert page.username_edit.isEnabled()

        page.retry_player_suggestions_button.click()
        qtbot.waitUntil(lambda: page._player_suggestions == ("After import",))
        assert len(calls) == 3
        assert page.username_edit.completer().model().stringList() == ["After import"]


def test_empty_result_is_cached_without_becoming_a_failure(
    qtbot, tmp_path, monkeypatch
) -> None:
    calls = []

    def load(_repository, limit=50, *, connection=None):
        calls.append(threading.get_ident())
        return []

    monkeypatch.setattr(ImportRepository, "distinct_players", load)
    with _database(tmp_path / "lazy-suggestions-empty.db") as database:
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(lambda: page._player_suggestions == ())

        assert len(calls) == 1
        assert page.player_suggestions_status.text() == "No player names found."
        assert not page.retry_player_suggestions_button.isVisible()


def test_destroyed_page_receives_no_worker_callback(qtbot, tmp_path, monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()
    calls = []

    def load(_repository, limit=50, *, connection=None):
        calls.append(threading.get_ident())
        started.set()
        assert release.wait(5)
        return []

    monkeypatch.setattr(ImportRepository, "distinct_players", load)
    with _database(tmp_path / "lazy-suggestions-destroyed.db") as database:
        page = TrainingPage(database, engine_path=None)
        qtbot.addWidget(page)
        page.show()
        assert started.wait(2)
        page.deleteLater()
        qtbot.waitUntil(lambda: not shiboken6.isValid(page))
        release.set()
        qtbot.wait(50)

        assert len(calls) == 1


def test_database_mutation_handlers_invalidate_player_suggestions(
    qtbot, tmp_path, monkeypatch
) -> None:
    with _database(tmp_path / "lazy-suggestions-mutations.db") as database:
        window = MainWindow(database, engine_path=None, first_run=False)
        qtbot.addWidget(window)
        calls = []
        monkeypatch.setattr(
            window.training_page,
            "invalidate_player_suggestions",
            lambda: calls.append("invalidated"),
        )
        monkeypatch.setattr(window.training_page, "refresh_quizzes", lambda *_args: None)
        for page, method in (
            (window.database_page, "refresh"),
            (window.import_page, "_refresh"),
            (window.review_page, "refresh_saved_games"),
            (window.explore_page, "refresh"),
            (window.statistics_page, "refresh"),
            (window.home_page, "invalidate_data"),
        ):
            monkeypatch.setattr(page, method, lambda *_args, **_kwargs: None)

        window._on_review_completed(1)
        window._on_database_cleared()
        window._on_database_restored()
        window._on_database_updated()

        assert calls == ["invalidated"] * 4
