"""Regression tests for the Explorer startup-contention fix.

Explorer used to run corpus-wide database queries from ``ExplorePage.__init__``
on the shared GUI-thread SQLite connection, so MainWindow construction waited
behind them. These tests pin the corrected behaviour:

* constructing Explorer (and MainWindow) performs no corpus queries;
* the corpus load starts asynchronously on the first Explorer visit, once;
* the load runs on an isolated read-only connection owned by the worker thread;
* stale / duplicate / destroyed-widget requests are handled safely.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

from atomic_lab.domain.game import GameSession
from atomic_lab.gui.app import MainWindow
from atomic_lab.gui.explore_page import ExplorePage
from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.database import Database
from atomic_lab.storage.explorer import ExplorerFilters, ExplorerRepository
from atomic_lab.storage.repositories import ImportRepository

_DEFAULT_GAME_LIMIT = ExplorerRepository.DEFAULT_GAME_LIMIT


def _import_game(
    database: Database,
    *,
    moves: tuple[str, ...] = ("e2e4", "e7e5", "g1f3"),
) -> None:
    session = GameSession()
    for move in moves:
        session.play(move)
    pgn = export_session(
        session,
        white="Alice",
        black="Bob",
        result="1-0",
        extra_headers={"Date": "2025.03.01", "Site": "test"},
    )
    repository = ImportRepository(database)
    job_id = repository.create_job("local_pgn", "explore-startup.pgn")
    stored, _ = store_pgn_text(pgn, repository, job_id=job_id, source_kind="local_pgn")
    assert stored


def _count_summaries(monkeypatch) -> list[int]:
    """Count real ``position_summary`` invocations without changing behaviour."""
    counter = [0]
    original = ExplorerRepository.position_summary

    def counting(self, key, filters=ExplorerFilters(), *, game_limit=_DEFAULT_GAME_LIMIT, connection=None):
        counter[0] += 1
        return original(self, key, filters, game_limit=game_limit, connection=connection)

    monkeypatch.setattr(ExplorerRepository, "position_summary", counting)
    return counter


def test_deferred_construction_does_not_query_corpus(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "explorer-deferred.db") as database:
        database.migrate()
        _import_game(database)
        counter = _count_summaries(monkeypatch)

        page = ExplorePage(database, defer_initial_load=True)
        qtbot.addWidget(page)

        assert counter[0] == 0
        assert page._query_is_current is False
        assert page._loaded is False
        assert not page._worker_pool.activeThreadCount()
        page.close()


def test_mainwindow_startup_does_not_run_explorer_queries(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "explorer-startup.db") as database:
        database.migrate()
        _import_game(database)
        counter = _count_summaries(monkeypatch)

        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.show()
        qtbot.waitUntil(lambda: window.home_page._dashboard_cache_valid, timeout=5000)

        # Home loaded, yet Explorer never touched the corpus during startup.
        assert window.explore_page._loaded is False
        assert window.explore_page._query_is_current is False
        assert counter[0] == 0
        window.close()


def test_home_becomes_interactive_while_explorer_stays_unloaded(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-home-interactive.db") as database:
        database.migrate()
        _import_game(database)

        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.show()
        qtbot.waitUntil(lambda: window.home_page._dashboard_cache_valid, timeout=5000)

        assert window.page_stack.currentWidget() is window.home_page
        assert window.explore_page._loaded is False
        window.close()


def test_first_explorer_visit_starts_the_load(qtbot, tmp_path) -> None:
    with Database(tmp_path / "explorer-first-visit.db") as database:
        database.migrate()
        _import_game(database)
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.show()
        qtbot.waitUntil(lambda: window.home_page._dashboard_cache_valid, timeout=5000)

        page = window.explore_page
        assert page._loaded is False
        assert page.status_label.text() != ""

        window._navigate("explore")
        assert page._loading is True
        qtbot.waitUntil(lambda: page._loaded and page._query_is_current, timeout=5000)
        assert page.move_table.rowCount() == 1
        window.close()


def test_returning_to_loaded_explorer_does_not_reload(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "explorer-return.db") as database:
        database.migrate()
        _import_game(database)
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.show()
        qtbot.waitUntil(lambda: window.home_page._dashboard_cache_valid, timeout=5000)

        page = window.explore_page
        window._navigate("explore")
        qtbot.waitUntil(lambda: page._loaded and page._query_is_current, timeout=5000)

        after_first_load = _count_summaries(monkeypatch)
        assert after_first_load[0] == 0

        window._navigate("home")
        window._navigate("explore")
        qtbot.waitUntil(lambda: window.page_stack.currentWidget() is page, timeout=5000)
        qtbot.wait(400)

        # A second visit reuses the cached results: no new corpus query runs.
        assert after_first_load[0] == 0
        assert page._query_is_current is True
        assert page.move_table.rowCount() == 1
        window.close()


def test_refresh_of_unloaded_explorer_is_a_noop(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "explorer-refresh-deferred.db") as database:
        database.migrate()
        _import_game(database)
        counter = _count_summaries(monkeypatch)

        page = ExplorePage(database, defer_initial_load=True)
        qtbot.addWidget(page)
        # A hidden, never-loaded page must not start a corpus query.
        page.refresh()
        qtbot.wait(200)
        assert counter[0] == 0
        assert page._loading is False
        page.close()


def test_import_completion_refreshes_a_loaded_explorer(qtbot, tmp_path, monkeypatch) -> None:
    with Database(tmp_path / "explorer-stale.db") as database:
        database.migrate()
        _import_game(database)
        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.show()
        qtbot.waitUntil(lambda: window.home_page._dashboard_cache_valid, timeout=5000)

        page = window.explore_page
        window._navigate("explore")
        qtbot.waitUntil(lambda: page._loaded and page._query_is_current, timeout=5000)

        counter = _count_summaries(monkeypatch)
        _import_game(database, moves=("d2d4",))
        # The importer announcing new games must invalidate and reload Explorer.
        window.import_page.import_completed.emit()
        qtbot.waitUntil(lambda: counter[0] >= 1, timeout=5000)
        window.close()


def test_explorer_queries_use_an_isolated_worker_thread_connection(
    qtbot, tmp_path, monkeypatch
) -> None:
    with Database(tmp_path / "explorer-isolation.db") as database:
        database.migrate()
        _import_game(database)
        database.connection.execute(
            "UPDATE imported_games SET white_elo = '1500' WHERE white = 'Alice'"
        )
        database.connection.commit()

        main_thread = threading.get_ident()
        connection_threads: list[int] = []
        records: list[dict] = []

        original_read = Database.read_connection

        @contextmanager
        def spy_read(self):
            connection_threads.append(threading.get_ident())
            with original_read(self) as connection:
                yield connection

        monkeypatch.setattr(Database, "read_connection", spy_read)

        original_summary = ExplorerRepository.position_summary

        def spy_summary(self, key, filters=ExplorerFilters(), *, game_limit=_DEFAULT_GAME_LIMIT, connection=None):
            query_only = (
                connection.execute("PRAGMA query_only").fetchone()[0]
                if connection is not None
                else None
            )
            records.append(
                {
                    "thread": threading.get_ident(),
                    "connection": connection,
                    "query_only": query_only,
                    "filters": filters,
                }
            )
            return original_summary(self, key, filters, game_limit=game_limit, connection=connection)

        monkeypatch.setattr(ExplorerRepository, "position_summary", spy_summary)

        page = ExplorePage(database, defer_initial_load=True)
        qtbot.addWidget(page)
        page.ensure_loaded()
        qtbot.waitUntil(lambda: page._loaded, timeout=5000)

        assert records
        record = records[0]
        # The query ran off the GUI thread, on a connection created in that same
        # worker thread, and that connection is the read-only Explorer one.
        assert record["thread"] != main_thread
        assert record["thread"] in connection_threads
        assert record["connection"] is not database.connection
        assert record["query_only"] == 1

        page.min_elo_filter.setText("1500")
        qtbot.waitUntil(
            lambda: len(records) >= 2 and page._query_is_current,
            timeout=5000,
        )
        filtered_record = records[-1]
        assert filtered_record["filters"].min_elo == "1500"
        assert filtered_record["thread"] != main_thread
        assert filtered_record["thread"] in connection_threads
        assert filtered_record["query_only"] == 1
        page.close()


def test_destroying_explorer_during_active_query_is_safe(
    qtbot, tmp_path, monkeypatch
) -> None:
    with Database(tmp_path / "explorer-destroy.db") as database:
        database.migrate()
        _import_game(database)

        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        original = ExplorerRepository.position_summary

        def slow(self, key, filters=ExplorerFilters(), *, game_limit=_DEFAULT_GAME_LIMIT, connection=None):
            started.set()
            release.wait(5)
            try:
                return original(self, key, filters, game_limit=game_limit, connection=connection)
            finally:
                finished.set()

        monkeypatch.setattr(ExplorerRepository, "position_summary", slow)

        page = ExplorePage(database, defer_initial_load=True)
        page.ensure_loaded()
        qtbot.waitUntil(started.is_set, timeout=5000)

        release.set()
        # Tear the widget down while the worker is still finishing; the relay is
        # parented to the page, so any late callback is dropped rather than
        # touching a deleted Qt object.
        page.setParent(None)
        page.deleteLater()
        qtbot.waitUntil(finished.is_set, timeout=5000)
        # Let the deferred deletion and any queued callbacks drain without error.
        for _ in range(5):
            qtbot.wait(50)
