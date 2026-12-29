"""Transfer record storage, identity index, and ordered update rules.

The transfer center keeps every account's rows in two backing lists; an
identity index makes lookup and upsert O(1) instead of a linear scan (T07).
Display filtering/sorting lives here too so the widget module only renders.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from openwopan.tasks.transfer_record import (
    TERMINAL_TRANSFER_STATUSES,
    TransferRecord,
)
from openwopan.ui.table_view import TableSortState, sorted_view
from openwopan.ui.transfer_table import (
    TRANSFER_COL_NAME,
    TRANSFER_COL_SIZE,
    TRANSFER_COL_STATUS,
)

# Status rank shared by the default row order and the status-column sort:
# active transfers first, then waiting and intermediate stages, then
# paused/failed, terminal statuses last. Unknown statuses (future vocabulary)
# sort after every known one.
TRANSFER_STATUS_SORT_RANK = {
    "上传中": 0, "下载中": 0, "等待中": 1, "创建目录中": 2, "校验中": 2,
    "合并中": 2, "已暂停": 3, "失败": 4, "已完成": 5, "已取消": 6,
}
TRANSFER_STATUS_SORT_UNKNOWN_RANK = len(TRANSFER_STATUS_SORT_RANK)


def transfer_record_status_rank(record: TransferRecord) -> int:
    return TRANSFER_STATUS_SORT_RANK.get(record.status, TRANSFER_STATUS_SORT_UNKNOWN_RANK)


# Only static columns are sortable: progress/speed change every coalesced
# render and would reshuffle rows; the action column holds widgets.
TRANSFER_TABLE_SORT_KEYS: dict[int, Callable[[TransferRecord], object]] = {
    TRANSFER_COL_NAME: lambda record: record.name.casefold(),
    TRANSFER_COL_SIZE: lambda record: record.size or 0,
    TRANSFER_COL_STATUS: transfer_record_status_rank,
}

# Filter vocabulary mirrors qBittorrent: pipeline stages are aggregated into
# 「进行中」; the canonical key travels in ComboBox itemData because the shown
# text carries a live count ("失败 (1)").
UPLOAD_STATUS_FILTERS = ("全部", "进行中", "已暂停", "已完成", "失败", "已取消")
DOWNLOAD_STATUS_FILTERS = ("全部", "进行中", "已暂停", "已完成", "失败", "已取消")
UPLOAD_ACTIVE_FILTER_STATUSES = frozenset({"等待中", "上传中", "创建目录中"})
ACTIVE_DOWNLOAD_STATUSES = frozenset({"等待中", "校验中", "下载中", "合并中"})
ACTIVE_UPLOAD_STATUSES = frozenset({"等待中", "上传中"})


@dataclass(frozen=True, slots=True)
class UpdateOutcome:
    """How one accepted ordered update must be handled by the widget layer."""

    record: TransferRecord
    progress_only: bool
    terminal: bool
    status_changed: bool
    previous_status: str


class TransferRecordCollection:
    """One direction's backing rows with an O(1) ``(task id, account)`` index."""

    __slots__ = ("records", "_positions", "_by_task")

    def __init__(self) -> None:
        self.records: list[TransferRecord] = []
        self._positions: dict[tuple[str, str], int] = {}
        self._by_task: dict[str, list[int]] = {}

    def upsert(self, record: TransferRecord) -> None:
        """Replace the same identity in place, or append a new row."""
        key = (record.task_id, record.account_id)
        index = self._positions.get(key)
        if index is None:
            index = len(self.records)
            self.records.append(record)
            self._positions[key] = index
            self._by_task.setdefault(record.task_id, []).append(index)
            return
        self.records[index] = record

    def find(
        self, task_id: str, account_id: str, *, scoped: bool
    ) -> TransferRecord | None:
        """Account-scoped exact lookup, or the first row with this task id."""
        if scoped:
            index = self._positions.get((task_id, account_id))
            return self.records[index] if index is not None else None
        indexes = self._by_task.get(task_id)
        return self.records[indexes[0]] if indexes else None

    def find_account(self, task_id: str, account_id: str) -> TransferRecord | None:
        index = self._positions.get((task_id, account_id))
        return self.records[index] if index is not None else None

    def rekey(self, record: TransferRecord, task_id: str) -> None:
        """Change one row's task id in place and rebuild the identity index."""
        record.task_id = task_id
        self._reindex()

    def remove(self, task_ids: set[str], account_id: str | None) -> None:
        """Filter the backing list in place and rebuild the identity index."""

        def removed(record: TransferRecord) -> bool:
            if record.task_id not in task_ids:
                return False
            return account_id is None or record.account_id == account_id

        kept = [record for record in self.records if not removed(record)]
        if len(kept) == len(self.records):
            return
        self.records[:] = kept
        self._reindex()

    def retain_account(self, account_id: str | None) -> list[TransferRecord]:
        """Keep only rows of ``account_id`` (None clears all); return dropped rows."""
        if account_id is None:
            dropped = list(self.records)
            if dropped:
                self.records.clear()
                self._reindex()
            return dropped
        dropped = [record for record in self.records if record.account_id != account_id]
        if dropped:
            self.records[:] = [
                record for record in self.records if record.account_id == account_id
            ]
            self._reindex()
        return dropped

    def _reindex(self) -> None:
        self._positions = {
            (record.task_id, record.account_id): row
            for row, record in enumerate(self.records)
        }
        self._by_task = {}
        for row, record in enumerate(self.records):
            self._by_task.setdefault(record.task_id, []).append(row)


