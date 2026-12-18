from __future__ import annotations

import threading
from pathlib import Path

import chess
import chess.engine
import chess.variant
import pytest

from atomic_lab.domain.analysis import EngineVariation, PositionAnalysis
from atomic_lab.engine.uci import EngineSettings, UCIEngine
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    GameRepository,
    ImportRepository,
    MoveRepository,
    QuizRepository,
    puzzle_key_for,
)
from atomic_lab.training.service import TrainingService


def add_mistake(
    database: Database,
    *,
    ply: int = 1,
    category: str = "king_explosion_risk",
    eval_loss: int = 120,
) -> int:
    game_id = GameRepository(database).create("White", "Black", "*", chess.STARTING_FEN, "", "test")
    return MoveRepository(database).add(
        game_id=game_id,
        ply=ply,
        position_fen=chess.STARTING_FEN,
        move_uci="d2d4",
        san="d4",
        best_move="e2e4",
        eval_before=20,
        eval_after=20 - eval_loss,
        eval_loss=eval_loss,
        variations=[{"multipv": 1, "score_white_cp": 20, "pv": ["e2e4"]}],
        explanation="Engine explanation",
        classification="mistake" if eval_loss <= 175 else "blunder",
        category=category,
    )


def test_generate_mistake_quiz_from_stored_analysis() -> None:
    with Database(":memory:") as database:
        database.migrate()
        source_move_id = add_mistake(database)
        service = TrainingService(database)

        quizzes = service.generate("mistakes", count=1)
        quiz = QuizRepository(database).get(quizzes[0].id)

    assert quiz is not None
    assert quiz.mode == "mistakes"
    assert quiz.source_move_id == source_move_id
    assert quiz.position_fen == chess.STARTING_FEN
    assert quiz.best_move == "e2e4"
    assert quiz.played_move == "d2d4"


def test_generate_does_not_duplicate_existing_source_quiz() -> None:
    with Database(":memory:") as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)

        first = service.generate("mistakes", count=1)
        second = service.generate("mistakes", count=1)

    assert len(first) == 1
    assert second == []


def test_recurring_mode_prioritizes_repeated_category() -> None:
    with Database(":memory:") as database:
        database.migrate()
        add_mistake(database, ply=1, category="king_explosion_risk", eval_loss=110)
        add_mistake(database, ply=2, category="king_explosion_risk", eval_loss=210)
        add_mistake(database, ply=3, category="opening_development", eval_loss=190)
        service = TrainingService(database)

        quizzes = service.generate("recurring", count=1)

    assert len(quizzes) == 1
    assert quizzes[0].difficulty == "hard"


def test_correct_answer_is_recorded_with_full_score() -> None:
    with Database(":memory:") as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)
        quiz = service.generate("mistakes", count=1)[0]

        result = service.answer(quiz.id, "e2e4")
        history = QuizRepository(database).history()

    assert result.correct is True
    assert result.score == 100
    assert result.best_move == "e2e4"
    assert len(history) == 1
    assert history[0].quiz_id == quiz.id


def test_wrong_legal_answer_is_recorded_with_zero_score() -> None:
    with Database(":memory:") as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)
        quiz = service.generate("mistakes", count=1)[0]

        result = service.answer(quiz.id, "d2d4")

    assert result.correct is False
    assert result.score == 0


def test_illegal_answer_is_rejected_without_recording_attempt() -> None:
    with Database(":memory:") as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)
        quiz = service.generate("mistakes", count=1)[0]

        with pytest.raises(ValueError, match="Illegal"):
            service.answer(quiz.id, "e2e5")
        assert QuizRepository(database).history() == []


def test_training_statistics_track_accuracy_and_streak() -> None:
    with Database(":memory:") as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)
        quiz = service.generate("mistakes", count=1)[0]
        service.answer(quiz.id, "e2e4")
        service.answer(quiz.id, "d2d4")

        stats = service.statistics()

    assert stats.attempts == 2
    assert stats.correct == 1
    assert stats.accuracy == 50.0
    assert stats.best_streak == 1


