"""Localhost byte source for the OpenWoPan desktop benchmark (product code untouched).

Serves HEAD / ranged GET downloads and the upload2C POST sink on 127.0.0.1 so the
real download and upload engines run unmodified. Optional throttling paces every
chunk in both directions, which is what separates the stable and slow scenarios.
Download and upload bytes are counted separately so per-direction throughput is
recoverable.
"""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

CHUNK = 256 * 1024
CHUNK_SLEEP_S = 0.02
ROOT_DIRECTORY_ID = "0"


class _State:
    def __init__(self, payload: bytes, throttle: bool, cloud: Any) -> None:
        self.payload, self.throttle, self.cloud = payload, throttle, cloud
        self.received_download = 0
        self.received_upload = 0
        # Names the server acknowledged with code=0000: upload valid bytes are
        # the local sizes of these files, not the multipart request lengths.
        self.accepted_uploads: set[str] = set()

    @property
    def received(self) -> int:
        return self.received_download + self.received_upload


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Swallow the disconnect races a benchmark client produces (F4)."""
        import sys

        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        pass

    @property
    def state(self) -> _State:
        return self.server.state  # type: ignore[attr-defined]

    def send_chunk(self, chunk: bytes) -> None:
        step = CHUNK if self.state.throttle else len(chunk) or 1
        try:
            for offset in range(0, len(chunk), step):
                piece = chunk[offset : offset + step]
                self.wfile.write(piece)
                self.state.received_download += len(piece)
                if self.state.throttle:
                    self.wfile.flush()
                    time.sleep(CHUNK_SLEEP_S)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_HEAD(self) -> None:  # noqa: N802 - http.server naming
        try:
            self.send_response(200)
            self.send_header("Content-Length", str(len(self.state.payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        body, header = self.state.payload, self.headers.get("Range", "")
        start, end = 0, len(body) - 1
        try:
            if header.startswith("bytes="):
                start_text, _, end_text = header[6:].partition("-")
                start = int(start_text)
                end = int(end_text) if end_text else end
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
            else:
                self.send_response(200)
            chunk = body[start : end + 1]
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            return
        self.send_chunk(chunk)

    def read_throttled(self, total: int) -> bytes:
        chunks: list[bytes] = []
        try:
            while total > 0:
                piece = self.rfile.read(min(CHUNK, total))
                if not piece:
                    break
                chunks.append(piece)
                total -= len(piece)
                self.state.received_upload += len(piece)
                if self.state.throttle:
                    time.sleep(CHUNK_SLEEP_S)
        except (BrokenPipeError, ConnectionResetError):
            pass
        return b"".join(chunks)

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        try:
            raw = self.read_throttled(int(self.headers.get("Content-Length", "0")))
            name = _form_field(raw, "fileName") or "uploaded.bin"
            parent = _form_field(raw, "directoryId") or ROOT_DIRECTORY_ID
            if self.state.cloud.fail_upload_name == name:
                reply = b'{"code":"150001","msg":"upload rejected"}'
            else:
                self.state.accepted_uploads.add(name)
                self.state.cloud.listings.setdefault(parent, []).append(
                    {"id": f"up-{len(raw)}-{name}", "name": name, "type": "1",
                     "fid": f"fid-{len(raw)}", "size": len(raw)})
                reply = b'{"code":"0000","data":{"fid":"fid-uploaded"}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
        except (BrokenPipeError, ConnectionResetError):
            return


def _form_field(body: bytes, name: str) -> str | None:
    start = body.find(f'name="{name}"'.encode())
    if start < 0:
        return None
    _, _, tail = body[start:].partition(b"\r\n\r\n")
    return tail.split(b"\r\n", 1)[0].decode(errors="replace") or None


class LocalSource:
    """Localhost byte source for the real download/upload engines."""
    def __init__(self, cloud: Any, size: int = 32 * 1024 * 1024,
                 throttle: bool = False) -> None:
        self.state = _State(bytes(range(256)) * (size // 256), throttle, cloud)
        self.server = _Server(("127.0.0.1", 0), Handler)
        self.server.state = self.state  # type: ignore[attr-defined]
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
