from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AISettings:
    provider: str = "ollama"
    model: str = ""
    endpoint: str = ""
    temperature: float = 0.2
    timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        provider = self.provider.strip().lower()
        if provider not in {"ollama", "openai", "gemini"}:
            raise ValueError("AI provider must be ollama, openai, or gemini")
        object.__setattr__(self, "provider", provider)
        if not 0.0 <= self.temperature <= 2.0:
            raise ValueError("AI temperature must be between 0 and 2")
        if self.timeout_seconds <= 0:
            raise ValueError("AI timeout must be positive")

    @property
    def display_name(self) -> str:
        return {"ollama": "Ollama", "openai": "OpenAI-compatible", "gemini": "Gemini"}[self.provider]
