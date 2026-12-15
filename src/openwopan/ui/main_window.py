from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from PySide6.QtCore import (
    QObject,
    QPoint,
    Qt,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QListWidget,
    QMainWindow,
    QMenu,
    QRadioButton,
    QSplitter,
    QStackedWidget,
    QTableWidgetItem,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    Action,
    BodyLabel,
    BreadcrumbBar,
    CardWidget,
    ComboBox,
    ExpandLayout,
    FluentIcon,
    FluentWindow,
    IconWidget,
    IndeterminateProgressBar,
    InfoBar,
    LineEdit,
    MessageBox,
    NavigationInterface,
    NavigationItemPosition,
    PrimaryPushButton,
    PrimaryPushSettingCard,
    ProgressBar,
    PushButton,
    PushSettingCard,
    RoundMenu,
    ScrollArea,
    SearchLineEdit,
    SettingCard,
    SettingCardGroup,
    SpinBox,
    SplitPushButton,
    SwitchSettingCard,
    TableWidget,
    ToolButton,
    TreeWidget,
)

from openwopan import __version__
from openwopan.app.directory_requests import DirectoryCoordinator, DirectoryResponse
from openwopan.app.file_browser import (
    FileBrowserBackend,
    FileBrowserError,
    FileBrowserLoginRequiredError,
    plan_transfer_batch,
)
from openwopan.app.logging_config import app_log_path, set_logging_level
from openwopan.auth.session import AuthSession
from openwopan.storage.settings import AppSettings, app_settings_path, save_app_settings
from openwopan.storage.transfer_records import TransferRecordStore
from openwopan.tasks.download import DownloadTaskControl, DownloadTaskRecord
from openwopan.tasks.scheduler import DownloadTaskEvent
from openwopan.tasks.transfer_record import (
    TERMINAL_TRANSFER_STATUSES as _TERMINAL_TRANSFER_STATUSES,
)
from openwopan.tasks.transfer_record import TransferRecord as _TransferRecord
from openwopan.tasks.transfer_record import (
    TransferRecordPersistence as _TransferRecordPersistence,
)
from openwopan.tasks.upload import (
    FolderUploadJob,
    MergeUploadEstimate,
    UploadBatchSummary,
    UploadConflictResolution,
    UploadTarget,
    UploadTaskRecord,
    find_upload_conflicts,
    format_upload_summary,
    make_upload_task_id,
    resolve_upload_targets,
    scan_folder_tree,
    scan_upload_inputs,
    server_file_name,
)
from openwopan.tasks.upload_types import UploadTaskEvent, UploadTaskSnapshot
from openwopan.ui.formatting import format_bytes as _format_bytes
from openwopan.ui.formatting import format_items_summary as _format_items_summary
from openwopan.ui.formatting import format_kind as _format_kind
from openwopan.ui.formatting import format_size as _format_size
from openwopan.ui.recycle_interface import RecycleInterface
from openwopan.ui.search_window import SearchResultsWindow
from openwopan.ui.table_view import (
    FRAME_STYLE,
    NO_MATCH_TEXT,
    TableSortState,
    cycle_sort_state,
    sorted_view,
    sync_sort_indicator,
)
from openwopan.ui.target_folder_dialog import (
    TargetEntry,
    TargetFolderDialog,
    TransferConflictDialog,
    TransferMode,
    mode_label,
)
from openwopan.ui.transfer_center import TransferInterface
from openwopan.ui.transfer_records import (
    ACTIVE_DOWNLOAD_STATUSES,
    ACTIVE_UPLOAD_STATUSES,
    DOWNLOAD_STATUS_FILTERS,
    TRANSFER_STATUS_SORT_RANK,
    TRANSFER_STATUS_SORT_UNKNOWN_RANK,
    UPLOAD_ACTIVE_FILTER_STATUSES,
    UPLOAD_STATUS_FILTERS,
)
from openwopan.ui.transfer_table import (
    TRANSFER_ACTION_BUTTON_SIZE,
    TRANSFER_ACTION_COLUMN_WIDTH,
    TRANSFER_COL_ACTION,
    TRANSFER_COL_NAME,
    TRANSFER_COL_PROGRESS,
    TRANSFER_COL_SIZE,
    TRANSFER_COL_SPEED,
    TRANSFER_COL_STATUS,
    TRANSFER_TABLE_HEADERS,
)
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanCloudUsage, WopanItem, WopanItemKind, WopanRecycleItem

# Public surface of the window module. The transfer domain model lives in
# ``openwopan.tasks.transfer_record``; it is intentionally not re-exported here
# (private ``_TransferRecord`` aliases keep the old import path unavailable).
__all__ = [
    "ACTIVE_DOWNLOAD_STATUSES",
    "ACTIVE_UPLOAD_STATUSES",
    "AccountInterface",
    "BrowserOperationWorker",
    "BreadcrumbEntry",
    "DOWNLOAD_STATUS_FILTERS",
    "DownloadConflictDialog",
    "DownloadWorker",
    "DroppableTableWidget",
    "FILE_COL_KIND",
    "FILE_COL_NAME",
    "FILE_COL_SIZE",
    "FILE_SPLITTER_STRETCH_FACTORS",
    "FILE_TYPE_FILTER_ALL",
    "FILE_TYPE_FILTER_FILES",
    "FILE_TYPE_FILTER_FOLDERS",
    "FILE_TYPE_FILTERS",
    "FileInterface",
    "MainWindow",
    "MAIN_WINDOW_DEFAULT_SIZE",
    "MAIN_WINDOW_MINIMUM_SIZE",
    "NameInputDialog",
    "PendingFolderUpload",
    "PlaceholderInterface",
    "ROOT_DISPLAY_NAME",
    "SettingsInterface",
    "THREAD_JOIN_TIMEOUT_MS",
    "TRANSFER_ACTION_BUTTON_SIZE",
    "TRANSFER_ACTION_COLUMN_WIDTH",
    "TRANSFER_COL_ACTION",
    "TRANSFER_COL_NAME",
    "TRANSFER_COL_PROGRESS",
    "TRANSFER_COL_SIZE",
    "TRANSFER_COL_SPEED",
    "TRANSFER_COL_STATUS",
    "TRANSFER_STATUS_SORT_RANK",
    "TRANSFER_STATUS_SORT_UNKNOWN_RANK",
    "TRANSFER_TABLE_HEADERS",
    "TransferInterface",
    "UPLOAD_ACTIVE_FILTER_STATUSES",
    "UPLOAD_STATUS_FILTERS",
    "UploadConflictDialog",
    "UploadScanWorker",
    "UploadSummaryDialog",
]

MAIN_WINDOW_DEFAULT_SIZE = (900, 600)
MAIN_WINDOW_MINIMUM_SIZE = (800, 600)


def _join_distinct_errors(*errors: str | None) -> str:
    """Merge error texts from rows describing the same upload (dedup, keep order)."""
    joined: list[str] = []
    for error in errors:
        text = (error or "").strip()
        if text and text not in joined:
            joined.append(text)
    return "；".join(joined)


FILE_SPLITTER_STRETCH_FACTORS = (1, 6)
ROOT_DISPLAY_NAME = "/"
FILE_COL_NAME = 0
FILE_COL_KIND = 1
FILE_COL_SIZE = 2
FILE_TYPE_FILTER_ALL = "全部"
FILE_TYPE_FILTER_FOLDERS = "仅文件夹"
FILE_TYPE_FILTER_FILES = "仅文件"
FILE_TYPE_FILTERS = (FILE_TYPE_FILTER_ALL, FILE_TYPE_FILTER_FOLDERS, FILE_TYPE_FILTER_FILES)
THREAD_JOIN_TIMEOUT_MS = 3000
DownloadConflictResolution = Literal["skip", "copy"]
LOGGER = logging.getLogger(__name__)
# Keep abandoned (unjoinable) worker threads alive: dropping the last Python
# reference would delete a still-running QThread and abort the process.
_THREAD_KEEP_ALIVE: set[QThread] = set()
# Finished handlers release worker wrappers on the GUI thread; avoid direct
# finished -> worker.deleteLater, which can destroy PySide wrappers on macOS.
FIF = FluentIcon


def _is_offscreen_platform() -> bool:
    return os.environ.get("QT_QPA_PLATFORM") == "offscreen"


if TYPE_CHECKING:

    class _MainWindowBase(QMainWindow):
        """Type-checking base; runtime may use FluentWindow."""

elif _is_offscreen_platform():

    class _MainWindowBase(QMainWindow):
        """QMainWindow fallback avoids qframelesswindow offscreen crashes."""

else:  # pragma: no cover - docs/testing-exemptions.md

    class _MainWindowBase(FluentWindow):
        """Runtime base matching the sibling 123pan-open shell."""


@dataclass(frozen=True, slots=True)
class BreadcrumbEntry:
    """OpenWoPan-owned breadcrumb state."""

    item_id: str
    name: str


class NameInputDialog(QDialog):
    """Fluent-style name input dialog for create-folder and rename flows."""

    def __init__(
        self,
        *,
        title: str,
        hint: str,
        default_text: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(400, 180)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(40, 30, 40, 30)
        layout.setSpacing(20)

        title_label = BodyLabel(title, self)
        title_label.setObjectName("dialogTitle")
        layout.addWidget(title_label, alignment=Qt.AlignmentFlag.AlignCenter)

        hint_label = BodyLabel(hint, self)
        layout.addWidget(hint_label, alignment=Qt.AlignmentFlag.AlignCenter)

        self._name_input = LineEdit(self)
        self._name_input.setText(default_text)
        self._name_input.selectAll()
        self._name_input.returnPressed.connect(self._accept_if_valid)
        layout.addWidget(self._name_input)

        button_layout = QHBoxLayout()
        button_layout.addStretch(1)
        cancel_button = PushButton("取消", self)
        cancel_button.setMinimumWidth(96)
        cancel_button.clicked.connect(self.reject)
        ok_button = PrimaryPushButton("确定", self)
        ok_button.setMinimumWidth(96)
        ok_button.clicked.connect(self._accept_if_valid)
        button_layout.addWidget(cancel_button)
        button_layout.addWidget(ok_button)
        layout.addLayout(button_layout)

    def name_text(self) -> str:
        """Return the normalized input text."""
        return self._name_input.text().strip()

    def _accept_if_valid(self) -> None:
        if self.name_text():
            self.accept()


class BrowserOperationWorker(QObject):
    """Run one blocking file-browser operation in a worker thread."""

    succeeded = Signal(object)
    failed = Signal(str)
    login_required = Signal(str)

    def __init__(self, operation: Callable[[], object]) -> None:
        super().__init__()
        self._operation = operation

    def run(self) -> None:
        """Run the operation and emit exactly one terminal signal."""
        try:
            result = self._operation()
        except FileBrowserLoginRequiredError as exc:
            self.login_required.emit(str(exc))
        except FileBrowserError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            LOGGER.exception("main_window.operation.unexpected_error")
            self.failed.emit(str(exc))
        else:
            self.succeeded.emit(result)


class DownloadWorker(QObject):
    """Background worker for one ordinary file download."""

    progress = Signal(object, object, str)
    status_changed = Signal(str, str)
    connections_changed = Signal(int, int, str)
    succeeded = Signal(str, str, str)
    stopped = Signal(str, str)
    failed = Signal(str, str)
    login_required = Signal(str, str)

    def __init__(
        self,
        file_browser: FileBrowserBackend,
        item: WopanItem,
        local_path: Path,
        task_id: str,
        control: DownloadTaskControl,
        *,
        generation: int | None = None,
    ) -> None:
        super().__init__()
        self._file_browser = file_browser
        self._item = item
        self._local_path = local_path
        self._task_id = task_id
        self._control = control
        # Execution generation at launch; the window reads it off the emitting
        # worker (QObject.sender) so slots can reject closed-execution callbacks.
        self.generation = generation

    def run(self) -> None:
        """Run the blocking download in a worker thread."""
        try:
            result = self._file_browser.download_file(
                self._item,
                self._local_path,
                lambda bytes_done, total_bytes: self.progress.emit(
                    bytes_done, total_bytes, self._task_id
                ),
                status_callback=lambda status: self.status_changed.emit(status, self._task_id),
                connection_callback=lambda active, maximum: self.connections_changed.emit(
                    active, maximum, self._task_id
                ),
                control=self._control,
                task_id=self._task_id,
            )
        except FileBrowserLoginRequiredError as exc:
            self.login_required.emit(str(exc), self._task_id)
        except FileBrowserError as exc:
            self.failed.emit(str(exc), self._task_id)
        except Exception as exc:
            LOGGER.exception("main_window.download.unexpected_error")
            self.failed.emit(str(exc), self._task_id)
        else:
            status = getattr(result, "status", "已完成")
            if status == "已完成":
                self.succeeded.emit(self._item.name, str(self._local_path), self._task_id)
                return
            self.stopped.emit(str(status), self._task_id)


class UploadScanWorker(QObject):
    """Scan dropped local paths without touching the GUI thread."""

    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, paths: tuple[Path, ...]) -> None:
        super().__init__()
        self._paths = paths

    def run(self) -> None:
        try:
            self.succeeded.emit(scan_upload_inputs(self._paths))
        except Exception as exc:
            sanitized_error = RuntimeError(f"upload scan failed: {type(exc).__name__}")
            LOGGER.exception(
                "main_window.upload_scan.unexpected_error error_type=%s",
                type(exc).__name__,
                exc_info=(type(sanitized_error), sanitized_error, exc.__traceback__),
            )
            self.failed.emit(str(exc))


class UploadSummaryDialog(QDialog):
    """Confirm a bounded local upload summary and any cloud-name conflicts."""

    def __init__(
        self,
        summary: UploadBatchSummary,
        target_name: str,
        parent: QWidget,
        *,
        conflicts: tuple[Path, ...] = (),
        merge_estimate: MergeUploadEstimate | None = None,
    ) -> None:
        super().__init__(parent)
        self._skip_conflicts_button: QRadioButton | None = None
        self._merge_conflicts_button: QRadioButton | None = None
        self.setWindowTitle("确认上传")
        self.resize(640, 420)
        layout = QVBoxLayout(self)
        layout.addWidget(BodyLabel(format_upload_summary(summary), self))
        layout.addWidget(BodyLabel(f"目标云端目录：{target_name}", self))
        if summary.folder_count > 0 and summary.file_count == 0:
            layout.addWidget(BodyLabel("所选文件夹为空，不会创建文件上传任务。", self))
        preview = QListWidget(self)
        conflict_paths = set(conflicts)
        for entry in summary.preview:
            marker = "（重复）" if entry.local_path in conflict_paths else ""
            preview.addItem(
                f"{marker}{entry.display_name}  ({entry.kind}, {_format_bytes(entry.size)})"
            )
        if summary.omitted_count:
            preview.addItem(f"另有 {summary.omitted_count} 项")
        layout.addWidget(preview, 1)

        if conflicts:
            layout.addWidget(BodyLabel(f"发现 {len(conflicts)} 个同名项目", self))
            skip_button = QRadioButton("跳过冲突", self)
            self._skip_conflicts_button = skip_button
            if merge_estimate is not None:
                merge_button = QRadioButton(
                    f"合并（跳过已存在的文件，补传缺失文件）——预计新增 "
                    f"{merge_estimate.files_to_upload} 个任务",
                    self,
                )
            else:
                merge_button = QRadioButton("合并（跳过已存在的文件，补传缺失文件）", self)
            self._merge_conflicts_button = merge_button
            copy_button = QRadioButton("保留副本", self)
            skip_button.setChecked(True)
            layout.addWidget(skip_button)
            layout.addWidget(merge_button)
            layout.addWidget(copy_button)
            decision_label = BodyLabel("", self)
            decision_label.setObjectName("uploadDecisionLabel")
            layout.addWidget(decision_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok, self
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        if conflicts:
            confirm_button = buttons.button(QDialogButtonBox.StandardButton.Ok)

            def update_choice() -> None:
                resolution = self.resolution()
                if resolution == "skip":
                    count = len(summary.top_paths) - len(conflicts)
                    # 文件夹批次按文件展开为多个任务，此计数以顶层项目为单位。
                    decision_label.setText(f"将添加 {count} 个上传项目（同名跳过）")
                    confirm_button.setEnabled(count > 0)
                elif resolution == "merge":
                    if merge_estimate is not None:
                        detail = f"合并：预计新增 {merge_estimate.files_to_upload} 个上传任务"
                        if merge_estimate.files_skipped:
                            detail += f"（跳过 {merge_estimate.files_skipped} 个已存在文件）"
                        decision_label.setText(detail)
                    else:
                        decision_label.setText(
                            "同名文件夹将合并续传：只补传缺失文件，已存在的同名文件跳过"
                        )
                    confirm_button.setEnabled(True)
                else:
                    decision_label.setText(
                        f"将添加 {len(summary.top_paths)} 个上传项目（同名的按副本重命名）"
                    )
                    confirm_button.setEnabled(True)

            skip_button.toggled.connect(lambda _checked: update_choice())
            merge_button.toggled.connect(lambda _checked: update_choice())
            update_choice()

    def resolution(self) -> UploadConflictResolution:
        merge_button = getattr(self, "_merge_conflicts_button", None)
        if merge_button is not None and merge_button.isChecked():
            return "merge"
        if self._skip_conflicts_button is not None and self._skip_conflicts_button.isChecked():
            return "skip"
        return "copy"


class UploadConflictDialog(QDialog):
    """Choose how to handle top-level upload name conflicts."""

    def __init__(self, conflicts: tuple[Path, ...], parent: QWidget) -> None:
        super().__init__(parent)
        self._resolution: UploadConflictResolution | None = None
        self.setWindowTitle("处理同名上传项目")
        layout = QVBoxLayout(self)
        layout.addWidget(
            BodyLabel(
                f"发现 {len(conflicts)} 个同名项目，请选择冲突处理方式。",
                self,
            )
        )
        preview = QListWidget(self)
        for path in conflicts[:20]:
            preview.addItem(path.name)
        if len(conflicts) > 20:
            preview.addItem(f"另有 {len(conflicts) - 20} 项")
        layout.addWidget(preview)

        buttons = QDialogButtonBox(self)
        skip_button = buttons.addButton("跳过冲突", QDialogButtonBox.ButtonRole.DestructiveRole)
        copy_button = buttons.addButton("保留副本", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel_button = buttons.addButton("取消本批次", QDialogButtonBox.ButtonRole.RejectRole)
        skip_button.clicked.connect(lambda: self._finish("skip"))
        copy_button.clicked.connect(lambda: self._finish("copy"))
        cancel_button.clicked.connect(self.reject)
        layout.addWidget(buttons)

    def resolution(self) -> UploadConflictResolution | None:
        """Return the selected resolution, or None when the batch was cancelled."""
        return self._resolution

    def _finish(self, resolution: UploadConflictResolution) -> None:
        self._resolution = resolution
        self.accept()


class DownloadConflictDialog(QDialog):
    """Choose how to handle existing local download targets."""

    def __init__(self, conflicts: tuple[Path, ...], parent: QWidget) -> None:
        super().__init__(parent)
        self._resolution: DownloadConflictResolution | None = None
        self.setWindowTitle("处理下载文件冲突")
        layout = QVBoxLayout(self)
        layout.addWidget(
            BodyLabel(
                f"发现 {len(conflicts)} 个本地目标冲突，请选择处理方式。",
                self,
            )
        )
        preview = QListWidget(self)
        for conflict in conflicts[:20]:
            preview.addItem(conflict.name)
        if len(conflicts) > 20:
            preview.addItem(f"另有 {len(conflicts) - 20} 项")
        layout.addWidget(preview)

        buttons = QDialogButtonBox(self)
        skip_button = buttons.addButton("跳过冲突", QDialogButtonBox.ButtonRole.DestructiveRole)
        copy_button = buttons.addButton("保留副本", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel_button = buttons.addButton("取消本批次", QDialogButtonBox.ButtonRole.RejectRole)
        skip_button.clicked.connect(lambda: self._finish("skip"))
        copy_button.clicked.connect(lambda: self._finish("copy"))
        cancel_button.clicked.connect(self.reject)
        layout.addWidget(buttons)

    def resolution(self) -> DownloadConflictResolution | None:
        """Return the selected resolution, or None when cancelled."""
        return self._resolution

    def _finish(self, resolution: DownloadConflictResolution) -> None:
        self._resolution = resolution
        self.accept()


class DroppableTableWidget(TableWidget):
    """Accept local file URLs and pass paths to the owning file page."""

    paths_dropped = Signal(object)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event: object) -> None:
        mime_data = event.mimeData()  # type: ignore[attr-defined]
        urls = mime_data.urls()
        if urls and all(url.isLocalFile() for url in urls):
            event.acceptProposedAction()  # type: ignore[attr-defined]
        else:
            event.ignore()  # type: ignore[attr-defined]

    def dragMoveEvent(self, event: object) -> None:
        mime_data = event.mimeData()  # type: ignore[attr-defined]
        urls = mime_data.urls()
        if urls and all(url.isLocalFile() for url in urls):
            event.acceptProposedAction()  # type: ignore[attr-defined]
        else:
            event.ignore()  # type: ignore[attr-defined]

    def dropEvent(self, event: object) -> None:
        urls = event.mimeData().urls()  # type: ignore[attr-defined]
        if urls and all(url.isLocalFile() for url in urls):
            LOGGER.info("main_window.upload_drop.received count=%s", len(urls))
            self.paths_dropped.emit(tuple(Path(url.toLocalFile()) for url in urls))
            event.acceptProposedAction()  # type: ignore[attr-defined]
            LOGGER.info("main_window.upload_drop.dispatched count=%s", len(urls))
        else:
            event.ignore()  # type: ignore[attr-defined]


class PlaceholderInterface(QWidget):
    """Navigation placeholder for stages that are visible but not implemented yet."""

    def __init__(self, title: str, message: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(title.replace(" ", ""))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 24)
        layout.setSpacing(12)
        title_label = BodyLabel(title, self)
        title_label.setObjectName("pageTitle")
        message_label = BodyLabel(message, self)
        message_label.setWordWrap(True)
        layout.addWidget(title_label)
        layout.addWidget(message_label)
        layout.addStretch(1)


def _file_kind_rank(item: WopanItem) -> int:
    return 0 if item.kind is WopanItemKind.FOLDER else 1


# File-page header-click sort keys (design.md: data-level, casefold names,
# folders before files, numeric sizes with None folded to 0).
FILE_TABLE_SORT_KEYS: dict[int, Callable[[WopanItem], object]] = {
    FILE_COL_NAME: lambda item: item.name.casefold(),
    FILE_COL_KIND: _file_kind_rank,
    FILE_COL_SIZE: lambda item: item.size or 0,
}

@dataclass(frozen=True, slots=True)
class PendingFolderUpload:
    """One folder upload waiting for its preparation slot."""

    local_path: Path
    parent_id: str
    root_name: str | None
    record_id: str
    merge: bool = False


class AccountInterface(QWidget):
    """Account page aligned with the sibling Fluent client."""

    refresh_all_requested = Signal()
    logout_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AccountInterface")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 24)
        layout.setSpacing(12)

        self.account_group = SettingCardGroup("账户信息", self)
        self.account_card = SettingCard(
            FIF.PEOPLE,
            "账户",
            "当前登录的账户信息",
            self.account_group,
        )
        self.account_value_label = BodyLabel("--", self.account_card)
        self.account_card.hBoxLayout.addWidget(
            self.account_value_label,
            0,
            Qt.AlignmentFlag.AlignRight,
        )
        self.account_card.hBoxLayout.addSpacing(16)

        self.usage_card = SettingCard(
            FIF.CLOUD,
            "云盘空间",
            "当前账号的网盘容量",
            self.account_group,
        )
        self.usage_value_label = BodyLabel("-- / --", self.usage_card)
        self.usage_card.hBoxLayout.addWidget(
            self.usage_value_label,
            0,
            Qt.AlignmentFlag.AlignRight,
        )
        self.usage_card.hBoxLayout.addSpacing(16)

        self.refresh_all_card = PushSettingCard(
            "刷新",
            FIF.UPDATE,
            "刷新所有信息",
            "重新获取用户数据和当前文件列表",
            self.account_group,
        )
        self.logout_card = PushSettingCard(
            "退出登录",
            FIF.CLOSE,
            "退出登录",
            "清除当前登录状态并返回登录页",
            self.account_group,
        )

        self.account_group.addSettingCard(self.account_card)
        self.account_group.addSettingCard(self.usage_card)
        self.account_group.addSettingCard(self.refresh_all_card)
        self.account_group.addSettingCard(self.logout_card)
        layout.addWidget(self.account_group)
        layout.addStretch(1)

        self.refresh_all_card.clicked.connect(self.refresh_all_requested.emit)
        self.logout_card.clicked.connect(self.logout_requested.emit)

    def set_session(self, session: AuthSession | None) -> None:
        """Render the current session without exposing sensitive material."""
        if session is None:
            self.account_value_label.setText("--")
            return
        display_name = session.display_name or "未命名账户"
        self.account_value_label.setText(f"{display_name} / {_mask_account_id(session.account_id)}")

    def set_usage(self, usage: WopanCloudUsage | None) -> None:
        """Render cloud usage."""
        if usage is None:
            self.usage_value_label.setText("-- / --")
            return
        self.usage_value_label.setText(_format_usage_value(usage))


class SettingsInterface(ScrollArea):
    """Settings page using Fluent setting cards."""

    settings_changed = Signal(object)
    _LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    _RETRY_ATTEMPTS = ["0", "1", "2", "3", "4", "5"]

    def __init__(
        self,
        settings: AppSettings,
        *,
        settings_path: Path | None = None,
        log_path: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent=parent)
        self._settings = settings
        self._settings_path = settings_path or app_settings_path()
        self._log_path = log_path or app_log_path()
        self.scroll_widget = QWidget()
        self.expand_layout = ExpandLayout(self.scroll_widget)

        self.startup_group = SettingCardGroup("启动", self.scroll_widget)
        self.stay_logged_in_card = SwitchSettingCard(
            FIF.SYNC,
            "启动时自动恢复登录",
            "启动时尝试复用上次登录状态",
            parent=self.startup_group,
        )
        self.stay_logged_in_card.setChecked(settings.stay_logged_in)

        self.transfer_group = SettingCardGroup("传输设置", self.scroll_widget)
        self.download_folder_card = PushSettingCard(
            "选择文件夹",
            FIF.DOWNLOAD,
            "下载目录",
            str(settings.default_download_path),
            self.transfer_group,
        )
        self.ask_download_location_card = SwitchSettingCard(
            FIF.DOWNLOAD,
            "每次询问下载位置",
            "下载文件时是否每次都询问保存位置",
            parent=self.transfer_group,
        )
        self.ask_download_location_card.setChecked(settings.ask_download_location)
        self.download_threads_card = SettingCard(
            FIF.DOWNLOAD,
            "下载线程数",
            "单个下载任务的最大线程数（1-16）",
            self.transfer_group,
        )
        self.download_threads_spin_box = self._build_spin_box(
            self.download_threads_card,
            1,
            16,
            settings.max_download_threads,
        )
        self.upload_threads_card = SettingCard(
            FIF.UP,
            "上传线程数",
            "单个上传任务的最大线程数（1-16）",
            self.transfer_group,
        )
        self.upload_threads_spin_box = self._build_spin_box(
            self.upload_threads_card,
            1,
            16,
            settings.max_upload_threads,
        )
        self.concurrent_downloads_card = SettingCard(
            FIF.DOWNLOAD,
            "同时下载任务数",
            "允许同时进行的下载任务数（1-5）",
            self.transfer_group,
        )
        self.concurrent_downloads_spin_box = self._build_spin_box(
            self.concurrent_downloads_card,
            1,
            5,
            settings.max_concurrent_downloads,
        )
        self.concurrent_uploads_card = SettingCard(
            FIF.UP,
            "同时上传任务数",
            "允许同时进行的上传任务数（1-5）",
            self.transfer_group,
        )
        self.concurrent_uploads_spin_box = self._build_spin_box(
            self.concurrent_uploads_card,
            1,
            5,
            settings.max_concurrent_uploads,
        )
        self.retry_attempts_card = SettingCard(
            FIF.SYNC,
            "分块重试次数",
            "上传/下载分块失败后的重试次数",
            self.transfer_group,
        )
        self.retry_attempts_combo_box = ComboBox(self.retry_attempts_card)
        self.retry_attempts_combo_box.addItems(self._RETRY_ATTEMPTS)
        self.retry_attempts_combo_box.setCurrentIndex(settings.retry_max_attempts)
        self.retry_attempts_combo_box.setFixedWidth(120)
        self.retry_attempts_card.hBoxLayout.addWidget(self.retry_attempts_combo_box)
        self.retry_attempts_card.hBoxLayout.addSpacing(16)
        self.download_part_size_card = SettingCard(
            FIF.DOWNLOAD,
            "下载分片大小",
            "单个下载分片大小（4-32 MB）",
            self.transfer_group,
        )
        self.download_part_size_spin_box = self._build_spin_box(
            self.download_part_size_card,
            4,
            32,
            settings.download_part_size_mb,
        )
        self.download_part_mode_card = SettingCard(
            FIF.DOWNLOAD,
            "下载分片模式",
            "自动按文件大小选择分片，或使用固定分片大小",
            self.transfer_group,
        )
        self.download_part_mode_combo_box = ComboBox(self.download_part_mode_card)
        self.download_part_mode_combo_box.addItems(["自动", "固定大小"])
        self.download_part_mode_combo_box.setCurrentIndex(
            1 if settings.download_part_mode == "fixed" else 0
        )
        self.download_part_mode_combo_box.setFixedWidth(120)
        self.download_part_mode_card.hBoxLayout.addWidget(self.download_part_mode_combo_box)
        self.download_part_mode_card.hBoxLayout.addSpacing(16)
        self.upload_part_size_card = SettingCard(
            FIF.UP,
            "上传分片大小",
            "单个上传分片大小（5-16 MB）",
            self.transfer_group,
        )
        self.upload_part_size_spin_box = self._build_spin_box(
            self.upload_part_size_card,
            5,
            16,
            settings.upload_part_size_mb,
        )

        self.about_group = SettingCardGroup("关于", self.scroll_widget)
        self.log_level_card = SettingCard(
            FIF.DOCUMENT,
            "日志级别",
            "设置程序日志的详细程度",
            self.about_group,
        )
        self.log_level_combo_box = ComboBox(self.log_level_card)
        self.log_level_combo_box.addItems(self._LOG_LEVELS)
        self.log_level_combo_box.setCurrentIndex(self._LOG_LEVELS.index(settings.log_level))
        self.log_level_combo_box.setFixedWidth(120)
        self.log_level_card.hBoxLayout.addWidget(self.log_level_combo_box)
        self.log_level_card.hBoxLayout.addSpacing(16)

        self.open_log_file_card = PushSettingCard(
            "打开日志",
            FIF.DOCUMENT,
            "日志文件",
            str(self._log_path),
            self.about_group,
        )
        self.open_settings_folder_card = PushSettingCard(
            "打开位置",
            FIF.FOLDER,
            "配置文件",
            str(self._settings_path),
            self.about_group,
        )
        self.about_card = PrimaryPushSettingCard(
            "OpenWoPan",
            FIF.INFO,
            "关于",
            f"版本 {__version__}",
            self.about_group,
        )

        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setViewportMargins(0, 0, 0, 20)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(
            "SettingsInterface { background: transparent; border: none; }"
            "SettingsInterface > QWidget { background: transparent; }"
        )
        self.viewport().setAutoFillBackground(False)
        self.viewport().setStyleSheet("background: transparent;")
        self.scroll_widget.setAutoFillBackground(False)
        self.scroll_widget.setStyleSheet("background: transparent;")
        self.setWidget(self.scroll_widget)
        self.setWidgetResizable(True)
        self.setObjectName("SettingsInterface")

        self.startup_group.addSettingCard(self.stay_logged_in_card)
        self.transfer_group.addSettingCard(self.download_folder_card)
        self.transfer_group.addSettingCard(self.ask_download_location_card)
        self.transfer_group.addSettingCard(self.download_threads_card)
        self.transfer_group.addSettingCard(self.upload_threads_card)
        self.transfer_group.addSettingCard(self.concurrent_downloads_card)
        self.transfer_group.addSettingCard(self.concurrent_uploads_card)
        self.transfer_group.addSettingCard(self.retry_attempts_card)
        self.transfer_group.addSettingCard(self.download_part_size_card)
        self.transfer_group.addSettingCard(self.download_part_mode_card)
        self.transfer_group.addSettingCard(self.upload_part_size_card)
        self.about_group.addSettingCard(self.log_level_card)
        self.about_group.addSettingCard(self.open_log_file_card)
        self.about_group.addSettingCard(self.open_settings_folder_card)
        self.about_group.addSettingCard(self.about_card)
        self.expand_layout.setSpacing(28)
        self.expand_layout.setContentsMargins(36, 10, 36, 0)
        self.expand_layout.addWidget(self.startup_group)
        self.expand_layout.addWidget(self.transfer_group)
        self.expand_layout.addWidget(self.about_group)

        self.stay_logged_in_card.checkedChanged.connect(self._on_stay_logged_in_changed)
        self.download_folder_card.clicked.connect(self._on_download_folder_clicked)
        self.ask_download_location_card.checkedChanged.connect(
            self._on_ask_download_location_changed
        )
        self.download_threads_spin_box.valueChanged.connect(self._on_download_threads_changed)
        self.upload_threads_spin_box.valueChanged.connect(self._on_upload_threads_changed)
        self.concurrent_downloads_spin_box.valueChanged.connect(
            self._on_concurrent_downloads_changed
        )
        self.concurrent_uploads_spin_box.valueChanged.connect(self._on_concurrent_uploads_changed)
        self.retry_attempts_combo_box.currentIndexChanged.connect(self._on_retry_attempts_changed)
        self.download_part_size_spin_box.valueChanged.connect(self._on_download_part_size_changed)
        self.download_part_mode_combo_box.currentIndexChanged.connect(
            self._on_download_part_mode_changed
        )
        self.upload_part_size_spin_box.valueChanged.connect(self._on_upload_part_size_changed)
        self.log_level_combo_box.currentIndexChanged.connect(self._on_log_level_changed)
        self.open_log_file_card.clicked.connect(self._open_log_file)
        self.open_settings_folder_card.clicked.connect(self._open_settings_folder)

    def settings(self) -> AppSettings:
        """Return the current in-memory settings."""
        return self._settings

    def _build_spin_box(
        self,
        card: SettingCard,
        minimum: int,
        maximum: int,
        value: int,
    ) -> SpinBox:
        spin_box = SpinBox(card)
        spin_box.setRange(minimum, maximum)
        spin_box.setValue(value)
        spin_box.setFixedWidth(120)
        card.hBoxLayout.addWidget(spin_box)
        card.hBoxLayout.addSpacing(16)
        return spin_box

    def _replace_settings(self, **changes: Any) -> None:
        self._settings = replace(self._settings, **changes)
        save_app_settings(self._settings, self._settings_path)
        self.settings_changed.emit(self._settings)

    def _on_stay_logged_in_changed(self, checked: bool) -> None:
        self._replace_settings(stay_logged_in=checked)
        LOGGER.info("settings.stay_logged_in.changed value=%s", checked)

    def _on_download_folder_clicked(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "选择下载目录",
            str(self._settings.default_download_path),
        )
        if not folder:
            return
        download_path = Path(folder)
        self.download_folder_card.setContent(str(download_path))
        self._replace_settings(default_download_path=download_path)
        LOGGER.info(
            "settings.default_download_path.changed path_name_length=%s",
            len(download_path.name),
        )

    def _on_ask_download_location_changed(self, checked: bool) -> None:
        self._replace_settings(ask_download_location=checked)
        LOGGER.info("settings.ask_download_location.changed value=%s", checked)

    def _on_download_threads_changed(self, value: int) -> None:
        self._replace_settings(max_download_threads=value)

    def _on_upload_threads_changed(self, value: int) -> None:
        self._replace_settings(max_upload_threads=value)

    def _on_concurrent_downloads_changed(self, value: int) -> None:
        self._replace_settings(max_concurrent_downloads=value)

    def _on_concurrent_uploads_changed(self, value: int) -> None:
        self._replace_settings(max_concurrent_uploads=value)

    def _on_retry_attempts_changed(self, _index: int) -> None:
        self._replace_settings(retry_max_attempts=int(self.retry_attempts_combo_box.currentText()))

    def _on_download_part_size_changed(self, value: int) -> None:
        self._replace_settings(download_part_size_mb=value)

    def _on_download_part_mode_changed(self, index: int) -> None:
        self._replace_settings(download_part_mode="fixed" if index == 1 else "auto")

    def _on_upload_part_size_changed(self, value: int) -> None:
        self._replace_settings(upload_part_size_mb=value)

    def _on_log_level_changed(self, index: int) -> None:
        level = self._LOG_LEVELS[index]
        self._replace_settings(log_level=level)
        set_logging_level(level)
        LOGGER.info("settings.log_level.changed level=%s", level)

    def _open_log_file(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._log_path)))

    def _open_settings_folder(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._settings_path.parent)))


