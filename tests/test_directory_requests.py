"""T08 AC1: directory request coordination (versioned cache, bounded reads)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from openwopan.app.directory_requests import DirectoryCoordinator
from openwopan.app.file_browser import FileBrowserError
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanItem, WopanItemKind


def _item(item_id: str, parent_id: str = ROOT_DIRECTORY_ID) -> WopanItem:
    return WopanItem(
        item_id=item_id,
        name=f"{item_id}.txt",
        kind=WopanItemKind.FILE,
        parent_id=parent_id,
        download_id=f"fid-{item_id}",
        size=1,
    )


class _ListingBrowser:
    def __init__(self, list_directory: Callable[[str], list[WopanItem]]) -> None:
        self.list_directory = list_directory


def _pump_until(qapp: QApplication, predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    qapp.processEvents()
    return predicate()


def test_out_of_order_navigation_shows_only_latest_target(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    starts = {key: threading.Event() for key in ("A", "B", "C")}
    releases = {key: threading.Event() for key in ("A", "B", "C")}
    calls: list[str] = []

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        calls.append(parent_id)
        starts[parent_id].set()
        assert releases[parent_id].wait(5)
        return [_item(f"item-{parent_id}", parent_id)]

    window = MainWindow(_ListingBrowser(list_directory))
    rendered: list[tuple[str, ...]] = []
    original_render = window._render_items

    def spy_render() -> None:
        rendered.append(tuple(item.item_id for item in window._items))
        original_render()

    monkeypatch.setattr(window, "_render_items", spy_render)

    window.open_tree_path(("A",), ("A",))
    assert starts["A"].wait(5)
    window.open_tree_path(("B",), ("B",))
    assert starts["B"].wait(5)
    window.open_tree_path(("C",), ("C",))
    # Bounded concurrency (2): C waits until one in-flight read completes.
    assert not starts["C"].is_set()
    releases["A"].set()  # frees a slot; A's queued response is stale
    assert starts["C"].wait(5)
    releases["C"].set()
    assert _pump_until(
        qapp, lambda: [item.item_id for item in window.displayed_items()] == ["item-C"]
    )
    releases["B"].set()
    assert _pump_until(qapp, lambda: not window.directory_busy())

    assert [item.item_id for item in window.displayed_items()] == ["item-C"]
    assert ("item-A",) not in rendered and ("item-B",) not in rendered
    assert rendered and rendered[-1] == ("item-C",)
    assert {name: calls.count(name) for name in ("A", "B", "C")} == {
        "A": 1,
        "B": 1,
        "C": 1,
    }


def test_same_directory_concurrent_requests_read_once() -> None:
    calls: list[str] = []
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    responses: list[Any] = []
    lock = threading.Lock()

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        calls.append(parent_id)
        started.set()
        assert release.wait(5)
        return [_item("shared", parent_id)]

    def on_done(response: Any) -> None:
        with lock:
            responses.append(response)
            if len(responses) == 2:
                done.set()

    coordinator = DirectoryCoordinator(list_directory)
    coordinator.request("dir", seq=1, on_done=on_done)
    assert started.wait(5)
    coordinator.request("dir", seq=2, on_done=on_done)
    assert calls == ["dir"]
    release.set()
    assert done.wait(5)

    by_seq = {response.seq: response for response in responses}
    assert set(by_seq) == {1, 2}
    assert calls == ["dir"]
    assert all(
        response.ok and [item.item_id for item in response.items] == ["shared"]
        for response in responses
    )
    assert not by_seq[2].stale and by_seq[1].stale


def test_force_refresh_after_mutation_never_renders_cached_old_value(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, sync_threads: None
) -> None:
    class _SwitchBrowser:
        def __init__(self) -> None:
            self.items = [_item("old")]
            self.calls: list[str] = []

        def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
            self.calls.append(parent_id)
            return list(self.items)

    browser = _SwitchBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    assert [item.item_id for item in window.displayed_items()] == ["old"]
    rendered: list[tuple[str, ...]] = []
    original_render = window._render_items

    def spy_render() -> None:
        rendered.append(tuple(item.item_id for item in window._items))
        original_render()

    monkeypatch.setattr(window, "_render_items", spy_render)
    browser.items = [_item("new")]
    coordinator = window._directory_requests
    assert coordinator is not None
    coordinator.invalidate_for_mutation([ROOT_DIRECTORY_ID])
    window.refresh_current_directory(force=True)

    assert rendered and all("old" not in snapshot for snapshot in rendered)
    assert [item.item_id for item in window.displayed_items()] == ["new"]
    assert browser.calls == [ROOT_DIRECTORY_ID, ROOT_DIRECTORY_ID]


def test_latest_waiting_target_replaces_older_waiter() -> None:
    starts = {key: threading.Event() for key in ("A", "B", "C", "D")}
    releases = {key: threading.Event() for key in ("A", "B", "C", "D")}
    calls = {key: 0 for key in ("A", "B", "C", "D")}
    lock = threading.Lock()
    active = peak = 0

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        nonlocal active, peak
        with lock:
            calls[parent_id] += 1
            active += 1
            peak = max(peak, active)
        starts[parent_id].set()
        try:
            assert releases[parent_id].wait(5)
        finally:
            with lock:
                active -= 1
        return [_item(parent_id, parent_id)]

    responses: dict[int, Any] = {}
    done = threading.Event()

    def on_done(response: Any) -> None:
        responses[response.seq] = response
        if len(responses) == 4:
            done.set()

    coordinator = DirectoryCoordinator(list_directory)
    coordinator.request("A", seq=1, on_done=on_done)
    coordinator.request("B", seq=2, on_done=on_done)
    assert starts["A"].wait(5) and starts["B"].wait(5)
    coordinator.request("C", seq=3, on_done=on_done)
    coordinator.request("D", seq=4, on_done=on_done)
    assert responses[3].stale and not responses[3].ok  # replaced waiter notified
    assert not starts["C"].is_set() and not starts["D"].is_set()
    releases["A"].set()
    assert starts["D"].wait(5)
    releases["B"].set()
    releases["D"].set()
    assert done.wait(5)
    assert calls == {"A": 1, "B": 1, "C": 0, "D": 1}
    assert peak <= 2
    assert responses[1].stale and responses[2].stale
    assert not responses[4].stale
    assert not coordinator.busy()


def test_failed_refresh_keeps_last_confirmed_listing_and_retries(
    qapp: QApplication, sync_threads: None
) -> None:
    class _ToggleBrowser:
        def __init__(self) -> None:
            self.items = [_item("old")]
            self.fail = False
            self.calls = 0

        def list_directory(self, parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
            self.calls += 1
            if self.fail:
                raise FileBrowserError("boom")
            return list(self.items)

    browser = _ToggleBrowser()
    window = MainWindow(browser)
    window.refresh_current_directory()
    assert [item.item_id for item in window.displayed_items()] == ["old"]

    browser.fail = True
    window.refresh_current_directory(force=True)
    assert [item.item_id for item in window.displayed_items()] == ["old"]
    assert window.status_message() == "加载失败：boom"
    assert window._pending_refresh_callbacks == {}

    browser.fail = False
    browser.items = [_item("recovered")]
    window.refresh_current_directory(force=True)
    assert [item.item_id for item in window.displayed_items()] == ["recovered"]
    assert browser.calls == 3


def test_old_session_response_after_detach_does_not_render(qapp: QApplication) -> None:
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        started.set()
        assert release.wait(5)
        finished.set()
        return [_item("old", parent_id)]

    window = MainWindow(_ListingBrowser(list_directory))
    window.refresh_current_directory()
    assert started.wait(5)

    window.detach_file_browser()
    assert window.displayed_items() == ()
    assert window.status_message() == "请先登录"
    release.set()
    assert finished.wait(5)
    qapp.processEvents()

    assert window.displayed_items() == ()
    assert window.status_message() == "请先登录"


def test_old_session_response_after_browser_swap_does_not_touch_new_session(
    qapp: QApplication,
) -> None:
    old_started, old_release, old_finished = threading.Event(), threading.Event(), threading.Event()

    def old_list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        old_started.set()
        assert old_release.wait(5)
        old_finished.set()
        return [_item("old", parent_id)]

    window = MainWindow(_ListingBrowser(old_list_directory))
    window.refresh_current_directory()
    assert old_started.wait(5)

    def new_list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        return [_item("new", parent_id)]

    window.set_file_browser(_ListingBrowser(new_list_directory))
    assert _pump_until(
        qapp, lambda: [item.item_id for item in window.displayed_items()] == ["new"]
    )
    old_release.set()
    assert old_finished.wait(5)
    qapp.processEvents()

    assert [item.item_id for item in window.displayed_items()] == ["new"]
    assert window.status_message() == "1 项 | 当前路径：/"
