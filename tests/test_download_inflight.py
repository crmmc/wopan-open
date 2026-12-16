"""T05: continuous in-flight part scheduling instead of per-batch barriers."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from openwopan.storage.settings import AppSettings
from openwopan.tasks import download
from openwopan.tasks.download import (
    DownloadCallbacks,
    DownloadError,
    DownloadTaskControl,
    DownloadTaskStore,
    download_url,
)

BYTES_PER_MB = 4
PART_SIZE = 16
TEST_URL = "https://download.example.test/file"


def _content(part_count: int) -> bytes:
    return bytes(range(part_count * PART_SIZE))


def _parse_range(value: str) -> tuple[int, int]:
    start_text, end_text = value.split("=", 1)[1].split("-", 1)
    return int(start_text), int(end_text)


def _part_response(content: bytes, request: httpx.Request) -> httpx.Response:
    start, end = _parse_range(request.headers["Range"])
    return httpx.Response(
        206,
        headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
        content=content[start : end + 1],
    )


def _download(
    handler,
    local_path: Path,
    store: DownloadTaskStore,
    *,
    callbacks: DownloadCallbacks | None = None,
    control: DownloadTaskControl | None = None,
    max_threads: int = 2,
    url: str = TEST_URL,
    refresh_url: Callable[[], str] | None = None,
):
    return download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        url,
        local_path,
        settings=AppSettings(
            max_download_threads=max_threads,
            download_part_mode="fixed",
            download_part_size_mb=4,
            retry_max_attempts=0,
        ),
        store=store,
        task_id="t1",
        file_name=local_path.name,
        download_id="fid-1",
        refresh_url=refresh_url,
        callbacks=callbacks,
        control=control,
    )


def _run_in_thread(result: list, call: Callable[[], object]) -> threading.Thread:
    def run() -> None:
        try:
            result.append(call())
        except DownloadError as exc:
            result.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_slow_part_refills_idle_slots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1: a blocked part must not keep the remaining slots idle."""
    monkeypatch.setattr(download, "BYTES_PER_MB", BYTES_PER_MB)
    part_count = 9
    blocked_index = 3
    content = _content(part_count)
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    blocked_entered = threading.Event()
    release_blocked = threading.Event()
    connection_log: list[tuple[int, int]] = []
    active_peak = 0
    active_now = 0
    active_lock = threading.Lock()
    progress_condition = threading.Condition()
    progress_values: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active_peak, active_now
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        index = _parse_range(request.headers["Range"])[0] // PART_SIZE
        with active_lock:
            active_now += 1
            active_peak = max(active_peak, active_now)
        try:
            if index == blocked_index:
                blocked_entered.set()
                assert release_blocked.wait(10)
            return _part_response(content, request)
        finally:
            with active_lock:
                active_now -= 1

    def progress(done: int, _total: int | None) -> None:
        with progress_condition:
            progress_values.append(done)
            progress_condition.notify_all()

    def wait_for_bytes(minimum: int, timeout: float = 10.0) -> int:
        with progress_condition:
            progress_condition.wait_for(
                lambda: any(value >= minimum for value in progress_values), timeout
            )
            return max(progress_values, default=0)

    result: list = []
    thread = _run_in_thread(
        result,
        lambda: _download(
            handler,
            local_path,
            store,
            callbacks=DownloadCallbacks(
                connections=lambda a, m: connection_log.append((a, m)), progress=progress
            ),
            max_threads=4,
        ),
    )
    try:
        assert blocked_entered.wait(10)
        # All other eight parts must finish while the blocked one is still held.
        assert wait_for_bytes((part_count - 1) * PART_SIZE) == (part_count - 1) * PART_SIZE
        assert not release_blocked.is_set()
    finally:
        release_blocked.set()
        thread.join(10)

    assert not thread.is_alive()
    assert result[0].status == "已完成"
    assert hashlib.sha256(local_path.read_bytes()).digest() == hashlib.sha256(content).digest()
    assert max(active for active, _ in connection_log) == 4
    assert {maximum for _, maximum in connection_log} == {4}
    assert active_peak <= 4


