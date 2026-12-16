"""T07 AC1: the window's bulk upload enqueue is chunked and bounded.

Kept apart from ``test_transfer_center_perf.py`` (which drives
``TransferInterface`` directly): this exercises
``MainWindow._resolve_upload_paths``, the loop that registers a mixed
file/folder upload batch.

``ResizeToContents`` re-measured the file page on every refresh and once froze
the GUI for 89 s with 1 000 rows; the page now pins its columns. The enqueue
itself is chunked (``ENQUEUE_CHUNK_SIZE`` per event-loop turn), so the
per-turn work stays bounded instead of one long GUI-thread block.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from openwopan.ui.main_window import MainWindow

ACTION_BUDGET_MS = 200.0
# CI runs pytest with --cov, whose tracing roughly doubles wall time; the
# wall-clock budget only applies to uninstrumented runs.
TIMING_INSTRUMENTED = sys.gettrace() is not None


def test_window_enqueue_is_chunked_and_registers_every_file(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_main_window_workers import WorkerFileBrowser

    files: list[Path] = []
    for index in range(1000):
        path = tmp_path / f"up-{index:04d}.bin"
        path.write_bytes(b"x")
        files.append(path)
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    renders = [0]
    original_render = window.transfer_interface._render_upload_table

    def counting_render() -> None:
        renders[0] += 1
        original_render()

    monkeypatch.setattr(window.transfer_interface, "_render_upload_table", counting_render)
    turn_ms: list[float] = []
    original_chunk = window._run_enqueue_chunk

    def timed_chunk() -> None:
        started = time.perf_counter()
        try:
            original_chunk()
        finally:
            turn_ms.append((time.perf_counter() - started) * 1000)

    monkeypatch.setattr(window, "_run_enqueue_chunk", timed_chunk)
    try:
        started = time.perf_counter()
        window._resolve_upload_paths(tuple(files), set(), parent_id="0", resolution="skip")
        first_turn = (time.perf_counter() - started) * 1000
        while window._enqueue_remaining:
            qapp.processEvents()
        elapsed = (time.perf_counter() - started) * 1000
        print(
            f"window_enqueue_1000_ms={elapsed:.1f} first_turn_ms={first_turn:.1f} "
            f"turns={len(turn_ms)} turn_max_ms={max(turn_ms):.1f} renders={renders[0]}"
        )
        assert len(window.transfer_interface.upload_records) == 1000
        # Registered order matches submission order (existing contract).
        assert [row.name for row in window.transfer_interface.upload_records] == [
            path.name for path in files
        ]
        # The batch exit render already carries the engine's statuses: the
        # first row must not be left showing its enqueue-time 等待中.
        first = window.transfer_interface.upload_records[0]
        engine_status = {
            snapshot.task_id: snapshot.status for snapshot in browser.upload_records()
        }
        assert first.status == engine_status[first.task_id]
        # Chunked: one turn per ENQUEUE_CHUNK_SIZE targets, each bounded.
        expected_turns = -(-1000 // window.ENQUEUE_CHUNK_SIZE)
        assert len(turn_ms) == expected_turns
        if not TIMING_INSTRUMENTED:
            assert max(turn_ms) <= ACTION_BUDGET_MS
            assert first_turn <= ACTION_BUDGET_MS
    finally:
        window._closing = True
        window.transfer_interface.stop_record_persistence()
        window.close()
