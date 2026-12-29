from __future__ import annotations

import json
import os
import re
import threading
import time
import types
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest

from openwopan.app.file_browser import (
    FileBrowserError,
    FileBrowserLoginRequiredError,
    FileBrowserService,
    FileBrowserUploadCancelledError,
    plan_transfer_batch,
)
from openwopan.storage.settings import AppSettings
from openwopan.tasks.download import (
    DownloadResult,
    DownloadTaskControl,
    DownloadTaskState,
    DownloadTaskStore,
    make_download_task_id,
)
from openwopan.tasks.scheduler import DownloadCallbacks, DownloadScheduler, DownloadTaskInput
from openwopan.tasks.upload import (
    MergeUploadEstimate,
    UploadTaskState,
    UploadTaskStore,
    make_upload_task_id,
    server_file_name,
)
from openwopan.tasks.upload_control import UploadControl
from openwopan.tasks.upload_types import UploadTaskSpec
from openwopan.wopan.client import ROOT_DIRECTORY_ID, UploadResumeContext, WopanClient
from openwopan.wopan.errors import (
    WopanAuthenticationError,
    WopanBusinessError,
    WopanUploadCancelledError,
)
from openwopan.wopan.models import (
    DownloadInfo,
    WopanCloudUsage,
    WopanItem,
    WopanItemKind,
    WopanRecycleItem,
)


class FakeClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.requested_parent_ids: list[str] = []
        self.searched_keywords: list[tuple[str, int, int]] = []
        self.listings: dict[str, list[WopanItem]] = {}
        self.resolved_directory_ids: list[str] = []
        self.directory_paths: dict[str, list[tuple[str, str]]] = {}
        self.created_folders: list[tuple[str, str]] = []
        self.renamed_items: list[tuple[str, str, WopanItemKind, str | None]] = []
        self.deleted_items: list[tuple[str, WopanItemKind]] = []
        self.moved_items: list[tuple[str, WopanItemKind, str]] = []
        self.copied_items: list[tuple[str, WopanItemKind, str]] = []
        self.downloaded_item_ids: list[str] = []
        self.uploaded_files: list[tuple[str, Path]] = []
        self.upload_kwargs: list[dict[str, object]] = []
        self.usage_account_ids: list[str] = []
        self.listed_recycle_bin = False
        self.restored_delete_nos: list[tuple[str, ...]] = []
        self.purged_delete_nos: list[tuple[str, ...]] = []
        self.emptied_recycle_bin = False

    def list_files(self, parent_id: str) -> list[WopanItem]:
        self.requested_parent_ids.append(parent_id)
        if self.error is not None:
            raise self.error
        default = [WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)]
        return list(self.listings.get(parent_id, default))

    def search_files(self, keyword: str, page_no: int = 1, page_size: int = 50) -> list[WopanItem]:
        self.searched_keywords.append((keyword, page_no, page_size))
        if self.error is not None:
            raise self.error
        return [WopanItem(item_id="file-9", name=f"{keyword}.txt", kind=WopanItemKind.FILE)]

    def get_directory_path(self, directory_id: str) -> list[tuple[str, str]]:
        self.resolved_directory_ids.append(directory_id)
        if self.error is not None:
            raise self.error
        return list(self.directory_paths.get(directory_id, []))

    def create_folder(
        self, parent_id: str, name: str, *, reuse_existing: bool = False
    ) -> WopanItem:
        self.created_folders.append((parent_id, name))
        if self.error is not None:
            raise self.error
        return WopanItem(
            item_id="created-folder",
            name=name,
            kind=WopanItemKind.FOLDER,
            parent_id=parent_id,
        )

    def rename(
        self,
        item_id: str,
        new_name: str,
        kind: WopanItemKind,
        file_type: str | None = None,
    ) -> None:
        self.renamed_items.append((item_id, new_name, kind, file_type))
        if self.error is not None:
            raise self.error

    def delete(self, item_id: str, kind: WopanItemKind) -> None:
        self.deleted_items.append((item_id, kind))
        if self.error is not None:
            raise self.error

    def delete_many(self, items: Sequence[tuple[str, WopanItemKind]]) -> None:
        for item_id, kind in items:
            self.delete(item_id, kind)

    def move(self, item_id: str, kind: WopanItemKind, target_parent_id: str) -> None:
        self.moved_items.append((item_id, kind, target_parent_id))
        if self.error is not None:
            raise self.error

    def move_many(self, items: Sequence[tuple[str, WopanItemKind]], target_parent_id: str) -> None:
        for item_id, kind in items:
            self.move(item_id, kind, target_parent_id)

    def copy(self, item_id: str, kind: WopanItemKind, target_parent_id: str) -> None:
        self.copied_items.append((item_id, kind, target_parent_id))
        if self.error is not None:
            raise self.error

    def copy_many(self, items: Sequence[tuple[str, WopanItemKind]], target_parent_id: str) -> None:
        for item_id, kind in items:
            self.copy(item_id, kind, target_parent_id)

    def get_download_info(self, item_id: str) -> DownloadInfo:
        self.downloaded_item_ids.append(item_id)
        if self.error is not None:
            raise self.error
        return DownloadInfo(url="https://download.example.test/file")

    def upload_file(
        self,
        parent_id: str,
        local_path: Path,
        **_kwargs: object,
    ) -> WopanItem:
        self.uploaded_files.append((parent_id, local_path))
        self.upload_kwargs.append(_kwargs)
        if self.error is not None:
            raise self.error
        return WopanItem(
            item_id="uploaded-file",
            name=local_path.name,
            kind=WopanItemKind.FILE,
            parent_id=parent_id,
            download_id="uploaded-fid",
            size=local_path.stat().st_size,
        )

    def query_cloud_usage(self, account_id: str) -> WopanCloudUsage:
        self.usage_account_ids.append(account_id)
        if self.error is not None:
            raise self.error
        return WopanCloudUsage(used_bytes=1024, total_bytes=2048)

    def list_recycle_items(self) -> list[WopanRecycleItem]:
        self.listed_recycle_bin = True
        if self.error is not None:
            raise self.error
        return [
            WopanRecycleItem(
                delete_no="d-1",
                item_id="item-1",
                name="report.txt",
                kind=WopanItemKind.FILE,
                keep_days=30,
            )
        ]

    def restore_recycle_items(self, delete_nos: Sequence[str]) -> None:
        self.restored_delete_nos.append(tuple(delete_nos))
        if self.error is not None:
            raise self.error

    def purge_recycle_items(self, delete_nos: Sequence[str]) -> None:
        self.purged_delete_nos.append(tuple(delete_nos))
        if self.error is not None:
            raise self.error

    def empty_recycle_bin(self) -> None:
        self.emptied_recycle_bin = True
        if self.error is not None:
            raise self.error


def test_file_browser_service_returns_openwopan_items() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]

    items = service.list_directory("0")

    assert client.requested_parent_ids == ["0"]
    assert items[0].name == "Folder"


def test_file_browser_service_delegates_basic_operations() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        file_type="4",
    )

    created = service.create_folder("0", "Reports")
    service.rename_item(item, "renamed.txt")
    service.delete_item(item)
    service.move_item(item, "folder-2")

    assert created.name == "Reports"
    assert client.created_folders == [("0", "Reports")]
    assert client.renamed_items == [("file-1", "renamed.txt", WopanItemKind.FILE, "4")]
    assert client.deleted_items == [("file-1", WopanItemKind.FILE)]
    assert client.moved_items == [("file-1", WopanItemKind.FILE, "folder-2")]


def test_file_browser_service_deletes_many_items_in_one_request() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)
    file_item = WopanItem(
        item_id="file-1", name="report.txt", kind=WopanItemKind.FILE, file_type="4"
    )

    service.delete_items([folder, file_item])

    assert client.deleted_items == [
        ("folder-1", WopanItemKind.FOLDER),
        ("file-1", WopanItemKind.FILE),
    ]


def _batch_task_client(response: httpx.Response) -> tuple[WopanClient, list[httpx.Request]]:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return response

    client = WopanClient(
        "foo=bar; WoCloud-Web-Token=1234567890abcdef-token",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return client, captured


def test_file_browser_service_delete_items_uses_windows_batch_task() -> None:
    client, captured = _batch_task_client(
        httpx.Response(
            200,
            json={"meta": {"code": "200"}, "result": {"success": True, "finish": True}},
        )
    )
    service = FileBrowserService(client)
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)
    file_item = WopanItem(
        item_id="file-1", name="report.txt", kind=WopanItemKind.FILE, file_type="4"
    )

    service.delete_items([folder, file_item])

    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == "https://panservice.mail.wo.cn/wohome/pass/file/batch/createTask"
    assert json.loads(request.content) == {
        "taskType": "DELETE",
        "sourceSpaceType": "0",
        "sourceFileIds": ["file-1"],
        "sourceDirectoryIds": ["folder-1"],
        "deviceNo": "1001000021",
    }


def test_file_browser_service_delete_items_maps_batch_login_expiry() -> None:
    client, _captured = _batch_task_client(
        httpx.Response(200, json={"meta": {"code": "10002404", "message": "未登录"}})
    )
    service = FileBrowserService(client)
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)

    with pytest.raises(FileBrowserLoginRequiredError, match="重新登录"):
        service.delete_items([folder])


def test_file_browser_service_delete_items_maps_batch_failure() -> None:
    client, _captured = _batch_task_client(
        httpx.Response(
            200,
            json={
                "meta": {"code": "200"},
                "result": {"success": False, "finish": True, "failMessage": "部分文件删除失败"},
            },
        )
    )
    service = FileBrowserService(client)
    file_item = WopanItem(item_id="file-1", name="report.txt", kind=WopanItemKind.FILE)

    with pytest.raises(FileBrowserError, match="部分文件删除失败"):
        service.delete_items([file_item])


def test_file_browser_service_move_items_uses_windows_batch_move_task() -> None:
    client, captured = _batch_task_client(
        httpx.Response(
            200,
            json={"meta": {"code": "200"}, "result": {"success": True, "finish": True}},
        )
    )
    service = FileBrowserService(client)
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)
    file_item = WopanItem(
        item_id="file-1", name="report.txt", kind=WopanItemKind.FILE, file_type="4"
    )

    service.move_items([folder, file_item], "folder-2")

    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == "https://panservice.mail.wo.cn/wohome/pass/file/batch/createTask"
    assert json.loads(request.content) == {
        "taskType": "MOVE",
        "sourceSpaceType": "0",
        "sourceFileIds": ["file-1"],
        "sourceDirectoryIds": ["folder-1"],
        "deviceNo": "1001000021",
        "targetSpaceType": "0",
        "targetDirectoryId": "folder-2",
        "targetFamilyId": "",
        "sourceFamilyId": "",
    }


def test_file_browser_service_move_items_maps_batch_login_expiry() -> None:
    client, _captured = _batch_task_client(
        httpx.Response(200, json={"meta": {"code": "10002404", "message": "未登录"}})
    )
    service = FileBrowserService(client)
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)

    with pytest.raises(FileBrowserLoginRequiredError, match="重新登录"):
        service.move_items([folder], "folder-2")


@pytest.mark.parametrize(
    ("result", "match"),
    [
        (
            {"success": False, "finish": True, "failMessage": "部分文件移动失败"},
            "部分文件移动失败",
        ),
        ({"success": True, "finish": False}, "批量任务处理中"),
    ],
    ids=["failed", "unfinished"],
)
def test_file_browser_service_move_items_maps_batch_failure(
    result: dict[str, object], match: str
) -> None:
    client, _captured = _batch_task_client(
        httpx.Response(200, json={"meta": {"code": "200"}, "result": result})
    )
    service = FileBrowserService(client)
    file_item = WopanItem(item_id="file-1", name="report.txt", kind=WopanItemKind.FILE)

    with pytest.raises(FileBrowserError, match=match):
        service.move_items([file_item], "folder-2")


def test_file_browser_service_move_items_maps_batch_business_error() -> None:
    client, _captured = _batch_task_client(
        httpx.Response(
            200,
            json={"meta": {"code": "5057", "message": "当前目录已被其他设备设为同步盘"}},
        )
    )
    service = FileBrowserService(client)
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)

    with pytest.raises(FileBrowserError, match="当前目录已被其他设备设为同步盘"):
        service.move_items([folder], "folder-2")


def test_file_browser_service_copy_items_uses_windows_batch_copy_task() -> None:
    client, captured = _batch_task_client(
        httpx.Response(
            200,
            json={"meta": {"code": "200"}, "result": {"success": True, "finish": True}},
        )
    )
    service = FileBrowserService(client)
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)
    file_item = WopanItem(
        item_id="file-1", name="report.txt", kind=WopanItemKind.FILE, file_type="4"
    )

    service.copy_items([folder, file_item], "folder-2")

    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == "https://panservice.mail.wo.cn/wohome/pass/file/batch/createTask"
    assert json.loads(request.content) == {
        "taskType": "COPY",
        "sourceSpaceType": "0",
        "sourceFileIds": ["file-1"],
        "sourceDirectoryIds": ["folder-1"],
        "deviceNo": "1001000021",
        "targetSpaceType": "0",
        "targetDirectoryId": "folder-2",
        "targetFamilyId": "",
        "sourceFamilyId": "",
    }


def test_file_browser_service_copy_items_maps_batch_login_expiry() -> None:
    client, _captured = _batch_task_client(
        httpx.Response(200, json={"meta": {"code": "10002404", "message": "未登录"}})
    )
    service = FileBrowserService(client)
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)

    with pytest.raises(FileBrowserLoginRequiredError, match="重新登录"):
        service.copy_items([folder], "folder-2")


@pytest.mark.parametrize(
    ("result", "match"),
    [
        (
            {"success": False, "finish": True, "failMessage": "部分文件复制失败"},
            "部分文件复制失败",
        ),
        ({"success": True, "finish": False}, "批量任务处理中"),
    ],
    ids=["failed", "unfinished"],
)
def test_file_browser_service_copy_items_maps_batch_failure(
    result: dict[str, object], match: str
) -> None:
    client, _captured = _batch_task_client(
        httpx.Response(200, json={"meta": {"code": "200"}, "result": result})
    )
    service = FileBrowserService(client)
    file_item = WopanItem(item_id="file-1", name="report.txt", kind=WopanItemKind.FILE)

    with pytest.raises(FileBrowserError, match=match):
        service.copy_items([file_item], "folder-2")


def test_file_browser_service_copy_items_maps_batch_business_error() -> None:
    client, _captured = _batch_task_client(
        httpx.Response(
            200,
            json={"meta": {"code": "5057", "message": "当前目录已被其他设备设为同步盘"}},
        )
    )
    service = FileBrowserService(client)
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)

    with pytest.raises(FileBrowserError, match="当前目录已被其他设备设为同步盘"):
        service.copy_items([folder], "folder-2")


def test_file_browser_service_moves_many_items_in_one_request() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    file_item = WopanItem(
        item_id="file-1", name="report.txt", kind=WopanItemKind.FILE, file_type="4"
    )
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)

    service.move_items([file_item, folder], "folder-2")

    assert client.moved_items == [
        ("file-1", WopanItemKind.FILE, "folder-2"),
        ("folder-1", WopanItemKind.FOLDER, "folder-2"),
    ]


def test_file_browser_service_copies_many_items_in_one_request() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    file_item = WopanItem(
        item_id="file-1", name="report.txt", kind=WopanItemKind.FILE, file_type="4"
    )
    folder = WopanItem(item_id="folder-1", name="Folder", kind=WopanItemKind.FOLDER)

    service.copy_items([file_item, folder], "folder-2")

    assert client.copied_items == [
        ("file-1", WopanItemKind.FILE, "folder-2"),
        ("folder-1", WopanItemKind.FOLDER, "folder-2"),
    ]


def test_plan_transfer_batch_splits_conflicts_noops_and_transfers() -> None:
    items = (
        WopanItem(item_id="file-1", name="a.txt", kind=WopanItemKind.FILE),
        WopanItem(item_id="folder-1", name="docs", kind=WopanItemKind.FOLDER),
        WopanItem(item_id="file-2", name="b.txt", kind=WopanItemKind.FILE),
    )
    target_items = (
        WopanItem(item_id="target-file", name="a.txt", kind=WopanItemKind.FILE),
        WopanItem(item_id="file-2", name="b.txt", kind=WopanItemKind.FILE),
    )

    plan = plan_transfer_batch(items, target_items)

    assert plan.transfer_items == (items[1],)
    assert plan.conflict_names == ("a.txt",)
    assert plan.noop_ids == frozenset({"file-2"})


def test_plan_transfer_batch_without_conflicts_transfers_everything() -> None:
    items = (
        WopanItem(item_id="file-1", name="a.txt", kind=WopanItemKind.FILE),
        WopanItem(item_id="folder-1", name="docs", kind=WopanItemKind.FOLDER),
    )

    plan = plan_transfer_batch(items, ())

    assert plan.transfer_items == items
    assert plan.conflict_names == ()
    assert plan.noop_ids == frozenset()


def test_file_browser_service_searches_files() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]

    items = service.search_files("report", page_no=2, page_size=25)

    assert client.searched_keywords == [("report", 2, 25)]
    assert [item.name for item in items] == ["report.txt"]


