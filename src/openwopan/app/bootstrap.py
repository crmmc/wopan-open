from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from openwopan.app.file_browser import FileBrowserService, build_file_browser_service
from openwopan.app.socket_registry import SocketRegistry, build_registered_http_client
from openwopan.auth.web_login import ValidatedLoginUser, WebLoginCoordinator
from openwopan.storage.credentials import CredentialStore
from openwopan.storage.settings import AppSettings
from openwopan.storage.transfer_records import TransferRecordStore
from openwopan.wopan.client import ORIGIN, REFERER, WopanClient


class _WopanSessionValidator:
    """Adapter from protocol-layer validation to auth-layer user summary."""

    def __init__(self, cookie_header: str, registry: SocketRegistry | None = None) -> None:
        if registry is None:
            self._client = WopanClient(cookie_header)
            return
        http_client = build_registered_http_client(
            registry,
            headers={"Origin": ORIGIN, "Referer": REFERER},
            follow_redirects=True,
            timeout=30.0,
        )
        self._client = WopanClient(cookie_header, http_client=http_client)

    def validate_session(self, token: str) -> ValidatedLoginUser:
        user = self._client.validate_session(token)
        return ValidatedLoginUser(
            account_id=user.account_id,
            display_name=user.display_name,
        )


@dataclass(frozen=True, slots=True)
class AppDependencies:
    """Application-level dependency container."""

    credential_store: CredentialStore
    web_login_coordinator: WebLoginCoordinator
    file_browser_factory: Callable[[str, AppSettings | None, str], FileBrowserService]
    settings: AppSettings = AppSettings()
    # Constructing the store performs no I/O; the database opens when the main
    # window builds its history adapter.
    transfer_record_store: TransferRecordStore = field(default_factory=TransferRecordStore)
    # Shared by every session-validation client so a closing app can shut the
    # sockets down and wake a worker blocked in ``validate_session``.
    session_socket_registry: SocketRegistry | None = None


def build_dependencies() -> AppDependencies:
    """Build the minimal dependency graph for application startup."""
    credential_store = CredentialStore()
    registry = SocketRegistry()
    return AppDependencies(
        credential_store=credential_store,
        web_login_coordinator=WebLoginCoordinator(
            credential_store,
            lambda cookie_header: _WopanSessionValidator(cookie_header, registry),
        ),
        file_browser_factory=build_file_browser_service,
        session_socket_registry=registry,
    )
