from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import chess
import chess.variant
import pytest

from atomic_lab.engine.service import AnalysisCancelled, AsyncEngineService
from atomic_lab.engine.uci import (
    EngineError,
    EngineSettings,
    NNUEVerificationError,
    NNUE_FILENAME,
    NNUE_SHA256,
    UCIEngine,
    find_engine,
    find_nnue,
    parse_info_line,
    validate_atomic_pv,
    verify_nnue,
)


ROOT = Path(__file__).resolve().parents[2]
ENGINE_PATH = ROOT / "assets" / "engine" / "fairy-stockfish-x86-64.exe"
NNUE_PATH = ROOT / "assets" / "engine" / NNUE_FILENAME


def test_parse_info_line_extracts_multipv_score_and_pv() -> None:
    update = parse_info_line(
        "info depth 12 seldepth 18 multipv 2 score cp -35 nodes 1234 nps 5000 time 200 pv e7e5 g1f3",
        chess.BLACK,
    )

    assert update is not None
    assert update.depth == 12
    assert update.nodes == 1234
    assert update.multipv == 2
    assert update.score.white().cp == 35
    assert update.pv == ("e7e5", "g1f3")
    assert update.seldepth == 18
    assert update.nps == 5000
    assert update.time_ms == 200


def test_parse_info_line_ignores_non_info_lines() -> None:
    assert parse_info_line("bestmove e2e4", chess.WHITE) is None


def test_parse_option_preserves_multiword_names() -> None:
    engine = UCIEngine(ENGINE_PATH)
    engine._parse_option("option name Use NNUE type check default true")

    assert "Use NNUE" in engine._options


def test_engine_settings_validate_ranges() -> None:
    assert EngineSettings(multipv=10).multipv == 10
    assert EngineSettings(auto_depth=True, movetime_ms=None).auto_depth
    with pytest.raises(ValueError):
        EngineSettings(multipv=11)
    with pytest.raises(ValueError):
        EngineSettings(depth=0)
    with pytest.raises(ValueError):
        EngineSettings(hash_mb=0)
    with pytest.raises(ValueError):
        EngineSettings(movetime_ms=0)


@pytest.mark.parametrize(
    ("settings", "expected_go"),
    (
        (EngineSettings(auto_depth=True, movetime_ms=2_000), "go movetime 2000"),
        (EngineSettings(auto_depth=True, movetime_ms=None), "go infinite"),
        (EngineSettings(depth=6, movetime_ms=2_000), "go depth 6 movetime 2000"),
        (EngineSettings(depth=6, movetime_ms=None), "go depth 6"),
    ),
)
def test_search_uses_auto_or_fixed_limits(settings, expected_go, monkeypatch) -> None:
    engine = UCIEngine(ENGINE_PATH)
    commands: list[str] = []
    monkeypatch.setattr(engine, "_send", commands.append)
    monkeypatch.setattr(engine, "_configure", lambda _settings: None)
    engine._lines.put(
        "info depth 3 seldepth 4 multipv 1 score cp 20 nodes 100 nps 2000 time 50 pv e2e4"
    )
    engine._lines.put("bestmove e2e4")

    engine._run_search(
        chess.variant.AtomicBoard(),
        chess.variant.AtomicBoard().fen(),
        settings,
        None,
        None,
    )

    assert expected_go in commands


def test_search_streams_secondary_multipv_at_current_depth(monkeypatch) -> None:
    engine = UCIEngine(ENGINE_PATH)
    monkeypatch.setattr(engine, "_send", lambda _command: None)
    monkeypatch.setattr(engine, "_configure", lambda _settings: None)
    engine._lines.put(
        "info depth 5 seldepth 7 multipv 1 score cp 20 nodes 100 nps 2000 time 50 pv g1f3"
    )
    engine._lines.put(
        "info depth 5 seldepth 7 multipv 2 score cp 10 nodes 100 nps 2000 time 50 pv e2e4"
    )
    engine._lines.put("bestmove g1f3")
    updates = []

    engine._run_search(
        chess.variant.AtomicBoard(),
        chess.variant.AtomicBoard().fen(),
        EngineSettings(multipv=2),
        None,
        updates.append,
    )

    assert len(updates) == 2
    assert [line.multipv for line in updates[-1].variations] == [1, 2]


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_real_engine_auto_depth_streams_and_returns_uci_metrics() -> None:
    updates = []
    settings = EngineSettings(
        auto_depth=True, depth=30, movetime_ms=900, threads=1, hash_mb=16, multipv=2
    )

    with UCIEngine(ENGINE_PATH) as engine:
        result = engine.analyse(
            chess.variant.AtomicBoard().fen(),
            settings,
            on_info=updates.append,
        )

    assert updates
    assert max(update.depth for update in updates) > 1
    assert result.depth >= 1
    assert result.time_ms > 0
    assert result.nps > 0
    assert result.seldepth > 0


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_real_engine_auto_infinite_search_cancels_cleanly() -> None:
    cancel = threading.Event()
    updates = []
    settings = EngineSettings(auto_depth=True, movetime_ms=None, multipv=1)

    with UCIEngine(ENGINE_PATH) as engine:
        timer = threading.Timer(0.25, cancel.set)
        timer.start()
        started = time.monotonic()
        try:
            with pytest.raises(AnalysisCancelled):
                engine.analyse(
                    chess.variant.AtomicBoard().fen(),
                    settings,
                    cancel,
                    on_info=updates.append,
                )
        finally:
            timer.join()

    assert updates
    assert time.monotonic() - started < 3.0


