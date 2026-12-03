from __future__ import annotations

import threading
from pathlib import Path

import chess
import chess.pgn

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
