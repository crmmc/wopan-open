from __future__ import annotations

import errno
import hashlib
import logging
import os
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

import httpx
import pytest
from stalled_http_source import StalledHTTPSource, StalledRangesHTTPSource

from openwopan.storage.settings import AppSettings
from openwopan.tasks import download
from openwopan.tasks.download import (
    DownloadCallbacks,
    DownloadError,
    DownloadPartRecord,
    DownloadTaskControl,
    DownloadTaskState,
    DownloadTaskStore,
    _build_parts,
    _clear_parts_if_plan_changed,
    _compute_md5,
    _download_part_size,
    _merge_parts,
    _read_content_length,
    _read_non_negative_int,
    _read_optional_non_negative_int,
    _read_optional_positive_int,
    _read_status,
    _read_task_state,
    _read_text,
    _replace_output_file,
    _validate_existing_parts,
    download_url,
    make_download_task_id,
)


def test_download_url_reuses_valid_completed_parts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    content = b"abcdefghijklmnopq"
    local_path = tmp_path / "report.bin"
    store = DownloadTaskStore(tmp_path / "store")
    task_id = make_download_task_id("fid-1", local_path)
    requested_ranges: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        range_header = request.headers.get("Range")
        requested_ranges.append(range_header or "")
        start, end = _parse_range(range_header)
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
            content=content[start : end + 1],
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    settings = AppSettings(
        max_download_threads=2,
        download_part_mode="fixed",
        download_part_size_mb=4,
    )
    control = _PauseAfterFirstPart()

    paused = download_url(
        client,
        "https://download.example.test/file",
        local_path,
        settings=settings,
        store=store,
        task_id=task_id,
        file_name="report.bin",
        download_id="fid-1",
        callbacks=DownloadCallbacks(),
        control=control,
    )

    assert paused.status == "已暂停"
    assert store.load(task_id) is not None
    assert requested_ranges == ["bytes=0-15", "bytes=16-16"]

    resumed = download_url(
        client,
        "https://download.example.test/file",
        local_path,
        settings=settings,
        store=store,
        task_id=task_id,
        file_name="report.bin",
        download_id="fid-1",
        callbacks=DownloadCallbacks(),
    )

    assert resumed.status == "已完成"
    assert local_path.read_bytes() == content
    assert requested_ranges == ["bytes=0-15", "bytes=16-16", "bytes=16-16"]


class _ChunkedRangeStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self):
        yield from self._chunks


def test_range_download_pause_persists_partial_part_and_resumes_offset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    monkeypatch.setattr(download, "DOWNLOAD_CHUNK_SIZE", 4)
    content = b"abcdefghijklmnopq"
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    task_id = "t1"
    requested_ranges: list[str] = []
    control = DownloadTaskControl()
    pause_after = 4

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        range_header = request.headers["Range"]
        requested_ranges.append(range_header)
        start, end = _parse_range(range_header)
        if start == 0:
            return httpx.Response(
                206,
                headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
                stream=_ChunkedRangeStream([content[:pause_after], content[pause_after : end + 1]]),
            )
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
            content=content[start : end + 1],
        )

    def pause_after_first_chunk(done: int, _total: int | None) -> None:
        if done == pause_after:
            control.request_pause()

    first = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        local_path,
        settings=_range_settings(),
        store=store,
        task_id=task_id,
        file_name="out.bin",
        download_id="fid-1",
        callbacks=DownloadCallbacks(progress=pause_after_first_chunk),
        control=control,
    )

    assert first.status == "已暂停"
    state = store.load(task_id)
    assert state is not None
    assert state.bytes_done == pause_after
    assert state.parts[0].actual_size == pause_after
    assert state.parts[0].md5 == _compute_md5(store.part_downloading_path(task_id, 0))
    assert store.part_downloading_path(task_id, 0).read_bytes() == content[:pause_after]

    second = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        local_path,
        settings=_range_settings(),
        store=store,
        task_id=task_id,
        file_name="out.bin",
        download_id="fid-1",
    )

    assert second.status == "已完成"
    assert local_path.read_bytes() == content
    assert requested_ranges == ["bytes=0-15", "bytes=4-15", "bytes=16-16"]


def test_range_pause_after_last_byte_keeps_completed_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    monkeypatch.setattr(download, "DOWNLOAD_CHUNK_SIZE", 16)
    content = b"abcdefghijklmnopq"
    control = DownloadTaskControl()
    store = DownloadTaskStore(tmp_path / "store")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        start, end = _parse_range(request.headers["Range"])
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
            content=content[start : end + 1],
        )

    def pause_on_complete_part(done: int, _total: int | None) -> None:
        if done == 16:
            control.request_pause()

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        tmp_path / "out.bin",
        settings=_range_settings(),
        store=store,
        task_id="last-byte",
        file_name="out.bin",
        control=control,
        callbacks=DownloadCallbacks(progress=pause_on_complete_part),
    )

    assert result.status == "已暂停"
    state = store.load("last-byte")
    assert state is not None and state.bytes_done == 16
    assert state.parts[0].actual_size == 16
    assert store.part_path("last-byte", 0).read_bytes() == content[:16]


def test_range_resume_rejects_wrong_content_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    content = b"abcdefghijklmnopq"
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    partial_path = store.part_downloading_path("t1", 0)
    partial_path.parent.mkdir(parents=True)
    partial_path.write_bytes(content[:4])
    state = _state(
        task_id="t1",
        save_path=local_path,
        parts=[DownloadPartRecord(0, 0, 15, 16, 4, _compute_md5(partial_path))],
    )
    state.total_bytes = len(content)
    state.part_size = 16
    store.save(state)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        assert request.headers["Range"] == "bytes=4-15"
        return httpx.Response(
            206,
            headers={"Content-Range": "bytes 4-15/999"},
            content=content[:12],
        )

    with pytest.raises(DownloadError, match="分片下载失败"):
        download_url(
            httpx.Client(transport=httpx.MockTransport(handler)),
            "https://download.example.test/file",
            local_path,
            settings=_range_settings(retries=0),
            store=store,
            task_id="t1",
            file_name="out.bin",
        )

    assert not local_path.exists()
    assert not partial_path.exists()
    failed = store.load("t1")
    assert failed is not None and failed.parts == []


def test_range_download_rejects_wrong_initial_content_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    content = b"abcdefghijklmnopq"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        assert request.headers["Range"] == "bytes=0-15"
        return httpx.Response(
            206,
            headers={"Content-Range": "bytes 1-16/17"},
            content=content[1:17],
        )

    with pytest.raises(DownloadError, match="分片下载失败"):
        download_url(
            httpx.Client(transport=httpx.MockTransport(handler)),
            "https://download.example.test/file",
            tmp_path / "out.bin",
            settings=_range_settings(retries=0),
            store=DownloadTaskStore(tmp_path / "store"),
            task_id="initial-range",
            file_name="out.bin",
        )

    assert not (tmp_path / "out.bin").exists()


def test_validate_existing_parts_keeps_valid_partial_part(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    parts = _build_parts(8, 8)
    partial_path = store.part_downloading_path("t1", 0)
    partial_path.parent.mkdir(parents=True, exist_ok=True)
    partial_path.write_bytes(b"abcd")
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[
            DownloadPartRecord(
                index=0,
                start=0,
                end=7,
                expected_size=8,
                actual_size=4,
                md5=_compute_md5(partial_path),
            )
        ],
    )
    store.save(state)

    downloaded, reusable = _validate_existing_parts(store, state, parts)

    assert downloaded == 4
    assert reusable == set()
    assert partial_path.read_bytes() == b"abcd"
    restored = store.load("t1")
    assert restored is not None
    assert restored.parts[0].actual_size == 4


def test_download_url_refreshes_expired_range_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    content = b"abcdefghijklmnopq"
    local_path = tmp_path / "refresh.bin"
    store = DownloadTaskStore(tmp_path / "store")
    urls: list[str] = []
    refresh_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        urls.append(str(request.url))
        if str(request.url) == "https://download.example.test/expired":
            return httpx.Response(403)
        start, end = _parse_range(request.headers.get("Range"))
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
            content=content[start : end + 1],
        )

    def refresh_url() -> str:
        nonlocal refresh_calls
        refresh_calls += 1
        return "https://download.example.test/fresh"

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/expired",
        local_path,
        settings=AppSettings(
            max_download_threads=2,
            download_part_mode="fixed",
            download_part_size_mb=4,
        ),
        store=store,
        task_id=make_download_task_id("fid-1", local_path),
        file_name="refresh.bin",
        download_id="fid-1",
        refresh_url=refresh_url,
    )

    assert result.status == "已完成"
    assert refresh_calls == 1
    assert "https://download.example.test/fresh" in urls
    assert local_path.read_bytes() == content


def test_download_url_retries_rate_limited_part(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    monkeypatch.setattr(download.time, "sleep", lambda _seconds: None)
    content = b"abcdefghijklmnopq"
    local_path = tmp_path / "rate-limit.bin"
    first_part_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal first_part_attempts
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        range_header = request.headers.get("Range")
        if range_header == "bytes=0-15" and first_part_attempts == 0:
            first_part_attempts += 1
            return httpx.Response(429)
        start, end = _parse_range(range_header)
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
            content=content[start : end + 1],
        )

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        local_path,
        settings=AppSettings(
            max_download_threads=2,
            download_part_mode="fixed",
            download_part_size_mb=4,
        ),
        store=DownloadTaskStore(tmp_path / "store"),
        task_id=make_download_task_id("fid-1", local_path),
        file_name="rate-limit.bin",
        download_id="fid-1",
    )

    assert result.status == "已完成"
    assert first_part_attempts == 1
    assert local_path.read_bytes() == content


class _PauseAfterFirstPart(DownloadTaskControl):
    def __init__(self) -> None:
        super().__init__()
        self._range_count = 0

    def stop_result(self) -> download.PartResult | None:
        if self._range_count >= 2:
            return "paused"
        return super().stop_result()

    def register_response(self, part_index: int, response: httpx.Response) -> None:
        self._range_count += 1
        super().register_response(part_index, response)


def _parse_range(value: str | None) -> tuple[int, int]:
    assert value is not None
    range_value = value.split("=", 1)[1]
    start_text, end_text = range_value.split("-", 1)
    return int(start_text), int(end_text)


# ---------------------------------------------------------------------------
# Coverage additions: store, control, single-stream, range and helper paths
# ---------------------------------------------------------------------------


def _state(
    task_id: str = "task-1",
    save_path: Path | None = None,
    parts: list[DownloadPartRecord] | None = None,
) -> DownloadTaskState:
    return DownloadTaskState(
        task_id=task_id,
        file_name="file.bin",
        save_path=save_path or Path("/tmp/file.bin"),
        parts=parts or [],
    )


def _part_record(index: int, start: int, end: int) -> DownloadPartRecord:
    return DownloadPartRecord(
        index=index,
        start=start,
        end=end,
        expected_size=end - start + 1,
        actual_size=end - start + 1,
        md5="0" * 32,
    )


# -- DownloadTaskControl -----------------------------------------------------


class _CloseErrorResponse:
    def close(self) -> None:
        raise RuntimeError("response already closed")


def test_control_stop_result_reports_pause_and_cancel() -> None:
    control = DownloadTaskControl()

    assert control.stop_result() is None
    control.request_pause()
    assert control.stop_result() == "paused"
    control.request_cancel(cleanup=True)
    assert control.stop_result() == "cancelled"
    assert control.cleanup_on_cancel is True


