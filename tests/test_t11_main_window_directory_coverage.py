"""T11 coverage gaps in MainWindow directory and file-operation flows."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication
from t11_coverage_helpers import clear_task_busy, info_bar_spy, set_task_busy
from test_main_window_workers import WorkerFileBrowser

import openwopan.ui.main_window as main_window_module
from openwopan.app.directory_requests import DirectoryResponse
from openwopan.ui.main_window import ROOT_DISPLAY_NAME, MainWindow
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanItem, WopanItemKind


@pytest.fixture(autouse=True)
def _sync_window_threads(sync_threads: None) -> None:
    """Run window worker tasks synchronously."""


def _item(item_id: str = "file-1") -> WopanItem:
    return WopanItem(
        item_id=item_id,
        name=f"{item_id}.txt",
        kind=WopanItemKind.FILE,
        parent_id=ROOT_DIRECTORY_ID,
        download_id=f"fid-{item_id}",
        size=1,
    )


def test_directory_bridge_ignores_missing_receiver_and_disconnects_once(
    qapp: QApplication,
) -> None:
    received: list[object] = []
    bridge = main_window_module._DirectoryResponseBridge(received.append)
    bridge._receiver = None

    bridge.forward("payload")
    assert received == []
    assert bridge.active is True

    bridge.disconnect_all()
    assert bridge.active is False
    bridge.disconnect_all()
    assert bridge.active is False


def test_invalidation_without_coordinator_is_noop(qapp: QApplication) -> None:
    window = MainWindow()
    assert window._directory_requests is None

    window._invalidate_directories(["folder-1", None])
    window._invalidate_all_directories()

    assert window._directory_requests is None


def test_directory_response_rejects_non_response_object(qapp: QApplication) -> None:
    window = MainWindow()
    marker = (window._directory_session, 1)
    window._pending_directory_responses.add(marker)

    window._on_directory_response(object())

    assert window._pending_directory_responses == {marker}


def test_directory_response_drops_stale_session(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window.refresh_current_directory()
    before = [item.item_id for item in window.displayed_items()]
    stale_session = window._directory_session + 1000
    seq = window._nav_seq + 10
    marker = (stale_session, seq)
    window._pending_directory_responses.add(marker)

    window._on_directory_response(
        DirectoryResponse(
            session=stale_session,
            parent_id=ROOT_DIRECTORY_ID,
            seq=seq,
            items=(_item("late"),),
        )
    )

    assert [item.item_id for item in window.displayed_items()] == before
    assert window._pending_directory_responses == set()


@pytest.mark.parametrize("ok", [True, False], ids=["ok", "error"])
def test_stale_directory_response_runs_pending_callback_only_when_ok(
    qapp: QApplication, ok: bool
) -> None:
    window = MainWindow(WorkerFileBrowser())
    calls: list[tuple[list[str], bool]] = []
    seq = window._nav_seq + 3
    window._pending_refresh_callbacks[seq] = (
        ROOT_DIRECTORY_ID,
        lambda items, still: calls.append(([item.item_id for item in items], still)),
    )
    window._pending_directory_responses.add((window._directory_session, seq))

    window._on_directory_response(
        DirectoryResponse(
            session=window._directory_session,
            parent_id=ROOT_DIRECTORY_ID,
            seq=seq,
            items=(_item("stale"),),
            ok=ok,
            stale=True,
        )
    )

    assert seq not in window._pending_refresh_callbacks
    assert calls == ([(["stale"], False)] if ok else [])


def test_maybe_replay_upload_refresh_defers_while_busy_and_clears(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window._upload_refresh_pending = True
    marker = (window._directory_session, 42)
    window._pending_directory_responses.add(marker)

    window._maybe_replay_upload_refresh()
    assert window._upload_refresh_pending is True

    window._pending_directory_responses.discard(marker)
    window._pending_upload_visibility = []
    window._maybe_replay_upload_refresh()

    assert window._upload_refresh_pending is False
    assert window._upload_refresh_timer is None


def test_sync_folder_tree_without_browser_returns(qapp: QApplication) -> None:
    window = MainWindow()

    window._sync_folder_tree()

    assert window._tasks.active_count() == 0
    assert window._tree_sync_session == 0
    assert window.file_interface.folder_tree.topLevelItemCount() == 0


def test_tree_sync_result_dropped_for_old_session(qapp: QApplication) -> None:
    window = MainWindow()
    window._tree_sync_session = 1
    window._directory_session = 2

    window._on_tree_sync_succeeded([])

    assert window.file_interface.folder_tree.topLevelItemCount() == 0


def test_tree_sync_success_renders_tree_without_coordinator(qapp: QApplication) -> None:
    window = MainWindow()

    window._on_tree_sync_succeeded([])

    tree = window.file_interface.folder_tree
    assert tree.topLevelItemCount() == 1
    assert tree.topLevelItem(0).text(0) == ROOT_DISPLAY_NAME
    assert tree.currentItem() is tree.topLevelItem(0)


def test_create_and_rename_skip_while_busy(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    names_before = [item.name for item in window.displayed_items()]
    set_task_busy(window, "create")

    with caplog.at_level(logging.DEBUG, logger=main_window_module.LOGGER.name):
        window.create_folder_with_name("Reports")
    assert [item.name for item in window.displayed_items()] == names_before
    assert "main_window.create_folder.skipped_busy" in caplog.text

    clear_task_busy(window, "create")
    set_task_busy(window, "rename")
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=main_window_module.LOGGER.name):
        window.rename_displayed_item(1, "renamed.txt")
    assert [item.name for item in window.displayed_items()] == names_before
    assert "main_window.rename.skipped_busy" in caplog.text


def test_upload_drop_queues_when_scan_busy(qapp: QApplication, tmp_path) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    set_task_busy(window, "upload_scan")
    dropped = tmp_path / "drop.bin"

    window.handle_upload_drop((dropped, dropped))

    assert window._upload_scan_pending == [((dropped,), ROOT_DIRECTORY_ID)]
    assert window.status_message() == "已排队待扫描"
    assert window._upload_scan_parent_id is None
    assert browser.requested_parent_ids == []


def test_upload_scan_success_ignored_when_closing(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window._closing = True
    window._upload_scan_parent_id = ROOT_DIRECTORY_ID
    status = window.status_message()

    window._on_upload_scan_succeeded(None)

    assert window.status_message() == status
    assert window._upload_scan_parent_id == ROOT_DIRECTORY_ID


def test_upload_scan_failure_reports_status_and_error(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = info_bar_spy(monkeypatch)
    window = MainWindow(WorkerFileBrowser())

    window._on_upload_scan_failed("boom")

    assert window.status_message() == "扫描上传内容失败：boom"
    assert calls == [("error", "扫描上传内容失败", "boom")]


def test_folder_upload_queues_when_prepare_busy(qapp: QApplication, tmp_path) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    local_root = tmp_path / "相册"
    local_root.mkdir()
    set_task_busy(window, "folder_upload")

    window.upload_folder_to_current_directory(
        local_root, root_name="相册", _conflict_checked=True
    )

    assert len(window._folder_prepare_pending) == 1
    pending = window._folder_prepare_pending[0]
    assert pending.local_path == local_root
    assert pending.parent_id == ROOT_DIRECTORY_ID
    assert pending.root_name == "相册"
    assert browser.prepared_uploads == []
    assert window.status_message() == "「相册」已加入上传队列"
    assert not window.transfer_interface.cancel_folder_prepare_button.isHidden()


def test_folder_batch_outcomes_counts_cancelled_snapshot(qapp: QApplication) -> None:
    class SnapshotBrowser(WorkerFileBrowser):
        def upload_records(self):
            return (
                SimpleNamespace(task_id="ok", status="已完成"),
                SimpleNamespace(task_id="bad", status="失败"),
                SimpleNamespace(task_id="cancel", status="已取消"),
            )

    window = MainWindow(SnapshotBrowser())

    assert window._folder_batch_outcomes({"ok", "bad", "cancel"}) == {
        "success": 1,
        "failure": 1,
        "cancel": 1,
    }


def test_transfer_check_skips_while_busy(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    requested_before = list(browser.requested_parent_ids)
    set_task_busy(window, "transfer_check")

    with caplog.at_level(logging.DEBUG, logger=main_window_module.LOGGER.name):
        window._check_transfer_conflicts((_item(),), "folder-1", "move")

    assert window._transfer_pending is None
    assert browser.requested_parent_ids == requested_before
    assert "main_window.transfer_check.skipped_busy" in caplog.text
