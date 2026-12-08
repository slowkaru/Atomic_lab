from __future__ import annotations

import chess
import chess.variant

from atomic_lab.domain.explorer import position_key
from atomic_lab.domain.game import GameSession
from atomic_lab.importing.pgn_importer import store_pgn_text
from atomic_lab.review.pgn import export_session
from atomic_lab.storage.database import Database, SCHEMA_VERSION
from atomic_lab.storage.explorer import ExplorerFilters, ExplorerRepository
from atomic_lab.storage.repositories import ImportRepository


def _session(moves: tuple[str, ...]) -> GameSession:
    session = GameSession()
    for move in moves:
        session.play(move)
    return session


def _store(
    database: Database,
    job_id: int,
    moves: tuple[str, ...],
    *,
    result: str,
    white: str,
    date: str,
    black: str = "Opponent",
    source_kind: str = "local_pgn",
) -> int:
    pgn = export_session(
        _session(moves),
        white=white,
        black=black,
        result=result,
        extra_headers={"Date": date, "Site": "test"},
    )
    stored, _ = store_pgn_text(
        pgn,
        ImportRepository(database),
        job_id=job_id,
        source_kind=source_kind,
    )
    assert stored
    row = database.connection.execute(
        "SELECT id FROM imported_games WHERE white = ? ORDER BY id DESC LIMIT 1",
        (white,),
    ).fetchone()
    return int(row["id"])


def test_schema_v8_import_index_keeps_repetition_context_and_first_continuation() -> None:
    with Database(":memory:") as database:
        database.migrate()
        assert database.schema_version() == SCHEMA_VERSION == 13
        assert database.connection.execute(
            "SELECT backfill_status FROM explorer_index_state WHERE id = 1"
        ).fetchone()[0] == "pending"
        job_id = ImportRepository(database).create_job("local_pgn", "corpus.pgn")
        repeated_cycle = ("g1f3", "g8f6", "f3g1", "f6g8", "d2d4")
        _store(
            database, job_id, repeated_cycle, result="1-0", white="Repeat", date="2025.01.01"
        )
        _store(database, job_id, ("d2d4",), result="0-1", white="Black win", date="2025.01.02")
        _store(database, job_id, ("e2e4",), result="*", white="Unknown", date="2025.01.03")

        start_key = position_key(chess.variant.AtomicBoard())
        explorer = ExplorerRepository(database)
        summary = explorer.position_summary(start_key)

        assert (summary.matched_games, summary.known_results, summary.unknown_results) == (3, 2, 1)
        assert (summary.white_wins, summary.draws, summary.black_wins) == (1, 0, 1)
        assert sum(
            (summary.white_wins, summary.draws, summary.black_wins)
        ) == summary.known_results

        stats = {stat.san: stat.games for stat in explorer.move_stats(start_key)}
        assert stats == {"Nf3": 1, "d4": 1, "e4": 1}
        repeated = database.connection.execute(
            """
            SELECT ply, first_occurrence, played_move, repetition_count
            FROM explorer_positions
            WHERE position_key = ? AND game_id = (
                SELECT id FROM imported_games WHERE white = 'Repeat'
            )
            ORDER BY ply
            """,
            (start_key,),
        ).fetchall()
        assert [(row["ply"], row["first_occurrence"], row["played_move"]) for row in repeated] == [
            (0, 1, "g1f3"),
            (4, 0, "d2d4"),
        ]
        assert repeated[1]["repetition_count"] == 2
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0] == 10


def test_v7_migration_creates_empty_explorer_index_without_backfilling() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("legacy", "old.db")
        imports.add_game(
            job_id=job_id,
            source_kind="legacy",
            source_game_id=None,
            white="Legacy",
            black="Player",
            result="*",
            variant="Atomic",
            played_at=None,
            pgn_hash="legacy-before-v8",
            pgn=export_session(_session(("e2e4",))),
        )
        database.connection.executescript(
            """
            DROP TABLE explorer_positions;
            DROP TABLE explorer_index_state;
            PRAGMA user_version = 7;
            """
        )

        database.migrate()

        assert database.schema_version() == SCHEMA_VERSION == 13
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0] == 0
        assert database.connection.execute(
            "SELECT backfill_status FROM explorer_index_state WHERE id = 1"
        ).fetchone()[0] == "pending"


