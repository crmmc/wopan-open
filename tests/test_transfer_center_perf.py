"""T07 acceptance: incremental updates, heartbeat, and large-history latency.

Progress must not scan unrelated rows, the GUI heartbeat must stay under 50 ms
P95 with 5 000 rows and 3 active tasks, 10 000-row interactions and the
1 000-file enqueue must stay under 200 ms, and sorting/filtering must never
act on the wrong task. Timings are printed so evidence logs keep raw values.
"""

from __future__ import annotations

import math
import sys
import time
from collections.abc import Callable

import pytest
from PySide6.QtCore import QEventLoop, QObject, QTimer
from PySide6.QtWidgets import QApplication, QTableWidget

from openwopan.tasks.transfer_record import TransferRecord
from openwopan.ui.main_window import (
    DOWNLOAD_STATUS_FILTERS,
    TRANSFER_COL_NAME,
    TRANSFER_COL_SIZE,
    TRANSFER_COL_STATUS,
    UPLOAD_STATUS_FILTERS,
    TransferInterface,
)

HEARTBEAT_INTERVAL_MS = 16
P95_BUDGET_MS = 50.0
ACTION_BUDGET_MS = 200.0
# CI runs pytest with --cov, whose tracing roughly doubles wall time and would
# turn these wall-clock gates into noise; budgets apply to uninstrumented runs.
TIMING_INSTRUMENTED = sys.gettrace() is not None


def _records(
    count: int, direction: str = "download", *, active: int = 3, status: str = "已完成"
) -> list[TransferRecord]:
    active_status = "上传中" if direction == "upload" else "下载中"
    return [
        TransferRecord(
            task_id=f"h-{index}",
            direction=direction,
            status=active_status if index < active else status,
            name=f"history-{index:05d}.bin",
            size=(index + 1) * 104729,
        )
        for index in range(count)
    ]


def _pump(app: QApplication, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 1)


class _Heartbeat(QObject):
    """16 ms GUI heartbeat; every callback gap becomes one latency sample."""

    def __init__(self) -> None:
        super().__init__()
        self.last_tick = 0.0
        self.gaps: list[float] = []
        self.timer = QTimer(self)
        self.timer.setInterval(HEARTBEAT_INTERVAL_MS)
        self.timer.timeout.connect(self._tick)

    def _tick(self) -> None:
        now = time.monotonic()
        if self.last_tick:
            self.gaps.append((now - self.last_tick) * 1000.0)
        self.last_tick = now

    def start(self) -> None:
        self.last_tick, self.gaps = 0.0, []
        self.timer.start()

    def stop(self) -> list[float]:
        self.timer.stop()
        return list(self.gaps)


def _p95(values: list[float]) -> float:
    """Ascending ceil(0.95*n)-th value, matching tools/benchmark_harness.py."""
    assert values
    return sorted(values)[max(0, math.ceil(0.95 * len(values)) - 1)]


@pytest.fixture
def transfer_page(qapp: QApplication) -> TransferInterface:
    interface = TransferInterface()
    interface._on_segment_changed("download")
    interface.resize(900, 600)
    interface.show()
    _pump(qapp, 0.1)
    yield interface
    interface.close()


def _load(
    interface: TransferInterface, records: list[TransferRecord], direction: str = "download"
) -> float:
    started = time.perf_counter()
    with interface.batch_updates():
        for record in records:
            if direction == "upload":
                interface.add_upload_record(record, persist=False)
            else:
                interface.add_download_record(record, persist=False)
    elapsed = (time.perf_counter() - started) * 1000
    print(f"load_{len(records)}_{direction}_ms={elapsed:.1f}")
    return elapsed


def _timed(label: str, action: Callable[[], None]) -> float:
    started = time.perf_counter()
    action()
    elapsed = (time.perf_counter() - started) * 1000
    print(f"{label}_ms={elapsed:.1f}")
    return elapsed


def test_progress_update_reads_only_the_changed_active_row(
    transfer_page: TransferInterface,
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load(transfer_page, _records(5000))
    _pump(qapp, 0.05)
    calls: list[tuple[int, int]] = []
    original_item = QTableWidget.item

    def counting_item(table: QTableWidget, row: int, column: int) -> object:
        calls.append((row, column))
        return original_item(table, row, column)

    monkeypatch.setattr(QTableWidget, "item", counting_item)
    transfer_page.update_record("download", "h-0", bytes_done=65_536)
    transfer_page.flush_progress_render()

    rows = {row for row, _column in calls}
    print(f"progress_item_reads={len(calls)} rows={sorted(rows)}")
    # The access bound is a structural count (no wall-clock noise).
    assert rows <= {0, 1, 2}, "progress must not touch history rows"
    assert len(calls) <= 20, "per-update reads must stay O(1), not O(rows)"


def test_heartbeat_p95_stays_under_budget(
    transfer_page: TransferInterface, qapp: QApplication
) -> None:
    _load(transfer_page, _records(5000))
    _pump(qapp, 0.2)
    heartbeat = _Heartbeat()
    heartbeat.start()
    started = time.monotonic()
    tick = started
    step = 0
    deadline = started + 5.0
    try:
        while time.monotonic() < deadline:
            if time.monotonic() >= tick:
                step += 1
                for index in range(3):
                    transfer_page.update_record(
                        "download", f"h-{index}", bytes_done=step * 32768
                    )
                tick = max(tick + 0.100, time.monotonic())
            qapp.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 1)
    finally:
        gaps = heartbeat.stop()
    p95 = _p95(gaps)
    print(f"heartbeat_samples={len(gaps)} p95_ms={p95:.1f} max_ms={max(gaps):.1f}")
    if TIMING_INSTRUMENTED:
        pytest.skip("wall-clock budget skipped under coverage instrumentation")
    assert p95 <= P95_BUDGET_MS, f"heartbeat P95 {p95:.1f} ms exceeds {P95_BUDGET_MS} ms"