def test_resolve_directory_path_uses_endpoint_and_caches() -> None:
    client = FakeClient()
    # client.get_directory_path 已归一化为根 -> 目标序
    client.directory_paths["folder-2"] = [
        (ROOT_DIRECTORY_ID, "个人云"),
        ("folder-1", "Folder"),
        ("folder-2", "2"),
    ]
    service = FileBrowserService(client)  # type: ignore[arg-type]

    path = service.resolve_directory_path("folder-2")

    assert path == [
        (ROOT_DIRECTORY_ID, "个人云"),
        ("folder-1", "Folder"),
        ("folder-2", "2"),
    ]
    assert client.resolved_directory_ids == ["folder-2"]

    # 二次解析命中缓存，零网络调用
    assert service.resolve_directory_path("folder-2") == path
    assert client.resolved_directory_ids == ["folder-2"]


def test_resolve_directory_path_shortcuts_root() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]

    assert service.resolve_directory_path(ROOT_DIRECTORY_ID) == [(ROOT_DIRECTORY_ID, "个人云")]
    assert client.resolved_directory_ids == []


def test_resolve_directory_path_rejects_empty_id() -> None:
    service = FileBrowserService(FakeClient())  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="directory_id"):
        service.resolve_directory_path("")


def test_file_browser_service_uploads_file_to_parent(tmp_path: Path) -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"upload-content")

    item = service.upload_file("folder-1", local_path)

    assert client.uploaded_files == [("folder-1", local_path)]
    assert item.name == "upload.txt"
    assert item.kind is WopanItemKind.FILE
    assert item.parent_id == "folder-1"


def test_file_browser_service_forwards_upload_progress(tmp_path: Path) -> None:
    class _ProgressClient(FakeClient):
        def upload_file(self, parent_id: str, local_path: Path, **kwargs: object) -> WopanItem:
            callback = kwargs.get("progress_callback")
            assert callable(callback)
            callback(2, 8)
            return super().upload_file(parent_id, local_path, **kwargs)

    client = _ProgressClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"content")
    progress: list[tuple[int, int]] = []

    service.upload_file(
        "folder-1",
        local_path,
        progress_callback=lambda done, total: progress.append((done, total)),
    )

    assert progress == [(2, 8)]

    class _ExistingNameClient(FakeClient):
        def list_files(self, parent_id: str) -> list[WopanItem]:
            return [
                WopanItem(
                    item_id="existing-file",
                    name="upload.txt",
                    kind=WopanItemKind.FILE,
                    parent_id=parent_id,
                )
            ]

    client = _ExistingNameClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"upload-content")

    with pytest.raises(FileBrowserError, match="上传目标已存在"):
        service.upload_file("folder-1", local_path, upload_name="upload.txt")

    assert client.uploaded_files == []


def test_file_browser_service_cancels_before_cloud_preflight(tmp_path: Path) -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"data")

    with pytest.raises(FileBrowserUploadCancelledError, match="上传已取消"):
        service.upload_file(
            "folder-1", local_path, upload_name="upload.txt", cancel_requested=lambda: True
        )

    assert client.requested_parent_ids == []
    assert client.uploaded_files == []


def test_file_browser_service_cancels_after_cloud_preflight(tmp_path: Path) -> None:
    cancelled = False

    class _PreflightClient(FakeClient):
        def list_files(self, parent_id: str) -> list[WopanItem]:
            nonlocal cancelled
            items = super().list_files(parent_id)
            cancelled = True
            return items

    client = _PreflightClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"data")

    with pytest.raises(FileBrowserUploadCancelledError, match="上传已取消"):
        service.upload_file(
            "folder-1",
            local_path,
            upload_name="upload.txt",
            cancel_requested=lambda: cancelled,
        )

    assert client.requested_parent_ids == ["folder-1"]
    assert client.uploaded_files == []


def test_file_browser_service_maps_upload_cancellation(tmp_path: Path) -> None:
    client = FakeClient(WopanUploadCancelledError("protocol detail"))
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"data")

    def requested() -> bool:
        return False

    with pytest.raises(FileBrowserUploadCancelledError, match="上传已取消") as error:
        service.upload_file("0", local_path, cancel_requested=requested)

    assert isinstance(error.value.__cause__, WopanUploadCancelledError)
    assert client.upload_kwargs[0]["cancel_requested"] is requested


def test_file_browser_service_updates_transfer_settings_for_future_uploads(
    tmp_path: Path,
) -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"upload-content")

    service.update_settings(
        AppSettings(
            upload_part_size_mb=8,
            max_upload_threads=4,
            retry_max_attempts=2,
        )
    )
    service.upload_file("folder-1", local_path)

    assert client.upload_kwargs == [
        {
            "upload_part_size_mb": 8,
            "max_upload_threads": 4,
            "retry_max_attempts": 2,
            "upload_name": None,
            "quick_transfer": True,
        }
    ]


def test_file_browser_service_quick_transfer_setting_passes_through(tmp_path: Path) -> None:
    """秒传开关随设置传递：关闭后客户端收到 quick_transfer=False。"""
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    service.update_settings(AppSettings(enable_quick_transfer=False))
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"upload-content")

    service.upload_file("folder-1", local_path)

    assert client.upload_kwargs[0]["quick_transfer"] is False


def test_file_browser_service_syncs_runtime_download_settings(tmp_path: Path) -> None:
    first_started = threading.Event()
    second_started = threading.Event()
    third_started = threading.Event()
    release = threading.Event()
    started_tasks: dict[str, DownloadTaskInput] = {}

    def execute(
        task: DownloadTaskInput,
        _control: DownloadTaskControl,
        _callbacks: DownloadCallbacks,
    ) -> DownloadResult:
        started_tasks[task.local_path.name] = task
        if task.local_path.name == "first.txt":
            first_started.set()
        elif task.local_path.name == "second.txt":
            second_started.set()
        else:
            third_started.set()
        release.wait(5)
        return DownloadResult("已完成", task.task_id, task.local_path)

    old_settings = AppSettings(max_concurrent_downloads=1, max_download_threads=1)
    new_settings = AppSettings(max_concurrent_downloads=2, max_download_threads=3)
    scheduler = DownloadScheduler(max_concurrent_downloads=1, executor=execute)
    service = FileBrowserService(
        FakeClient(),
        settings=old_settings,
        download_store=DownloadTaskStore(tmp_path / "store"),
        download_scheduler=scheduler,
    )
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
    )

    try:
        service.submit_download(item, tmp_path / "first.txt")
        assert first_started.wait(1)
        service.submit_download(item, tmp_path / "second.txt")

        service.update_settings(new_settings)
        service.submit_download(item, tmp_path / "third.txt")

        assert second_started.wait(1)
        assert started_tasks["first.txt"].settings is old_settings
        assert started_tasks["second.txt"].settings is old_settings
        release.set()
        assert third_started.wait(1)
        assert started_tasks["third.txt"].settings is new_settings
    finally:
        release.set()
        service.close_downloads()


def test_file_browser_service_keeps_settings_when_scheduler_update_fails(
    tmp_path: Path,
) -> None:
    old_settings = AppSettings(max_concurrent_downloads=1)
    new_settings = AppSettings(max_concurrent_downloads=2)
    scheduler = DownloadScheduler(max_concurrent_downloads=1)
    service = FileBrowserService(
        FakeClient(),
        settings=old_settings,
        download_store=DownloadTaskStore(tmp_path / "store"),
        download_scheduler=scheduler,
    )

    scheduler.close()
    with pytest.raises(RuntimeError, match="closed"):
        service.update_settings(new_settings)

    assert service._settings is old_settings


def test_file_browser_service_returns_cloud_usage() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]

    usage = service.get_cloud_usage("13800138000")

    assert client.usage_account_ids == ["13800138000"]
    assert usage.used_bytes == 1024
    assert usage.total_bytes == 2048


def test_file_browser_service_lists_recycle_items() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]

    items = service.list_recycle_items()

    assert client.listed_recycle_bin is True
    assert [item.delete_no for item in items] == ["d-1"]
    assert items[0].keep_days == 30


def test_file_browser_service_forwards_recycle_mutations() -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]

    service.restore_recycle_items(["d-1", "d-2"])
    service.purge_recycle_items(["d-3"])
    service.empty_recycle_bin()

    assert client.restored_delete_nos == [("d-1", "d-2")]
    assert client.purged_delete_nos == [("d-3",)]
    assert client.emptied_recycle_bin is True


def test_file_browser_service_maps_recycle_login_expiry() -> None:
    client = FakeClient(WopanAuthenticationError("expired"))
    service = FileBrowserService(client)  # type: ignore[arg-type]

    with pytest.raises(FileBrowserLoginRequiredError, match="重新登录"):
        service.list_recycle_items()


def test_file_browser_service_maps_recycle_protocol_errors() -> None:
    client = FakeClient(WopanBusinessError("9999", "failed"))
    service = FileBrowserService(client)  # type: ignore[arg-type]

    with pytest.raises(FileBrowserError, match="failed"):
        service.purge_recycle_items(["d-1"])


@pytest.mark.parametrize(
    ("kind", "download_id", "match"),
    [
        (WopanItemKind.FOLDER, None, "只能下载文件"),
        (WopanItemKind.FILE, None, "下载标识"),
    ],
)
def test_file_browser_service_rejects_invalid_downloads(
    tmp_path: Path, kind: WopanItemKind, download_id: str | None, match: str
) -> None:
    service = FileBrowserService(  # type: ignore[arg-type]
        FakeClient(),
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
    )
    item = WopanItem(item_id="item-1", name="item", kind=kind, download_id=download_id)
    try:
        with pytest.raises(FileBrowserError, match=match):
            service.submit_download(item, tmp_path / "item")
    finally:
        service.close_downloads()


@pytest.mark.parametrize(
    ("local_path_name", "match"),
    [
        ("missing.txt", "本地文件不存在"),
        (".", "只能上传文件"),
    ],
)
def test_file_browser_service_rejects_invalid_uploads(
    tmp_path: Path, local_path_name: str, match: str
) -> None:
    service = FileBrowserService(FakeClient())  # type: ignore[arg-type]
    local_path = tmp_path / local_path_name

    with pytest.raises(FileBrowserError, match=match):
        service.upload_file("0", local_path)


def test_file_browser_service_removes_partial_file_on_download_failure(tmp_path: Path) -> None:
    content = b"0123456789abcdef"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        return httpx.Response(404, content=b"not found")

    store = DownloadTaskStore(tmp_path / "store")
    service = FileBrowserService(  # type: ignore[arg-type]
        FakeClient(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        settings=AppSettings(retry_max_attempts=0, enable_quick_transfer=False),
        download_store=store,
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
    )
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
    )
    local_path = tmp_path / "report.txt"
    try:
        task_id = service.submit_download(item, local_path)

        deadline = time.monotonic() + 5
        state = None
        while time.monotonic() < deadline:
            state = store.load(task_id)
            if state is not None and state.status == "失败":
                break
            time.sleep(0.01)
    finally:
        service.close_downloads()

    assert state is not None and state.status == "失败"
    assert not local_path.exists()
    assert not local_path.with_name("report.txt.part").exists()
    assert store.load(make_download_task_id("fid-1", local_path)) is not None


def test_file_browser_service_maps_login_expiry() -> None:
    service = FileBrowserService(FakeClient(WopanAuthenticationError("expired")))  # type: ignore[arg-type]

    with pytest.raises(FileBrowserLoginRequiredError, match="重新登录"):
        service.list_directory("0")


def test_file_browser_service_maps_protocol_errors() -> None:
    service = FileBrowserService(FakeClient(WopanBusinessError("9999", "failed")))  # type: ignore[arg-type]

    with pytest.raises(FileBrowserError, match="failed"):
        service.list_directory("0")


def test_file_browser_service_refreshes_expired_download_url(
    tmp_path: Path,
) -> None:
    """Regression: 下载 URL 403 过期后通过 refresh 回调重新取链接并完成下载。"""
    content = b"refreshed-content"
    info_calls: list[str] = []
    get_calls: list[str] = []

    class RefreshingClient(FakeClient):
        def get_download_info(self, item_id: str) -> DownloadInfo:
            info_calls.append(item_id)
            if len(info_calls) == 1:
                return DownloadInfo(url="https://download.example.test/expired")
            return DownloadInfo(url="https://download.example.test/fresh")

    def handler(request: httpx.Request) -> httpx.Response:
        get_calls.append(str(request.url))
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": str(len(content))})
        if str(request.url).endswith("/expired"):
            return httpx.Response(403)
        _, range_value = request.headers["Range"].split("=", 1)
        start_text, end_text = range_value.split("-", 1)
        start, end = int(start_text), int(end_text)
        return httpx.Response(
            206,
            content=content[start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
        )

    service = FileBrowserService(  # type: ignore[arg-type]
        RefreshingClient(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        settings=AppSettings(enable_quick_transfer=False),
        download_store=DownloadTaskStore(tmp_path / "store"),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
    )
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
    )
    local_path = tmp_path / "report.txt"
    events: list[object] = []
    service.set_download_event_callback(events.append)
    try:
        service.submit_download(item, local_path)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if any(getattr(event, "status", "") == "已完成" for event in events):
                break
            time.sleep(0.01)
    finally:
        service.close_downloads()
        service.close_uploads()

    assert any(getattr(event, "status", "") == "已完成" for event in events)
    assert info_calls == ["fid-1", "fid-1"]
    assert local_path.read_bytes() == content
    assert any(url.endswith("/fresh") for url in get_calls)


def test_file_browser_service_download_records_and_removal(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path / "store")
    service = FileBrowserService(FakeClient(), download_store=store)  # type: ignore[arg-type]

    assert service.download_records() == ()

    state = DownloadTaskState(task_id="t1", file_name="a.bin", save_path=tmp_path / "a.bin")
    state.status = "已暂停"
    state.supports_resume = True
    store.save(state)
    state2 = DownloadTaskState(task_id="t2", file_name="b.bin", save_path=tmp_path / "b.bin")
    state2.status = "失败"
    state2.supports_resume = True
    store.save(state2)

    records = service.download_records()
    assert [record.task_id for record in records] == ["t1", "t2"]
    assert records[0].supports_resume is True  # 已暂停 + supports_resume 标记
    assert records[1].supports_resume is True

    service.remove_download_record("t1")
    assert [record.task_id for record in service.download_records()] == ["t2"]


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://upload.example.test")
    response = httpx.Response(status, request=request)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return exc
    raise AssertionError("unreachable")


def test_file_browser_service_rejects_empty_download_path() -> None:
    service = FileBrowserService(  # type: ignore[arg-type]
        FakeClient(),
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
    )
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
    )
    try:
        with pytest.raises(FileBrowserError, match="保存路径不能为空"):
            service.submit_download(item, Path(""))
    finally:
        service.close_downloads()


def test_file_browser_service_rejects_empty_upload_parent(tmp_path: Path) -> None:
    service = FileBrowserService(FakeClient())  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"data")

    with pytest.raises(FileBrowserError, match="目标文件夹不能为空"):
        service.upload_file("", local_path)


@pytest.mark.parametrize(
    ("error", "match"),
    [
        (_http_status_error(502), "HTTP 502"),
        (httpx.ConnectError("offline"), "网络错误"),
        (OSError("permission denied"), "无法读取本地文件"),
    ],
    ids=["http-status", "network", "read-error"],
)
def test_file_browser_service_maps_upload_failures(
    tmp_path: Path, error: Exception, match: str
) -> None:
    class _FailingUploadClient(FakeClient):
        def upload_file(self, parent_id: str, local_path: Path, **_kwargs: object) -> WopanItem:
            raise error

    service = FileBrowserService(_FailingUploadClient())  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"data")

    with pytest.raises(FileBrowserError, match=match):
        service.upload_file("0", local_path)


def test_build_file_browser_service_constructs_service() -> None:
    from openwopan.app.file_browser import build_file_browser_service

    service = build_file_browser_service(
        "WoCloud-Web-Token=1234567890abcdef-token", settings=AppSettings()
    )

    assert isinstance(service, FileBrowserService)


class FolderUploadFakeClient(FakeClient):
    """Fake client with deterministic dir ids and per-directory existing names."""

    def __init__(self) -> None:
        super().__init__()
        self.existing_names: dict[str, set[str]] = {}

    def list_files(self, parent_id: str) -> list[WopanItem]:
        self.requested_parent_ids.append(parent_id)
        if self.error is not None:
            raise self.error
        return [
            WopanItem(item_id=f"{parent_id}:{name}", name=name, kind=WopanItemKind.FOLDER)
            for name in sorted(self.existing_names.get(parent_id, set()))
        ]

    def create_folder(
        self, parent_id: str, name: str, *, reuse_existing: bool = False
    ) -> WopanItem:
        self.created_folders.append((parent_id, name))
        if self.error is not None:
            raise self.error
        item_id = f"dir-{len(self.created_folders)}"
        return WopanItem(
            item_id=item_id,
            name=name,
            kind=WopanItemKind.FOLDER,
            parent_id=parent_id,
        )


def _make_local_tree(tmp_path: Path) -> Path:
    root = tmp_path / "photos"
    root.mkdir()
    (root / "相册").mkdir()
    (root / "空目录").mkdir()
    (root / "top.txt").write_bytes(b"12345")
    (root / "相册" / "春节.md").write_bytes(b"hello")
    return root


