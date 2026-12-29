from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from credential_doubles import InMemoryCredentialBackend, memory_credential_store
from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtCore import QThread as RealQThread
from PySide6.QtWidgets import QApplication

from openwopan.app import controller as controller_module
from openwopan.app.bootstrap import AppDependencies
from openwopan.app.controller import ApplicationController, ControllerOperationWorker
from openwopan.auth.session import AuthSession
from openwopan.auth.web_login import (
    RestoredWebLogin,
    ValidatedLoginUser,
    WebLoginCoordinator,
    WebLoginResult,
    WebLoginTokenError,
)
from openwopan.storage.credentials import CredentialStore
from openwopan.storage.local_store import LocalStore
from openwopan.storage.settings import AppSettings
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import TOKEN_COOKIE_NAME
from openwopan.wopan.models import (
    WopanCloudUsage,
    WopanItem,
    WopanItemKind,
    WopanRecycleItem,
)


@pytest.fixture(autouse=True)
def _sync_controller_main_window(sync_threads: None) -> None:
    """Keep controller tests synchronous while directory refresh is worker-backed."""


class FakeSignal:
    def __init__(self) -> None:
        self.slots: list[Any] = []

    def connect(self, slot: Any) -> object:
        self.slots.append(slot)
        return object()

    def emit(self, value: str) -> None:
        for slot in self.slots:
            slot(value)


class FakeFinishedSignal:
    def __init__(self) -> None:
        self.slots: list[Any] = []

    def connect(self, slot: Any) -> object:
        self.slots.append(slot)
        return object()

    def emit(self, value: int) -> None:
        for slot in self.slots:
            slot(value)


class FakeLoginWindow:
    def __init__(self) -> None:
        self.cookie_header_captured = FakeSignal()
        self.finished = FakeFinishedSignal()
        self.errors: list[str] = []
        self.shown = False
        self.closed = False
        self.raised = False
        self.activated = False
        self.capture_resets = 0

    def show_error(self, message: str) -> None:
        self.errors.append(message)

    def clear_error(self) -> None:
        self.errors.append("")

    def reset_capture(self) -> None:
        self.capture_resets += 1

    def show(self) -> None:
        self.shown = True

    def close(self) -> bool:
        self.closed = True
        self.finished.emit(0)
        return True

    def raise_(self) -> None:
        self.raised = True

    def activateWindow(self) -> None:
        self.activated = True


class FakeLoginCoordinator:
    def __init__(
        self,
        fail: bool = False,
        restored_login: RestoredWebLogin | Exception | None = None,
        fail_persist: bool = False,
    ) -> None:
        self.fail = fail
        self.fail_persist = fail_persist
        self.restored_login = restored_login
        self.cookie_headers: list[str] = []
        self.persisted_cookie_headers: list[str] = []
        self.restore_called = False

    def validate(self, login_result: Any) -> AuthSession:
        self.cookie_headers.append(login_result.cookie_header)
        if self.fail:
            raise RuntimeError("invalid login")
        return AuthSession(account_id="user-1", display_name="User One")

    def persist(self, session: AuthSession, login_result: Any) -> None:
        self.persisted_cookie_headers.append(login_result.cookie_header)
        if self.fail_persist:
            raise RuntimeError("credential store unavailable")

    def restore_last_session(self) -> RestoredWebLogin | None:
        self.restore_called = True
        if isinstance(self.restored_login, Exception):
            raise self.restored_login
        return self.restored_login


class FakeFileBrowser:
    def list_directory(self, parent_id: str = "0") -> list[WopanItem]:
        return [WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)]

    def get_cloud_usage(self, account_id: str) -> WopanCloudUsage:
        return WopanCloudUsage(used_bytes=1024, total_bytes=2048)

    def list_recycle_items(self) -> list[WopanRecycleItem]:
        return []

    def restore_recycle_items(self, delete_nos: Sequence[str]) -> None:
        pass

    def purge_recycle_items(self, delete_nos: Sequence[str]) -> None:
        pass

    def empty_recycle_bin(self) -> None:
        pass


@dataclass
class ControllerHarness:
    controller: ApplicationController
    main_window: MainWindow
    login_window: FakeLoginWindow
    coordinator: FakeLoginCoordinator
    quit_calls: list[str]


def _build_harness(
    fail_login: bool = False,
    restored_login: RestoredWebLogin | Exception | None = None,
    settings: AppSettings | None = None,
    fail_persist: bool = False,
    credential_store: CredentialStore | None = None,
) -> ControllerHarness:
    login_window = FakeLoginWindow()
    coordinator = FakeLoginCoordinator(
        fail=fail_login, restored_login=restored_login, fail_persist=fail_persist
    )
    quit_calls: list[str] = []
    app_settings = settings or AppSettings()
    store = memory_credential_store() if credential_store is None else credential_store
    dependencies = AppDependencies(
        credential_store=store,
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=app_settings,
    )
    main_window = MainWindow()
    controller = ApplicationController(
        dependencies,
        main_window,
        lambda: login_window,  # type: ignore[arg-type]
        lambda: quit_calls.append("quit"),
    )
    return ControllerHarness(controller, main_window, login_window, coordinator, quit_calls)


