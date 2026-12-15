"""App-layer adapter between domain transfer records and the SQLite history store.

The adapter implements the :class:`TransferRecordPersistence` protocol
(defined in ``openwopan.tasks.transfer_record`` without Qt dependencies) and
converts ``TransferRecord`` models to and from ``TransferRecordRow`` storage
rows. Writes go through a :class:`TransferHistoryWriter` — a serialized
background writer that commits each drained batch in one transaction — so a
burst of progress updates costs one GUI-thread enqueue each instead of one
synchronous SQLite commit each.

Structural writes (add, status transition, terminal, delete) are enqueued like
any other write. ``await_structural_writes`` selects whether the caller then
waits for the commit:

- ``True`` (default): the call returns only after its row is committed. Suited
  to worker-thread callers and to tests that assert durable state right after
  the call.
- ``False``: the call returns immediately after enqueueing. The window uses
  this because its structural writes run on the GUI thread — with a slow disk
  the default wait would block the GUI for up to the flush timeout, violating
  the "slow writes never block the GUI" contract. Durability is then
  guaranteed at the next ``flush()`` (window close) or read.

Progress-only updates are always enqueued and coalesced per task. Reads stay
synchronous (they run on worker threads) after draining pending writes, so a
caller always observes its own committed writes.

All database failures degrade to in-memory state with an exception-level log:
the transfer center keeps working even when the database is unusable, and the
main window never sees a persistence error. ``flush()`` reports whether queued
writes were committed, so shutdown never claims a false success.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path

from openwopan.app.transfer_history_writer import (
    DEFAULT_FLUSH_TIMEOUT_SECONDS,
    TransferHistoryWriter,
)
from openwopan.storage.transfer_records import (
    TRANSFER_RECORD_RETENTION_DAYS,
    TransferRecordRow,
    TransferRecordStore,
)
from openwopan.tasks.transfer_record import TransferRecord

LOGGER = logging.getLogger(__name__)
_SECONDS_PER_DAY = 86400.0


class TransferHistoryAdapter:
    """Best-effort persistence boundary for transfer records."""

    def __init__(
        self,
        store: TransferRecordStore,
        *,
        writer: TransferHistoryWriter | None = None,
        await_structural_writes: bool = True,
    ) -> None:
        self._store: TransferRecordStore | None = store
        self._writer: TransferHistoryWriter | None = None
        # GUI callers pass False: never block the GUI thread on the disk.
        self._await_structural_writes = await_structural_writes
        try:
            store.open()
        except (sqlite3.Error, OSError):
            LOGGER.exception("transfer_history.store.open_failed")
            self._store = None
            return
        self._writer = writer or TransferHistoryWriter(store)

    def save_record(self, record: TransferRecord) -> None:
        """Enqueue one full-row upsert; waits for the commit only in awaiting mode."""
        writer = self._writer
        if writer is None:
            return
        writer.save(_to_row(record))
        if self._await_structural_writes and not writer.wait_idle():
            LOGGER.error(
                "transfer_history.save.failed direction=%s task_id=%s error=%s",
                record.direction,
                record.task_id,
                writer.last_error,
            )

    def update_record_progress(
        self,
        direction: str,
        task_id: str,
        *,
        bytes_done: int,
        active_connections: int,
        updated_at: float,
    ) -> None:
        """Queue a progress-only update; a no-op when the row was deleted."""
        writer = self._writer
        if writer is None:
            return
        if not writer.progress(
            direction,
            task_id,
            bytes_done=bytes_done,
            active_connections=active_connections,
            updated_at=updated_at,
        ):
            LOGGER.debug(
                "transfer_history.progress.dropped_after_delete direction=%s task_id=%s",
                direction,
                task_id,
            )

    def delete_records(self, direction: str, task_ids: Iterable[str]) -> None:
        """Enqueue deletion by (direction, task id); waits only in awaiting mode."""
        ids = [task_id for task_id in task_ids if task_id]
        writer = self._writer
        if writer is None or not ids:
            return
        writer.delete(direction, ids)
        if self._await_structural_writes and not writer.wait_idle():
            LOGGER.error(
                "transfer_history.delete.failed direction=%s count=%d error=%s",
                direction,
                len(ids),
                writer.last_error,
            )

    @property
    def last_error(self) -> str:
        """Most recent batch failure (``""`` when every batch committed)."""
        writer = self._writer
        return "" if writer is None else writer.last_error

    def flush(self, timeout: float = DEFAULT_FLUSH_TIMEOUT_SECONDS) -> bool:
        """Commit every write queued so far; False on timeout or batch failure."""
        writer = self._writer
        if writer is None:
            return True
        succeeded = writer.wait_idle(timeout)
        if not succeeded:
            LOGGER.warning("transfer_history.flush.failed error=%s", writer.last_error)
        return succeeded

    def load_history(self) -> tuple[TransferRecord, ...]:
        """Load all persisted rows as display-only records ordered by update time."""
        if self._store is None:
            return ()
        self.flush()
        try:
            rows = self._store.load_all()
        except (sqlite3.Error, OSError):
            LOGGER.exception("transfer_history.load.failed")
            return ()
        return tuple(_to_record(row) for row in rows)

    def purge_stale_records(
        self, max_age_days: int = TRANSFER_RECORD_RETENTION_DAYS
    ) -> tuple[tuple[str, str], ...]:
        """Delete retention-expired terminal rows; return their (direction, task_id) keys.

        Failures degrade to a no-op with an exception-level log, matching the
        other adapter methods: the caller (startup purge flow) only uses the
        returned keys to chain linked upload-session cleanup.
        """
        if self._store is None:
            return ()
        cutoff = time.time() - max_age_days * _SECONDS_PER_DAY
        self.flush()
        try:
            return tuple(self._store.purge_stale(cutoff))
        except (sqlite3.Error, OSError):
            LOGGER.exception("transfer_history.purge.failed")
            return ()


def _to_row(record: TransferRecord) -> TransferRecordRow:
    """Project a transfer record onto a storage row (no URL or credential fields exist)."""
    return TransferRecordRow(
        direction=record.direction,
        task_id=record.task_id,
        name=record.name,
        size=record.size,
        local_path=str(record.target_path) if record.target_path is not None else None,
        status=record.status,
        bytes_done=record.bytes_done,
        total_bytes=record.total_bytes,
        error=record.error,
        active_connections=record.active_connections,
        max_connections=record.max_connections,
        upload_parent_id=record.upload_parent_id,
        upload_name=record.upload_name,
        upload_retryable=record.upload_retryable,
        created_at=record.created_at_epoch,
        updated_at=record.updated_at_epoch,
    )


def _to_record(row: TransferRecordRow) -> TransferRecord:
    """Rebuild a display-only record; runtime state resets (speed, connections)."""
    return TransferRecord(
        task_id=row.task_id,
        direction=row.direction,
        name=row.name,
        size=row.size,
        target_path=Path(row.local_path) if row.local_path is not None else None,
        status=row.status,
        bytes_done=row.bytes_done,
        total_bytes=row.total_bytes,
        speed_bps=0.0,
        active_connections=0,
        max_connections=row.max_connections,
        can_resume=False,
        error=row.error,
        upload_parent_id=row.upload_parent_id,
        upload_name=row.upload_name,
        upload_retryable=row.upload_retryable,
        created_at_epoch=row.created_at,
        updated_at_epoch=row.updated_at,
    )
