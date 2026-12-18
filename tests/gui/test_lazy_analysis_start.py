from __future__ import annotations

import threading

import chess
import chess.engine
import chess.variant
import pytest
from PySide6.QtCore import QTimer

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.engine.uci import EngineError, EngineSettings, NNUEVerificationError
from atomic_lab.gui.analysis_page import AnalysisPage
from atomic_lab.gui.app import MainWindow
from atomic_lab.storage.database import Database


def _result(fen: str) -> PositionAnalysis:
    board = chess.variant.AtomicBoard(fen)
    move = next(iter(board.legal_moves)).uci()
    return PositionAnalysis(
        fen=fen,
        depth=3,
        nodes=20,
        variations=(
            EngineVariation(
                1,
                chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE),
                (move,),
            ),
        ),
    )


class _FakeEngine:
    def __init__(self) -> None:
        self.started = False
        self.analysis_fens: list[str] = []
        self.closed = False

    def start(self, cancel_event=None):
        self.started = True
        return self

    def analyse(self, fen, _settings, _cancel_event, on_info=None):
        self.analysis_fens.append(fen)
        return _result(fen)

    def close(self) -> None:
        self.closed = True


def test_main_window_home_does_not_start_engine_and_analysis_starts_once(
    qtbot, tmp_path, monkeypatch
) -> None:
    engines: list[_FakeEngine] = []

    def create_engine(_path):
        engine = _FakeEngine()
        engines.append(engine)
        return engine

    monkeypatch.setattr("atomic_lab.engine.service.UCIEngine", create_engine)
    database = Database(tmp_path / "lazy-analysis.db")
    database.migrate()
    window = MainWindow(database, tmp_path / "fake-engine.exe")
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    qtbot.wait(200)
    assert engines == []

    analysis_index = window.page_stack.indexOf(window.analysis_page)
    window.navigation.setCurrentRow(analysis_index)
    qtbot.waitUntil(lambda: window.analysis_page.current_analysis is not None, timeout=3000)
    assert len(engines) == 1
    assert len(engines[0].analysis_fens) == 1
    request_cancel_event = window.analysis_page.engine_service._current.cancel_event

    window.navigation.setCurrentRow(0)
    assert not request_cancel_event.is_set()
    window.navigation.setCurrentRow(analysis_index)
    assert len(engines) == 1
    assert len(engines[0].analysis_fens) == 1

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_finalized, timeout=5000)
    assert engines[0].closed


def test_explicit_position_before_first_show_suppresses_default(
    qtbot, tmp_path, monkeypatch
) -> None:
    engines: list[_FakeEngine] = []

    def create_engine(_path):
        engine = _FakeEngine()
        engines.append(engine)
        return engine

    monkeypatch.setattr("atomic_lab.engine.service.UCIEngine", create_engine)
    with Database(tmp_path / "explicit-analysis.db") as database:
        database.migrate()
        page = AnalysisPage(database, tmp_path / "fake-engine.exe", CredentialStore())
        qtbot.addWidget(page)
        board = chess.variant.AtomicBoard()
        board.push_uci("e2e4")
        requested_fen = board.fen()

        page.load_position(requested_fen)
        page.show()
        qtbot.waitUntil(lambda: page.current_analysis is not None, timeout=3000)
        assert engines[0].analysis_fens == [requested_fen]
        page.close()
        page.engine_service.close().result(timeout=3)


def test_explicit_pgn_before_first_show_preserves_game_and_suppresses_default(
    qtbot, tmp_path, monkeypatch
) -> None:
    engines: list[_FakeEngine] = []

    def create_engine(_path):
        engine = _FakeEngine()
        engines.append(engine)
        return engine

    monkeypatch.setattr("atomic_lab.engine.service.UCIEngine", create_engine)
    with Database(tmp_path / "explicit-pgn-analysis.db") as database:
        database.migrate()
        page = AnalysisPage(database, tmp_path / "fake-engine.exe", CredentialStore())
        qtbot.addWidget(page)
        event_header = "Imported source game"
        pgn_text = f"""[Event "{event_header}"]
[White "Alice"]
[Black "Bob"]
[Result "*"]
[Variant "Atomic"]

1. Nf3 e5 2. Nxe5 *
"""
        source_metadata = "Imported source annotation"

        page.load_pgn(
            pgn_text,
            headers={"Annotator": source_metadata},
            navigate_to_position=2,
        )
        requested_fen = page.session.fen()
        assert page.session.ply == 2
        assert page._mainline_session.move_count == 3
        assert page.pgn_edit.toPlainText() == pgn_text
        assert page._game_headers["Event"] == event_header
        assert page._game_headers["Annotator"] == source_metadata

        page.show()
        qtbot.waitUntil(lambda: page.current_analysis is not None, timeout=3000)

        assert len(engines) == 1
        assert engines[0].analysis_fens == [requested_fen]
        assert page.session.ply == 2
        assert page.current_analysis.fen == requested_fen

        page.close()
        page.engine_service.close().result(timeout=3)


