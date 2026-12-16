"""T07 AC1: 10k-row file-table selection must stay interactive.

``selected_download_rows`` resolved every selected row with ``_item_at_row``,
which refilters and re-sorts the whole listing per call; select-all on a
10 000-row table therefore cost O(n^2 log n) (official benchmark measured
16 181 ms). Rows are now resolved against one visible snapshot per call.
"""

from __future__ import annotations

import sys
import time

import pytest
from PySide6.QtWidgets import QApplication

from openwopan.ui.main_window import MainWindow
from openwopan.wopan.models import WopanItem, WopanItemKind

ROWS = 10_000
SELECT_ALL_BUDGET_MS = 200.0
# CI runs pytest with --cov, whose tracing roughly doubles wall time; the
# wall-clock budget only applies to uninstrumented runs.
TIMING_INSTRUMENTED = sys.gettrace() is not None


def _big_browser() -> object:
    from test_main_window_workers import WorkerFileBrowser

    browser = WorkerFileBrowser()
    browser.items_by_parent["0"] = [
        WopanItem(
            item_id=f"f-{index}",
            name=f"file-{index:05d}.bin",
            kind=WopanItemKind.FILE,
            parent_id="0",
            download_id=f"fid-{index}",
            size=(index + 1) * 7919,
        )
        for index in range(ROWS)
    ]
    return browser


@pytest.fixture
def big_window(qapp: QApplication) -> MainWindow:
    window = MainWindow(_big_browser())  # type: ignore[arg-type]
    window.resize(900, 600)
    window.show()
    for _ in range(30):
        qapp.processEvents()
        time.sleep(0.001)
    yield window
    window._closing = True
    window.close()


def test_select_all_on_ten_thousand_rows_stays_under_budget(
    big_window: MainWindow, qapp: QApplication
) -> None:
    window = big_window
    window.refresh_current_directory()
    # Let the just-built table settle first; the benchmark pumps between
    # actions too, and the first paint of a 10k-row table is not selection.
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.001)
    table = window.file_interface.file_table
    assert table.rowCount() == ROWS

    started = time.perf_counter()
    table.selectAll()
    qapp.processEvents()
    elapsed = (time.perf_counter() - started) * 1000
    print(f"select_all_10000_ms={elapsed:.1f}")

    assert len(table.selectionModel().selectedRows()) == ROWS
    assert len(window.selected_download_rows()) == ROWS
    if not TIMING_INSTRUMENTED:
        assert elapsed <= SELECT_ALL_BUDGET_MS