class _MergeCloudClient(FakeClient):
    """Cloud double whose listings carry folders and sized files (merge tests).

    ``create_folder(reuse_existing=True)`` emulates the server merge
    contract ``prepare_folder_upload`` now relies on: a same-name folder
    (matched by stored name, long names truncated) is reused and its id
    returned without creating anything; everything else creates a folder.
    Unverified edge kept out of the double: a same-name FILE occupying the
    name (real-server behavior unknown until UAT) falls through to create.
    """

    def __init__(self) -> None:
        super().__init__()
        self.entries: dict[str, list[WopanItem]] = {}
        self.created: list[tuple[str, str]] = []
        self.merged: list[tuple[str, str]] = []
        self.listed_dirs: list[str] = []

    def list_files(self, parent_id: str) -> list[WopanItem]:
        self.listed_dirs.append(parent_id)
        return list(self.entries.get(parent_id, []))

    def create_folder(
        self, parent_id: str, name: str, *, reuse_existing: bool = False
    ) -> WopanItem:
        if reuse_existing:
            for item in self.entries.get(parent_id, []):
                if item.kind is not WopanItemKind.FOLDER:
                    continue
                if name == item.name or server_file_name(name) == item.name:
                    self.merged.append((parent_id, name))
                    return item
        self.created.append((parent_id, name))
        item = WopanItem(
            item_id=f"new-dir-{len(self.created)}",
            name=name,
            kind=WopanItemKind.FOLDER,
            parent_id=parent_id,
        )
        self.entries.setdefault(parent_id, []).append(item)
        return item


def test_prepare_folder_upload_merge_reuses_dirs_and_skips_completed_files(
    tmp_path: Path,
) -> None:
    """合并模式：同名根/子目录复用不重建，同名同大小文件跳过，只补缺失。"""
    client, local_root = _merge_tree_fixture(tmp_path)

    service = FileBrowserService(client)  # type: ignore[arg-type]
    job = service.prepare_folder_upload("0", local_root, root_name="photos", merge=True)

    assert job.root_item_id == "cloud-photos"  # 根目录复用
    # 只新建了缺失的 season3；photos/season1/season2 都未重建
    assert client.created == [("cloud-photos", "season3")]

    planned = {(f.target_dir_id, f.name): f.size for f in job.files}
    assert ("cloud-s1", "ep2.mkv") in planned  # 缺失文件补传
    assert ("cloud-s2", "new.mkv") in planned  # 上传进复用目录
    assert any(dir_id.startswith("new-dir-") and name == "x.mkv" for (dir_id, name) in planned)
    assert all(name != "ep1.mkv" for (_dir_id, name) in planned)  # 同名同大小跳过
    # 同名不同大小 → 副本名补传
    assert any(name.startswith("ep3") and "copy" in name for (_dir_id, name) in planned)


def test_prepare_folder_upload_merge_delegates_dir_reuse_to_server(tmp_path: Path) -> None:
    """合并模式目录复用走服务端合并契约：根/子目录 id 一律来自
    create_folder(reuse_existing=True)，不再预列父目录按名字猜测。"""
    client, local_root = _merge_tree_fixture(tmp_path)
    service = FileBrowserService(client)  # type: ignore[arg-type]

    job = service.prepare_folder_upload("0", local_root, root_name="photos", merge=True)

    assert client.merged == [
        ("0", "photos"),
        ("cloud-photos", "season1"),
        ("cloud-photos", "season2"),
    ]
    assert client.created == [("cloud-photos", "season3")]  # 缺的目录仍新建
    assert job.root_item_id == "cloud-photos"
    # 父目录不列（"0"/"cloud-photos" 都不含文件）；列目录只发生在含文件
    # 的目录上，为文件级跳过/副本名服务。
    assert client.listed_dirs == ["cloud-s1", "cloud-s2", "new-dir-1"]


def test_prepare_merge_long_dir_name_merges_by_server_stored_form(tmp_path: Path) -> None:
    """合并模式下超长目录名交给服务端按存储形态合并：截断存储的云端
    目录照样复用，不需要客户端列目录比对名字。"""
    client = _MergeCloudClient()
    long_dir = "a" * 99 + ".dir"  # 103 字符，服务端存 100 字符截断名
    stored_dir = server_file_name(long_dir)
    cloud_root = WopanItem(item_id="r", name="photos", kind=WopanItemKind.FOLDER)
    cloud_sub = WopanItem(item_id="sub", name=stored_dir, kind=WopanItemKind.FOLDER, parent_id="r")
    done = WopanItem(
        item_id="f1",
        name="ep1.mkv",
        kind=WopanItemKind.FILE,
        parent_id="sub",
        size=100,
        download_id="fid-1",
    )
    client.entries["0"] = [cloud_root]
    client.entries["r"] = [cloud_sub]
    client.entries["sub"] = [done]
    local_root = tmp_path / "photos"
    (local_root / long_dir).mkdir(parents=True)
    (local_root / long_dir / "ep1.mkv").write_bytes(b"a" * 100)
    service = FileBrowserService(client)  # type: ignore[arg-type]

    job = service.prepare_folder_upload("0", local_root, root_name="photos", merge=True)

    assert client.merged == [("0", "photos"), ("r", long_dir)]  # 长名子目录复用
    assert client.created == []
    assert job.files == ()  # 同名同大小文件跳过


def test_prepare_folder_upload_without_merge_rejects_existing_root(tmp_path: Path) -> None:
    """非合并模式保持原语义：根目录同名直接报错。"""
    client = _MergeCloudClient()
    client.entries["0"] = [
        WopanItem(item_id="cloud-photos", name="photos", kind=WopanItemKind.FOLDER)
    ]
    local_root = tmp_path / "photos"
    local_root.mkdir()
    (local_root / "a.mkv").write_bytes(b"x")
    service = FileBrowserService(client)  # type: ignore[arg-type]

    with pytest.raises(FileBrowserError, match="上传目标已存在"):
        service.prepare_folder_upload("0", local_root, root_name="photos")


def _merge_tree_fixture(tmp_path: Path) -> tuple[_MergeCloudClient, Path]:
    client = _MergeCloudClient()
    cloud_root = WopanItem(item_id="cloud-photos", name="photos", kind=WopanItemKind.FOLDER)
    cloud_s1 = WopanItem(
        item_id="cloud-s1", name="season1", kind=WopanItemKind.FOLDER, parent_id="cloud-photos"
    )
    cloud_s2 = WopanItem(
        item_id="cloud-s2", name="season2", kind=WopanItemKind.FOLDER, parent_id="cloud-photos"
    )
    done_ep1 = WopanItem(
        item_id="f1",
        name="ep1.mkv",
        kind=WopanItemKind.FILE,
        parent_id="cloud-s1",
        size=100,
        download_id="fid-1",
    )
    different_ep3 = WopanItem(
        item_id="f2",
        name="ep3.mkv",
        kind=WopanItemKind.FILE,
        parent_id="cloud-s1",
        size=999,
        download_id="fid-2",
    )
    client.entries["0"] = [cloud_root]
    client.entries["cloud-photos"] = [cloud_s1, cloud_s2]
    client.entries["cloud-s1"] = [done_ep1, different_ep3]

    local_root = tmp_path / "photos"
    (local_root / "season1").mkdir(parents=True)
    (local_root / "season2").mkdir()
    (local_root / "season3").mkdir()
    (local_root / "season1" / "ep1.mkv").write_bytes(b"a" * 100)
    (local_root / "season1" / "ep2.mkv").write_bytes(b"b" * 200)
    (local_root / "season1" / "ep3.mkv").write_bytes(b"c" * 300)
    (local_root / "season2" / "new.mkv").write_bytes(b"d" * 50)
    (local_root / "season3" / "x.mkv").write_bytes(b"e" * 10)
    return client, local_root


def test_estimate_merge_uploads_matches_prepare_skip_rules(tmp_path: Path) -> None:
    """估算与 prepare(merge) 的跳过判定同源：同名同大小跳过、其余新增，
    且完全只读（不创建任何云端内容）。"""
    client, local_root = _merge_tree_fixture(tmp_path)
    service = FileBrowserService(client)  # type: ignore[arg-type]

    estimate = service.estimate_merge_uploads("0", local_root, root_name="photos")

    # ep1 同名同大小跳过；ep2 缺失、ep3 大小不同、season2/new、season3/x 新增
    assert estimate.files_to_upload == 4
    assert estimate.files_skipped == 1
    assert client.created == []  # 只读：不建目录

    # 估算数与真实 prepare 的计划一致
    job = service.prepare_folder_upload("0", local_root, root_name="photos", merge=True)
    assert len(job.files) == estimate.files_to_upload


def test_estimate_merge_uploads_root_missing_counts_everything(tmp_path: Path) -> None:
    """同名根目录不存在：整棵树全量新增。"""
    client, local_root = _merge_tree_fixture(tmp_path)
    client.entries["0"] = []  # 云端没有 photos
    service = FileBrowserService(client)  # type: ignore[arg-type]

    estimate = service.estimate_merge_uploads("0", local_root, root_name="photos")

    assert estimate.files_to_upload == 5
    assert estimate.files_skipped == 0


def _truncated_name_fixture(tmp_path: Path, cloud_size: int) -> tuple[_MergeCloudClient, Path]:
    """本地 103 字符长名文件 vs 云端 100 字符截断名存储。"""
    client = _MergeCloudClient()
    long_name = "a" * 99 + ".mkv"  # 主名 99 + ".mkv" = 103
    stored_name = server_file_name(long_name)
    cloud_root = WopanItem(item_id="cloud-photos", name="photos", kind=WopanItemKind.FOLDER)
    stored_file = WopanItem(
        item_id="f1",
        name=stored_name,
        kind=WopanItemKind.FILE,
        parent_id="cloud-photos",
        size=cloud_size,
        download_id="fid-1",
    )
    client.entries["0"] = [cloud_root]
    client.entries["cloud-photos"] = [stored_file]

    local_root = tmp_path / "photos"
    local_root.mkdir()
    (local_root / long_name).write_bytes(b"a" * 100)
    return client, local_root


def test_prepare_merge_skips_files_stored_with_truncated_names(tmp_path: Path) -> None:
    """长名文件上传后云端以截断名存储：合并模式按存储形态识别为已存在。

    UAT 2026-10-06：服务端把超过 100 字符的文件名截断（主名保留至总长
    100），此前按精确名比对会误判"缺失"而反复重传。
    """
    client, local_root = _truncated_name_fixture(tmp_path, cloud_size=100)
    service = FileBrowserService(client)  # type: ignore[arg-type]

    job = service.prepare_folder_upload("0", local_root, root_name="photos", merge=True)
    estimate = service.estimate_merge_uploads("0", local_root, root_name="photos")

    assert job.files == ()  # 截断名 + 同大小 → 已上传，跳过
    assert client.created == []  # 根目录复用，不重建
    assert estimate == MergeUploadEstimate(files_to_upload=0, files_skipped=1)


def test_prepare_merge_truncated_name_size_mismatch_plans_fitting_copy(
    tmp_path: Path,
) -> None:
    """截断名同名但大小不同 → 补传副本名，且副本名必须在服务端限制内。"""
    client, local_root = _truncated_name_fixture(tmp_path, cloud_size=999)
    service = FileBrowserService(client)  # type: ignore[arg-type]

    job = service.prepare_folder_upload("0", local_root, root_name="photos", merge=True)
    estimate = service.estimate_merge_uploads("0", local_root, root_name="photos")

    (planned,) = job.files
    assert len(planned.name) <= 100  # (copy) 标记不能落在截断点之后
    assert "(copy)" in planned.name
    assert estimate == MergeUploadEstimate(files_to_upload=1, files_skipped=0)


def test_prepare_folder_upload_long_dotted_dir_names_do_not_collide(
    tmp_path: Path,
) -> None:
    """同 96 前缀的两个长名子目录：按服务端存储形态去重，第二个用副本名。

    目录名只在含扩展名点时适用截断规则；此处用带点目录名构造碰撞。
    """
    client = _MergeCloudClient()
    local_root = tmp_path / "fresh"
    long_a = "a" * 96 + "XXX" + ".dir"  # 103 字符，存储形态与 long_a/b 相同
    long_b = "a" * 96 + "YYY" + ".dir"
    (local_root / long_a).mkdir(parents=True)
    (local_root / long_b).mkdir()
    (local_root / long_a / "f.mkv").write_bytes(b"a")
    (local_root / long_b / "g.mkv").write_bytes(b"b")
    service = FileBrowserService(client)  # type: ignore[arg-type]

    job = service.prepare_folder_upload("0", local_root)  # 非合并、不重命名

    created_names = [name for (_parent, name) in client.created]
    assert len(created_names) == 3  # 根目录 + 两个子目录
    second_dir = created_names[2]
    assert len(second_dir) <= 100  # 副本名落在服务端限制内
    assert "(copy)" in second_dir
    assert len(job.files) == 2


def test_upload_file_precheck_matches_truncated_cloud_names(tmp_path: Path) -> None:
    """单文件上传前置检查：云端已有截断名 → 启动即拒绝，不再传完 N-1 片后 500。"""
    client = _MergeCloudClient()
    long_name = "a" * 99 + ".mkv"
    stored = WopanItem(
        item_id="f1",
        name=server_file_name(long_name),
        kind=WopanItemKind.FILE,
        parent_id="0",
        size=100,
        download_id="fid-1",
    )
    client.entries["0"] = [stored]
    local = tmp_path / long_name
    local.write_bytes(b"a" * 100)
    service = FileBrowserService(client)  # type: ignore[arg-type]

    with pytest.raises(FileBrowserError, match="上传目标已存在"):
        service.upload_file("0", local, upload_name=long_name)


def test_prepare_folder_upload_stops_between_cloud_creates(tmp_path: Path) -> None:
    client = FolderUploadFakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_root = _make_local_tree(tmp_path)
    stopped = False
    create_folder = client.create_folder

    def stop_after_root(parent_id: str, name: str, *, reuse_existing: bool = False) -> WopanItem:
        nonlocal stopped
        item = create_folder(parent_id, name, reuse_existing=reuse_existing)
        stopped = True
        return item

    client.create_folder = stop_after_root  # type: ignore[method-assign]
    with pytest.raises(FileBrowserUploadCancelledError, match="上传已取消"):
        service.prepare_folder_upload(
            "0", local_root, root_name="photos", cancel_requested=lambda: stopped
        )
    assert client.created_folders == [("0", "photos")]


def test_prepare_folder_upload_stops_before_cloud_create(tmp_path: Path) -> None:
    client = FolderUploadFakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    with pytest.raises(FileBrowserUploadCancelledError, match="上传已取消"):
        service.prepare_folder_upload(
            "0", _make_local_tree(tmp_path), cancel_requested=lambda: True
        )
    assert client.created_folders == []


def test_prepare_folder_upload_creates_tree_and_plans_files(tmp_path: Path) -> None:
    client = FolderUploadFakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_root = _make_local_tree(tmp_path)

    job = service.prepare_folder_upload("0", local_root)

    assert job.root_name == "photos"
    assert job.root_item_id == "dir-1"
    assert job.total_bytes == 10
    assert client.created_folders == [
        ("0", "photos"),
        ("dir-1", "相册"),
        ("dir-1", "空目录"),
    ]
    assert [(file.name, file.target_dir_id, file.size) for file in job.files] == [
        ("top.txt", "dir-1", 5),
        ("春节.md", "dir-2", 5),
    ]
    assert all(file.local_path.is_file() for file in job.files)
    # 只列出目标目录与接收内容的云端目录，每目录至多一次
    assert client.requested_parent_ids == ["0", "dir-1", "dir-2"]


def test_prepare_folder_upload_renames_conflicting_root_folder(tmp_path: Path) -> None:
    client = FolderUploadFakeClient()
    client.existing_names["0"] = {"photos", "photos (copy)"}
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_root = _make_local_tree(tmp_path)

    job = service.prepare_folder_upload("0", local_root)

    assert job.root_name == "photos (copy) (copy)"
    assert client.created_folders[0] == ("0", "photos (copy) (copy)")


def test_prepare_folder_upload_rejects_explicit_conflict_before_create(
    tmp_path: Path,
) -> None:
    client = FolderUploadFakeClient()
    client.existing_names["0"] = {"photos (copy)"}
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_root = _make_local_tree(tmp_path)

    with pytest.raises(FileBrowserError, match="上传目标已存在"):
        service.prepare_folder_upload("0", local_root, root_name="photos (copy)")

    assert client.created_folders == []


def test_prepare_folder_upload_renames_conflicting_subfolder_and_files(
    tmp_path: Path,
) -> None:
    client = FolderUploadFakeClient()
    # 模拟云端目录内已有同名内容（如并发上传或服务端同名合并）
    client.existing_names["dir-1"] = {"相册", "top.txt"}
    client.existing_names["dir-2"] = {"春节.md"}
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_root = _make_local_tree(tmp_path)

    job = service.prepare_folder_upload("0", local_root)

    assert client.created_folders == [
        ("0", "photos"),
        ("dir-1", "相册 (copy)"),
        ("dir-1", "空目录"),
    ]
    assert [(file.name, file.target_dir_id) for file in job.files] == [
        ("top (copy).txt", "dir-1"),
        ("春节 (copy).md", "dir-2"),
    ]


