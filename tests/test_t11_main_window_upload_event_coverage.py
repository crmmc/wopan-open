"""T11 coverage gaps in MainWindow upload submission and event flows."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from t11_coverage_helpers import info_bar_spy
from test_main_window_workers import WorkerFileBrowser

from openwopan.app.file_browser import FileBrowserError, FileBrowserLoginRequiredError
from openwopan.tasks.transfer_record import TransferRecord
from openwopan.tasks.upload_types import UploadTaskEvent
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanItem, WopanItemKind


@pytest.fixture(autouse=True)
def _sync_window_threads(sync_threads: None) -> None:
    """Run window worker tasks synchronously."""


def _item(item_id: str = "uploaded-1", name: str | None = None) -> WopanItem:
    return WopanItem(
        item_id=item_id,
        name=name if name is not None else f"{item_id}.txt",
        kind=WopanItemKind.FILE,
        parent_id=ROOT_DIRECTORY_ID,
        download_id=f"fid-{item_id}",
        size=1,
    )


def _add_row(
    window: MainWindow, task_id: str = "upload-1", *, status: str = "等待中"
) -> TransferRecord:
    record = TransferRecord(
        task_id=task_id,
        direction="upload",
        name=f"{task_id}.bin",
        size=1,
        target_path=Path(f"/tmp/{task_id}.bin"),
        upload_parent_id=ROOT_DIRECTORY_ID,
        upload_name=f"{task_id}.bin",
        upload_retryable=True,
        status=status,
    )
    window.transfer_interface.add_upload_record(record, render=False, persist=False)
    return record


def test_submit_upload_reports_missing_backend_support(qapp: QApplication) -> None:
    class NoSubmitBrowser(WorkerFileBrowser):
        submit_upload = None

    window = MainWindow(NoSubmitBrowser())

    window._submit_upload_task(ROOT_DIRECTORY_ID, Path("/tmp/a.bin"), "upload-1")

    assert window.status_message() == "当前后端不支持排队上传"
    assert "upload-1" not in window._unsettled_upload_ids


def test_submit_upload_login_required_fails_row_and_emits(qapp: QApplication) -> None:
    class SubmitLoginBrowser(WorkerFileBrowser):
        def submit_upload(self, *args: object, **kwargs: object) -> str:
            raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    window = MainWindow(SubmitLoginBrowser())
    record = _add_row(window, "upload-1")
    messages: list[str] = []
    window.login_required.connect(messages.append)

    window._submit_upload_task(ROOT_DIRECTORY_ID, Path("/tmp/a.bin"), "upload-1")

    assert record.status == "失败"
    assert record.error == "登录已过期，请重新登录"
    assert messages == ["登录已过期，请重新登录"]
    assert window.status_message() == "登录已过期，请重新登录"


@pytest.mark.parametrize(
    ("error_factory", "expected_message"),
    [
        (lambda: FileBrowserError("boom"), "boom"),
        (lambda: ValueError("retired"), "上传任务已失效，请重新选择文件"),
    ],
    ids=["file-browser-error", "value-error"],
)
def test_submit_upload_errors_fail_row_and_report(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    error_factory,
    expected_message: str,
) -> None:
    class SubmitErrorBrowser(WorkerFileBrowser):
        def __init__(self, error: Exception) -> None:
            super().__init__()
            self.error = error

        def submit_upload(self, *args: object, **kwargs: object) -> str:
            raise self.error

    calls = info_bar_spy(monkeypatch)
    window = MainWindow(SubmitErrorBrowser(error_factory()))
    record = _add_row(window, "upload-1")

    window._submit_upload_task(ROOT_DIRECTORY_ID, Path("/tmp/a.bin"), "upload-1")

    assert record.status == "失败"
    assert record.error == expected_message
    assert window.status_message() == f"上传失败：{expected_message}"
    assert calls == [("error", "上传失败", expected_message)]


def test_upload_event_for_removal_requested_row_waits_for_terminal(
    qapp: QApplication,
) -> None:
    window = MainWindow(WorkerFileBrowser())
    record = _add_row(window, "upload-1", status="等待中")
    window._upload_removal_requested.add("upload-1")

    window._on_upload_event(
        UploadTaskEvent(task_id="upload-1", status="上传中", bytes_done=10, total_bytes=100)
    )

    assert "upload-1" in window._upload_removal_requested
    assert window.transfer_interface._find_record("upload", "upload-1") is record
    assert record.status == "等待中"
    assert record.bytes_done == 0


def test_upload_cancelled_event_updates_row_and_refreshes(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    record = _add_row(window, "upload-1", status="等待中")
    requested_before = len(browser.requested_parent_ids)

    window._on_upload_event(UploadTaskEvent(task_id="upload-1", status="已取消"))

    assert record.status == "已取消"
    assert browser.requested_parent_ids[requested_before:] == [ROOT_DIRECTORY_ID]


def test_upload_succeeded_for_removal_requested_row_removes_it(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    record = _add_row(window, "upload-1", status="等待中")
    window._upload_removal_requested.add("upload-1")
    requested_before = len(browser.requested_parent_ids)

    window._on_upload_succeeded(_item("uploaded"), task_id="upload-1")

    assert record.status == "已取消"
    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert "upload-1" not in window._upload_removal_requested
    assert browser.requested_parent_ids[requested_before:] == [ROOT_DIRECTORY_ID]


def test_upload_engine_records_without_backend_is_empty(qapp: QApplication) -> None:
    window = MainWindow()

    assert window._upload_engine_records() == ()


def test_schedule_upload_refresh_after_terminal_paths(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())

    window._schedule_upload_refresh_after_terminal()
    assert window._upload_refresh_timer is None

    window._pending_upload_visibility = [_item()]
    window._track_enqueued_upload("upload-pending")
    window._schedule_upload_refresh_after_terminal()

    timer = window._upload_refresh_timer
    assert timer is not None
    assert timer.isActive()
    timer.stop()


def test_upload_success_stale_generation_is_ignored(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    record = _add_row(window, "upload-1", status="上传中")
    record.start_retry()
    status = window.status_message()

    window._on_upload_succeeded(_item("uploaded"), task_id="upload-1", generation=0)

    assert record.status == "上传中"
    assert window._pending_upload_visibility == []
    assert window.status_message() == status


def test_begin_upload_enqueue_batch_is_idempotent(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())

    window._begin_upload_enqueue_batch()
    window._begin_upload_enqueue_batch()

    assert window._enqueue_batch_held is True
    assert window.transfer_interface._batch_depth == 1
    window._end_upload_enqueue_batch()
    assert window._enqueue_batch_held is False
    assert window.transfer_interface._batch_depth == 0