def test_explorer_filters_and_keyset_game_pages_have_stable_boundaries() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("local_pgn", "corpus.pgn")
        for index in range(3):
            _store(
                database,
                job_id,
                ("e2e4",),
                result="1-0",
                white=f"Player{index}",
                date=f"2025.02.0{index + 1}",
            )

        explorer = ExplorerRepository(database)
        key = position_key(chess.variant.AtomicBoard())
        first = explorer.matching_games(key, limit=2)
        second = explorer.matching_games(key, after_game_id=first.next_cursor or 0, limit=2)

        assert len(first.games) == 2
        assert first.next_cursor == first.games[-1].game_id
        assert len(second.games) == 1
        assert second.next_cursor is None
        filtered = explorer.position_summary(key, ExplorerFilters(player="Player1"))
        assert filtered.matched_games == 1
        empty_key = position_key(chess.variant.AtomicBoard())
        empty_key = "f" * len(empty_key)
        assert explorer.position_summary(empty_key).matched_games == 0


def test_explorer_filters_player_source_result_dates_and_variant_end_to_end() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        local_job = imports.create_job("local_pgn", "local.pgn")
        online_job = imports.create_job("lichess", "online")
        _store(
            database,
            local_job,
            ("e2e4",),
            result="1-0",
            white="Alice",
            black="Diana",
            date="2025.02.28",
            source_kind="local_pgn",
        )
        online_game_id = _store(
            database,
            online_job,
            ("e2e4",),
            result="0-1",
            white="Carol",
            black="Bob",
            date="2025.03.02",
            source_kind="lichess",
        )
        database.connection.execute(
            "UPDATE imported_games SET variant = 'Atomic Study' WHERE id = ?",
            (online_game_id,),
        )

        explorer = ExplorerRepository(database)
        key = position_key(chess.variant.AtomicBoard())
        filters = ExplorerFilters(
            player="carol",
            source_kind="lichess",
            result="0-1",
            date_from="2025-03-02",
            date_to="2025-03-02",
            variant="Atomic Study",
        )

        assert explorer.position_summary(key, filters).matched_games == 1
        assert explorer.matching_game_count(key, filters) == 1
        assert explorer.matching_game_count(
            key, ExplorerFilters(player="alice", opponent="diana")
        ) == 1
        assert explorer.matching_game_count(
            key, ExplorerFilters(player="diana", opponent="alice")
        ) == 1
        assert explorer.matching_game_count(
            key, ExplorerFilters(player="alice", opponent="bob")
        ) == 0
        page = explorer.matching_games(key, filters, limit=1)
        assert len(page.games) == 1
        assert page.games[0].game_id == online_game_id
        assert explorer.position_summary(key, ExplorerFilters(date_from="2025-03-01")).matched_games == 1
        assert explorer.position_summary(key, ExplorerFilters(date_to="2025-02-28")).matched_games == 1
        assert explorer.position_summary(key, ExplorerFilters(variant="Atomic")).matched_games == 1
        assert explorer.list_sources() == ("lichess", "local_pgn")
        assert explorer.list_variants() == ("Atomic", "Atomic Study")


def test_explorer_cache_invalidates_when_a_new_game_is_indexed() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("local_pgn", "corpus.pgn")
        explorer = ExplorerRepository(database)
        key = position_key(chess.variant.AtomicBoard())
        assert explorer.index_readiness() == ("pending", None)
        assert explorer.position_summary(key).matched_games == 0
        _store(database, job_id, ("e2e4",), result="1-0", white="First", date="2025.04.01")
        assert explorer.position_summary(key).matched_games == 1
        assert explorer.backfill_batch(limit=10).complete
        assert explorer.index_readiness()[0] == "complete"