def test_unknown_quiz_is_rejected() -> None:
    with Database(":memory:") as database:
        database.migrate()
        service = TrainingService(database)

        with pytest.raises(ValueError, match="Quiz"):
            service.answer(999, "e2e4")


def add_imported_position(database: Database) -> int:
    imports = ImportRepository(database)
    job_id = imports.create_job("local_pgn", "corpus.pgn")
    game_id = imports.add_game(
        job_id=job_id,
        source_kind="local_pgn",
        source_game_id=None,
        white="Alice",
        black="Bob",
        result="1-0",
        variant="Atomic",
        played_at=None,
        pgn_hash="corpus-hash",
    )
    assert game_id is not None
    assert imports.add_position(game_id, 1, chess.STARTING_FEN, "d2d4", "1-0")
    row = database.connection.execute("SELECT id FROM imported_positions").fetchone()
    return int(row[0])


class FakeCorpusEngine:
    def __init__(self) -> None:
        self.calls = 0

    def analyse(self, fen: str, settings: EngineSettings, cancel_event=None) -> PositionAnalysis:
        self.calls += 1
        return PositionAnalysis(
            fen=fen,
            depth=12,
            nodes=1_234,
            variations=(
                EngineVariation(
                    multipv=1,
                    score_white=chess.engine.PovScore(chess.engine.Cp(25), chess.WHITE),
                    pv=("e2e4", "e7e5"),
                ),
                EngineVariation(
                    multipv=2,
                    score_white=chess.engine.PovScore(chess.engine.Cp(-55), chess.WHITE),
                    pv=("d2d4", "d7d5"),
                ),
            ),
        )


def test_generate_lichess_quiz_analyzes_sample_and_links_source() -> None:
    with Database(":memory:") as database:
        database.migrate()
        position_id = add_imported_position(database)
        engine = FakeCorpusEngine()
        service = TrainingService(database)

        result = service.generate_lichess(engine, count=1, settings=EngineSettings())
        quiz = QuizRepository(database).get(result.quizzes[0].id)

    assert engine.calls == 1
    assert result.cancelled is False
    assert quiz is not None
    assert quiz.mode == "lichess"
    assert quiz.source_kind == "lichess"
    assert quiz.source_position_id == position_id
    assert quiz.position_fen == chess.STARTING_FEN
    assert quiz.best_move == "e2e4"
    assert quiz.played_move == "d2d4"
    assert quiz.difficulty == "medium"
    assert "Engine facts" in quiz.explanation
    assert "Best move: e2e4" in quiz.explanation
    assert "AI explanation was not generated" in quiz.explanation


def test_generate_lichess_respects_pre_cancellation() -> None:
    with Database(":memory:") as database:
        database.migrate()
        add_imported_position(database)
        engine = FakeCorpusEngine()
        cancel = threading.Event()
        cancel.set()

        result = TrainingService(database).generate_lichess(
            engine,
            count=1,
            settings=EngineSettings(),
            cancel_event=cancel,
        )

    assert result.quizzes == []
    assert result.cancelled is True
    assert engine.calls == 0


@pytest.mark.engine
@pytest.mark.skipif(
    not (Path(__file__).resolve().parents[2] / "assets" / "engine" / "fairy-stockfish-x86-64.exe").exists(),
    reason="Fairy-Stockfish binary is not installed",
)
def test_real_engine_generates_grounded_corpus_quiz() -> None:
    engine_path = Path(__file__).resolve().parents[2] / "assets" / "engine" / "fairy-stockfish-x86-64.exe"
    with Database(":memory:") as database:
        database.migrate()
        position_id = add_imported_position(database)
        with UCIEngine(engine_path) as engine:
            result = TrainingService(database).generate_lichess(
                engine,
                count=1,
                settings=EngineSettings(depth=8, movetime_ms=500, multipv=2),
            )
        quiz = QuizRepository(database).get(result.quizzes[0].id)

    assert quiz is not None
    assert quiz.source_position_id == position_id
    assert quiz.best_move in {move.uci() for move in chess.variant.AtomicBoard().legal_moves}
    assert "Fairy-Stockfish" in quiz.explanation
    assert "AI explanation was not generated" in quiz.explanation