def test_cancel_stops_dispatch_of_pending_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: after cancel is requested, no new part request may start."""
    monkeypatch.setattr(download, "BYTES_PER_MB", BYTES_PER_MB)
    content = _content(4)
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    control = DownloadTaskControl()
    cancel_requested = threading.Event()
    both_blocked = threading.Event()
    release_blocked = threading.Event()
    started: list[int] = []
    late_requests: list[int] = []
    started_lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        index = _parse_range(request.headers["Range"])[0] // PART_SIZE
        with started_lock:
            started.append(index)
            if {1, 2} <= set(started):
                both_blocked.set()
        if cancel_requested.is_set():
            late_requests.append(index)
        if index in (1, 2):
            assert release_blocked.wait(10)
        return _part_response(content, request)

    result: list = []
    thread = _run_in_thread(
        result, lambda: _download(handler, local_path, store, control=control, max_threads=2)
    )
    try:
        assert both_blocked.wait(10)
        cancel_requested.set()
        control.request_cancel()
        # Part 3 is still pending; releasing the two in-flight parts must not
        # make the scheduler dispatch it.
        release_blocked.set()
    finally:
        release_blocked.set()
        thread.join(10)

    assert not thread.is_alive()
    assert result[0].status == "已取消"
    assert sorted(set(started)) == [0, 1, 2]
    assert late_requests == []
    assert not local_path.exists()
    state = store.load("t1")
    assert state is not None and state.status == "已取消"


def test_old_url_success_survives_url_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: a refresh must not roll back parts already confirmed on the old URL."""
    monkeypatch.setattr(download, "BYTES_PER_MB", BYTES_PER_MB)
    content = _content(4)
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    expired_url = "https://download.example.test/expired"
    fresh_url = "https://download.example.test/fresh"
    requests: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        index = _parse_range(request.headers["Range"])[0] // PART_SIZE
        url = str(request.url)
        requests.append((url, index))
        if url == expired_url and index == 1 and requests.count((url, index)) == 1:
            return httpx.Response(403)
        return _part_response(content, request)

    result = _download(
        handler,
        local_path,
        store,
        url=expired_url,
        refresh_url=lambda: fresh_url,
    )

    assert result.status == "已完成"
    assert local_path.read_bytes() == content
    # Parts 0 and 2 succeeded on the old URL once and were never invalidated.
    assert requests.count((expired_url, 0)) == 1
    assert requests.count((expired_url, 2)) == 1
    assert [url for url, index in requests if index == 1] == [expired_url, fresh_url]
    assert store.load("t1") is None  # completed tasks are removed by the merge path


def test_range_unsupported_joins_inflight_workers_before_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 200 answer still fails explicitly and no worker writes after cleanup."""
    monkeypatch.setattr(download, "BYTES_PER_MB", BYTES_PER_MB)
    content = _content(3)
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    unsupported_seen = threading.Event()
    release_blocked = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        index = _parse_range(request.headers["Range"])[0] // PART_SIZE
        if index == 1:
            assert release_blocked.wait(10)
            return _part_response(content, request)
        if index == 2:
            unsupported_seen.set()
            return httpx.Response(200, content=content)
        return _part_response(content, request)

    result: list = []
    thread = _run_in_thread(
        result, lambda: _download(handler, local_path, store, max_threads=2)
    )
    try:
        assert unsupported_seen.wait(10)
    finally:
        release_blocked.set()
        thread.join(10)

    assert not thread.is_alive()
    assert len(result) == 1 and isinstance(result[0], DownloadError)
    assert str(result[0]) == "服务器不支持断点续传下载"
    state = store.load("t1")
    assert state is not None and state.status == "失败"
    assert state.error == "服务器不支持断点续传下载"
    assert state.parts == []
    assert not local_path.exists()
    assert not store.task_temp_dir("t1").exists()
