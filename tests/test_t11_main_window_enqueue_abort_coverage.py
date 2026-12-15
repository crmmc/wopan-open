"""T11 coverage gaps in the chunked upload enqueue abort branches."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication
from test_main_window_workers import WorkerFileBrowser

from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import ROOT_DIRECTORY_ID


@pytest.fixture(autouse=True)
def _sync_window_threads(sync_threads: None) -> None:
    """Run window worker tasks synchronously."""


def test_run_enqueue_chunk_aborts_without_pending_state(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())

    window._run_enqueue_chunk()

    assert window._enqueue_remaining is None
    assert window._enqueue_parent_id is None
    assert window._enqueue_resolution is None
    assert window._enqueue_chunk_active is False
    assert window.transfer_interface.upload_records == []


def test_run_enqueue_chunk_aborts_when_closing(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window._enqueue_remaining = []
    window._enqueue_parent_id = ROOT_DIRECTORY_ID
    window._enqueue_resolution = "copy"
    window._closing = True
    status = window.status_message()

    window._run_enqueue_chunk()

    assert window._enqueue_remaining is None
    assert window._enqueue_parent_id is None
    assert window._enqueue_resolution is None
    assert window.status_message() == status
    assert window.transfer_interface.upload_records == []


def test_run_enqueue_chunk_aborts_when_directory_changed(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())
    window._enqueue_remaining = []
    window._enqueue_parent_id = "other-directory"
    window._enqueue_resolution = "copy"
    assert window.current_directory_id() != "other-directory"

    window._run_enqueue_chunk()

    assert window._enqueue_remaining is None
    assert window._enqueue_parent_id is None
    assert window._enqueue_resolution is None
    assert window.status_message() == "目录已变化，请重新提交上传任务"
    assert window.transfer_interface.upload_records == []
