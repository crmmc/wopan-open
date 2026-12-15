"""F1 regressions: directory daemon threads never touch a closed/old window."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

import shiboken6
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication

import openwopan.app.directory_requests as directory_requests_module
from openwopan.app.directory_requests import DirectoryCoordinator, DirectoryResponse
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import ROOT_DIRECTORY_ID
from openwopan.wopan.models import WopanItem, WopanItemKind


def _item(item_id: str) -> WopanItem:
    return WopanItem(
        item_id=item_id,
        name=f"{item_id}.txt",
        kind=WopanItemKind.FILE,
        parent_id=ROOT_DIRECTORY_ID,
        download_id=f"fid-{item_id}",
        size=1,
    )


class _ListingBrowser:
    def __init__(self, list_directory: Callable[[str], list[WopanItem]]) -> None:
        self.list_directory = list_directory


def _pump_until(
    qapp: QApplication, predicate: Callable[[], bool], timeout: float = 5.0
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    qapp.processEvents()
    return predicate()


def _spy_window() -> tuple[type[MainWindow], list[object]]:
    calls: list[object] = []

    class SpyWindow(MainWindow):
        def _on_directory_response(self, response: object) -> None:
            calls.append(response)
            super()._on_directory_response(response)

    return SpyWindow, calls


def _capture_threads(monkeypatch) -> list[threading.Thread]:
    threads: list[threading.Thread] = []

    def start(target: Callable[[], None]) -> None:
        thread = threading.Thread(target=target, daemon=True)
        threads.append(thread)
        thread.start()

    monkeypatch.setattr(directory_requests_module, "_start_background_thread", start)
    return threads


def test_begin_session_drops_old_in_flight_callback_and_cache(monkeypatch) -> None:
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls: list[object] = []
    threads = _capture_threads(monkeypatch)

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        started.set()
        assert release.wait(5)
        finished.set()
        return [_item("old")]

    coordinator = DirectoryCoordinator(list_directory)
    old_session = coordinator.session
    coordinator.request("dir", seq=1, on_done=calls.append)
    assert started.wait(5)

    new_session = coordinator.begin_session()
    assert not coordinator.is_current_session(old_session)
    assert coordinator.is_current_session(new_session)
    release.set()
    assert finished.wait(5)
    threads[0].join(5)

    assert not threads[0].is_alive()
    assert calls == []
    assert coordinator.peek("dir") is None
    assert coordinator.cached_directories() == ()


def test_destroyed_window_ignores_late_directory_response(
    qapp: QApplication, monkeypatch
) -> None:
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    threads = _capture_threads(monkeypatch)

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        started.set()
        assert release.wait(5)
        finished.set()
        return [_item("late")]

    SpyWindow, calls = _spy_window()
    window = SpyWindow(_ListingBrowser(list_directory))
    bridge = window._directory_bridge
    session = window._directory_session
    assert bridge is not None
    window.refresh_current_directory()
    assert started.wait(5)

    window.close()
    assert not bridge.active
    assert window._directory_bridge is None
    bridge.forward(
        DirectoryResponse(session=session, parent_id=ROOT_DIRECTORY_ID, seq=1, items=(_item("x"),))
    )
    qapp.processEvents()
    assert calls == []

    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    assert not shiboken6.isValid(window)

    release.set()
    assert finished.wait(5)
    threads[0].join(5)
    assert not threads[0].is_alive()
    qapp.processEvents()
    assert calls == []


def test_browser_swap_invalidates_old_response_bridge(
    qapp: QApplication, monkeypatch
) -> None:
    old_started, old_release, old_finished = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    threads = _capture_threads(monkeypatch)

    def old_list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        old_started.set()
        assert old_release.wait(5)
        old_finished.set()
        return [_item("old")]

    SpyWindow, calls = _spy_window()
    window = SpyWindow(_ListingBrowser(old_list_directory))
    old_bridge = window._directory_bridge
    old_session = window._directory_session
    assert old_bridge is not None
    window.refresh_current_directory()
    assert old_started.wait(5)
    old_thread = threads[0]

    def new_list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        return [_item("new")]

    window.set_file_browser(_ListingBrowser(new_list_directory))
    assert not old_bridge.active
    assert window._directory_bridge is not None
    assert window._directory_bridge is not old_bridge
    new_session = window._directory_session
    assert new_session != old_session
    assert _pump_until(
        qapp, lambda: [item.item_id for item in window.displayed_items()] == ["new"]
    )

    old_bridge.forward(
        DirectoryResponse(session=old_session, parent_id=ROOT_DIRECTORY_ID, seq=1)
    )
    old_release.set()
    assert old_finished.wait(5)
    old_thread.join(5)
    qapp.processEvents()

    assert calls and all(
        isinstance(entry, DirectoryResponse) and entry.session == new_session
        for entry in calls
    )
    assert [item.item_id for item in window.displayed_items()] == ["new"]


def test_detach_invalidates_old_response_bridge(
    qapp: QApplication, monkeypatch
) -> None:
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    threads = _capture_threads(monkeypatch)

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        started.set()
        assert release.wait(5)
        finished.set()
        return [_item("old")]

    SpyWindow, calls = _spy_window()
    window = SpyWindow(_ListingBrowser(list_directory))
    bridge = window._directory_bridge
    session = window._directory_session
    assert bridge is not None
    window.refresh_current_directory()
    assert started.wait(5)

    window.detach_file_browser()
    assert not bridge.active
    assert window._directory_bridge is None
    bridge.forward(
        DirectoryResponse(session=session, parent_id=ROOT_DIRECTORY_ID, seq=1)
    )
    release.set()
    assert finished.wait(5)
    threads[0].join(5)
    qapp.processEvents()

    assert calls == []
    assert window.displayed_items() == ()
    assert window.status_message() == "请先登录"
