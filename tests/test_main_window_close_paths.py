"""T10 main-window close/reset edge paths and backend shutdown hooks."""

from __future__ import annotations

import logging
import threading
from types import SimpleNamespace

import pytest
import shiboken6
from lifecycle_doubles import FakeLifecycleBrowser, SpyPersistence, pump_until
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QApplication

import openwopan.ui.main_window as main_window_module
from openwopan.auth.session import AuthSession
from openwopan.tasks.transfer_record import TransferRecord
from openwopan.ui.main_window import MainWindow
from openwopan.ui.search_window import SearchResultsWindow


class _FailingStopBrowser(FakeLifecycleBrowser):
    def close_downloads(self, *, wait: bool = True) -> None:
        raise RuntimeError("downloads stuck")

    def shutdown_transfer_sockets(self) -> None:
        raise RuntimeError("sockets stuck")


class _HubFailBrowser(FakeLifecycleBrowser):
    def close_event_hub(self, *, wait: bool = False) -> None:
        raise RuntimeError("hub stuck")


class _SocketTrackingBrowser(FakeLifecycleBrowser):
    def __init__(self) -> None:
        super().__init__()
        self.socket_shutdowns = 0

    def shutdown_transfer_sockets(self) -> None:
        self.socket_shutdowns += 1


class _DownloadOnlyCloseBrowser(_SocketTrackingBrowser):
    close_uploads = None


class _UploadOnlyCloseBrowser(_SocketTrackingBrowser):
    close_downloads = None


class _DetachCloseFailureBrowser(FakeLifecycleBrowser):
    def close_downloads(self, *, wait: bool = True) -> None:
        raise RuntimeError("close boom")


def test_close_sets_prepare_cancel_and_stops_upload_refresh_timer(
    qapp: QApplication,
) -> None:
    window = MainWindow(FakeLifecycleBrowser())
    cancel = threading.Event()
    window._folder_prepare_cancel = cancel
    timer = QTimer(window)
    timer.setInterval(60_000)
    timer.start()
    window._upload_refresh_timer = timer

    window.close()
    assert pump_until(qapp, lambda: window._shutdown_complete)

    assert cancel.is_set()
    assert timer.isActive() is False
    assert window._upload_refresh_timer is None


