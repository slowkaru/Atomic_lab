from __future__ import annotations

from typing import Protocol

try:
    import keyring
except ImportError:  # pragma: no cover - Windows packaging includes keyring
    keyring = None


SERVICE_NAME = "AtomicLab"


class CredentialBackend(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...

    def delete_password(self, service: str, username: str) -> None: ...


class CredentialStore:
    def __init__(self, backend: CredentialBackend | None = None) -> None:
        self.backend = backend if backend is not None else keyring

    @staticmethod
    def _name(provider: str) -> str:
        return f"{provider.strip().lower()}-api-key"

    def get(self, provider: str) -> str | None:
        if self.backend is None:
            return None
        value = self.backend.get_password(SERVICE_NAME, self._name(provider))
        return value or None

    def set(self, provider: str, api_key: str) -> None:
        if self.backend is None:
            raise RuntimeError("Windows Credential Manager is unavailable")
        api_key = api_key.strip()
        if not api_key:
            raise ValueError("API key cannot be empty")
        self.backend.set_password(SERVICE_NAME, self._name(provider), api_key)

    def delete(self, provider: str) -> None:
        if self.backend is None:
            return
        self.backend.delete_password(SERVICE_NAME, self._name(provider))
