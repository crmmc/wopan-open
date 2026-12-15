"""T11 coverage gaps in MainWindow upload removal and folder cancellation."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication
from test_main_window_workers import WorkerFileBrowser

import openwopan.ui.main_window as main_window_module
from openwopan.tasks.transfer_record import TransferRecord
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanItem, WopanItemKind


@pytest.fixture(autouse=True)
def _sync_window_threads(sync_threads: None) -> None:
    """Run window worker tasks synchronously."""


def _add_row(
    window: MainWindow,
    task_id: str = "upload-1",
    *,
    status: str = "上传中",
    target_path: Path | None = None,
) -> TransferRecord:
    record = TransferRecord(
        task_id=task_id,
        direction="upload",
        name=f"{task_id}.bin",
        size=1,
        target_path=target_path if target_path is not None else Path(f"/tmp/{task_id}.bin"),
        upload_parent_id=ROOT_DIRECTORY_ID,
        upload_name=f"{task_id}.bin",
        upload_retryable=True,
        status=status,
    )
    window.transfer_interface.add_upload_record(record, render=False, persist=False)
    return record


class SnapshotBrowser(WorkerFileBrowser):
    def __init__(self, statuses: dict[str, str]) -> None:
        super().__init__()
        self._statuses = statuses

    def upload_records(self):
        return tuple(
            SimpleNamespace(task_id=task_id, status=status)
            for task_id, status in self._statuses.items()
        )


def test_remove_upload_task_without_engine_support_removes_row(qapp: QApplication) -> None:
    class NoRemoveBrowser(WorkerFileBrowser):
        remove_upload_task = None
        discard_upload_task = None

    browser = NoRemoveBrowser()
    window = MainWindow(browser)
    _add_row(window, "upload-1", status="等待中")

    window._remove_upload_task("upload-1")

    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert "upload-1" not in window._upload_removal_requested


def test_remove_upload_task_key_error_still_completes(qapp: QApplication) -> None:
    class RemoveKeyErrorBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.remove_calls: list[str] = []

        def remove_upload_task(self, task_id: str, *, timeout: float = 5.0) -> bool:
            self.remove_calls.append(task_id)
            raise KeyError(task_id)

    browser = RemoveKeyErrorBrowser()
    window = MainWindow(browser)
    _add_row(window, "upload-1", status="等待中")

    window._remove_upload_task("upload-1")

    assert browser.remove_calls == ["upload-1"]
    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert "upload-1" not in window._upload_removal_requested
    assert not window._tasks.busy("download_operation")


def test_upload_engine_status_reads_snapshots(qapp: QApplication) -> None:
    window = MainWindow(SnapshotBrowser({"u-found": "上传中", "u-other": "等待中"}))

    assert window._upload_engine_status("u-found") == "上传中"
    assert window._upload_engine_status("u-missing") is None


def test_cancel_folder_upload_active_child_handles_key_error(qapp: QApplication) -> None:
    class ActiveCancelBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.cancelled: list[str] = []

        def upload_records(self):
            return (SimpleNamespace(task_id="active", status="上传中"),)

        def cancel_upload(self, task_id: str, *, cleanup: bool = True) -> bool:
            self.cancelled.append(task_id)
            raise KeyError(task_id)

    browser = ActiveCancelBrowser()
    window = MainWindow(browser)
    window._folder_upload_record_id = "batch-root"
    window._folder_upload_child_ids = {"active"}
    prepare_cancel = threading.Event()
    window._folder_prepare_cancel = prepare_cancel

    window._cancel_folder_upload()

    assert prepare_cancel.is_set()
    assert browser.cancelled == ["active"]
    assert "active" in window._upload_removal_requested
    assert "batch-root" in window._upload_removal_requested
    assert window._folder_upload_record_id == "batch-root"
    assert window.status_message() == "正在停止文件夹上传；已创建的云端内容不会自动删除"


def test_cancel_folder_upload_active_child_without_cancel_callable(qapp: QApplication) -> None:
    class NoCancelActiveBrowser(WorkerFileBrowser):
        cancel_upload = None

        def upload_records(self):
            return (SimpleNamespace(task_id="active", status="上传中"),)

    window = MainWindow(NoCancelActiveBrowser())
    window._folder_upload_record_id = "batch-root"
    window._folder_upload_child_ids = {"active"}

    window._cancel_folder_upload()

    assert "active" in window._upload_removal_requested
    assert "batch-root" in window._upload_removal_requested
    assert window._folder_upload_record_id == "batch-root"


def test_cancel_folder_upload_finishes_without_active_children(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window._folder_upload_record_id = "batch-root"
    window._folder_upload_child_ids = set()
    window._folder_children_registered = True
    window._folder_upload_target_dir_id = None

    window._cancel_folder_upload()

    assert window._folder_upload_record_id is None
    assert window._folder_children_registered is False
    assert "batch-root" not in window._upload_removal_requested
    assert window.status_message() == "正在停止文件夹上传；已创建的云端内容不会自动删除"


def test_download_operation_upload_remove_failure_keeps_row(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    record = _add_row(window, "upload-1", status="等待中")

    window._on_download_operation_succeeded(
        ("upload-remove", "upload-1", "remove_upload_failed")
    )

    assert window.transfer_interface._find_record("upload", "upload-1") is record
    assert "upload-1" not in window._upload_removal_requested
    assert window.status_message() == "正在停止上传；已发出的请求可能仍会在云端完成"


def test_download_recovery_failure_normalizes_non_terminal_rows_only(
    qapp: QApplication,
) -> None:
    window = MainWindow(WorkerFileBrowser())
    terminal = TransferRecord(
        task_id="download-done",
        direction="download",
        name="done.bin",
        size=1,
        target_path=Path("/tmp/done.bin"),
        status="已完成",
    )
    active = TransferRecord(
        task_id="download-active",
        direction="download",
        name="active.bin",
        size=1,
        target_path=Path("/tmp/active.bin"),
        status="下载中",
    )
    window.transfer_interface.add_download_record(terminal, render=False, persist=False)
    window.transfer_interface.add_download_record(active, render=False, persist=False)

    window._on_download_recovery_failed("boom")

    assert terminal.status == "已完成"
    assert active.status == "已暂停"
    assert active.can_resume is True
    assert active.error == "恢复下载任务失败：boom"
    assert window.status_message() == "恢复下载任务失败：boom"
    assert window._download_recovery_failed is True


def test_visibility_index_matches_download_id(qapp: QApplication) -> None:
    listed = WopanItem(
        item_id="id-1",
        name="a.txt",
        kind=WopanItemKind.FILE,
        parent_id=ROOT_DIRECTORY_ID,
        download_id="fid-match",
        size=1,
    )
    index = main_window_module._VisibilityIndex.from_items([listed])
    renamed = WopanItem(
        item_id="id-2",
        name="renamed.txt",
        kind=WopanItemKind.FILE,
        parent_id=ROOT_DIRECTORY_ID,
        download_id="fid-match",
        size=1,
    )
    other = WopanItem(
        item_id="id-3",
        name="other.txt",
        kind=WopanItemKind.FILE,
        parent_id=ROOT_DIRECTORY_ID,
        download_id="fid-other",
        size=1,
    )

    assert index.contains(renamed) is True
    assert index.contains(other) is False
