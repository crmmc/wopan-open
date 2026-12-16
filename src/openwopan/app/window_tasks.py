"""App-layer QThread task runner for window operations (T10)."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QObject, QThread, QTimer, Signal

from openwopan.app.file_browser import FileBrowserError, FileBrowserLoginRequiredError

LOGGER = logging.getLogger(__name__)

QUIESCE_POLL_INTERVAL_MS = 20
QUIESCE_TIMEOUT_MS = 3000
_THREAD_KEEP_ALIVE: set[tuple[QThread, QObject]] = set()


class BrowserOperationWorker(QObject):
    succeeded = Signal(object)
    failed = Signal(str)
    login_required = Signal(str)
    def __init__(self, operation: Callable[[], object]) -> None:
        super().__init__()
        self._operation = operation
    def run(self) -> None:
        try:
            result = self._operation()
        except FileBrowserLoginRequiredError as exc:
            self.login_required.emit(str(exc))
        except FileBrowserError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            LOGGER.exception("window_tasks.operation.unexpected_error")
            self.failed.emit(str(exc))
        else:
            self.succeeded.emit(result)


@dataclass(slots=True)
class _TaskEntry:
    tag: str
    key: str | None
    session: int
    worker: QObject
    thread: QThread
    request_stop: Callable[[], None] | None
    callbacks: tuple[Callable[..., None] | None, ...]
    on_cleanup: Callable[[], None] | None
    wrapped: list[tuple[Any, Callable[..., None]]] = field(default_factory=list)
    abandoned: bool = False


class _LaunchGuard(QObject):
    def __init__(self, r: WindowTaskRunner, e: _TaskEntry, s: Callable[..., None]) -> None:
        super().__init__(r)
        self._runner = r
        self._entry = e
        self._slot = s
        self.callback = self._deliver
    def _deliver(self, *args: Any) -> None:
        if not self._runner._callback_allowed(self._entry):
            self._runner._drop_callback(self._entry.tag)
            return
        runner = self._runner
        previous = runner._delivering_worker
        runner._delivering_worker = self._entry.worker
        try:
            self._slot(*args)
        finally:
            runner._delivering_worker = previous


class WindowTaskRunner(QObject):
    """Own background QThread tasks for one window."""
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._entries: dict[tuple[str, str | None], _TaskEntry] = {}
        self._by_worker_id: dict[int, _TaskEntry] = {}
        self._by_thread_id: dict[int, _TaskEntry] = {}
        self._session = 0
        self._accepting = True
        self._quiesce_timer: QTimer | None = None
        self._quiesce_callback: Callable[[bool], None] | None = None
        self._quiesce_deadline = 0.0
        self._quiesce_timeout_ms = QUIESCE_TIMEOUT_MS
        self.dropped_callbacks = 0
        self._delivering_worker: QObject | None = None
    # -- session / acceptance ---------------------------------------------
    def begin_session(self) -> int:
        self._session += 1
        return self._session
    @property
    def session(self) -> int:
        return self._session
    def stop_accepting(self) -> None:
        self._accepting = False
        self._session += 1
        for entry in list(self._entries.values()):
            self._disconnect_wrapped(entry)
    def close(self) -> None:
        self.stop_accepting()
    def busy(self, tag: str) -> bool:
        return any(entry.tag == tag for entry in self._entries.values())
    def active_count(self, tag: str | None = None) -> int:
        if tag is None:
            return len(self._entries)
        return sum(1 for entry in self._entries.values() if entry.tag == tag)
    def delivering_worker(self) -> QObject | None:
        return self._delivering_worker
    def run(
        self,
        tag: str,
        operation: Callable[[], object],
        *,
        on_succeeded: Callable[[object], None],
        on_failed: Callable[[str], None],
        on_login_required: Callable[[str], None],
        key: str | None = None,
        request_stop: Callable[[], None] | None = None,
        on_cleanup: Callable[[], None] | None = None,
    ) -> bool:
        # Run one blocking operation; False when busy or no longer accepting.
        if not self._accepting or (tag, key) in self._entries:
            return False
        worker = BrowserOperationWorker(operation)
        thread = self._new_thread()
        callbacks = (on_succeeded, on_failed, on_login_required)
        entry = _TaskEntry(
            tag, key, self._session, worker, thread, request_stop, callbacks, on_cleanup
        )
        self._register(entry)
        for signal, slot in (
            (worker.succeeded, self._on_operation_succeeded),
            (worker.failed, self._on_operation_failed),
            (worker.login_required, self._on_operation_login_required),
        ):
            signal.connect(slot)
            signal.connect(thread.quit)
        thread.started.connect(worker.run)
        thread.finished.connect(self._on_thread_finished)
        self._start_thread(worker, thread)
        return True
    def launch(
        self,
        tag: str,
        worker: QObject,
        connections: Sequence[tuple[Any, Callable[..., None]]],
        *,
        quit_signals: Sequence[Any] = (),
        key: str | None = None,
        request_stop: Callable[[], None] | None = None,
        on_cleanup: Callable[[], None] | None = None,
    ) -> bool:
        # Run a custom worker object (streaming signals); same slot rules.
        if not self._accepting or (tag, key) in self._entries:
            return False
        thread = self._new_thread()
        entry = _TaskEntry(tag, key, self._session, worker, thread, request_stop, (), on_cleanup)
        self._register(entry)
        for signal, slot in connections:
            guard = _LaunchGuard(self, entry, slot)
            signal.connect(guard.callback)
            entry.wrapped.append((signal, guard.callback))
        for signal in quit_signals:
            signal.connect(thread.quit)
        started = getattr(worker, "run", None)
        if callable(started):
            thread.started.connect(started)
        thread.finished.connect(self._on_thread_finished)
        self._start_thread(worker, thread)
        return True
    # Tests replace _start_thread for synchronous runs.
    def _new_thread(self) -> QThread:
        return QThread(self)
    def _start_thread(self, worker: QObject, thread: QThread) -> None:
        worker.moveToThread(thread)
        thread.start()
    def _register(self, entry: _TaskEntry) -> None:
        self._entries[(entry.tag, entry.key)] = entry
        self._by_worker_id[id(entry.worker)] = entry
        self._by_thread_id[id(entry.thread)] = entry
    def _callback_allowed(self, entry: _TaskEntry) -> bool:
        active = self._entries.get((entry.tag, entry.key)) is entry
        return (
            self._accepting and not entry.abandoned
            and entry.session == self._session and active
        )
    def _drop_callback(self, tag: str) -> None:
        self.dropped_callbacks += 1
        LOGGER.debug(f"window_tasks.callback_dropped tag={tag} count={self.dropped_callbacks}")
    def _disconnect_wrapped(self, entry: _TaskEntry) -> None:
        for signal, callback in entry.wrapped:
            try:
                signal.disconnect(callback)
            except (RuntimeError, TypeError):
                pass
        entry.wrapped.clear()
    def _deliver(self, kind: str, payload: object) -> None:
        sender = self.sender()
        entry = self._by_worker_id.get(id(sender)) if sender is not None else None
        if entry is None or entry.session != self._session:
            return
        index = {"succeeded": 0, "failed": 1, "login_required": 2}[kind]
        callback = entry.callbacks[index] if index < len(entry.callbacks) else None
        if callback is not None:
            callback(payload if kind == "succeeded" else str(payload))
    def _on_operation_succeeded(self, result: object) -> None:
        self._deliver("succeeded", result)
    def _on_operation_failed(self, message: str) -> None:
        self._deliver("failed", message)
    def _on_operation_login_required(self, message: str) -> None:
        self._deliver("login_required", message)
    def _on_thread_finished(self) -> None:
        thread = self.sender()
        entry = self._by_thread_id.get(id(thread)) if thread is not None else None
        if entry is None:
            if isinstance(thread, QThread):
                thread.deleteLater()
            return
        self._entries.pop((entry.tag, entry.key), None)
        self._by_worker_id.pop(id(entry.worker), None)
        self._by_thread_id.pop(id(entry.thread), None)
        self._disconnect_wrapped(entry)
        cleanup = entry.on_cleanup
        if cleanup is not None:
            cleanup()
        if isinstance(entry.thread, QThread):
            entry.thread.deleteLater()
    def quiesce(self, on_idle: Callable[[bool], None], timeout_ms: int) -> None:
        # Ask tasks to stop, then poll until idle or timeout (GUI thread safe).
        entries = list(self._entries.values())
        if not entries:
            QTimer.singleShot(0, lambda: on_idle(False))
            return
        for entry in entries:
            self._request_stop(entry)
        self._quiesce_callback = on_idle
        self._quiesce_timeout_ms = timeout_ms
        self._quiesce_deadline = time.monotonic() + timeout_ms / 1000.0
        timer = QTimer(self)
        timer.setInterval(QUIESCE_POLL_INTERVAL_MS)
        timer.timeout.connect(self._poll_quiesce)
        self._quiesce_timer = timer
        timer.start()
    def abandon_active(self) -> int:
        entries = list(self._entries.values())
        self._entries.clear()
        self._by_worker_id.clear()
        self._by_thread_id.clear()
        self._stop_quiesce_timer()
        for entry in entries:
            self._abandon(entry)
        return len(entries)
    def _request_stop(self, entry: _TaskEntry) -> None:
        stop = entry.request_stop
        if stop is not None:
            try:
                stop()
            except Exception:  # noqa: BLE001 - cooperative stop must not abort shutdown
                LOGGER.exception("window_tasks.request_stop_failed tag=%s", entry.tag)
        try:
            entry.thread.quit()
        except RuntimeError:
            LOGGER.debug("window_tasks.thread_quit_failed tag=%s", entry.tag)
    def _poll_quiesce(self) -> None:
        if not self._entries:
            self._finish_quiesce(False)
            return
        if time.monotonic() >= self._quiesce_deadline:
            self.abandon_active()
            self._finish_quiesce(True)
    def _finish_quiesce(self, timed_out: bool) -> None:
        callback = self._quiesce_callback
        self._quiesce_callback = None
        self._stop_quiesce_timer()
        if callback is not None:
            callback(timed_out)
    def _stop_quiesce_timer(self) -> None:
        timer = self._quiesce_timer
        self._quiesce_timer = None
        if timer is not None:
            timer.stop()
            timer.deleteLater()
    def _abandon(self, entry: _TaskEntry) -> None:
        entry.abandoned = True
        self._disconnect_wrapped(entry)
        thread = entry.thread
        thread.setParent(None)
        keep = (thread, entry.worker)
        _THREAD_KEEP_ALIVE.add(keep)
        thread.finished.connect(lambda keep=keep: _THREAD_KEEP_ALIVE.discard(keep))
        LOGGER.warning(
            "window_tasks.task_abandoned tag=%s key=%s timeout_ms=%s",
            entry.tag,
            entry.key,
            self._quiesce_timeout_ms,
        )
