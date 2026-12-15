from __future__ import annotations

import hashlib
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import chess
import chess.engine
import chess.variant

from atomic_lab.domain.analysis import (
    EngineDiagnostic,
    EngineVariation,
    PositionAnalysis,
)


class EngineError(RuntimeError):
    pass


class AtomicVariantError(EngineError):
    pass


class AnalysisCancelled(EngineError):
    pass


class NNUEVerificationError(EngineError):
    pass


NNUE_FILENAME = "atomic-2cf13ff256cc.nnue"
NNUE_SHA256 = "2cf13ff256cc591bea08e18b228533e60dc58af539e57ae7aa20c9050eec2297"
NNUE_DOWNLOAD_URL = (
    "https://drive.google.com/uc?export=download&id=1bC7T3iDft8Kbuxlu3Vm2fERxk7cOSoDy"
)


@dataclass(frozen=True)
class EngineSettings:
    depth: int = 12
    movetime_ms: int | None = 1_500
    threads: int = 1
    hash_mb: int = 16
    multipv: int = 3
    auto_depth: bool = False

    def __post_init__(self) -> None:
        if not 1 <= self.depth <= 99:
            raise ValueError("Depth must be between 1 and 99")
        if self.movetime_ms is not None and not 1 <= self.movetime_ms <= 600_000:
            raise ValueError("Think time must be between 1 and 600000 ms")
        if not 1 <= self.threads <= 64:
            raise ValueError("Threads must be between 1 and 64")
        if not 1 <= self.hash_mb <= 4_096:
            raise ValueError("Hash memory must be between 1 and 4096 MB")
        if not 1 <= self.multipv <= 10:
            raise ValueError("MultiPV must be between 1 and 10")


@dataclass(frozen=True)
class InfoUpdate:
    depth: int
    nodes: int
    multipv: int
    score: chess.engine.PovScore
    pv: tuple[str, ...]
    seldepth: int = 0
    nps: int = 0
    time_ms: int = 0


def parse_info_line(line: str, perspective: chess.Color) -> InfoUpdate | None:
    tokens = line.split()
    if not tokens or tokens[0] != "info":
        return None

    depth = 0
    seldepth = 0
    nodes = 0
    nps = 0
    time_ms = 0
    multipv = 1
    score: chess.engine.Score | None = None
    pv: tuple[str, ...] = ()
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "depth" and index + 1 < len(tokens):
            depth = int(tokens[index + 1])
            index += 2
        elif token == "seldepth" and index + 1 < len(tokens):
            seldepth = int(tokens[index + 1])
            index += 2
        elif token == "nodes" and index + 1 < len(tokens):
            nodes = int(tokens[index + 1])
            index += 2
        elif token == "nps" and index + 1 < len(tokens):
            nps = int(tokens[index + 1])
            index += 2
        elif token == "time" and index + 1 < len(tokens):
            time_ms = int(tokens[index + 1])
            index += 2
        elif token == "multipv" and index + 1 < len(tokens):
            multipv = int(tokens[index + 1])
            index += 2
        elif token == "score" and index + 2 < len(tokens):
            kind = tokens[index + 1]
            value = int(tokens[index + 2])
            score = chess.engine.Cp(value) if kind == "cp" else chess.engine.Mate(value)
            index += 3
        elif token == "pv":
            pv = tuple(tokens[index + 1 :])
            break
        else:
            index += 1

    if score is None or not pv:
        return None
    return InfoUpdate(
        depth=depth,
        nodes=nodes,
        multipv=multipv,
        score=chess.engine.PovScore(score, perspective),
        pv=pv,
        seldepth=seldepth,
        nps=nps,
        time_ms=time_ms,
    )


def validate_atomic_pv(board: chess.variant.AtomicBoard, pv: tuple[str, ...]) -> bool:
    candidate = board.copy()
    for uci in pv:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            return False
        if move not in candidate.legal_moves:
            return False
        candidate.push(move)
    return True


def legal_pv_prefix(board: chess.variant.AtomicBoard, pv: tuple[str, ...]) -> tuple[str, ...]:
    """Return the longest legal prefix of a PV.

    Distinguishes an invalid first move (empty prefix) from an invalid continuation
    later in the line (non-empty prefix). Never fabricates moves: only moves that are
    legal on the Atomic board are included.
    """
    candidate = board.copy()
    prefix: list[str] = []
    for uci in pv:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            break
        if move not in candidate.legal_moves:
            break
        candidate.push(move)
        prefix.append(uci)
    return tuple(prefix)


