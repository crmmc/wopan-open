from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Protocol, cast

from PySide6.QtCore import QObject, QThread, QTimer, Signal

from openwopan.app.bootstrap import AppDependencies
from openwopan.app.file_browser import FileBrowserBackend
from openwopan.app.shutdown import SHUTDOWN_TIMEOUT_MS
from openwopan.auth.session import AuthSession
from openwopan.auth.web_login import RestoredWebLogin, WebLoginError, WebLoginResult

LOGGER = logging.getLogger(__name__)
# Detached running threads (and their workers) stay alive here until finished;
# destroying a running QThread aborts the process.
_THREAD_KEEP_ALIVE: set[tuple[QThread, object]] = set()

# Startup restore needs both the last account id and its cookie; overwriting the
# id with this sentinel keeps a logged-out account from being restored when the
# credential store refuses to delete entries.
_LOGGED_OUT_SENTINEL = "__logged_out__"


class CookieHeaderSignal(Protocol):
    """Minimal Qt signal surface used by the application controller."""

    def connect(self, slot: Callable[[str], None]) -> object:
        """Connect a Cookie header callback."""


class DialogFinishedSignal(Protocol):
    """Minimal Qt dialog-finished signal surface used by orchestration."""

    def connect(self, slot: Callable[[int], None]) -> object:
        """Connect a dialog-finished callback."""


class VoidSignal(Protocol):
    """Minimal parameterless Qt signal surface used by orchestration."""

    def connect(self, slot: Callable[[], None]) -> object:
        """Connect a parameterless callback."""


class LoginRequiredSignal(Protocol):
    """Minimal Qt signal surface carrying a login-required message."""

    def connect(self, slot: Callable[[str], None]) -> object:
        """Connect a login-required callback."""


class LoginWindowBoundary(Protocol):
    """Login-window methods used by app orchestration."""

    cookie_header_captured: CookieHeaderSignal
    finished: DialogFinishedSignal

    def show_error(self, message: str) -> None:
        """Show a safe login error."""

    def clear_error(self) -> None:
        """Clear the login error."""

    def reset_capture(self) -> None:
        """Allow the next login in this window to be reported again."""

    def show(self) -> None:
        """Show the login window."""

    def close(self) -> bool:
        """Close the login window."""

    def raise_(self) -> None:
        """Raise the login window."""

    def activateWindow(self) -> None:
        """Activate the login window."""


class MainWindowBoundary(Protocol):
    """Main-window methods and signals used by app orchestration."""

    login_required: LoginRequiredSignal
    logout_requested: VoidSignal
    close_started: VoidSignal

    def show(self) -> None:
        """Show the main window."""

    def hide(self) -> None:
        """Hide the main window."""

    def set_auth_session(self, session: AuthSession) -> None:
        """Attach the authenticated session summary."""

    def set_file_browser(self, file_browser: FileBrowserBackend) -> None:
        """Attach the authenticated file browser backend."""

    def auth_session(self) -> AuthSession | None:
        """Return the current safe session summary."""

    def detach_file_browser(self) -> None:
        """Drop the authenticated backend and return to the login state."""

    def clear_auth_session(self) -> None:
        """Clear the authenticated session summary."""

    def isVisible(self) -> bool:
        """Whether the main window is currently visible."""


class ControllerOperationWorker(QObject):
    """Run one blocking controller operation outside the GUI thread."""

    succeeded = Signal(object)
    web_login_error = Signal()
    failed = Signal()

    def __init__(self, operation: Callable[[], object]) -> None:
        super().__init__()
        self._operation = operation
        # Set by the caller that owns this run; handlers read it off sender() so
        # the terminal signals stay parameterless and the connections can remain
        # bound GUI-thread methods (see qt-threading contract 1).
        self.origin_window: object | None = None
        # None for manually constructed workers in tests; real launches stamp
        # the controller session generation so late results can be dropped.
        self.session_generation: int | None = None

    def run(self) -> None:
        """Run the operation and emit exactly one terminal signal."""
        try:
            result = self._operation()
        except WebLoginError:
            self.web_login_error.emit()
        except Exception:
            LOGGER.exception("controller.operation.unexpected_error")
            self.failed.emit()
        else:
            self.succeeded.emit(result)


