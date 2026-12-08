from __future__ import annotations

from pathlib import Path

from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    ImportRepository,
    SettingsRepository,
    StatisticsRepository,
)


def open_database(path: Path) -> Database:
    database = Database(path)
    database.migrate()
    return database


def _add_game(
    imports: ImportRepository,
    job_id: int,
    *,
    white: str,
    black: str,
    result: str,
    source_kind: str = "lichess_api",
    variant: str = "Atomic",
    pgn_hash: str,
    date_played: str | None = None,
    played_at: int | None = None,
) -> int | None:
    game_id, _ = imports.add_game_with_positions(
        job_id=job_id,
        source_kind=source_kind,
        source_game_id=pgn_hash,
        white=white,
        black=black,
        result=result,
        variant=variant,
        played_at=played_at,
        pgn_hash=pgn_hash,
        positions=[],
        date_played=date_played,
    )
    return game_id


def _seed_imported_games(database: Database) -> None:
    imports = ImportRepository(database)
    job_id = imports.create_job("lichess_api", "mainuser", total_games=0)
    # mainuser plays four games as White and three as Black.
    _add_game(imports, job_id, white="mainuser", black="rival1", result="1-0",
              pgn_hash="w1", date_played="2024.01.05")
    _add_game(imports, job_id, white="mainuser", black="rival1", result="1-0",
              pgn_hash="w2", date_played="2024.02.05")
    _add_game(imports, job_id, white="mainuser", black="rival2", result="0-1",
              pgn_hash="w3", date_played="2024.02.11")
    _add_game(imports, job_id, white="mainuser", black="rival2", result="1/2-1/2",
              pgn_hash="w4", date_played="2024.03.01")
    _add_game(imports, job_id, white="rival1", black="mainuser", result="0-1",
              pgn_hash="b1", date_played="2024.03.02", source_kind="chesscom_api")
    _add_game(imports, job_id, white="rival2", black="mainuser", result="1-0",
              pgn_hash="b2", date_played="2024.03.03", source_kind="chesscom_api")
    _add_game(imports, job_id, white="rival2", black="mainuser", result="1/2-1/2",
              pgn_hash="b3", date_played="2024.03.04", source_kind="chesscom_api")


def test_game_performance_derives_totals_from_stored_records(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    SettingsRepository(database).set("player.lichess_username", "mainuser")
    _seed_imported_games(database)

    performance = StatisticsRepository(database).game_performance()

    assert performance.configured is True
    assert performance.username == "mainuser"
    # 2 wins + 1 loss + 1 draw as White, 1 win + 1 loss + 1 draw as Black.
    assert performance.overall.games == 7
    assert performance.overall.wins == 3
    assert performance.overall.losses == 2
    assert performance.overall.draws == 2
    assert performance.overall.win_rate == round(3 * 100.0 / 7, 1)
    # Score = (3 + 2 * 0.5) / 7.
    assert performance.overall.score_percent == round((3 + 1.0) * 100.0 / 7, 1)
    assert performance.as_white.games == 4
    assert performance.as_white.wins == 2
    assert performance.as_black.games == 3
    assert performance.as_black.wins == 1
    database.close()


def test_game_performance_breakdowns_by_platform_opponent_and_month(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    SettingsRepository(database).set("player.lichess_username", "mainuser")
    _seed_imported_games(database)

    performance = StatisticsRepository(database).game_performance()

    platforms = {entry.label: entry.tally for entry in performance.by_platform}
    assert platforms["Lichess"].games == 4
    assert platforms["Lichess"].wins == 2
    assert platforms["Chess.com"].games == 3
    assert platforms["Chess.com"].wins == 1

    opponents = {entry.label: entry.tally for entry in performance.by_opponent}
    assert opponents["rival1"].games == 3
    assert opponents["rival1"].wins == 3
    assert opponents["rival2"].games == 4

    periods = {entry.label: entry.tally for entry in performance.by_period}
    assert periods["2024-01"].games == 1
    assert periods["2024-02"].games == 2
    assert periods["2024-03"].games == 4
    database.close()


def test_game_performance_without_account_only_reports_platform_totals(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    _seed_imported_games(database)

    performance = StatisticsRepository(database).game_performance()

    assert performance.configured is False
    assert performance.username is None
    assert performance.overall.games == 0
    # Platform breakdown still counts stored games but does not invent results.
    platforms = {entry.label: entry.tally for entry in performance.by_platform}
    assert platforms["Lichess"].games == 4
    assert platforms["Lichess"].wins == 0
    assert performance.by_opponent == ()
    database.close()


def test_game_performance_ignores_unknown_results_and_missing_dates(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    SettingsRepository(database).set("player.lichess_username", "mainuser")
    imports = ImportRepository(database)
    job_id = imports.create_job("lichess_api", "mainuser", total_games=0)
    _add_game(imports, job_id, white="mainuser", black="rival", result="1-0",
              pgn_hash="ok", date_played="2024.05.01")
    # Unknown result and missing date: counted for the player but not attributed.
    _add_game(imports, job_id, white="mainuser", black="rival", result="*",
              pgn_hash="unknown", date_played=None)
    _add_game(imports, job_id, white="mainuser", black="rival", result="1-0",
              pgn_hash="nodate", date_played=None)

    performance = StatisticsRepository(database).game_performance()

    assert performance.overall.games == 2
    assert performance.overall.wins == 2
    assert {entry.label for entry in performance.by_period} == {"2024-05"}
    database.close()


def test_game_performance_variant_filter_and_options(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    SettingsRepository(database).set("player.lichess_username", "mainuser")
    imports = ImportRepository(database)
    job_id = imports.create_job("lichess_api", "mainuser", total_games=0)
    _add_game(imports, job_id, white="mainuser", black="a", result="1-0",
              pgn_hash="atomic1", variant="Atomic")
    _add_game(imports, job_id, white="mainuser", black="b", result="0-1",
              pgn_hash="std1", variant="Standard")

    repository = StatisticsRepository(database)
    assert repository.variant_options() == ("Atomic", "Standard")

    atomic_only = repository.game_performance(variant="Atomic")
    assert atomic_only.overall.games == 1
    assert atomic_only.overall.wins == 1

    standard_only = repository.game_performance(variant="Standard")
    assert standard_only.overall.games == 1
    assert standard_only.overall.losses == 1
    database.close()


def test_total_imported_games_tracks_deletions(tmp_path: Path) -> None:
    database = open_database(tmp_path / "lab.db")
    imports = ImportRepository(database)
    job_id = imports.create_job("lichess_api", "mainuser", total_games=0)
    game_id = _add_game(imports, job_id, white="mainuser", black="a", result="1-0",
                        pgn_hash="one")
    repository = StatisticsRepository(database)

    assert repository.total_imported_games() == 1

    with database.transaction() as connection:
        connection.execute("DELETE FROM imported_games WHERE id = ?", (game_id,))

    assert repository.total_imported_games() == 0
    database.close()