def test_control_pause_and_cancel_close_registered_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control = DownloadTaskControl()
    closed: list[bool] = []

    class _Response:
        def close(self) -> None:
            closed.append(True)

    control.register_response(0, _Response())  # type: ignore[arg-type]
    control.request_pause()
    assert closed == [True]

    control.request_cancel()  # pause cleared the registry: nothing left to close
    assert closed == [True]


def test_control_pause_and_cancel_close_every_registered_response() -> None:
    control = DownloadTaskControl()
    closed: list[int] = []

    class _Response:
        def __init__(self, index: int) -> None:
            self.index = index

        def close(self) -> None:
            closed.append(self.index)

    control.register_response(0, _Response(0))  # type: ignore[arg-type]
    control.register_response(1, _Response(1))  # type: ignore[arg-type]
    control.request_pause()
    assert sorted(closed) == [0, 1]

    control.register_response(2, _Response(2))  # type: ignore[arg-type]
    control.register_response(3, _Response(3))  # type: ignore[arg-type]
    control.request_cancel()
    assert sorted(closed) == [0, 1, 2, 3]


def test_control_unregister_response_only_removes_its_own_registration() -> None:
    control = DownloadTaskControl()
    closed: list[str] = []

    class _Response:
        def __init__(self, name: str) -> None:
            self.name = name

        def close(self) -> None:
            closed.append(self.name)

    first = _Response("first")
    second = _Response("second")
    control.register_response(0, first)  # type: ignore[arg-type]
    control.register_response(1, second)  # type: ignore[arg-type]
    control.unregister_response(0, first)  # type: ignore[arg-type]
    control.unregister_response(0, second)  # type: ignore[arg-type]
    control.request_pause()
    assert closed == ["second"]

    old = _Response("old")
    new = _Response("new")
    control.register_response(2, old)  # type: ignore[arg-type]
    control.register_response(2, new)  # type: ignore[arg-type]
    control.unregister_response(2, old)  # type: ignore[arg-type]
    control.request_cancel()
    assert closed == ["second", "new"]


def test_control_close_response_swallows_runtime_error() -> None:
    control = DownloadTaskControl()
    control.register_response(0, _CloseErrorResponse())  # type: ignore[arg-type]

    control.request_pause()  # must not raise

    assert control.stop_result() == "paused"


def test_control_close_response_continues_after_runtime_error() -> None:
    control = DownloadTaskControl()
    closed: list[str] = []

    class _GoodResponse:
        def close(self) -> None:
            closed.append("good")

    control.register_response(0, _CloseErrorResponse())  # type: ignore[arg-type]
    control.register_response(1, _GoodResponse())  # type: ignore[arg-type]

    control.request_pause()

    assert closed == ["good"]
    assert control.stop_result() == "paused"


def test_control_close_response_shuts_down_network_socket_first() -> None:
    control = DownloadTaskControl()
    events: list[tuple[str, object]] = []

    class _Sock:
        def shutdown(self, how: int) -> None:
            events.append(("shutdown", how))

    class _Stream:
        def get_extra_info(self, info: str) -> object:
            return _Sock() if info == "socket" else None

    class _Response:
        extensions = {"network_stream": _Stream()}

        def close(self) -> None:
            events.append(("close", None))

    control.register_response(0, _Response())  # type: ignore[arg-type]
    control.request_pause()

    assert events == [("shutdown", socket.SHUT_RDWR), ("close", None)]


def test_control_close_response_tolerates_missing_or_closed_socket() -> None:
    closed_sock = socket.socket()
    closed_sock.close()

    class _ClosedStream:
        def get_extra_info(self, info: str) -> object:
            return closed_sock if info == "socket" else None

    class _ClosedSocketResponse:
        extensions = {"network_stream": _ClosedStream()}

        def close(self) -> None:
            pass

    class _NoExtensionResponse:
        extensions = {"http_version": b"HTTP/1.1"}

        def close(self) -> None:
            pass

    control = DownloadTaskControl()
    control.register_response(0, _ClosedSocketResponse())  # type: ignore[arg-type]
    control.request_pause()  # closed socket: must not raise
    assert control.stop_result() == "paused"

    control.register_response(1, _NoExtensionResponse())  # type: ignore[arg-type]
    control.request_cancel()  # no network_stream: falls back to response.close()
    assert control.stop_result() == "cancelled"


class _TrackingControl(DownloadTaskControl):
    def __init__(self) -> None:
        super().__init__()
        self.response_active = threading.Event()

    def register_response(self, part_index: int, response: httpx.Response) -> None:
        super().register_response(part_index, response)
        self.response_active.set()


@pytest.mark.parametrize(
    ("action", "expected_status"),
    [("pause", "已暂停"), ("cancel", "已取消")],
)
def test_stalled_source_stop_unblocks_worker_without_read_timeout(
    tmp_path: Path,
    action: str,
    expected_status: str,
) -> None:
    source = StalledHTTPSource()
    client = httpx.Client(
        timeout=httpx.Timeout(connect=5.0, read=None, write=5.0, pool=5.0),
        trust_env=False,
    )
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    control = _TrackingControl()
    results: list[object] = []

    def run() -> None:
        try:
            results.append(
                download_url(
                    client,
                    source.url,
                    local_path,
                    settings=_range_settings(),
                    store=store,
                    task_id="stalled",
                    file_name="out.bin",
                    control=control,
                )
            )
        except DownloadError as exc:
            results.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert source.partial_sent.wait(5)
        assert control.response_active.wait(5)
        partial = store.part_downloading_path("stalled", 0)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (
            partial.exists() and partial.stat().st_size > 0
        ):
            time.sleep(0.005)
        assert partial.exists() and partial.stat().st_size > 0
        partial_bytes = partial.stat().st_size

        started = time.monotonic()
        if action == "pause":
            control.request_pause()
        else:
            control.request_cancel()
        thread.join(1.0)
        elapsed = time.monotonic() - started
        assert not thread.is_alive()
        assert elapsed < 1.0
        print(
            f"stalled_stop action={action} elapsed_ms={elapsed * 1000:.2f} "
            f"status={expected_status} partial_bytes={partial_bytes}"
        )
    finally:
        source.close()
        client.close()
        thread.join(1.0)

    result = results[0]
    assert result.status == expected_status  # type: ignore[attr-defined]
    state = store.load("stalled")
    assert state is not None and state.status == expected_status
    assert not local_path.exists()
    if action == "pause":
        assert len(state.parts) == 1 and state.parts[0].actual_size > 0
        assert partial.exists()
    else:
        assert state.parts == []
        assert not partial.exists()


_MULTI_STALL_PART_SIZE = 1024 * 1024
_MULTI_STALL_QUICK_PARTS = 3
_MULTI_STALL_BLOCKED_PARTS = 4


def _multi_stall_settings() -> AppSettings:
    return AppSettings(
        max_download_threads=4,
        download_part_mode="fixed",
        download_part_size_mb=4,
        retry_max_attempts=0,
    )


