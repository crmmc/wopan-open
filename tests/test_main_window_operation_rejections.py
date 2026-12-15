"""T10 close-token rejection: stopped runner rejects new window operations cleanly."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from lifecycle_doubles import FakeLifecycleBrowser
from PySide6.QtWidgets import QApplication

import openwopan.ui.main_window as main_window_module
from openwopan.tasks.upload import FolderUploadJob
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.models import WopanItem, WopanItemKind


class _OperationBrowser(FakeLifecycleBrowser):
    def __init__(self, items: tuple[WopanItem, ...] = ()) -> None:
        super().__init__(items)
        self.operations: list[str] = []

    def create_folder(
        self, parent_id: str, name: str, *, reuse_existing: bool = False
    ) -> WopanItem:
        self.operations.append("create")
        return WopanItem(item_id="new", name=name, kind=WopanItemKind.FOLDER)

    def rename_item(self, item: WopanItem, new_name: str) -> None:
        self.operations.append("rename")

    def delete_items(self, items: object) -> None:
        self.operations.append("delete")

    def move_items(self, items: object, target_parent_id: str) -> None:
        self.operations.append("move")

    def copy_items(self, items: object, target_parent_id: str) -> None:
        self.operations.append("copy")

    def prepare_folder_upload(
        self,
        parent_id: str,
        local_root: Path,
        *,
        root_name: str | None = None,
        cancel_requested: object = None,
        merge: bool = False,
    ) -> FolderUploadJob:
        raise AssertionError("prepare_folder_upload must not run after stop_accepting")

    def submit_download(self, item: WopanItem, local_path: Path) -> str:
        self.operations.append("submit_download")
        return "submitted-download"


def _item() -> WopanItem:
    return WopanItem(
        item_id="f1",
        name="a.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-f1",
    )


@pytest.fixture
def _browser_window(qapp: QApplication, sync_threads: None) -> MainWindow:
    browser = _OperationBrowser(items=(_item(),))
    window = MainWindow()
    window.set_file_browser(browser)
    assert [item.item_id for item in window.displayed_items()] == ["f1"]
    return window


def test_stopped_runner_rejects_folder_and_file_operations(
    _browser_window: MainWindow,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    caplog.set_level(logging.DEBUG, logger=main_window_module.LOGGER.name)
    window = _browser_window
    window._tasks.stop_accepting()

    window.create_folder_with_name("new-folder")
    assert window._create_parent_id is None
    assert window._create_folder_name is None
    assert "main_window.create_folder.rejected_closing" in caplog.text

    window.rename_displayed_item(0, "renamed.txt")
    assert window._rename_parent_id is None

    window.delete_displayed_items([0])
    assert window._delete_parent_ids == ()
    assert window.file_interface._operation_busy_count == 0

    window.move_displayed_items([0], "target-dir")
    assert window._move_parent_ids == ()
    assert window.file_interface._operation_busy_count == 0

    window.copy_displayed_items([0], "target-dir")
    assert window._copy_target_id is None
    assert window.file_interface._operation_busy_count == 0


def test_stopped_runner_rejects_transfer_starts_and_cleans_state(
    _browser_window: MainWindow, tmp_path: Path
) -> None:
    window = _browser_window
    item = _item()
    window._tasks.stop_accepting()

    window.handle_upload_drop((tmp_path / "drop.bin",))
    assert window._upload_scan_parent_id is None

    window.upload_folder_to_current_directory(tmp_path / "folder", root_name="Root")
    assert window._folder_prepare_cancel is None
    assert window._folder_upload_record_id is None
    assert window._folder_upload_target_dir_id is None

    target = tmp_path / "out.bin"
    window._submit_resolved_download_items([(item, target)], run_in_background=True)
    assert window._download_reserved_targets == set()

    window._start_download_task(item, target, "download-task")
    assert window._download_controls == {}
    assert window._download_items_by_task == {}
    assert window._download_item is None
    assert window._download_task_id is None
