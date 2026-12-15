"""T11 coverage gaps in recycle and search widget selection/lookup."""

from __future__ import annotations

from PySide6.QtWidgets import QApplication, QTableWidgetItem

from openwopan.ui.recycle_interface import COL_NAME, RecycleInterface
from openwopan.ui.search_window import COL_SEARCH_NAME, SearchResultsWindow
from openwopan.wopan.models import WopanItem, WopanItemKind, WopanRecycleItem


def test_recycle_selection_handles_missing_cells_and_identities(qapp: QApplication) -> None:
    interface = RecycleInterface()
    first = WopanRecycleItem(
        delete_no="d-1", item_id="i-1", name="a.txt", kind=WopanItemKind.FILE, size=1
    )
    second = WopanRecycleItem(
        delete_no="d-2", item_id="i-2", name="b.txt", kind=WopanItemKind.FILE, size=1
    )
    table = interface.item_table
    interface.render_items([first, second])
    table.takeItem(0, COL_NAME)
    table.selectRow(0)
    assert [item.delete_no for item in interface.selected_items()] == ["d-1"]

    table.clearSelection()
    table.setRowCount(3)
    table.selectRow(2)
    assert interface.selected_items() == ()

    interface.render_items([first, second])
    table.setItem(0, COL_NAME, QTableWidgetItem("ghost"))
    table.selectAll()
    assert [item.delete_no for item in interface.selected_items()] == ["d-2"]


def test_search_result_lookup_falls_back_without_identity(qapp: QApplication) -> None:
    item = WopanItem(
        item_id="file-1",
        name="a.txt",
        kind=WopanItemKind.FILE,
        parent_id="folder-1",
        download_id="fid-1",
        size=1,
    )
    window = SearchResultsWindow(lambda _keyword, _page, _size: [], lambda _id: [])
    window._items = [item]
    window.result_table.setRowCount(2)
    window.result_table.setItem(0, COL_SEARCH_NAME, QTableWidgetItem("a.txt"))
    window.result_table.setItem(1, COL_SEARCH_NAME, QTableWidgetItem("ghost.txt"))

    assert window._result_item_at_row(0) is item
    assert window._result_item_at_row(1) is None
