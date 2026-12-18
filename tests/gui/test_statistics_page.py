from __future__ import annotations

from pathlib import Path

from atomic_lab.gui.statistics_page import ALL_VARIANTS, StatisticsPage
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ImportRepository, SettingsRepository


def _seed(database: Database) -> None:
    SettingsRepository(database).set("player.lichess_username", "mainuser")
    imports = ImportRepository(database)
    job_id = imports.create_job("lichess_api", "mainuser", total_games=0)
    rows = [
        ("mainuser", "rival", "1-0", "Atomic", "2024.01.05", "a"),
        ("mainuser", "rival", "0-1", "Atomic", "2024.02.05", "b"),
        ("rival", "mainuser", "1-0", "Atomic", "2024.02.06", "c"),
        ("rival", "mainuser", "1/2-1/2", "Atomic", "2024.03.06", "d"),
        ("mainuser", "other", "1-0", "Standard", "2024.03.07", "e"),
    ]
    for white, black, result, variant, date_played, token in rows:
        imports.add_game_with_positions(
            job_id=job_id,
            source_kind="lichess_api",
            source_game_id=token,
            white=white,
            black=black,
            result=result,
            variant=variant,
            played_at=None,
            pgn_hash=token,
            positions=[],
            date_played=date_played,
        )


def test_statistics_page_shows_player_results(qtbot, tmp_path: Path) -> None:
    database = Database(tmp_path / "stats.db")
    database.migrate()
    _seed(database)
    page = StatisticsPage(database)
    qtbot.addWidget(page)

    assert page.summary_labels["result_player"].text() == "mainuser"
    # All five games the player played, across every variant.
    assert page.summary_labels["result_games"].text() == "5"
    assert page.summary_labels["result_record"].text() == "2 / 2 / 1"
    assert page.summary_labels["result_win_rate"].text().endswith("%")
    assert page.platform_table.rowCount() >= 1
    assert page.platform_table.item(0, 1).text() != ""
    assert page.opponent_table.rowCount() == 2
    assert page.opponent_table.item(0, 0).text() == "rival"
    database.close()


def test_statistics_page_variant_filter_changes_totals(qtbot, tmp_path: Path) -> None:
    database = Database(tmp_path / "stats.db")
    database.migrate()
    _seed(database)
    page = StatisticsPage(database)
    qtbot.addWidget(page)

    assert page.variant_combo.findText(ALL_VARIANTS) == 0
    assert page.variant_combo.findText("Standard") >= 0

    page.variant_combo.setCurrentText("Standard")
    # Only the Standard game remains: a win as White.
    assert page.summary_labels["result_games"].text() == "1"
    assert page.summary_labels["result_record"].text() == "1 / 0 / 0"
    database.close()


def test_statistics_page_handles_empty_database(qtbot, tmp_path: Path) -> None:
    database = Database(tmp_path / "stats.db")
    database.migrate()
    page = StatisticsPage(database)
    qtbot.addWidget(page)

    assert page.summary_labels["result_player"].text() == "No account configured"
    assert page.summary_labels["result_games"].text() == "0"
    assert page.summary_labels["imported_games"].text() == "0"
    assert page.summary_labels["rating"].text() == "—"
    database.close()
