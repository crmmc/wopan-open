"""T09: shared cells, identity-resolved file-view targets, 10k render guard."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from file_view_doubles import (
    delete_menu_action,
    dialog_type,
    file_dialog_type,
    item,
    items,
    record_downloads,
    recycle_item,
    remaining_ids,
    sort_desc,
    tenk_items,
)
from PySide6.QtWidgets import QApplication, QTableWidget
from test_main_window_workers import WorkerFileBrowser

import openwopan.ui.main_window as main_window_module
import openwopan.ui.recycle_interface as recycle_module
from openwopan.storage.settings import AppSettings
from openwopan.ui.main_window import (
    FILE_COL_NAME,
    FILE_COL_SIZE,
    FILE_TYPE_FILTER_FOLDERS,
    MainWindow,
)
from openwopan.ui.recycle_interface import COL_NAME, RecycleInterface
from openwopan.ui.table_cells import (
    IDENTITY_ROLE,
    RIGHT_ALIGNMENT,
    make_list_item,
    make_table_item,
    set_row_cells,
)
from openwopan.ui.target_folder_dialog import TargetEntry
from openwopan.wopan.client import ROOT_DIRECTORY_ID

TIMING_INSTRUMENTED = sys.gettrace() is not None
# 200ms 预算由 tools/benchmark_desktop.py --scenario tenk-rows 在独立子进程中强制，
# 本用例只防数量级回归（修复前的二次方列宽问题在这个规模是 20 秒以上）。
INITIAL_RENDER_REGRESSION_MS = 2000.0


@pytest.fixture(autouse=True)
def _sync_threads(sync_threads: None) -> None:
    """Run window workers synchronously for deterministic identity assertions."""


@pytest.fixture
def browser() -> WorkerFileBrowser:
    browser = WorkerFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = items()
    return browser


@pytest.fixture
def window(
    qapp: QApplication, browser: WorkerFileBrowser, tmp_path: Path
) -> Iterator[MainWindow]:
    window = MainWindow(
        browser, settings=AppSettings(default_download_path=tmp_path / "downloads")
    )
    window.resize(900, 600)
    window.show()
    window.refresh_current_directory()
    qapp.processEvents()
    yield window
    window._closing = True
    window.close()


def test_shared_cell_helpers_keep_text_identity_alignment_tooltip(
    qapp: QApplication,
) -> None:
    table = QTableWidget(1, 3)
    set_row_cells(
        table, 0, ("one", "two", "three"), identity="row-1",
        right_columns=frozenset({1, 2}), tooltips={0: "tip-one"},
    )
    assert [table.item(0, c).text() for c in range(3)] == ["one", "two", "three"]
    assert [table.item(0, c).data(IDENTITY_ROLE) for c in range(3)] == ["row-1"] * 3
    assert table.item(0, 0).textAlignment() != RIGHT_ALIGNMENT
    assert table.item(0, 1).textAlignment() == RIGHT_ALIGNMENT == table.item(0, 2).textAlignment()
    assert table.item(0, 0).toolTip() == "tip-one"
    cell = make_table_item("cell", identity="id-2", right_aligned=True, tooltip="tip")
    assert (cell.text(), cell.data(IDENTITY_ROLE), cell.toolTip()) == ("cell", "id-2", "tip")
    assert cell.textAlignment() == RIGHT_ALIGNMENT
    entry = TargetEntry("folder-9", "Docs")
    list_item = make_list_item("Docs", data=entry)
    assert (list_item.text(), list_item.data(IDENTITY_ROLE)) == ("Docs", entry)


def test_sort_filter_clear_selection_and_actions_follow_identity(
    window: MainWindow, browser: WorkerFileBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_window_module, "MessageBox", dialog_type(lambda: None))
    table = window.file_interface.file_table
    table.selectRow(1)
    window.file_interface._on_table_header_clicked(FILE_COL_NAME)
    names = [table.item(row, 0).text() for row in range(table.rowCount())]
    assert names == ["A.txt", "alpha", "b.txt", "Zed", "报告.pdf"]
    assert window.selected_rows() == []
    window.file_interface._on_table_header_clicked(FILE_COL_NAME)
    assert table.item(2, 0).data(IDENTITY_ROLE) == "file-a"
    table.selectRow(2)
    window.file_interface._delete_selected_row()
    assert remaining_ids(browser) == {"folder-b", "file-b", "file-c", "folder-a"}
    table.selectRow(0)
    window.file_interface.type_filter_combo.setCurrentText(FILE_TYPE_FILTER_FOLDERS)
    assert window.selected_rows() == []
    assert [table.item(row, 0).text() for row in range(table.rowCount())] == ["Zed", "alpha"]
    table.selectRow(1)
    window.file_interface._delete_selected_row()
    assert remaining_ids(browser) == {"folder-b", "file-b", "file-c"}


def test_delete_confirmation_freezes_selected_item_identity(
    window: MainWindow, browser: WorkerFileBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        main_window_module, "MessageBox", dialog_type(lambda: sort_desc(window))
    )
    window.prompt_delete_item(1)
    assert remaining_ids(browser) == {"folder-b", "file-b", "file-c", "folder-a"}


def test_save_dialog_reorder_keeps_confirmed_download_identity(
    window: MainWindow,
    browser: WorkerFileBrowser,
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window._settings = AppSettings(
        default_download_path=tmp_path / "downloads", ask_download_location=True
    )
    browser.items_by_parent[ROOT_DIRECTORY_ID] = [
        item("dup-a", "b.txt", download_id="fid-a", size=1),
        item("dup-b", "b.txt", download_id="fid-b", size=1000),
    ]
    window.refresh_current_directory(force=True)
    sort_desc(window, FILE_COL_SIZE)  # descending: dup-b, dup-a
    table = window.file_interface.file_table
    assert table.item(1, 0).data(IDENTITY_ROLE) == "dup-a"
    submitted = record_downloads(browser, monkeypatch)

    def reorder() -> None:
        window.file_interface._on_table_header_clicked(FILE_COL_SIZE)  # source order again

    monkeypatch.setattr(
        main_window_module, "QFileDialog", file_dialog_type(reorder, tmp_path / "saved.txt")
    )
    window.prompt_download_item(1)
    qapp.processEvents()
    assert submitted == [("dup-a", "fid-a")]


def test_save_dialog_filter_keeps_confirmed_download_identity(
    window: MainWindow, browser: WorkerFileBrowser, qapp: QApplication,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window._settings = AppSettings(
        default_download_path=tmp_path / "downloads", ask_download_location=True
    )
    sort_desc(window)
    submitted = record_downloads(browser, monkeypatch)

    def filter_folders() -> None:
        window.file_interface.type_filter_combo.setCurrentText(FILE_TYPE_FILTER_FOLDERS)

    monkeypatch.setattr(
        main_window_module,
        "QFileDialog",
        file_dialog_type(filter_folders, tmp_path / "saved.txt"),
    )
    window.prompt_download_item(2)  # descending row 2 = b.txt (file-a)
    qapp.processEvents()
    assert submitted == [("file-a", "fid-a")]


@pytest.mark.parametrize(
    ("prompt_method", "moved"),
    [("prompt_move_item", True), ("prompt_copy_item", False)],
)
def test_transfer_target_dialog_freezes_item_identity(
    window: MainWindow,
    browser: WorkerFileBrowser,
    monkeypatch: pytest.MonkeyPatch,
    prompt_method: str,
    moved: bool,
) -> None:
    browser.items_by_parent["target-folder"] = []
    sort_desc(window)

    def change_view() -> None:
        window.file_interface.type_filter_combo.setCurrentText(FILE_TYPE_FILTER_FOLDERS)

    monkeypatch.setattr(main_window_module, "TargetFolderDialog", dialog_type(change_view))
    getattr(window, prompt_method)(2)
    if moved:
        assert [entry.item_id for entry in browser.items_by_parent["target-folder"]] == ["file-a"]
    else:
        assert browser.copied_items == [("file-a", "target-folder")]


def test_context_menu_action_resolves_identity_after_reorder(
    window: MainWindow, browser: WorkerFileBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_window_module, "MessageBox", dialog_type(lambda: None))
    action = delete_menu_action(window, monkeypatch, 1)
    sort_desc(window)
    action.trigger()
    assert remaining_ids(browser) == {"folder-b", "file-b", "file-c", "folder-a"}


def test_context_menu_action_cancels_when_item_hidden_by_filter(
    window: MainWindow, browser: WorkerFileBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = delete_menu_action(window, monkeypatch, 1)
    window.file_interface.type_filter_combo.setCurrentText(FILE_TYPE_FILTER_FOLDERS)
    action.trigger()
    assert len(remaining_ids(browser)) == 5
    assert "不在当前列表中" in window.status_message()


def test_recycle_actions_use_delete_no_identity_and_ignore_empty(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    interface = RecycleInterface()
    entries = [recycle_item("d-1", "b.txt"), recycle_item("d-2", "a.txt"),
               recycle_item("d-3", "c.txt")]
    interface.render_items(entries)
    interface._on_header_section_clicked(COL_NAME)
    interface.item_table.selectRow(0)
    monkeypatch.setattr(
        recycle_module, "MessageBox",
        dialog_type(lambda: interface.render_items(entries[::-1])),
    )
    purged: list[object] = []
    restored: list[object] = []
    interface.purge_requested.connect(purged.append)
    interface.restore_requested.connect(restored.append)
    interface.purge_button.click()
    interface.item_table.selectRow(2)
    interface.restore_button.click()
    assert (purged, restored) == ([("d-2",)], [("d-3",)])
    interface.item_table.clearSelection()
    interface.restore_button.click()
    interface.purge_button.click()
    assert (purged, restored) == ([("d-2",)], [("d-3",)])
    emitted: list[bool] = []
    interface.empty_requested.connect(lambda: emitted.append(True))
    interface.render_items([])
    interface._on_empty_clicked()
    assert emitted == []


def test_upload_drop_freezes_parent_directory_at_drop(
    window: MainWindow,
    browser: WorkerFileBrowser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_path = tmp_path / "drop.txt"
    local_path.write_text("content")
    original_scan = main_window_module.scan_upload_inputs

    def scan(paths: tuple[Path, ...]) -> object:
        window._breadcrumb.append(main_window_module.BreadcrumbEntry("folder-1", "Folder"))
        return original_scan(paths)

    monkeypatch.setattr(main_window_module, "scan_upload_inputs", scan)
    worker_cls = main_window_module.UploadScanWorker
    monkeypatch.setattr(worker_cls, "moveToThread", lambda self, t: None)
    window.handle_upload_drop((local_path,))
    assert (browser.uploaded_files, window.transfer_interface.upload_records) == ([], [])
    assert window.status_message() == "目录已变化，请重新提交上传任务"


def test_tenk_file_table_initial_render_has_no_quadratic_regression(
    window: MainWindow, qapp: QApplication
) -> None:
    window._items = tenk_items()
    started = time.perf_counter()
    window._render_items()
    qapp.processEvents()
    elapsed = (time.perf_counter() - started) * 1000
    print(f"tenk_initial_render_ms={elapsed:.1f}")
    table = window.file_interface.file_table
    assert table.rowCount() == 10_000
    assert table.item(9_999, 0).data(IDENTITY_ROLE) == "f-9999"
    if not TIMING_INSTRUMENTED:
        assert elapsed <= INITIAL_RENDER_REGRESSION_MS
