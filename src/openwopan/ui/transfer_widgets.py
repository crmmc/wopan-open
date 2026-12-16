"""Transfer-page widget construction: top bar, frame, and batch toolbar."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, ComboBox, FluentIcon, PushButton, SegmentedWidget, TableWidget

from openwopan.ui.table_view import FRAME_STYLE, TableSortState, sync_sort_indicator
from openwopan.ui.transfer_records import DOWNLOAD_STATUS_FILTERS, UPLOAD_STATUS_FILTERS
from openwopan.ui.transfer_table import (
    TRANSFER_ACTION_COLUMN_WIDTH,
    TRANSFER_COL_ACTION,
    TRANSFER_COL_NAME,
    TRANSFER_TABLE_HEADERS,
)

FIF = FluentIcon


@dataclass(frozen=True, slots=True)
class TopBarWidgets:
    frame: QFrame
    title: BodyLabel
    segmented: SegmentedWidget
    upload_filter_label: BodyLabel
    upload_filter_combo: ComboBox
    download_filter_label: BodyLabel
    download_filter_combo: ComboBox
    open_folder_button: PushButton
    cancel_prepare_button: PushButton


def build_top_bar(parent: QWidget) -> TopBarWidgets:
    top_bar = QFrame(parent)
    top_bar.setObjectName("frame")
    top_bar.setStyleSheet(FRAME_STYLE)
    layout = QHBoxLayout(top_bar)
    layout.setContentsMargins(12, 10, 12, 10)
    layout.setSpacing(8)
    title = BodyLabel("传输管理", top_bar)
    segmented = SegmentedWidget(top_bar)
    segmented.addItem("upload", "上传", icon=FIF.UP.icon())
    segmented.addItem("download", "下载", icon=FIF.DOWNLOAD.icon())
    segmented.setCurrentItem("download")
    layout.addWidget(title)
    layout.addWidget(segmented)
    layout.addStretch(1)
    combos: dict[str, ComboBox] = {}
    labels: dict[str, BodyLabel] = {}
    for direction, names in (
        ("upload", UPLOAD_STATUS_FILTERS),
        ("download", DOWNLOAD_STATUS_FILTERS),
    ):
        label = BodyLabel("状态", top_bar)
        combo = ComboBox(top_bar)
        combo.addItems(list(names))
        for index, name in enumerate(names):
            combo.setItemData(index, name)
        combo.setMinimumWidth(140)
        labels[direction] = label
        combos[direction] = combo
        layout.addWidget(label)
        layout.addWidget(combo)
    open_folder_button = PushButton(FIF.FOLDER.icon(), "打开下载文件夹", top_bar)
    cancel_prepare_button = PushButton(FIF.CANCEL.icon(), "取消目录创建", top_bar)
    cancel_prepare_button.hide()
    layout.addWidget(cancel_prepare_button)
    layout.addWidget(open_folder_button)
    return TopBarWidgets(
        frame=top_bar,
        title=title,
        segmented=segmented,
        upload_filter_label=labels["upload"],
        upload_filter_combo=combos["upload"],
        download_filter_label=labels["download"],
        download_filter_combo=combos["download"],
        open_folder_button=open_folder_button,
        cancel_prepare_button=cancel_prepare_button,
    )


def build_table_frame(
    direction: str,
    parent: QWidget,
    *,
    on_header_clicked: Callable[[str, int], None],
    on_scroll: Callable[[str], None],
) -> tuple[QFrame, TableWidget, dict[str, Any]]:
    frame = QFrame(parent)
    frame.setObjectName("frame")
    frame.setStyleSheet(FRAME_STYLE)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(0, 8, 0, 0)
    layout.setSpacing(0)
    batch_bar, buttons = build_batch_toolbar(frame)
    table = create_transfer_table(
        direction,
        frame,
        on_header_clicked=on_header_clicked,
        on_scroll=on_scroll,
    )
    layout.addWidget(batch_bar)
    layout.addWidget(table)
    buttons["retry"].setVisible(direction == "upload")
    return frame, table, buttons


def build_batch_toolbar(parent: QWidget) -> tuple[QFrame, dict[str, Any]]:
    frame = QFrame(parent)
    layout = QHBoxLayout(frame)
    layout.setContentsMargins(12, 4, 12, 4)
    layout.setSpacing(6)
    buttons: dict[str, Any] = {}
    for name, icon, text in (
        ("select_all", FIF.CHECKBOX, "全选"),
        ("invert", FIF.SYNC, "反选"),
        ("pause", FIF.PAUSE, "暂停"),
        ("resume", FIF.PLAY, "继续"),
        ("retry", FIF.SYNC, "重试"),
        ("delete", FIF.DELETE, "删除"),
    ):
        button = PushButton(icon.icon(), text, frame)
        button.setFixedHeight(28)
        buttons[name] = button
        layout.addWidget(button)
    layout.addStretch(1)
    count_label = BodyLabel("已选 0 项", frame)
    speed_label = BodyLabel("总速度: --", frame)
    layout.addWidget(count_label)
    layout.addSpacing(16)
    layout.addWidget(speed_label)
    buttons["count"] = count_label
    buttons["speed"] = speed_label
    return frame, buttons


def create_transfer_table(
    direction: str,
    parent: QWidget,
    *,
    on_header_clicked: Callable[[str, int], None],
    on_scroll: Callable[[str], None],
) -> TableWidget:
    """Create one direction's table with fixed columns and click wiring."""
    table = TableWidget(parent)
    table.setColumnCount(len(TRANSFER_TABLE_HEADERS))
    table.setHorizontalHeaderLabels(list(TRANSFER_TABLE_HEADERS))
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setAlternatingRowColors(True)
    table.setBorderRadius(8)
    table.setBorderVisible(True)
    vertical_header = table.verticalHeader()
    if vertical_header is not None:  # pragma: no cover - docs/testing-exemptions.md
        vertical_header.hide()
    header = table.horizontalHeader()
    if header is not None:  # pragma: no cover - docs/testing-exemptions.md
        header.setSectionResizeMode(TRANSFER_COL_NAME, QHeaderView.ResizeMode.Stretch)
        for column in range(1, len(TRANSFER_TABLE_HEADERS)):
            if column == TRANSFER_COL_ACTION:
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
                header.resizeSection(column, TRANSFER_ACTION_COLUMN_WIDTH)
            else:
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        # Header-click sorting is data-level; the indicator is visual only.
        header.setSortIndicatorShown(True)
        sync_sort_indicator(header, TableSortState())
        header.sectionClicked.connect(
            lambda column, d=direction: on_header_clicked(d, column)
        )
    table.verticalScrollBar().valueChanged.connect(
        lambda _value, d=direction: on_scroll(d)
    )
    return table
