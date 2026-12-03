from __future__ import annotations

import json

import chess
import chess.engine
import pytest

from atomic_lab.ai.coach import Coach, build_prompts, evidence_for_assessment
from atomic_lab.ai.config import AISettings
from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.ai.providers import AIProviderError
from atomic_lab.domain.analysis import EngineVariation, MoveAssessment, PositionAnalysis
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import ExplanationCache


class FakeKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


class FakeTransport:
    def __init__(self, response: dict[str, object] | None = None) -> None:
        self.response = response or {}
        self.calls: list[dict[str, object]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, object],
        timeout: float,
    ) -> dict[str, object]:
        self.calls.append(
            {"url": url, "headers": headers, "payload": payload, "timeout": timeout}
        )
        return self.response


def assessment() -> MoveAssessment:
    before = PositionAnalysis(
        fen="rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        depth=12,
        nodes=5000,
        variations=(
            EngineVariation(
                multipv=1,
                score_white=chess.engine.PovScore(chess.engine.Cp(24), chess.WHITE),
                pv=("e2e4", "e7e5", "g1f3"),
            ),
            EngineVariation(
                multipv=2,
                score_white=chess.engine.PovScore(chess.engine.Cp(12), chess.WHITE),
                pv=("d2d4", "d7d5"),
            ),
        ),
    )
    after = PositionAnalysis(
        fen="rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
        depth=11,
        nodes=4500,
        variations=(
            EngineVariation(
                multipv=1,
                score_white=chess.engine.PovScore(chess.engine.Cp(-12), chess.WHITE),
                pv=("e7e5",),
            ),
        ),
    )
    return MoveAssessment(
        before=before,
        after=after,
        played_move="d2d4",
        best_move="e2e4",
        mover=chess.WHITE,
        eval_before_mover=24,
        eval_after_mover=-12,
        eval_loss=36,
        classification="inaccuracy",
    )


def test_credentials_use_windows_keyring_namespace() -> None:
    backend = FakeKeyring()
    store = CredentialStore(backend)

    assert store.get("gemini") is None
    store.set("gemini", "secret-value")
    assert store.get("gemini") == "secret-value"
    assert ("AtomicLab", "gemini-api-key") in backend.values
    store.delete("gemini")
    assert store.get("gemini") is None


def test_prompt_contains_only_engine_evidence_and_grounding_rules() -> None:
    system_prompt, user_prompt = build_prompts(assessment(), "opening")

    assert "Atomic Chess" in system_prompt
    assert "Do not invent" in system_prompt
    assert "engine" in system_prompt.lower()
    evidence = json.loads(user_prompt)
    assert evidence["variant"] == "atomic"
    assert evidence["played_move"] == "d2d4"
    assert evidence["engine_best_move"] == "e2e4"
    assert evidence["evaluation_loss_cp"] == 36
    assert evidence["variations"][0]["pv"] == ["e2e4", "e7e5", "g1f3"]
    assert "secret" not in user_prompt


def test_coach_without_provider_returns_factual_offline_summary() -> None:
    with Database(":memory:") as database:
        database.migrate()
        coach = Coach(AISettings(provider="ollama", model=""), CredentialStore(FakeKeyring()), ExplanationCache(database))

        result = coach.explain(assessment())

    assert result.source == "offline"
    assert result.provider is None
    assert "AI explanation was not generated" in result.text
    assert "e2e4" in result.text


def test_coach_uses_provider_and_caches_grounded_explanation() -> None:
    transport = FakeTransport({"message": {"content": "Engine evidence supports this explanation."}})
    credentials = CredentialStore(FakeKeyring())
    settings = AISettings(
        provider="ollama",
        model="test-model",
        endpoint="http://localhost:11434/api/chat",
    )
    with Database(":memory:") as database:
        database.migrate()
        coach = Coach(settings, credentials, ExplanationCache(database), transport)

        first = coach.explain(assessment())
        second = coach.explain(assessment())

    assert first.source == "ai"
    assert first.text == "Engine evidence supports this explanation."
    assert second.source == "ai"
    assert len(transport.calls) == 1
    assert transport.calls[0]["payload"]["stream"] is False
    assert "Do not invent" in transport.calls[0]["payload"]["messages"][0]["content"]


def test_coach_provider_failure_falls_back_without_claiming_ai() -> None:
    class FailingTransport:
        def post_json(self, *args: object, **kwargs: object) -> dict[str, object]:
            raise AIProviderError("provider unavailable")

    with Database(":memory:") as database:
        database.migrate()
        coach = Coach(
            AISettings(provider="ollama", model="test-model"),
            CredentialStore(FakeKeyring()),
            ExplanationCache(database),
            FailingTransport(),
        )

        result = coach.explain(assessment())

    assert result.source == "offline_fallback"
    assert "AI explanation was not generated" in result.text
    assert "provider unavailable" in result.text


def test_evidence_serializes_scores_from_white_perspective() -> None:
    evidence = evidence_for_assessment(assessment())

    assert evidence["evaluation_before_white_cp"] == 24
    assert evidence["evaluation_after_white_cp"] == -12
    assert evidence["variations"][0]["score_white_cp"] == 24
    assert evidence["variations"][1]["score_white_cp"] == 12
    assert evidence["engine_depth"] == 12
