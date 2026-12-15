"""T07 AC1: coalesced file-page refresh after upload successes.

One refresh per upload success cost 0.2-0.5 s of file-table rebuild; a
1 000-file batch froze the GUI for tens of seconds. The window now refreshes
once when the batch drains, once per quiet window while it runs, and once
more when a success lands during an in-flight refresh. These tests cover the
single upload, a small batch, the in-flight race, and close-during-success.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from openwopan.app.directory_requests import DirectoryResponse
from openwopan.app.file_browser import FileBrowserError
from openwopan.tasks.transfer_record import TransferRecord
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanItem, WopanItemKind


@pytest.fixture(autouse=True)
def _sync_threads(sync_threads: None) -> None:
    """Run refresh workers synchronously so assertions see the final page."""


def _window(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> tuple[MainWindow, list[object], object]:
    from test_main_window_workers import WorkerFileBrowser

    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    calls: list[object] = []
    original = window.refresh_current_directory

    def counting(after=None, *, force: bool = False):
        calls.append(after)
        return original(after, force=force)

    monkeypatch.setattr(window, "refresh_current_directory", counting)
    return window, calls, browser


def _publish(browser: object, item: WopanItem) -> None:
    """The server listing contains the file once its upload succeeded."""
    listings = browser.items_by_parent  # type: ignore[attr-defined]
    listings["0"] = [*listings.get("0", []), item]


def _upload_record(window: MainWindow, path: Path) -> str:
    record = TransferRecord(
        task_id=f"up-{path.name}",
        direction="upload",
        name=path.name,
        size=path.stat().st_size,
        target_path=path,
        status="上传中",
        upload_retryable=True,
    )
    window.transfer_interface.add_upload_record(record)
    return record.task_id


def _uploaded_item(name: str) -> WopanItem:
    return WopanItem(
        item_id=f"fid-{name}",
        name=name,
        kind=WopanItemKind.FILE,
        parent_id="0",
        download_id=f"fid-{name}",
        size=1,
    )


def test_single_upload_success_refreshes_once(
    qapp: QApplication, monkeypatch, tmp_path: Path
) -> None:
    window, calls, browser = _window(qapp, monkeypatch)
    path = tmp_path / "single.txt"
    path.write_bytes(b"x")
    task_id = _upload_record(window, path)
    _publish(browser, _uploaded_item("single.txt"))

    window._on_upload_succeeded(_uploaded_item("single.txt"), task_id=task_id)

    assert len(calls) == 1
    assert "single.txt" in [item.name for item in window.displayed_items()]


def test_batch_success_refreshes_once_and_shows_all(
    qapp: QApplication, monkeypatch, tmp_path: Path
) -> None:
    window, calls, browser = _window(qapp, monkeypatch)
    names = ["a.txt", "b.txt", "c.txt"]
    for name in names:
        path = tmp_path / name
        path.write_bytes(b"x")
        _upload_record(window, path)
        _publish(browser, _uploaded_item(name))
        window._track_enqueued_upload(f"up-{name}")

    for name in names:
        window._on_upload_succeeded(_uploaded_item(name), task_id=f"up-{name}")
    # Batch drained: one refresh carrying all three reports.
    window._run_upload_refresh_now()

    assert len(calls) == 1
    shown = [item.name for item in window.displayed_items()]
    assert all(name in shown for name in names)


def test_success_during_inflight_refresh_runs_once_more(
    qapp: QApplication, monkeypatch, tmp_path: Path
) -> None:
    window, calls, browser = _window(qapp, monkeypatch)
    for name in ("first.txt", "second.txt"):
        path = tmp_path / name
        path.write_bytes(b"x")
        _upload_record(window, path)
        _publish(browser, _uploaded_item(name))

    # Mark one directory response as outstanding: the success must be
    # deferred, then run once when that response finishes.
    outstanding = (window._directory_session, window._nav_seq + 1)
    window._pending_directory_responses.add(outstanding)
    window._on_upload_succeeded(_uploaded_item("first.txt"), task_id="up-first.txt")
    window._on_upload_succeeded(_uploaded_item("second.txt"), task_id="up-second.txt")
    assert calls == []
    assert window._upload_refresh_pending is True

    window._pending_directory_responses.discard(outstanding)
    window._maybe_replay_upload_refresh()
    qapp.processEvents()

    assert len(calls) == 1
    shown = [item.name for item in window.displayed_items()]
    assert "first.txt" in shown and "second.txt" in shown


def test_success_while_closing_does_not_refresh(
    qapp: QApplication, monkeypatch, tmp_path: Path
) -> None:
    window, calls, _browser = _window(qapp, monkeypatch)
    path = tmp_path / "late.txt"
    path.write_bytes(b"x")
    task_id = _upload_record(window, path)
    window._closing = True

    window._on_upload_succeeded(_uploaded_item("late.txt"), task_id=task_id)
    window._run_upload_refresh_now()

    assert calls == []
    assert window._pending_upload_visibility == []


def test_refresh_failure_drops_pending_reports_without_retry(
    qapp: QApplication, monkeypatch, tmp_path: Path
) -> None:
    window, calls, _browser = _window(qapp, monkeypatch)
    path = tmp_path / "lost.txt"
    path.write_bytes(b"x")
    task_id = _upload_record(window, path)

    outstanding = (window._directory_session, window._nav_seq)
    window._pending_directory_responses.add(outstanding)
    window._on_upload_succeeded(_uploaded_item("lost.txt"), task_id=task_id)
    assert window._pending_upload_visibility
    assert window._upload_refresh_pending is True

    window._on_directory_response(
        DirectoryResponse(
            session=window._directory_session,
            parent_id=ROOT_DIRECTORY_ID,
            seq=window._nav_seq,
            ok=False,
            error=FileBrowserError("boom"),
        )
    )
    qapp.processEvents()

    assert window._pending_upload_visibility == []
    assert window._upload_refresh_pending is False
    assert calls == []
