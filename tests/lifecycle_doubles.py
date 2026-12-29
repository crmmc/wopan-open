"""Shared doubles for the T10 application lifecycle tests."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx
from credential_doubles import memory_credential_store
from PySide6.QtWidgets import QApplication
from stalled_http_source import StalledHTTPSource
from test_app_controller import FakeLoginWindow

from openwopan.app.bootstrap import AppDependencies
from openwopan.app.controller import ApplicationController
from openwopan.storage.settings import AppSettings
from openwopan.storage.transfer_records import TransferRecordStore
from openwopan.tasks.download import DownloadTaskStore
from openwopan.tasks.scheduler import DownloadScheduler, DownloadTaskInput
from openwopan.tasks.transfer_record import TransferRecord
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanCloudUsage, WopanItem, WopanItemKind


def pump_until(qapp: QApplication, predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def make_controller(
    window: MainWindow,
    coordinator: object,
    quit_application: object = None,
) -> tuple[ApplicationController, FakeLoginWindow]:
    login = FakeLoginWindow()
    dependencies = AppDependencies(
        credential_store=memory_credential_store(),
        web_login_coordinator=cast(object, coordinator),  # type: ignore[arg-type]
        file_browser_factory=lambda _cookie, _settings, _account_id: FakeLifecycleBrowser(),
        settings=AppSettings(),
    )
    quit_call = quit_application if callable(quit_application) else (lambda: None)
    controller = ApplicationController(
        dependencies, window, lambda: login, quit_call  # type: ignore[arg-type]
    )
    return controller, login


class FakeLifecycleBrowser:
    def __init__(self, items: tuple[WopanItem, ...] = ()) -> None:
        self.items = list(items)
        self.close_calls: list[bool] = []
        self.active_transfers = False
        self.recover_counts = {"download": 0, "upload": 0}
        self.recovered: dict[str, tuple[object, ...]] = {"download": (), "upload": ()}

    def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        return list(self.items) if parent_id == ROOT_DIRECTORY_ID else []

    def get_cloud_usage(self, account_id: str) -> WopanCloudUsage:
        return WopanCloudUsage(used_bytes=1, total_bytes=2)

    def set_download_event_callback(self, callback: object) -> None:
        pass

    def set_upload_event_callback(self, callback: object) -> None:
        pass

    def recover_downloads(self, *, skip_task_ids: Iterable[str] = ()) -> tuple[object, ...]:
        self.recover_counts["download"] += 1
        return self.recovered["download"]

    def recover_uploads(self) -> tuple[object, ...]:
        self.recover_counts["upload"] += 1
        return self.recovered["upload"]

    def close_downloads(self, *, wait: bool = True) -> None:
        self.close_calls.append(wait)

    def close_uploads(self, *, wait: bool = True) -> None:
        self.close_calls.append(wait)

    def has_active_transfers(self) -> bool:
        return self.active_transfers


class BlockingRestore:
    def __init__(self, result: object) -> None:
        self.result = result
        self.entered = threading.Event()
        self.release = threading.Event()

    def restore_last_session(self) -> object:
        self.entered.set()
        assert self.release.wait(5)
        return self.result


class PaintWindow(MainWindow):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.paint_events = 0

    def paintEvent(self, event: object) -> None:
        self.paint_events += 1
        super().paintEvent(event)  # type: ignore[arg-type]


class SchedulerLifecycleBrowser:
    def __init__(self, scheduler: object) -> None:
        self.scheduler = scheduler
        self.close_calls: list[bool] = []

    def has_active_transfers(self) -> bool:
        return bool(self.scheduler.active_task_ids())  # type: ignore[attr-defined]

    def close_downloads(self, *, wait: bool = True) -> None:
        self.close_calls.append(wait)
        self.scheduler.close(wait=wait)  # type: ignore[attr-defined]

    def close_uploads(self, *, wait: bool = True) -> None:
        pass

    def set_download_event_callback(self, callback: object) -> None:
        pass

    def set_upload_event_callback(self, callback: object) -> None:
        pass


def start_stalled_download(root: Path) -> SimpleNamespace:
    """Start a real scheduler download stalled on a local partial HTTP source."""
    source = StalledHTTPSource()
    client = httpx.Client(
        timeout=httpx.Timeout(connect=5.0, read=None, write=5.0, pool=5.0),
        trust_env=False,
    )
    store = DownloadTaskStore(root / "store")
    local_path = root / "stalled.bin"
    task_id = "stalled-download"
    scheduler = DownloadScheduler(max_concurrent_downloads=1)
    scheduler.submit(
        DownloadTaskInput(
            task_id=task_id,
            file_name="stalled.bin",
            local_path=local_path,
            url=source.url,
            download_id="fid-f1",
            settings=AppSettings(
                max_download_threads=2,
                download_part_mode="fixed",
                download_part_size_mb=4,
                retry_max_attempts=0,
            ),
            store=store,
            http_client=client,
        )
    )
    return SimpleNamespace(
        source=source,
        client=client,
        store=store,
        task_id=task_id,
        local_path=local_path,
        scheduler=scheduler,
        browser=SchedulerLifecycleBrowser(scheduler),
        partial=store.part_downloading_path(task_id, 0),
    )


class FailingStore(TransferRecordStore):
    def apply_batch(self, operations: object) -> int:  # type: ignore[override]
        raise sqlite3.OperationalError("disk I/O error")


class SpyPersistence:
    def __init__(self) -> None:
        self.flush_calls = 0
        self.saves: list[str] = []
        self.progress: list[str] = []
        self.deletes: list[str] = []
        self.last_error = ""

    def save_record(self, record: TransferRecord) -> None:
        self.saves.append(record.task_id)

    def update_record_progress(self, direction: str, task_id: str, **kwargs: object) -> None:
        self.progress.append(task_id)

    def delete_records(self, direction: str, task_ids: object) -> None:
        self.deletes.append(direction)

    def flush(self) -> bool:
        self.flush_calls += 1
        return True


def upload_recovery_row(root: Path) -> SimpleNamespace:
    return SimpleNamespace(
        task_id="upload-9",
        name="up.bin",
        local_path=root / "up.bin",
        target_parent_id="0",
        upload_name="up.bin",
        status="已暂停",
        completed_parts=1,
        total_parts=2,
        file_size=4,
        error="中断",
        resumable=True,
    )


def download_item(item_id: str = "f1", name: str = "a.bin") -> WopanItem:
    return WopanItem(
        item_id=item_id, name=name, kind=WopanItemKind.FILE, download_id=f"fid-{item_id}"
    )