@pytest.mark.parametrize(
    ("action", "expected_status"),
    [("pause", "已暂停"), ("cancel", "已取消")],
)
def test_multi_part_stall_stop_closes_all_in_flight_responses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    expected_status: str,
) -> None:
    """CR-02: pause/cancel must wake every blocked Range worker, not just one."""
    monkeypatch.setattr(download, "BYTES_PER_MB", _MULTI_STALL_PART_SIZE // 4)
    total_parts = _MULTI_STALL_QUICK_PARTS + _MULTI_STALL_BLOCKED_PARTS
    total_size = _MULTI_STALL_PART_SIZE * total_parts
    content = (bytes(range(256)) * (total_size // 256 + 1))[:total_size]
    partial_bytes = download.DOWNLOAD_CHUNK_SIZE
    source = StalledRangesHTTPSource(
        content=content,
        stall_from=_MULTI_STALL_PART_SIZE * _MULTI_STALL_QUICK_PARTS,
        partial_bytes=partial_bytes,
    )
    client = httpx.Client(
        timeout=httpx.Timeout(connect=5.0, read=None, write=5.0, pool=5.0),
        trust_env=False,
    )
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    control = DownloadTaskControl()
    results: list[object] = []
    blocked_indexes = range(_MULTI_STALL_QUICK_PARTS, total_parts)

    def run() -> None:
        try:
            results.append(
                download_url(
                    client,
                    source.url,
                    local_path,
                    settings=_multi_stall_settings(),
                    store=store,
                    task_id="multi-stall",
                    file_name="out.bin",
                    control=control,
                )
            )
        except DownloadError as exc:
            results.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert source.wait_stalled(_MULTI_STALL_BLOCKED_PARTS)
        partial_paths = [
            store.part_downloading_path("multi-stall", index) for index in blocked_indexes
        ]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not all(
            path.exists() and path.stat().st_size >= partial_bytes for path in partial_paths
        ):
            time.sleep(0.005)
        assert all(
            path.exists() and path.stat().st_size == partial_bytes for path in partial_paths
        )

        started = time.monotonic()
        if action == "pause":
            control.request_pause()
        else:
            control.request_cancel()
        thread.join(1.0)
        elapsed = time.monotonic() - started
        assert not thread.is_alive()
        assert elapsed < 1.0

        result = results[0]
        assert result.status == expected_status  # type: ignore[attr-defined]
        state = store.load("multi-stall")
        assert state is not None and state.status == expected_status
        assert not local_path.exists()
        if action == "pause":
            assert len(state.parts) == total_parts
            blocked_sizes = [
                part.actual_size for part in state.parts if part.index in blocked_indexes
            ]
            assert blocked_sizes == [partial_bytes] * _MULTI_STALL_BLOCKED_PARTS
            source.release.set()
            resumed = download_url(
                client,
                source.url,
                local_path,
                settings=_multi_stall_settings(),
                store=store,
                task_id="multi-stall",
                file_name="out.bin",
            )
            assert resumed.status == "已完成"
            assert local_path.read_bytes() == content
            suffix_ranges = {
                f"bytes={index * _MULTI_STALL_PART_SIZE + partial_bytes}-"
                f"{index * _MULTI_STALL_PART_SIZE + _MULTI_STALL_PART_SIZE - 1}"
                for index in blocked_indexes
            }
            assert suffix_ranges <= set(source.request_ranges)
        else:
            assert state.parts == []
            assert not any(
                store.part_downloading_path("multi-stall", index).exists()
                for index in blocked_indexes
            )
            source.release.set()
            retried = download_url(
                client,
                source.url,
                local_path,
                settings=_multi_stall_settings(),
                store=store,
                task_id="multi-stall",
                file_name="out.bin",
            )
            assert retried.status == "已完成"
            assert local_path.read_bytes() == content
    finally:
        source.close()
        client.close()
        thread.join(2.0)


# -- DownloadTaskStore -------------------------------------------------------


def test_store_paths_and_load_missing_task(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)

    assert store.root_path == tmp_path
    assert store.task_path("t") == tmp_path / "tasks" / "t.json"
    assert store.task_temp_dir("t") == tmp_path / "parts" / "t"
    assert store.part_path("t", 2) == tmp_path / "parts" / "t" / "part2"
    assert store.merged_path("t") == tmp_path / "parts" / "t" / "merged"
    assert store.load("missing") is None


@pytest.mark.parametrize(
    "content",
    [b"not json", b"[1, 2]", b'"text"'],
)
def test_store_load_rejects_invalid_metadata(tmp_path: Path, content: bytes) -> None:
    store = DownloadTaskStore(tmp_path)
    store.task_path("task-1").parent.mkdir(parents=True)
    store.task_path("task-1").write_bytes(content)

    assert store.load("task-1") is None


def test_store_save_and_delete_roundtrip(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    state = _state(save_path=tmp_path / "file.bin")
    store.save(state)
    part_file = store.part_path("task-1", 0)
    part_file.parent.mkdir(parents=True, exist_ok=True)
    part_file.write_bytes(b"part")

    assert store.load("task-1") is not None
    assert store.load("task-1").file_name == "file.bin"  # type: ignore[union-attr]

    store.cleanup_temp("task-1")
    assert store.load("task-1") is not None
    assert not part_file.exists()

    store.delete("task-1")
    assert store.load("task-1") is None
    assert not store.task_temp_dir("task-1").exists()


def test_store_list_records_returns_persisted_records(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    assert store.list_records() == ()

    store.save(_state(task_id="task-1", save_path=tmp_path / "one.bin"))
    store.save(_state(task_id="task-2", save_path=tmp_path / "two.bin"))
    store.task_path("task-3").parent.mkdir(parents=True, exist_ok=True)
    store.task_path("task-3").write_text("broken")

    records = store.list_records()
    assert [record.task_id for record in records] == ["task-1", "task-2"]
    assert records[0].name == "file.bin"


def test_store_update_rejects_missing_task(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)

    with pytest.raises(KeyError, match="unknown download task"):
        store.update("missing", lambda state: setattr(state, "bytes_done", 1))


def test_store_record_part_without_state_is_noop(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)

    store.record_part("missing", _part_record(0, 0, 3))

    assert store.load("missing") is None


def test_store_remove_part_record_updates_state_and_file(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    state = _state(
        task_id="task-1",
        save_path=tmp_path / "file.bin",
        parts=[_part_record(0, 0, 3), _part_record(1, 4, 7)],
    )
    store.save(state)
    part_file = store.part_path("task-1", 0)
    part_file.parent.mkdir(parents=True, exist_ok=True)
    part_file.write_bytes(b"part")

    store.remove_part_record("task-1", 0)

    updated = store.load("task-1")
    assert updated is not None
    assert [part.index for part in updated.parts] == [1]
    assert updated.bytes_done == 4
    assert not part_file.exists()

    store.remove_part_record("missing", 0)  # no state: only unlink runs


# -- download_url argument validation ----------------------------------------


def test_download_url_rejects_empty_url(tmp_path: Path) -> None:
    with pytest.raises(DownloadError, match="下载地址为空"):
        download_url(
            httpx.Client(),
            "",
            tmp_path / "file.bin",
            settings=AppSettings(),
            store=DownloadTaskStore(tmp_path),
            task_id="t",
            file_name="file.bin",
        )


# -- unified Range executor paths ---------------------------------------------


def test_download_missing_file_size_fails_without_fallback(tmp_path: Path) -> None:
    """R7：探测不到文件大小时明确失败，不退回单流下载。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(500)
        return httpx.Response(200, content=b"payload")

    store = DownloadTaskStore(tmp_path / "store")
    statuses: list[str] = []

    with pytest.raises(DownloadError, match="无法获取文件大小"):
        download_url(
            httpx.Client(transport=httpx.MockTransport(handler)),
            "https://download.example.test/file",
            tmp_path / "out.bin",
            settings=AppSettings(),
            store=store,
            task_id="t1",
            file_name="out.bin",
            callbacks=DownloadCallbacks(status=statuses.append),
        )

    assert statuses[-1] == "失败"
    state = store.load("t1")
    assert state is not None and state.status == "失败"
    assert state.error == "无法获取文件大小，无法进行分片下载"
    assert not (tmp_path / "out.bin").exists()


def test_download_zero_byte_file_completes_without_range_request(tmp_path: Path) -> None:
    requests: list[tuple[str, str | None]] = []
    statuses: list[str] = []
    progress: list[tuple[int, int | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.headers.get("Range")))
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "0"})
        return httpx.Response(500)

    store = DownloadTaskStore(tmp_path / "store")
    target = tmp_path / "empty.bin"
    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/empty",
        target,
        settings=AppSettings(),
        store=store,
        task_id="empty-task",
        file_name="empty.bin",
        callbacks=DownloadCallbacks(
            progress=lambda done, total: progress.append((done, total)),
            status=statuses.append,
        ),
    )

    assert result.status == "已完成"
    assert target.exists()
    assert target.stat().st_size == 0
    assert requests == [("HEAD", None)]
    assert (0, 0) in progress
    assert statuses[-1] == "已完成"
    assert not store.task_temp_dir("empty-task").exists()
    state = store.load("empty-task")
    assert state is not None
    assert state.status == "已完成"
    assert state.bytes_done == 0
    assert state.total_bytes == 0
    assert state.error == ""
    assert state.parts == []


def test_download_zero_byte_file_preserves_existing_target(tmp_path: Path) -> None:
    target = tmp_path / "empty.bin"
    target.write_bytes(b"keep this file")
    store = DownloadTaskStore(tmp_path / "store")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "0"})
        pytest.fail("zero-byte download must not send a GET request")

    with pytest.raises(DownloadError, match="下载目标已存在"):
        download_url(
            httpx.Client(transport=httpx.MockTransport(handler)),
            "https://download.example.test/empty",
            target,
            settings=AppSettings(),
            store=store,
            task_id="empty-conflict",
            file_name="empty.bin",
        )

    assert target.read_bytes() == b"keep this file"
    state = store.load("empty-conflict")
    assert state is not None
    assert state.status == "失败"
    assert state.error == "下载目标已存在，请重新选择保存路径"
    assert not store.task_temp_dir("empty-conflict").exists()


def test_download_zero_byte_temp_creation_failure_marks_task_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = DownloadTaskStore(tmp_path / "store")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "0"})
        pytest.fail("zero-byte download must not send a GET request")

    def fail_touch(_path: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "touch", fail_touch)
    with pytest.raises(DownloadError, match="创建空下载文件失败"):
        download_url(
            httpx.Client(transport=httpx.MockTransport(handler)),
            "https://download.example.test/empty",
            tmp_path / "empty.bin",
            settings=AppSettings(),
            store=store,
            task_id="empty-failure",
            file_name="empty.bin",
        )

    state = store.load("empty-failure")
    assert state is not None
    assert state.status == "失败"
    assert state.error == "创建空下载文件失败"
    assert not store.task_temp_dir("empty-failure").exists()


@pytest.mark.parametrize("stop", ["pause", "cancel"])
@pytest.mark.parametrize("after_temp_creation", [False, True])
def test_download_zero_byte_file_stops_without_publishing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    after_temp_creation: bool,
) -> None:
    store = DownloadTaskStore(tmp_path / "store")
    control = DownloadTaskControl()
    target = tmp_path / "empty.bin"

    def request_stop() -> None:
        if stop == "pause":
            control.request_pause()
        else:
            control.request_cancel()

    if after_temp_creation:
        original_touch = Path.touch

        def touch_and_stop(path: Path) -> None:
            original_touch(path)
            request_stop()

        monkeypatch.setattr(Path, "touch", touch_and_stop)
    else:
        request_stop()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "0"})
        pytest.fail("zero-byte download must not send a GET request")

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/empty",
        target,
        settings=AppSettings(),
        store=store,
        task_id="empty-stop",
        file_name="empty.bin",
        control=control,
    )

    assert result.status == ("已暂停" if stop == "pause" else "已取消")
    assert not target.exists()
    assert not store.merged_path("empty-stop").exists()
    state = store.load("empty-stop")
    assert state is not None
    assert state.status == result.status
    assert state.total_bytes == 0
    assert state.bytes_done == 0
    assert state.parts == []


def test_download_single_worker_uses_unified_range_path(tmp_path: Path) -> None:
    """max_download_threads=1 也只是 Range 分片 executor 的单 worker 配置。"""
    requested_ranges: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(CONTENT))})
        range_header = request.headers.get("Range")
        requested_ranges.append(range_header or "")
        start, end = _parse_range(range_header)
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(CONTENT)}"},
            content=CONTENT[start : end + 1],
        )

    settings = AppSettings(
        max_download_threads=1,
        download_part_mode="fixed",
        download_part_size_mb=4,
        retry_max_attempts=0,
    )
    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        tmp_path / "out.bin",
        settings=settings,
        store=DownloadTaskStore(tmp_path / "store"),
        task_id="t1",
        file_name="out.bin",
    )

    assert result.status == "已完成"
    # 4MB 分片规划大于 17 字节文件：单 part 一次 Range 请求覆盖整个文件
    assert requested_ranges == ["bytes=0-16"]
    assert (tmp_path / "out.bin").read_bytes() == CONTENT


class _StopAfterChunks(DownloadTaskControl):
    """Control that requests a stop once stop_result has been polled N times."""

    def __init__(self, result: str, after: int, cleanup: bool = False) -> None:
        super().__init__()
        self._wanted = result
        self._after = after
        self._cleanup = cleanup
        self._polls = 0

    def stop_result(self) -> download.PartResult | None:
        self._polls += 1
        if self._polls >= self._after:
            if self._wanted == "cancelled":
                self.request_cancel(cleanup=self._cleanup)
            else:
                self.request_pause()
            return super().stop_result()  # type: ignore[return-value]
        return super().stop_result()


@pytest.mark.parametrize(
    ("result", "cleanup", "expected_status"),
    [
        ("paused", False, "已暂停"),
        ("cancelled", False, "已取消"),
        ("cancelled", True, "已取消"),
    ],
)
def test_download_stop_during_range_transfer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: str,
    cleanup: bool,
    expected_status: str,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    store = DownloadTaskStore(tmp_path / "store")
    statuses: list[str] = []
    # 3 次轮询：外层批次前 1 次、分片尝试开始 1 次、登记响应后 1 次
    control = _StopAfterChunks(result, 3, cleanup=cleanup)

    download_result = download_url(
        httpx.Client(transport=httpx.MockTransport(_range_handler())),
        "https://download.example.test/file",
        tmp_path / "out.bin",
        settings=_range_settings(),
        store=store,
        task_id="t1",
        file_name="out.bin",
        download_id="fid-1",
        callbacks=DownloadCallbacks(status=statuses.append),
        control=control,
    )

    assert download_result.status == expected_status
    assert statuses[-1] == expected_status
    assert not (tmp_path / "out.bin").exists()
    state = store.load("t1")
    if cleanup:
        assert state is None
    else:
        assert state is not None and state.status == expected_status


@pytest.mark.parametrize(
    "settings",
    [
        AppSettings(),
        AppSettings(max_download_threads=1, download_part_mode="fixed"),
    ],
    ids=["default-workers", "single-worker"],
)
@pytest.mark.parametrize("stop", ["已暂停", "已取消"])
def test_stop_during_stream_read_is_not_reported_as_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: AppSettings, stop: str
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", download.DOWNLOAD_CHUNK_SIZE // 4)
    control = DownloadTaskControl()
    statuses: list[str] = []
    store = DownloadTaskStore(tmp_path / "store")

    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"x" * download.DOWNLOAD_CHUNK_SIZE
            raise httpx.ReadError("response closed during pause")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200, headers={"Content-Length": str(download.DOWNLOAD_CHUNK_SIZE + 1)}
            )
        response_status = 206 if request.headers.get("Range") else 200
        headers = {}
        if response_status == 206:
            start, end = _parse_range(request.headers["Range"])
            headers["Content-Range"] = f"bytes {start}-{end}/{download.DOWNLOAD_CHUNK_SIZE + 1}"
        return httpx.Response(response_status, headers=headers, stream=InterruptedStream())

    def progress(done: int, _total: int | None) -> None:
        if done > 0:
            if stop == "已暂停":
                control.request_pause()
            else:
                control.request_cancel()

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        tmp_path / "out.bin",
        settings=settings,
        store=store,
        task_id="t1",
        file_name="out.bin",
        callbacks=DownloadCallbacks(progress=progress, status=statuses.append),
        control=control,
    )
    state = store.load("t1")
    assert result.status == stop
    assert statuses[-1] == stop
    assert state is not None and state.status == stop
    assert not (tmp_path / "out.bin").exists()


@pytest.mark.parametrize("stop", ["已暂停", "已取消"])
def test_stop_requested_before_registration_closes_the_new_response(
    tmp_path: Path, stop: str
) -> None:
    """A stop whose close snapshot ran before registration still unblocks the worker."""
    control = DownloadTaskControl()
    store = DownloadTaskStore(tmp_path / "store")
    closed: list[bool] = []
    iterated = threading.Event()

    class _NeverReadStream(httpx.SyncByteStream):
        def __iter__(self):
            iterated.set()
            yield CONTENT

        def close(self) -> None:
            closed.append(True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(CONTENT))})
        # The stop lands after the stream opened but before the worker registers
        # the response, so the control's close snapshot cannot see it.
        if stop == "已暂停":
            control.request_pause()
        else:
            control.request_cancel()
        start, end = _parse_range(request.headers["Range"])
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(CONTENT)}"},
            stream=_NeverReadStream(),
        )

    result = _run_ranges(tmp_path, handler, control=control)

    assert result.status == stop
    assert closed == [True]
    assert not iterated.is_set()
    state = store.load("t1")
    assert state is not None and state.status == stop
    assert not (tmp_path / "out.bin").exists()


class _PauseOnPartRemovalStore(DownloadTaskStore):
    """Requests pause while a failing part clears its checkpoint."""

    def __init__(self, root: Path, control: DownloadTaskControl) -> None:
        super().__init__(root)
        self._control = control

    def remove_part_record(self, task_id: str, index: int) -> None:
        super().remove_part_record(task_id, index)
        self._control.request_pause()


def test_pause_wins_over_concurrent_part_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scheduler checks the stop state before turning a part error into failure."""
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    control = DownloadTaskControl()
    store = _PauseOnPartRemovalStore(tmp_path / "store", control)

    result = _run_ranges(
        tmp_path,
        _range_handler({"bytes=0-15": 500}),
        store=store,
        settings=_range_settings(retries=0),
        control=control,
    )

    assert result.status == "已暂停"
    state = store.load("t1")
    assert state is not None and state.status == "已暂停"


def test_download_empty_chunks_are_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    payload = b"payload"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(payload))})
        start, end = _parse_range(request.headers["Range"])
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            stream=_ChunkedRangeStream([b"", payload]),
        )

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        tmp_path / "out.bin",
        settings=_range_settings(),
        store=DownloadTaskStore(tmp_path / "store"),
        task_id="t1",
        file_name="out.bin",
    )

    assert result.status == "已完成"
    assert (tmp_path / "out.bin").read_bytes() == payload


# -- range download failure semantics ----------------------------------------


def _range_settings(retries: int = 0) -> AppSettings:
    return AppSettings(
        max_download_threads=2,
        download_part_mode="fixed",
        download_part_size_mb=4,
        retry_max_attempts=retries,
    )


def _run_ranges(
    tmp_path: Path,
    handler,
    *,
    settings: AppSettings | None = None,
    store: DownloadTaskStore | None = None,
    refresh_url: object = None,
    control: DownloadTaskControl | None = None,
):
    return download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        tmp_path / "out.bin",
        settings=settings or _range_settings(),
        store=store or DownloadTaskStore(tmp_path / "store"),
        task_id="t1",
        file_name="out.bin",
        download_id="fid-1",
        refresh_url=refresh_url,  # type: ignore[arg-type]
        control=control,
    )


