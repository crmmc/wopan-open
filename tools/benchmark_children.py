"""Isolated GUI child processes for the OpenWoPan desktop benchmark.

Each child runs exactly one measurement in a fresh process so a hang costs the
sample, never the run: cold start, one 10k-row action, or one sustained
transfer/enqueue load streaming 16 ms heartbeat samples to ``--samples``.
Children report their own metric block (``cpu_s`` / ``peak_rss_bytes`` /
``paint_events`` / ``scan_rows`` / ``load_avg``) inside the payload, and the
parent writes the round's single ``kind="metrics"`` row from it.
"""

from __future__ import annotations

import time

# R6: captured before any PySide6/openwopan import so the first-window latency
# includes the full import cost of a cold start.
PROCESS_START = time.monotonic()
MODULE_CPU_START = time.process_time()

import argparse  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

import benchmark_env as env  # noqa: E402
import benchmark_fixtures as fx  # noqa: E402
import benchmark_harness as bh  # noqa: E402
import benchmark_metrics as bm  # noqa: E402
import benchmark_probe as probe  # noqa: E402
import benchmark_transfer  # noqa: E402

TENK_ACTIONS = ("initial_render", "rerender_same", "sort_name_asc", "sort_name_desc",
                "filter_files", "filter_folders", "select_all", "scroll_bottom")
CHILDREN = {"first-window-child", "tenk-child", "enqueue-1000-child",
            "transfer-stable-child", "transfer-slow-child"}
TENK_ROWS = 10000
TENK_WAIT_S = 8.0  # < parent's 10 s kill, so an 8-10 s completion stays measurable
SETUP_WAIT_S = 5.0


def child_first_window() -> dict[str, Any]:
    from PySide6.QtCore import QEvent, QObject

    from openwopan.ui.login_window import LoginWindow

    app = bh.ensure_app()
    load = bm.current_load()

    class Spy(QObject):
        first: float | None = None
        paints = 0

        def eventFilter(self, obj: QObject, event: QEvent) -> bool:
            if event.type() == QEvent.Type.Paint:
                Spy.paints += 1
                if Spy.first is None:
                    Spy.first = time.monotonic()
            return False

    window, spy = LoginWindow("about:blank"), Spy()
    window.installEventFilter(spy)
    window.show()
    bh.pump(app, 30, lambda: spy.first is not None)
    url, first = window.current_url(), spy.first
    window.close()
    app.processEvents()
    latency_ms = 0.0 if first is None else (first - PROCESS_START) * 1000
    return {"latency_ms": round(latency_ms, 3), "url": url, "painted": first is not None,
            "metrics": {"cpu_s": round(time.process_time() - MODULE_CPU_START, 3),
                        "peak_rss_bytes": env.peak_rss_bytes(),
                        "paint_events": spy.paints, "scan_rows": 0, "load_avg": load}}


def _prime_tenk(app: Any, window: Any, spy: Any, base: int) -> bool:
    """Wait for the session's own 10k-row layout to land, then settle one paint."""
    table = window.file_interface.file_table
    bh.pump(app, SETUP_WAIT_S, lambda: table.rowCount() == TENK_ROWS and spy.count > base)
    return bh.pump(app, 1.0, lambda: table.rowCount() == TENK_ROWS and spy.count > base)


def _run_action(window: Any, app: Any, name: str) -> None:
    from openwopan.ui.main_window import FILE_TYPE_FILTER_FILES, FILE_TYPE_FILTER_FOLDERS

    interface = window.file_interface
    table, combo = interface.file_table, interface.type_filter_combo
    if name == "rerender_same":
        window.refresh_current_directory(force=True)
    elif name in ("sort_name_asc", "sort_name_desc"):
        table.horizontalHeader().sectionClicked.emit(0)  # public header-click signal
    elif name == "filter_files":
        combo.setCurrentText(FILE_TYPE_FILTER_FILES)
    elif name == "filter_folders":
        combo.setCurrentText(FILE_TYPE_FILTER_FOLDERS)
    elif name == "select_all":
        table.selectAll()
    elif name == "scroll_bottom":
        table.scrollToBottom()
    app.processEvents()


def _expected_rows(action: str) -> int:
    """Filtering to folders on an all-file root leaves zero rows."""
    return 0 if action == "filter_folders" else TENK_ROWS


def _paint_logger(path: Path | None, viewport: Any) -> Any:
    """Append one line per Paint event so a killed child still reports counts.

    The file is the only channel that survives a kill inside a synchronous
    render: the parent reads it after the timeout and treats the lines after
    ``START`` as the paints that landed inside the blocked window.
    """
    if path is None:
        return None
    from PySide6.QtCore import QEvent, QObject

    handle = path.open("a", encoding="utf-8")

    class PaintLogger(QObject):
        def eventFilter(self, obj: QObject, event: QEvent) -> bool:
            if event.type() == QEvent.Type.Paint:
                handle.write("paint\n")
                handle.flush()
            return False

    viewport.installEventFilter(PaintLogger())
    return handle


def _start_marker(handle: Any) -> None:
    if handle is not None:
        handle.write("START\n")
        handle.flush()


def child_tenk(action: str, workdir: Path, paints_file: Path | None = None) -> dict[str, Any]:
    """Measure one 10k-row action; completion means rows match *and* paint landed.

    ``initial_render`` starts at the public ``refresh_current_directory()`` call
    that first loads the 10k root (the window is constructed without one).
    ``paints_file`` receives a START marker plus one line per Paint event.
    """
    app, _cloud, source, _service, window = fx.session(workdir, big_root=True, attach=False)
    table = window.file_interface.file_table
    viewport = probe.file_table_viewport(window)
    spy = bh.PaintCounter(viewport)
    log = _paint_logger(paints_file, viewport)
    before = bm.snapshot()
    try:
        if action != "initial_render":
            # Setup: the constructor attached the backend without refreshing, so
            # this public call loads the 10k root once (empty -> 10000 rows).
            window.refresh_current_directory(force=True)
        if action == "initial_render":
            setup_ok, painted_from = True, spy.count
            _start_marker(log)
            started = time.perf_counter()
            window.refresh_current_directory(force=True)
        else:
            setup_ok = _prime_tenk(app, window, spy, spy.count)
            painted_from = spy.count
            _start_marker(log)
            started = time.perf_counter()
            if setup_ok:
                _run_action(window, app, action)
        done = setup_ok and bh.pump(
            app, TENK_WAIT_S,
            lambda: table.rowCount() == _expected_rows(action) and spy.count > painted_from)
        latency = (time.perf_counter() - started) * 1000
        rows = table.rowCount()
        expected = _expected_rows(action)
        metrics = bm.delta(before, paint_events=max(0, spy.count - painted_from),
                           scan_rows=rows)
        return {"latency_ms": round(latency, 3), "action": action, "rows": rows,
                "expected_rows": expected, "setup_ok": setup_ok,
                "rows_match": done and rows == expected,
                "model_rows_match": rows == expected, "metrics": metrics}
    finally:
        if log is not None:
            log.close()
        fx.close_session(app, source, window)


def run_child_scenario(args: argparse.Namespace) -> dict[str, Any]:
    """Dispatch one ``*-child`` scenario to its entry point."""
    if args.scenario == "first-window-child":
        return child_first_window()
    if args.scenario == "tenk-child":
        work = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp())
        paints = Path(args.paints_file) if getattr(args, "paints_file", None) else None
        return child_tenk(args.action, work, paints)
    return benchmark_transfer.child_stream(args)
