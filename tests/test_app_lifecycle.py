"""T10 lifecycle acceptance: first window, account switch, async close."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import pytest
from lifecycle_doubles import (
    BlockingRestore,
    FailingStore,
    FakeLifecycleBrowser,
    PaintWindow,
    SpyPersistence,
    download_item,
    make_controller,
    pump_until,
    start_stalled_download,
    upload_recovery_row,
)
from PySide6.QtCore import QThread, QTimer
from PySide6.QtWidgets import QApplication

import openwopan.app.shutdown as shutdown_module
import openwopan.ui.main_window as main_window_module
from openwopan.app.transfer_history import TransferHistoryAdapter
from openwopan.auth.session import AuthSession
from openwopan.auth.web_login import RestoredWebLogin
from openwopan.storage.transfer_records import TransferRecordStore
from openwopan.tasks.scheduler import DownloadTaskEvent
from openwopan.tasks.transfer_record import TransferRecord
from openwopan.tasks.upload_types import UploadTaskEvent
from openwopan.ui.main_window import MainWindow


def test_first_window_paints_and_responds_while_restore_is_blocked(
    qapp: QApplication,
) -> None:
    coordinator = BlockingRestore(None)
    window = PaintWindow()
    controller, login = make_controller(window, coordinator)
    controller.start()
    try:
        assert pump_until(qapp, coordinator.entered.is_set, 2.0)
        assert window.isVisible()
        assert login.shown is False
        assert window.grab().width() > 0
        qapp.processEvents()
        assert window.paint_events >= 1

        search_bar = window.file_interface.search_bar
        search_bar.setText("probe")
        combo = window.file_interface.type_filter_combo
        combo.setCurrentText("仅文件夹")
        qapp.processEvents()
        assert search_bar.text() == "probe"
        assert combo.currentText() == "仅文件夹"

        assert window.displayed_items() == ()
        assert window.file_interface.file_table.rowCount() == 0
        assert window.transfer_interface.upload_records == []
        assert window.transfer_interface.download_records == []
        assert window.auth_session() is None
        assert window.windowTitle() == "OpenWoPan"
        assert window.status_message() == "请先登录"
    finally:
        coordinator.release.set()
    assert pump_until(qapp, lambda: controller._restore_thread is None)
    assert login.shown is True
    assert window.isVisible() is False
    assert window.auth_session() is None


def test_account_switch_clears_old_transfer_rows_but_keeps_history(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    store = TransferRecordStore(tmp_path / "records.sqlite3")
    now = time.time()
    TransferHistoryAdapter(store).save_record(
        TransferRecord(
            task_id="old-row",
            direction="download",
            name="old.bin",
            size=1,
            status="已完成",
            created_at_epoch=now,
            updated_at_epoch=now,
        )
    )
    window = MainWindow(FakeLifecycleBrowser(), transfer_record_store=store)
    window.set_auth_session(AuthSession(account_id="account-a", display_name="A"))
    window.set_file_browser(FakeLifecycleBrowser())
    window._create_download_record(download_item(), tmp_path / "a.bin", task_id="a-download")
    assert window.transfer_interface.download_records

    window.detach_file_browser()
    window.clear_auth_session()

    assert window.transfer_interface.download_records == []
    assert window.transfer_interface.upload_records == []
    assert window.transfer_interface.download_table.rowCount() == 0
    assert window.transfer_interface.upload_table.rowCount() == 0
    assert window._pending_download_events == {}
    assert window._download_task_accounts == {}
    assert window._tasks.busy("backend_close") is False
    assert ("download", "old-row") in {(r.direction, r.task_id) for r in store.load_all()}

    window.set_auth_session(AuthSession(account_id="account-b", display_name="B"))
    window.set_file_browser(FakeLifecycleBrowser())
    assert window.transfer_interface.download_records == []
    window._create_download_record(
        download_item("f2", "b.bin"), tmp_path / "b.bin", task_id="b-download"
    )
    rows = window.transfer_interface.download_records
    assert [row.task_id for row in rows] == ["b-download"]
    assert rows[0].account_id == "account-b"
    store.close()


def test_close_is_async_and_leaves_no_unreclaimed_threads(
    qapp: QApplication, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=shutdown_module.LOGGER.name)
    setup = start_stalled_download(tmp_path)
    window = MainWindow(setup.browser)
    window._create_download_record(
        download_item("f1", "stalled.bin"), setup.local_path, task_id=setup.task_id
    )

    gaps: list[float] = []
    last = [time.monotonic()]

    def beat() -> None:
        now = time.monotonic()
        gaps.append(now - last[0])
        last[0] = now

    try:
        assert pump_until(qapp, setup.source.partial_sent.is_set, 2.0)
        assert pump_until(
            qapp, lambda: setup.partial.exists() and setup.partial.stat().st_size > 0, 2.0
        )
        timer = QTimer()
        timer.setInterval(16)
        timer.timeout.connect(beat)
        timer.start()
        started = time.monotonic()
        window.close()
        close_call_ms = (time.monotonic() - started) * 1000
        assert close_call_ms < 50
        assert pump_until(qapp, lambda: window._shutdown_complete, 1.0)
        total_ms = (time.monotonic() - started) * 1000
        timer.stop()

        assert total_ms < 1000
        assert setup.browser.close_calls == [False]
        assert window._tasks.active_count() == 0
        assert "shutdown.complete timed_out=False" in caplog.text
        assert "shutdown.timeout" not in caplog.text
        assert max(gaps, default=0.0) < 0.2
        state = setup.store.load(setup.task_id)
        assert state is not None and state.status == "已暂停"
        for child in window.findChildren(QThread):
            try:
                assert not child.isRunning()
            except RuntimeError:
                pass
        app_prefixes = (
            "directory-read",
            "upload-worker",
            "progress-hub",
            "transfer-history-writer",
            "ThreadPoolExecutor-",
        )

        def app_threads() -> list[str]:
            return [
                thread.name
                for thread in threading.enumerate()
                if thread.name.startswith(app_prefixes)
            ]

        assert pump_until(qapp, lambda: not app_threads(), 1.0)
        assert app_threads() == []
        print(
            f"close_transfer_timing close_call_ms={close_call_ms:.2f} "
            f"shutdown_total_ms={total_ms:.2f} "
            f"max_gui_gap_ms={max(gaps, default=0.0) * 1000:.2f} "
            f"heartbeat_samples={len(gaps)} runner_active={window._tasks.active_count()} "
            f"app_threads={app_threads()} timed_out=False"
        )
    finally:
        setup.source.close()
        setup.client.close()
        setup.scheduler.close(wait=True)


def test_close_flush_failure_is_logged_and_does_not_hang(
    qapp: QApplication, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = FailingStore(tmp_path / "records.sqlite3")
    window = MainWindow(FakeLifecycleBrowser(), transfer_record_store=store)
    window.transfer_interface.add_upload_record(
        TransferRecord(task_id="u-1", direction="upload", name="x.bin", size=1)
    )
    with caplog.at_level(logging.ERROR):
        window.close()
        assert pump_until(qapp, lambda: window._shutdown_complete)
    assert "transfer_history_flush_failed" in caplog.text
    assert "disk I/O error" in caplog.text
    assert "shutdown.history_flush_failed" in caplog.text
    store.close()


def test_engine_timeout_still_completes_close_and_logs(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    browser = FakeLifecycleBrowser()
    browser.active_transfers = True
    window = MainWindow(browser)
    monkeypatch.setattr(main_window_module, "SHUTDOWN_TIMEOUT_MS", 50)
    with caplog.at_level(logging.WARNING, logger=shutdown_module.LOGGER.name):
        window.close()
        assert pump_until(qapp, lambda: window._shutdown_complete)
    assert "shutdown.timeout pending=engine_activity" in caplog.text
    assert window._tasks.active_count() == 0


def test_close_writes_no_more_and_restart_recovers_once(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    upload_row = upload_recovery_row(tmp_path)
    browser = FakeLifecycleBrowser()
    browser.recovered["upload"] = (upload_row,)
    window = MainWindow(browser)
    window.set_file_browser(browser)
    assert [r.task_id for r in window.transfer_interface.upload_records] == ["upload-9"]
    assert browser.recover_counts["upload"] == 1
    spy = SpyPersistence()
    window._transfer_history = spy  # type: ignore[assignment]
    window.transfer_interface._persistence = spy

    window.close()
    assert pump_until(qapp, lambda: window._shutdown_complete)
    window._on_download_event(
        DownloadTaskEvent(task_id="late", status="下载中", bytes_done=10, total_bytes=100)
    )
    window._on_upload_event(UploadTaskEvent(task_id="late-upload", status="已完成"))
    assert spy.saves == [] and spy.progress == [] and spy.deletes == []
    assert spy.flush_calls == 1

    restarted = MainWindow(FakeLifecycleBrowser())
    restarted_browser = FakeLifecycleBrowser()
    restarted_browser.recovered["upload"] = (upload_row,)
    restarted.set_file_browser(restarted_browser)
    restarted.set_file_browser(restarted_browser)
    assert restarted_browser.recover_counts["upload"] == 1
    assert [row.task_id for row in restarted.transfer_interface.upload_records] == ["upload-9"]


def test_stale_restore_result_is_dropped_after_logout(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="openwopan.app.controller")
    restored = RestoredWebLogin(
        session=AuthSession(account_id="old-account"),
        cookie_header="cookie-header",
    )
    coordinator = BlockingRestore(restored)
    window = MainWindow()
    controller, login = make_controller(window, coordinator)
    controller.start()
    try:
        assert pump_until(qapp, coordinator.entered.is_set, 2.0)
        controller.logout()
        assert login.shown is True
    finally:
        coordinator.release.set()
    assert pump_until(qapp, lambda: controller._restore_thread is None)
    assert window.auth_session() is None
    assert window._file_browser is None
    assert "controller.restore.stale_result" in caplog.text


def test_window_close_stops_controller_commands(qapp: QApplication) -> None:
    window = MainWindow()
    controller, login = make_controller(window, BlockingRestore(None))
    window.close()
    assert pump_until(qapp, lambda: window._shutdown_complete)
    assert controller._accepting is False
    controller.start()
    controller.prompt_login()
    controller.complete_login("foo=bar")
    assert controller._restore_thread is None
    assert controller._login_thread is None
    assert login.shown is False