CONTENT = b"abcdefghijklmnopq"  # 17 bytes: parts 0-15 and 16-16


def _range_handler(
    status_for_range: dict[str, int] | None = None,
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(CONTENT))})
        range_header = request.headers.get("Range", "")
        status = (status_for_range or {}).get(range_header, 206)
        if status == 206:
            start, end = _parse_range(range_header)
            return httpx.Response(
                206,
                headers={"Content-Range": f"bytes {start}-{end}/{len(CONTENT)}"},
                content=CONTENT[start : end + 1],
            )
        return httpx.Response(status)

    return handler


def test_range_unsupported_fails_without_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R7：服务端忽略 Range 时明确失败，不退回单流执行路径。"""
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(CONTENT))})
        return httpx.Response(200, content=CONTENT)

    store = DownloadTaskStore(tmp_path / "store")
    seeded = _state(task_id="t1", save_path=tmp_path / "out.bin")
    seeded.parts = [_part_record(0, 0, 15)]
    seeded.part_size = 16
    seeded.total_bytes = 99  # remote size changed since last run
    seeded.supports_resume = True
    store.save(seeded)
    stale_part = store.part_path("t1", 0)
    stale_part.parent.mkdir(parents=True, exist_ok=True)
    stale_part.write_bytes(b"x" * 16)

    with pytest.raises(DownloadError, match="服务器不支持断点续传下载"):
        _run_ranges(tmp_path, handler, store=store)

    state = store.load("t1")
    assert state is not None and state.status == "失败"
    assert state.parts == []
    assert state.supports_resume is False
    assert not stale_part.exists()
    assert not (tmp_path / "out.bin").exists()


@pytest.mark.parametrize("cleanup", [False, True])
def test_range_download_cancelled_before_first_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup: bool,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    store = DownloadTaskStore(tmp_path / "store")
    store.save(_state(task_id="t1", save_path=tmp_path / "out.bin"))
    control = DownloadTaskControl()
    control.request_cancel(cleanup=cleanup)

    result = _run_ranges(
        tmp_path,
        _range_handler(),
        store=store,
        control=control,
    )

    assert result.status == "已取消"
    state = store.load("t1")
    if cleanup:
        assert state is None
    else:
        assert state is not None and state.status == "已取消"


@pytest.mark.parametrize("polls_before_stop", [2, 3])
def test_range_download_paused_during_part_transfer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    polls_before_stop: int,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    control = _StopAfterChunks("paused", polls_before_stop)

    result = _run_ranges(tmp_path, _range_handler(), control=control)

    assert result.status == "已暂停"


def test_range_download_failure_removes_partial_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    store = DownloadTaskStore(tmp_path / "store")
    partial_path = store.part_downloading_path("t1", 0)
    partial_path.parent.mkdir(parents=True, exist_ok=True)
    partial_path.write_bytes(CONTENT[:4])
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[
            DownloadPartRecord(
                index=0,
                start=0,
                end=15,
                expected_size=16,
                actual_size=4,
                md5=_compute_md5(partial_path),
            )
        ],
    )
    state.total_bytes = len(CONTENT)
    state.part_size = 16
    store.save(state)

    with pytest.raises(DownloadError, match="分片下载失败"):
        _run_ranges(
            tmp_path,
            _range_handler({"bytes=4-15": 500}),
            store=store,
            settings=_range_settings(retries=0),
        )

    failed = store.load("t1")
    assert failed is not None and failed.status == "失败"
    assert failed.parts == []
    assert not partial_path.exists()


def test_range_download_fails_when_rate_limits_exceed_maximum(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    monkeypatch.setattr(download, "MAX_RATE_LIMITS", 0)
    monkeypatch.setattr(download.time, "sleep", lambda _s: None)
    store = DownloadTaskStore(tmp_path / "store")

    with pytest.raises(DownloadError, match="分片下载被限流"):
        _run_ranges(
            tmp_path,
            _range_handler({"bytes=0-15": 429}),
            store=store,
        )

    state = store.load("t1")
    assert state is not None and state.status == "失败"


@pytest.mark.parametrize(
    ("refresh_url", "match"),
    [
        (None, "下载链接已过期或刷新失败"),
        (lambda: "https://download.example.test/other", "下载链接已过期或刷新失败"),
    ],
    ids=["no-refresh-callback", "refresh-exhausted"],
)
def test_range_download_url_expired_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refresh_url: object,
    match: str,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    monkeypatch.setattr(download, "MAX_URL_REFRESHES", 1)
    store = DownloadTaskStore(tmp_path / "store")

    with pytest.raises(DownloadError, match=match):
        _run_ranges(
            tmp_path,
            _range_handler({"bytes=0-15": 403, "bytes=16-16": 403}),
            store=store,
            refresh_url=refresh_url,
        )

    state = store.load("t1")
    assert state is not None and state.status == "失败"


@pytest.mark.parametrize("status", [204, 500])
def test_range_download_part_fatal_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    monkeypatch.setattr(download.time, "sleep", lambda _s: None)
    store = DownloadTaskStore(tmp_path / "store")

    with pytest.raises(DownloadError, match="分片下载失败"):
        _run_ranges(
            tmp_path,
            _range_handler({"bytes=0-15": status}),
            store=store,
            settings=_range_settings(retries=1),
        )

    state = store.load("t1")
    assert state is not None and state.status == "失败"
    assert not store.part_path("t1", 0).exists()


def test_range_download_part_network_error_is_fatal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    monkeypatch.setattr(download.time, "sleep", lambda _s: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(CONTENT))})
        raise httpx.ConnectError("boom")

    with pytest.raises(DownloadError, match="分片下载失败"):
        _run_ranges(tmp_path, handler)


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows 上 chmod 0o500 不会阻止目录内写入，异常路径无法触发",
)
def test_range_download_part_write_failure_is_fatal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    store = DownloadTaskStore(tmp_path / "store")
    temp_dir = store.task_temp_dir("t1")
    temp_dir.mkdir(parents=True)
    temp_dir.chmod(0o500)

    try:
        with pytest.raises(DownloadError, match="分片下载失败"):
            _run_ranges(tmp_path, _range_handler(), store=store)
    finally:
        temp_dir.chmod(0o700)


class _CancelAfterPartsStore(DownloadTaskStore):
    """Simulates a user cancelling after the last part completes."""

    def __init__(self, root: Path, cancel_after: int) -> None:
        super().__init__(root)
        self._cancel_after = cancel_after
        self._control: DownloadTaskControl | None = None
        self._recorded = 0

    def attach(self, control: DownloadTaskControl) -> None:
        self._control = control

    def record_part(self, task_id: str, record: DownloadPartRecord) -> None:
        super().record_part(task_id, record)
        self._recorded += 1
        if self._recorded >= self._cancel_after and self._control is not None:
            self._control.request_cancel()


def test_range_download_cancelled_after_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    store = _CancelAfterPartsStore(tmp_path / "store", cancel_after=2)
    control = DownloadTaskControl()
    store.attach(control)

    result = _run_ranges(tmp_path, _range_handler(), store=store, control=control)

    assert result.status == "已取消"
    assert not (tmp_path / "out.bin").exists()


class _CorruptingStore(DownloadTaskStore):
    """Simulates external corruption of a part file after it is recorded."""

    def record_part(self, task_id: str, record: DownloadPartRecord) -> None:
        super().record_part(task_id, record)
        store_part = self.part_path(task_id, record.index)
        store_part.write_bytes(b"")  # truncated on disk after validation


def test_range_download_fails_when_merged_size_mismatches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    store = _CorruptingStore(tmp_path / "store")

    with pytest.raises(DownloadError, match="合并后大小不一致"):
        _run_ranges(tmp_path, _range_handler(), store=store)

    state = store.load("t1")
    assert state is not None and state.status == "失败"
    assert not (tmp_path / "out.bin").exists()


# -- part/state helpers -------------------------------------------------------


def test_merge_parts_returns_early_when_stopped(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    parts = _build_parts(8, 4)
    for part in parts:
        path = store.part_path("t1", part.index)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * part.expected_size)
    state = _state(task_id="t1", save_path=tmp_path / "out.bin")
    control = DownloadTaskControl()
    control.request_cancel()

    digest = _merge_parts(store, state, parts, control)

    # An interrupted merge yields no digest; the caller's stop check takes over.
    assert digest is None
    assert not store.merged_path("t1").exists() or store.merged_path("t1").stat().st_size == 0


def test_merge_parts_wraps_os_errors(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    state = _state(task_id="t1", save_path=tmp_path / "out.bin")
    parts = _build_parts(8, 4)

    with pytest.raises(DownloadError, match="合并分片文件失败"):
        _merge_parts(store, state, parts, DownloadTaskControl())


def test_validate_existing_parts_rejects_and_cleans_stale_entries(
    tmp_path: Path,
) -> None:
    store = DownloadTaskStore(tmp_path)
    parts = _build_parts(12, 4)  # part0: 0-3, part1: 4-7, part2: 8-11

    good = store.part_path("t1", 1)
    good.parent.mkdir(parents=True, exist_ok=True)
    good.write_bytes(b"abcd")
    mismatched = store.part_path("t1", 0)
    mismatched.write_bytes(b"abcd")
    wrong_size = store.part_path("t1", 2)
    wrong_size.write_bytes(b"ab")

    state = _state(task_id="t1", save_path=tmp_path / "out.bin")
    state.parts = [
        # index 1 is valid and reusable
        DownloadPartRecord(
            index=1, start=4, end=7, expected_size=4, actual_size=4, md5=_compute_md5(good)
        ),
        # index 0: file exists but recorded start/end mismatch versus plan
        DownloadPartRecord(index=0, start=8, end=11, expected_size=4, actual_size=4, md5="0" * 32),
        # index 2: matching plan but wrong size on disk
        DownloadPartRecord(index=2, start=8, end=11, expected_size=4, actual_size=4, md5="0" * 32),
        # index 9: not planned at all
        DownloadPartRecord(index=9, start=0, end=3, expected_size=4, actual_size=4, md5="0" * 32),
    ]
    store.save(state)

    # stray temp entries: merged leftover, non-part file, bad index, stale part
    temp_dir = store.task_temp_dir("t1")
    (temp_dir / "merged").write_bytes(b"leftover")
    (temp_dir / "readme.txt").write_text("ignored")
    (temp_dir / "partX.downloading").write_bytes(b"junk")
    (temp_dir / "part0.downloading").write_bytes(b"partial")

    downloaded, reusable = _validate_existing_parts(store, state, parts)

    assert downloaded == 4
    assert reusable == {1}
    assert not (temp_dir / "merged").exists()
    assert (temp_dir / "readme.txt").exists()
    assert (temp_dir / "partX.downloading").exists()
    assert not (temp_dir / "part0.downloading").exists()
    updated = store.load("t1")
    assert updated is not None
    assert [part.index for part in updated.parts] == [1]


@pytest.mark.parametrize("case", ["missing", "wrong_size", "md5", "too_large"])
def test_validate_existing_parts_rejects_invalid_partial_checkpoints(
    tmp_path: Path, case: str
) -> None:
    store = DownloadTaskStore(tmp_path)
    parts = _build_parts(8, 8)
    partial_path = store.part_downloading_path("t1", 0)
    partial_path.parent.mkdir(parents=True, exist_ok=True)
    if case != "missing":
        partial_path.write_bytes(
            b"abcdefghi" if case == "too_large" else b"abc" if case == "wrong_size" else b"abcd"
        )
    actual_size = 9 if case == "too_large" else 4
    md5 = (
        "f" * 32 if case == "md5" else _compute_md5(partial_path) if case != "missing" else "0" * 32
    )
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[DownloadPartRecord(0, 0, 7, 8, actual_size, md5)],
    )
    store.save(state)

    downloaded, reusable = _validate_existing_parts(store, state, parts)

    assert downloaded == 0
    assert reusable == set()
    assert not partial_path.exists()
    restored = store.load("t1")
    assert restored is not None and restored.parts == []


def test_validate_existing_parts_rejects_md5_mismatch(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    parts = _build_parts(4, 4)
    part_file = store.part_path("t1", 0)
    part_file.parent.mkdir(parents=True, exist_ok=True)
    part_file.write_bytes(b"abcd")
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[
            DownloadPartRecord(
                index=0, start=0, end=3, expected_size=4, actual_size=4, md5="f" * 32
            )
        ],
    )

    downloaded, reusable = _validate_existing_parts(store, state, parts)

    assert downloaded == 0
    assert reusable == set()


def test_clear_parts_if_plan_changed_resets_state(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[_part_record(0, 0, 3)],
    )
    state.total_bytes = 9
    store.save(state)
    parts = _build_parts(8, 4)

    _clear_parts_if_plan_changed(store, state, parts)

    assert state.parts == []
    assert state.bytes_done == 0


def test_clear_parts_if_plan_changed_keeps_matching_plan(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[_part_record(0, 0, 3)],
    )
    state.total_bytes = 4
    parts = _build_parts(4, 4)

    _clear_parts_if_plan_changed(store, state, parts)

    assert state.parts == [_part_record(0, 0, 3)]


def test_download_part_size_modes() -> None:
    fixed = AppSettings(download_part_mode="fixed", download_part_size_mb=4)
    assert _download_part_size(1024, fixed) == 4 * download.BYTES_PER_MB

    auto = AppSettings(
        download_part_mode="auto",
        download_part_size_mb=4,
        max_download_threads=4,
    )
    assert _download_part_size(100 * download.BYTES_PER_MB, auto) == 25 * download.BYTES_PER_MB

    single_worker = AppSettings(
        download_part_mode="auto",
        download_part_size_mb=4,
        max_download_threads=1,
    )
    # 单 worker：part 取整个文件大小，规划结果只有一个 Range 分片
    whole_file = 10 * download.BYTES_PER_MB
    assert _download_part_size(whole_file, single_worker) == whole_file


def test_probe_download_size_handles_head_failures(tmp_path: Path) -> None:
    from openwopan.tasks.download import _probe_download_size

    def make(handler) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    assert _probe_download_size(make(lambda _r: httpx.Response(500)), "https://x.test/f") is None
    assert (
        _probe_download_size(make(lambda _r: httpx.Response(200, headers={})), "https://x.test/f")
        is None
    )
    assert (
        _probe_download_size(
            make(lambda _r: httpx.Response(200, headers={"Content-Length": "abc"})),
            "https://x.test/f",
        )
        is None
    )
    assert (
        _probe_download_size(
            make(lambda _r: httpx.Response(200, headers={"Content-Length": "-3"})),
            "https://x.test/f",
        )
        is None
    )
    assert (
        _probe_download_size(
            make(lambda _r: httpx.Response(200, headers={"Content-Length": "7"})),
            "https://x.test/f",
        )
        == 7
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("", None), ("abc", None), ("-1", None), ("0", 0), ("42", 42)],
)
def test_read_content_length(value: str | None, expected: int | None) -> None:
    assert _read_content_length(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("已暂停", "已暂停"),
        ("unknown", "等待中"),
        (None, "等待中"),
    ],
)
def test_read_status_normalizes_unknown_values(value: object, expected: str) -> None:
    assert _read_status(value) == expected


def test_read_text_normalizes_non_strings() -> None:
    assert _read_text("x") == "x"
    assert _read_text(7) == ""


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 0), (1.5, 0), (3, 3), ("5", 5), ("-2", 0), ("bad", 0)],
)
def test_read_non_negative_int(value: object, expected: int) -> None:
    assert _read_non_negative_int(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (0, None), ("3", 3)],
)
def test_read_optional_positive_int(value: object, expected: int | None) -> None:
    assert _read_optional_positive_int(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        (0, 0),
        (5, 5),
        (-3, 0),
        ("7", 7),
        ("bad", None),
        (1.5, None),
    ],
)
def test_read_optional_non_negative_int(value: object, expected: int | None) -> None:
    assert _read_optional_non_negative_int(value) == expected


def test_read_task_state_rejects_incomplete_payload() -> None:
    assert _read_task_state({}) is None
    assert _read_task_state({"task_id": "t", "file_name": "f"}) is None

    state = _read_task_state(
        {"task_id": "t", "file_name": "f", "save_path": "/tmp/f", "parts": "garbage"}
    )
    assert state is not None
    assert state.parts == []


def test_read_task_state_parses_part_records() -> None:
    raw = {
        "task_id": "t",
        "file_name": "f",
        "save_path": "/tmp/f",
        "status": "已暂停",
        "bytes_done": "4",
        "parts": [
            {"index": 0, "start": 0, "end": 3, "expected_size": 4, "actual_size": 4, "md5": "m"},
            "not-a-dict",
            {"index": 1, "start": 4, "end": 2, "expected_size": 4, "actual_size": 4, "md5": "m"},
        ],
    }

    state = _read_task_state(raw)

    assert state is not None
    assert state.status == "已暂停"
    assert state.bytes_done == 4
    assert len(state.parts) == 1


# -- _replace_output_file -----------------------------------------------------


def test_replace_output_file_reraises_non_exdev_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    source.write_bytes(b"data")
    target = tmp_path / "dst"

    def fail_link(_source: Path, _target: Path) -> None:
        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(download.os, "link", fail_link)
    with pytest.raises(OSError, match="permission denied"):
        _replace_output_file(source, target)
    assert source.read_bytes() == b"data"
    assert not target.exists()


def _patch_replace_exdev(monkeypatch: pytest.MonkeyPatch) -> None:
    real_link = download.os.link
    calls: list[int] = []

    def link(source: Path, target: Path) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError(errno.EXDEV, "cross-device link")
        real_link(source, target)

    monkeypatch.setattr(download.os, "link", link)


def test_replace_output_file_copies_across_devices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "src"
    source.write_bytes(b"cross-device")
    if os.name != "nt":
        source.chmod(0o640)
    target = tmp_path / "dst"
    _patch_replace_exdev(monkeypatch)

    _replace_output_file(source, target)

    assert target.read_bytes() == b"cross-device"
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o640
    assert not source.exists()
    assert not list(tmp_path.glob(".dst.*"))


def test_replace_output_file_fails_on_copy_size_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "src"
    source.write_bytes(b"12345678")
    target = tmp_path / "dst"
    _patch_replace_exdev(monkeypatch)

    def short_copy(_input: BinaryIO, output: BinaryIO, _control: object) -> bool:
        output.write(b"short")
        return True

    monkeypatch.setattr(download, "_copy_chunks", short_copy)

    with pytest.raises(OSError, match="跨盘拷贝大小不匹配"):
        _replace_output_file(source, target)

    assert not target.exists()
    assert not list(tmp_path.glob(".dst.*"))


def test_replace_output_file_cleans_up_when_copy_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "src"
    source.write_bytes(b"data")
    target = tmp_path / "dst"
    _patch_replace_exdev(monkeypatch)

    def failing_copy(_input: BinaryIO, _output: BinaryIO, _control: object) -> bool:
        raise OSError("disk full")

    monkeypatch.setattr(download, "_copy_chunks", failing_copy)

    with pytest.raises(OSError, match="disk full"):
        _replace_output_file(source, target)

    assert not target.exists()
    assert not list(tmp_path.glob(".dst.*"))


@pytest.mark.parametrize("range_download", [False, True])
@pytest.mark.parametrize("create_during_download", [False, True])
def test_download_never_overwrites_local_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    range_download: bool,
    create_during_download: bool,
) -> None:
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    content = b"abcdefghijklmnopq"
    target = tmp_path / "out.bin"
    existing = b"original local file"
    store = DownloadTaskStore(tmp_path / "store")
    if not create_during_download:
        target.write_bytes(existing)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        if create_during_download and not target.exists():
            target.write_bytes(existing)
        if request.headers.get("Range"):
            start, end = _parse_range(request.headers.get("Range"))
            return httpx.Response(
                206,
                headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
                content=content[start : end + 1],
            )
        return httpx.Response(200, content=content)

    with pytest.raises(DownloadError, match="下载目标已存在"):
        download_url(
            httpx.Client(transport=httpx.MockTransport(handler)),
            "https://download.example.test/file",
            target,
            settings=_range_settings() if range_download else AppSettings(),
            store=store,
            task_id="t1",
            file_name="out.bin",
        )

    assert target.read_bytes() == existing
    state = store.load("t1")
    assert state is not None and state.status == "失败"
    if range_download:
        assert state.parts


def test_replace_output_file_rejects_cross_device_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    source.write_bytes(b"download")
    target = tmp_path / "dst"
    real_link = download.os.link
    attempts = 0

    def link(src: Path, dst: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(errno.EXDEV, "cross-device")
        target.write_bytes(b"other app")
        real_link(src, dst)

    monkeypatch.setattr(download.os, "link", link)
    with pytest.raises(DownloadError, match="下载目标已存在"):
        _replace_output_file(source, target)
    assert target.read_bytes() == b"other app"
    assert source.read_bytes() == b"download"
    assert not list(tmp_path.glob(".dst.*"))


@pytest.mark.parametrize("cross_device", [False, True])
def test_replace_output_file_without_hardlink_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cross_device: bool
) -> None:
    source = tmp_path / "src"
    source.write_bytes(b"download")
    target = tmp_path / "dst"
    attempts = 0

    def unsupported_link(_src: Path, _dst: Path) -> None:
        nonlocal attempts
        attempts += 1
        if cross_device and attempts == 1:
            raise OSError(errno.EXDEV, "cross-device")
        raise OSError(errno.EOPNOTSUPP, "hardlinks unsupported")

    monkeypatch.setattr(download.os, "link", unsupported_link)
    _replace_output_file(source, target)
    assert target.read_bytes() == b"download"
    assert not source.exists()
    assert not list(tmp_path.glob(".dst.*"))


def test_replace_output_file_without_hardlink_cleans_failed_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    source.write_bytes(b"download")
    target = tmp_path / "dst"

    def unsupported_link(_src: Path, _dst: Path) -> None:
        raise OSError(errno.EOPNOTSUPP, "hardlinks unsupported")

    def broken_copy(_input: BinaryIO, output: BinaryIO, _control: object) -> bool:
        output.write(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(download.os, "link", unsupported_link)
    monkeypatch.setattr(download, "_copy_chunks", broken_copy)
    with pytest.raises(OSError, match="disk full"):
        _replace_output_file(source, target)
    assert source.read_bytes() == b"download"
    assert not target.exists()


def test_remove_partial_file_swallows_os_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openwopan.tasks.download import _remove_partial_file

    def unlink(_self, missing_ok: bool = False) -> None:
        raise OSError("locked")

    monkeypatch.setattr(Path, "unlink", unlink)
    _remove_partial_file(tmp_path / "whatever")  # must not raise


def test_state_to_record_supports_resume_only_when_stopped(tmp_path: Path) -> None:
    from openwopan.tasks.download import _state_to_record

    paused = _state(save_path=tmp_path / "f")
    paused.supports_resume = True
    paused.status = "已暂停"
    assert _state_to_record(paused).supports_resume is True

    done = _state(save_path=tmp_path / "f")
    done.supports_resume = True
    done.status = "已完成"
    assert _state_to_record(done).supports_resume is False


# ---------------------------------------------------------------------------
# Resume fast path (mtime_ns) and whole-file SHA256 verification (10-01)
# ---------------------------------------------------------------------------


def _recording_range_handler(requested_ranges: list[str]):
    """Range handler that records every requested Range header into the list."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(CONTENT))})
        range_header = request.headers.get("Range")
        requested_ranges.append(range_header or "")
        start, end = _parse_range(range_header)
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(CONTENT)}"},
            content=CONTENT[start : end + 1],
        )

    return handler


