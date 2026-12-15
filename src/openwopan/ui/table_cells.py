"""Shared table/list cell construction and fixed column-width measurement.

Cells keep their row identity in ``Qt.ItemDataRole.UserRole`` so views can
resolve actions against object identity instead of a display row number.
Fixed-width columns are sized from a cached font-metrics scan plus one item
delegate hint, matching ``sizeHintForColumn`` without rescanning every cell.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontMetrics, QIcon
from PySide6.QtWidgets import (
    QHeaderView,
    QListWidgetItem,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
)

IDENTITY_ROLE = Qt.ItemDataRole.UserRole
RIGHT_ALIGNMENT = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight
TEXT_WIDTH_CACHE_LIMIT = 16384


def make_table_item(
    text: str,
    *,
    identity: object | None = None,
    right_aligned: bool = False,
    tooltip: str | None = None,
    item_factory: Callable[[str], QTableWidgetItem] = QTableWidgetItem,
) -> QTableWidgetItem:
    """Build one table cell with optional identity, alignment, and tooltip."""
    item = item_factory(text)
    if identity is not None:
        item.setData(IDENTITY_ROLE, identity)
    if right_aligned:
        item.setTextAlignment(RIGHT_ALIGNMENT)
    if tooltip is not None:
        item.setToolTip(tooltip)
    return item


def set_row_cells(
    table: QTableWidget,
    row: int,
    values: Sequence[str],
    *,
    identity: object,
    right_columns: frozenset[int] = frozenset(),
    tooltips: Mapping[int, str] | None = None,
    item_factory: Callable[[str], QTableWidgetItem] = QTableWidgetItem,
) -> None:
    """Replace one row's cells with shared identity/aligned text items."""
    for column, value in enumerate(values):
        item = item_factory(value)
        item.setData(IDENTITY_ROLE, identity)
        if column in right_columns:
            item.setTextAlignment(RIGHT_ALIGNMENT)
        if tooltips is not None and column in tooltips:
            item.setToolTip(tooltips[column])
        table.setItem(row, column, item)


def make_list_item(
    text: str,
    *,
    data: object,
    icon: QIcon | None = None,
) -> QListWidgetItem:
    """Build one list row with its UserRole identity payload."""
    item = QListWidgetItem(icon, text) if icon is not None else QListWidgetItem(text)
    item.setData(IDENTITY_ROLE, data)
    return item


class FixedColumnWidths:
    """Maintain ``ResizeToContents``-equal widths without full-column rescans.

    The widest text per column is found from cached font-metric advances (equal
    texts are measured once), then converted to the exact pixel width with the
    table's item delegate for that single cell — the same calculation
    ``QTableWidget.sizeHintForColumn`` performs for every row.
    """

    def __init__(self, columns: Sequence[int]) -> None:
        self._columns = tuple(columns)
        self._widest_text_width: dict[int, int] = {}
        self._text_width: dict[str, int] = {}
        self._environment: tuple[object, ...] | None = None

    def sync(self, table: QTableWidget, rows: Sequence[Sequence[str]]) -> None:
        """Pin ``columns`` to fixed widths matching their content."""
        header = table.horizontalHeader()
        if header is None:  # pragma: no cover - docs/testing-exemptions.md
            return
        environment = (
            table.font().key(),
            table.showGrid(),
            id(table.style()),
            table.styleSheet(),
        )
        if environment != self._environment:
            self._environment = environment
            self._text_width.clear()
            self._widest_text_width.clear()
        metrics = table.fontMetrics()
        for column in self._columns:
            if header.sectionResizeMode(column) != QHeaderView.ResizeMode.Fixed:
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            widest, widest_row = self._widest_column_text(metrics, rows, column)
            if widest <= self._widest_text_width.get(column, -1):
                continue
            self._widest_text_width[column] = widest
            width = _delegate_width(table, column, widest_row)
            if width is None:
                width = table.sizeHintForColumn(column)
            header.resizeSection(column, width)

    def _widest_column_text(
        self, metrics: QFontMetrics, rows: Sequence[Sequence[str]], column: int
    ) -> tuple[int, int]:
        widest = 0
        widest_row = -1
        for row, values in enumerate(rows):
            text = values[column]
            width = self._text_width.get(text)
            if width is None:
                width = int(metrics.horizontalAdvance(text))
                if len(self._text_width) >= TEXT_WIDTH_CACHE_LIMIT:
                    self._text_width.clear()
                self._text_width[text] = width
            if width > widest:
                widest = width
                widest_row = row
        return widest, widest_row


def _delegate_width(table: QTableWidget, column: int, row: int) -> int | None:
    if row < 0:
        return None
    model = table.model()
    if model is None:  # pragma: no cover - docs/testing-exemptions.md
        return None
    index = model.index(row, column)
    if not index.isValid():  # pragma: no cover - docs/testing-exemptions.md
        return None
    option = QStyleOptionViewItem()
    table.initViewItemOption(option)
    delegate = table.itemDelegateForColumn(column) or table.itemDelegate()
    width = int(delegate.sizeHint(option, index).width())
    if table.showGrid():
        # QTableView::sizeHintForColumn reserves one grid line beyond the cell hint.
        width += 1
    return width