@pytest.mark.parametrize(
    ("failure", "message"),
    (
        (NNUEVerificationError("NNUE checksum verification failed"), "NNUE checksum"),
        (EngineError("Timed out waiting for UCI readiness"), "UCI readiness"),
    ),
)
def test_engine_initialization_error_is_visible_and_retryable(
    qtbot, tmp_path, monkeypatch, failure, message
) -> None:
    attempts = 0
    engines: list[_FakeEngine] = []

    class _RetryEngine(_FakeEngine):
        def start(self, cancel_event=None):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise failure
            super().start()
            engines.append(self)
            return self

    monkeypatch.setattr(
        "atomic_lab.engine.service.UCIEngine",
        lambda _path: _RetryEngine(),
    )
    with Database(tmp_path / "retry-analysis.db") as database:
        database.migrate()
        page = AnalysisPage(database, tmp_path / "fake-engine.exe", CredentialStore())
        qtbot.addWidget(page)
        page.show()
        qtbot.waitUntil(
            lambda: page.retry_analysis_button.isVisible()
            and message in page.board_status.text(),
            timeout=3000,
        )
        page.retry_analysis_button.click()
        qtbot.waitUntil(lambda: page.current_analysis is not None, timeout=3000)
        assert attempts == 2
        assert len(engines) == 1
        page.close()
        page.engine_service.close().result(timeout=3)


def test_closing_during_engine_start_keeps_gui_responsive(
    qtbot, tmp_path, monkeypatch
) -> None:
    started = threading.Event()
    release = threading.Event()

    class _BlockingEngine(_FakeEngine):
        def start(self, cancel_event=None):
            started.set()
            assert release.wait(3)
            return super().start()

        def analyse(self, fen, settings, cancel_event, on_info=None):
            if cancel_event.is_set():
                raise EngineError("Unexpected analysis after shutdown")
            return super().analyse(fen, settings, cancel_event, on_info)

    monkeypatch.setattr(
        "atomic_lab.engine.service.UCIEngine",
        lambda _path: _BlockingEngine(),
    )
    with Database(tmp_path / "shutdown-analysis.db") as database:
        database.migrate()
        page = AnalysisPage(database, tmp_path / "fake-engine.exe", CredentialStore())
        qtbot.addWidget(page)
        page.show()
        assert started.wait(2)
        service = page.engine_service
        QTimer.singleShot(100, release.set)
        page.notify_shutdown()
        qtbot.waitUntil(release.is_set, timeout=1000)
        service.close().result(timeout=3)
        assert not service.shutdown_pending()
        page.close()


def test_destroyed_analysis_page_schedules_worker_owned_engine_cleanup(
    qtbot, tmp_path, monkeypatch
) -> None:
    started = threading.Event()
    release = threading.Event()
    destroyed = threading.Event()

    class _BlockingEngine(_FakeEngine):
        def start(self, cancel_event=None):
            started.set()
            assert release.wait(3)
            return super().start()

    monkeypatch.setattr(
        "atomic_lab.engine.service.UCIEngine",
        lambda _path: _BlockingEngine(),
    )
    with Database(tmp_path / "destroy-analysis.db") as database:
        database.migrate()
        page = AnalysisPage(database, tmp_path / "fake-engine.exe", CredentialStore())
        service = page.engine_service
        page.destroyed.connect(lambda _obj=None: destroyed.set())
        page.show()
        assert started.wait(2)
        page.deleteLater()
        qtbot.waitUntil(destroyed.is_set, timeout=1000)
        assert service.shutdown_pending()
        release.set()
        service.close().result(timeout=3)
        assert not service.shutdown_pending()
