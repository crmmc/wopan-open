"""Thread-pool plumbing for upload tasks (no Qt, no engine policy)."""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Executor, Future

from openwopan.tasks.upload_control import UploadControl

# 与设置上限一致：物理线程池容量覆盖 AppSettings.max_concurrent_uploads 的最大值。
MAX_PHYSICAL_CONCURRENT_UPLOADS = 5

UploadBody = Callable[[UploadControl], object]
FinishedCallback = Callable[[str, UploadControl, Future], None]


class UploadRunner:
    """Runs task bodies on a bounded pool and reports completion by task id."""

    def __init__(
        self,
        *,
        capacity: int,
        on_finished: FinishedCallback,
        executor: Executor | None = None,
    ) -> None:
        self._pool_size = max(capacity, MAX_PHYSICAL_CONCURRENT_UPLOADS)
        self._on_finished = on_finished
        self._pool = executor or _DaemonPool(self._pool_size)
        self._lock = threading.Lock()
        self._active: set[str] = set()
        self._futures: dict[str, Future] = {}

    @property
    def capacity(self) -> int:
        return self._pool_size

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def active_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._active))

    def start(self, task_id: str, control: UploadControl, body: UploadBody) -> bool:
        """Start one body; False when the pool already shut down."""
        future: Future[object] = Future()
        with self._lock:
            self._active.add(task_id)
            self._futures[task_id] = future
        try:
            self._submit(future, control, body)
        except RuntimeError:
            # Pool already shut down (close raced this start): cancel quietly.
            with self._lock:
                self._active.discard(task_id)
                self._futures.pop(task_id, None)
            future.cancel()
            return False
        future.add_done_callback(lambda done: self._complete(task_id, control, done))
        return True

    def cancel_pending(self, task_id: str) -> bool:
        """Cancel a body that has not started yet; False if it is running.

        A queued body (pool full, deferred executor) can be dropped outright:
        cancelling its future makes the done callback fire at once, so the
        engine releases the slot and registration without waiting for a worker.
        """
        with self._lock:
            future = self._futures.get(task_id)
        if future is None or not future.cancel():
            return False
        return True

    def shutdown(self, *, wait: bool) -> None:
        """Stop the pool; ``wait`` joins without a timeout (internal/tests only)."""
        if isinstance(self._pool, _DaemonPool):
            self._pool.shutdown(wait=wait)
            return
        self._pool.shutdown(wait=wait, cancel_futures=True)

    def join_live(self, *, timeout: float) -> tuple[str, ...]:
        """Wait bounded for live bodies; return the ids still running."""
        deadline = time.monotonic() + timeout
        while self.active_count() > 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        if isinstance(self._pool, _DaemonPool):
            self._pool.stop_accepting()
            remaining = max(0.0, deadline - time.monotonic())
            self._pool.join_threads(remaining)
        return self.active_ids()

    def _submit(self, future: Future, control: UploadControl, body: UploadBody) -> None:
        if isinstance(self._pool, _DaemonPool):
            self._pool.submit(future, control, body)
            return
        self._pool.submit(_run_into, future, control, body)

    def _complete(self, task_id: str, control: UploadControl, future: Future) -> None:
        # Release the slot before the engine callback so its queue refill sees
        # the freed capacity; the callback runs with the runner's bookkeeping
        # already settled.
        with self._lock:
            self._active.discard(task_id)
            self._futures.pop(task_id, None)
        self._on_finished(task_id, control, future)


class _DaemonPool:
    """Bounded worker pool whose threads never block interpreter exit.

    ``ThreadPoolExecutor`` joins its non-daemon workers at interpreter exit
    with no timeout; a network read that never returns (the product client
    uses ``read=None``) would then hang application exit. Upload workers are
    daemon threads, matching the previous QThread behavior of abandoning a
    stuck worker after the join timeout.
    """

    def __init__(self, size: int) -> None:
        self._queue: queue.Queue[tuple[Future, UploadControl, UploadBody] | None] = queue.Queue()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._size = size
        self._shutdown = False
        self._started = 0

    def submit(self, future: Future, control: UploadControl, body: UploadBody) -> None:
        with self._lock:
            if self._shutdown:
                raise RuntimeError("upload pool is shut down")
            if self._started < self._size:
                self._started += 1
                thread = threading.Thread(
                    target=self._work, name=f"upload-worker-{self._started}", daemon=True
                )
                self._threads.append(thread)
                thread.start()
        self._queue.put((future, control, body))

    def shutdown(self, *, wait: bool) -> None:
        if wait:
            self.stop_accepting()
            self.join_threads(None)
            return
        self.stop_accepting()

    def stop_accepting(self) -> None:
        """Send one stop token per worker; idempotent across repeated calls."""
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            threads = list(self._threads)
        for _ in threads:
            self._queue.put(None)

    def join_threads(self, timeout: float | None) -> None:
        """Join workers; ``timeout`` bounds the whole join, None waits forever."""
        with self._lock:
            threads = list(self._threads)
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in threads:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)

    def _work(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            future, control, body = item
            if future.set_running_or_notify_cancel() is False:
                continue
            try:
                future.set_result(body(control))
            except BaseException as exc:  # noqa: BLE001 - executor boundary
                future.set_exception(exc)


def _run_into(future: Future, control: UploadControl, body: UploadBody) -> None:
    """Adapter for injected ``concurrent.futures`` executors (tests)."""
    if future.set_running_or_notify_cancel() is False:
        return
    try:
        future.set_result(body(control))
    except BaseException as exc:  # noqa: BLE001 - executor boundary
        future.set_exception(exc)
