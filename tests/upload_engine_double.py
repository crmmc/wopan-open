"""Engine-backed upload API for window/service test doubles.

The upload lifecycle lives in ``UploadEngine``; window tests used to fake only
the blocking ``upload_file`` call because the window itself owned the queue.
``EngineBackedUploads`` gives such a fake the same engine-backed surface a real
``FileBrowserService`` exposes. It executes inline, so tests stay deterministic
without worker threads.
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable
from concurrent.futures import Executor, Future
from pathlib import Path

from openwopan.app.file_browser import FileBrowserLoginRequiredError
from openwopan.tasks.upload import make_upload_task_id
from openwopan.tasks.upload_engine import UploadEngine
from openwopan.tasks.upload_types import (
    UploadLoginRequiredError,
    UploadTaskEvent,
    UploadTaskSnapshot,
    UploadTaskSpec,
)
from openwopan.wopan.models import WopanItem

ProgressCallback = Callable[[int, int], None]


class InlineExecutor(Executor):
    """Run submitted callables immediately on the submitting thread."""

    def submit(self, fn: Callable[..., object], /, *args: object, **kwargs: object) -> Future:
        future: Future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 - mirrors a failed worker
            future.set_exception(exc)
        return future

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        return None


class DeferredExecutor(Executor):
    """Queue submitted bodies until a test releases them.

    Models "the upload is still running" without spawning a thread: the
    engine reports the task as 上传中 while the body waits in the queue.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: list[Callable[[], object]] = []
        self._released = False

    def submit(self, fn: Callable[..., object], /, *args: object, **kwargs: object) -> Future:
        future: Future = Future()

        def run() -> None:
            if future.set_running_or_notify_cancel() is False:
                return
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as exc:  # noqa: BLE001 - mirrors a failed worker
                future.set_exception(exc)

        with self._lock:
            if self._released:
                immediate = True
            else:
                self._pending.append(run)
                immediate = False
        if immediate:
            run()
        return future

    def release_all(self) -> int:
        """Run every queued body on the caller's thread; return how many."""
        with self._lock:
            self._released = True
            pending, self._pending = list(self._pending), []
        for run in pending:
            run()
        return len(pending)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        return None


class EngineBackedUploads:
    """Mixin adding the engine-backed upload API to a fake file browser.

    The host exposes ``upload_file(parent_id, local_path, upload_name=...)``
    (progress/cancel kwargs optional); calls go through the real engine so
    queueing, deduplication, recovery and terminal states behave as in
    production, while execution completes inline.
    """

    def _init_uploads(
        self,
        *,
        max_concurrent_uploads: int = 3,
        executor: Executor | None = None,
        account_id: str = "",
    ) -> None:
        self._upload_account_id = account_id
        self.upload_events: list[UploadTaskEvent] = []
        self.upload_event_callback: Callable[[UploadTaskEvent], None] | None = None
        self._upload_engine = UploadEngine(
            execute=self._fake_upload_execute,
            max_concurrent_uploads=max_concurrent_uploads,
            on_event=self._dispatch_upload_event,
            executor=executor or InlineExecutor(),
        )

    def _fake_upload_execute(
        self,
        spec: UploadTaskSpec,
        control: object,
        progress: ProgressCallback,
    ) -> WopanItem:
        upload_file = self.upload_file  # type: ignore[attr-defined]
        accepted = inspect.signature(upload_file).parameters
        kwargs: dict[str, object] = {"upload_name": spec.upload_name}
        if "progress_callback" in accepted:
            kwargs["progress_callback"] = progress
        if "cancel_requested" in accepted:
            kwargs["cancel_requested"] = None
        if "account_id" in accepted:
            kwargs["account_id"] = spec.account_id
        try:
            return upload_file(spec.parent_id, spec.local_path, **kwargs)  # type: ignore[no-any-return]
        except FileBrowserLoginRequiredError as exc:
            raise UploadLoginRequiredError(str(exc)) from exc

    def _dispatch_upload_event(self, event: UploadTaskEvent) -> None:
        self.upload_events.append(event)
        if self.upload_event_callback is not None:
            self.upload_event_callback(event)

    def set_upload_event_callback(
        self, callback: Callable[[UploadTaskEvent], None] | None
    ) -> None:
        self.upload_event_callback = callback

    def submit_upload(
        self,
        parent_id: str,
        local_path: Path,
        upload_name: str | None = None,
        *,
        task_id: str | None = None,
    ) -> str:
        session_id = make_upload_task_id(
            parent_id, local_path, upload_name, account_id=self._upload_account_id
        )
        return self._upload_engine.submit(
            UploadTaskSpec(
                task_id=task_id or session_id,
                parent_id=parent_id,
                local_path=local_path,
                upload_name=upload_name,
                account_id=self._upload_account_id,
                upload_task_id=session_id,
            )
        )

    def pause_upload(self, task_id: str) -> bool:
        return self._upload_engine.pause(task_id)

    def resume_upload(self, task_id: str) -> bool:
        return self._upload_engine.resume(task_id)

    def cancel_upload(self, task_id: str, *, cleanup: bool = True) -> bool:
        return self._upload_engine.cancel(task_id, cleanup=cleanup)

    def discard_upload_task(self, task_id: str) -> bool:
        return self._upload_engine.discard(task_id) is not None

    def remove_upload_task(self, task_id: str, *, timeout: float = 5.0) -> bool:
        if self._upload_engine.discard(task_id) is None:
            self._upload_engine.cancel(task_id, cleanup=True)
            if self._upload_engine.has_worker(task_id) and not self._upload_engine.wait_worker_exit(
                task_id, timeout
            ):
                return False
            if self._upload_engine.discard(task_id) is None and self._upload_engine.has_worker(
                task_id
            ):
                return False
        return task_id not in {record.task_id for record in self._upload_engine.records()}

    def discard_upload_sessions(self, task_ids: object) -> None:
        """Test double: no persistent upload store, so this is a no-op."""
        return None

    def upload_records(self) -> tuple[UploadTaskSnapshot, ...]:
        return self._upload_engine.records()

    def close_uploads(self, *, wait: bool = True) -> tuple[str, ...]:
        return self._upload_engine.close(wait=wait)
