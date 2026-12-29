from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QAbstractItemView, QApplication, QDialog, QFrame
from qfluentwidgets import TableWidget
from upload_engine_double import EngineBackedUploads

import openwopan.ui.main_window as main_window_module
import openwopan.ui.transfer_table as transfer_table_module
from openwopan.app.file_browser import FileBrowserError, FileBrowserLoginRequiredError
from openwopan.auth.session import AuthSession
from openwopan.storage.settings import AppSettings, load_app_settings
from openwopan.tasks.scheduler import DownloadTaskEvent
from openwopan.tasks.transfer_record import TransferRecord
from openwopan.ui.main_window import (
    DOWNLOAD_STATUS_FILTERS,
    FILE_COL_KIND,
    FILE_COL_NAME,
    FILE_COL_SIZE,
    FILE_SPLITTER_STRETCH_FACTORS,
    FILE_TYPE_FILTER_ALL,
    FILE_TYPE_FILTER_FILES,
    FILE_TYPE_FILTER_FOLDERS,
    MAIN_WINDOW_MINIMUM_SIZE,
    ROOT_DISPLAY_NAME,
    TRANSFER_COL_ACTION,
    TRANSFER_COL_NAME,
    TRANSFER_COL_PROGRESS,
    TRANSFER_COL_SIZE,
    TRANSFER_COL_SPEED,
    TRANSFER_COL_STATUS,
    TRANSFER_TABLE_HEADERS,
    UPLOAD_STATUS_FILTERS,
    MainWindow,
    TransferInterface,
)
from openwopan.ui.table_view import NO_MATCH_TEXT
from openwopan.ui.target_folder_dialog import TargetEntry, TargetFolderDialog
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanCloudUsage, WopanItem, WopanItemKind, WopanRecycleItem


@pytest.fixture(autouse=True)
def _sync_main_window_threads(sync_threads: None) -> None:
    """Keep legacy synchronous MainWindow assertions deterministic."""


def _set_task_busy(window: MainWindow, tag: str) -> None:
    window._tasks._entries[(tag, None)] = SimpleNamespace(tag=tag, key=None)


def _clear_task_busy(window: MainWindow, tag: str) -> None:
    window._tasks._entries.pop((tag, None), None)


