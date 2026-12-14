"""Window-independent FIFO upload engine (no Qt imports).

The engine owns the upload lifecycle: submission, FIFO queueing, the
per-file concurrency limit, cooperative pause/resume/cancel, close and
restart recovery. Control-plane operations (pause/resume/cancel/abandon/
discard/close/submit/recover/records) live in ``upload_engine_control``; this
module owns scheduling and worker completion. Execution itself is injected
(``execute``) so this module never imports the application or protocol layers;
the app layer adapts ``FileBrowserService.upload_file``.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import Executor, Future
from typing import cast

from openwopan.tasks.upload_control import UploadControl
from openwopan.tasks.upload_engine_control import UploadControlPlane
from openwopan.tasks.upload_journal import UploadTaskJournal, apply_upload_outcome
from openwopan.tasks.upload_runner import UploadRunner
from openwopan.tasks.upload_types import (
    UploadExecutor,
    UploadLoginRequiredError,
    UploadStoppedError,
    UploadTaskEvent,
    UploadTaskSpec,
)
from openwopan.wopan.models import WopanItem

LOGGER = logging.getLogger(__name__)


class UploadEngine(UploadControlPlane):
    """FIFO scheduler and lifecycle owner for file uploads."""

    def __init__(
        self,
        *,
        execute: UploadExecutor,
        max_concurrent_uploads: int,
        on_event: Callable[[UploadTaskEvent], None] | None = None,
        executor: Executor | None = None,
    ) -> None:
        if max_concurrent_uploads < 1:
            raise ValueError("max_concurrent_uploads must be positive")
        self._execute = execute
        self._max_concurrent_uploads = max_concurrent_uploads
        self._journal = UploadTaskJournal(on_event)
        self._runner = UploadRunner(
            capacity=max_concurrent_uploads,
            on_finished=self._finished,
            executor=executor,
        )
        self._lock = threading.RLock()
        self._specs: dict[str, UploadTaskSpec] = {}
        self._controls: dict[str, UploadControl] = {}
        self._queue: deque[str] = deque()
        self._retired_ids: set[str] = set()
        self._ever_closed = False
        self._closed = False

    def set_event_callback(self, callback: Callable[[UploadTaskEvent], None] | None) -> None:
        """Replace the observer for future and in-flight task events."""
        with self._lock:
            self._journal.set_callback(callback)

    def set_max_concurrent_uploads(self, max_concurrent_uploads: int) -> None:
        """Update the file-task limit and refill the FIFO queue."""
        with self._lock:
            self._ensure_open()
            if max_concurrent_uploads < 1:
                raise ValueError("max_concurrent_uploads must be positive")
            if max_concurrent_uploads > self._runner.capacity:
                raise ValueError("max_concurrent_uploads exceeds engine capacity")
            self._max_concurrent_uploads = max_concurrent_uploads
            self._start_queued_locked()

    def _start_queued_locked(self) -> None:
        if self._closed:
            return
        while self._queue and self._runner.active_count() < self._max_concurrent_uploads:
            task_id = self._queue.popleft()
            state = self._journal.state(task_id)
            if state is None or state.status != "等待中":
                continue
            control = UploadControl()
            self._controls[task_id] = control
            state.status = "上传中"
            body = self._task_body(self._specs[task_id], task_id)
            self._journal.emit(task_id)
            if not self._runner.start(task_id, control, body):
                # Pool already shut down (close raced this start): abandon.
                self._controls.pop(task_id, None)
                state.status = "已暂停"

    def _task_body(
        self, spec: UploadTaskSpec, task_id: str
    ) -> Callable[[UploadControl], WopanItem]:
        def run(active: UploadControl) -> WopanItem:
            # Paused-before-start waits here; cancelled-before-start exits so a
            # queued body never sends work after the user removed its row.
            if active.wait_requested_stop():
                raise UploadStoppedError("上传已取消")

            def progress(done: int, total: int) -> None:
                if active.wait_requested_stop():
                    return
                with self._lock:
                    if not self._closed:
                        self._journal.record_progress(task_id, done, total)

            return self._execute(spec, active, progress)

        return run

    def _finished(self, task_id: str, control: UploadControl, future: Future) -> None:
        try:
            item: WopanItem | None = cast(WopanItem, future.result())
            error: BaseException | None = None
        except BaseException as exc:  # noqa: BLE001 - executor boundary
            item, error = None, exc
        with self._lock:
            self._controls.pop(task_id, None)
            state = self._journal.state(task_id)
            if state is None:
                self._start_queued_locked()
                return
            abandoned = control.abandon_requested
            apply_upload_outcome(
                task_id,
                state,
                abandoned=abandoned,
                stop=control.stop_result(),
                item=item,
                error=error,
                login_required_error=UploadLoginRequiredError,
            )
            if not abandoned:
                self._journal.emit(task_id)
            if control.cleanup_on_cancel:
                self._delete_locked(task_id)
            self._start_queued_locked()

    def _delete_locked(self, task_id: str) -> None:
        self._specs.pop(task_id, None)
        self._journal.remove(task_id)
        self._retired_ids.add(task_id)

    def _queue_remove(self, task_id: str) -> None:
        self._queue = deque(item for item in self._queue if item != task_id)

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("upload engine is closed")