def test_find_engine_uses_bundled_official_binary() -> None:
    assert find_engine(ENGINE_PATH) == ENGINE_PATH


def test_find_engine_discovers_bundled_engine_from_any_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression: discovery must not depend on the process working directory.
    # uci.py previously searched <repo>/src/assets, so launching the app from a
    # different cwd returned None and left the Analysis button disabled with no
    # evaluation. The bundled engine must be found relative to the source tree.
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.delenv("ATOMIC_LAB_ENGINE", raising=False)
    monkeypatch.chdir(tmp_path)

    assert find_engine() == ENGINE_PATH.resolve()


def test_find_engine_prefers_frozen_bundle_over_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "engine" / "fairy-stockfish-x86-64.exe"
    bundled.parent.mkdir()
    bundled.write_bytes(b"bundled engine")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.delenv("ATOMIC_LAB_ENGINE", raising=False)
    monkeypatch.chdir(ROOT)

    assert find_engine() == bundled.resolve()


def test_find_nnue_discovers_network_beside_engine() -> None:
    assert find_nnue(engine_path=ENGINE_PATH) == NNUE_PATH.resolve()


def test_find_nnue_prefers_frozen_bundle_over_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "engine" / NNUE_FILENAME
    bundled.parent.mkdir()
    bundled.write_bytes(b"bundled network")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.delenv("ATOMIC_LAB_NNUE", raising=False)
    monkeypatch.chdir(ROOT)

    assert find_nnue() == bundled.resolve()


def test_find_nnue_accepts_explicit_path(tmp_path: Path) -> None:
    network = tmp_path / NNUE_FILENAME
    network.write_bytes(b"network")

    assert find_nnue(network) == network.resolve()


def test_verify_nnue_rejects_missing_network(tmp_path: Path) -> None:
    with pytest.raises(NNUEVerificationError, match="not found"):
        verify_nnue(tmp_path / NNUE_FILENAME)


def test_verify_nnue_rejects_corrupt_network(tmp_path: Path) -> None:
    network = tmp_path / NNUE_FILENAME
    network.write_bytes(b"not the official network")

    with pytest.raises(NNUEVerificationError, match="checksum mismatch"):
        verify_nnue(network)


def test_verify_nnue_accepts_official_network() -> None:
    assert verify_nnue(NNUE_PATH) == NNUE_PATH.resolve()


def test_validate_atomic_pv_rejects_standard_only_move() -> None:
    board = chess.variant.AtomicBoard("8/8/8/8/4k3/4K3/8/8 w - - 0 1")

    assert validate_atomic_pv(board, ("e3d4",)) is True
    assert validate_atomic_pv(board, ("e3e4",)) is False


def test_engine_rejects_missing_nnue_network(tmp_path: Path) -> None:
    with pytest.raises(NNUEVerificationError, match="not found"):
        UCIEngine(ENGINE_PATH, nnue_path=tmp_path / NNUE_FILENAME).start()


