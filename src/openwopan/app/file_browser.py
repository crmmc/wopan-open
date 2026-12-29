from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, cast

import httpx

from openwopan.app.socket_registry import (
    SocketRegistry,
    build_registered_http_client,
    registry_for_client,
)
from openwopan.storage.settings import AppSettings
from openwopan.tasks.download import (
    DownloadTaskRecord,
    DownloadTaskState,
    DownloadTaskStore,
    make_download_task_id,
)
from openwopan.tasks.progress_hub import ProgressHub, ProgressSnapshot
from openwopan.tasks.scheduler import (
    DownloadEventCallback as SchedulerEventCallback,
)
from openwopan.tasks.scheduler import (
    DownloadScheduler,
    DownloadTaskEvent,
    DownloadTaskInput,
)
from openwopan.tasks.transfer_record import TERMINAL_TRANSFER_STATUSES
from openwopan.tasks.upload import (
    UPLOAD_SESSION_MAX_AGE_SECONDS,
    FolderUploadJob,
    MergeUploadEstimate,
    PlannedUploadFile,
    UploadTaskRecord,
    UploadTaskState,
    UploadTaskStore,
    make_upload_task_id,
    next_available_name,
    scan_folder_tree,
    server_file_name,
)
from openwopan.tasks.upload_engine import UploadControl, UploadEngine
from openwopan.tasks.upload_types import (
    UploadLoginRequiredError,
    UploadTaskEvent,
    UploadTaskSnapshot,
    UploadTaskSpec,
)
from openwopan.wopan.client import (
    ORIGIN,
    REFERER,
    ROOT_DIRECTORY_ID,
    UploadResumeContext,
    WopanClient,
    build_uploaded_file_item,
    make_upload_session_keys,
    resolve_upload_part_plan,
)
from openwopan.wopan.errors import (
    WopanAuthenticationError,
    WopanError,
    WopanUploadCancelledError,
)
from openwopan.wopan.models import (
    DownloadInfo,
    WopanCloudUsage,
    WopanItem,
    WopanItemKind,
    WopanRecycleItem,
)

LOGGER = logging.getLogger(__name__)
UploadProgressCallback = Callable[[int, int], None]
DownloadEventCallback = SchedulerEventCallback


class FileBrowserError(Exception):
    """Base error for UI-facing file browser failures."""


class FileBrowserUploadCancelledError(FileBrowserError):
    """Raised when an upload was cooperatively cancelled."""


class FileBrowserLoginRequiredError(FileBrowserError):
    """Raised when the file browser needs the user to log in again."""


@dataclass(frozen=True)
class TransferBatchPlan:
    """Outcome of comparing a transfer batch against the target directory."""

    transfer_items: tuple[WopanItem, ...]
    conflict_names: tuple[str, ...]
    noop_ids: frozenset[str]


def plan_transfer_batch(
    items: Sequence[WopanItem], target_items: Sequence[WopanItem]
) -> TransferBatchPlan:
    """Split a move/copy batch into transferable items and name conflicts.

    A target item sharing a name but a different id is a conflict that the
    user must skip or cancel on; sharing both name and id means the batch
    references the target item itself, which is a no-op and drops out
    silently.
    """
    target_by_name = {item.name: item for item in target_items}
    transfer_items: list[WopanItem] = []
    conflicts: list[str] = []
    noop_ids: set[str] = set()
    for item in items:
        target = target_by_name.get(item.name)
        if target is None:
            transfer_items.append(item)
        elif target.item_id == item.item_id:
            noop_ids.add(item.item_id)
        else:
            conflicts.append(item.name)
    return TransferBatchPlan(
        transfer_items=tuple(transfer_items),
        conflict_names=tuple(conflicts),
        noop_ids=frozenset(noop_ids),
    )