def test_prepare_folder_upload_keeps_distinct_local_names_without_extra_lists(
    tmp_path: Path,
) -> None:
    client = FolderUploadFakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    root = tmp_path / "solo"
    root.mkdir()
    (root / "a.txt").write_bytes(b"a")

    job = service.prepare_folder_upload("0", root)

    # 每个接收文件的云端目录恰好列出一次
    assert client.requested_parent_ids == ["0", "dir-1"]
    assert [file.name for file in job.files] == ["a.txt"]


def test_prepare_folder_upload_dedupes_same_local_name_in_one_dir(tmp_path: Path) -> None:
    """同名冲突防御：同一目录内已占用名会推进计数，即使来自本地重名计划。"""
    client = FolderUploadFakeClient()
    client.existing_names["dir-1"] = {"a.txt", "a (copy).txt"}
    service = FileBrowserService(client)  # type: ignore[arg-type]
    root = tmp_path / "dup"
    root.mkdir()
    (root / "a.txt").write_bytes(b"a")

    job = service.prepare_folder_upload("0", root)

    assert [file.name for file in job.files] == ["a (copy) (copy).txt"]


def test_prepare_folder_upload_fails_without_partial_job_on_create_error(
    tmp_path: Path,
) -> None:
    class _FailSecondCreate(FolderUploadFakeClient):
        def create_folder(
            self, parent_id: str, name: str, *, reuse_existing: bool = False
        ) -> WopanItem:
            if self.created_folders:
                raise WopanBusinessError("0001", "denied")
            return super().create_folder(parent_id, name, reuse_existing=reuse_existing)

    client = _FailSecondCreate()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_root = _make_local_tree(tmp_path)

    with pytest.raises(FileBrowserError, match="创建目录失败"):
        service.prepare_folder_upload("0", local_root)

    # 阶段一失败不产出任何文件上传计划（部分目录可能已创建，不做回滚）
    assert client.created_folders == [("0", "photos")]


def test_prepare_folder_upload_maps_login_expiry(tmp_path: Path) -> None:
    client = FolderUploadFakeClient()
    client.error = WopanAuthenticationError("expired")
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_root = _make_local_tree(tmp_path)

    with pytest.raises(FileBrowserLoginRequiredError, match="重新登录"):
        service.prepare_folder_upload("0", local_root)


def test_prepare_folder_upload_maps_scan_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service = FileBrowserService(FolderUploadFakeClient())  # type: ignore[arg-type]

    with caplog.at_level("WARNING", logger="openwopan.app.file_browser"):
        with pytest.raises(FileBrowserError, match="扫描本地文件夹失败"):
            service.prepare_folder_upload("0", tmp_path / "missing")

    # 日志只记错误类型，不携带本地路径（用户目录/文件名不进日志）
    scan_logs = [
        record.getMessage()
        for record in caplog.records
        if "prepare_folder_upload.scan_failed" in record.getMessage()
    ]
    assert scan_logs
    assert all(str(tmp_path) not in message for message in scan_logs)


def test_prepare_folder_upload_rejects_symlink_root(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    linked_root = tmp_path / "linked-root"
    try:
        os.symlink(real_dir, linked_root)
    except (OSError, NotImplementedError):
        pytest.skip("platform cannot create symlinks")
    service = FileBrowserService(FolderUploadFakeClient())  # type: ignore[arg-type]

    with pytest.raises(FileBrowserError, match="扫描本地文件夹失败：不能上传符号链接"):
        service.prepare_folder_upload("0", linked_root)


@pytest.mark.parametrize(
    ("parent_id", "local_path_name", "match"),
    [
        ("", "root", "目标文件夹不能为空"),
        ("0", "", "上传文件夹不能为空"),
    ],
)
def test_prepare_folder_upload_rejects_invalid_arguments(
    tmp_path: Path, parent_id: str, local_path_name: str, match: str
) -> None:
    service = FileBrowserService(FolderUploadFakeClient())  # type: ignore[arg-type]
    if local_path_name:
        local_root = tmp_path / local_path_name
        local_root.mkdir(exist_ok=True)
    else:
        local_root = Path("/")

    with pytest.raises(FileBrowserError, match=match):
        service.prepare_folder_upload(parent_id, local_root)


def test_file_browser_service_submits_and_controls_task(tmp_path: Path) -> None:
    started = threading.Event()
    release = threading.Event()

    def execute(
        task: DownloadTaskInput,
        _control: DownloadTaskControl,
        _callbacks: DownloadCallbacks,
    ) -> DownloadResult:
        started.set()
        release.wait(1)
        return DownloadResult("已完成", task.task_id, task.local_path)

    scheduler = DownloadScheduler(max_concurrent_downloads=1, executor=execute)
    service = FileBrowserService(
        FakeClient(),
        download_store=DownloadTaskStore(tmp_path / "store"),
        download_scheduler=scheduler,
    )
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
    )

    try:
        first = service.submit_download(item, tmp_path / "first.txt")
        assert started.wait(1)
        second = service.submit_download(item, tmp_path / "second.txt")

        assert first != second
        assert service.pause_download(second) is True
        records = {record.task_id: record for record in service.download_records()}
        assert records[second].status == "已暂停"
        service.remove_download_record(second)
        assert second not in {record.task_id for record in service.download_records()}
        with pytest.raises(KeyError):
            service.resume_download(second)
        replacement = service.submit_download(item, tmp_path / "second.txt")
        assert replacement != second
        assert service.cancel_download(first) is True
    finally:
        release.set()
        service.close_downloads()


def test_file_browser_service_allows_duplicate_submission_for_same_path(
    tmp_path: Path,
) -> None:
    def execute(
        task: DownloadTaskInput,
        _control: DownloadTaskControl,
        _callbacks: DownloadCallbacks,
    ) -> DownloadResult:
        return DownloadResult("已完成", task.task_id, task.local_path)

    scheduler = DownloadScheduler(max_concurrent_downloads=1, executor=execute)
    service = FileBrowserService(
        FakeClient(),
        download_store=DownloadTaskStore(tmp_path / "store"),
        download_scheduler=scheduler,
    )
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
    )

    try:
        first = service.submit_download(item, tmp_path / "same.txt")
        second = service.submit_download(item, tmp_path / "same.txt")
    finally:
        service.close_downloads()

    assert first != second


def test_file_browser_service_recovers_tasks_by_persisted_download_id(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path / "store")
    state = DownloadTaskState(
        task_id="persisted-task",
        file_name="report.txt",
        save_path=tmp_path / "report.txt",
        status="已暂停",
        download_id="fid-persisted",
    )
    store.save(state)
    client = FakeClient()
    scheduler = DownloadScheduler(max_concurrent_downloads=1)
    service = FileBrowserService(
        client,
        download_store=store,
        download_scheduler=scheduler,  # type: ignore[arg-type]
    )

    try:
        records = service.recover_downloads()

        assert client.downloaded_item_ids == ["fid-persisted"]
        assert records[0].task_id == "persisted-task"
        assert records[0].status == "已暂停"
    finally:
        service.close_downloads()


@pytest.mark.parametrize(("item_sha256",), [("ab" * 32,), (None,)])
def test_submit_download_forwards_item_sha256_as_expected_sha256(
    tmp_path: Path, item_sha256: str | None
) -> None:
    """CR-09: the server-advertised whole-file hash rides into the task input."""
    captured: list[DownloadTaskInput] = []
    started = threading.Event()

    def capture(
        task: DownloadTaskInput,
        _control: DownloadTaskControl,
        _callbacks: DownloadCallbacks,
    ) -> DownloadResult:
        captured.append(task)
        started.set()
        return DownloadResult("已完成", task.task_id, task.local_path)

    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=DownloadTaskStore(tmp_path / "store"),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1, executor=capture),
    )
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
        sha256=item_sha256,
    )
    try:
        service.submit_download(item, tmp_path / "report.txt")
        assert started.wait(5)
        assert captured[0].expected_sha256 == item_sha256
    finally:
        service.close_downloads()


@pytest.mark.parametrize(("persisted_sha256",), [("cd" * 32,), (None,)])
def test_recover_downloads_forwards_persisted_expected_sha256(
    tmp_path: Path, persisted_sha256: str | None
) -> None:
    """CR-09: recovery reuses the persisted hash; legacy rows without it stay None."""
    captured: list[DownloadTaskInput] = []
    started = threading.Event()

    def capture(
        task: DownloadTaskInput,
        _control: DownloadTaskControl,
        _callbacks: DownloadCallbacks,
    ) -> DownloadResult:
        captured.append(task)
        started.set()
        return DownloadResult("已完成", task.task_id, task.local_path)

    store = DownloadTaskStore(tmp_path / "store")
    store.save(
        DownloadTaskState(
            task_id="persisted-task",
            file_name="report.txt",
            save_path=tmp_path / "report.txt",
            status="下载中",
            download_id="fid-persisted",
            expected_sha256=persisted_sha256,
        )
    )
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=store,
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1, executor=capture),
    )
    try:
        service.recover_downloads()
        assert started.wait(5)
        assert captured[0].task_id == "persisted-task"
        assert captured[0].expected_sha256 == persisted_sha256
    finally:
        service.close_downloads()


# ---------------------------------------------------------------------------
# Upload resume: persisted sessions, terminal-state semantics, recovery
# ---------------------------------------------------------------------------


class ResumeAwareUploadClient(FakeClient):
    """Fake client that replays scripted part results before failing/succeeding."""

    def __init__(self) -> None:
        super().__init__()
        self.part_results: list[tuple[int, str]] = []
        self.upload_failure: Exception | None = None

    def upload_file(
        self,
        parent_id: str,
        local_path: Path,
        **kwargs: object,
    ) -> WopanItem:
        self.uploaded_files.append((parent_id, local_path))
        self.upload_kwargs.append(kwargs)
        resume = kwargs.get("resume")
        if isinstance(resume, UploadResumeContext) and resume.on_part_result is not None:
            for part_index, fid in self.part_results:
                resume.on_part_result(part_index, fid)
        if self.upload_failure is not None:
            raise self.upload_failure
        return WopanItem(
            item_id="uploaded-file",
            name=local_path.name,
            kind=WopanItemKind.FILE,
            parent_id=parent_id,
            download_id="uploaded-fid",
            size=local_path.stat().st_size,
        )


def _resume_service(
    tmp_path: Path,
    client: ResumeAwareUploadClient | None = None,
    store: UploadTaskStore | None = None,
) -> tuple[FileBrowserService, ResumeAwareUploadClient, UploadTaskStore]:
    resolved_client = client or ResumeAwareUploadClient()
    resolved_store = store or UploadTaskStore(tmp_path / "uploads")
    service = FileBrowserService(
        resolved_client,  # type: ignore[arg-type]
        settings=AppSettings(upload_part_size_mb=5),
        upload_store=resolved_store,
    )
    return service, resolved_client, resolved_store


def _three_part_file(tmp_path: Path) -> Path:
    local_path = tmp_path / "report.bin"
    local_path.write_bytes(b"012345678901234")
    return local_path


def _state(store: UploadTaskStore, task_id: str) -> UploadTaskState | None:
    return store.load(task_id)


def test_service_upload_records_parts_and_keeps_state_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1 前半：分片确认即落盘；失败保留已完成分片。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, client, store = _resume_service(tmp_path)
    client.part_results = [(1, "fid-1"), (2, "fid-2")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    local_path = _three_part_file(tmp_path)

    with pytest.raises(FileBrowserError, match="busy"):
        service.upload_file("folder-1", local_path)

    task_id = make_upload_task_id("folder-1", local_path, None)
    state = _state(store, task_id)
    assert state is not None
    assert state.completed_indexes == [1, 2]
    assert state.fid == "fid-1"
    assert state.status == "失败"
    assert "busy" in state.error
    first_resume = client.upload_kwargs[0]["resume"]
    assert isinstance(first_resume, UploadResumeContext)
    assert first_resume.completed_indexes == frozenset()
    assert first_resume.known_fid == ""
    assert client.upload_kwargs[0]["upload_part_size_mb"] == 5


def test_service_upload_retry_reuses_session_and_skips_completed_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1 后半 + AC2：重试复用 uniqueId/batchNo，仅发剩余分片。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, client, store = _resume_service(tmp_path)
    client.part_results = [(1, "fid-1"), (2, "fid-2")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    local_path = _three_part_file(tmp_path)

    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)

    # 第二个 (3, fid-3) 模拟重复确认，覆盖去重分支
    client.part_results = [(3, "fid-3"), (3, "fid-3")]
    client.upload_failure = None
    item = service.upload_file("folder-1", local_path)

    first_resume = client.upload_kwargs[0]["resume"]
    second_resume = client.upload_kwargs[1]["resume"]
    assert isinstance(first_resume, UploadResumeContext)
    assert isinstance(second_resume, UploadResumeContext)
    assert second_resume.completed_indexes == frozenset({1, 2})
    assert second_resume.known_fid == "fid-1"
    assert second_resume.unique_id == first_resume.unique_id
    assert second_resume.batch_no == first_resume.batch_no
    assert item.item_id == "uploaded-file"
    task_id = make_upload_task_id("folder-1", local_path, None)
    assert _state(store, task_id) is None


def test_service_upload_cancel_preserves_session_when_abandon_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关闭退出的取消（cancel 回调带 preserve_session）保留会话分片；
    普通用户取消仍删除会话。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, client, store = _resume_service(tmp_path)
    client.part_results = [(1, "fid-1"), (2, "fid-2")]
    client.upload_failure = WopanUploadCancelledError("client cancelled")
    local_path = _three_part_file(tmp_path)

    def abandon_cancel() -> bool:
        return False

    abandon_cancel.preserve_session = True  # type: ignore[attr-defined]

    with pytest.raises(FileBrowserUploadCancelledError):
        service.upload_file("folder-1", local_path, cancel_requested=abandon_cancel)

    task_id = make_upload_task_id("folder-1", local_path, None)
    state = _state(store, task_id)
    assert state is not None
    assert state.completed_indexes == [1, 2]
    # 关闭退出 ≠ 取消：会话归一为「已暂停（中断）」而非删除，重启后
    # was_active=False，由用户手动继续而非自动续传。
    assert state.status == "已暂停"
    assert "应用中断" in state.error and "2/3" in state.error

    with pytest.raises(FileBrowserUploadCancelledError):
        service.upload_file("folder-1", local_path, cancel_requested=lambda: False)

    assert _state(store, task_id) is None


def test_service_upload_restarts_fresh_when_session_rejected_with_5xx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """服务端拒绝续传会话（5xx 且零新分片）：丢弃旧会话整文件重传一次。

    UAT 2026-10-06：130/131 分片的会话续传最后一片时服务端持续回
    HTTP 500，原路径反复用同一会话重试永远失败。
    """
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)

    class _RejectResumeClient(ResumeAwareUploadClient):
        def __init__(self) -> None:
            super().__init__()
            self.reject_resumes = False
            self._request = httpx.Request("POST", "https://upload.example/openapi/client/upload2C")
            self._response = httpx.Response(500, request=self._request)

        def upload_file(self, parent_id: str, local_path: Path, **kwargs: object) -> WopanItem:
            resume = kwargs.get("resume")
            if (
                self.reject_resumes
                and isinstance(resume, UploadResumeContext)
                and resume.completed_indexes
            ):
                self.uploaded_files.append((parent_id, local_path))
                self.upload_kwargs.append(kwargs)
                raise httpx.HTTPStatusError(
                    "Server Error", request=self._request, response=self._response
                )
            return super().upload_file(parent_id, local_path, **kwargs)

    client = _RejectResumeClient()
    service, client, store = _resume_service(tmp_path, client=client)
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    local_path = _three_part_file(tmp_path)

    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)

    client.upload_failure = None
    client.reject_resumes = True
    client.part_results = []  # 本次尝试零新分片确认
    item = service.upload_file("folder-1", local_path)

    assert item.item_id == "uploaded-file"
    assert len(client.upload_kwargs) == 3
    second_resume = client.upload_kwargs[1]["resume"]
    third_resume = client.upload_kwargs[2]["resume"]
    assert isinstance(second_resume, UploadResumeContext)
    assert isinstance(third_resume, UploadResumeContext)
    assert second_resume.completed_indexes == frozenset({1})
    assert third_resume.completed_indexes == frozenset()
    assert third_resume.unique_id != second_resume.unique_id
    task_id = make_upload_task_id("folder-1", local_path, None)
    assert _state(store, task_id) is None


