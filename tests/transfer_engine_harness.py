"""Headless transfer harness: local HTTP source, protocol mock, service env.

Imported by ``test_transfer_engine_headless.py``; creates no Qt objects.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from openwopan.app.file_browser import FileBrowserService
from openwopan.storage.settings import AppSettings
from openwopan.tasks.download import DownloadTaskStore
from openwopan.tasks.upload import UploadTaskStore
from openwopan.wopan.client import IV, TOKEN_COOKIE_NAME, WopanClient
from openwopan.wopan.models import WopanItem, WopanItemKind

TOKEN = "synthetic-token-0123456789abcdef"  # first 16 chars form the AES key
DOWNLOAD_PAYLOAD = bytes(range(256)) * (4096 * 4)  # 4 MiB
UPLOAD_PAYLOAD = bytes(range(256)) * 49152  # 12 MiB -> three 5 MiB parts
GET_CHUNK = 64 * 1024


def _decrypt_param(data: str, key: str) -> dict[str, object]:
    decryptor = Cipher(algorithms.AES(key.encode()), modes.CBC(IV.encode())).decryptor()
    padded = decryptor.update(base64.b64decode(data)) + decryptor.finalize()
    return json.loads(padded[: -padded[-1]].decode())


def _form_field(body: bytes, name: str) -> str | None:
    marker = f'name="{name}"'.encode()
    start = body.find(marker)
    if start < 0:
        return None
    _, _, tail = body[start:].partition(b"\r\n\r\n")
    return tail.split(b"\r\n", 1)[0].decode(errors="replace") or None


def _file_part(body: bytes) -> bytes:
    start = body.find(b'name="file"')
    if start < 0:
        return b""
    _, _, tail = body[start:].partition(b"\r\n\r\n")
    return tail.rsplit(b"\r\n--", 1)[0]


class LocalSource:
    """Local HTTP source for ranged downloads and the upload2C part sink.

    ``block_upload_part`` gates one part request inside ``do_POST``: the
    request reaches the server, ``upload_part_started`` fires, and the reply
    is withheld until ``release_upload_part`` is set. Tests use it to pause an
    upload deterministically while one part is in flight.
    """

    def __init__(self, *, throttle: bool, block_upload_part: int | None = None) -> None:
        self.payload = DOWNLOAD_PAYLOAD
        self.throttle = throttle
        self.accepted: list[tuple[str, int, bytes]] = []
        self.requested_parts: list[int] = []
        self.reject_names: set[str] = set()
        self.block_upload_part = block_upload_part
        self.upload_part_started = threading.Event()
        self.release_upload_part = threading.Event()
        state = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                return None

            def do_HEAD(self) -> None:  # noqa: N802 - http.server naming
                self.send_response(200)
                self.send_header("Content-Length", str(len(state.payload)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802 - http.server naming
                header = self.headers.get("Range", "")
                start, end = 0, len(state.payload) - 1
                if header.startswith("bytes="):
                    first, _, last = header[6:].partition("-")
                    start = int(first)
                    end = int(last) if last else end
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(state.payload)}")
                else:
                    self.send_response(200)
                body = state.payload[start : end + 1]
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                for offset in range(0, len(body), GET_CHUNK):
                    self.wfile.write(body[offset : offset + GET_CHUNK])
                    if state.throttle:
                        self.wfile.flush()
                        time.sleep(0.02)

            def do_POST(self) -> None:  # noqa: N802 - http.server naming
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                name = _form_field(raw, "fileName") or "uploaded.bin"
                part_index = int(_form_field(raw, "partIndex") or "1")
                state.requested_parts.append(part_index)
                if state.block_upload_part == part_index:
                    state.upload_part_started.set()
                    state.release_upload_part.wait(30)
                if name in state.reject_names:
                    reply: dict[str, object] = {"code": "150001", "msg": "upload rejected"}
                else:
                    state.accepted.append((name, part_index, _file_part(raw)))
                    reply = {"code": "0000", "data": {"fid": f"fid-{name}"}}
                body = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def uploaded_bytes(self, name: str) -> bytes:
        # A paused part request may be recorded truncated before the resumed
        # request for the same index arrives; the last attempt per index wins.
        latest: dict[int, bytes] = {}
        for accepted_name, index, content in self.accepted:
            if accepted_name == name:
                latest[index] = content
        return b"".join(latest[index] for index in sorted(latest))

    def part_count(self, name: str) -> int:
        return sum(1 for accepted_name, _, _ in self.accepted if accepted_name == name)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Protocol:
    """WoPan dispatcher mock for the calls these flows make."""

    def __init__(self, source: LocalSource) -> None:
        self._source = source

    def client(self) -> httpx.Client:
        """Protocol calls go to the mock; upload parts reach the local source."""
        return httpx.Client(
            mounts={"https://panservice.mail.wo.cn": httpx.MockTransport(self._answer)},
            trust_env=False,
            # A short read timeout lets a pause (which closes the active
            # response) surface promptly instead of blocking for 30 s.
            timeout=httpx.Timeout(connect=10.0, read=1.0, write=30.0, pool=10.0),
        )

    def _answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        key = str(body.get("header", {}).get("key", ""))
        param = _decrypt_param(str(body.get("body", {}).get("param", "")), TOKEN[:16])
        return httpx.Response(
            200,
            json={"STATUS": "200", "RSP": {"RSP_CODE": "0000", "DATA": self._data(key, param)}},
        )

    def _data(self, key: str, param: dict[str, object]) -> object:
        if key == "GetDownloadUrl":
            fids = param.get("fidList")
            fid = str(fids[0]) if isinstance(fids, list) and fids else ""
            return [{"fid": fid, "downloadUrl": f"{self._source.base_url}/payload"}]
        if key == "GetZoneInfo":
            return {"url": self._source.base_url}
        return {"systemDirs": [], "files": []}


class Env:
    """One service instance over shared on-disk stores (a 'process run')."""

    def __init__(self, store_root: Path, source: LocalSource) -> None:
        self.events: list[object] = []
        http_client = Protocol(source).client()
        self.service = FileBrowserService(
            WopanClient(f"{TOKEN_COOKIE_NAME}={TOKEN}", http_client=http_client),
            http_client=http_client,
            settings=AppSettings(
                enable_quick_transfer=False,
                upload_part_size_mb=5,
                max_upload_threads=1,
                retry_max_attempts=0,
                max_download_threads=2,
                max_concurrent_downloads=2,
                max_concurrent_uploads=2,
            ),
            download_store=DownloadTaskStore(store_root / "downloads"),
            upload_store=UploadTaskStore(store_root / "uploads"),
            upload_event_callback=self.events.append,
        )

    def close(self) -> None:
        self.service.close_downloads()
        self.service.close_uploads()

    def upload_status(self, task_id: str) -> str:
        return next(
            record.status for record in self.service.upload_records() if record.task_id == task_id
        )

    def download_status(self, task_id: str) -> str:
        return str(self.service._download_scheduler.state(task_id).status)  # type: ignore[attr-defined]

    def download_bytes(self, task_id: str) -> int:
        state = self.service._download_scheduler.state(task_id)  # type: ignore[attr-defined]
        return int(state.bytes_done)


def wait_for(condition: Callable[[], bool], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("condition not reached in time")


def download_item(download_id: str, name: str) -> WopanItem:
    return WopanItem(
        item_id=f"item-{download_id}",
        name=name,
        kind=WopanItemKind.FILE,
        download_id=download_id,
        size=len(DOWNLOAD_PAYLOAD),
    )
