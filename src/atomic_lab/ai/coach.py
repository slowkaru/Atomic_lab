from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from atomic_lab.ai.config import AISettings
from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.ai.providers import AIProviderError, Transport, build_client
from atomic_lab.domain.analysis import MoveAssessment, factual_summary
from atomic_lab.domain.rules import score_to_white
from atomic_lab.storage.repositories import ExplanationCache


SYSTEM_PROMPT = """You are an Atomic Chess coach. Explain the supplied Fairy-Stockfish evidence in clear, concise language.
Use only the provided JSON evidence. Do not invent moves, variations, evaluations, tactical claims, or engine output.
Distinguish verified engine conclusions from human-friendly interpretation. If the evidence is insufficient, say so.
Atomic Chess rules apply: captures explode adjacent non-pawn pieces, adjacent pawns survive, and kings may be adjacent.
Return a short coaching explanation, not a new analysis."""


@dataclass(frozen=True)
class CoachExplanation:
    text: str
    source: str
    provider: str | None = None
    model: str | None = None
    error: str | None = None


def evidence_for_assessment(
    assessment: MoveAssessment,
    category: str | None = None,
) -> dict[str, object]:
    return {
        "variant": "atomic",
        "position_fen": assessment.before.fen,
        "played_move": assessment.played_move,
        "engine_best_move": assessment.best_move,
        "mover": "white" if assessment.mover else "black",
        "classification": assessment.classification,
        "mistake_category": category,
        "evaluation_before_white_cp": (
            score_to_white(assessment.before.best_variation.score_white)
            if assessment.before.variations
            else 0
        ),
        "evaluation_after_white_cp": (
            score_to_white(assessment.after.best_variation.score_white)
            if assessment.after.variations
            else 0
        ),
        "evaluation_before_mover_cp": assessment.eval_before_mover,
        "evaluation_after_mover_cp": assessment.eval_after_mover,
        "evaluation_loss_cp": assessment.eval_loss,
        "engine_depth": assessment.before.depth,
        "engine_nodes": assessment.before.nodes,
        "variations": [
            {
                "multipv": line.multipv,
                "score_white_cp": score_to_white(line.score_white),
                "pv": list(line.pv),
            }
            for line in assessment.before.variations
        ],
    }


def build_prompts(
    assessment: MoveAssessment,
    category: str | None = None,
) -> tuple[str, str]:
    evidence = json.dumps(evidence_for_assessment(assessment, category), sort_keys=True)
    return SYSTEM_PROMPT, evidence


class Coach:
    def __init__(
        self,
        settings: AISettings,
        credentials: CredentialStore,
        cache: ExplanationCache,
        transport: Transport | None = None,
    ) -> None:
        self.settings = settings
        self.credentials = credentials
        self.cache = cache
        self.transport = transport

    def _cache_key(self, assessment: MoveAssessment, category: str | None) -> str:
        evidence = evidence_for_assessment(assessment, category)
        identity = {
            "provider": self.settings.provider,
            "model": self.settings.model,
            "endpoint": self.settings.endpoint,
            "temperature": self.settings.temperature,
            "evidence": evidence,
        }
        encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _configured(self) -> bool:
        if not self.settings.model.strip():
            return False
        if self.settings.provider == "ollama":
            return True
        return bool(self.credentials.get(self.settings.provider))

    def explain(self, assessment: MoveAssessment, category: str | None = None) -> CoachExplanation:
        cache_key = self._cache_key(assessment, category)
        cached = self.cache.get(cache_key)
        if cached is not None:
            return CoachExplanation(
                text=cached,
                source="ai",
                provider=self.settings.provider,
                model=self.settings.model,
            )
        if not self._configured():
            return CoachExplanation(text=factual_summary(assessment), source="offline")
        system_prompt, user_prompt = build_prompts(assessment, category)
        try:
            client = build_client(self.settings, self.credentials, self.transport)
            text = client.complete(system_prompt, user_prompt)
        except AIProviderError as exc:
            return CoachExplanation(
                text=f"{factual_summary(assessment)}\nAI provider unavailable: {exc}",
                source="offline_fallback",
                error=str(exc),
            )
        self.cache.set(cache_key, self.settings.provider, self.settings.model, text)
        return CoachExplanation(
            text=text,
            source="ai",
            provider=self.settings.provider,
            model=self.settings.model,
        )