def test_restart_rejected_session_keeps_parts_when_stat_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """会话重传启动前文件消失：报可读错误且旧会话分片保留（不被删除）。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)

    class _RejectAndVanishClient(ResumeAwareUploadClient):
        def __init__(self) -> None:
            super().__init__()
            self.reject = False
            self._request = httpx.Request("POST", "https://upload.example/x")
            self._response = httpx.Response(500, request=self._request)

        def upload_file(self, parent_id: str, local_path: Path, **kwargs: object) -> WopanItem:
            resume = kwargs.get("resume")
            if self.reject and isinstance(resume, UploadResumeContext) and resume.completed_indexes:
                local_path.unlink()
                raise httpx.HTTPStatusError(
                    "Server Error", request=self._request, response=self._response
                )
            return super().upload_file(parent_id, local_path, **kwargs)

    client = _RejectAndVanishClient()
    service, client, store = _resume_service(tmp_path, client=client)
    local_path = tmp_path / "report.bin"
    local_path.write_bytes(b"012345678901234")
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)

    client.upload_failure = None
    client.reject = True
    client.part_results = []
    with pytest.raises(FileBrowserError, match="无法读取本地文件"):
        service.upload_file("folder-1", local_path)

    state = store.load(make_upload_task_id("folder-1", local_path, None))
    assert state is not None
    assert state.completed_indexes == [1]  # 旧会话断点未丢


def test_service_upload_keeps_session_when_new_parts_confirmed_before_5xx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5xx 前已确认新分片：保留会话走正常失败-续传，不整文件重传。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, client, store = _resume_service(tmp_path)
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    local_path = _three_part_file(tmp_path)

    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)

    request = httpx.Request("POST", "https://upload.example/openapi/client/upload2C")
    response = httpx.Response(503, request=request)
    client.upload_failure = httpx.HTTPStatusError(
        "Service Unavailable", request=request, response=response
    )
    client.part_results = [(2, "fid-2")]  # 本次尝试确认了新分片
    with pytest.raises(FileBrowserError, match="503"):
        service.upload_file("folder-1", local_path)

    assert len(client.upload_kwargs) == 2  # 没有第三次整文件重传
    task_id = make_upload_task_id("folder-1", local_path, None)
    state = _state(store, task_id)
    assert state is not None
    assert state.completed_indexes == [1, 2]
    assert state.status == "失败"


def test_service_upload_discards_state_on_file_size_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3 size 变化：旧进度清除，全新 uniqueId。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, client, _store = _resume_service(tmp_path)
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    local_path = _three_part_file(tmp_path)

    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)
    first_resume = client.upload_kwargs[0]["resume"]

    local_path.write_bytes(b"012345678901234-changed")
    client.upload_failure = None
    service.upload_file("folder-1", local_path)

    second_resume = client.upload_kwargs[1]["resume"]
    assert second_resume.completed_indexes == frozenset()
    assert second_resume.unique_id != first_resume.unique_id


def test_upload_session_keys_unique_in_same_millisecond(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-14：冻结时间下连续新建上传会话得到不同 unique_id/batch_no。"""
    fake_time = types.SimpleNamespace(
        time=lambda: 1700000000.123,
        strftime=lambda _format: "20260101010101",
        monotonic=time.monotonic,
        sleep=time.sleep,
    )
    monkeypatch.setattr("openwopan.app.file_browser.time", fake_time)
    service, client, _store = _resume_service(tmp_path)
    local_path = _three_part_file(tmp_path)

    service.upload_file("folder-1", local_path)
    service.upload_file("folder-1", local_path)

    first_resume = client.upload_kwargs[0]["resume"]
    second_resume = client.upload_kwargs[1]["resume"]
    assert isinstance(first_resume, UploadResumeContext)
    assert isinstance(second_resume, UploadResumeContext)
    assert first_resume.unique_id != second_resume.unique_id
    assert first_resume.batch_no != second_resume.batch_no
    for resume in (first_resume, second_resume):
        assert re.fullmatch(r"\d{13}", resume.unique_id)
        assert re.fullmatch(r"\d{14}", resume.batch_no)


def test_service_upload_discards_state_on_mtime_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3 mtime 变化：旧进度清除，全新 uniqueId。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    # unique_id 生成不依赖时间；冻结时钟下仍能证明 mtime 变化产生新会话。
    clock_value = 1000.0

    def fake_time() -> float:
        nonlocal clock_value
        clock_value += 0.002
        return clock_value

    fake_time_module = types.SimpleNamespace(
        time=fake_time,
        strftime=time.strftime,
    )
    monkeypatch.setattr("openwopan.app.file_browser.time", fake_time_module)
    service, client, _store = _resume_service(tmp_path)
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    local_path = _three_part_file(tmp_path)

    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)
    first_resume = client.upload_kwargs[0]["resume"]

    stat = local_path.stat()
    os.utime(local_path, (stat.st_atime, stat.st_mtime + 30))
    client.upload_failure = None
    service.upload_file("folder-1", local_path)

    second_resume = client.upload_kwargs[1]["resume"]
    assert second_resume.completed_indexes == frozenset()
    assert second_resume.unique_id != first_resume.unique_id


def test_service_upload_discards_state_when_part_plan_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC6 分片计划变化：丢弃旧进度，全新会话。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, client, _store = _resume_service(tmp_path)
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    local_path = _three_part_file(tmp_path)

    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)
    first_resume = client.upload_kwargs[0]["resume"]

    service.update_settings(AppSettings(upload_part_size_mb=10))
    client.upload_failure = None
    service.upload_file("folder-1", local_path)

    second_resume = client.upload_kwargs[1]["resume"]
    assert second_resume.completed_indexes == frozenset()
    assert second_resume.unique_id != first_resume.unique_id


def test_service_upload_discards_state_older_than_max_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC6 超 24h：丢弃旧进度，全新会话。"""
    import json as _json

    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, client, store = _resume_service(tmp_path)
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    local_path = _three_part_file(tmp_path)

    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)
    first_resume = client.upload_kwargs[0]["resume"]

    task_id = make_upload_task_id("folder-1", local_path, None)
    path = store.task_path(task_id)
    data = _json.loads(path.read_text(encoding="utf-8"))
    data["updated_at"] = time.time() - 25 * 3600
    path.write_text(_json.dumps(data), encoding="utf-8")

    client.upload_failure = None
    service.upload_file("folder-1", local_path)

    second_resume = client.upload_kwargs[1]["resume"]
    assert second_resume.completed_indexes == frozenset()
    assert second_resume.unique_id != first_resume.unique_id


def test_service_upload_short_circuits_when_all_parts_and_fid_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC4 前半：全部分片已完成且有 fid，零网络直接返回。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, client, store = _resume_service(tmp_path)
    local_path = tmp_path / "report.txt"
    local_path.write_bytes(b"012345678901234")
    task_id = make_upload_task_id("folder-1", local_path, None)
    state = UploadTaskState(
        task_id=task_id,
        file_name="report.txt",
        local_path=local_path,
        parent_id="folder-1",
        upload_name=None,
        file_size=15,
        file_mtime=local_path.stat().st_mtime,
        part_size=5,
        total_parts=3,
        unique_id="1690000000000",
        batch_no="20260101010101",
        fid="fid-full",
        completed_indexes=[1, 2, 3],
    )
    store.save(state)

    item = service.upload_file("folder-1", local_path)

    assert client.uploaded_files == []
    assert item.item_id == "fid-full"
    assert item.name == "report.txt"
    assert item.file_type == "4"
    assert _state(store, task_id) is None


def test_service_upload_deletes_state_on_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5 取消：持久化状态删除后原样抛出。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, client, store = _resume_service(tmp_path)
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanUploadCancelledError("cancelled")
    local_path = _three_part_file(tmp_path)

    with pytest.raises(FileBrowserUploadCancelledError, match="上传已取消"):
        service.upload_file("folder-1", local_path)

    task_id = make_upload_task_id("folder-1", local_path, None)
    assert _state(store, task_id) is None


def test_service_recovers_interrupted_uploads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC7：中断任务归一为可重试行；已完成/缺文件残留清理。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    service, _client, store = _resume_service(tmp_path)
    existing = tmp_path / "kept.bin"
    existing.write_bytes(b"data")
    resumable = UploadTaskState(
        task_id="kept-task",
        file_name="kept.bin",
        local_path=existing,
        parent_id="folder-1",
        upload_name=None,
        file_size=4,
        file_mtime=1.0,
        part_size=5,
        total_parts=3,
        unique_id="u1",
        batch_no="b1",
        completed_indexes=[1],
    )
    store.save(resumable)
    finished = UploadTaskState(
        task_id="finished-task",
        file_name="done.bin",
        local_path=tmp_path / "done.bin",
        parent_id="folder-1",
        upload_name=None,
        file_size=1,
        file_mtime=1.0,
        part_size=5,
        total_parts=1,
        unique_id="u2",
        batch_no="b2",
        status="已完成",
    )
    store.save(finished)
    missing = UploadTaskState(
        task_id="missing-task",
        file_name="gone.bin",
        local_path=tmp_path / "gone.bin",
        parent_id="folder-1",
        upload_name=None,
        file_size=1,
        file_mtime=1.0,
        part_size=5,
        total_parts=1,
        unique_id="u3",
        batch_no="b3",
    )
    store.save(missing)

    records = service.recover_uploads()

    assert [record.task_id for record in records] == ["kept-task"]
    record = records[0]
    assert record.status == "已暂停"
    assert record.resumable is True
    assert record.completed_parts == 1
    assert record.total_parts == 3
    assert "应用中断" in record.error
    assert "已暂停" in record.error
    assert "1/3" in record.error
    assert _state(store, "kept-task") is not None
    assert _state(store, "kept-task").status == "已暂停"  # type: ignore[union-attr]
    assert _state(store, "finished-task") is None
    assert _state(store, "missing-task") is None


def test_recover_uploads_skips_session_deleted_mid_recovery(tmp_path: Path) -> None:
    """恢复循环中会话被并发删除（保留期清理竞态）时不炸、不产记录。"""
    store = UploadTaskStore(root_path=tmp_path)
    local_path = tmp_path / "kept.bin"
    local_path.write_bytes(b"data")
    store.save(
        UploadTaskState(
            task_id="kept-task",
            file_name="kept.bin",
            local_path=local_path,
            parent_id="folder-1",
            upload_name=None,
            file_size=3,
            file_mtime=1.0,
            part_size=5,
            total_parts=1,
            unique_id="u1",
            batch_no="b1",
        )
    )
    service = FileBrowserService(FakeClient(), upload_store=store)  # type: ignore[arg-type]

    original_update = store.update

    def update_then_delete(task_id: str, change: object) -> object:
        # 模拟清理线程在 load_all 之后、update 之前删除了会话
        store.delete(task_id)
        return original_update(task_id, change)  # type: ignore[arg-type,return-value]

    store.update = update_then_delete  # type: ignore[method-assign]

    assert service.recover_uploads() == ()


def test_service_recovers_nothing_without_store() -> None:
    service = FileBrowserService(FakeClient())  # type: ignore[arg-type]

    assert service.recover_uploads() == ()


def test_service_upload_without_store_keeps_legacy_behavior(tmp_path: Path) -> None:
    """不注入 store 时：kwargs 无 resume，行为与旧版完全一致。"""
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"data")

    service.upload_file("folder-1", local_path)

    assert "resume" not in client.upload_kwargs[0]
    assert service.recover_uploads() == ()


class VolatileStore(UploadTaskStore):
    """Store whose update always loses the race against a concurrent delete."""

    def update(self, task_id: str, change):  # type: ignore[no-untyped-def]
        raise KeyError(f"unknown upload task: {task_id}")


@pytest.mark.parametrize(
    ("failure", "match"),
    [
        (None, None),
        (WopanBusinessError("9999", "busy"), "busy"),
    ],
    ids=["success", "failure"],
)
def test_service_upload_tolerates_state_deleted_during_callback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception | None,
    match: str | None,
) -> None:
    """分片回调与终态写入撞上并发删除：吞掉 KeyError，不改变对外结果。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    client = ResumeAwareUploadClient()
    client.part_results = [(1, "fid-1")]
    client.upload_failure = failure
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(upload_part_size_mb=5),
        upload_store=VolatileStore(tmp_path / "uploads"),
    )
    local_path = _three_part_file(tmp_path)

    if match is None:
        item = service.upload_file("folder-1", local_path)
        assert item.item_id == "uploaded-file"
    else:
        with pytest.raises(FileBrowserError, match=match):
            service.upload_file("folder-1", local_path)


def test_service_upload_rejects_empty_upload_name(tmp_path: Path) -> None:
    service, client, _store = _resume_service(tmp_path)
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"data")

    with pytest.raises(FileBrowserError, match="上传文件名称不能为空"):
        service.upload_file("folder-1", local_path, upload_name="")

    assert client.uploaded_files == []


def test_service_upload_maps_stat_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, _client, _store = _resume_service(tmp_path)
    local_path = tmp_path / "upload.txt"
    local_path.write_bytes(b"data")
    real_stat = Path.stat
    calls = {"count": 0}

    def counted_stat(self: Path, *args: object, **kwargs: object) -> object:
        calls["count"] += 1
        if calls["count"] >= 3:
            raise OSError("stat denied")
        return real_stat(self)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", counted_stat)

    with pytest.raises(FileBrowserError, match="无法读取本地文件"):
        service.upload_file("folder-1", local_path)


def test_service_recovered_record_carries_upload_name_for_retry_key(
    tmp_path: Path,
) -> None:
    """恢复记录显式携带 upload_name，retry 派生的持久化键与原会话一致。"""
    service, _client, store = _resume_service(tmp_path)
    named_path = tmp_path / "kept.bin"
    named_path.write_bytes(b"data")
    named_task_id = make_upload_task_id("folder-1", named_path, "renamed.bin")
    store.save(
        UploadTaskState(
            task_id=named_task_id,
            file_name="renamed.bin",
            local_path=named_path,
            parent_id="folder-1",
            upload_name="renamed.bin",
            file_size=4,
            file_mtime=1.0,
            part_size=5,
            total_parts=3,
            unique_id="u9",
            batch_no="b9",
            completed_indexes=[1],
        )
    )
    anonymous_path = tmp_path / "plain.bin"
    anonymous_path.write_bytes(b"data")
    anonymous_task_id = make_upload_task_id("folder-1", anonymous_path, None)
    store.save(
        UploadTaskState(
            task_id=anonymous_task_id,
            file_name="plain.bin",
            local_path=anonymous_path,
            parent_id="folder-1",
            upload_name=None,
            file_size=4,
            file_mtime=1.0,
            part_size=5,
            total_parts=3,
            unique_id="u8",
            batch_no="b8",
            completed_indexes=[1],
        )
    )

    records = service.recover_uploads()

    by_id = {record.task_id: record for record in records}
    assert by_id[named_task_id].upload_name == "renamed.bin"
    assert by_id[anonymous_task_id].upload_name is None
    # retry 以记录中的 upload_name 显式重传时，派生键命中原会话状态
    assert (
        make_upload_task_id(
            by_id[named_task_id].target_parent_id,
            by_id[named_task_id].local_path,
            by_id[named_task_id].upload_name,
        )
        == named_task_id
    )
    assert (
        make_upload_task_id(
            by_id[anonymous_task_id].target_parent_id,
            by_id[anonymous_task_id].local_path,
            by_id[anonymous_task_id].upload_name,
        )
        == anonymous_task_id
    )


def test_discard_upload_sessions_deletes_states(tmp_path: Path) -> None:
    """B6 R6：按 task_id 丢弃持久化会话；无 store 时为 no-op。"""
    store = UploadTaskStore(root_path=tmp_path)
    local_path = tmp_path / "a.bin"
    local_path.write_bytes(b"data")
    for task_id in ("task-a", "task-b"):
        store.save(
            UploadTaskState(
                task_id=task_id,
                file_name=f"{task_id}.bin",
                local_path=local_path,
                parent_id="folder-1",
                upload_name=None,
                file_size=1,
                file_mtime=1.0,
                part_size=5,
                total_parts=1,
                unique_id=f"u-{task_id}",
                batch_no="b1",
            )
        )
    service = FileBrowserService(FakeClient(), upload_store=store)  # type: ignore[arg-type]

    service.discard_upload_sessions(["task-a", "", "task-b"])

    assert _state(store, "task-a") is None
    assert _state(store, "task-b") is None


def test_discard_upload_sessions_without_store_is_noop() -> None:
    service = FileBrowserService(FakeClient())  # type: ignore[arg-type]

    service.discard_upload_sessions(["task-a"])

    assert service.recover_uploads() == ()


# ---------------------------------------------------------------------------
# Coverage for T04 upload-engine adapters and recoverable pre-existing guards
# ---------------------------------------------------------------------------


def test_upload_engine_adapter_callback_and_unknown_paths(tmp_path: Path) -> None:
    """T04 API: callback setters, unknown-id pause/resume/cancel/remove/discard."""
    service = _resume_service(tmp_path)[0]
    try:
        received: list[object] = []
        service.set_upload_event_callback(received.append)
        service.set_download_event_callback(None)
        local_path = tmp_path / "adapter.bin"
        local_path.write_bytes(b"data")
        task_id = service.submit_upload("folder-1", local_path, "adapter.bin")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if any(
                record.task_id == task_id and record.status == "已完成"
                for record in service.upload_records()
            ):
                break
            time.sleep(0.01)
        assert any(getattr(event, "status", "") == "已完成" for event in received)
        assert service.pause_upload("missing") is False
        assert service.resume_upload("missing") is False
        assert service.cancel_upload("missing") is False
        assert service.discard_upload_task("missing") is False
        assert service.remove_upload_task("missing") is True
    finally:
        service.close_downloads()
        service.close_uploads()


