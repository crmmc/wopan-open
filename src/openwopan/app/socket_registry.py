"""Socket registry backend that makes blocked HTTP reads wakeable on close."""

from __future__ import annotations

import logging
import socket
import ssl
import threading
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx

LOGGER = logging.getLogger(__name__)
_REGISTRY_ATTR = "_openwopan_socket_registry"


class RegisteredNetworkBackend(httpcore.NetworkBackend):
    """Delegate to ``SyncBackend`` and track every connected stream."""

    def __init__(
        self, registry: SocketRegistry, delegate: httpcore.NetworkBackend | None = None
    ) -> None:
        self._registry = registry
        self._delegate = delegate or httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        stream = self._delegate.connect_tcp(
            host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return self._registry.wrap(stream)

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        stream = self._delegate.connect_unix_socket(
            path, timeout=timeout, socket_options=socket_options
        )
        return self._registry.wrap(stream)

    def sleep(self, seconds: float) -> None:
        self._delegate.sleep(seconds)


class _RegisteredStream(httpcore.NetworkStream):
    def __init__(self, inner: httpcore.NetworkStream, registry: SocketRegistry) -> None:
        self._inner = inner
        self._registry = registry

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, timeout)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, timeout)

    def close(self) -> None:
        self._registry.unregister(self)
        self._inner.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        self._registry.unregister(self)
        return self._registry.wrap(
            self._inner.start_tls(ssl_context, server_hostname, timeout)
        )

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class SocketRegistry:
    """Thread-safe registry of live HTTP streams with a global shutdown."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._streams: set[_RegisteredStream] = set()
        self._backend = RegisteredNetworkBackend(self)

    @property
    def backend(self) -> httpcore.NetworkBackend:
        return self._backend

    def wrap(self, stream: httpcore.NetworkStream) -> httpcore.NetworkStream:
        wrapped = _RegisteredStream(stream, self)
        with self._lock:
            self._streams.add(wrapped)
        return wrapped

    def unregister(self, stream: httpcore.NetworkStream) -> None:
        with self._lock:
            self._streams.discard(stream)

    def active_count(self) -> int:
        with self._lock:
            return len(self._streams)

    def shutdown_all(self) -> None:
        """Shutdown every registered socket so blocked reads return promptly."""
        with self._lock:
            streams = tuple(self._streams)
        for stream in streams:
            try:
                sock = stream.get_extra_info("socket")
            except Exception:  # noqa: BLE001 - a broken stream must not stop wakeup
                LOGGER.debug("socket_registry.get_socket_failed")
                continue
            if sock is None:
                continue
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def build_registered_http_client(
    registry: SocketRegistry,
    *,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = False,
    timeout: httpx.Timeout | float = 30.0,
    mounts: dict[str, httpx.BaseTransport] | None = None,
) -> httpx.Client:
    """Build an ``httpx.Client`` whose transport uses ``registry.backend``."""
    pool = httpcore.ConnectionPool(
        ssl_context=httpx.create_ssl_context(),
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=5.0,
        network_backend=registry.backend,
    )
    transport = httpx.HTTPTransport()
    transport._pool = pool
    client = httpx.Client(
        transport=transport,
        mounts=mounts,
        headers=headers or {},
        follow_redirects=follow_redirects,
        timeout=timeout,
    )
    setattr(client, _REGISTRY_ATTR, registry)
    return client


def registry_for_client(client: object | None) -> SocketRegistry | None:
    """Return the registry attached to a client built by this module."""
    registry = getattr(client, _REGISTRY_ATTR, None)
    return registry if isinstance(registry, SocketRegistry) else None