def test_analyze_imported_player_games_identifies_mistakes_and_tracks_recurring(tmp_path: Path) -> None:
    import chess.pgn
    from atomic_lab.importing.pgn_importer import store_atomic_game

    class MistakeFindingEngine:
        def analyse(self, fen: str, settings: EngineSettings, cancel_event=None) -> PositionAnalysis:
            board = chess.variant.AtomicBoard(fen)
            legal = sorted(m.uci() for m in board.legal_moves)
            if fen == chess.STARTING_FEN:
                return PositionAnalysis(
                    fen=fen,
                    depth=10,
                    nodes=500,
                    variations=(
                        EngineVariation(
                            multipv=1,
                            score_white=chess.engine.PovScore(chess.engine.Cp(40), chess.WHITE),
                            pv=("e2e4",),
                        ),
                    ),
                )
            return PositionAnalysis(
                fen=fen,
                depth=10,
                nodes=500,
                variations=(
                    EngineVariation(
                        multipv=1,
                        score_white=chess.engine.PovScore(chess.engine.Cp(-180), chess.WHITE),
                        pv=(legal[0],),
                    ),
                ),
            )

    game = chess.pgn.Game()
    game.headers["White"] = "Alice"
    game.headers["Black"] = "Bob"
    game.headers["Result"] = "0-1"
    game.headers["Variant"] = "Atomic"
    node = game.add_variation(chess.Move.from_uci("d2d4"))
    node.add_variation(chess.Move.from_uci("e7e5"))

    with Database(tmp_path / "player_analysis.db") as database:
        database.migrate()
        imports = ImportRepository(database)
        job_id = imports.create_job("lichess_api", "lichess:Alice")
        stored, _ = store_atomic_game(game, imports, job_id=job_id, source_kind="lichess_api")
        assert stored is True

        service = TrainingService(database)
        result = service.analyze_imported_player_games(
            "alice",
            MistakeFindingEngine(),
            settings=EngineSettings(),
            count=5,
        )

        assert result.cancelled is False
        assert result.games_analyzed == 1
        assert result.mistakes_found >= 1
        assert len(result.quizzes) == 1
        quiz = result.quizzes[0]
        assert quiz.mode == "player_mistakes"
        assert quiz.player_color == "white"
        assert quiz.source_white == "Alice"
        assert quiz.source_black == "Bob"
        assert quiz.source_result == "0-1"
        assert quiz.best_move == "e2e4"
        assert quiz.played_move == "d2d4"

        # Recording a wrong answer updates recurring quiz weakness stats
        ans = service.answer(quiz.id, "d2d4")
        assert ans.correct is False
        weaknesses = service.recurring_quiz_weaknesses()
        assert len(weaknesses) == 1
        assert weaknesses[0].mistakes == 1
        assert weaknesses[0].accuracy == 0.0

        # Imported game is now marked analyzed so re-running does not duplicate
        assert imports.games_for_player("Alice", unanalyzed_only=True) == []


# --------------------------------------------------------------------------- #
# Phase 1 — grading follows the move's real quality, never a bare match
# --------------------------------------------------------------------------- #


def test_answer_accepts_a_good_move_that_is_not_the_engine_best() -> None:
    """A Good alternative must be graded correct even though it is not the top move."""
    with Database(":memory:") as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)
        quiz = service.generate("mistakes", count=1)[0]

        result = service.answer(quiz.id, "d2d4", classification="good")

    assert result.correct is True
    assert result.score == 100


def test_answer_rejects_only_negative_classifications() -> None:
    """Inaccuracy / mistake / blunder fail the puzzle regardless of the stored best move."""
    with Database(":memory:") as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)
        quiz = service.generate("mistakes", count=1)[0]

        results = {
            kind: service.answer(quiz.id, "d2d4", classification=kind)
            for kind in ("inaccuracy", "mistake", "blunder")
        }

    for kind, result in results.items():
        assert result.correct is False, kind
        assert result.score == 0, kind