def test_cancel_upload_deletes_persisted_session_without_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cancel(cleanup) on a paused restored row drops its session even if idle."""
    store = UploadTaskStore(tmp_path / "uploads")
    local_path = tmp_path / "paused.bin"
    local_path.write_bytes(b"data")
    store.save(
        UploadTaskState(
            task_id="paused-task",
            file_name="paused.bin",
            local_path=local_path,
            parent_id="folder-1",
            upload_name=None,
            file_size=4,
            file_mtime=local_path.stat().st_mtime,
            part_size=5 * 1024 * 1024,
            total_parts=1,
            unique_id="u1",
            batch_no="b1",
            status="已暂停",
        )
    )
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        upload_store=store,
    )
    try:
        assert service.recover_uploads() != ()
        assert service.cancel_upload("paused-task", cleanup=True) is True
        assert store.load("paused-task") is None
    finally:
        service.close_downloads()
        service.close_uploads()


def test_recover_downloads_marks_missing_id_and_failed_lookup(tmp_path: Path) -> None:
    """Pre-existing download recovery guards stay covered after the refactor."""
    store = DownloadTaskStore(tmp_path / "downloads")
    store.save(
        DownloadTaskState(
            task_id="no-id",
            file_name="no-id.bin",
            save_path=tmp_path / "no-id.bin",
            status="已暂停",
            download_id=None,
        )
    )
    store.save(
        DownloadTaskState(
            task_id="bad-lookup",
            file_name="bad.bin",
            save_path=tmp_path / "bad.bin",
            status="已暂停",
            download_id="missing-fid",
        )
    )

    class _LookupFails(FakeClient):
        def get_download_info(self, item_id: str) -> DownloadInfo:
            raise WopanBusinessError("9999", "gone")

    service = FileBrowserService(
        _LookupFails(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=store,
    )
    try:
        records = service.recover_downloads()
        by_id = {record.task_id: record for record in records}
        assert by_id["no-id"].status == "失败"
        assert by_id["no-id"].error == "文件缺少下载标识，请刷新后重试"
        assert by_id["bad-lookup"].status == "失败"
        assert "[9999] gone" in by_id["bad-lookup"].error
    finally:
        service.close_downloads()


def test_copy_item_delegates_to_batch(tmp_path: Path) -> None:
    client = FakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    item = WopanItem(item_id="file-1", name="a.txt", kind=WopanItemKind.FILE)

    service.copy_item(item, "folder-2")

    assert client.copied_items == [("file-1", WopanItemKind.FILE, "folder-2")]


def test_restart_rejected_session_cancel_and_failure_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restart-session retry handles cancel (preserve/delete) and failure."""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)

    class _RejectThenCancelClient(ResumeAwareUploadClient):
        def __init__(self) -> None:
            super().__init__()
            self.reject = False
            self.cancel_second = False
            self.fail_second = False
            self._request = httpx.Request("POST", "https://upload.example/x")
            self._response = httpx.Response(500, request=self._request)

        def upload_file(self, parent_id: str, local_path: Path, **kwargs: object) -> WopanItem:
            resume = kwargs.get("resume")
            if self.reject and isinstance(resume, UploadResumeContext) and resume.completed_indexes:
                self.reject = False
                self.upload_kwargs.append(kwargs)
                raise httpx.HTTPStatusError(
                    "Server Error", request=self._request, response=self._response
                )
            if self.cancel_second:
                raise WopanUploadCancelledError("cancelled")
            if self.fail_second:
                raise WopanBusinessError("9999", "still broken")
            return super().upload_file(parent_id, local_path, **kwargs)

    client = _RejectThenCancelClient()
    service, client, store = _resume_service(tmp_path, client=client)
    local_path = tmp_path / "report.bin"
    local_path.write_bytes(b"012345678901234")
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)

    task_id = make_upload_task_id("folder-1", local_path, None)

    def abandon_cancel() -> bool:
        return False

    abandon_cancel.preserve_session = True  # type: ignore[attr-defined]
    client.upload_failure = None
    client.reject = True
    client.cancel_second = True
    with pytest.raises(FileBrowserUploadCancelledError):
        service.upload_file("folder-1", local_path, cancel_requested=abandon_cancel)
    state = _state(store, task_id)
    assert state is not None and state.status == "已暂停"

    client.cancel_second = False
    client.reject = True
    client.fail_second = True
    with pytest.raises(FileBrowserError, match="still broken"):
        service.upload_file("folder-1", local_path, cancel_requested=lambda: False)
    state = _state(store, task_id)
    assert state is not None and state.status == "失败"


def test_cancel_preserve_session_keyerror_is_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrently deleted session leaves nothing to preserve."""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    client = ResumeAwareUploadClient()
    client.upload_failure = WopanUploadCancelledError("cancelled")
    store = VolatileStore(tmp_path / "uploads")
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(upload_part_size_mb=5),
        upload_store=store,
    )
    local_path = _three_part_file(tmp_path)

    def abandon_cancel() -> bool:
        return False

    abandon_cancel.preserve_session = True  # type: ignore[attr-defined]
    with pytest.raises(FileBrowserUploadCancelledError):
        service.upload_file("folder-1", local_path, cancel_requested=abandon_cancel)


def test_prepare_folder_upload_cancelled_inside_tree_walk(
    tmp_path: Path,
) -> None:
    """Each cancel checkpoint inside the walk aborts before the next create."""
    local_root = _make_local_tree(tmp_path)

    # (a) cancel after the root listing, before the first subfolder create.
    client = FolderUploadFakeClient()
    calls = {"count": 0}

    def cancel_after_first_check() -> bool:
        calls["count"] += 1
        return calls["count"] >= 3

    with pytest.raises(FileBrowserUploadCancelledError):
        FileBrowserService(client).prepare_folder_upload(  # type: ignore[arg-type]
            "0", local_root, cancel_requested=cancel_after_first_check
        )

    # (b) cancel between subfolder create and file upload checkpoints: stop
    # after every folder was created but before any file is planned.
    client_b = FolderUploadFakeClient()
    created = {"count": 0}
    original_create = client_b.create_folder

    def counting_create(
        parent_id: str, name: str, *, reuse_existing: bool = False
    ) -> WopanItem:
        created["count"] += 1
        return original_create(parent_id, name, reuse_existing=reuse_existing)

    client_b.create_folder = counting_create  # type: ignore[method-assign]
    checks = {"count": 0}

    def cancel_after_all_folders() -> bool:
        checks["count"] += 1
        return created["count"] >= 3 and checks["count"] >= 8

    with pytest.raises(FileBrowserUploadCancelledError):
        FileBrowserService(client_b).prepare_folder_upload(  # type: ignore[arg-type]
            "0", local_root, cancel_requested=cancel_after_all_folders
        )
    assert created["count"] == 3


def test_prepare_folder_upload_rejects_conflicting_subfolder_and_file_with_explicit_root(
    tmp_path: Path,
) -> None:
    """Explicit root_name turns name collisions in the tree into hard errors."""
    client = FolderUploadFakeClient()
    client.existing_names["dir-1"] = {"相册"}
    service = FileBrowserService(client)  # type: ignore[arg-type]
    local_root = _make_local_tree(tmp_path)

    with pytest.raises(FileBrowserError, match="上传目标已存在"):
        service.prepare_folder_upload("0", local_root, root_name="photos")
    assert client.created_folders == [("0", "photos")]

    client_file = FolderUploadFakeClient()
    client_file.existing_names["dir-1"] = {"top.txt"}
    client_file.existing_names["dir-2"] = set()
    with pytest.raises(FileBrowserError, match="上传目标已存在"):
        FileBrowserService(client_file).prepare_folder_upload(  # type: ignore[arg-type]
            "0", local_root, root_name="photos"
        )


def test_prepare_folder_upload_rejects_blank_root_name(tmp_path: Path) -> None:
    """An explicitly empty root name is rejected before any cloud create."""
    client = FolderUploadFakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]

    with pytest.raises(FileBrowserError, match="上传文件夹名称不能为空"):
        service.prepare_folder_upload("0", _make_local_tree(tmp_path), root_name="")
    assert client.created_folders == []


def test_recover_uploads_skips_unknown_task_after_concurrent_delete(
    tmp_path: Path,
) -> None:
    """Recovery tolerates a session deleted between load_all and update."""
    store = UploadTaskStore(root_path=tmp_path / "uploads")
    local_path = tmp_path / "kept.bin"
    local_path.write_bytes(b"data")
    store.save(
        UploadTaskState(
            task_id="racing-task",
            file_name="kept.bin",
            local_path=local_path,
            parent_id="folder-1",
            upload_name=None,
            file_size=4,
            file_mtime=local_path.stat().st_mtime,
            part_size=5 * 1024 * 1024,
            total_parts=1,
            unique_id="u1",
            batch_no="b1",
            status="进行中",
        )
    )
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        upload_store=store,
    )
    original_update = store.update

    def update_then_delete(task_id: str, change: object) -> object:
        store.delete(task_id)
        return original_update(task_id, change)  # type: ignore[arg-type,return-value]

    store.update = update_then_delete  # type: ignore[method-assign]
    try:
        assert service.recover_uploads() == ()
    finally:
        service.close_downloads()
        service.close_uploads()


def test_submit_download_duplicate_id_falls_back_to_unique(tmp_path: Path) -> None:
    """A persisted record with the derived id makes submit pick a new id."""
    from openwopan.tasks.scheduler import DownloadScheduler

    client = FakeClient()
    store = DownloadTaskStore(tmp_path / "downloads")
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
    )
    target = tmp_path / "report.txt"
    derived = make_download_task_id("fid-1", target)
    store.save(
        DownloadTaskState(
            task_id=derived,
            file_name="report.txt",
            save_path=target,
            status="已暂停",
            download_id="fid-1",
        )
    )
    scheduler = DownloadScheduler(max_concurrent_downloads=1)
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=store,
        download_scheduler=scheduler,
    )
    try:
        task_id = service.submit_download(item, target)
        assert task_id != derived
        assert task_id.startswith(derived)
    finally:
        service.close_downloads()


def test_submit_download_rejects_when_scheduler_already_has_task(tmp_path: Path) -> None:
    """Both submit attempts colliding raises the UI-facing duplicate error."""
    from openwopan.tasks.scheduler import DownloadScheduler

    client = FakeClient()
    scheduler = DownloadScheduler(max_concurrent_downloads=1)

    def always_duplicate(*_args: object, **_kwargs: object) -> str:
        raise ValueError("duplicate")

    scheduler.submit = always_duplicate  # type: ignore[method-assign]
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=scheduler,
    )
    item = WopanItem(
        item_id="file-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
    )
    try:
        with pytest.raises(FileBrowserError, match="下载任务已存在"):
            service.submit_download(item, tmp_path / "report.txt")
    finally:
        service.close_downloads()


def test_remove_executing_upload_waits_successfully_within_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait-success arc: worker observes cancel and exits in time."""
    from openwopan.tasks.upload_engine import UploadEngine

    def cooperative(spec: object, control: object, progress: object) -> WopanItem:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if control.stop_result() is not None:  # type: ignore[attr-defined]
                raise RuntimeError("stopped")
            time.sleep(0.005)
        return WopanItem(item_id="x", name="x", kind=WopanItemKind.FILE)

    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        upload_engine=UploadEngine(execute=cooperative, max_concurrent_uploads=1),
    )
    local_path = tmp_path / "coop.bin"
    local_path.write_bytes(b"x")
    try:
        task_id = service.submit_upload("0", local_path, "coop.bin")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if any(r.task_id == task_id and r.status == "上传中" for r in service.upload_records()):
                break
            time.sleep(0.01)
        assert service.remove_upload_task(task_id, timeout=2.0) is True
    finally:
        service.close_uploads()


def test_cancel_terminal_upload_still_clears_session(tmp_path: Path) -> None:
    """cancel(cleanup) on a terminal task is a no-op that still drops the session."""
    from openwopan.tasks.upload_engine import UploadEngine

    store = UploadTaskStore(tmp_path / "uploads")
    local_path = tmp_path / "done.bin"
    local_path.write_bytes(b"data")
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        upload_store=store,
        upload_engine=UploadEngine(
            execute=lambda spec, control, progress: WopanItem(
                item_id="x", name="done.bin", kind=WopanItemKind.FILE
            ),
            max_concurrent_uploads=1,
        ),
    )
    try:
        task_id = service.submit_upload("0", local_path, "done.bin")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if any(r.task_id == task_id and r.status == "已完成" for r in service.upload_records()):
                break
            time.sleep(0.01)
        # The session id is derived from the target; a stale copy must go too.
        derived = make_upload_task_id("0", local_path, "done.bin")
        store.save(
            UploadTaskState(
                task_id=derived,
                file_name="done.bin",
                local_path=local_path,
                parent_id="0",
                upload_name="done.bin",
                file_size=4,
                file_mtime=local_path.stat().st_mtime,
                part_size=5 * 1024 * 1024,
                total_parts=1,
                unique_id="u1",
                batch_no="b1",
                status="已暂停",
            )
        )
        assert service.cancel_upload(task_id, cleanup=True) is False
        assert store.load(derived) is None
    finally:
        service.close_uploads()


def test_recover_downloads_skips_terminal_states(tmp_path: Path) -> None:
    store = DownloadTaskStore(tmp_path / "downloads")
    for task_id, status in (("done", "已完成"), ("cancelled", "已取消")):
        store.save(
            DownloadTaskState(
                task_id=task_id,
                file_name=f"{task_id}.bin",
                save_path=tmp_path / f"{task_id}.bin",
                status=status,
                download_id=f"fid-{task_id}",
            )
        )
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=store,
    )
    try:
        # Terminal rows are not requeued; recover_downloads returns the same
        # persisted record list (display contract), with no scheduler tasks.
        records = service.recover_downloads()
        assert {record.task_id for record in records} == {"done", "cancelled"}
        scheduler = service._download_scheduler  # type: ignore[attr-defined]
        assert scheduler.active_task_ids() == ()
    finally:
        service.close_downloads()


def test_download_task_refresh_url_callback_resolves(tmp_path: Path) -> None:
    """The refresh-url closure built for a queued task returns a fresh URL."""
    from openwopan.tasks.scheduler import DownloadScheduler

    client = FakeClient()
    scheduler = DownloadScheduler(max_concurrent_downloads=1)
    captured: list[object] = []

    def capture(task: object, control: object, callbacks: object) -> object:
        captured.append(task)
        from openwopan.tasks.download import DownloadResult

        return DownloadResult(
            status="已完成", task_id=task.task_id, local_path=task.local_path  # type: ignore[attr-defined]
        )

    scheduler._executor = capture  # type: ignore[attr-defined]
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=scheduler,
    )
    try:
        service.submit_download(
            WopanItem(
                item_id="f1", name="r.txt", kind=WopanItemKind.FILE, download_id="fid-r"
            ),
            tmp_path / "r.txt",
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not captured:
            time.sleep(0.01)
        task = captured[0]
        assert task.refresh_url() == "https://download.example.test/file"  # type: ignore[attr-defined]
    finally:
        service.close_downloads()


@pytest.mark.parametrize(
    ("item", "path", "match"),
    [
        (
            WopanItem(item_id="f1", name="a.bin", kind=WopanItemKind.FILE, download_id=None),
            "empty",
            "保存路径不能为空",
        ),
        (
            WopanItem(item_id="f1", name="a.bin", kind=WopanItemKind.FILE, download_id=None),
            "named",
            "文件缺少下载标识",
        ),
    ],
)
def test_submit_download_validations(
    tmp_path: Path, item: WopanItem, path: str, match: str
) -> None:
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
    )
    target = Path("") if path == "empty" else tmp_path / "a.bin"
    try:
        with pytest.raises(FileBrowserError, match=match):
            service.submit_download(item, target)
    finally:
        service.close_downloads()


def test_should_restart_rejected_session_returns_false_without_5xx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-5xx resume failure never triggers the full re-upload path."""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    client = ResumeAwareUploadClient()
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    service, client, store = _resume_service(tmp_path, client=client)
    local_path = _three_part_file(tmp_path)
    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)

    client.upload_failure = WopanBusinessError("9999", "still busy")
    client.part_results = []
    with pytest.raises(FileBrowserError, match="still busy"):
        service.upload_file("folder-1", local_path)
    assert len(client.uploaded_files) == 2  # no extra restart attempt


def test_should_restart_rejected_session_false_when_state_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 5xx resume whose state was purged mid-flight keeps the normal failure."""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    client = ResumeAwareUploadClient()
    service, client, store = _resume_service(tmp_path, client=client)
    local_path = _three_part_file(tmp_path)
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    with pytest.raises(FileBrowserError):
        service.upload_file("folder-1", local_path)

    task_id = make_upload_task_id("folder-1", local_path, None)
    request = httpx.Request("POST", "https://upload.example/x")
    response = httpx.Response(500, request=request)
    client.part_results = []
    client.upload_failure = httpx.HTTPStatusError(
        "Server Error", request=request, response=response
    )
    original_load = store.load

    def load_simulating_concurrent_purge(candidate: str):  # type: ignore[no-untyped-def]
        if candidate == task_id:
            return None  # another process removed the session mid-flight
        return original_load(candidate)

    store.load = load_simulating_concurrent_purge  # type: ignore[method-assign]
    with pytest.raises(FileBrowserError, match="500"):
        service.upload_file("folder-1", local_path)