class FakeFileBrowser(EngineBackedUploads):
    def __init__(self) -> None:
        self.requested_parent_ids: list[str] = []
        self.created_folders: list[tuple[str, str]] = []
        self.renamed_items: list[tuple[str, str]] = []
        self.deleted_items: list[str] = []
        self.moved_items: list[tuple[str, str]] = []
        self.copied_items: list[tuple[str, str]] = []
        self.downloaded_items: list[tuple[str, Path]] = []
        self._download_event_callback: Callable[[DownloadTaskEvent], None] | None = None
        self._download_sequence = 0
        self.uploaded_files: list[tuple[str, Path]] = []
        self.usage_account_ids: list[str] = []
        self.listed_recycle_bin = False
        self.recycle_items: list[WopanRecycleItem] = []
        self.restored_delete_nos: list[tuple[str, ...]] = []
        self.purged_delete_nos: list[tuple[str, ...]] = []
        self.emptied_recycle_bin = False
        self._init_uploads()
        self.items_by_parent = {
            ROOT_DIRECTORY_ID: [
                WopanItem(
                    item_id="folder-1",
                    name="Folder",
                    kind=WopanItemKind.FOLDER,
                    parent_id=ROOT_DIRECTORY_ID,
                    updated_at=datetime(2026, 6, 26, 1, 2, 3),
                ),
                WopanItem(
                    item_id="file-1",
                    name="report.txt",
                    kind=WopanItemKind.FILE,
                    parent_id=ROOT_DIRECTORY_ID,
                    file_type="4",
                    download_id="fid-1",
                    size=2048,
                    updated_at=datetime(2026, 6, 26, 11, 22, 33),
                ),
            ],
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
        self.created_folders.append((parent_id, name))
        created = WopanItem(
            item_id="created-folder",
            name=name,
            kind=WopanItemKind.FOLDER,
            parent_id=parent_id,
        )
        self.items_by_parent[parent_id] = [*self.items_by_parent[parent_id], created]
        return created

    def rename_item(self, item: WopanItem, new_name: str) -> None:
        self.renamed_items.append((item.item_id, new_name))
        self.items_by_parent[item.parent_id or ROOT_DIRECTORY_ID] = [
            WopanItem(
                item_id=existing.item_id,
                name=new_name if existing.item_id == item.item_id else existing.name,
                kind=existing.kind,
                parent_id=existing.parent_id,
                file_type=existing.file_type,
                download_id=existing.download_id,
                size=existing.size,
                updated_at=existing.updated_at,
            )
            for existing in self.items_by_parent[item.parent_id or ROOT_DIRECTORY_ID]
        ]

    def delete_item(self, item: WopanItem) -> None:
        self.deleted_items.append(item.item_id)
        self.items_by_parent[item.parent_id or ROOT_DIRECTORY_ID] = [
            existing
            for existing in self.items_by_parent[item.parent_id or ROOT_DIRECTORY_ID]
            if existing.item_id != item.item_id
        ]

    def delete_items(self, items: Sequence[WopanItem]) -> None:
        for item in items:
            self.delete_item(item)

    def move_item(self, item: WopanItem, target_parent_id: str) -> None:
        self.moved_items.append((item.item_id, target_parent_id))
        self.delete_item(item)

    def move_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        for item in items:
            self.move_item(item, target_parent_id)

    def copy_item(self, item: WopanItem, target_parent_id: str) -> None:
        self.copied_items.append((item.item_id, target_parent_id))

    def copy_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        for item in items:
            self.copy_item(item, target_parent_id)

    def set_download_event_callback(
        self, callback: Callable[[DownloadTaskEvent], None] | None
    ) -> None:
        self._download_event_callback = callback

    def _emit_download_event(self, event: DownloadTaskEvent) -> None:
        if self._download_event_callback is not None:
            self._download_event_callback(event)

    def submit_download(self, item: WopanItem, local_path: Path) -> str:
        self._download_sequence += 1
        task_id = f"download-{self._download_sequence}"
        self.downloaded_items.append((item.item_id, local_path))
        self._emit_download_event(
            DownloadTaskEvent(
                task_id=task_id,
                status="已完成",
                bytes_done=item.size or 0,
                total_bytes=item.size,
            )
        )
        return task_id

    def upload_file(
        self,
        parent_id: str,
        local_path: Path,
        *,
        upload_name: str | None = None,
    ) -> WopanItem:
        self.uploaded_files.append((parent_id, local_path))
        effective_name = upload_name if upload_name is not None else local_path.name
        uploaded = WopanItem(
            item_id="uploaded-file",
            name=effective_name,
            kind=WopanItemKind.FILE,
            parent_id=parent_id,
            download_id="uploaded-fid",
            size=local_path.stat().st_size,
        )
        self.items_by_parent[parent_id] = [*self.items_by_parent[parent_id], uploaded]
        return uploaded

    def get_cloud_usage(self, account_id: str) -> WopanCloudUsage:
        self.usage_account_ids.append(account_id)
        return WopanCloudUsage(used_bytes=1024, total_bytes=2048)

    def list_recycle_items(self) -> list[WopanRecycleItem]:
        self.listed_recycle_bin = True
        return list(self.recycle_items)

    def restore_recycle_items(self, delete_nos: Sequence[str]) -> None:
        self.restored_delete_nos.append(tuple(delete_nos))

    def purge_recycle_items(self, delete_nos: Sequence[str]) -> None:
        self.purged_delete_nos.append(tuple(delete_nos))

    def empty_recycle_bin(self) -> None:
        self.emptied_recycle_bin = True


class LoginExpiredFileBrowser:
    def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def create_folder(self, parent_id: str, name: str) -> WopanItem:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def rename_item(self, item: WopanItem, new_name: str) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def delete_item(self, item: WopanItem) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def delete_items(self, items: Sequence[WopanItem]) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def move_item(self, item: WopanItem, target_parent_id: str) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def move_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def copy_item(self, item: WopanItem, target_parent_id: str) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def copy_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def upload_file(
        self,
        parent_id: str,
        local_path: Path,
        *,
        upload_name: str | None = None,
    ) -> WopanItem:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def get_cloud_usage(self, account_id: str) -> WopanCloudUsage:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def list_recycle_items(self) -> list[WopanRecycleItem]:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def restore_recycle_items(self, delete_nos: Sequence[str]) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def purge_recycle_items(self, delete_nos: Sequence[str]) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")

    def empty_recycle_bin(self) -> None:
        raise FileBrowserLoginRequiredError("登录已过期，请重新登录")


class FailingOperationFileBrowser(FakeFileBrowser):
    def rename_item(self, item: WopanItem, new_name: str) -> None:
        raise FileBrowserError("name exists")


class DelayedCreatedFolderBrowser(FakeFileBrowser):
    def create_folder(self, parent_id: str, name: str) -> WopanItem:
        self.created_folders.append((parent_id, name))
        return WopanItem(
            item_id="delayed-folder",
            name=name,
            kind=WopanItemKind.FOLDER,
            parent_id=parent_id,
        )


class DelayedUploadedFileBrowser(FakeFileBrowser):
    def upload_file(
        self,
        parent_id: str,
        local_path: Path,
        *,
        upload_name: str | None = None,
    ) -> WopanItem:
        self.uploaded_files.append((parent_id, local_path))
        return WopanItem(
            item_id="delayed-upload",
            name=upload_name if upload_name is not None else local_path.name,
            kind=WopanItemKind.FILE,
            parent_id=parent_id,
            download_id="delayed-fid",
            size=local_path.stat().st_size,
        )


class ProgressFileBrowser(FakeFileBrowser):
    def submit_download(self, item: WopanItem, local_path: Path) -> str:
        self._download_sequence += 1
        task_id = f"download-{self._download_sequence}"
        self.downloaded_items.append((item.item_id, local_path))
        self._emit_download_event(
            DownloadTaskEvent(
                task_id=task_id, status="下载中", bytes_done=1024, total_bytes=2048
            )
        )
        self._emit_download_event(
            DownloadTaskEvent(
                task_id=task_id, status="已完成", bytes_done=2048, total_bytes=2048
            )
        )
        return task_id


class FailingDownloadFileBrowser(FakeFileBrowser):
    def submit_download(self, item: WopanItem, local_path: Path) -> str:
        self._download_sequence += 1
        task_id = f"download-{self._download_sequence}"
        self.downloaded_items.append((item.item_id, local_path))
        self._emit_download_event(
            DownloadTaskEvent(task_id=task_id, status="失败", error="network down")
        )
        return task_id


def test_main_window_without_browser_shows_login_state(qapp: QApplication) -> None:
    window = MainWindow()

    assert window.current_directory_id() == ROOT_DIRECTORY_ID
    assert window.breadcrumb_names() == (ROOT_DISPLAY_NAME,)
    assert window.displayed_items() == ()
    assert window.status_message() == "请先登录"


def test_main_window_matches_sibling_file_layout_invariants(qapp: QApplication) -> None:
    window = MainWindow()
    file_interface = window.file_interface

    assert window.size().width() == 900
    assert window.size().height() == 600
    assert isinstance(file_interface.top_bar_frame, QFrame)
    assert file_interface.top_bar_frame.objectName() == "frame"
    assert isinstance(file_interface.breadcrumb_frame, QFrame)
    assert file_interface.breadcrumb_frame.objectName() == "frame"
    assert isinstance(file_interface.tree_frame, QFrame)
    assert file_interface.tree_frame.objectName() == "frame"
    assert isinstance(file_interface.list_frame, QFrame)
    assert file_interface.list_frame.objectName() == "listFrame"
    assert "border-radius: 5px" in file_interface.top_bar_frame.styleSheet()
    assert file_interface.tree_frame.minimumWidth() == 200
    assert FILE_SPLITTER_STRETCH_FACTORS == (1, 6)

    table = file_interface.file_table
    assert table.columnCount() == 3
    assert [table.horizontalHeaderItem(index).text() for index in range(3)] == [
        "名称",
        "类型",
        "大小",
    ]
    assert table.selectionMode() == QAbstractItemView.SelectionMode.ExtendedSelection

    assert file_interface.storage_card is not None
    assert not hasattr(file_interface, "storage_label")
    storage_top_layout = file_interface.storage_card.layout().itemAt(0).layout()
    assert storage_top_layout is not None
    assert storage_top_layout.itemAt(0).widget() is file_interface.storage_icon
    assert storage_top_layout.itemAt(1).widget() is file_interface.storage_value_label
    assert file_interface.storage_value_label.text() == "-- / --"
    assert file_interface.storage_progress_bar.value() == 0
    # 搜索框弹性宽度（140-200）而非固定宽：行宽不足时先压缩搜索框，
    # 保住动作按钮的完整文案（真机 2026-10-12）。
    assert file_interface.search_bar.minimumWidth() == 140
    assert file_interface.search_bar.maximumWidth() == 200
    assert not file_interface.upload_button_group.isEnabled()
    assert not file_interface.upload_file_action.isEnabled()
    assert not file_interface.upload_folder_action.isEnabled()
    assert not file_interface.download_button.isEnabled()
    assert window.account_interface.account_group.titleLabel.text() == "账户信息"
    assert window.setting_interface.startup_group.titleLabel.text() == "启动"
    assert window.setting_interface.transfer_group.titleLabel.text() == "传输设置"
    assert window.setting_interface.about_group.titleLabel.text() == "关于"
    assert window.setting_interface.viewportMargins().top() == 0
    assert "background: transparent" in window.setting_interface.styleSheet()


def test_main_window_starts_maximized(qapp: QApplication) -> None:
    """首次显示即最大化：三栏+多列表格在默认 900x600 下会挤成一团。

    构造期设置状态（而非在 controller 的 show() 处切换），登录流程的
    hide/show 不会重新强制最大化。
    """
    window = MainWindow()

    assert window.windowState() & Qt.WindowState.WindowMaximized


def test_file_action_bar_keeps_full_text_at_minimum_width(
    qapp: QApplication,
) -> None:
    """最小窗口宽度下动作按钮文案必须完整显示（真机 2026-10-12）。

    Qt 布局在行宽不足时会突破按钮最小宽度强压，"新建文件夹/上传文件"
    的文字与图标互相遮挡。搜索框已移入导航行（面包屑所在行空余充足），
    按钮行在最小宽度下必须仍有余量，任何可达宽度都不允许收起文字。
    """
    window = MainWindow()
    # FluentWindow 未显示时布局激活不传导到堆叠内容区（fi 恒为 100px），
    # 用 DontShowOnScreen 真实走一遍 show→resize 事件链。
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.setWindowState(Qt.WindowState.WindowNoState)
    window.show()
    qapp.processEvents()
    fi = window.file_interface

    # 低于最小宽度要被钳到 850：该宽度下按钮行必须完整容纳全部文案。
    window.resize(700, 600)
    qapp.processEvents()
    assert window.width() == 850
    assert fi.new_folder_button.text() == "新建文件夹"
    assert fi.upload_button.text() == "上传文件"
    assert fi.download_button.text() == "下载"
    assert fi.delete_button.text() == "删除"
    # 搜索框在导航行（按钮行不受其挤占），弹性宽度（140-200）吸收波动。
    assert fi.nav_bar_layout.indexOf(fi.search_bar) >= 0
    assert fi.action_bar_layout.indexOf(fi.search_bar) == -1
    assert fi.search_bar.minimumWidth() == 140
    assert fi.search_bar.maximumWidth() == 200

    window.resize(1200, 600)
    qapp.processEvents()
    assert fi.new_folder_button.text() == "新建文件夹"
    assert fi.upload_button.text() == "上传文件"


def test_transfer_interface_matches_sibling_layout_invariants(qapp: QApplication) -> None:
    window = MainWindow()
    transfer = window.transfer_interface

    assert transfer.top_bar_frame.objectName() == "frame"
    assert transfer.title_label.text() == "传输管理"
    assert transfer._active_direction == "download"
    # 过滤键在 itemData 里：显示文本带实时计数（"全部 (0)"），不能当键比较。
    assert tuple(
        transfer.upload_filter_combo.itemData(index)
        for index in range(len(UPLOAD_STATUS_FILTERS))
    ) == UPLOAD_STATUS_FILTERS
    assert tuple(
        transfer.download_filter_combo.itemData(index)
        for index in range(len(DOWNLOAD_STATUS_FILTERS))
    ) == DOWNLOAD_STATUS_FILTERS
    assert transfer.upload_frame.isHidden()
    assert not transfer.download_frame.isHidden()
    assert not transfer.open_download_folder_button.isHidden()

    assert transfer.upload_table.columnCount() == len(TRANSFER_TABLE_HEADERS)
    assert [
        transfer.upload_table.horizontalHeaderItem(index).text()
        for index in range(len(TRANSFER_TABLE_HEADERS))
    ] == list(TRANSFER_TABLE_HEADERS)
    assert (
        transfer.upload_table.selectionMode()
        == QAbstractItemView.SelectionMode.ExtendedSelection
    )
    assert transfer.upload_batch_buttons["count"].text() == "已选 0 项"
    assert transfer.upload_batch_buttons["speed"].text() == "总速度: --"

    transfer._on_segment_changed("upload")
    assert transfer._active_direction == "upload"
    assert not transfer.upload_frame.isHidden()
    assert transfer.download_frame.isHidden()
    assert transfer.open_download_folder_button.isHidden()

    transfer._on_segment_changed("download")
    assert transfer._active_direction == "download"
    assert not transfer.download_frame.isHidden()
    assert not transfer.open_download_folder_button.isHidden()
    assert transfer.upload_frame.isHidden()


def test_transfer_rows_fit_at_minimum_window_width(qapp: QApplication) -> None:
    """最小窗口宽度下传输页各行必须容纳全部控件（真机 2026-10-12）。

    最挤状态是目录创建中的下载页顶部行（标题+分段+过滤+取消+打开
    目录），其次上传页批量栏（多一个"重试"）；任一行超宽时 Qt 会
    突破控件最小宽度强压，按钮与标签文字被裁。

    断言用布局最小宽对比理论可用宽，不读实际几何——测试基类是
    QMainWindow 降级壳，导航宽度与真实 FluentWindow 不一致。
    """
    transfer = TransferInterface()
    transfer.cancel_folder_prepare_button.show()
    transfer._on_segment_changed("download")

    # 最小窗口 850 - 左导航 121 - 页边距 48 - 行内边距 24。
    available_at_minimum = MAIN_WINDOW_MINIMUM_SIZE[0] - 121 - 48 - 24
    top_need = transfer.top_bar_frame.layout().minimumSize().width()
    assert top_need <= available_at_minimum, f"顶部行需 {top_need} > 可用 {available_at_minimum}"

    transfer._on_segment_changed("upload")
    batch_bar = transfer.upload_frame.layout().itemAt(0).widget()
    batch_need = batch_bar.layout().minimumSize().width()
    assert (
        batch_need <= available_at_minimum
    ), f"批量栏需 {batch_need} > 可用 {available_at_minimum}"


def test_main_window_loads_root_and_enters_child_folder(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID]
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]
    assert "2 项" in window.status_message()

    window.enter_displayed_folder(0)

    # B24：进入 folder-1 后树同步的祖先层（根目录）直接命中已访问缓存，
    # 不再对根目录重复发列表请求
    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID, "folder-1"]
    assert window.current_directory_id() == "folder-1"
    assert window.breadcrumb_names() == (ROOT_DISPLAY_NAME, "Folder")
    assert [item.name for item in window.displayed_items()] == ["child.txt"]


