"""Control-plane operations for the upload engine (no Qt).

`UploadControlPlane` is a mixin: `UploadEngine` supplies the state lock, the
task registry and the scheduling hooks; this module owns pause/resume/cancel/
abandon/discard/close and their bounded waits.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Iterable

from openwopan.tasks.upload_control import UploadControl
from openwopan.tasks.upload_journal import UploadTaskJournal, is_terminal_status
from openwopan.tasks.upload_runner import UploadRunner
from openwopan.tasks.upload_types import UploadTaskSnapshot, UploadTaskSpec

LOGGER = logging.getLogger(__name__)

# 单任务取消等待与关闭等待预算：产品 HTTP read=None 可能永不返回。
CANCEL_WAIT_TIMEOUT_SECONDS = 5.0
CLOSE_WAIT_TIMEOUT_SECONDS = 10.0
_WAIT_POLL_SECONDS = 0.01


class UploadControlPlane:
    """Pause/resume/cancel/abandon/discard/close over the engine's registry."""

    _lock: threading.RLock
    _journal: UploadTaskJournal
    _specs: dict[str, UploadTaskSpec]
    _controls: dict[str, UploadControl]
    _queue: deque[str]
    _retired_ids: set[str]
    _runner: UploadRunner
    _closed: bool
    _ever_closed: bool

    # Provided by UploadEngine.
    def _delete_locked(self, task_id: str) -> None: ...

    def _queue_remove(self, task_id: str) -> None: ...

    def _start_queued_locked(self) -> None: ...

    def _ensure_open(self) -> None: ...

    def submit(self, spec: UploadTaskSpec) -> str:
        """Register one task, deduplicated by upload target rather than id.

        While the target's task is non-terminal its id is returned, so a
        caller-generated row id can never create a second transfer. A terminal
        target is an explicit user retry and opens a new execution.
        """
        with self._lock:
            self._ensure_open()
            existing = self._journal.task_id_for_target(spec.target)
            if existing is not None and existing in self._specs:
                state = self._journal.state(existing)
                if state is not None and not is_terminal_status(state.status):
                    return existing
                # Terminal target = explicit retry. The retry may reuse the
                # target-derived id that the cleanup just retired.
                self._delete_locked(existing)
                self._retired_ids.discard(spec.task_id)
            if spec.task_id in self._specs:
                return spec.task_id
            if spec.task_id in self._retired_ids:
                raise ValueError(f"upload task already removed: {spec.task_id}")
            self._specs[spec.task_id] = spec
            self._journal.register(spec.task_id, spec.target)
            self._queue.append(spec.task_id)
            self._journal.emit(spec.task_id)
            self._start_queued_locked()
            return spec.task_id

    def recover(self, specs: Iterable[UploadTaskSpec]) -> None:
        """Register persisted non-terminal sessions as paused, never auto-run."""
        with self._lock:
            self._ensure_open()
            for spec in specs:
                if spec.task_id in self._specs or spec.task_id in self._retired_ids:
                    continue
                if self._journal.task_id_for_target(spec.target) is not None:
                    continue
                self._specs[spec.task_id] = spec
                self._journal.register(spec.task_id, spec.target, status="已暂停")
                self._journal.emit(spec.task_id)

    def pause(self, task_id: str) -> bool:
        """Pause one queued task; an executing task stops at its next checkpoint."""
        with self._lock:
            state = self._journal.state(task_id)
            if state is None or is_terminal_status(state.status):
                return False
            if state.status == "等待中":
                self._queue_remove(task_id)
                state.status = "已暂停"
                self._journal.emit(task_id)
                self._start_queued_locked()
                return True
            if state.status == "上传中":
                control = self._controls.get(task_id)
                if control is None:
                    return False
                control.request_pause()
                state.status = "已暂停"
                self._journal.emit(task_id)
                return True
            return False

    def resume(self, task_id: str) -> bool:
        """Resume a paused task in place, or requeue a paused/failed task."""
        with self._lock:
            state = self._journal.state(task_id)
            if state is None:
                return False
            if state.status == "已暂停" and task_id in self._controls:
                self._controls[task_id].request_resume()
                state.status = "上传中"
                self._journal.emit(task_id)
                return True
            if state.status not in {"已暂停", "失败"}:
                return False
            state.status = "等待中"
            state.error = ""
            state.login_required = False
            self._queue.append(task_id)
            self._journal.emit(task_id)
            self._start_queued_locked()
            return True

    def cancel(self, task_id: str, *, cleanup: bool = True) -> bool:
        """Cancel one task; ``cleanup`` also discards it once the worker exits."""
        with self._lock:
            state = self._journal.state(task_id)
            if state is None or is_terminal_status(state.status):
                return False
            control = self._controls.get(task_id)
            if control is not None:
                control.request_cancel(cleanup=cleanup)
                # A body still waiting in the pool queue (slot held elsewhere,
                # deferred executor) can be dropped at once; otherwise its done
                # callback would only fire after an unrelated worker frees.
                self._runner.cancel_pending(task_id)
                return True
            self._queue_remove(task_id)
            state.status = "已取消"
            state.error = "用户取消上传"
            self._journal.emit(task_id)
            if cleanup:
                self._delete_locked(task_id)
            self._start_queued_locked()
            return True

    def abandon(self, task_id: str) -> None:
        """Stop one task for application close while keeping its session."""
        with self._lock:
            state = self._journal.state(task_id)
            if state is None or is_terminal_status(state.status):
                return
            self._queue_remove(task_id)
            control = self._controls.get(task_id)
            if control is not None:
                control.request_abandon()
                return
            state.status = "已暂停"

    def discard(self, task_id: str) -> UploadTaskSpec | None:
        """Remove one task whether or not it still owns a worker.

        An executing (paused included) task is cancelled first; the call waits,
        bounded, for its worker to exit, then drops the registration. Queued or
        idle registrations are deleted immediately.
        """
        with self._lock:
            spec = self._specs.get(task_id)
            if spec is None:
                return None
            if task_id in self._controls:
                self._controls[task_id].request_cancel(cleanup=True)
                self._runner.cancel_pending(task_id)
                if not self._wait_worker_exit_locked(task_id, CANCEL_WAIT_TIMEOUT_SECONDS):
                    LOGGER.warning(
                        "upload.engine.discard_timeout task_id=%s timeout_s=%s",
                        task_id,
                        CANCEL_WAIT_TIMEOUT_SECONDS,
                    )
                    return None
            # The worker's own cleanup may already have removed the
            # registration; the captured spec still names its session.
            self._queue_remove(task_id)
            self._specs.pop(task_id, None)
            self._journal.remove(task_id)
            return spec

    def close(self, *, wait: bool = True) -> tuple[str, ...]:
        """Stop accepting work; return ids whose worker did not exit in time.

        ``wait=False`` only requests a cooperative stop (sessions are kept by
        the executor). ``wait=True`` additionally joins live workers within a
        bounded budget so a network read that never returns cannot hang the
        caller; repeated ``close(wait=True)`` calls still join survivors.
        """
        with self._lock:
            if not self._ever_closed:
                self._ever_closed = True
                self._closed = True
                for control in self._controls.values():
                    control.request_abandon()
                for task_id in self._queue:
                    state = self._journal.state(task_id)
                    if state is not None and state.status == "等待中":
                        state.status = "已暂停"
                self._queue.clear()
        if not wait:
            self._runner.shutdown(wait=False)
            return ()
        survivors = self._runner.join_live(timeout=CLOSE_WAIT_TIMEOUT_SECONDS)
        if survivors:
            LOGGER.warning(
                "upload.engine.close_timeout survivors=%s timeout_s=%s",
                len(survivors),
                CLOSE_WAIT_TIMEOUT_SECONDS,
            )
        return survivors

    def records(self) -> tuple[UploadTaskSnapshot, ...]:
        """Return snapshots of every registered task in submission order."""
        with self._lock:
            return tuple(
                self._journal.snapshot(self._specs[task_id], state)
                for task_id, state in self._journal.items()
                if task_id in self._specs
            )

    def has_worker(self, task_id: str) -> bool:
        """Whether one task still owns an executing (or paused) worker."""
        with self._lock:
            return task_id in self._controls

    def active_worker_ids(self) -> tuple[str, ...]:
        """Ids whose worker body is still alive (paused workers included)."""
        with self._lock:
            return tuple(sorted(self._controls))

    def wait_worker_exit(self, task_id: str, timeout: float) -> bool:
        """Wait outside a caller lock for one task's worker to exit."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.has_worker(task_id):
                return True
            time.sleep(_WAIT_POLL_SECONDS)
        return not self.has_worker(task_id)

    def _wait_worker_exit_locked(self, task_id: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while task_id in self._controls and time.monotonic() < deadline:
            self._lock.release()
            try:
                time.sleep(_WAIT_POLL_SECONDS)
            finally:
                self._lock.acquire()
        return task_id not in self._controls


__all__ = [
    "CANCEL_WAIT_TIMEOUT_SECONDS",
    "CLOSE_WAIT_TIMEOUT_SECONDS",
    "UploadControlPlane",
]
