"""T06: the service routes both engines through the progress hub.

Covers the download side's O(1) running byte total across a retry rewind and
the service-level routing: per-task progress is coalesced into batches,
status transitions are delivered exactly once and in order, and the window's
existing callback contract is unchanged.
"""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest

from openwopan.app.file_browser import FileBrowserService
from openwopan.storage.settings import AppSettings
from openwopan.tasks import download
from openwopan.tasks.download import (
    DownloadCallbacks,
    DownloadResult,
    DownloadTaskControl,
    DownloadTaskStore,
    download_url,
    make_download_task_id,
)
from openwopan.tasks.progress_hub import ProgressSnapshot
from openwopan.tasks.scheduler import DownloadScheduler, DownloadTaskEvent
from openwopan.tasks.upload_engine import UploadEngine
from openwopan.tasks.upload_types import UploadTaskEvent
from openwopan.wopan.models import DownloadInfo, WopanItem, WopanItemKind

MIB = 1024 * 1024


def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.001)
    raise AssertionError("condition not reached in time")


class _InterruptedStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self):
        yield from self._chunks
        raise httpx.ReadError("connection dropped")


def _parse_range(value: str) -> tuple[int, int]:
    start_text, end_text = value.split("=", 1)[1].split("-", 1)
    return int(start_text), int(end_text)


def test_download_progress_is_a_running_total_that_rewinds_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    monkeypatch.setattr(download, "DOWNLOAD_CHUNK_SIZE", 4)
    monkeypatch.setattr(download.time, "sleep", lambda _seconds: None)
    content = b"abcdefghijklmnopq"  # 17 bytes -> one part, five 4-byte reads
    local_path = tmp_path / "retry.bin"
    store = DownloadTaskStore(tmp_path / "store")
    task_id = make_download_task_id("fid-retry", local_path)
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        start, end = _parse_range(request.headers["Range"])
        headers = {"Content-Range": f"bytes {start}-{end}/{len(content)}"}
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                206, headers=headers, stream=_InterruptedStream([content[0:4], content[4:8]])
            )
        return httpx.Response(206, headers=headers, content=content[start : end + 1])

    values: list[int] = []

    def progress(done: int, total: int | None) -> None:
        values.append(done)

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        local_path,
        settings=AppSettings(
            max_download_threads=1,
            retry_max_attempts=1,
            download_part_mode="fixed",
            download_part_size_mb=4,
        ),
        store=store,
        task_id=task_id,
        file_name="retry.bin",
        download_id="fid-retry",
        callbacks=DownloadCallbacks(progress=progress),
        control=DownloadTaskControl(),
    )

    assert result is not None and result.status == "已完成"
    assert local_path.read_bytes() == content
    # Baseline 0, first attempt [4, 8], retry rewinds to 0 and climbs to the
    # full size; the merge stage re-emits it as the final value.
    assert values == [0, 4, 8, 0, 4, 8, 12, 16, 17, 17]
    rewind = [index for index in range(1, len(values)) if values[index] < values[index - 1]]
    assert rewind == [3]


class _StubClient:
    def get_download_info(self, download_id: str) -> DownloadInfo:
        return DownloadInfo(url="https://download.example.test/file")


def _service(tmp_path: Path, executor, execute) -> FileBrowserService:
    return FileBrowserService(
        _StubClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=DownloadTaskStore(tmp_path / "downloads"),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1, executor=executor),
        upload_engine=UploadEngine(execute=execute, max_concurrent_uploads=1),
    )


def test_service_batches_download_progress_and_delivers_status_once(tmp_path: Path) -> None:
    received: list[object] = []

    def executor(task, control, callbacks):
        for done in range(1, 31):
            assert callbacks.progress is not None
            callbacks.progress(done, 60)
        # Wait (bounded) until the hub actually delivers a progress-only
        # frame, so the batch assertion never depends on a fixed sleep.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any(event.status == "下载中" and event.bytes_done > 0 for event in received):
                break
            time.sleep(0.005)
        for done in range(31, 61):
            callbacks.progress(done, 60)
        return DownloadResult("已完成", task.task_id, task.local_path)

    service = _service(tmp_path, executor, lambda spec, control, progress: None)
    try:
        service.set_download_event_callback(received.append)
        item = WopanItem(
            item_id="f-1", name="file.bin", kind=WopanItemKind.FILE, download_id="fid-1"
        )
        service.submit_download(item, tmp_path / "file.bin")
        _wait_until(lambda: any(event.status == "已完成" for event in received))
        statuses = [event.status for event in received]
        assert statuses.count("等待中") == 1
        assert statuses.count("下载中") >= 2  # one status + at least one batch
        assert statuses.count("已完成") == 1
        assert received[-1].status == "已完成"
        assert received[-1].bytes_done == 60
        # 60 callbacks over two bursts collapse into two progress batches.
        progress_frames = [event for event in received if event.status == "下载中"]
        assert len(progress_frames) < 20
    finally:
        service.close_downloads()
        service.close_uploads()