class FileInterface(QWidget):
    """Fluent-style file browsing page."""

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self.setObjectName("FileInterface")
        self._window = window
        self._rendering_breadcrumb = False
        self._operation_busy_count = 0
        # View-layer state (session-persistent, never written to disk): the
        # rendered sequence is type-filter + sort applied to the backing list.
        self._sort_state = TableSortState()
        self._type_filter = FILE_TYPE_FILTER_ALL
        # 类型/大小列的实测最宽文本（字体度量），用于跳过列宽重算。
        self._file_column_text_width: dict[int, int] = {}
        # 上次渲染的行身份与文本快照；追加式刷新只重建新增行。
        self._rendered_ids: list[str] = []
        self._rendered_values: list[tuple[str, str, str]] = []

        self._main_layout = QVBoxLayout(self)
        self._main_layout.setContentsMargins(24, 20, 24, 24)
        self._main_layout.setSpacing(12)

        self._build_top_bar()
        self._build_operation_busy_bar()
        self._build_content()
        self._connect_signals()

    def render_state(
        self,
        items: tuple[WopanItem, ...],
        breadcrumb: tuple[BreadcrumbEntry, ...],
    ) -> None:
        """Render file rows and breadcrumb from current window state."""
        self._render_breadcrumb(breadcrumb)
        self._render_table(items)

    def set_storage_usage(self, usage: WopanCloudUsage | None) -> None:
        """Render the storage card from cloud usage."""
        if usage is None:
            self.storage_value_label.setText("-- / --")
            self.storage_progress_bar.setValue(0)
            return
        self.storage_value_label.setText(_format_usage_value(usage))
        self.storage_progress_bar.setValue(_usage_percent(usage))

    def set_operations_enabled(self, enabled: bool) -> None:
        """Enable or disable operation controls."""
        for widget in (
            self.new_folder_button,
            self.refresh_button,
            self.back_button,
            self.search_bar,
            self.type_filter_combo,
            self.file_table,
            self.folder_tree,
        ):
            widget.setEnabled(enabled)
        self.upload_button_group.setEnabled(enabled)
        self.upload_file_action.setEnabled(enabled)
        self.delete_button.setEnabled(enabled)
        self._window.update_operation_controls()

    def _build_top_bar(self) -> None:
        top_bar = QFrame(self)
        top_bar.setObjectName("frame")
        top_bar.setStyleSheet(FRAME_STYLE)
        self.top_bar_frame = top_bar
        top_layout = QVBoxLayout(top_bar)
        top_layout.setContentsMargins(12, 10, 12, 10)
        top_layout.setSpacing(6)

        action_layout = QHBoxLayout()
        self.action_bar_layout = action_layout
        action_layout.setSpacing(8)
        self.new_folder_button = PushButton(FIF.FOLDER_ADD.icon(), "新建文件夹", top_bar)
        self.upload_button = SplitPushButton("上传文件", top_bar, FIF.DOCUMENT)
        self.upload_button.setEnabled(False)
        self.upload_button.setDropIcon(FIF.DOWN)
        self.upload_button.dropButton.setToolTip("更多上传方式")
        self.upload_menu = RoundMenu(parent=self)
        self.upload_file_action = Action(FIF.DOCUMENT.icon(), "上传文件", parent=self.upload_menu)
        self.upload_folder_action = Action(FIF.FOLDER.icon(), "上传文件夹", parent=self.upload_menu)
        self.upload_file_action.setEnabled(False)
        self.upload_folder_action.setEnabled(False)
        self.upload_menu.addAction(self.upload_file_action)
        self.upload_menu.addAction(self.upload_folder_action)
        self.upload_button.setFlyout(self.upload_menu)
        self.upload_button_group = self.upload_button
        self.download_button = PushButton(FIF.DOWNLOAD.icon(), "下载", top_bar)
        self.download_button.setEnabled(False)
        self.delete_button = PushButton(FIF.DELETE.icon(), "删除", top_bar)
        self.type_filter_combo = ComboBox(top_bar)
        self.type_filter_combo.addItems(list(FILE_TYPE_FILTERS))
        self.type_filter_combo.setCurrentText(self._type_filter)
        self.type_filter_combo.setMinimumWidth(110)
        self.type_filter_combo.setEnabled(False)
        self.search_bar = SearchLineEdit(top_bar)
        self.search_bar.setPlaceholderText("搜索文件")
        self.search_bar.setFixedWidth(200)
        self.search_bar.setEnabled(False)

        action_layout.addWidget(self.new_folder_button)
        action_layout.addWidget(self.upload_button_group)
        action_layout.addWidget(self.download_button)
        action_layout.addWidget(self.delete_button)
        action_layout.addWidget(self.type_filter_combo)
        action_layout.addStretch(1)
        action_layout.addWidget(self.search_bar)

        nav_layout = QHBoxLayout()
        self.nav_bar_layout = nav_layout
        nav_layout.setSpacing(8)
        self.back_button = ToolButton(FIF.LEFT_ARROW, top_bar)
        self.back_button.setToolTip("返回上一级")
        self.breadcrumb_frame = QFrame(top_bar)
        self.breadcrumb_frame.setObjectName("frame")
        self.breadcrumb_frame.setStyleSheet(FRAME_STYLE)
        breadcrumb_layout = QHBoxLayout(self.breadcrumb_frame)
        breadcrumb_layout.setContentsMargins(8, 4, 8, 4)
        breadcrumb_layout.setSpacing(0)
        self.breadcrumb_bar = BreadcrumbBar(self.breadcrumb_frame)
        self.breadcrumb_bar.currentItemChanged.connect(self._on_breadcrumb_changed)
        breadcrumb_layout.addWidget(self.breadcrumb_bar)
        self.refresh_button = PushButton(FIF.UPDATE.icon(), "刷新", top_bar)
        nav_layout.addWidget(self.back_button)
        nav_layout.addWidget(self.breadcrumb_frame, 1)
        nav_layout.addWidget(self.refresh_button)

        top_layout.addLayout(action_layout)
        top_layout.addLayout(nav_layout)
        self._main_layout.addWidget(top_bar)

    def _build_operation_busy_bar(self) -> None:
        """Build the slim indeterminate busy bar for batch folder operations."""
        self.operation_busy_bar = IndeterminateProgressBar(self, start=False)
        self.operation_busy_bar.hide()
        self._main_layout.addWidget(self.operation_busy_bar)

    def set_operation_busy(self, busy: bool) -> None:
        """Show or hide the batch-operation busy indicator (reference counted).

        Move/copy/delete run on independent threads, so several can be in
        flight at once; the bar hides only when the last one reaches a
        terminal state.
        """
        self._operation_busy_count = max(0, self._operation_busy_count + (1 if busy else -1))
        active = self._operation_busy_count > 0
        self.operation_busy_bar.setVisible(active)
        if active:
            self.operation_busy_bar.start()
        else:
            self.operation_busy_bar.stop()

    def _build_content(self) -> None:
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter = splitter
        splitter.setChildrenCollapsible(False)

        left_panel = QFrame(splitter)
        left_panel.setObjectName("frame")
        left_panel.setStyleSheet(FRAME_STYLE)
        self.tree_frame = left_panel
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 8, 0, 0)
        left_layout.setSpacing(8)
        self.folder_tree = TreeWidget(left_panel)
        self.folder_tree.setHeaderHidden(True)
        self.folder_tree.setUniformRowHeights(True)
        left_layout.addWidget(self.folder_tree)
        self.storage_card = CardWidget(left_panel)
        storage_layout = QVBoxLayout(self.storage_card)
        storage_layout.setContentsMargins(12, 8, 12, 8)
        storage_layout.setSpacing(8)
        storage_top_layout = QHBoxLayout()
        storage_top_layout.setSpacing(8)
        self.storage_icon = IconWidget(FIF.CLOUD.icon(), self.storage_card)
        self.storage_icon.setFixedSize(20, 20)
        self.storage_value_label = BodyLabel("-- / --", self.storage_card)
        self.storage_value_label.setStyleSheet("font-size: 12px; color: gray;")
        storage_top_layout.addWidget(self.storage_icon)
        storage_top_layout.addWidget(self.storage_value_label)
        storage_top_layout.addStretch(1)
        storage_layout.addLayout(storage_top_layout)
        self.storage_progress_bar = ProgressBar(self.storage_card)
        self.storage_progress_bar.setRange(0, 100)
        self.storage_progress_bar.setValue(0)
        self.storage_progress_bar.setFixedHeight(6)
        storage_layout.addWidget(self.storage_progress_bar)
        left_layout.addWidget(self.storage_card)

        right_panel = QFrame(splitter)
        right_panel.setObjectName("listFrame")
        right_panel.setStyleSheet(FRAME_STYLE)
        self.list_frame = right_panel
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 8, 0, 0)
        right_layout.setSpacing(0)
        self.file_table = DroppableTableWidget(right_panel)
        self.file_table.setColumnCount(3)
        self.file_table.setHorizontalHeaderLabels(["名称", "类型", "大小"])
        self.file_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.file_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.file_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.file_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.file_table.setAlternatingRowColors(True)
        self.file_table.setBorderRadius(8)
        self.file_table.setBorderVisible(True)
        vertical_header = self.file_table.verticalHeader()
        if vertical_header is not None:  # pragma: no cover - docs/testing-exemptions.md
            vertical_header.hide()
        header = self.file_table.horizontalHeader()
        if header is not None:  # pragma: no cover - docs/testing-exemptions.md
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            for section in (1, 2):
                header.setSectionResizeMode(section, QHeaderView.ResizeMode.ResizeToContents)
            # Header-click sorting is data-level; the indicator is visual only
            # (widget sorting stays disabled — formatted size text must not be
            # sorted lexicographically by Qt).
            header.setSortIndicatorShown(True)
            # QHeaderView's untouched indicator section is an out-of-range
            # sentinel; clear it to -1 so "no sort" is always observable.
            sync_sort_indicator(header, TableSortState())
            header.sectionClicked.connect(self._on_table_header_clicked)
        right_layout.addWidget(self.file_table)
        self.status_label = BodyLabel("", right_panel)
        self.status_label.setStyleSheet("font-size: 12px; color: gray; padding: 6px 8px;")
        right_layout.addWidget(self.status_label)

        splitter.addWidget(left_panel)
        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, FILE_SPLITTER_STRETCH_FACTORS[0])
        splitter.setStretchFactor(1, FILE_SPLITTER_STRETCH_FACTORS[1])
        left_panel.setMinimumWidth(200)
        self._main_layout.addWidget(splitter, 1)

    def _connect_signals(self) -> None:
        self.new_folder_button.clicked.connect(self._window.prompt_create_folder)
        self.upload_button.clicked.connect(self._window.prompt_upload_file)
        self.upload_file_action.triggered.connect(self._window.prompt_upload_file)
        self.upload_folder_action.triggered.connect(self._window.prompt_upload_folder)
        self.refresh_button.clicked.connect(lambda: self._window.refresh_all_information())
        self.back_button.clicked.connect(self._window.go_up_one_level)
        self.download_button.clicked.connect(self._download_selected_row)
        self.delete_button.clicked.connect(self._delete_selected_row)
        self.folder_tree.itemClicked.connect(self._on_tree_item_clicked)
        self.file_table.itemDoubleClicked.connect(
            lambda item: self._window.enter_displayed_folder(item.row())
        )
        self.file_table.itemSelectionChanged.connect(self._window.update_operation_controls)
        self.file_table.paths_dropped.connect(self._window.handle_upload_drop)
        self.file_table.customContextMenuRequested.connect(self._window.open_file_context_menu)
        self.search_bar.returnPressed.connect(self._window.request_search)
        self.type_filter_combo.currentTextChanged.connect(self._on_type_filter_changed)

    def visible_items(self, items: Sequence[WopanItem]) -> tuple[WopanItem, ...]:
        """Apply the type filter then the column sort; the input keeps its order."""
        visible = [item for item in items if self._type_filter_matches(item)]
        return tuple(sorted_view(visible, self._sort_state, FILE_TABLE_SORT_KEYS))

    def _type_filter_matches(self, item: WopanItem) -> bool:
        if self._type_filter == FILE_TYPE_FILTER_FOLDERS:
            return item.kind is WopanItemKind.FOLDER
        if self._type_filter == FILE_TYPE_FILTER_FILES:
            return item.kind is WopanItemKind.FILE
        return True

    def _on_type_filter_changed(self, text: str) -> None:
        """Re-render the current directory from the in-memory backing list."""
        self._type_filter = text
        self._window._render_items()

    def _on_table_header_clicked(self, column: int) -> None:
        """Cycle the file table's sort state and re-render (view layer only)."""
        if column not in FILE_TABLE_SORT_KEYS:
            return
        self._sort_state = cycle_sort_state(self._sort_state, column)
        sync_sort_indicator(self.file_table.horizontalHeader(), self._sort_state)
        self._window._render_items()

    def _render_breadcrumb(self, breadcrumb: tuple[BreadcrumbEntry, ...]) -> None:
        self._rendering_breadcrumb = True
        self.breadcrumb_bar.clear()
        for index, entry in enumerate(breadcrumb):
            self.breadcrumb_bar.addItem(str(index), entry.name)
        self._rendering_breadcrumb = False

    def _on_breadcrumb_changed(self, key: str) -> None:
        if self._rendering_breadcrumb:
            return
        self._window.open_breadcrumb_index(int(key))

    def render_folder_tree(
        self,
        breadcrumb: tuple[BreadcrumbEntry, ...],
        levels: tuple[tuple[WopanItem, ...], ...],
    ) -> None:
        """Render the navigation tree expanded along the current path.

        ``levels[i]`` holds the folder entries of ``breadcrumb[i]``. Every
        level lists its folders (skipping the next path entry, which is
        attached with its own children instead); nodes along the path are
        expanded and the current folder is highlighted. Each node stores its
        full id/name path so deep nodes can navigate directly.
        """
        self.folder_tree.clear()
        if not breadcrumb:
            return

        def make_node(
            name: str,
            ids: tuple[str, ...],
            names: tuple[str, ...],
            folders: tuple[WopanItem, ...],
        ) -> QTreeWidgetItem:
            node = QTreeWidgetItem([name])
            node.setIcon(0, FIF.FOLDER.icon())
            node.setData(0, Qt.ItemDataRole.UserRole, ids)
            node.setData(0, Qt.ItemDataRole.UserRole + 1, names)
            for folder in folders:
                node.addChild(
                    make_node(folder.name, (*ids, folder.item_id), (*names, folder.name), ())
                )
            return node

        ids_chain: tuple[str, ...] = (breadcrumb[0].item_id,)
        names_chain: tuple[str, ...] = (breadcrumb[0].name,)
        current = make_node(breadcrumb[0].name, ids_chain, names_chain, ())
        self.folder_tree.addTopLevelItem(current)
        current.setExpanded(True)
        for depth in range(len(breadcrumb)):
            next_entry = breadcrumb[depth + 1] if depth + 1 < len(breadcrumb) else None
            folders = levels[depth] if depth < len(levels) else ()
            # Server listing order is unstable across calls; every sibling of
            # a level — including the breadcrumb path node — is inserted at
            # its casefold-sorted position, otherwise the visited folder
            # would jump to the end on each navigation and the tree would
            # visibly reshuffle (backlog B23 UAT follow-up).
            sibling_nodes = [
                make_node(
                    folder.name,
                    (*ids_chain, folder.item_id),
                    (*names_chain, folder.name),
                    (),
                )
                for folder in folders
                if next_entry is None or folder.item_id != next_entry.item_id
            ]
            path_node = None
            if next_entry is not None:
                ids_chain = (*ids_chain, next_entry.item_id)
                names_chain = (*names_chain, next_entry.name)
                path_node = make_node(next_entry.name, ids_chain, names_chain, ())
                sibling_nodes.append(path_node)
            sibling_nodes.sort(key=lambda node: node.text(0).casefold())
            for node in sibling_nodes:
                current.addChild(node)
            if path_node is None:
                break
            current.setExpanded(True)
            current = path_node
        # The loop above only expands intermediate path nodes; the current
        # (last) node must be expanded too so its own subfolders are visible
        # right after a click navigates here (backlog B22).
        current.setExpanded(True)
        self.folder_tree.setCurrentItem(current)

    def _render_table(self, items: tuple[WopanItem, ...]) -> None:
        # A refill keeps still-in-range row selections alive, so a stale row
        # would silently point at a different entry; the window updates
        # ``self._items`` before rendering, so handlers read consistent state.
        self.file_table.clearSelection()
        ids = [item.item_id for item in items]
        values = [
            (item.name, _format_kind(item.kind), _format_size(item.size, item.kind))
            for item in items
        ]
        # Append-only refill (an upload lands at the end of the listing): keep
        # the existing items and build rows only for the tail. A rebuilt
        # 1 000-row table costs ~60 ms of QTableWidgetItem churn per upload
        # refresh; the sequence check is a cheap list compare.
        if ids[: len(self._rendered_ids)] != self._rendered_ids:
            self._rebuild_rows(0, values, ids)
        else:
            self._rebuild_rows(len(self._rendered_ids), values, ids)
        self._rendered_ids = ids
        self._rendered_values = values
        self._sync_column_widths(items)

    def _rebuild_rows(
        self, start: int, values: list[tuple[str, str, str]], ids: list[str]
    ) -> None:
        if self.file_table.rowCount() != len(values):
            self.file_table.setRowCount(len(values))
        if start == 0:
            self._rendered_values = []
        for row in range(0, start):
            if values[row] != self._rendered_values[row]:
                self._set_row_values(row, values[row], ids[row])
        for row in range(start, len(values)):
            self._set_row_values(row, values[row], ids[row])

    def _set_row_values(
        self, row: int, values: tuple[str, str, str], item_id: str
    ) -> None:
        for column, value in enumerate(values):
            table_item = QTableWidgetItem(value)
            table_item.setData(Qt.ItemDataRole.UserRole, item_id)
            if column in (1, 2):
                table_item.setTextAlignment(
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight
                )
            self.file_table.setItem(row, column, table_item)

    def _sync_column_widths(self, items: tuple[WopanItem, ...]) -> None:
        """Fit the type/size columns without a layout-time rescan.

        ``ResizeToContents`` re-measures the whole column after each refill;
        measured on this host the second refill of a 40-row listing costs
        ~148 ms and a 1000-row listing ~2 minutes, freezing the GUI whenever
        an upload success refreshes the file page (T07 enqueue-1000). The
        columns are pinned to ``Fixed`` and sized from
        ``sizeHintForColumn`` — verified equal to the ``ResizeToContents``
        widths on every probed data set — but only when the widest text may
        have grown: a cheap font-metrics scan (linear, same font) decides,
        and an unchanged maximum reuses the cached width.
        """
        header = self.file_table.horizontalHeader()
        if header is None:  # pragma: no cover - docs/testing-exemptions.md
            return
        metrics = self.file_table.fontMetrics()
        texts = {
            1: [_format_kind(item.kind) for item in items],
            2: [_format_size(item.size, item.kind) for item in items],
        }
        for column in (1, 2):
            if header.sectionResizeMode(column) != QHeaderView.ResizeMode.Fixed:
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            widest = max((metrics.horizontalAdvance(text) for text in texts[column]), default=0)
            if widest <= self._file_column_text_width.get(column, -1):
                continue
            self._file_column_text_width[column] = widest
            width = self.file_table.sizeHintForColumn(column)
            if header.sectionSize(column) != width:
                header.resizeSection(column, width)

    def _delete_selected_row(self) -> None:
        rows = self._window.selected_rows()
        if rows:
            self._window.prompt_delete_items(rows)

    def _download_selected_row(self) -> None:
        rows = self._window.selected_download_rows()
        if rows:
            self._window.prompt_download_item(rows[0])

    def _on_tree_item_clicked(self, item: QTreeWidgetItem) -> None:
        ids = item.data(0, Qt.ItemDataRole.UserRole)
        names = item.data(0, Qt.ItemDataRole.UserRole + 1)
        if not isinstance(ids, tuple) or not isinstance(names, tuple):
            return
        self._window.open_tree_path(ids, names)


class _DirectoryResponseBridge(QObject):
    """Thread-safe hop from directory daemon reads to GUI-thread window slots."""

    response = Signal(object)

    def __init__(self, receiver: Callable[[object], None]) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._active = True
        self._receiver: Callable[[object], None] | None = receiver
        self._receiver_thread = threading.get_ident()
        self.response.connect(receiver, Qt.ConnectionType.QueuedConnection)

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def forward(self, response: object) -> None:
        """Deliver on the GUI thread; same-thread cache hits stay synchronous."""
        with self._lock:
            if not self._active:
                return
            if threading.get_ident() != self._receiver_thread:
                self.response.emit(response)
                return
            receiver = self._receiver
        if receiver is not None:
            receiver(response)

    def disconnect_all(self) -> None:
        """Mark inactive and drop the queued connection (idempotent, thread-safe)."""
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._receiver = None
            try:
                self.response.disconnect()
            except (RuntimeError, TypeError):  # pragma: no cover - already gone
                pass


