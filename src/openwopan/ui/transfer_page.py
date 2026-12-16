"""Transfer page shell: top bar, table frames, and GUI signal wiring.

The behavior itself lives on ``TransferInterface`` (record lifecycle) and
``TransferTableRenderer``/``TransferActions``; this layer only builds widgets
and forwards user intent.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import SignalInstance
from PySide6.QtGui import QResizeEvent, QShowEvent
from PySide6.QtWidgets import QFrame, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, ComboBox, PushButton, SegmentedWidget, TableWidget

from openwopan.ui.table_view import TableSortState, cycle_sort_state, sync_sort_indicator
from openwopan.ui.transfer_actions import TransferActions
from openwopan.ui.transfer_lifecycle import TransferLifecycleMixin
from openwopan.ui.transfer_records import (
    TRANSFER_TABLE_SORT_KEYS,
    filter_count_key,
)
from openwopan.ui.transfer_table import TransferTableRenderer
from openwopan.ui.transfer_widgets import (
    TopBarWidgets,
    build_table_frame,
    build_top_bar,
)


class TransferPage(TransferLifecycleMixin, QWidget):
    """Widget construction and signal wiring for the transfer center."""

    if TYPE_CHECKING:
        upload_records: list[Any]
        download_records: list[Any]
        upload_table: TableWidget
        download_table: TableWidget
        upload_frame: QFrame
        download_frame: QFrame
        upload_batch_buttons: dict[str, Any]
        download_batch_buttons: dict[str, Any]
        upload_filter_label: BodyLabel
        download_filter_label: BodyLabel
        upload_filter_combo: ComboBox
        download_filter_combo: ComboBox
        top_bar_frame: QFrame
        title_label: BodyLabel
        segmented_widget: SegmentedWidget
        open_download_folder_button: PushButton
        cancel_folder_prepare_button: PushButton
        folder_prepare_cancel_requested: SignalInstance
        open_download_folder_requested: SignalInstance
        upload_status_filter: str
        download_status_filter: str
        _active_direction: str
        _upload_sort_state: TableSortState
        _download_sort_state: TableSortState
        _structure_dirty: set[str]
        _main_layout: QVBoxLayout
        _actions: TransferActions
        _renderers: dict[str, TransferTableRenderer]

        def _render_direction(self, direction: str) -> None: ...

        def flush_progress_render(self) -> None: ...

        def _schedule_progress_render(self, direction: str) -> None: ...

        def _filtered(self, direction: str) -> list[Any]: ...

        @staticmethod
        def _row_action_key(record: Any) -> tuple[str, str, bool, bool]: ...

    def _build_page(self) -> None:
        self._main_layout = QVBoxLayout(self)
        self._main_layout.setContentsMargins(24, 20, 24, 24)
        self._main_layout.setSpacing(12)
        self._build_top_bar()
        self._build_content()
        self._connect_signals()

    def _build_top_bar(self) -> None:
        bar: TopBarWidgets = build_top_bar(self)
        self.top_bar_frame = bar.frame
        self.title_label = bar.title
        self.segmented_widget = bar.segmented
        self.upload_filter_label = bar.upload_filter_label
        self.upload_filter_combo = bar.upload_filter_combo
        self.download_filter_label = bar.download_filter_label
        self.download_filter_combo = bar.download_filter_combo
        self.open_download_folder_button = bar.open_folder_button
        self.cancel_folder_prepare_button = bar.cancel_prepare_button
        self._main_layout.addWidget(bar.frame)

    def _build_content(self) -> None:
        self.upload_frame, self.upload_table, self.upload_batch_buttons = self._build_table_frame(
            "upload"
        )
        self.download_frame, self.download_table, self.download_batch_buttons = (
            self._build_table_frame("download")
        )
        self._main_layout.addWidget(self.upload_frame, 1)
        self._main_layout.addWidget(self.download_frame, 1)
        self._renderers = {
            direction: TransferTableRenderer(
                table,
                direction,
                action_key=self._row_action_key,
                action_widget_factory=self._actions.build_row_action_widget,
            )
            for direction, table in (
                ("upload", self.upload_table),
                ("download", self.download_table),
            )
        }

    def _build_table_frame(
        self, direction: str
    ) -> tuple[QFrame, TableWidget, dict[str, Any]]:
        return build_table_frame(
            direction,
            self,
            on_header_clicked=self._on_table_header_clicked,
            on_scroll=self._on_table_scrolled,
        )

    def _connect_signals(self) -> None:
        self.segmented_widget.currentItemChanged.connect(self._on_segment_changed)
        self.upload_filter_combo.currentIndexChanged.connect(self._on_upload_filter_changed)
        self.download_filter_combo.currentIndexChanged.connect(self._on_download_filter_changed)
        self.open_download_folder_button.clicked.connect(self._request_open_download_folder)
        self.cancel_folder_prepare_button.clicked.connect(self.folder_prepare_cancel_requested.emit)
        for direction, table, buttons in (
            ("upload", self.upload_table, self.upload_batch_buttons),
            ("download", self.download_table, self.download_batch_buttons),
        ):
            table.itemSelectionChanged.connect(
                lambda d=direction: self._update_batch_bar(d)
            )
            buttons["select_all"].clicked.connect(
                lambda _checked=False, t=table: self._select_all(t)
            )
            buttons["invert"].clicked.connect(
                lambda _checked=False, t=table, d=direction: self._invert_selection(
                    t, len(self._filtered(d))
                )
            )
            buttons["delete"].clicked.connect(
                lambda _checked=False, d=direction: self._request_delete_selected(d)
            )
            buttons["pause"].clicked.connect(
                lambda _checked=False, d=direction: self._request_pause_selected(d)
            )
            buttons["resume"].clicked.connect(
                lambda _checked=False, d=direction: self._request_resume_selected(d)
            )
        self.upload_batch_buttons["retry"].clicked.connect(
            self._request_retry_selected_uploads
        )

    def _on_table_scrolled(self, direction: str) -> None:
        renderer = self._renderers.get(direction)
        if renderer is None or renderer.syncing:
            return
        renderer.materialize_items()
        self._schedule_progress_render(direction)

    def _on_segment_changed(self, route_key: str) -> None:
        self._active_direction = route_key
        is_upload = route_key == "upload"
        self.upload_frame.setVisible(is_upload)
        self.download_frame.setVisible(not is_upload)
        self.upload_filter_label.setVisible(is_upload)
        self.upload_filter_combo.setVisible(is_upload)
        self.download_filter_label.setVisible(not is_upload)
        self.download_filter_combo.setVisible(not is_upload)
        self.open_download_folder_button.setVisible(not is_upload)
        # The freshly shown table may have skipped widgets while hidden
        # (large-row windowing); install the visible window soon.
        if self.isVisible():
            self._schedule_progress_render(route_key)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._schedule_progress_render(self._active_direction)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        # 名称列的省略点是"绘制时"按列宽算的：窗口变宽后已绘制行若未被
        # 重绘，省略号会停在旧位置、右侧留大片空白（真机 2026-10-07）。
        self.upload_table.viewport().update()
        self.download_table.viewport().update()
        self._schedule_progress_render("upload")
        self._schedule_progress_render("download")

    def _on_upload_filter_changed(self, index: int) -> None:
        data = self.upload_filter_combo.itemData(index)
        # 文本带计数后缀（"已完成 (5)"），过滤键必须是 itemData 里的规范名。
        self.upload_status_filter = data if isinstance(data, str) else "全部"
        self.flush_progress_render()
        self._render_direction("upload")

    def _on_download_filter_changed(self, index: int) -> None:
        data = self.download_filter_combo.itemData(index)
        self.download_status_filter = data if isinstance(data, str) else "全部"
        self.flush_progress_render()
        self._render_direction("download")

    def _on_table_header_clicked(self, direction: str, column: int) -> None:
        """Cycle one table's sort state; progress/speed/action never react."""
        if column not in TRANSFER_TABLE_SORT_KEYS:
            return
        if direction == "upload":
            self._upload_sort_state = cycle_sort_state(self._upload_sort_state, column)
            state = self._upload_sort_state
            header = self.upload_table.horizontalHeader()
        else:
            self._download_sort_state = cycle_sort_state(self._download_sort_state, column)
            state = self._download_sort_state
            header = self.download_table.horizontalHeader()
        sync_sort_indicator(header, state)
        self.flush_progress_render()
        self._render_direction(direction)

    def _refresh_filter_counts(self, direction: str) -> None:
        """qB 风格计数：下拉项显示「失败 (2)」，结构变化时同步。"""
        records = self.upload_records if direction == "upload" else self.download_records
        combo = self.upload_filter_combo if direction == "upload" else self.download_filter_combo
        counts = {"全部": len(records)}
        for record in records:
            key = filter_count_key(record.status, direction)
            if key is not None:
                counts[key] = counts.get(key, 0) + 1
        for index in range(combo.count()):
            name = combo.itemData(index)
            if isinstance(name, str):
                combo.setItemText(index, f"{name} ({counts.get(name, 0)})")

    def _request_open_download_folder(self) -> None:
        self.open_download_folder_requested.emit(self.active_download_folder())

    # -- delegated batch behavior -----------------------------------------

    def _update_batch_bar(
        self, direction: str, visible: list[Any] | None = None
    ) -> None:
        self._actions.update_batch_bar(direction, visible)

    def _selected_task_ids(self, direction: str) -> set[str]:
        return self._actions.selected_task_ids(direction)

    def _request_delete_selected(self, direction: str) -> None:
        self._actions.request_delete_selected(direction)

    def _request_delete_ids(self, direction: str, task_ids: set[str]) -> None:
        self._actions.request_delete_ids(direction, task_ids)

    def _request_retry_selected_uploads(self) -> None:
        self._actions.request_retry_selected_uploads()

    def _request_pause_selected(self, direction: str) -> None:
        self._actions.request_pause_selected(direction)

    def _request_resume_selected(self, direction: str) -> None:
        self._actions.request_resume_selected(direction)

    def _select_all(self, table: TableWidget) -> None:
        self._actions.select_all(table)

    def _invert_selection(self, table: TableWidget, row_count: int) -> None:
        self._actions.invert_selection(table, row_count)
