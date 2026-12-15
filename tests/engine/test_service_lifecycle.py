from __future__ import annotations

import threading

import chess
import chess.engine
import chess.variant
import pytest

from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.engine.service import AnalysisCancelled, AsyncEngineService
from atomic_lab.engine.uci import EngineError, EngineSettings, NNUEVerificationError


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


def test_requests_during_initialization_share_one_engine(monkeypatch, tmp_path) -> None:
    started = threading.Event()
    release = threading.Event()
    creations: list["_ControlledEngine"] = []

    class _ControlledEngine:
        def __init__(self) -> None:
            self.analysis_calls = 0

        def start(self, cancel_event=None):
            started.set()
            assert release.wait(3)
            return self

        def analyse(self, fen, _settings, _cancel_event, on_info=None):
            self.analysis_calls += 1
            return _result(fen)

        def close(self) -> None:
            return None

    def create_engine(_path):
        engine = _ControlledEngine()
        creations.append(engine)
        return engine

    monkeypatch.setattr("atomic_lab.engine.service.UCIEngine", create_engine)
    service = AsyncEngineService(tmp_path / "fake-engine")
    first = service.submit(chess.variant.AtomicBoard().fen())
    assert started.wait(2)
    second_fen = chess.variant.AtomicBoard().fen()
    second = service.submit(second_fen, EngineSettings(depth=4))
    assert first.cancel_event.is_set()
    release.set()

    with pytest.raises(AnalysisCancelled):
        first.future.result(timeout=3)
    assert second.future.result(timeout=3).fen == second_fen
    assert len(creations) == 1
    assert creations[0].analysis_calls == 1
    service.close().result(timeout=3)


@pytest.mark.parametrize(
    "startup_error",
    (
        NNUEVerificationError("NNUE checksum verification failed"),
        EngineError("Timed out waiting for UCI readiness"),
    ),
)
def test_failed_initialization_can_be_retried(
    monkeypatch, tmp_path, startup_error
) -> None:
    attempts = 0

    class _RetryEngine:
        def start(self, cancel_event=None):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise startup_error
            return self

        def analyse(self, fen, _settings, _cancel_event, on_info=None):
            return _result(fen)

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        "atomic_lab.engine.service.UCIEngine",
        lambda _path: _RetryEngine(),
    )
    service = AsyncEngineService(tmp_path / "fake-engine")
    fen = chess.variant.AtomicBoard().fen()
    try:
        with pytest.raises(type(startup_error)):
            service.submit(fen).future.result(timeout=3)
        assert service.submit(fen, EngineSettings(depth=4)).future.result(timeout=3).fen == fen
        assert attempts == 2
    finally:
        service.close().result(timeout=3)


def test_healthy_engine_is_reused_and_results_are_cached(monkeypatch, tmp_path) -> None:
    creations = 0
    analyses = 0

    class _ReusableEngine:
        def start(self, cancel_event=None):
            nonlocal creations
            creations += 1
            return self

        def analyse(self, fen, _settings, _cancel_event, on_info=None):
            nonlocal analyses
            analyses += 1
            return _result(fen)

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        "atomic_lab.engine.service.UCIEngine",
        lambda _path: _ReusableEngine(),
    )
    service = AsyncEngineService(tmp_path / "fake-engine")
    fen = chess.variant.AtomicBoard().fen()
    settings = EngineSettings(depth=4)
    try:
        first = service.submit(fen, settings).future.result(timeout=3)
        second = service.submit(fen, EngineSettings(depth=5)).future.result(timeout=3)
        cached = service.submit(fen, settings).future.result(timeout=1)
        assert first.fen == second.fen == cached.fen == fen
        assert creations == 1
        assert analyses == 2
        assert service.get_cached(fen, settings) == first
    finally:
        service.close().result(timeout=3)


def test_analysis_crash_discards_engine_and_next_request_recovers(
    monkeypatch, tmp_path
) -> None:
    creations = 0
    closed: list[int] = []

    class _RecoveringEngine:
        def __init__(self, number: int) -> None:
            self.number = number

        def start(self, cancel_event=None):
            return self

        def analyse(self, fen, _settings, _cancel_event, on_info=None):
            if self.number == 1:
                raise EngineError("Fairy-Stockfish exited during analysis")
            return _result(fen)

        def close(self) -> None:
            closed.append(self.number)

    def create_engine(_path):
        nonlocal creations
        creations += 1
        return _RecoveringEngine(creations)

    monkeypatch.setattr("atomic_lab.engine.service.UCIEngine", create_engine)
    service = AsyncEngineService(tmp_path / "fake-engine")
    fen = chess.variant.AtomicBoard().fen()
    try:
        with pytest.raises(EngineError, match="exited during analysis"):
            service.submit(fen).future.result(timeout=3)
        assert service.submit(fen, EngineSettings(depth=4)).future.result(timeout=3).fen == fen
        assert creations == 2
        assert closed == [1]
    finally:
        service.close().result(timeout=3)
    assert closed == [1, 2]


def test_close_during_analysis_is_nonblocking_and_closes_on_worker(
    monkeypatch, tmp_path
) -> None:
    started = threading.Event()
    worker_threads: list[int] = []
    closed_threads: list[int] = []

    class _BlockingEngine:
        def start(self, cancel_event=None):
            worker_threads.append(threading.get_ident())
            return self

        def analyse(self, _fen, _settings, cancel_event, on_info=None):
            started.set()
            assert cancel_event.wait(3)
            raise AnalysisCancelled("cancelled for shutdown")

        def close(self) -> None:
            closed_threads.append(threading.get_ident())

    monkeypatch.setattr(
        "atomic_lab.engine.service.UCIEngine",
        lambda _path: _BlockingEngine(),
    )
    service = AsyncEngineService(tmp_path / "fake-engine")
    request = service.submit(chess.variant.AtomicBoard().fen())
    assert started.wait(2)

    future = service.close()
    assert service.shutdown_pending()
    with pytest.raises(RuntimeError, match="shutting down"):
        service.submit(chess.variant.AtomicBoard().fen())
    with pytest.raises(AnalysisCancelled):
        request.future.result(timeout=3)
    future.result(timeout=3)
    assert not service.shutdown_pending()
    assert closed_threads == worker_threads


def test_cancel_during_engine_start_reaches_worker(monkeypatch, tmp_path) -> None:
    started = threading.Event()
    closed: list[bool] = []

    class _CancelableStartup:
        def start(self, cancel_event):
            started.set()
            assert cancel_event.wait(2)
            self.close()
            raise AnalysisCancelled("startup cancelled")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(
        "atomic_lab.engine.service.UCIEngine",
        lambda _path: _CancelableStartup(),
    )
    service = AsyncEngineService(tmp_path / "fake-engine")
    request = service.submit(chess.variant.AtomicBoard().fen())
    assert started.wait(2)
    shutdown = service.close()

    with pytest.raises(AnalysisCancelled, match="startup cancelled"):
        request.future.result(timeout=3)
    shutdown.result(timeout=3)
    assert closed == [True]
