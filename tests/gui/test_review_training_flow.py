from __future__ import annotations

import chess
import chess.engine

from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.domain.rules import board_from_fen
from atomic_lab.gui.app import MainWindow
from atomic_lab.review.service import GameReviewService
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    GameRepository,
    ImportRepository,
    MoveRepository,
    SettingsRepository,
)


_SAMPLE_LICHESS_PGN = """[Event "Rated Atomic game"]
[Site "https://lichess.org/AbCdEfGh"]
[Date "2026.11.30"]
[White "slowkiru"]
[Black "opponent123"]
[Result "1-0"]
[WhiteElo "2100"]
[BlackElo "1980"]
[TimeControl "180+0"]
[Variant "Atomic"]

1. Nf3 f6 2. e4 e6 3. Nc3 d5 1-0
"""


class _MockReviewEngine:
    """Deterministic engine stub producing both White and Black mistakes cleanly."""

    def analyse(self, fen: str, _settings, _cancel_event=None) -> PositionAnalysis:
        board = board_from_fen(fen)
        legal = list(board.legal_moves)
        best = legal[0].uci() if legal else "0000"
        if board.turn == chess.WHITE and board.fullmove_number == 1:
            score_white = 400
            best = "e2e4"
        elif board.turn == chess.BLACK and board.fullmove_number == 1:
            score_white = -250
            best = "e7e5"
        elif board.turn == chess.WHITE and board.fullmove_number == 2:
            score_white = 200
            best = "e2e4"
        else:
            score_white = 200
        return PositionAnalysis(
            fen=fen,
            depth=12,
            nodes=1000,
            variations=(
                EngineVariation(
                    multipv=1,
                    score_white=chess.engine.PovScore(chess.engine.Cp(score_white), chess.WHITE),
                    pv=(best,),
                ),
            ),
        )


def test_imported_game_opens_in_review_saves_both_players_and_feeds_training(qtbot, tmp_path) -> None:
    with Database(tmp_path / "flow.db") as database:
        database.migrate()
        settings = SettingsRepository(database)
        settings.set("player.lichess_username", "slowkiru")

        imports = ImportRepository(database)
        job_id = imports.create_job("lichess_api", "slowkiru")
        imported_id = imports.add_game(
            job_id=job_id,
            source_kind="lichess",
            source_game_id="AbCdEfGh",
            white="slowkiru",
            black="opponent123",
            result="1-0",
            variant="Atomic",
            played_at=1764486743,
            pgn_hash="hash-abcdef",
            pgn=_SAMPLE_LICHESS_PGN,
            white_elo="2100",
            black_elo="1980",
            time_control="180+0",
        )
        assert imported_id is not None

        window = MainWindow(database, engine_path=None)
        qtbot.addWidget(window)
        window.import_page._refresh()
        assert window.import_page.games_table.rowCount() == 1

        # Double-clicking / opening imported game opens directly in Game Review (never Training/Quiz)
        window.import_page.games_table.selectRow(0)
        window.import_page._open_selected_in_review()
        assert window.page_stack.currentWidget() is window.review_page
        assert window.review_page.session is not None
        assert window.review_page.session.move_count == 6
        assert "slowkiru" in window.review_page.metadata_label.text()
        assert "opponent123" in window.review_page.metadata_label.text()
        assert "2100" in window.review_page.metadata_label.text()
        assert window.review_page._imported_game_id == imported_id

        # Run Fairy-Stockfish review flow via GameReviewService (both White and Black moves)
        review_service = GameReviewService(_MockReviewEngine(), database, window.review_page.coach)
        result = review_service.review_pgn(_SAMPLE_LICHESS_PGN, source="imported_review")
        window.review_page._review_done(result)
        window.review_page._go_to_ply(2)
        assert window.review_page.board.board.move_stack[-1].uci() == "f7f6"

        # Mistakes saved for BOTH slowkiru (main player) and opponent123 (opponent)
        moves_repo = MoveRepository(database)
        main_mistakes = moves_repo.training_candidates(min_loss=75, is_main_player=1)
        opp_mistakes = moves_repo.training_candidates(min_loss=75, is_main_player=0)
        assert any(m.player_username == "slowkiru" and m.game_id == result.game_id for m in main_mistakes)
        assert any(m.player_username == "opponent123" and m.game_id == result.game_id for m in opp_mistakes)

        # Imported game is now marked analyzed and reopening it retrieves DB records without duplicating
        games_count_before = GameRepository(database).count()
        moves_count_before = len(moves_repo.for_game(result.game_id))
        updated_imported = imports.get_imported_game(imported_id)
        assert updated_imported is not None
        assert updated_imported.analyzed_game_id == result.game_id

        window.import_page._refresh_games_table()
        window.import_page.games_table.selectRow(0)
        window.import_page._open_selected_in_review()
        assert window.page_stack.currentWidget() is window.review_page
        assert GameRepository(database).count() == games_count_before
        assert len(moves_repo.for_game(result.game_id)) == moves_count_before

        # Re-reviewing existing game updates without duplicate games or move rows
        review_service.review_pgn(
            _SAMPLE_LICHESS_PGN,
            source="imported_review",
            existing_game_id=result.game_id,
        )
        assert GameRepository(database).count() == games_count_before
        assert len(moves_repo.for_game(result.game_id)) == moves_count_before

        # Training Page integrates My mistakes vs Opponent mistakes vs All mistakes + return to Game Review
        window.navigation.setCurrentRow(window.navigation_rows["training"])
        training = window.training_page

        training.mistake_scope.setCurrentText("My mistakes")
        training._generate()
        assert training.current_quiz is not None
        assert training.current_quiz.player_color == "white"

        training.mistake_scope.setCurrentText("Opponent mistakes")
        training._generate()
        assert training.current_quiz is not None
        assert training.current_quiz.player_color == "black"
        assert training.open_review_button.isEnabled()

        # Clicking Open in Game Review returns straight to Game Review at the mistake's ply
        training.open_review_button.click()
        assert window.page_stack.currentWidget() is window.review_page
        assert window.review_page._current_game_id == result.game_id
        assert window.review_page._current_ply >= 1
