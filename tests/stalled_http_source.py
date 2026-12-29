"""Local HTTP source that sends a response head plus a small body then stalls."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_TOTAL_SIZE = 8 * 1024 * 1024
# One full download chunk: httpx iter_bytes only yields complete chunks, so
# this is the smallest partial body that reaches the part worker's temp file.
DEFAULT_PARTIAL_BYTES = 256 * 1024


class _StalledServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        total_size: int,
        partial_bytes: int,
    ) -> None:
        super().__init__(address, _StalledHandler)
        self.total_size = total_size
        self.partial_bytes = partial_bytes
        self.partial_sent = threading.Event()
        self.release = threading.Event()
        self.handler_done = threading.Event()
        self.request_ranges: list[str] = []

    @property
    def server_address_any(self) -> Any:
        return self.server_address


class _StalledHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _StalledServer

    def log_message(self, *args: object) -> None:
        pass

    def do_HEAD(self) -> None:  # noqa: N802 - http.server naming
        self.send_response(200)
        self.send_header("Content-Length", str(self.server.total_size))
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        range_header = self.headers.get("Range", "")
        self.server.request_ranges.append(range_header)
        start_text, _, end_text = range_header.partition("=")[2].partition("-")
        start = int(start_text) if start_text else 0
        end = int(end_text) if end_text else self.server.total_size - 1
        length = end - start + 1
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{self.server.total_size}")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        try:
            self.wfile.write(b"x" * self.server.partial_bytes)
            self.wfile.flush()
        except OSError:
            pass
        self.server.partial_sent.set()
        self.server.release.wait(5)
        self.server.handler_done.set()


class StalledHTTPSource:
    """Serve one Range request partially and hold the socket open until released."""

    def __init__(
        self,
        *,
        total_size: int = DEFAULT_TOTAL_SIZE,
        partial_bytes: int = DEFAULT_PARTIAL_BYTES,
    ) -> None:
        self.total_size = total_size
        self.partial_bytes = partial_bytes
        self._server = _StalledServer(
            ("127.0.0.1", 0), total_size=total_size, partial_bytes=partial_bytes
        )
        self.partial_sent = self._server.partial_sent
        self.release = self._server.release
        self.handler_done = self._server.handler_done
        self.request_ranges = self._server.request_ranges
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name="stalled-http-source"
        )
        self._thread.start()

    @property
    def url(self) -> str:
        port = self._server.server_address_any[1]
        return f"http://127.0.0.1:{port}/file.bin"

    def close(self) -> None:
        self.release.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(2)


class _StalledRangesServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        content: bytes,
        stall_from: int,
        partial_bytes: int,
    ) -> None:
        super().__init__(address, _StalledRangesHandler)
        self.content = content
        self.stall_from = stall_from
        self.partial_bytes = partial_bytes
        self.release = threading.Event()
        self.request_ranges: list[str] = []
        self._stalled_condition = threading.Condition()
        self._stalled = 0

    @property
    def server_address_any(self) -> Any:
        return self.server_address

    def note_stalled(self) -> None:
        with self._stalled_condition:
            self._stalled += 1
            self._stalled_condition.notify_all()

    def wait_stalled(self, count: int, timeout: float) -> bool:
        with self._stalled_condition:
            return self._stalled_condition.wait_for(lambda: self._stalled >= count, timeout)


class _StalledRangesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _StalledRangesServer

    def log_message(self, *args: object) -> None:
        pass

    def _request_range(self) -> tuple[int, int]:
        range_header = self.headers.get("Range", "")
        self.server.request_ranges.append(range_header)
        start_text, _, end_text = range_header.partition("=")[2].partition("-")
        start = int(start_text) if start_text else 0
        end = int(end_text) if end_text else len(self.server.content) - 1
        return start, end

    def do_HEAD(self) -> None:  # noqa: N802 - http.server naming
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.server.content)))
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        start, end = self._request_range()
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.server.content)}")
        self.send_header("Content-Length", str(end - start + 1))
        if start < self.server.stall_from or self.server.release.is_set():
            self.end_headers()
            try:
                self.wfile.write(self.server.content[start : end + 1])
                self.wfile.flush()
            except OSError:
                pass
            return
        # The stalled body can never complete on its own: close the connection
        # once released instead of lingering on keep-alive reads against a
        # client blocked in recv().
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(self.server.content[start : start + self.server.partial_bytes])
            self.wfile.flush()
        except OSError:
            return
        self.server.note_stalled()
        self.server.release.wait(10)


class StalledRangesHTTPSource:
    """Serve early ranges completely and stall every range from ``stall_from`` on.

    Completing the early ranges lets the Range dispatcher grow its worker
    allowance past one; each stalled range sends ``partial_bytes`` and then
    holds its connection open until ``release`` is set, so several Range
    workers block in reads at the same time.
    """

    def __init__(
        self,
        *,
        content: bytes,
        stall_from: int,
        partial_bytes: int,
    ) -> None:
        self._server = _StalledRangesServer(
            ("127.0.0.1", 0),
            content=content,
            stall_from=stall_from,
            partial_bytes=partial_bytes,
        )
        self.release = self._server.release
        self.request_ranges = self._server.request_ranges
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name="stalled-ranges-http-source"
        )
        self._thread.start()

    @property
    def url(self) -> str:
        port = self._server.server_address_any[1]
        return f"http://127.0.0.1:{port}/file.bin"

    def wait_stalled(self, count: int, timeout: float = 5.0) -> bool:
        return self._server.wait_stalled(count, timeout)

    def close(self) -> None:
        self.release.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(2)


class _StalledUploadServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, _StalledUploadHandler)
        self.request_received = threading.Event()
        self.release = threading.Event()
        self.handler_done = threading.Event()


class _StalledUploadHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _StalledUploadServer

    def log_message(self, *args: object) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        length_text = self.headers.get("Content-Length", "0") or "0"
        try:
            remaining = int(length_text)
        except ValueError:
            remaining = 0
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        self.server.request_received.set()
        self.server.release.wait(10)
        self.server.handler_done.set()


class StalledUploadSource:
    """Accept an upload POST and hold the connection without responding."""

    def __init__(self) -> None:
        self._server = _StalledUploadServer(("127.0.0.1", 0))
        self.request_received = self._server.request_received
        self.release = self._server.release
        self.handler_done = self._server.handler_done
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name="stalled-upload-source"
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self.release.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(2)
