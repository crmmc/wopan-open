from __future__ import annotations

from typing import Protocol

from openwopan.storage.local_store import LocalStore


class CredentialStoreBackend(Protocol):
    """Storage backend contract used by :class:`CredentialStore`."""

    def get_credential(self, service: str, name: str) -> str | None:
        """Return the stored value, or ``None`` when it is missing or unreadable."""

    def set_credential(self, service: str, name: str, value: str) -> None:
        """Persist ``value`` under the given service and logical name."""

    def delete_credential(self, service: str, name: str) -> None:
        """Delete the stored value; deleting a missing entry is a no-op."""


class CredentialStore:
    """Thin facade over the encrypted local credential store."""

    def __init__(
        self,
        service_name: str = "openwopan",
        *,
        store: CredentialStoreBackend | None = None,
    ) -> None:
        self._service_name = service_name
        self._store: CredentialStoreBackend = LocalStore() if store is None else store

    def save_session_cookie(self, account_id: str, cookie_header: str) -> None:
        """Persist a user session cookie header in the local credential store."""
        self._store.set_credential(
            self._service_name, self._session_key(account_id), cookie_header
        )

    def get_session_cookie(self, account_id: str) -> str | None:
        """Read a user session cookie header from the local credential store."""
        return self._store.get_credential(self._service_name, self._session_key(account_id))

    def delete_session_cookie(self, account_id: str) -> None:
        """Delete a user session cookie header from the local credential store."""
        self._store.delete_credential(self._service_name, self._session_key(account_id))

    def save_last_account_id(self, account_id: str) -> None:
        """Persist the account id used for startup session restore."""
        if not account_id:
            raise ValueError("account_id must not be empty")
        self._store.set_credential(self._service_name, self._last_account_key(), account_id)

    def get_last_account_id(self) -> str | None:
        """Return the account id used for startup session restore."""
        account_id = self._store.get_credential(self._service_name, self._last_account_key())
        if not account_id:
            return None
        return account_id

    def delete_last_account_id(self) -> None:
        """Delete the account id used for startup session restore."""
        self._store.delete_credential(self._service_name, self._last_account_key())

    @staticmethod
    def _session_key(account_id: str) -> str:
        if not account_id:
            raise ValueError("account_id must not be empty")
        return f"wopan-session:{account_id}"

    @staticmethod
    def _last_account_key() -> str:
        return "wopan-session:last-account-id"
