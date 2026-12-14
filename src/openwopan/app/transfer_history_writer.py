"""Single serialized batch writer for transfer-history rows.

The GUI thread only enqueues: full-row upserts (structural/terminal changes),
progress-only updates (coalesced per task), and deletes. One worker thread at a
time drains the queue and commits each drained batch in a single transaction
(``TransferRecordStore.apply_batch``). Serial order is the enqueue order, so a
delete can never be overtaken by an earlier queued update, and a failed batch
leaves the last confirmed rows readable instead of a half-applied success.

The worker starts on the first queued operation and exits when the queue is
empty, so idle periods (and test suites) hold no thread. Starting a worker and
enqueueing happen under the same condition lock, and the worker only exits
after its last commit, so two drainers never overlap.

Every queued operation and every flush barrier carries a monotonically
increasing sequence number. A barrier reports failure when any batch containing
operations enqueued after the previous barrier failed. This is race-free: the
failure may be recorded before or after the caller enters ``wait_idle`` and is
still attributed to exactly the operations the caller is waiting for. A failed
flush therefore never claims a false success.

Deletion is final for progress updates: a ``delete`` marks its
(direction, task id) keys, late progress is dropped at enqueue time, and only
an explicit full-row ``save`` (a deliberate recreate, e.g. the live record
re-upserting after the startup conflict rule drops its stale restored row)
lifts the mark.

This writer owns the history table only. Download part checkpoints
(``DownloadTaskStore``) and upload session states (``UploadTaskStore``) keep
writing through their existing paths.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field

from openwopan.storage.transfer_record_batches import (
    BatchDelete,
    BatchProgress,
    BatchUpsert,
    TransferRecordOperation,
)
from openwopan.storage.transfer_records import TransferRecordRow, TransferRecordStore

LOGGER = logging.getLogger(__name__)
DEFAULT_FLUSH_TIMEOUT_SECONDS = 2.0


@dataclass(slots=True)
class _QueuedOperation:
    """One operation plus the sequence number it was enqueued at.

    Coalescing replaces ``operation`` but keeps ``sequence``: the replacement
    stands for work that was requested no later than the original slot, so a
    failure of the replacement must still fail every later barrier.
    """

    sequence: int
    operation: TransferRecordOperation


@dataclass(slots=True)
class _FlushBarrier:
    """Queue marker: report whether the operations before it committed."""

    sequence: int
    previous_barrier_sequence: int
    event: threading.Event = field(default_factory=threading.Event)
    succeeded: bool = False


class TransferHistoryWriter:
    """Ordered, batched, best-effort writer for transfer-history rows.

    The writer never raises to callers: a batch failure is logged and surfaced
    through :attr:`last_error` / :meth:`wait_idle`, and the in-memory UI state
    is never rolled back by a persistence problem.
    """

    def __init__(
        self,
        store: TransferRecordStore,
        *,
        thread_name: str = "transfer-history-writer",
    ) -> None:
        self._store = store
        self._thread_name = thread_name
        self._condition = threading.Condition()
        self._queue: list[_QueuedOperation | _FlushBarrier] = []
        self._thread: threading.Thread | None = None
        self._next_sequence = 1
        self._last_barrier_sequence = 0
        self._last_failure_sequence = 0
        self._last_error = ""
        self._batches_committed = 0
        self._operations_committed = 0
        # Pending coalesced progress per task: a burst keeps only its latest
        # values. The value is the queued entry a newer update mutates in place.
        self._progress_positions: dict[tuple[str, str], _QueuedOperation] = {}
        # Keys whose row was deleted; progress for them is dropped until an
        # explicit full-row save recreates the row. Tombstones live for the
        # process lifetime: a late callback for a deleted task may arrive at
        # any time, and keeping the mark is what makes resurrection impossible.
        self._deleted: set[tuple[str, str]] = set()

    @property
    def last_error(self) -> str:
        """Most recent batch failure (``""`` when every batch committed)."""
        with self._condition:
            return self._last_error

    @property
    def batches_committed(self) -> int:
        """Number of transactions committed so far (diagnostics/tests)."""
        with self._condition:
            return self._batches_committed

    @property
    def operations_committed(self) -> int:
        """Number of individual operations covered by committed batches."""
        with self._condition:
            return self._operations_committed

    @property
    def thread_name(self) -> str:
        """Name given to every writer thread (diagnostics/tests)."""
        return self._thread_name

    def save(self, row: TransferRecordRow) -> None:
        """Queue one full-row upsert; an explicit save also lifts a delete mark.

        This only inserts/updates — it never deletes — so it cannot remove a
        row the user deleted. Lifting the tombstone is reserved for callers
        that *recreate* a row after an explicit delete (the window's live
        record re-upserting after the startup conflict rule drops a stale
        restored row). Progress-only writers never call this.
        """
        key = (row.direction, row.task_id)
        with self._condition:
            self._deleted.discard(key)
            self._progress_positions.pop(key, None)
            self._enqueue_locked(BatchUpsert(row))

    def progress(
        self,
        direction: str,
        task_id: str,
        *,
        bytes_done: int,
        active_connections: int,
        updated_at: float,
    ) -> bool:
        """Queue a progress-only update; returns False when it was dropped."""
        key = (direction, task_id)
        operation = BatchProgress(direction, task_id, bytes_done, active_connections, updated_at)
        with self._condition:
            if key in self._deleted:
                return False
            queued = self._progress_positions.get(key)
            if queued is None:
                self._progress_positions[key] = self._enqueue_locked(operation)
            else:
                queued.operation = operation
            return True

    def delete(self, direction: str, task_ids: Iterable[str]) -> None:
        """Queue a delete and mark its keys so later progress cannot resurrect them."""
        ids = tuple(task_id for task_id in task_ids if task_id)
        if not ids:
            return
        with self._condition:
            for task_id in ids:
                key = (direction, task_id)
                self._deleted.add(key)
                self._progress_positions.pop(key, None)
            self._enqueue_locked(BatchDelete(direction, ids))

    def wait_idle(self, timeout: float = DEFAULT_FLUSH_TIMEOUT_SECONDS) -> bool:
        """Wait until everything enqueued before this call is committed.

        Returns False on timeout, or when any batch enqueued since the previous
        barrier failed, so callers never report a false success. Reads keep
        serving the last confirmed rows either way.
        """
        with self._condition:
            if not self._queue and self._thread is None:
                # Nothing in flight: report any failure not yet surfaced by a
                # barrier, consuming it so it is reported exactly once.
                succeeded = self._last_failure_sequence <= self._last_barrier_sequence
                self._last_barrier_sequence = self._next_sequence - 1
                return succeeded
            barrier = _FlushBarrier(
                sequence=self._allocate_sequence_locked(),
                previous_barrier_sequence=self._last_barrier_sequence,
            )
            self._last_barrier_sequence = barrier.sequence
            self._queue.append(barrier)
            self._ensure_worker_locked()
        if not barrier.event.wait(timeout):
            LOGGER.warning("transfer_history.wait_idle.timeout seconds=%s", timeout)
            return False
        return barrier.succeeded

    def _allocate_sequence_locked(self) -> int:
        sequence = self._next_sequence
        self._next_sequence += 1
        return sequence

    def _enqueue_locked(self, operation: TransferRecordOperation) -> _QueuedOperation:
        queued = _QueuedOperation(self._allocate_sequence_locked(), operation)
        self._queue.append(queued)
        self._ensure_worker_locked()
        return queued

    def _ensure_worker_locked(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name=self._thread_name, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            with self._condition:
                if not self._queue:
                    self._thread = None
                    return
                items, self._queue = self._queue, []
                self._progress_positions.clear()
            batch: list[_QueuedOperation] = []
            for item in items:
                if isinstance(item, _FlushBarrier):
                    self._commit(batch)
                    batch = []
                    with self._condition:
                        item.succeeded = (
                            self._last_failure_sequence <= item.previous_barrier_sequence
                        )
                    item.event.set()
                    continue
                batch.append(item)
            self._commit(batch)

    def _commit(self, batch: list[_QueuedOperation]) -> None:
        if not batch:
            return
        try:
            applied = self._store.apply_batch([item.operation for item in batch])
        except Exception as error:  # noqa: BLE001 - the writer thread survives any store fault
            LOGGER.exception("transfer_history.batch.failed count=%d", len(batch))
            with self._condition:
                self._last_failure_sequence = max(
                    self._last_failure_sequence, batch[-1].sequence
                )
                self._last_error = f"{type(error).__name__}: {error}"
            return
        with self._condition:
            self._batches_committed += 1
            self._operations_committed += applied
        LOGGER.debug(
            "transfer_history.batch.committed count=%d thread=%s",
            applied,
            threading.current_thread().name,
        )
