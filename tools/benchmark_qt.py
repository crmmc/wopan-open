"""Qt event-loop helpers for the OpenWoPan desktop benchmark (product code untouched).

Event pumping, the 16 ms GUI heartbeat, modal-dialog guards, and the Paint
counter shared by parent and child measurements. Kept apart from the
measurement core so re-export from ``benchmark_harness`` stays small.
"""

from __future__ import annotations

import time
from typing import Any

from PySide6.QtCore import QEvent, QObject, QTimer

MODAL_GUARDS: list[Any] = []


class PaintCounter:
    """Count Paint events on one widget for a round's paint_events metric."""

    def __init__(self, widget: Any) -> None:
        self.count = 0
        outer = self

        class _PaintSpy(QObject):
            def eventFilter(self, obj: QObject, event: QEvent) -> bool:
                if event.type() == QEvent.Type.Paint:
                    outer.count += 1
                return False

        self.spy = _PaintSpy()
        widget.installEventFilter(self.spy)


class Heartbeat(QObject):
    """16 ms GUI heartbeat; every callback gap becomes one latency sample."""

    INTERVAL_MS = 16

    def __init__(self) -> None:
        super().__init__()
        self.last_tick = 0.0
        self.gaps: list[float] = []
        self.timer = QTimer(self)
        self.timer.setInterval(self.INTERVAL_MS)
        self.timer.timeout.connect(self.tick)

    def tick(self) -> None:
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


def heartbeat_rows(gaps: list[float], header: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn heartbeat gaps into JSONL samples (``overdue_ms`` = gap - 16 ms)."""
    return [{**header, "sample_index": i, "latency_ms": round(gap, 3), "valid_bytes": 0,
             "elapsed_s": round(gap / 1000.0, 4), "success_count": 0, "failure_count": 0,
             "detail": {"kind": "heartbeat",
                        "overdue_ms": round(gap - Heartbeat.INTERVAL_MS, 3)}}
            for i, gap in enumerate(gaps)]


def ensure_app() -> Any:
    """Return the process-wide QApplication, creating it on first use."""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    return app if app is not None else QApplication([])


def pump(app: Any, seconds: float, predicate: Any = None) -> bool:
    """Process Qt events for up to ``seconds``; return the predicate's last value."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate is not None and predicate():
            return True
        time.sleep(0.001)
    return predicate is None or bool(predicate())


def auto_accept_dialogs() -> Any:
    """Accept modal dialogs; nested exec loops keep this timer alive."""
    from PySide6.QtWidgets import QApplication

    timer = QTimer()
    timer.setInterval(20)
    timer.timeout.connect(
        lambda: (d := QApplication.activeModalWidget()) and d.accept())
    timer.start()
    MODAL_GUARDS.append(timer)
    return timer
