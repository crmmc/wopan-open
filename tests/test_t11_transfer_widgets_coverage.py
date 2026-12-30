"""T11 coverage gaps in transfer table/lifecycle/page/actions and runner."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from lifecycle_doubles import SpyPersistence
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget

from openwopan.app.window_tasks import WindowTaskRunner
from openwopan.tasks.transfer_record import TransferKey, TransferRecord
from openwopan.ui.main_window import TransferInterface
from openwopan.ui.transfer_table import TRANSFER_COL_PROGRESS, TransferTableRenderer


def _renderer(interface: TransferInterface) -> tuple[TransferTableRenderer, Any]:
    table = interface.upload_table

    def factory(_record: TransferRecord, _direction: str, parent: QWidget) -> QWidget:
        return QWidget(parent)

    renderer = TransferTableRenderer(
        table,
        "upload",
        action_key=lambda record: record.task_id,
        action_widget_factory=factory,
    )
    return renderer, table


def _upload(index: int = 1, **overrides: object) -> TransferRecord:
    values: dict[str, object] = {
        "task_id": f"upload-{index}",
        "direction": "upload",
        "name": f"file-{index}.bin",
        "size": 100,
        "status": "上传中",
    }
    values.update(overrides)
    return TransferRecord(**values)  # type: ignore[arg-type]


def test_renderer_guards_without_records(qapp: QApplication) -> None:
    interface = TransferInterface()
    renderer, table = _renderer(interface)
    assert renderer.records is None

    renderer.materialize_items()
    renderer.update_speed_cells([TransferKey("", "upload", "missing")])
    renderer._materialize_window(force=True)
    renderer._update_progress_row(0)

    assert renderer.records is None
    assert renderer._window == (-1, -1)
    assert renderer._item_rows == set()
    assert table.rowCount() == 0
    assert table.item(0, 0) is None

    renderer.records = [_upload()]
    renderer.syncing = True
    renderer.materialize_items()
    assert renderer._item_rows == set()
    assert table.rowCount() == 0


def test_renderer_ignores_unknown_dirty_key(qapp: QApplication) -> None:
    interface = TransferInterface()
    renderer, table = _renderer(interface)
    record = _upload()
    renderer.render([record], structure_changed=True, dirty_keys=[])
    assert renderer.syncing is False
    assert table.item(0, TRANSFER_COL_PROGRESS) is not None

    record.bytes_done = 50
    renderer.render(
        [record],
        structure_changed=False,
        dirty_keys=[TransferKey("", "upload", "missing"), record.key],
    )

    assert table.item(0, TRANSFER_COL_PROGRESS).text().startswith("50%")


def test_renderer_visible_window_handles_negative_first_row(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    interface = TransferInterface()
    renderer, table = _renderer(interface)
    renderer.render([_upload()], structure_changed=True, dirty_keys=[])
    monkeypatch.setattr(table, "isVisible", lambda: True)
    monkeypatch.setattr(table, "indexAt", lambda _point: SimpleNamespace(row=lambda: -1))

    assert renderer.visible_window() == (0, 0)


def test_renderer_window_materialization_removes_stale_rows(qapp: QApplication) -> None:
    interface = TransferInterface()
    renderer, table = _renderer(interface)
    renderer.render([_upload(1), _upload(2)], structure_changed=True, dirty_keys=[])
    assert renderer._item_rows == {0, 1}
    assert table.item(0, 0) is not None

    renderer.render([_upload(index) for index in range(101)], structure_changed=True, dirty_keys=[])
    assert renderer._item_rows == set()
    assert table.item(0, 0) is None
    assert table.cellWidget(0, 5) is None

    renderer._widget_rows.add(0)
    renderer._remove_widget(0)
    assert 0 not in renderer._widget_rows


def test_batch_requests_skip_emit_without_eligible_rows(qapp: QApplication) -> None:
    transfer = TransferInterface()
    emitted: dict[str, list[set[str]]] = {
        "retry": [],
        "pause_upload": [],
        "resume_upload": [],
        "pause_download": [],
        "resume_download": [],
    }
    transfer.retry_upload_requested.connect(lambda ids: emitted["retry"].append(set(ids)))
    transfer.pause_uploads_requested.connect(lambda ids: emitted["pause_upload"].append(set(ids)))
    transfer.resume_uploads_requested.connect(
        lambda ids: emitted["resume_upload"].append(set(ids))
    )
    transfer.pause_downloads_requested.connect(
        lambda ids: emitted["pause_download"].append(set(ids))
    )
    transfer.resume_downloads_requested.connect(
        lambda ids: emitted["resume_download"].append(set(ids))
    )
    transfer.add_upload_record(_upload(1, status="已完成", upload_retryable=True))
    transfer.add_download_record(
        TransferRecord(
            task_id="download-1",
            direction="download",
            name="d.bin",
            size=1,
            status="已完成",
            can_resume=True,
        )
    )

    transfer.upload_table.selectRow(0)
    transfer._request_retry_selected_uploads()
    transfer._request_pause_selected("upload")
    transfer._request_resume_selected("upload")
    transfer.download_table.selectRow(0)
    transfer._request_pause_selected("download")
    transfer._request_resume_selected("download")

    assert emitted == {
        "retry": [],
        "pause_upload": [],
        "resume_upload": [],
        "pause_download": [],
        "resume_download": [],
    }


def test_scroll_handler_skips_missing_or_syncing_renderer(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer._pending_progress_directions.clear()

    transfer._on_table_scrolled("missing")
    assert "missing" not in transfer._pending_progress_directions

    renderer = transfer._renderers["upload"]
    renderer.syncing = True
    transfer._on_table_scrolled("upload")
    assert "upload" not in transfer._pending_progress_directions


def test_refresh_filter_counts_ignores_non_string_item_data(qapp: QApplication) -> None:
    transfer = TransferInterface()
    transfer.add_upload_record(_upload(1, status="已完成"))
    combo = transfer.upload_filter_combo
    combo.addItem("legacy")
    legacy_index = combo.count() - 1
    combo.setItemData(legacy_index, None)

    transfer._refresh_filter_counts("upload")

    assert combo.itemText(0) == "全部 (1)"
    assert combo.itemText(legacy_index) == "legacy"


def test_remove_records_empty_ids_skips_audit_log(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    interface = TransferInterface()
    record = _upload(1, status="等待中")
    interface.add_upload_record(record, render=False, persist=False)

    with caplog.at_level(logging.INFO, logger="openwopan.ui.transfer_lifecycle"):
        interface.remove_records("upload", set())

    assert "transfer.records.remove" not in caplog.text
    assert interface.upload_records == [record]


def test_remove_records_without_persist_skips_persistence_delete(qapp: QApplication) -> None:
    persistence = SpyPersistence()
    interface = TransferInterface(persistence=persistence)
    record = _upload(1, status="创建目录中", account_id="acct-1")
    interface.add_upload_record(record, render=False, persist=False)

    interface.remove_records("upload", {"upload-1"}, persist=False)

    assert persistence.deletes == []
    assert interface.upload_records == []


def test_remove_records_account_scoped_purge_hits_persistence(qapp: QApplication) -> None:
    persistence = SpyPersistence()
    interface = TransferInterface(persistence=persistence)
    record = _upload(1, status="等待中", account_id="acct-1")
    interface.add_upload_record(record, render=False, persist=False)
    interface._persist_dirty.add(("upload", "upload-1"))

    interface.remove_records("upload", {"upload-1"}, account_id="acct-1")

    assert persistence.deletes == ["upload"]
    assert interface.upload_records == []
    assert ("upload", "upload-1") not in interface._persist_dirty


def test_flush_pending_progress_keeps_dirty_added_during_flush(qapp: QApplication) -> None:
    class ReentrantPersistence:
        def __init__(self) -> None:
            self.interface: TransferInterface | None = None
            self.updates = 0

        def save_record(self, record: TransferRecord) -> None:
            pass

        def update_record_progress(
            self, direction: str, task_id: str, **_kwargs: object
        ) -> None:
            self.updates += 1
            assert self.interface is not None
            self.interface.update_record(direction, task_id, bytes_done=99)

        def delete_records(self, direction: str, task_ids: object) -> None:
            pass

    persistence = ReentrantPersistence()
    interface = TransferInterface(persistence=persistence)
    persistence.interface = interface
    record = TransferRecord(
        task_id="download-1",
        direction="download",
        name="a.bin",
        size=100,
        status="下载中",
    )
    interface.add_download_record(record, render=False, persist=False)
    interface.update_record("download", "download-1", bytes_done=5)

    interface._flush_pending_record_persist()

    assert persistence.updates == 1
    assert record.bytes_done == 99
    assert ("download", "download-1") in interface._persist_dirty
    assert interface._persist_timer.isActive()
    interface._persist_timer.stop()


def test_runner_reports_delivering_worker_only_during_callback(
    qapp: QApplication, sync_threads: None
) -> None:
    class Emitter(QObject):
        done = Signal()

        def run(self) -> None:
            self.done.emit()

    runner = WindowTaskRunner()
    worker = Emitter()
    seen: list[object] = []

    def callback() -> None:
        seen.append(runner.delivering_worker())

    assert runner.delivering_worker() is None
    assert runner.launch("deliver", worker, [(worker.done, callback)], quit_signals=(worker.done,))
    assert seen == [worker]
    assert runner.delivering_worker() is None