class FileBrowserBackend(Protocol):
    """UI-facing file browser boundary."""

    def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        """Return file items for a directory."""

    def search_files(self, keyword: str, page_no: int = 1, page_size: int = 50) -> list[WopanItem]:
        """Search personal-space files by keyword across directories."""

    def resolve_directory_path(self, directory_id: str) -> list[tuple[str, str]]:
        """Resolve a directory id to its root-relative id/name path."""

    def create_folder(
        self, parent_id: str, name: str, *, reuse_existing: bool = False
    ) -> WopanItem:
        """Create a folder and return the created item."""

    def rename_item(self, item: WopanItem, new_name: str) -> None:
        """Rename a file or folder."""

    def delete_item(self, item: WopanItem) -> None:
        """Delete a file or folder."""

    def delete_items(self, items: Sequence[WopanItem]) -> None:
        """Delete one or more files or folders in a single request."""

    def move_item(self, item: WopanItem, target_parent_id: str) -> None:
        """Move a file or folder."""

    def move_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        """Move one or more files or folders in a single request."""

    def copy_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        """Copy one or more files or folders in a single request."""

    def set_download_event_callback(self, callback: DownloadEventCallback | None) -> None:
        """Attach the UI observer without exposing scheduler internals."""
        ...

    def submit_download(self, item: WopanItem, local_path: Path) -> str:
        """Queue one file download without exposing its URL to callers."""

    def pause_download(self, task_id: str) -> bool:
        """Pause one download task."""

    def resume_download(self, task_id: str) -> bool:
        """Resume one download task."""

    def cancel_download(self, task_id: str, *, cleanup: bool = False) -> bool:
        """Cancel one download task."""

    def recover_downloads(
        self, *, skip_task_ids: Iterable[str] = ()
    ) -> tuple[DownloadTaskRecord, ...]:
        """Restore persisted download tasks."""

    def download_records(self) -> tuple[DownloadTaskRecord, ...]:
        """Return persisted download records."""

    def upload_file(
        self,
        parent_id: str,
        local_path: Path,
        *,
        upload_name: str | None = None,
        progress_callback: UploadProgressCallback | None = None,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> WopanItem:
        """Upload one local file to a directory."""

    def recover_uploads(self) -> tuple[UploadTaskRecord, ...]:
        """Normalize persisted upload states and surface resumable rows."""

    def prepare_folder_upload(
        self,
        parent_id: str,
        local_root: Path,
        *,
        root_name: str | None = None,
        cancel_requested: Callable[[], bool] | None = None,
        merge: bool = False,
    ) -> FolderUploadJob:
        """Create the cloud directory tree for a local folder upload.

        With ``merge`` same-name directories reuse the existing cloud tree
        (server-side merge) instead of failing on a same-name root.
        """

    def get_cloud_usage(self, account_id: str) -> WopanCloudUsage:
        """Return cloud storage usage for the current account."""

    def list_recycle_items(self) -> list[WopanRecycleItem]:
        """Return recycle-bin entries."""

    def restore_recycle_items(self, delete_nos: Sequence[str]) -> None:
        """Restore recycle-bin entries to their original locations."""

    def purge_recycle_items(self, delete_nos: Sequence[str]) -> None:
        """Permanently delete recycle-bin entries."""

    def empty_recycle_bin(self) -> None:
        """Permanently delete every recycle-bin entry."""


def _merge_existing_item(items: dict[str, WopanItem], name: str) -> WopanItem | None:
    """Find a cloud sibling by local name, tolerating server truncation."""
    exact = items.get(name)
    if exact is not None:
        return exact
    return items.get(server_file_name(name))


def _server_name_taken(taken: set[str], name: str) -> bool:
    """Whether ``name`` collides with taken cloud names, truncation-aware."""
    return name in taken or server_file_name(name) in taken


def _mark_download_paused(state: DownloadTaskState) -> None:
    """Normalize a held download state without touching its parts."""
    state.status = "已暂停"
    state.error = ""


class FileBrowserService:
    """Application service that exposes WoPan file browsing through OpenWoPan models."""

    def __init__(
        self,
        client: WopanClient,
        http_client: httpx.Client | None = None,
        settings: AppSettings | None = None,
        download_store: DownloadTaskStore | None = None,
        download_event_callback: DownloadEventCallback | None = None,
        download_scheduler: DownloadScheduler | None = None,
        upload_store: UploadTaskStore | None = None,
        upload_event_callback: Callable[[UploadTaskEvent], None] | None = None,
        upload_engine: UploadEngine | None = None,
        account_id: str = "",
    ) -> None:
        self._client = client
        self._account_id = account_id
        self._settings = settings or AppSettings()
        self._download_store = download_store or DownloadTaskStore()
        # Progress/status events are coalesced before they reach the GUI:
        # one pending progress value per task, one global ~100 ms batch
        # cadence, status transitions delivered immediately and in order.
        self._event_lock = threading.Lock()
        self._download_event_sink: DownloadEventCallback | None = download_event_callback
        self._upload_event_sink: Callable[[UploadTaskEvent], None] | None = upload_event_callback
        self._event_versions: dict[tuple[str, str], int] = {}
        self._event_statuses: dict[tuple[str, str], str] = {}
        self._closed_directions: set[str] = set()
        self._progress_hub = ProgressHub(
            self._deliver_progress_batch,
            self._deliver_status,
        )
        self._download_scheduler = download_scheduler or DownloadScheduler(
            max_concurrent_downloads=self._settings.max_concurrent_downloads,
        )
        self._download_scheduler.set_event_callback(self._route_download_event)
        # None (legacy callers / tests) disables upload persistence;
        # the production factory injects a real store so uploads resume.
        self._upload_store = upload_store
        self._upload_engine = upload_engine or UploadEngine(
            execute=self._execute_upload,
            max_concurrent_uploads=self._settings.max_concurrent_uploads,
        )
        self._upload_engine.set_event_callback(self._route_upload_event)
        self._socket_registries: list[SocketRegistry] = []
        injected_registry = registry_for_client(http_client)
        if injected_registry is not None:
            self._socket_registries.append(injected_registry)
        protocol_registry = registry_for_client(getattr(client, "_http_client", None))
        if protocol_registry is not None and protocol_registry not in self._socket_registries:
            self._socket_registries.append(protocol_registry)
        if http_client is None:
            registry = SocketRegistry()
            self._socket_registries.append(registry)
            self._http_client = build_registered_http_client(
                registry,
                headers={"Origin": ORIGIN, "Referer": REFERER},
                follow_redirects=True,
                timeout=httpx.Timeout(connect=30.0, read=None, write=30.0, pool=30.0),
            )
        else:
            self._http_client = http_client
        # Session-wide id -> path chain cache for search-result location
        # resolution; GetDirectoryPath returns the full chain in one call and
        # the cache keeps repeated jumps into the same folder free. The root
        # entry mirrors the server naming ("个人云") observed in live chains.
        self._directory_path_cache: dict[str, list[tuple[str, str]]] = {
            ROOT_DIRECTORY_ID: [(ROOT_DIRECTORY_ID, "个人云")]
        }

    def resolve_directory_path(self, directory_id: str) -> list[tuple[str, str]]:
        """Resolve a directory id to its root-relative id/name path.

        Uses the single-request GetDirectoryPath endpoint and caches results
        per directory id.
        """
        if not directory_id:
            raise ValueError("directory_id must not be empty")
        cached = self._directory_path_cache.get(directory_id)
        if cached is not None:
            return list(cached)
        LOGGER.info("file_browser.resolve_directory_path.start directory_id=%s", directory_id)
        chain = self._call(lambda: self._client.get_directory_path(directory_id))
        self._directory_path_cache[directory_id] = chain
        LOGGER.info(
            "file_browser.resolve_directory_path.success directory_id=%s depth=%s",
            directory_id,
            len(chain),
        )
        return list(chain)

    def set_download_event_callback(self, callback: DownloadEventCallback | None) -> None:
        """Attach the UI observer without exposing scheduler internals."""
        with self._event_lock:
            self._download_event_sink = callback

    def set_upload_event_callback(self, callback: Callable[[UploadTaskEvent], None] | None) -> None:
        """Attach the upload observer without exposing engine internals."""
        with self._event_lock:
            self._upload_event_sink = callback

    def _record_event_position(self, direction: str, task_id: str, status: str) -> tuple[int, bool]:
        """Stamp one event with its per-task version and detect a status change."""
        key = (direction, task_id)
        with self._event_lock:
            changed = self._event_statuses.get(key) != status
            self._event_statuses[key] = status
            version = self._event_versions.get(key, 0) + 1
            self._event_versions[key] = version
        return version, changed

    def _route_download_event(self, event: DownloadTaskEvent) -> None:
        # No observer yet (headless service): skip the hub entirely instead of
        # starting its worker thread for values nobody will read.
        with self._event_lock:
            if self._download_event_sink is None:
                return
        version, changed = self._record_event_position(
            "download", event.task_id, event.status
        )
        terminal = event.status in TERMINAL_TRANSFER_STATUSES
        snapshot = ProgressSnapshot(
            direction="download",
            task_id=event.task_id,
            bytes_done=event.bytes_done,
            total_bytes=event.total_bytes,
            active_connections=event.active_connections,
            version=version,
            status=event.status,
            error=event.error,
            terminal=terminal,
            payload=event,
        )
        if changed:
            self._progress_hub.submit_status(snapshot)
        elif not terminal:
            self._progress_hub.submit_progress(snapshot)

    def _route_upload_event(self, event: UploadTaskEvent) -> None:
        with self._event_lock:
            if self._upload_event_sink is None:
                return
        version, changed = self._record_event_position(
            "upload", event.task_id, event.status
        )
        terminal = event.status in TERMINAL_TRANSFER_STATUSES
        snapshot = ProgressSnapshot(
            direction="upload",
            task_id=event.task_id,
            bytes_done=event.bytes_done,
            total_bytes=event.total_bytes or None,
            version=version,
            status=event.status,
            error=event.error,
            terminal=terminal,
            payload=event,
        )
        if changed:
            self._progress_hub.submit_status(snapshot)
        elif not terminal:
            self._progress_hub.submit_progress(snapshot)

    def _deliver_progress_batch(self, snapshots: list[ProgressSnapshot]) -> None:
        for snapshot in snapshots:
            self._deliver_event(snapshot)

    def _deliver_status(self, snapshot: ProgressSnapshot) -> None:
        self._deliver_event(snapshot)

    def _deliver_event(self, snapshot: ProgressSnapshot) -> None:
        payload = snapshot.payload
        if payload is None:
            return
        if snapshot.direction == "download":
            with self._event_lock:
                download_sink = self._download_event_sink
            if download_sink is not None:
                download_sink(cast(DownloadTaskEvent, payload))
            return
        with self._event_lock:
            upload_sink = self._upload_event_sink
        if upload_sink is not None:
            upload_sink(cast(UploadTaskEvent, payload))

    def submit_upload(
        self,
        parent_id: str,
        local_path: Path,
        upload_name: str | None = None,
        *,
        task_id: str | None = None,
    ) -> str:
        """Register one upload task and return its id.

        Submissions are deduplicated by upload target, not by task id: the
        window hands out a fresh row id per submission, so id-based dedupe
        would upload the same file twice. While the target's task is
        non-terminal its existing id is returned; after a terminal state a new
        submission is an explicit retry and runs again. ``task_id`` pins an
        existing row id (restored history rows) so events address that row.
        """
        if not parent_id:
            raise FileBrowserError("目标文件夹不能为空")
        if not local_path.name:
            raise FileBrowserError("上传文件名称不能为空")
        if not local_path.exists():
            raise FileBrowserError("本地文件不存在")
        if not local_path.is_file():
            raise FileBrowserError("只能上传文件")
        if upload_name is not None and not upload_name:
            raise FileBrowserError("上传文件名称不能为空")
        session_id = make_upload_task_id(
            parent_id, local_path, upload_name, account_id=self._account_id
        )
        spec = UploadTaskSpec(
            task_id=task_id or session_id,
            parent_id=parent_id,
            local_path=local_path,
            upload_name=upload_name,
            account_id=self._account_id,
            upload_task_id=session_id,
        )
        return self._upload_engine.submit(spec)

    def pause_upload(self, task_id: str) -> bool:
        """Pause one queued or executing upload task."""
        return self._upload_engine.pause(task_id)

    def resume_upload(self, task_id: str) -> bool:
        """Resume a paused upload task, requeueing failed ones."""
        return self._upload_engine.resume(task_id)

    def cancel_upload(self, task_id: str, *, cleanup: bool = True) -> bool:
        """Cancel one upload task; ``cleanup`` also drops its resume session.

        Without a worker (e.g. a paused task restored in a fresh process) the
        engine only forgets the in-memory registration, so the persisted
        ``UploadTaskStore`` session must be deleted here as well; otherwise the
        next start would recover the cancelled upload.
        """
        cancelled = self._upload_engine.cancel(task_id, cleanup=cleanup)
        if cleanup:
            self._discard_upload_session_for_task(task_id)
        return cancelled

    def remove_upload_task(self, task_id: str, *, timeout: float = 5.0) -> bool:
        """Remove one task whether or not it still owns a worker.

        Executing (paused included) tasks are cancelled and awaited before the
        registration and its resume session are dropped. Returns False when the
        worker did not exit in time; the registration is then kept so a late
        terminal event still reaches its row.
        """
        session_id = ""
        record_snapshot = None
        for snapshot in self._upload_engine.records():
            if snapshot.task_id == task_id:
                session_id = snapshot.spec.upload_task_id
                record_snapshot = snapshot
                break
        if self._upload_engine.has_worker(task_id):
            # Executing (paused included): cancel and wait under the caller's
            # timeout; engine.discard's own wait is not used here so the
            # service contract (timeout -> False) is honoured exactly.
            self._upload_engine.cancel(task_id, cleanup=True)
            if not self._upload_engine.wait_worker_exit(task_id, timeout):
                return False
        self._upload_engine.discard(task_id)
        if self._upload_store is not None:
            candidates = {session_id, task_id}
            if record_snapshot is not None:
                candidates.add(
                    make_upload_task_id(
                        record_snapshot.spec.parent_id,
                        record_snapshot.spec.local_path,
                        record_snapshot.spec.upload_name,
                        account_id=record_snapshot.spec.account_id,
                    )
                )
            for candidate in candidates:
                if candidate:
                    self._upload_store.delete(candidate)
        return task_id not in {record.task_id for record in self._upload_engine.records()}

    def _discard_upload_session_for_task(self, task_id: str) -> None:
        """Delete the persisted session belonging to one engine task id."""
        if self._upload_store is None:
            return
        session_id = ""
        for snapshot in self._upload_engine.records():
            if snapshot.task_id == task_id:
                session_id = snapshot.spec.upload_task_id
                break
        for candidate in {session_id, task_id}:
            if candidate:
                self._upload_store.delete(candidate)

    def discard_upload_task(self, task_id: str) -> bool:
        """Forget a non-executing upload registration so its id can be reused."""
        return self._upload_engine.discard(task_id) is not None

    def upload_records(self) -> tuple[UploadTaskSnapshot, ...]:
        """Return engine-owned upload snapshots in submission order."""
        return self._upload_engine.records()

    def active_worker_ids(self) -> tuple[str, ...]:
        """Upload task ids whose worker body is still alive."""
        return self._upload_engine.active_worker_ids()

    def shutdown_transfer_sockets(self) -> None:
        """Wake blocked upload POST / download range / HEAD reads."""
        for registry in self._socket_registries:
            registry.shutdown_all()

    def close_uploads(self, *, wait: bool = True) -> None:
        """Close the upload engine; executing tasks keep their sessions."""
        self._upload_engine.close(wait=False)
        self.shutdown_transfer_sockets()
        if wait:
            self._upload_engine.close(wait=True)
        self._close_hub_when_idle("upload", wait=wait)

    def _close_hub_when_idle(self, direction: str, *, wait: bool) -> None:
        """Stop the hub only once both transfer directions are closed."""
        with self._event_lock:
            self._closed_directions.add(direction)
            if len(self._closed_directions) < 2:
                return
        self._progress_hub.close(wait=wait)

    def submit_download(self, item: WopanItem, local_path: Path) -> str:
        """Resolve one file's download information and enqueue it."""
        download_id = self._validate_download(item, local_path)
        download_info = self._resolve_download_info(download_id)
        task_id = make_download_task_id(download_id, local_path)
        if self._download_store.load(task_id) is not None:
            task_id = f"{task_id}-{uuid.uuid4().hex}"
        task = self._build_download_task(
            task_id=task_id,
            file_name=item.name,
            local_path=local_path,
            download_id=download_id,
            url=download_info.url,
            expected_sha256=item.sha256,
        )
        try:
            return self._download_scheduler.submit(task)
        except ValueError:
            task_id = f"{task_id}-{uuid.uuid4().hex}"
            task = self._build_download_task(
                task_id=task_id,
                file_name=item.name,
                local_path=local_path,
                download_id=download_id,
                url=download_info.url,
                expected_sha256=item.sha256,
            )
            try:
                return self._download_scheduler.submit(task)
            except ValueError as exc:
                raise FileBrowserError("下载任务已存在") from exc

    def pause_download(self, task_id: str) -> bool:
        """Pause one queued or active download task."""
        return self._download_scheduler.pause(task_id)

    def resume_download(self, task_id: str) -> bool:
        """Resume one paused or failed download task."""
        return self._download_scheduler.resume(task_id)

    def cancel_download(self, task_id: str, *, cleanup: bool = False) -> bool:
        """Cancel one queued or active download task."""
        return self._download_scheduler.cancel(task_id, cleanup=cleanup)

    def recover_downloads(
        self, *, skip_task_ids: Iterable[str] = ()
    ) -> tuple[DownloadTaskRecord, ...]:
        """Resolve persisted download ids and requeue recoverable tasks."""
        skipped = frozenset(skip_task_ids)
        tasks: list[DownloadTaskInput] = []
        for state in self._download_store.load_all():
            if state.status in {"已完成", "已取消"}:
                continue
            held = state.task_id in skipped
            if held and state.status not in {"已暂停", "失败"}:
                # update() re-reads the latest part rows instead of saving the
                # load_all snapshot over a still-running old worker's writes.
                state = self._download_store.update(state.task_id, _mark_download_paused)
            if not state.download_id:
                if held:
                    continue
                state.status = "失败"
                state.error = "文件缺少下载标识，请刷新后重试"
                self._download_store.save(state)
                continue
            try:
                download_info = self._resolve_download_info(state.download_id)
            except FileBrowserError as exc:
                if held:
                    continue
                state.status = "失败"
                state.error = str(exc)
                self._download_store.save(state)
                continue
            tasks.append(
                self._build_download_task(
                    task_id=state.task_id,
                    file_name=state.file_name,
                    local_path=state.save_path,
                    download_id=state.download_id,
                    url=download_info.url,
                    expected_sha256=state.expected_sha256,
                )
            )
        self._download_scheduler.recover(tasks)
        return self.download_records()

    def wait_for_download_workers(self, timeout: float) -> tuple[str, ...]:
        """Request cooperative pause and wait up to ``timeout`` for workers."""
        self.close_downloads(wait=False)
        return self._download_scheduler.wait_for_active_tasks(timeout)

    def close_downloads(self, *, wait: bool = True) -> None:
        """Close the download scheduler and its worker pool."""
        self._download_scheduler.close(wait=False)
        if not self._upload_engine.active_worker_ids():
            self.shutdown_transfer_sockets()
        if wait:
            deadline = time.monotonic() + 5.0
            while (
                self._download_scheduler.active_task_ids()
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
        self._close_hub_when_idle("download", wait=wait)

    def close_event_hub(self, *, wait: bool = False) -> None:
        """Close the transfer event hub unconditionally (shutdown release)."""
        self._progress_hub.close(wait=wait)

    def has_active_transfers(self) -> bool:
        """Whether any download or upload execution is still running."""
        download_active = bool(self._download_scheduler.active_task_ids())
        upload_active = bool(self._upload_engine.active_worker_ids())
        return download_active or upload_active

    def _resolve_download_info(self, download_id: str) -> DownloadInfo:
        return self._call(lambda: self._client.get_download_info(download_id))

    def _build_download_task(
        self,
        *,
        task_id: str,
        file_name: str,
        local_path: Path,
        download_id: str,
        url: str,
        expected_sha256: str | None = None,
    ) -> DownloadTaskInput:
        def refresh_download_url() -> str:
            return self._call(lambda: self._client.get_download_info(download_id)).url

        return DownloadTaskInput(
            task_id=task_id,
            file_name=file_name,
            local_path=local_path,
            url=url,
            download_id=download_id,
            settings=self._settings,
            store=self._download_store,
            http_client=self._http_client,
            refresh_url=refresh_download_url,
            expected_sha256=expected_sha256,
        )

    @staticmethod
    def _validate_download(item: WopanItem, local_path: Path) -> str:
        if item.kind is not WopanItemKind.FILE:
            raise FileBrowserError("只能下载文件")
        if not local_path.name:
            raise FileBrowserError("保存路径不能为空")
        if not item.download_id:
            raise FileBrowserError("文件缺少下载标识，请刷新后重试")
        return item.download_id

    def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        """List a directory and map protocol authentication failures to UI state."""
        LOGGER.info("file_browser.list_directory.start parent_id=%s", parent_id)
        items = self._call(lambda: self._client.list_files(parent_id))
        LOGGER.info(
            "file_browser.list_directory.success parent_id=%s item_count=%s",
            parent_id,
            len(items),
        )
        return items

    def search_files(self, keyword: str, page_no: int = 1, page_size: int = 50) -> list[WopanItem]:
        """Search personal-space files and map authentication failures to UI state."""
        LOGGER.info(
            "file_browser.search_files.start keyword_length=%s page_no=%s page_size=%s",
            len(keyword),
            page_no,
            page_size,
        )
        items = self._call(lambda: self._client.search_files(keyword, page_no, page_size))
        LOGGER.info(
            "file_browser.search_files.success keyword_length=%s item_count=%s",
            len(keyword),
            len(items),
        )
        return items

    def create_folder(
        self, parent_id: str, name: str, *, reuse_existing: bool = False
    ) -> WopanItem:
        """Create a folder in a directory.

        ``reuse_existing`` lets the server merge into a same-name directory
        and return its id (upload-tree reuse) instead of reporting a
        conflict.
        """
        LOGGER.info(
            "file_browser.create_folder.start parent_id=%s name_length=%s reuse_existing=%s",
            parent_id,
            len(name),
            reuse_existing,
        )
        item = self._call(
            lambda: self._client.create_folder(parent_id, name, reuse_existing=reuse_existing)
        )
        LOGGER.info(
            "file_browser.create_folder.success parent_id=%s item_id=%s",
            parent_id,
            item.item_id,
        )
        return item

    def rename_item(self, item: WopanItem, new_name: str) -> None:
        """Rename a file or folder."""
        LOGGER.info("file_browser.rename_item.start item_id=%s kind=%s", item.item_id, item.kind)
        self._call(lambda: self._client.rename(item.item_id, new_name, item.kind, item.file_type))
        LOGGER.info("file_browser.rename_item.success item_id=%s kind=%s", item.item_id, item.kind)

    def delete_item(self, item: WopanItem) -> None:
        """Delete a file or folder."""
        self.delete_items([item])

    def delete_items(self, items: Sequence[WopanItem]) -> None:
        """Delete one or more files or folders in a single request."""
        LOGGER.info("file_browser.delete_items.start count=%s", len(items))
        self._call(lambda: self._client.delete_many([(item.item_id, item.kind) for item in items]))
        LOGGER.info("file_browser.delete_items.success count=%s", len(items))

    def move_item(self, item: WopanItem, target_parent_id: str) -> None:
        """Move a file or folder to another directory."""
        self.move_items([item], target_parent_id)

    def move_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        """Move one or more files or folders in a single request."""
        LOGGER.info(
            "file_browser.move_items.start count=%s target_parent_id=%s",
            len(items),
            target_parent_id,
        )
        self._call(
            lambda: self._client.move_many(
                [(item.item_id, item.kind) for item in items], target_parent_id
            )
        )
        LOGGER.info(
            "file_browser.move_items.success count=%s target_parent_id=%s",
            len(items),
            target_parent_id,
        )

    def copy_item(self, item: WopanItem, target_parent_id: str) -> None:
        """Copy a file or folder to another directory."""
        self.copy_items([item], target_parent_id)

    def copy_items(self, items: Sequence[WopanItem], target_parent_id: str) -> None:
        """Copy one or more files or folders in a single request."""
        LOGGER.info(
            "file_browser.copy_items.start count=%s target_parent_id=%s",
            len(items),
            target_parent_id,
        )
        self._call(
            lambda: self._client.copy_many(
                [(item.item_id, item.kind) for item in items], target_parent_id
            )
        )
        LOGGER.info(
            "file_browser.copy_items.success count=%s target_parent_id=%s",
            len(items),
            target_parent_id,
        )

    def upload_file(
        self,
        parent_id: str,
        local_path: Path,
        *,
        upload_name: str | None = None,
        progress_callback: UploadProgressCallback | None = None,
        cancel_requested: Callable[[], bool] | None = None,
        account_id: str | None = None,
    ) -> WopanItem:
        """Upload one local file to a directory, resuming a persisted session."""
        effective_account_id = self._account_id if account_id is None else account_id
        if not parent_id:
            raise FileBrowserError("目标文件夹不能为空")
        if not local_path.exists():
            raise FileBrowserError("本地文件不存在")
        if not local_path.is_file():
            raise FileBrowserError("只能上传文件")
        if cancel_requested is not None and cancel_requested():
            raise FileBrowserUploadCancelledError("上传已取消")
        if upload_name is not None and not upload_name:
            raise FileBrowserError("上传文件名称不能为空")

        LOGGER.info(
            "file_browser.upload_file.start parent_id=%s file_name_length=%s",
            parent_id,
            len(local_path.name),
        )
        store = self._upload_store
        resume: UploadResumeContext | None = None
        upload_task_id = ""
        skip_name_precheck = False
        if store is not None:
            try:
                stat_result = local_path.stat()
            except OSError as exc:
                LOGGER.warning(
                    "file_browser.upload_file.stat_failed error_type=%s",
                    type(exc).__name__,
                )
                raise FileBrowserError(f"无法读取本地文件：{exc}") from exc
            part_size, total_parts = resolve_upload_part_plan(
                stat_result.st_size, self._settings.upload_part_size_mb
            )
            upload_task_id = make_upload_task_id(
                parent_id, local_path, upload_name, account_id=effective_account_id
            )
            existing = store.load(upload_task_id)
            if existing is not None and _upload_state_reusable(
                existing,
                account_id=effective_account_id,
                parent_id=parent_id,
                file_size=stat_result.st_size,
                file_mtime=stat_result.st_mtime,
                part_size=part_size,
                total_parts=total_parts,
            ):
                completed_all = frozenset(existing.completed_indexes) == frozenset(
                    range(1, total_parts + 1)
                )
                if completed_all and existing.fid:
                    item = build_uploaded_file_item(
                        file_name=existing.file_name,
                        parent_id=parent_id,
                        file_size=existing.file_size,
                        fid=existing.fid,
                    )
                    store.delete(upload_task_id)
                    LOGGER.info(
                        "file_browser.upload_file.resume_complete parent_id=%s item_id=%s",
                        parent_id,
                        item.item_id,
                    )
                    return item
                skip_name_precheck = completed_all

        if not skip_name_precheck and upload_name is not None:
            if _server_name_taken(self._existing_names(parent_id), upload_name):
                raise FileBrowserError("上传目标已存在，请刷新后重试")
        if cancel_requested is not None and cancel_requested():
            raise FileBrowserUploadCancelledError("上传已取消")

        if store is not None:
            state = self._prepare_upload_state(
                store,
                task_id=upload_task_id,
                parent_id=parent_id,
                local_path=local_path,
                upload_name=upload_name,
                file_size=stat_result.st_size,
                file_mtime=stat_result.st_mtime,
                part_size=part_size,
                total_parts=total_parts,
                account_id=effective_account_id,
            )
            resume = UploadResumeContext(
                unique_id=state.unique_id,
                batch_no=state.batch_no,
                completed_indexes=frozenset(state.completed_indexes),
                known_fid=state.fid,
                on_part_result=self._make_upload_part_recorder(store, upload_task_id),
            )

        try:
            item = self._invoke_upload_client(
                parent_id,
                local_path,
                upload_name=upload_name,
                progress_callback=progress_callback,
                cancel_requested=cancel_requested,
                resume=resume,
            )
        except FileBrowserUploadCancelledError:
            # 「暂停中关闭」的退出不丢会话：cancel 回调携带 preserve_session
            # 标志（见 UploadControl.request_abandon），分片留给下次启动续传，
            # 会话状态归一为「已暂停」（was_active=False，重启后手动继续）；
            # 普通用户取消仍删除会话。
            if store is not None:
                if getattr(cancel_requested, "preserve_session", False):
                    try:
                        store.update(upload_task_id, _mark_upload_interrupted)
                    except KeyError:
                        # 会话已被并发清理（保留期清理竞态）：无可保留内容。
                        pass
                else:
                    store.delete(upload_task_id)
            raise
        except Exception as exc:
            if store is not None and self._should_restart_rejected_session(
                store, upload_task_id, resume=resume, error=exc
            ):
                # The server rejected the reused session outright (e.g. HTTP
                # 500 on the one remaining part, UAT 2026-10-06: retrying the
                # same session hits the same wall forever). Discard it and
                # re-upload the whole file once under a fresh session.
                item = self._restart_rejected_upload_session(
                    store,
                    upload_task_id,
                    parent_id=parent_id,
                    local_path=local_path,
                    upload_name=upload_name,
                    progress_callback=progress_callback,
                    cancel_requested=cancel_requested,
                    account_id=effective_account_id,
                )
                return item
            if store is not None:
                message = str(exc)
                try:
                    store.update(
                        upload_task_id,
                        lambda state: _mark_upload_failed(state, message),
                    )
                except KeyError:
                    LOGGER.debug("file_browser.upload_file.record_after_delete")
            raise
        if store is not None:
            store.delete(upload_task_id)
        LOGGER.info(
            "file_browser.upload_file.success parent_id=%s item_id=%s file_name_length=%s",
            parent_id,
            item.item_id,
            len(item.name),
        )
        return item

    def _invoke_upload_client(
        self,
        parent_id: str,
        local_path: Path,
        *,
        upload_name: str | None,
        progress_callback: UploadProgressCallback | None,
        cancel_requested: Callable[[], bool] | None,
        resume: UploadResumeContext | None,
    ) -> WopanItem:
        """Call the protocol client with the one upload signature it exposes."""
        kwargs: dict[str, object] = {
            "upload_part_size_mb": self._settings.upload_part_size_mb,
            "max_upload_threads": self._settings.max_upload_threads,
            "retry_max_attempts": self._settings.retry_max_attempts,
            "upload_name": upload_name,
            "quick_transfer": self._settings.enable_quick_transfer,
        }
        if progress_callback is not None:
            kwargs["progress_callback"] = progress_callback
        if cancel_requested is not None:
            kwargs["cancel_requested"] = cancel_requested
        if resume is not None:
            kwargs["resume"] = resume

        try:
            return self._call(
                lambda: self._client.upload_file(
                    parent_id,
                    local_path,
                    **kwargs,  # type: ignore[arg-type]
                )
            )
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            LOGGER.warning("file_browser.upload_file.http_status_error status=%s", status_code)
            raise FileBrowserError(f"HTTP {status_code}") from exc
        except httpx.HTTPError as exc:
            LOGGER.warning(
                "file_browser.upload_file.http_error error_type=%s",
                type(exc).__name__,
            )
            raise FileBrowserError("网络错误") from exc
        except OSError as exc:
            LOGGER.warning("file_browser.upload_file.read_error error=%s", exc)
            raise FileBrowserError(f"无法读取本地文件：{exc}") from exc

    def _prepare_upload_state(
        self,
        store: UploadTaskStore,
        *,
        task_id: str,
        parent_id: str,
        local_path: Path,
        upload_name: str | None,
        file_size: int,
        file_mtime: float,
        part_size: int,
        total_parts: int,
        account_id: str = "",
    ) -> UploadTaskState:
        """Reuse a persisted upload session or start a fresh one."""
        state = store.load(task_id)
        if state is not None and _upload_state_reusable(
            state,
            account_id=account_id,
            parent_id=parent_id,
            file_size=file_size,
            file_mtime=file_mtime,
            part_size=part_size,
            total_parts=total_parts,
        ):
            return store.update(task_id, _reset_upload_session)
        if state is not None:
            store.delete(task_id)
        fresh = _new_upload_state(
            task_id=task_id,
            parent_id=parent_id,
            local_path=local_path,
            upload_name=upload_name,
            file_size=file_size,
            file_mtime=file_mtime,
            part_size=part_size,
            total_parts=total_parts,
            account_id=account_id,
        )
        store.save(fresh)
        return fresh

    def _should_restart_rejected_session(
        self,
        store: UploadTaskStore,
        task_id: str,
        *,
        resume: UploadResumeContext | None,
        error: Exception,
    ) -> bool:
        """Whether a failed resume should be retried once with a fresh session.

        Only when the server rejected the REUSED session outright — an HTTP
        5xx from the upload endpoint with zero newly confirmed parts — is a
        full re-upload worthwhile; the same session would keep hitting the
        same wall (UAT 2026-10-06: last remaining part of a 130/131 session
        answered HTTP 500 on every retry). Mid-transfer network failures
        still keep their parts and follow the normal fail-then-resume path.
        """
        if resume is None or not resume.completed_indexes:
            return False
        cause = error.__cause__
        if not (
            isinstance(error, FileBrowserError)
            and isinstance(cause, httpx.HTTPStatusError)
            and 500 <= cause.response.status_code < 600
        ):
            return False
        state = store.load(task_id)
        if state is None:
            return False
        return frozenset(state.completed_indexes) == frozenset(resume.completed_indexes)

    def _restart_rejected_upload_session(
        self,
        store: UploadTaskStore,
        task_id: str,
        *,
        parent_id: str,
        local_path: Path,
        upload_name: str | None,
        progress_callback: UploadProgressCallback | None,
        cancel_requested: Callable[[], bool] | None,
        account_id: str = "",
    ) -> WopanItem:
        """Discard a server-rejected session and re-upload the file once."""
        LOGGER.warning(
            "file_browser.upload_file.session_rejected_restart parent_id=%s file_name_length=%s",
            parent_id,
            len(local_path.name),
        )
        # stat before delete: an unreadable file must keep the old session's
        # confirmed parts instead of losing them to an unwrapped OSError.
        try:
            stat_result = local_path.stat()
        except OSError as exc:
            LOGGER.warning(
                "file_browser.upload_file.restart_stat_failed error_type=%s",
                type(exc).__name__,
            )
            raise FileBrowserError(f"无法读取本地文件：{exc}") from exc
        store.delete(task_id)
        part_size, total_parts = resolve_upload_part_plan(
            stat_result.st_size, self._settings.upload_part_size_mb
        )
        fresh = _new_upload_state(
            task_id=task_id,
            parent_id=parent_id,
            local_path=local_path,
            upload_name=upload_name,
            file_size=stat_result.st_size,
            file_mtime=stat_result.st_mtime,
            part_size=part_size,
            total_parts=total_parts,
            account_id=account_id,
        )
        store.save(fresh)
        resume = UploadResumeContext(
            unique_id=fresh.unique_id,
            batch_no=fresh.batch_no,
            completed_indexes=frozenset(),
            known_fid="",
            on_part_result=self._make_upload_part_recorder(store, task_id),
        )
        try:
            item = self._invoke_upload_client(
                parent_id,
                local_path,
                upload_name=upload_name,
                progress_callback=progress_callback,
                cancel_requested=cancel_requested,
                resume=resume,
            )
        except FileBrowserUploadCancelledError:
            if getattr(cancel_requested, "preserve_session", False):
                try:
                    store.update(task_id, _mark_upload_interrupted)
                except KeyError:
                    pass
            else:
                store.delete(task_id)
            raise
        except Exception as exc:
            message = str(exc)
            try:
                store.update(task_id, lambda state: _mark_upload_failed(state, message))
            except KeyError:
                LOGGER.debug("file_browser.upload_file.record_after_delete")
            raise
        store.delete(task_id)
        LOGGER.info(
            "file_browser.upload_file.success parent_id=%s item_id=%s file_name_length=%s",
            parent_id,
            item.item_id,
            len(item.name),
        )
        return item

    def _make_upload_part_recorder(
        self, store: UploadTaskStore, task_id: str
    ) -> Callable[[int, str], None]:
        """Record each confirmed part under the store lock (worker-thread safe)."""

        def record_part_result(part_index: int, fid: str) -> None:
            try:
                store.update(
                    task_id,
                    lambda state: _record_upload_part(state, part_index, fid),
                )
            except KeyError:
                LOGGER.debug(
                    "file_browser.upload_file.record_after_delete part_index=%s",
                    part_index,
                )

        return record_part_result

    def _execute_upload(
        self,
        spec: UploadTaskSpec,
        control: UploadControl,
        progress_callback: UploadProgressCallback,
    ) -> WopanItem:
        """Engine executor: run one blocking upload under its control hook."""
        try:
            return self.upload_file(
                spec.parent_id,
                spec.local_path,
                upload_name=spec.upload_name,
                progress_callback=progress_callback,
                cancel_requested=control.cancel_hook,
                account_id=spec.account_id,
            )
        except FileBrowserLoginRequiredError as exc:
            raise UploadLoginRequiredError(str(exc)) from exc

    def recover_uploads(self) -> tuple[UploadTaskRecord, ...]:
        """Normalize persisted upload states after an application restart."""
        store = self._upload_store
        if store is None:
            return ()
        records: list[UploadTaskRecord] = []
        for state in store.load_all():
            if state.account_id != self._account_id:
                # Another account's session stays on disk untouched; it is
                # recovered only when that account signs in again.
                continue
            if state.status == "已完成" or not state.local_path.exists():
                store.delete(state.task_id)
                continue
            was_active = state.status == "进行中"
            try:
                if was_active:
                    # 只有「进行中」是被打断的；「失败」保留原状态与错误
                    # 原因（重试语义不变），「已暂停」本就是用户意图。
                    updated = store.update(state.task_id, _mark_upload_interrupted)
                else:
                    updated = state
            except KeyError:
                # The session was deleted concurrently (retention purge racing
                # this recovery loop); nothing left to recover for it.
                continue
            record = _upload_state_record(updated)
            records.append(replace(record, was_active=was_active))
        # Register the recovered sessions with the engine as paused rows so
        # pause/resume/cancel work without a window; nothing runs until the
        # user resumes (or the window auto-resumes was_active rows).
        self._upload_engine.recover(
            UploadTaskSpec(
                task_id=record.task_id,
                parent_id=record.target_parent_id,
                local_path=record.local_path,
                upload_name=record.upload_name,
                account_id=self._account_id,
                upload_task_id=record.task_id,
            )
            for record in records
        )
        return tuple(records)

    def discard_upload_sessions(self, task_ids: Sequence[str]) -> None:
        """Delete persisted upload session states by task id.

        Used by the startup retention purge: dropping a terminal transfer
        record must also drop its session state, otherwise the next restart
        would resurrect the record row. A no-op without an injected store.
        """
        store = self._upload_store
        if store is None:
            return
        for task_id in task_ids:
            if task_id:
                store.delete(task_id)

    def prepare_folder_upload(
        self,
        parent_id: str,
        local_root: Path,
        *,
        root_name: str | None = None,
        cancel_requested: Callable[[], bool] | None = None,
        merge: bool = False,
    ) -> FolderUploadJob:
        """Create the cloud directory tree for a local folder upload.

        Creates every directory (root first, parent before child, empty dirs
        included), deduplicates every cloud name against existing siblings,
        and returns the per-file upload plan. On any failure the whole
        preparation fails without partial results; directories already
        created stay on the cloud (no rollback).

        ``merge`` continues into an existing tree instead of duplicating it:
        directories (root included) are merged server-side — one
        ``CreateDirectory`` per folder with ``isCouldRepeat="1"``, the
        server returning the existing same-name directory's id (code 130007
        included) or creating it — so no parent directory is pre-listed and
        no name is compared client-side; the server's stored names (long
        names truncated) are the single source of truth. Same-name
        same-size files are then treated as already uploaded and skipped;
        only the missing files are planned. A same-name *file* blocking a
        directory name is expected to fail the server request instead of
        silently renaming (edge not yet observed on the real server).
        """
        if not parent_id:
            raise FileBrowserError("目标文件夹不能为空")
        if not local_root.name:
            raise FileBrowserError("上传文件夹不能为空")
        if cancel_requested is not None and cancel_requested():
            raise FileBrowserUploadCancelledError("上传已取消")
        LOGGER.info(
            "file_browser.prepare_folder_upload.start parent_id=%s root_name_length=%s",
            parent_id,
            len(local_root.name),
        )
        try:
            plan = scan_folder_tree(local_root)
        except (OSError, ValueError) as exc:
            LOGGER.warning(
                "file_browser.prepare_folder_upload.scan_failed errno=%s error_type=%s",
                getattr(exc, "errno", None),
                type(exc).__name__,
            )
            raise FileBrowserError(f"扫描本地文件夹失败：{exc}") from exc

        try:
            if cancel_requested is not None and cancel_requested():
                raise FileBrowserUploadCancelledError("上传已取消")
            requested_root = root_name if root_name is not None else plan.root_name
            if not requested_root:
                raise FileBrowserError("上传文件夹名称不能为空")
            if merge:
                # 合并模式：根目录交给服务端合并（isCouldRepeat，同名返回
                # 已有 id），不预列父目录、不按名字猜测——服务端存储名
                # （含长名截断）是唯一事实。
                root_item = self.create_folder(parent_id, requested_root, reuse_existing=True)
                resolved_root_name = requested_root
            else:
                existing_root_names = set(self._existing_items(parent_id))
                if root_name is not None and _server_name_taken(existing_root_names, root_name):
                    raise FileBrowserError("上传目标已存在，请刷新后重试")
                resolved_root_name = (
                    root_name
                    if root_name is not None
                    else next_available_name(plan.root_name, existing_root_names)
                )
                if cancel_requested is not None and cancel_requested():
                    raise FileBrowserUploadCancelledError("上传已取消")
                root_item = self.create_folder(parent_id, resolved_root_name)
            dir_ids = {"": root_item.item_id}
            used_names: dict[str, set[str]] = {}
            cloud_items: dict[str, dict[str, WopanItem]] = {}

            def cloud_items_for(rel_dir: str) -> dict[str, WopanItem]:
                """One listing per directory serves both name-dedup and merge."""
                if rel_dir not in cloud_items:
                    cloud_items[rel_dir] = self._existing_items(dir_ids[rel_dir])
                return cloud_items[rel_dir]

            def taken_names(rel_dir: str) -> set[str]:
                if rel_dir not in used_names:
                    used_names[rel_dir] = set(cloud_items_for(rel_dir))
                return used_names[rel_dir]

            for rel_path in plan.folders:
                if cancel_requested is not None and cancel_requested():
                    raise FileBrowserUploadCancelledError("上传已取消")
                rel_parent, _, local_name = rel_path.rpartition("/")
                if merge:
                    # 合并模式：子目录同样交给服务端合并，客户端不做名字
                    # 预判，也不为没有文件的目录浪费一次列目录请求。
                    merged = self.create_folder(
                        dir_ids[rel_parent], local_name, reuse_existing=True
                    )
                    dir_ids[rel_path] = merged.item_id
                    continue
                parent_names = taken_names(rel_parent)
                if root_name is not None and _server_name_taken(parent_names, local_name):
                    raise FileBrowserError("上传目标已存在，请刷新后重试")
                folder_name = next_available_name(local_name, parent_names)
                if cancel_requested is not None and cancel_requested():
                    raise FileBrowserUploadCancelledError("上传已取消")
                created = self.create_folder(dir_ids[rel_parent], folder_name)
                parent_names.add(server_file_name(folder_name))
                dir_ids[rel_path] = created.item_id

            planned_files: list[PlannedUploadFile] = []
            for planned in plan.files:
                if cancel_requested is not None and cancel_requested():
                    raise FileBrowserUploadCancelledError("上传已取消")
                names = taken_names(planned.rel_dir)
                existing = (
                    _merge_existing_item(cloud_items_for(planned.rel_dir), planned.name)
                    if merge
                    else None
                )
                if (
                    merge
                    and existing is not None
                    and existing.kind is WopanItemKind.FILE
                    and existing.size == planned.size
                ):
                    # 合并模式：同名同大小视为已上传完成，跳过（名字按服务端
                    # 存储形态匹配，长名文件上传后被截断存储，仍能识别为已存在）。
                    names.add(server_file_name(planned.name))
                    continue
                if root_name is not None and _server_name_taken(names, planned.name) and not merge:
                    raise FileBrowserError("上传目标已存在，请刷新后重试")
                upload_name = next_available_name(planned.name, names)
                names.add(server_file_name(upload_name))
                planned_files.append(
                    PlannedUploadFile(
                        local_path=planned.local_path,
                        target_dir_id=dir_ids[planned.rel_dir],
                        name=upload_name,
                        size=planned.size,
                    )
                )
        except FileBrowserLoginRequiredError:
            raise
        except FileBrowserUploadCancelledError:
            raise
        except FileBrowserError as exc:
            LOGGER.warning(
                "file_browser.prepare_folder_upload.failed error_type=%s",
                type(exc).__name__,
            )
            raise FileBrowserError(f"创建目录失败：{exc}") from exc

        if cancel_requested is not None and cancel_requested():
            raise FileBrowserUploadCancelledError("上传已取消")
        total_bytes = sum(planned.size for planned in planned_files)
        LOGGER.info(
            "file_browser.prepare_folder_upload.success parent_id=%s folder_count=%s "
            "file_count=%s total_bytes=%s",
            parent_id,
            len(plan.folders),
            len(planned_files),
            total_bytes,
        )
        return FolderUploadJob(
            root_item_id=root_item.item_id,
            root_name=resolved_root_name,
            files=tuple(planned_files),
            total_bytes=total_bytes,
        )

    def _existing_names(self, directory_id: str) -> set[str]:
        return {item.name for item in self.list_directory(directory_id)}

    def _existing_items(self, directory_id: str) -> dict[str, WopanItem]:
        """Map one cloud directory's entries by name (merge-mode lookups)."""
        return {item.name: item for item in self.list_directory(directory_id)}

    def estimate_merge_uploads(
        self,
        parent_id: str,
        local_root: Path,
        root_name: str | None = None,
    ) -> MergeUploadEstimate:
        """Read-only estimate of what merging ``local_root`` would add.

        文件跳过判定与 prepare_folder_upload 的 merge 分支同源：同名同大小
        文件视为已上传；本地独有的子树整树计为新增。目录以存储名比对判定
        （估算无法触发服务端合并）——服务端对同名目录返回同一个 id（130007
        契约），存储名在同一父目录内唯一，所以名字走到的一定是 prepare 实际
        合并进的目录。不创建任何云端内容，只做列表读取；同名根目录不存在
        时全量新增。
        """
        plan = scan_folder_tree(local_root)
        requested_root = root_name if root_name is not None else plan.root_name
        root_existing = _merge_existing_item(self._existing_items(parent_id), requested_root)
        if root_existing is None or root_existing.kind is not WopanItemKind.FOLDER:
            return MergeUploadEstimate(files_to_upload=len(plan.files), files_skipped=0)

        # rel_dir -> 云端目录 id；None 表示云端没有对应目录（整棵子树全量）。
        dir_ids: dict[str, str | None] = {"": root_existing.item_id}
        cloud_items: dict[str, dict[str, WopanItem]] = {}

        def items_for(rel_dir: str) -> dict[str, WopanItem] | None:
            dir_id = dir_ids.get(rel_dir)
            if dir_id is None:
                return None
            if rel_dir not in cloud_items:
                cloud_items[rel_dir] = self._existing_items(dir_id)
            return cloud_items[rel_dir]

        for rel_path in plan.folders:  # 父目录先于子目录（scan 保证）
            rel_parent, _, local_name = rel_path.rpartition("/")
            items = items_for(rel_parent)
            existing = _merge_existing_item(items, local_name) if items is not None else None
            if existing is not None and existing.kind is WopanItemKind.FOLDER:
                dir_ids[rel_path] = existing.item_id
            else:
                dir_ids[rel_path] = None

        files_to_upload = 0
        files_skipped = 0
        for planned in plan.files:
            items = items_for(planned.rel_dir)
            existing = _merge_existing_item(items, planned.name) if items is not None else None
            if (
                existing is not None
                and existing.kind is WopanItemKind.FILE
                and existing.size == planned.size
            ):
                files_skipped += 1
            else:
                files_to_upload += 1
        return MergeUploadEstimate(files_to_upload=files_to_upload, files_skipped=files_skipped)

    def get_cloud_usage(self, account_id: str) -> WopanCloudUsage:
        """Return cloud storage usage for the current account."""
        LOGGER.info("file_browser.get_cloud_usage.start account_id_present=%s", bool(account_id))
        usage = self._call(lambda: self._client.query_cloud_usage(account_id))
        LOGGER.info(
            "file_browser.get_cloud_usage.success used_bytes=%s total_bytes=%s",
            usage.used_bytes,
            usage.total_bytes,
        )
        return usage

    def list_recycle_items(self) -> list[WopanRecycleItem]:
        """List recycle-bin entries and map authentication failures to UI state."""
        LOGGER.info("file_browser.list_recycle_items.start")
        items = self._call(lambda: self._client.list_recycle_items())
        LOGGER.info("file_browser.list_recycle_items.success item_count=%s", len(items))
        return items

    def restore_recycle_items(self, delete_nos: Sequence[str]) -> None:
        """Restore one or more recycle-bin entries to their original locations."""
        LOGGER.info("file_browser.restore_recycle_items.start count=%s", len(delete_nos))
        self._call(lambda: self._client.restore_recycle_items(delete_nos))
        LOGGER.info("file_browser.restore_recycle_items.success count=%s", len(delete_nos))

    def purge_recycle_items(self, delete_nos: Sequence[str]) -> None:
        """Permanently delete one or more recycle-bin entries."""
        LOGGER.info("file_browser.purge_recycle_items.start count=%s", len(delete_nos))
        self._call(lambda: self._client.purge_recycle_items(delete_nos))
        LOGGER.info("file_browser.purge_recycle_items.success count=%s", len(delete_nos))

    def empty_recycle_bin(self) -> None:
        """Permanently delete every recycle-bin entry."""
        LOGGER.info("file_browser.empty_recycle_bin.start")
        self._call(lambda: self._client.empty_recycle_bin())
        LOGGER.info("file_browser.empty_recycle_bin.success")

    def _call[T](self, action: Callable[[], T]) -> T:
        """Map protocol errors to UI-facing file browser errors."""
        try:
            return action()
        except WopanAuthenticationError as exc:
            LOGGER.info("file_browser.login_required")
            raise FileBrowserLoginRequiredError("登录已过期，请重新登录") from exc
        except WopanUploadCancelledError as exc:
            raise FileBrowserUploadCancelledError("上传已取消") from exc
        except WopanError as exc:
            LOGGER.warning("file_browser.protocol_error error=%s", exc)
            raise FileBrowserError(str(exc)) from exc

    def update_settings(self, settings: AppSettings) -> None:
        """Apply updated transfer settings to future operations."""
        self._download_scheduler.set_max_concurrent_downloads(settings.max_concurrent_downloads)
        self._upload_engine.set_max_concurrent_uploads(settings.max_concurrent_uploads)
        self._settings = settings

    def download_records(self) -> tuple[DownloadTaskRecord, ...]:
        """Return persisted non-active download records."""
        return self._download_store.list_records()

    def remove_download_record(self, task_id: str) -> None:
        """Remove a paused or finished download and its temporary state."""
        if not self._download_scheduler.remove_record(task_id):
            self._download_store.delete(task_id)


def build_file_browser_service(
    cookie_header: str,
    settings: AppSettings | None = None,
    account_id: str = "",
) -> FileBrowserService:
    """Build a file browser service for a validated Cookie header and account."""
    registry = SocketRegistry()
    protocol_client = build_registered_http_client(
        registry,
        headers={"Origin": ORIGIN, "Referer": REFERER},
        follow_redirects=True,
        timeout=30.0,
    )
    transfer_client = build_registered_http_client(
        registry,
        headers={"Origin": ORIGIN, "Referer": REFERER},
        follow_redirects=True,
        timeout=httpx.Timeout(connect=30.0, read=None, write=30.0, pool=30.0),
    )
    return FileBrowserService(
        WopanClient(cookie_header, http_client=protocol_client),
        http_client=transfer_client,
        settings=settings,
        upload_store=UploadTaskStore(),
        account_id=account_id,
    )


def _upload_state_reusable(
    state: UploadTaskState,
    *,
    account_id: str,
    parent_id: str,
    file_size: int,
    file_mtime: float,
    part_size: int,
    total_parts: int,
) -> bool:
    """Return True when a persisted upload session still matches this upload."""
    return (
        state.account_id == account_id
        and state.status != "已完成"
        and state.parent_id == parent_id
        and state.file_size == file_size
        and state.file_mtime == file_mtime
        and state.part_size == part_size
        and state.total_parts == total_parts
        and time.time() - state.updated_at <= UPLOAD_SESSION_MAX_AGE_SECONDS
    )


def _reset_upload_session(state: UploadTaskState) -> None:
    """Mark a reused upload session as active again."""
    state.status = "进行中"
    state.error = ""


def _new_upload_state(
    *,
    task_id: str,
    parent_id: str,
    local_path: Path,
    upload_name: str | None,
    file_size: int,
    file_mtime: float,
    part_size: int,
    total_parts: int,
    account_id: str = "",
) -> UploadTaskState:
    """Build a fresh session with new server-side aggregation identifiers."""
    unique_id, batch_no = make_upload_session_keys()
    return UploadTaskState(
        task_id=task_id,
        file_name=upload_name if upload_name is not None else local_path.name,
        local_path=local_path,
        parent_id=parent_id,
        upload_name=upload_name,
        file_size=file_size,
        file_mtime=file_mtime,
        part_size=part_size,
        total_parts=total_parts,
        unique_id=unique_id,
        batch_no=batch_no,
        account_id=account_id,
    )


def _record_upload_part(state: UploadTaskState, part_index: int, fid: str) -> None:
    """Merge one confirmed part into the persisted upload state."""
    if part_index not in state.completed_indexes:
        state.completed_indexes = [*state.completed_indexes, part_index]
    if fid and not state.fid:
        state.fid = fid


def _mark_upload_failed(state: UploadTaskState, message: str) -> None:
    """Persist a failed upload while keeping its completed parts."""
    state.status = "失败"
    state.error = message


def _mark_upload_interrupted(state: UploadTaskState) -> None:
    """Normalize a state left behind by an interrupted application run.

    被打断 ≠ 出错：恢复语义是「已暂停」，续传由用户手动触发。
    """
    state.status = "已暂停"
    state.error = (
        f"应用中断，已暂停（已完成 {len(state.completed_indexes)}/{state.total_parts} 分片）"
    )


def _upload_state_record(state: UploadTaskState) -> UploadTaskRecord:
    """Project a persisted upload state onto the transfer-center record."""
    return UploadTaskRecord(
        task_id=state.task_id,
        name=state.file_name,
        local_path=state.local_path,
        target_parent_id=state.parent_id,
        status=state.status,
        completed_parts=len(state.completed_indexes),
        total_parts=state.total_parts,
        file_size=state.file_size,
        upload_name=state.upload_name,
        error=state.error,
        resumable=True,
    )
