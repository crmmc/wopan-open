"""Value types shared by the upload engine, service and window (no Qt)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from openwopan.tasks.upload_control import UploadControl
from openwopan.wopan.models import WopanItem


class UploadLoginRequiredError(RuntimeError):
    """Executor signal: the upload needs the user to log in again."""


class UploadStoppedError(RuntimeError):
    """Raised by the engine before a body starts when a stop was requested."""


UploadStatus = Literal["等待中", "上传中", "已暂停", "已完成", "失败", "已取消"]
TERMINAL_UPLOAD_STATUSES = frozenset({"已完成", "失败", "已取消"})


@dataclass(frozen=True, slots=True)
class UploadTaskSpec:
    """All inputs needed to execute one upload task.

    ``task_id`` only identifies the transfer row; the upload target identity
    (account, parent, resolved name, resolved local path) is what makes two
    submissions the same upload. ``upload_task_id`` is the persisted session
    key (``make_upload_task_id``) used to delete resume state on cancel.
    """

    task_id: str
    parent_id: str
    local_path: Path
    upload_name: str | None = None
    account_id: str = ""
    upload_task_id: str = ""

    @property
    def resolved_name(self) -> str:
        return self.upload_name if self.upload_name is not None else self.local_path.name

    @property
    def target(self) -> tuple[str, str, str, str]:
        """Identity of the upload target; task ids never participate."""
        return (
            self.account_id,
            self.parent_id,
            self.resolved_name,
            str(self.local_path.expanduser().resolve(strict=False)),
        )


@dataclass(frozen=True, slots=True)
class UploadTaskEvent:
    """A task-scoped engine update suitable for UI or tests."""

    task_id: str
    status: UploadStatus
    bytes_done: int = 0
    total_bytes: int = 0
    error: str = ""
    item: WopanItem | None = None
    login_required: bool = False


@dataclass(frozen=True, slots=True)
class UploadTaskSnapshot:
    """Point-in-time view of one engine-owned upload task."""

    spec: UploadTaskSpec
    status: UploadStatus
    bytes_done: int = 0
    total_bytes: int = 0
    error: str = ""
    item: WopanItem | None = None

    @property
    def task_id(self) -> str:
        return self.spec.task_id


UploadProgressCallback = Callable[[int, int], None]
UploadExecutor = Callable[[UploadTaskSpec, UploadControl, UploadProgressCallback], WopanItem]