def test_answer_without_classification_falls_back_to_exact_match() -> None:
    with Database(":memory:") as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)
        quiz = service.generate("mistakes", count=1)[0]

        assert service.answer(quiz.id, "e2e4").correct is True
        assert service.answer(quiz.id, "d2d4").correct is False


# --------------------------------------------------------------------------- #
# Phase 2 — persistent completed-quiz tracking
# --------------------------------------------------------------------------- #


def test_completed_quiz_is_excluded_and_survives_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "completed.db"

    with Database(db_path) as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)
        quiz = service.generate("mistakes", count=1)[0]
        puzzle_key = puzzle_key_for(quiz.position_fen, quiz.played_move)
        repo = QuizRepository(database)

        # Not yet solved: still offered, not counted as completed.
        assert repo.is_puzzle_completed(puzzle_key) is False
        assert [q.id for q in repo.quizzes_for_scope(pending_only=True)] == [quiz.id]

        service.mark_quiz_completed(quiz.id)

        assert repo.is_puzzle_completed(puzzle_key) is True
        assert repo.quizzes_for_scope(pending_only=True) == []
        assert [q.id for q in repo.completed_quizzes()] == [quiz.id]
        # A solved puzzle is never regenerated under a fresh temporary id.
        assert service.generate("mistakes", count=1) == []

    # Reopen the same database file (as a restarted app would): completion persists.
    with Database(db_path) as database:
        database.migrate()
        repo = QuizRepository(database)
        assert repo.is_puzzle_completed(puzzle_key) is True
        assert repo.quizzes_for_scope(pending_only=True) == []
        assert TrainingService(database).generate("mistakes", count=1) == []


def test_mark_completed_marks_every_puzzle_sibling() -> None:
    """The same puzzle reached via two source moves is marked solved in both rows."""
    with Database(":memory:") as database:
        database.migrate()
        move_a = add_mistake(database)
        move_b = add_mistake(database)
        repo = QuizRepository(database)
        quiz_a = repo.create(
            mode="mistakes",
            difficulty="easy",
            source_move_id=move_a,
            position_fen=chess.STARTING_FEN,
            best_move="e2e4",
            played_move="d2d4",
            explanation="x",
        )
        quiz_b = repo.create(
            mode="mistakes",
            difficulty="easy",
            source_move_id=move_b,
            position_fen=chess.STARTING_FEN,
            best_move="e2e4",
            played_move="d2d4",
            explanation="x",
        )

        repo.mark_completed(quiz_a)

        assert repo.get(quiz_a).completed_at is not None
        assert repo.get(quiz_b).completed_at is not None
        assert repo.quizzes_for_scope(pending_only=True) == []


def test_migration_backfills_completion_without_erasing_progress(tmp_path: Path) -> None:
    """Re-running migration v7 preserves a solved quiz (correct attempt) as completed."""
    db_path = tmp_path / "migrate.db"

    with Database(db_path) as database:
        database.migrate()
        add_mistake(database)
        service = TrainingService(database)
        quiz = service.generate("mistakes", count=1)[0]
        # Simulate a pre-v7 database: a correct attempt exists but completion was
        # never persisted, and the version is rolled back so v7 runs again.
        QuizRepository(database).record_attempt(quiz.id, "e2e4", True, 100, classification="best")
        database.connection.execute(
            "UPDATE quizzes SET completed_at = NULL, puzzle_key = NULL WHERE id = ?", (quiz.id,)
        )
        database.connection.execute("PRAGMA user_version = 6")
        database.connection.commit()

    with Database(db_path, _allow_unprotected_upgrade=True) as database:
        database.migrate()
        repo = QuizRepository(database)
        restored = repo.get(quiz.id)
        assert restored is not None
        assert restored.puzzle_key == puzzle_key_for(quiz.position_fen, quiz.played_move)
        assert restored.completed_at is not None
        assert repo.quizzes_for_scope(pending_only=True) == []