def test_should_restart_rejected_session_gates(tmp_path: Path) -> None:
    """Restart gating: only a 5xx-caused failure on a still-matching session."""
    service, _client, store = _resume_service(tmp_path)
    local_path = tmp_path / "gate.bin"
    local_path.write_bytes(b"x")
    state = _persisted_state(store, local_path)
    matching = UploadResumeContext(
        unique_id=state.unique_id,
        batch_no=state.batch_no,
        completed_indexes=frozenset(state.completed_indexes),
        known_fid="",
    )
    request = httpx.Request("POST", "https://upload.example/x")
    server_error = httpx.HTTPStatusError(
        "Server Error", request=request, response=httpx.Response(500, request=request)
    )
    business = FileBrowserError("HTTP 500")
    business.__cause__ = server_error
    task_id = state.task_id

    assert service._should_restart_rejected_session(
        store, task_id, resume=None, error=business
    ) is False
    empty = UploadResumeContext(unique_id="u", batch_no="b", completed_indexes=frozenset())
    assert service._should_restart_rejected_session(
        store, task_id, resume=empty, error=business
    ) is False
    not_five_xx = FileBrowserError("HTTP 404")
    not_five_xx.__cause__ = httpx.HTTPStatusError(
        "Not Found", request=request, response=httpx.Response(404, request=request)
    )
    assert service._should_restart_rejected_session(
        store, task_id, resume=matching, error=not_five_xx
    ) is False
    assert service._should_restart_rejected_session(
        store, task_id, resume=matching, error=FileBrowserError("no cause")
    ) is False
    assert service._should_restart_rejected_session(
        store, "missing-task", resume=matching, error=business
    ) is False
    assert service._should_restart_rejected_session(
        store, task_id, resume=matching, error=business
    ) is True


def _persisted_state(store: UploadTaskStore, local_path: Path) -> UploadTaskState:
    from openwopan.tasks.upload import UploadTaskState as State

    state = State(
        task_id=make_upload_task_id("folder-1", local_path, None),
        file_name=local_path.name,
        local_path=local_path,
        parent_id="folder-1",
        upload_name=None,
        file_size=local_path.stat().st_size,
        file_mtime=local_path.stat().st_mtime,
        part_size=5 * 1024 * 1024,
        total_parts=3,
        unique_id="u1",
        batch_no="b1",
        status="已暂停",
        completed_indexes=[1],
    )
    store.save(state)
    return state


@pytest.mark.parametrize(
    ("failure", "preserve", "prepare", "expected_status"),
    [
        (WopanUploadCancelledError("stop"), True, "present", "已暂停"),
        (WopanUploadCancelledError("stop"), False, "present", None),
        (WopanBusinessError("9999", "broken"), False, "present", "失败"),
    ],
    ids=["abandon-keeps", "cancel-deletes", "fail-marks"],
)
def test_restart_rejected_session_cancel_and_failure_cleanup(
    tmp_path: Path,
    failure: Exception,
    preserve: bool,
    prepare: str,
    expected_status: str | None,
) -> None:
    """Restart re-upload maps cancel/abandon/failure onto the persisted session."""
    client = ResumeAwareUploadClient()
    client.upload_failure = failure
    service, _client, store = _resume_service(tmp_path, client=client)
    local_path = tmp_path / "restart.bin"
    local_path.write_bytes(b"data")
    state = _persisted_state(store, local_path)
    if prepare == "deleted":
        store.delete(state.task_id)

    def cancel_requested() -> bool:
        return False

    cancel_requested.preserve_session = preserve  # type: ignore[attr-defined]

    with pytest.raises((FileBrowserUploadCancelledError, FileBrowserError)):
        service._restart_rejected_upload_session(
            store,
            state.task_id,
            parent_id="folder-1",
            local_path=local_path,
            upload_name=None,
            progress_callback=None,
            cancel_requested=cancel_requested,
        )

    saved = store.load(state.task_id)
    if expected_status is None:
        assert saved is None
    else:
        assert saved is not None and saved.status == expected_status


def test_restart_rejected_session_success_deletes_session(tmp_path: Path) -> None:
    client = ResumeAwareUploadClient()
    service, _client, store = _resume_service(tmp_path, client=client)
    local_path = tmp_path / "ok.bin"
    local_path.write_bytes(b"data")
    state = _persisted_state(store, local_path)

    item = service._restart_rejected_upload_session(
        store,
        state.task_id,
        parent_id="folder-1",
        local_path=local_path,
        upload_name=None,
        progress_callback=None,
        cancel_requested=None,
    )

    assert item.item_id == "uploaded-file"
    assert store.load(state.task_id) is None


@pytest.mark.parametrize(
    ("stop_after", "created"),
    [(2, 0), (4, 1)],
    ids=["after-scan", "after-first-subfolder"],
)
def test_prepare_folder_upload_cancel_checkpoints(
    tmp_path: Path, stop_after: int, created: int
) -> None:
    """Each cancel checkpoint aborts before creating the next cloud node."""
    client = FolderUploadFakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    calls = {"count": 0}

    def cancel_requested() -> bool:
        calls["count"] += 1
        return calls["count"] >= stop_after

    with pytest.raises(FileBrowserUploadCancelledError, match="上传已取消"):
        service.prepare_folder_upload(
            "0", _make_local_tree(tmp_path), cancel_requested=cancel_requested
        )

    assert len(client.created_folders) == created


def test_prepare_folder_upload_cancel_right_before_subfolder_create(
    tmp_path: Path,
) -> None:
    """Cancellation between name resolution and create_folder (line 1279)."""
    client = FolderUploadFakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    calls = {"count": 0}

    def cancel_requested() -> bool:
        calls["count"] += 1
        # Call order: 1 initial, 2 after scan, 3 before root create, 4 at the
        # subfolder loop start, 5 right before create_folder: stop at the fifth.
        return calls["count"] >= 5

    with pytest.raises(FileBrowserUploadCancelledError, match="上传已取消"):
        service.prepare_folder_upload(
            "0", _make_local_tree(tmp_path), cancel_requested=cancel_requested
        )
    assert client.created_folders == [("0", "photos")]


def test_prepare_folder_upload_cancel_before_job_build(tmp_path: Path) -> None:
    """Cancellation after the whole tree walk, before the job is assembled."""
    client = FolderUploadFakeClient()
    service = FileBrowserService(client)  # type: ignore[arg-type]
    calls = {"count": 0}

    def cancel_requested() -> bool:
        calls["count"] += 1
        # Two folders x two checks (4-7) and two files (8-9) precede it.
        return calls["count"] >= 10

    with pytest.raises(FileBrowserUploadCancelledError, match="上传已取消"):
        service.prepare_folder_upload(
            "0", _make_local_tree(tmp_path), cancel_requested=cancel_requested
        )


def test_restart_rejected_session_swallows_concurrently_deleted_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session purged during the restart retry has nothing to record."""
    client = ResumeAwareUploadClient()
    client.upload_failure = WopanUploadCancelledError("stop")
    service, _client, store = _resume_service(tmp_path, client=client)
    local_path = tmp_path / "gone.bin"
    local_path.write_bytes(b"data")
    state = _persisted_state(store, local_path)

    def update_missing(task_id: str, change: object) -> object:
        raise KeyError(task_id)

    def delete_missing(task_id: str) -> None:
        return None

    monkeypatch.setattr(store, "update", update_missing)
    monkeypatch.setattr(store, "delete", delete_missing)

    def abandon() -> bool:
        return False

    abandon.preserve_session = True  # type: ignore[attr-defined]
    with pytest.raises(FileBrowserUploadCancelledError):
        service._restart_rejected_upload_session(
            store,
            state.task_id,
            parent_id="folder-1",
            local_path=local_path,
            upload_name=None,
            progress_callback=None,
            cancel_requested=abandon,
        )


def test_restart_rejected_session_swallows_failure_after_concurrent_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure recorded after the session was purged is logged, not raised."""
    client = ResumeAwareUploadClient()
    client.upload_failure = WopanBusinessError("9999", "broken")
    service, _client, store = _resume_service(tmp_path, client=client)
    local_path = tmp_path / "gone2.bin"
    local_path.write_bytes(b"data")
    state = _persisted_state(store, local_path)
    monkeypatch.setattr(
        store, "update", lambda task_id, change: (_ for _ in ()).throw(KeyError(task_id))
    )
    with pytest.raises(FileBrowserError, match="broken"):
        service._restart_rejected_upload_session(
            store,
            state.task_id,
            parent_id="folder-1",
            local_path=local_path,
            upload_name=None,
            progress_callback=None,
            cancel_requested=None,
        )


def test_recover_downloads_skip_task_ids_keeps_held_task_paused(tmp_path: Path) -> None:
    """CR-06: held tasks stay paused and unqueued; other tasks recover normally."""
    store = DownloadTaskStore(tmp_path / "downloads")
    store.save(
        DownloadTaskState(
            task_id="held-task",
            file_name="held.bin",
            save_path=tmp_path / "held.bin",
            status="下载中",
            download_id="fid-held",
            supports_resume=True,
        )
    )
    store.save(
        DownloadTaskState(
            task_id="safe-task",
            file_name="safe.bin",
            save_path=tmp_path / "safe.bin",
            status="下载中",
            download_id="fid-safe",
            supports_resume=True,
        )
    )
    captured: list[str] = []
    started = threading.Event()

    def execute(
        task: DownloadTaskInput,
        _control: DownloadTaskControl,
        _callbacks: DownloadCallbacks,
    ) -> DownloadResult:
        captured.append(task.task_id)
        if task.task_id == "safe-task":
            started.set()
        return DownloadResult("已完成", task.task_id, task.local_path)

    scheduler = DownloadScheduler(max_concurrent_downloads=1, executor=execute)
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=store,
        download_scheduler=scheduler,
    )
    try:
        records = service.recover_downloads(skip_task_ids={"held-task"})
        by_id = {record.task_id: record for record in records}
        assert by_id["held-task"].status == "已暂停"
        assert by_id["held-task"].supports_resume is True
        persisted = store.load("held-task")
        assert persisted is not None
        assert persisted.status == "已暂停"
        assert persisted.error == ""
        assert scheduler.state("held-task").status == "已暂停"
        assert started.wait(5.0)
        assert captured == ["safe-task"]
    finally:
        service.close_downloads()


@pytest.mark.parametrize("held_status", ["已暂停", "失败"])
def test_recover_downloads_skip_task_ids_keeps_settled_status(
    tmp_path: Path, held_status: str
) -> None:
    """A held task already paused/failed is registered untouched, never queued."""
    store = DownloadTaskStore(tmp_path / "downloads")
    store.save(
        DownloadTaskState(
            task_id="held-task",
            file_name="held.bin",
            save_path=tmp_path / "held.bin",
            status=held_status,  # type: ignore[arg-type]
            download_id="fid-held",
            supports_resume=True,
            error="保留错误",
        )
    )
    called: list[str] = []

    def execute(
        task: DownloadTaskInput,
        _control: DownloadTaskControl,
        _callbacks: DownloadCallbacks,
    ) -> DownloadResult:
        called.append(task.task_id)
        return DownloadResult("已完成", task.task_id, task.local_path)

    scheduler = DownloadScheduler(max_concurrent_downloads=1, executor=execute)
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=store,
        download_scheduler=scheduler,
    )
    try:
        records = service.recover_downloads(skip_task_ids={"held-task"})
        persisted = store.load("held-task")
        assert persisted is not None
        assert persisted.status == held_status
        assert persisted.error == "保留错误"
        assert scheduler.state("held-task").status == held_status
        assert scheduler.active_task_ids() == ()
        assert {record.task_id: record.status for record in records}["held-task"] == held_status
        assert called == []
    finally:
        service.close_downloads()


@pytest.mark.parametrize("download_id", [None, "missing-fid"])
def test_recover_downloads_skip_task_ids_leaves_unresolved_task_paused(
    tmp_path: Path, download_id: str | None
) -> None:
    """URL resolution failure for a held task keeps it paused, not failed."""
    store = DownloadTaskStore(tmp_path / "downloads")
    store.save(
        DownloadTaskState(
            task_id="held-task",
            file_name="held.bin",
            save_path=tmp_path / "held.bin",
            status="下载中",
            download_id=download_id,
            supports_resume=True,
            error="stale",
        )
    )

    class _LookupFails(FakeClient):
        def get_download_info(self, item_id: str) -> DownloadInfo:
            if item_id == "missing-fid":
                raise WopanBusinessError("9999", "gone")
            return super().get_download_info(item_id)

    called: list[str] = []

    def execute(
        task: DownloadTaskInput,
        _control: DownloadTaskControl,
        _callbacks: DownloadCallbacks,
    ) -> DownloadResult:
        called.append(task.task_id)
        return DownloadResult("已完成", task.task_id, task.local_path)

    scheduler = DownloadScheduler(max_concurrent_downloads=1, executor=execute)
    service = FileBrowserService(
        _LookupFails(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=store,
        download_scheduler=scheduler,
    )
    try:
        records = service.recover_downloads(skip_task_ids={"held-task"})
        persisted = store.load("held-task")
        assert persisted is not None
        assert persisted.status == "已暂停"
        assert persisted.error == ""
        assert {record.task_id: record.status for record in records}["held-task"] == "已暂停"
        with pytest.raises(KeyError):
            scheduler.state("held-task")
        assert called == []
    finally:
        service.close_downloads()


def test_wait_for_download_workers_returns_inflight_ids_bounded(tmp_path: Path) -> None:
    """CR-06: close requests pause, bounded wait returns held ids, then empties."""
    started = threading.Event()
    release = threading.Event()

    def execute(
        task: DownloadTaskInput,
        _control: DownloadTaskControl,
        _callbacks: DownloadCallbacks,
    ) -> DownloadResult:
        started.set()
        assert release.wait(5)
        return DownloadResult("已完成", task.task_id, task.local_path)

    scheduler = DownloadScheduler(max_concurrent_downloads=1, executor=execute)
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_store=DownloadTaskStore(tmp_path / "store"),
        download_scheduler=scheduler,
    )
    item = WopanItem(
        item_id="file-1",
        name="report.bin",
        kind=WopanItemKind.FILE,
        download_id="fid-1",
    )
    try:
        task_id = service.submit_download(item, tmp_path / "report.bin")
        assert started.wait(5.0)
        began = time.monotonic()
        assert service.wait_for_download_workers(0.05) == (task_id,)
        assert time.monotonic() - began < 1.0
        release.set()
        assert service.wait_for_download_workers(1.0) == ()
    finally:
        release.set()
        service.close_downloads()


# ---------------------------------------------------------------------------
# CR-11: upload sessions are scoped by authenticated account
# ---------------------------------------------------------------------------


def _account_resume_service(
    tmp_path: Path,
    account_id: str,
    *,
    client: FakeClient | None = None,
    store: UploadTaskStore | None = None,
) -> tuple[FileBrowserService, FakeClient, UploadTaskStore]:
    resolved_client = client or ResumeAwareUploadClient()
    resolved_store = store or UploadTaskStore(tmp_path / "uploads")
    service = FileBrowserService(
        resolved_client,  # type: ignore[arg-type]
        settings=AppSettings(upload_part_size_mb=5),
        upload_store=resolved_store,
        account_id=account_id,
    )
    return service, resolved_client, resolved_store


def _account_state(
    task_id: str,
    local_path: Path,
    account_id: str,
    *,
    fid: str = "",
    completed_indexes: list[int] | None = None,
    status: str = "失败",
) -> UploadTaskState:
    exists = local_path.exists()
    return UploadTaskState(
        task_id=task_id,
        file_name=local_path.name,
        local_path=local_path,
        parent_id="folder-1",
        upload_name=None,
        file_size=local_path.stat().st_size if exists else 0,
        file_mtime=local_path.stat().st_mtime if exists else 1.0,
        part_size=5,
        total_parts=3,
        unique_id=f"unique-{account_id}",
        batch_no=f"batch-{account_id}",
        fid=fid,
        completed_indexes=list(completed_indexes or []),
        status=status,  # type: ignore[arg-type]
        account_id=account_id,
    )


def test_upload_account_does_not_reuse_other_accounts_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    store = UploadTaskStore(tmp_path / "uploads")
    local_path = _three_part_file(tmp_path)
    task_a = make_upload_task_id("folder-1", local_path, None, account_id="account-a")
    store.save(
        _account_state(
            task_a,
            local_path,
            "account-a",
            fid="fid-a",
            completed_indexes=[1, 2],
        )
    )

    service_b, client_b, _ = _account_resume_service(tmp_path, "account-b", store=store)
    service_b.upload_file("folder-1", local_path)

    task_b = make_upload_task_id("folder-1", local_path, None, account_id="account-b")
    assert task_b != task_a
    resume_b = client_b.upload_kwargs[0]["resume"]
    assert isinstance(resume_b, UploadResumeContext)
    assert resume_b.completed_indexes == frozenset()
    assert resume_b.known_fid == ""
    assert resume_b.unique_id != "unique-account-a"
    assert resume_b.batch_no != "batch-account-a"
    assert store.load(task_a) is not None


def test_upload_account_ignores_other_accounts_completed_fid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    store = UploadTaskStore(tmp_path / "uploads")
    local_path = _three_part_file(tmp_path)
    task_a = make_upload_task_id("folder-1", local_path, None, account_id="account-a")
    store.save(
        _account_state(
            task_a,
            local_path,
            "account-a",
            fid="fid-a",
            completed_indexes=[1, 2, 3],
            status="已暂停",
        )
    )

    service_b, client_b, _ = _account_resume_service(tmp_path, "account-b", store=store)
    item = service_b.upload_file("folder-1", local_path)

    assert item.item_id == "uploaded-file"
    assert client_b.uploaded_files == [("folder-1", local_path)]
    resume_b = client_b.upload_kwargs[0]["resume"]
    assert isinstance(resume_b, UploadResumeContext)
    assert resume_b.completed_indexes == frozenset()
    assert resume_b.known_fid == ""
    assert store.load(task_a) is not None


