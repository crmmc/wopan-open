"""SocketRegistry edge paths: unix connect, sleep, TLS re-wrap, broken streams."""

from __future__ import annotations

import logging
import socket
import ssl
from types import SimpleNamespace

import pytest

from openwopan.app.file_browser import FileBrowserService
from openwopan.app.socket_registry import (
    RegisteredNetworkBackend,
    SocketRegistry,
    build_registered_http_client,
)


class _FakeSocket:
    def __init__(self) -> None:
        self.shutdown_calls: list[int] = []

    def shutdown(self, how: int) -> None:
        self.shutdown_calls.append(how)


class _FakeStream:
    def __init__(
        self,
        *,
        extra: dict[str, object] | None = None,
        info_error: bool = False,
        tls_result: _FakeStream | None = None,
    ) -> None:
        self._extra = extra or {}
        self._info_error = info_error
        self._tls_result = tls_result
        self.closed = False
        self.tls_calls: list[tuple[ssl.SSLContext, str | None, float | None]] = []

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return b""

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> _FakeStream:
        self.tls_calls.append((ssl_context, server_hostname, timeout))
        assert self._tls_result is not None
        return self._tls_result

    def get_extra_info(self, info: str) -> object:
        if self._info_error:
            raise RuntimeError("stream is gone")
        return self._extra.get(info)


class _RecordingDelegate:
    def __init__(self, stream: _FakeStream) -> None:
        self.stream = stream
        self.unix_calls: list[tuple[str, float | None, object]] = []
        self.sleeps: list[float] = []

    def connect_tcp(self, *args: object, **kwargs: object) -> _FakeStream:
        raise AssertionError("unexpected connect_tcp")

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: object = None,
    ) -> _FakeStream:
        self.unix_calls.append((path, timeout, socket_options))
        return self.stream

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def test_backend_connect_unix_socket_wraps_stream_and_sleep_delegates() -> None:
    registry = SocketRegistry()
    inner = _FakeStream()
    delegate = _RecordingDelegate(inner)
    backend = RegisteredNetworkBackend(registry, delegate)  # type: ignore[arg-type]
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]

    stream = backend.connect_unix_socket("/tmp/wopan.sock", timeout=1.5, socket_options=options)

    assert delegate.unix_calls == [("/tmp/wopan.sock", 1.5, options)]
    assert stream is not inner
    assert registry.active_count() == 1

    backend.sleep(0.25)
    assert delegate.sleeps == [0.25]

    stream.close()
    assert inner.closed is True
    assert registry.active_count() == 0


def test_start_tls_replaces_registration_with_wrapped_stream() -> None:
    registry = SocketRegistry()
    raw_socket = _FakeSocket()
    tls_socket = _FakeSocket()
    tls_inner = _FakeStream(extra={"socket": tls_socket})
    raw_inner = _FakeStream(extra={"socket": raw_socket}, tls_result=tls_inner)
    wrapped = registry.wrap(raw_inner)
    context = ssl.create_default_context()

    tls_stream = wrapped.start_tls(context, "example.com", 2.0)

    assert raw_inner.tls_calls == [(context, "example.com", 2.0)]
    assert registry.active_count() == 1
    registry.shutdown_all()
    assert raw_socket.shutdown_calls == []
    assert tls_socket.shutdown_calls == [socket.SHUT_RDWR]

    tls_stream.close()
    assert tls_inner.closed is True
    assert registry.active_count() == 0


def test_shutdown_all_skips_broken_and_socketless_streams(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="openwopan.app.socket_registry")
    registry = SocketRegistry()
    broken = registry.wrap(_FakeStream(info_error=True))
    socketless = registry.wrap(_FakeStream(extra={"socket": None}))
    healthy_socket = _FakeSocket()
    healthy = registry.wrap(_FakeStream(extra={"socket": healthy_socket}))

    registry.shutdown_all()

    assert "socket_registry.get_socket_failed" in caplog.text
    assert healthy_socket.shutdown_calls == [socket.SHUT_RDWR]
    assert registry.active_count() == 3

    broken.close()
    socketless.close()
    healthy.close()
    assert registry.active_count() == 0


def test_file_browser_tracks_distinct_protocol_and_transfer_registries() -> None:
    protocol_registry = SocketRegistry()
    transfer_registry = SocketRegistry()
    protocol_http = build_registered_http_client(protocol_registry)
    transfer_http = build_registered_http_client(transfer_registry)
    protocol_socket = _FakeSocket()
    transfer_socket = _FakeSocket()
    protocol_registry.wrap(_FakeStream(extra={"socket": protocol_socket}))
    transfer_registry.wrap(_FakeStream(extra={"socket": transfer_socket}))
    client = SimpleNamespace(_http_client=protocol_http)
    service = FileBrowserService(client, http_client=transfer_http)  # type: ignore[arg-type]
    try:
        assert service._socket_registries == [transfer_registry, protocol_registry]
        service.shutdown_transfer_sockets()
        assert protocol_socket.shutdown_calls == [socket.SHUT_RDWR]
        assert transfer_socket.shutdown_calls == [socket.SHUT_RDWR]
    finally:
        protocol_http.close()
        transfer_http.close()
