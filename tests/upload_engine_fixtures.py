"""Shared helpers for upload engine/service tests (no Qt)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

from test_file_browser import FakeClient

from openwopan.app.file_browser import FileBrowserService
from openwopan.storage.settings import AppSettings
from openwopan.tasks.scheduler import DownloadScheduler
from openwopan.tasks.upload import UploadTaskStore
from openwopan.tasks.upload_engine import UploadEngine
from openwopan.tasks.upload_types import UploadTaskEvent, UploadTaskSpec
from openwopan.wopan.models import WopanItem, WopanItemKind


def make_spec(tmp_path: Path, task_id: str) -> UploadTaskSpec:
    return UploadTaskSpec(
        task_id=task_id,
        parent_id="0",
        local_path=tmp_path / f"{task_id}.bin",
        upload_name=f"{task_id}.bin",
    )


def wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.005)
    assert condition()


def make_item(spec: UploadTaskSpec) -> WopanItem:
    return WopanItem(
        item_id="fid",
        name=spec.upload_name or spec.local_path.name,
        kind=WopanItemKind.FILE,
        parent_id=spec.parent_id,
    )


def task_status(engine: UploadEngine, task_id: str) -> str:
    return next(record.status for record in engine.records() if record.task_id == task_id)


def make_engine(
    execute: Callable[..., WopanItem],
    *,
    max_concurrent_uploads: int = 2,
    events: list[UploadTaskEvent] | None = None,
) -> UploadEngine:
    return UploadEngine(
        execute=execute,
        max_concurrent_uploads=max_concurrent_uploads,
        on_event=(events.append if events is not None else None),
    )


def make_service_item(parent_id: str, name: str, size: int) -> WopanItem:
    return WopanItem(
        item_id="uploaded",
        name=name,
        kind=WopanItemKind.FILE,
        parent_id=parent_id,
        download_id="fid",
        size=size,
    )


def make_service(tmp_path: Path, *, max_concurrent_uploads: int = 2) -> FileBrowserService:
    scheduler = DownloadScheduler(max_concurrent_downloads=1)
    engine = UploadEngine(
        execute=lambda spec, control, progress: make_service_item(
            spec.parent_id, spec.upload_name or spec.local_path.name, 1
        ),
        max_concurrent_uploads=max_concurrent_uploads,
    )
    return FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(
            max_concurrent_uploads=max_concurrent_uploads, enable_quick_transfer=False
        ),
        download_scheduler=scheduler,
        upload_store=UploadTaskStore(tmp_path / "uploads"),
        upload_engine=engine,
    )


def blocked_executor(
    gate: threading.Event, started: threading.Event
) -> Callable[..., WopanItem]:
    """A body blocked in a network-like wait that ignores the cancel flag."""

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        started.set()
        gate.wait(10)  # a read that never returns within the test timeout
        return make_service_item(spec.parent_id, "x", 1)

    return execute


# Short aliases matching the names used by the split test modules.
_engine = make_engine
_spec = make_spec
_status = task_status
_wait_for = wait_for
_service = make_service
_blocked_executor = blocked_executor
_item_engine = make_item
_item_service = make_service_item
