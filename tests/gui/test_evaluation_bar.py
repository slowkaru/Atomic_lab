from __future__ import annotations

import chess
import chess.engine
import pytest

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.gui.evaluation_bar import EvaluationBar
from atomic_lab.storage.database import Database


def test_evaluation_bar_normalizes_white_perspective_scores(qtbot) -> None:
    bar = EvaluationBar()
    qtbot.addWidget(bar)

    bar.set_score(None)
    assert bar.white_share == pytest.approx(0.5)

    bar.set_score(400)
    assert bar.white_share > 0.5

    bar.set_score(-400)
    assert bar.white_share < 0.5

    bar.set_score(0)
    assert bar.white_share == pytest.approx(0.5)

    bar.set_score(100_000)
    assert 0.99 < bar.white_share <= 1.0
    bar.set_score(-100_000)
    assert 0.0 <= bar.white_share < 0.01


def test_analysis_page_feeds_white_perspective_score_to_evaluation_bar(qtbot, tmp_path) -> None:
    with Database(tmp_path / "evaluation.db") as database:
        database.migrate()
        page = AnalysisPage(database, None, CredentialStore())
        qtbot.addWidget(page)
        score = chess.engine.PovScore(chess.engine.Cp(150), chess.BLACK)
        analysis = PositionAnalysis(
            fen=chess.STARTING_FEN,
            depth=12,
            nodes=1000,
            variations=(EngineVariation(1, score, ("e2e4",)),),
        )

        page._show_analysis(analysis)

        assert page.evaluation_bar.score_cp == -150
        assert page.evaluation_bar.white_share < 0.5
        assert "-1.50" in page.evaluation_bar.toolTip()


def test_analysis_page_multi_variation_arrows_and_threat_limit(qtbot, tmp_path) -> None:
    with Database(tmp_path / "arrows.db") as database:
        database.migrate()
        page = AnalysisPage(database, None, CredentialStore())
        qtbot.addWidget(page)
        analysis = PositionAnalysis(
            fen=chess.STARTING_FEN,
            depth=12,
            nodes=1000,
            variations=(
                EngineVariation(1, chess.engine.PovScore(chess.engine.Cp(40), chess.WHITE), ("g1f3",)),
                EngineVariation(2, chess.engine.PovScore(chess.engine.Cp(25), chess.WHITE), ("e2e4",)),
                EngineVariation(3, chess.engine.PovScore(chess.engine.Cp(10), chess.WHITE), ("d2d4",)),
                EngineVariation(4, chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE), ("e2e3",)),
            ),
        )
        page.current_analysis = analysis
        page._show_analysis(analysis)

        arrows = page.board_widget.variation_arrows
        assert len(arrows) == 4
        assert [a.uci for a in arrows] == ["g1f3", "e2e4", "d2d4", "e2e3"]
        assert arrows[0].alpha > arrows[1].alpha > arrows[2].alpha > arrows[3].alpha

        # Enable Show threat alongside Variation arrows -> variation arrows limited to 1st best move only
        page.show_threat.setChecked(True)
        threat = PositionAnalysis(
            fen=page._threat_fen_for(page.session.board),
            depth=8,
            nodes=200,
            variations=(
                EngineVariation(1, chess.engine.PovScore(chess.engine.Cp(-50), chess.BLACK), ("e7e5",)),
                EngineVariation(2, chess.engine.PovScore(chess.engine.Cp(-20), chess.BLACK), ("d7d5",)),
            ),
        )
        page._threat_analysis_done(chess.STARTING_FEN, threat)

        assert [a.uci for a in page.board_widget.variation_arrows] == ["g1f3"]
        assert [a.uci for a in page.board_widget.threat_arrows] == ["e7e5", "d7d5"]
        assert page.board_widget.threat_arrows[0].alpha > page.board_widget.threat_arrows[1].alpha

        # Test Lichess-style sliders & progressive hint
        page.multipv_slider.setValue(5)
        assert page._controls_settings().multipv == 5
        page.hint_button.click()
        assert page.board_widget.hint_square == chess.G1
        page.hint_button.click()
        assert page.board_widget.hint_square is None
        assert page.board_widget.best_move == "g1f3"
        page.close()