def test_close_logs_browser_stop_and_socket_errors(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    browser = _FailingStopBrowser()
    window = MainWindow(browser)
    with caplog.at_level(logging.ERROR, logger=main_window_module.LOGGER.name):
        window.close()
        assert pump_until(qapp, lambda: window._shutdown_complete)

    assert "main_window.close.close_downloads_failed" in caplog.text
    assert "main_window.close.shutdown_sockets_failed" in caplog.text
    assert browser.close_calls == [False]


def test_close_accepts_history_without_flush_and_logs_hub_close_failure(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    browser = _HubFailBrowser()
    window = MainWindow(browser)
    window._transfer_history = SimpleNamespace()  # type: ignore[assignment]
    with caplog.at_level(logging.ERROR, logger=main_window_module.LOGGER.name):
        window.close()
        assert pump_until(qapp, lambda: window._shutdown_complete)

    assert "main_window.close.hub_close_failed" in caplog.text
    assert "main_window.close.transfer_history_flush_failed" not in caplog.text


def test_session_reset_clears_upload_state_cancel_event_and_search_window(
    qapp: QApplication,
) -> None:
    window = MainWindow()
    window.set_auth_session(AuthSession(account_id="account-a", display_name="A"))
    window.transfer_interface.add_upload_record(
        TransferRecord(
            task_id="u-a",
            direction="upload",
            name="a.bin",
            size=1,
            status="已完成",
            account_id="account-a",
        )
    )
    window._upload_task_accounts["u-a"] = "account-a"
    window._upload_removal_requested.add("u-a")
    window._unsettled_upload_ids.add("u-a")
    cancel = threading.Event()
    window._folder_prepare_cancel = cancel
    search = SearchResultsWindow(
        lambda _keyword, _page, _size: [],
        lambda _directory_id: [],
    )
    window._search_window = search
    timer = QTimer(window)
    timer.setInterval(60_000)
    timer.start()
    window._upload_refresh_timer = timer

    window.detach_file_browser()

    assert window.transfer_interface.upload_records == []
    assert "u-a" not in window._upload_task_accounts
    assert "u-a" not in window._upload_removal_requested
    assert "u-a" not in window._unsettled_upload_ids
    assert cancel.is_set()
    assert window._search_window is None
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    assert shiboken6.isValid(search) is False
    assert timer.isActive() is False


def test_detach_closes_backend_with_partial_close_methods(
    qapp: QApplication, sync_threads: None
) -> None:
    download_only = _DownloadOnlyCloseBrowser()
    window = MainWindow()
    window.set_file_browser(download_only)
    window.detach_file_browser()

    assert download_only.close_calls == [False]
    assert download_only.socket_shutdowns == 1
    assert window._tasks.active_count() == 0

    upload_only = _UploadOnlyCloseBrowser()
    window2 = MainWindow()
    window2.set_file_browser(upload_only)
    window2.detach_file_browser()

    assert upload_only.close_calls == [False]
    assert upload_only.socket_shutdowns == 1
    assert window2._tasks.active_count() == 0

    for active_window in (window, window2):
        active_window.close()
        assert pump_until(qapp, lambda current=active_window: current._shutdown_complete)


def test_set_file_browser_swap_shuts_down_old_sockets(
    qapp: QApplication, sync_threads: None
) -> None:
    old = _SocketTrackingBrowser()
    new = FakeLifecycleBrowser()
    window = MainWindow()
    window.set_file_browser(old)
    window.set_file_browser(new)

    assert old.close_calls == [False, False]
    assert old.socket_shutdowns == 1
    assert window._file_browser is new

    window.close()
    assert pump_until(qapp, lambda: window._shutdown_complete)


def test_detach_logs_backend_close_failure(
    qapp: QApplication, sync_threads: None, caplog: pytest.LogCaptureFixture
) -> None:
    browser = _DetachCloseFailureBrowser()
    window = MainWindow()
    window.set_file_browser(browser)
    with caplog.at_level(logging.WARNING, logger=main_window_module.LOGGER.name):
        window.detach_file_browser()

    assert "main_window.detach.close_backend_failed error=close boom" in caplog.text
    assert window._file_browser is None


def test_set_file_browser_keeps_current_account_and_drops_other_rows(
    qapp: QApplication, sync_threads: None
) -> None:
    window = MainWindow()
    window.set_auth_session(AuthSession(account_id="account-a"))
    window.transfer_interface.add_upload_record(
        TransferRecord(
            task_id="u-old",
            direction="upload",
            name="old.bin",
            size=1,
            account_id="account-a",
        )
    )
    window.set_auth_session(AuthSession(account_id="account-b"))
    window.transfer_interface.add_upload_record(
        TransferRecord(
            task_id="u-new",
            direction="upload",
            name="new.bin",
            size=1,
            account_id="account-b",
        )
    )
    spy = SpyPersistence()
    window.transfer_interface._persistence = spy  # type: ignore[assignment]
    assert window.transfer_interface.update_record(
        "upload", "u-new", bytes_done=5, total_bytes=10, generation=0
    )
    assert ("upload", "u-new") in window.transfer_interface._persist_dirty

    window.set_file_browser(FakeLifecycleBrowser())

    assert [record.task_id for record in window.transfer_interface.upload_records] == [
        "u-new"
    ]
    assert window.transfer_interface._persist_dirty == {("upload", "u-new")}
    window.close()
    assert pump_until(qapp, lambda: window._shutdown_complete)


def test_refresh_cloud_usage_skips_when_usage_task_busy(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    window = MainWindow(FakeLifecycleBrowser())
    window.set_auth_session(AuthSession(account_id="account-a"))
    started = threading.Event()
    gate = threading.Event()

    def block() -> object:
        started.set()
        assert gate.wait(5)
        return object()

    assert window._tasks.run(
        "usage",
        block,
        on_succeeded=lambda _result: None,
        on_failed=lambda _message: None,
        on_login_required=lambda _message: None,
    )
    assert pump_until(qapp, started.is_set)
    with caplog.at_level(logging.DEBUG, logger=main_window_module.LOGGER.name):
        window.refresh_cloud_usage()
    assert "main_window.cloud_usage.refresh.skipped_busy" in caplog.text
    gate.set()
    assert pump_until(qapp, lambda: not window._tasks.busy("usage"))
    window.close()
    assert pump_until(qapp, lambda: window._shutdown_complete)
