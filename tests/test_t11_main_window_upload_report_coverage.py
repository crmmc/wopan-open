"""T11 coverage gaps in MainWindow upload reporting and login flows."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication
from t11_coverage_helpers import info_bar_spy
from test_main_window_workers import WorkerFileBrowser

import openwopan.ui.main_window as main_window_module
from openwopan.tasks.transfer_record import TransferRecord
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


def test_announce_batch_upload_toasts_single_item_only(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = info_bar_spy(monkeypatch)
    window = MainWindow()
    item = _item("one")

    window._announce_batch_upload([item])
    assert calls == [("success", "上传完成", "one.txt")]

    window._announce_batch_upload([item, _item("two")])
    assert len(calls) == 1


def test_discard_pending_upload_reports_stops_timer(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    timer = window._ensure_upload_refresh_timer()
    timer.start(window.UPLOAD_REFRESH_DEBOUNCE_MS)
    window._pending_upload_visibility = [_item()]
    window._upload_refresh_pending = True

    window._discard_pending_upload_reports("refresh_failed")

    assert window._pending_upload_visibility == []
    assert window._upload_refresh_pending is False
    assert not timer.isActive()


def test_report_upload_visibility_sliced_reports_chunks(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.UPLOAD_REPORT_CHUNK_SIZE = 1
    statuses: list[str] = []
    original = window._set_status
    monkeypatch.setattr(
        window,
        "_set_status",
        lambda message: (statuses.append(message), original(message))[0],
    )
    items = [_item("a"), _item("b")]
    remaining = list(items)
    index = main_window_module._VisibilityIndex.from_items(items)

    window._report_upload_visibility_sliced(remaining, True, list(items), index)
    qapp.processEvents()

    assert remaining == []
    assert statuses == ["上传完成：a.txt", "上传完成：b.txt"]


def test_upload_failed_for_removal_requested_row_cancels(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    record = _add_row(window, "upload-1", status="等待中")
    window._upload_removal_requested.add("upload-1")

    window._on_upload_failed("boom", task_id="upload-1")

    assert record.status == "已取消"
    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert "upload-1" not in window._upload_removal_requested
    assert window.status_message() != "上传失败：boom"


def test_upload_failed_stale_generation_is_ignored(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = info_bar_spy(monkeypatch)
    window = MainWindow(WorkerFileBrowser())
    record = _add_row(window, "upload-1", status="上传中")
    record.start_retry()
    status = window.status_message()

    window._on_upload_failed("boom", task_id="upload-1", generation=0)

    assert record.status == "上传中"
    assert record.error == ""
    assert calls == []
    assert window.status_message() == status


def test_upload_login_required_for_removal_requested_row_cancels(
    qapp: QApplication,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    record = _add_row(window, "upload-1", status="等待中")
    window._upload_removal_requested.add("upload-1")
    messages: list[str] = []
    window.login_required.connect(messages.append)

    window._on_upload_login_required("expired", task_id="upload-1")

    assert record.status == "已取消"
    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert messages == ["expired"]
    assert window.status_message() == "expired"


def test_login_required_skips_active_folder_child_and_fails_queued(
    qapp: QApplication,
) -> None:
    class FolderLoginBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.cancelled: list[str] = []

        def upload_records(self):
            return (
                SimpleNamespace(task_id="active", status="上传中"),
                SimpleNamespace(task_id="queued", status="等待中"),
            )

        def cancel_upload(self, task_id: str, *, cleanup: bool = True) -> bool:
            self.cancelled.append(task_id)
            return True

    browser = FolderLoginBrowser()
    window = MainWindow(browser)
    records = {
        task_id: _add_row(window, task_id, status="上传中")
        for task_id in ("failed", "active", "queued")
    }
    window._folder_upload_record_id = "batch-root"
    window._folder_upload_child_ids = {"failed", "active", "queued"}
    window._folder_children_registered = True
    window._folder_upload_target_dir_id = ROOT_DIRECTORY_ID

    window._on_upload_login_required("登录已过期，请重新登录", task_id="failed")

    assert records["failed"].status == "失败"
    assert records["failed"].error == "登录已过期，请重新登录"
    assert records["active"].status == "上传中"
    assert "active" not in browser.cancelled
    assert records["queued"].status == "失败"
    assert records["queued"].error == "登录已过期，请重新登录"
    assert browser.cancelled == ["queued"]
    assert window._folder_upload_record_id is None
    assert window._folder_upload_child_ids == set()
    assert window._folder_login_stopped is True


def test_cancel_upload_registration_handles_missing_and_key_error(
    qapp: QApplication,
) -> None:
    class NoCancelBrowser(WorkerFileBrowser):
        cancel_upload = None

    assert MainWindow(NoCancelBrowser())._cancel_upload_registration("upload-1") is None

    class KeyErrorBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.cancelled: list[str] = []

        def cancel_upload(self, task_id: str, *, cleanup: bool = True) -> bool:
            self.cancelled.append(task_id)
            raise KeyError(task_id)

    browser = KeyErrorBrowser()
    window = MainWindow(browser)

    assert window._cancel_upload_registration("upload-2") is None
    assert browser.cancelled == ["upload-2"]


def test_apply_record_update_returns_none_for_missing_identity(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())

    assert window._apply_record_update("upload", None) is None
    assert window._apply_record_update("upload", "missing", account_id="acct") is None