def _pause_after_first_part(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested_ranges: list[str],
) -> tuple[DownloadTaskStore, str, Path]:
    """Download a 17-byte file in two Range parts, pausing when part 1 starts."""
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    local_path = tmp_path / "out.bin"
    store = DownloadTaskStore(tmp_path / "store")
    task_id = make_download_task_id("fid-1", local_path)

    paused = download_url(
        httpx.Client(transport=httpx.MockTransport(_recording_range_handler(requested_ranges))),
        "https://download.example.test/file",
        local_path,
        settings=_range_settings(),
        store=store,
        task_id=task_id,
        file_name="out.bin",
        download_id="fid-1",
        control=_PauseAfterFirstPart(),
    )
    assert paused.status == "已暂停"
    return store, task_id, local_path


def test_validate_existing_parts_reuses_part_on_mtime_match_without_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = DownloadTaskStore(tmp_path)
    parts = _build_parts(4, 4)
    part_file = store.part_path("t1", 0)
    part_file.parent.mkdir(parents=True, exist_ok=True)
    part_file.write_bytes(b"abcd")
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[
            DownloadPartRecord(
                index=0,
                start=0,
                end=3,
                expected_size=4,
                actual_size=4,
                md5=_compute_md5(part_file),
                mtime_ns=part_file.stat().st_mtime_ns,
            )
        ],
    )
    store.save(state)

    def fail(_path: Path, _stop_check: Callable[[], bool] | None = None) -> str:
        raise AssertionError("healthy part must be reused without hashing")

    monkeypatch.setattr(download, "_compute_md5", fail)

    downloaded, reusable = _validate_existing_parts(store, state, parts)

    assert downloaded == 4
    assert reusable == {0}


