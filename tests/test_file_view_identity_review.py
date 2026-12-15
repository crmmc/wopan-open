"""T09 review: reorder-safe target/search/rename identity and failure feedback."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import SyncQThread
from file_view_doubles import (
    FakeMenu,
    dialog_type,
    items,
    name_dialog_type,
    remaining_ids,
    search_item,
    sort_desc,
)
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from test_main_window_workers import WorkerFileBrowser

import openwopan.ui.main_window as main_window_module
import openwopan.ui.search_window as search_module
from openwopan.app.file_browser import FileBrowserError
from openwopan.storage.settings import AppSettings
from openwopan.ui.main_window import MainWindow
from openwopan.ui.search_window import COL_SEARCH_NAME, SearchResultsWindow
from openwopan.ui.table_cells import IDENTITY_ROLE
from openwopan.ui.target_folder_dialog import TargetEntry, TargetFolderDialog
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanItem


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


@pytest.fixture
def search_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(search_module, "QThread", SyncQThread)
    for worker_cls in (search_module._PageWorker, search_module._ResolveWorker):
        monkeypatch.setattr(worker_cls, "moveToThread", lambda self, thread: None)


def test_target_dialog_tracks_target_by_item_identity(qapp: QApplication) -> None:
    root = TargetEntry("root", "全部文件")
    a, b, c = TargetEntry("a", "A"), TargetEntry("b", "B"), TargetEntry("c", "C")
    dialog = TargetFolderDialog("move", root, [a, b])
    dialog._folder_list.itemClicked.emit(dialog._folder_list.item(0))
    assert dialog.current_target() == a
    dialog.show_entries([b, a])
    assert dialog.current_target() == a
    assert dialog._folder_list.currentItem().data(IDENTITY_ROLE) == a
    dialog.show_entries([b])
    assert dialog.current_target() == root
    dialog.show_created_entry(b)
    dialog.show_entries([c, b, a])
    assert dialog.current_target() == b
    assert dialog._folder_list.currentItem().data(IDENTITY_ROLE) == b
    dialog.show_entries([])
    assert dialog.current_target() == root


def test_search_pagination_uses_result_identity_and_empty_is_noop(
    qapp: QApplication, search_threads: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = {
        1: [search_item(f"f-{index}", f"f{index}.txt", "p1") for index in range(50)],
        2: [search_item("tail", "tail.txt", "p2")],
    }
    paths = {
        "p1": [(ROOT_DIRECTORY_ID, "个人云")],
        "p2": [(ROOT_DIRECTORY_ID, "个人云"), ("p2", "P2")],
    }
    window = SearchResultsWindow(
        lambda keyword, page_no, size: list(pages.get(page_no, [])),
        lambda directory_id: list(paths.get(directory_id, [])),
    )
    window.start_search("f")
    window._on_table_scrolled(10**6)
    assert window.result_table.rowCount() == 51
    assert window.result_table.item(0, COL_SEARCH_NAME).data(IDENTITY_ROLE) == "f-0"
    tail_cell = window.result_table.item(50, COL_SEARCH_NAME)
    assert tail_cell.data(IDENTITY_ROLE) == "tail"
    jumps: list[object] = []
    downloads: list[WopanItem] = []
    window.jump_requested.connect(
        lambda ids, names, select: jumps.append((tuple(ids), tuple(names), select))
    )
    window.download_requested.connect(downloads.append)
    window._on_item_double_clicked(tail_cell)
    assert jumps == [((ROOT_DIRECTORY_ID, "p2"), ("个人云", "P2"), "tail")]
    monkeypatch.setattr(search_module, "QMenu", FakeMenu)
    monkeypatch.setattr(window.result_table, "rowAt", lambda y: 50)
    monkeypatch.setattr(
        window.result_table, "viewport",
        lambda: SimpleNamespace(mapToGlobal=lambda p: None),
    )
    window._open_result_context_menu(SimpleNamespace(y=lambda: 0))
    FakeMenu.instances[-1].actions()[0].trigger()
    assert [(entry.item_id, entry.download_id) for entry in downloads] == [("tail", "fid-tail")]
    pages.clear()
    window.start_search("missing")
    assert window.result_table.rowCount() == 0
    window._on_item_double_clicked(SimpleNamespace(row=lambda: 0))
    assert (len(jumps), len(downloads)) == (1, 1)


def test_search_sorted_results_resolve_by_cell_identity(
    qapp: QApplication, search_threads: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = {
        1: [
            search_item("file-b", "b.txt", "p1"),
            search_item("file-a", "a.txt", "p1"),
        ]
    }
    paths = {"p1": [(ROOT_DIRECTORY_ID, "个人云"), ("p1", "P1")]}
    window = SearchResultsWindow(
        lambda keyword, page_no, size: list(pages.get(page_no, [])),
        lambda directory_id: list(paths.get(directory_id, [])),
    )
    window.start_search("f")
    window.result_table.sortItems(COL_SEARCH_NAME, Qt.SortOrder.AscendingOrder)
    first = window.result_table.item(0, COL_SEARCH_NAME)
    assert (first.text(), first.data(IDENTITY_ROLE)) == ("a.txt", "file-a")
    jumps: list[object] = []
    downloads: list[WopanItem] = []
    window.jump_requested.connect(
        lambda ids, names, select: jumps.append((tuple(ids), tuple(names), select))
    )
    window.download_requested.connect(downloads.append)
    window._on_item_double_clicked(first)
    assert jumps == [((ROOT_DIRECTORY_ID, "p1"), ("个人云", "P1"), "file-a")]
    monkeypatch.setattr(search_module, "QMenu", FakeMenu)
    monkeypatch.setattr(window.result_table, "rowAt", lambda y: 0)
    monkeypatch.setattr(
        window.result_table, "viewport",
        lambda: SimpleNamespace(mapToGlobal=lambda p: None),
    )
    window._open_result_context_menu(SimpleNamespace(y=lambda: 0))
    FakeMenu.instances[-1].actions()[0].trigger()
    assert [(entry.item_id, entry.download_id) for entry in downloads] == [
        ("file-a", "fid-file-a")
    ]


def test_rename_confirmation_freezes_item_identity(
    window: MainWindow, browser: WorkerFileBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        main_window_module,
        "NameInputDialog",
        name_dialog_type(lambda: sort_desc(window), "renamed.txt"),
    )
    window.prompt_rename_item(1)  # source row 1 = b.txt (file-a)
    names = {entry.item_id: entry.name for entry in browser.items_by_parent[ROOT_DIRECTORY_ID]}
    assert names["file-a"] == "renamed.txt"
    assert names["folder-b"] == "Zed"


def test_rename_confirmation_cancels_when_item_disappears(
    window: MainWindow, browser: WorkerFileBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def rename(entry: WopanItem, new_name: str) -> None:
        calls.append(entry.item_id)

    def remove_target() -> None:
        window._items = [entry for entry in window._items if entry.item_id != "file-a"]

    monkeypatch.setattr(browser, "rename_item", rename)
    monkeypatch.setattr(
        main_window_module, "NameInputDialog", name_dialog_type(remove_target, "renamed.txt")
    )
    window.prompt_rename_item(1)
    assert calls == []
    assert "不在当前列表中" in window.status_message()


def test_rename_backend_missing_object_reports_failure(
    window: MainWindow, browser: WorkerFileBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[str] = []

    def rename(entry: WopanItem, new_name: str) -> None:
        attempts.append(entry.item_id)
        raise FileBrowserError("对象不存在")

    monkeypatch.setattr(browser, "rename_item", rename)
    monkeypatch.setattr(
        main_window_module,
        "NameInputDialog",
        name_dialog_type(lambda: sort_desc(window), "renamed.txt"),
    )
    window.prompt_rename_item(1)
    assert attempts == ["file-a"]
    assert window.status_message() == "重命名失败：对象不存在"
    assert remaining_ids(browser) == {"folder-b", "file-a", "file-b", "file-c", "folder-a"}


def test_delete_backend_missing_object_reports_failure(
    window: MainWindow, browser: WorkerFileBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[tuple[str, ...]] = []

    def delete(entries: Sequence[WopanItem]) -> None:
        attempts.append(tuple(entry.item_id for entry in entries))
        raise FileBrowserError("对象不存在")

    monkeypatch.setattr(browser, "delete_items", delete)
    monkeypatch.setattr(
        main_window_module, "MessageBox", dialog_type(lambda: sort_desc(window))
    )
    window.prompt_delete_item(1)
    assert attempts == [("file-a",)]
    assert window.status_message() == "删除失败：对象不存在"
    assert remaining_ids(browser) == {"folder-b", "file-a", "file-b", "file-c", "folder-a"}


def test_move_backend_missing_object_reports_failure(
    window: MainWindow, browser: WorkerFileBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser.items_by_parent["target-folder"] = []
    attempts: list[tuple[str, ...]] = []

    def move(entries: Sequence[WopanItem], target_id: str) -> None:
        attempts.append(tuple(entry.item_id for entry in entries))
        raise FileBrowserError("对象不存在")

    monkeypatch.setattr(browser, "move_items", move)
    monkeypatch.setattr(
        main_window_module, "TargetFolderDialog", dialog_type(lambda: sort_desc(window))
    )
    window.prompt_move_item(1)
    assert attempts == [("file-a",)]
    assert window.status_message() == "移动失败：对象不存在"
    assert remaining_ids(browser) == {"folder-b", "file-a", "file-b", "file-c", "folder-a"}