def test_metadata_only_game_invalidates_caches_and_restarts_backfill() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        explorer = ExplorerRepository(database)
        key = position_key(chess.variant.AtomicBoard())
        assert explorer.corpus_summary() == (0, 0, 0)
        assert explorer.list_sources() == ()
        assert explorer.list_variants() == ()
        assert explorer.backfill_batch(limit=10).complete

        job_id = imports.create_job("legacy", "backfill.pgn")
        game_id = imports.add_game(
            job_id=job_id,
            source_kind="legacy",
            source_game_id=None,
            white="Backfilled",
            black="Player",
            result="1-0",
            variant="Atomic",
            played_at=None,
            pgn_hash="metadata-only-pgn",
            pgn=export_session(_session(("e2e4",)), result="1-0"),
        )

        assert game_id is not None
        assert explorer.corpus_summary() == (1, 0, 0)
        assert explorer.list_sources() == ("legacy",)
        assert explorer.list_variants() == ("Atomic",)
        assert database.connection.execute(
            "SELECT backfill_status FROM explorer_index_state WHERE id = 1"
        ).fetchone()[0] == "pending"

        progress = explorer.backfill_batch(limit=10)
        assert progress.complete
        assert explorer.position_summary(key).matched_games == 1


def test_clear_all_data_invalidates_explorer_cache_and_deletes_indexed_games() -> None:
    with Database(":memory:") as database:
        database.migrate()
        job_id = ImportRepository(database).create_job("local_pgn", "corpus.pgn")
        _store(
            database,
            job_id,
            ("e2e4",),
            result="1-0",
            white="Indexed",
            date="2025.04.02",
        )
        explorer = ExplorerRepository(database)
        key = position_key(chess.variant.AtomicBoard())
        assert explorer.position_summary(key).matched_games == 1
        assert explorer.corpus_summary() == (1, 2, 2)
        assert explorer.list_sources() == ("local_pgn",)
        generation = explorer._generation()

        database.clear_all_data()

        assert explorer._generation() > generation
        assert explorer.position_summary(key).matched_games == 0
        assert explorer.corpus_summary() == (0, 0, 0)
        assert explorer.list_sources() == ()


def test_explorer_game_limit_uses_deterministic_sample_and_leaves_pages_unlimited() -> None:
    game_count = 100_100
    with Database(":memory:") as database:
        database.migrate()
        job_id = ImportRepository(database).create_job("local_pgn", "sampled-corpus")
        connection = database.connection
        first_id = int(
            connection.execute(
                "SELECT COALESCE(MAX(id), 0) + 1 FROM imported_games"
            ).fetchone()[0]
        )
        results = ("1-0", "1/2-1/2", "0-1", "*")
        connection.executemany(
            """
            INSERT INTO imported_games(
                job_id, source_kind, source_game_id, white, black, result, variant,
                played_at, pgn_hash, pgn, date_played, explorer_indexed
            ) VALUES (?, 'local_pgn', ?, ?, 'Opponent', ?, 'Atomic', NULL, ?, NULL, '2025.01.01', 1)
            """,
            (
                (
                    job_id,
                    str(index),
                    "Chosen" if index % 2 == 0 else "Other",
                    results[index % len(results)],
                    f"sample-{index}",
                )
                for index in range(game_count)
            ),
        )
        start_fen = chess.variant.AtomicBoard().fen()
        start_key = position_key(chess.variant.AtomicBoard())
        first_moves = (("e2e4", "e4"), ("d2d4", "d4"), ("c2c4", "c4"), ("g1f3", "Nf3"))
        connection.executemany(
            """
            INSERT INTO explorer_positions(
                game_id, ply, position_key, fen, played_move, played_san, result,
                halfmove_clock, fullmove_number, repetition_count, history_known,
                first_occurrence
            )
            SELECT ?, 0, ?, ?, ?, ?, g.result, 0, 1, 1, 1, 1
            FROM imported_games g WHERE g.id = ?
            """,
            (
                (
                    first_id + index,
                    start_key,
                    start_fen,
                    first_moves[index % len(first_moves)][0],
                    first_moves[index % len(first_moves)][1],
                    first_id + index,
                )
                for index in range(game_count)
            ),
        )

        explorer = ExplorerRepository(database)
        for limit in (1_000, 10_000, 50_000, 100_000):
            summary = explorer.position_summary(start_key, game_limit=limit)
            moves = explorer.move_stats(start_key, game_limit=limit)
            assert summary.eligible_games == game_count
            assert summary.selected_games == limit
            assert summary.indexed_games == limit
            assert summary.matched_games == limit
            assert summary.known_results + summary.unknown_results == limit
            assert summary.white_wins + summary.draws + summary.black_wins == summary.known_results
            assert sum(move.games for move in moves) == limit

        first_sample = explorer.sampled_game_ids(game_limit=1_000)
        assert first_sample == explorer.sampled_game_ids(game_limit=1_000)
        assert len(first_sample) == 1_000
        assert tuple(sorted(first_sample)) != first_sample
        assert min(first_sample) < first_id + game_count // 4
        assert max(first_sample) > first_id + game_count * 3 // 4
        chosen_sample = explorer.sampled_game_ids(
            ExplorerFilters(player="Chosen"), game_limit=1_000
        )
        assert all(
            connection.execute(
                "SELECT white FROM imported_games WHERE id = ?", (game_id,)
            ).fetchone()[0]
            == "Chosen"
            for game_id in chosen_sample
        )
        assert explorer.clamp_game_limit(1) == 1_000
        assert explorer.clamp_game_limit(100_001) == 100_000

        page = explorer.matching_games(start_key, limit=30)
        assert len(page.games) == 30
        assert page.next_cursor is not None
        assert summary.selected_games == 100_000


