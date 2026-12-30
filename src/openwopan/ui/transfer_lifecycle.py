"""Transfer record lifecycle: add/update/remove, lookup, and persistence.

The mixin keeps the public backing-list objects stable (mutated in place) and
talks to the render layer only through the hooks declared for type checking.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer
from qfluentwidgets import TableWidget

from openwopan.tasks.transfer_rate import TransferRateEstimator
from openwopan.tasks.transfer_record import TransferKey
from openwopan.tasks.transfer_record import (
    TransferRecord as _TransferRecord,
)
from openwopan.tasks.transfer_record import (
    TransferRecordPersistence as _TransferRecordPersistence,
)
from openwopan.ui.transfer_records import TransferRecordCollection, apply_update

LOGGER = logging.getLogger(__name__)


class TransferLifecycleMixin:
    """Record mutation and history persistence for ``TransferInterface``."""

    if TYPE_CHECKING:
        SAMPLING_STATUSES: frozenset[str]
        _upload: TransferRecordCollection
        _download: TransferRecordCollection
        _current_account_id: str
        _speed_estimators: dict[tuple[str, str], TransferRateEstimator]
        _persistence: _TransferRecordPersistence | None
        _persist_dirty: set[tuple[str, str]]
        _persist_timer: QTimer
        _structure_dirty: set[str]
        _progress_dirty: dict[str, set[TransferKey]]
        download_table: TableWidget

        def _render_direction(self, direction: str) -> None: ...

        def flush_progress_render(self) -> None: ...

        def _schedule_progress_render(self, direction: str) -> None: ...

        def _discard_pending_progress(self, direction: str) -> None: ...

        def _ensure_speed_sampler(self) -> None: ...

        def _filtered_download_records(self) -> list[_TransferRecord]: ...

    def add_upload_record(
        self, record: _TransferRecord, *, render: bool = True, persist: bool = True
    ) -> None:
        """Add or replace an upload task row."""
        self._add_record("upload", record, render=render, persist=persist)

    def add_download_record(
        self, record: _TransferRecord, *, render: bool = True, persist: bool = True
    ) -> None:
        """Add or replace a download task row."""
        self._add_record("download", record, render=render, persist=persist)

    def _add_record(
        self, direction: str, record: _TransferRecord, *, render: bool, persist: bool
    ) -> None:
        self._on_record_added(direction, record)
        collection = self._upload if direction == "upload" else self._download
        collection.upsert(record)
        self._structure_dirty.add(direction)
        if persist:
            self._save_record(record)
        if render:
            self.flush_progress_render()
            self._render_direction(direction)

    def _on_record_added(self, direction: str, record: _TransferRecord) -> None:
        """Reset speed state for a (re-)added record; recovered tasks re-baseline."""
        self._speed_estimators.pop((direction, record.task_id), None)
        if record.status in self.SAMPLING_STATUSES:
            self._ensure_speed_sampler()

    def update_record(
        self,
        direction: str,
        task_id: str,
        *,
        status: str | None = None,
        bytes_done: int | None = None,
        total_bytes: int | None = None,
        active_connections: int | None = None,
        max_connections: int | None = None,
        can_resume: bool | None = None,
        error: str | None = None,
        generation: int | None = None,
        account_id: str | None = None,
    ) -> bool:
        """Update a visible transfer record; stale ordered updates are dropped.

        Returns True only when the row changed. ``account_id`` pins the lookup
        to one account (a late event from a previous session cannot touch
        another account's row); ``generation`` binds a callback to its
        execution and fails closed on a retried row when omitted.
        """
        record = (
            self._find_account_record(direction, task_id, account_id)
            if account_id is not None
            else self._find_record(direction, task_id)
        )
        if record is None:
            return False
        outcome = apply_update(
            record,
            status=status,
            bytes_done=bytes_done,
            total_bytes=total_bytes,
            active_connections=active_connections,
            max_connections=max_connections,
            can_resume=can_resume,
            error=error,
            generation=generation,
        )
        if outcome is None:
            return False
        record.updated_at = time.monotonic()
        record.updated_at_epoch = time.time()
        if outcome.terminal:
            self._speed_estimators.pop((direction, task_id), None)
            record.speed_bps = 0.0
            record.active_connections = 0
        elif outcome.status_changed:
            # Status transition (pause/resume/waiting/...): re-baseline so the
            # paused or transitional span is never counted into a new rate.
            estimator = self._speed_estimators.get((direction, task_id))
            if estimator is not None:
                estimator.reset()
            record.speed_bps = 0.0
            if record.status in self.SAMPLING_STATUSES:
                self._ensure_speed_sampler()
        if outcome.terminal:
            self._discard_pending_progress(direction)
            self._save_record(record)
            self._render_direction(direction)
        elif outcome.progress_only:
            self._progress_dirty[direction].add(record.key)
            self._mark_record_progress_dirty(direction, task_id)
            self._schedule_progress_render(direction)
        else:
            self._discard_pending_progress(direction)
            self._save_record(record)
            self._render_direction(direction)
        return True

    def remove_records(
        self,
        direction: str,
        task_ids: set[str],
        *,
        account_id: str | None = None,
        persist: bool = True,
    ) -> None:
        """Remove task rows by id; ``account_id`` keeps a same-id row of another account."""
        if task_ids:
            # 审计日志：历史上传输列表曾出现整表行无端消失且无法溯源，
            # 所有删除入口现在都留痕（方向/数量/样本 id）。
            LOGGER.info(
                "transfer.records.remove direction=%s count=%s ids_sample=%s",
                direction,
                len(task_ids),
                sorted(task_ids)[:5],
            )
        collection = self._upload if direction == "upload" else self._download
        collection.remove(task_ids, account_id)
        self._structure_dirty.add(direction)
        self.flush_progress_render()
        self._render_direction(direction)
        if account_id is None:
            for task_id in task_ids:
                self._speed_estimators.pop((direction, task_id), None)
                self._persist_dirty.discard((direction, task_id))
            if persist and self._persistence is not None:
                self._persistence.delete_records(direction, task_ids)
            return
        # Account-scoped removal still reaches persistence, which keys rows by
        # (direction, task id) only; the latest writer owns the shared row.
        remaining = {
            record.task_id for record in collection.records if record.task_id in task_ids
        }
        purge_ids = task_ids - remaining
        for task_id in purge_ids:
            self._speed_estimators.pop((direction, task_id), None)
            self._persist_dirty.discard((direction, task_id))
        if persist and purge_ids and self._persistence is not None:
            self._persistence.delete_records(direction, purge_ids)

    def rekey_upload_record(self, task_id: str, new_task_id: str) -> bool:
        """Move one upload row to a new engine task id, keeping its position."""
        record = self._find_record("upload", task_id)
        if record is None:
            return False
        self._speed_estimators.pop(("upload", task_id), None)
        self._persist_dirty.discard(("upload", task_id))
        self._upload.rekey(record, new_task_id)
        self._structure_dirty.add("upload")
        if self._persistence is not None:
            self._persistence.delete_records("upload", [task_id])
            self._save_record(record)
        self.flush_progress_render()
        self._render_direction("upload")
        return True

    def active_download_folder(self) -> Path | None:
        """Return selected download folder or the latest download folder."""
        visible = self._filtered_download_records()
        row = self.download_table.currentRow()
        if 0 <= row < len(visible) and visible[row].target_path is not None:
            return visible[row].target_path.parent
        for record in reversed(self._download.records):
            if record.target_path is not None:
                return record.target_path.parent
        return None

    def clear_session_records(self, keep_account_id: str | None) -> dict[str, set[str]]:
        """Drop in-memory rows not owned by ``keep_account_id``; DB history untouched."""
        removed: dict[str, set[str]] = {"upload": set(), "download": set()}
        for direction, collection in (
            ("upload", self._upload),
            ("download", self._download),
        ):
            dropped = collection.retain_account(keep_account_id)
            ids = {record.task_id for record in dropped}
            removed[direction] = ids
            if not ids:
                continue
            for record in dropped:
                self._speed_estimators.pop((direction, record.task_id), None)
                self._persist_dirty.discard((direction, record.task_id))
            self._progress_dirty[direction].clear()
            self._discard_pending_progress(direction)
            self._structure_dirty.add(direction)
        if keep_account_id is None:
            self._speed_estimators.clear()
        if not self._persist_dirty:
            self._persist_timer.stop()
        for direction in ("upload", "download"):
            if removed[direction]:
                self._render_direction(direction)
        return removed

    def _find_record(self, direction: str, task_id: str) -> _TransferRecord | None:
        collection = self._upload if direction == "upload" else self._download
        return collection.find(
            task_id, self._current_account_id, scoped=bool(self._current_account_id)
        )

    def _find_account_record(
        self, direction: str, task_id: str, account_id: str
    ) -> _TransferRecord | None:
        """Exact identity lookup: same task id under another account is a different row."""
        collection = self._upload if direction == "upload" else self._download
        return collection.find_account(task_id, account_id)

    # -- persistence -------------------------------------------------------

    def _save_record(self, record: _TransferRecord) -> None:
        """Write one full record row through the persistence boundary (best-effort)."""
        self._persist_dirty.discard((record.direction, record.task_id))
        if self._persistence is not None:
            self._persistence.save_record(record)

    def _mark_record_progress_dirty(self, direction: str, task_id: str) -> None:
        """Queue one progress-only write behind the 2-second persistence tick."""
        if self._persistence is None:
            return
        self._persist_dirty.add((direction, task_id))
        if not self._persist_timer.isActive():
            self._persist_timer.start()

    def _flush_pending_record_persist(self) -> None:
        """Write every pending progress-only row through the persistence boundary."""
        if not self._persist_dirty:
            self._persist_timer.stop()
            return
        pending = tuple(self._persist_dirty)
        self._persist_dirty.clear()
        for direction, task_id in pending:
            record = self._find_record(direction, task_id)
            # A removed record's row is already deleted from the database by
            # remove_records; a late flush must not resurrect it.
            if record is None or self._persistence is None:
                continue
            self._persistence.update_record_progress(
                direction,
                task_id,
                bytes_done=record.bytes_done,
                active_connections=record.active_connections,
                updated_at=record.updated_at_epoch,
            )
        if not self._persist_dirty:
            self._persist_timer.stop()

    def stop_record_persistence_tick(self) -> None:
        """Stop the progress tick and enqueue pending progress without waiting."""
        self._persist_timer.stop()
        self._flush_pending_record_persist()

    def stop_record_persistence(self) -> None:
        """Flush pending progress writes and stop the tick; called on window close."""
        self.stop_record_persistence_tick()
        # The adapter bounds the wait (2 s) and logs a timeout instead of
        # blocking exit; a clean exit must not silently drop the last batch.
        flush = getattr(self._persistence, "flush", None)
        if callable(flush):
            flush()