def test_service_batches_upload_progress_and_delivers_status_once(tmp_path: Path) -> None:
    received: list[object] = []

    def execute(spec, control, progress):
        for part in range(1, 6):
            progress(part * MIB, 10 * MIB)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any(event.status == "上传中" and event.bytes_done > 0 for event in received):
                break
            time.sleep(0.005)
        for part in range(6, 11):
            progress(part * MIB, 10 * MIB)
        return WopanItem(
            item_id="u-1",
            name=spec.resolved_name,
            kind=WopanItemKind.FILE,
            size=10 * MIB,
        )

    service = _service(tmp_path, lambda task, control, callbacks: None, execute)
    local_path = tmp_path / "up.bin"
    local_path.write_bytes(b"x")
    try:
        service.set_upload_event_callback(received.append)
        service.submit_upload("0", local_path, "up.bin")
        _wait_until(lambda: any(event.status == "已完成" for event in received))
        statuses = [event.status for event in received]
        assert statuses.count("等待中") == 1
        assert statuses.count("上传中") >= 2  # one status + at least one batch
        assert statuses.count("已完成") == 1
        assert received[-1].status == "已完成"
        assert received[-1].bytes_done == 10 * MIB
        assert len(received) < 15
    finally:
        service.close_downloads()
        service.close_uploads()


def test_repeated_terminal_events_are_delivered_once(tmp_path: Path) -> None:
    received: list[object] = []
    service = _service(
        tmp_path, lambda task, control, callbacks: None, lambda spec, control, progress: None
    )
    try:
        service.set_download_event_callback(received.append)
        service.set_upload_event_callback(received.append)
        download_event = DownloadTaskEvent(
            task_id="d", status="已完成", bytes_done=10, total_bytes=10
        )
        upload_event = UploadTaskEvent(
            task_id="u", status="已完成", bytes_done=10, total_bytes=10
        )
        service._route_download_event(download_event)  # type: ignore[attr-defined]
        service._route_download_event(download_event)  # type: ignore[attr-defined]
        service._route_upload_event(upload_event)  # type: ignore[attr-defined]
        service._route_upload_event(upload_event)  # type: ignore[attr-defined]
        _wait_until(lambda: len(received) == 2)
        time.sleep(0.15)
        assert [(type(event).__name__, event.task_id) for event in received] == [
            ("DownloadTaskEvent", "d"),
            ("UploadTaskEvent", "u"),
        ]
    finally:
        service.close_downloads()
        service.close_uploads()


def test_service_without_observer_skips_the_hub(tmp_path: Path) -> None:
    def executor(task, control, callbacks):
        assert callbacks.progress is not None
        callbacks.progress(1, 1)
        return DownloadResult("已完成", task.task_id, task.local_path)

    service = _service(tmp_path, executor, lambda spec, control, progress: None)
    try:
        item = WopanItem(
            item_id="f-2", name="quiet.bin", kind=WopanItemKind.FILE, download_id="fid-2"
        )
        service.submit_download(item, tmp_path / "quiet.bin")
        assert service.upload_records() == ()
        time.sleep(0.05)
        assert service._progress_hub.pending_count() == 0  # type: ignore[attr-defined]
    finally:
        service.close_downloads()
        service.close_uploads()


def test_detached_observer_receives_nothing_more(tmp_path: Path) -> None:
    received: list[object] = []
    service = _service(
        tmp_path, lambda task, control, callbacks: None, lambda spec, control, progress: None
    )
    try:
        service.set_download_event_callback(received.append)
        service.set_download_event_callback(None)
        service.set_upload_event_callback(None)
        service._deliver_status(  # type: ignore[attr-defined]
            ProgressSnapshot(direction="download", task_id="d", bytes_done=1, status="下载中")
        )
        service._deliver_event(  # type: ignore[attr-defined]
            ProgressSnapshot(direction="download", task_id="d", bytes_done=1, payload=object())
        )
        service._deliver_event(  # type: ignore[attr-defined]
            ProgressSnapshot(direction="upload", task_id="u", bytes_done=1, payload=object())
        )
        assert received == []
    finally:
        service.close_downloads()
        service.close_uploads()