def test_new_import_indexing_is_idempotent_and_custom_fen_history_is_unknown() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("local_pgn", "custom.pgn")
        board = chess.variant.AtomicBoard()
        board.push_uci("e2e4")
        session = GameSession(board)
        session.play("e7e5")
        pgn = export_session(session, result="1-0")
        stored, _ = store_pgn_text(
            pgn, imports, job_id=job_id, source_kind="local_pgn"
        )
        assert stored
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0] == 2
        assert database.connection.execute(
            "SELECT MIN(history_known) FROM explorer_positions"
        ).fetchone()[0] == 0
        indexed_count = database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0]
        duplicate, _ = store_pgn_text(
            pgn, imports, job_id=job_id, source_kind="local_pgn"
        )
        assert not duplicate
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0] == indexed_count

        parsed_positions = [(1, session.records[0].before_fen, session.records[0].move_uci)]
        game_id = database.connection.execute(
            "SELECT id FROM imported_games ORDER BY id DESC LIMIT 1"
        ).fetchone()["id"]
        added = ExplorerRepository(database).index_game(
            int(game_id), "1-0", parsed_positions, history_known=False
        )
        assert added == 0
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0] == 2


def test_resumable_backfill_skips_missing_pgn_without_fabricating_positions() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("legacy", "old.db")
        imports.add_game(
            job_id=job_id,
            source_kind="legacy",
            source_game_id=None,
            white="No PGN",
            black="Unknown",
            result="*",
            variant="Atomic",
            played_at=None,
            pgn_hash="missing-pgn-hash",
        )
        pgn_game_id = imports.add_game(
            job_id=job_id,
            source_kind="legacy",
            source_game_id=None,
            white="Has PGN",
            black="Unknown",
            result="1-0",
            variant="Atomic",
            played_at=None,
            pgn_hash="has-pgn-hash",
            pgn=export_session(_session(("e2e4",)), result="1-0"),
        )
        assert pgn_game_id is not None
        explorer = ExplorerRepository(database)

        first = explorer.backfill_batch(limit=1)
        assert first.processed_games == 1
        assert first.skipped_without_pgn == 1
        assert not first.complete
        # The PGN-less game is marked terminal (2) so the walk never retries it.
        assert database.connection.execute(
            "SELECT explorer_indexed FROM imported_games WHERE id = 1"
        ).fetchone()[0] == 2
        second = explorer.backfill_batch(limit=1)
        assert second.processed_games == 1
        assert second.indexed_games == 1
        # Every game is now indexed or terminally skipped: the batched walk is done.
        assert second.complete
        assert explorer.backfill_batch(limit=1).complete
        assert database.connection.execute(
            "SELECT explorer_indexed FROM imported_games WHERE id = ?",
            (pgn_game_id,),
        ).fetchone()[0] == 1
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions WHERE game_id = ?",
            (pgn_game_id,),
        ).fetchone()[0] == 2
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions WHERE game_id = 1"
        ).fetchone()[0] == 0


