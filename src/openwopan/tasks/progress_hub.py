"""Coalesces high-frequency transfer progress before it reaches the GUI.

Part workers and upload loops can report progress hundreds of times per
second (T06 AC1: 400 changes/second across both directions). Handing every
change to the GUI queues thousands of events behind the window's coalesced
renderer. This hub keeps at most one pending progress snapshot per task and
delivers all dirty tasks as one batch on a single global ~100 ms cadence, so
the GUI observes at most ten progress batches per second in total.

Status transitions bypass the cadence: they are appended to an ordered queue,
wake the worker immediately, and discard that task's pending progress. A
status therefore never waits for the next sampling tick and a stale progress
frame can never arrive after it.

Pure threading: no Qt, no I/O. Callbacks run on the hub's worker thread; the
owner marshals them to the GUI thread (the window re-emits a Qt signal).
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

LOGGER = logging.getLogger(__name__)

PROGRESS_BATCH_INTERVAL_SECONDS = 0.1
_CLOSE_JOIN_TIMEOUT_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class ProgressSnapshot:
    """One task's latest progress or status at submission time.

    ``version`` orders submissions of the same ``(direction, task_id)`` key;
    an older version never replaces a newer one. Unversioned snapshots use the
    default ``0`` and are accepted in arrival order. ``terminal`` marks a
    status after which ordinary progress is rejected until a new non-terminal
    status arrives (resume/retry). ``payload`` is opaque to the hub: the owner
    stores the original domain event and delivers it unchanged.
    """

    direction: str
    task_id: str
    bytes_done: int
    total_bytes: int | None = None
    active_connections: int = 0
    version: int = 0
    status: str | None = None
    error: str = ""
    terminal: bool = False
    payload: object | None = None


ProgressBatchCallback = Callable[[list[ProgressSnapshot]], None]
StatusCallback = Callable[[ProgressSnapshot], None]


class ProgressHub:
    """Single worker, single condition variable, one global batch cadence."""

    def __init__(
        self,
        on_progress_batch: ProgressBatchCallback,
        on_status: StatusCallback,
        *,
        interval_seconds: float = PROGRESS_BATCH_INTERVAL_SECONDS,
    ) -> None:
        self._on_progress_batch = on_progress_batch
        self._on_status = on_status
        self._interval_seconds = interval_seconds
        self._condition = threading.Condition()
        self._pending: dict[tuple[str, str], ProgressSnapshot] = {}
        self._status_queue: deque[ProgressSnapshot] = deque()
        self._versions: dict[tuple[str, str], int] = {}
        self._terminal: set[tuple[str, str]] = set()
        # Monotonic deadline of the next batch; ``math.inf`` means idle (no
        # pending progress). Armed on the first pending submit, advanced under
        # the same lock a batch is taken, so batches never come closer than
        # one interval no matter how the callbacks block.
        self._next_tick_at = math.inf
        self._thread: threading.Thread | None = None
        self._closed = False

    def submit_progress(self, snapshot: ProgressSnapshot) -> None:
        """Keep only the newest pending progress for the snapshot's task."""
        key = (snapshot.direction, snapshot.task_id)
        with self._condition:
            if self._closed or key in self._terminal:
                return
            if snapshot.version < self._versions.get(key, 0):
                return
            self._versions[key] = snapshot.version
            self._pending[key] = snapshot
            if self._next_tick_at == math.inf:
                self._next_tick_at = time.monotonic() + self._interval_seconds
                self._ensure_thread_locked()
                self._condition.notify()

    def submit_status(self, snapshot: ProgressSnapshot) -> None:
        """Queue an ordered status and drop that task's pending progress.

        Statuses are never version-rejected: both engines emit one task's
        events in order under their own lock, so a status that reaches the
        hub is genuine; dropping it would lose a transition. It instead
        advances the key's version high-water mark, so any older progress
        still in flight is rejected afterwards.
        """
        key = (snapshot.direction, snapshot.task_id)
        with self._condition:
            if self._closed:
                return
            self._versions[key] = max(self._versions.get(key, 0), snapshot.version)
            self._pending.pop(key, None)
            if snapshot.terminal:
                self._terminal.add(key)
            else:
                # Resume/retry after a terminal state re-opens ordinary progress.
                self._terminal.discard(key)
            self._status_queue.append(snapshot)
            self._ensure_thread_locked()
            self._condition.notify()

    def pending_count(self) -> int:
        """Number of tasks with a progress snapshot waiting for the next batch."""
        with self._condition:
            return len(self._pending)

    def close(self, *, wait: bool = True) -> None:
        """Stop the worker and discard undelivered snapshots; idempotent.

        ``wait=False`` only wakes the worker and returns; the daemon thread
        exits on its own once any in-flight callback returns. The window's
        close path uses that so the GUI thread never joins.
        """
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._pending.clear()
            self._status_queue.clear()
            self._next_tick_at = math.inf
            self._condition.notify_all()
            thread = self._thread
        if not wait or thread is None or thread is threading.current_thread():
            return
        thread.join(_CLOSE_JOIN_TIMEOUT_SECONDS)

    def _ensure_thread_locked(self) -> None:
        if self._thread is not None or self._closed:
            return
        self._thread = threading.Thread(target=self._run, name="progress-hub", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            status_snapshot: ProgressSnapshot | None = None
            batch: list[ProgressSnapshot] = []
            with self._condition:
                while True:
                    if self._closed:
                        return
                    if self._status_queue:
                        status_snapshot = self._status_queue.popleft()
                        break
                    if not self._pending:
                        self._next_tick_at = math.inf
                        self._condition.wait()
                        continue
                    now = time.monotonic()
                    remaining = self._next_tick_at - now
                    if remaining <= 0:
                        batch = list(self._pending.values())
                        self._pending.clear()
                        self._next_tick_at = now + self._interval_seconds
                        break
                    self._condition.wait(remaining)
            if status_snapshot is not None:
                self._invoke(self._on_status, status_snapshot)
                continue
            self._invoke(self._on_progress_batch, batch)

    @staticmethod
    def _invoke[T](callback: Callable[[T], None], value: T) -> None:
        try:
            callback(value)
        except Exception:  # noqa: BLE001 - a sink must not kill the hub thread
            LOGGER.exception("progress_hub.callback_failed")