def test_ten_thousand_row_interactions_stay_under_budget(
    transfer_page: TransferInterface, qapp: QApplication
) -> None:
    # The 10k load is context for the interaction gate (the AC gates sorting,
    # filtering, select-all and scrolling, plus the 1000-file enqueue below).
    _load(transfer_page, _records(10000, active=3))

    timings: dict[str, float] = {}
    for label, column in (
        ("sort_name", TRANSFER_COL_NAME),
        ("sort_size", TRANSFER_COL_SIZE),
        ("sort_status", TRANSFER_COL_STATUS),
    ):
        timings[label] = _timed(
            label, lambda c=column: transfer_page._on_table_header_clicked("download", c)
        )
        _pump(qapp, 0.01)
    done_index = DOWNLOAD_STATUS_FILTERS.index("已完成")
    timings["filter_completed"] = _timed(
        "filter_completed",
        lambda: transfer_page.download_filter_combo.setCurrentIndex(done_index),
    )
    # Row counts are structural; they hold regardless of instrumentation.
    assert transfer_page.download_table.rowCount() == 9997
    timings["filter_all"] = _timed(
        "filter_all",
        lambda: transfer_page.download_filter_combo.setCurrentIndex(0),
    )
    assert transfer_page.download_table.rowCount() == 10000
    timings["select_all"] = _timed(
        "select_all", lambda: transfer_page._select_all(transfer_page.download_table)
    )
    scrollbar = transfer_page.download_table.verticalScrollBar()
    timings["scroll_bottom"] = _timed(
        "scroll_bottom",
        lambda: (scrollbar.setValue(scrollbar.maximum()), transfer_page.flush_progress_render()),
    )
    if TIMING_INSTRUMENTED:
        pytest.skip("wall-clock budget skipped under coverage instrumentation")
    over = {label: value for label, value in timings.items() if value > ACTION_BUDGET_MS}
    assert not over, f"actions over {ACTION_BUDGET_MS} ms: {over}"


def test_thousand_file_enqueue_renders_once_under_budget(
    transfer_page: TransferInterface,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    renders = [0]
    original_render = transfer_page._render_upload_table

    def counting_render() -> None:
        renders[0] += 1
        original_render()

    monkeypatch.setattr(transfer_page, "_render_upload_table", counting_render)
    records = _records(1000, direction="upload", active=0, status="等待中")
    elapsed = _load(transfer_page, records, direction="upload")

    print(f"enqueue_renders={renders[0]}")
    assert renders[0] == 1
    if TIMING_INSTRUMENTED:
        pytest.skip("wall-clock budget skipped under coverage instrumentation")
    assert elapsed <= ACTION_BUDGET_MS


def test_sorted_selection_actions_target_the_visible_task(
    transfer_page: TransferInterface,
) -> None:
    upload = transfer_page
    upload.add_upload_record(
        TransferRecord(
            task_id="t-b", direction="upload", name="b.txt", size=1,
            status="已暂停", upload_retryable=True,
        )
    )
    upload.add_upload_record(
        TransferRecord(
            task_id="t-a", direction="upload", name="a.txt", size=1,
            status="已暂停", upload_retryable=True,
        )
    )
    deleted: list[tuple[str, set[str]]] = []
    paused: list[set[str]] = []
    upload.remove_records_requested.connect(
        lambda direction, ids: deleted.append((direction, set(ids)))
    )
    upload.pause_uploads_requested.connect(paused.append)

    # Ascending name order puts a.txt (t-a) at row 0 although t-b was added first.
    upload._on_table_header_clicked("upload", TRANSFER_COL_NAME)
    upload.upload_table.selectRow(0)
    assert upload._selected_task_ids("upload") == {"t-a"}

    upload._request_delete_selected("upload")
    assert deleted == [("upload", {"t-a"})]

    upload.update_record("upload", "t-a", status="上传中")
    upload._on_table_header_clicked("upload", TRANSFER_COL_STATUS)
    rows = [record.task_id for record in upload._filtered_upload_records()]
    target_row = rows.index("t-a")
    upload.upload_table.clearSelection()
    upload.upload_table.selectRow(target_row)
    upload._request_pause_selected("upload")
    assert paused == [{"t-a"}]

    # A filter that changes the row sequence clears the stale row selection.
    upload.update_record("upload", "t-a", status="已完成")
    upload.upload_filter_combo.setCurrentIndex(UPLOAD_STATUS_FILTERS.index("已完成"))
    assert upload.upload_table.selectionModel().selectedRows() == []
    assert upload.upload_batch_buttons["count"].text() == "已选 0 项"