def test_fully_indexed_corpus_is_not_reparsed_by_backfill(monkeypatch) -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("local_pgn", "corpus.pgn")
        for index in range(5):
            _store(
                database,
                job_id,
                ("e2e4",),
                result="1-0",
                white=f"Player{index}",
                date="2025.05.01",
            )

        explorer = ExplorerRepository(database)
        start_key = position_key(chess.variant.AtomicBoard())
        assert explorer.position_summary(start_key).matched_games == 5
        # Every game was indexed inline while it was imported.
        assert database.connection.execute(
            "SELECT COUNT(*) FROM imported_games WHERE explorer_indexed = 1"
        ).fetchone()[0] == 5

        import atomic_lab.storage.explorer as explorer_module

        calls = {"count": 0}
        real_parse = explorer_module.parse_pgn

        def counting_parse(text):
            calls["count"] += 1
            return real_parse(text)

        monkeypatch.setattr(explorer_module, "parse_pgn", counting_parse)

        progress = explorer.backfill_batch(limit=50)
        assert progress.processed_games == 0
        assert progress.complete
        # A fully indexed corpus must never have its PGNs re-parsed.
        assert calls["count"] == 0
        assert explorer.position_summary(start_key).matched_games == 5
        assert explorer.index_readiness()[0] == "complete"


def test_partially_indexed_corpus_backfills_only_unindexed_games(monkeypatch) -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("local_pgn", "corpus.pgn")
        indexed_id = _store(
            database, job_id, ("e2e4",), result="1-0", white="Indexed", date="2025.06.01"
        )
        legacy_id = imports.add_game(
            job_id=job_id,
            source_kind="legacy",
            source_game_id=None,
            white="Legacy",
            black="Unknown",
            result="0-1",
            variant="Atomic",
            played_at=None,
            pgn_hash="legacy-unindexed",
            pgn=export_session(_session(("d2d4",)), result="0-1"),
        )
        assert legacy_id is not None
        explorer = ExplorerRepository(database)
        assert database.connection.execute(
            "SELECT explorer_indexed FROM imported_games WHERE id = ?", (indexed_id,)
        ).fetchone()[0] == 1

        import atomic_lab.storage.explorer as explorer_module

        parsed: list[str] = []
        real_parse = explorer_module.parse_pgn

        def counting_parse(text):
            parsed.append(text)
            return real_parse(text)

        monkeypatch.setattr(explorer_module, "parse_pgn", counting_parse)

        progress = explorer.backfill_batch(limit=50)
        assert progress.indexed_games == 1
        assert progress.complete
        # Only the genuinely unindexed game was parsed.
        assert len(parsed) == 1
        assert database.connection.execute(
            "SELECT explorer_indexed FROM imported_games WHERE id = ?", (legacy_id,)
        ).fetchone()[0] == 1
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions WHERE game_id = ?", (indexed_id,)
        ).fetchone()[0] == 2


def test_repeated_backfill_runs_are_idempotent() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("legacy", "old.db")
        imports.add_game(
            job_id=job_id,
            source_kind="legacy",
            source_game_id=None,
            white="Has PGN",
            black="Unknown",
            result="1-0",
            variant="Atomic",
            played_at=None,
            pgn_hash="has-pgn",
            pgn=export_session(_session(("e2e4",)), result="1-0"),
        )
        explorer = ExplorerRepository(database)
        start_key = position_key(chess.variant.AtomicBoard())

        first = explorer.backfill_batch(limit=50)
        assert first.indexed_games == 1
        rows_after_first = database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0]
        matched_after_first = explorer.position_summary(start_key).matched_games

        # An extra pass over an already-complete index changes nothing.
        second = explorer.backfill_batch(limit=50)
        assert second.processed_games == 0
        assert second.complete
        assert database.connection.execute(
            "SELECT COUNT(*) FROM explorer_positions"
        ).fetchone()[0] == rows_after_first
        assert explorer.position_summary(start_key).matched_games == matched_after_first


