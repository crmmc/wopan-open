"""T11 coverage gaps in MainWindow upload pause/resume/retry actions."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from t11_coverage_helpers import info_bar_spy
from test_main_window_workers import WorkerFileBrowser

from openwopan.app.file_browser import FileBrowserError
from openwopan.tasks.transfer_record import TransferRecord
from openwopan.tasks.upload_types import UploadTaskSpec
from openwopan.ui.main_window import MainWindow
from openwopan.wopan.client import ROOT_DIRECTORY_ID


@pytest.fixture(autouse=True)
def _sync_window_threads(sync_threads: None) -> None:
    """Run window worker tasks synchronously."""


def _add_row(
    window: MainWindow,
    task_id: str = "upload-1",
    *,
    status: str = "上传中",
    target_path: Path | None = None,
) -> TransferRecord:
    record = TransferRecord(
        task_id=task_id,
        direction="upload",
        name=f"{task_id}.bin",
        size=1,
        target_path=target_path if target_path is not None else Path(f"/tmp/{task_id}.bin"),
        upload_parent_id=ROOT_DIRECTORY_ID,
        upload_name=f"{task_id}.bin",
        upload_retryable=True,
        status=status,
    )
    window.transfer_interface.add_upload_record(record, render=False, persist=False)
    return record


class PauseBrowser(WorkerFileBrowser):
    def __init__(self, result: bool = False, error: Exception | None = None) -> None:
        super().__init__()
        self.result = result
        self.error = error
        self.pause_calls: list[str] = []

    def pause_upload(self, task_id: str) -> bool:
        self.pause_calls.append(task_id)
        if self.error is not None:
            raise self.error
        return self.result


class ResumeDisabledBrowser(WorkerFileBrowser):
    submit_upload = None

    def __init__(self) -> None:
        super().__init__()
        self.resume_calls: list[str] = []

    def resume_upload(self, task_id: str) -> bool:
        self.resume_calls.append(task_id)
        return False


def test_pause_upload_task_without_callable_is_noop(qapp: QApplication) -> None:
    class NoPauseBrowser(WorkerFileBrowser):
        pause_upload = None

    window = MainWindow(NoPauseBrowser())
    record = _add_row(window, "upload-1", status="上传中")

    window._pause_upload_task("upload-1")

    assert record.status == "上传中"
    assert record.can_resume is False


@pytest.mark.parametrize(
    ("result", "raise_key_error", "expected_status", "expected_can_resume"),
    [
        (True, False, "已暂停", True),
        (False, False, "上传中", False),
        (False, True, "上传中", False),
    ],
    ids=["applied", "rejected", "key-error"],
)
def test_pause_upload_task_applies_engine_outcome(
    qapp: QApplication,
    result: bool,
    raise_key_error: bool,
    expected_status: str,
    expected_can_resume: bool,
) -> None:
    error = KeyError("gone") if raise_key_error else None
    browser = PauseBrowser(result=result, error=error)
    window = MainWindow(browser)
    record = _add_row(window, "upload-1", status="上传中")

    window._pause_upload_task("upload-1")

    assert browser.pause_calls == ["upload-1"]
    assert record.status == expected_status
    assert record.can_resume is expected_can_resume


def test_resume_upload_task_without_callable_is_noop(
    qapp: QApplication, tmp_path: Path
) -> None:
    class NoResumeBrowser(WorkerFileBrowser):
        resume_upload = None

    local = tmp_path / "a.bin"
    local.write_bytes(b"x")
    browser = NoResumeBrowser()
    window = MainWindow(browser)
    record = _add_row(window, "upload-1", status="已暂停", target_path=local)

    window._resume_upload_task("upload-1")

    assert record.status == "已暂停"
    assert record.generation == 0
    assert browser.uploaded_files == []


def test_resume_upload_task_without_engine_reports_failure(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = info_bar_spy(monkeypatch)
    browser = ResumeDisabledBrowser()
    window = MainWindow(browser)
    local = tmp_path / "resume.bin"
    local.write_bytes(b"x")
    record = _add_row(window, "upload-1", status="已暂停", target_path=local)

    window._resume_upload_task("upload-1")

    assert browser.resume_calls == ["upload-1"]
    assert record.status == "已暂停"
    assert record.can_resume is True
    assert record.generation == 1
    assert window.status_message() == "继续上传失败：缺少上传任务信息，请重新选择文件上传"
    assert calls == [("warning", "继续上传", "缺少上传任务信息，请重新选择文件上传")]


def test_resume_engine_task_falls_back_to_submit_after_key_error(
    qapp: QApplication, tmp_path: Path
) -> None:
    class ResumeKeyErrorBrowser(WorkerFileBrowser):
        def __init__(self) -> None:
            super().__init__()
            self.submitted: list[tuple[object, object, object, object]] = []

        def resume_upload(self, task_id: str) -> bool:
            raise KeyError(task_id)

        def submit_upload(
            self,
            parent_id: str,
            local_path: Path,
            upload_name: str | None = None,
            *,
            task_id: str | None = None,
        ) -> str:
            self.submitted.append((parent_id, local_path, upload_name, task_id))
            return task_id or "generated"

    browser = ResumeKeyErrorBrowser()
    window = MainWindow(browser)
    local = tmp_path / "a.bin"

    result = window._resume_engine_task(
        "upload-1", ROOT_DIRECTORY_ID, local, upload_name="a.bin"
    )

    assert result is True
    assert browser.submitted == [(ROOT_DIRECTORY_ID, local, "a.bin", "upload-1")]


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: KeyError("gone"),
        lambda: FileBrowserError("boom"),
        lambda: ValueError("retired"),
    ],
    ids=["key-error", "file-browser-error", "value-error"],
)
def test_resume_engine_task_returns_false_when_submit_rejected(
    qapp: QApplication, tmp_path: Path, error_factory
) -> None:
    error = error_factory()

    class SubmitRejectedBrowser(WorkerFileBrowser):
        def resume_upload(self, task_id: str) -> bool:
            return False

        def submit_upload(self, *args: object, **kwargs: object) -> str:
            raise error

    window = MainWindow(SubmitRejectedBrowser())

    assert (
        window._resume_engine_task(
            "upload-1", ROOT_DIRECTORY_ID, tmp_path / "a.bin", upload_name="a.bin"
        )
        is False
    )


def test_retry_upload_task_without_engine_reports_failure(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = info_bar_spy(monkeypatch)
    browser = ResumeDisabledBrowser()
    window = MainWindow(browser)
    local = tmp_path / "retry.bin"
    local.write_bytes(b"x")
    record = _add_row(window, "upload-1", status="失败", target_path=local)

    window._retry_upload_task(record)

    assert browser.resume_calls == ["upload-1"]
    assert record.status == "失败"
    assert record.generation == 1
    assert window.status_message() == "重试上传失败：缺少上传任务信息，请重新选择文件上传"
    assert calls == [("warning", "重试上传", "缺少上传任务信息，请重新选择文件上传")]


def test_rekey_upload_record_missing_returns_false(qapp: QApplication) -> None:
    window = MainWindow(WorkerFileBrowser())

    assert window.transfer_interface.rekey_upload_record("missing", "new") is False
    assert window.transfer_interface.upload_records == []


def test_sync_upload_row_from_engine_ignores_missing_snapshot(
    qapp: QApplication, tmp_path: Path
) -> None:
    browser = WorkerFileBrowser()
    window = MainWindow(browser)
    record = _add_row(window, "upload-1", status="等待中")

    window._sync_upload_row_from_engine("missing")
    browser._upload_engine.recover(
        [
            UploadTaskSpec(
                task_id="other-task",
                parent_id=ROOT_DIRECTORY_ID,
                local_path=tmp_path / "other.bin",
                upload_name="other.bin",
                upload_task_id="other-task",
            )
        ]
    )
    window._sync_upload_row_from_engine("missing")

    assert record.status == "等待中"
    assert window.transfer_interface.upload_records == [record]


def test_resume_engine_task_without_resume_callable_submits(
    qapp: QApplication, tmp_path: Path
) -> None:
    class NoResumeBrowser(WorkerFileBrowser):
        resume_upload = None

        def __init__(self) -> None:
            super().__init__()
            self.submitted: list[tuple[object, object, object, object]] = []

        def submit_upload(
            self,
            parent_id: str,
            local_path: Path,
            upload_name: str | None = None,
            *,
            task_id: str | None = None,
        ) -> str:
            self.submitted.append((parent_id, local_path, upload_name, task_id))
            return task_id or "generated"

    browser = NoResumeBrowser()
    window = MainWindow(browser)
    local = tmp_path / "a.bin"

    result = window._resume_engine_task(
        "upload-1", ROOT_DIRECTORY_ID, local, upload_name="a.bin"
    )

    assert result is True
    assert browser.submitted == [(ROOT_DIRECTORY_ID, local, "a.bin", "upload-1")]
