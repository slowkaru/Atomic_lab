from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Callable

from atomic_lab.ai.coach import Coach, CoachExplanation
from atomic_lab.domain.analysis import (
    EngineDiagnostic,
    MoveAssessment,
    PositionAnalysis,
    assess_move,
)
from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import score_to_white
from atomic_lab.engine.service import AnalysisCancelled
from atomic_lab.engine.uci import EngineError, EngineSettings
from atomic_lab.review.mistakes import categorize_mistake
from atomic_lab.review.pgn import export_session, parse_pgn
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import GameRepository, MoveAnalysisRecord, MoveRepository


def _incomplete_analysis(fen: str, reason: str) -> PositionAnalysis:
    """Return a PositionAnalysis marking a position as analysis-incomplete.

    Never fabricates engine moves or evaluations; only records that the position
    could not be reliably evaluated.
    """
    return PositionAnalysis(
        fen=fen,
        depth=0,
        nodes=0,
        variations=(),
        analysis_complete=False,
        diagnostic=EngineDiagnostic(
            position_fen=fen,
            raw_bestmove=None,
            failed_multipv=None,
            raw_pv=(),
            failure_type="illegal_first_move",
            legal_prefix=(),
            note=reason,
        ),
    )


@dataclass(frozen=True)
class ReviewedMove:
    record: MoveAnalysisRecord
    assessment: MoveAssessment
    explanation: CoachExplanation


@dataclass(frozen=True)
class ReviewResult:
    game_id: int
    moves: tuple[ReviewedMove, ...]


ProgressCallback = Callable[[int, int, ReviewedMove], None]


class GameReviewService:
    def __init__(
        self,
        engine,
        database: Database,
        coach: Coach,
        settings: EngineSettings | None = None,
    ) -> None:
        self.engine = engine
        self.database = database
        self.coach = coach
        self.settings = settings if settings is not None else EngineSettings()
        self.games = GameRepository(database)
        self.moves = MoveRepository(database)

    def review_pgn(
        self,
        pgn: str,
        *,
        source: str = "pgn",
        existing_game_id: int | None = None,
        progress: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ReviewResult:
        parsed = parse_pgn(pgn)
        return self.review_session(
            parsed.session,
            white=parsed.headers.get("White", "White"),
            black=parsed.headers.get("Black", "Black"),
            result=parsed.headers.get("Result", "*"),
            source=source,
            extra_headers=parsed.headers,
            existing_game_id=existing_game_id,
            progress=progress,
            cancel_event=cancel_event,
        )

    def _find_existing_game(self, white: str, black: str, pgn: str) -> int | None:
        with self.database.shared_read() as connection:
            row = connection.execute(
                """
                SELECT g.id FROM games g
                WHERE g.white = ? AND g.black = ? AND g.pgn = ?
                  AND EXISTS (SELECT 1 FROM move_analyses m WHERE m.game_id = g.id)
                ORDER BY g.id DESC
                LIMIT 1
                """,
                (white, black, pgn),
            ).fetchone()
        return int(row["id"]) if row is not None else None

    def review_session(
        self,
        session: GameSession,
        *,
        white: str = "White",
        black: str = "Black",
        result: str = "*",
        source: str = "manual",
        extra_headers: dict[str, str] | None = None,
        existing_game_id: int | None = None,
        progress: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ReviewResult:
        pgn = export_session(
            session,
            white=white,
            black=black,
            result=result,
            extra_headers=extra_headers,
        )
        reused = existing_game_id
        if reused is None:
            reused = self._find_existing_game(white, black, pgn)
        created_new = reused is None
        if reused is not None:
            game_id = reused
        else:
            game_id = self.games.create(
                white=white,
                black=black,
                result=result,
                initial_fen=session.initial_fen,
                pgn=pgn,
                source=source,
            )
        reviewed: list[ReviewedMove] = []
        previous_after: PositionAnalysis | None = None
        total = len(session.records)

        try:
            for record in session.records:
                if cancel_event is not None and cancel_event.is_set():
                    raise AnalysisCancelled("Game review cancelled")
                before = None
                # Reuse the previous position's analysis only when it is complete and
                # usable; otherwise re-analyse the current position fresh so an
                # incomplete analysis does not cascade into subsequent positions.
                if (
                    previous_after is not None
                    and previous_after.analysis_complete
                    and previous_after.variations
                ):
                    before = previous_after
                if before is None:
                    try:
                        before = self.engine.analyse(
                            record.before_fen, self.settings, cancel_event
                        )
                    except EngineError as exc:
                        before = _incomplete_analysis(record.before_fen, str(exc))
                try:
                    after = self.engine.analyse(record.after_fen, self.settings, cancel_event)
                except EngineError as exc:
                    after = _incomplete_analysis(record.after_fen, str(exc))
                previous_after = after if after.analysis_complete else None
                assessment = assess_move(before, after, record.move_uci, record.mover)
                category = categorize_mistake(assessment, record.ply)
                explanation = self.coach.explain(assessment, category)
                variations = [
                    {
                        "multipv": line.multipv,
                        "score_white_cp": score_to_white(line.score_white),
                        "pv": list(line.pv),
                    }
                    for line in before.variations
                ]
                move_id = self.moves.add(
                    game_id=game_id,
                    ply=record.ply,
                    position_fen=record.before_fen,
                    move_uci=record.move_uci,
                    san=record.san,
                    best_move=assessment.best_move,
                    eval_before=assessment.eval_before_mover,
                    eval_after=assessment.eval_after_mover,
                    eval_loss=assessment.eval_loss,
                    variations=variations,
                    explanation=explanation.text,
                    classification=assessment.classification,
                    category=category,
                )
                saved = self.moves.get(move_id)
                if saved is None:
                    raise RuntimeError("Failed to save move analysis")
                reviewed_move = ReviewedMove(record=saved, assessment=assessment, explanation=explanation)
                reviewed.append(reviewed_move)
                if progress is not None:
                    progress(record.ply, total, reviewed_move)
        except Exception:
            if created_new:
                self.games.delete(game_id)
            raise

        return ReviewResult(game_id=game_id, moves=tuple(reviewed))
