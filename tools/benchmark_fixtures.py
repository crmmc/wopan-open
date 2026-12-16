"""Local-only fixtures for the OpenWoPan desktop benchmark.

A stateful WoPan protocol mock, a localhost byte source for the real transfer
engines, and the real service/window wiring. Nothing leaves 127.0.0.1 and no
real credential is used.
"""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import benchmark_harness as bh
import httpx
from benchmark_source import ROOT_DIRECTORY_ID, LocalSource
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from openwopan.app.file_browser import FileBrowserService
from openwopan.auth.session import AuthSession
from openwopan.storage.settings import AppSettings
from openwopan.tasks.download import DownloadTaskStore
from openwopan.tasks.upload import UploadTaskStore
from openwopan.ui.main_window import MAIN_WINDOW_DEFAULT_SIZE, MainWindow
from openwopan.wopan.client import IV, TOKEN_COOKIE_NAME, WopanClient
from openwopan.wopan.errors import WopanBusinessError
from openwopan.wopan.models import WopanItem, WopanItemKind

TOKEN = "nxnhs-bench-token-0123456789"  # synthetic; first 16 chars form the crypto key


def wopan_item(item_id: str, name: str, parent: str = ROOT_DIRECTORY_ID,
               size: int | None = 1024, download_id: str | None = None,
               kind: WopanItemKind = WopanItemKind.FILE) -> WopanItem:
    return WopanItem(item_id=item_id, name=name, kind=kind, parent_id=parent,
                     file_type="4" if kind is WopanItemKind.FILE else "0",
                     download_id=download_id, size=size,
                     updated_at=datetime(2026, 12, 13, 12, 0, 0))


def tenk_items(count: int = 10000) -> list[WopanItem]:
    return [wopan_item(f"big-{i}", f"file-{i:05d}.bin", "big", i * 7919, f"fid-{i}")
            for i in range(count)]


def big_root_listing(count: int) -> list[dict[str, Any]]:
    """Raw root-listing entries (all files) for the tenk-rows scenario."""
    return [{"id": f"big-{i}", "name": f"file-{i:05d}.bin", "type": "1",
             "fid": f"fid-{i}", "size": i * 7919} for i in range(count)]


def decrypt_param(data: str, key: str) -> str:
    """Inverse of the client's AES-CBC body encryption, using public constants.

    The product keeps its decrypt helper private; re-implementing it here from
    the public ``IV`` constant avoids importing a private symbol.
    """
    decryptor = Cipher(algorithms.AES(key.encode()), modes.CBC(IV.encode())).decryptor()
    padded = decryptor.update(base64.b64decode(data)) + decryptor.finalize()
    return padded[: -padded[-1]].decode()


class Cloud:
    """Stateful protocol fixture: listings, recycle bin, and failure switches."""
    def __init__(self) -> None:
        self.listings: dict[str, list[dict[str, Any]]] = {
            "0": [{"id": "docs", "name": "Docs", "type": "0"},
                  {"id": "file-1", "name": "report.txt", "type": "1", "fid": "fid-1",
                   "size": 1024}],
            "docs": [{"id": "doc-1", "name": "doc.txt", "type": "1", "fid": "fid-doc",
                      "size": 10}],
        }
        self.recycles = [{"deleteNo": "del-1", "id": "old-1", "name": "old.txt", "type": "1"}]
        self.sequence = 0
        self.lock = threading.Lock()
        self.fail_delete = False
        self.fail_upload_name: str | None = None
        self.listing_delay_s = 0.0
        self.expire_next = False

    def items(self, parent: str) -> list[dict[str, Any]]:
        return [{**item, "parentDirectoryId": parent} for item in self.listings.get(parent, [])]

    def find(self, item_id: str) -> dict[str, Any] | None:
        return next((i for e in self.listings.values() for i in e if i["id"] == item_id), None)

    def add_folder(self, parent: str, name: str) -> str:
        with self.lock:
            self.sequence += 1
            folder_id = f"folder-{self.sequence}"
        self.listings.setdefault(parent, []).append({"id": folder_id, "name": name, "type": "0"})
        return folder_id

    def delete(self, ids: list[str]) -> None:
        for parent in list(self.listings):
            self.listings[parent] = [i for i in self.listings[parent] if i["id"] not in ids]

    def move(self, ids: list[str], target: str) -> None:
        moving = [i for e in self.listings.values() for i in e if i["id"] in ids]
        self.delete(ids)
        self.listings.setdefault(target, []).extend(
            {**item, "parentDirectoryId": target} for item in moving)

    def rename_item_raw(self, param: dict[str, Any]) -> dict[str, Any]:
        item = self.find(str(param.get("id")))
        if item is not None:
            item["name"] = param.get("name")
        return {}

    def delete_checked(self, ids: list[str]) -> dict[str, Any]:
        if self.fail_delete:
            raise WopanBusinessError("150001", "delete rejected")
        self.delete(ids)
        return {}


def _param(request: httpx.Request) -> tuple[str, dict[str, Any]]:
    body = json.loads(request.content or b"{}")
    raw = str(body.get("body", {}).get("param", ""))
    key = str(body.get("header", {}).get("key", ""))
    try:
        return key, json.loads(decrypt_param(raw, TOKEN[:16]))
    except (ValueError, UnicodeDecodeError):
        return key, {}


def _reply(data: Any, code: str = "0000") -> httpx.Response:
    return httpx.Response(200, json={"STATUS": "200", "RSP": {"RSP_CODE": code, "DATA": data}})


def _search(cloud: Cloud, word: str) -> dict[str, Any]:
    return {"personalResult": [
        {"id": i["id"], "fileName": i["name"], "fileSize": i.get("size", 1),
         "directoryId": parent, "fid": i.get("fid", i["id"])}
        for parent, entries in cloud.listings.items() for i in entries
        if i.get("type") == "1" and word.casefold() in str(i["name"]).casefold()]}