def test_v10_migration_marks_existing_indexed_games_covered() -> None:
    with Database(":memory:") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("local_pgn", "corpus.pgn")
        indexed_id = _store(
            database, job_id, ("e2e4",), result="1-0", white="Indexed", date="2025.07.01"
        )
        legacy_id = imports.add_game(
            job_id=job_id,
            source_kind="legacy",
            source_game_id=None,
            white="Legacy",
            black="Unknown",
            result="*",
            variant="Atomic",
            played_at=None,
            pgn_hash="legacy-no-index",
        )
        assert legacy_id is not None
        # Simulate a pre-v10 database: per-game coverage is unknown everywhere.
        database.connection.execute("UPDATE imported_games SET explorer_indexed = 0")
        database.connection.execute("PRAGMA user_version = 9")

        database.migrate()

        assert database.schema_version() == SCHEMA_VERSION == 13
        # ``migrate`` defers the coverage pass off the startup path: it only
        # records the durable requirement, so the indexed game is not flagged yet.
        assert database.connection.execute(
            "SELECT explorer_indexed FROM imported_games WHERE id = ?", (indexed_id,)
        ).fetchone()[0] == 0
        # Driving the durable pass (as the background worker does) trusts the
        # existing Explorer rows and never re-parses them.
        while not database.reconcile_coverage_batch().complete:
            pass
        assert database.connection.execute(
            "SELECT explorer_indexed FROM imported_games WHERE id = ?", (indexed_id,)
        ).fetchone()[0] == 1
        # A game without Explorer rows stays eligible for the resumable backfill.
        assert database.connection.execute(
            "SELECT explorer_indexed FROM imported_games WHERE id = ?", (legacy_id,)
        ).fetchone()[0] == 0


def test_v11_upgrade_preserves_position_key_index() -> None:
    with Database(":memory:") as database:
        database.migrate()
        job_id = ImportRepository(database).create_job("local_pgn", "corpus.pgn")
        _store(database, job_id, ("e2e4",), result="1-0", white="V11", date="2025.08.01")

        # Simulate a pre-v11 database: the position-key index ends in ``ply``.
        database.connection.execute("DROP INDEX idx_explorer_position_key")
        database.connection.execute(
            "CREATE INDEX idx_explorer_position_key "
            "ON explorer_positions(position_key, first_occurrence, ply)"
        )
        assert [
            row[2]
            for row in database.connection.execute(
                "PRAGMA index_info(idx_explorer_position_key)"
            ).fetchall()
        ] == ["position_key", "first_occurrence", "ply"]
        database.connection.execute("PRAGMA user_version = 10")

        database.migrate()

        assert database.schema_version() == SCHEMA_VERSION == 13
        # The v10 -> v11 upgrade no longer rebuilds the index synchronously: the
        # existing definition is left exactly as it was and the covering index is
        # deferred to the shadow build. Explorer still answers from the retained
        # index without re-parsing or rewriting any Explorer row.
        assert [
            row[2]
            for row in database.connection.execute(
                "PRAGMA index_info(idx_explorer_position_key)"
            ).fetchall()
        ] == ["position_key", "first_occurrence", "ply"]
        start_key = position_key(chess.variant.AtomicBoard())
        assert ExplorerRepository(database).position_summary(start_key).matched_games == 1


def test_v12_upgrade_defers_covering_index() -> None:
    with Database(":memory:") as database:
        database.migrate()
        job_id = ImportRepository(database).create_job("local_pgn", "corpus.pgn")
        _store(database, job_id, ("e2e4",), result="1-0", white="V12", date="2025.09.01")
        _store(database, job_id, ("d2d4",), result="0-1", white="V12b", date="2025.09.02")

        # Simulate a pre-v12 database: the position-key index ends in ``game_id``
        # but carries no aggregate payload.
        database.connection.execute("DROP INDEX idx_explorer_position_key")
        database.connection.execute(
            "CREATE INDEX idx_explorer_position_key "
            "ON explorer_positions(position_key, first_occurrence, game_id)"
        )
        database.connection.execute("PRAGMA user_version = 11")

        database.migrate()

        assert database.schema_version() == SCHEMA_VERSION == 13
        # The v11 -> v12 upgrade no longer appends the aggregate columns
        # synchronously; the legacy index is left in place (and only adopted as
        # the covering index once the shadow builder verifies it). Aggregates
        # remain correct because they are answered from the rows themselves.
        assert [
            row[2]
            for row in database.connection.execute(
                "PRAGMA index_info(idx_explorer_position_key)"
            ).fetchall()
        ] == ["position_key", "first_occurrence", "game_id"]
        start_key = position_key(chess.variant.AtomicBoard())
        summary = ExplorerRepository(database).position_summary(start_key)
        assert (summary.matched_games, summary.white_wins, summary.black_wins) == (2, 1, 1)
        moves = ExplorerRepository(database).move_stats(start_key)
        assert sorted(stat.move_uci for stat in moves) == ["d2d4", "e2e4"]
