from __future__ import annotations

import json
import random
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

import chess
import chess.engine

from atomic_lab.domain.analysis import (
    EngineVariation,
    PositionAnalysis,
    assess_move,
    solver_has_forced_mate_loss,
)
from atomic_lab.domain.rules import AtomicRulesError, board_from_fen, score_to_mover, score_to_white
from atomic_lab.engine.uci import AnalysisCancelled, EngineSettings, UCIEngine
from atomic_lab.review.mistakes import categorize_mistake
from atomic_lab.review.pgn import export_session, parse_pgn
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    CategoryAttemptStats,
    CategoryCount,
    GameRepository,
    ImportRepository,
    MoveAnalysisRecord,
    MoveRepository,
    QuizRecord,
    QuizRepository,
    SettingsRepository,
    puzzle_key_for,
)


@dataclass(frozen=True)
class AnswerResult:
    quiz: QuizRecord
    attempted_move: str
    correct: bool
    score: int
    best_move: str
    explanation: str
    attempt_id: int | None = None


# Move classifications that count as a correct puzzle answer. ``good`` is included
# because a sound engine alternative is a valid solution even when it is not the
# engine's single top choice; only inaccuracy/mistake/blunder fail the puzzle.
_POSITIVE_CLASSIFICATIONS = {"best", "good", "excellent"}


@dataclass(frozen=True)
class PlayerAnalysisProgress:
    games_total: int
    games_analyzed: int
    positions_analyzed: int
    mistakes_found: int
    quizzes_created: int


@dataclass(frozen=True)
class PlayerQuizResult:
    quizzes: list[QuizRecord]
    games_analyzed: int
    mistakes_found: int
    cancelled: bool


@dataclass(frozen=True)
class TrainingStats:
    attempts: int
    correct: int
    accuracy: float
    current_streak: int
    best_streak: int


@dataclass(frozen=True)
class CorpusQuizProgress:
    sampled: int
    analyzed: int
    created: int


@dataclass(frozen=True)
class CorpusQuizResult:
    quizzes: list[QuizRecord]
    cancelled: bool


@dataclass(frozen=True)
class ReviewResult:
    """Engine review of a single move in a position."""

    before: PositionAnalysis
    after: PositionAnalysis
    played_move: str
    best_move: str
    classification: str
    eval_loss: int
    explanation: str


@dataclass(frozen=True)
class PlayerMistake:
    """A mistake made by a specific player in an imported game."""

    game_id: int
    ply: int
    position_fen: str
    move_uci: str
    san: str
    best_move: str
    eval_loss: int
    classification: str
    category: str | None
    player_color: str
    source_white: str | None
    source_black: str | None
    source_result: str | None


