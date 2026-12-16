"""Per-task state bookkeeping and throttled event emission (no Qt)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from openwopan.tasks.upload_types import (
    TERMINAL_UPLOAD_STATUSES,
    UploadStatus,
    UploadTaskEvent,
    UploadTaskSnapshot,
    UploadTaskSpec,
)
from openwopan.wopan.models import WopanItem

LOGGER = logging.getLogger(__name__)

PROGRESS_EMIT_INTERVAL_SECONDS = 0.1
PROGRESS_EMIT_BYTES = 1024 * 1024


@dataclass(slots=True)
class EngineTaskState:
    """Mutable engine-side state of one upload task."""

    status: UploadStatus = "等待中"
    bytes_done: int = 0
    total_bytes: int = 0
    error: str = ""
    item: WopanItem | None = None
    login_required: bool = False
    emitted_once: bool = False
    last_emit_at: float = 0.0
    last_emit_bytes: int = 0


class UploadTaskJournal:
    """Owns task states and delivers status/progress events to one observer.

    Progress events are throttled (first value, ``>=1 MiB`` delta, ``>=100ms``
    since the last emit, or completion); status changes always emit.
    """

    def __init__(self, on_event: Callable[[UploadTaskEvent], None] | None) -> None:
        self._on_event = on_event
        self._states: dict[str, EngineTaskState] = {}
        # Target identity -> task id, so duplicate submissions merge on the
        # upload target instead of a caller-chosen row id.
        self._targets: dict[tuple[str, str, str, str], str] = {}

    def set_callback(self, callback: Callable[[UploadTaskEvent], None] | None) -> None:
        self._on_event = callback

    def register(
        self, task_id: str, target: tuple[str, str, str, str], *, status: UploadStatus = "等待中"
    ) -> EngineTaskState:
        state = EngineTaskState(status=status)
        self._states[task_id] = state
        self._targets[target] = task_id
        return state

    def task_id_for_target(self, target: tuple[str, str, str, str]) -> str | None:
        return self._targets.get(target)

    def state(self, task_id: str) -> EngineTaskState | None:
        return self._states.get(task_id)

    def remove(self, task_id: str) -> None:
        self._states.pop(task_id, None)
        self._targets = {
            target: mapped for target, mapped in self._targets.items() if mapped != task_id
        }

    def items(self) -> tuple[tuple[str, EngineTaskState], ...]:
        return tuple(self._states.items())

    def snapshot(self, spec: UploadTaskSpec, state: EngineTaskState) -> UploadTaskSnapshot:
        return UploadTaskSnapshot(
            spec=spec,
            status=state.status,
            bytes_done=state.bytes_done,
            total_bytes=state.total_bytes,
            error=state.error,
            item=state.item,
        )

    def emit(self, task_id: str) -> None:
        state = self._states.get(task_id)
        if state is None or self._on_event is None:
            return
        self._on_event(
            UploadTaskEvent(
                task_id=task_id,
                status=state.status,
                bytes_done=state.bytes_done,
                total_bytes=state.total_bytes,
                error=state.error,
                item=state.item,
                login_required=state.login_required,
            )
        )

    def record_progress(self, task_id: str, done: int, total: int) -> None:
        """Store progress and emit it when the throttle window allows."""
        state = self._states.get(task_id)
        if state is None:
            return
        state.bytes_done = max(0, done)
        if total > 0:
            state.total_bytes = total
        now = time.monotonic()
        due = (
            not state.emitted_once
            or (total > 0 and done == total)
            or now - state.last_emit_at >= PROGRESS_EMIT_INTERVAL_SECONDS
            or done - state.last_emit_bytes >= PROGRESS_EMIT_BYTES
        )
        if not due:
            return
        state.emitted_once = True
        state.last_emit_at = now
        state.last_emit_bytes = done
        self.emit(task_id)


def is_terminal_status(status: UploadStatus) -> bool:
    return status in TERMINAL_UPLOAD_STATUSES


def apply_upload_outcome(
    task_id: str,
    state: EngineTaskState,
    *,
    abandoned: bool,
    stop: str | None,
    item: WopanItem | None,
    error: BaseException | None,
    login_required_error: type[BaseException],
) -> None:
    """Fold one finished worker's outcome into its task state."""
    if abandoned:
        state.status = "已暂停"
        return
    if stop == "cancelled":
        state.status = "已取消"
        state.error = "用户取消上传"
        return
    if error is not None:
        LOGGER.warning(
            "upload.engine.task_failed task_id=%s error_type=%s",
            task_id,
            type(error).__name__,
        )
        state.status = "失败"
        state.login_required = isinstance(error, login_required_error)
        state.error = str(error) or "上传任务执行失败"
        return
    state.status = "已完成"
    state.item = item
    state.error = ""
    state.login_required = False
    if state.total_bytes:
        state.bytes_done = state.total_bytes
