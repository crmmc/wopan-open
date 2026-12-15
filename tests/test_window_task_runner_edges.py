"""WindowTaskRunner edge paths: rejection, fake threads, stop failures."""

from __future__ import annotations

import logging
import threading
import time

import pytest
from PySide6.QtCore import QObject, QThread, Signal
from PySide6.QtWidgets import QApplication

from openwopan.app.window_tasks import WindowTaskRunner


def _pump(qapp: QApplication, predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _noop(_value: object) -> None:
    pass


class _GatedWorker(QObject):
    tick = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.gate = threading.Event()

    def run(self) -> None:
        self.started.set()
        assert self.gate.wait(5)
        self.tick.emit()


class _FakeThread(QObject):
    finished = Signal()

    def __init__(self, parent: QObject | None = None, *, fail_quit: bool = False) -> None:
        super().__init__(parent)
        self.fail_quit = fail_quit
        self.quit_calls = 0

    def quit(self) -> None:
        self.quit_calls += 1
        if self.fail_quit:
            raise RuntimeError("thread wrapper is gone")


class _FakeThreadRunner(WindowTaskRunner):
    def __init__(self, *, fail_quit: bool = False) -> None:
        super().__init__()
        self.fake_thread = _FakeThread(self, fail_quit=fail_quit)
        self.started_workers: list[QObject] = []

    def _new_thread(self) -> QThread:  # type: ignore[override]
        return self.fake_thread  # type: ignore[return-value]

    def _start_thread(self, worker: QObject, thread: QThread) -> None:  # type: ignore[override]
        self.started_workers.append(worker)


class _RaisingSignal:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.disconnect_calls = 0

    def connect(self, slot: object) -> None:
        pass

    def disconnect(self, callback: object) -> None:
        self.disconnect_calls += 1
        raise self.exc


def test_close_rejects_new_run_and_launch_when_busy_or_stopped(
    qapp: QApplication,
) -> None:
    runner = WindowTaskRunner()
    gate = threading.Event()
    started = threading.Event()

    def block() -> None:
        started.set()
        assert gate.wait(5)

    assert runner.run(
        "busy",
        block,
        on_succeeded=_noop,
        on_failed=_noop,
        on_login_required=_noop,
    )
    assert _pump(qapp, started.is_set)
    assert runner.run(
        "busy",
        lambda: "again",
        on_succeeded=_noop,
        on_failed=_noop,
        on_login_required=_noop,
    ) is False

    runner.close()
    assert runner.run(
        "stopped",
        lambda: "never",
        on_succeeded=_noop,
        on_failed=_noop,
        on_login_required=_noop,
    ) is False
    assert runner.launch("stopped", QObject(), []) is False

    gate.set()
    assert _pump(qapp, lambda: runner.active_count() == 0)


def test_quiesce_finish_without_callback_is_noop(qapp: QApplication) -> None:
    runner = WindowTaskRunner()
    worker = _GatedWorker()
    idle: list[bool] = []
    assert runner.launch(
        "gated",
        worker,
        [(worker.tick, _noop)],
        quit_signals=(worker.tick,),
        request_stop=worker.gate.set,
    )
    assert _pump(qapp, worker.started.is_set)
    runner.quiesce(idle.append, timeout_ms=1000)
    assert _pump(qapp, lambda: bool(idle))
    assert idle == [False]
    assert runner.active_count() == 0

    runner._finish_quiesce(False)
    assert idle == [False]


def test_untracked_and_non_qthread_finished_are_ignored_safely(
    qapp: QApplication,
) -> None:
    runner = _FakeThreadRunner()
    cleanup_calls: list[str] = []
    assert runner.launch(
        "no-run",
        QObject(),
        [],
        on_cleanup=lambda: cleanup_calls.append("cleanup"),
    )
    assert runner.active_count() == 1
    assert runner.fake_thread.quit_calls == 0

    class _ForeignEmitter(QObject):
        done = Signal()

    foreign = _ForeignEmitter()
    foreign.done.connect(runner._on_thread_finished)
    foreign.done.emit()
    assert runner.active_count() == 1
    assert cleanup_calls == []

    runner.fake_thread.finished.emit()
    assert runner.active_count() == 0
    assert cleanup_calls == ["cleanup"]


def test_request_stop_failure_is_logged_and_thread_still_quits(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    runner = WindowTaskRunner()
    gate = threading.Event()
    started = threading.Event()
    idle: list[bool] = []

    def request_stop() -> None:
        raise RuntimeError("stop hook failed")

    def block() -> str:
        started.set()
        assert gate.wait(5)
        return "done"

    with caplog.at_level(logging.DEBUG, logger="openwopan.app.window_tasks"):
        assert runner.run(
            "stop-fail",
            block,
            on_succeeded=_noop,
            on_failed=_noop,
            on_login_required=_noop,
            request_stop=request_stop,
        )
        assert _pump(qapp, started.is_set)
        runner.quiesce(idle.append, timeout_ms=2000)
        assert "window_tasks.request_stop_failed tag=stop-fail" in caplog.text
        gate.set()
        assert _pump(qapp, lambda: bool(idle))

    assert idle == [False]
    assert runner.active_count() == 0


def test_thread_quit_runtime_error_is_logged(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    runner = _FakeThreadRunner(fail_quit=True)
    idle: list[bool] = []
    with caplog.at_level(logging.DEBUG, logger="openwopan.app.window_tasks"):
        assert runner.launch("quit-fail", QObject(), [])
        runner.quiesce(idle.append, timeout_ms=1000)
        assert "window_tasks.thread_quit_failed tag=quit-fail" in caplog.text
        runner.fake_thread.finished.emit()
        assert _pump(qapp, lambda: bool(idle))

    assert idle == [False]
    assert runner.active_count() == 0


def test_disconnect_wrapped_swallows_disconnect_errors() -> None:
    runner = _FakeThreadRunner()
    runtime_signal = _RaisingSignal(RuntimeError("already disconnected"))
    type_signal = _RaisingSignal(TypeError("wrong slot"))
    assert runner.launch(
        "wrapped",
        QObject(),
        [(runtime_signal, _noop), (type_signal, _noop)],
    )
    assert runner.active_count() == 1

    runner.stop_accepting()
    assert runtime_signal.disconnect_calls == 1
    assert type_signal.disconnect_calls == 1
    assert runner.active_count() == 1

    runner.stop_accepting()
    assert runtime_signal.disconnect_calls == 1
    assert type_signal.disconnect_calls == 1

    runner.fake_thread.finished.emit()
    assert runner.active_count() == 0


def test_run_with_missing_callbacks_ignores_result(
    qapp: QApplication, sync_threads: None
) -> None:
    runner = WindowTaskRunner()
    assert runner.run(
        "no-callback",
        lambda: "ok",
        on_succeeded=None,  # type: ignore[arg-type]
        on_failed=None,  # type: ignore[arg-type]
        on_login_required=None,  # type: ignore[arg-type]
    )
    assert runner.active_count() == 0
