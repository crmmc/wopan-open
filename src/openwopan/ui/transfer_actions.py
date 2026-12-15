"""Transfer-center row actions and batch selection behavior.

Button enablement, delete/retry/pause/resume request assembly, and the per-row
action widget. Signals are emitted on the host; backend state stays untouched.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from PySide6.QtCore import QItemSelectionModel, SignalInstance
from PySide6.QtWidgets import QHBoxLayout, QWidget
from qfluentwidgets import BodyLabel, FluentIcon, InfoBar, MessageBox, TableWidget, ToolButton

from openwopan.tasks.transfer_record import TERMINAL_TRANSFER_STATUSES, TransferRecord
from openwopan.ui.transfer_records import (
    ACTIVE_DOWNLOAD_STATUSES,
    ACTIVE_UPLOAD_STATUSES,
)
from openwopan.ui.transfer_table import TRANSFER_ACTION_BUTTON_SIZE


class TransferActionsHost(Protocol):
    """The widget-shell members these behaviors drive."""

    upload_table: TableWidget
    download_table: TableWidget
    upload_batch_buttons: dict[str, Any]
    download_batch_buttons: dict[str, Any]
    remove_records_requested: SignalInstance
    pause_download_requested: SignalInstance
    resume_download_requested: SignalInstance
    cancel_download_requested: SignalInstance
    pause_uploads_requested: SignalInstance
    resume_uploads_requested: SignalInstance
    pause_downloads_requested: SignalInstance
    resume_downloads_requested: SignalInstance
    retry_upload_requested: SignalInstance

    def _filtered_upload_records(self) -> list[TransferRecord]: ...

    def _filtered_download_records(self) -> list[TransferRecord]: ...


_BATCH_RULES: dict[str, dict[str, Callable[[TransferRecord], bool]]] = {
    "upload": {
        "retry": lambda record: record.status == "失败" and record.upload_retryable,
        "pause": lambda record: record.upload_retryable
        and record.status in ACTIVE_UPLOAD_STATUSES,
        "resume": lambda record: record.upload_retryable and record.status == "已暂停",
    },
    "download": {
        "pause": lambda record: record.status in ACTIVE_DOWNLOAD_STATUSES,
        "resume": lambda record: record.can_resume
        and record.status in {"已暂停", "失败"},
        "delete": lambda record: record.status in TERMINAL_TRANSFER_STATUSES
        or record.status == "已暂停",
    },
}


class TransferActions:
    """Batch-selection and per-row action behavior for one transfer center."""

    def __init__(self, host: TransferActionsHost, parent: QWidget) -> None:
        self._host = host
        self._parent = parent

    # -- selection ---------------------------------------------------------

    @staticmethod
    def select_all(table: TableWidget) -> None:
        table.selectAll()

    @staticmethod
    def invert_selection(table: TableWidget, row_count: int) -> None:
        selection_model = table.selectionModel()
        if selection_model is None:  # pragma: no cover - docs/testing-exemptions.md
            return
        selected = {index.row() for index in selection_model.selectedRows()}
        table.blockSignals(True)
        table.clearSelection()
        for row in range(row_count):
            if row in selected:
                continue
            index = table.model().index(row, 0)
            selection_model.select(
                index,
                QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
            )
        table.blockSignals(False)
        table.itemSelectionChanged.emit()

    def update_batch_bar(
        self, direction: str, visible: list[TransferRecord] | None = None
    ) -> None:
        table = self._host.upload_table if direction == "upload" else self._host.download_table
        buttons = (
            self._host.upload_batch_buttons
            if direction == "upload"
            else self._host.download_batch_buttons
        )
        rows = {index.row() for index in table.selectionModel().selectedRows()}
        count_label = buttons["count"]
        if isinstance(count_label, BodyLabel):  # pragma: no cover - docs/testing-exemptions.md
            count_label.setText(f"已选 {len(rows)} 项")
        if visible is None:
            visible = self._visible(direction)
        for name, rule in _BATCH_RULES[direction].items():
            buttons[name].setEnabled(
                any(0 <= row < len(visible) and rule(visible[row]) for row in rows)
            )

    # -- batch requests ----------------------------------------------------

    def selected_task_ids(self, direction: str) -> set[str]:
        table = self._host.upload_table if direction == "upload" else self._host.download_table
        visible = self._visible(direction)
        return {
            visible[index.row()].task_id
            for index in table.selectionModel().selectedRows()
            if 0 <= index.row() < len(visible)
        }

    def request_delete_selected(self, direction: str) -> None:
        table = self._host.upload_table if direction == "upload" else self._host.download_table
        visible = self._visible(direction)
        rows = sorted({index.row() for index in table.selectionModel().selectedRows()})
        task_ids = {
            visible[row].task_id
            for row in rows
            if 0 <= row < len(visible)
            and (
                direction == "upload"
                or visible[row].status in TERMINAL_TRANSFER_STATUSES
                or visible[row].status == "已暂停"
            )
        }
        if not task_ids and rows:
            # 选中了不可删除的行（下载方向仅终态/已暂停可删）：明确提示，
            # 不做无声吞掉操作的静默返回。
            InfoBar.warning(
                title="删除下载任务",
                content="没有可删除的任务：仅已暂停/已完成/失败/已取消的下载可删除",
                parent=self._parent,
            )
            return
        if len(task_ids) > 5:
            # 批量删除确认：一次误操作不应静默清空整个传输列表。
            confirm = MessageBox(
                "确认删除",
                f"将删除 {len(task_ids)} 条传输记录，删除后无法恢复。确定继续吗？",
                self._parent,
            )
            if not confirm.exec():
                return
        self.request_delete_ids(direction, task_ids)

    def request_delete_ids(self, direction: str, task_ids: set[str]) -> None:
        if task_ids:
            self._host.remove_records_requested.emit(direction, task_ids)

    def request_retry_selected_uploads(self) -> None:
        visible = self._host._filtered_upload_records()
        rows = sorted(
            {index.row() for index in self._host.upload_table.selectionModel().selectedRows()}
        )
        task_ids = {
            visible[row].task_id
            for row in rows
            if 0 <= row < len(visible)
            and visible[row].status == "失败"
            and visible[row].upload_retryable
        }
        if task_ids:
            self._host.retry_upload_requested.emit(task_ids)

    def request_pause_selected(self, direction: str) -> None:
        if direction == "upload":
            signal = self._host.pause_uploads_requested
            rule = lambda record: record.upload_retryable and (  # noqa: E731
                record.status in ACTIVE_UPLOAD_STATUSES
            )
        else:
            signal = self._host.pause_downloads_requested
            rule = lambda record: record.status in ACTIVE_DOWNLOAD_STATUSES  # noqa: E731
        task_ids = self._selected_ids_matching(direction, rule)
        if task_ids:
            signal.emit(task_ids)

    def request_resume_selected(self, direction: str) -> None:
        if direction == "upload":
            signal = self._host.resume_uploads_requested
            rule = lambda record: record.upload_retryable and (  # noqa: E731
                record.status == "已暂停"
            )
        else:
            signal = self._host.resume_downloads_requested
            rule = lambda record: record.can_resume and (  # noqa: E731
                record.status in {"已暂停", "失败"}
            )
        task_ids = self._selected_ids_matching(direction, rule)
        if task_ids:
            signal.emit(task_ids)

    def _selected_ids_matching(
        self, direction: str, rule: Callable[[TransferRecord], bool]
    ) -> set[str]:
        selected = self.selected_task_ids(direction)
        return {
            record.task_id
            for record in self._visible(direction)
            if record.task_id in selected and rule(record)
        }

    # -- row widget --------------------------------------------------------

    def build_row_action_widget(
        self, record: TransferRecord, direction: str, parent: QWidget
    ) -> QWidget:
        widget = QWidget(parent)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.setSpacing(4)
        layout.addStretch(1)
        if direction == "download":
            self._add_download_buttons(layout, record, widget)
        else:
            self._add_upload_buttons(layout, record, widget)
        delete_button = self._button(FluentIcon.DELETE, "删除", widget)
        delete_button.setEnabled(
            direction == "upload"
            or record.status in TERMINAL_TRANSFER_STATUSES
            or record.status == "已暂停"
        )
        delete_button.clicked.connect(
            lambda _checked=False, task_id=record.task_id: self.request_delete_ids(
                direction, {task_id}
            )
        )
        layout.addWidget(delete_button)
        return widget

    def _add_download_buttons(
        self, layout: QHBoxLayout, record: TransferRecord, parent: QWidget
    ) -> None:
        pause = self._button(FluentIcon.PAUSE, "暂停", parent)
        pause.setEnabled(record.status in ACTIVE_DOWNLOAD_STATUSES)
        self._connect_action(pause, self._host.pause_download_requested, record.task_id)
        resume = self._button(FluentIcon.PLAY, "继续", parent)
        resume.setEnabled(record.can_resume and record.status in {"已暂停", "失败"})
        self._connect_action(resume, self._host.resume_download_requested, record.task_id)
        cancel = self._button(FluentIcon.CANCEL, "取消", parent)
        cancel.setEnabled(record.status in ACTIVE_DOWNLOAD_STATUSES)
        self._connect_action(cancel, self._host.cancel_download_requested, record.task_id)
        layout.addWidget(pause)
        layout.addWidget(resume)
        layout.addWidget(cancel)

    def _add_upload_buttons(
        self, layout: QHBoxLayout, record: TransferRecord, parent: QWidget
    ) -> None:
        pause = self._button(FluentIcon.PAUSE, "暂停", parent)
        pause.setEnabled(record.upload_retryable and record.status in ACTIVE_UPLOAD_STATUSES)
        self._connect_action(pause, self._host.pause_uploads_requested, {record.task_id})
        resume = self._button(FluentIcon.PLAY, "继续", parent)
        resume.setEnabled(record.upload_retryable and record.status == "已暂停")
        self._connect_action(resume, self._host.resume_uploads_requested, {record.task_id})
        retry = self._button(FluentIcon.SYNC, "重试", parent)
        retry.setEnabled(record.upload_retryable and record.status == "失败")
        self._connect_action(retry, self._host.retry_upload_requested, {record.task_id})
        layout.addWidget(pause)
        layout.addWidget(resume)
        layout.addWidget(retry)

    @staticmethod
    def _connect_action(button: ToolButton, signal: SignalInstance, payload: object) -> None:
        button.clicked.connect(lambda _checked=False, value=payload: signal.emit(value))

    @staticmethod
    def _button(icon: FluentIcon, tooltip: str, parent: QWidget) -> ToolButton:
        button = ToolButton(icon, parent)
        button.setToolTip(tooltip)
        button.setFixedSize(*TRANSFER_ACTION_BUTTON_SIZE)
        return button

    def _visible(self, direction: str) -> list[TransferRecord]:
        if direction == "upload":
            return self._host._filtered_upload_records()
        return self._host._filtered_download_records()
