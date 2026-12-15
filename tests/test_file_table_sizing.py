"""T07 AC1: the file page must not re-measure a column on every refresh.

Regression for the enqueue-1000 88 s stall: each upload success refreshes the
file page, and ``ResizeToContents`` re-measured the whole type/size columns per
refill — measured here, the second 40-row refill cost 148 ms and a 1000-row
refill ~89 s. The columns are pinned to ``sizeHintForColumn`` instead, which
matches the old widths but is linear in rows and never part of layout.
"""

from __future__ import annotations

import sys
import time

import pytest
from PySide6.QtWidgets import QApplication, QHeaderView

from openwopan.ui.main_window import MainWindow
from openwopan.wopan.models import WopanItem, WopanItemKind

TIMING_INSTRUMENTED = sys.gettrace() is not None
REPEAT_BUDGET_MS = 200.0


def _rows(count: int) -> tuple[WopanItem, ...]:
    return tuple(
        WopanItem(
            item_id=f"row-{index}",
            name=f"file-{index:05d}.bin",
            kind=WopanItemKind.FILE if index % 3 else WopanItemKind.FOLDER,
            parent_id="0",
            size=(index + 1) * 7919,
        )
        for index in range(count)
    )


@pytest.fixture
def file_page(qapp: QApplication) -> MainWindow:
    from test_main_window_workers import WorkerFileBrowser

    window = MainWindow(WorkerFileBrowser())
    window.resize(900, 600)
    window.show()
    for _ in range(30):
        qapp.processEvents()
        time.sleep(0.001)
    yield window
    window._closing = True
    window.close()


def test_repeated_file_refresh_stays_linear(file_page: MainWindow, qapp: QApplication) -> None:
    interface = file_page.file_interface
    rows = _rows(1000)
    interface._render_table(rows)
    qapp.processEvents()

    timings = []
    for _ in range(3):
        started = time.perf_counter()
        interface._render_table(rows)
        qapp.processEvents()
        timings.append((time.perf_counter() - started) * 1000)
    print(f"file_refresh_repeat_ms={[round(value, 1) for value in timings]}")
    if TIMING_INSTRUMENTED:
        pytest.skip("wall-clock budget skipped under coverage instrumentation")
    assert max(timings) <= REPEAT_BUDGET_MS


def test_file_columns_pin_the_resize_to_contents_widths(
    file_page: MainWindow, qapp: QApplication
) -> None:
    table = file_page.file_interface.file_table
    header = table.horizontalHeader()
    rows = _rows(1000)
    file_page.file_interface._render_table(rows)
    qapp.processEvents()

    expected = {column: table.sizeHintForColumn(column) for column in (1, 2)}
    assert [header.sectionSize(column) for column in (1, 2)] == [
        expected[1],
        expected[2],
    ]
    # Re-measured per refill (same values), never handed back to layout.
    file_page.file_interface._render_table(rows)
    qapp.processEvents()
    assert [header.sectionSize(column) for column in (1, 2)] == [
        expected[1],
        expected[2],
    ]
    for column in (1, 2):
        assert header.sectionResizeMode(column) is QHeaderView.ResizeMode.Fixed


def test_file_columns_track_wider_content(file_page: MainWindow, qapp: QApplication) -> None:
    table = file_page.file_interface.file_table
    header = table.horizontalHeader()
    tiny = (
        WopanItem(
            item_id="tiny",
            name="tiny.bin",
            kind=WopanItemKind.FILE,
            parent_id="0",
            size=1,
        ),
    )
    file_page.file_interface._render_table(tiny)
    qapp.processEvents()
    narrow = header.sectionSize(2)

    wide_rows = (
        WopanItem(
            item_id="wide",
            name="huge.bin",
            kind=WopanItemKind.FILE,
            parent_id="0",
            size=1_500_000_000,
        ),
    )
    file_page.file_interface._render_table(wide_rows)
    qapp.processEvents()

    assert header.sectionSize(2) == table.sizeHintForColumn(2)
    assert header.sectionSize(2) > narrow