def test_validate_existing_parts_refreshes_mtime_after_rehash(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    parts = _build_parts(4, 4)
    part_file = store.part_path("t1", 0)
    part_file.parent.mkdir(parents=True, exist_ok=True)
    part_file.write_bytes(b"abcd")
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[
            DownloadPartRecord(
                index=0,
                start=0,
                end=3,
                expected_size=4,
                actual_size=4,
                md5=_compute_md5(part_file),
            )
        ],
    )
    store.save(state)

    downloaded, reusable = _validate_existing_parts(store, state, parts)

    assert downloaded == 4
    assert reusable == {0}
    updated = store.load("t1")
    assert updated is not None
    assert updated.parts[0].mtime_ns == part_file.stat().st_mtime_ns


def test_validate_existing_parts_rejects_unknown_algorithm(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    parts = _build_parts(4, 4)
    part_file = store.part_path("t1", 0)
    part_file.parent.mkdir(parents=True, exist_ok=True)
    part_file.write_bytes(b"abcd")
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[
            DownloadPartRecord(
                index=0,
                start=0,
                end=3,
                expected_size=4,
                actual_size=4,
                md5=_compute_md5(part_file),
                algorithm="crc32",
            )
        ],
    )
    store.save(state)

    downloaded, reusable = _validate_existing_parts(store, state, parts)

    assert downloaded == 0
    assert reusable == set()
    assert not part_file.exists()
    updated = store.load("t1")
    assert updated is not None and updated.parts == []


