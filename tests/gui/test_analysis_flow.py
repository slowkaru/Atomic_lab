from __future__ import annotations

from pathlib import Path

import chess
import pytest

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.review.pgn import parse_pgn
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, MoveRepository, SettingsRepository


ROOT = Path(__file__).resolve().parents[2]
ENGINE_PATH = ROOT / "assets" / "engine" / "fairy-stockfish-x86-64.exe"


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_live_gui_moves_produce_analysis_explanations_and_current_pgn(qtbot, tmp_path) -> None:
    with Database(tmp_path / "gui-flow.db") as database:
        database.migrate()
        settings = SettingsRepository(database)
        settings.set("engine.depth", 4)
        settings.set("engine.movetime_ms", 200)
        settings.set("engine.multipv", 2)
        page = AnalysisPage(database, ENGINE_PATH, CredentialStore())
        qtbot.addWidget(page)
        page.show()

        qtbot.waitUntil(lambda: page.current_analysis is not None, timeout=5000)
        page._play_move("e2e4")
        qtbot.waitUntil(
            lambda: page.current_analysis is not None
            and page.current_analysis.fen == page.session.fen()
            and "generating" not in page.explanation_source.text().lower()
            and len(MoveRepository(database).for_game(page.live_game_id)) == 1,
            timeout=5000,
        )

        page._play_move("e7e5")
        qtbot.waitUntil(
            lambda: page.current_analysis is not None
            and page.current_analysis.fen == page.session.fen()
            and "generating" not in page.explanation_source.text().lower()
            and len(MoveRepository(database).for_game(page.live_game_id)) == 2,
            timeout=5000,
        )

        records = MoveRepository(database).for_game(page.live_game_id)
        game = GameRepository(database).get(page.live_game_id)
        assert len(records) == 2
        assert [record.move_uci for record in records] == ["e2e4", "e7e5"]
        assert all(record.explanation for record in records)
        assert game is not None
        assert parse_pgn(game.pgn).session.ply == 2
        assert page.session.board.fen() == chess.variant.AtomicBoard(
            "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
        ).fen()
        page.close()
