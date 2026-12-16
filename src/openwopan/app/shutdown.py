"""Asynchronous window-close coordinator (T10).

Close is a state machine driven by a QTimer poll on the GUI thread:

1. ``begin_close()`` takes the closing token (runner stops accepting), runs
   the synchronous UI-side preparation, starts cooperative stops and the
   history flush off the GUI thread, and asks the runner to quiesce.
2. The poll confirms that window tasks finished, engines are idle, and the
   history flush completed (or the shared deadline expires).
3. ``release_session`` ends the directory/progress session, then
   ``close_window`` performs the real close.

Nothing in this module waits on the GUI thread; the bounded waits live on
daemon threads or in the runner's QTimer quiesce poll. Failures and timeouts
are logged with their reason and never silently dropped.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer

from openwopan.app.window_tasks import WindowTaskRunner

LOGGER = logging.getLogger(__name__)

SHUTDOWN_POLL_INTERVAL_MS = 20
SHUTDOWN_TIMEOUT_MS = 3000
HISTORY_FLUSH_TIMEOUT_SECONDS = 2.0


class ShutdownCoordinator(QObject):
    """Drive one window's asynchronous shutdown to completion."""

    def __init__(
        self,
        *,
        runner: WindowTaskRunner,
        prepare: Callable[[], None],
        request_stops: Callable[[], None],
        probe: Callable[[], bool],
        flush_history: Callable[[], bool],
        release_session: Callable[[], None],
        close_window: Callable[[], None],
        timeout_ms: int = SHUTDOWN_TIMEOUT_MS,
        poll_interval_ms: int = SHUTDOWN_POLL_INTERVAL_MS,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._runner = runner
        self._prepare = prepare
        self._request_stops = request_stops
        self._probe = probe
        self._flush_history = flush_history
        self._release_session = release_session
        self._close_window = close_window
        self._timeout_ms = timeout_ms
        self._poll_interval_ms = poll_interval_ms
        self._timer: QTimer | None = None
        self._started = False
        self._finished = False
        self._timed_out = False
        self._started_at = 0.0
        self._deadline = 0.0
        self._runner_idle = False
        self._runner_timed_out = False
        self._engine_idle = False
        self._probe_failure_logged = False
        self._history_failure_logged = False
        self._stops_done = threading.Event()
        self._stops_error = ""
        self._history_done = threading.Event()
        self._history_ok = True
        self._history_error = ""

    def begin_close(self) -> None:
        """Start the close sequence; safe to call once per coordinator."""
        if self._started:
            return
        self._started = True
        self._started_at = time.monotonic()
        self._deadline = self._started_at + self._timeout_ms / 1000.0
        self._runner.stop_accepting()
        try:
            self._prepare()
        except Exception:
            LOGGER.exception("shutdown.prepare_failed")
        threading.Thread(
            target=self._run_stops, name="shutdown-stops", daemon=True
        ).start()
        threading.Thread(
            target=self._run_history_flush, name="shutdown-history", daemon=True
        ).start()
        self._runner.quiesce(self._on_runner_idle, self._timeout_ms)
        timer = QTimer(self)
        timer.setInterval(self._poll_interval_ms)
        timer.timeout.connect(self._poll)
        self._timer = timer
        timer.start()
        QTimer.singleShot(0, self._poll)
    def is_finished(self) -> bool:
        return self._finished

    def timed_out(self) -> bool:
        return self._timed_out

    # -- background side work ---------------------------------------------

    def _run_stops(self) -> None:
        try:
            self._request_stops()
        except Exception as exc:  # noqa: BLE001 - logged, shutdown proceeds
            self._stops_error = f"{type(exc).__name__}: {exc}"
            LOGGER.exception("shutdown.request_stops_failed")
        finally:
            self._stops_done.set()

    def _run_history_flush(self) -> None:
        ok = False
        error = ""
        try:
            ok = bool(self._flush_history())
            if not ok:
                error = "flush_failed"
        except Exception as exc:  # noqa: BLE001 - logged, shutdown proceeds
            error = f"{type(exc).__name__}: {exc}"
            LOGGER.exception("shutdown.history_flush_exception")
        finally:
            self._history_ok = ok
            self._history_error = error
            self._history_done.set()

    # -- timer-driven state machine ---------------------------------------

    def _on_runner_idle(self, timed_out: bool) -> None:
        self._runner_idle = True
        self._runner_timed_out = timed_out
        if timed_out:
            LOGGER.warning("shutdown.runner_timeout timeout_ms=%s", self._timeout_ms)
        self._poll()

    def _poll(self) -> None:
        if self._finished:
            return
        now = time.monotonic()
        if self._stops_done.is_set():
            if not self._engine_idle:
                self._engine_idle = self._probe_engines()
            if self._history_done.is_set() and not self._history_ok:
                self._log_history_failure()
        ready = (
            self._runner_idle
            and self._stops_done.is_set()
            and self._engine_idle
            and self._history_done.is_set()
        )
        if ready:
            self._finish(False)
            return
        if now >= self._deadline:
            self._log_timeout()
            if not self._runner_idle:
                abandoned = self._runner.abandon_active()
                LOGGER.warning("shutdown.runner_abandoned tasks=%s", abandoned)
                self._runner_idle = True
            self._finish(True)

    def _probe_engines(self) -> bool:
        try:
            return bool(self._probe())
        except Exception:
            if not self._probe_failure_logged:
                self._probe_failure_logged = True
                LOGGER.exception("shutdown.engine_probe_failed")
            return False

    def _log_history_failure(self) -> None:
        if self._history_failure_logged:
            return
        self._history_failure_logged = True
        LOGGER.error(
            "shutdown.history_flush_failed reason=%s",
            self._history_error or "flush_failed",
        )

    def _log_timeout(self) -> None:
        if not self._stops_done.is_set():
            LOGGER.warning(
                "shutdown.timeout pending=request_stops elapsed_ms=%s",
                round((time.monotonic() - self._started_at) * 1000),
            )
        elif not self._engine_idle:
            LOGGER.warning(
                "shutdown.timeout pending=engine_activity elapsed_ms=%s",
                round((time.monotonic() - self._started_at) * 1000),
            )
        if not self._history_done.is_set():
            LOGGER.warning(
                "shutdown.timeout pending=history_flush elapsed_ms=%s",
                round((time.monotonic() - self._started_at) * 1000),
            )
        if self._runner_timed_out:
            LOGGER.warning(
                "shutdown.timeout pending=window_tasks elapsed_ms=%s",
                round((time.monotonic() - self._started_at) * 1000),
            )
        if self._stops_error:
            LOGGER.error("shutdown.request_stops_error error=%s", self._stops_error)
        if self._history_error:
            self._log_history_failure()

    def _finish(self, timed_out: bool) -> None:
        if self._finished:
            return
        self._finished = True
        self._timed_out = timed_out
        timer = self._timer
        self._timer = None
        if timer is not None:
            try:
                timer.stop()
                timer.deleteLater()
            except RuntimeError:  # window destroyed while close was in flight
                pass
        if self._history_done.is_set() and not self._history_ok:
            self._log_history_failure()
        try:
            self._release_session()
        except Exception:
            LOGGER.exception("shutdown.release_session_failed")
        LOGGER.info(
            "shutdown.complete timed_out=%s elapsed_ms=%s",
            timed_out,
            round((time.monotonic() - self._started_at) * 1000),
        )
        try:
            self._close_window()
        except RuntimeError:  # window already destroyed
            LOGGER.debug("shutdown.close_window_already_gone")
