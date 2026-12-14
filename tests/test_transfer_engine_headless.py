"""AC1: both transfer directions run, pause, restart, resume — without a window.

No QApplication is created and this module imports no PySide6 widget. A local
127.0.0.1 HTTP source serves download bytes and accepts upload2C parts; a
MockTransport answers the WoPan dispatcher. Stores live under tmp_path, and a
fresh service instance over the same stores models an application restart.
The last test re-runs a minimal scenario in a subprocess and asserts PySide6
was never imported.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from transfer_engine_harness import (
    DOWNLOAD_PAYLOAD,
    UPLOAD_PAYLOAD,
    Env,
    LocalSource,
    download_item,
    wait_for,
)


@pytest.fixture
def source() -> Iterator[LocalSource]:
    server = LocalSource(throttle=True)
    yield server
    server.close()


@pytest.fixture
def fast_source() -> Iterator[LocalSource]:
    server = LocalSource(throttle=False)
    yield server
    server.close()


@pytest.fixture
def gated_source() -> Iterator[LocalSource]:
    server = LocalSource(throttle=True, block_upload_part=2)
    yield server
    server.close()


def test_download_pause_restart_resume_keeps_content(
    tmp_path: Path, source: LocalSource
) -> None:
    target = tmp_path / "downloaded.bin"
    stores = tmp_path / "stores"
    first = Env(stores, source)
    try:
        task_id = first.service.submit_download(download_item("dl-1", "big.bin"), target)
        wait_for(lambda: first.download_bytes(task_id) > 0)
        assert first.service.pause_download(task_id)
        wait_for(lambda: first.download_status(task_id) == "已暂停")
        paused_bytes = first.download_bytes(task_id)
        assert 0 < paused_bytes < len(DOWNLOAD_PAYLOAD)
    finally:
        first.close()

    second = Env(stores, source)
    try:
        records = second.service.recover_downloads()
        assert [record.task_id for record in records] == [task_id]
        assert second.service.resume_download(task_id)
        wait_for(lambda: second.download_status(task_id) == "已完成")
        assert target.read_bytes() == DOWNLOAD_PAYLOAD
    finally:
        second.close()


def test_upload_pause_restart_resume_keeps_content(
    tmp_path: Path, gated_source: LocalSource
) -> None:
    local_path = tmp_path / "upload.bin"
    local_path.write_bytes(UPLOAD_PAYLOAD)
    stores = tmp_path / "stores"
    first = Env(stores, gated_source)
    try:
        task_id = first.service.submit_upload("0", local_path, "upload.bin")
        # Part 1 is confirmed by the sink, then part 2 is held in flight, so the
        # pause always lands while exactly one part is still being acknowledged
        # instead of racing the whole three-part pipeline.
        wait_for(lambda: gated_source.part_count("upload.bin") == 1)
        assert gated_source.upload_part_started.wait(30)
        assert first.service.pause_upload(task_id)
        wait_for(lambda: first.upload_status(task_id) == "已暂停")
        gated_source.release_upload_part.set()
        # The in-flight part may still be accepted once; no further part starts.
        wait_for(lambda: gated_source.part_count("upload.bin") == 2)
        assert gated_source.requested_parts == [1, 2]
        assert first.upload_status(task_id) == "已暂停"
    finally:
        gated_source.release_upload_part.set()
        first.close()

    second = Env(stores, gated_source)
    try:
        records = second.service.recover_uploads()
        assert [record.task_id for record in records] == [task_id]
        assert second.service.resume_upload(task_id)
        wait_for(lambda: second.upload_status(task_id) == "已完成")
        assert gated_source.uploaded_bytes("upload.bin") == UPLOAD_PAYLOAD
    finally:
        second.close()


def test_batch_partial_failure_keeps_successes(
    tmp_path: Path, fast_source: LocalSource
) -> None:
    files = _write_files(tmp_path, ("one.bin", "two.bin", "three.bin"))
    fast_source.reject_names = {"two.bin"}
    env = Env(tmp_path / "stores", fast_source)
    try:
        task_ids = [env.service.submit_upload("0", path, path.name) for path in files]
        wait_for(lambda: all(env.upload_status(t) in {"已完成", "失败"} for t in task_ids))
        statuses = {
            path.name: env.upload_status(task_id)
            for path, task_id in zip(files, task_ids, strict=True)
        }
        assert statuses == {"one.bin": "已完成", "two.bin": "失败", "three.bin": "已完成"}
        assert fast_source.uploaded_bytes("one.bin") == files[0].read_bytes()
        assert fast_source.uploaded_bytes("three.bin") == files[2].read_bytes()
        assert fast_source.part_count("two.bin") == 0
    finally:
        env.close()


def test_batch_all_failures_leave_zero_success(tmp_path: Path, fast_source: LocalSource) -> None:
    files = _write_files(tmp_path, ("a.bin", "b.bin", "c.bin"))
    fast_source.reject_names = {path.name for path in files}
    env = Env(tmp_path / "stores", fast_source)
    try:
        task_ids = [env.service.submit_upload("0", path, path.name) for path in files]
        wait_for(lambda: all(env.upload_status(t) == "失败" for t in task_ids))
        assert fast_source.accepted == []
    finally:
        env.close()


def test_duplicate_submission_transfers_once(tmp_path: Path, fast_source: LocalSource) -> None:
    local_path = tmp_path / "once.bin"
    local_path.write_bytes(b"x" * 2048)
    env = Env(tmp_path / "stores", fast_source)
    try:
        first_id = env.service.submit_upload("0", local_path, "once.bin")
        second_id = env.service.submit_upload("0", local_path, "once.bin")
        assert first_id == second_id
        wait_for(lambda: env.upload_status(first_id) == "已完成")
        assert len(env.service.upload_records()) == 1
        assert fast_source.part_count("once.bin") == 1
        assert fast_source.uploaded_bytes("once.bin") == b"x" * 2048
    finally:
        env.close()


def _write_files(root: Path, names: tuple[str, ...]) -> tuple[Path, ...]:
    paths: list[Path] = []
    for index, name in enumerate(names):
        path = root / name
        path.write_bytes(bytes([index + 1]) * 1024)
        paths.append(path)
    return tuple(paths)


_SUBPROCESS_SCRIPT = r"""
import hashlib, json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import httpx