class MainWindow(_MainWindowBase):
    """Main OpenWoPan window aligned with the sibling Fluent desktop client."""

    # 上传登记分块：每块最多 24 个目标（本机单条约 0.6 ms），块间让出事件循环，
    # 单轮 GUI 停顿保持在心跳预算内（T07 千文件入队）。
    ENQUEUE_CHUNK_SIZE = 16
    # 批量上传成功后的文件页刷新窗口；最后一批完成时立即刷新（T07）。
    UPLOAD_REFRESH_DEBOUNCE_MS = 250
    # 批次仍开着时的兜底刷新间隔（长时间批次也要让页面跟上）。
    UPLOAD_REFRESH_BATCH_QUIET_MS = 5000
    # 每次事件循环轮次最多汇报多少个成功项（可见性检查 + 提示）。
    UPLOAD_REPORT_CHUNK_SIZE = 24

    login_required = Signal(str)
    _download_event_signal = Signal(object)
    _upload_event_signal = Signal(object)
    logout_requested = Signal()

    def __init__(
        self,
        file_browser: FileBrowserBackend | None = None,
        *,
        settings: AppSettings | None = None,
        settings_path: Path | None = None,
        log_path: Path | None = None,
        transfer_record_store: TransferRecordStore | None = None,
    ) -> None:
        super().__init__()
        self._file_browser = file_browser
        if file_browser is not None:
            # Engine-backed uploads notify through this callback; the backend
            # is attached directly at construction (tests and restored flows
            # that bypass set_file_browser).
            attach_uploads = getattr(file_browser, "set_upload_event_callback", None)
            if callable(attach_uploads):
                attach_uploads(self._receive_upload_event)
        self._auth_session: AuthSession | None = None
        self._cloud_usage: WopanCloudUsage | None = None
        self._settings = settings or AppSettings()
        self._breadcrumb: list[BreadcrumbEntry] = [
            BreadcrumbEntry(item_id=ROOT_DIRECTORY_ID, name=ROOT_DISPLAY_NAME)
        ]
        self._items: list[WopanItem] = []
        self._status_message = "请先登录"
        self._directory_requests: DirectoryCoordinator | None = None
        self._directory_bridge: _DirectoryResponseBridge | None = None
        self._directory_session = 0
        self._nav_seq = 0
        self._pending_refresh_callbacks: dict[
            int, tuple[str, Callable[[list[WopanItem], bool], None]]
        ] = {}
        self._pending_directory_responses: set[tuple[int, int]] = set()
        self._create_thread: QThread | None = None
        self._create_worker: BrowserOperationWorker | None = None
        self._create_parent_id: str | None = None
        self._create_folder_name: str | None = None
        self._rename_thread: QThread | None = None
        self._rename_worker: BrowserOperationWorker | None = None
        self._rename_parent_id: str | None = None
        self._delete_thread: QThread | None = None
        self._delete_worker: BrowserOperationWorker | None = None
        self._delete_parent_ids: tuple[str, ...] = ()
        self._move_thread: QThread | None = None
        self._move_worker: BrowserOperationWorker | None = None
        self._move_parent_ids: tuple[str, ...] = ()
        self._search_window: SearchResultsWindow | None = None
        self._tree_sync_thread: QThread | None = None
        self._tree_sync_worker: BrowserOperationWorker | None = None
        self._tree_sync_pending = False
        # 当前树同步缺失层的 (levels 下标, 目录 item_id) 列表；成功落地时据此写缓存。
        self._tree_sync_missing: tuple[tuple[int, str], ...] = ()
        self._tree_sync_versions: dict[str, int] = {}
        self._tree_sync_session = 0
        self._copy_thread: QThread | None = None
        self._copy_worker: BrowserOperationWorker | None = None
        self._copy_target_id: str | None = None
        if file_browser is not None:
            self._directory_requests = DirectoryCoordinator(
                lambda parent_id: file_browser.list_directory(parent_id)
            )
            self._directory_session = self._directory_requests.session
            self._directory_bridge = _DirectoryResponseBridge(self._on_directory_response)
        self._recycle_list_thread: QThread | None = None
        self._recycle_list_worker: BrowserOperationWorker | None = None
        self._recycle_action_thread: QThread | None = None
        self._recycle_action_worker: BrowserOperationWorker | None = None
        # 回收站发生过影响云盘内容的操作后置位；切回文件页时消费一次完整刷新
        self._recycle_dirty = False
        self._target_dialog: TargetFolderDialog | None = None
        self._target_load_thread: QThread | None = None
        self._target_load_worker: BrowserOperationWorker | None = None
        self._target_create_thread: QThread | None = None
        self._target_create_worker: BrowserOperationWorker | None = None
        self._transfer_check_thread: QThread | None = None
        self._transfer_check_worker: BrowserOperationWorker | None = None
        self._transfer_pending: tuple[tuple[WopanItem, ...], str, TransferMode] | None = None
        self._usage_thread: QThread | None = None
        self._usage_worker: BrowserOperationWorker | None = None
        self._download_thread: QThread | None = None
        self._download_worker: DownloadWorker | None = None
        self._download_item: WopanItem | None = None
        self._download_task_id: str | None = None
        self._download_controls: dict[str, DownloadTaskControl] = {}
        self._download_items_by_task: dict[str, WopanItem] = {}
        # task id -> owning account. Events and worker callbacks carry no
        # account, so this map pins each task to the row it was created under.
        self._download_task_accounts: dict[str, str] = {}
        self._pending_download_events: dict[str, DownloadTaskEvent] = {}
        self._removed_download_task_ids: set[str] = set()
        self._download_target_thread: QThread | None = None
        self._download_target_worker: BrowserOperationWorker | None = None
        self._download_target_pending: list[tuple[list[tuple[WopanItem, Path]], bool, bool]] = []
        self._download_submit_thread: QThread | None = None
        self._download_submit_worker: BrowserOperationWorker | None = None
        self._download_submit_threads: set[QThread] = set()
        self._download_submit_workers: dict[QThread, BrowserOperationWorker] = {}
        self._download_submit_paths: dict[QThread, set[Path]] = {}
        self._download_reserved_targets: set[Path] = set()
        self._download_recovery_thread: QThread | None = None
        self._download_recovery_done = False
        self._download_recovery_failed = False
        self._upload_recovery_thread: QThread | None = None
        self._upload_recovery_worker: BrowserOperationWorker | None = None
        self._upload_recovery_done = False
        self._download_recovery_worker: BrowserOperationWorker | None = None
        self._download_close_thread: QThread | None = None
        self._download_close_worker: BrowserOperationWorker | None = None
        self._download_operation_thread: QThread | None = None
        self._download_operation_worker: BrowserOperationWorker | None = None
        self._download_operations: list[tuple[str, str, Callable[[], object]]] = []
        self._upload_task_id: str | None = None
        # See _download_task_accounts.
        self._upload_task_accounts: dict[str, str] = {}
        self._upload_removal_requested: set[str] = set()
        self._upload_delete_batch = False
        self._folder_prepare_thread: QThread | None = None
        self._folder_prepare_worker: BrowserOperationWorker | None = None
        self._folder_prepare_cancel: threading.Event | None = None
        self._folder_upload_record_id: str | None = None
        # 文件夹批次只保留聚合记账；子文件任务由上传引擎承载。
        self._folder_upload_child_ids: set[str] = set()
        # 子任务是否已随 prepare 成功登记（空文件夹也会登记空集）：
        # 区分「prepare 进行中」与「批次可判定完成」。
        self._folder_children_registered = False
        self._folder_upload_target_dir_id: str | None = None
        self._folder_batch_registering = False
        # 登录失效后，同批次尚未提交的子任务不再入队（生产路径由登录
        # 处理器取消排队项；内联执行时子任务尚未提交，用该标记拦截）。
        self._folder_login_stopped = False
        self._folder_prepare_pending: list[PendingFolderUpload] = []
        self._closing = False
        self._transfer_sequence = 0
        self._transfer_history: _TransferRecordPersistence | None = None
        self._transfer_history_thread: QThread | None = None
        self._transfer_history_worker: BrowserOperationWorker | None = None
        self._transfer_history_loaded = False
        self._transfer_purge_thread: QThread | None = None
        self._transfer_purge_worker: BrowserOperationWorker | None = None
        self._scan_thread: QThread | None = None
        self._scan_worker: UploadScanWorker | None = None
        self._upload_scan_pending: list[tuple[tuple[Path, ...], str]] = []
        self._upload_scan_parent_id: str | None = None
        self._upload_conflict_thread: QThread | None = None
        self._upload_conflict_worker: BrowserOperationWorker | None = None
        self._upload_conflict_pending: list[
            tuple[tuple[Path, ...], str, UploadBatchSummary | None]
        ] = []
        self._upload_conflict_dialog_open = False
        # 分块入队的在途状态；关闭/登出时中止。
        self._enqueue_chunk_timer: QTimer | None = None
        self._enqueue_remaining: list[UploadTarget] | None = None
        self._enqueue_parent_id: str | None = None
        self._enqueue_existing_names: set[str] | None = None
        self._enqueue_resolution: UploadConflictResolution | None = None
        self._enqueue_single_status = False
        self._enqueue_first_chunk = True
        # 批量上传成功后的文件页刷新：250 ms 防抖，最后一批完成立即刷新。
        self._upload_refresh_timer: QTimer | None = None
        self._upload_refresh_pending = False
        # 窗口侧在途上传（含排队）：成功事件本身已无法从引擎快照判断批次结尾。
        self._unsettled_upload_ids: set[str] = set()
        self._enqueue_chunk_active = False
        self._enqueue_batch_held = False
        self._last_upload_item: WopanItem | None = None
        self._pending_upload_visibility: list[WopanItem] = []
        self._upload_conflict_current: (
            tuple[tuple[Path, ...], str, UploadBatchSummary | None] | None
        ) = None

        self.setWindowTitle("OpenWoPan")
        self.resize(*MAIN_WINDOW_DEFAULT_SIZE)
        self.setMinimumSize(*MAIN_WINDOW_MINIMUM_SIZE)
        # 构造期设置而非在 show() 处切换：首次显示即最大化，之后 hide/show
        # （如登录流程）沿用用户手动还原的窗口状态。
        self.setWindowState(Qt.WindowState.WindowMaximized)

        self.file_interface = FileInterface(self)
        if transfer_record_store is not None:
            from openwopan.app.transfer_history import TransferHistoryAdapter

            # 结构写（新增/状态/终态/删除）在 GUI 线程调用：只入队、立即返回，
            # 绝不等磁盘（T03「慢写不阻塞 GUI」）。落盘由关窗
            # stop_record_persistence → flush() 以及读路径的排空保证。
            self._transfer_history = TransferHistoryAdapter(
                transfer_record_store, await_structural_writes=False
            )
        self.transfer_interface = TransferInterface(self, persistence=self._transfer_history)
        self.account_interface = AccountInterface(self)
        self.setting_interface = SettingsInterface(
            self._settings,
            settings_path=settings_path,
            log_path=log_path,
            parent=self,
        )
        self.setting_interface.settings_changed.connect(self._on_settings_changed)
        self.account_interface.refresh_all_requested.connect(self.refresh_all_information)
        self.account_interface.logout_requested.connect(self.prompt_logout)
        self.transfer_interface.remove_records_requested.connect(self._remove_transfer_records)
        self.transfer_interface.open_download_folder_requested.connect(
            self._open_transfer_download_folder
        )
        self.transfer_interface.pause_download_requested.connect(self._pause_download_task)
        self.transfer_interface.resume_download_requested.connect(self._resume_download_task)
        self.transfer_interface.cancel_download_requested.connect(self._cancel_download_task)
        self.transfer_interface.pause_uploads_requested.connect(self._pause_selected_uploads)
        self.transfer_interface.resume_uploads_requested.connect(self._resume_selected_uploads)
        self.transfer_interface.pause_downloads_requested.connect(self._pause_selected_downloads)
        self.transfer_interface.resume_downloads_requested.connect(self._resume_selected_downloads)
        self.transfer_interface.retry_upload_requested.connect(self._retry_selected_uploads)
        self.transfer_interface.folder_prepare_cancel_requested.connect(
            self._request_cancel_folder_prepare
        )
        self.recycle_interface = RecycleInterface(self)
        self.recycle_interface.refresh_requested.connect(self.refresh_recycle_items)
        self.recycle_interface.restore_requested.connect(self._restore_recycle_items)
        self.recycle_interface.purge_requested.connect(self._purge_recycle_items)
        self.recycle_interface.empty_requested.connect(self._empty_recycle_bin)
        self._download_event_signal.connect(self._on_download_event)
        self._upload_event_signal.connect(self._on_upload_event)

        self._stacked_widget: QStackedWidget | None = None
        self._navigation_interface: NavigationInterface | None = None
        self._init_navigation_shell()

        self._render_items()

    def _detach_event_sinks(self) -> None:
        """Synchronously stop backend transfer events from reaching this window.

        The service reads its sink under a lock at delivery time, so clearing
        it here guarantees a still-pending hub batch is dropped instead of
        emitting a Qt signal after the window starts tearing down. Called
        before any close thread starts (window close, logout, re-login).
        """
        file_browser = self._file_browser
        if file_browser is None:
            return
        set_download = getattr(file_browser, "set_download_event_callback", None)
        if callable(set_download):
            set_download(None)
        set_upload = getattr(file_browser, "set_upload_event_callback", None)
        if callable(set_upload):
            set_upload(None)

    def closeEvent(self, event: QCloseEvent) -> None:
        """Stop active background work before the window destroys its threads."""
        # Cooperative-stop and quit every running thread first, then wait for
        # all of them against one shared budget — waiting per thread in turn
        # would stack each THREAD_JOIN_TIMEOUT_MS on a pathological close.
        running: list[tuple[QThread, str, str | None]] = []
        self._closing = True
        self._end_directory_session()
        # 先同步摘掉事件 sink 再启动任何关闭线程：后台 hub 可能仍有一批待交付，
        # 一旦在窗口销毁后调用 sink，`_receive_*_event` 仍会 emit Qt 信号。
        # sink 在交付时读取且服务层加锁，清空后 hub 直接丢弃在途批次。
        self._detach_event_sinks()
        self.transfer_interface.stop_speed_sampler()
        self.transfer_interface.stop_record_persistence()
        if self._folder_prepare_cancel is not None:
            self._folder_prepare_cancel.set()
        close_downloads = getattr(self._file_browser, "close_downloads", None)
        if callable(close_downloads):
            close_thread = QThread(self)
            close_worker = BrowserOperationWorker(lambda: close_downloads(wait=False))
            close_worker.moveToThread(close_thread)
            close_thread.started.connect(close_worker.run)
            close_worker.succeeded.connect(close_thread.quit)
            close_worker.failed.connect(close_thread.quit)
            close_worker.login_required.connect(close_thread.quit)
            close_thread.finished.connect(self._clear_download_close)
            self._download_close_thread = close_thread
            self._download_close_worker = close_worker
            close_thread.start()
        self._download_target_pending.clear()
        self._download_operations.clear()
        self._download_reserved_targets.clear()
        self._upload_conflict_pending.clear()
        self._upload_scan_pending.clear()
        self._abort_upload_enqueue()
        if self._upload_refresh_timer is not None:
            self._upload_refresh_timer.stop()
            self._upload_refresh_timer = None
        self._pending_upload_visibility.clear()
        # 上传引擎在关窗时协作停止（关闭 ≠ 取消：会话标记「已暂停（中断）」
        # 保留分片，行保持原状态，下次启动手动继续断点续传）。
        close_uploads = getattr(self._file_browser, "close_uploads", None)
        if callable(close_uploads):
            close_uploads(wait=False)
        # 收尾逐条状态更新合并为一次渲染：表格即将销毁，逐条全渲染全部浪费。
        with self.transfer_interface.batch_updates():
            # 文件夹批次无列表行（目录创建属准备阶段）：排队批次直接作废，
            # 其子文件行与独立任务的「已暂停/等待中」保持原状态落盘——
            # 重启后由历史加载归一为「已暂停」并可手动继续，服务层按持久
            # 会话断点续传。关闭不应把用户暂停/排队的任务变成已取消。
            self._folder_prepare_pending.clear()
        thread_entries: list[tuple[QThread | None, str, str | None]] = [
            (self._create_thread, "create", None),
            (self._rename_thread, "rename", None),
            (self._delete_thread, "delete", None),
            (self._move_thread, "move", None),
            (self._tree_sync_thread, "tree_sync", None),
            (self._copy_thread, "copy", None),
            (self._recycle_list_thread, "recycle_list", None),
            (self._recycle_action_thread, "recycle_action", None),
            (self._target_load_thread, "target_load", None),
            (self._target_create_thread, "target_create", None),
            (self._transfer_check_thread, "transfer_check", None),
            (self._usage_thread, "usage", None),
            (self._download_thread, "download", None),
            (self._download_target_thread, "download_target", None),
            (self._download_recovery_thread, "download_recovery", None),
            (self._upload_recovery_thread, "upload_recovery", None),
            (self._transfer_history_thread, "transfer_history", None),
            (self._transfer_purge_thread, "transfer_purge", None),
            (self._download_close_thread, "download_close", None),
            (self._download_operation_thread, "download_operation", None),
            (self._scan_thread, "upload_scan", None),
            (self._upload_conflict_thread, "upload_conflict_check", None),
            (self._folder_prepare_thread, "folder_upload", None),
        ]
        thread_entries.extend(
            (thread, "download_submit", None) for thread in self._download_submit_threads
        )
        for thread, direction, upload_task_id in thread_entries:
            if thread is None or not thread.isRunning():
                continue
            if direction == "download":
                task_id = self._download_task_id
                if task_id is not None:
                    control = self._download_controls.get(task_id)
                    if control is not None:
                        control.request_cancel()
            elif direction == "upload":
                task_id = upload_task_id
                abandon_upload = getattr(self._file_browser, "pause_upload", None)
                if task_id is not None and callable(abandon_upload):
                    try:
                        abandon_upload(task_id)
                    except KeyError:
                        pass
            else:
                task_id = None
            thread.quit()
            running.append((thread, direction, task_id))

        join_deadline = time.monotonic() + THREAD_JOIN_TIMEOUT_MS / 1000
        for thread, direction, task_id in running:
            if thread.isRunning():
                remaining_ms = max(
                    0,
                    math.ceil((join_deadline - time.monotonic()) * 1000),
                )
                if not thread.wait(remaining_ms):
                    self._abandon_thread_after_timeout(thread, direction, task_id)

        super().closeEvent(event)

    @staticmethod
    def _abandon_thread_after_timeout(thread: QThread, direction: str, task_id: str | None) -> None:
        # Detach so window destruction cannot delete a running QThread (qFatal),
        # and keep a reference so Python GC cannot either. No terminate(): it
        # can kill the thread mid-bytecode holding the GIL and deadlock.
        thread.setParent(None)
        _THREAD_KEEP_ALIVE.add(thread)
        thread.finished.connect(lambda kept=thread: _THREAD_KEEP_ALIVE.discard(kept))
        LOGGER.warning(
            "main_window.close.thread_abandoned direction=%s task_id=%s join_timeout_ms=%s",
            direction,
            task_id,
            THREAD_JOIN_TIMEOUT_MS,
        )

    def _add_sub_interface(
        self,
        widget: QWidget,
        route_key: str,
        icon: FluentIcon,
        text: str,
        *,
        position: NavigationItemPosition = NavigationItemPosition.TOP,
    ) -> None:
        if isinstance(self, FluentWindow):  # pragma: no cover - docs/testing-exemptions.md
            widget.setObjectName(route_key)
            self.addSubInterface(widget, icon, text, position=position)
            return

        if self._stacked_widget is None or self._navigation_interface is None:
            raise RuntimeError("fallback navigation shell is not initialized")  # pragma: no cover
        self._stacked_widget.addWidget(widget)
        self._navigation_interface.addItem(
            routeKey=route_key,
            icon=icon,
            text=text,
            onClick=lambda target=widget, key=route_key: self._switch_to_interface(target, key),
            position=position,
        )

    def _init_navigation_shell(self) -> None:
        if isinstance(self, FluentWindow):  # pragma: no cover - docs/testing-exemptions.md
            nav = self.navigationInterface
            nav.setExpandWidth(120)
            nav.setMinimumExpandWidth(0)
            nav.setCollapsible(False)
            nav.setMenuButtonVisible(False)
            self._add_sub_interface(self.file_interface, "files", FIF.FOLDER, "文件")
            self._add_sub_interface(self.transfer_interface, "transfers", FIF.SYNC, "传输")
            self._add_sub_interface(self.recycle_interface, "recycle", FIF.DELETE, "回收站")
            self._add_sub_interface(
                self.account_interface,
                "account",
                FIF.CLOUD,
                "账户",
                position=NavigationItemPosition.BOTTOM,
            )
            self._add_sub_interface(
                self.setting_interface,
                "settings",
                FIF.SETTING,
                "设置",
                position=NavigationItemPosition.BOTTOM,
            )
            self.stackedWidget.setCurrentWidget(self.file_interface)
            self.navigationInterface.setCurrentItem("files")
            self.stackedWidget.currentChanged.connect(self._on_navigation_page_changed)
            return

        self._stacked_widget = QStackedWidget(self)
        self._navigation_interface = NavigationInterface(
            self,
            showMenuButton=False,
            showReturnButton=False,
            collapsible=False,
        )
        self._navigation_interface.setExpandWidth(120)
        self._navigation_interface.setMinimumExpandWidth(0)
        self._add_sub_interface(self.file_interface, "files", FIF.FOLDER, "文件")
        self._add_sub_interface(self.transfer_interface, "transfers", FIF.SYNC, "传输")
        self._add_sub_interface(self.recycle_interface, "recycle", FIF.DELETE, "回收站")
        self._add_sub_interface(
            self.account_interface,
            "account",
            FIF.CLOUD,
            "账户",
            position=NavigationItemPosition.BOTTOM,
        )
        self._add_sub_interface(
            self.setting_interface,
            "settings",
            FIF.SETTING,
            "设置",
            position=NavigationItemPosition.BOTTOM,
        )

        central = QWidget(self)
        central_layout = QHBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(self._navigation_interface)
        central_layout.addWidget(self._stacked_widget, 1)
        self.setCentralWidget(central)
        self._navigation_interface.setCurrentItem("files")
        self._stacked_widget.setCurrentWidget(self.file_interface)
        self._stacked_widget.currentChanged.connect(self._on_navigation_page_changed)

    def _on_navigation_page_changed(self, _index: int) -> None:
        """Reload the visible page's data on navigation.

        Recycle page: reload the bin. File page: if a recycle-bin mutation
        happened since the last visit, consume the dirty flag once and run a
        full refresh (list + cloud usage).
        """
        if not self.recycle_interface.isHidden():
            self.refresh_recycle_items()
            return
        if not self.file_interface.isHidden() and self._recycle_dirty:
            self._recycle_dirty = False
            self.refresh_all_information()

    def _switch_to_interface(self, widget: QWidget, route_key: str) -> None:
        if self._stacked_widget is None or self._navigation_interface is None:
            return
        self._stacked_widget.setCurrentWidget(widget)
        self._navigation_interface.setCurrentItem(route_key)

    def refresh_root(self) -> None:
        """Reset to the root directory and reload."""
        self._breadcrumb = [BreadcrumbEntry(item_id=ROOT_DIRECTORY_ID, name=ROOT_DISPLAY_NAME)]
        self.refresh_current_directory()

    def go_up_one_level(self) -> None:
        """Navigate to the parent breadcrumb entry."""
        if len(self._breadcrumb) <= 1:
            return
        self.open_breadcrumb_index(len(self._breadcrumb) - 2)

    def set_file_browser(self, file_browser: FileBrowserBackend) -> None:
        """Attach a UI-safe file browser backend and load the root directory."""
        self._disconnect_directory_bridge()
        if self._file_browser is not None and self._file_browser is not file_browser:
            # 重新登录会带着新 backend 再次进入：旧 backend 的下载调度器
            # 若继续运行，会与新调度器并发写同一批分片文件和 sqlite 行
            # （两者共享磁盘下载存储）。协作暂停并关闭旧调度器，未完成
            # 任务由新 backend 的恢复流程按持久化状态重新入队。
            # 先同步摘 sink，旧 hub 的待交付批次不得再触碰本窗口。
            self._detach_event_sinks()
            close_downloads = getattr(self._file_browser, "close_downloads", None)
            if callable(close_downloads):
                try:
                    close_downloads(wait=False)
                except Exception:  # pragma: no cover - docs/testing-exemptions.md
                    LOGGER.exception("main_window.set_file_browser.close_old_failed")
            close_uploads = getattr(self._file_browser, "close_uploads", None)
            if callable(close_uploads):
                try:
                    close_uploads(wait=False)
                except Exception:  # pragma: no cover - docs/testing-exemptions.md
                    LOGGER.exception("main_window.set_file_browser.close_old_failed")
            # 下载恢复是按 backend 一次性守卫的：新调度器不认识旧持久化
            # 任务，不重跑恢复会让暂停/继续/取消全部 KeyError，直到重启。
            # （上传恢复仍一次性：行未离开表格，重跑只会重复建行。）
            self._download_recovery_done = False
            self._download_recovery_failed = False
        self._file_browser = file_browser
        set_callback = getattr(file_browser, "set_download_event_callback", None)
        if callable(set_callback):
            set_callback(self._receive_download_event)
            self._load_transfer_history()
            self._recover_downloads()
        else:
            self._load_transfer_history()
            self._load_persisted_download_records()
        set_upload_callback = getattr(file_browser, "set_upload_event_callback", None)
        if callable(set_upload_callback):
            set_upload_callback(self._receive_upload_event)
        self._recover_uploads()
        self._begin_directory_session(file_browser)
        self.refresh_root()
        self.refresh_cloud_usage()

    def _load_transfer_history(self) -> None:
        """Load persisted transfer history once per session on a worker thread."""
        if (
            self._transfer_history is None
            or self._transfer_history_loaded
            or self._transfer_history_thread is not None
        ):
            return
        self._transfer_history_loaded = True
        thread = QThread(self)
        worker = BrowserOperationWorker(self._transfer_history.load_history)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_transfer_history_loaded)
        worker.failed.connect(self._on_transfer_history_failed)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._clear_transfer_history)
        self._transfer_history_thread = thread
        self._transfer_history_worker = worker
        thread.start()

    def _on_transfer_history_loaded(self, result: object) -> None:
        if not isinstance(result, tuple) or self._closing:
            return
        uploads: list[_TransferRecord] = []
        downloads: list[_TransferRecord] = []
        for record in result:
            if not isinstance(record, _TransferRecord):
                continue
            record.account_id = self._current_account_id()
            if self.transfer_interface._find_record(record.direction, record.task_id) is not None:
                # Same id is already alive this session (user-created race): the
                # restored row is dropped and its database row deleted; the live
                # record re-upserts its own row right away so its history is not
                # lost (design.md 4).
                if self._transfer_history is not None:
                    self._transfer_history.delete_records(record.direction, [record.task_id])
                    live_record = self.transfer_interface._find_record(
                        record.direction, record.task_id
                    )
                    if live_record is not None:
                        self.transfer_interface._save_record(live_record)
                LOGGER.warning(
                    "main_window.transfer_history.conflict_dropped direction=%s task_id=%s",
                    record.direction,
                    record.task_id,
                )
                continue
            self._raise_transfer_sequence(record.direction, record.task_id)
            if record.direction == "upload":
                merged = self._find_upload_row_by_target(
                    record.target_path, record.upload_parent_id, record.upload_name
                )
                if merged is not None:
                    # 会话恢复先到（worker 完成顺序不定）：该历史行是同一
                    # 文件的僵尸残影，删除避免双行。
                    if self._transfer_history is not None:
                        self._transfer_history.delete_records("upload", [record.task_id])
                    LOGGER.info(
                        "main_window.transfer_history.ghost_dropped task_id=%s",
                        record.task_id,
                    )
                    continue
                if record.status == "失败":
                    failed_row = self._find_failed_upload_row_by_target(
                        record.target_path, record.upload_parent_id, record.upload_name
                    )
                    if failed_row is not None:
                        # 失败会话行先到时 _find_upload_row_by_target 匹配不上
                        # （只查非终态）：同一文件的失败历史行折叠其错误信息
                        # 进会话行后删除，避免同一文件出现两行失败——与
                        # _add_persisted_upload_record 的失败折叠互为镜像。
                        self._touch_record(
                            "upload",
                            failed_row.task_id,
                            error=_join_distinct_errors(failed_row.error, record.error),
                        )
                        if self._transfer_history is not None:
                            self._transfer_history.delete_records("upload", [record.task_id])
                        LOGGER.info(
                            "main_window.transfer_history.failed_ghost_folded task_id=%s into=%s",
                            record.task_id,
                            failed_row.task_id,
                        )
                        continue
                if record.status not in _TERMINAL_TRANSFER_STATUSES:
                    # 上传侧没有调度器认领恢复行：非终态历史行重启后没有
                    # 任何执行体，原样恢复会显示成僵尸「上传中/等待中」。
                    # 统一归一为「已暂停」——有会话的行随后被上传恢复合并
                    # 修正为断点续传，文件行可单个/批量继续重传；文件夹
                    # 汇总行保持不可续传（本身没有可上传的内容）。
                    record.status = "已暂停"
                    if record.target_path is not None and record.target_path.is_file():
                        record.upload_retryable = True
                        record.can_resume = True
                    self.transfer_interface._save_record(record)
                uploads.append(record)
            else:
                if (
                    self._download_recovery_failed
                    and record.status not in _TERMINAL_TRANSFER_STATUSES
                ):
                    # 下载恢复已失败（如离线启动）而后到达的历史行：调度器
                    # 不会认领它们，与 _on_download_recovery_failed 同法归一
                    # 为可恢复的暂停态，避免僵尸「下载中」。
                    record.status = "已暂停"
                    record.can_resume = True
                    record.error = "恢复下载任务失败：调度器不可用"
                    self.transfer_interface._save_record(record)
                downloads.append(record)
        for record in uploads:
            self.transfer_interface.add_upload_record(record, render=False, persist=False)
            self._upload_task_accounts[record.task_id] = record.account_id
        for record in downloads:
            self.transfer_interface.add_download_record(record, render=False, persist=False)
            self._download_task_accounts[record.task_id] = record.account_id
        if uploads:
            self.transfer_interface._render_upload_table()
        if downloads:
            self.transfer_interface._render_download_table()
        # R7：历史加载完成后启动一次保留期清理（在 worker 线程执行）。
        self._purge_stale_transfer_records()

    def _raise_transfer_sequence(self, direction: str, task_id: str) -> None:
        """Lift the id sequence above restored numeric ids to avoid collisions."""
        match = re.fullmatch(rf"{direction}-(\d+)", task_id)
        if match is None:
            return
        number = int(match.group(1))
        if number > self._transfer_sequence:
            self._transfer_sequence = number

    def _on_transfer_history_failed(self, message: str) -> None:
        LOGGER.warning("main_window.transfer_history.load_failed error=%s", message)

    def _clear_transfer_history(self) -> None:
        self._delete_finished_thread()
        self._transfer_history_thread = None
        self._transfer_history_worker = None

    def _purge_stale_transfer_records(self) -> None:
        """Purge retention-expired history rows once per session (worker thread).

        Coordinates both stores (PRD 10-01 B6 R6): the record rows are purged
        through the history adapter, then the matching upload session states
        are discarded through the file browser so the next restart cannot
        resurrect the deleted rows. sqlite DELETE is millisecond-level, but
        the qt-threading contract 9 keeps IO off the GUI thread.
        """
        if (
            self._closing
            or self._transfer_history is None
            or self._transfer_purge_thread is not None
        ):
            return
        history = self._transfer_history
        browser = self._file_browser

        def purge() -> tuple[tuple[str, str], ...]:
            purged = history.purge_stale_records()
            upload_ids = sorted({task_id for direction, task_id in purged if direction == "upload"})
            if upload_ids:
                discard_sessions = getattr(browser, "discard_upload_sessions", None)
                if callable(discard_sessions):
                    discard_sessions(upload_ids)
            # 下载终态行的状态文件由生命周期管理，但完成态会保留到用户删行；
            # 清理记录行时残留状态一并删除，避免孤儿状态文件。
            download_ids = sorted(
                {task_id for direction, task_id in purged if direction == "download"}
            )
            if download_ids:
                remove_download_record = getattr(browser, "remove_download_record", None)
                if callable(remove_download_record):
                    for task_id in download_ids:
                        remove_download_record(task_id)
            return purged

        thread = QThread(self)
        worker = BrowserOperationWorker(purge)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_transfer_purge_succeeded)
        worker.failed.connect(self._on_transfer_purge_failed)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._clear_transfer_purge)
        self._transfer_purge_thread = thread
        self._transfer_purge_worker = worker
        thread.start()

    def _on_transfer_purge_succeeded(self, result: object) -> None:
        if not isinstance(result, tuple) or self._closing:
            return
        if result:
            LOGGER.info("main_window.transfer_purge.deleted count=%d", len(result))
        uploads = {task_id for direction, task_id in result if direction == "upload"}
        downloads = {task_id for direction, task_id in result if direction == "download"}
        # R8：清理发生在历史行渲染之后，删除的行要从界面同步移除。
        if uploads:
            self.transfer_interface.remove_records("upload", uploads)
        if downloads:
            self.transfer_interface.remove_records("download", downloads)

    def _on_transfer_purge_failed(self, message: str) -> None:
        LOGGER.warning("main_window.transfer_purge.failed error=%s", message)

    def _clear_transfer_purge(self) -> None:
        self._delete_finished_thread()
        self._transfer_purge_thread = None
        self._transfer_purge_worker = None

    def set_auth_session(self, session: AuthSession) -> None:
        """Attach a safe authenticated-session summary to the UI."""
        self._auth_session = session
        self.transfer_interface.current_account_id = session.account_id
        self.account_interface.set_session(session)
        title_name = session.display_name or _mask_account_id(session.account_id)
        self.setWindowTitle(f"OpenWoPan - {title_name}")

    def clear_auth_session(self) -> None:
        """Clear account state from the UI."""
        self._abort_upload_enqueue()
        self._auth_session = None
        self.transfer_interface.current_account_id = ""
        self._cloud_usage = None
        self._recycle_dirty = False
        self.account_interface.set_session(None)
        self.account_interface.set_usage(None)
        self.file_interface.set_storage_usage(None)
        self.setWindowTitle("OpenWoPan")

    def detach_file_browser(self) -> None:
        """Drop the authenticated backend and return the file page to its login state.

        Logging out must leave no usable channel behind: the previous backend
        carries the old account's cookie, and its download scheduler keeps writing
        the shared on-disk shards. Closing it cooperatively preserves resume state,
        so the next login's backend picks the unfinished work back up.

        Unlike :meth:`closeEvent` this neither hides nor closes the window, and it
        must not: logout returns to the login window while the app keeps running.
        """
        file_browser = self._file_browser
        LOGGER.info("main_window.detach.start has_backend=%s", file_browser is not None)
        self._disconnect_directory_bridge()
        if file_browser is not None:
            # 先同步摘 sink：旧 hub 的待交付批次不得再触碰已解绑的窗口。
            self._detach_event_sinks()
            close_downloads = getattr(file_browser, "close_downloads", None)
            close_uploads = getattr(file_browser, "close_uploads", None)
            if callable(close_downloads) or callable(close_uploads):

                def close_backend() -> None:
                    if callable(close_downloads):
                        close_downloads(wait=False)
                    if callable(close_uploads):
                        close_uploads(wait=False)

                close_thread = QThread(self)
                close_worker = BrowserOperationWorker(close_backend)
                close_worker.moveToThread(close_thread)
                close_thread.started.connect(close_worker.run)
                close_worker.succeeded.connect(close_thread.quit)
                close_worker.failed.connect(close_thread.quit)
                close_worker.login_required.connect(close_thread.quit)
                close_thread.finished.connect(self._clear_download_close)
                self._download_close_thread = close_thread
                self._download_close_worker = close_worker
                close_thread.start()

            self._file_browser = None
            self._items = []
            self._breadcrumb = [
                BreadcrumbEntry(item_id=ROOT_DIRECTORY_ID, name=ROOT_DISPLAY_NAME)
            ]
            self._end_directory_session()
            self._folder_prepare_pending.clear()
            self._download_target_pending.clear()
            self._download_operations.clear()
            self._download_reserved_targets.clear()
            self._upload_conflict_pending.clear()
            self._upload_scan_pending.clear()
            # Download recovery is per-backend: the old scheduler's tasks live in
            # persistent state the next backend must re-enqueue, so the once-only
            # guard has to re-arm. Uploads keep their once-per-session guard because
            # their rows never left the table and would only be duplicated.
            self._download_recovery_done = False
            self._download_recovery_failed = False
            self._set_status("请先登录")
            self.refresh_cloud_usage()
            self._render_items()
        LOGGER.info("main_window.detach.complete")

    def auth_session(self) -> AuthSession | None:
        """Return the current safe session summary."""
        return self._auth_session

    def refresh_cloud_usage(self) -> None:
        """Refresh account cloud usage from the application service."""
        if self._file_browser is None or self._auth_session is None:
            self._cloud_usage = None
            self.account_interface.set_usage(None)
            self.file_interface.set_storage_usage(None)
            return
        if self._usage_thread is not None:
            LOGGER.debug("main_window.cloud_usage.refresh.skipped_busy")
            return
        LOGGER.info("main_window.cloud_usage.refresh.start")
        account_id = self._auth_session.account_id
        file_browser = self._file_browser
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.get_cloud_usage(account_id))
        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_cloud_usage_succeeded)
        worker.failed.connect(self._on_cloud_usage_failed)
        worker.login_required.connect(self._on_cloud_usage_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_cloud_usage)

        self._usage_thread = thread
        self._usage_worker = worker
        thread.start()

    def _on_cloud_usage_succeeded(self, result: object) -> None:
        usage = cast(WopanCloudUsage, result)
        self._cloud_usage = usage
        self.account_interface.set_usage(usage)
        self.file_interface.set_storage_usage(usage)
        self._set_status("空间信息已刷新")
        LOGGER.info(
            "main_window.cloud_usage.refresh.success used_bytes=%s total_bytes=%s",
            usage.used_bytes,
            usage.total_bytes,
        )

    def _on_cloud_usage_failed(self, message: str) -> None:
        LOGGER.warning("main_window.cloud_usage.refresh.failed error=%s", message)
        self._set_status(f"空间信息刷新失败：{message}")
        InfoBar.warning(title="空间信息刷新失败", content=message, parent=self)

    def _on_cloud_usage_login_required(self, message: str) -> None:
        LOGGER.info("main_window.cloud_usage.login_required")
        self._show_login_required_error(message)

    def _delete_finished_thread(self) -> None:
        thread = self.sender()
        if isinstance(thread, QThread):
            thread.deleteLater()

    def _clear_download_close(self) -> None:
        self._delete_finished_thread()
        self._download_close_thread = None
        self._download_close_worker = None

    def _clear_cloud_usage(self) -> None:
        self._delete_finished_thread()
        self._usage_thread = None
        self._usage_worker = None

    def refresh_all_information(self) -> None:
        """Reload account-side information and the currently opened directory."""
        LOGGER.info("main_window.refresh_all.start")
        self.refresh_cloud_usage()
        self.refresh_current_directory(force=True)
        LOGGER.info("main_window.refresh_all.complete")

    def prompt_logout(self) -> None:
        """Confirm logout before returning to the login flow."""
        message = MessageBox("退出登录", "确定要退出当前账号并返回登录页吗？", self)
        accepted = message.exec()
        message.deleteLater()
        if accepted:
            self.logout_current_session()

    def logout_current_session(self) -> None:
        """Request application-level logout orchestration."""
        LOGGER.info("main_window.logout.requested has_session=%s", self._auth_session is not None)
        self.logout_requested.emit()

    def refresh_current_directory(
        self,
        after: Callable[[list[WopanItem], bool], None] | None = None,
        *,
        force: bool = False,
    ) -> None:
        """Load the current directory through the session directory coordinator.

        ``after`` runs on the GUI thread with the fresh item list once the
        refresh lands; it is dropped when the refresh fails. The callback also
        receives ``still_current`` — False when the user navigated away after
        the refresh was requested, so directory-dependent checks must be
        skipped. Use this instead of reading ``_items`` right after this call —
        the refresh is asynchronous.

        Pure navigation calls may be served synchronously from the
        visited-directory cache; ``force=True`` or an ``after`` callback always
        fetches fresh data from the network.
        """
        coordinator = self._directory_requests
        bridge = self._directory_bridge
        if self._file_browser is None or coordinator is None or bridge is None:
            self._items = []
            self._set_status("请先登录")
            self._render_items()
            return
        parent_id = self.current_directory_id()
        self._nav_seq += 1
        seq = self._nav_seq
        if after is not None:
            self._pending_refresh_callbacks[seq] = (parent_id, after)
        fresh = force or after is not None
        if fresh or coordinator.peek(parent_id) is None:
            LOGGER.info(
                "main_window.refresh.start parent_id=%s seq=%s force=%s",
                parent_id,
                seq,
                fresh,
            )
            self._set_status("正在加载...")
        else:
            LOGGER.debug("main_window.refresh.cache_hit parent_id=%s", parent_id)
        self._pending_directory_responses.add((self._directory_session, seq))
        coordinator.request(
            parent_id,
            seq=seq,
            force=fresh,
            on_done=bridge.forward,
        )

    def _disconnect_directory_bridge(self) -> None:
        bridge = self._directory_bridge
        if bridge is not None:
            bridge.disconnect_all()
        self._directory_bridge = None

    def _begin_directory_session(self, file_browser: FileBrowserBackend) -> None:
        self._disconnect_directory_bridge()
        old = self._directory_requests
        if old is not None:
            old.begin_session()
        coordinator = DirectoryCoordinator(
            lambda parent_id: file_browser.list_directory(parent_id)
        )
        bridge = _DirectoryResponseBridge(self._on_directory_response)
        self._directory_requests = coordinator
        self._directory_session = coordinator.session
        self._directory_bridge = bridge
        self._pending_refresh_callbacks.clear()
        self._pending_directory_responses.clear()

    def _end_directory_session(self) -> None:
        self._disconnect_directory_bridge()
        old = self._directory_requests
        self._directory_requests = None
        self._directory_session = 0
        self._pending_refresh_callbacks.clear()
        self._pending_directory_responses.clear()
        self._upload_refresh_pending = False
        if old is not None:
            old.begin_session()

    def _invalidate_directories(self, parent_ids: Sequence[str | None]) -> None:
        """Invalidate the affected parent listings after a server mutation."""
        coordinator = self._directory_requests
        if coordinator is None:
            return
        valid = [parent_id for parent_id in parent_ids if parent_id]
        if valid:
            coordinator.invalidate_for_mutation(valid)
        else:
            coordinator.invalidate_all()

    def _invalidate_all_directories(self) -> None:
        coordinator = self._directory_requests
        if coordinator is not None:
            coordinator.invalidate_all()

    def directory_busy(self) -> bool:
        """Whether a directory listing or its pending GUI apply is in flight."""
        if self._pending_directory_responses:
            return True
        coordinator = self._directory_requests
        return coordinator is not None and coordinator.busy()

    def _on_directory_response(self, response: object) -> None:
        if not isinstance(response, DirectoryResponse):
            return
        self._pending_directory_responses.discard((response.session, response.seq))
        coordinator = self._directory_requests
        if (
            self._closing
            or coordinator is None
            or not coordinator.is_current_session(response.session)
        ):
            return
        entry = self._pending_refresh_callbacks.get(response.seq)
        if response.stale or response.seq != self._nav_seq:
            if entry is not None:
                self._pending_refresh_callbacks.pop(response.seq, None)
                if response.ok:
                    entry[1](list(response.items), False)
            self._maybe_replay_upload_refresh()
            return
        if not response.ok:
            self._pending_refresh_callbacks.pop(response.seq, None)
            self._handle_directory_failure(response)
            self._maybe_replay_upload_refresh()
            return
        self._items = list(response.items)
        LOGGER.info(
            "main_window.refresh.success parent_id=%s item_count=%s",
            response.parent_id,
            len(self._items),
        )
        self._render_items()
        if entry is not None:
            self._pending_refresh_callbacks.pop(response.seq, None)
            requested_parent_id, after = entry
            after(self._items, self.current_directory_id() == requested_parent_id)
        self._sync_folder_tree()
        self._maybe_replay_upload_refresh()

    def _handle_directory_failure(self, response: DirectoryResponse) -> None:
        error = response.error
        message = str(error) if error is not None else "加载失败"
        if isinstance(error, FileBrowserLoginRequiredError):
            self._discard_pending_upload_reports("login_required")
            LOGGER.info(
                "main_window.refresh.login_required parent_id=%s", response.parent_id
            )
            self._set_status(message)
            self.login_required.emit(message)
            return
        self._discard_pending_upload_reports("refresh_failed")
        LOGGER.warning(
            "main_window.refresh.failed parent_id=%s error=%s",
            response.parent_id,
            message,
        )
        self._set_status(f"加载失败：{message}")
        InfoBar.error(title="加载失败", content=message, parent=self)

    def _maybe_replay_upload_refresh(self) -> None:
        if self._closing or not self._upload_refresh_pending:
            return
        if self.directory_busy():
            return
        self._upload_refresh_pending = False
        if self._pending_upload_visibility:
            QTimer.singleShot(0, self._run_upload_refresh_now)

    def _sync_folder_tree(self) -> None:
        """Rebuild the navigation tree expanded along the current path."""
        file_browser = self._file_browser
        coordinator = self._directory_requests
        if file_browser is None or coordinator is None:
            return
        if self._tree_sync_thread is not None:
            # A tree sync is in flight; remember the latest intent so the
            # pending request is replayed once it clears instead of being
            # dropped (trailing semantics, mirroring the directory refresh).
            self._tree_sync_pending = True
            LOGGER.debug("main_window.tree_sync.skipped_busy")
            return
        breadcrumb = tuple(self._breadcrumb)
        current_folders = tuple(item for item in self._items if item.kind is WopanItemKind.FOLDER)
        # Split the ancestor levels into cached vs missing on the GUI thread
        # (B24); the worker closure below only ever touches immutable data
        # captured here (qt-threading contract: no cache access in workers).
        cached_levels: list[tuple[WopanItem, ...] | None] = []
        missing: list[tuple[int, str]] = []
        versions: dict[str, int] = {}
        for index, entry in enumerate(breadcrumb[:-1]):
            cached = coordinator.peek(entry.item_id)
            if cached is None:
                missing.append((index, entry.item_id))
                versions[entry.item_id] = coordinator.version_of(entry.item_id)
                cached_levels.append(None)
            else:
                cached_levels.append(cached)
        if not missing:
            # Every ancestor level is cached: render directly on the GUI
            # thread without spawning a worker or issuing any request.
            LOGGER.debug("main_window.tree_sync.cache_hit depth=%s", len(breadcrumb))
            self._tree_sync_session = self._directory_session
            self._tree_sync_missing = ()
            self._tree_sync_versions = {}
            self._on_tree_sync_succeeded([*cached_levels, current_folders])
            return
        LOGGER.info(
            "main_window.tree_sync.start depth=%s missing=%s", len(breadcrumb), len(missing)
        )
        missing_levels = tuple(missing)
        captured_cached = tuple(cached_levels)

        def operation() -> list[tuple[WopanItem, ...]]:
            fetched: dict[int, tuple[WopanItem, ...]] = {}
            for index, item_id in missing_levels:
                fetched[index] = tuple(file_browser.list_directory(item_id))
            levels = [
                fetched[index] if cached is None else cached
                for index, cached in enumerate(captured_cached)
            ]
            levels.append(current_folders)
            return levels

        thread = QThread(self)
        worker = BrowserOperationWorker(operation)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_tree_sync_succeeded)
        worker.failed.connect(self._on_tree_sync_failed)
        worker.login_required.connect(self._on_tree_sync_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_tree_sync)
        self._tree_sync_missing = missing_levels
        self._tree_sync_versions = versions
        self._tree_sync_session = self._directory_session
        self._tree_sync_thread = thread
        self._tree_sync_worker = worker
        thread.start()

    def _on_tree_sync_succeeded(self, result: object) -> None:
        if self._closing:
            return
        if self._tree_sync_session != self._directory_session:
            return
        if not isinstance(result, list) or not all(
            isinstance(level, (list, tuple)) for level in result
        ):
            LOGGER.debug("main_window.tree_sync.invalid_result")
            return
        # The worker returns FULL listings (folders + files, server order) so
        # the freshly fetched ancestor levels can be cached (B24); the tree
        # render consumes the folder subset of each level.
        coordinator = self._directory_requests
        if coordinator is not None:
            for index, item_id in self._tree_sync_missing:
                coordinator.remember(
                    item_id,
                    cast(Sequence[WopanItem], result[index]),
                    version=self._tree_sync_versions.get(item_id),
                )
        self.file_interface.render_folder_tree(
            tuple(self._breadcrumb),
            tuple(
                tuple(item for item in level if item.kind is WopanItemKind.FOLDER)
                for level in result
            ),
        )

    def _on_tree_sync_failed(self, message: str) -> None:
        # The tree is auxiliary navigation; the breadcrumb stays correct, so
        # a failed sync only degrades the pane and must not alarm the user.
        LOGGER.debug("main_window.tree_sync.failed error_length=%s", len(message))

    def _on_tree_sync_login_required(self, message: str) -> None:
        LOGGER.debug("main_window.tree_sync.login_required")

    def _clear_tree_sync(self) -> None:
        self._delete_finished_thread()
        self._tree_sync_thread = None
        self._tree_sync_worker = None
        self._tree_sync_missing = ()
        self._tree_sync_versions = {}
        self._tree_sync_session = 0
        if self._tree_sync_pending:
            self._tree_sync_pending = False
            self._sync_folder_tree()

    def _on_search_jump_requested(
        self,
        path_ids: tuple[str, ...],
        path_names: tuple[str, ...],
        select_item_id: str | None,
    ) -> None:
        """Jump the file view to the folder and optionally select the item."""
        already_there = [entry.item_id for entry in self._breadcrumb] == list(path_ids)
        if already_there and select_item_id is None:
            return
        if not already_there:
            self._breadcrumb = [
                BreadcrumbEntry(item_id=item_id, name=name)
                for item_id, name in zip(path_ids, path_names, strict=True)
            ]
        if select_item_id is not None:
            # 刷新落地后在 GUI 线程选中目标行（带 after 的刷新一律等待新列表）；
            # 已在目标目录时同样等待刷新，避免选中跑在列表更新前。
            self.refresh_current_directory(
                after=lambda items, still_current: (
                    self._select_item_row(select_item_id) if still_current else None
                )
            )
        else:
            self.refresh_current_directory()

    def _select_item_row(self, item_id: str) -> None:
        """Select and scroll to the row whose item id matches."""
        for row, item in enumerate(self._visible_items()):
            if item.item_id == item_id:
                table = self.file_interface.file_table
                table.selectRow(row)
                table.scrollToItem(
                    table.item(row, 0),
                    QAbstractItemView.ScrollHint.PositionAtCenter,
                )
                self.update_operation_controls()
                return
        self._set_status("目标对象不在当前列表中（可能已被移动或删除）")

    def open_tree_path(self, path_ids: tuple[str, ...], path_names: tuple[str, ...]) -> None:
        """Navigate to the folder identified by a folder-tree node path."""
        if not path_ids or not path_names:
            return
        if [entry.item_id for entry in self._breadcrumb] == list(path_ids):
            return
        self._breadcrumb = [
            BreadcrumbEntry(item_id=item_id, name=name)
            for item_id, name in zip(path_ids, path_names, strict=True)
        ]
        self.refresh_current_directory()

    def request_search(self) -> None:
        """Run a global search with the keyword from the top search bar."""
        keyword = self.file_interface.search_bar.text().strip()
        if not keyword:
            return
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        self._show_search_window(keyword)

    def _show_search_window(self, keyword: str) -> None:
        """Open (or raise) the standalone search window and run the search."""
        file_browser = self._file_browser
        if file_browser is None:
            self._set_status("请先登录")
            return
        if self._search_window is None:
            self._search_window = SearchResultsWindow(
                self._search_callable,
                self._resolve_directory_path_callable,
                parent=self,
            )
            self._search_window.jump_requested.connect(self._on_search_jump_requested)
            self._search_window.download_requested.connect(self.download_search_item)
        self._search_window.show()
        self._search_window.raise_()
        self._search_window.activateWindow()
        self._search_window.start_search(keyword)

    def _search_callable(self, keyword: str, page_no: int, page_size: int) -> list[WopanItem]:
        file_browser = self._file_browser
        if file_browser is None:
            raise FileBrowserError("请先登录")
        return file_browser.search_files(keyword, page_no, page_size)

    def _resolve_directory_path_callable(self, directory_id: str) -> list[tuple[str, str]]:
        file_browser = self._file_browser
        if file_browser is None:
            raise FileBrowserError("请先登录")
        return file_browser.resolve_directory_path(directory_id)

    def download_search_item(self, item: WopanItem) -> None:
        """Download one file handed over from the search results window."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        if item.kind is not WopanItemKind.FILE or not item.download_id:
            self._set_status("只能下载文件")
            InfoBar.warning(title="下载", content="只能下载文件", parent=self)
            return
        if self._settings.ask_download_location:
            path_text, _selected_filter = QFileDialog.getSaveFileName(self, "保存文件", item.name)
            if not path_text:
                return
            paths = [(item, Path(path_text))]
            self._submit_download_items(paths, automatic=False)
            return
        folder = self._settings.default_download_path
        paths = [(item, folder / _safe_local_file_name(item.name))]
        self._submit_download_items(paths, automatic=True)

    def create_folder_with_name(self, name: str) -> None:
        """Create a folder in the current directory."""
        requested_name = name.strip()
        if not requested_name:
            self._set_status("文件夹名称不能为空")
            InfoBar.warning(title="新建文件夹", content="文件夹名称不能为空", parent=self)
            return
        if self._file_browser is None:
            self._set_status("请先登录")
            return

        if self._create_thread is not None:
            LOGGER.debug("main_window.create_folder.skipped_busy")
            return
        parent_id = self.current_directory_id()
        folder_name = _next_available_name(
            requested_name,
            existing_names={item.name for item in self._items},
        )
        LOGGER.info(
            "main_window.create_folder.start parent_id=%s name_length=%s renamed=%s",
            parent_id,
            len(folder_name),
            folder_name != requested_name,
        )
        file_browser = self._file_browser
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.create_folder(parent_id, folder_name))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_create_folder_succeeded)
        worker.failed.connect(self._on_create_folder_failed)
        worker.login_required.connect(self._on_create_folder_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_create_folder)
        self._create_thread = thread
        self._create_worker = worker
        self._create_parent_id = parent_id
        self._create_folder_name = folder_name
        thread.start()

    def _on_create_folder_succeeded(self, result: object) -> None:
        created_item = cast(WopanItem, result)
        folder_name = self._create_folder_name or created_item.name
        LOGGER.info("main_window.create_folder.success item_id=%s", created_item.item_id)
        self._invalidate_directories([self._create_parent_id, created_item.parent_id])
        self.refresh_current_directory(
            after=lambda items, still_current: self._report_create_visibility(
                created_item, folder_name, still_current
            )
        )

    def _report_create_visibility(
        self, created_item: WopanItem, folder_name: str, still_current: bool
    ) -> None:
        if still_current and not any(item.item_id == created_item.item_id for item in self._items):
            LOGGER.warning(
                "main_window.create_folder.not_visible_after_refresh item_id=%s parent_id=%s",
                created_item.item_id,
                created_item.parent_id,
            )
            self._set_status(f"已创建「{folder_name}」，但刷新后未在当前目录看到，请稍后再刷新")
        else:
            InfoBar.success(title="创建成功", content=f"已创建「{folder_name}」", parent=self)

    def _on_create_folder_failed(self, message: str) -> None:
        LOGGER.warning("main_window.create_folder.failed error=%s", message)
        self._set_status(f"新建文件夹失败：{message}")
        InfoBar.error(title="新建文件夹失败", content=message, parent=self)

    def _on_create_folder_login_required(self, message: str) -> None:
        self._show_login_required_error(message)

    def _clear_create_folder(self) -> None:
        self._delete_finished_thread()
        self._create_thread = None
        self._create_worker = None
        self._create_parent_id = None
        self._create_folder_name = None

    def rename_displayed_item(self, row: int, new_name: str) -> None:
        """Rename a displayed file or folder row."""
        item = self._item_at_row(row)
        if item is None:
            return
        item_name = new_name.strip()
        if not item_name:
            self._set_status("名称不能为空")
            InfoBar.warning(title="重命名", content="名称不能为空", parent=self)
            return
        if self._file_browser is None:
            self._set_status("请先登录")
            return

        if self._rename_thread is not None:
            LOGGER.debug("main_window.rename.skipped_busy")
            return
        file_browser = self._file_browser
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.rename_item(item, item_name))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_rename_succeeded)
        worker.failed.connect(self._on_rename_failed)
        worker.login_required.connect(self._on_rename_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_rename)
        self._rename_thread = thread
        self._rename_worker = worker
        self._rename_parent_id = item.parent_id or self.current_directory_id()
        thread.start()

    def _on_rename_succeeded(self, result: object) -> None:
        self._invalidate_directories([self._rename_parent_id])
        self.refresh_current_directory()

    def _on_rename_failed(self, message: str) -> None:
        self._set_status(f"重命名失败：{message}")
        InfoBar.error(title="重命名失败", content=message, parent=self)

    def _on_rename_login_required(self, message: str) -> None:
        self._show_login_required_error(message)

    def _clear_rename(self) -> None:
        self._delete_finished_thread()
        self._rename_thread = None
        self._rename_worker = None
        self._rename_parent_id = None

    def delete_displayed_item(self, row: int) -> None:
        """Delete a displayed file or folder row."""
        self.delete_displayed_items([row])

    def delete_displayed_items(self, rows: Sequence[int]) -> None:
        """Delete one or more displayed rows in a single batch request."""
        items = self._items_at_rows(rows)
        if not items:
            return
        if self._file_browser is None:
            self._set_status("请先登录")
            return

        if self._delete_thread is not None:
            LOGGER.debug("main_window.delete.skipped_busy")
            InfoBar.warning(title="删除", content="已有删除任务进行中，请稍候", parent=self)
            return
        file_browser = self._file_browser
        batch = tuple(items)
        self.file_interface.set_operation_busy(True)
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.delete_items(batch))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_delete_succeeded)
        worker.failed.connect(self._on_delete_failed)
        worker.login_required.connect(self._on_delete_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_delete)
        self._delete_thread = thread
        self._delete_worker = worker
        self._delete_parent_ids = tuple(
            sorted({item.parent_id or self.current_directory_id() for item in items})
        )
        thread.start()

    def _on_delete_succeeded(self, result: object) -> None:
        self._invalidate_directories(list(self._delete_parent_ids))
        self.refresh_current_directory()

    def _on_delete_failed(self, message: str) -> None:
        self._set_status(f"删除失败：{message}")
        InfoBar.error(title="删除失败", content=message, parent=self)

    def _on_delete_login_required(self, message: str) -> None:
        self._show_login_required_error(message)

    def _clear_delete(self) -> None:
        self.file_interface.set_operation_busy(False)
        self._delete_finished_thread()
        self._delete_thread = None
        self._delete_worker = None
        self._delete_parent_ids = ()

    def move_displayed_item(self, row: int, target_parent_id: str) -> None:
        """Move a displayed file or folder row to another directory."""
        self.move_displayed_items([row], target_parent_id)

    def move_displayed_items(self, rows: Sequence[int], target_parent_id: str) -> None:
        """Move one or more displayed rows in a single batch request."""
        items = self._items_at_rows(rows)
        if not items:
            return
        target_id = target_parent_id.strip()
        if not target_id:
            self._set_status("目标文件夹不能为空")
            InfoBar.warning(title="移动", content="目标文件夹不能为空", parent=self)
            return
        self._start_move_batch(tuple(items), target_id)

    def copy_displayed_items(self, rows: Sequence[int], target_parent_id: str) -> None:
        """Copy one or more displayed rows in a single batch request."""
        items = self._items_at_rows(rows)
        if not items:
            return
        target_id = target_parent_id.strip()
        if not target_id:
            self._set_status("目标文件夹不能为空")
            InfoBar.warning(title="复制", content="目标文件夹不能为空", parent=self)
            return
        self._start_copy_batch(tuple(items), target_id)

    def _start_move_batch(self, items: tuple[WopanItem, ...], target_id: str) -> None:
        file_browser = self._file_browser
        if file_browser is None:
            self._set_status("请先登录")
            return

        if self._move_thread is not None:
            LOGGER.debug("main_window.move.skipped_busy")
            InfoBar.warning(title="移动", content="已有移动任务进行中，请稍候", parent=self)
            return
        self._set_status(f"正在移动 {len(items)} 个项目…")
        self.file_interface.set_operation_busy(True)
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.move_items(items, target_id))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_move_succeeded)
        worker.failed.connect(self._on_move_failed)
        worker.login_required.connect(self._on_move_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_move)
        self._move_thread = thread
        self._move_worker = worker
        self._move_parent_ids = tuple(
            sorted(
                {
                    *(item.parent_id or self.current_directory_id() for item in items),
                    target_id,
                }
            )
        )
        thread.start()

    def _start_copy_batch(self, items: tuple[WopanItem, ...], target_id: str) -> None:
        file_browser = self._file_browser
        if file_browser is None:
            self._set_status("请先登录")
            return

        if self._copy_thread is not None:
            LOGGER.debug("main_window.copy.skipped_busy")
            InfoBar.warning(title="复制", content="已有复制任务进行中，请稍候", parent=self)
            return
        self._set_status(f"正在复制 {len(items)} 个项目…")
        self.file_interface.set_operation_busy(True)
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.copy_items(items, target_id))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_copy_succeeded)
        worker.failed.connect(self._on_copy_failed)
        worker.login_required.connect(self._on_copy_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_copy)
        self._copy_thread = thread
        self._copy_worker = worker
        self._copy_target_id = target_id
        thread.start()

    def _on_move_succeeded(self, result: object) -> None:
        self._invalidate_directories(list(self._move_parent_ids))
        self.refresh_current_directory()

    def _on_move_failed(self, message: str) -> None:
        self._set_status(f"移动失败：{message}")
        InfoBar.error(title="移动失败", content=message, parent=self)

    def _on_move_login_required(self, message: str) -> None:
        self._show_login_required_error(message)

    def _clear_move(self) -> None:
        self.file_interface.set_operation_busy(False)
        self._delete_finished_thread()
        self._move_thread = None
        self._move_worker = None
        self._move_parent_ids = ()

    def _on_copy_succeeded(self, result: object) -> None:
        self._invalidate_directories([self._copy_target_id])
        self.refresh_current_directory()
        InfoBar.success(title="复制", content="复制完成", parent=self)

    def _on_copy_failed(self, message: str) -> None:
        self._set_status(f"复制失败：{message}")
        InfoBar.error(title="复制失败", content=message, parent=self)

    def _on_copy_login_required(self, message: str) -> None:
        self._show_login_required_error(message)

    def _clear_copy(self) -> None:
        self.file_interface.set_operation_busy(False)
        self._delete_finished_thread()
        self._copy_thread = None
        self._copy_worker = None
        self._copy_target_id = None

    def refresh_recycle_items(self) -> None:
        """Load recycle-bin entries on a worker thread."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        if self._recycle_list_thread is not None:
            LOGGER.debug("main_window.recycle_list.skipped_busy")
            return
        file_browser = self._file_browser
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.list_recycle_items())
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_recycle_list_succeeded)
        worker.failed.connect(self._on_recycle_list_failed)
        worker.login_required.connect(self._on_recycle_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_recycle_list)
        self._recycle_list_thread = thread
        self._recycle_list_worker = worker
        thread.start()

    def _on_recycle_list_succeeded(self, result: object) -> None:
        items = cast("list[WopanRecycleItem]", result)
        LOGGER.info("main_window.recycle_list.success item_count=%s", len(items))
        self.recycle_interface.render_items(items)

    def _on_recycle_list_failed(self, message: str) -> None:
        self._set_status(f"回收站加载失败：{message}")
        InfoBar.error(title="回收站加载失败", content=message, parent=self)

    def _on_recycle_login_required(self, message: str) -> None:
        self._show_login_required_error(message)

    def _clear_recycle_list(self) -> None:
        self._delete_finished_thread()
        self._recycle_list_thread = None
        self._recycle_list_worker = None

    def _restore_recycle_items(self, delete_nos: Sequence[str]) -> None:
        """Restore recycle-bin entries back to their original folders."""
        file_browser = self._file_browser
        if file_browser is None:
            self._set_status("请先登录")
            return
        batch = tuple(delete_nos)
        if not batch:
            return
        self._start_recycle_action(
            lambda: file_browser.restore_recycle_items(batch),
            self._on_recycle_restore_succeeded,
            self._on_recycle_restore_failed,
        )

    def _purge_recycle_items(self, delete_nos: Sequence[str]) -> None:
        """Permanently delete recycle-bin entries after UI confirmation."""
        file_browser = self._file_browser
        if file_browser is None:
            self._set_status("请先登录")
            return
        batch = tuple(delete_nos)
        if not batch:
            return
        self._start_recycle_action(
            lambda: file_browser.purge_recycle_items(batch),
            self._on_recycle_purge_succeeded,
            self._on_recycle_purge_failed,
        )

    def _empty_recycle_bin(self) -> None:
        """Permanently delete every recycle-bin entry after UI confirmation."""
        file_browser = self._file_browser
        if file_browser is None:
            self._set_status("请先登录")
            return
        self._start_recycle_action(
            file_browser.empty_recycle_bin,
            self._on_recycle_empty_succeeded,
            self._on_recycle_empty_failed,
        )

    def _start_recycle_action(
        self,
        operation: Callable[[], object],
        on_succeeded: Callable[[object], None],
        on_failed: Callable[[str], None],
    ) -> None:
        """Run one recycle-bin mutation on a worker thread."""
        if self._recycle_action_thread is not None:
            LOGGER.debug("main_window.recycle_action.skipped_busy")
            return
        thread = QThread(self)
        worker = BrowserOperationWorker(operation)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(on_succeeded)
        worker.failed.connect(on_failed)
        worker.login_required.connect(self._on_recycle_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_recycle_action)
        self._recycle_action_thread = thread
        self._recycle_action_worker = worker
        thread.start()

    def _on_recycle_restore_succeeded(self, result: object) -> None:
        # 恢复的目标目录不一定是当前目录；脏标记消费只强制刷新当前目录，
        # 其他目录的缓存必须整体失效，否则导航过去会看到缺少恢复文件的旧列表。
        self._invalidate_all_directories()
        self._recycle_dirty = True
        self._set_status("恢复成功，已回到原位置")
        self.refresh_recycle_items()

    def _on_recycle_restore_failed(self, message: str) -> None:
        self._set_status(f"恢复失败：{message}")
        InfoBar.error(title="恢复失败", content=message, parent=self)

    def _on_recycle_purge_succeeded(self, result: object) -> None:
        self._recycle_dirty = True
        self._set_status("已彻底删除，无法恢复")
        self.refresh_recycle_items()

    def _on_recycle_purge_failed(self, message: str) -> None:
        self._set_status(f"彻底删除失败：{message}")
        InfoBar.error(title="彻底删除失败", content=message, parent=self)

    def _on_recycle_empty_succeeded(self, result: object) -> None:
        self._recycle_dirty = True
        self._set_status("回收站已清空")
        self.refresh_recycle_items()

    def _on_recycle_empty_failed(self, message: str) -> None:
        self._set_status(f"清空回收站失败：{message}")
        InfoBar.error(title="清空回收站失败", content=message, parent=self)

    def _clear_recycle_action(self) -> None:
        self._delete_finished_thread()
        self._recycle_action_thread = None
        self._recycle_action_worker = None

    def download_displayed_item(
        self, row: int, local_path: Path, *, run_in_background: bool = True
    ) -> None:
        """Submit one displayed file through the same scheduler path as batches."""
        item = self._item_at_row(row)
        if item is None:
            return
        self._submit_download_items([(item, local_path)], run_in_background=run_in_background)

    def _submit_download_items(
        self,
        items: list[tuple[WopanItem, Path]],
        *,
        run_in_background: bool = True,
        automatic: bool = False,
    ) -> None:
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        valid = []
        for item, path in items:
            if item.kind is not WopanItemKind.FILE:
                self._set_status("只能下载文件")
                return
            if not path.name:
                self._set_status("保存路径不能为空")
                return
            valid.append((item, path))
        if not valid:
            return
        if run_in_background:
            if self._download_target_thread is not None:
                self._download_target_pending.append((valid, automatic, run_in_background))
                return
            self._start_download_target_scan(valid, automatic, run_in_background)
            return
        try:
            names = self._scan_download_target_names(valid, automatic)
        except OSError as exc:
            self._on_download_target_scan_failed(str(exc))
            return
        self._on_download_targets_scanned((valid, automatic, run_in_background, names))

    @staticmethod
    def _scan_download_target_names(
        items: list[tuple[WopanItem, Path]],
        automatic: bool,
    ) -> dict[Path, set[str]]:
        names: dict[Path, set[str]] = {}
        for _item, path in items:
            parent = path.parent
            if parent in names:
                continue
            if automatic:
                parent.mkdir(parents=True, exist_ok=True)
            if not parent.is_dir():
                raise OSError("下载目录不可用")
            names[parent] = {entry.name for entry in parent.iterdir()}
        return names

    def _start_download_target_scan(
        self,
        items: list[tuple[WopanItem, Path]],
        automatic: bool,
        run_in_background: bool,
    ) -> None:
        thread = QThread(self)
        worker = BrowserOperationWorker(
            lambda: (
                items,
                automatic,
                run_in_background,
                self._scan_download_target_names(items, automatic),
            )
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_download_targets_scanned)
        worker.failed.connect(self._on_download_target_scan_failed)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._clear_download_target_scan)
        self._download_target_thread = thread
        self._download_target_worker = worker
        self._set_status("正在检查下载目标...")
        thread.start()

    def _clear_download_target_scan(self) -> None:
        self._delete_finished_thread()
        self._download_target_thread = None
        self._download_target_worker = None
        if self._download_target_pending and not self._closing:
            items, automatic, run_in_background = self._download_target_pending.pop(0)
            self._start_download_target_scan(items, automatic, run_in_background)

    def _on_download_target_scan_failed(self, message: str) -> None:
        if self._closing:
            return
        self._set_status(f"下载目录不可用：{message}")
        InfoBar.error(title="下载目录不可用", content=message, parent=self)

    def _on_download_targets_scanned(self, result: object) -> None:
        if self._closing:
            return
        valid, automatic, run_in_background, names = cast(
            tuple[list[tuple[WopanItem, Path]], bool, bool, dict[Path, set[str]]], result
        )
        resolved = self._resolve_download_targets(valid, names, automatic=automatic)
        if resolved is None:
            return
        skipped_count = len(valid) - len(resolved)
        if not resolved:
            self._set_status(f"已跳过 {skipped_count} 个冲突项目")
            return
        if skipped_count:
            self._set_status(f"已跳过 {skipped_count} 个冲突项目")
        if callable(getattr(self._file_browser, "submit_download", None)):
            self._download_reserved_targets.update(path for _, path in resolved)
        self._submit_resolved_download_items(resolved, run_in_background=run_in_background)

    def _submit_resolved_download_items(
        self,
        valid: list[tuple[WopanItem, Path]],
        *,
        run_in_background: bool,
    ) -> None:
        submit = getattr(self._file_browser, "submit_download", None)
        if not callable(submit):
            # Keep test doubles and older backends on the original worker boundary.
            with self.transfer_interface.batch_updates():
                for item, path in valid:
                    task_id = self._create_download_record(item, path)
                    if run_in_background:
                        self._start_download_task(item, path, task_id)
                    else:
                        try:
                            self._download_with_callbacks(item, path, task_id)
                        except FileBrowserLoginRequiredError as exc:
                            self._mark_transfer_failed("download", task_id, str(exc))
                            self._show_login_required_error(str(exc))
                        except FileBrowserError as exc:
                            self._on_download_failed(str(exc), task_id=task_id)
                        else:
                            self._on_download_succeeded(item.name, str(path), task_id)
            return

        def submit_all() -> list[tuple[WopanItem, Path, str | None, str]]:
            results: list[tuple[WopanItem, Path, str | None, str]] = []
            for item, path in valid:
                try:
                    task_id = submit(item, path)
                except FileBrowserError as exc:
                    results.append((item, path, None, str(exc)))
                else:
                    results.append((item, path, task_id, ""))
            return results

        thread = QThread(self)
        worker = BrowserOperationWorker(submit_all)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_download_submissions_succeeded)
        worker.failed.connect(self._on_download_submissions_failed)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._clear_download_submission)
        self._download_submit_threads.add(thread)
        self._download_submit_workers[thread] = worker
        self._download_submit_paths[thread] = {path for _, path in valid}
        self._download_submit_thread = thread
        self._download_submit_worker = worker
        self._set_status("正在加入下载队列...")
        thread.start()

    def _on_download_submissions_succeeded(self, result: object) -> None:
        if self._closing:
            return
        submissions = cast(list[tuple[WopanItem, Path, str | None, str]], result)
        succeeded = 0
        failed = 0
        # One render for the whole submission batch (record adds plus any
        # replayed scheduler events each render the full table otherwise).
        with self.transfer_interface.batch_updates():
            for item, path, task_id, error in submissions:
                if task_id is None:
                    failed += 1
                    self._create_download_record(item, path, status="失败", error=error)
                    if error == "登录已过期，请重新登录":
                        self._show_login_required_error(error)
                    continue
                succeeded += 1
                self._removed_download_task_ids.discard(task_id)
                self._create_download_record(item, path, task_id=task_id)
                event = self._pending_download_events.pop(task_id, None)
                if event is not None:
                    self._on_download_event(event)
        self._set_status(f"已添加 {succeeded} 个下载任务，失败 {failed} 个")
        self.update_operation_controls()

    def _on_download_submissions_failed(self, message: str) -> None:
        if self._closing:
            return
        self._set_status(f"下载失败：{message}")
        InfoBar.error(title="下载失败", content=message, parent=self)

    def _clear_download_submission(self) -> None:
        self._delete_finished_thread()
        thread = self.sender()
        if isinstance(thread, QThread):
            self._download_submit_threads.discard(thread)
            self._download_submit_workers.pop(thread, None)
            self._download_reserved_targets.difference_update(
                self._download_submit_paths.pop(thread, set())
            )
            if self._download_submit_thread is not thread:
                return
        self._download_submit_thread = None
        self._download_submit_worker = None

    def _resolve_download_targets(
        self,
        items: list[tuple[WopanItem, Path]],
        existing_names: dict[Path, set[str]],
        *,
        automatic: bool = False,
    ) -> list[tuple[WopanItem, Path]] | None:
        """Resolve scanned local targets without doing filesystem work on the GUI thread."""
        targets: list[tuple[WopanItem, Path]] = []
        occupied = {parent: names.copy() for parent, names in existing_names.items()}
        for record in self.transfer_interface.download_records:
            path = record.target_path
            if record.status in ACTIVE_DOWNLOAD_STATUSES and path is not None:
                if path.parent in occupied:
                    occupied[path.parent].add(path.name)
        for path in self._download_reserved_targets:
            if path.parent in occupied:
                occupied[path.parent].add(path.name)
        if automatic:
            used_names = occupied
            for item, path in items:
                names = used_names[path.parent]
                copy_name = _next_available_file_name(path.name, names)
                targets.append((item, path.with_name(copy_name)))
                names.add(copy_name)
            return targets

        seen_names = {parent: names.copy() for parent, names in occupied.items()}
        conflicts: list[Path] = []
        for _item, path in items:
            names = seen_names[path.parent]
            if path.name in names:
                conflicts.append(path)
            names.add(path.name)
        if not conflicts:
            return items

        dialog = DownloadConflictDialog(tuple(conflicts), self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if self._closing or not accepted:
            self._set_status("已取消下载")
            return None
        resolution = dialog.resolution()
        if resolution is None:
            self._set_status("已取消下载")
            return None

        used_names = occupied
        for item, path in items:
            names = used_names[path.parent]
            if path.name not in names:
                targets.append((item, path))
                names.add(path.name)
                continue
            if resolution == "skip":
                continue
            copy_name = _next_available_file_name(path.name, names)
            targets.append((item, path.with_name(copy_name)))
            names.add(copy_name)
        return targets

    def _receive_download_event(self, event: DownloadTaskEvent) -> None:
        self._download_event_signal.emit(event)

    def _on_download_event(self, event: object) -> None:
        # 归属：调度器事件携带执行代次由 T05（产生/切换调度身份）与 T06
        # （在事件通路传递并拒绝旧代次）负责。T02 只做终态防御：已终态的行
        # 忽略任何非终态事件，重复终态也只生效一次。
        if self._closing or not isinstance(event, DownloadTaskEvent):
            return
        if event.task_id in self._removed_download_task_ids:
            return
        account_id = self._task_account("download", event.task_id)
        record = self.transfer_interface._find_account_record(
            "download", event.task_id, account_id
        )
        if record is None:
            self._pending_download_events[event.task_id] = event
            return

        terminal = event.status in _TERMINAL_TRANSFER_STATUSES
        if terminal:
            # 终态后再无状态转换可补：丢弃同任务的滞留事件，防泄漏。
            self._pending_download_events.pop(event.task_id, None)
        if record.is_terminal and not terminal:
            return
        status = event.status if terminal or event.status != record.status else None
        total_bytes = (
            event.total_bytes
            if event.total_bytes is not None and event.total_bytes != record.total_bytes
            else None
        )
        max_connections = (
            event.max_connections if event.max_connections != record.max_connections else None
        )
        can_resume = event.status in {"已暂停", "失败"}
        can_resume_value = can_resume if can_resume != record.can_resume else None
        error = event.error if event.error != record.error else None
        applied = self.transfer_interface.update_record(
            "download",
            event.task_id,
            status=status,
            bytes_done=event.bytes_done,
            total_bytes=total_bytes,
            active_connections=event.active_connections,
            max_connections=max_connections,
            can_resume=can_resume_value,
            error=error,
            account_id=account_id,
        )
        if not applied:
            return
        if event.status == "已完成":
            self._set_status("下载完成")
        elif event.status == "失败":
            self._set_status(f"下载失败：{event.error}")

    def handle_upload_drop(self, paths: object) -> None:
        """Start a background summary scan for local paths dropped on the file list."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        if not isinstance(paths, tuple) or not all(isinstance(path, Path) for path in paths):
            return
        unique_paths = tuple(dict.fromkeys(paths))
        if not unique_paths:
            return
        parent_id = self.current_directory_id()
        if self._scan_thread is not None:
            self._upload_scan_pending.append((unique_paths, parent_id))
            self._set_status("已排队待扫描")
            return
        self._start_upload_scan(unique_paths, parent_id)

    def _start_upload_scan(self, paths: tuple[Path, ...], parent_id: str) -> None:
        self._upload_scan_parent_id = parent_id
        thread = QThread(self)
        worker = UploadScanWorker(paths)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_upload_scan_succeeded)
        worker.failed.connect(self._on_upload_scan_failed)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._clear_upload_scan)
        self._scan_thread = thread
        self._scan_worker = worker
        self._set_status("正在扫描待上传内容...")
        # 只记数量不记路径：本地路径不写入日志（隐私规则，测试钉住）。
        LOGGER.info("main_window.upload_scan.start top_count=%s", len(paths))
        thread.start()

    def _on_upload_scan_succeeded(self, result: object) -> None:
        if self._closing:
            return
        if not isinstance(result, UploadBatchSummary):
            self._on_upload_scan_failed("扫描结果无效")
            return
        LOGGER.info(
            "main_window.upload_scan.success top_count=%s file_count=%s folder_count=%s",
            len(result.top_paths),
            result.file_count,
            result.folder_count,
        )
        parent_id = self._upload_scan_parent_id
        if parent_id is None or self.current_directory_id() != parent_id:
            self._set_status("目录已变化，请重新提交上传任务")
            return
        self._submit_upload_paths(result.top_paths, parent_id=parent_id, summary=result)

    def _submit_upload_paths(
        self,
        paths: tuple[Path, ...],
        *,
        parent_id: str | None = None,
        summary: UploadBatchSummary | None = None,
    ) -> None:
        """Queue a background target-directory check before creating upload tasks."""
        if self._closing:
            return
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        unique_paths = tuple(dict.fromkeys(paths))
        if not unique_paths:
            return
        requested_parent_id = parent_id if parent_id is not None else self.current_directory_id()
        self._upload_conflict_pending.append((unique_paths, requested_parent_id, summary))
        self._start_next_upload_conflict_check()

    def _start_next_upload_conflict_check(self) -> None:
        if (
            self._closing
            or self._upload_conflict_thread is not None
            or self._upload_conflict_dialog_open
            or not self._upload_conflict_pending
        ):
            return
        request = self._upload_conflict_pending.pop(0)
        self._upload_conflict_current = request
        paths, parent_id, summary = request
        file_browser = self._file_browser
        if file_browser is None:
            self._upload_conflict_current = None
            return
        thread = QThread(self)
        worker = BrowserOperationWorker(
            lambda: self._run_upload_conflict_check(file_browser, parent_id, paths, summary)
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_upload_conflict_check_succeeded)
        worker.failed.connect(self._on_upload_conflict_check_failed)
        worker.login_required.connect(self._on_upload_conflict_check_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_upload_conflict_check)
        self._upload_conflict_thread = thread
        self._upload_conflict_worker = worker
        self._set_status("正在检查上传名称...")
        LOGGER.info("main_window.upload_conflict_check.start top_count=%s", len(paths))
        thread.start()

    def _run_upload_conflict_check(
        self,
        file_browser: FileBrowserBackend,
        parent_id: str,
        paths: tuple[Path, ...],
        summary: UploadBatchSummary | None,
    ) -> tuple[list[WopanItem], MergeUploadEstimate | None]:
        """List the target directory and, when a summary dialog is coming,
        estimate what a merge resolution would add (one cloud walk)."""

        def estimate_merge(conflicts: tuple[Path, ...]) -> MergeUploadEstimate | None:
            estimate = getattr(file_browser, "estimate_merge_uploads", None)
            if not callable(estimate) or not conflicts:
                return None
            conflict_names = {path.name for path in conflicts}
            to_upload = 0
            skipped = 0
            for path in paths:
                if path.name in conflict_names:
                    if path.is_dir():
                        result = estimate(parent_id, path, path.name)
                        to_upload += result.files_to_upload
                        skipped += result.files_skipped
                    else:
                        # 合并模式下同名顶层文件跳过（与 resolve 线程一致）
                        skipped += 1
                elif path.is_dir():
                    to_upload += len(scan_folder_tree(path).files)
                else:
                    to_upload += 1
            return MergeUploadEstimate(files_to_upload=to_upload, files_skipped=skipped)

        items = file_browser.list_directory(parent_id)
        merge_estimate: MergeUploadEstimate | None = None
        if summary is not None:
            existing_names = {item.name for item in items}
            conflicts = find_upload_conflicts(paths, existing_names)
            if conflicts:
                try:
                    merge_estimate = estimate_merge(conflicts)
                except FileBrowserLoginRequiredError:
                    raise
                except (FileBrowserError, OSError, ValueError):
                    # 估算只是展示增强：失败降级为静态提示，不阻塞对话框。
                    # OSError/ValueError 来自本地目录扫描（权限/网络盘失效）。
                    LOGGER.info("main_window.upload_conflict_check.estimate_failed")
                    merge_estimate = None
        return (items, merge_estimate)

    def _on_upload_conflict_check_succeeded(self, result: object) -> None:
        if self._closing:
            return
        request = self._upload_conflict_current
        if (
            request is None
            or not isinstance(result, tuple)
            or len(result) != 2
            or not isinstance(result[0], list)
        ):
            self._on_upload_conflict_check_failed("上传目录检查结果无效")
            return
        cloud_items, merge_estimate = result
        if not isinstance(merge_estimate, (MergeUploadEstimate, type(None))):
            self._on_upload_conflict_check_failed("上传目录检查结果无效")
            return
        if not all(isinstance(item, WopanItem) for item in cloud_items):
            self._on_upload_conflict_check_failed("上传目录检查结果无效")
            return
        paths, parent_id, summary = request
        if self.current_directory_id() != parent_id:
            self._set_status("目录已变化，请重新提交上传任务")
            return
        existing_names = {item.name for item in cloud_items}
        LOGGER.info(
            "main_window.upload_conflict_check.success top_count=%s cloud_count=%s",
            len(paths),
            len(cloud_items),
        )
        self._upload_conflict_dialog_open = True
        try:
            resolution: UploadConflictResolution | None = None
            if summary is not None:
                conflicts = find_upload_conflicts(paths, existing_names)
                dialog = UploadSummaryDialog(
                    summary,
                    self.breadcrumb_names()[-1],
                    self,
                    conflicts=conflicts,
                    merge_estimate=merge_estimate,
                )
                accepted = dialog.exec() == QDialog.DialogCode.Accepted
                if self._closing:
                    return
                if not accepted:
                    self._set_status("已取消上传")
                    return
                resolution = dialog.resolution()
            self._resolve_upload_paths(
                paths,
                existing_names,
                parent_id=parent_id,
                resolution=resolution,
            )
        finally:
            self._upload_conflict_dialog_open = False
            self._start_next_upload_conflict_check()

    def _on_upload_conflict_check_failed(self, message: str) -> None:
        if self._closing:
            return
        LOGGER.warning("main_window.upload_conflict_check.failed error_length=%s", len(message))
        self._set_status(f"检查上传名称失败：{message}")
        InfoBar.error(title="检查上传名称失败", content=message, parent=self)

    def _on_upload_conflict_check_login_required(self, message: str) -> None:
        if self._closing:
            return
        self._show_login_required_error(message)

    def _clear_upload_conflict_check(self) -> None:
        self._delete_finished_thread()
        self._upload_conflict_thread = None
        self._upload_conflict_worker = None
        self._upload_conflict_current = None
        self._start_next_upload_conflict_check()

    def _resolve_upload_paths(
        self,
        paths: tuple[Path, ...],
        existing_names: set[str],
        *,
        parent_id: str,
        resolution: UploadConflictResolution | None = None,
    ) -> None:
        conflicts = find_upload_conflicts(paths, existing_names)
        if resolution is None:
            resolution = "copy"
            if conflicts:
                dialog = UploadConflictDialog(conflicts, self)
                dialog.exec()
                if self._closing:
                    return
                selected_resolution = dialog.resolution()
                if selected_resolution is None:
                    self._set_status("已取消上传")
                    return
                resolution = selected_resolution
        if self._closing:
            return
        if self.current_directory_id() != parent_id:
            self._set_status("目录已变化，请重新提交上传任务")
            return
        targets = resolve_upload_targets(paths, existing_names, resolution)
        skipped_count = len(paths) - len(targets)
        if resolution == "merge":
            self._set_status("合并上传：同名文件夹续传，已存在的同名文件将跳过")
        elif skipped_count:
            self._set_status(f"已跳过 {skipped_count} 个冲突项目，已添加 {len(targets)} 个上传任务")
        else:
            self._set_status(f"已添加 {len(targets)} 个上传任务")
        # 登记+提交分块推进：单条 submit 在本机约 0.6 ms，但 1000 条挤在
        # 一个 GUI 轮次里就是 600+ ms 的冻结（基准 enqueue-1000 的心跳）。
        # 每块最多 24 个目标，块间让出事件循环；顺序与逐条执行一致。
        self._enqueue_upload_targets(
            targets,
            parent_id=parent_id,
            existing_names=existing_names,
            resolution=resolution,
              single_status=len(targets) == 1,
        )

    def _enqueue_upload_targets(
        self,
        targets: tuple[UploadTarget, ...],
        *,
        parent_id: str,
        existing_names: set[str],
        resolution: UploadConflictResolution,
        single_status: bool,
    ) -> None:
        """Register/submit one chunk per event-loop turn (≤ ENQUEUE_CHUNK_SIZE)."""
        self._enqueue_remaining = list(targets)
        self._enqueue_parent_id = parent_id
        self._enqueue_existing_names = existing_names
        self._enqueue_resolution = resolution
        self._enqueue_single_status = single_status
        self._enqueue_first_chunk = True
        self._begin_upload_enqueue_batch()
        self._run_enqueue_chunk()

    def _run_enqueue_chunk(self) -> None:
        """Process the next chunk of the pending enqueue (GUI thread)."""
        remaining = self._enqueue_remaining
        parent_id = self._enqueue_parent_id
        resolution = self._enqueue_resolution
        if remaining is None or parent_id is None or resolution is None:
            self._abort_upload_enqueue()
            return
        if self._closing:
            LOGGER.info(
                "main_window.upload.enqueue.aborted reason=closing remaining=%s",
                len(remaining),
            )
            self._abort_upload_enqueue()
            return
        if self.current_directory_id() != parent_id:
            LOGGER.info(
                "main_window.upload.enqueue.aborted reason=directory_changed remaining=%s",
                len(remaining),
            )
            self._set_status("目录已变化，请重新提交上传任务")
            self._abort_upload_enqueue()
            return
        chunk = remaining[: self.ENQUEUE_CHUNK_SIZE]
        del remaining[: self.ENQUEUE_CHUNK_SIZE]
        # 每块一次渲染：块内 add + 引擎同步事件合并，块间让出事件循环。
        self._enqueue_chunk_active = True
        try:
            for target in chunk:
                self._enqueue_one_target(target, parent_id, resolution)
        finally:
            self._enqueue_chunk_active = False
        self._enqueue_first_chunk = False
        if remaining:
            self._ensure_enqueue_chunk_timer().start(0)
            return
        self._abort_upload_enqueue()
        self._flush_upload_refresh_if_batch_closed()

    def _enqueue_one_target(
        self,
        target: UploadTarget,
        parent_id: str,
        resolution: UploadConflictResolution,
    ) -> None:
        if target.local_path.is_dir():
            self.upload_folder_to_current_directory(
                target.local_path,
                root_name=(
                    target.upload_name if target.upload_name is not None else target.local_path.name
                ),
                _parent_id=parent_id,
                _conflict_checked=True,
                merge=resolution == "merge",
            )
            return
        existing_names = self._enqueue_existing_names or set()
        if resolution == "merge" and (
            target.local_path.name in existing_names
            or server_file_name(target.local_path.name) in existing_names
        ):
            # 合并模式：同名顶层文件已存在，跳过（不创建任务）。
            # 名字按服务端存储形态匹配，长名文件上传后被截断存储。
            return
        self.upload_file_to_current_directory(
            target.local_path,
            upload_name=(
                target.upload_name if target.upload_name is not None else target.local_path.name
            ),
            _parent_id=parent_id,
            _conflict_checked=True,
            _show_enqueue_status=self._enqueue_single_status and self._enqueue_first_chunk,
        )

    def _on_upload_scan_failed(self, message: str) -> None:
        if self._closing:
            return
        LOGGER.warning("main_window.upload_scan.failed error_length=%s", len(message))
        self._set_status(f"扫描上传内容失败：{message}")
        InfoBar.error(title="扫描上传内容失败", content=message, parent=self)

    def _clear_upload_scan(self) -> None:
        self._delete_finished_thread()
        self._scan_thread = None
        self._scan_worker = None
        self._upload_scan_parent_id = None
        if self._upload_scan_pending:
            paths, parent_id = self._upload_scan_pending.pop(0)
            self._start_upload_scan(paths, parent_id)

    def upload_file_to_current_directory(
        self,
        local_path: Path,
        *,
        upload_name: str | None = None,
        _conflict_checked: bool = False,
        _parent_id: str | None = None,
        _show_enqueue_status: bool = True,
    ) -> None:
        """Upload one local file to the current directory."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        if not local_path.name:
            self._set_status("上传文件不能为空")
            InfoBar.warning(title="上传", content="上传文件不能为空", parent=self)
            return
        if upload_name is None and not _conflict_checked:
            self._submit_upload_paths((local_path,))
            return

        parent_id = _parent_id if _parent_id is not None else self.current_directory_id()
        LOGGER.info(
            "main_window.upload.start parent_id=%s file_name_length=%s",
            parent_id,
            len(local_path.name),
        )
        task_id = self._create_upload_record(
            local_path,
            name=upload_name if upload_name is not None else local_path.name,
            parent_id=parent_id,
            upload_name=upload_name,
            retryable=True,
        )
        if _show_enqueue_status:
            display_name = upload_name if upload_name is not None else local_path.name
            self._set_status(f"已添加「{display_name}」上传任务")
        self._submit_upload_task(
            parent_id,
            local_path,
            task_id,
            upload_name=upload_name,
        )

    def upload_folder_to_current_directory(
        self,
        local_root: Path,
        *,
        root_name: str | None = None,
        _conflict_checked: bool = False,
        _parent_id: str | None = None,
        _record_id: str | None = None,
        merge: bool = False,
    ) -> None:
        """Upload one local folder tree to the current directory (two phases)."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        if not local_root.name:
            self._set_status("上传文件夹不能为空")
            InfoBar.warning(title="上传", content="上传文件夹不能为空", parent=self)
            return
        if root_name is None and not _conflict_checked:
            self._submit_upload_paths((local_root,))
            return
        if self._folder_prepare_thread is not None or self._folder_upload_record_id is not None:
            # 文件夹批次不进传输列表：目录创建属于准备阶段（API 直建），
            # 列表里只有原子文件任务。record_id 仅作内部批次令牌。
            self._folder_prepare_pending.append(
                PendingFolderUpload(
                    local_path=local_root,
                    parent_id=(
                        _parent_id if _parent_id is not None else self.current_directory_id()
                    ),
                    root_name=root_name,
                    record_id=self._next_transfer_task_id("folder"),
                    merge=merge,
                )
            )
            self._set_status(f"「{local_root.name}」已加入上传队列")
            self._update_folder_prepare_cancel_visibility()
            return

        parent_id = _parent_id if _parent_id is not None else self.current_directory_id()
        LOGGER.info(
            "main_window.folder_upload.prepare.start parent_id=%s root_name_length=%s merge=%s",
            parent_id,
            len(local_root.name),
            merge,
        )
        # 同上：批次令牌不建行，准备阶段在状态栏提示（传统网盘的做法——
        # 目录创建成功后文件才进列表，失败则一个文件任务都不加）。
        record_id = _record_id if _record_id is not None else self._next_transfer_task_id("folder")
        self._folder_upload_record_id = record_id
        file_browser = self._file_browser
        thread = QThread(self)
        prepare_cancel = threading.Event()
        if root_name is None:

            def operation() -> FolderUploadJob:
                return file_browser.prepare_folder_upload(
                    parent_id,
                    local_root,
                    cancel_requested=prepare_cancel.is_set,
                    merge=merge,
                )
        else:
            resolved_root_name = root_name

            def operation() -> FolderUploadJob:
                return file_browser.prepare_folder_upload(
                    parent_id,
                    local_root,
                    root_name=resolved_root_name,
                    cancel_requested=prepare_cancel.is_set,
                    merge=merge,
                )

        worker = BrowserOperationWorker(operation)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_folder_upload_prepared)
        worker.failed.connect(self._on_folder_upload_prepare_failed)
        worker.login_required.connect(self._on_folder_upload_prepare_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_folder_prepare)

        self._folder_prepare_thread = thread
        self._folder_prepare_worker = worker
        self._folder_prepare_cancel = prepare_cancel
        self._folder_upload_record_id = record_id
        self._folder_upload_target_dir_id = parent_id
        self._set_status(f"正在创建目录「{local_root.name}」...")
        thread.start()
        self._update_folder_prepare_cancel_visibility()

    def _on_folder_upload_prepared(self, result: object) -> None:
        if self._closing:
            return
        if self._folder_upload_record_id in self._upload_removal_requested:
            self._finish_folder_upload()
            return
        job = cast(FolderUploadJob, result)
        LOGGER.info(
            "main_window.folder_upload.prepare.success root_item_id=%s file_count=%s",
            job.root_item_id,
            len(job.files),
        )
        child_ids: set[str] = set()
        pending_submissions: list[tuple[str, Path, str]] = []
        # 登记与提交同处一个批次：引擎在 submit() 内同步发布「等待中/
        # 上传中」，N 个子任务的逐条状态事件必须合并成一次渲染。
        with self.transfer_interface.batch_updates():
            for planned in job.files:
                task_id = self._create_upload_record(
                    planned.local_path,
                    name=planned.name,
                    size=planned.size,
                    parent_id=planned.target_dir_id,
                    upload_name=planned.name,
                    retryable=True,
                )
                child_ids.add(task_id)
                pending_submissions.append((planned.target_dir_id, planned.local_path, task_id))
            self._folder_upload_child_ids = child_ids
            self._folder_children_registered = True
            # 引擎事件可能在提交调用内就送达（内联执行/极快上传）：登记期间
            # 不判定批次收尾，等全部子任务提交后再统一判定一次。
            self._folder_batch_registering = True
            self._folder_login_stopped = False
            try:
                for target_dir_id, local_path, task_id in pending_submissions:
                    if self._folder_login_stopped:
                        self._mark_transfer_failed(
                            "upload", task_id, "登录已过期，请重新登录"
                        )
                        continue
                    # 统一管线：文件夹子任务进入与单文件上传相同的引擎 FIFO，
                    # 并发数同样由 max_concurrent_uploads 控制。
                    self._submit_upload_task(
                        target_dir_id,
                        local_path,
                        task_id,
                        upload_name=local_path.name,
                    )
            finally:
                self._folder_batch_registering = False
        if child_ids:
            self._set_status(f"已添加 {len(child_ids)} 个上传任务")
            self._maybe_finish_folder_upload()
        else:
            # 合并重传全部命中（云端已存在同名同大小）：不建任何行。
            self._set_status("没有需要上传的文件")
            self._finish_folder_upload()

    def _on_folder_upload_prepare_failed(self, message: str) -> None:
        if self._closing:
            return
        if self._folder_upload_record_id in self._upload_removal_requested:
            self._finish_folder_upload()
            return
        LOGGER.warning("main_window.folder_upload.prepare.failed error_length=%s", len(message))
        # 目录创建失败：一个文件任务都不会添加（传统网盘语义），只报错。
        self._set_status(f"上传文件夹失败：{message}")
        InfoBar.error(title="上传文件夹失败", content=message, parent=self)

    def _on_folder_upload_prepare_login_required(self, message: str) -> None:
        if self._closing:
            return
        if self._folder_upload_record_id in self._upload_removal_requested:
            self._finish_folder_upload()
            return
        self._show_login_required_error(message)

    def _clear_folder_prepare(self) -> None:
        self._delete_finished_thread()
        self._folder_prepare_thread = None
        self._folder_prepare_worker = None
        self._folder_prepare_cancel = None
        if self._folder_upload_record_id is not None and not self._folder_children_registered:
            # prepare 失败/取消：批次没有登记子任务，复位标记让下一个
            # 排队的文件夹批次可以开始（成功路径已登记，含空集）。
            self._folder_upload_record_id = None
            self._folder_upload_target_dir_id = None
        # prepare 线程存活期间子任务可能已全部完成（同步线程/快速上传）：
        # 这里补一次收尾判定。
        self._maybe_finish_folder_upload()
        self._start_next_pending_folder()
        self._update_folder_prepare_cancel_visibility()

    def _start_next_pending_folder(self) -> None:
        if (
            self._closing
            or self._upload_delete_batch
            or self._folder_prepare_thread is not None
            or self._folder_upload_record_id is not None
            or not self._folder_prepare_pending
        ):
            return
        pending = self._take_pending_folder()
        self.upload_folder_to_current_directory(
            pending.local_path,
            root_name=pending.root_name,
            _conflict_checked=True,
            _parent_id=pending.parent_id,
            _record_id=pending.record_id,
            merge=pending.merge,
        )

    def _take_pending_folder(self) -> PendingFolderUpload:
        return self._folder_prepare_pending.pop(0)

    def _maybe_finish_folder_upload(self) -> None:
        """Finish the folder batch once every child left the unified pipeline."""
        if self._closing:
            # 关闭途中不收尾批次：closeEvent 已清空 worker/pending/paused
            # 注册表，此刻的门永远「全空」，会把还在暂停中的批次误判为
            # 完成——根行写成误导性汇总、且在销毁途中再起刷新线程
            # （QThread destroyed while running 的来源）。批次随进程消亡。
            return
        if self._folder_upload_record_id is None or not self._folder_children_registered:
            # prepare 未完成（子任务未登记，含空集）时不能据此收尾批次。
            return
        if self._folder_batch_registering:
            # 子任务仍在逐个提交：此刻的空闲不代表批次结束。
            return
        self._finish_folder_upload()

    def _folder_batch_outcomes(self, child_ids: set[str]) -> dict[str, int] | None:
        """Aggregate the batch from engine snapshots; None while any child runs.

        Counting from snapshots (not from per-event window counters) makes the
        result independent of event delivery order: a terminal event for one
        child can never finalize the batch before its siblings are known.
        """
        if not child_ids:
            return {"success": 0, "failure": 0, "cancel": 0}
        outcomes = {"success": 0, "failure": 0, "cancel": 0}
        seen: set[str] = set()
        for snapshot in self._upload_engine_records():
            if snapshot.task_id not in child_ids:
                continue
            seen.add(snapshot.task_id)
            if snapshot.status == "已完成":
                outcomes["success"] += 1
            elif snapshot.status == "失败":
                outcomes["failure"] += 1
            elif snapshot.status == "已取消":
                outcomes["cancel"] += 1
            else:
                return None
        if seen != child_ids:
            # A child left the engine (removed/cancelled) without a snapshot.
            outcomes["cancel"] += len(child_ids - seen)
        return outcomes

    def _finish_folder_upload(self) -> None:
        if self._closing:
            # 与 _maybe_finish_folder_upload 同因：关闭途中不收尾、不写汇总、
            # 不起收尾刷新线程。
            return
        target_dir_id = self._folder_upload_target_dir_id
        root_id = self._folder_upload_record_id
        outcomes = self._folder_batch_outcomes(self._folder_upload_child_ids)
        if outcomes is None:
            return
        success_count = outcomes["success"]
        failure_count = outcomes["failure"]
        cancel_count = outcomes["cancel"]
        self._folder_upload_child_ids.clear()
        self._folder_children_registered = False
        self._folder_upload_target_dir_id = None
        self._folder_upload_record_id = None
        # The batch is final: files (or partial uploads, for cancels) may have
        # landed in the target directory, so its cached listing is stale (B24).
        self._invalidate_directories([target_dir_id])
        if root_id in self._upload_removal_requested:
            self._upload_removal_requested.discard(root_id)
            if target_dir_id is not None and self.current_directory_id() == target_dir_id:
                self.refresh_current_directory()
            self._start_next_pending_folder()
            return
        LOGGER.info(
            "main_window.folder_upload.finished success=%s failed=%s",
            success_count,
            failure_count,
        )
        content = f"成功 {success_count} 个，失败 {failure_count} 个"
        if cancel_count:
            content += f"，取消 {cancel_count} 个"
        if success_count or failure_count or cancel_count:
            # 全零批次（合并重传全部命中）不弹汇总，状态栏已提示。
            if failure_count == 0:
                InfoBar.info(title="上传完成", content=content, parent=self)
            else:
                InfoBar.warning(title="上传完成", content=content, parent=self)
            self._set_status(f"文件夹上传完成：{content}")
        if target_dir_id is not None and self.current_directory_id() == target_dir_id:
            self.refresh_current_directory()
        self._start_next_pending_folder()
        self._update_folder_prepare_cancel_visibility()

    def prompt_create_folder(self) -> None:
        """Prompt for a folder name and create it."""
        dialog = NameInputDialog(
            title="新建文件夹",
            hint="请输入文件夹名称",
            default_text="新建文件夹",
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.create_folder_with_name(dialog.name_text())
        dialog.deleteLater()

    def prompt_rename_item(self, row: int) -> None:
        """Prompt for a new name and rename a row."""
        item = self._item_at_row(row)
        if item is None:
            return
        dialog = NameInputDialog(
            title="重命名",
            hint="请输入新的名称",
            default_text=item.name,
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.rename_displayed_item(row, dialog.name_text())
        dialog.deleteLater()

    def prompt_delete_item(self, row: int) -> None:
        """Confirm and delete a row, batching the full selection when included."""
        rows = self.selected_rows()
        if row not in rows:
            rows = [row]
        self.prompt_delete_items(rows)

    def prompt_delete_items(self, rows: Sequence[int]) -> None:
        """Confirm and delete one or more displayed rows."""
        items = self._items_at_rows(rows)
        if not items:
            return
        summary = _format_items_summary([item.name for item in items])
        message = MessageBox(
            "确认删除",
            f"确定要删除{summary}吗？删除后将移入回收站，可在回收站中恢复。",
            self,
        )
        accepted = message.exec()
        message.deleteLater()
        if accepted:
            self.delete_displayed_items(rows)

    def prompt_move_item(self, row: int) -> None:
        """Prompt for a target directory and move a row (or the full selection)."""
        self._prompt_transfer_target(row, "move")

    def prompt_copy_item(self, row: int) -> None:
        """Prompt for a target directory and copy a row (or the full selection)."""
        self._prompt_transfer_target(row, "copy")

    def _prompt_transfer_target(self, row: int, mode: TransferMode) -> None:
        """Open the browsing target dialog for a move/copy batch."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        rows = self.selected_rows()
        if row not in rows:
            rows = [row]
        items = self._items_at_rows(rows)
        if not items:
            return

        selected_ids = frozenset(item.item_id for item in items)
        # Readable root label: the breadcrumb root name is "/", which the
        # dialog's " / ".join path bar would render as "/ / 子目录".
        dialog = TargetFolderDialog(
            mode,
            TargetEntry(item_id=self._breadcrumb[0].item_id, name="根目录"),
            [],
            excluded_ids=selected_ids,
            parent=self,
        )
        dialog.directory_requested.connect(self._on_target_directory_requested)
        dialog.create_folder_requested.connect(self._on_target_create_folder_requested)
        self._target_dialog = dialog
        dialog.start_browse()
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        target = dialog.current_target() if accepted else None
        dialog.deleteLater()
        self._target_dialog = None
        if target is None:
            return
        self._check_transfer_conflicts(tuple(items), target.item_id, mode)

    def _on_target_directory_requested(self, parent_id: str) -> None:
        """Fetch one directory level for the open target dialog."""
        if self._target_dialog is None or self._target_load_thread is not None:
            LOGGER.debug("main_window.target_load.skipped")
            return
        file_browser = self._file_browser
        if file_browser is None:
            return
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.list_directory(parent_id))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_target_directory_loaded)
        worker.failed.connect(self._on_target_directory_load_failed)
        worker.login_required.connect(self._on_target_directory_load_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_target_directory_load)
        self._target_load_thread = thread
        self._target_load_worker = worker
        thread.start()

    def _on_target_directory_loaded(self, result: object) -> None:
        if self._closing:
            return
        dialog = self._target_dialog
        if dialog is None or not isinstance(result, list):
            return
        entries = [
            TargetEntry(item_id=item.item_id, name=item.name)
            for item in result
            if isinstance(item, WopanItem) and item.kind is WopanItemKind.FOLDER
        ]
        dialog.show_entries(entries)

    def _on_target_directory_load_failed(self, message: str) -> None:
        if self._closing:
            return
        if self._target_dialog is not None:
            self._target_dialog.show_load_error(message)

    def _on_target_directory_load_login_required(self, message: str) -> None:
        if self._target_dialog is not None:
            self._target_dialog.reject()
        self._show_login_required_error(message)

    def _clear_target_directory_load(self) -> None:
        self._delete_finished_thread()
        self._target_load_thread = None
        self._target_load_worker = None

    def _on_target_create_folder_requested(self, parent_id: str, name: str) -> None:
        """Create a folder for the open target dialog on a worker thread."""
        dialog = self._target_dialog
        if dialog is None:
            return
        if self._target_create_thread is not None:
            LOGGER.debug("main_window.target_create.skipped_busy")
            dialog.show_create_error("已有创建任务进行中，请稍候")
            return
        file_browser = self._file_browser
        if file_browser is None:
            dialog.show_create_error("请先登录")
            return
        dialog.begin_create()
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.create_folder(parent_id, name))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_target_create_succeeded)
        worker.failed.connect(self._on_target_create_failed)
        worker.login_required.connect(self._on_target_create_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_target_create)
        self._target_create_thread = thread
        self._target_create_worker = worker
        LOGGER.info(
            "main_window.target_create.start parent_id=%s name_length=%s", parent_id, len(name)
        )
        thread.start()

    def _on_target_create_succeeded(self, result: object) -> None:
        if self._closing:
            return
        dialog = self._target_dialog
        if dialog is None or not isinstance(result, WopanItem):
            return
        LOGGER.info("main_window.target_create.success item_id=%s", result.item_id)
        dialog.show_created_entry(TargetEntry(item_id=result.item_id, name=result.name))

    def _on_target_create_failed(self, message: str) -> None:
        if self._closing:
            return
        if self._target_dialog is not None:
            self._target_dialog.show_create_error(message)

    def _on_target_create_login_required(self, message: str) -> None:
        if self._target_dialog is not None:
            self._target_dialog.reject()
        self._show_login_required_error(message)

    def _clear_target_create(self) -> None:
        self._delete_finished_thread()
        self._target_create_thread = None
        self._target_create_worker = None

    def _check_transfer_conflicts(
        self, items: tuple[WopanItem, ...], target_id: str, mode: TransferMode
    ) -> None:
        """List the target directory once, then resolve or execute the batch."""
        if self._transfer_check_thread is not None:
            LOGGER.debug("main_window.transfer_check.skipped_busy")
            return
        file_browser = self._file_browser
        if file_browser is None:
            self._set_status("请先登录")
            return
        self._transfer_pending = (items, target_id, mode)
        self._set_status("正在检查目标文件夹…")
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: file_browser.list_directory(target_id))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_transfer_check_succeeded)
        worker.failed.connect(self._on_transfer_check_failed)
        worker.login_required.connect(self._on_transfer_check_login_required)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_transfer_check)
        self._transfer_check_thread = thread
        self._transfer_check_worker = worker
        LOGGER.info("main_window.transfer_check.start count=%s mode=%s", len(items), mode)
        thread.start()

    def _on_transfer_check_succeeded(self, result: object) -> None:
        if self._closing:
            return
        request = self._transfer_pending
        self._transfer_pending = None
        if request is None or not isinstance(result, list):
            self._on_transfer_check_failed("目标文件夹检查结果无效")
            return
        if not all(isinstance(item, WopanItem) for item in result):
            self._on_transfer_check_failed("目标文件夹检查结果无效")
            return
        items, target_id, mode = request
        verb = mode_label(mode)
        plan = plan_transfer_batch(items, result)
        LOGGER.info(
            "main_window.transfer_check.success transferable=%s conflicts=%s noops=%s",
            len(plan.transfer_items),
            len(plan.conflict_names),
            len(plan.noop_ids),
        )
        if plan.conflict_names:
            dialog = TransferConflictDialog(plan.conflict_names, mode, parent=self)
            dialog.exec()
            resolution = dialog.resolution()
            dialog.deleteLater()
            if resolution != "skip":
                self._set_status(f"已取消{verb}")
                return
        if not plan.transfer_items:
            self._set_status(f"没有可{verb}的项目")
            InfoBar.info(title=verb, content="没有可执行的项目", parent=self)
            return
        self._execute_transfer(plan.transfer_items, target_id, mode)

    def _on_transfer_check_failed(self, message: str) -> None:
        if self._closing:
            return
        LOGGER.warning("main_window.transfer_check.failed error_length=%s", len(message))
        self._set_status(f"检查目标文件夹失败：{message}")
        InfoBar.error(title="检查目标文件夹失败", content=message, parent=self)

    def _on_transfer_check_login_required(self, message: str) -> None:
        self._show_login_required_error(message)

    def _clear_transfer_check(self) -> None:
        self._delete_finished_thread()
        self._transfer_check_thread = None
        self._transfer_check_worker = None
        self._transfer_pending = None

    def _execute_transfer(
        self, items: tuple[WopanItem, ...], target_id: str, mode: TransferMode
    ) -> None:
        if mode == "move":
            self._start_move_batch(items, target_id)
        else:
            self._start_copy_batch(items, target_id)

    def prompt_download_item(self, row: int) -> None:
        """Prompt for one save path or a directory for the selected files."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        rows = self.selected_download_rows()
        if row not in rows:
            rows = [row]
        items = self._items_at_rows(rows)
        if not items:
            self._set_status("请先登录")
            return
        files = [
            (index, item)
            for index, item in zip(rows, items, strict=True)
            if item.kind is WopanItemKind.FILE and item.download_id
        ]
        if not files:
            self._set_status("只能下载文件")
            InfoBar.warning(title="下载", content="只能下载文件", parent=self)
            return
        if len(files) == 1 and self._settings.ask_download_location:
            index, item = files[0]
            path_text, _selected_filter = QFileDialog.getSaveFileName(self, "保存文件", item.name)
            if path_text:
                self.download_displayed_item(index, Path(path_text))
            return
        if self._settings.ask_download_location:
            folder_text = QFileDialog.getExistingDirectory(self, "选择下载目录")
            if not folder_text:
                return
            folder = Path(folder_text)
        else:
            folder = self._settings.default_download_path
        paths = [(item, folder / _safe_local_file_name(item.name)) for _, item in files]
        self._submit_download_items(paths, automatic=not self._settings.ask_download_location)

    def _resolve_automatic_download_path(self, remote_name: str) -> Path | None:
        folder = self._settings.default_download_path
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            LOGGER.warning("main_window.download.default_path_unavailable error=%s", exc)
            self._set_status(f"下载目录不可用：{exc}")
            InfoBar.error(title="下载目录不可用", content=str(exc), parent=self)
            return None
        if not folder.is_dir():
            self._set_status("下载目录不可用")
            InfoBar.error(title="下载目录不可用", content=str(folder), parent=self)
            return None
        file_name = _safe_local_file_name(remote_name)
        used_names = {path.name for path in folder.iterdir()}
        if self._download_item is not None:
            used_names.add(self._download_item.name)
        return folder / _next_available_file_name(file_name, used_names)

    def prompt_upload_file(self) -> None:
        """Prompt for one local file and upload it to the current directory."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return

        path_text, _selected_filter = QFileDialog.getOpenFileName(
            self,
            "上传文件",
        )
        if not path_text:
            return
        self._submit_upload_paths((Path(path_text),))

    def prompt_upload_folder(self) -> None:
        """Prompt for one local folder and upload it to the current directory."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return

        path_text = QFileDialog.getExistingDirectory(
            self,
            "上传文件夹",
        )
        if not path_text:
            return
        self._submit_upload_paths((Path(path_text),))

    def enter_displayed_folder(self, row: int) -> None:
        """Enter a displayed folder row."""
        item = self._item_at_row(row)
        if item is None or item.kind is not WopanItemKind.FOLDER:
            return
        self._breadcrumb.append(BreadcrumbEntry(item_id=item.item_id, name=item.name))
        self.refresh_current_directory()

    def open_breadcrumb_index(self, index: int) -> None:
        """Open a breadcrumb entry by index."""
        if index < 0 or index >= len(self._breadcrumb):
            return
        self._breadcrumb = self._breadcrumb[: index + 1]
        self.refresh_current_directory()

    def open_file_context_menu(self, position: QPoint) -> None:
        """Open file context menu for the file table."""
        table = self.file_interface.file_table
        row = table.rowAt(position.y())
        item = self._item_at_row(row)
        menu = QMenu(self)
        if item is None:
            # B24：显式刷新入口一律强制拉取（与顶栏刷新按钮一致），不能吃缓存。
            menu.addAction("刷新", lambda: self.refresh_current_directory(force=True))
            menu.addAction("新建文件夹", self.prompt_create_folder)
            menu.addAction("上传文件", self.prompt_upload_file)
            menu.addAction("上传文件夹", self.prompt_upload_folder)
        else:
            if item.kind is WopanItemKind.FOLDER:
                menu.addAction("打开", lambda: self.enter_displayed_folder(row))
            else:
                download_action = QAction("下载", self)
                download_action.triggered.connect(lambda: self.prompt_download_item(row))
                menu.addAction(download_action)
            menu.addAction("重命名", lambda: self.prompt_rename_item(row))
            menu.addAction("移动", lambda: self.prompt_move_item(row))
            menu.addAction("复制", lambda: self.prompt_copy_item(row))
            menu.addAction("删除", lambda: self.prompt_delete_item(row))
        viewport = table.viewport()
        if viewport is None:  # pragma: no cover - docs/testing-exemptions.md
            return
        menu.exec(viewport.mapToGlobal(position))

    def current_directory_id(self) -> str:
        """Return the current directory id."""
        return self._breadcrumb[-1].item_id

    def breadcrumb_names(self) -> tuple[str, ...]:
        """Return current breadcrumb names for orchestration and tests."""
        return tuple(entry.name for entry in self._breadcrumb)

    def displayed_items(self) -> tuple[WopanItem, ...]:
        """Return the current displayed file items."""
        return tuple(self._items)

    def selected_rows(self) -> list[int]:
        """Return currently selected file rows in display order."""
        selection_model = self.file_interface.file_table.selectionModel()
        if selection_model is None:  # pragma: no cover - docs/testing-exemptions.md
            return []
        return sorted(index.row() for index in selection_model.selectedRows())

    def selected_download_rows(self) -> list[int]:
        """Return selected file rows that have a downloadable identifier."""
        # One visible snapshot per call: _item_at_row refilters and re-sorts
        # the whole listing, so a per-row call made select-all O(n^2 log n)
        # (10k rows measured 16 s). Never cache across events — sort/filter
        # changes must take effect immediately.
        visible = self._visible_items()
        return [
            row
            for row in self.selected_rows()
            if 0 <= row < len(visible)
            and visible[row].kind is WopanItemKind.FILE
            and visible[row].download_id
        ]

    def selected_download_row(self) -> int | None:
        """Return the single selected file row if it can be downloaded."""
        rows = self.selected_download_rows()
        return rows[0] if len(rows) == 1 else None

    def update_operation_controls(self) -> None:
        """Update selection-sensitive operation controls."""
        can_download = self._file_browser is not None and bool(self.selected_download_rows())
        self.file_interface.download_button.setEnabled(can_download)
        can_delete = self._file_browser is not None and bool(self.selected_rows())
        self.file_interface.delete_button.setEnabled(can_delete)
        can_upload = self._file_browser is not None
        self.file_interface.upload_button_group.setEnabled(can_upload)
        self.file_interface.upload_file_action.setEnabled(can_upload)
        self.file_interface.upload_folder_action.setEnabled(can_upload)

    def status_message(self) -> str:
        """Return the current non-sensitive status message."""
        return self._status_message

    def _start_download_task(self, item: WopanItem, local_path: Path, task_id: str) -> None:
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        if self._download_thread is not None:
            self._set_status("已有下载任务正在进行")
            InfoBar.warning(title="下载", content="已有下载任务正在进行", parent=self)
            return

        thread = QThread(self)
        control = DownloadTaskControl()
        # Bind this worker to the row's current execution generation; a launch
        # after an explicit retry captures the fresh generation. Connections
        # stay direct bound methods so Qt keeps the GUI-thread affinity.
        record = self.transfer_interface._find_record("download", task_id)
        worker = DownloadWorker(
            self._file_browser,
            item,
            local_path,
            task_id,
            control,
            generation=record.generation if record is not None else None,
        )
        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.progress.connect(self._on_download_progress)
        worker.status_changed.connect(self._on_download_status_changed)
        worker.connections_changed.connect(self._on_download_connections_changed)
        worker.succeeded.connect(self._on_download_succeeded)
        worker.stopped.connect(self._on_download_stopped)
        worker.failed.connect(self._on_download_failed)
        worker.login_required.connect(self._on_download_login_required)
        worker.succeeded.connect(thread.quit)
        worker.stopped.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.login_required.connect(thread.quit)
        thread.finished.connect(self._clear_download_task)

        self._download_thread = thread
        self._download_worker = worker
        self._download_item = item
        self._download_task_id = task_id
        self._download_controls[task_id] = control
        self._download_items_by_task[task_id] = item
        self._touch_record("download", task_id, status="下载中")
        self._set_status(f"正在下载「{item.name}」...")
        self.update_operation_controls()
        thread.start()

    def _download_with_callbacks(self, item: WopanItem, local_path: Path, task_id: str) -> None:
        if self._file_browser is None:
            return

        def progress_callback(bytes_read: int, total_bytes: object) -> None:
            self._on_download_progress(bytes_read, total_bytes, task_id=task_id)

        self._file_browser.download_file(
            item,
            local_path,
            progress_callback,
            status_callback=lambda status: self._on_download_status_changed(
                status,
                task_id=task_id,
            ),
            connection_callback=lambda active, maximum: self._on_download_connections_changed(
                active,
                maximum,
                task_id=task_id,
            ),
            control=self._download_controls.setdefault(task_id, DownloadTaskControl()),
            task_id=task_id,
        )

    def _submit_upload_task(
        self,
        parent_id: str,
        local_path: Path,
        task_id: str,
        *,
        upload_name: str | None = None,
    ) -> None:
        """Submit one upload to the engine; the window only consumes events."""
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        submit = getattr(self._file_browser, "submit_upload", None)
        if not callable(submit):
            self._set_status("当前后端不支持排队上传")
            return
        self._track_enqueued_upload(task_id)
        try:
            submit(parent_id, local_path, upload_name, task_id=task_id)
        except FileBrowserLoginRequiredError as exc:
            self._on_upload_login_required(str(exc), task_id)
            return
        except (FileBrowserError, ValueError) as exc:
            # ValueError: the engine retired this id (a cancelled cleanup);
            # the row fails instead of silently staying 等待中.
            message = (
                str(exc)
                if isinstance(exc, FileBrowserError)
                else "上传任务已失效，请重新选择文件"
            )
            self._on_upload_failed(message, task_id)
            return
        self._upload_task_id = task_id
        self.update_operation_controls()

    def _sender_generation(self) -> int | None:
        """Launch generation of the worker whose signal is being dispatched."""
        sender = self.sender()
        return getattr(sender, "generation", None) if sender is not None else None

    def _on_download_progress(
        self,
        bytes_read: int,
        total_bytes: object,
        task_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        total = total_bytes if isinstance(total_bytes, int) and total_bytes > 0 else None
        generation = generation if generation is not None else self._sender_generation()
        record_id = task_id or self._download_task_id
        applied = self._apply_record_update(
            "download",
            record_id,
            bytes_done=bytes_read,
            total_bytes=total,
            generation=generation,
            account_id=self._task_account("download", record_id) if record_id else None,
        )
        if applied is False:
            return
        if total is None:
            self._set_status(f"正在下载：{_format_bytes(bytes_read)}")
            return
        self._set_status(f"正在下载：{_format_bytes(bytes_read)} / {_format_bytes(total)}")

    def _on_download_status_changed(
        self,
        status: str,
        task_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        generation = generation if generation is not None else self._sender_generation()
        record_id = task_id or self._download_task_id
        if record_id is None:
            return
        applied = self._apply_record_update(
            "download",
            record_id,
            status=status,
            can_resume=status == "已暂停",
            generation=generation,
            account_id=self._task_account("download", record_id),
        )
        if applied is not False and status in {"校验中", "合并中", "已暂停", "已取消"}:
            self._set_status(f"下载状态：{status}")

    def _on_download_connections_changed(
        self,
        active_connections: int,
        max_connections: int,
        task_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        generation = generation if generation is not None else self._sender_generation()
        record_id = task_id or self._download_task_id
        if record_id is None:
            return
        record = self.transfer_interface._find_record("download", record_id)
        # max_connections 未变化时传 None，保持 progress_only 合并管道生效
        # （与 _on_download_event 的去重一致）。
        unchanged_max = record is not None and record.max_connections == max_connections
        self.transfer_interface.update_record(
            "download",
            record_id,
            active_connections=active_connections,
            max_connections=None if unchanged_max else max_connections,
            generation=generation,
            account_id=self._task_account("download", record_id),
        )

    def _on_download_succeeded(
        self,
        item_name: str,
        local_path: str,
        task_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        path = Path(local_path)
        generation = generation if generation is not None else self._sender_generation()
        LOGGER.info(
            "main_window.download.success name_length=%s path_name_length=%s",
            len(item_name),
            len(path.name),
        )
        record_id = task_id or self._download_task_id
        record = (
            self.transfer_interface._find_account_record(
                "download", record_id, self._task_account("download", record_id)
            )
            if record_id is not None
            else None
        )
        total = record.total_bytes or record.size if record is not None else None
        applied = self._apply_record_update(
            "download",
            record_id,
            status="已完成",
            bytes_done=total or 0,
            total_bytes=total,
            generation=generation,
            account_id=self._task_account("download", record_id) if record_id else None,
        )
        if applied is False:
            return
        self._set_status(f"下载完成：{path.name}")
        InfoBar.success(title="下载完成", content=path.name, parent=self)

    def _on_download_failed(
        self,
        message: str,
        task_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        LOGGER.warning("main_window.download.failed error=%s", message)
        generation = generation if generation is not None else self._sender_generation()
        record_id = task_id or self._download_task_id
        if not self._mark_transfer_failed("download", record_id, message, generation=generation):
            return
        self._set_status(f"下载失败：{message}")
        InfoBar.error(title="下载失败", content=message, parent=self)

    def _on_download_stopped(
        self,
        status: str,
        task_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        generation = generation if generation is not None else self._sender_generation()
        record_id = task_id or self._download_task_id
        applied = self._apply_record_update(
            "download",
            record_id,
            status=status,
            active_connections=0,
            can_resume=status == "已暂停",
            generation=generation,
            account_id=self._task_account("download", record_id) if record_id else None,
        )
        if applied is not False:
            self._set_status(f"下载状态：{status}")

    def _on_download_login_required(
        self,
        message: str,
        task_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        generation = generation if generation is not None else self._sender_generation()
        self._mark_transfer_failed(
            "download", task_id or self._download_task_id, message, generation=generation
        )
        self._show_login_required_error(message)
    def _clear_download_task(self) -> None:
        self._delete_finished_thread()
        if self._download_task_id is not None:
            self._download_controls.pop(self._download_task_id, None)
        self._download_thread = None
        self._download_worker = None
        self._download_item = None
        self._download_task_id = None
        self.update_operation_controls()

    def _receive_upload_event(self, event: UploadTaskEvent) -> None:
        self._upload_event_signal.emit(event)

    def _on_upload_event(self, event: object) -> None:
        """Apply one engine event to its row; the window only consumes."""
        if self._closing or not isinstance(event, UploadTaskEvent):
            return
        if event.task_id in self._upload_removal_requested:
            if event.status in _TERMINAL_TRANSFER_STATUSES:
                account_id = self._task_account("upload", event.task_id)
                self._upload_removal_requested.discard(event.task_id)
                self.transfer_interface.remove_records(
                    "upload", {event.task_id}, account_id=account_id
                )
                self._maybe_finish_folder_upload()
            return
        record = self.transfer_interface._find_record("upload", event.task_id)
        if record is None:
            self._settle_tracked_upload(event.task_id)
            return
        terminal = event.status in _TERMINAL_TRANSFER_STATUSES
        if terminal:
            self._settle_tracked_upload(event.task_id)
        # Engine events are authoritative and emitted in order, so they carry
        # the row's current execution generation instead of a captured one.
        generation = record.generation
        if event.status == "已完成" and event.item is not None:
            self._on_upload_succeeded(event.item, event.task_id, generation)
            self._maybe_finish_folder_upload()
            return
        if event.status == "已取消":
            self._on_upload_cancelled(event.task_id, generation)
            return
        if event.status == "失败" and event.login_required:
            self._on_upload_login_required(event.error, event.task_id, generation)
            self._maybe_finish_folder_upload()
            return
        if event.status == "失败":
            self._on_upload_failed(event.error, event.task_id, generation)
            self._maybe_finish_folder_upload()
            return
        self._upload_task_accounts.setdefault(event.task_id, self._current_account_id())
        self.transfer_interface.update_record(
            "upload",
            event.task_id,
            status=event.status,
            bytes_done=event.bytes_done,
            total_bytes=event.total_bytes or None,
            can_resume=event.status == "已暂停",
            generation=generation,
            account_id=self._task_account("upload", event.task_id),
        )
        if event.status == "已暂停":
            self._set_status(f"上传状态：{event.status}")

    def _upload_engine_records(self) -> tuple[UploadTaskSnapshot, ...]:
        records = getattr(self._file_browser, "upload_records", None)
        if not callable(records):
            return ()
        return tuple(records())

    def _on_upload_progress(
        self,
        bytes_done: object,
        total_bytes: object,
        task_id: str,
        generation: int | None = None,
    ) -> None:
        if not isinstance(bytes_done, int) or not isinstance(total_bytes, int):
            return
        if task_id in self._upload_removal_requested:
            return
        self._upload_task_accounts.setdefault(task_id, self._current_account_id())
        self.transfer_interface.update_record(
            "upload",
            task_id,
            bytes_done=bytes_done,
            total_bytes=total_bytes,
            generation=generation,
            account_id=self._task_account("upload", task_id),
        )

    def _schedule_upload_refresh_after_terminal(self) -> None:
        """A terminal upload (non-success) may still have changed the page."""
        if not self._pending_upload_visibility:
            return
        self._schedule_upload_refresh()

    def _on_upload_cancelled(self, task_id: str, generation: int | None = None) -> None:
        folder_child = task_id in self._folder_upload_child_ids
        record = self.transfer_interface._find_record("upload", task_id)
        parent_id = record.upload_parent_id if record is not None else None
        self._apply_record_update(
            "upload",
            task_id,
            status="已取消",
            generation=generation,
            account_id=self._task_account("upload", task_id),
        )
        if task_id in self._upload_removal_requested:
            self._upload_removal_requested.discard(task_id)
            self.transfer_interface.remove_records(
                "upload", {task_id}, account_id=self._task_account("upload", task_id)
            )
        if not self._closing and not folder_child:
            # A cancelled upload may have landed partially on the server; the
            # refresh below must see fresh data (B24).
            self._invalidate_directories([parent_id])
            self.refresh_current_directory()
        self._maybe_finish_folder_upload()

    def _on_upload_succeeded(
        self, item: object, task_id: str | None = None, generation: int | None = None
    ) -> None:
        if task_id in self._upload_removal_requested:
            self._on_upload_cancelled(task_id, generation)
            return
        if not isinstance(item, WopanItem):
            LOGGER.warning("main_window.upload.invalid_success_payload")
            self._on_upload_failed("上传结果无效", task_id=task_id, generation=generation)
            return
        LOGGER.info(
            "main_window.upload.success item_id=%s name_length=%s",
            item.item_id,
            len(item.name),
        )
        record_id = task_id or self._upload_task_id
        total = item.size if item.size is not None else None
        applied = self._apply_record_update(
            "upload",
            record_id,
            status="已完成",
            bytes_done=total or 0,
            total_bytes=total,
            generation=generation,
            account_id=self._task_account("upload", record_id) if record_id else None,
        )
        if applied is False:
            return
        if (
            record_id is not None
            and self._folder_upload_record_id is not None
            and record_id in self._folder_upload_child_ids
        ):
            # Batch counts come from engine snapshots at finish time.
            self._update_folder_prepare_cancel_visibility()
            return
        self._invalidate_directories([item.parent_id])
        # 批量上传时每次成功都刷新文件页会在千文件场景产生几十次全表重建
        # （单次约 0.2–0.5 s）。改为置脏 + 250 ms 节流；本次入队的所有上传
        # 都结束时立即刷新一次。可见性提示按每个成功项在刷新后判定。
        self._pending_upload_visibility.append(item)
        self._last_upload_item = item
        self._schedule_upload_refresh()

    def _ensure_upload_refresh_timer(self) -> QTimer:
        if self._upload_refresh_timer is None:
            self._upload_refresh_timer = QTimer(self)
            self._upload_refresh_timer.setSingleShot(True)
            self._upload_refresh_timer.timeout.connect(self._run_upload_refresh_now)
        return self._upload_refresh_timer

    def _schedule_upload_refresh(self) -> None:
        """Coalesce file-page refreshes after upload successes (T07).

        A refresh per success costs 0.2-0.5 s of file-table rebuild; with
        1 000 quick uploads that is tens of seconds of GUI work. Three
        triggers keep the page correct without per-success refreshes:

        1. batch drained (no non-terminal engine snapshot and no queued
           enqueue chunks) -> flush immediately;
        2. no success for one quiet window -> the debounce timer fires; this
           also covers the last success of a batch that never fully drains
           (e.g. a queued/paused task keeps the snapshot busy);
        3. a refresh is already in flight -> mark pending and run once more
           after it lands (see ``_on_directory_response``).
        """
        if not self._uploads_still_running():
            self._run_upload_refresh_now()
            return
        timer = self._ensure_upload_refresh_timer()
        # Restart per success: fire only after one quiet window. Restarting is
        # what makes the *last* success of a long batch refresh even though
        # the batch is still open.
        timer.start(self.UPLOAD_REFRESH_DEBOUNCE_MS)

    def _flush_upload_refresh_if_batch_closed(self) -> None:
        """Flush the coalesced file refresh once the last upload settles."""
        if self._uploads_still_running():
            return
        self._run_upload_refresh_now()

    def _ensure_enqueue_chunk_timer(self) -> QTimer:
        if self._enqueue_chunk_timer is None:
            self._enqueue_chunk_timer = QTimer(self)
            self._enqueue_chunk_timer.setSingleShot(True)
            self._enqueue_chunk_timer.timeout.connect(self._run_enqueue_chunk)
        return self._enqueue_chunk_timer

    def _begin_upload_enqueue_batch(self) -> None:
        """Hold one render batch open across the chunked enqueue turns.

        Rendering per chunk rebuilds up to 100 hidden rows' action widgets on
        every turn (measured 200-300 ms); the batch renders once when the last
        chunk has been submitted.
        """
        if self._enqueue_batch_held:
            return
        self._enqueue_batch_held = True
        self.transfer_interface.begin_batch()

    def _end_upload_enqueue_batch(self) -> None:
        if not self._enqueue_batch_held:
            return
        self._enqueue_batch_held = False
        self.transfer_interface.end_batch()

    def _abort_upload_enqueue(self) -> None:
        """Stop a chunked enqueue left over from the previous session/close."""
        self._enqueue_remaining = None
        self._enqueue_parent_id = None
        self._enqueue_existing_names = None
        self._enqueue_resolution = None
        timer = self._enqueue_chunk_timer
        if timer is not None:
            timer.stop()
            timer.deleteLater()
            self._enqueue_chunk_timer = None
        self._end_upload_enqueue_batch()

    def _uploads_still_running(self) -> bool:
        """Whether the window-side upload batch still has work in flight.

        The engine snapshot alone cannot answer this: events reach the GUI
        asynchronously, and between enqueue chunks the engine may already
        report only completed tasks while more chunks are still waiting to be
        submitted. Both sources must be empty for the batch to count as done.
        """
        if self._enqueue_remaining or self._enqueue_chunk_active:
            return True
        if self._unsettled_upload_ids:
            return True
        return any(
            snapshot.status not in _TERMINAL_TRANSFER_STATUSES
            for snapshot in self._upload_engine_records()
        )

    def _track_enqueued_upload(self, task_id: str) -> None:
        """Remember one window-side upload so the batch end is observable.

        A row can be re-submitted (retry/resume) with the same id; the set
        keeps one entry per task, and only the terminal event settles it.
        """
        self._unsettled_upload_ids.add(task_id)

    def _settle_tracked_upload(self, task_id: str) -> None:
        """Drop one upload from the window-side batch (terminal event seen)."""
        if task_id not in self._unsettled_upload_ids:
            return
        self._unsettled_upload_ids.discard(task_id)
        self._flush_upload_refresh_if_batch_closed()

    def _run_upload_refresh_now(self) -> None:
        """Run the pending file-page refresh once and report each success."""
        if self._upload_refresh_timer is not None:
            self._upload_refresh_timer.stop()
        if self._closing or not self._pending_upload_visibility:
            self._pending_upload_visibility.clear()
            return
        if self.directory_busy():
            # A refresh is already in flight; run once more after it lands
            # (refresh_current_directory would overwrite the stored callback).
            self._upload_refresh_pending = True
            return
        self._upload_refresh_pending = False
        reported, self._pending_upload_visibility = self._pending_upload_visibility, []

        def report_all(items: list[WopanItem], still_current: bool) -> None:
            index = _VisibilityIndex.from_items(items)
            self._report_upload_visibility_sliced(reported, still_current, reported, index)

        self.refresh_current_directory(after=report_all)

    def _announce_batch_upload(self, reported: list[WopanItem]) -> None:
        """Toast a single upload; bulk batches report through the status bar.

        Each ``InfoBar.success`` is an animated styled QFrame; the first one
        in a process also pays the QSS load. One per file turned a
        1 000-file batch into thousands of animations (measured 1.4 s stall
        after refresh coalescing), and even one toast per bulk batch keeps a
        cold QSS load inside the enqueue window (measured 0.5 s). Single
        uploads — the interactive case — keep the original toast; bulk
        batches keep the exact per-file status text ("上传完成：<name>").
        """
        if len(reported) != 1:
            return
        InfoBar.success(title="上传完成", content=reported[0].name, parent=self)

    def _discard_pending_upload_reports(self, reason: str) -> None:
        """Drop coalesced success reports when the page cannot refresh.

        Failed or login-expired refreshes must not retry forever; the reports
        are logged once and discarded (the page shows the server listing).
        """
        if not self._pending_upload_visibility:
            return
        LOGGER.info(
            "main_window.upload.refresh.dropped reason=%s count=%s",
            reason,
            len(self._pending_upload_visibility),
        )
        self._pending_upload_visibility.clear()
        self._upload_refresh_pending = False
        if self._upload_refresh_timer is not None:
            self._upload_refresh_timer.stop()

    def _report_upload_visibility_sliced(
        self,
        remaining: list[WopanItem],
        still_current: bool,
        reported: list[WopanItem],
        index: _VisibilityIndex,
    ) -> None:
        """Report successes in bounded slices (each report touches the table).

        A 1 000-file batch used to run 1 000 checks and toasts in one GUI
        turn (measured 3.4 s); a slice keeps every turn inside the heartbeat
        budget while each entry still gets the original per-item semantics.
        """
        chunk = remaining[: self.UPLOAD_REPORT_CHUNK_SIZE]
        del remaining[: self.UPLOAD_REPORT_CHUNK_SIZE]
        for entry in chunk:
            self._report_upload_visibility(entry, still_current, index)
        if not remaining:
            self._announce_batch_upload(reported)
            return
        QTimer.singleShot(
            0,
            lambda: self._report_upload_visibility_sliced(
                remaining, still_current, reported, index
            ),
        )

    def _report_upload_visibility(
        self, item: WopanItem, still_current: bool, index: _VisibilityIndex
    ) -> None:
        # Navigation away (still_current False) counts as visible: the row
        # exists under the directory it was sent to.
        visible = not still_current or index.contains(item)
        if visible:
            self._set_status(f"上传完成：{item.name}")
            return
        self._set_status(f"已上传「{item.name}」，但刷新后未在当前目录看到，请稍后再刷新")

    def _on_upload_failed(
        self, message: str, task_id: str | None = None, generation: int | None = None
    ) -> None:
        if task_id in self._upload_removal_requested:
            self._on_upload_cancelled(task_id, generation)
            return
        LOGGER.warning("main_window.upload.failed error=%s", message)
        record_id = task_id or self._upload_task_id
        applied = (
            self._apply_record_update(
                "upload",
                record_id,
                status="失败",
                error=message,
                generation=generation,
                account_id=self._task_account("upload", record_id),
            )
            if record_id is not None
            else None
        )
        if applied is False:
            return
        self._set_status(f"上传失败：{message}")
        InfoBar.error(title="上传失败", content=message, parent=self)

    def _on_upload_login_required(
        self, message: str, task_id: str | None = None, generation: int | None = None
    ) -> None:
        if task_id in self._upload_removal_requested:
            self._on_upload_cancelled(task_id, generation)
            self._show_login_required_error(message)
            return
        failed_task_id = task_id or self._upload_task_id
        self._mark_transfer_failed("upload", failed_task_id, message, generation=generation)
        self._show_login_required_error(message)
        if failed_task_id not in self._folder_upload_child_ids:
            return
        self._folder_login_stopped = True
        child_ids = set(self._folder_upload_child_ids)
        self._folder_upload_record_id = None
        self._folder_upload_child_ids.clear()
        self._folder_children_registered = False
        LOGGER.info("main_window.folder_upload.login_stopped children=%s", len(child_ids))
        with self.transfer_interface.batch_updates():
            for child_id in child_ids:
                if child_id == failed_task_id:
                    continue
                child_record = self.transfer_interface._find_record("upload", child_id)
                if child_record is None or child_record.status in _TERMINAL_TRANSFER_STATUSES:
                    # 已完成/已取消的子任务保持终态，不改标失败。
                    continue
                if self._upload_engine_status(child_id) == "上传中":
                    # 活跃任务会各自以登录错误收尾，这里不重复标失败。
                    continue
                # 队列里的子任务不再执行：登录已失效，继续排队只会逐个失败。
                self._cancel_upload_registration(child_id)
                self._mark_transfer_failed("upload", child_id, "登录已过期，请重新登录")
        self._folder_upload_target_dir_id = None
        self._start_next_pending_folder()

    def _cancel_upload_registration(self, task_id: str) -> None:
        cancel_upload = getattr(self._file_browser, "cancel_upload", None)
        if callable(cancel_upload):
            try:
                cancel_upload(task_id)
            except KeyError:
                pass

    def _create_download_record(
        self,
        item: WopanItem,
        local_path: Path,
        *,
        task_id: str | None = None,
        status: str = "等待中",
        error: str = "",
    ) -> str:
        task_id = task_id or self._next_transfer_task_id("download")
        record = _TransferRecord(
            task_id=task_id,
            direction="download",
            name=item.name,
            size=item.size,
            target_path=local_path,
            status=status,
            error=error,
            account_id=self._current_account_id(),
        )
        self.transfer_interface.add_download_record(record)
        self._download_items_by_task[task_id] = item
        self._download_task_accounts[task_id] = record.account_id
        return task_id

    def _create_upload_record(
        self,
        local_path: Path,
        *,
        name: str | None = None,
        size: int | None = None,
        parent_id: str | None = None,
        upload_name: str | None = None,
        retryable: bool = False,
    ) -> str:
        task_id = self._next_transfer_task_id("upload")
        if size is None:
            size = (
                local_path.stat().st_size if local_path.exists() and local_path.is_file() else None
            )
        record = _TransferRecord(
            task_id=task_id,
            direction="upload",
            name=name if name is not None else local_path.name,
            size=size,
            target_path=local_path,
            upload_parent_id=parent_id,
            upload_name=upload_name,
            upload_retryable=retryable,
            account_id=self._current_account_id(),
        )
        self.transfer_interface.add_upload_record(record)
        self._upload_task_accounts[task_id] = record.account_id
        return task_id

    def _current_account_id(self) -> str:
        return self._auth_session.account_id if self._auth_session is not None else ""

    def _task_account(self, direction: str, task_id: str) -> str:
        """Owning account of a task; falls back to the current one for untracked ids."""
        accounts = (
            self._upload_task_accounts if direction == "upload" else self._download_task_accounts
        )
        return accounts.get(task_id, self._current_account_id())

    def _apply_record_update(
        self,
        direction: str,
        task_id: str | None,
        *,
        account_id: str | None = None,
        **changes: object,
    ) -> bool | None:
        """Update one row for a worker/orphan event.

        Returns True/False like :meth:`update_record`, or None when no row
        exists. Callers suppress their user-facing feedback only on an explicit
        False (an existing row refused the update); orphan events keep the
        legacy notification because there is no row that could be duplicated.
        """
        if task_id is None:
            return None
        record = (
            self.transfer_interface._find_account_record(direction, task_id, account_id)
            if account_id is not None
            else self.transfer_interface._find_record(direction, task_id)
        )
        if record is None:
            return None
        return self.transfer_interface.update_record(
            direction,
            task_id,
            account_id=account_id,
            **changes,  # type: ignore[arg-type]
        )

    def _touch_record(
        self,
        direction: str,
        task_id: str,
        *,
        generation: int | None = None,
        **changes: object,
    ) -> bool:
        """Apply a window-initiated command to the row of its own account.

        The window knows which row it is driving, so it stamps the row's
        current generation when the caller does not carry one. Returns whether
        the update was applied.
        """
        account_id = self._task_account(direction, task_id)
        record = self.transfer_interface._find_account_record(direction, task_id, account_id)
        effective_generation = (
            generation
            if generation is not None
            else (record.generation if record is not None else None)
        )
        return self.transfer_interface.update_record(
            direction,
            task_id,
            generation=effective_generation,
            account_id=account_id,
            **changes,  # type: ignore[arg-type]
        )

    def _next_transfer_task_id(self, direction: str) -> str:
        self._transfer_sequence += 1
        return f"{direction}-{self._transfer_sequence}"

    def _mark_transfer_failed(
        self,
        direction: str,
        task_id: str | None,
        message: str,
        *,
        generation: int | None = None,
    ) -> bool:
        if task_id is None:
            return False
        applied = self._apply_record_update(
            direction,
            task_id,
            status="失败",
            error=message,
            generation=generation,
            account_id=self._task_account(direction, task_id),
        )
        return applied is not False

    def _pause_selected_downloads(self, task_ids: object) -> None:
        if not isinstance(task_ids, set):
            return
        with self.transfer_interface.batch_updates():
            for task_id in sorted(task_ids):
                self._pause_download_task(task_id)

    def _resume_selected_downloads(self, task_ids: object) -> None:
        if not isinstance(task_ids, set):
            return
        with self.transfer_interface.batch_updates():
            for task_id in sorted(task_ids):
                self._resume_download_task(task_id)

    def _pause_selected_uploads(self, task_ids: object) -> None:
        if not isinstance(task_ids, set):
            return
        with self.transfer_interface.batch_updates():
            for task_id in sorted(task_ids):
                self._pause_upload_task(task_id)

    def _resume_selected_uploads(self, task_ids: object) -> None:
        if not isinstance(task_ids, set):
            return
        with self.transfer_interface.batch_updates():
            for task_id in sorted(task_ids):
                self._resume_upload_task(task_id)

    def _pause_upload_task(self, task_id: str) -> None:
        record = self.transfer_interface._find_record("upload", task_id)
        if record is None or not record.upload_retryable:
            return
        pause_upload = getattr(self._file_browser, "pause_upload", None)
        if not callable(pause_upload):
            return
        try:
            applied = pause_upload(task_id)
        except KeyError:
            applied = False
        if applied:
            self._touch_record("upload", task_id, status="已暂停", can_resume=True)

    def _resume_upload_task(self, task_id: str) -> None:
        record = self.transfer_interface._find_record("upload", task_id)
        if record is None or record.status != "已暂停":
            return
        if record.target_path is not None and record.target_path.is_dir():
            # 文件夹汇总行（重启后归一为已暂停）：无可续传内容。
            self._set_status("该行为文件夹汇总：请选择其中的子文件继续上传")
            return
        if record.target_path is None or not record.upload_parent_id:
            message = "缺少上传任务信息，请重新选择文件上传"
            self._set_status(f"继续上传失败：{message}")
            InfoBar.warning(title="继续上传", content=message, parent=self)
            return
        resume_upload = getattr(self._file_browser, "resume_upload", None)
        if not callable(resume_upload):
            return
        record.start_retry()
        if self._resume_engine_task(
            task_id,
            record.upload_parent_id,
            record.target_path,
            upload_name=record.upload_name,
        ):
            self._touch_record("upload", task_id, status="等待中", can_resume=False)
            return
        self._touch_record("upload", task_id, status="已暂停", can_resume=True)
        message = "缺少上传任务信息，请重新选择文件上传"
        self._set_status(f"继续上传失败：{message}")
        InfoBar.warning(title="继续上传", content=message, parent=self)

    def _resume_engine_task(
        self,
        task_id: str,
        parent_id: str,
        local_path: Path,
        *,
        upload_name: str | None,
    ) -> bool:
        """Resume a registered engine task or re-submit a recovered session id."""
        resume_upload = getattr(self._file_browser, "resume_upload", None)
        try:
            if callable(resume_upload) and resume_upload(task_id):
                return True
        except KeyError:
            pass
        submit = getattr(self._file_browser, "submit_upload", None)
        if not callable(submit):
            return False
        try:
            submit(parent_id, local_path, upload_name, task_id=task_id)
        except (KeyError, FileBrowserError, ValueError):
            # The engine retired this id (e.g. a cancelled cleanup); it cannot
            # be re-registered, so the retry reports failure to the caller.
            return False
        return True

    def _retry_selected_uploads(self, task_ids: object) -> None:
        """Retry selected failed uploads in their original targets."""
        if not isinstance(task_ids, set):
            return
        # Current-account scoped lookup: a same-id row of another account is a
        # different row and must never supply this retry's target or generation.
        with self.transfer_interface.batch_updates():
            for task_id in sorted(task_ids):
                record = self.transfer_interface._find_record("upload", task_id)
                if record is None or not record.upload_retryable or record.status != "失败":
                    continue
                self._retry_upload_task(record)

    def _retry_upload_task(self, record: _TransferRecord) -> None:
        if self._file_browser is None:
            self._set_status("请先登录")
            return
        if record.target_path is None or not record.upload_parent_id:
            message = "缺少上传任务信息，请重新选择文件上传"
            self._set_status(f"重试上传失败：{message}")
            InfoBar.warning(title="重试上传", content=message, parent=self)
            return
        record.start_retry()
        upload_name = record.upload_name if record.upload_name is not None else record.name
        if self._resume_engine_task(
            record.task_id,
            record.upload_parent_id,
            record.target_path,
            upload_name=upload_name,
        ):
            self._touch_record(
                "upload",
                record.task_id,
                status="等待中",
                bytes_done=0,
                can_resume=False,
                error="",
            )
            return
        message = "缺少上传任务信息，请重新选择文件上传"
        self._set_status(f"重试上传失败：{message}")
        InfoBar.warning(title="重试上传", content=message, parent=self)

    def _remove_transfer_records(self, direction: str, task_ids: object) -> None:
        if not isinstance(task_ids, set):
            return
        normalized_ids = {task_id for task_id in task_ids if isinstance(task_id, str)}
        # The table only shows the current account's rows, so a delete targets
        # that account; unset account keeps the legacy delete-by-id behaviour.
        removal_account = self.transfer_interface.current_account_id or None
        if direction == "download" and self._file_browser is not None:
            remove_record = getattr(self._file_browser, "remove_download_record", None)
            if callable(remove_record):
                for task_id in normalized_ids:
                    self._queue_download_operation(
                        "remove", task_id, partial(remove_record, task_id)
                    )
                return
        if direction == "upload":
            self._upload_delete_batch = True
            try:
                with self.transfer_interface.batch_updates():
                    for task_id in sorted(
                        normalized_ids,
                        key=lambda value: value == self._folder_upload_record_id,
                    ):
                        self._remove_upload_task(task_id)
            finally:
                self._upload_delete_batch = False
            self._maybe_finish_folder_upload()
            self._start_next_pending_folder()
            return
        for task_id in normalized_ids:
            self.transfer_interface.remove_records(
                direction, {task_id}, account_id=removal_account
            )
        for task_id in normalized_ids:
            self._download_items_by_task.pop(task_id, None)
            self._download_controls.pop(task_id, None)

    def _discard_upload_sessions_for_record(self, record: _TransferRecord) -> None:
        """删除上传行时丢弃其持久化会话，避免下次重启复活已删除的任务。

        会话 id 由 (parent, 本地路径, upload_name) 哈希派生，与本会话行的
        顺序 id（upload-N）不同；两个 id 都尝试丢弃，覆盖「失败行保留会话」
        与「恢复行即会话行」两种来源（已完成/已取消行的会话本就不存在，
        丢弃为无害空操作）。
        """
        discard_sessions = getattr(self._file_browser, "discard_upload_sessions", None)
        if not callable(discard_sessions):
            return
        task_ids = [record.task_id]
        if record.target_path is not None and record.upload_parent_id:
            task_ids.append(
                make_upload_task_id(record.upload_parent_id, record.target_path, record.upload_name)
            )
        discard_sessions(task_ids)

    def _remove_upload_task(self, task_id: str) -> None:
        record = self.transfer_interface._find_record("upload", task_id)
        if record is None or task_id in self._upload_removal_requested:
            return
        if record.status in _TERMINAL_TRANSFER_STATUSES:
            # 失败行按重试语义保留会话；用户删除行即放弃任务，须一并丢弃，
            # 否则 recover_uploads 每次重启都会为它重建一行（复活循环）。
            self._discard_upload_sessions_for_record(record)
            self._discard_upload_registration(task_id)
            self.transfer_interface.remove_records("upload", {task_id})
            return
        if task_id == self._folder_upload_record_id:
            self._cancel_folder_upload()
            return
        folder_pending = next(
            (item for item in self._folder_prepare_pending if item.record_id == task_id), None
        )
        if folder_pending is not None:
            self._folder_prepare_pending.remove(folder_pending)
        # 执行体（含暂停中占槽）必须协作取消并等其退出后才删行：该等待在
        # 后台串行执行，绝不阻塞 GUI 线程。服务层同时删除持久化会话，避免
        # 重启复活；无 remove_upload_task 的替身退化为直接丢弃登记。
        self._discard_upload_sessions_for_record(record)
        remove_upload = getattr(self._file_browser, "remove_upload_task", None)
        if not callable(remove_upload):
            self._discard_upload_registration(task_id)
            self.transfer_interface.remove_records("upload", {task_id})
            self._maybe_finish_folder_upload()
            return
        self._upload_removal_requested.add(task_id)

        def remove() -> str:
            try:
                removed = remove_upload(task_id)
            except KeyError:
                removed = True
            return "remove_upload" if removed is not False else "remove_upload_failed"

        self._queue_download_operation("upload-remove", task_id, remove)

    def _upload_engine_status(self, task_id: str) -> str | None:
        for snapshot in self._upload_engine_records():
            if snapshot.task_id == task_id:
                return snapshot.status
        return None

    def _discard_upload_registration(self, task_id: str) -> None:
        """Drop a non-executing engine registration so its id can be reused."""
        discard = getattr(self._file_browser, "discard_upload_task", None)
        if callable(discard):
            discard(task_id)

    def _request_cancel_folder_prepare(self) -> None:
        """目录准备/排队中的文件夹批次没有列表行，取消入口收在这里。

        一次点击取消当前准备中的批次并丢弃整个排队队列（排队批次不可见，
        无法逐个取消）；已创建的云端目录不回滚。
        """
        queued = len(self._folder_prepare_pending)
        self._folder_prepare_pending.clear()
        if self._folder_upload_record_id is not None:
            self._cancel_folder_upload()
        elif queued:
            self._set_status("已取消排队中的文件夹上传")
        self._update_folder_prepare_cancel_visibility()

    def _update_folder_prepare_cancel_visibility(self) -> None:
        button = getattr(self.transfer_interface, "cancel_folder_prepare_button", None)
        if button is None:
            return
        button.setVisible(
            self._folder_prepare_thread is not None or bool(self._folder_prepare_pending)
        )

    def _cancel_folder_upload(self) -> None:
        root_id = self._folder_upload_record_id
        if root_id is None:
            return
        self._upload_removal_requested.add(root_id)
        if self._folder_prepare_cancel is not None:
            self._folder_prepare_cancel.set()
        child_ids = set(self._folder_upload_child_ids)
        active_ids: set[str] = set()
        for child_id in child_ids:
            if self._upload_engine_status(child_id) == "上传中":
                cancel_upload = getattr(self._file_browser, "cancel_upload", None)
                if callable(cancel_upload):
                    try:
                        cancel_upload(child_id)
                    except KeyError:
                        pass
                # 活跃子任务协作取消：已取消事件到达时各自移除记录行，
                # 最后一个退出时 _maybe_finish_folder_upload 收尾批次。
                self._upload_removal_requested.add(child_id)
                active_ids.add(child_id)
        pending_ids = child_ids - active_ids
        if pending_ids:
            # 无执行中任务的子行（排队/暂停/失败）直接移除；失败子行同样按
            # 「放弃任务」丢弃其保留会话，避免重启复活。
            for child_id in pending_ids:
                child_record = self.transfer_interface._find_record("upload", child_id)
                if child_record is not None:
                    self._discard_upload_sessions_for_record(child_record)
                self._discard_upload_registration(child_id)
            self.transfer_interface.remove_records("upload", pending_ids)
        self._set_status("正在停止文件夹上传；已创建的云端内容不会自动删除")
        if self._folder_prepare_thread is None and not active_ids:
            self._finish_folder_upload()

    def _queue_download_operation(
        self, action: str, task_id: str, operation: Callable[[], object]
    ) -> None:
        self._download_operations.append((action, task_id, operation))
        if self._download_operation_thread is None:
            self._start_next_download_operation()

    def _start_next_download_operation(self) -> None:
        if self._closing or not self._download_operations:
            return
        action, task_id, operation = self._download_operations.pop(0)
        thread = QThread(self)
        worker = BrowserOperationWorker(lambda: (action, task_id, operation()))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_download_operation_succeeded)
        worker.failed.connect(self._on_download_operation_failed)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._clear_download_operation)
        self._download_operation_thread = thread
        self._download_operation_worker = worker
        thread.start()

    def _on_download_operation_succeeded(self, result: object) -> None:
        if self._closing:
            return
        action, task_id, outcome = cast(tuple[str, str, object], result)
        if action == "remove":
            self._removed_download_task_ids.add(task_id)
            self.transfer_interface.remove_records("download", {task_id})
            self._download_items_by_task.pop(task_id, None)
            self._download_controls.pop(task_id, None)
            self._pending_download_events.pop(task_id, None)
        elif action == "upload-remove":
            self._upload_removal_requested.discard(task_id)
            if outcome == "remove_upload_failed":
                # Worker did not exit in time: keep the row for its terminal
                # event instead of claiming a deletion that did not happen.
                self._set_status("正在停止上传；已发出的请求可能仍会在云端完成")
                return
            self.transfer_interface.remove_records("upload", {task_id})
            self._maybe_finish_folder_upload()
            self._start_next_pending_folder()

    def _on_download_operation_failed(self, message: str) -> None:
        if self._closing:
            return
        self._set_status(f"下载任务操作失败：{message}")
        InfoBar.error(title="下载任务操作失败", content=message, parent=self)

    def _clear_download_operation(self) -> None:
        self._delete_finished_thread()
        self._download_operation_thread = None
        self._download_operation_worker = None
        self._start_next_download_operation()

    def _pause_download_task(self, task_id: str) -> None:
        control = self._download_controls.get(task_id)
        if control is not None:
            control.request_pause()
            self._touch_record("download", task_id, status="已暂停", can_resume=True)
            return
        pause_download = getattr(self._file_browser, "pause_download", None)
        if callable(pause_download):
            self._queue_download_operation("pause", task_id, partial(pause_download, task_id))

    def _cancel_download_task(self, task_id: str) -> None:
        control = self._download_controls.get(task_id)
        if control is not None:
            control.request_cancel(cleanup=True)
            self._touch_record(
                "download", task_id, status="已取消", active_connections=0, can_resume=False
            )
            return
        cancel_download = getattr(self._file_browser, "cancel_download", None)
        if callable(cancel_download):
            self._queue_download_operation(
                "cancel", task_id, partial(cancel_download, task_id, cleanup=True)
            )

    def _resume_download_task(self, task_id: str) -> None:
        resume_download = getattr(self._file_browser, "resume_download", None)
        if callable(resume_download):
            self._queue_download_operation("resume", task_id, partial(resume_download, task_id))
            return
        record = self.transfer_interface._find_record("download", task_id)
        if record is None or record.target_path is None:
            return
        item = self._download_items_by_task.get(task_id) or self._find_displayed_item_for_download(
            record
        )
        if item is None:
            self._set_status("无法继续下载，请从文件列表重新创建任务")
            InfoBar.warning(
                title="继续下载",
                content="无法继续下载，请从文件列表重新创建任务",
                parent=self,
            )
            return
        # 先开新执行代次再写「等待中」：新代次从版本 0 起算，行状态与代次
        # 顺序一致，旧执行的任何更新都在代次检查处被拒。
        record.start_retry()
        self._touch_record("download", task_id, status="等待中")
        self._start_download_task(item, record.target_path, task_id)

    def _find_displayed_item_for_download(self, record: _TransferRecord) -> WopanItem | None:
        for item in self._items:
            if item.kind is WopanItemKind.FILE and item.name == record.name and item.download_id:
                return item
        return None

    def _recover_downloads(self) -> None:
        if (
            self._file_browser is None
            or self._download_recovery_done
            or self._download_recovery_thread is not None
        ):
            return
        recover = getattr(self._file_browser, "recover_downloads", None)
        if not callable(recover):
            self._load_persisted_download_records()
            return
        # 一次性守卫（与 _recover_uploads/_load_transfer_history 对等）：
        # 重新登录会再次触发 set_file_browser，二次恢复会把同一批持久化
        # 下载重新入队。
        self._download_recovery_done = True
        thread = QThread(self)
        worker = BrowserOperationWorker(recover)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_download_recovery_succeeded)
        worker.failed.connect(self._on_download_recovery_failed)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._clear_download_recovery)
        self._download_recovery_thread = thread
        self._download_recovery_worker = worker
        thread.start()

    def _on_download_recovery_succeeded(self, result: object) -> None:
        if not isinstance(result, tuple) or self._closing:
            return
        for persisted in result:
            self._add_persisted_download_record(persisted, render=False)
        if result:
            self.transfer_interface.flush_progress_render()
            self.transfer_interface._render_download_table()
            # 恢复建行前到达的调度器事件一直滞留在 pending：现在按行回放，
            # 补上恢复期间丢失的状态转换。
            for record in list(self.transfer_interface.download_records):
                event = self._pending_download_events.pop(record.task_id, None)
                if event is not None:
                    self._on_download_event(event)

    def _on_download_recovery_failed(self, message: str) -> None:
        LOGGER.warning("main_window.download.recovery.failed error=%s", message)
        self._set_status(f"恢复下载任务失败：{message}")
        # 调度器缺席时历史里的非终态下载行没有任何执行体（上传侧在历史
        # 加载时归一）；不归一会保留僵尸「下载中」，且暂停会触发调度器
        # KeyError 弹费解错误。统一标注为可恢复的暂停态。历史加载与本
        # 恢复是两个并发装载器：此处只归一已到达的行，随后到达的行由
        # _on_transfer_history_loaded 按本标志补归一（顺序无关）。
        self._download_recovery_failed = True
        with self.transfer_interface.batch_updates():
            for record in list(self.transfer_interface.download_records):
                if record.status not in _TERMINAL_TRANSFER_STATUSES:
                    self._touch_record(
                        "download",
                        record.task_id,
                        status="已暂停",
                        can_resume=True,
                        error=f"恢复下载任务失败：{message}",
                    )

    def _clear_download_recovery(self) -> None:
        self._delete_finished_thread()
        self._download_recovery_thread = None
        self._download_recovery_worker = None
        if not self._download_recovery_done and not self._closing:
            # 恢复线程飞行途中更换了 backend（重新登录）：守卫标志已被
            # set_file_browser 重置，此处补跑一次让新调度器认领持久化任务。
            self._recover_downloads()

    def _recover_uploads(self) -> None:
        if (
            self._file_browser is None
            or self._upload_recovery_done
            or self._upload_recovery_thread is not None
        ):
            return
        recover = getattr(self._file_browser, "recover_uploads", None)
        if not callable(recover):
            return
        # 一次性守卫（与 _load_transfer_history 对等）：重新登录会再次触发
        # set_file_browser，二次恢复会把失败会话改写并重复建行。
        self._upload_recovery_done = True
        thread = QThread(self)
        worker = BrowserOperationWorker(recover)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_upload_recovery_succeeded)
        worker.failed.connect(self._on_upload_recovery_failed)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._clear_upload_recovery)
        self._upload_recovery_thread = thread
        self._upload_recovery_worker = worker
        thread.start()

    def _on_upload_recovery_succeeded(self, result: object) -> None:
        if not isinstance(result, tuple) or self._closing:
            return
        auto_resume: list[str] = []
        # One render for the recovered batch, not one per restored record.
        with self.transfer_interface.batch_updates():
            for persisted in result:
                task_id = self._add_persisted_upload_record(persisted)
                if task_id is not None and getattr(persisted, "was_active", False):
                    auto_resume.append(task_id)
        for task_id in auto_resume:
            record = self.transfer_interface._find_record("upload", task_id)
            if record is None or record.status != "已暂停" or not record.upload_retryable:
                continue
            # 死前正在传输的会话自动续传（与下载侧恢复语义对齐）；死前已
            # 暂停/失败的会话保持手动继续。批处理避免逐行立即全表渲染。
            LOGGER.info("main_window.upload.recovery.auto_resume task_id=%s", task_id)
            with self.transfer_interface.batch_updates():
                self._resume_upload_task(task_id)

    def _on_upload_recovery_failed(self, message: str) -> None:
        LOGGER.warning("main_window.upload.recovery.failed error=%s", message)
        self._set_status(f"恢复上传任务失败：{message}")

    def _clear_upload_recovery(self) -> None:
        self._delete_finished_thread()
        self._upload_recovery_thread = None
        self._upload_recovery_worker = None

    def _find_upload_row_by_target(
        self,
        target_path: Path | None,
        upload_parent_id: str | None,
        upload_name: str | None,
    ) -> _TransferRecord | None:
        """Find a live non-terminal upload row for one (file, dir, name) target.

        Session-recovery rows and restored history rows describe the same
        upload with different task ids (hash vs sequence); matching by target
        lets the two restart loaders merge regardless of completion order.
        """
        for record in self.transfer_interface.upload_records:
            if (
                record.target_path == target_path
                and record.upload_parent_id == upload_parent_id
                and record.upload_name == upload_name
                and record.status not in _TERMINAL_TRANSFER_STATUSES
            ):
                return record
        return None

    def _add_persisted_upload_record(self, persisted: object) -> str | None:
        required = ("task_id", "name", "local_path", "target_parent_id", "status")
        if not all(hasattr(persisted, attribute) for attribute in required):
            return None
        persisted_record = cast(UploadTaskRecord, persisted)
        session_error = str(getattr(persisted_record, "error", "") or "")
        upload_name = getattr(persisted_record, "upload_name", None)
        account_id = self._current_account_id()
        existing = self._find_upload_row_by_target(
            persisted_record.local_path,
            persisted_record.target_parent_id,
            upload_name,
        )
        if existing is not None and existing.status != "已暂停":
            # 用户本会话正在上传/排队同一目标：该活动上传调用服务层时会按
            # 会话 task_id 自动复用持久化分片，恢复行成为冗余，不添加也
            # 不覆盖活动行（覆盖会把「上传中」误写成「已暂停」）。
            LOGGER.info(
                "main_window.upload.recovery.skipped_active_row task_id=%s",
                existing.task_id,
            )
            return None
        if existing is not None:
            # 会话行与已归一化的历史行指向同一文件：合并进现有行，保留其
            # 序列 task_id，避免同一文件出现两行。
            self._touch_record(
                "upload",
                existing.task_id,
                status=persisted_record.status,
                total_bytes=getattr(persisted_record, "file_size", None),
                can_resume=True,
                error=session_error,
            )
            return existing.task_id
        failed_row = self._find_failed_upload_row_by_target(
            persisted_record.local_path,
            persisted_record.target_parent_id,
            upload_name,
        )
        if failed_row is not None:
            # 失败历史行 + 残留会话（失败时会话保留）：折叠断点信息、保留
            # 失败状态与重试按钮，不新增第二行。
            self._touch_record(
                "upload",
                failed_row.task_id,
                error=_join_distinct_errors(failed_row.error, session_error),
            )
            return None
        record = _TransferRecord(
            task_id=persisted_record.task_id,
            direction="upload",
            name=persisted_record.name,
            size=getattr(persisted_record, "file_size", None),
            target_path=persisted_record.local_path,
            status=persisted_record.status,
            error=session_error,
            upload_parent_id=persisted_record.target_parent_id,
            upload_name=upload_name,
            upload_retryable=bool(getattr(persisted_record, "resumable", False)),
            account_id=account_id,
        )
        self.transfer_interface.add_upload_record(record)
        self._upload_task_accounts[record.task_id] = account_id
        return record.task_id

    def _find_failed_upload_row_by_target(
        self,
        target_path: Path | None,
        upload_parent_id: str | None,
        upload_name: str | None,
    ) -> _TransferRecord | None:
        for record in self.transfer_interface.upload_records:
            if (
                record.target_path == target_path
                and record.upload_parent_id == upload_parent_id
                and record.upload_name == upload_name
                and record.status == "失败"
            ):
                return record
        return None

    def _load_persisted_download_records(self) -> None:
        if self._file_browser is None:
            return
        download_records = getattr(self._file_browser, "download_records", None)
        if not callable(download_records):
            return
        persisted_records = download_records()
        for persisted in persisted_records:
            self._add_persisted_download_record(persisted, render=False)
        if persisted_records:
            self.transfer_interface.flush_progress_render()
            self.transfer_interface._render_download_table()

    def _add_persisted_download_record(self, persisted: object, *, render: bool = True) -> None:
        required = ("task_id", "name", "target_path", "status")
        if not all(hasattr(persisted, attribute) for attribute in required):
            return
        persisted_record = cast(DownloadTaskRecord, persisted)
        record = _TransferRecord(
            task_id=persisted_record.task_id,
            direction="download",
            name=persisted_record.name,
            size=persisted_record.total_bytes,
            target_path=persisted_record.target_path,
            status=persisted_record.status,
            bytes_done=persisted_record.bytes_done,
            total_bytes=persisted_record.total_bytes,
            active_connections=persisted_record.active_connections,
            max_connections=persisted_record.max_connections,
            can_resume=persisted_record.supports_resume,
            error=str(getattr(persisted, "error", "") or ""),
            account_id=self._current_account_id(),
        )
        self.transfer_interface.add_download_record(record, render=render)
        self._download_task_accounts[record.task_id] = record.account_id

    def _open_transfer_download_folder(self, folder: object) -> None:
        if not isinstance(folder, Path):
            folder = self._settings.default_download_path
        if not folder.exists():
            self._set_status(f"下载文件夹不存在：{folder}")
            InfoBar.error(title="打开失败", content=f"下载文件夹不存在：{folder}", parent=self)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _visible_items(self) -> tuple[WopanItem, ...]:
        """Render-order rows: the file page's type filter + column sort."""
        return self.file_interface.visible_items(self._items)

    def _item_at_row(self, row: int) -> WopanItem | None:
        visible = self._visible_items()
        if row < 0 or row >= len(visible):
            return None
        return visible[row]

    def _items_at_rows(self, rows: Sequence[int]) -> list[WopanItem]:
        """Resolve many display rows against one visible snapshot.

        Each _item_at_row call refilters/re-sorts the listing; resolving N
        selected rows one by one is O(n^2 log n) and froze select-all on a
        10k-row table.
        """
        visible = self._visible_items()
        return [visible[row] for row in rows if 0 <= row < len(visible)]

    def _show_login_required_error(self, message: str) -> None:
        self._set_status(message)
        self.login_required.emit(message)

    def _on_settings_changed(self, settings: object) -> None:
        if isinstance(settings, AppSettings):
            self._settings = settings
            update_settings = getattr(self._file_browser, "update_settings", None)
            if callable(update_settings):
                update_settings(settings)

    def _set_status(self, message: str) -> None:
        self._status_message = message
        if isinstance(self, QMainWindow):  # pragma: no cover - docs/testing-exemptions.md
            self.statusBar().showMessage(message)
        self.file_interface.status_label.setText(message)

    def _render_items(self) -> None:
        visible = self._visible_items()
        self.file_interface.set_operations_enabled(self._file_browser is not None)
        self.file_interface.render_state(visible, tuple(self._breadcrumb))
        self.update_operation_controls()
        if visible:
            path = " > ".join(self.breadcrumb_names())
            self._set_status(f"{len(visible)} 项 | 当前路径：{path}")
        elif self._items:
            # Non-empty directory with an empty view: the type filter matched
            # nothing — distinct from the genuine empty/loading/login states.
            self._set_status(NO_MATCH_TEXT)
        elif self._file_browser is None:
            self._set_status("请先登录")
        elif self._status_message == "正在加载...":
            self._set_status("当前文件夹为空")