def test_engine_rejects_corrupt_nnue_network(tmp_path: Path) -> None:
    network = tmp_path / NNUE_FILENAME
    network.write_bytes(b"corrupt network")

    with pytest.raises(NNUEVerificationError, match="checksum mismatch"):
        UCIEngine(ENGINE_PATH, nnue_path=network).start()


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_real_engine_verifies_atomic_and_returns_multipv() -> None:
    settings = EngineSettings(depth=5, movetime_ms=1_000, threads=1, hash_mb=16, multipv=3)

    with UCIEngine(ENGINE_PATH) as engine:
        result = engine.analyse(chess.variant.AtomicBoard().fen(), settings)
        assert engine.atomic_verified
        assert engine.nnue_verified
        assert engine.nnue_path == NNUE_PATH.resolve()
        assert engine.nnue_sha256 == NNUE_SHA256

    assert 1 <= len(result.variations) <= 3
    assert result.depth >= 1
    assert result.best_move in {move.uci() for move in chess.variant.AtomicBoard().legal_moves}
    assert all(line.pv for line in result.variations)


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_real_engine_returns_up_to_ten_variations() -> None:
    settings = EngineSettings(depth=4, movetime_ms=2_000, threads=1, hash_mb=32, multipv=10)

    with UCIEngine(ENGINE_PATH) as engine:
        result = engine.analyse(chess.variant.AtomicBoard().fen(), settings)

    assert len(result.variations) == 10
    assert {line.multipv for line in result.variations} == set(range(1, 11))


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_real_engine_can_cancel_obsolete_search() -> None:
    cancel = threading.Event()
    settings = EngineSettings(depth=30, movetime_ms=10_000, threads=1, hash_mb=16, multipv=1)

    with UCIEngine(ENGINE_PATH) as engine:
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        started = time.monotonic()
        with pytest.raises(AnalysisCancelled):
            engine.analyse(chess.variant.AtomicBoard().fen(), settings, cancel)
        elapsed = time.monotonic() - started
        timer.join()

    assert elapsed < 3.0


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_async_service_cancels_previous_request() -> None:
    service = AsyncEngineService(ENGINE_PATH)
    try:
        first = service.submit(
            chess.variant.AtomicBoard().fen(),
            EngineSettings(depth=30, movetime_ms=10_000, threads=1, hash_mb=16, multipv=1),
        )
        time.sleep(0.2)
        second = service.submit(
            chess.variant.AtomicBoard().fen(),
            EngineSettings(depth=4, movetime_ms=500, threads=1, hash_mb=16, multipv=2),
        )

        assert first.cancel_event.is_set()
        result = second.future.result(timeout=5)
        assert result.variations
        with pytest.raises(AnalysisCancelled):
            first.future.result(timeout=5)
    finally:
        service.close()


def test_missing_engine_has_clear_error(tmp_path: Path) -> None:
    with pytest.raises(EngineError):
        UCIEngine(tmp_path / "missing.exe").start()


def test_uci_handshake_wait_is_cancellable() -> None:
    cancel = threading.Event()
    timer = threading.Timer(0.05, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(AnalysisCancelled):
            UCIEngine(ENGINE_PATH)._wait_for(
                "uciok",
                timeout=10.0,
                cancel_event=cancel,
            )
    finally:
        timer.join()
    assert time.monotonic() - started < 1.0


@pytest.mark.engine
@pytest.mark.skipif(not ENGINE_PATH.exists(), reason="Fairy-Stockfish binary is not installed")
def test_engine_and_pythonchess_agree_on_atomic_castling() -> None:
    """Fairy-Stockfish (atomic) and python-chess must agree on castling legality.

    This guarantees the engine can be sent castling rights verbatim (preserving
    legal castling moves) without producing non-Atomic recommendations. Uses
    ``go perft 1`` as an exact engine legality oracle.
    """
    import re

    move_re = re.compile(r"^([a-h][1-8][a-h][1-8][qrbnQRBN]?):")
    castle = {"e1g1", "e1c1", "e8g8", "e8c8"}
    positions = [
        "4k3/8/8/8/8/8/8/4K2R w K - 0 1",     # clear O-O
        "4k2r/8/8/8/8/8/8/4K2R w K - 0 1",     # through-check (legal in Atomic)
        "4kr2/8/8/8/8/8/8/4K2R w K - 0 1",     # out-of-check (illegal)
        "4k1r1/8/8/8/8/8/8/4K2R w K - 0 1",    # into-check (illegal)
        "8/8/8/8/8/8/5k2/4K2R w K - 0 1",      # enemy king adjacency (legal)
        "4k3/8/8/8/8/8/8/R3K3 w Q - 0 1",      # clear O-O-O
        "3rk3/8/8/8/8/8/8/R3K3 w Q - 0 1",     # O-O-O through d1 attacked
    ]

    with UCIEngine(ENGINE_PATH) as engine:
        for fen in positions:
            board = chess.variant.AtomicBoard(fen)
            pythonchess_castle = {m.uci() for m in board.legal_moves} & castle

            engine._send("setoption name UCI_Variant value atomic")
            engine._send(f"position fen {fen}")
            engine._send("go perft 1")
            engine_moves: set[str] = set()
            while True:
                line = engine._lines.get(timeout=30)
                assert line is not None
                match = move_re.match(line)
                if match:
                    engine_moves.add(match.group(1))
                if line.startswith("Nodes searched"):
                    break

            assert (engine_moves & castle) == pythonchess_castle, fen
