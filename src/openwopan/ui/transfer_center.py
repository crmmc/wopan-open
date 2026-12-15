"""Transfer center: the public widget, render scheduling, and speed sampling.

Rendering lives in ``transfer_table``, record lifecycle in
``transfer_lifecycle``, GUI construction in ``transfer_page``, and batch/row
behavior in ``transfer_actions``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QWidget
from qfluentwidgets import BodyLabel, TableWidget

from openwopan.tasks.transfer_rate import TransferRateEstimator
from openwopan.tasks.transfer_record import TransferKey, TransferRecord
from openwopan.tasks.transfer_record import (
    TransferRecordPersistence as _TransferRecordPersistence,
)
from openwopan.ui.table_view import TableSortState
from openwopan.ui.transfer_actions import TransferActions
from openwopan.ui.transfer_page import TransferPage
from openwopan.ui.transfer_records import (
    ACTIVE_DOWNLOAD_STATUSES,
    ACTIVE_UPLOAD_STATUSES,
    DOWNLOAD_STATUS_FILTERS,
    UPLOAD_ACTIVE_FILTER_STATUSES,
    UPLOAD_STATUS_FILTERS,
    TransferRecordCollection,
    filter_records,
)
from openwopan.ui.transfer_table import TransferTableRenderer
from openwopan.ui.transfer_table import format_speed as _format_speed

__all__ = [
    "ACTIVE_DOWNLOAD_STATUSES",
    "ACTIVE_UPLOAD_STATUSES",
    "DOWNLOAD_STATUS_FILTERS",
    "TransferInterface",
    "UPLOAD_ACTIVE_FILTER_STATUSES",
    "UPLOAD_STATUS_FILTERS",
]


class TransferInterface(TransferPage):
    """Transfer center aligned with the sibling Fluent client."""

    PROGRESS_RENDER_INTERVAL_MS = 150
    SPEED_SAMPLE_INTERVAL_MS = 1000
    PROGRESS_PERSIST_INTERVAL_MS = 2000
    # Waiting/creating-dir/verifying/merging/paused/terminal tasks show no
    # active speed (R5).
    SAMPLING_STATUSES = frozenset({"上传中", "下载中"})

    remove_records_requested = Signal(str, object)
    open_download_folder_requested = Signal(object)
    pause_download_requested = Signal(str)
    resume_download_requested = Signal(str)
    cancel_download_requested = Signal(str)
    pause_uploads_requested = Signal(object)
    resume_uploads_requested = Signal(object)
    pause_downloads_requested = Signal(object)
    resume_downloads_requested = Signal(object)
    retry_upload_requested = Signal(object)
    # 目录准备/排队批次没有列表行（qB/传统网盘语义），取消入口走这个信号。
    folder_prepare_cancel_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        persistence: _TransferRecordPersistence | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("TransferInterface")
        self._upload = TransferRecordCollection()
        self._download = TransferRecordCollection()
        # The backing lists are mutated in place so this public attribute and
        # the indexed collection never diverge.
        self.upload_records: list[TransferRecord] = self._upload.records
        self.download_records: list[TransferRecord] = self._download.records
        self._current_account_id = ""
        self.upload_status_filter = "全部"
        self.download_status_filter = "全部"
        self._upload_sort_state = TableSortState()
        self._download_sort_state = TableSortState()
        self._active_direction = "download"
        self._pending_progress_directions: set[str] = set()
        self._progress_render_scheduled = False
        self._structure_dirty: set[str] = {"upload", "download"}
        self._progress_dirty: dict[str, set[TransferKey]] = {"upload": set(), "download": set()}
        # Batch render coalescing: >0 while batch_updates() is active.
        self._batch_depth = 0
        self._batch_render_directions: set[str] = set()
        self._renderers: dict[str, TransferTableRenderer] = {}
        self._speed_estimators: dict[tuple[str, str], TransferRateEstimator] = {}
        # Injectable for tests; must return a fresh TransferRateEstimator.
        self._new_speed_estimator: Callable[[], TransferRateEstimator] = TransferRateEstimator
        self._speed_sampler = QTimer(self)
        self._speed_sampler.setInterval(self.SPEED_SAMPLE_INTERVAL_MS)
        self._speed_sampler.timeout.connect(self._sample_speeds)
        # History persistence: progress-only writes coalesce behind a 2 s tick;
        # status/error/terminal/add/remove writes stay immediate (design.md 3).
        self._persistence = persistence
        self._persist_dirty: set[tuple[str, str]] = set()
        self._persist_timer = QTimer(self)
        self._persist_timer.setInterval(self.PROGRESS_PERSIST_INTERVAL_MS)
        self._persist_timer.timeout.connect(self._flush_pending_record_persist)
        self._actions = TransferActions(self, self)
        self._build_page()
        self._render_all()
        self._on_segment_changed("download")

    @property
    def current_account_id(self) -> str:
        return self._current_account_id

    @current_account_id.setter
    def current_account_id(self, account_id: str) -> None:
        self._current_account_id = account_id
        self._structure_dirty.update(("upload", "download"))

    # -- render plumbing ---------------------------------------------------

    def _discard_pending_progress(self, direction: str) -> None:
        """Drop one direction's pending coalesced render; the caller renders it now."""
        self._pending_progress_directions.discard(direction)

    def flush_progress_render(self) -> None:
        """Render pending progress updates immediately; intended for tests and terminal updates."""
        if not self._pending_progress_directions:
            self._progress_render_scheduled = False
            return
        if self._batch_depth:
            self._batch_render_directions.update(self._pending_progress_directions)
            self._pending_progress_directions.clear()
            self._progress_render_scheduled = False
            return
        pending = tuple(self._pending_progress_directions)
        self._pending_progress_directions.clear()
        self._progress_render_scheduled = False
        for direction in pending:
            self._render_upload_table() if direction == "upload" else self._render_download_table()

    def _schedule_progress_render(self, direction: str) -> None:
        self._pending_progress_directions.add(direction)
        if self._progress_render_scheduled:
            return
        self._progress_render_scheduled = True
        QTimer.singleShot(self.PROGRESS_RENDER_INTERVAL_MS, self.flush_progress_render)

    def _render_direction(self, direction: str) -> None:
        if self._batch_depth:
            self._batch_render_directions.add(direction)
            return
        self._structure_dirty.add(direction)
        self._render_upload_table() if direction == "upload" else self._render_download_table()

    def begin_batch(self) -> None:
        """Open a render batch that may span several event-loop turns."""
        self._batch_depth += 1

    def end_batch(self) -> None:
        """Close a render batch; the outermost close renders each direction once."""
        self._batch_depth -= 1
        if self._batch_depth == 0 and self._batch_render_directions:
            directions = tuple(self._batch_render_directions)
            self._batch_render_directions.clear()
            for direction in directions:
                self._render_direction(direction)

    @contextmanager
    def batch_updates(self) -> Iterator[None]:
        """Coalesce renders across a batch: on exit each touched direction
        renders exactly once; nested batches coalesce into the outermost one."""
        self.begin_batch()
        try:
            yield
        finally:
            self.end_batch()

    def _render_all(self) -> None:
        self._render_direction("upload")
        self._render_direction("download")

    def _render_upload_table(self) -> None:
        self._render_direction_table("upload")

    def _render_download_table(self) -> None:
        self._render_direction_table("download")

    def _render_direction_table(self, direction: str) -> None:
        renderer = self._renderers[direction]
        structural = direction in self._structure_dirty or renderer.records is None
        if structural:
            records = self._filtered(direction)
            self._refresh_filter_counts(direction)
        else:
            records = renderer.records or []
        table = self.upload_table if direction == "upload" else self.download_table
        self._render_table(table, records, direction)
        if structural:
            self._update_batch_bar(direction, records)

    def _render_table(
        self,
        table: TableWidget,
        records: list[TransferRecord],
        direction: str,
    ) -> None:
        renderer = self._renderers[direction]
        structural = direction in self._structure_dirty or renderer.records is not records
        renderer.render(
            records,
            structure_changed=structural,
            dirty_keys=() if structural else self._progress_dirty[direction],
        )
        self._structure_dirty.discard(direction)
        self._progress_dirty[direction].clear()
        self._pending_progress_directions.discard(direction)
        if structural:
            # Progress-only renders never change speed; the 1 s sampler owns
            # the label and updates it from its own accumulation.
            self._update_total_speed(direction)

    # -- speed sampling ----------------------------------------------------

    def _ensure_speed_sampler(self) -> None:
        """Start the 1-second speed tick; runs only while active tasks exist."""
        if not self._speed_sampler.isActive():
            self._speed_sampler.start()

    def stop_speed_sampler(self) -> None:
        """Stop the speed tick; called on window close so no timer outlives it."""
        self._speed_sampler.stop()

    def _sample_speeds(self) -> None:
        """Sampler tick: advance each active estimator; writes only materialized
        speed cells and the two totals, never a table rebuild (R6)."""
        totals = {"upload": 0.0, "download": 0.0}
        has_active = False
        for direction in ("upload", "download"):
            records = self.upload_records if direction == "upload" else self.download_records
            speed_keys: list[TransferKey] = []
            for record in records:
                if record.status in self.SAMPLING_STATUSES:
                    has_active = True
                    key = (direction, record.task_id)
                    estimator = self._speed_estimators.get(key)
                    if estimator is None:
                        estimator = self._new_speed_estimator()
                        self._speed_estimators[key] = estimator
                    record.speed_bps = max(0.0, estimator.sample(record.bytes_done))
                    speed_keys.append(record.key)
                if record.speed_bps > 0:
                    totals[direction] += record.speed_bps
            self._renderers[direction].update_speed_cells(speed_keys)
            self._set_total_speed(direction, totals[direction])
        if not has_active:
            self._speed_sampler.stop()

    def _update_total_speed(self, direction: str) -> None:
        records = self.upload_records if direction == "upload" else self.download_records
        self._set_total_speed(direction, sum(record.speed_bps for record in records))

    def _set_total_speed(self, direction: str, total_speed: float) -> None:
        buttons = (
            self.upload_batch_buttons if direction == "upload" else self.download_batch_buttons
        )
        speed_label = buttons["speed"]
        if isinstance(speed_label, BodyLabel):  # pragma: no cover - docs/testing-exemptions.md
            speed_label.setText(f"总速度: {_format_speed(total_speed)}")

    # -- filtering ---------------------------------------------------------

    def _filtered(self, direction: str) -> list[TransferRecord]:
        collection = self._upload if direction == "upload" else self._download
        return filter_records(
            collection.records,
            account_id=self._current_account_id,
            status_filter=(
                self.upload_status_filter if direction == "upload" else self.download_status_filter
            ),
            direction=direction,
            sort_state=(
                self._upload_sort_state if direction == "upload" else self._download_sort_state
            ),
        )

    def _filtered_upload_records(self) -> list[TransferRecord]:
        return self._filtered("upload")

    def _filtered_download_records(self) -> list[TransferRecord]:
        return self._filtered("download")

    @staticmethod
    def _row_action_key(record: TransferRecord) -> tuple[str, str, bool, bool]:
        return (record.task_id, record.status, record.can_resume, record.upload_retryable)
