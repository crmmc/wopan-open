"""Transfer task identity and display snapshots shared by app and UI layers.

A transfer task is identified by (account, direction, task id). Ordered display
updates carry an execution generation plus a monotonically increasing version:
an explicit retry or resume opens a new generation, so a late callback from the
previous execution can never overwrite the row. This module is Qt-free; the
window only reads and renders these records.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

TERMINAL_TRANSFER_STATUSES = frozenset({"已完成", "失败", "已取消"})


@dataclass(frozen=True, slots=True)
class TransferKey:
    """Stable identity of one transfer task across accounts and directions."""

    account_id: str
    direction: str
    task_id: str


@dataclass(slots=True)
class TransferRecord:
    """In-memory transfer task row; identity and ordering live on the model."""

    task_id: str
    direction: str
    name: str
    size: int | None
    target_path: Path | None = None
    status: str = "等待中"
    bytes_done: int = 0
    total_bytes: int | None = None
    speed_bps: float = 0.0
    active_connections: int = 0
    max_connections: int = 1
    can_resume: bool = False
    error: str = ""
    upload_parent_id: str | None = None
    upload_name: str | None = None
    upload_retryable: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0
    # Wall-clock epochs persisted by the history store; the monotonic fields
    # above stay process-local and keep serving the speed sampler.
    created_at_epoch: float = 0.0
    updated_at_epoch: float = 0.0
    # Identity and ordering: one execution generation at a time, and every
    # accepted ordered update advances the version.
    account_id: str = ""
    generation: int = 0
    version: int = 0
    # Generation whose terminal status the row currently shows; the UI terminal
    # guard only protects rows whose terminal status belongs to the current
    # generation. Runtime-only, never persisted.
    terminal_generation: int = 0

    def __post_init__(self) -> None:
        now = time.monotonic()
        if self.created_at <= 0:
            self.created_at = now
        if self.updated_at <= 0:
            self.updated_at = self.created_at
        wall_now = time.time()
        if self.created_at_epoch <= 0:
            self.created_at_epoch = wall_now
        if self.updated_at_epoch <= 0:
            self.updated_at_epoch = self.created_at_epoch

    @property
    def key(self) -> TransferKey:
        return TransferKey(self.account_id, self.direction, self.task_id)

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_TRANSFER_STATUSES

    @property
    def progress_percent(self) -> int:
        if self.status == "已完成":
            return 100
        total = self.total_bytes or self.size
        if not total or total <= 0:
            return 0
        return max(0, min(100, int(self.bytes_done * 100 / total)))

    def accepts(self, generation: int, version: int) -> bool:
        """Whether one ordered display update may be applied.

        Identity and ordering are separate checks: the generation must be the
        current execution, and within it the version must advance. A terminal
        row keeps accepting explicitly delivered status transitions (resume,
        cancel); rejecting late progress is the caller's event-classification
        duty.
        """
        if generation != self.generation:
            return False
        return version > self.version

    def apply_update(
        self,
        *,
        generation: int | None = None,
        version: int | None = None,
        status: str | None = None,
        bytes_done: int | None = None,
        total_bytes: int | None = None,
        active_connections: int | None = None,
        max_connections: int | None = None,
        can_resume: bool | None = None,
        error: str | None = None,
    ) -> bool:
        """Apply one display update, returning False without any effect if stale.

        Ordered updates must carry both ``generation`` and ``version``: a
        different generation (old or future execution) or a version that does
        not advance is rejected. Applying a terminal status records the current
        generation as ``terminal_generation``. Updates without ordering
        information keep last-write-wins until the event pipeline carries
        generations (T06).
        """
        if (generation is None) != (version is None):
            raise ValueError("generation and version must be provided together")
        if generation is not None and version is not None:
            if not self.accepts(generation, version):
                return False
            self.version = version
        if status is not None:
            self.status = status
            if status in TERMINAL_TRANSFER_STATUSES:
                self.terminal_generation = self.generation
        if total_bytes is not None:
            self.total_bytes = total_bytes
            self.size = total_bytes
        if active_connections is not None:
            self.active_connections = max(0, active_connections)
        if max_connections is not None:
            self.max_connections = max(1, max_connections)
        if can_resume is not None:
            self.can_resume = can_resume
        if bytes_done is not None:
            self.bytes_done = max(0, bytes_done)
        if error is not None:
            self.error = error
        return True

    def start_retry(self) -> None:
        """Open a new execution generation for an explicit retry or resume.

        The caller drives the row's status (waiting/running); this only closes
        the previous execution so its late callbacks are rejected from here on.
        """
        self.generation += 1
        self.version = 0
        self.error = ""


class TransferRecordPersistence(Protocol):
    """Persistence contract for transfer records (Qt-free boundary).

    Implementations live in the app layer and must never raise: persistence is
    best-effort, and a failed write degrades to the in-memory row.
    """

    def save_record(self, record: TransferRecord) -> None:
        """Upsert one full record row."""

    def update_record_progress(
        self,
        direction: str,
        task_id: str,
        *,
        bytes_done: int,
        active_connections: int,
        updated_at: float,
    ) -> None:
        """Persist progress-only fields of one row (no-op when the row is gone)."""

    def delete_records(self, direction: str, task_ids: Iterable[str]) -> None:
        """Delete rows by (direction, task id)."""

    def load_history(self) -> tuple[TransferRecord, ...]:
        """Load all persisted rows ordered by update time ascending."""

    def purge_stale_records(self, max_age_days: int = ...) -> tuple[tuple[str, str], ...]:
        """Delete retention-expired terminal rows; return their (direction, task_id) keys."""
