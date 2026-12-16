"""Service adapter edge cases: event forwarding, cleanup, timeouts and login mapping (no Qt)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from test_file_browser import FakeClient
from upload_engine_fixtures import _blocked_executor, _service, _wait_for
from upload_engine_fixtures import _item_service as _item

from openwopan.app.file_browser import FileBrowserError, FileBrowserService
from openwopan.storage.settings import AppSettings
from openwopan.tasks.scheduler import DownloadScheduler
from openwopan.tasks.upload import UploadTaskState, UploadTaskStore, make_upload_task_id
from openwopan.tasks.upload_control import UploadControl
from openwopan.tasks.upload_engine import UploadEngine
from openwopan.tasks.upload_types import (
    UploadLoginRequiredError,
    UploadTaskEvent,
    UploadTaskSpec,
)
from openwopan.wopan.errors import WopanAuthenticationError
from openwopan.wopan.models import WopanItem, WopanItemKind


def test_login_required_upload_maps_to_engine_signal(tmp_path: Path) -> None:
    class LoginExpiredClient(FakeClient):
        def upload_file(self, parent_id: str, local_path: Path, **kwargs: object) -> WopanItem:
            raise WopanAuthenticationError("expired")

    events: list[UploadTaskEvent] = []
    service = FileBrowserService(
        LoginExpiredClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_event_callback=events.append,
    )
    local_path = tmp_path / "expired.bin"
    local_path.write_bytes(b"data")
    try:
        service.submit_upload("0", local_path, "expired.bin")
        _wait_for(lambda: any(event.status == "失败" for event in events))
        failure = next(event for event in events if event.status == "失败")
        assert failure.login_required is True
        assert "登录已过期" in failure.error
    finally:
        service.close_downloads()
        service.close_uploads()

def test_execute_upload_maps_login_error(tmp_path: Path) -> None:
    class LoginExpiredClient(FakeClient):
        def upload_file(self, parent_id: str, local_path: Path, **kwargs: object) -> WopanItem:
            raise WopanAuthenticationError("expired")

    service = FileBrowserService(
        LoginExpiredClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
    )
    local_path = tmp_path / "expired.bin"
    local_path.write_bytes(b"data")
    spec = UploadTaskSpec(task_id="t", parent_id="0", local_path=local_path)
    try:
        with pytest.raises(UploadLoginRequiredError):
            service._execute_upload(  # type: ignore[attr-defined]
                spec, UploadControl(), lambda done, total: None
            )
    finally:
        service.close_downloads()
        service.close_uploads()

def test_event_callback_setters_forward_to_scheduler_and_engine(tmp_path: Path) -> None:
    service = _service(tmp_path)
    events: list[UploadTaskEvent] = []
    try:
        service.set_download_event_callback(None)
        service.set_upload_event_callback(events.append)
        local_path = tmp_path / "cb.bin"
        local_path.write_bytes(b"x")
        service.submit_upload("0", local_path, "cb.bin")
        _wait_for(lambda: any(event.status == "已完成" for event in events))
        assert service.upload_records()[0].status == "已完成"
    finally:
        service.close_downloads()
        service.close_uploads()

def test_cancel_upload_without_cleanup_keeps_session(tmp_path: Path) -> None:
    gate = threading.Event()
    engine = UploadEngine(
        execute=lambda spec, control, progress: (
            gate.wait(5) or _item(spec.parent_id, "x", 1)
        ),
        max_concurrent_uploads=1,
    )
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_store=UploadTaskStore(tmp_path / "uploads"),
        upload_engine=engine,
    )
    local_path = tmp_path / "keep.bin"
    local_path.write_bytes(b"x")
    try:
        task_id = service.submit_upload("0", local_path, "keep.bin")
        _wait_for(lambda: service.upload_records()[0].status == "上传中")
        assert service.cancel_upload(task_id, cleanup=False) is True
        assert task_id in {record.task_id for record in service.upload_records()}
    finally:
        gate.set()
        service.close_downloads()
        service.close_uploads()

def test_remove_upload_task_on_idle_registration_clears_every_session_key(
    tmp_path: Path,
) -> None:
    store = UploadTaskStore(tmp_path / "uploads")
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_store=store,
        upload_engine=UploadEngine(
            execute=lambda spec, control, progress: _item("0", "x", 1),
            max_concurrent_uploads=1,
        ),
    )
    local_path = tmp_path / "idle.bin"
    local_path.write_bytes(b"x")
    derived = make_upload_task_id("0", local_path, "idle.bin")
    store.save(
        UploadTaskState(
            task_id=derived,
            file_name="idle.bin",
            local_path=local_path,
            parent_id="0",
            upload_name="idle.bin",
            file_size=1,
            file_mtime=local_path.stat().st_mtime,
            part_size=5 * 1024 * 1024,
            total_parts=1,
            unique_id="u1",
            batch_no="b1",
            status="已暂停",
        )
    )
    try:
        assert service.remove_upload_task("row-1") is True  # unknown: nothing to do
        service.submit_upload("0", local_path, "idle.bin", task_id="row-1")
        _wait_for(lambda: service.upload_records()[0].status == "已完成")
        assert service.remove_upload_task("row-1") is True
        assert store.load(derived) is None
        assert service.remove_upload_task("row-1") is True
    finally:
        service.close_downloads()
        service.close_uploads()

def test_remove_upload_task_reports_timeout_and_keeps_row(tmp_path: Path) -> None:
    gate, started = threading.Event(), threading.Event()
    engine = UploadEngine(
        execute=_blocked_executor(gate, started), max_concurrent_uploads=1
    )
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_store=UploadTaskStore(tmp_path / "uploads"),
        upload_engine=engine,
    )
    local_path = tmp_path / "stuck.bin"
    local_path.write_bytes(b"x")
    try:
        task_id = service.submit_upload("0", local_path, "stuck.bin")
        assert started.wait(5)
        assert service.remove_upload_task(task_id, timeout=0.05) is False
        assert task_id in {record.task_id for record in service.upload_records()}
    finally:
        gate.set()
        service.close_downloads()
        service.close_uploads()

def test_remove_upload_task_returns_false_when_worker_lingers_after_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, started = threading.Event(), threading.Event()
    engine = UploadEngine(
        execute=_blocked_executor(gate, started), max_concurrent_uploads=1
    )
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_store=UploadTaskStore(tmp_path / "uploads"),
        upload_engine=engine,
    )
    local_path = tmp_path / "linger.bin"
    local_path.write_bytes(b"x")
    try:
        task_id = service.submit_upload("0", local_path, "linger.bin")
        assert started.wait(5)
        # The worker ignores both cancellation and the wait: report failure and
        # keep the registration so a late terminal event still lands.
        monkeypatch.setattr(engine, "discard", lambda tid: None)
        monkeypatch.setattr(engine, "wait_worker_exit", lambda tid, timeout: False)
        assert service.remove_upload_task(task_id) is False
        assert engine.has_worker(task_id) is True
    finally:
        gate.set()
        service.close_downloads()
        service.close_uploads()

def test_cancel_unknown_upload_without_store_is_safe(tmp_path: Path) -> None:
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_engine=UploadEngine(
            execute=lambda spec, control, progress: _item("0", "x", 1),
            max_concurrent_uploads=1,
        ),
    )
    try:
        assert service.cancel_upload("missing", cleanup=True) is False
        assert service.remove_upload_task("missing") is True
        assert service.set_upload_event_callback(None) is None
        assert service.set_download_event_callback(None) is None
    finally:
        service.close_downloads()
        service.close_uploads()

def test_remove_upload_task_for_queued_registration_without_store(tmp_path: Path) -> None:
    gate = threading.Event()
    engine = UploadEngine(
        execute=lambda spec, control, progress: (gate.wait(5) or _item("0", "x", 1)),
        max_concurrent_uploads=1,
    )
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_engine=engine,
    )
    local_path = tmp_path / "queued.bin"
    local_path.write_bytes(b"x")
    other = tmp_path / "running.bin"
    other.write_bytes(b"x")
    try:
        service.submit_upload("0", other, "running.bin")
        queued = service.submit_upload("0", local_path, "queued.bin")
        assert service.remove_upload_task(queued) is True
        assert queued not in {record.task_id for record in service.upload_records()}
    finally:
        gate.set()
        service.close_downloads()
        service.close_uploads()

def test_service_download_validations_and_dedupe(tmp_path: Path) -> None:
    """Existing download guards stay reachable after the upload refactor."""
    from openwopan.wopan.models import WopanItem

    scheduler = DownloadScheduler(max_concurrent_downloads=1)
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=scheduler,
    )
    folder = WopanItem(item_id="f1", name="dir", kind=WopanItemKind.FOLDER)
    no_id = WopanItem(item_id="f2", name="x.bin", kind=WopanItemKind.FILE)
    try:
        with pytest.raises(FileBrowserError, match="只能下载文件"):
            service.submit_download(folder, tmp_path / "dir")
        with pytest.raises(FileBrowserError, match="保存路径不能为空"):
            service.submit_download(no_id, Path(""))
        with pytest.raises(FileBrowserError, match="文件缺少下载标识"):
            service.submit_download(no_id, tmp_path / "x.bin")
    finally:
        service.close_downloads()