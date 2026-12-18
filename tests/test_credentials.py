from __future__ import annotations

from pathlib import Path

import pytest
from credential_doubles import InMemoryCredentialBackend, memory_credential_store

from openwopan.storage import local_store as local_store_module
from openwopan.storage.credentials import CredentialStore
from openwopan.storage.local_store import LocalStore


def test_credential_store_round_trips_through_local_store(tmp_path: Path) -> None:
    store = CredentialStore(
        service_name="test-openwopan",
        store=LocalStore(
            db_path=tmp_path / "local_store.sqlite3",
            machine_id="test-machine",
        ),
    )

    store.save_session_cookie("user-1", "cookie-header")
    store.save_last_account_id("user-1")

    assert store.get_last_account_id() == "user-1"
    assert store.get_session_cookie("user-1") == "cookie-header"

    store.delete_session_cookie("user-1")
    store.delete_last_account_id()

    assert store.get_last_account_id() is None
    assert store.get_session_cookie("user-1") is None


def test_credential_store_rejects_empty_account_id() -> None:
    store = memory_credential_store(service_name="test-openwopan")

    with pytest.raises(ValueError, match="account_id must not be empty"):
        store.save_session_cookie("", "cookie")
    with pytest.raises(ValueError, match="account_id must not be empty"):
        store.get_session_cookie("")
    with pytest.raises(ValueError, match="account_id must not be empty"):
        store.delete_session_cookie("")
    with pytest.raises(ValueError, match="account_id must not be empty"):
        store.save_last_account_id("")


def test_credential_store_delegates_service_and_logical_keys() -> None:
    backend = InMemoryCredentialBackend()
    store = CredentialStore(service_name="svc-a", store=backend)

    store.save_session_cookie("user-1", "cookie-header")
    store.save_last_account_id("user-1")

    assert backend.values == {
        ("svc-a", "wopan-session:user-1"): "cookie-header",
        ("svc-a", "wopan-session:last-account-id"): "user-1",
    }
    other_service = CredentialStore(service_name="svc-b", store=backend)
    assert other_service.get_session_cookie("user-1") is None

    store.delete_session_cookie("user-1")
    store.delete_last_account_id()

    assert backend.values == {}


def test_credential_store_treats_blank_stored_account_id_as_missing() -> None:
    backend = InMemoryCredentialBackend()
    backend.values[("openwopan", "wopan-session:last-account-id")] = ""
    store = CredentialStore(store=backend)

    assert store.get_last_account_id() is None


def test_default_credential_store_uses_local_store_without_io(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    default_path = tmp_path / "data" / "local_store.sqlite3"

    def fail_resolve() -> str:
        raise AssertionError("credential store construction must not resolve the machine id")

    monkeypatch.setattr(local_store_module, "default_store_path", lambda: default_path)
    monkeypatch.setattr(local_store_module, "resolve_machine_id", fail_resolve)

    store = CredentialStore()

    assert isinstance(store._store, LocalStore)
    assert not default_path.exists()
    assert not default_path.parent.exists()
