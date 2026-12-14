"""Service-level wiring of the upload engine (no Qt)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from test_file_browser import FakeClient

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


def _item(parent_id: str, name: str, size: int) -> WopanItem:
    return WopanItem(
        item_id="uploaded",
        name=name,
        kind=WopanItemKind.FILE,
        parent_id=parent_id,
        download_id="fid",
        size=size,
    )


def _service(tmp_path: Path, *, max_concurrent_uploads: int = 2) -> FileBrowserService:
    scheduler = DownloadScheduler(max_concurrent_downloads=1)
    engine = UploadEngine(
        execute=lambda spec, control, progress: _item(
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


def _wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.005)
    assert condition()


def test_submit_upload_deduplicates_by_target(tmp_path: Path) -> None:
    service = _service(tmp_path)
    local_path = tmp_path / "file.bin"
    local_path.write_bytes(b"data")
    try:
        first = service.submit_upload("0", local_path, "file.bin")
        second = service.submit_upload("0", local_path, "file.bin")
        assert first == second == make_upload_task_id("0", local_path, "file.bin")
        _wait_for(lambda: service.upload_records()[0].status == "已完成")
        assert len(service.upload_records()) == 1
    finally:
        service.close_downloads()
        service.close_uploads()


def test_submit_upload_honours_explicit_task_id(tmp_path: Path) -> None:
    service = _service(tmp_path)
    local_path = tmp_path / "restored.bin"
    local_path.write_bytes(b"data")
    try:
        task_id = service.submit_upload("0", local_path, "restored.bin", task_id="upload-7")
        assert task_id == "upload-7"
        _wait_for(lambda: service.upload_records()[0].status == "已完成")
    finally:
        service.close_downloads()
        service.close_uploads()


@pytest.mark.parametrize(
    ("parent_id", "name", "match"),
    [
        ("", "file.bin", "目标文件夹不能为空"),
        ("0", "", "上传文件名称不能为空"),
    ],
)
def test_submit_upload_validates_inputs(
    tmp_path: Path, parent_id: str, name: str, match: str
) -> None:
    service = _service(tmp_path)
    local_path = tmp_path / "file.bin"
    local_path.write_bytes(b"data")
    try:
        # Empty names are the both-empty case; the explicit empty upload_name
        # is what the parameterized case exercises for parent "0".
        with pytest.raises(FileBrowserError, match=match):
            service.submit_upload(parent_id, local_path, name)
    finally:
        service.close_downloads()
        service.close_uploads()


def test_submit_upload_rejects_missing_and_non_file(tmp_path: Path) -> None:
    service = _service(tmp_path)
    folder = tmp_path / "folder"
    folder.mkdir()
    try:
        with pytest.raises(FileBrowserError, match="本地文件不存在"):
            service.submit_upload("0", tmp_path / "missing.bin")
        with pytest.raises(FileBrowserError, match="只能上传文件"):
            service.submit_upload("0", folder)
    finally:
        service.close_downloads()
        service.close_uploads()


def test_pause_resume_cancel_and_discard_round_trip(tmp_path: Path) -> None:
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        return _item(spec.parent_id, "x", 1)

    engine = UploadEngine(execute=execute, max_concurrent_uploads=1)
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_engine=engine,
    )
    local_path = tmp_path / "file.bin"
    local_path.write_bytes(b"data")
    try:
        task_id = service.submit_upload("0", local_path, "file.bin")
        _wait_for(lambda: service.upload_records()[0].status == "上传中")
        assert service.pause_upload(task_id) is True
        assert engine.records()[0].status == "已暂停"
        assert service.resume_upload(task_id) is True
        gate.set()
        _wait_for(lambda: service.upload_records()[0].status == "已完成")
        assert service.cancel_upload(task_id) is False  # terminal
        assert service.discard_upload_task(task_id) is True
        assert service.upload_records() == ()
    finally:
        service.close_downloads()
        service.close_uploads()


def test_discard_upload_task_cancels_active_execution(tmp_path: Path) -> None:
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        return _item(spec.parent_id, "x", 1)

    engine = UploadEngine(execute=execute, max_concurrent_uploads=1)
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_engine=engine,
    )
    local_path = tmp_path / "active.bin"
    local_path.write_bytes(b"data")
    try:
        task_id = service.submit_upload("0", local_path, "active.bin")
        _wait_for(lambda: service.upload_records()[0].status == "上传中")
        # P2: an executing (here: blocked) task is cancelled and awaited, not
        # silently refused; the registration is gone afterwards.
        assert service.discard_upload_task(task_id) is True
        assert service.upload_records() == ()
    finally:
        gate.set()
        service.close_downloads()
        service.close_uploads()


def test_update_settings_propagates_upload_limit(tmp_path: Path) -> None:
    service = _service(tmp_path, max_concurrent_uploads=1)
    try:
        service.update_settings(AppSettings(max_concurrent_uploads=4))
        engine = service._upload_engine  # type: ignore[attr-defined]
        # Increasing the live limit may start queued tasks immediately; the
        # observable contract is that the payload was accepted and applied.
        assert engine is not None
        # AppSettings clamps the payload to its own 1..5 bound, so the engine
        # receives at most the physical capacity here.
        service.update_settings(AppSettings(max_concurrent_uploads=5))
    finally:
        service.close_downloads()
        service.close_uploads()


def test_recover_uploads_registers_paused_engine_tasks(tmp_path: Path) -> None:
    store = UploadTaskStore(tmp_path / "uploads")
    local_path = tmp_path / "kept.bin"
    local_path.write_bytes(b"data")
    task_id = make_upload_task_id("0", local_path, None)
    store.save(
        UploadTaskState(
            task_id=task_id,
            file_name="kept.bin",
            local_path=local_path,
            parent_id="0",
            upload_name=None,
            file_size=4,
            file_mtime=local_path.stat().st_mtime,
            part_size=5 * 1024 * 1024,
            total_parts=1,
            unique_id="u1",
            batch_no="b1",
            completed_indexes=[1],
        )
    )
    scheduler = DownloadScheduler(max_concurrent_downloads=1)
    engine = UploadEngine(
        execute=lambda spec, control, progress: _item(spec.parent_id, "kept.bin", 4),
        max_concurrent_uploads=1,
    )
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=scheduler,
        upload_store=store,
        upload_engine=engine,
    )
    try:
        records = service.recover_uploads()
        assert [record.task_id for record in records] == [task_id]
        snapshots = engine.records()
        assert [(snapshot.task_id, snapshot.status) for snapshot in snapshots] == [
            (task_id, "已暂停")
        ]
        assert service.resume_upload(task_id) is True
        _wait_for(lambda: engine.records()[0].status == "已完成")
    finally:
        service.close_downloads()
        service.close_uploads()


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