def test_resume_with_healthy_parts_hashes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: a fully healthy task resumes with zero digest calls."""
    requested_ranges: list[str] = []
    store, task_id, local_path = _pause_after_first_part(
        tmp_path, monkeypatch, requested_ranges
    )
    state = store.load(task_id)
    assert state is not None
    assert state.parts[0].mtime_ns == store.part_path(task_id, 0).stat().st_mtime_ns

    digest_calls: list[Path] = []
    real_md5 = download._compute_md5

    def counting_md5(path: Path, stop_check: Callable[[], bool] | None = None) -> str:
        digest_calls.append(path)
        return real_md5(path, stop_check)  # type: ignore[return-value]

    monkeypatch.setattr(download, "_compute_md5", counting_md5)

    resumed = download_url(
        httpx.Client(transport=httpx.MockTransport(_recording_range_handler(requested_ranges))),
        "https://download.example.test/file",
        local_path,
        settings=_range_settings(),
        store=store,
        task_id=task_id,
        file_name="out.bin",
        download_id="fid-1",
    )

    assert resumed.status == "已完成"
    assert local_path.read_bytes() == CONTENT
    assert digest_calls == []
    # Part 0 was reused; only the missing part 1 was requested again.
    assert requested_ranges == ["bytes=0-15", "bytes=16-16", "bytes=16-16"]


@pytest.mark.parametrize("tampered", ["intact_bytes", "corrupted_bytes"])
def test_resume_rehashes_part_after_mtime_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tampered: str
) -> None:
    requested_ranges: list[str] = []
    store, task_id, local_path = _pause_after_first_part(
        tmp_path, monkeypatch, requested_ranges
    )
    part_path = store.part_path(task_id, 0)
    if tampered == "corrupted_bytes":
        part_path.write_bytes(b"X" * 16)
    stat_result = part_path.stat()
    os.utime(part_path, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1_000_000))

    digest_calls: list[Path] = []
    real_md5 = download._compute_md5

    def counting_md5(path: Path, stop_check: Callable[[], bool] | None = None) -> str:
        digest_calls.append(path)
        return real_md5(path, stop_check)  # type: ignore[return-value]

    monkeypatch.setattr(download, "_compute_md5", counting_md5)

    resumed = download_url(
        httpx.Client(transport=httpx.MockTransport(_recording_range_handler(requested_ranges))),
        "https://download.example.test/file",
        local_path,
        settings=_range_settings(),
        store=store,
        task_id=task_id,
        file_name="out.bin",
        download_id="fid-1",
    )

    assert resumed.status == "已完成"
    assert local_path.read_bytes() == CONTENT
    # The mtime mismatch triggers exactly one re-hash of the tampered part.
    assert digest_calls == [part_path]
    if tampered == "intact_bytes":
        # Re-hash passed: the part is reused, no Range re-request for part 0.
        assert requested_ranges == ["bytes=0-15", "bytes=16-16", "bytes=16-16"]
    else:
        # Re-hash failed: the checkpoint is dropped and part 0 re-downloaded.
        assert requested_ranges == [
            "bytes=0-15",
            "bytes=16-16",
            "bytes=0-15",
            "bytes=16-16",
        ]


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize(
    ("expected_mode",),
    [("match",), ("match_upper",), ("mismatch",), ("missing",)],
)
def test_download_sha256_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    expected_mode: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """AC3: matching publishes, mismatching clears everything, missing skips."""
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    state = _state(task_id="t1", save_path=local_path)
    state.total_bytes = len(CONTENT)
    state.part_size = 16
    if expected_mode == "match":
        state.expected_sha256 = _sha256_hex(CONTENT)
    elif expected_mode == "match_upper":
        state.expected_sha256 = _sha256_hex(CONTENT).upper()
    elif expected_mode == "mismatch":
        state.expected_sha256 = "0" * 64
    store.save(state)

    if expected_mode == "mismatch":
        with pytest.raises(DownloadError, match="文件校验失败"):
            _run_ranges(tmp_path, _range_handler(), store=store)

        assert not local_path.exists()
        failed = store.load("t1")
        assert failed is not None
        assert failed.status == "失败"
        assert failed.error == "文件校验失败，临时数据已清理，请重新下载"
        assert failed.supports_resume is False
        assert failed.parts == []
        assert failed.bytes_done == 0
        assert failed.expected_sha256 == "0" * 64
        assert not store.task_temp_dir("t1").exists()
        assert not store.merged_path("t1").exists()
        return

    with caplog.at_level(logging.DEBUG, logger="openwopan.tasks.download"):
        result = _run_ranges(tmp_path, _range_handler(), store=store)

    assert result.status == "已完成"
    assert local_path.read_bytes() == CONTENT
    if expected_mode == "missing":
        assert any(
            "download.merge_sha256_skipped" in message for message in caplog.messages
        )


@pytest.mark.parametrize(
    ("expected_mode",),
    [("match",), ("match_upper",), ("mismatch",)],
)
def test_download_zero_byte_sha256_semantics(
    tmp_path: Path, expected_mode: str
) -> None:
    """AC3 extension: the zero-byte path verifies the empty-content hash too.

    A mismatched whole-file hash takes the same non-resumable failure
    semantics as the merge path; expected is None (or absent) skips the check.
    """
    statuses: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "0"})
        pytest.fail("zero-byte download must not send a GET request")

    store = DownloadTaskStore(tmp_path / "store")
    target = tmp_path / "empty.bin"
    state = _state(task_id="empty-sha", save_path=target)
    if expected_mode == "match":
        state.expected_sha256 = _sha256_hex(b"")
    elif expected_mode == "match_upper":
        state.expected_sha256 = _sha256_hex(b"").upper()
    elif expected_mode == "mismatch":
        state.expected_sha256 = "0" * 64
    store.save(state)

    if expected_mode == "mismatch":
        with pytest.raises(DownloadError, match="文件校验失败"):
            download_url(
                httpx.Client(transport=httpx.MockTransport(handler)),
                "https://download.example.test/empty",
                target,
                settings=AppSettings(),
                store=store,
                task_id="empty-sha",
                file_name="empty.bin",
                callbacks=DownloadCallbacks(status=statuses.append),
            )

        assert not target.exists()
        assert not store.task_temp_dir("empty-sha").exists()
        failed = store.load("empty-sha")
        assert failed is not None
        assert failed.status == "失败"
        assert failed.error == "文件校验失败，临时数据已清理，请重新下载"
        assert failed.supports_resume is False
        assert failed.parts == []
        assert failed.bytes_done == 0
        assert statuses[-1] == "失败"
        return

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/empty",
        target,
        settings=AppSettings(),
        store=store,
        task_id="empty-sha",
        file_name="empty.bin",
        callbacks=DownloadCallbacks(status=statuses.append),
    )

    assert result.status == "已完成"
    assert target.exists() and target.stat().st_size == 0
    assert statuses[-1] == "已完成"


def test_merge_parts_returns_sha256_of_merged_output(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path)
    parts = _build_parts(8, 4)
    for part in parts:
        path = store.part_path("t1", part.index)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"abcd" if part.index == 0 else b"efgh")
    state = _state(task_id="t1", save_path=tmp_path / "out.bin")

    digest = _merge_parts(store, state, parts, DownloadTaskControl())

    assert digest == _sha256_hex(b"abcdefgh")
    assert store.merged_path("t1").read_bytes() == b"abcdefgh"


def test_download_url_persists_expected_sha256_from_caller(tmp_path: Path) -> None:
    """The expected_sha256 argument is stored with the task before merging."""
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    state = _state(task_id="t1", save_path=local_path)
    state.expected_sha256 = None
    store.save(state)

    with pytest.raises(DownloadError, match="文件校验失败"):
        download_url(
            httpx.Client(transport=httpx.MockTransport(_range_handler())),
            "https://download.example.test/file",
            local_path,
            settings=_range_settings(),
            store=store,
            task_id="t1",
            file_name="out.bin",
            download_id="fid-1",
            expected_sha256="0" * 64,
        )

    failed = store.load("t1")
    assert failed is not None
    assert failed.expected_sha256 == "0" * 64


def _tampered_range_handler(content: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(CONTENT))})
        start, end = _parse_range(request.headers.get("Range", ""))
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(CONTENT)}"},
            content=content[start : end + 1],
        )

    return handler


@pytest.mark.parametrize(("with_expected",), [(True,), (False,)])
def test_download_url_expected_sha256_argument_guards_tampered_parts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_expected: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CR-09: part MD5 cannot see swapped bytes; only the whole-file hash can."""
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    tampered = b"XXXXXXXXXXXXXXXXq"  # same size as CONTENT, different bytes
    store = DownloadTaskStore(tmp_path / "store")
    local_path = tmp_path / "out.bin"
    expected_sha256 = _sha256_hex(CONTENT) if with_expected else None

    if with_expected:
        with pytest.raises(DownloadError) as excinfo:
            download_url(
                httpx.Client(transport=httpx.MockTransport(_tampered_range_handler(tampered))),
                "https://download.example.test/file",
                local_path,
                settings=_range_settings(),
                store=store,
                task_id="t1",
                file_name="out.bin",
                download_id="fid-1",
                expected_sha256=expected_sha256,
            )

        assert str(excinfo.value) == download.DOWNLOAD_SHA256_FAILURE_MESSAGE
        assert not local_path.exists()
        assert not store.task_temp_dir("t1").exists()
        failed = store.load("t1")
        assert failed is not None
        assert failed.status == "失败"
        assert failed.error == "文件校验失败，临时数据已清理，请重新下载"
        assert failed.supports_resume is False
        return

    with caplog.at_level(logging.DEBUG, logger="openwopan.tasks.download"):
        result = download_url(
            httpx.Client(transport=httpx.MockTransport(_tampered_range_handler(tampered))),
            "https://download.example.test/file",
            local_path,
            settings=_range_settings(),
            store=store,
            task_id="t1",
            file_name="out.bin",
            download_id="fid-1",
            expected_sha256=expected_sha256,
        )

    assert result.status == "已完成"
    assert local_path.read_bytes() == tampered
    assert any("download.merge_sha256_skipped" in message for message in caplog.messages)