def apply_update(
    record: TransferRecord,
    *,
    status: str | None,
    bytes_done: int | None,
    total_bytes: int | None,
    active_connections: int | None,
    max_connections: int | None,
    can_resume: bool | None,
    error: str | None,
    generation: int | None,
) -> UpdateOutcome | None:
    """Apply one ordered display update to ``record``; None means stale.

    Generation binds one worker callback to the execution that launched it;
    an unidentifiable callback on a retried row fails closed. A terminal row
    accepts only a different terminal status while that terminal status belongs
    to the current generation; a new generation opened by ``start_retry`` may
    leave the terminal status.
    """
    if generation is not None:
        if generation != record.generation:
            return None
    elif record.generation > 0:
        return None
    if record.is_terminal and record.terminal_generation == record.generation:
        if status is None or status == record.status:
            return None
        if status not in TERMINAL_TRANSFER_STATUSES:
            return None
    previous_status = record.status
    progress_only = (
        status is None and max_connections is None and can_resume is None and error is None
    )
    if status is not None:
        record.status = status
    if total_bytes is not None:
        record.total_bytes = total_bytes
        record.size = total_bytes
    if active_connections is not None:
        record.active_connections = max(0, active_connections)
    if max_connections is not None:
        record.max_connections = max(1, max_connections)
    if can_resume is not None:
        record.can_resume = can_resume
    if bytes_done is not None:
        record.bytes_done = max(0, bytes_done)
    if error is not None:
        record.error = error
    # Accept exactly the next version: a repeated event is a no-op upstream.
    record.apply_update(generation=record.generation, version=record.version + 1, status=status)
    terminal = record.status in TERMINAL_TRANSFER_STATUSES
    return UpdateOutcome(
        record=record,
        progress_only=progress_only and not terminal,
        terminal=terminal,
        status_changed=status is not None and status != previous_status,
        previous_status=previous_status,
    )


def filter_records(
    records: list[TransferRecord],
    *,
    account_id: str,
    status_filter: str,
    direction: str,
    sort_state: TableSortState,
) -> list[TransferRecord]:
    """Account scope, status filter, then the header-click sort.

    Without a header-click sort, rows keep the status rank order (active
    first, finished last) so completed history never hides running tasks;
    ties keep the backing list's insertion order.
    """
    if account_id:
        scoped = [record for record in records if record.account_id in ("", account_id)]
    else:
        scoped = list(records)
    if status_filter == "全部":
        visible = scoped
    elif status_filter == "进行中":
        active = (
            UPLOAD_ACTIVE_FILTER_STATUSES if direction == "upload" else ACTIVE_DOWNLOAD_STATUSES
        )
        visible = [record for record in scoped if record.status in active]
    else:
        visible = [record for record in scoped if record.status == status_filter]
    if sort_state.column in TRANSFER_TABLE_SORT_KEYS:
        return sorted_view(visible, sort_state, TRANSFER_TABLE_SORT_KEYS)
    return sorted(visible, key=transfer_record_status_rank)


def filter_count_key(status: str, direction: str) -> str | None:
    """Map one row status onto its filter label, or None when uncounted."""
    active = UPLOAD_ACTIVE_FILTER_STATUSES if direction == "upload" else ACTIVE_DOWNLOAD_STATUSES
    if status in active:
        return "进行中"
    if status in ("已暂停", "已完成", "失败", "已取消"):
        return status
    return None