class _VisibilityIndex:
    """O(1) membership test over the refreshed listing.

    A 1 000-file batch reported 1 000 successes; scanning the 1 002-row
    listing per success (1M comparisons) dominated the refresh callback.
    """

    __slots__ = ("_ids", "_fids", "_names")

    def __init__(
        self, ids: set[str], fids: set[str], names: set[str]
    ) -> None:
        self._ids = ids
        self._fids = fids
        self._names = names

    @classmethod
    def from_items(cls, items: list[WopanItem]) -> _VisibilityIndex:
        return cls(
            {item.item_id for item in items},
            {item.download_id for item in items if item.download_id is not None},
            {item.name for item in items},
        )

    def contains(self, item: WopanItem) -> bool:
        if item.item_id in self._ids:
            return True
        if item.download_id is not None and item.download_id in self._fids:
            return True
        return item.name in self._names


def _format_usage_value(usage: WopanCloudUsage) -> str:
    return f"{_format_bytes(usage.used_bytes)} / {_format_bytes(usage.total_bytes)}"


def _usage_percent(usage: WopanCloudUsage) -> int:
    return max(0, min(100, round(usage.used_bytes / usage.total_bytes * 100)))


def _mask_account_id(account_id: str) -> str:
    if len(account_id) == 11 and account_id.isdigit():
        return f"{account_id[:3]}****{account_id[7:]}"
    if len(account_id) <= 4:
        return account_id
    return f"{account_id[:2]}***{account_id[-2:]}"


def _next_available_name(requested_name: str, existing_names: set[str]) -> str:
    if requested_name not in existing_names:
        return requested_name
    suffix = 1
    while True:
        candidate = f"{requested_name} ({suffix})"
        if candidate not in existing_names:
            return candidate
        suffix += 1


def _safe_local_file_name(name: str) -> str:
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().strip(".")
    return safe_name or "download"


def _next_available_file_name(requested_name: str, existing_names: set[str]) -> str:
    if requested_name not in existing_names:
        return requested_name
    path = Path(requested_name)
    suffix = 1
    while True:
        candidate = f"{path.stem} ({suffix}){path.suffix}"
        if candidate not in existing_names:
            return candidate
        suffix += 1
