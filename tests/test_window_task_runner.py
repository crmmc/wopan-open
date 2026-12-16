"""T10 F1: WindowTaskRunner.launch callback session/abandon guards."""

from __future__ import annotations

import threading
import time

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication

from openwopan.ui.main_window import MainWindow


def _pump(qapp: QApplication, predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class _CustomWorker(QObject):
    tick = Signal(str)

    def __init__(self, early: str | None = None) -> None:
        super().__init__()
        self._early = early
        self.started = threading.Event()
        self.gate = threading.Event()
        self.late_emitted = threading.Event()

    def run(self) -> None:
        self.started.set()
        if self._early is not None:
            self.tick.emit(self._early)
        self.gate.wait(5)
        self.tick.emit("late")
        self.late_emitted.set()


class _RecordingWindow(MainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.received: list[tuple[str, int]] = []

    def on_tick(self, value: str) -> None:
        self.received.append((value, threading.get_ident()))


def _drain(qapp: QApplication, seconds: float = 0.2) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)


def test_launch_drops_late_callbacks_after_session_switch(qapp: QApplication) -> None:
    gui_thread = threading.get_ident()
    worker = _CustomWorker(early="early")
    window = _RecordingWindow()
    try:
        assert window._tasks.launch(
            "stream",
            worker,
            [(worker.tick, window.on_tick)],
            quit_signals=(worker.tick,),
        )
        assert _pump(qapp, worker.started.is_set)
        assert _pump(qapp, lambda: len(window.received) == 1)
        assert window.received == [("early", gui_thread)]

        window._tasks.begin_session()
        worker.gate.set()
        assert worker.late_emitted.wait(2)
        assert _pump(qapp, lambda: window._tasks.active_count() == 0)
        _drain(qapp)
        assert window.received == [("early", gui_thread)]
        assert window._tasks.dropped_callbacks >= 1
    finally:
        worker.gate.set()


def test_launch_drops_late_callbacks_after_quiesce_abandon(qapp: QApplication) -> None:
    worker = _CustomWorker()
    window = _RecordingWindow()
    try:
        assert window._tasks.launch("stream", worker, [(worker.tick, window.on_tick)])
        assert _pump(qapp, worker.started.is_set)
        idle: list[bool] = []
        window._tasks.quiesce(idle.append, timeout_ms=30)
        assert _pump(qapp, lambda: bool(idle))
        assert idle == [True]
        assert window._tasks.active_count() == 0

        worker.gate.set()
        assert worker.late_emitted.wait(2)
        _drain(qapp)
        assert window.received == []
    finally:
        worker.gate.set()


def test_launch_drops_late_callbacks_after_window_destroyed(qapp: QApplication) -> None:
    worker = _CustomWorker()
    window = _RecordingWindow()
    received = window.received
    runner = window._tasks
    try:
        assert runner.launch("stream", worker, [(worker.tick, window.on_tick)])
        assert _pump(qapp, worker.started.is_set)
        idle: list[bool] = []
        runner.quiesce(idle.append, timeout_ms=30)
        assert _pump(qapp, lambda: bool(idle))
        assert idle == [True]

        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
        assert shiboken6.isValid(window) is False

        worker.gate.set()
        assert worker.late_emitted.wait(2)
        _drain(qapp)
        assert received == []
        assert shiboken6.isValid(window) is False
    finally:
        worker.gate.set()
