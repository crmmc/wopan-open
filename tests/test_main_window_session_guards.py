"""T10 session-generation and closing guards on window event/callback slots."""

from __future__ import annotations

from PySide6.QtWidgets import QApplication

from openwopan.tasks.scheduler import DownloadTaskEvent
from openwopan.tasks.upload_types import UploadTaskEvent
from openwopan.ui.main_window import MainWindow


def test_receive_events_drops_stale_session_before_emitting(qapp: QApplication) -> None:
    window = MainWindow()
    download_seen: list[object] = []
    upload_seen: list[object] = []
    window._download_event_signal.connect(download_seen.append)
    window._upload_event_signal.connect(upload_seen.append)
    download_event = DownloadTaskEvent(task_id="d1", status="下载中")
    upload_event = UploadTaskEvent(task_id="u1", status="上传中")
    old_generation = window._event_session_generation
    window._tasks.begin_session()

    window._receive_download_event(download_event)
    window._receive_upload_event(upload_event)

    assert download_seen == []
    assert upload_seen == []
    assert old_generation != window._tasks.session

    window._event_session_generation = window._tasks.session
    window._receive_download_event(download_event)
    window._receive_upload_event(upload_event)

    assert download_seen == [(window._event_session_generation, download_event)]
    assert upload_seen == [(window._tasks.session, upload_event)]


def test_event_handlers_reject_stale_and_malformed_session_tuples(
    qapp: QApplication,
) -> None:
    window = MainWindow()
    window._closing = True
    status_before = window.status_message()
    download_event = DownloadTaskEvent(task_id="d1", status="下载中")
    upload_event = UploadTaskEvent(task_id="u1", status="上传中")
    session = window._tasks.session

    window._on_download_event((session, download_event))
    window._on_download_event((session + 1, download_event))
    window._on_download_event((session, "not-an-event"))
    window._on_download_event(("bad",))
    window._on_download_event("not-a-tuple")
    window._on_upload_event((session, upload_event))
    window._on_upload_event((session + 1, upload_event))
    window._on_upload_event((session, "not-an-event"))
    window._on_upload_event("not-a-tuple")

    assert window.status_message() == status_before


def test_closing_guards_drop_late_download_callbacks(qapp: QApplication) -> None:
    window = MainWindow()
    window._closing = True
    status_before = window.status_message()

    window._on_download_status_changed("已暂停")
    window._on_download_connections_changed(1, 2)
    window._on_download_succeeded("file.txt", "/tmp/file.txt")
    window._on_download_failed("boom")
    window._on_download_stopped("已暂停")
    window._on_download_login_required("expired")
    window._on_download_operation_login_required("expired")

    assert window.status_message() == status_before

    window._closing = False
    messages: list[str] = []
    window.login_required.connect(messages.append)
    window._on_download_operation_login_required("expired")

    assert messages == ["expired"]
    assert window.status_message() == "expired"