def strip_castling_rights(fen: str) -> str:
    """Return a FEN with the castling field (index 2) cleared.

    NOTE: Atomic Chess *does* support castling, and Fairy-Stockfish agrees with
    python-chess on its legality, so analysis no longer strips castling rights
    (doing so would discard legal castling moves). This helper is retained only
    for callers that explicitly need a castling-free FEN; the side-to-move field
    (index 1) is left intact.
    """
    parts = fen.split()
    if len(parts) >= 3:
        parts[2] = "-"
    return " ".join(parts)


def find_engine(explicit_path: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(Path(explicit_path).expanduser())

    env_path = os.environ.get("ATOMIC_LAB_ENGINE")
    if env_path:
        candidates.append(Path(env_path).expanduser())

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "engine" / "fairy-stockfish-x86-64.exe")

    # ``uci.py`` lives at ``<repo>/src/atomic_lab/engine/uci.py``, so the
    # repository root is three levels up (parents[3]) — matching find_nnue.
    # Using parents[2] pointed at ``<repo>/src`` and never matched the bundled
    # ``assets/engine`` folder, so engine discovery silently fell back to cwd
    # and returned None whenever the app was launched from another directory.
    root = Path(__file__).resolve().parents[3]
    candidates.extend(
        [
            root / "assets" / "engine" / "fairy-stockfish-x86-64.exe",
            Path.cwd() / "assets" / "engine" / "fairy-stockfish-x86-64.exe",
        ]
    )

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()

    for name in (
        "fairy-stockfish-x86-64.exe",
        "fairy-stockfish.exe",
        "fairy-stockfish",
    ):
        located = shutil.which(name)
        if located:
            return Path(located).resolve()
    return None


def find_nnue(
    explicit_path: str | Path | None = None,
    engine_path: str | Path | None = None,
) -> Path | None:
    if explicit_path is not None:
        candidate = Path(explicit_path).expanduser()
        return candidate.resolve() if candidate.is_file() else None

    env_path = os.environ.get("ATOMIC_LAB_NNUE")
    if env_path:
        candidate = Path(env_path).expanduser()
        return candidate.resolve() if candidate.is_file() else None

    candidates: list[Path] = []
    if engine_path is not None:
        candidates.append(Path(engine_path).expanduser().with_name(NNUE_FILENAME))

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.extend(
            [
                Path(meipass) / "engine" / NNUE_FILENAME,
                Path(meipass) / NNUE_FILENAME,
            ]
        )

    root = Path(__file__).resolve().parents[3]
    candidates.extend(
        [
            root / "assets" / "engine" / NNUE_FILENAME,
            Path.cwd() / "assets" / "engine" / NNUE_FILENAME,
        ]
    )

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def verify_nnue(
    path: str | Path,
    cancel_event: threading.Event | None = None,
) -> Path:
    network = Path(path).expanduser()
    if not network.is_file():
        raise NNUEVerificationError(f"Atomic NNUE network not found: {network}")

    digest = hashlib.sha256()
    with network.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Fairy-Stockfish startup cancelled")
            digest.update(chunk)
    if cancel_event is not None and cancel_event.is_set():
        raise AnalysisCancelled("Fairy-Stockfish startup cancelled")
    actual = digest.hexdigest()
    if actual != NNUE_SHA256:
        raise NNUEVerificationError(
            "Atomic NNUE network checksum mismatch: "
            f"expected {NNUE_SHA256}, got {actual}. Re-download the official network."
        )
    return network.resolve()