def test_main_window_renders_account_and_cloud_usage(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.set_auth_session(AuthSession(account_id="13800138000", display_name="User One"))
    window.refresh_cloud_usage()

    assert browser.usage_account_ids == ["13800138000"]
    assert window.account_interface.account_value_label.text() == "User One / 138****8000"
    assert window.account_interface.usage_value_label.text() == "1.0 KB / 2.0 KB"
    assert window.file_interface.storage_value_label.text() == "1.0 KB / 2.0 KB"
    assert window.file_interface.storage_progress_bar.value() == 50


def test_main_window_refreshes_all_account_information(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.set_auth_session(AuthSession(account_id="13800138000", display_name="User One"))
    window.refresh_all_information()

    assert browser.usage_account_ids == ["13800138000"]
    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID]
    assert window.account_interface.usage_value_label.text() == "1.0 KB / 2.0 KB"
    assert [item.name for item in window.displayed_items()] == ["Folder", "report.txt"]


def test_recycle_success_marks_dirty_flag(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.set_auth_session(AuthSession(account_id="13800138000", display_name="User One"))

    for slot in (
        window._on_recycle_restore_succeeded,
        window._on_recycle_purge_succeeded,
        window._on_recycle_empty_succeeded,
    ):
        window._recycle_dirty = False
        slot(None)
        assert window._recycle_dirty is True


def test_recycle_restore_clears_visited_directory_cache(qapp: QApplication) -> None:
    # 恢复的目标目录可能不是当前目录；脏标记消费只强制刷新当前目录，
    # 缓存若不整体失效，导航到恢复目标会看到缺少恢复文件的旧列表。
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.set_auth_session(AuthSession(account_id="13800138000", display_name="User One"))

    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    coordinator = window._directory_requests
    assert coordinator is not None
    assert coordinator.cached_directories()  # 已访问目录进入缓存

    window._on_recycle_restore_succeeded(None)

    assert window._recycle_dirty is True
    assert coordinator.cached_directories() == ()


def test_switch_back_to_file_page_consumes_dirty_flag(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.set_auth_session(AuthSession(account_id="13800138000", display_name="User One"))

    window._stacked_widget.setCurrentWidget(window.recycle_interface)
    window._recycle_dirty = True
    usage_calls = len(browser.usage_account_ids)
    list_calls = len(browser.requested_parent_ids)

    window._stacked_widget.setCurrentWidget(window.file_interface)

    assert window._recycle_dirty is False
    assert len(browser.usage_account_ids) == usage_calls + 1
    assert len(browser.requested_parent_ids) == list_calls + 1


def test_switch_back_to_file_page_without_dirty_flag_skips_refresh(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.set_auth_session(AuthSession(account_id="13800138000", display_name="User One"))

    window._stacked_widget.setCurrentWidget(window.recycle_interface)
    window._recycle_dirty = False
    usage_calls = len(browser.usage_account_ids)
    list_calls = len(browser.requested_parent_ids)

    window._stacked_widget.setCurrentWidget(window.file_interface)

    assert len(browser.usage_account_ids) == usage_calls
    assert len(browser.requested_parent_ids) == list_calls


def test_file_refresh_button_refreshes_cloud_usage_too(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.set_auth_session(AuthSession(account_id="13800138000", display_name="User One"))
    usage_calls = len(browser.usage_account_ids)
    list_calls = len(browser.requested_parent_ids)

    window.file_interface.refresh_button.click()

    assert len(browser.usage_account_ids) == usage_calls + 1
    assert len(browser.requested_parent_ids) == list_calls + 1


def test_clear_auth_session_resets_dirty_flag(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window._recycle_dirty = True

    window.clear_auth_session()

    assert window._recycle_dirty is False


class DetachableFileBrowser(FakeFileBrowser):
    def __init__(self) -> None:
        super().__init__()
        self.close_calls: list[bool] = []

    def close_downloads(self, *, wait: bool = True) -> None:
        self.close_calls.append(wait)


def test_detach_file_browser_without_backend_is_noop(qapp: QApplication) -> None:
    window = MainWindow()

    window.detach_file_browser()

    assert window._file_browser is None
    assert window.displayed_items() == ()


def test_detach_file_browser_without_backend_logs_completion(
    qapp: QApplication,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """无 backend 的早返回路径也必须成对记录 start/complete，否则日志会留下
    只有开始没有结束的悬空事件，无法据此判断解绑是否跑完。"""
    window = MainWindow()

    with caplog.at_level("INFO", logger=main_window_module.LOGGER.name):
        window.detach_file_browser()

    assert "main_window.detach.start has_backend=False" in caplog.text
    assert "main_window.detach.complete" in caplog.text


def test_detach_file_browser_closes_downloads(
    qapp: QApplication, sync_threads: None
) -> None:
    browser = DetachableFileBrowser()
    window = MainWindow(browser)

    window.detach_file_browser()

    assert browser.close_calls == [False]


def test_detach_file_browser_clears_ui_state(
    qapp: QApplication, sync_threads: None
) -> None:
    browser = DetachableFileBrowser()
    window = MainWindow(browser)
    window.open_tree_path(
        (ROOT_DIRECTORY_ID, "folder-1"),
        (ROOT_DISPLAY_NAME, "Folder"),
    )
    assert window.displayed_items()

    window.detach_file_browser()

    assert window._file_browser is None
    assert window.displayed_items() == ()
    assert window.breadcrumb_names() == (ROOT_DISPLAY_NAME,)
    assert window._directory_requests is None
    assert window._pending_refresh_callbacks == {}


def test_detach_file_browser_resets_download_recovery(
    qapp: QApplication, sync_threads: None
) -> None:
    browser = DetachableFileBrowser()
    window = MainWindow(browser)
    window._download_recovery_done = True
    window._download_recovery_failed = True

    window.detach_file_browser()

    assert window._download_recovery_done is False
    assert window._download_recovery_failed is False


def test_detach_file_browser_twice_keeps_single_close(
    qapp: QApplication, sync_threads: None
) -> None:
    browser = DetachableFileBrowser()
    window = MainWindow(browser)

    window.detach_file_browser()
    window.detach_file_browser()

    assert browser.close_calls == [False]


def test_detach_file_browser_keeps_upload_recovery_guard(
    qapp: QApplication, sync_threads: None
) -> None:
    browser = DetachableFileBrowser()
    window = MainWindow(browser)
    window._upload_recovery_done = True

    window.detach_file_browser()

    assert window._upload_recovery_done is True


def test_close_event_survives_detached_backend(
    qapp: QApplication, sync_threads: None
) -> None:
    """关闭流程在登出解绑之后仍可执行：closeEvent 只能通过 getattr 触碰
    已置空的 backend，否则用户在登出后关闭窗口会抛 AttributeError。"""
    browser = DetachableFileBrowser()
    window = MainWindow(browser)
    window.detach_file_browser()
    event = QCloseEvent()

    window.closeEvent(event)

    assert not event.isAccepted()
    for _ in range(500):
        qapp.processEvents()
        if window._shutdown_complete:
            break
        time.sleep(0.005)
    assert window._shutdown_complete
    assert window._file_browser is None


def test_settings_interface_persists_non_transfer_settings(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "local_store.sqlite3"
    log_path = tmp_path / "openwopan.log"
    window = MainWindow(
        settings=AppSettings(log_level="INFO", stay_logged_in=True),
        store_path=store_path,
        log_path=log_path,
    )

    window.setting_interface.stay_logged_in_card.setChecked(False)
    window.setting_interface.log_level_combo_box.setCurrentIndex(
        window.setting_interface._LOG_LEVELS.index("ERROR")
    )

    assert window.setting_interface.settings().stay_logged_in is False
    assert window.setting_interface.settings().log_level == "ERROR"
    saved = load_app_settings(store_path)
    assert saved.stay_logged_in is False
    assert saved.log_level == "ERROR"


def test_settings_interface_persists_transfer_settings(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "local_store.sqlite3"
    window = MainWindow(
        settings=AppSettings(default_download_path=tmp_path / "downloads"),
        store_path=store_path,
    )

    window.setting_interface.ask_download_location_card.setChecked(False)
    window.setting_interface.download_threads_spin_box.setValue(4)
    window.setting_interface.upload_threads_spin_box.setValue(6)
    window.setting_interface.concurrent_downloads_spin_box.setValue(2)
    window.setting_interface.concurrent_uploads_spin_box.setValue(1)
    window.setting_interface.retry_attempts_combo_box.setCurrentIndex(5)
    window.setting_interface.download_part_size_spin_box.setValue(12)
    window.setting_interface.download_part_mode_combo_box.setCurrentIndex(1)
    window.setting_interface.upload_part_size_spin_box.setValue(8)

    settings = window.setting_interface.settings()

    assert settings.ask_download_location is False
    assert settings.max_download_threads == 4
    assert settings.max_upload_threads == 6
    assert settings.max_concurrent_downloads == 2
    assert settings.max_concurrent_uploads == 1
    assert settings.retry_max_attempts == 5
    assert settings.download_part_size_mb == 12
    assert settings.download_part_mode == "fixed"
    assert settings.upload_part_size_mb == 8
    saved = load_app_settings(store_path)
    assert saved.ask_download_location is False
    assert saved.max_download_threads == 4
    assert saved.max_upload_threads == 6
    assert saved.max_concurrent_downloads == 2
    assert saved.max_concurrent_uploads == 1
    assert saved.retry_max_attempts == 5
    assert saved.download_part_size_mb == 12
    assert saved.download_part_mode == "fixed"
    assert saved.upload_part_size_mb == 8


def test_main_window_does_not_enter_file_rows(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.enter_displayed_folder(1)

    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID]
    assert window.current_directory_id() == ROOT_DIRECTORY_ID


@pytest.mark.parametrize(
    "trigger_login_expired",
    [
        lambda window: window.refresh_current_directory(),
        lambda window: window.create_folder_with_name("Reports"),
    ],
)
def test_main_window_maps_login_required_status(
    qapp: QApplication, trigger_login_expired
) -> None:
    messages: list[str] = []
    window = MainWindow(LoginExpiredFileBrowser())
    window.login_required.connect(messages.append)

    trigger_login_expired(window)

    assert window.displayed_items() == ()
    assert window.status_message() == "登录已过期，请重新登录"
    assert messages == ["登录已过期，请重新登录"]


def test_main_window_basic_operations_refresh_current_directory(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.create_folder_with_name(" Reports ")
    window.rename_displayed_item(1, " renamed.txt ")
    window.delete_displayed_item(0)
    window.move_displayed_item(0, "folder-2")

    assert browser.created_folders == [(ROOT_DIRECTORY_ID, "Reports")]
    assert browser.renamed_items == [("file-1", "renamed.txt")]
    assert browser.deleted_items == ["folder-1", "file-1"]
    assert browser.moved_items == [("file-1", "folder-2")]
    assert browser.requested_parent_ids == [
        ROOT_DIRECTORY_ID,
        ROOT_DIRECTORY_ID,
        ROOT_DIRECTORY_ID,
        ROOT_DIRECTORY_ID,
        ROOT_DIRECTORY_ID,
    ]


def test_main_window_batch_operations_delete_and_move_multiple_rows(
    qapp: QApplication,
) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.move_displayed_items([1], "folder-2")
    window.delete_displayed_items([0])

    assert browser.moved_items == [("file-1", "folder-2")]
    # FakeFileBrowser.move_item 内部复用 delete_item 记录，因此 file-1 也会出现
    assert browser.deleted_items == ["file-1", "folder-1"]


def test_main_window_batch_copies_multiple_rows(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.copy_displayed_items([0, 1], "folder-2")

    assert browser.copied_items == [
        ("folder-1", "folder-2"),
        ("file-1", "folder-2"),
    ]


def test_main_window_enables_download_for_single_file_selection(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    table = window.file_interface.file_table

    table.selectRow(0)
    window.update_operation_controls()
    assert window.selected_download_row() is None
    assert not window.file_interface.download_button.isEnabled()

    table.clearSelection()
    table.selectRow(1)
    window.update_operation_controls()

    assert window.selected_download_row() == 1
    assert window.file_interface.download_button.isEnabled()


def test_directory_refresh_clears_stale_row_selection(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = [
        *browser.items_by_parent[ROOT_DIRECTORY_ID],
        WopanItem(
            item_id="file-2",
            name="notes.txt",
            kind=WopanItemKind.FILE,
            parent_id=ROOT_DIRECTORY_ID,
            download_id="fid-2",
            size=128,
        ),
    ]
    window = MainWindow(browser)

    window.refresh_current_directory()
    table = window.file_interface.file_table
    table.selectRow(1)
    assert window.selected_rows() == [1]
    assert window.file_interface.delete_button.isEnabled()
    assert window.file_interface.download_button.isEnabled()

    browser.items_by_parent[ROOT_DIRECTORY_ID] = browser.items_by_parent[ROOT_DIRECTORY_ID][:2]
    window.refresh_current_directory()

    assert window.selected_rows() == []
    assert not window.file_interface.delete_button.isEnabled()
    assert not window.file_interface.download_button.isEnabled()


def test_main_window_direct_download_delegates_to_browser(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "report.txt"

    window.refresh_current_directory()
    window.download_displayed_item(1, local_path)

    assert browser.downloaded_items == [("file-1", local_path)]
    assert window.status_message() == "下载完成"


def test_transfer_center_records_direct_download_progress_and_completion(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    browser = ProgressFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "report.txt"

    window.refresh_current_directory()
    window.download_displayed_item(1, local_path)

    records = window.transfer_interface.download_records
    assert len(records) == 1
    assert records[0].name == "report.txt"
    assert records[0].status == "已完成"
    assert records[0].progress_percent == 100
    assert window.transfer_interface.download_table.item(0, 4).text() == "已完成"


def test_transfer_center_records_direct_download_failure(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    browser = FailingDownloadFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.download_displayed_item(1, tmp_path / "report.txt")

    records = window.transfer_interface.download_records
    assert len(records) == 1
    assert records[0].status == "失败"
    assert records[0].error == "network down"
    assert window.transfer_interface.download_table.item(0, 4).text() == "失败"
    assert window.status_message() == "下载失败：network down"


def test_main_window_auto_download_uses_default_path_without_prompt(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    browser = FakeFileBrowser()
    download_dir = tmp_path / "downloads"
    window = MainWindow(
        browser,
        settings=AppSettings(
            default_download_path=download_dir,
            ask_download_location=False,
        ),
    )

    window.refresh_current_directory()
    window.prompt_download_item(1)

    assert browser.downloaded_items == [("file-1", download_dir / "report.txt")]
    assert download_dir.exists()


def test_main_window_auto_download_avoids_existing_file_name(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    browser = FakeFileBrowser()
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    (download_dir / "report.txt").write_text("existing")
    window = MainWindow(
        browser,
        settings=AppSettings(
            default_download_path=download_dir,
            ask_download_location=False,
        ),
    )

    window.refresh_current_directory()
    window.prompt_download_item(1)

    assert browser.downloaded_items == [("file-1", download_dir / "report (1).txt")]


def test_main_window_direct_upload_delegates_to_browser_and_refreshes(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"upload-content")

    window.refresh_current_directory()
    window.upload_file_to_current_directory(local_path)

    assert browser.uploaded_files == [(ROOT_DIRECTORY_ID, local_path)]
    assert browser.requested_parent_ids == [ROOT_DIRECTORY_ID, ROOT_DIRECTORY_ID, ROOT_DIRECTORY_ID]
    assert [item.name for item in window.displayed_items()] == [
        "Folder",
        "report.txt",
        "upload.txt",
    ]
    assert window.status_message() == "上传完成：upload.txt"
    assert len(window.transfer_interface.upload_records) == 1
    assert window.transfer_interface.upload_records[0].status == "已完成"
    assert window.transfer_interface.upload_table.item(0, 0).text() == "upload.txt"
    assert window.transfer_interface.upload_table.item(0, 4).text() == "已完成"


def test_transfer_center_deletes_terminal_records(qapp: QApplication, tmp_path: Path) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "upload.txt"
    local_path.write_text("content")

    window.refresh_current_directory()
    window.upload_file_to_current_directory(local_path)
    window.transfer_interface.upload_table.selectRow(0)
    window.transfer_interface._request_delete_selected("upload")

    assert window.transfer_interface.upload_records == []
    assert window.transfer_interface.upload_table.rowCount() == 0


def test_transfer_record_removal_clears_stale_selection(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    for index in range(3):
        local_path = tmp_path / f"upload-{index}.txt"
        local_path.write_text("content")
        window.upload_file_to_current_directory(local_path)

    interface = window.transfer_interface
    table = interface.upload_table
    assert len(interface.upload_records) == 3

    table.selectRow(1)
    assert interface.upload_batch_buttons["count"].text() == "已选 1 项"

    # Removing the first record shifts rows up; a stale row-number selection
    # would keep pointing at row 1, which now holds the never-selected third
    # record (contract 16, transfer page).
    removed_id = interface.upload_records[0].task_id
    interface.remove_records("upload", {removed_id})

    assert [record.name for record in interface.upload_records] == [
        "upload-1.txt",
        "upload-2.txt",
    ]
    assert table.selectionModel().selectedRows() == []
    assert interface.upload_batch_buttons["count"].text() == "已选 0 项"
    for key in ("pause", "resume", "retry"):
        assert not interface.upload_batch_buttons[key].isEnabled()


def test_transfer_progress_render_preserves_selection(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    interface = window.transfer_interface
    table = interface.upload_table
    record = TransferRecord(
        task_id="task-progress",
        direction="upload",
        name="upload.txt",
        size=100,
        status="上传中",
    )
    interface.add_upload_record(record)

    table.selectRow(0)
    assert interface.upload_batch_buttons["count"].text() == "已选 1 项"

    # Progress-only update leaves the task-id sequence unchanged, so the
    # coalesced render must keep the user's selection (no unconditional clear).
    interface.update_record("upload", record.task_id, bytes_done=42)
    interface.flush_progress_render()

    assert interface.upload_records[0].bytes_done == 42
    assert table.item(0, TRANSFER_COL_PROGRESS).text() == "42% (42 B / 100 B)"
    assert [index.row() for index in table.selectionModel().selectedRows()] == [0]
    assert interface.upload_batch_buttons["count"].text() == "已选 1 项"


def test_transfer_filter_change_clears_stale_selection(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    interface = window.transfer_interface
    table = interface.upload_table
    interface.add_upload_record(
        TransferRecord(
            task_id="task-done",
            direction="upload",
            name="done.txt",
            size=10,
            status="已完成",
        )
    )
    interface.add_upload_record(
        TransferRecord(
            task_id="task-active",
            direction="upload",
            name="active.txt",
            size=10,
            status="上传中",
        )
    )

    # The default order puts the active row first; the finished row sits
    # below it.
    table.selectRow(1)
    assert interface.upload_batch_buttons["count"].text() == "已选 1 项"

    # Filtering to another status shrinks the visible set; the selected row
    # number stays in range and would otherwise silently repoint at the
    # never-selected "上传中" record.
    interface.upload_filter_combo.setCurrentIndex(
        UPLOAD_STATUS_FILTERS.index("进行中")
    )

    assert [record.name for record in interface._filtered_upload_records()] == ["active.txt"]
    assert table.selectionModel().selectedRows() == []
    assert interface.upload_batch_buttons["count"].text() == "已选 0 项"


def test_main_window_enables_upload_after_browser_attached(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()

    assert window.file_interface.upload_button_group.isEnabled()
    assert window.file_interface.upload_file_action.isEnabled()
    assert window.file_interface.upload_folder_action.isEnabled()


def test_main_window_rejects_folder_download(qapp: QApplication, tmp_path: Path) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.download_displayed_item(0, tmp_path / "Folder")

    assert browser.downloaded_items == []
    assert window.status_message() == "只能下载文件"


def test_main_window_create_folder_uses_explorer_style_suffix_for_duplicate_name(
    qapp: QApplication,
) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID].append(
        WopanItem(
            item_id="folder-2",
            name="新建文件夹",
            kind=WopanItemKind.FOLDER,
            parent_id=ROOT_DIRECTORY_ID,
        )
    )
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.create_folder_with_name("新建文件夹")

    assert browser.created_folders == [(ROOT_DIRECTORY_ID, "新建文件夹 (1)")]
    assert [item.name for item in window.displayed_items()] == [
        "Folder",
        "report.txt",
        "新建文件夹",
        "新建文件夹 (1)",
    ]


def test_main_window_create_folder_increments_duplicate_suffix(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID].extend(
        [
            WopanItem(
                item_id="folder-2",
                name="Reports",
                kind=WopanItemKind.FOLDER,
                parent_id=ROOT_DIRECTORY_ID,
            ),
            WopanItem(
                item_id="folder-3",
                name="Reports (1)",
                kind=WopanItemKind.FOLDER,
                parent_id=ROOT_DIRECTORY_ID,
            ),
        ]
    )
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.create_folder_with_name(" Reports ")

    assert browser.created_folders == [(ROOT_DIRECTORY_ID, "Reports (2)")]


def test_main_window_rejects_empty_operation_inputs(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.create_folder_with_name(" ")
    assert window.status_message() == "文件夹名称不能为空"

    window.rename_displayed_item(0, " ")
    assert window.status_message() == "名称不能为空"

    window.move_displayed_item(0, " ")
    assert window.status_message() == "目标文件夹不能为空"


def test_main_window_operation_failure_keeps_items_and_shows_error(qapp: QApplication) -> None:
    browser = FailingOperationFileBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    before = window.displayed_items()
    window.rename_displayed_item(0, "renamed")

    assert window.displayed_items() == before
    assert window.status_message() == "重命名失败：name exists"


def test_main_window_upload_login_required_emits_signal(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    messages: list[str] = []
    local_path = tmp_path / "upload.txt"
    local_path.write_text("content")
    window = MainWindow(LoginExpiredFileBrowser())
    window.login_required.connect(messages.append)

    window.upload_file_to_current_directory(local_path)

    assert window.status_message() == "登录已过期，请重新登录"
    assert messages == ["登录已过期，请重新登录"]


def test_main_window_create_folder_reports_when_refresh_does_not_show_item(
    qapp: QApplication,
) -> None:
    browser = DelayedCreatedFolderBrowser()
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.create_folder_with_name("New Folder")

    assert browser.created_folders == [(ROOT_DIRECTORY_ID, "New Folder")]
    assert "刷新后未在当前目录看到" in window.status_message()


def test_main_window_upload_reports_when_refresh_does_not_show_item(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    browser = DelayedUploadedFileBrowser()
    window = MainWindow(browser)
    local_path = tmp_path / "upload.txt"
    local_path.write_text("content")

    window.refresh_current_directory()
    window.upload_file_to_current_directory(local_path)

    assert browser.uploaded_files == [(ROOT_DIRECTORY_ID, local_path)]
    assert "刷新后未在当前目录看到" in window.status_message()


def test_main_window_move_prompt_opens_dialog_without_subfolders(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = [
        WopanItem(
            item_id="file-1",
            name="report.txt",
            kind=WopanItemKind.FILE,
            parent_id=ROOT_DIRECTORY_ID,
        )
    ]
    instances: list[object] = []

    class _StubDialog:
        def __init__(self, mode, initial_entry, initial_folders, **_kwargs) -> None:
            self.mode = mode
            self.initial_entry = initial_entry
            self.initial_folders = initial_folders
            self.directory_requested = _DisconnectedSignal()
            self.create_folder_requested = _DisconnectedSignal()
            instances.append(self)

        exec = staticmethod(lambda: QDialog.DialogCode.Rejected)

        def start_browse(self) -> None:
            return None

        def current_target(self) -> None:
            return None

        def deleteLater(self) -> None:
            return None

    class _DisconnectedSignal:
        def connect(self, _callback: object) -> None:
            return None

    monkeypatch.setattr(main_window_module, "TargetFolderDialog", _StubDialog)
    window = MainWindow(browser)

    window.refresh_current_directory()
    window.prompt_move_item(0)

    assert len(instances) == 1
    assert instances[0].mode == "move"
    assert instances[0].initial_folders == []


@pytest.mark.parametrize(
    ("prompt_method", "expected_verb"),
    [("prompt_move_item", "移动"), ("prompt_copy_item", "复制")],
)
def test_main_window_transfer_prompt_shows_readable_root_path(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    prompt_method: str,
    expected_verb: str,
) -> None:
    """The dialog root segment reads 根目录, never a "/ /" double separator."""
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    opened: list[TargetFolderDialog] = []

    def _capture_exec(dialog: TargetFolderDialog) -> int:
        opened.append(dialog)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(TargetFolderDialog, "exec", _capture_exec)
    getattr(window, prompt_method)(1)

    dialog = opened[0]
    assert dialog._path_label.text() == "根目录"
    assert dialog._ok_button.text() == f"{expected_verb}到此（根目录）"
    assert "/ /" not in dialog._path_label.text()
    dialog.deleteLater()


class QueuedFileBrowser(FakeFileBrowser):
    def __init__(self) -> None:
        super().__init__()
        self.submitted_downloads: list[tuple[str, Path]] = []
        self._download_callback = None

    def set_download_event_callback(self, callback: object) -> None:
        self._download_callback = callback

    def recover_downloads(self, *, skip_task_ids: Iterable[str] = ()) -> tuple[object, ...]:
        return ()

    def submit_download(self, item: WopanItem, local_path: Path) -> str:
        self.submitted_downloads.append((item.item_id, local_path))
        return f"queued-{len(self.submitted_downloads)}"


def test_main_window_submits_multiple_selected_files_to_scheduler(
    qapp: QApplication, tmp_path: Path, sync_threads: None
) -> None:
    browser = QueuedFileBrowser()
    window = MainWindow(browser)
    browser.set_download_event_callback(window._receive_download_event)
    window.refresh_current_directory()
    table = window.file_interface.file_table
    table.selectRow(1)
    table.selectRow(0)
    window._submit_download_items(
        [
            (window.displayed_items()[1], tmp_path / "report.txt"),
            (
                WopanItem(
                    item_id="file-2",
                    name="other.txt",
                    kind=WopanItemKind.FILE,
                    download_id="fid-2",
                ),
                tmp_path / "other.txt",
            ),
        ]
    )

    assert browser.submitted_downloads == [
        ("file-1", tmp_path / "report.txt"),
        ("file-2", tmp_path / "other.txt"),
    ]
    assert [record.task_id for record in window.transfer_interface.download_records] == [
        "queued-1",
        "queued-2",
    ]


def _make_target_dialog(window: MainWindow) -> TargetFolderDialog:
    return TargetFolderDialog(
        "move",
        TargetEntry(item_id=ROOT_DIRECTORY_ID, name="/"),
        [],
        parent=window,
    )


def test_target_dialog_create_folder_runs_on_worker_and_selects_new_folder(
    qapp: QApplication,
) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    dialog = _make_target_dialog(window)
    dialog.directory_requested.connect(window._on_target_directory_requested)
    window._target_dialog = dialog

    window._on_target_create_folder_requested(ROOT_DIRECTORY_ID, "新目录")

    assert browser.created_folders == [(ROOT_DIRECTORY_ID, "新目录")]
    assert dialog.current_target() == TargetEntry(item_id="created-folder", name="新目录")
    assert dialog._ok_button.text() == "移动到「新目录」"
    assert dialog._create_in_flight is False
    assert dialog._load_in_flight is False
    assert dialog._create_folder_button.isEnabled()
    assert not window._tasks.busy("target_create")
    window._target_dialog = None
    dialog.deleteLater()


def test_target_dialog_create_folder_failure_shows_error_and_reenables(
    qapp: QApplication,
) -> None:
    class _FailingTargetCreateBrowser(FakeFileBrowser):
        def create_folder(self, parent_id: str, name: str) -> WopanItem:
            raise FileBrowserError("目录已存在")

    window = MainWindow(_FailingTargetCreateBrowser())
    dialog = _make_target_dialog(window)
    window._target_dialog = dialog

    window._on_target_create_folder_requested(ROOT_DIRECTORY_ID, "新目录")

    assert dialog._status_label.text() == "创建失败：目录已存在"
    assert dialog._create_in_flight is False
    assert dialog._create_folder_button.isEnabled()
    assert dialog.current_target() == TargetEntry(item_id=ROOT_DIRECTORY_ID, name="/")
    assert not window._tasks.busy("target_create")
    window._target_dialog = None
    dialog.deleteLater()


def test_target_dialog_create_folder_login_required_rejects_dialog(
    qapp: QApplication,
) -> None:
    window = MainWindow(LoginExpiredFileBrowser())
    messages: list[str] = []
    window.login_required.connect(messages.append)
    dialog = _make_target_dialog(window)
    window._target_dialog = dialog

    window._on_target_create_folder_requested(ROOT_DIRECTORY_ID, "新目录")

    assert messages == ["登录已过期，请重新登录"]
    assert dialog.result() == QDialog.DialogCode.Rejected
    assert not window._tasks.busy("target_create")
    window._target_dialog = None
    dialog.deleteLater()


def test_target_dialog_create_folder_skips_while_previous_create_in_flight(
    qapp: QApplication,
) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    dialog = _make_target_dialog(window)
    window._target_dialog = dialog
    _set_task_busy(window, "target_create")

    window._on_target_create_folder_requested(ROOT_DIRECTORY_ID, "新目录")

    assert browser.created_folders == []
    assert dialog._status_label.text() == "创建失败：已有创建任务进行中，请稍候"
    _clear_task_busy(window, "target_create")
    window._target_dialog = None
    dialog.deleteLater()


def test_target_dialog_create_folder_without_browser_shows_error(qapp: QApplication) -> None:
    window = MainWindow()
    dialog = _make_target_dialog(window)
    window._target_dialog = dialog

    window._on_target_create_folder_requested(ROOT_DIRECTORY_ID, "新目录")

    assert dialog._status_label.text() == "创建失败：请先登录"
    window._target_dialog = None
    dialog.deleteLater()


def test_target_dialog_create_folder_without_dialog_is_ignored(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)

    window._on_target_create_folder_requested(ROOT_DIRECTORY_ID, "新目录")

    assert browser.created_folders == []
    assert not window._tasks.busy("target_create")


def test_target_dialog_create_terminal_results_guarded(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    dialog = _make_target_dialog(window)
    window._target_dialog = dialog

    window._on_target_create_succeeded("bogus")
    assert dialog._pending_selection is None

    window._target_dialog = None
    window._on_target_create_succeeded(None)
    window._on_target_create_failed("late")
    window._on_target_create_login_required("late")

    window._closing = True
    window._target_dialog = dialog
    window._on_target_create_succeeded(None)
    window._on_target_create_failed("closing")
    window._on_target_create_login_required("closing")


class _RecordingInfoBar:
    calls: list[tuple[str, str]] = []

    @classmethod
    def warning(cls, *, title: str, content: str, parent: object = None) -> None:
        cls.calls.append((title, content))

    @classmethod
    def error(cls, *, title: str, content: str, parent: object = None) -> None:
        cls.calls.append((title, content))

    @classmethod
    def success(cls, *, title: str, content: str, parent: object = None) -> None:
        cls.calls.append((title, content))

    @classmethod
    def info(cls, *, title: str, content: str, parent: object = None) -> None:
        cls.calls.append((title, content))


def test_move_copy_delete_while_busy_show_visible_warning(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    monkeypatch.setattr(main_window_module, "InfoBar", _RecordingInfoBar)
    _RecordingInfoBar.calls = []
    _set_task_busy(window, "move")
    _set_task_busy(window, "copy")
    _set_task_busy(window, "delete")

    window.move_displayed_items([1], "folder-2")
    window.copy_displayed_items([1], "folder-2")
    window.delete_displayed_items([0])

    assert _RecordingInfoBar.calls == [
        ("移动", "已有移动任务进行中，请稍候"),
        ("复制", "已有复制任务进行中，请稍候"),
        ("删除", "已有删除任务进行中，请稍候"),
    ]
    assert browser.moved_items == []
    assert browser.copied_items == []
    assert browser.deleted_items == []


def test_operation_busy_bar_reference_counting(qapp: QApplication) -> None:
    window = MainWindow(FakeFileBrowser())
    bar = window.file_interface.operation_busy_bar

    assert bar.isHidden()

    window.file_interface.set_operation_busy(True)
    assert not bar.isHidden()
    window.file_interface.set_operation_busy(True)
    assert not bar.isHidden()
    window.file_interface.set_operation_busy(False)
    assert not bar.isHidden()
    window.file_interface.set_operation_busy(False)
    assert bar.isHidden()


class _BusyObservingBrowser(FakeFileBrowser):
    def __init__(self) -> None:
        super().__init__()
        self.busy_snapshots: dict[str, bool] = {}
        self.window: MainWindow | None = None

    def _busy_visible(self) -> bool:
        assert self.window is not None
        return not self.window.file_interface.operation_busy_bar.isHidden()

    def move_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        self.busy_snapshots["move"] = self._busy_visible()
        super().move_items(items, target_parent_id)

    def copy_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        self.busy_snapshots["copy"] = self._busy_visible()
        super().copy_items(items, target_parent_id)

    def delete_items(self, items: Sequence[WopanItem]) -> None:
        self.busy_snapshots["delete"] = self._busy_visible()
        super().delete_items(items)


def test_move_copy_delete_show_busy_indicator_until_terminal(qapp: QApplication) -> None:
    browser = _BusyObservingBrowser()
    window = MainWindow(browser)
    browser.window = window
    window.refresh_current_directory()

    window.move_displayed_items([1], "folder-2")
    window.copy_displayed_items([0], "folder-3")
    window.delete_displayed_items([0])

    assert browser.busy_snapshots == {"move": True, "copy": True, "delete": True}
    assert window.file_interface.operation_busy_bar.isHidden()


# ---------------------------------------------------------------------------
# File-page header-click sorting and type filtering (10-01-table-sort-filter)
# ---------------------------------------------------------------------------


def _rich_root_items() -> list[WopanItem]:
    return [
        WopanItem(
            item_id="folder-b", name="Zed", kind=WopanItemKind.FOLDER, parent_id=ROOT_DIRECTORY_ID
        ),
        WopanItem(
            item_id="file-a",
            name="b.txt",
            kind=WopanItemKind.FILE,
            parent_id=ROOT_DIRECTORY_ID,
            size=999,
        ),
        WopanItem(
            item_id="file-b",
            name="A.txt",
            kind=WopanItemKind.FILE,
            parent_id=ROOT_DIRECTORY_ID,
            size=1_000_000,
        ),
        WopanItem(
            item_id="file-c",
            name="报告.pdf",
            kind=WopanItemKind.FILE,
            parent_id=ROOT_DIRECTORY_ID,
            size=2048,
        ),
        WopanItem(
            item_id="folder-a",
            name="alpha",
            kind=WopanItemKind.FOLDER,
            parent_id=ROOT_DIRECTORY_ID,
        ),
    ]


def _file_row_names(window: MainWindow) -> list[str]:
    table = window.file_interface.file_table
    return [table.item(row, FILE_COL_NAME).text() for row in range(table.rowCount())]


def test_file_page_sort_by_name_casefold(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.file_interface._on_table_header_clicked(FILE_COL_NAME)

    assert _file_row_names(window) == ["A.txt", "alpha", "b.txt", "Zed", "报告.pdf"]
    header = window.file_interface.file_table.horizontalHeader()
    assert header.sortIndicatorSection() == FILE_COL_NAME
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder


def test_file_page_sort_by_name_descending(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.file_interface._on_table_header_clicked(FILE_COL_NAME)

    window.file_interface._on_table_header_clicked(FILE_COL_NAME)

    assert _file_row_names(window) == ["报告.pdf", "Zed", "b.txt", "alpha", "A.txt"]


def test_file_page_sort_by_size_is_numeric_not_lexicographic(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.file_interface._on_table_header_clicked(FILE_COL_SIZE)

    # Folders carry size None (keyed as 0) and stay ahead of the files;
    # "1.0 MB" must not lexicographically precede "999 B".
    assert _file_row_names(window) == ["Zed", "alpha", "b.txt", "报告.pdf", "A.txt"]


def test_file_page_sort_by_kind_puts_folders_first(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.file_interface._on_table_header_clicked(FILE_COL_KIND)

    assert _file_row_names(window)[:2] == ["Zed", "alpha"]
    assert sorted(_file_row_names(window)[2:]) == ["A.txt", "b.txt", "报告.pdf"]


def test_file_page_sort_cycle_returns_to_server_order(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    window = MainWindow(browser)
    window.refresh_current_directory()

    for _click in range(3):
        window.file_interface._on_table_header_clicked(FILE_COL_NAME)

    assert _file_row_names(window) == ["Zed", "b.txt", "A.txt", "报告.pdf", "alpha"]
    header = window.file_interface.file_table.horizontalHeader()
    assert header.sortIndicatorSection() == -1


def test_file_page_sort_keeps_backing_order_untouched(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.file_interface._on_table_header_clicked(FILE_COL_NAME)

    assert [item.name for item in window.displayed_items()] == [
        "Zed",
        "b.txt",
        "A.txt",
        "报告.pdf",
        "alpha",
    ]


def test_file_page_type_filter_combo(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    window = MainWindow(browser)
    window.refresh_current_directory()
    combo = window.file_interface.type_filter_combo

    combo.setCurrentText(FILE_TYPE_FILTER_FOLDERS)
    assert _file_row_names(window) == ["Zed", "alpha"]
    assert window.status_message().startswith("2 项")

    combo.setCurrentText(FILE_TYPE_FILTER_FILES)
    assert _file_row_names(window) == ["b.txt", "A.txt", "报告.pdf"]

    combo.setCurrentText(FILE_TYPE_FILTER_ALL)
    assert len(_file_row_names(window)) == 5


def test_file_page_type_filter_no_match_shows_no_match_status(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.enter_displayed_folder(0)
    assert [item.name for item in window.displayed_items()] == ["child.txt"]

    window.file_interface.type_filter_combo.setCurrentText(FILE_TYPE_FILTER_FOLDERS)

    assert _file_row_names(window) == []
    assert window.status_message() == NO_MATCH_TEXT

    window.file_interface.type_filter_combo.setCurrentText(FILE_TYPE_FILTER_ALL)
    assert _file_row_names(window) == ["child.txt"]
    assert window.status_message().startswith("1 项")


def test_file_page_type_filter_combo_follows_operations_enabled(qapp: QApplication) -> None:
    logged_out = MainWindow()
    assert not logged_out.file_interface.type_filter_combo.isEnabled()

    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    assert window.file_interface.type_filter_combo.isEnabled()


def test_file_page_enter_folder_from_filtered_view(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.file_interface.type_filter_combo.setCurrentText(FILE_TYPE_FILTER_FOLDERS)
    assert _file_row_names(window) == ["Folder"]

    # Row 0 of the filtered view is the folder itself; entering it must work
    # even though the backing list also holds report.txt at row 0.
    window.enter_displayed_folder(0)

    assert window.current_directory_id() == "folder-1"
    assert [item.name for item in window.displayed_items()] == ["child.txt"]


def test_file_page_delete_targets_visible_rows_under_sort(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.file_interface._on_table_header_clicked(FILE_COL_NAME)
    window.file_interface._on_table_header_clicked(FILE_COL_NAME)  # descending
    assert _file_row_names(window)[0] == "报告.pdf"

    # Row 0 of the sorted view is file-c (报告.pdf), not the backing list's
    # own row 0 — the deletion must remove exactly the displayed entry.
    window.delete_displayed_items([0])

    assert browser.deleted_items == ["file-c"]


def test_file_page_select_item_row_uses_visible_order(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.file_interface._on_table_header_clicked(FILE_COL_NAME)
    window.file_interface._on_table_header_clicked(FILE_COL_NAME)  # descending
    # Descending rows: Zed, 报告.pdf, b.txt, alpha, A.txt → file-a lands at row 2.

    window._select_item_row("file-a")

    assert window.selected_rows() == [2]


def test_file_page_sort_persists_across_navigation(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    browser.items_by_parent[ROOT_DIRECTORY_ID] = _rich_root_items()
    browser.items_by_parent["folder-a"] = [
        WopanItem(
            item_id="nested-file",
            name="nested.txt",
            kind=WopanItemKind.FILE,
            parent_id="folder-a",
            size=1,
        )
    ]
    window = MainWindow(browser)
    window.refresh_current_directory()
    window.file_interface._on_table_header_clicked(FILE_COL_NAME)
    # Ascending rows: A.txt, alpha, b.txt, Zed, 报告.pdf → alpha is row 1.
    assert _file_row_names(window)[1] == "alpha"

    window.enter_displayed_folder(1)
    assert _file_row_names(window) == ["nested.txt"]
    window.go_up_one_level()

    assert _file_row_names(window) == ["A.txt", "alpha", "b.txt", "Zed", "报告.pdf"]
    assert window.current_directory_id() == ROOT_DIRECTORY_ID


def test_file_page_b24_cache_hit_applies_active_filter(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    window.enter_displayed_folder(0)
    window.file_interface.type_filter_combo.setCurrentText(FILE_TYPE_FILTER_FILES)
    assert _file_row_names(window) == ["child.txt"]
    listing_calls_after_enter = len(browser.requested_parent_ids)

    window.go_up_one_level()

    # Returning to the cached root issues no extra listing (B24) and the
    # filter still shapes the rendered rows.
    assert len(browser.requested_parent_ids) == listing_calls_after_enter
    assert _file_row_names(window) == ["report.txt"]


# ---------------------------------------------------------------------------
# Transfer-page header-click sorting (10-01-table-sort-filter)
# ---------------------------------------------------------------------------


def _upload_record(task_id: str, name: str, **overrides: object) -> TransferRecord:
    values: dict[str, object] = {
        "task_id": task_id,
        "direction": "upload",
        "name": name,
        "size": 100,
        "status": "已完成",
    }
    values.update(overrides)
    return TransferRecord(**values)  # type: ignore[arg-type]


def _transfer_row_names(transfer: TransferInterface, table: TableWidget) -> list[str]:
    return [table.item(row, TRANSFER_COL_NAME).text() for row in range(table.rowCount())]


def test_transfer_sort_by_name_casefold(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-1", "c.txt"))
    transfer.add_upload_record(_upload_record("t-2", "B.txt"))
    transfer.add_upload_record(_upload_record("t-3", "报告.txt"))

    transfer._on_table_header_clicked("upload", TRANSFER_COL_NAME)

    assert _transfer_row_names(transfer, transfer.upload_table) == ["B.txt", "c.txt", "报告.txt"]
    header = transfer.upload_table.horizontalHeader()
    assert header.sortIndicatorSection() == TRANSFER_COL_NAME
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    # The backing list keeps insertion order.
    assert [record.name for record in transfer.upload_records] == ["c.txt", "B.txt", "报告.txt"]


def test_transfer_sort_by_size_numeric_with_none(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-1", "mb.txt", size=1_000_000))
    transfer.add_upload_record(_upload_record("t-2", "unknown.txt", size=None))
    transfer.add_upload_record(_upload_record("t-3", "kb.txt", size=2048))

    transfer._on_table_header_clicked("upload", TRANSFER_COL_SIZE)

    assert _transfer_row_names(transfer, transfer.upload_table) == [
        "unknown.txt",
        "kb.txt",
        "mb.txt",
    ]


def test_transfer_sort_by_status_rank_unknown_last(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-1", "done.txt", status="已完成"))
    transfer.add_upload_record(_upload_record("t-2", "active.txt", status="上传中"))
    transfer.add_upload_record(_upload_record("t-3", "mystery.txt", status="神秘状态"))
    transfer.add_upload_record(_upload_record("t-4", "cancelled.txt", status="已取消"))
    transfer.add_upload_record(_upload_record("t-5", "failed.txt", status="失败"))
    transfer.add_upload_record(_upload_record("t-6", "waiting.txt", status="等待中"))

    transfer._on_table_header_clicked("upload", TRANSFER_COL_STATUS)

    assert _transfer_row_names(transfer, transfer.upload_table) == [
        "active.txt",
        "waiting.txt",
        "failed.txt",
        "done.txt",
        "cancelled.txt",
        "mystery.txt",
    ]


def test_transfer_default_order_keeps_active_rows_before_finished(
    qapp: QApplication,
) -> None:
    """No header sort: active rows first, finished rows last; ties keep
    insertion order so completed history never hides a running upload."""
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-1", "done-a.txt", status="已完成"))
    transfer.add_upload_record(_upload_record("t-2", "queued.txt", status="等待中"))
    transfer.add_upload_record(_upload_record("t-3", "done-b.txt", status="已完成"))
    transfer.add_upload_record(_upload_record("t-4", "active.txt", status="上传中"))

    assert _transfer_row_names(transfer, transfer.upload_table) == [
        "active.txt",
        "queued.txt",
        "done-a.txt",
        "done-b.txt",
    ]


def test_transfer_default_order_download_active_rows_before_finished(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    transfer.add_download_record(
        _upload_record("d-1", "done.bin", direction="download", status="已完成")
    )
    transfer.add_download_record(
        _upload_record("d-2", "failed.bin", direction="download", status="失败")
    )
    transfer.add_download_record(
        _upload_record("d-3", "active.bin", direction="download", status="下载中")
    )

    assert _transfer_row_names(transfer, transfer.download_table) == [
        "active.bin",
        "failed.bin",
        "done.bin",
    ]


def test_transfer_finishing_task_moves_behind_active_rows(qapp: QApplication) -> None:
    """A status change re-renders the structure, so the row that just finished
    leaves the active block immediately instead of staying on top."""
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-1", "first.txt", status="上传中"))
    transfer.add_upload_record(_upload_record("t-2", "second.txt", status="等待中"))

    transfer.update_record("upload", "t-1", status="已完成")

    assert _transfer_row_names(transfer, transfer.upload_table) == [
        "second.txt",
        "first.txt",
    ]


def test_transfer_clearing_header_sort_restores_active_first_order(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-1", "a-done.txt", status="已完成"))
    transfer.add_upload_record(_upload_record("t-2", "b-active.txt", status="上传中"))

    transfer._on_table_header_clicked("upload", TRANSFER_COL_NAME)
    assert _transfer_row_names(transfer, transfer.upload_table) == [
        "a-done.txt",
        "b-active.txt",
    ]
    transfer._on_table_header_clicked("upload", TRANSFER_COL_NAME)  # descending
    transfer._on_table_header_clicked("upload", TRANSFER_COL_NAME)  # sort cleared

    assert transfer._upload_sort_state.column is None
    assert _transfer_row_names(transfer, transfer.upload_table) == [
        "b-active.txt",
        "a-done.txt",
    ]


@pytest.mark.parametrize("column", [TRANSFER_COL_PROGRESS, TRANSFER_COL_SPEED, TRANSFER_COL_ACTION])
def test_transfer_dynamic_columns_ignore_header_clicks(qapp: QApplication, column: int) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-2", "b.txt"))
    transfer.add_upload_record(_upload_record("t-1", "a.txt"))

    transfer._on_table_header_clicked("upload", column)

    assert transfer._upload_sort_state.column is None
    assert _transfer_row_names(transfer, transfer.upload_table) == ["b.txt", "a.txt"]
    assert transfer.upload_table.horizontalHeader().sortIndicatorSection() == -1


def test_transfer_batch_updates_renders_once_per_direction(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch mutations render each table once on exit, not once per mutation.

    Regression guard for the folder-upload add freeze: every render inside
    one slot rebuilds all rows' action widgets, whose deferred deletes can
    only run after the slot returns, so N renders cost O(n²) live widgets
    (~60s freeze and a multi-GB RSS spike on a 157-file folder).
    """
    transfer = TransferInterface()
    counts = {"upload": 0, "download": 0}
    for direction in ("upload", "download"):
        original = getattr(transfer, f"_render_{direction}_table")

        def make_counted(direction: str, original: object) -> Callable[[], None]:
            def counted() -> None:
                counts[direction] += 1
                cast(Callable[[], None], original)()

            return counted

        monkeypatch.setattr(
            transfer, f"_render_{direction}_table", make_counted(direction, original)
        )

    with transfer.batch_updates():
        for index in range(20):
            # Non-terminal start: the test exercises render coalescing, and a
            # terminal row would correctly refuse the later status transitions.
            transfer.add_upload_record(
                _upload_record(f"u-{index}", f"u{index}.txt", status="上传中")
            )
            transfer.add_download_record(
                _upload_record(f"d-{index}", f"d{index}.txt", direction="download")
            )
            transfer.update_record("upload", f"u-{index}", status="已暂停", can_resume=True)
            transfer.remove_records("download", {f"d-{index}"})
        assert counts == {"upload": 0, "download": 0}

    assert counts == {"upload": 1, "download": 1}

    # Outside a batch a status change still renders immediately.
    transfer.update_record("upload", "u-0", status="上传中")
    assert counts["upload"] == 2

    # Nested batches coalesce into the outermost exit.
    with transfer.batch_updates():
        transfer.update_record("upload", "u-1", status="已暂停", can_resume=True)
        with transfer.batch_updates():
            transfer.update_record("upload", "u-2", status="已暂停", can_resume=True)
    assert counts["upload"] == 3


def test_progress_callback_fields_stay_coalesced(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """total_bytes/active_connections 是进度类字段，走渲染与落盘合并管道。

    回归：此前这些字段被判定为结构性变更，每条分片进度回调都立即全表
    渲染并同步写 SQLite（py-spy 实测 GUI 线程持续卡在该路径，
    4.24ms/信号 vs 合并后 0.004ms）。
    """
    saves = [0]

    class _Persistence:
        def save_record(self, record: TransferRecord) -> None:
            saves[0] += 1

        def update_record_progress(self, *args: object, **kwargs: object) -> None: ...

        def delete_records(self, *args: object, **kwargs: object) -> None: ...

        def load_history(self) -> tuple[TransferRecord, ...]:
            return ()

        def purge_stale_records(self, max_age_days: int = 30) -> tuple[tuple[str, str], ...]:
            return ()

    transfer = TransferInterface(persistence=_Persistence())
    renders = [0]
    original_render = transfer._render_upload_table

    def counting_render() -> None:
        renders[0] += 1
        original_render()

    monkeypatch.setattr(transfer, "_render_upload_table", counting_render)
    transfer.add_upload_record(_upload_record("u-1", "a.mkv", status="上传中"))
    transfer.add_upload_record(_upload_record("u-2", "b.mkv", status="上传中"))
    renders[0] = 0
    saves[0] = 0

    for done in range(1, 6):
        transfer.update_record(
            "upload", "u-1", bytes_done=done, total_bytes=100, active_connections=8
        )

    assert renders[0] == 0
    assert saves[0] == 0
    record = transfer._find_record("upload", "u-1")
    assert record is not None
    assert record.bytes_done == 5
    assert record.total_bytes == 100

    transfer.flush_progress_render()
    assert renders[0] == 1
    assert transfer.upload_table.item(0, TRANSFER_COL_PROGRESS).text().startswith("5%")

    # 状态/终态变更仍然立即渲染并整行落盘。
    transfer.update_record("upload", "u-2", status="已完成")
    assert renders[0] == 2
    assert saves[0] == 1


def test_render_fast_path_diffs_without_item_reallocation(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """行序不变的刷新走 diff 快路径：不新建 item、保留选中、只更新变化文本。

    校验中→合并中在同一状态档位，默认排序不移动这一行。"""
    transfer = TransferInterface()
    for index in range(30):
        transfer.add_download_record(
            _upload_record(
                f"d-{index}", f"ep{index:02d}.mkv", direction="download", status="校验中"
            ),
            render=False,
        )
    transfer._render_download_table()
    transfer.download_table.selectRow(3)
    assert len(transfer.download_table.selectionModel().selectedRows()) == 1

    created = [0]
    original_item = transfer_table_module.QTableWidgetItem

    class _CountingItem(original_item):  # type: ignore[misc, valid-type]
        def __init__(self, *args: object) -> None:
            created[0] += 1
            super().__init__(*args)

    monkeypatch.setattr(transfer_table_module, "QTableWidgetItem", _CountingItem)

    transfer.update_record("download", "d-5", bytes_done=50, total_bytes=100)
    transfer.update_record("download", "d-6", status="合并中")
    transfer.flush_progress_render()

    assert created[0] == 0
    assert len(transfer.download_table.selectionModel().selectedRows()) == 1
    assert transfer.download_table.item(5, TRANSFER_COL_PROGRESS).text().startswith("50%")
    assert transfer.download_table.item(6, TRANSFER_COL_STATUS).text() == "合并中"


def test_action_widgets_windowed_when_shown(qapp: QApplication) -> None:
    """显示状态下操作控件只为可视区±冗余行安装；未显示时全量安装（测试语义）。"""
    transfer = TransferInterface()
    for index in range(60):
        transfer.add_upload_record(
            _upload_record(f"u-{index}", f"ep{index:02d}.mkv", status="等待中"),
            render=False,
        )
    transfer._render_upload_table()
    table = transfer.upload_table
    assert all(table.cellWidget(row, TRANSFER_COL_ACTION) is not None for row in range(60))

    transfer._on_segment_changed("upload")  # 上传表在分段页内，切段后才可见
    transfer.resize(600, 400)
    transfer.show()
    qapp.processEvents()
    bar = table.verticalScrollBar()
    bar.setValue(bar.maximum())
    transfer.flush_progress_render()
    qapp.processEvents()

    assert table.cellWidget(59, TRANSFER_COL_ACTION) is not None
    # 60 行、可视约 4 行、冗余 20 行：滚动到底后顶部行已出窗，不再持有控件。
    assert table.cellWidget(0, TRANSFER_COL_ACTION) is None


def test_hidden_large_table_skips_widgets_until_shown(qapp: QApplication) -> None:
    """隐藏表超过阈值不建操作控件（500 行历史恢复曾因建控件耗时 1.9s）。"""
    transfer = TransferInterface()
    for index in range(250):
        transfer.add_upload_record(
            _upload_record(f"u-{index}", f"ep{index:03d}.mkv", status="等待中"),
            render=False,
        )
    transfer._render_upload_table()
    table = transfer.upload_table
    assert table.cellWidget(0, TRANSFER_COL_ACTION) is None

    transfer._on_segment_changed("upload")
    transfer.resize(600, 400)
    transfer.show()
    qapp.processEvents()
    transfer.flush_progress_render()
    qapp.processEvents()

    assert table.cellWidget(0, TRANSFER_COL_ACTION) is not None


def test_file_page_unknown_column_click_is_ignored(qapp: QApplication) -> None:
    browser = FakeFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()

    # Defensive guard: a column without a sort key (future columns) never
    # activates sorting or crashes the click handler.
    window.file_interface._on_table_header_clicked(99)

    assert window.file_interface._sort_state.column is None
    assert _file_row_names(window) == ["Folder", "report.txt"]


def test_transfer_sort_reorder_clears_stale_selection(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-2", "b.txt"))
    transfer.add_upload_record(_upload_record("t-1", "a.txt"))
    transfer.add_upload_record(_upload_record("t-3", "c.txt"))
    transfer.upload_table.selectRow(0)
    assert transfer.upload_batch_buttons["count"].text() == "已选 1 项"

    # Sorting reorders the task-id sequence, which contract 16 treats like
    # any other row shift: the stale row selection must be cleared.
    transfer._on_table_header_clicked("upload", TRANSFER_COL_NAME)

    assert _transfer_row_names(transfer, transfer.upload_table) == ["a.txt", "b.txt", "c.txt"]
    assert transfer.upload_table.selectionModel().selectedRows() == []
    assert transfer.upload_batch_buttons["count"].text() == "已选 0 项"


def test_transfer_progress_render_keeps_sorted_order_and_selection(
    qapp: QApplication,
) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-2", "b.txt", status="上传中"))
    transfer.add_upload_record(_upload_record("t-1", "a.txt", status="上传中"))
    transfer._on_table_header_clicked("upload", TRANSFER_COL_NAME)
    transfer.upload_table.selectRow(0)

    # Progress-only updates never touch the sort keys, so the coalesced
    # render must neither reshuffle rows nor wipe the selection.
    transfer.update_record("upload", "t-2", bytes_done=50)
    transfer.flush_progress_render()

    assert _transfer_row_names(transfer, transfer.upload_table) == ["a.txt", "b.txt"]
    assert [index.row() for index in transfer.upload_table.selectionModel().selectedRows()] == [0]
    assert transfer.upload_table.item(1, TRANSFER_COL_PROGRESS).text().startswith("50%")


def test_transfer_status_filter_and_sort_stacked(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(
        _upload_record("t-1", "small-done.txt", size=10, status="已完成")
    )
    transfer.add_upload_record(_upload_record("t-2", "active.txt", size=5000, status="上传中"))
    transfer.add_upload_record(
        _upload_record("t-3", "big-done.txt", size=1_000_000, status="已完成")
    )

    transfer.upload_filter_combo.setCurrentIndex(
        UPLOAD_STATUS_FILTERS.index("已完成")
    )
    transfer._on_table_header_clicked("upload", TRANSFER_COL_SIZE)
    transfer._on_table_header_clicked("upload", TRANSFER_COL_SIZE)  # descending

    assert _transfer_row_names(transfer, transfer.upload_table) == [
        "big-done.txt",
        "small-done.txt",
    ]


def test_transfer_status_filter_in_progress_aggregates_pipeline_statuses(
    qapp: QApplication,
) -> None:
    """「进行中」聚合管线阶段（等待中/上传中/创建目录中），qB 风格：
    过滤项只暴露用户心智状态；细粒度状态仍在表格状态列。"""
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-1", "queued.txt", status="等待中"))
    transfer.add_upload_record(_upload_record("t-2", "active.txt", status="上传中"))
    transfer.add_upload_record(
        _upload_record("t-3", "preparing.txt", status="创建目录中")
    )
    transfer.add_upload_record(_upload_record("t-4", "done.txt", status="已完成"))

    transfer.upload_filter_combo.setCurrentIndex(
        UPLOAD_STATUS_FILTERS.index("进行中")
    )

    assert _transfer_row_names(transfer, transfer.upload_table) == [
        "active.txt",
        "queued.txt",
        "preparing.txt",
    ]


def test_transfer_filter_counts_refresh_on_status_change(qapp: QApplication) -> None:
    """下拉项带实时计数（"失败 (1)"），状态变化后随渲染刷新；
    计数文本变化不触发过滤重入（过滤键走 itemData）。"""
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-1", "active.txt", status="上传中"))
    transfer.add_upload_record(_upload_record("t-2", "done.txt", status="已完成"))

    def combo_texts() -> dict[str, str]:
        combo = transfer.upload_filter_combo
        return {
            combo.itemData(index): combo.itemText(index)
            for index in range(combo.count())
        }

    texts = combo_texts()
    assert texts["全部"] == "全部 (2)"
    assert texts["进行中"] == "进行中 (1)"
    assert texts["已完成"] == "已完成 (1)"
    assert texts["失败"] == "失败 (0)"
    assert transfer.upload_status_filter == "全部"

    transfer.update_record("upload", "t-1", status="失败", error="HTTP 500")
    texts = combo_texts()
    assert texts["进行中"] == "进行中 (0)"
    assert texts["失败"] == "失败 (1)"
    assert texts["已完成"] == "已完成 (1)"
    # 计数刷新（setItemText）不改变当前选中过滤
    assert transfer.upload_status_filter == "全部"


def test_transfer_download_filter_in_progress_aggregates_pipeline_statuses(
    qapp: QApplication,
) -> None:
    """下载侧「进行中」聚合 等待中/校验中/下载中/合并中。"""
    transfer = TransferInterface()
    transfer.add_download_record(
        _upload_record("d-1", "queued.bin", direction="download", status="等待中")
    )
    transfer.add_download_record(
        _upload_record("d-2", "active.bin", direction="download", status="下载中")
    )
    transfer.add_download_record(
        _upload_record("d-3", "merging.bin", direction="download", status="合并中")
    )
    transfer.add_download_record(
        _upload_record("d-4", "done.bin", direction="download", status="已完成")
    )

    transfer.download_filter_combo.setCurrentIndex(
        DOWNLOAD_STATUS_FILTERS.index("进行中")
    )

    assert _transfer_row_names(transfer, transfer.download_table) == [
        "active.bin",
        "queued.bin",
        "merging.bin",
    ]


def test_transfer_batch_delete_targets_visible_rows_under_sort(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-2", "b.txt", status="失败"))
    transfer.add_upload_record(_upload_record("t-1", "a.txt", status="已完成"))
    emitted: list[tuple[str, set[str]]] = []
    transfer.remove_records_requested.connect(
        lambda direction, task_ids: emitted.append((direction, set(task_ids)))
    )
    transfer._on_table_header_clicked("upload", TRANSFER_COL_NAME)

    # Ascending order puts a.txt at row 0; the batch delete must hit the
    # displayed row, not the backing list's row 0 (b.txt).
    transfer.upload_table.selectRow(0)
    transfer._request_delete_selected("upload")

    assert emitted == [("upload", {"t-1"})]


def test_transfer_download_header_click_is_independent(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-2", "b.txt"))
    transfer.add_upload_record(_upload_record("t-1", "a.txt"))
    transfer.add_download_record(
        TransferRecord(
            task_id="d-2",
            direction="download",
            name="y.txt",
            size=10,
            status="下载中",
        )
    )
    transfer.add_download_record(
        TransferRecord(
            task_id="d-1",
            direction="download",
            name="x.txt",
            size=10,
            status="下载中",
        )
    )

    transfer._on_table_header_clicked("download", TRANSFER_COL_NAME)

    assert _transfer_row_names(transfer, transfer.download_table) == ["x.txt", "y.txt"]
    assert transfer._upload_sort_state.column is None
    assert _transfer_row_names(transfer, transfer.upload_table) == ["b.txt", "a.txt"]


def test_transfer_sort_persists_across_segment_switch(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload_record("t-2", "b.txt"))
    transfer.add_upload_record(_upload_record("t-1", "a.txt"))
    transfer._on_table_header_clicked("upload", TRANSFER_COL_NAME)

    transfer._on_segment_changed("download")
    transfer._on_segment_changed("upload")

    assert _transfer_row_names(transfer, transfer.upload_table) == ["a.txt", "b.txt"]
    assert transfer.upload_table.horizontalHeader().sortIndicatorSection() == TRANSFER_COL_NAME