def _noop_quit() -> None:
    """Default quit hook for controller tests."""


class ApplicationController(QObject):
    """Orchestrates login completion and file browser attachment."""

    def __init__(
        self,
        dependencies: AppDependencies,
        main_window: MainWindowBoundary,
        login_window_factory: Callable[[], LoginWindowBoundary],
        quit_application: Callable[[], None] = _noop_quit,
    ) -> None:
        super().__init__()
        self._dependencies = dependencies
        self._main_window = main_window
        self._login_window_factory = login_window_factory
        self._quit_application = quit_application
        self._login_window: LoginWindowBoundary | None = None
        self._restore_thread: QThread | None = None
        self._restore_worker: ControllerOperationWorker | None = None
        self._login_thread: QThread | None = None
        self._login_worker: ControllerOperationWorker | None = None
        self._session_generation = 0
        self._accepting = True
        self._shutdown_deadline = 0.0
        self._released_threads: list[tuple[QThread, ControllerOperationWorker | None]] = []
        self._main_window.login_required.connect(self.prompt_login)
        self._main_window.logout_requested.connect(self.logout)
        self._main_window.close_started.connect(self.stop_accepting)

    def stop_accepting(self) -> None:
        """Closing token: reject new commands and drop stale in-flight results."""
        if not self._accepting:
            return
        self._accepting = False
        self._session_generation += 1
        self._shutdown_deadline = time.monotonic() + SHUTDOWN_TIMEOUT_MS / 1000.0
        self._shutdown_session_network()
        if self._detach_running_thread(self._restore_thread, self._restore_worker):
            self._restore_thread = None
            self._restore_worker = None
        if self._detach_running_thread(self._login_thread, self._login_worker):
            self._login_thread = None
            self._login_worker = None
        LOGGER.info("controller.stop_accepting")

    def _shutdown_session_network(self) -> None:
        registry = self._dependencies.session_socket_registry
        if registry is None:
            return
        try:
            registry.shutdown_all()
        except Exception:  # noqa: BLE001 - best effort wakeup, close must proceed
            LOGGER.debug("controller.shutdown.network_close_failed")

    def _detach_running_thread(
        self, thread: QThread | None, worker: ControllerOperationWorker | None
    ) -> bool:
        """Give up ownership of a running thread before the controller dies."""
        if thread is None or not thread.isRunning():
            return False
        thread.setParent(None)
        keep = (thread, worker)
        _THREAD_KEEP_ALIVE.add(keep)
        thread.finished.connect(lambda keep=keep: _THREAD_KEEP_ALIVE.discard(keep))
        thread.quit()
        self._released_threads.append((thread, worker))
        return True

    def wait_for_workers(self, timeout_ms: int | None = None) -> bool:
        """Wait (bounded) for detached controller threads before process exit."""
        if self._accepting:
            self.stop_accepting()
        deadline = (
            self._shutdown_deadline
            if timeout_ms is None
            else time.monotonic() + timeout_ms / 1000.0
        )
        timed_out = False
        for released in list(self._released_threads):
            thread, _worker = released
            if not self._thread_is_running(thread):
                self._released_threads.remove(released)
                _THREAD_KEEP_ALIVE.discard(released)
                continue
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            if thread.wait(remaining_ms):
                self._released_threads.remove(released)
                _THREAD_KEEP_ALIVE.discard(released)
                continue
            timed_out = True
        if timed_out:
            LOGGER.warning(
                "controller.shutdown.worker_timeout timeout_ms=%s",
                SHUTDOWN_TIMEOUT_MS if timeout_ms is None else timeout_ms,
            )
        return not self._released_threads

    @staticmethod
    def _thread_is_running(thread: QThread) -> bool:
        try:
            return thread.isRunning()
        except RuntimeError:
            return False

    def start(self) -> None:
        """Start the app by restoring a persisted login or opening the login window."""
        if not self._accepting:
            LOGGER.debug("controller.start.rejected_closing")
            return
        LOGGER.info("controller.start")
        # First window paints immediately in the login placeholder state; no
        # private data is loaded before the remote validation finishes.
        self._main_window.show()
        if not self._dependencies.settings.stay_logged_in:
            LOGGER.info("controller.restore.disabled_by_settings")
            self.prompt_login()
            return
        if self._restore_thread is not None:
            LOGGER.debug("controller.restore.already_running")
            return

        worker = ControllerOperationWorker(self._restore_session)
        worker.session_generation = self._session_generation
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_restore_succeeded)
        worker.web_login_error.connect(self._on_restore_failed)
        worker.failed.connect(self._on_restore_failed)
        worker.succeeded.connect(thread.quit)
        worker.web_login_error.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._on_restore_finished)
        self._restore_worker = worker
        self._restore_thread = thread
        thread.start()

    def _restore_session(self) -> object:
        try:
            restored_login = self._dependencies.web_login_coordinator.restore_last_session()
        except Exception:
            return "failed", None, None
        if restored_login is None:
            return "unavailable", None, None
        try:
            file_browser = self._dependencies.file_browser_factory(
                restored_login.cookie_header,
                self._dependencies.settings,
                restored_login.session.account_id,
            )
        except Exception:
            return "file_browser_failed", None, None
        return "success", restored_login, file_browser

    def _restore_result_is_current(self) -> bool:
        worker = self.sender()
        generation = getattr(worker, "session_generation", None)
        return self._accepting and (
            generation is None or generation == self._session_generation
        )

    def _on_restore_succeeded(self, result: object) -> None:
        if not self._restore_result_is_current():
            LOGGER.info("controller.restore.stale_result")
            return
        outcome, restored_login, file_browser = cast(
            tuple[str, RestoredWebLogin | None, FileBrowserBackend | None], result
        )
        if outcome == "unavailable":
            LOGGER.info("controller.restore.unavailable")
            self.prompt_login()
            return
        if outcome == "file_browser_failed":
            LOGGER.info("controller.restore.file_browser_failed")
            self.prompt_login("登录已过期，请重新登录")
            return
        if outcome == "failed":
            self._on_restore_failed()
            return
        assert restored_login is not None
        assert file_browser is not None
        self._main_window.set_auth_session(restored_login.session)
        self._main_window.set_file_browser(file_browser)
        self._main_window.show()
        LOGGER.info("controller.restore.success")

    def _on_restore_failed(self) -> None:
        if not self._restore_result_is_current():
            LOGGER.info("controller.restore.stale_result")
            return
        LOGGER.info("controller.restore.failed")
        self.prompt_login("登录已过期，请重新登录")

    def _on_restore_finished(self) -> None:
        thread = self.sender()
        if isinstance(thread, QThread):
            thread.deleteLater()
        if thread is not self._restore_thread:
            return
        self._restore_worker = None
        self._restore_thread = None

    def prompt_login(self, message: str = "") -> None:
        """Open or focus the official login window."""
        if not self._accepting:
            LOGGER.debug("controller.prompt_login.rejected_closing")
            return
        LOGGER.info("controller.prompt_login has_message=%s", bool(message))
        self._main_window.hide()
        login_window = self._login_window
        if login_window is None:
            login_window = self._login_window_factory()
            login_window.cookie_header_captured.connect(self.complete_login)
            login_window.finished.connect(self._on_login_window_finished)
            self._login_window = login_window

        if message:
            login_window.show_error(message)
        else:
            login_window.clear_error()
        login_window.show()
        login_window.raise_()
        login_window.activateWindow()

    def complete_login(self, cookie_header: str) -> None:
        """Validate a captured Cookie header and attach file browsing on success."""
        if not self._accepting:
            LOGGER.debug("controller.complete_login.rejected_closing")
            return
        LOGGER.info("controller.complete_login.start")
        if self._login_thread is not None:
            # Duplicate suppression is per window: a run still winding down for a
            # window that logout discarded must not block the new window's login.
            # That run's late result is dropped by the origin check, and its
            # finished handler leaves the newer run's references alone.
            in_flight_origin = (
                None if self._login_worker is None else self._login_worker.origin_window
            )
            if in_flight_origin is None or in_flight_origin is self._login_window:
                LOGGER.debug("controller.complete_login.already_running")
                return

        # The result belongs to the window that produced it. Logging out discards
        # that window while its worker may still be running, so a late result must
        # not reopen the previous account or close the next window.
        # Credentials are not persisted here: the worker only validates and builds
        # the backend. A discarded attempt must never write its account back into
        # the credential store after logout cleared it, so persistence happens in
        # ``_on_login_succeeded`` once the origin check has passed.
        def complete() -> object:
            login_result = WebLoginResult.from_cookie_header(cookie_header)
            session = self._dependencies.web_login_coordinator.validate(login_result)
            file_browser = self._dependencies.file_browser_factory(
                cookie_header,
                self._dependencies.settings,
                session.account_id,
            )
            return session, file_browser, login_result

        worker = ControllerOperationWorker(complete)
        worker.origin_window = self._login_window
        worker.session_generation = self._session_generation
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_login_succeeded)
        worker.web_login_error.connect(self._on_login_web_login_error)
        worker.failed.connect(self._on_login_failed)
        worker.succeeded.connect(thread.quit)
        worker.web_login_error.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._on_login_finished)
        self._login_worker = worker
        self._login_thread = thread
        thread.start()

    def _login_worker_origin(self) -> LoginWindowBoundary | None:
        """Read the login window that started the reporting worker."""
        worker = self.sender()
        origin = getattr(worker, "origin_window", None)
        return cast(LoginWindowBoundary | None, origin)

    def _is_current_login_window(self, origin_window: LoginWindowBoundary | None) -> bool:
        """Return whether a login result still belongs to the active login attempt.

        A run started without a tracked window (only reachable from code, since the
        signal is emitted by a window) carries no origin to compare against, so it
        is never treated as stale. Once a window is recorded, logout discards it,
        and any result still carrying the discarded instance is dropped.
        """
        return origin_window is None or origin_window is self._login_window

    def _is_current_login_worker(self, origin_window: LoginWindowBoundary | None) -> bool:
        """Whether a login result still belongs to the active session attempt."""
        if not self._is_current_login_window(origin_window):
            return False
        worker = self.sender()
        generation = getattr(worker, "session_generation", None)
        return generation is None or generation == self._session_generation

    def _on_login_succeeded(self, result: object) -> None:
        origin_window = self._login_worker_origin()
        if not self._accepting or not self._is_current_login_worker(origin_window):
            LOGGER.info("controller.complete_login.stale_result")
            return
        session, file_browser, login_result = cast(
            tuple[AuthSession, FileBrowserBackend, WebLoginResult], result
        )
        try:
            self._dependencies.web_login_coordinator.persist(session, login_result)
        except Exception:
            # Parity with validation failures: a credential that cannot be saved
            # means no usable session, so the window stays open for a retry.
            LOGGER.warning("controller.complete_login.persist_failed")
            self._retry_login_after_failure(origin_window)
            return
        self._main_window.set_auth_session(session)
        self._main_window.set_file_browser(file_browser)
        self._main_window.show()
        if origin_window is not None:
            origin_window.close()
        self._login_window = None
        LOGGER.info("controller.complete_login.success")

    def _on_login_web_login_error(self) -> None:
        LOGGER.info("controller.complete_login.web_login_error")
        self._retry_login_after_failure(self._login_worker_origin())

    def _on_login_failed(self) -> None:
        LOGGER.info("controller.complete_login.failed")
        self._retry_login_after_failure(self._login_worker_origin())

    def _retry_login_after_failure(self, origin_window: LoginWindowBoundary | None) -> None:
        """Show the failure and re-arm capture so the same window can retry."""
        if not self._is_current_login_worker(origin_window):
            LOGGER.info("controller.complete_login.stale_result")
            return
        if origin_window is None:
            return
        origin_window.show_error("登录失败，请重试")
        origin_window.reset_capture()

    def _on_login_finished(self) -> None:
        thread = self.sender()
        if isinstance(thread, QThread):
            thread.deleteLater()
        if thread is not self._login_thread:
            # A run discarded by logout is winding down next to the new run;
            # clearing here would null the references of the current attempt.
            return
        self._login_worker = None
        self._login_thread = None

    def _cleanup_credential(self, label: str, action: Callable[[], None]) -> bool:
        """Run one credential cleanup with at most one retry; never raise to callers."""
        for attempt in (1, 2):
            try:
                action()
            except Exception:
                # Fixed fields only: store error text may carry cookie contents.
                # nosemgrep: python-logger-credential-disclosure
                LOGGER.warning(
                    "controller.logout.credential_cleanup_failed item=%s attempt=%s",
                    label,
                    attempt,
                )
                continue
            return True
        return False

    def logout(self) -> None:
        """Clear the current session and the browser login state, then return to login.

        The previous backend carries the old account's cookie, and the embedded
        browser keeps the official page logged in. Both have to go, or the next
        login window opens already authenticated and never reports a new login.
        """
        if not self._accepting:
            LOGGER.debug("controller.logout.rejected_closing")
            return
        session = self._main_window.auth_session()
        LOGGER.info("controller.logout.start has_session=%s", session is not None)
        # Invalidate in-flight restore/login results of the old session.
        self._session_generation += 1
        if self._login_thread is not None:
            # The discarded window's worker keeps running; its result is dropped by
            # the origin check rather than waited on, which would block the GUI.
            LOGGER.info("controller.logout.login_pending")

        login_window = self._login_window
        # Clear the reference before closing: the finished handler quits the app
        # when the login window closes while the main window is hidden, and logout
        # is expected to survive that close.
        self._login_window = None
        if login_window is not None:
            login_window.close()

        self._main_window.detach_file_browser()
        if session is not None:
            credential_store = self._dependencies.credential_store
            cookie_cleared = self._cleanup_credential(
                "cookie",
                lambda: credential_store.delete_session_cookie(session.account_id),
            )
            last_account_cleared = self._cleanup_credential(
                "last_account", credential_store.delete_last_account_id
            )
            # Restore needs both the id and its cookie, so either deletion is
            # enough. If both stores fail, neutralize one entry instead.
            if not cookie_cleared and not last_account_cleared:
                resolved = self._cleanup_credential(
                    "last_account_sentinel",
                    lambda: credential_store.save_last_account_id(_LOGGED_OUT_SENTINEL),
                ) or self._cleanup_credential(
                    "cookie_neutralize",
                    lambda: credential_store.save_session_cookie(session.account_id, ""),
                )
                if not resolved:
                    LOGGER.error("controller.logout.credential_cleanup_unresolved")
        self._main_window.clear_auth_session()
        self.prompt_login()
        LOGGER.info("controller.logout.complete")

    def _on_login_window_finished(self, _result: int) -> None:
        LOGGER.info("controller.login_window.finished")
        login_window = self._login_window
        if login_window is None:
            return
        self._login_window = None
        if not self._main_window.isVisible():
            LOGGER.info("controller.login_window.closed_before_login")
            # ``finished`` is emitted synchronously from ``LoginWindow.closeEvent``,
            # which has just posted the WebEngine page's DeferredDelete. Calling
            # ``app.quit()`` here tears the profile down while that page still
            # exists (SIGSEGV on macOS), so the quit runs on the next event-loop
            # turn, after the posted deletions. The ``_login_window is None``
            # guard above keeps a second ``finished`` from scheduling another.
            QTimer.singleShot(0, self._quit_application)
