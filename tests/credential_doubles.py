"""In-memory credential backend double for orchestration-only tests."""

from __future__ import annotations

from openwopan.storage.credentials import CredentialStore


class InMemoryCredentialBackend:
    """Dictionary-backed credential backend with no filesystem or OS access."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_credential(self, service: str, name: str) -> str | None:
        return self.values.get((service, name))

    def set_credential(self, service: str, name: str, value: str) -> None:
        self.values[(service, name)] = value

    def delete_credential(self, service: str, name: str) -> None:
        self.values.pop((service, name), None)


def memory_credential_store(service_name: str = "openwopan") -> CredentialStore:
    """Return a CredentialStore backed by a fresh in-memory dictionary."""
    return CredentialStore(service_name=service_name, store=InMemoryCredentialBackend())
