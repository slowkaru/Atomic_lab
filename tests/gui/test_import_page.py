from __future__ import annotations

import threading
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import chess
import chess.pgn
from PySide6.QtCore import Qt

from atomic_lab.gui.import_page import ImportPage
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportRepository


def _atomic_pgn(white: str, move: str) -> str:
    game = chess.pgn.Game()
    game.headers["White"] = white
    game.headers["Black"] = "Bob"
    game.headers["Result"] = "*"
    game.headers["Variant"] = "Atomic"
    game.add_variation(chess.Move.from_uci(move))
    return str(game)


def test_import_page_streams_local_pgn_and_refreshes_corpus(qtbot, tmp_path: Path) -> None:
    path = tmp_path / "games.pgn"
    path.write_text(
        "\n\n".join([_atomic_pgn("Alice", "e2e4"), _atomic_pgn("Bob", "d2d4")]) + "\n",
        encoding="utf-8",
    )

    with Database(tmp_path / "import.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)
        page.path_edit.setText(str(path))
        page.import_button.click()

        qtbot.waitUntil(lambda: page.import_button.isEnabled(), timeout=5000)
        jobs = ImportRepository(database).list_jobs()
        stats = ImportRepository(database).corpus_stats()

    assert jobs[0].status == "completed"
    assert jobs[0].processed_games == 2
    assert jobs[0].imported_games == 2
    assert stats.positions == 1
    assert "Games: 2" in page.stats_label.text()
    assert page.jobs_table.rowCount() == 1


def test_import_page_enables_resume_for_cancelled_local_job(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "resume.db") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("local_pgn", str(tmp_path / "games.pgn"))
        imports.update_progress(
            job_id,
            processed_games=1,
            imported_games=1,
            skipped_games=0,
            positions_added=1,
            status="cancelled",
            checkpoint='{"next_game": 1}',
        )
        page = ImportPage(database)
        qtbot.addWidget(page)

        assert page.resume_button.isEnabled()
        assert "Resume" in page.resume_button.text()


def test_import_page_cancellation_flag_is_shared_with_worker(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "cancel.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)
        page._cancel()

        assert isinstance(page.cancel_event, threading.Event)
        assert page.cancel_event.is_set()


def test_import_page_displays_player_games_and_large_import_warning(qtbot, tmp_path: Path, monkeypatch) -> None:
    import chess.pgn
    from PySide6.QtWidgets import QMessageBox
    from atomic_lab.importing.lichess import ImportEstimate
    from atomic_lab.importing.pgn_importer import store_atomic_game

    with Database(tmp_path / "browse_import.db") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("lichess_api", "lichess:Alice")
        game = chess.pgn.Game()
        game.headers["White"] = "Alice"
        game.headers["Black"] = "Bob"
        game.headers["WhiteElo"] = "2057"
        game.headers["BlackElo"] = "1621"
        game.headers["TimeControl"] = "0+1"
        game.headers["Result"] = "1-0"
        game.headers["Variant"] = "Atomic"
        game.add_variation(chess.Move.from_uci("g1f3"))
        store_atomic_game(game, imports, job_id=job_id, source_kind="lichess_api")

        page = ImportPage(database)
        qtbot.addWidget(page)
        assert page.games_table.rowCount() == 1
        assert "Alice (2057)" in page.games_table.item(0, 0).text()
        assert "Bob (1621)" in page.games_table.item(0, 1).text()
        assert page.games_table.item(0, 3).text() == "0+1"

        page.games_table.selectRow(0)
        with qtbot.waitSignal(page.open_game_in_analysis, timeout=1000) as blocker:
            page.open_analysis_button.click()
        assert "Alice" in blocker.args[0]
        assert blocker.args[1]["WhiteElo"] == "2057"

        captured: list[str] = []

        class _FakeBox:
            def __init__(self, *_a, **_k):
                pass
            def setWindowTitle(self, *_a):
                pass
            def setIcon(self, *_a):
                pass
            def setText(self, text: str):
                captured.append(text)
            def setStandardButtons(self, *_a):
                pass
            def setDefaultButton(self, *_a):
                pass
            def exec(self):
                return QMessageBox.StandardButton.No

        monkeypatch.setattr("atomic_lab.gui.import_page.QMessageBox", type("M", (), {
            "__call__": lambda self, *a, **k: _FakeBox(),
            "Icon": QMessageBox.Icon,
            "StandardButton": QMessageBox.StandardButton,
            "warning": QMessageBox.warning,
        }))
        # Instantiate directly with patched QMessageBox class
        import atomic_lab.gui.import_page as ip_mod
        monkeypatch.setattr(ip_mod, "QMessageBox", type("FakeQMB", (), {
            "Icon": QMessageBox.Icon,
            "StandardButton": QMessageBox.StandardButton,
            "warning": QMessageBox.warning,
            "__new__": lambda cls, *a, **k: _FakeBox(),
        }))
        confirmed = page._confirm_import_estimate(
            ImportEstimate(
                username="Alice",
                source="Lichess",
                game_count=150000,
                estimated_bytes=150 * 1024 * 1024,
            )
        )
        assert confirmed is False
        assert "150000" in captured[0]
        assert "150.0 MB" in captured[0]
        assert "120 MB" in captured[0]
        page.close()


def test_import_page_shows_more_than_300_imported_games(qtbot, tmp_path: Path) -> None:
    with Database(tmp_path / "many_games.db") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("lichess_api", "lichess:HowlinD")
        for i in range(350):
            imports.add_game(
                job_id=job_id,
                source_kind="lichess_api",
                source_game_id=f"g{i}",
                white="HowlinD",
                black=f"Opp{i}",
                result="1-0",
                variant="Atomic",
                played_at=1700000000 + i,
                pgn_hash=f"hash-{i}",
            )
        page = ImportPage(database)
        qtbot.addWidget(page)
        assert page.games_table.rowCount() == 350
        assert "350" in page.games_count_label.text()
        page.close()


def _frozen_identity(account: str) -> dict[str, object]:
    return {
        "account": account,
        "since": 1_700_000_000_000,
        "until": 1_800_000_000_000,
        "sort": "dateDesc",
        "performance_type": "atomic",
        "pgn_in_json": True,
        "tags": True,
        "moves": True,
        "clocks": False,
        "evals": False,
        "ongoing": False,
        "finished": True,
        "user_maximum": 5,
    }


def test_import_page_groups_restored_lichess_runs_and_unknown_totals(
    qtbot, tmp_path: Path, monkeypatch
) -> None:
    with Database(tmp_path / "lichess_groups.db") as database:
        database.migrate()
        repository = ImportRepository(database)
        paused_id = str(uuid.uuid4())
        paused = repository.create_lichess_run(
            "Alice", export_identity=_frozen_identity("Alice"), run_id=paused_id
        )
        repository.pause_lichess_run(paused_id)
        completed = repository.create_lichess_run(
            "Alice", export_identity=_frozen_identity("Alice")
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE import_jobs SET status = 'completed' WHERE id = ?",
                (completed.job.id,),
            )
        failed = repository.create_lichess_run(
            "Alice", export_identity=_frozen_identity("Alice")
        )
        repository.record_lichess_stream_termination(failed.run_id, "failed")
        interrupted = repository.create_lichess_run(
            "Alice", export_identity=_frozen_identity("Alice")
        )
        repository.record_lichess_stream_termination(
            interrupted.run_id, "interrupted"
        )

        caller_thread = threading.get_ident()
        query_threads: list[int] = []
        original_list = ImportRepository.list_lichess_runs

        def tracked_list(repository, **kwargs):
            query_threads.append(threading.get_ident())
            return original_list(repository, **kwargs)

        monkeypatch.setattr(ImportRepository, "list_lichess_runs", tracked_list)
        page = ImportPage(database)
        qtbot.addWidget(page)
        qtbot.waitUntil(lambda: not page._lichess_runs_loading, timeout=3000)

        assert query_threads and all(thread != caller_thread for thread in query_threads)
        assert page.lichess_runs_tree.topLevelItemCount() == 1
        account_group = page.lichess_runs_tree.topLevelItem(0)
        assert account_group.text(0) == "Alice"
        assert account_group.childCount() == 4
        children = [
            account_group.child(index) for index in range(account_group.childCount())
        ]
        paused_item = next(
            item
            for item in children
            if item.data(0, Qt.ItemDataRole.UserRole) == paused_id
        )
        completed_item = next(
            item
            for item in children
            if item.data(0, Qt.ItemDataRole.UserRole) == completed.run_id
        )
        assert paused_item.text(1) == "Paused"
        assert "Source total: unknown" in paused_item.text(4)
        assert completed_item.text(1) == "Completed"
        assert {item.text(1) for item in children} == {
            "Paused",
            "Completed",
            "Failed",
            "Interrupted",
        }
        page.lichess_runs_tree.setCurrentItem(paused_item)
        assert page.resume_lichess_run_button.isEnabled()
        assert account_group.isExpanded()
        page.close()


def test_lichess_run_progress_states_and_safe_pause_resume(
    qtbot, tmp_path: Path, monkeypatch
) -> None:
    with Database(tmp_path / "lichess_progress.db") as database:
        database.migrate()
        repository = ImportRepository(database)
        run_id = str(uuid.uuid4())
        run = repository.create_lichess_run(
            "Alice", export_identity=_frozen_identity("Alice"), run_id=run_id
        )
        repository.pause_lichess_run(run_id)
        chunk = repository.create_lichess_chunk(run_id)
        assert chunk is not None
        page = ImportPage(database)
        qtbot.addWidget(page)
        qtbot.waitUntil(lambda: not page._lichess_runs_loading, timeout=3000)
        page._active_lichess_run_id = run_id
        page._running = True
        summary = repository.list_lichess_runs(limit=10)[0]
        original_chunk = summary.chunks[0]

        phases = (
            ("Downloading", "downloading", 0, None),
            ("Staging", "downloading", 3, None),
            ("Finalizing / verifying", "downloading", 3, {"state": "intent"}),
            ("Importing", "importing", 3, None),
        )
        for expected, status, received, finalization in phases:
            progress = dict(original_chunk.progress)
            progress["ndjson_received"] = received
            progress["staged"] = received
            current_chunk = replace(
                original_chunk,
                job=replace(original_chunk.job, status=status),
                progress=progress,
                finalization=finalization,
            )
            current_summary = replace(
                summary,
                chunks=(current_chunk,),
                received_games=received,
                staged_games=received,
                processed_games=2 if status == "importing" else 0,
            )
            page._lichess_runs = [current_summary]
            page._render_lichess_runs()
            page._update_active_lichess_progress()
            assert page.lichess_runs_tree.topLevelItem(0).child(0).text(1) == expected
            assert expected.lower() in page.status_label.text().lower()
        assert "source total unknown" in page.status_label.text().lower()

        capped_run = replace(
            summary.run,
            stream_termination="user_maximum_reached",
            total_games=5,
        )
        capped = replace(
            summary,
            run=capped_run,
            chunks=(),
            status="user_maximum_reached",
        )
        page._active_lichess_run_id = None
        page._running = False
        page._lichess_runs = [capped]
        page._render_lichess_runs()
        cap_item = page.lichess_runs_tree.topLevelItem(0).child(0)
        assert cap_item.text(1) == "User cap reached"
        assert "Source total: unknown" in cap_item.text(4)
        assert "not exhaustion" in cap_item.text(4)

        exhausted_run = replace(
            summary.run,
            job=replace(summary.run.job, status="completed"),
            stream_termination="stream_exhausted",
            stream_complete=True,
            total_games=3,
        )
        exhausted = replace(
            summary,
            run=exhausted_run,
            chunks=(),
            status="completed",
        )
        page._lichess_runs = [exhausted]
        page._render_lichess_runs()
        exhausted_item = page.lichess_runs_tree.topLevelItem(0).child(0)
        assert exhausted_item.text(1) == "Completed · source exhausted"
        assert "Source total: 3" in exhausted_item.text(4)

        page._active_lichess_run_id = run_id
        page._running = True

        page._running = False
        captured: dict[str, object] = {}
        release_worker = threading.Event()

        def fake_pipeline(*args, **kwargs):
            captured["run_id"] = kwargs["run_id"]
            captured["since"] = kwargs["since"]
            captured["until"] = kwargs["until"]
            captured["max_games"] = kwargs["max_games"]
            captured["cancel_event"] = kwargs["cancel_event"]
            assert release_worker.wait(3)
            return SimpleNamespace(
                importing=SimpleNamespace(
                    run=run,
                    cancelled=True,
                    completed_run=False,
                    records_processed=0,
                )
            )

        monkeypatch.setattr(
            "atomic_lab.gui.import_page.stage_and_import_lichess_run",
            fake_pipeline,
        )
        identity = run.export_identity
        page._lichess_runs = repository.list_lichess_runs(limit=10)
        page._render_lichess_runs()
        page.lichess_runs_tree.setCurrentItem(
            page.lichess_runs_tree.topLevelItem(0).child(0)
        )
        page._update_lichess_run_actions()
        assert page.resume_lichess_run_button.isEnabled()
        page.resume_lichess_run_button.click()
        page._begin_lichess_pipeline(
            "Alice",
            run_id=run_id,
            since=identity["since"],
            until=identity["until"],
            max_games=identity["user_maximum"],
        )
        qtbot.waitUntil(lambda: "cancel_event" in captured, timeout=3000)
        page._pause_lichess_run()
        assert captured["cancel_event"].is_set()
        release_worker.set()
        qtbot.waitUntil(lambda: page._lichess_pipeline_worker is None, timeout=3000)
        qtbot.waitUntil(
            lambda: repository.get_lichess_run(run_id).job.status == "paused",
            timeout=3000,
        )
        assert captured["run_id"] == run_id
        assert captured["since"] == identity["since"]
        assert captured["until"] == identity["until"]
        assert captured["max_games"] == identity["user_maximum"]
        assert page._lichess_pause_requested
        assert page._running is False
        page.close()


def test_lichess_run_start_cancel_and_invalid_resume_controls(
    qtbot, tmp_path: Path, monkeypatch
) -> None:
    with Database(tmp_path / "lichess_controls.db") as database:
        database.migrate()
        page = ImportPage(database)
        qtbot.addWidget(page)
        started: list[bool] = []
        monkeypatch.setattr(page, "_start_api", lambda: started.append(True))
        page.start_lichess_run_button.click()
        assert started == [True]

        page._resume_selected_lichess_run()
        assert page._active_lichess_run_id is None

        page._active_lichess_run_id = str(uuid.uuid4())
        page._running = True
        page.cancel_event = threading.Event()
        page._cancel_lichess_run()
        assert page.cancel_event.is_set()
        assert page._lichess_pause_requested is False
        assert "Cancelling" in page.status_label.text()
        page._active_lichess_run_id = None
        page._running = False
        page.close()


def test_lichess_run_empty_state_and_large_list_pagination(
    qtbot, tmp_path: Path
) -> None:
    with Database(tmp_path / "lichess_pages.db") as database:
        database.migrate()
        repository = ImportRepository(database)
        empty_page = ImportPage(database)
        qtbot.addWidget(empty_page)
        qtbot.waitUntil(lambda: not empty_page._lichess_runs_loading, timeout=3000)
        assert empty_page.lichess_runs_tree.topLevelItemCount() == 1
        assert empty_page.lichess_runs_tree.topLevelItem(0).text(0) == "No Lichess runs yet"
        empty_page.close()

        for _ in range(101):
            repository.create_lichess_run("Bulk")
        page = ImportPage(database)
        qtbot.addWidget(page)
        qtbot.waitUntil(lambda: not page._lichess_runs_loading, timeout=5000)
        assert page._lichess_runs[0].run.account == "Bulk"
        assert page.lichess_runs_tree.topLevelItem(0).childCount() == 100
        assert not page.load_more_lichess_runs_button.isHidden()
        page.load_more_lichess_runs_button.click()
        qtbot.waitUntil(
            lambda: not page._lichess_runs_loading
            and len(page._lichess_runs) == 101,
            timeout=5000,
        )
        assert page.lichess_runs_tree.topLevelItem(0).childCount() == 101
        assert page.load_more_lichess_runs_button.isHidden()
        page.close()