def test_upload_account_rejects_mismatched_state_at_same_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    store = UploadTaskStore(tmp_path / "uploads")
    local_path = _three_part_file(tmp_path)
    task_b = make_upload_task_id("folder-1", local_path, None, account_id="account-b")
    store.save(
        _account_state(
            task_b,
            local_path,
            "account-a",
            fid="fid-a",
            completed_indexes=[1, 2, 3],
            status="已暂停",
        )
    )

    service_b, client_b, _ = _account_resume_service(tmp_path, "account-b", store=store)
    item = service_b.upload_file("folder-1", local_path)

    assert item.item_id == "uploaded-file"
    assert client_b.uploaded_files == [("folder-1", local_path)]
    resume_b = client_b.upload_kwargs[0]["resume"]
    assert isinstance(resume_b, UploadResumeContext)
    assert resume_b.completed_indexes == frozenset()
    assert resume_b.known_fid == ""
    assert store.load(task_b) is None


def test_recover_uploads_account_filters_and_preserves_other_accounts(
    tmp_path: Path,
) -> None:
    store = UploadTaskStore(tmp_path / "uploads")
    local_a = tmp_path / "a.bin"
    local_a.write_bytes(b"data")
    local_b = tmp_path / "b.bin"
    local_b.write_bytes(b"data")
    missing_a_path = tmp_path / "missing-a.bin"
    task_a = make_upload_task_id("folder-1", local_a, None, account_id="account-a")
    task_b = make_upload_task_id("folder-1", local_b, None, account_id="account-b")
    missing_a = make_upload_task_id("folder-1", missing_a_path, None, account_id="account-a")
    for task_id, local_path, account_id, status in (
        (task_a, local_a, "account-a", "进行中"),
        (task_b, local_b, "account-b", "已暂停"),
        (missing_a, missing_a_path, "account-a", "已暂停"),
    ):
        state = _account_state(task_id, local_path, account_id, status=status)
        state.file_size = 4
        state.part_size = 5 * 1024 * 1024
        state.total_parts = 1
        state.completed_indexes = [1]
        store.save(state)

    service_b, _client_b, _ = _account_resume_service(tmp_path, "account-b", store=store)
    try:
        records_b = service_b.recover_uploads()
        assert [record.task_id for record in records_b] == [task_b]
        snapshots_b = service_b.upload_records()
        assert [(snapshot.task_id, snapshot.spec.account_id) for snapshot in snapshots_b] == [
            (task_b, "account-b")
        ]
        state_a = store.load(task_a)
        assert state_a is not None
        assert state_a.status == "进行中"
        assert store.load(missing_a) is not None
    finally:
        service_b.close_downloads()
        service_b.close_uploads()

    service_a, _client_a, _ = _account_resume_service(tmp_path, "account-a", store=store)
    try:
        records_a = service_a.recover_uploads()
        assert [record.task_id for record in records_a] == [task_a]
        snapshots_a = service_a.upload_records()
        assert [(snapshot.task_id, snapshot.spec.account_id) for snapshot in snapshots_a] == [
            (task_a, "account-a")
        ]
        state_a = store.load(task_a)
        assert state_a is not None
        assert state_a.status == "已暂停"
        assert store.load(missing_a) is None
    finally:
        service_a.close_downloads()
        service_a.close_uploads()


def test_account_same_account_upload_and_recovery_reuse_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    store = UploadTaskStore(tmp_path / "uploads")
    local_path = _three_part_file(tmp_path)
    service_a, client_a, _ = _account_resume_service(tmp_path, "account-a", store=store)
    client_a.part_results = [(1, "fid-1"), (2, "fid-2")]
    client_a.upload_failure = WopanBusinessError("9999", "busy")
    with pytest.raises(FileBrowserError):
        service_a.upload_file("folder-1", local_path)
    first_resume = client_a.upload_kwargs[0]["resume"]
    assert isinstance(first_resume, UploadResumeContext)
    task_id = make_upload_task_id("folder-1", local_path, None, account_id="account-a")

    restarted, client_restarted, _ = _account_resume_service(tmp_path, "account-a", store=store)
    try:
        records = restarted.recover_uploads()
        assert [record.task_id for record in records] == [task_id]
        snapshots = restarted.upload_records()
        assert [(snapshot.task_id, snapshot.spec.account_id) for snapshot in snapshots] == [
            (task_id, "account-a")
        ]
        item = restarted.upload_file("folder-1", local_path)
    finally:
        restarted.close_downloads()
        restarted.close_uploads()

    assert item.item_id == "uploaded-file"
    resumed = client_restarted.upload_kwargs[0]["resume"]
    assert isinstance(resumed, UploadResumeContext)
    assert resumed.completed_indexes == frozenset({1, 2})
    assert resumed.known_fid == "fid-1"
    assert resumed.unique_id == first_resume.unique_id
    assert resumed.batch_no == first_resume.batch_no
    assert store.load(task_id) is None


def test_legacy_session_without_account_id_is_not_recovered_or_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    store = UploadTaskStore(tmp_path / "uploads")
    local_path = _three_part_file(tmp_path)
    task_id = make_upload_task_id("folder-1", local_path, None)
    store.save(
        _account_state(
            task_id,
            local_path,
            "",
            fid="fid-legacy",
            completed_indexes=[1, 2, 3],
            status="已暂停",
        )
    )
    path = store.task_path(task_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("account_id", None)
    path.write_text(json.dumps(raw), encoding="utf-8")

    service, client, _ = _resume_service(tmp_path, store=store)
    assert service.recover_uploads() == ()

    item = service.upload_file("folder-1", local_path)

    assert item.item_id == "uploaded-file"
    assert client.uploaded_files == [("folder-1", local_path)]
    resume = client.upload_kwargs[0]["resume"]
    assert isinstance(resume, UploadResumeContext)
    assert resume.completed_indexes == frozenset()
    assert resume.known_fid == ""


def test_legacy_session_without_account_id_is_ignored_by_new_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    store = UploadTaskStore(tmp_path / "uploads")
    local_path = _three_part_file(tmp_path)
    task_b = make_upload_task_id("folder-1", local_path, None, account_id="account-b")
    store.save(
        _account_state(
            task_b,
            local_path,
            "account-b",
            fid="fid-legacy",
            completed_indexes=[1, 2, 3],
            status="已暂停",
        )
    )
    path = store.task_path(task_b)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("account_id", None)
    path.write_text(json.dumps(raw), encoding="utf-8")

    service_b, client_b, _ = _account_resume_service(tmp_path, "account-b", store=store)
    assert service_b.recover_uploads() == ()

    item = service_b.upload_file("folder-1", local_path)

    assert item.item_id == "uploaded-file"
    assert client_b.uploaded_files == [("folder-1", local_path)]
    resume_b = client_b.upload_kwargs[0]["resume"]
    assert isinstance(resume_b, UploadResumeContext)
    assert resume_b.completed_indexes == frozenset()
    assert resume_b.known_fid == ""


def test_submit_upload_records_service_account_in_spec(tmp_path: Path) -> None:
    store = UploadTaskStore(tmp_path / "uploads")
    client = FakeClient()
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_store=store,
        account_id="account-a",
    )
    local_path = tmp_path / "file.bin"
    local_path.write_bytes(b"data")
    try:
        task_id = service.submit_upload("0", local_path, "file.bin")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if any(record.status == "已完成" for record in service.upload_records()):
                break
            time.sleep(0.005)
        assert task_id == make_upload_task_id(
            "0", local_path, "file.bin", account_id="account-a"
        )
        snapshot = service.upload_records()[0]
        assert snapshot.spec.account_id == "account-a"
        assert snapshot.spec.upload_task_id == task_id
        assert snapshot.spec.target[0] == "account-a"
    finally:
        service.close_downloads()
        service.close_uploads()


def test_execute_upload_uses_spec_account_id_for_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    store = UploadTaskStore(tmp_path / "uploads")
    client = ResumeAwareUploadClient()
    client.part_results = [(1, "fid-1")]
    client.upload_failure = WopanBusinessError("9999", "busy")
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(upload_part_size_mb=5),
        upload_store=store,
    )
    local_path = _three_part_file(tmp_path)
    spec = UploadTaskSpec(
        task_id="row-1",
        parent_id="folder-1",
        local_path=local_path,
        upload_name=None,
        account_id="account-a",
        upload_task_id="",
    )

    with pytest.raises(FileBrowserError):
        service._execute_upload(  # type: ignore[attr-defined]
            spec, UploadControl(), lambda _done, _total: None
        )

    key_a = make_upload_task_id("folder-1", local_path, None, account_id="account-a")
    state = store.load(key_a)
    assert state is not None
    assert state.account_id == "account-a"
    assert state.completed_indexes == [1]
    assert store.load(make_upload_task_id("folder-1", local_path, None)) is None


def test_remove_upload_task_discards_account_scoped_session(tmp_path: Path) -> None:
    from openwopan.tasks.upload_engine import UploadEngine

    store = UploadTaskStore(tmp_path / "uploads")
    service = FileBrowserService(
        FakeClient(),  # type: ignore[arg-type]
        settings=AppSettings(enable_quick_transfer=False),
        download_scheduler=DownloadScheduler(max_concurrent_downloads=1),
        upload_store=store,
        upload_engine=UploadEngine(
            execute=lambda spec, control, progress: WopanItem(
                item_id="x", name="idle.bin", kind=WopanItemKind.FILE
            ),
            max_concurrent_uploads=1,
        ),
        account_id="account-a",
    )
    local_path = tmp_path / "idle.bin"
    local_path.write_bytes(b"x")
    derived = make_upload_task_id("0", local_path, "idle.bin", account_id="account-a")
    store.save(
        UploadTaskState(
            task_id=derived,
            file_name="idle.bin",
            local_path=local_path,
            parent_id="0",
            upload_name="idle.bin",
            file_size=1,
            file_mtime=local_path.stat().st_mtime,
            part_size=5 * 1024 * 1024,
            total_parts=1,
            unique_id="u1",
            batch_no="b1",
            status="已暂停",
            account_id="account-a",
        )
    )
    try:
        service.submit_upload("0", local_path, "idle.bin", task_id="row-1")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if any(record.status == "已完成" for record in service.upload_records()):
                break
            time.sleep(0.005)
        snapshot = service.upload_records()[0]
        assert snapshot.spec.account_id == "account-a"
        assert snapshot.spec.upload_task_id == derived
        assert service.remove_upload_task("row-1") is True
        assert store.load(derived) is None
    finally:
        service.close_downloads()
        service.close_uploads()


def test_build_file_browser_service_binds_account_id() -> None:
    from openwopan.app.file_browser import build_file_browser_service
    from openwopan.wopan.client import TOKEN_COOKIE_NAME

    service = build_file_browser_service(
        f"{TOKEN_COOKIE_NAME}=token-value", settings=AppSettings(), account_id="account-a"
    )

    assert isinstance(service, FileBrowserService)
    assert service._account_id == "account-a"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# CR-07: completed resume short-circuit precedes cloud-name precheck
# ---------------------------------------------------------------------------


def _complete_resume_state(
    local_path: Path,
    *,
    upload_name: str,
    fid: str,
    completed_indexes: list[int],
) -> UploadTaskState:
    return UploadTaskState(
        task_id=make_upload_task_id("folder-1", local_path, upload_name),
        file_name=upload_name,
        local_path=local_path,
        parent_id="folder-1",
        upload_name=upload_name,
        file_size=local_path.stat().st_size,
        file_mtime=local_path.stat().st_mtime,
        part_size=5,
        total_parts=3,
        unique_id="1690000000000",
        batch_no="20260101010101",
        fid=fid,
        completed_indexes=list(completed_indexes),
    )


def test_upload_file_resume_complete_with_fid_skips_name_precheck(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """全部分片完成且已持久化 fid：云端已有同名文件仍直接续传完成。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    client = FakeClient()
    client.listings["folder-1"] = [
        WopanItem(
            item_id="cloud-existing",
            name="report.txt",
            kind=WopanItemKind.FILE,
            parent_id="folder-1",
            size=15,
            download_id="fid-cloud",
        )
    ]
    store = UploadTaskStore(tmp_path / "uploads")
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(upload_part_size_mb=5),
        upload_store=store,
    )
    local_path = tmp_path / "report.txt"
    local_path.write_bytes(b"012345678901234")
    state = _complete_resume_state(
        local_path,
        upload_name="report.txt",
        fid="fid-full",
        completed_indexes=[1, 2, 3],
    )
    store.save(state)

    with caplog.at_level("INFO", logger="openwopan.app.file_browser"):
        item = service.upload_file("folder-1", local_path, upload_name="report.txt")

    assert item.item_id == "fid-full"
    assert item.name == "report.txt"
    assert item.file_type == "4"
    assert client.uploaded_files == []
    assert client.requested_parent_ids == []
    assert store.load(state.task_id) is None
    assert "file_browser.upload_file.resume_complete" in caplog.text


def test_upload_file_completed_without_fid_recover_listing_bypasses_name_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全部分片完成但无 fid：走客户端列表恢复，不被云端同名预检拦截。"""
    from test_wopan_client_helpers import _RESUME_LISTING, _recovery_handler, _upload_client

    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    handler, requests = _recovery_handler(_RESUME_LISTING)
    client = _upload_client(handler)
    store = UploadTaskStore(tmp_path / "uploads")
    service = FileBrowserService(
        client,
        settings=AppSettings(upload_part_size_mb=5, enable_quick_transfer=False),
        upload_store=store,
    )
    local_path = tmp_path / "report.bin"
    local_path.write_bytes(b"012345678901234")
    state = _complete_resume_state(
        local_path,
        upload_name="report.bin",
        fid="",
        completed_indexes=[1, 2, 3],
    )
    store.save(state)

    item = service.upload_file("folder-1", local_path, upload_name="report.bin")

    assert requests == ["dispatcher:QueryAllFiles"]
    assert item.item_id == "fid-recovered"
    assert item.download_id == "fid-recovered"
    assert item.name == "report.bin"
    assert item.size == 15
    assert store.load(state.task_id) is None


def test_upload_file_name_precheck_rejects_new_upload_conflict_without_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新上传同名冲突仍被拒绝，且预检失败不创建持久化会话。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    client = FakeClient()
    client.listings["folder-1"] = [
        WopanItem(
            item_id="cloud-existing",
            name="report.bin",
            kind=WopanItemKind.FILE,
            parent_id="folder-1",
            size=1,
            download_id="fid-cloud",
        )
    ]
    store = UploadTaskStore(tmp_path / "uploads")
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(upload_part_size_mb=5),
        upload_store=store,
    )
    local_path = tmp_path / "report.bin"
    local_path.write_bytes(b"012345678901234")

    with pytest.raises(FileBrowserError, match="上传目标已存在，请刷新后重试"):
        service.upload_file("folder-1", local_path, upload_name="report.bin")

    assert client.uploaded_files == []
    assert store.load(make_upload_task_id("folder-1", local_path, "report.bin")) is None
    assert store.load_all() == []


def test_upload_file_name_precheck_rejects_partial_resume_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """部分分片续传遇云端同名仍拒绝，且不修改既有持久化会话。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    client = FakeClient()
    client.listings["folder-1"] = [
        WopanItem(
            item_id="cloud-existing",
            name="report.bin",
            kind=WopanItemKind.FILE,
            parent_id="folder-1",
            size=15,
            download_id="fid-cloud",
        )
    ]
    store = UploadTaskStore(tmp_path / "uploads")
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(upload_part_size_mb=5),
        upload_store=store,
    )
    local_path = tmp_path / "report.bin"
    local_path.write_bytes(b"012345678901234")
    state = _complete_resume_state(
        local_path,
        upload_name="report.bin",
        fid="fid-1",
        completed_indexes=[1],
    )
    store.save(state)
    raw_before = store.task_path(state.task_id).read_text(encoding="utf-8")

    with pytest.raises(FileBrowserError, match="上传目标已存在，请刷新后重试"):
        service.upload_file("folder-1", local_path, upload_name="report.bin")

    assert client.uploaded_files == []
    assert store.task_path(state.task_id).read_text(encoding="utf-8") == raw_before


def test_upload_file_name_precheck_passes_for_new_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无同名冲突的新上传照常通过预检、上传成功并清理会话。"""
    monkeypatch.setattr("openwopan.wopan.client.BYTES_PER_MB", 1)
    client = FakeClient()
    store = UploadTaskStore(tmp_path / "uploads")
    service = FileBrowserService(
        client,  # type: ignore[arg-type]
        settings=AppSettings(upload_part_size_mb=5),
        upload_store=store,
    )
    local_path = tmp_path / "report.bin"
    local_path.write_bytes(b"012345678901234")

    item = service.upload_file("folder-1", local_path, upload_name="report.bin")

    assert item.item_id == "uploaded-file"
    assert client.requested_parent_ids == ["folder-1"]
    assert client.uploaded_files == [("folder-1", local_path)]
    assert store.load_all() == []