def _wait_until(
    qapp: QApplication, predicate: Callable[[], bool], timeout: float = 5.0
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return predicate()


def test_controller_prompts_login_window(qapp: object) -> None:
    harness = _build_harness()

    harness.controller.prompt_login("登录已过期，请重新登录")

    assert harness.main_window.isVisible() is False
    assert harness.login_window.shown is True
    assert harness.login_window.raised is True
    assert harness.login_window.activated is True
    assert harness.login_window.errors[-1] == "登录已过期，请重新登录"


def test_controller_completes_login_and_attaches_file_browser(qapp: object) -> None:
    harness = _build_harness()
    token = "12345678-1234-1234-1234-123456789abc"

    harness.controller.prompt_login()
    harness.login_window.cookie_header_captured.emit(f"WoCloud-Web-Token=%22{token}%22")

    assert harness.coordinator.cookie_headers == [f"WoCloud-Web-Token=%22{token}%22"]
    assert harness.coordinator.persisted_cookie_headers == [
        f"WoCloud-Web-Token=%22{token}%22"
    ]
    assert harness.main_window.isVisible() is True
    assert harness.main_window.displayed_items()[0].name == "Folder"
    assert harness.login_window.closed is True
    assert harness.quit_calls == []


def test_controller_keeps_login_window_open_on_failure(qapp: object) -> None:
    harness = _build_harness(fail_login=True)
    token = "12345678-1234-1234-1234-123456789abc"

    harness.controller.prompt_login()
    harness.login_window.cookie_header_captured.emit(f"WoCloud-Web-Token=%22{token}%22")

    assert harness.main_window.displayed_items() == ()
    assert harness.login_window.closed is False
    assert harness.login_window.errors[-1] == "登录失败，请重试"


def test_controller_handles_invalid_cookie_without_sensitive_error(qapp: object) -> None:
    harness = _build_harness()

    harness.controller.prompt_login()
    harness.login_window.cookie_header_captured.emit("foo=bar")

    assert harness.coordinator.cookie_headers == []
    assert harness.login_window.errors[-1] == "登录失败，请重试"


def test_controller_restores_persisted_session_and_shows_main_window(qapp: object) -> None:
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    restored_login = RestoredWebLogin(
        session=AuthSession(account_id="user-1", display_name="User One"),
        cookie_header=cookie_header,
    )
    harness = _build_harness(restored_login=restored_login)

    harness.controller.start()

    assert harness.coordinator.restore_called is True
    assert harness.login_window.shown is False
    assert harness.main_window.isVisible() is True
    assert harness.main_window.displayed_items()[0].name == "Folder"
    assert harness.main_window.auth_session() == restored_login.session


class _RecordingFactory:
    """File browser factory recording the authenticated account it receives."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object, str]] = []

    def __call__(self, cookie_header: str, settings: object, account_id: str) -> FakeFileBrowser:
        self.calls.append((cookie_header, settings, account_id))
        return FakeFileBrowser()


def test_controller_passes_session_account_to_file_browser_factory_on_restore(
    qapp: object,
) -> None:
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    restored_login = RestoredWebLogin(
        session=AuthSession(account_id="user-1", display_name="User One"),
        cookie_header=cookie_header,
    )
    factory = _RecordingFactory()
    coordinator = FakeLoginCoordinator(restored_login=restored_login)
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=factory,  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    main_window = MainWindow()
    controller = ApplicationController(
        dependencies,
        main_window,
        lambda: FakeLoginWindow(),  # type: ignore[arg-type]
        lambda: None,
    )

    controller.start()

    assert factory.calls == [(cookie_header, dependencies.settings, "user-1")]
    assert main_window.isVisible() is True


def test_controller_passes_validated_account_to_file_browser_factory_on_login(
    qapp: object,
) -> None:
    factory = _RecordingFactory()
    coordinator = FakeLoginCoordinator()
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=factory,  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    main_window = MainWindow()
    controller = ApplicationController(
        dependencies,
        main_window,
        lambda: FakeLoginWindow(),  # type: ignore[arg-type]
        lambda: None,
    )
    token = "12345678-1234-1234-1234-123456789abc"
    cookie_header = f"WoCloud-Web-Token=%22{token}%22"

    controller.complete_login(cookie_header)

    assert factory.calls == [(cookie_header, dependencies.settings, "user-1")]
    assert main_window.displayed_items()[0].name == "Folder"


def test_controller_skips_restore_when_stay_logged_in_disabled(qapp: object) -> None:
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    restored_login = RestoredWebLogin(
        session=AuthSession(account_id="user-1", display_name="User One"),
        cookie_header=cookie_header,
    )
    harness = _build_harness(
        restored_login=restored_login,
        settings=AppSettings(stay_logged_in=False),
    )

    harness.controller.start()

    assert harness.coordinator.restore_called is False
    assert harness.login_window.shown is True
    assert harness.main_window.isVisible() is False


def test_controller_prompts_login_when_restore_is_unavailable(qapp: object) -> None:
    harness = _build_harness(restored_login=None)

    harness.controller.start()

    assert harness.coordinator.restore_called is True
    assert harness.login_window.shown is True
    assert harness.main_window.isVisible() is False


def test_controller_quits_when_login_window_closes_before_login(qapp: object) -> None:
    harness = _build_harness()

    harness.controller.prompt_login()
    harness.login_window.finished.emit(0)

    assert harness.quit_calls == []
    QApplication.processEvents()
    assert harness.quit_calls == ["quit"]


def test_controller_logout_clears_session_and_prompts_login(qapp: object) -> None:
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    restored_login = RestoredWebLogin(
        session=AuthSession(account_id="user-1", display_name="User One"),
        cookie_header=cookie_header,
    )
    harness = _build_harness(restored_login=restored_login)

    harness.controller.start()
    harness.controller.logout()

    assert harness.main_window.auth_session() is None
    assert harness.main_window.isVisible() is False
    assert harness.login_window.shown is True


def test_controller_prompts_login_when_restore_raises(qapp: object) -> None:
    harness = _build_harness(restored_login=RuntimeError("corrupt credentials"))

    harness.controller.start()

    assert harness.login_window.shown is True
    assert harness.login_window.errors[-1] == "登录已过期，请重新登录"
    assert harness.main_window.isVisible() is False


def test_controller_prompts_login_when_file_browser_factory_fails(qapp: object) -> None:
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    restored_login = RestoredWebLogin(
        session=AuthSession(account_id="user-1"),
        cookie_header=cookie_header,
    )
    login_window = FakeLoginWindow()
    coordinator = FakeLoginCoordinator(restored_login=restored_login)
    quit_calls: list[str] = []
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=_FailingFactory(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    from openwopan.ui.main_window import MainWindow as _Window

    main_window = _Window()
    controller = ApplicationController(
        dependencies,
        main_window,
        lambda: login_window,  # type: ignore[arg-type]
        lambda: quit_calls.append("quit"),
    )

    controller.start()

    assert login_window.shown is True
    assert login_window.errors[-1] == "登录已过期，请重新登录"
    assert main_window.isVisible() is False


class _FailingFactory:
    def __call__(self, cookie_header: str, settings: object, account_id: str) -> object:
        raise RuntimeError("invalid cookie")


class _FailingCredentialStore(CredentialStore):
    def __init__(self) -> None:  # noqa: D107 - test double, no credential store access
        pass

    def delete_session_cookie(self, account_id: str) -> None:
        raise RuntimeError("credential store locked")

    def delete_last_account_id(self) -> None:
        raise RuntimeError("credential store locked")


def test_controller_logout_survives_credential_cleanup_failure(qapp: object) -> None:
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    restored_login = RestoredWebLogin(
        session=AuthSession(account_id="user-1"),
        cookie_header=cookie_header,
    )
    login_window = FakeLoginWindow()
    coordinator = FakeLoginCoordinator(restored_login=restored_login)
    dependencies = AppDependencies(
        credential_store=_FailingCredentialStore(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    from openwopan.ui.main_window import MainWindow as _Window

    main_window = _Window()
    controller = ApplicationController(
        dependencies,
        main_window,
        lambda: login_window,  # type: ignore[arg-type]
        quit_application=lambda: None,
    )
    controller.start()

    controller.logout()

    assert main_window.auth_session() is None
    assert login_window.shown is True


def test_controller_logout_without_session_skips_cleanup(qapp: object) -> None:
    harness = _build_harness()

    harness.controller.logout()

    assert harness.main_window.auth_session() is None
    assert harness.login_window.shown is True


def test_controller_logout_does_not_quit(qapp: object) -> None:
    restored_login = RestoredWebLogin(
        session=AuthSession(account_id="user-1", display_name="User One"),
        cookie_header="WoCloud-Web-Token=abc",
    )
    harness = _build_harness(restored_login=restored_login)
    harness.controller.start()
    harness.controller.prompt_login()

    harness.controller.logout()

    assert harness.quit_calls == []


def test_controller_logout_while_login_pending_still_returns_to_login(
    qapp: object,
) -> None:
    harness = _build_harness()
    harness.controller.prompt_login()
    # A worker from the window that logout is about to discard.
    harness.controller._login_thread = RealQThread()

    harness.controller.logout()

    assert harness.login_window.shown is True
    assert harness.quit_calls == []
    harness.controller._login_thread = None


def test_controller_logout_detaches_file_browser(qapp: object) -> None:
    restored_login = RestoredWebLogin(
        session=AuthSession(account_id="user-1", display_name="User One"),
        cookie_header="WoCloud-Web-Token=abc",
    )
    harness = _build_harness(restored_login=restored_login)
    harness.controller.start()
    assert harness.main_window._file_browser is not None

    harness.controller.logout()

    assert harness.main_window._file_browser is None
    assert harness.main_window.displayed_items() == ()


def test_controller_logout_discards_browser_login_window(qapp: object) -> None:
    created: list[FakeLoginWindow] = []
    coordinator = FakeLoginCoordinator()
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )

    def factory() -> FakeLoginWindow:
        window = FakeLoginWindow()
        created.append(window)
        return window

    main_window = MainWindow()
    controller = ApplicationController(
        dependencies,
        main_window,
        factory,  # type: ignore[arg-type]
        lambda: None,
    )

    controller.prompt_login()
    controller.logout()

    assert len(created) == 2
    assert created[0].closed is True
    assert created[1].shown is True
    assert controller._login_window is created[1]


def test_controller_login_failure_allows_retry_in_same_window(
    qapp: object, sync_threads: None
) -> None:
    harness = _build_harness(fail_login=True)
    harness.controller.prompt_login()

    harness.controller.complete_login("WoCloud-Web-Token=abc")

    assert harness.login_window.errors[-1] == "登录失败，请重试"
    assert harness.login_window.capture_resets == 1
    assert harness.controller._login_thread is None


def test_controller_login_failure_without_window_is_ignored(qapp: object) -> None:
    harness = _build_harness()

    harness.controller._on_login_failed()

    assert harness.login_window.errors == []


def test_controller_login_failure_from_discarded_window_is_ignored(
    qapp: object,
) -> None:
    created: list[FakeLoginWindow] = []

    def factory() -> FakeLoginWindow:
        window = FakeLoginWindow()
        created.append(window)
        return window

    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=FakeLoginCoordinator(),  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    main_window = MainWindow()
    controller = ApplicationController(
        dependencies,
        main_window,
        factory,  # type: ignore[arg-type]
        lambda: None,
    )
    controller.prompt_login()
    discarded = created[0]
    errors_before = list(discarded.errors)
    controller.logout()

    worker = ControllerOperationWorker(lambda: None)
    worker.origin_window = discarded
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(controller, "sender", lambda: worker)
        controller._on_login_failed()

    assert discarded.errors == errors_before
    assert discarded.capture_resets == 0


def test_controller_logout_discards_stale_login_result(
    qapp: object, sync_threads: None
) -> None:
    created: list[FakeLoginWindow] = []
    coordinator = FakeLoginCoordinator()
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )

    def factory() -> FakeLoginWindow:
        window = FakeLoginWindow()
        created.append(window)
        return window

    main_window = MainWindow()
    controller = ApplicationController(
        dependencies,
        main_window,
        factory,  # type: ignore[arg-type]
        lambda: None,
    )

    controller.prompt_login()
    original = created[0]
    controller.logout()
    # Simulate a late result from the run that belonged to the discarded window.
    worker = ControllerOperationWorker(lambda: None)
    worker.origin_window = original
    main_window.hide()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(controller, "sender", lambda: worker)
        controller._on_login_succeeded(
            (
                AuthSession(account_id="user-1"),
                FakeFileBrowser(),
                WebLoginResult.from_cookie_header("WoCloud-Web-Token=abc"),
            )
        )

    assert main_window.auth_session() is None
    assert main_window.isVisible() is False
    assert controller._login_window is created[1]


def test_controller_complete_login_without_prompted_window(qapp: object) -> None:
    harness = _build_harness()
    token = "12345678-1234-1234-1234-123456789abc"

    harness.controller.complete_login(f"WoCloud-Web-Token=%22{token}%22")

    assert harness.main_window.isVisible() is True
    assert harness.main_window.displayed_items()[0].name == "Folder"


def test_controller_login_window_finished_twice_quits_once(qapp: object) -> None:
    harness = _build_harness()

    harness.controller.prompt_login()
    harness.login_window.finished.emit(0)
    # second finished event arrives when no login window is tracked anymore
    harness.login_window.finished.emit(0)
    QApplication.processEvents()

    assert harness.quit_calls == ["quit"]


def test_controller_quit_is_deferred_until_after_deferred_deletes(qapp: object) -> None:
    """The quit must not run inside ``finished``; it runs after posted deletions.

    ``LoginWindow.closeEvent`` posts the WebEngine page's DeferredDelete and then
    emits ``finished`` synchronously. Quitting inside that emit destroys the
    profile before the page is gone, which segfaults on macOS.
    """
    harness = _build_harness()

    harness.controller.prompt_login()
    harness.login_window.finished.emit(0)

    assert harness.quit_calls == []
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert harness.quit_calls == []
    QApplication.processEvents()
    assert harness.quit_calls == ["quit"]


def test_controller_prompt_login_reuses_existing_window(qapp: object) -> None:
    harness = _build_harness()

    harness.controller.prompt_login()
    first_window = harness.login_window
    harness.controller.prompt_login("再次登录")

    assert harness.login_window is first_window
    assert harness.login_window.errors[-1] == "再次登录"
    assert harness.login_window.shown is True


def test_controller_complete_login_invalid_cookie_without_window(qapp: object) -> None:
    harness = _build_harness()

    harness.controller.complete_login("foo=bar")  # WebLoginError without a login window

    assert harness.main_window.displayed_items() == ()
    assert harness.login_window.errors == []  # window never created, no error shown


def test_controller_complete_login_factory_failure_without_window(qapp: object) -> None:
    token = "12345678-1234-1234-1234-123456789abc"

    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=FakeLoginCoordinator(),  # type: ignore[arg-type]
        file_browser_factory=_FailingFactory(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    from openwopan.ui.main_window import MainWindow as _Window

    controller = ApplicationController(
        dependencies,
        _Window(),
        lambda: FakeLoginWindow(),  # type: ignore[arg-type]
        quit_application=lambda: None,
    )

    controller.complete_login(f"WoCloud-Web-Token=%22{token}%22")  # factory raises

    assert controller._login_window is None


def test_controller_logout_deletes_credentials_on_success(
    qapp: object, tmp_path: Path
) -> None:
    store = CredentialStore(
        store=LocalStore(
            db_path=tmp_path / "local_store.sqlite3",
            machine_id="test-machine",
        )
    )
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    store.save_session_cookie("user-1", cookie_header)
    store.save_last_account_id("user-1")
    restored_login = RestoredWebLogin(
        session=AuthSession(account_id="user-1"),
        cookie_header=cookie_header,
    )
    harness = _build_harness(restored_login=restored_login, credential_store=store)
    harness.controller.start()

    assert store.get_last_account_id() == "user-1"
    assert store.get_session_cookie("user-1") == cookie_header

    harness.controller.logout()

    assert store.get_last_account_id() is None
    assert store.get_session_cookie("user-1") is None
    assert harness.login_window.shown is True


class _ScriptedCredentialStore(CredentialStore):
    """Credential store double recording calls with per-method failure schedules."""

    def __init__(self) -> None:
        super().__init__(store=InMemoryCredentialBackend())
        self.calls: list[str] = []
        # [True] fails every attempt; [True, False] fails once then succeeds.
        self.failures: dict[str, list[bool]] = {}

    def _record(self, name: str) -> None:
        self.calls.append(name)
        schedule = self.failures.get(name)
        if not schedule:
            return
        should_fail = schedule.pop(0) if len(schedule) > 1 else schedule[0]
        if should_fail:
            raise RuntimeError(f"credential store locked: {name}")

    def save_session_cookie(self, account_id: str, cookie_header: str) -> None:
        self._record("save_session_cookie")
        super().save_session_cookie(account_id, cookie_header)

    def delete_session_cookie(self, account_id: str) -> None:
        self._record("delete_session_cookie")
        super().delete_session_cookie(account_id)

    def save_last_account_id(self, account_id: str) -> None:
        self._record("save_last_account_id")
        super().save_last_account_id(account_id)

    def delete_last_account_id(self) -> None:
        self._record("delete_last_account_id")
        super().delete_last_account_id()


class _UnexpectedValidator:
    def validate_session(self, token: str) -> ValidatedLoginUser:
        raise AssertionError("restore must not validate a logged-out session")


def _restore_last_session(store: CredentialStore) -> RestoredWebLogin | None:
    coordinator = WebLoginCoordinator(store, lambda _cookie: _UnexpectedValidator())
    return coordinator.restore_last_session()


@dataclass(frozen=True)
class _LogoutCleanupCase:
    case_id: str
    failures: dict[str, list[bool]]
    expected_calls: tuple[str, ...]
    cookie_deleted: bool
    last_account_deleted: bool


_LOGOUT_CLEANUP_CASES = [
    _LogoutCleanupCase(
        case_id="both_succeed",
        failures={},
        expected_calls=("delete_session_cookie", "delete_last_account_id"),
        cookie_deleted=True,
        last_account_deleted=True,
    ),
    _LogoutCleanupCase(
        case_id="cookie_delete_fails",
        failures={"delete_session_cookie": [True]},
        expected_calls=(
            "delete_session_cookie",
            "delete_session_cookie",
            "delete_last_account_id",
        ),
        cookie_deleted=False,
        last_account_deleted=True,
    ),
    _LogoutCleanupCase(
        case_id="last_account_delete_fails",
        failures={"delete_last_account_id": [True]},
        expected_calls=(
            "delete_session_cookie",
            "delete_last_account_id",
            "delete_last_account_id",
        ),
        cookie_deleted=True,
        last_account_deleted=False,
    ),
    _LogoutCleanupCase(
        case_id="both_fail_once_then_retry_succeeds",
        failures={
            "delete_session_cookie": [True, False],
            "delete_last_account_id": [True, False],
        },
        expected_calls=(
            "delete_session_cookie",
            "delete_session_cookie",
            "delete_last_account_id",
            "delete_last_account_id",
        ),
        cookie_deleted=True,
        last_account_deleted=True,
    ),
]


@pytest.mark.parametrize(
    "case",
    _LOGOUT_CLEANUP_CASES,
    ids=[case.case_id for case in _LOGOUT_CLEANUP_CASES],
)
def test_logout_cleanup_deletes_credentials_independently(
    qapp: object, case: _LogoutCleanupCase
) -> None:
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    store = _ScriptedCredentialStore()
    store.save_session_cookie("user-1", cookie_header)
    store.save_last_account_id("user-1")
    store.calls.clear()
    store.failures.update(case.failures)
    harness = _build_harness(
        restored_login=RestoredWebLogin(
            session=AuthSession(account_id="user-1"),
            cookie_header=cookie_header,
        ),
        credential_store=store,
    )
    harness.controller.start()

    harness.controller.logout()

    assert store.calls == list(case.expected_calls)
    expected_cookie = None if case.cookie_deleted else cookie_header
    assert store.get_session_cookie("user-1") == expected_cookie
    expected_last_account = None if case.last_account_deleted else "user-1"
    assert store.get_last_account_id() == expected_last_account
    assert _restore_last_session(store) is None
    assert harness.main_window.auth_session() is None
    assert harness.login_window.shown is True


def test_logout_cleanup_auto_restore_uses_sentinel_when_both_deletes_fail(
    qapp: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="openwopan.app.controller")
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    store = _ScriptedCredentialStore()
    store.save_session_cookie("user-1", cookie_header)
    store.save_last_account_id("user-1")
    store.calls.clear()
    store.failures.update(
        {"delete_session_cookie": [True], "delete_last_account_id": [True]}
    )
    harness = _build_harness(
        restored_login=RestoredWebLogin(
            session=AuthSession(account_id="user-1"),
            cookie_header=cookie_header,
        ),
        credential_store=store,
    )
    harness.controller.start()

    harness.controller.logout()

    assert store.calls == [
        "delete_session_cookie",
        "delete_session_cookie",
        "delete_last_account_id",
        "delete_last_account_id",
        "save_last_account_id",
    ]
    assert store.get_last_account_id() == "__logged_out__"
    assert _restore_last_session(store) is None
    assert harness.main_window.auth_session() is None
    assert harness.login_window.shown is True
    assert "controller.logout.credential_cleanup_failed item=cookie attempt=1" in caplog.text
    assert "controller.logout.credential_cleanup_failed item=cookie attempt=2" in caplog.text
    assert (
        "controller.logout.credential_cleanup_failed item=last_account attempt=1"
        in caplog.text
    )
    assert (
        "controller.logout.credential_cleanup_failed item=last_account attempt=2"
        in caplog.text
    )
    assert cookie_header not in caplog.text


def test_logout_cleanup_auto_restore_neutralizes_cookie_when_sentinel_fails(
    qapp: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="openwopan.app.controller")
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    store = _ScriptedCredentialStore()
    store.save_session_cookie("user-1", cookie_header)
    store.save_last_account_id("user-1")
    store.calls.clear()
    store.failures.update(
        {
            "delete_session_cookie": [True],
            "delete_last_account_id": [True],
            "save_last_account_id": [True],
        }
    )
    harness = _build_harness(
        restored_login=RestoredWebLogin(
            session=AuthSession(account_id="user-1"),
            cookie_header=cookie_header,
        ),
        credential_store=store,
    )
    harness.controller.start()

    harness.controller.logout()

    assert store.calls == [
        "delete_session_cookie",
        "delete_session_cookie",
        "delete_last_account_id",
        "delete_last_account_id",
        "save_last_account_id",
        "save_last_account_id",
        "save_session_cookie",
    ]
    assert store.get_session_cookie("user-1") == ""
    assert store.get_last_account_id() == "user-1"
    with pytest.raises(WebLoginTokenError):
        _restore_last_session(store)
    assert "controller.logout.credential_cleanup_unresolved" not in caplog.text
    assert harness.main_window.auth_session() is None
    assert harness.login_window.shown is True


def test_logout_cleanup_logs_unresolved_when_every_fallback_fails(
    qapp: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="openwopan.app.controller")
    cookie_header = "WoCloud-Web-Token=%22token-value%22"
    store = _ScriptedCredentialStore()
    store.save_session_cookie("user-1", cookie_header)
    store.save_last_account_id("user-1")
    store.calls.clear()
    store.failures.update(
        {
            "delete_session_cookie": [True],
            "delete_last_account_id": [True],
            "save_last_account_id": [True],
            "save_session_cookie": [True],
        }
    )
    harness = _build_harness(
        restored_login=RestoredWebLogin(
            session=AuthSession(account_id="user-1"),
            cookie_header=cookie_header,
        ),
        credential_store=store,
    )
    harness.controller.start()

    harness.controller.logout()

    assert store.calls == [
        "delete_session_cookie",
        "delete_session_cookie",
        "delete_last_account_id",
        "delete_last_account_id",
        "save_last_account_id",
        "save_last_account_id",
        "save_session_cookie",
        "save_session_cookie",
    ]
    assert "controller.logout.credential_cleanup_unresolved" in caplog.text
    assert (
        "controller.logout.credential_cleanup_failed item=cookie_neutralize attempt=2"
        in caplog.text
    )
    assert harness.main_window.auth_session() is None
    assert harness.login_window.shown is True
    assert cookie_header not in caplog.text


def test_controller_complete_login_ignores_duplicate_in_flight(qapp: object) -> None:
    harness = _build_harness()
    harness.controller._login_thread = RealQThread()

    harness.controller.complete_login(
        "WoCloud-Web-Token=%2212345678-1234-1234-1234-123456789abc%22"
    )

    assert harness.coordinator.cookie_headers == []
    harness.controller._login_thread = None


def test_controller_logout_pending_worker_does_not_block_new_login(
    qapp: object, sync_threads: None
) -> None:
    created: list[FakeLoginWindow] = []

    def factory() -> FakeLoginWindow:
        window = FakeLoginWindow()
        created.append(window)
        return window

    coordinator = FakeLoginCoordinator()
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    main_window = MainWindow()
    controller = ApplicationController(
        dependencies,
        main_window,
        factory,  # type: ignore[arg-type]
        lambda: None,
    )
    controller.prompt_login()
    # The run logout discards is still winding down when the new window logs in.
    stale_worker = ControllerOperationWorker(lambda: None)
    stale_worker.origin_window = created[0]
    stale_thread = RealQThread()
    controller._login_worker = stale_worker
    controller._login_thread = stale_thread

    controller.logout()

    token = "12345678-1234-1234-1234-123456789abc"
    cookie_header = f"WoCloud-Web-Token=%22{token}%22"
    controller.complete_login(cookie_header)

    assert coordinator.cookie_headers == [cookie_header]
    assert controller._login_thread is not stale_thread
    assert main_window.displayed_items()[0].name == "Folder"


def test_controller_finished_old_thread_keeps_new_login_references(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness()
    old_thread = RealQThread()
    new_thread = RealQThread()
    new_worker = ControllerOperationWorker(lambda: None)
    harness.controller._login_thread = new_thread
    harness.controller._login_worker = new_worker

    monkeypatch.setattr(harness.controller, "sender", lambda: old_thread)
    harness.controller._on_login_finished()

    assert harness.controller._login_thread is new_thread
    assert harness.controller._login_worker is new_worker

    monkeypatch.setattr(harness.controller, "sender", lambda: new_thread)
    harness.controller._on_login_finished()

    assert harness.controller._login_thread is None
    assert harness.controller._login_worker is None


def test_controller_finished_thread_is_deleted_by_gui_cleanup(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    delete_later_calls: list[bool] = []
    worker_delete_later_calls: list[bool] = []

    class TrackingThread(RealQThread):
        def start(self, *args: object, **kwargs: object) -> None:
            self.started.emit()

        def quit(self) -> None:
            self.finished.emit()

        def deleteLater(self) -> None:
            delete_later_calls.append(True)

    monkeypatch.setattr(controller_module, "QThread", TrackingThread)
    monkeypatch.setattr(
        controller_module.ControllerOperationWorker,
        "deleteLater",
        lambda _worker: worker_delete_later_calls.append(True),
    )
    harness = _build_harness()

    harness.controller.start()

    assert delete_later_calls == [True]
    assert worker_delete_later_calls == []


def test_controller_restore_updates_main_window_on_gui_thread(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gui_thread_id = threading.get_ident()
    worker_thread_ids: list[int] = []
    handler_thread_ids: list[int] = []

    class _ThreadCapturingCoordinator(FakeLoginCoordinator):
        def restore_last_session(self) -> RestoredWebLogin | None:
            worker_thread_ids.append(threading.get_ident())
            return super().restore_last_session()

    class _ThreadCapturingWindow(MainWindow):
        def set_auth_session(self, session: AuthSession) -> None:
            handler_thread_ids.append(threading.get_ident())
            super().set_auth_session(session)

    coordinator = _ThreadCapturingCoordinator(
        restored_login=RestoredWebLogin(
            session=AuthSession(account_id="user-1", display_name="User One"),
            cookie_header="WoCloud-Web-Token=%2212345678-1234-1234-1234-123456789abc%22",
        )
    )
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    window = _ThreadCapturingWindow()
    controller = ApplicationController(
        dependencies,
        window,
        FakeLoginWindow,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(controller_module, "QThread", RealQThread)
    monkeypatch.setattr(
        controller_module.ControllerOperationWorker,
        "moveToThread",
        QObject.moveToThread,
    )

    controller.start()

    assert _wait_until(
        qapp,
        lambda: controller._restore_thread is None
        and not any(isinstance(child, RealQThread) for child in controller.children()),
    )
    assert worker_thread_ids
    assert worker_thread_ids[0] != gui_thread_id
    assert handler_thread_ids == [gui_thread_id]


def test_controller_stale_login_result_does_not_persist_credentials(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="openwopan.app.controller")
    calls: list[tuple[str, str]] = []
    validation_entered = threading.Event()
    finish_validation = threading.Event()

    class _RecordingCredentialStore(CredentialStore):
        def __init__(self) -> None:  # noqa: D107 - test double, no credential store access
            pass

        def save_session_cookie(self, account_id: str, cookie_header: str) -> None:
            calls.append(("save_session_cookie", account_id))

        def save_last_account_id(self, account_id: str) -> None:
            calls.append(("save_last_account_id", account_id))

        def delete_session_cookie(self, account_id: str) -> None:
            pass

        def delete_last_account_id(self) -> None:
            pass

    class _BlockingValidator:
        def validate_session(self, token: str) -> ValidatedLoginUser:
            validation_entered.set()
            assert finish_validation.wait(5.0)
            return ValidatedLoginUser(account_id="old-account")

    created: list[FakeLoginWindow] = []

    def factory() -> FakeLoginWindow:
        window = FakeLoginWindow()
        created.append(window)
        return window

    store = _RecordingCredentialStore()
    dependencies = AppDependencies(
        credential_store=store,
        web_login_coordinator=WebLoginCoordinator(store, lambda _cookie: _BlockingValidator()),
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    main_window = MainWindow()
    controller = ApplicationController(
        dependencies,
        main_window,
        factory,  # type: ignore[arg-type]
        lambda: None,
    )
    monkeypatch.setattr(controller_module, "QThread", RealQThread)
    monkeypatch.setattr(
        controller_module.ControllerOperationWorker,
        "moveToThread",
        QObject.moveToThread,
    )
    controller.prompt_login()

    controller.complete_login("WoCloud-Web-Token=abc")
    assert validation_entered.wait(5.0)

    # Logout discards the window while the old worker is still validating.
    controller.logout()
    finish_validation.set()

    assert _wait_until(qapp, lambda: controller._login_thread is None)
    assert "controller.complete_login.stale_result" in caplog.messages
    assert calls == []
    assert main_window.auth_session() is None
    assert controller._login_window is created[1]


def test_controller_login_persist_failure_allows_retry(
    qapp: object, sync_threads: None
) -> None:
    harness = _build_harness(fail_persist=True)
    harness.controller.prompt_login()

    harness.controller.complete_login("WoCloud-Web-Token=abc")

    assert harness.login_window.errors[-1] == "登录失败，请重试"
    assert harness.login_window.capture_resets == 1
    assert harness.login_window.closed is False
    assert harness.main_window.auth_session() is None
    assert harness.main_window.displayed_items() == ()
    assert harness.controller._login_thread is None


def test_controller_complete_login_updates_main_window_on_gui_thread(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gui_thread_id = threading.get_ident()
    worker_thread_ids: list[int] = []
    persist_thread_ids: list[int] = []
    handler_thread_ids: list[int] = []

    class _ThreadCapturingCoordinator(FakeLoginCoordinator):
        def validate(self, login_result: Any) -> AuthSession:
            worker_thread_ids.append(threading.get_ident())
            return super().validate(login_result)

        def persist(self, session: AuthSession, login_result: Any) -> None:
            persist_thread_ids.append(threading.get_ident())
            super().persist(session, login_result)

    class _ThreadCapturingWindow(MainWindow):
        def set_auth_session(self, session: AuthSession) -> None:
            handler_thread_ids.append(threading.get_ident())
            super().set_auth_session(session)

    coordinator = _ThreadCapturingCoordinator()
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(),
    )
    window = _ThreadCapturingWindow()
    controller = ApplicationController(
        dependencies,
        window,
        FakeLoginWindow,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(controller_module, "QThread", RealQThread)
    monkeypatch.setattr(
        controller_module.ControllerOperationWorker,
        "moveToThread",
        QObject.moveToThread,
    )

    controller.complete_login(
        "WoCloud-Web-Token=%2212345678-1234-1234-1234-123456789abc%22"
    )

    assert _wait_until(
        qapp,
        lambda: controller._login_thread is None
        and not any(isinstance(child, RealQThread) for child in controller.children()),
    )
    assert worker_thread_ids
    assert worker_thread_ids[0] != gui_thread_id
    assert persist_thread_ids == [gui_thread_id]
    assert handler_thread_ids == [gui_thread_id]


class _BlockingRestoreCoordinator:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def restore_last_session(self) -> RestoredWebLogin | None:
        self.entered.set()
        assert self.release.wait(5.0)
        return None


class _BlockingValidateCoordinator:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def validate(self, login_result: Any) -> AuthSession:
        self.entered.set()
        assert self.release.wait(5.0)
        return AuthSession(account_id="user-1", display_name="User One")

    def persist(self, session: AuthSession, login_result: Any) -> None:
        pass

    def restore_last_session(self) -> RestoredWebLogin | None:
        return None


class _RecordingRegistry:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.shutdown_calls = 0

    def shutdown_all(self) -> None:
        self.shutdown_calls += 1
        if self.fail:
            raise RuntimeError("socket shutdown failed")


def _use_real_controller_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(controller_module, "QThread", RealQThread)
    monkeypatch.setattr(
        controller_module.ControllerOperationWorker,
        "moveToThread",
        QObject.moveToThread,
    )


def _controller_with_coordinator(
    coordinator: object,
    **dependency_kwargs: Any,
) -> tuple[ApplicationController, MainWindow, FakeLoginWindow]:
    login_window = FakeLoginWindow()
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=coordinator,  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings: FakeFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(),
        **dependency_kwargs,
    )
    window = MainWindow()
    controller = ApplicationController(
        dependencies,
        window,
        lambda: login_window,  # type: ignore[arg-type]
        lambda: None,
    )
    return controller, window, login_window


def _thread_running(thread: RealQThread | None) -> bool:
    if thread is None:
        return False
    try:
        return thread.isRunning()
    except RuntimeError:
        return False


def _settle_thread(qapp: QApplication, thread: RealQThread | None) -> None:
    if thread is None:
        return
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and _thread_running(thread):
        qapp.processEvents()
        time.sleep(0.005)
    try:
        thread.wait(1000)
    except RuntimeError:
        pass


def test_stop_accepting_detaches_running_restore_thread_and_wait_for_workers_reaps_it(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = _BlockingRestoreCoordinator()
    controller, window, _login = _controller_with_coordinator(coordinator)
    _use_real_controller_threads(monkeypatch)
    thread: RealQThread | None = None
    controller.start()
    try:
        assert _wait_until(qapp, coordinator.entered.is_set, 2.0)
        thread = controller._restore_thread
        worker = controller._restore_worker
        assert isinstance(thread, RealQThread)
        assert thread.isRunning()
        assert thread.parent() is controller

        controller.stop_accepting()

        assert controller._restore_thread is None
        assert controller._restore_worker is None
        assert thread.parent() is None
        assert [released_thread for released_thread, _ in controller._released_threads] == [
            thread
        ]
        assert any(
            kept is thread and kept_worker is worker
            for kept, kept_worker in controller_module._THREAD_KEEP_ALIVE
        )
        assert thread.isRunning()

        threading.Timer(0.05, coordinator.release.set).start()
        started = time.monotonic()
        assert controller.wait_for_workers(1000) is True
        assert time.monotonic() - started < 1.0
        assert controller._released_threads == []
        assert controller_module._THREAD_KEEP_ALIVE == set()
        assert not thread.isRunning()
    finally:
        coordinator.release.set()
        _settle_thread(qapp, thread)
        window.close()
        _wait_until(qapp, lambda: window._shutdown_complete, 2.0)


def test_stop_accepting_does_not_detach_stopped_thread(
    qapp: object,
) -> None:
    controller, _window, _login = _controller_with_coordinator(_BlockingRestoreCoordinator())
    thread = RealQThread(controller)
    worker = ControllerOperationWorker(lambda: None)
    controller._restore_thread = thread
    controller._restore_worker = worker

    controller.stop_accepting()

    assert controller._restore_thread is thread
    assert controller._restore_worker is worker
    assert controller._released_threads == []
    assert controller_module._THREAD_KEEP_ALIVE == set()
    assert controller.wait_for_workers(100) is True
    assert controller._restore_thread is thread
    controller._restore_thread = None
    controller._restore_worker = None
    thread.deleteLater()


def test_wait_for_workers_without_threads_stops_accepting(qapp: object) -> None:
    controller, _window, _login = _controller_with_coordinator(_BlockingRestoreCoordinator())

    assert controller._accepting is True
    assert controller.wait_for_workers() is True
    assert controller._accepting is False


def test_wait_for_workers_timeout_is_bounded_and_logs(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="openwopan.app.controller")
    coordinator = _BlockingRestoreCoordinator()
    controller, window, _login = _controller_with_coordinator(coordinator)
    _use_real_controller_threads(monkeypatch)
    thread: RealQThread | None = None
    controller.start()
    try:
        assert _wait_until(qapp, coordinator.entered.is_set, 2.0)
        thread = controller._restore_thread
        assert isinstance(thread, RealQThread)
        controller.stop_accepting()

        started = time.monotonic()
        assert controller.wait_for_workers(timeout_ms=50) is False
        assert time.monotonic() - started < 0.5
        assert "controller.shutdown.worker_timeout" in caplog.text
        assert [released_thread for released_thread, _ in controller._released_threads] == [
            thread
        ]
        assert any(kept is thread for kept, _worker in controller_module._THREAD_KEEP_ALIVE)

        coordinator.release.set()
        assert controller.wait_for_workers(1000) is True
        assert controller._released_threads == []
        assert controller_module._THREAD_KEEP_ALIVE == set()
    finally:
        coordinator.release.set()
        _settle_thread(qapp, thread)
        window.close()
        _wait_until(qapp, lambda: window._shutdown_complete, 2.0)


def test_wait_for_workers_discards_released_thread_that_already_stopped(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = _BlockingRestoreCoordinator()
    controller, window, _login = _controller_with_coordinator(coordinator)
    _use_real_controller_threads(monkeypatch)
    thread: RealQThread | None = None
    controller.start()
    try:
        assert _wait_until(qapp, coordinator.entered.is_set, 2.0)
        thread = controller._restore_thread
        assert isinstance(thread, RealQThread)
        controller.stop_accepting()
        coordinator.release.set()
        assert thread.wait(2000) is True
        assert [released_thread for released_thread, _ in controller._released_threads] == [
            thread
        ]
        assert any(kept is thread for kept, _worker in controller_module._THREAD_KEEP_ALIVE)

        assert controller.wait_for_workers(1000) is True
        assert controller._released_threads == []
        assert controller_module._THREAD_KEEP_ALIVE == set()
    finally:
        coordinator.release.set()
        _settle_thread(qapp, thread)
        window.close()
        _wait_until(qapp, lambda: window._shutdown_complete, 2.0)


def test_wait_for_workers_discards_released_thread_deleted_after_finish(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = _BlockingRestoreCoordinator()
    controller, window, _login = _controller_with_coordinator(coordinator)
    _use_real_controller_threads(monkeypatch)
    thread: RealQThread | None = None
    controller.start()
    try:
        assert _wait_until(qapp, coordinator.entered.is_set, 2.0)
        thread = controller._restore_thread
        assert isinstance(thread, RealQThread)
        controller.stop_accepting()
        coordinator.release.set()
        assert _wait_until(qapp, lambda: not _thread_running(thread), 2.0)
        # The queued ``finished`` cleanup calls ``deleteLater()``; flush it so
        # the released wrapper points at an already-deleted C++ QThread.
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert controller._thread_is_running(thread) is False

        assert controller.wait_for_workers(1000) is True
        assert controller._released_threads == []
        assert controller_module._THREAD_KEEP_ALIVE == set()
    finally:
        coordinator.release.set()
        _settle_thread(qapp, thread)
        window.close()
        _wait_until(qapp, lambda: window._shutdown_complete, 2.0)


def test_stop_accepting_detaches_running_login_thread(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = _BlockingValidateCoordinator()
    controller, window, login_window = _controller_with_coordinator(coordinator)
    _use_real_controller_threads(monkeypatch)
    thread: RealQThread | None = None
    controller.prompt_login()
    try:
        controller.complete_login(f"{TOKEN_COOKIE_NAME}=synthetic-token")
        assert _wait_until(qapp, coordinator.entered.is_set, 2.0)
        thread = controller._login_thread
        worker = controller._login_worker
        assert isinstance(thread, RealQThread)
        assert thread.isRunning()

        controller.stop_accepting()

        assert controller._login_thread is None
        assert controller._login_worker is None
        assert thread.parent() is None
        assert [released_thread for released_thread, _ in controller._released_threads] == [
            thread
        ]
        assert any(
            kept is thread and kept_worker is worker
            for kept, kept_worker in controller_module._THREAD_KEEP_ALIVE
        )

        threading.Timer(0.05, coordinator.release.set).start()
        assert controller.wait_for_workers(1000) is True
        assert controller._released_threads == []
        assert controller_module._THREAD_KEEP_ALIVE == set()

        qapp.processEvents()
        assert window.auth_session() is None
        assert login_window.closed is False
    finally:
        coordinator.release.set()
        _settle_thread(qapp, thread)
        window.close()
        _wait_until(qapp, lambda: window._shutdown_complete, 2.0)


def test_stop_accepting_shutdown_network_calls_registry(qapp: object) -> None:
    registry = _RecordingRegistry()
    controller, _window, _login = _controller_with_coordinator(
        _BlockingRestoreCoordinator(), session_socket_registry=registry
    )

    controller.stop_accepting()
    controller.stop_accepting()

    assert registry.shutdown_calls == 1


def test_stop_accepting_shutdown_network_failure_is_logged_without_secrets(
    qapp: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="openwopan.app.controller")
    registry = _RecordingRegistry(fail=True)
    controller, _window, _login = _controller_with_coordinator(
        _BlockingRestoreCoordinator(), session_socket_registry=registry
    )

    controller.stop_accepting()

    assert registry.shutdown_calls == 1
    assert "controller.shutdown.network_close_failed" in caplog.text
    assert "synthetic" not in caplog.text
    assert "https://" not in caplog.text
