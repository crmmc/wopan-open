"""Test doubles shared by the T09 file-view identity tests."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QDialog

from openwopan.ui.main_window import FILE_COL_NAME, MainWindow
from openwopan.ui.target_folder_dialog import TargetEntry
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanItem, WopanItemKind, WopanRecycleItem


class FakeMenu:
    """Capture menu item callbacks without entering a modal Qt event loop."""

    instances: list[FakeMenu] = []

    def __init__(self, parent: object | None = None) -> None:
        self._actions: list[object] = []
        type(self).instances.append(self)

    def addAction(self, *args: object) -> None:
        if len(args) == 1 and not isinstance(args[0], str):
            self._actions.append(args[0])
            return
        action = SimpleNamespace(text=(lambda text: lambda: text)(args[0]))
        if len(args) > 1 and callable(args[1]):
            action.trigger = args[1]
        self._actions.append(action)

    def actions(self) -> list[object]:
        return list(self._actions)

    def exec(self, *args: object) -> None:
        return None


class _Signal:
    def connect(self, callback: object) -> None:
        pass


def dialog_type(on_exec: Callable[[], None]) -> type:
    """Build a modal-dialog double that runs ``on_exec`` while confirming."""

    class _Dialog:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.directory_requested = _Signal()
            self.create_folder_requested = _Signal()

        def start_browse(self) -> None:
            pass

        def current_target(self) -> TargetEntry:
            return TargetEntry("target-folder", "Target")

        def exec(self) -> int:
            on_exec()
            return int(QDialog.DialogCode.Accepted)

        def deleteLater(self) -> None:
            pass

    return _Dialog


def name_dialog_type(on_exec: Callable[[], None], name: str) -> type:
    """Build a rename dialog double that mutates state before accepting."""

    class _NameDialog:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def exec(self) -> int:
            on_exec()
            return int(QDialog.DialogCode.Accepted)

        def name_text(self) -> str:
            return name

        def deleteLater(self) -> None:
            pass

    return _NameDialog


def file_dialog_type(on_exec: Callable[[], None], target: Path) -> type:
    """Build a save-file dialog double that mutates state before returning."""

    class _FileDialog:
        @staticmethod
        def getSaveFileName(*args: object) -> tuple[str, str]:
            on_exec()
            return (str(target), "")

    return _FileDialog


def delete_menu_action(window: Any, monkeypatch: Any, row: int) -> Any:
    """Open the file context menu at ``row`` and return its delete action."""
    import openwopan.ui.main_window as main_window_module

    monkeypatch.setattr(main_window_module, "QMenu", FakeMenu)
    table = window.file_interface.file_table
    monkeypatch.setattr(table, "rowAt", lambda y: row)
    window.open_file_context_menu(QPoint(1, 1))
    return next(
        action for action in FakeMenu.instances[-1].actions() if action.text() == "删除"
    )


def record_downloads(browser: Any, monkeypatch: Any) -> list[tuple[str, str | None]]:
    """Record the exact item identities reaching the browser download boundary."""
    submitted: list[tuple[str, str | None]] = []
    original = browser.download_file

    def download(
        item: WopanItem, local_path: Path, *args: object, **kwargs: object
    ) -> object:
        submitted.append((item.item_id, item.download_id))
        return original(item, local_path, *args, **kwargs)

    monkeypatch.setattr(browser, "download_file", download)
    return submitted


def item(
    item_id: str,
    name: str,
    *,
    kind: WopanItemKind = WopanItemKind.FILE,
    download_id: str | None = None,
    size: int | None = None,
) -> WopanItem:
    return WopanItem(
        item_id=item_id,
        name=name,
        kind=kind,
        parent_id=ROOT_DIRECTORY_ID,
        download_id=download_id,
        size=size,
    )


def items() -> list[WopanItem]:
    return [
        item("folder-b", "Zed", kind=WopanItemKind.FOLDER),
        item("file-a", "b.txt", download_id="fid-a", size=999),
        item("file-b", "A.txt", download_id="fid-b", size=1_000_000),
        item("file-c", "报告.pdf", download_id="fid-c", size=2048),
        item("folder-a", "alpha", kind=WopanItemKind.FOLDER),
    ]


def recycle_item(delete_no: str, name: str) -> WopanRecycleItem:
    return WopanRecycleItem(
        delete_no=delete_no,
        item_id=f"item-{delete_no}",
        name=name,
        kind=WopanItemKind.FILE,
        size=1,
    )


def search_item(item_id: str, name: str, parent_id: str) -> WopanItem:
    return WopanItem(
        item_id=item_id,
        name=name,
        kind=WopanItemKind.FILE,
        parent_id=parent_id,
        download_id=f"fid-{item_id}",
        size=1024,
    )


def tenk_items() -> list[WopanItem]:
    return [
        item(
            f"f-{index}",
            f"file-{index:05d}.bin",
            download_id=f"fid-{index}",
            size=index * 7919,
        )
        for index in range(10_000)
    ]


def remaining_ids(browser: Any) -> set[str]:
    return {entry.item_id for entry in browser.items_by_parent[ROOT_DIRECTORY_ID]}


def sort_desc(window: MainWindow, column: int = FILE_COL_NAME) -> None:
    for _ in range(2):
        window.file_interface._on_table_header_clicked(column)
