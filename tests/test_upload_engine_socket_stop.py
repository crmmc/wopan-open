"""F2: socket registry wakeup and stalled upload close timing."""

from __future__ import annotations

import logging
import socket
import threading
import time

import httpx
import pytest
from PySide6.QtWidgets import QApplication
from stalled_http_source import StalledUploadSource

from openwopan.app.file_browser import FileBrowserService
from openwopan.app.socket_registry import (
    SocketRegistry,
    build_registered_http_client,
)
from openwopan.storage.settings import AppSettings
from openwopan.tasks.upload import UploadTaskStore
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import ORIGIN, REFERER, TOKEN_COOKIE_NAME, WopanClient


def _pump(qapp: QApplication, predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _accepting_server() -> tuple[socket.socket, threading.Thread, list[socket.socket]]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    accepted: list[socket.socket] = []

    def accept_one() -> None:
        conn, _addr = listener.accept()
        accepted.append(conn)

    thread = threading.Thread(target=accept_one, daemon=True)
    thread.start()
    return listener, thread, accepted


def test_socket_registry_tracks_stream_until_close() -> None:
    listener, accept_thread, accepted = _accepting_server()
    try:
        registry = SocketRegistry()
        port = listener.getsockname()[1]
        stream = registry.backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        accept_thread.join(2)
        assert registry.active_count() == 1

        stream.close()
        assert registry.active_count() == 0
        registry.shutdown_all()
    finally:
        for conn in accepted:
            conn.close()
        listener.close()


def test_socket_registry_shutdown_all_wakes_read_and_ignores_closed_socket() -> None:
    listener, accept_thread, accepted = _accepting_server()
    registry = SocketRegistry()
    try:
        port = listener.getsockname()[1]
        stream = registry.backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        accept_thread.join(2)
        result: list[object] = []

        def read_one() -> None:
            try:
                result.append(stream.read(1, timeout=None))
            except Exception as exc:  # noqa: BLE001 - recording wakeup result
                result.append(exc)

        reader = threading.Thread(target=read_one, daemon=True)
        reader.start()
        time.sleep(0.02)
        registry.shutdown_all()
        reader.join(1.0)
        assert not reader.is_alive()
        assert result

        raw = stream.get_extra_info("socket")
        assert raw is not None
        raw.close()
        registry.shutdown_all()  # already-closed socket: must not raise
        stream.close()
        assert registry.active_count() == 0
        SocketRegistry().shutdown_all()  # no connections: no-op
    finally:
        for conn in accepted:
            conn.close()
        listener.close()


def test_stalled_upload_close_wakes_worker_without_read_timeout(
    qapp: QApplication, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="openwopan.app.shutdown")
    source = StalledUploadSource()

    def dispatch(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "STATUS": "200",
                "RSP": {"RSP_CODE": "0000", "DATA": {"url": source.base_url}},
            },
        )

    registry = SocketRegistry()
    client = build_registered_http_client(
        registry,
        headers={"Origin": ORIGIN, "Referer": REFERER},
        follow_redirects=True,
        timeout=httpx.Timeout(connect=5.0, read=None, write=5.0, pool=5.0),
        mounts={"https://panservice.mail.wo.cn": httpx.MockTransport(dispatch)},
    )
    wopan = WopanClient(f"{TOKEN_COOKIE_NAME}=synthetic-upload-token", http_client=client)
    service = FileBrowserService(
        wopan,
        http_client=client,
        settings=AppSettings(
            enable_quick_transfer=False,
            max_upload_threads=1,
            retry_max_attempts=0,
        ),
        upload_store=UploadTaskStore(tmp_path / "uploads"),
    )
    local_path = tmp_path / "stalled.bin"
    local_path.write_bytes(b"payload")
    window = MainWindow(service)
    task_id = service.submit_upload("0", local_path, "stalled.bin")
    try:
        assert _pump(qapp, source.request_received.is_set, 5.0)
        assert service.active_worker_ids() == (task_id,)

        started = time.monotonic()
        window.close()
        close_call_ms = (time.monotonic() - started) * 1000
        assert _pump(qapp, lambda: window._shutdown_complete, 1.0)
        total_ms = (time.monotonic() - started) * 1000

        assert close_call_ms < 50
        assert total_ms < 1000
        assert "shutdown.complete timed_out=False" in caplog.text
        assert "shutdown.timeout" not in caplog.text
        assert service.active_worker_ids() == ()
        assert _pump(
            qapp,
            lambda: not any(
                thread.name.startswith("upload-worker-") for thread in threading.enumerate()
            ),
            1.0,
        )
        upload_threads = [
            thread.name
            for thread in threading.enumerate()
            if thread.name.startswith("upload-worker-")
        ]
        assert upload_threads == []
        records = service.upload_records()
        status = next((record.status for record in records if record.task_id == task_id), "")
        print(
            f"stalled_upload_stop close_call_ms={close_call_ms:.2f} "
            f"shutdown_total_ms={total_ms:.2f} "
            f"active_workers={len(service.active_worker_ids())} "
            f"upload_threads={upload_threads} status={status} timed_out=False"
        )
    finally:
        source.close()
        client.close()
        window.close()
        service.close_downloads()
        service.close_uploads()
