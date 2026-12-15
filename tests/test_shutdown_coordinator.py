"""T10 ShutdownCoordinator edge paths: failures, timeouts, idempotence."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

import pytest
from PySide6.QtWidgets import QApplication

import openwopan.app.shutdown as shutdown_module
from openwopan.app.shutdown import ShutdownCoordinator


class _FakeRunner:
    def __init__(self) -> None:
        self.stopped = False
        self.abandoned = 0
        self.on_idle: Callable[[bool], None] | None = None

    def stop_accepting(self) -> None:
        self.stopped = True

    def quiesce(self, on_idle: Callable[[bool], None], timeout_ms: int) -> None:
        self.on_idle = on_idle

    def abandon_active(self) -> int:
        self.abandoned += 1
        return 2


def _coordinator(
    runner: _FakeRunner,
    *,
    prepare: Callable[[], None] = lambda: None,
    request_stops: Callable[[], None] = lambda: None,
    probe: Callable[[], bool] = lambda: True,
    flush_history: Callable[[], bool] = lambda: True,
    release_session: Callable[[], None] = lambda: None,
    close_window: Callable[[], None] = lambda: None,
    timeout_ms: int = 1000,
) -> ShutdownCoordinator:
    return ShutdownCoordinator(
        runner=runner,  # type: ignore[arg-type]
        prepare=prepare,
        request_stops=request_stops,
        probe=probe,
        flush_history=flush_history,
        release_session=release_session,
        close_window=close_window,
        timeout_ms=timeout_ms,
    )


def test_begin_close_is_idempotent_and_prepare_failure_is_logged(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=shutdown_module.LOGGER.name)
    runner = _FakeRunner()
    prepare_calls: list[str] = []
    stops_calls: list[str] = []
    released: list[str] = []
    closed: list[str] = []

    def prepare() -> None:
        prepare_calls.append("prepare")
        raise RuntimeError("prepare boom")

    coordinator = _coordinator(
        runner,
        prepare=prepare,
        request_stops=lambda: stops_calls.append("stops"),
        release_session=lambda: released.append("release"),
        close_window=lambda: closed.append("close"),
    )
    coordinator.begin_close()
    coordinator.begin_close()

    assert prepare_calls == ["prepare"]
    assert stops_calls == ["stops"]
    assert runner.stopped is True
    assert coordinator.is_finished() is False
    assert coordinator.timed_out() is False
    assert "shutdown.prepare_failed" in caplog.text

    assert coordinator._stops_done.wait(2)
    assert coordinator._history_done.wait(2)
    assert runner.on_idle is not None
    runner.on_idle(False)
    assert coordinator.is_finished() is True
    assert coordinator.timed_out() is False
    assert released == ["release"]
    assert closed == ["close"]
    assert "shutdown.complete timed_out=False" in caplog.text


def test_finish_without_timer_logs_release_failure_and_is_idempotent(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=shutdown_module.LOGGER.name)
    runner = _FakeRunner()
    closed: list[str] = []

    def release_session() -> None:
        raise RuntimeError("release boom")

    coordinator = _coordinator(
        runner,
        release_session=release_session,
        close_window=lambda: closed.append("close"),
    )
    coordinator._started_at = time.monotonic()  # type: ignore[attr-defined]
    coordinator._stops_done.set()  # type: ignore[attr-defined]
    coordinator._history_done.set()  # type: ignore[attr-defined]
    coordinator._engine_idle = True  # type: ignore[attr-defined]
    coordinator._runner_idle = True  # type: ignore[attr-defined]

    coordinator._finish(False)  # type: ignore[attr-defined]

    assert coordinator.is_finished() is True
    assert coordinator.timed_out() is False
    assert closed == ["close"]
    assert "shutdown.release_session_failed" in caplog.text

    coordinator._finish(True)  # type: ignore[attr-defined]
    assert coordinator.timed_out() is False
    assert closed == ["close"]


def test_timeout_abandons_runner_and_logs_pending_stops_and_history(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=shutdown_module.LOGGER.name)
    runner = _FakeRunner()
    stop_gate = threading.Event()
    history_gate = threading.Event()
    stop_started = threading.Event()
    history_started = threading.Event()

    def request_stops() -> None:
        stop_started.set()
        assert stop_gate.wait(5)

    def flush_history() -> bool:
        history_started.set()
        assert history_gate.wait(5)
        return True

    coordinator = _coordinator(
        runner,
        request_stops=request_stops,
        flush_history=flush_history,
        timeout_ms=0,
    )
    try:
        coordinator.begin_close()
        coordinator._poll()  # type: ignore[attr-defined]

        assert coordinator.timed_out() is True
        assert coordinator.is_finished() is True
        assert runner.abandoned == 1
        assert "shutdown.runner_abandoned tasks=2" in caplog.text
        assert "shutdown.timeout pending=request_stops" in caplog.text
        assert "shutdown.timeout pending=history_flush" in caplog.text
        assert "shutdown.complete timed_out=True" in caplog.text
    finally:
        stop_gate.set()
        history_gate.set()
        assert stop_started.wait(2)
        assert history_started.wait(2)
        assert coordinator._stops_done.wait(2)
        assert coordinator._history_done.wait(2)


def test_engine_probe_failure_logs_once_until_timeout(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=shutdown_module.LOGGER.name)
    runner = _FakeRunner()
    probe_calls: list[str] = []

    def probe() -> bool:
        probe_calls.append("probe")
        raise RuntimeError("probe boom")

    coordinator = _coordinator(runner, probe=probe, timeout_ms=1000)
    coordinator.begin_close()
    assert coordinator._stops_done.wait(2)
    assert coordinator._history_done.wait(2)

    coordinator._poll()  # type: ignore[attr-defined]
    assert coordinator.is_finished() is False
    assert len(probe_calls) == 1
    assert caplog.text.count("shutdown.engine_probe_failed") == 1

    coordinator._deadline = 0.0  # type: ignore[attr-defined]
    assert runner.on_idle is not None
    runner.on_idle(True)

    assert coordinator.is_finished() is True
    assert coordinator.timed_out() is True
    assert len(probe_calls) == 2
    assert caplog.text.count("shutdown.engine_probe_failed") == 1
    assert "shutdown.timeout pending=engine_activity" in caplog.text
    assert "shutdown.timeout pending=window_tasks" in caplog.text


def test_timeout_with_idle_engine_reports_history_pending(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=shutdown_module.LOGGER.name)
    runner = _FakeRunner()
    history_gate = threading.Event()
    history_started = threading.Event()

    def flush_history() -> bool:
        history_started.set()
        assert history_gate.wait(5)
        return True

    coordinator = _coordinator(
        runner,
        probe=lambda: True,
        flush_history=flush_history,
        timeout_ms=0,
    )
    try:
        coordinator.begin_close()
        assert coordinator._stops_done.wait(2)
        assert runner.on_idle is not None
        runner.on_idle(True)

        assert coordinator.is_finished() is True
        assert coordinator.timed_out() is True
        assert "shutdown.timeout pending=history_flush" in caplog.text
        assert "shutdown.timeout pending=window_tasks" in caplog.text
        assert "pending=engine_activity" not in caplog.text
        assert "pending=request_stops" not in caplog.text
    finally:
        history_gate.set()
        assert history_started.wait(2)
        assert coordinator._history_done.wait(2)


def test_stops_and_history_exceptions_are_logged_and_reported_at_timeout(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=shutdown_module.LOGGER.name)
    runner = _FakeRunner()

    def request_stops() -> None:
        raise RuntimeError("stops boom")

    def flush_history() -> bool:
        raise OSError("flush boom")

    coordinator = _coordinator(
        runner,
        request_stops=request_stops,
        probe=lambda: False,
        flush_history=flush_history,
        timeout_ms=0,
    )
    coordinator.begin_close()
    assert coordinator._stops_done.wait(2)
    assert coordinator._history_done.wait(2)
    assert runner.on_idle is not None
    runner.on_idle(True)

    assert coordinator.is_finished() is True
    assert coordinator.timed_out() is True
    assert "shutdown.request_stops_failed" in caplog.text
    assert "shutdown.history_flush_exception" in caplog.text
    assert "shutdown.request_stops_error error=RuntimeError: stops boom" in caplog.text
    assert caplog.text.count("shutdown.history_flush_failed") == 1
