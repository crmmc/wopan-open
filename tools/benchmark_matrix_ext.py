"""Extended behavior-matrix scenarios for the OpenWoPan desktop benchmark.

The three heavier operations the base matrix delegates here: settings round-trip
across a second window, a 3-file batch upload where the protocol mock rejects
one part, and pause/resume of a throttled 32 MB download. Each runs on its own
fresh session and returns an observation dict with a ``passed`` verdict.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import benchmark_harness as bh
import benchmark_matrix as base

from openwopan.storage.settings import load_app_settings
from openwopan.ui.main_window import MainWindow


def _status(window: Any, name: str) -> str:
    for record in window.transfer_interface.upload_records:
        if record.name == name:
            return record.status
    return ""


def _observe(window: Any, app: Any, passed: bool, **extra: Any) -> dict[str, Any]:
    return base.observe(window, app, passed, **extra)


def files(window: Any) -> int:
    return window.file_interface.file_table.rowCount()


def uploads(window: Any) -> int:
    return len(window.transfer_interface.upload_records)


def names(window: Any) -> list[str]:
    return sorted(item.name for item in window.displayed_items())


def observe(window: Any, app: Any, passed: bool, **extra: Any) -> dict[str, Any]:
    focus = app.focusWidget()
    row = {"status": window.status_message(), "title": window.windowTitle(),
           "rows": files(window), "uploads": uploads(window),
           "focus": type(focus).__name__ if focus else "",
           "empty_text": window.recycle_interface.empty_label.text(), "passed": passed}
    row.update(extra)
    return row




def settings_roundtrip(work: Path) -> dict[str, Any]:
    """Write the thread count, then read it back through a second MainWindow."""
    settings_path = work / "settings.json"
    with base.open_session(work) as (app, _cloud, _service, window):
        window.setting_interface.download_threads_spin_box.setValue(12)
        bh.pump(app, 0.5)
        saved = load_app_settings(settings_path).max_download_threads == 12
        reopened = MainWindow(settings=load_app_settings(settings_path),
                              settings_path=settings_path)
        value = reopened.setting_interface.download_threads_spin_box.value()
        reopened.close()
        app.processEvents()
        return _observe(window, app, saved and value == 12,
                        saved_value=saved, reopened_value=value)


def batch_partial_failure(work: Path) -> dict[str, Any]:
    """Enqueue 3 files where the middle file's upload2C POST is rejected."""
    with base.open_session(work) as (app, cloud, _service, window):
        names = ("part-a.bin", "part-b.bin", "part-c.bin")
        paths = []
        for name in names:
            path = work / name
            path.write_bytes(b"partial")
            paths.append(path)
        cloud.fail_upload_name = names[1]
        window.handle_upload_drop(tuple(paths))
        bh.pump(app, 25, lambda: all(_status(window, n) in ("已完成", "失败")
                                     for n in names))
        cloud.fail_upload_name = None
        done = sum(1 for n in names if _status(window, n) == "已完成")
        failed = [r for r in window.transfer_interface.upload_records if r.status == "失败"]
        ok = done == 2 and len(failed) >= 1 and bool(failed[0].error)
        return _observe(window, app, ok, done=done, failed=len(failed),
                        error=failed[0].error if failed else "")


def pause_resume(work: Path) -> dict[str, Any]:
    """Pause a throttled download mid-flight via the UI's own signal, then resume."""
    statuses: list[str] = []
    with base.open_session(work, throttle=True) as (app, _cloud, _service, window):
        interface = window.transfer_interface

        def status(task_id: str) -> str:
            record = next((r for r in interface.download_records
                           if r.task_id == task_id), None)
            return record.status if record is not None else ""

        row = next((i for i, it in enumerate(window.displayed_items())
                    if it.kind.value == "file"), 0)
        (work / "downloads").mkdir(parents=True, exist_ok=True)
        window.download_displayed_item(row, work / "downloads" / "pause.bin")
        started = bh.pump(app, 10, lambda: any(
            r.status == "下载中" for r in interface.download_records))
        if not started:
            return _observe(window, app, False, statuses=statuses)
        record = next(r for r in interface.download_records if r.status == "下载中")
        statuses.append("下载中")
        interface.pause_download_requested.emit(record.task_id)
        paused = bh.pump(app, 10, lambda: status(record.task_id) == "已暂停")
        statuses.append(status(record.task_id))
        interface.resume_download_requested.emit(record.task_id)
        resumed = bh.pump(app, 10, lambda: status(record.task_id) == "下载中")
        statuses.append(status(record.task_id))
        return _observe(window, app, paused and resumed, statuses=statuses)
