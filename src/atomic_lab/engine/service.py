from __future__ import annotations

import threading
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from atomic_lab.domain.analysis import PositionAnalysis
from atomic_lab.engine.uci import AnalysisCancelled, EngineSettings, UCIEngine


@dataclass
class AnalysisRequest:
    request_id: int
    future: Future[PositionAnalysis]
    cancel_event: threading.Event
    _latest: PositionAnalysis | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def set_partial(self, analysis: PositionAnalysis) -> None:
        with self._lock:
            self._latest = analysis

    def get_partial(self) -> PositionAnalysis | None:
        with self._lock:
            return self._latest


class AsyncEngineService:
    _CACHE_LIMIT = 256

    def __init__(self, engine_path: str | Path) -> None:
        self._engine_path = Path(engine_path)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="atomic-engine")
        self._engine: UCIEngine | None = None
        self._lock = threading.Lock()
        self._accepting_requests = True
        self._shutdown_future: Future[None] | None = None
        self._request_id = 0
        self._current: AnalysisRequest | None = None
        self._cache: OrderedDict[tuple[str, int, int | None, int, int, int, bool], PositionAnalysis] = OrderedDict()

    def _ensure_engine(self, cancel_event: threading.Event) -> UCIEngine:
        if self._engine is None:
            engine = UCIEngine(self._engine_path).start(cancel_event)
            self._engine = engine
        return self._engine

    def _discard_engine(self, engine: UCIEngine) -> None:
        try:
            engine.close()
        finally:
            if self._engine is engine:
                self._engine = None

    def _close_engine(self) -> None:
        engine = self._engine
        if engine is not None:
            try:
                engine.close()
            finally:
                self._engine = None

    @staticmethod
    def _cache_key(
        fen: str, settings: EngineSettings
    ) -> tuple[str, int, int | None, int, int, int, bool]:
        return (
            fen,
            settings.depth,
            settings.movetime_ms,
            settings.threads,
            settings.hash_mb,
            settings.multipv,
            settings.auto_depth,
        )

    def get_cached(self, fen: str, settings: EngineSettings = EngineSettings()) -> PositionAnalysis | None:
        key = self._cache_key(fen, settings)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
            return cached

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def submit(self, fen: str, settings: EngineSettings = EngineSettings()) -> AnalysisRequest:
        key = self._cache_key(fen, settings)
        with self._lock:
            if not self._accepting_requests:
                raise RuntimeError("Engine service is shutting down")
            if self._current is not None:
                self._current.cancel_event.set()
            self._request_id += 1
            request_id = self._request_id
            cancel_event = threading.Event()
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                future: Future[PositionAnalysis] = Future()
                future.set_result(cached)
                request = AnalysisRequest(request_id=request_id, future=future, cancel_event=cancel_event)
                self._current = request
                return request
            request = AnalysisRequest(
                request_id=request_id,
                future=Future(),  # replaced immediately below
                cancel_event=cancel_event,
            )
            future = self._executor.submit(self._run, fen, settings, cancel_event, request)
            request.future = future
            self._current = request
            return request

    def _run(
        self,
        fen: str,
        settings: EngineSettings,
        cancel_event: threading.Event,
        request: AnalysisRequest | None = None,
    ) -> PositionAnalysis:
        if cancel_event.is_set():
            raise AnalysisCancelled("Analysis cancelled before it started")
        on_info = request.set_partial if request is not None else None
        engine = self._ensure_engine(cancel_event)
        if cancel_event.is_set():
            raise AnalysisCancelled("Analysis cancelled while the engine was starting")
        try:
            result = engine.analyse(fen, settings, cancel_event, on_info=on_info)
        except AnalysisCancelled:
            raise
        except Exception:
            self._discard_engine(engine)
            raise
        if cancel_event.is_set():
            raise AnalysisCancelled("Analysis cancelled before the result was delivered")
        key = self._cache_key(fen, settings)
        with self._lock:
            if self._accepting_requests:
                self._cache[key] = result
                self._cache.move_to_end(key)
                while len(self._cache) > self._CACHE_LIMIT:
                    self._cache.popitem(last=False)
        return result

    def cancel_all(self) -> None:
        with self._lock:
            if self._current is not None:
                self._current.cancel_event.set()

    def close(self) -> Future[None]:
        with self._lock:
            if self._shutdown_future is not None:
                return self._shutdown_future
            self._accepting_requests = False
            if self._current is not None:
                self._current.cancel_event.set()
            self._shutdown_future = self._executor.submit(self._close_engine)
            self._executor.shutdown(wait=False)
            return self._shutdown_future

    def shutdown_pending(self) -> bool:
        with self._lock:
            return (
                self._shutdown_future is not None
                and not self._shutdown_future.done()
            )
