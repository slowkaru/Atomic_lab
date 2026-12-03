from __future__ import annotations

import pytest

from atomic_lab.ai.config import AISettings
from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.ai.providers import (
    AIProviderError,
    GeminiClient,
    OllamaClient,
    OpenAICompatibleClient,
)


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
    def __init__(self, response: dict[str, object]) -> None:
        self.response = response
        self.calls: list[dict[str, object]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, object],
        timeout: float,
    ) -> dict[str, object]:
        self.calls.append({"url": url, "headers": headers, "payload": payload, "timeout": timeout})
        return self.response


def test_ollama_uses_native_chat_api_without_api_key() -> None:
    transport = FakeTransport({"message": {"content": "Ollama answer"}})
    client = OllamaClient(
        AISettings(provider="ollama", model="local-model", endpoint="http://localhost:11434/api/chat"),
        CredentialStore(FakeKeyring()),
        transport,
    )

    assert client.complete("system rules", "engine evidence") == "Ollama answer"
    call = transport.calls[0]
    assert call["url"] == "http://localhost:11434/api/chat"
    assert call["payload"] == {
        "model": "local-model",
        "messages": [
            {"role": "system", "content": "system rules"},
            {"role": "user", "content": "engine evidence"},
        ],
        "stream": False,
        "options": {"temperature": 0.2},
    }
    assert "Authorization" not in call["headers"]


def test_openai_compatible_uses_bearer_key_and_chat_completions() -> None:
    credentials = CredentialStore(FakeKeyring())
    credentials.set("openai", "openai-secret")
    transport = FakeTransport({"choices": [{"message": {"content": "OpenAI answer"}}]})
    client = OpenAICompatibleClient(
        AISettings(
            provider="openai",
            model="compatible-model",
            endpoint="https://example.test/v1/chat/completions",
        ),
        credentials,
        transport,
    )

    assert client.complete("system rules", "engine evidence") == "OpenAI answer"
    call = transport.calls[0]
    assert call["headers"]["Authorization"] == "Bearer openai-secret"
    assert call["payload"]["model"] == "compatible-model"
    assert call["payload"]["messages"][0] == {"role": "system", "content": "system rules"}
    assert call["payload"]["temperature"] == 0.2


def test_gemini_uses_header_key_and_generate_content_shape() -> None:
    credentials = CredentialStore(FakeKeyring())
    credentials.set("gemini", "gemini-secret")
    transport = FakeTransport(
        {"candidates": [{"content": {"parts": [{"text": "Gemini answer"}]}}]}
    )
    client = GeminiClient(
        AISettings(provider="gemini", model="gemini-test", endpoint="https://example.test/generateContent"),
        credentials,
        transport,
    )

    assert client.complete("system rules", "engine evidence") == "Gemini answer"
    call = transport.calls[0]
    assert call["headers"]["x-goog-api-key"] == "gemini-secret"
    assert call["payload"]["systemInstruction"]["parts"][0]["text"] == "system rules"
    assert call["payload"]["contents"][0]["parts"][0]["text"] == "engine evidence"
    assert call["payload"]["generationConfig"]["temperature"] == 0.2


def test_missing_required_key_raises_clear_error() -> None:
    client = OpenAICompatibleClient(
        AISettings(provider="openai", model="model"),
        CredentialStore(FakeKeyring()),
        FakeTransport({}),
    )

    with pytest.raises(AIProviderError, match="API key"):
        client.complete("system", "user")


@pytest.mark.parametrize(
    ("client_type", "settings", "response"),
    [
        (OllamaClient, AISettings(provider="ollama", model="m"), {}),
        (
            OpenAICompatibleClient,
            AISettings(provider="openai", model="m"),
            {"choices": []},
        ),
        (GeminiClient, AISettings(provider="gemini", model="m"), {"candidates": []}),
    ],
)
def test_malformed_provider_response_raises_provider_error(client_type, settings, response) -> None:
    credentials = CredentialStore(FakeKeyring())
    credentials.set("openai", "key")
    credentials.set("gemini", "key")
    client = client_type(settings, credentials, FakeTransport(response))

    with pytest.raises(AIProviderError):
        client.complete("system", "user")