class UCIEngine:
    def __init__(self, path: str | Path, nnue_path: str | Path | None = None) -> None:
        self.path = Path(path)
        self._requested_nnue_path = nnue_path
        self.nnue_path: Path | None = None
        self.nnue_sha256: str | None = None
        self.atomic_verified = False
        self.nnue_verified = False
        self._process: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=20)
        self._write_lock = threading.Lock()
        self._search_lock = threading.Lock()
        self._searching = False
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._options: dict[str, set[str]] = {}

    def start(
        self,
        cancel_event: threading.Event | None = None,
    ) -> UCIEngine:
        if self._process is not None:
            return self
        if cancel_event is not None and cancel_event.is_set():
            raise AnalysisCancelled("Fairy-Stockfish startup cancelled")
        if not self.path.is_file():
            raise EngineError(f"Fairy-Stockfish executable not found: {self.path}")

        network = find_nnue(self._requested_nnue_path, self.path)
        if network is None:
            raise NNUEVerificationError(
                f"Atomic NNUE network not found. Expected {NNUE_FILENAME} beside "
                f"Fairy-Stockfish or download it from {NNUE_DOWNLOAD_URL}"
            )
        self.nnue_path = verify_nnue(network, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise AnalysisCancelled("Fairy-Stockfish startup cancelled")
        self.nnue_sha256 = NNUE_SHA256

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._process = subprocess.Popen(
                [str(self.path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise EngineError(f"Could not start Fairy-Stockfish: {exc}") from exc

        self._reader_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

        try:
            self._send("uci")
            self._wait_for("uciok", timeout=10.0, cancel_event=cancel_event)
            variant_options = self._options.get("UCI_Variant", set())
            if "atomic" not in variant_options:
                raise AtomicVariantError("Fairy-Stockfish does not advertise the atomic UCI variant")
            if "EvalFile" not in self._options or "Use NNUE" not in self._options:
                raise NNUEVerificationError(
                    "Fairy-Stockfish does not advertise the EvalFile and Use NNUE options"
                )
            self._send("setoption name UCI_Variant value atomic")
            self._send(f"setoption name EvalFile value {self.nnue_path}")
            self._send("setoption name Use NNUE value true")
            self._send("setoption name UCI_AnalyseMode value true")
            self._send("isready")
            self._wait_for("readyok", timeout=10.0, cancel_event=cancel_event)
            self._verify_nnue_runtime(cancel_event)
        except Exception:
            self.close()
            raise
        self.atomic_verified = True
        return self

    def _verify_nnue_runtime(
        self,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self._send("position startpos")
        self._send("eval")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Fairy-Stockfish startup cancelled")
            remaining = max(0.01, deadline - time.monotonic())
            try:
                line = self._lines.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if line is None:
                raise NNUEVerificationError(
                    "Fairy-Stockfish exited while verifying the NNUE network"
                )
            if line.startswith("NNUE evaluation"):
                self.nnue_verified = True
                return
            if line.startswith("Final evaluation"):
                raise NNUEVerificationError(
                    "Fairy-Stockfish loaded the network settings but reported a classical evaluation"
                )
        raise NNUEVerificationError(
            "Fairy-Stockfish did not report an NNUE evaluation after loading the network"
        )

    def _read_stdout(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        for line in process.stdout:
            stripped = line.strip()
            if stripped.startswith("option name "):
                self._parse_option(stripped)
            self._lines.put(stripped)
        self._lines.put(None)

    def _read_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        for line in process.stderr:
            self._stderr.append(line.strip())

    def _parse_option(self, line: str) -> None:
        tokens = line.split()
        if "name" not in tokens or "type" not in tokens:
            return
        name_index = tokens.index("name") + 1
        type_index = tokens.index("type")
        if name_index >= type_index:
            return
        name = " ".join(tokens[name_index:type_index])
        variants = {tokens[index + 1] for index, token in enumerate(tokens) if token == "var" and index + 1 < len(tokens)}
        self._options[name] = variants

    def _send(self, command: str) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise EngineError("Fairy-Stockfish process is not running")
        with self._write_lock:
            try:
                process.stdin.write(command + "\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise EngineError(f"Fairy-Stockfish communication failed: {exc}") from exc

    def _wait_for(
        self,
        expected: str,
        timeout: float,
        cancel_event: threading.Event | None = None,
    ) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Fairy-Stockfish startup cancelled")
            remaining = max(0.01, deadline - time.monotonic())
            try:
                line = self._lines.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if line is None:
                raise EngineError("Fairy-Stockfish exited unexpectedly")
            if line == expected:
                return
        raise EngineError(f"Timed out waiting for Fairy-Stockfish '{expected}'")

    def _configure(self, settings: EngineSettings) -> None:
        self._send(f"setoption name Threads value {settings.threads}")
        self._send(f"setoption name Hash value {settings.hash_mb}")
        self._send(f"setoption name MultiPV value {settings.multipv}")

    def _run_search(
        self,
        board: chess.variant.AtomicBoard,
        engine_fen: str,
        settings: EngineSettings,
        cancel_event: threading.Event | None,
        on_info: Callable[[PositionAnalysis], None] | None,
    ) -> tuple[str | None, dict[int, InfoUpdate]]:
        """Run a single engine search and return ``(bestmove, multipv updates)``.

        Fairy-Stockfish is configured for Atomic Chess on every search
        (requirement 2). The FEN (including any KQkq castling rights) is sent
        verbatim: Atomic Chess supports castling and python-chess and
        Fairy-Stockfish agree on its legality, so preserving the rights keeps
        legal castling moves available. Illegal engine output is filtered by the
        caller's AtomicBoard validation and never accepted.
        """
        updates: dict[int, InfoUpdate] = {}
        bestmove: str | None = None
        cancelled = False
        stop_sent = False
        self._send("setoption name UCI_Variant value atomic")
        self._configure(settings)
        self._send(f"position fen {engine_fen}")
        if settings.auto_depth:
            command = (
                "go infinite"
                if settings.movetime_ms is None
                else f"go movetime {settings.movetime_ms}"
            )
        elif settings.movetime_ms is None:
            command = f"go depth {settings.depth}"
        else:
            command = f"go depth {settings.depth} movetime {settings.movetime_ms}"
        self._send(command)

        while bestmove is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                if not stop_sent:
                    self._send("stop")
                    stop_sent = True
            try:
                line = self._lines.get(timeout=0.1)
            except queue.Empty:
                if self._process is not None and self._process.poll() is not None:
                    raise EngineError("Fairy-Stockfish exited during analysis")
                continue
            if line is None:
                raise EngineError("Fairy-Stockfish exited during analysis")
            if line.startswith("info "):
                update = parse_info_line(line, board.turn)
                if update is not None:
                    current = updates.get(update.multipv)
                    if current is None or update.depth >= current.depth:
                        updates[update.multipv] = update
                        best_update = updates.get(1)
                        if (
                            on_info is not None
                            and not cancelled
                            and best_update is not None
                            and best_update.depth >= 1
                            and update.depth == best_update.depth
                        ):
                            partial_vars = tuple(
                                EngineVariation(
                                    multipv=mpv,
                                    score_white=upd.score,
                                    pv=legal_pv_prefix(board, upd.pv),
                                )
                                for mpv, upd in sorted(updates.items())
                                if best_update is not None
                                and upd.depth == best_update.depth
                                and mpv <= settings.multipv
                                if legal_pv_prefix(board, upd.pv)
                            )
                            if partial_vars:
                                on_info(
                                    PositionAnalysis(
                                        fen=board.fen(),
                                        depth=best_update.depth,
                                        nodes=best_update.nodes,
                                        variations=partial_vars,
                                        seldepth=best_update.seldepth,
                                        nps=best_update.nps,
                                        time_ms=best_update.time_ms,
                                    )
                                )
            elif line.startswith("bestmove "):
                bestmove = line.split()[1]

        if cancelled:
            raise AnalysisCancelled("Analysis cancelled because a newer position was selected")
        return bestmove, updates

    def analyse(
        self,
        fen: str,
        settings: EngineSettings = EngineSettings(),
        cancel_event: threading.Event | None = None,
        on_info: Callable[[PositionAnalysis], None] | None = None,
    ) -> PositionAnalysis:
        self.start()
        if not self.atomic_verified:
            # Guard defensively: never silently analyse in standard chess (req 9).
            raise AtomicVariantError("Fairy-Stockfish is not configured for Atomic Chess")
        try:
            board = chess.variant.AtomicBoard(fen)
        except ValueError as exc:
            raise EngineError(f"Invalid FEN sent to Fairy-Stockfish: {fen}") from exc
        if board.is_game_over():
            return PositionAnalysis(fen=fen, depth=0, nodes=0, variations=())

        legal_moves = {move.uci() for move in board.legal_moves}
        # Atomic Chess DOES support castling (under Atomic-specific check rules),
        # and python-chess and Fairy-Stockfish agree on castling legality. Send the
        # FEN verbatim (including any KQkq rights) so legal castling moves are
        # preserved; genuinely illegal engine output is still rejected by the
        # AtomicBoard validation below and never accepted.
        engine_fen = fen

        diagnostic: EngineDiagnostic | None = None
        bestmove: str | None = None
        updates: dict[int, InfoUpdate] = {}

        # Retry once if the engine returns an illegal bestmove, then diagnose rather
        # than silently accepting an illegal recommendation (req 6, 7).
        for attempt in range(1, 3):
            try:
                bestmove, updates = self._run_search(
                    board, engine_fen, settings, cancel_event, on_info
                )
            except AnalysisCancelled:
                raise
            if bestmove in legal_moves:
                break
            diagnostic = EngineDiagnostic(
                position_fen=fen,
                raw_bestmove=bestmove,
                failed_multipv=None,
                raw_pv=(),
                failure_type="illegal_first_move",
                legal_prefix=(),
                note=(
                    f"Fairy-Stockfish returned a non-Atomic bestmove {bestmove!r} "
                    f"on attempt {attempt}; position fen={fen}"
                ),
            )
            if attempt >= 2:
                break

        if bestmove not in legal_moves:
            # Engine's actual bestmove is illegal and could not be recovered:
            # diagnose, never accept it, mark the position incomplete (req 6, 7, 10).
            return PositionAnalysis(
                fen=fen,
                depth=0,
                nodes=0,
                variations=(),
                analysis_complete=False,
                diagnostic=diagnostic,
            )

        if bestmove == "(none)":
            if board.is_game_over():
                return PositionAnalysis(fen=fen, depth=0, nodes=0, variations=())
            raise EngineError(
                "Fairy-Stockfish returned no best move for a non-terminal position"
            )

        variations: list[EngineVariation] = []
        truncated = False
        discarded: list[tuple[int, tuple[str, ...]]] = []
        for multipv in sorted(updates)[: settings.multipv]:
            update = updates[multipv]
            prefix = legal_pv_prefix(board, update.pv)
            if not prefix:
                # Invalid first move: discard this secondary variation entirely
                # without failing the analysis if valid alternatives remain (req 5).
                discarded.append((multipv, update.pv))
                continue
            if len(prefix) < len(update.pv):
                # Invalid continuation later in the PV: preserve the valid legal
                # prefix (req 4). Keep the engine's real score; note truncation.
                truncated = True
            variations.append(
                EngineVariation(
                    multipv=multipv,
                    score_white=update.score,
                    pv=prefix,
                )
            )

        if not variations:
            # No usable variation at all: cannot reliably evaluate this position.
            note_parts = [f"Fairy-Stockfish returned no valid variations for fen={fen}"]
            if discarded:
                note_parts.append(
                    "discarded variations with illegal first moves: "
                    + ", ".join(
                        f"multipv={mpv} pv={' '.join(pv)}" for mpv, pv in discarded
                    )
                )
            return PositionAnalysis(
                fen=fen,
                depth=max((u.depth for u in updates.values()), default=0),
                nodes=max((u.nodes for u in updates.values()), default=0),
                variations=(),
                analysis_complete=False,
                diagnostic=EngineDiagnostic(
                    position_fen=fen,
                    raw_bestmove=bestmove,
                    failed_multipv=None,
                    raw_pv=(),
                    failure_type="illegal_first_move",
                    legal_prefix=(),
                    note="; ".join(note_parts),
                ),
            )

        if truncated or discarded:
            # Record a diagnostic for transparency without failing the analysis
            # (valid alternatives remain).
            detail = []
            if discarded:
                detail.append(
                    "discarded multipv "
                    + ",".join(str(mpv) for mpv, _ in discarded)
                    + " (illegal first move)"
                )
            if truncated:
                detail.append("one or more PVs truncated to their legal prefix")
            diagnostic = EngineDiagnostic(
                position_fen=fen,
                raw_bestmove=bestmove,
                failed_multipv=None,
                raw_pv=(),
                failure_type="illegal_continuation",
                legal_prefix=tuple(variations[0].pv) if variations else (),
                note="; ".join(detail),
            )

        main_update = updates.get(1) or min(updates.values(), key=lambda update: update.multipv)
        return PositionAnalysis(
            fen=fen,
            depth=main_update.depth,
            nodes=main_update.nodes,
            variations=tuple(variations),
            analysis_complete=True,
            diagnostic=diagnostic,
            seldepth=main_update.seldepth,
            nps=main_update.nps,
            time_ms=main_update.time_ms,
        )

    def stop(self) -> None:
        if self._searching:
            self._send("stop")

    def close(self) -> None:
        process = self._process
        if process is None:
            return
        try:
            if process.poll() is None:
                self._send("quit")
                process.wait(timeout=2.0)
        except Exception:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    process.kill()
        finally:
            self._process = None
            self.atomic_verified = False
            self.nnue_verified = False

    def __enter__(self) -> UCIEngine:
        return self.start()

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()
