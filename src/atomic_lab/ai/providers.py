from __future__ import annotations

from typing import Protocol
from urllib.parse import quote

import requests

from atomic_lab.ai.config import AISettings
from atomic_lab.ai.credentials import CredentialStore


class AIProviderError(RuntimeError):
    pass


class Transport(Protocol):
    def post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, object],
        timeout: float,
    ) -> dict[str, object]: ...


class RequestsTransport:
    def post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, object],
        timeout: float,
    ) -> dict[str, object]:
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
            response.raise_for_status()
            data = response.json()
        except requests.RequestException:
            raise AIProviderError("AI provider request failed") from None
        except ValueError:
            raise AIProviderError("AI provider returned invalid JSON") from None
        if not isinstance(data, dict):
            raise AIProviderError("AI provider returned an invalid response")
        return data


class BaseClient:
    def __init__(
        self,
        settings: AISettings,
        credentials: CredentialStore,
        transport: Transport | None = None,
    ) -> None:
        self.settings = settings
        self.credentials = credentials
        self.transport = transport if transport is not None else RequestsTransport()

    def _post(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, object],
    ) -> dict[str, object]:
        try:
            return self.transport.post_json(
                url,
                headers=headers,
                payload=payload,
                timeout=self.settings.timeout_seconds,
            )
        except AIProviderError:
            raise
        except Exception:
            raise AIProviderError("AI provider request failed") from None

    @staticmethod
    def _text(value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise AIProviderError("AI provider returned an empty explanation")
        return value.strip()


class OllamaClient(BaseClient):
    def complete(self, system_prompt: str, user_prompt: str) -> str:
        url = self.settings.endpoint or "http://localhost:11434/api/chat"
        payload = {
            "model": self.settings.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "options": {"temperature": self.settings.temperature},
        }
        data = self._post(url, {"Content-Type": "application/json"}, payload)
        message = data.get("message")
        if not isinstance(message, dict):
            raise AIProviderError("Ollama returned an invalid response")
        return self._text(message.get("content"))


class OpenAICompatibleClient(BaseClient):
    def complete(self, system_prompt: str, user_prompt: str) -> str:
        api_key = self.credentials.get("openai")
        if not api_key:
            raise AIProviderError("OpenAI-compatible API key is not configured")
        url = self.settings.endpoint or "https://api.openai.com/v1/chat/completions"
        payload = {
            "model": self.settings.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": self.settings.temperature,
            "stream": False,
        }
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        data = self._post(url, headers, payload)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AIProviderError("OpenAI-compatible provider returned an invalid response")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise AIProviderError("OpenAI-compatible provider returned an invalid response")
        return self._text(message.get("content"))


class GeminiClient(BaseClient):
    def complete(self, system_prompt: str, user_prompt: str) -> str:
        api_key = self.credentials.get("gemini")
        if not api_key:
            raise AIProviderError("Gemini API key is not configured")
        url = self.settings.endpoint or (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{quote(self.settings.model, safe='')}:generateContent"
        )
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": self.settings.temperature},
        }
        data = self._post(url, {"Content-Type": "application/json", "x-goog-api-key": api_key}, payload)
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            raise AIProviderError("Gemini returned an invalid response")
        content = candidates[0].get("content")
        if not isinstance(content, dict):
            raise AIProviderError("Gemini returned an invalid response")
        parts = content.get("parts")
        if not isinstance(parts, list):
            raise AIProviderError("Gemini returned an invalid response")
        text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
        return self._text(text)


def build_client(
    settings: AISettings,
    credentials: CredentialStore,
    transport: Transport | None = None,
) -> BaseClient:
    clients = {
        "ollama": OllamaClient,
        "openai": OpenAICompatibleClient,
        "gemini": GeminiClient,
    }
    return clients[settings.provider](settings, credentials, transport)