def test_part_retry_rewinds_total_while_another_part_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T06/N3：失败分片从片内 0 重下时回退其已报字节，另一分片按已存部分续传。

    组合场景：part 0 第一次尝试读到 8 字节后连接中断（retry 从 0 重下该片）；
    part 1 预置 8/16 字节的续传检查点，只请求剩余后缀。断言累计总量只回退
    失败片已报的字节、随后重新增长到文件大小，且不出现负值或超过总量。
    """
    monkeypatch.setattr(download, "BYTES_PER_MB", 4)
    monkeypatch.setattr(download, "DOWNLOAD_CHUNK_SIZE", 4)
    monkeypatch.setattr(download.time, "sleep", lambda _seconds: None)
    content = bytes(range(64))  # 4 个 16 字节分片
    local_path = tmp_path / "retry-resume.bin"
    store = DownloadTaskStore(tmp_path / "store")
    state = DownloadTaskState(
        task_id="t1", file_name=local_path.name, save_path=local_path, download_id="fid-1"
    )
    state.total_bytes = len(content)
    state.part_size = 16
    store.save(state)
    partial = store.part_downloading_path("t1", 1)
    partial.parent.mkdir(parents=True, exist_ok=True)
    partial.write_bytes(content[16:24])
    store.record_part(
        "t1",
        DownloadPartRecord(
            index=1,
            start=16,
            end=31,
            expected_size=16,
            actual_size=8,
            md5=hashlib.md5(content[16:24]).hexdigest(),
            mtime_ns=partial.stat().st_mtime_ns,
        ),
    )
    ranges: list[str] = []
    part_zero_attempts = 0

    class _InterruptedAfterEightBytes(httpx.SyncByteStream):
        def __iter__(self):
            yield content[0:4]
            yield content[4:8]
            raise httpx.ReadError("connection dropped")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal part_zero_attempts
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        range_header = request.headers["Range"]
        ranges.append(range_header)
        start, end = _parse_range(range_header)
        headers = {"Content-Range": f"bytes {start}-{end}/{len(content)}"}
        if start == 0:
            part_zero_attempts += 1
            if part_zero_attempts == 1:
                return httpx.Response(
                    206, headers=headers, stream=_InterruptedAfterEightBytes()
                )
        return httpx.Response(206, headers=headers, content=content[start : end + 1])

    values: list[int] = []
    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        local_path,
        settings=_range_settings(retries=1),
        store=store,
        task_id="t1",
        file_name=local_path.name,
        download_id="fid-1",
        callbacks=DownloadCallbacks(
            progress=lambda done, total: values.append(done)
        ),
        control=DownloadTaskControl(),
    )

    assert result.status == "已完成"
    assert local_path.read_bytes() == content
    assert _sha256_hex(local_path.read_bytes()) == _sha256_hex(content)
    # 失败分片从片内 0 重下（同一 Range 请求两次）；续传分片只请求后缀。
    assert part_zero_attempts == 2
    assert ranges.count("bytes=0-15") == 2
    assert "bytes=24-31" in ranges
    assert "bytes=16-31" not in ranges
    # 累计总量：初始 8（续传检查点）→ 16 后回退到 8 → 重新增长到 64。
    assert values[-1] == len(content)
    assert max(values) == len(content)
    assert all(0 <= value <= len(content) for value in values)
    drops = [
        (previous, current)
        for previous, current in zip(values, values[1:], strict=False)
        if current < previous
    ]
    assert drops == [(16, 8)]
    assert sorted(values[3:]) == values[3:]


# -- CR-03: cooperative stop in merge / MD5 / copy loops -----------------------


def _content_range_handler(content: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        start, end = _parse_range(request.headers.get("Range"))
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
            content=content[start : end + 1],
        )

    return handler


class _PauseOnNthMergePoll(DownloadTaskControl):
    """Request pause on a chosen stop_result poll once merging starts."""

    def __init__(self, pause_poll: int) -> None:
        super().__init__()
        self.merge_armed = False
        self.merge_polls = 0
        self.pause_at: float | None = None
        self._pause_poll = pause_poll

    def stop_result(self) -> download.PartResult | None:
        if self.merge_armed:
            self.merge_polls += 1
            if self.merge_polls >= self._pause_poll and self.pause_at is None:
                self.pause_at = time.monotonic()
                self.request_pause()
        return super().stop_result()


def test_stop_merge_inner_copy_pauses_without_publishing_and_keeps_parts(
    tmp_path: Path,
) -> None:
    content = b"m" * (3 * download.DOWNLOAD_CHUNK_SIZE)
    target = tmp_path / "out.bin"
    store = DownloadTaskStore(tmp_path / "store")
    control = _PauseOnNthMergePoll(pause_poll=3)

    def status(value: download.DownloadStatus) -> None:
        if value == "合并中":
            control.merge_armed = True

    settings = AppSettings(
        max_download_threads=1,
        download_part_mode="fixed",
        download_part_size_mb=4,
        retry_max_attempts=0,
    )
    result = download_url(
        httpx.Client(transport=httpx.MockTransport(_content_range_handler(content))),
        "https://download.example.test/file",
        target,
        settings=settings,
        store=store,
        task_id="t1",
        file_name="out.bin",
        callbacks=DownloadCallbacks(status=status),
        control=control,
    )

    assert result.status == "已暂停"
    assert control.pause_at is not None
    assert time.monotonic() - control.pause_at < 1.0
    assert not target.exists()
    assert not store.merged_path("t1").exists()
    state = store.load("t1")
    assert state is not None and state.status == "已暂停"
    assert len(state.parts) == 1 and state.parts[0].actual_size == len(content)

    resumed = download_url(
        httpx.Client(transport=httpx.MockTransport(_content_range_handler(content))),
        "https://download.example.test/file",
        target,
        settings=settings,
        store=store,
        task_id="t1",
        file_name="out.bin",
    )
    assert resumed.status == "已完成"
    assert target.read_bytes() == content


def test_compute_md5_stop_check_returns_none_within_budget(tmp_path: Path) -> None:
    path = tmp_path / "hash-source.bin"
    data = b"q" * 200_000
    path.write_bytes(data)
    expected = hashlib.md5(data).hexdigest()

    assert _compute_md5(path) == expected
    assert _compute_md5(path, lambda: False) == expected

    calls = 0
    stopped_at: list[float] = []

    def stop_on_second_chunk() -> bool:
        nonlocal calls
        calls += 1
        if calls >= 2:
            if not stopped_at:
                stopped_at.append(time.monotonic())
            return True
        return False

    digest = _compute_md5(path, stop_on_second_chunk)

    assert digest is None
    assert stopped_at and time.monotonic() - stopped_at[0] < 1.0
    assert calls == 2


@pytest.mark.parametrize("stop_mode", ["before_record", "during_hash"])
def test_compute_md5_stop_during_validation_keeps_unverified_parts(
    tmp_path: Path, stop_mode: str
) -> None:
    store = DownloadTaskStore(tmp_path / "store")
    part_size = 200_000
    parts = _build_parts(part_size * 2, part_size)
    records: list[DownloadPartRecord] = []
    for part in parts:
        path = store.part_path("t1", part.index)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = bytes([ord("a") + part.index]) * part_size
        path.write_bytes(payload)
        records.append(
            DownloadPartRecord(
                index=part.index,
                start=part.start,
                end=part.end,
                expected_size=part.expected_size,
                actual_size=part.expected_size,
                md5=hashlib.md5(payload).hexdigest(),
            )
        )
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=records,
    )
    store.save(state)

    temp_dir = store.task_temp_dir("t1")
    (temp_dir / "merged").write_bytes(b"stale-merged")
    (temp_dir / "part9.downloading").write_bytes(b"stale-partial")

    calls = 0

    def stop_check() -> bool:
        nonlocal calls
        calls += 1
        if stop_mode == "before_record":
            return True
        # 6 polls validate part 0 (pre-check + 4 md5 chunks + next pre-check);
        # the 7th poll lands inside part 1's re-hash.
        return calls >= 7

    downloaded, reusable = _validate_existing_parts(store, state, parts, stop_check)

    if stop_mode == "before_record":
        assert (downloaded, reusable) == (0, set())
    else:
        assert (downloaded, reusable) == (part_size, {0})
    assert (temp_dir / "merged").exists()
    assert (temp_dir / "part9.downloading").exists()
    persisted = store.load("t1")
    assert persisted is not None
    assert {record.index for record in persisted.parts} == {0, 1}
    assert store.part_path("t1", 1).exists()


def test_copy_stop_cross_device_chunk_copy_returns_false_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download, "DOWNLOAD_CHUNK_SIZE", 8)
    source = tmp_path / "src.bin"
    source.write_bytes(b"0123456789abcdef")
    target = tmp_path / "dst.bin"

    def link(_src: Path, _dst: Path) -> None:
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(download.os, "link", link)
    control = _StopAfterChunks("paused", 3)

    start = time.monotonic()
    published = _replace_output_file(source, target, control)
    elapsed = time.monotonic() - start

    assert published is False
    assert elapsed < 1.0
    assert not target.exists()
    assert source.read_bytes() == b"0123456789abcdef"
    assert not list(tmp_path.glob(".dst.bin.*"))


def test_copy_stop_exclusive_chunk_copy_removes_partial_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(download, "DOWNLOAD_CHUNK_SIZE", 8)
    source = tmp_path / "src.bin"
    source.write_bytes(b"0123456789abcdef")
    target = tmp_path / "dst.bin"

    def link(_src: Path, _dst: Path) -> None:
        raise OSError(errno.EOPNOTSUPP, "hardlinks unsupported")

    monkeypatch.setattr(download.os, "link", link)
    control = _StopAfterChunks("paused", 3)

    start = time.monotonic()
    published = _replace_output_file(source, target, control)
    elapsed = time.monotonic() - start

    assert published is False
    assert elapsed < 1.0
    assert not target.exists()
    assert source.read_bytes() == b"0123456789abcdef"


def test_copy_stop_before_publish_returns_false_without_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"done")
    target = tmp_path / "dst.bin"
    calls: list[tuple[Path, Path]] = []

    def link(src: Path, dst: Path) -> None:
        calls.append((src, dst))

    monkeypatch.setattr(download.os, "link", link)
    control = DownloadTaskControl()
    control.request_pause()

    assert _replace_output_file(source, target, control) is False
    assert calls == []
    assert not target.exists()
    assert source.read_bytes() == b"done"


def test_copy_stop_cross_device_link_fallback_copy_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"cross-device")
    target = tmp_path / "dst.bin"
    control = DownloadTaskControl()
    attempts = 0

    def link(src: Path, dst: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(errno.EXDEV, "cross-device")
        control.request_pause()
        raise OSError(errno.EOPNOTSUPP, "hardlinks unsupported")

    monkeypatch.setattr(download.os, "link", link)

    assert _replace_output_file(source, target, control) is False
    assert not target.exists()
    assert source.read_bytes() == b"cross-device"
    assert not list(tmp_path.glob(".dst.bin.*"))


def test_copy_stop_zero_byte_publish_pauses_without_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "empty.bin"
    store = DownloadTaskStore(tmp_path / "store")
    control = _StopAfterChunks("paused", 3)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "HEAD"
        return httpx.Response(200, headers={"Content-Length": "0"})

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/empty",
        target,
        settings=AppSettings(),
        store=store,
        task_id="empty-copy-stop",
        file_name="empty.bin",
        control=control,
    )

    assert result.status == "已暂停"
    assert not target.exists()
    assert not store.merged_path("empty-copy-stop").exists()
    state = store.load("empty-copy-stop")
    assert state is not None and state.status == "已暂停"


def test_copy_stop_range_publish_does_not_publish_incomplete_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"range-publish-data"
    target = tmp_path / "out.bin"
    store = DownloadTaskStore(tmp_path / "store")
    control = DownloadTaskControl()
    link_calls = 0

    def link(_src: Path, _dst: Path) -> None:
        nonlocal link_calls
        link_calls += 1
        if link_calls == 1:
            raise OSError(errno.EXDEV, "cross-device")
        control.request_pause()
        raise OSError(errno.EOPNOTSUPP, "hardlinks unsupported")

    monkeypatch.setattr(download.os, "link", link)

    result = download_url(
        httpx.Client(transport=httpx.MockTransport(_content_range_handler(content))),
        "https://download.example.test/file",
        target,
        settings=_range_settings(),
        store=store,
        task_id="t1",
        file_name="out.bin",
        download_id="fid-1",
        control=control,
    )

    assert result.status == "已暂停"
    assert not target.exists()
    assert not store.merged_path("t1").exists()
    assert not list(tmp_path.glob(".out.bin.*"))
    state = store.load("t1")
    assert state is not None and state.status == "已暂停"


def test_stop_range_part_fallback_digest_obeys_stop_check(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path / "store")
    part = _build_parts(16, 8)[0]

    def record_progress(progress: list[tuple[int, int]]) -> Callable[[int, int], None]:
        def callback(index: int, done: int) -> None:
            progress.append((index, done))

        return callback

    for task_id, stop_now in (("hash-ok", False), ("hash-stopped", True)):
        temp_path = store.part_downloading_path(task_id, 0)
        temp_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path.write_bytes(b"abcd")
        store.save(_state(task_id=task_id, save_path=tmp_path / f"{task_id}.bin"))
        progress: list[tuple[int, int]] = []

        result = download._stop_range_part(
            "paused",
            store,
            task_id,
            part,
            temp_path,
            record_progress(progress),
            digest=None,
            stop_check=lambda stop_now=stop_now: stop_now,
        )

        assert result == "paused"
        loaded = store.load(task_id)
        assert loaded is not None
        if stop_now:
            assert loaded.parts == []
            assert progress == []
        else:
            assert len(loaded.parts) == 1
            assert loaded.parts[0].actual_size == 4
            assert loaded.parts[0].md5 == _compute_md5(temp_path)
            assert progress == [(0, 4)]


def test_download_range_part_stops_at_attempt_start(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path / "store")
    state = _state(task_id="t1", save_path=tmp_path / "out.bin")
    state.total_bytes = 16
    store.save(state)
    part = _build_parts(16, 16)[0]
    control = DownloadTaskControl()
    control.request_pause()

    result = download._download_range_part(
        httpx.Client(),
        "https://download.example.test/file",
        store,
        "t1",
        part,
        0,
        DownloadCallbacks(),
        control,
        lambda _index, _done: None,
    )

    assert result == "paused"


@pytest.mark.parametrize(
    ("stop_poll", "expected_progress"),
    [(2, []), (4, [(0, 8)])],
    ids=["during-prefix-hash", "after-prefix-hash"],
)
def test_download_range_part_stops_during_partial_prefix_rehash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop_poll: int,
    expected_progress: list[tuple[int, int]],
) -> None:
    monkeypatch.setattr(download, "DOWNLOAD_CHUNK_SIZE", 4)
    store = DownloadTaskStore(tmp_path / "store")
    prefix = b"abcdefgh"
    temp_path = store.part_downloading_path("t1", 0)
    temp_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path.write_bytes(prefix)
    state = _state(
        task_id="t1",
        save_path=tmp_path / "out.bin",
        parts=[
            DownloadPartRecord(
                index=0,
                start=0,
                end=15,
                expected_size=16,
                actual_size=len(prefix),
                md5=hashlib.md5(prefix).hexdigest(),
                mtime_ns=temp_path.stat().st_mtime_ns,
            )
        ],
    )
    state.total_bytes = 16
    state.part_size = 16
    store.save(state)
    part = _build_parts(16, 16)[0]
    # Polls: attempt start (1), first prefix chunk (2), second prefix chunk (3),
    # post-prefix check (4).
    control = _StopAfterChunks("paused", stop_poll)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("resume request must not start after a stop")

    progress: list[tuple[int, int]] = []
    started = time.monotonic()
    result = download._download_range_part(
        httpx.Client(transport=httpx.MockTransport(handler)),
        "https://download.example.test/file",
        store,
        "t1",
        part,
        0,
        DownloadCallbacks(),
        control,
        lambda index, done: progress.append((index, done)),
    )
    elapsed = time.monotonic() - started

    assert result == "paused"
    assert elapsed < 1.0
    assert requests == []
    assert temp_path.read_bytes() == prefix
    assert progress == expected_progress
    loaded = store.load("t1")
    assert loaded is not None
    assert len(loaded.parts) == 1
    assert loaded.parts[0].actual_size == len(prefix)
    assert loaded.parts[0].md5 == hashlib.md5(prefix).hexdigest()