def _handlers(cloud: Cloud, source: LocalSource) -> dict[str, Any]:
    ids = lambda p: [*p.get("dirList", []), *p.get("fileList", [])]  # noqa: E731
    parent = lambda p: str(p.get("parentDirectoryId") or ROOT_DIRECTORY_ID)  # noqa: E731
    return {
        "QueryAllFiles": lambda p: {"systemDirs": [], "files": cloud.items(parent(p))},
        "CreateDirectory": lambda p: {"id": cloud.add_folder(parent(p),
                                                             str(p.get("directoryName")))},
        "RenameFileOrDirectory": lambda p: cloud.rename_item_raw(p),
        "DeleteFile": lambda p: cloud.delete_checked(ids(p)),
        "MoveFile": lambda p: cloud.move(ids(p), str(p.get("targetDirId") or "0")) or {},
        "SearchFile": lambda p: _search(cloud, str(p.get("keyWord", ""))),
        "GetDirectoryPath": lambda p: [{"id": str(p.get("directoryId")),
                                        "directoryName": "Docs"}],
        "QueryRecycleData": lambda p: list(cloud.recycles),
        "GetDownloadUrl": lambda p: [
            {"fid": str(p.get("fidList", ["bench-fid"])[0]),
             "downloadUrl": f"{source.base_url}/payload.bin"}],
        "GetZoneInfo": lambda p: {"url": source.base_url},
        "QueryCloudUsageInfo": lambda p: {"usageInfo": {"byteUsedSize": 1, "byteTotalSize": 100}},
    }


def dispatch(cloud: Cloud, source: LocalSource) -> httpx.MockTransport:
    """Answer the protocol calls the benchmark and behavior matrix exercise."""
    handlers = _handlers(cloud, source)

    def answer(request: httpx.Request) -> httpx.Response:
        if cloud.expire_next:
            cloud.expire_next = False
            return _reply(None, code="1001")
        key, param = _param(request)
        if cloud.listing_delay_s and key == "QueryAllFiles":
            import time as _t
            _t.sleep(cloud.listing_delay_s)
        if key in ("ReductionRecycleData", "DeleteRecycleData", "EmptyRecycleData"):
            cloud.recycles.clear()
            return _reply({})
        handler = handlers.get(key)
        return _reply(handler(param) if handler else {})

    return httpx.MockTransport(answer)


def build_service(source: LocalSource, workdir: Path, cloud: Cloud) -> FileBrowserService:
    """Real FileBrowserService over the protocol mock and localhost source."""
    client = httpx.Client(mounts={"https://panservice.mail.wo.cn": dispatch(cloud, source)},
                          trust_env=False)
    return FileBrowserService(
        WopanClient(f"{TOKEN_COOKIE_NAME}={TOKEN}", http_client=client),
        http_client=client,
        settings=AppSettings(default_download_path=workdir / "downloads",
                             ask_download_location=False, enable_quick_transfer=False),
        download_store=DownloadTaskStore(workdir / "download-store"),
        upload_store=UploadTaskStore(workdir / "upload-store"),
    )


def build_window(backend: Any, settings_path: Path | None) -> MainWindow:
    """Construct, size and show the real main window against one backend.

    ``MainWindow(backend)`` only stores the backend; the public
    ``set_file_browser`` call is what loads the root directory.
    """
    window = MainWindow(backend, settings_path=settings_path)
    window.resize(*MAIN_WINDOW_DEFAULT_SIZE)
    window.show()
    return window


def session(workdir: Path, *, throttle: bool = False, size: int = 32 * 1024 * 1024,
            big_root: bool = False, attach: bool = True) -> tuple[Any, ...]:
    """A shown, signed-in MainWindow over the real service and local fixtures.

    ``big_root`` makes the root listing 10000 rows so the tenk scenario drives
    its first render through the public ``refresh_current_directory()`` path.
    ``attach=False`` skips the initial load, so a caller times that public call.
    """
    app = bh.ensure_app()
    cloud = Cloud()
    if big_root:
        cloud.listings[ROOT_DIRECTORY_ID] = big_root_listing(10000)
    source = LocalSource(cloud=cloud, size=size, throttle=throttle)
    service = build_service(source, workdir, cloud)
    window = build_window(service, workdir / "settings.json")
    window.set_auth_session(AuthSession(account_id="bench-account"))
    if attach:
        window.set_file_browser(service)
        bh.pump(app, 5, lambda: len(window.displayed_items()) >= 1)
    bh.auto_accept_dialogs()
    return app, cloud, source, service, window


def stream_rig(args: Any) -> tuple[Any, ...]:
    """Signed-in window plus synthetic files for the sustained transfer children."""
    work = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp())
    app, _cloud, source, _service, window = session(work, throttle=args.throttle)
    enqueue = args.scenario.startswith("enqueue")
    header = {"round": args.round, "commit": args.commit or "child",
              "platform": args.platform_name,
              "scenario": "transfer-slow" if args.throttle
              else ("enqueue-1000" if enqueue else "transfer-stable")}
    files = tuple(work / f"up-{i:04d}.bin" for i in range(1000))
    for path in files:
        path.write_bytes(b"x")
    (work / "downloads").mkdir(parents=True, exist_ok=True)
    return window, source, app, work, header, files


def close_session(app: Any, source: Any, window: Any) -> None:
    """Tear down one fixture session: window, deferred deletes, local server."""
    window.close()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not window._shutdown_complete:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()
    source.close()


def set_failure(cloud: Cloud, kind: str) -> None:
    """Flip one protocol failure switch on the shared ``Cloud``."""
    setattr(cloud, f"fail_{kind}", True)
