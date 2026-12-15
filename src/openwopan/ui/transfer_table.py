"""Incremental rendering for the transfer center's two task tables.

Rows are indexed by ``TransferKey`` and materialized only for the visible
window plus overhang on shown tables; a hidden table keeps full materialization
up to ``HIDDEN_TABLE_FULL_WIDGET_ROW_LIMIT`` so direct ``item()`` reads keep
their legacy semantics. Progress updates touch only the changed task's
materialized cells, sequence changes rebuild the index once, and action
widgets stay windowed (T07).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QHeaderView, QTableWidgetItem, QWidget
from qfluentwidgets import TableWidget

from openwopan.tasks.transfer_record import TransferKey, TransferRecord
from openwopan.ui.formatting import format_bytes, format_optional_bytes

TRANSFER_TABLE_HEADERS = ("名称", "大小", "进度", "速度", "状态", "操作")
TRANSFER_COL_NAME = 0
TRANSFER_COL_SIZE = 1
TRANSFER_COL_PROGRESS = 2
TRANSFER_COL_SPEED = 3
TRANSFER_COL_STATUS = 4
TRANSFER_COL_ACTION = 5
TRANSFER_ACTION_COLUMN_WIDTH = 156
TRANSFER_ACTION_BUTTON_SIZE = (32, 24)
ACTION_WIDGET_WINDOW_OVERHANG_ROWS = 20
HIDDEN_TABLE_FULL_WIDGET_ROW_LIMIT = 100
# ResizeToContents rescans every row on each cell mutation; on a 10k-row table
# one setText costs ~20 ms and one setItem ~50 ms (T07 measurement). Large
# tables therefore use stable fixed widths; small tables keep auto-sizing.
LARGE_TABLE_FIXED_WIDTH_ROW_LIMIT = 100
_FIXED_COLUMN_WIDTHS = {
    TRANSFER_COL_SIZE: 100,
    TRANSFER_COL_PROGRESS: 210,
    TRANSFER_COL_SPEED: 90,
    TRANSFER_COL_STATUS: 100,
}
_TRANSFER_RIGHT_COLUMNS = frozenset(
    {TRANSFER_COL_SIZE, TRANSFER_COL_PROGRESS, TRANSFER_COL_SPEED, TRANSFER_COL_STATUS}
)
_TRANSFER_RIGHT_ALIGNMENT = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight


def format_speed(speed_bps: float) -> str:
    if speed_bps <= 0:
        return "--"
    return f"{format_bytes(round(speed_bps))}/s"


def format_record_progress(record: TransferRecord) -> str:
    total = record.total_bytes or record.size
    percent = record.progress_percent
    if total and total > 0:
        return f"{percent}% ({format_bytes(record.bytes_done)} / {format_bytes(total)})"
    return f"{percent}%"


class TransferTableRenderer:
    """Identity-indexed row mapping plus localized cell/action-widget updates."""

    def __init__(
        self,
        table: TableWidget,
        direction: str,
        *,
        action_key: Callable[[TransferRecord], object],
        action_widget_factory: Callable[[TransferRecord, str, QWidget], QWidget],
    ) -> None:
        self.table = table
        self.direction = direction
        self.records: list[TransferRecord] | None = None
        self._rendered_ids: list[str] = []
        self._row_by_key: dict[TransferKey, int] = {}
        self._item_rows: set[int] = set()
        self._widget_rows: set[int] = set()
        self._action_key = action_key
        self._action_widget_factory = action_widget_factory
        self._window: tuple[int, int] = (-1, -1)
        self.syncing = False

    def render(
        self,
        records: list[TransferRecord],
        *,
        structure_changed: bool,
        dirty_keys: Iterable[TransferKey],
    ) -> None:
        """Sync one direction: full sequence when structural, else dirty rows."""
        self.syncing = True
        try:
            self._apply_column_widths(len(records))
            if structure_changed or self.records is None:
                new_ids = [record.task_id for record in records]
                if new_ids == self._rendered_ids and self.records is not None:
                    self.records = records
                    self._materialize_window(force=True)
                else:
                    self._rebuild(records, new_ids)
                return
            self.records = records
            for key in dirty_keys:
                row = self._row_by_key.get(key)
                if row is not None:
                    self._update_progress_row(row)
            self._materialize_window(force=False)
        finally:
            self.syncing = False

    def materialize_items(self) -> None:
        """Synchronously bring text cells in line with the current viewport."""
        if self.syncing or self.records is None:
            return
        self.syncing = True
        try:
            first, last = self.visible_window()
            keep = set(range(first, last + 1))
            for row in tuple(self._item_rows - keep):
                self._remove_items(row)
            for row in range(first, last + 1):
                self._ensure_items(row, self.records[row])
        finally:
            self.syncing = False

    def update_speed_cells(self, keys: Iterable[TransferKey]) -> None:
        if self.records is None:
            return
        for key in keys:
            row = self._row_by_key.get(key)
            if row is None:
                continue
            record = self.records[row]
            item = self.table.item(row, TRANSFER_COL_SPEED)
            if (
                item is not None
                and item.data(Qt.ItemDataRole.UserRole) == record.task_id
                and item.text() != format_speed(record.speed_bps)
            ):
                item.setText(format_speed(record.speed_bps))

    def _rebuild(self, records: list[TransferRecord], new_ids: list[str]) -> None:
        if new_ids != self._rendered_ids:
            # The page refreshes the batch bar after the structural render;
            # clearing selection mid-render would recompute it twice.
            blocked = self.table.blockSignals(True)
            self.table.clearSelection()
            self.table.blockSignals(blocked)
        if self.table.rowCount() != len(records):
            self._truncate_materialized(len(records))
            self.table.setRowCount(len(records))
        self.records = records
        self._rendered_ids = new_ids
        self._row_by_key = {record.key: row for row, record in enumerate(records)}
        self._materialize_window(force=True)

    def visible_window(self) -> tuple[int, int]:
        """Inclusive row range that keeps live items/action widgets."""
        if not self.records:
            return (0, -1)
        row_count = len(self.records)
        if not self.table.isVisible():
            if row_count <= HIDDEN_TABLE_FULL_WIDGET_ROW_LIMIT:
                return (0, row_count - 1)
            return (0, -1)
        viewport = self.table.viewport()
        first_row = self.table.indexAt(QPoint(0, 1)).row()
        last_row = self.table.indexAt(QPoint(0, max(1, viewport.height() - 1))).row()
        if first_row < 0:
            first_row = 0
        if last_row < 0:
            last_row = row_count - 1
        return (
            max(0, first_row - ACTION_WIDGET_WINDOW_OVERHANG_ROWS),
            min(row_count - 1, last_row + ACTION_WIDGET_WINDOW_OVERHANG_ROWS),
        )

    def _apply_column_widths(self, row_count: int) -> None:
        """Keep ResizeToContents off large tables (per-cell rescan cost)."""
        header = self.table.horizontalHeader()
        if header is None:  # pragma: no cover - docs/testing-exemptions.md
            return
        fixed = row_count > LARGE_TABLE_FIXED_WIDTH_ROW_LIMIT
        mode = QHeaderView.ResizeMode.Fixed if fixed else QHeaderView.ResizeMode.ResizeToContents
        for column, width in _FIXED_COLUMN_WIDTHS.items():
            if header.sectionResizeMode(column) != mode:
                header.setSectionResizeMode(column, mode)
            if fixed and header.sectionSize(column) != width:
                header.resizeSection(column, width)

    def _materialize_window(self, *, force: bool) -> None:
        if self.records is None:
            return
        first, last = self.visible_window()
        if not force and (first, last) == self._window:
            return
        self._window = (first, last)
        keep = set(range(first, last + 1))
        for row in tuple(self._widget_rows - keep):
            self._remove_widget(row)
        for row in tuple(self._item_rows - keep):
            self._remove_items(row)
        for row in range(first, last + 1):
            record = self.records[row]
            self._ensure_items(row, record)
            self._ensure_action_widget(row, record)

    def _ensure_items(self, row: int, record: TransferRecord) -> None:
        name_item = self.table.item(row, TRANSFER_COL_NAME)
        if name_item is None or name_item.data(Qt.ItemDataRole.UserRole) != record.task_id:
            for column in range(TRANSFER_COL_ACTION):
                self.table.takeItem(row, column)
            values = (
                record.name,
                format_optional_bytes(record.size),
                format_record_progress(record),
                format_speed(record.speed_bps),
                record.status,
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, record.task_id)
                if column == TRANSFER_COL_NAME:
                    item.setToolTip(record.name)
                if column in _TRANSFER_RIGHT_COLUMNS:
                    item.setTextAlignment(_TRANSFER_RIGHT_ALIGNMENT)
                self.table.setItem(row, column, item)
            self._item_rows.add(row)
            return
        self._set_text(row, TRANSFER_COL_NAME, record.name)
        self._set_text(row, TRANSFER_COL_SIZE, format_optional_bytes(record.size))
        self._set_text(row, TRANSFER_COL_PROGRESS, format_record_progress(record))
        self._set_text(row, TRANSFER_COL_SPEED, format_speed(record.speed_bps))
        self._set_text(row, TRANSFER_COL_STATUS, record.status)

    def _update_progress_row(self, row: int) -> None:
        if self.records is None:
            return
        record = self.records[row]
        self._set_text(row, TRANSFER_COL_SIZE, format_optional_bytes(record.size))
        self._set_text(row, TRANSFER_COL_PROGRESS, format_record_progress(record))

    def _set_text(self, row: int, column: int, value: str) -> None:
        item = self.table.item(row, column)
        if item is not None and item.text() != value:
            item.setText(value)

    def _ensure_action_widget(self, row: int, record: TransferRecord) -> None:
        widget = self.table.cellWidget(row, TRANSFER_COL_ACTION)
        action_key = self._action_key(record)
        if widget is not None and widget.property("action_key") == action_key:
            self._widget_rows.add(row)
            return
        if widget is not None:
            self._remove_widget(row)
        widget = self._action_widget_factory(record, self.direction, self.table)
        widget.setProperty("action_key", action_key)
        self.table.setCellWidget(row, TRANSFER_COL_ACTION, widget)
        self._widget_rows.add(row)

    def _remove_widget(self, row: int) -> None:
        widget = self.table.cellWidget(row, TRANSFER_COL_ACTION)
        if widget is not None:
            widget.hide()
            self.table.removeCellWidget(row, TRANSFER_COL_ACTION)
            widget.setParent(None)
            widget.deleteLater()
        self._widget_rows.discard(row)

    def _remove_items(self, row: int) -> None:
        for column in range(TRANSFER_COL_ACTION):
            self.table.takeItem(row, column)
        self._item_rows.discard(row)

    def _truncate_materialized(self, row_count: int) -> None:
        """Drop tracked widgets/items that Qt truncation would orphan anyway."""
        for row in tuple(sorted(self._widget_rows, reverse=True)):
            if row >= row_count:
                self._remove_widget(row)
        self._item_rows = {row for row in self._item_rows if row < row_count}