PAYLOAD = b"subprocess-upload-bytes" * 64

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args): return None
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body = json.dumps({"code": "0000", "data": {"fid": "fid"}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

class Server(ThreadingHTTPServer):
    daemon_threads = True

server = Server(("127.0.0.1", 0), Handler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()

TOKEN = "synthetic-token-0123456789abcdef"

def decrypt(data, key):
    import base64
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from openwopan.wopan.client import IV
    d = Cipher(algorithms.AES(key.encode()), modes.CBC(IV.encode())).decryptor()
    padded = d.update(base64.b64decode(data)) + d.finalize()
    return json.loads(padded[: -padded[-1]].decode())

def answer(request):
    body = json.loads(request.content or b"{}")
    key = str(body.get("header", {}).get("key", ""))
    payload = {"url": f"http://127.0.0.1:{port}"} if key == "GetZoneInfo" else {
        "systemDirs": [], "files": []}
    return httpx.Response(
        200, json={"STATUS": "200", "RSP": {"RSP_CODE": "0000", "DATA": payload}})

from openwopan.app.file_browser import FileBrowserService
from openwopan.storage.settings import AppSettings
from openwopan.tasks.download import DownloadTaskStore
from openwopan.tasks.upload import UploadTaskStore
from openwopan.wopan.client import TOKEN_COOKIE_NAME, WopanClient

work = Path(sys.argv[1])
client = httpx.Client(
    mounts={"https://panservice.mail.wo.cn": httpx.MockTransport(answer)},
    trust_env=False,
    timeout=httpx.Timeout(connect=10.0, read=1.0, write=30.0, pool=10.0),
)
service = FileBrowserService(
    WopanClient(f"{TOKEN_COOKIE_NAME}={TOKEN}", http_client=client),
    http_client=client,
    settings=AppSettings(enable_quick_transfer=False, retry_max_attempts=0),
    download_store=DownloadTaskStore(work / "d"),
    upload_store=UploadTaskStore(work / "u"),
)
local = work / "payload.bin"
local.write_bytes(PAYLOAD)
task_id = service.submit_upload("0", local, "payload.bin")
deadline = time.monotonic() + 20
while time.monotonic() < deadline:
    status = next(r.status for r in service.upload_records() if r.task_id == task_id)
    if status == "已完成":
        break
    time.sleep(0.01)
else:
    raise SystemExit(f"upload did not finish: {status}")
service.close_uploads()
server.shutdown()
assert "PySide6" not in sys.modules, "PySide6 was imported"
print("HEADLESS_OK", task_id, hashlib.sha256(PAYLOAD).hexdigest()[:12])
"""


def test_engine_runs_without_qt_imports(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    result = subprocess.run(
        [sys.executable, "-c", _SUBPROCESS_SCRIPT, str(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "HEADLESS_OK" in result.stdout
    assert "PySide6 was imported" not in result.stderr
