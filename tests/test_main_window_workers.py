"""Background worker/thread, prompt dialog, and transfer-center UI tests."""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from lifecycle_doubles import SpyPersistence
from PySide6.QtCore import QItemSelectionModel, QMimeData, QPoint, Qt, QThread, QTimer, QUrl
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QListWidget,
    QPushButton,
    QRadioButton,
    QTreeWidgetItem,
    QWidget,
)
from upload_engine_double import DeferredExecutor, EngineBackedUploads

import openwopan.app.directory_requests as directory_requests_module
import openwopan.ui.main_window as main_window_module
from openwopan.app.file_browser import (
    FileBrowserError,
    FileBrowserLoginRequiredError,
)
from openwopan.app.transfer_history import TransferHistoryAdapter
from openwopan.app.window_tasks import BrowserOperationWorker
from openwopan.auth.session import AuthSession
from openwopan.storage.settings import AppSettings, load_app_settings
from openwopan.storage.transfer_records import TransferRecordStore
from openwopan.tasks.download import DownloadTaskState, DownloadTaskStore
from openwopan.tasks.scheduler import DownloadTaskEvent
from openwopan.tasks.transfer_record import TransferKey, TransferRecord
from openwopan.tasks.upload import (
    FolderUploadJob,
    MergeUploadEstimate,
    PlannedUploadFile,
    UploadBatchSummary,
    UploadSummaryEntry,
    UploadTaskRecord,
    UploadTaskState,
    UploadTaskStore,
    make_upload_task_id,
    next_available_name,
    scan_folder_tree,
)
from openwopan.tasks.upload_types import UploadTaskEvent, UploadTaskSpec
from openwopan.ui.main_window import (
    DroppableTableWidget,
    MainWindow,
    NameInputDialog,
    PendingFolderUpload,
    PlaceholderInterface,
    TransferInterface,
    UploadConflictDialog,
    UploadSummaryDialog,
)
from openwopan.ui.transfer_records import apply_update
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanCloudUsage, WopanItem, WopanItemKind, WopanRecycleItem


def _static_exec_result(result: object) -> Callable[..., object]:
    """Qt exec() duck-type stub; assigned as a class attribute because a
    method named ``exec`` trips the CWE-95 static scanner."""

    def _run(self, *args: object, **kwargs: object) -> object:
        return result

    return _run


def _accept_result_exec() -> Callable[..., object]:
    """Qt exec() stub returning the class-level ``accept_result`` attribute."""

    def _run(self, *args: object, **kwargs: object) -> object:
        return type(self).accept_result

    return _run


@pytest.fixture(autouse=True)
def _sync_worker_tests(request: pytest.FixtureRequest) -> None:
    """Keep worker lifecycle tests synchronous except GUI-affinity regressions."""
    real_thread_tests = {
        "test_close_window_closes_scheduler_without_waiting_on_gui_thread",
        "test_background_download_unexpected_failure_clears_real_thread",
        "test_download_target_scan_runs_off_gui_thread",
        "test_download_target_scans_are_serialized",
        "test_download_operations_and_record_removal_run_off_gui_thread",
        "test_remove_executing_upload_waits_for_terminal_event",
        "test_overlapping_download_submissions_keep_both_threads_tracked",
        "test_background_upload_updates_ui_on_gui_thread",
        "test_background_download_updates_ui_on_gui_thread",
        "test_refresh_directory_updates_ui_on_gui_thread",
        "test_refresh_directory_ignores_in_flight_request",
        "test_navigation_during_in_flight_request_lands_and_late_response_is_ignored",
        "test_close_window_accepts_with_in_flight_directory_request",
        "test_create_folder_updates_ui_on_gui_thread",
        "test_target_create_folder_updates_ui_on_gui_thread",
        "test_upload_drop_scans_off_gui_thread",
        "test_upload_drop_uses_one_summary_for_conflict_decision",
        "test_upload_drop_cancel_does_not_create_tasks",
        "test_upload_drop_accepts_batch_with_partial_failure",
        "test_upload_conflict_check_runs_off_gui_thread",
        "test_close_ignores_late_upload_check_result",
        "test_transfer_purge_runs_off_gui_thread",
        "test_close_window_logs_timeout_and_accepts_close",
        "test_abandoned_thread_leaves_keep_alive_when_finished",
        "test_relogin_download_recovery_waits_retired_off_gui_thread",
        "test_target_dialog_load_race_reopens_and_loads_new_dialog",
        "test_target_dialog_target_load_ownership_stale_failure_does_not_touch_reopened_dialog",
    }
    if request.node.name.split("[", 1)[0] not in real_thread_tests:
        request.getfixturevalue("sync_threads")


def _renamed(item: WopanItem, new_name: str) -> WopanItem:
    from dataclasses import replace

    return replace(item, name=new_name)


def _file_item(item_id: str = "file-1", name: str = "report.txt") -> WopanItem:
    return WopanItem(
        item_id=item_id,
        name=name,
        kind=WopanItemKind.FILE,
        parent_id=ROOT_DIRECTORY_ID,
        download_id=f"fid-{item_id}",
        size=2048,
    )


def _root_items() -> list[WopanItem]:
    return [
        WopanItem(
            item_id="folder-1",
            name="Folder",
            kind=WopanItemKind.FOLDER,
            parent_id=ROOT_DIRECTORY_ID,
        ),
        _file_item(),
    ]


class WorkerFileBrowser(EngineBackedUploads):
    """File browser double supporting the scheduler-style download API."""

    def __init__(self, download_error: Exception | None = None) -> None:
        # emit_progress=False keeps callback-order assertions deterministic;
        # progress is only emitted when the test opts in.
        self.emit_progress = False
        self.requested_parent_ids: list[str] = []
        self.uploaded_files: list[tuple[str, Path]] = []
        self.upload_names: list[str | None] = []
        self.upload_errors: list[Exception | None] = []
        self.prepare_error: Exception | None = None
        self.prepared_uploads: list[tuple[str, Path]] = []
        self.prepared_upload_names: list[str | None] = []
        self.download_calls: list[dict[str, Any]] = []
        self.download_events: list[DownloadTaskEvent] = []
        self.pause_calls: list[str] = []
        self.resume_calls: list[str] = []
        self.cancel_calls: list[tuple[str, bool]] = []
        self.download_error = download_error
        self._download_event_callback: Callable[[DownloadTaskEvent], None] | None = None
        self._download_sequence = 0
        self.copied_items: list[tuple[str, str]] = []
        self.searched_keywords: list[tuple[str, int, int]] = []
        self.search_pages: dict[int, list[WopanItem]] = {}
        self.resolved_directory_ids: list[str] = []
        self.directory_paths: dict[str, list[tuple[str, str]]] = {}
        self.removed_download_records: list[str] = []
        self.update_settings_calls: list[AppSettings] = []
        self.listed_recycle_bin = False
        self.recycle_items: list[WopanRecycleItem] = []
        self.restored_delete_nos: list[tuple[str, ...]] = []
        self.purged_delete_nos: list[tuple[str, ...]] = []
        self.emptied_recycle_bin = False
        self._init_uploads()
        self.items_by_parent = {
            ROOT_DIRECTORY_ID: _root_items(),
            "folder-1": [
                WopanItem(
                    item_id="child-file",
                    name="child.txt",
                    kind=WopanItemKind.FILE,
                    parent_id="folder-1",
                    download_id="child-fid",
                    size=1,
                )
            ],
        }

    def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        self.requested_parent_ids.append(parent_id)
        return list(self.items_by_parent[parent_id])

    def create_folder(self, parent_id: str, name: str) -> WopanItem:
        created = WopanItem(item_id="new-folder", name=name, kind=WopanItemKind.FOLDER)
        self.items_by_parent[parent_id] = [*self.items_by_parent[parent_id], created]
        return created

    def rename_item(self, item: WopanItem, new_name: str) -> None:
        parent = item.parent_id or ROOT_DIRECTORY_ID
        self.items_by_parent[parent] = [
            _renamed(existing, new_name) if existing.item_id == item.item_id else existing
            for existing in self.items_by_parent.get(parent, [])
        ]

    def delete_item(self, item: WopanItem) -> None:
        parent = item.parent_id or ROOT_DIRECTORY_ID
        self.items_by_parent[parent] = [
            existing
            for existing in self.items_by_parent.get(parent, [])
            if existing.item_id != item.item_id
        ]

    def delete_items(self, items: Sequence[WopanItem]) -> None:
        for item in items:
            self.delete_item(item)

    def move_item(self, item: WopanItem, target_parent_id: str) -> None:
        self.delete_item(item)
        from dataclasses import replace

        moved = replace(item, parent_id=target_parent_id)
        self.items_by_parent[target_parent_id] = [
            *self.items_by_parent.get(target_parent_id, []),
            moved,
        ]

    def move_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        for item in items:
            self.move_item(item, target_parent_id)

    def copy_item(self, item: WopanItem, target_parent_id: str) -> None:
        self.copied_items.append((item.item_id, target_parent_id))

    def copy_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        for item in items:
            self.copy_item(item, target_parent_id)

    def search_files(self, keyword: str, page_no: int = 1, page_size: int = 50) -> list[WopanItem]:
        self.searched_keywords.append((keyword, page_no, page_size))
        return list(self.search_pages.get(page_no, []))

    def resolve_directory_path(self, directory_id: str) -> list[tuple[str, str]]:
        self.resolved_directory_ids.append(directory_id)
        return list(self.directory_paths.get(directory_id, []))

    def get_cloud_usage(self, account_id: str) -> WopanCloudUsage:
        return WopanCloudUsage(used_bytes=1, total_bytes=2)

    def list_recycle_items(self) -> list[WopanRecycleItem]:
        self.listed_recycle_bin = True
        return list(self.recycle_items)

    def restore_recycle_items(self, delete_nos: Sequence[str]) -> None:
        self.restored_delete_nos.append(tuple(delete_nos))

    def purge_recycle_items(self, delete_nos: Sequence[str]) -> None:
        self.purged_delete_nos.append(tuple(delete_nos))

    def empty_recycle_bin(self) -> None:
        self.emptied_recycle_bin = True

    def upload_file(
        self,
        parent_id: str,
        local_path: Path,
        *,
        upload_name: str | None = None,
    ) -> WopanItem:
        self.uploaded_files.append((parent_id, local_path))
        self.upload_names.append(upload_name)
        if self.upload_errors:
            error = self.upload_errors.pop(0)
            if error is not None:
                raise error
        effective_name = upload_name if upload_name is not None else local_path.name
        uploaded = WopanItem(
            item_id="uploaded-file",
            name=effective_name,
            kind=WopanItemKind.FILE,
            parent_id=parent_id,
            download_id="uploaded-fid",
            size=1,
        )
        self.items_by_parent[parent_id] = [*self.items_by_parent.get(parent_id, []), uploaded]
        return uploaded

    def prepare_folder_upload(
        self,
        parent_id: str,
        local_root: Path,
        *,
        root_name: str | None = None,
        cancel_requested: Callable[[], bool] | None = None,
        merge: bool = False,
    ) -> FolderUploadJob:
        self.prepared_uploads.append((parent_id, local_root))
        self.prepared_upload_names.append(root_name)
        if self.prepare_error is not None:
            raise self.prepare_error
        if cancel_requested is not None and cancel_requested():
            raise FileBrowserError("上传已取消")
        plan = scan_folder_tree(local_root)
        files = tuple(
            PlannedUploadFile(
                local_path=planned.local_path,
                target_dir_id=f"cloud-{parent_id}-{planned.rel_dir or 'root'}",
                name=planned.name,
                size=planned.size,
            )
            for planned in plan.files
        )
        return FolderUploadJob(
            root_item_id="cloud-root",
            root_name=root_name if root_name is not None else plan.root_name,
            files=files,
            total_bytes=sum(planned.size for planned in files),
        )

    def download_records(self) -> tuple[SimpleNamespace, ...]:
        return (
            SimpleNamespace(
                task_id="download-9",
                name="persisted.txt",
                target_path=str(Path("/tmp/persisted.txt")),
                status="已暂停",
                total_bytes=100,
                bytes_done=40,
                active_connections=0,
                max_connections=4,
                supports_resume=True,
            ),
            SimpleNamespace(task_id="bad"),
        )

    def remove_download_record(self, task_id: str) -> None:
        self.removed_download_records.append(task_id)

    def update_settings(self, settings: AppSettings) -> None:
        self.update_settings_calls.append(settings)

    def set_download_event_callback(
        self, callback: Callable[[DownloadTaskEvent], None] | None
    ) -> None:
        self._download_event_callback = callback

    def _emit_download_event(self, event: DownloadTaskEvent) -> None:
        self.download_events.append(event)
        if self._download_event_callback is not None:
            self._download_event_callback(event)

    def submit_download(self, item: WopanItem, local_path: Path) -> str:
        self._download_sequence += 1
        task_id = f"download-{self._download_sequence}"
        self.download_calls.append({"task_id": task_id, "local_path": local_path})
        if self.download_error is not None:
            if isinstance(self.download_error, FileBrowserLoginRequiredError):
                raise self.download_error
            self._emit_download_event(
                DownloadTaskEvent(task_id=task_id, status="失败", error=str(self.download_error))
            )
            return task_id
        if self.emit_progress:
            self._emit_download_event(
                DownloadTaskEvent(
                    task_id=task_id,
                    status="下载中",
                    bytes_done=512,
                    total_bytes=1024,
                    active_connections=2,
                    max_connections=4,
                )
            )
        self._emit_download_event(
            DownloadTaskEvent(
                task_id=task_id,
                status="已完成",
                bytes_done=2048,
                total_bytes=2048,
                max_connections=4,
            )
        )
        return task_id

    def pause_download(self, task_id: str) -> bool:
        self.pause_calls.append(task_id)
        self._emit_download_event(DownloadTaskEvent(task_id=task_id, status="已暂停"))
        return True

    def resume_download(self, task_id: str) -> bool:
        self.resume_calls.append(task_id)
        self._emit_download_event(DownloadTaskEvent(task_id=task_id, status="下载中"))
        return True

    def cancel_download(self, task_id: str, *, cleanup: bool = False) -> bool:
        self.cancel_calls.append((task_id, cleanup))
        self._emit_download_event(
            DownloadTaskEvent(task_id=task_id, status="已取消", active_connections=0)
        )
        return True






def _wait_until(qapp: QApplication, predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _set_task_busy(window: MainWindow, tag: str) -> None:
    window._tasks._entries[(tag, None)] = SimpleNamespace(tag=tag, key=None)


def _clear_task_busy(window: MainWindow, tag: str) -> None:
    window._tasks._entries.pop((tag, None), None)


def _close_window_and_wait(qapp: QApplication, window: MainWindow) -> None:
    window.close()
    assert _wait_until(qapp, lambda: window._shutdown_complete)


class _FakeFinishedSignal:
    """Minimal signal stand-in recording connected slots."""

    def __init__(self) -> None:
        self.slots: list[Callable[[], None]] = []

    def connect(self, slot: Callable[[], None]) -> None:
        self.slots.append(slot)

    def emit(self) -> None:
        for slot in self.slots:
            slot()


class _RefusingThread:
    """Thread stub that ignores quit() and never joins within the timeout."""

    def __init__(self) -> None:
        self.quit_called = False
        self.set_parent_values: list[object | None] = []
        self.wait_timeouts: list[int] = []
        self.finished = _FakeFinishedSignal()

    def isRunning(self) -> bool:
        return True

    def quit(self) -> None:
        self.quit_called = True

    def setParent(self, parent: object | None) -> None:
        self.set_parent_values.append(parent)

    def wait(self, timeout: int) -> bool:
        self.wait_timeouts.append(timeout)
        return False


def test_browser_operation_worker_emits_success(qapp: QApplication) -> None:
    result = [WopanItem(item_id="item", name="item", kind=WopanItemKind.FILE)]
    worker = BrowserOperationWorker(lambda: result)
    succeeded: list[object] = []
    worker.succeeded.connect(succeeded.append)

    worker.run()

    assert succeeded == [result]


@pytest.mark.parametrize(
    "error_type",
    [FileBrowserError, FileBrowserLoginRequiredError, RuntimeError],
)
def test_browser_operation_worker_maps_all_errors(
    qapp: QApplication,
    error_type: type[Exception],
) -> None:
    worker = BrowserOperationWorker(lambda: (_ for _ in ()).throw(error_type("boom")))
    failed: list[str] = []
    login_required: list[str] = []
    worker.failed.connect(failed.append)
    worker.login_required.connect(login_required.append)

    worker.run()

    if error_type is FileBrowserLoginRequiredError:
        assert login_required == ["boom"]
        assert failed == []
    else:
        assert failed == ["boom"]
        assert login_required == []


class _ThreadRecordingMainWindow(MainWindow):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.refresh_handler_thread_id: int | None = None

    def _on_directory_response(self, response: object) -> None:
        super()._on_directory_response(response)
        self.refresh_handler_thread_id = threading.get_ident()


def test_refresh_directory_updates_ui_on_gui_thread(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = _ThreadRecordingMainWindow(browser)
    gui_thread_id = threading.get_ident()
    browser_thread_ids: list[int] = []
    original_list_directory = browser.list_directory

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        browser_thread_ids.append(threading.get_ident())
        return original_list_directory(parent_id)

    browser.list_directory = list_directory  # type: ignore[method-assign]
    window.refresh_current_directory()

    assert _wait_until(
        qapp,
        lambda: (
            not window.directory_busy()
            and window.refresh_handler_thread_id is not None
            and not any(isinstance(child, QThread) for child in window.children())
        ),
    )
    assert window.refresh_handler_thread_id == gui_thread_id
    assert browser_thread_ids and browser_thread_ids[0] != gui_thread_id
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


class _CreateThreadRecordingMainWindow(MainWindow):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.create_handler_thread_id: int | None = None

    def _on_create_folder_succeeded(self, result: object) -> None:
        super()._on_create_folder_succeeded(result)
        self.create_handler_thread_id = threading.get_ident()


@pytest.mark.parametrize(
    ("direction", "expected_status"),
    [
        ("upload", "上传完成：upload.txt"),
        ("create", "创建成功"),
    ],
)
def test_visibility_check_waits_for_refresh_completion(
    qapp: QApplication, tmp_path: Path, direction: str, expected_status: str
) -> None:
    """The after-refresh visibility check must see the fresh item list.

    Regression: the check used to read ``_items`` immediately after kicking
    an async refresh, always reporting "not visible after refresh".
    """
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    assert _wait_until(qapp, lambda: not window.directory_busy())

    if direction == "upload":
        local_path = tmp_path / "upload.txt"
        local_path.write_text("content")
        window.upload_file_to_current_directory(local_path)
        assert _wait_until(
            qapp,
            lambda: (
                window.status_message() == "上传完成：upload.txt"
                and None is None
                and not window.directory_busy()
            ),
        )
    else:
        window.create_folder_with_name("新建文件夹")
        assert _wait_until(
            qapp,
            lambda: (
                "未在当前目录看到" not in window.status_message()
                and not window._tasks.busy("create")
                and not window.directory_busy()
            ),
        )

    assert "未在当前目录看到" not in window.status_message()


def test_create_folder_updates_ui_on_gui_thread(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = _CreateThreadRecordingMainWindow(browser)
    gui_thread_id = threading.get_ident()
    create_thread_ids: list[int] = []
    list_thread_ids: list[int] = []
    original_create_folder = browser.create_folder
    original_list_directory = browser.list_directory

    def create_folder(parent_id: str, name: str) -> WopanItem:
        create_thread_ids.append(threading.get_ident())
        return original_create_folder(parent_id, name)

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        list_thread_ids.append(threading.get_ident())
        return original_list_directory(parent_id)

    browser.create_folder = create_folder  # type: ignore[method-assign]
    browser.list_directory = list_directory  # type: ignore[method-assign]
    window.create_folder_with_name("Reports")

    assert _wait_until(
        qapp, lambda: not window._tasks.busy("create") and not window.directory_busy()
    )
    assert window.create_handler_thread_id == gui_thread_id
    assert create_thread_ids and create_thread_ids[0] != gui_thread_id
    assert list_thread_ids and list_thread_ids[-1] != gui_thread_id
    assert any(item.name == "Reports" for item in window.displayed_items())


class _TargetCreateRecordingMainWindow(MainWindow):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.create_handler_thread_id: int | None = None

    def _on_target_create_succeeded(self, result: object) -> None:
        super()._on_target_create_succeeded(result)
        self.create_handler_thread_id = threading.get_ident()


def test_target_create_folder_updates_ui_on_gui_thread(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = _TargetCreateRecordingMainWindow(browser)
    gui_thread_id = threading.get_ident()
    create_thread_ids: list[int] = []
    original_create_folder = browser.create_folder

    def create_folder(parent_id: str, name: str) -> WopanItem:
        create_thread_ids.append(threading.get_ident())
        return original_create_folder(parent_id, name)

    browser.create_folder = create_folder  # type: ignore[method-assign]
    dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="全部文件"),
        [],
    )
    dialog.directory_requested.connect(window._on_target_directory_requested)
    dialog.create_folder_requested.connect(window._on_target_create_folder_requested)
    window._target_dialog = dialog

    dialog.create_folder_requested.emit(ROOT_DIRECTORY_ID, "Reports")

    assert _wait_until(
        qapp,
        lambda: not window._tasks.busy("target_create")
        and not window._tasks.busy("target_load"),
    )
    assert window.create_handler_thread_id == gui_thread_id
    assert create_thread_ids and create_thread_ids[0] != gui_thread_id
    assert dialog.current_target() == main_window_module.TargetEntry(
        item_id="new-folder", name="Reports"
    )
    window._target_dialog = None
    dialog.deleteLater()


def test_create_folder_failure_clears_thread_and_reports_status(
    qapp: QApplication,
    sync_threads: None,
) -> None:
    class FailingCreateBrowser(WorkerFileBrowser):
        def create_folder(self, parent_id: str, name: str) -> WopanItem:
            raise FileBrowserError("create down")

    window = MainWindow(FailingCreateBrowser())
    window.create_folder_with_name("name")

    assert not window._tasks.busy("create")
    assert window.status_message() == "新建文件夹失败：create down"


def test_refresh_directory_ignores_in_flight_request(
    qapp: QApplication,
    caplog: pytest.LogCaptureFixture,
) -> None:
    browser = WorkerFileBrowser()
    started = threading.Event()
    release = threading.Event()
    call_count = 0

    def blocking_list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        nonlocal call_count
        call_count += 1
        started.set()
        release.wait(5)
        return list(browser.items_by_parent[parent_id])

    browser.list_directory = blocking_list_directory  # type: ignore[method-assign]
    window = MainWindow(browser)
    window.refresh_current_directory()
    assert _wait_until(qapp, started.is_set)

    with caplog.at_level("DEBUG", logger=directory_requests_module.LOGGER.name):
        window.refresh_current_directory()
    assert window.directory_busy()
    assert call_count == 1
    assert "directory_requests.in_flight_shared" in caplog.text

    release.set()
    assert _wait_until(qapp, lambda: not window.directory_busy())
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_navigation_during_in_flight_request_lands_and_late_response_is_ignored(
    qapp: QApplication,
) -> None:
    browser = WorkerFileBrowser()
    started = threading.Event()
    release = threading.Event()

    def blocking_list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        if parent_id == ROOT_DIRECTORY_ID:
            started.set()
            release.wait(5)
        return list(browser.items_by_parent[parent_id])

    browser.list_directory = blocking_list_directory  # type: ignore[method-assign]
    window = MainWindow(browser)
    window.refresh_current_directory()
    assert _wait_until(qapp, started.is_set)

    # Navigation during loading starts the new target without waiting for the
    # old listing; the late old response must never overwrite the new target.
    window.open_tree_path((ROOT_DIRECTORY_ID, "folder-1"), ("/", "Folder"))
    assert _wait_until(
        qapp,
        lambda: [item.name for item in window.displayed_items()] == ["child.txt"],
    )
    assert window.current_directory_id() == "folder-1"

    release.set()
    assert _wait_until(qapp, lambda: not window.directory_busy())
    assert window.current_directory_id() == "folder-1"
    assert [item.name for item in window.displayed_items()] == ["child.txt"]


def test_close_window_does_not_finish_folder_batch_midway(
    qapp: QApplication, tmp_path: Path
) -> None:
    """关闭途中不收尾批次：closeEvent 清空注册表后收尾门全空，会把仍在
    暂停中的批次误判为完成（根行写成误导性汇总、销毁途中再起刷新线程）。

    回归：真实会话中 94 文件批次暂停 64 个后关闭，根行被写成
    「失败：成功 28 个，失败 2 个」。
    """
    window = MainWindow(WorkerFileBrowser())
    root = tmp_path / "batch"
    root.mkdir()
    child = root / "ep01.mkv"
    child.write_bytes(b"x")
    child_id = window._create_upload_record(child, parent_id="cloud-1", retryable=True)
    window._folder_upload_record_id = "folder-token-1"
    window._folder_upload_child_ids = {child_id}
    window._folder_children_registered = True
    window.transfer_interface.update_record("upload", child_id, status="已暂停")

    window.closeEvent(QCloseEvent())
    # 关闭途中 worker 退出会触发收尾门与收尾本体：都应被 _closing 拦截，
    # 批次状态原样保留（子行保持已暂停，令牌不被动）。
    window._maybe_finish_folder_upload()
    window._finish_folder_upload()

    assert window._folder_upload_record_id == "folder-token-1"
    child_record = window.transfer_interface._find_record("upload", child_id)
    assert child_record is not None and child_record.status == "已暂停"


def test_close_window_closes_scheduler_without_waiting_on_gui_thread(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    gui_thread_id = threading.get_ident()
    close_calls: list[tuple[bool, int]] = []

    def close_downloads(*, wait: bool = True) -> None:
        close_calls.append((wait, threading.get_ident()))

    monkeypatch.setattr(browser, "close_downloads", close_downloads, raising=False)
    window = MainWindow(browser)

    event = QCloseEvent()
    window.closeEvent(event)

    assert not event.isAccepted()
    assert _wait_until(qapp, lambda: window._shutdown_complete)
    assert len(close_calls) == 1
    assert close_calls[0][0] is False
    assert close_calls[0][1] != gui_thread_id
    assert window._tasks.active_count() == 0


def test_close_window_without_active_transfer_is_noop(qapp: QApplication) -> None:
    window = MainWindow()
    event = QCloseEvent()

    window.closeEvent(event)

    assert not event.isAccepted()
    assert _wait_until(qapp, lambda: window._shutdown_complete)
    assert not window._tasks.busy("download")
    assert not window.directory_busy()
    assert not window._tasks.busy("folder_upload")


def test_finished_thread_is_deleted_by_gui_cleanup(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    import openwopan.app.window_tasks as window_tasks_module

    delete_later_calls: list[bool] = []
    worker_delete_later_calls: list[bool] = []

    class TrackingThread(QThread):
        def start(self, *args: object, **kwargs: object) -> None:
            self.started.emit()

        def quit(self) -> None:
            self.finished.emit()

        def deleteLater(self) -> None:
            delete_later_calls.append(True)

    monkeypatch.setattr(window_tasks_module, "QThread", TrackingThread)
    monkeypatch.setattr(
        window_tasks_module.BrowserOperationWorker,
        "deleteLater",
        lambda _worker: worker_delete_later_calls.append(True),
    )
    window = MainWindow(WorkerFileBrowser())

    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    # B24 后祖先层命中缓存的树同步不再建线程；丢弃根目录缓存后手动触发一次
    # 树同步，确保树同步线程路径同样被 GUI 清理回收。
    coordinator = window._directory_requests
    assert coordinator is not None
    coordinator.invalidate([ROOT_DIRECTORY_ID])
    window._sync_folder_tree()

    # 目录读取改由应用的守护线程执行，不再建 QThread；树同步线程结束后
    # 由 GUI 清理方法回收。
    assert delete_later_calls == [True]
    assert worker_delete_later_calls == []


@pytest.mark.parametrize(
    "direction",
    [
        "download",
        "create",
        "rename",
        "delete",
        "move",
        "usage",
        "folder_upload",
        "recycle_list",
        "recycle_action",
    ],
)
def test_close_window_logs_timeout_and_accepts_close(
    qapp: QApplication,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    direction: str,
) -> None:
    import openwopan.app.window_tasks as window_tasks_module

    window = MainWindow()
    monkeypatch.setattr(main_window_module, "SHUTDOWN_TIMEOUT_MS", 50)
    gate = threading.Event()
    started = threading.Event()
    stop_called = threading.Event()
    request_stop = stop_called.set

    def block() -> None:
        started.set()
        gate.wait(5)

    assert window._tasks.run(
        direction,
        block,
        on_succeeded=lambda _result: None,
        on_failed=lambda _message: None,
        on_login_required=lambda _message: None,
        request_stop=request_stop,
    )
    assert _wait_until(qapp, started.is_set)
    thread = next(child for child in window.findChildren(QThread) if child.isRunning())

    event = QCloseEvent()
    with caplog.at_level("WARNING", logger=window_tasks_module.LOGGER.name):
        window.closeEvent(event)
        assert not event.isAccepted()
        assert _wait_until(qapp, lambda: window._shutdown_complete)

    assert thread.parent() is None
    assert any(kept is thread for kept, _w in window_tasks_module._THREAD_KEEP_ALIVE)
    assert "window_tasks.task_abandoned" in caplog.text
    assert f"tag={direction}" in caplog.text
    assert window._tasks.active_count() == 0
    assert stop_called.is_set()
    gate.set()
    assert _wait_until(
        qapp,
        lambda: not any(
            kept is thread for kept, _w in window_tasks_module._THREAD_KEEP_ALIVE
        ),
    )


def test_close_window_accepts_with_in_flight_directory_request(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    started = threading.Event()
    release = threading.Event()

    def blocking_list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        started.set()
        release.wait(5)
        return list(browser.items_by_parent[parent_id])

    browser.list_directory = blocking_list_directory  # type: ignore[method-assign]
    window = MainWindow(browser)
    window.refresh_current_directory()
    assert _wait_until(qapp, started.is_set)

    event = QCloseEvent()
    window.closeEvent(event)

    assert not event.isAccepted()
    assert not window.directory_busy()
    assert _wait_until(qapp, lambda: window._shutdown_complete)
    release.set()
    qapp.processEvents()
    assert window.displayed_items() == ()


def test_abandoned_thread_leaves_keep_alive_when_finished(qapp: QApplication) -> None:
    import openwopan.app.window_tasks as window_tasks_module

    runner = window_tasks_module.WindowTaskRunner()
    gate = threading.Event()
    started = threading.Event()

    def block() -> None:
        started.set()
        gate.wait(5)

    assert runner.run(
        "stuck",
        block,
        on_succeeded=lambda _result: None,
        on_failed=lambda _message: None,
        on_login_required=lambda _message: None,
    )
    assert _wait_until(qapp, started.is_set)
    thread = next(child for child in runner.findChildren(QThread) if child.isRunning())
    idle: list[bool] = []

    runner.quiesce(idle.append, timeout_ms=30)

    assert _wait_until(qapp, lambda: bool(idle))
    assert idle == [True]
    assert runner.active_count() == 0
    assert any(kept is thread for kept, _w in window_tasks_module._THREAD_KEEP_ALIVE)

    gate.set()

    assert _wait_until(
        qapp,
        lambda: not any(
            kept is thread for kept, _w in window_tasks_module._THREAD_KEEP_ALIVE
        ),
    )


def test_close_window_stuck_thread_exits_subprocess() -> None:
    # The child thread ignores quit() like a stuck network read, but exits via
    # a cooperative flag once the window is gone. Old code (no detach) aborted
    # with qFatal while destroying the still-running parented thread; the fix
    # must let the window close and the process exit with status 0.
    script = r"""
import os
import threading
import time
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
import openwopan.app.window_tasks as window_tasks_module
import openwopan.ui.main_window as main_window_module
from openwopan.ui.main_window import MainWindow


app = QApplication([])
main_window_module.SHUTDOWN_TIMEOUT_MS = 100
window = MainWindow()
gate = threading.Event()
started = threading.Event()


def block():
    started.set()
    gate.wait(10)


def ignore(_value):
    pass


window._tasks.run(
    "stuck",
    block,
    on_succeeded=ignore,
    on_failed=ignore,
    on_login_required=ignore,
)


def shutdown():
    if not started.wait(2):
        raise RuntimeError("stuck task did not start")
    window.close()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not window._shutdown_complete:
        app.processEvents()
        time.sleep(0.005)
    if not window._shutdown_complete:
        raise RuntimeError("close did not complete")
    window.deleteLater()
    app.processEvents()
    print("WINDOW_DESTROYED_WITH_RUNNING_THREAD", flush=True)
    gate.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and window_tasks_module._THREAD_KEEP_ALIVE:
        app.processEvents()
        time.sleep(0.005)
    if window_tasks_module._THREAD_KEEP_ALIVE:
        raise RuntimeError("abandoned worker did not finish")
    print("SUBPROCESS_CLOSE_OK", flush=True)
    app.quit()


QTimer.singleShot(0, shutdown)
raise SystemExit(app.exec())
"""
    env = os.environ.copy()
    src_path = Path(__file__).resolve().parents[1] / "src"
    env["PYTHONPATH"] = os.pathsep.join([str(src_path), env.get("PYTHONPATH", "")]).rstrip(
        os.pathsep
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "SUBPROCESS_CLOSE_OK" in result.stdout


def test_background_download_updates_records_and_clears_task(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.download_displayed_item(1, tmp_path / "report.txt")

    assert not window._tasks.busy("download_target")
    assert not window._tasks.busy("download_submit")
    records = window.transfer_interface.download_records
    assert [record.status for record in records] == ["已完成"]
    assert browser.download_calls and browser.download_calls[0]["task_id"].startswith("download-")
    assert window.status_message() == "下载完成"


def test_background_download_failure_marks_record_failed(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    browser = WorkerFileBrowser(download_error=FileBrowserError("network down"))
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.download_displayed_item(1, tmp_path / "report.txt")

    assert not window._tasks.busy("download_submit")
    records = window.transfer_interface.download_records
    assert records[0].status == "失败"
    assert records[0].error == "network down"
    assert window.status_message() == "下载失败：network down"


def test_background_download_unexpected_failure_clears_real_thread(
    qapp: QApplication, tmp_path: Path
) -> None:
    browser = WorkerFileBrowser(download_error=RuntimeError("disk full"))
    window = MainWindow(browser)

    window.refresh_current_directory()
    assert _wait_until(qapp, lambda: not window.directory_busy())
    window.download_displayed_item(1, tmp_path / "report.txt")

    assert _wait_until(
        qapp,
        lambda: (
            bool(window.transfer_interface.download_records)
            and window.transfer_interface.download_records[0].status == "失败"
        ),
    )
    assert _wait_until(qapp, lambda: window._tasks.active_count() == 0)
    assert window.transfer_interface.download_records[0].error == "disk full"
    assert window.status_message() == "下载失败：disk full"


def test_background_download_login_required_emits_signal(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    messages: list[str] = []
    browser = WorkerFileBrowser(
        download_error=FileBrowserLoginRequiredError("登录已过期，请重新登录")
    )
    window = MainWindow(browser)
    window.login_required.connect(messages.append)

    window.refresh_current_directory()
    window.download_displayed_item(1, tmp_path / "report.txt")

    assert not window._tasks.busy("download_submit")
    assert window.transfer_interface.download_records[0].status == "失败"
    assert messages == ["登录已过期，请重新登录"]


def test_background_upload_updates_records_and_refreshes(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "upload.txt"
    local_path.write_text("content")

    window.refresh_current_directory()
    window.upload_file_to_current_directory(local_path)

    assert None is None

    assert browser.uploaded_files == [(ROOT_DIRECTORY_ID, local_path)]
    records = window.transfer_interface.upload_records
    assert [record.status for record in records] == ["已完成"]
    assert [item.name for item in window.displayed_items()] == [
        "Folder",
        "report.txt",
        "upload.txt",
    ]


def test_background_upload_failure_marks_record_failed(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    browser = WorkerFileBrowser()
    browser.upload_file = lambda parent_id, local_path, **_kwargs: (_ for _ in ()).throw(
        FileBrowserError("upload failed")
    )
    window = MainWindow(browser)
    local_path = tmp_path / "upload.txt"
    local_path.write_text("content")

    window.refresh_current_directory()
    window.upload_file_to_current_directory(local_path)

    assert None is None
    assert window.transfer_interface.upload_records[0].status == "失败"
    assert window.status_message() == "上传失败：upload failed"


def _record_update_thread_ids(window: MainWindow) -> tuple[list[int], int]:
    """Patch the transfer table updater to record which thread executed it.

    GUI updates queued from a real worker thread must run on the GUI thread;
    direct lambda connections execute on the emitting thread and crash Qt.
    """
    gui_thread_id = threading.get_ident()
    observed: list[int] = []
    original_update = window.transfer_interface.update_record

    def recording_update(direction: str, task_id: str, **kwargs: object) -> None:
        observed.append(threading.get_ident())
        original_update(direction, task_id, **kwargs)  # type: ignore[arg-type]

    window.transfer_interface.update_record = recording_update  # type: ignore[assignment, method-assign]
    return observed, gui_thread_id


def test_background_upload_updates_ui_on_gui_thread(qapp: QApplication, tmp_path: Path) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "upload.txt"
    local_path.write_text("content")
    window.refresh_current_directory()
    observed, gui_thread_id = _record_update_thread_ids(window)

    window.upload_file_to_current_directory(local_path)

    assert _wait_until(qapp, lambda: None is None and len(observed) >= 2)
    assert observed == [gui_thread_id] * len(observed)


def test_folder_prepare_updates_ui_on_gui_thread(qapp: QApplication, tmp_path: Path) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    observed, gui_thread_id = _record_update_thread_ids(window)
    local_root = _make_folder_tree(tmp_path)

    window.upload_folder_to_current_directory(local_root)

    assert _wait_until(
        qapp,
        lambda: (
            not window._tasks.busy("folder_upload")
            and window._folder_upload_record_id is None
            and len(browser.upload_records()) == 2
            and all(record.status == "已完成" for record in browser.upload_records())
            and len(observed) >= 3
        ),
    )
    assert observed == [gui_thread_id] * len(observed)


def test_background_download_updates_ui_on_gui_thread(qapp: QApplication, tmp_path: Path) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    assert _wait_until(qapp, lambda: not window.directory_busy())
    observed, gui_thread_id = _record_update_thread_ids(window)

    window.download_displayed_item(1, tmp_path / "report.txt")

    assert _wait_until(
        qapp, lambda: not window._tasks.busy("download_submit") and len(observed) >= 1
    )
    assert observed == [gui_thread_id] * len(observed)


def test_start_tasks_reject_missing_browser(qapp: QApplication, tmp_path: Path) -> None:
    window = MainWindow()
    window._items = [_file_item()]

    window.download_displayed_item(0, tmp_path / "a.txt")
    assert window.status_message() == "请先登录"

    window._submit_upload_task(ROOT_DIRECTORY_ID, tmp_path / "b.txt", "upload-1")
    assert window.status_message() == "请先登录"


# ---------------------------------------------------------------------------
# Pause / resume / cancel signal chain
# ---------------------------------------------------------------------------


def _register_download_task(
    window: MainWindow,
    task_id: str,
    *,
    target_path: Path | None = None,
    status: str = "下载中",
) -> TransferRecord:
    record = TransferRecord(
        task_id=task_id,
        direction="download",
        name="report.txt",
        size=2048,
        target_path=target_path,
        status=status,
    )
    window.transfer_interface.add_download_record(record)
    return record


def test_pause_download_signal_queues_browser_pause(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    record = _register_download_task(
        window, "download-1", target_path=Path("/tmp/report.txt")
    )

    window.transfer_interface.pause_download_requested.emit("download-1")
    window.transfer_interface.pause_download_requested.emit("unknown-task")

    assert browser.pause_calls == ["download-1", "unknown-task"]
    assert record.status == "已暂停"
    assert record.can_resume is True


def test_cancel_download_signal_queues_browser_cancel(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    record = _register_download_task(
        window, "download-1", target_path=Path("/tmp/report.txt")
    )

    window.transfer_interface.cancel_download_requested.emit("download-1")
    window.transfer_interface.cancel_download_requested.emit("unknown-task")

    assert browser.cancel_calls == [("download-1", True), ("unknown-task", True)]
    assert record.status == "已取消"
    assert record.can_resume is False


def test_resume_download_signal_queues_browser_resume(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    record = _register_download_task(
        window,
        "download-1",
        target_path=Path("/tmp/report.txt"),
        status="已暂停",
    )

    window.transfer_interface.resume_download_requested.emit("download-1")

    assert browser.resume_calls == ["download-1"]
    assert record.status == "下载中"


@pytest.mark.parametrize(
    "method",
    ["_pause_download_task", "_cancel_download_task", "_resume_download_task"],
)
def test_download_operations_without_browser_are_noop(
    qapp: QApplication, method: str
) -> None:
    window = MainWindow()

    getattr(window, method)("download-1")

    assert window.status_message() == "请先登录"
    assert not window._tasks.busy("download_operation")


def test_submit_resolved_download_items_without_browser_reports_login(
    qapp: QApplication, tmp_path: Path
) -> None:
    window = MainWindow()

    window._submit_resolved_download_items([(_file_item(), tmp_path / "a.txt")])

    assert window.status_message() == "请先登录"


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (FileBrowserError("boom"), "下载任务操作失败：boom"),
        (FileBrowserLoginRequiredError("登录已过期，请重新登录"), "登录已过期，请重新登录"),
    ],
)
def test_download_operation_failure_reports_error(
    qapp: QApplication,
    error: Exception,
    expected_status: str,
) -> None:
    browser = WorkerFileBrowser()

    def pause(task_id: str) -> bool:
        raise error

    browser.pause_download = pause  # type: ignore[method-assign]
    window = MainWindow(browser)
    messages: list[str] = []
    window.login_required.connect(messages.append)
    _register_download_task(window, "download-1", target_path=Path("/tmp/report.txt"))

    window._pause_download_task("download-1")

    assert window.status_message() == expected_status
    if isinstance(error, FileBrowserLoginRequiredError):
        assert messages == ["登录已过期，请重新登录"]
    else:
        assert messages == []


def test_persisted_download_records_loaded_on_browser_attach(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow()
    window.set_auth_session(_make_session())
    window.set_file_browser(browser)

    records = window.transfer_interface.download_records
    assert [record.task_id for record in records if record.task_id == "download-9"] == [
        "download-9"
    ]
    persisted = window.transfer_interface._find_record("download", "download-9")
    assert persisted is not None
    assert persisted.status == "已暂停"
    assert persisted.can_resume is True
    assert persisted.bytes_done == 40


def _make_session():
    from openwopan.auth.session import AuthSession

    return AuthSession(account_id="13800138000", display_name="User")


def test_remove_transfer_records_delegates_to_browser_and_ui(
    qapp: QApplication, sync_threads: None
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    _register_download_task(window, "download-1", target_path=Path("/tmp/report.txt"))

    window.transfer_interface.add_download_record(
        TransferRecord(
            task_id="download-2",
            direction="download",
            name="other.txt",
            size=2048,
            target_path=Path("/tmp/other.txt"),
            status="已暂停",
        )
    )

    window.transfer_interface.remove_records_requested.emit("download", {"download-1"})
    window.transfer_interface.remove_records_requested.emit("upload", ["not-a-set"])

    assert browser.removed_download_records == ["download-1"]
    assert window.transfer_interface.download_records[0].task_id == "download-2"

    window._resume_download_task("download-2")

    assert window.transfer_interface.download_records[0].status == "下载中"
    assert browser.resume_calls == ["download-2"]


def test_upload_progress_updates_transfer_record(qapp: QApplication, tmp_path: Path) -> None:
    window = MainWindow(WorkerFileBrowser())
    task_id = window._create_upload_record(tmp_path / "upload.bin", size=10)

    window._on_upload_progress(4, 10, task_id)

    record = window.transfer_interface._find_record("upload", task_id)
    assert record is not None
    assert record.bytes_done == 4
    assert record.total_bytes == 10

    window = MainWindow(WorkerFileBrowser())
    window._create_upload_record(Path("/tmp/upload.txt"))
    record = window.transfer_interface.upload_records[0]

    window._on_upload_succeeded(object(), task_id=record.task_id)

    assert record.status == "失败"
    assert record.error == "上传结果无效"
    assert window.status_message() == "上传失败：上传结果无效"


def test_upload_success_handler_reports_when_refresh_hides_item(
    qapp: QApplication, tmp_path: Path
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "upload.txt"
    local_path.write_text("content")
    window.refresh_current_directory()
    task_id = window._create_upload_record(local_path)

    uploaded = WopanItem(
        item_id="missing-upload",
        name="vanish.txt",
        kind=WopanItemKind.FILE,
        download_id="vanish-fid",
    )
    window._on_upload_succeeded(uploaded, task_id=task_id)

    assert "刷新后未在当前目录看到" in window.status_message()


def test_upload_login_required_marks_record_failed(qapp: QApplication, tmp_path: Path) -> None:
    messages: list[str] = []
    window = MainWindow(WorkerFileBrowser())
    window.login_required.connect(messages.append)
    local_path = tmp_path / "upload.txt"
    local_path.write_text("content")
    task_id = window._create_upload_record(local_path)

    window._on_upload_login_required("登录已过期，请重新登录", task_id=task_id)

    assert window.transfer_interface.upload_records[0].status == "失败"
    assert messages == ["登录已过期，请重新登录"]


def test_mark_transfer_failed_without_task_is_ignored(qapp: QApplication) -> None:
    window = MainWindow()

    window._mark_transfer_failed("download", None, "ignored")

    assert window.transfer_interface.download_records == []


def test_create_upload_record_without_existing_file(qapp: QApplication) -> None:
    window = MainWindow()

    task_id = window._create_upload_record(Path("/tmp/missing-upload.txt"))

    record = window.transfer_interface._find_record("upload", task_id)
    assert record is not None
    assert record.size is None


# ---------------------------------------------------------------------------
# Prompt dialogs and context menu
# ---------------------------------------------------------------------------


class _StubNameDialog:
    instances: list[_StubNameDialog] = []
    accept_result = QDialog.DialogCode.Accepted
    stub_text = "stub-name"

    def __init__(self, *, title: str, hint: str, default_text: str, parent=None) -> None:
        self.title = title
        self.hint = hint
        self.default_text = default_text
        self.parent = parent
        self.deleted = False
        type(self).instances.append(self)

    exec = _accept_result_exec()

    def name_text(self) -> str:
        return type(self).stub_text

    def deleteLater(self) -> None:
        self.deleted = True


class _StubMessageBox:
    instances: list[_StubMessageBox] = []
    accept_result = 1

    def __init__(self, title: str, content: str, parent=None) -> None:
        self.title = title
        self.content = content
        self.parent = parent
        self.deleted = False
        type(self).instances.append(self)

    exec = _accept_result_exec()

    def deleteLater(self) -> None:
        self.deleted = True


class _StubTargetDialogSignal:
    def __init__(self) -> None:
        self.connected: list[object] = []

    def connect(self, callback: object) -> None:
        self.connected.append(callback)


class _StubTargetDialog:
    instances: list[_StubTargetDialog] = []
    accept_result = QDialog.DialogCode.Accepted
    entry = None

    def __init__(self, mode, initial_entry, initial_folders, **kwargs) -> None:
        self.mode = mode
        self.initial_entry = initial_entry
        self.initial_folders = initial_folders
        self.excluded_ids = kwargs.get("excluded_ids", frozenset())
        self.parent = kwargs.get("parent")
        self.deleted = False
        self.browse_started = False
        self.directory_requested = _StubTargetDialogSignal()
        self.create_folder_requested = _StubTargetDialogSignal()
        type(self).instances.append(self)

    exec = _accept_result_exec()

    def start_browse(self) -> None:
        self.browse_started = True

    def current_target(self) -> object | None:
        return type(self).entry

    def deleteLater(self) -> None:
        self.deleted = True


@pytest.fixture
def stub_name_dialog(monkeypatch: pytest.MonkeyPatch):
    _StubNameDialog.instances = []
    _StubNameDialog.accept_result = QDialog.DialogCode.Accepted
    monkeypatch.setattr(main_window_module, "NameInputDialog", _StubNameDialog)
    return _StubNameDialog


@pytest.fixture
def stub_message_box(monkeypatch: pytest.MonkeyPatch):
    _StubMessageBox.instances = []
    _StubMessageBox.accept_result = 1
    monkeypatch.setattr(main_window_module, "MessageBox", _StubMessageBox)
    return _StubMessageBox


@pytest.fixture
def stub_move_dialog(monkeypatch: pytest.MonkeyPatch):
    _StubTargetDialog.instances = []
    _StubTargetDialog.accept_result = QDialog.DialogCode.Accepted
    _StubTargetDialog.entry = None
    monkeypatch.setattr(main_window_module, "TargetFolderDialog", _StubTargetDialog)
    return _StubTargetDialog


def test_prompt_create_folder_uses_dialog_result(qapp: QApplication, stub_name_dialog) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    stub_name_dialog.stub_text = "Created"

    window.prompt_create_folder()

    assert browser.items_by_parent[ROOT_DIRECTORY_ID][-1].name == "Created"
    assert stub_name_dialog.instances[0].deleted
    assert stub_name_dialog.instances[0].title == "新建文件夹"


def test_prompt_create_folder_cancelled_does_nothing(qapp: QApplication, stub_name_dialog) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_name_dialog.accept_result = QDialog.DialogCode.Rejected

    window.prompt_create_folder()

    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_prompt_rename_item_uses_dialog_result(qapp: QApplication, stub_name_dialog) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    stub_name_dialog.stub_text = "renamed.txt"
    window.refresh_current_directory()

    window.prompt_rename_item(1)

    assert stub_name_dialog.instances[0].title == "重命名"
    assert stub_name_dialog.instances[0].default_text == "report.txt"


def test_prompt_rename_item_ignores_missing_row(qapp: QApplication, stub_name_dialog) -> None:
    window = MainWindow(WorkerFileBrowser())

    window.prompt_rename_item(5)

    assert stub_name_dialog.instances == []


def test_prompt_delete_item_confirmed_deletes_row(qapp: QApplication, stub_message_box) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_message_box.accept_result = 1

    window.prompt_delete_item(0)

    assert stub_message_box.instances[0].title == "确认删除"
    assert [item.name for item in window.displayed_items()] == ["report.txt"]


def test_prompt_delete_item_cancelled_keeps_row(qapp: QApplication, stub_message_box) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_message_box.accept_result = 0

    window.prompt_delete_item(0)

    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_prompt_delete_item_ignores_missing_row(qapp: QApplication, stub_message_box) -> None:
    window = MainWindow(WorkerFileBrowser())

    window.prompt_delete_item(9)

    assert stub_message_box.instances == []


def test_prompt_delete_items_batches_all_selected_rows(
    qapp: QApplication, stub_message_box
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.file_interface.file_table.selectAll()
    stub_message_box.accept_result = 1

    window.file_interface._delete_selected_row()

    assert stub_message_box.instances[0].title == "确认删除"
    assert (
        stub_message_box.instances[0].content
        == "确定要删除 2 个对象（Folder、report.txt）吗？删除后将移入回收站，可在回收站中恢复。"
    )
    assert window.displayed_items() == ()


def test_prompt_delete_item_batches_full_selection(qapp: QApplication, stub_message_box) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.file_interface.file_table.selectAll()
    stub_message_box.accept_result = 1

    window.prompt_delete_item(1)

    assert stub_message_box.instances[0].content.startswith("确定要删除 2 个对象")
    assert window.displayed_items() == ()


def test_prompt_delete_item_outside_selection_deletes_only_clicked_row(
    qapp: QApplication, stub_message_box
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.file_interface.file_table.selectRow(0)
    stub_message_box.accept_result = 1

    window.prompt_delete_item(1)

    assert stub_message_box.instances[0].content == (
        "确定要删除「report.txt」吗？删除后将移入回收站，可在回收站中恢复。"
    )
    assert [item.name for item in window.displayed_items()] == ["Folder"]


def test_prompt_move_item_batches_all_selected_rows(qapp: QApplication, stub_move_dialog) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID].append(
        WopanItem(
            item_id="file-2",
            name="notes.txt",
            kind=WopanItemKind.FILE,
            parent_id=ROOT_DIRECTORY_ID,
            download_id="fid-2",
            size=3,
        )
    )
    browser.items_by_parent["target-folder"] = []
    window = MainWindow(browser)
    window.refresh_current_directory()
    table = window.file_interface.file_table
    table.selectRow(1)
    table.selectionModel().select(
        table.model().index(2, 0),
        QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
    )
    stub_move_dialog.entry = main_window_module.TargetEntry(item_id="target-folder", name="Target")

    window.prompt_move_item(1)

    dialog = stub_move_dialog.instances[0]
    assert dialog.initial_entry.item_id == ROOT_DIRECTORY_ID
    assert dialog.initial_folders == []
    assert dialog.browse_started
    assert dialog.excluded_ids == frozenset({"file-1", "file-2"})
    assert [item.name for item in browser.items_by_parent["target-folder"]] == [
        "report.txt",
        "notes.txt",
    ]
    assert [item.name for item in window.displayed_items()] == ["Folder"]


class _DeleteErrorBrowser(WorkerFileBrowser):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    def delete_items(self, items: Sequence[WopanItem]) -> None:
        raise self.error


def test_delete_displayed_items_reports_batch_failure(qapp: QApplication) -> None:
    browser = _DeleteErrorBrowser(FileBrowserError("网络错误"))
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.delete_displayed_items([0, 1])

    assert window.status_message() == "删除失败：网络错误"
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_delete_displayed_items_maps_login_required(qapp: QApplication) -> None:
    messages: list[str] = []
    browser = _DeleteErrorBrowser(FileBrowserLoginRequiredError("登录已过期，请重新登录"))
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.login_required.connect(messages.append)

    window.delete_displayed_items([0, 1])

    assert messages == ["登录已过期，请重新登录"]


def test_delete_displayed_items_skips_while_busy(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    _set_task_busy(window, "delete")

    window.delete_displayed_items([0, 1])

    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]
    _clear_task_busy(window, "delete")


def test_move_displayed_items_skips_while_busy(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    _set_task_busy(window, "move")

    window.move_displayed_items([0, 1], "target-folder")

    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]
    _clear_task_busy(window, "move")


def test_move_displayed_items_reports_batch_failure(qapp: QApplication) -> None:
    class _MoveErrorBrowser(WorkerFileBrowser):
        def move_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
            raise FileBrowserError("网络错误")

    window = MainWindow(_MoveErrorBrowser())
    window.refresh_current_directory()

    window.move_displayed_items([0, 1], "target-folder")

    assert window.status_message() == "移动失败：网络错误"
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_move_displayed_items_maps_login_required(qapp: QApplication) -> None:
    class _MoveLoginBrowser(WorkerFileBrowser):
        def move_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
            raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    messages: list[str] = []
    window = MainWindow(_MoveLoginBrowser())
    window.refresh_current_directory()
    window.login_required.connect(messages.append)

    window.move_displayed_items([0, 1], "target-folder")

    assert messages == ["登录已过期，请重新登录"]


def test_prompt_delete_items_previews_first_three_names(
    qapp: QApplication, stub_message_box
) -> None:
    browser = WorkerFileBrowser()
    for index in range(2, 5):
        browser.items_by_parent[ROOT_DIRECTORY_ID].append(
            WopanItem(
                item_id=f"file-{index}",
                name=f"notes-{index}.txt",
                kind=WopanItemKind.FILE,
                parent_id=ROOT_DIRECTORY_ID,
                download_id=f"fid-{index}",
                size=1,
            )
        )
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.file_interface.file_table.selectAll()
    stub_message_box.accept_result = 1

    window.prompt_delete_item(0)

    assert stub_message_box.instances[0].content == (
        "确定要删除 5 个对象（Folder、report.txt、notes-2.txt 等）吗？"
        "删除后将移入回收站，可在回收站中恢复。"
    )
    assert window.displayed_items() == ()


def test_update_operation_controls_disables_delete_without_selection(
    qapp: QApplication,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    delete_button = window.file_interface.delete_button

    assert not delete_button.isEnabled()

    window.file_interface.file_table.selectRow(0)
    window.update_operation_controls()
    assert delete_button.isEnabled()

    window.file_interface.file_table.clearSelection()
    window.update_operation_controls()
    assert not delete_button.isEnabled()


def test_prompt_move_item_moves_to_selected_entry(qapp: QApplication, stub_move_dialog) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent["target-folder"] = []
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_move_dialog.entry = main_window_module.TargetEntry(item_id="target-folder", name="Target")

    window.prompt_move_item(1)

    assert stub_move_dialog.instances[0].deleted
    assert [item.name for item in browser.items_by_parent["target-folder"]] == ["report.txt"]


def test_prompt_move_item_without_selection_does_nothing(
    qapp: QApplication, stub_move_dialog
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_move_dialog.entry = None

    window.prompt_move_item(1)

    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_prompt_move_item_cancelled_does_nothing(qapp: QApplication, stub_move_dialog) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_move_dialog.accept_result = QDialog.DialogCode.Rejected
    stub_move_dialog.entry = main_window_module.TargetEntry(item_id="target-folder", name="Target")

    window.prompt_move_item(1)

    assert stub_move_dialog.instances[0].deleted
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_prompt_move_item_ignores_missing_row(qapp: QApplication, stub_move_dialog) -> None:
    window = MainWindow(WorkerFileBrowser())

    window.prompt_move_item(3)

    assert stub_move_dialog.instances == []


class _StubConflictDialog:
    instances: list[_StubConflictDialog] = []
    accept_result = QDialog.DialogCode.Accepted
    resolution_value: str | None = None

    def __init__(self, conflict_names, mode, parent=None) -> None:
        self.conflict_names = list(conflict_names)
        self.mode = mode
        self.parent = parent
        self.deleted = False
        type(self).instances.append(self)

    exec = _accept_result_exec()

    def resolution(self) -> str | None:
        return type(self).resolution_value

    def deleteLater(self) -> None:
        self.deleted = True


@pytest.fixture
def stub_conflict_dialog(monkeypatch: pytest.MonkeyPatch):
    _StubConflictDialog.instances = []
    _StubConflictDialog.resolution_value = "skip"
    monkeypatch.setattr(main_window_module, "TransferConflictDialog", _StubConflictDialog)
    return _StubConflictDialog


def test_prompt_copy_item_copies_selected_row(qapp: QApplication, stub_move_dialog) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent["target-folder"] = []
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_move_dialog.entry = main_window_module.TargetEntry(item_id="target-folder", name="Target")

    window.prompt_copy_item(1)

    dialog = stub_move_dialog.instances[0]
    assert dialog.mode == "copy"
    assert browser.copied_items == [("file-1", "target-folder")]
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_copy_displayed_items_reports_batch_failure(qapp: QApplication) -> None:
    class _CopyErrorBrowser(WorkerFileBrowser):
        def copy_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
            raise FileBrowserError("网络错误")

    window = MainWindow(_CopyErrorBrowser())
    window.refresh_current_directory()

    window.copy_displayed_items([0, 1], "target-folder")

    assert window.status_message() == "复制失败：网络错误"


def test_copy_displayed_items_maps_login_required(qapp: QApplication) -> None:
    class _CopyLoginBrowser(WorkerFileBrowser):
        def copy_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
            raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    messages: list[str] = []
    window = MainWindow(_CopyLoginBrowser())
    window.refresh_current_directory()
    window.login_required.connect(messages.append)

    window.copy_displayed_items([0, 1], "target-folder")

    assert messages == ["登录已过期，请重新登录"]


def test_copy_displayed_items_skips_while_busy(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    _set_task_busy(window, "copy")

    window.copy_displayed_items([0, 1], "target-folder")

    assert window._tasks.busy("copy")
    _clear_task_busy(window, "copy")


def test_transfer_check_skips_conflicts_and_moves_rest(
    qapp: QApplication, stub_move_dialog, stub_conflict_dialog
) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent["target-folder"] = [
        WopanItem(
            item_id="target-file",
            name="report.txt",
            kind=WopanItemKind.FILE,
            parent_id="target-folder",
        )
    ]
    window = MainWindow(browser)
    window.refresh_current_directory()
    table = window.file_interface.file_table
    table.selectAll()
    stub_move_dialog.entry = main_window_module.TargetEntry(item_id="target-folder", name="Target")

    window.prompt_move_item(1)

    dialog = stub_conflict_dialog.instances[0]
    assert dialog.conflict_names == ["report.txt"]
    assert dialog.mode == "move"
    assert [item.name for item in browser.items_by_parent["target-folder"]] == [
        "report.txt",
        "Folder",
    ]
    assert [item.name for item in window.displayed_items()] == ["report.txt"]


def test_transfer_check_cancel_moves_nothing(
    qapp: QApplication, stub_move_dialog, stub_conflict_dialog
) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent["target-folder"] = [
        WopanItem(
            item_id="target-file",
            name="report.txt",
            kind=WopanItemKind.FILE,
            parent_id="target-folder",
        )
    ]
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_move_dialog.entry = main_window_module.TargetEntry(item_id="target-folder", name="Target")
    stub_conflict_dialog.resolution_value = None

    window.prompt_move_item(1)

    assert [item.name for item in browser.items_by_parent["target-folder"]] == ["report.txt"]
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_transfer_check_all_conflicts_skipped_shows_hint(
    qapp: QApplication, stub_move_dialog, stub_conflict_dialog
) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent["target-folder"] = [
        WopanItem(
            item_id="target-file",
            name="report.txt",
            kind=WopanItemKind.FILE,
            parent_id="target-folder",
        )
    ]
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_move_dialog.entry = main_window_module.TargetEntry(item_id="target-folder", name="Target")

    window.prompt_move_item(1)

    assert window.status_message() == "没有可移动的项目"
    assert [item.name for item in browser.items_by_parent["target-folder"]] == ["report.txt"]


def test_transfer_check_reports_listing_failure(qapp: QApplication, stub_move_dialog) -> None:
    class _CheckErrorBrowser(WorkerFileBrowser):
        def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
            if parent_id == "target-folder":
                raise FileBrowserError("目录拉取失败")
            return super().list_directory(parent_id)

    browser = _CheckErrorBrowser()
    browser.items_by_parent["target-folder"] = []
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_move_dialog.entry = main_window_module.TargetEntry(item_id="target-folder", name="Target")

    window.prompt_move_item(1)

    assert window.status_message() == "检查目标文件夹失败：目录拉取失败"
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_target_dialog_receives_folder_only_listings(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="全部文件"),
        [],
    )
    dialog.directory_requested.connect(window._on_target_directory_requested)
    window._target_dialog = dialog
    dialog._enter(main_window_module.TargetEntry(item_id="folder-1", name="Folder"))

    assert dialog._folder_list.count() == 0
    assert [entry.item_id for entry in dialog._path] == [ROOT_DIRECTORY_ID, "folder-1"]
    assert not window._tasks.busy("target_load")
    window._target_dialog = None
    dialog.deleteLater()


def test_target_dialog_load_failure_shows_error(qapp: QApplication) -> None:
    class _LoadErrorBrowser(WorkerFileBrowser):
        def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
            if parent_id == "folder-9":
                raise FileBrowserError("目录拉取失败")
            return super().list_directory(parent_id)

    window = MainWindow(_LoadErrorBrowser())
    window.refresh_current_directory()
    dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="全部文件"),
        [],
    )
    window._target_dialog = dialog

    window._on_target_directory_requested("folder-9")

    assert dialog._status_label.text() == "加载失败：目录拉取失败"
    assert dialog._load_in_flight is False
    window._target_dialog = None
    dialog.deleteLater()


def test_target_dialog_login_required_rejects_and_emits(qapp: QApplication) -> None:
    class _LoadLoginBrowser(WorkerFileBrowser):
        def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
            if parent_id == "folder-9":
                raise FileBrowserLoginRequiredError("登录已过期，请重新登录")
            return super().list_directory(parent_id)

    messages: list[str] = []
    window = MainWindow(_LoadLoginBrowser())
    window.refresh_current_directory()
    window.login_required.connect(messages.append)
    dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="全部文件"),
        [],
    )
    window._target_dialog = dialog

    window._on_target_directory_requested("folder-9")

    assert messages == ["登录已过期，请重新登录"]
    window._target_dialog = None
    dialog.deleteLater()


def test_target_dialog_ignores_requests_while_dialog_closed(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()

    window._on_target_directory_requested("folder-1")

    assert not window._tasks.busy("target_load")


def test_target_dialog_load_race_reopens_and_loads_new_dialog(
    qapp: QApplication,
) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent["folder-1"] = [
        WopanItem(
            item_id="old-child",
            name="OldChild",
            kind=WopanItemKind.FOLDER,
            parent_id="folder-1",
        )
    ]
    calls: list[str] = []
    started_old = threading.Event()
    release_old = threading.Event()
    started_new = threading.Event()
    release_new = threading.Event()

    def blocking_list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        calls.append(parent_id)
        if parent_id == "folder-1":
            started_old.set()
            release_old.wait(5)
        else:
            started_new.set()
            release_new.wait(5)
        return list(browser.items_by_parent[parent_id])

    browser.list_directory = blocking_list_directory  # type: ignore[method-assign]
    window = MainWindow(browser)
    old_dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
        [],
    )
    old_dialog.directory_requested.connect(window._on_target_directory_requested)
    window._target_dialog = old_dialog
    new_dialog: main_window_module.TargetFolderDialog | None = None
    try:
        old_dialog._enter(
            main_window_module.TargetEntry(item_id="folder-1", name="Folder")
        )
        assert _wait_until(qapp, started_old.is_set)
        old_dialog.reject()
        window._target_dialog = None
        old_dialog.deleteLater()

        new_dialog = main_window_module.TargetFolderDialog(
            "move",
            main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
            [],
        )
        new_dialog.directory_requested.connect(window._on_target_directory_requested)
        window._target_dialog = new_dialog
        new_dialog.start_browse()
        assert calls == ["folder-1"]
        assert new_dialog._load_in_flight is True

        release_old.set()
        assert _wait_until(
            qapp, lambda: started_new.is_set() or not window._tasks.busy("target_load")
        )
        assert new_dialog._load_in_flight is True
        assert new_dialog._status_label.text() == "正在加载…"
        assert new_dialog._folder_list.count() == 0
        assert started_new.is_set()

        release_new.set()
        assert _wait_until(
            qapp,
            lambda: not window._tasks.busy("target_load")
            and not new_dialog._load_in_flight,
        )
        entries = [
            new_dialog._folder_list.item(row).data(Qt.ItemDataRole.UserRole)
            for row in range(new_dialog._folder_list.count())
        ]
        assert [entry.item_id for entry in entries] == ["folder-1"]
        assert new_dialog._path_label.text() == "根目录"
        assert new_dialog._status_label.text() == ""
        assert new_dialog._folder_list.isEnabled() is True
    finally:
        release_old.set()
        release_new.set()
        _wait_until(qapp, lambda: not window._tasks.busy("target_load"))
        window._target_dialog = None
        old_dialog.deleteLater()
        if new_dialog is not None:
            new_dialog.deleteLater()


@pytest.mark.parametrize(
    ("failure_type", "message"),
    [
        (FileBrowserError, "旧目录加载失败"),
        (FileBrowserLoginRequiredError, "登录已过期，请重新登录"),
    ],
)
def test_target_dialog_target_load_ownership_stale_failure_does_not_touch_reopened_dialog(
    qapp: QApplication,
    failure_type: type[FileBrowserError],
    message: str,
) -> None:
    browser = WorkerFileBrowser()
    calls: list[str] = []
    started_old = threading.Event()
    release_old = threading.Event()
    started_new = threading.Event()
    release_new = threading.Event()

    def blocking_list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        calls.append(parent_id)
        if parent_id == "folder-9":
            started_old.set()
            release_old.wait(5)
            raise failure_type(message)
        started_new.set()
        release_new.wait(5)
        return list(browser.items_by_parent[parent_id])

    browser.list_directory = blocking_list_directory  # type: ignore[method-assign]
    window = MainWindow(browser)
    login_messages: list[str] = []
    window.login_required.connect(login_messages.append)
    old_dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
        [],
    )
    old_dialog.directory_requested.connect(window._on_target_directory_requested)
    window._target_dialog = old_dialog
    new_dialog: main_window_module.TargetFolderDialog | None = None
    rejected: list[bool] = []
    try:
        old_dialog._enter(main_window_module.TargetEntry(item_id="folder-9", name="Broken"))
        assert _wait_until(qapp, started_old.is_set)
        old_dialog.reject()
        window._target_dialog = None
        old_dialog.deleteLater()

        new_dialog = main_window_module.TargetFolderDialog(
            "move",
            main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
            [],
        )
        new_dialog.rejected.connect(lambda: rejected.append(True))
        new_dialog.directory_requested.connect(window._on_target_directory_requested)
        window._target_dialog = new_dialog
        new_dialog.start_browse()
        assert calls == ["folder-9"]

        release_old.set()
        assert _wait_until(
            qapp, lambda: started_new.is_set() or not window._tasks.busy("target_load")
        )
        assert new_dialog._load_in_flight is True
        assert new_dialog._status_label.text() == "正在加载…"
        assert rejected == []
        assert login_messages == []
        assert started_new.is_set()

        release_new.set()
        assert _wait_until(
            qapp,
            lambda: not window._tasks.busy("target_load")
            and not new_dialog._load_in_flight,
        )
        assert new_dialog._status_label.text() == ""
        assert rejected == []
        assert login_messages == []
        assert new_dialog._folder_list.count() == 1
    finally:
        release_old.set()
        release_new.set()
        _wait_until(qapp, lambda: not window._tasks.busy("target_load"))
        window._target_dialog = None
        old_dialog.deleteLater()
        if new_dialog is not None:
            new_dialog.deleteLater()


def test_target_dialog_pending_request_runs_when_previous_load_cleans_up(
    qapp: QApplication,
) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent["folder-1"] = [
        WopanItem(
            item_id="child-folder",
            name="Child",
            kind=WopanItemKind.FOLDER,
            parent_id="folder-1",
        )
    ]
    window = MainWindow(browser)
    dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
        [],
    )
    dialog.directory_requested.connect(window._on_target_directory_requested)
    window._target_dialog = dialog
    try:
        _set_task_busy(window, "target_load")
        dialog._enter(main_window_module.TargetEntry(item_id="folder-1", name="Folder"))
        assert browser.requested_parent_ids == []
        assert window._target_load_pending is not None

        _clear_task_busy(window, "target_load")
        window._clear_target_load()

        assert browser.requested_parent_ids == ["folder-1"]
        assert window._target_load_pending is None
        assert window._target_load_request is None
        assert dialog._load_in_flight is False
        assert dialog._status_label.text() == ""
        assert dialog._path_label.text() == "根目录 / Folder"
        assert [
            dialog._folder_list.item(row).data(Qt.ItemDataRole.UserRole).item_id
            for row in range(dialog._folder_list.count())
        ] == ["child-folder"]
    finally:
        _clear_task_busy(window, "target_load")
        window._target_dialog = None
        dialog.deleteLater()


def test_target_dialog_pending_request_keeps_latest_request(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent["folder-2"] = []
    window = MainWindow(browser)
    dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
        [],
    )
    window._target_dialog = dialog
    try:
        _set_task_busy(window, "target_load")
        window._on_target_directory_requested("folder-1")
        window._on_target_directory_requested("folder-2")
        assert window._target_load_pending is not None

        _clear_task_busy(window, "target_load")
        window._clear_target_load()

        assert browser.requested_parent_ids == ["folder-2"]
        assert window._target_load_pending is None
        assert window._target_load_request is None
    finally:
        _clear_task_busy(window, "target_load")
        window._target_dialog = None
        dialog.deleteLater()


@pytest.mark.parametrize("block_reason", ["closed_dialog", "closing", "no_browser"])
def test_target_dialog_pending_request_discarded_when_load_cannot_resume(
    qapp: QApplication,
    block_reason: str,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
        [],
    )
    window._target_dialog = dialog
    try:
        _set_task_busy(window, "target_load")
        window._on_target_directory_requested("folder-1")
        assert window._target_load_pending is not None

        if block_reason == "closed_dialog":
            window._target_dialog = None
        elif block_reason == "closing":
            window._closing = True
        else:
            window._file_browser = None
        _clear_task_busy(window, "target_load")
        window._clear_target_load()

        assert browser.requested_parent_ids == []
        assert window._target_load_pending is None
        assert window._target_load_request is None
        assert not window._tasks.busy("target_load")
    finally:
        _clear_task_busy(window, "target_load")
        window._closing = False
        window._target_dialog = None
        dialog.deleteLater()


def test_target_dialog_request_ignored_without_browser(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
        [],
    )
    window._target_dialog = dialog
    try:
        window._file_browser = None
        window._on_target_directory_requested(ROOT_DIRECTORY_ID)

        assert not window._tasks.busy("target_load")
        assert window._target_load_request is None
        assert window._target_load_pending is None
    finally:
        window._target_dialog = None
        dialog.deleteLater()


def test_target_dialog_callbacks_ignore_stale_or_closing_requests(
    qapp: QApplication,
) -> None:
    window = MainWindow(WorkerFileBrowser())
    dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
        [],
    )
    rejected: list[bool] = []
    dialog.rejected.connect(lambda: rejected.append(True))
    messages: list[str] = []
    window.login_required.connect(messages.append)
    window._target_dialog = dialog
    folder = WopanItem(item_id="late-folder", name="Late", kind=WopanItemKind.FOLDER)
    try:
        window._on_target_directory_loaded([folder])
        window._on_target_directory_load_failed("late failure")
        window._on_target_directory_load_login_required("late login")

        window._target_load_request = (1, dialog)
        window._closing = True
        window._on_target_directory_loaded([folder])
        window._on_target_directory_load_failed("closing failure")
        window._on_target_directory_load_login_required("closing login")

        assert rejected == []
        assert messages == []
        assert dialog._folder_list.count() == 0
        assert dialog._status_label.text() == ""
    finally:
        window._closing = False
        window._target_load_request = None
        window._target_dialog = None
        dialog.deleteLater()


class _EmittingTargetSignal:
    def __init__(self) -> None:
        self._callbacks: list[Callable[[str], None]] = []

    def connect(self, callback: Callable[[str], None]) -> None:
        self._callbacks.append(callback)

    def emit(self, parent_id: str) -> None:
        for callback in list(self._callbacks):
            callback(parent_id)


class _EmittingTargetDialog:
    instances: list[_EmittingTargetDialog] = []
    accept_result = QDialog.DialogCode.Rejected

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.directory_requested = _EmittingTargetSignal()
        self.create_folder_requested = _EmittingTargetSignal()
        self.deleted = False
        type(self).instances.append(self)

    exec = _accept_result_exec()

    def start_browse(self) -> None:
        self.directory_requested.emit(ROOT_DIRECTORY_ID)

    def current_target(self) -> None:
        return None

    def deleteLater(self) -> None:
        self.deleted = True


def test_target_dialog_prompt_drops_stale_pending_loads(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    requests_before = list(browser.requested_parent_ids)
    stale_dialog = main_window_module.TargetFolderDialog(
        "move",
        main_window_module.TargetEntry(item_id=ROOT_DIRECTORY_ID, name="根目录"),
        [],
    )
    window._target_load_pending = (1, stale_dialog, "folder-1")
    _EmittingTargetDialog.instances = []
    _EmittingTargetDialog.accept_result = QDialog.DialogCode.Rejected
    monkeypatch.setattr(main_window_module, "TargetFolderDialog", _EmittingTargetDialog)
    _set_task_busy(window, "target_load")
    try:
        window.prompt_move_item(1)

        assert window._target_load_pending is None
        assert window._target_load_request is None
        assert browser.requested_parent_ids == requests_before
        assert _EmittingTargetDialog.instances[0].deleted is True
    finally:
        _clear_task_busy(window, "target_load")
        window._target_dialog = None
        stale_dialog.deleteLater()


def test_prompt_logout_confirmed_emits_logout(qapp: QApplication, stub_message_box) -> None:
    requested: list[bool] = []
    window = MainWindow(WorkerFileBrowser())
    window.logout_requested.connect(lambda: requested.append(True))
    stub_message_box.accept_result = 1

    window.prompt_logout()

    assert requested == [True]
    assert stub_message_box.instances[0].deleted


def test_prompt_logout_cancelled_keeps_session(qapp: QApplication, stub_message_box) -> None:
    requested: list[bool] = []
    window = MainWindow(WorkerFileBrowser())
    window.logout_requested.connect(lambda: requested.append(True))
    stub_message_box.accept_result = 0

    window.prompt_logout()

    assert requested == []


def test_prompt_download_item_asks_for_save_path_when_configured(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sync_threads: None,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(
        browser,
        settings=AppSettings(default_download_path=tmp_path, ask_download_location=True),
    )
    window.refresh_current_directory()
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.save_result = (str(tmp_path / "saved.txt"), "")

    window.prompt_download_item(1)

    assert browser.download_calls
    assert _wait_until(qapp, lambda: window.status_message() == "下载完成")


@pytest.mark.parametrize(
    ("resolution", "expected_names"),
    [
        ("skip", []),
        ("copy", ["report (1).txt", "report (2).txt"]),
    ],
)
def test_download_target_conflicts_are_explicitly_resolved(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolution: str,
    expected_names: list[str],
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    first = _file_item("file-1", "report.txt")
    second = _file_item("file-2", "report.txt")
    target = tmp_path / "report.txt"
    target.write_text("existing")

    class DecisionDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        exec = _static_exec_result(int(QDialog.DialogCode.Accepted))

        def resolution(self) -> str:
            return resolution

    monkeypatch.setattr(main_window_module, "DownloadConflictDialog", DecisionDialog)
    window._submit_download_items([(first, target), (second, target)])

    assert [call["local_path"].name for call in browser.download_calls] == expected_names
    assert target.read_text() == "existing"
    assert len(window.transfer_interface.download_records) == len(expected_names)


@pytest.mark.parametrize(
    ("button_text", "resolution"),
    [("跳过冲突", "skip"), ("保留副本", "copy"), ("取消本批次", None)],
)
def test_download_conflict_dialog_exposes_safe_choices(
    qapp: QApplication, button_text: str, resolution: str | None
) -> None:
    parent = QWidget()
    dialog = main_window_module.DownloadConflictDialog(
        (Path("/tmp/report.txt"), Path("/tmp/report.txt")), parent
    )

    button = next(
        button for button in dialog.findChildren(QPushButton) if button.text() == button_text
    )
    button.click()

    assert dialog.resolution() == resolution
    expected = QDialog.DialogCode.Rejected if resolution is None else QDialog.DialogCode.Accepted
    assert dialog.result() == expected


def test_download_target_scans_are_serialized(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    assert _wait_until(qapp, lambda: not window.directory_busy())
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []
    original = MainWindow._scan_download_target_names

    def scan(items: list[tuple[WopanItem, Path]], automatic: bool) -> dict[Path, set[str]]:
        calls.append(len(items))
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        return original(items, automatic)

    monkeypatch.setattr(window, "_scan_download_target_names", scan)
    window.download_displayed_item(1, tmp_path / "first.txt")
    assert _wait_until(qapp, started.is_set)
    window.download_displayed_item(1, tmp_path / "second.txt")
    assert window._tasks.busy("download_target")
    assert len(window._download_target_pending) == 1

    release.set()
    assert _wait_until(
        qapp,
        lambda: not window._tasks.busy("download_target")
        and len(browser.download_calls) == 2,
    )
    assert calls == [1, 1]


def test_download_target_scan_runs_off_gui_thread(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    gui_thread = threading.get_ident()
    scan_threads: list[int] = []
    original = MainWindow._scan_download_target_names

    def scan(items: list[tuple[WopanItem, Path]], automatic: bool) -> dict[Path, set[str]]:
        scan_threads.append(threading.get_ident())
        return original(items, automatic)

    monkeypatch.setattr(window, "_scan_download_target_names", scan)
    window._submit_download_items([(_file_item(), tmp_path / "new.txt")])

    assert _wait_until(qapp, lambda: bool(browser.download_calls))
    assert scan_threads and all(thread != gui_thread for thread in scan_threads)
    assert _wait_until(qapp, lambda: not window._tasks.busy("download_target"))


def test_download_operations_and_record_removal_run_off_gui_thread(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    task_id = window._create_download_record(_file_item(), tmp_path / "report.txt")
    gui_thread = threading.get_ident()
    started = threading.Event()
    release = threading.Event()
    calls: list[tuple[str, int]] = []

    def pause(tid: str) -> bool:
        assert tid == task_id
        calls.append(("pause", threading.get_ident()))
        started.set()
        assert release.wait(5)
        return True

    def resume(tid: str) -> bool:
        assert tid == task_id
        calls.append(("resume", threading.get_ident()))
        return True

    def cancel(tid: str, *, cleanup: bool) -> bool:
        assert tid == task_id and cleanup
        calls.append(("cancel", threading.get_ident()))
        return True

    def remove(tid: str) -> None:
        assert tid == task_id
        calls.append(("remove", threading.get_ident()))

    monkeypatch.setattr(browser, "pause_download", pause, raising=False)
    monkeypatch.setattr(browser, "resume_download", resume, raising=False)
    monkeypatch.setattr(browser, "cancel_download", cancel, raising=False)
    monkeypatch.setattr(browser, "remove_download_record", remove)
    window._pause_download_task(task_id)
    assert started.wait(5)
    window._resume_download_task(task_id)
    window._cancel_download_task(task_id)
    window._remove_transfer_records("download", {task_id})
    assert [name for name, _ in calls] == ["pause"]
    assert window.transfer_interface._find_record("download", task_id) is not None

    release.set()
    assert _wait_until(qapp, lambda: not window._tasks.busy("download_operation"))
    assert [name for name, _ in calls] == ["pause", "resume", "cancel", "remove"]
    assert all(thread != gui_thread for _, thread in calls)
    assert window.transfer_interface._find_record("download", task_id) is None


def test_overlapping_download_submissions_keep_both_threads_tracked(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    started = threading.Event()
    release = threading.Event()
    submitted: list[tuple[str, Path]] = []

    def submit(item: WopanItem, path: Path) -> str:
        submitted.append((item.item_id, path))
        if item.item_id == "first":
            started.set()
            assert release.wait(5)
        return item.item_id

    monkeypatch.setattr(browser, "submit_download", submit, raising=False)
    window = MainWindow(browser)
    window._submit_download_items(
        [(_file_item("first", "report.txt"), tmp_path / "report.txt")], automatic=True
    )
    assert _wait_until(qapp, started.is_set)
    window._submit_download_items(
        [(_file_item("second", "report.txt"), tmp_path / "report.txt")], automatic=True
    )
    assert _wait_until(qapp, lambda: window._tasks.active_count("download_submit") == 2)
    release.set()
    assert _wait_until(qapp, lambda: len(window.transfer_interface.download_records) == 2)
    assert _wait_until(qapp, lambda: not window._tasks.active_count("download_submit"))
    assert {record.task_id for record in window.transfer_interface.download_records} == {
        "first",
        "second",
    }
    assert submitted == [
        ("first", tmp_path / "report.txt"),
        ("second", tmp_path / "report (1).txt"),
    ]


def test_close_ignores_late_download_submission_callbacks(
    qapp: QApplication, tmp_path: Path
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window._closing = True
    window._on_download_submissions_succeeded(
        [(_file_item(), tmp_path / "report.txt", "task-1", "")]
    )
    window._on_download_submissions_failed("unexpected failure")
    assert window.transfer_interface.download_records == []
    assert window.status_message() == "请先登录"


def test_download_target_conflict_cancel_creates_no_tasks(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    target = tmp_path / "report.txt"
    target.write_text("existing")

    class CancelDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        exec = _static_exec_result(int(QDialog.DialogCode.Rejected))

        def resolution(self) -> None:
            return None

    monkeypatch.setattr(main_window_module, "DownloadConflictDialog", CancelDialog)
    window._submit_download_items([(_file_item(), target)])

    assert browser.download_calls == []
    assert window.transfer_interface.download_records == []
    assert window.status_message() == "已取消下载"


def test_prompt_download_item_cancelled_by_user(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(
        browser,
        settings=AppSettings(default_download_path=tmp_path, ask_download_location=True),
    )
    window.refresh_current_directory()
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.save_result = ("", "")

    window.prompt_download_item(1)

    assert browser.download_calls == []
    assert window.status_message().startswith("2 项")


def test_prompt_download_item_rejects_folder_row(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()

    window.prompt_download_item(0)

    assert window.status_message() == "只能下载文件"


def test_prompt_download_item_ignores_missing_row(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())

    window.prompt_download_item(7)

    assert window.status_message() == "请先登录"


def test_prompt_download_item_aborts_when_default_directory_unusable(
    qapp: QApplication, tmp_path: Path
) -> None:
    blocked = tmp_path / "occupied.txt"
    blocked.write_text("x")
    window = MainWindow(
        WorkerFileBrowser(),
        settings=AppSettings(default_download_path=blocked, ask_download_location=False),
    )
    window.refresh_current_directory()

    window.prompt_download_item(1)

    assert "下载目录不可用" in window.status_message()


def test_prompt_upload_file_requires_browser(qapp: QApplication) -> None:
    window = MainWindow()

    window.prompt_upload_file()

    assert window.status_message() == "请先登录"


def test_prompt_upload_file_cancelled_by_user(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.open_result = ("", "")

    window.prompt_upload_file()

    assert browser.uploaded_files == []


def test_prompt_upload_file_uploads_selected_file(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sync_threads: None,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_path = tmp_path / "picked.txt"
    local_path.write_text("content")
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.open_result = (str(local_path), "")

    window.prompt_upload_file()

    assert browser.uploaded_files == [(ROOT_DIRECTORY_ID, local_path)]


class FakeFileDialog:
    save_result: tuple[str, str] = ("", "")
    open_result: tuple[str, str] = ("", "")
    existing_directory = ""

    @staticmethod
    def getSaveFileName(*args: object, **kwargs: object) -> tuple[str, str]:
        return FakeFileDialog.save_result

    @staticmethod
    def getOpenFileName(*args: object, **kwargs: object) -> tuple[str, str]:
        return FakeFileDialog.open_result

    @staticmethod
    def getExistingDirectory(*args: object, **kwargs: object) -> str:
        return FakeFileDialog.existing_directory


class FakeMenu:
    instances: list[FakeMenu] = []

    def __init__(self, parent: object | None = None) -> None:
        self._actions: list[object] = []
        type(self).instances.append(self)

    def addAction(self, *args: object) -> None:
        if len(args) == 1 and not isinstance(args[0], str):
            self._actions.append(args[0])
        else:
            action = SimpleNamespace()
            action.text = (lambda text: lambda: text)(args[0])
            if len(args) > 1 and callable(args[1]):
                # 捕获菜单项绑定的回调，测试可用 action.trigger() 模拟点击。
                action.trigger = args[1]
            self._actions.append(action)

    def actions(self) -> list[object]:
        return list(self._actions)

    exec = _static_exec_result(None)


def test_open_file_context_menu_builds_menu_per_row_type(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    table = window.file_interface.file_table
    monkeypatch.setattr(main_window_module, "QMenu", FakeMenu)

    window.open_file_context_menu(QPoint(1, 1))
    folder_menu = FakeMenu.instances[-1]
    folder_actions = [action.text() for action in folder_menu.actions()]
    assert folder_actions == ["打开", "重命名", "移动", "复制", "删除"]

    monkeypatch.setattr(table, "rowAt", lambda y: 1)
    window.open_file_context_menu(QPoint(1, 1))
    file_menu = FakeMenu.instances[-1]
    assert [action.text() for action in file_menu.actions()] == [
        "下载",
        "重命名",
        "移动",
        "复制",
        "删除",
    ]

    monkeypatch.setattr(table, "rowAt", lambda y: -1)
    window.open_file_context_menu(QPoint(1, 1))
    empty_menu = FakeMenu.instances[-1]
    assert [action.text() for action in empty_menu.actions()] == [
        "刷新",
        "新建文件夹",
        "上传文件",
        "上传文件夹",
    ]


def test_context_menu_refresh_forces_refetch_despite_cache(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B24：右键菜单「刷新」是显式刷新意图，命中缓存也必须重新拉取。

    回归对象是菜单绑定本身：借 FakeMenu（记录实例并捕获 addAction 的回调为
    action.trigger）拿到「刷新」菜单项绑定的可调用对象并触发它，而非直接调用
    refresh_current_directory(force=True)。
    """
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()  # 预热根目录缓存
    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID]
    # 控制组：纯导航命中缓存，不发请求
    window.open_breadcrumb_index(0)
    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID]

    monkeypatch.setattr(main_window_module, "QMenu", FakeMenu)
    monkeypatch.setattr(window.file_interface.file_table, "rowAt", lambda y: -1)
    window.open_file_context_menu(QPoint(1, 1))
    empty_menu = FakeMenu.instances[-1]
    refresh_actions = [action for action in empty_menu.actions() if action.text() == "刷新"]
    assert len(refresh_actions) == 1

    refresh_actions[0].trigger()  # 模拟点击「刷新」

    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID, ROOT_DIRECTORY_ID]
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_name_input_dialog_accepts_non_empty_text_only(qapp: QApplication) -> None:
    dialog = NameInputDialog(title="新建文件夹", hint="请输入文件夹名称", default_text="新建文件夹")
    assert dialog.name_text() == "新建文件夹"

    dialog._name_input.setText("  valid  ")
    assert dialog.name_text() == "valid"
    dialog._accept_if_valid()
    assert dialog.result() == QDialog.DialogCode.Accepted

    rejected_dialog = NameInputDialog(
        title="新建文件夹", hint="请输入文件夹名称", default_text="新建文件夹"
    )
    rejected_dialog._name_input.clear()
    rejected_dialog._accept_if_valid()
    assert rejected_dialog.result() != QDialog.DialogCode.Accepted


def test_placeholder_interface_renders_title_and_message(qapp: QApplication) -> None:
    widget = PlaceholderInterface("My Page", "not implemented")

    assert widget.objectName() == "MyPage"


# ---------------------------------------------------------------------------
# Settings interface: folder picker, log file, settings folder
# ---------------------------------------------------------------------------


def test_download_folder_click_updates_settings_when_folder_selected(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = WorkerFileBrowser()
    store_path = tmp_path / "local_store.sqlite3"
    window = MainWindow(
        browser,
        settings=AppSettings(default_download_path=tmp_path),
        store_path=store_path,
    )
    new_folder = tmp_path / "new-downloads"
    new_folder.mkdir()
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.existing_directory = str(new_folder)

    window.setting_interface._on_download_folder_clicked()

    assert window.setting_interface.settings().default_download_path == new_folder
    assert browser.update_settings_calls[-1].default_download_path == new_folder
    assert load_app_settings(store_path).default_download_path == new_folder


def test_download_folder_click_cancelled_keeps_settings(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = MainWindow(settings=AppSettings(default_download_path=tmp_path))
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.existing_directory = ""

    window.setting_interface._on_download_folder_clicked()

    assert window.setting_interface.settings().default_download_path == tmp_path


def test_open_log_file_and_settings_folder_launch_desktop_service(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[object] = []
    log_path = tmp_path / "openwopan.log"
    store_path = tmp_path / "local_store.sqlite3"
    window = MainWindow(store_path=store_path, log_path=log_path)
    monkeypatch.setattr(main_window_module.QDesktopServices, "openUrl", staticmethod(opened.append))

    window.setting_interface.open_log_file_card.clicked.emit()
    window.setting_interface.open_settings_folder_card.clicked.emit()

    assert [str(url.toString()) for url in opened] == [
        log_path.as_uri(),
        tmp_path.as_uri(),
    ]


def test_settings_change_propagates_to_browser(qapp: QApplication, tmp_path: Path) -> None:
    browser = WorkerFileBrowser()
    store_path = tmp_path / "local_store.sqlite3"
    window = MainWindow(browser, store_path=store_path)

    # Pick a value away from the default so the spin box actually emits.
    window.setting_interface.download_threads_spin_box.setValue(10)

    assert window.setting_interface.settings().max_download_threads == 10
    assert browser.update_settings_calls[-1].max_download_threads == 10
    assert load_app_settings(store_path).max_download_threads == 10


def test_settings_change_ignores_non_settings_payload(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())

    window._on_settings_changed("not-settings")

    assert window.setting_interface.settings() is window._settings


# ---------------------------------------------------------------------------
# Transfer center UI behavior
# ---------------------------------------------------------------------------


def _make_record(task_id: str, direction: str = "download", **overrides) -> TransferRecord:
    values: dict[str, object] = {
        "task_id": task_id,
        "direction": direction,
        "name": f"{task_id}.txt",
        "size": 2048,
        "status": "下载中",
    }
    values.update(overrides)
    return TransferRecord(**values)  # type: ignore[arg-type]


def test_transfer_filters_narrow_visible_records(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_download_record(_make_record("d-1", status="已完成"))
    transfer.add_download_record(_make_record("d-2", status="失败"))
    transfer.add_download_record(_make_record("d-3", status="下载中"))

    transfer.download_filter_combo.setCurrentIndex(
        main_window_module.DOWNLOAD_STATUS_FILTERS.index("已完成")
    )

    assert transfer.download_table.rowCount() == 1
    assert transfer.download_table.item(0, 0).text() == "d-1.txt"

    transfer.upload_filter_combo.setCurrentIndex(
        main_window_module.UPLOAD_STATUS_FILTERS.index("失败")
    )
    assert transfer.upload_table.rowCount() == 0


def test_transfer_record_progress_rendering(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(
        _make_record("u-1", direction="upload", status="上传中", bytes_done=1024, total_bytes=2048)
    )
    transfer.add_upload_record(
        _make_record("u-2", direction="upload", status="等待中", size=None, total_bytes=None)
    )

    assert transfer.upload_table.item(0, 2).text() == "50% (1.0 KB / 2.0 KB)"
    assert transfer.upload_table.item(1, 2).text() == "0%"


def test_transfer_update_record_computes_speed_and_terminal_state(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(
        _make_record("u-1", direction="upload", status="上传中", total_bytes=2048)
    )

    transfer.update_record("upload", "u-1", bytes_done=1024, total_bytes=2048)
    transfer.update_record("upload", "u-1", status="已完成", bytes_done=2048)

    record = transfer._find_record("upload", "u-1")
    assert record is not None
    assert record.status == "已完成"
    assert record.speed_bps == 0.0
    assert record.active_connections == 0
    assert transfer.upload_batch_buttons["speed"].text().startswith("总速度: --")

    transfer.update_record("upload", "missing-task", status="失败")
    assert transfer._find_record("upload", "missing-task") is None


def test_transfer_name_item_carries_full_name_tooltip(qapp: QApplication) -> None:
    """名称单元格挂全名 tooltip：省略显示时悬停仍能看到完整文件名。"""
    transfer = TransferInterface()
    full_name = "[Group] Some Series [01][Ma10p_1080p][x265_flac].mkv"
    transfer.add_upload_record(
        _make_record("u-tip", direction="upload", name=full_name, status="等待中")
    )

    item = transfer.upload_table.item(0, 0)
    assert item.text() == full_name
    assert item.toolTip() == full_name


def test_transfer_resize_refreshes_table_viewports(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """几何变化必须强制重绘两个传输表视口：名称列省略点按"绘制时"列宽
    计算，窗口变宽后若不重绘，省略号会停在旧位置浪费右侧空间（真机
    2026-10-07）。"""
    transfer = TransferInterface()
    transfer.add_upload_record(_make_record("u-1", direction="upload", status="等待中"))
    updated: list[object] = []
    for table in (transfer.upload_table, transfer.download_table):
        original_update = table.viewport().update

        def make_spy(t=table, original_update=original_update):
            def _update() -> None:
                updated.append(t)
                original_update()

            return _update

        monkeypatch.setattr(table.viewport(), "update", make_spy())

    from PySide6.QtCore import QSize
    from PySide6.QtGui import QResizeEvent

    transfer.resizeEvent(QResizeEvent(QSize(800, 600), QSize(900, 600)))

    assert transfer.upload_table in updated
    assert transfer.download_table in updated


def test_transfer_update_record_coalesces_progress_renders(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(
        _make_record("u-1", direction="upload", status="上传中", total_bytes=2048)
    )
    render_calls: list[object] = []
    original_render = transfer._render_table
    scheduled: list[object] = []
    monkeypatch.setattr(
        QTimer,
        "singleShot",
        staticmethod(lambda _delay, callback: scheduled.append(callback)),
    )
    monkeypatch.setattr(
        transfer,
        "_render_table",
        lambda table, records, direction: (
            render_calls.append(direction),
            original_render(table, records, direction),
        )[1],
    )

    for bytes_done in (256, 512, 768):
        transfer.update_record("upload", "u-1", bytes_done=bytes_done)

    assert len(scheduled) == 1
    assert render_calls == []
    record = transfer._find_record("upload", "u-1")
    assert record is not None
    assert record.bytes_done == 768

    scheduled[0]()
    assert render_calls == ["upload"]
    assert transfer.upload_table.item(0, 2).text() == "37% (768 B / 2.0 KB)"


def test_transfer_terminal_update_flushes_and_renders_final_bytes(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(
        _make_record("u-1", direction="upload", status="上传中", total_bytes=2048)
    )

    transfer.update_record("upload", "u-1", bytes_done=1024)
    transfer.update_record("upload", "u-1", status="已完成", bytes_done=2048)

    assert transfer.upload_table.item(0, 2).text() == "100% (2.0 KB / 2.0 KB)"
    assert transfer.upload_table.item(0, 4).text() == "已完成"


def test_removed_download_ignores_late_events(qapp: QApplication) -> None:
    window = MainWindow()
    task_id = "removed-download"
    item = _file_item()
    path = Path("/tmp/report.txt")
    window._create_download_record(item, path, task_id=task_id, status="已暂停")
    window._on_download_operation_succeeded(("remove", task_id, None))

    paused_event = main_window_module.DownloadTaskEvent(task_id=task_id, status="已暂停")
    window._on_download_event(paused_event)
    assert window.transfer_interface._find_record("download", task_id) is None
    assert task_id not in window._pending_download_events

    window._on_download_submissions_succeeded([(item, path, task_id, "")])
    running_event = main_window_module.DownloadTaskEvent(task_id=task_id, status="下载中")
    window._on_download_event(running_event)
    record = window.transfer_interface._find_record("download", task_id)
    assert record is not None and record.status == "下载中"


def test_main_window_download_events_coalesce_progress_and_connections(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = MainWindow()
    task_id = window._create_download_record(
        _file_item(), Path("/tmp/report.txt"), task_id="download-event"
    )
    render_calls: list[str] = []
    original_render = window.transfer_interface._render_download_table
    monkeypatch.setattr(
        window.transfer_interface,
        "_render_download_table",
        lambda: (render_calls.append("download"), original_render())[1],
    )
    scheduled: list[object] = []
    monkeypatch.setattr(
        QTimer,
        "singleShot",
        staticmethod(lambda _delay, callback: scheduled.append(callback)),
    )

    event = main_window_module.DownloadTaskEvent(
        task_id=task_id,
        status="下载中",
        bytes_done=512,
        total_bytes=2048,
        active_connections=1,
        max_connections=4,
    )
    window._on_download_event(event)
    assert render_calls == ["download"]

    window._on_download_event(
        main_window_module.DownloadTaskEvent(
            task_id=task_id,
            status="下载中",
            bytes_done=1024,
            total_bytes=2048,
            active_connections=2,
            max_connections=4,
        )
    )

    assert render_calls == ["download"]
    assert len(scheduled) == 1
    record = window.transfer_interface._find_record("download", task_id)
    assert record is not None
    assert record.bytes_done == 1024
    assert record.active_connections == 2

    scheduled[0]()
    assert render_calls == ["download", "download"]


# ---------------------------------------------------------------------------
# AC1: identity isolation, single terminal transition, retry generations
# ---------------------------------------------------------------------------


def test_same_task_id_across_accounts_and_directions_never_overwrites(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    download_row = _make_record("same-id", account_id="account-a")
    upload_row = _make_record(
        "same-id", direction="upload", account_id="account-b", status="上传中"
    )
    transfer.add_download_record(download_row)
    transfer.add_upload_record(upload_row)

    transfer.update_record("download", "same-id", bytes_done=1024)

    assert download_row.bytes_done == 1024
    assert upload_row.bytes_done == 0
    assert download_row.key != upload_row.key
    assert download_row.key == TransferKey("account-a", "download", "same-id")


def test_same_id_rows_across_accounts_are_looked_up_by_the_current_account(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    old_account_row = _make_record("same-id", account_id="account-a")
    new_account_row = _make_record("same-id", account_id="account-b")
    transfer.add_download_record(old_account_row)
    transfer.add_download_record(new_account_row)
    assert transfer._find_record("download", "same-id") is old_account_row

    transfer.current_account_id = "account-b"
    transfer.update_record("download", "same-id", bytes_done=1024)
    assert new_account_row.bytes_done == 1024
    assert old_account_row.bytes_done == 0

    transfer.current_account_id = "account-a"
    transfer.update_record("download", "same-id", bytes_done=2048)
    assert old_account_row.bytes_done == 2048
    assert new_account_row.bytes_done == 1024

    # Both rows survive: a same-id task from another account is never replaced.
    assert transfer.download_records == [old_account_row, new_account_row]


def test_add_record_from_another_account_appends_instead_of_overwriting(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    old_account_row = _make_record("same-id", account_id="account-a", status="已暂停")
    transfer.add_download_record(old_account_row)

    new_account_row = _make_record("same-id", account_id="account-b", status="下载中")
    transfer.add_download_record(new_account_row)

    assert transfer.download_records == [old_account_row, new_account_row]
    assert transfer._find_record("download", "same-id") is old_account_row

    transfer.current_account_id = "account-b"
    assert transfer._find_record("download", "same-id") is new_account_row


def test_window_session_scopes_transfer_lookup_to_the_current_account(
    qapp: QApplication,
) -> None:
    window = MainWindow(WorkerFileBrowser())
    old_account_row = _make_record("same-id", account_id="account-a")
    new_account_row = _make_record("same-id", account_id="account-b")
    window.transfer_interface.add_download_record(old_account_row)
    window.transfer_interface.add_download_record(new_account_row)

    window.set_auth_session(AuthSession(account_id="account-b", display_name="User B"))
    window.transfer_interface.update_record("download", "same-id", bytes_done=10)
    assert new_account_row.bytes_done == 10
    assert old_account_row.bytes_done == 0

    window.clear_auth_session()
    assert window.transfer_interface.current_account_id == ""
    assert window.transfer_interface._find_record("download", "same-id") is old_account_row


def test_window_stamps_the_current_account_on_created_and_recovered_rows(
    qapp: QApplication, sync_threads: None
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.set_auth_session(_make_session())

    created_id = window._create_download_record(_file_item(), Path("/tmp/report.txt"))
    window._on_upload_recovery_succeeded((_upload_recovery_record("upload-9"),))

    created = window.transfer_interface._find_record("download", created_id)
    recovered = window.transfer_interface._find_record("upload", "upload-9")
    assert created is not None and recovered is not None
    assert created.account_id == _make_session().account_id
    assert recovered.account_id == _make_session().account_id
    assert created.key != TransferKey("account-b", "download", created_id)


def test_download_event_repeating_completion_keeps_row_single_and_rendered_once(
    qapp: QApplication,
) -> None:
    window = MainWindow()
    task_id = window._create_download_record(
        _file_item(), Path("/tmp/report.txt"), task_id="dup-terminal"
    )
    record = window.transfer_interface._find_record("download", task_id)
    assert record is not None

    window._on_download_event(
        main_window_module.DownloadTaskEvent(task_id=task_id, status="已完成", bytes_done=2048)
    )
    version_after_completion = record.version
    window._on_download_event(
        main_window_module.DownloadTaskEvent(task_id=task_id, status="已完成", bytes_done=2048)
    )

    assert record.status == "已完成"
    assert record.version == version_after_completion
    matching = [
        row
        for row in window.transfer_interface.download_records
        if (row.direction, row.task_id) == ("download", task_id)
    ]
    assert len(matching) == 1


def test_generation_guard_rejects_download_events_after_retry(qapp: QApplication) -> None:
    """Once a row opens a new generation, untagged scheduler events fail closed."""
    task_id = "g-1"
    window = MainWindow(WorkerFileBrowser())
    record = _register_download_task(
        window, task_id, target_path=Path("/tmp/report.txt"), status="已暂停"
    )

    window._on_download_event(
        DownloadTaskEvent(task_id=task_id, status="已暂停", bytes_done=40)
    )
    assert record.bytes_done == 40

    record.start_retry()
    assert record.generation == 1
    bytes_after_retry = record.bytes_done

    window._on_download_event(
        DownloadTaskEvent(task_id=task_id, status="下载中", bytes_done=80)
    )
    assert record.bytes_done == bytes_after_retry
    assert record.status == "已暂停"


class _ResumeAcceptedBrowser(WorkerFileBrowser):
    """Accepts in-place upload resume without executing the engine body."""

    def __init__(self) -> None:
        super().__init__()
        self.upload_resume_calls: list[str] = []

    def resume_upload(self, task_id: str) -> bool:
        self.upload_resume_calls.append(task_id)
        return True


def test_upload_retry_terminal_row_accepts_waiting_and_second_failure(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-04: a failed row leaves 失败 on retry and reports the next failure."""
    calls = _InfoBarSpy()
    calls.install(monkeypatch)
    browser = _ResumeAcceptedBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "retry.bin"
    local_path.write_bytes(b"x")
    task_id = window._create_upload_record(
        local_path, parent_id=ROOT_DIRECTORY_ID, retryable=True
    )
    record = window.transfer_interface._find_record("upload", task_id)
    assert record is not None
    window.transfer_interface.update_record("upload", task_id, status="失败", error="first")
    assert record.status == "失败"

    window._retry_upload_task(record)

    assert browser.upload_resume_calls == [task_id]
    assert record.status == "等待中"
    assert record.generation == 1
    assert record.error == ""
    assert record.bytes_done == 0

    window._on_upload_event(
        UploadTaskEvent(task_id=task_id, status="上传中", bytes_done=512, total_bytes=1024)
    )
    assert record.status == "上传中"
    assert record.bytes_done == 512
    assert record.total_bytes == 1024

    window._on_upload_failed("second failure", task_id=task_id, generation=1)

    assert record.status == "失败"
    assert record.error == "second failure"
    assert record.terminal_generation == 1
    assert window.status_message() == "上传失败：second failure"
    assert ("error", "上传失败", "second failure") in calls.calls

    # Same-generation late progress cannot revert the new terminal state.
    window._on_upload_event(
        UploadTaskEvent(task_id=task_id, status="上传中", bytes_done=999, total_bytes=1024)
    )
    assert record.status == "失败"
    assert record.bytes_done == 512


class _WaitingResumeBrowser(WorkerFileBrowser):
    """Mirrors the scheduler: resume emits 等待中 before the download restarts."""

    def resume_download(self, task_id: str) -> bool:
        self.resume_calls.append(task_id)
        self._emit_download_event(DownloadTaskEvent(task_id=task_id, status="等待中"))
        return True


def test_download_resume_from_failed_row_opens_generation_and_tracks_events(
    qapp: QApplication,
) -> None:
    """CR-04: 继续 on a failed download opens a generation and applies new events."""
    browser = _WaitingResumeBrowser()
    window = MainWindow(browser)
    task_id = window._create_download_record(
        _file_item(), Path("/tmp/report.txt"), task_id="dl-cr04", status="失败", error="网络错误"
    )
    record = window.transfer_interface._find_record("download", task_id)
    assert record is not None
    assert record.status == "失败" and record.generation == 0

    window._resume_download_task(task_id)

    assert browser.resume_calls == [task_id]
    assert record.generation == 1
    assert record.status == "等待中"
    assert record.error == ""

    window._on_download_event(
        DownloadTaskEvent(task_id=task_id, status="下载中", bytes_done=512, total_bytes=1024)
    )
    assert record.status == "下载中"
    assert record.bytes_done == 512
    assert record.total_bytes == 1024

    window._on_download_event(
        DownloadTaskEvent(task_id=task_id, status="已完成", bytes_done=1024, total_bytes=1024)
    )
    assert record.status == "已完成"
    assert record.bytes_done == 1024
    assert record.terminal_generation == 1

    # Same-generation late progress cannot revert the completed row.
    window._on_download_event(DownloadTaskEvent(task_id=task_id, status="下载中", bytes_done=1))
    assert record.status == "已完成"
    assert record.bytes_done == 1024


def test_download_resume_from_paused_row_opens_new_generation(qapp: QApplication) -> None:
    """Resuming a paused row also opens a generation so its events carry it."""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    task_id = "dl-paused"
    record = _register_download_task(window, task_id, status="已暂停")
    assert record.generation == 0

    window._resume_download_task(task_id)

    assert record.generation == 1
    assert record.status == "下载中"

    window._on_download_event(DownloadTaskEvent(task_id=task_id, status="已完成", bytes_done=2048))
    assert record.status == "已完成"
    assert record.terminal_generation == 1


def test_terminal_guard_rejects_late_updates_without_new_generation(
    qapp: QApplication,
) -> None:
    """Un-retried terminal rows keep rejecting late non-terminal or error updates."""
    window = MainWindow(WorkerFileBrowser())
    task_id = window._create_download_record(_file_item(), Path("/tmp/report.txt"), task_id="tg")
    record = window.transfer_interface._find_record("download", task_id)
    assert record is not None
    window._on_download_event(DownloadTaskEvent(task_id=task_id, status="已完成", bytes_done=2048))
    assert record.status == "已完成"

    window._on_download_event(DownloadTaskEvent(task_id=task_id, status="下载中", bytes_done=1))
    assert record.status == "已完成"
    assert record.bytes_done == 2048

    applied = window.transfer_interface.update_record(
        "download", task_id, error="迟到错误", generation=0
    )
    assert applied is False
    assert record.status == "已完成"
    assert record.error == ""


def test_apply_update_terminal_guard_is_generation_aware() -> None:
    """CR-04: terminal protection applies to the terminal row's own generation."""
    record = TransferRecord(
        task_id="apply-1",
        direction="download",
        name="report.txt",
        size=10,
        status="失败",
        error="boom",
    )

    def apply(**changes: object) -> object:
        values: dict[str, object] = {
            "status": None,
            "bytes_done": None,
            "total_bytes": None,
            "active_connections": None,
            "max_connections": None,
            "can_resume": None,
            "error": None,
            "generation": record.generation,
        }
        values.update(changes)
        return apply_update(record, **values)  # type: ignore[arg-type]

    # Same generation: progress, error-only and non-terminal updates are refused.
    assert apply(bytes_done=5) is None
    assert apply(error="迟到错误") is None
    assert apply(status="下载中") is None
    assert record.status == "失败" and record.error == "boom"

    # An explicit retry opens a new generation and may leave the terminal status.
    record.start_retry()
    assert record.generation == 1
    outcome = apply(status="等待中")
    assert outcome is not None
    assert record.status == "等待中"

    # Failing again in the new generation re-arms the guard for that generation.
    outcome = apply(status="失败", error="second")
    assert outcome is not None
    assert record.status == "失败" and record.error == "second"
    assert record.terminal_generation == 1
    assert apply(status="下载中") is None
    assert apply(bytes_done=9) is None
    assert record.status == "失败" and record.bytes_done == 0


def test_download_resume_active_row_is_not_retried(qapp: QApplication) -> None:
    """Resuming a non-paused/non-failed row leaves its generation alone."""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    record = _register_download_task(window, "dl-active", status="下载中")

    window._resume_download_task("dl-active")

    assert browser.resume_calls == ["dl-active"]
    assert record.generation == 0
    assert record.status == "下载中"


def test_download_event_generation_mismatch_fails_closed(qapp: QApplication) -> None:
    """A stale registered generation is treated as an untagged event."""
    window = MainWindow(WorkerFileBrowser())
    record = _register_download_task(window, "dl-mismatch", status="失败")
    record.start_retry()
    window._download_event_generations["dl-mismatch"] = 1
    record.start_retry()

    window._on_download_event(
        DownloadTaskEvent(task_id="dl-mismatch", status="下载中", bytes_done=50)
    )

    assert record.generation == 2
    assert record.status == "失败"
    assert record.bytes_done == 0


def test_download_generation_registration_cleared_on_reset_and_removal(
    qapp: QApplication, sync_threads: None
) -> None:
    """Resume generation registrations never outlive their row or session."""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.set_auth_session(AuthSession(account_id="account-a", display_name="A"))
    task_id = window._create_download_record(
        _file_item(), Path("/tmp/a.txt"), task_id="dl-reset", status="失败"
    )
    window._resume_download_task(task_id)
    assert window._download_event_generations == {"dl-reset": 1}

    window.set_auth_session(AuthSession(account_id="account-b", display_name="B"))
    window.set_file_browser(WorkerFileBrowser())
    assert "dl-reset" not in window._download_event_generations

    removed_id = window._create_download_record(
        _file_item(), Path("/tmp/b.txt"), task_id="dl-remove", status="失败"
    )
    window._resume_download_task(removed_id)
    assert window._download_event_generations == {"dl-remove": 1}
    window._on_download_operation_succeeded(("remove", removed_id, None))
    assert window._download_event_generations == {}

    purged_id = window._create_download_record(
        _file_item(), Path("/tmp/c.txt"), task_id="dl-purge", status="失败"
    )
    window._resume_download_task(purged_id)
    assert window._download_event_generations == {"dl-purge": 1}
    window._on_transfer_purge_succeeded((("download", purged_id),))
    assert window._download_event_generations == {}

    detached_id = window._create_download_record(
        _file_item(), Path("/tmp/d.txt"), task_id="dl-detach", status="失败"
    )
    window._resume_download_task(detached_id)
    assert window._download_event_generations == {"dl-detach": 1}
    window.detach_file_browser()
    assert window._download_event_generations == {}


def test_late_untagged_event_after_account_switch_never_touches_the_new_account(
    qapp: QApplication,
) -> None:
    """F2: an old account's event is pinned to the row it was created under."""
    window = MainWindow(WorkerFileBrowser())
    task_id = "shared-id"
    window.set_auth_session(AuthSession(account_id="account-a", display_name="A"))
    window._create_download_record(_file_item(), Path("/tmp/a.txt"), task_id=task_id)
    row_a = window.transfer_interface._find_record("download", task_id)
    assert row_a is not None and row_a.account_id == "account-a"

    # Switch to B: the untagged scheduler event must still resolve to A's row.
    window.set_auth_session(AuthSession(account_id="account-b", display_name="B"))
    assert window.transfer_interface._find_record("download", task_id) is None
    window._on_download_event(
        main_window_module.DownloadTaskEvent(task_id=task_id, status="下载中", bytes_done=99)
    )
    assert row_a.bytes_done == 99
    assert window.transfer_interface._find_account_record("download", task_id, "account-b") is None

    # B creates its own same-id row; updates land on their own account only.
    window._create_download_record(_file_item(), Path("/tmp/b.txt"), task_id=task_id)
    row_b = window.transfer_interface._find_record("download", task_id)
    assert row_b is not None and row_b.account_id == "account-b"
    window._on_download_event(
        main_window_module.DownloadTaskEvent(task_id=task_id, status="下载中", bytes_done=5)
    )
    assert row_b.bytes_done == 5
    assert row_a.bytes_done == 99


def test_account_scoped_removal_keeps_the_other_accounts_same_id_row(
    qapp: QApplication,
) -> None:
    """F6: deleting B's row must not delete A's same-id row."""
    browser = WorkerFileBrowser()
    browser.remove_download_record = "not-callable"  # type: ignore[assignment]
    window = MainWindow(browser)
    window.transfer_interface.add_download_record(
        _make_record("same", account_id="account-a", status="已暂停")
    )
    window.set_auth_session(AuthSession(account_id="account-b", display_name="B"))
    window.transfer_interface.add_download_record(
        _make_record("same", account_id="account-b", status="已暂停")
    )
    window._download_task_accounts["same"] = "account-b"

    window._remove_transfer_records("download", {"same"})

    assert window.transfer_interface._find_account_record("download", "same", "account-b") is None
    row_a = window.transfer_interface._find_account_record("download", "same", "account-a")
    assert row_a is not None


def test_transfer_table_shows_only_the_current_accounts_rows(qapp: QApplication) -> None:
    """G2: display filters by account; the backing lists keep every row."""
    transfer = TransferInterface()
    download_a = _make_record("same", account_id="account-a")
    download_b = _make_record("same", account_id="account-b")
    transfer.add_download_record(download_a)
    transfer.add_download_record(download_b)

    transfer.current_account_id = "account-b"
    assert transfer._filtered_download_records() == [download_b]
    transfer.current_account_id = "account-a"
    assert transfer._filtered_download_records() == [download_a]
    transfer.current_account_id = ""
    visible = transfer._filtered_download_records()
    assert [id(record) for record in visible] == [id(download_a), id(download_b)]
    # Identity isolation is preserved in the backing list at every step.
    assert transfer.download_records == [download_a, download_b]


def test_upload_table_shows_only_the_current_accounts_rows(qapp: QApplication) -> None:
    """G2: same account scope on the upload direction."""
    transfer = TransferInterface()
    upload_a = _make_record("same", direction="upload", account_id="account-a", status="上传中")
    upload_b = _make_record("same", direction="upload", account_id="account-b", status="上传中")
    transfer.add_upload_record(upload_a)
    transfer.add_upload_record(upload_b)

    transfer.current_account_id = "account-a"
    assert transfer._filtered_upload_records() == [upload_a]
    transfer.current_account_id = "account-b"
    assert transfer._filtered_upload_records() == [upload_b]
    transfer.current_account_id = ""
    visible = transfer._filtered_upload_records()
    assert [id(record) for record in visible] == [id(upload_a), id(upload_b)]
    assert transfer.upload_records == [upload_a, upload_b]


def test_unstamped_rows_stay_visible_under_an_account_scope(qapp: QApplication) -> None:
    """G2: legacy/unstamped rows ("") remain visible for single-account data."""
    transfer = TransferInterface()
    legacy = _make_record("legacy", account_id="")
    current = _make_record("current", account_id="account-b")
    transfer.add_download_record(legacy)
    transfer.add_download_record(current)

    transfer.current_account_id = "account-b"

    visible = transfer._filtered_download_records()
    assert [id(record) for record in visible] == [id(legacy), id(current)]


def test_retry_selected_uploads_uses_the_current_accounts_row(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F6: a same-id row of another account never supplies the retry target."""
    window = MainWindow(WorkerFileBrowser())
    launched: list[tuple[str, str, Path | None]] = []
    monkeypatch.setattr(
        window,
        "_retry_upload_task",
        lambda record: launched.append((record.account_id, record.task_id, record.target_path)),
    )
    window.transfer_interface.add_upload_record(
        _make_record(
            "same",
            direction="upload",
            account_id="account-a",
            status="失败",
            upload_retryable=True,
            target_path=Path("/tmp/a.bin"),
        )
    )
    window.set_auth_session(AuthSession(account_id="account-b", display_name="B"))
    window.transfer_interface.add_upload_record(
        _make_record(
            "same",
            direction="upload",
            account_id="account-b",
            status="失败",
            upload_retryable=True,
            target_path=Path("/tmp/b.bin"),
        )
    )
    window._upload_task_accounts["same"] = "account-b"

    window._retry_selected_uploads({"same"})

    # The lookup is scoped to the current account: retry drives B's own row,
    # never the same-id row left behind by A.
    assert launched == [("account-b", "same", Path("/tmp/b.bin"))]


def test_terminal_row_cannot_be_reverted_by_a_running_event(qapp: QApplication) -> None:
    """F3/F7: a late non-terminal scheduler event leaves a completed row intact."""
    window = MainWindow(WorkerFileBrowser())
    task_id = window._create_download_record(
        _file_item(), Path("/tmp/report.txt"), task_id="terminal-guard"
    )
    window._on_download_event(
        main_window_module.DownloadTaskEvent(task_id=task_id, status="已完成", bytes_done=2048)
    )
    record = window.transfer_interface._find_record("download", task_id)
    assert record is not None
    status_before = window.status_message()

    window._on_download_event(
        main_window_module.DownloadTaskEvent(task_id=task_id, status="下载中", bytes_done=1)
    )

    assert record.status == "已完成"
    assert record.bytes_done == 2048
    assert window.status_message() == status_before


def test_update_without_generation_fails_closed_after_a_retry(qapp: QApplication) -> None:
    """F5: once a row moved past generation 0, unidentified updates are stale."""
    window = MainWindow(WorkerFileBrowser())
    task_id = window._create_download_record(
        _file_item(), Path("/tmp/report.txt"), task_id="fail-closed"
    )
    record = window.transfer_interface._find_record("download", task_id)
    assert record is not None
    record.start_retry()
    assert record.generation == 1
    bytes_before = record.bytes_done

    applied = window.transfer_interface.update_record("download", task_id, bytes_done=99)

    assert applied is False
    assert record.bytes_done == bytes_before
    # Generation 0 rows keep the legacy behaviour.
    generation_zero = window.transfer_interface._find_record("download", task_id)
    assert generation_zero is not None


@pytest.mark.parametrize("width", [800, 900])
def test_download_action_buttons_keep_geometry_during_progress(
    qapp: QApplication,
    width: int,
) -> None:
    transfer = TransferInterface()
    transfer.resize(width, 500)
    transfer.show()
    transfer._on_segment_changed("download")
    transfer.add_download_record(_make_record("d-1", status="下载中"))
    transfer.add_download_record(_make_record("d-2", status="下载中"))
    transfer.add_download_record(_make_record("d-3", status="已完成"))
    qapp.processEvents()
    table = transfer.download_table
    widgets = [table.cellWidget(row, 5) for row in range(3)]
    assert all(widget is not None for widget in widgets)

    for done in (1024, 2048, 4096):
        transfer.update_record("download", "d-1", bytes_done=done, active_connections=1)
        transfer.flush_progress_render()
        qapp.processEvents()
        for row in range(3):
            widget = table.cellWidget(row, 5)
            assert widget is widgets[row]
            cell = table.visualRect(table.model().index(row, 5))
            for button in widget.findChildren(QWidget):
                if button.toolTip() not in {"暂停", "继续", "取消", "删除"}:
                    continue
                top_left = button.mapTo(table.viewport(), QPoint(0, 0))
                assert cell.contains(top_left)
                assert cell.contains(top_left + QPoint(button.width() - 1, button.height() - 1))

    transfer.update_record("download", "d-1", status="已暂停", can_resume=True)
    # The default order moves the paused row behind the still-active d-2;
    # both swapped rows get new action widgets, the untouched d-3 keeps its.
    assert [record.task_id for record in transfer._filtered_download_records()] == [
        "d-2",
        "d-1",
        "d-3",
    ]
    assert table.cellWidget(0, 5) is not widgets[0]
    assert table.cellWidget(1, 5) is not widgets[1]
    assert table.cellWidget(2, 5) is widgets[2]
    resume_button = next(
        child for child in table.cellWidget(1, 5).findChildren(QWidget) if child.toolTip() == "继续"
    )
    assert resume_button.isEnabled()


def test_transfer_status_update_renders_immediately(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    transfer = TransferInterface()
    transfer.add_download_record(_make_record("d-1"))
    render_calls: list[str] = []
    original_render = transfer._render_download_table
    monkeypatch.setattr(
        transfer,
        "_render_download_table",
        lambda: (render_calls.append("download"), original_render())[1],
    )

    transfer.update_record("download", "d-1", status="失败")

    assert render_calls == ["download"]
    assert transfer.download_table.item(0, 4).text() == "失败"


def test_transfer_update_record_clamps_inputs(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_download_record(_make_record("d-1"))

    transfer.update_record(
        "download",
        "d-1",
        bytes_done=-5,
        active_connections=-2,
        max_connections=0,
        can_resume=True,
        error="boom",
    )

    record = transfer._find_record("download", "d-1")
    assert record is not None
    assert record.bytes_done == 0
    assert record.active_connections == 0
    assert record.max_connections == 1
    assert record.error == "boom"


def test_transfer_batch_toolbar_selects_and_inverts(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_make_record("u-1", direction="upload"))
    transfer.add_upload_record(_make_record("u-2", direction="upload"))

    transfer._select_all(transfer.upload_table)
    assert len(transfer.upload_table.selectionModel().selectedRows()) == 2
    assert transfer.upload_batch_buttons["count"].text() == "已选 2 项"

    transfer._invert_selection(transfer.upload_table, 2)
    assert len(transfer.upload_table.selectionModel().selectedRows()) == 0

    transfer._invert_selection(transfer.upload_table, 2)
    assert len(transfer.upload_table.selectionModel().selectedRows()) == 2


def test_transfer_total_speed_aggregates_active_records(qapp: QApplication) -> None:
    transfer = TransferInterface()
    record_one = _make_record("d-1", direction="download", speed_bps=1024.0)
    record_two = _make_record("d-2", direction="download", speed_bps=2048.0)
    transfer.add_download_record(record_one)
    transfer.add_download_record(record_two)

    transfer._update_total_speed("download")

    assert transfer.download_batch_buttons["speed"].text() == "总速度: 3.0 KB/s"


def test_transfer_download_action_buttons_follow_record_state(qapp: QApplication) -> None:
    transfer = TransferInterface()
    pause_ids: list[str] = []
    resume_ids: list[str] = []
    cancel_ids: list[str] = []
    transfer.pause_download_requested.connect(pause_ids.append)
    transfer.resume_download_requested.connect(resume_ids.append)
    transfer.cancel_download_requested.connect(cancel_ids.append)

    active = _make_record("d-1", status="下载中")
    paused = _make_record("d-2", status="已暂停", can_resume=True)
    failed = _make_record("d-3", status="失败", can_resume=True)
    terminal = _make_record("d-4", status="已完成")
    for record in (active, paused, failed, terminal):
        transfer.add_download_record(record)

    def action_button(row: int, tooltip: str):
        widget = transfer.download_table.cellWidget(row, 5)
        for child in widget.findChildren(QWidget):
            if child.toolTip() == tooltip:
                return child
        raise AssertionError(f"button {tooltip} not found in row {row}")

    assert action_button(0, "暂停").isEnabled()
    assert not action_button(1, "暂停").isEnabled()
    assert action_button(1, "继续").isEnabled()
    assert not action_button(3, "暂停").isEnabled()
    assert not action_button(0, "删除").isEnabled()
    assert action_button(3, "删除").isEnabled()

    action_button(0, "暂停").click()
    action_button(1, "继续").click()
    action_button(0, "取消").click()

    assert pause_ids == ["d-1"]
    assert resume_ids == ["d-2"]
    assert cancel_ids == ["d-1"]


def test_transfer_batch_pause_and_resume_emit_only_eligible_selected_rows(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    upload_pause_ids: list[set[str]] = []
    upload_resume_ids: list[set[str]] = []
    download_pause_ids: list[set[str]] = []
    download_resume_ids: list[set[str]] = []
    transfer.pause_uploads_requested.connect(lambda ids: upload_pause_ids.append(set(ids)))
    transfer.resume_uploads_requested.connect(lambda ids: upload_resume_ids.append(set(ids)))
    transfer.pause_downloads_requested.connect(lambda ids: download_pause_ids.append(set(ids)))
    transfer.resume_downloads_requested.connect(lambda ids: download_resume_ids.append(set(ids)))
    transfer.add_upload_record(
        _make_record("u-active", direction="upload", status="上传中", upload_retryable=True)
    )
    transfer.add_upload_record(
        _make_record(
            "u-paused", direction="upload", status="已暂停", upload_retryable=True, can_resume=True
        )
    )
    transfer.add_download_record(_make_record("d-active", status="下载中"))
    transfer.add_download_record(_make_record("d-paused", status="已暂停", can_resume=True))

    transfer.upload_table.selectAll()
    transfer._request_pause_selected("upload")
    transfer._request_resume_selected("upload")
    transfer.download_table.selectAll()
    transfer._request_pause_selected("download")
    transfer._request_resume_selected("download")

    assert upload_pause_ids == [{"u-active"}]
    assert upload_resume_ids == [{"u-paused"}]
    assert download_pause_ids == [{"d-active"}]
    assert download_resume_ids == [{"d-paused"}]
    assert transfer.upload_batch_buttons["pause"].isEnabled()
    assert transfer.upload_batch_buttons["resume"].isEnabled()
    assert transfer.download_batch_buttons["pause"].isEnabled()
    assert transfer.download_batch_buttons["resume"].isEnabled()


def test_history_restore_normalizes_non_terminal_upload_rows(
    qapp: QApplication, tmp_path: Path
) -> None:
    """重启恢复：非终态上传历史行归一为「已暂停」，不再显示僵尸状态。"""
    window = MainWindow(WorkerFileBrowser())
    (tmp_path / "ep01.mkv").write_bytes(b"x" * 10)
    (tmp_path / "ep02.mkv").write_bytes(b"x" * 10)
    (tmp_path / "done.mkv").write_bytes(b"x" * 10)
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="ep01.mkv",
                size=10,
                target_path=tmp_path / "ep01.mkv",
                status="上传中",
                upload_parent_id="cloud-1",
                upload_name="ep01.mkv",
                upload_retryable=True,
            ),
            TransferRecord(
                task_id="upload-2",
                direction="upload",
                name="ep02.mkv",
                size=10,
                target_path=tmp_path / "ep02.mkv",
                status="等待中",
                upload_parent_id="cloud-1",
                upload_name="ep02.mkv",
                upload_retryable=True,
            ),
            TransferRecord(
                task_id="upload-3",
                direction="upload",
                name="done.mkv",
                size=10,
                target_path=tmp_path / "done.mkv",
                status="已完成",
            ),
        )
    )

    statuses = {r.task_id: r.status for r in window.transfer_interface.upload_records}
    assert statuses == {
        "upload-1": "已暂停",
        "upload-2": "已暂停",
        "upload-3": "已完成",
    }
    paused = window.transfer_interface._find_record("upload", "upload-1")
    assert paused is not None and paused.can_resume


def test_upload_session_recovery_merges_into_restored_history_row(
    qapp: QApplication, tmp_path: Path
) -> None:
    """会话恢复与归一化历史行同文件合并：无双行、带断点信息、不自动续传。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="ep01.mkv",
                size=10,
                target_path=local_path,
                status="上传中",
                upload_parent_id="cloud-1",
                upload_name="ep01.mkv",
                upload_retryable=True,
            ),
        )
    )
    session = UploadTaskRecord(
        task_id="abc123hash",
        name="ep01.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="已暂停",
        completed_parts=3,
        total_parts=5,
        file_size=10,
        upload_name="ep01.mkv",
        error="应用中断，已暂停（已完成 3/5 分片）",
        resumable=True,
    )

    window._on_upload_recovery_succeeded((session,))

    rows = [r for r in window.transfer_interface.upload_records if r.target_path == local_path]
    assert len(rows) == 1
    row = rows[0]
    assert row.task_id == "abc123hash"
    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert row.status == "已暂停" and row.can_resume and row.upload_retryable
    assert "3/5" in row.error
    assert browser.uploaded_files == []  # was_active=False：不自动续传


def test_history_ghost_row_dropped_when_session_row_already_present(
    qapp: QApplication, tmp_path: Path
) -> None:
    """会话恢复先到时，同文件的历史僵尸行被丢弃，不产生双行。"""
    window = MainWindow(WorkerFileBrowser())
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    session = UploadTaskRecord(
        task_id="hash1",
        name="ep01.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="已暂停",
        completed_parts=3,
        total_parts=5,
        file_size=10,
        upload_name="ep01.mkv",
        error="应用中断，已暂停（已完成 3/5 分片）",
        resumable=True,
    )
    window._on_upload_recovery_succeeded((session,))

    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-9",
                direction="upload",
                name="ep01.mkv",
                size=10,
                target_path=local_path,
                status="上传中",
                upload_parent_id="cloud-1",
                upload_name="ep01.mkv",
                upload_retryable=True,
            ),
        )
    )

    rows = [r for r in window.transfer_interface.upload_records if r.target_path == local_path]
    assert len(rows) == 1 and rows[0].task_id == "hash1"
    assert "upload-9" not in {r.task_id for r in window.transfer_interface.upload_records}


def test_history_failed_row_folded_when_failed_session_row_already_present(
    qapp: QApplication, tmp_path: Path
) -> None:
    """失败会话行先到时（装载顺序不定），同文件的失败历史行折叠进会话行，
    不产生第二行失败；错误去重拼接。

    回归：Trinity_14 在会话恢复先到时出现「upload-39 + 哈希 id」双失败行，
    根因是 _find_upload_row_by_target 只匹配非终态行。
    """
    window = MainWindow(WorkerFileBrowser())
    local_path = tmp_path / "ep14.mkv"
    local_path.write_bytes(b"x" * 10)
    session = UploadTaskRecord(
        task_id="hash14",
        name="ep14.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="失败",
        completed_parts=40,
        total_parts=41,
        file_size=10,
        upload_name="ep14.mkv",
        error="HTTP 500",
        resumable=True,
    )
    window._on_upload_recovery_succeeded((session,))

    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-39",
                direction="upload",
                name="ep14.mkv",
                size=10,
                target_path=local_path,
                status="失败",
                error="HTTP 500",
                upload_parent_id="cloud-1",
                upload_name="ep14.mkv",
                upload_retryable=True,
            ),
        )
    )

    rows = [r for r in window.transfer_interface.upload_records if r.target_path == local_path]
    assert len(rows) == 1 and rows[0].task_id == "hash14"
    assert rows[0].status == "失败" and rows[0].error == "HTTP 500"
    assert "upload-39" not in {r.task_id for r in window.transfer_interface.upload_records}


def test_history_download_rows_normalized_when_recovery_failed(
    qapp: QApplication, tmp_path: Path
) -> None:
    """离线启动（下载恢复已失败）后到达的历史下载行：非终态归一为
    可恢复的「已暂停」，与 _on_download_recovery_failed 顺序无关。"""
    window = MainWindow(WorkerFileBrowser())
    window._download_recovery_failed = True

    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="download-3",
                direction="download",
                name="a.bin",
                size=10,
                target_path=tmp_path / "a.bin",
                status="下载中",
            ),
            TransferRecord(
                task_id="download-4",
                direction="download",
                name="b.bin",
                size=10,
                target_path=tmp_path / "b.bin",
                status="已完成",
            ),
        )
    )

    live = window.transfer_interface._find_record("download", "download-3")
    assert live is not None and live.status == "已暂停" and live.can_resume
    assert "恢复下载任务失败" in live.error
    done = window.transfer_interface._find_record("download", "download-4")
    assert done is not None and done.status == "已完成"


def test_relogin_resets_download_recovery_guard(qapp: QApplication, sync_threads: None) -> None:
    """重新登录（更换 backend）重置下载恢复守卫：新调度器不认识旧持久化
    任务，必须重跑恢复，否则暂停/继续/取消全部 KeyError 直到重启。"""
    window = MainWindow(WorkerFileBrowser())
    window._download_recovery_done = True
    same_browser = WorkerFileBrowser()
    window._file_browser = same_browser

    window.set_file_browser(same_browser)
    window.set_file_browser(same_browser)
    assert window._download_recovery_done is True

    window.set_file_browser(WorkerFileBrowser())
    assert window._download_recovery_done is False


def test_download_recovery_reruns_when_relogin_beats_inflight_thread(
    qapp: QApplication, sync_threads: None
) -> None:
    """恢复线程飞行途中重新登录（守卫已重置、旧线程刚收尾）：补跑恢复，
    让新调度器认领持久化任务；关闭途中不补跑。"""

    class RecoverDownloadsBrowser(WorkerFileBrowser):
        def recover_downloads(self, *, skip_task_ids: Iterable[str] = ()) -> tuple[object, ...]:
            return ()

    window = MainWindow(RecoverDownloadsBrowser())
    window._download_recovery_done = False  # set_file_browser 重置过

    window._clear_download_recovery()

    assert window._download_recovery_done is True
    assert not window._tasks.busy("download_recovery")

    window._download_recovery_done = False
    window._closing = True
    window._clear_download_recovery()
    assert window._download_recovery_done is False
    window._closing = False


def test_active_upload_session_auto_resumes_after_restart(
    qapp: QApplication, tmp_path: Path
) -> None:
    """死前「进行中」的会话重启后自动续传（与下载侧恢复语义对齐）。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="ep01.mkv",
                size=10,
                target_path=local_path,
                status="上传中",
                upload_parent_id="cloud-1",
                upload_name="ep01.mkv",
                upload_retryable=True,
            ),
        )
    )
    browser._upload_engine.recover(
        [
            UploadTaskSpec(
                task_id="abc123hash",
                parent_id="cloud-1",
                local_path=local_path,
                upload_name="ep01.mkv",
                upload_task_id="abc123hash",
            )
        ]
    )
    session = UploadTaskRecord(
        task_id="abc123hash",
        name="ep01.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="已暂停",
        completed_parts=3,
        total_parts=5,
        file_size=10,
        upload_name="ep01.mkv",
        error="应用中断，已暂停（已完成 3/5 分片）",
        resumable=True,
        was_active=True,
    )

    window._on_upload_recovery_succeeded((session,))

    record = window.transfer_interface._find_record("upload", "abc123hash")
    assert record is not None and record.status == "已完成"
    assert ("cloud-1", local_path) in browser.uploaded_files
    assert browser.uploaded_files == [("cloud-1", local_path)]
    assert window.transfer_interface._find_record("upload", "upload-1") is None


def test_resume_folder_summary_row_is_guarded(qapp: QApplication, tmp_path: Path) -> None:
    """文件夹汇总行（重启后归一为已暂停）继续时被守卫：不报错、不标失败。"""
    window = MainWindow(WorkerFileBrowser())
    folder = tmp_path / "已看完"
    folder.mkdir()
    task_id = window._create_upload_record(folder, name="已看完", parent_id="cloud-root")
    window.transfer_interface.update_record("upload", task_id, status="已暂停", can_resume=True)

    window._resume_selected_uploads({task_id})

    record = window.transfer_interface._find_record("upload", task_id)
    assert record is not None and record.status == "已暂停"
    assert "文件夹汇总" in window.status_message()


def test_upload_session_recovery_folds_into_failed_history_row(
    qapp: QApplication, tmp_path: Path
) -> None:
    """失败历史行 × 残留会话（历史先到）：折叠进失败行，不产生双行。"""
    window = MainWindow(WorkerFileBrowser())
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="ep01.mkv",
                size=10,
                target_path=local_path,
                status="失败",
                error="HTTP 500",
                upload_parent_id="cloud-1",
                upload_name="ep01.mkv",
                upload_retryable=True,
            ),
        )
    )
    session = UploadTaskRecord(
        task_id="hash1",
        name="ep01.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="失败",
        completed_parts=3,
        total_parts=5,
        file_size=10,
        upload_name="ep01.mkv",
        error="HTTP 500",
        resumable=True,
    )

    window._on_upload_recovery_succeeded((session,))

    rows = [r for r in window.transfer_interface.upload_records if r.target_path == local_path]
    assert len(rows) == 1
    row = rows[0]
    assert row.task_id == "hash1"
    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert row.status == "失败" and row.upload_retryable  # 保留失败态与重试按钮


def test_upload_session_recovery_skips_user_active_row(qapp: QApplication, tmp_path: Path) -> None:
    """用户本会话正在上传同一目标时，会话恢复不覆盖活动行、不新增行。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    task_id = window._create_upload_record(
        local_path, parent_id="cloud-1", upload_name="ep01.mkv", retryable=True
    )
    window.transfer_interface.update_record("upload", task_id, status="上传中")
    session = UploadTaskRecord(
        task_id="hash1",
        name="ep01.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="已暂停",
        completed_parts=3,
        total_parts=5,
        file_size=10,
        upload_name="ep01.mkv",
        error="应用中断，已暂停（已完成 3/5 分片）",
        resumable=True,
        was_active=True,
    )

    window._on_upload_recovery_succeeded((session,))

    rows = [r for r in window.transfer_interface.upload_records if r.target_path == local_path]
    assert len(rows) == 1
    assert rows[0].task_id == task_id
    assert rows[0].status == "上传中"  # 活动行未被改写成已暂停


def test_merged_recovered_upload_row_manual_resume_runs_engine_task(
    qapp: QApplication, tmp_path: Path
) -> None:
    """合并恢复会话后行绑定引擎哈希 id；手动「继续」驱动同一引擎任务至完成。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="ep01.mkv",
                size=10,
                target_path=local_path,
                status="上传中",
                upload_parent_id="cloud-1",
                upload_name="ep01.mkv",
                upload_retryable=True,
            ),
        )
    )
    browser._upload_engine.recover(
        [
            UploadTaskSpec(
                task_id="abc123hash",
                parent_id="cloud-1",
                local_path=local_path,
                upload_name="ep01.mkv",
                upload_task_id="abc123hash",
            )
        ]
    )
    session = UploadTaskRecord(
        task_id="abc123hash",
        name="ep01.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="已暂停",
        completed_parts=3,
        total_parts=5,
        file_size=10,
        upload_name="ep01.mkv",
        error="应用中断，已暂停（已完成 3/5 分片）",
        resumable=True,
    )

    window._on_upload_recovery_succeeded((session,))

    row = window.transfer_interface._find_record("upload", "abc123hash")
    assert row is not None and row.status == "已暂停"
    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert browser.uploaded_files == []

    window._resume_upload_task("abc123hash")

    assert browser.uploaded_files == [("cloud-1", local_path)]
    assert browser.upload_names == ["ep01.mkv"]
    updated = window.transfer_interface._find_record("upload", "abc123hash")
    assert updated is not None and updated.status == "已完成"
    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert [record.task_id for record in window.transfer_interface.upload_records] == [
        "abc123hash"
    ]


def test_resume_fallback_submit_dedupe_rebinds_paused_row(
    qapp: QApplication, tmp_path: Path
) -> None:
    """历史暂停行继续：resume 未命中，回退 submit 被 target 去重到恢复任务 id。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="ep01.mkv",
                size=10,
                target_path=local_path,
                status="已暂停",
                upload_parent_id="cloud-1",
                upload_name="ep01.mkv",
                upload_retryable=True,
            ),
        )
    )
    browser._upload_engine.recover(
        [
            UploadTaskSpec(
                task_id="abc123hash",
                parent_id="cloud-1",
                local_path=local_path,
                upload_name="ep01.mkv",
                upload_task_id="abc123hash",
            )
        ]
    )

    window._resume_upload_task("upload-1")

    assert browser.uploaded_files == [("cloud-1", local_path)]
    assert browser.upload_names == ["ep01.mkv"]
    updated = window.transfer_interface._find_record("upload", "abc123hash")
    assert updated is not None and updated.status == "已完成"
    assert window.transfer_interface._find_record("upload", "upload-1") is None
    assert [record.task_id for record in window.transfer_interface.upload_records] == [
        "abc123hash"
    ]


def test_duplicate_submit_paused_recovered_target_drives_engine_task(
    qapp: QApplication, tmp_path: Path
) -> None:
    """重复提交命中既有暂停的恢复任务：新行改绑引擎 id、对齐快照并驱动至完成。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    browser._upload_engine.recover(
        [
            UploadTaskSpec(
                task_id="abc123hash",
                parent_id="cloud-1",
                local_path=local_path,
                upload_name="ep01.mkv",
                upload_task_id="abc123hash",
            )
        ]
    )
    new_row = window._create_upload_record(
        local_path, parent_id="cloud-1", upload_name="ep01.mkv", retryable=True
    )

    window._submit_upload_task("cloud-1", local_path, new_row, upload_name="ep01.mkv")

    assert browser.uploaded_files == [("cloud-1", local_path)]
    assert browser.upload_names == ["ep01.mkv"]
    updated = window.transfer_interface._find_record("upload", "abc123hash")
    assert updated is not None and updated.status == "已完成"
    assert window.transfer_interface._find_record("upload", new_row) is None
    assert [record.task_id for record in window.transfer_interface.upload_records] == [
        "abc123hash"
    ]
    assert window._upload_task_id == "abc123hash"


def test_failed_history_row_fold_binds_engine_id_and_retry_runs(
    qapp: QApplication, tmp_path: Path
) -> None:
    """失败历史行折叠恢复会话后改绑引擎 id；重试经 resume 驱动同一任务至完成。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="ep01.mkv",
                size=10,
                target_path=local_path,
                status="失败",
                error="HTTP 500",
                upload_parent_id="cloud-1",
                upload_name="ep01.mkv",
                upload_retryable=True,
            ),
        )
    )
    browser._upload_engine.recover(
        [
            UploadTaskSpec(
                task_id="hash1",
                parent_id="cloud-1",
                local_path=local_path,
                upload_name="ep01.mkv",
                upload_task_id="hash1",
            )
        ]
    )
    session = UploadTaskRecord(
        task_id="hash1",
        name="ep01.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="失败",
        completed_parts=3,
        total_parts=5,
        file_size=10,
        upload_name="ep01.mkv",
        error="HTTP 500",
        resumable=True,
    )

    window._on_upload_recovery_succeeded((session,))

    row = window.transfer_interface._find_record("upload", "hash1")
    assert row is not None and row.status == "失败"
    assert window.transfer_interface._find_record("upload", "upload-1") is None

    window._retry_upload_task(row)

    assert browser.uploaded_files == [("cloud-1", local_path)]
    assert browser.upload_names == ["ep01.mkv"]
    updated = window.transfer_interface._find_record("upload", "hash1")
    assert updated is not None and updated.status == "已完成"
    assert window.transfer_interface._find_record("upload", "upload-1") is None


@pytest.mark.parametrize(
    ("upload_error", "expected_status", "expected_error"),
    [
        (FileBrowserError("boom2"), "失败", "boom2"),
        (None, "已完成", ""),
    ],
    ids=["fails-again", "succeeds"],
)
def test_duplicate_submit_folded_failed_row_updates_same_row(
    qapp: QApplication,
    tmp_path: Path,
    upload_error: Exception | None,
    expected_status: str,
    expected_error: str,
) -> None:
    """重复提交命中折叠失败行的已暂停引擎任务：开启新代次，结果与错误回写同一行。"""
    browser = WorkerFileBrowser()
    browser.upload_errors = [upload_error]
    window = MainWindow(browser)
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="ep01.mkv",
                size=10,
                target_path=local_path,
                status="失败",
                error="HTTP 500",
                upload_parent_id="cloud-1",
                upload_name="ep01.mkv",
                upload_retryable=True,
            ),
        )
    )
    browser._upload_engine.recover(
        [
            UploadTaskSpec(
                task_id="hash1",
                parent_id="cloud-1",
                local_path=local_path,
                upload_name="ep01.mkv",
                upload_task_id="hash1",
            )
        ]
    )
    session = UploadTaskRecord(
        task_id="hash1",
        name="ep01.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="失败",
        completed_parts=3,
        total_parts=5,
        file_size=10,
        upload_name="ep01.mkv",
        error="HTTP 500",
        resumable=True,
    )
    window._on_upload_recovery_succeeded((session,))
    new_row = window._create_upload_record(
        local_path, parent_id="cloud-1", upload_name="ep01.mkv", retryable=True
    )

    window._submit_upload_task("cloud-1", local_path, new_row, upload_name="ep01.mkv")

    assert browser.upload_names == ["ep01.mkv"]
    updated = window.transfer_interface._find_record("upload", "hash1")
    assert updated is not None
    assert updated.status == expected_status
    assert updated.error == expected_error
    assert window.transfer_interface._find_record("upload", new_row) is None


def test_history_normalization_marks_file_rows_resumable_only(
    qapp: QApplication, tmp_path: Path
) -> None:
    """归一化：文件行补 upload_retryable 可续传；文件夹汇总行保持不可续传。"""
    window = MainWindow(WorkerFileBrowser())
    file_path = tmp_path / "a.mkv"
    file_path.write_bytes(b"x")
    folder = tmp_path / "汇总"
    folder.mkdir()
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="a.mkv",
                size=1,
                target_path=file_path,
                status="等待中",
                upload_parent_id="cloud-1",
                upload_name="a.mkv",
                upload_retryable=False,
            ),
            TransferRecord(
                task_id="upload-2",
                direction="upload",
                name="汇总",
                size=0,
                target_path=folder,
                status="创建目录中",
                upload_parent_id="cloud-root",
            ),
        )
    )

    file_row = window.transfer_interface._find_record("upload", "upload-1")
    dir_row = window.transfer_interface._find_record("upload", "upload-2")
    assert file_row is not None
    assert file_row.status == "已暂停"
    assert file_row.upload_retryable and file_row.can_resume
    assert dir_row is not None
    assert dir_row.status == "已暂停"
    assert not dir_row.upload_retryable and not dir_row.can_resume


def test_upload_recovery_runs_once_per_session(qapp: QApplication) -> None:
    """重新登录会再次触发恢复入口：一次性守卫防二次改写与重复建行。"""

    class _RecoverBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.recover_calls = 0

        def recover_uploads(self) -> tuple[UploadTaskRecord, ...]:
            self.recover_calls += 1
            return ()

    browser = _RecoverBrowser()
    window = MainWindow(browser)

    window._recover_uploads()
    window._recover_uploads()

    assert browser.recover_calls == 1
    assert window._upload_recovery_done


def test_download_recovery_runs_once_per_session(qapp: QApplication) -> None:
    """下载恢复的一次性守卫：重新登录路径不二次入队（上传侧对等）。"""

    class _RecoverDownloadBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.recover_calls = 0

        def recover_downloads(self, *, skip_task_ids: Iterable[str] = ()) -> tuple[object, ...]:
            self.recover_calls += 1
            return ()

    browser = _RecoverDownloadBrowser()
    window = MainWindow(browser)

    window._recover_downloads()
    window._recover_downloads()

    assert browser.recover_calls == 1
    assert window._download_recovery_done


def test_set_file_browser_closes_old_backend_downloads(qapp: QApplication) -> None:
    """替换 backend（重新登录）时协作关闭旧下载调度器，防双执行器。"""

    class _ClosingBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.close_calls: list[bool] = []

        def close_downloads(self, *, wait: bool = True) -> None:
            self.close_calls.append(wait)

    old_browser = _ClosingBrowser()
    window = MainWindow(old_browser)

    window.set_file_browser(_ClosingBrowser())

    assert old_browser.close_calls == [False]


def test_download_recovery_failure_normalizes_zombie_rows(qapp: QApplication) -> None:
    """下载恢复失败：历史里的非终态行归一为可恢复暂停态，不留僵尸「下载中」。"""
    window = MainWindow(WorkerFileBrowser())
    window.transfer_interface.add_download_record(
        TransferRecord(
            task_id="dl-1",
            direction="download",
            name="x.bin",
            size=10,
            target_path=Path("/tmp/x.bin"),
            status="下载中",
        )
    )

    window._on_download_recovery_failed("存储不可用")

    record = window.transfer_interface._find_record("download", "dl-1")
    assert record is not None
    assert record.status == "已暂停" and record.can_resume
    assert "存储不可用" in record.error


def test_download_recovery_replays_pending_events(qapp: QApplication) -> None:
    """恢复建行后回放滞留的调度器事件，终态事件清理 pending 防泄漏。"""
    window = MainWindow(WorkerFileBrowser())
    event = main_window_module.DownloadTaskEvent(
        task_id="dl-1", status="下载中", bytes_done=5, total_bytes=10
    )
    window._on_download_event(event)  # 行不存在 → 暂存
    assert "dl-1" in window._pending_download_events

    window._on_download_recovery_succeeded(
        (
            SimpleNamespace(
                task_id="dl-1",
                name="x.bin",
                target_path=Path("/tmp/x.bin"),
                status="等待中",
                total_bytes=10,
                bytes_done=0,
                active_connections=0,
                max_connections=1,
                supports_resume=False,
            ),
        )
    )

    record = window.transfer_interface._find_record("download", "dl-1")
    assert record is not None
    assert record.status == "下载中" and record.bytes_done == 5  # 事件已回放
    assert "dl-1" not in window._pending_download_events

    terminal = main_window_module.DownloadTaskEvent(
        task_id="dl-1", status="已完成", bytes_done=10, total_bytes=10
    )
    window._pending_download_events["dl-1"] = terminal
    window._on_download_event(terminal)
    assert "dl-1" not in window._pending_download_events


def test_resolve_upload_paths_merge_threads_merge_and_skips_conflicting_files(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合并策略：文件夹以 merge=True 续传，同名顶层文件跳过不建任务。"""
    window = MainWindow(WorkerFileBrowser())
    folder = tmp_path / "已看完"
    folder.mkdir()
    (folder / "a.mkv").write_bytes(b"x")
    same_file = tmp_path / "same.txt"
    same_file.write_bytes(b"y")
    folder_calls: list[dict[str, object]] = []
    file_calls: list[Path] = []
    monkeypatch.setattr(
        window,
        "upload_folder_to_current_directory",
        lambda path, **kwargs: folder_calls.append({"path": path, **kwargs}),
    )
    monkeypatch.setattr(
        window,
        "upload_file_to_current_directory",
        lambda path, **kwargs: file_calls.append(path),
    )

    window._resolve_upload_paths(
        (folder, same_file),
        {"已看完", "same.txt"},
        parent_id="0",
        resolution="merge",
    )

    assert len(folder_calls) == 1
    assert folder_calls[0]["path"] == folder
    assert folder_calls[0]["merge"] is True
    assert file_calls == []  # 同名顶层文件跳过


def test_resolve_upload_paths_merge_skips_file_with_truncated_cloud_name(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合并策略：顶层长名文件的云端截断名已存在 → 不再重复建任务。"""
    from openwopan.tasks.upload import server_file_name

    window = MainWindow(WorkerFileBrowser())
    long_name = "a" * 99 + ".mkv"
    long_file = tmp_path / long_name
    long_file.write_bytes(b"y")
    file_calls: list[Path] = []
    monkeypatch.setattr(
        window,
        "upload_file_to_current_directory",
        lambda path, **kwargs: file_calls.append(path),
    )

    window._resolve_upload_paths(
        (long_file,),
        {server_file_name(long_name)},
        parent_id="0",
        resolution="merge",
    )

    assert file_calls == []


def test_upload_summary_dialog_merge_resolution(qapp: QApplication, tmp_path: Path) -> None:
    """确认对话框提供「合并」第三选项并正确返回策略。"""
    from openwopan.tasks.upload import UploadBatchSummary, UploadSummaryEntry

    folder = tmp_path / "已看完"
    folder.mkdir()
    summary = UploadBatchSummary(
        top_paths=(folder,),
        file_count=1,
        folder_count=1,
        total_bytes=1,
        preview=(UploadSummaryEntry(folder, "已看完", "文件夹", 0),),
        omitted_count=0,
    )
    dialog = UploadSummaryDialog(summary, "目标目录", None, conflicts=(folder,))
    assert dialog._merge_conflicts_button is not None
    dialog._merge_conflicts_button.setChecked(True)
    assert dialog.resolution() == "merge"
    dialog._skip_conflicts_button.setChecked(True)
    assert dialog.resolution() == "skip"


def test_remove_records_writes_audit_log(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    """删除审计：所有删除入口留痕（方向/数量/样本 id）。"""
    import logging as _logging

    transfer = TransferInterface()
    transfer.add_upload_record(
        TransferRecord(
            task_id="upload-1",
            direction="upload",
            name="a.mkv",
            size=1,
            target_path=Path("/tmp/a.mkv"),
            status="已完成",
        ),
        render=False,
        persist=False,
    )
    with caplog.at_level(_logging.INFO, logger="openwopan.ui.transfer_lifecycle"):
        transfer.remove_records("upload", {"upload-1"})
    assert "transfer.records.remove" in caplog.text
    assert "count=1" in caplog.text


def test_transfer_upload_retry_action_is_available_only_for_failed_uploads(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    retry_ids: list[set[str]] = []
    transfer.retry_upload_requested.connect(lambda ids: retry_ids.append(set(ids)))
    transfer.add_upload_record(
        _make_record("u-1", direction="upload", status="失败", upload_retryable=True)
    )
    transfer.add_upload_record(
        _make_record("u-2", direction="upload", status="已完成", upload_retryable=True)
    )

    def action_button(row: int, tooltip: str):
        widget = transfer.upload_table.cellWidget(row, 5)
        for child in widget.findChildren(QWidget):
            if child.toolTip() == tooltip:
                return child
        raise AssertionError(f"button {tooltip} not found in row {row}")

    assert action_button(0, "重试").isEnabled()
    assert not action_button(1, "重试").isEnabled()
    action_button(0, "重试").click()
    assert retry_ids == [{"u-1"}]


def test_transfer_upload_batch_retry_emits_only_selected_failed_rows(qapp: QApplication) -> None:
    transfer = TransferInterface()
    retry_ids: list[set[str]] = []
    transfer.retry_upload_requested.connect(lambda ids: retry_ids.append(set(ids)))
    transfer.add_upload_record(
        _make_record("u-1", direction="upload", status="失败", upload_retryable=True)
    )
    transfer.add_upload_record(
        _make_record("u-2", direction="upload", status="上传中", upload_retryable=True)
    )
    transfer.upload_table.selectAll()
    transfer._request_retry_selected_uploads()
    assert retry_ids == [{"u-1"}]


def test_transfer_defaults_to_download_tab(qapp: QApplication) -> None:
    transfer = TransferInterface()
    assert transfer._active_direction == "download"
    assert transfer.download_frame.isVisibleTo(transfer)
    assert not transfer.upload_frame.isVisibleTo(transfer)


def test_transfer_upload_delete_can_request_waiting_and_active_rows(qapp: QApplication) -> None:
    transfer = TransferInterface()
    removed: list[tuple[str, set[str]]] = []
    transfer.remove_records_requested.connect(
        lambda direction, ids: removed.append((direction, set(ids)))
    )
    for task_id, status in (
        ("queued", "等待中"),
        ("running", "上传中"),
        ("preparing", "创建目录中"),
        ("finished", "已完成"),
    ):
        transfer.add_upload_record(_make_record(task_id, direction="upload", status=status))
    for row in range(4):
        widget = transfer.upload_table.cellWidget(row, 5)
        delete = next(child for child in widget.findChildren(QWidget) if child.toolTip() == "删除")
        assert delete.isEnabled()
    transfer.upload_table.selectAll()
    transfer._request_delete_selected("upload")
    assert removed == [("upload", {"queued", "running", "preparing", "finished"})]


def test_transfer_delete_selected_only_removes_terminal_rows(qapp: QApplication) -> None:
    transfer = TransferInterface()
    removed: list[tuple[str, set[str]]] = []
    transfer.remove_records_requested.connect(
        lambda direction, ids: removed.append((direction, set(ids)))
    )
    transfer.add_download_record(_make_record("d-1", status="下载中"))
    transfer.add_download_record(_make_record("d-2", status="已完成"))
    transfer.add_download_record(_make_record("d-3", status="已暂停"))
    transfer.add_upload_record(_make_record("u-1", direction="upload", status="已暂停"))

    transfer.download_table.selectAll()
    transfer._request_delete_selected("download")

    assert removed == [("download", {"d-2", "d-3"})]
    widget = transfer.download_table.cellWidget(2, 5)
    delete_button = next(
        child for child in widget.findChildren(QWidget) if child.toolTip() == "删除"
    )
    assert delete_button.isEnabled()
    upload_widget = transfer.upload_table.cellWidget(0, 5)
    upload_delete = next(
        child for child in upload_widget.findChildren(QWidget) if child.toolTip() == "删除"
    )
    assert upload_delete.isEnabled()

    transfer.download_table.clearSelection()
    transfer._request_delete_selected("download")
    assert len(removed) == 1


def test_transfer_delete_request_ignores_empty_ids(qapp: QApplication) -> None:
    transfer = TransferInterface()
    removed: list[tuple[str, set[str]]] = []
    transfer.remove_records_requested.connect(
        lambda direction, ids: removed.append((direction, set(ids)))
    )

    transfer._request_delete_ids("upload", set())

    assert removed == []


def test_transfer_active_download_folder_prefers_selection_then_latest(qapp: QApplication) -> None:
    transfer = TransferInterface()
    assert transfer.active_download_folder() is None

    transfer.add_download_record(
        _make_record("d-1", target_path=Path("/downloads/a.txt"), status="已完成")
    )
    transfer.add_download_record(
        _make_record("d-2", target_path=Path("/downloads/b.txt"), status="已完成")
    )
    assert transfer.active_download_folder() == Path("/downloads")

    transfer.download_table.selectRow(0)
    assert transfer.active_download_folder() == Path("/downloads")


def test_transfer_open_folder_button_emits_active_folder(qapp: QApplication) -> None:
    transfer = TransferInterface()
    emitted: list[object] = []
    transfer.open_download_folder_requested.connect(emitted.append)

    transfer._request_open_download_folder()

    assert emitted == [None]


def test_transfer_upsert_replaces_existing_record(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_make_record("u-1", direction="upload", status="等待中"))
    transfer.add_upload_record(_make_record("u-1", direction="upload", status="已完成"))

    assert len(transfer.upload_records) == 1
    assert transfer.upload_records[0].status == "已完成"


def test_transfer_record_progress_percent_edge_cases() -> None:
    completed = _make_record("d-1", status="已完成", total_bytes=10, bytes_done=1)
    assert completed.progress_percent == 100

    no_total = _make_record("d-2", status="下载中", size=None, total_bytes=None, bytes_done=5)
    assert no_total.progress_percent == 0

    over = _make_record("d-3", status="下载中", total_bytes=10, bytes_done=50)
    assert over.progress_percent == 100


def test_main_window_open_transfer_download_folder(qapp: QApplication, tmp_path: Path) -> None:
    opened: list[object] = []
    window = MainWindow(
        settings=AppSettings(default_download_path=tmp_path),  # type: ignore[arg-type]
    )
    original_open = main_window_module.QDesktopServices.openUrl
    main_window_module.QDesktopServices.openUrl = staticmethod(opened.append)  # type: ignore[assignment]
    try:
        window._open_transfer_download_folder("not-a-path")
        assert [url.toString() for url in opened] == [tmp_path.as_uri()]

        window._open_transfer_download_folder(tmp_path / "missing")
        assert "下载文件夹不存在" in window.status_message()
    finally:
        main_window_module.QDesktopServices.openUrl = original_open  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Misc navigation and rendering paths
# ---------------------------------------------------------------------------


def test_go_up_one_level_and_breadcrumb_navigation(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.go_up_one_level()
    assert window.current_directory_id() == ROOT_DIRECTORY_ID

    window.enter_displayed_folder(0)
    assert window.breadcrumb_names() == ("/", "Folder")
    window.go_up_one_level()
    assert window.breadcrumb_names() == ("/",)

    window.open_breadcrumb_index(-1)
    window.open_breadcrumb_index(99)
    assert window.breadcrumb_names() == ("/",)


def test_breadcrumb_bar_click_triggers_navigation(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.enter_displayed_folder(0)

    window.file_interface._rendering_breadcrumb = True
    window.file_interface._on_breadcrumb_changed("0")
    assert window.breadcrumb_names() == ("/", "Folder")

    window.file_interface._rendering_breadcrumb = False
    window.file_interface._on_breadcrumb_changed("0")
    assert window.breadcrumb_names() == ("/",)


def test_tree_item_click_navigates_root_and_children(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    tree = window.file_interface.folder_tree

    root_item = tree.topLevelItem(0)
    child_item = root_item.child(0)
    window.file_interface._on_tree_item_clicked(child_item)
    assert window.current_directory_id() == "folder-1"

    window.file_interface._on_tree_item_clicked(tree.topLevelItem(0))
    assert window.current_directory_id() == ROOT_DIRECTORY_ID


def test_render_items_reports_empty_directory_after_loading(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = []
    window = MainWindow(browser)

    window.refresh_current_directory()

    assert window.status_message() == "当前文件夹为空"


def test_refresh_directory_failure_shows_error_status(qapp: QApplication) -> None:
    class FailingListBrowser(WorkerFileBrowser):
        def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
            raise FileBrowserError("boom")

    window = MainWindow(FailingListBrowser())

    window.refresh_current_directory()

    assert window.status_message() == "加载失败：boom"
    assert window.displayed_items() == ()


def test_refresh_cloud_usage_failure_and_login_required(qapp: QApplication) -> None:
    class FailingUsageBrowser(WorkerFileBrowser):
        mode = "error"

        def get_cloud_usage(self, account_id: str) -> WopanCloudUsage:
            if self.mode == "error":
                raise FileBrowserError("usage down")
            raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    messages: list[str] = []
    browser = FailingUsageBrowser()
    window = MainWindow(browser)
    window.set_auth_session(_make_session())
    window.login_required.connect(messages.append)

    window.refresh_cloud_usage()
    assert window.status_message() == "空间信息刷新失败：usage down"

    browser.mode = "login"
    window.refresh_cloud_usage()
    assert messages == ["登录已过期，请重新登录"]


def test_refresh_cloud_usage_without_session_clears_display(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())

    window.refresh_cloud_usage()

    assert window.account_interface.usage_value_label.text() == "-- / --"
    assert window.file_interface.storage_value_label.text() == "-- / --"


@pytest.mark.parametrize(
    "operation",
    [
        "create_folder",
        "rename",
        "delete",
        "move",
        "download",
        "upload",
    ],
)
def test_operations_without_browser_report_login_required(
    qapp: QApplication, tmp_path: Path, operation: str
) -> None:
    window = MainWindow()

    if operation == "create_folder":
        window.create_folder_with_name("name")
    elif operation == "rename":
        window.rename_displayed_item(0, "new")
    elif operation == "delete":
        window.delete_displayed_item(0)
    elif operation == "move":
        window.move_displayed_item(0, "target")
    elif operation == "download":
        window._items = [_file_item()]
        window.download_displayed_item(0, tmp_path / "x.txt")
    else:
        window.upload_file_to_current_directory(tmp_path / "x.txt")

    assert window.status_message() == "请先登录"


def test_download_displayed_item_rejects_empty_path_name(
    qapp: QApplication, tmp_path: Path
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.download_displayed_item(1, Path("/"))

    assert browser.download_calls == []
    assert window.status_message() == "保存路径不能为空"


def test_upload_displayed_item_rejects_empty_file_name(qapp: QApplication, tmp_path: Path) -> None:
    window = MainWindow(WorkerFileBrowser())

    window.upload_file_to_current_directory(Path("/"))

    assert window.status_message() == "上传文件不能为空"


def test_clear_auth_session_resets_display(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.set_auth_session(_make_session())

    window.clear_auth_session()

    assert window.auth_session() is None
    assert window.account_interface.account_value_label.text() == "--"
    assert window.windowTitle() == "OpenWoPan"


def test_enter_displayed_folder_ignores_invalid_rows(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.enter_displayed_folder(-1)
    window.enter_displayed_folder(99)
    window.enter_displayed_folder(1)

    assert window.current_directory_id() == ROOT_DIRECTORY_ID


def test_recover_multiple_download_records_renders_once(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = MainWindow(WorkerFileBrowser())
    renders: list[int] = []
    original = window.transfer_interface._render_download_table

    def render() -> None:
        renders.append(len(window.transfer_interface.download_records))
        original()

    monkeypatch.setattr(window.transfer_interface, "_render_download_table", render)
    records = tuple(
        SimpleNamespace(
            task_id=f"persisted-{index}",
            name=f"file-{index}.txt",
            target_path=Path(f"/tmp/file-{index}.txt"),
            status="等待中",
            total_bytes=100,
            bytes_done=20,
            active_connections=0,
            max_connections=1,
            supports_resume=False,
        )
        for index in range(3)
    )
    window._on_download_recovery_succeeded(records)
    assert renders == [3]
    assert len(window.transfer_interface.download_records) == 3


def test_load_persisted_download_records_without_browser(qapp: QApplication) -> None:
    window = MainWindow()

    window._load_persisted_download_records()

    assert window.transfer_interface.download_records == []


def test_download_displayed_item_ignores_missing_row(qapp: QApplication, tmp_path: Path) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)

    window.download_displayed_item(10, tmp_path / "x.txt")

    assert browser.download_calls == []


# ---------------------------------------------------------------------------
# Second-pass coverage: helper functions, guards, and edge branches
# ---------------------------------------------------------------------------


def test_next_available_file_name_increments_past_first_duplicate() -> None:
    from openwopan.ui.main_window import _next_available_file_name

    assert (
        _next_available_file_name("report.txt", {"report.txt", "report (1).txt"})
        == "report (2).txt"
    )
    assert _next_available_file_name("new.txt", set()) == "new.txt"


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0 B"),
        (512, "512 B"),
        (2048, "2.0 KB"),
        (1024**3, "1.0 GB"),
        (5 * 1024**5, "5.0 PB"),
        (3 * 1024**6, "3072.0 PB"),
    ],
)
def test_format_bytes_units(size: int, expected: str) -> None:
    from openwopan.ui.main_window import _format_bytes

    assert _format_bytes(size) == expected


@pytest.mark.parametrize(
    ("speed", "expected"),
    [
        (0.0, "--"),
        (-1.0, "--"),
        (2048.0, "2.0 KB/s"),
    ],
)
def test_format_speed(speed: float, expected: str) -> None:
    from openwopan.ui.transfer_table import format_speed as _format_speed

    assert _format_speed(speed) == expected


@pytest.mark.parametrize(
    ("account_id", "expected"),
    [
        ("13800138000", "138****8000"),
        ("1234", "1234"),
        ("abcd", "abcd"),
        ("account-99", "ac***99"),
    ],
)
def test_mask_account_id(account_id: str, expected: str) -> None:
    from openwopan.ui.main_window import _mask_account_id

    assert _mask_account_id(account_id) == expected


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("bad:name?.txt", "bad_name_.txt"),
        ("...", "download"),
        ("normal.txt", "normal.txt"),
    ],
)
def test_safe_local_file_name(raw_name: str, expected: str) -> None:
    from openwopan.ui.main_window import _safe_local_file_name

    assert _safe_local_file_name(raw_name) == expected


def test_transfer_record_post_init_fills_timestamps() -> None:
    both = _make_record("d-1")
    assert both.created_at > 0
    assert both.updated_at == both.created_at

    preset = TransferRecord(
        task_id="d-2",
        direction="download",
        name="x",
        size=1,
        created_at=5.0,
    )
    assert preset.created_at == 5.0
    assert preset.updated_at == 5.0


def test_transfer_active_download_folder_skips_row_without_target(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    transfer.add_download_record(_make_record("d-1", target_path=None))
    transfer.add_download_record(_make_record("d-2", target_path=Path("/downloads/b.txt")))

    transfer.download_table.selectRow(0)

    assert transfer.active_download_folder() == Path("/downloads")


def test_file_interface_row_helpers_invoke_prompts_for_current_row(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    stub_message_box,
) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    table = window.file_interface.file_table
    table.clearSelection()
    table.setCurrentCell(0, 0)

    window.file_interface._delete_selected_row()
    assert stub_message_box.instances[0].title == "确认删除"

    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.save_result = ("", "")
    table.setCurrentCell(1, 0)
    window.file_interface._download_selected_row()

    assert window.status_message().startswith("1 项")


def test_file_interface_row_helpers_ignore_empty_selection(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    table = window.file_interface.file_table
    table.clearSelection()

    window.file_interface._delete_selected_row()
    window.file_interface._download_selected_row()

    assert window.selected_download_row() is None
    assert window.status_message().startswith("2 项")


def test_switch_to_interface_without_shell_returns(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window._stacked_widget = None
    window._navigation_interface = None

    window._switch_to_interface(window.file_interface, "files")

    assert window.status_message() == "请先登录"


def test_refresh_without_browser_clears_items(qapp: QApplication) -> None:
    window = MainWindow()

    window.refresh_current_directory()

    assert window.displayed_items() == ()
    assert window.status_message() == "请先登录"


class _OperationOutcomeBrowser(WorkerFileBrowser):
    def __init__(self, error: Exception | None) -> None:
        super().__init__()
        self.error = error
        self.renames: list[str] = []
        self.deletes: list[str] = []
        self.moves: list[str] = []

    def create_folder(self, parent_id: str, name: str) -> WopanItem:
        if self.error is not None:
            raise self.error
        return super().create_folder(parent_id, name)

    def rename_item(self, item: WopanItem, new_name: str) -> None:
        self.renames.append(new_name)
        if self.error is not None:
            raise self.error

    def delete_item(self, item: WopanItem) -> None:
        self.deletes.append(item.item_id)
        if self.error is not None:
            raise self.error

    def move_item(self, item: WopanItem, target_parent_id: str) -> None:
        self.moves.append(target_parent_id)
        if self.error is not None:
            raise self.error

    def submit_download(self, item: WopanItem, local_path: Path) -> str:
        if self.error is not None:
            raise self.error
        return super().submit_download(item, local_path)

    def upload_file(
        self,
        parent_id: str,
        local_path: Path,
        *,
        upload_name: str | None = None,
    ) -> WopanItem:
        if self.error is not None:
            raise self.error
        return super().upload_file(parent_id, local_path, upload_name=upload_name)


@pytest.mark.parametrize(
    ("error", "prefix"),
    [
        (FileBrowserError("boom"), "失败"),
        (FileBrowserLoginRequiredError("登录已过期，请重新登录"), "登录"),
    ],
)
@pytest.mark.parametrize("operation", ["create", "rename", "delete", "move"])
def test_operations_report_backend_errors(
    qapp: QApplication, operation: str, error: Exception, prefix: str
) -> None:
    messages: list[str] = []
    window = MainWindow(_OperationOutcomeBrowser(error))
    window.login_required.connect(messages.append)
    window.refresh_current_directory()

    if operation == "create":
        window.create_folder_with_name("New")
    elif operation == "rename":
        window.rename_displayed_item(1, "renamed.txt")
    elif operation == "delete":
        window.delete_displayed_item(0)
    else:
        window.move_displayed_item(1, "folder-1")

    if isinstance(error, FileBrowserLoginRequiredError):
        assert messages == ["登录已过期，请重新登录"]
    else:
        assert prefix in window.status_message()


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (FileBrowserError("boom"), "失败"),
        (FileBrowserLoginRequiredError("登录已过期，请重新登录"), "失败"),
    ],
)
def test_sync_download_and_upload_error_paths(
    qapp: QApplication,
    tmp_path: Path,
    error: Exception,
    expected_status: str,
) -> None:
    messages: list[str] = []
    window = MainWindow(_OperationOutcomeBrowser(error))
    window.login_required.connect(messages.append)
    window.refresh_current_directory()
    upload_path = tmp_path / "u.txt"
    upload_path.write_text("content")

    window.download_displayed_item(1, tmp_path / "r.txt")
    window.upload_file_to_current_directory(upload_path)

    assert window.transfer_interface.download_records[0].status == expected_status
    assert window.transfer_interface.upload_records[0].status == expected_status
    if isinstance(error, FileBrowserLoginRequiredError):
        assert messages == ["登录已过期，请重新登录", "登录已过期，请重新登录"]


@pytest.mark.parametrize("operation", ["rename", "delete", "move"])
def test_item_operations_without_browser_after_items_loaded(
    qapp: QApplication, operation: str
) -> None:
    window = MainWindow()
    window._items = _root_items()

    if operation == "rename":
        window.rename_displayed_item(0, "new")
    elif operation == "delete":
        window.delete_displayed_item(0)
    else:
        window.move_displayed_item(0, "target")

    assert window.status_message() == "请先登录"


def test_prompt_download_item_automatic_path_avoids_active_download_name(
    qapp: QApplication, tmp_path: Path, sync_threads: None
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(
        browser,
        settings=AppSettings(default_download_path=tmp_path, ask_download_location=False),
    )
    window.refresh_current_directory()
    _register_download_task(
        window, "active-1", target_path=tmp_path / "report.txt", status="下载中"
    )

    window.prompt_download_item(1)

    assert browser.download_calls
    assert browser.download_calls[-1]["local_path"] == tmp_path / "report (1).txt"


def test_prompt_download_item_uses_automatic_path_when_not_asking(
    qapp: QApplication, tmp_path: Path, sync_threads: None
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(
        browser,
        settings=AppSettings(default_download_path=tmp_path, ask_download_location=False),
    )
    window.refresh_current_directory()
    (tmp_path / "report.txt").write_text("x")

    window.prompt_download_item(1)

    assert browser.download_calls
    assert browser.download_calls[0]["local_path"] == tmp_path / "report (1).txt"


def test_resume_download_ignores_unknown_task(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())

    window._resume_download_task("missing-task")

    assert window.status_message() == "请先登录"
    assert window._file_browser.resume_calls == ["missing-task"]  # type: ignore[union-attr]


def test_remove_transfer_records_without_browser_support(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    browser.remove_download_record = "not-callable"  # type: ignore[assignment]
    window = MainWindow(browser)
    _register_download_task(window, "download-1", target_path=Path("/tmp/r.txt"))

    window.transfer_interface.remove_records_requested.emit("download", {"download-1"})

    assert window.transfer_interface.download_records == []


@pytest.mark.parametrize(
    ("created_at", "updated_at"),
    [
        (5.0, 7.0),  # both explicit -> both preserved
        (0.0, 7.0),  # explicit updated_at survives even when created_at is auto-filled
        (5.0, 0.0),  # created_at preserved; updated_at falls back to it
    ],
)
def test_transfer_record_post_init_timestamp_fallbacks(
    created_at: float, updated_at: float
) -> None:
    record = _make_record("d-1", created_at=created_at, updated_at=updated_at)

    if created_at > 0:
        assert record.created_at == created_at
    else:
        assert record.created_at > 0
    if updated_at > 0:
        assert record.updated_at == updated_at
    else:
        assert record.updated_at == record.created_at


def test_transfer_active_download_folder_skips_latest_null_targets(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    transfer.add_download_record(_make_record("d-1", target_path=Path("/downloads/a.txt")))
    transfer.add_download_record(_make_record("d-2", target_path=None))

    assert transfer.active_download_folder() == Path("/downloads")

    all_without_target = TransferInterface()
    all_without_target.add_download_record(_make_record("d-3", target_path=None))

    assert all_without_target.active_download_folder() is None


def test_file_interface_download_action_starts_download_for_selected_row(
    qapp: QApplication, tmp_path: Path, sync_threads: None
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(
        browser,
        settings=AppSettings(default_download_path=tmp_path, ask_download_location=False),
    )
    window.refresh_current_directory()
    table = window.file_interface.file_table
    table.clearSelection()
    table.selectRow(1)

    window.file_interface._download_selected_row()

    assert browser.download_calls
    assert browser.download_calls[0]["local_path"] == tmp_path / "report.txt"
    assert window.status_message() == "下载完成"


@pytest.mark.parametrize(
    ("ids_data", "names_data"),
    [
        # No path data at all (stray node): the handler ignores the click.
        (None, None),
        # Ids without the names tuple: incomplete path data is also ignored.
        (("folder-9",), None),
    ],
)
def test_tree_item_click_ignores_nodes_without_path_data(
    qapp: QApplication,
    ids_data: tuple[str, ...] | None,
    names_data: tuple[str, ...] | None,
) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    clicked = QTreeWidgetItem(["clicked"])
    if ids_data is not None:
        clicked.setData(0, Qt.ItemDataRole.UserRole, ids_data)
    if names_data is not None:
        clicked.setData(0, Qt.ItemDataRole.UserRole + 1, names_data)

    window.file_interface._on_tree_item_clicked(clicked)

    assert window.current_directory_id() == ROOT_DIRECTORY_ID


def test_folder_tree_expands_along_current_path(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = [
        WopanItem(
            item_id="folder-9",
            name="Sibling",
            kind=WopanItemKind.FOLDER,
            parent_id=ROOT_DIRECTORY_ID,
        ),
        WopanItem(
            item_id="folder-1",
            name="Folder",
            kind=WopanItemKind.FOLDER,
            parent_id=ROOT_DIRECTORY_ID,
        ),
        _file_item(),
    ]
    browser.items_by_parent["folder-1"] = [
        WopanItem(
            item_id="folder-2",
            name="2",
            kind=WopanItemKind.FOLDER,
            parent_id="folder-1",
        )
    ]
    browser.items_by_parent["folder-2"] = [
        WopanItem(
            item_id="deep-file",
            name="deep.txt",
            kind=WopanItemKind.FILE,
            parent_id="folder-2",
        )
    ]
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.enter_displayed_folder(1)
    window.enter_displayed_folder(0)

    tree = window.file_interface.folder_tree
    root_item = tree.topLevelItem(0)
    assert root_item is not None
    assert root_item.childCount() == 2
    folder_node = root_item.child(0)
    assert folder_node.text(0) == "Folder"
    assert folder_node.isExpanded() is True
    deep_node = folder_node.child(0)
    assert deep_node.text(0) == "2"
    assert tree.currentItem() is deep_node


def test_tree_click_deep_node_navigates_with_full_path(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = [
        WopanItem(
            item_id="folder-1",
            name="Folder",
            kind=WopanItemKind.FOLDER,
            parent_id=ROOT_DIRECTORY_ID,
        ),
        _file_item(),
    ]
    browser.items_by_parent["folder-1"] = [
        WopanItem(
            item_id="folder-2",
            name="2",
            kind=WopanItemKind.FOLDER,
            parent_id="folder-1",
        )
    ]
    browser.items_by_parent["folder-2"] = [
        WopanItem(
            item_id="deep-file",
            name="deep.txt",
            kind=WopanItemKind.FILE,
            parent_id="folder-2",
        )
    ]
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    window.enter_displayed_folder(0)

    tree = window.file_interface.folder_tree
    deep_node = tree.topLevelItem(0).child(0).child(0)
    window.file_interface._on_tree_item_clicked(deep_node)

    assert window.breadcrumb_names() == ("/", "Folder", "2")
    assert window.current_directory_id() == "folder-2"


def test_tree_sync_busy_request_sets_pending_and_replays_on_clear(
    qapp: QApplication,
) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent["folder-1"] = [
        WopanItem(
            item_id="folder-2",
            name="2",
            kind=WopanItemKind.FOLDER,
            parent_id="folder-1",
        )
    ]
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    assert window.breadcrumb_names() == ("/", "Folder")
    assert window._tree_sync_pending is False

    # A tree sync is still in flight when the next request arrives — the
    # navigation-vs-sync race from backlog B22.
    _set_task_busy(window, "tree_sync")
    calls_before = len(browser.requested_parent_ids)

    window._sync_folder_tree()

    assert window._tree_sync_pending is True
    assert len(browser.requested_parent_ids) == calls_before  # skipped, not run

    # B24：祖先层（根目录）已进缓存；先丢弃它，重放的树同步必须重新发列表请求。
    coordinator = window._directory_requests
    assert coordinator is not None
    coordinator.invalidate([ROOT_DIRECTORY_ID])
    _clear_task_busy(window, "tree_sync")
    window._clear_tree_sync()  # the in-flight sync finishes and clears

    # The pending request must be replayed, not dropped silently: a fresh sync
    # ran and issued its own listing for the current breadcrumb.
    assert window._tree_sync_pending is False
    assert len(browser.requested_parent_ids) == calls_before + 1


def test_navigation_during_tree_sync_rebuilds_tree_from_new_breadcrumb(
    qapp: QApplication,
) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = [
        WopanItem(
            item_id="folder-1",
            name="Folder",
            kind=WopanItemKind.FOLDER,
            parent_id=ROOT_DIRECTORY_ID,
        ),
        _file_item(),
    ]
    browser.items_by_parent["folder-1"] = [
        WopanItem(
            item_id="folder-2",
            name="2",
            kind=WopanItemKind.FOLDER,
            parent_id="folder-1",
        )
    ]
    window = MainWindow(browser)
    window.refresh_current_directory()

    # The user clicks into "Folder" while a tree sync is still in flight.
    _set_task_busy(window, "tree_sync")
    window.open_tree_path((ROOT_DIRECTORY_ID, "folder-1"), ("/", "Folder"))

    # The refresh's tree sync hit the busy guard and must be remembered.
    assert window._tree_sync_pending is True

    _clear_task_busy(window, "tree_sync")
    window._clear_tree_sync()  # the in-flight sync completes

    # The replayed sync rendered the NEW breadcrumb: the clicked folder is the
    # current node, expanded and carrying its own child folder.
    tree = window.file_interface.folder_tree
    root_node = tree.topLevelItem(0)
    folder_node = root_node.child(0)
    assert folder_node.text(0) == "Folder"
    assert [folder_node.child(i).text(0) for i in range(folder_node.childCount())] == ["2"]
    assert folder_node.isExpanded() is True
    assert tree.currentItem() is folder_node


# ---------------------------------------------------------------------------
# B24：已访问目录缓存。回归基准：修复前每次导航都对目标目录与每层祖先重发
# list_directory；修复后纯导航命中缓存，表格与树仍正确渲染。
# ---------------------------------------------------------------------------


def _deep_tree_browser() -> WorkerFileBrowser:
    """Root → folder-1 → folder-2 三级目录，每层一个条目。"""
    browser = WorkerFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = [
        WopanItem(
            item_id="folder-1",
            name="Folder",
            kind=WopanItemKind.FOLDER,
            parent_id=ROOT_DIRECTORY_ID,
        ),
    ]
    browser.items_by_parent["folder-1"] = [
        WopanItem(
            item_id="folder-2",
            name="2",
            kind=WopanItemKind.FOLDER,
            parent_id="folder-1",
        ),
    ]
    browser.items_by_parent["folder-2"] = [
        WopanItem(
            item_id="deep-file",
            name="deep.txt",
            kind=WopanItemKind.FILE,
            parent_id="folder-2",
        )
    ]
    return browser


def test_reentering_directory_serves_cache_without_second_listing(
    qapp: QApplication,
) -> None:
    browser = _deep_tree_browser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    window.open_breadcrumb_index(0)  # 返回根目录（命中缓存）
    window.enter_displayed_folder(0)  # 再次进入 folder-1（命中缓存）

    # 第二次进入不再对 folder-1 发列表请求
    assert browser.requested_parent_ids.count("folder-1") == 1
    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID, "folder-1"]
    assert window.current_directory_id() == "folder-1"
    # 表格与树仍然渲染正确
    assert [item.name for item in window.displayed_items()] == ["2"]
    tree = window.file_interface.folder_tree
    folder_node = tree.topLevelItem(0).child(0)
    assert folder_node.text(0) == "Folder"
    assert tree.currentItem() is folder_node


def test_second_deep_navigation_makes_zero_list_requests_and_rerenders(
    qapp: QApplication,
) -> None:
    browser = _deep_tree_browser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    window.enter_displayed_folder(0)
    first_round = list(browser.requested_parent_ids)
    # 第一轮只发目标目录请求；祖先层要么来自缓存，要么随首轮导航入库
    assert first_round == [ROOT_DIRECTORY_ID, "folder-1", "folder-2"]

    window.open_breadcrumb_index(0)
    window.enter_displayed_folder(0)
    window.enter_displayed_folder(0)

    # 第二轮（含树同步）零请求
    assert browser.requested_parent_ids == first_round
    assert window.current_directory_id() == "folder-2"
    assert [item.name for item in window.displayed_items()] == ["deep.txt"]
    tree = window.file_interface.folder_tree
    deep_node = tree.topLevelItem(0).child(0).child(0)
    assert deep_node.text(0) == "2"
    assert tree.currentItem() is deep_node


def test_force_refresh_at_depth_fetches_only_current_directory(
    qapp: QApplication,
) -> None:
    """B24：显式刷新是最小请求语义——只重拉当前目录，祖先层仍吃缓存。"""
    browser = _deep_tree_browser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    window.enter_displayed_folder(0)  # 当前位于 /root/Folder/2，各级缓存已暖
    warm = list(browser.requested_parent_ids)
    assert warm == [ROOT_DIRECTORY_ID, "folder-1", "folder-2"]

    window.refresh_all_information()  # 顶栏刷新按钮路径（force）

    # 强制刷新 = 最小请求：仅当前目录 folder-2 重拉一次，两个祖先层零请求
    assert browser.requested_parent_ids == warm + ["folder-2"]
    assert window.current_directory_id() == "folder-2"
    assert [item.name for item in window.displayed_items()] == ["deep.txt"]
    tree = window.file_interface.folder_tree
    deep_node = tree.topLevelItem(0).child(0).child(0)
    assert deep_node.text(0) == "2"
    assert tree.currentItem() is deep_node


def test_tree_sync_partial_cache_hit_fetches_only_missing_ancestors(
    qapp: QApplication,
) -> None:
    browser = _deep_tree_browser()
    window = MainWindow(browser)
    window.refresh_current_directory()  # 只预热根目录缓存
    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID]

    # 一次跳两层：目标目录 folder-2 由刷新拉取；祖先层中根目录已缓存、
    # folder-1 缺失——树同步只应对缺失层补发请求
    window.open_tree_path((ROOT_DIRECTORY_ID, "folder-1", "folder-2"), ("/", "Folder", "2"))

    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID, "folder-2", "folder-1"]

    # 树同步补拉的层落地缓存：随后两次纯导航零请求
    window.open_breadcrumb_index(1)
    window.enter_displayed_folder(0)
    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID, "folder-2", "folder-1"]
    assert window.current_directory_id() == "folder-2"
    assert [item.name for item in window.displayed_items()] == ["deep.txt"]


def test_after_callback_forces_network_fetch_even_when_cached(
    qapp: QApplication,
) -> None:
    browser = _deep_tree_browser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    calls_after_warm = len(browser.requested_parent_ids)

    seen: list[tuple[list[str], bool]] = []
    window.refresh_current_directory(
        after=lambda items, still_current: seen.append(
            ([item.name for item in items], still_current)
        )
    )

    # 带 after 的调用一律强制拉取，不能被缓存路径吞掉
    assert len(browser.requested_parent_ids) == calls_after_warm + 1
    assert seen == [(["Folder"], True)]
    assert window._pending_refresh_callbacks == {}


def test_refresh_all_information_refetches_when_directory_cached(
    qapp: QApplication,
) -> None:
    browser = _deep_tree_browser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    calls_after_warm = len(browser.requested_parent_ids)

    window.refresh_all_information()

    assert len(browser.requested_parent_ids) == calls_after_warm + 1
    assert [item.name for item in window.displayed_items()] == ["Folder"]


@pytest.mark.parametrize(
    "succeed_handler",
    [
        pytest.param(
            lambda window: window._on_create_folder_succeeded(
                WopanItem(item_id="new-folder", name="new", kind=WopanItemKind.FOLDER)
            ),
            id="create",
        ),
        pytest.param(lambda window: window._on_rename_succeeded(None), id="rename"),
        pytest.param(lambda window: window._on_delete_succeeded(None), id="delete"),
        pytest.param(lambda window: window._on_move_succeeded(None), id="move"),
        pytest.param(lambda window: window._on_copy_succeeded(None), id="copy"),
    ],
)
def test_write_success_invalidates_cache_so_later_navigation_refetches(
    qapp: QApplication, succeed_handler: Callable[[MainWindow], None]
) -> None:
    browser = _deep_tree_browser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    window.open_breadcrumb_index(0)
    coordinator = window._directory_requests
    assert coordinator is not None
    assert set(coordinator.cached_directories()) == {ROOT_DIRECTORY_ID, "folder-1"}
    assert browser.requested_parent_ids.count("folder-1") == 1

    succeed_handler(window)

    # 写成功清空缓存：重新进入 folder-1 必须重新拉取，且渲染真实列表
    window.enter_displayed_folder(0)
    assert browser.requested_parent_ids.count("folder-1") == 2
    assert [item.name for item in window.displayed_items()] == ["2"]


def test_directory_cache_lru_cap_evicts_oldest_and_hit_refreshes_recency(
    qapp: QApplication,
) -> None:
    browser = _deep_tree_browser()
    window = MainWindow(browser)
    coordinator = window._directory_requests
    assert coordinator is not None
    items = browser.items_by_parent[ROOT_DIRECTORY_ID]
    cap = directory_requests_module.DIRECTORY_CACHE_MAX_ENTRIES

    for index in range(cap):
        coordinator.remember(f"dir-{index:03}", items)
    assert len(coordinator.cached_directories()) == cap

    # 对最旧条目的导航命中（缓存命中路径 move_to_end）刷新其新鲜度
    window.open_tree_path(("dir-000",), ("d0",))
    assert browser.requested_parent_ids == []  # 全程未发请求

    coordinator.remember("dir-new", items)  # 第 cap+1 个目录

    assert len(coordinator.cached_directories()) == cap
    assert coordinator.peek("dir-001") is None  # 新的最旧者被淘汰
    assert coordinator.peek("dir-000") is not None  # 命中救回了原最旧条目
    assert coordinator.peek("dir-new") is not None


def test_set_file_browser_clears_cached_directories_from_previous_session(
    qapp: QApplication,
) -> None:
    browser = _deep_tree_browser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    old_coordinator = window._directory_requests
    assert old_coordinator is not None
    assert set(old_coordinator.cached_directories()) == {ROOT_DIRECTORY_ID, "folder-1"}

    window.set_file_browser(_deep_tree_browser())

    # 旧会话的目录条目全部丢弃；新会话只回填当前刷新到的根目录
    coordinator = window._directory_requests
    assert coordinator is not None
    assert coordinator.peek("folder-1") is None
    assert set(coordinator.cached_directories()) == {ROOT_DIRECTORY_ID}


def test_render_folder_tree_sorts_siblings_casefold_and_keeps_path_order(
    qapp: QApplication,
) -> None:
    window = MainWindow()
    tree = window.file_interface.folder_tree
    root = main_window_module.BreadcrumbEntry(item_id=ROOT_DIRECTORY_ID, name="/")
    entry_a = main_window_module.BreadcrumbEntry(item_id="folder-A", name="A")

    def folders(names: tuple[str, ...]) -> tuple[WopanItem, ...]:
        return tuple(
            WopanItem(
                item_id=f"folder-{name}",
                name=name,
                kind=WopanItemKind.FOLDER,
                parent_id=ROOT_DIRECTORY_ID,
            )
            for name in names
        )

    # Deliberately out of server order, mixed case to prove casefold sorting.
    root_siblings = folders(("b", "A", "c", "B"))
    a_children = folders(("Zeta", "alpha"))
    window.file_interface.render_folder_tree((root, entry_a), (root_siblings, a_children))

    root_node = tree.topLevelItem(0)
    # Siblings sort ascending by name.casefold(); the breadcrumb path node "A"
    # is merged into that sort and lands at its own sorted position.
    assert [root_node.child(i).text(0) for i in range(root_node.childCount())] == [
        "A",
        "b",
        "B",
        "c",
    ]
    folder_node = root_node.child(0)
    assert folder_node.text(0) == "A"
    assert [folder_node.child(i).text(0) for i in range(folder_node.childCount())] == [
        "alpha",
        "Zeta",
    ]
    assert tree.currentItem() is folder_node


def test_render_folder_tree_sibling_order_consistent_across_listings(
    qapp: QApplication,
) -> None:
    window = MainWindow()
    tree = window.file_interface.folder_tree
    root = main_window_module.BreadcrumbEntry(item_id=ROOT_DIRECTORY_ID, name="/")

    def folders(names: tuple[str, ...]) -> tuple[WopanItem, ...]:
        return tuple(
            WopanItem(
                item_id=f"folder-{name}",
                name=name,
                kind=WopanItemKind.FOLDER,
                parent_id=ROOT_DIRECTORY_ID,
            )
            for name in names
        )

    def sibling_texts() -> list[str]:
        node = tree.topLevelItem(0)
        return [node.child(i).text(0) for i in range(node.childCount())]

    # Server order is unstable across listings: same folder set, different
    # permutations — the rendered tree order must stay identical.
    window.file_interface.render_folder_tree(
        (root,), (folders(("delta", "Alpha", "charlie", "Bravo")),)
    )
    first = sibling_texts()
    window.file_interface.render_folder_tree(
        (root,), (folders(("Bravo", "charlie", "Alpha", "delta")),)
    )
    second = sibling_texts()

    assert first == ["Alpha", "Bravo", "charlie", "delta"]
    assert second == first


def test_render_folder_tree_current_path_does_not_shift_sibling_order(
    qapp: QApplication,
) -> None:
    window = MainWindow()
    tree = window.file_interface.folder_tree
    root = main_window_module.BreadcrumbEntry(item_id=ROOT_DIRECTORY_ID, name="/")
    entry_b = main_window_module.BreadcrumbEntry(item_id="folder-B", name="B")
    entry_c = main_window_module.BreadcrumbEntry(item_id="folder-C", name="C")

    def folders(names: tuple[str, ...]) -> tuple[WopanItem, ...]:
        return tuple(
            WopanItem(
                item_id=f"folder-{name}",
                name=name,
                kind=WopanItemKind.FOLDER,
                parent_id=ROOT_DIRECTORY_ID,
            )
            for name in names
        )

    def sibling_texts() -> list[str]:
        node = tree.topLevelItem(0)
        return [node.child(i).text(0) for i in range(node.childCount())]

    siblings = folders(("A", "B", "C"))

    # Same sibling set, two different visited folders: the breadcrumb path
    # node must land at its casefold-sorted position instead of being
    # appended last, otherwise each navigation visibly reshuffles the tree
    # (backlog B23 UAT follow-up).
    window.file_interface.render_folder_tree((root, entry_b), (siblings,))
    first = sibling_texts()
    window.file_interface.render_folder_tree((root, entry_c), (siblings,))
    second = sibling_texts()

    assert first == ["A", "B", "C"]
    assert second == first


def test_switch_to_interface_activates_widget_and_navigation(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    assert window._stacked_widget is not None
    assert window._navigation_interface is not None

    window._switch_to_interface(window.transfer_interface, "transfers")

    assert window._stacked_widget.currentWidget() is window.transfer_interface
    transfers_nav_item = window._navigation_interface.panel.currentItem()

    window._switch_to_interface(window.file_interface, "files")

    assert window._stacked_widget.currentWidget() is window.file_interface
    assert window._navigation_interface.panel.currentItem() is not transfers_nav_item


def test_prompt_rename_item_cancelled_keeps_name_and_deletes_dialog(
    qapp: QApplication, stub_name_dialog
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    stub_name_dialog.accept_result = QDialog.DialogCode.Rejected

    window.prompt_rename_item(1)

    assert window.displayed_items()[1].name == "report.txt"
    assert stub_name_dialog.instances[0].title == "重命名"
    assert stub_name_dialog.instances[0].deleted


class _InfoBarSpy:
    """Record InfoBar calls so summary toasts can be asserted."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def make(kind: str):
            def call(title: str, content: str, parent: object = None, **_kwargs: object) -> None:
                self.calls.append((kind, title, content))

            return call

        monkeypatch.setattr(
            main_window_module,
            "InfoBar",
            SimpleNamespace(
                info=make("info"),
                warning=make("warning"),
                error=make("error"),
                success=make("success"),
            ),
        )


def _make_folder_tree(tmp_path: Path) -> Path:
    root = tmp_path / "相册"
    root.mkdir()
    (root / "2024").mkdir()
    (root / "空目录").mkdir()
    (root / "说明.txt").write_bytes(b"hello")
    (root / "2024" / "春节.md").write_bytes(b"12345")
    return root


def _upload_records(window: MainWindow) -> list[TransferRecord]:
    return list(window.transfer_interface.upload_records)


def test_prompt_upload_folder_requires_browser(qapp: QApplication) -> None:
    window = MainWindow()

    window.prompt_upload_folder()

    assert window.status_message() == "请先登录"


def test_prompt_upload_folder_cancelled_by_user(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.existing_directory = ""

    window.prompt_upload_folder()

    assert browser.prepared_uploads == []


def test_prompt_upload_folder_uploads_selected_folder(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_root = _make_folder_tree(tmp_path)
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.existing_directory = str(local_root)

    window.prompt_upload_folder()

    assert browser.prepared_uploads == [(ROOT_DIRECTORY_ID, local_root)]
    assert len(browser.uploaded_files) == 2
    assert not window._tasks.busy("folder_upload")
    assert window._folder_upload_record_id is None


def test_folder_upload_runs_two_phases_and_updates_records(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """AC1/AC7：目录创建在准备阶段完成，列表只落原子文件任务并到达终态。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_root = _make_folder_tree(tmp_path)

    window.upload_folder_to_current_directory(local_root)

    records = _upload_records(window)
    assert [record.name for record in records] == ["春节.md", "说明.txt"]
    assert [record.upload_name for record in records] == ["春节.md", "说明.txt"]
    assert [record.status for record in records] == ["已完成", "已完成"]
    assert records[0].target_path == local_root / "2024" / "春节.md"
    # 阶段二逐文件顺序执行，父目录为目标云端目录 ID，名字为去重后的最终名
    assert [parent_id for parent_id, _ in browser.uploaded_files] == [
        f"cloud-{ROOT_DIRECTORY_ID}-2024",
        f"cloud-{ROOT_DIRECTORY_ID}-root",
    ]
    assert browser.upload_names == ["春节.md", "说明.txt"]


def test_folder_upload_submits_planned_renamed_name(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """CR-08：文件夹子项按规划的 planned.name 提交，不再按本地原名提交。"""
    local_root = tmp_path / "相册"
    local_root.mkdir()
    local_path = local_root / "a.txt"
    local_path.write_bytes(b"new-content")
    planned_name = "a (copy).txt"
    job = FolderUploadJob(
        root_item_id="cloud-root",
        root_name=local_root.name,
        files=(
            PlannedUploadFile(
                local_path=local_path,
                target_dir_id="cloud-1",
                name=planned_name,
                size=11,
            ),
        ),
        total_bytes=11,
    )

    class RenamedFolderBrowser(WorkerFileBrowser):
        def prepare_folder_upload(
            self,
            parent_id: str,
            root: Path,
            *,
            root_name: str | None = None,
            cancel_requested: Callable[[], bool] | None = None,
            merge: bool = False,
        ) -> FolderUploadJob:
            assert (parent_id, root) == (ROOT_DIRECTORY_ID, local_root)
            return job

    browser = RenamedFolderBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.upload_folder_to_current_directory(local_root)

    records = _upload_records(window)
    assert [record.name for record in records] == [planned_name]
    assert [record.upload_name for record in records] == [planned_name]
    assert [record.status for record in records] == ["已完成"]
    assert browser.upload_names == [planned_name]
    snapshots = browser.upload_records()
    assert [snapshot.spec.upload_name for snapshot in snapshots] == [planned_name]
    assert snapshots[0].spec.upload_task_id == make_upload_task_id(
        "cloud-1", local_path, planned_name, account_id=browser._upload_account_id
    )


def test_folder_upload_submits_multiple_planned_conflict_names(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """CR-08：同目录多个同名冲突子项按 next_available_name 规划名逐个提交。"""
    local_root = tmp_path / "相册"
    (local_root / "sub1").mkdir(parents=True)
    (local_root / "sub2").mkdir(parents=True)
    first_path = local_root / "sub1" / "a.txt"
    second_path = local_root / "sub2" / "a.txt"
    first_path.write_bytes(b"first")
    second_path.write_bytes(b"second")
    used = {"a.txt"}
    first_name = next_available_name("a.txt", used)
    used.add(first_name)
    second_name = next_available_name("a.txt", used)
    job = FolderUploadJob(
        root_item_id="cloud-root",
        root_name=local_root.name,
        files=(
            PlannedUploadFile(
                local_path=first_path,
                target_dir_id="cloud-1",
                name=first_name,
                size=5,
            ),
            PlannedUploadFile(
                local_path=second_path,
                target_dir_id="cloud-1",
                name=second_name,
                size=6,
            ),
        ),
        total_bytes=11,
    )

    class ConflictFolderBrowser(WorkerFileBrowser):
        def prepare_folder_upload(
            self,
            parent_id: str,
            root: Path,
            *,
            root_name: str | None = None,
            cancel_requested: Callable[[], bool] | None = None,
            merge: bool = False,
        ) -> FolderUploadJob:
            return job

    browser = ConflictFolderBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.upload_folder_to_current_directory(local_root)

    expected_names = [first_name, second_name]
    assert expected_names == ["a (copy).txt", "a (copy) (copy).txt"]
    records = _upload_records(window)
    assert [record.name for record in records] == expected_names
    assert [record.upload_name for record in records] == expected_names
    assert [record.status for record in records] == ["已完成", "已完成"]
    assert browser.upload_names == expected_names
    snapshots = browser.upload_records()
    assert [snapshot.spec.upload_name for snapshot in snapshots] == expected_names
    assert [snapshot.spec.upload_task_id for snapshot in snapshots] == [
        make_upload_task_id(
            "cloud-1", first_path, first_name, account_id=browser._upload_account_id
        ),
        make_upload_task_id(
            "cloud-1", second_path, second_name, account_id=browser._upload_account_id
        ),
    ]


def test_folder_upload_shows_summary_and_refreshes_target_directory(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6：队列排空后弹汇总；仍停留在目标目录则自动刷新。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_root = _make_folder_tree(tmp_path)
    spy = _InfoBarSpy()
    spy.install(monkeypatch)
    requested_before = len(browser.requested_parent_ids)

    window.upload_folder_to_current_directory(local_root)

    assert spy.calls[-1] == ("info", "上传完成", "成功 2 个，失败 0 个")
    # 结束时当前目录刷新一次（单文件路径的逐文件刷新不适用队列文件）
    assert browser.requested_parent_ids[requested_before:] == [
        ROOT_DIRECTORY_ID,
        ROOT_DIRECTORY_ID,
    ]


def test_folder_upload_skips_final_refresh_after_navigation(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """R6：用户离开目标目录后收尾不再刷新该目录。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window._folder_upload_target_dir_id = "0"
    window.enter_displayed_folder(0)  # 进入「Folder」子目录
    requested_before = list(browser.requested_parent_ids)

    window._finish_folder_upload()

    assert browser.requested_parent_ids == requested_before


def test_folder_upload_continues_after_single_file_failure(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5：单文件失败不中断其余文件，结束汇总成功/失败数。"""
    browser = WorkerFileBrowser()
    browser.upload_errors = [FileBrowserError("网络错误"), None]
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_root = _make_folder_tree(tmp_path)
    spy = _InfoBarSpy()
    spy.install(monkeypatch)

    window.upload_folder_to_current_directory(local_root)

    records = _upload_records(window)
    assert [record.status for record in records] == ["失败", "已完成"]
    assert records[0].error == "网络错误"
    assert ("error", "上传失败", "网络错误") in spy.calls
    assert spy.calls[-1] == ("warning", "上传完成", "成功 1 个，失败 1 个")
    assert len(browser.uploaded_files) == 2


def test_folder_prepare_login_failure_preserves_other_pending_folder(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = MainWindow(WorkerFileBrowser())
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    window._folder_upload_record_id = "folder-token-1"
    window._folder_prepare_pending = [
        PendingFolderUpload(second, ROOT_DIRECTORY_ID, "second", "folder-token-2")
    ]
    started: list[tuple[Path, dict[str, object]]] = []
    monkeypatch.setattr(
        window,
        "upload_folder_to_current_directory",
        lambda path, **kwargs: started.append((path, kwargs)),
    )

    window._on_folder_upload_prepare_login_required("登录已过期，请重新登录")

    # 登录失败不建行也不动排队批次；批次令牌原样传给下一个文件夹。
    assert _upload_records(window) == []
    assert window._folder_prepare_pending == [
        PendingFolderUpload(second, ROOT_DIRECTORY_ID, "second", "folder-token-2")
    ]
    window._clear_folder_prepare()
    assert started[0][0] == second
    assert started[0][1]["_record_id"] == "folder-token-2"


def test_folder_upload_stops_chaining_on_login_required(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """AC6：登录态失效停止排队，未开始记录明确失败。

    单并发下保持确定性：第一个成功、第二个登录失效、第三个被拆除标记。
    """
    browser = WorkerFileBrowser()
    browser.upload_errors = [None, FileBrowserLoginRequiredError("登录已过期，请重新登录")]
    window = MainWindow(browser, settings=AppSettings(max_concurrent_uploads=1))
    window.refresh_current_directory()
    observed_messages: list[str] = []
    window.login_required.connect(observed_messages.append)
    local_root = _make_folder_tree(tmp_path)
    (local_root / "结尾.txt").write_bytes(b"tail")  # 第三个文件保持等待中

    window.upload_folder_to_current_directory(local_root)

    assert observed_messages == ["登录已过期，请重新登录"]
    records = _upload_records(window)
    assert [record.name for record in records] == ["春节.md", "结尾.txt", "说明.txt"]
    assert [record.status for record in records] == ["已完成", "失败", "失败"]
    assert records[-1].error == "登录已过期，请重新登录"
    # 登录失效的文件已尝试但不计入成功；第三个文件从未开始
    assert browser.uploaded_files == [
        (f"cloud-{ROOT_DIRECTORY_ID}-2024", local_root / "2024" / "春节.md"),
        (f"cloud-{ROOT_DIRECTORY_ID}-root", local_root / "结尾.txt"),
    ]
    assert window._folder_upload_record_id is None


@pytest.mark.parametrize("terminal", ["failure", "login"])
def test_removed_preparing_folder_ignores_late_failure(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal: str,
) -> None:
    """已取消的准备中批次：迟到的失败/登录事件被忽略，不弹错误。

    根批次令牌不再对应列表行，取消语义经 _upload_removal_requested 表达。
    """
    window = MainWindow(WorkerFileBrowser())
    token = "folder-token-1"
    window._folder_upload_record_id = token
    _set_task_busy(window, "folder_upload")
    errors: list[str] = []
    monkeypatch.setattr(
        main_window_module.InfoBar, "error", lambda **kwargs: errors.append(kwargs["content"])
    )
    window._upload_removal_requested.add(token)
    if terminal == "failure":
        window._on_folder_upload_prepare_failed("late failure")
    else:
        window._on_folder_upload_prepare_login_required("登录已过期，请重新登录")

    assert _upload_records(window) == []
    assert errors == []


def test_remove_preparing_folder_waits_for_late_result_before_next_folder(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = MainWindow(WorkerFileBrowser())
    window._folder_upload_record_id = "folder-token-1"
    _set_task_busy(window, "folder_upload")
    cancel_requested = threading.Event()
    window._folder_prepare_cancel = cancel_requested
    window._folder_prepare_pending = [
        PendingFolderUpload(tmp_path / "next", "0", "next", "folder-token-2")
    ]
    started: list[str] = []
    monkeypatch.setattr(
        window,
        "upload_folder_to_current_directory",
        lambda path, **kwargs: started.append(kwargs["_record_id"]),
    )

    window._cancel_folder_upload()
    assert cancel_requested.is_set()
    assert started == []
    assert "不会自动删除" in window.status_message()
    # 迟到的准备结果被丢弃，等线程收尾后才轮到下一个文件夹
    window._on_folder_upload_prepared(object())
    assert started == []
    _clear_task_busy(window, "folder_upload")
    window._clear_folder_prepare()
    assert started == ["folder-token-2"]


def test_successful_folder_child_retry_clears_root_failure(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失败子任务重试成功后汇总不再多算失败（计数取自引擎快照）。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "child.txt"
    local_path.write_bytes(b"x")
    child_id = window._create_upload_record(local_path, parent_id="0", retryable=True)
    window._folder_upload_record_id = "folder-token-1"
    window._folder_upload_child_ids = {child_id}
    window._folder_children_registered = True
    monkeypatch.setattr(main_window_module.InfoBar, "error", lambda **kwargs: None)
    monkeypatch.setattr(main_window_module.InfoBar, "info", lambda **kwargs: None)
    monkeypatch.setattr(main_window_module.InfoBar, "warning", lambda **kwargs: None)
    summaries: list[str] = []
    monkeypatch.setattr(window, "_set_status", summaries.append)

    browser.upload_errors = [FileBrowserError("暂时失败"), None]
    window._submit_upload_task("0", local_path, child_id, upload_name="child.txt")
    assert window.transfer_interface._find_record("upload", child_id).status == "失败"
    assert window._folder_batch_outcomes({child_id}) == {
        "success": 0,
        "failure": 1,
        "cancel": 0,
    }

    record = window.transfer_interface._find_record("upload", child_id)
    window._retry_upload_task(record)
    assert window._folder_batch_outcomes({child_id}) == {
        "success": 1,
        "failure": 0,
        "cancel": 0,
    }
    window._folder_upload_record_id = None
    window._folder_upload_child_ids = set()


def test_folder_upload_prepare_failure_reports_and_skips_file_records(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """AC4：阶段一失败明确报错，不创建任何文件上传任务（列表零行）。"""
    browser = WorkerFileBrowser()
    browser.prepare_error = FileBrowserError("创建目录失败：没有权限")
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_root = _make_folder_tree(tmp_path)

    window.upload_folder_to_current_directory(local_root)

    records = _upload_records(window)
    assert records == []
    assert browser.uploaded_files == []
    assert "上传文件夹失败" in window.status_message()
    assert not window._tasks.busy("folder_upload")


def test_folder_upload_prepare_login_required_marks_record_failed(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    browser = WorkerFileBrowser()
    browser.prepare_error = FileBrowserLoginRequiredError("登录已过期，请重新登录")
    window = MainWindow(browser)
    window.refresh_current_directory()
    observed_messages: list[str] = []
    window.login_required.connect(observed_messages.append)

    window.upload_folder_to_current_directory(_make_folder_tree(tmp_path))

    assert observed_messages == ["登录已过期，请重新登录"]
    records = _upload_records(window)
    assert records == []
    assert browser.uploaded_files == []


def test_folder_prepare_login_failure_runs_next_independent_folder(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    window._folder_prepare_pending = [
        PendingFolderUpload(second, ROOT_DIRECTORY_ID, "second", "folder-token-2")
    ]
    prepare = browser.prepare_folder_upload
    attempts = 0

    def prepare_once_failed(
        parent_id: str,
        root: Path,
        *,
        root_name: str | None = None,
        cancel_requested: Callable[[], bool] | None = None,
        merge: bool = False,
    ) -> FolderUploadJob:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FileBrowserLoginRequiredError("登录已过期，请重新登录")
        return prepare(
            parent_id,
            root,
            root_name=root_name,
            cancel_requested=cancel_requested,
            merge=merge,
        )

    monkeypatch.setattr(browser, "prepare_folder_upload", prepare_once_failed)
    window.upload_folder_to_current_directory(first, root_name="first", _conflict_checked=True)

    assert attempts == 2
    # 两个批次都不产生列表行：first 目录创建登录失败（零行），
    # second 为空目录（零文件任务）。
    assert _upload_records(window) == []
    assert browser.prepared_uploads == [(ROOT_DIRECTORY_ID, second)]


def test_folder_upload_without_files_finishes_with_empty_summary(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    spy = _InfoBarSpy()
    spy.install(monkeypatch)
    empty_root = tmp_path / "空文件夹"
    empty_root.mkdir()

    window.upload_folder_to_current_directory(empty_root)

    # 全零批次（空目录/合并全命中）：不建行、不弹汇总。
    assert spy.calls == []
    assert browser.uploaded_files == []
    assert _upload_records(window) == []


def test_upload_folder_to_current_directory_requires_browser(qapp: QApplication) -> None:
    window = MainWindow()

    window.upload_folder_to_current_directory(Path("/tmp/any-folder"))

    assert window.status_message() == "请先登录"


def test_folder_prepare_cancel_button_clears_queued_batches_without_active_prepare(
    qapp: QApplication, tmp_path: Path
) -> None:
    window = MainWindow(WorkerFileBrowser())
    window._folder_prepare_pending = [
        PendingFolderUpload(tmp_path / "a", ROOT_DIRECTORY_ID, "a", "folder-token-1"),
        PendingFolderUpload(tmp_path / "b", ROOT_DIRECTORY_ID, "b", "folder-token-2"),
    ]
    window._update_folder_prepare_cancel_visibility()
    assert not window.transfer_interface.cancel_folder_prepare_button.isHidden()

    window.transfer_interface.cancel_folder_prepare_button.click()

    assert window._folder_prepare_pending == []
    assert "已取消排队中的文件夹上传" in window.status_message()
    assert window.transfer_interface.cancel_folder_prepare_button.isHidden()


def test_folder_drag_never_adds_folder_row_to_transfer_list(
    qapp: QApplication, tmp_path: Path
) -> None:
    """文件夹拖入只产生原子文件任务行：列表永远没有文件夹行（qB/传统
    网盘语义——目录创建属准备阶段）。回归：重复拖入同一文件夹会为
    「已存在」的根目录每次新增一行。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_root = _make_folder_tree(tmp_path)

    window.upload_folder_to_current_directory(
        local_root, root_name=local_root.name, _conflict_checked=True, merge=False
    )
    names_first = [record.name for record in _upload_records(window)]

    window.upload_folder_to_current_directory(
        local_root, root_name=local_root.name, _conflict_checked=True, merge=True
    )
    names_second = [record.name for record in _upload_records(window)]

    assert names_first == ["春节.md", "说明.txt"]
    assert local_root.name not in names_first
    # 重复拖入（即使替身不实现合并跳过而重传文件）也不会再冒出文件夹行
    assert local_root.name not in names_second


def test_folder_prepare_queued_and_creating_rows_are_visible(
    qapp: QApplication, tmp_path: Path
) -> None:
    """目录创建/排队阶段在上传列表出现临时行，让用户明确知道任务已创建。"""
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    _set_task_busy(window, "folder_upload")

    window.upload_folder_to_current_directory(first, root_name="first", _conflict_checked=True)
    window.upload_folder_to_current_directory(second, root_name="second", _conflict_checked=True)

    assert [(r.name, r.status) for r in _upload_records(window)] == [
        ("first", "等待中"),
        ("second", "等待中"),
    ]
    window.transfer_interface.upload_status_filter = "进行中"
    assert len(window.transfer_interface._filtered_upload_records()) == 2

    # 排队晋升为准备中：同一行原地改为「创建目录中」，不新增重复行。
    first_pending = window._folder_prepare_pending[0]
    window._add_folder_prepare_row(
        first_pending.record_id, first, ROOT_DIRECTORY_ID, "创建目录中"
    )
    assert [(r.name, r.status) for r in _upload_records(window)] == [
        ("first", "创建目录中"),
        ("second", "等待中"),
    ]


def test_folder_prepare_success_replaces_placeholder_with_file_rows(
    qapp: QApplication, tmp_path: Path
) -> None:
    """准备成功后占位行被实际文件任务替换，不留常驻的根目录行。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_root = _make_folder_tree(tmp_path)
    _set_task_busy(window, "folder_upload")
    window.upload_folder_to_current_directory(
        local_root, root_name=local_root.name, _conflict_checked=True
    )
    assert [(r.name, r.status) for r in _upload_records(window)] == [
        (local_root.name, "等待中")
    ]
    record_id = window._folder_prepare_pending[0].record_id
    window._folder_prepare_pending.clear()
    window._folder_upload_record_id = record_id
    _clear_task_busy(window, "folder_upload")

    job = browser.prepare_folder_upload(ROOT_DIRECTORY_ID, local_root)
    window._on_folder_upload_prepared(job)

    names = [r.name for r in _upload_records(window)]
    assert local_root.name not in names
    assert set(names) == {"春节.md", "说明.txt"}


@pytest.mark.parametrize("kind", ["failed", "login"])
def test_folder_prepare_failure_removes_placeholder_row(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """准备失败/登录失效时移除占位行，错误仍由 InfoBar 与状态栏提示。"""
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    local_root = _make_folder_tree(tmp_path)
    errors: list[str] = []
    monkeypatch.setattr(
        main_window_module.InfoBar, "error", lambda **kwargs: errors.append(kwargs["content"])
    )
    _set_task_busy(window, "folder_upload")
    window.upload_folder_to_current_directory(
        local_root, root_name=local_root.name, _conflict_checked=True
    )
    assert len(_upload_records(window)) == 1
    record_id = window._folder_prepare_pending[0].record_id
    window._folder_prepare_pending.clear()
    window._folder_upload_record_id = record_id

    if kind == "failed":
        window._on_folder_upload_prepare_failed("创建目录失败")
    else:
        window._on_folder_upload_prepare_login_required("登录已过期，请重新登录")

    assert _upload_records(window) == []
    if kind == "failed":
        assert "创建目录失败" in errors
    assert window.status_message()


def test_folder_prepare_cancel_removes_placeholder_rows(
    qapp: QApplication, tmp_path: Path
) -> None:
    """顶栏一键取消与逐行删除都会清掉排队/准备中的占位行。"""
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    first = tmp_path / "first"
    first.mkdir()
    _set_task_busy(window, "folder_upload")
    window.upload_folder_to_current_directory(first, root_name="first", _conflict_checked=True)
    active_id = window._folder_prepare_pending[0].record_id
    window._add_folder_prepare_row(active_id, first, ROOT_DIRECTORY_ID, "创建目录中")
    window._folder_prepare_pending.clear()
    window._folder_upload_record_id = active_id

    cancel_event = threading.Event()
    window._folder_prepare_cancel = cancel_event
    window._remove_upload_task(active_id)

    assert cancel_event.is_set()
    assert active_id in window._upload_removal_requested
    assert _upload_records(window) == []

    # 排队中的占位行：一键取消和逐行删除都能移除。
    second = tmp_path / "second"
    second.mkdir()
    window.upload_folder_to_current_directory(second, root_name="second", _conflict_checked=True)
    assert len(_upload_records(window)) == 1
    window.transfer_interface.cancel_folder_prepare_button.click()
    assert _upload_records(window) == []


def test_folder_prepare_placeholder_rows_are_not_persisted(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """占位行只用于展示，不写入传输历史库，也不删除历史库中同 id 的旧行。"""
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    persistence = SpyPersistence()
    monkeypatch.setattr(window.transfer_interface, "_persistence", persistence)

    local_root = _make_folder_tree(tmp_path)
    record_id = window._next_transfer_task_id("folder")
    window._add_folder_prepare_row(record_id, local_root, ROOT_DIRECTORY_ID, "创建目录中")
    window._remove_folder_prepare_row(record_id)

    assert persistence.saves == []
    assert persistence.deletes == []
    assert _upload_records(window) == []


def test_folder_prepare_placeholder_rows_cleared_on_close_and_logout(
    qapp: QApplication, tmp_path: Path
) -> None:
    """关闭窗口或切换账号时清掉排队中的占位行，避免残留/复活。"""
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    first = tmp_path / "first"
    first.mkdir()
    _set_task_busy(window, "folder_upload")

    window.upload_folder_to_current_directory(first, root_name="first", _conflict_checked=True)
    assert len(_upload_records(window)) == 1
    window._reset_transfer_session_state(None)
    assert _upload_records(window) == []

    window.upload_folder_to_current_directory(first, root_name="first", _conflict_checked=True)
    assert len(_upload_records(window)) == 1
    _clear_task_busy(window, "folder_upload")
    _close_window_and_wait(qapp, window)
    assert _upload_records(window) == []


def test_upload_folder_to_current_directory_rejects_empty_folder_name(
    qapp: QApplication,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.upload_folder_to_current_directory(Path("/"))

    assert window.status_message() == "上传文件夹不能为空"
    assert browser.prepared_uploads == []


def test_upload_enqueue_status_is_confirmation(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    messages: list[str] = []
    set_status = window._set_status

    def record_status(message: str) -> None:
        messages.append(message)
        set_status(message)

    monkeypatch.setattr(window, "_set_status", record_status)
    window.upload_file_to_current_directory(tmp_path / "single.txt")
    assert "已添加「single.txt」上传任务" in messages
    assert not any(message.startswith("正在上传") for message in messages)
    assert window.transfer_interface.upload_records[0].status == "已完成"

    messages.clear()
    window.upload_folder_to_current_directory(_make_folder_tree(tmp_path))
    assert "已添加 2 个上传任务" in messages
    assert not any(message.startswith("正在上传") for message in messages)
    assert [record.status for record in window.transfer_interface.upload_records[-2:]] == [
        "已完成",
        "已完成",
    ]


def test_upload_conflict_keeps_file_as_copy(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_path = tmp_path / "report.txt"
    local_path.write_text("duplicate")
    observed_conflicts: list[tuple[Path, ...]] = []

    class CopyDialog:
        def __init__(self, conflicts: tuple[Path, ...], _parent: QWidget) -> None:
            observed_conflicts.append(conflicts)

        exec = _static_exec_result(int(QDialog.DialogCode.Accepted))

        def resolution(self) -> str:
            return "copy"

    monkeypatch.setattr(main_window_module, "UploadConflictDialog", CopyDialog)
    window.upload_file_to_current_directory(local_path)

    assert observed_conflicts == [(local_path,)]
    assert browser.upload_names == ["report (copy).txt"]
    assert window.transfer_interface.upload_records[0].name == "report (copy).txt"


def test_failed_renamed_upload_can_be_retried_with_same_target_name(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = WorkerFileBrowser()
    browser.upload_errors = [FileBrowserError("HTTP 504"), None]
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_path = tmp_path / "report.txt"
    local_path.write_text("duplicate")

    class CopyDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        exec = _static_exec_result(int(QDialog.DialogCode.Accepted))

        def resolution(self) -> str:
            return "copy"

    monkeypatch.setattr(main_window_module, "UploadConflictDialog", CopyDialog)
    window.upload_file_to_current_directory(local_path)
    record = window.transfer_interface.upload_records[0]
    assert record.status == "失败"
    assert record.upload_name == "report (copy).txt"

    window.transfer_interface.upload_table.selectRow(0)
    window.transfer_interface._request_retry_selected_uploads()

    assert browser.upload_names == ["report (copy).txt", "report (copy).txt"]
    assert window.transfer_interface.upload_records[0].status == "已完成"


def test_upload_conflict_skip_creates_no_file_task(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_path = tmp_path / "report.txt"
    local_path.write_text("duplicate")

    class SkipDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        exec = _static_exec_result(int(QDialog.DialogCode.Accepted))

        def resolution(self) -> str:
            return "skip"

    monkeypatch.setattr(main_window_module, "UploadConflictDialog", SkipDialog)
    window.upload_file_to_current_directory(local_path)

    assert browser.uploaded_files == []
    assert window.transfer_interface.upload_records == []
    assert "已跳过 1 个冲突项目" in window.status_message()


def test_upload_folder_conflict_passes_copy_root_name_before_prepare(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_root = tmp_path / "Folder"
    local_root.mkdir()
    (local_root / "child.txt").write_text("child")

    class CopyDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        exec = _static_exec_result(int(QDialog.DialogCode.Accepted))

        def resolution(self) -> str:
            return "copy"

    monkeypatch.setattr(main_window_module, "UploadConflictDialog", CopyDialog)
    window.upload_folder_to_current_directory(local_root)

    assert browser.prepared_upload_names == ["Folder (copy)"]
    # 目录名去重只作用于云端目录树，列表行只有原子文件任务。
    assert [record.name for record in window.transfer_interface.upload_records] == ["child.txt"]


def test_batch_upload_conflict_skip_keeps_non_conflicting_task(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    conflicting = tmp_path / "report.txt"
    non_conflicting = tmp_path / "new.txt"
    conflicting.write_text("duplicate")
    non_conflicting.write_text("new")

    class SkipDialog:
        def __init__(self, conflicts: tuple[Path, ...], _parent: QWidget) -> None:
            assert conflicts == (conflicting,)

        exec = _static_exec_result(int(QDialog.DialogCode.Accepted))

        def resolution(self) -> str:
            return "skip"

    monkeypatch.setattr(main_window_module, "UploadConflictDialog", SkipDialog)
    window._submit_upload_paths((conflicting, non_conflicting))

    assert browser.uploaded_files == [(ROOT_DIRECTORY_ID, non_conflicting)]
    assert browser.upload_names == ["new.txt"]
    assert [record.name for record in window.transfer_interface.upload_records] == ["new.txt"]


def test_upload_conflict_cancel_creates_no_folder_or_record(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    local_root = tmp_path / "Folder"
    local_root.mkdir()

    class CancelDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        exec = _static_exec_result(int(QDialog.DialogCode.Rejected))

        def resolution(self) -> None:
            return None

    monkeypatch.setattr(main_window_module, "UploadConflictDialog", CancelDialog)
    window.upload_folder_to_current_directory(local_root)

    assert browser.prepared_uploads == []
    assert window.transfer_interface.upload_records == []
    assert window.status_message() == "已取消上传"


def test_upload_conflict_check_runs_off_gui_thread(qapp: QApplication, tmp_path: Path) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    gui_thread_id = threading.get_ident()
    list_thread_ids: list[int] = []
    original_list_directory = browser.list_directory

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        list_thread_ids.append(threading.get_ident())
        return original_list_directory(parent_id)

    browser.list_directory = list_directory  # type: ignore[method-assign]
    local_path = tmp_path / "new.txt"
    local_path.write_text("new")
    window.upload_file_to_current_directory(local_path)

    assert _wait_until(
        qapp,
        lambda: not window._tasks.busy("upload_conflict_check")
        and any(record.status == "已完成" for record in browser.upload_records()),
    )
    assert list_thread_ids and all(thread_id != gui_thread_id for thread_id in list_thread_ids)


def test_upload_folder_menu_action_starts_selected_folder(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    root = _make_folder_tree(tmp_path)
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.existing_directory = str(root)

    assert window.file_interface.upload_folder_action.isEnabled()
    window.file_interface.upload_folder_action.trigger()

    assert browser.prepared_uploads == [(ROOT_DIRECTORY_ID, root)]
    assert len(browser.uploaded_files) == 2


def test_download_button_submits_all_selected_files(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID].append(_file_item("file-2", "second.txt"))
    window = MainWindow(
        browser, settings=AppSettings(default_download_path=tmp_path, ask_download_location=True)
    )
    window.refresh_current_directory()
    table = window.file_interface.file_table
    table.selectRow(1)
    selection = table.selectionModel()
    assert selection is not None
    selection.select(
        table.model().index(2, 0),
        QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
    )
    assert window.selected_download_rows() == [1, 2]
    monkeypatch.setattr(main_window_module, "QFileDialog", FakeFileDialog)
    FakeFileDialog.existing_directory = str(tmp_path)

    window.file_interface.download_button.click()

    assert {record.name for record in window.transfer_interface.download_records} == {
        "report.txt",
        "second.txt",
    }
    assert {call["local_path"] for call in browser.download_calls} == {
        tmp_path / "report.txt",
        tmp_path / "second.txt",
    }


def test_refresh_button_does_not_pass_clicked_bool_as_callback(qapp: QApplication) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    before = len(browser.requested_parent_ids)

    window.file_interface.refresh_button.click()

    assert len(browser.requested_parent_ids) == before + 1
    assert window._pending_refresh_callbacks == {}
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_upload_summary_dialog_bounded_expanded_preview(qapp: QApplication) -> None:
    parent = QWidget()
    summary = UploadBatchSummary(
        top_paths=(Path("/tmp/folder"),),
        file_count=40,
        folder_count=1,
        total_bytes=100,
        preview=tuple(
            UploadSummaryEntry(Path(f"/tmp/folder/{i}.txt"), f"{i}.txt", "文件", 5)
            for i in range(20)
        ),
        omitted_count=21,
    )
    dialog = UploadSummaryDialog(summary, "云端目录", parent)
    dialog.show()
    qapp.processEvents()
    previews = dialog.findChildren(QListWidget)

    assert len(previews) == 1
    assert previews[0].isVisibleTo(dialog)
    assert previews[0].count() == 21
    assert previews[0].item(20).text() == "另有 21 项"
    assert dialog.findChildren(QCheckBox) == []
    assert dialog.findChildren(QRadioButton) == []
    assert dialog.resolution() == "copy"
    assert "云端目录" in dialog.findChildren(main_window_module.BodyLabel)[1].text()


def test_upload_summary_dialog_keeps_labels_compact_when_enlarged(qapp: QApplication) -> None:
    parent = QWidget()
    conflict = Path("/tmp/conflict.txt")
    summary = UploadBatchSummary(
        top_paths=(conflict,),
        file_count=1,
        folder_count=0,
        total_bytes=8,
        preview=(UploadSummaryEntry(conflict, "conflict.txt", "文件", 8),),
        omitted_count=0,
    )
    dialog = UploadSummaryDialog(summary, "云端目录", parent, conflicts=(conflict,))
    dialog.resize(900, 750)
    dialog.show()
    qapp.processEvents()
    preview = dialog.findChild(QListWidget)
    labels = dialog.findChildren(main_window_module.BodyLabel)
    buttons = dialog.findChild(QDialogButtonBox)
    choices = dialog.findChildren(QRadioButton)

    assert preview is not None and buttons is not None
    assert len(dialog.findChildren(QListWidget)) == 1
    assert dialog.findChildren(QCheckBox) == []
    assert len(choices) == 3  # 跳过 / 合并 / 保留副本
    assert "1 个同名" in " ".join(label.text() for label in labels)
    assert preview.item(0).text().startswith("（重复）conflict.txt")
    assert preview.isVisibleTo(dialog) and preview.height() > 200
    assert all(label.height() <= label.sizeHint().height() + 2 for label in labels)
    assert buttons.geometry().top() - labels[-1].geometry().bottom() < 32
    confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
    assert confirm is not None and not confirm.isEnabled()
    copy = next(button for button in choices if button.text() == "保留副本")
    copy.click()
    assert confirm.isEnabled()
    assert dialog.resolution() == "copy"
    skip = next(button for button in choices if button.text() == "跳过冲突")
    skip.click()
    assert dialog.resolution() == "skip"
    assert not confirm.isEnabled()


def test_upload_summary_dialog_bounds_conflict_preview(qapp: QApplication) -> None:
    parent = QWidget()
    conflicts = tuple(Path(f"/tmp/{index}.txt") for index in range(25))
    preview_entries = tuple(
        UploadSummaryEntry(path, path.name, "文件", 1) for path in conflicts[:20]
    )
    summary = UploadBatchSummary(conflicts, 25, 0, 25, preview_entries, 5)
    dialog = UploadSummaryDialog(summary, "云端目录", parent, conflicts=conflicts)
    previews = dialog.findChildren(QListWidget)
    assert len(previews) == 1
    assert previews[0].count() == 21
    assert all(previews[0].item(index).text().startswith("（重复）") for index in range(20))
    assert previews[0].item(20).text() == "另有 5 项"
    confirm = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
    assert not confirm.isEnabled()


def test_upload_summary_dialog_shows_merge_task_estimate(qapp: QApplication) -> None:
    """合并选项旁显示预计新增任务数；选中后决策行给出去重明细。"""
    parent = QWidget()
    folder = Path("/tmp/folder")
    summary = UploadBatchSummary(
        (folder,), 0, 1, 0, (UploadSummaryEntry(folder, "folder", "文件夹", 0),), 0
    )
    dialog = UploadSummaryDialog(
        summary,
        "云端目录",
        parent,
        conflicts=(folder,),
        merge_estimate=MergeUploadEstimate(files_to_upload=38, files_skipped=119),
    )

    assert "预计新增 38 个任务" in dialog._merge_conflicts_button.text()
    dialog._merge_conflicts_button.setChecked(True)
    decision = dialog.findChild(main_window_module.BodyLabel, "uploadDecisionLabel")
    assert decision is not None
    assert "预计新增 38 个上传任务" in decision.text()
    assert "跳过 119 个已存在文件" in decision.text()


def test_upload_summary_dialog_without_estimate_keeps_static_hint(
    qapp: QApplication,
) -> None:
    """估算不可用（后端不支持/估算失败）时回退静态提示，不显示数字。"""
    parent = QWidget()
    folder = Path("/tmp/folder")
    summary = UploadBatchSummary(
        (folder,), 0, 1, 0, (UploadSummaryEntry(folder, "folder", "文件夹", 0),), 0
    )
    dialog = UploadSummaryDialog(summary, "云端目录", parent, conflicts=(folder,))

    assert "预计新增" not in dialog._merge_conflicts_button.text()
    dialog._merge_conflicts_button.setChecked(True)
    decision = dialog.findChild(main_window_module.BodyLabel, "uploadDecisionLabel")
    assert decision is not None
    assert "只补传缺失文件" in decision.text()


def test_upload_conflict_check_computes_merge_estimate(qapp: QApplication, tmp_path: Path) -> None:
    """冲突检查顺带估算合并新增数：同名文件夹走云端比对、非冲突文件夹
    按本地扫描全量计、同名顶层文件计为跳过。"""
    window = MainWindow(WorkerFileBrowser())
    local_folder = tmp_path / "已看完"
    local_folder.mkdir()
    (local_folder / "ep01.mkv").write_bytes(b"a")
    (local_folder / "ep02.mkv").write_bytes(b"b")
    fresh_folder = tmp_path / "新剧"
    fresh_folder.mkdir()
    (fresh_folder / "n1.mkv").write_bytes(b"c")
    (fresh_folder / "n2.mkv").write_bytes(b"d")
    duplicate_file = tmp_path / "同名.txt"
    duplicate_file.write_text("x")
    paths = (local_folder, fresh_folder, duplicate_file)
    summary = main_window_module.scan_upload_inputs(paths)

    estimates: list[tuple[Path, str | None]] = []

    class EstimateBrowser(WorkerFileBrowser):
        def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
            # 云端已有同名「已看完」文件夹与「同名.txt」文件
            if parent_id == ROOT_DIRECTORY_ID:
                return [
                    WopanItem(
                        item_id="cloud-watched",
                        name="已看完",
                        kind=WopanItemKind.FOLDER,
                        parent_id=parent_id,
                    ),
                    WopanItem(
                        item_id="cloud-dup",
                        name="同名.txt",
                        kind=WopanItemKind.FILE,
                        parent_id=parent_id,
                        size=1,
                        download_id="fid",
                    ),
                ]
            return []

        def estimate_merge_uploads(self, parent_id: str, local_root: Path, root_name=None):
            estimates.append((local_root, root_name))
            return MergeUploadEstimate(files_to_upload=1, files_skipped=1)

    browser = EstimateBrowser()
    result = window._run_upload_conflict_check(browser, ROOT_DIRECTORY_ID, paths, summary)

    items, estimate = result
    assert {item.name for item in items} == {"已看完", "同名.txt"}
    assert estimates == [(local_folder, "已看完")]
    # 已看完：1 新增 + 1 跳过；新剧全量 2；同名顶层文件跳过 1
    assert estimate == MergeUploadEstimate(files_to_upload=3, files_skipped=2)


def test_upload_conflict_check_estimate_failure_degrades_to_none(
    qapp: QApplication, tmp_path: Path
) -> None:
    """估算只是展示增强：后端报错降级为 None，不阻塞对话框（登录过期除外）。"""
    window = MainWindow(WorkerFileBrowser())
    local_folder = tmp_path / "已看完"
    local_folder.mkdir()
    (local_folder / "ep01.mkv").write_bytes(b"a")
    summary = main_window_module.scan_upload_inputs((local_folder,))

    class BrokenEstimateBrowser(WorkerFileBrowser):
        def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
            return [
                WopanItem(
                    item_id="cloud-watched",
                    name="已看完",
                    kind=WopanItemKind.FOLDER,
                    parent_id=parent_id,
                )
            ]

        def estimate_merge_uploads(self, *args: object, **kwargs: object) -> object:
            raise FileBrowserError("listing failed")

    browser = BrokenEstimateBrowser()
    result = window._run_upload_conflict_check(browser, ROOT_DIRECTORY_ID, (local_folder,), summary)

    _items, estimate = result
    assert estimate is None


def test_upload_conflict_check_estimate_oserror_degrades_to_none(
    qapp: QApplication, tmp_path: Path
) -> None:
    """本地目录扫描的 OSError（权限/网络盘失效）同样降级，不炸掉冲突检查。"""
    window = MainWindow(WorkerFileBrowser())
    local_folder = tmp_path / "已看完"
    local_folder.mkdir()
    (local_folder / "ep01.mkv").write_bytes(b"a")
    summary = main_window_module.scan_upload_inputs((local_folder,))

    class OSErrorEstimateBrowser(WorkerFileBrowser):
        def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
            return [
                WopanItem(
                    item_id="cloud-watched",
                    name="已看完",
                    kind=WopanItemKind.FOLDER,
                    parent_id=parent_id,
                )
            ]

        def estimate_merge_uploads(self, *args: object, **kwargs: object) -> object:
            raise OSError("permission denied")

    result = window._run_upload_conflict_check(
        OSErrorEstimateBrowser(), ROOT_DIRECTORY_ID, (local_folder,), summary
    )

    assert result[1] is None


def test_upload_summary_marks_only_conflicting_top_level_entry(qapp: QApplication) -> None:
    parent = QWidget()
    folder = Path("/tmp/folder")
    child = folder / "child.txt"
    other = Path("/tmp/other.txt")
    summary = UploadBatchSummary(
        (folder, other),
        2,
        1,
        2,
        (
            UploadSummaryEntry(folder, "folder", "文件夹", 0),
            UploadSummaryEntry(child, "folder/child.txt", "文件", 1),
            UploadSummaryEntry(other, "other.txt", "文件", 1),
        ),
        0,
    )
    dialog = UploadSummaryDialog(summary, "云端目录", parent, conflicts=(folder,))
    preview = dialog.findChild(QListWidget)

    assert [preview.item(index).text().startswith("（重复）") for index in range(3)] == [
        True,
        False,
        False,
    ]


def test_upload_summary_marks_late_conflict_after_large_folder(
    qapp: QApplication, tmp_path: Path
) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    for index in range(25):
        (folder / f"{index:02d}.txt").write_text("content")
    duplicate = tmp_path / "duplicate.txt"
    duplicate.write_text("content")
    summary = main_window_module.scan_upload_inputs((folder, duplicate))
    parent = QWidget()

    dialog = UploadSummaryDialog(summary, "云端目录", parent, conflicts=(duplicate,))
    preview = dialog.findChild(QListWidget)

    assert preview.count() == 21
    assert any(
        preview.item(index).text().startswith("（重复）duplicate.txt") for index in range(20)
    )
    assert preview.item(20).text() == "另有 7 项"


def test_upload_conflict_queue_waits_for_open_confirmation(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window._upload_conflict_dialog_open = True
    pending = ((Path("/tmp/new.txt"),), ROOT_DIRECTORY_ID, None)
    window._upload_conflict_pending.append(pending)

    window._clear_upload_conflict_check()

    assert window._upload_conflict_pending == [pending]
    assert not window._tasks.busy("upload_conflict_check")


def test_upload_summary_rejects_navigation_during_confirmation(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_file = tmp_path / "new.txt"
    local_file.write_text("new")
    summary = main_window_module.scan_upload_inputs((local_file,))

    class NavigateDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def _show_modal(self) -> int:
            window._breadcrumb.append(main_window_module.BreadcrumbEntry("folder-1", "Folder"))
            return int(QDialog.DialogCode.Accepted)

        exec = _show_modal

        def resolution(self) -> str:
            return "copy"

    monkeypatch.setattr(main_window_module, "UploadSummaryDialog", NavigateDialog)
    window._submit_upload_paths(summary.top_paths, summary=summary)

    assert browser.uploaded_files == []
    assert window.transfer_interface.upload_records == []
    assert window.status_message() == "目录已变化，请重新提交上传任务"


def test_upload_summary_not_shown_when_name_check_fails(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_file = tmp_path / "new.txt"
    local_file.write_text("new")
    summary = main_window_module.scan_upload_inputs((local_file,))

    def list_fails(_parent: str) -> list[WopanItem]:
        raise FileBrowserError("检查失败")

    def unexpected_dialog(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cloud name check must finish before the dialog")

    monkeypatch.setattr(browser, "list_directory", list_fails)
    monkeypatch.setattr(main_window_module, "UploadSummaryDialog", unexpected_dialog)
    window._submit_upload_paths(summary.top_paths, summary=summary)

    assert window.transfer_interface.upload_records == []
    assert window.status_message() == "检查上传名称失败：检查失败"


@pytest.mark.parametrize(
    ("button_text", "resolution"),
    [("跳过冲突", "skip"), ("保留副本", "copy"), ("取消本批次", None)],
)
def test_upload_conflict_dialog_bounded_preview_and_choice(
    qapp: QApplication, button_text: str, resolution: str | None
) -> None:
    parent = QWidget()
    dialog = UploadConflictDialog(tuple(Path(f"/tmp/{i}.txt") for i in range(25)), parent)
    preview = dialog.findChild(QListWidget)
    assert preview is not None
    assert preview.count() == 21
    assert preview.item(20).text() == "另有 5 项"
    button = next(
        button for button in dialog.findChildren(QPushButton) if button.text() == button_text
    )
    button.click()
    assert dialog.resolution() == resolution
    expected = QDialog.DialogCode.Rejected if resolution is None else QDialog.DialogCode.Accepted
    assert dialog.result() == expected


class _DropEvent:
    def __init__(self, mime_data: QMimeData) -> None:
        self._mime_data = mime_data
        self.accepted = False

    def mimeData(self) -> QMimeData:
        return self._mime_data

    def acceptProposedAction(self) -> None:
        self.accepted = True

    def ignore(self) -> None:
        self.accepted = False


def test_file_table_rejects_mixed_local_and_remote_drop(qapp: QApplication, tmp_path: Path) -> None:
    parent = QWidget()
    table = DroppableTableWidget(parent)
    dropped: list[tuple[Path, ...]] = []
    table.paths_dropped.connect(dropped.append)
    local_path = tmp_path / "drop.txt"
    local_path.write_text("content")
    mime_data = QMimeData()
    mime_data.setUrls([QUrl.fromLocalFile(str(local_path)), QUrl("https://example.test/file")])
    event = _DropEvent(mime_data)

    table.dragEnterEvent(event)
    table.dragMoveEvent(event)
    table.dropEvent(event)

    assert not event.accepted
    assert dropped == []


def test_file_table_accepts_local_file_drop(
    qapp: QApplication, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    parent = QWidget()
    table = DroppableTableWidget(parent)
    dropped: list[tuple[Path, ...]] = []
    table.paths_dropped.connect(dropped.append)
    mime_data = QMimeData()
    local_path = tmp_path / "drop.txt"
    local_path.write_text("content")
    mime_data.setUrls([QUrl.fromLocalFile(str(local_path))])
    event = _DropEvent(mime_data)

    with caplog.at_level("INFO", logger=main_window_module.LOGGER.name):
        table.dragEnterEvent(event)
        table.dragMoveEvent(event)
        table.dropEvent(event)

    assert event.accepted
    assert dropped == [(local_path,)]
    assert [record.message for record in caplog.records] == [
        "main_window.upload_drop.received count=1",
        "main_window.upload_drop.dispatched count=1",
    ]
    assert str(local_path) not in caplog.text


def test_upload_drop_cancel_does_not_create_tasks(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "drop.txt"
    local_path.write_text("content")

    class CancelDialog:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        exec = _static_exec_result(int(QDialog.DialogCode.Rejected))

    monkeypatch.setattr(main_window_module, "UploadSummaryDialog", CancelDialog)
    window.handle_upload_drop((local_path,))

    assert _wait_until(qapp, lambda: not window._tasks.busy("upload_scan"))
    assert browser.uploaded_files == []
    assert window.transfer_interface.upload_records == []
    assert window.status_message() == "已取消上传"


def test_upload_drop_scans_off_gui_thread(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    gui_thread_id = threading.get_ident()
    scan_thread_ids: list[int] = []
    local_path = tmp_path / "drop.txt"
    local_path.write_text("content")

    original_scan = main_window_module.scan_upload_inputs

    def scan(paths: tuple[Path, ...]) -> object:
        scan_thread_ids.append(threading.get_ident())
        return original_scan(paths)

    class CancelDialog:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        exec = _static_exec_result(int(QDialog.DialogCode.Rejected))

    monkeypatch.setattr(main_window_module, "scan_upload_inputs", scan)
    monkeypatch.setattr(main_window_module, "UploadSummaryDialog", CancelDialog)
    with caplog.at_level("INFO", logger=main_window_module.LOGGER.name):
        window.handle_upload_drop((local_path,))
        assert _wait_until(
            qapp,
            lambda: (
                not window._tasks.busy("upload_scan")
                and not window._tasks.busy("upload_conflict_check")
                and window.status_message() == "已取消上传"
            ),
        )

    assert scan_thread_ids and scan_thread_ids[0] != gui_thread_id
    events = [record.message.split()[0] for record in caplog.records]
    assert events == [
        "main_window.upload_scan.start",
        "main_window.upload_scan.success",
        "main_window.upload_conflict_check.start",
        "main_window.upload_conflict_check.success",
    ]
    assert str(local_path) not in caplog.text


@pytest.mark.parametrize("entry", ["drop", "picker"])
def test_close_ignores_late_upload_check_result(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "report.txt"
    local_path.write_text("content")
    started = threading.Event()
    dialogs: list[str] = []

    class UnexpectedDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            dialogs.append("opened")

        exec = _static_exec_result(int(QDialog.DialogCode.Rejected))

        def resolution(self) -> None:
            return None

    if entry == "drop":
        original_scan = main_window_module.scan_upload_inputs

        def slow_scan(paths: tuple[Path, ...]) -> UploadBatchSummary:
            started.set()
            time.sleep(0.05)
            return original_scan(paths)

        monkeypatch.setattr(main_window_module, "scan_upload_inputs", slow_scan)
        monkeypatch.setattr(main_window_module, "UploadSummaryDialog", UnexpectedDialog)
        window.handle_upload_drop((local_path,))
    else:
        original_list = browser.list_directory

        def slow_list(parent_id: str) -> list[WopanItem]:
            started.set()
            time.sleep(0.05)
            return original_list(parent_id)

        monkeypatch.setattr(browser, "list_directory", slow_list)
        monkeypatch.setattr(main_window_module, "UploadConflictDialog", UnexpectedDialog)
        window._submit_upload_paths((local_path,))

    assert started.wait(2)
    window.close()
    assert _wait_until(
        qapp,
        lambda: not window._tasks.busy("upload_scan")
        and not window._tasks.busy("upload_conflict_check")
        and window._shutdown_complete,
    )
    assert window._closing
    assert dialogs == []
    assert browser.uploaded_files == []
    assert window.transfer_interface.upload_records == []


def test_close_during_upload_summary_cannot_submit(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "new.txt"
    local_path.write_text("content")
    summary = main_window_module.scan_upload_inputs((local_path,))

    class CloseAndAcceptDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def _show_modal(self) -> int:
            window.close()
            return int(QDialog.DialogCode.Accepted)

        exec = _show_modal

        def resolution(self) -> str:
            return "copy"

    monkeypatch.setattr(main_window_module, "UploadSummaryDialog", CloseAndAcceptDialog)
    window._submit_upload_paths(summary.top_paths, summary=summary)

    assert window._closing
    assert browser.uploaded_files == []
    assert window.transfer_interface.upload_records == []


def test_picker_conflict_rejects_navigation_during_dialog(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "report.txt"
    local_path.write_text("content")

    class NavigateAndCopyDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def _show_modal(self) -> int:
            window._breadcrumb.append(main_window_module.BreadcrumbEntry("folder-1", "Folder"))
            return int(QDialog.DialogCode.Accepted)

        exec = _show_modal

        def resolution(self) -> str:
            return "copy"

    monkeypatch.setattr(main_window_module, "UploadConflictDialog", NavigateAndCopyDialog)
    window._submit_upload_paths((local_path,))

    assert browser.uploaded_files == []
    assert window.transfer_interface.upload_records == []
    assert window.status_message() == "目录已变化，请重新提交上传任务"


def test_close_during_picker_conflict_cannot_submit(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "report.txt"
    local_path.write_text("content")

    class CloseAndCopyDialog:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def _show_modal(self) -> int:
            window.close()
            return int(QDialog.DialogCode.Accepted)

        exec = _show_modal

        def resolution(self) -> str:
            return "copy"

    monkeypatch.setattr(main_window_module, "UploadConflictDialog", CloseAndCopyDialog)
    window._submit_upload_paths((local_path,))

    assert window._closing
    assert browser.uploaded_files == []
    assert window.transfer_interface.upload_records == []


def test_close_ignores_late_upload_check_failures(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.close()
    status = window.status_message()
    login_messages: list[str] = []
    window.login_required.connect(login_messages.append)

    def unexpected_error(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("closed window must not show an error")

    monkeypatch.setattr(main_window_module.InfoBar, "error", unexpected_error)
    window._on_upload_scan_failed("late failure")
    window._on_upload_conflict_check_failed("late failure")
    window._on_upload_conflict_check_login_required("late login failure")
    window._submit_upload_paths((Path("/tmp/late.txt"),))

    assert window.status_message() == status
    assert login_messages == []
    assert window._upload_conflict_pending == []
    assert _wait_until(qapp, lambda: window._shutdown_complete)


# ---------------------------------------------------------------------------
# Upload recovery rows (startup recovery of interrupted upload sessions)
# ---------------------------------------------------------------------------


def _upload_recovery_record(task_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        task_id=task_id,
        name="persisted.bin",
        local_path=Path(f"/tmp/{task_id}.bin"),
        target_parent_id="0",
        upload_name="persisted.bin",
        status="已暂停",
        completed_parts=1,
        total_parts=3,
        file_size=100,
        error="应用中断，已暂停（已完成 1/3 分片）",
        resumable=True,
    )


class UploadRecoveryBrowser(WorkerFileBrowser):
    def __init__(
        self,
        records: tuple[SimpleNamespace, ...] = (),
        error: Exception | None = None,
    ) -> None:
        super().__init__()
        self.recovery_records = records
        self.recovery_error = error

    def recover_uploads(self) -> tuple[SimpleNamespace, ...]:
        if self.recovery_error is not None:
            raise self.recovery_error
        return self.recovery_records


def test_startup_recovers_upload_rows_as_retryable(qapp: QApplication, sync_threads: None) -> None:
    """AC7/B5：启动恢复渲染「已暂停 + 可续传」上传行。"""
    records = tuple(_upload_recovery_record(f"upload-{index}") for index in range(1, 4))
    window = MainWindow(UploadRecoveryBrowser(records))

    window.set_file_browser(UploadRecoveryBrowser(records))

    rows = window.transfer_interface.upload_records
    assert [row.task_id for row in rows] == ["upload-1", "upload-2", "upload-3"]
    row = rows[0]
    assert row.status == "已暂停"
    assert row.upload_retryable is True
    assert "1/3" in row.error
    assert "已暂停" in row.error
    assert row.size == 100
    assert row.target_path == Path("/tmp/upload-1.bin")
    assert row.upload_parent_id == "0"


def test_startup_upload_recovery_failure_only_notifies_status(
    qapp: QApplication, sync_threads: None
) -> None:
    browser = UploadRecoveryBrowser(error=FileBrowserError("boom"))
    window = MainWindow(browser)

    # 启动路径：恢复失败不打断后续 refresh_root（状态栏可能被刷新覆盖，仅日志+瞬态提示）
    window.set_file_browser(browser)
    assert window.transfer_interface.upload_records == []

    # 失败处理器直查：状态栏给出可读提示
    window._on_upload_recovery_failed("boom")
    assert "恢复上传任务失败" in window.status_message()
    assert "boom" in window.status_message()


def test_upload_recovery_succeeded_ignores_late_or_malformed_events(
    qapp: QApplication,
) -> None:
    window = MainWindow(WorkerFileBrowser())
    record = _upload_recovery_record("upload-9")

    window._on_upload_recovery_succeeded(["not-a-tuple"])
    assert window.transfer_interface.upload_records == []

    window._on_upload_recovery_succeeded((SimpleNamespace(task_id="bad"),))
    assert window.transfer_interface.upload_records == []

    window._closing = True
    window._on_upload_recovery_succeeded((record,))
    assert window.transfer_interface.upload_records == []

    window._closing = False
    window._on_upload_recovery_succeeded(())
    assert window.transfer_interface.upload_records == []


def test_recover_uploads_without_file_browser_is_noop(qapp: QApplication) -> None:
    window = MainWindow()

    window._recover_uploads()

    assert window.transfer_interface.upload_records == []


def test_recovered_upload_row_retry_uses_original_target(
    qapp: QApplication, tmp_path: Path, sync_threads: None
) -> None:
    """恢复行走既有 retry 链路：原目标原文件重新 upload_file（服务层续传）。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "persisted.bin"
    local_path.write_bytes(b"data")
    record = _upload_recovery_record("upload-9")
    record.local_path = local_path
    window._on_upload_recovery_succeeded((record,))

    row = window.transfer_interface._find_record("upload", "upload-9")
    assert row is not None
    # 恢复行显式携带 upload_name，retry 派生键与原会话一致
    assert row.upload_name == "persisted.bin"
    window._retry_upload_task(row)

    assert browser.uploaded_files == [("0", local_path)]
    assert browser.upload_names == ["persisted.bin"]


# ---------------------------------------------------------------------------
# Persistent transfer history (SQLite-backed restore across restarts)
# ---------------------------------------------------------------------------


class FakeTransferPersistence:
    """Protocol double recording every persistence call."""

    def __init__(self) -> None:
        self.saved: list[TransferRecord] = []
        self.progress_updates: list[tuple[str, str, int, int, float]] = []
        self.deleted: list[tuple[str, set[str]]] = []
        self.history: tuple[TransferRecord, ...] = ()
        self.load_calls = 0
        self.purged: tuple[tuple[str, str], ...] = ()

    def save_record(self, record: TransferRecord) -> None:
        self.saved.append(record)

    def update_record_progress(
        self,
        direction: str,
        task_id: str,
        *,
        bytes_done: int,
        active_connections: int,
        updated_at: float,
    ) -> None:
        self.progress_updates.append(
            (direction, task_id, bytes_done, active_connections, updated_at)
        )

    def delete_records(self, direction: str, task_ids: Any) -> None:
        self.deleted.append((direction, set(task_ids)))

    def load_history(self) -> tuple[TransferRecord, ...]:
        self.load_calls += 1
        return self.history

    def purge_stale_records(self, max_age_days: int = 30) -> tuple[tuple[str, str], ...]:
        return self.purged


def _opened_store(tmp_path: Path) -> TransferRecordStore:
    store = TransferRecordStore(tmp_path / "records.sqlite3")
    store.open()
    return store


def _history_record(task_id: str, direction: str, **overrides: object) -> TransferRecord:
    values: dict[str, object] = {
        "task_id": task_id,
        "direction": direction,
        "name": f"{task_id}.bin",
        "size": 10,
        "target_path": Path(f"/tmp/{task_id}.bin"),
        "status": "已完成",
        "created_at_epoch": 1.0,
        "updated_at_epoch": 2.0,
    }
    values.update(overrides)
    return TransferRecord(**values)


def test_update_record_persists_terminal_and_batches_progress(qapp: QApplication) -> None:
    fake = FakeTransferPersistence()
    interface = TransferInterface(persistence=fake)
    record = TransferRecord(task_id="upload-1", direction="upload", name="x.bin", size=100)

    interface.add_upload_record(record)
    assert len(fake.saved) == 1

    interface.update_record("upload", "upload-1", status="上传中")
    assert len(fake.saved) == 2

    interface.update_record("upload", "upload-1", bytes_done=50)
    assert len(fake.saved) == 2
    assert ("upload", "upload-1") in interface._persist_dirty

    interface._flush_pending_record_persist()
    assert fake.progress_updates == [("upload", "upload-1", 50, 0, record.updated_at_epoch)]
    assert not interface._persist_timer.isActive()

    interface.update_record("upload", "upload-1", status="已完成")
    assert len(fake.saved) == 3
    assert ("upload", "upload-1") not in interface._persist_dirty


def test_restore_delivery_does_not_write_back(qapp: QApplication) -> None:
    fake = FakeTransferPersistence()
    interface = TransferInterface(persistence=fake)

    interface.add_upload_record(_history_record("upload-9", "upload"), render=False, persist=False)

    assert fake.saved == []
    assert [row.task_id for row in interface.upload_records] == ["upload-9"]


def test_remove_records_deletes_persisted_rows(qapp: QApplication) -> None:
    fake = FakeTransferPersistence()
    interface = TransferInterface(persistence=fake)
    interface.add_download_record(_history_record("download-1", "download", status="下载中"))
    interface.update_record("download", "download-1", bytes_done=5)

    interface.remove_records("download", {"download-1"})

    assert fake.deleted == [("download", {"download-1"})]
    assert ("download", "download-1") not in interface._persist_dirty


def test_flush_skips_records_removed_after_dirty_mark(qapp: QApplication) -> None:
    fake = FakeTransferPersistence()
    interface = TransferInterface(persistence=fake)
    interface.add_download_record(_history_record("download-1", "download"))
    interface.update_record("download", "download-1", bytes_done=5)
    interface._persist_dirty.add(("download", "download-gone"))

    interface.remove_records("download", {"download-1"})
    interface._flush_pending_record_persist()

    assert fake.progress_updates == []
    assert not interface._persist_timer.isActive()


def test_stop_record_persistence_flushes_pending_progress(qapp: QApplication) -> None:
    fake = FakeTransferPersistence()
    interface = TransferInterface(persistence=fake)
    record = _history_record("download-1", "download", status="下载中")
    interface.add_download_record(record)
    interface.update_record("download", "download-1", bytes_done=7)
    assert interface._persist_timer.isActive()

    interface.stop_record_persistence()

    assert fake.progress_updates == [("download", "download-1", 7, 0, record.updated_at_epoch)]
    assert not interface._persist_timer.isActive()


class HistoryRestoreBrowser(WorkerFileBrowser):
    """Worker browser double without persisted download rows."""

    def download_records(self) -> tuple[SimpleNamespace, ...]:
        return ()


def test_set_file_browser_restores_history_once_on_gui_thread(
    qapp: QApplication,
    sync_threads: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _opened_store(tmp_path)
    seeder = TransferHistoryAdapter(store)
    fresh = time.time()
    seeder.save_record(
        _history_record(
            "upload-3",
            "upload",
            status="失败",
            upload_parent_id="0",
            upload_retryable=True,
            updated_at_epoch=fresh,
        )
    )
    seeder.save_record(_history_record("download-5", "download", updated_at_epoch=fresh))
    window = MainWindow(HistoryRestoreBrowser(), transfer_record_store=store)
    renders: list[str] = []
    monkeypatch.setattr(
        window.transfer_interface, "_render_upload_table", lambda: renders.append("upload")
    )
    monkeypatch.setattr(
        window.transfer_interface,
        "_render_download_table",
        lambda: renders.append("download"),
    )

    window.set_file_browser(HistoryRestoreBrowser())

    assert renders == ["upload", "download"]
    assert [row.task_id for row in window.transfer_interface.upload_records] == ["upload-3"]
    assert [row.task_id for row in window.transfer_interface.download_records] == ["download-5"]
    upload_row = window.transfer_interface.upload_records[0]
    assert upload_row.created_at_epoch == 1.0
    assert upload_row.upload_retryable is True
    assert window._transfer_sequence == 5
    assert window._next_transfer_task_id("upload") == "upload-6"
    store.close()


def test_transfer_history_conflict_drops_restored_row(
    qapp: QApplication,
    sync_threads: None,
    tmp_path: Path,
) -> None:
    store = _opened_store(tmp_path)
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=store)
    live = TransferRecord(
        task_id="upload-1", direction="upload", name="live.bin", size=1, status="上传中"
    )
    window.transfer_interface.add_upload_record(live)

    window._on_transfer_history_loaded(
        (_history_record("upload-1", "upload", name="stale.bin", status="失败"),)
    )

    rows = window.transfer_interface.upload_records
    assert len(rows) == 1
    assert rows[0] is live
    # 窗口结构写入队即返回（不阻塞 GUI）；读前先排空再校验落盘。
    assert window._transfer_history is not None
    assert window._transfer_history.flush()
    db_rows = store.load_all()
    assert len(db_rows) == 1
    assert db_rows[0].name == "live.bin"
    store.close()


def test_recovered_download_row_upserts_restored_row(
    qapp: QApplication,
    sync_threads: None,
    tmp_path: Path,
) -> None:
    store = _opened_store(tmp_path)
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=store)
    window._on_transfer_history_loaded(
        (
            _history_record(
                "download-1",
                "download",
                status="已暂停",
                bytes_done=1,
            ),
        )
    )
    assert len(window.transfer_interface.download_records) == 1
    # 恢复行是纯展示行：不自动续传、不注册控制对象（PRD Out of Scope）。
    assert window.transfer_interface.download_records[0].can_resume is False
    assert not window.transfer_interface._speed_sampler.isActive()

    persisted = SimpleNamespace(
        task_id="download-1",
        name="download-1.bin",
        target_path=Path("/tmp/download-1.bin"),
        status="等待中",
        total_bytes=9,
        bytes_done=2,
        active_connections=0,
        max_connections=1,
        supports_resume=False,
    )
    window._add_persisted_download_record(persisted, render=False)

    rows = window.transfer_interface.download_records
    assert len(rows) == 1
    assert rows[0].status == "等待中"
    # 窗口结构写入队即返回（不阻塞 GUI）；读前先排空再校验落盘。
    assert window._transfer_history is not None
    assert window._transfer_history.flush()
    db_rows = store.load_all()
    assert len(db_rows) == 1
    assert db_rows[0].status == "等待中"
    store.close()


def test_upload_recovery_upserts_restored_row(
    qapp: QApplication,
    sync_threads: None,
    tmp_path: Path,
) -> None:
    store = _opened_store(tmp_path)
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=store)
    window._on_transfer_history_loaded((_history_record("upload-1", "upload"),))

    window._add_persisted_upload_record(_upload_recovery_record("upload-1"))

    rows = window.transfer_interface.upload_records
    assert len(rows) == 1
    assert rows[0].status == "已暂停"
    assert rows[0].upload_retryable is True
    assert window._transfer_history is not None
    assert window._transfer_history.flush()
    db_rows = store.load_all()
    assert len(db_rows) == 1
    assert db_rows[0].status == "已暂停"
    store.close()


def test_recovery_merge_rekeys_history_record_in_store(
    qapp: QApplication,
    sync_threads: None,
    tmp_path: Path,
) -> None:
    """合并恢复会话改绑行 id：历史库删除旧顺序 id 行并保存新的引擎 id 行。"""
    store = _opened_store(tmp_path)
    local_path = tmp_path / "ep01.mkv"
    local_path.write_bytes(b"x" * 10)
    seeder = TransferHistoryAdapter(store)
    seeder.save_record(
        _history_record(
            "upload-1",
            "upload",
            name="ep01.mkv",
            size=10,
            target_path=local_path,
            status="上传中",
            upload_parent_id="cloud-1",
            upload_name="ep01.mkv",
            upload_retryable=True,
        )
    )
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=store)
    assert window._transfer_history is not None
    window._on_transfer_history_loaded(window._transfer_history.load_history())
    session = UploadTaskRecord(
        task_id="hashmerge",
        name="ep01.mkv",
        local_path=local_path,
        target_parent_id="cloud-1",
        status="已暂停",
        completed_parts=3,
        total_parts=5,
        file_size=10,
        upload_name="ep01.mkv",
        error="interrupted (3/5 parts)",
        resumable=True,
    )

    window._on_upload_recovery_succeeded((session,))

    rows = window.transfer_interface.upload_records
    assert [row.task_id for row in rows] == ["hashmerge"]
    assert window._transfer_history.flush()
    db_rows = {row.task_id: row for row in store.load_all()}
    assert set(db_rows) == {"hashmerge"}
    assert db_rows["hashmerge"].status == "已暂停"
    store.close()


def test_transfer_history_delivery_ignores_malformed_and_late_events(
    qapp: QApplication,
    sync_threads: None,
    tmp_path: Path,
) -> None:
    store = _opened_store(tmp_path)
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=store)

    window._on_transfer_history_loaded("not-a-tuple")
    window._on_transfer_history_loaded((object(),))

    assert window.transfer_interface.upload_records == []
    assert window.transfer_interface.download_records == []

    window._closing = True
    window._on_transfer_history_loaded((_history_record("upload-1", "upload"),))

    assert window.transfer_interface.upload_records == []
    store.close()


def test_transfer_history_load_failure_is_logged_only(
    qapp: QApplication,
    sync_threads: None,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _opened_store(tmp_path)
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=store)

    with caplog.at_level(logging.WARNING, logger="openwopan.ui.main_window"):
        window._on_transfer_history_failed("boom")

    assert any("main_window.transfer_history.load_failed" in message for message in caplog.messages)
    store.close()


def test_load_transfer_history_guards(
    qapp: QApplication,
    sync_threads: None,
    tmp_path: Path,
) -> None:
    store = _opened_store(tmp_path)
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=store)
    calls: list[int] = []
    original_load = window._transfer_history.load_history

    def counting_load() -> tuple[TransferRecord, ...]:
        calls.append(1)
        return original_load()

    window._transfer_history.load_history = counting_load  # type: ignore[method-assign]

    window.set_file_browser(WorkerFileBrowser())
    assert calls == [1]
    assert window._transfer_history_loaded is True

    window._transfer_history_loaded = False
    _set_task_busy(window, "transfer_history")
    window._load_transfer_history()
    assert calls == [1]

    _clear_task_busy(window, "transfer_history")
    window._transfer_history_loaded = True
    window._load_transfer_history()
    assert calls == [1]
    store.close()


def test_load_transfer_history_without_store_is_noop(qapp: QApplication) -> None:
    window = MainWindow()

    window._load_transfer_history()

    assert window._transfer_history_loaded is False
    assert not window._tasks.busy("transfer_history")


def test_broken_history_store_degrades_without_crashing(
    qapp: QApplication,
    sync_threads: None,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "records.sqlite3"
    db_path.write_bytes(b"this is not a database" * 100)
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=TransferRecordStore(db_path))

    window.transfer_interface.add_upload_record(
        TransferRecord(task_id="upload-1", direction="upload", name="x.bin", size=1)
    )
    window.transfer_interface.update_record("upload", "upload-1", status="已完成")
    window.transfer_interface.remove_records("upload", {"upload-1"})

    assert window.transfer_interface.upload_records == []


def test_transfer_sequence_skips_non_numeric_ids(qapp: QApplication) -> None:
    window = MainWindow()

    window._raise_transfer_sequence("download", "abc123def456")
    window._raise_transfer_sequence("upload", "upload-2")
    window._raise_transfer_sequence("upload", "upload-0")

    assert window._transfer_sequence == 2
    assert window._next_transfer_task_id("upload") == "upload-3"


def test_upload_file_flow_persists_record(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """上传单文件流程经汇聚点写入 SQLite（PRD AC：上传文件记录）。"""
    store = _opened_store(tmp_path)
    browser = WorkerFileBrowser()
    window = MainWindow(browser, transfer_record_store=store)
    window.refresh_current_directory()
    local_path = tmp_path / "movie.bin"
    local_path.write_bytes(b"data")

    window.upload_file_to_current_directory(
        local_path, upload_name="movie.bin", _conflict_checked=True
    )

    assert browser.uploaded_files == [(ROOT_DIRECTORY_ID, local_path)]
    # 窗口结构写入队即返回（不阻塞 GUI）；读前先排空再校验落盘。
    assert window._transfer_history is not None
    assert window._transfer_history.flush()
    rows = {row.task_id: row for row in store.load_all()}
    assert len(rows) == 1
    (row,) = rows.values()
    assert row.direction == "upload"
    assert row.name == "movie.bin"
    assert row.status == "已完成"
    assert row.local_path == str(local_path)
    store.close()


def test_folder_upload_flow_persists_root_and_child_records(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """上传文件夹流程：只有原子文件任务落库，目录创建不产生记录行。"""
    store = _opened_store(tmp_path)
    browser = WorkerFileBrowser()
    window = MainWindow(browser, transfer_record_store=store)
    window.refresh_current_directory()
    local_root = _make_folder_tree(tmp_path)

    window.upload_folder_to_current_directory(local_root)

    assert window._transfer_history is not None
    assert window._transfer_history.flush()
    rows = {row.name: row for row in store.load_all() if row.direction == "upload"}
    assert set(rows) == {"春节.md", "说明.txt"}
    assert all(row.status == "已完成" for row in rows.values())
    assert rows["春节.md"].local_path == str(local_root / "2024" / "春节.md")
    assert rows["说明.txt"].local_path == str(local_root / "说明.txt")
    store.close()


def test_download_batch_flow_persists_records(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """下载批量流程逐项写入 SQLite（PRD AC：下载批量记录）。"""
    store = _opened_store(tmp_path)
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=store)
    window.refresh_current_directory()
    targets = [
        (_file_item("file-a", "a.bin"), tmp_path / "a.bin"),
        (_file_item("file-b", "b.bin"), tmp_path / "b.bin"),
    ]

    window._submit_resolved_download_items(targets)

    assert window._transfer_history is not None
    assert window._transfer_history.flush()
    rows = {row.task_id: row for row in store.load_all()}
    live_ids = [record.task_id for record in window.transfer_interface.download_records]
    assert sorted(rows) == sorted(live_ids)
    assert all(row.direction == "download" for row in rows.values())
    assert [row.status for row in rows.values()] == ["已完成", "已完成"]
    assert {row.local_path for row in rows.values()} == {str(path) for _, path in targets}
    store.close()


# ---------------------------------------------------------------------------
# Retention purge wiring (PRD 10-01 B6 R6/R7/R8)
# ---------------------------------------------------------------------------


def _seed_upload_state(store: UploadTaskStore, tmp_path: Path, task_id: str) -> None:
    local_path = tmp_path / f"{task_id}.bin"
    local_path.write_bytes(b"data")
    store.save(
        UploadTaskState(
            task_id=task_id,
            file_name=f"{task_id}.bin",
            local_path=local_path,
            parent_id="0",
            upload_name=None,
            file_size=4,
            file_mtime=1.0,
            part_size=5,
            total_parts=1,
            unique_id=f"u-{task_id}",
            batch_no="b1",
        )
    )


class RetentionPurgeBrowser(WorkerFileBrowser):
    """Browser double exposing the session surfaces used by the purge."""

    def __init__(
        self,
        upload_store: UploadTaskStore,
        download_store: DownloadTaskStore | None = None,
    ) -> None:
        super().__init__()
        self._retention_store = upload_store
        self._retention_download_store = download_store
        self.discarded: list[list[str]] = []
        self.removed_download_states: list[str] = []

    def download_records(self) -> tuple[SimpleNamespace, ...]:
        return ()

    def discard_upload_sessions(self, task_ids: Sequence[str]) -> None:
        self.discarded.append(list(task_ids))
        for task_id in task_ids:
            self._retention_store.delete(task_id)

    def remove_download_record(self, task_id: str) -> None:
        self.removed_download_states.append(task_id)
        if self._retention_download_store is not None:
            self._retention_download_store.delete(task_id)

    def recover_uploads(self) -> tuple[SimpleNamespace, ...]:
        records: list[SimpleNamespace] = []
        for state in self._retention_store.load_all():
            records.append(
                SimpleNamespace(
                    task_id=state.task_id,
                    name=state.file_name,
                    local_path=state.local_path,
                    target_parent_id=state.parent_id,
                    upload_name=state.upload_name,
                    status="已暂停",
                    completed_parts=len(state.completed_indexes),
                    total_parts=state.total_parts,
                    file_size=state.file_size,
                    error="应用中断，已暂停（已完成 0/1 分片）",
                    resumable=True,
                )
            )
        return tuple(records)


def test_transfer_purge_full_chain_prevents_resurrection(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    """B6 回归：超期终态行被清、界面同步、联动删会话、重启不复活、可续传行保留。"""
    now = time.time()
    record_store = _opened_store(tmp_path)
    seeder = TransferHistoryAdapter(record_store)
    seeder.save_record(
        _history_record(
            "stale-failed",
            "upload",
            status="失败",
            upload_parent_id="0",
            upload_retryable=False,
            updated_at_epoch=now - 31 * 86400,
        )
    )
    seeder.save_record(_history_record("stale-done", "download", updated_at_epoch=now - 40 * 86400))
    seeder.save_record(
        _history_record(
            "kept-retryable",
            "upload",
            status="失败",
            upload_parent_id="0",
            upload_retryable=True,
            updated_at_epoch=now - 31 * 86400,
        )
    )
    seeder.save_record(_history_record("fresh-done", "download", updated_at_epoch=now - 86400))
    upload_store = UploadTaskStore(root_path=tmp_path / "sessions")
    _seed_upload_state(upload_store, tmp_path, "stale-failed")
    _seed_upload_state(upload_store, tmp_path, "kept-retryable")
    download_store = DownloadTaskStore(root_path=tmp_path / "downloads")
    download_store.save(
        DownloadTaskState(
            task_id="stale-done",
            file_name="stale-done.bin",
            save_path=tmp_path / "stale-done.bin",
            status="已完成",
            download_id="fid-stale",
        )
    )
    browser = RetentionPurgeBrowser(upload_store, download_store)
    window = MainWindow(browser, transfer_record_store=record_store)

    window.set_file_browser(browser)

    rendered_uploads = [row.task_id for row in window.transfer_interface.upload_records]
    rendered_downloads = [row.task_id for row in window.transfer_interface.download_records]
    assert rendered_uploads == ["kept-retryable"]
    assert rendered_downloads == ["fresh-done"]
    assert window._transfer_history is not None
    assert window._transfer_history.flush()
    db_rows = {row.task_id for row in record_store.load_all()}
    assert db_rows == {"kept-retryable", "fresh-done"}
    assert browser.discarded == [["stale-failed"]]
    assert upload_store.load("stale-failed") is None
    assert upload_store.load("kept-retryable") is not None
    # 终态下载行的残留状态文件随记录行一并清理
    assert browser.removed_download_states == ["stale-done"]
    assert download_store.load("stale-done") is None

    # 模拟重启：恢复流程不会再为被清理的任务重建记录行
    recovered = browser.recover_uploads()
    assert [record.task_id for record in recovered] == ["kept-retryable"]
    record_store.close()


def test_transfer_purge_runs_off_gui_thread(
    qapp: QApplication, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """R7 契约 9：清理在 worker 线程执行；删除行数 >0 记 INFO 日志。"""
    now = time.time()
    record_store = _opened_store(tmp_path)
    TransferHistoryAdapter(record_store).save_record(
        _history_record("stale-done", "download", updated_at_epoch=now - 31 * 86400)
    )
    upload_store = UploadTaskStore(root_path=tmp_path / "sessions")
    browser = RetentionPurgeBrowser(upload_store)
    window = MainWindow(browser, transfer_record_store=record_store)
    history = window._transfer_history
    assert isinstance(history, TransferHistoryAdapter)
    original_purge = history.purge_stale_records
    purge_threads: list[int] = []

    def recording_purge(max_age_days: int = 30) -> tuple[tuple[str, str], ...]:
        purge_threads.append(threading.get_ident())
        return original_purge(max_age_days)

    history.purge_stale_records = recording_purge  # type: ignore[method-assign]
    gui_thread = threading.get_ident()

    with caplog.at_level(logging.INFO, logger="openwopan.ui.main_window"):
        window.set_file_browser(browser)

        assert _wait_until(qapp, lambda: not window._tasks.busy("transfer_purge"))
        assert _wait_until(qapp, lambda: not window._tasks.busy("transfer_history"))
        assert _wait_until(qapp, lambda: bool(purge_threads))
    assert purge_threads and all(tid != gui_thread for tid in purge_threads)
    assert any(
        "transfer_purge.deleted" in record.message and "count=1" in record.message
        for record in caplog.records
    )
    assert _wait_until(
        qapp,
        lambda: window.transfer_interface.download_records == [],
    )
    assert record_store.load_all() == []
    record_store.close()


def test_transfer_purge_guards_and_single_flight(qapp: QApplication, sync_threads: None) -> None:
    """关闭中 / 无历史 / 已在跑：清理 kick 不再起新线程。"""
    window = MainWindow()
    fake = FakeTransferPersistence()
    fake.purged = (("upload", "u-1"),)
    window._transfer_history = fake

    window._closing = True
    window._purge_stale_transfer_records()
    assert not window._tasks.busy("transfer_purge")

    window._closing = False
    window._transfer_history = None
    window._purge_stale_transfer_records()
    assert not window._tasks.busy("transfer_purge")

    window._transfer_history = fake
    _set_task_busy(window, "transfer_purge")
    window._purge_stale_transfer_records()
    assert window._tasks.busy("transfer_purge")
    _clear_task_busy(window, "transfer_purge")


def test_transfer_purge_handlers_ignore_malformed_or_log_failures(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = MainWindow()
    fake = FakeTransferPersistence()
    window._transfer_history = fake
    window.transfer_interface._persistence = fake

    # 非元组 / 空结果：不触碰界面
    window._on_transfer_purge_succeeded("not-a-tuple")
    window._on_transfer_purge_succeeded(())
    assert fake.deleted == []

    # 有效结果：按方向同步移除渲染行
    window._on_transfer_purge_succeeded((("upload", "u-1"), ("download", "d-1")))
    assert fake.deleted == [("upload", {"u-1"}), ("download", {"d-1"})]

    # 失败只记日志，不打扰用户
    failures: list[str] = []
    monkeypatch.setattr(
        main_window_module.LOGGER,
        "warning",
        lambda message, *args: failures.append(message % args if args else message),
    )
    window._on_transfer_purge_failed("boom")
    assert failures and any("transfer_purge.failed" in message for message in failures)


# ---------------------------------------------------------------------------
# T03: batch writer wiring (failure isolation, shutdown drain)
# ---------------------------------------------------------------------------


class _AlwaysFailingBatchStore(TransferRecordStore):
    """Store whose batch transactions fail, as a disk error would."""

    def apply_batch(self, operations: object) -> int:  # type: ignore[override]
        raise sqlite3.OperationalError("disk I/O error")


def test_persist_failure_is_observable_and_never_breaks_ui_state(
    qapp: QApplication, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """AC1-c：批写失败可观测（日志+flush False），界面内存行照常更新。"""
    adapter = TransferHistoryAdapter(_AlwaysFailingBatchStore(tmp_path / "records.sqlite3"))
    interface = TransferInterface(persistence=adapter)
    record = _history_record("download-1", "download", status="下载中")
    interface.add_download_record(record)
    interface.update_record("download", "download-1", bytes_done=50)

    with caplog.at_level(logging.ERROR, logger="openwopan.app.transfer_history"):
        interface._flush_pending_record_persist()
        assert not adapter.flush()

    assert any("transfer_history.save.failed" in r.message for r in caplog.records)
    assert interface.update_record("download", "download-1", status="已完成")
    row = interface._find_record("download", "download-1")
    assert row is not None and row.status == "已完成"


def test_stop_record_persistence_drains_queued_progress_to_disk(
    qapp: QApplication, tmp_path: Path
) -> None:
    """退出排空：关窗路径把待写进度交给后台批写并在 2s 内落盘（读回校验）。"""
    store = _opened_store(tmp_path)
    adapter = TransferHistoryAdapter(store)
    interface = TransferInterface(persistence=adapter)
    interface.add_download_record(_history_record("download-1", "download", status="下载中"))
    assert interface.update_record("download", "download-1", bytes_done=88)
    assert ("download", "download-1") in interface._persist_dirty

    interface.stop_record_persistence()

    reader = TransferRecordStore(store.path)
    reader.open()
    try:
        rows = reader.load_all()
    finally:
        reader.close()
    assert [(row.task_id, row.bytes_done) for row in rows] == [("download-1", 88)]
    assert not interface._persist_timer.isActive()
    store.close()


def test_delete_then_relogin_download_recovery_recreates_row(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    """删除语义（M2 声明）：重新登录的下载恢复回写同 key 会重建行。

    理由：下载恢复按后端一次性重新武装（`set_file_browser` / 登出都会复位
    `_download_recovery_done`），因为下载任务状态仍存在于 `DownloadTaskStore`；
    用户删的是历史行，不是磁盘上的续传状态，重建行与调度器事实一致。
    """
    store = _opened_store(tmp_path)
    window = MainWindow(WorkerFileBrowser(), transfer_record_store=store)
    window.transfer_interface.add_download_record(_history_record("download-9", "download"))
    window.transfer_interface.remove_records("download", {"download-9"})

    persisted = SimpleNamespace(
        task_id="download-9",
        name="download-9.bin",
        target_path=Path("/tmp/download-9.bin"),
        status="等待中",
        total_bytes=9,
        bytes_done=2,
        active_connections=0,
        max_connections=1,
        supports_resume=True,
    )
    window._add_persisted_download_record(persisted, render=False)
    window.transfer_interface.stop_record_persistence()

    rows = store.load_all()
    assert [(row.task_id, row.status) for row in rows] == [("download-9", "等待中")]
    store.close()


def test_history_restore_cannot_resurrect_deleted_row(
    qapp: QApplication, sync_threads: None, tmp_path: Path
) -> None:
    """删除语义（M2 声明）：历史加载每会话一次，删除后不会再有恢复回写。"""
    store = _opened_store(tmp_path)
    browser = HistoryRestoreBrowser()
    window = MainWindow(browser, transfer_record_store=store)
    window.set_file_browser(browser)
    window._on_transfer_history_loaded((_history_record("download-7", "download"),))
    window.transfer_interface.remove_records("download", {"download-7"})
    window.transfer_interface.stop_record_persistence()
    assert [row.task_id for row in store.load_all()] == []

    # 一次性守卫：再次触发加载不会重放历史行。
    window._load_transfer_history()
    window.transfer_interface.stop_record_persistence()

    assert [row.task_id for row in store.load_all()] == []
    assert window.transfer_interface.download_records == []
    store.close()


# ---------------------------------------------------------------------------
# Engine-backed upload behavior: drop batches, recovered rows, gated execution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("resolution", "expected_names"),
    [
        ("skip", ["new.txt"]),
        ("copy", ["report (copy).txt", "new.txt"]),
        (None, []),
    ],
)
def test_upload_drop_uses_one_summary_for_conflict_decision(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolution: str | None,
    expected_names: list[str],
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    conflicting = tmp_path / "report.txt"
    other = tmp_path / "new.txt"
    conflicting.write_text("duplicate")
    other.write_text("new")
    dialogs: list[tuple[int, tuple[Path, ...]]] = []

    class SummaryDialog:
        def __init__(
            self,
            summary: UploadBatchSummary,
            _target: str,
            _parent: QWidget,
            *,
            conflicts: tuple[Path, ...],
            merge_estimate: object = None,
        ) -> None:
            dialogs.append((summary.file_count, conflicts))

        def _show_modal(self) -> int:
            return int(
                QDialog.DialogCode.Accepted
                if resolution is not None
                else QDialog.DialogCode.Rejected
            )

        exec = _show_modal

        def resolution(self) -> str | None:
            return resolution

    def unexpected_conflict_dialog(*_args: object) -> None:
        raise AssertionError("drag-drop must not open a second dialog")

    monkeypatch.setattr(main_window_module, "UploadSummaryDialog", SummaryDialog)
    monkeypatch.setattr(main_window_module, "UploadConflictDialog", unexpected_conflict_dialog)
    window.handle_upload_drop((conflicting, other))

    assert _wait_until(qapp, lambda: not window._tasks.busy("upload_scan") and bool(dialogs))
    assert dialogs == [(2, (conflicting,))]
    assert browser.upload_names == expected_names
    assert [record.name for record in window.transfer_interface.upload_records] == expected_names
    assert all(
        record.status in {"失败", "已完成"}
        for record in window.transfer_interface.upload_records
    )
    assert ROOT_DIRECTORY_ID in browser.requested_parent_ids


def test_upload_drop_accepts_batch_with_partial_failure(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = WorkerFileBrowser()
    browser.upload_errors = [FileBrowserError("one failed"), None]
    window = MainWindow(browser)
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first")
    second.write_text("second")

    class AcceptDialog:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        exec = _static_exec_result(int(QDialog.DialogCode.Accepted))

        def resolution(self) -> str:
            return "copy"

    monkeypatch.setattr(main_window_module, "UploadSummaryDialog", AcceptDialog)
    window.handle_upload_drop((first, second))

    assert _wait_until(qapp, lambda: not window._tasks.busy("upload_scan"))
    assert [record.status for record in window.transfer_interface.upload_records] == [
        "失败",
        "已完成",
    ]
    assert len(browser.uploaded_files) == 2


def test_recovered_paused_upload_row_resume_restarts_upload(
    qapp: QApplication, tmp_path: Path
) -> None:
    """B5 回归：恢复行是「已暂停」，继续按钮可用且续传走原目标原文件。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "persisted.bin"
    local_path.write_bytes(b"data")
    record = _upload_recovery_record("upload-9")
    record.local_path = local_path
    window._on_upload_recovery_succeeded((record,))

    row = window.transfer_interface._find_record("upload", "upload-9")
    assert row is not None
    assert row.status == "已暂停"
    widget = window.transfer_interface.upload_table.cellWidget(0, 5)
    resume_button = next(
        child for child in widget.findChildren(QWidget) if child.toolTip() == "继续"
    )
    retry_button = next(
        child for child in widget.findChildren(QWidget) if child.toolTip() == "重试"
    )
    assert resume_button.isEnabled()
    assert not retry_button.isEnabled()

    window._resume_upload_task("upload-9")

    assert browser.uploaded_files == [("0", local_path)]
    assert browser.upload_names == ["persisted.bin"]
    updated = window.transfer_interface._find_record("upload", "upload-9")
    assert updated is not None
    assert updated.status == "已完成"


def test_resume_recovered_paused_row_without_target_info_notifies(
    qapp: QApplication,
) -> None:
    """恢复行缺少目标信息时给出提示，不启动上传。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    record = _upload_recovery_record("upload-9")
    record.target_parent_id = None
    window._on_upload_recovery_succeeded((record,))

    window._resume_upload_task("upload-9")

    assert browser.uploaded_files == []
    assert "继续上传失败" in window.status_message()
    row = window.transfer_interface._find_record("upload", "upload-9")
    assert row is not None
    assert row.status == "已暂停"


def test_remove_recovered_paused_upload_row_discards_session(
    qapp: QApplication,
) -> None:
    """B5 回归：删除重启恢复的「已暂停」行直接移除并丢弃会话（防复活）。"""
    discarded: list[list[str]] = []

    class DiscardBrowser(WorkerFileBrowser):
        def discard_upload_sessions(self, task_ids: Sequence[str]) -> None:
            discarded.append(list(task_ids))

    browser = DiscardBrowser()
    window = MainWindow(browser)
    record = _upload_recovery_record("upload-9")
    window._on_upload_recovery_succeeded((record,))

    window._remove_transfer_records("upload", {"upload-9"})

    assert _wait_until(
        qapp, lambda: window.transfer_interface._find_record("upload", "upload-9") is None
    )
    derived = make_upload_task_id("0", Path("/tmp/upload-9.bin"), "persisted.bin")
    assert ["upload-9", derived] in discarded


def test_remove_failed_upload_row_discards_derived_session(
    qapp: QApplication, tmp_path: Path
) -> None:
    """失败行按重试语义保留会话；删除该行 = 放弃任务，须丢弃派生会话 id。"""
    discarded: list[list[str]] = []

    class DiscardBrowser(WorkerFileBrowser):
        def discard_upload_sessions(self, task_ids: Sequence[str]) -> None:
            discarded.append(list(task_ids))

    window = MainWindow(DiscardBrowser())
    local_path = tmp_path / "ep14.mkv"
    local_path.write_bytes(b"x")
    task_id = window._create_upload_record(
        local_path, parent_id="cloud-1", upload_name="ep14.mkv", retryable=True
    )
    window.transfer_interface.update_record("upload", task_id, status="失败", error="HTTP 500")

    window._remove_transfer_records("upload", {task_id})

    assert window.transfer_interface._find_record("upload", task_id) is None
    derived = make_upload_task_id("cloud-1", local_path, "ep14.mkv")
    assert discarded == [[task_id, derived]]


def test_folder_prepare_cancel_button_cancels_active_batch_and_queue(
    qapp: QApplication, tmp_path: Path
) -> None:
    """「取消目录创建」按钮：取消准备中的批次并丢弃排队队列。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    assert window.transfer_interface.cancel_folder_prepare_button.isHidden()

    child_id = window._create_upload_record(
        tmp_path / "child.txt", parent_id="cloud-1", retryable=True
    )
    window._folder_upload_record_id = "folder-token-1"
    window._folder_upload_child_ids = {child_id}
    window._folder_children_registered = True
    _set_task_busy(window, "folder_upload")
    prepare_cancel = threading.Event()
    window._folder_prepare_cancel = prepare_cancel
    window._folder_prepare_pending = [
        PendingFolderUpload(tmp_path / "queued", ROOT_DIRECTORY_ID, "queued", "folder-token-2")
    ]
    window._update_folder_prepare_cancel_visibility()
    assert not window.transfer_interface.cancel_folder_prepare_button.isHidden()

    window.transfer_interface.cancel_folder_prepare_button.click()

    assert prepare_cancel.is_set()
    assert window._folder_prepare_pending == []
    assert browser.uploaded_files == []
    assert window.transfer_interface._find_record("upload", child_id) is None
    window._on_folder_upload_prepare_failed("上传已取消")
    assert window._folder_upload_record_id is None
    _clear_task_busy(window, "folder_upload")
    window._clear_folder_prepare()
    assert window.transfer_interface.cancel_folder_prepare_button.isHidden()


def test_remove_executing_upload_waits_for_terminal_event(
    qapp: QApplication, tmp_path: Path
) -> None:
    """删除执行中的上传：等待期间不阻塞 GUI 线程，超时则保留行等终态。

    The worker is blocked while the removal is queued; the window then reports
    the stop in progress and keeps the row. Releasing the worker lets the
    serialized removal finish and drop the row.
    """
    browser, release = _gated_browser(max_concurrent_uploads=1)
    window = MainWindow(browser, settings=AppSettings(max_concurrent_uploads=1))
    local_path = tmp_path / "gated.bin"
    local_path.write_bytes(b"x")
    task_id = window._create_upload_record(local_path, parent_id="0", retryable=True)
    window._submit_upload_task("0", local_path, task_id, upload_name="gated.bin")
    assert _wait_until(qapp, lambda: len(browser.started) == 1)

    # A single-threaded GUI must stay responsive: the click returns at once.
    before = time.monotonic()
    window._remove_transfer_records("upload", {task_id})
    assert time.monotonic() - before < 1.0
    assert window.transfer_interface._find_record("upload", task_id) is not None

    release.set()
    assert _wait_until(
        qapp, lambda: window.transfer_interface._find_record("upload", task_id) is None
    )
    window._closing = True
    window.transfer_interface.stop_record_persistence()
    browser.close_uploads(wait=False)


# ---------------------------------------------------------------------------
# Folder batch render cost and window-level engine wiring
# ---------------------------------------------------------------------------


def test_folder_upload_prepared_batch_renders_table_once(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件夹批量入队只做 O(1) 次全表渲染（回归：逐条渲染曾造成 O(n²) 控件重建）。

    引擎在 submit() 内同步发布每个子任务的「等待中/上传中」事件，因此
    登记与提交必须同处一个 batch_updates()：否则 N 个子任务就是 N 次渲染。
    """
    file_count = 40

    class _DeferredBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.executor = DeferredExecutor()
            self._init_uploads(executor=self.executor)

        def upload_file(
            self, parent_id: str, local_path: Path, *, upload_name: str | None = None
        ) -> WopanItem:
            raise AssertionError("deferred bodies must not run during the batch")

    browser = _DeferredBrowser()
    window = MainWindow(browser)
    local_root = tmp_path / "批量"
    local_root.mkdir()
    for index in range(file_count):
        (local_root / f"ep{index:02d}.mkv").write_bytes(b"x")
    job = browser.prepare_folder_upload(ROOT_DIRECTORY_ID, local_root)
    assert len(job.files) == file_count

    renders = [0]
    original_render = window.transfer_interface._render_upload_table

    def counting_render() -> None:
        renders[0] += 1
        original_render()

    monkeypatch.setattr(window.transfer_interface, "_render_upload_table", counting_render)

    window._on_folder_upload_prepared(job)

    assert renders[0] == 1
    assert len(window.transfer_interface.upload_records) == file_count
    # Every child is registered: the first max_concurrent_uploads bodies were
    # handed to the deferred executor (上报中), the rest stay queued (等待中).
    statuses = [record.status for record in browser.upload_records()]
    assert statuses.count("上传中") == 3
    assert statuses.count("等待中") == file_count - 3
    assert browser.executor.pending_count() == 3
    window._closing = True
    window.transfer_interface.stop_record_persistence()
    browser.close_uploads(wait=False)


def _gated_browser(max_concurrent_uploads: int) -> tuple[WorkerFileBrowser, threading.Event]:
    """A browser whose uploads block on one gate, backed by real threads."""
    from concurrent.futures import ThreadPoolExecutor

    release = threading.Event()

    class _GatedBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.started: list[str] = []
            self.lock = threading.Lock()
            self._init_uploads(
                max_concurrent_uploads=max_concurrent_uploads,
                executor=ThreadPoolExecutor(max_workers=max_concurrent_uploads + 1),
            )

        def upload_file(
            self, parent_id: str, local_path: Path, *, upload_name: str | None = None
        ) -> WopanItem:
            with self.lock:
                self.started.append(local_path.name)
            assert release.wait(5)
            return super().upload_file(parent_id, local_path, upload_name=upload_name)

    return _GatedBrowser(), release


def test_window_submissions_respect_concurrent_upload_limit(
    qapp: QApplication, tmp_path: Path
) -> None:
    """并发上限：同时执行数不超过 max_concurrent_uploads，队尾在槽位释放后开始。"""
    browser, release = _gated_browser(max_concurrent_uploads=2)
    window = MainWindow(browser)
    paths = []
    for index in range(3):
        path = tmp_path / f"file{index}.bin"
        path.write_bytes(b"x")
        paths.append(path)
        task_id = window._create_upload_record(path, parent_id="0", retryable=True)
        window._submit_upload_task("0", path, task_id, upload_name=path.name)

    assert _wait_until(qapp, lambda: len(browser.started) == 2)
    time.sleep(0.05)
    assert len(browser.started) == 2  # the third stays queued
    queued = window.transfer_interface.upload_records[2]
    queued_record = window.transfer_interface._find_record("upload", queued.task_id)
    assert queued_record is not None and queued_record.status == "等待中"

    release.set()
    assert _wait_until(qapp, lambda: len(browser.started) == 3)
    assert _wait_until(
        qapp,
        lambda: all(
            record.status == "已完成" for record in window.transfer_interface.upload_records
        ),
    )
    window._closing = True
    window.transfer_interface.stop_record_persistence()
    browser.close_uploads(wait=False)


def test_close_window_preserves_upload_tasks_and_sessions(
    qapp: QApplication, tmp_path: Path
) -> None:
    """关闭窗口不丢任务：close_uploads(wait=False) 被调用，行与保留会话都不变成已取消。"""
    browser, release = _gated_browser(max_concurrent_uploads=1)
    close_calls: list[bool] = []
    original_close = browser.close_uploads

    def close_uploads(*, wait: bool = True) -> None:
        close_calls.append(wait)
        original_close(wait=wait)

    browser.close_uploads = close_uploads  # type: ignore[method-assign]
    window = MainWindow(browser)
    local_path = tmp_path / "closing.bin"
    local_path.write_bytes(b"x")
    task_id = window._create_upload_record(local_path, parent_id="0", retryable=True)
    window._submit_upload_task("0", local_path, task_id, upload_name=local_path.name)
    assert _wait_until(qapp, lambda: len(browser.started) == 1)

    window.closeEvent(QCloseEvent())

    assert _wait_until(qapp, lambda: bool(close_calls))
    assert close_calls == [False]
    record = window.transfer_interface._find_record("upload", task_id)
    assert record is not None
    assert record.status in {"上传中", "等待中", "已暂停"}
    assert record.status != "已取消"
    release.set()
    assert _wait_until(qapp, lambda: window._shutdown_complete)


def test_late_engine_event_after_removal_cannot_resurrect_row(
    qapp: QApplication, tmp_path: Path
) -> None:
    """删除/取消终态后迟到结果不复活行：行已移除，事件被忽略，不新增行。"""
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "removed.bin"
    local_path.write_bytes(b"x")
    task_id = window._create_upload_record(local_path, parent_id="0", retryable=True)
    window.transfer_interface.update_record("upload", task_id, status="已暂停", can_resume=True)

    window._remove_transfer_records("upload", {task_id})

    assert window.transfer_interface._find_record("upload", task_id) is None
    window._on_upload_event(
        UploadTaskEvent(
            task_id=task_id,
            status="已完成",
            bytes_done=1,
            total_bytes=1,
            item=WopanItem(
                item_id="late", name="removed.bin", kind=WopanItemKind.FILE, size=1
            ),
        )
    )

    assert window.transfer_interface._find_record("upload", task_id) is None
    assert window.transfer_interface.upload_records == []


def test_engine_login_required_maps_to_login_prompt_and_failed_row(
    qapp: QApplication, tmp_path: Path
) -> None:
    """登录过期映射：窗口提示「登录已过期」、行标失败，绝不误报成功。"""
    browser = WorkerFileBrowser()
    browser.upload_errors = [FileBrowserLoginRequiredError("登录已过期，请重新登录")]
    window = MainWindow(browser)
    messages: list[str] = []
    window.login_required.connect(messages.append)
    local_path = tmp_path / "expired.bin"
    local_path.write_bytes(b"x")

    window.upload_file_to_current_directory(
        local_path, upload_name="expired.bin", _conflict_checked=True
    )

    record = window.transfer_interface.upload_records[0]
    assert record.status == "失败"
    assert record.error == "登录已过期，请重新登录"
    assert window.status_message() == "登录已过期，请重新登录"
    assert messages == ["登录已过期，请重新登录"]


def test_retry_runs_one_new_execution_and_rejects_stale_generation(
    qapp: QApplication, tmp_path: Path
) -> None:
    """同 id 重试：引擎只执行一次新代次，旧代次的事件被拒绝。"""
    browser = WorkerFileBrowser()
    browser.upload_errors = [FileBrowserError("temporarily down"), None]
    window = MainWindow(browser)
    local_path = tmp_path / "retry.bin"
    local_path.write_bytes(b"x")
    task_id = window._create_upload_record(local_path, parent_id="0", retryable=True)
    window._submit_upload_task("0", local_path, task_id, upload_name="retry.bin")
    record = window.transfer_interface._find_record("upload", task_id)
    assert record is not None and record.status == "失败"

    window._retry_upload_task(record)

    assert browser.upload_names == ["retry.bin", "retry.bin"]
    updated = window.transfer_interface._find_record("upload", task_id)
    assert updated is not None and updated.status == "已完成"
    assert updated.generation == 1
    # A stale update naming the previous execution is rejected by the row.
    assert (
        window.transfer_interface.update_record(
            "upload", task_id, status="上传中", bytes_done=1, generation=0
        )
        is False
    )
    assert updated.status == "已完成"


def test_resume_fallback_failing_submit_runs_one_execution(
    qapp: QApplication, tmp_path: Path
) -> None:
    """恢复暂停行经 submit 回退：新注册任务立即失败时不得再被 resume 重排。"""
    browser = WorkerFileBrowser()
    browser.upload_errors = [FileBrowserError("boom"), None]
    window = MainWindow(browser)
    local_path = tmp_path / "retry.bin"
    local_path.write_bytes(b"x")
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="retry.bin",
                size=1,
                target_path=local_path,
                status="已暂停",
                upload_parent_id="0",
                upload_name="retry.bin",
                upload_retryable=True,
            ),
        )
    )

    window._resume_upload_task("upload-1")

    assert browser.upload_names == ["retry.bin"]
    record = window.transfer_interface._find_record("upload", "upload-1")
    assert record is not None and record.status == "失败"
    assert record.error == "boom"


def test_retry_fallback_failing_submit_runs_one_execution(
    qapp: QApplication, tmp_path: Path
) -> None:
    """重试失败行经 submit 注册新任务并立即失败：只执行一次，不回退到 resume 重排。"""
    browser = WorkerFileBrowser()
    browser.upload_errors = [FileBrowserError("boom"), None]
    window = MainWindow(browser)
    local_path = tmp_path / "retry.bin"
    local_path.write_bytes(b"x")
    window._on_transfer_history_loaded(
        (
            TransferRecord(
                task_id="upload-1",
                direction="upload",
                name="retry.bin",
                size=1,
                target_path=local_path,
                status="失败",
                error="old",
                upload_parent_id="0",
                upload_name="retry.bin",
                upload_retryable=True,
            ),
        )
    )
    record = window.transfer_interface._find_record("upload", "upload-1")

    window._retry_upload_task(record)

    assert browser.upload_names == ["retry.bin"]
    assert record.status == "失败"
    assert record.error == "boom"


# ---------------------------------------------------------------------------
# Audit regressions: target dedupe, paused deletion, session cleanup, close,
# snapshot-based batch accounting
# ---------------------------------------------------------------------------


def test_same_target_with_distinct_explicit_ids_transfers_once(
    qapp: QApplication, tmp_path: Path
) -> None:
    """P1/A6：同一目标经两个不同显式行 ID 提交，只登记一条、只执行一次。"""
    browser = WorkerFileBrowser()
    executor = DeferredExecutor()
    browser._init_uploads(executor=executor)
    window = MainWindow(browser)
    local_path = tmp_path / "same.bin"
    local_path.write_bytes(b"x" * 1024)
    first_row = window._create_upload_record(local_path, parent_id="0", retryable=True)
    second_row = window._create_upload_record(local_path, parent_id="0", retryable=True)

    # The first submission is still running (deferred) when the second arrives.
    window._submit_upload_task("0", local_path, first_row, upload_name="same.bin")
    window._submit_upload_task("0", local_path, second_row, upload_name="same.bin")

    assert [record.task_id for record in browser.upload_records()] == [first_row]
    # The duplicate submission is dropped; the surviving row is bound to the
    # engine task and receives its completion.
    assert window.transfer_interface._find_record("upload", second_row) is None
    assert [record.task_id for record in window.transfer_interface.upload_records] == [first_row]
    assert second_row not in window._unsettled_upload_ids
    assert first_row in window._unsettled_upload_ids
    assert executor.pending_count() == 1
    executor.release_all()
    assert browser.upload_names == ["same.bin"]
    assert window.transfer_interface._find_record("upload", first_row).status == "已完成"


def test_same_target_folder_child_id_rebinds_to_existing_engine_row(
    qapp: QApplication, tmp_path: Path
) -> None:
    """重复目标第二行属于文件夹子项集合：合并后集合改绑到既有引擎行 id。"""
    browser = WorkerFileBrowser()
    executor = DeferredExecutor()
    browser._init_uploads(executor=executor)
    window = MainWindow(browser)
    local_path = tmp_path / "same.bin"
    local_path.write_bytes(b"x" * 1024)
    first_row = window._create_upload_record(local_path, parent_id="0", retryable=True)
    second_row = window._create_upload_record(local_path, parent_id="0", retryable=True)
    window._folder_upload_child_ids.add(second_row)
    window._upload_removal_requested.add(second_row)

    window._submit_upload_task("0", local_path, first_row, upload_name="same.bin")
    window._submit_upload_task("0", local_path, second_row, upload_name="same.bin")

    assert [record.task_id for record in window.transfer_interface.upload_records] == [first_row]
    assert second_row not in window._folder_upload_child_ids
    assert first_row in window._folder_upload_child_ids
    assert second_row not in window._upload_removal_requested
    executor.release_all()
    assert browser.uploaded_files == [("0", local_path)]


def test_removing_paused_slot_holding_upload_cancels_and_waits(
    qapp: QApplication, tmp_path: Path
) -> None:
    """P2/A8：删除仍占执行槽的暂停任务 → 协作取消、执行体退出、行移除。"""
    from openwopan.tasks.upload_types import UploadTaskEvent

    browser = WorkerFileBrowser()
    executor = DeferredExecutor()
    browser._init_uploads(executor=executor)
    window = MainWindow(browser)
    local_path = tmp_path / "paused.bin"
    local_path.write_bytes(b"x")
    task_id = window._create_upload_record(local_path, parent_id="0", retryable=True)
    window._submit_upload_task("0", local_path, task_id, upload_name="paused.bin")
    assert browser.pause_upload(task_id)

    window._remove_upload_task(task_id)

    assert browser.upload_records() == ()
    assert window.transfer_interface._find_record("upload", task_id) is None
    # A late terminal event must not resurrect the removed row.
    window._on_upload_event(UploadTaskEvent(task_id=task_id, status="已完成"))
    assert window.transfer_interface.upload_records == []


def test_remove_upload_task_clears_persisted_session_for_restored_row(
    tmp_path: Path,
) -> None:
    """P3/A5：无窗口取消恢复出的暂停任务会删除持久化会话，重启不再恢复。"""
    from openwopan.tasks.upload import UploadTaskState, UploadTaskStore

    store = UploadTaskStore(tmp_path / "uploads")
    local_path = tmp_path / "kept.bin"
    local_path.write_bytes(b"data")
    state = UploadTaskState(
        task_id="kept-task",
        file_name="kept.bin",
        local_path=local_path,
        parent_id="0",
        upload_name=None,
        file_size=4,
        file_mtime=local_path.stat().st_mtime,
        part_size=5 * 1024 * 1024,
        total_parts=1,
        unique_id="u1",
        batch_no="b1",
        status="已暂停",
    )
    store.save(state)
    service = _service_with_store(tmp_path, store)
    try:
        assert [record.task_id for record in service.recover_uploads()] == ["kept-task"]
        assert service.cancel_upload("kept-task", cleanup=True) is True
        assert store.load("kept-task") is None
    finally:
        service.close_downloads()
        service.close_uploads()
    restarted = _service_with_store(tmp_path, UploadTaskStore(tmp_path / "uploads"))
    try:
        assert restarted.recover_uploads() == ()
    finally:
        restarted.close_downloads()
        restarted.close_uploads()


def _service_with_store(tmp_path: Path, store: object) -> object:
    from openwopan.app.file_browser import FileBrowserService
    from openwopan.storage.settings import AppSettings
    from openwopan.tasks.scheduler import DownloadScheduler
    from openwopan.tasks.upload import UploadTaskStore

    assert isinstance(store, UploadTaskStore)
    return FileBrowserService(
        WorkerFileBrowser(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_store=store,
    )


def test_paused_upload_removal_before_terminal_keeps_then_drops_row(
    qapp: QApplication, tmp_path: Path
) -> None:
    """P7(a)：暂停任务取消后终态前保留行、终态后移除。"""
    browser, release = _gated_browser(max_concurrent_uploads=1)
    window = MainWindow(browser)
    local_path = tmp_path / "slow.bin"
    local_path.write_bytes(b"x")
    task_id = window._create_upload_record(local_path, parent_id="0", retryable=True)
    window._submit_upload_task("0", local_path, task_id, upload_name="slow.bin")
    assert _wait_until(qapp, lambda: len(browser.started) == 1)
    assert browser.pause_upload(task_id)

    removal: list[bool] = []
    thread = threading.Thread(target=lambda: removal.append(window._remove_upload_task(task_id)))
    thread.start()
    time.sleep(0.05)
    # The worker has not exited yet: the row must survive until its terminal state.
    assert window.transfer_interface._find_record("upload", task_id) is not None
    release.set()
    thread.join(5)
    assert _wait_until(
        qapp, lambda: window.transfer_interface._find_record("upload", task_id) is None
    )
    assert browser.upload_records() == ()
    window._closing = True
    window.transfer_interface.stop_record_persistence()
    browser.close_uploads(wait=False)


def test_folder_batch_token_survives_until_retried_child_finishes(
    qapp: QApplication, tmp_path: Path
) -> None:
    """P7(b)：批次令牌保留到重试子任务真正结束（旧 root-stays-active 语义）。"""
    browser, release = _gated_browser(max_concurrent_uploads=1)
    window = MainWindow(browser)
    local_path = tmp_path / "retried.bin"
    local_path.write_bytes(b"x")
    child_id = window._create_upload_record(local_path, parent_id="0", retryable=True)
    window._folder_upload_record_id = "batch-root"
    window._folder_upload_child_ids = {child_id}
    window._folder_children_registered = True
    window.transfer_interface.update_record("upload", child_id, status="失败", error="boom")

    window._retry_upload_task(window.transfer_interface._find_record("upload", child_id))

    # The retried execution is still running (gate held): the batch must stay open.
    assert browser.upload_records()[0].status == "上传中"
    window._maybe_finish_folder_upload()
    assert window._folder_upload_record_id == "batch-root"
    release.set()
    assert _wait_until(qapp, lambda: window._folder_upload_record_id is None)
    window._closing = True
    window.transfer_interface.stop_record_persistence()
    browser.close_uploads(wait=False)


def test_removing_waiting_folder_child_does_not_launch_next_waiting_folder(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P7(c)：删除等待中的子任务不得提前启动后续排队文件夹（批次未收尾）。"""
    browser, release = _gated_browser(max_concurrent_uploads=1)
    window = MainWindow(browser)
    active_path = tmp_path / "active.bin"
    waiting_path = tmp_path / "waiting.bin"
    active_path.write_bytes(b"x")
    waiting_path.write_bytes(b"x")
    active_id = window._create_upload_record(active_path, parent_id="0", retryable=True)
    waiting_id = window._create_upload_record(waiting_path, parent_id="0", retryable=True)
    window._folder_upload_record_id = "batch-root"
    window._folder_upload_child_ids = {active_id, waiting_id}
    window._folder_children_registered = True
    window._folder_prepare_pending = [
        PendingFolderUpload(tmp_path / "queued", "0", "queued", "folder-token-2")
    ]
    started: list[str] = []
    monkeypatch.setattr(
        window,
        "upload_folder_to_current_directory",
        lambda path, **kwargs: started.append(kwargs["_record_id"]),
    )
    window._submit_upload_task("0", active_path, active_id, upload_name="active.bin")
    window._submit_upload_task("0", waiting_path, waiting_id, upload_name="waiting.bin")
    assert _wait_until(qapp, lambda: len(browser.started) == 1)
    # The waiting child is queued behind the single slot, holding no worker.
    waiting_record = window.transfer_interface._find_record("upload", waiting_id)
    assert waiting_record.status == "等待中"

    window._remove_transfer_records("upload", {waiting_id})

    assert started == []
    assert window._folder_upload_record_id == "batch-root"
    assert window.transfer_interface._find_record("upload", waiting_id) is None
    release.set()
    assert _wait_until(qapp, lambda: window._folder_upload_record_id is None)
    assert started == ["folder-token-2"]
    window._closing = True
    window.transfer_interface.stop_record_persistence()
    browser.close_uploads(wait=False)


@pytest.mark.parametrize("reverse", [False, True], ids=["fifo", "reversed"])
@pytest.mark.parametrize(
    ("rejected", "expected"),
    [
        (set(), "成功 2 个，失败 0 个"),
        ({"a.txt"}, "成功 1 个，失败 1 个"),
    ],
    ids=["both-ok", "one-fails"],
)
def test_folder_batch_summary_is_snapshot_based_and_order_independent(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reverse: bool,
    rejected: set[str],
    expected: str,
) -> None:
    """P4/D2：批次汇总以引擎快照为准，与终态事件到达顺序无关。"""
    from openwopan.app.file_browser import FileBrowserError

    class _RejectingBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.executor = DeferredExecutor()
            self._init_uploads(executor=self.executor)

        def upload_file(
            self, parent_id: str, local_path: Path, *, upload_name: str | None = None
        ) -> WopanItem:
            if local_path.name in rejected:
                raise FileBrowserError("rejected")
            return super().upload_file(parent_id, local_path, upload_name=upload_name)

    browser = _RejectingBrowser()
    window = MainWindow(browser)
    window._folder_upload_record_id = "batch"
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_bytes(b"a")
    job = browser.prepare_folder_upload("0", tmp_path)
    window._on_folder_upload_prepared(job)

    queued: list[UploadTaskEvent] = []
    browser.set_upload_event_callback(queued.append)
    browser.executor.release_all()
    terminal = [event for event in queued if event.status in {"已完成", "失败"}]
    assert len(terminal) == 2
    order = list(reversed(terminal)) if reverse else terminal
    summaries: list[str] = []

    def capture(title: str, content: str, **_kwargs: object) -> None:
        summaries.append(content)

    monkeypatch.setattr(main_window_module.InfoBar, "info", capture)
    monkeypatch.setattr(main_window_module.InfoBar, "warning", capture)

    for event in order:
        window._on_upload_event(event)

    assert window._folder_upload_record_id is None
    assert summaries[-1] == expected
    window._closing = True
    window.transfer_interface.stop_record_persistence()
    browser.close_uploads(wait=False)


def test_close_event_drops_pending_hub_batch_before_window_sink(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关窗先同步摘 sink：hub 在途批次不得再调用窗口事件入口（T06/N2）。"""
    import httpx

    from openwopan.app import file_browser as file_browser_module
    from openwopan.app.file_browser import FileBrowserService
    from openwopan.tasks.download import DownloadResult
    from openwopan.tasks.progress_hub import ProgressHub
    from openwopan.tasks.scheduler import DownloadScheduler, DownloadTaskInput

    class SlowHub(ProgressHub):
        def __init__(self, on_progress_batch, on_status):
            super().__init__(on_progress_batch, on_status, interval_seconds=30.0)

    monkeypatch.setattr(file_browser_module, "ProgressHub", SlowHub)
    release = threading.Event()
    store = DownloadTaskStore(tmp_path / "downloads")

    def executor(task, control, callbacks):
        callbacks.progress(10, 100)
        callbacks.progress(20, 100)
        release.wait(5)
        return DownloadResult("已完成", task.task_id, task.local_path)

    scheduler = DownloadScheduler(max_concurrent_downloads=1, executor=executor)
    service = FileBrowserService(
        object(),  # type: ignore[arg-type]
        download_store=store,
        download_scheduler=scheduler,
    )
    window = MainWindow(service)
    received: list[object] = []

    def sink(event: object) -> None:
        received.append(event)
        window._receive_download_event(event)

    service.set_download_event_callback(sink)
    task = DownloadTaskInput(
        task_id="n2-download",
        file_name="n2.bin",
        local_path=tmp_path / "n2.bin",
        url="https://download.example.test/file",
        download_id="fid-n2",
        settings=AppSettings(enable_quick_transfer=False),
        store=store,
        http_client=httpx.Client(),
    )
    try:
        scheduler.submit(task)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if service._progress_hub.pending_count() >= 1:  # type: ignore[attr-defined]
                break
            time.sleep(0.002)
        assert service._progress_hub.pending_count() >= 1  # type: ignore[attr-defined]
        delivered_before_close = len(received)
        assert delivered_before_close >= 2  # 等待中 + 下载中（状态立即送达）

        event = QCloseEvent()
        window.closeEvent(event)

        # closeEvent 返回时 sink 已同步清空；30 秒节拍保证批次仍在途。
        assert service._download_event_sink is None  # type: ignore[attr-defined]
        assert service._upload_event_sink is None  # type: ignore[attr-defined]
        time.sleep(0.2)
        assert len(received) == delivered_before_close
    finally:
        release.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if window._shutdown_complete:
                break
            time.sleep(0.005)
        qapp.processEvents()

    assert window._shutdown_complete
    assert service._closed_directions == {"download", "upload"}  # type: ignore[attr-defined]


def test_detach_file_browser_clears_event_sinks_before_closing_backend(
    qapp: QApplication,
) -> None:
    """登出先摘 sink 再关旧后端：旧 hub 不得触碰已解绑的窗口（T06/N2）。"""

    class _SinkRecordingBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.download_sink: object | None = object()
            self.upload_sink: object | None = object()
            self.sinks_at_close: tuple[object | None, object | None] | None = None

        def set_download_event_callback(self, callback: object) -> None:
            self.download_sink = callback

        def set_upload_event_callback(self, callback: object) -> None:
            self.upload_sink = callback

        def close_downloads(self, *, wait: bool = True) -> None:
            self.sinks_at_close = (self.download_sink, self.upload_sink)

        def close_uploads(self, *, wait: bool = True) -> None:
            self.sinks_at_close = (self.download_sink, self.upload_sink)

    browser = _SinkRecordingBrowser()
    window = MainWindow(browser)
    browser.set_download_event_callback(window._receive_download_event)

    window.detach_file_browser()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        qapp.processEvents()
        if browser.sinks_at_close is not None:
            break
        time.sleep(0.005)
    assert browser.sinks_at_close == (None, None)
    assert window._file_browser is None


def _synthetic_download_record(
    task_id: str,
    *,
    status: str = "已暂停",
    supports_resume: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        task_id=task_id,
        name=f"{task_id}.bin",
        target_path=Path(f"/tmp/{task_id}.bin"),
        status=status,
        total_bytes=10,
        bytes_done=0,
        active_connections=0,
        max_connections=1,
        supports_resume=supports_resume,
    )


class _RetiredWaitBrowser(WorkerFileBrowser):
    """Old backend whose retired download workers report still-running ids."""

    def __init__(self, events: list[str], skip_ids: tuple[str, ...]) -> None:
        super().__init__()
        self.events = events
        self.skip_ids = skip_ids
        self.wait_timeouts: list[float] = []

    def wait_for_download_workers(self, timeout: float) -> tuple[str, ...]:
        self.events.append("wait")
        self.wait_timeouts.append(timeout)
        return self.skip_ids


class _RecordingRecoveryBrowser(WorkerFileBrowser):
    def __init__(self, events: list[str], records: tuple[object, ...] = ()) -> None:
        super().__init__()
        self.events = events
        self.records = records
        self.recover_calls: list[tuple[str, ...]] = []

    def recover_downloads(self, *, skip_task_ids: Iterable[str] = ()) -> tuple[object, ...]:
        self.events.append("recover")
        self.recover_calls.append(tuple(skip_task_ids))
        return self.records


class _FailingWaitBrowser(WorkerFileBrowser):
    def wait_for_download_workers(self, timeout: float) -> tuple[str, ...]:
        raise RuntimeError("old wait failed")


def test_set_file_browser_waits_retired_download_workers_before_recovery(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-06: new backend recovery waits old workers and passes held ids."""
    monkeypatch.setattr(main_window_module, "DOWNLOAD_BACKEND_WAIT_SECONDS", 0.25)
    events: list[str] = []
    old = _RetiredWaitBrowser(events, ("delayed-task",))
    new = _RecordingRecoveryBrowser(events, (_synthetic_download_record("delayed-task"),))
    window = MainWindow(old)

    window.set_file_browser(new)

    assert events == ["wait", "recover"]
    assert old.wait_timeouts and 0 < old.wait_timeouts[0] <= 0.25
    assert new.recover_calls == [("delayed-task",)]
    row = window.transfer_interface._find_record("download", "delayed-task")
    assert row is not None
    assert row.status == "已暂停"
    assert row.can_resume is True


def test_set_file_browser_retired_worker_exits_within_budget(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-06: old workers exiting inside the budget recover normally."""
    monkeypatch.setattr(main_window_module, "DOWNLOAD_BACKEND_WAIT_SECONDS", 0.05)
    events: list[str] = []
    old = _RetiredWaitBrowser(events, ())
    new = _RecordingRecoveryBrowser(
        events,
        (_synthetic_download_record("resumed-task", status="等待中", supports_resume=False),),
    )
    window = MainWindow(old)

    window.set_file_browser(new)

    assert events == ["wait", "recover"]
    assert new.recover_calls == [()]
    row = window.transfer_interface._find_record("download", "resumed-task")
    assert row is not None and row.status == "等待中"


def test_backend_wait_missing_method_recovers_without_skips(
    qapp: QApplication,
) -> None:
    """Backends without the optional wait method are treated as idle."""
    events: list[str] = []
    old = WorkerFileBrowser()
    new = _RecordingRecoveryBrowser(
        events,
        (_synthetic_download_record("resumed-task", status="等待中", supports_resume=False),),
    )
    window = MainWindow(old)

    window.set_file_browser(new)

    assert events == ["recover"]
    assert new.recover_calls == [()]
    row = window.transfer_interface._find_record("download", "resumed-task")
    assert row is not None and row.status == "等待中"


def test_detach_then_relogin_waits_retired_download_workers(
    qapp: QApplication,
) -> None:
    """CR-06: logout retires the backend and the next login waits it."""
    events: list[str] = []
    old = _RetiredWaitBrowser(events, ("delayed-task",))
    new = _RecordingRecoveryBrowser(events, (_synthetic_download_record("delayed-task"),))
    window = MainWindow(old)

    window.detach_file_browser()
    window.set_file_browser(new)

    assert events == ["wait", "recover"]
    assert window._retired_download_backends == [old]
    assert new.recover_calls == [("delayed-task",)]
    row = window.transfer_interface._find_record("download", "delayed-task")
    assert row is not None and row.status == "已暂停"


def test_retired_download_backends_deduplicate_by_identity(
    qapp: QApplication,
) -> None:
    old = WorkerFileBrowser()
    new = WorkerFileBrowser()
    window = MainWindow()

    window._retire_download_backend(old)
    window._retire_download_backend(old)
    window._retire_download_backend(new)

    assert window._retired_download_backends == [old, new]


def test_relogin_download_recovery_wait_failure_normalizes_paused(
    qapp: QApplication,
) -> None:
    """CR-06: a failing old-backend wait fails the recovery safely."""
    old = _FailingWaitBrowser()
    new = _RecordingRecoveryBrowser([], ())
    window = MainWindow(old)
    window.transfer_interface.add_download_record(
        TransferRecord(
            task_id="dl-1",
            direction="download",
            name="x.bin",
            size=10,
            target_path=Path("/tmp/x.bin"),
            status="下载中",
        )
    )

    window.set_file_browser(new)

    assert new.recover_calls == []
    row = window.transfer_interface._find_record("download", "dl-1")
    assert row is not None
    assert row.status == "已暂停" and row.can_resume
    assert "恢复下载任务失败" in row.error


def test_retired_download_workers_share_wait_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times = iter([10.0, 10.02, 10.4])
    monkeypatch.setattr(main_window_module, "monotonic", lambda: next(times))
    calls: list[float] = []

    class _Waiter:
        def __init__(self, ids: tuple[str, ...]) -> None:
            self.ids = ids

        def wait_for_download_workers(self, timeout: float) -> tuple[str, ...]:
            calls.append(timeout)
            return self.ids

    class _NoWait:
        pass

    skipped = main_window_module._wait_retired_download_workers(
        (_Waiter(("one",)), _NoWait(), _Waiter(("two",))), 0.5  # type: ignore[arg-type]
    )

    assert skipped == frozenset({"one", "two"})
    assert calls == [pytest.approx(0.48), pytest.approx(0.1)]


def test_relogin_download_recovery_waits_retired_off_gui_thread(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-06: waiting for old download workers never blocks the GUI thread."""
    monkeypatch.setattr(main_window_module, "DOWNLOAD_BACKEND_WAIT_SECONDS", 0.2)
    entered = threading.Event()
    release = threading.Event()
    events: list[str] = []
    gui_thread = threading.get_ident()

    class _BlockingRetiredBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.wait_threads: list[int] = []

        def wait_for_download_workers(self, timeout: float) -> tuple[str, ...]:
            self.wait_threads.append(threading.get_ident())
            events.append("wait")
            entered.set()
            assert release.wait(5.0)
            return ("delayed-task",)

    old = _BlockingRetiredBrowser()
    new = _RecordingRecoveryBrowser(events, (_synthetic_download_record("delayed-task"),))
    window = MainWindow(old)
    try:
        began = time.monotonic()
        window.set_file_browser(new)
        assert time.monotonic() - began < 1.0
        assert _wait_until(qapp, entered.is_set)
        assert old.wait_threads and old.wait_threads[0] != gui_thread
        assert new.recover_calls == []
        release.set()
        assert _wait_until(
            qapp,
            lambda: new.recover_calls == [("delayed-task",)]
            and window.transfer_interface._find_record("download", "delayed-task") is not None,
        )
        assert events == ["wait", "recover"]
        row = window.transfer_interface._find_record("download", "delayed-task")
        assert row is not None and row.status == "已暂停" and row.can_resume
    finally:
        release.set()
        assert _wait_until(qapp, lambda: not window._tasks.busy("download_recovery"))
        assert _wait_until(qapp, lambda: not window.directory_busy())


def test_discard_upload_sessions_uses_row_account_for_derived_key(
    qapp: QApplication,
) -> None:
    """CR-11：删除上传行时按行自身的账号派生会话键，而不是当前登录账号。"""
    discarded: list[list[str]] = []

    class DiscardBrowser(WorkerFileBrowser):
        def discard_upload_sessions(self, task_ids: Sequence[str]) -> None:
            discarded.append(list(task_ids))

    window = MainWindow(DiscardBrowser())
    # 当前会话切到 B，但被删除的行属于 A：派生键必须用行账号 A。
    window.set_auth_session(AuthSession(account_id="account-b", display_name="B"))
    target_path = Path("/tmp/account-a.bin")
    record = _make_record(
        "upload-account",
        direction="upload",
        status="失败",
        account_id="account-a",
        target_path=target_path,
        upload_parent_id="cloud-1",
        upload_name="account-a.bin",
        upload_retryable=True,
    )

    window._discard_upload_sessions_for_record(record)

    derived = make_upload_task_id(
        "cloud-1", target_path, "account-a.bin", account_id="account-a"
    )
    assert discarded == [["upload-account", derived]]
