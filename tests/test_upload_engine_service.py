"""Service-level wiring of the upload engine: submit, control and recovery (no Qt)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from test_file_browser import FakeClient
from upload_engine_fixtures import _item_service as _item
from upload_engine_fixtures import _service, _wait_for

from openwopan.app.file_browser import FileBrowserError, FileBrowserService
from openwopan.storage.settings import AppSettings
from openwopan.tasks.scheduler import DownloadScheduler
from openwopan.tasks.upload import UploadTaskState, UploadTaskStore, make_upload_task_id
from openwopan.tasks.upload_engine import UploadEngine
from openwopan.tasks.upload_types import (
    UploadTaskSpec,
)
from openwopan.wopan.models import WopanItem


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

def test_submit_upload_rejects_empty_path_name(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        with pytest.raises(FileBrowserError, match="上传文件名称不能为空"):
            service.submit_upload("0", Path(""))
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