class TrainingService:
    # A position must be analyzed to at least this depth before it is trusted for
    # quiz generation. Stored analyses (depth 0) are exempt: their depth is not
    # persisted, so only the exact mate verdict below can be applied to them.
    _MIN_QUIZ_DEPTH = 6

    def __init__(self, database: Database) -> None:
        self.database = database
        self.moves = MoveRepository(database)
        self.quizzes = QuizRepository(database)
        self.imports = ImportRepository(database)
        self.games = GameRepository(database)
        # Cache quiz-position verdicts (None == accepted) keyed by FEN so a
        # position is validated at most once per service instance.
        self._quiz_validation_cache: dict[str, str | None] = {}

    @staticmethod
    def _difficulty(move: MoveAnalysisRecord) -> str:
        if move.eval_loss > 175:
            return "hard"
        if move.eval_loss > 75:
            return "medium"
        return "easy"

    def _available(self, moves: list[MoveAnalysisRecord]) -> list[MoveAnalysisRecord]:
        return [move for move in moves if not self.quizzes.source_exists(move.id)]

    @staticmethod
    def _stored_position_analysis(position_fen: str, variations_json: str | None) -> PositionAnalysis | None:
        """Rebuild a :class:`PositionAnalysis` from a stored move's engine data.

        Returns ``None`` when no trustworthy variation data was persisted, so the
        caller can treat the position conservatively (skip it). Mate scores are
        preserved verbatim by ``score_to_white``, so a stored forced mate keeps
        its large magnitude and is still detectable.
        """
        if not variations_json:
            return None
        try:
            raw = json.loads(variations_json)
        except (TypeError, ValueError):
            return None
        variations: list[EngineVariation] = []
        for item in raw if isinstance(raw, list) else []:
            try:
                cp = int(item["score_white_cp"])
                variations.append(
                    EngineVariation(
                        multipv=int(item.get("multipv", len(variations) + 1)),
                        score_white=chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE),
                        pv=tuple(item.get("pv", [])),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        if not variations:
            return None
        return PositionAnalysis(fen=position_fen, depth=0, nodes=0, variations=tuple(variations))

    def _quiz_position_rejection_reason(
        self, position_fen: str, analysis: PositionAnalysis | None
    ) -> str | None:
        """Why a position must not become a puzzle, or ``None`` when it is usable.

        Rejects terminal/illegal positions, positions with no legal moves, and
        positions where the solver already faces an unavoidable forced mate. A
        position the solver can win by force is *not* rejected. Verdicts are
        cached by FEN for the life of the service.
        """
        if position_fen in self._quiz_validation_cache:
            return self._quiz_validation_cache[position_fen]
        reason = self._compute_rejection_reason(position_fen, analysis)
        self._quiz_validation_cache[position_fen] = reason
        return reason

    def _compute_rejection_reason(
        self, position_fen: str, analysis: PositionAnalysis | None
    ) -> str | None:
        try:
            board = board_from_fen(position_fen)
        except AtomicRulesError:
            return "illegal_position"
        if board.is_game_over():
            return "game_over"
        if not any(board.legal_moves):
            return "no_legal_moves"
        if analysis is None or not analysis.variations:
            return "unreliable_analysis"
        if not analysis.analysis_complete:
            return "unreliable_analysis"
        if 0 < analysis.depth < self._MIN_QUIZ_DEPTH:
            return "unreliable_analysis"
        if solver_has_forced_mate_loss(analysis, board.turn):
            return "forced_loss"
        return None

    def _candidates(self, mode: str, *, scope: str = "auto") -> list[MoveAnalysisRecord]:
        if scope == "main":
            main_filter: int | None = 1
        elif scope == "opponent":
            main_filter = 0
        elif scope == "all":
            main_filter = None
        else:
            has_main_accounts = bool(SettingsRepository(self.database).main_account_names_lower())
            main_filter = 1 if has_main_accounts else None
        if mode == "recurring":
            for weakness in self.quizzes.recurring_quiz_mistakes(min_attempts=1):
                if weakness.mistakes > 0:
                    candidates = self.moves.training_candidates(
                        limit=200,
                        category=weakness.category,
                        is_main_player=main_filter,
                    )
                    available = self._available(candidates)
                    if available:
                        return available
            for category in self.moves.recurring_categories(min_count=2, is_main_player=main_filter):
                candidates = self.moves.training_candidates(
                    limit=200,
                    category=category.category,
                    is_main_player=main_filter,
                )
                available = self._available(candidates)
                if available:
                    return available
        if scope in {"main", "opponent"}:
            return self.moves.training_candidates(limit=200, is_main_player=main_filter)
        if main_filter is not None:
            main_candidates = self.moves.training_candidates(limit=200, is_main_player=1)
            available_main = self._available(main_candidates)
            if available_main:
                return available_main
        return self.moves.training_candidates(limit=200, is_main_player=main_filter)

    def generate(self, mode: str = "mistakes", count: int = 1, *, scope: str = "auto") -> list[QuizRecord]:
        if mode not in {"daily", "mistakes", "recurring"}:
            raise ValueError("Training mode must be daily, mistakes, or recurring")
        if scope not in {"auto", "all", "main", "opponent"}:
            raise ValueError("Training scope must be auto, all, main, or opponent")
        if count < 1:
            raise ValueError("Quiz count must be positive")
        candidates = self._available(self._candidates(mode, scope=scope))
        if mode == "daily":
            random.Random(date.today().isoformat()).shuffle(candidates)
        created: list[QuizRecord] = []
        for move in candidates:
            if len(created) >= count:
                break
            analysis = self._stored_position_analysis(move.position_fen, move.variations_json)
            if self._quiz_position_rejection_reason(move.position_fen, analysis) is not None:
                continue
            # Never regenerate a puzzle that already exists (completed or not) under a
            # different temporary id; the stable identity is the position + played move.
            if self.quizzes.puzzle_exists(puzzle_key_for(move.position_fen, move.move_uci)):
                continue
            board = board_from_fen(move.position_fen)
            try:
                san = board.san(chess.Move.from_uci(move.move_uci))
            except ValueError:
                san = move.move_uci
            game = self.games.get(move.game_id)
            engine_data = json.dumps({"variations": json.loads(move.variations_json)}) if move.variations_json else None
            quiz_id = self.quizzes.create(
                mode=mode,
                difficulty=self._difficulty(move),
                source_move_id=move.id,
                position_fen=move.position_fen,
                best_move=move.best_move,
                played_move=move.move_uci,
                san=san,
                explanation=move.explanation,
                player_color="white" if move.ply % 2 == 1 else "black",
                source_white=game.white if game is not None else None,
                source_black=game.black if game is not None else None,
                source_result=game.result if game is not None else None,
                engine_data=engine_data,
                mistake_category=move.mistake_category,
            )
            quiz = self.quizzes.get(quiz_id)
            if quiz is None:
                raise RuntimeError("Failed to create quiz")
            created.append(quiz)
        return created

    def generate_player_mistakes(
        self,
        username: str,
        *,
        count: int = 1,
        color: str | None = None,
    ) -> list[QuizRecord]:
        """Generate quizzes from mistakes made by a specific player in analyzed games.

        ``username`` is matched case-insensitively against the White/Black names.
        ``color`` optionally filters to only mistakes made as White or Black.
        """
        if count < 1:
            raise ValueError("Quiz count must be positive")
        normalized = username.strip().lower()
        if not normalized:
            return []

        rows = self.moves.mistakes_by_username(normalized, color=color)
        if not rows:
            return []

        # Rows arrive already ordered by eval_loss DESC with deterministic
        # tie-breaks, so the first move seen for a position is the one to keep.
        target_games: dict[int, tuple[str, str | None, str | None, str | None]] = {}
        seen_fens: set[str] = set()
        unique: list[MoveAnalysisRecord] = []
        for row in rows:
            move = row.move
            target_games[move.game_id] = (
                row.player_color,
                row.source_white,
                row.source_black,
                row.source_result,
            )
            if move.position_fen not in seen_fens:
                seen_fens.add(move.position_fen)
                unique.append(move)

        available = self._available(unique)
        if not available:
            return []

        created: list[QuizRecord] = []
        for move in available:
            if len(created) >= count:
                break
            analysis = self._stored_position_analysis(move.position_fen, move.variations_json)
            if self._quiz_position_rejection_reason(move.position_fen, analysis) is not None:
                continue
            if self.quizzes.puzzle_exists(puzzle_key_for(move.position_fen, move.move_uci)):
                continue
            board = board_from_fen(move.position_fen)
            try:
                san = board.san(chess.Move.from_uci(move.move_uci))
            except ValueError:
                san = move.move_uci
            player_color, source_white, source_black, source_result = target_games[move.game_id]
            engine_data = json.dumps({"variations": json.loads(move.variations_json)}) if move.variations_json else None
            quiz_id = self.quizzes.create(
                mode="player_mistakes",
                difficulty=self._difficulty(move),
                source_move_id=move.id,
                position_fen=move.position_fen,
                best_move=move.best_move,
                played_move=move.move_uci,
                san=san,
                explanation=move.explanation,
                player_color=player_color,
                source_white=source_white,
                source_black=source_black,
                source_result=source_result,
                source_kind="player_mistakes",
                engine_data=engine_data,
                mistake_category=move.mistake_category,
            )
            quiz = self.quizzes.get(quiz_id)
            if quiz is None:
                raise RuntimeError("Failed to create quiz")
            created.append(quiz)
        return created

    def analyze_imported_player_games(
        self,
        username: str,
        engine,
        *,
        settings: EngineSettings = EngineSettings(),
        count: int = 10,
        max_games: int = 10,
        color: str | None = None,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[PlayerAnalysisProgress], None] | None = None,
    ) -> PlayerQuizResult:
        """Analyze unanalyzed imported games for ``username`` with Fairy-Stockfish and generate mistake quizzes."""
        if count < 1:
            raise ValueError("Quiz count must be positive")
        normalized = username.strip().lower()
        if not normalized:
            return PlayerQuizResult(quizzes=[], games_analyzed=0, mistakes_found=0, cancelled=False)
        if cancel_event is not None and cancel_event.is_set():
            return PlayerQuizResult(quizzes=[], games_analyzed=0, mistakes_found=0, cancelled=True)

        existing = self.generate_player_mistakes(username, count=count, color=color)
        if len(existing) >= count:
            return PlayerQuizResult(
                quizzes=existing,
                games_analyzed=0,
                mistakes_found=len(existing),
                cancelled=False,
            )

        imported_games = self.imports.games_for_player(
            username,
            color=color,
            unanalyzed_only=True,
            limit=max_games,
        )
        games_total = len(imported_games)
        games_analyzed = 0
        positions_analyzed = 0
        mistakes_found = 0
        cancelled = False

        for imp_game in imported_games:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            if len(existing) + mistakes_found >= count * 2 and games_analyzed >= 1:
                break

            is_white = (imp_game.white or "").strip().lower() == normalized
            player_color = "white" if is_white else "black"
            target_turn = chess.WHITE if is_white else chess.BLACK

            move_items: list[tuple[int, str, str, str, str, chess.Color]] = []
            initial_fen = chess.variant.AtomicBoard().fen()
            pgn_text = imp_game.pgn or ""
            if pgn_text.strip():
                try:
                    parsed = parse_pgn(pgn_text)
                    initial_fen = parsed.session.initial_fen
                    for rec in parsed.session.records:
                        move_items.append(
                            (rec.ply, rec.before_fen, rec.move_uci, rec.after_fen, rec.san, rec.mover)
                        )
                except ValueError:
                    move_items = []
            if not move_items:
                positions = self.imports.positions_for_game(imp_game.id)
                for pos in positions:
                    board = board_from_fen(pos.fen)
                    try:
                        mv = chess.Move.from_uci(pos.played_move)
                        if mv not in board.legal_moves:
                            continue
                        san = board.san(mv)
                        mover = board.turn
                        board.push(mv)
                        move_items.append((pos.ply, pos.fen, pos.played_move, board.fen(), san, mover))
                    except ValueError:
                        continue
                if not pgn_text and move_items:
                    initial_fen = move_items[0][1]

            player_moves = [item for item in move_items if item[5] == target_turn]
            if not player_moves:
                continue

            game_id = self.games.create(
                white=imp_game.white or "White",
                black=imp_game.black or "Black",
                result=imp_game.result,
                initial_fen=initial_fen,
                pgn=pgn_text,
                source="lichess_import",
            )
            try:
                for ply, before_fen, move_uci, after_fen, san, mover in player_moves:
                    if cancel_event is not None and cancel_event.is_set():
                        raise AnalysisCancelled("Player game analysis cancelled")
                    before = engine.analyse(before_fen, settings, cancel_event)
                    positions_analyzed += 1
                    variations = [
                        {
                            "multipv": line.multipv,
                            "score_white_cp": score_to_white(line.score_white),
                            "pv": list(line.pv),
                        }
                        for line in before.variations
                    ]
                    if move_uci == before.best_move:
                        score_mover = score_to_mover(before.best_variation.score_white, mover)
                        self.moves.add(
                            game_id=game_id,
                            ply=ply,
                            position_fen=before_fen,
                            move_uci=move_uci,
                            san=san,
                            best_move=before.best_move,
                            eval_before=score_mover,
                            eval_after=score_mover,
                            eval_loss=0,
                            variations=variations,
                            explanation=self._best_move_explanation(before, move_uci),
                            classification="best",
                            category=None,
                        )
                    else:
                        after = engine.analyse(after_fen, settings, cancel_event)
                        positions_analyzed += 1
                        assessment = assess_move(before, after, move_uci, mover)
                        category = categorize_mistake(assessment, ply)
                        explanation = self._review_explanation(assessment, category)
                        self.moves.add(
                            game_id=game_id,
                            ply=ply,
                            position_fen=before_fen,
                            move_uci=move_uci,
                            san=san,
                            best_move=assessment.best_move,
                            eval_before=assessment.eval_before_mover,
                            eval_after=assessment.eval_after_mover,
                            eval_loss=assessment.eval_loss,
                            variations=variations,
                            explanation=explanation,
                            classification=assessment.classification,
                            category=category,
                        )
                        if assessment.classification in {"inaccuracy", "mistake", "blunder"}:
                            mistakes_found += 1
                    if on_progress is not None:
                        on_progress(
                            PlayerAnalysisProgress(
                                games_total=games_total,
                                games_analyzed=games_analyzed,
                                positions_analyzed=positions_analyzed,
                                mistakes_found=mistakes_found,
                                quizzes_created=len(existing),
                            )
                        )
            except AnalysisCancelled:
                self.games.delete(game_id)
                cancelled = True
                break
            except Exception:
                self.games.delete(game_id)
                raise

            self.imports.mark_game_analyzed(imp_game.id, game_id)
            games_analyzed += 1
            if on_progress is not None:
                on_progress(
                    PlayerAnalysisProgress(
                        games_total=games_total,
                        games_analyzed=games_analyzed,
                        positions_analyzed=positions_analyzed,
                        mistakes_found=mistakes_found,
                        quizzes_created=len(existing),
                    )
                )

        remaining = max(0, count - len(existing))
        newly_created = (
            self.generate_player_mistakes(username, count=remaining, color=color)
            if remaining > 0
            else []
        )
        all_quizzes = existing + newly_created
        return PlayerQuizResult(
            quizzes=all_quizzes,
            games_analyzed=games_analyzed,
            mistakes_found=mistakes_found,
            cancelled=cancelled,
        )

    @staticmethod
    def _best_move_explanation(analysis: PositionAnalysis, move_uci: str) -> str:
        score = score_to_white(analysis.best_variation.score_white)
        return "\n".join(
            [
                "Engine facts (no LLM interpretation):",
                f"Played move: {move_uci} (matches Fairy-Stockfish top choice)",
                f"Evaluation: {score / 100:+.2f} (White perspective)",
                f"Best engine continuation: {' '.join(analysis.best_variation.pv)}",
            ]
        )

    @staticmethod
    def _corpus_difficulty(analysis: PositionAnalysis, board: chess.Board) -> str:
        if len(analysis.variations) < 2:
            return "medium"
        ordered = sorted(analysis.variations, key=lambda line: line.multipv)
        best = score_to_mover(ordered[0].score_white, board.turn)
        second = score_to_mover(ordered[1].score_white, board.turn)
        gap = max(0, best - second)
        if gap >= 150:
            return "easy"
        if gap <= 25:
            return "hard"
        return "medium"

    @staticmethod
    def _corpus_explanation(analysis: PositionAnalysis, ply: int, result: str) -> str:
        best = analysis.best_variation
        score = score_to_white(best.score_white)
        return "\n".join(
            [
                "Engine facts (no LLM interpretation):",
                f"Best move: {analysis.best_move}",
                f"Evaluation: {score / 100:+.2f} (White perspective)",
                f"Depth: {analysis.depth}; nodes: {analysis.nodes:,}",
                f"Best engine continuation: {' '.join(best.pv)}",
                f"Source: imported Atomic game, ply {ply}, result {result}.",
                "AI explanation was not generated; this quiz is grounded only in Fairy-Stockfish output.",
            ]
        )

    def generate_lichess(
        self,
        engine,
        *,
        count: int,
        settings: EngineSettings,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[CorpusQuizProgress], None] | None = None,
    ) -> CorpusQuizResult:
        if count < 1:
            raise ValueError("Quiz count must be positive")
        if cancel_event is not None and cancel_event.is_set():
            return CorpusQuizResult(quizzes=[], cancelled=True)
        positions = self.imports.sample_positions(count)
        created: list[QuizRecord] = []
        cancelled = False
        analyzed = 0
        for position in positions:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            board = board_from_fen(position.fen)
            try:
                analysis = engine.analyse(position.fen, settings, cancel_event)
            except AnalysisCancelled:
                cancelled = True
                break
            if analysis.best_move not in {move.uci() for move in board.legal_moves}:
                raise RuntimeError("Fairy-Stockfish returned an illegal Atomic best move")
            analyzed += 1
            # Skip positions the solver cannot survive (game already over, or an
            # unavoidable forced mate against them). Defensible and winning-by-
            # force positions stay eligible as puzzles.
            rejected = self._quiz_position_rejection_reason(position.fen, analysis) is not None
            if (
                not rejected
                and not self.quizzes.position_source_exists(position.id)
                and not self.quizzes.puzzle_exists(puzzle_key_for(position.fen, position.played_move))
            ):
                # Look up the imported game for player info
                game = self._imported_game_for_position(position.id)
                source_white = source_black = source_result = None
                player_color = None
                if game is not None:
                    source_white = game.white
                    source_black = game.black
                    source_result = game.result
                    player_color = "white" if position.ply % 2 == 1 else "black"
                engine_data = json.dumps(
                    {
                        "variations": [
                            {
                                "multipv": line.multipv,
                                "score_white_cp": score_to_white(line.score_white),
                                "pv": list(line.pv),
                            }
                            for line in analysis.variations
                        ],
                        "depth": analysis.depth,
                        "nodes": analysis.nodes,
                    }
                )
                quiz_id = self.quizzes.create(
                    mode="lichess",
                    difficulty=self._corpus_difficulty(analysis, board),
                    source_move_id=None,
                    position_fen=position.fen,
                    best_move=analysis.best_move,
                    played_move=position.played_move,
                    san=position.played_move,
                    explanation=self._corpus_explanation(analysis, position.ply, position.result),
                    source_kind="lichess",
                    source_position_id=position.id,
                    player_color=player_color,
                    source_white=source_white,
                    source_black=source_black,
                    source_result=source_result,
                    engine_data=engine_data,
                )
                quiz = self.quizzes.get(quiz_id)
                if quiz is None:
                    raise RuntimeError("Failed to create corpus quiz")
                created.append(quiz)
            if on_progress is not None:
                on_progress(
                    CorpusQuizProgress(
                        sampled=len(positions),
                        analyzed=analyzed,
                        created=len(created),
                    )
                )
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
        return CorpusQuizResult(quizzes=created, cancelled=cancelled)

    def _imported_game_for_position(self, position_id: int):
        """Look up the imported game that contains a given position."""
        with self.database.shared_read() as connection:
            row = connection.execute(
                """
                SELECT g.white, g.black, g.result
                FROM imported_positions p
                JOIN imported_games g ON p.game_id = g.id
                WHERE p.id = ?
                """,
                (position_id,),
            ).fetchone()
        if row is None:
            return None
        return type("Game", (), {"white": row["white"], "black": row["black"], "result": row["result"]})()

    def review_position(
        self,
        fen: str,
        engine,
        settings: EngineSettings,
        cancel_event: threading.Event | None = None,
    ) -> PositionAnalysis:
        """Analyze a single position with the engine and return the analysis."""
        if cancel_event is not None and cancel_event.is_set():
            raise AnalysisCancelled("Review cancelled")
        analysis = engine.analyse(fen, settings, cancel_event)
        board = board_from_fen(fen)
        if analysis.best_move not in {move.uci() for move in board.legal_moves}:
            raise RuntimeError("Fairy-Stockfish returned an illegal Atomic best move")
        return analysis

    def review_move(
        self,
        before_fen: str,
        after_fen: str,
        played_move_uci: str,
        mover: chess.Color,
        engine,
        settings: EngineSettings,
        cancel_event: threading.Event | None = None,
    ) -> ReviewResult:
        """Review a single move: analyze before/after positions and assess the move."""
        if cancel_event is not None and cancel_event.is_set():
            raise AnalysisCancelled("Review cancelled")
        before = self.review_position(before_fen, engine, settings, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise AnalysisCancelled("Review cancelled")
        after = self.review_position(after_fen, engine, settings, cancel_event)
        assessment = assess_move(before, after, played_move_uci, mover)
        category = categorize_mistake(assessment, 0)
        explanation = self._review_explanation(assessment, category)
        return ReviewResult(
            before=before,
            after=after,
            played_move=played_move_uci,
            best_move=assessment.best_move,
            classification=assessment.classification,
            eval_loss=assessment.eval_loss,
            explanation=explanation,
        )

    @staticmethod
    def _review_explanation(assessment, category: str | None) -> str:
        lines = [
            "Engine facts (no LLM interpretation):",
            f"Played move: {assessment.played_move}",
            f"Best move: {assessment.best_move}",
            f"Evaluation before: {assessment.eval_before_mover} cp (moving side)",
            f"Evaluation after: {assessment.eval_after_mover} cp (moving side)",
            f"Evaluation loss: {assessment.eval_loss} cp",
            f"Classification: {assessment.classification}",
        ]
        if category:
            lines.append(f"Mistake category: {category}")
        best_pv = " ".join(assessment.before.best_variation.pv)
        if best_pv:
            lines.append(f"Best engine continuation: {best_pv}")
        lines.append("AI explanation was not generated; configure a provider for coached interpretation.")
        return "\n".join(lines)

    def answer(
        self,
        quiz_id: int,
        attempted_move: str,
        *,
        eval_loss: int = 0,
        classification: str | None = None,
        used_hint: bool = False,
    ) -> AnswerResult:
        quiz = self.quizzes.get(quiz_id)
        if quiz is None:
            raise ValueError(f"Quiz {quiz_id} does not exist")
        try:
            move = chess.Move.from_uci(attempted_move.strip().lower())
        except ValueError:
            raise ValueError("Illegal Atomic Chess move") from None
        board = board_from_fen(quiz.position_fen)
        if move not in board.legal_moves:
            raise ValueError("Illegal Atomic Chess move")
        # Grade by the actual move quality, never by a bare match against the stored
        # best move: a Good move that differs from the engine's top choice is still a
        # correct answer, while only inaccuracy/mistake/blunder fail the puzzle.
        if classification is not None:
            correct = classification in _POSITIVE_CLASSIFICATIONS
        else:
            correct = move.uci() == quiz.best_move
        score = (50 if used_hint else 100) if correct else 0
        attempt_id = self.quizzes.record_attempt(
            quiz_id,
            move.uci(),
            correct,
            score,
            eval_loss=eval_loss,
            classification=classification or ("best" if correct else None),
            used_hint=used_hint,
        )
        return AnswerResult(
            quiz=quiz,
            attempted_move=move.uci(),
            correct=correct,
            score=score,
            best_move=quiz.best_move,
            explanation=quiz.explanation,
            attempt_id=attempt_id,
        )

    def mark_quiz_completed(self, quiz_id: int) -> None:
        """Persist that a puzzle was fully solved so it never reappears.

        Keyed on the puzzle's stable identity, so a re-generated copy of the same
        puzzle is marked complete too. Idempotent and transaction-backed.
        """
        self.quizzes.mark_completed(quiz_id)

    def completed_quizzes(self, limit: int = 200) -> list[QuizRecord]:
        return self.quizzes.completed_quizzes(limit)

    def recurring_quiz_weaknesses(self, min_attempts: int = 1) -> list[CategoryAttemptStats]:
        return self.quizzes.recurring_quiz_mistakes(min_attempts=min_attempts)

    def recurring_game_weaknesses(self, min_count: int = 1) -> list[CategoryCount]:
        return self.moves.recurring_categories(min_count=min_count)

    def statistics(self) -> TrainingStats:
        attempts = self.quizzes.history(limit=100_000)
        correct = sum(1 for attempt in attempts if attempt.correct)
        current_streak = 0
        for attempt in attempts:
            if not attempt.correct:
                break
            current_streak += 1
        best_streak = 0
        streak = 0
        for attempt in reversed(attempts):
            streak = streak + 1 if attempt.correct else 0
            best_streak = max(best_streak, streak)
        return TrainingStats(
            attempts=len(attempts),
            correct=correct,
            accuracy=round(correct * 100.0 / len(attempts), 2) if attempts else 0.0,
            current_streak=current_streak,
            best_streak=best_streak,
        )
