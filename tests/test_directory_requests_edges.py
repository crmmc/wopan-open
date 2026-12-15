"""T08 directory request edges: waiting sharing, invalidation, callback isolation."""

from __future__ import annotations

import logging
from collections.abc import Callable

import pytest

import openwopan.app.directory_requests as directory_requests_module
from openwopan.app.directory_requests import DirectoryCoordinator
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


def _capture_scheduler(
    monkeypatch: pytest.MonkeyPatch,
) -> list[Callable[[], None]]:
    scheduled: list[Callable[[], None]] = []
    monkeypatch.setattr(
        directory_requests_module, "_start_background_thread", scheduled.append
    )
    return scheduled


def test_waiting_batch_is_shared_by_same_directory(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="openwopan.app.directory_requests")
    scheduled = _capture_scheduler(monkeypatch)
    calls: list[str] = []

    def list_directory(parent_id: str = ROOT_DIRECTORY_ID) -> list[WopanItem]:
        calls.append(parent_id)
        return [_item(f"i-{parent_id}", parent_id)]

    coordinator = DirectoryCoordinator(list_directory)
    responses: list[object] = []
    coordinator.request("A", seq=1, on_done=responses.append)  # type: ignore[arg-type]
    coordinator.request("B", seq=2, on_done=responses.append)  # type: ignore[arg-type]
    assert len(scheduled) == 2

    coordinator.request("C", seq=3, on_done=responses.append)  # type: ignore[arg-type]
    coordinator.request("C", seq=4, on_done=responses.append)  # type: ignore[arg-type]
    assert len(scheduled) == 2
    assert "directory_requests.waiting_shared parent_id=C" in caplog.text
    assert coordinator.busy("C")

    scheduled.pop(0)()
    assert len(scheduled) == 2
    scheduled.pop(0)()
    scheduled.pop(0)()

    assert not coordinator.busy()
    by_seq = {response.seq: response for response in responses}  # type: ignore[attr-defined]
    assert set(by_seq) == {1, 2, 3, 4}
    assert [item.item_id for item in by_seq[4].items] == ["i-C"]
    assert not by_seq[4].stale
    assert by_seq[3].stale is True
    assert calls.count("C") == 1


def test_begin_session_discards_waiting_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduled = _capture_scheduler(monkeypatch)
    coordinator = DirectoryCoordinator(lambda parent_id: [_item("x", parent_id)])
    responses: list[object] = []
    coordinator.request("A", seq=1, on_done=responses.append)  # type: ignore[arg-type]
    coordinator.request("B", seq=2, on_done=responses.append)  # type: ignore[arg-type]
    coordinator.request("C", seq=3, on_done=responses.append)  # type: ignore[arg-type]
    assert len(scheduled) == 2

    old_session = coordinator.session
    new_session = coordinator.begin_session()

    assert new_session != old_session
    assert not coordinator.busy("C")
    scheduled.pop(0)()
    scheduled.pop(0)()
    assert responses == []


def test_invalidate_empty_is_noop_and_invalidate_all_cancels_waiting(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="openwopan.app.directory_requests")
    scheduled = _capture_scheduler(monkeypatch)
    coordinator = DirectoryCoordinator(lambda parent_id: [_item("x", parent_id)])
    assert coordinator.remember("0", [_item("cached")]) is True

    coordinator.invalidate([])
    assert coordinator.version_of("0") == 0
    assert coordinator.peek("0") is not None

    responses: list[object] = []
    coordinator.request("A", seq=1, on_done=responses.append)  # type: ignore[arg-type]
    coordinator.request("B", seq=2, on_done=responses.append)  # type: ignore[arg-type]
    coordinator.request("C", seq=3, on_done=responses.append)  # type: ignore[arg-type]
    assert coordinator.busy("C")

    coordinator.invalidate_all()

    assert len(responses) == 1
    waiting_response = responses[0]
    assert waiting_response.seq == 3  # type: ignore[attr-defined]
    assert waiting_response.stale and not waiting_response.ok  # type: ignore[attr-defined]
    assert coordinator.peek("0") is None
    assert "directory_requests.invalidated_all count=4" in caplog.text

    while scheduled:
        scheduled.pop(0)()
    assert not coordinator.busy()
    assert len(responses) == 3
    assert all(response.stale for response in responses)  # type: ignore[attr-defined]


def test_remember_rejects_stale_version_and_busy_matches_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled = _capture_scheduler(monkeypatch)
    coordinator = DirectoryCoordinator(lambda parent_id: [_item("x", parent_id)])
    assert coordinator.remember("0", [_item("a")], version=0) is True
    coordinator.invalidate(["0"])

    assert coordinator.remember("0", [_item("b")], version=0) is False
    assert coordinator.peek("0") is None

    coordinator.request("A", seq=1, on_done=lambda _response: None)
    coordinator.request("B", seq=2, on_done=lambda _response: None)
    coordinator.request("C", seq=3, on_done=lambda _response: None)
    assert coordinator.busy("A") is True
    assert coordinator.busy("C") is True
    assert coordinator.busy("Z") is False

    while scheduled:
        scheduled.pop(0)()
    assert not coordinator.busy()


def test_callback_starting_new_session_skips_remaining_waiters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled = _capture_scheduler(monkeypatch)
    coordinator = DirectoryCoordinator(lambda parent_id: [_item("shared", parent_id)])
    first_received: list[object] = []
    second_received: list[object] = []

    def finish_first(response: object) -> None:
        first_received.append(response)
        coordinator.begin_session()

    coordinator.request("dir", seq=1, on_done=finish_first)
    coordinator.request("dir", seq=2, on_done=second_received.append)  # type: ignore[arg-type]
    assert len(scheduled) == 1

    scheduled[0]()

    assert len(first_received) == 1
    assert first_received[0].seq == 1  # type: ignore[attr-defined]
    assert first_received[0].session != coordinator.session  # type: ignore[attr-defined]
    assert second_received == []


def test_failing_waiter_callback_logs_and_other_waiter_still_receives(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR, logger="openwopan.app.directory_requests")
    scheduled = _capture_scheduler(monkeypatch)
    coordinator = DirectoryCoordinator(lambda parent_id: [_item("shared", parent_id)])
    delivered: list[object] = []

    def broken(_response: object) -> None:
        raise RuntimeError("callback boom")

    coordinator.request("dir", seq=1, on_done=broken)
    coordinator.request("dir", seq=2, on_done=delivered.append)  # type: ignore[arg-type]
    assert len(scheduled) == 1

    scheduled[0]()

    assert len(delivered) == 1
    assert delivered[0].seq == 2  # type: ignore[attr-defined]
    assert "directory_requests.callback_failed" in caplog.text
